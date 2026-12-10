from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from time import time
from typing import Any, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    model_validator,
)

from providers.iteration_budget import ITERATION_BUDGET_FIELD
from providers.tracing import PayloadDescriptor

TUNING_LEASE = "direct_tuning_lease"


def is_tuning_field(key: str) -> bool:
    return key in (
        "tuning_contract",
        "tuning_evidence",
        TUNING_LEASE,
    ) or key.startswith(("tuning_contract:", "tuning_evidence:"))


def has_tuning_fields(fields: dict[str, Any]) -> bool:
    return any(is_tuning_field(k) for k in fields)


class TuningContractConflict(ValueError):
    def __init__(self, key: str, current: dict | None, expected_revision: int) -> None:
        self.key = key
        self.current = current
        stored = current.get("revision", 0) if isinstance(current, dict) else 0
        super().__init__(
            f"tuning contract revision changed: expected {expected_revision}, "
            f"stored {stored}"
        )


def _update_apply_state(
    nic: str, item: dict, prior: dict, proof: dict, reason: object
) -> None:
    """Only the matching apply completion or explicit crash recovery can end applying."""
    from agents.provisioning.host_state import verification_failure

    finish = item.pop("finish_apply_id", None)
    recover = item.pop("recover_apply_id", None)
    if finish is not None or recover is not None:
        if prior.get("apply_state") != "applying" or prior.get("apply_id") != (
            finish or recover
        ):
            raise ValueError(f"{nic}: active apply ID changed")
        if recover is not None:
            if (
                finish is not None
                or proof
                or not isinstance(reason, str)
                or not reason.strip()
                or item["elements"] != prior["elements"]
            ):
                raise ValueError(
                    f"{nic}: recovery requires a reason and the original settings without evidence"
                )
        elif not proof:
            raise ValueError(f"{nic}: apply completion requires evidence")
    elif prior.get("apply_state") == "applying":
        if item.get("apply_id", prior["apply_id"]) != prior["apply_id"]:
            raise ValueError(f"{nic}: another apply is in progress")
        item.update(
            apply_id=prior["apply_id"],
            apply_state="applying",
            pending_verification=True,
        )
        return
    elif item.get("apply_state") == "applying":
        if not item.get("apply_id") or item.get("pending_verification") is not True:
            raise ValueError(f"{nic}: applying requires an ID and a verification hold")
        return
    if prior.get("pending_verification"):
        if verification_failure(proof, proof.get("boot_id"), item["elements"]):
            item["pending_verification"] = True
            if prior.get("apply_id"):
                item.update(apply_id=prior["apply_id"], apply_state="awaiting_proof")
        else:
            for field in ("pending_verification", "apply_id", "apply_state"):
                item.pop(field, None)


def _direct_tuning_transition(current: dict, request: object) -> dict | None:
    """Compare and swap the operation owner and SSH dispatch state under the ticket lock."""
    if not isinstance(request, dict) or not isinstance(request.get("id"), str):
        raise ValueError("direct tuning requires a lease ID and operation")
    lease_id = str(UUID(request["id"]))
    action = request.get("action")
    lease = current.get(TUNING_LEASE)
    now = time()
    if lease and lease["state"] == "idle" and lease["expires_at"] <= now:
        lease = None
    idle = {"id": lease_id, "state": "idle", "expires_at": now + 300}
    if action == "acquire":
        if any(
            k == "tuning_contract" or k.startswith("tuning_contract:") for k in current
        ):
            raise ValueError(
                "Ticket has a tuning contract; use tune_hosts for tuning changes."
            )
        if lease:
            raise ValueError("another direct tuning operation holds the lease")
        return idle
    if not lease or lease["id"] != lease_id:
        raise ValueError(
            "direct tuning lease changed; inspect the ticket and use tune_hosts"
        )
    if action == "recover":
        if not isinstance(request.get("reason"), str) or not request["reason"].strip():
            raise ValueError("direct tuning recovery requires a reason")
        return None
    transitions = {
        ("idle", "begin"): "writing",
        ("writing", "end"): "idle",
        ("idle", "release"): None,
    }
    key = (lease["state"], action)
    if not isinstance(action, str) or key not in transitions:
        raise ValueError("invalid direct tuning lease transition")
    state = transitions[key]
    if state == "idle":
        return idle
    return {"id": lease_id, "state": state} if state else None


def apply_tuning_updates(
    current: dict, fields: dict, expected_versions: dict, append_evidence: dict
) -> dict:
    """Capture the previous declaration and resolve explicit merges under the store lock."""
    from agents.provisioning.host_state import (
        canonical_host,
        contract_field,
        contract_records_by_host,
        evidence_field,
        retain_verifications,
        retained_interfaces,
        target_boot_evidence,
        validate_contract_interfaces,
    )

    if TUNING_LEASE in fields:
        if len(fields) != 1 or expected_versions or append_evidence:
            raise ValueError("direct tuning lease requires a separate operation")
        return {TUNING_LEASE: _direct_tuning_transition(current, fields[TUNING_LEASE])}

    evidence_updates = {}
    if any(is_tuning_field(k) and not k.startswith("tuning_contract:") for k in fields):
        raise ValueError(
            "use append_evidence for evidence and revisioned fields for contracts"
        )
    for key, record in append_evidence.items():
        host, nic = record.get("host"), record.get("interface")
        if (
            not isinstance(host, str)
            or not isinstance(nic, str)
            or key != evidence_field(host, nic)
        ):
            raise ValueError("invalid tuning evidence identity")
        stored = current.get(key)
        records = stored.get("records") if isinstance(stored, dict) else None
        history = (
            [
                r
                for r in records
                if isinstance(r, dict)
                and r.get("host") == host
                and r.get("interface") == nic
            ]
            if isinstance(records, list)
            else []
        )
        identity = ("host", "interface", "at", "boot_id", "contract_hash")
        for i, old in enumerate(history):
            if all(old.get(k) == record.get(k) for k in identity):
                # On a collision keep failure visible even when success is replayed.
                if old.get("ok") is True and record.get("ok") is not True:
                    history = [*history[:i], record, *history[i + 1 :]]
                break
        else:
            history = retain_verifications([*history, record])
        evidence_updates[key] = {"host": host, "interface": nic, "records": history}

    updates = {**fields, **evidence_updates}
    contract_keys = {k for k in fields if k.startswith("tuning_contract:")}
    if contract_keys != expected_versions.keys():
        raise ValueError("each tuning contract requires an expected version")
    lease = current.get(TUNING_LEASE)
    if contract_keys and lease:
        if lease["state"] != "idle":
            raise ValueError("direct tuning SSH write in progress")
        updates[TUNING_LEASE] = None
    for key in contract_keys:
        value = fields[key]
        if not isinstance(value, dict) or not isinstance(value.get("host"), str):
            raise ValueError("tuning contract requires a host")
        entry = dict(value)
        host = canonical_host(entry["host"], current)
        if (
            key != contract_field(host)
            or entry.get("version") != 2
            or entry.get("complete") is not True
        ):
            raise ValueError("invalid tuning contract identity or schema")
        interfaces = entry.get("interfaces")
        if not isinstance(interfaces, dict) or not interfaces:
            raise ValueError(
                f"{host}: declare at least one interface with verifiable settings"
            )
        previous = contract_records_by_host(current).get(host)
        revision = previous.get("revision", 0) if previous else 0
        if expected_versions[key] != revision:
            raise TuningContractConflict(key, previous, expected_versions[key])
        entry["revision"] = revision + 1
        if not isinstance(entry.get("warnings", []), list) or not all(
            isinstance(w, str) for w in entry.get("warnings", [])
        ):
            raise ValueError("warnings must be a list of strings")
        merge = entry.pop("replace", True) is False
        remove = entry.pop("remove_interfaces", [])
        if not isinstance(remove, list) or not all(
            isinstance(n, str) and n.strip() for n in remove
        ):
            raise ValueError("remove_interfaces must list interface names")
        if interfaces.keys() & set(remove):
            raise ValueError("cannot declare and remove the same interface")
        old = previous["interfaces"] if previous else {}
        omitted = old.keys() - interfaces.keys()
        evidence = list(target_boot_evidence(current | evidence_updates, host))
        protected = {rec["interface"] for rec in evidence}
        retained = retained_interfaces(
            old, interfaces, replace=not merge, remove=remove, evidence=evidence
        )
        recovering = {
            nic
            for nic, item in interfaces.items()
            if old.get(nic, {}).get("apply_state") == "applying"
            and isinstance(item, dict)
            and item.get("recover_apply_id") is not None
            and item.get("elements") == old[nic]["elements"]
        }
        entry["interfaces"] = validate_contract_interfaces(
            {**retained, **interfaces}, retained=retained.keys() | recovering
        )
        pending = {nic for nic in omitted if old[nic].get("pending_verification")}
        for nic in omitted.intersection(remove):
            if old[nic].get("apply_state") == "applying":
                raise ValueError(f"{nic}: recover the active apply before removal")
        for nic, item in entry["interfaces"].items():
            prior = old.get(nic, {})
            proof = append_evidence.get(evidence_field(host, nic), {})
            _update_apply_state(nic, item, prior, proof, entry.get("reason"))
        if previous:
            entry["previous"] = {k: v for k, v in previous.items() if k != "previous"}
            interfaces = {nic: entry["interfaces"][nic] for nic in interfaces}
            warnings = set(entry.get("warnings", []))
            if isinstance(previous.get("warnings"), list):
                warnings.update(
                    w
                    for w in previous["warnings"]
                    if isinstance(w, str)
                    and (
                        (merge and w.partition(": ")[0] in retained)
                        or w.endswith(
                            (
                                ": explicitly removed verified interface",
                                ": explicitly removed pending interface",
                            )
                        )
                        or ": dropped verified " in w
                    )
                )
            warnings.difference_update(
                f"{nic}: explicitly removed verified interface" for nic in interfaces
            )
            warnings.difference_update(
                f"{nic}: dropped verified {element}"
                for nic, item in interfaces.items()
                for element in item["elements"]
            )
            warnings.difference_update(
                f"{nic}: explicitly removed pending interface" for nic in interfaces
            )
            warnings.difference_update(
                f"{nic}: retained pending verification; verify or list in remove_interfaces"
                for nic in old.keys() - (pending - set(remove))
            )
            warnings.update(
                f"{nic}: explicitly removed verified interface"
                for nic in omitted.intersection(remove, protected)
            )
            warnings.update(
                f"{nic}: retained pending verification; verify or list in remove_interfaces"
                for nic in pending - set(remove)
            )
            warnings.update(
                f"{nic}: explicitly removed pending interface"
                for nic in pending.intersection(remove)
            )
            for rec in evidence:
                nic = rec["interface"]
                if nic not in interfaces or not isinstance(old.get(nic), dict):
                    continue
                previous_elements = old[nic].get("elements")
                verified = rec.get("verified_elements")
                if not isinstance(previous_elements, dict) or not isinstance(
                    verified, list
                ):
                    continue
                removed = previous_elements.keys() - interfaces[nic]["elements"].keys()
                warnings.update(
                    f"{nic}: dropped verified {element}"
                    for element in removed
                    if element in verified
                )
            entry["warnings"] = sorted(warnings)
        updates[key] = entry
    return updates


def contains_kernel_reserved(value: object) -> bool:
    """Reject caller-supplied control records, including nested import payloads."""
    if isinstance(value, dict):
        return any(
            key in {"kernel_change_intents", "kernel_transitions", "approval_requests"}
            or contains_kernel_reserved(item)
            for key, item in value.items()
        )
    if isinstance(value, list):
        return any(contains_kernel_reserved(item) for item in value)
    return False


class TicketStatus(str, Enum):
    NEW = "new"
    TRIAGE_PENDING = "triage_pending"
    AWAITING_HARDWARE = "awaiting_hardware"
    PREPARING_PLATFORM = "preparing_platform"
    AWAITING_PROVISION = "awaiting_provision"
    EXECUTING_BENCHMARK = "executing_benchmark"
    AWAITING_REVIEW = "awaiting_review"
    AWAITING_TEARDOWN = "awaiting_teardown"
    AWAITING_CUSTOMER_GUIDANCE = "awaiting_customer_guidance"
    RETROSPECTIVE_PENDING = "retrospective_pending"
    CLOSED = "closed"

    # Data analysis before hardware provisioning
    ANALYZING = "analyzing"

    # Custom image build before hardware provisioning
    BUILDING_IMAGE = "building_image"

    # Recursive investigation loop statuses (RHIVOS 03A)
    GATHERING_CONTEXT = "gathering_context"
    PLANNING_INVESTIGATION = "planning_investigation"
    EVALUATING_CONVERGENCE = "evaluating_convergence"
    COORDINATING_FLEET = "coordinating_fleet"
    SYNTHESIZING_RESULTS = "synthesizing_results"


TERMINAL_STATUSES: set[TicketStatus] = {TicketStatus.CLOSED}
PAUSED_STATUSES: set[TicketStatus] = {TicketStatus.AWAITING_CUSTOMER_GUIDANCE}
NON_DISPATCHABLE_STATUSES: set[TicketStatus] = TERMINAL_STATUSES | PAUSED_STATUSES

VALID_TRANSITIONS: dict[TicketStatus, list[TicketStatus]] = {
    # --- Original linear pipeline ---
    TicketStatus.NEW: [TicketStatus.TRIAGE_PENDING],
    TicketStatus.TRIAGE_PENDING: [
        TicketStatus.AWAITING_HARDWARE,
        TicketStatus.ANALYZING,  # data analysis path
        TicketStatus.BUILDING_IMAGE,  # custom image build
        TicketStatus.GATHERING_CONTEXT,  # investigation path
        TicketStatus.AWAITING_CUSTOMER_GUIDANCE,
    ],
    TicketStatus.AWAITING_HARDWARE: [
        TicketStatus.PREPARING_PLATFORM,
        TicketStatus.AWAITING_PROVISION,  # providers that return ready hosts
        TicketStatus.GATHERING_CONTEXT,  # investigation redirect
        TicketStatus.COORDINATING_FLEET,  # fleet: no boards available
        TicketStatus.AWAITING_CUSTOMER_GUIDANCE,
    ],
    TicketStatus.PREPARING_PLATFORM: [
        TicketStatus.AWAITING_PROVISION,
        TicketStatus.AWAITING_HARDWARE,  # allocation changed during resume
        TicketStatus.COORDINATING_FLEET,  # fleet: flash failed
        TicketStatus.AWAITING_CUSTOMER_GUIDANCE,
    ],
    TicketStatus.AWAITING_PROVISION: [
        TicketStatus.EXECUTING_BENCHMARK,
        TicketStatus.AWAITING_HARDWARE,  # handoff retry
        TicketStatus.AWAITING_TEARDOWN,  # plan-driven
        TicketStatus.AWAITING_REVIEW,  # plan-driven
        TicketStatus.AWAITING_CUSTOMER_GUIDANCE,
    ],
    TicketStatus.EXECUTING_BENCHMARK: [
        TicketStatus.AWAITING_REVIEW,
        TicketStatus.EVALUATING_CONVERGENCE,  # investigation path
        TicketStatus.COORDINATING_FLEET,  # fleet iteration
        TicketStatus.AWAITING_PROVISION,  # handoff retry
        TicketStatus.AWAITING_TEARDOWN,  # plan-driven teardown after benchmark
        TicketStatus.AWAITING_HARDWARE,  # plan-driven infrastructure cycle
        TicketStatus.AWAITING_CUSTOMER_GUIDANCE,
    ],
    TicketStatus.AWAITING_REVIEW: [
        TicketStatus.AWAITING_TEARDOWN,
        TicketStatus.SYNTHESIZING_RESULTS,  # record findings
        TicketStatus.ANALYZING,  # loop back to data analysis
        TicketStatus.TRIAGE_PENDING,  # ad-hoc rerun loop
        TicketStatus.EXECUTING_BENCHMARK,  # plan-driven re-benchmark
        TicketStatus.AWAITING_HARDWARE,  # plan-driven infrastructure cycle
        TicketStatus.AWAITING_PROVISION,  # plan-driven re-provision
        TicketStatus.AWAITING_CUSTOMER_GUIDANCE,
    ],
    TicketStatus.AWAITING_TEARDOWN: [
        TicketStatus.RETROSPECTIVE_PENDING,
        TicketStatus.CLOSED,
        TicketStatus.AWAITING_HARDWARE,  # plan-driven infrastructure cycle
        TicketStatus.AWAITING_PROVISION,  # plan-driven
        TicketStatus.EXECUTING_BENCHMARK,  # plan-driven
        TicketStatus.AWAITING_REVIEW,  # plan-driven
        TicketStatus.AWAITING_CUSTOMER_GUIDANCE,
    ],
    TicketStatus.AWAITING_CUSTOMER_GUIDANCE: [],  # filled dynamically
    TicketStatus.RETROSPECTIVE_PENDING: [
        TicketStatus.CLOSED,
    ],
    TicketStatus.CLOSED: [],
    # --- Data analysis path ---
    # Analyzing: query external data sources and prior ticket
    # results to investigate without provisioning hardware.
    # Skip forward to review if conclusive, or continue to
    # the hardware pipeline if new measurements are needed.
    TicketStatus.ANALYZING: [
        TicketStatus.AWAITING_REVIEW,  # analysis conclusive
        TicketStatus.AWAITING_HARDWARE,  # need benchmark data
        TicketStatus.BUILDING_IMAGE,  # custom build needed
        TicketStatus.AWAITING_CUSTOMER_GUIDANCE,
    ],
    # Custom image build: deterministic, no LLM.
    TicketStatus.BUILDING_IMAGE: [
        TicketStatus.AWAITING_HARDWARE,  # build complete
        TicketStatus.AWAITING_CUSTOMER_GUIDANCE,  # build failed
    ],
    # --- Recursive investigation loop ---
    # Gathering context: check Investigation Records for dedup,
    # collect change-context from source control.
    TicketStatus.GATHERING_CONTEXT: [
        TicketStatus.ANALYZING,  # analyze existing data first
        TicketStatus.PLANNING_INVESTIGATION,
        TicketStatus.RETROSPECTIVE_PENDING,  # dedup match, skip to retro
        TicketStatus.AWAITING_CUSTOMER_GUIDANCE,
    ],
    # Planning investigation: form test plan from hypothesis.
    # Aligns with upstream #59 (concurrent agent negotiation)
    # and #92 (multi-turn execution sequences).
    TicketStatus.PLANNING_INVESTIGATION: [
        TicketStatus.AWAITING_PROVISION,  # plan agreed, provision
        TicketStatus.AWAITING_HARDWARE,  # need new resources
        TicketStatus.AWAITING_CUSTOMER_GUIDANCE,
    ],
    # Evaluating convergence: assess results after benchmark.
    # Loop-back to planning (refine params) or provision
    # (tainted hardware). Supports #92 multi-turn by allowing
    # the evaluate agent to sequence additional benchmark runs.
    TicketStatus.EVALUATING_CONVERGENCE: [
        TicketStatus.ANALYZING,  # loop back to data analysis
        TicketStatus.PLANNING_INVESTIGATION,  # refine params
        TicketStatus.PREPARING_PLATFORM,  # re-provision hardware
        TicketStatus.AWAITING_PROVISION,  # re-install harness only
        TicketStatus.SYNTHESIZING_RESULTS,  # convergence gate met
        TicketStatus.AWAITING_CUSTOMER_GUIDANCE,  # manual interrupt
    ],
    # Fleet coordinator: record host result, check exhaustion,
    # route to next board or convergence evaluation.
    TicketStatus.COORDINATING_FLEET: [
        TicketStatus.AWAITING_HARDWARE,  # next board
        TicketStatus.EVALUATING_CONVERGENCE,  # fleet complete
        TicketStatus.AWAITING_CUSTOMER_GUIDANCE,  # error
    ],
    # Synthesizing results: produce Investigation Record,
    # action handoff.
    TicketStatus.SYNTHESIZING_RESULTS: [
        TicketStatus.AWAITING_TEARDOWN,
        TicketStatus.AWAITING_CUSTOMER_GUIDANCE,
    ],
}


class Comment(BaseModel):
    id: str
    author: str
    body: str
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class ApprovalRequest(BaseModel):
    """Immutable benchmark approval intent with a CAS-resolved lifecycle."""

    approval_request_id: str = Field(pattern=r"^apr-[a-f0-9]{32}$")
    ticket_id: str
    kind: Literal["benchmark_run_file", "kernel_change"] = "benchmark_run_file"
    kernel_reboot_reserved: bool = False
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    created_by: str = ""
    waiter_owner: str | None = None
    invocation_id: str | None = None
    tool_call_id: str | None = None
    session_id: str | None = None
    session_epoch: str | None = None
    validation_id: str
    creation_request_hash: str | None = None
    attempt_no: int | None = None
    attempt_id: str | None = None
    execution_intent_id: str | None = None
    legacy_execution_intent_id: str | None = None
    previous_execution_intent_id: str | None = None
    automatic_attempt_no: int | None = None
    presented_run_file_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    execution_intent_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    summary: str = ""
    status: Literal[
        "pending", "approved", "changes_requested", "rejected", "cancelled", "expired"
    ] = "pending"
    resolved_at: datetime | None = None
    resolved_by: str | None = None
    resolution_comment_id: str | None = None
    resolution_reason: str | None = None
    # Canonical hash of the material resolution-request fields, recorded at
    # resolution time so an identical replay after an ambiguous send can be
    # recognized as idempotent instead of surfacing a raw 409 (#1386).
    resolution_request_hash: str | None = None
    consumed_at: datetime | None = None
    expires_at: datetime | None = None
    ticket_attempt: str | None = None
    claim_id: str | None = None
    # Server-derived evidence (#1385): the multiplex role map of the
    # immutable validated run file, computed at approval-creation time so
    # the human sees the JSON's actual roles next to the LLM-authored
    # summary. Clients never supply it.
    mv_params_roles: dict[str, list[str]] | None = None
    record_version: int = 1


class CreateApprovalRequest(BaseModel):
    kind: Literal["benchmark_run_file", "kernel_change"] = "benchmark_run_file"
    automatic_attempt_no: int | None = Field(default=None, gt=0)
    validation_id: str = Field(min_length=1, max_length=255)
    presented_run_file_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    execution_intent_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    summary: str = Field(default="", max_length=4096)
    invocation_id: str | None = None
    tool_call_id: str | None = None
    session_id: str | None = None
    session_epoch: str | None = None
    waiter_owner: str | None = None
    ticket_attempt: str | None = None
    claim_id: str | None = None
    expires_at: datetime | None = None


class ResolveApprovalRequest(BaseModel):
    decision: Literal["approved", "changes_requested", "rejected", "cancelled"]
    comment_id: str | None = None
    comment: str | None = Field(default=None, max_length=4096)
    reason: str | None = Field(default=None, max_length=4096)
    validation_id: str | None = None
    presented_run_file_digest: str | None = None
    execution_intent_digest: str | None = None


class ConsumeApprovalRequest(BaseModel):
    """Execution-side single-use capability check for an approval."""

    kind: Literal["benchmark_run_file", "kernel_change"] = "benchmark_run_file"
    kernel_action: Literal["install", "select_default", "reboot"] | None = None
    validation_id: str = Field(min_length=1, max_length=255)
    presented_run_file_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    execution_intent_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    session_id: str | None = None
    session_epoch: str | None = None
    ticket_attempt: str | None = None
    claim_id: str | None = None


class Ticket(BaseModel):
    id: str
    summary: str
    description: str
    status: TicketStatus = TicketStatus.NEW
    custom_fields: dict[str, Any] = Field(default_factory=dict)
    comments: list[Comment] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    previous_status: TicketStatus | None = None
    status_trail: list[str] = Field(default_factory=lambda: ["new"])
    transition_seq: int = 0
    created_by: str = ""
    owners: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _backfill_status_trail(self) -> "Ticket":
        """Ensure status_trail reflects current status for existing tickets.

        Tickets persisted before status_trail was added will load
        with the default ["new"]. If the ticket's actual status
        differs, append it so the dashboard shows at least the
        current state.
        """
        if self.status_trail == ["new"] and self.status != TicketStatus.NEW:
            self.status_trail.append(self.status.value)
        return self


class CreateTicketRequest(BaseModel):
    summary: str
    description: str
    custom_fields: dict[str, Any] = Field(default_factory=dict)
    owners: list[str] | None = None

    @model_validator(mode="after")
    def _reject_reserved_validation_fields(self) -> "CreateTicketRequest":
        if "host_bindings" in self.custom_fields:
            raise ValueError("host_bindings is an application-owned registry")
        if "provisioning_host_snapshot" in self.custom_fields:
            raise ValueError("Provisioning host snapshots are server-owned")
        if "foreman_reinstall_state" in self.custom_fields:
            raise ValueError("Foreman reinstall checkpoints are server-owned")
        if has_tuning_fields(self.custom_fields) or contains_kernel_reserved(
            self.custom_fields
        ):
            raise ValueError("kernel control and approval fields are server-owned")
        if ITERATION_BUDGET_FIELD in self.custom_fields:
            raise ValueError("iteration budget records are reserved")
        protected = _VALIDATION_RESERVED_FIELDS.intersection(self.custom_fields)
        if protected:
            raise ValueError("benchmark validation fields are reserved")
        return self


class TransitionRequest(BaseModel):
    status: TicketStatus
    comment: str | None = None
    # Imported fixtures remain blocked even if their status is edited.  A
    # reviewed resume is an explicit, auditable opt-in rather than an
    # incidental transition from awaiting_customer_guidance.
    reviewed_resume: bool = False


class KernelControlRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["intent", "transition", "dispatch_boots"]
    record_id: str = Field(min_length=1, max_length=255)
    expected_version: StrictInt = Field(ge=0)
    record: dict[str, Any]


class ComparisonEvidenceSnapshot(BaseModel):
    """Ticket evidence that must remain unchanged while a comparison commits."""

    model_config = ConfigDict(extra="forbid")

    benchmark_execution_validation_id: StrictStr | None
    run_id: StrictStr | None
    benchmark_status: StrictStr | None


class HarnessInstallRecord(BaseModel):
    """A single host's harness install provenance entry (#1382)."""

    model_config = ConfigDict(extra="forbid")

    host: StrictStr
    harness: StrictStr
    install_path: StrictStr = ""


class HarnessInstallsRequest(BaseModel):
    """Server-owned record of harness installs performed by this ticket."""

    model_config = ConfigDict(extra="forbid")

    records: list[HarnessInstallRecord]


class UpdateFieldsRequest(BaseModel):
    fields: dict[str, Any] = Field(default_factory=dict)
    append_evidence: dict[str, dict] = Field(default_factory=dict)
    expected_contract_versions: dict[str, StrictInt] = Field(default_factory=dict)
    require_unsuperseded_validation_id: StrictStr | None = Field(
        default=None, min_length=1, max_length=255
    )
    expected_execution_plan: dict[str, Any] | None = None
    expected_comparison_evidence: ComparisonEvidenceSnapshot | None = None


class HostBindingsRequest(BaseModel):
    """Conditional update for the application-owned ticket host registry."""

    model_config = ConfigDict(extra="forbid")

    bindings: dict[str, Any]
    expected_bindings: dict[str, Any] = Field(default_factory=dict)
    source: Literal[
        "ticket_allocation",
        "crucible_metadata",
        "crucible_run_config",
        "resource_allocation",
        "authorized_user_correction",
        "authorized_operator_correction",
    ]


class HostBindingsLaunchFenceRequest(BaseModel):
    """Claim the registry snapshot for one imminent benchmark launch."""

    model_config = ConfigDict(extra="forbid")

    launch_id: StrictStr = Field(min_length=1, max_length=128)
    validation_id: StrictStr = Field(min_length=1, max_length=255)
    host_bindings_fingerprint: StrictStr = Field(pattern=r"^[a-f0-9]{64}$")
    controller_assignment_fingerprint: StrictStr | None = Field(
        default=None, pattern=r"^[a-f0-9]{64}$"
    )


class HostBindingsLaunchFenceReconciliationRequest(BaseModel):
    """Release a stale launch fence after external outcome reconciliation."""

    model_config = ConfigDict(extra="forbid")

    resolution: Literal["launch_confirmed", "launch_not_started"]
    resolution_reference: StrictStr = Field(min_length=1, max_length=128)


class ExtendIterationsRequest(BaseModel):
    """A retryable addition, explicit unlimited control, or legacy migration."""

    additional_iterations: StrictInt = Field(ge=0)
    request_id: StrictStr = Field(min_length=1, max_length=128)
    agent_type: StrictStr | None = None
    make_unlimited: StrictBool = False

    @model_validator(mode="after")
    def _validate_unlimited(self) -> "ExtendIterationsRequest":
        if self.make_unlimited and self.additional_iterations:
            raise ValueError("make_unlimited requires zero additional_iterations")
        return self


class OrchestratorLease(BaseModel):
    """The state-store-owned fencing lease for an active orchestrator."""

    session_id: UUID
    instance_name: str = Field(min_length=1, max_length=255)
    host: str = Field(min_length=1, max_length=255)
    pid: int = Field(gt=0)
    process_start_id: str = Field(min_length=1, max_length=255)
    epoch: int = Field(gt=0)
    acquired_at: datetime
    renewed_at: datetime
    expires_at: datetime


class AcquireOrchestratorLeaseRequest(BaseModel):
    session_id: UUID
    instance_name: str = Field(min_length=1, max_length=255)
    host: str = Field(min_length=1, max_length=255)
    pid: int = Field(gt=0)
    process_start_id: str = Field(min_length=1, max_length=255)
    ttl_seconds: float = Field(gt=0, le=3600)


class RenewOrchestratorLeaseRequest(BaseModel):
    session_id: UUID
    epoch: int = Field(gt=0)
    ttl_seconds: float = Field(gt=0, le=3600)


class ReleaseOrchestratorLeaseRequest(BaseModel):
    session_id: UUID
    epoch: int = Field(gt=0)


# Server-owned harness install provenance (#1382): only this record
# authorizes harness removal at teardown, so it must never be writable
# through the generic fields PATCH.
_HARNESS_PROVENANCE_FIELD = "harness_install_provenance"

_VALIDATION_RESERVED_FIELDS = frozenset(
    {
        "benchmark_validation",
        "benchmark_validations",
        "benchmark_validation_records",
        "benchmark_validation_manifest",
        "validated_run_file",
        "host_bindings_launch_fence",
    }
)

# These fields are written only by the managed-instance import and reviewed
# resume flows.  Generic field updates must not be able to erase the fixture
# boundary or forge its provenance.
IMPORTED_FIXTURE_RESERVED_FIELDS = frozenset(
    {
        "imported_fixture",
        "imported_fixture_reviewed",
        "import_provenance",
        "resume_requires_review",
    }
)


def imported_fixture_reserved_field(key: object) -> bool:
    """Return whether a key names protected fixture control metadata.

    Normalize separators and casing so JSON aliases such as camelCase or
    hyphenated names cannot evade the generic update guard.  Callers recurse
    through nested custom-field objects separately.
    """
    if not isinstance(key, str):
        return False
    normalized = "".join(character for character in key.lower() if character.isalnum())
    return any(
        normalized == "".join(character for character in field if character.isalnum())
        for field in IMPORTED_FIXTURE_RESERVED_FIELDS
    )


class InvalidationReason(str, Enum):
    RELEVANT_PARAMETERS_CHANGED = "relevant_parameters_changed"
    CONTROLLER_CHANGED = "controller_changed"
    VALIDATOR_REVOKED = "validator_revoked"
    OPERATOR_INVALIDATED = "operator_invalidated"
    RUN_FILE_CHANGED = "run_file_changed"
    TICKET_REPLANNED = "ticket_replanned"


class ValidationRecordV1(BaseModel):
    """Controller-attested validation evidence; ordinary users cannot create it."""

    # Provenance is server-authoritative: the API constructs creator from the
    # bound capability and request identity rather than accepting client data.
    model_config = ConfigDict(extra="forbid")

    validation_id: str = Field(pattern=r"^val-[a-f0-9]{32}$")
    approval_scoped_attempts: bool = False
    # Wave-7 execution fencing binds a durable operation to the validation
    # that authorized it.  Keep these optional so validation records created
    # before that extension remain readable and addressable.
    attempt_id: str | None = Field(default=None, min_length=1, max_length=128)
    execution_intent_id: str | None = Field(default=None, min_length=1, max_length=128)
    execution_plan_step_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=255,
    )
    run_file: dict[str, Any]
    runfile_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    host_bindings_fingerprint: str | None = Field(
        default=None,
        pattern=r"^[a-f0-9]{64}$",
    )
    controller_assignment_fingerprint: str | None = Field(
        default=None,
        pattern=r"^[a-f0-9]{64}$",
    )
    harness: Literal["crucible"]
    controller: str = Field(min_length=1, max_length=255)
    params_fingerprint: str = Field(min_length=1, max_length=64)
    execution_plan_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    execution_intent_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    run_command: str = Field(min_length=1, max_length=500)
    validator_command: str = Field(min_length=1, max_length=500)
    validator_version: str = Field(min_length=1, max_length=128)
    # Crucible MCP execution metadata is present only for contract-v3 records.
    # Optional fields keep pre-MCP validation records addressable without a
    # data migration.
    execution_transport: Literal["crucible_mcp"] | None = None
    mcp_contract_version: str | None = Field(
        default=None,
        min_length=1,
        max_length=32,
    )
    crucible_idempotency_key: str | None = Field(
        default=None,
        min_length=1,
        max_length=512,
    )
    # Controller output is never embedded in validation records.  This
    # descriptor has only redacted, bounded metadata and an optional private
    # content-addressed reference.
    validation_output: PayloadDescriptor


class CreateValidationRequest(BaseModel):
    """Create one immutable benchmark-validation record using a manifest CAS."""

    record: ValidationRecordV1
    expected_version: StrictInt = Field(ge=0)


class SupersedeValidationRequest(BaseModel):
    """Append an immutable supersession record using a manifest CAS."""

    validation_id: str
    replacement_validation_id: str | None = None
    reason: InvalidationReason
    expected_version: StrictInt = Field(ge=0)


class AddCommentRequest(BaseModel):
    author: str
    body: str


class StopMode(str, Enum):
    GRACEFUL = "graceful"
    HARD = "hard"


class StopRequest(BaseModel):
    mode: StopMode = StopMode.GRACEFUL


class AbortRequest(BaseModel):
    reason: str = Field(
        default="User requested abort",
        max_length=500,
    )


class ClaimRequest(BaseModel):
    owner: str
    duration_seconds: int = 300
    session_id: UUID | None = None
    epoch: int | None = Field(default=None, gt=0)
    claim_id: str | None = Field(default=None, min_length=1, max_length=128)
    instance_name: str | None = Field(default=None, max_length=255)
