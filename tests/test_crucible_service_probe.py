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
    def __init__(self, *, status_code: int = 200, exc: Exception | None = None) -> None:
        self.status_code = status_code
        self.exc = exc

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def get(self, url: str, headers: dict[str, str] | None = None):
        if self.exc is not None:
            raise self.exc
        return httpx.Response(
            self.status_code,
            text='{"status":"ok","service":"mcp-server"}',
            request=httpx.Request("GET", url),
        )


def _patch_http(monkeypatch, *, status_code=200, exc=None):
    monkeypatch.setattr(
        service,
        "AuditedAsyncHTTPClient",
        lambda **_kwargs: _FakeHTTP(status_code=status_code, exc=exc),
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
