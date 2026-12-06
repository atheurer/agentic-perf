"""Regression checks for MCP-first context guidance in the Crucible prompt.

Issue #1443: the benchmark prompt must not require installed subproject file
reads that the controller MCP cannot serve. Context read failures have to be
non-blocking, and the prompt must name capabilities that exist in contract v3.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from agents.base import AgentBase
from agents.benchmark.agent import BenchmarkAgent

PROMPTS_DIR = (
    Path(__file__).resolve().parent.parent / "agents" / "benchmark" / "prompts"
)


def _crucible_fragment() -> str:
    return AgentBase._load_prompt_fragment(PROMPTS_DIR, "crucible")


def test_fragment_uses_served_context_refs() -> None:
    prompt = _crucible_fragment()

    assert "docs/run-files" in prompt
    assert "docs/endpoints" in prompt
    assert "docs/tool-collection" in prompt
    assert "skill://software/controller/harness/crucible/benchmark/<name>" in prompt
    assert "parameter_validation" in prompt
    assert "runfile_contract" in prompt


def test_fragment_drops_unservable_subproject_file_reads() -> None:
    prompt = _crucible_fragment()

    assert "subprojects/benchmarks" not in prompt
    assert "software-document ref" not in prompt
    assert "from_ref" not in prompt
    assert "Do not read a subproject's" in prompt


def test_fragment_treats_context_read_failure_as_non_blocking() -> None:
    prompt = _crucible_fragment()

    assert "non-blocking" in prompt
    assert "Record which ref or document" in prompt
    assert "Call `request_clarification` only when" in prompt


def test_fragment_downgrades_presets_and_roles_to_optional() -> None:
    prompt = _crucible_fragment()

    assert "Named presets are optional" in prompt
    assert "`role` is optional" in prompt


def test_historical_endpoint_discovery_is_conditional_and_tools_use_keywords() -> None:
    prompt = " ".join(_crucible_fragment().split())

    assert "only when reusing a prior crucible run" in prompt.lower()
    assert "newly allocated endpoints" in prompt
    assert "do not discover an unrelated historical run" in prompt
    assert 'update_registry_from_run_id(controller_ref="H1")' in prompt
    assert 'requested_details=["runfile"]' in prompt
    assert "do not prove that an endpoint is still reachable" in prompt
    assert "do not copy host values into ticket state" in prompt
    assert 'validate_benchmark(controller_ref="H1", run_file=run_file,' in prompt
    assert 'execute_benchmark(controller_ref="H1",' in prompt
    assert (
        "validation_id=validation_id, approval_request_id=approval_request_id)"
        in prompt
    )
    assert "run_command=" not in prompt
    assert "Omit `run_command` to launch the stored execution intent" in prompt


def test_crucible_system_prompt_includes_mcp_context_guidance() -> None:
    agent = BenchmarkAgent.__new__(BenchmarkAgent)
    agent._skill_provider = SimpleNamespace(default_harness="crucible")
    agent.tools = [SimpleNamespace(name="get_skill_context", owner_harness=None)]
    ticket = {"custom_fields": {"directives": {"harness": "crucible"}}}

    prompt = agent._system_prompt(ticket)

    assert "docs/run-files" in prompt
    assert "skill://software/controller/harness/crucible/benchmark/<name>" in prompt


def test_fragment_removes_legacy_controller_ssh_instructions() -> None:
    prompt = " ".join(_crucible_fragment().split())

    assert "setup_passwordless_ssh" not in prompt
    assert "replace_controller_host_key" not in prompt
    assert "Crucible owns controller-to-endpoint SSH identity and trust" in prompt
    assert "do not directly edit Crucible's host trust" in prompt
    assert "fail closed and request operator assistance" in prompt


def test_crucible_skill_states_controller_ssh_ownership() -> None:
    skill = (
        Path(__file__).resolve().parent.parent
        / "skills"
        / "crucible"
        / "lab-host-known-errors.md"
    ).read_text()
    normalized = " ".join(skill.split())

    assert "setup_passwordless_ssh" not in skill
    assert "replace_controller_host_key" not in skill
    assert "Crucible owns controller-to-endpoint identity and trust" in normalized
    assert "must not create, copy, replace, or authorize keys" in normalized
    assert "fail closed and request operator assistance" in normalized
