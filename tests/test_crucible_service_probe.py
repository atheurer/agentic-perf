"""Tests for the independent Crucible MCP service probe."""

from __future__ import annotations

import os
import shlex
import subprocess
import tempfile

import httpx
import pytest

import providers.crucible_service as service
from providers.crucible_service import CrucibleServiceProbe
from providers.ssh import SSHResult


class _FakeSSH:
    def __init__(self, results: dict[str, SSHResult] | None = None) -> None:
        self.results = results or {}
        self.calls: list[dict[str, object]] = []

    async def run(
        self,
        host: str,
        command: str,
        timeout: int = 30,
        mutating: bool | None = None,
        **_kwargs: object,
    ) -> SSHResult:
        self.calls.append(
            {
                "host": host,
                "command": command,
                "mutating": mutating,
            }
        )
        for pattern, result in self.results.items():
            if pattern in command:
                return result
        return SSHResult(exit_code=0, stdout="", stderr="")


class _FakeHTTP:
    def __init__(
        self,
        *,
        status_code: int = 200,
        exc: Exception | None = None,
        body: str = '{"status":"ok","service":"mcp-server"}',
    ) -> None:
        self.status_code = status_code
        self.exc = exc
        self.body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def get(self, url: str, headers: dict[str, str] | None = None):
        if self.exc is not None:
            raise self.exc
        return httpx.Response(
            self.status_code,
            text=self.body,
            request=httpx.Request("GET", url),
        )


def _patch_http(monkeypatch, *, status_code=200, exc=None, body=None):
    kwargs = {"status_code": status_code, "exc": exc}
    if body is not None:
        kwargs["body"] = body
    monkeypatch.setattr(
        service,
        "AuditedAsyncHTTPClient",
        lambda **_kwargs: _FakeHTTP(**kwargs),
    )


def _run_bounded_log_command(command: str) -> subprocess.CompletedProcess[str]:
    with tempfile.TemporaryDirectory() as temp_dir:
        env = {**os.environ, "TMPDIR": temp_dir}
        result = subprocess.run(
            ["bash", "-c", service._bounded_log_command(command)],
            capture_output=True,
            text=True,
            env=env,
            timeout=5,
        )
        assert os.listdir(temp_dir) == []
        return result


@pytest.mark.asyncio
async def test_probe_healthy(monkeypatch) -> None:
    ssh = _FakeSSH(
        {
            "ss -ltnp": SSHResult(exit_code=0, stdout="LISTEN 0 1 *:8889", stderr=""),
            "podman inspect": SSHResult(
                exit_code=0,
                stdout='{"Status":"running"}',
                stderr="",
            ),
        }
    )
    _patch_http(monkeypatch)
    probe = CrucibleServiceProbe(ssh, ticket_id="PERF-TEST")

    result = await probe.probe("controller.example", token="token")

    assert result["classification"] == "healthy"
    assert result["healthy"] is True
    assert result["listener"]["listening"] is True
    assert result["container"]["state"] == {"Status": "running"}


@pytest.mark.asyncio
async def test_probe_service_unavailable(monkeypatch) -> None:
    ssh = _FakeSSH(
        {
            "ss -ltnp": SSHResult(exit_code=0, stdout="", stderr=""),
            "podman inspect": SSHResult(
                exit_code=0,
                stdout='{"Status":"exited"}',
                stderr="",
            ),
        }
    )
    _patch_http(monkeypatch, exc=httpx.ConnectError("connection refused"))
    probe = CrucibleServiceProbe(ssh, ticket_id="PERF-TEST")

    result = await probe.probe("controller.example", token="token")

    assert result["classification"] == "service_unavailable"
    assert result["listener"]["listening"] is False
    assert "podman restart" in result["remediation"]


@pytest.mark.asyncio
async def test_probe_request_rejected(monkeypatch) -> None:
    ssh = _FakeSSH(
        {
            "ss -ltnp": SSHResult(exit_code=0, stdout="LISTEN", stderr=""),
            "podman inspect": SSHResult(
                exit_code=0,
                stdout='{"Status":"running"}',
                stderr="",
            ),
        }
    )
    _patch_http(monkeypatch, status_code=401)
    probe = CrucibleServiceProbe(ssh, ticket_id="PERF-TEST")

    result = await probe.probe("controller.example", token="token")

    assert result["classification"] == "request_rejected"
    assert result["health"]["http_status"] == 401


@pytest.mark.asyncio
async def test_logs_prefers_podman_and_redacts() -> None:
    ssh = _FakeSSH(
        {
            "podman logs": SSHResult(
                exit_code=0,
                stdout="line one\nBearer SECRET-TOKEN\n",
                stderr="",
            )
        }
    )
    probe = CrucibleServiceProbe(ssh, ticket_id="PERF-TEST")

    result = await probe.logs("controller.example", lines=10)

    assert result["status"] == "ok"
    assert result["source"] == "podman_logs"
    assert "SECRET-TOKEN" not in result["output"]


@pytest.mark.asyncio
async def test_logs_reports_privilege_unavailable() -> None:
    ssh = _FakeSSH(
        {
            "podman logs": SSHResult(
                exit_code=1,
                stdout="",
                stderr="Error: permission denied",
            ),
            "journalctl": SSHResult(
                exit_code=1,
                stdout="",
                stderr="No journal files were opened",
            ),
            "tail -n": SSHResult(
                exit_code=1,
                stdout="",
                stderr="No such file or directory",
            ),
        }
    )
    probe = CrucibleServiceProbe(ssh, ticket_id="PERF-TEST")

    result = await probe.logs("controller.example", lines=10)

    assert result["status"] == "privilege_unavailable"
    assert {item["source"] for item in result["attempts"]} == {
        "podman_logs",
        "journalctl",
        "audit_log",
        "crucible_log",
    }


def test_bounded_log_command_success() -> None:
    result = _run_bounded_log_command("printf sample-log")

    assert result.returncode == 0
    assert result.stdout == "sample-log"
    assert result.stderr == ""


def test_bounded_log_command_preserves_producer_failure() -> None:
    command = "sh -c 'printf sample-stderr >&2; exit 7'"
    result = _run_bounded_log_command(command)

    assert result.returncode == 7
    assert result.stdout == ""
    assert result.stderr == "sample-stderr"


def test_bounded_log_command_missing_source(tmp_path) -> None:
    missing = tmp_path / "missing"
    command = f"cat {shlex.quote(str(missing))}"
    result = _run_bounded_log_command(command)

    assert result.returncode == 1
    assert result.stdout == ""
    assert "No such file or directory" in result.stderr


def test_bounded_log_command_reports_failed_temporary_file_creation() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        env = {**os.environ, "TMPDIR": os.path.join(temp_dir, "missing")}
        result = subprocess.run(
            ["bash", "-c", service._bounded_log_command("printf should-not-run")],
            capture_output=True,
            text=True,
            env=env,
            timeout=5,
        )

        assert result.returncode == 125
        assert result.stdout == ""
        assert "failed to create temporary stderr file" in result.stderr
        assert os.listdir(temp_dir) == []


def test_bounded_log_command_truncates_oversized_output_and_handles_sigpipe() -> None:
    result = _run_bounded_log_command("yes")

    assert result.returncode == 0
    assert len(result.stdout.encode()) == service._MAX_LOG_BYTES
    assert result.stdout.startswith("y\n")


@pytest.mark.asyncio
async def test_restart_requires_approval() -> None:
    ssh = _FakeSSH()
    probe = CrucibleServiceProbe(ssh, ticket_id="PERF-TEST")

    result = await probe.restart("controller.example", approval_granted=False)

    assert result["status"] == "rejected"
    assert result["reason"] == "approval_required"
    assert ssh.calls == []


@pytest.mark.asyncio
async def test_restart_requires_root(monkeypatch) -> None:
    ssh = _FakeSSH(
        {
            "id -u": SSHResult(exit_code=0, stdout="1000\n", stderr=""),
        }
    )
    probe = CrucibleServiceProbe(ssh, ticket_id="PERF-TEST")

    async def initial_probe(*_args, **_kwargs):
        return {"classification": "service_unavailable"}

    monkeypatch.setattr(probe, "probe", initial_probe)

    result = await probe.restart(
        "controller.example",
        approval_granted=True,
        token="token",
    )

    assert result["status"] == "rejected"
    assert result["reason"] == "root_ssh_required"
    assert not any("podman restart" in call["command"] for call in ssh.calls)


@pytest.mark.asyncio
async def test_restart_runs_mutation_and_reprobes(monkeypatch) -> None:
    ssh = _FakeSSH(
        {
            "id -u": SSHResult(exit_code=0, stdout="0\n", stderr=""),
            "podman restart": SSHResult(exit_code=0, stdout="restarted", stderr=""),
        }
    )
    probe = CrucibleServiceProbe(ssh, ticket_id="PERF-TEST")
    classifications = ["service_unavailable", "healthy"]

    async def sequenced_probe(*_args, **_kwargs):
        return {"classification": classifications.pop(0)}

    monkeypatch.setattr(probe, "probe", sequenced_probe)

    result = await probe.restart(
        "controller.example",
        approval_granted=True,
        token="token",
    )

    assert result["status"] == "ok"
    restart_calls = [
        call for call in ssh.calls if "podman restart" in str(call["command"])
    ]
    assert restart_calls
    assert restart_calls[0]["mutating"] is True


@pytest.mark.asyncio
async def test_restart_reports_mutation_failed_even_if_probe_healthy(
    monkeypatch,
) -> None:
    ssh = _FakeSSH(
        {
            "id -u": SSHResult(exit_code=0, stdout="0\n", stderr=""),
            "podman restart": SSHResult(exit_code=1, stdout="", stderr="denied"),
            "crucible start mcp-server": SSHResult(
                exit_code=1, stdout="", stderr="denied"
            ),
        }
    )
    probe = CrucibleServiceProbe(ssh, ticket_id="PERF-TEST")
    classifications = ["service_unavailable", "healthy"]

    async def sequenced_probe(*_args, **_kwargs):
        return {"classification": classifications.pop(0)}

    monkeypatch.setattr(probe, "probe", sequenced_probe)

    result = await probe.restart(
        "controller.example",
        approval_granted=True,
        token="token",
    )

    assert result["status"] == "mutation_failed"
    assert result["mutation_ok"] is False
    assert result["verified"] is True


@pytest.mark.asyncio
async def test_restart_waits_for_readiness(monkeypatch) -> None:
    ssh = _FakeSSH(
        {
            "id -u": SSHResult(exit_code=0, stdout="0\n", stderr=""),
            "podman restart": SSHResult(exit_code=0, stdout="restarted", stderr=""),
        }
    )
    probe = CrucibleServiceProbe(ssh, ticket_id="PERF-TEST")
    checks = {"count": 0}

    async def delayed_probe(*_args, **_kwargs):
        checks["count"] += 1
        return {
            "classification": (
                "service_unavailable" if checks["count"] == 1 else "healthy"
            )
        }

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(probe, "probe", delayed_probe)
    monkeypatch.setattr(service.asyncio, "sleep", no_sleep)

    result = await probe.restart(
        "controller.example",
        approval_granted=True,
        token="token",
    )

    assert result["status"] == "ok"
    assert checks["count"] == 2


@pytest.mark.asyncio
async def test_restart_timeout_does_not_run_fallback(monkeypatch) -> None:
    calls: list[str] = []

    class _SSH:
        async def run(self, host, command, timeout=30, mutating=None, **kwargs):
            calls.append(command)
            if command == "id -u":
                return SSHResult(exit_code=0, stdout="0\n", stderr="")
            raise TimeoutError("ssh timed out")

    probe = CrucibleServiceProbe(_SSH(), ticket_id="PERF-TEST")
    classifications = ["service_unavailable", "healthy"]

    async def sequenced_probe(*_args, **_kwargs):
        return {"classification": classifications.pop(0)}

    monkeypatch.setattr(probe, "probe", sequenced_probe)

    result = await probe.restart(
        "controller.example",
        approval_granted=True,
        token="token",
    )

    assert result["status"] == "indeterminate"
    assert len(calls) == 2
    assert "podman restart" in calls[1]
    assert not any("crucible start" in command for command in calls)
