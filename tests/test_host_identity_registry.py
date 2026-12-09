"""Ticket-scoped host handle registry and Crucible endpoint identity tests."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agents.base import AgentBase
from agents.benchmark.server import _ticket_authorizes_crucible_run
from orchestrator.handoff import _check_named_host_identities
from providers.crucible_runs import find_local_crucible_run
from providers.host_identity import (
    collect_host_candidates,
    controller_assignment_fingerprint,
    host_bindings_fingerprint,
    redact_host_identity_payload,
    redact_host_identity_text,
    register_allocated_host_bindings,
    register_discovered_host_bindings,
    resolve_app_host_reference,
    ticket_host_identity_addresses,
)
from providers.skills.crucible import (
    extract_crucible_endpoint_identities,
    resolve_crucible_runfile_host_refs,
)


def _provenance(*, run_id: str = "00000000-0000-0000-0000-000000000001") -> dict:
    return {
        "source": "crucible_get_local_run_metadata",
        "source_id": f"crucible:controller.example:{run_id}",
        "controller": "controller.example",
        "run_id": run_id,
        "run_path": f"/var/lib/crucible/run/iperf--2026-12-03_05:11:06_UTC--{run_id}",
        "digest": "a" * 64,
    }


def _safe_metadata() -> dict:
    return {
        "endpoints": [
            {
                "type": "remotehosts",
                "remotes": [
                    {
                        "engines": [{"role": "client"}],
                        "config": {"host": "client.example.test"},
                    },
                    {
                        "engines": [{"role": "server"}],
                        "config": {"host": "server.example.test"},
                    },
                ],
            }
        ]
    }


def test_controller_assignment_fingerprint_covers_each_selection_field():
    baseline = {
        "custom_fields": {
            "crucible_controller_context": {"host": "controller.example"},
            "ssh_hardware_ips": {"controller": "198.51.100.10"},
            "assigned_hardware_ips": {"controller": "controller.example"},
        }
    }
    original = controller_assignment_fingerprint(baseline)
    for field, value in (
        ("crucible_controller_context", {"host": "other.example"}),
        ("ssh_hardware_ips", {"controller": "198.51.100.11"}),
        ("assigned_hardware_ips", {"controller": "other.example"}),
    ):
        changed = json.loads(json.dumps(baseline))
        changed["custom_fields"][field] = value
        assert controller_assignment_fingerprint(changed) != original


def test_extract_crucible_endpoint_identities_requires_explicit_roles_and_hosts():
    endpoints, error = extract_crucible_endpoint_identities(_safe_metadata())
    assert error is None
    assert endpoints == [
        {"host": "client.example.test", "roles": ["client"]},
        {"host": "server.example.test", "roles": ["server"]},
    ]

    missing = {"run_id": "00000000-0000-0000-0000-000000000001"}
    endpoints, error = extract_crucible_endpoint_identities(missing)
    assert endpoints == []
    assert "does not include endpoint identities" in error

    ambiguous = _safe_metadata()
    ambiguous["endpoints"][0]["remotes"][0]["engines"] = []
    endpoints, error = extract_crucible_endpoint_identities(ambiguous)
    assert endpoints == []
    assert "no authoritative role" in error


def test_discovered_bindings_are_stable_and_fail_on_stale_provenance():
    endpoints, error = extract_crucible_endpoint_identities(_safe_metadata())
    assert error is None
    bindings, error = register_discovered_host_bindings(
        {"H1": {"host": "controller.example", "roles": ["controller"]}},
        endpoints,
        provenance=_provenance(),
    )
    assert error is None
    assert set(bindings) == {"H1", "H2", "H3"}
    assert bindings["H2"]["roles"] == ["client"]
    assert bindings["H3"]["roles"] == ["server"]
    assert "host" not in json.loads(
        json.dumps({"host_ref": "H2", "roles": bindings["H2"]["roles"]})
    )

    repeated, error = register_discovered_host_bindings(
        bindings,
        endpoints,
        provenance=_provenance(),
    )
    assert error is None
    assert repeated == bindings

    stale_provenance = {**_provenance(), "digest": "b" * 64}
    stale, error = register_discovered_host_bindings(
        bindings,
        endpoints,
        provenance=stale_provenance,
    )
    assert stale is None
    assert "conflicting or stale" in error


def test_candidate_refs_remain_stable_after_registry_is_extended():
    old_host = "u37-h14.example.test"
    ticket = {
        "description": f"Reuse {old_host} as the server.",
        "custom_fields": {
            "host_bindings": {
                "H1": {"host": "controller.example", "roles": ["controller"]},
                "H7": {"host": old_host, "source": "description"},
                "H9": {
                    "host": "client.example.test",
                    "source": "crucible_run_metadata",
                    "roles": ["client"],
                    "provenance": _provenance(),
                },
            }
        },
    }
    candidates = collect_host_candidates(ticket)
    assert candidates[0]["host"] == old_host
    assert candidates[0]["ref"] == "H7"

    ticket["description"] += " Add u37-h16.example.test as the client."
    candidates = collect_host_candidates(ticket)
    assert [(item["host"], item["ref"]) for item in candidates] == [
        (old_host, "H7"),
        ("u37-h16.example.test", "H10"),
    ]


def test_app_owned_resolution_rejects_unknown_handles_roles_and_shorthand():
    bindings = {
        "H1": {"host": "controller.example.test", "roles": ["controller"]},
        "H2": {"host": "client.example.test", "roles": ["client"]},
    }
    assert resolve_app_host_reference("H2", bindings, role="client") == (
        "client.example.test",
        None,
    )
    assert resolve_app_host_reference("H99", bindings)[0] is None
    assert (
        "not bound to role"
        in resolve_app_host_reference("H2", bindings, role="server")[1]
    )
    assert resolve_app_host_reference("h16", bindings)[0] is None
    assert resolve_app_host_reference("invented.example.test", {})[0] is None
    assert resolve_app_host_reference(
        "client.example.test", bindings, role="client"
    ) == ("client.example.test", None)
    literal, error = resolve_app_host_reference(
        "client.example.test", bindings, role="server"
    )
    assert literal is None
    assert "not bound to role" in error
    unbound, error = resolve_app_host_reference(
        "unbound.example.test",
        {},
        role="controller",
        allow_exact_hosts={"unbound.example.test"},
    )
    assert unbound is None
    assert "no authoritative role binding" in error
    assert resolve_app_host_reference(
        "controller.example.test", {}, allow_exact_hosts={"controller.example.test"}
    ) == ("controller.example.test", None)


def test_trusted_host_sources_exclude_model_writable_allocation_fields():
    ticket = {
        "summary": "Target host.example.test",
        "custom_fields": {
            "assigned_hardware_ips": {"controller": "invented.example.test"},
            "ssh_hardware_ips": {"controller": "also-invented.example.test"},
            "host_bindings": {
                "H1": {
                    "host": "bound.example.test",
                    "roles": ["controller"],
                }
            },
        },
    }
    assert ticket_host_identity_addresses(ticket) == {
        "host.example.test",
        "bound.example.test",
    }


def test_host_redaction_changes_identity_fields_and_preserves_network_data():
    result = redact_host_identity_payload(
        {
            "host": "10.0.0.1",
            "interfaces": [
                {
                    "name": "ens5",
                    "ip_address": "10.0.0.1",
                    "cidr": "10.0.0.1/24",
                }
            ],
            "stdout": "Connected to 10.0.0.1/24; next hop 10.0.0.10:8000",
            "runfile_text": '{"host":"10.0.0.1"}',
        },
        {
            "10.0.0.1": "host_ref:H1",
        },
    )
    assert result == {
        "host": "host_ref:H1",
        "interfaces": [
            {
                "name": "ens5",
                "ip_address": "10.0.0.1",
                "cidr": "10.0.0.1/24",
            }
        ],
        "stdout": "Connected to 10.0.0.1/24; next hop 10.0.0.10:8000",
        "runfile_text": '{"host":"10.0.0.1"}',
    }


def test_host_identity_text_replacement_requires_an_exact_address():
    assert (
        redact_host_identity_text("2001:db8::1", {"2001:db8::1": "host_ref:H1"})
        == "host_ref:H1"
    )
    assert (
        redact_host_identity_text("2001:db8::1:2", {"2001:db8::1": "host_ref:H1"})
        == "2001:db8::1:2"
    )
    assert (
        redact_host_identity_text("10.0.0.1/24", {"10.0.0.1": "host_ref:H1"})
        == "10.0.0.1/24"
    )


def test_discovered_identities_reuse_existing_handle_and_merge_provenance():
    existing = {
        "H1": {
            "host": "controller.example",
            "roles": ["controller"],
            "provenance": {"source": "resource_allocation"},
        },
        "H2": {"host": "client.example.test", "roles": ["client"]},
    }
    endpoints = [
        {"host": "client.example.test", "roles": ["server"]},
        {"host": "new.example.test", "roles": ["client"]},
    ]
    bindings, error = register_discovered_host_bindings(
        existing,
        endpoints,
        provenance=_provenance(),
    )
    assert error is None
    assert set(bindings) == {"H1", "H2", "H3"}
    assert bindings["H2"]["roles"] == ["client", "server"]
    assert (
        bindings["H2"]["discovery_provenance"][0]["source_id"]
        == (_provenance()["source_id"])
    )
    assert bindings["H2"]["discovery_provenance"][0]["endpoint_manifest"] == [
        {"host": "client.example.test", "roles": ["server"]},
        {"host": "new.example.test", "roles": ["client"]},
    ]
    assert bindings["H3"]["roles"] == ["client"]

    repeated, error = register_discovered_host_bindings(
        bindings,
        endpoints,
        provenance=_provenance(),
    )
    assert error is None
    assert repeated == bindings


def test_discovered_roles_cannot_merge_endpoint_with_controller_handle():
    bindings, error = register_discovered_host_bindings(
        {"H1": {"host": "shared.example.test", "roles": ["controller"]}},
        [{"host": "shared.example.test", "roles": ["client"]}],
        provenance=_provenance(),
    )
    assert bindings is None
    assert "conflict" in error


def test_discovery_reuses_existing_allocation_ssh_identity():
    existing = {
        "H1": {
            "host": "10.0.0.11",
            "ssh_host": "198.51.100.11",
            "roles": ["client"],
        }
    }
    bindings, error = register_discovered_host_bindings(
        existing,
        [{"host": "198.51.100.11", "roles": ["client"]}],
        provenance=_provenance(),
    )
    assert error is None
    assert set(bindings) == {"H1"}
    assert bindings["H1"]["roles"] == ["client"]


def test_allocation_reuses_existing_discovered_identity_alias():
    existing = {
        "H1": {
            "host": "198.51.100.11",
            "roles": ["client"],
        }
    }
    bindings, error = register_allocated_host_bindings(
        existing,
        [
            {
                "host": "10.0.0.11",
                "ssh_host": "198.51.100.11",
                "roles": ["client"],
            }
        ],
        provenance={
            "source": "resource_allocation",
            "source_id": "resource:aws:i-abc",
            "digest": "a" * 64,
        },
    )
    assert error is None
    assert set(bindings) == {"H1"}
    assert bindings["H1"]["roles"] == ["client"]
    assert bindings["H1"]["host"] == "10.0.0.11"
    assert bindings["H1"]["ssh_host"] == "198.51.100.11"
    assert "198.51.100.11" in bindings["H1"]["identity_aliases"]


@pytest.mark.parametrize("mutation", ["host", "roles", "missing_endpoint"])
def test_discovery_idempotence_rejects_corrected_or_incomplete_source(
    mutation,
):
    endpoints, error = extract_crucible_endpoint_identities(_safe_metadata())
    assert error is None
    bindings, error = register_discovered_host_bindings(
        {}, endpoints, provenance=_provenance()
    )
    assert error is None
    client_ref = next(
        ref
        for ref, binding in bindings.items()
        if binding["host"] == "client.example.test"
    )
    server_ref = next(
        ref
        for ref, binding in bindings.items()
        if binding["host"] == "server.example.test"
    )
    if mutation == "host":
        bindings[client_ref]["host"] = "corrected-client.example.test"
    elif mutation == "roles":
        bindings[client_ref]["roles"] = ["server"]
    else:
        del bindings[server_ref]

    retried, error = register_discovered_host_bindings(
        bindings, endpoints, provenance=_provenance()
    )
    assert retried is None
    assert "no longer" in error or "missing" in error


def test_provider_allocations_register_role_and_ssh_identities_stably():
    import agents.resource.server as resource_server

    fields = {
        "required_hosts": [
            {"roles": ["client"]},
            {"roles": ["server"]},
        ]
    }
    selection = {
        "instance_specs": [
            {"role": "client", "count": 1},
            {"role": "server", "count": 1},
        ]
    }
    endpoints, error = resource_server._allocated_endpoint_identities(
        fields,
        ["198.51.100.10", "198.51.100.11"],
        "aws",
        selection,
        {
            "ip_mapping": {
                "198.51.100.10": "10.0.0.10",
                "198.51.100.11": "10.0.0.11",
            }
        },
    )
    assert error is None
    assert endpoints == [
        {"host": "10.0.0.10", "roles": ["client"], "ssh_host": "198.51.100.10"},
        {"host": "10.0.0.11", "roles": ["server"], "ssh_host": "198.51.100.11"},
    ]

    digest = host_bindings_fingerprint({"endpoints": endpoints})
    provenance = {
        "source": "resource_allocation",
        "source_id": "resource:aws:i-123,i-456",
        "provider": "aws",
        "reservation_id": "i-123,i-456",
        "digest": digest,
    }
    bindings, error = register_allocated_host_bindings(
        {"H1": {"host": "controller.example.test", "roles": ["controller"]}},
        endpoints,
        provenance=provenance,
    )
    assert error is None
    assert list(bindings) == ["H1", "H2", "H3"]
    assert bindings["H2"]["host"] == "10.0.0.10"
    assert bindings["H2"]["ssh_host"] == "198.51.100.10"
    assert bindings["H2"]["roles"] == ["client"]
    assert bindings["H3"]["roles"] == ["server"]
    assert "198.51.100.10" in ticket_host_identity_addresses(
        {"custom_fields": {"host_bindings": bindings}}
    )

    repeated, error = register_allocated_host_bindings(
        bindings, endpoints, provenance=provenance
    )
    assert error is None
    assert repeated == bindings
    assert resolve_app_host_reference(
        "H2", bindings, role="client", identity_field="ssh_host"
    ) == ("198.51.100.10", None)
    assert (
        resolve_app_host_reference(
            "H2", bindings, role="server", identity_field="ssh_host"
        )[0]
        is None
    )


def test_separate_reservation_batches_register_their_matching_ticket_roles():
    import agents.resource.server as resource_server

    ticket_fields = {
        "required_hosts": [
            {"roles": ["controller"]},
            {"roles": ["client"]},
        ]
    }
    controller_endpoints, error = resource_server._allocated_endpoint_identities(
        ticket_fields,
        ["controller.example.test"],
        "aws",
        {"instance_specs": [{"role": "controller", "count": 1}]},
        {},
    )
    assert error is None
    first, error = register_allocated_host_bindings(
        {},
        controller_endpoints,
        provenance={
            "source": "resource_allocation",
            "source_id": "resource:aws:i-controller",
            "digest": "a" * 64,
        },
    )
    assert error is None
    ticket_fields["host_bindings"] = first

    client_endpoints, error = resource_server._allocated_endpoint_identities(
        ticket_fields,
        ["client.example.test"],
        "aws",
        {"instance_specs": [{"role": "client", "count": 1}]},
        {},
    )
    assert error is None
    combined, error = register_allocated_host_bindings(
        first,
        client_endpoints,
        provenance={
            "source": "resource_allocation",
            "source_id": "resource:aws:i-client",
            "digest": "b" * 64,
        },
    )
    assert error is None
    assert combined["H1"]["roles"] == ["controller"]
    assert combined["H2"]["roles"] == ["client"]


def test_provider_role_counts_cannot_overfill_or_omit_required_roles():
    import agents.resource.server as resource_server

    endpoints, error = resource_server._allocated_endpoint_identities(
        {
            "required_hosts": [
                {"roles": ["controller"]},
                {"roles": ["client"]},
            ]
        },
        ["controller-a.example.test", "controller-b.example.test"],
        "aws",
        {"instance_specs": [{"role": "controller", "count": 2}]},
        {},
    )
    assert endpoints == []
    assert "remaining ticket requirements" in error

    endpoints, error = resource_server._allocated_endpoint_identities(
        {
            "required_hosts": [
                {"roles": ["controller"]},
                {"roles": ["client"]},
            ]
        },
        ["controller-a.example.test", "controller-b.example.test"],
        "aws",
        {
            "instance_specs": [
                {"role": "controller", "count": 1},
                {"role": "server", "count": 1},
            ]
        },
        {},
    )
    assert endpoints == []
    assert "do not match the remaining ticket requirements" in error


def test_provider_keeps_one_co_located_multi_role_requirement_on_one_host():
    import agents.resource.server as resource_server

    endpoints, error = resource_server._allocated_endpoint_identities(
        {"required_hosts": [{"roles": ["client", "server"]}]},
        ["combined.example.test"],
        "aws",
        {"instance_specs": [{"role": "client", "count": 1}]},
        {},
    )
    assert error is None
    assert endpoints == [
        {"host": "combined.example.test", "roles": ["client", "server"]}
    ]


def test_unordered_provider_cannot_assign_distinct_roles_by_list_position():
    import agents.resource.server as resource_server

    endpoints, error = resource_server._allocated_endpoint_identities(
        {
            "required_hosts": [
                {"roles": ["controller"]},
                {"roles": ["client"]},
            ]
        },
        ["client-node.example.test", "controller-node.example.test"],
        "generic",
        # A generic selection field has no documented relationship to result
        # order, even if it happens to use an instance_specs-like shape.
        {"instance_specs": [{"role": "controller"}, {"role": "client"}]},
        {},
    )
    assert endpoints == []
    assert "explicit provider role mapping is required" in error


def test_unordered_provider_accepts_same_roles_or_one_role_bound_host():
    import agents.resource.server as resource_server

    same_role_endpoints, error = resource_server._allocated_endpoint_identities(
        {
            "required_hosts": [
                {"roles": ["client"]},
                {"roles": ["client"]},
            ]
        },
        ["second-client.example.test", "first-client.example.test"],
        "generic",
        {},
        {},
    )
    assert error is None
    assert [item["roles"] for item in same_role_endpoints] == [
        ["client"],
        ["client"],
    ]

    one_host, error = resource_server._allocated_endpoint_identities(
        {"required_hosts": [{"roles": ["server"]}]},
        ["only-server.example.test"],
        "generic",
        {},
        {},
    )
    assert error is None
    assert one_host == [{"host": "only-server.example.test", "roles": ["server"]}]


def test_quads_role_order_requires_the_validated_host_list_to_match_result():
    import agents.resource.server as resource_server

    fields = {
        "required_hosts": [
            {"roles": ["controller"]},
            {"roles": ["client"]},
        ]
    }
    selection = {
        "hostnames": ["controller-node.example.test", "client-node.example.test"]
    }
    endpoints, error = resource_server._allocated_endpoint_identities(
        fields,
        ["controller-node.example.test", "client-node.example.test"],
        "quads",
        selection,
        {},
    )
    assert error is None
    assert [item["roles"] for item in endpoints] == [["controller"], ["client"]]

    endpoints, error = resource_server._allocated_endpoint_identities(
        fields,
        ["client-node.example.test", "controller-node.example.test"],
        "quads",
        selection,
        {},
    )
    assert endpoints == []
    assert "explicit provider role mapping is required" in error


@pytest.mark.asyncio
async def test_review_controller_tool_resolves_ticket_handle_to_assigned_identity(
    monkeypatch,
):
    import agents.review.server as review_server

    adapter = object()
    ticket = {
        "id": "PERF-1490-REVIEW",
        "custom_fields": {
            "assigned_hardware_ips": {"controller": "10.0.0.5"},
            "ssh_hardware_ips": {"controller": "198.51.100.5"},
            "host_bindings": {
                "H1": {
                    "host": "10.0.0.5",
                    "ssh_host": "198.51.100.5",
                    "roles": ["controller"],
                },
                "H2": {
                    "host": "10.0.0.20",
                    "ssh_host": "198.51.100.20",
                    "roles": ["server"],
                },
            },
        },
    }
    monkeypatch.setattr(
        review_server,
        "_ticket",
        ticket,
    )
    monkeypatch.setattr(review_server, "_crucible_mcp", adapter)

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return ticket

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, _url):
            return Response()

    monkeypatch.setattr(
        review_server, "AuditedAsyncHTTPClient", lambda **_kwargs: Client()
    )

    assert await review_server._review_adapter("H1") == (adapter, None)
    rejected, error = await review_server._review_adapter("H2")
    assert rejected is None
    assert "controller" in error


@pytest.mark.asyncio
async def test_review_controller_resolution_refreshes_corrected_mapping(monkeypatch):
    import agents.review.server as review_server

    old_ticket = {
        "id": "PERF-1490",
        "custom_fields": {
            "assigned_hardware_ips": {"controller": "old-controller.example"},
            "host_bindings": {
                "H1": {
                    "host": "old-controller.example",
                    "roles": ["controller"],
                }
            },
        },
    }
    fresh_ticket = {
        "id": "PERF-1490",
        "custom_fields": {
            "assigned_hardware_ips": {"controller": "new-controller.example"},
            "host_bindings": {
                "H1": {
                    "host": "new-controller.example",
                    "roles": ["controller"],
                    "provenance": {"source": "authorized_user_correction"},
                }
            },
        },
    }

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return fresh_ticket

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, _url):
            return Response()

    class Adapter:
        def __init__(self, controller):
            self.controller = controller

    monkeypatch.setenv("TICKET_ID", "PERF-1490")
    monkeypatch.setattr(review_server, "_ticket", old_ticket)
    monkeypatch.setattr(
        review_server,
        "_crucible_mcp",
        Adapter("old-controller.example"),
    )
    monkeypatch.setattr(
        review_server, "AuditedAsyncHTTPClient", lambda **_kwargs: Client()
    )
    monkeypatch.setattr(
        review_server.CrucibleMCPAdapter,
        "from_config",
        lambda **kwargs: Adapter(kwargs["controller"]),
    )

    adapter, error = await review_server._review_adapter("H1")

    assert error is None
    assert adapter.controller == "new-controller.example"
    assert review_server._ticket == fresh_ticket


def test_crucible_runfile_refs_resolve_by_role_without_mutating_input():
    ticket = {
        "custom_fields": {
            "host_bindings": {
                "H2": {
                    "host": "client.example.test",
                    "roles": ["client"],
                    "source": "crucible_run_metadata",
                    "provenance": _provenance(),
                },
                "H3": {
                    "host": "server.example.test",
                    "roles": ["server"],
                    "source": "crucible_run_metadata",
                    "provenance": _provenance(),
                },
            }
        }
    }
    run_file = {
        "endpoints": [
            {
                "type": "remotehosts",
                "remotes": [
                    {
                        "engines": [{"role": "client"}],
                        "config": {"host_ref": "H2"},
                    },
                    {
                        "engines": [{"role": "server"}],
                        "config": {"host_ref": "H3"},
                    },
                ],
            }
        ]
    }
    resolved, error = resolve_crucible_runfile_host_refs(run_file, ticket)
    assert error is None
    assert resolved["endpoints"][0]["remotes"][0]["config"] == {
        "host": "client.example.test"
    }
    assert run_file["endpoints"][0]["remotes"][0]["config"] == {"host_ref": "H2"}

    run_file["endpoints"][0]["remotes"][0]["engines"] = [{"role": "server"}]
    resolved, error = resolve_crucible_runfile_host_refs(run_file, ticket)
    assert resolved is None
    assert "not bound to role" in error


def test_crucible_runfile_refs_fail_closed_for_unbound_h16_and_ambiguous_roles():
    ticket = {
        "custom_fields": {
            "host_bindings": {
                "H1": {
                    "host": "controller.example.test",
                    "roles": ["controller"],
                }
            },
            "ssh_hardware_ips": {"controller": "controller.example.test"},
        }
    }
    run_file = {
        "endpoints": [
            {
                "type": "remotehosts",
                "remotes": [
                    {
                        "engines": [{"role": "client"}],
                        "config": {"host": "h16"},
                    }
                ],
            }
        ]
    }
    resolved, error = resolve_crucible_runfile_host_refs(run_file, ticket)
    assert resolved is None
    assert "unknown host_ref" in error

    run_file["endpoints"][0]["remotes"][0]["config"] = {"host_ref": "H1"}
    resolved, error = resolve_crucible_runfile_host_refs(run_file, ticket)
    assert resolved is None
    assert "not bound to role" in error


def test_controller_only_handoff_keeps_discovered_endpoints_unallocated():
    run_id = "00000000-0000-0000-0000-000000000001"
    ticket = {
        "custom_fields": {
            "assigned_hardware_ips": {"controller": "controller.example.test"},
            "required_hosts": [
                {"roles": ["client"], "host_ref": "H2"},
                {"roles": ["server"], "host_ref": "H3"},
            ],
            "host_bindings": {
                "H2": {
                    "host": "client.example.test",
                    "roles": ["client"],
                    "provenance": {
                        **_provenance(run_id=run_id),
                        "controller": "controller.example.test",
                    },
                },
                "H3": {
                    "host": "server.example.test",
                    "roles": ["server"],
                    "provenance": {
                        **_provenance(run_id=run_id),
                        "controller": "controller.example.test",
                    },
                },
            },
        }
    }
    assert _check_named_host_identities(ticket) == (True, "")
    ticket["custom_fields"]["required_hosts"][0]["roles"] = ["server"]
    ok, message = _check_named_host_identities(ticket)
    assert not ok
    assert "role provenance" in message


def test_shared_host_catalog_discloses_refs_but_not_identities():
    ticket = {
        "custom_fields": {
            "host_bindings": {
                "H2": {
                    "host": "client.example.test",
                    "roles": ["client"],
                    "provenance": {"source": "crucible_get_local_run_metadata"},
                }
            }
        }
    }
    messages = AgentBase._attach_host_reference_catalog(
        [{"role": "user", "content": "Run the workload."}], ticket
    )
    assert "H2" in messages[0]["content"]
    assert "host_ref:H<n>" in messages[0]["content"]
    assert "client.example.test" not in messages[0]["content"]


def test_run_registry_authorization_uses_ticket_context_or_human_authored_text():
    run_id = "iperf--2026-12-03_05:11:06_UTC--prior"
    ticket = {"custom_fields": {"run_id": run_id}}
    assert not _ticket_authorizes_crucible_run(ticket, run_id)
    assert _ticket_authorizes_crucible_run(
        {"description": f"Reuse the earlier run {run_id}."}, run_id
    )
    assert not _ticket_authorizes_crucible_run(
        {
            "custom_fields": {
                "benchmark_result": {"crucible_mcp_job_id": run_id},
                "execution_plan": {"run_ids": [run_id]},
            }
        },
        run_id,
    )
    assert not _ticket_authorizes_crucible_run(
        {"comments": [{"author": "benchmark-agent", "body": run_id}]}, run_id
    )


@pytest.mark.asyncio
async def test_benchmark_controller_refresh_rebinds_cached_crucible_adapter(
    monkeypatch,
):
    import agents.benchmark.server as benchmark_server
    import agents.server_utils

    cached = {
        "id": "PERF-REFRESH-CONTROLLER",
        "status": "executing_benchmark",
        "custom_fields": {
            "assigned_hardware_ips": {"controller": "old-controller.example"},
            "host_bindings": {
                "H1": {"host": "old-controller.example", "roles": ["controller"]}
            },
        },
    }
    fresh = {
        "id": cached["id"],
        "status": "executing_benchmark",
        "custom_fields": {
            "assigned_hardware_ips": {"controller": "new-controller.example"},
            "host_bindings": {
                "H1": {"host": "new-controller.example", "roles": ["controller"]}
            },
        },
    }
    monkeypatch.setenv("TICKET_ID", cached["id"])
    monkeypatch.setattr(benchmark_server, "_ticket", cached)

    class Adapter:
        def __init__(self, controller):
            self.controller = controller

    monkeypatch.setattr(
        benchmark_server, "_crucible_mcp", Adapter("old-controller.example")
    )
    monkeypatch.setattr(
        agents.server_utils,
        "assert_ticket_active",
        AsyncMock(return_value=fresh),
    )
    created = []
    monkeypatch.setattr(
        benchmark_server.CrucibleMCPAdapter,
        "from_config",
        lambda **kwargs: created.append(kwargs) or Adapter(kwargs["controller"]),
    )

    controller, error = await benchmark_server._refresh_controller_for_tool("H1")

    assert error is None
    assert controller == "new-controller.example"
    assert benchmark_server._ticket == fresh
    assert benchmark_server._crucible_mcp.controller == "new-controller.example"
    assert created == [
        {
            "controller": "new-controller.example",
            "ticket_id": cached["id"],
            "agent_id": "benchmark-agent",
        }
    ]


class _LocalRunsMCP:
    def __init__(self, pages: list[dict]) -> None:
        self.pages = pages
        self.offsets: list[int] = []

    async def call_tool(self, name: str, arguments: dict) -> str:
        assert name == "list_local_runs"
        self.offsets.append(arguments["offset"])
        return json.dumps(self.pages[len(self.offsets) - 1])


@pytest.mark.asyncio
async def test_run_path_uses_exact_authoritative_id_across_realistic_pagination():
    run_id = "0dd5b9cc-e20a-4b7d-952b-d52eda790f29"
    run_path = (
        "/var/lib/crucible/run/"
        "iperf--2026-12-03_05:11:06_UTC--0dd5b9cc-e20a-4b7d-952b-d52eda790f29"
    )
    adapter = _LocalRunsMCP(
        [
            {
                "runs": [{"run_id": "other", "path": "/run/other"}],
                "complete": False,
                "next_offset": 1000,
            },
            {
                "runs": [{"run_id": run_id, "path": run_path}],
                "complete": True,
                "next_offset": None,
            },
        ]
    )
    run, error = await find_local_crucible_run(adapter, run_id)
    assert error is None
    assert run == {"run_id": run_id, "path": run_path}
    assert adapter.offsets == [0, 1000]


@pytest.mark.asyncio
async def test_local_run_listing_fails_closed_when_incomplete_or_ambiguous():
    run_id = "0dd5b9cc-e20a-4b7d-952b-d52eda790f29"
    incomplete = _LocalRunsMCP(
        [
            {
                "runs": [{"run_id": run_id, "path": "/run/iperf--x--" + run_id}],
                "complete": False,
                "next_offset": 0,
            }
        ]
    )
    run, error = await find_local_crucible_run(incomplete, run_id)
    assert run is None
    assert "incomplete" in error

    ambiguous = _LocalRunsMCP(
        [
            {
                "runs": [
                    {"run_id": run_id, "path": "/run/a--" + run_id},
                    {"run_id": run_id, "path": "/run/b--" + run_id},
                ],
                "complete": True,
                "next_offset": None,
            }
        ]
    )
    run, error = await find_local_crucible_run(ambiguous, run_id)
    assert run is None
    assert "multiple local runs" in error


@pytest.mark.asyncio
async def test_missing_run_id_is_not_guessed_from_directory_name():
    run_id = "0dd5b9cc-e20a-4b7d-952b-d52eda790f29"
    adapter = _LocalRunsMCP(
        [
            {
                "runs": [
                    {
                        "run_id": None,
                        "path": f"/run/iperf--2026-12-03--{run_id}",
                    }
                ],
                "complete": True,
                "next_offset": None,
            }
        ]
    )
    run, error = await find_local_crucible_run(adapter, run_id)
    assert run is None
    assert "not found" in error


@pytest.mark.asyncio
@pytest.mark.asyncio
async def test_model_facing_ticket_update_tool_cannot_write_host_registry():
    from agents.chat.tools import _update_ticket_fields

    client = AsyncMock()
    result = json.loads(
        await _update_ticket_fields(
            client,
            "http://state-store",
            {},
            {
                "ticket_id": "PERF-1490",
                "fields": {
                    "host_bindings": {"H1": {"host": "agent-invented.example.test"}}
                },
            },
        )
    )
    assert "application-owned" in result["error"]
    client.patch.assert_not_awaited()
    client.get.assert_not_awaited()


class _FakeSSH:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    async def run(self, host: str, command: str, timeout: int = 15):
        self.calls.append((host, command))
        stdout = (
            "SSH_OK" if command == "echo SSH_OK" else "node.example.test\nRHEL\n2\n4"
        )
        return SimpleNamespace(exit_code=0, stdout=stdout, stderr="")


@pytest.mark.asyncio
async def test_infra_tools_resolve_handles_redact_results_and_keep_explicit_hosts(
    monkeypatch,
):
    from agents.infra import server

    ticket = {
        "id": "PERF-1490",
        "status": "executing_benchmark",
        "custom_fields": {
            "directives": {"harness": "benchmark-runner"},
            "assigned_hardware_ips": {"controller": "controller.example.test"},
            "host_bindings": {
                "H1": {
                    "host": "controller.example.test",
                    "roles": ["controller"],
                },
                "H2": {
                    "host": "node.example.test",
                    "roles": ["client"],
                },
            },
        },
    }
    fake_ssh = _FakeSSH()
    monkeypatch.setattr(server, "_ssh", fake_ssh)
    monkeypatch.setattr(server, "_ticket_id", ticket["id"])
    monkeypatch.setattr(server, "_assert_ticket_active", AsyncMock(return_value=ticket))

    result = json.loads(await server.check_hosts(["host_ref:H2"]))
    assert fake_ssh.calls[0][0] == "node.example.test"
    assert result["reachable"] == ["host_ref:H2"]
    assert "host_ref:H2" in result["results"]
    assert result["results"]["host_ref:H2"]["system_info"].startswith(
        "node.example.test\n"
    )

    fake_ssh.calls.clear()
    result = json.loads(await server.check_hosts(["node.example.test"]))
    assert fake_ssh.calls[0][0] == "node.example.test"
    assert "host_ref:H2" in json.dumps(result)

    fake_ssh.calls.clear()
    result = json.loads(await server.check_hosts(["h16"]))
    assert result["reason_code"] == "ambiguous_host_reference_syntax"
    assert fake_ssh.calls == []


@pytest.mark.asyncio
async def test_provisioning_tools_resolve_handle_and_preserve_explicit_host(
    monkeypatch,
):
    from agents.provisioning import server

    ticket = {
        "id": "PERF-1490",
        "custom_fields": {
            "host_bindings": {
                "H2": {
                    "host": "client.example.test",
                    "ssh_host": "client-ssh.example.test",
                    "roles": ["client"],
                }
            }
        },
    }
    monkeypatch.setenv("TICKET_ID", ticket["id"])
    monkeypatch.setattr(server, "assert_ticket_active", AsyncMock(return_value=ticket))
    monkeypatch.setattr(server, "_ensure_init", AsyncMock())
    gathered: list[list[str]] = []

    async def gather(hosts, _operation, *_args):
        gathered.append(list(hosts))
        return {host: {"host": host, "status": "success"} for host in hosts}

    monkeypatch.setattr(server, "_gather_for_hosts", gather)

    via_ref = json.loads(await server.check_host_prerequisites(["host_ref:H2"]))
    explicit = json.loads(
        await server.check_host_prerequisites(["client-ssh.example.test"])
    )

    assert gathered == [
        ["client-ssh.example.test"],
        ["client-ssh.example.test"],
    ]
    assert via_ref["results"]["host_ref:H2"]["host"] == "host_ref:H2"
    assert explicit["results"]["client-ssh.example.test"]["host"] == (
        "client-ssh.example.test"
    )
    assert via_ref["results"]["host_ref:H2"]["status"] == "success"


@pytest.mark.asyncio
async def test_resource_validate_host_resolves_handle_before_ssh(monkeypatch):
    from agents.resource import server

    ticket = {
        "id": "PERF-1490",
        "custom_fields": {
            "host_bindings": {
                "H2": {
                    "host": "client.example.test",
                    "ssh_host": "client-ssh.example.test",
                    "roles": ["client"],
                }
            }
        },
    }
    monkeypatch.setenv("TICKET_ID", ticket["id"])
    monkeypatch.setattr(server, "assert_ticket_active", AsyncMock(return_value=ticket))
    monkeypatch.setattr(server, "_ensure_init", AsyncMock())

    class FakeSSH:
        def __init__(self):
            self.hosts: list[str] = []

        async def run(self, host, command, *, timeout):
            self.hosts.append(host)
            if "SSH_OK" in command:
                return SimpleNamespace(exit_code=0, stdout="SSH_OK", stderr="")
            if command.startswith("hostname -f"):
                return SimpleNamespace(
                    exit_code=0,
                    stdout="client-ssh.example.test\nRHEL 9\n8\n32\n",
                    stderr="",
                )
            return SimpleNamespace(exit_code=0, stdout="", stderr="")

    fake_ssh = FakeSSH()
    monkeypatch.setattr(server, "_ssh", fake_ssh)
    result = json.loads(await server.validate_host("host_ref:H2"))

    assert fake_ssh.hosts
    assert set(fake_ssh.hosts) == {"client-ssh.example.test"}
    assert result["host"] == "host_ref:H2"
    assert result["fqdn"] == "host_ref:H2"


@pytest.mark.asyncio
async def test_controller_to_endpoint_ssh_is_rejected(monkeypatch):
    from agents.infra import server

    ticket = {
        "id": "PERF-1490",
        "custom_fields": {
            "directives": {"harness": "crucible", "endpoint_type": "remotehosts"},
            "assigned_hardware_ips": {"controller": "controller.example.test"},
            "host_bindings": {
                "H1": {
                    "host": "controller.example.test",
                    "roles": ["controller"],
                },
                "H2": {
                    "host": "server.example.test",
                    "roles": ["server"],
                    "provenance": {"source": "crucible_get_local_run_metadata"},
                },
            },
        },
    }
    fake_ssh = _FakeSSH()
    monkeypatch.setattr(server, "_ssh", fake_ssh)
    monkeypatch.setattr(server, "_ticket_id", ticket["id"])
    monkeypatch.setattr(server, "_assert_ticket_active", AsyncMock(return_value=ticket))

    result = json.loads(
        await server.verify_ssh_path("controller.example.test", "host_ref:H2")
    )
    assert result["reason_code"] == "controller_endpoint_ssh_owned_by_crucible"
    assert fake_ssh.calls == []


@pytest.mark.asyncio
async def test_controller_endpoint_ssh_policy_does_not_apply_to_kube_burner(
    monkeypatch,
):
    from agents.infra import server

    ticket = {
        "id": "PERF-1490",
        "custom_fields": {
            "directives": {"harness": "kube-burner", "endpoint_type": "kube"},
            "host_bindings": {
                "H1": {
                    "host": "controller.example.test",
                    "roles": ["controller"],
                },
                "H2": {
                    "host": "server.example.test",
                    "roles": ["server"],
                },
            },
        },
    }
    fake_ssh = _FakeSSH()
    monkeypatch.setattr(server, "_ssh", fake_ssh)
    monkeypatch.setattr(server, "_ticket_id", ticket["id"])
    monkeypatch.setattr(server, "_assert_ticket_active", AsyncMock(return_value=ticket))

    result = await server.verify_ssh_path("host_ref:H1", "host_ref:H2")

    assert fake_ssh.calls
    assert "controller_endpoint_ssh_owned_by_crucible" not in str(result)


@pytest.mark.asyncio
async def test_review_adapter_falls_back_to_unique_registry_controller(monkeypatch):
    """Data-only tickets: no allocation, but one app-registered controller."""
    import agents.review.server as review_server

    adapter = object()
    ticket = {
        "id": "PERF-1490-REGISTRY",
        "custom_fields": {
            "host_bindings": {
                "H1": {
                    "host": "10.26.9.243",
                    "roles": ["controller"],
                    "provenance": {"source": "authorized_operator_correction"},
                },
            },
        },
    }
    monkeypatch.setattr(review_server, "_ticket", ticket)
    monkeypatch.setattr(review_server, "_crucible_mcp", adapter)

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return ticket

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, _url):
            return Response()

    monkeypatch.setattr(
        review_server, "AuditedAsyncHTTPClient", lambda **_kwargs: Client()
    )

    assert await review_server._review_adapter("H1") == (adapter, None)


@pytest.mark.asyncio
async def test_registry_controller_fallback_fails_closed_on_ambiguous_bindings(
    monkeypatch,
):
    """Two controller bindings cannot select a controller: fail closed."""
    import agents.review.server as review_server

    ticket = {
        "id": "PERF-1490-AMBIGUOUS",
        "custom_fields": {
            "host_bindings": {
                "H1": {"host": "controller-a.example.test", "roles": ["controller"]},
                "H2": {"host": "controller-b.example.test", "roles": ["controller"]},
            },
        },
    }
    monkeypatch.setattr(review_server, "_ticket", ticket)

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return ticket

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, _url):
            return Response()

    monkeypatch.setattr(
        review_server, "AuditedAsyncHTTPClient", lambda **_kwargs: Client()
    )

    assert review_server._registry_controller(ticket) is None

    adapter, error = await review_server._review_adapter("H1")
    assert adapter is None
    assert "controller_mismatch" in error


@pytest.mark.asyncio
async def test_registry_controller_fallback_fails_closed_without_controller_role(
    monkeypatch,
):
    import agents.review.server as review_server

    ticket = {
        "id": "PERF-1490-NO-CONTROLLER",
        "custom_fields": {
            "host_bindings": {
                "H2": {"host": "server.example.test", "roles": ["server"]},
            },
        },
    }
    monkeypatch.setattr(review_server, "_ticket", ticket)

    assert review_server._registry_controller(ticket) is None
