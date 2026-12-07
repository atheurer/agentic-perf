"""Completeness and correctness checks for the GPT-6+ OpenAI inventory."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

import providers.cost as cost_module
from providers.cost import estimate_cost, get_context_window

PRICING_PATH = Path(__file__).resolve().parents[1] / "providers/cost/pricing.yaml"

# Rates are USD per 1M tokens as (input, output, cached input, cache write).
# Context windows come from https://developers.openai.com/api/docs/models;
# rates come from https://developers.openai.com/api/docs/pricing, audited
# 2026-12-06. Access-gated GPT-6 variants without a standalone model page
# inherit their rates and native context from the base model by prefix.
GPT6_PLUS_MODELS = {
    "gpt-6-astra": {
        "context_window": 1_050_000,
        "short": (10.0, 50.0, 1.0, 12.5),
        "long": (20.0, 75.0, 2.0, 25.0),
    },
    "gpt-6.1-sol": {
        "context_window": 1_050_000,
        "short": (2.0, 10.0, 0.1, 2.5),
        "long": (4.0, 15.0, 0.2, 5.0),
    },
    "gpt-6.1-terra": {
        "context_window": 1_050_000,
        "short": (1.0, 5.0, 0.05, 1.25),
        "long": (2.0, 7.5, 0.1, 2.5),
    },
    "gpt-6.2-astra": {
        "context_window": 1_050_000,
        "short": (8.0, 40.0, 0.4, 10.0),
        "long": (16.0, 60.0, 0.8, 20.0),
    },
    "gpt-6.2-sol": {
        "context_window": 1_050_000,
        "short": (2.0, 10.0, 0.1, 2.5),
        "long": (4.0, 15.0, 0.2, 5.0),
    },
    "gpt-6-sol": {
        "context_window": 1_050_000,
        "short": (2.0, 10.0, 0.2, 2.5),
        "long": (4.0, 15.0, 0.4, 5.0),
    },
    "gpt-6-luna": {
        "context_window": 1_050_000,
        "short": (0.1, 0.5, 0.01, 0.125),
        "long": (0.2, 0.75, 0.02, 0.25),
    },
    "gpt-6-cyber": {
        "context_window": 1_050_000,
        "short": (20.0, 100.0, 2.0, 25.0),
        "long": (40.0, 150.0, 4.0, 50.0),
    },
    "gpt-6-rosalind": {
        "context_window": 1_050_000,
        "short": (10.0, 50.0, 1.0, 12.5),
        "long": (20.0, 75.0, 2.0, 25.0),
    },
}

ACCESS_GATED_VARIANTS = {
    "gpt-6.2-astra-law": "gpt-6.2-astra",
    "gpt-6.2-astra-healthcare": "gpt-6.2-astra",
    "gpt-6.2-sol-healthcare": "gpt-6.2-sol",
    "gpt-6-astra-law": "gpt-6-astra",
    "gpt-6-astra-healthcare": "gpt-6-astra",
    "gpt-6.1-sol-healthcare": "gpt-6.1-sol",
}


@pytest.fixture(autouse=True)
def bundled_pricing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Make public lookups use the bundled file, not a user override."""
    monkeypatch.setattr(cost_module, "_USER_PRICING", tmp_path / "missing.yaml")
    monkeypatch.setattr(cost_module, "_pricing_cache", None)


def _pricing() -> dict:
    return yaml.safe_load(PRICING_PATH.read_text(encoding="utf-8"))["models"]


def _assert_rates(entry: dict, field: str, expected_usd_per_million: float) -> None:
    assert entry[f"{field}_per_token"] * 1_000_000 == pytest.approx(
        expected_usd_per_million
    )


def test_every_gpt6_pricing_entry_is_in_the_inventory():
    configured = {name for name in _pricing() if name.startswith("gpt-6")}
    assert configured == set(GPT6_PLUS_MODELS)


@pytest.mark.parametrize("model", sorted(GPT6_PLUS_MODELS))
def test_gpt6_inventory_has_current_rates_and_native_context(model: str):
    expected = GPT6_PLUS_MODELS[model]
    entry = _pricing()[model]

    assert entry["context_window"] == expected["context_window"]
    assert entry["context_window"] != 128_000

    for field, value in zip(
        ("input", "output", "cache_read", "cache_write"),
        expected["short"],
        strict=True,
    ):
        _assert_rates(entry, field, value)

    tiers = entry.get("context_tiers") or []
    if expected["long"] is None:
        assert tiers == []
    else:
        assert len(tiers) == 1
        assert tiers[0]["input_tokens_gt"] == 272_000
        for field, value in zip(
            ("input", "output", "cache_read", "cache_write"),
            expected["long"],
            strict=True,
        ):
            _assert_rates(tiers[0], field, value)


@pytest.mark.parametrize("model", sorted(GPT6_PLUS_MODELS))
def test_gpt6_context_guard_uses_the_native_window(model: str):
    assert get_context_window(model) == GPT6_PLUS_MODELS[model]["context_window"]


@pytest.mark.parametrize("model", sorted(GPT6_PLUS_MODELS))
@pytest.mark.parametrize(
    ("input_tokens", "tier"), [(272_000, "short"), (272_001, "long")]
)
def test_gpt6_cost_estimate_uses_short_and_long_rates(
    model: str, input_tokens: int, tier: str
) -> None:
    input_rate, output_rate, read_rate, write_rate = GPT6_PLUS_MODELS[model][tier]
    cache_read = 20_000
    cache_write = 5_000
    uncached = input_tokens - cache_read - cache_write
    expected = (
        uncached * input_rate
        + 500 * output_rate
        + cache_read * read_rate
        + cache_write * write_rate
    ) / 1_000_000

    assert estimate_cost(
        model,
        input_tokens,
        500,
        cache_read_input_tokens=cache_read,
        cache_creation_input_tokens=cache_write,
    ) == pytest.approx(expected)


@pytest.mark.parametrize(("variant", "base"), sorted(ACCESS_GATED_VARIANTS.items()))
@pytest.mark.parametrize("input_tokens", [1_000, 272_001])
def test_access_gated_gpt6_variants_inherit_base_metadata(
    variant: str, base: str, input_tokens: int
) -> None:
    assert get_context_window(variant) == get_context_window(base)
    cache_usage = {"cache_read_input_tokens": 400, "cache_creation_input_tokens": 100}
    assert estimate_cost(variant, input_tokens, 500, **cache_usage) == pytest.approx(
        estimate_cost(base, input_tokens, 500, **cache_usage)
    )
