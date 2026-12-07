"""Tests for state store mutation audit trail.

Covers: audit entries for every mutation type, actor propagation,
sequence monotonicity, backward compatibility, reload recovery,
and the GET /api/v1/audit query endpoint.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from state_store.audit import AuditLog, set_actor
from state_store.main import APPROVAL_ENVELOPE_BINDING_CONFLICT, create_app
from state_store.models import (
    AddCommentRequest,
    CreateTicketRequest,
    TicketStatus,
    TransitionRequest,
)
from state_store.store import TicketStore
from state_store.trace_store import TraceStoreWriteError


@pytest.fixture
def audit_path(tmp_path):
    return tmp_path / "audit.jsonl"


@pytest.fixture
def audit_log(audit_path):
    log = AuditLog(path=audit_path)
    yield log
    log.close()


@pytest.fixture
def store(tmp_path, audit_log):
    return TicketStore(persist_dir=tmp_path / "tickets", audit_log=audit_log)


@pytest.fixture
def ticket(store):
    return store.create_ticket(
        CreateTicketRequest(summary="test ticket", description="desc"),
    )


def _read_entries(audit_path):
    """Read the public compatibility projection, never its old backing file."""
    log = AuditLog(path=audit_path)
    try:
        return log.read(limit=10_000)
    finally:
        log.close()


def test_required_audit_write_propagates_store_failure(tmp_path):
    class FailingStore:
        def insert_event(self, _event):
            raise TraceStoreWriteError("audit store unavailable")

    log = AuditLog(path=tmp_path / "audit.jsonl", trace_store=FailingStore())
    try:
        with pytest.raises(TraceStoreWriteError, match="audit store unavailable"):
            log.log_required("trace_query", "PERF-1", {"outcome": "failed"})

        log.log("trace_query", "PERF-1", {"outcome": "failed"})
    finally:
        log.close()


class TestTransitionAudit:
    def test_transition_creates_audit_entry(self, store, ticket, audit_path):
        store.transition_ticket(
            ticket.id,
            TransitionRequest(status="triage_pending"),
        )
        entries = _read_entries(audit_path)
        transitions = [e for e in entries if e["mutation"] == "transition_ticket"]
        assert len(transitions) == 1
        t = transitions[0]
        assert t["ticket_id"] == ticket.id
        assert t["data"]["old_status"] == "new"
        assert t["data"]["new_status"] == "triage_pending"

    def test_transition_with_comment(self, store, ticket, audit_path):
        store.transition_ticket(
            ticket.id,
            TransitionRequest(status="triage_pending", comment="starting triage"),
        )
        entries = _read_entries(audit_path)
        transitions = [e for e in entries if e["mutation"] == "transition_ticket"]
        assert transitions[0]["data"]["comment"] == "starting triage"


class TestCreateAudit:
    def test_create_ticket_audited(self, store, audit_path):
        t = store.create_ticket(
            CreateTicketRequest(summary="my summary", description="desc"),
        )
        entries = _read_entries(audit_path)
        creates = [e for e in entries if e["mutation"] == "create_ticket"]
        assert len(creates) >= 1
        last = creates[-1]
        assert last["ticket_id"] == t.id
        assert last["data"]["summary"] == "my summary"

    def test_summary_truncated(self, store, audit_path):
        long_summary = "x" * 300
        store.create_ticket(
            CreateTicketRequest(summary=long_summary, description="desc"),
        )
        entries = _read_entries(audit_path)
        creates = [e for e in entries if e["mutation"] == "create_ticket"]
        assert len(creates[-1]["data"]["summary"]) == 200


class TestUpdateFieldsAudit:
    def test_logs_keys_not_values(self, store, ticket, audit_path):
        store.update_fields(ticket.id, {"foo": "bar", "baz": {"nested": "big"}})
        entries = _read_entries(audit_path)
        updates = [e for e in entries if e["mutation"] == "update_fields"]
        assert len(updates) == 1
        assert updates[0]["data"]["field_names"] == ["baz", "foo"]
        assert "bar" not in json.dumps(updates[0]["data"])


class TestForceCloseAudit:
    def test_force_close_audited(self, store, ticket, audit_path):
        store.transition_ticket(
            ticket.id,
            TransitionRequest(status="triage_pending"),
        )
        store.force_close(ticket.id, comment="shutting down")
        entries = _read_entries(audit_path)
        closes = [e for e in entries if e["mutation"] == "force_close"]
        assert len(closes) == 1
        assert closes[0]["data"]["old_status"] == "triage_pending"
        assert closes[0]["data"]["comment"] == "shutting down"

    def test_force_close_already_closed(self, store, ticket, audit_path):
        store.force_close(ticket.id)
        store.force_close(ticket.id)
        entries = _read_entries(audit_path)
        closes = [e for e in entries if e["mutation"] == "force_close"]
        assert len(closes) == 2
        assert closes[1]["data"]["result"] == "already_closed"


class TestClaimAudit:
    def test_claim_success_audited(self, store, ticket, audit_path):
        store.claim_ticket(ticket.id, "orch-1", 300)
        entries = _read_entries(audit_path)
        claims = [e for e in entries if e["mutation"] == "claim_ticket"]
        assert len(claims) == 1
        assert claims[0]["data"]["result"] == "claimed"
        assert claims[0]["data"]["owner"] == "orch-1"

    def test_claim_reject_audited(self, store, ticket, audit_path):
        store.claim_ticket(ticket.id, "orch-1", 300)
        store.claim_ticket(ticket.id, "orch-2", 300)
        entries = _read_entries(audit_path)
        claims = [e for e in entries if e["mutation"] == "claim_ticket"]
        rejected = [c for c in claims if c["data"]["result"] == "rejected"]
        assert len(rejected) == 1
        assert rejected[0]["data"]["held_by"] == "orch-1"

    def test_release_claim_audited(self, store, ticket, audit_path):
        store.claim_ticket(ticket.id, "orch-1", 300)
        store.release_claim(ticket.id, "orch-1")
        entries = _read_entries(audit_path)
        releases = [e for e in entries if e["mutation"] == "release_claim"]
        assert len(releases) == 1
        assert releases[0]["data"]["result"] == "released"

    def test_release_not_owner_audited(self, store, ticket, audit_path):
        store.claim_ticket(ticket.id, "orch-1", 300)
        store.release_claim(ticket.id, "orch-2")
        entries = _read_entries(audit_path)
        releases = [e for e in entries if e["mutation"] == "release_claim"]
        assert len(releases) == 1
        assert releases[0]["data"]["result"] == "not_owner"

    def test_renew_claim_audited(self, store, ticket, audit_path):
        store.claim_ticket(ticket.id, "orch-1", 300)
        store.renew_claim(ticket.id, "orch-1", 600)
        entries = _read_entries(audit_path)
        renews = [e for e in entries if e["mutation"] == "renew_claim"]
        assert len(renews) == 1
        assert renews[0]["data"]["result"] == "renewed"

    def test_renew_not_owner_audited(self, store, ticket, audit_path):
        store.claim_ticket(ticket.id, "orch-1", 300)
        store.renew_claim(ticket.id, "orch-2", 600)
        entries = _read_entries(audit_path)
        renews = [e for e in entries if e["mutation"] == "renew_claim"]
        assert len(renews) == 1
        assert renews[0]["data"]["result"] == "not_owner"


class TestSetOwnersAudit:
    def test_set_owners_audited(self, store, ticket, audit_path):
        store.set_owners(ticket.id, ["alice", "bob"])
        entries = _read_entries(audit_path)
        owner_changes = [e for e in entries if e["mutation"] == "set_owners"]
        assert len(owner_changes) == 1
        assert owner_changes[0]["data"]["old_owners"] == []
        assert owner_changes[0]["data"]["new_owners"] == ["alice", "bob"]


class TestCommentAudit:
    def test_add_comment_audited(self, store, ticket, audit_path):
        store.add_comment(
            ticket.id,
            AddCommentRequest(author="tester", body="hello"),
        )
        entries = _read_entries(audit_path)
        comments = [e for e in entries if e["mutation"] == "add_comment"]
        assert len(comments) == 1
        assert comments[0]["data"]["author"] == "tester"
        assert "comment_id" in comments[0]["data"]


class TestActorPropagation:
    def test_actor_in_entry(self, store, ticket, audit_path):
        set_actor("service", "deployment", "127.0.0.1")
        store.update_fields(ticket.id, {"key": "val"})
        entries = _read_entries(audit_path)
        updates = [e for e in entries if e["mutation"] == "update_fields"]
        actor = updates[0]["actor"]
        assert actor["kind"] == "service"
        assert actor["username"] == "deployment"
        assert actor["ip"] == "127.0.0.1"


class TestSequenceOrdering:
    def test_seq_monotonic(self, store, ticket, audit_path):
        store.transition_ticket(
            ticket.id,
            TransitionRequest(status="triage_pending"),
        )
        store.update_fields(ticket.id, {"x": 1})
        store.add_comment(
            ticket.id,
            AddCommentRequest(author="a", body="b"),
        )
        entries = _read_entries(audit_path)
        seqs = [e["seq"] for e in entries]
        assert seqs == sorted(seqs)
        assert len(set(seqs)) == len(seqs)


class TestBackwardCompat:
    def test_store_works_without_audit(self, tmp_path):
        store = TicketStore(persist_dir=tmp_path)
        t = store.create_ticket(
            CreateTicketRequest(summary="no audit", description="test"),
        )
        store.transition_ticket(
            t.id,
            TransitionRequest(status="triage_pending"),
        )
        result = store.get_ticket(t.id)
        assert result.status == TicketStatus.TRIAGE_PENDING


class TestAuditReload:
    def test_seq_continues_after_reload(self, audit_path):
        log1 = AuditLog(path=audit_path)
        log1.log("create_ticket", "PERF-1", {"summary": "first"})
        log1.log("create_ticket", "PERF-2", {"summary": "second"})
        seq_before = log1.latest_seq
        log1.close()

        log2 = AuditLog(path=audit_path)
        log2.log("create_ticket", "PERF-3", {"summary": "third"})
        entries = _read_entries(audit_path)
        assert entries[-1]["seq"] == seq_before + 1
        log2.close()


def _create_misbound_ticket(client) -> str:
    """Persist a valid audit envelope whose ticket identity is another ticket."""
    response = client.post(
        "/api/v1/tickets",
        json={"summary": "misbound approval", "description": "desc"},
    )
    ticket_id = response.json()["id"]
    approval_id = "apr-" + "a" * 32
    audit = client.app.state.audit_log
    event = audit.prepare_event(
        "approval_requested",
        "other-ticket",
        {"approval_request_id": approval_id},
    )
    store = client.app.state.store
    ticket = store._tickets[ticket_id]
    ticket.custom_fields["approval_requests"] = {
        approval_id: {"audit_pending": {"audit": event.model_dump(mode="json")}}
    }
    store._persist_ticket(ticket)
    return ticket_id


def _create_malformed_pending_ticket(client) -> str:
    """Persist a pending audit marker that is structurally malformed."""
    response = client.post(
        "/api/v1/tickets",
        json={"summary": "malformed approval", "description": "desc"},
    )
    ticket_id = response.json()["id"]
    approval_id = "apr-" + "b" * 32
    store = client.app.state.store
    ticket = store._tickets[ticket_id]
    ticket.custom_fields["approval_requests"] = {
        approval_id: {"audit_pending": {"audit": {"attributes": "broken"}}}
    }
    store._persist_ticket(ticket)
    return ticket_id


def _assert_binding_conflict(response) -> None:
    assert response.status_code == 409
    assert response.json() == {"detail": APPROVAL_ENVELOPE_BINDING_CONFLICT}


class TestAuditEndpoint:
    @pytest.fixture
    def app_with_audit(self, tmp_path):
        application = create_app(initialize_immediately=True)
        audit = AuditLog(path=tmp_path / "audit.jsonl")
        store = TicketStore(
            persist_dir=tmp_path / "tickets",
            audit_log=audit,
        )
        application.state.store = store
        application.state.audit_log = audit
        return application

    @pytest.fixture
    def client(self, app_with_audit):
        c = TestClient(app_with_audit)
        c.headers["Authorization"] = f"Bearer {app_with_audit.state.api_token}"
        return c

    def test_audit_endpoint_returns_entries(self, client):
        client.post(
            "/api/v1/tickets",
            json={"summary": "test", "description": "desc"},
        )
        r = client.get("/api/v1/audit")
        assert r.status_code == 200
        data = r.json()
        assert len(data["entries"]) >= 1
        assert data["latest_seq"] >= 1

    def test_misbound_approval_marker_returns_structured_conflict(self, client):
        ticket_id = _create_misbound_ticket(client)

        _assert_binding_conflict(client.get(f"/api/v1/tickets/{ticket_id}"))

    @pytest.mark.parametrize(
        ("method", "suffix", "body"),
        [
            ("get", "/approvals", None),
            ("get", "/comments", None),
            (
                "post",
                "/approvals",
                {
                    "validation_id": "val-1",
                    "presented_run_file_digest": "a" * 64,
                    "execution_intent_digest": "b" * 64,
                },
            ),
            ("post", "/comments", {"author": "alice", "body": "hi"}),
            ("patch", "/fields", {"fields": {}}),
            ("post", "/transition", {"status": "executing_benchmark"}),
        ],
    )
    def test_misbound_approval_marker_is_structured_conflict_for_ticket_routes(
        self, client, method, suffix, body
    ):
        ticket_id = _create_misbound_ticket(client)
        kwargs = {} if body is None else {"json": body}

        response = getattr(client, method)(
            f"/api/v1/tickets/{ticket_id}{suffix}", **kwargs
        )

        _assert_binding_conflict(response)

    def test_misbound_approval_marker_conflicts_on_ticket_collection(self, client):
        _create_misbound_ticket(client)
        client.post(
            "/api/v1/tickets",
            json={"summary": "healthy ticket", "description": "desc"},
        )

        _assert_binding_conflict(client.get("/api/v1/tickets"))

    def test_misbound_approval_marker_conflicts_on_tickets_since(self, client):
        _create_misbound_ticket(client)

        _assert_binding_conflict(client.get("/api/v1/tickets/since/0"))

    def test_malformed_pending_marker_stays_listable(self, client):
        ticket_id = _create_malformed_pending_ticket(client)

        listing = client.get("/api/v1/tickets")
        assert listing.status_code == 200
        assert ticket_id in [t["id"] for t in listing.json()]
        assert client.get("/api/v1/tickets/since/0").status_code == 200

    def test_ticket_collection_and_usage_summary_without_misbound_marker(self, client):
        from state_store.api import events as events_mod

        events_mod.invalidate_summary_cache()
        ticket_id = client.post(
            "/api/v1/tickets",
            json={"summary": "healthy ticket", "description": "desc"},
        ).json()["id"]

        listing = client.get("/api/v1/tickets")
        assert listing.status_code == 200
        assert [t["id"] for t in listing.json()] == [ticket_id]
        assert client.get("/api/v1/tickets/since/0").status_code == 200

        summary = client.get("/api/v1/usage/summary")
        assert summary.status_code == 200
        assert summary.json()["global"]["llm_calls"] == 0

    def test_usage_summary_excludes_misbound_approval_ticket(self, client, monkeypatch):
        from state_store.api import events as events_mod

        events_mod.invalidate_summary_cache()
        healthy_id = client.post(
            "/api/v1/tickets",
            json={"summary": "healthy ticket", "description": "desc"},
        ).json()["id"]
        poisoned_id = _create_misbound_ticket(client)

        bus = client.app.state.event_bus
        monkeypatch.setattr(
            bus,
            "get_usage_events",
            lambda ticket_ids=None: [
                {
                    "ticket_id": ticket_id,
                    "event_type": "llm_usage",
                    "data": {"input_tokens": 10, "output_tokens": 1},
                }
                for ticket_id in sorted(ticket_ids or [])
            ],
        )

        response = client.get("/api/v1/usage/summary")

        assert response.status_code == 200
        body = response.json()
        assert healthy_id in body["by_ticket"]
        assert poisoned_id not in body["by_ticket"]

    def test_audit_filter_by_ticket(self, client):
        r1 = client.post(
            "/api/v1/tickets",
            json={"summary": "ticket A", "description": "desc"},
        )
        tid = r1.json()["id"]
        client.post(
            "/api/v1/tickets",
            json={"summary": "ticket B", "description": "desc"},
        )
        r = client.get(f"/api/v1/audit?ticket_id={tid}")
        data = r.json()
        assert all(e["ticket_id"] == tid for e in data["entries"])

    def test_audit_since_filter(self, client):
        client.post(
            "/api/v1/tickets",
            json={"summary": "first", "description": "desc"},
        )
        r1 = client.get("/api/v1/audit")
        latest = r1.json()["latest_seq"]

        client.post(
            "/api/v1/tickets",
            json={"summary": "second", "description": "desc"},
        )
        r2 = client.get(f"/api/v1/audit?since={latest}")
        entries = r2.json()["entries"]
        assert len(entries) >= 1
        assert all(e["seq"] > latest for e in entries)
