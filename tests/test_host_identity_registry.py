"""Ticket-scoped host handle registry and Crucible endpoint identity tests."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agents.base import AgentBase
from agents.benchmark.server import (
    _find_authorized_crucible_run_path,
    _ticket_authorized_run_id,
)
from orchestrator.handoff import _check_named_host_identities
from providers.host_identity import (
    collect_host_candidates,
    host_bindings_fingerprint,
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
    assert resolve_app_host_reference(
        "controller.example.test", {}, allow_exact_hosts={"controller.example.test"}
    ) == ("controller.example.test", None)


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


def test_review_controller_tool_resolves_ticket_handle_to_ssh_identity(monkeypatch):
    import agents.review.server as review_server

    adapter = object()
    monkeypatch.setattr(
        review_server,
        "_ticket",
        {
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
            }
        },
    )
    monkeypatch.setattr(review_server, "_crucible_mcp", adapter)

    assert review_server._review_adapter("H1") == (adapter, None)
    rejected, error = review_server._review_adapter("H2")
    assert rejected is None
    assert "controller" in error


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


def test_run_authorization_comes_from_human_authored_uuid_not_agent_path():
    run_id = "0dd5b9cc-e20a-4b7d-952b-d52eda790f29"
    ticket = {"description": f"Reuse prior run {run_id}."}
    assert _ticket_authorized_run_id(ticket, run_id) == run_id
    assert _ticket_authorized_run_id(ticket, f"/tmp/{run_id}") is None
    assert (
        _ticket_authorized_run_id({"description": "Reuse the earlier run."}, run_id)
        is None
    )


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
    resolved, error = await _find_authorized_crucible_run_path(adapter, run_id)
    assert error is None
    assert resolved == run_path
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
    path, error = await _find_authorized_crucible_run_path(incomplete, run_id)
    assert path is None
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
    path, error = await _find_authorized_crucible_run_path(ambiguous, run_id)
    assert path is None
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
    path, error = await _find_authorized_crucible_run_path(adapter, run_id)
    assert path is None
    assert "not found" in error


@pytest.mark.asyncio
async def test_discovery_accepts_controller_ref_and_never_accepts_agent_run_path(
    monkeypatch,
):
    from agents.benchmark import server

    run_id = "0dd5b9cc-e20a-4b7d-952b-d52eda790f29"
    run_path = (
        "/var/lib/crucible/run/"
        "iperf--2026-12-03_05:11:06_UTC--0dd5b9cc-e20a-4b7d-952b-d52eda790f29"
    )
    ticket = {
        "id": "PERF-1490",
        "status": "executing_benchmark",
        "summary": "Reuse prior Crucible run",
        "description": f"Authorized Crucible run UUID: {run_id}",
        "custom_fields": {
            "assigned_hardware_ips": {"controller": "controller.example.test"},
            "host_bindings": {
                "H1": {
                    "host": "controller.example.test",
                    "roles": ["controller"],
                }
            },
        },
    }

    class CrucibleAdapter:
        def __init__(self):
            self.calls = []

        async def call_tool(self, name, arguments):
            self.calls.append((name, arguments))
            if name == "list_local_runs":
                return json.dumps(
                    {
                        "runs": [{"run_id": run_id, "path": run_path}],
                        "complete": True,
                        "next_offset": None,
                    }
                )
            if name == "get_local_run_metadata":
                return json.dumps({"run_id": run_id, "status": "completed"})
            raise AssertionError(f"unexpected Crucible tool {name}")

    adapter = CrucibleAdapter()
    monkeypatch.setattr(server, "_ticket", ticket)
    monkeypatch.setattr(server, "_crucible_mcp", adapter)
    monkeypatch.setattr(server, "_require_tool_owner", AsyncMock())
    monkeypatch.setattr(
        "agents.server_utils.assert_ticket_active",
        AsyncMock(return_value=ticket),
    )

    result = json.loads(
        await server.discover_crucible_endpoint_handles(
            controller_ref="H1",
            run_id=run_id,
        )
    )
    assert result["status"] == "unavailable"
    assert result["reason_code"] == "endpoint_identities_unavailable"
    assert adapter.calls == [
        ("list_local_runs", {"limit": 1000, "offset": 0}),
        ("get_local_run_metadata", {"run_path": run_path}),
    ]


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
    assert "node.example.test" not in json.dumps(result)
    assert "host_ref:H2" in json.dumps(result)

    fake_ssh.calls.clear()
    result = json.loads(await server.check_hosts(["node.example.test"]))
    assert fake_ssh.calls[0][0] == "node.example.test"
    assert "host_ref:H2" in json.dumps(result)

    fake_ssh.calls.clear()
    result = json.loads(await server.check_hosts(["h16"]))
    assert result["reason_code"] == "ambiguous_host_reference_syntax"
    assert fake_ssh.calls == []


@pytest.mark.asyncio
async def test_controller_to_endpoint_ssh_is_rejected(monkeypatch):
    from agents.infra import server

    ticket = {
        "id": "PERF-1490",
        "custom_fields": {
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
