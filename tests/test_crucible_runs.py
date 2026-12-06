from __future__ import annotations

import hashlib
import json
import shlex
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import providers.crucible_runs as crucible_run_provider
from providers.crucible_runs import (
    _REMOTE_RUN_ROOT_RESOLVER,
    MAX_CRUCIBLE_RUNFILE_BYTES,
    crucible_result_summary_read_command,
    crucible_run_lookup_command,
    crucible_runfile_read_command,
    find_local_crucible_run,
    find_local_crucible_run_over_ssh,
    get_local_crucible_run_summary,
    page_runfile_text,
    read_crucible_runfile,
    redact_runfile_text,
    validate_crucible_run_path,
)
from providers.skills.crucible import extract_crucible_endpoint_identities

RUN_PATH = (
    "/var/lib/crucible/run/iperf--2026-12-03_05:11:06_UTC--"
    "0dd5b9cc-e20a-4b7d-952b-d52eda790f29"
)
RUN_ROOT = "/var/lib/crucible/run"


def _set_remote_run_root_for_test(monkeypatch, root: str) -> None:
    resolver = (
        "import json,os,pathlib,sys\n"
        f"_TEST_RUN_ROOT={root!r}\n"
        "def configured_run_root(): return pathlib.Path(_TEST_RUN_ROOT).resolve(strict=True)\n"
    )
    monkeypatch.setattr(crucible_run_provider, "_REMOTE_RUN_ROOT_RESOLVER", resolver)


def _execute_remote_reader_with_symlink_swap(
    command: str,
    *,
    root: str,
    watched_name: str,
    outside_file: str,
    monkeypatch,
):
    _set_remote_run_root_for_test(monkeypatch, root)
    arguments = shlex.split(command)
    script = arguments[2]
    marker = "root=configured_run_root()"
    race = f"""
import os
_WATCHED_NAME={watched_name!r}
_OUTSIDE_FILE={outside_file!r}
_REAL_OS_OPEN=os.open
def _swap_to_symlink_before_open(path, flags, *args, **kwargs):
  if path == _WATCHED_NAME:
    parent_fd=kwargs.get("dir_fd")
    os.unlink(path,dir_fd=parent_fd)
    os.symlink(_OUTSIDE_FILE,path,dir_fd=parent_fd)
  return _REAL_OS_OPEN(path,flags,*args,**kwargs)
os.open=_swap_to_symlink_before_open
"""
    assert marker in script
    arguments[2] = script.replace(marker, race + "\n" + marker, 1)
    arguments[0] = sys.executable
    return subprocess.run(arguments, capture_output=True, text=True, check=False)


@pytest.mark.asyncio
async def test_local_run_lookup_requires_exact_unique_match_and_complete_pages():
    class Adapter:
        def __init__(self):
            self.calls = []

        async def call_tool(self, name, args):
            self.calls.append((name, args))
            if args["offset"] == 0:
                return json.dumps(
                    {
                        "runs": [{"run_id": "other", "path": "/wrong"}],
                        "complete": False,
                        "next_offset": 1000,
                    }
                )
            return json.dumps(
                {
                    "runs": [{"run_id": "run-1", "path": RUN_PATH}],
                    "complete": True,
                    "next_offset": None,
                }
            )

    adapter = Adapter()
    run, error = await find_local_crucible_run(adapter, "run-1")

    assert error is None
    assert run == {"run_id": "run-1", "path": RUN_PATH}
    assert adapter.calls == [
        ("list_local_runs", {"limit": 1000, "offset": 0}),
        ("list_local_runs", {"limit": 1000, "offset": 1000}),
    ]


@pytest.mark.asyncio
async def test_local_run_lookup_fails_on_ambiguous_or_incomplete_listing():
    class Adapter:
        async def call_tool(self, _name, _args):
            return json.dumps(
                {
                    "runs": [
                        {"run_id": "run-1", "path": RUN_PATH},
                        {"run_id": "run-1", "path": RUN_PATH + "-copy"},
                    ],
                    "complete": True,
                }
            )

    run, error = await find_local_crucible_run(Adapter(), "run-1")
    assert run is None
    assert "multiple" in error

    class IncompleteAdapter:
        async def call_tool(self, _name, _args):
            return json.dumps({"runs": [], "complete": False, "next_offset": 0})

    run, error = await find_local_crucible_run(IncompleteAdapter(), "run-1")
    assert run is None
    assert "incomplete" in error


@pytest.mark.asyncio
async def test_ssh_run_lookup_is_fallback_and_returns_only_authoritative_identity():
    run_id = "iperf--prior-run-id"

    class UnavailableAdapter:
        async def call_tool(self, _name, _args):
            raise OSError("MCP unavailable")

    class SSH:
        def __init__(self):
            self.calls = []

        async def run(self, host, command, *, timeout, mutating):
            self.calls.append((host, command, timeout, mutating))
            return SimpleNamespace(
                exit_code=0,
                stdout=json.dumps(
                    {
                        "complete": True,
                        "runs": [
                            {"run_id": run_id, "path": RUN_PATH, "status": "failed"}
                        ],
                        "scanned": 2,
                        "run_root": RUN_ROOT,
                    }
                ),
                stderr="",
            )

    ssh = SSH()
    run, error = await find_local_crucible_run(
        UnavailableAdapter(),
        run_id,
        ssh=ssh,
        controller="controller.example.test",
    )
    assert error is None
    assert run == {"run_id": run_id, "path": RUN_PATH, "status": "failed"}
    assert ssh.calls[0][0] == "controller.example.test"
    assert ssh.calls[0][2:] == (30, False)
    command = ssh.calls[0][1]
    for metadata_path in (
        "run/rickshaw-run.json",
        "run/rickshaw-run.json.xz",
        "config/rickshaw-run.json",
        "config/rickshaw-run.json.xz",
    ):
        assert metadata_path in command
    assert 'metadata.get("run-id") or metadata.get("id")' in command
    assert "10000" in command
    assert "1048576" in command


@pytest.mark.asyncio
async def test_ssh_run_lookup_fails_closed_on_ambiguity_and_unsafe_paths():
    run_id = "prior-run"

    class SSH:
        def __init__(self, payload):
            self.payload = payload

        async def run(self, *_args, **_kwargs):
            return SimpleNamespace(
                exit_code=0, stdout=json.dumps(self.payload), stderr=""
            )

    ambiguous, error = await find_local_crucible_run_over_ssh(
        SSH(
            {
                "complete": True,
                "runs": [
                    {"run_id": run_id, "path": RUN_PATH},
                    {"run_id": run_id, "path": RUN_PATH + "-copy"},
                ],
                "run_root": RUN_ROOT,
            }
        ),
        "controller.example.test",
        run_id,
    )
    assert ambiguous is None
    assert "Multiple" in error

    unsafe, error = await find_local_crucible_run_over_ssh(
        SSH(
            {
                "complete": True,
                "runs": [{"run_id": run_id, "path": "/tmp/run"}],
                "run_root": RUN_ROOT,
            }
        ),
        "controller.example.test",
        run_id,
    )
    assert unsafe is None
    assert "verified Crucible run root" in error


def test_listed_run_path_is_confined_to_crucible_run_root():
    assert validate_crucible_run_path(RUN_PATH, run_root=RUN_ROOT) == (RUN_PATH, None)
    for path in (
        "/tmp/run/config",
        "/var/lib/crucible/run/../secrets",
        "/var/lib/crucible/run",
        "relative/run",
    ):
        resolved, error = validate_crucible_run_path(path, run_root=RUN_ROOT)
        assert resolved is None
        assert error
    command = crucible_runfile_read_command(RUN_PATH, run_root=RUN_ROOT)
    assert "config/run-file.json" in command
    assert "40000" in command
    lookup = crucible_run_lookup_command("selected-run-id")
    assert "selected-run-id" in lookup
    assert validate_crucible_run_path(
        "/mnt/crucible/archive/run-1", run_root="/mnt/crucible/archive"
    ) == ("/mnt/crucible/archive/run-1", None)
    assert validate_crucible_run_path(RUN_PATH, run_root="/opt/crucible/run")[0] is None


def test_summary_reader_rejects_symlink_swapped_at_open(tmp_path, monkeypatch):
    root = tmp_path / "runs"
    summary = root / "run-1" / "run" / "result-summary.json"
    summary.parent.mkdir(parents=True)
    summary.write_text('{"throughput": 1}', encoding="utf-8")
    outside = tmp_path / "outside-summary.json"
    outside.write_text('{"password": "outside-secret"}', encoding="utf-8")

    _set_remote_run_root_for_test(monkeypatch, str(root))
    command = crucible_result_summary_read_command(
        str(summary.parents[1]), run_root=str(root)
    )
    result = _execute_remote_reader_with_symlink_swap(
        command,
        root=str(root),
        watched_name="result-summary.json",
        outside_file=str(outside),
        monkeypatch=monkeypatch,
    )

    payload = json.loads(result.stdout)
    assert result.returncode == 0
    assert payload["error"] == "summary_path_invalid"
    assert "outside-secret" not in result.stdout


def test_runfile_reader_rejects_symlink_swapped_at_open(tmp_path, monkeypatch):
    root = tmp_path / "runs"
    run = root / "run-1"
    config = run / "config" / "run-file.json"
    config.parent.mkdir(parents=True)
    config.write_text('{"safe": true}', encoding="utf-8")
    outside = tmp_path / "outside-run-file.json"
    outside.write_text('{"password": "outside-secret"}', encoding="utf-8")

    _set_remote_run_root_for_test(monkeypatch, str(root))
    command = crucible_runfile_read_command(str(run), run_root=str(root))
    result = _execute_remote_reader_with_symlink_swap(
        command,
        root=str(root),
        watched_name="run-file.json",
        outside_file=str(outside),
        monkeypatch=monkeypatch,
    )

    payload = json.loads(result.stdout)
    assert result.returncode == 0
    assert payload["error"] == "runfile_path_invalid"
    assert "outside-secret" not in result.stdout


def test_metadata_reader_rejects_symlink_swapped_at_open(tmp_path, monkeypatch):
    root = tmp_path / "runs"
    metadata = root / "run-1" / "run" / "rickshaw-run.json"
    metadata.parent.mkdir(parents=True)
    metadata.write_text('{"run-id": "selected-run"}', encoding="utf-8")
    outside = tmp_path / "outside-metadata.json"
    outside.write_text(
        '{"run-id": "selected-run", "host": "outside"}', encoding="utf-8"
    )

    _set_remote_run_root_for_test(monkeypatch, str(root))
    command = crucible_run_lookup_command("selected-run")
    result = _execute_remote_reader_with_symlink_swap(
        command,
        root=str(root),
        watched_name="rickshaw-run.json",
        outside_file=str(outside),
        monkeypatch=monkeypatch,
    )

    payload = json.loads(result.stdout)
    assert result.returncode == 0
    assert payload["complete"] is False
    assert payload["error"] == "run metadata could not be read safely"
    assert "outside" not in result.stdout


@pytest.mark.asyncio
async def test_historical_summary_uses_bounded_ssh_provider_and_redacts_credentials():
    run_id = "prior-run"

    class SSH:
        def __init__(self):
            self.calls = []

        async def run(self, host, command, *, timeout, mutating):
            self.calls.append((host, command, timeout, mutating))
            if "result-summary.json" in command:
                payload = {
                    "summary": {
                        "throughput": 42,
                        "password": "summary-secret",
                        "status": "in-file-status",
                    }
                }
            elif '"run_root":str(configured_run_root())' in command:
                payload = {"run_root": RUN_ROOT}
            else:
                payload = {
                    "complete": True,
                    "runs": [{"run_id": run_id, "path": RUN_PATH, "status": "failed"}],
                    "run_root": RUN_ROOT,
                    "scanned": 1,
                }
            return SimpleNamespace(exit_code=0, stdout=json.dumps(payload), stderr="")

    ssh = SSH()
    summary, run, error = await get_local_crucible_run_summary(
        None,
        run_id,
        ssh=ssh,
        controller="controller.example.test",
        ticket_id="PERF-RUN-SUMMARY",
    )

    assert error is None
    assert run["run_id"] == run_id
    assert run["status"] == "failed"
    assert summary == {
        "run_path": RUN_PATH,
        "result_status": "available",
        "summary": {
            "throughput": 42,
            "password": "[REDACTED:sensitive_key]",
            "status": "in-file-status",
        },
    }
    assert len(ssh.calls) == 3
    assert all(call[0] == "controller.example.test" for call in ssh.calls)
    assert all(call[3] is False for call in ssh.calls)
    assert "result-summary.json" in ssh.calls[-1][1]

    command = crucible_result_summary_read_command(RUN_PATH, run_root=RUN_ROOT)
    assert "result-summary.json" in command
    assert "1048576" in command
    with pytest.raises(ValueError, match="outside the verified Crucible run root"):
        crucible_result_summary_read_command("/tmp/untrusted-run", run_root=RUN_ROOT)


def test_run_root_resolves_from_installed_cli_when_mcp_container_is_absent(
    tmp_path, monkeypatch
):
    crucible_home = tmp_path / "installed-crucible"
    run_root = tmp_path / "persistent-runs" / "run"
    (crucible_home / "bin").mkdir(parents=True)
    run_root.mkdir(parents=True)
    # The installed CLI's path is absolute; use a temp installation and run
    # root while exercising the same literal-variable expansion contract.
    (crucible_home / "bin/base").write_text(
        f'var_crucible="{tmp_path}/persistent-runs"\n'
        'var_run_crucible="${var_crucible}/run"\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("CRUCIBLE_HOME", raising=False)

    import subprocess

    def no_container(*_args, **_kwargs):
        raise FileNotFoundError("podman/container is unavailable")

    monkeypatch.setattr(subprocess, "run", no_container)
    namespace = {}
    resolver = _REMOTE_RUN_ROOT_RESOLVER.replace(
        "/etc/sysconfig/crucible", str(tmp_path / "no-sysconfig")
    ).replace("/opt/crucible", str(crucible_home))
    exec(resolver, namespace)

    assert namespace["configured_run_root"]() == run_root


@pytest.mark.asyncio
async def test_ssh_runfile_reader_returns_bounded_payload_and_role_extracts_exact_hosts():
    runfile = json.dumps(
        {
            "benchmarks": [{"name": "uperf", "mv-params": {}}],
            "endpoints": [
                {
                    "type": "remotehosts",
                    "remotes": [
                        {
                            "engines": [{"role": "client"}],
                            "config": {
                                "host": "10.0.0.21",
                                "settings": {"password": "masked-by-tool-redactor"},
                            },
                        },
                        {
                            "engines": [{"role": "server"}],
                            "config": {
                                "host": "client.example.test",
                                "settings": {"interface": "ens5"},
                            },
                        },
                    ],
                }
            ],
        },
        separators=(",", ":"),
    )
    digest = hashlib.sha256(runfile.encode()).hexdigest()

    class SSH:
        def __init__(self):
            self.calls = []

        async def run(self, host, command, *, timeout, mutating):
            self.calls.append((host, command, timeout, mutating))
            if "podman" in command and "config/run-file.json" not in command:
                return SimpleNamespace(
                    exit_code=0,
                    stdout=json.dumps({"run_root": RUN_ROOT}),
                    stderr="",
                )
            offset, page_size = map(int, command.rsplit(" ", 2)[-2:])
            raw = runfile.encode("utf-8")
            page = raw[offset : offset + page_size]
            while page:
                try:
                    page_text = page.decode("utf-8")
                    break
                except UnicodeDecodeError as exc:
                    page = page[: exc.start]
            else:
                page_text = ""
            next_offset = offset + len(page)
            return SimpleNamespace(
                exit_code=0,
                stdout=json.dumps(
                    {
                        "runfile": page_text,
                        "file_size": len(raw),
                        "sha256": digest,
                        "offset": offset,
                        "next_offset": next_offset if next_offset < len(raw) else None,
                    }
                ),
                stderr="",
            )

    ssh = SSH()
    result, error = await read_crucible_runfile(
        ssh, "controller.example.test", RUN_PATH
    )

    assert error is None
    assert result == {
        "text": runfile,
        "size_bytes": len(runfile.encode()),
        "sha256": digest,
    }
    assert ssh.calls[0][0] == "controller.example.test"
    assert ssh.calls[0][2:] == (15, False)
    parsed = extract_crucible_endpoint_identities(json.loads(result["text"]))
    assert parsed == (
        [
            {"host": "10.0.0.21", "roles": ["client"]},
            {"host": "client.example.test", "roles": ["server"]},
        ],
        None,
    )


@pytest.mark.asyncio
async def test_ssh_runfile_reader_pages_configs_larger_than_64k_and_checks_digest():
    runfile = json.dumps(
        {
            "endpoints": [
                {
                    "type": "remotehosts",
                    "remotes": [
                        {
                            "engines": [{"role": "client"}],
                            "config": {"host": "client.example.test"},
                        }
                    ],
                }
            ],
            "padding": "é" * 40_000,
        },
        ensure_ascii=False,
    )
    raw = runfile.encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()

    class SSH:
        def __init__(self):
            self.calls = 0

        async def run(self, _host, command, *, timeout, mutating):
            self.calls += 1
            if "podman" in command and "config/run-file.json" not in command:
                return SimpleNamespace(
                    exit_code=0,
                    stdout=json.dumps({"run_root": RUN_ROOT}),
                    stderr="",
                )
            offset, page_size = map(int, command.rsplit(" ", 2)[-2:])
            page = raw[offset : offset + page_size]
            while page:
                try:
                    page_text = page.decode("utf-8")
                    break
                except UnicodeDecodeError as exc:
                    page = page[: exc.start]
            else:
                page_text = ""
            next_offset = offset + len(page)
            return SimpleNamespace(
                exit_code=0,
                stdout=json.dumps(
                    {
                        "runfile": page_text,
                        "file_size": len(raw),
                        "sha256": digest,
                        "offset": offset,
                        "next_offset": next_offset if next_offset < len(raw) else None,
                    }
                ),
                stderr="",
            )

    ssh = SSH()
    result, error = await read_crucible_runfile(
        ssh, "controller.example.test", RUN_PATH
    )
    assert error is None
    assert result["text"] == runfile
    assert result["size_bytes"] > 64 * 1024
    assert result["sha256"] == digest
    assert ssh.calls > 2


def test_remote_runfile_reader_rejects_oversized_file_before_hashing(
    tmp_path, monkeypatch, capsys
):
    crucible_home = tmp_path / "installed-crucible"
    run_root = tmp_path / "run-root"
    run_path = run_root / "historical-run"
    config_path = run_path / "config/run-file.json"
    (crucible_home / "bin").mkdir(parents=True)
    config_path.parent.mkdir(parents=True)
    config_path.write_bytes(b"x" * (MAX_CRUCIBLE_RUNFILE_BYTES + 1))
    (crucible_home / "bin/base").write_text(
        f'var_crucible="{run_root}"\nvar_run_crucible="${{var_crucible}}"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("CRUCIBLE_HOME", str(crucible_home))

    import subprocess

    def no_container(*_args, **_kwargs):
        raise FileNotFoundError("podman/container is unavailable")

    monkeypatch.setattr(subprocess, "run", no_container)
    monkeypatch.setattr(
        hashlib,
        "sha256",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("oversized runfile was hashed")
        ),
    )
    command = crucible_runfile_read_command(str(run_path), run_root=str(run_root))
    tokens = shlex.split(command)
    monkeypatch.setattr(sys, "argv", ["-c", *tokens[3:]])

    with pytest.raises(SystemExit) as exit_info:
        exec(tokens[2], {})

    assert exit_info.value.code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "error": "runfile_exceeds_limit",
        "file_size": MAX_CRUCIBLE_RUNFILE_BYTES + 1,
        "limit_bytes": MAX_CRUCIBLE_RUNFILE_BYTES,
    }


@pytest.mark.asyncio
async def test_generated_runfile_reader_pages_real_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "runs"
    run = root / "run-1"
    config = run / "config"
    config.mkdir(parents=True)
    page_size = crucible_run_provider.CRUCIBLE_RUNFILE_READ_PAGE_BYTES
    runfile = {
        "benchmarks": [{"name": "fio", "mv-params": {}}],
        "endpoints": [
            {
                "type": "remotehosts",
                "remotes": [
                    {
                        "engines": [{"role": "client", "ids": [1]}],
                        "config": {"host": "client.example.test"},
                    }
                ],
            }
        ],
        "tags": {"label": "café"},
    }
    raw = json.dumps(runfile, ensure_ascii=False).encode("utf-8")
    # Leading JSON whitespace places the first byte of é at the end of page one.
    raw = b" " * (page_size - 1 - raw.index("é".encode())) + raw
    (config / "run-file.json").write_bytes(raw)
    _set_remote_run_root_for_test(monkeypatch, str(root))
    offsets = []

    class LocalSSH:
        async def run(
            self, host: str, command: str, *, timeout: int, mutating: bool
        ) -> SimpleNamespace:
            assert not mutating
            args = shlex.split(command)
            result = subprocess.run(
                args, capture_output=True, text=True, timeout=timeout, check=True
            )
            payload = json.loads(result.stdout)
            if "offset" in payload:
                offsets.append((payload["offset"], payload["next_offset"]))
                assert len(offsets) <= 2
            return SimpleNamespace(exit_code=result.returncode, stdout=result.stdout)

    result, error = await read_crucible_runfile(LocalSSH(), "controller", str(run))
    assert error is None
    assert result == {
        "text": raw.decode("utf-8"),
        "size_bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }
    assert offsets == [(0, page_size - 1), (page_size - 1, None)]


def test_runfile_pages_preserve_utf8_and_reject_bad_offsets():
    text = "a" * 99 + "é" + "b" * 100
    first, next_offset, error = page_runfile_text(text, offset=0, max_bytes=100)
    assert error is None
    assert first == "a" * 99
    assert next_offset == 99

    second, final_offset, error = page_runfile_text(
        text, offset=next_offset, max_bytes=100
    )
    assert error is None
    assert second.startswith("é")
    assert final_offset is not None

    invalid, _next, error = page_runfile_text(text, offset=100, max_bytes=100)
    assert invalid is None
    assert "UTF-8 boundary" in error


def test_runfile_redaction_covers_nested_credential_names_and_arg_values():
    document = {
        "ssh_password": "ssh-password-value",
        "api_token": "api-token-value",
        "auth_settings": {"credentials": {"client_secret": "client-secret-value"}},
        "args": [{"arg": "password", "vals": ["arg-password-value"]}],
        "api_token_value": "api-token-value-suffixed",
        "password_value": "password-value-suffixed",
        "secret_access_key_value": "access-key-value-suffixed",
        "token_values": ["token-values-suffixed"],
        "password_string": "password-string-suffixed",
        "api_token_val": "api-token-val-suffixed",
        "parameters": [
            {"arg": "password", "default": "parameter-default-secret"},
            {"arg": "timeout", "default": "30"},
        ],
        "options": [
            {"option": "password", "value": "option-password-secret"},
            {"option": "timeout", "value": 30},
        ],
        "ordinary_value": "preserve-this-ordinary-value",
        "password_policy": "preserve-password-policy",
        "tokenizer": "preserve-tokenizer-config",
        "ordinary": {"interface": "ens5", "iterations": 3},
    }

    redacted, error = redact_runfile_text(
        "PERF-RUNFILE-REDACTION", json.dumps(document)
    )

    assert error is None
    assert redacted is not None
    for secret in (
        "ssh-password-value",
        "api-token-value",
        "client-secret-value",
        "arg-password-value",
        "api-token-value-suffixed",
        "password-value-suffixed",
        "access-key-value-suffixed",
        "token-values-suffixed",
        "password-string-suffixed",
        "api-token-val-suffixed",
        "parameter-default-secret",
        "option-password-secret",
    ):
        assert secret not in redacted
    assert '"interface":"ens5"' in redacted
    assert '"iterations":3' in redacted
    assert '"value":30' in redacted
    assert '"default":"30"' in redacted
    assert '"ordinary_value":"preserve-this-ordinary-value"' in redacted
    assert '"password_policy":"preserve-password-policy"' in redacted
    assert '"tokenizer":"preserve-tokenizer-config"' in redacted


@pytest.mark.asyncio
async def test_key_evidence_reader_returns_only_run_specific_metadata(
    tmp_path, monkeypatch
):
    _set_remote_run_root_for_test(monkeypatch, str(tmp_path))
    session = RUN_PATH.rsplit("--", 1)[1]
    run = tmp_path / Path(RUN_PATH).name
    keys = run / "config" / "ssh"
    keys.mkdir(parents=True)
    (keys / session).touch()
    (keys / (session + ".pub")).touch()
    authorization = tmp_path / "authorization-fixture"
    authorization.write_text(f"fixture crucible-run-{session}@host\n")

    async def execute(host, command, timeout, mutating):
        assert host == "controller" and mutating is False
        args = shlex.split(command)
        args[2] = args[2].replace("/root/.ssh/authorized_keys", str(authorization))
        result = subprocess.run(args, capture_output=True, text=True)
        return SimpleNamespace(exit_code=result.returncode, stdout=result.stdout)

    ssh = SimpleNamespace(run=execute)
    probe = crucible_run_provider.observe_crucible_run_keys
    assert await probe(ssh, "controller", str(run)) == ("present", "present")
    authorization.write_text("fixture crucible-run-unrelated@host\n")
    assert await probe(ssh, "controller", str(run)) == ("present", "absent")
    authorization.unlink()
    assert await probe(ssh, "controller", str(run)) == ("present", "unknown")
    assert await probe(ssh, "controller", str(tmp_path.parent / run.name)) == (
        "unknown",
        "unknown",
    )
