"""Tests for state store mutation audit trail.

Covers: audit entries for every mutation type, actor propagation,
sequence monotonicity, backward compatibility, reload recovery,
and the GET /api/v1/audit query endpoint.
"""

from __future__ import annotations

import json
import logging
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from providers.benchmark_identity import MalformedApprovalIdentityError
from state_store.audit import AuditLog, set_actor
from state_store.main import APPROVAL_ENVELOPE_BINDING_CONFLICT, create_app
from state_store.models import (
    AddCommentRequest,
    CreateTicketRequest,
    ResolveApprovalRequest,
    Ticket,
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


def _create_misbound_ticket(client: TestClient, *, closed: bool = False) -> str:
    """Persist a valid audit envelope whose ticket identity is another ticket."""
    response = client.post(
        "/api/v1/tickets",
        json={"summary": "misbound approval", "description": "desc"},
    )
    ticket_id = response.json()["id"]
    if closed:
        client.app.state.store.force_close(ticket_id)
    _persist_misbound_marker(client, ticket_id)
    return ticket_id


def _persist_misbound_marker(client: TestClient, ticket_id: str) -> None:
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
        approval_id: {
            "ticket_id": ticket_id,
            "approval_request_id": approval_id,
            "audit_pending": {"audit": event.model_dump(mode="json")},
        }
    }
    store._persist_ticket(ticket)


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
        approval_id: {
            "ticket_id": ticket_id,
            "approval_request_id": approval_id,
            "audit_pending": {"audit": {"attributes": "broken"}},
        }
    }
    store._persist_ticket(ticket)
    return ticket_id


def _assert_binding_conflict(response) -> None:
    assert response.status_code == 409
    assert response.json() == {"detail": APPROVAL_ENVELOPE_BINDING_CONFLICT}


def _assert_skip_warning(caplog: pytest.LogCaptureFixture, ticket_id: str) -> None:
    assert any(
        record.levelno == logging.WARNING
        and f"Excluding {ticket_id} from listing" in record.getMessage()
        for record in caplog.records
    )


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
        _create_misbound_ticket(client, closed=True)
        client.post(
            "/api/v1/tickets",
            json={"summary": "healthy ticket", "description": "desc"},
        )

        _assert_binding_conflict(client.get("/api/v1/tickets"))

    async def test_active_poll_isolates_binding_conflicts(
        self, client, monkeypatch, caplog
    ) -> None:
        from orchestrator import poller

        closed = _create_misbound_ticket(client, closed=True)
        store = TicketStore(persist_dir=client.app.state.store._persist_dir)
        client.app.state.store = store
        healthy = store.create_ticket(
            CreateTicketRequest(summary="healthy", description="")
        )
        url = "/api/v1/tickets?exclude_status=closed"
        response = client.get(url)
        assert response.status_code == 200
        assert [t["id"] for t in response.json()] == [healthy.id]
        assert closed in store._deferred_paths
        _assert_binding_conflict(client.get("/api/v1/tickets"))
        assert [t["id"] for t in client.get(url).json()] == [healthy.id]
        bad = _create_misbound_ticket(client)
        _assert_binding_conflict(client.get(url))
        asgi_client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=client.app), headers=client.headers
        )
        monkeypatch.setattr(poller.httpx, "AsyncClient", lambda **kwargs: asgi_client)
        assert [t["id"] for t in await poller.fetch_all_tickets("http://test")] == [
            healthy.id
        ]
        _assert_skip_warning(caplog, bad)

    @pytest.mark.parametrize("field", ["ticket_id", "approval_request_id"])
    def test_cleared_marker_binding_blocks_collection_and_mutation(
        self, client, field
    ) -> None:
        ticket_id = _create_misbound_ticket(client)
        store = client.app.state.store
        ticket = store._tickets[ticket_id]
        entry = next(iter(ticket.custom_fields["approval_requests"].values()))
        del entry["audit_pending"]
        entry[field] = "other"
        store._persist_ticket(ticket)
        path = store._persist_dir / f"{ticket_id}.json"
        before = path.read_bytes()
        _assert_binding_conflict(client.get("/api/v1/tickets"))
        _assert_binding_conflict(
            client.post(
                f"/api/v1/tickets/{ticket_id}/comments",
                json={"author": "alice", "body": "hi"},
            )
        )
        assert path.read_bytes() == before

    def test_misbound_approval_marker_conflicts_on_tickets_since(self, client):
        _create_misbound_ticket(client)

        _assert_binding_conflict(client.get("/api/v1/tickets/since/0"))

    @pytest.mark.parametrize("missing", [False, True], ids=["blank", "missing"])
    @pytest.mark.parametrize(
        "broken_marker", [False, True], ids=["valid-audit", "broken-audit"]
    )
    def test_pending_marker_requires_outer_ticket_id(
        self, client: TestClient, missing: bool, broken_marker: bool
    ) -> None:
        store = client.app.state.store
        ticket = store.create_ticket(
            CreateTicketRequest(summary="pending", description="")
        )
        key = "apr-" + "a" * 32
        audit = client.app.state.audit_log.prepare_event(
            "approval_requested", ticket.id, {"approval_request_id": key}
        )
        entry = {
            "approval_request_id": key,
            "validation_id": "val-1",
            "presented_run_file_digest": "a" * 64,
            "execution_intent_digest": "b" * 64,
            "audit_pending": {"audit": audit.model_dump(mode="json")},
        }
        if broken_marker:
            entry["audit_pending"]["audit"]["attributes"] = "broken"
        if not missing:
            entry["ticket_id"] = ""
        stored = store._tickets[ticket.id]
        stored.custom_fields["approval_requests"] = {key: entry}
        store._persist_ticket(stored)

        persisted = store._persist_dir / f"{ticket.id}.json"
        before = persisted.read_bytes()
        snapshot = stored.model_copy(deep=True)
        path = f"/api/v1/tickets/{ticket.id}"
        resolution = ResolveApprovalRequest(decision="cancelled")
        for response in (
            client.get(path),
            client.post(
                f"{path}/approvals/{key}/resolve", json=resolution.model_dump()
            ),
        ):
            assert response.status_code == 409
            assert response.json() == {"detail": {"reason": "malformed_approval"}}
        with pytest.raises(MalformedApprovalIdentityError):
            store.resolve_approval_request(
                ticket.id, key, resolution, resolved_by="user"
            )

        stop = client.post("/api/v1/stop-all", json={"mode": "hard"})
        assert stop.status_code == 200
        assert stop.json() == {
            "affected": [],
            "count": 0,
            "skipped": [
                {
                    "id": ticket.id,
                    "reason": "malformed_approval",
                    "approval_request_id": key,
                }
            ],
        }
        assert store._tickets[ticket.id] == snapshot
        assert persisted.read_bytes() == before

    @pytest.mark.parametrize("marker", ["cleared", "valid_pending", "empty_pending"])
    def test_invalid_approval_fails_closed(
        self, client: TestClient, marker: str
    ) -> None:
        ticket_id = _create_malformed_pending_ticket(client)
        store = client.app.state.store
        ticket = store._tickets[ticket_id]
        key, entry = next(iter(ticket.custom_fields["approval_requests"].items()))
        if marker == "cleared":
            del entry["audit_pending"]
        elif marker == "empty_pending":
            entry.update(
                validation_id="val-1",
                presented_run_file_digest="a" * 64,
                execution_intent_digest="b" * 64,
                audit_pending={},
            )
        else:
            event = client.app.state.audit_log.prepare_event(
                "approval_requested", ticket_id, {"approval_request_id": key}
            )
            entry["audit_pending"] = {"audit": event.model_dump(mode="json")}
        store._persist_ticket(ticket)
        snapshot = ticket.model_copy(deep=True)
        persisted = store._persist_dir / f"{ticket_id}.json"
        before = persisted.read_bytes()

        path = f"/api/v1/tickets/{ticket_id}"
        for response in (
            client.get(path),
            client.get("/api/v1/tickets"),
            client.get(f"{path}/approvals"),
            client.post(
                f"{path}/approvals/{key}/resolve", json={"decision": "cancelled"}
            ),
        ):
            assert response.status_code == 409
            assert response.json() == {"detail": {"reason": "malformed_approval"}}

        stop = client.post("/api/v1/stop-all", json={"mode": "hard"})
        assert stop.status_code == 200
        assert stop.json() == {
            "affected": [],
            "count": 0,
            "skipped": [
                {
                    "id": ticket_id,
                    "reason": "malformed_approval",
                    "approval_request_id": key,
                }
            ],
        }
        assert store._tickets[ticket_id] == snapshot
        assert persisted.read_bytes() == before

    @pytest.mark.parametrize("container", [[], "x", 5, None])
    def test_non_object_approval_container_blocks_reads_and_writes(
        self, client: TestClient, container: object
    ) -> None:
        ticket_id = _create_malformed_pending_ticket(client)
        store = client.app.state.store
        ticket = store._tickets[ticket_id]
        ticket.custom_fields["approval_requests"] = container
        store._persist_ticket(ticket)
        persisted = store._persist_dir / f"{ticket_id}.json"
        before = persisted.read_bytes()
        collection = "/api/v1/tickets"
        path = f"{collection}/{ticket_id}"
        approvals = f"{path}/approvals"
        body = {
            "validation_id": "val-1",
            "presented_run_file_digest": "a" * 64,
            "execution_intent_digest": "b" * 64,
        }
        for response in (
            client.get(path),
            client.get(collection),
            client.get(collection, params={"exclude_status": "closed"}),
            client.get(f"{collection}/since/0"),
            client.get(approvals),
            client.post(approvals, json=body),
            client.post(f"{approvals}/unknown/consume", json=body),
            client.post(f"{approvals}/unknown/resolve", json={"decision": "cancelled"}),
            client.post(f"{path}/comments", json={"author": "alice", "body": "hi"}),
        ):
            assert response.status_code == 409
            assert response.json() == {"detail": {"reason": "malformed_approval"}}

        stop = client.post("/api/v1/stop-all", json={"mode": "hard"})
        assert stop.status_code == 200
        assert stop.json() == {
            "count": 0,
            "affected": [],
            "skipped": [
                {
                    "id": ticket_id,
                    "approval_request_id": "-",
                    "reason": "malformed_approval",
                }
            ],
        }
        assert persisted.read_bytes() == before

    @pytest.mark.parametrize(
        "fault",
        [
            "container",
            "deferred-container",
            "deferred-naive-expiry",
            "misbound",
            "write-before",
            "write-after",
            "ambiguous-container",
            "marker",
            "corrupt-closed",
            "corrupt-ambiguous",
            "divergent-ambiguous",
            None,
        ],
    )
    def test_lease_takeover_preflights_all_approvals(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch, fault: str | None
    ) -> None:
        acquire = "/api/v1/control/orchestrator-lease/acquire"
        lease = {
            "instance_name": "test",
            "host": "localhost",
            "pid": 1,
            "process_start_id": "test",
            "ttl_seconds": 60,
        }
        assert (
            client.post(acquire, json={**lease, "session_id": str(uuid4())}).status_code
            == 200
        )
        store = client.app.state.store
        healthy = store.create_ticket(
            CreateTicketRequest(summary="healthy", description="")
        )
        key = "apr-" + "a" * 32
        healthy = store._tickets[healthy.id]
        healthy.custom_fields["approval_requests"] = {
            key: {
                "approval_request_id": key,
                "ticket_id": healthy.id,
                # The schema defaults omitted status to pending.
                "validation_id": "val-1",
                "presented_run_file_digest": "a" * 64,
                "execution_intent_digest": "b" * 64,
            }
        }
        second_key = "apr-" + "c" * 32
        approvals = healthy.custom_fields["approval_requests"]
        approvals[second_key] = {**approvals[key], "approval_request_id": second_key}
        store._persist_ticket(healthy)
        path = store._persist_dir / f"{healthy.id}.json"
        write_failure = fault in {"write-before", "write-after"}
        if fault and not write_failure:
            ticket_id = (
                _create_misbound_ticket(client)
                if fault == "misbound"
                else _create_malformed_pending_ticket(client)
            )
            damaged = store._tickets[ticket_id]
            if fault == "deferred-naive-expiry":
                damaged.custom_fields["approval_requests"] = {
                    key: {
                        **healthy.custom_fields["approval_requests"][key],
                        "ticket_id": ticket_id,
                        "expires_at": "2026-01-01T00:00:00",
                    }
                }
            elif fault not in {"marker", "misbound"}:
                damaged.custom_fields["approval_requests"] = None
                store._persist_ticket(damaged)
            if fault == "ambiguous-container":
                candidate = damaged.model_copy(deep=True)
                store._persist_ticket(candidate)
                damaged.custom_fields["approval_requests"] = {}
                store._pending_iteration_writes[ticket_id] = candidate, None
            if fault in {"corrupt-ambiguous", "divergent-ambiguous"}:
                store._pending_iteration_writes[ticket_id] = (
                    damaged.model_copy(deep=True),
                    None,
                )
                if fault == "corrupt-ambiguous":
                    (store._persist_dir / f"{ticket_id}.json").write_text("broken")
                else:
                    store._persist_ticket(
                        damaged.model_copy(update={"summary": "different write"})
                    )
            if fault in {
                "deferred-container",
                "deferred-naive-expiry",
                "corrupt-closed",
            }:
                healthy.status = TicketStatus.CLOSED
                store._persist_ticket(healthy)
                damaged.status = TicketStatus.CLOSED
                store._persist_ticket(damaged)
                if fault == "corrupt-closed":
                    closed_path = store._persist_dir / f"{ticket_id}.json"
                    raw = json.loads(closed_path.read_bytes())
                    raw["created_at"] = "not-a-timestamp"
                    closed_path.write_text(json.dumps(raw))
                archive = store.create_ticket(
                    CreateTicketRequest(summary="archive", description="")
                )
                archive.status = TicketStatus.CLOSED
                store._persist_ticket(archive)
                store = TicketStore(
                    persist_dir=store._persist_dir, audit_log=client.app.state.audit_log
                )
                client.app.state.store = store
                assert ticket_id in store._deferred_paths
                assert archive.id in store._deferred_paths
                read = Path.read_text

                def read_candidate(path: Path, *args, **kwargs) -> str:
                    assert path.stem != archive.id, (
                        "lease maintenance opened an approval-free archive"
                    )
                    return read(path, *args, **kwargs)

                monkeypatch.setattr(Path, "read_text", read_candidate)
        later = store._lease_now() + timedelta(minutes=2)
        monkeypatch.setattr(store, "_clock", lambda: later)
        if fault and not write_failure:
            damaged_path = store._persist_dir / f"{ticket_id}.json"
            damaged_before = damaged_path.read_bytes()
        if write_failure:
            persist = store._persist_ticket

            def fail_write(ticket: Ticket, *, require_durable: bool = False) -> None:
                assert require_durable
                if fault == "write-after":
                    persist(ticket, require_durable=True)
                raise OSError("injected write failure")

            with monkeypatch.context() as patch:
                patch.setattr(store, "_persist_ticket", fail_write)
                with pytest.raises(OSError, match="injected write failure"):
                    client.post(acquire, json={**lease, "session_id": str(uuid4())})
            assert json.loads(store._lease_path.read_bytes())["epoch"] == 1
            committed = fault == "write-after"
            disk = json.loads(path.read_bytes())["custom_fields"]["approval_requests"]
            assert (
                disk == store.get_ticket(healthy.id).custom_fields["approval_requests"]
            )
            assert (disk[key].get("status") == "cancelled") == committed
            assert sum(
                e["mutation"] == "approval_cancelled"
                for e in client.app.state.audit_log.read()
            ) == 2 * int(committed)
        takeover = client.post(acquire, json={**lease, "session_id": str(uuid4())})
        assert takeover.status_code == 200
        assert takeover.json()["epoch"] == 2
        assert json.loads(store._lease_path.read_bytes()) == takeover.json()
        disk = json.loads(path.read_bytes())["custom_fields"]["approval_requests"]
        assert {k: v["status"] for k, v in disk.items()} == dict.fromkeys(
            (key, second_key), "cancelled"
        )
        assert store.get_ticket(healthy.id).custom_fields["approval_requests"] == disk
        mutations = [
            event["mutation"] for event in client.app.state.audit_log.read(limit=100)
        ]
        assert sorted(
            e["data"]["approval_request_id"]
            for e in client.app.state.audit_log.read()
            if e["mutation"] == "approval_cancelled"
        ) == sorted((key, second_key))
        if not write_failure:
            assert mutations.count("orchestrator_lease_expire") == 1
        assert mutations.index("orchestrator_lease_expire") < mutations.index(
            "approval_cancelled"
        )
        assert mutations[-1] == "orchestrator_lease_acquire"
        if fault and not write_failure:
            assert damaged_path.read_bytes() == damaged_before
            if fault == "corrupt-closed":
                assert ticket_id in store._unreadable_ticket_paths
            elif fault == "marker":
                assert client.get(f"/api/v1/tickets/{ticket_id}").status_code == 200
            else:
                response = client.get(f"/api/v1/tickets/{ticket_id}")
                if fault == "misbound":
                    _assert_binding_conflict(response)
                else:
                    assert response.status_code == 409
                    reason = (
                        "unverified_iteration_write"
                        if fault in {"corrupt-ambiguous", "divergent-ambiguous"}
                        else "malformed_approval"
                    )
                    assert response.json() == {"detail": {"reason": reason}}

    @pytest.mark.parametrize("fault", ["body", "naive-expiry", None])
    def test_inspection_preflights_expiry(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch, fault: str | None
    ) -> None:
        store = client.app.state.store
        url = "/api/v1/control/orchestrator-lease"
        lease = {
            "instance_name": "test",
            "session_id": str(uuid4()),
            "host": "localhost",
            "pid": 1,
            "process_start_id": "test",
            "ttl_seconds": 60,
        }
        assert client.post(f"{url}/acquire", json=lease).status_code == 200
        before = {store._lease_path: store._lease_path.read_bytes()}
        for i in range(2):
            ticket = store.create_ticket(
                CreateTicketRequest(summary="inspection", description="")
            )
            ticket = store._tickets[ticket.id]
            key = "apr-" + "a" * 32
            ticket.custom_fields["approval_requests"] = {
                key: {
                    "approval_request_id": key,
                    "ticket_id": ticket.id,
                    # Legacy approvals can rely on the schema default pending status.
                    "validation_id": "val",
                    "presented_run_file_digest": "a" * 64,
                    "execution_intent_digest": "b" * 64,
                    "expires_at": store._lease_now().replace(tzinfo=None).isoformat()
                    if i and fault == "naive-expiry"
                    else store._lease_now().isoformat(),
                    "record_version": "broken" if i and fault == "body" else 1,
                }
            }
            store._persist_ticket(ticket)
            path = store._persist_dir / f"{ticket.id}.json"
            before[path] = path.read_bytes()
        later = store._lease_now() + timedelta(minutes=2)
        monkeypatch.setattr(store, "_clock", lambda: later)
        expire = store._expire_pending_approvals_unlocked

        def expire_after_unlink(ticket: Ticket) -> None:
            assert not store._lease_path.exists()
            expire(ticket)

        monkeypatch.setattr(
            store, "_expire_pending_approvals_unlocked", expire_after_unlink
        )
        response = client.get(url)
        events = [
            e["mutation"]
            for e in client.app.state.audit_log.read()
            if e["mutation"] in {"approval_expired", "orchestrator_lease_expire"}
        ]
        assert response.status_code == 200
        assert response.json() == {"lease": None}
        assert not store._lease_path.exists()
        assert events == ["approval_expired"] * (1 if fault else 2) + [
            "orchestrator_lease_expire"
        ]
        for ticket_path in before.keys() - {store._lease_path}:
            if fault and ticket_path == path:
                assert ticket_path.read_bytes() == before[ticket_path]
                response = client.get(f"/api/v1/tickets/{ticket_path.stem}")
                assert response.status_code == 409
                assert response.json() == {"detail": {"reason": "malformed_approval"}}
            else:
                assert (
                    json.loads(ticket_path.read_bytes())["custom_fields"][
                        "approval_requests"
                    ][key]["status"]
                    == "expired"
                )

    def test_malformed_pending_marker_stays_listable(self, client):
        ticket_id = _create_malformed_pending_ticket(client)

        listing = client.get("/api/v1/tickets")
        assert listing.status_code == 200
        ticket = next(t for t in listing.json() if t["id"] == ticket_id)
        marker = ticket["custom_fields"]["approval_requests"]["apr-" + "b" * 32]
        assert marker["audit_pending"] == {"audit": {"attributes": "broken"}}
        approvals = client.get(f"/api/v1/tickets/{ticket_id}/approvals")
        assert approvals.status_code == 409
        assert approvals.json() == {"detail": {"reason": "malformed_approval"}}
        assert client.get("/api/v1/tickets/since/0").status_code == 200

    def test_resolve_malformed_pending_body_returns_typed_conflict(
        self, client: TestClient
    ) -> None:
        ticket_id = _create_malformed_pending_ticket(client)
        key = "apr-" + "b" * 32
        response = client.post(
            f"/api/v1/tickets/{ticket_id}/approvals/{key}/resolve",
            json={"decision": "cancelled"},
        )
        assert response.status_code == 409
        assert response.json() == {"detail": {"reason": "malformed_approval"}}

    def test_stop_all_skips_malformed_pending_ticket(self, client: TestClient) -> None:
        ticket_id = _create_malformed_pending_ticket(client)
        store = client.app.state.store
        persisted = store._persist_dir / f"{ticket_id}.json"
        before = persisted.read_bytes()
        response = client.post("/api/v1/stop-all", json={"mode": "hard"})
        assert response.status_code == 200
        assert response.json() == {
            "affected": [],
            "count": 0,
            "skipped": [
                {
                    "id": ticket_id,
                    "approval_request_id": "apr-" + "b" * 32,
                    "reason": "malformed_approval",
                }
            ],
        }
        assert persisted.read_bytes() == before

    @pytest.mark.parametrize("paused_conflict", [False, True])
    def test_stop_all_skips_misbound_ticket(
        self, client, caplog, paused_conflict: bool
    ) -> None:
        poisoned_id = _create_misbound_ticket(client)
        healthy_id = client.post(
            "/api/v1/tickets", json={"summary": "healthy", "description": "desc"}
        ).json()["id"]

        store = client.app.state.store
        paused = store.create_ticket(
            CreateTicketRequest(summary="paused", description="")
        )
        store._tickets[paused.id].status = TicketStatus.AWAITING_CUSTOMER_GUIDANCE
        if paused_conflict:
            store._tickets[poisoned_id].status = TicketStatus.AWAITING_CUSTOMER_GUIDANCE
        response = client.post("/api/v1/stop-all", json={"mode": "hard"})

        assert response.status_code == 200
        assert [ticket["id"] for ticket in response.json()["affected"]] == [healthy_id]
        assert response.json()["skipped"] == [
            {
                "id": poisoned_id,
                "reason": "approval_envelope_binding_mismatch",
                "approval_request_id": "apr-" + "a" * 32,
            },
            {"id": paused.id, "reason": "non_dispatchable_status"},
        ]
        assert "stop_requested" not in store._tickets[paused.id].custom_fields
        assert response.json()["count"] == 1
        healthy = client.get(f"/api/v1/tickets/{healthy_id}").json()
        assert healthy["custom_fields"]["stop_requested"]["mode"] == "hard"
        _assert_skip_warning(caplog, poisoned_id)

    def test_horreum_redelivery_finds_misbound_owner(self, client) -> None:
        response = client.post("/api/v1/webhooks/horreum", json={"change": {"id": 42}})

        assert response.status_code == 200
        assert response.json()["status"] == "created"
        created = client.get(f"/api/v1/tickets/{response.json()['ticket_id']}").json()
        assert created["custom_fields"]["webhook_dedup_key"] == "horreum:change:42"
        _persist_misbound_marker(client, created["id"])
        duplicate = client.post("/api/v1/webhooks/horreum", json={"change": {"id": 42}})
        assert duplicate.status_code == 200
        assert duplicate.json()["status"] == "duplicate"
        assert duplicate.json()["ticket_id"] == created["id"]
        assert sum(client.app.state.store.count_by_status().values()) == 1

    def test_webhook_dedup_scopes_legacy_key_to_open_source(self, store) -> None:
        owner = store.create_ticket(
            CreateTicketRequest(
                summary="legacy",
                description="",
                custom_fields={"trigger_source": "horreum", "dedup_key": "k"},
            )
        )
        assert store.find_open_webhook_dedup("other", "k") is None
        assert store.find_open_webhook_dedup("horreum", "other") is None
        assert store.find_open_webhook_dedup("horreum", "k") == owner.id
        store.force_close(owner.id)
        assert store.find_open_webhook_dedup("horreum", "k") is None

    def test_sse_follow_all_skips_misbound_ticket(self, client, caplog) -> None:
        from state_store.api.stream import _active_ticket_ids

        poisoned_id = _create_misbound_ticket(client)
        healthy_id = client.post(
            "/api/v1/tickets", json={"summary": "healthy", "description": "desc"}
        ).json()["id"]

        for _ in range(2):
            assert _active_ticket_ids(client.app.state.store) == [healthy_id]
        assert (
            sum(
                record.levelno == logging.WARNING and poisoned_id in record.getMessage()
                for record in caplog.records
            )
            == 1
        )

    def test_sse_warns_for_each_observed_binding_conflict(self, client, caplog) -> None:
        from state_store.api.stream import _active_ticket_ids

        ticket_id = _create_misbound_ticket(client)
        store = client.app.state.store
        ticket = store._tickets[ticket_id]
        approvals = ticket.custom_fields["approval_requests"]
        first = next(iter(approvals))
        second = "apr-" + "b" * 32
        audit = client.app.state.audit_log.prepare_event(
            "approval_requested", "wrong-ticket", {"approval_request_id": second}
        )
        approvals[second] = {
            "approval_request_id": second,
            "ticket_id": ticket_id,
            "validation_id": "val-1",
            "presented_run_file_digest": "a" * 64,
            "execution_intent_digest": "b" * 64,
            "audit_pending": {"audit": audit.model_dump(mode="json")},
        }

        def poll(expected_warning: str) -> None:
            caplog.clear()
            for _ in range(2):
                assert ticket_id not in _active_ticket_ids(store)
            messages = [
                r.getMessage() for r in caplog.records if r.levelno == logging.WARNING
            ]
            assert len(messages) == 1
            assert expected_warning in messages[0]

        poll(first)
        approvals[first].update(
            validation_id="val-1",
            presented_run_file_digest="a" * 64,
            execution_intent_digest="b" * 64,
        )
        approvals[first]["audit_pending"]["audit"]["ticket_id"] = ticket_id
        poll(second)
        del approvals[second]["audit_pending"]
        approvals[second]["ticket_id"] = "wrong-ticket"
        poll("ticket_id binding mismatch")
        approvals[second].update(ticket_id=ticket_id, approval_request_id="wrong")
        poll("approval_request_id binding mismatch")
        approvals[second]["approval_request_id"] = " "
        poll("malformed (approval_request_id)")
        approvals[second]["approval_request_id"] = second
        assert ticket_id in _active_ticket_ids(store)
        assert ticket_id not in store._warned_misbound
        approvals[second]["ticket_id"] = "wrong"
        poll(second)
        ticket.status = TicketStatus.CLOSED
        store.archive_ticket(ticket_id)
        assert ticket_id not in store._warned_misbound

    @pytest.mark.parametrize("non_object", [False, True])
    def test_malformed_cleared_identity_conflicts_and_is_skipped(
        self, client, non_object: bool
    ) -> None:
        ticket_id = _create_misbound_ticket(client)
        entries = client.app.state.store._tickets[ticket_id].custom_fields[
            "approval_requests"
        ]
        key, entry = next(iter(entries.items()))
        del entry["audit_pending"]
        entry["ticket_id"] = "   "
        if non_object:
            entries[key] = None
        response = client.get(f"/api/v1/tickets/{ticket_id}")
        assert response.status_code == 409
        assert response.json()["detail"]["reason"] == "malformed_approval"
        assert client.post("/api/v1/stop-all", json={"mode": "hard"}).json()[
            "skipped"
        ] == [
            {
                "id": ticket_id,
                "reason": "malformed_approval",
                "approval_request_id": key,
            }
        ]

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

    def test_usage_summary_excludes_misbound_approval_ticket(
        self, client, monkeypatch, caplog
    ) -> None:
        from state_store.api import events as events_mod

        events_mod.invalidate_summary_cache()
        healthy_id = client.post(
            "/api/v1/tickets",
            json={"summary": "healthy ticket", "description": "desc"},
        ).json()["id"]
        poisoned_id = _create_misbound_ticket(client)

        store = client.app.state.store
        original = store.list_tickets
        list_tickets = Mock(side_effect=lambda **kwargs: original(**kwargs) * 2)
        monkeypatch.setattr(store, "list_tickets", list_tickets)
        bus = client.app.state.event_bus
        for ticket_id, tokens in ((healthy_id, 10), (poisoned_id, 1000)):
            bus.emit(
                ticket_id,
                "bench",
                "llm_usage",
                {"input_tokens": tokens, "output_tokens": 1},
            )

        response = client.get("/api/v1/usage/summary")

        assert response.status_code == 200
        body = response.json()
        assert healthy_id in body["by_ticket"]
        assert poisoned_id not in body["by_ticket"]
        assert body["global"]["total_tokens"] == 11
        assert body["global"]["llm_calls"] == 1
        list_tickets.assert_called_once()
        _assert_skip_warning(caplog, poisoned_id)

    def test_closed_usage_snapshot_preserves_pending_approval(
        self, client, monkeypatch
    ) -> None:
        from state_store.api import events as events_mod

        events_mod.invalidate_summary_cache()
        store = client.app.state.store
        ticket = store.create_ticket(
            CreateTicketRequest(summary="closed", description="")
        )
        store.force_close(ticket.id)
        _persist_misbound_marker(client, ticket.id)
        closed = store._tickets[ticket.id]
        entry = next(iter(closed.custom_fields["approval_requests"].values()))
        audit = client.app.state.audit_log
        event = audit.prepare_event(
            "approval_requested",
            ticket.id,
            {"approval_request_id": entry["approval_request_id"]},
        )
        entry["audit_pending"] = {"audit": event.model_dump(mode="json")}
        closed.custom_fields["benchmark_validation"] = {"validation_id": "legacy"}
        store._persist_ticket(closed)
        client.app.state.store = TicketStore(
            persist_dir=store._persist_dir,
            audit_log=audit,
            trace_store=audit._trace_store,
        )
        path = store._persist_dir / f"{ticket.id}.json"
        before = (
            path.read_bytes(),
            audit.read(),
            audit._trace_store.list_events(ticket.id),
        )
        reads = 0
        original = Path.read_text

        def counted_read(candidate: Path, *args, **kwargs) -> str:
            nonlocal reads
            if candidate == path:
                reads += 1
            return original(candidate, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", counted_read)
        monkeypatch.setattr(events_mod, "_SUMMARY_TTL", 0)
        for _ in range(3):
            response = client.get("/api/v1/usage/summary")
            assert response.status_code == 200
        assert reads == 1
        assert (
            path.read_bytes(),
            audit.read(),
            audit._trace_store.list_events(ticket.id),
        ) == before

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
