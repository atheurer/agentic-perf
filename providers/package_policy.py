"""Ticket-owned package and harness installation policy."""

from typing import Any

from providers.host_identity import resolve_app_host_reference


def install_role(fields: dict[str, Any], host: str) -> str | None:
    """Match the resolved SSH destination to the current resource allocation."""
    assigned = fields.get("assigned_hardware_ips") or {}
    ssh = fields.get("ssh_hardware_ips") or {}
    if not host.strip() or not isinstance(assigned, dict) or not isinstance(ssh, dict):
        return None
    bindings = fields.get("host_bindings")
    bound_identity, _ = resolve_app_host_reference(host, bindings)
    identities = {host.strip().casefold().rstrip(".")}
    if bound_identity:
        identities.add(bound_identity.casefold().rstrip("."))

    def matches(value: object) -> bool:
        if not isinstance(value, str) or not value.strip():
            return False
        if value.strip().casefold().rstrip(".") in identities:
            return True
        if bound_identity:
            # Allocation slots may name a different alias of the same binding.
            allocated_identity, _ = resolve_app_host_reference(value, bindings)
            return (
                allocated_identity is not None
                and allocated_identity.casefold().rstrip(".") in identities
            )
        return False

    roles = set()
    controller = assigned.get("controller")
    if isinstance(controller, str) and controller.strip():
        if matches(controller) or matches(ssh.get("controller")):
            roles.add("controller")
    targets = assigned.get("targets", [])
    endpoints = ssh.get("targets", [])
    if isinstance(targets, list):
        for index, target in enumerate(targets):
            if not isinstance(target, str) or not target.strip():
                continue
            if matches(target) or (
                isinstance(endpoints, list)
                and len(endpoints) == len(targets)
                and matches(endpoints[index])
            ):
                roles.add("target")

    if len(roles) != 1:
        return None
    role = roles.pop()
    if bound_identity:
        # Bindings can narrow the allocation, including when one machine
        # serves multiple benchmark roles. Older bindings may omit roles.
        if role == "controller":
            controller, _ = resolve_app_host_reference(
                host, bindings, role="controller", allow_unrecorded_role=True
            )
            if not controller:
                return None
        else:
            controller, _ = resolve_app_host_reference(
                host, bindings, role="controller"
            )
            if controller and not any(
                resolve_app_host_reference(host, bindings, role=target_role)[0]
                for target_role in ("target", "sut", "client", "server")
            ):
                return None
    return role


def restriction(
    fields: dict[str, Any],
    role: str | None,
    *,
    planned_kernel: bool = False,
    mutation_required: bool = True,
) -> str:
    """Return the reason to skip, or an empty string when the action is permitted."""
    directives = fields.get("directives", {})
    policy = (
        directives.get("package_mutation", {}) if isinstance(directives, dict) else None
    )
    if not isinstance(policy, dict) or any(
        k not in {"controller", "target"} or v not in ("allow", "read_only")
        for k, v in policy.items()
    ):
        return "Invalid package_mutation directive"
    if role is None:
        return "Cannot establish an unambiguous allocated host role"
    if not mutation_required:
        return ""
    default = "allow" if role == "controller" or planned_kernel else "read_only"
    if policy.get(role, default) == "allow":
        return ""
    return f"Package changes are read-only for the {role} role"


def skipped(host: str, reason: str) -> dict[str, str]:
    return {
        "host": host,
        "status": "skipped",
        "reason_code": "package_mutation_restricted",
        "message": f"{reason}. Installation skipped. Request operator guidance before proceeding.",
    }
