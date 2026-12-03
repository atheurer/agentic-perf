"""Moderating decorator for LLM providers."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from providers.moderation import (
    MODERATION_CATEGORIES,
    ContentModerator,
    ModerationBlockedError,
    ModerationDecision,
    ModerationDirection,
)

from .base import LLMProvider, LLMResponse, ToolDefinition

_MAX_TOOL_PAYLOAD_DEPTH = 128


class _UnsupportedToolPayloadError(Exception):
    pass


def _iter_strings(value: Any) -> list[str]:
    strings: list[str] = []
    pending: list[tuple[Any, int]] = [(value, 0)]
    while pending:
        current, depth = pending.pop()
        if isinstance(current, str):
            strings.append(current)
            continue
        if depth >= _MAX_TOOL_PAYLOAD_DEPTH:
            raise _UnsupportedToolPayloadError
        if isinstance(current, dict):
            for key, item in current.items():
                if isinstance(key, str):
                    strings.append(key)
                pending.append((item, depth + 1))
        elif isinstance(current, (list, tuple)):
            pending.extend((item, depth + 1) for item in current)
    return strings


def _message_texts(message: dict[str, Any]) -> list[Any]:
    if message.get("role") != "user":
        return []
    content = message.get("content")
    if isinstance(content, str):
        return [content]
    if not isinstance(content, list):
        return []
    return [
        block.get("text")
        for block in content
        if isinstance(block, dict) and block.get("type") == "text"
    ]


class ModeratedLLMProvider(LLMProvider):
    def __init__(
        self,
        provider: LLMProvider,
        moderator: ContentModerator | None = None,
    ) -> None:
        self._provider = provider
        self._moderator = moderator or ContentModerator()
        self._audit_callback: Callable[[ModerationDecision], None] | None = None

    @property
    def provider(self) -> LLMProvider:
        return self._provider

    @property
    def _model(self) -> str:
        return getattr(self._provider, "_model", "") or ""

    @property
    def timeout(self) -> float | None:
        if hasattr(self._provider, "timeout"):
            return getattr(self._provider, "timeout")
        return self._provider.default_timeout

    @timeout.setter
    def timeout(self, value: float | None) -> None:
        if hasattr(self._provider, "timeout"):
            setattr(self._provider, "timeout", value)
        self._provider.default_timeout = value

    @property
    def default_timeout(self) -> float | None:
        return self._provider.default_timeout

    @default_timeout.setter
    def default_timeout(self, value: float | None) -> None:
        self._provider.default_timeout = value

    @property
    def max_tokens(self) -> int | None:
        return self._provider.max_tokens

    @max_tokens.setter
    def max_tokens(self, value: int | None) -> None:
        self._provider.max_tokens = value

    @property
    def reasoning_effort(self) -> str | None:
        return self._provider.reasoning_effort

    @reasoning_effort.setter
    def reasoning_effort(self, value: str | None) -> None:
        self._provider.reasoning_effort = value

    def set_audit_callback(
        self, callback: Callable[[ModerationDecision], None] | None
    ) -> None:
        self._audit_callback = callback

    def safety_profile(self) -> dict[str, Any]:
        profile = self._provider.safety_profile()
        profile["application_layer"] = {
            "control": "deterministic-hap-moderation",
            "fail_closed": True,
            "categories": list(MODERATION_CATEGORIES),
        }
        return profile

    def moderate_user_message(self, message: str) -> None:
        decision = self._moderator.check(
            message,
            direction=ModerationDirection.INPUT,
            scope="user_message",
            audit_callback=self._audit_callback,
        )
        if not decision.allowed:
            raise ModerationBlockedError(decision)

    async def complete(
        self,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[ToolDefinition] | None = None,
        max_tokens: int | None = None,
        timeout: float | None = None,
    ) -> LLMResponse:
        for message in messages:
            for message_text in _message_texts(message):
                decision = self._moderator.check(
                    message_text,
                    direction=ModerationDirection.INPUT,
                    scope="user_message",
                    audit_callback=self._audit_callback,
                )
                if not decision.allowed:
                    raise ModerationBlockedError(decision)

        response = await self._provider.complete(
            system_prompt=system_prompt,
            messages=messages,
            tools=tools,
            max_tokens=max_tokens,
            timeout=timeout,
        )
        return self._moderate_response(response)

    def _moderate_response(self, response: LLMResponse) -> LLMResponse:
        output_texts = [response.text]
        output_texts.extend(
            block.get("text")
            for block in response.raw_content
            if isinstance(block, dict) and block.get("type") == "text"
        )
        output_decision = self._moderator.check_all(
            output_texts,
            direction=ModerationDirection.OUTPUT,
            scope="response_text",
            audit_callback=self._audit_callback,
        )
        if not output_decision.allowed:
            raise ModerationBlockedError(output_decision, usage=response.usage)

        for tool_call in response.tool_calls:
            tool_texts = [tool_call.name]
            try:
                tool_texts.extend(_iter_strings(tool_call.input))
            except _UnsupportedToolPayloadError:
                decision = self._moderator.unsupported(
                    direction=ModerationDirection.OUTPUT,
                    scope="tool_call",
                    audit_callback=self._audit_callback,
                )
                raise ModerationBlockedError(decision, usage=response.usage) from None
            tool_decision = self._moderator.check_all(
                tool_texts,
                direction=ModerationDirection.OUTPUT,
                scope="tool_call",
                audit_callback=self._audit_callback,
            )
            if not tool_decision.allowed:
                raise ModerationBlockedError(tool_decision, usage=response.usage)

        return response
