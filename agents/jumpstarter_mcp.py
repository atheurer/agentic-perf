"""Jumpstarter MCP attachment for agents.

Conditionally connects the Jumpstarter MCP server to an agent's
MCP client when the ticket uses Jumpstarter-provisioned hardware.
Tool filtering ensures agents only see relevant device tools.

Usage in an agent's run() method:
    from agents.jumpstarter_mcp import attach_jumpstarter_mcp

    mcp = AgentMCPClient()
    await mcp.connect(...)  # agent's own servers
    await attach_jumpstarter_mcp(mcp, ticket_id, store_url)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any

import httpx  # noqa: F401 - retained as a stable test patch seam

from agents.mcp_client import (
    _MCP_PROVIDER_CANCELLATION,
    _MCP_TIMEOUT_CANCELLATION,
    AgentMCPClient,
    MCPHookResult,
    _caller_cancellation_error,
    _group_cancellation,
    _group_members,
    _MCPDispatchAuditState,
)
from providers.tracing import current_trace_context

logger = logging.getLogger(__name__)


async def _await_cancelled_task(task: asyncio.Task[Any]) -> None:
    """Drain a cancelled task, tolerating cancellation-bearing groups."""
    try:
        await task
    except asyncio.CancelledError as exc:
        current = asyncio.current_task()
        if current is not None and current.cancelling():
            caller = _caller_cancellation_error()
            if caller.args:
                raise caller
            fallback = _caller_cancellation_error(fallback_task=task)
            if fallback.args:
                raise fallback
            internal_markers = {
                _MCP_TIMEOUT_CANCELLATION,
                _MCP_PROVIDER_CANCELLATION,
            }
            if exc.args and not (
                len(exc.args) == 1 and exc.args[0] in internal_markers
            ):
                raise
            raise asyncio.CancelledError() from None
        if not task.cancelled():
            raise
        return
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
            raise
        current = asyncio.current_task()
        if current is not None and current.cancelling():
            caller = _caller_cancellation_error()
            if caller.args:
                raise caller
            fallback = _caller_cancellation_error(fallback_task=task)
            if fallback.args:
                raise fallback
            cancellation = _group_cancellation(exc)
            internal_markers = {
                _MCP_TIMEOUT_CANCELLATION,
                _MCP_PROVIDER_CANCELLATION,
            }
            if (
                cancellation is not None
                and cancellation.args
                and not (
                    len(cancellation.args) == 1
                    and cancellation.args[0] in internal_markers
                )
            ):
                raise cancellation
            raise asyncio.CancelledError() from exc
        if _group_cancellation(exc) is None:
            raise


# Tools that agents should see for device interaction.
# Lease management tools are excluded — the resource
# provider handles that, not agents.
# jmp_disconnect is intentionally excluded — the MCP
# connection must stay alive through provisioning
# AND benchmarking. Disconnecting kills the socket
# that boot-timings-test.sh needs for serial capture.
AGENT_DEVICE_TOOLS = frozenset(
    {
        "jmp_run",
        "jmp_explore",
        "jmp_connect",
        "jmp_drivers",
        "jmp_driver_methods",
        "jmp_get_env",
        "jmp_list_connections",
    }
)

# Tools excluded from agents — resource provider's job
_PROVIDER_ONLY_TOOLS = frozenset(
    {
        "jmp_create_lease",
        "jmp_delete_lease",
        "jmp_list_leases",
        "jmp_list_exporters",
    }
)


_JMP_CONNECT_TIMEOUT = 180  # 3 minutes


# Fatal error patterns in jmp_run results. When detected,
# the post-call hook returns a structured FATAL message
# so the LLM does not waste iterations retrying.
_FATAL_PATTERNS: list[tuple[str, str]] = [
    (
        "doesn't match any of the allowed patterns",
        "Jumpstarter driver import blocked by allowlist. "
        "Set JMP_DRIVERS_UNSAFE=true or add the driver "
        "to drivers.allow in the client config.",
    ),
    (
        "No module named",
        "Required Jumpstarter driver package is not "
        "installed. Run setup-jumpstarter.sh to install "
        "all drivers.",
    ),
    (
        "ExporterUnreachableError",
        "The Jumpstarter exporter is not responding. "
        "The board may be offline or the lease expired.",
    ),
]


class _JmpCallHook:
    """Pre-call hook for Jumpstarter-specific tool behavior.

    Installed on the MCP client during attach. Handles:
    - One-connect guard: prevents duplicate jmp_connect calls
    - Connect timeout: fails fast when no exporters available
    """

    def __init__(self, mcp_client: AgentMCPClient) -> None:
        self._mcp = mcp_client
        self._connected = False

    async def pre_call(
        self,
        name: str,
        arguments: dict[str, Any],
    ) -> str | MCPHookResult | None:
        """Return a compatible short-circuit or audited internal result."""
        if name != "jmp_connect":
            return None

        if self._connected:
            return MCPHookResult(
                content=json.dumps(
                    {
                        "error": (
                            "Already connected to a "
                            "Jumpstarter device in this "
                            "session. You are provisioning "
                            "ONE board. Submit your result."
                        ),
                    }
                ),
                is_error=True,
                retry_classification="intentional_agent_retry",
            )

        try:
            audit_state = _MCPDispatchAuditState()
            dispatch_task = asyncio.create_task(
                self._mcp.dispatch_internal_tool(
                    name,
                    arguments,
                    current_trace_context(),
                    audit_state=audit_state,
                )
            )
            result = await asyncio.wait_for(
                asyncio.shield(dispatch_task),
                timeout=_JMP_CONNECT_TIMEOUT,
            )
        except asyncio.TimeoutError:
            dispatch_task.cancel(_MCP_TIMEOUT_CANCELLATION)
            try:
                await _await_cancelled_task(dispatch_task)
            except asyncio.CancelledError as drained_exc:
                if audit_state.terminal_recorded:
                    setattr(drained_exc, "mcp_audit_recorded", True)
                raise
            request_sent = audit_state.request_sent
            retry_classification = audit_state.retry_classification
            if request_sent is None or retry_classification is None:
                request_sent = True
                retry_classification = "ambiguous_after_send"
            return MCPHookResult(
                content=json.dumps(
                    {
                        "error": (
                            f"Failed to connect: lease "
                            f"acquisition timed out after "
                            f"{_JMP_CONNECT_TIMEOUT} "
                            f"seconds. No exporter was "
                            f"assigned — the board may be "
                            f"offline or leased by another "
                            f"user."
                        ),
                    }
                ),
                is_error=True,
                request_sent=request_sent,
                retry_classification=retry_classification,
                audit_recorded=audit_state.terminal_recorded,
            )
        except asyncio.CancelledError as outer_exc:
            if "dispatch_task" in locals():
                if not dispatch_task.done():
                    dispatch_task.cancel(_MCP_PROVIDER_CANCELLATION)
                try:
                    await _await_cancelled_task(dispatch_task)
                except asyncio.CancelledError:
                    raise outer_exc
                finally:
                    # _dispatch_mcp_request owns the terminal audit event for
                    # every completed dispatch, including success and failure.
                    # Preserve that ownership marker on the cancellation that
                    # escapes this provider wrapper, so call_tool() does not
                    # misclassify the completed dispatch as CANCELLED.
                    if audit_state.terminal_recorded:
                        setattr(outer_exc, "mcp_audit_recorded", True)
            raise
        if result.is_error:
            return result

        self._connected = True
        return MCPHookResult(
            content=trim_response(name, result.content),
            request_sent=result.request_sent,
            audit_recorded=result.audit_recorded,
        )


async def attach_jumpstarter_mcp(
    mcp_client: AgentMCPClient,
    ticket_id: str,
    store_url: str,
) -> bool | None:
    """Conditionally attach Jumpstarter MCP to an agent.

    Checks if the ticket uses Jumpstarter-provisioned hardware.
    If so, connects the `jmp mcp serve` server and returns True.
    If not (or on error), returns False silently.

    The tool routing ensures agents can call Jumpstarter device
    tools via the standard call_tool() path. Tool filtering
    (via list_tools(include=...)) should be used by agents to
    control which tools the LLM sees.

    Args:
        mcp_client: The agent's MCP client to attach to.
        ticket_id: Current ticket ID.
        store_url: State store URL for ticket lookup.

    Returns:
        Set of allowed tool names if attached (for use with
        list_tools(include=...)), or None if not attached.
    """
    try:
        token = os.environ.get("AGENTIC_PERF_API_TOKEN", "")
        _headers = {"Authorization": f"Bearer {token}"} if token else {}
        from providers.execution import AuditedAsyncHTTPClient

        async with AuditedAsyncHTTPClient(timeout=10.0, headers=_headers) as client:
            r = await client.get(f"{store_url}/api/v1/tickets/{ticket_id}")
            if r.status_code != 200:
                return False
            cf = r.json().get("custom_fields", {})

        if cf.get("resource_provider") != "jumpstarter":
            return False

        # Timeout protects against hanging when all
        # Jumpstarter exporters are leased — jmp mcp serve
        # blocks waiting for exporter assignment with no
        # built-in timeout.
        try:
            # Ensure the Jumpstarter venv bin is on PATH
            # so jmp_run can find the `j` CLI binary.
            import shutil

            jmp_path = shutil.which("jmp")
            jmp_env: dict[str, str] = {
                # The j CLI via JUMPSTARTER_HOST socket
                # ignores the client config's driver
                # settings, defaulting to unsafe=False
                # with an empty allow list. This rejects
                # drivers like SNMP power on QC8775.
                # Pass the env var so j honors our
                # client config's drivers.unsafe=true.
                "JMP_DRIVERS_UNSAFE": "true",
            }
            if jmp_path:
                venv_bin = str(Path(jmp_path).resolve().parent)
                current_path = os.environ.get("PATH", "")
                if venv_bin not in current_path:
                    jmp_env["PATH"] = f"{venv_bin}{os.pathsep}{current_path}"

            trace_context = current_trace_context()
            connect_task = asyncio.create_task(
                mcp_client.connect_command(
                    command="jmp",
                    args=["mcp", "serve"],
                    name="jumpstarter",
                    env=jmp_env,
                    ticket_id=ticket_id,
                    agent_id=trace_context.agent_id if trace_context else None,
                )
            )
            await asyncio.wait_for(
                asyncio.shield(connect_task),
                timeout=120,  # 2 min to connect
            )
        except asyncio.TimeoutError:
            connect_task.cancel(_MCP_TIMEOUT_CANCELLATION)
            await _await_cancelled_task(connect_task)
            logger.warning(
                "[jumpstarter-mcp] Connection timed out for %s — "
                "all exporters may be leased",
                ticket_id,
            )
            return False
        except asyncio.CancelledError:
            if "connect_task" in locals() and not connect_task.done():
                connect_task.cancel()
                await _await_cancelled_task(connect_task)
            raise
        logger.info(f"[jumpstarter-mcp] Attached to agent for ticket {ticket_id}")

        # Install Jumpstarter-specific call_tool hooks.
        _hook = _JmpCallHook(mcp_client)
        mcp_client.pre_call_hook = _hook.pre_call
        mcp_client.post_call_hook = trim_response

        # Pre-flight: verify drivers load correctly.
        # Catches allowlist/import errors before the
        # LLM wastes iterations on broken commands.
        preflight_ok = await _preflight_check(mcp_client)
        if not preflight_ok:
            logger.error(
                "[jumpstarter-mcp] Pre-flight failed for %s — drivers not loading",
                ticket_id,
            )
            # Don't return False — the MCP is attached
            # and the LLM will see the FATAL error in
            # the pre-flight comment on the ticket.

        return True

    except Exception:
        logger.debug(
            "[jumpstarter-mcp] Not attached (not configured or not available)",
            exc_info=True,
        )
        return None


async def _preflight_check(
    mcp_client: AgentMCPClient,
) -> bool:
    """Verify Jumpstarter drivers load correctly.

    Runs a lightweight probe (jmp_explore or --help) to
    detect driver import errors before the LLM starts.
    Returns True if healthy, False if fatal errors found.
    """
    try:
        # List connections to find the active one.
        conns_raw = await mcp_client.call_tool("jmp_list_connections", {})
        conns = json.loads(conns_raw)
        conn_list = conns if isinstance(conns, list) else conns.get("connections", [])
        if not conn_list:
            # No connection yet — pre-flight runs
            # before jmp_connect, so this is normal.
            # The fatal check will fire on the first
            # jmp_run call instead.
            return True

        conn_id = conn_list[0].get(
            "connection_id",
            conn_list[0].get("id", ""),
        )

        # Probe with a lightweight command.
        raw = await mcp_client.call_tool(
            "jmp_run",
            {
                "connection_id": conn_id,
                "command": ["--help"],
                "timeout_seconds": 15,
            },
        )

        # Check for fatal patterns in the result.
        try:
            data = json.loads(raw)
            if isinstance(data, dict) and data.get("FATAL"):
                logger.error(
                    "[jumpstarter] Pre-flight detected fatal error: %s",
                    data.get("error", "Unknown fatal error"),
                )
                return False
        except json.JSONDecodeError:
            pass

        for pattern, _ in _FATAL_PATTERNS:
            if pattern in raw:
                logger.error(
                    "[jumpstarter] Pre-flight detected fatal error: %s",
                    pattern,
                )
                return False

        return True
    except Exception:
        logger.warning(
            "[jumpstarter] Pre-flight check failed",
            exc_info=True,
        )
        # Don't block on pre-flight errors — the
        # fatal detection in trim_response is the
        # backstop.
        return True


async def collect_diagnostics(
    mcp_client: AgentMCPClient,
    ticket_id: str = "",
    get_ticket: Any = None,
) -> str:
    """Collect diagnostics via the Jumpstarter tunnel.

    Captures serial output, power state, and tunnel SSH
    when a benchmark fails. The tunnel may still work even
    when direct SSH doesn't — these are often the only
    data available to diagnose device failures.

    Args:
        mcp_client: Agent's MCP client (with Jumpstarter attached).
        ticket_id: For lease lookup if no active connection.
        get_ticket: Async callable to fetch ticket data.
    """
    diag: list[str] = []

    # Find or establish a connection.
    try:
        conns_raw = await mcp_client.call_tool("jmp_list_connections", {})
        conns = json.loads(conns_raw)
        conn_list = conns if isinstance(conns, list) else conns.get("connections", [])
        if not conn_list and ticket_id and get_ticket:
            ticket = await get_ticket(ticket_id)
            cf = ticket.get("custom_fields", {})
            lid = cf.get("resource_reservation_id") or cf.get(
                "resource_provider_metadata", {}
            ).get("lease_id", "")
            if not lid:
                return "No lease ID available"
            conn_raw = await mcp_client.call_tool("jmp_connect", {"lease_id": lid})
            conn_data = json.loads(conn_raw)
            if conn_data.get("error"):
                return f"Connect failed: {conn_data['error'][:200]}"
            conn_list = [conn_data]
        if not conn_list:
            return "No active Jumpstarter connection"
        conn_id = conn_list[0].get(
            "connection_id",
            conn_list[0].get("id", ""),
        )
    except Exception as exc:
        return f"Could not list connections: {exc}"

    # Serial capture — most critical diagnostic.
    try:
        serial = await mcp_client.call_tool(
            "jmp_run",
            {
                "connection_id": conn_id,
                "command": ["serial", "pipe"],
                "timeout_seconds": 15,
            },
        )
        sd = json.loads(serial)
        stdout = sd.get("stdout", "")
        if stdout:
            diag.append(f"Serial output:\n{stdout[:3000]}")
        else:
            diag.append("Serial: no output (board may be hung or powered off)")
    except Exception as exc:
        diag.append(f"Serial capture failed: {exc}")

    # Power state.
    try:
        power = await mcp_client.call_tool(
            "jmp_run",
            {
                "connection_id": conn_id,
                "command": ["power", "read"],
            },
        )
        pd = json.loads(power)
        diag.append(f"Power: {pd.get('stdout', 'unknown').strip()}")
    except Exception as exc:
        diag.append(f"Power check failed: {exc}")

    # SSH via tunnel.
    try:
        ssh = await mcp_client.call_tool(
            "jmp_run",
            {
                "connection_id": conn_id,
                "command": ["ssh", "--", "uptime"],
                "timeout_seconds": 15,
            },
        )
        sd = json.loads(ssh)
        if sd.get("exit_code") == 0:
            diag.append(f"Tunnel SSH: OK — {sd.get('stdout', '').strip()}")
        else:
            diag.append(f"Tunnel SSH: failed — {sd.get('stderr', '').strip()[:200]}")
    except Exception as exc:
        diag.append(f"Tunnel SSH failed: {exc}")

    return "\n".join(diag)


def trim_response(tool_name: str, content: str) -> str:
    """Trim verbose Jumpstarter tool responses.

    jmp_connect returns cli_tree (~10K chars) and
    drivers (~4K chars) that the agent never uses.
    jmp_run for storage flash returns full progress
    logs (~18K chars) on success.

    Returns the content unchanged for non-Jumpstarter
    tools or when no trimming is needed.
    """
    if tool_name == "jmp_connect":
        try:
            data = json.loads(content)
            if "connection_id" in data:
                trimmed = {
                    "connection_id": data["connection_id"],
                    "lease_name": data.get("lease_name", ""),
                    "exporter_name": data.get("exporter_name", ""),
                    "socket_path": data.get("socket_path", ""),
                }
                return json.dumps(trimmed, indent=2)
        except (ValueError, KeyError):
            pass

    if tool_name == "jmp_run":
        try:
            data = json.loads(content)
            # Check for fatal errors before trimming.
            # These indicate infrastructure problems
            # that retrying cannot fix.
            stderr = str(data.get("stderr") or "")
            stdout = str(data.get("stdout") or "")
            combined = f"{stdout} {stderr}"
            for pattern, explanation in _FATAL_PATTERNS:
                if pattern in combined:
                    logger.error(
                        "[jumpstarter] Fatal error in jmp_run: %s",
                        pattern,
                    )
                    return json.dumps(
                        {
                            "FATAL": True,
                            "error": explanation,
                            "detail": stderr[:200] or stdout[:200],
                            "do_not_retry": True,
                            "action": (
                                "Stop retrying and call "
                                "request_clarification "
                                "with this error."
                            ),
                        },
                        indent=2,
                    )
            if data.get("exit_code") == 0 and len(stdout) > 2000:
                lines = stdout.strip().split("\n")
                if len(lines) > 10:
                    summary = (
                        "\n".join(lines[:3]) + f"\n... ({len(lines) - 6} lines "
                        f"trimmed) ...\n" + "\n".join(lines[-3:])
                    )
                    data["stdout"] = summary
                    data["_trimmed"] = True
                    return json.dumps(data, indent=2)
        except (ValueError, KeyError):
            pass

    return content
