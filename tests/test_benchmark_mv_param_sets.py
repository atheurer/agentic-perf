"""Explicitly planned parameter sets must retain their paired sweep boundaries."""

from copy import deepcopy

import pytest

from agents.benchmark.server import _check_plan_mv_params

PLAN = {
    "duration": [30],
    "sets": [
        {"length": [16, 64], "bitrate-range": ["20M-2G"]},
        {"length": [256, 1024], "bitrate-range": ["20M-10G"]},
    ],
}


def _run_file():
    return {
        "benchmarks": [
            {
                "mv-params": {
                    "sets": [
                        {
                            "params": [
                                {"arg": "duration", "vals": ["30"]},
                                {"arg": "length", "vals": ["16", "64"]},
                                {"arg": "bitrate-range", "vals": ["20M-2G"]},
                            ]
                        },
                        {
                            "params": [
                                {"arg": "duration", "vals": ["30"]},
                                {"arg": "length", "vals": ["256", "1024"]},
                                {"arg": "bitrate-range", "vals": ["20M-10G"]},
                            ]
                        },
                    ]
                }
            }
        ]
    }


def _check(run_file, plan=PLAN):
    return _check_plan_mv_params({}, run_file, plan)


def test_explicit_sets_preserve_independent_sweeps_and_shared_values():
    assert _check(_run_file()) == ""


@pytest.mark.parametrize(
    "change", ["swap", "missing", "extra", "merge", "changed", "shared"]
)
def test_reject_drift_in_each_set(change):
    run_file = _run_file()
    sets = run_file["benchmarks"][0]["mv-params"]["sets"]
    if change == "swap":
        sets.reverse()
    elif change == "missing":
        sets.pop()
    elif change == "extra":
        sets.append(deepcopy(sets[0]))
    elif change == "merge":
        sets[0]["params"][1]["vals"].extend(["256", "1024"])
        sets.pop()
    elif change == "changed":
        sets[1]["params"][2]["vals"] = ["20M-2G"]
    else:
        sets[1]["params"][0]["vals"] = ["40"]
    assert _check(run_file)


def test_reject_unplanned_parameter_even_with_empty_plan_set():
    run_file = {
        "benchmarks": [
            {"mv-params": {"sets": [{"params": [{"arg": "x", "vals": ["1"]}]}]}}
        ]
    }
    assert "does not name" in _check(run_file, {"sets": [{}]})


def test_list_form_preserves_per_role_contracts():
    plan = {
        "sets": [
            [
                {"arg": "cpu", "vals": ["1"], "role": "client"},
                {"arg": "cpu", "vals": ["2"], "role": "server"},
            ]
        ]
    }
    run_file = {
        "benchmarks": [{"mv-params": {"sets": [{"params": deepcopy(plan["sets"][0])}]}}]
    }
    assert _check(run_file, plan) == ""
    run_file["benchmarks"][0]["mv-params"]["sets"][0]["params"][1]["role"] = "all"
    assert "role contract" in _check(run_file, plan)


@pytest.mark.parametrize(
    "sets",
    [
        [[{"arg": "x"}]],
        [{"x": {"role": "all"}}],
        [{"x": []}],
        [{"x": ["1"]}, None],
    ],
)
def test_reject_malformed_planned_sets(sets):
    assert _check(_run_file(), {"sets": sets})


def test_reject_shared_and_per_set_overlap():
    assert "repeats a shared" in _check(
        _run_file(), {"length": [16], "sets": [{"length": [16]}]}
    )


@pytest.mark.parametrize(
    "key,value", [("include", "group"), ("include-preset", "preset"), ("enabled", "no")]
)
def test_reject_unresolved_set_fields(key, value):
    run_file = _run_file()
    run_file["benchmarks"][0]["mv-params"]["sets"][0][key] = value
    assert "unsupported" in _check(run_file)


@pytest.mark.parametrize("key,value", [("enabled", "no"), ("id", "1"), ("ids", ["1"])])
def test_reject_unmodelled_parameter_fields(key, value):
    run_file = _run_file()
    run_file["benchmarks"][0]["mv-params"]["sets"][0]["params"][0][key] = value
    assert "unsupported" in _check(run_file)


def test_reject_global_options_and_absent_benchmarks():
    run_file = _run_file()
    run_file["benchmarks"][0]["mv-params"]["global-options"] = [
        {"name": "group", "params": []}
    ]
    assert "unsupported" in _check(run_file)
    assert _check({"benchmarks": []})
    assert _check(None)


def test_legacy_literal_sets_parameter_still_works_in_list_form():
    plan = [{"arg": "sets", "vals": ["a"]}]
    run_file = {"benchmarks": [{"mv-params": {"sets": [{"params": deepcopy(plan)}]}}]}
    assert _check(run_file, plan) == ""


@pytest.mark.parametrize(
    "value,actual",
    [
        ("a", {"arg": "sets", "vals": ["a"]}),
        (["a", "b"], {"arg": "sets", "vals": ["a", "b"]}),
        ([], {"arg": "sets", "vals": []}),
        (
            {"vals": ["a"], "role": "server"},
            {"arg": "sets", "vals": ["a"], "role": "server"},
        ),
    ],
)
def test_legacy_literal_sets_parameter_in_dictionary_form(value, actual):
    plan = {"sets": value}
    run_file = {"benchmarks": [{"mv-params": {"sets": [{"params": [actual]}]}}]}
    assert _check(run_file, plan) == ""
    actual["vals"] = ["different"]
    assert _check(run_file, plan)


@pytest.mark.parametrize("value", [None, [], [None], "", {}, ["ok", None]])
def test_explicit_sets_reject_missing_or_invalid_runfile_values(value):
    run_file = {
        "benchmarks": [
            {"mv-params": {"sets": [{"params": [{"arg": "x", "vals": value}]}]}}
        ]
    }
    assert "malformed" in _check(run_file, {"sets": [{"x": ["None"]}]})
    del run_file["benchmarks"][0]["mv-params"]["sets"][0]["params"][0]["vals"]
    assert "malformed" in _check(run_file, {"sets": [{"x": ["None"]}]})


def test_duplicate_roleless_plan_entries_are_rejected():
    entry = {"arg": "length", "vals": ["16"]}
    assert "duplicate" in _check(_run_file(), {"sets": [[entry, dict(entry)], {}]})


def test_each_benchmark_must_match_all_sets():
    run_file = _run_file()
    run_file["benchmarks"].append(deepcopy(run_file["benchmarks"][0]))
    run_file["benchmarks"][1]["mv-params"]["sets"][1]["params"][1]["vals"] = ["1"]
    assert _check(run_file)


def test_roleless_plan_does_not_allow_different_values_in_another_role():
    plan = {"sets": [{"cpu": ["1"]}]}
    run_file = {
        "benchmarks": [
            {
                "mv-params": {
                    "sets": [
                        {
                            "params": [
                                {"arg": "cpu", "vals": ["1"], "role": "client"},
                                {"arg": "cpu", "vals": ["2"], "role": "server"},
                            ]
                        }
                    ]
                }
            }
        ]
    }
    assert "different values across roles" in _check(run_file, plan)


def test_unknown_mv_params_fields_are_rejected():
    run_file = _run_file()
    run_file["benchmarks"][0]["mv-params"]["unexpected"] = "value"
    assert "unsupported" in _check(run_file)
