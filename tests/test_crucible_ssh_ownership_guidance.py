"""Guidance assertions for Crucible controller-to-endpoint SSH ownership."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from agents.provisioning.agent import ProvisioningAgent
from agents.provisioning.prompts import PROVISIONING_BASE_PROMPT

ROOT = Path(__file__).resolve().parent.parent


def _normalized(path: Path) -> str:
    return " ".join(path.read_text().split())


def test_provisioning_base_prompt_does_not_assign_key_setup() -> None:
    prompt = " ".join(PROVISIONING_BASE_PROMPT.split())

    assert "benchmark agent's responsibility" not in prompt
    assert "scope-ok" not in prompt
    assert "Crucible" not in PROVISIONING_BASE_PROMPT
    assert "Provisioning owns agentic-perf host-to-endpoint bootstrap" in prompt
    assert "selected harness owns any controller-to-endpoint identity" in prompt
    assert "Never create, copy, remove, replace, or authorize keys" in prompt


def test_provisioning_access_contract_names_ownership() -> None:
    agent = ProvisioningAgent.__new__(ProvisioningAgent)
    agent._skill_provider = SimpleNamespace(default_harness="crucible")
    agent._harness_self_installing = False
    ticket = {
        "custom_fields": {
            "resource_provider": "aws",
            "directives": {"harness": "crucible"},
        }
    }

    prompt = " ".join(agent._system_prompt(ticket).split())

    assert "Provisioning owns agentic-perf host-to-endpoint bootstrap" in prompt
    assert "Controller-to-endpoint identity and trust are harness-owned" in prompt
    assert "Crucible owns its controller-to-endpoint SSH" in prompt
    assert "provisioning must not create, copy, replace, or authorize keys" in prompt
    assert "benchmark phase's responsibility" not in prompt


def test_aws_prompt_gates_key_setup_on_harness_contract() -> None:
    text = _normalized(ROOT / "agents" / "provisioning" / "prompts" / "aws.md")

    assert "Provisioning owns agentic-perf host-to-endpoint bootstrap" in text
    assert "only when the harness contract requires provisioning to do it" in text
    assert "Crucible owns its controller-to-endpoint identity and trust" in text
    assert "Never run `ssh-keygen`" in text
    assert "ssh-copy-id" not in text
    assert "ssh-keygen -t rsa" not in text


def test_e2e_troubleshooting_does_not_recommend_legacy_controller_key() -> None:
    text = _normalized(ROOT / "docs" / "e2e-testing.md")

    assert "agentic-perf-controller-key" not in text
    assert "Crucible owns controller-to-endpoint identity and trust" in text


def test_ticket_directive_host_key_policy_is_non_crucible_only() -> None:
    directives = _normalized(ROOT / "docs" / "ticket-directives.md")
    triage = _normalized(ROOT / "agents" / "triage" / "prompts.py")

    assert "Non-Crucible handling of changed controller-to-endpoint host keys" in (
        directives
    )
    assert "Crucible owns controller-to-endpoint identity and trust" in directives
    assert "Only set this host-key policy for a harness that does not own" in triage
    assert "A harness that owns controller-to-endpoint identity and trust" in triage
    assert "must not receive this policy" in triage


def test_sample_crucible_config_has_no_legacy_pre_run_token() -> None:
    text = _normalized(ROOT / "sample-private-skills" / "crucible.json")

    assert "ssh_key_setup" not in text
