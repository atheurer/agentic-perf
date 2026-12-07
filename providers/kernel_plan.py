"""Deterministic kernel-comparison plan builder (epic #995 wiring).

Turns the ``kernel_comparison`` directive into the canonical A/B
execution plan by transforming the triage-generated plan in code — the
LLM decides *that* a comparison is wanted and supplies the releases; the
builder owns the step shape, ordering, and labels. This mirrors the
project principle that plan topology is an invariant, not a suggestion.

Directive shape (after directive normalization):

    kernel_comparison:
      baseline:  <release A, exact uname -r string>   # required
      candidate: <release B, exact uname -r string>   # required
      order:     AB | ABBA | BAAB                     # optional, default AB
      package:   <rpm package name>                   # optional, default kernel
      repo_url:  <http(s) URL serving the packages>   # optional

Every kernel step boots ALL benchmark hosts (kernel.hosts stays unset);
partial coverage is not a supported configuration in v1.
"""

from __future__ import annotations

import re
from typing import Any

from providers.benchmark_identity import normalize_comparison_steps
from providers.rhel_kernel import (
    _MAX_RELEASE_LEN,
    _PACKAGE_NAME_RE,
    KERNEL_RELEASE_RE,
)

# A repo URL is validated here for plan-level rejection and again (with
# the same rule) by KernelSpec at tool time. Fail at triage, not mid-run.
_REPO_URL_RE = re.compile(r"^https?://[^'\s\\]+$")

_VALID_ORDERS = ("AB", "ABBA", "BAAB")
_LETTER_ROLES = {"A": "baseline", "B": "candidate"}

MAX_REPO_URL_LEN = 512


def validate_kernel_comparison(directive: Any) -> tuple[dict[str, Any] | None, str]:
    """Validate and normalize a kernel_comparison directive.

    Returns ``(normalized, "")`` or ``(None, reason)``. The reason is
    written verbatim into the triage pause comment.
    """
    if not isinstance(directive, dict):
        return None, "kernel_comparison directive must be a mapping"
    baseline = directive.get("baseline")
    if not isinstance(baseline, str) or not baseline:
        return None, (
            "kernel_comparison requires both 'baseline' and 'candidate' releases"
        )
    candidate = directive.get("candidate")
    if not isinstance(candidate, str) or not candidate:
        return None, (
            "kernel_comparison requires both 'baseline' and 'candidate' releases"
        )
    if not baseline or not candidate:
        return (
            None,
            "kernel_comparison requires both 'baseline' and 'candidate' releases",
        )
    for name, release in (("baseline", baseline), ("candidate", candidate)):
        if len(release) > _MAX_RELEASE_LEN or not KERNEL_RELEASE_RE.fullmatch(release):
            return None, (
                f"kernel_comparison.{name} release {release!r} is not an exact "
                "uname -r style release string (VERSION-RELEASE.ARCH)"
            )
    order_raw = directive.get("order")
    order = (str(order_raw) if order_raw else "AB").upper()
    if order not in _VALID_ORDERS:
        return None, (
            f"kernel_comparison.order {order!r} is not one of "
            f"{', '.join(_VALID_ORDERS)}"
        )
    package = directive.get("package")
    if package is None:
        package = "kernel"
    if not isinstance(package, str):
        return None, f"kernel_comparison.package {package!r} is not a package name"
    if not _PACKAGE_NAME_RE.fullmatch(package):
        return None, f"kernel_comparison.package {package!r} is not a package name"
    repo_url = directive.get("repo_url")
    if repo_url is None:
        repo_url = ""
    if not isinstance(repo_url, str):
        return None, ("kernel_comparison.repo_url must be a plain http(s) URL string")
    if repo_url:
        if len(repo_url) > MAX_REPO_URL_LEN or not _REPO_URL_RE.fullmatch(repo_url):
            return None, (
                "kernel_comparison.repo_url must be a plain http(s) URL "
                "with no whitespace or quotes"
            )
    return {
        "baseline": baseline,
        "candidate": candidate,
        "order": order,
        "package": package,
        "repo_url": repo_url,
    }, ""


def _kernel_step(
    step_id: int,
    release: str,
    params: dict[str, Any],
    *,
    role: str = "candidate",
) -> dict[str, Any]:
    """Build one kernel transition step.

    The candidate step installs the directive's package (kernel-rt for the
    RT-vs-stock demo); the baseline step is always a parity reboot of the
    preinstalled stock kernel, so it uses the stock ``kernel`` package —
    installing the candidate package at the baseline release would clobber
    the stock kernel's vmlinuz path and silently boot the wrong kernel
    (observed on PERF-88520DC5).
    """
    package = params["package"] if role == "candidate" else "kernel"
    kernel: dict[str, Any] = {
        "release": release,
        "package": package,
        "reboot_strategy": "serial",
        "hosts": None,
    }
    # Only the candidate needs the directive repo (kernel-rt is not in the
    # distro repos). The baseline uses the preinstalled stock kernel, so
    # pointing it at the candidate repo would be wrong (and refused by the
    # approved_repositories check if the entry only covers the RT tree).
    if params["repo_url"] and role == "candidate":
        kernel["repo_url"] = params["repo_url"]
    return {
        "id": step_id,
        "agent_type": "provision",
        "status": "pending",
        "params": {"label": "kernel", "kernel": kernel},
        "results": {},
    }


def _benchmark_copy(
    step_id: int, template: dict[str, Any], role: str
) -> dict[str, Any]:
    copy = dict(template)
    copy["id"] = step_id
    copy["status"] = "pending"
    copy["results"] = {}
    params = dict(copy.get("params") or {})
    base_label = str(params.get("label") or "benchmark")
    params["label"] = f"{base_label}-kernel-{role}"
    params["kernel_role"] = role
    # One workload group across every benchmark copy: the group is the
    # marker the execution path uses to enforce the epic's immutability
    # requirement — later steps in the group must present an identical
    # runfile fingerprint to the first one's recorded result.
    params["workload_group"] = "kernel-ab"
    copy["params"] = params
    return copy


def build_kernel_comparison_plan(
    plan: dict[str, Any], directive: dict[str, Any]
) -> tuple[dict[str, Any] | None, str]:
    """Transform a plan into the canonical kernel-comparison shape.

    Keeps everything before the first benchmark (resource, harness provision)
    and everything after the last benchmark (review, teardown), replacing the
    benchmark steps with kernel/bench pairs per the order letters. If there
    are fewer benchmark steps than order legs, the first benchmark template
    is cloned for the remaining legs.
    """
    normalized, err = validate_kernel_comparison(directive)
    if normalized is None:
        return None, err

    view = normalize_comparison_steps(plan)
    steps = view.steps
    if not steps:
        return None, "execution plan has no benchmark step to build the comparison from"
    bench_indexes = [
        i for i, s in enumerate(steps) if s.get("agent_type") == "benchmark"
    ]
    if not bench_indexes:
        return None, "execution plan has no benchmark step to build the comparison from"
    current = view.current_index
    if current >= bench_indexes[0]:
        return None, (
            "execution plan already progressed past the first benchmark step; "
            "the kernel_comparison directive must be present at submission time"
        )
    if len(bench_indexes) > len(normalized["order"]):
        return None, (
            f"the plan has {len(bench_indexes)} benchmark step(s) but the "
            f"kernel_comparison order {normalized['order']!r} defines "
            f"{len(normalized['order'])} legs; extra benchmark steps would be "
            "ambiguous. Simplify the ticket's request or remove the "
            "kernel_comparison directive."
        )

    template = dict(steps[bench_indexes[0]])

    # Triage's LLM occasionally emits its own kernel-transition provision
    # steps (a provision step with a params.kernel mapping). Those steps
    # would survive this transform untouched (#1355) — the canonical kernel
    # steps inserted below are the only kernel transitions a kernel-
    # comparison plan may contain, so drop any triage-emitted ones here.
    # Code owns the kernel step; the LLM's version is at best a duplicate
    # transition and at worst carries the baseline package on the candidate
    # leg (observed on PERF-AFD1570F).
    dropped = [
        s
        for s in steps
        if s.get("agent_type") == "provision"
        and isinstance((s.get("params") or {}).get("kernel"), dict)
    ]
    if dropped:
        steps = [s for s in steps if s not in dropped]
        bench_indexes = [
            i for i, s in enumerate(steps) if s.get("agent_type") == "benchmark"
        ]
        if not bench_indexes:
            return None, (
                "execution plan has no benchmark step to build the comparison from"
            )

    new_steps: list[dict[str, Any]] = []
    letter_idx = 0
    last_benchmark_end: int | None = None

    for step in steps:
        if step.get("agent_type") != "benchmark":
            new_steps.append(dict(step))
            continue

        letter = normalized["order"][letter_idx]
        release = normalized["baseline" if letter == "A" else "candidate"]
        kernel_step = _kernel_step(
            len(new_steps), release, normalized, role=_LETTER_ROLES[letter]
        )
        kernel_step["params"]["label"] = f"kernel-{letter}"
        new_steps.append(kernel_step)
        new_steps.append(
            _benchmark_copy(len(new_steps), dict(step), _LETTER_ROLES[letter])
        )
        letter_idx += 1
        last_benchmark_end = len(new_steps)

    while letter_idx < len(normalized["order"]):
        letter = normalized["order"][letter_idx]
        release = normalized["baseline" if letter == "A" else "candidate"]
        kernel_step = _kernel_step(
            len(new_steps), release, normalized, role=_LETTER_ROLES[letter]
        )
        kernel_step["params"]["label"] = f"kernel-{letter}"
        benchmark_step = _benchmark_copy(
            len(new_steps) + 1, template, _LETTER_ROLES[letter]
        )
        insert_at = (
            last_benchmark_end if last_benchmark_end is not None else len(new_steps)
        )
        new_steps[insert_at:insert_at] = [kernel_step, benchmark_step]
        last_benchmark_end = insert_at + 2
        letter_idx += 1

    for i, s in enumerate(new_steps):
        s["id"] = i

    # Invariant: every kernel-transition step the plan carries must match
    # the directive — candidate legs install the directive's package, base
    # legs reboot the preinstalled stock kernel. Defensive check on the
    # transform's own output so a regression here can never reach dnf
    # (#1355). The leg's role is derived from the canonical kernel-<letter>
    # label the transform assigns.
    for s in new_steps:
        kernel = (s.get("params") or {}).get("kernel")
        if not isinstance(kernel, dict):
            continue
        label = str((s.get("params") or {}).get("label") or "")
        letter = label.removeprefix("kernel-")[-1:] if label else ""
        role = _LETTER_ROLES.get(letter)
        expected = normalized["package"] if role == "candidate" else "kernel"
        if kernel.get("package") != expected:
            kernel["package"] = expected

    return {
        "current_step": current,
        "run_ids": list(plan.get("run_ids") or []),
        "steps": new_steps,
    }, ""


def kernel_steps(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """Return all provision steps that have a kernel param."""
    return [
        step
        for step in normalize_comparison_steps(plan, lookup_id=True).steps
        if (step.get("params") or {}).get("kernel")
    ]


def preceding_kernel_step(
    plan: dict[str, Any],
    benchmark_step_id: int | str | None = None,
) -> dict[str, Any] | None:
    """Find the most recent kernel provision step before a benchmark step.

    The handoff gate uses this to require a verified transition before a
    benchmark may run (orchestrator/handoff.py::
    _check_executing_benchmark).
    """
    view = normalize_comparison_steps(plan, lookup_id=True)
    index = view.current_index
    if benchmark_step_id is not None:
        index = next(
            (i for i, step in enumerate(view.steps) if step["id"] == benchmark_step_id),
            0,
        )
    return next(
        (
            step
            for step in reversed(view.steps[:index])
            if (step.get("params") or {}).get("kernel")
        ),
        None,
    )
