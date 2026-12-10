"""Tests for directive key normalization and validation."""

from __future__ import annotations

import subprocess
import sys

import pytest

# Import harness modules to trigger their directive registrations.
import providers.skills.boot_time  # noqa: F401
from providers.directives import (
    format_normalization_report,
    normalize_directives,
    normalize_key,
    restricts_ssh_keys,
    ticket_directives,
)


class TestNormalizeKey:
    """Individual key normalization."""

    def test_recognized_key_unchanged(self):
        canonical, reason = normalize_key("power_off_delay")
        assert canonical == "power_off_delay"
        assert reason is None

    def test_suffix_stripped(self):
        canonical, reason = normalize_key("power_off_delay_seconds")
        assert canonical == "power_off_delay"
        assert (
            "alias" in reason
        )  # explicit alias takes precedence over suffix stripping

    def test_suffix_sec(self):
        canonical, reason = normalize_key("power_off_delay_sec")
        assert canonical == "power_off_delay"

    def test_prefix_stripped(self):
        canonical, reason = normalize_key("jumpstarter_power_off_delay")
        assert canonical == "power_off_delay"
        assert (
            "alias" in reason
        )  # explicit alias takes precedence over prefix stripping

    def test_semantic_map_reboot_count(self):
        canonical, reason = normalize_key("reboot_count")
        assert canonical == "sample_count"
        assert "alias" in reason

    def test_semantic_map_boot_cycles(self):
        canonical, reason = normalize_key("boot_cycles")
        assert canonical == "sample_count"

    def test_semantic_map_reboot_type(self):
        canonical, reason = normalize_key("reboot_type")
        assert canonical == "reboot_method"

    def test_semantic_map_serial(self):
        canonical, reason = normalize_key("serial")
        assert canonical == "serial_capture"

    def test_semantic_map_serial_console(self):
        canonical, reason = normalize_key("serial_console_capture")
        assert canonical == "serial_capture"

    def test_unrecognized_passthrough(self):
        canonical, reason = normalize_key("totally_unknown_key")
        assert canonical == "totally_unknown_key"
        assert reason is None

    def test_combined_prefix_and_suffix(self):
        canonical, reason = normalize_key("jumpstarter_power_off_delay_seconds")
        assert canonical == "power_off_delay"
        assert "prefix" in reason or "suffix" in reason or "alias" in reason

    def test_suffix_does_not_rewrite_safety_directives(self):
        canonical, reason = normalize_key("skip_teardown_s")
        assert canonical == "skip_teardown_s"
        assert reason is None

    def test_millisecond_suffix_does_not_rewrite_boolean_timeout(self):
        normalized, applied, unrecognized = normalize_directives(
            {"disable_hitl_timeout_ms": 1000}
        )
        assert normalized == {"disable_hitl_timeout_ms": 1000}
        assert applied == []
        assert len(unrecognized) == 1

    def test_prefix_does_not_rewrite_boolean_timeout(self):
        normalized, applied, unrecognized = normalize_directives(
            {"jumpstarter_disable_hitl_timeout": True}
        )
        assert normalized == {"jumpstarter_disable_hitl_timeout": True}
        assert applied == []
        assert len(unrecognized) == 1

    def test_prefix_does_not_rewrite_unrelated_directives(self):
        canonical, reason = normalize_key("jumpstarter_skip_teardown")
        assert canonical == "jumpstarter_skip_teardown"
        assert reason is None


class TestNormalizeDirectives:
    """Full directive dict normalization."""

    def test_all_recognized_unchanged(self):
        directives = {
            "harness": "boot-time",
            "serial_capture": True,
            "sample_count": 50,
        }
        normalized, applied, unrecognized = normalize_directives(directives)
        assert normalized == directives
        assert applied == []
        assert unrecognized == []

    def test_mixed_normalization(self):
        directives = {
            "harness": "boot-time",
            "reboot_count": 50,
            "power_off_delay_seconds": 45,
            "serial_console_capture": True,
        }
        normalized, applied, unrecognized = normalize_directives(directives)
        assert normalized["harness"] == "boot-time"
        assert normalized["sample_count"] == 50
        assert normalized["power_off_delay"] == 45
        assert normalized["serial_capture"] is True
        assert len(applied) == 3
        assert unrecognized == []

    def test_unrecognized_keys_preserved_with_warning(self):
        directives = {
            "harness": "boot-time",
            "totally_custom_thing": "value",
        }
        normalized, applied, unrecognized = normalize_directives(directives)
        assert "totally_custom_thing" in normalized
        assert len(unrecognized) == 1
        assert "totally_custom_thing" in unrecognized[0]

    def test_fuzzy_match_suggestions(self):
        directives = {"serial_captur": True}  # typo
        normalized, applied, unrecognized = normalize_directives(directives)
        assert len(unrecognized) == 1
        assert "serial_capture" in unrecognized[0]

    def test_boolean_cold_reboot_infers_method(self):
        directives = {"cold_reboot": True}
        normalized, applied, unrecognized = normalize_directives(directives)
        assert normalized["reboot_method"] == "cold"

    @pytest.mark.parametrize(
        "key", ["reboot_type", "reboot_mode", "boot_type", "boot_mode", "restart_type"]
    )
    def test_generic_reboot_method_boolean_is_omitted_and_reported(self, key):
        normalized, applied, unrecognized = normalize_directives({key: True})
        assert "reboot_method" not in normalized
        assert applied == []
        assert len(unrecognized) == 1
        assert f"'{key}'" in unrecognized[0]
        assert "True" in unrecognized[0]

    def test_boolean_cold_reboot_false_reported(self):
        directives = {"cold_reboot": False, "harness": "boot-time"}
        normalized, applied, unrecognized = normalize_directives(directives)
        assert "reboot_method" not in normalized
        assert normalized["harness"] == "boot-time"
        assert any("skipped" in a for a in applied)

    def test_duplicate_after_normalization_keeps_first(self):
        directives = {
            "sample_count": 50,
            "reboot_count": 100,
        }
        normalized, applied, unrecognized = normalize_directives(directives)
        assert normalized["sample_count"] == 50

    def test_sample_count_coerced_to_int(self):
        directives = {"sample_count": "25"}
        normalized, applied, unrecognized = normalize_directives(directives)
        assert normalized["sample_count"] == 25
        assert any("converted to an integer" in note for note in applied)
        assert unrecognized == []

    def test_sample_count_boolean_is_omitted_and_reported(self):
        normalized, applied, unrecognized = normalize_directives({"sample_count": True})
        assert "sample_count" not in normalized
        assert applied == []
        assert any(
            "'sample_count'" in note
            and "True" in note
            and "expected an integer" in note
            for note in unrecognized
        )

    def test_sample_count_fraction_is_omitted_and_reported(self):
        normalized, applied, unrecognized = normalize_directives({"sample_count": 2.5})
        assert "sample_count" not in normalized
        assert applied == []
        assert any(
            "'sample_count'" in note and "2.5" in note and "expected an integer" in note
            for note in unrecognized
        )

    @pytest.mark.parametrize("value", [True, 2.5, 0, -1, "0", "-2"])
    def test_non_positive_or_non_integral_sample_counts_are_reported(self, value):
        normalized, applied, unrecognized = normalize_directives(
            {"sample_count": value}
        )
        assert "sample_count" not in normalized
        assert applied == []
        assert any(
            "'sample_count'" in note
            and repr(value) in note
            and "expected an integer" in note
            for note in unrecognized
        )

    def test_positive_integral_sample_count_number_is_accepted(self):
        normalized, applied, unrecognized = normalize_directives({"sample_count": 2.0})
        assert normalized["sample_count"] == 2
        assert any("converted to an integer" in note for note in applied)
        assert unrecognized == []

    def test_invalid_sample_count_alias_is_omitted_and_reported(self):
        normalized, applied, unrecognized = normalize_directives({"reboot_count": 0})
        assert "sample_count" not in normalized
        assert applied == []
        assert any(
            "'reboot_count'" in note and "0" in note and "expected an integer" in note
            for note in unrecognized
        )

    def test_invalid_duplicate_does_not_replace_valid_sample_count(self):
        normalized, _applied, unrecognized = normalize_directives(
            {"sample_count": 3, "reboot_count": 0}
        )
        assert normalized["sample_count"] == 3
        assert any("'reboot_count'" in note for note in unrecognized)

    def test_valid_sample_count_after_invalid_value_is_kept(self):
        normalized, _applied, unrecognized = normalize_directives(
            {"sample_count": 0, "reboot_count": 3}
        )
        assert normalized["sample_count"] == 3
        assert any("'sample_count'" in note and "0" in note for note in unrecognized)

    def test_millisecond_duration_converts_to_seconds(self):
        normalized, applied, unrecognized = normalize_directives(
            {"power_off_delay_ms": "2500"}
        )
        assert normalized["power_off_delay"] == 2.5
        assert any("milliseconds to seconds" in note for note in applied)
        assert unrecognized == []

    def test_invalid_millisecond_duration_stays_unrecognized(self):
        normalized, applied, unrecognized = normalize_directives(
            {"power_off_delay_ms": "not-a-number"}
        )
        assert normalized["power_off_delay_ms"] == "not-a-number"
        assert applied == []
        assert len(unrecognized) == 1

    def test_jumpstarter_directive_is_available_without_resource_import(self):
        script = (
            "import sys; "
            "from providers.directives import normalize_directives; "
            "assert 'providers.resource.jumpstarter' not in sys.modules; "
            "result = normalize_directives({'jumpstarter_serial': True}); "
            "assert result == ({'jumpstarter_serial': True}, [], [])"
        )
        completed = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr

    def test_empty_directives(self):
        normalized, applied, unrecognized = normalize_directives({})
        assert normalized == {}
        assert applied == []
        assert unrecognized == []


class TestFormatReport:
    """Normalization report formatting."""

    def test_no_changes_returns_none(self):
        assert format_normalization_report([], []) is None

    def test_normalizations_reported(self):
        report = format_normalization_report(
            ["'reboot_count' is an alias for 'sample_count'"],
            [],
        )
        assert "reboot_count" in report
        assert "sample_count" in report

    def test_unrecognized_reported(self):
        report = format_normalization_report(
            [],
            ["Unrecognized directive 'foo' — no close match found"],
        )
        assert "foo" in report
        assert "⚠️" in report

    def test_both_reported(self):
        report = format_normalization_report(
            ["'x' normalized to 'y'"],
            ["Unrecognized directive 'z'"],
        )
        assert "normalization" in report.lower()
        assert "Unrecognized" in report


@pytest.mark.parametrize(
    "value,expected",
    [
        ("allow", "allow"),
        ("no_changes", "no_changes"),
        (None, "no_changes"),
        ({"unexpected": "value"}, "no_changes"),
    ],
)
def test_ssh_key_management_fails_closed(value, expected):
    normalized, _, warnings = normalize_directives({"ssh_key_management": value})
    assert normalized == {"ssh_key_management": expected}
    assert bool(warnings) == (value != expected)


def test_ssh_key_alias_cannot_shadow_restriction():
    for directives in (
        {"ssh-key-management": "allow", "ssh_key_management": "no_changes"},
        {"ssh_key_management": "no_changes", "ssh-key-management": "allow"},
    ):
        assert normalize_directives(directives)[0] == {
            "ssh_key_management": "no_changes"
        }


@pytest.mark.parametrize("directives", [["unexpected"], "unexpected"])
def test_malformed_directives_container_fails_closed(directives: object) -> None:
    assert not restricts_ssh_keys({})
    assert restricts_ssh_keys({"directives": directives})
    with pytest.raises(ValueError, match="directives must be an object"):
        normalize_directives(directives)


def test_explicit_null_directives_does_not_restrict() -> None:
    """JSON null means "no directives", not "restriction"."""
    assert not restricts_ssh_keys({"directives": None})
    assert not restricts_ssh_keys({"directives": {"ssh_key_management": "allow"}})
    assert restricts_ssh_keys({"directives": {"ssh_key_management": "no_changes"}})
    assert restricts_ssh_keys({"directives": ["unexpected"]})


def test_triage_gate_treats_explicit_null_directives_as_absent() -> None:
    from orchestrator.main import _explicit_null_directives

    assert _explicit_null_directives({"directives": None})
    assert not _explicit_null_directives({"directives": {}})
    assert not _explicit_null_directives({})
    # Malformed non-null containers still flow through normalization and fail
    # there instead of being mistaken for "no directives".
    assert not _explicit_null_directives({"directives": []})


def test_ticket_directives_treats_legacy_null_as_empty() -> None:
    assert ticket_directives(None) == {}
    assert ticket_directives({}) == {}
    assert ticket_directives({"directives": None}) == {}
    assert ticket_directives({"directives": {"harness": "boot-time"}}) == {
        "harness": "boot-time"
    }
    with pytest.raises(TypeError, match="JSON object or null"):
        ticket_directives({"directives": ["invalid"]})


def test_orchestrator_step_overrides_accept_legacy_null_directives() -> None:
    from orchestrator.main import _prepare_step_overrides

    step = {
        "agent_type": "resource",
        "params": {"directives": {"board_selector": "board-type=qc8775"}},
    }
    fields = _prepare_step_overrides(step, {"directives": None})

    assert fields["directives"] == {"board_selector": "board-type=qc8775"}


@pytest.mark.asyncio
async def test_malformed_persisted_directives_park_ticket_for_guidance(
    monkeypatch,
) -> None:
    """A legacy malformed directives row must not be retried forever."""
    from unittest.mock import AsyncMock

    import orchestrator.main as orch

    transition = AsyncMock()
    monkeypatch.setattr(orch, "_transition_to_guidance", transition)
    delivery_states = {"PERF-1": {"fingerprint": "old"}}

    await orch._redirect_malformed_directives(
        "http://store",
        "PERF-1",
        ValueError("directives must be an object"),
        object(),
        delivery_states,
    )

    assert delivery_states == {}
    transition.assert_awaited_once()
    args = transition.await_args.args
    assert args[0] == "http://store"
    assert args[1] == "PERF-1"
    assert "custom_fields.directives" in args[2]
    assert "JSON object" in args[2]


@pytest.mark.parametrize(
    "directives",
    [
        {"ssh_key_management": True},
        {"ssh_key_management": "Allow"},
        {"ssh_key_management": "No_Changes"},
        {"ssh_key_management": 0},
        {"ssh_key_management": 1},
        {"ssh_key_management": 3.5},
        {"ssh-key-management": True},
        {"ssh-key-management": "Allow"},
        {"ssh-key-management": "no_changes"},
        {"ssh_key_management": "allow", "ssh-key-management": "no_changes"},
        {"ssh_key_management": "no_changes", "ssh-key-management": "allow"},
    ],
)
def test_restricts_ssh_keys_fails_closed_for_unknown_values(directives) -> None:
    """Only the exact string "allow" may lift the restriction.

    Mutation guard: rewriting ``!= "allow"`` to ``== "no_changes"`` would let
    unknown, alias, or numeric values through and must fail here.
    """
    assert restricts_ssh_keys({"directives": directives})


@pytest.mark.parametrize(
    "directives",
    [
        {"ssh_key_management": "allow"},
        {"ssh-key-management": "allow"},
        {"ssh_key_management": "allow", "ssh-key-management": "allow"},
    ],
)
def test_restricts_ssh_keys_exact_allow_only(directives) -> None:
    assert not restricts_ssh_keys({"directives": directives})
