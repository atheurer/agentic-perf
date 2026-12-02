"""MCP client exception-group unwrapping tests."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from agents.mcp_client import (
    AgentMCPClient,
    MCPToolCallError,
    _ConnectParams,
    _exception_leaf_text,
    _exception_leaves,
    _is_disconnect_error,
    _ServerConnection,
)
from providers.ssh import annotate_host_key_error
from providers.tracing import TraceContext


def _trace_context() -> TraceContext:
    return TraceContext(ticket_id="PERF-TEST", agent_id="test-agent")


def _default_connect_params() -> _ConnectParams:
    return _ConnectParams(
        command="python",
        args=["server.py"],
        env={},
        ticket_id="PERF-TEST",
        agent_id="test-agent",
    )


class _FailingSession:
    def __init__(self, exc: BaseException) -> None:
        self.exc = exc
        self.call_count = 0

    async def call_tool(self, name: str, arguments: dict[str, Any], meta=None):
        self.call_count += 1
        raise self.exc


def _make_client(
    exc: BaseException,
    *,
    connect_params: _ConnectParams | None = None,
) -> tuple[AgentMCPClient, _FailingSession]:
    session = _FailingSession(exc)
    client = AgentMCPClient()
    conn = _ServerConnection(
        name="test-server",
        session=session,  # type: ignore[arg-type]
        transport="stdio",
        endpoint="test-cmd",
        ticket_id="PERF-TEST",
        agent_id="test-agent",
        connected=True,
        _connect_params=connect_params,
    )
    client._servers["test-server"] = conn
    client._tool_routing["check_host"] = "test-server"
    return client, session


def test_exception_leaves_flattens_nested_groups() -> None:
    inner = ExceptionGroup("inner", [ValueError("root cause")])
    outer = ExceptionGroup("outer", [inner])

    assert [str(leaf) for leaf in _exception_leaves(outer)] == ["root cause"]


def test_exception_leaves_includes_a_groups_explicit_cause() -> None:
    cause = httpx.ConnectError("connect cause")
    group = ExceptionGroup("outer", [ValueError("group leaf")])
    group.__cause__ = cause

    assert [str(leaf) for leaf in _exception_leaves(group)] == [
        "group leaf",
        "connect cause",
    ]


def test_exception_leaves_respects_suppressed_context() -> None:
    try:
        try:
            raise ValueError("hidden")
        except ValueError:
            raise RuntimeError("visible") from None
    except RuntimeError as exc:
        assert [str(leaf) for leaf in _exception_leaves(exc)] == ["visible"]


def test_exception_leaf_text_preserves_real_host_key_annotation() -> None:
    fingerprint = "SHA256:" + "A" * 43
    stderr = (
        "@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@\n"
        "@    WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!     @\n"
        "@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@\n"
        "Host key for controller.example has changed and you have requested "
        "strict checking.\n"
        f"Offending key in /root/.ssh/known_hosts:12\n{fingerprint}\n"
    )
    annotation = annotate_host_key_error(stderr)
    group = ExceptionGroup(
        "unhandled errors in a TaskGroup",
        [RuntimeError(annotation)],
    )

    rendered = _exception_leaf_text(group)

    assert "Host key changed for controller.example" in rendered
    assert fingerprint in rendered
    assert "host-key replacement tool" in rendered
    assert "TaskGroup" not in rendered


def test_exception_leaf_text_keeps_plain_errors_unchanged() -> None:
    assert _exception_leaf_text(RuntimeError("plain failure")) == "plain failure"


def test_exception_leaf_text_joins_multiple_leaves() -> None:
    group = ExceptionGroup("outer", [ValueError("first"), OSError("second")])

    assert _exception_leaf_text(group) == "first; second"


def test_exception_leaf_text_falls_back_to_type_for_empty_message() -> None:
    class _EmptyError(RuntimeError):
        def __str__(self) -> str:
            return ""

    assert _exception_leaf_text(_EmptyError()) == "_EmptyError"


def test_is_disconnect_error_sees_through_group_leaves() -> None:
    group = ExceptionGroup(
        "unhandled errors in a TaskGroup",
        [BrokenPipeError("pipe gone")],
    )

    assert _is_disconnect_error(group)


@pytest.mark.asyncio
async def test_call_tool_unwraps_task_group_connect_error() -> None:
    error = ExceptionGroup(
        "unhandled errors in a TaskGroup",
        [httpx.ConnectError("connection refused")],
    )
    client, session = _make_client(error)

    with pytest.raises(MCPToolCallError) as exc_info:
        await client.call_tool("check_host", {}, trace_context=_trace_context())

    rendered = str(exc_info.value)
    assert "connection refused" in rendered
    assert "TaskGroup" not in rendered
    assert exc_info.value.retry_classification == "ambiguous_after_send"
    assert session.call_count == 1
    audit_error = client.audit_events[-1].error
    assert audit_error is not None
    assert "connection refused" in (audit_error.message or "")
    assert "TaskGroup" not in (audit_error.message or "")
    assert audit_error.type == "ConnectError"


@pytest.mark.asyncio
async def test_call_tool_unwraps_nested_task_group_error() -> None:
    error = ExceptionGroup(
        "unhandled errors in a TaskGroup",
        [ExceptionGroup("inner", [RuntimeError("SSH host key mismatch")])],
    )
    client, _session = _make_client(error)

    with pytest.raises(MCPToolCallError) as exc_info:
        await client.call_tool("check_host", {}, trace_context=_trace_context())

    rendered = str(exc_info.value)
    assert "SSH host key mismatch" in rendered
    assert "TaskGroup" not in rendered
    assert exc_info.value.retry_classification == "ambiguous_after_send"


@pytest.mark.asyncio
async def test_call_tool_unwraps_pre_call_hook_exception_group() -> None:
    client, _session = _make_client(RuntimeError("unused"))
    client.pre_call_hook = AsyncMock(
        side_effect=ExceptionGroup(
            "unhandled errors in a TaskGroup",
            [httpx.ConnectError("hook connection refused")],
        )
    )

    with pytest.raises(MCPToolCallError) as exc_info:
        await client.call_tool("check_host", {}, trace_context=_trace_context())

    rendered = str(exc_info.value)
    assert "hook connection refused" in rendered
    assert "TaskGroup" not in rendered
    assert exc_info.value.retry_classification == "ambiguous_after_send"


@pytest.mark.asyncio
async def test_call_tool_reports_grouped_disconnect_leaf_on_reconnect_failure(
    monkeypatch,
) -> None:
    error = ExceptionGroup(
        "unhandled errors in a TaskGroup",
        [BrokenPipeError("pipe gone")],
    )
    client, session = _make_client(
        error,
        connect_params=_default_connect_params(),
    )

    async def _no_reconnect(_conn):
        return False

    monkeypatch.setattr(client, "_reconnect_server", _no_reconnect)

    with pytest.raises(MCPToolCallError) as exc_info:
        await client.call_tool("check_host", {}, trace_context=_trace_context())

    rendered = str(exc_info.value)
    assert "reconnection failed: pipe gone" in rendered
    assert "TaskGroup" not in rendered
    assert exc_info.value.retry_classification == "ambiguous_after_send"
    assert session.call_count == 1
