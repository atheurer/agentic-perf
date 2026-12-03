"""Tests for scoped benchmark controller diagnostics."""

from __future__ import annotations

import json

import pytest

import agents.benchmark.server as benchmark
from providers.ssh import SSHResult


class _FakeSSH:
    def __init__(self, *, oom: str = "") -> None:
        self.oom = oom
        self.calls: list[str] = []

    async def run(self, host, command, timeout=30, mutating=None, **kwargs):
        self.calls.append(command)
        if "journalctl --since" in command:
            return SSHResult(exit_code=0, stdout="opensearch service log", stderr="")
        if "dmesg" in command:
            return SSHResult(exit_code=0, stdout=self.oom, stderr="")
        if "journalctl -k" in command:
            return SSHResult(exit_code=0, stdout=self.oom, stderr="")
        if "podman inspect" in command:
            return SSHResult(
                exit_code=0,
                stdout="opensearch 1073741824 running",
                stderr="",
            )
        if "ls -d /var/lib/crucible/run" in command:
            return SSHResult(
                exit_code=0,
                stdout="/var/lib/crucible/run/run-123\n",
                stderr="",
            )
        return SSHResult(exit_code=0, stdout="", stderr="")


class _FakeProbe:
    classification = "healthy"

    async def probe(self, controller, **kwargs):
        return {"classification": self.classification}

    async def logs(self, controller, **kwargs):
        return {"status": "ok", "source": "podman_logs", "output": "mcp log"}


class _FakeAdapter:
    controller = "controller.example"

    def endpoint(self) -> str:
        return "https://controller.example:9443/mcp"

    async def bearer_token(self) -> str:
        return "token"

    def trust(self) -> bool:
        return True

    async def call_tool(self, name, arguments):
        assert name == "reindex_run"
        assert arguments == {"mcp_job_id": "run-123"}
        return '{"status":"queued"}'


@pytest.fixture(autouse=True)
def _base(monkeypatch):
    monkeypatch.setattr(benchmark, "_initialized", True)
    monkeypatch.setattr(benchmark, "_ticket", {"id": "PERF-TEST"})
    monkeypatch.setattr(benchmark, "_controller_host", lambda: "controller.example")
    monkeypatch.setattr(benchmark, "_ssh", _FakeSSH())


@pytest.mark.asyncio
async def test_diagnostics_classify_indexing_failure(monkeypatch):
    ssh = _FakeSSH(oom="Out of memory: Killed process 123 (opensearch) total-vm:1kB")
    monkeypatch.setattr(benchmark, "_ssh", ssh)
    monkeypatch.setattr(benchmark, "_crucible_mcp", _FakeAdapter())
    monkeypatch.setattr(
        benchmark,
        "CrucibleServiceProbe",
        lambda *_args, **_kwargs: _FakeProbe(),
    )

    result = json.loads(
        await benchmark.get_controller_diagnostics(
            "controller.example",
            run_id="run-123",
        )
    )

    assert result["classification"] == "indexing_failure"
    assert result["evidence"]["run_dir_preserved"] is True
    assert "opensearch" in result["evidence"]["oom_records"]
    assert result["evidence"]["service_memory"]


@pytest.mark.asyncio
async def test_diagnostics_classify_controller_service_failure(monkeypatch):
    class _Probe(_FakeProbe):
        classification = "service_unavailable"

    monkeypatch.setattr(benchmark, "_crucible_mcp", _FakeAdapter())
    monkeypatch.setattr(
        benchmark,
        "CrucibleServiceProbe",
        lambda *_args, **_kwargs: _Probe(),
    )

    result = json.loads(
        await benchmark.get_controller_diagnostics("controller.example")
    )

    assert result["classification"] == "controller_service_failure"


@pytest.mark.asyncio
async def test_diagnostics_reject_controller_mismatch():
    result = json.loads(await benchmark.get_controller_diagnostics("other.example"))

    assert result["status"] == "error"
    assert result["reason"] == "controller_mismatch"


@pytest.mark.asyncio
async def test_reindex_requires_confirmation():
    result = json.loads(
        await benchmark.reindex_benchmark_run("controller.example", "run-123")
    )

    assert result["status"] == "rejected"
    assert result["reason"] == "confirmation_required"


@pytest.mark.asyncio
async def test_reindex_calls_crucible_tool(monkeypatch):
    monkeypatch.setattr(benchmark, "_crucible_mcp", _FakeAdapter())
    monkeypatch.setattr(benchmark, "_ssh", _FakeSSH())

    result = json.loads(
        await benchmark.reindex_benchmark_run(
            "controller.example",
            "run-123",
            confirm=True,
        )
    )

    assert result["status"] == "ok"
    assert result["run_dir"] == "/var/lib/crucible/run/run-123"
