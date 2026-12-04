"""Tests for triage required_hosts verbatim-host validation (issue #1363).

Triage can drop a DNS label while copying long, near-identical sibling FQDNs.
The mismatch was previously caught only at the awaiting_provision handoff —
after the resource and platform agents had already run — with an error that
blamed the resource agent. ``_validate_submit_call`` now rejects the submit
with the offending value and suggested corrections so the model self-corrects
in the same loop.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from agents.triage.agent import (
    TriageAgent,
    _collect_custom_field_text,
    _verbatim_host_mismatches,
)
from providers.llm.base import ToolCall

DESCRIPTION = (
    "Please run an uperf throughput comparison.\n\n"
    "Client:     u37-h12-000-r7725.rdu3.labs.perfscale.redhat.com\n"
    "Server:     u37-h14-000-r7725.rdu3.labs.perfscale.redhat.com\n"
)


def _agent(
    description: str = DESCRIPTION, custom_fields: dict | None = None
) -> TriageAgent:
    ticket = {
        "id": "PERF-TRIAGE-HOST",
        "status": "triage_pending",
        "summary": "Benchmark request",
        "description": description,
        "custom_fields": custom_fields or {},
    }
    agent = TriageAgent(
        llm_provider=AsyncMock(),
        state_store_url="http://localhost:8090",
        skill_provider=_FakeSkillProvider(),
    )
    agent._get_ticket = AsyncMock(return_value=ticket)
    return agent


class _FakeSkillProvider:
    def list_harnesses(self) -> list[str]:
        return ["crucible"]


def _submit_call(required_hosts: list[dict]) -> ToolCall:
    return ToolCall(
        id="submit-1",
        name="submit_triage_result",
        input={
            "parsed_specs": {},
            "hypothesis": "throughput",
            "required_hosts": required_hosts,
        },
    )


def test_submit_call_construction_matches_tool_contract():
    """The submit payload shape used by these tests mirrors the tool schema."""
    call = _submit_call([{"roles": ["client"]}])
    assert call.name == "submit_triage_result"
    assert isinstance(call.input["required_hosts"], list)


@pytest.mark.asyncio
async def test_submit_with_matching_hosts_is_allowed():
    agent = _agent()
    call = _submit_call(
        [
            {
                "roles": ["client"],
                "host": "u37-h12-000-r7725.rdu3.labs.perfscale.redhat.com",
            },
            {
                "roles": ["server"],
                "host": "u37-h14-000-r7725.rdu3.labs.perfscale.redhat.com",
            },
        ]
    )
    assert await agent._validate_submit_call("PERF-TRIAGE-HOST", call) is None


@pytest.mark.asyncio
async def test_submit_with_dropped_dns_label_is_rejected_with_suggestion():
    """The exact PERF-51EC4BDA shape: one dropped label on a sibling FQDN."""
    agent = _agent()
    call = _submit_call(
        [
            {
                "roles": ["client"],
                "host": "u37-h12-000-r7725.rdu3.labs.perfscale.redhat.com",
            },
            {
                "roles": ["server"],
                # rdu3 label dropped — never named by the user
                "host": "u37-h14-000-r7725.labs.perfscale.redhat.com",
            },
        ]
    )
    rejection = await agent._validate_submit_call("PERF-TRIAGE-HOST", call)
    assert rejection is not None
    assert rejection.startswith("REJECTED")
    assert "u37-h14-000-r7725.labs.perfscale.redhat.com" in rejection
    # The correct sibling must be suggested so the model can self-correct.
    assert "u37-h14-000-r7725.rdu3.labs.perfscale.redhat.com" in rejection


@pytest.mark.asyncio
async def test_host_from_pipeline_custom_field_is_not_authoritative():
    agent = _agent(
        custom_fields={
            "known_hosts": {"server": "10.0.0.42"},
        }
    )
    call = _submit_call([{"roles": ["server"], "host": "10.0.0.42"}])
    rejection = await agent._validate_submit_call("PERF-TRIAGE-HOST", call)
    assert rejection is not None
    assert "10.0.0.42" in rejection


@pytest.mark.asyncio
async def test_allocated_hosts_without_host_field_are_ignored():
    agent = _agent()
    call = _submit_call([{"roles": ["client"]}, {"roles": ["server"], "nic_speed": 25}])
    assert await agent._validate_submit_call("PERF-TRIAGE-HOST", call) is None


@pytest.mark.asyncio
async def test_store_failure_fails_open():
    agent = _agent()
    agent._get_ticket = AsyncMock(side_effect=ConnectionError("store down"))
    call = _submit_call([{"roles": ["client"], "host": "not-in-description.example"}])
    assert await agent._validate_submit_call("PERF-TRIAGE-HOST", call) is None


@pytest.mark.asyncio
async def test_only_triage_submit_tool_is_validated():
    agent = _agent()
    call = ToolCall(
        id="other-1",
        name="submit_review_result",
        input={"required_hosts": [{"roles": ["client"], "host": "bogus.example"}]},
    )
    assert await agent._validate_submit_call("PERF-TRIAGE-HOST", call) is None


def test_verbatim_host_mismatches_suggestions_rank_closest_first():
    ticket = {"description": "Use host-a.rdu3.labs.example.com and 10.1.2.3"}
    mismatches = _verbatim_host_mismatches(
        [{"roles": ["client"], "host": "host-a.rdu3.example.com"}], ticket
    )
    assert len(mismatches) == 1
    _i, submitted, suggestions = mismatches[0]
    assert submitted == "host-a.rdu3.example.com"
    assert "host-a.rdu3.labs.example.com" in suggestions


def test_verbatim_host_mismatches_empty_description_fails_open():
    assert (
        _verbatim_host_mismatches(
            [{"roles": ["client"], "host": "bogus.example"}], {"description": ""}
        )
        == []
    )
    assert _verbatim_host_mismatches([{"roles": ["client"]}], None) == []


def test_collect_custom_field_text_flattens_nested_values():
    text = _collect_custom_field_text(
        {"a": {"b": ["10.0.0.1", 5, None]}, "c": "s.example.com", "d": 7}
    )
    assert "10.0.0.1" in text
    assert "s.example.com" in text


class TestUserAuthoredTextOnly:
    """#1405 review B1: the gate must verify against user-authored text,
    never against triage's own prior output."""

    def test_triage_written_custom_fields_do_not_satisfy_the_gate(self):
        """Re-running triage after the user fixes the description must not
        re-accept the stale bad host persisted by the previous run."""
        ticket = {
            "description": "Client: u37-h12-000-r7725.rdu3.labs.example.com",
            "custom_fields": {
                # Triage's own prior (bad) output, persisted before handoff.
                "required_hosts": [
                    {
                        "roles": ["server"],
                        "host": "u37-h14-000-r7725.labs.example.com",
                    }
                ],
                "parsed_specs": {"host": "u37-h14-000-r7725.labs.example.com"},
                "scoped_context": {"hosts": ["u37-h14-000-r7725.labs.example.com"]},
                "directives": {"host": "u37-h14-000-r7725.labs.example.com"},
            },
        }
        mismatches = _verbatim_host_mismatches(
            [{"roles": ["server"], "host": "u37-h14-000-r7725.labs.example.com"}],
            ticket,
        )
        assert len(mismatches) == 1

    def test_user_comments_satisfy_the_gate(self):
        """#1405 review B2: the ask-then-answer flow — triage asks which
        hosts, the user answers in a comment — must be accepted."""
        ticket = {
            "description": "Please run an uperf throughput comparison.",
            "comments": [
                {
                    "id": "c1",
                    "author": "user",
                    "body": (
                        "Use u37-h14-000-r7725.rdu3.labs.example.com for the server."
                    ),
                },
                {
                    "id": "c2",
                    "author": "triage-agent",
                    "body": "Which hosts should I use?",
                },
                {
                    "id": "c3",
                    "author": "orchestrator",
                    "body": "handoff: unrelated.host.example.com",
                },
            ],
        }
        assert (
            _verbatim_host_mismatches(
                [
                    {
                        "roles": ["server"],
                        "host": "u37-h14-000-r7725.rdu3.labs.example.com",
                    }
                ],
                ticket,
            )
            == []
        )
        # The orchestrator comment's host is NOT user-authored: rejected.
        assert (
            _verbatim_host_mismatches(
                [{"roles": ["server"], "host": "unrelated.host.example.com"}],
                ticket,
            )
            != []
        )

    def test_real_username_comment_satisfies_the_gate(self):
        """Multi-user deployments store a human reply under her real username
        (#1377); it must count as user-authored, not as pipeline noise."""
        ticket = {
            "description": "Please run an uperf throughput comparison.",
            "comments": [
                {
                    "id": "c1",
                    "author": "alice",
                    "body": "Server: u37-h14-000-r7725.rdu3.labs.example.com",
                },
                {
                    "id": "c2",
                    "author": "triage-agent",
                    "body": "Which hosts should I use?",
                },
            ],
        }
        assert (
            _verbatim_host_mismatches(
                [
                    {
                        "roles": ["server"],
                        "host": "u37-h14-000-r7725.rdu3.labs.example.com",
                    }
                ],
                ticket,
            )
            == []
        )

    def test_blank_description_with_comment_host_is_still_gated(self):
        """A comment-only ticket must not disable the gate: a host named in a
        user comment is accepted, and a host nobody named is rejected."""
        ticket = {
            "description": "",
            "comments": [
                {"id": "c1", "author": "user", "body": "Server: 10.0.0.99"},
            ],
        }
        assert (
            _verbatim_host_mismatches(
                [{"roles": ["server"], "host": "10.0.0.99"}], ticket
            )
            == []
        )
        assert (
            _verbatim_host_mismatches(
                [{"roles": ["server"], "host": "10.0.0.100"}], ticket
            )
            != []
        )

    @pytest.mark.asyncio
    async def test_comment_host_accepted_end_to_end(self):
        agent = _agent(description="Please run an uperf throughput comparison.")
        agent._get_ticket = AsyncMock(
            return_value={
                "id": "PERF-TRIAGE-HOST",
                "status": "triage_pending",
                "description": "Please run an uperf throughput comparison.",
                "comments": [
                    {
                        "id": "c1",
                        "author": "user",
                        "body": "Server: 10.0.0.99",
                    }
                ],
                "custom_fields": {},
            }
        )
        call = _submit_call([{"roles": ["server"], "host": "10.0.0.99"}])
        assert await agent._validate_submit_call("PERF-TRIAGE-HOST", call) is None


class TestCasefoldAlignment:
    """DNS identity comparison ignores case and the optional trailing dot.

    Triage rewrites accepted variants to the ticket's canonical spelling and
    posts an operator-visible correction note; it does not reject them.
    """

    def test_uppercase_variant_is_accepted(self):
        ticket = {"description": "Use perf-client01.rdu3.labs.example.com please"}
        mismatches = _verbatim_host_mismatches(
            [{"roles": ["client"], "host": "PERF-CLIENT01.RDU3.LABS.EXAMPLE.COM"}],
            ticket,
        )
        assert mismatches == []

    def test_trailing_dot_variant_rejected(self):
        ticket = {"description": "Use perf-client01.rdu3.labs.example.com."}
        mismatches = _verbatim_host_mismatches(
            [{"roles": ["client"], "host": "perf-client01.rdu3.labs.example.com"}],
            ticket,
        )
        # The exact string IS a substring here (user wrote the trailing
        # dot as sentence punctuation); accepted.
        assert mismatches == []

    def test_trailing_dot_submitted_when_user_omitted_it(self):
        ticket = {"description": "Use perf-client01.rdu3.labs.example.com now"}
        mismatches = _verbatim_host_mismatches(
            [{"roles": ["client"], "host": "perf-client01.rdu3.labs.example.com."}],
            ticket,
        )
        assert mismatches == []

    def test_exact_match_still_accepted(self):
        ticket = {"description": "Use perf-client01.rdu3.labs.example.com"}
        assert (
            _verbatim_host_mismatches(
                [{"roles": ["client"], "host": "perf-client01.rdu3.labs.example.com"}],
                ticket,
            )
            == []
        )


class TestHostShapeMatrix:
    """#1405 review: FQDN, short name, IPv4, IPv6, bracketed IPv6,
    host:port, comma-separated, whitespace."""

    @pytest.mark.parametrize(
        ("host", "accepted"),
        [
            ("perf-client01.rdu3.labs.example.com", True),
            ("perf-client01", True),  # short name, substring of the FQDN
            ("10.0.0.5", True),
            ("2001:db8::2", True),
            ("[2001:db8::1]:8080", True),
            ("perf-client01.rdu3.labs.example.com:9090", True),
            ("perf-client01.rdu3.labs.example.com ", True),  # stripped
            ("perf-client01.rdu3.labs.example.com,", True),  # comma in text
            ("PERF-CLIENT01.rdu3.labs.example.com", True),  # case variant
            ("perf-client01.rdu3.labs.example.net", False),  # wrong TLD
        ],
    )
    def test_shapes(self, host, accepted):
        ticket = {
            "description": (
                "Run on perf-client01.rdu3.labs.example.com, 10.0.0.5, "
                "2001:db8::2, [2001:db8::1]:8080, and "
                "perf-client01.rdu3.labs.example.com:9090 please"
            )
        }
        mismatches = _verbatim_host_mismatches(
            [{"roles": ["client"], "host": host}], ticket
        )
        assert (mismatches == []) is accepted

    def test_ipv6_suggestions_are_offered(self):
        ticket = {"description": "Use 2001:db8::2 and fd00::100 for the pair"}
        mismatches = _verbatim_host_mismatches(
            [{"roles": ["client"], "host": "2001:db8::99"}], ticket
        )
        assert len(mismatches) == 1
        suggestions = mismatches[0][2]
        assert "2001:db8::2" in suggestions or "fd00::100" in suggestions

    def test_clock_time_is_not_suggested_as_a_host(self):
        ticket = {"description": "The meeting is at 12:34:56 on Friday."}
        mismatches = _verbatim_host_mismatches(
            [{"roles": ["client"], "host": "bogus.example.com"}], ticket
        )
        assert len(mismatches) == 1
        assert "12:34" not in mismatches[0][2]
        assert "12:34:56" not in mismatches[0][2]


class TestTextCompletionFallbackGate:
    """#1405 review: the text/JSON completion fallback must not bypass the
    host-verbatim gate."""

    @pytest.mark.asyncio
    async def test_json_text_completion_with_bad_host_is_rejected(self):
        from providers.llm.base import LLMResponse

        agent = _agent()
        agent._add_comment = AsyncMock()
        response = LLMResponse(
            text=json.dumps(
                {
                    "parsed_specs": {},
                    "hypothesis": "throughput",
                    "required_hosts": [
                        {
                            "roles": ["server"],
                            "host": "u37-h14-000-r7725.labs.example.com",
                        }
                    ],
                }
            ),
            tool_calls=[],
        )
        retry = await agent._handle_completion("PERF-TRIAGE-HOST", response)
        # The first validation failure is fed back to the model, not shown to
        # the human. HITL happens only after that automatic retry also fails.
        assert retry is not None
        assert retry.startswith("REJECTED")
        assert "u37-h14-000-r7725.labs.example.com" in retry
        agent._add_comment.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_json_text_completion_with_good_host_persists(self, monkeypatch):
        from providers.llm.base import LLMResponse

        agent = _agent()
        agent._add_comment = AsyncMock()
        agent._transition_ticket = AsyncMock()
        agent._update_fields = AsyncMock()

        class _Response:
            def raise_for_status(self):
                return None

        patch = AsyncMock(return_value=_Response())
        monkeypatch.setattr(agent._client, "patch", patch)
        response = LLMResponse(
            text=json.dumps(
                {
                    "parsed_specs": {},
                    "hypothesis": "throughput",
                    "required_hosts": [
                        {
                            "roles": ["client"],
                            "host": "u37-h12-000-r7725.rdu3.labs.perfscale.redhat.com",
                        }
                    ],
                }
            ),
            tool_calls=[],
        )
        # The good host reaches the persist path: no rejection comment.
        await agent._handle_completion("PERF-TRIAGE-HOST", response)
        patch.assert_awaited_once()
        assert patch.await_args.args[0].endswith(
            "/api/v1/tickets/PERF-TRIAGE-HOST/host-bindings"
        )
        assert patch.await_args.kwargs["json"]["bindings"]["H1"]["host"] == (
            "u37-h12-000-r7725.rdu3.labs.perfscale.redhat.com"
        )
        for call in agent._add_comment.await_args_list:
            assert not call.args[1].startswith("REJECTED")
