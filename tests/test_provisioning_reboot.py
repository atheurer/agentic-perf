"""Tests for reboot_hosts_and_verify and verify_kernel_state.

Covers the serial reboot flow, every per-host outcome, the recovery table
(probe first, never a blind second reboot), approval consumption, strict
host coverage, checkpoint persistence and the pause on failure.  No test
needs a running state store.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from tests.conftest import make_provisioning_handlers
from tests.fake_rhel import FakeFleetSSH, FakeKernelStore, FakeRHELHost
from tests.test_provisioning_kernel_tools import KERNEL_A, KERNEL_B, kernel_step_ticket

HOSTS = ["10.0.0.1", "10.0.0.2"]


@pytest.fixture
def two_hosts_ready():
    """Two hosts with KERNEL_B installed and set as default."""
    return {
        ip: FakeRHELHost(
            f"host{i}",
            running=KERNEL_A,
            installed=[KERNEL_A, KERNEL_B],
            default=f"/boot/vmlinuz-{KERNEL_B}",
        )
        for i, ip in enumerate(HOSTS, start=1)
    }


@pytest.fixture
def fleet_ssh(two_hosts_ready):
    return FakeFleetSSH(two_hosts_ready)


@pytest.fixture
def handlers(fleet_ssh):
    return make_provisioning_handlers(fleet_ssh)


@pytest.fixture(autouse=True)
def fake_store():
    FakeKernelStore.reset(kernel_step_ticket())

    async def _active(**kwargs):
        return {"status": "ok", "ticket": FakeKernelStore.ticket}

    with (
        patch("agents.provisioning.kernel.AuditedAsyncHTTPClient", FakeKernelStore),
        patch(
            "agents.server_utils.assert_ticket_active", AsyncMock(side_effect=_active)
        ),
        patch("agents.server_utils.tool_progress", AsyncMock()),
        patch("asyncio.sleep", new_callable=AsyncMock),
    ):
        yield FakeKernelStore


@pytest.fixture
def approval(fake_store):
    """An approved kernel_change approval whose intent only requires a reboot."""
    from agents.provisioning.kernel import new_intent
    from providers.rhel_kernel import KernelSpec

    intent = new_intent("PERF-TEST", 2, HOSTS, KernelSpec(KERNEL_B), ["reboot"], {})
    fake_store.seed_intent(intent)
    return fake_store.seed_approval(intent)


@pytest.fixture
def approval_if_needed(fake_store):
    from agents.provisioning.kernel import new_intent
    from providers.rhel_kernel import KernelSpec

    fake_store.custom_fields()["directives"] = {"kernel_reboot_policy": "if_needed"}
    intent = new_intent(
        "PERF-TEST",
        2,
        HOSTS,
        KernelSpec(KERNEL_B),
        ["reboot"],
        {},
        reboot_policy="if_needed",
    )
    fake_store.seed_intent(intent)
    return fake_store.seed_approval(intent)


def reboot_calls(fleet_ssh, host=None):
    return [
        c
        for c in fleet_ssh.calls
        if "systemctl reboot" in c["command"] and (host is None or c["host"] == host)
    ]


def checkpoints(fake_store):
    """Every persisted kernel_transitions record for step 2, in order."""
    return [
        p["fields"]["kernel_transitions"]["2"]
        for p in fake_store.patches
        if "kernel_transitions" in p.get("fields", {})
    ]


async def run_reboot(handlers, approval_id, **overrides):
    kwargs = dict(
        hosts=HOSTS,
        expected_kernel=KERNEL_B,
        approval_request_id=approval_id,
        reconnect_timeout_seconds=300,
        poll_interval_seconds=1,
        reason="test: reboot for kernel change",
    )
    kwargs.update(overrides)
    return await handlers["reboot_hosts_and_verify"](**kwargs)


# ---------------------------------------------------------------------------
# Serial success and the ordinary outcomes
# ---------------------------------------------------------------------------


class TestRebootSuccess:
    @pytest.mark.asyncio
    async def test_two_host_serial_success(self, handlers, fleet_ssh, approval):
        result = await run_reboot(handlers, approval)
        assert result["status"] == "verified"
        for host in HOSTS:
            assert result["hosts"][host]["state"] == "verified"
            assert result["hosts"][host]["rebooted"] is True
        assert len(reboot_calls(fleet_ssh)) == 2
        order = [c["host"] for c in reboot_calls(fleet_ssh)]
        assert order == HOSTS

    @pytest.mark.asyncio
    async def test_second_host_rebooted_only_after_first_verified(
        self, handlers, fleet_ssh, approval
    ):
        await run_reboot(handlers, approval)
        idx = {
            c["host"]: i
            for i, c in enumerate(fleet_ssh.calls)
            if "systemctl reboot" in c["command"]
        }
        # A probe of host1 that observed the new kernel happens before host2's reboot.
        probes_after_h1 = [
            i
            for i, c in enumerate(fleet_ssh.calls)
            if c["host"] == "10.0.0.1"
            and "@@boot_id" in c["command"]
            and i > idx["10.0.0.1"]
        ]
        assert probes_after_h1 and max(probes_after_h1) < idx["10.0.0.2"]

    @pytest.mark.asyncio
    async def test_ssh_disconnect_then_reconnect(
        self, handlers, two_hosts_ready, approval
    ):
        two_hosts_ready["10.0.0.1"].reconnect_after_polls = 5
        result = await run_reboot(handlers, approval)
        assert result["hosts"]["10.0.0.1"]["state"] == "verified"
        assert result["hosts"]["10.0.0.1"]["went_down"] is True

    @pytest.mark.asyncio
    async def test_checkpoint_rebooting_written_before_reboot_command(
        self, handlers, fleet_ssh, fake_store, approval
    ):
        calls_at_patch: list[int] = []
        original_post = FakeKernelStore.post

        async def _recording_post(self, url, *args, **kwargs):
            if str(url).endswith("/kernel-control"):
                calls_at_patch.append(len(reboot_calls(fleet_ssh)))
            return await original_post(self, url, *args, **kwargs)

        with patch.object(FakeKernelStore, "post", _recording_post):
            await run_reboot(handlers, approval)
        records = checkpoints(fake_store)
        first_rebooting = next(
            i
            for i, r in enumerate(records)
            if r["hosts"].get("10.0.0.1", {}).get("state") == "rebooting"
        )
        rebooting_record = records[first_rebooting]["hosts"]["10.0.0.1"]
        assert rebooting_record["pre_boot_id"]
        # The checkpoint PATCH that wrote "rebooting" happened before any reboot command.
        transition_patch_indexes = [
            i
            for i, p in enumerate(fake_store.patches)
            if "kernel_transitions" in p.get("fields", {})
        ]
        assert calls_at_patch[transition_patch_indexes[first_rebooting]] == 0

    @pytest.mark.asyncio
    async def test_verified_checkpoint_persisted(self, handlers, fake_store, approval):
        await run_reboot(handlers, approval)
        final = checkpoints(fake_store)[-1]
        assert final["state"] == "verified"
        assert final["kernel"] == KERNEL_B
        assert set(final["hosts"]) == set(HOSTS)
        assert all(h["state"] == "verified" for h in final["hosts"].values())
        assert all(h["post_boot_id"] for h in final["hosts"].values())
        assert final["record_version"] >= 4


class TestRebootFailures:
    @pytest.mark.asyncio
    async def test_never_returns_pauses_ticket(
        self, handlers, two_hosts_ready, fake_store, approval
    ):
        two_hosts_ready["10.0.0.1"].behavior = "never_returns"
        result = await run_reboot(handlers, approval, reconnect_timeout_seconds=3)
        assert result["status"] == "paused"
        assert result["reason_code"] == "reconnect_timeout"
        assert result["stopped_at"] == "10.0.0.1"
        assert result["hosts"]["10.0.0.1"]["state"] == "reconnect_timeout"
        assert result["hosts"]["10.0.0.2"]["state"] == "not_attempted"
        assert "submit_provisioning_result" in result["instruction"]
        assert fake_store.transitions[-1]["status"] == "awaiting_customer_guidance"
        assert checkpoints(fake_store)[-1]["state"] == "failed"

    @pytest.mark.asyncio
    async def test_fallback_boot(self, handlers, two_hosts_ready, approval):
        two_hosts_ready["10.0.0.1"].behavior = "fallback"
        result = await run_reboot(handlers, approval)
        assert result["status"] == "paused"
        assert result["hosts"]["10.0.0.1"]["state"] == "fallback_boot"

    @pytest.mark.asyncio
    async def test_wrong_kernel(self, handlers, two_hosts_ready, approval):
        two_hosts_ready["10.0.0.1"].behavior = "wrong_kernel:6.0.0-1.el9.x86_64"
        result = await run_reboot(handlers, approval)
        assert result["hosts"]["10.0.0.1"]["state"] == "kernel_mismatch"
        assert result["hosts"]["10.0.0.1"]["observed_kernel"] == "6.0.0-1.el9.x86_64"

    @pytest.mark.asyncio
    async def test_ignores_reboot(self, handlers, two_hosts_ready, approval):
        two_hosts_ready["10.0.0.1"].behavior = "ignores_reboot"
        result = await run_reboot(handlers, approval, reconnect_timeout_seconds=3)
        assert result["status"] == "paused"
        # With mocked sleep the grace window may not elapse inside the budget.
        assert result["hosts"]["10.0.0.1"]["state"] in (
            "reboot_not_observed",
            "reconnect_timeout",
        )

    @pytest.mark.asyncio
    async def test_reboot_command_timeout_is_treated_as_sent(
        self, handlers, two_hosts_ready, fleet_ssh, approval
    ):
        """An SSH timeout on the nohup'd reboot means the reboot may well be
        queued: poll for it instead of declaring the host indeterminate."""
        for host in two_hosts_ready.values():
            host.reboot_behavior = "timeout"
        result = await run_reboot(handlers, approval)
        assert result["status"] == "verified"
        assert "timed out" in result["hosts"]["10.0.0.1"]["note"]
        assert len(reboot_calls(fleet_ssh)) == 2

    @pytest.mark.asyncio
    async def test_earlier_failure_preserves_later_hosts_prior_record(
        self, handlers, two_hosts_ready, fake_store, approval
    ):
        """Host 1 fails; host 2 was verified in an earlier invocation.  Its
        record must survive (verified -> not_attempted is illegal and would
        have crashed before the pause)."""
        two_hosts_ready["10.0.0.1"].behavior = "never_returns"
        h2 = two_hosts_ready["10.0.0.2"]
        h2.running = KERNEL_B
        seed_transition(
            fake_store,
            {"10.0.0.2": host_record("10.0.0.2", "verified", post_boot_id=h2.boot_id)},
        )
        result = await run_reboot(handlers, approval, reconnect_timeout_seconds=3)
        assert result["status"] == "paused"
        assert result["hosts"]["10.0.0.2"]["state"] == "verified"
        assert result["hosts"]["10.0.0.2"]["recovery"] == "untouched"
        final = checkpoints(fake_store)[-1]
        assert final["hosts"]["10.0.0.2"]["state"] == "verified"
        assert fake_store.transitions[-1]["status"] == "awaiting_customer_guidance"

    @pytest.mark.asyncio
    async def test_cancellation_mid_reboot_checkpoints_indeterminate(
        self, handlers, two_hosts_ready, fake_store, approval
    ):
        two_hosts_ready["10.0.0.1"].behavior = "cancel_after_reboot"
        with pytest.raises(asyncio.CancelledError):
            await run_reboot(handlers, approval)
        last = checkpoints(fake_store)[-1]
        assert last["hosts"]["10.0.0.1"]["state"] == "indeterminate"
        assert last["hosts"]["10.0.0.1"]["pre_boot_id"]


class TestPrecheckAndPolicy:
    @pytest.mark.asyncio
    async def test_precheck_wrong_default(
        self, handlers, two_hosts_ready, fleet_ssh, approval
    ):
        two_hosts_ready["10.0.0.1"].default = f"/boot/vmlinuz-{KERNEL_A}"
        result = await run_reboot(handlers, approval)
        assert result["hosts"]["10.0.0.1"]["state"] == "precheck_failed"
        assert reboot_calls(fleet_ssh) == []

    @pytest.mark.asyncio
    async def test_if_needed_skips_when_running(
        self, handlers, two_hosts_ready, fleet_ssh, approval_if_needed
    ):
        for host in two_hosts_ready.values():
            host.running = KERNEL_B
        result = await run_reboot(
            handlers, approval_if_needed, reboot_policy="if_needed"
        )
        assert result["status"] == "verified"
        assert all(not h["rebooted"] for h in result["hosts"].values())
        assert reboot_calls(fleet_ssh) == []

    @pytest.mark.asyncio
    async def test_always_reboots_even_if_running(
        self, handlers, two_hosts_ready, fleet_ssh, approval
    ):
        for host in two_hosts_ready.values():
            host.running = KERNEL_B
        result = await run_reboot(handlers, approval, reboot_policy="always")
        assert result["status"] == "verified"
        assert len(reboot_calls(fleet_ssh)) == 2

    @pytest.mark.asyncio
    async def test_parallel_strategy_rejected(self, handlers, approval):
        result = await run_reboot(handlers, approval, strategy="parallel")
        assert result["status"] == "rejected"
        assert result["reason_code"] == "strategy_unsupported"

    @pytest.mark.asyncio
    async def test_invalid_policy_rejected(self, handlers, approval):
        result = await run_reboot(handlers, approval, reboot_policy="sometimes")
        assert result["reason_code"] == "invalid_reboot_policy"


# ---------------------------------------------------------------------------
# Strict host identity
# ---------------------------------------------------------------------------


class TestHostIdentity:
    @pytest.mark.asyncio
    async def test_subset_rejected(self, handlers, fleet_ssh, approval):
        result = await run_reboot(handlers, approval, hosts=["10.0.0.1"])
        assert result["status"] == "rejected"
        assert result["reason_code"] == "host_set_mismatch"
        assert result["missing"] == ["10.0.0.2"]
        assert reboot_calls(fleet_ssh) == []

    @pytest.mark.asyncio
    async def test_controller_in_list_rejected(self, handlers, fleet_ssh, approval):
        result = await run_reboot(handlers, approval, hosts=HOSTS + ["10.0.0.100"])
        assert result["status"] == "rejected"
        assert result["refused"]["10.0.0.100"]["reason"] == "harness_controller"
        assert reboot_calls(fleet_ssh) == []

    @pytest.mark.asyncio
    async def test_unassigned_host_rejected(self, handlers, fleet_ssh, approval):
        result = await run_reboot(handlers, approval, hosts=HOSTS + ["10.7.7.7"])
        assert result["status"] == "rejected"
        assert result["refused"]["10.7.7.7"]["reason"] == "host_not_assigned"

    @pytest.mark.asyncio
    async def test_duplicate_hosts_deduped(self, handlers, fleet_ssh, approval):
        result = await run_reboot(handlers, approval, hosts=HOSTS + ["10.0.0.1"])
        assert result["status"] == "verified"
        assert len(reboot_calls(fleet_ssh, "10.0.0.1")) == 1

    @pytest.mark.asyncio
    async def test_wrong_kernel_rejected(self, handlers, approval):
        result = await run_reboot(handlers, approval, expected_kernel=KERNEL_A)
        assert result["status"] == "rejected"
        assert result["reason_code"].startswith("kernel_mismatch")

    @pytest.mark.asyncio
    async def test_intent_host_set_must_match(self, handlers, fake_store, fleet_ssh):
        from agents.provisioning.kernel import new_intent
        from providers.rhel_kernel import KernelSpec

        intent = new_intent(
            "PERF-TEST", 2, ["10.0.0.1"], KernelSpec(KERNEL_B), ["reboot"], {}
        )
        fake_store.seed_intent(intent)
        approval_id = fake_store.seed_approval(intent)
        result = await run_reboot(handlers, approval_id)
        assert result["status"] == "rejected"
        assert result["reason_code"] == "approved_targets_changed"
        assert reboot_calls(fleet_ssh) == []


# ---------------------------------------------------------------------------
# Approval
# ---------------------------------------------------------------------------


class TestApproval:
    @pytest.mark.asyncio
    async def test_consumed_exactly_once(self, handlers, fake_store, approval):
        result = await run_reboot(handlers, approval)
        assert result["status"] == "verified"
        assert len(fake_store.consumes) == 1
        assert fake_store.approvals[approval]["consumed_at"] is not None
        intent_id = fake_store.approvals[approval]["validation_id"]
        assert fake_store.intent(intent_id)["progress"]["reboot"] == "done"

    @pytest.mark.asyncio
    async def test_missing_approval_rejected_before_any_reboot(
        self, handlers, fleet_ssh
    ):
        result = await run_reboot(handlers, "")
        assert result["status"] == "rejected"
        assert result["reason_code"] == "approval_required"
        assert reboot_calls(fleet_ssh) == []

    @pytest.mark.asyncio
    async def test_already_consumed_by_install_is_still_authorized(
        self, handlers, fake_store, fleet_ssh
    ):
        from agents.provisioning.kernel import new_intent
        from providers.rhel_kernel import KernelSpec

        intent = new_intent(
            "PERF-TEST", 2, HOSTS, KernelSpec(KERNEL_B), ["install", "reboot"], {}
        )
        intent["progress"] = {"install": "done", "reboot": "pending"}
        fake_store.seed_intent(intent)
        approval_id = fake_store.seed_approval(intent, consumed=True)
        result = await run_reboot(handlers, approval_id)
        assert result["status"] == "verified"
        assert len(fake_store.consumes) == 1
        assert fake_store.consumes[0]["kernel_action"] == "reboot"
        assert len(reboot_calls(fleet_ssh)) == 2

    @pytest.mark.asyncio
    async def test_reboot_before_install_done_is_out_of_order(
        self, handlers, fake_store, fleet_ssh
    ):
        from agents.provisioning.kernel import new_intent
        from providers.rhel_kernel import KernelSpec

        intent = new_intent(
            "PERF-TEST", 2, HOSTS, KernelSpec(KERNEL_B), ["install", "reboot"], {}
        )
        fake_store.seed_intent(intent)
        approval_id = fake_store.seed_approval(intent)
        result = await run_reboot(handlers, approval_id)
        assert result["reason_code"] == "action_out_of_order"
        assert reboot_calls(fleet_ssh) == []

    @pytest.mark.asyncio
    async def test_pending_approval_rejected(self, handlers, fake_store, fleet_ssh):
        from agents.provisioning.kernel import new_intent
        from providers.rhel_kernel import KernelSpec

        intent = new_intent("PERF-TEST", 2, HOSTS, KernelSpec(KERNEL_B), ["reboot"], {})
        fake_store.seed_intent(intent)
        approval_id = fake_store.seed_approval(intent, status="pending")
        result = await run_reboot(handlers, approval_id)
        assert result["reason_code"] == "approval_not_approved"
        assert reboot_calls(fleet_ssh) == []


# ---------------------------------------------------------------------------
# Recovery table — probe first, never a blind second reboot
# ---------------------------------------------------------------------------


def seed_transition(fake_store, host_records, *, kernel=KERNEL_B):
    from providers.rhel_kernel import transition_state

    transition = {
        "kernel": kernel,
        "kernel_spec": {"release": kernel, "package": "kernel"},
        "reboot_policy": fake_store.custom_fields()
        .get("directives", {})
        .get("kernel_reboot_policy", "always"),
        "addresses": {host: host for host in HOSTS},
        "package": "kernel",
        "requested_hosts": HOSTS,
        "strategy": "serial",
        "state": transition_state(host_records, HOSTS),
        "hosts": host_records,
        "record_version": 3,
    }
    intents = (
        fake_store.custom_fields().get("kernel_change_intents", {}).get("records", {})
    )
    matching = [intent for intent in intents.values() if intent.get("step_id") == 2]
    if matching:
        transition["intent_id"] = matching[-1]["intent_id"]
        transition["approval_request_id"] = matching[-1].get("approval_request_id")
    fake_store.custom_fields()["kernel_transitions"] = {"2": transition}


def host_record(host, state, **extra):
    record = {
        "host": host,
        "state": state,
        "rebooted": state in ("rebooting", "reconnecting", "verified"),
        "pre_boot_id": "previous-boot" if state == "verified" else None,
        "post_boot_id": None,
        "reboot_issued": state
        in (
            "verified",
            "rebooting",
            "reconnecting",
            "indeterminate",
            "reconnect_timeout",
            "reboot_not_observed",
        ),
        "reboot_pending": state
        in (
            "rebooting",
            "reconnecting",
            "indeterminate",
            "reconnect_timeout",
            "reboot_not_observed",
        ),
        "pre_kernel": KERNEL_A,
        "observed_kernel": None,
        "default_entry": f"/boot/vmlinuz-{KERNEL_B}",
        "went_down": False,
        "attempts": 1,
        "started_at": "2026-01-01T00:00:00Z",
        "finished_at": None,
        "error": None,
    }
    record.update(extra)
    return record


class TestRecovery:
    @pytest.mark.asyncio
    async def test_started_reboot_without_checkpoint_is_not_replayed(
        self, handlers, fleet_ssh, fake_store, approval
    ):
        intent = next(
            iter(
                fake_store.custom_fields()["kernel_change_intents"]["records"].values()
            )
        )
        intent["progress"]["reboot"] = "started"

        result = await run_reboot(handlers, approval)

        assert result["status"] == "rejected"
        assert result["reason_code"] == "reboot_checkpoint_unavailable"
        assert "human host-owner intervention is required" in result["error"]
        assert reboot_calls(fleet_ssh) == []
        assert not any("@@boot_id" in call["command"] for call in fleet_ssh.calls)

    @pytest.mark.asyncio
    async def test_started_reboot_rejects_checkpoint_for_different_intent(
        self, handlers, fleet_ssh, fake_store, approval
    ):
        intent = next(
            iter(
                fake_store.custom_fields()["kernel_change_intents"]["records"].values()
            )
        )
        intent["progress"]["reboot"] = "started"
        seed_transition(
            fake_store,
            {
                host: host_record(
                    host, "reconnect_timeout", pre_boot_id="previous-boot"
                )
                for host in HOSTS
            },
        )
        fake_store.custom_fields()["kernel_transitions"]["2"]["intent_id"] = (
            "kci-different-intent"
        )

        result = await run_reboot(handlers, approval)

        assert result["status"] == "rejected"
        assert result["reason_code"] == "reboot_intent_binding_mismatch"
        assert "different intent" in result["error"]
        assert reboot_calls(fleet_ssh) == []
        assert not any("@@boot_id" in call["command"] for call in fleet_ssh.calls)

    @pytest.mark.asyncio
    async def test_crash_after_reboot_reconciles_without_second_reboot(
        self, handlers, two_hosts_ready, fleet_ssh, fake_store
    ):
        """Checkpoint says rebooting; the host already came back on kernel B."""
        h1 = two_hosts_ready["10.0.0.1"]
        old_boot_id = h1.boot_id
        h1.running = KERNEL_B
        h1.boot_id = "new-boot-id-after-crash"
        seed_transition(
            fake_store,
            {"10.0.0.1": host_record("10.0.0.1", "rebooting", pre_boot_id=old_boot_id)},
        )
        result = await run_reboot(handlers, "")  # no approval: host 2 still needs one
        # host 2 needs a real reboot and there is no approval → rejected before anything.
        assert result["status"] == "rejected"
        assert result["reason_code"] == "approval_required"
        assert reboot_calls(fleet_ssh) == []

    @pytest.mark.asyncio
    async def test_recovery_only_invocation_needs_no_approval(
        self, handlers, two_hosts_ready, fleet_ssh, fake_store
    ):
        """Both hosts already rebooted during a crashed invocation."""
        records = {}
        for ip, host in two_hosts_ready.items():
            old = host.boot_id
            host.running = KERNEL_B
            host.boot_id = f"new-{ip}"
            records[ip] = host_record(
                ip, "reconnecting", pre_boot_id=old, went_down=True
            )
        seed_transition(fake_store, records)
        result = await run_reboot(handlers, "")
        assert result["status"] == "verified", result
        assert all(h["reconciled"] is True for h in result["hosts"].values())
        assert reboot_calls(fleet_ssh) == []
        assert fake_store.consumes == []
        final = checkpoints(fake_store)[-1]
        assert final["state"] == "verified"

    @pytest.mark.asyncio
    async def test_already_verified_host_is_skipped(
        self, handlers, two_hosts_ready, fleet_ssh, fake_store, approval
    ):
        h1 = two_hosts_ready["10.0.0.1"]
        h1.running = KERNEL_B
        seed_transition(
            fake_store,
            {
                "10.0.0.1": host_record(
                    "10.0.0.1",
                    "verified",
                    post_boot_id=h1.boot_id,
                    observed_kernel=KERNEL_B,
                )
            },
        )
        result = await run_reboot(handlers, approval)
        assert result["status"] == "verified"
        assert result["hosts"]["10.0.0.1"]["state"] == "already_verified"
        assert reboot_calls(fleet_ssh, "10.0.0.1") == []
        assert len(reboot_calls(fleet_ssh, "10.0.0.2")) == 1

    @pytest.mark.asyncio
    async def test_stale_post_boot_id_reboots_again_under_always(
        self, handlers, two_hosts_ready, fleet_ssh, fake_store, approval
    ):
        h1 = two_hosts_ready["10.0.0.1"]
        h1.running = KERNEL_B
        seed_transition(
            fake_store,
            {
                "10.0.0.1": host_record(
                    "10.0.0.1",
                    "verified",
                    post_boot_id="stale",
                    observed_kernel=KERNEL_B,
                )
            },
        )
        result = await run_reboot(handlers, approval, reboot_policy="always")
        assert result["status"] == "verified"
        assert len(reboot_calls(fleet_ssh, "10.0.0.1")) == 1
        assert "boot_drift" in result["hosts"]["10.0.0.1"]["note"]

    @pytest.mark.asyncio
    async def test_stale_post_boot_id_refreshes_under_if_needed(
        self, handlers, two_hosts_ready, fleet_ssh, fake_store, approval_if_needed
    ):
        for host in two_hosts_ready.values():
            host.running = KERNEL_B
        seed_transition(
            fake_store,
            {
                ip: host_record(
                    ip, "verified", post_boot_id="stale", observed_kernel=KERNEL_B
                )
                for ip in HOSTS
            },
        )
        result = await run_reboot(
            handlers, approval_if_needed, reboot_policy="if_needed"
        )
        assert result["status"] == "verified"
        assert reboot_calls(fleet_ssh) == []
        assert (
            result["hosts"]["10.0.0.1"]["post_boot_id"]
            == two_hosts_ready["10.0.0.1"].boot_id
        )

    @pytest.mark.asyncio
    async def test_in_flight_reboot_is_not_resent(
        self, handlers, two_hosts_ready, fleet_ssh, fake_store, approval
    ):
        """Checkpoint says rebooting, host still on the old boot: wait, don't resend."""
        h1 = two_hosts_ready["10.0.0.1"]
        h1.behavior = "ignores_reboot"
        seed_transition(
            fake_store,
            {"10.0.0.1": host_record("10.0.0.1", "rebooting", pre_boot_id=h1.boot_id)},
        )
        result = await run_reboot(handlers, approval, reconnect_timeout_seconds=3)
        assert reboot_calls(fleet_ssh, "10.0.0.1") == []
        assert result["hosts"]["10.0.0.1"]["state"] in (
            "reboot_not_observed",
            "reconnect_timeout",
        )
        assert result["hosts"]["10.0.0.1"]["recovery"] == "in_flight"

    @pytest.mark.asyncio
    async def test_reconnecting_and_unreachable_continues_then_times_out(
        self, handlers, two_hosts_ready, fleet_ssh, fake_store, approval
    ):
        h1 = two_hosts_ready["10.0.0.1"]
        h1.behavior = "unreachable"
        seed_transition(
            fake_store,
            {
                "10.0.0.1": host_record(
                    "10.0.0.1", "reconnecting", pre_boot_id="old", went_down=True
                )
            },
        )
        result = await run_reboot(handlers, approval, reconnect_timeout_seconds=3)
        assert result["hosts"]["10.0.0.1"]["state"] == "reconnect_timeout"
        assert result["hosts"]["10.0.0.1"]["recovery"] == "continue_reconnect"
        assert reboot_calls(fleet_ssh) == []

    @pytest.mark.asyncio
    async def test_indeterminate_prior_on_old_boot_is_not_resent(
        self, handlers, two_hosts_ready, fleet_ssh, fake_store, approval
    ):
        """A timed-out reboot was recorded indeterminate; the host still shows
        the old boot_id.  The command may be queued, so never resend it."""
        h1 = two_hosts_ready["10.0.0.1"]
        h1.behavior = "ignores_reboot"
        seed_transition(
            fake_store,
            {
                "10.0.0.1": host_record(
                    "10.0.0.1", "indeterminate", pre_boot_id=h1.boot_id
                )
            },
        )
        result = await run_reboot(handlers, approval, reconnect_timeout_seconds=3)
        assert reboot_calls(fleet_ssh, "10.0.0.1") == []
        assert result["hosts"]["10.0.0.1"]["recovery"] == "in_flight"

    @pytest.mark.asyncio
    async def test_indeterminate_prior_with_fallback_kernel(
        self, handlers, two_hosts_ready, fleet_ssh, fake_store, approval
    ):
        h1 = two_hosts_ready["10.0.0.1"]
        h1.running = KERNEL_A  # came back on the previous kernel
        h1.boot_id = "after"
        seed_transition(
            fake_store,
            {
                "10.0.0.1": host_record(
                    "10.0.0.1",
                    "indeterminate",
                    pre_boot_id="before",
                    pre_kernel=KERNEL_A,
                )
            },
        )
        result = await run_reboot(handlers, approval)
        assert result["hosts"]["10.0.0.1"]["state"] == "fallback_boot"
        assert reboot_calls(fleet_ssh) == []

    @pytest.mark.asyncio
    async def test_verified_prior_but_wrong_kernel_now_reboots(
        self, handlers, two_hosts_ready, fleet_ssh, fake_store, approval
    ):
        h1 = two_hosts_ready["10.0.0.1"]
        seed_transition(
            fake_store,
            {
                "10.0.0.1": host_record(
                    "10.0.0.1",
                    "verified",
                    post_boot_id=h1.boot_id,
                    observed_kernel=KERNEL_B,
                )
            },
        )
        # Live host runs kernel A again.
        result = await run_reboot(handlers, approval)
        assert result["status"] == "verified"
        assert len(reboot_calls(fleet_ssh, "10.0.0.1")) == 1

    @pytest.mark.asyncio
    async def test_completed_checkpoint_for_other_spec_can_restart_with_new_approval(
        self, handlers, fleet_ssh, fake_store, approval
    ):
        seed_transition(
            fake_store,
            {ip: host_record(ip, "verified", post_boot_id="x") for ip in HOSTS},
            kernel=KERNEL_A,
        )
        fake_store.custom_fields()["kernel_transitions"]["2"]["tuning_required"] = True
        result = await run_reboot(handlers, approval)
        assert result["status"] == "verified", result
        assert len(reboot_calls(fleet_ssh)) == 2
        final = fake_store.custom_fields()["kernel_transitions"]["2"]
        assert final["kernel"] == KERNEL_B
        assert final["record_version"] > 3
        assert final["tuning_required"] is True
        assert result["tuning_gate_blocked"]


# ---------------------------------------------------------------------------
# verify_kernel_state
# ---------------------------------------------------------------------------


class TestVerifyKernelState:
    @pytest.fixture(autouse=True)
    def current_kernel_is_sufficient(self, fake_store):
        fake_store.custom_fields()["directives"] = {"kernel_reboot_policy": "if_needed"}

    @pytest.mark.asyncio
    async def test_reconciles_checkpoint_when_running_expected(
        self, handlers, two_hosts_ready, fake_store
    ):
        for host in two_hosts_ready.values():
            host.running = KERNEL_B
        seed_transition(
            fake_store,
            {
                ip: host_record(
                    ip,
                    "reconnect_timeout",
                    pre_boot_id="old",
                    dispatch_boot_id="33333333-3333-3333-3333-333333333333",
                )
                for ip in HOSTS
            },
        )
        result = await handlers["verify_kernel_state"](
            hosts=HOSTS, expected_kernel=KERNEL_B
        )
        assert result["results"]["10.0.0.1"]["state"] == "verified"
        assert result["results"]["10.0.0.1"]["reconciled"] is True
        assert result["transition_state"] == "verified"
        final = checkpoints(fake_store)[-1]
        assert all(
            final["hosts"][h]["dispatch_boot_id"] == two_hosts_ready[h].boot_id
            for h in HOSTS
        )
        assert final["state"] == "verified"
        assert final["hosts"]["10.0.0.1"]["reconciled"] is True
        assert (
            final["hosts"]["10.0.0.1"]["post_boot_id"]
            == two_hosts_ready["10.0.0.1"].boot_id
        )

    @pytest.mark.asyncio
    async def test_reboot_reconciliation_resolves_started_reservation(
        self, handlers, two_hosts_ready, fake_store
    ):
        from agents.provisioning.kernel import (
            new_intent,
            unresolved_kernel_step_operation,
        )
        from providers.rhel_kernel import KernelSpec

        for host in two_hosts_ready.values():
            host.running = KERNEL_B
        intent = new_intent(
            "PERF-TEST",
            2,
            HOSTS,
            KernelSpec(KERNEL_B),
            ["reboot"],
            {},
            {host: host for host in HOSTS},
            reboot_policy="if_needed",
        )
        intent["progress"]["reboot"] = "started"
        fake_store.seed_intent(intent)
        seed_transition(
            fake_store,
            {
                host: host_record(
                    host,
                    "reconnect_timeout",
                    pre_boot_id="previous-boot",
                )
                for host in HOSTS
            },
        )
        transition = fake_store.custom_fields()["kernel_transitions"]["2"]
        transition["intent_id"] = intent["intent_id"]

        result = await handlers["verify_kernel_state"](
            hosts=HOSTS, expected_kernel=KERNEL_B
        )

        assert result["transition_state"] == "verified"
        assert (
            unresolved_kernel_step_operation(fake_store.ticket, 2, hosts=HOSTS) is None
        )

    @pytest.mark.asyncio
    async def test_install_indeterminate_refuses_verification_probe(
        self, handlers, fleet_ssh, fake_store
    ):
        from agents.provisioning.kernel import new_intent
        from providers.rhel_kernel import KernelSpec

        intent = new_intent(
            "PERF-TEST",
            2,
            HOSTS,
            KernelSpec(KERNEL_B),
            ["install"],
            {},
        )
        intent["progress"]["install"] = "indeterminate"
        fake_store.seed_intent(intent)

        result = await handlers["verify_kernel_state"](
            hosts=HOSTS, expected_kernel=KERNEL_B
        )

        assert result["status"] == "indeterminate"
        assert result["reason_code"] == "kernel_action_requires_reconciliation"
        assert "automated resumption is currently unavailable" in result["error"]
        assert not fleet_ssh.calls
        assert checkpoints(fake_store) == []

    @pytest.mark.asyncio
    async def test_started_reboot_without_checkpoint_requires_human_reconciliation(
        self, handlers, fleet_ssh, fake_store
    ):
        from agents.provisioning.kernel import new_intent
        from providers.rhel_kernel import KernelSpec

        intent = new_intent(
            "PERF-TEST",
            2,
            HOSTS,
            KernelSpec(KERNEL_B),
            ["reboot"],
            {},
            {host: host for host in HOSTS},
        )
        intent["progress"]["reboot"] = "started"
        fake_store.seed_intent(intent)

        result = await handlers["verify_kernel_state"](
            hosts=HOSTS, expected_kernel=KERNEL_B
        )

        assert result["status"] == "indeterminate"
        assert result["reason_code"] == "reboot_checkpoint_unavailable"
        assert "human host-owner intervention is required" in result["error"]
        assert not fleet_ssh.calls
        assert checkpoints(fake_store) == []

    @pytest.mark.asyncio
    async def test_started_reboot_rejects_checkpoint_for_another_intent(
        self, handlers, fleet_ssh, fake_store
    ):
        from agents.provisioning.kernel import new_intent
        from providers.rhel_kernel import KernelSpec

        intent = new_intent(
            "PERF-TEST",
            2,
            HOSTS,
            KernelSpec(KERNEL_B),
            ["reboot"],
            {},
            {host: host for host in HOSTS},
        )
        intent["progress"]["reboot"] = "started"
        fake_store.seed_intent(intent)
        seed_transition(
            fake_store,
            {
                host: host_record(
                    host, "reconnect_timeout", pre_boot_id="previous-boot"
                )
                for host in HOSTS
            },
        )
        fake_store.custom_fields()["kernel_transitions"]["2"]["intent_id"] = (
            "kci-different-intent"
        )

        result = await handlers["verify_kernel_state"](
            hosts=HOSTS, expected_kernel=KERNEL_B
        )

        assert result["status"] == "rejected"
        assert result["reason_code"] == "reboot_intent_binding_mismatch"
        assert "different intent" in result["error"]
        assert not fleet_ssh.calls
        assert checkpoints(fake_store) == []

    @pytest.mark.asyncio
    async def test_reconciliation_refuses_address_drift_before_probe(
        self, handlers, fleet_ssh, fake_store, monkeypatch
    ):
        import agents.provisioning.kernel as kernel

        seed_transition(
            fake_store,
            {
                host: host_record(
                    host, "reconnect_timeout", pre_boot_id="previous-boot"
                )
                for host in HOSTS
            },
        )
        monkeypatch.setattr(
            kernel,
            "canonicalize_targets",
            lambda requested, _ticket, **_kwargs: (
                sorted(requested),
                {},
                {host: host for host in requested},
                {"10.0.0.1": "10.0.0.99", "10.0.0.2": "10.0.0.2"},
            ),
        )

        result = await handlers["verify_kernel_state"](
            hosts=HOSTS, expected_kernel=KERNEL_B
        )

        assert result["status"] == "rejected"
        assert result["reason_code"] == "transition_target_binding_changed"
        assert not fleet_ssh.calls
        assert checkpoints(fake_store) == []

    @pytest.mark.asyncio
    async def test_mismatch_when_running_other(self, handlers, fake_store):
        result = await handlers["verify_kernel_state"](
            hosts=HOSTS, expected_kernel=KERNEL_B
        )
        assert result["results"]["10.0.0.1"]["state"] == "kernel_mismatch"
        assert result["results"]["10.0.0.1"]["running"] == KERNEL_A
        assert result["transition_state"] != "verified"

    @pytest.mark.asyncio
    async def test_subset_is_rejected_so_stale_records_cannot_hide(
        self, handlers, two_hosts_ready, fake_store, fleet_ssh
    ):
        """Reconciling only some hosts could leave an old verified record for
        an unprobed host behind the gate; the tool requires full coverage."""
        two_hosts_ready["10.0.0.1"].running = KERNEL_B
        seed_transition(
            fake_store,
            {
                "10.0.0.1": host_record("10.0.0.1", "kernel_mismatch"),
                "10.0.0.2": host_record("10.0.0.2", "verified", post_boot_id="stale"),
            },
        )
        result = await handlers["verify_kernel_state"](
            hosts=["10.0.0.1"], expected_kernel=KERNEL_B
        )
        assert result["status"] == "rejected"
        assert result["reason_code"] == "host_set_mismatch"
        assert result["missing"] == ["10.0.0.2"]
        assert not any("@@boot_id" in c["command"] for c in fleet_ssh.calls)
        assert checkpoints(fake_store) == []

    @pytest.mark.asyncio
    async def test_never_reboots_and_needs_no_approval(
        self, handlers, fleet_ssh, fake_store
    ):
        await handlers["verify_kernel_state"](hosts=HOSTS, expected_kernel=KERNEL_B)
        assert reboot_calls(fleet_ssh) == []
        assert fake_store.consumes == []

    @pytest.mark.asyncio
    async def test_unassigned_host_refused(self, handlers, fleet_ssh):
        result = await handlers["verify_kernel_state"](
            hosts=HOSTS + ["10.5.5.5"], expected_kernel=KERNEL_B
        )
        assert result["status"] == "rejected"
        assert result["refused"]["10.5.5.5"]["reason"] == "host_not_assigned"
        assert not any(c["host"] == "10.5.5.5" for c in fleet_ssh.calls)

    @pytest.mark.asyncio
    async def test_reconciles_every_host_and_supersedes_failed_records(
        self, handlers, two_hosts_ready, fake_store
    ):
        for host in two_hosts_ready.values():
            host.running = KERNEL_B
        seed_transition(
            fake_store,
            {
                "10.0.0.1": host_record("10.0.0.1", "kernel_mismatch"),
                "10.0.0.2": host_record("10.0.0.2", "verified", post_boot_id="stale"),
            },
        )
        result = await handlers["verify_kernel_state"](
            hosts=HOSTS, expected_kernel=KERNEL_B
        )
        assert result["transition_state"] == "verified"
        final = checkpoints(fake_store)[-1]
        assert (
            final["hosts"]["10.0.0.2"]["post_boot_id"]
            == two_hosts_ready["10.0.0.2"].boot_id
        )


# ---------------------------------------------------------------------------
# Checkpoint writer and state table
# ---------------------------------------------------------------------------


class TestCheckpointWriter:
    @pytest.mark.asyncio
    async def test_delayed_checkpoint_writer_cannot_overwrite_newer_failure(
        self, fake_store
    ):
        import copy

        from agents.provisioning.kernel import new_transition, write_transition
        from providers.rhel_kernel import KernelSpec

        transition = new_transition(
            2, KernelSpec(KERNEL_B), HOSTS, intent_id=None, approval_request_id=None
        )
        await write_transition("PERF-TEST", 2, transition)
        delayed_success = copy.deepcopy(transition)
        transition["state"] = "indeterminate"
        await write_transition("PERF-TEST", 2, transition)
        delayed_success["state"] = "verified"
        with pytest.raises(RuntimeError, match="409"):
            await write_transition("PERF-TEST", 2, delayed_success)
        assert (
            fake_store.custom_fields()["kernel_transitions"]["2"]["state"]
            == "indeterminate"
        )

    @pytest.mark.asyncio
    async def test_each_successful_cas_updates_callers_version(self, fake_store):
        from agents.provisioning.kernel import new_transition, write_transition
        from providers.rhel_kernel import KernelSpec

        transition = new_transition(
            2, KernelSpec(KERNEL_B), HOSTS, intent_id=None, approval_request_id=None
        )
        await write_transition("PERF-TEST", 2, transition)
        await write_transition("PERF-TEST", 2, transition)
        versions = [r["record_version"] for r in checkpoints(fake_store)]
        assert versions == [1, 2]
        assert transition["record_version"] == 2

    @pytest.mark.asyncio
    async def test_conflict_retry_recomputes_state_from_merged_hosts(
        self, fake_store, monkeypatch
    ):
        import copy

        import agents.provisioning.kernel as kernel
        from agents.provisioning.kernel import new_transition, write_transition
        from providers.rhel_kernel import KernelSpec

        transition = new_transition(
            2, KernelSpec(KERNEL_B), HOSTS, intent_id=None, approval_request_id=None
        )
        transition["hosts"] = {
            HOSTS[0]: {"host": HOSTS[0], "state": "verified"},
        }
        transition["state"] = "verified"

        stored = copy.deepcopy(transition)
        stored["hosts"][HOSTS[1]] = {"host": HOSTS[1], "state": "pending"}
        stored["record_version"] = 1

        async def fake_read(*args, **kwargs):
            return copy.deepcopy(stored)

        calls = 0

        async def fake_write(
            client, ticket_id, kind, record_id, record, expected_version
        ):
            nonlocal calls
            calls += 1
            if calls == 1:

                class Response:
                    status_code = 409

                class Conflict(Exception):
                    response = Response()

                raise Conflict("version conflict")
            return {**record, "record_version": expected_version + 1}

        monkeypatch.setattr(kernel, "_read_transition_record", fake_read)
        monkeypatch.setattr(kernel, "_write_kernel_record", fake_write)
        await write_transition("PERF-TEST", 2, transition)

        assert calls == 2
        assert transition["state"] == "in_progress"
        assert transition["hosts"][HOSTS[1]]["state"] == "pending"

    @pytest.mark.parametrize("authoritative", [True, False])
    async def test_conflict_retry_keeps_concurrent_evidence_records(
        self, monkeypatch, authoritative
    ):
        import copy

        import agents.provisioning.kernel as kernel
        from agents.provisioning.kernel import new_transition, write_transition
        from providers.rhel_kernel import KernelSpec

        transition = new_transition(
            2, KernelSpec(KERNEL_B), HOSTS, intent_id=None, approval_request_id=None
        )
        transition["reboot_intents"] = [
            {"id": f"{HOSTS[0]}:t1", "host": HOSTS[0], "at": "2026-01-01T00:00:00Z"}
        ]
        transition["tuning_verifications"] = [
            {
                "host": HOSTS[0],
                "at": "2026-01-01T00:05:00Z",
                "ok": True,
                "contract_hash": "c1",
            }
        ]

        # Another writer appended its own host's records after our read.
        stored = copy.deepcopy(transition)
        stored["reboot_intents"].append(
            {"id": f"{HOSTS[1]}:t2", "host": HOSTS[1], "at": "2026-01-01T00:01:00Z"}
        )
        stored["tuning_verifications"].append(
            {
                "host": HOSTS[1],
                "at": "2026-01-01T00:06:00Z",
                "ok": True,
                "contract_hash": "c1",
            }
        )
        stored.update(
            record_version=1,
            tuning_required=True,
            strategy="concurrent",
            state="concurrent",
        )
        transition["strategy"] = "stale"

        async def fake_read(*args, **kwargs):
            return copy.deepcopy(stored)

        calls = 0

        async def fake_write(
            client, ticket_id, kind, record_id, record, expected_version
        ):
            nonlocal calls
            calls += 1
            if calls == 1:

                class Response:
                    status_code = 409

                class Conflict(Exception):
                    response = Response()

                raise Conflict("version conflict")
            return {**record, "record_version": expected_version + 1}

        monkeypatch.setattr(kernel, "_read_transition_record", fake_read)
        monkeypatch.setattr(kernel, "_write_kernel_record", fake_write)
        await write_transition(
            "PERF-TEST", 2, transition, authoritative_hosts=authoritative
        )
        assert transition["tuning_required"]
        if not authoritative:
            assert transition["strategy"] == transition["state"] == "concurrent"

        assert [item["id"] for item in transition["reboot_intents"]] == [
            f"{HOSTS[0]}:t1",
            f"{HOSTS[1]}:t2",
        ]
        assert {item["host"] for item in transition["tuning_verifications"]} == set(
            HOSTS
        )

    def test_state_table_covers_thirteen_states(self):
        from providers.rhel_kernel import (
            HOST_STATE_TRANSITIONS,
            HOST_STATES,
            TERMINAL_STATES,
            validate_host_transition,
        )

        assert len(HOST_STATES) == 13
        assert TERMINAL_STATES < HOST_STATES
        for source, targets in HOST_STATE_TRANSITIONS.items():
            assert source in HOST_STATES
            assert targets <= HOST_STATES
        validate_host_transition("pending", "rebooting")
        validate_host_transition("verified", "verified")
        with pytest.raises(ValueError, match="illegal"):
            validate_host_transition("verified", "rebooting")
        with pytest.raises(ValueError, match="unknown"):
            validate_host_transition("pending", "exploded")

    def test_recovery_decisions_are_closed_set(self):
        from providers.rhel_kernel import (
            RECOVERY_DECISIONS,
            KernelSpec,
            ProbeResult,
            recover_host,
        )

        spec = KernelSpec(KERNEL_B)
        probe = ProbeResult(boot_id="b2", kernel=KERNEL_B, default_entry=spec.vmlinuz)
        cases = [
            (None, probe, True, "always"),
            ({"state": "verified", "post_boot_id": "b2"}, probe, True, "always"),
            ({"state": "verified", "post_boot_id": "b1"}, probe, True, "if_needed"),
            ({"state": "rebooting", "pre_boot_id": "b1"}, probe, True, "always"),
            ({"state": "rebooting", "pre_boot_id": "b2"}, probe, True, "always"),
            ({"state": "reconnecting", "pre_boot_id": "b1"}, None, False, "always"),
            (
                {"state": "rebooting", "pre_boot_id": "b1", "pre_kernel": KERNEL_B},
                probe,
                True,
                "always",
            ),
            ({"state": "precheck_failed"}, probe, True, "always"),
        ]
        for prior, p, reachable, policy in cases:
            decision, _ = recover_host(prior, p, reachable, spec, policy)
            assert decision in RECOVERY_DECISIONS


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_hosts", [HOSTS[:1], HOSTS])
@pytest.mark.parametrize("failure", ["unreachable", "unparsable"])
async def test_reconciliation_invalidates_durable_success_and_recovers(
    handlers, two_hosts_ready, fake_store, fleet_ssh, failed_hosts, failure
):
    fake_store.custom_fields()["directives"] = {"kernel_reboot_policy": "if_needed"}
    from agents.provisioning.kernel import verification_from_transition
    from providers.ssh import SSHResult

    for host in two_hosts_ready.values():
        host.running = KERNEL_B
    await handlers["verify_kernel_state"](hosts=HOSTS, expected_kernel=KERNEL_B)
    assert verification_from_transition(fake_store.ticket, 2)[0]
    original_run = fleet_ssh.run

    async def failed_probe(host, command, **kwargs):
        if host in failed_hosts and "@@boot_id" in command:
            return SSHResult(
                stdout="garbled" if failure == "unparsable" else "",
                stderr="",
                exit_code=0 if failure == "unparsable" else 255,
            )
        return await original_run(host, command, **kwargs)

    with patch.object(fleet_ssh, "run", failed_probe):
        result = await handlers["verify_kernel_state"](
            hosts=HOSTS, expected_kernel=KERNEL_B
        )
    assert result["transition_state"] != "verified"
    durable = fake_store.custom_fields()["kernel_transitions"]["2"]
    assert durable["state"] != "verified"
    for host in failed_hosts:
        assert durable["hosts"][host]["state"] == "indeterminate"
        assert durable["hosts"][host]["post_boot_id"] is None
        assert durable["hosts"][host]["observed_kernel"] is None
    assert not verification_from_transition(fake_store.ticket, 2)[0]
    import copy

    from orchestrator.handoff import check_handoff
    from tests.test_provisioning_kernel_agent import (
        COMPLETE,
        _make_agent,
        _submit_call,
    )

    agent = _make_agent()
    agent._get_ticket = AsyncMock(return_value=fake_store.ticket)
    assert await agent._validate_submit_call("PERF-TEST", _submit_call(COMPLETE))
    handoff_ticket = copy.deepcopy(fake_store.ticket)
    fields = handoff_ticket["custom_fields"]
    fields.update(
        provisioning_complete=True,
        hosts_provisioned=HOSTS,
        provisioning_verification={"status": "verified", "details": "old success"},
    )
    fields["execution_plan"]["steps"].append(
        {"id": 3, "agent_type": "benchmark", "params": {}}
    )
    fields["execution_plan"]["current_step"] = 3
    handoff_ok, reason = check_handoff("executing_benchmark", handoff_ticket)
    assert not handoff_ok and "Kernel transition" in reason
    await handlers["verify_kernel_state"](hosts=HOSTS, expected_kernel=KERNEL_B)
    assert verification_from_transition(fake_store.ticket, 2)[0]
    assert reboot_calls(fleet_ssh) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "behavior", ["ignores_reboot", "timeout", "never_returns", "cancel_after_reboot"]
)
async def test_ambiguous_issued_reboot_repeated_calls_never_resend(
    handlers, two_hosts_ready, fake_store, fleet_ssh, approval, behavior
):
    first_host = two_hosts_ready[HOSTS[0]]
    first_host.behavior = "ignores_reboot" if behavior == "timeout" else behavior
    if behavior == "timeout":
        first_host.reboot_behavior = "timeout"
    if behavior == "cancel_after_reboot":
        with pytest.raises(asyncio.CancelledError):
            await run_reboot(handlers, approval, reconnect_timeout_seconds=3)
    else:
        await run_reboot(handlers, approval, reconnect_timeout_seconds=3)
    assert len(reboot_calls(fleet_ssh, HOSTS[0])) == 1
    assert reboot_calls(fleet_ssh, HOSTS[1]) == []
    for _ in range(2):
        await run_reboot(handlers, approval, reconnect_timeout_seconds=3)
        assert len(reboot_calls(fleet_ssh, HOSTS[0])) == 1
    # The operator completes the already issued reboot. Reconciliation is read only.
    first_host.behavior = "normal"
    first_host._down_polls_remaining = 0
    first_host.running = KERNEL_B
    first_host.boot_id = "operator-completed-reboot"
    await handlers["verify_kernel_state"](hosts=HOSTS, expected_kernel=KERNEL_B)
    assert len(reboot_calls(fleet_ssh, HOSTS[0])) == 1
    assert reboot_calls(fleet_ssh, HOSTS[1]) == []


@pytest.mark.asyncio
async def test_reconciliation_cancellation_revokes_all_previous_success(
    handlers, two_hosts_ready, fake_store, fleet_ssh
):
    fake_store.custom_fields()["directives"] = {"kernel_reboot_policy": "if_needed"}
    from agents.provisioning.kernel import verification_from_transition

    for host in two_hosts_ready.values():
        host.running = KERNEL_B
    await handlers["verify_kernel_state"](hosts=HOSTS, expected_kernel=KERNEL_B)
    assert verification_from_transition(fake_store.ticket, 2)[0]

    async def cancel_probe(host, command, **kwargs):
        durable = fake_store.custom_fields()["kernel_transitions"]["2"]
        assert all(durable["hosts"][ip]["state"] == "indeterminate" for ip in HOSTS)
        assert not verification_from_transition(fake_store.ticket, 2)[0]
        raise asyncio.CancelledError()

    with patch.object(fleet_ssh, "run", cancel_probe):
        with pytest.raises(asyncio.CancelledError):
            await handlers["verify_kernel_state"](hosts=HOSTS, expected_kernel=KERNEL_B)
    assert not verification_from_transition(fake_store.ticket, 2)[0]
    await handlers["verify_kernel_state"](hosts=HOSTS, expected_kernel=KERNEL_B)
    assert verification_from_transition(fake_store.ticket, 2)[0]
    assert reboot_calls(fleet_ssh) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changed", ["companions", "legacy_spec", "observed_kernel", "boot_id"]
)
async def test_checkpoint_evidence_is_required_by_submit_handoff_and_plan_advance(
    handlers, two_hosts_ready, fake_store, changed
):
    fake_store.custom_fields()["directives"] = {"kernel_reboot_policy": "if_needed"}
    import copy

    from agents.provisioning.kernel import verification_from_transition
    from orchestrator.handoff import check_handoff
    from orchestrator.main import _advance_plan
    from tests.test_provisioning_kernel_agent import COMPLETE, _make_agent, _submit_call

    for host in two_hosts_ready.values():
        host.running = KERNEL_B
    await handlers["verify_kernel_state"](hosts=HOSTS, expected_kernel=KERNEL_B)
    assert verification_from_transition(fake_store.ticket, 2)[0]
    fields = fake_store.custom_fields()
    fields.update(
        provisioning_complete=True,
        hosts_provisioned=HOSTS,
        provisioning_verification={"status": "verified", "details": "old success"},
    )
    fields["execution_plan"]["steps"][2]["status"] = "in_progress"
    fields["execution_plan"]["steps"].append(
        {"id": 3, "agent_type": "benchmark", "params": {}}
    )
    checkpoint = fields["kernel_transitions"]["2"]
    if changed == "companions":
        fields["execution_plan"]["steps"][2]["params"]["kernel"][
            "companion_packages"
        ] = [KERNEL_A]
    elif changed == "legacy_spec":
        checkpoint.pop("kernel_spec")
    elif changed == "observed_kernel":
        checkpoint["hosts"][HOSTS[0]]["observed_kernel"] = KERNEL_A
    else:
        checkpoint["hosts"][HOSTS[0]]["post_boot_id"] = ""
    assert not verification_from_transition(fake_store.ticket, 2)[0]
    agent = _make_agent()
    agent._get_ticket = AsyncMock(return_value=fake_store.ticket)
    assert await agent._validate_submit_call("PERF-TEST", _submit_call(COMPLETE))
    handoff = copy.deepcopy(fake_store.ticket)
    handoff["custom_fields"]["execution_plan"]["current_step"] = 3
    assert not check_handoff("executing_benchmark", handoff)[0]
    with patch("orchestrator.main.AuditedAsyncHTTPClient", FakeKernelStore):
        await _advance_plan("http://state-store", "PERF-TEST", "awaiting_provision")
    assert fields["execution_plan"]["current_step"] == 2
    assert fake_store.transitions[-1]["status"] == "awaiting_customer_guidance"


async def assert_kernel_gates_reject(fake_store):
    import copy

    from orchestrator.handoff import check_handoff
    from orchestrator.main import _advance_plan
    from tests.test_provisioning_kernel_agent import COMPLETE, _make_agent, _submit_call

    original = fake_store.ticket
    snapshot = copy.deepcopy(original)
    fields = snapshot["custom_fields"]
    fields.update(
        provisioning_complete=True,
        hosts_provisioned=HOSTS,
        provisioning_verification={"status": "verified", "details": "stale completion"},
    )
    fields["execution_plan"]["steps"][2]["status"] = "in_progress"
    if len(fields["execution_plan"]["steps"]) == 3:
        fields["execution_plan"]["steps"].append(
            {"id": 3, "agent_type": "benchmark", "params": {}}
        )
    agent = _make_agent()
    agent._get_ticket = AsyncMock(return_value=snapshot)
    assert await agent._validate_submit_call("PERF-TEST", _submit_call(COMPLETE))
    handoff = copy.deepcopy(snapshot)
    handoff["custom_fields"]["execution_plan"]["current_step"] = 3
    assert not check_handoff("executing_benchmark", handoff)[0]
    fake_store.ticket = snapshot
    try:
        snapshot["status"] = "awaiting_provision"
        with patch("orchestrator.main.AuditedAsyncHTTPClient", FakeKernelStore):
            await _advance_plan("http://state-store", "PERF-TEST", "awaiting_provision")
        assert fields["execution_plan"]["current_step"] == 2
        assert snapshot["status"] == "awaiting_customer_guidance"
    finally:
        fake_store.ticket = original


@pytest.mark.asyncio
async def test_issued_reboot_on_expected_kernel_requires_new_boot_for_all_gates(
    handlers, two_hosts_ready, fake_store, fleet_ssh, approval
):
    from agents.provisioning.kernel import verification_from_transition

    for host in two_hosts_ready.values():
        host.running = KERNEL_B
    seed_transition(
        fake_store,
        {
            HOSTS[1]: host_record(
                HOSTS[1],
                "verified",
                post_boot_id=two_hosts_ready[HOSTS[1]].boot_id,
                observed_kernel=KERNEL_B,
            )
        },
    )
    first = two_hosts_ready[HOSTS[0]]
    first.behavior = "ignores_reboot"
    await run_reboot(handlers, approval, reconnect_timeout_seconds=3)
    assert len(reboot_calls(fleet_ssh, HOSTS[0])) == 1
    for _ in range(2):
        await handlers["verify_kernel_state"](hosts=HOSTS, expected_kernel=KERNEL_B)
        assert not verification_from_transition(fake_store.ticket, 2)[0]
        assert (
            fake_store.custom_fields()["kernel_transitions"]["2"]["hosts"][HOSTS[0]][
                "reboot_pending"
            ]
            is True
        )
        await run_reboot(handlers, approval, reconnect_timeout_seconds=3)
        assert len(reboot_calls(fleet_ssh, HOSTS[0])) == 1
        assert reboot_calls(fleet_ssh, HOSTS[1]) == []
    await assert_kernel_gates_reject(fake_store)
    first.boot_id = "new-boot-after-issued-command"
    first.behavior = "normal"
    await handlers["verify_kernel_state"](hosts=HOSTS, expected_kernel=KERNEL_B)
    # Both hosts now have completed reboot proof for the approved policy.
    checkpoint = fake_store.custom_fields()["kernel_transitions"]["2"]
    assert checkpoint["hosts"][HOSTS[0]]["state"] == "verified"
    assert checkpoint["hosts"][HOSTS[0]]["reboot_pending"] is False
    assert verification_from_transition(fake_store.ticket, 2)[0]
    # Reconciliation observed completion without sending a second command.
    assert len(reboot_calls(fleet_ssh, HOSTS[0])) == 1


@pytest.mark.asyncio
async def test_fresh_always_verification_requires_reboot_but_explicit_if_needed_does_not(
    handlers, two_hosts_ready, fake_store, fleet_ssh, approval
):
    from agents.provisioning.kernel import verification_from_transition

    for host in two_hosts_ready.values():
        host.running = KERNEL_B
    result = await handlers["verify_kernel_state"](
        hosts=HOSTS, expected_kernel=KERNEL_B
    )
    assert result["transition_state"] != "verified"
    await assert_kernel_gates_reject(fake_store)
    assert reboot_calls(fleet_ssh) == []
    result = await run_reboot(handlers, approval)
    assert result["status"] == "verified", result
    assert verification_from_transition(fake_store.ticket, 2)[0]
    assert len(reboot_calls(fleet_ssh)) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state",
    [
        "rebooting",
        "reconnecting",
        "indeterminate",
        "reconnect_timeout",
        "reboot_not_observed",
    ],
)
async def test_legacy_inflight_without_pre_boot_id_never_proves_or_resends(
    handlers, two_hosts_ready, fake_store, fleet_ssh, approval, state
):
    from agents.provisioning.kernel import verification_from_transition

    for host in two_hosts_ready.values():
        host.running = KERNEL_B
    record = host_record(HOSTS[0], state, pre_boot_id=None)
    record.pop("reboot_pending")
    record.pop("reboot_issued")
    seed_transition(fake_store, {HOSTS[0]: record})
    for _ in range(2):
        await run_reboot(handlers, approval, reconnect_timeout_seconds=3)
        await handlers["verify_kernel_state"](hosts=HOSTS, expected_kernel=KERNEL_B)
        assert not verification_from_transition(fake_store.ticket, 2)[0]
        assert reboot_calls(fleet_ssh) == []
    await assert_kernel_gates_reject(fake_store)


@pytest.mark.asyncio
async def test_reboot_parameter_cannot_weaken_approved_always_policy(
    handlers, two_hosts_ready, fake_store, fleet_ssh, approval
):
    from agents.provisioning.kernel import verification_from_transition

    for host in two_hosts_ready.values():
        host.running = KERNEL_B
    result = await run_reboot(handlers, approval, reboot_policy="if_needed")
    assert result["status"] == "rejected", result
    assert reboot_calls(fleet_ssh) == []
    assert not verification_from_transition(fake_store.ticket, 2)[0]
    assert fake_store.consumes == []


@pytest.mark.asyncio
async def test_pending_reboot_marker_survives_cancelled_and_failed_verification(
    handlers, two_hosts_ready, fake_store, fleet_ssh
):
    from agents.provisioning.kernel import verification_from_transition

    first = two_hosts_ready[HOSTS[0]]
    first.running = KERNEL_B
    seed_transition(
        fake_store,
        {
            HOSTS[0]: host_record(
                HOSTS[0], "reboot_not_observed", pre_boot_id=first.boot_id
            )
        },
    )

    async def cancelled(*args, **kwargs):
        raise asyncio.CancelledError()

    with patch.object(fleet_ssh, "run", cancelled):
        with pytest.raises(asyncio.CancelledError):
            await handlers["verify_kernel_state"](hosts=HOSTS, expected_kernel=KERNEL_B)
    pending = fake_store.custom_fields()["kernel_transitions"]["2"]["hosts"][HOSTS[0]]
    assert pending["reboot_pending"] is True
    assert pending["pre_boot_id"] == first.boot_id
    first.behavior = "unreachable"
    await handlers["verify_kernel_state"](hosts=HOSTS, expected_kernel=KERNEL_B)
    pending = fake_store.custom_fields()["kernel_transitions"]["2"]["hosts"][HOSTS[0]]
    assert pending["reboot_pending"] is True
    assert pending["pre_boot_id"] == first.boot_id
    assert not verification_from_transition(fake_store.ticket, 2)[0]
    assert reboot_calls(fleet_ssh) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changed", ["plan_step", "plan_spec", "assigned_hosts", "plan_hosts"]
)
async def test_recovery_read_rechecks_current_ticket_after_context_snapshot(
    handlers, fake_store, fleet_ssh, approval, changed
):
    import copy

    snapshot = copy.deepcopy(fake_store.ticket)
    original_get = FakeKernelStore.get
    raced = False

    async def race_get(self, url, *args, **kwargs):
        nonlocal raced
        if str(url).endswith("/PERF-TEST") and not raced:
            raced = True
            fields = fake_store.custom_fields()
            if changed == "plan_step":
                fields["execution_plan"]["current_step"] = 1
            elif changed == "plan_spec":
                fields["execution_plan"]["steps"][2]["params"]["kernel"][
                    "companion_packages"
                ] = [KERNEL_A]
            elif changed == "assigned_hosts":
                fields["assigned_hardware_ips"]["targets"] = [HOSTS[0], "10.0.0.99"]
            else:
                fields["execution_plan"]["steps"][2]["params"]["kernel"]["hosts"] = [
                    HOSTS[0]
                ]
        return await original_get(self, url, *args, **kwargs)

    with (
        patch(
            "agents.server_utils.assert_ticket_active",
            AsyncMock(return_value={"status": "ok", "ticket": snapshot}),
        ),
        patch.object(FakeKernelStore, "get", race_get),
    ):
        result = await run_reboot(handlers, approval)
    assert raced
    assert result["status"] == "rejected", result
    assert result["reason_code"] == "stale_kernel_context"
    assert fleet_ssh.calls == []
    assert fake_store.consumes == []


# ---------------------------------------------------------------------------
# Reboot intent records and the tuning gate (issue #1447)
# ---------------------------------------------------------------------------


class TestRebootIntents:
    @pytest.mark.asyncio
    async def test_success_records_one_intent_per_host(
        self, handlers, two_hosts_ready, approval, fake_store
    ):
        result = await run_reboot(handlers, approval, preserve_tuning="true")
        assert result["status"] == "verified"
        last = checkpoints(fake_store)[-1]
        intents = last["reboot_intents"]
        assert len(intents) == 2
        assert {item["host"] for item in intents} == set(HOSTS)
        for item in intents:
            host_record = last["hosts"][item["host"]]
            assert item["id"] == f"{item['host']}:{approval}"
            assert item["at"] == host_record["started_at"]
            assert item["reason"] == "test: reboot for kernel change"
            assert item["requested_preserve_tuning"] == "true"
            assert item["preserve_tuning"] is True
            assert item["boot_id_before"] == host_record["pre_boot_id"]
            assert item["approval_intent_id"] == approval

    @pytest.mark.asyncio
    async def test_if_needed_without_reboot_records_no_intent(
        self, handlers, two_hosts_ready, approval_if_needed, fake_store
    ):
        for host in two_hosts_ready.values():
            host.running = KERNEL_B
        await run_reboot(handlers, approval_if_needed, reboot_policy="if_needed")
        last = checkpoints(fake_store)[-1]
        assert not last.get("reboot_intents")

    @pytest.mark.asyncio
    async def test_partial_failure_records_only_the_issued_reboot(
        self, handlers, two_hosts_ready, approval, fake_store
    ):
        # Host 1's reboot is issued but never comes back; host 2 is never
        # attempted, so only host 1 may carry a reboot intent.
        two_hosts_ready[HOSTS[0]].behavior = "ignores_reboot"
        result = await run_reboot(handlers, approval, reconnect_timeout_seconds=3)
        assert result["status"] == "paused"
        last = checkpoints(fake_store)[-1]
        intents = last.get("reboot_intents") or []
        assert [item["host"] for item in intents] == [HOSTS[0]]
        assert last["hosts"][HOSTS[1]]["state"] == "not_attempted"

    @pytest.mark.asyncio
    async def test_unreachable_host_records_no_intent(
        self, handlers, two_hosts_ready, approval, fake_store
    ):
        two_hosts_ready[HOSTS[0]].behavior = "unreachable"
        result = await run_reboot(handlers, approval)
        assert result["status"] == "paused"
        assert not checkpoints(fake_store)[-1].get("reboot_intents")

    @pytest.mark.asyncio
    async def test_recovery_invocation_does_not_duplicate_intents(
        self, handlers, approval, fake_store
    ):
        await run_reboot(handlers, approval)
        first = len(checkpoints(fake_store)[-1]["reboot_intents"])
        assert first == 2
        await run_reboot(handlers, approval)
        assert len(checkpoints(fake_store)[-1]["reboot_intents"]) == first

    @pytest.mark.asyncio
    async def test_gate_is_reported_for_tickets_that_require_tuning(
        self, handlers, approval, fake_store
    ):
        fake_store.custom_fields()["configuration_applied"] = {
            "irq_pinning": "cpu2 verified"
        }
        result = await run_reboot(handlers, approval)
        assert result["status"] == "verified"
        assert result["tuning_gate_blocked"] is True
        assert result["tuning_gate"][HOSTS[0]]["action"] == "hold"
        assert (
            "declare the tuning contract first"
            in result["tuning_gate"][HOSTS[0]]["reason"]
        )

    @pytest.mark.asyncio
    async def test_legacy_interface_names_require_explicit_declaration(
        self, handlers, approval, fake_store
    ):
        fake_store.custom_fields()["configuration_applied"] = {"qdisc": "pfifo_fast"}
        fake_store.custom_fields()["tuning_contract"] = {
            h: {"eno1": {"first_seen_at": "2026-01-01T00:00:00Z"}} for h in HOSTS
        }
        result = await run_reboot(handlers, approval, preserve_tuning="true")
        assert result["tuning_gate"][HOSTS[0]]["action"] == "hold"

    @pytest.mark.asyncio
    async def test_kernel_only_ticket_reports_no_gate(self, handlers, approval):
        result = await run_reboot(handlers, approval)
        assert result["tuning_gate"] == {}
        assert result["tuning_gate_blocked"] is False


class TestRebootIntentValidation:
    @pytest.mark.asyncio
    async def test_empty_reason_is_rejected(self, handlers, approval):
        result = await run_reboot(handlers, approval, reason="   ")
        assert result["status"] == "rejected"
        assert result["reason_code"] == "reboot_reason_required"

    @pytest.mark.asyncio
    async def test_invalid_preserve_tuning_is_rejected(self, handlers, approval):
        result = await run_reboot(handlers, approval, preserve_tuning="maybe")
        assert result["status"] == "rejected"
        assert result["reason_code"] == "invalid_preserve_tuning"


async def test_verify_kernel_state_reset_preserves_marker(
    handlers, fake_store, two_hosts_ready
):
    for host in two_hosts_ready.values():
        host.running = KERNEL_B
    fake_store.custom_fields()["directives"] = {"kernel_reboot_policy": "if_needed"}
    seed_transition(fake_store, {}, kernel=KERNEL_A)
    fake_store.custom_fields()["kernel_transitions"]["2"]["tuning_required"] = True
    result = await handlers["verify_kernel_state"](
        hosts=HOSTS, expected_kernel=KERNEL_B
    )
    assert result["transition_state"] == "verified"
    assert checkpoints(fake_store)[-1]["tuning_required"] is True


async def test_definite_reboot_failure_revokes_checkpointed_intent(
    handlers, approval, fake_store, two_hosts_ready, monkeypatch
):
    from tests.conftest import SSHResult

    host = HOSTS[0]
    monkeypatch.setattr(
        two_hosts_ready[host],
        "_handle_reboot",
        lambda: SSHResult(exit_code=255, stderr="ssh: Connection refused"),
    )
    result = await run_reboot(handlers, approval)
    assert result["status"] == "paused"
    record = checkpoints(fake_store)[-1]
    assert (
        record["hosts"][HOSTS[0]]["reboot_attempt_id"]
        == record["reboot_intents"][0]["id"]
    )
    assert record["reboot_intents"][0]["issued"] is False
    assert not record["hosts"][host]["reboot_pending"]
    assert not record["hosts"][host]["reboot_issued"]


async def test_unexplained_reboot_rc_keeps_the_issued_intent(
    handlers, approval, fake_store, two_hosts_ready, monkeypatch
):
    from tests.conftest import SSHResult

    host = HOSTS[0]
    monkeypatch.setattr(
        two_hosts_ready[host], "_handle_reboot", lambda: SSHResult(exit_code=3)
    )
    await run_reboot(handlers, approval, reconnect_timeout_seconds=1)
    record = checkpoints(fake_store)[-1]
    assert record["reboot_intents"][0]["issued"] is True
    assert "ambiguous" in record["hosts"][host]["note"]


@pytest.mark.parametrize("flags", [(True, False), (False, True)])
def test_intent_merge_preserves_positive_delivery(flags):
    from agents.provisioning.kernel import _merge_append_records

    a, b = ({"id": "attempt", "issued": value} for value in flags)
    assert _merge_append_records([a], [b], key="id") == [
        {"id": "attempt", "issued": True}
    ]
