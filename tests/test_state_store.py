"""Tests for state store transition logic.

Covers: double request_clarification, previous_status preservation.
"""

from __future__ import annotations

import pytest

from state_store.models import TicketStatus, TransitionRequest
from state_store.store import TicketStore


@pytest.fixture
def store(tmp_path):
    from state_store.audit import AuditLog

    return TicketStore(
        persist_dir=tmp_path, audit_log=AuditLog(tmp_path / "audit.jsonl")
    )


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


def test_launch_fence_binds_and_protects_key_policy(store: TicketStore) -> None:
    from providers.directives import ssh_key_policy_fingerprint
    from providers.host_identity import host_bindings_fingerprint
    from state_store.models import CreateTicketRequest
    from state_store.store import HostBindingsChangedError

    ticket = store.create_ticket(
        CreateTicketRequest(
            summary="key fence",
            description="test",
            custom_fields={"directives": {"ssh_key_management": "allow"}},
        )
    )
    bindings = {"H1": {"host": "controller.example", "roles": ["controller"]}}
    store.update_host_bindings(
        ticket.id,
        bindings,
        {},
        source="ticket_allocation",
        actor="service",
    )
    with pytest.raises(HostBindingsChangedError, match="SSH key policy"):
        store.claim_host_bindings_launch_fence(
            ticket.id,
            launch_id="launch-key",
            validation_id="val-key",
            expected_fingerprint=host_bindings_fingerprint(bindings),
            expected_directives_fingerprint=ssh_key_policy_fingerprint(
                {"directives": {"ssh_key_management": "no_changes"}}
            ),
        )

    current = store.get_ticket(ticket.id)
    store.claim_host_bindings_launch_fence(
        ticket.id,
        launch_id="launch-key",
        validation_id="val-key",
        expected_fingerprint=host_bindings_fingerprint(bindings),
        expected_directives_fingerprint=ssh_key_policy_fingerprint(
            current.custom_fields
        ),
    )
    with pytest.raises(ValueError, match="cannot be narrowed"):
        store.update_fields(
            ticket.id, {"directives": {"ssh_key_management": "no_changes"}}
        )
    assert store.get_ticket(ticket.id).custom_fields["directives"] == {
        "ssh_key_management": "allow"
    }


def test_generic_directive_replacement_cannot_relax_key_policy(
    store: TicketStore,
) -> None:
    from state_store.models import CreateTicketRequest

    restricted = {"ssh_key_management": "no_changes"}
    ticket = store.create_ticket(
        CreateTicketRequest(
            summary="key policy",
            description="test",
            custom_fields={"directives": restricted},
        )
    )
    for replacement in ({"ssh_key_management": "allow"}, {}, None, [], "allow"):
        with pytest.raises(ValueError):
            store.update_fields(ticket.id, {"directives": replacement})
        assert store.get_ticket(ticket.id).custom_fields["directives"] == restricted
    retained = {**restricted, "release": "fixture"}
    assert (
        store.update_fields(ticket.id, {"directives": retained}).custom_fields[
            "directives"
        ]
        == retained
    )


@pytest.mark.parametrize("malformed", [[], "allow", 7])
def test_create_ticket_rejects_malformed_directives(
    store: TicketStore, malformed: object
) -> None:
    """The store boundary rejects non-object directives (webhook path)."""
    from state_store.models import CreateTicketRequest

    with pytest.raises(ValueError, match="directives must be a JSON object or null"):
        store.create_ticket(
            CreateTicketRequest(
                summary="malformed directives",
                description="test",
                custom_fields={"directives": malformed},
            )
        )


def test_create_ticket_stores_explicit_null_directives_as_absence(
    store: TicketStore,
) -> None:
    from providers.directives import restricts_ssh_keys
    from state_store.models import CreateTicketRequest

    ticket = store.create_ticket(
        CreateTicketRequest(
            summary="null directives",
            description="test",
            custom_fields={"directives": None},
        )
    )
    assert "directives" not in ticket.custom_fields
    assert not restricts_ssh_keys(ticket.custom_fields)


def test_launch_fence_claim_requires_directives_fingerprint(
    store: TicketStore,
) -> None:
    from providers.host_identity import host_bindings_fingerprint
    from state_store.models import CreateTicketRequest

    ticket = store.create_ticket(
        CreateTicketRequest(summary="fingerprint required", description="test")
    )
    bindings = {"H1": {"host": "controller.example", "roles": ["controller"]}}
    store.update_host_bindings(
        ticket.id, bindings, {}, source="ticket_allocation", actor="service"
    )
    with pytest.raises(ValueError, match="SSH key policy fingerprint"):
        store.claim_host_bindings_launch_fence(
            ticket.id,
            launch_id="launch-no-fingerprint",
            validation_id="val-no-fingerprint",
            expected_fingerprint=host_bindings_fingerprint(bindings),
        )
    assert "host_bindings_launch_fence" not in store.get_ticket(ticket.id).custom_fields


def test_null_directives_cannot_drop_package_restriction(store: TicketStore) -> None:
    from state_store.models import CreateTicketRequest

    restricted = {"package_mutation": {"controller": "read_only"}}
    ticket = store.create_ticket(
        CreateTicketRequest(
            summary="package policy",
            description="test",
            custom_fields={"directives": restricted},
        )
    )
    with pytest.raises(ValueError, match="package_mutation"):
        store.update_fields(ticket.id, {"directives": None})
    assert store.get_ticket(ticket.id).custom_fields["directives"] == restricted


def test_legacy_null_directives_do_not_break_kernel_policy_reads() -> None:
    from state_store.models import Ticket
    from state_store.store import _kernel_reboot_policy

    legacy = Ticket(id="PERF-LEGACY", summary="legacy", description="test")
    legacy.custom_fields["directives"] = None

    assert _kernel_reboot_policy(legacy) == "always"


def test_non_crucible_launch_fence_refuses_narrowing_patch(
    store: TicketStore,
) -> None:
    """A held non-Crucible launch fence blocks a narrowing ssh_key PATCH."""
    from providers.directives import ssh_key_policy_fingerprint
    from providers.host_identity import host_bindings_fingerprint
    from state_store.models import CreateTicketRequest

    initial = {
        "harness": "ioscale",
        "ssh_key_management": "allow",
    }
    ticket = store.create_ticket(
        CreateTicketRequest(
            summary="non-crucible fence",
            description="test",
            custom_fields={"directives": initial},
        )
    )
    bindings = {"H1": {"host": "controller.example", "roles": ["controller"]}}
    store.update_host_bindings(
        ticket.id, bindings, {}, source="ticket_allocation", actor="service"
    )
    store.claim_host_bindings_launch_fence(
        ticket.id,
        launch_id="launch-ioscale",
        claim_token="owner",
        validation_id="ioscale-run",
        expected_fingerprint=host_bindings_fingerprint(bindings),
        expected_directives_fingerprint=ssh_key_policy_fingerprint(
            {"directives": initial}
        ),
    )

    with pytest.raises(ValueError, match="cannot be narrowed"):
        store.update_fields(
            ticket.id,
            {
                "directives": {
                    "harness": "ioscale",
                    "ssh_key_management": "no_changes",
                }
            },
        )
    fenced = store.get_ticket(ticket.id)
    assert fenced.custom_fields["directives"] == initial
    assert (
        fenced.custom_fields["host_bindings_launch_fence"]["launch_id"]
        == "launch-ioscale"
    )

    store.release_host_bindings_launch_fence(
        ticket.id, launch_id="launch-ioscale", claim_token="owner"
    )


def test_fenced_narrowing_patch_returns_409(tmp_path):
    """A narrowing PATCH under a held fence is a conflict, not a schema error."""
    from fastapi.testclient import TestClient

    from providers.directives import ssh_key_policy_fingerprint
    from providers.host_identity import host_bindings_fingerprint
    from state_store.auth import make_auth_dependency
    from state_store.identity import UserStore
    from state_store.main import create_app, mount_routers
    from state_store.models import CreateTicketRequest
    from state_store.store import TicketStore

    application = create_app(initialize_immediately=True)
    application.state.store = TicketStore(persist_dir=tmp_path)
    token = application.state.api_token
    users = UserStore(persist_path=tmp_path / "users.json")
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
    initial = {"harness": "ioscale", "ssh_key_management": "allow"}
    ticket = store.create_ticket(
        CreateTicketRequest(
            summary="fenced narrowing",
            description="test",
            custom_fields={"directives": initial},
        )
    )
    bindings = {"H1": {"host": "controller.example", "roles": ["controller"]}}
    store.update_host_bindings(
        ticket.id, bindings, {}, source="ticket_allocation", actor="service"
    )
    store.claim_host_bindings_launch_fence(
        ticket.id,
        launch_id="launch-narrow",
        validation_id="run-narrow",
        expected_fingerprint=host_bindings_fingerprint(bindings),
        expected_directives_fingerprint=ssh_key_policy_fingerprint(
            {"directives": initial}
        ),
    )

    response = client.patch(
        f"/api/v1/tickets/{ticket.id}/fields",
        json={
            "fields": {
                "directives": {
                    "harness": "ioscale",
                    "ssh_key_management": "no_changes",
                }
            }
        },
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 409, response.text
    assert "cannot be narrowed" in response.json()["detail"]


def test_active_fence_rejects_concurrent_claims_and_allows_attempt_retry(
    store: TicketStore,
) -> None:
    """Only the owning claim sequence may confirm; a concurrent one is 409."""
    from providers.directives import ssh_key_policy_fingerprint
    from providers.host_identity import host_bindings_fingerprint
    from state_store.models import CreateTicketRequest
    from state_store.store import HostBindingsChangedError

    ticket = store.create_ticket(
        CreateTicketRequest(summary="concurrent fence", description="test")
    )
    bindings = {"H1": {"host": "controller.example", "roles": ["controller"]}}
    store.update_host_bindings(
        ticket.id, bindings, {}, source="ticket_allocation", actor="service"
    )
    fingerprint = host_bindings_fingerprint(bindings)
    directives_fingerprint = ssh_key_policy_fingerprint(
        store.get_ticket(ticket.id).custom_fields
    )

    def claim(token: str | None):
        return store.claim_host_bindings_launch_fence(
            ticket.id,
            launch_id="launch-identical",
            validation_id="val-identical",
            claim_token=token,
            expected_fingerprint=fingerprint,
            expected_directives_fingerprint=directives_fingerprint,
        )

    import hashlib

    claim("attempt-a")
    # The same claim sequence may confirm its committed claim after a lost
    # response; anything else must fail closed while the fence is active.
    claim("attempt-a")
    with pytest.raises(HostBindingsChangedError, match="currently fences"):
        claim("attempt-b")
    with pytest.raises(HostBindingsChangedError, match="reconcile"):
        claim(None)
    assert (
        store.get_ticket(ticket.id).custom_fields["host_bindings_launch_fence"][
            "claim_token_digest"
        ]
        == hashlib.sha256(b"attempt-a").hexdigest()
    )

    # Release while a second launch is active, then a new attempt may claim.
    store.release_host_bindings_launch_fence(
        ticket.id, launch_id="launch-identical", claim_token="attempt-a"
    )
    claim("attempt-c")
    with pytest.raises(HostBindingsChangedError):
        claim("attempt-d")


def test_owner_release_requires_audit(store, monkeypatch):
    from providers.directives import ssh_key_policy_fingerprint
    from providers.host_identity import host_bindings_fingerprint
    from state_store.models import CreateTicketRequest
    from state_store.trace_store import TraceStoreWriteError

    ticket = store.create_ticket(
        CreateTicketRequest(summary="owner release", description="audit unavailable")
    )
    store.claim_host_bindings_launch_fence(
        ticket.id,
        launch_id="launch",
        validation_id="val",
        claim_token="owner",
        expected_fingerprint=host_bindings_fingerprint({}),
        expected_directives_fingerprint=ssh_key_policy_fingerprint({}),
    )
    monkeypatch.setattr(store, "_audit", None)
    with pytest.raises(TraceStoreWriteError):
        store.release_host_bindings_launch_fence(
            ticket.id, launch_id="launch", claim_token="owner"
        )
    assert (
        store.get_ticket(ticket.id).custom_fields["host_bindings_launch_fence"][
            "launch_id"
        ]
        == "launch"
    )
