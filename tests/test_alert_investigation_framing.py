"""Prompt-contract tests for alert-triggered investigation framing.

Regression checks that the triage, analyze, and review prompts frame
alert-triggered (anomaly_context) hypotheses as cause attribution with all
outcome families valid, per issue #1452.
"""

from __future__ import annotations

from agents.analyze.prompts import ANALYZE_SYSTEM_PROMPT
from agents.review.prompts import REVIEW_SYSTEM_PROMPT
from agents.triage.prompts import TRIAGE_SYSTEM_PROMPT


def _flatten(prompt: str) -> str:
    return " ".join(prompt.split())


class TestTriageAlertHypothesisFraming:
    def test_alert_hypotheses_are_cause_attribution(self):
        prompt = _flatten(TRIAGE_SYSTEM_PROMPT)
        assert "cause-attribution question" in prompt
        assert "identify the cause of the measured change" in prompt

    def test_alert_hypotheses_do_not_forbid_binary_claims(self):
        prompt = _flatten(TRIAGE_SYSTEM_PROMPT)
        assert 'rather than a binary claim such as "X improved"' in prompt

    def test_all_outcome_families_are_valid(self):
        prompt = _flatten(TRIAGE_SYSTEM_PROMPT).lower()
        assert "build content" in prompt
        assert "data-quality artifact" in prompt
        assert "statistical noise" in prompt

    def test_no_outcome_family_is_refuting_alternative(self):
        prompt = _flatten(TRIAGE_SYSTEM_PROMPT)
        assert "do not frame any one of them as the alternative" in prompt


class TestAnalyzeAlertAttribution:
    def test_build_or_config_change_is_a_root_cause_lead(self):
        prompt = _flatten(ANALYZE_SYSTEM_PROMPT)
        assert "treat that as a root-cause lead, not a dismissal" in prompt

    def test_attribution_must_continue_past_config_difference(self):
        prompt = _flatten(ANALYZE_SYSTEM_PROMPT)
        assert 'Do not end the investigation at "the configuration changed"' in prompt
        assert (
            "do not treat a configuration difference between runs as grounds "
            "to reject the finding" in prompt
        )

    def test_noise_and_artifacts_remain_scrutinized(self):
        prompt = _flatten(ANALYZE_SYSTEM_PROMPT)
        assert '"is this a real change" remains a necessary question' in prompt
        assert "Statistical noise or sampling variability" in prompt

    def test_causal_attribution_separate_from_kpi_semantics(self):
        prompt = _flatten(ANALYZE_SYSTEM_PROMPT)
        assert "what caused the KPI change" in prompt
        assert "what the KPI change means" in prompt
        assert "does not erase the causal attribution" in prompt


class TestReviewAlertVerdictSemantics:
    def test_confirmed_accommodates_build_config_cause(self):
        prompt = _flatten(REVIEW_SYSTEM_PROMPT)
        assert (
            "including when the cause is a change in OS build content or "
            "configuration rather than a like-for-like performance change" in prompt
        )

    def test_like_for_like_not_required_for_attribution(self):
        prompt = _flatten(REVIEW_SYSTEM_PROMPT)
        assert (
            "Requiring like-for-like equivalence between runs is not a valid "
            "basis for refutation when the question is attribution" in prompt
        )

    def test_confirmed_still_requires_noise_distinction(self):
        prompt = _flatten(REVIEW_SYSTEM_PROMPT)
        assert "distinguished from noise and data-quality artifacts" in prompt
