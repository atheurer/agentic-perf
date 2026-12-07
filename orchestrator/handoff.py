"""Handoff validation between agent stages.

Before dispatching the next agent, the orchestrator checks that the
previous agent's results meet the next agent's preconditions. This
catches problems like insufficient hosts or missing installations
before burning LLM tokens on a doomed run.
"""

from __future__ import annotations

import difflib
import logging
from typing import Any

logger = logging.getLogger(__name__)


def _host_identity_key(value: object) -> str:
    """Return a DNS-, IP-, and case-insensitive key for a host identity."""
    if not isinstance(value, str):
        return ""
    return value.strip().rstrip(".").casefold()


def _check_named_host_identities(ticket: dict[str, Any]) -> tuple[bool, str]:
    """Require user-named hosts to match the hosts allocated for the ticket."""
    cf = ticket.get("custom_fields", {})
    required_hosts = cf.get("required_hosts", [])
    bindings = cf.get("host_bindings", {})
    if not isinstance(bindings, dict):
        bindings = {}
    named_hosts: list[str] = []
    unresolved_refs: list[str] = []
    for host in required_hosts:
        if not isinstance(host, dict):
            continue
        ref = host.get("host_ref")
        if isinstance(ref, str) and ref.strip():
            binding = bindings.get(ref)
            canonical = binding.get("host") if isinstance(binding, dict) else None
            if isinstance(canonical, str) and canonical.strip():
                provenance = binding.get("provenance")
                if (
                    isinstance(provenance, dict)
                    and provenance.get("source") == "crucible_get_local_run_metadata"
                ):
                    roles = binding.get("roles", [])
                    requested_roles = host.get("roles", [])
                    if (
                        not isinstance(roles, list)
                        or not roles
                        or not isinstance(requested_roles, list)
                        or not requested_roles
                        or any(not isinstance(role, str) for role in roles)
                        or any(not isinstance(role, str) for role in requested_roles)
                        or not {role.casefold() for role in requested_roles}.issubset(
                            {role.casefold() for role in roles}
                        )
                        or not all(
                            isinstance(provenance.get(key), str) and provenance.get(key)
                            for key in ("controller", "run_id", "run_path", "digest")
                        )
                    ):
                        return (
                            False,
                            f"host_ref {ref!r} has missing or conflicting discovered "
                            "role provenance; expected=roles from the authorized "
                            "Crucible run metadata",  # scope-ok: validation explains the authoritative endpoint provenance required by this handoff
                        )
                    # Referenced run endpoints are not allocations. The
                    # controller remains the only resource the ticket owns.
                    continue
                named_hosts.append(canonical)
            else:
                unresolved_refs.append(ref)
            continue
        if isinstance(host.get("host"), str) and host["host"].strip():
            named_hosts.append(host["host"])

    if unresolved_refs:
        return (
            False,
            "Triage left unresolved host references on required_hosts: "
            f"{sorted(set(unresolved_refs))}. expected=resolved host_bindings; "
            f"received={sorted(set(unresolved_refs))}. Re-run triage so code "
            "can resolve every host_ref from the human-authored candidate table.",
        )
    if not named_hosts:
        return True, ""

    allocation = cf.get("assigned_hardware_ips", {})
    if not isinstance(allocation, dict):
        return True, ""
    assigned: list[str] = []
    controller = allocation.get("controller")
    if isinstance(controller, str) and controller.strip():
        assigned.append(controller)
    targets = allocation.get("targets", [])
    if isinstance(targets, list):
        assigned.extend(
            target for target in targets if isinstance(target, str) and target.strip()
        )
    if not assigned:
        return True, ""

    assigned_keys = {_host_identity_key(host) for host in assigned}
    missing = [
        host for host in named_hosts if _host_identity_key(host) not in assigned_keys
    ]
    if not missing:
        return True, ""

    details = []
    for host in missing:
        closest = difflib.get_close_matches(host, sorted(assigned), n=1, cutoff=0.5)
        detail = f"required_hosts[].host={host!r}"
        if closest:
            detail += f" (closest assigned host: {closest[0]!r})"
        details.append(detail)

    # #1381: these identities were transcribed by the TRIAGE stage from the
    # human-authored ticket text; the resource agent can only echo what
    # required_hosts contains. Name the originating stage so the operator
    # corrects the source, not the echo.
    return (
        False,
        f"Triage submitted host identities that are not among the assigned "
        f"hosts: {'; '.join(details)}. expected={missing}; "
        f"received={sorted(set(assigned))}. These strings were transcribed "
        f"by the triage stage from human-authored ticket text and are "
        f"re-validated at host-consuming handoffs — correct required_hosts "
        f"(re-run triage or fix the ticket fields); the resource agent "
        f"cannot repair them.",
    )


def check_handoff(status: str, ticket: dict[str, Any]) -> tuple[bool, str]:
    """Validate that a ticket is ready for the given status.

    Returns (ok, reason). If ok is False, reason explains what's wrong.
    """
    checker = _CHECKS.get(status)
    if checker is None:
        return True, ""
    identity_ok, identity_reason = _check_named_host_identities(ticket)
    if not identity_ok:
        return False, identity_reason
    return checker(ticket)


def _resolve_unique_hosts(
    controller: str | None,
    targets: list[str],
    ip_mapping: dict[str, str],
) -> set[str]:
    """Resolve all IPs to a canonical form using ip_mapping, return unique hosts."""
    reverse_map: dict[str, str] = {}
    for pub, priv in ip_mapping.items():
        reverse_map[pub] = priv
        reverse_map[priv] = priv

    def canonical(ip: str) -> str:
        return reverse_map.get(ip, ip)

    hosts = set()
    if controller:
        hosts.add(canonical(controller))
    for t in targets:
        hosts.add(canonical(t))
    return hosts


def _check_preparing_platform(ticket: dict[str, Any]) -> tuple[bool, str]:
    """Validate resource allocation before platform setup.

    Only checks that a resource provider and reservation exist.
    IPs are not expected yet — the platform-agent discovers them.
    """
    cf = ticket.get("custom_fields", {})
    if not cf.get("resource_provider"):
        return False, "No resource provider set"
    # user_provided resources carry no external reservation metadata;
    # the platform agent uses assigned_hardware_ips instead.
    if cf.get("resource_provider") == "user_provided":
        return True, ""
    meta = cf.get("resource_provider_metadata", {})
    if not meta:
        return False, "No resource provider metadata"
    return True, ""


def _check_awaiting_provision(ticket: dict[str, Any]) -> tuple[bool, str]:
    """Validate resource allocation before provisioning."""
    cf = ticket.get("custom_fields", {})
    required_hosts = cf.get("required_hosts", [])
    min_hosts = len(required_hosts) if required_hosts else cf.get("min_hosts", 1)
    roles = []
    if required_hosts:
        for h in required_hosts:
            roles.extend(h.get("roles", []))
    else:
        roles = cf.get("required_roles", [])
    ips = cf.get("assigned_hardware_ips", {})
    controller = ips.get("controller")
    targets = ips.get("targets", [])

    # Jumpstarter boards don't have IPs until after
    # provisioning (flash + boot). Skip all host
    # validation when resource_provider is jumpstarter.
    if cf.get("resource_provider") == "jumpstarter":
        return True, ""

    if not controller and not targets:
        return False, "No hosts allocated — assigned_hardware_ips is empty"

    meta = cf.get("resource_provider_metadata", {})
    ip_mapping: dict[str, str] = {}
    if isinstance(meta, dict):
        ip_mapping = meta.get("ip_mapping", {})
        if not ip_mapping:
            for sub in meta.values():
                if isinstance(sub, dict) and "ip_mapping" in sub:
                    ip_mapping.update(sub["ip_mapping"])

    unique_hosts = _resolve_unique_hosts(controller, targets, ip_mapping)
    total_hosts = len(unique_hosts)

    if total_hosts < min_hosts:
        return (
            False,
            f"Insufficient hosts: {total_hosts} unique host(s) allocated "
            f"but min_hosts={min_hosts} required (roles: {roles}). "
            f"Controller={controller}, targets={targets}",
        )

    controller_canonical = None
    if controller:
        reverse = {v: v for v in ip_mapping.values()}
        reverse.update({k: v for k, v in ip_mapping.items()})
        controller_canonical = reverse.get(controller, controller)

    unique_targets = {(ip_mapping.get(t, t) if t in ip_mapping else t) for t in targets}
    if controller_canonical:
        unique_targets.discard(controller_canonical)

    endpoint_type = cf.get("directives", {}).get("endpoint_type", "remotehosts")
    no_separate_endpoint_host = (
        cf.get("execution_model") == "direct" or endpoint_type == "kube"
    )
    endpoint_only_count = 0
    if not no_separate_endpoint_host:
        if required_hosts:
            endpoint_only_count = sum(
                1 for h in required_hosts if "controller" not in h.get("roles", [])
            )
        elif len(roles) > 1:
            endpoint_only_count = 1

    if endpoint_only_count > 0 and len(unique_targets) < endpoint_only_count:
        return (
            False,
            f"Need {endpoint_only_count} target host(s) separate from the "
            f"controller for roles {roles}, but only {len(unique_targets)} "
            f"unique target(s) found (controller={controller})",
        )

    return True, ""


def _check_executing_benchmark(ticket: dict[str, Any]) -> tuple[bool, str]:
    """Validate provisioning before benchmark execution."""
    cf = ticket.get("custom_fields", {})

    if cf.get("provisioning_complete") is not True:
        hosts = cf.get("hosts_provisioned", [])
        harness = cf.get("harness_name", "unknown")
        return (
            False,
            f"Provisioning not marked complete "
            f"(harness={harness}, hosts_provisioned={hosts})",
        )

    # Require actionable host identities even if the stored field is truthy.
    hosts = cf.get("hosts_provisioned", [])
    if (
        not isinstance(hosts, list)
        or not hosts
        or any(
            not isinstance(host, str) or not host.strip() or host != host.strip()
            for host in hosts
        )
    ):
        return (
            False,
            "Provisioning marked complete but hosts_provisioned must contain "
            "at least one non-empty host string — no actionable provisioning result",
        )

    allocation = cf.get("assigned_hardware_ips", {})
    allocated_hosts: set[str] = set()
    if isinstance(allocation, dict):
        controller = allocation.get("controller")
        targets = allocation.get("targets", [])
        if isinstance(controller, str) and controller.strip():
            allocated_hosts.add(controller)
        if isinstance(targets, list):
            allocated_hosts.update(
                target
                for target in targets
                if isinstance(target, str) and target.strip()
            )
    if not allocated_hosts:
        return (
            False,
            "Provisioning marked complete but the ticket has no assigned host identities",
        )
    unallocated_hosts = sorted(set(hosts) - allocated_hosts)
    if unallocated_hosts:
        return (
            False,
            "Provisioned hosts do not match assigned_hardware_ips: "
            + ", ".join(unallocated_hosts),
        )

    verification = cf.get("provisioning_verification")
    if (
        not isinstance(verification, dict)
        or verification.get("status") != "verified"
        or not isinstance(verification.get("details"), str)
        or not verification["details"].strip()
    ):
        return (
            False,
            "Provisioning marked complete without successful verification details",
        )

    plan = cf.get("execution_plan", {})
    from providers.benchmark_identity import normalize_comparison_steps

    steps = normalize_comparison_steps(plan)
    if steps is None:
        return False, "execution plan steps must be a list of objects"
    current_step = plan.get("current_step")
    if current_step is not None and steps:
        from providers.kernel_plan import preceding_kernel_step

        prev_kernel = preceding_kernel_step(plan, current_step)
        if prev_kernel is not None:
            step_id = str(prev_kernel["id"])
            transitions = cf.get("kernel_transitions", {})
            transition = transitions.get(step_id, {})
            state = transition.get("state", "")
            from agents.provisioning.kernel import verification_from_transition

            verified, _ = verification_from_transition(ticket, step_id)
            if not verified:
                expected = prev_kernel["params"]["kernel"].get("release", "?")
                return (
                    False,
                    f"Kernel transition for step {step_id} is"
                    f" {state!r}, not 'verified'"
                    f" (expected kernel: {expected})",
                )

            from agents.provisioning.host_state import gate_for_ticket, gate_summary

            decisions = gate_for_ticket(cf, step_id)
            blocked_tuning = {
                host: decision
                for host, decision in decisions.items()
                if decision.get("action") != "ok"
            }
            if blocked_tuning:
                return (
                    False,
                    "The kernel transition is verified but host tuning is not "
                    "verified on the current boot: "
                    f"{gate_summary(decisions)}",
                )

    return True, ""


def _check_awaiting_review(ticket: dict[str, Any]) -> tuple[bool, str]:
    """Validate that review has something to review.

    Accepts either benchmark results (run_id + benchmark_status)
    or analysis results (analysis_result from the analyze agent).
    Data-only investigations skip benchmarks entirely.
    """
    cf = ticket.get("custom_fields", {})

    # Analysis-only path: analysis_result is sufficient for review,
    # with one exception: alert-triggered tickets (anomaly_context)
    # require root_cause to be identified before advancing. Confirming
    # that a regression exists is not a complete investigation — the
    # cause must be identified or the analysis must be declared
    # inconclusive so the benchmark path can gather more data.
    analysis = cf.get("analysis_result")
    if analysis:
        if cf.get("anomaly_context"):
            if not isinstance(analysis, dict):
                return False, "Alert-triggered ticket has an invalid analysis result"
            root_cause = analysis.get("root_cause")
            if analysis.get("conclusive") and not (
                isinstance(root_cause, str) and root_cause.strip()
            ):
                return (
                    False,
                    "Alert-triggered ticket has a conclusive analysis result "
                    "but no root_cause — the analyze agent must identify the "
                    "causal change or declare the analysis inconclusive so the "
                    "benchmark path can gather more data.",
                )
        return True, ""

    benchmark_status = cf.get("benchmark_status")
    run_id = cf.get("run_id")

    if not run_id and benchmark_status != "completed":
        return (
            False,
            f"No run_id and benchmark_status={benchmark_status!r} "
            f"— benchmark may not have completed",
        )

    return True, ""


def _check_evaluating_convergence(
    ticket: dict[str, Any],
) -> tuple[bool, str]:
    """Validate benchmark execution before convergence evaluation.

    Fleet investigations may reach evaluating_convergence from the
    fleet coordinator after exhausting all boards — some iterations
    may have failed at resource or provisioning stages without ever
    running a benchmark.  When fleet_exhausted is set, the fleet
    coordinator has already determined the fleet state and the
    evaluate agent must be allowed to run.
    """
    cf = ticket.get("custom_fields", {})

    # Only a current, explicitly enabled fleet investigation with a
    # confirmed hard/soft exhaustion result bypasses the benchmark gate.
    fleet = cf.get("fleet_investigation", {})
    exhaustion = fleet.get("fleet_exhausted")
    confirmed_exhaustion = isinstance(exhaustion, dict) and (
        exhaustion.get("hard") is True or exhaustion.get("soft") is True
    )
    if fleet.get("enabled") is True and confirmed_exhaustion:
        return True, ""

    benchmark_status = cf.get("benchmark_status")
    run_id = cf.get("run_id")

    if not run_id and benchmark_status != "completed":
        return (
            False,
            f"No run_id and benchmark_status={benchmark_status!r} "
            f"— benchmark may not have completed",
        )
    return True, ""


_CHECKS: dict[str, Any] = {
    "preparing_platform": _check_preparing_platform,
    "awaiting_provision": _check_awaiting_provision,
    "executing_benchmark": _check_executing_benchmark,
    "awaiting_review": _check_awaiting_review,
    "evaluating_convergence": _check_evaluating_convergence,
}
