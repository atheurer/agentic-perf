"""Closed-vocabulary requirement-to-capability catalog.

Harness configurations declare atomic requirement objects. This module names the
small capability vocabulary and the agent tools that can satisfy or verify each
class. It is intentionally data-only so tests and prompts can consume it.
"""

from __future__ import annotations

from typing import Any

REQUIREMENT_CLASSES = frozenset(
    {
        "access.ssh-as-user",
        "remote.file-placement",
        "net.port-reachability",
        "firewall.policy",
        "package.presence",
        "host.tuning",
        "harness.install",
        "harness.userenv-discovery",
    }
)

TOOL_CAPABILITIES: dict[str, dict[str, Any]] = {
    "setup_passwordless_ssh": {
        "use_when": (
            "Set up non-Crucible controller-to-endpoint SSH access from an "
            "existing source identity. Crucible owns controller-to-endpoint "
            "identity and trust and uses its supported CLI instead."
        ),
        "satisfies": ["access.ssh-as-user"],
        "verifies": "verify_ssh_path",
        "excluded_harnesses": ["crucible"],
    },
    "verify_ssh_path": {
        "use_when": "Check whether one host can authenticate to another as a user.",
        "satisfies": [],
        "verifies": "access.ssh-as-user",
        "benchmark_excluded_harnesses": ["crucible"],
    },
    "test_port_connectivity": {
        "use_when": "Check reachability of a benchmark traffic port.",
        "satisfies": [],
        "verifies": "net.port-reachability",
    },
    "ensure_prerequisites": {
        "use_when": "Install declared host and harness prerequisite packages.",
        "satisfies": ["package.presence"],
        "verifies": "package.presence",
    },
    "install_harness": {
        "use_when": "Install a declared benchmark harness on its controller.",
        "satisfies": ["harness.install"],
        "verifies": "verify_harness_install",
    },
    "verify_harness_install": {
        "use_when": "Verify that a harness installation is usable.",
        "satisfies": [],
        "verifies": "harness.install",
    },
    "tune_hosts": {
        "use_when": "Apply declared host tuning requirements.",
        "satisfies": ["host.tuning"],
        "verifies": "verify_host_tuning",
    },
    "declare_tuning_contract": {
        "use_when": "Declare the complete interface set once per host for low-level or verify-only tuning.",
        "satisfies": [],
        "verifies": "verify_host_tuning",
    },
    "verify_host_tuning": {
        "use_when": "Verify that declared host tuning took effect.",
        "satisfies": [],
        "verifies": "host.tuning",
    },
    "list_controller_userenvs": {
        "use_when": "Discover the userenvs the controller actually reports.",
        "satisfies": ["harness.userenv-discovery"],
        "verifies": "harness.userenv-discovery",
    },
    "disable_firewall": {
        "use_when": "Apply a declared firewall-policy requirement.",
        "satisfies": ["firewall.policy"],
        "verifies": "firewall.policy",
    },
    "open_firewall_port": {
        "use_when": "Open a declared benchmark traffic port.",
        "satisfies": ["firewall.policy"],
        "verifies": "firewall.policy",
    },
    "transfer_file": {
        "use_when": "Place a declared file on a remote host.",
        "satisfies": ["remote.file-placement"],
        "verifies": "remote.file-placement",
    },
    "deploy_secret": {
        "use_when": "Place declared secret material on a remote host.",
        "satisfies": ["remote.file-placement"],
        "verifies": "remote.file-placement",
    },
    "execute_benchmark": {
        "use_when": "Run the approved benchmark after declared preconditions pass.",
        "satisfies": [],
        "verifies": "benchmark.execution",
    },
}


def capability_catalog(
    harness: str | None = None, *, phase: str = ""
) -> list[dict[str, Any]]:
    """Return tools available to a harness, honoring data-driven exclusions."""
    selected = (harness or "").strip().lower()
    entries: list[dict[str, Any]] = []
    for tool, capability in sorted(TOOL_CAPABILITIES.items()):
        if selected and selected in capability.get("excluded_harnesses", []):
            continue
        if phase and selected:
            phase_key = f"{phase}_excluded_harnesses"
            if selected in capability.get(phase_key, []):
                continue
        entries.append({"tool": tool, **capability})
    return entries
