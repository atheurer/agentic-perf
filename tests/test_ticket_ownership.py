"""Tests for ticket ownership and write gating (PR 2)."""

from __future__ import annotations

from datetime import datetime
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from state_store.identity import UserStore
from state_store.main import create_app
from state_store.models import TicketStatus


def _make_multi_user_app(tmp_path):
    """Create an app with multi-user mode enabled."""
    user_store = UserStore(persist_path=tmp_path / "users.json")

    from state_store.auth import make_auth_dependency
    from state_store.main import mount_routers

    app = (
        create_app.__wrapped__(initialize_immediately=True)
        if hasattr(create_app, "__wrapped__")
        else create_app(initialize_immediately=True)
    )

    token = app.state.api_token

    app.state.multi_user = True
    app.state.user_store = user_store

    auth = make_auth_dependency(
        token,
        multi_user=True,
        user_store=user_store,
    )
    app.state.auth_dependency = auth

    app.router.routes.clear()
    mount_routers(app, auth)

    return app, user_store, token


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTIC_PERF_FENCE_RECONCILER_TOKEN", "trusted")
    app, user_store, deploy_token = _make_multi_user_app(tmp_path)
    return app, user_store, deploy_token


@pytest.fixture()
def admin_client(env):
    app, _, deploy_token = env
    c = TestClient(app)
    c.headers["Authorization"] = f"Bearer {deploy_token}"
    return c


@pytest.fixture()
def app(env):
    app, _, _ = env
    return app


@pytest.fixture()
def user_store(env):
    _, store, _ = env
    return store


@pytest.fixture()
def deploy_token(env):
    _, _, token = env
    return token


def _create_user(admin_client, username, is_admin=False):
    r = admin_client.post(
        "/api/v1/users",
        json={"username": username, "is_admin": is_admin},
    )
    r.raise_for_status()
    return r.json()["token"]


def _user_client(app, token):
    c = TestClient(app)
    c.headers["Authorization"] = f"Bearer {token}"
    return c


def _create_ticket(client, owners=None):
    body = {
        "summary": "test ticket",
        "description": "test description",
    }
    if owners is not None:
        body["owners"] = owners
    r = client.post("/api/v1/tickets", json=body)
    r.raise_for_status()
    tid = r.json()["id"]
    client.post(
        f"/api/v1/tickets/{tid}/transition",
        json={"status": "triage_pending"},
    )
    return tid


class TestTicketCreation:
    def test_user_creates_ticket_is_owner(self, admin_client, app):
        token = _create_user(admin_client, "alice")
        c = _user_client(app, token)
        r = c.post(
            "/api/v1/tickets",
            json={"summary": "test", "description": "test"},
        )
        assert r.status_code == 200
        ticket = r.json()
        assert ticket["created_by"] == "alice"
        assert "alice" in ticket["owners"]

    def test_user_creates_ticket_with_extra_owners(self, admin_client, app):
        _create_user(admin_client, "alice")
        token_bob = _create_user(admin_client, "bob")
        c = _user_client(app, token_bob)
        r = c.post(
            "/api/v1/tickets",
            json={
                "summary": "test",
                "description": "test",
                "owners": ["alice"],
            },
        )
        assert r.status_code == 200
        ticket = r.json()
        assert ticket["created_by"] == "bob"
        assert "alice" in ticket["owners"]
        assert "bob" in ticket["owners"]

    def test_service_creates_ticket_unclaimed(self, admin_client):
        r = admin_client.post(
            "/api/v1/tickets",
            json={"summary": "test", "description": "test"},
        )
        assert r.status_code == 200
        ticket = r.json()
        assert ticket["created_by"] == ""
        assert ticket["owners"] == []

    def test_service_creates_ticket_with_owners(self, admin_client):
        _create_user(admin_client, "alice")
        r = admin_client.post(
            "/api/v1/tickets",
            json={
                "summary": "test",
                "description": "test",
                "owners": ["alice"],
            },
        )
        assert r.status_code == 200
        assert r.json()["owners"] == ["alice"]


class TestWriteGating:
    @pytest.mark.parametrize("key", ["tuning_contract", "tuning_contract:abc"])
    def test_owner_cannot_patch_tuning_contract(self, admin_client, app, key):
        client = _user_client(app, _create_user(admin_client, "alice"))
        ticket = _create_ticket(client)
        response = client.patch(
            f"/api/v1/tickets/{ticket}/fields", json={"fields": {key: {}}}
        )
        assert response.status_code == 403
        assert "service authentication" in response.json()["detail"]

    def test_owner_can_update_fields(self, admin_client, app):
        token = _create_user(admin_client, "alice")
        c = _user_client(app, token)
        tid = _create_ticket(c)

        r = c.patch(
            f"/api/v1/tickets/{tid}/fields",
            json={"fields": {"note": "hello"}},
        )
        assert r.status_code == 200

    def test_non_owner_cannot_update_fields(self, admin_client, app):
        token_alice = _create_user(admin_client, "alice")
        token_bob = _create_user(admin_client, "bob")
        c_alice = _user_client(app, token_alice)
        c_bob = _user_client(app, token_bob)
        tid = _create_ticket(c_alice)

        r = c_bob.patch(
            f"/api/v1/tickets/{tid}/fields",
            json={"fields": {"note": "hello"}},
        )
        assert r.status_code == 403

    def test_admin_can_update_any_ticket(self, admin_client, app):
        token = _create_user(admin_client, "alice")
        c = _user_client(app, token)
        tid = _create_ticket(c)

        r = admin_client.patch(
            f"/api/v1/tickets/{tid}/fields",
            json={"fields": {"note": "admin edit"}},
        )
        assert r.status_code == 200

    def test_service_can_update_any_ticket(self, admin_client, app):
        token = _create_user(admin_client, "alice")
        c = _user_client(app, token)
        tid = _create_ticket(c)

        r = admin_client.patch(
            f"/api/v1/tickets/{tid}/fields",
            json={"fields": {"note": "service edit"}},
        )
        assert r.status_code == 200

    def test_unclaimed_ticket_writable_by_anyone(self, admin_client, app):
        tid = _create_ticket(admin_client)
        token = _create_user(admin_client, "bob")
        c = _user_client(app, token)
        r = c.patch(
            f"/api/v1/tickets/{tid}/fields",
            json={"fields": {"note": "bob edit"}},
        )
        assert r.status_code == 200


class TestTransitionGating:
    def test_owner_can_transition(self, admin_client, app):
        token = _create_user(admin_client, "alice")
        c = _user_client(app, token)
        tid = _create_ticket(c)

        r = c.post(
            f"/api/v1/tickets/{tid}/transition",
            json={"status": "awaiting_hardware"},
        )
        assert r.status_code == 200

    def test_non_owner_cannot_transition(self, admin_client, app):
        token_alice = _create_user(admin_client, "alice")
        token_bob = _create_user(admin_client, "bob")
        c_alice = _user_client(app, token_alice)
        c_bob = _user_client(app, token_bob)
        tid = _create_ticket(c_alice)

        r = c_bob.post(
            f"/api/v1/tickets/{tid}/transition",
            json={"status": "awaiting_hardware"},
        )
        assert r.status_code == 403


class TestCommentGating:
    def test_owner_can_comment(self, admin_client, app):
        token = _create_user(admin_client, "alice")
        c = _user_client(app, token)
        tid = _create_ticket(c)

        r = c.post(
            f"/api/v1/tickets/{tid}/comments",
            json={"author": "alice", "body": "hello"},
        )
        assert r.status_code == 200

    def test_non_owner_cannot_comment(self, admin_client, app):
        token_alice = _create_user(admin_client, "alice")
        token_bob = _create_user(admin_client, "bob")
        c_alice = _user_client(app, token_alice)
        c_bob = _user_client(app, token_bob)
        tid = _create_ticket(c_alice)

        r = c_bob.post(
            f"/api/v1/tickets/{tid}/comments",
            json={"author": "bob", "body": "hello"},
        )
        assert r.status_code == 403

    def test_user_comment_author_overridden(self, admin_client, app):
        token = _create_user(admin_client, "alice")
        c = _user_client(app, token)
        tid = _create_ticket(c)

        r = c.post(
            f"/api/v1/tickets/{tid}/comments",
            json={"author": "spoofed", "body": "hello"},
        )
        assert r.status_code == 200
        comment = r.json()
        assert comment["author"] == "alice"

    def test_service_keeps_client_author(self, admin_client, app):
        tid = _create_ticket(admin_client)
        r = admin_client.post(
            f"/api/v1/tickets/{tid}/comments",
            json={"author": "triage-agent", "body": "agent comment"},
        )
        assert r.status_code == 200
        assert r.json()["author"] == "triage-agent"


class TestStopGating:
    def test_owner_can_stop(self, admin_client, app):
        token = _create_user(admin_client, "alice")
        c = _user_client(app, token)
        tid = _create_ticket(c)

        r = c.post(
            f"/api/v1/tickets/{tid}/stop",
            json={"mode": "graceful"},
        )
        assert r.status_code == 200

    def test_non_owner_cannot_stop(self, admin_client, app):
        token_alice = _create_user(admin_client, "alice")
        token_bob = _create_user(admin_client, "bob")
        c_alice = _user_client(app, token_alice)
        c_bob = _user_client(app, token_bob)
        tid = _create_ticket(c_alice)

        r = c_bob.post(
            f"/api/v1/tickets/{tid}/stop",
            json={"mode": "graceful"},
        )
        assert r.status_code == 403

    def test_stop_all_requires_admin(self, admin_client, app):
        token = _create_user(admin_client, "alice")
        c = _user_client(app, token)

        r = c.post("/api/v1/stop-all", json={"mode": "graceful"})
        assert r.status_code == 403

    def test_stop_all_admin_succeeds(self, admin_client):
        r = admin_client.post("/api/v1/stop-all", json={"mode": "graceful"})
        assert r.status_code == 200


class TestInterjectGating:
    def test_owner_can_interject(self, admin_client, app):
        token = _create_user(admin_client, "alice")
        c = _user_client(app, token)
        tid = _create_ticket(c)

        r = c.post(
            f"/api/v1/tickets/{tid}/interject",
            json={"message": "hello"},
        )
        assert r.status_code == 200
        interjections = [
            event
            for event in app.state.event_bus.get_events(tid, since=0, limit=100)
            if event["event_type"] == "user_interjection"
        ]
        assert len(interjections) == 1
        assert interjections[0]["agent"] == "alice"

    def test_non_owner_cannot_interject(self, admin_client, app):
        token_alice = _create_user(admin_client, "alice")
        token_bob = _create_user(admin_client, "bob")
        c_alice = _user_client(app, token_alice)
        c_bob = _user_client(app, token_bob)
        tid = _create_ticket(c_alice)

        r = c_bob.post(
            f"/api/v1/tickets/{tid}/interject",
            json={"message": "hello"},
        )
        assert r.status_code == 403

    def test_owner_can_record_user_reply(self, admin_client, app):
        token = _create_user(admin_client, "alice")
        client = _user_client(app, token)
        ticket_id = _create_ticket(client)

        response = client.post(
            f"/api/v1/tickets/{ticket_id}/user-reply",
            json={"message": "approved"},
        )

        assert response.status_code == 200
        replies = [
            event
            for event in app.state.event_bus.get_events(ticket_id, since=0, limit=100)
            if event["event_type"] == "user_reply"
        ]
        assert len(replies) == 1
        assert replies[0]["agent"] == "alice"

    def test_non_owner_cannot_record_user_reply(self, admin_client, app):
        alice = _user_client(app, _create_user(admin_client, "alice"))
        bob = _user_client(app, _create_user(admin_client, "bob"))
        ticket_id = _create_ticket(alice)

        response = bob.post(
            f"/api/v1/tickets/{ticket_id}/user-reply",
            json={"message": "approved"},
        )

        assert response.status_code == 403
        assert not any(
            event["event_type"] == "user_reply"
            for event in app.state.event_bus.get_events(ticket_id, since=0, limit=100)
        )


class TestOwnerManagement:
    def test_add_owner(self, admin_client, app):
        token_alice = _create_user(admin_client, "alice")
        _create_user(admin_client, "bob")
        c_alice = _user_client(app, token_alice)
        tid = _create_ticket(c_alice)

        r = c_alice.put(f"/api/v1/tickets/{tid}/owners/bob")
        assert r.status_code == 200
        assert "bob" in r.json()["owners"]

    def test_remove_owner(self, admin_client, app):
        token_alice = _create_user(admin_client, "alice")
        _create_user(admin_client, "bob")
        c_alice = _user_client(app, token_alice)
        tid = _create_ticket(c_alice)

        c_alice.put(f"/api/v1/tickets/{tid}/owners/bob")

        r = c_alice.delete(f"/api/v1/tickets/{tid}/owners/bob")
        assert r.status_code == 200
        assert "bob" not in r.json()["owners"]

    def test_last_owner_protected(self, admin_client, app):
        token = _create_user(admin_client, "alice")
        c = _user_client(app, token)
        tid = _create_ticket(c)

        r = c.delete(f"/api/v1/tickets/{tid}/owners/alice")
        assert r.status_code == 409

    def test_non_owner_cannot_add_owner(self, admin_client, app):
        token_alice = _create_user(admin_client, "alice")
        token_bob = _create_user(admin_client, "bob")
        c_alice = _user_client(app, token_alice)
        c_bob = _user_client(app, token_bob)
        tid = _create_ticket(c_alice)

        r = c_bob.put(f"/api/v1/tickets/{tid}/owners/bob")
        assert r.status_code == 403

    def test_list_owners(self, admin_client, app):
        token = _create_user(admin_client, "alice")
        c = _user_client(app, token)
        tid = _create_ticket(c)

        r = c.get(f"/api/v1/tickets/{tid}/owners")
        assert r.status_code == 200
        assert "alice" in r.json()["owners"]


class TestClaimCarveout:
    def test_claim_unclaimed_self(self, admin_client, app):
        """Any user can add themselves to an unclaimed ticket."""
        _create_user(admin_client, "alice")
        tid = _create_ticket(admin_client)

        token = _create_user(admin_client, "bob")
        c = _user_client(app, token)

        r = c.put(f"/api/v1/tickets/{tid}/owners/bob")
        assert r.status_code == 200
        assert "bob" in r.json()["owners"]

    def test_cannot_add_others_to_unclaimed(self, admin_client, app):
        """User cannot add someone else to an unclaimed ticket."""
        _create_user(admin_client, "alice")
        token_bob = _create_user(admin_client, "bob")
        tid = _create_ticket(admin_client)

        c = _user_client(app, token_bob)
        r = c.put(f"/api/v1/tickets/{tid}/owners/alice")
        assert r.status_code == 403

    def test_cannot_claim_owned_ticket(self, admin_client, app):
        """User cannot add themselves to a ticket owned by someone else."""
        token_alice = _create_user(admin_client, "alice")
        token_bob = _create_user(admin_client, "bob")
        c_alice = _user_client(app, token_alice)
        tid = _create_ticket(c_alice)

        c_bob = _user_client(app, token_bob)
        r = c_bob.put(f"/api/v1/tickets/{tid}/owners/bob")
        assert r.status_code == 403

    def test_admin_can_add_anyone_to_unclaimed(self, admin_client, app):
        _create_user(admin_client, "alice")
        tid = _create_ticket(admin_client)

        r = admin_client.put(f"/api/v1/tickets/{tid}/owners/alice")
        assert r.status_code == 200
        assert "alice" in r.json()["owners"]


class TestImportedFixtureResumeAuthorization:
    def test_ordinary_writer_cannot_self_authorize_fixture_resume(
        self, admin_client, app
    ):
        user_token = _create_user(admin_client, "alice")
        response = admin_client.post(
            "/api/v1/tickets",
            json={
                "summary": "fixture",
                "description": "fixture",
                "custom_fields": {"imported_fixture": True},
            },
        )
        response.raise_for_status()
        ticket_id = response.json()["id"]
        stored = app.state.store._tickets[ticket_id]
        stored.status = TicketStatus.AWAITING_CUSTOMER_GUIDANCE
        stored.previous_status = None
        app.state.store._persist_ticket(stored)

        writer = _user_client(app, user_token)
        response = writer.post(
            f"/api/v1/tickets/{ticket_id}/transition",
            json={"status": "triage_pending", "reviewed_resume": True},
        )
        assert response.status_code == 403

    def test_admin_can_authorize_fixture_resume(self, admin_client, app):
        response = admin_client.post(
            "/api/v1/tickets",
            json={
                "summary": "fixture",
                "description": "fixture",
                "custom_fields": {"imported_fixture": True},
            },
        )
        response.raise_for_status()
        ticket_id = response.json()["id"]
        stored = app.state.store._tickets[ticket_id]
        stored.status = TicketStatus.AWAITING_CUSTOMER_GUIDANCE
        stored.previous_status = None
        app.state.store._persist_ticket(stored)

        response = admin_client.post(
            f"/api/v1/tickets/{ticket_id}/transition",
            json={"status": "triage_pending", "reviewed_resume": True},
        )
        assert response.status_code == 200
        assert (
            response.json()["custom_fields"]["imported_fixture_reviewed"]["reviewed_by"]
            == "deployment"
        )

    def test_ordinary_writer_cannot_mutate_fixture_controls_or_claim(
        self, admin_client, app
    ):
        user_token = _create_user(admin_client, "alice")
        response = admin_client.post(
            "/api/v1/tickets",
            json={
                "summary": "fixture",
                "description": "fixture",
                "custom_fields": {"imported_fixture": True},
            },
        )
        response.raise_for_status()
        ticket_id = response.json()["id"]
        writer = _user_client(app, user_token)
        for fields in (
            {"imported_fixture": False},
            {"imported_fixture_reviewed": {"reviewed_by": "attacker"}},
            {"import_provenance": {}},
            {"custom_fields": {"imported_fixture": False}},
            {"importedFixture": False},
        ):
            response = writer.patch(
                f"/api/v1/tickets/{ticket_id}/fields",
                json={"fields": fields},
            )
            assert response.status_code == 422

        response = writer.post(
            f"/api/v1/tickets/{ticket_id}/claim",
            json={"owner": "attacker", "duration_seconds": 300},
        )
        assert response.status_code == 403


class TestLegacyMode:
    """When multi_user=False, all write gating is disabled."""

    @pytest.fixture()
    def legacy_client(self):
        app = (
            create_app.__wrapped__(initialize_immediately=True)
            if hasattr(create_app, "__wrapped__")
            else create_app(initialize_immediately=True)
        )
        token = app.state.api_token
        c = TestClient(app)
        c.headers["Authorization"] = f"Bearer {token}"
        return c

    def test_legacy_no_gating(self, legacy_client):
        r = legacy_client.post(
            "/api/v1/tickets",
            json={"summary": "test", "description": "test"},
        )
        r.raise_for_status()
        tid = r.json()["id"]

        legacy_client.post(
            f"/api/v1/tickets/{tid}/transition",
            json={"status": "triage_pending"},
        )

        r = legacy_client.patch(
            f"/api/v1/tickets/{tid}/fields",
            json={"fields": {"note": "hello"}},
        )
        assert r.status_code == 200

    def test_legacy_stop_all_no_admin_required(self, legacy_client):
        r = legacy_client.post(
            "/api/v1/stop-all",
            json={"mode": "graceful"},
        )
        assert r.status_code == 200


class TestHostBindingsRegistry:
    def test_operator_correction_stamps_only_changes_and_obeys_fences(self):
        from providers.directives import ssh_key_policy_fingerprint
        from providers.host_identity import host_bindings_fingerprint

        app = create_app(initialize_immediately=True)
        client = _user_client(app, app.state.api_token)
        ticket_id = _create_ticket(client)
        path = f"/api/v1/tickets/{ticket_id}/host-bindings"
        initial = {
            "H1": {"host": "keep.test", "provenance": {"source": "allocation"}},
            "H2": {"host": "old.test"},
        }
        source = "authorized_operator_correction"
        bindings = {
            **initial,
            "H2": {"host": "new.test", "provenance": {"actor": "forged"}},
            "H3": {"host": "extra.test"},
        }
        body = {"source": source, "bindings": bindings, "expected_bindings": initial}
        assert (
            client.patch(
                path, json={"source": source, "bindings": bindings}
            ).status_code
            == 422
        )
        client.patch(
            path,
            json={
                "source": "ticket_allocation",
                "bindings": initial,
                "expected_bindings": {},
            },
        ).raise_for_status()
        assert (
            client.patch(path, json={**body, "expected_bindings": {}}).status_code
            == 409
        )
        stale_claim = client.patch(
            path,
            json=body,
            headers={
                "X-Agentic-Perf-Orchestrator-Session": str(uuid4()),
                "X-Agentic-Perf-Orchestrator-Epoch": "1",
                "X-Agentic-Perf-Claim-Id": "stale",
            },
        )
        assert stale_claim.status_code == 409
        assert stale_claim.json()["detail"]["reason"] == "not_leader"

        client.post(
            f"{path}/launch-fence",
            json={
                "launch_id": "launch-1",
                "validation_id": "val-1",
                "claim_token": "attempt-1",
                "host_bindings_fingerprint": host_bindings_fingerprint(initial),
                "directives_fingerprint": ssh_key_policy_fingerprint({}),
            },
        ).raise_for_status()
        blocked = client.patch(path, json=body)
        assert blocked.status_code == 409
        assert "fenced" in blocked.text
        assert (
            app.state.store.get_ticket(ticket_id).custom_fields["host_bindings"]
            == initial
        )
        client.delete(
            f"{path}/launch-fence/launch-1",
            headers={"X-Launch-Claim-Token": "attempt-1"},
        ).raise_for_status()

        fence_audit = {
            entry["mutation"]: entry["data"]
            for entry in app.state.audit_log.read(ticket_id)
            if entry["mutation"].startswith("host_bindings_launch_fence")
        }
        assert "attempt-1" not in str(fence_audit["host_bindings_launch_fenced"])
        assert (
            fence_audit["host_bindings_launch_fence_released"]["resolution"]
            == "owner_released"
        )

        response = client.patch(path, json=body)
        response.raise_for_status()
        stored = response.json()["custom_fields"]["host_bindings"]
        assert stored["H1"] == initial["H1"]
        for ref in ("H2", "H3"):
            assert stored[ref]["host"] == bindings[ref]["host"]
            provenance = stored[ref]["provenance"]
            assert provenance["actor"] == "deployment"
            assert provenance["source"] == source
            assert datetime.fromisoformat(provenance["recorded_at"]).tzinfo is not None

        records = [
            entry["data"]
            for entry in app.state.audit_log.read(ticket_id)
            if entry["mutation"] == "host_bindings_updated"
            and entry["data"]["source"] == source
        ]
        assert len(records) == 1
        assert records[0]["actor"] == "deployment"
        assert records[0]["references"] == ["H1", "H2", "H3"]

    def test_operator_correction_forbidden_in_multi_user_mode(self, admin_client, app):
        owner = _user_client(app, _create_user(admin_client, "operator-test-owner"))
        ticket_id = _create_ticket(owner)
        for client in (admin_client, owner):
            result = client.patch(
                f"/api/v1/tickets/{ticket_id}/host-bindings",
                json={
                    "source": "authorized_operator_correction",
                    "bindings": {"H1": {"host": "new.test"}},
                    "expected_bindings": {},
                },
            )
            assert result.status_code == 403
        assert (
            "host_bindings" not in app.state.store.get_ticket(ticket_id).custom_fields
        )

    def test_registry_requires_conditional_writer_and_is_ticket_scoped(
        self, admin_client
    ):
        seeded = admin_client.post(
            "/api/v1/tickets",
            json={
                "summary": "registry seed attempt",
                "description": "test",
                "custom_fields": {
                    "host_bindings": {"H1": {"host": "agent-invented.example.test"}}
                },
            },
        )
        assert seeded.status_code == 422

        first = _create_ticket(admin_client)
        second = _create_ticket(admin_client)
        bindings = {"H1": {"host": "client.example.test", "roles": ["client"]}}

        direct = admin_client.patch(
            f"/api/v1/tickets/{first}/fields",
            json={"fields": {"host_bindings": bindings}},
        )
        assert direct.status_code == 422

        registered = admin_client.patch(
            f"/api/v1/tickets/{first}/host-bindings",
            json={
                "bindings": bindings,
                "expected_bindings": {},
                "source": "ticket_allocation",
            },
        )
        assert registered.status_code == 200

        stale = admin_client.patch(
            f"/api/v1/tickets/{first}/host-bindings",
            json={
                "bindings": {"H1": {"host": "attacker.example.test"}},
                "expected_bindings": {},
                "source": "ticket_allocation",
            },
        )
        assert stale.status_code == 409
        assert (
            admin_client.get(f"/api/v1/tickets/{first}").json()["custom_fields"][
                "host_bindings"
            ]
            == bindings
        )
        assert (
            "host_bindings"
            not in admin_client.get(f"/api/v1/tickets/{second}").json()["custom_fields"]
        )

    def test_user_correction_requires_ticket_write_access_and_is_audited(
        self, admin_client, app
    ):
        from providers.directives import ssh_key_policy_fingerprint

        owner_token = _create_user(admin_client, "registry-owner")
        owner = _user_client(app, owner_token)
        ticket_id = _create_ticket(owner)
        correction = {
            "H1": {
                "host": "corrected.example.test",
                "roles": ["client"],
                "source": "authorized_user_correction",
            }
        }

        outsider_token = _create_user(admin_client, "registry-outsider")
        outsider = _user_client(app, outsider_token)
        denied = outsider.patch(
            f"/api/v1/tickets/{ticket_id}/host-bindings",
            json={
                "bindings": correction,
                "expected_bindings": {},
                "source": "authorized_user_correction",
            },
        )
        assert denied.status_code == 403
        service_denied = admin_client.patch(
            f"/api/v1/tickets/{ticket_id}/host-bindings",
            json={
                "bindings": correction,
                "expected_bindings": {},
                "source": "authorized_user_correction",
            },
        )
        assert service_denied.status_code == 403

        accepted = owner.patch(
            f"/api/v1/tickets/{ticket_id}/host-bindings",
            json={
                "bindings": correction,
                "expected_bindings": {},
                "source": "authorized_user_correction",
            },
        )
        assert accepted.status_code == 200
        stored = owner.get(f"/api/v1/tickets/{ticket_id}").json()["custom_fields"][
            "host_bindings"
        ]["H1"]
        assert stored["host"] == "corrected.example.test"
        assert stored["provenance"]["source"] == "authorized_user_correction"
        assert stored["provenance"]["actor"] == "registry-owner"

        user_claim = owner.post(
            f"/api/v1/tickets/{ticket_id}/host-bindings/launch-fence",
            json={
                "launch_id": "agent-or-user-forgery",
                "validation_id": "val-a",
                "claim_token": "attempt-forgery",
                "host_bindings_fingerprint": "a" * 64,
                "directives_fingerprint": ssh_key_policy_fingerprint({}),
            },
        )
        assert user_claim.status_code == 403
        user_reconciliation = owner.post(
            f"/api/v1/tickets/{ticket_id}/host-bindings/launch-fence/agent-or-user-forgery/reconcile-release",
            json={
                "resolution": "launch_confirmed",
                "resolution_reference": "RECON-USER-1",
            },
        )
        assert user_reconciliation.status_code == 403

    def test_failed_registry_persistence_does_not_publish_live_mapping(
        self, admin_client, app, monkeypatch
    ):
        from state_store.store import TicketStore

        ticket_id = _create_ticket(admin_client)
        store = app.state.store
        before = store.get_ticket(ticket_id)
        before_bindings = before.custom_fields.get("host_bindings", {})

        def fail_persist(_ticket, *, require_durable=False):
            assert require_durable is True
            raise OSError("simulated durable write failure")

        monkeypatch.setattr(store, "_persist_ticket", fail_persist)
        with pytest.raises(OSError, match="simulated durable write failure"):
            store.update_host_bindings(
                ticket_id,
                {"H1": {"host": "client.example.test", "roles": ["client"]}},
                before_bindings,
                source="ticket_allocation",
                actor="service",
            )

        assert store.get_ticket(ticket_id).custom_fields.get("host_bindings", {}) == (
            before_bindings
        )
        restarted = TicketStore(persist_dir=store._persist_dir, audit_log=store._audit)
        assert (
            restarted.get_ticket(ticket_id).custom_fields.get("host_bindings", {})
            == before_bindings
        )

    def test_launch_fence_blocks_correction_after_final_registry_check(
        self, admin_client, app
    ):
        from providers.directives import ssh_key_policy_fingerprint
        from providers.host_identity import host_bindings_fingerprint
        from state_store.store import HostBindingsChangedError

        ticket_id = _create_ticket(admin_client)
        store = app.state.store
        initial = store.get_ticket(ticket_id).custom_fields.get("host_bindings", {})
        assigned = {"H1": {"host": "controller.example.test", "roles": ["controller"]}}
        store.update_host_bindings(
            ticket_id,
            assigned,
            initial,
            source="ticket_allocation",
            actor="service",
        )

        # This digest models the final validation snapshot check immediately
        # before Crucible start. The durable claim closes the gap after it.
        checked_digest = host_bindings_fingerprint(assigned)
        store.claim_host_bindings_launch_fence(
            ticket_id,
            launch_id="launch-1",
            claim_token="owner",
            validation_id="val-a",
            expected_fingerprint=checked_digest,
            expected_directives_fingerprint=ssh_key_policy_fingerprint({}),
        )
        with pytest.raises(HostBindingsChangedError, match="fenced"):
            store.update_host_bindings(
                ticket_id,
                {"H1": {"host": "corrected.example.test", "roles": ["controller"]}},
                assigned,
                source="authorized_user_correction",
                actor="owner",
            )

        fenced = store.get_ticket(ticket_id).custom_fields
        assert fenced["host_bindings"] == assigned
        assert fenced["host_bindings_launch_fence"]["launch_id"] == "launch-1"

        store.release_host_bindings_launch_fence(
            ticket_id, launch_id="launch-1", claim_token="owner"
        )
        corrected = {"H1": {"host": "corrected.example.test", "roles": ["controller"]}}
        store.update_host_bindings(
            ticket_id,
            corrected,
            assigned,
            source="authorized_user_correction",
            actor="owner",
        )
        assert store.get_ticket(ticket_id).custom_fields["host_bindings"] == corrected

    def test_launch_fence_survives_restart_and_has_trusted_reconciliation(
        self, admin_client, app, monkeypatch
    ):
        from providers.directives import ssh_key_policy_fingerprint
        from providers.host_identity import host_bindings_fingerprint
        from state_store.store import HostBindingsChangedError, TicketStore

        ticket_id = _create_ticket(admin_client)
        store = app.state.store
        initial = store.get_ticket(ticket_id).custom_fields.get("host_bindings", {})
        bindings = {"H1": {"host": "controller.example.test", "roles": ["controller"]}}
        store.update_host_bindings(
            ticket_id,
            bindings,
            initial,
            source="ticket_allocation",
            actor="service",
        )
        claim_audit = []
        claim_trace = []
        monkeypatch.setattr(
            store,
            "_audit_log",
            lambda action, record_id, details: claim_audit.append(
                (action, record_id, details)
            ),
        )
        monkeypatch.setattr(
            store,
            "_trace_mutation",
            lambda *args, **kwargs: claim_trace.append((args, kwargs)),
        )
        store.claim_host_bindings_launch_fence(
            ticket_id,
            launch_id="launch-before-crash",
            validation_id="val-a",
            expected_fingerprint=host_bindings_fingerprint(bindings),
            expected_directives_fingerprint=ssh_key_policy_fingerprint({}),
        )
        assert claim_audit[-1][0] == "host_bindings_launch_fenced"
        assert claim_audit[-1][2]["controller_assignment_fingerprint"]
        assert claim_trace[-1][0][1] == "host_bindings_launch_fenced"
        assert claim_trace[-1][1]["attributes"]["launch_id"] == ("launch-before-crash")

        restarted = TicketStore(persist_dir=store._persist_dir, audit_log=store._audit)
        assert (
            restarted.get_ticket(ticket_id).custom_fields["host_bindings_launch_fence"][
                "launch_id"
            ]
            == "launch-before-crash"
        )
        # A client that lost the original POST response cannot adopt an active
        # fence after the state-store restarts: an automatic retry that does
        # not carry the original per-attempt claim token must fail closed and
        # send the operator to the reconcile path.
        with pytest.raises(HostBindingsChangedError, match="reconcile"):
            restarted.claim_host_bindings_launch_fence(
                ticket_id,
                launch_id="launch-before-crash",
                validation_id="val-a",
                expected_fingerprint=host_bindings_fingerprint(bindings),
                expected_directives_fingerprint=ssh_key_policy_fingerprint({}),
            )
        assert (
            restarted.get_ticket(ticket_id).custom_fields["host_bindings_launch_fence"][
                "launch_id"
            ]
            == "launch-before-crash"
        )
        with pytest.raises(HostBindingsChangedError, match="fenced"):
            restarted.update_host_bindings(
                ticket_id,
                {"H1": {"host": "corrected.example.test", "roles": ["controller"]}},
                bindings,
                source="authorized_user_correction",
                actor="owner",
            )

        audit_records = []
        monkeypatch.setattr(
            restarted,
            "_audit_log",
            lambda action, record_id, details: audit_records.append(
                (action, record_id, details)
            ),
        )
        restarted.release_host_bindings_launch_fence(
            ticket_id,
            launch_id="launch-before-crash",
            resolution="launch_not_started",
            resolution_reference="RECON-1490-1",
        )
        # DELETE is idempotent if the first response was lost after commit.
        restarted.release_host_bindings_launch_fence(
            ticket_id,
            launch_id="launch-before-crash",
        )
        assert audit_records[-1][0] == "host_bindings_launch_fence_released"
        assert audit_records[-1][2] == {
            "launch_id": "launch-before-crash",
            "resolution": "launch_not_started",
            "resolution_reference": "RECON-1490-1",
        }

    def test_launch_fence_binds_controller_assignment_and_blocks_generic_updates(
        self, admin_client, app
    ):
        from providers.directives import ssh_key_policy_fingerprint
        from providers.host_identity import (
            controller_assignment_fingerprint,
            host_bindings_fingerprint,
        )
        from state_store.store import HostBindingsChangedError

        ticket_id = _create_ticket(admin_client)
        store = app.state.store
        bindings = {"H1": {"host": "controller.example.test", "roles": ["controller"]}}
        store.update_host_bindings(
            ticket_id,
            bindings,
            store.get_ticket(ticket_id).custom_fields.get("host_bindings", {}),
            source="ticket_allocation",
            actor="service",
        )
        store.update_fields(
            ticket_id,
            {
                "assigned_hardware_ips": {"controller": "controller.example.test"},
                "ssh_hardware_ips": {"controller": "198.51.100.10"},
            },
        )
        validated_snapshot = store.get_ticket(ticket_id).model_dump(mode="json")
        assignment_digest = controller_assignment_fingerprint(validated_snapshot)

        # An allocation edit between validation and fence claim must make the
        # old snapshot fail, even though host_bindings itself did not change.
        store.update_fields(
            ticket_id,
            {"assigned_hardware_ips": {"controller": "changed.example.test"}},
        )
        with pytest.raises(HostBindingsChangedError, match="controller assignment"):
            store.claim_host_bindings_launch_fence(
                ticket_id,
                launch_id="launch-assignment",
                validation_id="val-assignment",
                expected_fingerprint=host_bindings_fingerprint(bindings),
                expected_controller_assignment_fingerprint=assignment_digest,
                expected_directives_fingerprint=ssh_key_policy_fingerprint({}),
            )

        current = store.get_ticket(ticket_id)
        store.claim_host_bindings_launch_fence(
            ticket_id,
            launch_id="launch-assignment",
            validation_id="val-assignment",
            expected_fingerprint=host_bindings_fingerprint(bindings),
            expected_controller_assignment_fingerprint=(
                controller_assignment_fingerprint(current.model_dump(mode="json"))
            ),
            expected_directives_fingerprint=ssh_key_policy_fingerprint({}),
        )
        with pytest.raises(ValueError, match="controller assignment fields are fenced"):
            store.update_fields(
                ticket_id,
                {"ssh_hardware_ips": {"controller": "198.51.100.99"}},
            )

    def test_launch_fence_api_serializes_late_correction(
        self, admin_client, app, monkeypatch
    ):
        from providers.directives import ssh_key_policy_fingerprint
        from providers.host_identity import (
            controller_assignment_fingerprint,
            host_bindings_fingerprint,
        )

        ticket_id = _create_ticket(admin_client)
        bindings = {"H1": {"host": "controller.example.test", "roles": ["controller"]}}
        registered = admin_client.patch(
            f"/api/v1/tickets/{ticket_id}/host-bindings",
            json={
                "bindings": bindings,
                "expected_bindings": {},
                "source": "ticket_allocation",
            },
        )
        assert registered.status_code == 200
        ticket_snapshot = admin_client.get(f"/api/v1/tickets/{ticket_id}").json()

        claimed = admin_client.post(
            f"/api/v1/tickets/{ticket_id}/host-bindings/launch-fence",
            json={
                "launch_id": "launch-after-final-check",
                "validation_id": "val-a",
                "claim_token": "attempt-final-check",
                "host_bindings_fingerprint": host_bindings_fingerprint(bindings),
                "directives_fingerprint": ssh_key_policy_fingerprint({}),
                "controller_assignment_fingerprint": controller_assignment_fingerprint(
                    ticket_snapshot
                ),
            },
        )
        assert claimed.status_code == 200
        changed_assignment = admin_client.patch(
            f"/api/v1/tickets/{ticket_id}/fields",
            json={
                "fields": {
                    "assigned_hardware_ips": {"controller": "changed.example.test"}
                }
            },
        )
        assert changed_assignment.status_code == 422
        assert "controller assignment fields are fenced" in changed_assignment.text
        generic_forgery = admin_client.patch(
            f"/api/v1/tickets/{ticket_id}/fields",
            json={
                "fields": {
                    "host_bindings_launch_fence": {
                        "launch_id": "forged",
                        "host_bindings_fingerprint": "b" * 64,
                    }
                }
            },
        )
        assert generic_forgery.status_code == 422

        correction = admin_client.patch(
            f"/api/v1/tickets/{ticket_id}/host-bindings",
            json={
                "bindings": {
                    "H1": {"host": "corrected.example.test", "roles": ["controller"]}
                },
                "expected_bindings": bindings,
                "source": "ticket_allocation",
            },
        )
        assert correction.status_code == 409

        url = f"/api/v1/tickets/{ticket_id}/host-bindings/launch-fence/launch-after-final-check"
        another = {
            "launch_id": "different",
            "validation_id": "other",
            "claim_token": "other",
            "host_bindings_fingerprint": host_bindings_fingerprint(bindings),
            "directives_fingerprint": ssh_key_policy_fingerprint({}),
        }
        conflict = admin_client.post(url.rsplit("/", 1)[0], json=another)
        assert conflict.status_code == 409
        assert (
            conflict.json()["detail"]["active_launch_id"] == "launch-after-final-check"
        )
        assert conflict.json()["detail"]["reason"] == "active_fence"
        assert "attempt-final-check" not in claimed.text
        assert (
            admin_client.delete(
                url, headers={"X-Launch-Claim-Token": "other"}
            ).status_code
            == 403
        )
        reconcile = {
            "resolution": "launch_not_started",
            "resolution_reference": "operator verification",
        }
        assert (
            admin_client.post(url + "/reconcile-release", json=reconcile).status_code
            == 403
        )
        from state_store.trace_store import TraceStoreWriteError

        with monkeypatch.context() as broken:

            def fail(event):
                raise TraceStoreWriteError("unavailable")

            broken.setattr(app.state.store._audit._trace_store, "insert_event", fail)
            owner_release = admin_client.delete(
                url, headers={"X-Launch-Claim-Token": "attempt-final-check"}
            )
            assert owner_release.status_code == 503
            unavailable = admin_client.post(
                url + "/reconcile-release",
                json=reconcile,
                headers={"X-Fence-Reconciler-Token": "trusted"},
            )
            assert unavailable.status_code == 503
        assert (
            app.state.store.get_ticket(ticket_id).custom_fields[
                "host_bindings_launch_fence"
            ]["launch_id"]
            == "launch-after-final-check"
        )
        from paths import TRACE_HISTORY_DB_PATH

        assert app.state.store._trace_store.history_db_path == TRACE_HISTORY_DB_PATH
        closed = app.state.store.force_close(ticket_id)
        assert (
            closed.custom_fields["host_bindings_launch_fence"]["launch_id"]
            == "launch-after-final-check"
        )
        archive = admin_client.delete(f"/api/v1/tickets/{ticket_id}")
        assert archive.status_code == 409
        released = admin_client.post(
            f"/api/v1/tickets/{ticket_id}/host-bindings/launch-fence/launch-after-final-check/reconcile-release",
            headers={"X-Fence-Reconciler-Token": "trusted"},
            json={
                "resolution": "launch_not_started",
                "resolution_reference": "RECON-1490-2",
            },
        )
        assert released.status_code == 200
        import hashlib

        audit = app.state.store._audit.read(ticket_id)
        (authorization,) = [
            event
            for event in audit
            if event["mutation"] == "host_bindings_launch_fence_reconcile_authorized"
        ]
        assert (
            authorization["data"]["reconciler_id"]
            == hashlib.sha256(b"trusted").hexdigest()[:16]
        )
        duplicate_release = admin_client.delete(
            f"/api/v1/tickets/{ticket_id}/host-bindings/launch-fence/launch-after-final-check"
        )
        assert duplicate_release.status_code == 200
        another["host_bindings_fingerprint"] = "b" * 64
        stale = admin_client.post(url.rsplit("/", 1)[0], json=another)
        assert stale.status_code == 409
        assert stale.json()["detail"]["reason"] == "fingerprint_changed"

    def test_failed_fence_persistence_does_not_publish_live_claim(
        self, admin_client, app, monkeypatch
    ):
        from providers.directives import ssh_key_policy_fingerprint
        from providers.host_identity import host_bindings_fingerprint

        ticket_id = _create_ticket(admin_client)
        store = app.state.store
        bindings = store.get_ticket(ticket_id).custom_fields.get("host_bindings", {})

        def fail_persist(_ticket, *, require_durable=False):
            assert require_durable is True
            raise OSError("simulated fence write failure")

        monkeypatch.setattr(store, "_persist_ticket", fail_persist)
        with pytest.raises(OSError, match="fence write failure"):
            store.claim_host_bindings_launch_fence(
                ticket_id,
                launch_id="launch-persist-failure",
                validation_id="val-a",
                expected_fingerprint=host_bindings_fingerprint(bindings),
                expected_directives_fingerprint=ssh_key_policy_fingerprint({}),
            )
        assert (
            "host_bindings_launch_fence"
            not in store.get_ticket(ticket_id).custom_fields
        )


class TestOwnersPersistence:
    def test_owners_survive_serialization(self, admin_client, app):
        token = _create_user(admin_client, "alice")
        c = _user_client(app, token)
        tid = _create_ticket(c)

        r = c.get(f"/api/v1/tickets/{tid}")
        assert r.status_code == 200
        ticket = r.json()
        assert "alice" in ticket["owners"]
        assert ticket["created_by"] == "alice"

    def test_add_owner_idempotent(self, admin_client, app):
        token = _create_user(admin_client, "alice")
        c = _user_client(app, token)
        tid = _create_ticket(c)

        r = c.put(f"/api/v1/tickets/{tid}/owners/alice")
        assert r.status_code == 200
        assert r.json()["owners"].count("alice") == 1

    def test_add_nonexistent_user_rejected(self, admin_client, app):
        token = _create_user(admin_client, "alice")
        c = _user_client(app, token)
        tid = _create_ticket(c)

        r = c.put(f"/api/v1/tickets/{tid}/owners/ghost")
        assert r.status_code == 404

    def test_remove_nonowner_rejected(self, admin_client, app):
        token = _create_user(admin_client, "alice")
        c = _user_client(app, token)
        tid = _create_ticket(c)

        r = c.delete(f"/api/v1/tickets/{tid}/owners/bob")
        assert r.status_code == 404


class TestAbortGating:
    def test_non_owner_cannot_abort(self, admin_client, app):
        token_alice = _create_user(admin_client, "alice")
        token_bob = _create_user(admin_client, "bob")
        c_alice = _user_client(app, token_alice)
        c_bob = _user_client(app, token_bob)

        r = c_alice.post(
            "/api/v1/tickets",
            json={"summary": "t", "description": "t"},
        )
        tid = r.json()["id"]
        c_alice.post(
            f"/api/v1/tickets/{tid}/transition",
            json={"status": "triage_pending"},
        )
        admin_client.post(
            f"/api/v1/tickets/{tid}/transition",
            json={"status": "awaiting_customer_guidance"},
        )

        r = c_bob.post(f"/api/v1/tickets/{tid}/abort")
        assert r.status_code == 403


@pytest.mark.parametrize("malformed", [[], "allow", 7])
def test_create_rejects_malformed_directives(
    admin_client: TestClient, malformed: object
) -> None:
    response = admin_client.post(
        "/api/v1/tickets",
        json={
            "summary": "policy",
            "description": "test",
            "custom_fields": {"directives": malformed},
        },
    )
    assert response.status_code == 422
    assert response.json()["detail"] == "directives must be an object"


def test_create_accepts_explicit_null_directives(admin_client: TestClient) -> None:
    """JSON null means "no directives" and is stored as absence."""
    response = admin_client.post(
        "/api/v1/tickets",
        json={
            "summary": "policy",
            "description": "test",
            "custom_fields": {"directives": None},
        },
    )
    assert response.status_code == 200
    fields = response.json()["custom_fields"]
    assert "directives" not in fields


async def test_chat_and_api_preserve_key_restriction(
    admin_client: TestClient, app
) -> None:
    import httpx

    from agents.chat.tools import _update_ticket_fields

    ticket_id = _create_ticket(admin_client)
    url = f"/api/v1/tickets/{ticket_id}/fields"
    restricted = {"ssh_key_management": "no_changes"}
    admin_client.patch(
        url, json={"fields": {"directives": restricted}}
    ).raise_for_status()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        for replacement in ({"ssh_key_management": "allow"}, {}, None, [], "allow"):
            assert (
                admin_client.patch(
                    url, json={"fields": {"directives": replacement}}
                ).status_code
                == 422
            )
        for replacement in ({"ssh_key_management": "allow"}, {}):
            with pytest.raises(httpx.HTTPStatusError) as exc:
                await _update_ticket_fields(
                    client,
                    "http://testserver",
                    dict(admin_client.headers),
                    {
                        "ticket_id": ticket_id,
                        "fields": {"directives": replacement, "release": "fixture"},
                    },
                )
            assert exc.value.response.status_code == 422
        await _update_ticket_fields(
            client,
            "http://testserver",
            dict(admin_client.headers),
            {"ticket_id": ticket_id, "fields": {"release": "fixture"}},
        )
    fields = admin_client.get(f"/api/v1/tickets/{ticket_id}").json()["custom_fields"]
    assert fields["directives"] == {**restricted, "release": "fixture"}


def test_update_accepts_null_directives_when_unrestricted(
    admin_client: TestClient,
) -> None:
    created = admin_client.post(
        "/api/v1/tickets",
        json={
            "summary": "clear directives",
            "description": "test",
            "custom_fields": {"directives": {"release": "monthly"}},
        },
    )
    assert created.status_code == 200
    ticket_id = created.json()["id"]

    response = admin_client.patch(
        f"/api/v1/tickets/{ticket_id}/fields",
        json={"fields": {"directives": None}},
    )
    assert response.status_code == 200
    assert "directives" not in response.json()["custom_fields"]
