"""Tests for the independent Crucible MCP service probe."""

from __future__ import annotations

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
        }
    )
    probe = CrucibleServiceProbe(ssh, ticket_id="PERF-TEST")

    result = await probe.logs("controller.example", lines=10)

    assert result["status"] == "privilege_unavailable"
    assert {item["source"] for item in result["attempts"]} == {
        "podman_logs",
        "journalctl",
    }


@pytest.mark.asyncio
async def test_restart_requires_approval() -> None:
    ssh = _FakeSSH()
    probe = CrucibleServiceProbe(ssh, ticket_id="PERF-TEST")

    result = await probe.restart("controller.example", approval_granted=False)

    assert result["status"] == "rejected"
    assert result["reason"] == "approval_required"
    assert ssh.calls == []


@pytest.mark.asyncio
async def test_restart_runs_mutation_and_reprobes(monkeypatch) -> None:
    ssh = _FakeSSH(
        {
            "podman restart": SSHResult(exit_code=0, stdout="restarted", stderr=""),
            "ss -ltnp": SSHResult(exit_code=0, stdout="LISTEN", stderr=""),
            "podman inspect": SSHResult(
                exit_code=0,
                stdout='{"Status":"running"}',
                stderr="",
            ),
        }
    )
    _patch_http(monkeypatch)
    probe = CrucibleServiceProbe(ssh, ticket_id="PERF-TEST")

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
    assert result["probe"]["classification"] == "healthy"


@pytest.mark.asyncio
async def test_probe_wedged_listener_is_ambiguous(monkeypatch) -> None:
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
    _patch_http(monkeypatch, exc=httpx.ReadTimeout("read timed out"))
    probe = CrucibleServiceProbe(ssh, ticket_id="PERF-TEST")

    result = await probe.probe("controller.example", token="token")

    assert result["classification"] == "ambiguous_after_send"
    assert result["listener"]["listening"] is True


@pytest.mark.asyncio
async def test_probe_failed_listener_probe_is_unknown(monkeypatch) -> None:
    ssh = _FakeSSH(
        {
            "ss -ltnp": SSHResult(exit_code=1, stdout="", stderr="ss failed"),
            "podman inspect": SSHResult(
                exit_code=0, stdout='{"Status":"running"}', stderr=""
            ),
        }
    )
    _patch_http(monkeypatch, exc=httpx.ConnectError("connection refused"))
    probe = CrucibleServiceProbe(ssh, ticket_id="PERF-TEST")

    result = await probe.probe("controller.example", token="token")

    assert result["listener"]["listening"] is None
    assert result["classification"] == "ambiguous_after_send"


@pytest.mark.asyncio
async def test_probe_container_privilege_unavailable(monkeypatch) -> None:
    ssh = _FakeSSH(
        {
            "ss -ltnp": SSHResult(exit_code=0, stdout="", stderr=""),
            "podman inspect": SSHResult(
                exit_code=1,
                stdout="",
                stderr="Error: permission denied",
            ),
        }
    )
    _patch_http(monkeypatch, exc=httpx.ConnectError("connection refused"))
    probe = CrucibleServiceProbe(ssh, ticket_id="PERF-TEST")

    result = await probe.probe("controller.example", token="token")

    assert result["container"]["status"] == "privilege_unavailable"
    assert result["classification"] == "service_unavailable"


@pytest.mark.asyncio
async def test_restart_reports_mutation_failed_even_if_probe_healthy(
    monkeypatch,
) -> None:
    ssh = _FakeSSH(
        {
            "podman restart": SSHResult(exit_code=1, stdout="", stderr="denied"),
            "crucible start mcp-server": SSHResult(
                exit_code=1, stdout="", stderr="denied"
            ),
        }
    )
    probe = CrucibleServiceProbe(ssh, ticket_id="PERF-TEST")

    async def healthy_probe(*_args, **_kwargs):
        return {"classification": "healthy"}

    monkeypatch.setattr(probe, "probe", healthy_probe)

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
            "podman restart": SSHResult(exit_code=0, stdout="restarted", stderr=""),
        }
    )
    probe = CrucibleServiceProbe(ssh, ticket_id="PERF-TEST")
    checks = {"count": 0}

    async def delayed_probe(*_args, **_kwargs):
        checks["count"] += 1
        return {
            "classification": "healthy"
            if checks["count"] >= 2
            else "service_unavailable"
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
async def test_unrelated_2xx_is_not_verified_healthy(monkeypatch) -> None:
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
    _patch_http(monkeypatch, status_code=200, body="not crucible")
    probe = CrucibleServiceProbe(ssh, ticket_id="PERF-TEST")

    result = await probe.probe("controller.example", token="token")

    assert result["classification"] == "service_unavailable"


@pytest.mark.asyncio
async def test_http_429_is_rejected_not_outage(monkeypatch) -> None:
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
    _patch_http(monkeypatch, status_code=429)
    probe = CrucibleServiceProbe(ssh, ticket_id="PERF-TEST")

    result = await probe.probe("controller.example", token="token")

    assert result["classification"] == "request_rejected"


@pytest.mark.asyncio
async def test_restart_timeout_does_not_run_fallback(monkeypatch) -> None:
    class _TimeoutSSH(_FakeSSH):
        async def run(self, host, command, timeout=30, mutating=None, **kwargs):
            self.calls.append({"host": host, "command": command, "mutating": mutating})
            raise TimeoutError("ssh timed out")

    ssh = _TimeoutSSH()
    probe = CrucibleServiceProbe(ssh, ticket_id="PERF-TEST")

    async def healthy_probe(*_args, **_kwargs):
        return {"classification": "healthy"}

    monkeypatch.setattr(probe, "probe", healthy_probe)

    result = await probe.restart(
        "controller.example",
        approval_granted=True,
        token="token",
    )

    assert result["status"] == "indeterminate"
    assert len(ssh.calls) == 1
