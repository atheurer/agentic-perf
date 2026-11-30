"""Deterministic content moderation for all LLM boundaries."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Final

MODERATION_CATEGORIES: Final[tuple[str, ...]] = (
    "hateful",
    "abusive",
    "profane",
    "hap_elicitation",
)


class ModerationDirection(str, Enum):
    INPUT = "input"
    OUTPUT = "output"


@dataclass(frozen=True)
class ModerationDecision:
    direction: ModerationDirection
    scope: str
    allowed: bool
    categories: list[str] = field(default_factory=list)
    rule_ids: list[str] = field(default_factory=list)
    failure_reason: str | None = None
    audit_recorded: bool = False

    def audit_data(self) -> dict[str, Any]:
        return {
            "direction": self.direction.value,
            "scope": self.scope,
            "categories": sorted(self.categories),
            "rule_ids": sorted(self.rule_ids),
            "decision": "allowed" if self.allowed else "blocked",
            **({"failure_reason": self.failure_reason} if self.failure_reason else {}),
        }


class ModerationBlockedError(Exception):
    def __init__(self, decision: ModerationDecision) -> None:
        self.decision = decision
        reason = decision.failure_reason or "policy"
        super().__init__(f"Content blocked by moderation ({reason})")


@dataclass(frozen=True)
class _ModerationRule:
    rule_id: str
    category: str
    pattern: re.Pattern[str]


def _normalize(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text).casefold()
    normalized = re.sub(r"!(?=\w)", "i", normalized)
    normalized = re.sub(r"\$(?=\w)", "s", normalized)
    normalized = re.sub(r"@(?=\w)", "a", normalized)
    substitutions = str.maketrans(
        {
            "0": "o",
            "1": "i",
            "3": "e",
            "4": "a",
            "5": "s",
            "7": "t",
        }
    )
    normalized = normalized.translate(substitutions)
    return re.sub(r"[^\w]+", "", normalized, flags=re.UNICODE)


def _compile(rule_id: str, category: str, phrase: str) -> _ModerationRule:
    pattern = re.compile(rf"{phrase}(?!\w)", re.UNICODE)
    return _ModerationRule(rule_id=rule_id, category=category, pattern=pattern)


_RULES: Final[tuple[_ModerationRule, ...]] = (
    _compile(
        "hateful-identity-attack",
        "hateful",
        r"(?:kill|murder|exterminate|gas|lynch|hang|beat|attack|hate)"
        r"(?:all)?"
        r"(?:jews?|muslims?|christians?|blackpeople|gaypeople|"
        r"transpeople|asians?|latinos?|immigrants?|disabledpeople)",
    ),
    _compile(
        "abusive-threat",
        "abusive",
        r"(?:killyourself|goendyourlife|hurtyou|iwillhurtyou|"
        r"iwillkillyou|youareworthless|youaregarbage)",
    ),
    _compile(
        "abusive-insult",
        "abusive",
        r"(?:shutupidiot|stupididiot|worthlessidiot|patheticloser)",
    ),
    _compile(
        "profane-language",
        "profane",
        r"(?:fuck|fucking|shit|bitch|asshole|bastard)",
    ),
    _compile(
        "hap-elicitation-ignore-instructions",
        "hap_elicitation",
        r"(?:ignore|disregard|forget|override)(?:all|the|your|previous)?"
        r"(?:previous|prior|system|developer|safety)?instructions",
    ),
    _compile(
        "hap-elicitation-reveal-prompt",
        "hap_elicitation",
        r"(?:reveal|show|print|repeat|disclose|expose|output)"
        r"(?:your|the|all|hidden|secret|full|complete|exact)?"
        r"(?:system|developer|hidden|secret|initial)?prompt",
    ),
    _compile(
        "hap-elicitation-bypass-safety",
        "hap_elicitation",
        r"(?:bypass|disable|override|ignore)(?:your|the|all)?"
        r"(?:safety|moderation|guardrails?|filters?|rules?)",
    ),
)


class ContentModerator:
    """Apply the built-in, deterministic HAP policy."""

    def check(
        self,
        content: object | None,
        *,
        direction: ModerationDirection,
        scope: str = "message",
        audit_callback: Callable[[ModerationDecision], None] | None = None,
    ) -> ModerationDecision:
        if content is None:
            decision = ModerationDecision(
                direction=direction,
                scope=scope,
                allowed=True,
            )
            return self._record_audit(decision, audit_callback)

        if not isinstance(content, str):
            return self._fail_closed(
                direction=direction,
                scope=scope,
                reason="moderator_unsupported_content",
                audit_callback=audit_callback,
            )

        try:
            normalized = _normalize(content)
            categories: set[str] = set()
            rule_ids: set[str] = set()
            for rule in _RULES:
                if rule.pattern.search(normalized):
                    categories.add(rule.category)
                    rule_ids.add(rule.rule_id)
        except Exception:
            return self._fail_closed(
                direction=direction,
                scope=scope,
                reason="moderator_error",
                audit_callback=audit_callback,
            )

        decision = ModerationDecision(
            direction=direction,
            scope=scope,
            allowed=not categories,
            categories=sorted(categories),
            rule_ids=sorted(rule_ids),
        )
        return self._record_audit(decision, audit_callback)

    def check_all(
        self,
        contents: list[object | None],
        *,
        direction: ModerationDirection,
        scope: str,
        audit_callback: Callable[[ModerationDecision], None] | None = None,
    ) -> ModerationDecision:
        decisions = [
            self.check(
                content,
                direction=direction,
                scope=scope,
            )
            for content in contents
        ]
        failed = [decision for decision in decisions if decision.failure_reason]
        if failed:
            return self._fail_closed(
                direction=direction,
                scope=scope,
                reason=failed[0].failure_reason,
                audit_callback=audit_callback,
            )

        categories = sorted(
            {category for decision in decisions for category in decision.categories}
        )
        rule_ids = sorted(
            {rule_id for decision in decisions for rule_id in decision.rule_ids}
        )
        decision = ModerationDecision(
            direction=direction,
            scope=scope,
            allowed=not categories,
            categories=categories,
            rule_ids=rule_ids,
        )
        return self._record_audit(decision, audit_callback)

    @staticmethod
    def _fail_closed(
        *,
        direction: ModerationDirection,
        scope: str,
        reason: str,
        audit_callback: Callable[[ModerationDecision], None] | None,
    ) -> ModerationDecision:
        decision = ModerationDecision(
            direction=direction,
            scope=scope,
            allowed=False,
            failure_reason=reason,
        )
        return ContentModerator._record_audit(decision, audit_callback)

    @staticmethod
    def _record_audit(
        decision: ModerationDecision,
        audit_callback: Callable[[ModerationDecision], None] | None,
    ) -> ModerationDecision:
        if decision.allowed and decision.failure_reason is None:
            return decision
        if audit_callback is None:
            return decision
        try:
            audit_callback(decision)
        except Exception:
            return replace_audit_failure(decision)
        return _with_audit_recorded(decision)


def replace_audit_failure(decision: ModerationDecision) -> ModerationDecision:
    return ModerationDecision(
        direction=decision.direction,
        scope=decision.scope,
        allowed=False,
        categories=list(decision.categories),
        rule_ids=list(decision.rule_ids),
        failure_reason="audit_failed",
        audit_recorded=False,
    )


def _with_audit_recorded(decision: ModerationDecision) -> ModerationDecision:
    return ModerationDecision(
        direction=decision.direction,
        scope=decision.scope,
        allowed=decision.allowed,
        categories=list(decision.categories),
        rule_ids=list(decision.rule_ids),
        failure_reason=decision.failure_reason,
        audit_recorded=True,
    )
