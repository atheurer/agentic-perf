from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import httpx
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.shared.exceptions import McpError
from mcp.types import CONNECTION_CLOSED, PaginatedRequestParams

from agents.mcp_stdio import audited_stdio_client
from agents.tool_ownership import owner_harness_from_tool, tool_visible_to_model
from providers.llm.base import ToolDefinition
from providers.redaction import get_shared_redactor
from providers.tracing import (
    ActionDescriptor,
    ActionType,
    ErrorDescriptor,
    LifecycleDescriptor,
    LifecycleState,
    MCPIdentity,
    OperationOutcome,
    ProducerIdentity,
    RetryKind,
    TraceContext,
    TraceEventV1,
    bind_trace_context,
    current_trace_context,
    reset_trace_context,
    trace_context_environment,
)
from providers.tracing.client import TraceClient, TraceDeliveryError

logger = logging.getLogger(__name__)

# Retained solely as a unit-test injection seam.  Production stdio connections
# always use the agent-owned transport below, never the SDK's hidden-factory
# transport.
_SDK_STDIO_CLIENT = stdio_client
_MCP_TIMEOUT_CANCELLATION = "agentic-perf-mcp-timeout"
_MCP_PROVIDER_CANCELLATION = "agentic-perf-mcp-provider-cancellation"
_MAX_RESOURCE_LIST_PAGES = 100


class MCPToolCallError(RuntimeError):
    """An MCP failure annotated with whether the request may have reached it."""

    def __init__(
        self,
        message: str,
        retry_classification: Literal[
            "validation",
            "intentional_agent_retry",
            "transport_before_send",
            "ambiguous_after_send",
            "service_unavailable",
            "request_rejected",
        ],
    ) -> None:
        super().__init__(message)
        self.retry_classification = retry_classification


class _MCPRegistrationRefreshError(RuntimeError):
    """Tool registration could not be checked before a reconnected call."""

    def __init__(
        self,
        tool_name: str,
        *,
        timed_out: bool,
        detail: str | None = None,
    ) -> None:
        message = f"Could not verify tool {tool_name!r} after MCP reconnect"
        if detail:
            message = f"{message}: {detail}"
        super().__init__(message)
        self.timed_out = timed_out
        self.detail = detail


@dataclass(frozen=True)
class MCPHookResult:
    """Explicit result contract for provider hooks and internal dispatch.

    Ordinary hooks may continue returning ``str | None``. Hooks that dispatch
    MCP requests themselves use this result so the client can distinguish an
    audited request/response from a local short-circuit or rejection.
    """

    content: str
    is_error: bool = False
    request_sent: bool = False
    retry_classification: Literal[
        "validation",
        "intentional_agent_retry",
        "transport_before_send",
        "ambiguous_after_send",
        "service_unavailable",
        "request_rejected",
    ] = "intentional_agent_retry"
    audit_recorded: bool = False


@dataclass
class _MCPDispatchAuditState:
    """Mutable ownership handoff for a provider-owned dispatch task."""

    terminal_recorded: bool = False
    request_sent: bool | None = None
    retry_classification: (
        Literal[
            "validation",
            "intentional_agent_retry",
            "transport_before_send",
            "ambiguous_after_send",
            "service_unavailable",
            "request_rejected",
        ]
        | None
    ) = None


# Exception types that indicate an MCP subprocess or network transport has
# disconnected.  When one of these is raised during ``call_tool`` / session
# interaction we attempt an automatic reconnect instead of failing immediately.
_DISCONNECT_ERRORS: tuple[type[BaseException], ...] = (
    BrokenPipeError,
    ConnectionResetError,
    ConnectionAbortedError,
    ConnectionRefusedError,
    EOFError,
)


def _exception_leaves(exc: BaseException) -> list[BaseException]:
    """Flatten a (possibly nested) exception group into its visible leaves.

    Group children are visited first.  For each visited exception, an explicit
    ``__cause__`` wins over the implicit ``__context__``; the latter is skipped
    when ``raise ... from None`` set ``__suppress_context__``.
    """
    leaves: list[BaseException] = []
    pending: list[BaseException] = [exc]
    seen: set[int] = set()
    while pending:
        current = pending.pop(0)
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, BaseExceptionGroup) and current.exceptions:
            pending[0:0] = list(current.exceptions)
        else:
            leaves.append(current)
        if current.__cause__ is not None:
            pending.append(current.__cause__)
        elif not current.__suppress_context__ and current.__context__ is not None:
            pending.append(current.__context__)
    return leaves


def _exception_leaf_text(exc: BaseException) -> str:
    """Render the root cause rather than "unhandled errors in a TaskGroup"."""
    texts: list[str] = []
    for leaf in _exception_leaves(exc):
        text = str(leaf).strip() or type(leaf).__name__
        if text not in texts:
            texts.append(text)
    return "; ".join(texts) if texts else str(exc)


def _caller_cancellation_error(
    *,
    fallback_task: asyncio.Task[Any] | None = None,
) -> asyncio.CancelledError:
    """Recreate the current task cancellation, preserving its message."""
    task = asyncio.current_task()
    message = getattr(task, "_cancel_message", None) if task is not None else None
    if message is None and fallback_task is not None:
        message = getattr(fallback_task, "_cancel_message", None)
    return (
        asyncio.CancelledError(message)
        if message is not None
        else asyncio.CancelledError()
    )


def _classify_tool_exception(exc: BaseException) -> str:
    """Classify a tool failure for retry and audit metadata."""
    leaves = _exception_leaves(exc)
    statuses = [
        leaf.response.status_code
        for leaf in leaves
        if isinstance(leaf, httpx.HTTPStatusError)
    ]
    if statuses:
        if any(status in {408, 425} or status >= 500 for status in statuses):
            return "ambiguous_after_send"
        if any(400 <= status < 500 for status in statuses):
            return "request_rejected"
    if any(
        isinstance(leaf, (httpx.ConnectError, httpx.ConnectTimeout)) for leaf in leaves
    ):
        return "service_unavailable"
    if any(
        isinstance(
            leaf,
            (
                httpx.ReadError,
                httpx.ReadTimeout,
                httpx.WriteError,
                httpx.RemoteProtocolError,
            ),
        )
        for leaf in leaves
    ):
        return "ambiguous_after_send"
    if any(isinstance(leaf, (ConnectionError, OSError)) for leaf in leaves):
        return "service_unavailable"
    if any(isinstance(leaf, McpError) for leaf in leaves):
        return "request_rejected"
    return "ambiguous_after_send"


def _group_members(exc: BaseException) -> list[BaseException]:
    """Flatten group members without following cause/context chains."""
    members: list[BaseException] = []
    pending: list[BaseException] = [exc]
    seen: set[int] = set()
    while pending:
        current = pending.pop(0)
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, BaseExceptionGroup) and current.exceptions:
            pending[0:0] = list(current.exceptions)
        else:
            members.append(current)
    return members


def _is_internal_cancellation_args(args: tuple[Any, ...]) -> bool:
    return len(args) == 1 and (
        args[0] == _MCP_TIMEOUT_CANCELLATION or args[0] == _MCP_PROVIDER_CANCELLATION
    )


def _group_has_timeout_marker(exc: BaseException) -> bool:
    return any(
        isinstance(member, asyncio.CancelledError)
        and member.args == (_MCP_TIMEOUT_CANCELLATION,)
        for member in _group_members(exc)
    )


def _group_cancellation(exc: BaseException) -> asyncio.CancelledError | None:
    """Return the best cancellation member hidden inside an exception group.

    A cancellation carrying an external message wins over an internal timeout
    or provider marker.  Otherwise the timeout marker wins over a plain
    cancellation, so nested task-group cleanup cannot hide the timeout.
    """
    timeout: asyncio.CancelledError | None = None
    fallback: asyncio.CancelledError | None = None
    for member in _group_members(exc):
        if not isinstance(member, asyncio.CancelledError):
            continue
        if member.args and not _is_internal_cancellation_args(member.args):
            return member
        if member.args == (_MCP_TIMEOUT_CANCELLATION,):
            timeout = timeout or member
        elif fallback is None:
            fallback = member
    return timeout or fallback


def _is_disconnect_error(exc: BaseException) -> bool:
    """Return True if *exc* or any group leaf looks like a disconnection."""
    # MCP reports an abruptly closed stdio peer as a JSON-RPC error instead
    # of letting the underlying stream exception escape from call_tool.
    for current in _exception_leaves(exc):
        if isinstance(current, _DISCONNECT_ERRORS):
            return True
        if isinstance(current, McpError) and current.error.code == CONNECTION_CLOSED:
            return True
        # anyio / asyncio may wrap the real error; inspect the full chain.
        if type(current).__name__ in {
            "BrokenResourceError",
            "ClosedResourceError",
            "ClosedResourceSendError",
            "EndOfStream",
        }:
            return True
    return False


@dataclass
class _ConnectParams:
    """Immutable snapshot of the arguments needed to re-establish a connection.

    The args and env may contain credentials. __repr__ is overridden to
    prevent accidental exposure in logs or crash dumps.
    """

    command: str
    args: list[str]
    env: dict[str, str]
    ticket_id: str | None
    agent_id: str | None

    def __repr__(self) -> str:
        return (
            f"_ConnectParams(command={self.command!r}, "
            f"args=<{len(self.args)} args>, env=<{len(self.env)} vars>, "
            f"ticket_id={self.ticket_id!r}, "
            f"agent_id={self.agent_id!r})"
        )


@dataclass
class _ServerConnection:
    name: str
    session: ClientSession | None
    transport: str = "unknown"
    session_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    reconnect_generation: int = 0
    _reconnect_origin_session_id: str | None = None
    endpoint: str | None = None
    client_process_identity: str | None = None
    subprocess_pid: int | None = None
    ticket_id: str | None = None
    agent_id: str | None = None
    subprocess_pid_capture: str = "not_applicable"
    connected: bool = False
    _shutdown: asyncio.Event = field(default_factory=asyncio.Event)
    _task: asyncio.Task[None] | None = None
    _connect_params: _ConnectParams | None = None
    _reconnect_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _last_reconnect_error: str | None = field(default=None, repr=False)


class AgentMCPClient:
    """MCP client that connects to one or more MCP servers.

    Supports three transport modes:
    - stdio: connect() / connect_command() for subprocess servers
    - SSE: connect_sse() for remote servers via Server-Sent Events
    - StreamableHTTP: connect_streamable_http() for remote servers
      via HTTP with streaming

    Call any connect method once per server. list_tools() merges
    tools from all servers. call_tool() routes to the server that
    provides the tool. Tool name conflicts across servers raise
    ValueError at connect time.
    """

    def __init__(
        self,
        *,
        trace_context: TraceContext | None = None,
        trace_client: TraceClient | None = None,
        audit_hook: Any = None,
    ) -> None:
        self._servers: dict[str, _ServerConnection] = {}
        self._tool_routing: dict[str, str] = {}
        self._tool_owners: dict[str, str] = {}
        self._tool_owner_overrides: dict[tuple[str, str], str] = {}
        self._hidden_owned_tools: set[tuple[str, str]] = set()
        self._ownership_required_servers: set[str] = set()
        self._resource_uri_prefixes: dict[str, tuple[str, ...]] = {}
        self._selected_harness: str | None = None
        self._lifecycle_lock = asyncio.Lock()
        self._disconnect_lock = asyncio.Lock()
        self._disconnect_requests = 0
        self._disconnect_group_completed = False
        self._closing = False
        self._reconnect_startup_tasks: set[asyncio.Task[None]] = set()
        self._connection_startup_tasks: set[asyncio.Task[None]] = set()
        self._retiring_connection_tasks: set[asyncio.Task[None]] = set()
        self._connection_startup_locks: dict[str, asyncio.Lock] = {}
        self.trace_context = trace_context
        # Optional hook for provider-specific call_tool behavior (e.g.,
        # Jumpstarter connect guards). It may return a string for a local
        # short-circuit or MCPHookResult for an audited internal dispatch.
        self.pre_call_hook: Any = None
        # Optional hook for post-processing tool results.
        # Signature: (name, content) -> str
        self.post_call_hook: Any = None
        self.audit_events: list[TraceEventV1] = []
        self._audit_hook = audit_hook
        self._injected_trace_client = trace_client
        self._trace_client = trace_client
        self._owns_trace_client = False
        self._ensure_trace_client()
        from agents.fencing import current_fence_context

        self._fence_context = current_fence_context()

    def set_harness_context(self, harness: str) -> None:
        """Bind owned tool discovery and dispatch to the selected ticket harness."""
        self._selected_harness = harness

    def register_tool_owner(
        self,
        server_name: str,
        tool_name: str,
        owner_harness: str,
        *,
        visible_to_model: bool = True,
    ) -> None:
        """Declare owner and model visibility for a remote tool registration."""
        if not server_name or not tool_name or not owner_harness:
            raise ValueError("server, tool, and owner harness are required")
        if not isinstance(visible_to_model, bool):
            raise ValueError("visible_to_model must be a boolean")
        key = (server_name, tool_name)
        existing_owner = self._tool_owner_overrides.get(key)
        if existing_owner is None and self._tool_routing.get(tool_name) == server_name:
            existing_owner = self._tool_owners.get(tool_name)
        if existing_owner is not None and existing_owner != owner_harness:
            raise ValueError(
                f"Tool {tool_name!r} from {server_name!r} has conflicting "
                "harness owner registrations"
            )
        self._tool_owner_overrides[key] = owner_harness
        if visible_to_model:
            self._hidden_owned_tools.discard(key)
        else:
            self._hidden_owned_tools.add(key)
        if self._tool_routing.get(tool_name) == server_name:
            self._tool_owners[tool_name] = owner_harness

    def require_tool_ownership(self, server_name: str) -> None:
        """Fail closed for external registration groups with owned tools."""
        if not server_name:
            raise ValueError("server_name is required")
        self._ownership_required_servers.add(server_name)

    def register_resource_scope(
        self,
        server_name: str,
        allowed_prefixes: set[str] | tuple[str, ...] | list[str],
    ) -> None:
        """Restrict resource reads for one server to approved URI prefixes."""
        if not server_name:
            raise ValueError("server_name is required")
        normalized = tuple(
            dict.fromkeys(
                prefix
                for prefix in allowed_prefixes
                if isinstance(prefix, str) and prefix
            )
        )
        if not normalized:
            raise ValueError("at least one allowed resource URI prefix is required")
        self._resource_uri_prefixes[server_name] = normalized

    def _tool_owner(self, server_name: str, tool: Any) -> str | None:
        declared = owner_harness_from_tool(tool)
        configured = self._tool_owner_overrides.get((server_name, tool.name))
        if declared and configured and declared != configured:
            raise ValueError(
                f"Tool {tool.name!r} from {server_name!r} declares conflicting "
                "harness owners"
            )
        return declared or configured

    def _ensure_trace_client(self) -> None:
        """Attach the configured recorder when the client is in use."""
        if self._trace_client is not None:
            return
        if self._injected_trace_client is not None:
            self._trace_client = self._injected_trace_client
            self._owns_trace_client = False
            return
        token = os.environ.get("AGENTIC_PERF_API_TOKEN", "")
        url = os.environ.get("STATE_STORE_URL", "")
        if token and url:
            self._trace_client = TraceClient(url, token)
            self._owns_trace_client = True

    async def connect(
        self,
        server_script: str,
        name: str | None = None,
        env: dict[str, str] | None = None,
        ticket_id: str | None = None,
        agent_id: str | None = None,
    ) -> None:
        """Connect to a Python MCP server script.

        Launches the script with the current Python interpreter.
        For non-Python MCP servers (e.g., Jumpstarter's
        ``jmp mcp serve``), use connect_command() instead.
        """
        await self.connect_command(
            command=sys.executable,
            args=[server_script],
            name=name or server_script,
            env=env,
            ticket_id=ticket_id,
            agent_id=agent_id,
        )

    async def connect_ticket_server(
        self,
        server_script: str,
        *,
        name: str,
        ticket_id: str,
        state_store_url: str,
        agent_name: str,
    ) -> None:
        """Connect an agent-owned MCP server with required ticket identity.

        Generic and external MCP servers may use :meth:`connect`. Every local
        server participating in ticket execution must use this method so its
        workspace, state-store access, phase scoping, and audit attribution
        cannot silently lose caller identity.
        """
        required = {
            "TICKET_ID": ticket_id,
            "STATE_STORE_URL": state_store_url,
            "AGENT_NAME": agent_name,
        }
        # The API token is required for mutating-audit paths inside the
        # server (the SSH executor builds its trace recorder from it) —
        # without it, every mutating SSH command in ticket MCP servers
        # fails closed (#1336).
        api_token = os.environ.get("AGENTIC_PERF_API_TOKEN", "")
        if api_token:
            required["AGENTIC_PERF_API_TOKEN"] = api_token
        if agent_name == "benchmark-agent":
            from state_store.auth import read_validator_token_from_file

            validator_token = read_validator_token_from_file()
            if validator_token:
                required["AGENTIC_PERF_BENCHMARK_VALIDATOR_TOKEN"] = validator_token
        session_id = os.environ.get("AGENTIC_PERF_ORCHESTRATOR_SESSION_ID", "")
        epoch = os.environ.get("AGENTIC_PERF_ORCHESTRATOR_EPOCH", "")
        if session_id and epoch:
            required.update(
                {
                    "AGENTIC_PERF_ORCHESTRATOR_SESSION_ID": session_id,
                    "AGENTIC_PERF_ORCHESTRATOR_EPOCH": epoch,
                }
            )
        if self._fence_context is not None:
            required.update(
                {
                    "AGENTIC_PERF_ORCHESTRATOR_SESSION_ID": self._fence_context.session_id,
                    "AGENTIC_PERF_ORCHESTRATOR_EPOCH": str(self._fence_context.epoch),
                    "AGENTIC_PERF_CLAIM_ID": self._fence_context.claim_id,
                }
            )
        missing = [key for key, value in required.items() if not str(value).strip()]
        if missing:
            raise ValueError(
                "ticket-scoped MCP server requires non-empty " + ", ".join(missing)
            )
        trace_context = self.trace_context or current_trace_context()
        if trace_context is not None:
            required.update(trace_context_environment(trace_context))
        await self.connect(
            server_script,
            name=name,
            env=required,
            ticket_id=ticket_id,
            agent_id=agent_name,
        )

    async def connect_command(
        self,
        command: str,
        args: list[str] | None = None,
        name: str | None = None,
        env: dict[str, str] | None = None,
        ticket_id: str | None = None,
        agent_id: str | None = None,
        _expected_connection: _ServerConnection | None = None,
        _expected_generation: int | None = None,
    ) -> None:
        """Connect to an MCP server started by an arbitrary command.

        This supports non-Python MCP servers such as Jumpstarter
        (``jmp mcp serve``) or any other binary that speaks MCP
        over stdio. The underlying transport is identical to
        connect() — only the launch command differs.

        Args:
            command: The executable to run (e.g., "jmp").
            args: Arguments to pass (e.g., ["mcp", "serve"]).
            name: Display name for logging and tool routing.
            env: Extra environment variables (merged with
                os.environ).
        """
        if name is None:
            name = command

        project_root = str(Path(__file__).resolve().parent.parent)
        base_env = {**os.environ}
        existing = base_env.get("PYTHONPATH", "")
        if project_root not in existing.split(os.pathsep):
            base_env["PYTHONPATH"] = (
                f"{project_root}{os.pathsep}{existing}" if existing else project_root
            )
        merged_env = {**base_env, **(env or {})}
        args_snapshot = list(args) if args is not None else []

        params = StdioServerParameters(
            command=command,
            args=args_snapshot.copy(),
            env=merged_env,
        )
        process_holder: list[Any] = []
        transport_cm = (
            stdio_client(params)
            if stdio_client is not _SDK_STDIO_CLIENT
            else audited_stdio_client(params, process_holder.append)
        )
        connect_params = _ConnectParams(
            command=command,
            args=args_snapshot.copy(),
            env=merged_env,
            ticket_id=ticket_id,
            agent_id=agent_id,
        )
        await self._connect_transport(
            name,
            transport_cm,
            transport="stdio",
            endpoint=command,
            ticket_id=ticket_id,
            agent_id=agent_id,
            subprocess_process_holder=process_holder,
            connect_params=connect_params,
            expected_connection=_expected_connection,
            expected_generation=_expected_generation,
        )

    async def connect_sse(
        self,
        url: str,
        name: str | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 30,
        sse_read_timeout: float = 300,
        trust: bool = False,
    ) -> None:
        """Connect to a remote MCP server via SSE transport.

        The server must expose an SSE endpoint (typically at
        /sse or /mcp). The client maintains a persistent
        connection for server-to-client messages.

        Args:
            url: SSE endpoint URL (e.g.,
                "http://domain-mcp.lab:8080/mcp").
            name: Display name for logging and tool routing.
            headers: HTTP headers (e.g., Authorization).
            timeout: Connection timeout in seconds.
            sse_read_timeout: Read timeout for SSE stream.
            trust: If True, disable SSL certificate
                verification (for self-signed certs).
        """
        from mcp.client.sse import sse_client

        if name is None:
            name = url

        kwargs: dict[str, Any] = {
            "url": url,
            "headers": headers,
            "timeout": timeout,
            "sse_read_timeout": sse_read_timeout,
        }
        if trust:
            import httpx

            def _insecure_factory(*args: Any, **kw: Any) -> httpx.AsyncClient:
                return httpx.AsyncClient(verify=False, *args, **kw)  # nosec B501 — user explicitly set trust=True

            kwargs["httpx_client_factory"] = _insecure_factory

        transport_cm = sse_client(**kwargs)
        await self._connect_transport(name, transport_cm, transport="sse", endpoint=url)

    async def connect_streamable_http(
        self,
        url: str,
        name: str | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 30,
        sse_read_timeout: float = 300,
        trust: bool = False,
    ) -> None:
        """Connect to a remote MCP server via StreamableHTTP.

        The server must expose an MCP endpoint that supports
        the StreamableHTTP protocol (typically at /mcp/http).

        Args:
            url: MCP endpoint URL (e.g.,
                "http://domain-mcp.lab:8080/mcp/http").
            name: Display name for logging and tool routing.
            headers: HTTP headers (e.g., Authorization).
            timeout: Request timeout in seconds.
            sse_read_timeout: Read timeout for streaming.
            trust: If True, disable SSL certificate
                verification (for self-signed certs).
        """
        from mcp.client.streamable_http import (
            streamablehttp_client,
        )

        if name is None:
            name = url

        kwargs: dict[str, Any] = {
            "url": url,
            "headers": headers,
            "timeout": timeout,
            "sse_read_timeout": sse_read_timeout,
        }
        if trust:
            import httpx

            def _insecure_factory(*args: Any, **kw: Any) -> httpx.AsyncClient:
                return httpx.AsyncClient(verify=False, *args, **kw)  # nosec B501 — user explicitly set trust=True

            kwargs["httpx_client_factory"] = _insecure_factory

        transport_cm = streamablehttp_client(**kwargs)
        await self._connect_transport(
            name, transport_cm, transport="streamable_http", endpoint=url
        )

    async def _connect_transport(
        self,
        name: str,
        transport_cm: Any,
        *,
        transport: str,
        endpoint: str | None,
        ticket_id: str | None = None,
        agent_id: str | None = None,
        subprocess_process_holder: list[Any] | None = None,
        connect_params: _ConnectParams | None = None,
        expected_connection: _ServerConnection | None = None,
        expected_generation: int | None = None,
    ) -> None:
        task = asyncio.current_task()
        if task is None:
            raise RuntimeError("MCP connection startup requires an asyncio task")

        async with self._lifecycle_lock:
            if self._closing:
                raise asyncio.CancelledError()
            self._ensure_trace_client()
            startup_lock = self._connection_startup_locks.setdefault(
                name, asyncio.Lock()
            )
            self._connection_startup_tasks.add(task)

        try:
            async with startup_lock:
                if expected_connection is not None:
                    async with self._lifecycle_lock:
                        if self._closing:
                            raise asyncio.CancelledError()
                        current = self._servers.get(name)
                        if (
                            current is not expected_connection
                            or current.reconnect_generation != expected_generation
                        ):
                            return
                await self._connect_transport_impl(
                    name,
                    transport_cm,
                    transport=transport,
                    endpoint=endpoint,
                    ticket_id=ticket_id,
                    agent_id=agent_id,
                    subprocess_process_holder=subprocess_process_holder,
                    connect_params=connect_params,
                    expected_connection=expected_connection,
                )
        finally:
            async with self._lifecycle_lock:
                self._connection_startup_tasks.discard(task)

    async def _connect_transport_impl(
        self,
        name: str,
        transport_cm: Any,
        *,
        transport: str,
        endpoint: str | None,
        ticket_id: str | None = None,
        agent_id: str | None = None,
        subprocess_process_holder: list[Any] | None = None,
        connect_params: _ConnectParams | None = None,
        expected_connection: _ServerConnection | None = None,
    ) -> None:
        """Shared connection logic for all transports.

        Runs the transport and session context managers in a
        dedicated background task so their anyio cancel scopes
        stay isolated from the agent's main task. Without this,
        anyio's _deliver_cancellation retries via call_soon
        whenever the agent awaits asyncio.to_thread (LLM calls),
        burning 100% CPU on one core.
        """
        previous = self._servers.get(name)
        generation = 0
        previous_routes: set[str] = set()
        if previous is not None:
            generation = previous.reconnect_generation + 1
            previous_routes = {
                tool for tool, server in self._tool_routing.items() if server == name
            }
        ready: asyncio.Future[ClientSession] = (
            asyncio.get_running_loop().create_future()
        )
        shutdown = asyncio.Event()
        conn = _ServerConnection(
            name=name,
            session=None,
            transport=transport,
            session_id=uuid.uuid4().hex,
            reconnect_generation=generation,
            _reconnect_origin_session_id=(
                expected_connection.session_id
                if expected_connection is not None
                else None
            ),
            endpoint=endpoint,
            client_process_identity=f"pid:{os.getpid()}",
            ticket_id=ticket_id,
            agent_id=agent_id,
            subprocess_pid_capture=(
                "pending" if transport == "stdio" else "not_applicable"
            ),
            _shutdown=shutdown,
            _connect_params=connect_params,
        )
        self._record_boundary(conn, LifecycleState.CONNECTING)
        startup_terminal_recorded = False
        startup_cancellation_state = LifecycleState.CANCELLED
        conflicting_tool: str | None = None
        conflicting_server: str | None = None
        previous_task: asyncio.Task[None] | None = None

        def _cancellation_state(exc: asyncio.CancelledError) -> LifecycleState:
            return (
                LifecycleState.TIMED_OUT
                if exc.args == (_MCP_TIMEOUT_CANCELLATION,)
                else LifecycleState.CANCELLED
            )

        async def _hold_connection() -> None:
            nonlocal startup_terminal_recorded, startup_cancellation_state
            try:
                async with transport_cm as streams:
                    read_stream = streams[0]
                    write_stream = streams[1]
                    async with ClientSession(read_stream, write_stream) as session:
                        if subprocess_process_holder:
                            conn.subprocess_pid = subprocess_process_holder[0].pid
                            conn.subprocess_pid_capture = "captured"
                        self._record_boundary(
                            conn, LifecycleState.REQUEST_SENT, tool_name="initialize"
                        )
                        await session.initialize()
                        self._record_boundary(
                            conn,
                            LifecycleState.RESPONSE_RECEIVED,
                            tool_name="initialize",
                            outcome=OperationOutcome.SUCCESS,
                        )
                        ready.set_result(session)
                        await shutdown.wait()
            except asyncio.CancelledError as cancellation:
                if not ready.done():
                    startup_terminal_recorded = True
                    self._record_boundary(
                        conn,
                        startup_cancellation_state,
                        tool_name="initialize",
                        outcome=(
                            OperationOutcome.TIMED_OUT
                            if startup_cancellation_state == LifecycleState.TIMED_OUT
                            else OperationOutcome.CANCELLED
                        ),
                        error=cancellation,
                    )
                    ready.cancel(cancellation.args[0] if cancellation.args else None)
                elif self._servers.get(name) is conn:
                    startup_terminal_recorded = True
                    self._record_boundary(
                        conn,
                        startup_cancellation_state,
                        outcome=OperationOutcome.CANCELLED,
                        tool_name="server_exit",
                        error=asyncio.CancelledError(),
                    )
                raise
            except BaseExceptionGroup as exc:
                fatal = next(
                    (
                        member
                        for member in _group_members(exc)
                        if isinstance(member, BaseException)
                        and not isinstance(member, Exception)
                        and not isinstance(member, asyncio.CancelledError)
                    ),
                    None,
                )
                if fatal is not None:
                    if not ready.done():
                        startup_terminal_recorded = True
                        self._record_boundary(
                            conn,
                            LifecycleState.FAILED,
                            outcome=OperationOutcome.FAILURE,
                            tool_name="initialize",
                            error=exc,
                        )
                        ready.set_exception(exc)
                    elif self._servers.get(name) is conn:
                        startup_terminal_recorded = True
                        self._record_boundary(
                            conn,
                            LifecycleState.FAILED,
                            outcome=OperationOutcome.FAILURE,
                            tool_name="server_exit",
                            error=exc,
                        )
                    raise
                cancellation = _group_cancellation(exc)
                if cancellation is not None:
                    startup_cancellation_state = (
                        LifecycleState.TIMED_OUT
                        if _group_has_timeout_marker(exc)
                        else LifecycleState.CANCELLED
                    )
                    if not ready.done():
                        startup_terminal_recorded = True
                        self._record_boundary(
                            conn,
                            startup_cancellation_state,
                            tool_name="initialize",
                            outcome=(
                                OperationOutcome.TIMED_OUT
                                if startup_cancellation_state
                                == LifecycleState.TIMED_OUT
                                else OperationOutcome.CANCELLED
                            ),
                            error=exc,
                        )
                        ready.cancel(
                            cancellation.args[0] if cancellation.args else None
                        )
                    elif self._servers.get(name) is conn:
                        startup_terminal_recorded = True
                        self._record_boundary(
                            conn,
                            startup_cancellation_state,
                            outcome=(
                                OperationOutcome.TIMED_OUT
                                if startup_cancellation_state
                                == LifecycleState.TIMED_OUT
                                else OperationOutcome.CANCELLED
                            ),
                            tool_name="server_exit",
                            error=exc,
                        )
                    setattr(
                        cancellation,
                        "mcp_timeout",
                        startup_cancellation_state == LifecycleState.TIMED_OUT,
                    )
                    raise cancellation
                if not ready.done():
                    startup_terminal_recorded = True
                    self._record_boundary(
                        conn,
                        LifecycleState.FAILED,
                        outcome=OperationOutcome.FAILURE,
                        tool_name="initialize",
                        error=exc,
                    )
                    ready.set_exception(exc)
                elif self._servers.get(name) is conn:
                    startup_terminal_recorded = True
                    self._record_boundary(
                        conn,
                        LifecycleState.FAILED,
                        outcome=OperationOutcome.FAILURE,
                        tool_name="server_exit",
                        error=exc,
                    )
                raise
            except Exception as exc:
                if not ready.done():
                    startup_terminal_recorded = True
                    self._record_boundary(
                        conn,
                        LifecycleState.FAILED,
                        outcome=OperationOutcome.FAILURE,
                        tool_name="initialize",
                        error=exc,
                    )
                    ready.set_exception(exc)
                elif self._servers.get(name) is conn:
                    startup_terminal_recorded = True
                    self._record_boundary(
                        conn,
                        LifecycleState.FAILED,
                        outcome=OperationOutcome.FAILURE,
                        tool_name="server_exit",
                        error=exc,
                    )
                raise

        task = asyncio.create_task(_hold_connection(), name=f"mcp:{name}")

        async def _cleanup_connection() -> None:
            owns_current_connection = self._servers.get(name) is conn
            if conn.connected:
                self._record_boundary(conn, LifecycleState.DISCONNECTED)
                conn.connected = False
            if owns_current_connection:
                self._servers.pop(name, None)
                self._tool_routing = {
                    tool: server
                    for tool, server in self._tool_routing.items()
                    if server != name
                }
            conn._shutdown.set()
            if not task.done():
                task.cancel()
            with contextlib.suppress(Exception, BaseException):
                await task

        try:
            session = await ready
        except asyncio.CancelledError as exc:
            if startup_cancellation_state != LifecycleState.TIMED_OUT:
                startup_cancellation_state = _cancellation_state(exc)
            setattr(
                exc,
                "mcp_timeout",
                startup_cancellation_state == LifecycleState.TIMED_OUT,
            )
            if not startup_terminal_recorded:
                startup_terminal_recorded = True
                self._record_boundary(
                    conn,
                    startup_cancellation_state,
                    tool_name="initialize",
                    outcome=(
                        OperationOutcome.TIMED_OUT
                        if startup_cancellation_state == LifecycleState.TIMED_OUT
                        else OperationOutcome.CANCELLED
                    ),
                    error=exc,
                )
            await _cleanup_connection()
            raise
        except (Exception, BaseException):
            await _cleanup_connection()
            raise

        try:
            async with self._lifecycle_lock:
                connection_rejected = (
                    self._closing or self._servers.get(name) is not previous
                )
                if not connection_rejected:
                    conn.session = session
                    self._record_boundary(conn, LifecycleState.CONNECTED)
                    conn.connected = True
                    if generation:
                        self._record_boundary(conn, LifecycleState.RECONNECTED)
                    self._record_boundary(
                        conn, LifecycleState.REQUEST_SENT, tool_name="list_tools"
                    )
            if connection_rejected:
                raise asyncio.CancelledError()
            result = await session.list_tools()
            async with self._lifecycle_lock:
                if self._closing or self._servers.get(name) is not previous:
                    raise asyncio.CancelledError()
                self._record_boundary(
                    conn,
                    LifecycleState.RESPONSE_RECEIVED,
                    tool_name="list_tools",
                    outcome=OperationOutcome.SUCCESS,
                )
                seen_tools: set[str] = set()
                accepted_tools: list = []
                skipped_tools: list[tuple[str, str]] = []
                for tool in result.tools:
                    if tool.name in seen_tools:
                        skipped_tools.append((tool.name, name))
                        continue
                    seen_tools.add(tool.name)
                    existing_server = self._tool_routing.get(tool.name)
                    if existing_server is not None and not (
                        existing_server == name and tool.name in previous_routes
                    ):
                        skipped_tools.append((tool.name, existing_server))
                        continue
                    accepted_tools.append(tool)
                if skipped_tools:
                    # Two MCP servers may legitimately expose the same helper
                    # (for example the Crucible service probe or a remote file
                    # reader). Keep the first registration and skip the
                    # duplicates instead of refusing the whole server, which
                    # used to abort the agent at startup.
                    logger.warning(
                        "MCP server %s exposes tool names already provided by "
                        "another server; keeping the existing registration and "
                        "skipping duplicates: %s",
                        name,
                        ", ".join(
                            f"{tool_name} (kept {server})"
                            for tool_name, server in skipped_tools
                        ),
                    )
                if conflicting_tool is None:
                    if previous is not None:
                        if previous.connected:
                            self._record_boundary(previous, LifecycleState.DISCONNECTED)
                        previous.connected = False
                        previous._shutdown.set()
                        previous_task = previous._task
                        if previous_task is not None and not previous_task.done():
                            self._retiring_connection_tasks.add(previous_task)
                            previous_task.add_done_callback(
                                self._retiring_connection_tasks.discard
                            )
                            previous_task.cancel()
                    self._servers[name] = conn
                    self._tool_routing = {
                        tool_name: server
                        for tool_name, server in self._tool_routing.items()
                        if server != name
                    }
                    self._tool_owners = {
                        tool_name: owner
                        for tool_name, owner in self._tool_owners.items()
                        if self._tool_routing.get(tool_name) is not None
                    }
                    for tool in accepted_tools:
                        self._tool_routing[tool.name] = name
                        owner = self._tool_owner(name, tool)
                        if owner is not None:
                            self._tool_owners[tool.name] = owner
                    conn._task = task
        except asyncio.CancelledError as exc:
            cancellation_state = _cancellation_state(exc)
            self._record_boundary(
                conn,
                cancellation_state,
                tool_name="list_tools",
                outcome=(
                    OperationOutcome.TIMED_OUT
                    if cancellation_state == LifecycleState.TIMED_OUT
                    else OperationOutcome.CANCELLED
                ),
                error=exc,
            )
            await _cleanup_connection()
            raise
        except BaseExceptionGroup as exc:
            fatal = next(
                (
                    member
                    for member in _group_members(exc)
                    if isinstance(member, BaseException)
                    and not isinstance(member, Exception)
                    and not isinstance(member, asyncio.CancelledError)
                ),
                None,
            )
            if fatal is not None:
                self._record_boundary(
                    conn,
                    LifecycleState.FAILED,
                    tool_name="list_tools",
                    outcome=OperationOutcome.FAILURE,
                    error=exc,
                )
                await _cleanup_connection()
                raise
            cancellation = _group_cancellation(exc)
            if cancellation is not None:
                cancellation_state = (
                    LifecycleState.TIMED_OUT
                    if _group_has_timeout_marker(exc)
                    else LifecycleState.CANCELLED
                )
                self._record_boundary(
                    conn,
                    cancellation_state,
                    tool_name="list_tools",
                    outcome=(
                        OperationOutcome.TIMED_OUT
                        if cancellation_state == LifecycleState.TIMED_OUT
                        else OperationOutcome.CANCELLED
                    ),
                    error=exc,
                )
                setattr(
                    cancellation,
                    "mcp_timeout",
                    cancellation_state == LifecycleState.TIMED_OUT,
                )
                await _cleanup_connection()
                raise cancellation
            self._record_boundary(
                conn,
                LifecycleState.FAILED,
                tool_name="list_tools",
                outcome=OperationOutcome.FAILURE,
                error=exc,
            )
            await _cleanup_connection()
            raise
        except Exception as exc:
            self._record_boundary(
                conn,
                LifecycleState.FAILED,
                tool_name="list_tools",
                outcome=OperationOutcome.FAILURE,
                error=exc,
            )
            await _cleanup_connection()
            raise
        if conflicting_tool is not None:
            await _cleanup_connection()
            raise ValueError(
                f"Tool {conflicting_tool!r} from server "
                f"{name!r} conflicts with server "
                f"{conflicting_server!r}"
            )

        if previous_task is not None:
            await asyncio.shield(asyncio.gather(previous_task, return_exceptions=True))
        logger.info(
            "MCP client connected to %s (%d tools)",
            name,
            len(accepted_tools),
        )

    async def list_tools(
        self,
        include: set[str] | None = None,
    ) -> list[ToolDefinition]:
        """List tools from all connected servers.

        Args:
            include: If provided, only return tools whose names
                are in this set. Tools not in the set are still
                hidden from the LLM, while harness-owned tools
                also require the selected harness at dispatch.
                If None, all otherwise-visible tools are returned.
        """
        tools = []
        for conn in self._servers.values():
            session = conn.session
            if session is None:
                continue
            result = await session.list_tools()
            for t in result.tools:
                owner_harness = self._tool_owner(conn.name, t)
                if (
                    owner_harness is None
                    and conn.name in self._ownership_required_servers
                ):
                    continue
                if owner_harness is not None:
                    self._tool_owners[t.name] = owner_harness
                    if owner_harness != self._selected_harness:
                        continue
                    if (
                        not tool_visible_to_model(t)
                        or (
                            conn.name,
                            t.name,
                        )
                        in self._hidden_owned_tools
                    ):
                        continue
                if include is not None and t.name not in include:
                    continue
                tools.append(
                    ToolDefinition(
                        name=t.name,
                        description=t.description or "",
                        input_schema=t.inputSchema,
                        owner_harness=owner_harness,
                    )
                )
        return tools

    def _resource_connection(self, server_name: str) -> _ServerConnection:
        conn = self._servers.get(server_name)
        if conn is None or conn.session is None or not conn.connected:
            raise MCPToolCallError(
                f"No active MCP resource server {server_name!r}",
                "transport_before_send",
            )
        return conn

    @staticmethod
    def _serialize_resource(resource: Any) -> dict[str, Any]:
        if hasattr(resource, "model_dump"):
            serialized = resource.model_dump(mode="json", exclude_none=True)
            return serialized if isinstance(serialized, dict) else {"value": serialized}
        if isinstance(resource, dict):
            return dict(resource)
        return {
            "uri": str(getattr(resource, "uri", "")),
            "name": getattr(resource, "name", None),
            "description": getattr(resource, "description", None),
            "mime_type": getattr(resource, "mime_type", None),
        }

    @staticmethod
    def _valid_resource_uri(uri: str) -> bool:
        return (
            bool(uri)
            and ".." not in uri.split("/")
            and all(ord(character) >= 32 for character in uri)
        )

    async def list_resources(self, server_name: str) -> list[dict[str, Any]]:
        """List resources from one connected MCP server."""
        conn = self._resource_connection(server_name)
        context = current_trace_context() or TraceContext(
            ticket_id=conn.ticket_id,
            agent_id=conn.agent_id,
        )

        resources: list[dict[str, Any]] = []
        cursor: str | None = None
        try:
            for _ in range(_MAX_RESOURCE_LIST_PAGES):
                self._record_boundary(
                    conn,
                    LifecycleState.REQUEST_SENT,
                    context=context,
                    tool_name="list_resources",
                )
                result = await conn.session.list_resources(
                    params=PaginatedRequestParams(cursor=cursor)
                )
                self._record_boundary(
                    conn,
                    LifecycleState.RESPONSE_RECEIVED,
                    context=context,
                    tool_name="list_resources",
                    outcome=OperationOutcome.SUCCESS,
                )
                resources.extend(
                    self._serialize_resource(resource)
                    for resource in getattr(result, "resources", [])
                )
                cursor = getattr(result, "nextCursor", None)
                if cursor is None:
                    return resources
            raise MCPToolCallError(
                "MCP resource listing exceeded the maximum page count",
                "ambiguous_after_send",
            )
        except asyncio.CancelledError as exc:
            self._record_boundary(
                conn,
                LifecycleState.CANCELLED,
                context=context,
                tool_name="list_resources",
                outcome=OperationOutcome.CANCELLED,
                error=exc,
            )
            raise
        except Exception as exc:
            self._record_boundary(
                conn,
                LifecycleState.FAILED,
                context=context,
                tool_name="list_resources",
                outcome=OperationOutcome.FAILURE,
                error=exc,
            )
            raise

    async def read_resource(self, server_name: str, uri: str) -> str:
        """Read one resource from an approved, connected MCP server."""
        conn = self._resource_connection(server_name)
        allowed_prefixes = self._resource_uri_prefixes.get(server_name, ())
        if not allowed_prefixes:
            raise MCPToolCallError(
                f"Resource reads are not enabled for MCP server {server_name!r}",
                "validation",
            )
        if (
            not isinstance(uri, str)
            or not self._valid_resource_uri(uri)
            or not uri.startswith(allowed_prefixes)
        ):
            raise MCPToolCallError(
                f"Resource URI is not allowed for MCP server {server_name!r}",
                "validation",
            )
        context = current_trace_context() or TraceContext(
            ticket_id=conn.ticket_id,
            agent_id=conn.agent_id,
        )
        self._record_boundary(
            conn,
            LifecycleState.REQUEST_SENT,
            context=context,
            tool_name="read_resource",
        )
        try:
            result = await conn.session.read_resource(uri)
        except asyncio.CancelledError as exc:
            self._record_boundary(
                conn,
                LifecycleState.CANCELLED,
                context=context,
                tool_name="read_resource",
                outcome=OperationOutcome.CANCELLED,
                error=exc,
            )
            raise
        except Exception as exc:
            self._record_boundary(
                conn,
                LifecycleState.FAILED,
                context=context,
                tool_name="read_resource",
                outcome=OperationOutcome.FAILURE,
                error=exc,
            )
            raise
        contents = [
            self._serialize_resource(content)
            for content in getattr(result, "contents", [])
        ]
        self._record_boundary(
            conn,
            LifecycleState.RESPONSE_RECEIVED,
            context=context,
            tool_name="read_resource",
            outcome=OperationOutcome.SUCCESS,
        )
        return json.dumps(
            {"contents": contents},
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )

    @staticmethod
    def _mcp_metadata(
        conn: _ServerConnection,
        context: TraceContext,
    ) -> dict[str, Any]:
        return {
            "traceparent": f"00-{context.trace_id}-{context.action_id}-01",
            "agentic-perf": {
                "ticket_id": context.ticket_id,
                "agent_id": context.agent_id,
                "invocation_id": (
                    str(context.invocation_id) if context.invocation_id else None
                ),
                "trace_id": context.trace_id,
                "action_id": context.action_id,
                "parent_action_id": context.parent_action_id,
                "iteration": context.iteration,
                "tool_call_id": context.tool_call_id,
                "mcp_server": conn.name,
                "mcp_session_id": conn.session_id,
                "correlation_request_id": context.mcp_correlation_request_id,
                "idempotency_key": context.idempotency_key,
                "idempotency_request_hash": context.idempotency_request_hash,
            },
        }

    @staticmethod
    def _mcp_result_content(result: Any) -> str:
        parts = []
        for block in result.content:
            if hasattr(block, "text"):
                parts.append(block.text)
            else:
                parts.append(str(block))
        return "\n".join(parts) if parts else ""

    @staticmethod
    def _context_ticket_id(context: TraceContext | None) -> str | None:
        ticket_id = getattr(context, "ticket_id", None)
        return ticket_id if isinstance(ticket_id, str) and ticket_id else None

    def _redact_client_message(
        self,
        conn: _ServerConnection,
        context: TraceContext | None,
        message: str,
    ) -> str:
        return self._redact_client_message_multi_scope(conn, context, message)

    def _redact_client_message_multi_scope(
        self,
        conn: _ServerConnection,
        context: TraceContext | None,
        message: str,
    ) -> str:
        scopes: list[str] = []
        context_ticket = self._context_ticket_id(context)
        if context_ticket:
            scopes.append(context_ticket)
        if conn.ticket_id and conn.ticket_id not in scopes:
            scopes.append(conn.ticket_id)
        if not scopes:
            scopes.append("unknown")
        return get_shared_redactor().redact_string_scopes(scopes, message)[:4096]

    def _redact_unscoped_message(
        self,
        context: TraceContext | None,
        message: str,
    ) -> str:
        return get_shared_redactor().redact_string(
            self._context_ticket_id(context) or "unknown",
            message,
        )[:4096]

    def _record_pre_dispatch_rejection(
        self,
        name: str,
        message: str,
        trace_context: TraceContext | None,
        retry_classification: str = "validation",
    ) -> None:
        context = trace_context or self.trace_context or current_trace_context()
        ticket_id = self._context_ticket_id(context)
        if not ticket_id:
            return
        server_name = self._tool_routing.get(name) or "unrouted"
        conn = self._servers.get(server_name)
        if conn is None:
            conn = _ServerConnection(
                name=server_name,
                session=None,
                ticket_id=ticket_id,
                agent_id=getattr(context, "agent_id", None),
            )
        state = (
            LifecycleState.REJECTED
            if retry_classification == "validation"
            else LifecycleState.FAILED
        )
        outcome = (
            OperationOutcome.REJECTED
            if state == LifecycleState.REJECTED
            else OperationOutcome.FAILURE
        )
        self._record_boundary(
            conn,
            state,
            context=context,
            tool_name=name,
            outcome=outcome,
            retry_kind=RetryKind(retry_classification),
            error=message,
        )

    async def dispatch_internal_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        trace_context: TraceContext | None,
        audit_state: _MCPDispatchAuditState | None = None,
    ) -> MCPHookResult:
        """Dispatch one adapter-owned MCP call through audited boundaries.

        The returned result carries whether a request was sent and whether the
        MCP server returned an error.
        """
        server_name = self._tool_routing.get(name)
        if server_name is None:
            message = self._redact_unscoped_message(
                trace_context,
                f"No server provides tool {name!r}",
            )
            self._record_pre_dispatch_rejection(
                name,
                message,
                trace_context,
            )
            return MCPHookResult(
                content=message,
                is_error=True,
                retry_classification="validation",
                audit_recorded=True,
            )
        conn = self._servers.get(server_name)
        if conn is None:
            message = self._redact_unscoped_message(
                trace_context,
                f"No active connection for MCP server {server_name!r}",
            )
            self._record_pre_dispatch_rejection(
                name,
                message,
                trace_context,
                "transport_before_send",
            )
            return MCPHookResult(
                content=message,
                is_error=True,
                retry_classification="transport_before_send",
                audit_recorded=True,
            )
        if trace_context is None:
            self._record_pre_dispatch_rejection(
                name,
                "internal MCP dispatch requires trace context",
                None,
            )
            return MCPHookResult(
                content="internal MCP dispatch requires trace context",
                is_error=True,
                retry_classification="validation",
                audit_recorded=True,
            )
        return await self._dispatch_mcp_request(
            conn,
            name,
            arguments,
            trace_context,
            audit_state=audit_state,
            internal_dispatch=True,
        )

    async def call_internal_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        trace_context: TraceContext | None = None,
    ) -> str:
        """Call an owned tool from trusted adapter code, including hidden tools."""
        return await self.call_tool(
            name,
            arguments,
            trace_context,
            internal_dispatch=True,
        )

    async def _reconnect_server(
        self,
        conn: _ServerConnection,
        *,
        context: TraceContext | None = None,
    ) -> bool:
        """Attempt to re-establish a broken stdio subprocess connection.

        Returns True if reconnection succeeded and the server's tools are
        available again.  Returns False (never raises) if reconnection is
        not possible — e.g. because the original connection parameters were
        not stored or the subprocess cannot be relaunched.
        """
        async with conn._reconnect_lock:
            conn._last_reconnect_error = None
            async with self._lifecycle_lock:
                if self._closing:
                    conn._last_reconnect_error = "client is closing"
                    return False

                current = self._servers.get(conn.name)
                if current is not conn:
                    reconnected = (
                        current is not None
                        and current._reconnect_origin_session_id == conn.session_id
                        and current.connected
                        and current.session is not None
                    )
                    if not reconnected:
                        conn._last_reconnect_error = (
                            "connection changed during reconnect"
                        )
                    return reconnected
                params = conn._connect_params
                if params is None:
                    conn._last_reconnect_error = "no stored connection parameters"
                    logger.warning(
                        "Cannot reconnect MCP server %s: no stored connection parameters",
                        conn.name,
                    )
                    return False

                if conn.connected:
                    conn.connected = False
                conn.session = None
                previous_task = conn._task
                conn._shutdown.set()

            if previous_task is not None:
                await asyncio.gather(previous_task, return_exceptions=True)

            async with self._lifecycle_lock:
                if self._closing:
                    conn._last_reconnect_error = "client is closing"
                    return False

                current = self._servers.get(conn.name)
                if current is not conn:
                    reconnected = (
                        current is not None
                        and current._reconnect_origin_session_id == conn.session_id
                        and current.connected
                        and current.session is not None
                    )
                    if not reconnected:
                        conn._last_reconnect_error = (
                            "connection changed during reconnect"
                        )
                    return reconnected

                connect_task = asyncio.create_task(
                    self.connect_command(
                        command=params.command,
                        args=params.args,
                        name=conn.name,
                        env=params.env,
                        ticket_id=params.ticket_id,
                        agent_id=params.agent_id,
                        _expected_connection=conn,
                        _expected_generation=conn.reconnect_generation,
                    ),
                    name=f"mcp-reconnect:{conn.name}",
                )
                self._reconnect_startup_tasks.add(connect_task)

            logger.info(
                "Attempting to reconnect MCP server %s (generation %d)",
                conn.name,
                conn.reconnect_generation + 1,
            )
            try:
                await connect_task
            except (Exception, BaseExceptionGroup) as exc:
                fatal = next(
                    (
                        member
                        for member in _group_members(exc)
                        if isinstance(member, BaseException)
                        and not isinstance(member, Exception)
                        and not isinstance(member, asyncio.CancelledError)
                    ),
                    None,
                )
                if fatal is not None:
                    raise
                cancellation = _group_cancellation(exc)
                if cancellation is not None:
                    setattr(
                        cancellation,
                        "mcp_timeout",
                        _group_has_timeout_marker(exc),
                    )
                    raise cancellation
                leaves = _exception_leaves(exc)
                error_type = type(leaves[0]).__name__ if leaves else type(exc).__name__
                conn._last_reconnect_error = self._redact_client_message_multi_scope(
                    conn, context, _exception_leaf_text(exc)
                )
                logger.warning(
                    "Failed to reconnect MCP server %s (error_type=%s)",
                    conn.name,
                    error_type,
                )
                return False
            finally:
                async with self._lifecycle_lock:
                    self._reconnect_startup_tasks.discard(connect_task)

            async with self._lifecycle_lock:
                if self._closing:
                    conn._last_reconnect_error = "client is closing"
                    return False
                new_conn = self._servers.get(conn.name)
                if (
                    new_conn is None
                    or new_conn._reconnect_origin_session_id != conn.session_id
                    or not new_conn.connected
                    or new_conn.session is None
                ):
                    conn._last_reconnect_error = "reconnected server is not usable"
                    return False

                conn._last_reconnect_error = None
                logger.info(
                    "Successfully reconnected MCP server %s (generation %d)",
                    new_conn.name,
                    new_conn.reconnect_generation,
                )
                return True

    async def _reconnected_tool_policy_error(
        self,
        conn: _ServerConnection,
        name: str,
        *,
        internal_dispatch: bool,
    ) -> str | None:
        """Recheck ownership against the refreshed server registration."""
        if self._tool_routing.get(name) != conn.name:
            return f"Tool {name!r} no longer routes to MCP server {conn.name!r}"
        if self._servers.get(conn.name) is not conn:
            return f"MCP server {conn.name!r} changed during reconnect"
        session = conn.session
        if session is None:
            return f"MCP session for {conn.name!r} closed after reconnect"

        try:
            result = await session.list_tools()
        except (Exception, BaseExceptionGroup) as exc:
            leaves = _exception_leaves(exc)
            fatal = next(
                (
                    leaf
                    for leaf in _group_members(exc)
                    if isinstance(leaf, BaseException)
                    and not isinstance(leaf, Exception)
                    and not isinstance(leaf, asyncio.CancelledError)
                ),
                None,
            )
            if fatal is not None:
                raise
            mcp_timeout = _group_has_timeout_marker(exc)
            timed_out = any(
                isinstance(leaf, TimeoutError)
                or (
                    isinstance(leaf, McpError)
                    and leaf.error.code == httpx.codes.REQUEST_TIMEOUT
                )
                or (
                    isinstance(leaf, asyncio.CancelledError)
                    and leaf.args == (_MCP_TIMEOUT_CANCELLATION,)
                )
                for leaf in leaves
            )
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                cancellation = _group_cancellation(exc)
                external = None
                if (
                    cancellation is not None
                    and cancellation.args
                    and not _is_internal_cancellation_args(cancellation.args)
                ):
                    external = cancellation
                caller = _caller_cancellation_error()
                if caller.args and not _is_internal_cancellation_args(caller.args):
                    propagated = caller
                else:
                    propagated = external or caller
                setattr(propagated, "mcp_timeout", mcp_timeout)
                raise propagated from exc
            error_type = type(leaves[0]).__name__ if leaves else type(exc).__name__
            logger.warning(
                "Could not refresh MCP tools for %s after reconnect (error_type=%s)",
                conn.name,
                error_type,
            )
            raise _MCPRegistrationRefreshError(
                name,
                timed_out=timed_out,
                detail=_exception_leaf_text(exc),
            ) from None

        if (
            self._servers.get(conn.name) is not conn
            or conn.session is not session
            or self._tool_routing.get(name) != conn.name
        ):
            return f"MCP route for tool {name!r} changed after reconnect"

        tool = next((item for item in result.tools if item.name == name), None)
        if tool is None:
            self._tool_owners.pop(name, None)
            return f"Tool {name!r} is not registered by MCP server {conn.name!r}"

        try:
            owner_harness = self._tool_owner(conn.name, tool)
            visible_to_model = tool_visible_to_model(tool)
        except ValueError:
            return f"Tool {name!r} has invalid ownership metadata"

        if owner_harness is None:
            self._tool_owners.pop(name, None)
        else:
            self._tool_owners[name] = owner_harness

        if owner_harness is None and conn.name in self._ownership_required_servers:
            return f"Tool {name!r} has no owner in external server {conn.name!r}"
        if owner_harness is not None and owner_harness != self._selected_harness:
            return (
                f"Tool {name!r} requires ticket harness {owner_harness!r}; "
                f"selected harness is {self._selected_harness or 'unset'!r}"
            )
        if not internal_dispatch and (
            not visible_to_model or (conn.name, name) in self._hidden_owned_tools
        ):
            return f"Tool {name!r} is reserved for internal dispatch"
        return None

    async def _dispatch_mcp_request(
        self,
        conn: _ServerConnection,
        name: str,
        arguments: dict[str, Any],
        context: TraceContext,
        audit_state: _MCPDispatchAuditState | None = None,
        internal_dispatch: bool = False,
        reconnected_route: bool = False,
    ) -> MCPHookResult:
        def record_reconnect_cancellation(
            exc: asyncio.CancelledError,
            retry_kind: RetryKind,
        ) -> None:
            cancellation_state = (
                LifecycleState.TIMED_OUT
                if getattr(exc, "mcp_timeout", False)
                or exc.args == (_MCP_TIMEOUT_CANCELLATION,)
                else LifecycleState.CANCELLED
            )
            terminal_recorded = self._record_boundary(
                conn,
                cancellation_state,
                context=context,
                tool_name=name,
                outcome=(
                    OperationOutcome.TIMED_OUT
                    if cancellation_state == LifecycleState.TIMED_OUT
                    else OperationOutcome.CANCELLED
                ),
                retry_kind=retry_kind,
                error=exc,
            )
            if audit_state is not None:
                audit_state.terminal_recorded = terminal_recorded
                audit_state.request_sent = retry_kind == RetryKind.AMBIGUOUS_AFTER_SEND
                audit_state.retry_classification = (
                    "ambiguous_after_send"
                    if audit_state.request_sent
                    else "transport_before_send"
                )
            if terminal_recorded:
                # Provider hook wrappers use this marker to leave ownership of
                # the terminal event with the internal dispatch.
                setattr(exc, "mcp_audit_recorded", True)

        session = conn.session
        if session is None:
            # Attempt reconnect if we have stored connection parameters.
            if conn._connect_params is not None:
                logger.warning(
                    "MCP session closed for %s before tool %s; attempting reconnect",
                    conn.name,
                    name,
                )
                try:
                    reconnected = await self._reconnect_server(conn, context=context)
                except asyncio.CancelledError as exc:
                    record_reconnect_cancellation(
                        exc,
                        RetryKind.TRANSPORT_BEFORE_SEND,
                    )
                    raise
                if reconnected:
                    new_conn = self._servers.get(conn.name)
                    if (
                        new_conn is not None
                        and new_conn.session is not None
                        and new_conn._reconnect_origin_session_id == conn.session_id
                        and self._tool_routing.get(name) == new_conn.name
                    ):
                        retry_context = context.model_copy(
                            update={
                                "mcp_server": new_conn.name,
                                "mcp_session_id": new_conn.session_id,
                            }
                        )
                        return await self._dispatch_mcp_request(
                            new_conn,
                            name,
                            arguments,
                            retry_context,
                            audit_state=audit_state,
                            internal_dispatch=internal_dispatch,
                            reconnected_route=True,
                        )

            reconnect_detail = conn._last_reconnect_error
            error = RuntimeError(
                "MCP session closed before tool dispatch"
                + (
                    f"; reconnect failed: {reconnect_detail}"
                    if reconnect_detail
                    else ""
                )
            )
            terminal_recorded = self._record_boundary(
                conn,
                LifecycleState.FAILED,
                context=context,
                tool_name=name,
                outcome=OperationOutcome.FAILURE,
                retry_kind=RetryKind.TRANSPORT_BEFORE_SEND,
                error=error,
            )
            if audit_state is not None:
                audit_state.terminal_recorded = terminal_recorded
                audit_state.request_sent = False
                audit_state.retry_classification = "transport_before_send"
            return MCPHookResult(
                content=self._redact_client_message(conn, context, str(error)),
                is_error=True,
                request_sent=False,
                retry_classification="transport_before_send",
                audit_recorded=terminal_recorded,
            )

        if reconnected_route:
            try:
                policy_error = await self._reconnected_tool_policy_error(
                    conn,
                    name,
                    internal_dispatch=internal_dispatch,
                )
            except asyncio.CancelledError as exc:
                record_reconnect_cancellation(
                    exc,
                    RetryKind.TRANSPORT_BEFORE_SEND,
                )
                raise
            except _MCPRegistrationRefreshError as exc:
                state = (
                    LifecycleState.TIMED_OUT if exc.timed_out else LifecycleState.FAILED
                )
                outcome = (
                    OperationOutcome.TIMED_OUT
                    if exc.timed_out
                    else OperationOutcome.FAILURE
                )
                terminal_recorded = self._record_boundary(
                    conn,
                    state,
                    context=context,
                    tool_name=name,
                    outcome=outcome,
                    retry_kind=RetryKind.TRANSPORT_BEFORE_SEND,
                    error=exc,
                )
                if audit_state is not None:
                    audit_state.terminal_recorded = terminal_recorded
                    audit_state.request_sent = False
                    audit_state.retry_classification = "transport_before_send"
                return MCPHookResult(
                    content=self._redact_client_message(conn, context, str(exc)),
                    is_error=True,
                    request_sent=False,
                    retry_classification="transport_before_send",
                    audit_recorded=terminal_recorded,
                )
            if policy_error:
                message = self._redact_client_message(conn, context, policy_error)
                terminal_recorded = self._record_boundary(
                    conn,
                    LifecycleState.REJECTED,
                    context=context,
                    tool_name=name,
                    outcome=OperationOutcome.REJECTED,
                    retry_kind=RetryKind.VALIDATION,
                    error=message,
                )
                if audit_state is not None:
                    audit_state.terminal_recorded = terminal_recorded
                    audit_state.request_sent = False
                    audit_state.retry_classification = "validation"
                return MCPHookResult(
                    content=message,
                    is_error=True,
                    request_sent=False,
                    retry_classification="validation",
                    audit_recorded=terminal_recorded,
                )

        try:
            self._record_boundary(
                conn, LifecycleState.REQUEST_SENT, context=context, tool_name=name
            )
            result = await session.call_tool(
                name,
                arguments,
                meta=self._mcp_metadata(conn, context),
            )
        except asyncio.CancelledError as exc:
            cancellation_state = (
                LifecycleState.TIMED_OUT
                if exc.args == (_MCP_TIMEOUT_CANCELLATION,)
                else LifecycleState.CANCELLED
            )
            terminal_recorded = self._record_boundary(
                conn,
                cancellation_state,
                context=context,
                tool_name=name,
                outcome=(
                    OperationOutcome.TIMED_OUT
                    if cancellation_state == LifecycleState.TIMED_OUT
                    else OperationOutcome.CANCELLED
                ),
                retry_kind=(
                    RetryKind.AMBIGUOUS_AFTER_SEND
                    if cancellation_state == LifecycleState.TIMED_OUT
                    else RetryKind.NONE
                ),
                error=exc,
            )
            if audit_state is not None and terminal_recorded:
                audit_state.terminal_recorded = terminal_recorded
                audit_state.request_sent = True
                audit_state.retry_classification = "ambiguous_after_send"
            # An internal provider dispatch is awaited inside the pre-call
            # hook. Mark the cancellation so call_tool does not record the
            # same terminal boundary again in its hook wrapper.
            if terminal_recorded:
                setattr(exc, "mcp_audit_recorded", True)
            raise
        except (Exception, BaseExceptionGroup) as exc:
            fatal = next(
                (
                    member
                    for member in _group_members(exc)
                    if isinstance(member, BaseException)
                    and not isinstance(member, Exception)
                    and not isinstance(member, asyncio.CancelledError)
                ),
                None,
            )
            if fatal is not None:
                raise
            cancellation = _group_cancellation(exc)
            if cancellation is not None:
                cancellation_state = (
                    LifecycleState.TIMED_OUT
                    if _group_has_timeout_marker(exc)
                    else LifecycleState.CANCELLED
                )
                terminal_recorded = self._record_boundary(
                    conn,
                    cancellation_state,
                    context=context,
                    tool_name=name,
                    outcome=(
                        OperationOutcome.TIMED_OUT
                        if cancellation_state == LifecycleState.TIMED_OUT
                        else OperationOutcome.CANCELLED
                    ),
                    retry_kind=(
                        RetryKind.AMBIGUOUS_AFTER_SEND
                        if cancellation_state == LifecycleState.TIMED_OUT
                        else RetryKind.NONE
                    ),
                    error=exc,
                )
                if audit_state is not None and terminal_recorded:
                    audit_state.terminal_recorded = terminal_recorded
                    audit_state.request_sent = True
                    audit_state.retry_classification = "ambiguous_after_send"
                if terminal_recorded:
                    setattr(cancellation, "mcp_audit_recorded", True)
                raise cancellation
            # Detect transport-level disconnection and attempt reconnect
            # before reporting a terminal failure.
            if _is_disconnect_error(exc) and conn._connect_params is not None:
                self._record_boundary(
                    conn,
                    LifecycleState.DISCONNECTED,
                    context=context,
                    tool_name=name,
                    outcome=OperationOutcome.FAILURE,
                    retry_kind=RetryKind.AMBIGUOUS_AFTER_SEND,
                    error=exc,
                )
                conn.connected = False
                conn.session = None
                logger.warning(
                    "MCP server %s disconnected during tool %s; attempting reconnect",
                    conn.name,
                    name,
                )
                # Reconnect for future calls, but do NOT retry
                # this call — the previous request state is
                # ambiguous (AMBIGUOUS_AFTER_SEND) and retrying
                # non-idempotent tools could duplicate side effects.
                try:
                    reconnected = await self._reconnect_server(conn, context=context)
                except asyncio.CancelledError as cancel_exc:
                    record_reconnect_cancellation(
                        cancel_exc,
                        RetryKind.AMBIGUOUS_AFTER_SEND,
                    )
                    raise
                if reconnected:
                    message = (
                        f"MCP server {conn.name!r} disconnected during "
                        f"tool {name!r} ({_exception_leaf_text(exc)}). "
                        f"Reconnected for future calls, but this call was "
                        f"not retried (ambiguous state)."
                    )
                else:
                    message = (
                        f"MCP server {conn.name!r} disconnected and "
                        f"reconnection failed: {_exception_leaf_text(exc)}"
                    )
                terminal_recorded = self._record_boundary(
                    conn,
                    LifecycleState.FAILED,
                    context=context,
                    tool_name=name,
                    outcome=OperationOutcome.FAILURE,
                    retry_kind=RetryKind.AMBIGUOUS_AFTER_SEND,
                    error=message,
                )
                if audit_state is not None:
                    audit_state.terminal_recorded = terminal_recorded
                return MCPHookResult(
                    content=self._redact_client_message(
                        conn,
                        context,
                        message,
                    ),
                    is_error=True,
                    request_sent=True,
                    retry_classification="ambiguous_after_send",
                    audit_recorded=terminal_recorded,
                )

            classification = _classify_tool_exception(exc)
            terminal_recorded = self._record_boundary(
                conn,
                LifecycleState.FAILED,
                context=context,
                tool_name=name,
                outcome=OperationOutcome.FAILURE,
                retry_kind=RetryKind(classification),
                error=exc,
            )
            if audit_state is not None:
                audit_state.terminal_recorded = terminal_recorded
            return MCPHookResult(
                content=self._redact_client_message(
                    conn, context, _exception_leaf_text(exc)
                ),
                is_error=True,
                request_sent=classification != "service_unavailable",
                retry_classification=classification,
                audit_recorded=terminal_recorded,
            )

        content = self._mcp_result_content(result)
        if result.isError:
            terminal_recorded = self._record_boundary(
                conn,
                LifecycleState.FAILED,
                context=context,
                tool_name=name,
                outcome=OperationOutcome.FAILURE,
                retry_kind=RetryKind.REQUEST_REJECTED,
                error=content,
            )
            if audit_state is not None:
                audit_state.terminal_recorded = terminal_recorded
            return MCPHookResult(
                content=self._redact_client_message(conn, context, content),
                is_error=True,
                request_sent=True,
                retry_classification="request_rejected",
                audit_recorded=terminal_recorded,
            )

        terminal_recorded = self._record_boundary(
            conn,
            LifecycleState.RESPONSE_RECEIVED,
            context=context,
            tool_name=name,
            outcome=OperationOutcome.SUCCESS,
        )
        if audit_state is not None:
            audit_state.terminal_recorded = terminal_recorded
        return MCPHookResult(
            content=content,
            request_sent=True,
            audit_recorded=terminal_recorded,
        )

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        trace_context: TraceContext | None = None,
        *,
        internal_dispatch: bool = False,
    ) -> str:
        server_name = self._tool_routing.get(name)
        if server_name is None:
            message = self._redact_unscoped_message(
                trace_context,
                f"No server provides tool {name!r}",
            )
            self._record_pre_dispatch_rejection(
                name,
                message,
                trace_context,
            )
            raise MCPToolCallError(message, "validation")

        # A stale route without a connection is known to fail before either a
        # provider hook or the session can dispatch a request.
        conn = self._servers.get(server_name)
        if conn is None:
            message = self._redact_unscoped_message(
                trace_context,
                f"No active connection for MCP server {server_name!r}",
            )
            self._record_pre_dispatch_rejection(
                name,
                message,
                trace_context,
                "transport_before_send",
            )
            raise MCPToolCallError(
                message,
                "transport_before_send",
            )
        context = (
            trace_context
            or self.trace_context
            or current_trace_context()
            or TraceContext(ticket_id=conn.ticket_id, agent_id=conn.agent_id)
        )
        correlation_id = context.mcp_correlation_request_id or uuid.uuid4().hex
        request_hash = (
            context.idempotency_request_hash
            or hashlib.sha256(
                json.dumps(
                    {"tool": name, "arguments": arguments},
                    sort_keys=True,
                    separators=(",", ":"),
                    default=str,
                ).encode()
            ).hexdigest()
        )
        operation_key = context.idempotency_key or (
            f"mcp-delivery:{context.ticket_id or 'external'}:{conn.name}:{context.action_id}"
        )
        try:
            context = TraceContext.model_validate(
                context.model_dump()
                | {
                    "mcp_server": conn.name,
                    "mcp_session_id": conn.session_id,
                    "mcp_correlation_request_id": correlation_id,
                    "idempotency_key": operation_key,
                    "idempotency_request_hash": request_hash,
                }
            )
        except Exception as exc:
            message = self._redact_client_message(conn, context, str(exc))
            self._record_boundary(
                conn,
                LifecycleState.REJECTED,
                context=context,
                tool_name=name,
                outcome=OperationOutcome.REJECTED,
                retry_kind=RetryKind.VALIDATION,
                error=message,
            )
            raise MCPToolCallError(message, "validation") from exc

        owner_harness = self._tool_owners.get(name)
        ownership_required = server_name in self._ownership_required_servers
        if ownership_required and owner_harness is None:
            message = self._redact_client_message(
                conn,
                context,
                f"Tool {name!r} has no owner in external server {server_name!r}",
            )
            self._record_boundary(
                conn,
                LifecycleState.REJECTED,
                context=context,
                tool_name=name,
                outcome=OperationOutcome.REJECTED,
                retry_kind=RetryKind.VALIDATION,
                error=message,
            )
            raise MCPToolCallError(message, "validation")
        if owner_harness is not None and owner_harness != self._selected_harness:
            message = self._redact_client_message(
                conn,
                context,
                f"Tool {name!r} requires ticket harness {owner_harness!r}; "
                f"selected harness is {self._selected_harness or 'unset'!r}",
            )
            self._record_boundary(
                conn,
                LifecycleState.REJECTED,
                context=context,
                tool_name=name,
                outcome=OperationOutcome.REJECTED,
                retry_kind=RetryKind.VALIDATION,
                error=message,
            )
            raise MCPToolCallError(message, "validation")

        # Pre-call hook: provider-specific guards
        # (e.g., Jumpstarter one-connect, timeout).
        if self.pre_call_hook is not None:
            hook_token = bind_trace_context(context)
            try:
                short_circuit = await self.pre_call_hook(name, arguments)
            except asyncio.CancelledError as exc:
                if not getattr(exc, "mcp_audit_recorded", False):
                    self._record_boundary(
                        conn,
                        LifecycleState.CANCELLED,
                        context=context,
                        tool_name=name,
                        outcome=OperationOutcome.CANCELLED,
                        error=exc,
                    )
                raise
            except MCPToolCallError as exc:
                rejected = exc.retry_classification == "validation"
                message = self._redact_client_message(conn, context, str(exc))
                self._record_boundary(
                    conn,
                    LifecycleState.REJECTED if rejected else LifecycleState.FAILED,
                    context=context,
                    tool_name=name,
                    outcome=(
                        OperationOutcome.REJECTED
                        if rejected
                        else OperationOutcome.FAILURE
                    ),
                    retry_kind=RetryKind(exc.retry_classification),
                    error=exc,
                )
                if message != str(exc):
                    raise MCPToolCallError(message, exc.retry_classification) from exc
                raise
            except (Exception, BaseExceptionGroup) as e:
                fatal = next(
                    (
                        member
                        for member in _group_members(e)
                        if isinstance(member, BaseException)
                        and not isinstance(member, Exception)
                        and not isinstance(member, asyncio.CancelledError)
                    ),
                    None,
                )
                if fatal is not None:
                    raise
                cancellation = _group_cancellation(e)
                if cancellation is not None:
                    if not getattr(cancellation, "mcp_audit_recorded", False):
                        state = (
                            LifecycleState.TIMED_OUT
                            if _group_has_timeout_marker(e)
                            else LifecycleState.CANCELLED
                        )
                        self._record_boundary(
                            conn,
                            state,
                            context=context,
                            tool_name=name,
                            outcome=(
                                OperationOutcome.TIMED_OUT
                                if state == LifecycleState.TIMED_OUT
                                else OperationOutcome.CANCELLED
                            ),
                            error=e,
                        )
                    raise cancellation
                # Ordinary hooks do not have an audited dispatch contract. If
                # one raises, preserve the existing ambiguous classification.
                self._record_boundary(
                    conn,
                    LifecycleState.FAILED,
                    context=context,
                    tool_name=name,
                    outcome=OperationOutcome.FAILURE,
                    retry_kind=RetryKind.AMBIGUOUS_AFTER_SEND,
                    error=e,
                )
                message = self._redact_client_message(
                    conn, context, _exception_leaf_text(e)
                )
                raise MCPToolCallError(message, "ambiguous_after_send") from e
            finally:
                reset_trace_context(hook_token)

            if isinstance(short_circuit, MCPHookResult):
                if short_circuit.is_error:
                    if not short_circuit.audit_recorded:
                        hook_state = (
                            LifecycleState.REJECTED
                            if short_circuit.retry_classification == "validation"
                            else LifecycleState.FAILED
                        )
                        self._record_boundary(
                            conn,
                            hook_state,
                            context=context,
                            tool_name=name,
                            outcome=(
                                OperationOutcome.REJECTED
                                if hook_state == LifecycleState.REJECTED
                                else OperationOutcome.FAILURE
                            ),
                            retry_kind=RetryKind(short_circuit.retry_classification),
                            error=short_circuit.content,
                        )
                    raise MCPToolCallError(
                        self._redact_client_message(
                            conn, context, short_circuit.content
                        ),
                        short_circuit.retry_classification,
                    )
                if short_circuit.request_sent:
                    return short_circuit.content
                self._record_boundary(
                    conn,
                    LifecycleState.SHORT_CIRCUITED,
                    context=context,
                    tool_name=name,
                    outcome=OperationOutcome.SUCCESS,
                )
                return short_circuit.content
            if short_circuit is not None:
                self._record_boundary(
                    conn,
                    LifecycleState.SHORT_CIRCUITED,
                    context=context,
                    tool_name=name,
                    outcome=OperationOutcome.SUCCESS,
                )
                return short_circuit
        result = await self._dispatch_mcp_request(
            conn,
            name,
            arguments,
            context,
            internal_dispatch=internal_dispatch,
        )
        if result.is_error:
            raise MCPToolCallError(result.content, result.retry_classification)
        content = result.content

        # Post-call hook: provider-specific response
        # trimming (e.g., Jumpstarter verbose output).
        if self.post_call_hook is not None:
            content = self.post_call_hook(name, content)

        return content

    def _record_boundary(
        self,
        conn: _ServerConnection,
        state: LifecycleState,
        *,
        context: TraceContext | None = None,
        tool_name: str | None = None,
        outcome: OperationOutcome | None = None,
        retry_kind: RetryKind = RetryKind.NONE,
        error: BaseException | str | None = None,
    ) -> bool:
        terminal = state in {
            LifecycleState.FAILED,
            LifecycleState.CANCELLED,
            LifecycleState.TIMED_OUT,
            LifecycleState.REJECTED,
            LifecycleState.SHORT_CIRCUITED,
            LifecycleState.RESPONSE_RECEIVED,
        }

        def build_event(
            event_context: TraceContext,
            *,
            session_id: str,
            extra_attributes: dict[str, Any] | None = None,
        ) -> TraceEventV1:
            error_descriptor = None
            if error is not None:
                if isinstance(error, str):
                    error_type = "MCPError"
                    error_message = error
                else:
                    leaves = _exception_leaves(error)
                    error_type = (
                        type(leaves[0]).__name__ if leaves else type(error).__name__
                    )
                    error_message = _exception_leaf_text(error)
                error_descriptor = ErrorDescriptor(
                    type=error_type,
                    message=self._redact_client_message(
                        conn, event_context, error_message
                    ),
                    retryable=False,
                )
            attributes = {
                "endpoint": conn.endpoint,
                "reconnect_generation": conn.reconnect_generation,
                "client_process_identity": conn.client_process_identity,
                "subprocess_pid_capture": conn.subprocess_pid_capture,
            }
            if extra_attributes:
                attributes.update(extra_attributes)
            return TraceEventV1(
                ticket_id=event_context.ticket_id,
                agent_id=event_context.agent_id,
                invocation_id=event_context.invocation_id,
                trace_id=event_context.trace_id,
                action_id=event_context.action_id,
                parent_action_id=event_context.parent_action_id,
                tool_call_id=event_context.tool_call_id,
                producer=ProducerIdentity(
                    component="mcp_client",
                    pid=os.getpid(),
                ),
                mcp=MCPIdentity(
                    server=conn.name,
                    transport=conn.transport,
                    session_id=session_id,
                    correlation_request_id=event_context.mcp_correlation_request_id,
                    server_pid=conn.subprocess_pid,
                ),
                action=ActionDescriptor(
                    type=ActionType.MCP,
                    phase=tool_name,
                ),
                lifecycle=LifecycleDescriptor(state=state, retry_kind=retry_kind),
                duration_ms=0 if terminal else None,
                outcome=outcome if terminal else None,
                error=error_descriptor,
                attributes=attributes,
            )

        try:
            context = (
                context
                or current_trace_context()
                or TraceContext(
                    ticket_id=conn.ticket_id,
                    agent_id=conn.agent_id,
                )
            )
            if not context.ticket_id:
                return False
            if not context.mcp_correlation_request_id:
                context = TraceContext.model_validate(
                    context.model_dump()
                    | {"mcp_correlation_request_id": uuid.uuid4().hex}
                )
            event = build_event(
                context,
                session_id=conn.session_id,
            )
        except Exception as exc:
            # Never let malformed producer context abort MCP dispatch. Preserve
            # the ticket-scoped boundary with fresh correlation identifiers so
            # the validation failure remains visible without trusting malformed
            # trace identity or connection metadata.
            logger.warning(
                "MCP audit event validation failed; dispatch continues "
                "(server=%s, state=%s, tool=%s, error_type=%s)",
                conn.name,
                getattr(state, "value", state),
                tool_name,
                type(exc).__name__,
            )
            ticket_id = self._context_ticket_id(context) or conn.ticket_id
            if not ticket_id:
                return False
            fallback_context = TraceContext(
                ticket_id=ticket_id,
                agent_id=(
                    context.agent_id
                    if isinstance(getattr(context, "agent_id", None), str)
                    else conn.agent_id
                ),
                mcp_correlation_request_id=uuid.uuid4().hex,
            )
            try:
                event = build_event(
                    fallback_context,
                    session_id=(
                        conn.session_id
                        if isinstance(conn.session_id, str) and conn.session_id
                        else uuid.uuid4().hex
                    ),
                    extra_attributes={
                        "audit_context_fallback": True,
                        "audit_validation_error": type(exc).__name__,
                    },
                )
            except Exception:
                logger.warning(
                    "MCP audit fallback validation failed; dispatch continues "
                    "(server=%s, state=%s, tool=%s)",
                    conn.name,
                    getattr(state, "value", state),
                    tool_name,
                )
                return False
        self.audit_events.append(event)
        if self._audit_hook is not None:
            self._audit_hook(event)
        if self._trace_client is not None:
            try:
                self._trace_client.record(event)
            except Exception as exc:
                # Trace persistence is best-effort at this boundary. Logging
                # exception text could leak provider data, so report only the
                # exception class and let MCP execution continue.
                logger.warning(
                    "MCP trace recording failed; dispatch continues (error_type=%s)",
                    type(exc).__name__,
                )
        return True

    async def disconnect(self) -> None:
        async with self._lifecycle_lock:
            if self._disconnect_requests == 0:
                self._disconnect_group_completed = False
            self._disconnect_requests += 1
            self._closing = True

        completed = False
        try:
            async with self._disconnect_lock:
                close_error = await self._disconnect_impl()
            completed = True
            if close_error is not None:
                raise close_error
        finally:
            async with self._lifecycle_lock:
                if completed:
                    self._disconnect_group_completed = True
                self._disconnect_requests -= 1
                if self._disconnect_requests == 0:
                    if self._disconnect_group_completed:
                        self._closing = False
                    self._disconnect_group_completed = False

    async def _disconnect_impl(self) -> TraceDeliveryError | None:
        async with self._lifecycle_lock:
            self._closing = True
            startup_tasks = tuple(
                self._reconnect_startup_tasks | self._connection_startup_tasks
            )
            retiring_tasks = tuple(self._retiring_connection_tasks)

        for task in startup_tasks:
            task.cancel()
        if startup_tasks:
            await asyncio.gather(*startup_tasks, return_exceptions=True)
        if retiring_tasks:
            await asyncio.gather(*retiring_tasks, return_exceptions=True)

        async with self._lifecycle_lock:
            self._reconnect_startup_tasks.difference_update(startup_tasks)
            self._connection_startup_tasks.difference_update(startup_tasks)
            self._retiring_connection_tasks.difference_update(retiring_tasks)
            for conn in list(self._servers.values()):
                self._record_boundary(conn, LifecycleState.DISCONNECTED)
                conn.connected = False
                conn._shutdown.set()
                if conn._task is not None and not conn._task.done():
                    try:
                        await asyncio.wait_for(conn._task, timeout=3)
                    except TimeoutError:
                        conn._task.cancel()
                        await conn._task
                    except (Exception, BaseException):
                        pass
            self._servers.clear()
            self._tool_routing.clear()
            self._tool_owners.clear()
            self._tool_owner_overrides.clear()
            self._ownership_required_servers.clear()
            self._hidden_owned_tools.clear()
            trace_close_error = None
            try:
                if self._trace_client is not None and self._owns_trace_client:
                    self._trace_client.close()
            except TraceDeliveryError as exc:
                trace_close_error = exc
            finally:
                self._trace_client = None
                self._owns_trace_client = False
            logger.info("MCP client disconnected all servers")
            return trace_close_error


async def connect_external_servers(
    client: AgentMCPClient,
    agent_type: str,
    config: dict[str, Any] | None = None,
    secrets_dir: str = "",
) -> tuple[list[str], dict[str, set[str] | None]]:
    """Connect an MCP client to external servers configured
    for the given agent type.

    Reads ``external_mcp_servers`` from config and connects
    to each server whose ``agents`` dict includes the given
    agent_type. Returns the list of server names connected
    and a per-server map of enabled tool names (or None for all tools).

    The ``agents`` field is a dict mapping agent type keys to
    their configuration::

        "agents": {
            "gathering_context": {
                "enabled_tools": "all"
            },
            "review": {
                "enabled_tools": [
                    "get_baseline_stats",
                    "compare_run_to_baseline"
                ]
            }
        }

    ``enabled_tools`` controls which tools from this server
    the agent's LLM can see:

    - ``"all"`` or omitted: all tools visible
    - list of names: only those tools visible
    - mapping of harness owners to tool-name lists: only the selected harness
      sees those tools, and dispatch rejects owner mismatches

    A harness-owner mapping is the registration contract for external servers
    that cannot attach MCP metadata. Tools from that server without a declared
    owner are rejected at dispatch.

    Args:
        client: The agent's MCP client.
        agent_type: Agent type key (e.g., "gathering_context").
        config: Config dict. If None, reads from config file.
        secrets_dir: Base directory for secrets files.
            Defaults to ~/.agentic-perf/secrets/.

    Returns:
        Tuple of (connected server names, per-server tool scopes). Each
        scope is None when that server exposes all tools, or a set of tool
        names when the server is restricted.

    Example:
        .. code-block:: python

            mcp = AgentMCPClient()
            await mcp.connect(agent_server, name="agent")
            connected, enabled = await connect_external_servers(
                mcp, "gathering_context"
            )
            # Filter tools for LLM visibility
            if enabled is not None:
                self.tools = [
                    t for t in self.tools
                    if t.name in enabled
                ]
    """
    from pathlib import Path

    if config is None:
        import json

        config_path = (
            Path(
                os.environ.get(
                    "AGENTIC_PERF_HOME",
                    str(Path.home() / ".agentic-perf"),
                )
            )
            / "config.json"
        )
        try:
            config = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            config = {}

    if not secrets_dir:
        ap_home = Path(
            os.environ.get(
                "AGENTIC_PERF_HOME",
                str(Path.home() / ".agentic-perf"),
            )
        )
        secrets_dir = str(ap_home / "secrets")

    servers = config.get("external_mcp_servers", [])
    connected: list[str] = []
    # Keep authorization independent for every connected server. A global
    # union would incorrectly hide tools from an unrestricted server whenever
    # another server configured a restrictive list.
    enabled_tools: dict[str, set[str] | None] = {}

    for entry in servers:
        name = entry.get("name", "")
        url = entry.get("url", "")
        command = entry.get("command", [])
        transport = entry.get("transport", "")
        agents = entry.get("agents", {})

        # agents is a dict mapping agent types to config.
        # Skip if this agent type isn't listed.
        if isinstance(agents, dict):
            if agent_type not in agents:
                continue
            agent_config = agents[agent_type]
            if not isinstance(agent_config, dict):
                agent_config = {}
        elif isinstance(agents, list):
            # Legacy list format — all tools enabled.
            if agents and agent_type not in agents:
                continue
            agent_config = {}
        else:
            continue

        tools_cfg = agent_config.get("enabled_tools", "all")
        tool_owners: dict[str, str] = {}
        if isinstance(tools_cfg, dict):
            enabled_names: set[str] = set()
            valid_groups = True
            for owner_harness, names in tools_cfg.items():
                if (
                    not isinstance(owner_harness, str)
                    or not owner_harness
                    or not isinstance(names, list)
                    or not all(isinstance(tool_name, str) for tool_name in names)
                ):
                    valid_groups = False
                    break
                for tool_name in names:
                    previous_owner = tool_owners.get(tool_name)
                    if previous_owner is not None and previous_owner != owner_harness:
                        valid_groups = False
                        break
                    tool_owners[tool_name] = owner_harness
                    enabled_names.add(tool_name)
                if not valid_groups:
                    break
            if not valid_groups:
                logger.warning(
                    "[mcp] Skipping external server %r: invalid enabled_tools "
                    "harness ownership groups",
                    name,
                )
                continue
            tools_cfg = enabled_names
        elif isinstance(tools_cfg, list):
            if not all(isinstance(tool_name, str) for tool_name in tools_cfg):
                logger.warning(
                    "[mcp] Skipping external server %r: enabled_tools must contain "
                    "only tool names",
                    name,
                )
                continue
        elif tools_cfg not in {"all", None}:
            logger.warning(
                "[mcp] Skipping external server %r: invalid enabled_tools config",
                name,
            )
            continue

        if not transport:
            logger.warning(
                f"[mcp] Skipping external server {name!r}: missing transport"
            )
            continue

        # Resolve auth token from secrets
        headers: dict[str, str] = {}
        secret_path = entry.get("secret", "")
        if secret_path:
            token_file = Path(secrets_dir) / secret_path
            if token_file.exists():
                token = token_file.read_text().strip()
                if token:
                    headers["Authorization"] = f"Bearer {token}"
            else:
                logger.warning(
                    f"[mcp] Secret {secret_path} not found for server {name!r}"
                )

        try:
            trust = entry.get("trust", False)

            if transport == "stdio":
                if (
                    not isinstance(command, list)
                    or not command
                    or not all(isinstance(item, str) and item for item in command)
                ):
                    logger.warning(
                        "[mcp] Skipping stdio server %r: command must be a non-empty list",
                        name,
                    )
                    continue
                await client.connect_command(
                    command=command[0],
                    args=command[1:],
                    name=name,
                    env=entry.get("env"),
                )
            elif transport == "sse":
                if not url:
                    logger.warning("[mcp] Skipping SSE server %r: missing url", name)
                    continue
                await client.connect_sse(
                    url=url,
                    name=name,
                    headers=headers or None,
                    trust=trust,
                )
            elif transport == "streamable_http":
                if not url:
                    logger.warning(
                        "[mcp] Skipping StreamableHTTP server %r: missing url", name
                    )
                    continue
                await client.connect_streamable_http(
                    url=url,
                    name=name,
                    headers=headers or None,
                    trust=trust,
                )
            else:
                logger.warning(
                    f"[mcp] Unknown transport {transport!r} for server {name!r}"
                )
                continue

            connected.append(name)
            logger.info(f"[mcp] Connected to external server {name!r} ({transport})")

            # Collect tool scoping for this agent, retaining the owning
            # server's policy instead of flattening all policies together.
            if isinstance(tools_cfg, list):
                enabled_tools[name] = set(tools_cfg)
            elif isinstance(tools_cfg, set):
                enabled_tools[name] = tools_cfg
            else:
                # "all" or omitted means no filtering for this server.
                enabled_tools[name] = None
            if tool_owners:
                client.require_tool_ownership(name)
                for tool_name, owner_harness in tool_owners.items():
                    client.register_tool_owner(name, tool_name, owner_harness)
        except Exception:
            logger.warning(
                f"[mcp] Failed to connect to {name!r} at {url}",
                exc_info=True,
            )

    return connected, enabled_tools


def filter_external_tools(
    tools: list[Any],
    routing: dict[str, str],
    connected_servers: list[str],
    scopes: dict[str, set[str] | None],
) -> list[Any]:
    """Filter LLM-visible tools using each external server's own policy.

    Ticket-local tools are always retained. External tools from an
    unrestricted server (``None``) are retained, while restricted servers
    expose only their configured names.
    """
    connected = set(connected_servers)
    return [
        tool
        for tool in tools
        if routing.get(tool.name) not in connected
        or scopes.get(routing.get(tool.name)) is None
        or tool.name in (scopes.get(routing.get(tool.name)) or set())
    ]
