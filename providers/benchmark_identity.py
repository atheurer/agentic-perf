"""Stable identities for durable benchmark execution and comparison."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from pydantic import ValidationError

from providers.tracing import TraceEventV1


def _digest(value: dict[str, Any] | None) -> str:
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

    reason_code = "malformed_approval"

    def __init__(self, detail: str | None = None) -> None:
        super().__init__(detail or self.reason_code)


class MalformedApprovalEntryError(MalformedApprovalEnvelopeError):
    """A malformed approval entry identified by its storage key."""

    def __init__(self, ticket_id: str, approval_id: str, field: str) -> None:
        self.approval_id = approval_id
        self.kind = "outer"
        self.field = field
        super().__init__(
            f"Cannot use approval {approval_id} on {ticket_id}: approval request state is malformed ({field})"
        )


class MalformedApprovalIdentityError(MalformedApprovalEntryError):
    """A persisted approval lacks a usable outer identity."""


class ApprovalEnvelopeBindingError(RuntimeError):
    """A persisted approval audit envelope is bound to another identity."""

    reason_code = "approval_envelope_binding_mismatch"

    def __init__(self, ticket_id: str, approval_id: str, kind: str, field: str) -> None:
        self.approval_id = approval_id
        self.kind = kind
        self.field = field
        detail = (
            f"{field} binding mismatch"
            if kind == "outer"
            else f"pending {kind} envelope identity mismatch ({field})"
        )
        super().__init__(f"Cannot use approval {approval_id} on {ticket_id}: {detail}")


def approval_audit_envelopes(
    approval: dict, approval_id: str, ticket_id: str
) -> dict[str, TraceEventV1]:
    for field, expected in (
        ("ticket_id", ticket_id),
        ("approval_request_id", approval_id),
    ):
        value = approval.get(field)
        if not isinstance(value, str) or not value.strip():
            raise MalformedApprovalIdentityError(ticket_id, approval_id, field)
        if value != expected:
            raise ApprovalEnvelopeBindingError(ticket_id, approval_id, "outer", field)
    if "audit_pending" not in approval:
        return {}
    pending = approval["audit_pending"]
    if pending == {}:
        raise MalformedApprovalEntryError(ticket_id, approval_id, "audit_pending")
    if not isinstance(pending, dict) or not all(
        kind in {"audit", "trace"} and isinstance(raw, dict)
        for kind, raw in pending.items()
    ):
        raise MalformedApprovalEnvelopeError()
    try:
        events = {
            kind: TraceEventV1.model_validate(raw) for kind, raw in pending.items()
        }
    except ValidationError as exc:
        raise MalformedApprovalEnvelopeError() from exc
    for kind, event in events.items():
        attributes = event.attributes
        if kind == "audit":
            legacy = (
                attributes.get("legacy_audit") if isinstance(attributes, dict) else None
            )
            attributes = legacy.get("data") if isinstance(legacy, dict) else None
        if not isinstance(attributes, dict):
            raise MalformedApprovalEnvelopeError()
        bound_approval_id = attributes.get("approval_request_id")
        if not isinstance(bound_approval_id, str) or not bound_approval_id.strip():
            raise MalformedApprovalEnvelopeError()
        if not isinstance(event.ticket_id, str) or not event.ticket_id.strip():
            raise MalformedApprovalEnvelopeError()
        for field, value, expected in (
            ("ticket_id", event.ticket_id, ticket_id),
            ("approval_request_id", bound_approval_id, approval_id),
        ):
            if value == expected:
                continue
            raise ApprovalEnvelopeBindingError(ticket_id, approval_id, kind, field)
    return events


def validate_attempt_approval(approval: object, ticket_id: str) -> None:
    if not isinstance(approval, dict) or not _valid_attempt_identity(approval):
        raise MalformedApprovalEnvelopeError()
    approval_audit_envelopes(approval, approval["approval_request_id"], ticket_id)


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


def validation_approvals(
    fields: dict, validation_id: str | None, ticket_id: str
) -> dict[str, dict]:
    """Validate the approvals for this run file before selecting any attempt."""
    requests = fields.get("approval_requests", {})
    if not isinstance(requests, dict):
        raise MalformedApprovalEnvelopeError()
    approvals = {}
    for key, item in requests.items():
        if not isinstance(key, str) or not isinstance(item, dict):
            raise MalformedApprovalEnvelopeError()
        approval_audit_envelopes(item, key, ticket_id)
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


def comparison_fingerprint(record: dict[str, Any]) -> str:
    """Fingerprint runfile and execution details that must match across steps."""
    return _digest(
        {
            "runfile": record.get("runfile_fingerprint"),
            "harness": record.get("harness"),
            "controller": record.get("controller"),
            "run_command": record.get("run_command") or "crucible run",
        }
    )


@dataclass(frozen=True)
class ComparisonSteps:
    steps: list[dict[str, Any]]
    current_index: int = 0
    error: str = ""

    @property
    def current_step(self) -> dict[str, Any] | None:
        return self.steps[self.current_index] if self.steps else None

    def cursor_for_index(self, index: int) -> int | str:
        """Keep positional cursors unless another step owns that numeric ID."""
        ids = {str(step["id"]) for step in self.steps}
        if index < len(self.steps):
            if str(index) in ids:
                step_id = self.steps[index]["id"]
                return (
                    str(step_id)
                    if isinstance(step_id, int) and step_id < 0
                    else step_id
                )
            return index
        while str(index) in ids:
            index += 1
        return index

    def params_fingerprint(self) -> str:
        """Digest all current step parameters for the execution intent."""
        if self.error:
            return "malformed-plan"
        params = self.current_step.get("params", {}) if self.current_step else {}
        return _digest(params)


def normalize_comparison_steps(plan: object) -> ComparisonSteps:
    """Resolve current_step by step ID first, then by legacy zero-based position.

    Generators emit positional integer IDs, so both lookups agree. A hand-authored
    decimal-string ID at a different position takes precedence over that position.
    String labels retain their identity in receipts and cursor writes.
    """
    if plan is None:
        return ComparisonSteps([])
    steps = plan.get("steps") if isinstance(plan, dict) else None
    if not isinstance(steps, list) or not steps:
        return ComparisonSteps(
            [], error="execution plan steps must be a list of objects"
        )
    cursor = plan.get("current_step")
    invalid_cursor = ComparisonSteps(
        [],
        error=(
            "the executing plan step could not be determined from the "
            "ticket's execution_plan.current_step; refusing to run a "
            "workload-group benchmark without a verified step identity"
        ),
    )
    if type(cursor) not in (int, str) or (isinstance(cursor, int) and cursor < 0):
        return invalid_cursor
    ids: dict[str, int] = {}
    for position, step in enumerate(steps):
        if not isinstance(step, dict):
            return ComparisonSteps(
                [], error="execution plan steps must be a list of objects"
            )
        step_id = step.get("id")
        if (
            type(step_id) not in (str, int)
            or not str(step_id).strip()
            or str(step_id) in ids
        ):
            return ComparisonSteps(
                [], error="execution plan steps require unique non-empty IDs"
            )
        ids[str(step_id)] = position
        if (
            not isinstance(step.get("agent_type"), str)
            or not step["agent_type"].strip()
        ):
            return ComparisonSteps(
                [], error="execution plan steps require an agent_type"
            )
        if step.get("params") is not None and not isinstance(step["params"], dict):
            return ComparisonSteps(
                [], error=f"step {step_id} has malformed plan params"
            )
    index = ids.get(str(cursor))
    if index is None:
        if not str(cursor).isdecimal():
            return invalid_cursor
        try:
            ordinal = int(cursor)
        except ValueError:
            return invalid_cursor
        index = ids.get(str(ordinal), ordinal)
    if index >= len(steps):
        return ComparisonSteps(
            [],
            error=(
                f"execution_plan.current_step {cursor} does not match any "
                "plan step; refusing to run a workload-group benchmark "
                "without a verified step identity"
            ),
        )
    return ComparisonSteps(steps, index)


def plan_mv_params_fingerprint(fields: dict[str, Any]) -> str:
    """Fingerprint the current step's mv_params for validation and agent prompts."""
    view = normalize_comparison_steps(fields.get("execution_plan"))
    if view.error:
        return "malformed-plan"
    if view.current_step is None:
        return "no-plan"
    mv_params = (view.current_step.get("params") or {}).get("mv_params")
    if not mv_params:
        return "no-mv-params"
    return hashlib.sha256(json.dumps(mv_params, sort_keys=True).encode()).hexdigest()


def comparison_requested(ticket: dict[str, Any]) -> bool:
    """Recognize comparison tickets even when the current step is malformed."""
    fields = ticket.get("custom_fields") or {}
    directives = fields.get("directives") or {}
    if isinstance(directives, dict) and "kernel_comparison" in directives:
        return True
    view = normalize_comparison_steps(fields.get("execution_plan"))
    return bool(view.error) or any(
        (step.get("params") or {}).get("workload_group") for step in view.steps
    )


def comparison_step_requested(
    ticket: dict[str, Any], step: dict[str, Any] | None = None
) -> bool:
    """Identify a comparison benchmark without gating unrelated plan steps."""
    fields = ticket.get("custom_fields") or {}
    view = normalize_comparison_steps(fields.get("execution_plan"))
    if view.error:
        return True
    if step is None:
        step = view.current_step
    if step is None and comparison_requested(ticket):
        return True
    step = step or {}
    if step.get("agent_type") != "benchmark":
        return False
    params = step.get("params", {})
    if params is not None and not isinstance(params, dict):
        return True
    params = params or {}
    if params.get("workload_group") or params.get("kernel_role"):
        return True

    directives = fields.get("directives") or {}
    if not isinstance(directives, dict) or "kernel_comparison" not in directives:
        return False
    marked = any(
        candidate.get("agent_type") == "benchmark"
        and isinstance(params := candidate.get("params"), dict)
        and (params.get("workload_group") or params.get("kernel_role"))
        for candidate in view.steps
    )
    # If a directive is present but the plan lost every comparison marker,
    # keep failing closed instead of treating the malformed plan as ordinary.
    return not marked
