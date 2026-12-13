"""Stable identities for durable benchmark execution and comparison."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any

from pydantic import ValidationError

from providers.tracing import TraceEventV1


def _digest(value: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


AUTOMATIC_APPROVAL_SUMMARY = "Automatic run-file approval (user_pre_run_approval=false)"


def legacy_automatic_approval(approval: dict) -> bool:
    """Identify automatic approvals written before attempts were numbered."""
    return (
        approval.get("kind", "benchmark_run_file") == "benchmark_run_file"
        and approval.get("summary") == AUTOMATIC_APPROVAL_SUMMARY
        and approval.get("created_by") == "deployment"
        and (
            approval.get("tool_call_id") == "execute-benchmark-autoapproval"
            or approval.get("resolution_reason")
            == "automatic approval per user_pre_run_approval=false"
        )
        and all(
            approval.get(key) is None
            for key in ("automatic_attempt_no", "attempt_id", "execution_intent_id")
        )
    )


def needs_automatic_approval_upgrade(approval: dict) -> bool:
    """Include successors numbered before the store preserved their legacy alias."""
    number = approval.get("automatic_attempt_no")
    return legacy_automatic_approval(approval) or (
        type(number) is int
        and number > 1
        and approval.get("attempt_no") == number
        and approval.get("execution_intent_id")
        == f"{approval.get('validation_id')}:automatic:{number}"
        and not approval.get("legacy_execution_intent_id")
    )


def approval_creation_time(approval: dict) -> datetime | None:
    """Only offset-aware timestamps identify an instant for migration ordering."""
    raw = approval.get("created_at")
    if not isinstance(raw, str):
        return None
    try:
        created = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return created if created.tzinfo is not None else None


class MalformedApprovalEnvelopeError(ValueError):
    """A persisted approval entry or its audit marker is malformed."""

    def __init__(self) -> None:
        super().__init__("malformed_approval")


def approval_audit_envelopes(approval: dict) -> dict[str, TraceEventV1]:
    pending = approval.get("audit_pending", {})
    if not isinstance(pending, dict) or not all(
        kind in {"audit", "trace"} and isinstance(raw, dict)
        for kind, raw in pending.items()
    ):
        raise MalformedApprovalEnvelopeError()
    try:
        return {kind: TraceEventV1.model_validate(raw) for kind, raw in pending.items()}
    except ValidationError as exc:
        raise MalformedApprovalEnvelopeError() from exc


def valid_attempt_approval(approval: object, approval_key: str | None = None) -> bool:
    if not isinstance(approval, dict):
        return False
    try:
        approval_audit_envelopes(approval)
    except MalformedApprovalEnvelopeError:
        return False
    return _valid_attempt_identity(approval, approval_key)


def _valid_attempt_identity(approval: dict, approval_key: str | None = None) -> bool:
    """Unnumbered legacy approvals inherit validation identity as a unit."""
    approval_id = approval.get("approval_request_id")
    if (
        not isinstance(approval_id, str)
        or not approval_id.strip()
        or (approval_key is not None and approval_key != approval_id)
    ):
        return False
    if (
        needs_automatic_approval_upgrade(approval)
        and approval_creation_time(approval) is None
    ):
        return False
    numbers = ("attempt_no", "automatic_attempt_no")
    ids = (
        "attempt_id",
        "execution_intent_id",
        "legacy_execution_intent_id",
        "previous_execution_intent_id",
    )
    if all(approval.get(key) is None for key in (*numbers, *ids)):
        return True
    return (
        type(approval.get("attempt_no")) is int
        and approval["attempt_no"] > 0
        and (
            approval.get("automatic_attempt_no") is None
            or (
                type(approval["automatic_attempt_no"]) is int
                and approval["automatic_attempt_no"] > 0
            )
        )
        and all(
            isinstance(approval.get(key), str) and approval[key].strip()
            for key in ids
            if key in ("attempt_id", "execution_intent_id")
            or approval.get(key) is not None
        )
    )


def validation_approvals(fields: dict, validation_id: str | None) -> dict[str, dict]:
    """Validate the approvals for this run file before selecting any attempt."""
    requests = fields.get("approval_requests", {})
    if not isinstance(requests, dict):
        raise MalformedApprovalEnvelopeError()
    approvals = {}
    for key, item in requests.items():
        if not isinstance(key, str) or not isinstance(item, dict):
            raise MalformedApprovalEnvelopeError()
        approval_audit_envelopes(item)
        if (
            item.get("validation_id") == validation_id
            and item.get("kind", "benchmark_run_file") == "benchmark_run_file"
        ):
            if not _valid_attempt_identity(item, key):
                raise MalformedApprovalEnvelopeError()
            approvals[key] = item
    return approvals


def attempt_record(record: dict, approval: dict) -> dict:
    """Scope only the identity fields; execution inputs stay validation-owned."""
    if not approval.get("execution_intent_id"):
        return record
    return {
        **record,
        "execution_intent_id": approval["execution_intent_id"],
        "attempt_id": approval["attempt_id"],
    }


def benchmark_intent_identity(
    ticket_id: str,
    validation_id: str,
    record: dict[str, Any],
    controller: str,
    harness: str,
    run_command: str,
) -> tuple[str, str, dict[str, Any]]:
    """Reconstruct the durable operation identity from immutable validation."""
    attempt_id = str(record.get("attempt_id") or validation_id)
    intent_id = str(record.get("execution_intent_id") or validation_id)
    operation_key = f"benchmark-execution:{ticket_id or 'external'}:{intent_id}"
    immutable = {
        "ticket_id": ticket_id,
        "execution_plan_step_id": record.get("execution_plan_step_id", "current"),
        "attempt_id": attempt_id,
        "execution_intent_id": intent_id,
        "validation_id": validation_id,
        "validation_fingerprint": record.get("runfile_fingerprint"),
        "harness": harness,
        "controller": controller,
        "run_command": run_command,
    }
    return operation_key, _digest(immutable), immutable


def _controller_identity(record: dict[str, Any], ticket: dict[str, Any] | None) -> str:
    """Representation-stable controller identity for comparison digests.

    When the ticket carries a host registry, the controller address maps to
    its binding ref: two spellings of the same host (bare IP and FQDN, both
    listed on the binding) digest identically, while different controller
    hosts digest differently. Without a registry the address itself —
    normalized — is used, which keeps the strict (representation-sensitive)
    behavior for legacy tickets.
    """
    from providers.host_identity import host_binding_ref

    controller = record.get("controller")
    if not isinstance(controller, str) or not controller.strip():
        return ""
    fields = (ticket or {}).get("custom_fields") if isinstance(ticket, dict) else None
    bindings = fields.get("host_bindings") if isinstance(fields, dict) else None
    ref = host_binding_ref(controller, bindings)
    if ref:
        return f"binding:{ref}"
    return f"address:{controller.strip().rstrip('.').casefold()}"


def comparison_fingerprint(
    record: dict[str, Any], ticket: dict[str, Any] | None = None
) -> str:
    """Fingerprint runfile and execution details that must match across steps.

    The controller contributes a binding-stable identity, not its raw
    network representation: the deployment treats bare IPs and FQDNs as
    interchangeable (the platform guardrail resolves FQDNs to IPs for
    run-file endpoints because container DNS in the labs returns stale A
    records), and the ticket-assigned controller representation can be
    corrected mid-flight without changing which host runs the workload.
    Digesting the raw string made those corrections falsely trip
    ``workload_drift`` across workload-group steps (observed live: the
    baseline step validated with the controller as an IP, the candidate
    step as its FQDN).
    """
    return _digest(
        {
            "runfile": record.get("runfile_fingerprint"),
            "harness": record.get("harness"),
            "controller": _controller_identity(record, ticket),
            "run_command": record.get("run_command") or "crucible run",
        }
    )


def legacy_comparison_fingerprint(record: dict[str, Any]) -> str:
    """Pre-binding-identity digest, kept only to bridge the upgrade boundary.

    Step results recorded before the controller-identity change store this
    digest. ``_check_workload_group_drift`` accepts it for the executing
    step's own record so comparison tickets whose baseline completed on the
    old algorithm are not falsely rejected; every newly recorded fingerprint
    uses :func:`comparison_fingerprint`.
    """
    return _digest(
        {
            "runfile": record.get("runfile_fingerprint"),
            "harness": record.get("harness"),
            "controller": record.get("controller"),
            "run_command": record.get("run_command") or "crucible run",
        }
    )


def comparison_requested(ticket: dict[str, Any]) -> bool:
    """Recognize comparison tickets even when the current step is malformed."""
    fields = ticket.get("custom_fields") or {}
    directives = fields.get("directives") or {}
    if isinstance(directives, dict) and "kernel_comparison" in directives:
        return True
    plan = fields.get("execution_plan") or {}
    steps = plan.get("steps") if isinstance(plan, dict) else []
    return any(
        isinstance(step, dict) and (step.get("params") or {}).get("workload_group")
        for step in (steps or [])
    )


def comparison_step_requested(
    ticket: dict[str, Any], step: dict[str, Any] | None = None
) -> bool:
    """Identify a comparison benchmark without gating unrelated plan steps."""
    fields = ticket.get("custom_fields") or {}
    plan = fields.get("execution_plan") or {}
    if step is None and isinstance(plan, dict):
        steps = plan.get("steps") or []
        current = plan.get("current_step")
        if isinstance(current, int) and not isinstance(current, bool):
            step = next(
                (
                    candidate
                    for candidate in steps
                    if isinstance(candidate, dict) and candidate.get("id") == current
                ),
                None,
            )
            if step is None and 0 <= current < len(steps):
                step = steps[current]
    if step is None and comparison_requested(ticket):
        return True
    step = step or {}
    if step.get("agent_type") != "benchmark":
        return False
    params = step.get("params") or {}
    if params.get("workload_group") or params.get("kernel_role"):
        return True

    directives = fields.get("directives") or {}
    if not isinstance(directives, dict) or "kernel_comparison" not in directives:
        return False
    steps = plan.get("steps") if isinstance(plan, dict) else []
    marked = any(
        isinstance(candidate, dict)
        and candidate.get("agent_type") == "benchmark"
        and (
            (candidate.get("params") or {}).get("workload_group")
            or (candidate.get("params") or {}).get("kernel_role")
        )
        for candidate in (steps or [])
    )
    # If a directive is present but the plan lost every comparison marker,
    # keep failing closed instead of treating the malformed plan as ordinary.
    return not marked
