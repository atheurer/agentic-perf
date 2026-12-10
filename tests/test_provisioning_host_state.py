"""Tests for reboot intents and the tuning gate (issue #1447)."""

from __future__ import annotations

import pytest

from agents.provisioning import host_state as hs

HOST = "10.0.0.1"
BOOT_A = "11111111-1111-1111-1111-111111111111"
BOOT_B = "22222222-2222-2222-2222-222222222222"
CONTRACT = hs.contract_hash({"qdisc": "pfifo_fast"})
REBOOT_AT = "2026-01-01T00:00:00Z"
VERIFY_AT = "2026-01-01T00:05:00Z"


def intent(
    *,
    host: str = HOST,
    at: str = REBOOT_AT,
    preserve: str = "false",
    reason: str = "kernel upgrade",
    contract: str | None = CONTRACT,
    boot_id_before: str | None = BOOT_A,
) -> dict:
    return hs.make_reboot_intent(
        host,
        reason=reason,
        preserve_tuning=preserve,
        by="pytest",
        at=at,
        boot_id_before=boot_id_before,
        contract_hash=contract,
        approval_intent_id="intent-1",
    )


def verification(
    *,
    host: str = HOST,
    at: str = VERIFY_AT,
    ok: bool = True,
    contract: str | None = CONTRACT,
    boot_id: str | None = BOOT_B,
    failed: list[str] | None = None,
) -> dict:
    return hs.make_tuning_verification(
        host,
        interface="eno1",
        expected={"qdisc": "pfifo_fast"} if contract else None,
        verified_elements=["qdisc"],
        element_values={"qdisc": "pfifo_fast"},
        ok=ok,
        failed=failed or [],
        boot_id=boot_id,
        at=at,
    )


def host_record(post_boot_id: str | None = BOOT_B) -> dict:
    return {"host": HOST, "state": "verified", "post_boot_id": post_boot_id}


# ---------------------------------------------------------------------------
# resolve_preserve_tuning / timestamps / contract identity
# ---------------------------------------------------------------------------


def test_explicit_preserve_tuning_wins():
    assert hs.resolve_preserve_tuning("kernel upgrade", "true") is True
    assert hs.resolve_preserve_tuning("operator request", "false") is False
    assert hs.resolve_preserve_tuning("", "yes") is True


def test_auto_never_preserves_without_an_explicit_decision():
    """`auto` fails closed: free-text reasons must not imply preservation."""
    for reason in (
        "",
        "operator asked for a reboot",
        "kernel upgrade",
        "BIOS update",
        "fresh allocation",
    ):
        assert hs.resolve_preserve_tuning(reason, "auto") is False
        assert hs.resolve_preserve_tuning(reason, "") is False


def test_invalid_preserve_tuning_rejected():
    with pytest.raises(ValueError, match="preserve_tuning"):
        hs.resolve_preserve_tuning("x", "sometimes")


def test_parse_timestamp_accepts_iso_forms_and_rejects_garbage():
    assert hs.parse_timestamp("2026-01-01T00:00:00Z") == hs.parse_timestamp(
        "2026-01-01T00:00:00+00:00"
    )
    assert hs.parse_timestamp("2026-01-01T01:00:00+02:00") < hs.parse_timestamp(
        "2026-01-01T00:30:00Z"
    )
    assert hs.parse_timestamp("2026-01-01T00:00:00.500Z") is not None
    assert hs.parse_timestamp("2026-01-01T00:00:00") is not None
    for bad in ("", None, "not a time", 123):
        assert hs.parse_timestamp(bad) is None


def test_contract_hash_is_stable_and_ignores_irq_numbers():
    base = {"qdisc": "pfifo_fast", "channels": 16}
    assert hs.contract_hash(base) == hs.contract_hash(dict(base))
    assert hs.contract_hash({**base, "irq_assignments": [{"irq": 1}]}) == (
        hs.contract_hash(base)
    )
    assert hs.contract_hash({**base, "channels": 32}) != hs.contract_hash(base)
    assert hs.contract_hash(None) is None
    assert hs.contract_hash({}) is None


def test_reboot_intent_is_per_host_and_keyed_by_attempt():
    record = intent(host=HOST, at=REBOOT_AT)
    assert record["id"] == f"{HOST}:intent-1"
    assert record["preserve_tuning"] is False
    assert record["requested_preserve_tuning"] == "false"
    assert record["boot_id_before"] == BOOT_A
    assert record["approval_intent_id"] == "intent-1"


# ---------------------------------------------------------------------------
# tuning_gate
# ---------------------------------------------------------------------------


def gate(records, interfaces):
    return hs.tuning_gate(
        [HOST],
        records,
        {HOST: host_record()},
        {HOST: {iface: {"elements": values} for iface, values in interfaces.items()}},
    )[HOST]


def test_newest_check_on_every_declared_interface_must_pass():
    expected = {"eno1": {"qdisc": "pfifo_fast", "channels": 4}, "eno2": {"mtu": 9000}}
    partial = verification()
    reason = gate([partial], expected)["reason"]
    assert "eno1" in reason and "channels" in reason and "eno2" in reason
    records = [
        dict(
            partial,
            interface=iface,
            verified_elements=list(values),
            element_values=values,
        )
        for iface, values in expected.items()
    ]
    assert gate(records, expected)["action"] == hs.OK
    assert "failed" in gate([*records, dict(records[0], ok=False)], expected)["reason"]
    assert (
        "boot changed"
        in gate([dict(r, boot_id=BOOT_A) for r in records], expected)["reason"]
    )


def test_foreign_or_malformed_ticket_fields_are_safe():
    cf = {
        "tuning_evidence": {"host": 42, HOST: {"eno1": "bad"}},
        "tuning_evidence:foreign": 42,
        hs.evidence_field(HOST, "eno1"): {
            "host": HOST,
            "interface": "eno1",
            "records": [None, True],
        },
        hs.contract_field(HOST): {"version": 2, "host": HOST, "interfaces": []},
        "parsed_specs": {"mtu": 9000},
    }
    transition = {"hosts": {HOST: host_record()}, "tuning_verifications": 1}
    assert hs.merged_verifications(cf, transition) == []
    assert (
        "declare the tuning contract first"
        in hs.gate_for_transition(transition, [HOST], cf)[HOST]["reason"]
    )


def test_ticket_requires_tuning_from_specs_or_applied_configuration():
    assert hs.ticket_requires_tuning({"parsed_specs": {"qdisc": "pfifo_fast"}})
    assert hs.ticket_requires_tuning(
        {"configuration_applied": {"irq_pinning": "cpu2 verified"}}
    )
    assert not hs.ticket_requires_tuning(
        {"configuration_applied": {"kernel_transition": {"step_id": 2}}}
    )
    assert not hs.ticket_requires_tuning({})
    assert not hs.ticket_requires_tuning(None)


def test_gate_for_ticket_skips_tickets_without_tuning():
    cf = {
        "execution_plan": {"current_step": 2, "steps": [{"id": 2, "params": {}}]},
        "kernel_transitions": {"2": {"requested_hosts": [HOST]}},
    }
    assert hs.gate_for_ticket(cf, 2) == {}


def test_gate_for_ticket_reads_the_step_transition():
    cf = {
        "parsed_specs": {"qdisc": "pfifo_fast"},
        "kernel_transitions": {
            "2": {
                "requested_hosts": [HOST],
                "hosts": {HOST: host_record()},
                "reboot_intents": [intent()],
            }
        },
    }
    decisions = hs.gate_for_ticket(cf, 2)
    assert decisions[HOST]["action"] == hs.HOLD


def test_blocking_and_summary_report_every_blocked_host():
    decisions = {
        "h1": {"action": hs.OK, "reason": "fine"},
        "h2": {"action": hs.HOLD, "reason": "not verified"},
    }
    assert set(hs.blocking(decisions)) == {"h2"}
    assert "h2: hold - not verified" in hs.gate_summary(decisions)
    assert hs.gate_summary({"h1": {"action": hs.OK}}) == (
        "tuning verified on every host"
    )


# ---------------------------------------------------------------------------
# Declared-contract coverage, interfaces and reboot timing
# ---------------------------------------------------------------------------


def test_evidence_retention_preserves_latest_per_interface():
    early = dict(verification(), interface="eth2")
    records = [
        early,
        *[
            dict(verification(), host=f"host-{i}", n=j)
            for i in range(80)
            for j in range(20)
        ],
    ]
    kept = hs.retain_verifications(records)
    assert early in kept and len(kept) == 500
    assert len([r for r in kept if r.get("n") == 19]) == 80


@pytest.mark.parametrize(
    ("key", "declared", "checked"),
    [
        ("irq_cpus", "2-3", [3, 2]),
        ("irq_cpus", "2,3", [2, 3]),
        ("coalesce", {"rx_usecs": 4}, {"rx-usecs": "4", "tx_usecs": 2}),
        ("xps", {"0": [1]}, {"0": [1], "1": [2]}),
        ("channels", "8", 8),
        ("mtu", "9000", 9000),
        (
            "xps",
            {"0": [2, 3], "1": [4]},
            [{"queue": 1, "cpus": [4]}, {"queue": 0, "cpus": [3, 2]}],
        ),
        ("require_address", "2001:0db8::1/64", "2001:db8::1/64"),
        ("require_address", "true", True),
    ],
)
def test_canonical_gate_comparisons(key, declared, checked):
    policy = {"irqbalance_mode": "disable"} if key == "irq_cpus" else {}
    values = {**policy, key: checked}
    if key in ("irq_cpus", "xps"):
        values["possible_cpus"] = "0-63"
    if policy:
        values["irqbalance_enabled_state"] = "masked"
    record = dict(verification(), verified_elements=list(values), element_values=values)
    assert gate([record], {"eno1": {**policy, key: declared}})["action"] == hs.OK


def test_static_ip_proves_presence_but_presence_cannot_prove_static_ip():
    checked = dict(
        verification(), element_values={"ip": "192.0.2.1/24"}, verified_elements=["ip"]
    )
    assert gate([checked], {"eno1": {"require_address": True}})["action"] == hs.OK
    assert gate([checked], {"eno1": {"ip": "192.0.2.1"}})["action"] == hs.OK
    assert gate([checked], {"eno1": {"ip": "192.0.2.1/25"}})["action"] == hs.HOLD
    assert gate([checked], {"eno1": {"ip": "192.0.2.2"}})["action"] == hs.HOLD
    presence = dict(
        verification(),
        element_values={"require_address": True},
        verified_elements=["require_address"],
    )
    assert gate([presence], {"eno1": {"ip": "192.0.2.1/24"}})["action"] == hs.HOLD


def test_ticket_list_omits_contracts_and_evidence():
    from unittest.mock import MagicMock

    from state_store.api.tickets import list_tickets
    from state_store.models import Ticket

    fields = {
        key: {}
        for key in (
            "tuning_contract",
            "tuning_evidence",
            hs.contract_field(HOST),
            hs.evidence_field(HOST, "eno1"),
        )
    }
    ticket = Ticket(
        id="PERF-TEST",
        summary="test",
        description="test",
        custom_fields={**fields, "visible": 1},
    )
    request = MagicMock()
    request.app.state.store.list_tickets.return_value = [ticket]
    assert list_tickets(request, status=None, exclude_status=None, fields=None)[0][
        "custom_fields"
    ] == {"visible": 1}
    assert fields.keys() <= ticket.custom_fields.keys()


def test_irq_cpu_verification_covers_the_declared_vector_scope():
    values = {
        "irq_cpus": [2, 3],
        "irq_name_pattern": "comp",
        "irqbalance_mode": "disable",
    }
    evidence = {**values, "irqbalance_enabled_state": "masked", "possible_cpus": "0-3"}
    checked = dict(
        verification(), element_values=evidence, verified_elements=list(evidence)
    )
    assert (
        gate([checked], {"eno1": {"irq_cpus": "2-3", "irqbalance_mode": "disable"}})[
            "action"
        ]
        == hs.HOLD
    )
    assert gate([checked], {"eno1": values})["action"] == hs.OK


def test_gate_rejects_irq_contract_without_daemon_policy():
    values = {"irq_cpus": [2]}
    checked = dict(
        verification(), element_values=values, verified_elements=list(values)
    )
    decision = gate([checked], {"eno1": values})
    assert (
        decision["action"] == hs.HOLD
        and "explicit irqbalance_mode" in decision["reason"]
    )
    assert hs.validated_elements(values) == values


@pytest.mark.parametrize("mode", ["ban_irq", "ban_cpu", "enable", "disable"])
def test_gate_requires_new_readback_for_legacy_irqbalance_success(mode):
    required = {"irqbalance_mode": mode}
    if mode in ("ban_irq", "ban_cpu"):
        required["irq_cpus"] = [2]
    record = dict(
        verification(), element_values=required, verified_elements=list(required)
    )
    decision = gate([record], {"eno1": required})
    assert decision["action"] == hs.HOLD and "verify again" in decision["reason"]


def test_legacy_evidence_accepts_aliases_and_ignores_foreign_identities():
    alias = "192.0.2.1"
    record = verification(host=alias)
    cf = {
        "resource_provider_metadata": {"ip_mapping": {alias: HOST}},
        "tuning_evidence": {
            HOST: {
                "eno1": [
                    record,
                    dict(record, host="192.0.2.2"),
                    dict(record, interface="eno2"),
                ]
            }
        },
    }
    assert hs.merged_verifications(cf, {}) == [dict(record, host=HOST)]


def test_older_success_cannot_hide_partial_or_malformed_latest_evidence():
    expected = {"eno1": {"qdisc": "pfifo_fast"}}
    checked = verification()
    failed = dict(checked, ok=False, at="2026-02-01T00:00:00Z")
    assert gate([failed, checked], expected)["action"] == hs.HOLD
    assert (
        gate([checked, dict(checked, verified_elements=None)], expected)["action"]
        == hs.HOLD
    )
    assert gate([dict(checked, boot_id=None)], expected)["action"] == hs.HOLD


def test_transition_tuning_marker_requires_a_contract_after_reset():
    cf = {
        "kernel_transitions": {
            "2": {
                "requested_hosts": [HOST],
                "tuning_required": True,
                "hosts": {HOST: host_record()},
            }
        }
    }
    assert (
        "declare the tuning contract first" in hs.gate_for_ticket(cf, 2)[HOST]["reason"]
    )


@pytest.mark.parametrize("interfaces", [None, {}])
@pytest.mark.parametrize(
    "marker",
    ["tuning_required", "configuration_applied", "tuning_evidence", "offloads"],
)
def test_empty_contract_on_target_boot(interfaces, marker: str):
    transition = {"hosts": {HOST: host_record()}}
    contract = {"version": 2, "host": HOST, "complete": True}
    if interfaces is not None:
        contract["interfaces"] = interfaces
    cf = {hs.contract_field(HOST): contract, "kernel_transitions": {"0": transition}}
    if marker == "tuning_required":
        transition[marker] = True
    elif marker == "tuning_evidence":
        cf[marker] = {HOST: {"eno1": [verification()]}}
    elif marker == "configuration_applied":
        cf[marker] = {"irq_pinning": "applied"}
    else:
        cf["parsed_specs"] = {"offloads": {"gro": False}}
    assert hs.gate_for_ticket(cf, 0)[HOST]["action"] == hs.HOLD


@pytest.mark.parametrize(
    ("source", "value"),
    [
        ("parsed_specs", {"interfaces": ["eno1", "eno2"]}),
        ("directives", {"targets": [{"iface": "eno2"}]}),
        ("scoped_context", {"provision": "interfaces: eno1, eno2"}),
        ("scoped_context", {"provision": "Use interface eno2."}),
    ],
)
def test_ticket_named_interfaces_and_host_alias(source, value):
    cf = {
        "resource_provider_metadata": {
            "ip_mapping": {"NODE.Example.": "Private.Example."}
        },
        "kernel_transitions": {
            "1": {
                "requested_hosts": ["NODE.EXAMPLE"],
                "hosts": {"private.example.": host_record()},
                "tuning_verifications": [verification(host="Private.Example")],
            }
        },
        hs.contract_field("node.example."): {
            "host": "node.example.",
            "complete": True,
            "version": 2,
            "interfaces": {"eno1": {"elements": {"qdisc": "pfifo_fast"}}},
        },
    }
    assert hs.gate_for_ticket(cf, 1)["private.example"]["action"] == hs.OK
    cf[source] = value
    decision = hs.gate_for_ticket(cf, 1)["private.example"]
    assert decision["action"] == hs.OK


def test_pattern_without_affinity_holds_even_if_pattern_was_checked():
    values = {"irq_name_pattern": "comp"}
    checked = dict(
        verification(), verified_elements=list(values), element_values=values
    )
    assert "requires irq_cpus" in gate([checked], {"eno1": values})["reason"]


def test_store_merges_interfaces_under_provisioning_claim(tmp_path):
    from uuid import UUID

    from tests.test_kernel_change_approval import _claimed_store

    store, ticket, session, claim = _claimed_store(tmp_path)
    key = hs.contract_field(HOST)

    def update(interfaces: list[str], replace: bool):
        contract = {
            "version": 2,
            "complete": True,
            "host": HOST,
            "replace": replace,
            "interfaces": {nic: {"elements": {"qdisc": "fq"}} for nic in interfaces},
        }
        return store.update_fields(
            ticket.id,
            {key: contract},
            expected_contract_versions={
                key: store.get_ticket(ticket.id)
                .custom_fields.get(key, {})
                .get("revision", 0)
            },
            session_id=UUID(session),
            epoch=1,
            claim_id=claim,
        ).custom_fields[key]

    original = update(["eno1"], True)
    merged = update(["eno2"], False)
    assert set(merged["interfaces"]) == {"eno1", "eno2"}
    assert merged["previous"] == original
    with pytest.raises(ValueError, match="at least one interface"):
        update([], True)
    assert store.get_ticket(ticket.id).custom_fields[key] == merged


@pytest.mark.parametrize("source", ["parsed_specs", "configuration_applied"])
@pytest.mark.parametrize(
    "spec",
    [
        {"irq_pinning_cpu": "auto"},
        {"qdisc": "fq, pfifo"},
        {"irq_pinning_cpu": None, "channels": False},
        {"expected_ip": "node.example"},
        {"expected_ip": None},
        {"irq_numa_node": 0},
        {"irq_numa_node": "auto"},
    ],
)
@pytest.mark.parametrize("nested", [False, True])
def test_raw_key_presence_requires_contract(source, spec, nested):
    fields = {
        source: {"interfaces": {HOST: {"data": spec}}} if nested else spec,
        "kernel_transitions": {"1": {"hosts": {HOST: host_record()}}},
    }
    assert hs.gate_for_ticket(fields, 1)[HOST]["action"] == hs.HOLD


@pytest.mark.parametrize(
    "key",
    [
        "qdisc",
        "expected_ip",
        "irq_numa_node",
        "flow_steering_rules",
        "rmem_max",
        "wmem_max",
        "irqbalance_mode",
    ],
)
@pytest.mark.parametrize("value", [None, "auto", "0 or 1"])
def test_interfaces_beneath_host_groups_activate_by_key_presence(
    key: str, value: str | None
) -> None:
    settings = {"interface": "eth0", "ring_rx": 64, "ring_tx": 64, "offloads": {}}
    fields = {"parsed_specs": {"hosts": [{"h1": {"interfaces": {"eth0": settings}}}]}}
    assert not hs.ticket_requires_tuning(fields)
    settings[key] = value
    fields["kernel_transitions"] = {"1": {"hosts": {HOST: host_record()}}}
    assert hs.requested_tuning_keys(fields) == [key]
    assert hs.gate_for_ticket(fields, 1)[HOST]["action"] == hs.HOLD


def test_active_gate_requires_hosts():
    assert hs.blocking(hs.gate_for_ticket({hs.contract_field(HOST): {}}, 1))


@pytest.mark.parametrize(
    "elements",
    [
        {"irq_cpus": "0-99999999999"},
        {"irq_cpus": "2-1"},
        {"irq_cpus": "1,,3"},
        {"irq_cpus": [-1]},
        {"irq_cpus": 65536},
        {"irq_cpus": "2-4098"},
        {"xps": {"0": []}},
        {"xps": {True: [1]}},
        {"xps": [{"queue": 0, "cpus": 1.5}]},
        {"coalesce": {"rx_usecs": True}},
        {"coalesce": {"rx_frames": "n/a"}},
        {"coalesce": {}},
        {"xps": []},
        {"channels": False},
        {"mtu": 0},
        {"hooks": []},
        {"qdisc": "fq", "hook_records": [["clsact", "ffff:", "unknown"]]},
        {"qdisc": "fq", "hook_records": [["clsact", "ffff:0:1", "ffff:fff1"]]},
        {"qdisc": "fq", "hooks": ["clsact", "clsact"]},
        {"qdisc": "fq", "hooks": ["clsact"], "hook_records": []},
        {
            "qdisc": "fq",
            "mq_root": {"root_handle": "8001:", "hooks": [], "leaf_count": True},
        },
        {"qdisc": "fq", "mq_root": {"root_handle": None, "hooks": [], "leaf_count": 2}},
    ],
)
def test_malformed_stored_contract_fails_closed(elements):
    with pytest.raises(ValueError):
        hs.validated_elements(elements)
    record = dict(
        verification(), verified_elements=list(elements), element_values=elements
    )
    assert gate([record], {"eno1": elements})["action"] == hs.HOLD


def test_unverified_settings_do_not_pause_the_orchestrator():
    from orchestrator.main import _missing_host_tuning

    assert (
        _missing_host_tuning({"parsed_specs": {"offloads": True, "ring_rx": 16}}) == ""
    )
    assert (
        _missing_host_tuning(
            {"parsed_specs": {"interfaces": {"eno1": {"qdisc": "fq"}}}}
        )
        == "qdisc"
    )


@pytest.mark.parametrize("conflicting", [False, True], ids=["merge", "store-422"])
async def test_concurrent_claimed_http_writers_preserve_contract_and_evidence(
    tmp_path, monkeypatch, conflicting
):
    import asyncio

    import httpx
    from fastapi import Depends, FastAPI

    from agents.provisioning import server
    from state_store.api.router import api_router
    from state_store.auth import make_auth_dependency
    from tests.conftest import MockSSHExecutor
    from tests.test_kernel_change_approval import _claimed_store

    store, ticket, session, claim = _claimed_store(tmp_path)
    app = FastAPI()
    app.state.store = store
    app.include_router(
        api_router, dependencies=[Depends(make_auth_dependency("service"))]
    )
    headers = {
        "Authorization": "Bearer service",
        "X-Agentic-Perf-Orchestrator-Session": session,
        "X-Agentic-Perf-Orchestrator-Epoch": "1",
        "X-Agentic-Perf-Claim-Id": claim,
    }
    responses = []

    async def capture(response):
        responses.append(response.status_code)

    def client(**kwargs):
        return httpx.AsyncClient(
            base_url="http://test",
            transport=httpx.ASGITransport(app=app),
            headers=headers,
            event_hooks={"response": [capture]},
        )

    barrier = asyncio.Barrier(2)

    async def same_snapshot(ticket_id):
        snapshot = store.get_ticket(ticket_id).model_dump(mode="json")
        await asyncio.wait_for(barrier.wait(), timeout=5)
        return snapshot

    monkeypatch.setenv("TICKET_ID", ticket.id)
    monkeypatch.setattr(server, "_ssh", MockSSHExecutor())
    monkeypatch.setattr(server, "AuditedAsyncHTTPClient", client)
    monkeypatch.setattr(server, "fetch_ticket", same_snapshot)

    results = await asyncio.gather(
        *(
            server._declare_tuning_interfaces(
                {HOST: {nic: {"rmem_max": size} if conflicting else {"qdisc": "fq"}}},
                replace=True,
                reason="parallel",
                source="test",
            )
            for nic, size in (("eno1", 4096), ("eno2", 8192))
        )
    )
    if conflicting:
        # Both tools passed preflight on the same snapshot. The store must
        # reject the loser's merged retry and the tool must surface its detail.
        assert sorted(responses) == [200, 409, 422]
        (passed,) = [r for r in results if r.get("status") == "ok"]
        (rejected,) = [r for r in results if "error" in r]
        assert passed["warnings"] == []
        assert rejected["evidence_recorded"] is False and rejected["all_ok"] is False
        assert "conflicts" in rejected["error"] and "Traceback" not in rejected["error"]
        assert (
            store.get_ticket(ticket.id).custom_fields[hs.contract_field(HOST)][
                "revision"
            ]
            == 1
        )
        return
    assert results == [{"status": "ok", "warnings": []}] * 2
    assert sorted(responses) == [200, 200, 409]
    entry = store.get_ticket(ticket.id).custom_fields[hs.contract_field(HOST)]
    assert entry["revision"] == 2 and set(entry["interfaces"]) == {"eno1", "eno2"}

    key = hs.evidence_field(HOST, "eno1")
    records = [verification(at=f"2026-01-01T00:05:{i:02d}Z") for i in range(12)]

    async def append(record):
        await server._patch_tuning_fields(ticket.id, {}, append_evidence={key: record})

    await asyncio.gather(append(records[0]), append(records[1]))
    await append(records[0])
    saved = store.get_ticket(ticket.id).custom_fields[key]["records"]
    assert sorted(saved, key=lambda r: r["at"]) == records[:2]
    for record in records[2:]:
        await append(record)
    assert store.get_ticket(ticket.id).custom_fields[key]["records"] == records[2:]
    async with client() as session_client:
        for field in (
            "tuning_contract",
            "tuning_evidence",
            hs.contract_field(HOST),
            key,
        ):
            for payload in ({}, None, {"records": []}):
                response = await session_client.patch(
                    f"/api/v1/tickets/{ticket.id}/fields",
                    json={"fields": {field: payload}},
                )
                assert response.status_code == 422, response.text
    assert store.get_ticket(ticket.id).custom_fields[key]["records"] == records[2:]
    assert store.get_ticket(ticket.id).custom_fields[hs.contract_field(HOST)] == entry


def test_tuning_evidence_writes_require_current_provisioning_claim(tmp_path):
    from uuid import UUID, uuid4

    from fastapi import Depends, FastAPI
    from fastapi.testclient import TestClient

    from state_store.api.router import api_router
    from state_store.auth import make_auth_dependency
    from state_store.models import TicketStatus
    from tests.test_kernel_change_approval import _claimed_store

    store, ticket, session, claim = _claimed_store(tmp_path)
    app = FastAPI()
    app.state.store = store
    app.include_router(
        api_router, dependencies=[Depends(make_auth_dependency("service"))]
    )
    key = hs.evidence_field(HOST, "eno1")
    record = verification()
    append = {"fields": {}, "append_evidence": {key: record}}
    legacy = {"fields": {"tuning_evidence": [record]}}
    headers = {
        "Authorization": "Bearer service",
        "X-Agentic-Perf-Orchestrator-Session": session,
        "X-Agentic-Perf-Orchestrator-Epoch": "1",
        "X-Agentic-Perf-Claim-Id": claim,
    }
    url = f"/api/v1/tickets/{ticket.id}/fields"
    with TestClient(app) as client:
        for body in (append, legacy):
            rejected = client.patch(
                url,
                json=body,
                headers={**headers, "X-Agentic-Perf-Claim-Id": str(uuid4())},
            )
            assert rejected.status_code == 409, rejected.text
        assert key not in store.get_ticket(ticket.id).custom_fields
        assert client.patch(url, json=append, headers=headers).status_code == 200
        assert store.get_ticket(ticket.id).custom_fields[key]["records"] == [record]

        store.release_claim(
            ticket.id, "provisioning", session_id=UUID(session), epoch=1, claim_id=claim
        )
        store._tickets[ticket.id].status = TicketStatus.EXECUTING_BENCHMARK
        next_claim = store.claim_ticket(
            ticket.id, "benchmark", session_id=UUID(session), epoch=1
        )
        headers["X-Agentic-Perf-Claim-Id"] = next_claim["claim_id"]
        for body in (append, legacy):
            rejected = client.patch(url, json=body, headers=headers)
            assert (
                rejected.status_code == 422
                and "active provisioning claim" in rejected.text
            )
        assert "tuning_evidence" not in store.get_ticket(ticket.id).custom_fields


@pytest.mark.parametrize(
    "second", [{"rmem_max": 8192}, {"irqbalance_mode": "ban_irq", "irq_cpus": [1]}]
)
def test_store_validates_inherited_host_global_settings(second):
    from state_store.models import apply_tuning_updates

    key = hs.contract_field(HOST)
    base = {"host": HOST, "complete": True, "version": 2}
    first = {
        **base,
        "interfaces": {
            "eno1": {"elements": {"rmem_max": 4096, "irqbalance_mode": "enable"}}
        },
    }
    current = apply_tuning_updates({}, {key: first}, {key: 0}, {})
    added = {**base, "replace": False, "interfaces": {"eno2": {"elements": second}}}
    with pytest.raises(ValueError, match="host-global"):
        apply_tuning_updates(current, {key: added}, {key: 1}, {})


def test_replacement_expires_declaration_warnings_but_keeps_retirements():
    from state_store.models import apply_tuning_updates

    key = hs.contract_field(HOST)
    contract = {
        "host": HOST,
        "complete": True,
        "version": 2,
        "interfaces": {"eno1": {"elements": {"qdisc": "fq"}}},
    }
    retired = [
        "eno1: dropped verified mtu",
        "eno2: explicitly removed verified interface",
    ]
    warning = "eno1: offloads has no readback (#1519)"
    current = apply_tuning_updates(
        {}, {key: {**contract, "warnings": [warning, *retired]}}, {key: 0}, {}
    )
    updated = apply_tuning_updates(current, {key: contract}, {key: 1}, {})[key]
    assert updated["warnings"] == retired
    assert warning in updated["previous"]["warnings"]


def test_malformed_contract_without_other_tuning_markers_holds():
    fields = {
        "kernel_transitions": {"1": {"hosts": {HOST: host_record()}}},
        hs.contract_field(HOST): {"host": HOST, "interfaces": ["eno1"]},
    }
    assert hs.gate_for_ticket(fields, 1)[HOST]["action"] == hs.HOLD


@pytest.mark.parametrize(
    "malformed", [None, 1, {"records": 5}, {"records": [None, [], {"host": []}]}]
)
def test_append_recovers_malformed_stored_history(malformed):
    from state_store.models import apply_tuning_updates

    record = verification()
    key = hs.evidence_field(HOST, "eno1")
    fields = {key: malformed, "kernel_transitions": {"1": {"hosts": []}}}
    assert not hs.merged_verifications(fields, {})
    assert not list(hs.target_boot_evidence(fields, HOST))
    assert apply_tuning_updates(fields, {}, {}, {key: record})[key]["records"] == [
        record
    ]


@pytest.mark.parametrize(
    "state,config,banned,action",
    [
        ("inactive", None, None, hs.HOLD),
        ("inactive", [2], None, hs.HOLD),
        ("inactive", [2, 3], None, hs.OK),
        ("active", None, [2, 3], hs.HOLD),
        ("active", [2, 3], [2], hs.HOLD),
        ("active", [2, 3, 5], [2, 3], hs.OK),
    ],
)
def test_gate_checks_persistent_and_effective_cpu_coverage(
    state, config, banned, action
) -> None:
    required = {"irqbalance_mode": "ban_cpu", "irq_cpus": [2, 3]}
    values = {**required, "irqbalance_state": state, "possible_cpus": "0-63"}
    if config is not None:
        values["config_cpus"] = config
    if banned is not None:
        values["banned_cpus"] = banned
    record = dict(verification(), verified_elements=list(values), element_values=values)
    assert gate([record], {"eno1": required})["action"] == action


@pytest.mark.parametrize("field", ["config_cpus", "banned_cpus"])
@pytest.mark.parametrize(
    "cpu, action",
    [(64, hs.HOLD), (-1, hs.HOLD), (999999, hs.HOLD), (5, hs.HOLD), (11, hs.OK)],
)
def test_gate_checks_possible_cpu_membership(field: str, cpu: int, action: str) -> None:
    required = {"irqbalance_mode": "ban_cpu", "irq_cpus": [2]}
    values = {
        **required,
        "irqbalance_state": "active",
        "possible_cpus": "0-3,8-11",
        "config_cpus": [2],
        "banned_cpus": [2],
        field: [2, cpu],
    }
    record = dict(verification(), verified_elements=list(values), element_values=values)
    assert gate([record], {"eno1": required})["action"] == action


def test_ban_cpu_verification_requires_declared_irq_cpus() -> None:
    values = {"irqbalance_state": "active", "banned_cpus": [2], "config_cpus": [2]}
    record = dict(
        verification(),
        verified_elements=list(values),
        element_values=values,
    )
    assert (
        hs.verification_failure(record, BOOT_B, {"irqbalance_mode": "ban_cpu"})
        == "ban_cpu requires declared IRQ CPUs"
    )


@pytest.mark.parametrize("possible", [None, 64, "", "0-3,bad", "0-65535"])
def test_gate_requires_possible_cpu_set_even_when_inactive(possible: object) -> None:
    required = {"irqbalance_mode": "ban_cpu", "irq_cpus": [2]}
    values = {**required, "irqbalance_state": "inactive", "config_cpus": [2]}
    if possible is not None:
        values["possible_cpus"] = possible
    record = dict(verification(), verified_elements=list(values), element_values=values)
    assert gate([record], {"eno1": required})["action"] == hs.HOLD


@pytest.mark.parametrize(
    "marker,action",
    [(None, hs.HOLD), ("unknown", hs.HOLD), ("not_applicable_inactive", hs.OK)],
)
def test_gate_requires_explicit_inactive_irq_ban_evidence(marker, action) -> None:
    required = {"irqbalance_mode": "ban_irq", "irq_cpus": [2]}
    values = {**required, "irqbalance_state": "inactive", "possible_cpus": "0-63"}
    if marker is not None:
        values["ban_proof"] = marker
    record = dict(verification(), verified_elements=list(values), element_values=values)
    assert gate([record], {"eno1": required})["action"] == action


@pytest.mark.parametrize(
    "required, proof",
    [
        ({"xps": {"0": [0, 5]}}, {}),
        (
            {"irq_cpus": [0, 5], "irqbalance_mode": "ban_irq"},
            {"irqbalance_state": "active", "banned_irqs": [42]},
        ),
        (
            {"irq_cpus": [0, 5], "irqbalance_mode": "disable"},
            {"irqbalance_enabled_state": "masked"},
        ),
    ],
)
@pytest.mark.parametrize(
    "possible,action", [(None, hs.HOLD), ("0-3,8-11", hs.HOLD), ("0-11", hs.OK)]
)
def test_gate_requires_possible_declared_cpus(
    required, proof, possible, action
) -> None:
    values = {**required, **proof}
    if possible:
        values["possible_cpus"] = possible
    record = dict(verification(), verified_elements=list(values), element_values=values)
    assert gate([record], {"eno1": required})["action"] == action


def test_canonical_value_uses_finite_qdisc_and_cc_domains() -> None:
    """Issue #1536 G5: casefolding happens only after finite-domain validation."""
    assert hs.canonical_value("qdisc", "FQ_CODEL") == "fq_codel"
    assert hs.canonical_value("congestion_control", "BBR") == "bbr"
    for key in ("qdisc", "congestion_control"):
        with pytest.raises(ValueError):
            hs.canonical_value(key, "ZzTopSecret")


@pytest.mark.parametrize("key", ["qdisc", "congestion_control"])
def test_gate_accepts_matching_legacy_driver_token(key: str) -> None:
    recorded = dict(
        verification(), verified_elements=[key], element_values={key: "vendor_mode"}
    )
    assert gate([recorded], {"eno1": {key: "Vendor_Mode"}})["action"] == hs.OK
    assert gate([recorded], {"eno1": {key: "different_mode"}})["action"] == hs.HOLD
    recorded["element_values"][key] = "bad token"
    assert gate([recorded], {"eno1": {key: "bad token"}})["action"] == hs.HOLD
    with pytest.raises(ValueError):
        hs.validated_elements({key: "vendor_mode"})


def test_coalesce_aliases_compare_canonical_values() -> None:
    assert hs.canonical_value(
        "coalesce", {"rx_frame_low": "1", "rx_frames_low": 1}
    ) == {"rx_frames_low": 1}
    with pytest.raises(ValueError, match="conflicting"):
        hs.canonical_value("coalesce", {"rx_frame_low": 2, "rx_frames_low": 1})


def test_pending_verification_survives_store_restart(tmp_path) -> None:
    from uuid import UUID

    from state_store.store import TicketStore
    from tests.test_kernel_change_approval import _claimed_store

    store, ticket, session, claim = _claimed_store(tmp_path)
    key = hs.contract_field(HOST)
    evidence = hs.evidence_field(HOST, "eno1")
    entry = {"elements": {"qdisc": "pfifo_fast"}}
    contract = {
        "version": 2,
        "host": HOST,
        "complete": True,
        "interfaces": {"eno1": entry},
    }
    fence = {"session_id": UUID(session), "epoch": 1, "claim_id": claim}
    store.update_fields(
        ticket.id,
        {key: contract},
        expected_contract_versions={key: 0},
        append_evidence={evidence: verification()},
        **fence,
    )
    transition = {"hosts": {HOST: host_record()}}
    assert (
        hs.gate_for_transition(
            transition, [HOST], store.get_ticket(ticket.id).custom_fields
        )[HOST]["action"]
        == hs.OK
    )
    store.update_fields(
        ticket.id,
        {
            key: {
                **contract,
                "interfaces": {
                    "eno1": {
                        **entry,
                        "pending_verification": True,
                        "apply_state": "applying",
                        "apply_id": "apply-1",
                    }
                },
            }
        },
        expected_contract_versions={key: 1},
        **fence,
    )
    restored = TicketStore(persist_dir=tmp_path).get_ticket(ticket.id).custom_fields
    assert restored[evidence]["records"][-1]["ok"]
    active = restored[key]["interfaces"]["eno1"]
    assert active["apply_id"] == "apply-1" and active["apply_state"] == "applying"
    decision = hs.gate_for_transition(transition, [HOST], restored)[HOST]
    assert (
        decision["action"] == hs.HOLD
        and "eno1: pending verification" in decision["reason"]
    )


def test_active_apply_transitions_require_matching_owner_and_evidence() -> None:
    from state_store.models import apply_tuning_updates

    key = hs.contract_field(HOST)
    evidence = hs.evidence_field(HOST, "eno1")
    active = {
        "elements": {"qdisc": "pfifo_fast"},
        "apply_id": "owner",
        "apply_state": "applying",
        "pending_verification": True,
    }
    contract = {
        "version": 2,
        "host": HOST,
        "complete": True,
        "interfaces": {"eno1": active},
    }
    current = apply_tuning_updates({}, {key: contract}, {key: 0}, {})

    def update(changes: dict, proof: dict, **fields: object) -> dict:
        payload = {**contract, "interfaces": {"eno1": {**active, **changes}}, **fields}
        return apply_tuning_updates(current, {key: payload}, {key: 1}, proof)[key]

    for missing in ("apply_id", "pending_verification"):
        incomplete = {k: v for k, v in active.items() if k != missing}
        with pytest.raises(ValueError, match="requires an ID and a verification hold"):
            apply_tuning_updates(
                {},
                {key: {**contract, "interfaces": {"eno1": incomplete}}},
                {key: 0},
                {},
            )
    with pytest.raises(ValueError, match="recovery requires"):
        update(
            {"finish_apply_id": "owner", "recover_apply_id": "owner"},
            {},
            reason="stopped",
        )
    with pytest.raises(ValueError, match="requires a reason"):
        update({"recover_apply_id": "owner"}, {}, reason=42)
    with pytest.raises(ValueError, match="requires a reason"):
        update({"recover_apply_id": "owner"}, {}, reason="  ")
    with pytest.raises(ValueError, match="active apply ID changed"):
        update({"finish_apply_id": "other"}, {evidence: verification()})
    with pytest.raises(ValueError, match="active apply ID changed"):
        update({"recover_apply_id": "other"}, {}, reason="stopped")
    with pytest.raises(ValueError, match="requires evidence"):
        update({"finish_apply_id": "owner"}, {})
    with pytest.raises(ValueError, match="requires a reason"):
        update({"recover_apply_id": "owner"}, {})
    with pytest.raises(ValueError, match="without evidence"):
        update(
            {"recover_apply_id": "owner"}, {evidence: verification()}, reason="stopped"
        )
    with pytest.raises(ValueError, match="original settings"):
        update(
            {"recover_apply_id": "owner", "elements": {"qdisc": "fq"}},
            {},
            reason="stopped",
        )
    with pytest.raises(ValueError, match="another apply"):
        update({"apply_id": "new"}, {})
    with pytest.raises(ValueError, match="before removal"):
        update(
            {},
            {},
            interfaces={"eno2": {"elements": {"mtu": 1500}}},
            remove_interfaces=["eno1"],
        )
    held = update(
        {"pending_verification": False, "apply_state": "awaiting_proof"},
        {evidence: verification()},
    )
    assert held["interfaces"]["eno1"] == active
    recovered = update({"recover_apply_id": "owner"}, {}, reason="old worker stopped")
    with pytest.raises(ValueError, match="active apply ID changed"):
        apply_tuning_updates(
            {key: recovered},
            {
                key: {
                    **contract,
                    "interfaces": {"eno1": {**active, "finish_apply_id": "owner"}},
                }
            },
            {key: recovered["revision"]},
            {evidence: verification()},
        )


@pytest.mark.parametrize("key", ["qdisc", "congestion_control"])
def test_recover_legacy_apply(key: str) -> None:
    from state_store.models import apply_tuning_updates

    field = hs.contract_field(HOST)
    active = {
        "elements": {key: "vendor_mode"},
        "apply_id": "owner",
        "apply_state": "applying",
        "pending_verification": True,
    }
    contract = {
        "host": HOST,
        "revision": 1,
        "version": 2,
        "complete": True,
        "interfaces": {"eno1": active},
    }

    def recover(owner: str | None, token: str) -> dict:
        item = {**active, "recover_apply_id": owner, "elements": {key: token}}
        payload = {
            **contract,
            "interfaces": {"eno1": item},
            "replace": False,
            "reason": "operator confirmed the writer stopped",
        }
        return apply_tuning_updates(
            {field: contract}, {field: payload}, {field: 1}, {}
        )[field]

    assert recover("owner", "vendor_mode")["interfaces"]["eno1"] == {
        **active,
        "apply_state": "awaiting_proof",
    }
    with pytest.raises(ValueError, match=f"invalid {key}"):
        recover("owner", "different_vendor_mode")
    with pytest.raises(ValueError, match="active apply ID changed"):
        recover("other", "vendor_mode")

    with pytest.raises(ValueError, match=f"invalid {key}"):
        recover(None, "vendor_mode")
    active["apply_state"] = "awaiting_proof"
    with pytest.raises(ValueError, match=f"invalid {key}"):
        recover("owner", "vendor_mode")
