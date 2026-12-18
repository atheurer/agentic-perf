from __future__ import annotations

import json
from typing import Any

import pytest

import agents.analyze.server as analyze
import agents.crucible_tools as ct
import agents.review.server as review
from agents.crucible_mcp import CrucibleMCPError


def _ticket(
    controller: str | None = None, *, bindings: dict | None = None
) -> dict[str, Any]:
    fields: dict[str, Any] = {"host_bindings": bindings}
    if controller is not None:
        fields["crucible_controller_context"] = {"host": controller}
    return {
        "id": "PERF-TEST1",
        "description": "Inspect run j1",
        "custom_fields": fields,
    }


def test_registry_controller_unique_single_role():
    ticket = _ticket(
        bindings={"h1": {"role": "controller", "ssh_host": "ctl-1.example.com"}}
    )
    assert ct.registry_controller(ticket) == "ctl-1.example.com"


def test_registry_controller_roles_list_and_trailing_dot():
    ticket = _ticket(
        bindings={
            "h1": {"roles": ["client"], "role": None},
            "h2": {"roles": ["server", "Controller"], "ssh_host": "CTL-2.example.com."},
        }
    )
    assert ct.registry_controller(ticket) == "CTL-2.example.com"


def test_registry_controller_ambiguous_two_controllers():
    ticket = _ticket(
        bindings={
            "h1": {"role": "controller", "ssh_host": "a.example.com"},
            "h2": {"role": "controller", "ssh_host": "b.example.com"},
        }
    )
    assert ct.registry_controller(ticket) is None


def test_registry_controller_no_controller_binding():
    ticket = _ticket(bindings={"h1": {"role": "server", "ssh_host": "s.example.com"}})
    assert ct.registry_controller(ticket) is None


def test_assigned_prefers_assignment_fields():
    ticket = _ticket(
        "assigned.example.com",
        bindings={"h1": {"role": "controller", "ssh_host": "registry.example.com"}},
    )
    assert ct.assigned_or_registry_controller(ticket) == "assigned.example.com"


def test_assigned_falls_back_to_registry():
    ticket = _ticket(
        bindings={"h1": {"roles": ["controller"], "ssh_host": "registry.example.com"}}
    )
    assert ct.assigned_or_registry_controller(ticket) == "registry.example.com"


class FakeAdapter:
    def __init__(self, controller: str, ticket_id: str, agent_id: str) -> None:
        self.controller = controller
        self.ticket_id = ticket_id
        self.agent_id = agent_id
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        self.calls.append((name, arguments))
        return json.dumps({"tool": name, "arguments": arguments})

    async def close(self) -> None:
        self.closed = True

    async def list_tools(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "get_run_summary",
                "description": "summary",
                "inputSchema": {"type": "object"},
            },
            {
                "name": "get_indexed_metric",
                "description": "metric",
                "inputSchema": {"type": "object"},
            },
            {
                "name": "start_run",
                "description": "starts a run",
                "inputSchema": {"type": "object"},
            },
        ]


@pytest.fixture
def patched_adapters(monkeypatch):
    created: list[FakeAdapter] = []

    def fake_from_config(*, controller, ticket_id, agent_id):
        adapter = FakeAdapter(controller, ticket_id, agent_id)
        created.append(adapter)
        return adapter

    monkeypatch.setattr(
        ct.CrucibleMCPAdapter,
        "from_config",
        classmethod(lambda cls, **kw: fake_from_config(**kw)),
    )
    monkeypatch.setenv("TICKET_ID", "PERF-TEST1")
    ct._ADAPTERS.clear()
    yield created
    ct._ADAPTERS.clear()


async def test_call_crucible_tool_forwards_and_caches(monkeypatch, patched_adapters):
    async def fake_snapshot():
        return _ticket("ctl-9.example.com")

    monkeypatch.setattr(ct, "_fetch_ticket_snapshot", fake_snapshot)
    out1 = await ct.call_crucible_tool(
        "analyze-agent", "get_run_summary", {"mcp_job_id": "j1"}
    )
    out2 = await ct.call_crucible_tool(
        "analyze-agent", "get_run_status", {"mcp_job_id": "j1"}
    )
    assert json.loads(out1) == {
        "tool": "get_run_summary",
        "arguments": {"mcp_job_id": "j1"},
    }
    assert json.loads(out2)["tool"] == "get_run_status"
    assert len(patched_adapters) == 1  # cached per agent/controller/ticket
    assert patched_adapters[0].calls == [
        ("get_run_summary", {"mcp_job_id": "j1"}),
        ("get_run_status", {"mcp_job_id": "j1"}),
    ]


async def test_agents_do_not_share_adapters(monkeypatch, patched_adapters):
    async def fake_snapshot():
        return _ticket("ctl-9.example.com")

    monkeypatch.setattr(ct, "_fetch_ticket_snapshot", fake_snapshot)
    await ct.call_crucible_tool(
        "analyze-agent", "get_run_summary", {"mcp_job_id": "j1"}
    )
    await ct.call_crucible_tool("review-agent", "get_run_summary", {})
    assert [a.agent_id for a in patched_adapters] == ["analyze-agent", "review-agent"]


async def test_call_crucible_tool_unresolvable_controller(
    monkeypatch, patched_adapters
):
    async def fake_snapshot():
        return _ticket()  # no assignment, no registry controller

    monkeypatch.setattr(ct, "_fetch_ticket_snapshot", fake_snapshot)
    with pytest.raises(CrucibleMCPError) as excinfo:
        await ct.call_crucible_tool(
            "analyze-agent", "get_run_summary", {"mcp_job_id": "j1"}
        )
    assert excinfo.value.code == "controller_unresolved"


async def test_call_crucible_tool_rejects_bad_inputs(monkeypatch, patched_adapters):
    async def fake_snapshot():
        return _ticket("ctl-9.example.com")

    monkeypatch.setattr(ct, "_fetch_ticket_snapshot", fake_snapshot)
    with pytest.raises(CrucibleMCPError):
        await ct.call_crucible_tool("analyze-agent", "", {})
    with pytest.raises(CrucibleMCPError):
        await ct.call_crucible_tool("analyze-agent", "x", ["not", "a", "dict"])


async def test_list_crucible_tools(monkeypatch, patched_adapters):
    async def fake_snapshot():
        return _ticket("ctl-9.example.com")

    monkeypatch.setattr(ct, "_fetch_ticket_snapshot", fake_snapshot)
    tools = json.loads(await ct.list_crucible_tools("analyze-agent"))
    assert [t["name"] for t in tools] == ["get_run_summary", "get_indexed_metric"]


async def test_analyze_ticket_server_tool_surfaces_passthrough(monkeypatch):
    async def fake_list(agent_id):
        return json.dumps([{"name": "get_indexed_metric"}])

    async def fake_call(agent_id, tool_name, arguments):
        return json.dumps(
            {"tool": tool_name, "arguments": arguments, "agent": agent_id}
        )

    monkeypatch.setattr(analyze, "_list_crucible_tools", fake_list)
    monkeypatch.setattr(analyze, "_call_crucible_tool", fake_call)
    listed = json.loads(await analyze.list_crucible_tools())
    assert listed == [{"name": "get_indexed_metric"}]
    called = json.loads(
        await analyze.call_crucible_tool("get_indexed_metric", {"run": "r1"})
    )
    assert called == {
        "tool": "get_indexed_metric",
        "arguments": {"run": "r1"},
        "agent": "analyze-agent",
    }


async def test_review_ticket_server_tool_surfaces_passthrough(monkeypatch):
    async def fake_list(agent_id):
        return json.dumps([{"name": "get_indexed_metric"}])

    async def fake_call(agent_id, tool_name, arguments):
        return json.dumps(
            {"tool": tool_name, "arguments": arguments, "agent": agent_id}
        )

    monkeypatch.setattr(review, "_list_crucible_tools", fake_list)
    monkeypatch.setattr(review, "_call_crucible_tool", fake_call)
    listed = json.loads(await review.list_crucible_tools())
    assert listed == [{"name": "get_indexed_metric"}]
    called = json.loads(
        await review.call_crucible_tool("get_indexed_metric", {"run": "r1"})
    )
    assert called == {
        "tool": "get_indexed_metric",
        "arguments": {"run": "r1"},
        "agent": "review-agent",
    }


async def test_ticket_server_tools_surface_errors_cleanly(monkeypatch):
    async def boom(agent_id, *args, **kwargs):
        raise CrucibleMCPError("controller_unresolved", "nope")

    monkeypatch.setattr(analyze, "_list_crucible_tools", boom)
    monkeypatch.setattr(analyze, "_call_crucible_tool", boom)
    assert (
        "controller_unresolved"
        in json.loads(await analyze.list_crucible_tools())["error"]
    )
    assert (
        "controller_unresolved"
        in json.loads(await analyze.call_crucible_tool("x", {}))["error"]
    )


async def test_controller_reanchor_rebinds_and_closes_displaced(
    monkeypatch, patched_adapters
):
    controllers = iter(["ctl-1.example.com", "ctl-2.example.com"])

    async def fake_snapshot():
        return _ticket(next(controllers))

    monkeypatch.setattr(ct, "_fetch_ticket_snapshot", fake_snapshot)
    await ct.call_crucible_tool(
        "analyze-agent", "get_run_summary", {"mcp_job_id": "j1"}
    )
    await ct.call_crucible_tool(
        "analyze-agent", "get_run_summary", {"mcp_job_id": "j1"}
    )
    assert [a.controller for a in patched_adapters] == [
        "ctl-1.example.com",
        "ctl-2.example.com",
    ]
    assert getattr(patched_adapters[0], "closed", False) is True
    assert len(ct._ADAPTERS) == 1
    remaining = next(iter(ct._ADAPTERS.values()))
    assert remaining.controller == "ctl-2.example.com"


async def test_inactive_ticket_fails_closed(monkeypatch, patched_adapters):
    async def fake_snapshot():
        raise CrucibleMCPError("ticket_not_active", "ticket PERF-TEST1 is archived")

    monkeypatch.setattr(ct, "_fetch_ticket_snapshot", fake_snapshot)
    with pytest.raises(CrucibleMCPError) as excinfo:
        await ct.call_crucible_tool(
            "analyze-agent", "get_run_summary", {"mcp_job_id": "j1"}
        )
    assert excinfo.value.code == "ticket_not_active"
    assert patched_adapters == []


async def test_fetch_snapshot_http_failure_maps_to_state_unavailable(monkeypatch):
    class _Boom:
        def __init__(self, **_kw):
            pass

        async def __aenter__(self):
            raise RuntimeError("connection refused")

        async def __aexit__(self, *_args):
            return None

    monkeypatch.setattr(ct, "AuditedAsyncHTTPClient", _Boom)
    monkeypatch.setenv("TICKET_ID", "PERF-TEST1")
    with pytest.raises(CrucibleMCPError) as excinfo:
        await ct._fetch_ticket_snapshot()
    assert excinfo.value.code == "ticket_state_unavailable"


async def test_fetch_snapshot_rejected_ticket_fails_closed(monkeypatch):
    class _Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"id": "PERF-TEST1", "status": "rejected", "custom_fields": {}}

    class _Client:
        def __init__(self, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, *_args, **_kwargs):
            return _Response()

    monkeypatch.setattr(ct, "AuditedAsyncHTTPClient", _Client)
    monkeypatch.setenv("TICKET_ID", "PERF-TEST1")
    with pytest.raises(CrucibleMCPError) as excinfo:
        await ct._fetch_ticket_snapshot()
    assert excinfo.value.code == "ticket_not_active"


async def test_call_crucible_tool_tool_exception_envelope(
    monkeypatch, patched_adapters
):
    async def fake_snapshot():
        return _ticket("ctl-9.example.com")

    async def boom_call(self, *_args, **_kwargs):
        raise RuntimeError("socket reset by peer")

    monkeypatch.setattr(ct, "_fetch_ticket_snapshot", fake_snapshot)
    monkeypatch.setattr(FakeAdapter, "call_tool", boom_call)
    with pytest.raises(CrucibleMCPError) as excinfo:
        await ct.call_crucible_tool(
            "analyze-agent", "get_run_summary", {"mcp_job_id": "j1"}
        )
    assert excinfo.value.code == "crucible_call_failed"
    raw = ct.error_json(excinfo.value)
    payload = json.loads(raw)
    assert payload["error"] == "crucible_call_failed"
    assert "socket reset" not in payload["message"]  # redacted/typed, not raw
    assert set(payload) == {"error", "message"}


async def test_error_json_redacts_and_shapes():
    payload = json.loads(ct.error_json(CrucibleMCPError("some_code", "detail here")))
    assert payload["error"] == "some_code"
    assert payload["message"] == "detail here"
    payload = json.loads(ct.error_json(ValueError("plain failure")))
    assert payload["error"] == "crucible_call_failed"
    assert "plain failure" not in payload["message"]


async def test_list_crucible_tools_exception_envelope(monkeypatch, patched_adapters):
    async def fake_snapshot():
        return _ticket("ctl-9.example.com")

    async def boom_list(self):
        raise RuntimeError("transport exploded")

    monkeypatch.setattr(ct, "_fetch_ticket_snapshot", fake_snapshot)
    monkeypatch.setattr(FakeAdapter, "list_tools", boom_list)
    with pytest.raises(CrucibleMCPError) as excinfo:
        await ct.list_crucible_tools("analyze-agent")
    assert excinfo.value.code == "crucible_call_failed"


async def test_call_crucible_tool_rejects_non_allowlisted_tool(
    monkeypatch, patched_adapters
):
    async def fake_snapshot():
        return _ticket("ctl-9.example.com")

    monkeypatch.setattr(ct, "_fetch_ticket_snapshot", fake_snapshot)
    for blocked in (
        "start_run",
        "delete_indexed_result",
        "import_ssh_identity_profile",
        "postprocess_local_run",
        "index_local_run",
        "add_local_run_tags",
        "archive_local_run",
        "prepare_run",
        "totally_unknown_tool",
    ):
        with pytest.raises(CrucibleMCPError) as excinfo:
            await ct.call_crucible_tool("analyze-agent", blocked, {})
        assert excinfo.value.code == "tool_not_allowed"
    assert patched_adapters == []  # rejected before adapter creation


async def test_allowlisted_tool_names_match_controller_catalog():
    # Guard against typos in the allowlist: every entry must be a plausible
    # controller tool name (lowercase, no spaces) and the destructive verbs
    # must never appear.
    for name in ct._READ_ONLY_TOOLS:
        assert name == name.strip().lower()
        assert " " not in name
    for verb in (
        "start",
        "delete",
        "import",
        "postprocess",
        "index_",
        "archive",
        "add_",
        "remove_",
        "prepare",
    ):
        assert not any(n.startswith(verb) for n in ct._READ_ONLY_TOOLS)
