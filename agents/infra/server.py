"""Shared infrastructure MCP server.

Provides SSH execution, file transfer, and secrets management for all
agents. Credentials stay server-side — the LLM never sees SSH keys,
API tokens, or secret file contents.

Run directly:  python agents/infra/server.py
Connected via: AgentMCPClient (agents/mcp_client.py)
"""

from __future__ import annotations

import asyncio
import inspect
import ipaddress
import json
import logging
import os
import re
import secrets
import shlex
import sys
import tempfile
from contextlib import AsyncExitStack
from functools import wraps
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlparse

_project_root = str(Path(__file__).resolve().parents[2])
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)

from fastmcp.tools.base import ToolResult

from agents.crucible_mcp import CrucibleMCPAdapter
from agents.ethtool import (
    flow_rule_is_verifiable,
    parse_ethtool_channels,
    parse_ethtool_coalesce,
    parse_ethtool_flow_rules,
)
from agents.infra.topology import discover_cache_topology
from agents.mcp_audit import create_ticket_mcp
from agents.server_utils import (
    assert_ticket_active as _assert_ticket_active,
)
from agents.server_utils import (
    build_secrets_provider as _build_secrets,
)
from agents.server_utils import (
    build_ssh_from_ticket,
    fetch_ticket,
)
from agents.server_utils import (
    ticket_controller_host as _ticket_controller_host,
)
from agents.tool_ownership import selected_harness_from_ticket
from providers.crucible_service import CrucibleServiceProbe
from providers.execution import (
    AuditedFilesystem,
    RootedPath,
    durable_filesystem_emitter,
)
from providers.redaction import get_shared_redactor
from providers.skills.multi import DEFAULT_HARNESS
from providers.ssh import _PID_SENTINEL, SSHExecutor, SSHResult, parse_pid_sentinel

logger = logging.getLogger(__name__)

mcp = create_ticket_mcp("infra")

CONTROLLER_KEY_COMMENT = "agentic-perf-controller-key"

_ssh: SSHExecutor | None = None
_ssh_key_stack: AsyncExitStack | None = None
_secrets_provider = None
_ticket_id: str | None = None
_ssh_has_key = False
_ssh_context_lock = asyncio.Lock()
_prefetched_ticket: dict[str, Any] | None = None
_prefetched_ticket_id: str | None = None
_crucible_mcp: dict[str, CrucibleMCPAdapter] = {}


class _ControllerContextMismatchError(ValueError):
    """Raised when a tool controller does not match trusted ticket state."""


def _store_headers() -> dict[str, str]:
    token = os.environ.get("AGENTIC_PERF_API_TOKEN", "")
    if token:
        return {"Authorization": f"Bearer {token}"}
    return {}


def _get_ssh() -> SSHExecutor:
    if _ssh is None:
        raise RuntimeError("SSH context not set. Call set_ssh_context() first.")
    return _ssh


async def _trusted_ticket_controller(ticket_id: str) -> str:
    """Resolve the controller from ticket state, never from caller input."""
    ticket = await _assert_ticket_active(ticket_id)
    if ticket.get("status") == "rejected":
        raise RuntimeError("The owning ticket is no longer active")
    controller = _ticket_controller_host(ticket)
    if not controller:
        raise RuntimeError("The ticket has no assigned Crucible controller")
    return controller


def _resolve_infra_host_argument(
    ticket: dict[str, Any],
    value: str,
    *,
    argument: str,
    role: str | None,
    crucible_controller: bool = False,
) -> tuple[str | None, str | None, str | None]:
    """Resolve a tool host argument against the ticket-owned host registry.

    Controller arguments are the one infra context where the shared catalog's
    bare ``H<n>`` form is unambiguous. Other host-taking arguments continue to
    require ``host_ref:H<n>`` so a handle cannot be confused with a literal
    host label.
    """
    from providers.host_identity import (
        is_host_ref,
        parse_host_ref_argument,
        resolve_app_host_reference,
        ticket_host_identity_addresses,
    )

    fields = ticket.get("custom_fields")
    if not isinstance(fields, dict):
        fields = {}
    bindings = fields.get("host_bindings", {})

    ref = parse_host_ref_argument(value)
    if is_host_ref(value):
        if argument != "controller":
            return (
                None,
                "Host handles in SSH tool arguments must use `host_ref:H<n>` syntax.",
                None,
            )
        ref = value.strip().upper()
    lookup = ref if ref is not None else value

    # Crucible's controller address is the SSH/public identity. Preserve the
    # established host identity for non-Crucible controller contexts.
    identity_field = (
        "ssh_host"
        if argument == "controller" and crucible_controller
        else ("host" if argument == "controller" else "ssh_host")
    )
    canonical, error = resolve_app_host_reference(
        lookup,
        bindings,
        role=role,
        allow_exact_hosts=ticket_host_identity_addresses(ticket),
        identity_field=identity_field,
    )
    return canonical, error, ref


def _legacy_validated_controller_for_diagnostics(
    ticket: dict[str, Any], value: str, *, tool_name: str
) -> str | None:
    """Allow only an active app-validated controller on pre-registry tickets."""
    if tool_name not in {"crucible_service_probe", "crucible_service_logs"}:
        return None
    from providers.host_identity import (
        controller_assignment_fingerprint,
        is_host_ref,
        parse_host_ref_argument,
    )

    if is_host_ref(value) or parse_host_ref_argument(value) is not None:
        return None
    fields = ticket.get("custom_fields")
    if ticket.get("status") != "executing_benchmark" or not isinstance(fields, dict):
        return None
    bindings = fields.get("host_bindings")
    if "host_bindings" in fields and not isinstance(bindings, dict):
        return None
    if isinstance(bindings, dict) and bindings:
        return None
    assigned = _ticket_controller_host(ticket)
    if not isinstance(assigned, str) or value.strip() != assigned.strip():
        return None

    manifest = fields.get("benchmark_validations")
    canonical_manifest = "benchmark_validations" in fields
    if canonical_manifest:
        if not isinstance(manifest, dict):
            return None
        records = manifest.get("records")
        active_id = manifest.get("active_validation_id")
        if (
            manifest.get("schema_version") != 1
            or type(manifest.get("version")) is not int
            or manifest["version"] < 0
            or not isinstance(records, dict)
            or not isinstance(active_id, str)
            or not active_id.strip()
        ):
            return None
        record = records.get(active_id)
        if not isinstance(record, dict):
            return None
        if (
            record.get("record_type") not in {"validation", "legacy_validation"}
            or record.get("validation_id") != active_id
            or not isinstance(record.get("runfile_fingerprint"), str)
            or not re.fullmatch(r"[a-f0-9]{64}", record["runfile_fingerprint"])
        ):
            return None
        if any(
            isinstance(item, dict)
            and item.get("record_type") == "supersession"
            and item.get("supersedes_validation_id") == active_id
            for item in records.values()
        ):
            return None
    else:
        legacy = fields.get("benchmark_validation")
        record = legacy if isinstance(legacy, dict) else None
    if not isinstance(record, dict):
        return None
    if not canonical_manifest and not (
        isinstance(record.get("runfile_fingerprint"), str)
        or isinstance(record.get("run_file"), dict)
    ):
        return None
    if (
        record.get("harness") != "crucible"
        or "host_bindings_fingerprint" in record
        or record.get("record_type", "validation")
        not in {"validation", "legacy_validation"}
        or record.get("state") in {"superseded", "revoked", "invalidated"}
        or record.get("controller") != assigned
    ):
        return None
    expected_assignment = record.get("controller_assignment_fingerprint")
    if isinstance(expected_assignment, str) and (
        controller_assignment_fingerprint(ticket) != expected_assignment
    ):
        return None
    return assigned.strip()


async def _resolve_crucible_controller_argument(
    controller: str,
) -> tuple[str, str | None]:
    """Resolve a literal or app-owned handle to the ticket's SSH controller."""
    ticket_id = _ticket_id or os.environ.get("TICKET_ID", "")
    if not ticket_id:
        raise RuntimeError("Ticket context is required for Crucible MCP access")
    ticket = await _assert_ticket_active(ticket_id)
    if ticket.get("status") == "rejected":
        raise RuntimeError("The owning ticket is no longer active")
    trusted = _ticket_controller_host(ticket)
    if not trusted:
        raise RuntimeError("The ticket has no assigned Crucible controller")

    from providers.host_identity import is_host_ref, parse_host_ref_argument

    if parse_host_ref_argument(controller) is None and not is_host_ref(controller):
        if controller.strip().casefold() != trusted.strip().casefold():
            raise _ControllerContextMismatchError
        return trusted, None

    resolved, error, _ref = _resolve_infra_host_argument(
        ticket,
        controller,
        argument="controller",
        role="controller",
        crucible_controller=True,
    )
    if error or resolved is None:
        raise ValueError(error or "Controller identity could not be resolved")
    if resolved.strip().casefold() != trusted.strip().casefold():
        raise _ControllerContextMismatchError
    return resolved, _ref


def _controller_mismatch_result() -> ToolResult:
    payload = {
        "status": "rejected",
        "error": "controller_context_mismatch",
        "message": (
            "The requested controller does not match the controller assigned "
            "to this ticket."
        ),
    }
    return ToolResult(
        content=json.dumps(payload, sort_keys=True),
        structured_content=payload,
        is_error=True,
    )


async def _crucible_mcp_adapter(controller: str) -> CrucibleMCPAdapter:
    """Return the ticket-bound MCP adapter for one Crucible controller."""
    ticket_id = _ticket_id or os.environ.get("TICKET_ID", "")
    if not ticket_id:
        raise RuntimeError("Ticket context is required for Crucible MCP access")
    trusted_controller = await _trusted_ticket_controller(ticket_id)
    controller = controller.strip()
    if controller != trusted_controller:
        raise _ControllerContextMismatchError
    adapter = _crucible_mcp.get(controller)
    if adapter is None:
        adapter = CrucibleMCPAdapter.from_config(
            controller=controller,
            ticket_id=ticket_id,
            agent_id="infra-agent",
        )
        _crucible_mcp[controller] = adapter
    return adapter


class _SSHContextRequiredError(RuntimeError):
    """Raised when an SSH tool has no ticket identity to initialize from."""


class _SSHTicketContextMismatchError(ValueError):
    """Raised when a tool attempts to bind SSH to a different ticket."""


def _ssh_context_required_result() -> ToolResult:
    payload = {
        "status": "precondition_required",
        "error": "ssh_context_required",
        "required_action": "set_ssh_context",
        "retryable": True,
        "message": (
            "SSH context is unavailable because no ticket ID is configured. "
            "Call set_ssh_context with the ticket ID, then retry this tool."
        ),
    }
    return ToolResult(
        content=json.dumps(payload, sort_keys=True),
        structured_content=payload,
        is_error=True,
    )


async def _initialize_ssh_context(ticket_id: str) -> tuple[SSHExecutor, bool]:
    """Initialize the process SSH executor once for its owning ticket."""
    global _ssh, _ssh_has_key, _ticket_id

    ticket_id = ticket_id.strip()
    if not ticket_id:
        raise _SSHContextRequiredError

    async with _ssh_context_lock:
        if _ssh is not None:
            if _ticket_id != ticket_id:
                raise _SSHTicketContextMismatchError(
                    "SSH context is already bound to another ticket"
                )
            return _ssh, _ssh_has_key

        expected_ticket_id = os.environ.get("TICKET_ID", "").strip()
        if expected_ticket_id and ticket_id != expected_ticket_id:
            raise _SSHTicketContextMismatchError(
                "SSH context ticket does not match this MCP session"
            )

        state_store_url = os.environ.get("STATE_STORE_URL", "http://localhost:8090")
        prefetched = _prefetched_ticket if _prefetched_ticket_id == ticket_id else None
        # build_ssh_from_ticket binds the ticket launch trace context while it
        # fetches credentials. Keep that binding inside a child task so it
        # cannot replace the MCP request context for the rest of this call.
        if prefetched is None:
            init = build_ssh_from_ticket(ticket_id, state_store_url)
        else:
            init = build_ssh_from_ticket(ticket_id, state_store_url, ticket=prefetched)
        ssh, ticket = await asyncio.create_task(init)
        fields = ticket.get("custom_fields", {})
        _ssh = ssh
        _ticket_id = ticket_id
        _ssh_has_key = fields.get("ssh_key_path") is not None
        return ssh, _ssh_has_key


async def _ensure_ssh_context() -> SSHExecutor:
    """Lazily initialize SSH from the ticket identity supplied to this server."""
    if _ssh is not None:
        return _ssh

    ticket_id = _ticket_id or os.environ.get("TICKET_ID", "")
    if not ticket_id:
        raise _SSHContextRequiredError

    ssh, _ = await _initialize_ssh_context(ticket_id)
    return ssh


def _requires_ssh_context(tool: Any) -> Any:
    """Preflight SSH-dependent tools without leaking an uninitialized error."""

    @wraps(tool)
    async def wrapped(*args: Any, **kwargs: Any) -> str | ToolResult:
        try:
            await _ensure_ssh_context()
        except _SSHContextRequiredError:
            return _ssh_context_required_result()

        signature = inspect.signature(tool)
        bound = signature.bind_partial(*args, **kwargs)
        host_argument_names = {
            "host",
            "target_host",
            "hosts",
            "server_ssh_host",
            "client_ssh_host",
            "controller",
        }
        has_host_target = any(
            name in bound.arguments
            and (
                isinstance(bound.arguments[name], str)
                or (
                    name == "hosts"
                    and isinstance(bound.arguments[name], list)
                    and any(isinstance(item, str) for item in bound.arguments[name])
                )
            )
            for name in host_argument_names
        )
        if not has_host_target:
            return await tool(*args, **kwargs)

        ticket_id = _ticket_id or os.environ.get("TICKET_ID", "")
        if not ticket_id:
            return await tool(*args, **kwargs)
        ticket = await _assert_ticket_active(ticket_id)
        if ticket.get("status") == "rejected":
            return json.dumps(ticket)
        fields = ticket.get("custom_fields")
        if not isinstance(fields, dict):
            fields = {}

        bindings = fields.get("host_bindings", {})
        allowed_arguments = {
            "host": None,
            "target_host": None,
            "hosts": None,
            "controller": "controller",
            "server_ssh_host": "server",
            "client_ssh_host": "client",
        }
        from providers.host_identity import is_host_ref

        resolved_to_ref: dict[str, str] = {}
        for argument, role in allowed_arguments.items():
            if argument not in bound.arguments:
                continue
            value = bound.arguments[argument]
            values = (
                value if argument == "hosts" and isinstance(value, list) else [value]
            )
            resolved_values: list[Any] = []
            for candidate in values:
                if not isinstance(candidate, str) or not candidate.strip():
                    resolved_values.append(candidate)
                    continue
                canonical, error, ref = _resolve_infra_host_argument(
                    ticket,
                    candidate,
                    argument=argument,
                    role=role,
                    crucible_controller=tool.__name__
                    in {"crucible_service_probe", "crucible_service_logs"},
                )
                if (
                    error
                    and argument == "controller"
                    and tool.__name__
                    in {"crucible_service_probe", "crucible_service_logs"}
                ):
                    canonical = _legacy_validated_controller_for_diagnostics(
                        ticket, candidate, tool_name=tool.__name__
                    )
                    if canonical is not None:
                        error = None
                        ref = None
                if error or canonical is None:
                    return json.dumps(
                        {
                            "status": "rejected",
                            "reason_code": (
                                "ambiguous_host_reference_syntax"
                                if argument != "controller" and is_host_ref(candidate)
                                else "host_identity_unresolved"
                            ),
                            "message": error or "Host identity could not be resolved.",
                        }
                    )
                if ref is not None:
                    resolved_to_ref[canonical.casefold()] = f"host_ref:{ref}"
                elif isinstance(bindings, dict):
                    for binding_ref, binding in bindings.items():
                        if isinstance(binding, dict) and canonical.casefold() in {
                            str(binding.get("host") or "").casefold(),
                            str(binding.get("ssh_host") or "").casefold(),
                        }:
                            resolved_to_ref[canonical.casefold()] = (
                                f"host_ref:{binding_ref}"
                            )
                            break
                resolved_values.append(canonical)
            bound.arguments[argument] = (
                resolved_values
                if argument == "hosts" and isinstance(value, list)
                else resolved_values[0]
            )

        if tool.__name__ == "verify_ssh_path":
            from agents.tool_ownership import selected_harness_from_ticket

            directives = fields.get("directives", {})
            endpoint_type = (
                directives.get("endpoint_type")
                if isinstance(directives, dict)
                else None
            )
            crucible_remotehosts = selected_harness_from_ticket(
                ticket
            ) == "crucible" and endpoint_type in {None, "remotehosts"}
            controllers = (
                {
                    str(host).casefold()
                    for binding in bindings.values()
                    if isinstance(binding, dict)
                    and "controller"
                    in {str(role).casefold() for role in binding.get("roles", [])}
                    for host in (binding.get("host"), binding.get("ssh_host"))
                    if isinstance(host, str) and host
                }
                if isinstance(bindings, dict)
                else set()
            )
            source = str(bound.arguments.get("host", "")).casefold()
            target = str(bound.arguments.get("target_host", "")).casefold()
            endpoint_hosts = (
                {
                    str(binding.get("host") or "").casefold()
                    for ref, binding in bindings.items()
                    if isinstance(bindings, dict)
                    and isinstance(binding, dict)
                    and ref
                    and "controller"
                    not in {str(role).casefold() for role in binding.get("roles", [])}
                }
                | {
                    str(binding.get("ssh_host") or "").casefold()
                    for ref, binding in bindings.items()
                    if isinstance(bindings, dict)
                    and isinstance(binding, dict)
                    and ref
                    and binding.get("ssh_host")
                    and "controller"
                    not in {str(role).casefold() for role in binding.get("roles", [])}
                }
                if isinstance(bindings, dict)
                else set()
            )
            if (
                crucible_remotehosts
                and source in controllers
                and target in endpoint_hosts
            ):
                return json.dumps(
                    {
                        "status": "rejected",
                        "reason_code": "controller_endpoint_ssh_owned_by_crucible",
                        "message": (
                            "Crucible owns controller-to-endpoint SSH for remotehosts. "
                            "Use Crucible's validated run workflow; agentic-perf "
                            "does not run SSH commands from the controller."
                        ),
                    }
                )

        result = await tool(*bound.args, **bound.kwargs)
        if not resolved_to_ref or not isinstance(result, str):
            return result
        try:
            payload = json.loads(result)
        except json.JSONDecodeError:
            payload = None
        if payload is None:
            return result

        from providers.host_identity import redact_host_identity_payload

        return json.dumps(redact_host_identity_payload(payload, resolved_to_ref))

    return wrapped


def _get_secrets():
    global _secrets_provider
    if _secrets_provider is None:
        _secrets_provider = _build_secrets()
    return _secrets_provider


def _format_result(result: SSHResult) -> str:
    out: dict[str, Any] = {
        "exit_code": result.exit_code,
        "stdout": result.stdout,
    }
    if result.stderr:
        out["stderr"] = result.stderr
    return json.dumps(out, indent=2)


@mcp.tool()
async def set_ssh_context(ticket_id: str) -> str | ToolResult:
    """Set SSH credentials from a ticket's custom_fields; safe to call repeatedly.

    SSH tools initialize this context automatically when the ticket ID is
    available. This explicit operation remains available when that identity is
    missing. Credentials never appear in tool inputs or results.
    """
    ticket_id = ticket_id.strip()
    expected_ticket_id = os.environ.get("TICKET_ID", "").strip()
    if expected_ticket_id and ticket_id != expected_ticket_id:
        payload = {
            "status": "rejected",
            "error": "ticket_context_mismatch",
        }
        return ToolResult(
            content=json.dumps(payload, sort_keys=True),
            structured_content=payload,
            is_error=True,
        )
    try:
        ssh, has_key = await _initialize_ssh_context(ticket_id)
    except _SSHContextRequiredError:
        return _ssh_context_required_result()
    except _SSHTicketContextMismatchError:
        payload = {
            "status": "rejected",
            "error": "ticket_context_mismatch",
        }
        return ToolResult(
            content=json.dumps(payload, sort_keys=True),
            structured_content=payload,
            is_error=True,
        )
    return json.dumps(
        {
            "status": "ok",
            "ssh_user": ssh.user,
            "has_key": has_key,
        }
    )


@mcp.tool()
@_requires_ssh_context
async def check_host(host: str) -> str:
    """Test SSH connectivity and gather system info (OS, CPU, RAM, hostname)."""
    ssh = _get_ssh()

    result = await ssh.run(host, "echo SSH_OK", timeout=15)
    if result.exit_code != 0:
        return json.dumps(
            {
                "reachable": False,
                "error": result.stderr or result.stdout,
            }
        )

    info_cmd = (
        "hostname -f 2>/dev/null || hostname; "
        "cat /etc/os-release 2>/dev/null | grep -E '^(NAME|VERSION)=' | head -2; "
        "nproc; "
        "grep MemTotal /proc/meminfo 2>/dev/null | awk '{printf \"%.0f\\n\", $2/1024/1024}'"
    )
    info = await ssh.run(host, info_cmd, timeout=15)
    return json.dumps(
        {
            "reachable": True,
            "host": host,
            "system_info": info.stdout.strip(),
            "exit_code": info.exit_code,
        },
        indent=2,
    )


@mcp.tool()
@_requires_ssh_context
async def write_remote_file(host: str, remote_path: str, content: str) -> str:
    """Write content to a file on a remote host. Creates parent directories."""
    ssh = _get_ssh()

    parent_dir = shlex.quote(str(PurePosixPath(remote_path).parent))
    mkdir_result = await ssh.run(host, f"mkdir -p {parent_dir}", timeout=15)
    if mkdir_result.exit_code != 0:
        return json.dumps(
            {
                "success": False,
                "error": f"mkdir failed: {mkdir_result.stderr}",
            }
        )

    ticket_id = os.environ.get("TICKET_ID", "")
    if ticket_id:
        staging = AuditedFilesystem(
            RootedPath(tempfile.gettempdir(), "workspace", logical_prefix="transport"),
            ticket_id=ticket_id,
            emit=durable_filesystem_emitter(),
            critical=True,
        )
        name = f"agentic-perf-{ticket_id}-{os.urandom(8).hex()}.tmp"
        local_path = str(staging.write(name, content))
    else:
        staging = AuditedFilesystem.system(Path(tempfile.gettempdir()))
        name = f"agentic-perf-{os.urandom(8).hex()}.tmp"
        local_path = str(staging.write(name, content))

    try:
        scp_result = await ssh.copy_to(host, local_path, remote_path, mutating=True)
    finally:
        staging.unlink(name, missing_ok=True)

    return json.dumps(
        {
            "success": scp_result.exit_code == 0,
            "remote_path": remote_path,
            "bytes_written": len(content),
            "error": scp_result.stderr if scp_result.exit_code != 0 else None,
        }
    )


@mcp.tool()
@_requires_ssh_context
async def read_remote_file(host: str, remote_path: str, max_bytes: int = 10000) -> str:
    """Read a file from a remote host. Truncates to max_bytes."""
    ssh = _get_ssh()
    result = await ssh.run(
        host, f"head -c {max_bytes} {shlex.quote(remote_path)}", timeout=30
    )
    return _format_result(result)


@mcp.tool()
async def list_controller_userenvs(controller: str) -> str | ToolResult:
    """List userenvs from a controller's Crucible MCP server."""
    controller_ref: str | None = None
    try:
        controller, controller_ref = await _resolve_crucible_controller_argument(
            controller
        )
        adapter = await _crucible_mcp_adapter(controller)
    except _ControllerContextMismatchError:
        return _controller_mismatch_result()
    except Exception as exc:
        return _infra_failure_result("controller_resolution_failed", str(exc))
    try:
        result = await adapter.list_userenvs()
    except Exception as exc:
        probe = None
        probe_error = None
        try:
            await _ensure_ssh_context()
            (
                _probe_adapter,
                probe_client,
                token,
                scheme,
                health_host,
                port,
                trust,
            ) = await _crucible_service_context(controller)
            probe = await probe_client.probe(
                controller,
                health_host=health_host,
                port=port,
                token=token,
                scheme=scheme,
                trust=trust,
            )
        except Exception as probe_exc:
            probe_error = type(probe_exc).__name__
        ticket_id = _ticket_id or os.environ.get("TICKET_ID", "")
        message = get_shared_redactor().redact_string(ticket_id or "unknown", str(exc))
        payload = {
            "status": "failed",
            "reason_code": "controller_mcp_unavailable",
            "controller": f"host_ref:{controller_ref}"
            if controller_ref
            else controller,
            "message": message,
            "classification": (
                probe.get("classification") if probe else "probe_unavailable"
            ),
            "service_probe": probe,
            "probe_error": probe_error,
        }
        if controller_ref:
            from providers.host_identity import redact_host_identity_payload

            payload = redact_host_identity_payload(
                payload, {controller.casefold(): f"host_ref:{controller_ref}"}
            )
        return ToolResult(
            content=json.dumps(payload, sort_keys=True),
            structured_content=payload,
            is_error=True,
        )
    payload = {
        "controller": f"host_ref:{controller_ref}" if controller_ref else controller,
        "source": "crucible_mcp",
        **result,
    }
    if controller_ref:
        from providers.host_identity import redact_host_identity_payload

        payload = redact_host_identity_payload(
            payload, {controller.casefold(): f"host_ref:{controller_ref}"}
        )
    return json.dumps(payload, indent=2)


async def _crucible_service_token() -> str | None:
    try:
        provider = _secrets_provider or _build_secrets()
        token = await provider.get_secret("crucible-mcp/token")
    except Exception:
        return None
    return token if isinstance(token, str) and token.strip() else None


def _infra_failure_result(reason_code: str, message: str) -> ToolResult:
    ticket_id = _ticket_id or os.environ.get("TICKET_ID", "")
    safe = get_shared_redactor().redact_string(ticket_id or "unknown", message)
    payload = {
        "status": "failed",
        "reason_code": reason_code,
        "message": safe,
    }
    return ToolResult(
        content=json.dumps(payload, sort_keys=True),
        structured_content=payload,
        is_error=True,
    )


def _crucible_service_probe_for(controller: str) -> CrucibleServiceProbe:
    return CrucibleServiceProbe(
        _get_ssh(),
        ticket_id=_ticket_id or os.environ.get("TICKET_ID"),
    )


async def _crucible_service_context(controller: str):
    adapter = await _crucible_mcp_adapter(controller)
    parsed = urlparse(adapter.endpoint())
    token = await adapter.bearer_token()
    probe = _crucible_service_probe_for(controller)
    scheme = parsed.scheme or "http"
    default_port = 443 if scheme == "https" else 80
    return (
        adapter,
        probe,
        token,
        scheme,
        parsed.hostname or controller,
        parsed.port or default_port,
        adapter.trust(),
    )


@mcp.tool()
@_requires_ssh_context
async def crucible_service_probe(controller: str) -> str | ToolResult:
    """Independently probe a controller's Crucible MCP service."""
    try:
        trusted = await _trusted_ticket_controller(
            _ticket_id or os.environ.get("TICKET_ID", "")
        )
    except Exception as exc:
        return _infra_failure_result("controller_resolution_failed", str(exc))
    if controller.lower().strip("[]") != trusted.lower().strip("[]"):
        return _controller_mismatch_result()
    try:
        (
            _adapter,
            probe,
            token,
            scheme,
            health_host,
            port,
            trust,
        ) = await _crucible_service_context(controller)
        result = await probe.probe(
            controller,
            health_host=health_host,
            port=port,
            token=token,
            scheme=scheme,
            trust=trust,
        )
    except _ControllerContextMismatchError:
        return _controller_mismatch_result()
    except Exception as exc:
        return _infra_failure_result("service_probe_failed", str(exc))
    return json.dumps(result, sort_keys=True)


@mcp.tool()
@_requires_ssh_context
async def crucible_service_logs(controller: str, lines: int = 200) -> str | ToolResult:
    """Retrieve bounded Crucible MCP service logs from a controller."""
    try:
        trusted = await _trusted_ticket_controller(
            _ticket_id or os.environ.get("TICKET_ID", "")
        )
    except Exception as exc:
        return _infra_failure_result("controller_resolution_failed", str(exc))
    if controller.lower().strip("[]") != trusted.lower().strip("[]"):
        return _controller_mismatch_result()
    try:
        (
            _adapter,
            probe,
            token,
            _scheme,
            _health_host,
            _port,
            _trust,
        ) = await _crucible_service_context(controller)
        result = await probe.logs(controller, lines=lines, token=token)
    except _ControllerContextMismatchError:
        return _controller_mismatch_result()
    except Exception as exc:
        return _infra_failure_result("service_logs_failed", str(exc))
    return json.dumps(result, sort_keys=True)


@mcp.tool()
@_requires_ssh_context
async def read_remote_dir(host: str, remote_path: str, max_mb: int = 100) -> str:
    """Copy a remote directory to a local temp directory.

    Returns the local path for the agent to read files from directly.
    Use for multi-file data like crucible tool-data directories.
    """
    ssh = _get_ssh()
    ticket_id = os.environ.get("TICKET_ID", "")
    if ticket_id:
        # A remote read still creates a local recursive tree.  Own its root
        # through the ticket filesystem boundary so the transfer is traceable
        # instead of leaving an uncorrelated /tmp directory behind.
        filesystem = AuditedFilesystem(
            RootedPath(tempfile.gettempdir(), "workspace", logical_prefix="transport"),
            ticket_id=ticket_id,
            emit=durable_filesystem_emitter(),
            critical=True,
        )
        local_dir = str(filesystem.mkdir(f"remote-dir-{os.urandom(8).hex()}"))
    else:
        # Direct server invocation is a documented no-ticket compatibility
        # mode; ticket-owned MCP connections always set TICKET_ID.
        filesystem = AuditedFilesystem.system(Path(tempfile.gettempdir()))
        local_dir = str(filesystem.temporary_directory(prefix="remote-dir-"))
    result = await ssh.copy_from(host, remote_path, local_dir)
    if result.exit_code != 0:
        return json.dumps(
            {
                "success": False,
                "error": result.stderr or result.stdout,
            }
        )
    return json.dumps({"success": True, "local_path": local_dir})


def _parse_ethtool_output(stdout: str, mode: str) -> dict[str, Any]:
    """Parse ethtool output (either native JSON or text format) into structured dict."""
    try:
        parsed = json.loads(stdout)
        if isinstance(parsed, dict):
            return parsed
        if isinstance(parsed, list):
            # ethtool emits a one-element list for native JSON output.  Keep
            # this tolerant of versions that emit multiple records by
            # merging their object members before applying key filters.
            merged: dict[str, Any] = {}
            for item in parsed:
                if isinstance(item, dict):
                    merged.update(item)
            return merged
    except Exception:
        pass

    data: dict[str, Any] = {}
    for line in stdout.splitlines():
        line = line.strip()
        if (
            not line
            or line.startswith("NIC statistics:")
            or line.startswith("Features for")
        ):
            continue
        if ":" in line:
            key, val = line.split(":", 1)
            key = key.strip()
            val = val.strip()
            if mode == "stats":
                try:
                    if "." in val:
                        data[key] = float(val)
                    else:
                        data[key] = int(val)
                except ValueError:
                    data[key] = val
            elif mode == "features":
                is_on = val.startswith("on")
                is_fixed = "[fixed]" in val
                data[key] = {
                    "active": is_on,
                    "fixed": is_fixed,
                }
            else:
                data[key] = val
    return data


def _filter_ethtool_data(
    data: dict[str, Any],
    mode: str,
    compiled: re.Pattern[str] | None = None,
    active_only: bool = False,
) -> dict[str, Any]:
    """Apply pattern and active_only filters to parsed ethtool data."""
    filtered: dict[str, Any] = {}
    for key, val in data.items():
        if compiled and not compiled.search(key):
            continue
        if mode == "features" and active_only:
            if not isinstance(val, dict):
                continue
            if not val.get("active") or val.get("fixed"):
                continue
        filtered[key] = val
    return filtered


@mcp.tool()
@_requires_ssh_context
async def get_ethtool_info(
    host: str,
    iface: str,
    mode: str = "features",
    pattern: str = "",
    active_only: bool = True,
) -> str:
    """Get ethtool information for a network interface as structured JSON.

    mode='features' returns offload feature flags (ethtool -k / ethtool --json -k),
    mode='stats' returns NIC statistics (ethtool -S / ethtool --json -S), and
    mode='flow_rules' returns RX ntuple flow rules (ethtool -u), preserving
    the original flow-type/action text and each qualifier's label, value, and
    mask alongside the unmodified command output. Partial or unsupported rule
    details remain visible and are marked with ``partial=true``.
    mode='channels' returns current vs maximum channel counts (ethtool -l) and
    mode='coalesce' returns interrupt coalescing state (ethtool -c), so tuning
    can be recorded and verified without shelling out by hand.

    Args:
        host: IP to SSH into
        iface: Network interface name (e.g. eth0)
        mode: 'features', 'stats', 'flow_rules', 'channels', or 'coalesce'
        pattern: Case-insensitive regex to filter feature/stat keys (e.g.
            'rx|tx' returns only keys matching that pattern). Empty = all keys.
        active_only: (features mode only) When True (the default), return
            only non-fixed active features — the subset the agent reasons
            about. Set False to include all feature flags. Ignored in stats
            mode.
    """
    compiled = None
    if pattern:
        if mode not in ("features", "stats"):
            return json.dumps(
                {
                    "success": False,
                    "error": "pattern filtering is supported only in features and stats modes",
                }
            )
        try:
            compiled = re.compile(pattern, re.IGNORECASE)
        except re.error as exc:
            return json.dumps(
                {
                    "success": False,
                    "error": f"Invalid regex {pattern!r}: {exc}",
                }
            )

    ssh = _get_ssh()
    quoted = shlex.quote(iface)
    if mode == "features":
        flag = "-k"
    elif mode == "stats":
        flag = "-S"
    elif mode == "flow_rules":
        flag = "-u"
    elif mode == "channels":
        flag = "-l"
    elif mode == "coalesce":
        flag = "-c"
    else:
        return json.dumps(
            {
                "success": False,
                "error": (
                    f"Unknown mode {mode!r}. Use 'features', 'stats', "
                    "'flow_rules', 'channels', or 'coalesce'."
                ),
            }
        )

    if mode in ("flow_rules", "channels", "coalesce"):
        result = await ssh.run(host, f"ethtool {flag} {quoted}", timeout=30)
    else:
        # Try native JSON output first
        result = await ssh.run(host, f"ethtool --json {flag} {quoted}", timeout=30)
        if result.exit_code != 0 or not result.stdout.strip().startswith(("{", "[")):
            # Fallback to standard ethtool
            result = await ssh.run(host, f"ethtool {flag} {quoted}", timeout=30)

    if result.exit_code != 0:
        return _format_result(result)

    try:
        if mode == "flow_rules":
            parsed_data = {"rules": parse_ethtool_flow_rules(result.stdout)}
        elif mode == "channels":
            parsed_data = parse_ethtool_channels(result.stdout)
        elif mode == "coalesce":
            parsed_data = parse_ethtool_coalesce(result.stdout)
        else:
            parsed_data = _parse_ethtool_output(result.stdout, mode)
    except ValueError as exc:
        return json.dumps(
            {
                "host": host,
                "iface": iface,
                "mode": mode,
                "exit_code": result.exit_code,
                "success": False,
                "error": str(exc),
                "stdout": result.stdout,
            },
            indent=2,
        )
    if mode == "flow_rules":
        for rule in parsed_data["rules"]:
            rule["partial"] = bool(rule.get("partial")) or not flow_rule_is_verifiable(
                rule
            )
    if mode in ("flow_rules", "channels", "coalesce"):
        filtered_data = parsed_data
    else:
        filtered_data = _filter_ethtool_data(
            parsed_data, mode, compiled=compiled, active_only=active_only
        )

    response: dict[str, Any] = {
        "host": host,
        "iface": iface,
        "mode": mode,
        "exit_code": result.exit_code,
        "data": filtered_data,
    }
    if mode == "flow_rules":
        response["rule_count"] = len(filtered_data["rules"])
        response["partial"] = any(
            not flow_rule_is_verifiable(rule) for rule in filtered_data["rules"]
        )
    # stdout is useful for backwards-compatible unfiltered responses, but it
    # defeats the purpose of server-side filtering by retaining the complete
    # raw dump in the tool result.  Keep it only when no filter was requested.
    if not pattern and not (active_only and mode == "features"):
        response["stdout"] = result.stdout
    if pattern:
        response["pattern"] = pattern
        response["total_keys"] = len(parsed_data)
        response["matched_keys"] = len(filtered_data)
    if active_only and mode == "features":
        response["active_only"] = True

    return json.dumps(response, indent=2)


@mcp.tool()
@_requires_ssh_context
async def get_sysctl_values(host: str, params: list[str]) -> str:
    """Read sysctl parameter values from a remote host as structured JSON.

    Pass a list of sysctl key names
    (e.g. ['net.core.rmem_max', 'net.ipv4.tcp_wmem']).
    """
    ssh = _get_ssh()
    _PARAM_RE = re.compile(r"^[a-zA-Z0-9._/-]+$")
    for p in params:
        if not _PARAM_RE.match(p):
            return json.dumps(
                {
                    "success": False,
                    "error": f"Invalid sysctl key {p!r}: must match [a-zA-Z0-9._/-]+",
                }
            )
    cmd = "sysctl " + " ".join(shlex.quote(p) for p in params)
    result = await ssh.run(host, cmd, timeout=30)
    if result.exit_code != 0 and not result.stdout.strip():
        return _format_result(result)

    values = {}
    for line in result.stdout.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            values[k.strip()] = v.strip()

    return json.dumps(
        {
            "host": host,
            "exit_code": result.exit_code,
            "values": values,
            "stdout": result.stdout,
        },
        indent=2,
    )


@mcp.tool()
@_requires_ssh_context
async def get_hardware_topology(
    host: str,
    iface: str | None = None,
    socket: int | None = None,
) -> str:
    """Discover comprehensive hardware topology for a host.

    Discovers:
    - CPU / Cache / CCD topology: L3 cache domains, cores, thread counts, total CPUs
    - SMT Thread Siblings: exact SMT sibling CPU lists for all cores (e.g. {"0": [0, 384], ...})
    - NUMA node mapping: per-node CPU lists and NUMA node assignment
    - NIC / PCI locality: NUMA node and PCI information if `iface` is specified.

    Returns structured hardware topology JSON.
    """
    ssh = _get_ssh()
    result = await discover_cache_topology(ssh, host, socket=socket)

    if iface:
        quoted = shlex.quote(iface)
        node_res = await ssh.run(
            host, f"cat /sys/class/net/{quoted}/device/numa_node", timeout=15
        )
        pci_res = await ssh.run(
            host, f"readlink -f /sys/class/net/{quoted}/device", timeout=15
        )
        nic_numa = node_res.stdout.strip() if node_res.exit_code == 0 else "unknown"
        pci_path = pci_res.stdout.strip() if pci_res.exit_code == 0 else ""
        pci_addr = os.path.basename(pci_path) if pci_path else ""

        try:
            nic_numa_int = int(nic_numa)
        except ValueError:
            nic_numa_int = nic_numa

        result["nic"] = {
            "iface": iface,
            "numa_node": nic_numa,
            "numa_node_int": nic_numa_int,
            "pci_address": pci_addr,
        }

    return json.dumps(result, indent=2)


@mcp.tool()
@_requires_ssh_context
async def get_cache_topology(
    host: str,
    socket: int | None = None,
) -> str:
    """Discover CPU cache / CCD (Core Complex Die) topology for a host.

    Discovers L3 cache domains (or LLC) and which CPUs belong to each CCD/cache slice.
    Supports filtering by socket.

    Returns structured CCD map and cache domain details:
      {
        "host": host,
        "socket": socket,
        "ccds": {"0": [192, 193, ...], "1": [208, 209, ...]},
        "domains": [
          {
            "ccd_id": 0,
            "cache_id": 0,
            "socket_id": 1,
            "numa_node": 1,
            "cpus": [192, 193, ...],
            "cpu_list": "192-207,576-591",
            "core_count": 16,
            "thread_count": 32,
            "size": "32M",
            ...
          }
        ],
        "total_ccds": 24,
        "total_cpus": 768,
        "source": "sysfs"
      }
    """
    ssh = _get_ssh()
    result = await discover_cache_topology(ssh, host, socket=socket)
    return json.dumps(result, indent=2)


def _verify_ssh_preflight(tool: Any) -> Any:
    """Reject unsafe ticket/context combinations before SSH initialization."""

    @wraps(tool)
    async def wrapped(*args: Any, **kwargs: Any) -> Any:
        global _prefetched_ticket, _prefetched_ticket_id
        host = kwargs.get("host", args[0] if args else "")
        target_host = kwargs.get("target_host", args[1] if len(args) > 1 else "")
        expected_ticket_id = os.environ.get("TICKET_ID", "").strip()
        bound_ticket_id = (_ticket_id or "").strip()
        if (
            bound_ticket_id
            and expected_ticket_id
            and bound_ticket_id != expected_ticket_id
        ):
            return json.dumps(
                {
                    "status": "rejected",
                    "reason_code": "ticket_context_mismatch",
                    "reachable": False,
                    "from": host,
                    "to": target_host,
                    "message": (
                        "The SSH context is bound to a different ticket than "
                        "this MCP session."
                    ),
                }
            )
        if os.environ.get("AGENT_NAME") != "benchmark-agent":
            return await tool(*args, **kwargs)
        ticket_id = bound_ticket_id or expected_ticket_id
        if not ticket_id:
            return await tool(*args, **kwargs)
        ticket = await fetch_ticket(
            ticket_id, os.environ.get("STATE_STORE_URL", "http://localhost:8090")
        )
        harness = (
            selected_harness_from_ticket(ticket, default_harness=DEFAULT_HARNESS)
            .strip()
            .lower()
        )
        if harness == "crucible":
            return json.dumps(
                {
                    "status": "rejected",
                    "reason_code": "crucible_owns_controller_ssh",
                    "reachable": False,
                    "from": host,
                    "to": target_host,
                    "message": (
                        "Crucible owns controller-to-endpoint SSH identity and "
                        "trust. Use the supported Crucible CLI over an "
                        "authenticated controller login instead of a "
                        "benchmark-agent SSH verification path."
                    ),
                }
            )
        _prefetched_ticket = ticket
        _prefetched_ticket_id = ticket_id
        try:
            return await tool(*args, **kwargs)
        finally:
            _prefetched_ticket = None
            _prefetched_ticket_id = None

    return wrapped


@mcp.tool()
@_verify_ssh_preflight
@_requires_ssh_context
async def verify_ssh_path(host: str, target_host: str) -> str:
    """Verify SSH reachability from one host to another.

    For non-Crucible harnesses, use this to validate a host-to-host SSH path.
    Crucible benchmark tickets must use Crucible-owned controller-to-endpoint
    operations instead.
    """
    ssh = _get_ssh()
    cmd = (
        f"ssh -o ConnectTimeout=5 -o BatchMode=yes "
        f"-o StrictHostKeyChecking=accept-new "
        f"{shlex.quote(target_host)} hostname"
    )
    result = await ssh.run(host, cmd, timeout=20)
    reachable = result.exit_code == 0
    out: dict[str, Any] = {
        "reachable": reachable,
        "from": host,
        "to": target_host,
    }
    if reachable:
        out["hostname"] = result.stdout.strip()
    return json.dumps(out)


@mcp.tool()
@_requires_ssh_context
async def list_interfaces(host: str) -> str:
    """List network interfaces that are UP with their assigned IP addresses."""
    ssh = _get_ssh()
    result = await ssh.run(host, "ip -br addr show", timeout=15)
    if result.exit_code != 0:
        return _format_result(result)

    interfaces = []
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        iface = parts[0]
        state = parts[1]
        if state != "UP":
            continue
        addresses = parts[2:] if len(parts) > 2 else []
        interfaces.append({"iface": iface, "state": state, "addresses": addresses})

    return json.dumps(interfaces)


_IFACE_SCRIPT = (
    "import json,os,subprocess\n"
    "net='/sys/class/net'\n"
    "result=[]\n"
    "for iface in sorted(os.listdir(net)):\n"
    " if iface=='lo':continue\n"
    " d={'name':iface}\n"
    " def rd(p,dfl=None,iface=iface):\n"
    "  try:return open(f'{net}/{iface}/{p}').read().strip()\n"
    "  except:return dfl\n"
    " d['link']=rd('operstate','unknown')\n"
    " try:d['speed_mbps']=int(rd('speed','-1'))\n"
    " except:d['speed_mbps']=-1\n"
    " try:d['mtu']=int(rd('mtu','-1'))\n"
    " except:d['mtu']=-1\n"
    " try:d['numa_node']=int(rd('device/numa_node','-1'))\n"
    " except:d['numa_node']=-1\n"
    " d['mac']=rd('address','')\n"
    " result.append(d)\n"
    "proc=subprocess.run(['ip','-j','addr','show'],capture_output=True,text=True)\n"
    "addrs={a['ifname']:a for a in json.loads(proc.stdout or '[]')}\n"
    "for d in result:\n"
    " ai=addrs.get(d['name'],{}).get('addr_info',[])\n"
    " d['ipv4']=[x['local']+'/'+str(x['prefixlen']) for x in ai if x.get('family')=='inet']\n"
    " d['ipv6']=[x['local']+'/'+str(x['prefixlen']) for x in ai"
    " if x.get('family')=='inet6' and not x.get('local','').startswith('fe80')]\n"
    " d['ipv6_link_local']=[x['local']+'/'+str(x['prefixlen']) for x in ai"
    " if x.get('family')=='inet6' and x.get('local','').startswith('fe80')]\n"
    "print(json.dumps(result))"
)


def _apply_iface_filters(
    interfaces: list[dict[str, Any]],
    name_regex: str,
    link: str,
    min_speed_gbps: float,
    max_speed_gbps: float,
    min_mtu: int,
    max_mtu: int,
    ipv4: str,
    ipv6: str,
    numa_node: int,
) -> list[dict[str, Any]]:
    out = []
    for iface in interfaces:
        if name_regex and not re.search(name_regex, iface["name"]):
            continue
        if link and iface["link"].lower() != link.lower():
            continue
        spd = iface["speed_mbps"]
        if min_speed_gbps > 0:
            if spd < 0 or spd < min_speed_gbps * 1000:
                continue
        if max_speed_gbps > 0:
            if spd < 0 or spd > max_speed_gbps * 1000:
                continue
        if min_mtu > 0 and iface["mtu"] < min_mtu:
            continue
        if max_mtu > 0 and iface["mtu"] > max_mtu:
            continue
        if ipv4:
            addrs = iface.get("ipv4", [])
            if ipv4 == "present" and not addrs:
                continue
            if ipv4 == "absent" and addrs:
                continue
            if ipv4 not in ("present", "absent"):
                if not any(re.search(ipv4, a) for a in addrs):
                    continue
        if ipv6:
            addrs = iface.get("ipv6", [])
            if ipv6 == "present" and not addrs:
                continue
            if ipv6 == "absent" and addrs:
                continue
            if ipv6 not in ("present", "absent"):
                if not any(re.search(ipv6, a) for a in addrs):
                    continue
        # -2 sentinel means no filter; -1 is a valid numa_node value
        if numa_node != -2 and iface["numa_node"] != numa_node:
            continue
        iface["speed_gbps"] = round(spd / 1000, 3) if spd >= 0 else -1
        out.append(iface)
    return out


@mcp.tool()
@_requires_ssh_context
async def get_interface_inventory(
    host: str,
    name_regex: str = "",
    link: str = "",
    min_speed_gbps: float = 0,
    max_speed_gbps: float = 0,
    min_mtu: int = 0,
    max_mtu: int = 0,
    ipv4: str = "",
    ipv6: str = "",
    numa_node: int = -2,
) -> str:
    """Get a comprehensive inventory of network interfaces on a remote host.

    Returns per-interface: name, link state, speed (Mbps and Gbps), MTU,
    NUMA node, MAC, IPv4 addresses, IPv6 addresses (global and link-local).

    All data is collected in a single SSH call. Optional server-side filters
    let the caller narrow results without multiple round-trips:

      name_regex        — regex matched against interface name
      link              — "up" or "down"
      min/max_speed_gbps — speed range in Gbps (0 = no limit)
      min/max_mtu       — MTU range (0 = no limit)
      ipv4              — "present", "absent", or regex against address strings
      ipv6              — same for non-link-local IPv6
      numa_node         — exact NUMA node match (-2 = no filter)

    Example — find all UP 400G interfaces on NUMA node 1:
      get_interface_inventory(host, link="up", min_speed_gbps=400,
                              max_speed_gbps=400, numa_node=1)
    """
    ssh = _get_ssh()
    cmd = f"python3 -c {shlex.quote(_IFACE_SCRIPT)}"
    result = await ssh.run(host, cmd, timeout=20)
    if result.exit_code != 0:
        return json.dumps({"error": result.stderr or result.stdout, "host": host})
    try:
        interfaces = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        return json.dumps({"error": f"parse error: {exc}", "host": host})

    filters_applied: dict[str, Any] = {}
    if name_regex:
        filters_applied["name_regex"] = name_regex
    if link:
        filters_applied["link"] = link
    if min_speed_gbps:
        filters_applied["min_speed_gbps"] = min_speed_gbps
    if max_speed_gbps:
        filters_applied["max_speed_gbps"] = max_speed_gbps
    if min_mtu:
        filters_applied["min_mtu"] = min_mtu
    if max_mtu:
        filters_applied["max_mtu"] = max_mtu
    if ipv4:
        filters_applied["ipv4"] = ipv4
    if ipv6:
        filters_applied["ipv6"] = ipv6
    if numa_node != -2:
        filters_applied["numa_node"] = numa_node

    filtered = _apply_iface_filters(
        interfaces,
        name_regex,
        link,
        min_speed_gbps,
        max_speed_gbps,
        min_mtu,
        max_mtu,
        ipv4,
        ipv6,
        numa_node,
    )
    # Ensure speed_gbps on unfiltered items too
    for iface in filtered:
        if "speed_gbps" not in iface:
            spd = iface["speed_mbps"]
            iface["speed_gbps"] = round(spd / 1000, 3) if spd >= 0 else -1

    return json.dumps(
        {
            "host": host,
            "interfaces": filtered,
            "count": len(filtered),
            "filters_applied": filters_applied,
        }
    )


@mcp.tool()
@_requires_ssh_context
async def deploy_secret(host: str, secret_path: str, remote_path: str) -> str:
    """Deploy a secret file to a remote host.

    Resolves the secret locally via the secrets provider, then SCPs it.
    The LLM never sees the secret content — only the logical path.
    """
    ssh = _get_ssh()
    sp = _get_secrets()

    async with sp.secret_file(secret_path) as local_path:
        if local_path is None:
            return json.dumps(
                {
                    "success": False,
                    "error": f"Secret not found: {secret_path}",
                }
            )

        parent_dir = shlex.quote(str(PurePosixPath(remote_path).parent))
        mkdir_result = await ssh.run(host, f"mkdir -p {parent_dir}", timeout=15)
        if mkdir_result.exit_code != 0:
            return json.dumps(
                {
                    "success": False,
                    "error": f"mkdir failed: {mkdir_result.stderr}",
                }
            )

        result = await ssh.copy_to(host, str(local_path), remote_path, mutating=True)
        return json.dumps(
            {
                "success": result.exit_code == 0,
                "secret_path": secret_path,
                "remote_path": remote_path,
                "error": result.stderr if result.exit_code != 0 else None,
            }
        )


@mcp.tool()
@_requires_ssh_context
async def transfer_file(
    host: str,
    local_path: str,
    remote_path: str,
    direction: str = "push",
) -> str:
    """Transfer a file to or from a remote host via SCP.

    direction: "push" (local→remote) or "pull" (remote→local).
    """
    ssh = _get_ssh()

    if direction == "push":
        result = await ssh.copy_to(host, local_path, remote_path, mutating=True)
    elif direction == "pull":
        result = await ssh.copy_from(host, remote_path, local_path)
    else:
        return json.dumps(
            {"success": False, "error": f"Unknown direction: {direction}"}
        )

    return json.dumps(
        {
            "success": result.exit_code == 0,
            "direction": direction,
            "local_path": local_path,
            "remote_path": remote_path,
            "error": result.stderr if result.exit_code != 0 else None,
        }
    )


@mcp.tool()
@_requires_ssh_context
async def check_hosts(hosts: list[str]) -> str:
    """Test SSH connectivity and gather system info for multiple hosts at once.

    Accepts a list of IPs or hostnames and checks them all concurrently.
    Use this instead of calling check_host repeatedly — it saves iterations.
    """
    ssh = _get_ssh()

    async def _check_one(host: str) -> dict[str, Any]:
        result = await ssh.run(host, "echo SSH_OK", timeout=15)
        if result.exit_code != 0:
            return {
                "host": host,
                "reachable": False,
                "error": result.stderr or result.stdout or "SSH failed",
            }
        info_cmd = (
            "hostname -f 2>/dev/null || hostname; "
            "cat /etc/os-release 2>/dev/null | grep -E '^(NAME|VERSION)=' | head -2; "
            "nproc; "
            "grep MemTotal /proc/meminfo 2>/dev/null "
            "| awk '{printf \"%.0f\\n\", $2/1024/1024}'"
        )
        info = await ssh.run(host, info_cmd, timeout=15)
        return {
            "host": host,
            "reachable": True,
            "system_info": info.stdout.strip(),
        }

    results = await asyncio.gather(
        *[_check_one(h) for h in hosts], return_exceptions=True
    )
    per_host = {}
    reachable = []
    unreachable = []
    for r in results:
        if isinstance(r, Exception):
            continue
        host = r["host"]
        per_host[host] = r
        if r["reachable"]:
            reachable.append(host)
        else:
            unreachable.append(host)

    return json.dumps(
        {
            "results": per_host,
            "reachable": reachable,
            "unreachable": unreachable,
        }
    )


async def _cleanup_connectivity_listener(
    ssh: SSHExecutor, host: str, pid: int | None, directory: str = ""
) -> None:
    """Await listener cleanup even if the caller is repeatedly cancelled."""
    command = f"kill {pid} 2>/dev/null" if pid is not None else "true"
    if directory:
        command += f"; rm -rf -- {shlex.quote(directory)}"
    cleanup_task = asyncio.create_task(ssh.run(host, command, timeout=5))
    was_cancelled = False
    while not cleanup_task.done():
        try:
            await asyncio.shield(cleanup_task)
        except asyncio.CancelledError:
            was_cancelled = True
        except Exception:
            # Retrieve and log the failure below without discarding the
            # connectivity verdict or an outstanding cancellation.
            break
    try:
        cleanup_task.result()
    except asyncio.CancelledError:
        was_cancelled = True
    except Exception as exc:
        logger.warning(
            "Failed to clean up nc listener pid %s on %s: %s", pid, host, exc
        )
    if was_cancelled:
        raise asyncio.CancelledError


async def _test_udp_connectivity_direction(
    ssh: SSHExecutor,
    listener_ssh: str,
    connector_ssh: str,
    listen_ip: str,
    port: int,
    timeout: int,
    label: str,
) -> dict[str, Any]:
    """Verify reception of a unique datagram, independently of sender status."""
    result: dict[str, Any] = {
        "direction": label,
        "port": port,
        "protocol": "udp",
        "reachable": False,
        "reason": "listener_start_failed",
        "error": "Failed to start ncat UDP listener",
    }
    nonce = secrets.token_hex(16)
    ip = shlex.quote(listen_ip)
    # stdout contains only received bytes; diagnostics must never count as
    # evidence of delivery. A detached supervisor removes the directory even
    # when the launch reply is lost, and forwards explicit cleanup to ncat.
    listener_cmd = (
        "trap 'rm -rf -- \"$1\"' EXIT; "
        f"timeout {2 * timeout + 30}s ncat -u -l -v {ip} {port} & "
        "listener_pid=$!; "
        "trap 'kill \"$listener_pid\" 2>/dev/null' TERM INT; "
        'wait "$listener_pid"'
    )
    start_cmd = (
        "umask 077; "
        "probe_dir=$(mktemp -d /tmp/agentic-perf-udp.XXXXXXXXXX) || exit 1; "
        'printf "__UDP_DIR:%s\\n" "$probe_dir"; '
        f'LC_ALL=C nohup sh -c {shlex.quote(listener_cmd)} sh "$probe_dir" '
        '< /dev/null > "$probe_dir/payload" 2> "$probe_dir/error" & '
        f"echo {_PID_SENTINEL}$!"
    )
    pid: int | None = None
    directory = ""
    launch = asyncio.create_task(ssh.run(listener_ssh, start_cmd, timeout=10))
    was_cancelled = False
    try:
        # Learn the launch identifiers before propagating cancellation so
        # cleanup can terminate a listener started by the remote shell.
        while not launch.done():
            try:
                await asyncio.shield(launch)
            except asyncio.CancelledError:
                was_cancelled = True
        start = launch.result()
        pid = parse_pid_sentinel(start.stdout or "")
        match = re.search(
            r"^__UDP_DIR:(/tmp/agentic-perf-udp\.[A-Za-z0-9]{10})$",
            start.stdout or "",
            re.MULTILINE,
        )
        if match:
            directory = match[1]
        if was_cancelled:
            raise asyncio.CancelledError
        if start.exit_code != 0 or pid is None or not directory:
            result["error"] = start.stderr.strip() or result["error"]
            return result

        payload_path = shlex.quote(f"{directory}/payload")
        error_path = shlex.quote(f"{directory}/error")
        # ncat's verbose diagnostic follows a successful bind. A PID alone
        # would also accept an immediately failing listener (e.g. port busy).
        ready_cmd = (
            'i=0; while [ "$i" -lt 20 ]; do '
            f"kill -0 {pid} 2>/dev/null || break; "
            f"grep -Fq 'Listening on ' {error_path} && exit 0; "
            "sleep 0.05; i=$((i + 1)); done; "
            f"cat {error_path} >&2; exit 1"
        )
        ready = await ssh.run(listener_ssh, ready_cmd, timeout=5)
        if ready.exit_code != 0:
            result["error"] = ready.stderr.strip() or result["error"]
            return result

        sender_error = ""
        try:
            # -w alone only bounds connection setup. --send-only closes on
            # EOF rather than waiting forever for a response to our datagram.
            sent = await ssh.run(
                connector_ssh,
                f"printf %s {nonce} | ncat -u --send-only -w {timeout} {ip} {port}",
                timeout=timeout + 5,
            )
            if sent.exit_code != 0:
                sender_error = sent.stderr.strip() or "UDP sender failed"
        except Exception as exc:
            sender_error = str(exc) or type(exc).__name__

        # Allow delivery after the sender exits; UDP send success itself is
        # not evidence that the listener received anything.
        receive_cmd = (
            f'i=0; while [ "$i" -lt {timeout * 10} ]; do '
            f"grep -Fxq -- {nonce} {payload_path}; rc=$?; "
            '[ "$rc" -eq 0 ] && exit 0; '
            '[ "$rc" -gt 1 ] && exit "$rc"; '
            "sleep 0.1; i=$((i + 1)); done; exit 1"
        )
        result["reason"] = "verification_error"
        received = await ssh.run(listener_ssh, receive_cmd, timeout=timeout + 5)
        if received.exit_code == 0:
            result.update(reachable=True, reason="", error="")
        elif received.exit_code != 1:
            result["error"] = received.stderr.strip() or "Could not verify UDP receipt"
        elif sender_error:
            result.update(reason="sender_error", error=sender_error)
        else:
            result.update(
                reason="no_payload_received",
                error="Listener did not receive the UDP probe payload",
            )
        return result
    except Exception as exc:
        result["error"] = str(exc) or type(exc).__name__
        return result
    finally:
        if pid is not None or directory:
            await _cleanup_connectivity_listener(ssh, listener_ssh, pid, directory)
        if was_cancelled:
            raise asyncio.CancelledError


@mcp.tool()
@_requires_ssh_context
async def test_port_connectivity(
    server_ssh_host: str,
    client_ssh_host: str,
    server_test_ip: str,
    port: int | None = None,
    client_test_ip: str = "",
    timeout: int = 10,
    ports: list[int] | None = None,
    protocol: str = "tcp",
) -> str:
    """Test TCP or UDP port connectivity between two hosts.

    This is harness-agnostic — it works for any benchmark that needs to
    verify that a client can reach a server on specific port(s). TCP is the
    default. UDP requires ncat and confirms that a unique probe payload was
    received by the listener, rather than trusting a connectionless send.

    Accepts either a single ``port`` or a list of ``ports`` (exactly one
    must be provided).  When ``ports`` is given, all ports are tested
    concurrently and the response includes per-port results plus
    ``failed_ports`` and ``all_ports_ok`` summaries.

    The SSH hosts are how we reach the machines (may be public IPs). The
    test IPs are what we actually test connectivity on (may be private IPs
    that the hosts use to talk to each other).

    Args:
        server_ssh_host: IP to SSH into the server machine
        client_ssh_host: IP to SSH into the client machine
        server_test_ip: IP the server listens on (the IP being tested)
        port: Single port to test (mutually exclusive with ports). This
            remains in its original positional position for compatibility.
        client_test_ip: Optional — if provided, also tests reverse
            connectivity (server connecting to client on the same port(s))
        timeout: Seconds to wait for each connection test
        ports: List of ports to test concurrently (mutually exclusive
            with port)
        protocol: "tcp" (default) or "udp", matching the workload traffic.
            UDP failures include a reason: listener_start_failed,
            no_payload_received, sender_error, or verification_error.
    """
    _MAX_PORTS = 64

    if port is not None and ports is not None:
        return json.dumps({"error": "Provide either 'port' or 'ports', not both."})
    if port is None and ports is None:
        return json.dumps(
            {"error": "Provide either 'port' (int) or 'ports' (list[int])."}
        )
    if ports is not None and len(ports) == 0:
        return json.dumps({"error": "'ports' must be a non-empty list."})
    if ports is not None and len(ports) > _MAX_PORTS:
        return json.dumps(
            {"error": f"'ports' exceeds maximum of {_MAX_PORTS} entries."}
        )

    use_multi = ports is not None
    if ports is not None:
        port_list = list(dict.fromkeys(ports))
    else:
        port_list = [port]  # type: ignore[list-item]
    if protocol not in ("tcp", "udp"):
        return json.dumps({"error": "'protocol' must be 'tcp' or 'udp'."})
    if protocol == "udp" and (
        timeout <= 0 or any(p < 1 or p > 65535 for p in port_list)
    ):
        return json.dumps(
            {"error": "UDP requires ports in 1..65535 and a positive timeout."}
        )
    # Validate test addresses as plain IP literals for BOTH protocols before
    # any SSH call — the TCP path interpolates them into remote shell
    # commands, so a non-literal value would alter the command instead of
    # being rejected (#1365). Scoped IPv6 (fe80::1%<scope>) is rejected even
    # though ipaddress accepts it: the scope identifier is unconstrained
    # text and is not needed for test traffic.
    for label, value in (
        ("server_test_ip", server_test_ip),
        ("client_test_ip", client_test_ip),
    ):
        if not value:
            continue
        try:
            parsed = ipaddress.ip_address(value)
        except ValueError:
            return json.dumps(
                {"error": f"{label} must be an IP literal; got {value!r}."}
            )
        if getattr(parsed, "scope_id", None) is not None:
            return json.dumps(
                {
                    "error": (
                        f"{label} must be an unscoped IP literal; "
                        f"zone indices are not supported (got {value!r})."
                    )
                }
            )
    ssh = _get_ssh()

    async def _test_direction(
        listener_ssh: str,
        connector_ssh: str,
        listen_ip: str,
        test_port: int,
        label: str,
    ) -> dict[str, Any]:
        if protocol == "udp":
            return await _test_udp_connectivity_direction(
                ssh, listener_ssh, connector_ssh, listen_ip, test_port, timeout, label
            )
        # listen_ip is validated as an unscoped IP literal at the tool
        # boundary; quoting keeps it data even if validation ever regresses.
        bg_cmd = (
            f"nohup nc -l {shlex.quote(str(listen_ip))} {test_port} "
            "> /dev/null 2>&1 &"
            f" echo {_PID_SENTINEL}$!"
        )
        start = await ssh.run(listener_ssh, bg_cmd, timeout=10)
        pid = parse_pid_sentinel(start.stdout or "")

        if pid is None:
            return {
                "direction": label,
                "port": test_port,
                "reachable": False,
                "error": "Failed to start nc listener",
            }
        try:
            test_cmd = f"nc -z -w {timeout} {shlex.quote(str(listen_ip))} {test_port}"
            test = await ssh.run(connector_ssh, test_cmd, timeout=timeout + 5)
            return {
                "direction": label,
                "port": test_port,
                "reachable": test.exit_code == 0,
                "error": (test.stderr.strip() if test.exit_code != 0 else ""),
            }
        finally:
            await _cleanup_connectivity_listener(ssh, listener_ssh, pid)

    async def _test_port(test_port: int) -> list[dict[str, Any]]:
        port_results: list[dict[str, Any]] = []
        forward = await _test_direction(
            server_ssh_host,
            client_ssh_host,
            server_test_ip,
            test_port,
            f"client({client_ssh_host}) -> server({server_test_ip}:{test_port})",
        )
        port_results.append(forward)
        if client_test_ip:
            reverse = await _test_direction(
                client_ssh_host,
                server_ssh_host,
                client_test_ip,
                test_port,
                f"server({server_ssh_host}) -> client({client_test_ip}:{test_port})",
            )
            port_results.append(reverse)
        return port_results

    if not use_multi:
        results = await _test_port(port_list[0])
        all_reachable = all(r["reachable"] for r in results)
        return json.dumps(
            {
                "all_reachable": all_reachable,
                "tests": results,
            }
        )

    gathered = await asyncio.gather(
        *[_test_port(p) for p in port_list],
        return_exceptions=True,
    )
    per_port: dict[int, list[dict[str, Any]]] = {}
    failed_ports: list[int] = []
    for p, port_results in zip(port_list, gathered):
        if isinstance(port_results, BaseException):
            error_result = [
                {
                    "direction": "error",
                    "port": p,
                    "reachable": False,
                    "error": str(port_results),
                }
            ]
            per_port[p] = error_result
            failed_ports.append(p)
        else:
            per_port[p] = port_results
            if not all(r["reachable"] for r in port_results):
                failed_ports.append(p)

    return json.dumps(
        {
            "all_ports_ok": len(failed_ports) == 0,
            "failed_ports": failed_ports,
            "results": {str(k): v for k, v in per_port.items()},
        }
    )


async def cleanup_passwordless_ssh(
    ssh: SSHExecutor,
    controller: str,
    endpoints: list[str],
) -> dict:
    """Remove agentic-perf SSH keys from endpoints and the controller."""
    logger.info(f"[infra] Cleaning up SSH keys: {controller} -> {endpoints}")
    results = {}

    for endpoint in endpoints:
        result = await ssh.run(
            endpoint,
            f"sed -i '/{CONTROLLER_KEY_COMMENT}/d' /root/.ssh/authorized_keys",
        )
        results[endpoint] = (
            "cleaned" if result.exit_code == 0 else f"failed: {result.stderr}"
        )

    check = await ssh.run(
        controller,
        f"grep -q '{CONTROLLER_KEY_COMMENT}' /root/.ssh/id_rsa.pub 2>/dev/null && "
        f"rm -f /root/.ssh/id_rsa /root/.ssh/id_rsa.pub && echo REMOVED || echo SKIPPED",
    )
    controller_key = check.stdout.strip()
    results[f"{controller} (key pair)"] = (
        "removed" if controller_key == "REMOVED" else "skipped (not ours)"
    )

    return {
        "status": "success",
        "results": results,
    }


if __name__ == "__main__":
    mcp.run()
