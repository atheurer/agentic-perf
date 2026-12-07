"""FastMCP server for benchmark agent tools.

Exposes benchmark execution tools (skill docs, config, SSH operations)
over stdio.  The SkillProvider, SSHExecutor, and RepoCache are
constructed lazily on first tool call from environment variables and
ticket data, so credentials and provider internals never cross the LLM
boundary.

Run directly:  python agents/benchmark/server.py
Connected via: AgentMCPClient (agents/mcp_client.py)
"""

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import os
import re
import shlex
import socket
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

_project_root = str(Path(__file__).resolve().parents[2])
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)

from agents.benchmark.harnesses.boot_time import BootTimeContext, run_boot_time_test
from agents.crucible_mcp import (
    CrucibleMCPAdapter,
    CrucibleMCPError,
    supports_no_key_launch,
)
from agents.mcp_audit import create_ticket_mcp
from agents.mcp_client import (
    MCPToolCallError,
    _exception_leaf_text,
    _exception_leaves,
)
from agents.requirement_catalog import REQUIREMENT_CLASSES, capability_catalog
from agents.server_utils import (
    FORBIDDEN_REBOOT_HOSTS,
    HostBindingsLaunchFenceClaimRejected,
    HostBindingsLaunchFenceClaimUncertain,
    HostBindingsLaunchFenceReleaseRejected,
    HostBindingsLaunchFenceReleaseUncertain,
    _emit_context_audit_event,
    _public_context_result,
    build_crucible_context_gateway,
    build_repo_cache,
    build_skill_provider_async,
    build_ssh_from_ticket,
    controller_context_gateway,
    crucible_context_gateway,
    crucible_controller_root,
    fetch_ticket,
    is_self_host,
    launch_fence_claim_uncertain_message,
    launch_fence_release_guidance,
    launch_fence_retained_note,
    launch_operation_identity,
    read_skill_documents,
    ssh_key_policy_refresh_rejection,
    ticket_controller_host,
    ticket_launch_fence,
    tool_progress,
)
from agents.server_utils import (
    claim_host_bindings_launch_fence as _shared_claim_host_bindings_launch_fence,
)
from agents.server_utils import (
    host_bindings_launch_fence_id as _shared_host_bindings_launch_fence_id,
)
from agents.server_utils import (
    release_host_bindings_launch_fence as _shared_release_host_bindings_launch_fence,
)
from agents.skill_gateway import (
    SKILL_GATEWAY_TOOL_DESCRIPTION,
    organization_manages_harness,
    skill_config_view,
    skill_context_gateway,
)
from agents.tool_ownership import (
    ownership_metadata,
    require_ticket_harness,
    selected_harness_from_ticket,
)
from providers.benchmark_identity import (
    AUTOMATIC_APPROVAL_SUMMARY,
    MalformedApprovalEnvelopeError,
    attempt_record,
    comparison_fingerprint,
    comparison_step_requested,
    legacy_automatic_approval,
    valid_attempt_approval,
    validation_approvals,
)
from providers.benchmark_identity import (
    benchmark_intent_identity as _benchmark_intent_identity,
)
from providers.crucible_identity import crucible_identity_probe_command
from providers.crucible_runs import (
    find_local_crucible_run,
    get_local_crucible_run_summary,
    observe_crucible_run_keys,
    page_runfile_text,
    read_crucible_runfile,
    validate_crucible_run_path,
)
from providers.crucible_service import CrucibleServiceProbe
from providers.directives import (
    restricts_ssh_keys,
    ssh_key_capability_unverified,
    ssh_key_rejection,
    ticket_directives,
)
from providers.execution import (
    AuditedFilesystem,
    RootedPath,
    durable_filesystem_emitter,
)
from providers.host_identity import register_discovered_host_bindings
from providers.skills.crucible import (
    CRUCIBLE_MCP_SERVICE_START_COMMAND,
    crucible_failure_probe,
    crucible_runfile_contract_errors,
    extract_crucible_endpoint_identities,
)
from providers.skills.multi import DEFAULT_HARNESS
from providers.ssh import SSHRemoteOutcomeUncertain, SSHResult

logger = logging.getLogger(__name__)

mcp = create_ticket_mcp("benchmark-agent")
_CRUCIBLE_TOOL_OWNER = "crucible"
_BOOT_TIME_TOOL_OWNER = "boot-time"

_CRUCIBLE_MCP_START_INTENT = "crucible_mcp:start_run"
_CRUCIBLE_ROOT = "/opt/crucible"
_OPERATION_INLINE_RESULT_BYTES = 3000
_OPERATION_RESULT_BLOB_MAX_BYTES = 1_048_576


def _is_expired_plan_handle(exc: MCPToolCallError) -> bool:
    try:
        payload = json.loads(str(exc))
    except json.JSONDecodeError:
        return "expired_plan_handle" in str(exc)
    return isinstance(payload, dict) and payload.get("code") == "expired_plan_handle"


def _is_run_document_too_large(exc: MCPToolCallError) -> bool:
    try:
        payload = json.loads(str(exc))
    except json.JSONDecodeError:
        return False
    return isinstance(payload, dict) and payload.get("code") == "too_large"


def _redact_ticket_text(text: str) -> str:
    """Redact ticket-scoped secrets from an operator-facing message."""
    ticket_id = str((_ticket or {}).get("id") or os.environ.get("TICKET_ID", ""))
    try:
        from providers.redaction import get_shared_redactor

        return get_shared_redactor().redact_string(ticket_id or "unscoped", text)
    except Exception:
        return "[REDACTED:redaction_unavailable]"


def _redact_ticket_payload(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Redact an MCP error object with the same ticket scope as text output."""
    ticket_id = str((_ticket or {}).get("id") or os.environ.get("TICKET_ID", ""))
    try:
        from providers.redaction import get_shared_redactor

        redacted = get_shared_redactor().redact(ticket_id or "unscoped", payload)
    except Exception:
        return None
    if not isinstance(redacted, dict):
        return None
    if "redaction_error" in redacted and "original_keys" in redacted:
        return None
    return redacted


def _is_controller_mcp_reachability_error(exc: BaseException) -> bool:
    """True when the controller MCP endpoint did not answer at all.

    The MCP SDK runs its transport inside an anyio task group, so a refused
    connection arrives as an ``ExceptionGroup`` wrapping ``httpx.ConnectError``
    (which is not an ``OSError``), and a stale cached session surfaces as an
    ``MCPToolCallError`` classified ``transport_before_send``. Both mean the
    service is down and are worth one start attempt; anything else means
    something answered.
    """
    leaves = _exception_leaves(exc)
    if any(isinstance(leaf, httpx.HTTPStatusError) for leaf in leaves):
        return False
    if any(
        getattr(leaf, "retry_classification", None)
        in {"validation", "request_rejected", "ambiguous_after_send"}
        for leaf in leaves
    ):
        return False
    for leaf in leaves:
        if isinstance(leaf, (ConnectionError, OSError, httpx.TransportError)):
            return True
        if getattr(leaf, "retry_classification", None) in {
            "transport_before_send",
            "service_unavailable",
        }:
            return True
    return False


def _execution_result_blob_store(ticket_id: str):
    from providers.tracing import PayloadBlobStore

    return PayloadBlobStore(ticket_id=ticket_id)


def _prepare_operation_result(
    ticket_id: str, result: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Keep durable receipts small while retaining a private full result."""
    from providers.redaction import get_shared_redactor

    safe = get_shared_redactor().redact(ticket_id, result)
    if not isinstance(safe, dict) or "redaction_error" in safe:
        raise ValueError("benchmark result redaction failed")
    identity_keys = (
        "status",
        "exit_code",
        "harness",
        "run_id",
        "run_dir",
        "validation_id",
    )
    if any(safe.get(key) != result.get(key) for key in identity_keys):
        raise ValueError("benchmark result identity could not be retained safely")
    safe_bytes = json.dumps(safe, sort_keys=True, separators=(",", ":")).encode()
    if len(safe_bytes) <= _OPERATION_INLINE_RESULT_BYTES:
        return safe, safe
    result_blob_store = _execution_result_blob_store(ticket_id)
    reference = result_blob_store.put(
        safe_bytes, max_bytes=_OPERATION_RESULT_BLOB_MAX_BYTES
    )
    compact = {key: safe[key] for key in identity_keys if key in safe}
    compact["result_blob_ref"] = reference
    if len(json.dumps(compact).encode()) > _OPERATION_INLINE_RESULT_BYTES:
        raise ValueError("benchmark result identity exceeds receipt limit")
    return compact, safe


def _replay_operation_result(ticket_id: str, cached: dict[str, Any]) -> dict[str, Any]:
    """Recover the full cached result without relaunching a benchmark."""
    reference = cached.get("result_blob_ref")
    if not reference:
        return cached
    try:
        payload = _execution_result_blob_store(ticket_id).get(
            reference, max_bytes=_OPERATION_RESULT_BLOB_MAX_BYTES
        )
        result = json.loads(payload)
        keys = ("status", "exit_code", "harness", "run_id", "run_dir", "validation_id")
        if not isinstance(result, dict) or any(
            result.get(key) != cached.get(key) for key in keys
        ):
            raise ValueError("benchmark result identity mismatch")
        return result
    except Exception:
        logger.exception("Unable to recover cached benchmark result")
        return {
            "status": "indeterminate",
            "reason_code": "cached_result_unavailable",
            "message": "The recorded benchmark result payload could not be recovered.",
        }


def _write_ticket_staging_file(
    ticket_id: str, content: str
) -> tuple[AuditedFilesystem, str, str]:
    """Create an audited ticket or explicit system-context SCP staging file."""
    if ticket_id:
        filesystem = AuditedFilesystem(
            RootedPath(tempfile.gettempdir(), "workspace", logical_prefix="transport"),
            ticket_id=ticket_id,
            emit=durable_filesystem_emitter(),
            critical=True,
        )
    else:
        filesystem = AuditedFilesystem.system(Path(tempfile.gettempdir()))
    name = f"agentic-perf-{ticket_id}-{uuid.uuid4().hex}.json"
    return filesystem, name, str(filesystem.write(name, content))


def _compute_params_fingerprint(cf: dict[str, Any]) -> str:
    """SHA-256 fingerprint of the current execution plan step's mv_params."""
    plan = cf.get("execution_plan")
    if not plan:
        return "no-plan"
    steps = plan.get("steps", [])
    idx = plan.get("current_step", 0)
    if idx >= len(steps):
        return "no-plan"
    mv_params = steps[idx].get("params", {}).get("mv_params")
    if not mv_params:
        return "no-mv-params"
    return hashlib.sha256(json.dumps(mv_params, sort_keys=True).encode()).hexdigest()


def _apply_runfile_safety_directives(run_file: dict[str, Any]) -> dict[str, Any]:
    """Return a run-file that honours non-negotiable ticket safety directives.

    Some Crucible schemas describe optional ``host-mounts`` as an array with a
    minimum length.  An empty value is therefore invalid *and*, when the ticket
    forbids host mounts, violates the request just as a populated value would.
    Remove the key rather than relying on the model to infer that distinction.
    """
    directives = ticket_directives(_ticket.get("custom_fields", {}))
    if not isinstance(directives, dict) or not directives.get("no_host_mounts"):
        return run_file

    def sanitize(value: Any) -> Any:
        if isinstance(value, dict):
            return {
                key: sanitize(item)
                for key, item in value.items()
                if key != "host-mounts"
            }
        if isinstance(value, list):
            return [sanitize(item) for item in value]
        return value

    return sanitize(run_file)


def _runfile_fingerprint(run_file: dict[str, Any]) -> str:
    """Return the canonical digest that approval and execution bind to."""
    encoded = json.dumps(run_file, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _ticket_context_identity_error(ticket: object) -> str | None:
    """Reject ticket-bearing contexts that lost their authenticated ID."""
    ticket_id = str(ticket.get("id") or "").strip() if isinstance(ticket, dict) else ""
    env_ticket_id = os.environ.get("TICKET_ID", "").strip()
    if ticket_id and not env_ticket_id:
        return (
            "Ticket context is unavailable: this call has a ticket object but no "
            "TICKET_ID. Reconnect through the ticket-scoped benchmark agent."
        )
    if ticket_id and env_ticket_id and ticket_id != env_ticket_id:
        return (
            "Ticket context is unavailable: the ticket object does not match "
            "TICKET_ID. Refresh the ticket-scoped benchmark agent context."
        )
    return None


def _is_ticket_context_identity_error(error: str | None) -> bool:
    return bool(error and error.startswith("Ticket context is unavailable:"))


def _resolve_controller_reference(
    value: object, ticket: dict[str, Any]
) -> tuple[str | None, str | None]:
    """Resolve an app-owned controller handle or exact assigned controller."""
    context_error = _ticket_context_identity_error(ticket)
    if context_error:
        return None, context_error
    assigned = ticket_controller_host(ticket)
    if not isinstance(assigned, str) or not assigned.strip():
        from providers.host_identity import is_host_ref

        if (
            not os.environ.get("TICKET_ID")
            and not (ticket.get("id") if isinstance(ticket, dict) else None)
            and isinstance(value, str)
            and value.strip()
            and not is_host_ref(value)
        ):
            # Preserve direct, ticketless harness test/CLI calls. Production MCP
            # runs always carry TICKET_ID and remain bound to allocation state.
            return value.strip(), None
        return None, "ticket has no assigned Crucible controller"
    from providers.host_identity import is_host_ref

    if (
        not os.environ.get("TICKET_ID")
        and not (ticket.get("id") if isinstance(ticket, dict) else None)
        and isinstance(value, str)
        and value.strip()
        and not is_host_ref(value)
        and value.strip().rstrip(".").casefold()
        == assigned.strip().rstrip(".").casefold()
    ):
        # Truly ticketless direct handler/CLI integrations may use the exact
        # controller in their supplied context. Ticket objects and authenticated
        # invocations still require a role-bearing app binding.
        return assigned, None
    fields = ticket.get("custom_fields") if isinstance(ticket, dict) else None
    bindings = fields.get("host_bindings", {}) if isinstance(fields, dict) else {}
    from providers.host_identity import resolve_app_host_reference

    resolved, error = resolve_app_host_reference(
        value,
        bindings,
        role="controller",
        allow_exact_hosts={assigned},
        identity_field="ssh_host",
    )
    if error or resolved is None:
        if not bindings and (ticket.get("id") or os.environ.get("TICKET_ID")):
            return None, (
                "This ticket was allocated before host references were recorded. "
                "Its legacy assigned_hardware_ips fields do not establish a "
                "trusted controller identity. An authorized ticket owner must "
                "restore the app-owned host registry from verified reservation "
                "evidence, or correct it through the authorized host-binding "
                "flow, before benchmark validation can proceed."
            )
        return None, error or "controller reference could not be resolved"
    if resolved.rstrip(".").casefold() != assigned.rstrip(".").casefold():
        return (
            None,
            "controller reference does not match the ticket-assigned controller",
        )
    return assigned, None


async def _refresh_controller_for_tool(
    requested: object,
) -> tuple[str | None, str | None]:
    """Refresh assigned controller identity and its Crucible adapter per call."""
    global _ticket, _crucible_mcp
    context_error = _ticket_context_identity_error(_ticket or {})
    if context_error:
        return None, context_error
    ticket_id = str((_ticket or {}).get("id") or os.environ.get("TICKET_ID", ""))
    if ticket_id:
        from agents.server_utils import assert_ticket_active

        current = await assert_ticket_active(
            ticket_id=ticket_id,
            expected_status="executing_benchmark",
        )
        if current.get("status") == "rejected":
            return None, current.get("reason", "ticket is not active")
        if current.get("id") != ticket_id:
            return (
                None,
                "Ticket context could not be refreshed for the assigned controller.",
            )
        _ticket = current
    assigned, error = _resolve_controller_reference(requested, _ticket or {})
    if error or not assigned:
        return None, error or "The assigned controller could not be resolved."
    if ticket_id and (
        _crucible_mcp is None
        or getattr(_crucible_mcp, "controller", None) != assigned
        or getattr(_crucible_mcp, "ticket_id", ticket_id) != ticket_id
    ):
        try:
            _crucible_mcp = CrucibleMCPAdapter.from_config(
                controller=assigned,
                ticket_id=ticket_id,
                agent_id="benchmark-agent",
            )
        except Exception as exc:
            return (
                None,
                f"Could not bind Crucible tools to the refreshed controller ({type(exc).__name__}).",
            )
    return assigned, None


async def _rebind_crucible_adapter(controller: str, ticket_id: str) -> str | None:
    """Rebind a real Crucible adapter when refreshed ticket identity changes."""
    global _crucible_mcp
    adapter = _crucible_mcp
    if not isinstance(adapter, CrucibleMCPAdapter):
        # Test doubles do not own a real connection or expose its binding.
        return None
    if adapter.controller == controller and adapter.ticket_id == ticket_id:
        return None
    try:
        replacement = CrucibleMCPAdapter.from_config(
            controller=controller,
            ticket_id=ticket_id,
            agent_id="benchmark-agent",
        )
    except Exception as exc:
        return (
            "Could not bind Crucible MCP to the refreshed ticket/controller "
            f"({type(exc).__name__})."
        )
    _crucible_mcp = replacement
    try:
        await adapter.close()
    except Exception:
        logger.warning("Failed to close stale Crucible MCP adapter", exc_info=True)
    return None


def _legacy_validated_controller(
    value: object, ticket: dict[str, Any], validation_id: str | None
) -> str | None:
    """Allow an in-flight pre-registry validation's exact controller only.

    Older tickets can have an app-owned Crucible validation record but no host
    registry. In that narrow case, the assigned controller is usable only when
    it exactly matches both the caller's value and the controller bound into
    that stored validation. This does not authorize arbitrary legacy ticket
    fields for new validation or other host operations.
    """
    if not isinstance(validation_id, str) or not validation_id.strip():
        return None
    if not isinstance(value, str) or not value.strip():
        return None
    fields = ticket.get("custom_fields") if isinstance(ticket, dict) else None
    if not isinstance(fields, dict):
        return None
    bindings = fields.get("host_bindings")
    if isinstance(bindings, dict) and bindings:
        return None
    validations = fields.get("benchmark_validations")
    records = validations.get("records") if isinstance(validations, dict) else None
    record = records.get(validation_id) if isinstance(records, dict) else None
    if not isinstance(record, dict):
        return None
    if record.get("harness") != "crucible" or "host_bindings_fingerprint" in record:
        return None
    assigned = ticket_controller_host(ticket)
    validated = record.get("controller")
    if (
        isinstance(assigned, str)
        and assigned.strip()
        and isinstance(validated, str)
        and validated.strip()
        and value.strip() == assigned.strip() == validated.strip()
    ):
        return assigned.strip()
    return None


def _ticket_host_bindings_fingerprint(ticket: dict[str, Any]) -> str:
    fields = ticket.get("custom_fields") if isinstance(ticket, dict) else None
    bindings = fields.get("host_bindings", {}) if isinstance(fields, dict) else {}
    from providers.host_identity import host_bindings_fingerprint

    return host_bindings_fingerprint(bindings)


def _ticket_controller_assignment_fingerprint(ticket: dict[str, Any]) -> str:
    from providers.host_identity import controller_assignment_fingerprint

    return controller_assignment_fingerprint(ticket)


async def _refresh_ticket_for_validation(
    ticket: dict[str, Any], *, expected_status: str | None = None
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Refresh the ticket snapshot when this tool runs under a ticket ID."""
    ticket_id = os.environ.get("TICKET_ID", "")
    if not ticket_id:
        return ticket, None
    from agents.server_utils import assert_ticket_active

    current = await assert_ticket_active(
        ticket_id=ticket_id,
        expected_status=expected_status,
    )
    if current.get("status") == "rejected":
        return None, current
    return current, None


async def _current_registry_rejection(
    validation_record: dict[str, Any], fallback_ticket: dict[str, Any]
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Refresh and compare the registry immediately before a Crucible side effect."""
    expected = validation_record.get("host_bindings_fingerprint")
    current, rejection = await _refresh_ticket_for_validation(
        fallback_ticket,
        expected_status="executing_benchmark",
    )
    if rejection is not None:
        return rejection, None
    if current is None:
        return (
            {
                "status": "rejected",
                "reason_code": "ticket_context_unavailable",
                "message": "Could not refresh ticket host bindings before Crucible execution.",
            },
            None,
        )
    current_fields = current.get("custom_fields")
    registry = (
        current_fields.get("host_bindings", {})
        if isinstance(current_fields, dict)
        else {}
    )
    expected_assignment = validation_record.get("controller_assignment_fingerprint")
    current_assignment = _ticket_controller_assignment_fingerprint(current)
    if isinstance(expected_assignment, str):
        if current_assignment != expected_assignment:
            return (
                {
                    "status": "rejected",
                    "reason_code": "controller_assignment_changed",
                    "message": "The ticket's assigned controller identity changed after validation; revalidate before execution.",
                },
                current,
            )
    elif (current.get("id") or os.environ.get("TICKET_ID")) and ticket_controller_host(
        current
    ) != validation_record.get("controller"):
        # Older app-owned validations did not carry the full assignment
        # digest. Keep them executable only while their exact controller
        # assignment still matches the stored validation.
        return (
            {
                "status": "rejected",
                "reason_code": "controller_assignment_changed",
                "message": "The legacy validation's assigned controller changed; revalidate before execution.",
            },
            current,
        )
    if not isinstance(expected, str):
        if isinstance(registry, dict) and not registry:
            # In-flight pre-registry records remain executable on tickets that
            # have no app host bindings to go stale. Mapped tickets must revalidate.
            return None, current
        return (
            {
                "status": "rejected",
                "reason_code": "host_bindings_fingerprint_missing",
                "message": "Ticket host bindings exist but this validation predates their fingerprint; revalidate before execution.",
            },
            current,
        )
    try:
        current_digest = _ticket_host_bindings_fingerprint(current)
    except ValueError:
        return (
            {
                "status": "rejected",
                "reason_code": "host_registry_malformed",
                "message": "Ticket host bindings are malformed; revalidate before execution.",
            },
            current,
        )
    if current_digest != expected:
        return (
            {
                "status": "rejected",
                "reason_code": "host_bindings_changed",
                "message": "Ticket host bindings changed after validation; revalidate before execution.",
            },
            current,
        )
    return None, current


def _host_bindings_launch_fence_id(ticket_id: str, execution_id: str) -> str:
    """Stable launch fence identity for one launch attempt."""
    return _shared_host_bindings_launch_fence_id(ticket_id, execution_id)


def _crucible_launch_operation_id(
    *,
    ticket_id: str,
    record: dict[str, Any],
    validation_id: str,
    scoped_intent: str | None = None,
) -> str:
    """Derive the Crucible fence identity from the validated launch intent.

    The validated record immutably binds the controller, run command, and
    runfile; the operation-type discriminator keeps a Crucible launch from
    ever sharing a fence ID with another kind of launch.
    """
    return launch_operation_identity(
        ticket_id=ticket_id,
        harness="crucible",
        operation_type="benchmark-launch",
        validation_id=validation_id,
        scoped_intent=scoped_intent,
        controller=str(record.get("controller") or ""),
        run_command=str(record.get("run_command") or "crucible run"),
        run_file=record.get("run_file"),
        extra={
            "runfile_fingerprint": str(record.get("runfile_fingerprint") or ""),
            "params_fingerprint": str(record.get("params_fingerprint") or ""),
            "execution_plan_fingerprint": str(
                record.get("execution_plan_fingerprint") or ""
            ),
        },
    )


async def _claim_host_bindings_launch_fence(
    ticket_id: str,
    validation_id: str,
    ticket: dict[str, Any],
    launch_id: str,
    *,
    claim_token: str | None = None,
) -> str | None:
    """Claim the shared host-bindings/SSH-policy fence."""
    return await _shared_claim_host_bindings_launch_fence(
        ticket_id, validation_id, ticket, launch_id, claim_token=claim_token
    )


async def _release_host_bindings_launch_fence(
    ticket_id: str, launch_id: str, *, claim_token: str
) -> None:
    """Release the exact fence, retrying the same idempotent DELETE once."""
    return await _shared_release_host_bindings_launch_fence(
        ticket_id, launch_id, claim_token=claim_token
    )


def _fence_release_guidance(outcome: str, ticket_id: str, launch_id: str) -> str:
    """Attach reconcile guidance to a result whose fence release is unknown."""
    return launch_fence_release_guidance(outcome, ticket_id, launch_id)


def _execution_plan_fingerprint(cf: dict[str, Any]) -> str:
    """Digest every current-step parameter, not only mv_params."""
    plan = cf.get("execution_plan", {})
    steps = plan.get("steps", []) if isinstance(plan, dict) else []
    index = plan.get("current_step", 0) if isinstance(plan, dict) else 0
    params = (
        steps[index].get("params", {})
        if isinstance(index, int) and index < len(steps)
        else {}
    )
    return hashlib.sha256(
        json.dumps(params, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _execution_intent_digest(
    runfile_digest: str,
    params_digest: str,
    harness: str,
    controller: str,
    run_command: str,
) -> str:
    payload = {
        "runfile": runfile_digest,
        "params": params_digest,
        "harness": harness,
        "controller": controller,
        "run_command": run_command,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _validation_creator() -> dict[str, Any]:
    """Capture the causal caller and MCP server identity with the record."""
    from providers.tracing import current_trace_context

    context = current_trace_context()
    return {
        "agent_id": context.agent_id if context else "",
        "invocation_id": str(context.invocation_id) if context else "",
        "action_id": context.action_id if context else "",
        "request_id": (context.mcp_correlation_request_id if context else "")
        or os.environ.get("AGENTIC_PERF_REQUEST_ID", ""),
        "server_pid": os.getpid(),
        "server_host": socket.gethostname(),
    }


def _validation_identity_headers(creator: dict[str, Any]) -> dict[str, str]:
    """Propagate the trace identity required to spend a validation capability."""
    headers = {
        "X-Agentic-Perf-Validation-Agent-Id": str(
            creator.get("agent_id") or "benchmark-agent"
        ),
        "X-Agentic-Perf-Validation-Invocation-Id": str(
            creator.get("invocation_id", "")
        ),
        "X-Agentic-Perf-Validation-Action-Id": str(creator.get("action_id", "")),
        "X-Agentic-Perf-Validation-Request-Id": str(creator.get("request_id", "")),
    }
    for key, header in (
        ("session_id", "X-Agentic-Perf-Validation-Session-Id"),
        ("session_epoch", "X-Agentic-Perf-Validation-Session-Epoch"),
    ):
        if creator.get(key):
            headers[header] = str(creator[key])
    return {key: value for key, value in headers.items() if value}


def _validation_output_descriptor(ticket_id: str, output: str) -> dict[str, Any]:
    """Return the only validation-output representation safe to persist.

    Controller diagnostics can contain credentials and are often unbounded.
    Keep their content behind the same redaction, size-bound, and
    content-addressed-blob policy used by trace producers.
    """
    from providers.redaction import get_shared_redactor
    from providers.tracing import PayloadBuilder

    return (
        PayloadBuilder(get_shared_redactor())
        .build(
            ticket_id,
            output,
            media_type="text/plain",
        )
        .model_dump(mode="json")
    )


async def _persist_validated_runfile(
    run_file: dict[str, Any],
    harness: str,
    controller: str,
    params_fingerprint: str,
    execution_plan_fingerprint: str,
    run_command: str,
    validator_command: str,
    validation_output: str,
    validator_version: str,
    execution_transport: str = "",
    mcp_contract_version: str = "",
    host_bindings_digest: str | None = None,
    controller_assignment_digest: str | None = None,
) -> str | None:
    """Persist a runfile validation record and return its opaque ID.

    The record is retained in memory for test-mode calls and persisted onto
    the ticket when running under an agentic-perf ticket.  Execution must use
    this ID rather than supplying an independent runfile.
    """
    from providers.execution import AuditedAsyncHTTPClient

    ticket_id = os.environ.get("TICKET_ID", "")
    validation_id = f"val-{uuid.uuid4().hex}"
    runfile_digest = _runfile_fingerprint(run_file)
    record = {
        "validation_id": validation_id,
        "approval_scoped_attempts": True,
        "attempt_id": validation_id,
        "execution_intent_id": validation_id,
        "execution_plan_step_id": str(
            (os.environ.get("EXECUTION_PLAN_STEP_ID") or "current")
        ),
        "run_file": run_file,
        "runfile_fingerprint": runfile_digest,
        "harness": harness,
        "controller": controller,
        "params_fingerprint": params_fingerprint,
        "execution_plan_fingerprint": execution_plan_fingerprint,
        "execution_intent_digest": _execution_intent_digest(
            runfile_digest, execution_plan_fingerprint, harness, controller, run_command
        ),
        "run_command": run_command,
        "validator_command": validator_command,
        "validator_version": validator_version,
        "validation_output": _validation_output_descriptor(
            ticket_id, validation_output
        ),
    }
    if host_bindings_digest is not None:
        record["host_bindings_fingerprint"] = host_bindings_digest
    if controller_assignment_digest is not None:
        record["controller_assignment_fingerprint"] = controller_assignment_digest
    if execution_transport == "crucible_mcp":
        record.update(
            {
                "execution_transport": execution_transport,
                "mcp_contract_version": mcp_contract_version or "3",
                "crucible_idempotency_key": (
                    f"{ticket_id or 'external'}:crucible:{validation_id}"
                ),
            }
        )
    creator = _validation_creator()
    _validation_records[validation_id] = record | {
        "state": "executable",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "creator": creator,
    }

    state_store_url = os.environ.get(
        "STATE_STORE_URL",
        "http://localhost:8090",
    )
    if not ticket_id:
        return validation_id

    try:
        from agents.server_utils import ticket_state_headers

        headers = ticket_state_headers()
        async with AuditedAsyncHTTPClient(
            timeout=10.0,
            headers=headers,
        ) as client:
            ticket_response = await client.get(
                f"{state_store_url}/api/v1/tickets/{ticket_id}",
            )
            ticket_response.raise_for_status()
            current_ticket = ticket_response.json()
            ticket_cf = current_ticket.get("custom_fields") or {}
            if (
                host_bindings_digest is not None
                and _ticket_host_bindings_fingerprint(current_ticket)
                != host_bindings_digest
            ):
                raise ValueError(
                    "ticket host bindings changed while validation was being persisted"
                )
            if (
                controller_assignment_digest is not None
                and _ticket_controller_assignment_fingerprint(current_ticket)
                != controller_assignment_digest
            ):
                raise ValueError(
                    "ticket controller assignment changed while validation was being persisted"
                )
            plan = ticket_cf.get("execution_plan") or {}
            if isinstance(plan.get("current_step"), int):
                record["execution_plan_step_id"] = str(plan["current_step"])
                _validation_records[validation_id]["execution_plan_step_id"] = str(
                    plan["current_step"]
                )
            capability_response = await client.post(
                f"{state_store_url}/api/v1/tickets/{ticket_id}/validations/capability",
                headers={
                    "X-Agentic-Perf-Benchmark-Validator": os.environ.get(
                        "AGENTIC_PERF_BENCHMARK_VALIDATOR_TOKEN", ""
                    ),
                    **_validation_identity_headers(creator),
                },
            )
            capability_response.raise_for_status()
            capability = capability_response.json()["capability"]
            for _ in range(3):
                manifest = (
                    ticket_response.json()
                    .get("custom_fields", {})
                    .get("benchmark_validations", {})
                )
                response = await client.post(
                    f"{state_store_url}/api/v1/tickets/{ticket_id}/validations",
                    json={
                        "record": record,
                        "expected_version": manifest.get("version", 0),
                    },
                    headers={
                        "X-Agentic-Perf-Validation-Capability": capability,
                        **_validation_identity_headers(creator),
                    },
                )
                if response.status_code != 409:
                    if response.status_code >= 400:
                        # Surface the store's rejection reason: a silent
                        # raise_for_status here cost hours of debugging
                        # (the 422 'execution plan fingerprint does not
                        # match' rejection was invisible in the logs).
                        logger.warning(
                            "[benchmark] validation persist rejected with %s: %s",
                            response.status_code,
                            response.text[:300],
                        )
                    response.raise_for_status()
                    break
                ticket_response = await client.get(
                    f"{state_store_url}/api/v1/tickets/{ticket_id}"
                )
                ticket_response.raise_for_status()
            else:
                response.raise_for_status()
        logger.info(
            "[benchmark] Persisted benchmark validation %s for %s (%s)",
            validation_id,
            ticket_id,
            harness,
        )
        return validation_id
    except Exception:
        logger.warning(
            "Failed to persist benchmark validation for %s",
            ticket_id,
            exc_info=True,
        )
        _validation_records.pop(validation_id, None)
        return None


_HARNESS_ALLOWED_BINARIES: dict[str, frozenset[str]] = {
    "crucible": frozenset(
        {
            "crucible",
            "/usr/local/bin/crucible",
            "/usr/bin/crucible",
            "/opt/crucible/bin/crucible",
        }
    ),
    "zathras": frozenset({"burden", "/opt/zathras/bin/burden"}),
    "kube-burner": frozenset({"kube-burner"}),
    "vstorm": frozenset({"vstorm", "/opt/vstorm/vstorm"}),
    "forge": frozenset({"run_cli", "/opt/forge/bin/run_cli"}),
    "clusterbuster": frozenset({"clusterbuster", "/opt/clusterbuster/clusterbuster"}),
    "k8s-netperf": frozenset({"k8s-netperf", "/usr/local/bin/k8s-netperf"}),
}

# Reject every shell control/grouping/redirection metacharacter, including a
# single ``&`` (backgrounds the first command and runs the rest) and newlines
# (start a second command line). The first-token binary allowlist below still
# applies on top of this check.
_SHELL_INJECTION_RE = re.compile(r"[;&|<>()`\n\r]|\$\(")


def _validate_run_command(
    run_command: str,
    harness: str,
) -> tuple[bool, str]:
    """Validate that run_command is a known harness binary, not arbitrary shell."""
    allowed = _HARNESS_ALLOWED_BINARIES.get(harness)
    if allowed is None:
        return False, f"Unknown harness {harness!r}"

    if _SHELL_INJECTION_RE.search(run_command):
        return False, (f"run_command contains shell metacharacters: {run_command!r}")

    try:
        tokens = shlex.split(run_command)
    except ValueError:
        return False, "run_command is malformed"

    binary = tokens[0] if tokens else ""
    if not binary:
        return False, "run_command is empty after parsing"

    if binary not in allowed:
        return False, (
            f"Binary {binary!r} not allowed for harness {harness!r} "
            f"(allowed: {', '.join(sorted(allowed))})"
        )

    return True, "OK"


# Harnesses admitted under ssh_key_management=no_changes because no
# runfile-derived text is interpolated into a controller shell command. The
# bar for adding one is deliberate. Most "binary-only" branches still
# interpolate runfile fields into an unquoted remote command (kube-burner
# config/templates, benchmark-runner container_image/kubeconfig_path/
# artifacts_dir, zathras host_config_name, isoscale kubeconfig, vstorm
# cli_args, forge presets/cli_args, clusterbuster kubeconfig), so a hostile
# runfile could inject ``;``, ``$()``, or backticks and run arbitrary commands
# (for example ssh-keygen) under no_changes. boot-time qualifies only in the
# narrow sense that its controller-side SSH command is the fixed ``echo ALIVE``
# probe in agents/benchmark/harnesses/boot_time.py and its install/metadata
# subprocesses take an argv list. That is a statement about this repository's
# command construction: the boot-time helper scripts themselves are trusted
# external repository content and are not audited here for key mutation. This
# set is an interpolation guarantee, not a proof that a harness never touches
# SSH keys. isoscale runs ssh-keygen directly; Arcaflow and
# setup_passwordless_ssh keep their own key-managing guards.
_KEY_FREE_HARNESSES: frozenset[str] = frozenset({"boot-time"})


async def _ssh_key_preflight(restricted: bool, harness: str) -> dict[str, str] | None:
    if not restricted:
        return None
    if harness == "crucible":
        if _crucible_mcp is None:
            # Without an MCP adapter we cannot observe or enforce the
            # controller's no-key contract for this validation. This is a
            # controller capability gap, not a reason to relax the directive.
            return ssh_key_capability_unverified(harness)
        try:
            await _crucible_mcp.health_check()
        except Exception:
            logger.warning(
                "Could not verify Crucible SSH key management capability",
                exc_info=True,
            )
            return ssh_key_capability_unverified(harness)
        if supports_no_key_launch(_crucible_mcp.contract_info):
            return None
        return ssh_key_rejection(
            harness,
            "The controller has no verified no-key launch mode. Legacy Crucible generates a run key pair and temporarily appends the public key to controller authorized_keys.",
        )
    if harness in _KEY_FREE_HARNESSES:
        return None
    return ssh_key_rejection(harness)


async def _crucible_no_key_capability_rejection() -> dict[str, Any] | None:
    """Re-probe the live controller immediately before each ``start_run``.

    The preflight result can be based on a cached contract snapshot. A
    controller downgrade between planning and launch must fail closed rather
    than allow a legacy key-generating run under ``no_changes``.
    """
    if _crucible_mcp is None:
        return ssh_key_capability_unverified("crucible")
    try:
        await _crucible_mcp.health_check()
    except Exception:
        logger.warning(
            "Could not re-verify Crucible SSH key management capability "
            "immediately before start_run",
            exc_info=True,
        )
        return ssh_key_capability_unverified("crucible")
    if supports_no_key_launch(_crucible_mcp.contract_info):
        return None
    return ssh_key_rejection(
        "crucible",
        "The controller no longer advertises a verified no-key launch mode; "
        "start_run was not called because it could generate or authorize an "
        "SSH key.",
    )


async def _crucible_identity_preflight(controller: str) -> dict | None:
    """Reject a crucible execution whose controller identity is not ready.

    Runs the shared read-only ``/root/.crucible/identity`` probe over SSH.
    Returns ``None`` when the identity is ready (or the probe could not run —
    fail-open, matching the provisioning verification warning path), or a
    rejection dict describing exactly how to remediate when the identity file
    is missing its ``CRUCIBLE_EMAIL``.
    """
    probe = crucible_identity_probe_command()
    try:
        result = await _ssh.run(controller, probe, timeout=15)
    except Exception:
        # The probe is advisory: an SSH failure here must not block a run
        # that verification already cleared.
        logger.warning(
            "Read-only Crucible identity preflight failed for %s",
            controller,
            exc_info=True,
        )
        return None
    if result.exit_code != 0:
        logger.warning(
            "Crucible identity preflight probe exited %d for %s",
            result.exit_code,
            controller,
        )
        return None
    marker = (result.stdout or "").strip().splitlines()[-1] if result.stdout else ""
    if marker == "identity=1":
        return None
    if marker != "identity=0":
        # Unparseable output: fail open rather than rejecting on a probe
        # contract we do not control.
        logger.warning(
            "Crucible identity preflight returned unexpected output %r for %s",
            marker,
            controller,
        )
        return None
    return {
        "status": "rejected",
        "harness": "crucible",
        "reason_code": "crucible_identity_missing",
        "message": (
            "The controller's /root/.crucible/identity is missing a non-empty "
            "CRUCIBLE_EMAIL. Crucible post-processing fails after the full run "
            "completes (schema error: email does not match '^.+$'), discarding "
            "all results. Create the file with CRUCIBLE_NAME and CRUCIBLE_EMAIL "
            "on the controller before executing; no approval or run has been "
            "consumed."
        ),
    }


_FORBIDDEN_REBOOT_HOSTS = FORBIDDEN_REBOOT_HOSTS
_is_self_host = is_self_host


SKILLS_DIR = Path(__file__).resolve().parent.parent.parent / "skills"

# Module-level globals — lazily initialized by _ensure_init()
_initialized = False
_crucible_mcp: CrucibleMCPAdapter | None = None


async def _endpoint_failure_diagnostics(run_file: dict[str, Any]) -> dict[str, Any]:
    """Run harness-declared read-only probes on endpoint hosts (#1359).

    When a crucible run fails, the harness may declare read-only probe
    commands (providers/skills/crucible.py::crucible_failure_probe) whose
    output distinguishes the real failure mode — e.g. a leftover uperf
    server holding the data port — from the generic client-connection
    symptom. Bounded: SSH-reachable hosts only, at most three hosts, ten
    seconds per command, marked non-mutating, output capped per host.
    Probe failures are non-fatal and reported as such.
    """
    probe = crucible_failure_probe(run_file)
    if probe is None or _ssh is None:
        return {}
    fields = _ticket.get("custom_fields", {}) if _ticket else {}
    hw = fields.get("ssh_hardware_ips") or fields.get("assigned_hardware_ips") or {}
    hosts: list[str] = []
    controller = hw.get("controller")
    if isinstance(controller, str) and controller:
        hosts.append(controller)
    targets = hw.get("targets")
    if isinstance(targets, list):
        hosts.extend(str(target) for target in targets if target)
    hosts = list(dict.fromkeys(hosts))[:3]
    if not hosts:
        return {}
    results: dict[str, str] = {}
    for host in hosts:
        lines: list[str] = []
        for command in probe["commands"]:
            try:
                result = await _ssh.run(
                    host,
                    command,
                    timeout=10,
                    mutating=False,
                )
                output = (result.stdout or "").strip()
                # Cap per command: diagnostics, not a firehose.
                lines.append(output[:2000] if output else "(no output)")
            except Exception as exc:
                lines.append(f"(probe failed: {exc})")
        results[host] = "\n".join(lines)[:4000]
    return {
        "failure_diagnostics": {
            "name": probe["name"],
            "guidance": probe["guidance"],
            "hosts": results,
        }
    }


def _truncated_output_guidance(
    stdout: str,
    stderr: str,
    *,
    controller: str = "",
    run_id: str = "",
    artifact_files: list[str] | None = None,
) -> dict[str, str]:
    """Build truncated output + guidance for where to find full data.

    Returns a dict with 'output', 'error', and 'full_output_hint' keys
    suitable for merging into a tool response.
    """
    result: dict[str, str] = {
        "output": stdout[-3000:] if stdout else "",
        "error": stderr[-1000:] if stderr else "",
    }
    hints: list[str] = []
    if len(stdout) > 3000:
        hints.append(f"Output truncated to last 3000 of {len(stdout)} bytes.")
    if controller and run_id:
        hints.append(
            f"Full logs available via get_run_logs("
            f"controller='{controller}', run_id='{run_id}')."
        )
    if artifact_files:
        hints.append(
            "Local artifact files available via read_artifact_file(): "
            + ", ".join(artifact_files)
        )
    if hints:
        result["full_output_hint"] = " ".join(hints)
    return result


_ssh = None
_skill_provider = None
_crucible_context = None
_repo_cache = None
_ticket: dict[str, Any] = {}
_validation_records: dict[str, dict[str, Any]] = {}
_BENCHMARK_OPERATION_LEASE_TTL_SECONDS = 900.0
_BENCHMARK_OPERATION_LEASE_RENEW_INTERVAL_SECONDS = 300.0
_BENCHMARK_OPERATION_RENEW_RETRY_INITIAL_SECONDS = 1.0
_BENCHMARK_OPERATION_RENEW_RETRY_MAX_SECONDS = 30.0


class _BenchmarkOperation:
    """Small async adapter over the shared fenced operation registry."""

    def __init__(self, key: str, request_hash: str, owner: str) -> None:
        self.key = key
        self.request_hash = request_hash
        self.owner = owner
        self._client = None
        self._local = None
        self.benchmark_aliases: tuple[str, str] | None = None
        self._renewal_stop: asyncio.Event | None = None
        self._renewal_task: asyncio.Task[BaseException | None] | None = None
        self._renewal_failure: BaseException | None = None
        self._renewal_pending_failure: BaseException | None = None
        self._initial_lease_deadline: float | None = None
        self._renewal_inflight = False
        self._renewal_state_changed: asyncio.Event | None = None
        self._cleanup_task: asyncio.Task[None] | None = None
        self._closed = False

    async def acquire(self) -> tuple[dict[str, Any], str]:
        from providers.tracing.client import TraceClient

        token = os.environ.get("AGENTIC_PERF_API_TOKEN", "")
        url = os.environ.get("STATE_STORE_URL", "http://localhost:8090")
        if token:
            self._client = TraceClient(url, token)
            self._initial_lease_deadline = (
                asyncio.get_running_loop().time()
                + _BENCHMARK_OPERATION_LEASE_TTL_SECONDS
            )
            try:
                result = await asyncio.to_thread(
                    self._client.operation_acquire,
                    self.key,
                    self.request_hash,
                    _BENCHMARK_OPERATION_LEASE_TTL_SECONDS,
                    self.benchmark_aliases,
                )
            except Exception as exc:
                # Acquire uses HTTP 409 for lease, transition and input conflicts.
                # All three block launch until the requested operation is reconciled.
                cause = exc
                while cause is not None:
                    response = getattr(cause, "response", None)
                    status_code = getattr(response, "status_code", None)
                    if status_code is not None:
                        if status_code == 409:
                            return {}, "attempt_in_progress"
                        return {}, "unavailable"
                    cause = cause.__cause__
                return {}, "unavailable"
            return result.get("operation", {}), result.get("status", "")
        from paths import TRACE_DB_PATH
        from state_store.trace_store import (
            OperationLeaseError,
            OperationTransitionError,
            TraceStore,
        )

        self._local = TraceStore(TRACE_DB_PATH)
        self._initial_lease_deadline = (
            asyncio.get_running_loop().time() + _BENCHMARK_OPERATION_LEASE_TTL_SECONDS
        )
        try:
            operation, status = await asyncio.to_thread(
                self._local.acquire_operation_result,
                self.key,
                self.request_hash,
                self.owner,
                _BENCHMARK_OPERATION_LEASE_TTL_SECONDS,
                self.benchmark_aliases,
            )
        except (OperationLeaseError, OperationTransitionError):
            operation = self._local.get_operation(self.key)
            return (operation.__dict__ if operation else {}), "in_progress"
        return operation.__dict__, status

    async def read_state(self) -> dict[str, Any] | None:
        """Read without claiming. Only an absent operation returns None."""
        token = os.environ.get("AGENTIC_PERF_API_TOKEN", "")
        url = os.environ.get("STATE_STORE_URL", "http://localhost:8090")
        if token:
            from providers.tracing.client import TraceClient

            client = TraceClient(url, token)
            try:
                result = await asyncio.to_thread(client.operation_get, self.key)
                return result["operation"]
            except Exception as exc:
                cause = exc.__cause__ or exc
                if (
                    isinstance(cause, httpx.HTTPStatusError)
                    and cause.response.status_code == 404
                ):
                    return None
                raise
            finally:
                await asyncio.to_thread(client.close)
        else:
            from paths import TRACE_DB_PATH
            from state_store.trace_store import TraceStore

            store = TraceStore(TRACE_DB_PATH)
            try:
                record = await asyncio.to_thread(store.get_operation, self.key)
                return record.__dict__ if record else None
            finally:
                await asyncio.to_thread(store.close)

    async def peek_terminal(self) -> dict[str, Any] | None:
        """Best-effort replay before the fenced acquire path."""
        try:
            operation = await self.read_state()
        except Exception:
            logger.warning(
                "Benchmark replay lookup failed for %s", self.key, exc_info=True
            )
            return None
        return operation if operation and operation.get("state") == "terminal" else None

    async def start_renewal(self, operation: dict[str, Any]) -> None:
        """Keep this fenced execution lease alive until terminalization.

        The registry client is synchronous, so each renewal runs in a worker
        thread while the Crucible process and progress callbacks use the event
        loop. The completion callback also stops the heartbeat if the tool
        exits through an unexpected exception or cancellation path.
        """
        if self._renewal_task is not None:
            return
        self._renewal_stop = asyncio.Event()
        self._renewal_state_changed = asyncio.Event()
        self._renewal_task = asyncio.create_task(
            self._renew_operation_lease(operation, self._renewal_stop),
            name=f"benchmark-operation-renew:{self.key}",
        )
        parent_task = asyncio.current_task()
        if parent_task is not None:
            stop = self._renewal_stop

            def cleanup_after_parent(_task: asyncio.Task[Any]) -> None:
                stop.set()
                if self._closed:
                    return

                async def cleanup() -> None:
                    try:
                        await self.close()
                    except Exception:
                        logger.exception(
                            "benchmark operation cleanup failed for %s", self.key
                        )

                self._cleanup_task = asyncio.create_task(
                    cleanup(), name=f"benchmark-operation-cleanup:{self.key}"
                )

            parent_task.add_done_callback(cleanup_after_parent)

    async def _renew_operation_lease(
        self, operation: dict[str, Any], stop: asyncio.Event
    ) -> BaseException | None:
        loop = asyncio.get_running_loop()
        lease_deadline = self._initial_lease_deadline or (
            loop.time() + _BENCHMARK_OPERATION_LEASE_TTL_SECONDS
        )
        interval = min(
            _BENCHMARK_OPERATION_LEASE_RENEW_INTERVAL_SECONDS,
            _BENCHMARK_OPERATION_LEASE_TTL_SECONDS / 3,
        )
        retry_delay: float | None = None
        while True:
            remaining = lease_deadline - loop.time()
            if remaining <= 0:
                failure = self._renewal_pending_failure or TimeoutError(
                    "benchmark operation lease expired before renewal was confirmed"
                )
                self._renewal_failure = failure
                self._renewal_state_changed.set()
                return failure
            wait_for = min(retry_delay or interval, remaining)
            try:
                await asyncio.wait_for(stop.wait(), timeout=wait_for)
                return self._renewal_pending_failure
            except asyncio.TimeoutError:
                try:
                    token = int(operation["fencing_generation"])
                    renew_started = loop.time()
                    self._renewal_inflight = True
                    self._renewal_state_changed.set()
                    if self._client is not None:
                        renewal_result = await asyncio.to_thread(
                            self._client.operation_transition,
                            self.key,
                            "renew",
                            token,
                            ttl_seconds=_BENCHMARK_OPERATION_LEASE_TTL_SECONDS,
                        )
                    elif self._local is not None:
                        renewal_result = await asyncio.to_thread(
                            self._local.renew_operation,
                            self.key,
                            self.owner,
                            token,
                            _BENCHMARK_OPERATION_LEASE_TTL_SECONDS,
                        )
                    else:
                        raise RuntimeError("benchmark operation registry unavailable")
                    self._renewal_failure = None
                    self._renewal_pending_failure = None
                    lease_deadline = (
                        renew_started + _BENCHMARK_OPERATION_LEASE_TTL_SECONDS
                    )
                    renewed_operation = (
                        renewal_result.get("operation", {})
                        if isinstance(renewal_result, dict)
                        else renewal_result.__dict__
                    )
                    renewed_expiry = renewed_operation.get("lease_expires_at")
                    if renewed_expiry:
                        try:
                            expiry = datetime.fromisoformat(renewed_expiry)
                            remaining = (
                                expiry - datetime.now(timezone.utc)
                            ).total_seconds()
                            lease_deadline = min(
                                lease_deadline,
                                loop.time() + max(0.0, remaining),
                            )
                        except (TypeError, ValueError):
                            pass
                    self._renewal_inflight = False
                    self._renewal_state_changed.set()
                    retry_delay = None
                except Exception as exc:
                    self._renewal_pending_failure = exc
                    self._renewal_inflight = False
                    self._renewal_state_changed.set()
                    if self._authoritative_lease_rejection(exc):
                        self._renewal_failure = exc
                        return exc
                    retry_delay = min(
                        _BENCHMARK_OPERATION_RENEW_RETRY_INITIAL_SECONDS
                        if retry_delay is None
                        else retry_delay * 2,
                        _BENCHMARK_OPERATION_RENEW_RETRY_MAX_SECONDS,
                    )

    @staticmethod
    def _authoritative_lease_rejection(exc: BaseException) -> bool:
        """Recognize registry responses proving this fencing lease is stale."""
        cause: BaseException | None = exc
        while cause is not None:
            if type(cause).__name__ in {
                "OperationLeaseError",
                "OperationTransitionError",
            }:
                return True
            status_code = getattr(getattr(cause, "response", None), "status_code", None)
            if status_code == 409:
                return True
            cause = cause.__cause__
        return False

    async def _await_renewal_resolution(self) -> None:
        """Let transient renewal failures retry before finalizing the operation."""
        task = self._renewal_task
        changed = self._renewal_state_changed
        if task is None or changed is None:
            return
        while not task.done():
            changed.clear()
            if not self._renewal_inflight and self._renewal_pending_failure is None:
                return
            if task.done():
                break
            await changed.wait()

    async def stop_renewal(self) -> BaseException | None:
        """Stop and join renewal before mutating or closing the operation."""
        task = self._renewal_task
        stop = self._renewal_stop
        if task is None or stop is None:
            return self._renewal_failure or self._renewal_pending_failure
        stop.set()
        try:
            failure = await asyncio.shield(task)
        except asyncio.CancelledError:
            # Let an in-flight synchronous renewal finish before its client is
            # closed. The caller's cancellation is still propagated.
            try:
                await task
            finally:
                self._renewal_task = None
                self._renewal_stop = None
            raise
        self._renewal_task = None
        self._renewal_stop = None
        return failure or self._renewal_failure or self._renewal_pending_failure

    async def transition(
        self, action: str, operation: dict[str, Any], **kwargs: Any
    ) -> dict[str, Any]:
        token = int(operation["fencing_generation"])
        if self._client is not None:
            result = await asyncio.to_thread(
                self._client.operation_transition,
                self.key,
                action,
                token,
                **kwargs,
            )
            return result.get("operation", {})
        method = {
            "prepared": "mark_prepared",
            "side-effect-started": "mark_side_effect_started",
            "external-id": "attach_external_id",
            "complete": "complete",
            "fail": "fail",
            "indeterminate": "mark_indeterminate",
            "release": "release",
        }[action]
        call_kwargs = {"descriptor": kwargs.get("descriptor", {})}
        if action in {"prepared", "side-effect-started", "release"}:
            call_kwargs = {}
        elif action == "external-id":
            call_kwargs = {"external_ids": kwargs.get("external_ids", {})}
        result = await asyncio.to_thread(
            getattr(self._local, method), self.key, self.owner, token, **call_kwargs
        )
        return result.__dict__

    async def close(self) -> None:
        if self._closed:
            return
        await self.stop_renewal()
        try:
            if self._client is not None:
                await asyncio.to_thread(self._client.close)
            if self._local is not None:
                self._local.close()
        finally:
            self._closed = True

    async def release(self, operation: dict[str, Any]) -> None:
        """Relinquish a pre-side-effect lease without terminalizing (#1357).

        Stops lease renewal first — a renewal racing the release would
        either fail on the released record or resurrect the lease.
        """
        await self._await_renewal_resolution()
        await self.stop_renewal()
        await self.transition("release", operation)

    async def terminalize(
        self,
        operation: dict[str, Any],
        outcome: str,
        descriptor: dict[str, Any],
    ) -> bool:
        """Persist a terminal outcome; retry ambiguous writes as indeterminate."""
        await self._await_renewal_resolution()
        renewal_failure = await self.stop_renewal()
        renewal_failed = renewal_failure is not None
        if renewal_failed:
            requested_outcome = outcome
            benchmark_result = descriptor.get("benchmark_result")
            outcome = "indeterminate"
            failure_descriptor: dict[str, Any] = {
                key: value
                for key, value in descriptor.items()
                if key not in {"outcome", "benchmark_result"}
            }
            failure_descriptor.update(
                {
                    "outcome": "lease_renewal_failed",
                    "requested_outcome": requested_outcome,
                    "renewal_error_type": type(renewal_failure).__name__,
                }
            )
            if isinstance(benchmark_result, dict):
                compact_result = {
                    key: benchmark_result[key]
                    for key in (
                        "exit_code",
                        "harness",
                        "run_id",
                        "run_dir",
                        "validation_id",
                    )
                    if key in benchmark_result
                }
                compact_result.update(
                    {
                        "status": "indeterminate",
                        "message": "Lease renewal was not confirmed; reconcile this run",
                    }
                )
                failure_descriptor["benchmark_result"] = compact_result
            descriptor = failure_descriptor
        try:
            await self.transition(outcome, operation, descriptor=descriptor)
            return not renewal_failed
        except Exception:
            logger.exception("benchmark operation terminal write failed")
            if outcome != "indeterminate":
                try:
                    await self.transition(
                        "indeterminate",
                        operation,
                        descriptor={
                            "outcome": "indeterminate",
                            "terminal_write_failed": True,
                        },
                    )
                    return False
                except Exception:
                    logger.exception("benchmark operation indeterminate write failed")
        return False


def _cached_execution(ticket_id: str, cached: dict, key: str) -> dict:
    result = _replay_operation_result(ticket_id, cached)
    return {
        "existing_operation": True,
        "message": f"Replayed benchmark attempt: {result.get('message') or result.get('status')}",
        **{
            k: v
            for k, v in result.items()
            if k not in {"message", "existing_operation"}
        },
        "operation_id": key,
    }


def _replay_binding_error(
    operation: dict, approval_id: str | None, execution: dict
) -> str | None:
    """Reject explicit IDs on unbound legacy records. Scoped intents bind their minting approval."""
    if not approval_id:
        return None
    bound_id = (operation.get("external_ids") or {}).get("approval_request_id")
    if (
        not bound_id
        and execution.get("execution_intent_id")
        == f"{execution.get('validation_id')}:{approval_id}"
    ):
        return None
    if bound_id != approval_id:
        return json.dumps(
            {"status": "rejected", "reason_code": "approval_binding_mismatch"}
        )
    return None


def _validation_operation(
    key: str, digest: str, validation_id: str, record: dict
) -> _BenchmarkOperation:
    guard = _BenchmarkOperation(
        key, digest, os.environ.get("AGENTIC_PERF_INSTANCE_NAME", socket.gethostname())
    )
    legacy_intent = record.get("execution_intent_id") or validation_id
    guard.benchmark_aliases = (validation_id, legacy_intent)
    return guard


def _attempt_in_progress(operation_key: str, *, released: bool = False) -> str:
    return json.dumps(
        {
            "status": "rejected",
            "reason_code": "attempt_in_progress",
            "operation_id": operation_key,
            "message": (
                "The pre-launch lease was released. Resume the unfinished attempt with its original approval."
                if released
                else "Resume the attempt with its original approval or reconcile its operation before retrying."
            ),
        }
    )


async def _lookup_attempt_operation(
    validation: dict,
    approval: dict | None,
    controller: str,
    harness: str,
    *,
    replay: bool,
    reconnect: bool = False,
) -> tuple[str, dict | None, str | None]:
    """Read both identities of a rewritten approval before permitting a new launch."""

    def identity(record: dict) -> tuple[str, str]:
        key, digest, _ = _benchmark_intent_identity(
            os.environ.get("TICKET_ID", ""),
            validation["validation_id"],
            record,
            controller,
            harness,
            validation.get("run_command") or "crucible run",
        )
        return key, digest

    def reject(key: str, reason: str, **detail: object) -> tuple[str, None, str]:
        return (
            key,
            None,
            json.dumps(
                {
                    "status": "rejected",
                    "reason_code": reason,
                    "operation_id": key,
                    **detail,
                }
            ),
        )

    owner = os.environ.get("AGENTIC_PERF_INSTANCE_NAME", socket.gethostname())
    if approval is None:
        approval = {}  # Legacy validation-only replay.
    elif not valid_attempt_approval(approval):
        return reject("", "malformed_approval")
    key, digest = identity(attempt_record(validation, approval))
    guard = _BenchmarkOperation(key, digest, owner)
    legacy = approval.get("legacy_execution_intent_id")
    old = None
    try:
        # Only a single-key replay has a fenced acquire on that same key
        # to catch a failed peek. Alias reads must fail closed.
        operation = (
            await guard.peek_terminal()
            if replay and not legacy
            else await guard.read_state()
        )
        if legacy and (not operation or operation.get("state") == "terminal"):
            old_key, old_digest = identity(
                {**validation, "execution_intent_id": legacy}
            )
            old = await _BenchmarkOperation(old_key, old_digest, owner).read_state()
    except Exception as exc:
        return reject(
            key,
            "attempt_state_unavailable",
            retryable=True,
            error=str(exc.__cause__ or exc),
        )
    if legacy and old:
        bound = (old.get("external_ids") or {}).get("approval_request_id")
        if not bound:
            return reject(old_key, "approval_binding_mismatch")
        # The validation key was shared by several approvals.
        # A no-argument reconnect can select an unused, migrated approval.
        # Replay the completed legacy run instead of starting that approval.
        unused_reconnect = (
            reconnect
            and not approval.get("consumed_at")
            and not operation
            and old.get("state") == "terminal"
        )
        if bound == approval["approval_request_id"] or unused_reconnect:
            if operation and operation.get("state") == old.get("state") == "terminal":
                fields = ("terminal_outcome", "external_ids", "result_descriptor")
                if old.get("request_hash") != old_digest or any(
                    operation.get(k) != old.get(k) for k in fields
                ):
                    return reject(
                        key,
                        "conflicting_terminal_operations",
                        legacy_operation_id=old_key,
                    )
            elif not operation:
                key, digest, operation = old_key, old_digest, old
                if replay and old.get("state") != "terminal":
                    return key, None, _attempt_in_progress(key)
    if operation and operation.get("request_hash") != digest:
        if replay and not legacy:
            return key, None, None
        return reject(key, "attempt_request_hash_mismatch")
    if (
        legacy
        and replay
        and operation
        and operation.get("state")
        in {"lease_acquired", "prepared", "side_effect_started"}
    ):
        return key, None, _attempt_in_progress(key)
    return key, operation, None


async def _predecessor_rejection(
    validation: dict,
    previous: dict,
    controller: str,
    harness: str,
    *,
    require_failure: bool,
) -> str | None:
    """A released pre-launch lease is unfinished. Resume it with its original approval."""
    key, operation, rejection = await _lookup_attempt_operation(
        validation, previous, controller, harness, replay=False
    )
    if rejection:
        return rejection
    if operation is None:
        if not require_failure:
            return None
        reason = "attempt_not_started"
    elif operation.get("state") != "terminal":
        return _attempt_in_progress(key, released=operation.get("state") == "released")
    elif operation.get("terminal_outcome") not in {
        "success",
        "failure",
        "cancelled",
        "rejected",
    }:
        return json.dumps(
            {
                "status": "rejected",
                "reason_code": "attempt_indeterminate",
                "operation_id": key,
                "message": "Reconcile the predecessor with the controller before starting another attempt.",
            }
        )
    elif require_failure:
        binding_error = _replay_binding_error(
            operation,
            previous["approval_request_id"],
            attempt_record(validation, previous),
        )
        # Before approval consumption a legacy automatic attempt can fail
        # without attaching its approval ID. Its verified request hash and
        # approval_required descriptor identify this pre-launch failure.
        number = previous.get("automatic_attempt_no") or 0
        intent = previous.get("execution_intent_id")
        validation_intent = (
            validation.get("execution_intent_id") or validation["validation_id"]
        )
        legacy_attempt = (number == 1 and intent == validation_intent) or (
            number > 1
            and previous.get("legacy_execution_intent_id") == validation_intent
            and intent == f"{validation['validation_id']}:automatic:{number}"
        )
        unbound_prelaunch_failure = (
            legacy_attempt
            and not (operation.get("external_ids") or {}).get("approval_request_id")
            and (operation.get("result_descriptor") or {}).get("outcome")
            == "approval_required"
        )
        if binding_error and not unbound_prelaunch_failure:
            return binding_error
        if operation["terminal_outcome"] == "failure":
            return None
        reason = "attempt_not_failed"
    else:
        return None
    return json.dumps(
        {"status": "rejected", "reason_code": reason, "operation_id": key}
    )


async def _terminal_replay_payload(
    validation_id: str | None,
    controller: str,
    harness_name: str,
    validation: dict,
    approval: dict,
    approval_id: str | None,
    *,
    reconnect: bool,
) -> str | None:
    """Return the durable result of a terminal execution, if one exists.

    A retry of a completed execution must return its recorded result
    without relaunching — and, in the controller-MCP preflight (#1425),
    without health-checking or remediating the controller service: the
    result is already durable, so the service's state is irrelevant.
    """
    if not validation_id:
        return None
    ticket_id = os.environ.get("TICKET_ID", "")
    if not validation:
        return None
    replay_key, replay_operation, rejection = await _lookup_attempt_operation(
        validation,
        approval or None,
        controller,
        harness_name,
        replay=True,
        reconnect=reconnect,
    )
    if rejection:
        return rejection
    if not replay_operation or (
        approval.get("legacy_execution_intent_id")
        and replay_operation.get("state") != "terminal"
    ):
        return None
    binding_error = _replay_binding_error(
        replay_operation, approval_id, attempt_record(validation, approval)
    )
    if binding_error:
        return binding_error
    descriptor = replay_operation.get("result_descriptor") or {}
    cached = descriptor.get("benchmark_result") or descriptor.get("result")
    if isinstance(cached, dict):
        return json.dumps(_cached_execution(ticket_id, cached, replay_key))
    if not approval.get("legacy_execution_intent_id"):
        return None
    return json.dumps(
        {
            "status": replay_operation.get("terminal_outcome") or "indeterminate",
            "operation_id": replay_key,
            "existing_operation": True,
        }
    )


async def _ensure_crucible_mcp_available(*, allow_start: bool) -> str | None:
    """Health-check the controller's Crucible MCP service (#1425).

    ``crucible update`` can stop ``crucible-mcp-server`` while
    ``services.json`` still shows it enabled, leaving the agent unable to
    obtain a validation id with no actionable error (PERF-887B82D7). This
    preflight actually round-trips the contract probe (a cached connection
    may be stale) and returns a clear, actionable error payload — or None
    when the service is healthy.

    ``allow_start`` gates the one remediation attempt: validation stays
    read-only (it never starts services), while execution — which starts
    far heavier things — may start a stopped service on the controller
    before retrying. Configuration and contract-version failures are
    never remediated; only unreachable-service failures are.
    """
    if _crucible_mcp is None:
        return None
    health_check = getattr(_crucible_mcp, "health_check", None)
    if health_check is None:
        # Adapters without a health probe (e.g. test doubles) cannot be
        # checked; the contract call itself will surface any problem.
        return None
    try:
        await health_check()
        return None
    except CrucibleMCPError as exc:
        # Configuration, authentication, or contract problems are not
        # service problems; restarting would not help and could disrupt a
        # healthy controller.
        return json.dumps(
            {
                "status": "failed",
                "reason_code": "controller_mcp_unavailable",
                "message": (
                    f"The controller's Crucible MCP service failed its "
                    f"contract check: {_redact_ticket_text(str(exc))}. Check the crucible_mcp "
                    f"configuration (URL, port, secret) for the controller."
                ),
            }
        )
    except Exception as exc:
        # Remediation is reserved for reachability failures — the service
        # is not listening. An HTTP status, authentication, or request
        # failure means the service IS running; restarting it would be an
        # unnecessary mutating action that also obscures the real
        # problem.
        remediable = _is_controller_mcp_reachability_error(exc)
        if remediable:
            remediation = (
                f"Start it on the controller "
                f"(e.g. `{CRUCIBLE_MCP_SERVICE_START_COMMAND}` on "
                f"{_crucible_mcp.controller}) and retry."
            )
        else:
            remediation = (
                "The service is running but rejected the request; check "
                "the crucible_mcp configuration (URL, port, secret) for "
                "the controller."
            )
        # Never auto-start when the configured endpoint is an override
        # (proxy, alternate host): the assigned controller is not
        # necessarily where the service lives, and starting things there
        # would be an unrelated mutation.
        endpoint_host = urlparse(_crucible_mcp.endpoint()).hostname or ""
        endpoint_is_controller = endpoint_host.lower() == (
            _crucible_mcp.controller.lower().strip("[]")
        )
        if allow_start and remediable and endpoint_is_controller and _ssh is not None:
            if callable(getattr(_crucible_mcp, "trust", None)) and callable(
                getattr(_crucible_mcp, "bearer_token", None)
            ):
                token = None
                try:
                    token = await _crucible_mcp.bearer_token()
                except Exception:
                    token = None
                parsed_endpoint = urlparse(_crucible_mcp.endpoint())
                scheme = parsed_endpoint.scheme or "http"
                default_port = 443 if scheme == "https" else 80
                restart = await CrucibleServiceProbe(
                    _ssh,
                    ticket_id=str(
                        (_ticket or {}).get("id") or os.environ.get("TICKET_ID", "")
                    ),
                ).restart(
                    _crucible_mcp.controller,
                    approval_granted=True,
                    health_host=(parsed_endpoint.hostname or _crucible_mcp.controller),
                    port=parsed_endpoint.port or default_port,
                    token=token,
                    scheme=scheme,
                    trust=_crucible_mcp.trust(),
                )
                if restart.get("status") == "ok":
                    return None
                remediation = (
                    f"Restart attempt status {restart.get('status')!r}; "
                    f"probe={_redact_ticket_text(json.dumps(restart.get('probe')))}. "
                    f"{remediation}"
                )
            else:
                try:
                    started = await _ssh.run(
                        _crucible_mcp.controller,
                        CRUCIBLE_MCP_SERVICE_START_COMMAND,
                        timeout=30,
                        mutating=True,
                    )
                    if started.exit_code == 0:
                        try:
                            await _crucible_mcp.health_check()
                            return None
                        except Exception as post_start_exc:
                            remediation = (
                                "The controller MCP service was started but is "
                                f"still unhealthy ({_redact_ticket_text(_exception_leaf_text(post_start_exc))}). "
                                "Check its log on the controller."
                            )
                    else:
                        remediation = (
                            f"Attempting to start it on the controller failed "
                            f"(exit {started.exit_code}: "
                            f"{_redact_ticket_text((started.stderr or '').strip())[:300]}). "
                            f"{remediation}"
                        )
                except Exception as start_exc:
                    remediation = (
                        f"Attempting to start it on the controller failed "
                        f"({_redact_ticket_text(_exception_leaf_text(start_exc))}). {remediation}"
                    )
        detail = _redact_ticket_text(_exception_leaf_text(exc))
        lead = (
            f"The controller's Crucible MCP service is not reachable ({detail})."
            if remediable
            else f"The controller's Crucible MCP service rejected the request ({detail})."
        )
        return json.dumps(
            {
                "status": "failed",
                "reason_code": "controller_mcp_unavailable",
                "message": f"{lead} {remediation}",
            }
        )


async def _ensure_init(prefetched_ticket: dict[str, Any] | None = None):
    """Lazily initialize providers and SSH from env vars on first tool call.

    ``prefetched_ticket`` lets a caller reuse the ticket snapshot it already
    read for a harness guard, so first-call setup performs one ticket read.
    """
    global \
        _initialized, \
        _ssh, \
        _skill_provider, \
        _crucible_context, \
        _repo_cache, \
        _ticket, \
        _crucible_mcp
    if _initialized:
        return
    if prefetched_ticket is None:
        _ssh, _ticket = await build_ssh_from_ticket()
    else:
        _ssh, _ticket = await build_ssh_from_ticket(ticket=prefetched_ticket)
    _skill_provider = await build_skill_provider_async(skill_phase="benchmark")
    _crucible_context = build_crucible_context_gateway(catalog_only=False)
    try:
        _repo_cache = await build_repo_cache()
    except Exception:
        _repo_cache = None
    controller = ticket_controller_host(_ticket)
    ticket_id = str(_ticket.get("id") or os.environ.get("TICKET_ID", ""))
    if controller and ticket_id:
        _crucible_mcp = CrucibleMCPAdapter.from_config(
            controller=controller,
            ticket_id=ticket_id,
            agent_id="benchmark-agent",
        )
    _initialized = True


async def _require_tool_owner(owner_harness: str) -> None:
    """Initialize the authenticated ticket context and enforce tool ownership."""
    await _ensure_init()
    default_harness = getattr(_skill_provider, "default_harness", "")
    require_ticket_harness(
        _ticket,
        owner_harness,
        default_harness=(default_harness if isinstance(default_harness, str) else ""),
    )


def _supports_generic_execution(harness_name: str) -> bool:
    """Check the selected adapter's code-declared generic execution support."""
    # Crucible's execution adapter is implemented directly in this server;
    # other harnesses declare support beside their provider registration.
    if harness_name == _CRUCIBLE_TOOL_OWNER:
        return True
    if hasattr(_skill_provider, "supports_generic_execution_for"):
        return _skill_provider.supports_generic_execution_for(harness_name)
    provider = _skill_provider
    if hasattr(_skill_provider, "get_provider"):
        provider = _skill_provider.get_provider(harness_name)
    return bool(getattr(provider, "generic_execution_supported", False))


def _get_validated_runfile(
    validation_id: str,
    controller: str,
    harness: str,
    ticket: dict[str, Any],
) -> tuple[dict[str, Any] | None, str | None]:
    """Resolve the exact runfile previously validated for this ticket."""
    manifest = ticket.get("custom_fields", {}).get("benchmark_validations", {})
    if isinstance(manifest, dict) and isinstance(manifest.get("records"), dict):
        records = manifest.get("records", {}) if isinstance(manifest, dict) else {}
        record = records.get(validation_id)
        if isinstance(record, dict) and record.get("state") == "legacy_unapproved":
            return None, "validation token is legacy/unapproved"
        if (
            not isinstance(record, dict)
            or record.get("record_type", "validation") != "validation"
        ):
            return None, "unknown validation token"
        if record.get("state") != "executable":
            return None, "validation token is legacy/unapproved"
        supersession = next(
            (
                item
                for item in records.values()
                if isinstance(item, dict)
                and item.get("record_type") == "supersession"
                and item.get("supersedes_validation_id") == validation_id
            ),
            None,
        )
        if supersession:
            replacement = supersession.get("replacement_validation_id")
            return None, (
                "validation token is superseded"
                + (f"; replacement_validation_id={replacement}" if replacement else "")
            )
        if record.get("params_fingerprint") != _compute_params_fingerprint(
            ticket.get("custom_fields", {})
        ):
            return None, "validation token is fingerprint-mismatched"
        if record.get("execution_plan_fingerprint") != _execution_plan_fingerprint(
            ticket.get("custom_fields", {})
        ):
            return None, "validation token is execution-intent-mismatched"
        if (plan_step_params(ticket) or {}).get("workload_group") and record.get(
            "execution_plan_step_id"
        ) != str(_resolve_current_step_id(ticket)):
            return None, "validation token belongs to a different execution plan step"
    else:
        record = _validation_records.get(validation_id)

    if not isinstance(record, dict):
        return None, "unknown validation token"
    if record.get("validation_id") != validation_id:
        return None, "unknown validation token"
    if record.get("harness") != harness:
        return None, "Validation was performed for a different harness"
    if record.get("controller") != controller:
        return None, "Validation was performed for a different controller"
    run_file = record.get("run_file")
    if not isinstance(run_file, dict):
        return None, "Validation record does not contain a runfile"
    if record.get("runfile_fingerprint") != _runfile_fingerprint(run_file):
        return None, "validation token has invalid runfile fingerprint"
    if record.get("execution_transport") == "crucible_mcp":
        recorded_bindings = record.get("host_bindings_fingerprint")
        recorded_assignment = record.get("controller_assignment_fingerprint")
        current_ticket = (
            ticket if isinstance(ticket.get("custom_fields"), dict) else (_ticket or {})
        )
        current_fields = current_ticket.get("custom_fields")
        registry = (
            current_fields.get("host_bindings", {})
            if isinstance(current_fields, dict)
            else {}
        )
        if not isinstance(recorded_bindings, str):
            if isinstance(registry, dict) and registry:
                return (
                    None,
                    "validation token lacks a host registry fingerprint; revalidate",
                )
            if not isinstance(registry, dict):
                return None, "ticket host registry is malformed; revalidate"
        try:
            current_bindings = _ticket_host_bindings_fingerprint(current_ticket)
        except ValueError:
            return None, "ticket host registry is malformed; revalidate"
        if recorded_bindings is not None and current_bindings != recorded_bindings:
            return None, "ticket host bindings changed after validation; revalidate"
        current_assignment = _ticket_controller_assignment_fingerprint(current_ticket)
        if isinstance(recorded_assignment, str):
            if current_assignment != recorded_assignment:
                return (
                    None,
                    "ticket controller assignment changed after validation; revalidate",
                )
        elif (
            current_ticket.get("id") or os.environ.get("TICKET_ID")
        ) and ticket_controller_host(current_ticket) != record.get("controller"):
            return (
                None,
                "legacy validation controller no longer matches the ticket assignment; revalidate",
            )
    return run_file, None


async def _resolve_legacy_crucible_validation(
    *,
    ticket_id: str,
    validation_id: str,
    record: dict[str, Any],
    controller: str,
    harness: str,
) -> str:
    intent_key, intent_hash, _ = _benchmark_intent_identity(
        ticket_id,
        validation_id,
        record,
        controller,
        harness,
        record.get("run_command", "crucible run"),
    )
    operation_guard = _validation_operation(
        intent_key, intent_hash, validation_id, record
    )
    operation_record, acquisition = await operation_guard.acquire()
    if acquisition == "attempt_in_progress":
        await operation_guard.close()
        return _attempt_in_progress(operation_record.get("operation_key") or intent_key)
    if acquisition == "terminal":
        cached = (operation_record.get("result_descriptor") or {}).get(
            "benchmark_result"
        )
        result = (
            _replay_operation_result(ticket_id, cached)
            if isinstance(cached, dict)
            else {"status": operation_record.get("terminal_outcome", "indeterminate")}
        )
        await operation_guard.close()
        return json.dumps(
            {
                **result,
                "operation_id": intent_key,
                "existing_operation": True,
                "legacy_execution": True,
            }
        )
    if acquisition == "in_progress":
        await operation_guard.close()
        return json.dumps(
            {
                "status": "existing_operation",
                "operation_id": intent_key,
                "operation": operation_record,
                "legacy_execution": True,
                "message": (
                    "The legacy CLI run is already in flight and was not "
                    "relaunched under MCP."
                ),
            }
        )
    if acquisition != "acquired":
        await operation_guard.close()
        return json.dumps(
            {
                "status": "rejected",
                "reason_code": "operation_registry_unavailable",
                "message": "Benchmark operation registry unavailable",
            }
        )
    rejection = {
        "status": "rejected",
        "harness": harness,
        "validation_id": validation_id,
        "reason_code": "mcp_revalidation_required",
        "message": (
            "This validation predates Crucible MCP contract v3. Revalidate "
            "the exact run document before execution."
        ),
    }
    await operation_guard.terminalize(
        operation_record,
        "fail",
        {"benchmark_result": rejection},
    )
    await operation_guard.close()
    return json.dumps(rejection)


def _controller_host() -> str | None:
    """Return the ticket's explicit Crucible controller host."""
    return ticket_controller_host(_ticket)


# Skill / Doc tools (no SSH)
# ---------------------------------------------------------------------------


@mcp.tool(description=SKILL_GATEWAY_TOOL_DESCRIPTION)
async def get_skill_context(
    subject: str,
    operation: str = "bootstrap",
    ref: str = "",
    path: str = "",
    from_ref: str = "",
    query: str = "",
    max_bytes: int = 16384,
    offset_bytes: int = 0,
    cursor: str = "",
) -> str:
    """Retrieve guidance through server-owned subject and source bindings."""
    await _ensure_init()
    runfile_contract = (
        _crucible_context.get_runfile_contract()
        if subject == "harness/crucible" and _crucible_context is not None
        else None
    )
    response_overhead_bytes = (
        len(
            json.dumps(
                {"runfile_contract": runfile_contract},
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode()
        )
        if runfile_contract is not None and operation in {"list", "search"}
        else 0
    )
    response = await skill_context_gateway(
        _skill_provider,
        ticket_id=os.environ.get("TICKET_ID", ""),
        agent_name="benchmark-agent",
        phase="benchmark",
        ssh=_ssh,
        controller_host=_controller_host(),
        mcp_adapter=_crucible_mcp,
        subject=subject,
        operation=operation,
        ref=ref,
        path=path,
        from_ref=from_ref,
        query=query,
        max_bytes=max_bytes,
        offset_bytes=offset_bytes,
        cursor=cursor,
        response_overhead_bytes=response_overhead_bytes,
        local_skills_dir=SKILLS_DIR,
        repo_cache=_repo_cache,
    )
    if subject == "harness/crucible":
        if (
            operation in {"list", "search"}
            and type(max_bytes) is int
            and len(response.encode("utf-8")) + response_overhead_bytes - 1 > max_bytes
        ):
            too_small = {
                "found": False,
                "operation": operation,
                "reason": "page_too_small",
                "message": (
                    "max_bytes cannot fit the run-file contract and complete result envelope."
                ),
            }
            error_response = json.dumps(
                too_small, ensure_ascii=False, separators=(",", ":")
            )
            if len(error_response.encode("utf-8")) > max_bytes:
                error_response = json.dumps(
                    {"reason": "page_too_small"}, ensure_ascii=False
                )
            if len(error_response.encode("utf-8")) > max_bytes:
                return "{}"
            return error_response
        return _with_crucible_runfile_contract(response, runfile_contract)
    return response


@mcp.tool()
async def read_skills(docs: list[dict]) -> str:
    """Read local skill documents for harnesses that still use the legacy fallback."""
    await _ensure_init()
    results = []
    for doc in docs:
        harness = doc.get("harness") or doc.get("category", "")
        filename = doc.get("filename") or doc.get("name", "")
        if isinstance(harness, str) and harness.strip().lower() == "crucible":
            results.append(
                {
                    "found": False,
                    "harness": harness,
                    "filename": filename,
                    "message": (
                        "Use get_skill_context(subject='harness/crucible', "
                        "operation='bootstrap')."
                    ),
                }
            )
        elif harness in {"kube-burner", "k8s-netperf"}:
            results.append(
                {
                    "found": False,
                    "harness": harness,
                    "filename": filename,
                    "message": (
                        f"Use get_skill_context(subject='harness/{harness}', "
                        "operation='bootstrap')."
                    ),
                }
            )
        else:
            results.extend(read_skill_documents(SKILLS_DIR, [doc]))
    return json.dumps(results)


@mcp.tool()
async def list_harness_docs(harness: str) -> str:
    """List documentation files available for a benchmark harness. Returns file paths and sizes. Use this to discover what reference material is available before constructing a run file."""
    await _ensure_init()
    if isinstance(harness, str) and harness.strip().lower() == "crucible":
        return json.dumps(
            {
                "found": False,
                "message": "Use get_skill_context(subject='harness/crucible', operation='bootstrap').",
            }
        )
    if harness in {"kube-burner", "k8s-netperf"}:
        return json.dumps(
            {
                "docs": [],
                "message": f"Use get_skill_context(subject='harness/{harness}', operation='bootstrap').",
            }
        )
    if not _repo_cache:
        return json.dumps({"docs": [], "message": "No repo cache configured"})
    docs = _repo_cache.list_docs(harness, subdirs=["docs", "config"])
    if not docs:
        return json.dumps(
            {"docs": [], "message": f"No docs found for harness '{harness}'"}
        )
    return json.dumps({"docs": docs, "count": len(docs)})


@mcp.tool()
async def read_harness_doc(harness: str, doc_path: str) -> str:
    """Read a documentation file from a benchmark harness repository (e.g. harness='crucible', doc_path='docs/how-run-files-work.md'). Use this to learn about run-file format, endpoint structure, benchmark parameters, or any other harness-specific details. Call list_harness_docs first to see available files."""
    await _ensure_init()
    if not _repo_cache:
        return json.dumps({"found": False, "message": "No repo cache configured"})
    if not harness and "/" in doc_path:
        harness, doc_path = doc_path.strip().lstrip("/").split("/", 1)
    if isinstance(harness, str) and harness.strip().lower() == "crucible":
        return json.dumps(
            {
                "found": False,
                "message": "Use get_skill_context(subject='harness/crucible', operation='bootstrap').",
            }
        )
    if harness in {"kube-burner", "k8s-netperf"}:
        return json.dumps(
            {
                "found": False,
                "message": f"Use get_skill_context(subject='harness/{harness}', operation='bootstrap').",
            }
        )
    content = _repo_cache.read_file(harness, doc_path)
    if content is None:
        return json.dumps(
            {"found": False, "message": f"File not found: {harness}/{doc_path}"}
        )
    return json.dumps({"found": True, "path": doc_path, "content": content})


# ---------------------------------------------------------------------------
# Config tools (no SSH)
# ---------------------------------------------------------------------------


@mcp.tool()
async def get_execution_config(harness_name: str) -> str:
    """Get execution settings for the harness that owns the benchmark. Crucible returns approved controller, endpoint, and default fields; deterministic action tools consume service-only commands. Read applicable guidance through get_skill_context. Other organization subjects require an approved view schema; unconfigured harnesses retain their legacy response."""
    harness_name = (harness_name or "").strip().lower()
    await _ensure_init()
    if harness_name == "crucible" or organization_manages_harness(
        _skill_provider, harness_name
    ):
        try:
            execution = await skill_config_view(
                _skill_provider, harness_name, "execution", "benchmark"
            )
        except ValueError:
            return json.dumps(
                {
                    "harness": harness_name,
                    "found": False,
                    "reason": "configuration_view_unavailable",
                }
            )
        return json.dumps(
            {"harness": harness_name, "found": bool(execution), **execution}
        )
    config = await _skill_provider.get_all_private_config(harness_name)
    execution = config.get("execution", {})
    if not execution:
        return json.dumps(
            {
                "harness": harness_name,
                "found": False,
                "message": f"No execution config found for harness '{harness_name}'",
            }
        )
    result = {
        "harness": harness_name,
        "found": True,
        "controller_required": execution.get("controller_required", False),
        "run_command": execution.get("run_command", ""),
        "endpoint_type": execution.get("endpoint_type", "remotehosts"),
        "endpoint_user": execution.get("endpoint_user", "root"),
        "default_osruntime": execution.get("default_osruntime", "podman"),
        "pre_run": execution.get("pre_run", []),
        "userenv_discovery": execution.get("userenv_discovery", {}),
        "run_file_format": execution.get("run_file_format", "json"),
        "results_dir_pattern": execution.get("results_dir_pattern", ""),
    }
    if "default_userenv" in execution:
        result["default_userenv"] = execution["default_userenv"]
    return json.dumps(result)


@mcp.tool()
async def get_capability_catalog() -> str:
    """Return the closed requirement vocabulary and this harness's capabilities."""
    _, harness = await _ticket_snapshot_and_harness()
    return json.dumps(
        {
            "requirement_classes": sorted(REQUIREMENT_CLASSES),
            "tools": capability_catalog(harness=harness, phase="benchmark"),
        },
        indent=2,
    )


@mcp.tool()
async def get_runfile_schema(harness: str = "crucible") -> str:
    """Get the JSON schema that defines the structure of a valid run-file. For Crucible, the gateway serves the structural reference as the `docs/run-files` context ref and enforces the installed schema through validation."""
    await _ensure_init()
    harness_name = harness or "crucible"
    if harness_name == "crucible":
        return json.dumps(
            {
                "found": False,
                "harness": "crucible",
                "message": (
                    "The Crucible run-file schema is controller-sourced context. "
                    "Read get_skill_context(subject='harness/crucible', "
                    "operation='read', ref='docs/run-files') for the structural "
                    "reference, and use validate_benchmark for schema enforcement."
                ),
            }
        )
    if hasattr(_skill_provider, "get_provider"):
        provider = _skill_provider.get_provider(harness_name)
        schema = await provider.get_runfile_schema() if provider else None
    else:
        schema = await _skill_provider.get_runfile_schema()
    if schema is None:
        return json.dumps(
            {
                "found": False,
                "message": f"No run-file schema for harness '{harness_name}'",
            }
        )
    return json.dumps({"found": True, "harness": harness_name, "schema": schema})


@mcp.tool()
async def get_benchmark_params(benchmark: str, harness: str = "crucible") -> str:
    """Get the parameter definitions for a specific benchmark. For Crucible, bootstrap harness/crucible, follow the benchmarks inventory read_action, then read skill://software/controller/harness/crucible/benchmark/<name> for a listed name."""
    await _ensure_init()
    harness_name = harness or "crucible"
    if harness_name == "crucible":
        return json.dumps(
            {
                "found": False,
                "benchmark": benchmark,
                "harness": "crucible",
                "message": (
                    "Crucible benchmark metadata is controller-sourced context. "
                    "Call get_skill_context(subject='harness/crucible', "
                    "operation='bootstrap') and follow the benchmarks inventory read_action. "
                    "For a listed name, read skill://software/controller/harness/crucible/benchmark/<name> "
                    "with the same subject for the benchmark description, "
                    "CDM/output metadata, and parameter_validation rules. Named "
                    "presets are not exposed; parameters that are omitted keep "
                    "their preset defaults automatically."
                ),
            }
        )
    if hasattr(_skill_provider, "get_provider"):
        provider = _skill_provider.get_provider(harness_name)
        params = await provider.get_benchmark_params(benchmark) if provider else None
    else:
        params = await _skill_provider.get_benchmark_params(benchmark)
    if params is None:
        return json.dumps(
            {
                "found": False,
                "message": f"No parameter definitions for '{benchmark}' in '{harness_name}'",
            }
        )
    return json.dumps(
        {
            "found": True,
            "benchmark": benchmark,
            "harness": harness_name,
            "params": params,
        }
    )


async def _get_crucible_benchmark_context_tool(
    operation: str = "bootstrap",
    path: str = "",
    query: str = "",
    max_bytes: int = 16384,
    offset_bytes: int = 0,
) -> str:
    """Use generic context primitives for the designated Crucible controller.

    ``bootstrap`` returns the controller's entrypoint document. ``read`` reads
    a caller-selected path with bounded byte paging. ``search`` searches
    controller paths and file contents, returning grouped candidates and sizes.
    Source selection, phase policy, and provenance are server-managed.
    """
    await _ensure_init()
    if _crucible_context is None:
        raise RuntimeError("Crucible context provider was not initialized")
    if operation not in {"bootstrap", "read", "search"}:
        return _with_crucible_runfile_contract(
            json.dumps(
                {
                    "found": False,
                    "operation": operation,
                    "reason": "unsupported_operation",
                    "guidance": "Use bootstrap, read, or search.",
                }
            )
        )
    controller_host = _controller_host()
    if _ssh is None or not controller_host:
        return _with_crucible_runfile_contract(
            json.dumps(
                {
                    "found": False,
                    "operation": operation,
                    "reason": "controller_not_identified",
                }
            )
        )
    return _with_crucible_runfile_contract(
        await controller_context_gateway(
            ssh=_ssh,
            controller_host=controller_host,
            mcp_adapter=_crucible_mcp,
            install_root=crucible_controller_root(),
            ticket_id=os.environ.get("TICKET_ID", ""),
            agent_name="benchmark-agent",
            phase="benchmark",
            operation=operation,
            path=path,
            query=query,
            benchmark="",
            include_alternates=False,
            max_bytes=max_bytes,
            offset_bytes=offset_bytes,
        )
    )


def _with_crucible_runfile_contract(
    response: str, runfile_contract: dict[str, Any] | None = None
) -> str:
    """Attach provider-owned run-file requirements to model-facing context."""
    if _crucible_context is None:
        raise RuntimeError("Crucible context provider was not initialized")
    result = json.loads(response)
    if not isinstance(result, dict):
        raise ValueError("Crucible context response must be a JSON object")
    if result.get("reason") == "selector_not_a_document":
        return response
    result["runfile_contract"] = (
        runfile_contract
        if runfile_contract is not None
        else _crucible_context.get_runfile_contract()
    )
    return json.dumps(result, ensure_ascii=False, separators=(",", ":"))


async def _legacy_get_crucible_benchmark_context(
    benchmark: str = "",
    phase: str = "benchmark",
    operation: str = "context",
    namespace: str = "all",
    path: str = "",
    subject_area: str | list[str] = "all",
    include_alternates: bool = False,
    query: str = "",
    max_bytes: int = 16384,
    offset_bytes: int = 0,
) -> str:
    """Compatibility implementation for pre-gateway internal callers."""
    await _ensure_init()
    provider = _crucible_context
    if provider is None or not hasattr(provider, "get_benchmark_context"):
        return json.dumps(
            {
                "found": False,
                "benchmark": benchmark,
                "reason": "crucible_provider_unavailable",
            }
        )

    controller_host = _controller_host()
    if controller_host:
        if operation not in {"bootstrap", "list", "read", "search"}:
            return json.dumps(
                {
                    "found": False,
                    "operation": operation,
                    "reason": "unsupported_operation",
                    "guidance": "Use bootstrap, read, list, or search.",
                }
            )
        gateway_operation = "manifest" if operation == "list" else operation
        return await controller_context_gateway(
            ssh=_ssh,
            controller_host=controller_host,
            mcp_adapter=_crucible_mcp,
            install_root=crucible_controller_root(),
            ticket_id=os.environ.get("TICKET_ID", ""),
            agent_name="benchmark-agent",
            phase=phase,
            benchmark=benchmark,
            operation=gateway_operation,
            path=path,
            query=query,
            include_alternates=include_alternates,
            max_bytes=max_bytes,
            offset_bytes=offset_bytes,
        )

    if operation not in {"context", "bootstrap", "list", "read", "search"}:
        return json.dumps(
            {
                "found": False,
                "operation": operation,
                "reason": "unsupported_operation",
                "guidance": "Use context, bootstrap, read, list, or search.",
            }
        )
    if operation != "context":
        return await crucible_context_gateway(
            provider,
            ticket_id=os.environ.get("TICKET_ID", ""),
            agent_name="benchmark-agent",
            phase=phase,
            benchmark=benchmark,
            operation=operation,
            namespace=namespace,
            path=path,
            subject_area=subject_area,
            include_alternates=include_alternates,
            query=query,
            max_bytes=max_bytes,
            offset_bytes=offset_bytes,
        )

    result = await provider.get_benchmark_context(benchmark)
    ticket_id = os.environ.get("TICKET_ID", "")
    if result.get("found") and ticket_id:
        from providers.workspace.manager import WorkspaceManager

        manager = WorkspaceManager(
            ticket_id=ticket_id, agent_name="benchmark-agent", phase=phase
        )
        github_provenance = {
            key: result.get(key)
            for key in (
                "effective_source",
                "source_reason",
                "source_assumption",
                "repository",
                "ref",
                "commit",
            )
        }
        _ = manager.save_source_snapshot(
            "github",
            github_provenance,
            result.get("context", {}),
            benchmark=benchmark,
        )
        _, _ = manager.save_file(
            "context/sources/github/harnesses/crucible/source.json",
            json.dumps(github_provenance, indent=2) + "\n",
        )
        manifest = {
            "schema_version": 1,
            "phase": phase,
            "policy": "github_before_controller_assignment",
            "documents": [],
        }
        result["workspace"] = {
            "effective_context": manager.save_effective_context(manifest),
            "effective_source": "github",
        }
    _emit_context_audit_event(
        ticket_id,
        agent_name="benchmark-agent",
        phase=phase,
        benchmark=benchmark,
        operation="context",
        namespace="all",
        result=result,
    )
    return json.dumps(
        _public_context_result(
            result,
            phase=phase,
            audience="benchmark-agent",
            benchmark=benchmark,
            namespace="all",
            subject_area="all",
        )
    )


async def get_crucible_benchmark_context(*args, **kwargs) -> str:
    """Compatibility wrapper for direct in-process callers only.

    This wrapper is intentionally not registered with MCP. Agents receive the
    subject-scoped schema from ``get_skill_context``.
    """
    return await _legacy_get_crucible_benchmark_context(*args, **kwargs)


def _requested_crucible_run_id(ticket: dict[str, Any], run_id: str) -> str | None:
    """Use an explicit run ID or the application-owned ticket run ID."""
    if isinstance(run_id, str) and run_id.strip():
        return run_id.strip()
    fields = ticket.get("custom_fields")
    if isinstance(fields, dict):
        value = fields.get("run_id")
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _ticket_authorizes_crucible_run(ticket: dict[str, Any], run_id: str) -> bool:
    """Require human-authored intent before using a run as registry evidence.

    Generic ticket fields such as ``run_id`` and ``benchmark_result`` are
    writable by agent workflows and therefore authorize read requests only.
    """
    from providers.host_identity import is_human_authored_comment

    text_parts = [ticket.get("summary", ""), ticket.get("description", "")]
    comments = ticket.get("comments")
    if isinstance(comments, list):
        text_parts.extend(
            comment.get("body", "")
            for comment in comments
            if is_human_authored_comment(comment)
        )
    pattern = re.compile(
        rf"(?<![A-Za-z0-9_-]){re.escape(run_id)}(?![A-Za-z0-9_-])",
        re.IGNORECASE,
    )
    return any(isinstance(text, str) and pattern.search(text) for text in text_parts)


async def _listed_crucible_run(
    adapter: Any | None, run_id: str
) -> tuple[dict[str, Any] | None, str | None]:
    try:
        run, error = await find_local_crucible_run(
            adapter,
            run_id,
            ssh=_ssh,
            controller=ticket_controller_host(_ticket or {}),
        )
    except Exception:
        return None, "The historical Crucible run lookup failed."
    if error or run is None:
        return None, error
    run_root = run.pop("_run_root", None)
    path, path_error = validate_crucible_run_path(run.get("path"), run_root=run_root)
    if path_error or path is None:
        return None, path_error or "Crucible returned an invalid run path."
    return {**run, "path": path}, None


async def _read_listed_crucible_runfile(
    adapter: Any, controller: str, run_id: str
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str | None]:
    run, error = await _listed_crucible_run(adapter, run_id)
    if error or run is None:
        return None, None, error
    runfile, error = await read_crucible_runfile(_ssh, controller, run["path"])
    return run, runfile, error


def _crucible_run_summary_error(exc: BaseException) -> bool:
    text = str(exc).casefold()
    return any(
        token in text for token in ("unknown_mcp_job", "unknown mcp job", "jobnotfound")
    )


def _crucible_summary_mcp_failure(exc: BaseException, run_id: str) -> dict[str, Any]:
    """Keep a failed MCP summary request distinct from an absent historical run."""
    result: dict[str, Any] = {
        "status": "error",
        "run_id": run_id,
        "reason_code": (
            "mcp_transport_error"
            if _is_controller_mcp_reachability_error(exc)
            else "summary_unavailable"
        ),
        "message": "Crucible could not retrieve the requested run summary.",
        "error_type": type(exc).__name__,
    }
    if isinstance(exc, MCPToolCallError):
        try:
            payload = json.loads(str(exc))
        except (TypeError, json.JSONDecodeError):
            payload = None
        if isinstance(payload, dict):
            safe_payload = _redact_ticket_payload(payload)
            if safe_payload is None:
                result.update(
                    {
                        "reason_code": "redaction_unavailable",
                        "message": "Crucible returned an error that could not be safely redacted.",
                    }
                )
                return result
            result["mcp_error"] = safe_payload
            code = safe_payload.get("code")
            message = safe_payload.get("message")
            if isinstance(code, str) and code:
                result["reason_code"] = _redact_ticket_text(code)
            if isinstance(message, str) and message:
                result["message"] = _redact_ticket_text(message)
        classification = getattr(exc, "retry_classification", None)
        if isinstance(classification, str):
            result["retry_classification"] = classification
    return result


@mcp.tool(meta=ownership_metadata(_CRUCIBLE_TOOL_OWNER))
async def get_run_summary(
    controller_ref: str,
    run_id: str = "",
    requested_details: list[str] | None = None,
    runfile_offset: int = 0,
    runfile_max_bytes: int = 4000,
) -> str:
    """Get a Crucible summary and optionally a paged historical run file.

    ``requested_details`` defaults to summary-only. Pass ``["runfile"]`` to
    retrieve the stored run configuration through the ticket controller's
    bounded SSH reader. Run-file content is read-only and secret-redacted;
    use the separate update_registry_from_run_id tool to register endpoint
    references from an authorized historical run.
    """
    await _require_tool_owner(_CRUCIBLE_TOOL_OWNER)
    details = requested_details or []
    if any(item not in {"summary", "runfile"} for item in details):
        return json.dumps({"status": "error", "reason_code": "invalid_details"})
    if not details:
        details = ["summary"]
    if type(runfile_offset) is not int or runfile_offset < 0:
        return json.dumps({"status": "error", "reason_code": "invalid_offset"})

    from agents.server_utils import assert_ticket_active

    ticket_id = str((_ticket or {}).get("id") or os.environ.get("TICKET_ID", ""))
    if ticket_id:
        ticket = await assert_ticket_active(ticket_id=ticket_id)
        if ticket.get("status") == "rejected":
            return json.dumps(ticket)
        _ticket.update(ticket)
    ticket = _ticket or {}
    resolved_run_id = _requested_crucible_run_id(ticket, run_id)
    if not resolved_run_id:
        return json.dumps(
            {
                "status": "error",
                "reason_code": "run_id_required",
                "message": "Supply a run ID or use the run_id recorded on the ticket.",
            }
        )
    controller, controller_error = _resolve_controller_reference(controller_ref, ticket)
    if controller_error or not controller:
        return json.dumps(
            {
                "status": "error",
                "reason_code": "controller_mismatch",
                "message": controller_error or "Controller reference is invalid.",
            }
        )
    wants_summary = "summary" in details
    wants_runfile = "runfile" in details
    result: dict[str, Any] = {"status": "ok", "run_id": resolved_run_id}
    historical_run: dict[str, Any] | None = None
    mcp_summary_error: BaseException | None = None
    if wants_summary:
        if _crucible_mcp is None:
            result["summary_status"] = "unavailable"
            result["summary_error"] = "Crucible MCP is unavailable for run summaries."
        else:
            try:
                raw_summary = await _crucible_mcp.call_tool(
                    "get_run_summary", {"mcp_job_id": resolved_run_id}
                )
                summary = (
                    json.loads(raw_summary)
                    if isinstance(raw_summary, str)
                    else raw_summary
                )
                if isinstance(summary, dict):
                    result.update(summary)
                    result["summary_status"] = "available"
                    result["identifier_type"] = "mcp_job"
                else:
                    raise ValueError("Crucible returned an invalid run summary")
            except Exception as exc:
                mcp_summary_error = exc
                result["summary_status"] = "unavailable"
                if not _crucible_run_summary_error(exc):
                    result["summary_error"] = (
                        "Crucible could not retrieve the requested summary."
                    )
        if result.get("summary_status") == "unavailable":
            lookup_failed = False
            try:
                (
                    summary,
                    historical_run,
                    summary_error,
                ) = await get_local_crucible_run_summary(
                    _crucible_mcp,
                    resolved_run_id,
                    ssh=_ssh,
                    controller=controller,
                    ticket_id=ticket_id,
                )
            except Exception:
                summary, historical_run = None, None
                summary_error = "The historical Crucible run lookup failed."
                lookup_failed = True
            if historical_run is None:
                if (
                    not wants_runfile
                    and mcp_summary_error is not None
                    and not _crucible_run_summary_error(mcp_summary_error)
                ):
                    return json.dumps(
                        _crucible_summary_mcp_failure(
                            mcp_summary_error,
                            resolved_run_id,
                        )
                    )
                result.update(
                    {
                        "status": "partial" if wants_runfile else "error",
                        "summary_error": summary_error
                        or "The historical Crucible run was not found.",
                    }
                )
                if not wants_runfile:
                    result["reason_code"] = (
                        "historical_lookup_unavailable"
                        if lookup_failed
                        else "run_not_found"
                    )
            else:
                result.update(
                    {
                        "identifier_type": "historical_run",
                        "run_path": historical_run["path"],
                        "run_status": historical_run.get("status"),
                    }
                )
                if summary is None:
                    if isinstance(summary_error, MCPToolCallError):
                        safe_failure = _crucible_summary_mcp_failure(
                            summary_error,
                            resolved_run_id,
                        )
                        safe_summary_error = safe_failure["message"]
                        result["summary_error_code"] = safe_failure["reason_code"]
                        if "mcp_error" in safe_failure:
                            result["summary_mcp_error"] = safe_failure["mcp_error"]
                        if "retry_classification" in safe_failure:
                            result["retry_classification"] = safe_failure[
                                "retry_classification"
                            ]
                    elif isinstance(summary_error, BaseException):
                        safe_summary_error = _redact_ticket_text(str(summary_error))
                    else:
                        safe_summary_error = (
                            _redact_ticket_text(str(summary_error))
                            if summary_error
                            else ""
                        )
                    result.update(
                        {
                            "status": "partial",
                            "summary_status": "unavailable",
                            "summary_error": safe_summary_error
                            or "The historical result summary is unavailable.",
                        }
                    )
                else:
                    result.update(summary)
                    result["summary_status"] = "available"
                    result["status"] = "ok"
                    result.pop("summary_error", None)

    run: dict[str, Any] | None = None
    if wants_runfile:
        if historical_run is None:
            run, error = await _listed_crucible_run(_crucible_mcp, resolved_run_id)
        else:
            run, error = historical_run, None
        runfile = None
        if run is not None and error is None:
            runfile, error = await read_crucible_runfile(_ssh, controller, run["path"])
        if error or runfile is None or run is None:
            result.update(
                {
                    "status": "partial",
                    "runfile_status": "unavailable",
                    "runfile_error": error or "The historical run file is unavailable.",
                }
            )
        else:
            from providers.crucible_runs import redact_runfile_text

            safe_text, redact_error = redact_runfile_text(ticket_id, runfile["text"])
            chunk, next_offset, page_error = (
                page_runfile_text(
                    safe_text,
                    offset=runfile_offset,
                    max_bytes=runfile_max_bytes,
                )
                if safe_text is not None
                else (None, None, redact_error)
            )
            if page_error or chunk is None:
                result.update(
                    {
                        "status": "partial",
                        "runfile_status": "unavailable",
                        "runfile_error": page_error,
                    }
                )
            else:
                result.update(
                    {
                        "runfile_status": "available",
                        "run_path": run["path"],
                        "run_status": run.get("status"),
                        "runfile": {
                            "content": chunk,
                            "offset": runfile_offset,
                            "next_offset": next_offset,
                            "size_bytes": len(safe_text.encode("utf-8")),
                            "sha256": runfile["sha256"],
                            "truncated": next_offset is not None,
                        },
                    }
                )
    return json.dumps(result)


@mcp.tool(meta=ownership_metadata(_CRUCIBLE_TOOL_OWNER))
async def update_registry_from_run_id(
    controller_ref: str,
    run_id: str = "",
) -> str:
    """Register ticket-scoped host references from a listed historical run.

    The application resolves the run ID through the assigned Crucible
    controller's complete local-run listing, reads the bounded run file, and
    extracts exact endpoint identities and roles. Historical run configuration
    records configured intent; it does not prove current endpoint reachability.
    """
    global _ticket
    await _require_tool_owner(_CRUCIBLE_TOOL_OWNER)
    from agents.server_utils import (
        assert_ticket_active,
        emit_private_tool_audit_event,
        ticket_state_headers,
    )
    from providers.execution.http import AuditedAsyncHTTPClient

    ticket_id = str((_ticket or {}).get("id") or os.environ.get("TICKET_ID", ""))
    if not ticket_id:
        return json.dumps({"status": "rejected", "reason_code": "ticket_required"})
    ticket = await assert_ticket_active(
        ticket_id=ticket_id,
        expected_status="executing_benchmark",
    )
    if ticket.get("status") == "rejected":
        return json.dumps(ticket)
    _ticket = ticket
    resolved_run_id = _requested_crucible_run_id(ticket, run_id)
    if not resolved_run_id:
        return json.dumps(
            {
                "status": "rejected",
                "reason_code": "run_id_required",
                "message": "Supply a run ID or use the run_id recorded on the ticket.",
            }
        )
    if not _ticket_authorizes_crucible_run(ticket, resolved_run_id):
        return json.dumps(
            {
                "status": "rejected",
                "reason_code": "run_not_authorized_by_ticket",
                "message": (
                    "Registry updates require a run ID recorded in trusted ticket "
                    "context or explicitly named by a human ticket author."
                ),
            }
        )
    controller, controller_error = _resolve_controller_reference(controller_ref, ticket)
    if controller_error or not controller:
        return json.dumps(
            {
                "status": "rejected",
                "reason_code": "controller_mismatch",
                "message": controller_error or "Controller reference is invalid.",
            }
        )
    if _ssh is None:
        return json.dumps(
            {"status": "unavailable", "reason_code": "run_data_unavailable"}
        )

    run, runfile, error = await _read_listed_crucible_runfile(
        _crucible_mcp, controller, resolved_run_id
    )
    if error or run is None or runfile is None:
        return json.dumps(
            {
                "status": "unavailable",
                "reason_code": "runfile_unavailable",
                "message": error or "The listed run file is unavailable.",
            }
        )
    try:
        run_document = json.loads(runfile["text"])
    except json.JSONDecodeError:
        return json.dumps(
            {
                "status": "partial",
                "reason_code": "endpoint_roles_unavailable",
                "message": "The listed run file is not valid JSON; no host bindings changed.",
                "run_path": run["path"],
                "run_id": resolved_run_id,
            }
        )
    endpoints, error = extract_crucible_endpoint_identities(run_document)
    if error:
        return json.dumps(
            {
                "status": "partial",
                "reason_code": "endpoint_roles_unavailable",
                "message": f"{error}; no host bindings changed.",
                "run_path": run["path"],
                "run_id": resolved_run_id,
            }
        )

    # Refresh before constructing the CAS update. The expected snapshot below
    # prevents a concurrent trusted correction from being overwritten.
    ticket = await assert_ticket_active(
        ticket_id=ticket_id,
        expected_status="executing_benchmark",
    )
    if ticket.get("status") == "rejected":
        return json.dumps(ticket)
    if not _ticket_authorizes_crucible_run(ticket, resolved_run_id):
        return json.dumps(
            {
                "status": "rejected",
                "reason_code": "run_authorization_changed",
                "message": "Ticket authorization for this run changed during discovery.",
            }
        )
    current_controller, controller_error = _resolve_controller_reference(
        controller_ref, ticket
    )
    if controller_error or current_controller != controller:
        return json.dumps(
            {
                "status": "rejected",
                "reason_code": "controller_changed_during_discovery",
                "message": controller_error
                or "The assigned controller changed while the run file was read.",
            }
        )
    fields = ticket.get("custom_fields")
    if not isinstance(fields, dict) or not isinstance(
        fields.get("host_bindings", {}), dict
    ):
        return json.dumps(
            {"status": "rejected", "reason_code": "host_bindings_unavailable"}
        )
    source_id = f"crucible:{controller}:{resolved_run_id}"
    provenance = {
        "source": "crucible_run_config_ssh",
        "source_id": source_id,
        "controller": controller,
        "run_id": resolved_run_id,
        "run_path": run["path"],
        "digest": runfile["sha256"],
        "identity_status": "historical_run_intent",
    }
    bindings, error = register_discovered_host_bindings(
        fields.get("host_bindings", {}), endpoints, provenance=provenance
    )
    if error or bindings is None:
        return json.dumps(
            {
                "status": "rejected",
                "reason_code": "host_binding_conflict",
                "message": error
                or "The discovered host registry could not be updated.",
            }
        )
    try:
        if bindings != fields.get("host_bindings", {}):
            async with AuditedAsyncHTTPClient(
                timeout=15.0, headers=ticket_state_headers()
            ) as client:
                response = await client.patch(
                    f"{os.environ.get('STATE_STORE_URL', 'http://localhost:8090')}"
                    f"/api/v1/tickets/{ticket_id}/host-bindings",
                    json={
                        "bindings": bindings,
                        "expected_bindings": fields.get("host_bindings", {}),
                        "source": "crucible_run_config",
                    },
                )
                response.raise_for_status()
                _ticket = response.json()
        else:
            _ticket = ticket
    except Exception:
        logger.warning("Could not persist historical host bindings", exc_info=True)
        return json.dumps(
            {
                "status": "failed",
                "reason_code": "host_binding_persistence_failed",
                "message": "The registry update failed; no references were reported as saved.",
            }
        )

    handles = [
        {
            "host_ref": ref,
            "roles": binding.get("roles", []),
            "identity_status": "historical_run_intent",
        }
        for ref, binding in bindings.items()
        if isinstance(binding, dict)
        and (
            binding.get("provenance", {}).get("source_id") == source_id
            or any(
                isinstance(item, dict) and item.get("source_id") == source_id
                for item in binding.get("discovery_provenance", [])
            )
        )
    ]
    emit_private_tool_audit_event(
        ticket_id,
        agent_name="benchmark-agent",
        tool_name="update_registry_from_run_id",
        event_type="host_identity_discovery",
        data={
            "controller": controller,
            "run_id": resolved_run_id,
            "run_path": run["path"],
            "runfile_digest": runfile["sha256"],
            "handles": handles,
            "identity_status": "historical_run_intent",
        },
    )
    return json.dumps(
        {
            "status": "ok",
            "source": {
                "controller": controller,
                "run_id": resolved_run_id,
                "run_path": run["path"],
                "digest": runfile["sha256"],
                "identity_status": "historical_run_intent",
            },
            "endpoints": handles,
        }
    )


@mcp.tool()
async def get_tool_params(tool: str, harness: str = "crucible") -> str:
    """Get parameter definitions (multiplex.json) and metadata for a performance profiling tool (e.g. 'sysstat', 'procstat', 'ethtool', 'forkstat'). Returns presets (default arguments) and validations (regex patterns for allowed argument values) along with tool description and CDM metric info. Use this to construct valid 'tool-params' entries in the run-file."""
    await _ensure_init()
    harness_name = harness or "crucible"
    if harness_name == "crucible":
        return json.dumps(
            {
                "found": False,
                "tool": tool,
                "harness": "crucible",
                "message": (
                    "Crucible tool metadata is controller-sourced context. "
                    "Call get_skill_context(subject='harness/crucible', "
                    "operation='bootstrap') and follow the tools inventory read_action. "
                    "For a listed name, read skill://software/controller/harness/crucible/tools/<name> "
                    "with the same subject for that tool's metadata. "
                    "Consult docs/tool-collection for the default tools and their "
                    "common arguments."
                ),
            }
        )
    if hasattr(_skill_provider, "get_provider"):
        provider = _skill_provider.get_provider(harness_name)
        params = await provider.get_tool_params(tool) if provider else None
        metadata = (
            await provider.get_tool_metadata(tool)
            if provider and hasattr(provider, "get_tool_metadata")
            else None
        )
    else:
        params = await _skill_provider.get_tool_params(tool)
        metadata = (
            await _skill_provider.get_tool_metadata(tool)
            if hasattr(_skill_provider, "get_tool_metadata")
            else None
        )

    if params is None and metadata is None:
        return json.dumps(
            {
                "found": False,
                "message": f"No parameter definitions or metadata for tool '{tool}' in '{harness_name}'",
            }
        )

    response: dict[str, Any] = {
        "found": True,
        "tool": tool,
        "harness": harness_name,
    }
    if params is not None:
        response["params"] = params
    if metadata is not None:
        response["metadata"] = metadata
    return json.dumps(response)


@mcp.tool()
async def get_example_runfile(
    benchmark: str, harness: str = "crucible", endpoint_type: str = "remotehosts"
) -> str:
    """Get an example run-file for a benchmark. Use this as a structural reference when constructing your own run-file. The example shows the correct format for endpoints, mv-params, and benchmark configuration."""
    await _ensure_init()
    harness_name = harness or "crucible"
    ep_type = endpoint_type or "remotehosts"
    if harness_name == "crucible":
        return json.dumps(
            {
                "found": False,
                "benchmark": benchmark,
                "harness": "crucible",
                "endpoint_type": ep_type,
                "message": (
                    "Crucible example run-files are not served over MCP. Read "
                    "get_skill_context(subject='harness/crucible', "
                    "operation='read', ref='docs/run-files') for the run-file "
                    "structure and construct the document from the ticket."
                ),
            }
        )
    if hasattr(_skill_provider, "get_provider"):
        provider = _skill_provider.get_provider(harness_name)
        example = (
            await provider.get_example_runfile(benchmark, endpoint_type=ep_type)
            if provider
            else None
        )
    else:
        example = await _skill_provider.get_example_runfile(
            benchmark, endpoint_type=ep_type
        )
    if example is None:
        return json.dumps(
            {
                "found": False,
                "message": f"No example run-file for '{benchmark}' ({ep_type}) in '{harness_name}'",
            }
        )
    return json.dumps(
        {
            "found": True,
            "benchmark": benchmark,
            "harness": harness_name,
            "endpoint_type": ep_type,
            "run_file": example,
        }
    )


_PUBLIC_KEY_TYPES = frozenset(
    {
        "ssh-rsa",
        "ssh-ed25519",
        "ecdsa-sha2-nistp256",
        "ecdsa-sha2-nistp384",
        "ecdsa-sha2-nistp521",
        "sk-ssh-ed25519@openssh.com",
        "sk-ecdsa-sha2-nistp256@openssh.com",
    }
)
_SOURCE_PUBLIC_KEY_PATHS = (
    "/root/.ssh/id_ed25519.pub",
    "/root/.ssh/id_ecdsa.pub",
    "/root/.ssh/id_rsa.pub",
)


def _parse_public_key(pubkey: str) -> tuple[str, str] | None:
    """Return (type, blob) for a valid single-line OpenSSH public key."""
    if not isinstance(pubkey, str):
        return None
    line = pubkey.strip()
    if not line or "\n" in line or "\r" in line:
        return None
    parts = line.split()
    if len(parts) < 2:
        return None
    key_type, blob = parts[0], parts[1]
    if key_type not in _PUBLIC_KEY_TYPES:
        return None
    try:
        decoded = base64.b64decode(blob, validate=True)
    except (ValueError, binascii.Error):
        return None
    if not decoded:
        return None
    return key_type, blob


def _aggregate_setup_status(results: dict[str, dict[str, Any]]) -> str:
    """Map per-target outcomes to an overall setup status."""
    ok = {"already_accessible", "configured"}
    statuses = {result.get("status") for result in results.values()}
    if statuses and statuses <= ok:
        return "success"
    if statuses & ok:
        return "partial_failure"
    return "failed"


def _setup_status_message(status: str) -> str:
    """Return the operator-facing summary for an aggregate setup status."""
    return {
        "success": "All targets accessible from source",
        "partial_failure": "Some targets failed SSH setup",
        "failed": "All targets failed SSH setup",
    }[status]


def _authorized_keys_append_command(
    pubkey: str,
    user: str,
    *,
    home_dir: str | None = None,
) -> str:
    """Build an append command that never corrupts or duplicates keys."""
    parsed = _parse_public_key(pubkey)
    if parsed is None:
        raise ValueError("Invalid OpenSSH public key")
    key_type, blob = parsed
    # Ignore commented or inactive lines; field matching still accepts
    # authorized_keys options before the key type.
    awk_program = (
        "'/^[[:space:]]*#/ {next} "
        "{for (i = 1; i < NF; i++) "
        "if ($i == t && $(i + 1) == b) {found = 1; exit}} "
        "END {exit found ? 0 : 1}'"
    )
    if home_dir is None:
        prefix = (
            f"u={shlex.quote(user)}; "
            'home=$(getent passwd "$u" | cut -d: -f6); '
            'if [ -z "$home" ]; then echo "unknown SSH user" >&2; exit 1; fi; '
        )
    else:
        prefix = f"home={shlex.quote(home_dir)}; "
    return (
        prefix + 'mkdir -p "$home/.ssh" && chmod 700 "$home/.ssh" && '
        'touch "$home/.ssh/authorized_keys" && '
        'chmod 600 "$home/.ssh/authorized_keys" && '
        'f="$home/.ssh/authorized_keys"; '
        "if ! awk -v t="
        f"{shlex.quote(key_type)} -v b={shlex.quote(blob)} {awk_program} "
        '"$f"; then '
        'if [ -s "$f" ] && [ "$(tail -c 1 -- "$f" | wc -l)" -eq 0 ]; '
        'then printf "\\n" >> "$f"; fi; '
        f'printf "%s\\n" {shlex.quote(pubkey.strip())} >> "$f"; fi'
    )


async def _ticket_snapshot_and_harness() -> tuple[dict[str, Any], str]:
    """Read one ticket snapshot and resolve its harness without SSH setup.

    Before providers exist this can only use DEFAULT_HARNESS as the fallback;
    once initialized, the provider's configured default_harness is honored.
    """
    ticket = _ticket
    if os.environ.get("TICKET_ID") or not ticket:
        ticket = await fetch_ticket()
    default_harness = getattr(_skill_provider, "default_harness", DEFAULT_HARNESS)
    if not isinstance(default_harness, str) or not default_harness.strip():
        default_harness = DEFAULT_HARNESS
    harness = selected_harness_from_ticket(ticket, default_harness=default_harness)
    return ticket, harness


async def _existing_source_public_key(source: str) -> tuple[str | None, bool]:
    """Return the first valid existing public key and whether any was present.

    Probe precedence is intentional: ed25519, then ecdsa, then rsa. The first
    valid single-line key wins; no key is generated or replaced.
    """
    saw_key_file = False
    for path in _SOURCE_PUBLIC_KEY_PATHS:
        result = await _ssh.run(source, f"cat {shlex.quote(path)} 2>/dev/null")
        candidate = result.stdout.strip()
        if result.exit_code != 0 or not candidate:
            continue
        saw_key_file = True
        if _parse_public_key(candidate) is not None:
            return candidate, True
    return None, saw_key_file


@mcp.tool()
async def setup_passwordless_ssh(
    source: str,
    targets: list[str],
    target_ssh_hosts: list[str] | None = None,
    ssh_user: str = "root",
) -> str:
    """Preserve or extend non-Crucible SSH access from an existing source key.

    Crucible owns controller-to-endpoint identity and trust, so this tool
    rejects Crucible tickets before constructing SSH or resolving credentials.
    For other harnesses it first checks whether the source can already reach
    each target; accessible targets are never mutated. If a target is
    inaccessible, it reads an existing source public key (ed25519, ecdsa, or
    rsa) and appends that exact line to the target user's authorized_keys only
    when the key is absent. It never generates a key, removes or replaces an
    identity, or rewrites an authorized_keys entry because a comment differs.
    Missing or invalid source public keys fail closed with a structured reason
    code.

    In cloud environments, targets may only be reachable via public IPs
    from the agent machine, but the source host reaches them via private
    IPs. Pass target_ssh_hosts with the SSH-reachable (public) IPs for
    key injection, while targets contains the internal IPs that the
    source uses to connect after setup.
    """
    ticket, harness = await _ticket_snapshot_and_harness()
    if harness == "crucible":
        return json.dumps(
            {
                "status": "rejected",
                "reason_code": "crucible_owns_controller_ssh",
                "harness": "crucible",
                "message": (
                    "Crucible owns controller-to-endpoint SSH identity and trust. "
                    "Use the supported Crucible CLI over an authenticated controller "
                    "login; this legacy tool must not create, copy, replace, or "
                    "authorize SSH keys for a Crucible ticket."
                ),
            }
        )
    if restricts_ssh_keys((ticket or {}).get("custom_fields", {})):
        return json.dumps(
            {
                "status": "rejected",
                "reason_code": "ssh_key_management_restricted",
                "message": "The ticket prohibits copying or authorizing SSH keys.",
            }
        )
    await _ensure_init(prefetched_ticket=ticket)
    key_restricted_behavior = (
        "The ticket now prohibits copying or authorizing SSH keys; no target "
        "authorized_keys file was changed."
    )
    if refusal := await ssh_key_policy_refresh_rejection(
        harness,
        fallback_ticket=ticket,
        behavior=key_restricted_behavior,
    ):
        return json.dumps(refusal)
    user = ssh_user
    ssh_hosts = target_ssh_hosts or targets
    if len(ssh_hosts) != len(targets):
        return json.dumps(
            {
                "status": "failed",
                "reason_code": "target_ssh_hosts_mismatch",
                "message": (
                    f"target_ssh_hosts length ({len(ssh_hosts)}) must match "
                    f"targets length ({len(targets)})"
                ),
            }
        )
    logger.info(f"[benchmark] Checking SSH access: {source} -> {targets}")

    results: dict[str, dict[str, Any]] = {}
    inaccessible: list[tuple[str, str]] = []
    for target, ssh_host in zip(targets, ssh_hosts):
        check = await _ssh.run(
            source,
            f"ssh -o ConnectTimeout=5 -o BatchMode=yes "
            f"-o StrictHostKeyChecking=accept-new "
            f"{shlex.quote(f'{user}@{target}')} hostname",
        )
        if check.exit_code == 0:
            results[target] = {
                "status": "already_accessible",
                "hostname": check.stdout.strip(),
            }
            continue
        inaccessible.append((target, ssh_host))

    if not inaccessible:
        return json.dumps(
            {
                "status": "success",
                "results": results,
                "message": "All targets already accessible from source",
            }
        )

    pubkey, saw_key_file = await _existing_source_public_key(source)
    if pubkey is None:
        reason_code = (
            "source_public_key_invalid" if saw_key_file else "source_public_key_missing"
        )
        missing = (
            "No valid existing source public key was found. No key was generated "
            "and no target authorization was changed; configure an existing "
            "identity or request operator assistance."
        )
        for target, _ssh_host in inaccessible:
            results[target] = {
                "status": "failed",
                "reason_code": reason_code,
                "message": missing,
            }
        status = _aggregate_setup_status(results)
        return json.dumps(
            {
                "status": status,
                "reason_code": reason_code,
                "results": results,
                "message": _setup_status_message(status),
            }
        )

    if refusal := await ssh_key_policy_refresh_rejection(
        harness,
        fallback_ticket=ticket,
        behavior=key_restricted_behavior,
    ):
        return json.dumps(refusal)

    fence_ticket_id = str(
        (ticket or {}).get("id") or os.environ.get("TICKET_ID", "") or ""
    )
    inject_command = _authorized_keys_append_command(pubkey, user)
    fence_operation_id = launch_operation_identity(
        ticket_id=fence_ticket_id,
        harness=harness,
        operation_type="setup-passwordless",
        controller=source,
        run_command=inject_command,
        source_key_digest=hashlib.sha256(pubkey.encode()).hexdigest(),
        extra={
            "source": source,
            "targets": list(targets),
            "ssh_hosts": list(ssh_hosts),
            "user": user,
        },
    )
    try:
        async with ticket_launch_fence(
            ticket,
            operation_id=fence_operation_id,
            harness=harness,
            ticket_id=fence_ticket_id or None,
            validation_id=fence_operation_id,
            claim=_claim_host_bindings_launch_fence,
            release=_release_host_bindings_launch_fence,
            retain_on_error=SSHRemoteOutcomeUncertain.requires_reconciliation,
        ) as fence:
            for target, ssh_host in inaccessible:
                if refusal := await ssh_key_policy_refresh_rejection(
                    harness,
                    fallback_ticket=ticket,
                    behavior=key_restricted_behavior,
                ):
                    payload = dict(refusal)
                    if results:
                        payload["results"] = results
                    return json.dumps(payload)
                inject = await _ssh.run_with_progress(
                    ssh_host,
                    inject_command,
                    poll_interval=1,
                    timeout=300,
                    mutating=True,
                )
                if inject.exit_code != 0:
                    results[target] = {
                        "status": "failed",
                        "reason_code": "authorization_append_failed",
                        "message": inject.stderr or inject.stdout,
                    }
                    continue

                verify = await _ssh.run(
                    source,
                    f"ssh -o ConnectTimeout=5 -o BatchMode=yes "
                    f"-o StrictHostKeyChecking=accept-new "
                    f"{shlex.quote(f'{user}@{target}')} hostname",
                )
                results[target] = {
                    "status": "configured" if verify.exit_code == 0 else "failed",
                    "hostname": verify.stdout.strip() if verify.exit_code == 0 else "",
                    "message": verify.stderr if verify.exit_code != 0 else "",
                }

            status = _aggregate_setup_status(results)
            return json.dumps(
                {
                    "status": status,
                    "results": results,
                    "message": _setup_status_message(status),
                }
            )
    except SSHRemoteOutcomeUncertain as exc:
        return json.dumps(
            {
                "status": "indeterminate",
                "remote_pid": exc.pid,
                "remote_run_dir": exc.run_dir,
                "launch_fence_id": fence.launch_id,
                "message": launch_fence_retained_note(
                    fence.ticket_id, fence.launch_id, "SSH"
                )
                if fence.launch_id
                else str(exc),
            }
        )
    except HostBindingsLaunchFenceClaimRejected as exc:
        payload: dict[str, Any] = {
            "status": "rejected",
            "reason_code": "host_bindings_launch_fence_failed",
            "message": str(exc),
        }
        if exc.launch_id:
            payload["launch_fence_id"] = exc.launch_id
        return json.dumps(payload)
    except HostBindingsLaunchFenceClaimUncertain as exc:
        return json.dumps(
            {
                "status": "rejected",
                "reason_code": "host_bindings_launch_fence_claim_uncertain",
                "launch_fence_id": exc.launch_id,
                "message": launch_fence_claim_uncertain_message(
                    fence_ticket_id, exc.launch_id
                ),
            }
        )
    except HostBindingsLaunchFenceReleaseRejected as exc:
        return json.dumps(
            {"status": "indeterminate", "results": results, **exc.details()}
        )
    except HostBindingsLaunchFenceReleaseUncertain as exc:
        return json.dumps(
            {
                "status": "indeterminate",
                "reason_code": "host_bindings_launch_fence_release_uncertain",
                "launch_fence_id": exc.launch_id,
                "launch_fence_cleanup": "unconfirmed",
                "results": results,
                "message": (
                    "SSH key authorization may have completed, but launch fence "
                    f"{exc.launch_id} could not be confirmed released. Verify no "
                    "other launch is running, then POST "
                    f"/api/v1/tickets/{fence_ticket_id}/host-bindings/"
                    f"launch-fence/{exc.launch_id}/reconcile-release with a "
                    "resolution and reference."
                ),
            }
        )


async def _autoconsume_runfile_approval(
    ticket: dict[str, Any],
    validation_id: str | None,
    persisted_approval_id: str | None = None,
    automatic_attempt_no: int = 1,
    *,
    mint_only: bool = False,
) -> dict[str, Any]:
    """Create, approve, and consume a run-file approval without a pause.

    Honors the ``user_pre_run_approval=false`` directive (#1232): the
    prompt promises a run without a human pause, while the durable
    validation work (#788) requires every execution to carry a bound,
    auditable approval. This produces the identical create → approve →
    consume trail a human decision would, marked as automatic.

    Returns ``{"status": "ok", "approval_request_id"}`` on success,
    ``{"status": "not_eligible"}`` when the directive does not opt
    out of the pause, and ``{"status": "rejected", "detail"}`` when
    the opt-out is set but the durable approval could not be produced
    (the caller keeps its hard gate in that case). The approval is left
    approved-and-unconsumed: ``execute_benchmark`` performs the single
    atomic consume on its normal path, preserving the exactly-once
    invariant. A consumed approval is reused only when its ID was persisted
    on the same prepared operation before the consume request.
    """
    ticket_id = ticket.get("id") or os.environ.get("TICKET_ID", "")
    if not ticket_id:
        return {"status": "not_eligible"}
    directives = ticket_directives(ticket.get("custom_fields"))
    if directives.get("user_pre_run_approval") is not False:
        return {"status": "not_eligible"}

    cf = ticket.get("custom_fields") or {}
    manifest = cf.get("benchmark_validations") or {}
    records = manifest.get("records") if isinstance(manifest, dict) else {}
    record = records.get(validation_id) if validation_id and records else None
    if not isinstance(record, dict):
        return {
            "status": "rejected",
            "detail": (
                "no validation record for automatic approval; call "
                "validate_benchmark first"
            ),
        }

    from providers.tracing import current_trace_context

    context = current_trace_context()
    # Inside this MCP tool call the trace context carries the invocation
    # identity but usually no tool-call id (that lives in the agent's
    # per-call child context). The approvals API requires both in the
    # trusted fence headers, so a synthetic id marks the auto-approval —
    # the same pattern the deterministic kernel runner uses.
    invocation_id = (
        str(context.invocation_id) if context and context.invocation_id else ""
    )
    tool_call_id = (
        context.tool_call_id
        if context and context.tool_call_id
        else "execute-benchmark-autoapproval"
    )
    claim_id = (
        os.environ.get("AGENTIC_PERF_CLAIM_ID")
        or (cf.get("claim") or {}).get("claim_id")
        or ""
    )
    create_body = {
        "kind": "benchmark_run_file",
        "validation_id": validation_id,
        "presented_run_file_digest": record.get("runfile_fingerprint"),
        "execution_intent_digest": record.get("execution_intent_digest"),
        "automatic_attempt_no": automatic_attempt_no,
        "summary": AUTOMATIC_APPROVAL_SUMMARY,
        "invocation_id": invocation_id or None,
        "tool_call_id": tool_call_id or None,
        "session_id": os.environ.get("AGENTIC_PERF_ORCHESTRATOR_SESSION_ID"),
        "session_epoch": os.environ.get("AGENTIC_PERF_ORCHESTRATOR_EPOCH"),
        "waiter_owner": invocation_id or None,
        "ticket_attempt": claim_id or None,
        "claim_id": claim_id or None,
    }
    intent_binding = {"ticket_id": ticket_id}
    intent_binding.update(
        {
            key: create_body[key]
            for key in (
                "kind",
                "validation_id",
                "presented_run_file_digest",
                "execution_intent_digest",
                "summary",
            )
        }
    )
    fence_binding = {
        key: create_body[key]
        for key in ("session_id", "session_epoch", "claim_id", "ticket_attempt")
    }

    def same_automatic_intent(item: Any) -> bool:
        return (
            isinstance(item, dict)
            and (
                item.get("automatic_attempt_no") == automatic_attempt_no
                or (automatic_attempt_no == 1 and legacy_automatic_approval(item))
            )
            and all(item.get(key) == value for key, value in intent_binding.items())
        )

    def reusable_approval(approvals: Any) -> tuple[dict[str, Any] | None, str | None]:
        if not isinstance(approvals, list):
            return None, "approval list is malformed"
        matches = [item for item in approvals if same_automatic_intent(item)]
        if not matches:
            return None, None
        if len(matches) != 1:
            return None, f"expected one automatic approval, found {len(matches)}"
        matched = matches[0]
        if (
            persisted_approval_id
            and matched.get("approval_request_id") != persisted_approval_id
        ):
            return (
                None,
                "existing automatic approval differs from the operation approval ID",
            )
        if any(matched.get(key) != value for key, value in fence_binding.items()):
            return (
                None,
                "existing automatic approval has a stale session or claim fence",
            )
        if matched.get("status") not in {"pending", "approved"}:
            return None, "existing automatic approval is not pending or approved"
        if matched.get("consumed_at") is not None and not (
            mint_only
            or persisted_approval_id
            and matched.get("approval_request_id") == persisted_approval_id
            and matched.get("status") == "approved"
        ):
            return None, "existing automatic approval was already consumed"
        approval_id = matched.get("approval_request_id")
        if not isinstance(approval_id, str) or not approval_id:
            return None, "existing automatic approval has no ID"
        return matched, None

    def bound_approved(item: Any, approval_id: str) -> bool:
        return (
            same_automatic_intent(item)
            and item.get("approval_request_id") == approval_id
            and item.get("status") == "approved"
            and item.get("consumed_at") is None
            and all(item.get(key) == value for key, value in fence_binding.items())
        )

    from agents.server_utils import ticket_state_headers

    headers = ticket_state_headers()
    if invocation_id:
        headers["X-Agentic-Perf-Invocation-Id"] = invocation_id
    if tool_call_id:
        headers["X-Agentic-Perf-Tool-Call-Id"] = tool_call_id

    store_url = os.environ.get("STATE_STORE_URL", "http://localhost:8090")
    if any(
        not isinstance(value, str) or not value
        for value in (
            *intent_binding.values(),
            *fence_binding.values(),
            invocation_id,
            tool_call_id,
        )
    ):
        return {
            "status": "rejected",
            "detail": "automatic approval requires complete intent and fence identity",
        }

    async def read_existing(client: Any) -> tuple[dict[str, Any] | None, str | None]:
        listed = await client.get(f"{store_url}/api/v1/tickets/{ticket_id}/approvals")
        if listed.status_code >= 300:
            raise RuntimeError(f"listing failed ({listed.status_code})")
        return reusable_approval(listed.json().get("approvals"))

    try:
        from providers.execution import AuditedAsyncHTTPClient

        async with AuditedAsyncHTTPClient(timeout=10.0, headers=headers) as client:
            try:
                matched, match_error = await read_existing(client)
            except Exception as exc:
                return {
                    "status": "rejected",
                    "detail": f"approval lookup failed: {exc}",
                    "retryable": True,
                }
            if match_error:
                return {"status": "rejected", "detail": match_error}
            if matched is None:
                if persisted_approval_id:
                    return {
                        "status": "rejected",
                        "detail": "operation approval ID was not found",
                        "retryable": True,
                    }
                creation_error = ""
                try:
                    suffix = "/mint" if record.get("approval_scoped_attempts") else ""
                    created = await client.post(
                        f"{store_url}/api/v1/tickets/{ticket_id}/approvals{suffix}",
                        json=create_body,
                    )
                except Exception as exc:
                    # Creation may have committed before its response was lost.
                    creation_error = f"approval creation response lost: {exc}"
                else:
                    mint_race = (
                        created.status_code == 409
                        and "automatic approval attempt does not match ticket state"
                        in created.text
                    )
                    if 300 <= created.status_code < 500 and not mint_race:
                        return {
                            "status": "rejected",
                            "detail": (
                                f"approval creation failed ({created.status_code}): "
                                f"{created.text[:200]}"
                            ),
                        }
                    if created.status_code >= 500 or mint_race:
                        creation_error = (
                            f"approval creation failed ({created.status_code})"
                        )
                    else:
                        try:
                            matched, match_error = reusable_approval([created.json()])
                        except Exception as exc:
                            creation_error = (
                                f"approval creation response was malformed: {exc}"
                            )
                        else:
                            if match_error or matched is None:
                                creation_error = (
                                    match_error
                                    or "approval creation returned an unrelated request"
                                )
                if creation_error:
                    try:
                        matched, match_error = await read_existing(client)
                    except Exception as readback_exc:
                        return {
                            "status": "rejected",
                            "detail": f"{creation_error}; reconciliation failed: {readback_exc}",
                            "retryable": True,
                        }
                    if match_error or matched is None:
                        return {
                            "status": "rejected",
                            "detail": f"{creation_error}; {match_error or 'no bound approval found'}",
                            "retryable": True,
                        }
            if matched is not None:
                approval_id = matched["approval_request_id"]
            if mint_only:
                if (
                    not matched
                    or not matched.get("attempt_id")
                    or not matched.get("execution_intent_id")
                ):
                    return {
                        "status": "rejected",
                        "detail": "missing minted attempt identity",
                    }
                return {"status": "ok", "approval": matched}
            if matched is not None and matched.get("consumed_at") is not None:
                return {
                    "status": "ok",
                    "approval_request_id": approval_id,
                    "already_consumed": True,
                }
            already_approved = matched is not None and matched["status"] == "approved"

            resolution_error = ""
            try:
                if already_approved:
                    resolved = None
                else:
                    resolved = await client.post(
                        f"{store_url}/api/v1/tickets/{ticket_id}"
                        f"/approvals/{approval_id}/resolve",
                        json={
                            "decision": "approved",
                            "reason": "automatic approval per user_pre_run_approval=false",
                            "validation_id": validation_id,
                            "presented_run_file_digest": record.get(
                                "runfile_fingerprint"
                            ),
                            "execution_intent_digest": record.get(
                                "execution_intent_digest"
                            ),
                        },
                    )
                if resolved is not None and resolved.status_code >= 300:
                    resolution_error = (
                        f"approval resolution failed ({resolved.status_code}): "
                        f"{resolved.text[:200]}"
                    )
                elif resolved is not None and not bound_approved(
                    resolved.json(), approval_id
                ):
                    resolution_error = "approval resolution response did not confirm the bound approval"
            except Exception as exc:
                resolution_error = f"approval resolution response lost: {exc}"

            if resolution_error:
                # A response can be lost after the store commits the decision.
                # Reconcile only the ID returned by create and its exact intent.
                try:
                    listed = await client.get(
                        f"{store_url}/api/v1/tickets/{ticket_id}/approvals"
                    )
                    if listed.status_code >= 300:
                        raise RuntimeError(f"listing failed ({listed.status_code})")
                    approvals = listed.json().get("approvals", [])
                    confirmed = any(
                        bound_approved(item, approval_id) for item in approvals
                    )
                except Exception as exc:
                    return {
                        "status": "rejected",
                        "detail": f"{resolution_error}; reconciliation failed: {exc}",
                        "retryable": True,
                    }
                if not confirmed:
                    return {
                        "status": "rejected",
                        "detail": f"{resolution_error}; approval was not confirmed",
                        "retryable": True,
                    }
    except Exception as exc:
        return {
            "status": "rejected",
            "detail": f"automatic approval failed: {exc}",
        }

    try:
        await _add_execution_note(
            ticket_id,
            f"**Run-file approval granted automatically** "
            f"(user_pre_run_approval=false): {approval_id} "
            f"for validation {validation_id}.",
        )
    except Exception:
        logger.warning("[benchmark] auto-approval comment failed for %s", ticket_id)
    return {"status": "ok", "approval_request_id": approval_id}


def plan_step_params(ticket: dict[str, Any]) -> dict[str, Any] | None:
    """Return the current plan step's params from the ticket's plan state."""
    cf = ticket.get("custom_fields") or {}
    plan = cf.get("execution_plan") or {}
    current_id = _resolve_current_step_id(ticket)
    if current_id is None:
        return None
    steps = plan.get("steps") or []
    step = next(
        (s for s in steps if isinstance(s, dict) and s.get("id") == current_id), None
    )
    return (step or {}).get("params") or None


def _normalize_plan_mv_params(plan_mv_params):
    """Normalize the plan step's mv_params to the {arg: vals} dict form.

    Triage emits mv_params as a list of {arg, vals} objects (the run-file
    shape); the drift check compares them as a dict. Accept both — the
    list form crashed the drift check with "'list' object has no attribute
    'items'" and blocked every comparison run driven by triage-emitted
    plans (PERF-265B06A2).
    """
    if isinstance(plan_mv_params, dict):
        return plan_mv_params
    if isinstance(plan_mv_params, list):
        normalized = {}
        for entry in plan_mv_params:
            if isinstance(entry, dict) and entry.get("arg"):
                normalized[str(entry["arg"])] = entry.get("vals")
        return normalized
    return {}


def _plan_mv_param_entries(plan_mv_params: Any) -> list[dict[str, Any]]:
    """Extract (arg, vals, role) entries from either plan mv_params form.

    A plan entry may carry an explicit ``role`` — the user's multiplex
    role contract (#1385). The same argument may appear twice with
    different roles (e.g. cpu-pin once for the client and once for the
    server), so entries are a list, never collapsed by arg. The dict form
    accepts both ``{arg: vals}`` and ``{arg: {"vals": ..., "role": ...}}``.
    """
    entries: list[dict[str, Any]] = []
    if isinstance(plan_mv_params, list):
        for entry in plan_mv_params:
            if isinstance(entry, dict) and entry.get("arg"):
                role = entry.get("role")
                entries.append(
                    {
                        "arg": str(entry["arg"]),
                        "vals": entry.get("vals"),
                        "role": str(role) if isinstance(role, str) and role else None,
                    }
                )
    elif isinstance(plan_mv_params, dict):
        for arg, value in plan_mv_params.items():
            if isinstance(value, dict):
                role = value.get("role")
                entries.append(
                    {
                        "arg": str(arg),
                        "vals": value.get("vals"),
                        "role": (str(role) if isinstance(role, str) and role else None),
                    }
                )
            else:
                entries.append({"arg": str(arg), "vals": value, "role": None})
    return entries


def _check_plan_mv_params(
    ticket: dict[str, Any],
    run_file: dict[str, Any] | None,
    plan_mv_params: dict[str, Any] | None,
    *,
    enforce_no_extras: bool = False,
) -> str:
    """Return a reason when the validated runfile does not match the plan's mv_params.

    The plan step's ``mv_params`` is the deterministic statement of what the
    benchmark must vary; the LLM-built run file must carry them verbatim in
    its ``mv-params.sets[0].params``. This is the enforcement behind "the
    plan is the intent" — it is what catches a dropped ``seconds`` value
    that would otherwise silently run the harness default (600s instead of
    the planned 30s in PERF-E47D0F45).
    """
    # Harness-neutral: the run file under execution is passed in
    # directly (from the validation record for crucible, or the
    # caller-supplied file for generic adapters). Extract the role-
    # bearing entries BEFORE normalization — normalization collapses to
    # {arg: vals} and would drop the user's role contract (#1385).
    plan_entries = _plan_mv_param_entries(plan_mv_params)
    plan_mv_params = _normalize_plan_mv_params(plan_mv_params)
    if not plan_mv_params and not enforce_no_extras:
        return ""
    run_file = run_file or {}
    benchmarks = run_file.get("benchmarks") or []
    for benchmark in benchmarks:
        if not isinstance(benchmark, dict):
            return "run file contains a malformed benchmark entry"
        mv_params = benchmark.get("mv-params") or {}
        if not isinstance(mv_params, dict):
            return "run file contains malformed mv-params"
        sets = mv_params.get("sets") or [{}]
        if not isinstance(sets, list):
            return "run file contains malformed mv-params sets"
        for param_set in sets:
            if not isinstance(param_set, dict):
                return "run file contains a malformed mv-params set"
            params = param_set.get("params") or []
            if not isinstance(params, list) or any(
                not isinstance(param, dict) or not param.get("arg") for param in params
            ):
                return "run file contains malformed mv-params"
            # #1385: the same argument may legitimately appear twice
            # with different roles (cpu-pin for the client and again for
            # the server); only duplicate (arg, role) pairs are errors.
            pairs = [
                (str(param["arg"]), str(param.get("role") or "")) for param in params
            ]
            if len(pairs) != len(set(pairs)):
                return "run file contains duplicate mv-params (same arg and role)"
            runfile_params = {str(param["arg"]): param.get("vals") for param in params}

            def _vals_of(param: dict) -> list:
                vals = param.get("vals")
                return vals if isinstance(vals, list) else [vals]

            # #1385: when the plan carries any role for an argument, the
            # run file's role set for that argument must EQUAL the plan's
            # role set — a requested server-only param generated with both
            # server and client entries changes scope while passing an
            # existence-only check. Plan-side hygiene is enforced too:
            # duplicate (arg, role) entries and mixed role/roleless entries
            # for one argument are ambiguous contracts, rejected outright.
            plan_roles: dict[str, set[str]] = {}
            for entry in plan_entries:
                key = entry["arg"]
                role = entry.get("role")
                if role is None:
                    if key in plan_roles:
                        return (
                            "plan mv-params mix roleless and role-scoped entries "
                            f"for {key!r}; give every {key!r} entry a role"
                        )
                    continue
                if role in plan_roles.setdefault(key, set()):
                    return (
                        f"plan mv-params contain duplicate entries for "
                        f"{key!r} with role={role!r}"
                    )
                plan_roles[key].add(role)
                if any(
                    other.get("arg") == key and other.get("role") is None
                    for other in plan_entries
                ):
                    return (
                        "plan mv-params mix roleless and role-scoped entries "
                        f"for {key!r}; give every {key!r} entry a role"
                    )
            for key, expected_roles in plan_roles.items():
                actual_roles = {
                    str(param.get("role") or "")
                    for param in params
                    if str(param["arg"]) == key
                }
                if actual_roles != expected_roles:
                    return (
                        f"run file mv-params violate the requested role contract: "
                        f"plan requires {key} with role(s) "
                        f"{sorted(expected_roles)!r}, run file has "
                        f"{sorted(actual_roles)!r}"
                    )
            for entry in plan_entries:
                key = entry["arg"]
                expected_vals = (
                    entry["vals"]
                    if isinstance(entry["vals"], list)
                    else [entry["vals"]]
                )
                expected_str = [str(value) for value in expected_vals]
                # Existence, not a dict lookup: the same arg may appear
                # twice with different roles and different vals.
                matching = [
                    param
                    for param in params
                    if str(param["arg"]) == key
                    and [str(value) for value in _vals_of(param)] == expected_str
                ]
                if not matching:
                    actual = runfile_params.get(key)
                    return (
                        f"run file mv-params does not match the plan: plan requires "
                        f"{key}={expected_vals!r}, run file has {actual!r} (or omits it)"
                    )
                expected_role = entry.get("role")
                if expected_role is None:
                    continue
                # The user's role contract is enforced mechanically: the
                # run-file param for this arg must carry exactly the
                # requested role — an omitted role falls to the harness's
                # ambiguous default and silently narrows the requested
                # scope (PERF-92D9775E).
                if not any(
                    str(param.get("role") or "") == expected_role for param in matching
                ):
                    actual_roles = sorted(
                        {
                            str(param.get("role") or "<omitted>")
                            for param in params
                            if str(param["arg"]) == key
                        }
                    )
                    return (
                        f"run file mv-params violate the requested role contract: "
                        f"plan requires {key} with role={expected_role!r}, run file "
                        f"has role(s) {actual_roles!r} for {key}"
                    )
            extras = sorted(set(runfile_params) - {str(key) for key in plan_mv_params})
            if extras and (plan_mv_params or enforce_no_extras):
                return (
                    "run file varies parameters the plan does not name: "
                    f"{', '.join(extras)}"
                )
    return ""


def _resolve_current_step_id(ticket: dict[str, Any]) -> int | None:
    """Derive the executing step from the ticket's own plan state.

    The authoritative source is ``execution_plan.current_step`` — in-band,
    written by the orchestrator when the plan advances. Returns None only
    when the ticket carries no plan at all (external/legacy runs).
    """
    cf = ticket.get("custom_fields") or {}
    plan = cf.get("execution_plan") or {}
    current = plan.get("current_step")
    if isinstance(current, int) and not isinstance(current, bool):
        return current
    return None


def _check_workload_group_drift(
    ticket: dict[str, Any], runfile_fingerprint: str | None
) -> str:
    """Return a drift reason when this execution would break group identity.

    Benchmark steps carrying the same ``params.workload_group`` must run
    an identical runfile: earlier completed steps in the group record the
    runfile fingerprint their execution used (written by the orchestrator's
    step-results capture), and this execution's validated runfile must
    match. Returns "" when the check passes or does not apply.

    Fail-closed (review round 2): the current step comes from the ticket's
    own ``execution_plan.current_step``, never an environment variable.
    A kernel-comparison ticket whose executing step cannot be determined
    is a rejection, not a bypass.
    """
    cf = ticket.get("custom_fields") or {}
    plan = cf.get("execution_plan") or {}
    if not plan.get("steps"):
        return ""  # no plan: external run, group enforcement does not apply
    current_id = _resolve_current_step_id(ticket)
    if current_id is None:
        return (
            "the executing plan step could not be determined from the "
            "ticket's execution_plan.current_step; refusing to run a "
            "workload-group benchmark without a verified step identity"
        )
    steps = plan.get("steps") or []
    current = next((s for s in steps if s.get("id") == current_id), None)
    if not isinstance(current, dict):
        return (
            f"execution_plan.current_step {current_id} does not match any "
            "plan step; refusing to run a workload-group benchmark "
            "without a verified step identity"
        )
    group = (current.get("params") or {}).get("workload_group")
    if not group:
        return ""

    # Harness-neutral: the caller supplies the fingerprint of the run
    # file actually being executed — from the validation record (crucible)
    # or from the caller-supplied run file (generic adapters). This keeps
    # the identity checks from being Crucible-only (review round 2).
    this_fingerprint = runfile_fingerprint or ""
    if not this_fingerprint:
        return "workload-group benchmark has no verified execution identity"

    for step in steps:
        if not isinstance(step, dict) or step.get("id", -1) >= current_id:
            continue
        if (step.get("params") or {}).get("workload_group") != group:
            continue
        results = step.get("results") or {}
        prior = results.get("runfile_fingerprint")
        if not prior:
            # A feature-created plan must establish identity on every
            # group step: a missing fingerprint means the earlier run's
            # identity was never proven, so comparison enforcement cannot
            # be satisfied (review round 2 — no silent bypass).
            return (
                f"step {step.get('id')} in workload group {group!r} has no "
                "recorded runfile fingerprint; the earlier run's identity "
                "is unproven. Re-run the earlier benchmark step so its "
                "configuration is recorded before executing this step."
            )
        if prior != this_fingerprint:
            return (
                f"step {current_id} runfile fingerprint {this_fingerprint[:12]}... "
                f"differs from step {step.get('id')} in workload group "
                f"{group!r} ({prior[:12]}...); benchmark steps in the same "
                "group must execute an identical run file. Re-validate with "
                "the exact runfile the group's earlier steps used (same "
                "benchmark parameters, e.g. mv-params)."
            )
    return ""


async def _add_execution_note(ticket_id: str, body: str) -> None:
    """Best-effort audit comment for automatic approvals."""
    from agents.server_utils import ticket_state_headers
    from providers.execution import AuditedAsyncHTTPClient

    store_url = os.environ.get("STATE_STORE_URL", "http://localhost:8090")
    headers = ticket_state_headers()
    async with AuditedAsyncHTTPClient(timeout=10.0, headers=headers) as client:
        response = await client.post(
            f"{store_url}/api/v1/tickets/{ticket_id}/comments",
            json={
                "author": f"{os.environ.get('AGENT_NAME', 'benchmark-agent')}/execute_benchmark",
                "body": body,
            },
        )
        response.raise_for_status()


def _execution_intent_mismatch(
    validation_id: str | None, harness: str, validation: dict[str, Any]
) -> str:
    message = "run_command differs from approved execution intent"
    if (
        harness == validation.get("harness") == "crucible"
        and validation.get("execution_transport") == "crucible_mcp"
        and validation.get("run_command") == _CRUCIBLE_MCP_START_INTENT
    ):
        message += (
            ". To launch the stored action, omit run_command and retry with the "
            "same validation_id and approval_request_id (if provided). A different "
            "action requires fresh validation and authorization."
        )
    return json.dumps(
        {
            "status": "rejected",
            "validation_id": validation_id,
            "reason_code": "execution_intent_mismatch",
            "message": message,
        }
    )


@mcp.tool()
async def execute_benchmark(
    controller: str | None = None,
    validation_id: str | None = None,
    approval_request_id: str | None = None,
    harness: str | None = None,
    run_command: str | None = None,
    run_file: dict | None = None,
    controller_ref: str | None = None,
    retry_after_approval_id: str | None = None,
) -> str:
    """Execute a previously validated benchmark configuration.

    Crucible execution is intentionally token-based: the caller must provide
    the validation ID returned by ``validate_benchmark``.  The runfile is
    loaded from that ticket-bound record, so a caller cannot substitute a
    different runfile between validation and execution.  Other harnesses keep
    the legacy runfile argument until they gain the same validation contract.
    For Crucible MCP, omit run_command to launch the stored approved intent.
    Use run_command only for a non-Crucible harness. A genuinely different
    action requires fresh validation and authorization before launch.
    To retry a failed automatic run, pass its approval_request_id as
    retry_after_approval_id. Re-delivering that retry resumes the same attempt.
    A new authorization may follow an unstarted predecessor. A retry requires
    a terminal failure. A running predecessor blocks both paths, and an
    indeterminate predecessor requires reconciliation before either can launch.
    """
    global _ticket
    await _ensure_init()
    default_harness = getattr(_skill_provider, "default_harness", "")
    harness_name = selected_harness_from_ticket(
        _ticket,
        default_harness=(default_harness if isinstance(default_harness, str) else ""),
    )
    if not harness_name:
        return json.dumps(
            {
                "status": "rejected",
                "reason_code": "harness_not_selected",
                "message": (
                    "The ticket must select a harness or inherit the configured "
                    "provider default before benchmark execution; use "
                    "workflow_source for Arcaflow workflows."
                ),
            }
        )
    requested_harness = (
        selected_harness_from_ticket(
            {"custom_fields": {"directives": {"harness": harness}}}
        )
        if harness is not None
        else harness_name
    )
    if requested_harness != harness_name:
        return json.dumps(
            {
                "status": "rejected",
                "reason_code": "harness_mismatch",
                "harness": harness_name,
                "message": "Execution must use the harness selected by the ticket.",
            }
        )

    if comparison_step_requested(_ticket) and harness_name != "crucible":
        return json.dumps(
            {
                "status": "rejected",
                "reason_code": "workload_group_harness_unsupported",
                "harness": harness_name,
                "message": (
                    "This harness cannot provide the durable execution receipt "
                    "required for a truthful kernel comparison."
                ),
            }
        )

    if not _supports_generic_execution(harness_name):
        return json.dumps(
            {
                "status": "rejected",
                "reason_code": "generic_execution_unsupported",
                "harness": harness_name,
                "message": (
                    f"The {harness_name!r} harness has no generic benchmark "
                    "execution adapter. Use its owning execution tool."
                ),
            }
        )

    controller_value = controller_ref if controller_ref is not None else controller
    if harness_name == "crucible":
        canonical_controller, controller_error = _resolve_controller_reference(
            controller_value, _ticket or {}
        )
        if controller_error and not _is_ticket_context_identity_error(controller_error):
            legacy_controller = _legacy_validated_controller(
                controller_value, _ticket or {}, validation_id
            )
            if legacy_controller is not None:
                canonical_controller, controller_error = legacy_controller, None
        if controller_error or not canonical_controller:
            return json.dumps(
                {
                    "status": "rejected",
                    "reason_code": (
                        "ticket_context_unavailable"
                        if _is_ticket_context_identity_error(controller_error)
                        else "controller_mismatch"
                    ),
                    "message": controller_error or "Controller reference is invalid.",
                }
            )
        controller = canonical_controller

    from agents.server_utils import assert_ticket_active

    snapshot: dict[str, Any] = {}
    active_check = await assert_ticket_active(
        expected_status="executing_benchmark",
        ticket_snapshot=snapshot,
    )
    context_error = _ticket_context_identity_error(snapshot or active_check)
    if context_error:
        return json.dumps(
            {
                "status": "rejected",
                "reason_code": "ticket_context_unavailable",
                "message": context_error,
            }
        )
    fields = (
        active_check if "custom_fields" in active_check else snapshot or _ticket or {}
    ).get("custom_fields") or {}
    validation = (
        (fields.get("benchmark_validations") or {})
        .get("records", {})
        .get(validation_id, {})
    )
    if not validation and validation_id and not os.environ.get("TICKET_ID"):
        validation = _validation_records.get(validation_id, {})
    try:
        approvals = validation_approvals(fields, validation_id)
    except MalformedApprovalEnvelopeError:
        return json.dumps({"status": "rejected", "reason_code": "malformed_approval"})
    directives = fields.get("directives")
    automatic = isinstance(directives, dict) and (
        directives.get("user_pre_run_approval") is False
    )
    automatic_attempt_no = 1
    if approval_request_id:
        approval = approvals.get(approval_request_id, {})
        if approval and approval.get("status") != "approved":
            return json.dumps(
                {"status": "rejected", "reason_code": "approval_not_granted"}
            )
        if not approval and (
            "approval_requests" in fields or validation.get("approval_scoped_attempts")
        ):
            return json.dumps({"status": "rejected", "reason_code": "unknown_approval"})
    elif automatic:
        approval = max(
            (item for item in approvals.values() if item.get("automatic_attempt_no")),
            key=lambda item: item["automatic_attempt_no"],
            default={},
        )
        automatic_attempt_no = approval.get("automatic_attempt_no", 1)
    else:
        approval = max(
            (item for item in approvals.values() if item.get("consumed_at")),
            key=lambda item: item.get("attempt_no") or 0,
            default={},
        )
    if retry_after_approval_id:
        previous = approvals.get(retry_after_approval_id, {})
        previous_no = previous.get("automatic_attempt_no")
        if approval_request_id or not automatic or not previous_no:
            return json.dumps(
                {"status": "rejected", "reason_code": "invalid_retry_approval"}
            )
        if not validation:
            return json.dumps(
                {"status": "rejected", "reason_code": "unknown_validation"}
            )
        rejection = await _predecessor_rejection(
            validation, previous, controller, harness_name, require_failure=True
        )
        if rejection:
            return rejection
        automatic_attempt_no = previous_no + 1
        approval = next(
            (
                item
                for item in approvals.values()
                if item.get("automatic_attempt_no") == automatic_attempt_no
            ),
            {},
        )
    if (
        run_command is not None
        and validation
        and run_command != validation.get("run_command")
    ):
        return _execution_intent_mismatch(validation_id, harness_name, validation)
    needs_mint = (
        not approval
        and not approval_request_id
        and automatic
        and (validation.get("approval_scoped_attempts") or automatic_attempt_no > 1)
    )
    execution = {} if needs_mint else attempt_record(validation, approval)
    if active_check.get("status") == "rejected":
        # A terminal replay is safe even after the ticket has advanced or
        # paused. Resolve it before enforcing the current execution status so
        # reconnects can retrieve the durable result without relaunching.
        replay_payload = await _terminal_replay_payload(
            validation_id,
            controller,
            harness_name,
            {} if needs_mint else validation,
            approval,
            approval_request_id,
            reconnect=not approval_request_id and not retry_after_approval_id,
        )
        if replay_payload is not None:
            return replay_payload
        return json.dumps(active_check)

    if harness_name == "crucible":
        current_ticket = (
            active_check
            if isinstance(active_check.get("custom_fields"), dict)
            else (_ticket or {})
        )
        current_controller, controller_error = _resolve_controller_reference(
            controller_value, current_ticket
        )
        if controller_error and not _is_ticket_context_identity_error(controller_error):
            legacy_controller = _legacy_validated_controller(
                controller_value, current_ticket, validation_id
            )
            if legacy_controller is not None:
                current_controller, controller_error = legacy_controller, None
        if controller_error or current_controller != controller:
            return json.dumps(
                {
                    "status": "rejected",
                    "reason_code": (
                        "ticket_context_unavailable"
                        if _is_ticket_context_identity_error(controller_error)
                        else "controller_mismatch"
                    ),
                    "message": controller_error
                    or "Controller binding changed; revalidate with the current controller reference.",
                }
            )
        controller = current_controller

    # #1425: a terminal replay is resolved before any preflight so a
    # retry of a completed run still returns its durable result even
    # when the controller service is down (read-only peek — no claim,
    # no lease, no remediation).
    if harness_name == "crucible" and _crucible_mcp is not None:
        replay_payload = await _terminal_replay_payload(
            validation_id,
            controller,
            harness_name,
            {} if needs_mint else validation,
            approval,
            approval_request_id,
            reconnect=not approval_request_id and not retry_after_approval_id,
        )
        if replay_payload is not None:
            return replay_payload

    require_no_keys = restricts_ssh_keys(fields)
    if (
        require_no_keys
        and harness_name == "crucible"
        and isinstance(_crucible_mcp, CrucibleMCPAdapter)
    ):
        binding_error = await _rebind_crucible_adapter(
            controller, str(active_check.get("id") or os.environ.get("TICKET_ID", ""))
        )
        if binding_error:
            return json.dumps(
                {
                    "status": "rejected",
                    "reason_code": "controller_mcp_binding_failed",
                    "message": binding_error,
                }
            )
    key_rejection = await _ssh_key_preflight(require_no_keys, harness_name)
    if key_rejection:
        return json.dumps(key_rejection)
    run_uuid = uuid.uuid4().hex[:8]
    step_params = plan_step_params(active_check) or {}
    in_workload_group = bool(step_params.get("workload_group"))
    comparison_step = comparison_step_requested(active_check)
    if comparison_step and not in_workload_group:
        return json.dumps(
            {
                "status": "rejected",
                "reason_code": "workload_group_step_missing",
                "message": "The comparison's current benchmark step is not identifiable.",
            }
        )
    if in_workload_group and harness_name != "crucible":
        return json.dumps(
            {
                "status": "rejected",
                "reason_code": "workload_group_harness_unsupported",
                "harness": harness_name,
                "message": (
                    "This harness cannot provide the durable execution receipt "
                    "required for a truthful kernel comparison."
                ),
            }
        )

    async def pause_for_reconciliation(reason: str) -> None:
        """Put ambiguous executions in the canonical human-guidance state."""
        ticket_id = active_check.get("id") or os.environ.get("TICKET_ID", "")
        if not ticket_id:
            return
        try:
            from providers.execution import AuditedAsyncHTTPClient

            store_url = os.environ.get("STATE_STORE_URL", "http://localhost:8090")
            token = os.environ.get("AGENTIC_PERF_API_TOKEN", "")
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            async with AuditedAsyncHTTPClient(timeout=10.0, headers=headers) as client:
                response = await client.post(
                    f"{store_url}/api/v1/tickets/{ticket_id}/transition",
                    json={
                        "status": "awaiting_customer_guidance",
                        "comment": f"Benchmark execution is indeterminate: {reason}",
                    },
                )
                if response.status_code >= 300:
                    logger.warning(
                        "Could not pause ticket %s for reconciliation", ticket_id
                    )
        except Exception:
            logger.exception("Failed to pause ticket %s for reconciliation", ticket_id)

    if harness_name == "crucible":
        if run_file is not None:
            return json.dumps(
                {
                    "status": "rejected",
                    "harness": harness_name,
                    "message": (
                        "Crucible execution does not accept a runfile. "
                        "Call validate_benchmark and pass its validation_id."
                    ),
                }
            )
        if not validation_id:
            return json.dumps(
                {
                    "status": "rejected",
                    "harness": harness_name,
                    "message": (
                        "Crucible execution requires validation_id from a "
                        "successful validate_benchmark call."
                    ),
                }
            )
        run_file, validation_error = _get_validated_runfile(
            validation_id,
            controller,
            harness_name,
            active_check,
        )
        if validation_error:
            reason_code = (
                "superseded"
                if "superseded" in validation_error
                else "legacy_unapproved"
                if "legacy" in validation_error
                else "host_bindings_changed"
                if "host bindings changed" in validation_error
                else "host_bindings_fingerprint_missing"
                if "host registry fingerprint" in validation_error
                else "fingerprint_mismatch"
                if "mismatched" in validation_error
                else "unknown"
            )
            rejection = {
                "status": "rejected",
                "harness": harness_name,
                "validation_id": validation_id,
                "reason_code": reason_code,
                "message": validation_error,
            }
            records = (
                active_check.get("custom_fields", {})
                .get("benchmark_validations", {})
                .get("records", {})
            )
            supersession = next(
                (
                    item
                    for item in records.values()
                    if isinstance(item, dict)
                    and item.get("supersedes_validation_id") == validation_id
                ),
                None,
            )
            if supersession:
                replacement_id = supersession.get("replacement_validation_id")
                replacement = records.get(replacement_id, {})
                rejection.update(
                    {
                        "invalidated_at": supersession.get("created_at"),
                        "invalidated_by": supersession.get("writer"),
                        "invalidation_reason": supersession.get("reason"),
                        "replacement_validation_id": replacement_id,
                        "replacement": {
                            key: replacement.get(key)
                            for key in (
                                "validation_id",
                                "harness",
                                "controller",
                                "runfile_fingerprint",
                            )
                        },
                    }
                )
            _emit_context_audit_event(
                os.environ.get("TICKET_ID", ""),
                agent_name="benchmark-agent",
                phase="validation_rejected",
                benchmark=str(run_file.get("benchmark", ""))
                if isinstance(run_file, dict)
                else "",
                operation=validation_id,
                namespace="benchmark-execution",
                result=rejection,
            )
            return json.dumps(rejection)
        record = active_check.get("custom_fields", {}).get(
            "benchmark_validations", {}
        ).get("records", {}).get(validation_id) or _validation_records.get(
            validation_id, {}
        )
        stored_command = record.get("run_command")
        if run_command is not None and run_command != stored_command:
            return _execution_intent_mismatch(validation_id, harness_name, record)
        run_command = stored_command
        ticket_id = str(active_check.get("id") or os.environ.get("TICKET_ID", ""))
        if record.get("execution_transport") != "crucible_mcp":
            return await _resolve_legacy_crucible_validation(
                ticket_id=ticket_id or "external",
                validation_id=validation_id,
                record=record,
                controller=controller,
                harness=harness_name,
            )
        if _crucible_mcp is None:
            return json.dumps(
                {
                    "status": "rejected",
                    "harness": harness_name,
                    "validation_id": validation_id,
                    "reason_code": "unsupported_controller",
                    "message": (
                        "The assigned Crucible controller does not support "
                        "MCP contract v3 execution."
                    ),
                }
            )
        expected_idempotency_key = f"{ticket_id or 'external'}:crucible:{validation_id}"
        if (
            record.get("mcp_contract_version") != "3"
            or record.get("crucible_idempotency_key") != expected_idempotency_key
        ):
            return json.dumps(
                {
                    "status": "rejected",
                    "harness": harness_name,
                    "validation_id": validation_id,
                    "reason_code": "mcp_revalidation_required",
                    "message": (
                        "This validation predates Crucible MCP contract v3. "
                        "Revalidate the exact run document before execution."
                    ),
                }
            )
    elif _skill_provider:
        if run_file is None:
            return json.dumps(
                {
                    "status": "rejected",
                    "harness": harness_name,
                    "message": "A runfile is required for this harness",
                }
            )
        validation = await _skill_provider.validate_runfile(run_file, harness_name)
        if not validation.get("valid", True):
            return json.dumps(
                {
                    "status": "rejected",
                    "harness": harness_name,
                    "message": (
                        "Run-file failed schema validation: "
                        f"{validation.get('errors', [])}"
                    ),
                }
            )

    if run_file is None:
        return json.dumps(
            {
                "status": "rejected",
                "harness": harness_name,
                "message": "A runfile is required for this harness",
            }
        )
    if harness_name == "crucible":
        contract_errors = crucible_runfile_contract_errors(run_file)
        if contract_errors:
            return json.dumps(
                {
                    "status": "rejected",
                    "harness": harness_name,
                    "reason_code": "invalid_runfile_contract",
                    "message": (
                        f"Run-file failed schema validation: {contract_errors}"
                    ),
                }
            )

    if run_command is not None and (
        harness_name != "crucible"
        or record.get("execution_transport") != "crucible_mcp"
    ):
        valid, reason = _validate_run_command(run_command, harness_name)
        if not valid:
            logger.warning("[benchmark] run_command rejected: %s", reason)
            return json.dumps(
                {
                    "status": "rejected",
                    "harness": harness_name,
                    "message": (
                        f"run_command rejected: {reason}. "
                        f"Only known harness binaries are allowed."
                    ),
                }
            )

    # Crucible's post-processing requires /root/.crucible/identity with a
    # non-empty CRUCIBLE_NAME/CRUCIBLE_EMAIL; a fresh install has no file, and
    # the failure otherwise appears only after the full run completes, as a
    # schema error that never names the identity (PERF-AFD1570F,
    # PERF-8C8B42B6: two full 27-test runs lost their post-processing).
    # Checked here — before the one-shot approval is consumed and before any
    # side effect — so the agent can remediate on the controller and retry
    # without burning the approval or the run. Read-only and fail-open: an
    # unresponsive probe must not block a valid run.
    if harness_name == "crucible":
        identity_rejection = await _crucible_identity_preflight(controller)
        if identity_rejection is not None:
            return json.dumps(identity_rejection)

    # Claim the durable intent before consuming the one-shot approval. A
    # reconnect that already consumed approval must still receive its cached
    # operation result rather than failing approval binding with 409.
    operation_guard: _BenchmarkOperation | None = None
    operation_record: dict[str, Any] | None = None
    operation_owned = False
    approval_already_consumed = False

    async def refresh_launch_policy() -> tuple[dict | None, dict | None]:
        nonlocal require_no_keys
        fallback = (
            active_check
            if isinstance(active_check.get("custom_fields"), dict)
            else (_ticket or {})
        )
        if harness_name == "crucible":
            rejection, ticket = await _current_registry_rejection(record, fallback)
        else:
            ticket, rejection = await _refresh_ticket_for_validation(
                fallback, expected_status="executing_benchmark"
            )
        if not rejection and ticket is not None:
            require_no_keys |= restricts_ssh_keys(ticket.get("custom_fields", {}))
            if require_no_keys:
                rejection = await _ssh_key_preflight(require_no_keys, harness_name)
        return rejection, ticket

    async def prelaunch_policy_rejection() -> str | None:
        try:
            rejection, _ = await refresh_launch_policy()
        except Exception:
            logger.exception("Could not refresh the ticket before benchmark launch")
            rejection = {
                "status": "rejected",
                "reason_code": "ticket_context_unavailable",
            }
        except asyncio.CancelledError:
            if operation_owned:
                await asyncio.shield(operation_guard.close())
            raise
        if rejection is None:
            return None
        if operation_owned:
            try:
                await operation_guard.release(operation_record)
            except Exception:
                logger.exception("Could not release the prepared benchmark operation")
            finally:
                await operation_guard.close()
        return json.dumps(rejection)

    autoapproval_eligible = (
        harness_name == "crucible"
        and bool(active_check.get("id") or os.environ.get("TICKET_ID"))
        and not approval_request_id
        and automatic
    )
    if autoapproval_eligible and validation_id and needs_mint:
        # Minting an automatic approval is an external side effect. Re-read the
        # ticket and its key policy immediately before it, so a no_changes
        # PATCH that landed after the initial preflight stops the launch here.
        if rejection_payload := await prelaunch_policy_rejection():
            return rejection_payload
        minted = await _autoconsume_runfile_approval(
            active_check,
            validation_id,
            automatic_attempt_no=automatic_attempt_no,
            mint_only=True,
        )
        if minted.get("status") != "ok":
            return json.dumps(
                {
                    "status": "rejected",
                    "reason_code": "approval_required",
                    "auto_approval_error": minted.get("detail"),
                }
            )
        approval = minted["approval"]
        if not valid_attempt_approval(approval):
            return json.dumps(
                {"status": "rejected", "reason_code": "malformed_approval"}
            )
        execution = attempt_record(record, approval)
    predecessor_id = approval.get("previous_execution_intent_id")
    if predecessor_id:
        predecessor = next(
            (
                item
                for item in approvals.values()
                if (
                    item.get("execution_intent_id")
                    or validation.get("execution_intent_id")
                    or validation_id
                )
                == predecessor_id
            ),
            None,
        )
        if not predecessor:
            return json.dumps(
                {"status": "rejected", "reason_code": "unknown_predecessor"}
            )
        if (
            not retry_after_approval_id
            or predecessor["approval_request_id"] != retry_after_approval_id
        ):
            rejection = await _predecessor_rejection(
                validation, predecessor, controller, harness_name, require_failure=False
            )
            if rejection:
                return rejection
    if validation_id and (approval_request_id or autoapproval_eligible):
        ticket_id = os.environ.get("TICKET_ID", "")
        preclaim_record = execution or record
        intent_key, intent_hash, immutable_intent = _benchmark_intent_identity(
            ticket_id,
            validation_id,
            preclaim_record,
            controller,
            harness_name,
            run_command or "crucible run",
        )
        if rejection_payload := await prelaunch_policy_rejection():
            return rejection_payload
        operation_guard = _validation_operation(
            intent_key, intent_hash, validation_id, record
        )
        operation_record, acquisition = await operation_guard.acquire()
        if acquisition == "attempt_in_progress":
            await operation_guard.close()
            return _attempt_in_progress(
                operation_record.get("operation_key") or intent_key
            )
        if acquisition == "terminal":
            cached = (operation_record.get("result_descriptor") or {}).get(
                "benchmark_result"
            )
            await operation_guard.close()
            binding_error = _replay_binding_error(
                operation_record, approval_request_id, preclaim_record
            )
            if binding_error:
                return binding_error
            if isinstance(cached, dict):
                cached = _cached_execution(ticket_id, cached, intent_key)
                _emit_context_audit_event(
                    ticket_id,
                    agent_name="benchmark-agent",
                    phase="duplicate",
                    benchmark=str(run_file.get("benchmark", "")),
                    operation=intent_key,
                    namespace="benchmark-execution",
                    result={"status": "existing_operation"},
                )
                return json.dumps(
                    {**cached, "operation_id": intent_key, "existing_operation": True}
                )
            _emit_context_audit_event(
                ticket_id,
                agent_name="benchmark-agent",
                phase="duplicate",
                benchmark=str(run_file.get("benchmark", "")),
                operation=intent_key,
                namespace="benchmark-execution",
                result={"status": "indeterminate"},
            )
            return json.dumps(
                {
                    "status": operation_record.get("terminal_outcome", "indeterminate"),
                    "reason_code": operation_record.get(
                        "terminal_outcome", "indeterminate"
                    ),
                    "operation_id": intent_key,
                    "operation": operation_record,
                    "existing_operation": True,
                }
            )
        if acquisition != "acquired":
            await operation_guard.close()
            _emit_context_audit_event(
                ticket_id,
                agent_name="benchmark-agent",
                phase="duplicate",
                benchmark=str(run_file.get("benchmark", "")),
                operation=intent_key,
                namespace="benchmark-execution",
                result={"status": "existing_operation"},
            )
            return json.dumps(
                {
                    "status": "rejected",
                    "reason_code": "operation_registry_unavailable"
                    if acquisition == "unavailable"
                    else "existing_operation",
                    "operation_id": intent_key,
                }
            )
        operation_owned = True
        if harness_name == "crucible":
            await operation_guard.start_renewal(operation_record)
        try:
            await operation_guard.transition(
                "prepared", operation_record, descriptor={"intent": immutable_intent}
            )
        except Exception:
            await operation_guard.terminalize(
                operation_record, "indeterminate", {"outcome": "indeterminate"}
            )
            await operation_guard.close()
            await pause_for_reconciliation("execution intent preparation failed")
            return json.dumps({"status": "indeterminate", "operation_id": intent_key})

    # Workload-group immutability (#998): benchmark steps in the same
    # workload_group must execute an identical runfile, and a plan step
    # that names mv_params must see them verbatim in the validated run
    # file. Checked here — immediately before the approval gate and any
    # side effect — because a mismatch means the LLM rebuilt the run file
    # differently than planned (observed in PERF-E47D0F45: one run
    # silently executed the sleep benchmark's 600s default instead of the
    # planned 30s, making the A/B comparison invalid).
    # Harness-neutral run-file identity: crucible resolves the run file
    # from the validation record; generic adapters execute the
    # caller-supplied run_file directly. Both must satisfy the same
    # group-identity and plan-parameter checks (review round 2).
    if run_file is not None:
        effective_run_file = run_file
        current_fingerprint = _runfile_fingerprint(run_file)
    else:
        cf_exec = active_check.get("custom_fields") or {}
        manifest_exec = cf_exec.get("benchmark_validations") or {}
        records_exec = (
            manifest_exec.get("records", {}) if isinstance(manifest_exec, dict) else {}
        )
        record_exec = records_exec.get(validation_id) if validation_id else None
        effective_run_file = (
            record_exec.get("run_file") if isinstance(record_exec, dict) else None
        )
        current_fingerprint = (
            record_exec.get("runfile_fingerprint")
            if isinstance(record_exec, dict)
            else None
        )
    effective_fingerprint = (
        comparison_fingerprint(record) if in_workload_group else current_fingerprint
    )
    drift = _check_workload_group_drift(active_check, effective_fingerprint)
    if drift:
        rejection = {
            "status": "rejected",
            "reason_code": "workload_drift",
            "message": drift,
        }
        if operation_guard and operation_owned:
            await operation_guard.terminalize(
                operation_record,
                "fail",
                {"outcome": "workload_drift", "benchmark_result": rejection},
            )
            await operation_guard.close()
        return json.dumps(rejection)
    plan_mv = step_params.get("mv_params")
    if plan_mv or in_workload_group:
        mv_error = _check_plan_mv_params(
            active_check,
            effective_run_file,
            plan_mv,
            enforce_no_extras=in_workload_group,
        )
        if mv_error:
            rejection = {
                "status": "rejected",
                "reason_code": "runfile_params_mismatch",
                "message": mv_error,
            }
            if operation_guard and operation_owned:
                await operation_guard.terminalize(
                    operation_record,
                    "fail",
                    {
                        "outcome": "runfile_params_mismatch",
                        "benchmark_result": rejection,
                    },
                )
                await operation_guard.close()
            return json.dumps(rejection)

    # Claim the execution intent before creating an automatic approval. The
    # acquired lease remains held through approval consumption and execution.
    if (
        harness_name == "crucible"
        and (active_check.get("id") or os.environ.get("TICKET_ID"))
        and not approval_request_id
    ):
        persisted_approval_id = (
            (operation_record.get("external_ids") or {}).get("approval_request_id")
            if operation_record
            else None
        )
        # Creating and resolving an automatic approval are external side
        # effects. Re-read the ticket and key policy immediately before them;
        # a rejection releases the prepared fence via the shared helper.
        if rejection_payload := await prelaunch_policy_rejection():
            return rejection_payload
        autoapproval = await _autoconsume_runfile_approval(
            active_check, validation_id, persisted_approval_id, automatic_attempt_no
        )
        if autoapproval.get("status") == "ok":
            approval_request_id = autoapproval["approval_request_id"]
            approval_already_consumed = autoapproval.get("already_consumed", False)
        else:
            rejection = {
                "status": "rejected",
                "reason_code": "approval_required",
                "message": "ticket-scoped benchmark execution requires approval_request_id",
            }
            if autoapproval.get("detail"):
                rejection["auto_approval_error"] = autoapproval["detail"]
                rejection["message"] += "; automatic approval was attempted and failed"
            if operation_guard and operation_owned:
                rejection["operation_id"] = intent_key
                if approval.get("approval_request_id"):
                    rejection["approval_request_id"] = approval["approval_request_id"]
                if not autoapproval.get("retryable"):
                    await operation_guard.terminalize(
                        operation_record,
                        "fail",
                        {"outcome": "approval_required", "benchmark_result": rejection},
                    )
                else:
                    # Retryable: release the pre-side-effect lease so the
                    # retry acquires cleanly instead of waiting out the
                    # TTL against existing_operation (#1357).
                    try:
                        await operation_guard.release(operation_record)
                    except Exception:
                        logger.exception(
                            "[benchmark] operation release failed; lease "
                            "will lapse at TTL"
                        )
                await operation_guard.close()
            return json.dumps(rejection)

    if approval_request_id:
        # #798 owns the approval capability boundary.  #788 may add richer
        # operation claims later; this optional token is deliberately checked
        # immediately before any benchmark-side effect.
        ticket_id = active_check.get("id") or os.environ.get("TICKET_ID", "")
        record = (
            (
                active_check.get("custom_fields", {})
                .get("benchmark_validations", {})
                .get("records", {})
                .get(validation_id, {})
            )
            if validation_id
            else {}
        )
        if not ticket_id or not validation_id or not isinstance(record, dict):
            if operation_guard and operation_owned:
                await operation_guard.terminalize(
                    operation_record, "fail", {"outcome": "approval_binding_missing"}
                )
                await operation_guard.close()
            return json.dumps(
                {"status": "rejected", "reason_code": "approval_binding_missing"}
            )
        claim_id = os.environ.get("AGENTIC_PERF_CLAIM_ID") or (
            (active_check.get("custom_fields", {}).get("claim") or {}).get("claim_id")
        )
        consume_body = {
            "validation_id": validation_id,
            "presented_run_file_digest": record.get("runfile_fingerprint"),
            "execution_intent_digest": record.get("execution_intent_digest"),
            "session_id": os.environ.get("AGENTIC_PERF_ORCHESTRATOR_SESSION_ID"),
            "session_epoch": os.environ.get("AGENTIC_PERF_ORCHESTRATOR_EPOCH"),
            "ticket_attempt": claim_id,
            "claim_id": claim_id,
        }
        external_ids = (operation_record or {}).get("external_ids") or {}
        persisted_approval_id = external_ids.get("approval_request_id")
        if persisted_approval_id and persisted_approval_id != approval_request_id:
            if operation_guard and operation_owned:
                # Deterministic, retryable-with-right-input rejection before
                # any side effect: release, don't leak the lease (#1357).
                try:
                    await operation_guard.release(operation_record)
                except Exception:
                    logger.exception(
                        "[benchmark] operation release failed; lease will lapse at TTL"
                    )
                await operation_guard.close()
            return json.dumps(
                {"status": "rejected", "reason_code": "approval_binding_mismatch"}
            )
        if operation_guard and operation_owned and not persisted_approval_id:
            try:
                operation_record = await operation_guard.transition(
                    "external-id",
                    operation_record,
                    external_ids={
                        **external_ids,
                        "approval_request_id": approval_request_id,
                    },
                )
            except Exception:
                logger.exception("[benchmark] approval ID persistence failed")
                try:
                    await operation_guard.release(operation_record)
                except Exception:
                    logger.exception(
                        "[benchmark] operation release failed; lease will lapse at TTL"
                    )
                await operation_guard.close()
                return json.dumps(
                    {"status": "rejected", "reason_code": "approval_check_failed"}
                )

        def bound_consumed_approval(item: Any) -> bool:
            expected = {
                "approval_request_id": approval_request_id,
                "ticket_id": ticket_id,
                "kind": "benchmark_run_file",
                **consume_body,
            }
            return (
                isinstance(item, dict)
                and all(isinstance(value, str) and value for value in expected.values())
                and all(item.get(key) == value for key, value in expected.items())
                and item.get("status") == "approved"
                and item.get("consumed_at") is not None
            )

        async def read_consumed(client: Any) -> bool:
            listed = await client.get(
                f"{store_url}/api/v1/tickets/{ticket_id}/approvals"
            )
            if listed.status_code >= 300:
                raise RuntimeError(f"approval lookup failed ({listed.status_code})")
            approvals = listed.json().get("approvals")
            if not isinstance(approvals, list):
                raise RuntimeError("approval lookup returned a malformed list")
            matches = [
                item
                for item in approvals
                if isinstance(item, dict)
                and item.get("approval_request_id") == approval_request_id
            ]
            if len(matches) != 1:
                return False
            return bound_consumed_approval(matches[0])

        try:
            from providers.execution import AuditedAsyncHTTPClient

            store_url = os.environ.get("STATE_STORE_URL", "http://localhost:8090")
            from agents.server_utils import ticket_state_headers

            headers = ticket_state_headers()
            async with AuditedAsyncHTTPClient(timeout=10.0, headers=headers) as client:
                if persisted_approval_id:
                    approval_already_consumed = await read_consumed(client)
                if not approval_already_consumed:
                    if rejection_payload := await prelaunch_policy_rejection():
                        return rejection_payload
                    try:
                        consumed = await client.post(
                            f"{store_url}/api/v1/tickets/{ticket_id}/approvals/"
                            f"{approval_request_id}/consume",
                            json=consume_body,
                        )
                    except Exception:
                        # A lost response can follow a committed consume.
                        approval_already_consumed = await read_consumed(client)
                        if not approval_already_consumed:
                            raise
                    else:
                        if consumed.status_code >= 500 or consumed.status_code == 409:
                            approval_already_consumed = await read_consumed(client)
                            if (
                                consumed.status_code >= 500
                                and not approval_already_consumed
                            ):
                                raise RuntimeError(
                                    "approval consume could not be confirmed"
                                )
                        if (
                            300 <= consumed.status_code < 500
                            and not approval_already_consumed
                        ):
                            if operation_guard and operation_owned:
                                await operation_guard.terminalize(
                                    operation_record, "fail", {"outcome": "rejected"}
                                )
                                await operation_guard.close()
                            return json.dumps(
                                {
                                    "status": "rejected",
                                    "reason_code": "approval_not_approved",
                                }
                            )
        except Exception:
            logger.exception("[benchmark] approval capability consumption failed")
            # The operation is still prepared. An uncertain consume or failed
            # readback must remain reclaimable after its lease expires.
            if operation_guard and operation_owned:
                await operation_guard.close()
            return json.dumps(
                {"status": "rejected", "reason_code": "approval_check_failed"}
            )

    async def _benchmark_progress(output_line: str, elapsed: int) -> None:
        minutes = elapsed // 60
        await tool_progress(
            f"[{minutes}m] {output_line}",
            "execute_benchmark",
        )

    # #1425: health-check the controller's Crucible MCP service before
    # the first launch side effect — after every deterministic intent,
    # binding, and approval check has passed. A stopped service is
    # remediated here (execution exists to start far heavier things);
    # a service that cannot be started fails with the remediation named,
    # instead of an unactionable failure deep in the launch.
    if harness_name == "crucible" and _crucible_mcp is not None:
        if rejection_payload := await prelaunch_policy_rejection():
            return rejection_payload
        health_error = await _ensure_crucible_mcp_available(
            allow_start=not require_no_keys
        )
        if health_error is not None:
            # Pre-side-effect rejection: release the prepared operation
            # (non-terminal) so a retry after the service is restored
            # reuses it rather than minting a new execution attempt.
            if operation_guard and operation_owned:
                await operation_guard.close()
            return health_error

    # Every non-Crucible branch below performs its side effects directly.
    # The initial preflight ran before several awaits, so re-read the ticket
    # once here: a no_changes PATCH that landed since must reject the launch
    # before any branch can interpolate runfile text into a remote command.
    if harness_name != _CRUCIBLE_TOOL_OWNER:
        if rejection_payload := await prelaunch_policy_rejection():
            return rejection_payload

    async def kube_mutation(command: str, *, timeout: int = 60) -> SSHResult:
        return await _ssh.run_with_progress(
            controller, command, mutating=True, timeout=timeout, poll_interval=1
        )

    cleanup_pending: str | None = None

    # Every non-Crucible branch performs its side effects directly and is not
    # advertised as idempotent: it has no durable validation lifecycle or
    # controller-side reconciliation identity, and MCP middleware prevents
    # duplicate delivery but cannot safely replay a lost launch. Fence the
    # checked host-bindings and SSH-key snapshot for the whole branch: the
    # state store refuses a narrowing ssh_key_management PATCH while a launch
    # fence is held, so the branch cannot race a policy change between the
    # recheck above and its remote side effects. Claim before dispatch and
    # release on every exit. The per-side-effect rechecks below are defense in
    # depth for a reader that bypasses the store or observes a stale snapshot.
    async def _run_non_crucible_branch() -> str:
        nonlocal cleanup_pending
        if harness_name == "kube-burner":
            try:
                import yaml

                yaml_dump = yaml.dump
            except ImportError:
                yaml_dump = None

            config = run_file.get("config", {})
            templates = run_file.get("templates", {})

            template_dir = f"/tmp/kb-{run_uuid}"
            config_path = f"{template_dir}/config.yml"

            await _ssh.run(controller, f"mkdir -p {template_dir}")

            if yaml_dump:
                config_content = yaml_dump(config, default_flow_style=False)
            else:
                config_content = json.dumps(config, indent=2)

            await _ssh.run(
                controller,
                f"cat > {config_path} << 'KBEOF'\n{config_content}\nKBEOF",
            )

            for tpl_name, tpl_content in templates.items():
                tpl_path = f"{template_dir}/{tpl_name}"
                await _ssh.run(
                    controller,
                    f"cat > {tpl_path} << 'KBEOF'\n{tpl_content}\nKBEOF",
                )

            kb_cmd = run_command or "kube-burner init"
            cmd = (
                f"cd {template_dir} && {kb_cmd} -c {config_path} --uuid {run_uuid} 2>&1"
            )
            if refusal := await prelaunch_policy_rejection():
                return refusal
            logger.info(f"[benchmark] Executing kube-burner: {cmd}")
            result = await _ssh.run_with_progress(
                controller,
                cmd,
                progress_callback=_benchmark_progress,
            )

            response = {
                "status": "completed" if result.exit_code == 0 else "failed",
                "exit_code": result.exit_code,
                "run_id": f"kube-burner-{run_uuid}",
                "harness": "kube-burner",
                "message": (
                    "Benchmark completed"
                    if result.exit_code == 0
                    else f"Benchmark failed (exit {result.exit_code})"
                ),
            }
            if result.exit_code == 0:
                response["output"] = (result.stdout or "")[-6000:]
                local_indexers = [
                    endpoint["indexer"]
                    for endpoint in config.get("metricsEndpoints", [])
                    if isinstance(endpoint, dict)
                    and isinstance(endpoint.get("indexer"), dict)
                    and endpoint["indexer"].get("type") == "local"
                ]
                result_directories: list[str] = []
                for indexer in local_indexers:
                    metrics_directory = indexer.get("metricsDirectory")
                    if not metrics_directory:
                        metrics_directory = "collected-metrics-{{.UUID}}"
                    metrics_directory = str(metrics_directory).replace(
                        "{{.UUID}}", run_uuid
                    )
                    result_directory = os.path.normpath(
                        os.path.join(template_dir, metrics_directory)
                    )
                    if (
                        os.path.commonpath([template_dir, result_directory])
                        == template_dir
                    ):
                        result_directories.append(result_directory)

                response["result_directories"] = result_directories
                result_files: list[str] = []
                for result_directory in result_directories:
                    listing = await _ssh.run(
                        controller,
                        "find "
                        f"{shlex.quote(result_directory)} "
                        "-maxdepth 2 -type f -name '*.json' -printf '%P\\n' "
                        "2>/dev/null | sort | head -20",
                        timeout=30,
                    )
                    for relative_path in (listing.stdout or "").splitlines():
                        if relative_path:
                            result_files.append(
                                os.path.join(result_directory, relative_path)
                            )
                        if len(result_files) >= 20:
                            break
                    if len(result_files) >= 20:
                        break

                response["result_files"] = result_files
                if result_files:
                    # Keep the model-facing payload bounded; the returned file
                    # list lets the agent retrieve individual artifacts if needed.
                    files_to_read = result_files[:20]
                    read_command = (
                        "cat -- "
                        + " ".join(shlex.quote(path) for path in files_to_read)
                        + " 2>/dev/null | head -c 6000"
                    )
                    metrics_result = await _ssh.run(
                        controller, read_command, timeout=30
                    )
                    metrics_content = metrics_result.stdout or ""
                    if len(files_to_read) == 1 and len(metrics_content) < 6000:
                        try:
                            response["result_summary"] = json.loads(metrics_content)
                        except json.JSONDecodeError:
                            response["result_summary"] = {
                                "files": files_to_read,
                                "content": metrics_content,
                                "truncated": False,
                            }
                    else:
                        response["result_summary"] = {
                            "files": files_to_read,
                            "content": metrics_content,
                            "truncated": len(metrics_content) >= 6000,
                        }
                else:
                    response["result_collection"] = {
                        "status": "empty",
                        "message": (
                            "kube-burner exited successfully but no local JSON result "
                            "files were found in the configured metrics directory"
                        ),
                    }
            if result.exit_code != 0:
                response.update(
                    _truncated_output_guidance(
                        result.stdout or "",
                        result.stderr or "",
                        controller=controller,
                    )
                )
            return json.dumps(response)

        if harness_name == "benchmark-runner":
            env_vars = dict(run_file.get("env_vars", {}))
            container_image = run_file.get(
                "container_image", "quay.io/benchmark-runner/benchmark-runner:latest"
            )
            artifacts_dir = run_file.get(
                "artifacts_dir", "/tmp/benchmark-runner-run-artifacts"
            )
            kubeconfig_path = run_file.get("kubeconfig_path", "/root/.kube/config")

            if "KUBEADMIN_PASSWORD" not in env_vars:
                password_path = run_file.get("kubeadmin_password_path", "")
                if password_path:
                    pw_result = await _ssh.run(
                        controller, f"cat {password_path} 2>/dev/null"
                    )
                    if pw_result.exit_code == 0 and pw_result.stdout.strip():
                        env_vars["KUBEADMIN_PASSWORD"] = pw_result.stdout.strip()

            for k, v in env_vars.items():
                if "\n" in k or "\r" in k or "\n" in v or "\r" in v:
                    return json.dumps(
                        {
                            "status": "rejected",
                            "harness": "benchmark-runner",
                            "message": (
                                f"env var {k!r} contains newline/CR — "
                                "rejected to prevent env-file injection"
                            ),
                        }
                    )

            env_tmpdir_result = await _ssh.run(
                controller,
                "mktemp -d /tmp/.benchmark-env-XXXXXXXX",
                timeout=10,
            )
            if env_tmpdir_result.exit_code != 0 or not env_tmpdir_result.stdout.strip():
                return json.dumps(
                    {
                        "status": "failed",
                        "harness": "benchmark-runner",
                        "message": "Failed to create secure env temp dir on controller",
                    }
                )
            env_dir = env_tmpdir_result.stdout.strip()
            env_file_path = f"{env_dir}/env"

            env_file_content = "\n".join(f"{k}={v}" for k, v in env_vars.items())
            write_result = await _ssh.run(
                controller,
                f"cat > {env_file_path} && chmod 600 {env_file_path}",
                stdin_data=env_file_content.encode(),
            )
            if write_result.exit_code != 0:
                await _ssh.run(controller, f"rm -rf {env_dir}")
                return json.dumps(
                    {
                        "status": "failed",
                        "harness": "benchmark-runner",
                        "message": "Failed to write env file on controller",
                    }
                )

            await _ssh.run(controller, f"mkdir -p {artifacts_dir}")

            cmd = (
                f"podman run --rm --env-file {env_file_path} "
                f"-v {kubeconfig_path}:/root/.kube/config "
                f"-v {artifacts_dir}:{artifacts_dir} "
                f"--privileged "
                f"{container_image} 2>&1"
            )
            logger.info(
                "[benchmark] Executing benchmark-runner: %s (env-file: %d vars)",
                container_image,
                len(env_vars),
            )
            try:
                if refusal := await prelaunch_policy_rejection():
                    return refusal
                result = await _ssh.run_with_progress(
                    controller,
                    cmd,
                    progress_callback=_benchmark_progress,
                )
            finally:
                await _ssh.run(controller, f"rm -rf {env_dir}")

            artifacts_cmd = f"ls {artifacts_dir}/ 2>/dev/null | tail -1"
            artifacts_result = await _ssh.run(controller, artifacts_cmd)
            run_dir = (
                artifacts_result.stdout.strip()
                if artifacts_result.exit_code == 0
                else ""
            )

            response = {
                "status": "completed" if result.exit_code == 0 else "failed",
                "exit_code": result.exit_code,
                "run_id": f"benchmark-runner-{run_uuid}",
                "run_dir": f"{artifacts_dir}/{run_dir}" if run_dir else "",
                "harness": "benchmark-runner",
                "message": (
                    "Benchmark completed"
                    if result.exit_code == 0
                    else f"Benchmark failed (exit {result.exit_code})"
                ),
            }
            if result.exit_code == 0 and run_dir:
                full_dir = f"{artifacts_dir}/{run_dir}"
                ls_result = await _ssh.run(
                    controller,
                    f"ls -la {full_dir}/ 2>/dev/null | head -30",
                    timeout=30,
                )
                if ls_result.exit_code == 0 and ls_result.stdout:
                    response["result_summary"] = ls_result.stdout.strip()
            if result.exit_code != 0:
                response.update(
                    _truncated_output_guidance(
                        result.stdout or "",
                        result.stderr or "",
                        controller=controller,
                    )
                )
            return json.dumps(response)

        if harness_name == "zathras":
            scenario = run_file.get("scenario", {})
            if not scenario and ("global" in run_file or "systems" in run_file):
                scenario = {
                    k: v
                    for k, v in run_file.items()
                    if k not in ("harness", "local_config", "host_config_name", "tags")
                }
            local_config = run_file.get("local_config")
            host_config_name = run_file.get("host_config_name", "")

            if local_config and host_config_name:
                config_content = "\n".join(f"{k}: {v}" for k, v in local_config.items())
                await _ssh.run(
                    controller,
                    f"mkdir -p /opt/zathras/local_configs && cat > /opt/zathras/local_configs/{host_config_name}.config << 'ZEOF'\n{config_content}\nZEOF",
                )

            ZATHRAS_NO_ARG_FLAGS = {
                "no_clean_up",
                "no_packages",
                "no_pip_packages",
                "no_system_packages",
                "no_spot_recover",
                "persistent_log",
                "preflight_check",
                "run_chronicler",
                "run_chronicler_strict",
                "skip_test_version_check",
                "ignore_repo_errors",
                "create_only",
                "force_upload",
                "verbose",
            }
            for section in ("global", "systems"):
                if section not in scenario:
                    continue
                if section == "global":
                    items = scenario["global"]
                    for key in list(items.keys()):
                        if key in ZATHRAS_NO_ARG_FLAGS and items[key] in (
                            True,
                            "true",
                            "True",
                            "yes",
                        ):
                            items[key] = ""
                        if (
                            key == "ssh_key_file"
                            and isinstance(items[key], str)
                            and items[key].startswith("~")
                        ):
                            items[key] = "/root" + items[key][1:]
                else:
                    for sys_name, sys_conf in scenario["systems"].items():
                        if not isinstance(sys_conf, dict):
                            continue
                        if (
                            "ssh_key_file" in sys_conf
                            and isinstance(sys_conf["ssh_key_file"], str)
                            and sys_conf["ssh_key_file"].startswith("~")
                        ):
                            sys_conf["ssh_key_file"] = (
                                "/root" + sys_conf["ssh_key_file"][1:]
                            )

            try:
                import yaml

                scenario_yaml = yaml.dump(scenario, default_flow_style=False)
            except ImportError:
                scenario_yaml = json.dumps(scenario, indent=2)

            scenario_path = f"/tmp/scenario-{run_uuid}.yml"
            await _ssh.run(
                controller,
                f"cat > {scenario_path} << 'ZEOF'\n{scenario_yaml}\nZEOF",
            )

            burden_cmd = run_command or "/opt/zathras/bin/burden"

            preflight_cmd = f"cd /opt/zathras && {burden_cmd} --preflight_check --scenario {scenario_path}"
            logger.info(f"[benchmark] Running zathras preflight: {preflight_cmd}")
            preflight = await _ssh.run(controller, preflight_cmd, timeout=120)
            if preflight.exit_code != 0:
                return json.dumps(
                    {
                        "status": "rejected",
                        "harness": "zathras",
                        "message": (
                            "Scenario failed zathras preflight_check and was NOT executed. "
                            "Fix the scenario and try again.\n"
                            + (preflight.stdout or "")
                            + (preflight.stderr or "")
                        ),
                    }
                )

            cmd = f"cd /opt/zathras && {burden_cmd} --scenario {scenario_path}"
            if refusal := await prelaunch_policy_rejection():
                return refusal
            logger.info(f"[benchmark] Executing zathras: {cmd}")
            result = await _ssh.run_with_progress(
                controller,
                cmd,
                progress_callback=_benchmark_progress,
            )

            run_dir = ""
            run_dir_re = re.compile(r"Results stored in:\s*(\S+)")
            for line in result.stdout.split("\n"):
                m = run_dir_re.search(line)
                if m:
                    run_dir = m.group(1)
                    break

            response = {
                "status": "completed" if result.exit_code == 0 else "failed",
                "exit_code": result.exit_code,
                "run_dir": run_dir,
                "run_id": run_dir.rstrip("/").split("/")[-1]
                if run_dir
                else f"zathras-{run_uuid}",
                "harness": "zathras",
                "message": "Benchmark completed"
                if result.exit_code == 0
                else f"Benchmark failed (exit {result.exit_code})",
            }
            if result.exit_code == 0 and run_dir:
                ls_result = await _ssh.run(
                    controller,
                    f"ls -la {run_dir}/ 2>/dev/null | head -30",
                    timeout=30,
                )
                if ls_result.exit_code == 0 and ls_result.stdout:
                    response["result_summary"] = ls_result.stdout.strip()
            if result.exit_code != 0:
                response.update(
                    _truncated_output_guidance(
                        result.stdout or "",
                        result.stderr or "",
                        controller=controller,
                    )
                )
            return json.dumps(response)

        if harness_name == "ioscale":
            try:
                import yaml

                yaml_dump = yaml.dump
            except ImportError:
                yaml_dump = None

            test_type = run_file.get("test_type", "fio")
            vm_config = run_file.get("vm_config", {})
            test_config = run_file.get("test_config", {})
            kubeconfig = run_file.get("kubeconfig", "/root/.kube/config")

            template_dir = f"/tmp/ioscale-{run_uuid}"
            await _ssh.run(controller, f"mkdir -p {template_dir}")

            kc = f"KUBECONFIG={kubeconfig}"

            storage_class = vm_config.get("storage_class", "")
            if not storage_class:
                sc_result = await _ssh.run(
                    controller,
                    f"{kc} oc get sc -o jsonpath='{{.items[0].metadata.name}}'",
                )
                storage_class = sc_result.stdout.strip()
                if not storage_class:
                    return json.dumps(
                        {
                            "status": "failed",
                            "harness": "ioscale",
                            "message": "No StorageClass found on cluster",
                        }
                    )

            vm_name = f"ioscale-vm-{run_uuid}"
            ns = "default"
            cores = vm_config.get("cores", 4)
            memory = vm_config.get("memory", "8Gi")
            storage_size = vm_config.get("storage_size", "100Gi")
            vm_config.get(
                "image_url",
                "https://dl.fedoraproject.org/pub/fedora/linux/releases/43/"
                "Cloud/x86_64/images/Fedora-Cloud-Base-Generic-43-1.6.x86_64.qcow2",
            )

            if refusal := await prelaunch_policy_rejection():
                return refusal
            key_setup = await _ssh.run_with_progress(
                controller,
                f"{kc} ssh-keygen -t rsa -f {template_dir}/vm-key -N '' -q 2>/dev/null &&"
                f" {kc} oc create secret generic vmkeyroot"
                f" --from-file=key={template_dir}/vm-key.pub"
                f" -n {ns} --dry-run=client -o yaml | {kc} oc apply -f -",
                poll_interval=1,
                timeout=300,
                mutating=True,
            )
            if key_setup.exit_code:
                return json.dumps(
                    {
                        "status": "failed",
                        "harness": "ioscale",
                        "message": key_setup.stderr or key_setup.stdout,
                    }
                )

            tpl_file = "geniotest.yml" if test_type == "fio" else "vmdbtest.yml"
            data_dv = f"data-{run_uuid}"
            vm_yaml_cmd = (
                f"sed"
                f" -e 's/ocs-storagecluster-ceph-rbd/{storage_class}/g'"
                f" -e 's/vm-test-io/{vm_name}/g'"
                f" -e 's/vm-test-db/{vm_name}/g'"
                f" -e 's/dataiotest/{data_dv}/g'"
                f" -e 's/datavolumedb/{data_dv}/g'"
                f" -e 's/vm-testvm/{vm_name}/g'"
                f" -e 's/vm-dataiotest/vm-{data_dv}/g'"
                f" -e 's/vm-datavolumedb/vm-{data_dv}/g'"
                f" -e 's/storage: 100Gi/storage: {storage_size}/g'"
                f" -e 's/cores: 4/cores: {cores}/g'"
                f" -e 's/sockets: 2/sockets: 1/g'"
                f" -e 's/memory: 8Gi/memory: {memory}/g'"
                f" /opt/ioscale/templates/{tpl_file}"
                f" > {template_dir}/vm.yaml"
            )
            await _ssh.run(controller, vm_yaml_cmd)

            logger.info(f"[benchmark] Creating ioscale VM: {vm_name}")
            applied = await kube_mutation(
                f"{kc} oc apply -f {template_dir}/vm.yaml -n {ns}", timeout=300
            )
            if applied.exit_code:
                return json.dumps(
                    {
                        "status": "failed",
                        "harness": "ioscale",
                        "exit_code": applied.exit_code,
                        "message": applied.stderr or applied.stdout,
                    }
                )

            for i in range(60):
                check = await _ssh.run(
                    controller,
                    f"{kc} oc get vmi {vm_name} -n {ns}"
                    f" -o jsonpath='{{.status.phase}}' 2>/dev/null",
                )
                if check.stdout.strip() == "Running":
                    break
                await _ssh.run(controller, "sleep 10")
            else:
                return json.dumps(
                    {
                        "status": "failed",
                        "harness": "ioscale",
                        "message": f"VM {vm_name} did not reach Running in 10 minutes",
                    }
                )

            vm_ip_result = await _ssh.run(
                controller,
                f"{kc} oc get vmi {vm_name} -n {ns}"
                f" -o jsonpath='{{.status.interfaces[0].ipAddress}}'",
            )
            vm_ip = vm_ip_result.stdout.strip()

            if test_type == "fio":
                fio_cfg = test_config.get("fio", {})
                config_dict = {
                    "vm": {"hosts": vm_name, "namespace": ns},
                    "storage": {
                        "devices": {vm_name: "vdc"},
                        "mount_point": "/root/tests/data",
                        "filesystem": "xfs",
                    },
                    "fio": {
                        "test_size": fio_cfg.get("test_size", "1G"),
                        "runtime": fio_cfg.get("runtime", 300),
                        "block_sizes": fio_cfg.get("block_sizes", "4k"),
                        "io_patterns": fio_cfg.get("io_patterns", "randread"),
                        "numjobs": fio_cfg.get("numjobs", 1),
                        "iodepth": fio_cfg.get("iodepth", 16),
                        "direct_io": fio_cfg.get("direct_io", 1),
                    },
                    "output": {
                        "directory": f"/root/fio-results-{run_uuid}",
                        "format": "json+",
                    },
                    "retry": {"interval": 30, "max_retries": 10},
                    "monitoring": {"task_monitor_interval": 60},
                    "migrate": {"workloads": "", "interval": 0},
                }
                config_path = f"{template_dir}/fio-config.yaml"
                if yaml_dump:
                    content = yaml_dump(config_dict, default_flow_style=False)
                else:
                    content = json.dumps(config_dict, indent=2)
                await _ssh.run(
                    controller,
                    f"cat > {config_path} << 'IOEOF'\n{content}\nIOEOF",
                )
                cmd = (
                    f"cd /opt/ioscale/io-generic && "
                    f"{kc} python3 fio-tests.py -c {config_path} --yes-i-mean-it 2>&1"
                )
            else:
                db_cfg = test_config.get("database", {})
                config_dict = {
                    "description": f"ioscale {test_type} benchmark",
                    "storage": {
                        "mount_point": "/perf1",
                        "disk_list": "/dev/vdc",
                        "persistent": False,
                    },
                    "database": {
                        "hosts": vm_name,
                        "namespace": ns,
                        "warehouse_count": db_cfg.get("warehouse_count", 50),
                        "test_duration": db_cfg.get("test_duration", 15),
                    },
                    "test": {
                        "user_count": db_cfg.get("user_count", "1 5 10"),
                        "log_level": "INFO",
                    },
                    "retry": {"interval": 30, "max_retries": 10},
                    "monitoring": {"task_monitor_interval": 60},
                    "migrate": {"user_counts": "", "interval": 0},
                }
                config_path = f"{template_dir}/{test_type}-config.yaml"
                if yaml_dump:
                    content = yaml_dump(config_dict, default_flow_style=False)
                else:
                    content = json.dumps(config_dict, indent=2)
                await _ssh.run(
                    controller,
                    f"cat > {config_path} << 'IOEOF'\n{content}\nIOEOF",
                )
                cmd = (
                    f"cd /opt/ioscale/db/{test_type} && "
                    f"{kc} python3 {test_type}.py -c {config_path} 2>&1"
                )

            if refusal := await prelaunch_policy_rejection():
                return refusal
            logger.info(f"[benchmark] Executing ioscale {test_type}: {cmd}")
            result = await _ssh.run_with_progress(
                controller,
                cmd,
                progress_callback=_benchmark_progress,
            )

            response = {
                "status": "completed" if result.exit_code == 0 else "failed",
                "exit_code": result.exit_code,
                "run_id": f"ioscale-{run_uuid}",
                "harness": "ioscale",
                "vm_name": vm_name,
                "vm_ip": vm_ip,
                "message": (
                    "Benchmark completed"
                    if result.exit_code == 0
                    else f"Benchmark failed (exit {result.exit_code})"
                ),
            }
            if result.exit_code == 0 and result.stdout:
                try:
                    response["result_summary"] = json.loads(result.stdout)
                except json.JSONDecodeError:
                    response["result_summary"] = result.stdout[:3000]
            if result.exit_code != 0:
                response.update(
                    _truncated_output_guidance(
                        result.stdout or "",
                        result.stderr or "",
                        controller=controller,
                    )
                )
            return json.dumps(response)

        if harness_name == "vstorm":
            cli_args = run_file.get("cli_args", [])
            kubeconfig = run_file.get("kubeconfig", "/root/.kube/config")

            args_str = " ".join(cli_args)
            vs_cmd = run_command or "/opt/vstorm/vstorm"
            cmd = f"KUBECONFIG={kubeconfig} {vs_cmd} {args_str} 2>&1"
            if refusal := await prelaunch_policy_rejection():
                return refusal
            logger.info(f"[benchmark] Executing vstorm: {cmd}")
            result = await _ssh.run_with_progress(
                controller,
                cmd,
                progress_callback=_benchmark_progress,
            )

            batch_id = ""
            for line in (result.stdout or "").split("\n"):
                if "batch" in line.lower():
                    import re as _re

                    m = _re.search(r"[0-9a-f]{6}", line)
                    if m:
                        batch_id = m.group(0)
                        break

            response = {
                "status": "completed" if result.exit_code == 0 else "failed",
                "exit_code": result.exit_code,
                "run_id": f"vstorm-{batch_id or run_uuid}",
                "harness": "vstorm",
                "batch_id": batch_id,
                "message": (
                    "Benchmark completed"
                    if result.exit_code == 0
                    else f"Benchmark failed (exit {result.exit_code})"
                ),
            }
            if result.exit_code == 0 and result.stdout:
                try:
                    response["result_summary"] = json.loads(result.stdout)
                except json.JSONDecodeError:
                    response["result_summary"] = result.stdout[:3000]
            if result.exit_code != 0:
                response.update(
                    _truncated_output_guidance(
                        result.stdout or "",
                        result.stderr or "",
                        controller=controller,
                    )
                )
            return json.dumps(response)

        if harness_name == "forge":
            project = run_file.get("project", "rhaiis")
            presets = run_file.get("presets", [])
            cli_args = run_file.get("cli_args", [])
            run_file.get("config_overrides", {})
            artifacts_dir = run_file.get(
                "artifacts_dir", f"/tmp/forge-artifacts-{run_uuid}"
            )
            kubeconfig = run_file.get("kubeconfig", "/root/.kube/config")

            forge_cmd = run_command or "/opt/forge/bin/run_cli"
            preset_flags = " ".join(f"--preset {p}" for p in presets)
            args_str = " ".join(cli_args)

            env_prefix = f"KUBECONFIG={kubeconfig} ARTIFACT_DIR={artifacts_dir}"

            await _ssh.run(controller, f"mkdir -p {artifacts_dir}")

            prep_cmd = f"cd /opt/forge && {env_prefix} {forge_cmd} {project} {preset_flags} prepare 2>&1"
            if refusal := await prelaunch_policy_rejection():
                return refusal
            logger.info(f"[benchmark] Forge prepare: {prep_cmd}")
            prep_result = await _ssh.run_with_progress(
                controller,
                prep_cmd,
                progress_callback=_benchmark_progress,
            )

            if prep_result.exit_code != 0:
                return json.dumps(
                    {
                        "status": "failed",
                        "exit_code": prep_result.exit_code,
                        "phase": "prepare",
                        "run_id": f"forge-{run_uuid}",
                        "harness": "forge",
                        "project": project,
                        "output": prep_result.stdout[-3000:]
                        if prep_result.stdout
                        else "",
                        "error": prep_result.stderr[-1000:]
                        if prep_result.stderr
                        else "",
                        "message": f"Forge prepare failed (exit {prep_result.exit_code})",
                    }
                )

            test_cmd = (
                f"cd /opt/forge && {env_prefix} {forge_cmd} {project} {preset_flags} test"
                f"{' ' + args_str if args_str else ''} 2>&1"
            )
            if refusal := await prelaunch_policy_rejection():
                return refusal
            logger.info(f"[benchmark] Forge test: {test_cmd}")
            result = await _ssh.run_with_progress(
                controller,
                test_cmd,
                progress_callback=_benchmark_progress,
            )

            ai_eval = "{}"
            eval_cmd = (
                f"find {artifacts_dir} -name ai_eval_payload.json"
                f" -exec cat {{}} \\; 2>/dev/null | head -1"
            )
            eval_result = await _ssh.run(controller, eval_cmd)
            if eval_result.exit_code == 0 and eval_result.stdout.strip():
                ai_eval = eval_result.stdout.strip()

            response = {
                "status": "completed" if result.exit_code == 0 else "failed",
                "exit_code": result.exit_code,
                "run_id": f"forge-{run_uuid}",
                "harness": "forge",
                "project": project,
                "artifacts_dir": artifacts_dir,
                "ai_eval_payload": ai_eval,
                "message": (
                    "Benchmark completed"
                    if result.exit_code == 0
                    else f"Benchmark failed (exit {result.exit_code})"
                ),
            }
            if result.exit_code != 0:
                response.update(
                    _truncated_output_guidance(
                        result.stdout or "",
                        result.stderr or "",
                        controller=controller,
                    )
                )
            return json.dumps(response)

        if harness_name == "clusterbuster":
            try:
                import yaml

                yaml_dump = yaml.dump
            except ImportError:
                yaml_dump = None

            job_file = run_file.get("job_file", {})
            template_dir = f"/tmp/clusterbuster-{run_uuid}"
            job_path = f"{template_dir}/job.yaml"

            await _ssh.run(controller, f"mkdir -p {template_dir}")

            if yaml_dump:
                job_content = yaml_dump(job_file, default_flow_style=False)
            else:
                job_content = json.dumps(job_file, indent=2)

            await _ssh.run(
                controller,
                f"cat > {job_path} << 'CBEOF'\n{job_content}\nCBEOF",
            )

            kubeconfig = run_file.get("kubeconfig", "/root/.kube/config")
            cb_cmd = run_command or "clusterbuster"
            cmd = f"KUBECONFIG={kubeconfig} {cb_cmd} -f {job_path} 2>&1"
            if refusal := await prelaunch_policy_rejection():
                return refusal
            logger.info(f"[benchmark] Executing clusterbuster: {cmd}")
            result = await _ssh.run_with_progress(
                controller,
                cmd,
                progress_callback=_benchmark_progress,
            )

            response = {
                "status": "completed" if result.exit_code == 0 else "failed",
                "exit_code": result.exit_code,
                "run_id": f"clusterbuster-{run_uuid}",
                "harness": "clusterbuster",
                "message": (
                    "Benchmark completed"
                    if result.exit_code == 0
                    else f"Benchmark failed (exit {result.exit_code})"
                ),
            }
            if result.exit_code == 0 and result.stdout:
                try:
                    response["result_summary"] = json.loads(result.stdout)
                except json.JSONDecodeError:
                    response["result_summary"] = result.stdout[:3000]
            if result.exit_code != 0:
                response.update(
                    _truncated_output_guidance(
                        result.stdout or "",
                        result.stderr or "",
                        controller=controller,
                    )
                )
            return json.dumps(response)

        if harness_name == "k8s-netperf":
            config = run_file.get("config", {})
            cli_flags = run_file.get("cli_flags", [])

            template_dir = f"/tmp/k8s-netperf-{run_uuid}"
            config_path = f"{template_dir}/netperf.yml"

            namespace_probe = await _ssh.run(
                controller,
                "kubectl get namespace netperf -o name",
                timeout=30,
            )
            if namespace_probe.exit_code == 0:
                return json.dumps(
                    {
                        "status": "failed",
                        "exit_code": 1,
                        "harness": "k8s-netperf",
                        "message": (
                            "Refusing to run because namespace netperf already exists; "
                            "the harness uses this namespace and cleanup would affect "
                            "resources owned by another user"
                        ),
                    }
                )
            if "notfound" not in (namespace_probe.stderr or "").lower():
                return json.dumps(
                    {
                        "status": "failed",
                        "exit_code": namespace_probe.exit_code or 1,
                        "harness": "k8s-netperf",
                        "message": (
                            "Could not verify that namespace netperf is absent; "
                            "refusing to change the cluster"
                        ),
                        "error": (namespace_probe.stderr or "")[-1000:],
                    }
                )

            cluster_nodes = await _ssh.run(
                controller,
                "kubectl get nodes -o name",
                timeout=60,
            )
            if cluster_nodes.exit_code != 0 or not (cluster_nodes.stdout or "").strip():
                return json.dumps(
                    {
                        "status": "failed",
                        "exit_code": cluster_nodes.exit_code or 1,
                        "harness": "k8s-netperf",
                        "message": "Could not verify that the cluster has any nodes",
                        "error": (cluster_nodes.stderr or "")[-1000:],
                    }
                )

            unlabeled_nodes = await _ssh.run(
                controller,
                "kubectl get nodes -l '!node-role.kubernetes.io/worker' -o name",
                timeout=60,
            )
            if unlabeled_nodes.exit_code != 0:
                return json.dumps(
                    {
                        "status": "failed",
                        "exit_code": unlabeled_nodes.exit_code,
                        "harness": "k8s-netperf",
                        "message": "Could not determine which nodes need the worker label",
                        "error": (unlabeled_nodes.stderr or "")[-1000:],
                    }
                )
            nodes_to_restore = [
                node.strip()
                for node in (unlabeled_nodes.stdout or "").splitlines()
                if node.strip()
            ]

            # v1 flat-dict YAML: k8s-netperf's Go yaml.v3 parser
            # expects {testName: Config} not {tests: [{testName: Config}]}
            tests = config.get("tests", config)
            lines = ["---"]
            if isinstance(tests, list):
                for test in tests:
                    if isinstance(test, dict):
                        for name, params in test.items():
                            lines.append(f"{name}:")
                            if isinstance(params, dict):
                                for k, v in params.items():
                                    lines.append(f"  {k}: {json.dumps(v)}")
            elif isinstance(tests, dict):
                for name, params in tests.items():
                    lines.append(f"{name}:")
                    if isinstance(params, dict):
                        for k, v in params.items():
                            lines.append(f"  {k}: {json.dumps(v)}")
            config_content = "\n".join(lines)

            created_namespace = False
            added_worker_labels: list[str] = []
            cleanup_errors: list[dict[str, Any]] = []
            response: dict[str, Any] | None = None

            cleanup_pending = (
                f"Verify namespace netperf ownership and worker labels on {nodes_to_restore} "
                f"before cleaning up cluster resources and {template_dir}."
            )
            defer_cleanup = False

            async def cleanup_k8s_netperf() -> None:
                for node in added_worker_labels:
                    unlabel_cmd = shlex.join(
                        ["kubectl", "label", node, "node-role.kubernetes.io/worker-"]
                    )
                    unlabel = await kube_mutation(unlabel_cmd)
                    if unlabel.exit_code != 0:
                        cleanup_errors.append(
                            {
                                "action": f"remove worker label from {node}",
                                "exit_code": unlabel.exit_code,
                                "error": (unlabel.stderr or "")[-500:],
                            }
                        )
                if created_namespace:
                    delete_namespace = await kube_mutation(
                        "kubectl delete namespace netperf --wait=true --ignore-not-found",
                        timeout=120,
                    )
                    if delete_namespace.exit_code != 0:
                        cleanup_errors.append(
                            {
                                "action": "delete created namespace netperf",
                                "exit_code": delete_namespace.exit_code,
                                "error": (delete_namespace.stderr or "")[-500:],
                            }
                        )
                remove_temp = await _ssh.run(
                    controller,
                    f"rm -rf {shlex.quote(template_dir)}",
                    timeout=30,
                )
                if remove_temp.exit_code != 0:
                    cleanup_errors.append(
                        {
                            "action": "remove temporary k8s-netperf directory",
                            "exit_code": remove_temp.exit_code,
                            "error": (remove_temp.stderr or "")[-500:],
                        }
                    )

            try:
                namespace_create = await kube_mutation(
                    "kubectl create namespace netperf"
                )
                if namespace_create.exit_code != 0:
                    response = {
                        "status": "failed",
                        "exit_code": namespace_create.exit_code,
                        "harness": "k8s-netperf",
                        "message": "Could not create the netperf namespace",
                        "error": (namespace_create.stderr or "")[-1000:],
                    }
                else:
                    created_namespace = True

                if response is None:
                    service_account = await kube_mutation(
                        "kubectl create serviceaccount netperf -n netperf"
                    )
                    if service_account.exit_code != 0:
                        response = {
                            "status": "failed",
                            "exit_code": service_account.exit_code,
                            "harness": "k8s-netperf",
                            "message": "Could not create the netperf service account",
                            "error": (service_account.stderr or "")[-1000:],
                        }

                if response is None:
                    for node in nodes_to_restore:
                        label_cmd = shlex.join(
                            [
                                "kubectl",
                                "label",
                                node,
                                "node-role.kubernetes.io/worker=",
                                "--overwrite",
                            ]
                        )
                        label_result = await kube_mutation(label_cmd)
                        if label_result.exit_code != 0:
                            response = {
                                "status": "failed",
                                "exit_code": label_result.exit_code,
                                "harness": "k8s-netperf",
                                "message": f"Could not add the worker label to {node}",
                                "error": (label_result.stderr or "")[-1000:],
                            }
                            break
                        added_worker_labels.append(node)

                if response is None:
                    await _ssh.run(controller, f"mkdir -p {shlex.quote(template_dir)}")
                    await _ssh.run(
                        controller,
                        f"cat > {shlex.quote(config_path)} << 'NPEOF'\n"
                        f"{config_content}\nNPEOF",
                    )

                    flags_str = shlex.join(cli_flags)
                    np_cmd = run_command or "k8s-netperf"
                    cmd = f"{np_cmd} --config {shlex.quote(config_path)} {flags_str} --json 2>&1"
                    if refusal := await prelaunch_policy_rejection():
                        return refusal
                    logger.info(f"[benchmark] Executing k8s-netperf: {cmd}")
                    result = await _ssh.run_with_progress(
                        controller,
                        cmd,
                        progress_callback=_benchmark_progress,
                    )

                    response = {
                        "status": "completed" if result.exit_code == 0 else "failed",
                        "exit_code": result.exit_code,
                        "run_id": f"k8s-netperf-{run_uuid}",
                        "harness": "k8s-netperf",
                        "message": (
                            "Benchmark completed"
                            if result.exit_code == 0
                            else f"Benchmark failed (exit {result.exit_code})"
                        ),
                    }
                    if result.exit_code == 0 and result.stdout:
                        try:
                            response["result_summary"] = json.loads(result.stdout)
                        except json.JSONDecodeError:
                            response["result_summary"] = result.stdout[:3000]
                    if result.exit_code != 0:
                        response.update(
                            _truncated_output_guidance(
                                result.stdout or "",
                                result.stderr or "",
                                controller=controller,
                            )
                        )
            except (SSHRemoteOutcomeUncertain, asyncio.CancelledError) as exc:
                if SSHRemoteOutcomeUncertain.requires_reconciliation(exc):
                    defer_cleanup = True
                    exc.add_note(cleanup_pending)
                raise
            except Exception as exc:
                logger.exception("[benchmark] k8s-netperf execution failed")
                response = {
                    "status": "failed",
                    "exit_code": -1,
                    "harness": "k8s-netperf",
                    "message": "k8s-netperf execution raised an exception",
                    "error": str(exc)[:1000],
                }
            finally:
                if not defer_cleanup:
                    await cleanup_k8s_netperf()

            if response is None:
                response = {
                    "status": "failed",
                    "exit_code": -1,
                    "harness": "k8s-netperf",
                    "message": "k8s-netperf did not produce a result",
                }
            if cleanup_errors:
                response["cleanup_errors"] = cleanup_errors
                if response.get("status") == "completed":
                    response["status"] = "failed"
                    response["message"] = (
                        "Benchmark completed, but cluster cleanup was incomplete"
                    )
            return json.dumps(response)

        # Every non-Crucible harness must reach an explicit provider-owned
        # branch above; reaching here means no generic adapter is registered.
        return json.dumps(
            {
                "status": "rejected",
                "reason_code": "generic_execution_unsupported",
                "harness": harness_name,
                "message": "No generic execution adapter is registered for this harness.",
            }
        )

    if harness_name != _CRUCIBLE_TOOL_OWNER:
        fence_ticket_id = os.environ.get("TICKET_ID", "")
        fence_ticket: dict[str, Any] | None = None
        # Legacy non-Crucible calls have no validation lifecycle. Derive the
        # fence identity from the durable request (ticket, harness, run-file)
        # so a blocked retry can identify the original intent.
        fence_operation_id = launch_operation_identity(
            ticket_id=fence_ticket_id,
            harness=harness_name,
            operation_type="benchmark-launch",
            validation_id=validation_id,
            controller=controller or "",
            run_command=run_command or "",
            run_file=run_file,
        )
        if not fence_ticket_id:
            return json.dumps(
                {
                    "status": "rejected",
                    "reason_code": "ticket_context_unavailable",
                    "message": "Benchmark launch requires a ticket.",
                }
            )
        try:
            fence_rejection, fence_ticket = await refresh_launch_policy()
        except Exception:
            logger.exception("Could not refresh the ticket before non-Crucible launch")
            fence_ticket = None
            fence_rejection = {
                "status": "rejected",
                "reason_code": "ticket_context_unavailable",
            }
        if fence_rejection is not None:
            return json.dumps(fence_rejection)
        if not isinstance(fence_ticket, dict) or not isinstance(
            fence_ticket.get("custom_fields"), dict
        ):
            return json.dumps(
                {
                    "status": "rejected",
                    "reason_code": "ticket_context_unavailable",
                    "message": (
                        "Could not verify the ticket's host bindings and "
                        "ssh_key_management policy before launch; no side "
                        "effect was attempted."
                    ),
                }
            )
        outcome: str | None = None
        try:
            async with ticket_launch_fence(
                fence_ticket,
                operation_id=fence_operation_id,
                harness=harness_name,
                ticket_id=fence_ticket_id or None,
                validation_id=validation_id or fence_operation_id,
                claim=_claim_host_bindings_launch_fence,
                release=_release_host_bindings_launch_fence,
                retain_on_error=SSHRemoteOutcomeUncertain.requires_reconciliation,
            ) as fence:
                outcome = await _run_non_crucible_branch()
        except SSHRemoteOutcomeUncertain as exc:
            return json.dumps(
                {
                    "status": "indeterminate",
                    "remote_pid": exc.pid,
                    **({"cleanup_pending": cleanup_pending} if cleanup_pending else {}),
                    "remote_run_dir": exc.run_dir,
                    "launch_fence_id": fence.launch_id,
                    "message": launch_fence_retained_note(
                        fence.ticket_id, fence.launch_id, "SSH"
                    )
                    if fence.launch_id
                    else str(exc),
                }
            )
        except HostBindingsLaunchFenceClaimRejected as exc:
            payload: dict[str, Any] = {
                "status": "rejected",
                "reason_code": "host_bindings_launch_fence_failed",
                "message": str(exc),
            }
            if exc.launch_id:
                payload["launch_fence_id"] = exc.launch_id
            return json.dumps(payload)
        except HostBindingsLaunchFenceClaimUncertain as exc:
            return json.dumps(
                {
                    "status": "rejected",
                    "reason_code": ("host_bindings_launch_fence_claim_uncertain"),
                    "launch_fence_id": exc.launch_id,
                    "message": launch_fence_claim_uncertain_message(
                        fence_ticket_id,
                        exc.launch_id,
                    ),
                }
            )
        except HostBindingsLaunchFenceReleaseRejected as exc:
            payload = json.loads(outcome) if outcome else {"status": "indeterminate"}
            payload.update(exc.details())
            return json.dumps(payload)
        except HostBindingsLaunchFenceReleaseUncertain as exc:
            if outcome is None:
                cause = exc.__cause__
                detail = (
                    f"Non-Crucible execution failed ({type(cause).__name__}: "
                    f"{cause}) and launch fence {exc.launch_id} could not be "
                    "confirmed released. Verify no other launch is running, then "
                    f"POST /api/v1/tickets/{fence_ticket_id}/host-bindings/"
                    f"launch-fence/{exc.launch_id}/reconcile-release with a "
                    "resolution and reference."
                )
                return json.dumps(
                    {
                        "status": "indeterminate",
                        "reason_code": ("host_bindings_launch_fence_release_uncertain"),
                        "launch_fence_id": exc.launch_id,
                        "launch_fence_cleanup": "unconfirmed",
                        "message": detail,
                    }
                )
            outcome = _fence_release_guidance(outcome, fence_ticket_id, exc.launch_id)
        return outcome

    ticket_id = os.environ.get("TICKET_ID", "")
    if validation_id and operation_guard is None:
        intent_key, intent_hash, immutable_intent = _benchmark_intent_identity(
            ticket_id,
            validation_id,
            record,
            controller,
            harness_name,
            run_command or "crucible run",
        )
        if rejection_payload := await prelaunch_policy_rejection():
            return rejection_payload
        operation_guard = _validation_operation(
            intent_key, intent_hash, validation_id, record
        )
        operation_record, acquisition = await operation_guard.acquire()
        if acquisition == "attempt_in_progress":
            await operation_guard.close()
            return _attempt_in_progress(
                operation_record.get("operation_key") or intent_key
            )
        if acquisition == "terminal":
            cached = operation_record.get("result_descriptor") or {}
            duplicate_result = (
                cached.get("benchmark_result")
                or cached.get("result")
                or {
                    "status": operation_record.get("terminal_outcome", "success"),
                    "operation_id": intent_key,
                    "existing_operation": True,
                }
            )
            if isinstance(duplicate_result, dict):
                duplicate_result = _cached_execution(
                    ticket_id, duplicate_result, intent_key
                )
            _emit_context_audit_event(
                ticket_id,
                agent_name="benchmark-agent",
                phase="duplicate",
                benchmark=str(run_file.get("benchmark", "")),
                operation=intent_key,
                namespace="benchmark-execution",
                result={"status": "existing_operation"},
            )
            await operation_guard.close()
            return json.dumps(duplicate_result)
        if acquisition != "acquired":
            await operation_guard.close()
            if acquisition == "unavailable":
                return json.dumps(
                    {
                        "status": "rejected",
                        "reason_code": "operation_registry_unavailable",
                        "message": "Benchmark operation registry unavailable; launch was not attempted",
                    }
                )
            return json.dumps(
                {
                    "status": "existing_operation",
                    "operation_id": intent_key,
                    "operation": operation_record,
                }
            )
        operation_owned = True
        await operation_guard.start_renewal(operation_record)
        try:
            await operation_guard.transition(
                "prepared", operation_record, descriptor={"intent": immutable_intent}
            )
        except Exception:
            await operation_guard.terminalize(
                operation_record,
                "indeterminate",
                {"outcome": "indeterminate", "prepare_persist_failed": True},
            )
            await operation_guard.close()
            return json.dumps(
                {
                    "status": "indeterminate",
                    "operation_id": intent_key,
                    "message": "Execution intent preparation could not be persisted",
                }
            )

    idempotency_key = str(record.get("crucible_idempotency_key"))
    scoped_intent = execution.get("execution_intent_id")
    if scoped_intent == (record.get("execution_intent_id") or validation_id):
        scoped_intent = None
    if scoped_intent:
        idempotency_key = f"{idempotency_key}:{scoped_intent}"
    launch_attempted = False
    start_response_received = False
    fence_claim_in_flight = False
    launch_fence_id: str | None = None
    launch_fence_ticket_id = ""
    fence_handle: Any | None = None
    fence_release_unconfirmed = False
    mcp_job_id: str | None = None

    observed_run_path: str | None = None
    key_evidence = {
        "run_key_generation": "unknown",
        "run_key_files": "unknown",
        "controller_authorized_keys_entry": "unknown",
        "authorization_added": "unknown",
        "authorization_cleanup": "unknown",
    }

    async def observe_keys() -> None:
        files, entry = await observe_crucible_run_keys(
            _ssh, controller, observed_run_path
        )
        if files == "present":
            key_evidence["run_key_generation"] = "observed"
        key_evidence["run_key_files"] = files
        key_evidence["controller_authorized_keys_entry"] = entry
        if entry == "present":
            key_evidence["authorization_added"] = "observed"
            key_evidence["authorization_cleanup"] = "entry_present"
        elif (
            entry == "unknown"
            and key_evidence["authorization_cleanup"] == "entry_present"
        ):
            key_evidence["authorization_cleanup"] = "unknown"
        elif entry == "absent" and key_evidence["authorization_added"] == "observed":
            key_evidence["authorization_cleanup"] = "removed"
        elif entry == "absent" and key_evidence["authorization_cleanup"] == "attempted":
            key_evidence["authorization_cleanup"] = "removal_attempted_entry_absent"

    async def record_key_evidence() -> dict[str, Any]:
        await observe_keys()
        result = {"harness_ssh_key_lifecycle": key_evidence}
        if ticket_id:
            try:
                await _add_execution_note(
                    ticket_id,
                    f"Crucible SSH key lifecycle for validation {_redact_ticket_text(validation_id or '')} "
                    f"(job {_redact_ticket_text(mcp_job_id or 'unconfirmed')}): {json.dumps(key_evidence)}",
                )
            except Exception:
                logger.warning("Could not append Crucible SSH key lifecycle comment")
                result["key_evidence_comment"] = "failed"
        return result

    async def release_launch_fence() -> bool:
        """Release through the shared manager's shielded, idempotent path."""
        nonlocal launch_fence_id, fence_release_unconfirmed
        if fence_handle is None:
            launch_fence_id = None
            return True
        released = await fence_handle.release()
        fence_release_unconfirmed = fence_handle.release_unconfirmed
        if released:
            launch_fence_id = None
        return released

    async def reject_if_no_key_capability_lost() -> str | None:
        """Re-probe the controller immediately before each start_run."""
        if not require_no_keys:
            return None
        capability_rejection = await _crucible_no_key_capability_rejection()
        if capability_rejection is None:
            return None
        if not await release_launch_fence():
            return await finish_execution(
                {
                    "status": "indeterminate",
                    "validation_id": validation_id,
                    "launch_fence_id": launch_fence_id,
                    "reason_code": ("host_bindings_launch_fence_release_uncertain"),
                    "message": (
                        "The controller lost its verified no-key launch "
                        "capability, so start_run was not called, but launch "
                        f"fence {launch_fence_id} could not be confirmed "
                        "released. Verify no run was started, then POST "
                        f"/api/v1/tickets/{launch_fence_ticket_id}/"
                        "host-bindings/launch-fence/"
                        f"{launch_fence_id}/reconcile-release with "
                        "resolution=launch_not_started and a "
                        "resolution_reference."
                    ),
                },
                "indeterminate",
            )
        return await finish_execution(capability_rejection, "fail")

    async def start_crucible_run(plan_handle_value: str) -> str:
        nonlocal launch_attempted, start_response_received
        launch_attempted = True
        try:
            raw = await _crucible_mcp.call_tool(
                "start_run",
                {
                    "idempotency_key": idempotency_key,
                    "document": run_file,
                    "plan_handle": plan_handle_value,
                    **({"ssh_key_management": "no_changes"} if require_no_keys else {}),
                },
            )
        except MCPToolCallError as exc:
            if (
                _is_expired_plan_handle(exc)
                or getattr(exc, "retry_classification", None) != "ambiguous_after_send"
            ):
                launch_attempted = False
            raise
        launch_attempted = False
        start_response_received = True
        return raw

    def decode_mcp_result(raw: str) -> dict[str, Any]:
        try:
            decoded = json.loads(raw)
        except (TypeError, json.JSONDecodeError) as exc:
            raise ValueError("Crucible MCP returned an invalid response") from exc
        if not isinstance(decoded, dict):
            raise ValueError("Crucible MCP returned an invalid response")
        return decoded

    async def finish_execution(
        response: dict[str, Any],
        outcome: str,
        *,
        reconcile: bool = False,
    ) -> str:
        if launch_attempted or start_response_received:
            response.update(await record_key_evidence())
        if approval_request_id:
            response["approval_request_id"] = approval_request_id
            response["execution_intent_id"] = execution.get("execution_intent_id")
            if approval.get("attempt_no"):
                response["attempt_no"] = approval["attempt_no"]
                response["previous_execution_intent_id"] = approval.get(
                    "previous_execution_intent_id"
                )
        if fence_handle and fence_handle.retained and launch_fence_id:
            response["launch_fence_id"] = launch_fence_id
            response["message"] = (
                str(response.get("message") or "")
                + " "
                + launch_fence_retained_note(
                    launch_fence_ticket_id, launch_fence_id, "Crucible"
                )
            ).strip()
        if fence_handle and fence_handle.release_rejection:
            response.update(fence_handle.release_rejection.details())
            reconcile = True
        elif fence_release_unconfirmed and launch_fence_id:
            response.setdefault("launch_fence_id", launch_fence_id)
            response["launch_fence_cleanup"] = "unconfirmed"
            response["message"] = (
                str(response.get("message") or "Benchmark execution finished.")
                + " The Crucible job identity is recorded, but release of the "
                f"host-registry fence {launch_fence_id} is unconfirmed. Verify "
                "the run outcome, then POST "
                f"/api/v1/tickets/{launch_fence_ticket_id}/host-bindings/"
                f"launch-fence/{launch_fence_id}/reconcile-release with "
                "resolution=launch_confirmed and the run ID as "
                "resolution_reference."
            )
            reconcile = True
        if operation_guard and operation_owned:
            assert operation_record is not None
            try:
                persisted_result, response = _prepare_operation_result(
                    ticket_id, response
                )
            except Exception:
                logger.exception("Could not persist benchmark result payload")
                await operation_guard.terminalize(
                    operation_record,
                    "indeterminate",
                    {"outcome": "result_payload_unavailable"},
                )
                await operation_guard.close()
                if reconcile:
                    await pause_for_reconciliation(
                        "benchmark result could not be stored"
                    )
                return json.dumps(
                    {
                        "status": "indeterminate",
                        "operation_id": intent_key,
                        "reason_code": "result_payload_unavailable",
                    }
                )
            terminal_ok = await operation_guard.terminalize(
                operation_record, outcome, {"benchmark_result": persisted_result}
            )
            await operation_guard.close()
            response["operation_id"] = intent_key
            if not terminal_ok:
                response["status"] = "indeterminate"
                response["message"] = (
                    "Operation result could not be durably recorded; "
                    "reconciliation required"
                )
        if reconcile:
            await pause_for_reconciliation(
                response.get("message", "execution is ambiguous")
            )
        return json.dumps(response)

    try:
        if harness_name == "crucible":
            registry_rejection, current_ticket = await refresh_launch_policy()
            if registry_rejection is not None:
                return await finish_execution(registry_rejection, "fail")
            if current_ticket is not None:
                _ticket = current_ticket
        if operation_guard and operation_owned:
            assert operation_record is not None
            try:
                await operation_guard.transition(
                    "side-effect-started", operation_record
                )
            except Exception:
                await operation_guard.terminalize(
                    operation_record, "indeterminate", {"outcome": "indeterminate"}
                )
                await operation_guard.close()
                await pause_for_reconciliation("launch boundary persistence failed")
                return json.dumps(
                    {
                        "status": "indeterminate",
                        "operation_id": intent_key,
                        "reason_code": "launch_boundary_persistence_failed",
                    }
                )

        persisted_plan_handle = (
            (operation_record or {}).get("external_ids") or {}
        ).get("crucible_plan_handle")
        if isinstance(persisted_plan_handle, str) and persisted_plan_handle:
            plan_handle = persisted_plan_handle
        else:
            try:
                raw_plan = await _crucible_mcp.call_tool(
                    "prepare_run",
                    {"document": run_file, "persist": True},
                )
                plan = decode_mcp_result(raw_plan)
                plan_validation = plan.get("validation")
                plan_handle = plan.get("plan_handle")
            except MCPToolCallError as exc:
                if not _is_run_document_too_large(exc):
                    raise
                return await finish_execution(
                    {
                        "status": "failed",
                        "validation_id": validation_id,
                        "execution_transport": "crucible_mcp",
                        "mcp_contract_version": "3",
                        "reason_code": "run_document_too_large",
                        "message": (
                            "The exact validated run document exceeds the "
                            "controller's inline MCP document limit."
                        ),
                    },
                    "fail",
                )
            if (
                not isinstance(plan_validation, dict)
                or plan_validation.get("valid") is not True
                or not isinstance(plan_handle, str)
                or not plan_handle
            ):
                return await finish_execution(
                    {
                        "status": "failed",
                        "harness": "crucible",
                        "validation_id": validation_id,
                        "reason_code": "invalid_run_document",
                        "message": (
                            "The validated run document was rejected during "
                            "MCP planning."
                        ),
                    },
                    "fail",
                )

            if operation_guard and operation_owned:
                assert operation_record is not None
                try:
                    operation_record = await operation_guard.transition(
                        "external-id",
                        operation_record,
                        external_ids={
                            **(operation_record.get("external_ids") or {}),
                            "crucible_plan_handle": plan_handle,
                            "crucible_idempotency_key": idempotency_key,
                        },
                    )
                except Exception:
                    await operation_guard.terminalize(
                        operation_record,
                        "indeterminate",
                        {
                            "outcome": "indeterminate",
                            "external_id_persist_failed": True,
                            "known_external_ids": {
                                "crucible_plan_handle": plan_handle,
                                "crucible_idempotency_key": idempotency_key,
                            },
                        },
                    )
                    await operation_guard.close()
                    await pause_for_reconciliation(
                        "MCP plan identity could not be persisted"
                    )
                    return json.dumps(
                        {
                            "status": "indeterminate",
                            "operation_id": intent_key,
                            "reason_code": "external_id_persistence_failed",
                        }
                    )

        # The shared launch-fence manager owns the whole start boundary:
        # claim, final policy refresh, live capability probe, start_run,
        # response decode, and durable job-id persistence. It releases only
        # once the job identity is durable, and stays held when a launch may
        # have happened but cannot be confirmed.
        #
        # A ticket object also establishes ticket scope. Missing TICKET_ID is
        # rejected before this point, so it cannot silently skip the fence.
        launch_fence_ticket_id = str(
            (_ticket or {}).get("id")
            or active_check.get("id")
            or os.environ.get("TICKET_ID", "")
        )
        boundary_completed = False

        async def run_crucible_start_boundary() -> str | None:
            """Run the fenced start boundary; return a final payload if any."""
            global _ticket

            nonlocal plan_handle, mcp_job_id, boundary_completed
            nonlocal launch_attempted, start_response_received
            nonlocal operation_record

            rejection, current_ticket = await refresh_launch_policy()
            if rejection is not None:
                if not await release_launch_fence():
                    return await finish_execution(
                        {
                            "status": "indeterminate",
                            "validation_id": validation_id,
                            "launch_fence_id": launch_fence_id,
                            "reason_code": (
                                "host_bindings_launch_fence_release_uncertain"
                            ),
                            "message": (
                                "A newly observed launch restriction stopped the "
                                "start, but the launch fence could not be confirmed "
                                "released. Verify no run was started, then POST "
                                f"/api/v1/tickets/{launch_fence_ticket_id}/"
                                "host-bindings/launch-fence/"
                                f"{launch_fence_id}/reconcile-release with "
                                "resolution=launch_not_started and a "
                                "resolution_reference."
                            ),
                        },
                        "indeterminate",
                    )
                return await finish_execution(rejection, "fail")
            if current_ticket is not None:
                _ticket = current_ticket

            if capability_rejection := await reject_if_no_key_capability_lost():
                return capability_rejection

            try:
                raw_start = await start_crucible_run(plan_handle)
            except MCPToolCallError as exc:
                if not _is_expired_plan_handle(exc):
                    raise
                # The controller definitively rejected the first start as
                # expired, so the fence still protects a not-yet-happened
                # launch while the plan is re-prepared and started again.
                launch_attempted = False
                try:
                    rejection, _ = await refresh_launch_policy()
                    if rejection:
                        if not await release_launch_fence():
                            return await finish_execution(
                                {
                                    "status": "indeterminate",
                                    "validation_id": validation_id,
                                    "launch_fence_id": launch_fence_id,
                                    "reason_code": (
                                        "host_bindings_launch_fence_release_uncertain"
                                    ),
                                    "message": (
                                        "The first start attempt was definitively "
                                        "rejected as expired, but the launch fence "
                                        "could not be confirmed released. Verify no "
                                        "run was started, then POST "
                                        f"/api/v1/tickets/{launch_fence_ticket_id}/"
                                        "host-bindings/launch-fence/"
                                        f"{launch_fence_id}/reconcile-release with "
                                        "resolution=launch_not_started and a "
                                        "resolution_reference."
                                    ),
                                },
                                "indeterminate",
                            )
                        return await finish_execution(rejection, "fail")
                    raw_plan = await _crucible_mcp.call_tool(
                        "prepare_run",
                        {"document": run_file, "persist": True},
                    )
                    plan = decode_mcp_result(raw_plan)
                    plan_validation = plan.get("validation")
                    retry_handle = plan.get("plan_handle")
                    if (
                        not isinstance(plan_validation, dict)
                        or plan_validation.get("valid") is not True
                        or not isinstance(retry_handle, str)
                        or not retry_handle
                    ):
                        raise ValueError(
                            "Crucible could not prepare the expired plan retry"
                        )
                    if operation_guard and operation_owned:
                        assert operation_record is not None
                        operation_record = await operation_guard.transition(
                            "external-id",
                            operation_record,
                            external_ids={
                                **(operation_record.get("external_ids") or {}),
                                "crucible_plan_handle": retry_handle,
                                "crucible_idempotency_key": idempotency_key,
                            },
                        )
                    plan_handle = retry_handle
                    registry_rejection, current_ticket = await refresh_launch_policy()
                    if registry_rejection is not None:
                        if not await release_launch_fence():
                            message = (
                                "The first start attempt was definitively "
                                "rejected as expired, but the launch fence could "
                                "not be confirmed released. Verify no run was "
                                "started, then POST "
                                f"/api/v1/tickets/{launch_fence_ticket_id}/"
                                "host-bindings/launch-fence/"
                                f"{launch_fence_id}/reconcile-release with "
                                "resolution=launch_not_started and a "
                                "resolution_reference."
                            )
                            return await finish_execution(
                                {
                                    "status": "indeterminate",
                                    "validation_id": validation_id,
                                    "launch_fence_id": launch_fence_id,
                                    "reason_code": (
                                        "host_bindings_launch_fence_release_uncertain"
                                    ),
                                    "message": message,
                                },
                                "indeterminate",
                            )
                        return await finish_execution(registry_rejection, "fail")
                    if current_ticket is not None:
                        _ticket = current_ticket
                    if capability_rejection := (
                        await reject_if_no_key_capability_lost()
                    ):
                        return capability_rejection
                    raw_start = await start_crucible_run(plan_handle)
                except BaseException:
                    # The shared manager releases (no start could have
                    # happened) or retains (the retry start is ambiguous).
                    raise
            start_result = decode_mcp_result(raw_start)
            job = start_result.get("job")
            mcp_job_id = job.get("mcp_job_id") if isinstance(job, dict) else ""
            if not isinstance(mcp_job_id, str) or not mcp_job_id.strip():
                if fence_handle:
                    fence_handle.retained = True
                message = "MCP start succeeded but did not return a job identity."
                return await finish_execution(
                    {
                        "status": "indeterminate",
                        "harness": "crucible",
                        "validation_id": validation_id,
                        "crucible_idempotency_key": idempotency_key,
                        "launch_fence_id": launch_fence_id,
                        "reason_code": "mcp_job_id_missing",
                        "message": message,
                    },
                    "indeterminate",
                    reconcile=True,
                )

            external_ids = {
                **((operation_record or {}).get("external_ids") or {}),
                "crucible_mcp_job_id": mcp_job_id,
                "crucible_idempotency_key": idempotency_key,
                **(
                    {"host_bindings_launch_fence_id": launch_fence_id}
                    if launch_fence_id
                    else {}
                ),
            }

            if operation_guard and operation_owned:
                assert operation_record is not None
                try:
                    operation_record = await operation_guard.transition(
                        "external-id", operation_record, external_ids=external_ids
                    )
                except Exception:
                    if fence_handle:
                        fence_handle.retained = True
                    await operation_guard.terminalize(
                        operation_record,
                        "indeterminate",
                        {
                            "outcome": "indeterminate",
                            "external_id_persist_failed": True,
                            "known_external_ids": external_ids,
                        },
                    )
                    await operation_guard.close()
                    await pause_for_reconciliation(
                        "MCP job identity could not be persisted"
                    )
                    return json.dumps(
                        {
                            **await record_key_evidence(),
                            "status": "indeterminate",
                            "operation_id": intent_key,
                            "crucible_mcp_job_id": mcp_job_id,
                            "launch_fence_id": launch_fence_id,
                            "reason_code": "external_id_persistence_failed",
                            "message": launch_fence_retained_note(
                                launch_fence_ticket_id, launch_fence_id, "Crucible"
                            )
                            if launch_fence_id
                            else "Reconcile the recorded job ID.",
                        }
                    )
            boundary_completed = True
            return None

        if harness_name == "crucible":
            if not launch_fence_ticket_id:
                # No ticket scope: nothing to fence, but the start
                # boundary and its persistence still run.
                final_payload = await run_crucible_start_boundary()
                if final_payload is not None:
                    return final_payload
            else:
                fence_operation_id = _crucible_launch_operation_id(
                    ticket_id=launch_fence_ticket_id,
                    record=record,
                    validation_id=validation_id,
                    scoped_intent=scoped_intent,
                )
                launch_fence_id = _host_bindings_launch_fence_id(
                    launch_fence_ticket_id, fence_operation_id
                )
                if operation_guard and operation_owned:
                    assert operation_record is not None
                    # Record the fence identity before the claim so a cancellation
                    # or crash during the claim is still reconcilable.
                    operation_record = await operation_guard.transition(
                        "external-id",
                        operation_record,
                        external_ids={
                            **(operation_record.get("external_ids") or {}),
                            "host_bindings_launch_fence_id": launch_fence_id,
                        },
                    )
                final_payload: str | None = None
                fence_claim_in_flight = True
                try:
                    async with ticket_launch_fence(
                        _ticket or {},
                        operation_id=fence_operation_id,
                        harness="crucible",
                        ticket_id=launch_fence_ticket_id,
                        validation_id=validation_id,
                        claim=_claim_host_bindings_launch_fence,
                        release=_release_host_bindings_launch_fence,
                        retain_on_error=lambda _exc: (
                            launch_attempted or start_response_received
                        ),
                    ) as fence_handle:
                        fence_claim_in_flight = False
                        final_payload = await run_crucible_start_boundary()
                except HostBindingsLaunchFenceClaimRejected as exc:
                    return await finish_execution(
                        {
                            "status": "rejected",
                            "validation_id": validation_id,
                            "launch_fence_id": exc.launch_id,
                            "reason_code": "host_bindings_launch_fence_failed",
                            "message": str(exc),
                        },
                        "fail",
                    )
                except HostBindingsLaunchFenceClaimUncertain as exc:
                    message = launch_fence_claim_uncertain_message(
                        launch_fence_ticket_id, exc.launch_id
                    )
                    await pause_for_reconciliation(message)
                    return await finish_execution(
                        {
                            "status": "indeterminate",
                            "validation_id": validation_id,
                            "launch_fence_id": exc.launch_id,
                            "reason_code": "host_bindings_launch_fence_claim_uncertain",
                            "message": message,
                        },
                        "indeterminate",
                    )
                except HostBindingsLaunchFenceReleaseRejected as exc:
                    if not boundary_completed:
                        return await finish_execution(
                            {"status": "indeterminate", **exc.details()},
                            "indeterminate",
                            reconcile=True,
                        )
                    # Keep monitoring the job whose ID is already durable.
                except HostBindingsLaunchFenceReleaseUncertain as exc:
                    fence_release_unconfirmed = True
                    launch_fence_id = exc.launch_id
                    if boundary_completed:
                        # The job identity is durable and the start outcome is
                        # known, so keep monitoring; finish_execution attaches the
                        # fence-release reconcile guidance to the final result.
                        pass
                    elif launch_attempted or start_response_received:
                        # The start outcome is known but its fence release is not;
                        # report the job and reconcile guidance.
                        return await finish_execution(
                            {
                                "status": "indeterminate",
                                "harness": "crucible",
                                "validation_id": validation_id,
                                "crucible_idempotency_key": idempotency_key,
                                "crucible_mcp_job_id": mcp_job_id,
                                "launch_fence_id": exc.launch_id,
                                "reason_code": str(exc),
                                "message": (
                                    "The MCP run response was decoded but launch "
                                    f"fence {exc.launch_id} could not be confirmed "
                                    "released. Verify the run outcome, then POST "
                                    f"/api/v1/tickets/{launch_fence_ticket_id}/"
                                    "host-bindings/launch-fence/"
                                    f"{exc.launch_id}/reconcile-release with "
                                    "resolution=launch_confirmed and the run ID as "
                                    "resolution_reference."
                                ),
                            },
                            "indeterminate",
                            reconcile=True,
                        )
                    else:
                        return await finish_execution(
                            {
                                "status": "indeterminate",
                                "validation_id": validation_id,
                                "launch_fence_id": exc.launch_id,
                                "reason_code": (
                                    "host_bindings_launch_fence_release_uncertain"
                                ),
                                "message": (
                                    "The start was stopped before launch, but launch "
                                    f"fence {exc.launch_id} could not be confirmed "
                                    "released. Verify no run was started, then POST "
                                    f"/api/v1/tickets/{launch_fence_ticket_id}/"
                                    "host-bindings/launch-fence/"
                                    f"{exc.launch_id}/reconcile-release with "
                                    "resolution=launch_not_started and a "
                                    "resolution_reference."
                                ),
                            },
                            "indeterminate",
                        )
                finally:
                    if fence_handle is not None:
                        fence_release_unconfirmed = fence_handle.release_unconfirmed
                        if not fence_handle.held:
                            launch_fence_id = None
                if final_payload is not None:
                    return final_payload

        response: dict[str, Any] = {
            "status": "running",
            "validation_id": validation_id,
            "execution_transport": "crucible_mcp",
            "mcp_contract_version": "3",
            "crucible_mcp_job_id": mcp_job_id,
            "crucible_idempotency_key": idempotency_key,
            "harness": "crucible",
        }
        log_offset = 0
        poll_count = 0
        readiness_deadline: float | None = None

        async def fetch_logs() -> str:
            nonlocal log_offset
            raw_logs = await _crucible_mcp.call_tool(
                "get_run_logs",
                {
                    "mcp_job_id": mcp_job_id,
                    "offset": log_offset,
                    "limit": 65_536,
                },
            )
            logs = decode_mcp_result(raw_logs)
            text = logs.get("text")
            next_offset = logs.get("next_offset")
            if isinstance(next_offset, int):
                log_offset = next_offset
            if not isinstance(text, str):
                return ""
            if (
                "Adding run SSH key as an authorized key" in text
                and key_evidence["authorization_added"] == "unknown"
            ):
                key_evidence["authorization_added"] = "attempted"
            if "Removing run SSH key as an authorized key" in text:
                key_evidence["authorization_cleanup"] = "attempted"
            return _redact_ticket_text(text)

        async def persist_status_identifiers(current_status: dict[str, Any]) -> bool:
            nonlocal operation_record
            values = {
                key: current_status.get(key)
                for key in ("cdm_run_id", "rickshaw_run_id", "run_directory")
            }
            if not any(isinstance(value, str) and value for value in values.values()):
                return True

            cdm_run_id = values["cdm_run_id"]
            rickshaw_run_id = values["rickshaw_run_id"]
            run_path = values["run_directory"]
            if isinstance(cdm_run_id, str) and cdm_run_id:
                response["run_id"] = cdm_run_id
                response["cdm_run_id"] = cdm_run_id
            if isinstance(rickshaw_run_id, str) and rickshaw_run_id:
                response["rickshaw_run_id"] = rickshaw_run_id
            if isinstance(run_path, str) and run_path:
                response["run_path"] = run_path

            if not (operation_guard and operation_owned):
                return True
            assert operation_record is not None
            status_external_ids = {
                **(operation_record.get("external_ids") or {}),
                "crucible_mcp_job_id": mcp_job_id,
                "crucible_idempotency_key": idempotency_key,
            }
            if isinstance(cdm_run_id, str) and cdm_run_id:
                status_external_ids["cdm_run_id"] = cdm_run_id
                status_external_ids["run_id"] = cdm_run_id
            if isinstance(rickshaw_run_id, str) and rickshaw_run_id:
                status_external_ids["rickshaw_run_id"] = rickshaw_run_id
            if isinstance(run_path, str) and run_path:
                status_external_ids["run_path"] = run_path

            existing_external_ids = operation_record.get("external_ids") or {}
            if all(
                existing_external_ids.get(key) == value
                for key, value in status_external_ids.items()
            ):
                return True

            try:
                operation_record = await operation_guard.transition(
                    "external-id",
                    operation_record,
                    external_ids=status_external_ids,
                )
            except Exception:
                await operation_guard.terminalize(
                    operation_record,
                    "indeterminate",
                    {
                        "outcome": "indeterminate",
                        "external_id_persistence_failed": True,
                        "known_external_ids": status_external_ids,
                    },
                )
                await operation_guard.close()
                await pause_for_reconciliation(
                    "Crucible run identifiers could not be persisted"
                )
                response.update(
                    {
                        "status": "indeterminate",
                        "reason_code": "external_id_persistence_failed",
                        "message": (
                            "The run identifiers returned by get_run_status "
                            "could not be persisted."
                        ),
                    }
                )
                return False
            return True

        while True:
            if launch_fence_id and fence_release_unconfirmed:
                try:
                    await release_launch_fence()
                except HostBindingsLaunchFenceReleaseRejected:
                    fence_release_unconfirmed = False
            raw_status = await _crucible_mcp.call_tool(
                "get_run_status", {"mcp_job_id": mcp_job_id}
            )
            status = decode_mcp_result(raw_status)
            state = str(status.get("state", ""))
            result_status = str(status.get("result_status", ""))
            first_path = not observed_run_path and isinstance(
                status.get("run_directory"), str
            )
            if first_path:
                observed_run_path = status["run_directory"]
            if not await persist_status_identifiers(status):
                response.update(await record_key_evidence())
                return json.dumps(response)

            if state in {
                "queued",
                "starting",
                "running",
                "postprocessing",
                "indexing",
            }:
                if (
                    observed_run_path
                    and (first_path or poll_count % 5 == 0)
                    and key_evidence["authorization_added"] != "observed"
                ):
                    await observe_keys()
                poll_count += 1
                if poll_count % 5 == 1:
                    try:
                        logs = await fetch_logs()
                        if logs:
                            await _benchmark_progress(logs[-2000:], poll_count * 2)
                    except Exception:
                        logger.debug("Crucible progress logs were unavailable")
                await asyncio.sleep(2)
                continue

            if state in {"recovery_required", "unknown_after_crash"}:
                response.update(
                    {
                        "status": "indeterminate",
                        "reason_code": state,
                        "message": (
                            "Crucible reported a recovery-required state; "
                            "the run was not relaunched."
                        ),
                    }
                )
                try:
                    response["run_log"] = (await fetch_logs())[-50_000:]
                except Exception:
                    response["log_status"] = "unavailable"
                return await finish_execution(response, "indeterminate", reconcile=True)

            if state == "failed":
                response.update(
                    {
                        "status": "failed",
                        "reason_code": status.get("error_category", "crucible_failed"),
                        "exit_code": status.get("exit_code"),
                        "message": (
                            _redact_ticket_text(str(status.get("error_message") or ""))
                            or "Crucible reported a failed run."
                        ),
                    }
                )
                try:
                    response["run_log"] = (await fetch_logs())[-50_000:]
                except Exception:
                    response["log_status"] = "unavailable"
                # #1359: harness-declared endpoint probes turn "client
                # could not connect" into "port 20000 was held by PID X".
                try:
                    response.update(await _endpoint_failure_diagnostics(run_file))
                except Exception:
                    logger.exception("endpoint failure diagnostics failed")
                return await finish_execution(response, "fail")

            if state != "completed":
                response.update(
                    {
                        "status": "indeterminate",
                        "reason_code": "unknown_run_state",
                        "message": f"Crucible returned unknown run state {state!r}.",
                    }
                )
                return await finish_execution(response, "indeterminate", reconcile=True)

            if result_status in {"pending", "not_available"}:
                if readiness_deadline is None:
                    readiness_deadline = (
                        asyncio.get_running_loop().time()
                        + _crucible_mcp.settings.result_readiness_timeout_seconds
                    )
                if asyncio.get_running_loop().time() < readiness_deadline:
                    await asyncio.sleep(2)
                    continue
                response.update(
                    {
                        "status": "indeterminate",
                        "reason_code": "result_readiness_timeout",
                        "message": (
                            "Crucible completed the run but results remained "
                            "pending beyond the configured readiness timeout."
                        ),
                    }
                )
                return await finish_execution(response, "indeterminate", reconcile=True)

            if observed_run_path and key_evidence["authorization_added"] != "observed":
                try:
                    await fetch_logs()
                except Exception:
                    logger.debug(
                        "Crucible terminal SSH lifecycle logs were unavailable"
                    )

            if result_status in {"partial", "unavailable"}:
                response.update(
                    {
                        "status": result_status,
                        "reason_code": f"result_{result_status}",
                        "message": f"Crucible reported {result_status} results.",
                        "indexed_query_status": status.get("indexed_query_status"),
                    }
                )
                return await finish_execution(response, "fail")

            if result_status != "available":
                response.update(
                    {
                        "status": "indeterminate",
                        "reason_code": "unknown_result_status",
                        "message": (
                            f"Crucible returned unknown result status {result_status!r}."
                        ),
                    }
                )
                return await finish_execution(response, "indeterminate", reconcile=True)

            raw_summary = await _crucible_mcp.call_tool(
                "get_run_summary", {"mcp_job_id": mcp_job_id}
            )
            summary_result = decode_mcp_result(raw_summary)
            summary = summary_result.get("summary")
            if not isinstance(summary, dict):
                return await finish_execution(
                    {
                        **response,
                        "status": "failed",
                        "reason_code": "result_summary_invalid",
                        "message": "Crucible returned an invalid result summary.",
                    },
                    "fail",
                )
            response.update(
                {
                    "status": "completed",
                    "result_summary": summary,
                    "indexed_query_status": status.get("indexed_query_status"),
                    "message": "Benchmark completed",
                }
            )
            return await finish_execution(response, "complete")
    except Exception:
        logger.warning("[benchmark] Crucible MCP execution failed", exc_info=True)
        if launch_attempted or start_response_received:
            return await finish_execution(
                {
                    "status": "indeterminate",
                    "validation_id": validation_id,
                    "execution_transport": "crucible_mcp",
                    "mcp_contract_version": "3",
                    "crucible_idempotency_key": idempotency_key,
                    "crucible_mcp_job_id": mcp_job_id,
                    "launch_fence_id": launch_fence_id,
                    "reason_code": "mcp_execution_outcome_unknown",
                    "message": (
                        "The MCP run launch or polling outcome is ambiguous. "
                        "Use the recorded idempotency key and known job ID to "
                        "reconcile; do not launch a second run."
                    ),
                },
                "indeterminate",
                reconcile=True,
            )
        # A fence still held at this point was retained deliberately (an
        # indeterminate launch or an unconfirmed release); the manager already
        # released or reported it, so do not release it here.
        return await finish_execution(
            {
                "status": "failed",
                "validation_id": validation_id,
                "execution_transport": "crucible_mcp",
                "mcp_contract_version": "3",
                "reason_code": "mcp_execution_failed",
                "message": "The Crucible MCP execution request failed before launch.",
            },
            "fail",
        )

    except asyncio.CancelledError:
        if launch_attempted or start_response_received:
            await asyncio.shield(record_key_evidence())
        cancellation_uncertain = (
            fence_claim_in_flight or launch_attempted or start_response_received
        )
        if (
            launch_fence_id
            and not fence_claim_in_flight
            and not launch_attempted
            and not (fence_handle and fence_handle.retained)
            and (
                not start_response_received
                or (boundary_completed and fence_release_unconfirmed)
            )
        ):
            try:
                await asyncio.shield(release_launch_fence())
            except BaseException:
                fence_release_unconfirmed = True
                cancellation_uncertain = True
        if operation_guard and operation_owned:
            try:
                cancellation_outcome = (
                    "indeterminate"
                    if cancellation_uncertain or fence_release_unconfirmed
                    else "fail"
                )
                await operation_guard.terminalize(
                    operation_record,
                    cancellation_outcome,
                    {
                        "outcome": cancellation_outcome,
                        "reason_code": (
                            "ticket_cancelled_with_launch_outcome_unknown"
                            if cancellation_uncertain
                            else "ticket_cancelled_before_launch"
                        ),
                        "polling_stopped": True,
                        "crucible_stopped": False,
                        "known_external_ids": {
                            **(
                                {"crucible_mcp_job_id": mcp_job_id}
                                if isinstance(mcp_job_id, str) and mcp_job_id
                                else {}
                            ),
                            **(
                                {"host_bindings_launch_fence_id": launch_fence_id}
                                if launch_fence_id
                                else {}
                            ),
                            "crucible_idempotency_key": idempotency_key,
                        },
                    },
                )
            finally:
                await operation_guard.close()
        if cancellation_uncertain or fence_release_unconfirmed:
            await pause_for_reconciliation(
                "Benchmark execution was cancelled; check the recorded launch "
                f"fence {launch_fence_id or 'ID'} and idempotency key before retrying."
            )
        raise


@mcp.tool(meta=ownership_metadata(_CRUCIBLE_TOOL_OWNER))
async def validate_benchmark(
    controller: str | dict | None = None,
    run_file: dict | None = None,
    controller_ref: str | None = None,
    harness: str | None = None,
) -> str:
    """Validate a benchmark run-file on its controller without executing it.

    For Crucible, the controller MCP ``validate_run`` tool performs
    controller-side schema, endpoint, benchmark-parameter, and tool-parameter
    validation. This tool never starts a benchmark, deploys endpoints, or
    starts supporting services.
    """
    global _ticket
    ticket_at_entry = _ticket
    await _require_tool_owner(_CRUCIBLE_TOOL_OWNER)

    # Preserve the legacy controller-first positional call while allowing new
    # callers to pass only run_file plus controller_ref.
    if isinstance(controller, dict) and run_file is None:
        run_file = controller
        controller = None
    if not isinstance(run_file, dict):
        return json.dumps(
            {
                "status": "invalid",
                "valid": False,
                "reason_code": "run_file_required",
                "errors": ["A run-file object is required."],
            }
        )

    harness_name = harness or "crucible"
    if harness_name != "crucible":
        return json.dumps(
            {
                "status": "unsupported",
                "valid": False,
                "harness": harness_name,
                "errors": [
                    f"Controller-side validation is not supported for harness "
                    f"'{harness_name}'"
                ],
            }
        )

    # Reject malformed model documents locally before controller resolution or
    # network I/O, preserving the existing validation contract ordering.
    preliminary_run_file = _apply_runfile_safety_directives(run_file)
    preliminary_errors = crucible_runfile_contract_errors(preliminary_run_file)
    if preliminary_errors:
        return json.dumps(
            {
                "status": "invalid",
                "valid": False,
                "harness": harness_name,
                "errors": preliminary_errors,
            }
        )

    cached_context_error = _ticket_context_identity_error(ticket_at_entry or {})
    if not cached_context_error:
        cached_context_error = _ticket_context_identity_error(_ticket or {})
    if cached_context_error:
        return json.dumps(
            {
                "status": "failed",
                "valid": False,
                "reason_code": "ticket_context_unavailable",
                "errors": [cached_context_error],
            }
        )

    current_ticket, ticket_rejection = await _refresh_ticket_for_validation(
        _ticket or {}, expected_status="executing_benchmark"
    )
    if ticket_rejection is not None:
        return json.dumps(ticket_rejection)
    if current_ticket is None:
        return json.dumps(
            {
                "status": "failed",
                "valid": False,
                "reason_code": "ticket_context_unavailable",
                "errors": ["Current ticket host identity context is unavailable."],
            }
        )
    _ticket = current_ticket
    controller_value = controller_ref if controller_ref is not None else controller
    assigned_controller, controller_error = _resolve_controller_reference(
        controller_value, current_ticket
    )
    if controller_error or not assigned_controller:
        context_error = _is_ticket_context_identity_error(controller_error)
        return json.dumps(
            {
                "status": "failed",
                "valid": False,
                **(
                    {"reason_code": "ticket_context_unavailable"}
                    if context_error
                    else {}
                ),
                "harness": harness_name,
                "errors": [controller_error or "Controller reference is invalid."],
            }
        )
    controller = assigned_controller
    ticket_id = str(current_ticket.get("id") or os.environ.get("TICKET_ID", ""))
    if ticket_id:
        adapter_error = await _rebind_crucible_adapter(controller, ticket_id)
        if adapter_error:
            return json.dumps(
                {
                    "status": "failed",
                    "valid": False,
                    "reason_code": "controller_mcp_binding_failed",
                    "harness": harness_name,
                    "errors": [adapter_error],
                }
            )
    run_file = _apply_runfile_safety_directives(run_file)
    from providers.skills.crucible import resolve_crucible_runfile_host_refs

    run_file, identity_error = resolve_crucible_runfile_host_refs(
        run_file, current_ticket
    )
    if identity_error:
        return json.dumps(
            {
                "status": "invalid",
                "valid": False,
                "harness": harness_name,
                "errors": [f"Host identity resolution failed: {identity_error}"],
            }
        )
    assert run_file is not None
    host_bindings_digest = _ticket_host_bindings_fingerprint(current_ticket)
    controller_assignment_digest = _ticket_controller_assignment_fingerprint(
        current_ticket
    )

    contract_errors = crucible_runfile_contract_errors(run_file)
    if contract_errors:
        return json.dumps(
            {
                "status": "invalid",
                "valid": False,
                "harness": harness_name,
                "errors": contract_errors,
            }
        )

    key_rejection = await _ssh_key_preflight(
        restricts_ssh_keys(current_ticket.get("custom_fields", {})), harness_name
    )
    if key_rejection:
        return json.dumps(
            {**key_rejection, "valid": False, "errors": [key_rejection["message"]]}
        )

    if _crucible_mcp is None:
        return json.dumps(
            {
                "status": "failed",
                "valid": False,
                "harness": harness_name,
                "controller": controller,
                "errors": ["Crucible MCP contract v3 is unavailable"],
            }
        )

    # #1425: health-check the controller service before the contract call.
    # Diagnostic-only: validation never starts services.
    health_error = await _ensure_crucible_mcp_available(allow_start=False)
    if health_error is not None:
        payload = json.loads(health_error)
        payload.update({"valid": False, "harness": harness_name})
        return json.dumps(payload)

    try:
        ticket_id = os.environ.get("TICKET_ID", "")
        raw_result = await _crucible_mcp.call_tool(
            "validate_run",
            {"document": run_file},
        )
        try:
            result = json.loads(raw_result)
        except (TypeError, json.JSONDecodeError):
            result = {
                "status": "failed",
                "valid": False,
                "errors": ["Crucible returned an invalid validation response"],
            }
        if not isinstance(result, dict):
            result = {
                "status": "failed",
                "valid": False,
                "errors": ["Crucible returned an invalid validation response"],
            }
        errors = result.get("errors", [])
        if not isinstance(errors, list):
            errors = [str(errors)] if errors else []
        output = (
            result.get("output")
            or result.get("message")
            or json.dumps(result, sort_keys=True)
        )
        if "valid" in result:
            valid = result["valid"] is True
        else:
            valid = result.get("status") == "valid"
        if valid:
            # Re-read after controller validation. The endpoint bindings and
            # execution plan must still be the exact snapshot that produced
            # the validated canonical document.
            try:
                latest_ticket, ticket_rejection = await _refresh_ticket_for_validation(
                    current_ticket,
                    expected_status="executing_benchmark",
                )
                if ticket_rejection is not None:
                    return json.dumps(ticket_rejection)
                if latest_ticket is None:
                    raise ValueError("current ticket snapshot is unavailable")
                if (
                    _ticket_host_bindings_fingerprint(latest_ticket)
                    != host_bindings_digest
                ):
                    return json.dumps(
                        {
                            "status": "failed",
                            "valid": False,
                            "reason_code": "host_bindings_changed_during_validation",
                            "errors": [
                                "Ticket host bindings changed while Crucible was validating. Rebuild and revalidate the run file."
                            ],
                        }
                    )
                if (
                    _ticket_controller_assignment_fingerprint(latest_ticket)
                    != controller_assignment_digest
                ):
                    return json.dumps(
                        {
                            "status": "failed",
                            "valid": False,
                            "reason_code": "controller_assignment_changed_during_validation",
                            "errors": [
                                "Ticket controller assignment changed while Crucible was validating. Rebuild and revalidate the run file."
                            ],
                        }
                    )
                _ticket = latest_ticket
            except Exception:
                logger.warning(
                    "[benchmark] could not refresh the ticket after validation",
                    exc_info=True,
                )
                return json.dumps(
                    {
                        "status": "failed",
                        "valid": False,
                        "reason_code": "ticket_refresh_failed",
                        "errors": [
                            "Ticket identity state could not be refreshed after Crucible validation. No validation was recorded."
                        ],
                    }
                )
            fields = _ticket.get("custom_fields", {}) if _ticket else {}
            params_fingerprint = _compute_params_fingerprint(fields)
            execution_plan_fingerprint = _execution_plan_fingerprint(fields)
            validation_id = await _persist_validated_runfile(
                run_file,
                harness_name,
                controller,
                params_fingerprint,
                execution_plan_fingerprint,
                _CRUCIBLE_MCP_START_INTENT,
                "crucible_mcp:validate_run",
                output,
                str(
                    result.get(
                        "validator_version",
                        _crucible_mcp.contract_info.get("version", "unknown"),
                    )
                ),
                execution_transport="crucible_mcp",
                mcp_contract_version="3",
                host_bindings_digest=host_bindings_digest,
                controller_assignment_digest=controller_assignment_digest,
            )
            if validation_id is None:
                return json.dumps(
                    {
                        "status": "failed",
                        "valid": False,
                        "harness": harness_name,
                        "controller": controller,
                        "errors": [
                            "Validation succeeded but the validation record "
                            "could not be persisted"
                        ],
                    }
                )
            return json.dumps(
                {
                    "status": "valid",
                    "valid": True,
                    "harness": harness_name,
                    "controller": controller,
                    "validation_id": validation_id,
                    "validation_output": _validation_output_descriptor(
                        ticket_id, output
                    ),
                    "errors": [],
                }
            )

        details = (
            "; ".join(str(error) for error in errors) or output or ("Validation failed")
        )
        return json.dumps(
            {
                "status": "invalid",
                "valid": False,
                "harness": harness_name,
                "controller": controller,
                "validation_output": _validation_output_descriptor(ticket_id, output),
                "errors": [details],
                "exit_code": result.get("exit_code"),
            }
        )
    except MCPToolCallError as exc:
        if not _is_run_document_too_large(exc):
            raise
        return json.dumps(
            {
                "status": "failed",
                "valid": False,
                "harness": harness_name,
                "controller": controller,
                "reason_code": "run_document_too_large",
                "errors": [
                    "The run document exceeds the controller's inline MCP document limit."
                ],
            }
        )
    except Exception as exc:
        logger.warning("[benchmark] Controller validation failed", exc_info=True)
        return json.dumps(
            {
                "status": "failed",
                "valid": False,
                "harness": harness_name,
                "controller": controller,
                "errors": [f"Controller validation request failed: {exc}"],
            }
        )


@mcp.tool()
async def get_run_logs(
    controller: str,
    run_id: str,
    harness: str | None = None,
    results_dir_pattern: str | None = None,
    max_kb: int = 50,
    offset: int = 0,
) -> str:
    """Retrieve logs from a benchmark run on the controller.

    Use this to diagnose failures — especially when execute_benchmark reports a
    missing result-summary. max_kb controls how much log to return (default
    50 KB, max 200 KB). Pass a returned next_offset as offset to continue a
    truncated result.
    """
    await _ensure_init()

    if type(offset) is not int or offset < 0:
        return json.dumps(
            {
                "status": "error",
                "reason": "invalid_offset",
                "message": "offset must be a nonnegative integer.",
            }
        )

    byte_limit = min(max_kb, 200) * 1024

    if harness in {None, "crucible"}:
        assigned_controller, controller_error = await _refresh_controller_for_tool(
            controller
        )
        if controller_error or not assigned_controller:
            return json.dumps(
                {
                    "status": "error",
                    "reason": "controller_mismatch",
                    "message": controller_error
                    or "The controller must match the ticket's assigned Crucible controller.",
                }
            )
        controller = assigned_controller
        if run_id.startswith("/"):
            return json.dumps(
                {
                    "status": "error",
                    "reason": "invalid_run_id",
                    "message": (
                        "Crucible logs require the MCP job ID; controller "
                        "run paths are not accepted."
                    ),
                }
            )
        if _crucible_mcp is None:
            return json.dumps(
                {
                    "status": "error",
                    "reason": "unsupported_controller",
                    "message": (
                        "The assigned Crucible controller does not support "
                        "MCP contract v3."
                    ),
                }
            )
        try:
            raw_logs = await _crucible_mcp.call_tool(
                "get_run_logs",
                {"mcp_job_id": run_id, "offset": offset, "limit": byte_limit},
            )
            logs = json.loads(raw_logs)
            if not isinstance(logs, dict):
                raise ValueError("invalid log response")
            return json.dumps(
                {
                    "status": "ok",
                    "crucible_mcp_job_id": run_id,
                    "offset": offset,
                    "log_lines": logs.get("text", ""),
                    "next_offset": logs.get("next_offset"),
                    "complete": logs.get("complete") is True,
                    "redacted": logs.get("redacted") is True,
                }
            )
        except Exception:
            return json.dumps(
                {
                    "status": "error",
                    "reason": "mcp_transport_error",
                    "message": "The Crucible MCP log request failed.",
                }
            )

    if run_id.startswith("/") and harness == "kube-burner":
        match = re.fullmatch(r"/tmp/kb-([0-9a-f]{8})", run_id)
        if not match:
            return json.dumps(
                {
                    "status": "invalid_run_id",
                    "message": "Expected a kube-burner run ID or its /tmp/kb-<uuid> directory",
                }
            )
        run_uuid = match.group(1)
        run_dir = run_id
    elif run_id.startswith("/"):
        run_dir = run_id
    elif harness == "zathras":
        search_pattern = results_dir_pattern or "/tmp/results_*"
        result = await _ssh.run(
            controller,
            f"ls -dt {search_pattern} 2>/dev/null | head -1",
        )
        run_dir = result.stdout.strip()
    elif harness == "kube-burner":
        match = re.fullmatch(r"kube-burner-([0-9a-f]{8})", run_id)
        if not match:
            return json.dumps(
                {
                    "status": "invalid_run_id",
                    "message": "Expected a kube-burner run ID returned by execute_benchmark",
                }
            )
        run_uuid = match.group(1)
        run_dir = f"/tmp/kb-{run_uuid}"
    else:
        result = await _ssh.run(
            controller,
            f"ls -d /var/lib/crucible/run/*{run_id}* 2>/dev/null | head -1",
        )
        run_dir = result.stdout.strip()

    if not run_dir:
        return json.dumps(
            {"status": "not_found", "message": f"Run directory not found for {run_id}"}
        )

    if harness == "zathras":
        log_result = await _ssh.run(
            controller,
            f"find {run_dir} -name '*.log' -o -name '*.out' | head -5 | xargs tail -50 2>/dev/null",
        )
    elif harness == "kube-burner":
        log_path = f"{run_dir}/kube-burner-{run_uuid}.log"
        log_result = await _ssh.run(
            controller,
            f"test -f {shlex.quote(log_path)}"
            f" && tail -c {byte_limit} {shlex.quote(log_path)}",
            timeout=60,
        )
        if log_result.exit_code != 0:
            return json.dumps(
                {
                    "run_dir": run_dir,
                    "log_file": log_path,
                    "status": "not_found",
                    "message": "kube-burner log file was not found for this run",
                }
            )
    else:
        log_result = await _ssh.run(
            controller,
            f"test -f {run_dir}/crucible.log.xz"
            f" && xzcat {run_dir}/crucible.log.xz | tail -c {byte_limit}"
            f" || cat {run_dir}/crucible.log 2>/dev/null | tail -c {byte_limit}",
            timeout=60,
        )

    return json.dumps(
        {
            "run_dir": run_dir,
            "log_lines": log_result.stdout or "" if log_result.stdout else "",
            "status": "ok" if log_result.exit_code == 0 else "error",
        }
    )


async def _controller_diagnostic_context():
    if _crucible_mcp is None or _ssh is None:
        return None
    assigned = _controller_host()
    if not assigned or _crucible_mcp.controller != assigned:
        return None
    parsed = urlparse(_crucible_mcp.endpoint())
    scheme = parsed.scheme or "http"
    default_port = 443 if scheme == "https" else 80
    token = None
    try:
        token = await _crucible_mcp.bearer_token()
    except Exception:
        token = None
    probe = CrucibleServiceProbe(
        _ssh,
        ticket_id=str((_ticket or {}).get("id") or os.environ.get("TICKET_ID", "")),
    )
    return (
        probe,
        token,
        scheme,
        parsed.hostname or _crucible_mcp.controller,
        parsed.port or default_port,
        _crucible_mcp.trust(),
    )


@mcp.tool(meta=ownership_metadata(_CRUCIBLE_TOOL_OWNER))
async def get_controller_diagnostics(
    controller: str,
    run_id: str = "",
    observed_error: str = "",
    window_minutes: int = 30,
    lines: int = 200,
) -> str:
    """Collect bounded controller evidence for a benchmark failure."""
    await _ensure_init()
    assigned, controller_error = await _refresh_controller_for_tool(controller)
    if controller_error or not assigned:
        return json.dumps(
            {
                "status": "error",
                "reason": "controller_mismatch",
                "message": controller_error
                or "The controller must match the ticket's assigned Crucible controller.",
            }
        )
    controller = assigned
    window = max(1, min(int(window_minutes), 240))
    line_limit = max(1, min(int(lines), 2000))
    evidence: dict[str, Any] = {
        "controller": controller,
        "run_id": run_id or None,
        "window_minutes": window,
    }
    context = await _controller_diagnostic_context()
    service_probe: dict[str, Any] | None = None
    if context is not None:
        probe, token, scheme, health_host, port, trust = context
        service_probe = await probe.probe(
            controller,
            health_host=health_host,
            port=port,
            token=token,
            scheme=scheme,
            trust=trust,
        )
        evidence["service_probe"] = service_probe
        evidence["service_logs"] = await probe.logs(
            controller,
            lines=line_limit,
            token=token,
        )
    try:
        opensearch = await _ssh.run(
            controller,
            f"journalctl --since '-{window} min' -u opensearch "
            f"-n {line_limit} --no-pager 2>&1",
            timeout=30,
            mutating=False,
        )
        evidence["opensearch_journal"] = _redact_ticket_text(opensearch.stdout or "")[
            :65536
        ]
    except Exception as exc:
        evidence["opensearch_journal"] = {
            "status": "unavailable",
            "error_type": type(exc).__name__,
        }
    try:
        oom = await _ssh.run(
            controller,
            f"journalctl -k --since '-{window} min' --no-pager 2>&1 "
            "| grep -i -E 'out of memory|oom-kill|killed process' | tail -n 50",
            timeout=30,
            mutating=False,
        )
        evidence["oom_records"] = _redact_ticket_text(oom.stdout or "")[:65536]
        evidence["oom_records_windowed"] = True
    except Exception as exc:
        evidence["oom_records"] = {
            "status": "unavailable",
            "error_type": type(exc).__name__,
        }
    try:
        memory = await _ssh.run(
            controller,
            "podman inspect --format '{{.Name}} {{.HostConfig.Memory}} {{.State.Status}}' "
            "crucible-mcp-server opensearch 2>&1",
            timeout=30,
            mutating=False,
        )
        evidence["service_memory"] = _redact_ticket_text(memory.stdout or "")[:65536]
    except Exception as exc:
        evidence["service_memory"] = {
            "status": "unavailable",
            "error_type": type(exc).__name__,
        }
    run_dir = ""
    if run_id:
        try:
            result = await _ssh.run(
                controller,
                f"ls -d /var/lib/crucible/run/*{shlex.quote(run_id)}* "
                "2>/dev/null | head -1",
                timeout=30,
                mutating=False,
            )
            run_dir = (result.stdout or "").strip()
        except Exception:
            run_dir = ""
    evidence["run_dir"] = run_dir or None
    evidence["run_dir_preserved"] = bool(run_dir)
    oom_text = str(evidence.get("oom_records", "")).lower()
    observed = str(observed_error or "").lower()
    probe_classification = (
        str(service_probe.get("classification", ""))
        if service_probe is not None
        else ""
    )
    if (
        "opensearch" in oom_text
        or "indexing_failure" in observed
        or "indexing failed" in observed
        or "index failed" in observed
    ):
        classification = "indexing_failure"
    elif probe_classification == "service_unavailable":
        classification = "controller_service_failure"
    elif probe_classification == "request_rejected":
        classification = "result_query_failure"
    elif probe_classification == "ambiguous_after_send":
        classification = "unknown"
    elif (
        "result_unavailable" in observed
        or "result_query" in observed
        or "mcp_transport" in observed
    ):
        classification = "result_query_failure"
    elif observed:
        classification = "benchmark_failure"
    else:
        classification = "unknown"
    return json.dumps(
        {
            "status": "ok",
            "classification": classification,
            "evidence": evidence,
        },
        sort_keys=True,
    )


@mcp.tool(meta=ownership_metadata(_CRUCIBLE_TOOL_OWNER))
async def reindex_benchmark_run(
    controller: str,
    run_id: str,
    confirm: bool = False,
) -> str:
    """Request a safe re-index of a preserved Crucible run."""
    await _ensure_init()
    assigned, controller_error = await _refresh_controller_for_tool(controller)
    if controller_error or not assigned:
        return json.dumps(
            {
                "status": "error",
                "reason": "controller_mismatch",
                "message": controller_error
                or "The controller must match the ticket's assigned Crucible controller.",
            }
        )
    controller = assigned
    if not confirm:
        return json.dumps(
            {
                "status": "rejected",
                "reason": "confirmation_required",
                "message": "Pass confirm=true to request re-indexing of the run.",
            }
        )
    if not run_id.strip():
        return json.dumps(
            {
                "status": "rejected",
                "reason": "missing_run_id",
                "message": "A non-empty Crucible MCP job ID is required.",
            }
        )
    if _crucible_mcp is None or _crucible_mcp.controller != assigned:
        return json.dumps(
            {
                "status": "unsupported",
                "reason": "unsupported_controller",
                "message": "The assigned Crucible controller does not support MCP.",
            }
        )
    run_dir = ""
    if _ssh is not None:
        try:
            result = await _ssh.run(
                controller,
                f"test -d /var/lib/crucible/run/{shlex.quote(run_id)} "
                f"&& printf %s /var/lib/crucible/run/{shlex.quote(run_id)}",
                timeout=30,
                mutating=False,
            )
            run_dir = (result.stdout or "").strip()
        except Exception:
            run_dir = ""
    if not run_dir:
        return json.dumps(
            {
                "status": "rejected",
                "reason": "run_dir_not_preserved",
                "message": (
                    "The Crucible run directory is not present; refusing "
                    "to request reindexing."
                ),
            }
        )
    try:
        raw = await _crucible_mcp.call_tool(
            "reindex_run",
            {"mcp_job_id": run_id},
        )
        return json.dumps(
            {
                "status": "ok",
                "controller": controller,
                "run_id": run_id,
                "run_dir": run_dir or None,
                "result": _redact_ticket_text(raw)[:65536],
            },
            sort_keys=True,
        )
    except Exception as exc:
        classification = getattr(exc, "retry_classification", None)
        status = (
            "indeterminate" if classification == "ambiguous_after_send" else "error"
        )
        return json.dumps(
            {
                "status": status,
                "controller": controller,
                "run_id": run_id,
                "run_dir": run_dir or None,
                "error_type": type(exc).__name__,
                "retry_classification": classification,
                "message": _redact_ticket_text(str(exc))[:2000],
            },
            sort_keys=True,
        )


@mcp.tool(meta=ownership_metadata(_BOOT_TIME_TOOL_OWNER))
async def execute_boot_time_test(
    sut_host: str,
    samples: int = 50,
    kpi_pattern: str = "",
    clean_journal: bool = False,
    description: str = "",
) -> str:
    """Run a boot-time analysis test on a remote System Under Test.

    This reboots the SUT multiple times, collecting boot timing
    metrics (kernel, initrd, userspace, systemd-analyze) per cycle.
    The SUT must have boot-time-analysis-tools installed — the tool
    will attempt to install the package automatically before testing.

    WARNING: This tool reboots the target host. It will NEVER run
    against localhost or the orchestrator host.

    Args:
        sut_host: IP address or hostname of the SUT (NEVER localhost).
        samples: Number of reboot cycles to collect (default 50).
        kpi_pattern: Regex pattern for KPI log matching.
        clean_journal: Delete journal before each reboot cycle.
        description: Human-readable test description.
    """
    await _ensure_init()
    ticket, _ = await _ticket_snapshot_and_harness()
    return await run_boot_time_test(
        BootTimeContext(
            ssh=_ssh,
            repo_cache=_repo_cache,
            ticket=ticket,
            require_tool_owner=lambda: _require_tool_owner(_BOOT_TIME_TOOL_OWNER),
        ),
        sut_host,
        samples=samples,
        kpi_pattern=kpi_pattern,
        clean_journal=clean_journal,
        description=description,
    )


@mcp.tool()
async def read_artifact_file(
    path: str,
    offset: int = 0,
    limit: int = 200,
) -> str:
    """Read lines from a local artifact file (harness output, serial
    capture, diagnostics).  Use this to inspect the full output when
    the tool result was truncated.

    Args:
        path: Absolute path to the artifact file, or a path relative
            to the ticket's artifact directory (for example
            ``<run_uuid>/harness-output.log``).
        offset: 0-based line number to start reading from.
        limit: Maximum number of lines to return (max 500).

    Returns JSON with the selected lines.  Reads are capped at 256 KiB;
    when a single line exceeds the cap the content is cut short and
    ``truncated`` is true, because that line cannot be paged past.
    """
    await _ensure_init()

    from agents.server_utils import read_artifact_file_impl

    tid = _ticket.get("id", "") if _ticket else ""
    return read_artifact_file_impl(path, offset, limit, ticket_id=tid)


async def get_registered_tools():
    """Introspect this server's registered @mcp.tool() functions."""
    from providers.llm.base import ToolDefinition

    tools = await mcp.list_tools()
    return [
        ToolDefinition(
            name=t.name,
            description=t.description or "",
            input_schema=t.parameters,
        )
        for t in tools
    ]


if __name__ == "__main__":
    mcp.run()
