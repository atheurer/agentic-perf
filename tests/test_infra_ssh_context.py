"""Tests for lazy SSH-context initialization in the infra MCP server."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest
from fastmcp.tools.base import ToolResult

import agents.infra.server as srv
from providers.tracing import (
    bind_trace_context,
    current_trace_context,
    new_trace_context,
    reset_trace_context,
)
from tests.conftest import MockSSHExecutor


@pytest.fixture(autouse=True)
def clear_ssh_context(monkeypatch):
    monkeypatch.setattr(srv, "_ssh", None)
    monkeypatch.setattr(srv, "_ticket_id", None)
    monkeypatch.setattr(srv, "_ssh_has_key", False)
    monkeypatch.delenv("TICKET_ID", raising=False)


@pytest.mark.asyncio
async def test_ssh_tool_lazily_initializes_from_ticket_identity(monkeypatch):
    ssh = MockSSHExecutor()
    monkeypatch.setenv("TICKET_ID", "PERF-LAZY-SSH")
    monkeypatch.setenv("STATE_STORE_URL", "http://state-store.test")
    ticket = {
        "custom_fields": {
            "ssh_key_path": "~/.ssh/id_ed25519",
            "assigned_hardware_ips": {"targets": ["sut.example"]},
            "host_bindings": {
                "H2": {
                    "host": "sut.example",
                    "ssh_host": "sut.example",
                    "roles": ["target"],
                    "source": "controller_allocation",
                }
            },
        }
    }
    build_ssh = AsyncMock(return_value=(ssh, ticket))
    monkeypatch.setattr(srv, "build_ssh_from_ticket", build_ssh)
    active_ticket = AsyncMock(return_value=ticket)
    monkeypatch.setattr(srv, "_assert_ticket_active", active_ticket)

    result = json.loads(await srv.check_host("sut.example"))

    assert result["reachable"] is True
    build_ssh.assert_awaited_once_with("PERF-LAZY-SSH", "http://state-store.test")
    active_ticket.assert_awaited_once_with("PERF-LAZY-SSH")
    assert len(ssh.calls) == 2
    assert {call["host"] for call in ssh.calls} == {"sut.example"}


@pytest.mark.asyncio
async def test_lazy_ssh_initialization_preserves_active_mcp_trace_context(
    monkeypatch,
):
    request_trace = new_trace_context(ticket_id="PERF-LAZY-SSH")
    builder_trace = new_trace_context(ticket_id="PERF-LAZY-SSH")
    ssh = MockSSHExecutor()

    async def build_ssh(ticket_id, state_store_url):
        assert ticket_id == "PERF-LAZY-SSH"
        assert state_store_url == "http://localhost:8090"
        # build_ssh_from_ticket binds its launch context while it fetches the
        # ticket; initialization must not leak that binding into the MCP call.
        bind_trace_context(builder_trace)
        return ssh, {"custom_fields": {}}

    monkeypatch.setenv("TICKET_ID", "PERF-LAZY-SSH")
    monkeypatch.setenv("STATE_STORE_URL", "http://localhost:8090")
    monkeypatch.setattr(srv, "build_ssh_from_ticket", build_ssh)
    token = bind_trace_context(request_trace)
    try:
        await srv._initialize_ssh_context("PERF-LAZY-SSH")
        assert current_trace_context() == request_trace
    finally:
        reset_trace_context(token)


@pytest.mark.parametrize("mismatch", ["environment", "already_bound"])
@pytest.mark.asyncio
async def test_set_ssh_context_ticket_mismatch_is_an_mcp_error(monkeypatch, mismatch):
    build_ssh = AsyncMock()
    monkeypatch.setattr(srv, "build_ssh_from_ticket", build_ssh)
    if mismatch == "environment":
        monkeypatch.setenv("TICKET_ID", "PERF-EXPECTED")
    else:
        monkeypatch.setattr(srv, "_ssh", MockSSHExecutor())
        monkeypatch.setattr(srv, "_ticket_id", "PERF-BOUND")

    result = await srv.set_ssh_context("PERF-OTHER")

    assert isinstance(result, ToolResult)
    assert result.is_error is True
    assert result.structured_content == {
        "status": "rejected",
        "error": "ticket_context_mismatch",
    }
    build_ssh.assert_not_awaited()


@pytest.mark.asyncio
async def test_set_ssh_context_is_idempotent(monkeypatch):
    ssh = MockSSHExecutor()
    ssh.user = "root"
    build_ssh = AsyncMock(
        return_value=(
            ssh,
            {"custom_fields": {"ssh_key_path": "~/.ssh/id_ed25519"}},
        )
    )
    monkeypatch.setattr(srv, "build_ssh_from_ticket", build_ssh)
    monkeypatch.setenv("STATE_STORE_URL", "http://localhost:8090")

    first = json.loads(await srv.set_ssh_context("PERF-LAZY-SSH"))
    second = json.loads(await srv.set_ssh_context("PERF-LAZY-SSH"))

    assert first == second == {"status": "ok", "ssh_user": "root", "has_key": True}
    build_ssh.assert_awaited_once_with("PERF-LAZY-SSH", "http://localhost:8090")


@pytest.mark.asyncio
async def test_missing_ticket_identity_returns_recoverable_action_result():
    result = await srv.check_host("sut.example")

    assert isinstance(result, ToolResult)
    assert result.is_error is True
    assert result.structured_content == {
        "status": "precondition_required",
        "error": "ssh_context_required",
        "required_action": "set_ssh_context",
        "retryable": True,
        "message": (
            "SSH context is unavailable because no ticket ID is configured. "
            "Call set_ssh_context with the ticket ID, then retry this tool."
        ),
    }


@pytest.mark.asyncio
async def test_ssh_context_initialization_failure_remains_an_error(monkeypatch):
    monkeypatch.setenv("TICKET_ID", "PERF-LAZY-SSH")
    build_ssh = AsyncMock(side_effect=RuntimeError("ticket lookup failed"))
    monkeypatch.setattr(srv, "build_ssh_from_ticket", build_ssh)

    with pytest.raises(RuntimeError, match="ticket lookup failed"):
        await srv.check_host("sut.example")


@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        ("check_host", {"host": "sut.example"}),
        (
            "write_remote_file",
            {"host": "sut.example", "remote_path": "/tmp/test", "content": ""},
        ),
        ("read_remote_file", {"host": "sut.example", "remote_path": "/tmp/test"}),
        ("read_remote_dir", {"host": "sut.example", "remote_path": "/tmp"}),
        ("get_ethtool_info", {"host": "sut.example", "iface": "eth0"}),
        ("get_sysctl_values", {"host": "sut.example", "params": []}),
        ("get_hardware_topology", {"host": "sut.example"}),
        ("get_cache_topology", {"host": "sut.example"}),
        (
            "verify_ssh_path",
            {"host": "controller.example", "target_host": "sut.example"},
        ),
        ("list_interfaces", {"host": "sut.example"}),
        ("get_interface_inventory", {"host": "sut.example"}),
        (
            "deploy_secret",
            {
                "host": "sut.example",
                "secret_path": "secret",
                "remote_path": "/tmp/secret",
            },
        ),
        (
            "transfer_file",
            {
                "host": "sut.example",
                "local_path": "/tmp/source",
                "remote_path": "/tmp/destination",
            },
        ),
        ("check_hosts", {"hosts": []}),
        (
            "test_port_connectivity",
            {
                "server_ssh_host": "server.example",
                "client_ssh_host": "client.example",
                "server_test_ip": "192.0.2.1",
                "port": 12345,
            },
        ),
    ],
)
@pytest.mark.asyncio
async def test_every_ssh_dependent_tool_returns_actionable_precondition(
    tool_name, arguments
):
    result = await getattr(srv, tool_name)(**arguments)

    assert isinstance(result, ToolResult), tool_name
    assert result.is_error is True, tool_name
    assert result.structured_content["error"] == "ssh_context_required"
    assert result.structured_content["required_action"] == "set_ssh_context"
