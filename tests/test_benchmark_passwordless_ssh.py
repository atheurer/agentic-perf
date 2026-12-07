"""Ownership and identity-preservation tests for setup_passwordless_ssh."""

from __future__ import annotations

import asyncio
import json
import shlex
import subprocess
from unittest.mock import AsyncMock

import pytest

from tests.conftest import MockSSHExecutor, SSHResult, make_benchmark_handlers

OLD_KEY = "ssh-ed25519 b2xkLWtleS1tYXRlcmlhbC0zMi1ieXRlcy1sb25nISE= old-controller-key"
EXPECTED_KEY = (
    "ssh-ed25519 ZXhwZWN0ZWQta2V5LW1hdGVyaWFsLTMyLWJ5dGVzIQ== "
    "agentic-perf-controller-key"
)
ED25519_KEY = "ssh-ed25519 ZWR25519LW1hdGVyaWFsLTMyLWJ5dGVzLWxvbmchIQ== ed25519-key"
ECDSA_KEY = "ecdsa-sha2-nistp256 ZWNkc2EtbWF0ZXJpYWwtMzItYnl0ZXMtbG9uZyEhIQ== ecdsa-key"
RSA_KEY = "ssh-rsa cnNhLW1hdGVyaWFsLTMyLWJ5dGVzLWxvbmctZW5vdWdoIQ== rsa-key"
MISSING_KEY = SSHResult(exit_code=1)


class SequenceSSH(MockSSHExecutor):
    """Return scripted hostname results, then fall through to pattern results."""

    def __init__(
        self,
        hostname_results: list[SSHResult] | None = None,
        results: dict[str, SSHResult] | None = None,
    ) -> None:
        super().__init__(results)
        self.hostname_results = list(hostname_results or [])

    async def run(
        self,
        host: str,
        command: str,
        timeout: int = 300,
        mutating: bool | None = None,
        **kwargs: object,
    ) -> SSHResult:
        if "hostname" in command:
            self.calls.append({"method": "run", "host": host, "command": command})
            if self.hostname_results:
                return self.hostname_results.pop(0)
            return SSHResult(exit_code=0, stdout="endpoint")
        return await super().run(
            host, command, timeout=timeout, mutating=mutating, **kwargs
        )


def _key_results(path: str, key: str | None) -> dict[str, SSHResult]:
    return {f"cat {path} 2>/dev/null": SSHResult(stdout=key + "\n" if key else "")}


def _all_missing_key_results() -> dict[str, SSHResult]:
    return {
        "cat /root/.ssh/id_ed25519.pub 2>/dev/null": MISSING_KEY,
        "cat /root/.ssh/id_ecdsa.pub 2>/dev/null": MISSING_KEY,
        "cat /root/.ssh/id_rsa.pub 2>/dev/null": MISSING_KEY,
    }


def _ticket(harness: str, directives: dict | None = None) -> dict:
    merged = {"harness": harness}
    merged.update(directives or {})
    return {"custom_fields": {"directives": merged}}


def _handlers(monkeypatch, ssh: MockSSHExecutor, harness: str = "zathras"):
    import agents.benchmark.server as srv

    monkeypatch.setattr(srv, "_ticket", _ticket(harness))
    return make_benchmark_handlers(ssh=ssh)


def _commands(ssh: MockSSHExecutor) -> list[str]:
    return [call["command"] for call in ssh.calls]


def _assert_no_destructive_key_commands(ssh: MockSSHExecutor) -> None:
    commands = _commands(ssh)
    assert not any("ssh-keygen" in command for command in commands)
    assert not any("rm -f" in command for command in commands)
    assert not any("sed -i" in command for command in commands)


def _policy_snapshot(ssh_key_management: str | None) -> dict:
    directives = {"harness": "zathras"}
    if ssh_key_management is not None:
        directives["ssh_key_management"] = ssh_key_management
    return {"custom_fields": {"directives": directives}}


def _scripted_fetch(snapshots: list[dict]):
    calls = {"count": 0}

    async def fetch(*_args, **_kwargs):
        index = min(calls["count"], len(snapshots) - 1)
        calls["count"] += 1
        return snapshots[index]

    return fetch, calls


@pytest.mark.parametrize("harness", ["crucible", "Crucible", " crucible ", "CRUCIBLE"])
@pytest.mark.parametrize(
    "hostname_result,key_result",
    [
        pytest.param(SSHResult(exit_code=1), MISSING_KEY, id="missing-key"),
        pytest.param(
            SSHResult(exit_code=1),
            SSHResult(stdout=OLD_KEY + "\n"),
            id="differently-tagged-key",
        ),
        pytest.param(
            SSHResult(exit_code=1),
            SSHResult(stdout=EXPECTED_KEY + "\n"),
            id="expected-key",
        ),
        pytest.param(
            SSHResult(exit_code=0, stdout="endpoint"),
            SSHResult(stdout=EXPECTED_KEY + "\n"),
            id="already-accessible",
        ),
    ],
)
@pytest.mark.asyncio
async def test_crucible_direct_setup_is_rejected_before_ssh(
    monkeypatch, harness, hostname_result, key_result
):
    ssh = SequenceSSH(
        [hostname_result], {"cat /root/.ssh/id_ed25519.pub 2>/dev/null": key_result}
    )
    handlers = _handlers(monkeypatch, ssh, harness=harness)

    result = await handlers["setup_passwordless_ssh"](
        source="controller.example", targets=["endpoint.example"]
    )

    assert result["status"] == "rejected"
    assert result["reason_code"] == "crucible_owns_controller_ssh"
    assert "Crucible owns controller-to-endpoint" in result["message"]
    assert ssh.calls == []


@pytest.mark.asyncio
async def test_crucible_provider_default_is_also_rejected(monkeypatch):
    import agents.benchmark.server as srv

    provider = MockSkillProviderWithDefault("crucible")
    ssh = SequenceSSH([SSHResult(exit_code=0, stdout="endpoint")])
    monkeypatch.setattr(srv, "_ticket", {"custom_fields": {}})
    handlers = make_benchmark_handlers(ssh=ssh, skill_provider=provider)

    result = await handlers["setup_passwordless_ssh"](
        source="controller.example", targets=["endpoint.example"]
    )

    assert result["status"] == "rejected"
    assert result["reason_code"] == "crucible_owns_controller_ssh"
    assert ssh.calls == []


@pytest.mark.asyncio
async def test_crucible_default_rejected_before_initializing_ssh(monkeypatch):
    import agents.benchmark.server as srv

    async def fail_init():
        raise AssertionError("_ensure_init must not run for Crucible")

    async def fail_build(*args, **kwargs):
        raise AssertionError("build_ssh_from_ticket must not run for Crucible")

    async def fetch_default_ticket(*args, **kwargs):
        return {"custom_fields": {}}

    monkeypatch.setattr(srv, "_initialized", False)
    monkeypatch.setattr(srv, "_ticket", {})
    monkeypatch.setattr(srv, "_skill_provider", None)
    monkeypatch.setattr(srv, "_ensure_init", fail_init)
    monkeypatch.setattr(srv, "build_ssh_from_ticket", fail_build)
    monkeypatch.setattr(srv, "fetch_ticket", fetch_default_ticket)

    result = json.loads(
        await srv.setup_passwordless_ssh(
            "controller.example", ["endpoint.example"], ssh_user="root"
        )
    )

    assert result["status"] == "rejected"
    assert result["reason_code"] == "crucible_owns_controller_ssh"


@pytest.mark.asyncio
async def test_non_crucible_setup_uses_one_ticket_snapshot(monkeypatch):
    import agents.benchmark.server as srv

    snapshot = {"custom_fields": {"directives": {"harness": "zathras"}}}
    ssh = SequenceSSH([SSHResult(exit_code=0, stdout="endpoint")])
    fetches: list[int] = []
    built: list[dict] = []

    async def fetch_ticket(*args, **kwargs):
        fetches.append(1)
        return snapshot

    async def build_ssh(ticket_id=None, state_store_url=None, *, ticket=None):
        built.append(ticket)
        return ssh, ticket

    async def fake_skill_provider(*args, **kwargs):
        return MockSkillProviderWithDefault("zathras")

    async def fake_repo_cache():
        return None

    monkeypatch.setattr(srv, "_initialized", False)
    monkeypatch.setattr(srv, "_ticket", {})
    monkeypatch.setattr(srv, "_ssh", None)
    monkeypatch.setattr(srv, "_skill_provider", None)
    monkeypatch.setattr(srv, "_crucible_context", None)
    monkeypatch.setattr(srv, "_repo_cache", None)
    monkeypatch.setattr(srv, "_crucible_mcp", None)
    monkeypatch.setattr(srv, "fetch_ticket", fetch_ticket)
    monkeypatch.setattr(srv, "build_ssh_from_ticket", build_ssh)
    monkeypatch.setattr(srv, "build_skill_provider_async", fake_skill_provider)
    monkeypatch.setattr(srv, "build_crucible_context_gateway", lambda **kwargs: None)
    monkeypatch.setattr(srv, "build_repo_cache", fake_repo_cache)

    result = json.loads(
        await srv.setup_passwordless_ssh(
            "controller.example", ["endpoint.example"], ssh_user="root"
        )
    )

    assert result["status"] == "success"
    assert fetches == [1]
    assert built == [snapshot]


@pytest.mark.asyncio
async def test_non_crucible_missing_key_fails_closed_without_generation(monkeypatch):
    ssh = SequenceSSH(
        [SSHResult(exit_code=1, stderr="permission denied")],
        _all_missing_key_results(),
    )
    handlers = _handlers(monkeypatch, ssh)

    result = await handlers["setup_passwordless_ssh"](
        source="controller.example", targets=["endpoint.example"]
    )

    assert result["status"] == "failed"
    assert result["reason_code"] == "source_public_key_missing"
    assert result["results"]["endpoint.example"]["reason_code"] == (
        "source_public_key_missing"
    )
    commands = _commands(ssh)
    assert sum("hostname" in command for command in commands) == 1
    assert "cat /root/.ssh/id_ed25519.pub 2>/dev/null" in commands
    _assert_no_destructive_key_commands(ssh)
    assert not any("authorized_keys" in command for command in commands)


@pytest.mark.asyncio
async def test_non_crucible_mixed_accessible_and_missing_key_is_partial(monkeypatch):
    ssh = SequenceSSH(
        [
            SSHResult(exit_code=0, stdout="accessible"),
            SSHResult(exit_code=1, stderr="permission denied"),
        ],
        _all_missing_key_results(),
    )
    handlers = _handlers(monkeypatch, ssh)

    result = await handlers["setup_passwordless_ssh"](
        source="controller.example", targets=["endpoint-a", "endpoint-b"]
    )

    assert result["status"] == "partial_failure"
    assert result["reason_code"] == "source_public_key_missing"
    assert result["results"]["endpoint-a"]["status"] == "already_accessible"
    assert result["results"]["endpoint-b"]["status"] == "failed"


@pytest.mark.asyncio
async def test_non_crucible_all_targets_failed_is_failed(monkeypatch):
    ssh = SequenceSSH(
        [SSHResult(exit_code=1), SSHResult(exit_code=1)],
        _all_missing_key_results(),
    )
    handlers = _handlers(monkeypatch, ssh)

    result = await handlers["setup_passwordless_ssh"](
        source="controller.example", targets=["endpoint-a", "endpoint-b"]
    )

    assert result["status"] == "failed"
    assert result["message"] == "All targets failed SSH setup"
    assert {
        result["results"][name]["status"] for name in ("endpoint-a", "endpoint-b")
    } == {"failed"}


@pytest.mark.asyncio
async def test_non_crucible_existing_differently_tagged_key_is_not_replaced(
    monkeypatch,
):
    ssh = SequenceSSH(
        [SSHResult(exit_code=1), SSHResult(exit_code=0, stdout="endpoint")],
        _key_results("/root/.ssh/id_ed25519.pub", OLD_KEY),
    )
    handlers = _handlers(monkeypatch, ssh)

    result = await handlers["setup_passwordless_ssh"](
        source="controller.example", targets=["endpoint.example"]
    )

    assert result["status"] == "success"
    assert result["results"]["endpoint.example"]["status"] == "configured"
    inject = next(command for command in _commands(ssh) if "authorized_keys" in command)
    assert "awk -v t=" in inject
    assert shlex.quote(OLD_KEY) in inject
    _assert_no_destructive_key_commands(ssh)


@pytest.mark.asyncio
async def test_non_crucible_ed25519_precedes_rsa_when_both_exist(monkeypatch):
    ssh = SequenceSSH(
        [SSHResult(exit_code=1), SSHResult(exit_code=0, stdout="endpoint")],
        _key_results("/root/.ssh/id_ed25519.pub", ED25519_KEY)
        | _key_results("/root/.ssh/id_rsa.pub", RSA_KEY),
    )
    handlers = _handlers(monkeypatch, ssh)

    result = await handlers["setup_passwordless_ssh"](
        source="controller.example", targets=["endpoint.example"]
    )

    assert result["status"] == "success"
    inject = next(command for command in _commands(ssh) if "authorized_keys" in command)
    assert shlex.quote(ED25519_KEY) in inject
    assert shlex.quote(RSA_KEY) not in inject


@pytest.mark.asyncio
async def test_non_crucible_expected_key_is_preserved_and_appended_exactly(monkeypatch):
    ssh = SequenceSSH(
        [SSHResult(exit_code=1), SSHResult(exit_code=0, stdout="endpoint")],
        _key_results("/root/.ssh/id_ecdsa.pub", EXPECTED_KEY)
        | {"cat /root/.ssh/id_ed25519.pub 2>/dev/null": MISSING_KEY},
    )
    handlers = _handlers(monkeypatch, ssh)

    result = await handlers["setup_passwordless_ssh"](
        source="controller.example", targets=["endpoint.example"]
    )

    assert result["status"] == "success"
    inject = next(command for command in _commands(ssh) if "authorized_keys" in command)
    assert shlex.quote(EXPECTED_KEY) in inject
    assert "sed -i" not in inject
    _assert_no_destructive_key_commands(ssh)


@pytest.mark.asyncio
async def test_non_crucible_uses_existing_rsa_key_after_modern_keys_missing(
    monkeypatch,
):
    ssh = SequenceSSH(
        [SSHResult(exit_code=1), SSHResult(exit_code=0, stdout="endpoint")],
        _key_results("/root/.ssh/id_rsa.pub", RSA_KEY)
        | {
            "cat /root/.ssh/id_ed25519.pub 2>/dev/null": MISSING_KEY,
            "cat /root/.ssh/id_ecdsa.pub 2>/dev/null": MISSING_KEY,
        },
    )
    handlers = _handlers(monkeypatch, ssh)

    result = await handlers["setup_passwordless_ssh"](
        source="controller.example", targets=["endpoint.example"]
    )

    assert result["status"] == "success"
    inject = next(command for command in _commands(ssh) if "authorized_keys" in command)
    assert shlex.quote(RSA_KEY) in inject


@pytest.mark.asyncio
async def test_non_crucible_invalid_existing_key_fails_closed(monkeypatch):
    ssh = SequenceSSH(
        [SSHResult(exit_code=1)],
        {
            "cat /root/.ssh/id_ed25519.pub 2>/dev/null": SSHResult(
                stdout="not-a-public-key\n"
            ),
            "cat /root/.ssh/id_ecdsa.pub 2>/dev/null": MISSING_KEY,
            "cat /root/.ssh/id_rsa.pub 2>/dev/null": MISSING_KEY,
        },
    )
    handlers = _handlers(monkeypatch, ssh)

    result = await handlers["setup_passwordless_ssh"](
        source="controller.example", targets=["endpoint.example"]
    )

    assert result["status"] == "failed"
    assert result["reason_code"] == "source_public_key_invalid"
    assert not any("authorized_keys" in command for command in _commands(ssh))


@pytest.mark.asyncio
async def test_non_crucible_already_accessible_target_reads_no_key(monkeypatch):
    ssh = SequenceSSH(
        [SSHResult(exit_code=0, stdout="endpoint")],
        _key_results("/root/.ssh/id_ed25519.pub", EXPECTED_KEY),
    )
    handlers = _handlers(monkeypatch, ssh)

    result = await handlers["setup_passwordless_ssh"](
        source="controller.example", targets=["endpoint.example"]
    )

    assert result["status"] == "success"
    assert result["results"]["endpoint.example"]["status"] == "already_accessible"
    commands = _commands(ssh)
    assert not any("cat /root/.ssh/id_" in command for command in commands)
    assert not any("authorized_keys" in command for command in commands)
    _assert_no_destructive_key_commands(ssh)


def _run_append_command(tmp_path, key: str, initial: str) -> str:
    from agents.benchmark.server import _authorized_keys_append_command

    ssh_dir = tmp_path / ".ssh"
    ssh_dir.mkdir()
    authorized_keys = ssh_dir / "authorized_keys"
    authorized_keys.write_text(initial)
    command = _authorized_keys_append_command(key, "root", home_dir=str(tmp_path))
    subprocess.run(["bash", "-c", command], check=True, capture_output=True, text=True)
    return authorized_keys.read_text()


def test_authorized_keys_append_fixes_missing_trailing_newline(tmp_path):
    content = _run_append_command(tmp_path, EXPECTED_KEY, "existing-line")

    assert content == f"existing-line\n{EXPECTED_KEY}\n"


def test_authorized_keys_append_detects_option_restricted_key(tmp_path):
    initial = f'from="10.0.0.1" {EXPECTED_KEY}\n'
    content = _run_append_command(tmp_path, EXPECTED_KEY, initial)

    assert content == initial


def test_authorized_keys_append_ignores_commented_key(tmp_path):
    initial = f"# {EXPECTED_KEY}\n"
    content = _run_append_command(tmp_path, EXPECTED_KEY, initial)

    assert content == f"# {EXPECTED_KEY}\n{EXPECTED_KEY}\n"


def test_authorized_keys_append_does_not_duplicate_key(tmp_path):
    content = _run_append_command(tmp_path, EXPECTED_KEY, EXPECTED_KEY + "\n")

    assert content.count(EXPECTED_KEY) == 1


def test_authorized_keys_append_rejects_invalid_key_shape(tmp_path):
    from agents.benchmark.server import _authorized_keys_append_command

    with pytest.raises(ValueError):
        _authorized_keys_append_command("not-a-key", "root", home_dir=str(tmp_path))


class MockSkillProviderWithDefault:
    """Minimal provider exposing only the configured harness default."""

    def __init__(self, default_harness: str) -> None:
        self.default_harness = default_harness


@pytest.mark.asyncio
async def test_no_changes_blocks_non_crucible_key_copy_before_ssh(monkeypatch):
    import agents.benchmark.server as server

    ssh = SequenceSSH()
    handlers = _handlers(monkeypatch, ssh)
    monkeypatch.setattr(
        server, "_ticket", _ticket("zathras", {"ssh_key_management": "no_changes"})
    )
    result = await handlers["setup_passwordless_ssh"](
        source="controller", targets=["endpoint"]
    )
    assert result["reason_code"] == "ssh_key_management_restricted"
    assert not ssh.calls


@pytest.mark.asyncio
async def test_no_changes_patch_during_init_blocks_before_ssh(monkeypatch):
    """A policy PATCH that lands while _ensure_init awaits must win."""
    import agents.benchmark.server as server
    import agents.server_utils as server_utils

    initial, after_init = _policy_snapshot(None), _policy_snapshot("no_changes")
    fetch, fetches = _scripted_fetch([initial, after_init])
    ssh = SequenceSSH(
        [SSHResult(exit_code=1)], _key_results("/root/.ssh/id_ed25519.pub", OLD_KEY)
    )
    handlers = _handlers(monkeypatch, ssh)

    async def slow_init(*_args, **_kwargs):
        return None

    monkeypatch.setenv("TICKET_ID", "PERF-INIT-RACE")
    monkeypatch.setattr(server, "fetch_ticket", fetch)
    monkeypatch.setattr(server_utils, "fetch_ticket", fetch)
    monkeypatch.setattr(server, "_ensure_init", slow_init)

    result = await handlers["setup_passwordless_ssh"](
        source="controller.example", targets=["endpoint.example"]
    )

    assert result["status"] == "rejected"
    assert result["reason_code"] == "ssh_key_management_restricted"
    assert fetches["count"] >= 2
    assert ssh.calls == []


@pytest.mark.asyncio
async def test_no_changes_patch_before_append_loop_blocks_authorized_keys(monkeypatch):
    """A PATCH after access checks but before injection must stop the copy."""
    import agents.benchmark.server as server
    import agents.server_utils as server_utils

    snapshots = [
        _policy_snapshot(None),
        _policy_snapshot(None),
        _policy_snapshot("no_changes"),
    ]
    fetch, _ = _scripted_fetch(snapshots)
    ssh = SequenceSSH(
        [SSHResult(exit_code=1)],
        _key_results("/root/.ssh/id_ed25519.pub", OLD_KEY),
    )
    handlers = _handlers(monkeypatch, ssh)

    monkeypatch.setenv("TICKET_ID", "PERF-APPEND-RACE")
    monkeypatch.setattr(server, "fetch_ticket", fetch)
    monkeypatch.setattr(server_utils, "fetch_ticket", fetch)
    monkeypatch.setattr(
        server, "_claim_host_bindings_launch_fence", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        server, "_release_host_bindings_launch_fence", AsyncMock(return_value=None)
    )

    result = await handlers["setup_passwordless_ssh"](
        source="controller.example", targets=["endpoint.example"]
    )

    assert result["status"] == "rejected"
    assert result["reason_code"] == "ssh_key_management_restricted"
    assert not any("authorized_keys" in command for command in _commands(ssh))


@pytest.mark.asyncio
async def test_no_changes_patch_before_each_append_blocks_authorized_keys(monkeypatch):
    """The per-target refresh protects multi-target appends."""
    import agents.benchmark.server as server
    import agents.server_utils as server_utils

    snapshots = [
        _policy_snapshot(None),
        _policy_snapshot(None),
        _policy_snapshot(None),
        _policy_snapshot("no_changes"),
    ]
    fetch, _ = _scripted_fetch(snapshots)
    ssh = SequenceSSH(
        [SSHResult(exit_code=1)],
        _key_results("/root/.ssh/id_ed25519.pub", OLD_KEY),
    )
    handlers = _handlers(monkeypatch, ssh)

    monkeypatch.setenv("TICKET_ID", "PERF-TARGET-RACE")
    monkeypatch.setattr(server, "fetch_ticket", fetch)
    monkeypatch.setattr(server_utils, "fetch_ticket", fetch)
    monkeypatch.setattr(
        server, "_claim_host_bindings_launch_fence", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        server, "_release_host_bindings_launch_fence", AsyncMock(return_value=None)
    )

    result = await handlers["setup_passwordless_ssh"](
        source="controller.example", targets=["endpoint.example"]
    )

    assert result["status"] == "rejected"
    assert result["reason_code"] == "ssh_key_management_restricted"
    assert not any("authorized_keys" in command for command in _commands(ssh))


@pytest.mark.asyncio
async def test_no_changes_patch_during_access_probe_blocks_authorized_keys(monkeypatch):
    """A policy flip during the fake SSH access check stops before injection."""
    import agents.benchmark.server as server
    import agents.server_utils as server_utils

    allow = _policy_snapshot(None)
    restricted = _policy_snapshot("no_changes")
    state = {"restricted": False}

    async def fetch(*_args, **_kwargs):
        return restricted if state["restricted"] else allow

    class FlipOnHostname(SequenceSSH):
        async def run(
            self, host, command, timeout=300, mutating=None, **kwargs
        ) -> SSHResult:
            result = await super().run(
                host, command, timeout=timeout, mutating=mutating, **kwargs
            )
            if "hostname" in command:
                state["restricted"] = True
            return result

    ssh = FlipOnHostname(
        [SSHResult(exit_code=1)],
        _key_results("/root/.ssh/id_ed25519.pub", OLD_KEY),
    )
    handlers = _handlers(monkeypatch, ssh)

    monkeypatch.setenv("TICKET_ID", "PERF-ACCESS-RACE")
    monkeypatch.setattr(server, "fetch_ticket", fetch)
    monkeypatch.setattr(server_utils, "fetch_ticket", fetch)
    monkeypatch.setattr(
        server, "_claim_host_bindings_launch_fence", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        server, "_release_host_bindings_launch_fence", AsyncMock(return_value=None)
    )

    result = await handlers["setup_passwordless_ssh"](
        source="controller.example", targets=["endpoint.example"]
    )

    assert result["status"] == "rejected"
    assert result["reason_code"] == "ssh_key_management_restricted"
    assert not any("authorized_keys" in command for command in _commands(ssh))


class _BlockingInjectSSH(SequenceSSH):
    """Hold the authorized_keys append so a second launch can race it."""

    def __init__(self) -> None:
        super().__init__(
            [SSHResult(exit_code=1), SSHResult(exit_code=1)],
            _key_results("/root/.ssh/id_ed25519.pub", OLD_KEY),
        )
        self.inject_started = asyncio.Event()
        self.release = asyncio.Event()
        self.injects = 0

    async def run_with_progress(self, host, command, **kwargs) -> SSHResult:
        assert "authorized_keys" in command
        self.injects += 1
        self.inject_started.set()
        await self.release.wait()
        return SSHResult(exit_code=0)


def _passwordless_ticket(ticket_id: str) -> dict:
    return {
        "id": ticket_id,
        "custom_fields": {"directives": {"harness": "zathras"}},
    }


def _patch_passwordless_fence(monkeypatch, ticket: dict):
    import agents.benchmark.server as server
    import agents.server_utils as server_utils
    from tests.conftest import InMemoryLaunchFenceClient

    async def fetch(*_args, **_kwargs):
        return ticket

    monkeypatch.setattr(server, "fetch_ticket", fetch)
    monkeypatch.setattr(server_utils, "fetch_ticket", fetch)
    monkeypatch.setenv("TICKET_ID", ticket["id"])
    InMemoryLaunchFenceClient.reset()
    monkeypatch.setattr(
        "providers.execution.AuditedAsyncHTTPClient", InMemoryLaunchFenceClient
    )
    return InMemoryLaunchFenceClient


async def _wait_for_inject_or_failure(task, event, *, timeout=5.0):
    waiter = asyncio.create_task(event.wait())
    done, _ = await asyncio.wait(
        {waiter, task}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
    )
    if event.is_set():
        await asyncio.gather(waiter, return_exceptions=True)
        return
    waiter.cancel()
    await asyncio.gather(waiter, return_exceptions=True)
    if task in done:
        pytest.fail(
            f"passwordless setup ended before its fenced body: {task.result()!r}"
        )
    pytest.fail("passwordless setup did not reach its fenced body in time")


@pytest.mark.asyncio
async def test_concurrent_identical_passwordless_setup_allows_exactly_one(monkeypatch):
    """Two identical setup calls: only the first may change authorized_keys."""
    ticket = _passwordless_ticket("PERF-PW-CONCURRENT")
    client = _patch_passwordless_fence(monkeypatch, ticket)
    ssh = _BlockingInjectSSH()
    handlers = _handlers(monkeypatch, ssh)

    def setup():
        return handlers["setup_passwordless_ssh"](
            source="controller.example", targets=["endpoint.example"]
        )

    first = asyncio.create_task(setup())
    await _wait_for_inject_or_failure(first, ssh.inject_started)

    second = await setup()
    assert second["status"] == "rejected"
    assert second["reason_code"] == "host_bindings_launch_fence_failed"
    assert "reconcile-release" in second["message"]
    assert ssh.injects == 1
    assert len(client.fences) == 1

    ssh.release.set()
    first_result = await asyncio.wait_for(first, timeout=10)
    assert first_result["results"]["endpoint.example"]["status"] == "configured"
    assert client.fences == {}


@pytest.mark.asyncio
async def test_passwordless_fence_identity_binds_the_source_key(monkeypatch):
    """A different source public key yields a different fence identity."""
    ticket = _passwordless_ticket("PERF-PW-KEY-ID")
    client = _patch_passwordless_fence(monkeypatch, ticket)
    ssh = SequenceSSH(
        [
            SSHResult(exit_code=1),
            SSHResult(exit_code=0, stdout="endpoint"),
            SSHResult(exit_code=1),
            SSHResult(exit_code=0, stdout="endpoint"),
        ],
        _key_results("/root/.ssh/id_ed25519.pub", ED25519_KEY),
    )
    handlers = _handlers(monkeypatch, ssh)

    first = await handlers["setup_passwordless_ssh"](
        source="controller.example", targets=["endpoint.example"]
    )
    assert first["results"]["endpoint.example"]["status"] == "configured"

    ssh._results = _key_results("/root/.ssh/id_ed25519.pub", RSA_KEY)
    second = await handlers["setup_passwordless_ssh"](
        source="controller.example", targets=["endpoint.example"]
    )
    assert second["results"]["endpoint.example"]["status"] == "configured"

    launch_ids = [post["launch_id"] for post in client.claim_posts]
    assert len(launch_ids) == 2
    assert launch_ids[0] != launch_ids[1]


@pytest.mark.parametrize("failure", ["timeout", "cancel"])
@pytest.mark.parametrize(
    "operation,marker",
    [
        ("schema", "--schema"),
        ("passwordless", "authorized_keys"),
        ("ioscale", "ssh-keygen"),
    ],
)
async def test_uncertain_ssh_side_effect_keeps_fence(
    monkeypatch, operation, marker, failure
):
    import hashlib
    import json
    from unittest.mock import Mock

    import agents.benchmark.arcaflow_plugin_server as plugin
    import agents.benchmark.server as server
    import agents.server_utils as utils
    from providers.ssh import SSHExecutor
    from providers.ssh import SSHResult as RemoteResult
    from providers.tracing import new_trace_context
    from tests.conftest import MockSkillProvider

    harness = {
        "schema": "arcaflow-plugins",
        "passwordless": "zathras",
        "ioscale": "ioscale",
    }[operation]
    ticket = {
        "id": "PERF-FENCED",
        "status": "executing_benchmark",
        "custom_fields": {
            "directives": {"harness": harness},
            "assigned_hardware_ips": {"controller": "controller.example"},
        },
    }
    client = _patch_passwordless_fence(monkeypatch, ticket)
    monkeypatch.setattr(utils, "assert_ticket_active", AsyncMock(return_value=ticket))
    ssh = SequenceSSH(
        [SSHResult(exit_code=1)], _key_results("/root/.ssh/id_ed25519.pub", OLD_KEY)
    )
    recorder = Mock()
    executor = SSHExecutor(
        trace_context=new_trace_context(ticket_id=ticket["id"]), trace_recorder=recorder
    )

    async def wire(_host, command, **kwargs):
        if command.startswith("mktemp"):
            return RemoteResult("/remote/capture", "", 0)
        assert command.startswith("nohup") and marker in command
        assert ticket["id"] in client.fences
        if failure == "cancel":
            asyncio.get_running_loop().call_soon(asyncio.current_task().cancel)
        return RemoteResult("__PID:97", "", 0)

    executor.run = wire
    commands = []

    async def progress(host, command, *, timeout, **kwargs):
        assert timeout == (120 if operation == "schema" else 300)
        commands.append(command)
        return await executor.run_with_progress(host, command, timeout=0.05, **kwargs)

    monkeypatch.setattr(ssh, "run_with_progress", progress)
    if operation == "schema":
        monkeypatch.setattr(plugin, "_initialized", True)
        monkeypatch.setattr(plugin, "_ssh", ssh)
        monkeypatch.setattr(plugin, "_ticket", ticket)
        monkeypatch.setattr(plugin, "fetch_ticket", AsyncMock(return_value=ticket))
        call = plugin.get_plugin_schema(
            "quay.io/arcalot/arcaflow-plugin-fio:latest", host="controller.example"
        )
    else:
        monkeypatch.setattr(server, "_ticket", ticket)
        provider = MockSkillProvider()
        provider.generic_execution_supported = True
        handlers = make_benchmark_handlers(ssh=ssh, skill_provider=provider)
        if operation == "passwordless":
            call = handlers["setup_passwordless_ssh"](
                source="controller.example", targets=["endpoint.example"]
            )
        else:
            call = handlers["execute_benchmark"](
                controller="controller.example",
                harness=harness,
                run_file={"vm_config": {"storage_class": "storage"}},
            )
    if failure == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await call
    else:
        response = await call
        result = json.loads(response) if isinstance(response, str) else response
        assert result["status"] == "indeterminate"
        assert result["launch_fence_id"] == client.fences[ticket["id"]]["launch_id"]
    assert ticket["id"] in client.fences
    terminal = recorder.record_critical.call_args.args[0]
    assert terminal.lifecycle.state.value == (
        "cancelled" if failure == "cancel" else "timed_out"
    )
    assert terminal.attributes["remote_pid"] == 97
    assert terminal.attributes["remote_run_dir"] == "/remote/capture"
    assert (
        terminal.attributes["command_digest"]
        == hashlib.sha256(commands[0].encode()).hexdigest()
    )


async def test_passwordless_release_rejected_preserves_results(monkeypatch):
    from tests.conftest import FenceTestResponse

    ticket = _passwordless_ticket("PERF-PW-403")
    client = _patch_passwordless_fence(monkeypatch, ticket)
    delete = AsyncMock(return_value=FenceTestResponse(403))
    monkeypatch.setattr(client, "delete", delete)
    ssh = SequenceSSH(
        [SSHResult(exit_code=1), SSHResult(stdout="second"), SSHResult(stdout="first")],
        _key_results("/root/.ssh/id_ed25519.pub", ED25519_KEY),
    )
    result = await _handlers(monkeypatch, ssh)["setup_passwordless_ssh"](
        source="controller.example", targets=["first.example", "second.example"]
    )
    delete.assert_awaited_once()
    assert result["status"] == "indeterminate"
    fence_id = client.fences[ticket["id"]]["launch_id"]
    assert result["launch_fence_id"] == fence_id
    assert (
        f"/tickets/{ticket['id']}/host-bindings/launch-fence/{fence_id}/reconcile-release"
        in result["message"]
    )
    assert result["results"]["first.example"]["status"] == "configured"
    assert result["results"]["second.example"]["status"] == "already_accessible"


async def test_passwordless_uncertain_second_target_preserves_first(monkeypatch):
    from providers.ssh import SSHRemoteOutcomeUncertain

    ticket = _passwordless_ticket("PERF-PW-PENDING")
    client = _patch_passwordless_fence(monkeypatch, ticket)
    ssh = SequenceSSH(
        [SSHResult(exit_code=1), SSHResult(exit_code=1), SSHResult(stdout="first")],
        _key_results("/root/.ssh/id_ed25519.pub", ED25519_KEY),
    )
    ssh.run_with_progress = AsyncMock(
        side_effect=[
            SSHResult(exit_code=0),
            SSHRemoteOutcomeUncertain(97, "/remote/capture"),
        ]
    )
    result = await _handlers(monkeypatch, ssh)["setup_passwordless_ssh"](
        source="controller.example",
        targets=["first", "second"],
        target_ssh_hosts=["first.example", "second.example"],
    )
    assert result["status"] == "indeterminate"
    assert result["launch_fence_id"] == client.fences[ticket["id"]]["launch_id"]
    assert result["results"] == {
        "first": {"status": "configured", "hostname": "first", "message": ""}
    }
    assert result["pending_target"] == "second"
    assert result["pending_ssh_host"] == "second.example"
