"""Tests for Jumpstarter MCP attachment.

Tests conditional attachment based on ticket resource_provider
and tool filtering for agent scope control.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agents.jumpstarter_mcp import (
    AGENT_DEVICE_TOOLS,
    _JmpCallHook,
    attach_jumpstarter_mcp,
)
from agents.mcp_client import (
    _MCP_TIMEOUT_CANCELLATION,
    AgentMCPClient,
    MCPHookResult,
    MCPToolCallError,
    _ServerConnection,
)
from providers.tracing import (
    LifecycleState,
    RetryKind,
    TraceContext,
    bind_trace_context,
    reset_trace_context,
)


class TestToolSets:
    """Verify tool filtering sets are correct."""

    def test_device_tools_exclude_lease_management(self):
        assert "jmp_create_lease" not in AGENT_DEVICE_TOOLS
        assert "jmp_delete_lease" not in AGENT_DEVICE_TOOLS
        assert "jmp_list_leases" not in AGENT_DEVICE_TOOLS
        assert "jmp_list_exporters" not in AGENT_DEVICE_TOOLS

    def test_device_tools_include_interaction(self):
        assert "jmp_run" in AGENT_DEVICE_TOOLS
        assert "jmp_connect" in AGENT_DEVICE_TOOLS
        # jmp_disconnect intentionally excluded — MCP
        # connection must stay alive through benchmark
        assert "jmp_disconnect" not in AGENT_DEVICE_TOOLS
        assert "jmp_explore" in AGENT_DEVICE_TOOLS
        assert "jmp_drivers" in AGENT_DEVICE_TOOLS


def _make_mock_httpx(custom_fields, status_code=200):
    """Create a mock httpx context for attach_jumpstarter_mcp."""
    mock_response = MagicMock()
    mock_response.status_code = status_code
    mock_response.json.return_value = {
        "custom_fields": custom_fields,
    }

    mock_client = AsyncMock()
    mock_client.get = AsyncMock(return_value=mock_response)

    mock_cm = MagicMock()
    mock_cm.__aenter__ = AsyncMock(return_value=mock_client)
    mock_cm.__aexit__ = AsyncMock(return_value=False)
    return mock_cm


class TestAttachment:
    @pytest.mark.asyncio
    async def test_attaches_when_jumpstarter(self):
        """Attaches MCP when resource_provider is jumpstarter."""
        mcp = AsyncMock(spec=AgentMCPClient)
        mcp.connect_command = AsyncMock()
        context = TraceContext(ticket_id="PERF-TEST", agent_id="platform-agent")
        token = bind_trace_context(context)

        try:
            with patch("providers.execution.AuditedAsyncHTTPClient") as MockClient:
                MockClient.return_value = _make_mock_httpx(
                    {"resource_provider": "jumpstarter"}
                )

                result = await attach_jumpstarter_mcp(
                    mcp, "PERF-TEST", "http://localhost:8090"
                )
        finally:
            reset_trace_context(token)

        assert result is True
        mcp.connect_command.assert_called_once()
        call_kwargs = mcp.connect_command.call_args[1]
        assert call_kwargs["command"] == "jmp"
        assert call_kwargs["args"] == ["mcp", "serve"]
        assert call_kwargs["name"] == "jumpstarter"
        assert call_kwargs["ticket_id"] == "PERF-TEST"
        assert call_kwargs["agent_id"] == "platform-agent"

    @pytest.mark.asyncio
    async def test_skips_when_not_jumpstarter(self):
        """Does not attach when resource_provider is not jumpstarter."""
        mcp = AsyncMock(spec=AgentMCPClient)
        mcp.connect_command = AsyncMock()

        with patch("providers.execution.AuditedAsyncHTTPClient") as MockClient:
            MockClient.return_value = _make_mock_httpx({"resource_provider": "aws"})

            result = await attach_jumpstarter_mcp(
                mcp, "PERF-TEST", "http://localhost:8090"
            )

        assert result is False
        mcp.connect_command.assert_not_called()

    @pytest.mark.asyncio
    async def test_skips_when_no_provider(self):
        """Does not attach when no resource_provider is set."""
        mcp = AsyncMock(spec=AgentMCPClient)

        with patch("providers.execution.AuditedAsyncHTTPClient") as MockClient:
            MockClient.return_value = _make_mock_httpx({})

            result = await attach_jumpstarter_mcp(
                mcp, "PERF-TEST", "http://localhost:8090"
            )

        assert result is False

    @pytest.mark.asyncio
    async def test_handles_ticket_not_found(self):
        """Returns False when ticket lookup fails."""
        mcp = AsyncMock(spec=AgentMCPClient)

        with patch("providers.execution.AuditedAsyncHTTPClient") as MockClient:
            MockClient.return_value = _make_mock_httpx({}, status_code=404)

            result = await attach_jumpstarter_mcp(
                mcp, "PERF-BAD", "http://localhost:8090"
            )

        assert result is False


class TestInternalDispatch:
    @pytest.mark.asyncio
    async def test_jmp_connect_uses_explicit_internal_dispatch_contract(self):
        mcp = MagicMock(spec=AgentMCPClient)
        mcp.dispatch_internal_tool = AsyncMock(
            return_value=MCPHookResult(content="connected", request_sent=True)
        )
        hook = _JmpCallHook(mcp)
        context = TraceContext(
            ticket_id="PERF-TEST",
            agent_id="benchmark",
            mcp_correlation_request_id="corr-1",
        )
        token = bind_trace_context(context)
        try:
            result = await hook.pre_call("jmp_connect", {"lease_id": "lease-1"})
        finally:
            reset_trace_context(token)

        assert result == MCPHookResult(content="connected", request_sent=True)
        mcp.dispatch_internal_tool.assert_awaited_once()
        dispatch_call = mcp.dispatch_internal_tool.await_args
        assert dispatch_call.args == (
            "jmp_connect",
            {"lease_id": "lease-1"},
            context,
        )
        assert dispatch_call.kwargs["audit_state"].terminal_recorded is False

    @pytest.mark.asyncio
    async def test_jmp_connect_error_does_not_mark_hook_connected(self):
        mcp = MagicMock(spec=AgentMCPClient)
        mcp.dispatch_internal_tool = AsyncMock(
            return_value=MCPHookResult(
                content="MCP rejected",
                is_error=True,
                request_sent=True,
                retry_classification="intentional_agent_retry",
            )
        )
        hook = _JmpCallHook(mcp)
        token = bind_trace_context(
            TraceContext(
                ticket_id="PERF-TEST",
                agent_id="benchmark",
                mcp_correlation_request_id="corr-1",
            )
        )
        try:
            result = await hook.pre_call("jmp_connect", {})
        finally:
            reset_trace_context(token)

        assert result.is_error is True
        assert hook._connected is False


@pytest.mark.asyncio
async def test_jmp_connect_grouped_timeout_returns_hook_result(monkeypatch):
    monkeypatch.setattr("agents.jumpstarter_mcp._JMP_CONNECT_TIMEOUT", 0.01)
    mcp = MagicMock(spec=AgentMCPClient)

    async def _dispatch(*_args, **kwargs):
        audit_state = kwargs.get("audit_state")
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            if audit_state is not None:
                audit_state.terminal_recorded = True
            timeout = asyncio.CancelledError(_MCP_TIMEOUT_CANCELLATION)
            setattr(timeout, "mcp_audit_recorded", True)
            raise BaseExceptionGroup(
                "timeout cleanup",
                [timeout, RuntimeError("cleanup failed")],
            ) from None

    mcp.dispatch_internal_tool = AsyncMock(side_effect=_dispatch)
    hook = _JmpCallHook(mcp)
    token = bind_trace_context(
        TraceContext(ticket_id="PERF-TEST", agent_id="benchmark")
    )
    try:
        result = await hook.pre_call("jmp_connect", {})
    finally:
        reset_trace_context(token)

    assert result is not None
    assert result.is_error is True
    assert result.request_sent is True
    assert result.audit_recorded is True


@pytest.mark.asyncio
async def test_jmp_connect_grouped_timeout_records_one_terminal_event(monkeypatch):
    monkeypatch.setattr("agents.jumpstarter_mcp._JMP_CONNECT_TIMEOUT", 0.01)

    class _TimeoutSession:
        async def call_tool(self, name, arguments, meta=None):
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                raise BaseExceptionGroup(
                    "timeout cleanup",
                    [
                        asyncio.CancelledError(_MCP_TIMEOUT_CANCELLATION),
                        RuntimeError("cleanup failed"),
                    ],
                ) from None

    client = AgentMCPClient()
    conn = _ServerConnection(
        name="jumpstarter",
        session=_TimeoutSession(),  # type: ignore[arg-type]
        transport="stdio",
        endpoint="jmp",
        ticket_id="PERF-TEST",
        agent_id="benchmark",
        connected=True,
    )
    client._servers["jumpstarter"] = conn
    client._tool_routing["jmp_connect"] = "jumpstarter"
    client.pre_call_hook = _JmpCallHook(client).pre_call

    with pytest.raises(MCPToolCallError):
        await client.call_tool(
            "jmp_connect",
            {},
            trace_context=TraceContext(ticket_id="PERF-TEST", agent_id="benchmark"),
        )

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
async def test_await_cancelled_task_preserves_caller_cancellation(monkeypatch):
    from agents.jumpstarter_mcp import _await_cancelled_task

    class _FakeCurrentTask:
        def cancelling(self):
            return 1

    class _ChildAwaitable:
        def __init__(self, exc):
            self.exc = exc

        def __await__(self):
            async def _raise():
                raise self.exc

            return _raise().__await__()

        def cancelled(self):
            return True

    monkeypatch.setattr(
        "agents.jumpstarter_mcp.asyncio.current_task",
        lambda: _FakeCurrentTask(),
    )

    with pytest.raises(asyncio.CancelledError) as exc_info:
        await _await_cancelled_task(_ChildAwaitable(asyncio.CancelledError()))
    assert exc_info.value.args == ()

    with pytest.raises(asyncio.CancelledError) as exc_info:
        await _await_cancelled_task(
            _ChildAwaitable(
                BaseExceptionGroup(
                    "child",
                    [
                        asyncio.CancelledError(),
                        RuntimeError("cleanup failed"),
                    ],
                )
            )
        )
    assert exc_info.value.args == ()


@pytest.mark.asyncio
async def test_await_cancelled_task_fatal_group_beats_caller_cancellation(monkeypatch):
    from agents.jumpstarter_mcp import _await_cancelled_task

    class _FakeCurrentTask:
        def cancelling(self):
            return 1

    class _ChildAwaitable:
        def __await__(self):
            async def _raise():
                raise BaseExceptionGroup("child", [SystemExit(1)])

            return _raise().__await__()

        def cancelled(self):
            return True

    monkeypatch.setattr(
        "agents.jumpstarter_mcp.asyncio.current_task",
        lambda: _FakeCurrentTask(),
    )

    with pytest.raises(BaseExceptionGroup):
        await _await_cancelled_task(_ChildAwaitable())


@pytest.mark.asyncio
async def test_await_cancelled_task_preserves_caller_message(monkeypatch):
    from agents.jumpstarter_mcp import _await_cancelled_task

    class _FakeCurrentTask:
        _cancel_message = "operator abort"

        def cancelling(self):
            return 1

    class _ChildAwaitable:
        def __await__(self):
            async def _raise():
                raise asyncio.CancelledError(_MCP_TIMEOUT_CANCELLATION)

            return _raise().__await__()

        def cancelled(self):
            return True

    monkeypatch.setattr(
        "agents.jumpstarter_mcp.asyncio.current_task",
        lambda: _FakeCurrentTask(),
    )

    with pytest.raises(asyncio.CancelledError) as exc_info:
        await _await_cancelled_task(_ChildAwaitable())

    assert exc_info.value.args == ("operator abort",)


@pytest.mark.asyncio
async def test_await_cancelled_task_uses_drained_task_message(monkeypatch):
    from agents.jumpstarter_mcp import _await_cancelled_task

    class _FakeCurrentTask:
        def cancelling(self):
            return 1

    class _ChildAwaitable:
        _cancel_message = "operator abort"

        def __await__(self):
            async def _raise():
                raise asyncio.CancelledError()

            return _raise().__await__()

        def cancelled(self):
            return True

    monkeypatch.setattr(
        "agents.jumpstarter_mcp.asyncio.current_task",
        lambda: _FakeCurrentTask(),
    )

    with pytest.raises(asyncio.CancelledError) as exc_info:
        await _await_cancelled_task(_ChildAwaitable())

    assert exc_info.value.args == ("operator abort",)


@pytest.mark.asyncio
async def test_await_cancelled_task_preserves_delivered_message(monkeypatch):
    from agents.jumpstarter_mcp import _await_cancelled_task

    class _FakeCurrentTask:
        def cancelling(self):
            return 1

    class _ChildAwaitable:
        def __init__(self, exc):
            self.exc = exc

        def __await__(self):
            async def _raise():
                raise self.exc

            return _raise().__await__()

        def cancelled(self):
            return True

    monkeypatch.setattr(
        "agents.jumpstarter_mcp.asyncio.current_task",
        lambda: _FakeCurrentTask(),
    )

    with pytest.raises(asyncio.CancelledError) as exc_info:
        await _await_cancelled_task(
            _ChildAwaitable(asyncio.CancelledError("operator abort"))
        )
    assert exc_info.value.args == ("operator abort",)

    with pytest.raises(asyncio.CancelledError) as exc_info:
        await _await_cancelled_task(
            _ChildAwaitable(
                BaseExceptionGroup(
                    "child",
                    [
                        asyncio.CancelledError("operator abort"),
                        RuntimeError("cleanup failed"),
                    ],
                )
            )
        )
    assert exc_info.value.args == ("operator abort",)


@pytest.mark.asyncio
async def test_await_cancelled_task_handles_unhashable_cancellation_args(monkeypatch):
    from agents.jumpstarter_mcp import _await_cancelled_task

    class _FakeCurrentTask:
        def cancelling(self):
            return 1

    class _ChildAwaitable:
        def __await__(self):
            async def _raise():
                raise asyncio.CancelledError(["operator abort"])

            return _raise().__await__()

        def cancelled(self):
            return True

    monkeypatch.setattr(
        "agents.jumpstarter_mcp.asyncio.current_task",
        lambda: _FakeCurrentTask(),
    )

    with pytest.raises(asyncio.CancelledError) as exc_info:
        await _await_cancelled_task(_ChildAwaitable())

    assert exc_info.value.args == (["operator abort"],)


@pytest.mark.asyncio
async def test_await_cancelled_task_filters_internal_caller_marker(monkeypatch):
    from agents.jumpstarter_mcp import _await_cancelled_task

    class _FakeCurrentTask:
        _cancel_message = _MCP_TIMEOUT_CANCELLATION

        def cancelling(self):
            return 1

    class _ChildAwaitable:
        def __await__(self):
            async def _raise():
                raise asyncio.CancelledError(_MCP_TIMEOUT_CANCELLATION)

            return _raise().__await__()

        def cancelled(self):
            return True

    monkeypatch.setattr(
        "agents.jumpstarter_mcp.asyncio.current_task",
        lambda: _FakeCurrentTask(),
    )

    with pytest.raises(asyncio.CancelledError) as exc_info:
        await _await_cancelled_task(_ChildAwaitable())

    assert exc_info.value.args == ()


@pytest.mark.asyncio
async def test_await_cancelled_task_filters_internal_drained_marker(monkeypatch):
    from agents.jumpstarter_mcp import _await_cancelled_task

    class _FakeCurrentTask:
        def cancelling(self):
            return 1

    class _ChildAwaitable:
        _cancel_message = _MCP_TIMEOUT_CANCELLATION

        def __await__(self):
            async def _raise():
                raise asyncio.CancelledError()

            return _raise().__await__()

        def cancelled(self):
            return True

    monkeypatch.setattr(
        "agents.jumpstarter_mcp.asyncio.current_task",
        lambda: _FakeCurrentTask(),
    )

    with pytest.raises(asyncio.CancelledError) as exc_info:
        await _await_cancelled_task(_ChildAwaitable())

    assert exc_info.value.args == ()


@pytest.mark.asyncio
async def test_await_cancelled_task_filters_internal_group_marker(monkeypatch):
    from agents.jumpstarter_mcp import _await_cancelled_task

    class _FakeCurrentTask:
        def cancelling(self):
            return 1

    class _ChildAwaitable:
        def __await__(self):
            async def _raise():
                raise BaseExceptionGroup(
                    "child",
                    [
                        asyncio.CancelledError(_MCP_TIMEOUT_CANCELLATION),
                        RuntimeError("cleanup failed"),
                    ],
                )

            return _raise().__await__()

        def cancelled(self):
            return True

    monkeypatch.setattr(
        "agents.jumpstarter_mcp.asyncio.current_task",
        lambda: _FakeCurrentTask(),
    )

    with pytest.raises(asyncio.CancelledError) as exc_info:
        await _await_cancelled_task(_ChildAwaitable())

    assert exc_info.value.args == ()


@pytest.mark.asyncio
async def test_await_cancelled_task_prefers_external_group_message(monkeypatch):
    from agents.jumpstarter_mcp import _await_cancelled_task

    class _FakeCurrentTask:
        def cancelling(self):
            return 1

    class _ChildAwaitable:
        def __await__(self):
            async def _raise():
                raise BaseExceptionGroup(
                    "child",
                    [
                        asyncio.CancelledError(_MCP_TIMEOUT_CANCELLATION),
                        asyncio.CancelledError("operator abort"),
                    ],
                )

            return _raise().__await__()

        def cancelled(self):
            return True

    monkeypatch.setattr(
        "agents.jumpstarter_mcp.asyncio.current_task",
        lambda: _FakeCurrentTask(),
    )

    with pytest.raises(asyncio.CancelledError) as exc_info:
        await _await_cancelled_task(_ChildAwaitable())

    assert exc_info.value.args == ("operator abort",)
