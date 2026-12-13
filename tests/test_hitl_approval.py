from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from providers.benchmark_identity import (
    ApprovalEnvelopeBindingError,
    MalformedApprovalEnvelopeError,
    validation_approvals,
)
from providers.tracing import TraceEventV1
from state_store.audit import AuditLog
from state_store.models import (
    AcquireOrchestratorLeaseRequest,
    AddCommentRequest,
    ApprovalRequest,
    ConsumeApprovalRequest,
    CreateApprovalRequest,
    CreateTicketRequest,
    ResolveApprovalRequest,
    Ticket,
    TicketStatus,
    TransitionRequest,
)
from state_store.store import TicketStore


def _approval_request(*, session_id: str, claim_id: str) -> CreateApprovalRequest:
    return CreateApprovalRequest(
        validation_id="val-" + "a" * 32,
        presented_run_file_digest=hashlib.sha256(b"run-file").hexdigest(),
        execution_intent_digest=hashlib.sha256(b"intent").hexdigest(),
        summary="benchmark approval",
        invocation_id="invocation-1",
        tool_call_id="tool-call-1",
        session_id=session_id,
        session_epoch="1",
        waiter_owner="invocation-1",
        ticket_attempt=claim_id,
        claim_id=claim_id,
    )


def test_approval_is_persisted_and_resolved_once(tmp_path):
    store = TicketStore(persist_dir=tmp_path)
    ticket = store.create_ticket(CreateTicketRequest(summary="s", description="d"))
    session_id = uuid4()
    store.acquire_orchestrator_lease(
        AcquireOrchestratorLeaseRequest(
            session_id=session_id,
            instance_name="test",
            host="localhost",
            pid=1,
            process_start_id="test",
            ttl_seconds=60,
        )
    )
    claim = store.claim_ticket(ticket.id, "benchmark", session_id=session_id, epoch=1)
    claim_id = claim["claim_id"]
    approval_body = _approval_request(session_id=str(session_id), claim_id=claim_id)
    ticket.custom_fields["validated_run_file"] = {
        "validation_id": approval_body.validation_id,
        "state": "executable",
        "runfile_fingerprint": approval_body.presented_run_file_digest,
        "execution_intent_digest": approval_body.execution_intent_digest,
    }
    store._persist_ticket(ticket)
    approval = store.create_approval_request(
        ticket.id, approval_body, created_by="benchmark"
    )
    resolved = store.resolve_approval_request(
        ticket.id,
        approval.approval_request_id,
        ResolveApprovalRequest(decision="approved", comment_id="comment-1"),
        resolved_by="alice",
    )
    assert resolved.status == "approved"
    with pytest.raises(ValueError, match="already approved"):
        store.resolve_approval_request(
            ticket.id,
            approval.approval_request_id,
            ResolveApprovalRequest(decision="rejected"),
            resolved_by="bob",
        )
    restarted = TicketStore(persist_dir=tmp_path)
    assert restarted.list_approval_requests(ticket.id)[0].status == "approved"

    consumed = restarted.consume_approval_request(
        ticket.id,
        approval.approval_request_id,
        ConsumeApprovalRequest(
            validation_id=approval_body.validation_id,
            presented_run_file_digest=approval_body.presented_run_file_digest,
            execution_intent_digest=approval_body.execution_intent_digest,
            session_id=str(session_id),
            session_epoch="1",
            claim_id=ticket.custom_fields["claim"]["claim_id"],
            ticket_attempt=ticket.custom_fields["claim"]["claim_id"],
        ),
        consumed_by="benchmark",
    )
    assert consumed.consumed_at is not None
    with pytest.raises(ValueError, match="already consumed"):
        restarted.consume_approval_request(
            ticket.id,
            approval.approval_request_id,
            ConsumeApprovalRequest(
                validation_id=approval_body.validation_id,
                presented_run_file_digest=approval_body.presented_run_file_digest,
                execution_intent_digest=approval_body.execution_intent_digest,
                session_id=str(session_id),
                session_epoch="1",
                claim_id=ticket.custom_fields["claim"]["claim_id"],
                ticket_attempt=ticket.custom_fields["claim"]["claim_id"],
            ),
            consumed_by="benchmark",
        )


def test_approval_resolution_rejects_intent_mismatch(tmp_path):
    store = TicketStore(persist_dir=tmp_path)
    ticket = store.create_ticket(CreateTicketRequest(summary="s", description="d"))
    session_id = uuid4()
    store.acquire_orchestrator_lease(
        AcquireOrchestratorLeaseRequest(
            session_id=session_id,
            instance_name="test",
            host="localhost",
            pid=1,
            process_start_id="test",
            ttl_seconds=60,
        )
    )
    claim = store.claim_ticket(ticket.id, "benchmark", session_id=session_id, epoch=1)
    approval_body = _approval_request(
        session_id=str(session_id), claim_id=claim["claim_id"]
    )
    ticket.custom_fields["validated_run_file"] = {
        "validation_id": approval_body.validation_id,
        "state": "executable",
        "runfile_fingerprint": approval_body.presented_run_file_digest,
        "execution_intent_digest": approval_body.execution_intent_digest,
    }
    store._persist_ticket(ticket)
    approval = store.create_approval_request(
        ticket.id, approval_body, created_by="benchmark"
    )
    with pytest.raises(ValueError, match="execution_intent_digest"):
        store.resolve_approval_request(
            ticket.id,
            approval.approval_request_id,
            ResolveApprovalRequest(
                decision="approved", execution_intent_digest="b" * 64
            ),
            resolved_by="alice",
        )


def test_resuming_to_previous_status_preserves_pending_approval(tmp_path):
    store = TicketStore(persist_dir=tmp_path)
    ticket = store.create_ticket(CreateTicketRequest(summary="s", description="d"))
    stored_ticket = store._tickets[ticket.id]
    stored_ticket.status = TicketStatus.AWAITING_CUSTOMER_GUIDANCE
    stored_ticket.previous_status = TicketStatus.EXECUTING_BENCHMARK
    approval = ApprovalRequest(
        approval_request_id="apr-" + "a" * 32,
        ticket_id=ticket.id,
        validation_id="val-1",
        presented_run_file_digest="a" * 64,
        execution_intent_digest="b" * 64,
    )
    stored_ticket.custom_fields["approval_requests"] = {
        approval.approval_request_id: approval.model_dump(mode="json")
    }
    store._persist_ticket(stored_ticket)

    store.transition_ticket(
        ticket.id,
        TransitionRequest(status=TicketStatus.EXECUTING_BENCHMARK),
    )

    assert store.list_approval_requests(ticket.id)[0].status == "pending"


@pytest.fixture
def pending_approval(
    tmp_path: Path,
) -> Iterator[tuple[TicketStore, AuditLog, ApprovalRequest, dict]]:
    audit = AuditLog(path=tmp_path / "audit.jsonl")
    try:
        store = TicketStore(persist_dir=tmp_path, audit_log=audit)
        ticket = store.create_ticket(
            CreateTicketRequest(summary="repair", description="")
        )
        approval = ApprovalRequest(
            approval_request_id="apr-" + "a" * 32,
            ticket_id=ticket.id,
            validation_id="val-1",
            presented_run_file_digest="a" * 64,
            execution_intent_digest="b" * 64,
        )
        event = audit.prepare_event(
            "approval_requested",
            ticket.id,
            {"approval_request_id": approval.approval_request_id},
        )
        marker = {"audit": event.model_dump(mode="json")}
        ticket.custom_fields["approval_requests"] = {
            approval.approval_request_id: {
                **approval.model_dump(mode="json"),
                "audit_pending": marker,
            }
        }
        store._persist_ticket(ticket)
        yield store, audit, approval, marker
    finally:
        audit.close()


def test_invalid_cleared_approval_blocks_replay_of_earlier_pending_marker(
    pending_approval: tuple[TicketStore, AuditLog, ApprovalRequest, dict],
    tmp_path: Path,
) -> None:
    store, audit, approval, marker = pending_approval
    ticket = store._tickets[approval.ticket_id]
    entries = ticket.custom_fields["approval_requests"]
    second = "apr-" + "b" * 32
    entries[second] = {"approval_request_id": second, "ticket_id": " "}
    store._persist_ticket(ticket)
    path = tmp_path / f"{ticket.id}.json"
    before = path.read_bytes()
    with pytest.raises(MalformedApprovalEnvelopeError):
        store.get_ticket(ticket.id)
    assert path.read_bytes() == before
    assert entries[approval.approval_request_id]["audit_pending"] == marker
    assert all(
        event["mutation"] != "approval_requested" for event in audit.read(ticket.id)
    )


@pytest.mark.parametrize("malformed", [False, True])
def test_resolution_preserves_pending_approval_audit(
    pending_approval: tuple[TicketStore, AuditLog, ApprovalRequest, dict],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    malformed: bool,
) -> None:
    store, audit, approval, marker = pending_approval
    ticket_id, approval_id = approval.ticket_id, approval.approval_request_id
    with monkeypatch.context() as patch:
        if malformed:
            store._tickets[ticket_id].custom_fields["approval_requests"][approval_id][
                "audit_pending"
            ] = "broken"
        else:
            # A normal lookup repairs valid markers before resolution sees them.
            patch.setattr(store, "_record_approval_requested", lambda *_: None)
        store.resolve_approval_request(
            ticket_id,
            approval_id,
            ResolveApprovalRequest(decision="approved"),
            resolved_by="alice",
        )

    stored = json.loads((tmp_path / f"{ticket_id}.json").read_text())["custom_fields"][
        "approval_requests"
    ][approval_id]
    assert stored["status"] == "approved"
    assert stored["audit_pending"] == ("broken" if malformed else marker)
    assert not any(e["mutation"] == "approval_requested" for e in audit.read(ticket_id))
    fields = store.get_ticket(ticket_id).custom_fields
    if malformed:
        assert fields["approval_requests"][approval_id]["audit_pending"] == "broken"
        with pytest.raises(MalformedApprovalEnvelopeError):
            validation_approvals(fields, approval.validation_id, ticket_id)
    else:
        assert "audit_pending" not in fields["approval_requests"][approval_id]
        store.get_ticket(ticket_id)
        assert [e["mutation"] for e in audit.read(ticket_id)].count(
            "approval_requested"
        ) == 1


def test_get_ticket_propagates_approval_audit_write_failure(
    pending_approval: tuple[TicketStore, AuditLog, ApprovalRequest, dict],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, audit, approval, marker = pending_approval
    ticket_id, approval_id = approval.ticket_id, approval.approval_request_id

    def fail_write(event: TraceEventV1) -> None:
        raise OSError("approval audit unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(audit, "write_prepared", fail_write)
        with pytest.raises(OSError, match="approval audit unavailable"):
            store.get_ticket(ticket_id)

    stored = json.loads((tmp_path / f"{ticket_id}.json").read_text())
    assert (
        stored["custom_fields"]["approval_requests"][approval_id]["audit_pending"]
        == marker
    )
    assert not any(e["mutation"] == "approval_requested" for e in audit.read(ticket_id))
    for _ in range(2):
        fields = store.get_ticket(ticket_id).custom_fields
        assert "audit_pending" not in fields["approval_requests"][approval_id]
    assert [e["mutation"] for e in audit.read(ticket_id)].count(
        "approval_requested"
    ) == 1


@pytest.fixture
def pending_audit_and_trace(tmp_path, monkeypatch):
    from providers.tracing import new_trace_context
    from state_store.audit import AuditLog
    from state_store.trace_store import TraceStore

    with TraceStore(tmp_path / "trace.db") as traces:
        audit = AuditLog(path=tmp_path / "audit.jsonl", trace_store=traces)
        store = TicketStore(
            persist_dir=tmp_path / "tickets", audit_log=audit, trace_store=traces
        )
        ticket = store.create_ticket(
            CreateTicketRequest(summary="repair", description="")
        )
        context = new_trace_context(ticket_id=ticket.id)
        monkeypatch.setattr("state_store.store.current_trace_context", lambda: context)
        approval_id = "apr-" + "a" * 32
        data = {"approval_request_id": approval_id}
        pending = {
            "audit": audit.prepare_event(
                "approval_requested", ticket.id, data
            ).model_dump(mode="json"),
            "trace": store._mutation_event(
                ticket.id, "approval_requested", attributes=data
            ).model_dump(mode="json"),
        }
        ticket.custom_fields["approval_requests"] = {
            approval_id: {
                "audit_pending": pending,
                "ticket_id": ticket.id,
                "approval_request_id": approval_id,
                "validation_id": "val-1",
                "presented_run_file_digest": "a" * 64,
                "execution_intent_digest": "b" * 64,
            }
        }
        store._persist_ticket(ticket)
        yield store, audit, traces, ticket, approval_id, pending


@pytest.mark.parametrize("reader", ["list_tickets", "get_tickets_since"])
def test_collection_read_preserves_pending_audit_and_trace(
    pending_audit_and_trace, tmp_path, reader
) -> None:
    store, audit, traces, ticket, approval_id, pending = pending_audit_and_trace
    path = tmp_path / "tickets" / f"{ticket.id}.json"
    before = path.read_bytes()

    listed = (
        store.list_tickets() if reader == "list_tickets" else store.get_tickets_since(0)
    )

    assert [t.id for t in listed] == [ticket.id]
    assert (
        store._tickets[ticket.id].custom_fields["approval_requests"][approval_id][
            "audit_pending"
        ]
        == pending
    )
    assert path.read_bytes() == before
    assert (
        json.loads(before)["custom_fields"]["approval_requests"][approval_id][
            "audit_pending"
        ]
        == pending
    )
    assert all(e["mutation"] != "approval_requested" for e in audit.read(ticket.id))
    assert all(
        e.action.target != "approval_requested"
        and e.action.phase != "approval_requested"
        for e in traces.list_events(ticket.id)
    )


@pytest.mark.parametrize("kind", ["audit", "trace"])
@pytest.mark.parametrize("field", ["ticket_id", "approval_request_id"])
def test_approval_repair_rejects_misbound_envelopes(
    pending_audit_and_trace, tmp_path, kind, field
) -> None:
    store, _, traces, ticket, approval_id, pending = pending_audit_and_trace
    envelope = pending[kind]
    if field == "ticket_id":
        envelope[field] = "other-ticket"
    elif kind == "audit":
        envelope["attributes"]["legacy_audit"]["data"][field] = "other-approval"
    else:
        envelope["attributes"][field] = "other-approval"
    store._persist_ticket(ticket)
    with pytest.raises(ApprovalEnvelopeBindingError):
        validation_approvals(ticket.custom_fields, "val-1", ticket.id)
    with pytest.raises(
        ApprovalEnvelopeBindingError,
        match=f"pending {kind} envelope identity mismatch",
    ):
        store._record_approval_requested(ticket, approval_id)
    persisted = json.loads((tmp_path / "tickets" / f"{ticket.id}.json").read_text())
    assert (
        persisted["custom_fields"]["approval_requests"][approval_id]["audit_pending"]
        == pending
    )
    for candidate in (ticket.id, "other-ticket"):
        assert all(
            e.action.target != "approval_requested"
            and e.action.phase != "approval_requested"
            for e in traces.list_events(candidate)
        )


@pytest.mark.parametrize(
    ("kind", "fault"),
    [
        ("audit", "missing_ticket_id"),
        ("trace", "missing_ticket_id"),
        ("audit", "null_ticket_id"),
        ("trace", "null_ticket_id"),
        ("audit", "blank_ticket_id"),
        ("trace", "blank_ticket_id"),
        ("audit", "legacy_audit"),
        ("audit", "data"),
        ("audit", "missing_approval_request_id"),
        ("audit", "mistyped_approval_request_id"),
        ("audit", "empty_approval_request_id"),
        ("audit", "whitespace_approval_request_id"),
        ("trace", "attributes"),
        ("trace", "missing_approval_request_id"),
        ("trace", "mistyped_approval_request_id"),
        ("trace", "empty_approval_request_id"),
        ("trace", "whitespace_approval_request_id"),
    ],
)
def test_approval_repair_classifies_structural_defects_as_malformed(
    tmp_path, monkeypatch, kind, fault
) -> None:
    from providers.tracing import new_trace_context
    from state_store.audit import AuditLog
    from state_store.trace_store import TraceStore

    with TraceStore(tmp_path / "trace.db") as traces:
        audit = AuditLog(path=tmp_path / "audit.jsonl", trace_store=traces)
        store = TicketStore(
            persist_dir=tmp_path / "tickets", audit_log=audit, trace_store=traces
        )
        ticket = store.create_ticket(
            CreateTicketRequest(summary="repair", description="")
        )
        context = new_trace_context(ticket_id=ticket.id)
        monkeypatch.setattr("state_store.store.current_trace_context", lambda: context)
        approval_id = "apr-test"
        data = {"approval_request_id": approval_id}
        pending = {
            "audit": audit.prepare_event(
                "approval_requested", ticket.id, data
            ).model_dump(mode="json"),
            "trace": store._mutation_event(
                ticket.id, "approval_requested", attributes=data
            ).model_dump(mode="json"),
        }
        envelope = pending[kind]
        if fault == "missing_ticket_id":
            del envelope["ticket_id"]
        elif fault == "null_ticket_id":
            envelope["ticket_id"] = None
        elif fault == "blank_ticket_id":
            envelope["ticket_id"] = "   "
        elif fault == "legacy_audit":
            envelope["attributes"]["legacy_audit"] = "broken"
        elif fault == "data":
            envelope["attributes"]["legacy_audit"]["data"] = "broken"
        elif fault == "attributes":
            envelope["attributes"] = None
        elif fault == "missing_approval_request_id":
            if kind == "audit":
                del envelope["attributes"]["legacy_audit"]["data"][
                    "approval_request_id"
                ]
            else:
                del envelope["attributes"]["approval_request_id"]
        elif fault == "mistyped_approval_request_id":
            if kind == "audit":
                envelope["attributes"]["legacy_audit"]["data"][
                    "approval_request_id"
                ] = 7
            else:
                envelope["attributes"]["approval_request_id"] = 7
        elif fault in ("empty_approval_request_id", "whitespace_approval_request_id"):
            blank = "" if fault == "empty_approval_request_id" else "   "
            if kind == "audit":
                envelope["attributes"]["legacy_audit"]["data"][
                    "approval_request_id"
                ] = blank
            else:
                envelope["attributes"]["approval_request_id"] = blank
        ticket.custom_fields["approval_requests"] = {
            approval_id: {
                "audit_pending": pending,
                "ticket_id": ticket.id,
                "approval_request_id": approval_id,
                "validation_id": "val-1",
            }
        }
        store._persist_ticket(ticket)
        with pytest.raises(MalformedApprovalEnvelopeError):
            store._record_approval_requested(ticket, approval_id)
        with pytest.raises(MalformedApprovalEnvelopeError):
            validation_approvals(ticket.custom_fields, "val-1", ticket.id)
        # A structurally malformed marker stays readable and is never emitted.
        fields = store.get_ticket(ticket.id).custom_fields
        assert fields["approval_requests"][approval_id]["audit_pending"] == pending
        assert all(
            e.action.target != "approval_requested"
            and e.action.phase != "approval_requested"
            for e in traces.list_events(ticket.id)
        )


@pytest.mark.parametrize("kind", ["audit", "trace"])
@pytest.mark.parametrize("field", ["ticket_id", "approval_request_id"])
def test_get_ticket_preserves_marker_bound_to_another_identity(
    tmp_path, monkeypatch, kind, field
) -> None:
    from providers.tracing import new_trace_context
    from state_store.trace_store import TraceStore

    with TraceStore(tmp_path / "trace.db") as traces:
        audit = AuditLog(path=tmp_path / "audit.jsonl", trace_store=traces)
        store = TicketStore(
            persist_dir=tmp_path / "tickets", audit_log=audit, trace_store=traces
        )
        ticket = store.create_ticket(
            CreateTicketRequest(summary="repair", description="")
        )
        context = new_trace_context(ticket_id=ticket.id)
        monkeypatch.setattr("state_store.store.current_trace_context", lambda: context)
        approval_id = "apr-test"
        data = {"approval_request_id": approval_id}
        pending = {
            "audit": audit.prepare_event(
                "approval_requested", ticket.id, data
            ).model_dump(mode="json"),
            "trace": store._mutation_event(
                ticket.id, "approval_requested", attributes=data
            ).model_dump(mode="json"),
        }
        envelope = pending[kind]
        if field == "ticket_id":
            envelope[field] = "other-ticket"
        elif kind == "audit":
            envelope["attributes"]["legacy_audit"]["data"][field] = "other-approval"
        else:
            envelope["attributes"][field] = "other-approval"
        ticket.custom_fields["approval_requests"] = {
            approval_id: {
                "ticket_id": ticket.id,
                "approval_request_id": approval_id,
                "audit_pending": pending,
            }
        }
        store._persist_ticket(ticket)

        with pytest.raises(
            ApprovalEnvelopeBindingError,
            match=f"pending {kind} envelope identity mismatch",
        ):
            store.get_ticket(ticket.id)

        persisted = json.loads((tmp_path / "tickets" / f"{ticket.id}.json").read_text())
        assert (
            persisted["custom_fields"]["approval_requests"][approval_id][
                "audit_pending"
            ]
            == pending
        )
        for candidate in (ticket.id, "other-ticket"):
            assert all(
                e.action.target != "approval_requested"
                and e.action.phase != "approval_requested"
                for e in traces.list_events(candidate)
            )


@pytest.mark.parametrize(
    "fault", [None, "after_ticket_replace", "audit_write", "after_audit_insert"]
)
def test_approval_creation_repairs_committed_request_once(
    tmp_path, monkeypatch, fault, request
) -> None:
    from providers.tracing import new_trace_context
    from state_store.audit import AuditLog
    from state_store.trace_store import TraceStore, TraceStoreWriteError

    now = datetime.now(timezone.utc)
    traces = TraceStore(tmp_path / "trace.db")
    request.addfinalizer(traces.close)
    audit = AuditLog(path=tmp_path / "audit.jsonl", trace_store=traces)

    def open_store() -> TicketStore:
        return TicketStore(
            persist_dir=tmp_path / "tickets",
            clock=lambda: now,
            audit_log=audit,
            trace_store=traces,
        )

    store = open_store()
    ticket = store.create_ticket(CreateTicketRequest(summary="s", description="d"))
    context = new_trace_context(ticket_id=ticket.id)
    monkeypatch.setattr("state_store.store.current_trace_context", lambda: context)

    def approval_traces() -> list:
        return [
            e.attributes
            for e in traces.list_events(ticket.id)
            if e.action.target == "approval_requested"
        ]

    session_id = uuid4()
    store.acquire_orchestrator_lease(
        AcquireOrchestratorLeaseRequest(
            session_id=session_id,
            instance_name="test",
            host="localhost",
            pid=1,
            process_start_id="test",
            ttl_seconds=60,
        )
    )
    claim = store.claim_ticket(ticket.id, "benchmark", session_id=session_id, epoch=1)
    body = _approval_request(session_id=str(session_id), claim_id=claim["claim_id"])
    ticket.custom_fields["validated_run_file"] = {
        "validation_id": body.validation_id,
        "state": "executable",
        "runfile_fingerprint": body.presented_run_file_digest,
        "execution_intent_digest": body.execution_intent_digest,
    }
    store._persist_ticket(ticket)
    if fault == "after_ticket_replace":
        persist = store._persist_ticket

        def fail_after_replace(ticket, *, require_durable: bool = False) -> None:
            persist(ticket, require_durable=require_durable)
            raise OSError("ticket writer failed after durable replace")

        with monkeypatch.context() as patch:
            patch.setattr(store, "_persist_ticket", fail_after_replace)
            with pytest.raises(OSError, match="after durable replace"):
                store.create_approval_request(ticket.id, body, created_by="benchmark")
    elif fault in ("audit_write", "after_audit_insert"):
        insert = traces.insert_event

        def fail_audit(event):
            persisted = json.loads(
                (tmp_path / "tickets" / f"{ticket.id}.json").read_text()
            )
            (approval,) = persisted["custom_fields"]["approval_requests"].values()
            assert approval["audit_pending"]
            assert event.action.phase == "approval_requested"
            if fault == "after_audit_insert":
                insert(event)
            raise TraceStoreWriteError("approval event store unavailable")

        with monkeypatch.context() as patch:
            patch.setattr(traces, "insert_event", fail_audit)
            with pytest.raises(TraceStoreWriteError, match="event store unavailable"):
                store.create_approval_request(ticket.id, body, created_by="benchmark")
        assert approval_traces() == []
        assert len(
            [e for e in audit.read() if e["mutation"] == "approval_requested"]
        ) == (1 if fault == "after_audit_insert" else 0)
        store = open_store()
        monkeypatch.setattr("state_store.store.current_trace_context", lambda: None)
    first = store.create_approval_request(ticket.id, body, created_by="benchmark")
    second = store.create_approval_request(ticket.id, body, created_by="benchmark")
    assert first.approval_request_id == second.approval_request_id
    entries = [e["data"] for e in audit.read() if e["mutation"] == "approval_requested"]
    assert entries == [
        {
            "approval_request_id": first.approval_request_id,
            "validation_id": body.validation_id,
        }
    ]
    assert approval_traces() == [{"approval_request_id": first.approval_request_id}]
    (emitted,) = [
        e
        for e in traces.list_events(ticket.id)
        if e.action.target == "approval_requested"
    ]
    assert emitted.trace_id == context.trace_id
    assert emitted.parent_action_id == context.action_id
    distinct_waiter = body.model_copy(update={"tool_call_id": "tool-call-2"})
    third = store.create_approval_request(
        ticket.id, distinct_waiter, created_by="benchmark"
    )
    assert third.approval_request_id != first.approval_request_id

    expiring = body.model_copy(update={"expires_at": now + timedelta(seconds=1)})
    ticket = store.get_ticket(ticket.id)
    ticket.custom_fields["validated_run_file"]["validation_id"] = "val-" + "b" * 32
    expiring = expiring.model_copy(update={"validation_id": "val-" + "b" * 32})
    store._persist_ticket(ticket)
    expired = store.create_approval_request(ticket.id, expiring, created_by="benchmark")
    store._clock = lambda: now + timedelta(seconds=2)
    assert store.list_approval_requests(ticket.id)[-1].status == "expired"
    assert expired.approval_request_id != first.approval_request_id


@pytest.mark.parametrize("same_time", [False, True])
def test_legacy_automatic_approvals_upgrade_in_creation_order(
    tmp_path, same_time
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from providers.benchmark_identity import AUTOMATIC_APPROVAL_SUMMARY

    store = TicketStore(persist_dir=tmp_path)
    ticket = store.create_ticket(CreateTicketRequest(summary="s", description="d"))
    validation = {
        "validation_id": "v",
        "execution_intent_id": "legacy-key",
        "attempt_id": "legacy-attempt",
    }
    ticket.custom_fields["validated_run_file"] = validation
    now = datetime.now(timezone.utc)
    ids = [f"apr-{n:032x}" for n in range(3)]

    def entry(key, when, creator):
        return ApprovalRequest(
            approval_request_id=key,
            ticket_id=ticket.id,
            created_at=when,
            created_by=creator,
            tool_call_id="execute-benchmark-autoapproval",
            summary=AUTOMATIC_APPROVAL_SUMMARY,
            validation_id="v",
            presented_run_file_digest="f" * 64,
            execution_intent_digest="e" * 64,
        ).model_dump(mode="json")

    first, second, human = ids if same_time else [ids[1], ids[0], ids[2]]
    ticket.custom_fields["approval_requests"] = {
        second: entry(
            second, now if same_time else now + timedelta(seconds=1), "deployment"
        ),
        human: entry(human, now, "alice"),
        first: entry(first, now, "deployment"),
    }
    store._persist_ticket(ticket)
    with ThreadPoolExecutor(2) as pool:
        a, b = pool.map(store.list_approval_requests, [ticket.id, ticket.id])
    assert a == b == TicketStore(persist_dir=tmp_path).list_approval_requests(ticket.id)
    records = {item.approval_request_id: item for item in a}
    assert records[first].attempt_no == records[first].automatic_attempt_no == 1
    assert records[first].execution_intent_id == "legacy-key"
    assert records[first].attempt_id == "legacy-attempt"
    assert records[first].previous_execution_intent_id is None
    assert records[second].attempt_no == records[second].automatic_attempt_no == 2
    assert (
        records[second].execution_intent_id
        == records[second].attempt_id
        == "v:automatic:2"
    )
    assert records[second].legacy_execution_intent_id == "legacy-key"
    # An earlier version of the upgrade persisted the number without its alias.
    ticket = store.get_ticket(ticket.id)
    del ticket.custom_fields["approval_requests"][second]["legacy_execution_intent_id"]
    store._persist_ticket(ticket)
    assert store.list_approval_requests(ticket.id) == a
    assert records[second].previous_execution_intent_id == "legacy-key"
    assert (
        records[human].automatic_attempt_no
        is records[human].execution_intent_id
        is None
    )


@pytest.mark.parametrize("missing", ["attempt_no", "validation_id"])
def test_upgrade_skips_malformed_automatic_approval(
    tmp_path: Path, missing: str
) -> None:
    from providers.benchmark_identity import AUTOMATIC_APPROVAL_SUMMARY

    store = TicketStore(persist_dir=tmp_path)
    ticket = store.create_ticket(CreateTicketRequest(summary="s", description="d"))
    key = "apr-" + "1" * 32
    entry = {
        "approval_request_id": key,
        "ticket_id": ticket.id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "validation_id": "v",
        "presented_run_file_digest": "a" * 64,
        "execution_intent_digest": "b" * 64,
        "created_by": "deployment",
        "tool_call_id": "execute-benchmark-autoapproval",
        "summary": AUTOMATIC_APPROVAL_SUMMARY,
    }
    if missing == "attempt_no":
        entry.update(automatic_attempt_no=2, execution_intent_id="v:automatic:2")
    else:
        del entry[missing]
    ticket.custom_fields["validated_run_file"] = {"validation_id": "v"}
    ticket.custom_fields["approval_requests"] = {key: entry.copy()}
    store._persist_ticket(ticket)
    if missing == "validation_id":
        with pytest.raises(MalformedApprovalEnvelopeError):
            store.get_ticket(ticket.id)
    else:
        store.get_ticket(ticket.id)
    assert store._tickets[ticket.id].custom_fields["approval_requests"][key] == entry


def test_approval_creation_rejects_missing_fence(tmp_path):
    store = TicketStore(persist_dir=tmp_path)
    ticket = store.create_ticket(CreateTicketRequest(summary="s", description="d"))
    body = _approval_request(session_id=str(uuid4()), claim_id="claim-missing")
    ticket.custom_fields["validated_run_file"] = {
        "validation_id": body.validation_id,
        "state": "executable",
        "runfile_fingerprint": body.presented_run_file_digest,
        "execution_intent_digest": body.execution_intent_digest,
    }
    store._persist_ticket(ticket)
    with pytest.raises(ValueError, match="no active leader lease"):
        store.create_approval_request(ticket.id, body, created_by="benchmark")


def test_approval_creation_rejects_expired_malformed_and_prior_claims(tmp_path):
    now = [datetime.now(timezone.utc)]
    store = TicketStore(persist_dir=tmp_path, clock=lambda: now[0])
    ticket = store.create_ticket(CreateTicketRequest(summary="s", description="d"))
    old_session = uuid4()
    store.acquire_orchestrator_lease(
        AcquireOrchestratorLeaseRequest(
            session_id=old_session,
            instance_name="test",
            host="localhost",
            pid=1,
            process_start_id="test",
            ttl_seconds=1,
        )
    )
    claim = store.claim_ticket(ticket.id, "benchmark", session_id=old_session, epoch=1)
    body = _approval_request(session_id=str(old_session), claim_id=claim["claim_id"])
    ticket.custom_fields["validated_run_file"] = {
        "validation_id": body.validation_id,
        "state": "executable",
        "runfile_fingerprint": body.presented_run_file_digest,
        "execution_intent_digest": body.execution_intent_digest,
    }
    store._persist_ticket(ticket)

    ticket.custom_fields["claim"]["expires"] = (
        now[0] - timedelta(seconds=1)
    ).isoformat()
    store._persist_ticket(ticket)
    with pytest.raises(ValueError, match="claim_expired"):
        store.create_approval_request(ticket.id, body, created_by="benchmark")

    ticket.custom_fields["claim"] = {"claim_id": claim["claim_id"], "expires": "bad"}
    store._persist_ticket(ticket)
    with pytest.raises(ValueError, match="claim_malformed"):
        store.create_approval_request(ticket.id, body, created_by="benchmark")

    now[0] += timedelta(seconds=2)
    new_session = uuid4()
    store.acquire_orchestrator_lease(
        AcquireOrchestratorLeaseRequest(
            session_id=new_session,
            instance_name="test-new",
            host="localhost",
            pid=2,
            process_start_id="test-new",
            ttl_seconds=60,
        )
    )
    ticket.custom_fields["claim"] = {
        "claim_id": claim["claim_id"],
        "session_id": str(old_session),
        "epoch": 1,
        "expires": (now[0] + timedelta(seconds=30)).isoformat(),
    }
    store._persist_ticket(ticket)
    stale = body.model_copy(
        update={"session_id": str(new_session), "session_epoch": "2"}
    )
    with pytest.raises(ValueError, match="claim_owned_by_other_session"):
        store.create_approval_request(ticket.id, stale, created_by="benchmark")


def _store_with_approval(
    tmp_path: Path, *, automatic: bool = False
) -> tuple[TicketStore, Ticket, ApprovalRequest]:
    store = TicketStore(persist_dir=tmp_path)
    ticket = store.create_ticket(CreateTicketRequest(summary="s", description="d"))
    session_id = uuid4()
    store.acquire_orchestrator_lease(
        AcquireOrchestratorLeaseRequest(
            session_id=session_id,
            instance_name="test",
            host="localhost",
            pid=1,
            process_start_id="test",
            ttl_seconds=60,
        )
    )
    claim = store.claim_ticket(ticket.id, "benchmark", session_id=session_id, epoch=1)
    claim_id = claim["claim_id"]
    approval_body = _approval_request(session_id=str(session_id), claim_id=claim_id)
    ticket.custom_fields["validated_run_file"] = {
        "validation_id": approval_body.validation_id,
        "state": "executable",
        "runfile_fingerprint": approval_body.presented_run_file_digest,
        "execution_intent_digest": approval_body.execution_intent_digest,
    }
    if automatic:
        ticket.custom_fields["directives"] = {"user_pre_run_approval": False}
        approval_body = approval_body.model_copy(update={"automatic_attempt_no": 1})
    store._persist_ticket(ticket)
    approval = store.create_approval_request(
        ticket.id, approval_body, created_by="deployment" if automatic else "benchmark"
    )
    return store, ticket, approval


@pytest.mark.parametrize("automatic", [False, True], ids=["human", "automatic"])
@pytest.mark.parametrize("field", ["ticket_id", "approval_request_id"])
@pytest.mark.parametrize(
    "fault", ["missing", "empty", "whitespace", "nonstring", "wrong-case", "other"]
)
def test_cleared_approval_requires_bound_outer_ids(
    tmp_path: Path, automatic: bool, field: str, fault: str
) -> None:
    store, ticket, approval = _store_with_approval(tmp_path, automatic=automatic)
    key = approval.approval_request_id
    entry = store._tickets[ticket.id].custom_fields["approval_requests"][key]
    assert "audit_pending" not in entry
    assert approval.automatic_attempt_no == (1 if automatic else None)
    error = MalformedApprovalEnvelopeError
    if fault == "missing":
        del entry[field]
    elif fault in ("wrong-case", "other"):
        entry[field] = entry[field].swapcase() if fault == "wrong-case" else "other"
        error = ApprovalEnvelopeBindingError
    else:
        entry[field] = {"empty": "", "whitespace": "  ", "nonstring": 7}[fault]
    store._persist_ticket(store._tickets[ticket.id])
    path = tmp_path / f"{ticket.id}.json"
    before = path.read_bytes()
    with pytest.raises(error):
        store.get_ticket(ticket.id)
    with pytest.raises(error):
        store.add_comment(ticket.id, AddCommentRequest(author="user", body="comment"))
    with pytest.raises(error):
        store.update_fields(ticket.id, {"updated": True})
    with pytest.raises(error):
        store.list_approval_requests(ticket.id)
    with pytest.raises(error):
        store.resolve_approval_request(
            ticket.id,
            key,
            ResolveApprovalRequest(decision="approved"),
            resolved_by="alice",
        )
    assert path.read_bytes() == before
    entry["status"] = "approved"
    store._persist_ticket(store._tickets[ticket.id])
    before = path.read_bytes()
    with pytest.raises(error):
        store.consume_approval_request(
            ticket.id,
            key,
            ConsumeApprovalRequest.model_validate(approval.model_dump()),
            consumed_by="benchmark",
        )
    assert path.read_bytes() == before


@pytest.mark.parametrize("blank", ["", "  ", "\t"])
def test_approval_model_rejects_blank_ticket_id(blank: str) -> None:
    with pytest.raises(ValidationError, match="ticket_id must be nonblank"):
        ApprovalRequest(
            approval_request_id="apr-" + "a" * 32,
            ticket_id=blank,
            validation_id="v",
            presented_run_file_digest="a" * 64,
            execution_intent_digest="b" * 64,
        )


class TestApprovalResolutionIdempotency:
    """#1386: replaying the identical approval decision after an ambiguous
    send must return the resolved state, not a raw 409; a different decision
    remains a conflict."""

    def test_identical_replay_returns_resolved_state(self, tmp_path):
        store, ticket, approval = _store_with_approval(tmp_path)
        request = ResolveApprovalRequest(
            decision="approved", comment="looks good", reason="LGTM"
        )
        first = store.resolve_approval_request(
            ticket.id, approval.approval_request_id, request, resolved_by="alice"
        )
        assert first.status == "approved"
        # The response was lost; the client retries the identical request.
        replay = store.resolve_approval_request(
            ticket.id, approval.approval_request_id, request, resolved_by="alice"
        )
        assert replay.status == "approved"
        assert replay.approval_request_id == approval.approval_request_id
        assert replay.validation_id == approval.validation_id
        assert replay.resolved_at == first.resolved_at

    def test_different_decision_remains_conflict(self, tmp_path):
        store, ticket, approval = _store_with_approval(tmp_path)
        store.resolve_approval_request(
            ticket.id,
            approval.approval_request_id,
            ResolveApprovalRequest(decision="approved"),
            resolved_by="alice",
        )
        with pytest.raises(ValueError, match="already approved"):
            store.resolve_approval_request(
                ticket.id,
                approval.approval_request_id,
                ResolveApprovalRequest(decision="rejected"),
                resolved_by="bob",
            )

    def test_same_decision_different_reason_is_not_a_replay(self, tmp_path):
        store, ticket, approval = _store_with_approval(tmp_path)
        store.resolve_approval_request(
            ticket.id,
            approval.approval_request_id,
            ResolveApprovalRequest(decision="approved", reason="first reason"),
            resolved_by="alice",
        )
        with pytest.raises(ValueError, match="already approved"):
            store.resolve_approval_request(
                ticket.id,
                approval.approval_request_id,
                ResolveApprovalRequest(decision="approved", reason="other reason"),
                resolved_by="alice",
            )

    def test_expired_approval_is_not_treated_as_client_resolution(self, tmp_path):
        store, ticket, approval = _store_with_approval(tmp_path)
        # Force the expiry sweeper to mark it expired.
        expired = approval.model_copy(
            update={
                "status": "expired",
                "resolved_by": "system",
                "resolved_at": datetime.now(timezone.utc),
            }
        )
        ticket = store.get_ticket(ticket.id)
        raw = ticket.custom_fields.get("approval_requests", {})
        raw[approval.approval_request_id] = expired.model_dump(mode="json")
        store._persist_ticket(ticket)
        with pytest.raises(ValueError, match="already expired"):
            store.resolve_approval_request(
                ticket.id,
                approval.approval_request_id,
                ResolveApprovalRequest(decision="approved"),
                resolved_by="alice",
            )

    def test_comment_consumed_by_own_resolution_is_a_replay(self, tmp_path):
        store, ticket, approval = _store_with_approval(tmp_path)
        request = ResolveApprovalRequest(decision="approved", comment_id="comment-9")
        store.resolve_approval_request(
            ticket.id, approval.approval_request_id, request, resolved_by="alice"
        )
        # The comment now appears consumed; the identical replay must still
        # return the resolved record rather than a comment-conflict 409.
        replay = store.resolve_approval_request(
            ticket.id, approval.approval_request_id, request, resolved_by="alice"
        )
        assert replay.status == "approved"


def test_resolve_replay_is_idempotent_over_http(tmp_path):
    """#1386: an identical replay returns the resolved record (200) instead
    of a raw 409 after an ambiguous send."""
    from fastapi.testclient import TestClient

    from state_store.main import create_app

    application = create_app(initialize_immediately=True)
    # Isolated store: the app's default store lives in the shared sandbox
    # home, and acquiring an orchestrator lease on it would leak into other
    # tests in this process.
    application.state.store = TicketStore(persist_dir=tmp_path)
    client = TestClient(application)
    client.headers["Authorization"] = f"Bearer {application.state.api_token}"
    store = application.state.store

    ticket = store.create_ticket(CreateTicketRequest(summary="s", description="d"))
    session_id = uuid4()
    store.acquire_orchestrator_lease(
        AcquireOrchestratorLeaseRequest(
            session_id=session_id,
            instance_name="test",
            host="localhost",
            pid=1,
            process_start_id="test",
            ttl_seconds=60,
        )
    )
    claim = store.claim_ticket(ticket.id, "benchmark", session_id=session_id, epoch=1)
    approval_body = _approval_request(
        session_id=str(session_id), claim_id=claim["claim_id"]
    )
    ticket.custom_fields["validated_run_file"] = {
        "validation_id": approval_body.validation_id,
        "state": "executable",
        "runfile_fingerprint": approval_body.presented_run_file_digest,
        "execution_intent_digest": approval_body.execution_intent_digest,
    }
    store._persist_ticket(ticket)
    approval = store.create_approval_request(
        ticket.id, approval_body, created_by="benchmark"
    )

    body = {"decision": "approved", "reason": "LGTM"}
    first = client.post(
        f"/api/v1/tickets/{ticket.id}/approvals/{approval.approval_request_id}/resolve",
        json=body,
    )
    assert first.status_code == 200, first.text
    # Ambiguous send: the response was lost, the client retries identically.
    replay = client.post(
        f"/api/v1/tickets/{ticket.id}/approvals/{approval.approval_request_id}/resolve",
        json=body,
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["status"] == "approved"
    assert replay.json()["approval_request_id"] == approval.approval_request_id
    # A different decision is still a structured conflict.
    conflict = client.post(
        f"/api/v1/tickets/{ticket.id}/approvals/{approval.approval_request_id}/resolve",
        json={"decision": "rejected"},
    )
    assert conflict.status_code == 409


def test_mint_rejects_malformed_approval_entry(tmp_path) -> None:
    store = TicketStore(persist_dir=tmp_path)
    ticket = store.create_ticket(CreateTicketRequest(summary="s", description="d"))
    session_id = uuid4()
    store.acquire_orchestrator_lease(
        AcquireOrchestratorLeaseRequest(
            session_id=session_id,
            instance_name="test",
            host="localhost",
            pid=1,
            process_start_id="test",
            ttl_seconds=60,
        )
    )
    claim = store.claim_ticket(ticket.id, "benchmark", session_id=session_id, epoch=1)
    body = _approval_request(session_id=str(session_id), claim_id=claim["claim_id"])
    ticket.custom_fields.update(
        validated_run_file={
            "validation_id": body.validation_id,
            "runfile_fingerprint": body.presented_run_file_digest,
            "execution_intent_digest": body.execution_intent_digest,
        },
        approval_requests={"broken": None},
    )
    store._persist_ticket(ticket)
    with pytest.raises(ValueError, match="approval request state is malformed"):
        store.create_approval_request(ticket.id, body, created_by="benchmark")


@pytest.mark.parametrize("action", ["create", "consume"])
def test_malformed_stored_approval_body_is_redacted(
    tmp_path: Path, action: str
) -> None:
    from fastapi.testclient import TestClient

    from state_store.main import create_app

    store, ticket, approval = _store_with_approval(tmp_path)
    key = approval.approval_request_id
    entry = store._tickets[ticket.id].custom_fields["approval_requests"][key]
    entry.update(audit_pending={"trace": {}}, status="SECRETJUNK")
    store._persist_ticket(store._tickets[ticket.id])
    request = _approval_request(
        session_id=approval.session_id, claim_id=approval.claim_id
    )
    app = create_app(initialize_immediately=True)
    app.state.store = store
    path = f"/api/v1/tickets/{ticket.id}/approvals"
    headers = {
        "Authorization": f"Bearer {app.state.api_token}",
        "X-Agentic-Perf-Orchestrator-Session": request.session_id,
        "X-Agentic-Perf-Orchestrator-Epoch": request.session_epoch,
        "X-Agentic-Perf-Claim-Id": request.claim_id,
        "X-Agentic-Perf-Invocation-Id": request.invocation_id,
        "X-Agentic-Perf-Tool-Call-Id": request.tool_call_id,
    }
    with TestClient(app) as client:
        response = client.post(
            path if action == "create" else f"{path}/{key}/consume",
            headers=headers,
            json=request.model_dump(mode="json"),
        )
    assert response.status_code == 409
    assert response.json() == {"detail": {"reason": "malformed_approval"}}
