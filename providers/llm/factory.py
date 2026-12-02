from __future__ import annotations

from typing import Any

from providers.moderation import ContentModerator

from .base import LLMProvider
from .moderated import ModeratedLLMProvider


def create_llm_provider(
    provider: str = "mock", model: str = "", **config: Any
) -> LLMProvider:
    """Create an LLM provider by name.

    Supported providers:
      - "claude" / "anthropic": Anthropic Claude API (direct or Vertex AI)
      - "openai": OpenAI-compatible API (OpenAI, Azure, vLLM, Ollama, etc.)
      - "gemini" / "google": Google Gemini API (direct or Vertex AI)
      - "mock": Returns canned responses for testing
    """
    moderation_config = config.get("moderation", {})
    if not isinstance(moderation_config, dict):
        raise ValueError("moderation configuration must be an object")
    moderation_enabled = moderation_config.get("enabled", True)
    if not isinstance(moderation_enabled, bool):
        raise ValueError("moderation.enabled must be a boolean")

    if provider in ("claude", "anthropic"):
        from .claude import ClaudeLLMProvider

        inner_provider = ClaudeLLMProvider(
            api_key=config.get("api_key"),
            model=model or "claude-haiku-4-5",
            backend=config.get("backend"),
            project_id=config.get("project_id"),
            region=config.get("region"),
        )
        return _wrap(inner_provider, moderation_enabled)

    if provider == "openai":
        from .openai_compat import OpenAICompatLLMProvider

        inner_provider = OpenAICompatLLMProvider(
            api_key=config.get("api_key"),
            model=model or "gpt-4o",
            base_url=config.get("base_url"),
            api=config.get("api", "chat_completions"),
        )
        return _wrap(inner_provider, moderation_enabled)

    if provider in ("gemini", "google"):
        from .gemini import GeminiLLMProvider

        inner_provider = GeminiLLMProvider(
            api_key=config.get("api_key") or config.get("gemini_api_key"),
            model=model or "gemini-2.5-flash",
            project_id=config.get("project_id"),
            region=config.get("region"),
        )
        return _wrap(inner_provider, moderation_enabled)

    if provider == "mock":
        from .mock import MockLLMProvider

        return _wrap(MockLLMProvider(), moderation_enabled)

    raise ValueError(
        f"Unknown LLM provider: {provider!r}. "
        f"Supported: 'claude', 'anthropic', 'openai', 'gemini', 'google', 'mock'"
    )


def _wrap(provider: LLMProvider, enabled: bool) -> LLMProvider:
    if not enabled:
        return provider
    return ModeratedLLMProvider(provider, ContentModerator())


def provider_safety_profile(provider: str) -> dict[str, Any]:
    """Describe provider filtering without constructing an authenticated client."""
    if provider in ("claude", "anthropic"):
        from .claude import ClaudeLLMProvider

        return ClaudeLLMProvider.__new__(ClaudeLLMProvider).safety_profile()
    if provider == "openai":
        from .openai_compat import OpenAICompatLLMProvider

        return OpenAICompatLLMProvider.__new__(OpenAICompatLLMProvider).safety_profile()
    if provider in ("gemini", "google"):
        from .gemini import GeminiLLMProvider

        return GeminiLLMProvider.__new__(GeminiLLMProvider).safety_profile()
    if provider == "mock":
        from .mock import MockLLMProvider

        return MockLLMProvider.__new__(MockLLMProvider).safety_profile()
    return {
        "provider": provider,
        "provider_native_filtering": "unknown",
        "configurable": False,
    }
