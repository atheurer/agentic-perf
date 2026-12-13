from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import uuid
from bisect import bisect_left, bisect_right, insort
from collections import OrderedDict
from collections.abc import Collection
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from pydantic import ValidationError

from paths import TICKET_DIR as DEFAULT_PERSIST_DIR
from providers import package_policy
from providers.benchmark_identity import (
    ApprovalEnvelopeBindingError,
    MalformedApprovalEntryError,
    MalformedApprovalEnvelopeError,
    MalformedApprovalIdentityError,
    approval_audit_envelopes,
    approval_creation_time,
    needs_automatic_approval_upgrade,
    normalize_comparison_steps,
)
from providers.execution import (
    AuditedFilesystem,
    RootedPath,
    durable_filesystem_emitter,
)
from providers.host_identity import (
    controller_assignment_fingerprint,
    host_bindings_fingerprint,
)
from providers.iteration_budget import (
    ITERATION_BUDGET_FIELD,
    STATUS_AGENT_MAP,
    iteration_limit,
)
from providers.tracing import (
    ActionDescriptor,
    ActionType,
    LifecycleDescriptor,
    LifecycleState,
    OperationOutcome,
    PayloadDescriptor,
    TraceEventV1,
    child_context,
    current_trace_context,
)
from providers.usage import summarize_usage_events

from .audit import AuditLog, get_actor
from .directives import parse_verbatim_directives, validate_verbatim_targets
from .models import (
    _HARNESS_PROVENANCE_FIELD,
    _VALIDATION_RESERVED_FIELDS,
    TERMINAL_STATUSES,
    VALID_TRANSITIONS,
    AcquireOrchestratorLeaseRequest,
    AddCommentRequest,
    ApprovalRequest,
    Comment,
    ConsumeApprovalRequest,
    CreateApprovalRequest,
    CreateTicketRequest,
    OrchestratorLease,
    ResolveApprovalRequest,
    Ticket,
    TicketStatus,
    TransitionRequest,
    apply_tuning_updates,
    has_tuning_fields,
    imported_fixture_reserved_field,
)

logger = logging.getLogger(__name__)


class InvalidTransition(Exception):
    pass


class TicketNotFound(Exception):
    pass


class ValidationSupersededError(ValueError):
    """A conditional field update referenced a retired validation."""


class ExecutionPlanChangedError(ValueError):
    """A conditional field update used an out-of-date execution plan."""


class ComparisonEvidenceChangedError(ValueError):
    """A comparison receipt's ticket evidence changed before its plan write."""


class HostBindingsChangedError(ValueError):
    """A host registry update was based on a stale ticket snapshot."""


class ClaimFenceError(Exception):
    """A claim mutation was rejected by the state-store fencing contract."""

    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = reason
        super().__init__(detail or reason)


class UnverifiedIterationWrite(OSError):
    """The durable outcome of an ambiguous ticket write cannot be verified."""


class OrchestratorLeaseHeld(Exception):
    """Raised when a different live orchestrator owns the control lease."""

    def __init__(self, holder: OrchestratorLease, remaining_seconds: float) -> None:
        self.holder = holder
        self.remaining_seconds = max(0.0, remaining_seconds)
        super().__init__("another orchestrator holds the state-store lease")


class TicketDispatchBlocked(Exception):
    """A ticket is intentionally prevented from entering agent execution."""

    pass


def _parse_approval_entry(
    ticket_id: str, approval_id: str, entry: dict
) -> ApprovalRequest:
    try:
        return ApprovalRequest.model_validate(entry)
    except ValidationError as exc:
        raise MalformedApprovalEntryError(
            ticket_id, approval_id, "approval body"
        ) from exc


def _updated_approval_entry(previous: dict, approval: ApprovalRequest) -> dict:
    entry = approval.model_dump(mode="json")
    if "audit_pending" in previous:
        entry["audit_pending"] = previous["audit_pending"]
    return entry


def _derive_mv_params_roles(run_file: object) -> dict[str, list[str]]:
    """Derive the multiplex role map of a validated run file (#1385).

    Returns ``{arg: [roles...]}`` across every mv-params set; an omitted
    role is recorded as ``"omitted"`` so a human reviewer can see exactly
    which parameters fall to the harness's ambiguous default. Repeated
    args with different roles collapse into the sorted role list.
    """
    roles: dict[str, set[str]] = {}
    if not isinstance(run_file, dict):
        return {}
    for benchmark in run_file.get("benchmarks") or []:
        if not isinstance(benchmark, dict):
            continue
        mv_params = benchmark.get("mv-params")
        if not isinstance(mv_params, dict):
            continue
        param_sets: list[dict] = [
            s for s in (mv_params.get("sets") or []) if isinstance(s, dict)
        ]
        for param_set in param_sets:
            for param in param_set.get("params") or []:
                if not isinstance(param, dict) or not param.get("arg"):
                    continue
                role = param.get("role")
                roles.setdefault(str(param["arg"]), set()).add(
                    str(role) if isinstance(role, str) and role else "omitted"
                )
    return {arg: sorted(values) for arg, values in roles.items()}


class TicketStore:
    MAX_DEFERRED_PROJECTIONS = 128
    MAX_CLAIM_RECONCILIATION_RECORD_BYTES = 8 * 1024 * 1024
    MAX_CLAIM_RECONCILIATION_SCAN_BYTES = 16 * 1024 * 1024
    MAX_CLAIM_RECONCILIATION_FIELD_CHARS = 4096
    MAX_CLAIM_RECONCILIATION_PAGE_BYTES = 512 * 1024

    def __init__(
        self,
        persist_dir: str | Path | None = None,
        audit_log: AuditLog | None = None,
        event_bus: object | None = None,
        trace_store: object | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._tickets: dict[str, Ticket] = {}
        self._pending_iteration_writes: dict[
            str, tuple[Ticket, Callable[[], None] | None]
        ] = {}
        self._warned_misbound: dict[str, tuple[str, str, str, str]] = {}
        self._deferred_projections: OrderedDict[str, Ticket] = OrderedDict()
        # Deferred ticket paths: closed tickets not yet loaded
        # into memory.  Loaded on demand by get_ticket().
        self._deferred_paths: dict[str, Path] = {}
        self._deferred_approval_ids: set[str] = set()
        self._deferred_transition_seqs: dict[str, int] = {}
        self._unreadable_ticket_paths: dict[str, Path] = {}
        self._ticket_ids: list[str] = []
        self._lock = threading.Lock()
        self._global_seq = 0
        self._persist_dir = Path(persist_dir) if persist_dir else DEFAULT_PERSIST_DIR
        from providers.execution import AuditedFilesystem

        self._system_filesystem = AuditedFilesystem.system(self._persist_dir)
        self._system_filesystem.mkdir(".", mode=0o777)
        self._audit = audit_log
        self._event_bus = event_bus
        self._trace_store = trace_store
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._lease_path = self._persist_dir / "orchestrator-lease.json"
        # In-memory lease cache: populated once from disk at startup, then kept
        # current by _write_orchestrator_lease().  Avoids a disk read on every
        # claim validation and lease renewal — which at 8 concurrent agents
        # amounts to hundreds of reads per minute under the store lock.
        self._lease_cache: OrchestratorLease | None = self._read_lease_from_disk()
        self._load_from_disk()

    def _register_ticket_id(self, ticket_id: str) -> None:
        index = bisect_left(self._ticket_ids, ticket_id)
        if index == len(self._ticket_ids) or self._ticket_ids[index] != ticket_id:
            insort(self._ticket_ids, ticket_id)

    def _unregister_ticket_id(self, ticket_id: str) -> None:
        index = bisect_left(self._ticket_ids, ticket_id)
        if index < len(self._ticket_ids) and self._ticket_ids[index] == ticket_id:
            self._ticket_ids.pop(index)

    @classmethod
    def _claim_reconciliation_text(cls, value: object) -> str | None:
        if (
            isinstance(value, str)
            and len(value) <= cls.MAX_CLAIM_RECONCILIATION_FIELD_CHARS
        ):
            return value
        return None

    @classmethod
    def _project_claim_reconciliation_claim(cls, claim: object) -> dict[str, object]:
        """Keep only claim fields consumed by deposed-claim reconciliation."""
        raw = claim if isinstance(claim, dict) else {}
        projected: dict[str, object] = {}
        for field in (
            "claim_id",
            "owner",
            "session_id",
            "epoch",
            "expires",
        ):
            if field not in raw:
                continue
            value = raw[field]
            if field == "epoch":
                projected[field] = (
                    value
                    if isinstance(value, int) and not isinstance(value, bool)
                    else None
                )
            else:
                projected[field] = cls._claim_reconciliation_text(value)
        return projected

    @classmethod
    def _project_claim_reconciliation_marker(cls, marker: object) -> dict[str, object]:
        raw = marker if isinstance(marker, dict) else {}
        return {"claim_id": cls._claim_reconciliation_text(raw.get("claim_id"))}

    def _lease_now(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc)

    def _read_lease_from_disk(self) -> OrchestratorLease | None:
        """Read the lease from disk.  Called once at startup to populate the cache."""
        try:
            return OrchestratorLease.model_validate(
                json.loads(self._lease_path.read_text(encoding="utf-8"))
            )
        except (
            FileNotFoundError,
            OSError,
            ValueError,
            TypeError,
            json.JSONDecodeError,
        ):
            return None

    def _read_orchestrator_lease(self) -> OrchestratorLease | None:
        """Return the in-memory lease cache.  O(1) — no disk I/O."""
        return self._lease_cache

    def _write_orchestrator_lease(self, lease: OrchestratorLease | None) -> None:
        # Publish to the in-memory cache only after the durable write or unlink
        # succeeds, so a filesystem failure cannot leave callers trusting a
        # lease that was never persisted (or treating a persisted lease as
        # released).  Every caller already holds self._lock, so updating the
        # cache after the write does not change when other threads see it.
        if lease is None:
            try:
                self._system_filesystem.unlink(self._lease_path.name)
            except FileNotFoundError:
                self._lease_cache = None
                return
            self._fsync_lease_directory()
            self._lease_cache = None
            return
        payload = json.dumps(lease.model_dump(mode="json"), sort_keys=True) + "\n"
        self._system_filesystem.write(self._lease_path.name, payload, mode=0o600)
        self._fsync_lease_directory()
        self._lease_cache = lease

    def _fsync_lease_directory(self) -> None:
        """Make lease creation and deletion survive a host crash."""
        try:
            directory_fd = os.open(self._persist_dir, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            logger.debug("could not fsync lease directory", exc_info=True)

    def get_orchestrator_lease(self) -> OrchestratorLease | None:
        with self._lock:
            lease = self._read_orchestrator_lease()
            if lease is not None and lease.expires_at <= self._lease_now():
                pending = self._preflight_lease_approvals()
                self._write_orchestrator_lease(None)
                self._expire_all_pending_approvals_unlocked(pending)
                self._audit_log(
                    "orchestrator_lease_expire", "-", {"epoch": lease.epoch}
                )
                return None
            return lease.model_copy() if lease else None

    def acquire_orchestrator_lease(
        self, request: AcquireOrchestratorLeaseRequest
    ) -> OrchestratorLease:
        with self._lock:
            now = self._lease_now()
            current = self._read_orchestrator_lease()
            if current is not None and current.expires_at > now:
                if current.session_id == request.session_id:
                    renewed = current.model_copy(
                        update={
                            "renewed_at": now,
                            "expires_at": now + timedelta(seconds=request.ttl_seconds),
                        }
                    )
                    self._write_orchestrator_lease(renewed)
                    self._audit_log(
                        "orchestrator_lease_acquire",
                        "-",
                        {
                            "session_id": str(request.session_id),
                            "epoch": current.epoch,
                            "result": "idempotent",
                        },
                    )
                    return renewed
                raise OrchestratorLeaseHeld(
                    current, (current.expires_at - now).total_seconds()
                )
            epoch = (current.epoch + 1) if current is not None else 1
            if current is not None:
                self._cancel_pending_approvals_unlocked_all(
                    reason="orchestrator lease takeover", expired_epoch=current.epoch
                )
            lease = OrchestratorLease(
                session_id=request.session_id,
                instance_name=request.instance_name,
                host=request.host,
                pid=request.pid,
                process_start_id=request.process_start_id,
                epoch=epoch,
                acquired_at=now,
                renewed_at=now,
                expires_at=now + timedelta(seconds=request.ttl_seconds),
            )
            self._write_orchestrator_lease(lease)
            self._audit_log(
                "orchestrator_lease_acquire",
                "-",
                {
                    "session_id": str(lease.session_id),
                    "epoch": epoch,
                    "result": "acquired",
                },
            )
            return lease.model_copy()

    def _expire_pending_approvals_unlocked(self, ticket: Ticket) -> None:
        raw = ticket.custom_fields.get("approval_requests", {})
        if not isinstance(raw, dict):
            return
        now = self._lease_now()
        changed = False
        for approval_id, value in list(raw.items()):
            if not isinstance(value, dict):
                continue
            current = _parse_approval_entry(ticket.id, approval_id, value)
            if (
                current.status == "pending"
                and current.expires_at is not None
                and current.expires_at <= now
            ):
                expired = current.model_copy(
                    update={
                        "status": "expired",
                        "resolved_at": now,
                        "resolved_by": "system",
                        "resolution_reason": "approval request expired",
                        "record_version": current.record_version + 1,
                    }
                )
                raw[approval_id] = _updated_approval_entry(value, expired)
                self._audit_log(
                    "approval_expired",
                    ticket.id,
                    {
                        "approval_request_id": approval_id,
                        "validation_id": current.validation_id,
                        "execution_intent_digest": current.execution_intent_digest,
                        "reason": "approval request expired",
                        "actor": "system",
                    },
                )
                self._trace_mutation(
                    ticket.id,
                    "approval_expired",
                    attributes={"approval_request_id": approval_id},
                )
                changed = True
        if changed:
            ticket.updated_at = now
            self._persist_ticket(ticket)

    def _expire_all_pending_approvals_unlocked(
        self, pending: list[str] | None = None
    ) -> None:
        if pending is None:
            pending = self._preflight_lease_approvals()
        for ticket_id in pending:
            self._expire_pending_approvals_unlocked(self._resolve(ticket_id))

    def _cancel_pending_approvals_unlocked_all(
        self, *, reason: str, expired_epoch: int | None = None
    ) -> None:
        pending = self._preflight_lease_approvals()
        if expired_epoch is not None and self._audit is not None:
            self._audit.log_required(
                "orchestrator_lease_expire", "-", {"epoch": expired_epoch}
            )
        for ticket_id in pending:
            self._cancel_pending_approvals_unlocked(
                self._resolve(ticket_id), reason=reason, persist=True
            )

    def _preflight_lease_approvals(self) -> list[str]:
        """Inspect the entire batch under the lease lock before any side effects."""
        pending = []
        for ticket_id in sorted(self._tickets.keys() | self._deferred_approval_ids):
            try:
                if ticket_id in self._pending_iteration_writes:
                    ticket = self._verified_iteration_write(ticket_id)
                elif ticket_id in self._deferred_paths:
                    ticket = self._read_deferred(
                        ticket_id, self._deferred_paths[ticket_id]
                    )
                    if ticket is None:
                        continue
                else:
                    ticket = self._tickets[ticket_id]
                self._check_approval_envelopes(ticket, strict_pending=True)
            except (
                ApprovalEnvelopeBindingError,
                MalformedApprovalEntryError,
                UnverifiedIterationWrite,
            ) as exc:
                logger.warning(
                    "Skipping %s during lease maintenance: %s", ticket_id, exc
                )
                continue
            if any(
                entry.get("status", "pending") == "pending"
                for entry in ticket.custom_fields.get("approval_requests", {}).values()
            ):
                pending.append(ticket_id)
        return pending

    def _pending_approval_requests_unlocked(
        self, ticket: Ticket
    ) -> list[ApprovalRequest]:
        raw = ticket.custom_fields.get("approval_requests", {})
        if not isinstance(raw, dict):
            return []
        pending: list[ApprovalRequest] = []
        for value in raw.values():
            if isinstance(value, dict):
                approval = ApprovalRequest.model_validate(value)
                if approval.status == "pending":
                    pending.append(approval)
        return pending

    def renew_orchestrator_lease(
        self, session_id: uuid.UUID, epoch: int, ttl_seconds: float
    ) -> OrchestratorLease:
        with self._lock:
            now = self._lease_now()
            current = self._read_orchestrator_lease()
            if (
                current is None
                or current.session_id != session_id
                or current.epoch != epoch
                or current.expires_at <= now
            ):
                raise PermissionError("orchestrator lease is not owned or has expired")
            lease = current.model_copy(
                update={
                    "renewed_at": now,
                    "expires_at": now + timedelta(seconds=ttl_seconds),
                }
            )
            self._write_orchestrator_lease(lease)
            self._audit_log(
                "orchestrator_lease_renew",
                "-",
                {"session_id": str(session_id), "epoch": epoch, "result": "renewed"},
            )
            return lease.model_copy()

    def release_orchestrator_lease(self, session_id: uuid.UUID, epoch: int) -> bool:
        with self._lock:
            current = self._read_orchestrator_lease()
            if (
                current is None
                or current.session_id != session_id
                or current.epoch != epoch
            ):
                self._audit_log(
                    "orchestrator_lease_release",
                    "-",
                    {
                        "session_id": str(session_id),
                        "epoch": epoch,
                        "result": "not_owner",
                    },
                )
                return False
            self._write_orchestrator_lease(None)
            self._audit_log(
                "orchestrator_lease_release",
                "-",
                {"session_id": str(session_id), "epoch": epoch, "result": "released"},
            )
            return True

    def _audit_log(self, mutation: str, ticket_id: str, data: dict) -> None:
        if self._audit is not None:
            self._audit.log(mutation, ticket_id, data)

    def _filesystem(self, ticket_id: str) -> AuditedFilesystem:
        """Return the ticket-owned mutation boundary without exposing host paths."""
        emit = (
            self._trace_store.insert_event_result
            if self._trace_store is not None
            else durable_filesystem_emitter()
        )
        return AuditedFilesystem(
            RootedPath(
                self._persist_dir.parent,
                "ticket",
                physical_prefix=self._persist_dir.name,
            ),
            ticket_id=ticket_id,
            emit=emit,
            critical=True,
        )

    def _mutation_event(
        self,
        ticket_id: str,
        mutation: str,
        *,
        rejected: bool = False,
        attributes: dict | None = None,
    ) -> TraceEventV1 | None:
        context = current_trace_context()
        if self._trace_store is None or context is None:
            return None
        child = child_context(context)
        return TraceEventV1(
            ticket_id=ticket_id,
            agent_id=context.agent_id,
            invocation_id=context.invocation_id,
            trace_id=child.trace_id,
            action_id=child.action_id,
            parent_action_id=child.parent_action_id,
            action=ActionDescriptor(type=ActionType.STATE, target=mutation),
            lifecycle=LifecycleDescriptor(
                state=LifecycleState.REJECTED if rejected else LifecycleState.COMPLETED
            ),
            duration_ms=0,
            outcome=OperationOutcome.REJECTED if rejected else OperationOutcome.SUCCESS,
            attributes=attributes,
        )

    def _trace_mutation(
        self,
        ticket_id: str,
        mutation: str,
        *,
        rejected: bool = False,
        attributes: dict | None = None,
    ) -> None:
        """Persist a state outcome under the request context when available."""
        try:
            event = self._mutation_event(
                ticket_id, mutation, rejected=rejected, attributes=attributes
            )
            if event is not None:
                self._trace_store.insert_event_result(event)
        except Exception:
            logger.exception("failed to persist state mutation trace")

    @staticmethod
    def _contains_kernel_reserved(value: object) -> bool:
        if isinstance(value, dict):
            return any(
                key
                in {"kernel_transitions", "kernel_change_intents", "approval_requests"}
                or TicketStore._contains_kernel_reserved(item)
                for key, item in value.items()
            )
        if isinstance(value, list):
            return any(TicketStore._contains_kernel_reserved(item) for item in value)
        return False

    @staticmethod
    def _validate_kernel_binding(ticket: Ticket, intent: dict) -> None:
        from agents.provisioning.kernel import (
            canonicalize_targets,
            current_kernel_step,
            require_full_coverage,
            step_kernel_hosts,
            unresolved_kernel_step_operation,
        )
        from providers.rhel_kernel import compute_intent_digest

        view = ticket.model_dump(mode="json")
        step = current_kernel_step(view)
        if ticket.status.value != "awaiting_provision" or step is None:
            raise ValueError("kernel action requires the current provisioning step")
        step_id, spec = step
        unresolved = unresolved_kernel_step_operation(
            view,
            step_id,
            exclude_intent_id=intent.get("intent_id"),
            hosts=intent.get("hosts", []),
            addresses=list(intent.get("addresses", {}).values()),
        )
        if unresolved:
            if unresolved.get("kind") == "reboot":
                raise ValueError("previous kernel reboot requires reconciliation")
            raise ValueError(
                "previous kernel operation requires reconciliation: "
                f"{unresolved.get('kind')} is {unresolved.get('state')}"
            )
        policy = ticket.custom_fields.get("directives", {}).get(
            "kernel_reboot_policy", "always"
        )
        if (
            policy not in ("always", "if_needed")
            or intent.get("reboot_policy") != policy
        ):
            raise ValueError("kernel reboot policy changed or is missing")
        if intent.get("step_id") != step_id or intent.get("kernel") != spec.to_dict():
            raise ValueError(
                "kernel intent no longer matches current step/specification"
            )
        cache: dict[str, frozenset[str]] = {}
        hosts = intent.get("hosts", [])
        allowed, refused, _, pins = canonicalize_targets(
            hosts, view, resolution_cache=cache
        )
        covered, _ = require_full_coverage(allowed, refused, view)
        plan_hosts = step_kernel_hosts(view)
        if plan_hosts is not None:
            selected, rejected, _, _ = canonicalize_targets(
                plan_hosts, view, resolution_cache=cache
            )
            plan_covered, _ = require_full_coverage(selected, rejected, view)
            covered = covered and plan_covered
        if not covered or set(hosts) != set(allowed) or intent.get("addresses") != pins:
            raise ValueError("kernel assigned targets or approved addresses changed")
        digest = compute_intent_digest(
            ticket.id,
            step_id,
            hosts,
            spec.to_dict(),
            intent.get("actions_required", []),
            pins,
            policy,
        )
        if digest != intent.get("intent_digest"):
            raise ValueError("kernel intent digest mismatch")

    def kernel_control(
        self,
        ticket_id: str,
        kind: str,
        record_id: str,
        expected_version: int,
        record: dict,
        *,
        session_id: uuid.UUID | None = None,
        epoch: int | None = None,
        claim_id: str | None = None,
        leader_only: bool = False,
        actor: str = "",
    ) -> dict:
        """Fenced, durable compare-and-swap for provisioning-owned evidence."""
        with self._lock:
            ticket = self._resolve(ticket_id)
            if (
                session_id is None
                or epoch is None
                or (not leader_only and not claim_id)
            ):
                raise ValueError("kernel control requires an active provisioning claim")
            self._validate_mutation_fence(
                ticket_id, session_id, epoch, claim_id, leader_only=leader_only
            )
            if leader_only != (kind == "dispatch_boots") or kind not in (
                "intent",
                "transition",
                "dispatch_boots",
            ):
                raise ValueError("unknown kernel control record kind")
            cleanup_update_in_guidance = (
                ticket.status.value == "awaiting_customer_guidance"
                and kind == "transition"
                and isinstance(record.get("repo_cleanup"), dict)
            )
            if (
                ticket.status.value != "awaiting_provision"
                and kind != "dispatch_boots"
                and not cleanup_update_in_guidance
            ):
                raise ValueError("kernel control requires awaiting_provision")
            field = (
                "kernel_change_intents" if kind == "intent" else "kernel_transitions"
            )
            container = ticket.custom_fields.get(field, {})
            records = container.get("records", {}) if kind == "intent" else container
            previous = records.get(record_id, {})
            if int(previous.get("record_version", 0)) != expected_version:
                raise ValueError("kernel record version conflict")
            candidate = deepcopy(record)
            if kind == "dispatch_boots":
                from agents.provisioning.host_state import valid_boot_id
                from providers.kernel_plan import preceding_kernel_step

                plan = ticket.custom_fields.get("execution_plan") or {}
                step = preceding_kernel_step(plan)
                if (
                    ticket.status.value != "executing_benchmark"
                    or not step
                    or str(step["id"]) != record_id
                    or not record
                ):
                    raise ValueError(
                        "dispatch probe requires the preceding benchmark kernel step"
                    )
                candidate = deepcopy(previous)
                for host, boot in record.items():
                    if host not in candidate.get("hosts", {}) or (
                        boot is not None and not valid_boot_id(boot)
                    ):
                        raise ValueError("invalid dispatch host or boot identity")
                    candidate["hosts"][host]["dispatch_boot_id"] = boot
            elif kind == "intent":
                if candidate.get("intent_id") != record_id:
                    raise ValueError("kernel intent identity mismatch")
                self._validate_kernel_binding(ticket, candidate)
                mutable = {
                    "progress",
                    "approval_request_id",
                    "updated_at",
                    "record_version",
                }
                if previous and {
                    k: v for k, v in candidate.items() if k not in mutable
                } != {k: v for k, v in previous.items() if k not in mutable}:
                    raise ValueError("kernel intent binding is immutable")
            else:
                from agents.provisioning.kernel import (
                    canonicalize_targets,
                    current_kernel_step,
                    require_full_coverage,
                    unresolved_kernel_step_operation,
                )
                from providers.rhel_kernel import (
                    host_reboot_pending,
                    host_verification_proved,
                    transition_state,
                )

                view = ticket.model_dump(mode="json")
                step = current_kernel_step(view)
                if (
                    step is None
                    or str(step[0]) != record_id
                    or candidate.get("kernel") != step[1].release
                    or candidate.get("kernel_spec") != step[1].to_dict()
                    or candidate.get("package", "kernel") != step[1].package
                ):
                    raise ValueError("kernel transition does not match current step")
                allowed, refused, _, pins = canonicalize_targets(
                    candidate.get("requested_hosts", []), view
                )
                covered, _ = require_full_coverage(allowed, refused, view)
                if not covered or candidate.get("addresses") != pins:
                    raise ValueError("kernel transition target binding mismatch")
                policy = ticket.custom_fields.get("directives", {}).get(
                    "kernel_reboot_policy", "always"
                )
                if candidate.get("reboot_policy") != policy or policy not in (
                    "always",
                    "if_needed",
                ):
                    raise ValueError("kernel transition policy mismatch")
                prior_cleanup = previous.get("repo_cleanup", {})
                next_cleanup = candidate.get("repo_cleanup", {})
                if next_cleanup != prior_cleanup:
                    if not isinstance(next_cleanup, dict) or next_cleanup.get(
                        "state"
                    ) not in {"started", "clean", "failed", "indeterminate"}:
                        raise ValueError("invalid repository cleanup state")
                    next_state = next_cleanup["state"]
                    prior_state = (
                        prior_cleanup.get("state")
                        if isinstance(prior_cleanup, dict)
                        else None
                    )
                    if next_state == "started":
                        if prior_state in {"started", "indeterminate"}:
                            raise ValueError(
                                "repository cleanup requires reconciliation"
                            )
                        unresolved = unresolved_kernel_step_operation(
                            view,
                            step[0],
                            hosts=candidate.get("requested_hosts", []),
                            addresses=list(candidate.get("addresses", {}).values()),
                        )
                        if unresolved:
                            raise ValueError(
                                "previous kernel operation requires reconciliation: "
                                f"{unresolved.get('kind')} is "
                                f"{unresolved.get('state')}"
                            )
                    elif prior_state != "started":
                        raise ValueError(
                            "repository cleanup result requires a started cleanup"
                        )
                changed_binding = previous and (
                    previous.get("kernel_spec") != candidate.get("kernel_spec")
                    or previous.get("reboot_policy") != policy
                )
                if changed_binding:
                    if any(
                        host_reboot_pending(r)
                        for r in previous.get("hosts", {}).values()
                    ):
                        raise ValueError(
                            "previous kernel reboot requires reconciliation"
                        )
                    candidate["previous_transitions"] = deepcopy(
                        previous.get("previous_transitions", [])
                    ) + [
                        {
                            k: v
                            for k, v in previous.items()
                            if k != "previous_transitions"
                        }
                    ]
                elif previous:
                    candidate["previous_transitions"] = deepcopy(
                        previous.get("previous_transitions", [])
                    )
                if previous.get("tuning_required"):
                    candidate["tuning_required"] = True
                for host, old in previous.get("hosts", {}).items():
                    if host_reboot_pending(old) and not changed_binding:
                        new = candidate.get("hosts", {}).get(host, {})
                        if new.get("pre_boot_id") != old.get("pre_boot_id"):
                            raise ValueError("issued reboot boot identity is immutable")
                        if new.get("reboot_attempt_id") != old.get("reboot_attempt_id"):
                            raise ValueError(
                                "issued reboot attempt identity is immutable"
                            )
                        # The pre-send checkpoint is provisional. Only the same
                        # attempt can retract it after SSH proves non-delivery.
                        attempt_id = (
                            old.get("reboot_attempt_id")
                            or f"{host}:{previous.get('approval_request_id')}"
                        )
                        non_delivery = (
                            old.get("state") == "rebooting"
                            and not old.get("rebooted")
                            and new.get("state") == "indeterminate"
                            and new.get("reboot_command_failed") is True
                            and new.get("reboot_issued") is False
                            and any(
                                i.get("id") == attempt_id and "issued" not in i
                                for i in previous.get("reboot_intents", [])
                            )
                            and any(
                                i.get("id") == attempt_id and i.get("issued") is False
                                for i in candidate.get("reboot_intents", [])
                            )
                        )
                        if (
                            not host_reboot_pending(new)
                            and not non_delivery
                            and not (
                                old.get("pre_boot_id")
                                and new.get("post_boot_id")
                                and old["pre_boot_id"] != new["post_boot_id"]
                            )
                        ):
                            raise ValueError("issued reboot remains unresolved")
                for evidence in candidate.get("hosts", {}).values():
                    if evidence.get("state") in ("verified", "already_verified") and (
                        evidence.get("observed_kernel") != step[1].release
                        or not evidence.get("post_boot_id")
                        or not host_verification_proved(evidence, policy)
                    ):
                        raise ValueError(
                            "verified kernel host lacks live boot evidence"
                        )
                if candidate.get("state") != transition_state(
                    candidate.get("hosts", {}), allowed
                ):
                    raise ValueError(
                        "kernel transition state does not match host evidence"
                    )
            candidate["record_version"] = expected_version + 1
            working = ticket.model_copy(deep=True)
            updated = deepcopy(records)
            updated[record_id] = candidate
            working.custom_fields[field] = (
                {"records": updated} if kind == "intent" else updated
            )
            working.updated_at = datetime.now(timezone.utc)
            self._persist_iteration_ticket(working)
            self._audit_log(
                "kernel_control",
                ticket_id,
                {
                    "actor": actor,
                    "kind": kind,
                    "record_id": record_id,
                    "record_version": expected_version + 1,
                },
            )
            self._trace_mutation(ticket_id, "kernel_control")
            return deepcopy(candidate)

    def create_ticket(
        self,
        request: CreateTicketRequest,
        *,
        created_by: str = "",
        owners: list[str] | None = None,
    ) -> Ticket:
        with self._lock:
            self._global_seq += 1
            custom_fields = dict(request.custom_fields)
            if "host_bindings" in custom_fields:
                raise ValueError("host_bindings is an application-owned registry")
            if "provisioning_host_snapshot" in custom_fields:
                raise ValueError("Provisioning host snapshots are server-owned")
            if "foreman_reinstall_state" in custom_fields:
                raise ValueError("Foreman reinstall checkpoints are server-owned")
            if has_tuning_fields(custom_fields) or self._contains_kernel_reserved(
                custom_fields
            ):
                raise ValueError("kernel control and approval fields are server-owned")
            if ITERATION_BUDGET_FIELD in custom_fields:
                raise ValueError("iteration budget records are reserved")
            protected = _VALIDATION_RESERVED_FIELDS.intersection(custom_fields)
            if protected:
                raise ValueError("benchmark validation fields are reserved")
            verbatim_errors = validate_verbatim_targets(request.description)
            if verbatim_errors:
                # An unsupported agent:<target> fence is stored verbatim by the
                # parser but delivered to no agent, silently discarding the
                # author's guidance. Reject at ingestion with an actionable
                # message so the author can fix the fence and resubmit.
                raise ValueError("; ".join(verbatim_errors))
            verbatim = parse_verbatim_directives(request.description)
            if verbatim:
                custom_fields["verbatim_directives"] = verbatim
            ticket = Ticket(
                id=f"PERF-{uuid.uuid4().hex[:8].upper()}",
                summary=request.summary,
                description=request.description,
                custom_fields=custom_fields,
                status=TicketStatus.NEW,
                transition_seq=self._global_seq,
                created_by=created_by,
                owners=list(owners) if owners else [],
            )
            self._tickets[ticket.id] = ticket
            self._register_ticket_id(ticket.id)
            self._persist_ticket(ticket)
            self._audit_log(
                "create_ticket",
                ticket.id,
                {"summary": ticket.summary[:200]},
            )
            self._trace_mutation(ticket.id, "create_ticket")
            return ticket.model_copy()

    def _resolve(self, ticket_id: str) -> Ticket:
        """Look up a ticket, loading from disk if deferred.

        Must be called under self._lock.  Raises TicketNotFound
        if the ticket doesn't exist in memory or on disk.
        """
        if ticket_id in self._pending_iteration_writes:
            self._reconcile_iteration_write(ticket_id)
        ticket = self._tickets.get(ticket_id)
        if ticket is None and ticket_id in self._deferred_paths:
            ticket = self._load_deferred(ticket_id)
        if ticket is None:
            raise TicketNotFound(f"Ticket {ticket_id} not found")
        if "approval_requests" in ticket.custom_fields:
            self._validate_pending_approval_envelopes(ticket)
            for key, entry in ticket.custom_fields["approval_requests"].items():
                if isinstance(entry, dict) and "audit_pending" in entry:
                    try:
                        self._record_approval_requested(ticket, key)
                    except MalformedApprovalEnvelopeError:
                        # Keep the marker readable for inspection and rejection by consumers.
                        continue
                    ticket = self._tickets[ticket_id]
            return self._upgrade_legacy_automatic_approvals(ticket)
        return ticket

    def get_ticket(self, ticket_id: str) -> Ticket:
        with self._lock:
            return self._resolve(ticket_id).model_copy()

    def count_by_status(self) -> dict[str, int]:
        """Return ticket counts per status without copying tickets."""
        with self._lock:
            counts: dict[str, int] = {}
            for ticket in self._tickets.values():
                key = ticket.status.value
                counts[key] = counts.get(key, 0) + 1
            # Count deferred (terminal) tickets without loading them
            if self._deferred_paths:
                # All deferred tickets are terminal (closed)
                closed_key = TicketStatus.CLOSED.value
                counts[closed_key] = counts.get(closed_key, 0) + len(
                    self._deferred_paths
                )
            return counts

    def list_tickets(
        self,
        status: TicketStatus | None = None,
        *,
        exclude_status: Collection[TicketStatus] = (),
        skip_misbound: bool = False,
        skipped: list[dict[str, str]] | None = None,
    ) -> list[Ticket]:
        """List tickets with pending approval audit markers validated.

        Read paths never repair or clear a pending marker.  A marker bound to
        another ticket or approval raises ApprovalEnvelopeBindingError unless
        ``skip_misbound`` is set, in which case that ticket is excluded from
        the result and a warning is logged so aggregate views do not fail.
        """
        with self._lock:
            selected = set(TicketStatus) if status is None else {status}
            selected.difference_update(exclude_status)
            tickets = list(self._tickets.values())
            if selected & TERMINAL_STATUSES:
                for tid in list(self._deferred_paths):
                    deferred = self._load_deferred(tid, read_only=True)
                    if deferred is not None:
                        tickets.append(deferred)
            readable: list[Ticket] = []
            for ticket in tickets:
                if ticket.status not in selected:
                    continue
                try:
                    self._validate_pending_approval_envelopes(
                        ticket, strict_pending=skip_misbound
                    )
                except (
                    ApprovalEnvelopeBindingError,
                    MalformedApprovalEntryError,
                ) as exc:
                    if not skip_misbound:
                        raise
                    if skipped is not None:
                        skipped.append(
                            {
                                "id": ticket.id,
                                "approval_request_id": exc.approval_id,
                                "reason": exc.reason_code,
                            }
                        )
                    signature = (exc.approval_id, exc.kind, exc.field, exc.reason_code)
                    if self._warned_misbound.get(ticket.id) != signature:
                        logger.warning("Excluding %s from listing: %s", ticket.id, exc)
                        self._warned_misbound[ticket.id] = signature
                    continue
                readable.append(ticket)
            return [t.model_copy() for t in readable]

    def find_open_webhook_dedup(self, trigger_source: str, key: str) -> str | None:
        # Only closed tickets can be deferred. Dedup ownership survives a
        # damaged approval on the same open ticket.
        with self._lock:
            for ticket in self._tickets.values():
                fields = ticket.custom_fields
                if (
                    ticket.status != TicketStatus.CLOSED
                    and fields.get("trigger_source") == trigger_source
                    and (fields.get("webhook_dedup_key") or fields.get("dedup_key"))
                    == key
                ):
                    return ticket.id
        return None

    def list_ticket_claim_reconciliation_page(
        self,
        *,
        after_id: str | None = None,
        limit: int = 100,
        scan_limit: int = 1000,
    ) -> tuple[list[dict[str, object]], str | None, bool]:
        """Return a bounded page of closed tickets that still carry a claim."""
        if limit <= 0:
            raise ValueError("limit must be positive")
        scan_limit = max(limit, scan_limit)
        with self._lock:
            start = bisect_right(self._ticket_ids, after_id) if after_id else 0
            ticket_ids = self._ticket_ids[start : start + scan_limit]
            active_records = {
                ticket_id: (
                    ticket.status.value,
                    ticket.custom_fields.get("claim"),
                    ticket.custom_fields.get("deposed_claim_reconciliation"),
                )
                for ticket_id in ticket_ids
                if (ticket := self._tickets.get(ticket_id)) is not None
            }
            deferred_paths = {
                ticket_id: self._deferred_paths.get(ticket_id)
                for ticket_id in ticket_ids
                if ticket_id not in active_records
            }
            unreadable_paths = {
                ticket_id: self._unreadable_ticket_paths.get(ticket_id)
                for ticket_id in deferred_paths
                if deferred_paths[ticket_id] is None
            }

        tickets: list[dict[str, object]] = []
        read_errors = False
        retained_bytes = 0
        scan_bytes = 0
        scan_budget = max(
            self.MAX_CLAIM_RECONCILIATION_SCAN_BYTES,
            self.MAX_CLAIM_RECONCILIATION_RECORD_BYTES,
        )
        for index, ticket_id in enumerate(ticket_ids):
            record = active_records.get(ticket_id)
            if record is not None:
                status, claim, marker = record
            else:
                path = deferred_paths.get(ticket_id)
                if path is None:
                    read_errors = True
                    logger.error(
                        "Ticket %s has no readable active or deferred record%s",
                        ticket_id,
                        (
                            f" (path: {unreadable_paths[ticket_id]})"
                            if unreadable_paths.get(ticket_id) is not None
                            else ""
                        ),
                    )
                    continue
                try:
                    with path.open("rb") as handle:
                        record_bytes = os.fstat(handle.fileno()).st_size
                        if record_bytes > self.MAX_CLAIM_RECONCILIATION_RECORD_BYTES:
                            raise ValueError(
                                "ticket record exceeds claim reconciliation size limit"
                            )
                        if scan_bytes + record_bytes > scan_budget:
                            logger.warning(
                                "Claim reconciliation scan budget reached before %s",
                                ticket_id,
                            )
                            cursor = ticket_ids[index - 1] if index else None
                            return tickets, cursor, read_errors
                        scan_bytes += record_bytes
                        payload = handle.read(record_bytes)
                    if len(payload) != record_bytes:
                        raise ValueError(
                            "ticket record changed while claim reconciliation read it"
                        )
                    raw = payload.decode("utf-8")
                    status, _ = self._extract_ticket_metadata(raw)
                    if status != TicketStatus.CLOSED.value:
                        raise ValueError(
                            f"deferred ticket has invalid status {status!r}"
                        )
                    document = json.loads(raw)
                    if not isinstance(document, dict):
                        raise ValueError("ticket document is not an object")
                    if document.get("id") != ticket_id:
                        raise ValueError("ticket ID does not match filename")
                    custom_fields = document.get("custom_fields", {})
                    if not isinstance(custom_fields, dict):
                        raise ValueError("ticket custom_fields is not an object")
                    claim = custom_fields.get("claim")
                    marker = custom_fields.get("deposed_claim_reconciliation")
                except (OSError, TypeError, UnicodeError, ValueError):
                    read_errors = True
                    logger.exception("Failed to inspect deferred ticket %s", ticket_id)
                    continue
            if status != TicketStatus.CLOSED.value:
                continue
            if claim is None:
                continue
            fields: dict[str, object] = {
                "claim": self._project_claim_reconciliation_claim(claim)
            }
            if marker is not None:
                fields["deposed_claim_reconciliation"] = (
                    self._project_claim_reconciliation_marker(marker)
                )
            ticket = {
                "id": ticket_id,
                "status": status,
                "custom_fields": fields,
            }
            ticket_bytes = len(
                json.dumps(ticket, separators=(",", ":")).encode("utf-8")
            )
            if ticket_bytes > self.MAX_CLAIM_RECONCILIATION_PAGE_BYTES:
                read_errors = True
                logger.error(
                    "Reconciliation response record for %s exceeds page budget",
                    ticket_id,
                )
                continue
            if (
                tickets
                and retained_bytes + ticket_bytes
                > self.MAX_CLAIM_RECONCILIATION_PAGE_BYTES
            ):
                return tickets, ticket_ids[index - 1], read_errors
            tickets.append(ticket)
            retained_bytes += ticket_bytes
            if len(tickets) >= limit:
                more_records_known = index + 1 < len(ticket_ids)
                if more_records_known or len(ticket_ids) == scan_limit:
                    return tickets, ticket_id, read_errors
                return tickets, None, read_errors
        if len(ticket_ids) == scan_limit:
            return tickets, ticket_ids[-1], read_errors
        return tickets, None, read_errors

    def get_cached_usage_summary(self, ticket_id: str) -> dict | None:
        """Return the persisted usage snapshot for a closed ticket, if present."""
        with self._lock:
            ticket = self._resolve(ticket_id)
            cached = ticket.custom_fields.get("_usage_summary")
            return dict(cached) if isinstance(cached, dict) else None

    def invalidate_cached_usage_summary(self, ticket_id: str) -> None:
        """Drop a closed-ticket snapshot when late usage arrives."""
        with self._lock:
            try:
                ticket = self._resolve(ticket_id)
            except TicketNotFound:
                return
            if "_usage_summary" not in ticket.custom_fields:
                return
            ticket.custom_fields.pop("_usage_summary", None)
            self._persist_ticket(ticket)

    def _snapshot_closed_ticket_usage(self, ticket: Ticket) -> None:
        """Add a derived usage snapshot to the terminal ticket write.

        This runs only as part of a real close mutation. Dashboard reads must
        never create ticket writes or filesystem trace records.
        """
        if self._event_bus is None:
            return
        get_usage_events = getattr(self._event_bus, "get_usage_events", None)
        if not callable(get_usage_events):
            return
        try:
            ticket.custom_fields["_usage_summary"] = summarize_usage_events(
                get_usage_events(ticket.id)
            )
        except Exception:
            logger.exception("Failed to snapshot usage for closed ticket %s", ticket.id)

    def transition_ticket(
        self,
        ticket_id: str,
        request: TransitionRequest,
        triggered_by: str = "system",
        session_id: uuid.UUID | None = None,
        epoch: int | None = None,
        claim_id: str | None = None,
        reviewer_authorized: bool = False,
        leader_only: bool = False,
    ) -> Ticket:
        with self._lock:
            ticket = self._resolve(ticket_id)
            self._validate_mutation_fence(
                ticket_id, session_id, epoch, claim_id, leader_only=leader_only
            )

            new_status = request.status
            current = ticket.status

            if current == TicketStatus.AWAITING_CUSTOMER_GUIDANCE:
                if new_status == TicketStatus.AWAITING_TEARDOWN:
                    allowed = [TicketStatus.AWAITING_TEARDOWN]
                    # Atomically mark the abort and retire the
                    # execution plan so _advance_plan and resumed
                    # agents see the marker immediately.
                    ticket.custom_fields["abort_requested"] = {
                        "requested_at": datetime.now(
                            timezone.utc,
                        ).isoformat(),
                    }
                    view = normalize_comparison_steps(
                        ticket.custom_fields.get("execution_plan")
                    )
                    if view.current_step is not None:
                        view.current_step["status"] = "aborted"
                elif ticket.custom_fields.get("imported_fixture"):
                    if not request.reviewed_resume:
                        self._trace_mutation(
                            ticket_id,
                            "transition_ticket",
                            rejected=True,
                            attributes={"reason": "imported_fixture_requires_review"},
                        )
                        raise InvalidTransition(
                            "Imported fixture requires reviewed_resume=true before "
                            "it can become executable"
                        )
                    if not reviewer_authorized:
                        self._trace_mutation(
                            ticket_id,
                            "transition_ticket",
                            rejected=True,
                            attributes={"reason": "reviewer_authorization_required"},
                        )
                        raise InvalidTransition(
                            "Imported fixture resume requires an authorized "
                            "service or administrator reviewer"
                        )
                    # Imported fixtures intentionally have no previous status.
                    # A reviewed operator must explicitly re-enter the normal
                    # pipeline at triage rather than accidentally resuming a
                    # copied in-progress operation.
                    allowed = [
                        TicketStatus.TRIAGE_PENDING,
                        TicketStatus.AWAITING_CUSTOMER_GUIDANCE,
                    ]
                elif ticket.previous_status is None:
                    raise InvalidTransition(
                        "Cannot resume from AWAITING_CUSTOMER_GUIDANCE: no previous status"
                    )
                else:
                    # Allow resuming to previous status, its forward
                    # transitions, and any earlier pipeline status
                    # so the user can re-route (e.g., back to
                    # awaiting_hardware after a handoff failure).
                    allowed = list(VALID_TRANSITIONS.get(ticket.previous_status, []))
                    allowed.append(TicketStatus.AWAITING_CUSTOMER_GUIDANCE)
                    allowed.append(ticket.previous_status)
                    for s in [
                        TicketStatus.TRIAGE_PENDING,
                        TicketStatus.AWAITING_HARDWARE,
                        TicketStatus.AWAITING_PROVISION,
                        TicketStatus.EXECUTING_BENCHMARK,
                        TicketStatus.AWAITING_REVIEW,
                    ]:
                        if s not in allowed:
                            allowed.append(s)
            else:
                allowed = VALID_TRANSITIONS.get(current, [])

            if new_status not in allowed:
                self._trace_mutation(
                    ticket_id,
                    "transition_ticket",
                    rejected=True,
                    attributes={
                        "old_state": current.value,
                        "new_state": new_status.value,
                    },
                )
                raise InvalidTransition(
                    f"Cannot transition from {current.value} to {new_status.value}. "
                    f"Allowed: {[s.value for s in allowed]}"
                )

            if request.reviewed_resume and ticket.custom_fields.get("imported_fixture"):
                ticket.custom_fields["imported_fixture_reviewed"] = {
                    "reviewed_at": datetime.now(timezone.utc).isoformat(),
                    "reviewed_by": triggered_by,
                }

            cleared_stale_fields: list[str] = []
            if new_status == TicketStatus.AWAITING_CUSTOMER_GUIDANCE:
                if current != TicketStatus.AWAITING_CUSTOMER_GUIDANCE:
                    ticket.previous_status = current
            else:
                # A benchmark agent may be waiting for a natural-language
                # response to an approval request.  Resuming the agent to
                # deliver that response must not cancel the pending immutable
                # capability; the agent will interpret the reply and resolve
                # it through the approval API.  Other transitions (including
                # abort/teardown) still retire pending approvals.
                preserve_pending_approval = (
                    new_status == ticket.previous_status
                    and bool(self._pending_approval_requests_unlocked(ticket))
                )
                ticket.previous_status = None
                if not preserve_pending_approval:
                    self._cancel_pending_approvals_unlocked(
                        ticket,
                        reason="ticket resumed without resolving approval",
                    )

                # When resuming from HITL guidance back into the
                # pipeline, clear cached provisioning results so
                # deterministic resolution steps re-run against
                # updated directives. Keep resource allocation
                # metadata intact: teardown still needs the old
                # provider identity until an agent confirms release.
                # See #1162.
                if (
                    current == TicketStatus.AWAITING_CUSTOMER_GUIDANCE
                    and new_status
                    in {
                        TicketStatus.TRIAGE_PENDING,
                        TicketStatus.AWAITING_HARDWARE,
                        TicketStatus.PREPARING_PLATFORM,
                        TicketStatus.AWAITING_PROVISION,
                        TicketStatus.EXECUTING_BENCHMARK,
                    }
                ):
                    _STALE_PIPELINE_FIELDS = (
                        "jumpstarter_flash",
                        "platform_ready",
                    )
                    for field in _STALE_PIPELINE_FIELDS:
                        if field in ticket.custom_fields:
                            del ticket.custom_fields[field]
                            cleared_stale_fields.append(field)
                    if cleared_stale_fields:
                        self._trace_mutation(
                            ticket_id,
                            "clear_stale_pipeline_fields",
                            attributes={"cleared_fields": cleared_stale_fields},
                        )

            if (
                current == TicketStatus.EXECUTING_BENCHMARK
                and new_status == TicketStatus.AWAITING_PROVISION
            ):
                from agents.provisioning.host_state import blocking, gate_for_ticket
                from providers.kernel_plan import preceding_kernel_step

                plan = ticket.custom_fields.get("execution_plan") or {}
                step = preceding_kernel_step(plan)
                transition = (
                    (ticket.custom_fields.get("kernel_transitions") or {}).get(
                        str(step["id"]), {}
                    )
                    if step
                    else {}
                )
                dispatch_blocked = any(
                    "dispatch_boot_id" in record
                    and record["dispatch_boot_id"] != record.get("post_boot_id")
                    for record in transition.get("hosts", {}).values()
                )
                if step and (
                    dispatch_blocked
                    or blocking(gate_for_ticket(ticket.custom_fields, step["id"]))
                ):
                    view = normalize_comparison_steps(plan)
                    view.steps[view.current_index]["status"] = "pending"
                    plan["current_step"] = view.cursor_for_index(view.steps.index(step))
                    step["status"] = "in_progress"
                    ticket.custom_fields["provisioning_complete"] = False

            old_status = current.value
            ticket.status = new_status
            ticket.status_trail.append(new_status.value)
            ticket.updated_at = datetime.now(timezone.utc)
            self._global_seq += 1
            ticket.transition_seq = self._global_seq
            if new_status == TicketStatus.CLOSED:
                self._snapshot_closed_ticket_usage(ticket)

            if request.comment:
                ticket.comments.append(
                    Comment(
                        id=uuid.uuid4().hex[:8],
                        author="system",
                        body=request.comment,
                    )
                )

            self._persist_ticket(ticket)
            self._audit_log(
                "transition_ticket",
                ticket_id,
                {
                    "old_status": old_status,
                    "new_status": new_status.value,
                    "comment": request.comment,
                    "cleared_stale_fields": cleared_stale_fields,
                },
            )
            self._trace_mutation(
                ticket_id,
                "transition_ticket",
                attributes={"old_state": old_status, "new_state": new_status.value},
            )

            # Emit transition event so the dashboard
            # Emit status_change for the dashboard breadcrumb
            # trail. This is the authoritative record of state
            # transitions — one event per transition, emitted
            # at the point where state actually changes.
            # Agents separately emit "transition" events with
            # additional context (agent name, reasoning) for
            # the live feed. The UI uses status_change for
            # breadcrumbs and transition for the feed.
            if self._event_bus:
                try:
                    self._event_bus.emit(
                        ticket_id,
                        triggered_by,
                        "status_change",
                        {
                            "from": old_status,
                            "to": new_status.value,
                            "comment": request.comment or "",
                        },
                    )
                except Exception as e:
                    logger.exception(f"[store] Failed to emit status_change event: {e}")

            if new_status == TicketStatus.CLOSED and self._trace_store is not None:
                try:
                    self._trace_store.migrate_ticket_traces(ticket_id)
                except Exception as e:
                    logger.exception(
                        f"[store] Failed to migrate traces for closed ticket {ticket_id}: {e}"
                    )

            return ticket.model_copy()

    @staticmethod
    def _iteration_agent(ticket: Ticket, requested: str | None = None) -> str:
        if requested is not None:
            if requested not in STATUS_AGENT_MAP.values():
                raise ValueError("unknown iteration-budget agent type")
            return requested
        status = (
            ticket.previous_status
            if ticket.status == TicketStatus.AWAITING_CUSTOMER_GUIDANCE
            else ticket.status
        )
        agent = STATUS_AGENT_MAP.get(status.value if status else "")
        if agent is None:
            raise ValueError("ticket has no agent to receive additional iterations")
        return agent

    @staticmethod
    def _add_iteration_allowance(
        fields: dict,
        budget: dict,
        agent_type: str,
        additional: int,
        configured_agent_limits: dict[str, int],
        configured_global_limit: int,
    ) -> None:
        limits = budget.setdefault("agent_limits", {})
        baseline = (
            0
            if fields.get("investigation_ledger") or fields.get("anomaly_context")
            else configured_agent_limits[agent_type]
        )
        current = iteration_limit(
            limits.get(agent_type, baseline),
            "agent iteration limit",
        )
        global_limit = iteration_limit(
            fields.get("global_max_iterations_override", configured_global_limit),
            "global iteration limit",
        )
        limits[agent_type] = current + additional if current else 0
        fields["global_max_iterations_override"] = (
            global_limit + additional if global_limit else 0
        )
        budget["legacy_total"] += additional
        fields["max_iterations_override"] = budget["legacy_total"]

    def _iteration_budget_fields(
        self,
        ticket: Ticket,
        configured_agent_limits: dict[str, int],
        configured_global_limit: int,
    ) -> tuple[dict, dict]:
        """Materialize a pre-upgrade pending scalar once, preserving its target."""
        fields = deepcopy(ticket.custom_fields)
        budget = fields.get(ITERATION_BUDGET_FIELD)
        if budget is not None:
            if not isinstance(budget, dict):
                raise ValueError("invalid iteration budget record")
            return fields, budget
        budget = {"agent_limits": {}, "receipts": {}, "legacy_total": 0}
        fields[ITERATION_BUDGET_FIELD] = budget
        legacy = fields.get("max_iterations_override")
        if legacy is not None:
            legacy = iteration_limit(legacy, "max_iterations_override")
            agent = self._iteration_agent(ticket)
            if legacy == 0:
                budget["agent_limits"][agent] = 0
            else:
                self._add_iteration_allowance(
                    fields,
                    budget,
                    agent,
                    legacy,
                    configured_agent_limits,
                    configured_global_limit,
                )
        return fields, budget

    def _verified_iteration_write(self, ticket_id: str) -> Ticket:
        candidate, _ = self._pending_iteration_writes[ticket_id]
        try:
            persisted = Ticket.model_validate_json(
                (self._persist_dir / f"{ticket_id}.json").read_text(encoding="utf-8")
            )
        except ValueError as exc:
            raise UnverifiedIterationWrite(
                f"invalid durable ticket {ticket_id}"
            ) from exc
        except OSError as exc:
            raise UnverifiedIterationWrite(str(exc)) from exc
        if persisted != candidate and persisted != self._tickets[ticket_id]:
            raise UnverifiedIterationWrite(
                "cannot verify an ambiguous iteration allowance write"
            )
        return persisted

    def _reconcile_iteration_write(self, ticket_id: str) -> None:
        """Resolve an ambiguous replacement before any later ticket mutation."""
        candidate, on_commit = self._pending_iteration_writes[ticket_id]
        persisted = self._verified_iteration_write(ticket_id)
        if persisted == candidate:
            self._tickets[ticket_id] = candidate
        del self._pending_iteration_writes[ticket_id]
        if persisted == candidate and on_commit:
            on_commit()

    def _persist_iteration_ticket(
        self, ticket: Ticket, *, on_commit: Callable[[], None] | None = None
    ) -> None:
        # A filesystem audit failure can happen after replacement. Verify disk
        # before allowing a later grant to overwrite a possibly committed one.
        self._pending_iteration_writes[ticket.id] = ticket, on_commit
        try:
            self._persist_ticket(ticket, require_durable=True)
        except Exception:
            try:
                self._reconcile_iteration_write(ticket.id)
            except Exception:
                logger.exception(
                    "Iteration allowance write remains ambiguous for %s", ticket.id
                )
            raise
        self._tickets[ticket.id] = ticket
        del self._pending_iteration_writes[ticket.id]
        if on_commit:
            on_commit()

    def extend_iterations(
        self,
        ticket_id: str,
        additional_iterations: int,
        request_id: str,
        *,
        configured_agent_limits: dict[str, int],
        configured_global_limit: int,
        agent_type: str | None = None,
        make_unlimited: bool = False,
        session_id: uuid.UUID | None = None,
        epoch: int | None = None,
        claim_id: str | None = None,
        leader_only: bool = False,
    ) -> Ticket:
        """Atomically grant one agent and the ticket the same extra allowance.

        Receipts bind retries to their original agent even if the ticket has
        moved to another phase. Zero permits migration of legacy pending grants.
        """
        additional = iteration_limit(additional_iterations, "additional_iterations")
        if not isinstance(make_unlimited, bool):
            raise ValueError("make_unlimited must be boolean")
        if make_unlimited and additional:
            raise ValueError("make_unlimited requires zero additional_iterations")
        if not isinstance(request_id, str) or not request_id or len(request_id) > 128:
            raise ValueError("request_id must contain between 1 and 128 characters")
        with self._lock:
            ticket = self._resolve(ticket_id)
            self._validate_mutation_fence(
                ticket_id, session_id, epoch, claim_id, leader_only=leader_only
            )
            prior = ticket.custom_fields.get(ITERATION_BUDGET_FIELD, {})
            receipt = prior.get("receipts", {}).get(request_id)
            if receipt is not None:
                if (
                    receipt["additional_iterations"] != additional
                    or receipt.get("make_unlimited", False) != make_unlimited
                    or (agent_type is not None and receipt["agent_type"] != agent_type)
                ):
                    raise ValueError(
                        "request_id already identifies another iteration grant"
                    )
                return ticket.model_copy(deep=True)
            ticket = ticket.model_copy(deep=True)
            fields, budget = self._iteration_budget_fields(
                ticket, configured_agent_limits, configured_global_limit
            )
            agent = self._iteration_agent(ticket, agent_type)
            if ticket.status in TERMINAL_STATUSES:
                raise ValueError("cannot extend a terminal ticket")
            if make_unlimited:
                budget["agent_limits"][agent] = 0
            elif additional:
                self._add_iteration_allowance(
                    fields,
                    budget,
                    agent,
                    additional,
                    configured_agent_limits,
                    configured_global_limit,
                )
            budget["receipts"][request_id] = {
                "agent_type": agent,
                "additional_iterations": additional,
                "make_unlimited": make_unlimited,
            }
            ticket.custom_fields = fields
            ticket.updated_at = datetime.now(timezone.utc)
            self._persist_iteration_ticket(ticket)
            details = {
                "agent_type": agent,
                "additional_iterations": additional,
                "request_id": request_id,
                "make_unlimited": make_unlimited,
            }
            self._audit_log("extend_iterations", ticket_id, details)
            self._trace_mutation(ticket_id, "extend_iterations", attributes=details)
            return ticket.model_copy(deep=True)

    def record_harness_installs(
        self,
        ticket_id: str,
        records: list[dict],
        *,
        session_id: uuid.UUID | None = None,
        epoch: int | None = None,
    ) -> Ticket:
        """Record which hosts THIS ticket installed a harness on (#1382).

        Only this server-owned provenance authorizes harness removal at
        teardown — a ticket that never installed the harness must never
        remove it. Written exclusively through the dedicated service API;
        the generic fields PATCH rejects the field. Each record is
        {host, harness, install_path}; entries merge per host so repeated
        provisioning calls are idempotent.
        """
        with self._lock:
            ticket = self._resolve(ticket_id)
            self._validate_claim_fence(session_id, epoch, ticket_id)
            validated: list[tuple[str, str, str]] = []
            for record in records:
                host = str(record.get("host") or "").strip()
                harness = str(record.get("harness") or "").strip()
                if not host or not harness:
                    raise ValueError("harness install records require host and harness")
                validated.append((host, harness, str(record.get("install_path") or "")))

            working = ticket.model_copy(deep=True)
            provenance = working.custom_fields.get(_HARNESS_PROVENANCE_FIELD)
            if not isinstance(provenance, dict):
                provenance = {}
            for host, harness, install_path in validated:
                provenance[host] = {
                    "harness": harness,
                    "install_path": install_path,
                    "installed_by_ticket": ticket_id,
                    "recorded_at": datetime.now(timezone.utc).isoformat(),
                }
            working.custom_fields[_HARNESS_PROVENANCE_FIELD] = provenance
            working.updated_at = datetime.now(timezone.utc)
            self._persist_ticket(working, require_durable=True)
            self._tickets[ticket.id] = working
            self._audit_log(
                "harness_installs_recorded",
                ticket_id,
                {"hosts": sorted(provenance), "records": len(records)},
            )
            self._trace_mutation(
                ticket_id,
                "harness_installs_recorded",
                attributes={"hosts": sorted(host for host, _, _ in validated)},
            )
            return working.model_copy(deep=True)

    def update_fields(
        self,
        ticket_id: str,
        fields: dict,
        session_id: uuid.UUID | None = None,
        epoch: int | None = None,
        claim_id: str | None = None,
        leader_only: bool = False,
        iteration_limits: tuple[dict[str, int], int] | None = None,
        require_unsuperseded_validation_id: str | None = None,
        expected_execution_plan: dict | None = None,
        expected_comparison_evidence: dict | None = None,
        expected_contract_versions: dict | None = None,
        append_evidence: dict | None = None,
    ) -> Ticket:
        with self._lock:
            ticket = self._resolve(ticket_id)
            if "host_bindings" in fields:
                raise ValueError(
                    "host_bindings is application-owned; use the conditional "
                    "host-bindings operation"
                )
            self._validate_mutation_fence(
                ticket_id, session_id, epoch, claim_id, leader_only=leader_only
            )
            if "directives" in fields:
                # Generic field writers may narrow permissions but cannot
                # grant new installation rights or discard a kernel restriction.
                for role, kernel in (
                    ("controller", False),
                    ("target", False),
                    ("target", True),
                ):
                    if package_policy.restriction(
                        ticket.custom_fields, role, planned_kernel=kernel
                    ) and not package_policy.restriction(
                        fields, role, planned_kernel=kernel
                    ):
                        raise ValueError(
                            "Generic field updates cannot widen package_mutation permissions. "
                            "To relax a restriction or restore the default, create a new ticket "
                            "with the intended policy."
                        )
            if ticket.custom_fields.get("host_bindings_launch_fence") and {
                "crucible_controller_context",
                "ssh_hardware_ips",
                "assigned_hardware_ips",
            }.intersection(fields):
                raise ValueError(
                    "controller assignment fields are fenced during benchmark launch"
                )
            if (
                expected_execution_plan is not None
                and ticket.custom_fields.get("execution_plan")
                != expected_execution_plan
            ):
                raise ExecutionPlanChangedError(
                    "execution plan changed before the comparison step could be "
                    "committed"
                )
            if require_unsuperseded_validation_id is not None:
                manifest = self._validation_manifest(ticket)
                validation = manifest["records"].get(require_unsuperseded_validation_id)
                superseded = any(
                    isinstance(record, dict)
                    and record.get("record_type") == "supersession"
                    and record.get("supersedes_validation_id")
                    == require_unsuperseded_validation_id
                    for record in manifest["records"].values()
                )
                if (
                    not isinstance(validation, dict)
                    or validation.get("record_type", "validation") != "validation"
                    or superseded
                ):
                    raise ValidationSupersededError(
                        "the executed benchmark validation was superseded before "
                        "the comparison step could be committed"
                    )
            if expected_comparison_evidence is not None:
                current_evidence = {
                    name: ticket.custom_fields.get(name)
                    for name in (
                        "benchmark_execution_validation_id",
                        "run_id",
                        "benchmark_status",
                    )
                }
                if current_evidence != expected_comparison_evidence:
                    raise ComparisonEvidenceChangedError(
                        "comparison execution evidence changed after its durable "
                        "receipt was read"
                    )
            if self._contains_kernel_reserved(fields) or self._contains_kernel_reserved(
                append_evidence
            ):
                raise ValueError("kernel control and approval fields are server-owned")
            for checkpoint, status, owner in (
                (
                    "foreman_reinstall_state",
                    TicketStatus.PREPARING_PLATFORM,
                    "platform",
                ),
                (
                    "provisioning_host_snapshot",
                    TicketStatus.AWAITING_PROVISION,
                    "provisioning",
                ),
            ):
                if checkpoint not in fields:
                    continue
                claim = ticket.custom_fields.get("claim")
                if (
                    session_id is None
                    or epoch is None
                    or not claim_id
                    or leader_only
                    or ticket.status != status
                    or not isinstance(claim, dict)
                    or claim.get("status") != status.value
                ):
                    raise ValueError(f"{checkpoint} requires an active {owner} claim")
            evidence_write = has_tuning_fields(fields) or bool(append_evidence)
            if evidence_write and (
                not claim_id
                or session_id is None
                or epoch is None
                or leader_only
                or ticket.status != TicketStatus.AWAITING_PROVISION
            ):
                raise ValueError(
                    "tuning evidence requires an active provisioning claim"
                )
            if evidence_write or expected_contract_versions:
                fields = apply_tuning_updates(
                    ticket.custom_fields,
                    fields,
                    expected_contract_versions or {},
                    append_evidence or {},
                )
            durable_grant = fields.get("max_iterations_override") is not None
            if durable_grant and "global_max_iterations_override" in fields:
                raise ValueError(
                    "iteration grant and global override must be separate operations"
                )
            if durable_grant or evidence_write:
                ticket = ticket.model_copy(deep=True)
            if ITERATION_BUDGET_FIELD in fields:
                raise ValueError(
                    "iteration budget records are immutable; use iteration-extensions"
                )
            protected = _VALIDATION_RESERVED_FIELDS.intersection(fields)
            if protected:
                raise ValueError(
                    "benchmark validation fields are immutable; use the validations API"
                )
            if _HARNESS_PROVENANCE_FIELD in fields:
                raise ValueError(
                    "harness install provenance is server-owned; use the "
                    "harness-installs API"
                )
            if self._contains_imported_fixture_reserved_field(fields):
                raise ValueError(
                    "imported fixture control and provenance fields are immutable; "
                    "use import-state or the reviewed resume operation"
                )
            if {"execution_plan", "abort_requested"}.intersection(fields):
                self._cancel_pending_approvals_unlocked(
                    ticket,
                    reason="execution intent changed or ticket aborted",
                )
            updated_field_names = sorted(fields)
            if "max_iterations_override" in fields:
                fields = dict(fields)
                desired = fields.pop("max_iterations_override")
                # Older orchestrators cleared this field after dispatch. The
                # cumulative marker must survive that cleanup to prevent replay.
                if (
                    desired is None
                    and ITERATION_BUDGET_FIELD not in ticket.custom_fields
                ):
                    fields["max_iterations_override"] = None
                if desired is not None:
                    desired = iteration_limit(desired, "max_iterations_override")
                    if iteration_limits is None:
                        raise ValueError(
                            "iteration limits are required for iteration grants"
                        )
                    agent_limits, global_limit = iteration_limits
                    working, budget = self._iteration_budget_fields(
                        ticket, agent_limits, global_limit
                    )
                    previous = budget["legacy_total"]
                    if desired == 0:
                        budget["agent_limits"][self._iteration_agent(ticket)] = 0
                        desired = previous
                    elif desired < previous:
                        raise ValueError(
                            "max_iterations_override cannot decrease; it counts cumulative grants"
                        )
                    elif desired > previous:
                        self._add_iteration_allowance(
                            working,
                            budget,
                            self._iteration_agent(ticket),
                            desired - previous,
                            agent_limits,
                            global_limit,
                        )
                    working["max_iterations_override"] = desired
                    ticket.custom_fields = working
            ticket.custom_fields.update(fields)
            ticket.updated_at = datetime.now(timezone.utc)
            if durable_grant or evidence_write:
                self._persist_iteration_ticket(ticket)
            else:
                self._persist_ticket(ticket)
            audit_details = {"field_names": updated_field_names}
            narrowed = {
                key: fields[key]["warnings"]
                for key in expected_contract_versions or {}
                if fields[key].get("warnings")
            }
            if narrowed:
                audit_details["tuning_warnings"] = narrowed
            self._audit_log("update_fields", ticket_id, audit_details)
            self._trace_mutation(ticket_id, "update_fields")
            return ticket.model_copy()

    def update_host_bindings(
        self,
        ticket_id: str,
        bindings: dict,
        expected_bindings: dict,
        *,
        source: str,
        actor: str,
        session_id: uuid.UUID | None = None,
        epoch: int | None = None,
        claim_id: str | None = None,
        leader_only: bool = False,
    ) -> Ticket:
        """Replace the app-owned host registry only from an exact snapshot."""
        with self._lock:
            ticket = self._resolve(ticket_id)
            self._validate_mutation_fence(
                ticket_id, session_id, epoch, claim_id, leader_only=leader_only
            )
            if ticket.custom_fields.get("host_bindings_launch_fence"):
                raise HostBindingsChangedError(
                    "host bindings are fenced while a validated benchmark launch is in progress"
                )
            current = ticket.custom_fields.get("host_bindings", {})
            if not isinstance(current, dict):
                raise ValueError("ticket host_bindings is malformed")
            if current != expected_bindings:
                raise HostBindingsChangedError(
                    "ticket host bindings changed before the registry update"
                )
            if not isinstance(bindings, dict):
                raise ValueError("host_bindings must be an object")
            for ref, binding in bindings.items():
                if (
                    not isinstance(ref, str)
                    or not ref.upper().startswith("H")
                    or not ref[1:].isdigit()
                    or int(ref[1:]) < 1
                    or not isinstance(binding, dict)
                    or not isinstance(binding.get("host"), str)
                    or not binding["host"].strip()
                ):
                    raise ValueError("host_bindings contains an invalid entry")
            working = ticket.model_copy(deep=True)
            working.custom_fields["host_bindings"] = deepcopy(bindings)
            working.updated_at = datetime.now(timezone.utc)
            self._persist_ticket(working, require_durable=True)
            self._tickets[working.id] = working
            self._audit_log(
                "host_bindings_updated",
                ticket_id,
                {
                    "source": source,
                    "actor": actor,
                    "references": sorted(bindings),
                    "expected_references": sorted(expected_bindings),
                },
            )
            self._trace_mutation(
                ticket_id,
                "host_bindings_updated",
                attributes={"source": source, "references": sorted(bindings)},
            )
            return working.model_copy(deep=True)

    def claim_host_bindings_launch_fence(
        self,
        ticket_id: str,
        *,
        launch_id: str,
        validation_id: str,
        expected_fingerprint: str,
        expected_controller_assignment_fingerprint: str | None = None,
        session_id: uuid.UUID | None = None,
        epoch: int | None = None,
        claim_id: str | None = None,
        leader_only: bool = False,
    ) -> Ticket:
        """Durably fence registry corrections across the external launch call."""
        with self._lock:
            ticket = self._resolve(ticket_id)
            self._validate_mutation_fence(
                ticket_id, session_id, epoch, claim_id, leader_only=leader_only
            )
            bindings = ticket.custom_fields.get("host_bindings", {})
            if not isinstance(bindings, dict):
                raise HostBindingsChangedError("ticket host bindings are malformed")
            if host_bindings_fingerprint(bindings) != expected_fingerprint:
                raise HostBindingsChangedError(
                    "ticket host bindings changed after benchmark validation"
                )
            current_assignment_fingerprint = controller_assignment_fingerprint(
                ticket.model_dump(mode="json")
            )
            if (
                expected_controller_assignment_fingerprint is not None
                and current_assignment_fingerprint
                != expected_controller_assignment_fingerprint
            ):
                raise HostBindingsChangedError(
                    "ticket controller assignment changed after benchmark validation"
                )
            current = ticket.custom_fields.get("host_bindings_launch_fence")
            fence = {
                "launch_id": launch_id,
                "validation_id": validation_id,
                "host_bindings_fingerprint": expected_fingerprint,
                "controller_assignment_fingerprint": current_assignment_fingerprint,
                "claimed_at": datetime.now(timezone.utc).isoformat(),
            }
            if current:
                if current == fence or (
                    isinstance(current, dict)
                    and current.get("launch_id") == launch_id
                    and current.get("validation_id") == validation_id
                    and current.get("host_bindings_fingerprint") == expected_fingerprint
                    and current.get("controller_assignment_fingerprint")
                    == current_assignment_fingerprint
                ):
                    return ticket.model_copy(deep=True)
                raise HostBindingsChangedError(
                    "another benchmark launch currently fences host bindings"
                )
            working = ticket.model_copy(deep=True)
            working.custom_fields["host_bindings_launch_fence"] = fence
            working.updated_at = datetime.now(timezone.utc)
            self._persist_ticket(working, require_durable=True)
            self._tickets[working.id] = working
            self._audit_log(
                "host_bindings_launch_fenced",
                ticket_id,
                {
                    "launch_id": launch_id,
                    "validation_id": validation_id,
                    "host_bindings_fingerprint": expected_fingerprint,
                    "controller_assignment_fingerprint": (
                        current_assignment_fingerprint
                    ),
                },
            )
            self._trace_mutation(
                ticket_id,
                "host_bindings_launch_fenced",
                attributes={
                    "launch_id": launch_id,
                    "validation_id": validation_id,
                    "host_bindings_fingerprint": expected_fingerprint,
                    "controller_assignment_fingerprint": (
                        current_assignment_fingerprint
                    ),
                },
            )
            return working.model_copy(deep=True)

    def release_host_bindings_launch_fence(
        self,
        ticket_id: str,
        *,
        launch_id: str,
        resolution: str = "start_response_received",
        resolution_reference: str | None = None,
        session_id: uuid.UUID | None = None,
        epoch: int | None = None,
        claim_id: str | None = None,
        leader_only: bool = False,
    ) -> Ticket:
        """Release the launch fence only when its exact owner is finished."""
        with self._lock:
            ticket = self._resolve(ticket_id)
            self._validate_mutation_fence(
                ticket_id, session_id, epoch, claim_id, leader_only=leader_only
            )
            current = ticket.custom_fields.get("host_bindings_launch_fence")
            if current is None:
                # DELETE is idempotent so callers can safely retry after a
                # successful release whose response was lost.
                return ticket.model_copy(deep=True)
            if not isinstance(current, dict) or current.get("launch_id") != launch_id:
                raise HostBindingsChangedError(
                    "host bindings launch fence is missing or owned by another launch"
                )
            working = ticket.model_copy(deep=True)
            working.custom_fields.pop("host_bindings_launch_fence", None)
            working.updated_at = datetime.now(timezone.utc)
            self._persist_ticket(working, require_durable=True)
            self._tickets[working.id] = working
            self._audit_log(
                "host_bindings_launch_fence_released",
                ticket_id,
                {
                    "launch_id": launch_id,
                    "resolution": resolution,
                    "resolution_reference": resolution_reference,
                },
            )
            self._trace_mutation(
                ticket_id,
                "host_bindings_launch_fence_released",
                attributes={
                    "resolution": resolution,
                    "resolution_reference": resolution_reference,
                },
            )
            return working.model_copy(deep=True)

    @staticmethod
    def _contains_imported_fixture_reserved_field(value: object) -> bool:
        """Find protected fixture metadata at any nested update path."""
        if isinstance(value, dict):
            return any(
                imported_fixture_reserved_field(key)
                or TicketStore._contains_imported_fixture_reserved_field(item)
                for key, item in value.items()
            )
        if isinstance(value, list):
            return any(
                TicketStore._contains_imported_fixture_reserved_field(item)
                for item in value
            )
        return False

    @staticmethod
    def _validation_manifest(ticket: Ticket) -> dict:
        """Return the canonical validation manifest, migrating legacy data once.

        The old overwrite-only field is retained as a display compatibility
        snapshot, but is never used for authorization after this migration.
        """
        manifest = ticket.custom_fields.get("benchmark_validations")
        if isinstance(manifest, dict) and isinstance(manifest.get("records"), dict):
            return manifest
        legacy = ticket.custom_fields.get("benchmark_validation")
        records: dict[str, dict] = {}
        active_id = None
        if isinstance(legacy, dict) and isinstance(legacy.get("validation_id"), str):
            active_id = legacy["validation_id"]
            record = dict(legacy)
            record["record_type"] = "legacy_validation"
            record["state"] = "legacy_unapproved"
            record.setdefault("created_at", ticket.updated_at.isoformat())
            record.setdefault("creator", {"migration": "legacy_benchmark_validation"})
            if isinstance(record.get("run_file"), dict):
                record.setdefault(
                    "runfile_fingerprint",
                    hashlib.sha256(
                        json.dumps(
                            record["run_file"], sort_keys=True, separators=(",", ":")
                        ).encode()
                    ).hexdigest(),
                )
            records[active_id] = record
        manifest = {
            "schema_version": 1,
            "version": 0,
            "active_validation_id": active_id,
            "records": records,
        }
        ticket.custom_fields["benchmark_validations"] = manifest
        return manifest

    def _migrate_legacy_validation(self, ticket: Ticket) -> None:
        """Persist the canonical manifest when a legacy ticket is first loaded."""
        if "benchmark_validations" in ticket.custom_fields or not isinstance(
            ticket.custom_fields.get("benchmark_validation"), dict
        ):
            return
        try:
            self._validate_pending_approval_envelopes(ticket)
        except (MalformedApprovalEntryError, ApprovalEnvelopeBindingError):
            # Keep the original bytes available for diagnosis and manual repair.
            return
        self._validation_manifest(ticket)
        self._persist_ticket(ticket)
        self._audit_log("migrate_benchmark_validation", ticket.id, {"version": 0})

    def _validation_conflict(self, ticket: Ticket, manifest: dict) -> dict:
        return {
            "current_version": manifest["version"],
            "active_validation_id": manifest.get("active_validation_id"),
        }

    def create_validation(
        self, ticket_id: str, record: dict, expected_version: int
    ) -> tuple[Ticket | None, dict | None]:
        """Append a validation record iff the caller observed this manifest version."""
        with self._lock:
            ticket = self._resolve(ticket_id)
            manifest = self._validation_manifest(ticket)
            expected_host_bindings = record.get("host_bindings_fingerprint")
            if expected_host_bindings is not None:
                current_host_bindings = ticket.custom_fields.get("host_bindings", {})
                try:
                    current_host_bindings_fingerprint = host_bindings_fingerprint(
                        current_host_bindings
                    )
                except ValueError as exc:
                    raise ValueError("ticket host_bindings is malformed") from exc
                if current_host_bindings_fingerprint != expected_host_bindings:
                    conflict = {
                        **self._validation_conflict(ticket, manifest),
                        "reason": "host_bindings_changed",
                    }
                    self._audit_log(
                        "create_validation_rejected",
                        ticket_id,
                        conflict,
                    )
                    self._trace_mutation(
                        ticket_id,
                        "create_validation",
                        rejected=True,
                        attributes=conflict,
                    )
                    return None, conflict
            expected_controller_assignment = record.get(
                "controller_assignment_fingerprint"
            )
            if expected_controller_assignment is not None:
                current_controller_assignment = controller_assignment_fingerprint(
                    ticket.model_dump(mode="json")
                )
                if current_controller_assignment != expected_controller_assignment:
                    conflict = {
                        **self._validation_conflict(ticket, manifest),
                        "reason": "controller_assignment_changed",
                    }
                    self._audit_log(
                        "create_validation_rejected",
                        ticket_id,
                        conflict,
                    )
                    self._trace_mutation(
                        ticket_id,
                        "create_validation",
                        rejected=True,
                        attributes=conflict,
                    )
                    return None, conflict
            # Append-only validation evidence is safe to merge: concurrent
            # controller successes must not be thrown away merely because the
            # active-pointer version advanced.  Only a duplicate ID conflicts.
            validation_id = record.get("validation_id")
            if isinstance(validation_id, str) and validation_id in manifest["records"]:
                existing = manifest["records"][validation_id]
                request_hash = hashlib.sha256(
                    json.dumps(
                        record, sort_keys=True, separators=(",", ":"), allow_nan=False
                    ).encode()
                ).hexdigest()
                existing_hash = existing.get("_validation_record_hash")
                if existing_hash is None:
                    legacy = {
                        key: value
                        for key, value in existing.items()
                        if key
                        not in {
                            "record_type",
                            "state",
                            "ticket_id",
                            "created_at",
                            "_validation_record_hash",
                        }
                    }
                    existing_hash = hashlib.sha256(
                        json.dumps(
                            legacy,
                            sort_keys=True,
                            separators=(",", ":"),
                            allow_nan=False,
                        ).encode()
                    ).hexdigest()
                if existing_hash == request_hash:
                    return ticket.model_copy(), None
                self._audit_log(
                    "create_validation_rejected",
                    ticket_id,
                    self._validation_conflict(ticket, manifest),
                )
                self._trace_mutation(
                    ticket_id,
                    "create_validation",
                    rejected=True,
                    attributes=self._validation_conflict(ticket, manifest),
                )
                return None, self._validation_conflict(ticket, manifest)
            if (
                not isinstance(validation_id, str)
                or not validation_id
                or validation_id in manifest["records"]
            ):
                raise ValueError("validation_id must be a new non-empty identifier")
            run_file = record.get("run_file")
            if not isinstance(run_file, dict):
                raise ValueError("validation record requires a run_file")
            runfile_digest = hashlib.sha256(
                json.dumps(run_file, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            if record.get("runfile_fingerprint") != runfile_digest:
                raise ValueError("runfile fingerprint does not match")
            view = normalize_comparison_steps(
                ticket.custom_fields.get("execution_plan")
            )
            if view.error:
                raise ValueError(view.error)
            plan_digest = view.params_fingerprint()
            if record.get("execution_plan_fingerprint") != plan_digest:
                raise ValueError("execution plan fingerprint does not match")
            intent = {
                "runfile": runfile_digest,
                "params": plan_digest,
                "harness": record.get("harness"),
                "controller": record.get("controller"),
                "run_command": record.get("run_command"),
            }
            if (
                record.get("execution_intent_digest")
                != hashlib.sha256(
                    json.dumps(intent, sort_keys=True, separators=(",", ":")).encode()
                ).hexdigest()
            ):
                raise ValueError("execution intent digest does not match")
            immutable = dict(record)
            immutable["_validation_record_hash"] = hashlib.sha256(
                json.dumps(
                    record, sort_keys=True, separators=(",", ":"), allow_nan=False
                ).encode()
            ).hexdigest()
            immutable["record_type"] = "validation"
            immutable["state"] = "executable"
            immutable["ticket_id"] = ticket_id
            immutable.setdefault("created_at", datetime.now(timezone.utc).isoformat())
            immutable.setdefault("creator", get_actor())
            manifest["records"][validation_id] = immutable
            manifest["active_validation_id"] = validation_id
            manifest["version"] += 1
            ticket.custom_fields["validated_run_file"] = immutable
            ticket.updated_at = datetime.now(timezone.utc)
            descriptor = PayloadDescriptor.model_validate(
                immutable["validation_output"]
            )
            if self._trace_store is not None and descriptor.digest:
                self._trace_store.put_payload_descriptor(descriptor)
            self._persist_ticket(ticket)
            attrs = {
                "ticket_id": ticket_id,
                "validation_id": validation_id,
                "version": manifest["version"],
                "runfile_fingerprint": immutable["runfile_fingerprint"],
                "execution_intent_digest": immutable["execution_intent_digest"],
                "execution_plan_fingerprint": immutable["execution_plan_fingerprint"],
                "validator_command": immutable["validator_command"],
                "validator_version": immutable["validator_version"],
                "validation_output": immutable["validation_output"],
                "creator": immutable["creator"],
            }
            self._audit_log("create_validation", ticket_id, attrs)
            self._trace_mutation(ticket_id, "create_validation", attributes=attrs)
            return ticket.model_copy(), None

    def supersede_validation(
        self,
        ticket_id: str,
        validation_id: str,
        replacement_validation_id: str | None,
        reason: str,
        expected_version: int,
    ) -> tuple[Ticket | None, dict | None]:
        """Append, rather than mutate, the evidence that retires a validation."""
        with self._lock:
            ticket = self._resolve(ticket_id)
            manifest = self._validation_manifest(ticket)
            if manifest["version"] != expected_version:
                self._audit_log(
                    "supersede_validation_rejected",
                    ticket_id,
                    self._validation_conflict(ticket, manifest),
                )
                self._trace_mutation(
                    ticket_id,
                    "supersede_validation",
                    rejected=True,
                    attributes=self._validation_conflict(ticket, manifest),
                )
                return None, self._validation_conflict(ticket, manifest)
            if validation_id not in manifest["records"]:
                raise ValueError("unknown validation_id")
            if (
                replacement_validation_id
                and replacement_validation_id not in manifest["records"]
            ):
                raise ValueError("unknown replacement_validation_id")
            supersession_id = f"sup-{uuid.uuid4().hex}"
            manifest["records"][supersession_id] = {
                "record_type": "supersession",
                "state": "superseded",
                "validation_id": supersession_id,
                "supersedes_validation_id": validation_id,
                "replacement_validation_id": replacement_validation_id,
                "reason": reason,
                "writer": get_actor(),
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            if manifest.get("active_validation_id") == validation_id:
                manifest["active_validation_id"] = replacement_validation_id
            raw_approvals = ticket.custom_fields.get("approval_requests", {})
            if isinstance(raw_approvals, dict):
                for approval_id, value in list(raw_approvals.items()):
                    if (
                        isinstance(value, dict)
                        and value.get("status") == "pending"
                        and value.get("validation_id") == validation_id
                    ):
                        self._cancel_pending_approvals_unlocked(
                            ticket,
                            reason="validation superseded or invalidated",
                            validation_id=validation_id,
                        )
                        break
            manifest["version"] += 1
            ticket.updated_at = datetime.now(timezone.utc)
            self._persist_ticket(ticket)
            attrs = {
                "validation_id": validation_id,
                "replacement_validation_id": replacement_validation_id,
                "reason": reason,
                "version": manifest["version"],
            }
            self._audit_log("supersede_validation", ticket_id, attrs)
            self._trace_mutation(ticket_id, "supersede_validation", attributes=attrs)
            return ticket.model_copy(), None

    def set_owners(self, ticket_id: str, owners: list[str]) -> Ticket:
        with self._lock:
            ticket = self._resolve(ticket_id)
            old_owners = list(ticket.owners)
            ticket.owners = list(owners)
            ticket.updated_at = datetime.now(timezone.utc)
            self._persist_ticket(ticket)
            self._audit_log(
                "set_owners",
                ticket_id,
                {"old_owners": old_owners, "new_owners": list(owners)},
            )
            return ticket.model_copy()

    def add_comment(
        self,
        ticket_id: str,
        request: AddCommentRequest,
        session_id: uuid.UUID | None = None,
        epoch: int | None = None,
        claim_id: str | None = None,
        leader_only: bool = False,
    ) -> Comment:
        with self._lock:
            ticket = self._resolve(ticket_id)
            self._validate_mutation_fence(
                ticket_id, session_id, epoch, claim_id, leader_only=leader_only
            )
            comment = Comment(
                id=uuid.uuid4().hex[:8],
                author=request.author,
                body=request.body,
            )
            ticket.comments.append(comment)
            ticket.updated_at = datetime.now(timezone.utc)
            self._persist_ticket(ticket)
            self._audit_log(
                "add_comment",
                ticket_id,
                {"author": request.author, "comment_id": comment.id},
            )
            self._trace_mutation(ticket_id, "add_comment")
            return comment.model_copy()

    def create_approval_request(
        self,
        ticket_id: str,
        request: CreateApprovalRequest,
        *,
        created_by: str,
    ) -> ApprovalRequest:
        """Persist one immutable benchmark approval before pausing the ticket."""
        with self._lock:
            ticket = self._resolve(ticket_id)
            lease = self._read_orchestrator_lease()
            claim = ticket.custom_fields.get("claim")
            rejection_reason = None
            if lease is None or lease.expires_at <= self._lease_now():
                rejection_reason = "no active leader lease"
            elif not isinstance(claim, dict):
                rejection_reason = "claim_missing"
            else:
                try:
                    claim_expires = datetime.fromisoformat(claim["expires"])
                    if claim_expires.tzinfo is None:
                        claim_expires = claim_expires.replace(tzinfo=timezone.utc)
                    if claim_expires <= self._lease_now():
                        rejection_reason = "claim_expired"
                    elif (
                        not isinstance(claim.get("session_id"), str)
                        or not claim["session_id"]
                        or not isinstance(claim.get("epoch"), int)
                        or isinstance(claim["epoch"], bool)
                        or claim["epoch"] <= 0
                        or not isinstance(claim.get("claim_id"), str)
                        or not claim["claim_id"]
                    ):
                        rejection_reason = "claim_malformed"
                    elif (
                        not request.session_id
                        or not request.session_epoch
                        or not request.claim_id
                        or request.session_id != str(lease.session_id)
                        or request.session_epoch != str(lease.epoch)
                        or claim["session_id"] != str(lease.session_id)
                        or claim["epoch"] != lease.epoch
                        or request.claim_id != claim["claim_id"]
                        or request.ticket_attempt != claim["claim_id"]
                    ):
                        rejection_reason = "claim_owned_by_other_session"
                except (KeyError, TypeError, ValueError):
                    rejection_reason = "claim_malformed"
            if rejection_reason is not None:
                self._audit_log(
                    "approval_requested_rejected",
                    ticket_id,
                    {
                        "reason": rejection_reason,
                        "validation_id": request.validation_id,
                        "claim_id": request.claim_id,
                    },
                )
                self._trace_mutation(
                    ticket_id,
                    "approval_requested",
                    rejected=True,
                    attributes={"reason": rejection_reason},
                )
                raise ValueError(f"approval rejected: {rejection_reason}")
            fields = ticket.custom_fields
            derived_roles: dict[str, list[str]] | None = None
            if request.kind == "kernel_change":
                if request.automatic_attempt_no is not None:
                    raise ValueError(
                        "automatic benchmark attempts require a run-file approval"
                    )
                # A kernel change binds to the immutable intent record the
                # provisioning server persisted; both digests carry the
                # intent digest so the shared resolve/consume paths work
                # unchanged.
                intents = fields.get("kernel_change_intents", {})
                intent_records = (
                    intents.get("records", {}) if isinstance(intents, dict) else {}
                )
                intent = intent_records.get(request.validation_id)
                from providers.rhel_kernel import KernelSpec, compute_intent_digest

                valid_intent = False
                if isinstance(intent, dict):
                    try:
                        pins = intent["addresses"]
                        hosts = intent["hosts"]
                        actions = intent["actions_required"]
                        kernel = KernelSpec.parse(intent["kernel"]).to_dict()
                        valid_intent = (
                            isinstance(pins, dict)
                            and set(pins) == set(hosts)
                            and intent.get("reboot_policy") in ("always", "if_needed")
                            and kernel == intent["kernel"]
                            and actions
                            == [
                                a
                                for a in ("install", "select_default", "reboot")
                                if a in actions
                            ]
                            and compute_intent_digest(
                                str(ticket.id),
                                intent["step_id"],
                                hosts,
                                kernel,
                                actions,
                                pins,
                                intent.get("reboot_policy"),
                            )
                            == intent.get("intent_digest")
                        )
                    except (KeyError, TypeError, ValueError):
                        valid_intent = False
                if (
                    not valid_intent
                    or intent.get("intent_id") != request.validation_id
                    or intent.get("intent_digest") != request.presented_run_file_digest
                    or intent.get("intent_digest") != request.execution_intent_digest
                ):
                    raise ValueError(
                        "approval does not match a persisted kernel change intent"
                    )
            else:
                manifest = fields.get("benchmark_validations", {})
                records = (
                    manifest.get("records", {}) if isinstance(manifest, dict) else {}
                )
                validation = records.get(request.validation_id)
                if not isinstance(validation, dict):
                    legacy = fields.get("validated_run_file", {})
                    validation = legacy if isinstance(legacy, dict) else None
                if (
                    not isinstance(validation, dict)
                    or validation.get("validation_id") != request.validation_id
                    or validation.get("state", "executable") != "executable"
                    or validation.get("runfile_fingerprint")
                    != request.presented_run_file_digest
                    or validation.get("execution_intent_digest")
                    != request.execution_intent_digest
                ):
                    raise ValueError(
                        "approval does not match an executable validation record"
                    )
                # #1385: derive the role map from the immutable validated
                # run file — never from the LLM's summary prose, which can
                # claim role semantics the JSON does not encode.
                derived_roles = _derive_mv_params_roles(validation.get("run_file"))
            raw = ticket.custom_fields.setdefault("approval_requests", {})
            self._expire_pending_approvals_unlocked(ticket)
            request_hash = hashlib.sha256(
                json.dumps(
                    request.model_dump(mode="json"),
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
            for approval_id, value in raw.items():
                existing = _parse_approval_entry(ticket_id, approval_id, value)
                if (
                    existing.creation_request_hash
                    and request.invocation_id
                    and request.tool_call_id
                    and existing.validation_id == request.validation_id
                    and existing.invocation_id == request.invocation_id
                    and existing.tool_call_id == request.tool_call_id
                    and existing.claim_id == request.claim_id
                    and existing.automatic_attempt_no == request.automatic_attempt_no
                ):
                    if existing.creation_request_hash != request_hash:
                        raise ValueError(
                            "approval delivery has different request content"
                        )
                    return existing
                if (
                    (
                        existing.status == "pending"
                        or (
                            request.automatic_attempt_no == 1
                            and existing.creation_request_hash is None
                            and existing.summary == request.summary
                        )
                    )
                    and existing.kind == request.kind
                    and existing.automatic_attempt_no == request.automatic_attempt_no
                    and existing.validation_id == request.validation_id
                    and existing.presented_run_file_digest
                    == request.presented_run_file_digest
                    and existing.execution_intent_digest
                    == request.execution_intent_digest
                    and existing.waiter_owner == request.waiter_owner
                    and existing.invocation_id == request.invocation_id
                    and existing.tool_call_id == request.tool_call_id
                    and existing.session_id == request.session_id
                    and existing.session_epoch == request.session_epoch
                    and existing.claim_id == request.claim_id
                    and existing.ticket_attempt == request.ticket_attempt
                ):
                    return existing
            approval_id = f"apr-{uuid.uuid4().hex}"
            expires_at = request.expires_at or (self._lease_now() + timedelta(hours=1))
            if expires_at <= self._lease_now():
                raise ValueError("approval request expiry must be in the future")
            claim = ticket.custom_fields.get("claim")
            if request.claim_id and (
                not isinstance(claim, dict) or request.claim_id != claim.get("claim_id")
            ):
                self._audit_log(
                    "approval_requested_rejected",
                    ticket_id,
                    {
                        "reason": "claim identity mismatch",
                        "validation_id": request.validation_id,
                    },
                )
                raise ValueError(
                    "approval claim identity does not match active ticket claim"
                )
            lease = self._read_orchestrator_lease()
            if lease is not None and lease.expires_at > self._lease_now():
                if (
                    request.claim_id or request.waiter_owner or request.invocation_id
                ) and (not request.session_id or not request.session_epoch):
                    raise ValueError("approval requires active session and epoch")
                if request.session_id and request.session_id != str(lease.session_id):
                    raise ValueError("approval session does not match active lease")
                if request.session_epoch and request.session_epoch != str(lease.epoch):
                    raise ValueError("approval epoch does not match active lease")
                bound_session_id = str(lease.session_id)
                bound_session_epoch = str(lease.epoch)
            else:
                bound_session_id = request.session_id
                bound_session_epoch = request.session_epoch
            attempt = {}
            if request.kind == "benchmark_run_file":
                previous = [
                    item
                    for item in raw.values()
                    if item.get("validation_id") == request.validation_id
                    and item.get("kind", "benchmark_run_file") == request.kind
                ]
                number = len(previous) + 1
                intent_id = f"{request.validation_id}:{approval_id}"
                attempt_id = intent_id
                if request.automatic_attempt_no is not None:
                    auto_count = sum(
                        item.get("automatic_attempt_no") is not None
                        for item in previous
                    )
                    if (ticket.custom_fields.get("directives") or {}).get(
                        "user_pre_run_approval"
                    ) is not False or request.automatic_attempt_no != auto_count + 1:
                        raise ValueError(
                            "automatic approval attempt does not match ticket state"
                        )
                    if request.automatic_attempt_no == 1 and not validation.get(
                        "approval_scoped_attempts"
                    ):
                        # An in-flight automatic operation may already own this legacy key.
                        intent_id = (
                            validation.get("execution_intent_id")
                            or request.validation_id
                        )
                        attempt_id = (
                            validation.get("attempt_id") or request.validation_id
                        )
                attempt = {
                    "creation_request_hash": request_hash,
                    "attempt_no": number,
                    "attempt_id": attempt_id,
                    "execution_intent_id": intent_id,
                    "previous_execution_intent_id": (
                        max(
                            reversed(previous),
                            key=lambda item: item.get("attempt_no") or 0,
                        ).get("execution_intent_id")
                        or validation.get("execution_intent_id")
                        or request.validation_id
                    )
                    if previous
                    else None,
                }
            approval = ApprovalRequest(
                **attempt,
                approval_request_id=approval_id,
                ticket_id=ticket_id,
                created_by=created_by,
                mv_params_roles=(
                    derived_roles
                    if request.kind == "benchmark_run_file" and derived_roles
                    else None
                ),
                **request.model_dump(
                    exclude={
                        "expires_at",
                        "claim_id",
                        "waiter_owner",
                        "ticket_attempt",
                        "session_id",
                        "session_epoch",
                    }
                ),
                session_id=bound_session_id,
                session_epoch=bound_session_epoch,
                expires_at=expires_at,
                waiter_owner=request.waiter_owner,
                claim_id=claim.get("claim_id") if isinstance(claim, dict) else None,
                ticket_attempt=(
                    request.ticket_attempt
                    or (claim.get("claim_id") if isinstance(claim, dict) else None)
                ),
            )
            working = ticket.model_copy(deep=True)
            entry = approval.model_dump(mode="json")
            pending = {}
            if self._audit is not None:
                audit = self._audit.prepare_event(
                    "approval_requested",
                    ticket_id,
                    {
                        "approval_request_id": approval_id,
                        "validation_id": request.validation_id,
                    },
                )
                pending["audit"] = audit.model_dump(mode="json")
            trace = self._mutation_event(
                ticket_id,
                "approval_requested",
                attributes={"approval_request_id": approval_id},
            )
            if trace is not None:
                pending["trace"] = trace.model_dump(mode="json")
            if pending:
                entry["audit_pending"] = pending
            working.custom_fields["approval_requests"][approval_id] = entry
            working.updated_at = datetime.now(timezone.utc)
            self._persist_iteration_ticket(
                working,
                on_commit=lambda: self._record_approval_requested(working, approval_id),
            )
            return approval

    def _approval_envelope_events(
        self, ticket: Ticket, approval_id: str
    ) -> dict[str, TraceEventV1]:
        """Validate a pending approval audit marker without writing.

        Returns the committed envelopes keyed by kind.  Structural defects
        raise MalformedApprovalEnvelopeError; an envelope bound to another
        ticket or approval raises ApprovalEnvelopeBindingError.  The marker is
        never repaired or cleared here.
        """
        entry = ticket.custom_fields["approval_requests"][approval_id]
        events = approval_audit_envelopes(entry, approval_id, ticket.id)
        _parse_approval_entry(ticket.id, approval_id, entry)
        return events

    def _validate_pending_approval_envelopes(
        self, ticket: Ticket, *, strict_pending: bool = False
    ) -> None:
        self._check_approval_envelopes(ticket, strict_pending=strict_pending)
        self._warned_misbound.pop(ticket.id, None)

    def _check_approval_envelopes(
        self, ticket: Ticket, *, strict_pending: bool
    ) -> None:
        """Validate persisted approvals before reading or mutating the ticket.

        Structurally malformed markers stay readable (and are rejected by
        consumers) if the outer identity resolves. An unusable outer identity
        or a schema-invalid body under a valid envelope fails closed. Aggregate
        operations also exclude unreadable pending envelopes before selecting
        tickets. Misbound markers always raise ApprovalEnvelopeBindingError.
        """
        raw = ticket.custom_fields.get("approval_requests", {})
        if not isinstance(raw, dict):
            raise MalformedApprovalEntryError(ticket.id, "-", "approval_requests")
        for key, entry in raw.items():
            if not isinstance(entry, dict):
                raise MalformedApprovalIdentityError(ticket.id, key, "approval entry")
            try:
                self._approval_envelope_events(ticket, key)
            except MalformedApprovalEntryError:
                raise
            except MalformedApprovalEnvelopeError as exc:
                # Only pending markers have a read-only inspection exception.
                if strict_pending or "audit_pending" not in entry:
                    raise MalformedApprovalEntryError(
                        ticket.id, key, "audit_pending"
                    ) from exc

    def _record_approval_requested(self, ticket: Ticket, approval_id: str) -> None:
        # Resubmit the exact committed envelopes. Either insert and the final
        # ticket replacement may have succeeded before reporting an error.
        events = self._approval_envelope_events(ticket, approval_id)
        if not events:
            return
        if "audit" in events:
            if self._audit is None:
                raise RuntimeError("Approval audit store is unavailable")
            self._audit.write_prepared(events["audit"])
        if "trace" in events:
            if self._trace_store is None:
                raise RuntimeError("Approval trace store is unavailable")
            self._trace_store.insert_event_result(events["trace"])
        cleared = ticket.model_copy(deep=True)
        del cleared.custom_fields["approval_requests"][approval_id]["audit_pending"]
        self._persist_iteration_ticket(cleared)

    def _cancel_pending_approvals_unlocked(
        self,
        ticket: Ticket,
        *,
        reason: str,
        validation_id: str | None = None,
        persist: bool = False,
    ) -> None:
        if persist:
            ticket = ticket.model_copy(deep=True)
        raw = ticket.custom_fields.get("approval_requests", {})
        if not isinstance(raw, dict):
            return
        now = datetime.now(timezone.utc)
        cancellations: list[ApprovalRequest] = []
        for approval_id, value in list(raw.items()):
            if (
                not isinstance(value, dict)
                or value.get("status", "pending") != "pending"
            ):
                continue
            current = ApprovalRequest.model_validate(value)
            if validation_id is not None and current.validation_id != validation_id:
                continue
            cancelled = current.model_copy(
                update={
                    "status": "cancelled",
                    "resolved_at": now,
                    "resolved_by": "system",
                    "resolution_reason": reason,
                    "record_version": current.record_version + 1,
                }
            )
            raw[approval_id] = _updated_approval_entry(value, cancelled)
            cancellations.append(cancelled)

        def record_cancellations() -> None:
            for current in cancellations:
                approval_id = current.approval_request_id
                self._audit_log(
                    "approval_cancelled",
                    ticket.id,
                    {
                        "approval_request_id": approval_id,
                        "validation_id": current.validation_id,
                        "execution_intent_digest": current.execution_intent_digest,
                        "reason": reason,
                        "actor": "system",
                    },
                )
                self._trace_mutation(
                    ticket.id,
                    "approval_cancelled",
                    attributes={"approval_request_id": approval_id, "reason": reason},
                )

        if persist and cancellations:
            ticket.updated_at = now
            self._persist_iteration_ticket(ticket, on_commit=record_cancellations)
        else:
            record_cancellations()

    def consume_approval_request(
        self,
        ticket_id: str,
        approval_request_id: str,
        request: ConsumeApprovalRequest,
        *,
        consumed_by: str,
    ) -> ApprovalRequest:
        """Atomically spend an approved request exactly once."""
        with self._lock:
            ticket = self._resolve(ticket_id)
            if request.kind == "kernel_change":
                # Publish the reservation only after strict durable persistence.
                ticket = ticket.model_copy(deep=True)
            raw = ticket.custom_fields.get("approval_requests", {})
            value = raw.get(approval_request_id) if isinstance(raw, dict) else None
            if not isinstance(value, dict):
                raise TicketNotFound("approval request not found")
            current = _parse_approval_entry(ticket_id, approval_request_id, value)
            self._expire_pending_approvals_unlocked(ticket)
            value = raw.get(approval_request_id) if isinstance(raw, dict) else None
            if isinstance(value, dict):
                current = _parse_approval_entry(ticket_id, approval_request_id, value)
            if current.status != "approved":
                raise ValueError("approval request is not approved")
            kernel_action = request.kernel_action
            is_kernel = request.kind == "kernel_change"
            reserve_reboot = is_kernel and kernel_action == "reboot"
            if is_kernel and kernel_action is None:
                raise ValueError("kernel action is required")
            if not is_kernel and kernel_action is not None:
                raise ValueError("only kernel approvals can authorize kernel actions")
            if (reserve_reboot and current.kernel_reboot_reserved) or (
                current.consumed_at is not None and not is_kernel
            ):
                raise ValueError("approval request was already consumed")
            if current.kind != request.kind:
                raise ValueError(
                    f"approval kind mismatch: {current.kind} != {request.kind}"
                )
            if current.expires_at is not None and current.expires_at <= datetime.now(
                timezone.utc
            ):
                raise ValueError("approval request expired")
            for key in (
                "validation_id",
                "presented_run_file_digest",
                "execution_intent_digest",
            ):
                if getattr(current, key) != getattr(request, key):
                    raise ValueError(f"approval request {key} does not match")
            if current.session_id is not None:
                lease = self._read_orchestrator_lease()
                if (
                    lease is None
                    or lease.expires_at <= self._lease_now()
                    or request.session_id != current.session_id
                    or request.session_epoch != current.session_epoch
                    or str(lease.session_id) != current.session_id
                    or str(lease.epoch) != current.session_epoch
                ):
                    raise ValueError("approval requires the active fenced session")
            if (
                current.ticket_attempt is not None
                and request.ticket_attempt != current.ticket_attempt
            ):
                raise ValueError("approval ticket attempt does not match")
            claim = ticket.custom_fields.get("claim")
            if current.session_id is None or current.claim_id is None:
                raise ValueError(
                    "approval is not bound to an active fenced ticket attempt"
                )
            if current.claim_id is not None:
                if (
                    not isinstance(claim, dict)
                    or claim.get("claim_id") != current.claim_id
                    or request.claim_id != current.claim_id
                    or datetime.fromisoformat(claim["expires"]) <= self._lease_now()
                ):
                    raise ValueError("approval requires the active ticket claim")
            if is_kernel:
                intent = (
                    ticket.custom_fields.get("kernel_change_intents", {})
                    .get("records", {})
                    .get(current.validation_id, {})
                )
                self._validate_kernel_binding(ticket, intent)
                actions = intent.get("actions_required", [])
                progress = intent.get("progress", {})
                if (
                    intent.get("intent_digest") != current.execution_intent_digest
                    or kernel_action not in actions
                    or progress.get(kernel_action)
                    in {"done", "started", "indeterminate"}
                    or (reserve_reboot and progress.get(kernel_action) != "pending")
                    or any(
                        progress.get(a) != "done"
                        for a in actions[: actions.index(kernel_action)]
                    )
                ):
                    raise ValueError("kernel intent changed or requires reconciliation")
                # The approval-owned flag cannot be revived by mutable progress.
                # Reserve the selected action in the same ticket write as the
                # approval consumption. This closes the gap between consuming
                # the approval and the caller's later intent-progress update.
                records = ticket.custom_fields.get("kernel_change_intents", {}).get(
                    "records", {}
                )
                intent = deepcopy(intent)
                action_progress = dict(intent.get("progress", {}))
                action_progress[kernel_action] = "started"
                intent["progress"] = action_progress
                intent["record_version"] = int(intent.get("record_version", 0)) + 1
                intent["updated_at"] = datetime.now(timezone.utc).isoformat()
                records[current.validation_id] = intent
            consumed = current.model_copy(
                update={
                    "consumed_at": current.consumed_at or datetime.now(timezone.utc),
                    "kernel_reboot_reserved": current.kernel_reboot_reserved
                    or reserve_reboot,
                    "record_version": current.record_version + 1,
                }
            )
            raw[approval_request_id] = _updated_approval_entry(value, consumed)
            ticket.updated_at = datetime.now(timezone.utc)
            if is_kernel:
                # Reuse the protected ticket writer: it reconciles replacement
                # followed by audit failure before any later ticket mutation.
                self._persist_iteration_ticket(ticket)
            else:
                self._persist_ticket(ticket)
            self._audit_log(
                "approval_consumed",
                ticket_id,
                {
                    "approval_request_id": approval_request_id,
                    "consumed_by": consumed_by,
                },
            )
            self._trace_mutation(
                ticket_id,
                "approval_consumed",
                attributes={"approval_request_id": approval_request_id},
            )
            return consumed

    def _upgrade_legacy_automatic_approvals(self, ticket: Ticket) -> Ticket:
        """Backfill protected attempt fields under the ticket lock, retaining the operation key."""
        fields = ticket.custom_fields
        approvals = fields["approval_requests"]
        if not isinstance(approvals, dict):
            return ticket
        legacy = [
            (created, key, approval)
            for key, approval in approvals.items()
            if isinstance(approval, dict)
            and isinstance(approval.get("validation_id"), str)
            and approval.get("approval_request_id") == key
            and needs_automatic_approval_upgrade(approval)
            and (created := approval_creation_time(approval)) is not None
        ]
        if not legacy:
            return ticket
        validations = fields.get("benchmark_validations")
        records = validations.get("records") if isinstance(validations, dict) else None
        previous: dict[str, tuple[int, str]] = {}
        working = ticket.model_copy(deep=True)
        for _, key, approval in sorted(legacy):
            validation_id = approval["validation_id"]
            validation = (
                records.get(validation_id) if isinstance(records, dict) else None
            )
            validation = validation or fields.get("validated_run_file")
            if (
                not isinstance(validation, dict)
                or validation.get("validation_id") != validation_id
            ):
                continue
            number, predecessor = previous.get(validation_id, (0, None))
            number += 1
            intent = validation.get("execution_intent_id") or validation_id
            attempt = validation.get("attempt_id") or validation_id
            target = working.custom_fields["approval_requests"][key]
            if approval.get("automatic_attempt_no"):
                # Repair tickets already numbered by the original upgrade.
                target["legacy_execution_intent_id"] = intent
                previous[validation_id] = (
                    approval["attempt_no"],
                    approval["execution_intent_id"],
                )
                continue
            if number > 1:
                target["legacy_execution_intent_id"] = intent
                attempt = intent = f"{validation_id}:automatic:{number}"
            target.update(
                automatic_attempt_no=number,
                attempt_no=number,
                attempt_id=attempt,
                execution_intent_id=intent,
                previous_execution_intent_id=predecessor,
            )
            previous[validation_id] = (number, intent)
        if not previous:
            return ticket
        self._persist_iteration_ticket(working)
        return working

    def list_approval_requests(self, ticket_id: str) -> list[ApprovalRequest]:
        with self._lock:
            ticket = self._resolve(ticket_id)
            self._expire_pending_approvals_unlocked(ticket)
            raw = ticket.custom_fields.get("approval_requests", {})
            if not isinstance(raw, dict):
                return []
            return [
                _parse_approval_entry(ticket.id, key, value)
                for key, value in raw.items()
                if isinstance(value, dict)
            ]

    @staticmethod
    def _resolution_request_hash(request: ResolveApprovalRequest) -> str:
        """Canonical hash of the material resolution-request fields (#1386).

        A replay is idempotent only when the ENTIRE resolution request
        matches — decision plus comment, reason, and intent bindings. A
        same-decision replay with a different reason must not be told its
        request succeeded when the recorded history says otherwise.
        """

        material = {
            "decision": request.decision,
            "comment_id": request.comment_id,
            "comment": request.comment,
            "reason": request.reason,
            "validation_id": request.validation_id,
            "presented_run_file_digest": request.presented_run_file_digest,
            "execution_intent_digest": request.execution_intent_digest,
        }
        return hashlib.sha256(
            json.dumps(material, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

    def resolve_approval_request(
        self,
        ticket_id: str,
        approval_request_id: str,
        request: ResolveApprovalRequest,
        *,
        resolved_by: str,
    ) -> ApprovalRequest:
        """Resolve exactly once, checking the immutable intent with CAS semantics.

        An identical replay of a resolution that was already recorded — the
        client could not know it landed because the response was lost —
        returns the resolved record instead of raising, so an ambiguous send
        reconciles remote state rather than surfacing a raw 409 (#1386). A
        DIFFERENT resolution request for an already-resolved approval
        remains a conflict, and system-side expiry is never treated as a
        client resolution.
        """
        with self._lock:
            ticket = self._resolve(ticket_id)
            raw = ticket.custom_fields.get("approval_requests", {})
            current_raw = (
                raw.get(approval_request_id) if isinstance(raw, dict) else None
            )
            if not isinstance(current_raw, dict):
                raise TicketNotFound("approval request not found")
            current = _parse_approval_entry(ticket_id, approval_request_id, current_raw)
            self._expire_pending_approvals_unlocked(ticket)
            current_raw = (
                raw.get(approval_request_id) if isinstance(raw, dict) else None
            )
            if isinstance(current_raw, dict):
                current = _parse_approval_entry(
                    ticket_id, approval_request_id, current_raw
                )
            if current.status != "pending":
                # Idempotent replay (#1386): a client that lost the response
                # retries the identical resolution. Accept it only when the
                # full material request matches what was recorded and a
                # client (not the expiry sweeper) recorded it.
                if (
                    current.status
                    in ("approved", "changes_requested", "rejected", "cancelled")
                    and current.resolved_by not in (None, "system")
                    and current.resolution_request_hash
                    == self._resolution_request_hash(request)
                ):
                    return current
                raise ValueError(f"approval request is already {current.status}")
            if request.comment_id:
                for item in raw.values():
                    if (
                        isinstance(item, dict)
                        and item.get("resolution_comment_id") == request.comment_id
                    ):
                        raise ValueError("resolution comment was already consumed")
            for key, expected in (
                ("validation_id", request.validation_id),
                ("presented_run_file_digest", request.presented_run_file_digest),
                ("execution_intent_digest", request.execution_intent_digest),
            ):
                if expected is not None and expected != getattr(current, key):
                    raise ValueError(f"approval request {key} does not match")
            resolution_comment_id = request.comment_id
            if request.comment and resolution_comment_id is None:
                comment = Comment(
                    id=uuid.uuid4().hex[:8], author=resolved_by, body=request.comment
                )
                ticket.comments.append(comment)
                resolution_comment_id = comment.id
            resolved = current.model_copy(
                update={
                    "status": request.decision,
                    "resolved_at": datetime.now(timezone.utc),
                    "resolved_by": resolved_by,
                    "resolution_comment_id": resolution_comment_id,
                    "resolution_reason": request.reason,
                    "resolution_request_hash": self._resolution_request_hash(request),
                    "record_version": current.record_version + 1,
                }
            )
            raw[approval_request_id] = _updated_approval_entry(current_raw, resolved)
            ticket.updated_at = datetime.now(timezone.utc)
            self._persist_ticket(ticket)
            self._audit_log(
                "approval_resolved",
                ticket_id,
                {
                    "approval_request_id": approval_request_id,
                    "status": request.decision,
                },
            )
            self._trace_mutation(
                ticket_id,
                "approval_resolved",
                attributes={
                    "approval_request_id": approval_request_id,
                    "status": request.decision,
                },
            )
            return resolved

    def get_tickets_since(self, since_seq: int) -> list[Ticket]:
        """Return tickets changed after ``since_seq`` with markers validated."""
        with self._lock:
            tickets = [
                t for t in self._tickets.values() if t.transition_seq > since_seq
            ]
            deferred_ids = [
                ticket_id
                for ticket_id, seq in self._deferred_transition_seqs.items()
                if seq > since_seq
            ]
            for ticket_id in deferred_ids:
                ticket = self._load_deferred(ticket_id, read_only=True)
                if ticket is not None and ticket.transition_seq > since_seq:
                    tickets.append(ticket)
            for ticket in tickets:
                self._validate_pending_approval_envelopes(ticket)
            return [ticket.model_copy() for ticket in tickets]

    def claim_ticket(
        self,
        ticket_id: str,
        owner: str,
        duration_seconds: int = 300,
        *,
        session_id: uuid.UUID | None = None,
        epoch: int | None = None,
        claim_id: str | None = None,
        instance_name: str | None = None,
    ) -> dict | None:
        """Atomically claim a ticket for dispatch.

        Returns the claim dict on success, None if already claimed by
        another owner with an unexpired lease.
        """
        with self._lock:
            ticket = self._resolve(ticket_id)

            self._validate_claim_fence(session_id, epoch, ticket_id)

            if ticket.custom_fields.get(
                "imported_fixture"
            ) and not ticket.custom_fields.get("imported_fixture_reviewed"):
                self._audit_log(
                    "claim_ticket",
                    ticket_id,
                    {"owner": owner, "result": "rejected_imported_fixture"},
                )
                self._trace_mutation(
                    ticket_id,
                    "claim_ticket",
                    rejected=True,
                    attributes={"reason": "imported_fixture_requires_review"},
                )
                raise TicketDispatchBlocked(
                    "Imported fixture is non-dispatchable until an explicit "
                    "reviewed resume operation is recorded"
                )

            now = datetime.now(timezone.utc)
            existing = ticket.custom_fields.get("claim")
            if existing:
                expires = datetime.fromisoformat(existing["expires"])
                if expires > now and (
                    existing["owner"] != owner
                    or (
                        session_id is not None
                        and existing.get("session_id") != str(session_id)
                    )
                ):
                    if session_id is not None:
                        reason = "claim_owned_by_other_session"
                        self._audit_log(
                            "claim_fence_rejected",
                            ticket_id,
                            {"reason": reason},
                        )
                        self._trace_mutation(
                            ticket_id,
                            "claim_ticket",
                            rejected=True,
                            attributes={"reason": reason},
                        )
                        raise ClaimFenceError(
                            reason,
                            "ticket claim is owned by another orchestrator session",
                        )
                    self._audit_log(
                        "claim_ticket",
                        ticket_id,
                        {
                            "owner": owner,
                            "result": "rejected",
                            "held_by": existing["owner"],
                        },
                    )
                    self._trace_mutation(ticket_id, "claim_ticket", rejected=True)
                    return None

            expires = now + timedelta(seconds=duration_seconds)
            claim = {
                "claim_id": existing.get("claim_id", f"claim-{uuid.uuid4().hex}")
                if isinstance(existing, dict)
                else f"claim-{uuid.uuid4().hex}",
                "owner": owner,
                "expires": expires.isoformat(),
                "status": ticket.status.value,
            }
            if session_id is not None:
                claim.update(
                    {
                        "session_id": str(session_id),
                        "epoch": epoch,
                        "claim_id": claim_id or str(uuid.uuid4()),
                        "instance_name": instance_name or owner,
                    }
                )
            ticket.custom_fields["claim"] = claim
            ticket.updated_at = now
            self._persist_ticket(ticket)
            self._audit_log(
                "claim_ticket",
                ticket_id,
                {
                    "owner": owner,
                    "duration_seconds": duration_seconds,
                    "result": "claimed",
                },
            )
            self._trace_mutation(ticket_id, "claim_ticket")
            return claim

    def release_claim(
        self,
        ticket_id: str,
        owner: str,
        *,
        session_id: uuid.UUID | None = None,
        epoch: int | None = None,
        claim_id: str | None = None,
    ) -> bool:
        """Release a claim if owned by the given owner."""
        with self._lock:
            ticket = self._resolve(ticket_id)

            self._validate_claim_fence(session_id, epoch, ticket_id)

            existing = ticket.custom_fields.get("claim")
            if not existing or existing["owner"] != owner:
                self._audit_log(
                    "release_claim",
                    ticket_id,
                    {"owner": owner, "result": "not_owner"},
                )
                return False
            if datetime.fromisoformat(existing["expires"]) <= self._lease_now():
                reason = "claim_expired"
                self._audit_log("claim_fence_rejected", ticket_id, {"reason": reason})
                self._trace_mutation(
                    ticket_id,
                    "claim_fence",
                    rejected=True,
                    attributes={"reason": reason},
                )
                raise ClaimFenceError(reason, "ticket claim has expired")
            self._validate_claim_owner(existing, session_id, epoch, claim_id, ticket_id)

            ticket.custom_fields.pop("claim", None)
            ticket.updated_at = datetime.now(timezone.utc)
            self._persist_ticket(ticket)
            self._audit_log(
                "release_claim",
                ticket_id,
                {"owner": owner, "result": "released"},
            )
            return True

    def renew_claim(
        self,
        ticket_id: str,
        owner: str,
        duration_seconds: int = 300,
        *,
        session_id: uuid.UUID | None = None,
        epoch: int | None = None,
        claim_id: str | None = None,
    ) -> dict | None:
        """Extend an existing claim's expiry. Returns updated claim or None."""
        with self._lock:
            ticket = self._resolve(ticket_id)

            self._validate_claim_fence(session_id, epoch, ticket_id)

            existing = ticket.custom_fields.get("claim")
            if not existing or existing["owner"] != owner:
                self._audit_log(
                    "renew_claim",
                    ticket_id,
                    {"owner": owner, "result": "not_owner"},
                )
                self._trace_mutation(ticket_id, "renew_claim", rejected=True)
                return None
            if datetime.fromisoformat(existing["expires"]) <= self._lease_now():
                reason = "claim_expired"
                self._audit_log("claim_fence_rejected", ticket_id, {"reason": reason})
                self._trace_mutation(
                    ticket_id,
                    "claim_fence",
                    rejected=True,
                    attributes={"reason": reason},
                )
                raise ClaimFenceError(reason, "ticket claim has expired")
            self._validate_claim_owner(existing, session_id, epoch, claim_id, ticket_id)

            now = datetime.now(timezone.utc)
            expires = now + timedelta(seconds=duration_seconds)
            existing["expires"] = expires.isoformat()
            ticket.updated_at = now
            self._persist_ticket(ticket)
            self._audit_log(
                "renew_claim",
                ticket_id,
                {
                    "owner": owner,
                    "duration_seconds": duration_seconds,
                    "result": "renewed",
                },
            )
            self._trace_mutation(ticket_id, "renew_claim")
            return existing

    def _validate_claim_fence(
        self,
        session_id: uuid.UUID | None,
        epoch: int | None,
        ticket_id: str,
        *,
        require_active: bool = False,
    ) -> None:
        def reject(reason: str, detail: str) -> None:
            self._audit_log(
                "claim_fence_rejected",
                ticket_id,
                {
                    "reason": reason,
                    "session_id": str(session_id) if session_id else None,
                    "epoch": epoch,
                },
            )
            self._trace_mutation(
                ticket_id,
                "claim_fence",
                rejected=True,
                attributes={"reason": reason, "epoch": epoch},
            )
            raise ClaimFenceError(reason, detail)

        if session_id is None and epoch is None and not require_active:
            return
        if session_id is None or epoch is None:
            reject("not_leader", "session_id and epoch are required")
        lease = self._read_orchestrator_lease()
        now = self._lease_now()
        if lease is None or lease.expires_at <= now:
            reject("not_leader", "no active orchestrator lease")
        if lease.epoch != epoch:
            reject("stale_epoch", "orchestrator fencing epoch is stale")
        if lease.session_id != session_id:
            reject("not_leader", "orchestrator session is not the leader")

    def require_claim_fence(
        self,
        ticket_id: str,
        session_id: uuid.UUID | None,
        epoch: int | None,
    ) -> None:
        """Validate a claim API identity, including the active lease requirement."""
        self._validate_claim_fence(
            session_id,
            epoch,
            ticket_id,
            require_active=True,
        )

    def reject_claim_fence(self, ticket_id: str, reason: str, detail: str) -> None:
        self._audit_log("claim_fence_rejected", ticket_id, {"reason": reason})
        self._trace_mutation(
            ticket_id,
            "claim_fence",
            rejected=True,
            attributes={"reason": reason},
        )
        raise ClaimFenceError(reason, detail)

    def _validate_mutation_fence(
        self,
        ticket_id: str,
        session_id: uuid.UUID | None,
        epoch: int | None,
        claim_id: str | None,
        *,
        leader_only: bool,
    ) -> None:
        """Fence recovery writes atomically without taking over a running agent."""
        self._validate_claim_fence(
            session_id, epoch, ticket_id, require_active=leader_only
        )
        if not leader_only:
            self._validate_ticket_claim(ticket_id, session_id, epoch, claim_id)
            return
        if claim_id:
            self.reject_claim_fence(
                ticket_id, "claim_malformed", "leader recovery cannot carry a claim"
            )
        ticket = self._tickets.get(ticket_id)
        claim = ticket.custom_fields.get("claim") if ticket else None
        if claim is None:
            return
        try:
            expires = datetime.fromisoformat(claim["expires"])
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=timezone.utc)
        except (KeyError, TypeError, ValueError):
            # A malformed claim cannot authorize an agent mutation. Let the
            # active leader clear it instead of blocking the ticket forever.
            return
        if expires <= self._lease_now():
            return
        if any(key in claim for key in ("session_id", "epoch", "claim_id")) and (
            not isinstance(claim.get("session_id"), str)
            or not claim["session_id"]
            or not isinstance(claim.get("epoch"), int)
            or isinstance(claim["epoch"], bool)
            or claim["epoch"] <= 0
            or not isinstance(claim.get("claim_id"), str)
            or not claim["claim_id"]
        ):
            return
        # A claim from a deposed session is already fenced by the lease. A live
        # current claim (including legacy claims without identity) must finish
        # before recovery can change its ticket.
        if claim.get("session_id") not in (None, str(session_id)):
            return
        if claim.get("epoch") not in (None, epoch):
            return
        self.reject_claim_fence(
            ticket_id, "claim_active", "ticket has an active dispatch claim"
        )

    def _validate_ticket_claim(
        self,
        ticket_id: str,
        session_id: uuid.UUID | None,
        epoch: int | None,
        claim_id: str | None,
    ) -> None:
        if session_id is None and epoch is None and claim_id is None:
            return
        ticket = self._tickets.get(ticket_id)
        claim = ticket.custom_fields.get("claim") if ticket else None
        if not isinstance(claim, dict) or not claim_id:
            self.reject_claim_fence(
                ticket_id, "claim_missing", "ticket claim is missing"
            )
        try:
            expires = datetime.fromisoformat(claim["expires"])
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=timezone.utc)
            if expires <= self._lease_now():
                self.reject_claim_fence(
                    ticket_id, "claim_expired", "ticket claim has expired"
                )
            if (
                not isinstance(claim["session_id"], str)
                or not claim["session_id"]
                or not isinstance(claim["epoch"], int)
                or isinstance(claim["epoch"], bool)
                or claim["epoch"] <= 0
                or not isinstance(claim["claim_id"], str)
                or not claim["claim_id"]
            ):
                raise ValueError("invalid claim identity")
        except (KeyError, TypeError, ValueError):
            self.reject_claim_fence(
                ticket_id,
                "claim_malformed",
                "ticket claim identity or expiry is malformed",
            )
        if (
            claim.get("session_id") != str(session_id)
            or claim.get("epoch") != epoch
            or claim.get("claim_id") != claim_id
        ):
            self.reject_claim_fence(
                ticket_id,
                "claim_owned_by_other_session",
                "mutation claim fence does not match ticket claim",
            )

    def _validate_claim_owner(
        self,
        existing: dict,
        session_id: uuid.UUID | None,
        epoch: int | None,
        claim_id: str | None,
        ticket_id: str,
    ) -> None:
        if session_id is None:
            return
        if not claim_id:
            reason = "claim_owned_by_other_session"
            self._audit_log("claim_fence_rejected", ticket_id, {"reason": reason})
            self._trace_mutation(
                ticket_id, "claim_fence", rejected=True, attributes={"reason": reason}
            )
            raise ClaimFenceError(reason, "claim_id is required")
        if (
            existing.get("session_id") != str(session_id)
            or existing.get("epoch") != epoch
        ):
            reason = "claim_owned_by_other_session"
            self._audit_log("claim_fence_rejected", ticket_id, {"reason": reason})
            self._trace_mutation(
                ticket_id, "claim_fence", rejected=True, attributes={"reason": reason}
            )
            raise ClaimFenceError(reason, "claim is owned by another session or epoch")
        if claim_id is not None and existing.get("claim_id") != claim_id:
            reason = "claim_owned_by_other_session"
            self._audit_log("claim_fence_rejected", ticket_id, {"reason": reason})
            self._trace_mutation(
                ticket_id, "claim_fence", rejected=True, attributes={"reason": reason}
            )
            raise ClaimFenceError(reason, "claim id mismatch")

    def force_close(self, ticket_id: str, comment: str = "") -> Ticket:
        """Close a ticket regardless of current status.

        Administrative action that bypasses the state machine.
        Used by stop-all (hard mode) for tickets that have no
        active agent — normal transitions cannot reach CLOSED
        from early-pipeline statuses like NEW or TRIAGE_PENDING.
        """
        with self._lock:
            ticket = self._resolve(ticket_id)

            if ticket.status == TicketStatus.CLOSED:
                self._audit_log(
                    "force_close",
                    ticket_id,
                    {"old_status": "closed", "result": "already_closed"},
                )
                return ticket.model_copy()

            old_status = ticket.status.value
            ticket.previous_status = ticket.status
            ticket.status = TicketStatus.CLOSED
            ticket.status_trail.append(TicketStatus.CLOSED.value)
            ticket.updated_at = datetime.now(timezone.utc)
            self._global_seq += 1
            ticket.transition_seq = self._global_seq
            self._snapshot_closed_ticket_usage(ticket)
            ticket.custom_fields.pop("claim", None)
            ticket.custom_fields.pop("stop_requested", None)

            if comment:
                ticket.comments.append(
                    Comment(
                        id=uuid.uuid4().hex[:8],
                        author="system",
                        body=comment,
                    )
                )

            self._persist_ticket(ticket)
            self._audit_log(
                "force_close",
                ticket_id,
                {"old_status": old_status, "comment": comment},
            )
            if self._trace_store is not None:
                try:
                    self._trace_store.migrate_ticket_traces(ticket_id)
                except Exception as e:
                    logger.exception(
                        f"[store] Failed to migrate traces on force_close for ticket {ticket_id}: {e}"
                    )
            return ticket.model_copy()

    def archive_ticket(self, ticket_id: str) -> dict:
        """Remove a closed ticket from active memory and move its files to archive."""
        with self._lock:
            if ticket_id not in self._tickets:
                raise TicketNotFound(f"Ticket {ticket_id} not found")
            ticket = self._tickets[ticket_id]
            if ticket.status != TicketStatus.CLOSED:
                raise ValueError(
                    f"Ticket {ticket_id} is {ticket.status.value}, not closed. "
                    "Only closed tickets can be archived."
                )
        filesystem = self._filesystem(ticket_id)
        filesystem.mkdir("archive/tickets")
        archived = []

        from paths import LOG_DIR

        log_path = LOG_DIR / f"{ticket_id}.jsonl"
        if log_path.exists():
            filesystem.mkdir("archive/logs")
            # Logs are outside the ticket persistence root.  Their move remains
            # explicitly scoped and emits only ticket-owned logical references.
            log_filesystem = AuditedFilesystem(
                RootedPath(LOG_DIR.parent, "ticket"),
                ticket_id=ticket_id,
                emit=(
                    self._trace_store.insert_event_result
                    if self._trace_store
                    else durable_filesystem_emitter()
                ),
                critical=True,
            )
            log_filesystem.rename(
                f"logs/{ticket_id}.jsonl", f"archive/logs/{ticket_id}.jsonl"
            )
            archived.append(f"ticket://archive/logs/{ticket_id}.jsonl")

        # Move the durable ticket record last.  If an earlier companion move
        # fails, restart still loads the ticket and can safely retry archive.
        ticket_path = self._persist_dir / f"{ticket_id}.json"
        if ticket_path.exists():
            filesystem.rename(
                f"{self._persist_dir.name}/{ticket_id}.json",
                f"archive/tickets/{ticket_id}.json",
            )
            archived.insert(0, f"ticket://archive/tickets/{ticket_id}.json")

        # Keep the closed ticket reachable if any durable move fails.  This is
        # intentionally after both moves, so a primary archive failure is not
        # hidden by an in-memory deletion.
        with self._lock:
            self._tickets.pop(ticket_id, None)
            self._unregister_ticket_id(ticket_id)
            self._warned_misbound.pop(ticket_id, None)

        logger.info(f"Archived ticket {ticket_id}: {archived}")
        return {"ticket_id": ticket_id, "archived_files": archived}

    def _persist_ticket(self, ticket: Ticket, *, require_durable: bool = False) -> None:
        try:
            self._filesystem(ticket.id).write(
                f"{self._persist_dir.name}/{ticket.id}.json",
                ticket.model_dump_json(indent=2),
            )
        except OSError:
            logger.exception(f"Failed to persist ticket {ticket.id}")
            if require_durable:
                raise

    def _read_deferred(self, ticket_id: str, path: Path) -> Ticket | None:
        try:
            ticket = Ticket.model_validate_json(path.read_text(encoding="utf-8"))
            if ticket.id != ticket_id:
                raise ValueError(
                    f"deferred ticket ID {ticket.id!r} does not match {ticket_id!r}"
                )
            return ticket
        except (ValueError, OSError):
            self._unreadable_ticket_paths[ticket_id] = path
            self._deferred_paths.pop(ticket_id, None)
            self._deferred_projections.pop(ticket_id, None)
            self._deferred_transition_seqs.pop(ticket_id, None)
            self._deferred_approval_ids.discard(ticket_id)
            logger.exception("Failed to load deferred ticket from %s", path)
            return None

    def _load_deferred(
        self, ticket_id: str, *, read_only: bool = False
    ) -> Ticket | None:
        """Load a deferred (closed) ticket from disk into memory.

        Called under self._lock when get_ticket finds a ticket_id
        in _deferred_paths but not in _tickets.
        """
        cached = self._deferred_projections.pop(ticket_id, None)
        if read_only and cached is not None:
            self._deferred_projections[ticket_id] = cached
            return cached.model_copy(deep=True)
        path = self._deferred_paths.pop(ticket_id, None)
        self._deferred_transition_seqs.pop(ticket_id, None)
        if path is None:
            return None
        ticket = self._read_deferred(ticket_id, path)
        if ticket is None:
            return None
        try:
            if (
                read_only
                and "benchmark_validations" not in ticket.custom_fields
                and isinstance(ticket.custom_fields.get("benchmark_validation"), dict)
            ):
                # Project the legacy manifest without committing a migration on GET.
                self._validation_manifest(ticket)
                self._deferred_projections[ticket_id] = ticket.model_copy(deep=True)
                if len(self._deferred_projections) > self.MAX_DEFERRED_PROJECTIONS:
                    self._deferred_projections.popitem(last=False)
                self._deferred_paths[ticket_id] = path
                self._deferred_transition_seqs[ticket_id] = ticket.transition_seq
                return ticket
            self._migrate_legacy_validation(ticket)
            self._tickets[ticket.id] = ticket
            self._deferred_approval_ids.discard(ticket_id)
            self._unreadable_ticket_paths.pop(ticket_id, None)
            return ticket
        except Exception:
            self._deferred_approval_ids.discard(ticket_id)
            self._unreadable_ticket_paths[ticket_id] = path
            logger.exception(f"Failed to load deferred ticket from {path}")
            return None

    def _load_from_disk(self) -> None:
        if not self._persist_dir.exists():
            return
        from state_store.status import record_store_status

        record_store_status("loading_tickets", detail="discovering_tickets")
        terminal_values = {s.value for s in TERMINAL_STATUSES}
        deferred = 0
        loaded = 0
        ticket_paths = sorted(self._persist_dir.glob("PERF-*.json"))
        total = len(ticket_paths)
        if total:
            logger.info("Found %d ticket files to load", total)
        for index, path in enumerate(ticket_paths, start=1):
            if index % 100 == 0:
                logger.info("Loading tickets: %d/%d processed", index, total)
            if index % 25 == 0 or index == total:
                record_store_status(
                    "loading_tickets",
                    detail=f"{index}/{total} tickets processed ({loaded} active, {deferred} deferred)",
                )
            ticket_id = path.stem
            try:
                raw = path.read_text(encoding="utf-8")
                # Fast status check before full validation.
                # Ticket JSON has "status":"closed" near the top.
                # Defer terminal tickets to avoid expensive
                # model_validate_json on startup.
                status, seq = self._extract_ticket_metadata(raw)
                if status in terminal_values:
                    # Index approval-bearing files while the bytes are already in
                    # hand. Unicode escapes can encode JSON property names.
                    if '"approval_requests"' in raw or r"\u" in raw:
                        fields = json.loads(raw).get("custom_fields")
                        if (
                            isinstance(fields, dict)
                            and fields.get("approval_requests", {}) != {}
                        ):
                            self._deferred_approval_ids.add(ticket_id)
                    self._deferred_paths[ticket_id] = path
                    self._deferred_transition_seqs[ticket_id] = seq
                    self._register_ticket_id(ticket_id)
                    deferred += 1
                    # Track transition_seq without validating the full model
                    # so _global_seq stays correct for new tickets.
                    if seq > self._global_seq:
                        self._global_seq = seq
                    continue
                ticket = Ticket.model_validate_json(raw)
                self._migrate_legacy_validation(ticket)
                self._tickets[ticket.id] = ticket
                self._register_ticket_id(ticket.id)
                loaded += 1
                if ticket.transition_seq > self._global_seq:
                    self._global_seq = ticket.transition_seq
            except Exception:
                self._register_ticket_id(ticket_id)
                self._unreadable_ticket_paths[ticket_id] = path
                logger.exception(f"Failed to load ticket from {path}")
        logger.info(
            "Loaded %d active tickets, deferred %d terminal tickets",
            loaded,
            deferred,
        )

    @staticmethod
    def _extract_ticket_metadata(raw: str) -> tuple[str | None, int]:
        """Read root status and transition sequence without building a model.

        Ticket files can contain very large nested custom fields, so this
        walks JSON syntax while decoding only the two scalar fields needed at
        startup. Root-level lookup avoids matching similarly named nested
        fields, and it does not depend on serialized field order.
        """
        decoder = json.JSONDecoder()
        length = len(raw)

        def skip_whitespace(index: int) -> int:
            while index < length and raw[index] in " \t\r\n":
                index += 1
            return index

        def string_end(index: int) -> int:
            if index >= length or raw[index] != '"':
                raise ValueError("expected JSON string")
            index += 1
            while index < length:
                char = raw[index]
                if char == "\\":
                    index += 2
                    continue
                if char == '"':
                    return index + 1
                index += 1
            raise ValueError("unterminated JSON string")

        def value_end(index: int) -> int:
            index = skip_whitespace(index)
            if index >= length:
                raise ValueError("missing JSON value")
            if raw[index] == '"':
                return string_end(index)
            if raw[index] not in "[{":
                while index < length and raw[index] not in ",]} \t\r\n":
                    index += 1
                return index

            stack = [raw[index]]
            index += 1
            in_string = False
            escaped = False
            while index < length and stack:
                char = raw[index]
                if in_string:
                    if escaped:
                        escaped = False
                    elif char == "\\":
                        escaped = True
                    elif char == '"':
                        in_string = False
                elif char == '"':
                    in_string = True
                elif char in "[{":
                    stack.append(char)
                elif char in "]}":
                    opening = stack.pop()
                    if (opening, char) not in (("[", "]"), ("{", "}")):
                        raise ValueError("mismatched JSON container")
                index += 1
            if stack or in_string:
                raise ValueError("unterminated JSON value")
            return index

        try:
            index = skip_whitespace(0)
            if index >= length or raw[index] != "{":
                return None, 0
            index += 1
            status: str | None = None
            transition_seq = 0
            while True:
                index = skip_whitespace(index)
                if index >= length or raw[index] == "}":
                    break
                key_end = string_end(index)
                key = decoder.decode(raw[index:key_end])
                index = skip_whitespace(key_end)
                if index >= length or raw[index] != ":":
                    return None, 0
                value_start = skip_whitespace(index + 1)
                end = value_end(value_start)
                if key == "status":
                    value = decoder.decode(raw[value_start:end])
                    status = value if isinstance(value, str) else None
                elif key == "transition_seq":
                    value = decoder.decode(raw[value_start:end])
                    transition_seq = value if isinstance(value, int) else 0
                index = skip_whitespace(end)
                if index < length and raw[index] == ",":
                    index += 1
                elif index < length and raw[index] == "}":
                    break
                else:
                    return None, 0
            return status, transition_seq
        except (IndexError, TypeError, ValueError, json.JSONDecodeError):
            return None, 0

    @staticmethod
    def _extract_transition_seq(raw: str) -> int:
        """Extract the root transition sequence without model validation."""
        return TicketStore._extract_ticket_metadata(raw)[1]

    @staticmethod
    def _is_terminal_json(raw: str, terminal_values: set[str]) -> bool:
        """Check root status without validating the full ticket model."""
        status, _ = TicketStore._extract_ticket_metadata(raw)
        return status in terminal_values
