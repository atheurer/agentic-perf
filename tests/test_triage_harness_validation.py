"""Tests for triage harness and benchmark suite validation (issue #1086).

Validates that the triage agent rejects invalid harness names and
auto-corrects misnamed benchmark suites before they propagate
downstream and create stuck tickets.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, Mock

import pytest

from agents.triage.agent import (
    TriageAgent,
    _description_harness_intent,
    _description_requested_harnesses,
    _description_requests_harness,
    _validate_harness_and_suite,
)
from providers.llm.base import LLMResponse, ToolCall
from state_store.models import VALID_TRANSITIONS, TicketStatus


class _FakeSkillProvider:
    """Minimal skill provider stub for validation tests."""

    def __init__(self, harnesses: list[str], suites: dict[str, dict] | None = None):
        self._harnesses = harnesses
        self._suites = suites or {}

    def list_harnesses(self) -> list[str]:
        return list(self._harnesses)

    async def get_benchmark(self, name: str):
        from providers.skills.base import BenchmarkSuite

        data = self._suites.get(name)
        if data is None:
            return None
        return BenchmarkSuite(
            name=data["name"],
            description=data.get("description", ""),
            harness=data.get("harness", ""),
        )


def _make_provider(
    harnesses: list[str] | None = None,
    suites: dict[str, dict] | None = None,
) -> _FakeSkillProvider:
    harnesses = harnesses or [
        "crucible",
        "zathras",
        "kube-burner",
        "k8s-netperf",
        "benchmark-runner",
        "clusterbuster",
        "vstorm",
        "ioscale",
        "forge",
        "arcaflow-plugins",
        "arcaflow-workflows",
    ]
    suites = suites or {
        "uperf": {"name": "uperf", "harness": "crucible"},
        "fio": {"name": "fio", "harness": "crucible"},
        "boot-time": {"name": "boot-time", "harness": "boot-time"},
    }
    return _FakeSkillProvider(harnesses, suites)


async def _complete_triage_result(
    result: dict,
    provider: _FakeSkillProvider,
    custom_fields: dict | None = None,
    description: str = "Run a benchmark",
) -> tuple[TriageAgent, dict, dict]:
    """Run completion against an in-memory ticket with legal transitions."""
    ticket = {
        "id": "PERF-TRIAGE-VALIDATION",
        "status": "triage_pending",
        "summary": "Benchmark request",
        "description": description,
        "custom_fields": custom_fields or {},
    }
    agent = TriageAgent(
        llm_provider=AsyncMock(),
        state_store_url="http://localhost:8090",
        skill_provider=provider,
    )
    agent._client = AsyncMock()
    # httpx.Response.raise_for_status is synchronous; model the PATCH response
    # accurately so this test catches application behavior without an
    # unawaited AsyncMock warning.
    agent._client.patch = AsyncMock(return_value=Mock(raise_for_status=Mock()))
    agent._get_ticket = AsyncMock(return_value=ticket)
    agent._add_comment = AsyncMock()
    updated_fields: dict = {}

    async def update_fields(_ticket_id: str, fields: dict) -> None:
        updated_fields.update(fields)
        ticket["custom_fields"].update(fields)

    async def transition(_ticket_id: str, new_status: str, comment=None) -> None:
        current = TicketStatus(ticket["status"])
        target = TicketStatus(new_status)
        assert target in VALID_TRANSITIONS[current]
        ticket["status"] = target.value

    agent._update_fields = AsyncMock(side_effect=update_fields)
    agent._transition_ticket = AsyncMock(side_effect=transition)

    response = LLMResponse(
        text=None,
        tool_calls=[
            ToolCall(
                id="submit-triage-result",
                name="submit_triage_result",
                input=result,
            )
        ],
        stop_reason="tool_use",
    )
    await agent._handle_completion(ticket["id"], response)
    return agent, ticket, updated_fields


@pytest.mark.asyncio
async def test_post_allocation_reinstall_stays_separate_from_reservation():
    request = {
        "provider": "foreman",
        "os": "RHEL 10.0",
        "reserve_without_os": True,
    }
    _agent, ticket, fields = await _complete_triage_result(
        {
            "benchmark_suite": "uperf",
            "absent_suite": False,
            "required_hosts": [{"roles": ["client"], "os": "RHEL 10.0"}],
            "directives": {"platform_reinstall": request},
        },
        _make_provider(),
    )
    assert ticket["status"] == "awaiting_hardware"
    assert fields["directives"]["platform_reinstall"] == request
    assert fields["required_hosts"] == [{"roles": ["client"]}]


@pytest.mark.asyncio
async def test_user_reinstall_directive_survives_triage():
    request = {"provider": "foreman", "os": "RHEL 9.4"}
    _agent, _ticket, fields = await _complete_triage_result(
        {
            "benchmark_suite": "uperf",
            "absent_suite": False,
            "required_hosts": [{"roles": ["client"], "os": "RHEL 8.9"}],
            "directives": {
                "platform_reinstall": {"provider": "foreman", "os": "RHEL 10.0"}
            },
        },
        _make_provider(),
        custom_fields={"directives": {"platform_reinstall": request}},
    )
    assert fields["directives"]["platform_reinstall"] == request
    assert fields["required_hosts"][0]["os"] == "RHEL 8.9"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "supplied,target", [({}, "read_only"), ({"target": "allow"}, "allow")]
)
async def test_package_permissions_merge_per_role(supplied, target):
    _, _, fields = await _complete_triage_result(
        {
            "benchmark_suite": "uperf",
            "absent_suite": False,
            "required_hosts": [{"roles": ["client"]}],
            "directives": {
                "package_mutation": {"controller": "read_only", "target": "allow"}
            },
        },
        _make_provider(),
        custom_fields={"directives": {"package_mutation": supplied}},
    )
    assert fields["directives"]["package_mutation"] == {
        "controller": "read_only",
        "target": target,
    }


def test_quads_assignment_directive_is_in_triage_schema():
    from agents.triage.agent import _LOCAL_TOOLS

    submit = next(t for t in _LOCAL_TOOLS if t.name == "submit_triage_result")
    quads = submit.input_schema["properties"]["directives"]["properties"]["quads"]
    assert quads["required"] == ["cloud", "ticket"]
    assert set(quads["properties"]) == {"cloud", "ticket"}


@pytest.mark.asyncio
async def test_user_quads_assignment_directive_survives_triage():
    assignment = {"cloud": "cloud14", "ticket": "5113"}
    _agent, ticket, fields = await _complete_triage_result(
        {
            "benchmark_suite": "uperf",
            "absent_suite": False,
            "required_hosts": [
                {"host": "f14-h01-000-r650.example.com", "roles": ["target"]}
            ],
            "directives": {"quads": assignment},
        },
        _make_provider(),
        # The host-verbatim gate requires user provenance for named hosts.
        description="Use f14-h01-000-r650.example.com as the target.",
        custom_fields={
            "resource_provider": "user_provided",
            "directives": {"quads": assignment},
        },
    )
    assert ticket["custom_fields"]["resource_provider"] == "user_provided"
    assert fields["directives"]["quads"] == assignment
    assert fields["required_hosts"][0]["host"] == "f14-h01-000-r650.example.com"


class TestHarnessValidation:
    """Reject harness names that don't exist in the registry."""

    def test_description_harness_detection_is_conservative_and_alias_aware(self):
        assert _description_requests_harness("Use zathras", "zathras")
        assert _description_requests_harness("Use arcaflow", "arcaflow-plugins")
        assert not _description_requests_harness("Use zathras-like tooling", "zathras")
        assert not _description_requests_harness("Do not use zathras", "zathras")
        assert not _description_requests_harness("Avoid using zathras", "zathras")
        assert not _description_requests_harness(
            "The prior run used zathras", "zathras"
        )
        names = {"zathras", "crucible"}
        assert _description_requested_harnesses("Use zathras, not crucible", names) == {
            "zathras"
        }
        assert _description_requested_harnesses("Not zathras but crucible", names) == {
            "crucible"
        }
        assert _description_requested_harnesses(
            "Use zathras rather than crucible", names
        ) == {"zathras"}
        assert _description_requested_harnesses("Use zathras or crucible", names) == {
            "zathras",
            "crucible",
        }

    def test_description_harness_intent_preserves_exclusions_and_alternatives(self):
        names = {"zathras", "crucible"}

        excluded = _description_harness_intent("Do not use zathras", names)
        assert excluded.required == frozenset()
        assert excluded.excluded == {"zathras"}

        excluded_alternatives = _description_harness_intent(
            "Do not use either zathras or crucible", names
        )
        assert excluded_alternatives.required == frozenset()
        assert excluded_alternatives.alternatives == ()
        assert excluded_alternatives.excluded == names

        three_names = names | {"vstorm"}
        excluded_list = _description_harness_intent(
            "Do not use zathras, crucible, or vstorm", three_names
        )
        assert excluded_list.alternatives == ()
        assert excluded_list.excluded == three_names

        avoid = _description_harness_intent("Avoid using zathras", names)
        assert avoid.excluded == {"zathras"}

        avoid_alternatives = _description_harness_intent(
            "Avoid using either zathras or crucible", names
        )
        assert avoid_alternatives.required == frozenset()
        assert avoid_alternatives.alternatives == ()
        assert avoid_alternatives.excluded == names

        only = _description_harness_intent("Use only zathras", names)
        assert only.required == {"zathras"}

        contrast = _description_harness_intent("Use zathras, not crucible", names)
        assert contrast.required == {"zathras"}
        assert contrast.excluded == {"crucible"}

        rather_than = _description_harness_intent(
            "Use zathras rather than crucible", names
        )
        assert rather_than.required == {"zathras"}
        assert rather_than.excluded == {"crucible"}

        either_or = _description_harness_intent("Use either zathras or crucible", names)
        assert either_or.required == frozenset()
        assert either_or.alternatives == (frozenset(names),)

        three_way = _description_harness_intent(
            "Use either zathras, crucible, or vstorm", three_names
        )
        assert three_way.required == frozenset()
        assert three_way.alternatives == (frozenset(three_names),)

        contrast = _description_harness_intent("Not zathras but crucible", names)
        assert contrast.required == {"crucible"}
        assert contrast.excluded == {"zathras"}

    @pytest.mark.asyncio
    async def test_valid_harness_passes(self):
        provider = _make_provider()
        result = await _validate_harness_and_suite("crucible", "uperf", False, provider)
        assert result is None

    @pytest.mark.asyncio
    async def test_jumpstarter_rejected_as_harness(self):
        """Issue #1086 case: 'jumpstarter' is a resource provider, not a harness."""
        provider = _make_provider()
        result = await _validate_harness_and_suite(
            "jumpstarter", "boot-time", False, provider
        )
        assert result is not None
        assert "error" in result
        assert "jumpstarter" in result["error"]
        assert "available_harnesses" in result

    @pytest.mark.asyncio
    async def test_nonexistent_harness_rejected(self):
        provider = _make_provider()
        result = await _validate_harness_and_suite(
            "nonexistent-harness", "uperf", False, provider
        )
        assert result is not None
        assert "error" in result

    @pytest.mark.asyncio
    async def test_empty_harness_passes(self):
        """An empty harness can be filled from the exact suite catalog entry."""
        provider = _make_provider()
        result = await _validate_harness_and_suite("", "uperf", False, provider)
        assert result is not None
        assert result["correction"]["harness"] == "crucible"

    @pytest.mark.asyncio
    async def test_boot_time_standalone_harness_valid(self):
        """'boot-time' is a standalone benchmark harness, not in list_harnesses."""
        provider = _make_provider(harnesses=["crucible", "zathras"])
        result = await _validate_harness_and_suite(
            "boot-time", "boot-time", False, provider
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_alias_accepted(self):
        """'arcaflow' is an alias for 'arcaflow-plugins'."""
        provider = _make_provider()
        result = await _validate_harness_and_suite("arcaflow", "", False, provider)
        assert result is None


class TestSuiteAutoCorrection:
    """Auto-correct misnamed benchmark suites when absent_suite is set."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("absent_suite", [True, False])
    async def test_prefixed_suite_corrected(self, absent_suite):
        """Issue #1086 case: 'jumpstarter-boot-time' → 'boot-time'."""
        provider = _make_provider()
        result = await _validate_harness_and_suite(
            "boot-time", "jumpstarter-boot-time", absent_suite, provider
        )
        assert result is not None
        assert "correction" in result
        assert result["correction"]["benchmark_suite"] == "boot-time"
        assert result["correction"]["absent_suite"] is False

    @pytest.mark.asyncio
    async def test_exact_match_clears_absent_and_corrects_harness(self):
        """Exact matches clear absent_suite and use the catalog harness."""
        provider = _make_provider()
        result = await _validate_harness_and_suite("zathras", "uperf", True, provider)
        assert result is not None
        assert "correction" in result
        assert result["correction"]["absent_suite"] is False
        assert result["correction"]["benchmark_suite"] == "uperf"
        assert result["correction"]["harness"] == "crucible"

    @pytest.mark.asyncio
    async def test_no_correction_when_truly_absent(self):
        """Genuinely absent suite — no auto-correction possible."""
        provider = _make_provider()
        result = await _validate_harness_and_suite(
            "crucible", "totally-unknown-benchmark", True, provider
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_unlisted_suite_is_marked_absent_even_when_flag_is_false(self):
        """An invented nonempty suite must be blocked even if LLM says present."""
        provider = _make_provider()
        result = await _validate_harness_and_suite(
            "crucible", "any-suite-name", False, provider
        )
        assert result == {"correction": {"absent_suite": True}}

    @pytest.mark.asyncio
    async def test_unrecognized_prefix_is_not_stripped(self):
        """Only known harness/provider prefixes may be removed from suite names."""
        provider = _make_provider()
        result = await _validate_harness_and_suite(
            "crucible", "custom-uperf", False, provider
        )
        assert result == {"correction": {"absent_suite": True}}

    @pytest.mark.asyncio
    async def test_correction_includes_harness_from_catalog(self):
        """Auto-correction should set the harness from the catalog entry."""
        provider = _make_provider()
        result = await _validate_harness_and_suite(
            "", "crucible-boot-time", True, provider
        )
        assert result is not None
        assert "correction" in result
        assert result["correction"]["benchmark_suite"] == "boot-time"
        assert result["correction"]["harness"] == "boot-time"

    @pytest.mark.asyncio
    async def test_correction_note_present(self):
        """Auto-correction should include an explanatory note."""
        provider = _make_provider()
        result = await _validate_harness_and_suite(
            "boot-time", "jumpstarter-boot-time", True, provider
        )
        assert "correction" in result
        assert "note" in result["correction"]
        assert "jumpstarter-boot-time" in result["correction"]["note"]
        assert "boot-time" in result["correction"]["note"]

    @pytest.mark.asyncio
    async def test_hyphenated_prefix_corrected(self):
        """e.g. 'kube-burner-uperf' should correct to 'uperf'."""
        provider = _make_provider()
        result = await _validate_harness_and_suite(
            "crucible", "kube-burner-uperf", True, provider
        )
        assert result is not None
        assert "correction" in result
        assert result["correction"]["benchmark_suite"] == "uperf"
        assert result["correction"]["harness"] == "crucible"

    @pytest.mark.asyncio
    async def test_invalid_harness_rejection_pauses_ticket(self):
        """Early rejection leaves triage_pending for customer guidance."""
        agent, ticket, updated_fields = await _complete_triage_result(
            {
                "benchmark_suite": "boot-time",
                "absent_suite": False,
                "directives": {"harness": "jumpstarter"},
            },
            _make_provider(),
        )

        assert ticket["status"] == "awaiting_customer_guidance"
        assert updated_fields == {}
        agent._transition_ticket.assert_awaited_once_with(
            ticket["id"],
            "awaiting_customer_guidance",
            comment="Triage validation failed; waiting for a valid harness.",
        )
        assert "Triage validation failed" in agent._add_comment.await_args.args[1]

    @pytest.mark.asyncio
    async def test_exact_suite_applies_catalog_harness_to_ticket(self):
        """A mismatched harness is corrected before triage writes the ticket."""
        _agent, ticket, updated_fields = await _complete_triage_result(
            {
                "benchmark_suite": "uperf",
                "absent_suite": True,
                "directives": {"harness": "zathras"},
            },
            _make_provider(),
        )

        assert ticket["status"] == "awaiting_hardware"
        assert updated_fields["absent_suite"] is False
        assert updated_fields["directives"]["harness"] == "crucible"

    @pytest.mark.asyncio
    async def test_explicit_user_harness_conflict_pauses_for_guidance(self):
        """Catalog correction must not override a user-selected harness."""
        agent, ticket, updated_fields = await _complete_triage_result(
            {
                "benchmark_suite": "uperf",
                "absent_suite": False,
                "directives": {"harness": "crucible"},
            },
            _make_provider(),
            custom_fields={"directives": {"harness": "zathras"}},
        )

        assert ticket["status"] == "awaiting_customer_guidance"
        assert updated_fields == {}
        agent._transition_ticket.assert_awaited_once_with(
            ticket["id"],
            "awaiting_customer_guidance",
            comment="Triage validation failed; awaiting harness guidance.",
        )
        comment = agent._add_comment.await_args.args[1]
        assert "requested harness 'zathras'" in comment
        assert "catalog harness 'crucible'" in comment
        assert "benchmark suite 'uperf'" in comment

    @pytest.mark.asyncio
    async def test_description_harness_conflict_pauses_for_guidance(self):
        """A request must be checked even when triage selects another harness."""
        agent, ticket, updated_fields = await _complete_triage_result(
            {
                "benchmark_suite": "uperf",
                "absent_suite": False,
                "directives": {"harness": "crucible"},
            },
            _make_provider(),
            description="Use zathras",
        )

        assert ticket["status"] == "awaiting_customer_guidance"
        assert updated_fields == {}
        agent._transition_ticket.assert_awaited_once_with(
            ticket["id"],
            "awaiting_customer_guidance",
            comment="Triage validation failed; awaiting harness guidance.",
        )
        comment = agent._add_comment.await_args.args[1]
        assert "specifies harness 'zathras'" in comment
        assert "selected 'crucible'" in comment

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("selected_harness", "catalog_harness"),
        [("zathras", "zathras"), ("crucible", "zathras")],
    )
    async def test_excluded_harness_pauses_before_writing_fields(
        self, selected_harness, catalog_harness
    ):
        """Neither triage nor suite correction may select an excluded harness."""
        suite = "zperf"
        provider = _make_provider(
            suites={suite: {"name": suite, "harness": catalog_harness}}
        )
        agent, ticket, updated_fields = await _complete_triage_result(
            {
                "benchmark_suite": suite,
                "absent_suite": True,
                "directives": {"harness": selected_harness},
            },
            provider,
            description="Do not use zathras",
        )

        assert ticket["status"] == "awaiting_customer_guidance"
        assert updated_fields == {}
        assert (
            "explicitly excludes harness 'zathras'"
            in (agent._add_comment.await_args.args[1])
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("selected_harness", ["zathras", "crucible"])
    async def test_either_or_request_accepts_each_listed_harness(
        self, selected_harness
    ):
        suite = f"{selected_harness}-suite"
        provider = _make_provider(
            suites={suite: {"name": suite, "harness": selected_harness}}
        )
        _agent, ticket, updated_fields = await _complete_triage_result(
            {
                "benchmark_suite": suite,
                "absent_suite": True,
                "directives": {"harness": selected_harness},
            },
            provider,
            description="Use either zathras or crucible",
        )

        assert ticket["status"] == "awaiting_hardware"
        assert updated_fields["directives"]["harness"] == selected_harness

    @pytest.mark.asyncio
    @pytest.mark.parametrize("selected_harness", ["zathras", "crucible", "vstorm"])
    async def test_three_way_or_request_accepts_each_listed_harness(
        self, selected_harness
    ):
        suite = f"{selected_harness}-suite"
        provider = _make_provider(
            suites={suite: {"name": suite, "harness": selected_harness}}
        )
        _agent, ticket, updated_fields = await _complete_triage_result(
            {
                "benchmark_suite": suite,
                "absent_suite": True,
                "directives": {"harness": selected_harness},
            },
            provider,
            description="Use either zathras, crucible, or vstorm",
        )

        assert ticket["status"] == "awaiting_hardware"
        assert updated_fields["directives"]["harness"] == selected_harness

    @pytest.mark.asyncio
    @pytest.mark.parametrize("selected_harness", ["zathras", "crucible"])
    async def test_negated_either_or_pauses_for_each_prohibited_harness(
        self, selected_harness
    ):
        suite = f"{selected_harness}-suite"
        provider = _make_provider(
            suites={suite: {"name": suite, "harness": selected_harness}}
        )
        agent, ticket, updated_fields = await _complete_triage_result(
            {
                "benchmark_suite": suite,
                "absent_suite": True,
                "directives": {"harness": selected_harness},
            },
            provider,
            description="Do not use either zathras or crucible",
        )

        assert ticket["status"] == "awaiting_customer_guidance"
        assert updated_fields == {}
        assert (
            f"explicitly excludes harness '{selected_harness}'"
            in agent._add_comment.await_args.args[1]
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("selected_harness", ["zathras", "crucible", "vstorm"])
    async def test_three_way_negated_list_pauses_for_each_prohibited_harness(
        self, selected_harness
    ):
        suite = f"{selected_harness}-suite"
        provider = _make_provider(
            suites={suite: {"name": suite, "harness": selected_harness}}
        )
        agent, ticket, updated_fields = await _complete_triage_result(
            {
                "benchmark_suite": suite,
                "absent_suite": True,
                "directives": {"harness": selected_harness},
            },
            provider,
            description="Do not use zathras, crucible, or vstorm",
        )

        assert ticket["status"] == "awaiting_customer_guidance"
        assert updated_fields == {}
        assert (
            f"explicitly excludes harness '{selected_harness}'"
            in agent._add_comment.await_args.args[1]
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("selection", ["generic", "arcaflow"])
    async def test_kernel_comparison_rejects_unsupported_harness_before_plan_write(
        self, selection
    ):
        directives = {
            "kernel_comparison": {
                "baseline": "6.1.0-1.el9.x86_64",
                "candidate": "6.1.0-2.el9.x86_64",
            }
        }
        if selection == "generic":
            suite = "generic-work"
            provider = _make_provider(
                suites={suite: {"name": suite, "harness": "kube-burner"}}
            )
            directives["harness"] = "kube-burner"
        else:
            suite = ""
            provider = _make_provider()
            directives["workflow_source"] = "https://example.test/workflow.yaml"

        agent, ticket, updated_fields = await _complete_triage_result(
            {
                "benchmark_suite": suite,
                "absent_suite": False,
                "directives": directives,
            },
            provider,
        )

        assert ticket["status"] == "awaiting_customer_guidance"
        assert updated_fields == {}
        comment = agent._add_comment.await_args.args[1]
        assert "Kernel comparisons currently require Crucible" in comment
        assert "durable execution receipt" in comment
        assert "Select Crucible" in comment

    @pytest.mark.asyncio
    async def test_kernel_comparison_with_unresolved_harness_pauses_before_plan_write(
        self,
    ):
        provider = _FakeSkillProvider(
            ["crucible", "kube-burner"],
            {"unknown-work": {"name": "unknown-work", "harness": ""}},
        )
        agent, ticket, updated_fields = await _complete_triage_result(
            {
                "benchmark_suite": "",
                "absent_suite": False,
                "directives": {
                    "kernel_comparison": {
                        "baseline": "6.1.0-1.el9.x86_64",
                        "candidate": "6.1.0-2.el9.x86_64",
                    }
                },
            },
            provider,
        )

        assert ticket["status"] == "awaiting_customer_guidance"
        assert updated_fields == {}
        assert "could not determine one" in agent._add_comment.await_args.args[1]

    @pytest.mark.asyncio
    async def test_catalog_resolved_crucible_comparison_remains_supported(self):
        _agent, ticket, updated_fields = await _complete_triage_result(
            {
                "benchmark_suite": "uperf",
                "absent_suite": False,
                "directives": {
                    "kernel_comparison": {
                        "baseline": "6.1.0-1.el9.x86_64",
                        "candidate": "6.1.0-2.el9.x86_64",
                    }
                },
            },
            _make_provider(),
        )

        assert ticket["status"] == "awaiting_hardware"
        assert updated_fields["directives"]["harness"] == "crucible"
        assert any(
            step.get("params", {}).get("workload_group") == "kernel-ab"
            for step in updated_fields["execution_plan"]["steps"]
        )

    @pytest.mark.asyncio
    async def test_ordinary_generic_plan_is_unchanged(self):
        suite = "generic-work"
        _agent, ticket, updated_fields = await _complete_triage_result(
            {
                "benchmark_suite": suite,
                "absent_suite": False,
                "directives": {"harness": "kube-burner"},
            },
            _make_provider(suites={suite: {"name": suite, "harness": "kube-burner"}}),
        )

        assert ticket["status"] == "awaiting_hardware"
        assert updated_fields["directives"]["harness"] == "kube-burner"
        assert not any(
            step.get("params", {}).get("workload_group")
            for step in updated_fields["execution_plan"]["steps"]
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("selected_harness", ["zathras", "crucible"])
    async def test_avoided_either_or_pauses_for_each_prohibited_harness(
        self, selected_harness
    ):
        suite = f"{selected_harness}-suite"
        provider = _make_provider(
            suites={suite: {"name": suite, "harness": selected_harness}}
        )
        agent, ticket, updated_fields = await _complete_triage_result(
            {
                "benchmark_suite": suite,
                "absent_suite": True,
                "directives": {"harness": selected_harness},
            },
            provider,
            description="Avoid using either zathras or crucible",
        )

        assert ticket["status"] == "awaiting_customer_guidance"
        assert updated_fields == {}
        assert (
            f"explicitly excludes harness '{selected_harness}'"
            in agent._add_comment.await_args.args[1]
        )

    @pytest.mark.asyncio
    async def test_only_harness_request_rejects_other_triage_selection(self):
        agent, ticket, updated_fields = await _complete_triage_result(
            {
                "benchmark_suite": "uperf",
                "absent_suite": False,
                "directives": {"harness": "crucible"},
            },
            _make_provider(),
            description="Use only zathras",
        )

        assert ticket["status"] == "awaiting_customer_guidance"
        assert updated_fields == {}
        comment = agent._add_comment.await_args.args[1]
        assert "specifies harness 'zathras'" in comment
        assert "selected 'crucible'" in comment

    @pytest.mark.asyncio
    async def test_either_or_request_pauses_for_unlisted_harness(self):
        agent, ticket, updated_fields = await _complete_triage_result(
            {
                "benchmark_suite": "uperf",
                "absent_suite": False,
                "directives": {"harness": "vstorm"},
            },
            _make_provider(),
            description="Use either zathras or crucible",
        )

        assert ticket["status"] == "awaiting_customer_guidance"
        assert updated_fields == {}
        comment = agent._add_comment.await_args.args[1]
        assert "permits harness alternatives (crucible, zathras)" in comment
        assert "selected 'vstorm'" in comment

    @pytest.mark.asyncio
    async def test_invented_suite_is_written_absent_before_dispatch(self):
        """A false-negative LLM flag reaches the existing absent-suite gate."""
        _agent, ticket, updated_fields = await _complete_triage_result(
            {
                "benchmark_suite": "invented-suite",
                "absent_suite": False,
                "directives": {"harness": "crucible"},
            },
            _make_provider(),
        )

        assert ticket["status"] == "awaiting_hardware"
        assert updated_fields["benchmark_suite"] == "invented-suite"
        assert updated_fields["absent_suite"] is True

    @pytest.mark.asyncio
    async def test_user_directive_value_survives_llm_alias_renormalization(self):
        """An LLM alias must not shadow the user's canonical directive value."""
        _agent, ticket, updated_fields = await _complete_triage_result(
            {
                "benchmark_suite": "uperf",
                "absent_suite": False,
                "directives": {"harness": "crucible", "delay_seconds": 20},
            },
            _make_provider(),
            custom_fields={"directives": {"power_off_delay": 10}},
        )

        assert ticket["status"] == "awaiting_hardware"
        assert updated_fields["directives"]["power_off_delay"] == 10


@pytest.mark.asyncio
async def test_triage_tolerates_explicit_null_directives():
    _agent, ticket, updated_fields = await _complete_triage_result(
        {
            "benchmark_suite": "uperf",
            "required_hosts": [{"roles": ["client"]}],
            "directives": {"harness": "crucible"},
        },
        _make_provider(),
        custom_fields={"directives": None},
    )

    assert ticket["status"] == "awaiting_hardware"
    assert updated_fields["directives"]["harness"] == "crucible"


@pytest.mark.asyncio
async def test_no_key_changes_extracted_and_preserved():
    from agents.triage.agent import _LOCAL_TOOLS
    from agents.triage.prompts import TRIAGE_SYSTEM_PROMPT

    submit = next(t for t in _LOCAL_TOOLS if t.name == "submit_triage_result")
    schema = submit.input_schema["properties"]["directives"]["properties"][
        "ssh_key_management"
    ]
    assert schema["enum"] == ["no_changes"]
    assert "copying" in schema["description"]
    assert "benchmark launch" in schema["description"]
    assert "Provisioning-time" in schema["description"]
    assert "do not generate/replace/copy SSH keys on the controller" in (
        TRIAGE_SYSTEM_PROMPT
    )
    _, _, fields = await _complete_triage_result(
        {
            "benchmark_suite": "uperf",
            "required_hosts": [{"roles": ["client"]}],
            "directives": {"ssh_key_management": "no_changes"},
        },
        _make_provider(),
        description="Do not generate, replace, or copy SSH keys.",
    )
    assert fields["directives"]["ssh_key_management"] == "no_changes"
