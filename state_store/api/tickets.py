from __future__ import annotations

import hashlib
import logging
import secrets
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from orchestrator.config import OrchestratorConfig
from providers.iteration_budget import DEFAULT_AGENT_ITERATIONS, STATUS_AGENT_MAP

from ..auth import Principal, require_write_access
from ..models import (
    ClaimRequest,
    CreateTicketRequest,
    ExtendIterationsRequest,
    HarnessInstallsRequest,
    HostBindingsLaunchFenceReconciliationRequest,
    HostBindingsLaunchFenceRequest,
    HostBindingsRequest,
    KernelControlRequest,
    TicketStatus,
    TuningContractConflict,
    UpdateFieldsRequest,
    has_tuning_fields,
    is_tuning_field,
)
from ..store import (
    ClaimFenceError,
    ComparisonEvidenceChangedError,
    ExecutionPlanChangedError,
    HostBindingsChangedError,
    HostBindingsFenceNarrowingError,
    LaunchFenceConflict,
    TicketDispatchBlocked,
    TicketNotFound,
    ValidationSupersededError,
)
from ..trace_store import TraceStoreWriteError
from .action_hints import after_create
from .fencing import mutation_fence

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/tickets", tags=["tickets"])


async def _require_claim_control(request: Request) -> Principal:
    """Restrict claim control-plane operations to trusted principals."""
    principal = getattr(request.state, "principal", None)
    if principal is None or (principal.kind != "service" and not principal.is_admin):
        raise HTTPException(
            status_code=403,
            detail="ticket claim control requires service or admin authentication",
        )
    return principal


def _require_process_claim_identity(
    store, ticket_id: str, body: ClaimRequest, *, require_claim_id: bool = False
) -> None:
    """Require an active state-store leader and exact claim attempt identity."""
    try:
        store.require_claim_fence(ticket_id, body.session_id, body.epoch)
        if require_claim_id and not body.claim_id:
            store.reject_claim_fence(
                ticket_id,
                "claim_owned_by_other_session",
                "claim_id is required for renew/release",
            )
    except ClaimFenceError as e:
        raise HTTPException(
            status_code=409,
            detail={"reason": e.reason, "message": str(e)},
        ) from e


# Custom fields stripped from list responses to reduce payload size.
# These are only needed by agents resuming work via the single-ticket
# GET endpoint, not by the browser list page or the orchestrator's
# dispatch/stop-request polling.
_HEAVY_FIELDS = {
    "previous_messages",
    "detailed_analysis",
    "review_summary",
    "execution_plan",
    "run_file_used",
    "validated_run_file",
    "host_inventory",
    "parsed_specs",
    "chart_data",
    "chart_ref",
    "retrospective",
    "scoped_context",
    "hypothesis",
    "recommendations",
    "key_metrics",
    "configuration_applied",
    "follow_up_needed",
    "_usage_summary",
}


def _strip_heavy_fields(ticket: dict) -> dict:
    cf = ticket.get("custom_fields")
    if cf:
        ticket = dict(ticket)
        ticket["custom_fields"] = {
            k: v
            for k, v in cf.items()
            if k not in _HEAVY_FIELDS and not is_tuning_field(k)
        }
    return ticket


def _get_store(request: Request):
    return request.app.state.store


def _get_principal(request: Request) -> Principal:
    return request.state.principal


def _is_multi_user(request: Request) -> bool:
    return getattr(request.app.state, "multi_user", False)


def _check_creation_quota(
    request: Request,
    created_by: str,
) -> str | None:
    """Advisory quota check at ticket creation.

    Returns a warning string if the user is over quota,
    None otherwise.  Never blocks creation in phase 1
    (warn-only).
    """
    if not created_by or not _is_multi_user(request):
        return None
    try:
        from providers.quota import (
            UsageLedger,
            check_user_quota,
            quota_from_config,
        )

        user_store = getattr(request.app.state, "user_store", None)
        if user_store is None:
            return None
        config = getattr(request.app.state, "config_raw", {})
        user = user_store.get_user(created_by)
        user_quota = user.llm_quota
        if user_quota is None:
            user_quota = quota_from_config(config)
        if user_quota is None:
            return None

        ledger = UsageLedger()
        result = check_user_quota(
            created_by,
            user_quota,
            None,
            ledger,
            is_service_account=user.service_account,
        )
        ledger.close()
        if result.exceeded:
            return "; ".join(result.reasons)
    except Exception:
        logger.debug("Quota check at creation failed", exc_info=True)
    return None


@router.post("")
def create_ticket(body: CreateTicketRequest, request: Request):
    store = _get_store(request)
    principal = _get_principal(request)
    multi_user = _is_multi_user(request)

    created_by = ""
    owners: list[str] = []

    if multi_user and principal.kind == "user":
        created_by = principal.username
        owners = list(body.owners) if body.owners else [principal.username]
        if principal.username not in owners:
            owners.append(principal.username)
    elif body.owners:
        owners = list(body.owners)

    # Advisory quota check at creation time.
    quota_warning = _check_creation_quota(request, created_by)

    # Normalize directives at creation time so tickets always
    # start with canonical keys regardless of user terminology. An explicit
    # JSON null means "no directives" and is stored as absence; non-null
    # values must be objects (normalize_directives enforces that).
    normalization_report: str | None = None
    if body.custom_fields and "directives" in body.custom_fields:
        try:
            if body.custom_fields["directives"] is None:
                body.custom_fields.pop("directives")
            else:
                import providers.skills.boot_time  # noqa: F401 — register aliases
                from providers.directives import (
                    format_normalization_report,
                    normalize_directives,
                )

                normalized, applied, unrecognized = normalize_directives(
                    body.custom_fields["directives"]
                )
                body.custom_fields["directives"] = normalized
                normalization_report = format_normalization_report(
                    applied, unrecognized
                )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    try:
        ticket = store.create_ticket(
            body,
            created_by=created_by,
            owners=owners,
        )
    except ValueError as e:
        # Reserved-field and verbatim-directive rejections from the store
        # are authoring errors, not server faults.
        raise HTTPException(status_code=422, detail=str(e)) from e

    if normalization_report:
        from state_store.models import AddCommentRequest

        store.add_comment(
            ticket.id,
            AddCommentRequest(author="system", body=normalization_report),
        )
        # Re-fetch so the response includes the comment
        ticket = store.get_ticket(ticket.id)

    result = ticket.model_dump(mode="json")
    result["action_required"] = after_create(ticket)
    if quota_warning:
        result["quota_warning"] = quota_warning
    return result


_SUMMARY_FIELDS = ("id", "summary", "status", "owners", "created_at", "updated_at")

# Outcome-relevant custom_fields included in summary responses
# so the dashboard can render the Outcome column without fetching
# full ticket data.
_OUTCOME_FIELDS = {
    "verdict",
    "dedup_result",
    "synthesis_result",
    "evaluation_result",
    "analysis_result",
    "abort_requested",
    "stop_requested",
}


@router.get("")
def list_tickets(
    request: Request,
    status: TicketStatus | None = Query(None),
    exclude_status: TicketStatus | None = Query(None),
    fields: str | None = Query(None),
):
    store = _get_store(request)
    tickets = store.list_tickets(status=status)
    if exclude_status is not None:
        tickets = [t for t in tickets if t.status != exclude_status]
    if fields == "summary":
        result = []
        for t in tickets:
            d = t.model_dump(mode="json")
            row = {k: d[k] for k in _SUMMARY_FIELDS}
            cf = d.get("custom_fields", {})
            outcome_cf = {k: v for k, v in cf.items() if k in _OUTCOME_FIELDS}
            if outcome_cf:
                row["custom_fields"] = outcome_cf
            result.append(row)
        return result
    return [_strip_heavy_fields(t.model_dump(mode="json")) for t in tickets]


@router.get("/claim-reconciliation", dependencies=[Depends(_require_claim_control)])
def claim_reconciliation(
    request: Request,
    after: str | None = Query(None),
    limit: int = Query(100, ge=1, le=500),
):
    tickets, next_cursor, read_errors = (
        request.app.state.store.list_ticket_claim_reconciliation_page(
            after_id=after,
            limit=limit,
            scan_limit=1000,
        )
    )
    return {
        "tickets": tickets,
        "next_cursor": next_cursor,
        "read_errors": read_errors,
    }


@router.get("/{ticket_id}")
def get_ticket(ticket_id: str, request: Request):
    store = _get_store(request)
    try:
        return store.get_ticket(ticket_id)
    except TicketNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))


def _iteration_limits() -> tuple[dict[str, int], int]:
    """Use the same configuration precedence as dispatch, including unlimited."""
    config = OrchestratorConfig()
    limits = {}
    for agent in set(STATUS_AGENT_MAP.values()):
        value = config.get_agent_max_iterations(agent)
        limits[agent] = DEFAULT_AGENT_ITERATIONS if value is None else value
    return limits, config.global_max_iterations


@router.post("/{ticket_id}/iteration-extensions")
def extend_iterations(ticket_id: str, body: ExtendIterationsRequest, request: Request):
    store = _get_store(request)
    try:
        ticket = store.get_ticket(ticket_id)
    except TicketNotFound as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    require_write_access(_get_principal(request), ticket, _is_multi_user(request))
    try:
        session_id, epoch, claim_id, leader_only = mutation_fence(request)
        limits, global_limit = _iteration_limits()
        return store.extend_iterations(
            ticket_id,
            body.additional_iterations,
            body.request_id,
            agent_type=body.agent_type,
            make_unlimited=body.make_unlimited,
            configured_agent_limits=limits,
            configured_global_limit=global_limit,
            session_id=session_id,
            epoch=epoch,
            claim_id=claim_id,
            leader_only=leader_only,
        )
    except ClaimFenceError as e:
        raise HTTPException(
            status_code=409, detail={"reason": e.reason, "message": str(e)}
        ) from e
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e


@router.post(
    "/{ticket_id}/kernel-control", dependencies=[Depends(_require_claim_control)]
)
def kernel_control(ticket_id: str, body: KernelControlRequest, request: Request):
    """Provisioning control plane; ordinary ticket writers cannot forge evidence."""
    store = _get_store(request)
    try:
        ticket = store.get_ticket(ticket_id)
        require_write_access(_get_principal(request), ticket, _is_multi_user(request))
        session_id, epoch, claim_id, leader_only = mutation_fence(request)
        if leader_only != (body.kind == "dispatch_boots"):
            raise ValueError("invalid kernel control fence scope")
        return store.kernel_control(
            ticket_id,
            body.kind,
            body.record_id,
            body.expected_version,
            body.record,
            leader_only=leader_only,
            session_id=session_id,
            epoch=epoch,
            claim_id=claim_id,
            actor=_get_principal(request).username,
        )
    except TicketNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, ClaimFenceError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.patch("/{ticket_id}/fields")
def update_fields(ticket_id: str, body: UpdateFieldsRequest, request: Request):
    store = _get_store(request)
    try:
        ticket = store.get_ticket(ticket_id)
    except TicketNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))

    require_write_access(_get_principal(request), ticket, _is_multi_user(request))

    fields = body.fields
    if (body.append_evidence or has_tuning_fields(fields)) and _get_principal(
        request
    ).kind != "service":
        raise HTTPException(
            status_code=403, detail="Tuning evidence requires service authentication"
        )
    if (
        "foreman_reinstall_state" in fields
        and _get_principal(request).kind != "service"
    ):
        raise HTTPException(
            status_code=403, detail="Foreman checkpoints require service authentication"
        )
    if (
        "provisioning_host_snapshot" in fields
        and _get_principal(request).kind != "service"
    ):
        raise HTTPException(
            status_code=403,
            detail="Provisioning host snapshots require service authentication",
        )
    normalization_report: str | None = None
    if "directives" in fields and fields["directives"] is not None:
        try:
            import providers.skills.boot_time  # noqa: F401 — register aliases
            from providers.directives import (
                format_normalization_report,
                normalize_directives,
            )

            normalized, applied, unrecognized = normalize_directives(
                fields["directives"]
            )
            fields = dict(fields)
            fields["directives"] = normalized
            normalization_report = format_normalization_report(applied, unrecognized)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    try:
        session_id, epoch, claim_id, leader_only = mutation_fence(request)
        result = store.update_fields(
            ticket_id,
            fields,
            iteration_limits=(
                _iteration_limits()
                if fields.get("max_iterations_override") is not None
                else None
            ),
            session_id=session_id,
            epoch=epoch,
            claim_id=claim_id,
            leader_only=leader_only,
            require_unsuperseded_validation_id=(
                body.require_unsuperseded_validation_id
            ),
            expected_execution_plan=body.expected_execution_plan,
            expected_contract_versions=body.expected_contract_versions,
            append_evidence=body.append_evidence,
            expected_comparison_evidence=(
                body.expected_comparison_evidence.model_dump()
                if body.expected_comparison_evidence is not None
                else None
            ),
        )
        if normalization_report:
            from state_store.models import AddCommentRequest

            store.add_comment(
                ticket_id,
                AddCommentRequest(author="system", body=normalization_report),
                session_id=session_id,
                epoch=epoch,
                claim_id=claim_id,
                leader_only=leader_only,
            )
            # Re-fetch so the response includes the comment
            result = store.get_ticket(ticket_id).model_dump(mode="json")
        return result
    except TuningContractConflict as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "field": exc.key,
                "current": exc.current,
                "message": str(exc),
            },
        ) from exc
    except ClaimFenceError as e:
        raise HTTPException(
            status_code=409,
            detail={"reason": e.reason, "message": str(e)},
        ) from e
    except ValidationSupersededError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ExecutionPlanChangedError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ComparisonEvidenceChangedError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except HostBindingsFenceNarrowingError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e


@router.patch("/{ticket_id}/host-bindings")
def update_host_bindings(
    ticket_id: str, body: HostBindingsRequest, request: Request
) -> dict:
    """Update app-owned host handles from a trusted source with compare-and-swap."""
    store = _get_store(request)
    principal = _get_principal(request)
    try:
        ticket = store.get_ticket(ticket_id)
    except TicketNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    multi_user = request.app.state.multi_user
    require_write_access(principal, ticket, multi_user)
    if body.source == "authorized_operator_correction":
        if (
            multi_user is not False
            or principal.kind != "service"
            or principal.username != "deployment"
        ):
            raise HTTPException(
                status_code=403,
                detail="operator corrections require the single-user deployment credential",
            )
        if "expected_bindings" not in body.model_fields_set:
            raise HTTPException(status_code=422, detail="expected_bindings is required")
    elif body.source == "authorized_user_correction":
        if principal.kind != "user":
            raise HTTPException(
                status_code=403,
                detail="host identity corrections require an authorized human user",
            )
    elif principal.kind != "service":
        raise HTTPException(
            status_code=403,
            detail="host registry updates require trusted application authentication",
        )

    bindings = body.bindings
    if body.source in {"authorized_operator_correction", "authorized_user_correction"}:
        # The store checks this exact expected snapshot under its mutation lock.
        provenance = {
            "source": body.source,
            "actor": principal.username,
            "recorded_at": datetime.now(timezone.utc).isoformat(),
        }
        bindings = {}
        for ref, binding in body.bindings.items():
            if not isinstance(binding, dict):
                raise HTTPException(
                    status_code=422,
                    detail="host registry correction entries must be objects",
                )
            bindings[ref] = (
                binding
                if binding == body.expected_bindings.get(ref)
                else {**binding, "provenance": provenance}
            )

    try:
        session_id, epoch, claim_id, leader_only = mutation_fence(request)
        return store.update_host_bindings(
            ticket_id,
            bindings,
            body.expected_bindings,
            source=body.source,
            actor=principal.username,
            session_id=session_id,
            epoch=epoch,
            claim_id=claim_id,
            leader_only=leader_only,
        ).model_dump(mode="json")
    except TicketNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except HostBindingsChangedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ClaimFenceError as exc:
        raise HTTPException(
            status_code=409,
            detail={"reason": exc.reason, "message": str(exc)},
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/{ticket_id}/host-bindings/launch-fence")
def claim_host_bindings_launch_fence(
    ticket_id: str, body: HostBindingsLaunchFenceRequest, request: Request
):
    """Atomically bind a trusted launch to the current registry snapshot."""
    store = _get_store(request)
    principal = _get_principal(request)
    if principal.kind != "service":
        raise HTTPException(status_code=403, detail="service authentication required")
    try:
        session_id, epoch, claim_id, leader_only = mutation_fence(request)
        return store.claim_host_bindings_launch_fence(
            ticket_id,
            launch_id=body.launch_id,
            validation_id=body.validation_id,
            claim_token=body.claim_token,
            expected_fingerprint=body.host_bindings_fingerprint,
            expected_controller_assignment_fingerprint=(
                body.controller_assignment_fingerprint
            ),
            expected_directives_fingerprint=body.directives_fingerprint,
            session_id=session_id,
            epoch=epoch,
            claim_id=claim_id,
            leader_only=leader_only,
        ).model_dump(mode="json")
    except TicketNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except LaunchFenceConflict as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "reason": "active_fence",
                "active_launch_id": exc.active_launch_id,
                "message": str(exc),
            },
        ) from exc
    except HostBindingsChangedError as exc:
        raise HTTPException(
            status_code=409,
            detail={"reason": "fingerprint_changed", "message": str(exc)},
        ) from exc
    except ClaimFenceError as exc:
        raise HTTPException(
            status_code=409,
            detail={"reason": exc.reason, "message": str(exc)},
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.delete("/{ticket_id}/host-bindings/launch-fence/{launch_id}")
def release_host_bindings_launch_fence(
    ticket_id: str, launch_id: str, request: Request
):
    """Release the exact trusted launch fence after the launch call resolves."""
    store = _get_store(request)
    principal = _get_principal(request)
    if principal.kind != "service":
        raise HTTPException(status_code=403, detail="service authentication required")
    try:
        session_id, epoch, claim_id, leader_only = mutation_fence(request)
        return store.release_host_bindings_launch_fence(
            ticket_id,
            launch_id=launch_id,
            claim_token=request.headers.get("X-Launch-Claim-Token"),
            session_id=session_id,
            epoch=epoch,
            claim_id=claim_id,
            leader_only=leader_only,
        ).model_dump(mode="json")
    except TicketNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except TraceStoreWriteError as exc:
        raise HTTPException(
            status_code=503, detail="release audit could not be persisted"
        ) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except LaunchFenceConflict as exc:
        raise HTTPException(
            status_code=409,
            detail={"reason": "active_fence", "active_launch_id": exc.active_launch_id},
        ) from exc
    except ClaimFenceError as exc:
        raise HTTPException(
            status_code=409,
            detail={"reason": exc.reason, "message": str(exc)},
        ) from exc


@router.post("/{ticket_id}/host-bindings/launch-fence/{launch_id}/reconcile-release")
def reconcile_release_host_bindings_launch_fence(
    ticket_id: str,
    launch_id: str,
    body: HostBindingsLaunchFenceReconciliationRequest,
    request: Request,
):
    """Release a crash-stale fence after an operator resolves the launch."""
    store = _get_store(request)
    principal = _get_principal(request)
    if principal.kind != "service":
        raise HTTPException(status_code=403, detail="service authentication required")
    secret = request.app.state.fence_reconciler_token
    presented = request.headers.get("X-Fence-Reconciler-Token", "")
    if not secret or not secrets.compare_digest(secret.encode(), presented.encode()):
        raise HTTPException(status_code=403, detail="reconciler capability required")
    try:
        session_id, epoch, claim_id, leader_only = mutation_fence(request)
        return store.release_host_bindings_launch_fence(
            ticket_id,
            launch_id=launch_id,
            reconciler_id=hashlib.sha256(secret.encode()).hexdigest()[:16],
            resolution=body.resolution,
            resolution_reference=body.resolution_reference,
            session_id=session_id,
            epoch=epoch,
            claim_id=claim_id,
            leader_only=leader_only,
        ).model_dump(mode="json")
    except TicketNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except LaunchFenceConflict as exc:
        raise HTTPException(
            status_code=409,
            detail={"reason": "active_fence", "active_launch_id": exc.active_launch_id},
        ) from exc
    except TraceStoreWriteError as exc:
        raise HTTPException(
            status_code=503, detail="reconciliation audit could not be persisted"
        ) from exc
    except ClaimFenceError as exc:
        raise HTTPException(
            status_code=409,
            detail={"reason": exc.reason, "message": str(exc)},
        ) from exc


@router.post("/{ticket_id}/claim", dependencies=[Depends(_require_claim_control)])
def claim_ticket(ticket_id: str, body: ClaimRequest, request: Request):
    store = _get_store(request)
    _require_process_claim_identity(store, ticket_id, body)
    try:
        result = store.claim_ticket(
            ticket_id,
            body.owner,
            body.duration_seconds,
            session_id=body.session_id,
            epoch=body.epoch,
            claim_id=body.claim_id,
            instance_name=body.instance_name,
        )
    except ClaimFenceError as e:
        raise HTTPException(
            status_code=409,
            detail={"reason": e.reason, "message": str(e)},
        ) from e
    except TicketDispatchBlocked as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except TicketNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    if result is None:
        existing = store.get_ticket(ticket_id).custom_fields.get("claim", {})
        raise HTTPException(
            status_code=409,
            detail=f"Ticket already claimed by {existing.get('owner', 'unknown')}",
        )
    return result


@router.delete("/{ticket_id}")
def archive_ticket(ticket_id: str, request: Request):
    """Archive a closed ticket: remove from active memory and move files to archive dir."""
    store = _get_store(request)
    try:
        ticket = store.get_ticket(ticket_id)
    except TicketNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    require_write_access(_get_principal(request), ticket, _is_multi_user(request))
    try:
        result = store.archive_ticket(ticket_id)
    except TicketNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return result


@router.delete("/{ticket_id}/claim", dependencies=[Depends(_require_claim_control)])
def release_claim(ticket_id: str, body: ClaimRequest, request: Request):
    store = _get_store(request)
    _require_process_claim_identity(store, ticket_id, body, require_claim_id=True)
    try:
        released = store.release_claim(
            ticket_id,
            body.owner,
            session_id=body.session_id,
            epoch=body.epoch,
            claim_id=body.claim_id,
        )
    except ClaimFenceError as e:
        raise HTTPException(
            status_code=409,
            detail={"reason": e.reason, "message": str(e)},
        ) from e
    except TicketNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"released": released}


@router.post("/{ticket_id}/claim/renew", dependencies=[Depends(_require_claim_control)])
def renew_claim(ticket_id: str, body: ClaimRequest, request: Request):
    store = _get_store(request)
    _require_process_claim_identity(store, ticket_id, body, require_claim_id=True)
    try:
        result = store.renew_claim(
            ticket_id,
            body.owner,
            body.duration_seconds,
            session_id=body.session_id,
            epoch=body.epoch,
            claim_id=body.claim_id,
        )
    except ClaimFenceError as e:
        raise HTTPException(
            status_code=409,
            detail={"reason": e.reason, "message": str(e)},
        ) from e
    except TicketNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    if result is None:
        raise HTTPException(status_code=409, detail="Claim not owned by this owner")
    return result


@router.get("/since/{seq}")
def tickets_since(seq: int, request: Request):
    """Return tickets modified after the given sequence number."""
    store = _get_store(request)
    return store.get_tickets_since(seq)


@router.post("/{ticket_id}/harness-installs")
def record_harness_installs(
    ticket_id: str,
    body: HarnessInstallsRequest,
    request: Request,
):
    """Record harness installs performed by THIS ticket (#1382).

    Service-principal only. This provenance is the sole authorization for
    harness removal at teardown — a ticket that never installed a harness
    must never remove it, so the record is server-owned and rejected by
    the generic fields PATCH.
    """
    store = _get_store(request)
    principal = _get_principal(request)
    if principal.kind != "service" and not principal.is_admin:
        raise HTTPException(
            status_code=403,
            detail="Harness install provenance requires service authentication",
        )
    try:
        ticket = store.get_ticket(ticket_id)
    except TicketNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    require_write_access(principal, ticket, _is_multi_user(request))
    session_id, epoch, claim_id, _leader_only = mutation_fence(request)
    try:
        result = store.record_harness_installs(
            ticket_id,
            [record.model_dump() for record in body.records],
            session_id=session_id,
            epoch=epoch,
        )
    except ClaimFenceError as e:
        raise HTTPException(
            status_code=409,
            detail={"reason": e.reason, "message": str(e)},
        ) from e
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    return {
        "status": "ok",
        "recorded_hosts": sorted(
            result.custom_fields.get("harness_install_provenance", {})
        ),
    }
