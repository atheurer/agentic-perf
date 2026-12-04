"""Tests for benchmark agent tool scoping (#201)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from agents.benchmark.agent import BenchmarkAgent
from agents.tool_ownership import selected_harness_from_ticket
from providers.llm.base import ToolDefinition


class TestHarnessToolScoping:
    def _make_agent(self):
        return BenchmarkAgent(
            llm_provider=MagicMock(),
            state_store_url="http://localhost:8090",
        )

    def _make_tools(
        self, names: list[str], owner_harnesses: dict[str, str] | None = None
    ):
        owners = owner_harnesses or {}
        return [
            ToolDefinition(
                name=name,
                description="",
                input_schema={},
                owner_harness=owners.get(name),
            )
            for name in names
        ]

    def test_boot_time_hides_tools_owned_by_other_harnesses(self):
        agent = self._make_agent()
        agent.tools = self._make_tools(
            [
                "read_skills",
                "set_ssh_context",
                "check_host",
                "execute_boot_time_test",
                "submit_benchmark_result",
                "request_clarification",
                "execute_benchmark",
                "get_execution_config",
                "get_benchmark_params",
                "write_remote_file",
                "read_remote_file",
            ],
            owner_harnesses={
                "execute_boot_time_test": "boot-time",
                "execute_benchmark": "crucible",
                "get_benchmark_params": "crucible",
            },
        )
        ticket = {
            "custom_fields": {
                "directives": {"harness": "boot-time"},
            },
        }
        agent._apply_tool_scoping(ticket)
        names = {t.name for t in agent.tools}
        assert names == {
            "read_skills",
            "set_ssh_context",
            "check_host",
            "execute_boot_time_test",
            "submit_benchmark_result",
            "request_clarification",
            "get_execution_config",
            "write_remote_file",
            "read_remote_file",
        }

    def test_unlisted_harness_keeps_all_tools(self):
        agent = self._make_agent()
        all_names = [
            "read_skills",
            "execute_benchmark",
            "get_execution_config",
        ]
        agent.tools = self._make_tools(all_names)
        ticket = {
            "custom_fields": {
                "directives": {"harness": "zathras"},
            },
        }
        agent._apply_tool_scoping(ticket)
        names = {t.name for t in agent.tools}
        assert names == set(all_names)

    def test_crucible_hides_legacy_context_lookup_tools(self):
        agent = self._make_agent()
        all_names = [
            "read_skills",
            "list_harness_docs",
            "read_harness_doc",
            "get_crucible_benchmark_context",
            "get_runfile_schema",
            "get_benchmark_params",
            "get_tool_params",
            "get_example_runfile",
            "get_execution_config",
            "execute_benchmark",
            "setup_passwordless_ssh",
            "replace_controller_host_key",
            "verify_ssh_path",
        ]
        agent.tools = self._make_tools(all_names)
        agent._apply_tool_scoping(
            {"custom_fields": {"directives": {"harness": "crucible"}}}
        )
        assert {tool.name for tool in agent.tools} == {
            "get_execution_config",
            "execute_benchmark",
        }

    @pytest.mark.parametrize("harness", ["crucible", "Crucible", " CRUCIBLE "])
    def test_crucible_case_and_whitespace_variants_hide_ssh_tools(self, harness):
        agent = self._make_agent()
        agent.tools = self._make_tools(
            [
                "setup_passwordless_ssh",
                "replace_controller_host_key",
                "verify_ssh_path",
                "execute_benchmark",
            ]
        )
        agent._apply_tool_scoping(
            {"custom_fields": {"directives": {"harness": harness}}}
        )
        assert {tool.name for tool in agent.tools} == {"execute_benchmark"}

    def test_non_crucible_keeps_legacy_ssh_tools(self):
        agent = self._make_agent()
        agent.tools = self._make_tools(
            [
                "setup_passwordless_ssh",
                "replace_controller_host_key",
                "verify_ssh_path",
            ]
        )
        agent._apply_tool_scoping(
            {"custom_fields": {"directives": {"harness": "zathras"}}}
        )
        assert {tool.name for tool in agent.tools} == {
            "setup_passwordless_ssh",
            "replace_controller_host_key",
            "verify_ssh_path",
        }

    def test_crucible_prompt_does_not_enumerate_local_skill_files(self):
        agent = BenchmarkAgent.__new__(BenchmarkAgent)
        agent._repo_cache = None
        content = agent._build_messages(
            {
                "id": "PERF-TEST",
                "summary": "run uperf",
                "description": "run uperf",
                "custom_fields": {
                    "directives": {"harness": "crucible"},
                },
            }
        )[0]["content"]
        assert "uperf-run-file.md" not in content
        assert "read_skills" not in content

    def test_kube_burner_routes_guidance_through_gateway(self):
        agent = self._make_agent()
        agent.tools = self._make_tools(
            [
                "get_skill_context",
                "read_skills",
                "list_harness_docs",
                "read_harness_doc",
                "execute_benchmark",
            ]
        )
        ticket = {
            "custom_fields": {
                "directives": {"harness": "kube-burner", "endpoint_type": "kube"},
            },
        }

        agent._apply_tool_scoping(ticket)
        prompt = agent._system_prompt(ticket)

        assert {tool.name for tool in agent.tools} == {
            "get_skill_context",
            "read_skills",
            "execute_benchmark",
        }
        assert 'get_skill_context(subject="harness/kube-burner"' in prompt
        assert "config-guide.md" not in prompt
        assert "workloads.md" not in prompt

    def test_k8s_netperf_routes_context_through_gateway(self):
        agent = self._make_agent()
        repo_cache = MagicMock()
        repo_cache.list_docs.return_value = [{"path": "docs/netperf-guide.md"}]
        agent._repo_cache = repo_cache
        ticket = {
            "id": "PERF-OTHER-KUBE-HARNESS",
            "summary": "Run k8s-netperf",
            "description": "Run a Kubernetes network benchmark.",
            "custom_fields": {
                "directives": {"harness": "k8s-netperf", "endpoint_type": "kube"},
            },
        }

        prompt = agent._system_prompt(ticket)
        messages = agent._build_messages(ticket)[0]["content"]

        assert 'get_skill_context(subject="harness/k8s-netperf"' in prompt
        assert 'get_skill_context(subject="harness/kube-burner"' not in prompt
        assert "k8s-netperf Skills" not in messages
        assert "config-guide.md" not in messages
        assert "Available k8s-netperf Documentation" not in messages
        assert "docs/netperf-guide.md" not in messages
        assert "read_harness_doc" not in prompt

        agent.tools = self._make_tools(
            [
                "get_skill_context",
                "list_harness_docs",
                "read_harness_doc",
                "validate_benchmark",
                "execute_benchmark",
            ],
            owner_harnesses={"validate_benchmark": "crucible"},
        )
        agent._apply_tool_scoping(ticket)
        assert {tool.name for tool in agent.tools} == {
            "get_skill_context",
            "execute_benchmark",
        }

    def test_no_harness_directive_keeps_all_tools(self):
        agent = self._make_agent()
        all_names = [
            "read_skills",
            "execute_benchmark",
        ]
        agent.tools = self._make_tools(all_names)
        ticket = {"custom_fields": {}}
        agent._apply_tool_scoping(ticket)
        names = {t.name for t in agent.tools}
        assert names == set(all_names)

    def test_empty_directives_keeps_all_tools(self):
        agent = self._make_agent()
        all_names = ["read_skills", "execute_benchmark"]
        agent.tools = self._make_tools(all_names)
        ticket = {
            "custom_fields": {"directives": {}},
        }
        agent._apply_tool_scoping(ticket)
        assert len(agent.tools) == 2

    def test_workflow_ticket_hides_direct_plugin_runner(self):
        agent = self._make_agent()
        agent.tools = self._make_tools(
            [
                "workflow_load",
                "workflow_input_build",
                "workflow_input_validate",
                "execute_arcaflow_workflow",
                "execute_benchmark",
                "get_plugin_schema",
                "plugin_list",
                "request_clarification",
            ],
            owner_harnesses={
                "workflow_load": "arcaflow-workflows",
                "workflow_input_build": "arcaflow-workflows",
                "workflow_input_validate": "arcaflow-workflows",
                "execute_arcaflow_workflow": "arcaflow-workflows",
                "execute_benchmark": "crucible",
                "get_plugin_schema": "arcaflow-plugins",
                "plugin_list": "arcaflow-plugins",
            },
        )
        agent._apply_tool_scoping(
            {
                "custom_fields": {
                    "directives": {
                        "harness": "arcaflow-workflows",
                        "workflow_source": "https://example.test/workflow.yaml",
                    }
                }
            }
        )
        # Only tools from the input list that are also in the
        # arcaflow-workflows allowed set survive.  Raw execution
        # tools (workflow_execute, etc.) are NOT in the allowed
        # set — execution goes through execute_arcaflow_workflow.
        assert {tool.name for tool in agent.tools} == {
            "workflow_load",
            "workflow_input_build",
            "workflow_input_validate",
            "execute_arcaflow_workflow",
            "request_clarification",
        }

    def test_workflow_prompt_consumes_source_and_requires_mcp_path(self):
        agent = BenchmarkAgent.__new__(BenchmarkAgent)
        agent._repo_cache = None
        prompt = agent._system_prompt(
            {
                "custom_fields": {
                    "directives": {
                        "harness": "arcaflow-workflows",
                        "workflow_source": "https://example.test/workflow.yaml",
                        "workflow_name": "fio-workflow",
                    }
                }
            }
        )
        assert "workflow_load" in prompt
        assert "workflow_input_build" in prompt
        assert "workflow_input_validate" in prompt
        assert "execute_arcaflow_workflow" in prompt


@pytest.mark.parametrize(
    "harness", ["crucible", "Crucible", " CRUCIBLE ", " crucible "]
)
def test_selected_harness_normalizes_case_and_whitespace(harness):
    assert (
        selected_harness_from_ticket(
            {"custom_fields": {"directives": {"harness": harness}}}
        )
        == "crucible"
    )


def test_selected_harness_normalizes_provider_default():
    assert (
        selected_harness_from_ticket(
            {"custom_fields": {}}, default_harness=" Crucible "
        )
        == "crucible"
    )
