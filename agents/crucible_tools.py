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
  and benchmark agents: a ticket closed, rejected or archived mid-run fails
  closed, and an operator re-anchoring the controller binding rebinds the
  adapter (the displaced one is closed).
- ``list_crucible_tools`` / ``call_crucible_tool`` passthroughs, gated to a
  read-only allowlist (``_READ_ONLY_TOOLS``): investigation agents read
  controller/CDM state but cannot start, modify, post-process, index, or
  archive runs. Analysis and its review handoff also restrict reads to
  ticket-named runs. MCPAuditMiddleware audits every call.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from typing import Any

from agents.crucible_mcp import CrucibleMCPAdapter, CrucibleMCPError
from agents.server_utils import (
    normalize_controller_host,
    ticket_controller_host,
    ticket_state_headers,
)
from agents.tool_ownership import selected_harness_from_ticket
from providers.execution import AuditedAsyncHTTPClient
from providers.host_identity import resolve_app_host_reference
from providers.redaction import get_shared_redactor

_ADAPTERS: dict[tuple[str, str, str], CrucibleMCPAdapter] = {}
_ADAPTER_LOCK = asyncio.Lock()
INACTIVE_STATUSES = frozenset({"closed", "rejected", "archived"})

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
    if not isinstance(ticket, dict) or ticket.get("id") != ticket_id:
        raise CrucibleMCPError(
            "ticket_state_unavailable",
            "The state store did not return the owning ticket.",
        )
    status = str(ticket.get("status") or "").casefold()
    if status in INACTIVE_STATUSES:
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


# The raw discovery surface must respect the same boundary as curated reads.
# In particular a caller-supplied run_path or a controller-wide listing cannot
# stand in for an approved ID. Historical paths are resolved by the server.
_RUN_KEYS = {
    "get_indexed_result": "run",
    "list_indexed_periods": "run",
    "get_indexed_metric": "run",
    "get_run_summary": "mcp_job_id",
    "get_run_status": "mcp_job_id",
    "get_run_logs": "mcp_job_id",
    "list_run_artifacts": "mcp_job_id",
    "get_run_artifact": "mcp_job_id",
}
_INVESTIGATION_TOOLS = frozenset(_RUN_KEYS) | {
    "crucible_info",
    "list_tools",
    "list_benchmarks",
    "describe_benchmark",
    "search_documentation",
}
_RUN_TOKEN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}")


def analysis_ticket(ticket: dict[str, Any]) -> bool:
    """Keep the same read scope when a data-only ticket advances to review."""
    fields = ticket.get("custom_fields") or {}
    if not isinstance(fields, dict):
        return False
    if isinstance(fields.get("analysis_result"), dict):
        return True
    plan = fields.get("execution_plan")
    steps = plan.get("steps") if isinstance(plan, dict) else None
    return isinstance(steps, list) and any(
        isinstance(step, dict) and step.get("agent_type") == "analyze" for step in steps
    )


def require_named_runs(
    ticket: dict[str, Any], run_ids: str | list[str] | tuple[str, ...]
) -> None:
    """Check complete run identifiers in the request or recorded ticket fields.

    Results generated by the analysis agent, comments, and artifact text are
    evidence only. None can expand the set of readable runs.
    """
    values = [run_ids] if isinstance(run_ids, str) else run_ids
    if not isinstance(values, (list, tuple)) or not 1 <= len(values) <= 32:
        raise CrucibleMCPError("invalid_arguments", "Specify 1 to 32 run IDs.")
    fields = ticket.get("custom_fields") or {}
    if not isinstance(fields, dict):
        fields = {}
    recorded = set()
    for record in (
        fields,
        fields.get("benchmark_result"),
        fields.get("anomaly_context"),
    ):
        if isinstance(record, dict):
            for key in ("run_id", "crucible_run_id", "crucible_mcp_job_id"):
                value = record.get(key)
                if isinstance(value, (int, str)):
                    recorded.add(str(value))
    plan = fields.get("execution_plan")
    if isinstance(plan, dict) and isinstance(plan.get("run_ids"), list):
        recorded.update(value for value in plan["run_ids"] if isinstance(value, str))
    request = "\n".join(
        ticket[key]
        for key in ("summary", "description")
        if isinstance(ticket.get(key), str)
    )
    for value in values:
        if not isinstance(value, str) or not _RUN_TOKEN.fullmatch(value):
            raise CrucibleMCPError(
                "invalid_run_id", "Supply a complete run ID, never a path."
            )
        if value in recorded:
            continue
        # UUIDs and short deployment-specific IDs must be whole tokens. In
        # particular, never permit a prefix, a filename, or part of a path.
        token = r"(?<![\w./-])" + re.escape(value) + r"(?![\w/-]|\.\w)"
        # Plain words in the description are not IDs. Accept UUIDs,
        # deployment-specific run/job tokens, or a value labelled as an ID.
        if not re.fullmatch(
            r"(?i)(?:[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}|(?:run|job)[_-].+)",
            value,
        ):
            token = r"(?i:\b(?:run|job)(?:[ _-]?id)?\b)[\s:=#`'\"]+" + token
        if not re.search(token, request):
            raise CrucibleMCPError(
                "run_not_authorized",
                "Use only the exact run IDs named in the owning ticket.",
            )


def _scoped_tools(agent_id: str, ticket: dict[str, Any]) -> frozenset[str]:
    if str(ticket.get("status") or "").casefold() in INACTIVE_STATUSES:
        raise CrucibleMCPError(
            "ticket_not_active", "The owning ticket is no longer active."
        )
    if agent_id != "analyze-agent" and not analysis_ticket(ticket):
        return _READ_ONLY_TOOLS
    if selected_harness_from_ticket(ticket, default_harness="crucible") != "crucible":
        raise CrucibleMCPError(
            "unsupported_harness", "These tools require a Crucible ticket."
        )
    return _INVESTIGATION_TOOLS


def validate_metric_bounds(
    period: str, begin: int | None, end: int | None, resolution: int
) -> None:
    """Apply identical window and resolution constraints to raw and curated queries."""
    if not period and (begin is None or end is None):
        raise CrucibleMCPError(
            "period_required", "Provide a discovered period or both begin and end."
        )
    if not isinstance(period, str) or len(period.encode()) > 4096:
        raise CrucibleMCPError(
            "invalid_period", "Supply a discovered period ID of at most 4096 bytes."
        )
    if (begin is not None or end is not None) and not (
        type(begin) is int and type(end) is int and 0 <= begin < end
    ):
        raise CrucibleMCPError(
            "invalid_range", "Provide a nonnegative begin and a later end."
        )
    if type(resolution) is not int or not 1 <= resolution <= 100000:
        raise CrucibleMCPError(
            "invalid_arguments", "Resolution must be an integer from 1 to 100000."
        )


async def named_run_adapter(
    agent_id: str,
    ticket: dict[str, Any],
    controller: str,
    run_ids: str | list[str] | tuple[str, ...],
) -> CrucibleMCPAdapter:
    """Authorize the request and resolve its controller from one fresh snapshot."""
    _scoped_tools(agent_id, ticket)
    require_named_runs(ticket, run_ids)
    return await _adapter_for_ticket(agent_id, ticket, controller)


async def analysis_adapter(
    controller: str, run_ids: str | list[str]
) -> CrucibleMCPAdapter:
    return await named_run_adapter(
        "analyze-agent", await _fetch_ticket_snapshot(), controller, run_ids
    )


async def _adapter_for_ticket(
    agent_id: str, ticket: dict[str, Any], requested: str = ""
) -> CrucibleMCPAdapter:
    """Cache separately per agent, ticket and controller, closing displaced adapters."""
    controller = assigned_or_registry_controller(ticket)
    ticket_id = str(ticket.get("id") or _ticket_id_env())
    if not controller or not ticket_id:
        raise CrucibleMCPError(
            "controller_unresolved",
            "This ticket needs one assigned or registered Crucible controller.",
        )
    if requested:
        fields = ticket.get("custom_fields") or {}
        bindings = fields.get("host_bindings")
        if bindings:
            resolved, error = resolve_app_host_reference(
                requested, bindings, role="controller", identity_field="ssh_host"
            )
        else:
            resolved, error = requested, None
        if (
            error
            or not resolved
            or resolved.rstrip(".").casefold() != controller.rstrip(".").casefold()
        ):
            raise CrucibleMCPError(
                "controller_mismatch",
                "The controller must match the owning ticket's assigned controller.",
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
    ticket = await _fetch_ticket_snapshot()
    allowlist = _scoped_tools(agent_id, ticket)
    if tool_name not in allowlist:
        raise CrucibleMCPError(
            "tool_not_allowed", "Use the ticket's named-run evidence tools."
        )
    if allowlist == _INVESTIGATION_TOOLS and tool_name in _RUN_KEYS:
        if "run_path" in arguments:
            raise CrucibleMCPError(
                "invalid_arguments", "Use read_run_results with the named run ID."
            )
        run_id = arguments.get(_RUN_KEYS[tool_name])
        require_named_runs(ticket, run_id if isinstance(run_id, str) else "")
        if tool_name == "get_indexed_metric":
            validate_metric_bounds(
                arguments.get("period", ""),
                arguments.get("begin"),
                arguments.get("end"),
                arguments.get("resolution", 1),
            )
    adapter = await _adapter_for_ticket(agent_id, ticket)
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
    ticket = await _fetch_ticket_snapshot()
    allowlist = _scoped_tools(agent_id, ticket)
    adapter = await _adapter_for_ticket(agent_id, ticket)
    try:
        tools = await adapter.list_tools()
    except Exception as exc:
        raise CrucibleMCPError(
            "crucible_call_failed",
            _redact(f"{type(exc).__name__}: unable to list controller tools"),
        ) from exc
    allowed = [t for t in tools if t.get("name") in allowlist]
    return json.dumps(allowed)
