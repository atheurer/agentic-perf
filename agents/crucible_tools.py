"""Shared Crucible MCP passthrough for ticket agents that lack a data path.

The benchmark agent drives the Crucible controller's MCP server through
``CrucibleMCPAdapter`` (see ``agents/crucible_mcp.py``); every ticket agent
is supposed to share that controller-scoping, but only the analyze and
review ticket servers opt into it. This module centralizes:

- Controller resolution with the data-only-ticket fallback (unique
  ``controller``-role binding in ``host_bindings``), mirroring the review
  agent's registry fallback so analysis tickets (which never get an
  assignment) can still reach the archived-CDM controller that was anchored
  for them by the operator.
- A per-ticket adapter cache so concurrent tool calls do not reconnect.
- ``list_crucible_tools`` / ``call_crucible_tool`` passthroughs so agents
  see exactly the controller's live tool catalog instead of a stale,
  curated subset.
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any

from agents.crucible_mcp import CrucibleMCPAdapter, CrucibleMCPError
from agents.server_utils import ticket_controller_host, ticket_state_headers
from providers.execution import AuditedAsyncHTTPClient

_ADAPTERS: dict[tuple[str, str, str], CrucibleMCPAdapter] = {}
_ADAPTER_LOCK = asyncio.Lock()
_TICKET_SNAPSHOTS: dict[str, dict[str, Any]] = {}


def _normalize_controller_host(value: str) -> str:
    """Trim whitespace and an FQDN trailing dot from a controller host."""
    return value.strip().rstrip(".").strip()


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
            candidates.append(_normalize_controller_host(host))
    unique = {candidate.casefold() for candidate in candidates}
    if len(unique) != 1:
        return None
    return candidates[0]


def assigned_or_registry_controller(ticket: dict[str, Any]) -> str | None:
    """Assigned controller from allocation fields, else the registry entry."""
    return ticket_controller_host(ticket) or registry_controller(ticket)


async def _fetch_ticket_snapshot() -> dict[str, Any]:
    ticket_id = os.environ.get("TICKET_ID", "")
    if not ticket_id:
        return {}
    if ticket_id in _TICKET_SNAPSHOTS:
        return _TICKET_SNAPSHOTS[ticket_id]
    store_url = os.environ.get("STATE_STORE_URL", "http://localhost:8090")
    async with AuditedAsyncHTTPClient(
        timeout=15.0, headers=ticket_state_headers()
    ) as client:
        response = await client.get(f"{store_url}/api/v1/tickets/{ticket_id}")
        response.raise_for_status()
        ticket = response.json()
    _TICKET_SNAPSHOTS[ticket_id] = ticket
    return ticket


async def get_crucible_adapter(agent_id: str) -> CrucibleMCPAdapter:
    """Return the per-ticket controller-bound CrucibleMCPAdapter.

    Cached per (agent, controller, ticket) so repeated tool calls reuse the
    connection; a ticket whose controller binding changes rebinds instead of
    silently reusing a stale adapter.
    """
    ticket = await _fetch_ticket_snapshot()
    controller = assigned_or_registry_controller(ticket)
    ticket_id = str(ticket.get("id") or os.environ.get("TICKET_ID", ""))
    if not controller or not ticket_id:
        raise CrucibleMCPError(
            "controller_unresolved",
            "No Crucible controller is assigned or registered for this ticket; "
            "controller-bound Crucible tools are unavailable.",
        )
    key = (agent_id.strip(), controller, ticket_id)
    async with _ADAPTER_LOCK:
        adapter = _ADAPTERS.get(key)
        if adapter is None:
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
    adapter = await get_crucible_adapter(agent_id)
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
    return await adapter.call_tool(tool_name.strip(), arguments)


async def list_crucible_tools(agent_id: str) -> str:
    adapter = await get_crucible_adapter(agent_id)
    tools = await adapter.list_tools()
    return json.dumps(tools)
