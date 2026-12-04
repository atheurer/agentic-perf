from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agents.benchmark import server
from agents.mcp_client import MCPToolCallError

RUN_ID = "prior-iperf-run"
RUN_ROOT = "/srv/crucible-data/runs"
RUN_PATH = f"{RUN_ROOT}/iperf--2026-12-03--{RUN_ID}"
RUNFILE = json.dumps(
    {
        "endpoints": [
            {
                "type": "remotehosts",
                "remotes": [
                    {
                        "engines": [{"role": "client"}],
                        "config": {
                            "host": "10.0.0.21",
                            "settings": {
                                "interface": "ens5",
                                "password": "hunter2-secret",
                            },
                        },
                    },
                    {
                        "engines": [{"role": "server"}],
                        "config": {"host": "10.0.0.22", "settings": {}},
                    },
                ],
            }
        ]
    },
    separators=(",", ":"),
)


def _ticket() -> dict:
    return {
        "id": "PERF-RUN-REFS",
        "status": "executing_benchmark",
        "custom_fields": {
            "run_id": RUN_ID,
            "assigned_hardware_ips": {"controller": "controller.example.test"},
            "host_bindings": {
                "H1": {
                    "host": "controller.example.test",
                    "roles": ["controller"],
                }
            },
        },
    }


class _RunAdapter:
    def __init__(
        self,
        *,
        listing_available: bool = True,
        local_summary: dict | None = None,
    ):
        self.listing_available = listing_available
        self.local_summary = local_summary
        self.calls: list[tuple[str, dict]] = []

    async def call_tool(self, name: str, arguments: dict) -> str:
        self.calls.append((name, arguments))
        if name == "get_run_summary":
            raise RuntimeError("unknown mcp job")
        if name == "get_local_run_summary":
            if self.local_summary is not None:
                return json.dumps(self.local_summary)
            raise RuntimeError("result-summary unavailable for failed run")
        if name == "list_local_runs":
            if not self.listing_available:
                raise OSError("MCP list unavailable")
            return json.dumps(
                {
                    "runs": [{"run_id": RUN_ID, "path": RUN_PATH, "status": "failed"}],
                    "complete": True,
                    "next_offset": None,
                }
            )
        raise AssertionError(f"unexpected Crucible call {name}")


class _SSH:
    def __init__(self, *, use_mcp_listing: bool = True, summary: dict | None = None):
        self.calls = []
        self.use_mcp_listing = use_mcp_listing
        self.summary = summary
        self.raw = RUNFILE.encode("utf-8")
        self.digest = hashlib.sha256(self.raw).hexdigest()

    async def run(self, host, command, *, timeout, mutating):
        self.calls.append((host, command, timeout, mutating))
        if "result-summary.json" in command:
            response = (
                {"summary": self.summary}
                if self.summary is not None
                else {"error": "summary_missing"}
            )
        elif "rickshaw-run.json" in command:
            response = {
                "complete": True,
                "runs": [{"run_id": RUN_ID, "path": RUN_PATH, "status": "failed"}],
                "run_root": RUN_ROOT,
                "scanned": 1,
            }
        elif "config/run-file.json" in command:
            offset, limit = map(int, command.rsplit(" ", 2)[-2:])
            page = self.raw[offset : offset + limit]
            while page:
                try:
                    page_text = page.decode("utf-8")
                    break
                except UnicodeDecodeError as exc:
                    page = page[: exc.start]
            else:
                page_text = ""
            next_offset = offset + len(page)
            response = {
                "runfile": page_text,
                "file_size": len(self.raw),
                "sha256": self.digest,
                "offset": offset,
                "next_offset": next_offset if next_offset < len(self.raw) else None,
            }
        else:
            response = {"run_root": RUN_ROOT}
        return SimpleNamespace(exit_code=0, stdout=json.dumps(response), stderr="")


class _PersistClient:
    def __init__(self, updated_ticket: dict, *, fail: bool = False):
        self.updated_ticket = updated_ticket
        self.fail = fail
        self.body = None
        self.url = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def patch(self, url, *, json):
        self.url = url
        self.body = json
        if self.fail:
            raise RuntimeError("state store unavailable")
        return SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: self.updated_ticket,
        )


@pytest.fixture
def initialized_benchmark(monkeypatch):
    ticket = _ticket()
    adapter = _RunAdapter(listing_available=False)
    ssh = _SSH()
    monkeypatch.setenv("TICKET_ID", ticket["id"])
    monkeypatch.setattr(server, "_ticket", ticket)
    monkeypatch.setattr(server, "_crucible_mcp", adapter)
    monkeypatch.setattr(server, "_ssh", ssh)
    monkeypatch.setattr(server, "_require_tool_owner", AsyncMock())
    monkeypatch.setattr(
        "agents.server_utils.assert_ticket_active",
        AsyncMock(side_effect=[ticket, ticket]),
    )
    return ticket, adapter, ssh


@pytest.mark.asyncio
async def test_run_summary_reads_failed_historical_runfile_after_mcp_listing_failure(
    initialized_benchmark,
):
    ticket, adapter, ssh = initialized_benchmark
    result = json.loads(
        await server.get_run_summary(
            controller_ref="H1",
            requested_details=["runfile"],
            runfile_max_bytes=4000,
        )
    )

    assert result["status"] == "ok"
    assert "summary_status" not in result
    assert result["run_status"] == "failed"
    assert result["runfile_status"] == "available"
    assert '"host":"10.0.0.21"' in result["runfile"]["content"]
    assert "hunter2-secret" not in result["runfile"]["content"]
    assert '"password":"[REDACTED:sensitive_key]"' in result["runfile"]["content"]
    assert [name for name, _args in adapter.calls] == ["list_local_runs"]
    assert all(call[0] == "controller.example.test" for call in ssh.calls)


@pytest.mark.asyncio
async def test_summary_only_falls_back_to_historical_result_summary(
    initialized_benchmark,
):
    ticket, adapter, _ssh = initialized_benchmark
    ticket["description"] = f"Run historical benchmark {RUN_ID}."

    result = json.loads(await server.get_run_summary(controller_ref="H1"))

    assert result["status"] == "partial"
    assert result["identifier_type"] == "historical_run"
    assert result["run_status"] == "failed"
    assert result["summary_status"] == "unavailable"
    assert "no run/result-summary.json" in result["summary_error"]
    assert [name for name, _args in adapter.calls] == [
        "get_run_summary",
        "list_local_runs",
        "get_local_run_summary",
    ]


@pytest.mark.asyncio
async def test_summary_only_uses_ssh_result_summary_when_mcp_is_unavailable(
    initialized_benchmark, monkeypatch
):
    ticket, _adapter, _ssh = initialized_benchmark
    ticket["description"] = f"Run historical benchmark {RUN_ID}."
    raw_summary = {
        "status": "status-from-file",
        "run_status": "run-status-from-file",
        "run_id": "run-id-from-file",
        "runs": [{"throughput": 84}],
    }
    ssh = _SSH(summary=raw_summary)
    monkeypatch.setattr(server, "_crucible_mcp", None)
    monkeypatch.setattr(server, "_ssh", ssh)

    result = json.loads(await server.get_run_summary(controller_ref="H1"))

    assert result["status"] == "ok"
    assert result["run_id"] == RUN_ID
    assert result["identifier_type"] == "historical_run"
    assert result["run_status"] == "failed"
    assert result["summary_status"] == "available"
    assert result["summary"] == raw_summary
    assert "summary_error" not in result
    assert any("result-summary.json" in call[1] for call in ssh.calls)


@pytest.mark.asyncio
async def test_summary_only_returns_successful_historical_result(
    initialized_benchmark, monkeypatch
):
    _ticket, _adapter, _ssh = initialized_benchmark
    adapter = _RunAdapter(local_summary={"summary": {"throughput": 42}})
    monkeypatch.setattr(server, "_crucible_mcp", adapter)

    result = json.loads(await server.get_run_summary(controller_ref="H1"))

    assert result["status"] == "ok"
    assert result["identifier_type"] == "historical_run"
    assert result["run_status"] == "failed"
    assert result["summary_status"] == "available"
    assert result["summary"] == {"throughput": 42}


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_kind", ["transport", "structured"])
async def test_summary_preserves_mcp_failure_when_no_historical_run_is_found(
    initialized_benchmark, monkeypatch, failure_kind
):
    ticket, _adapter, _ssh = initialized_benchmark

    class FailedSummaryAdapter:
        async def call_tool(self, name, _arguments):
            if name == "get_run_summary":
                if failure_kind == "transport":
                    raise OSError("connection refused")
                raise MCPToolCallError(
                    json.dumps(
                        {
                            "category": "framework",
                            "code": "summary_backend_failed",
                            "message": "summary backend failed",
                        }
                    ),
                    "intentional_agent_retry",
                )
            if name == "list_local_runs":
                return json.dumps({"runs": [], "complete": True})
            raise AssertionError(f"unexpected MCP tool {name}")

    class NoMatchSSH(_SSH):
        async def run(self, host, command, *, timeout, mutating):
            if "rickshaw-run.json" in command:
                self.calls.append((host, command, timeout, mutating))
                response = {
                    "complete": True,
                    "runs": [],
                    "run_root": RUN_ROOT,
                    "scanned": 0,
                }
                return SimpleNamespace(
                    exit_code=0, stdout=json.dumps(response), stderr=""
                )
            return await super().run(host, command, timeout=timeout, mutating=mutating)

    ticket["description"] = f"Run historical benchmark {RUN_ID}."
    monkeypatch.setattr(server, "_crucible_mcp", FailedSummaryAdapter())
    monkeypatch.setattr(server, "_ssh", NoMatchSSH())

    result = json.loads(await server.get_run_summary(controller_ref="H1"))

    assert result["status"] == "error"
    assert result["run_id"] == RUN_ID
    if failure_kind == "transport":
        assert result["reason_code"] == "mcp_transport_error"
        assert result["error_type"] == "OSError"
    else:
        assert result["reason_code"] == "summary_backend_failed"
        assert result["message"] == "summary backend failed"
        assert result["mcp_error"]["category"] == "framework"


@pytest.mark.asyncio
async def test_historical_summary_error_is_ticket_redacted(
    initialized_benchmark, monkeypatch
):
    ticket, _adapter, _ssh = initialized_benchmark

    class SummaryErrorAdapter(_RunAdapter):
        async def call_tool(self, name, arguments):
            if name == "get_local_run_summary":
                raise MCPToolCallError(
                    json.dumps(
                        {
                            "category": "user",
                            "code": "result_unavailable",
                            "message": "Authorization: Bearer summary-bearer-secret",
                            "details": {"password": "summary-password-secret"},
                        }
                    ),
                    "intentional_agent_retry",
                )
            return await super().call_tool(name, arguments)

    from providers.redaction import Redactor

    redactor = Redactor()
    redactor.register("PERF-RUN-REFS", "summary_secret", "summary-registered-secret")
    monkeypatch.setattr(
        "providers.redaction.get_shared_redactor",
        lambda: redactor,
    )
    ticket["description"] = f"Run historical benchmark {RUN_ID}."
    monkeypatch.setattr(server, "_crucible_mcp", SummaryErrorAdapter())
    monkeypatch.setattr(server, "_ssh", None)

    result = json.loads(await server.get_run_summary(controller_ref="H1"))
    rendered = json.dumps(result)

    assert result["status"] == "partial"
    assert result["summary_error_code"] == "result_unavailable"
    assert "Authorization:" in result["summary_error"]
    assert "summary-bearer-secret" not in result["summary_error"]
    assert result["summary_mcp_error"]["details"]["password"] == (
        "[REDACTED:sensitive_key]"
    )
    assert "summary-bearer-secret" not in rendered
    assert "summary-password-secret" not in rendered


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_persist", [False, True])
async def test_registry_update_registers_host_refs_only_after_successful_cas(
    initialized_benchmark, monkeypatch, fail_persist
):
    ticket, _adapter, ssh = initialized_benchmark
    ticket["description"] = f"Reuse the historical run {RUN_ID}."
    updated_ticket = json.loads(json.dumps(ticket))
    captured_audit = []
    client = _PersistClient(updated_ticket, fail=fail_persist)
    monkeypatch.setattr(
        "providers.execution.http.AuditedAsyncHTTPClient",
        lambda **_kwargs: client,
    )
    monkeypatch.setattr(
        "agents.server_utils.emit_private_tool_audit_event",
        lambda *args, **kwargs: captured_audit.append(kwargs["data"]),
    )

    result = json.loads(await server.update_registry_from_run_id(controller_ref="H1"))
    if fail_persist:
        assert result["status"] == "failed"
        assert result["reason_code"] == "host_binding_persistence_failed"
        assert server._ticket is ticket
        assert not captured_audit
    else:
        assert result["status"] == "ok"
        assert result["source"]["identity_status"] == "historical_run_intent"
        assert result["endpoints"] == [
            {
                "host_ref": "H2",
                "roles": ["client"],
                "identity_status": "historical_run_intent",
            },
            {
                "host_ref": "H3",
                "roles": ["server"],
                "identity_status": "historical_run_intent",
            },
        ]
        assert client.url.endswith("/PERF-RUN-REFS/host-bindings")
        assert client.body["source"] == "crucible_run_config"
        assert (
            client.body["expected_bindings"] == ticket["custom_fields"]["host_bindings"]
        )
        assert "10.0.0.21" not in json.dumps(result)
        assert "10.0.0.21" not in json.dumps(captured_audit)
        assert captured_audit[0]["identity_status"] == "historical_run_intent"
        assert any("rickshaw-run.json" in call[1] for call in ssh.calls)
