"""MCP client exception-group unwrapping tests."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from agents.mcp_client import (
    _MCP_TIMEOUT_CANCELLATION,
    AgentMCPClient,
    MCPToolCallError,
    _ConnectParams,
    _exception_leaf_text,
    _exception_leaves,
    _is_disconnect_error,
    _MCPRegistrationRefreshError,
    _ServerConnection,
)
from providers.ssh import annotate_host_key_error
from providers.tracing import (
    LifecycleState,
    OperationOutcome,
    RetryKind,
    TraceContext,
    bind_trace_context,
    reset_trace_context,
)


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

    async def _no_reconnect(_conn, **_kwargs):
        return False

    monkeypatch.setattr(client, "_reconnect_server", _no_reconnect)

    with pytest.raises(MCPToolCallError) as exc_info:
        await client.call_tool("check_host", {}, trace_context=_trace_context())

    rendered = str(exc_info.value)
    assert "reconnection failed: pipe gone" in rendered
    assert "TaskGroup" not in rendered
    assert exc_info.value.retry_classification == "ambiguous_after_send"
    assert session.call_count == 1


@pytest.mark.asyncio
async def test_call_tool_grouped_timeout_records_one_terminal_event() -> None:
    timeout = asyncio.CancelledError(_MCP_TIMEOUT_CANCELLATION)
    error = BaseExceptionGroup(
        "timeout cleanup",
        [timeout, RuntimeError("cleanup failed")],
    )
    client, session = _make_client(error)

    with pytest.raises(asyncio.CancelledError):
        await client.call_tool("check_host", {}, trace_context=_trace_context())

    assert session.call_count == 1
    terminal = [
        event
        for event in client.audit_events
        if event.lifecycle.state
        in {
            LifecycleState.TIMED_OUT,
            LifecycleState.CANCELLED,
            LifecycleState.FAILED,
        }
    ]
    assert len(terminal) == 1
    assert terminal[0].lifecycle.state == LifecycleState.TIMED_OUT
    assert terminal[0].lifecycle.retry_kind == RetryKind.AMBIGUOUS_AFTER_SEND


@pytest.mark.asyncio
async def test_call_tool_fatal_group_is_reraised_without_terminal_failure() -> None:
    error = BaseExceptionGroup("fatal", [SystemExit(2)])
    client, session = _make_client(error)

    with pytest.raises(BaseExceptionGroup):
        await client.call_tool("check_host", {}, trace_context=_trace_context())

    assert session.call_count == 1
    assert not any(
        event.lifecycle.state
        in {
            LifecycleState.TIMED_OUT,
            LifecycleState.CANCELLED,
            LifecycleState.FAILED,
        }
        for event in client.audit_events
    )


@pytest.mark.asyncio
async def test_call_tool_pre_hook_mixed_group_propagates_cancellation() -> None:
    client, _session = _make_client(RuntimeError("unused"))
    client.pre_call_hook = AsyncMock(
        side_effect=BaseExceptionGroup(
            "hook cancellation",
            [
                asyncio.CancelledError(_MCP_TIMEOUT_CANCELLATION),
                RuntimeError("hook cleanup failed"),
            ],
        )
    )

    with pytest.raises(asyncio.CancelledError):
        await client.call_tool("check_host", {}, trace_context=_trace_context())


@pytest.mark.asyncio
async def test_call_tool_host_key_annotation_survives_to_audit() -> None:
    fingerprint = "SHA256:" + "B" * 43
    stderr = (
        "WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED\n"
        "Host key for controller.example has changed\n"
        f"SHA256:{fingerprint.split(':', 1)[1]}\n"
    )
    annotation = annotate_host_key_error(stderr)
    error = ExceptionGroup(
        "unhandled errors in a TaskGroup",
        [RuntimeError(annotation)],
    )
    client, _session = _make_client(error)

    with pytest.raises(MCPToolCallError) as exc_info:
        await client.call_tool("check_host", {}, trace_context=_trace_context())

    rendered = str(exc_info.value)
    assert "Host key changed for controller.example" in rendered
    assert fingerprint in rendered
    assert "host-key replacement tool" in rendered
    audit_error = client.audit_events[-1].error
    assert audit_error is not None
    assert "Host key changed for controller.example" in (audit_error.message or "")
    assert fingerprint in (audit_error.message or "")


@pytest.mark.asyncio
async def test_call_tool_reconnect_success_keeps_leaf_diagnostic(monkeypatch) -> None:
    error = ExceptionGroup(
        "unhandled errors in a TaskGroup",
        [BrokenPipeError("pipe gone")],
    )
    client, session = _make_client(
        error,
        connect_params=_default_connect_params(),
    )

    async def _reconnected(_conn, **_kwargs):
        return True

    monkeypatch.setattr(client, "_reconnect_server", _reconnected)

    with pytest.raises(MCPToolCallError) as exc_info:
        await client.call_tool("check_host", {}, trace_context=_trace_context())

    rendered = str(exc_info.value)
    assert "disconnected during tool" in rendered
    assert "pipe gone" in rendered
    assert "Reconnected for future calls" in rendered
    assert "TaskGroup" not in rendered
    assert session.call_count == 1


@pytest.mark.asyncio
async def test_call_tool_fatal_member_wins_over_cancellation() -> None:
    error = BaseExceptionGroup(
        "mixed",
        [
            asyncio.CancelledError(_MCP_TIMEOUT_CANCELLATION),
            SystemExit(3),
        ],
    )
    client, session = _make_client(error)

    with pytest.raises(BaseExceptionGroup):
        await client.call_tool("check_host", {}, trace_context=_trace_context())

    assert session.call_count == 1
    assert not any(
        event.lifecycle.state
        in {
            LifecycleState.TIMED_OUT,
            LifecycleState.CANCELLED,
            LifecycleState.FAILED,
        }
        for event in client.audit_events
    )


@pytest.mark.asyncio
async def test_grouped_timeout_wins_over_plain_cancellation_order_independent() -> None:
    plain = asyncio.CancelledError()
    timeout = asyncio.CancelledError(_MCP_TIMEOUT_CANCELLATION)
    error = BaseExceptionGroup("nested", [plain, timeout])
    client, _session = _make_client(error)

    with pytest.raises(asyncio.CancelledError):
        await client.call_tool("check_host", {}, trace_context=_trace_context())

    terminal = [
        event
        for event in client.audit_events
        if event.lifecycle.state
        in {
            LifecycleState.TIMED_OUT,
            LifecycleState.CANCELLED,
            LifecycleState.FAILED,
        }
    ]
    assert len(terminal) == 1
    assert terminal[0].lifecycle.state == LifecycleState.TIMED_OUT
    assert terminal[0].lifecycle.retry_kind == RetryKind.AMBIGUOUS_AFTER_SEND


@pytest.mark.asyncio
async def test_reconnect_server_returns_false_for_ordinary_group(monkeypatch) -> None:
    client, _session = _make_client(
        RuntimeError("unused"),
        connect_params=_default_connect_params(),
    )
    conn = client._servers["test-server"]

    async def _fail(*_args, **_kwargs):
        raise ExceptionGroup("connect", [httpx.ConnectError("down")])

    monkeypatch.setattr(client, "connect_command", _fail)

    assert await client._reconnect_server(conn) is False


@pytest.mark.asyncio
async def test_reconnect_server_propagates_grouped_cancellation(monkeypatch) -> None:
    client, _session = _make_client(
        RuntimeError("unused"),
        connect_params=_default_connect_params(),
    )
    conn = client._servers["test-server"]

    async def _fail(*_args, **_kwargs):
        raise BaseExceptionGroup(
            "connect",
            [
                asyncio.CancelledError(_MCP_TIMEOUT_CANCELLATION),
                RuntimeError("cleanup failed"),
            ],
        )

    monkeypatch.setattr(client, "connect_command", _fail)

    with pytest.raises(asyncio.CancelledError):
        await client._reconnect_server(conn)


@pytest.mark.asyncio
async def test_reconnect_server_reraises_fatal_group(monkeypatch) -> None:
    client, _session = _make_client(
        RuntimeError("unused"),
        connect_params=_default_connect_params(),
    )
    conn = client._servers["test-server"]

    async def _fail(*_args, **_kwargs):
        raise BaseExceptionGroup("connect", [SystemExit(1)])

    monkeypatch.setattr(client, "connect_command", _fail)

    with pytest.raises(BaseExceptionGroup):
        await client._reconnect_server(conn)


@pytest.mark.asyncio
async def test_streamable_connect_grouped_startup_failure_settles_ready(
    monkeypatch,
) -> None:
    class _BadTransport:
        async def __aenter__(self):
            raise BaseExceptionGroup("startup", [httpx.ConnectError("down")])

        async def __aexit__(self, *_args):
            return False

    monkeypatch.setattr(
        "mcp.client.streamable_http.streamablehttp_client",
        lambda **_kwargs: _BadTransport(),
    )
    client = AgentMCPClient()

    with pytest.raises(BaseExceptionGroup):
        await asyncio.wait_for(
            client.connect_streamable_http(url="http://controller:8889/mcp"),
            timeout=2,
        )


@pytest.mark.asyncio
async def test_streamable_connect_grouped_cancellation_preserves_timeout_marker(
    monkeypatch,
) -> None:
    class _CancelledTransport:
        async def __aenter__(self):
            raise BaseExceptionGroup(
                "startup",
                [
                    asyncio.CancelledError(_MCP_TIMEOUT_CANCELLATION),
                    RuntimeError("cleanup failed"),
                ],
            )

        async def __aexit__(self, *_args):
            return False

    monkeypatch.setattr(
        "mcp.client.streamable_http.streamablehttp_client",
        lambda **_kwargs: _CancelledTransport(),
    )
    client = AgentMCPClient()

    with pytest.raises(asyncio.CancelledError) as exc_info:
        await asyncio.wait_for(
            client.connect_streamable_http(url="http://controller:8889/mcp"),
            timeout=2,
        )

    assert exc_info.value.args == (_MCP_TIMEOUT_CANCELLATION,)


@pytest.mark.asyncio
async def test_streamable_connect_grouped_fatal_is_reraised(monkeypatch) -> None:
    class _FatalTransport:
        async def __aenter__(self):
            raise BaseExceptionGroup("startup", [SystemExit(1)])

        async def __aexit__(self, *_args):
            return False

    monkeypatch.setattr(
        "mcp.client.streamable_http.streamablehttp_client",
        lambda **_kwargs: _FatalTransport(),
    )
    client = AgentMCPClient()

    with pytest.raises(BaseExceptionGroup):
        await asyncio.wait_for(
            client.connect_streamable_http(url="http://controller:8889/mcp"),
            timeout=2,
        )


@pytest.mark.asyncio
async def test_streamable_list_tools_group_cleans_up_connection(monkeypatch) -> None:
    exited = {"value": False}

    class _GoodTransport:
        async def __aenter__(self):
            return (object(), object())

        async def __aexit__(self, *_args):
            exited["value"] = True
            return False

    class _BadSession:
        def __init__(self, _read, _write):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def initialize(self):
            return None

        async def list_tools(self):
            raise BaseExceptionGroup(
                "list",
                [
                    asyncio.CancelledError(_MCP_TIMEOUT_CANCELLATION),
                    httpx.ReadError("read failed"),
                ],
            )

    monkeypatch.setattr(
        "mcp.client.streamable_http.streamablehttp_client",
        lambda **_kwargs: _GoodTransport(),
    )
    monkeypatch.setattr("agents.mcp_client.ClientSession", _BadSession)
    client = AgentMCPClient()
    token = bind_trace_context(
        TraceContext(ticket_id="PERF-TEST", agent_id="test-agent")
    )
    try:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(
                client.connect_streamable_http(
                    url="http://controller:8889/mcp",
                    name="controller",
                ),
                timeout=2,
            )
    finally:
        reset_trace_context(token)

    assert "controller" not in client._servers
    assert exited["value"] is True
    terminal = [
        event
        for event in client.audit_events
        if event.lifecycle.state
        in {
            LifecycleState.TIMED_OUT,
            LifecycleState.CANCELLED,
            LifecycleState.FAILED,
        }
        and event.action.phase == "list_tools"
    ]
    assert len(terminal) == 1
    assert terminal[0].lifecycle.state == LifecycleState.TIMED_OUT


@pytest.mark.asyncio
async def test_reconnected_policy_refresh_group_becomes_registration_error() -> None:
    client, _session = _make_client(RuntimeError("unused"))
    conn = client._servers["test-server"]

    class _BadSession:
        async def list_tools(self):
            raise BaseExceptionGroup(
                "list",
                [
                    asyncio.CancelledError(_MCP_TIMEOUT_CANCELLATION),
                    httpx.ReadError("read failed"),
                ],
            )

    conn.session = _BadSession()  # type: ignore[assignment]

    with pytest.raises(_MCPRegistrationRefreshError) as exc_info:
        await client._reconnected_tool_policy_error(
            conn,
            "check_host",
            internal_dispatch=False,
        )

    assert exc_info.value.timed_out is True


@pytest.mark.asyncio
async def test_reconnected_policy_refresh_fatal_group_beats_caller_cancellation(
    monkeypatch,
) -> None:
    client, _session = _make_client(RuntimeError("unused"))
    conn = client._servers["test-server"]

    class _BadSession:
        async def list_tools(self):
            raise BaseExceptionGroup("list", [SystemExit(1)])

    class _FakeCurrentTask:
        def cancelling(self):
            return 1

    conn.session = _BadSession()  # type: ignore[assignment]
    monkeypatch.setattr(
        "agents.mcp_client.asyncio.current_task",
        lambda: _FakeCurrentTask(),
    )

    with pytest.raises(BaseExceptionGroup):
        await client._reconnected_tool_policy_error(
            conn,
            "check_host",
            internal_dispatch=False,
        )


@pytest.mark.asyncio
async def test_reconnected_policy_refresh_timeout_records_timed_out() -> None:
    client, _session = _make_client(RuntimeError("unused"))
    conn = client._servers["test-server"]

    class _BadSession:
        async def list_tools(self):
            raise BaseExceptionGroup(
                "list",
                [
                    asyncio.CancelledError(_MCP_TIMEOUT_CANCELLATION),
                    httpx.ReadError("read failed"),
                ],
            )

    conn.session = _BadSession()  # type: ignore[assignment]

    result = await client._dispatch_mcp_request(
        conn,
        "check_host",
        {},
        _trace_context(),
        reconnected_route=True,
    )

    assert result.is_error is True
    assert result.retry_classification == "transport_before_send"
    terminal = [
        event
        for event in client.audit_events
        if event.lifecycle.state == LifecycleState.TIMED_OUT
    ]
    assert len(terminal) == 1


@pytest.mark.asyncio
async def test_reconnect_failure_detail_reaches_error_and_audit(monkeypatch) -> None:
    client, _session = _make_client(
        RuntimeError("unused"),
        connect_params=_default_connect_params(),
    )
    conn = client._servers["test-server"]
    conn.session = None

    async def _fail(*_args, **_kwargs):
        raise BaseExceptionGroup("connect", [httpx.ConnectError("connection refused")])

    monkeypatch.setattr(client, "connect_command", _fail)

    with pytest.raises(MCPToolCallError) as exc_info:
        await client.call_tool("check_host", {}, trace_context=_trace_context())

    assert "connection refused" in str(exc_info.value)
    audit_error = client.audit_events[-1].error
    assert audit_error is not None
    assert "connection refused" in (audit_error.message or "")


@pytest.mark.asyncio
async def test_reconnected_policy_caller_cancel_beats_unrelated_timeout(
    monkeypatch,
) -> None:
    client, _session = _make_client(RuntimeError("unused"))
    conn = client._servers["test-server"]

    class _BadSession:
        async def list_tools(self):
            raise ExceptionGroup(
                "list",
                [TimeoutError("cleanup"), httpx.ReadError("read failed")],
            )

    class _FakeCurrentTask:
        def cancelling(self):
            return 1

    conn.session = _BadSession()  # type: ignore[assignment]
    monkeypatch.setattr(
        "agents.mcp_client.asyncio.current_task",
        lambda: _FakeCurrentTask(),
    )

    with pytest.raises(asyncio.CancelledError):
        await client._reconnected_tool_policy_error(
            conn,
            "check_host",
            internal_dispatch=False,
        )


def test_last_reconnect_error_is_excluded_from_connection_repr() -> None:
    conn = _ServerConnection(
        name="ctrl",
        session=None,
        ticket_id="PERF-TEST",
        _last_reconnect_error="Bearer SECRET-TOKEN",
    )

    assert "SECRET-TOKEN" not in repr(conn)


@pytest.mark.asyncio
async def test_reconnect_secret_is_redacted_in_field_error_and_audit(
    monkeypatch,
) -> None:
    client, _session = _make_client(
        RuntimeError("unused"),
        connect_params=_default_connect_params(),
    )
    conn = client._servers["test-server"]
    conn.session = None

    async def _fail(*_args, **_kwargs):
        raise ExceptionGroup(
            "connect",
            [RuntimeError("Bearer SECRET-TOKEN")],
        )

    monkeypatch.setattr(client, "connect_command", _fail)

    with pytest.raises(MCPToolCallError) as exc_info:
        await client.call_tool("check_host", {}, trace_context=_trace_context())

    assert "SECRET-TOKEN" not in str(exc_info.value)
    assert "SECRET-TOKEN" not in (conn._last_reconnect_error or "")
    audit_error = client.audit_events[-1].error
    assert audit_error is not None
    assert "SECRET-TOKEN" not in (audit_error.message or "")


def test_redact_client_message_applies_context_and_connection_scopes(
    monkeypatch,
) -> None:
    seen: list[str] = []

    class _Redactor:
        def redact_string_scopes(self, ticket_ids, text: str) -> str:
            seen.extend(ticket_ids)
            return text.replace("SECRET-TOKEN", "[REDACTED]")

    monkeypatch.setattr(
        "agents.mcp_client.get_shared_redactor",
        lambda: _Redactor(),
    )
    client = AgentMCPClient()
    conn = _ServerConnection(
        name="ctrl",
        session=None,
        ticket_id="PERF-CONN",
    )

    rendered = client._redact_client_message(
        conn,
        TraceContext(ticket_id="PERF-CALL"),
        "SECRET-TOKEN",
    )

    assert rendered == "[REDACTED]"
    assert seen == ["PERF-CALL", "PERF-CONN"]


def test_redact_client_message_merges_overlapping_scopes() -> None:
    from providers.redaction import get_shared_redactor

    redactor = get_shared_redactor()
    redactor.register("PERF-CALL-OVERLAP", "call/secret", "SECRET-TOKEN")
    redactor.register("PERF-CONN-OVERLAP", "conn/secret", "prefix-SECRET-TOKEN-suffix")
    try:
        client = AgentMCPClient()
        conn = _ServerConnection(
            name="ctrl",
            session=None,
            ticket_id="PERF-CONN-OVERLAP",
        )

        rendered = client._redact_client_message(
            conn,
            TraceContext(ticket_id="PERF-CALL-OVERLAP"),
            "before prefix-SECRET-TOKEN-suffix after",
        )

        assert "SECRET-TOKEN" not in rendered
        assert "prefix-" not in rendered
        assert "suffix" not in rendered
    finally:
        redactor.deregister_ticket("PERF-CALL-OVERLAP")
        redactor.deregister_ticket("PERF-CONN-OVERLAP")


def test_redact_client_message_merges_same_path_and_partial_overlaps() -> None:
    from providers.redaction import get_shared_redactor

    redactor = get_shared_redactor()
    redactor.register("PERF-A-OVERLAP", "same/path", "abcdefgh")
    redactor.register("PERF-B-OVERLAP", "same/path", "cdefghij")
    try:
        client = AgentMCPClient()
        conn = _ServerConnection(
            name="ctrl",
            session=None,
            ticket_id="PERF-B-OVERLAP",
        )

        rendered = client._redact_client_message(
            conn,
            TraceContext(ticket_id="PERF-A-OVERLAP"),
            "abcdefghij",
        )

        assert rendered == "[REDACTED:same/path]"
    finally:
        redactor.deregister_ticket("PERF-A-OVERLAP")
        redactor.deregister_ticket("PERF-B-OVERLAP")


def test_redact_client_message_merges_overlaps_within_one_ticket() -> None:
    from providers.redaction import get_shared_redactor

    redactor = get_shared_redactor()
    redactor.register("PERF-ONE-OVERLAP", "same/path", "abcdefgh")
    redactor.register("PERF-ONE-OVERLAP", "other/path", "cdefghij")
    try:
        client = AgentMCPClient()
        conn = _ServerConnection(
            name="ctrl",
            session=None,
            ticket_id="PERF-ONE-OVERLAP",
        )

        rendered = client._redact_client_message(
            conn,
            TraceContext(ticket_id="PERF-ONE-OVERLAP"),
            "abcdefghij",
        )

        assert rendered == "[REDACTED:same/path]"
    finally:
        redactor.deregister_ticket("PERF-ONE-OVERLAP")


@pytest.mark.asyncio
async def test_grouped_timeout_audits_timed_out_with_external_cancel_message() -> None:
    error = BaseExceptionGroup(
        "timeout",
        [
            asyncio.CancelledError(_MCP_TIMEOUT_CANCELLATION),
            asyncio.CancelledError("operator abort"),
        ],
    )
    client, _session = _make_client(error)

    with pytest.raises(asyncio.CancelledError) as exc_info:
        await client.call_tool("check_host", {}, trace_context=_trace_context())

    assert exc_info.value.args == ("operator abort",)
    terminal = [
        event
        for event in client.audit_events
        if event.lifecycle.state
        in {
            LifecycleState.TIMED_OUT,
            LifecycleState.CANCELLED,
            LifecycleState.FAILED,
        }
    ]
    assert len(terminal) == 1
    assert terminal[0].lifecycle.state == LifecycleState.TIMED_OUT
    assert terminal[0].lifecycle.retry_kind == RetryKind.AMBIGUOUS_AFTER_SEND


@pytest.mark.asyncio
async def test_reconnect_server_preserves_timeout_marker_with_external_cancel(
    monkeypatch,
) -> None:
    client, _session = _make_client(
        RuntimeError("unused"),
        connect_params=_default_connect_params(),
    )
    conn = client._servers["test-server"]

    async def _fail(*_args, **_kwargs):
        raise BaseExceptionGroup(
            "connect",
            [
                asyncio.CancelledError(_MCP_TIMEOUT_CANCELLATION),
                asyncio.CancelledError("operator abort"),
            ],
        )

    monkeypatch.setattr(client, "connect_command", _fail)

    with pytest.raises(asyncio.CancelledError) as exc_info:
        await client._reconnect_server(conn)

    assert exc_info.value.args == ("operator abort",)
    assert getattr(exc_info.value, "mcp_timeout", False) is True


@pytest.mark.asyncio
async def test_reconnected_policy_refresh_timeout_with_external_cancel() -> None:
    client, _session = _make_client(RuntimeError("unused"))
    conn = client._servers["test-server"]

    class _BadSession:
        async def list_tools(self):
            raise BaseExceptionGroup(
                "list",
                [
                    asyncio.CancelledError(_MCP_TIMEOUT_CANCELLATION),
                    asyncio.CancelledError("operator abort"),
                ],
            )

    conn.session = _BadSession()  # type: ignore[assignment]

    with pytest.raises(_MCPRegistrationRefreshError) as exc_info:
        await client._reconnected_tool_policy_error(
            conn,
            "check_host",
            internal_dispatch=False,
        )

    assert exc_info.value.timed_out is True
    assert "operator abort" in str(exc_info.value)


@pytest.mark.asyncio
async def test_streamable_startup_timeout_with_external_cancel_keeps_marker(
    monkeypatch,
) -> None:
    class _MixedTransport:
        async def __aenter__(self):
            raise BaseExceptionGroup(
                "startup",
                [
                    asyncio.CancelledError(_MCP_TIMEOUT_CANCELLATION),
                    asyncio.CancelledError("operator abort"),
                ],
            )

        async def __aexit__(self, *_args):
            return False

    monkeypatch.setattr(
        "mcp.client.streamable_http.streamablehttp_client",
        lambda **_kwargs: _MixedTransport(),
    )
    client = AgentMCPClient()
    token = bind_trace_context(
        TraceContext(ticket_id="PERF-TEST", agent_id="test-agent")
    )
    try:
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await asyncio.wait_for(
                client.connect_streamable_http(url="http://controller:8889/mcp"),
                timeout=2,
            )
    finally:
        reset_trace_context(token)

    assert exc_info.value.args == ("operator abort",)
    assert getattr(exc_info.value, "mcp_timeout", False) is True
    terminal = [
        event
        for event in client.audit_events
        if event.lifecycle.state
        in {
            LifecycleState.TIMED_OUT,
            LifecycleState.CANCELLED,
            LifecycleState.FAILED,
        }
    ]
    assert len(terminal) == 1
    assert terminal[0].lifecycle.state == LifecycleState.TIMED_OUT
    assert terminal[0].outcome == OperationOutcome.TIMED_OUT


@pytest.mark.asyncio
async def test_list_tools_timeout_with_external_cancel_keeps_marker(
    monkeypatch,
) -> None:
    class _GoodTransport:
        async def __aenter__(self):
            return (object(), object())

        async def __aexit__(self, *_args):
            return False

    class _BadSession:
        def __init__(self, _read, _write):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def initialize(self):
            return None

        async def list_tools(self):
            raise BaseExceptionGroup(
                "list",
                [
                    asyncio.CancelledError(_MCP_TIMEOUT_CANCELLATION),
                    asyncio.CancelledError("operator abort"),
                ],
            )

    monkeypatch.setattr(
        "mcp.client.streamable_http.streamablehttp_client",
        lambda **_kwargs: _GoodTransport(),
    )
    monkeypatch.setattr("agents.mcp_client.ClientSession", _BadSession)
    client = AgentMCPClient()
    token = bind_trace_context(
        TraceContext(ticket_id="PERF-TEST", agent_id="test-agent")
    )
    try:
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await asyncio.wait_for(
                client.connect_streamable_http(
                    url="http://controller:8889/mcp",
                    name="controller",
                ),
                timeout=2,
            )
    finally:
        reset_trace_context(token)

    assert exc_info.value.args == ("operator abort",)
    assert getattr(exc_info.value, "mcp_timeout", False) is True
    terminal = [
        event
        for event in client.audit_events
        if event.lifecycle.state
        in {
            LifecycleState.TIMED_OUT,
            LifecycleState.CANCELLED,
            LifecycleState.FAILED,
        }
    ]
    assert len(terminal) == 1
    assert terminal[0].lifecycle.state == LifecycleState.TIMED_OUT
    assert terminal[0].outcome == OperationOutcome.TIMED_OUT


@pytest.mark.asyncio
async def test_reconnected_policy_caller_cancel_keeps_timeout_audit_flag(
    monkeypatch,
) -> None:
    client, _session = _make_client(RuntimeError("unused"))
    conn = client._servers["test-server"]

    class _BadSession:
        async def list_tools(self):
            raise BaseExceptionGroup(
                "list",
                [
                    asyncio.CancelledError(_MCP_TIMEOUT_CANCELLATION),
                    asyncio.CancelledError("operator abort"),
                ],
            )

    class _FakeCurrentTask:
        def cancelling(self):
            return 1

    conn.session = _BadSession()  # type: ignore[assignment]
    monkeypatch.setattr(
        "agents.mcp_client.asyncio.current_task",
        lambda: _FakeCurrentTask(),
    )

    with pytest.raises(asyncio.CancelledError) as exc_info:
        await client._reconnected_tool_policy_error(
            conn,
            "check_host",
            internal_dispatch=False,
        )

    assert exc_info.value.args == ("operator abort",)
    assert getattr(exc_info.value, "mcp_timeout", False) is True


@pytest.mark.asyncio
async def test_reconnected_policy_prefers_caller_message_over_grouped_external(
    monkeypatch,
) -> None:
    client, _session = _make_client(RuntimeError("unused"))
    conn = client._servers["test-server"]

    class _BadSession:
        async def list_tools(self):
            raise BaseExceptionGroup(
                "list",
                [
                    asyncio.CancelledError(_MCP_TIMEOUT_CANCELLATION),
                    asyncio.CancelledError("operator abort"),
                ],
            )

    class _FakeCurrentTask:
        _cancel_message = "caller abort"

        def cancelling(self):
            return 1

    conn.session = _BadSession()  # type: ignore[assignment]
    monkeypatch.setattr(
        "agents.mcp_client.asyncio.current_task",
        lambda: _FakeCurrentTask(),
    )

    with pytest.raises(asyncio.CancelledError) as exc_info:
        await client._reconnected_tool_policy_error(
            conn,
            "check_host",
            internal_dispatch=False,
        )

    assert exc_info.value.args == ("caller abort",)
    assert getattr(exc_info.value, "mcp_timeout", False) is True


@pytest.mark.asyncio
async def test_pre_hook_timeout_with_external_cancel_message() -> None:
    client, _session = _make_client(RuntimeError("unused"))
    client.pre_call_hook = AsyncMock(
        side_effect=BaseExceptionGroup(
            "hook",
            [
                asyncio.CancelledError(_MCP_TIMEOUT_CANCELLATION),
                asyncio.CancelledError("operator abort"),
            ],
        )
    )

    with pytest.raises(asyncio.CancelledError) as exc_info:
        await client.call_tool("check_host", {}, trace_context=_trace_context())

    assert exc_info.value.args == ("operator abort",)
    terminal = [
        event
        for event in client.audit_events
        if event.lifecycle.state
        in {
            LifecycleState.TIMED_OUT,
            LifecycleState.CANCELLED,
            LifecycleState.FAILED,
        }
    ]
    assert len(terminal) == 1
    assert terminal[0].lifecycle.state == LifecycleState.TIMED_OUT


@pytest.mark.asyncio
async def test_call_tool_reconnect_timeout_with_external_cancel_audits_timed_out(
    monkeypatch,
) -> None:
    client, _session = _make_client(
        RuntimeError("unused"),
        connect_params=_default_connect_params(),
    )
    conn = client._servers["test-server"]
    conn.session = None

    async def _fail(*_args, **_kwargs):
        raise BaseExceptionGroup(
            "connect",
            [
                asyncio.CancelledError(_MCP_TIMEOUT_CANCELLATION),
                asyncio.CancelledError("operator abort"),
            ],
        )

    monkeypatch.setattr(client, "connect_command", _fail)

    with pytest.raises(asyncio.CancelledError) as exc_info:
        await client.call_tool("check_host", {}, trace_context=_trace_context())

    assert exc_info.value.args == ("operator abort",)
    terminal = [
        event
        for event in client.audit_events
        if event.lifecycle.state
        in {
            LifecycleState.TIMED_OUT,
            LifecycleState.CANCELLED,
            LifecycleState.FAILED,
        }
    ]
    assert len(terminal) == 1
    assert terminal[0].lifecycle.state == LifecycleState.TIMED_OUT
    assert terminal[0].lifecycle.retry_kind == RetryKind.TRANSPORT_BEFORE_SEND
