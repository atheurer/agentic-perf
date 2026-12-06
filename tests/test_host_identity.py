"""Host-identity extraction and transcription recovery (#1381)."""

from __future__ import annotations

import json
from copy import deepcopy
from unittest.mock import AsyncMock, MagicMock

import pytest

from providers.host_identity import (
    collect_host_candidates,
    extract_host_identities,
    format_host_candidate_table,
    is_human_authored_comment,
    resolve_host_binding,
    resolve_submitted_host,
    ticket_host_identity_addresses,
)

_DESCRIPTION = """
Client: dhcp-10-26-9-207.perf.eng.bos2.dc.redhat.com
Server: u37-h12-000-r7725.rdu3.labs.perfscale.redhat.com
        u37-h14-000-r7725.rdu3.labs.perfscale.redhat.com
Also available: 10.0.0.5 and fd00::1 if needed.
"""


class TestExtractHostIdentities:
    def test_extracts_fqdns_and_ips(self):
        found = extract_host_identities(_DESCRIPTION)
        assert "dhcp-10-26-9-207.perf.eng.bos2.dc.redhat.com" in found
        assert "u37-h12-000-r7725.rdu3.labs.perfscale.redhat.com" in found
        assert "u37-h14-000-r7725.rdu3.labs.perfscale.redhat.com" in found
        assert "10.0.0.5" in found
        assert "fd00::1" in found

    def test_ignores_sentences_and_versions(self):
        found = extract_host_identities(
            "RHEL 9.8 with kernel-rt 5.14.0-70.13.1. Run for 30 seconds."
        )
        assert found == set()

    def test_empty_and_non_string(self):
        assert extract_host_identities("") == set()

    def test_trailing_dot_is_extracted_without_root_label(self):
        assert extract_host_identities("Use h1.site.example.com. now.") == {
            "h1.site.example.com"
        }


class TestHumanAuthoredComment:
    def test_human_authors_are_authoritative(self):
        assert is_human_authored_comment({"author": "user"})
        assert is_human_authored_comment({"author": "requester"})

    def test_agent_and_system_authors_are_not_authoritative(self):
        for author in (
            "system",
            "orchestrator",
            "triage-agent",
            "resource-agent",
            "resource-agent/setup_ssh",
            "system/install_harness",
            "fleet-coordinator",
            "image-builder",
            "chat-agent",
            "benchmark",
            "benchmark-agent/execute_benchmark",
        ):
            assert not is_human_authored_comment({"author": author})

    def test_malformed_comment_is_not_authoritative(self):
        assert not is_human_authored_comment("not a comment")
        assert not is_human_authored_comment({"author": ""})


class TestResolveSubmittedHost:
    def test_exact_case_insensitive_match(self):
        canonical, reason = resolve_submitted_host(
            "U37-H12-000-R7725.rdu3.labs.perfscale.redhat.com",
            ["u37-h12-000-r7725.rdu3.labs.perfscale.redhat.com"],
        )
        assert canonical == "u37-h12-000-r7725.rdu3.labs.perfscale.redhat.com"
        assert reason == "exact"

    def test_trailing_dot_matches_without_trailing_dot(self):
        canonical, reason = resolve_submitted_host(
            "h1.site.example.com.",
            ["h1.site.example.com"],
        )
        assert canonical == "h1.site.example.com"
        assert reason == "exact"

        canonical, reason = resolve_submitted_host(
            "h1.site.example.com",
            ["h1.site.example.com."],
        )
        assert canonical == "h1.site.example.com"
        assert reason == "exact"

    def test_recovers_one_omitted_interior_label(self):
        # The observed failure (#1381): the 'rdu3.' label was dropped.
        canonical, reason = resolve_submitted_host(
            "u37-h14-000-r7725.labs.perfscale.redhat.com",
            [
                "u37-h12-000-r7725.rdu3.labs.perfscale.redhat.com",
                "u37-h14-000-r7725.rdu3.labs.perfscale.redhat.com",
            ],
        )
        assert canonical == "u37-h14-000-r7725.rdu3.labs.perfscale.redhat.com"
        assert "one omitted" in reason

    def test_multiple_label_deletion_is_not_recovered(self):
        canonical, _ = resolve_submitted_host(
            "u37-h14-000-r7725.redhat.com",
            ["u37-h14-000-r7725.rdu3.labs.perfscale.redhat.com"],
        )
        assert canonical is None

    def test_first_or_last_label_change_is_not_recovered(self):
        canonical, _ = resolve_submitted_host(
            "x37-h14-000-r7725.rdu3.labs.perfscale.redhat.com",
            ["u37-h14-000-r7725.rdu3.labs.perfscale.redhat.com"],
        )
        assert canonical is None
        canonical, _ = resolve_submitted_host(
            "u37-h14-000-r7725.rdu3.labs.perfscale.redhat.org",
            ["u37-h14-000-r7725.rdu3.labs.perfscale.redhat.com"],
        )
        assert canonical is None

    def test_ambiguous_single_label_deletion_is_rejected(self):
        canonical, _ = resolve_submitted_host(
            "host.labs.example.com",
            ["host.a.labs.example.com", "host.b.labs.example.com"],
        )
        assert canonical is None

    def test_ip_literals_are_exact_match_only(self):
        canonical, reason = resolve_submitted_host("10.0.0.5", ["10.0.0.5"])
        assert canonical == "10.0.0.5"
        assert reason == "exact"
        canonical, _ = resolve_submitted_host("10.0.0.6", ["10.0.0.5"])
        assert canonical is None


class TestTriageHostIdentityCorrections:
    """The triage completion applies recovery and rejection (#1381)."""

    @staticmethod
    def _run(required_hosts, result, description=_DESCRIPTION, comments=None):
        from agents.triage.agent import _apply_host_identity_corrections

        ticket = {
            "id": "PERF-TEST",
            "summary": "network throughput on named hosts",
            "description": description,
            "comments": comments or [],
        }
        return _apply_host_identity_corrections(required_hosts, result, ticket)

    def test_recoverable_transcription_is_corrected_everywhere(self):
        required_hosts = [
            {"roles": ["server"], "host": "u37-h14-000-r7725.labs.perfscale.redhat.com"}
        ]
        result = {
            "parsed_specs": {
                "server_host": "u37-h14-000-r7725.labs.perfscale.redhat.com"
            },
            "scoped_context": {
                "resource": (
                    "Use u37-h14-000-r7725.labs.perfscale.redhat.com as server"
                )
            },
            "execution_plan": [
                {
                    "agent_type": "resource",
                    "params": {
                        "required_hosts": [
                            {
                                "roles": ["server"],
                                "host": ("u37-h14-000-r7725.labs.perfscale.redhat.com"),
                            }
                        ],
                        "scoped_context": {
                            "resource": (
                                "Connect to "
                                "u37-h14-000-r7725.labs.perfscale.redhat.com."
                            )
                        },
                    },
                }
            ],
        }
        error, note = self._run(required_hosts, result)
        assert error is None
        canonical = "u37-h14-000-r7725.rdu3.labs.perfscale.redhat.com"
        bad = "u37-h14-000-r7725.labs.perfscale.redhat.com"
        assert f"{bad!r} -> {canonical!r}" in note
        assert required_hosts[0]["host"] == canonical
        assert result["parsed_specs"]["server_host"] == canonical
        assert result["scoped_context"]["resource"] == f"Use {canonical} as server"
        step_params = result["execution_plan"][0]["params"]
        assert step_params["required_hosts"][0]["host"] == canonical
        assert step_params["scoped_context"]["resource"] == f"Connect to {canonical}."

    def test_unmatched_host_with_near_miss_evidence_rejects(self):
        required_hosts = [
            {
                "roles": ["server"],
                "host": "u37-h14-000-r7725.rdu3.labs.perfscale.example.com",
            }
        ]
        error, note = self._run(required_hosts, {})
        assert error is not None
        assert "verbatim" in error
        assert "u37-h14-000-r7725" in error
        assert note == ""

    def test_host_without_near_miss_evidence_is_left_alone(self):
        # The identity may come from a clarification comment; without
        # related hosts in the text, rejection would be a false positive.
        required_hosts = [{"roles": ["server"], "host": "elsewhere.example.org"}]
        error, note = self._run(required_hosts, {})
        assert error is None
        assert note == ""
        assert required_hosts[0]["host"] == "elsewhere.example.org"

    def test_exact_ip_and_fqdn_pass_untouched(self):
        required_hosts = [
            {"roles": ["client"], "host": "10.0.0.5"},
            {
                "roles": ["server"],
                "host": "u37-h12-000-r7725.rdu3.labs.perfscale.redhat.com",
            },
        ]
        error, note = self._run(required_hosts, {})
        assert error is None
        assert note == ""

    def test_case_insensitive_match_is_rewritten_to_ticket_spelling(self):
        canonical = "u37-h12-000-r7725.rdu3.labs.perfscale.redhat.com"
        required_hosts = [{"roles": ["server"], "host": canonical.upper()}]
        result = {"scoped_context": {"resource": f"Use {canonical.upper()}."}}
        error, note = self._run(required_hosts, result)
        assert error is None
        assert required_hosts[0]["host"] == canonical
        assert result["scoped_context"]["resource"] == f"Use {canonical}."
        assert f"{canonical.upper()!r} -> {canonical!r}" in note

    def test_ip_family_is_not_near_miss_evidence(self):
        required_hosts = [{"roles": ["server"], "host": "10.9.9.9"}]
        error, note = self._run(
            required_hosts,
            {},
            description="the client is 10.1.1.5",
        )
        assert error is None
        assert note == ""
        assert required_hosts[0]["host"] == "10.9.9.9"

    def test_shared_site_suffix_is_not_near_miss_evidence(self):
        required_hosts = [{"roles": ["server"], "host": "other-host.site.example.com"}]
        error, note = self._run(
            required_hosts,
            {},
            description="the client is client-host.other.example.com",
        )
        assert error is None
        assert note == ""

    def test_plan_step_near_miss_rejects_before_plan_is_stored(self):
        result = {
            "execution_plan": [
                {
                    "agent_type": "resource",
                    "params": {
                        "required_hosts": [
                            {
                                "roles": ["server"],
                                "host": (
                                    "u37-h14-000-r7725.rdu3.labs.perfscale.example.com"
                                ),
                            }
                        ]
                    },
                }
            ],
        }
        error, note = self._run([], result)
        assert error is not None
        assert "execution_plan[0].params.required_hosts" in error
        assert note == ""

    def test_no_host_text_skips_validation(self):
        required_hosts = [{"roles": ["server"], "host": "anything.example.com"}]
        error, note = self._run(
            required_hosts, {}, description="no hosts named here at all"
        )
        assert error is None
        assert note == ""


def test_handoff_failure_names_triage_as_the_source():
    """#1381: the handoff message must blame the stage that supplied the
    bad value, not the resource agent echoing it."""
    ticket = {
        "custom_fields": {
            "resource_provider": "user_provided",
            "required_hosts": [
                {"roles": ["server"], "host": "bad.example.com"},
            ],
            "assigned_hardware_ips": {
                "controller": "good.example.com",
                "targets": ["good2.example.com"],
            },
        }
    }
    from orchestrator.handoff import check_handoff

    ok, reason = check_handoff("awaiting_provision", ticket)
    assert not ok
    assert "triage stage" in reason
    assert "resource agent cannot repair" in reason


def test_triage_rejection_comment_does_not_authorize_bad_host_on_rerun():
    """#1381: the rejection message contains the bad host; rerun must reject it."""
    bad = "u37-h14-000-r7725.perfscale.redhat.com"
    required = [{"roles": ["server"], "host": bad}]
    run = TestTriageHostIdentityCorrections._run

    first_error, _ = run(required, {})
    assert first_error is not None

    rerun_error, _ = run(
        [{"roles": ["server"], "host": bad}],
        {},
        comments=[
            {
                "author": "triage-agent",
                "body": f"**Triage validation failed:** - {bad!r}: no match",
            }
        ],
    )
    assert rerun_error is not None
    assert bad in rerun_error


def test_triage_correction_comment_does_not_short_circuit_rerun_correction():
    """#1381: a prior correction note echoes the bad spelling but is not evidence."""
    bad = "u37-h14-000-r7725.labs.perfscale.redhat.com"
    good = "u37-h14-000-r7725.rdu3.labs.perfscale.redhat.com"
    run = TestTriageHostIdentityCorrections._run

    required = [{"roles": ["server"], "host": bad}]
    error, note = run(required, {})
    assert error is None
    assert required[0]["host"] == good
    assert bad in note

    required = [{"roles": ["server"], "host": bad}]
    error, note = run(
        required,
        {},
        comments=[
            {
                "author": "triage-agent",
                "body": (
                    "Corrected host identity transcription against the ticket "
                    f"text: {bad!r} -> {good!r}"
                ),
            }
        ],
    )
    assert error is None
    assert required[0]["host"] == good
    assert f"{bad!r} -> {good!r}" in note


def test_agent_comment_is_not_the_only_authority_for_a_bad_host():
    """#1381: only human-authored comments contribute host candidates."""
    bad = "u37-h14-000-r7725.perfscale.redhat.com"
    for author in (
        "triage-agent",
        "resource-agent",
        "chat-agent",
        "benchmark",
        "benchmark-agent/execute_benchmark",
    ):
        rejection, _note = TestTriageHostIdentityCorrections._run(
            [{"roles": ["server"], "host": bad}],
            {},
            comments=[{"author": author, "body": f"use {bad} instead"}],
        )
        assert rejection is not None, author
        assert bad in rejection


def test_comment_authoritative_host_not_rejected():
    """#1381: a host introduced by a user clarification comment must not
    be rejected for not appearing in the description."""
    from agents.triage.agent import _apply_host_identity_corrections

    ticket = {
        "summary": "benchmark",
        "description": "run uperf on host-a.site.example.com",
        "comments": [
            {
                "author": "requester",
                "body": "actually use host-b.site.example.com instead",
            }
        ],
    }
    required = [{"host": "host-b.site.example.com", "role": "client"}]
    rejection, _note = _apply_host_identity_corrections(required, {}, ticket)
    assert rejection is None
    assert required[0]["host"] == "host-b.site.example.com"


def test_system_comment_hosts_are_not_authoritative():
    """#1381: orchestrator/system comment text must not widen the
    authoritative candidate set."""
    from agents.triage.agent import _apply_host_identity_corrections

    ticket = {
        "summary": "benchmark",
        "description": "run uperf on host-a.site.example.com",
        "comments": [
            {
                "author": "orchestrator",
                "body": "retrying with host-a.other.example.com",
            }
        ],
    }
    required = [{"host": "host-a.other.example.com", "role": "client"}]
    rejection, _note = _apply_host_identity_corrections(required, {}, ticket)
    assert rejection is not None
    assert "host-a.other.example.com" in rejection


class _FakeSkillProvider:
    def list_harnesses(self) -> list[str]:
        return ["crucible"]


def _triage_ticket(
    description: str = _DESCRIPTION,
    *,
    comments: list[dict] | None = None,
    custom_fields: dict | None = None,
) -> dict:
    return {
        "id": "PERF-HOST-REFS",
        "status": "triage_pending",
        "summary": "network throughput on named hosts",
        "description": description,
        "comments": comments or [],
        "custom_fields": custom_fields or {},
    }


def _triage_agent(ticket: dict, llm_provider=None):
    from agents.triage.agent import TriageAgent

    agent = TriageAgent(
        llm_provider=llm_provider or AsyncMock(),
        state_store_url="http://localhost:8090",
        skill_provider=_FakeSkillProvider(),
    )
    agent._get_ticket = AsyncMock(return_value=ticket)
    agent._add_comment = AsyncMock()
    agent._transition_ticket = AsyncMock()
    agent._emit = MagicMock()
    return agent


class _ScriptedLLM:
    def __init__(self, responses: list):
        self.responses = responses
        self.messages: list[list[dict]] = []

    async def complete(
        self,
        system_prompt: str,
        messages: list[dict],
        tools: list | None = None,
        max_tokens: int | None = None,
        timeout: float | None = None,
    ):
        self.messages.append(deepcopy(messages))
        return self.responses.pop(0)


def _submit_call(required_hosts: list[dict]) -> object:
    from providers.llm.base import ToolCall

    return ToolCall(
        id="submit-host-refs",
        name="submit_triage_result",
        input={
            "parsed_specs": {},
            "hypothesis": "throughput",
            "required_hosts": required_hosts,
        },
    )


class TestHostCandidateTable:
    def test_explicit_ssh_aliases_register_as_role_bound_references(self):
        from agents.triage.agent import _resolve_triage_host_bindings
        from providers.host_identity import resolve_app_host_reference

        ticket = _triage_ticket(
            description=(
                "Use controller `ci-controller`, client `ci-sut1`, "
                "and server `ci-sut2`."
            )
        )
        candidates = collect_host_candidates(ticket)
        assert [(c["ref"], c["host"]) for c in candidates] == [
            ("H1", "ci-controller"),
            ("H2", "ci-sut1"),
            ("H3", "ci-sut2"),
        ]
        required = [
            {"roles": ["controller"], "host_ref": "H1"},
            {"roles": ["client"], "host_ref": "H2"},
            {"roles": ["server"], "host_ref": "H3"},
        ]
        error, _note, bindings = _resolve_triage_host_bindings(required, {}, ticket)
        assert error is None
        for ref, role, host in (
            ("H1", "controller", "ci-controller"),
            ("H2", "client", "ci-sut1"),
            ("H3", "server", "ci-sut2"),
        ):
            assert bindings[ref]["roles"] == [role]
            assert resolve_app_host_reference(ref, bindings, role=role) == (host, None)
        assert resolve_app_host_reference("ci-sut", bindings)[0] is None

    @pytest.mark.parametrize(
        ("prefix", "alias"),
        [
            ("client ", "web1"),
            ("server ", "sut2"),
            ("host ", "ci-01"),
            ("controller: ", "Alpha"),
            ("endpoint=", "worker"),
            ("server ssh ", "primary"),
            ("client alias ", "source"),
            ("endpoint hostname ", "edge"),
            ("host ssh alias: ", "jump"),
        ],
    )
    def test_declared_alias_forms(self, prefix: str, alias: str) -> None:
        ticket = _triage_ticket(description=f"{prefix}`{alias}`")
        assert [c["host"] for c in collect_host_candidates(ticket)] == [alias]
        assert ticket_host_identity_addresses(ticket) == {alias}

    @pytest.mark.parametrize(
        "description",
        [
            "Set the client `mode` to fast",
            "The server `role` is worker",
            "Pick the host `type` now",
            "Use endpoint `release` here",
            "Check the client `cpu` usage",
            "Record the server `state`",
            "Report the host `version`",
            "Review the controller `policy`",
        ],
    )
    def test_role_proximate_prose_is_excluded(self, description: str) -> None:
        ticket = _triage_ticket(description=description)
        assert collect_host_candidates(ticket) == []
        assert ticket_host_identity_addresses(ticket) == set()

    @pytest.mark.parametrize(
        "value",
        [
            "/etc/passwd",
            "../../etc/shadow",
            "user@host",
            "web1;rm -rf",
            "$(whoami)",
            "bad-",
            "-bad",
            "bad..host",
            "a b",
        ],
    )
    def test_malformed_declared_alias_is_excluded(self, value: str) -> None:
        ticket = _triage_ticket(description=f"server: `{value}`")
        assert collect_host_candidates(ticket) == []

    def test_build_target_is_not_a_host_declaration(self) -> None:
        ticket = _triage_ticket(
            description="Use the build target `release` for this ticket"
        )
        assert collect_host_candidates(ticket) == []

    def test_controller_colon_preserves_alias_spelling_and_order(self) -> None:
        ticket = _triage_ticket(
            description="Use client.example.com, controller: `CI-Control`, and endpoint=`ci-sut`."
        )
        assert [(c["ref"], c["host"]) for c in collect_host_candidates(ticket)] == [
            ("H1", "client.example.com"),
            ("H2", "CI-Control"),
            ("H3", "ci-sut"),
        ]

    def test_unquoted_or_machine_supplied_short_names_are_not_candidates(self):
        ticket = _triage_ticket(
            description="Use server h14; use `ordinary-text` for planning.",
            comments=[{"author": "resource-agent", "body": "server `bad-alias`"}],
        )
        assert collect_host_candidates(ticket) == []
        assert collect_host_candidates(_triage_ticket(description="server `H2`")) == []

    def test_candidates_are_ordered_and_have_provenance(self):
        candidates = collect_host_candidates(_triage_ticket())
        assert candidates[0]["ref"] == "H1"
        assert candidates[0]["host"] == "dhcp-10-26-9-207.perf.eng.bos2.dc.redhat.com"
        assert candidates[0]["source"] == "description"
        assert candidates[1]["ref"] == "H2"
        assert candidates[2]["ref"] == "H3"

    def test_candidate_table_is_rendered_before_the_llm_call(self):
        agent = _triage_agent(_triage_ticket())
        content = agent._build_messages(_triage_ticket())[0]["content"]
        assert "## Host Candidates" in content
        assert "| H1 | description |" in content
        assert "u37-h14-000-r7725.rdu3.labs.perfscale.redhat.com" in content

    def test_human_comment_author_is_recorded_as_provenance(self):
        ticket = _triage_ticket(
            description="run uperf",
            comments=[{"author": "alice", "body": "server: host-a.site.example.com"}],
        )
        candidates = collect_host_candidates(ticket)
        assert candidates == [
            {
                "ref": "H1",
                "host": "host-a.site.example.com",
                "source": "comment",
                "author": "alice",
            }
        ]
        assert "comment by alice" in format_host_candidate_table(candidates)

    def test_previous_messages_never_contributes_host_candidates(self):
        from agents.triage.agent import _resolve_triage_host_bindings

        bad = "bad.example.com"
        ticket = _triage_ticket(
            description="Use good.example.com for the server",
            custom_fields={
                "previous_messages": [
                    {
                        "role": "assistant",
                        "content": json.dumps({"required_hosts": [{"host": bad}]}),
                    },
                    {
                        "role": "user",
                        "content": f"REJECTED: received={bad!r}; expected='good.example.com'",
                    },
                ]
            },
        )
        candidates = collect_host_candidates(ticket)
        assert [candidate["host"] for candidate in candidates] == ["good.example.com"]

        required = [{"roles": ["server"], "host": bad}]
        error, _note, bindings = _resolve_triage_host_bindings(required, {}, ticket)
        assert error is not None
        assert bad in error
        assert bindings == {}

    def test_pipeline_custom_fields_are_not_candidate_evidence(self):
        ticket = _triage_ticket(
            description="Use good.example.com for the server",
            custom_fields={
                "known_hosts": {"server": "bad-from-field.example.com"},
                "required_hosts": [{"roles": ["server"], "host": "bad.example.com"}],
            },
        )
        hosts = {candidate["host"] for candidate in collect_host_candidates(ticket)}
        assert hosts == {"good.example.com"}

    @pytest.mark.parametrize(
        "author",
        [
            "fleet-coordinator",
            "image-builder",
            "resource-agent/setup_ssh",
            "system/install_harness",
        ],
    )
    def test_machine_comment_authors_do_not_create_candidates(self, author):
        ticket = _triage_ticket(
            description="run a benchmark",
            comments=[
                {
                    "author": author,
                    "body": "diagnostic echo: bad.example.com",
                }
            ],
        )
        assert collect_host_candidates(ticket) == []


class TestResolveHostBinding:
    def test_model_chosen_ref_resolves_and_records_provenance(self):
        from agents.triage.agent import _resolve_triage_host_bindings

        ticket = _triage_ticket()
        required = [{"roles": ["server"], "host_ref": "H3"}]
        result = {
            "scoped_context": {"resource": "Use H3 as the server"},
            "execution_plan": [
                {
                    "agent_type": "resource",
                    "params": {
                        "required_hosts": [{"roles": ["client"], "host_ref": "H1"}]
                    },
                }
            ],
        }
        error, note, bindings = _resolve_triage_host_bindings(required, result, ticket)
        assert error is None
        assert note == ""
        assert required[0]["host"] == (
            "u37-h14-000-r7725.rdu3.labs.perfscale.redhat.com"
        )
        assert required[0]["host_ref"] == "H3"
        assert required[0]["host_provenance"]["source"] == "description"
        assert bindings["H3"]["host"] == required[0]["host"]
        assert result["scoped_context"]["resource"] == (
            "Use u37-h14-000-r7725.rdu3.labs.perfscale.redhat.com as the server"
        )
        step_host = result["execution_plan"][0]["params"]["required_hosts"][0]
        assert step_host["host"] == "dhcp-10-26-9-207.perf.eng.bos2.dc.redhat.com"
        assert step_host["host_ref"] == "H1"

    def test_unknown_ref_is_rejected_with_valid_refs(self):
        candidates = collect_host_candidates(_triage_ticket())
        binding, issue = resolve_host_binding(
            {"roles": ["server"], "host_ref": "H99"},
            candidates,
            location="required_hosts[0]",
        )
        assert binding is None
        assert issue is not None
        assert "unknown host_ref" in issue["reason"]
        assert "H1" in issue["expected"]

    def test_ambiguous_ref_is_rejected(self):
        from providers.host_identity import resolve_host_ref

        canonical, reason = resolve_host_ref(
            "H1",
            [
                {"ref": "H1", "host": "one.example.com", "source": "description"},
                {"ref": "H1", "host": "two.example.com", "source": "summary"},
            ],
        )
        assert canonical is None
        assert "ambiguous host_ref" in reason

    def test_exact_free_text_candidate_is_accepted_and_given_a_ref(self):
        from agents.triage.agent import _resolve_triage_host_bindings

        required = [
            {
                "roles": ["server"],
                "host": "U37-H12-000-R7725.RDU3.LABS.PERFSCALE.REDHAT.COM.",
            }
        ]
        error, note, bindings = _resolve_triage_host_bindings(
            required, {}, _triage_ticket()
        )
        assert error is None
        assert required[0]["host_ref"] == "H2"
        assert required[0]["host"] == (
            "u37-h12-000-r7725.rdu3.labs.perfscale.redhat.com"
        )
        assert required[0]["host_provenance"]["resolution"] == "exact_free_text"
        assert "H2" in bindings
        assert "U37-H12" in note

    def test_free_text_near_miss_is_rejected_not_fuzzy_matched(self):
        from agents.triage.agent import _resolve_triage_host_bindings

        required = [
            {
                "roles": ["server"],
                "host": "u37-h14-000-r7725.labs.perfscale.redhat.com",
            }
        ]
        error, _note, bindings = _resolve_triage_host_bindings(
            required, {}, _triage_ticket()
        )
        assert error is not None
        assert "REJECTED" in error
        assert "received=" in error
        assert "expected=" in error
        assert "closest=" in error
        assert bindings == {}
        assert "host_ref" not in required[0]

    def test_no_candidates_allows_free_text_with_no_candidate_ref(self):
        from agents.triage.agent import _resolve_triage_host_bindings

        required = [{"roles": ["server"], "host": "anything.example.com"}]
        ticket = _triage_ticket(description="run a benchmark with no host names")
        error, note, bindings = _resolve_triage_host_bindings(required, {}, ticket)
        assert error is None
        assert note == ""
        assert bindings == {}
        assert required[0]["host"] == "anything.example.com"
        assert required[0]["host_provenance"]["source"] == "free_text"


class TestAutomaticHostIdentityRetry:
    @pytest.mark.asyncio
    async def test_retry_with_host_ref_succeeds_without_hitl(self):
        ticket = _triage_ticket()
        agent = _triage_agent(ticket)
        bad = _submit_call(
            [
                {
                    "roles": ["server"],
                    "host": "u37-h14-000-r7725.labs.perfscale.redhat.com",
                }
            ]
        )
        retry = await agent._validate_submit_call(ticket["id"], bad)
        assert retry is not None
        assert retry.startswith("REJECTED")
        assert "expected=" in retry
        assert "received=" in retry
        assert "closest=" in retry
        agent._transition_ticket.assert_not_awaited()

        good = _submit_call([{"roles": ["server"], "host_ref": "H3"}])
        assert await agent._validate_submit_call(ticket["id"], good) is None
        agent._transition_ticket.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_second_failure_moves_to_hitl_with_per_host_diff(self):
        from providers.llm.base import LLMResponse

        ticket = _triage_ticket()
        agent = _triage_agent(ticket)
        bad_hosts = [
            {
                "roles": ["server"],
                "host": "u37-h14-000-r7725.labs.perfscale.redhat.com",
            }
        ]
        bad = _submit_call(bad_hosts)
        assert await agent._validate_submit_call(ticket["id"], bad) is not None
        # The second bad submission is allowed through to completion, which
        # owns the terminal HITL transition and operator-facing diff.
        assert await agent._validate_submit_call(ticket["id"], bad) is None

        response = LLMResponse(
            text=json.dumps(
                {
                    "parsed_specs": {},
                    "hypothesis": "throughput",
                    "benchmark_suite": "uperf",
                    "absent_suite": False,
                    "required_hosts": bad_hosts,
                }
            ),
            tool_calls=[],
        )
        assert await agent._handle_completion(ticket["id"], response) is None
        agent._transition_ticket.assert_awaited_once()
        args = agent._transition_ticket.await_args
        assert args.args[1] == "awaiting_customer_guidance"
        agent._add_comment.assert_awaited_once()
        comment = agent._add_comment.await_args.args[1]
        assert "after one automatic host-identity retry" in comment
        assert "expected=" in comment
        assert "received=" in comment
        assert "closest=" in comment

    @pytest.mark.asyncio
    async def test_text_completion_first_failure_returns_retry_prompt(self):
        from providers.llm.base import LLMResponse

        ticket = _triage_ticket()
        agent = _triage_agent(ticket)
        response = LLMResponse(
            text=json.dumps(
                {
                    "parsed_specs": {},
                    "hypothesis": "throughput",
                    "benchmark_suite": "uperf",
                    "absent_suite": False,
                    "required_hosts": [
                        {
                            "roles": ["server"],
                            "host": "u37-h14-000-r7725.labs.perfscale.redhat.com",
                        }
                    ],
                }
            ),
            tool_calls=[],
        )
        retry = await agent._handle_completion(ticket["id"], response)
        assert retry is not None
        assert retry.startswith("REJECTED")
        agent._transition_ticket.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_agentbase_run_retries_bad_text_then_accepts_host_ref(self):
        from agents.base import AgentBase
        from providers.llm.base import LLMResponse

        bad_host = "u37-h14-000-r7725.labs.perfscale.redhat.com"
        bad_text = json.dumps(
            {
                "parsed_specs": {},
                "hypothesis": "throughput",
                "benchmark_suite": "",
                "absent_suite": False,
                "required_hosts": [{"roles": ["server"], "host": bad_host}],
            }
        )
        good_text = json.dumps(
            {
                "parsed_specs": {},
                "hypothesis": "throughput",
                "benchmark_suite": "",
                "absent_suite": False,
                "required_hosts": [{"roles": ["server"], "host_ref": "H3"}],
            }
        )
        llm = _ScriptedLLM(
            [
                LLMResponse(
                    text=bad_text,
                    tool_calls=[],
                    stop_reason="end_turn",
                    raw_content=[{"type": "text", "text": bad_text}],
                ),
                LLMResponse(
                    text=good_text,
                    tool_calls=[],
                    stop_reason="end_turn",
                    raw_content=[{"type": "text", "text": good_text}],
                ),
            ]
        )
        ticket = _triage_ticket()
        agent = _triage_agent(ticket, llm_provider=llm)
        agent._update_fields = AsyncMock()
        agent._save_messages = AsyncMock()
        agent._request_human_input = AsyncMock()
        agent._client.get = AsyncMock()
        agent._client.patch = AsyncMock()
        agent._client.patch.return_value = MagicMock()
        agent._client.post = AsyncMock()

        try:
            await AgentBase.run(agent, ticket["id"])
        finally:
            await agent.close()

        assert len(llm.messages) == 2
        retry_messages = json.dumps(llm.messages[1])
        assert "REJECTED" in retry_messages
        assert "received=" in retry_messages
        assert "expected=" in retry_messages
        assert "closest=" in retry_messages
        agent._request_human_input.assert_not_awaited()
        hitl_calls = [
            call
            for call in agent._transition_ticket.await_args_list
            if call.args[1] == "awaiting_customer_guidance"
        ]
        assert hitl_calls == []
        agent._update_fields.assert_awaited()

    @pytest.mark.asyncio
    async def test_agentbase_run_text_retry_failure_moves_to_hitl_once(self):
        from agents.base import AgentBase
        from providers.llm.base import LLMResponse

        bad_host = "u37-h14-000-r7725.labs.perfscale.redhat.com"
        bad_text = json.dumps(
            {
                "parsed_specs": {},
                "hypothesis": "throughput",
                "benchmark_suite": "",
                "absent_suite": False,
                "required_hosts": [{"roles": ["server"], "host": bad_host}],
            }
        )
        response = LLMResponse(
            text=bad_text,
            tool_calls=[],
            stop_reason="end_turn",
            raw_content=[{"type": "text", "text": bad_text}],
        )
        llm = _ScriptedLLM([response, deepcopy(response)])
        ticket = _triage_ticket()
        agent = _triage_agent(ticket, llm_provider=llm)
        agent._update_fields = AsyncMock()
        agent._save_messages = AsyncMock()
        agent._request_human_input = AsyncMock()
        agent._client.get = AsyncMock()
        agent._client.patch = AsyncMock()
        agent._client.post = AsyncMock()

        try:
            await AgentBase.run(agent, ticket["id"])
        finally:
            await agent.close()

        assert len(llm.messages) == 2
        agent._request_human_input.assert_not_awaited()
        hitl_calls = [
            call
            for call in agent._transition_ticket.await_args_list
            if call.args[1] == "awaiting_customer_guidance"
        ]
        assert len(hitl_calls) == 1
        comment = agent._add_comment.await_args.args[1]
        assert "after one automatic host-identity retry" in comment
        assert "expected=" in comment
        assert "received=" in comment
        assert "closest=" in comment


def test_handoff_compares_resolved_binding_not_retyped_host_field():
    from orchestrator.handoff import check_handoff

    ticket = {
        "custom_fields": {
            "resource_provider": "user_provided",
            "required_hosts": [
                {
                    "roles": ["server"],
                    "host_ref": "H1",
                    # Rendering copy may be stale/tampered; the binding is the
                    # authoritative identity that handoffs compare.
                    "host": "retyped.example.com",
                }
            ],
            "host_bindings": {
                "H1": {
                    "ref": "H1",
                    "host": "good.example.com",
                    "source": "description",
                }
            },
            "assigned_hardware_ips": {
                "controller": "",
                "targets": ["good.example.com"],
            },
        }
    }
    ok, reason = check_handoff("awaiting_provision", ticket)
    assert ok, reason


def test_handoff_rejects_unresolved_host_ref():
    from orchestrator.handoff import check_handoff

    ticket = {
        "custom_fields": {
            "resource_provider": "user_provided",
            "required_hosts": [{"roles": ["server"], "host_ref": "H1"}],
            "assigned_hardware_ips": {
                "controller": "good.example.com",
                "targets": [],
            },
        }
    }
    ok, reason = check_handoff("awaiting_provision", ticket)
    assert not ok
    assert "unresolved host references" in reason
