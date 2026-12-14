"""Shared Crucible MCP access for ticket agents that lack a data path.

The benchmark agent drives the Crucible controller's MCP server through
``CrucibleMCPAdapter`` (see ``agents/crucible_mcp.py``). This module gives
the analyze and review ticket servers the same footing:

- Controller resolution with the data-only-ticket fallback (unique
  ``controller``-role binding in ``host_bindings``), mirroring the review
  agent's registry fallback so analysis tickets (which never get an
  assignment) can still reach the archived-CDM controller that was anchored
  for them by the operator.
- A per-(agent, controller, ticket) adapter cache. The ticket snapshot is
  re-fetched on every call, matching the freshness semantics of the review
  and benchmark agents: a ticket that is rejected or archived mid-run fails
  closed, and an operator re-anchoring the controller binding rebinds the
  adapter (the displaced one is closed).
- ``list_crucible_tools`` / ``call_crucible_tool`` passthroughs, gated to a
  read-only allowlist (``_READ_ONLY_TOOLS``): investigation agents read
  controller/CDM state but cannot start, modify, post-process, index, or
  archive runs. The controller remains the authorization boundary;
  MCPAuditMiddleware audits every call. Input validation happens before
  any controller resolution.
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any

from agents.crucible_mcp import CrucibleMCPAdapter, CrucibleMCPError
from agents.server_utils import (
    normalize_controller_host,
    ticket_controller_host,
    ticket_state_headers,
)
from providers.execution import AuditedAsyncHTTPClient
from providers.redaction import get_shared_redactor

_ADAPTERS: dict[tuple[str, str, str], CrucibleMCPAdapter] = {}
_ADAPTER_LOCK = asyncio.Lock()
_INACTIVE_STATUSES = frozenset({"rejected", "archived"})

# Read-only allowlist for the analyze and review agents. Investigation work
# reads controller state; it does not change it. Anything that starts,
# stops, or reconfigures a run; post-processes or indexes results; archives
# or retags runs; imports credentials; or persists a prepared plan is
# deliberately excluded. ``prepare_run`` is excluded despite its
# "side-effect-free" framing because its ``persist`` option writes a plan
# artifact to the controller. Add tools here only after confirming they
# cannot mutate controller or CDM state.
_READ_ONLY_TOOLS = frozenset(
    {
        "crucible_info",
        "list_ssh_identity_profiles",
        "list_tools",
        "list_endpoints",
        "list_active_runs",
        "list_benchmarks",
        "list_userenvs",
        "list_local_runs",
        "get_local_run_summary",
        "get_local_run_metadata",
        "list_run_artifacts",
        "get_run_artifact",
        "list_local_archives",
        "list_indexed_results",
        "get_indexed_result",
        "list_indexed_periods",
        "get_indexed_metric",
        "list_log_sessions",
        "get_log_info",
        "get_log_session",
        "search_logs",
        "describe_benchmark",
        "validate_run",
        "estimate_run",
        "render_run",
        "get_run_status",
        "get_run_logs",
        "get_run_summary",
        "list_local_run_tags",
        "search_documentation",
    }
)


def _ticket_id_env() -> str:
    return os.environ.get("TICKET_ID", "")


def _redact(text: str) -> str:
    ticket_id = _ticket_id_env() or "unscoped"
    try:
        return get_shared_redactor().redact_string(ticket_id, text)
    except Exception:
        return "[REDACTED:redaction_unavailable]"


def error_json(exc: Exception) -> str:
    """Uniform, redacted ``{"error", "message"}`` envelope for tool callers.

    CrucibleMCPError messages are operator-authored and safe to surface
    (after redaction). Everything else is reduced to its type name so raw
    internals never reach the LLM envelope.
    """
    if isinstance(exc, CrucibleMCPError):
        code = exc.code or "crucible_call_failed"
        message = _redact(str(exc) or code)
    else:
        code = "crucible_call_failed"
        message = _redact(f"{type(exc).__name__}: operation failed")
    return json.dumps({"error": code, "message": message})


def registry_controller(ticket: dict[str, Any]) -> str | None:
    """Return the unique app-registered controller host for a ticket.

    Data-only tickets never receive a resource-assigned controller, but the
    app-owned host registry can still name exactly one controller binding
    (operator-anchored). When no assignment fields exist, use that registry
    entry to identify the archived-CDM controller. Ambiguous, malformed, or
    absent controller bindings yield ``None`` so resolution still fails
    closed.
    """
    fields = ticket.get("custom_fields", {}) if isinstance(ticket, dict) else {}
    if not isinstance(fields, dict):
        return None
    bindings = fields.get("host_bindings")
    if not isinstance(bindings, dict):
        return None
    candidates: list[str] = []
    for record in bindings.values():
        if not isinstance(record, dict):
            continue
        roles = record.get("roles")
        role_values = (
            [str(role).casefold() for role in roles] if isinstance(roles, list) else []
        )
        single_role = record.get("role")
        if isinstance(single_role, str):
            role_values.append(single_role.casefold())
        if "controller" not in role_values:
            continue
        host = record.get("ssh_host") or record.get("host")
        if isinstance(host, str) and host.strip():
            candidates.append(normalize_controller_host(host))
    unique = {candidate.casefold() for candidate in candidates}
    if len(unique) != 1:
        return None
    return candidates[0]


def assigned_or_registry_controller(ticket: dict[str, Any]) -> str | None:
    """Assigned controller from allocation fields, else the registry entry."""
    return ticket_controller_host(ticket) or registry_controller(ticket)


async def _fetch_ticket_snapshot() -> dict[str, Any]:
    ticket_id = _ticket_id_env()
    if not ticket_id:
        return {}
    store_url = os.environ.get("STATE_STORE_URL", "http://localhost:8090")
    try:
        async with AuditedAsyncHTTPClient(
            timeout=15.0, headers=ticket_state_headers()
        ) as client:
            response = await client.get(f"{store_url}/api/v1/tickets/{ticket_id}")
            response.raise_for_status()
            ticket = response.json()
    except Exception as exc:
        raise CrucibleMCPError(
            "ticket_state_unavailable",
            _redact(f"{type(exc).__name__}: unable to load ticket state"),
        ) from exc
    if not isinstance(ticket, dict):
        raise CrucibleMCPError(
            "ticket_state_unavailable",
            "state store returned a non-object ticket",
        )
    status = str(ticket.get("status") or "").casefold()
    if status in _INACTIVE_STATUSES:
        raise CrucibleMCPError(
            "ticket_not_active",
            f"ticket {ticket_id} is {status}; crucible tools are unavailable",
        )
    return ticket


def _validate_tool_arguments(
    tool_name: Any,
    arguments: Any,
) -> tuple[str, dict[str, Any]]:
    if not isinstance(tool_name, str) or not tool_name.strip():
        raise CrucibleMCPError(
            "invalid_tool_name",
            "tool_name must be a non-empty string from list_crucible_tools.",
        )
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise CrucibleMCPError(
            "invalid_arguments",
            "arguments must be an object matching the tool's inputSchema.",
        )
    return tool_name.strip(), arguments


async def get_crucible_adapter(agent_id: str) -> CrucibleMCPAdapter:
    """Return the controller-bound CrucibleMCPAdapter for this ticket.

    Resolves the ticket fresh on every call (same freshness semantics as
    the review and benchmark agents); a controller re-anchor rebinds the
    adapter and closes the displaced one. Cached per (agent, controller,
    ticket) otherwise.
    """
    agent_id = agent_id.strip()
    ticket = await _fetch_ticket_snapshot()
    controller = assigned_or_registry_controller(ticket)
    ticket_id = str(ticket.get("id") or _ticket_id_env())
    if not controller or not ticket_id:
        raise CrucibleMCPError(
            "controller_unresolved",
            "No Crucible controller is assigned or registered for this ticket; "
            "controller-bound Crucible tools are unavailable.",
        )
    key = (agent_id, controller.casefold(), ticket_id)
    async with _ADAPTER_LOCK:
        adapter = _ADAPTERS.get(key)
        if adapter is None:
            # Close adapters displaced under the same (agent, ticket) by a
            # controller re-anchor.
            for stale_key, stale in list(_ADAPTERS.items()):
                if (
                    stale_key[0] == key[0]
                    and stale_key[2] == key[2]
                    and stale_key != key
                ):
                    try:
                        await stale.close()
                    except Exception:
                        pass
                    _ADAPTERS.pop(stale_key, None)
            adapter = CrucibleMCPAdapter.from_config(
                controller=controller,
                ticket_id=ticket_id,
                agent_id=agent_id,
            )
            _ADAPTERS[key] = adapter
        return adapter


async def call_crucible_tool(
    agent_id: str,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
) -> str:
    tool_name, arguments = _validate_tool_arguments(tool_name, arguments)
    if tool_name not in _READ_ONLY_TOOLS:
        raise CrucibleMCPError(
            "tool_not_allowed",
            f"tool {tool_name!r} is not on the read-only allowlist for "
            "investigation agents; analysis and review cannot start, "
            "modify, or index runs.",
        )
    adapter = await get_crucible_adapter(agent_id)
    try:
        return await adapter.call_tool(tool_name, arguments)
    except CrucibleMCPError:
        raise
    except Exception as exc:
        raise CrucibleMCPError(
            "crucible_call_failed",
            _redact(f"{type(exc).__name__}: controller tool call failed"),
        ) from exc


async def list_crucible_tools(agent_id: str) -> str:
    adapter = await get_crucible_adapter(agent_id)
    try:
        tools = await adapter.list_tools()
    except Exception as exc:
        raise CrucibleMCPError(
            "crucible_call_failed",
            _redact(f"{type(exc).__name__}: unable to list controller tools"),
        ) from exc
    allowed = [t for t in tools if t.get("name") in _READ_ONLY_TOOLS]
    return json.dumps(allowed)
