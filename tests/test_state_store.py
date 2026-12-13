"""Tests for state store transition logic.

Covers: double request_clarification, previous_status preservation.
"""

from __future__ import annotations

import pytest

from state_store.models import TicketStatus, TransitionRequest
from state_store.store import TicketStore


@pytest.fixture
def store(tmp_path):
    return TicketStore(persist_dir=tmp_path)


@pytest.fixture
def ticket_in_benchmark(store):
    """Create a ticket and advance it to executing_benchmark."""
    from state_store.models import CreateTicketRequest

    ticket = store.create_ticket(
        CreateTicketRequest(summary="test", description="test")
    )
    tid = ticket.id
    for status in [
        "triage_pending",
        "awaiting_hardware",
        "awaiting_provision",
        "executing_benchmark",
    ]:
        store.transition_ticket(tid, TransitionRequest(status=status))
    return store.get_ticket(tid)


def test_tuning_contract_conflict_reports_expected_and_stored_revisions():
    from agents.provisioning.host_state import contract_field
    from state_store.models import TuningContractConflict, apply_tuning_updates

    host = "10.0.0.1"
    key = contract_field(host)
    contract = {
        "version": 2,
        "complete": True,
        "host": host,
        "interfaces": {"eno1": {"elements": {"qdisc": "fq"}}},
    }
    current = apply_tuning_updates({}, {key: contract}, {key: 0}, {})
    with pytest.raises(TuningContractConflict) as excinfo:
        apply_tuning_updates(current, {key: contract}, {key: 2}, {})
    message = str(excinfo.value)
    assert "expected 2" in message
    assert "stored 1" in message


@pytest.mark.asyncio
async def test_fields_api_reports_tuning_contract_conflict_revisions(tmp_path):
    from uuid import UUID

    import httpx
    from fastapi import Depends, FastAPI

    from agents.provisioning.host_state import contract_field
    from state_store.api.router import api_router
    from state_store.auth import make_auth_dependency
    from tests.test_kernel_change_approval import _claimed_store

    store, ticket, session, claim = _claimed_store(tmp_path)
    host = "10.0.0.1"
    key = contract_field(host)
    contract = {
        "version": 2,
        "complete": True,
        "host": host,
        "interfaces": {"eno1": {"elements": {"qdisc": "fq"}}},
    }
    store.update_fields(
        ticket.id,
        {key: contract},
        expected_contract_versions={key: 0},
        session_id=UUID(session),
        epoch=1,
        claim_id=claim,
    )
    app = FastAPI()
    app.state.store = store
    app.state.multi_user = False
    app.include_router(
        api_router,
        dependencies=[Depends(make_auth_dependency("token", multi_user=False))],
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.patch(
            f"/api/v1/tickets/{ticket.id}/fields",
            json={"fields": {key: contract}, "expected_contract_versions": {key: 0}},
            headers={
                "Authorization": "Bearer token",
                "X-Agentic-Perf-Orchestrator-Session": session,
                "X-Agentic-Perf-Orchestrator-Epoch": "1",
                "X-Agentic-Perf-Claim-Id": claim,
            },
        )
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["field"] == key
    assert detail["current"]["revision"] == 1
    assert "expected 0" in detail["message"]
    assert "stored 1" in detail["message"]


class TestDoubleRequestClarification:
    def test_preparing_platform_can_return_to_resource_reconciliation(self, store):
        from state_store.models import CreateTicketRequest

        ticket = store.create_ticket(
            CreateTicketRequest(summary="test", description="test")
        )
        for status in (
            "triage_pending",
            "awaiting_hardware",
            "preparing_platform",
            "awaiting_customer_guidance",
            "preparing_platform",
            "awaiting_hardware",
        ):
            store.transition_ticket(ticket.id, TransitionRequest(status=status))

        assert store.get_ticket(ticket.id).status == TicketStatus.AWAITING_HARDWARE

    def test_single_pause_and_resume(self, store, ticket_in_benchmark):
        """Normal case: pause once, resume back to executing_benchmark."""
        tid = ticket_in_benchmark.id
        store.transition_ticket(
            tid, TransitionRequest(status="awaiting_customer_guidance")
        )
        t = store.get_ticket(tid)
        assert t.status == TicketStatus.AWAITING_CUSTOMER_GUIDANCE
        assert t.previous_status == TicketStatus.EXECUTING_BENCHMARK

        store.transition_ticket(tid, TransitionRequest(status="executing_benchmark"))
        t = store.get_ticket(tid)
        assert t.status == TicketStatus.EXECUTING_BENCHMARK
        assert t.previous_status is None

    def test_double_pause_preserves_original_status(self, store, ticket_in_benchmark):
        """Double request_clarification must not clobber previous_status."""
        tid = ticket_in_benchmark.id

        store.transition_ticket(
            tid, TransitionRequest(status="awaiting_customer_guidance")
        )
        t = store.get_ticket(tid)
        assert t.previous_status == TicketStatus.EXECUTING_BENCHMARK

        store.transition_ticket(
            tid, TransitionRequest(status="awaiting_customer_guidance")
        )
        t = store.get_ticket(tid)
        assert t.status == TicketStatus.AWAITING_CUSTOMER_GUIDANCE
        assert t.previous_status == TicketStatus.EXECUTING_BENCHMARK

        store.transition_ticket(tid, TransitionRequest(status="executing_benchmark"))
        t = store.get_ticket(tid)
        assert t.status == TicketStatus.EXECUTING_BENCHMARK

    def test_triple_pause_preserves_original_status(self, store, ticket_in_benchmark):
        """Even three consecutive pauses preserve the original status."""
        tid = ticket_in_benchmark.id

        store.transition_ticket(
            tid, TransitionRequest(status="awaiting_customer_guidance")
        )
        store.transition_ticket(
            tid, TransitionRequest(status="awaiting_customer_guidance")
        )
        store.transition_ticket(
            tid, TransitionRequest(status="awaiting_customer_guidance")
        )
        t = store.get_ticket(tid)
        assert t.previous_status == TicketStatus.EXECUTING_BENCHMARK

        store.transition_ticket(tid, TransitionRequest(status="executing_benchmark"))
        t = store.get_ticket(tid)
        assert t.status == TicketStatus.EXECUTING_BENCHMARK

    def test_abort_from_double_pause(self, store, ticket_in_benchmark):
        """Abort (awaiting_teardown) works even after double pause."""
        tid = ticket_in_benchmark.id

        store.transition_ticket(
            tid, TransitionRequest(status="awaiting_customer_guidance")
        )
        store.transition_ticket(
            tid, TransitionRequest(status="awaiting_customer_guidance")
        )

        store.transition_ticket(tid, TransitionRequest(status="awaiting_teardown"))
        t = store.get_ticket(tid)
        assert t.status == TicketStatus.AWAITING_TEARDOWN


class TestHarnessInstallProvenance:
    """#1382: server-owned install provenance authorizes teardown removal."""

    def test_record_and_merge(self, store, tmp_path):
        from state_store.models import CreateTicketRequest

        ticket = store.create_ticket(CreateTicketRequest(summary="s", description="d"))
        store.record_harness_installs(
            ticket.id,
            [{"host": "10.0.0.1", "harness": "uperf", "install_path": ""}],
        )
        # Re-recording (idempotent re-run of provisioning) merges per host.
        store.record_harness_installs(
            ticket.id,
            [
                {"host": "10.0.0.1", "harness": "uperf"},
                {"host": "10.0.0.2", "harness": "uperf"},
            ],
        )
        fields = store.get_ticket(ticket.id).custom_fields
        provenance = fields["harness_install_provenance"]
        assert sorted(provenance) == ["10.0.0.1", "10.0.0.2"]
        assert provenance["10.0.0.1"]["installed_by_ticket"] == ticket.id
        assert provenance["10.0.0.1"]["harness"] == "uperf"

        restarted = TicketStore(persist_dir=tmp_path)
        assert (
            restarted.get_ticket(ticket.id).custom_fields["harness_install_provenance"][
                "10.0.0.2"
            ]["installed_by_ticket"]
            == ticket.id
        )

    def test_generic_fields_patch_cannot_write_provenance(self, store):
        from state_store.models import CreateTicketRequest

        ticket = store.create_ticket(CreateTicketRequest(summary="s", description="d"))
        with pytest.raises(ValueError, match="harness install provenance"):
            store.update_fields(ticket.id, {"harness_install_provenance": {"h": "x"}})

    def test_records_require_host_and_harness(self, store):
        from state_store.models import CreateTicketRequest

        ticket = store.create_ticket(CreateTicketRequest(summary="s", description="d"))
        with pytest.raises(ValueError, match="host and harness"):
            store.record_harness_installs(ticket.id, [{"host": "", "harness": "x"}])

    def test_invalid_record_leaves_custom_fields_unchanged(self, store):
        from state_store.models import CreateTicketRequest

        ticket = store.create_ticket(CreateTicketRequest(summary="s", description="d"))
        # Seed provenance so a partial write would be observable: the valid
        # record in the failing batch must not be applied, and the seed must
        # survive untouched.
        store.record_harness_installs(
            ticket.id, [{"host": "10.0.0.9", "harness": "uperf"}]
        )
        seeded_ticket = store.get_ticket(ticket.id)
        fields_before = seeded_ticket.model_copy(deep=True).custom_fields
        seeded = fields_before["harness_install_provenance"]
        assert "10.0.0.9" in seeded

        with pytest.raises(ValueError, match="host and harness"):
            store.record_harness_installs(
                ticket.id,
                [
                    {"host": "10.0.0.1", "harness": "uperf"},
                    {"host": "", "harness": "uperf"},
                ],
            )

        after = store.get_ticket(ticket.id).custom_fields
        assert after == fields_before
        assert "10.0.0.1" not in after["harness_install_provenance"]
        assert "10.0.0.9" in after["harness_install_provenance"]


def test_harness_installs_api_service_only_and_records(tmp_path):
    """#1386-adjacent API surface: the provenance endpoint is service-only."""
    from fastapi.testclient import TestClient

    from state_store.auth import make_auth_dependency
    from state_store.identity import UserStore
    from state_store.main import create_app, mount_routers
    from state_store.models import CreateTicketRequest
    from state_store.store import TicketStore

    application = create_app(initialize_immediately=True)
    application.state.store = TicketStore(persist_dir=tmp_path)
    token = application.state.api_token

    users = UserStore(persist_path=tmp_path / "users.json")
    _, user_token = users.create_user("alice")
    application.state.multi_user = True
    application.state.user_store = users
    auth = make_auth_dependency(
        token, multi_user=True, user_store=users, token_ttl_days=0
    )
    application.state.auth_dependency = auth
    application.router.routes.clear()
    mount_routers(application, auth)

    client = TestClient(application)
    store = application.state.store
    ticket = store.create_ticket(CreateTicketRequest(summary="s", description="d"))
    path = f"/api/v1/tickets/{ticket.id}/harness-installs"

    unauthenticated = client.post(path, json={"records": []})
    assert unauthenticated.status_code == 401

    # A user principal must be rejected: harness provenance is
    # service-owned.
    forbidden = client.post(
        path,
        json={"records": [{"host": "10.0.0.1", "harness": "uperf"}]},
        headers={"Authorization": f"Bearer {user_token}"},
    )
    assert forbidden.status_code == 403

    ok = client.post(
        path,
        json={"records": [{"host": "10.0.0.1", "harness": "uperf"}]},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["recorded_hosts"] == ["10.0.0.1"]
    assert (
        store.get_ticket(ticket.id).custom_fields["harness_install_provenance"][
            "10.0.0.1"
        ]["harness"]
        == "uperf"
    )


def test_direct_tuning_lease_store_cas_and_recovery(tmp_path, monkeypatch) -> None:
    from uuid import UUID, uuid4

    from state_store import models
    from state_store.models import TUNING_LEASE, CreateTicketRequest
    from tests.test_kernel_change_approval import _claimed_store

    store, ticket, session, claim = _claimed_store(tmp_path)
    auth = {"session_id": UUID(session), "epoch": 1, "claim_id": claim}
    owner, other = str(uuid4()), str(uuid4())

    def update(action, lease_id=owner, **options):
        return store.update_fields(
            ticket.id,
            {TUNING_LEASE: {"action": action, "id": lease_id, **options}},
            **auth,
        ).custom_fields[TUNING_LEASE]

    with pytest.raises(ValueError):
        CreateTicketRequest(
            summary="s", description="d", custom_fields={TUNING_LEASE: {}}
        )
    with pytest.raises(ValueError, match="active provisioning claim"):
        store.update_fields(
            ticket.id, {TUNING_LEASE: {"action": "acquire", "id": owner}}
        )
    with pytest.raises(ValueError, match="separate operation"):
        store.update_fields(
            ticket.id,
            {TUNING_LEASE: {"action": "acquire", "id": owner}, "unrelated": True},
            **auth,
        )
    for mixed in (
        {"append_evidence": {"event": {}}},
        {"expected_contract_versions": {"nic": 0}},
    ):
        with pytest.raises(ValueError, match="separate operation"):
            store.update_fields(
                ticket.id,
                {TUNING_LEASE: {"action": "acquire", "id": owner}},
                **auth,
                **mixed,
            )
    with pytest.raises(ValueError, match="lease ID"):
        store.update_fields(ticket.id, {TUNING_LEASE: None}, **auth)
    with pytest.raises(ValueError):
        update("acquire", "malformed")
    idle = update("acquire")
    with pytest.raises(ValueError, match="holds the lease"):
        update("acquire", other)
    with pytest.raises(ValueError, match="changed"):
        update("begin", other)
    for action in ("end", []):
        with pytest.raises(ValueError, match="transition"):
            update(action)
    monkeypatch.setattr(models, "time", lambda: idle["expires_at"])
    with pytest.raises(ValueError, match="changed"):
        update("begin")
    update("acquire", other)
    writing = update("begin", other)
    assert writing == {"id": other, "state": "writing"}
    # Reopen the persisted ticket as after a service restart.
    store = TicketStore(persist_dir=tmp_path)
    assert store.get_ticket(ticket.id).custom_fields[TUNING_LEASE] == writing
    for action in ("release", "begin"):
        with pytest.raises(ValueError, match="transition"):
            update(action, other)
    with pytest.raises(ValueError, match="reason"):
        update("recover", other, reason="   ")
    with pytest.raises(ValueError, match="changed"):
        update("recover", reason="confirmed stopped")
    assert update("recover", other, reason="confirmed stopped") is None


@pytest.mark.parametrize("key", ["tuning_contract", "tuning_contract:10.0.0.1"])
def test_direct_tuning_acquire_rechecks_contract(key: str) -> None:
    from uuid import uuid4

    from state_store.models import TUNING_LEASE, apply_tuning_updates

    with pytest.raises(ValueError, match="use tune_hosts"):
        apply_tuning_updates(
            {key: {}}, {TUNING_LEASE: {"id": str(uuid4()), "action": "acquire"}}, {}, {}
        )


def test_direct_lease_requires_service_and_current_claim(tmp_path) -> None:
    from uuid import uuid4

    from fastapi import Depends, FastAPI
    from fastapi.testclient import TestClient

    from state_store.api.router import api_router
    from state_store.auth import make_auth_dependency
    from state_store.identity import UserStore
    from state_store.models import TUNING_LEASE
    from tests.test_kernel_change_approval import _claimed_store

    store, ticket, session, claim = _claimed_store(tmp_path)
    identities = UserStore(tmp_path / "users.json")
    _, user_token = identities.create_user("operator", is_admin=True)
    app = FastAPI()
    app.state.store = store
    app.include_router(
        api_router,
        dependencies=[
            Depends(
                make_auth_dependency("service", multi_user=True, user_store=identities)
            )
        ],
    )
    claim_headers = {
        "X-Agentic-Perf-Orchestrator-Session": session,
        "X-Agentic-Perf-Orchestrator-Epoch": "1",
        "X-Agentic-Perf-Claim-Id": claim,
    }
    lease_id = str(uuid4())
    with TestClient(app) as client:
        for action in ("acquire", "begin", "recover"):
            payload = {
                "fields": {
                    TUNING_LEASE: {
                        "id": lease_id,
                        "action": action,
                        "reason": "worker stopped",
                    }
                }
            }
            path = f"/api/v1/tickets/{ticket.id}/fields"
            service = {**claim_headers, "Authorization": "Bearer service"}
            assert (
                client.patch(
                    path,
                    json=payload,
                    headers={**service, "Authorization": f"Bearer {user_token}"},
                ).status_code
                == 403
            )
            assert (
                client.patch(
                    path,
                    json=payload,
                    headers={**service, "X-Agentic-Perf-Claim-Id": str(uuid4())},
                ).status_code
                == 409
            )
            assert client.patch(path, json=payload, headers=service).status_code == 200
