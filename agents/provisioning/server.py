"""FastMCP server for provisioning agent tools.

Exposes host provisioning tools (install, verify, configure, uninstall)
over stdio.  The SkillProvider, SecretsProvider, and SSHExecutor are
constructed lazily on first tool call from environment variables and
ticket data, so credentials and provider internals never cross the LLM
boundary.

Run directly:  python agents/provisioning/server.py
Connected via: AgentMCPClient (agents/mcp_client.py)
"""

from __future__ import annotations

import asyncio
import base64
import copy
import functools
import inspect
import ipaddress
import json
import logging
import os
import re
import shlex
import sys
import textwrap
import time
from collections.abc import Callable
from contextlib import AsyncExitStack
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from fastmcp.tools.base import ToolResult
from pydantic import BaseModel, ConfigDict, with_config
from typing_extensions import Required, TypedDict

_project_root = str(Path(__file__).resolve().parents[2])
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)


from agents.ethtool import (
    compare_flow_rules,
    decode_cpu_mask,
    effective_qdisc_kinds,
    encode_cpu_mask,
    flow_rule_is_verifiable,
    parse_ethtool_channels,
    parse_ethtool_coalesce,
    parse_ethtool_flow_rules,
    parse_irq_name_lines,
    parse_tc_qdisc,
    same_parsed_flow_rule,
)
from agents.infra.topology import format_cpu_list
from agents.mcp_audit import create_ticket_mcp
from agents.provisioning.host_state import (
    COALESCE_ARGS as _COALESCE_ARGS,
)
from agents.provisioning.host_state import (
    HOST_GLOBAL_KEYS,
    QDISC_TOPOLOGY_KEYS,
    UNVERIFIED_SETTINGS,
    canonical_host,
    canonical_value,
    contract_elements,
    contract_field,
    contract_hash,
    contract_records_by_host,
    contracts_by_host,
    dynamic_ip,
    evidence_field,
    gate_for_transition,
    make_reboot_intent,
    make_tuning_verification,
    normalize_coalesce_key,
    resolve_preserve_tuning,
    retained_interfaces,
    target_boot_evidence,
    ticket_requires_tuning,
    tuning_instructions,
    utc_timestamp,
    valid_boot_id,
    validate_contract_interfaces,
    validate_host_global_settings,
)
from agents.provisioning.host_state import (
    blocking as tuning_blocking,
)
from agents.provisioning.host_state import (
    coalesce_argument as _coalesce_argument,
)
from agents.provisioning.host_state import (
    normalize_cpu_contract as _normalize_cpu_contract,
)
from agents.provisioning.host_state import (
    parse_cpu_range as _parse_cpu_range,
)
from agents.requirement_catalog import REQUIREMENT_CLASSES, capability_catalog
from agents.server_utils import (
    AuditedAsyncHTTPClient,
    assert_ticket_active,
    build_secrets_provider,
    build_skill_provider_async,
    build_ssh_from_ticket,
    fetch_ticket,
    read_skill_documents,
    ticket_controller_host,
    ticket_state_headers,
)
from agents.skill_gateway import (
    SKILL_GATEWAY_TOOL_DESCRIPTION,
    organization_manages_harness,
    skill_config_view,
    skill_context_gateway,
)
from agents.tool_ownership import selected_harness_from_ticket
from providers import package_policy
from providers.crucible_identity import crucible_identity_probe_command
from providers.llm.base import ToolDefinition
from providers.redaction import get_shared_redactor
from providers.rhel_kernel import KernelSpec
from providers.skills.multi import DEFAULT_HARNESS
from providers.ssh import SSHExecutor, SSHResult, annotate_host_key_error

logger = logging.getLogger(__name__)

# /proc/sys/kernel/random/boot_id is a UUID; reject anything else so a
# shell error string can never be mistaken for a boot identity.


mcp = create_ticket_mcp("provisioning-agent")


class FlowSteeringTarget(BaseModel):
    """One host/interface pair for active RX rule inspection."""

    model_config = ConfigDict(extra="forbid")

    host: str
    interface: str


@with_config(ConfigDict(extra="forbid", strict=True))
class TuneHostTarget(TypedDict, total=False):
    """Bulk target. Settings with multiple contract forms are validated by canonical_value."""

    host: Required[str]
    interface: Required[str]
    channels: int | str | None
    coalesce: dict | None
    congestion_control: str | None
    disable_firewall: bool
    expected_ip: str | None
    flow_steering_rules: list[dict] | None
    flow_steering_clear_existing: bool
    ip: str | None
    irq_cpus: int | str | list | None
    irq_name_pattern: str
    irq_numa_node: int | None
    irq_pci: str
    irqbalance_mode: str
    mtu: int | str | None
    offloads: dict | None
    pin_irq: bool
    preserve_multiqueue: bool | int | str | None
    qdisc: str | None
    require_address: bool | str | None
    ring_rx: int | None
    ring_tx: int | None
    rmem_max: int | str | None
    wmem_max: int | str | None
    xps: dict | list | None
    xps_workload_cpus: list | None


_SKILLS_DIR = Path(__file__).resolve().parent.parent.parent / "skills"

# Module-level globals — lazily initialized by _ensure_init()
_ssh = None
_skill_provider = None
_secrets_provider = None
_ticket: dict[str, Any] = {}
_initialized = False
# Identity resolution and authorization must use the same ticket revision,
# including when multiple tool calls overlap.
_call_ticket: ContextVar[dict[str, Any] | None] = ContextVar(
    "provisioning_ticket", default=None
)


def _call_fields() -> dict[str, Any]:
    ticket = _call_ticket.get()
    return (ticket if ticket is not None else _ticket).get("custom_fields", {})


def _install_restriction(host: str, *, mutation_required: bool = True) -> str:
    fields = _call_fields()
    return package_policy.restriction(
        fields,
        package_policy.install_role(fields, host),
        mutation_required=mutation_required,
    )


def _filter_installable(hosts: list[str], skipped: dict[str, dict]) -> list[str]:
    allowed = []
    for host in hosts:
        reason = _install_restriction(host)
        if reason:
            skipped[host] = package_policy.skipped(host, reason)
        else:
            allowed.append(host)
    return allowed


async def _ensure_init():
    """Lazily initialize providers and SSH from env vars on first tool call."""
    global _initialized, _ssh, _skill_provider, _secrets_provider, _ticket
    if _initialized:
        return
    _ssh, _ticket = await build_ssh_from_ticket()
    _secrets_provider = build_secrets_provider()
    _skill_provider = await build_skill_provider_async(
        secrets_provider=_secrets_provider,
        resolve_source=False,
        skill_phase="provisioning",
    )
    _initialized = True


_HOST_ARGUMENT_NAMES = {
    "host",
    "hosts",
    "target_host",
    "controller_host",
    "server_ssh_host",
    "client_ssh_host",
}


def _contains_host_identity(value: Any, *, host_value: bool = False) -> bool:
    if isinstance(value, str):
        return host_value and bool(value.strip())
    if isinstance(value, dict):
        return any(
            _contains_host_identity(
                item, host_value=key in _HOST_ARGUMENT_NAMES or key == "host"
            )
            for key, item in value.items()
        )
    if isinstance(value, (list, tuple)):
        return any(
            _contains_host_identity(item, host_value=host_value) for item in value
        )
    if hasattr(value, "model_dump"):
        return _contains_host_identity(value.model_dump(), host_value=True)
    return False


def _contains_registered_host_ref(value: Any, *, host_value: bool = False) -> bool:
    from providers.host_identity import is_host_ref, parse_host_ref_argument

    if isinstance(value, str):
        return parse_host_ref_argument(value) is not None or (
            host_value and is_host_ref(value)
        )
    if isinstance(value, dict):
        return any(
            _contains_registered_host_ref(
                item, host_value=key in _HOST_ARGUMENT_NAMES or key == "host"
            )
            for key, item in value.items()
        )
    if isinstance(value, (list, tuple)):
        return any(
            _contains_registered_host_ref(item, host_value=host_value) for item in value
        )
    if hasattr(value, "model_dump"):
        return _contains_registered_host_ref(value.model_dump(), host_value=True)
    return False


async def _resolve_host_reference_arguments(
    tool: Any, args: tuple[Any, ...], kwargs: dict[str, Any], snapshot: dict[str, Any]
) -> tuple[tuple[Any, ...], dict[str, Any], str | None, dict[str, str]]:
    """Resolve app-owned host handles in a provisioning tool call."""
    signature = inspect.signature(tool)
    bound = signature.bind_partial(*args, **kwargs)
    referenced = any(
        _contains_host_identity(
            value,
            host_value=name in _HOST_ARGUMENT_NAMES or name == "targets",
        )
        for name, value in bound.arguments.items()
        if name in _HOST_ARGUMENT_NAMES or name == "targets"
    )
    if not referenced and "hosts" not in bound.arguments:
        return args, kwargs, None, {}

    from providers.host_identity import (
        is_host_ref,
        parse_host_ref_argument,
        resolve_app_host_reference,
        ticket_host_identity_addresses,
    )

    ticket_id = os.environ.get("TICKET_ID", "").strip() or str(_ticket.get("id") or "")
    if not ticket_id:
        if any(
            _contains_registered_host_ref(
                value, host_value=name in _HOST_ARGUMENT_NAMES or name == "targets"
            )
            for name, value in bound.arguments.items()
            if name in _HOST_ARGUMENT_NAMES or name == "targets"
        ):
            return args, kwargs, "host references require an owning ticket", {}
        return args, kwargs, None, {}
    try:
        ticket = await assert_ticket_active(ticket_id)
    except Exception:
        logger.exception("Could not refresh ticket before resolving host references")
        return (
            args,
            kwargs,
            "ticket state is unavailable; host reference was not resolved",
            {},
        )
    if ticket.get("status") == "rejected":
        return args, kwargs, "the owning ticket is no longer active", {}
    if not ticket:
        return args, kwargs, "the owning ticket could not be read", {}
    snapshot.update(ticket)
    fields = ticket.get("custom_fields")
    bindings = fields.get("host_bindings", {}) if isinstance(fields, dict) else {}
    trusted_hosts = ticket_host_identity_addresses(ticket)

    class _HostReferenceError(ValueError):
        pass

    resolved_to_ref: dict[str, str] = {}

    def resolve_value(
        value: Any, *, host_value: bool = False, role: str | None = None
    ) -> Any:
        if isinstance(value, str) and host_value:
            ref = parse_host_ref_argument(value)
            if is_host_ref(value):
                raise _HostReferenceError(
                    "Host handles in tool arguments must use `host_ref:H<n>` syntax."
                )
            lookup = ref if ref is not None else value
            canonical, error = resolve_app_host_reference(
                lookup,
                bindings,
                allow_exact_hosts=trusted_hosts,
                identity_field="ssh_host",
                role=role,
                allow_unrecorded_role=(
                    role == "controller"
                    and isinstance(fields, dict)
                    and package_policy.install_role(fields, lookup) == role
                ),
            )
            if error or canonical is None:
                raise _HostReferenceError(
                    error or "host reference could not be resolved"
                )
            if ref is not None:
                resolved_to_ref[canonical.casefold()] = f"host_ref:{ref}"
            return canonical
        if isinstance(value, dict):
            return {
                key: resolve_value(
                    item,
                    host_value=key in _HOST_ARGUMENT_NAMES or key == "host",
                    role="controller" if key == "controller_host" else None,
                )
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [resolve_value(item, host_value=host_value) for item in value]
        if isinstance(value, tuple):
            return tuple(resolve_value(item, host_value=host_value) for item in value)
        if hasattr(value, "model_dump") and hasattr(value, "model_copy"):
            data = resolve_value(value.model_dump())
            return value.model_copy(update=data)
        return value

    try:
        for name, value in list(bound.arguments.items()):
            if name in _HOST_ARGUMENT_NAMES:
                # `hosts` is a list of host strings; direct host fields are
                # scalar identities. Nested host fields are handled below.
                bound.arguments[name] = resolve_value(
                    value,
                    host_value=True,
                    role="controller" if name == "controller_host" else None,
                )
            elif name == "targets":
                bound.arguments[name] = resolve_value(value, host_value=True)
    except _HostReferenceError as exc:
        return args, kwargs, str(exc), {}
    return bound.args, bound.kwargs, None, resolved_to_ref


def _redact_resolved_host_refs(value: Any, resolved_to_ref: dict[str, str]) -> Any:
    from providers.host_identity import redact_host_identity_payload

    return redact_host_identity_payload(value, resolved_to_ref)


def _resolve_host_references(tool: Any) -> Any:
    """Expose the same ticket-owned handles to provisioning SSH tools."""

    @functools.wraps(tool)
    async def wrapped(*args: Any, **kwargs: Any) -> str | ToolResult:
        snapshot: dict[str, Any] = {}
        (
            resolved_args,
            resolved_kwargs,
            error,
            resolved_to_ref,
        ) = await _resolve_host_reference_arguments(tool, args, kwargs, snapshot)
        if error:
            return json.dumps(
                {
                    "status": "rejected",
                    "reason_code": "host_identity_unresolved",
                    "message": error,
                }
            )
        token = _call_ticket.set(snapshot if snapshot else None)
        try:
            result = await tool(*resolved_args, **resolved_kwargs)
        finally:
            _call_ticket.reset(token)
        if not isinstance(result, str):
            return result
        try:
            payload = json.loads(result)
        except (TypeError, ValueError):
            return _redact_resolved_host_refs(result, resolved_to_ref)
        content = (
            json.dumps(_redact_resolved_host_refs(payload, resolved_to_ref))
            if resolved_to_ref
            else result
        )
        if isinstance(payload, dict) and (
            payload.get("status") == "guidance_required"
            or payload.get("reason_code") == "package_mutation_restricted"
        ):
            return ToolResult(content=content, is_error=True)
        if (
            isinstance(payload, dict)
            and (
                resolved_to_ref
                or tool.__name__
                in {"verify_host_tuning", "declare_tuning_contract", "tune_hosts"}
            )
            and payload.get("evidence_recorded") is False
            and (
                tool.__name__ != "verify_host_tuning"
                or "error" in payload
                or "evidence_recorded" in payload.get("checks", {})
            )
        ):
            return ToolResult(content=content, is_error=True)
        return content

    return wrapped


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _summarize(results: dict[str, dict]) -> dict:
    """Wrap per-host results with a summary line."""
    total = len(results)
    success = sum(
        1
        for r in results.values()
        # Skipped hosts are their own bucket below; a future result that
        # carries `status: skipped` plus an installed/verified marker must
        # not be double-counted here.
        if r.get("status") != "skipped"
        and (
            r.get("status") in ("success", "ok", "already_installed", "ready")
            or r.get("state")
            in (
                "ok",
                "installed",
                "already_installed",
                "already_default",
                "verified",
                "already_verified",
            )
            or r.get("all_met") is True
            or r.get("installed") is True
            or r.get("verified") is True
        )
    )
    # Expected skips (e.g. controller_only_install scoping) are their own
    # bucket; counting them as failures makes a correct call read as broken.
    skipped = sum(1 for r in results.values() if r.get("status") == "skipped")
    failed = total - success - skipped
    summary = f"{total} host(s): {success} success, {skipped} skipped, {failed} failed"
    result = {"results": results, "summary": summary}
    if any(
        r.get("reason_code") == "package_mutation_restricted" for r in results.values()
    ):
        result["status"] = "guidance_required"
    return result


def _ip_interface_matches(expected: object, actual: object) -> bool:
    """Match a live interface against an exact CIDR or address expectation."""
    expected_text = str(expected).strip()
    actual_text = str(actual).strip()
    try:
        if "/" in expected_text:
            expected_interface = ipaddress.ip_interface(expected_text)
            if "/" not in actual_text:
                return False
            actual_interface = ipaddress.ip_interface(actual_text)
            return (
                actual_interface.ip == expected_interface.ip
                and actual_interface.network.prefixlen
                == expected_interface.network.prefixlen
            )
        actual_address = ipaddress.ip_address(actual_text.split("/", 1)[0])
        return actual_address == ipaddress.ip_address(expected_text)
    except ValueError:
        return False


async def _gather_for_hosts(
    hosts: list[str],
    coro_fn,
    *args,
    **kwargs,
) -> dict[str, dict]:
    """Run coro_fn concurrently for each host and collect its result by host."""
    coros = [coro_fn(h, *args, **kwargs) for h in hosts]
    raw = await asyncio.gather(*coros, return_exceptions=True)
    results: dict[str, dict] = {}
    for host, result in zip(hosts, raw):
        if isinstance(result, Exception):
            results[host] = {"status": "error", "message": str(result)}
        else:
            results[host] = result
    return results


def _effective_controller_host(controller_host: str) -> str:
    """Resolve a controller from the call, then from ticket allocation.

    Controller-only harness operations must not fall back to checking every
    endpoint when the model omits the optional controller argument. The ticket
    already owns the authoritative controller/target role assignment.
    """
    explicit = str(controller_host or "").strip()
    if explicit:
        return explicit
    fields = _call_fields()
    assigned = fields.get("assigned_hardware_ips")
    ssh_addresses = fields.get("ssh_hardware_ips")
    # A non-empty assigned map is authoritative for whether a controller role
    # exists. A stale SSH projection must not resurrect a removed controller.
    if isinstance(assigned, dict) and assigned:
        if "controller" not in assigned:
            return ""
        assigned_value = assigned.get("controller")
        assigned_text = (
            assigned_value.strip()
            if isinstance(assigned_value, str) and assigned_value.strip()
            else ""
        )
        if not assigned_text:
            return ""
        if isinstance(ssh_addresses, dict):
            ssh_value = ssh_addresses.get("controller")
            if isinstance(ssh_value, str) and ssh_value.strip():
                return ssh_value.strip()
        return assigned_text
    if isinstance(ssh_addresses, dict) and ssh_addresses:
        if "controller" not in ssh_addresses:
            return ""
        ssh_value = ssh_addresses.get("controller")
        return (
            ssh_value.strip()
            if isinstance(ssh_value, str) and ssh_value.strip()
            else ""
        )
    return ticket_controller_host({"custom_fields": fields}) or ""


def _awk_interface_token(interface: str) -> str:
    escaped = _awk_regex_escape(interface)
    return f"(^|[^0-9A-Za-z.]){escaped}([^0-9A-Za-z.]|$)"


def _filter_controller_only(
    hosts: list[str],
    controller_host: str,
    provisioning: dict,
    harness_name: str = "",
) -> tuple[list[str], dict[str, dict]]:
    """Filter hosts when controller_only_install is set.

    Returns (filtered_hosts, skipped_results).  Skipped hosts get a
    ``status: skipped`` entry so the caller can merge them into the
    final result dict.
    """
    if not isinstance(controller_host, str):
        return hosts, {}
    # Normalize before exact comparison — a whitespace-padded controller
    # address would otherwise inject a bogus target instead of matching.
    controller_host = controller_host.strip()
    if not provisioning.get("controller_only_install", True) or not controller_host:
        return hosts, {}

    filtered = [h for h in hosts if str(h).strip() == controller_host]
    if not filtered:
        # controller_host is authoritative: when the caller scopes to a
        # dedicated controller but omits it from the host list, inject it
        # rather than skipping every host and doing nothing. The caller's
        # non-controller hosts are still reported as skipped below.
        filtered = [controller_host]
    skipped: dict[str, dict] = {}
    for h in hosts:
        if str(h).strip() != controller_host:
            skipped[h] = {
                "host": h,
                "harness": harness_name,
                "status": "skipped",
                "message": (
                    "controller_only_install: harness only installed on controller"
                ),
            }
    return filtered, skipped


# ---------------------------------------------------------------------------
# Helper functions — single-host logic
# ---------------------------------------------------------------------------


def _parse_os_release(text: str) -> str:
    """Parse /etc/os-release output into a normalized OS string like 'rhel9' or 'fedora41'."""
    fields: dict[str, str] = {}
    for line in text.strip().splitlines():
        m = re.match(r'^(\w+)="?([^"]*)"?$', line)
        if m:
            fields[m.group(1)] = m.group(2)

    os_id = fields.get("ID", "unknown").lower()
    version = fields.get("VERSION_ID", "")

    # Normalize: "rhel" stays "rhel", "rocky" -> "rhel" (RHEL-compatible)
    rhel_compat = {"rocky", "almalinux", "ol", "scientific"}
    if os_id in rhel_compat:
        os_id = "rhel"

    major = version.split(".")[0] if version else ""
    return f"{os_id}{major}" if major else os_id


def _os_matches(detected: str, supported: list[str]) -> bool:
    """Check if detected OS matches any entry in supported list (prefix match)."""
    for s in supported:
        if detected.startswith(s) or s.startswith(detected):
            return True
    return False


async def validate_platform_contract(
    ssh: SSHExecutor,
    host: str,
    private_config: dict,
) -> dict:
    """Validate host OS, repos, and packages against platform_contract."""
    contract = private_config.get("platform_contract")
    if not contract:
        return {"status": "ok", "message": "No platform contract to validate"}

    result: dict[str, Any] = {
        "status": "ok",
        "detected_os": "",
        "os_match": True,
        "missing_repos": [],
        "missing_packages": [],
        "message": "",
    }
    failures = []

    # OS detection
    supported_os = contract.get("supported_os", [])
    if supported_os:
        os_result = await ssh.run(host, "cat /etc/os-release")
        if os_result.exit_code != 0:
            result["status"] = "failed"
            result["message"] = f"Could not detect OS on {host}: {os_result.stderr}"
            return result

        detected = _parse_os_release(os_result.stdout)
        result["detected_os"] = detected

        if not _os_matches(detected, supported_os):
            result["os_match"] = False
            result["status"] = "failed"
            failures.append(f"OS '{detected}' is not in supported list: {supported_os}")

    # Repo validation
    required_repos = contract.get("required_repos", [])
    if required_repos:
        repo_result = await ssh.run(
            host, "dnf repolist --enabled 2>/dev/null || yum repolist 2>/dev/null"
        )
        repo_output = repo_result.stdout.lower() if repo_result.exit_code == 0 else ""
        for repo in required_repos:
            if repo.lower() not in repo_output:
                result["missing_repos"].append(repo)
        if result["missing_repos"]:
            result["status"] = "failed"
            failures.append(f"Missing required repos: {result['missing_repos']}")

    # Package validation (soft warning, not fatal)
    required_packages = contract.get("required_packages", [])
    if required_packages:
        for pkg in required_packages:
            pkg_result = await ssh.run(
                host, f"which {pkg} 2>/dev/null || rpm -q {pkg} 2>/dev/null"
            )
            if pkg_result.exit_code != 0:
                result["missing_packages"].append(pkg)
        if result["missing_packages"]:
            logger.info(
                f"[provision] Missing packages on {host} (can be installed): "
                f"{result['missing_packages']}"
            )

    if failures:
        result["message"] = "; ".join(failures)
    elif result["missing_packages"]:
        result["message"] = (
            f"Platform compatible. Missing packages (installable): "
            f"{result['missing_packages']}"
        )
    else:
        result["message"] = "Platform contract satisfied"

    return result


async def _check_host_prerequisites_one(host: str) -> dict:
    """Check single host for required software.

    Presence is detected with ``rpm -q --`` — the same package-database read
    the install path relies on, in the same SSH context — because
    "installed" and "the shell can find it" can disagree: the old `which`
    lookup in the non-interactive SSH shell misreported present packages as
    missing on a fully provisioned controller (issue #1583). The exact
    detection command and its output are returned so a future false positive
    is diagnosable from the tool result alone.
    """
    prereqs = {}
    for cmd in _CONTROLLER_PREREQUISITES:
        check = await _ssh.run(
            host,
            f"rpm -q -- {shlex.quote(cmd)}",
            timeout=10,
            mutating=False,
        )
        installed = check.exit_code == 0
        entry: dict[str, Any] = {
            "installed": installed,
            "version": (check.stdout.strip().splitlines() or [""])[-1]
            if installed
            else None,
            "detection": {
                "command": f"rpm -q -- {shlex.quote(cmd)}",
                "exit_code": check.exit_code,
                "output": check.stdout.strip()[:200],
            },
        }
        if not installed:
            # Secondary evidence, not the primary signal: an executable on
            # PATH outside the rpm database (distroless image, container
            # mount, static binary) still satisfies the requirement's
            # intent. Use `command -v`, not `which`: `which` is not POSIX
            # and can be absent where `command -v` exists.
            probe = await _ssh.run(
                host,
                f"command -v {shlex.quote(cmd)} 2>/dev/null "
                f"&& {shlex.quote(cmd)} --version 2>/dev/null | head -1",
                timeout=10,
                mutating=False,
            )
            on_path = probe.exit_code == 0 and probe.stdout.strip()
            if on_path:
                entry["installed"] = True
                entry["version"] = probe.stdout.strip().splitlines()[-1]
                entry["detection"]["fallback_output"] = probe.stdout.strip()[:200]
        prereqs[cmd] = entry

    all_met = all(p["installed"] for p in prereqs.values())
    return {
        "host": host,
        "prerequisites": prereqs,
        "all_met": all_met,
        "message": f"All prerequisites met on {host}"
        if all_met
        else f"Missing prerequisites on {host}",
    }


async def _install_packages_one(host: str, packages: list[str]) -> dict:
    """Install packages on a single host."""
    pkg_list = shlex.join(packages)
    # LC_ALL=C: the caller reads "Nothing to do" from this output to classify
    # a no-transaction success (#1583), and the phrase is locale-dependent.
    result = await _ssh.run(
        host,
        f"env LC_ALL=C dnf install -y -- {pkg_list}",
        timeout=300,
        mutating=True,
    )
    response = {
        "host": host,
        "packages": packages,
        "status": "success" if result.exit_code == 0 else "failed",
        "exit_code": result.exit_code,
    }
    # Always return the transaction output: "Nothing to do" on success is
    # the observable difference between "dnf changed the host" and "dnf
    # changed nothing", which the mutation report depends on (#1583).
    response["output"] = result.stdout.strip()[:500]
    if result.exit_code != 0:
        response["error"] = result.stderr or ""
    return response


BASE_HOST_PACKAGES = ["nmap-ncat"]

# Harness commands required on the controller. Detected by package name
# with rpm (see _check_host_prerequisites_one, #1583).
_CONTROLLER_PREREQUISITES = ("podman", "git", "jq", "curl")


async def _query_packages_with_evidence(
    host: str, packages: list[str]
) -> tuple[list[str], list[str], list[dict[str, Any]]]:
    """Split packages by rpm presence, keeping each read as evidence.

    The per-package command and output are what make a "missing" report
    actionable (and contestable) instead of a bare name (issue #1583).
    """
    present, missing, evidence = [], [], []
    for pkg in dict.fromkeys(packages):
        command = f"rpm -q -- {shlex.quote(pkg)} 2>/dev/null"
        check = await _ssh.run(host, command, timeout=10, mutating=False)
        evidence.append(
            {
                "package": pkg,
                "command": command,
                "exit_code": check.exit_code,
                "output": check.stdout.strip()[:200],
            }
        )
        if check.exit_code == 0:
            present.append(pkg)
        elif check.exit_code == 1:
            missing.append(pkg)
        else:
            raise RuntimeError(f"Could not check package {pkg}")
    return present, missing, evidence


async def _query_packages(
    host: str, packages: list[str]
) -> tuple[list[str], list[str]]:
    present, missing, _ = await _query_packages_with_evidence(host, packages)
    return present, missing


async def _ensure_prerequisites_one(
    host: str,
    is_controller: bool,
    extra_packages: list[str],
    endpoint_type: str,
) -> dict:
    """Check and install missing prerequisites on a single host.

    Mutations are reported from OBSERVATION, never from intent (issue
    #1583): a package counts as newly installed only when the rpm
    database shows it missing before the dnf call and present after it.
    This is what keeps a read_only ticket unstalled on an already
    provisioned host, and what keeps dnf's "Nothing to do" from being
    reported as an installation.
    """
    base = BASE_HOST_PACKAGES if endpoint_type == "remotehosts" else []
    already_present, to_install, evidence = await _query_packages_with_evidence(
        host, [*base, *extra_packages]
    )

    if is_controller:
        prereqs = await _check_host_prerequisites_one(host)
        for pkg, info in prereqs.get("prerequisites", {}).items():
            if info.get("installed"):
                already_present.append(pkg)
            elif pkg not in to_install:
                to_install.append(pkg)
                if "detection" in info:
                    # A missing controller prerequisite must carry the same
                    # actionable evidence as a missing base package (#1583).
                    evidence.append(
                        {
                            "package": pkg,
                            **info["detection"],
                        }
                    )

    reason = _install_restriction(host, mutation_required=bool(to_install))
    if reason:
        return {
            **package_policy.skipped(host, reason),
            "already_present": already_present,
            "missing_packages": to_install,
            "newly_installed": [],
            "failed": [],
            # The guidance consumer sees exactly which read reported the
            # package missing, not just the conclusion.
            "detection_evidence": [item for item in evidence if item["exit_code"] != 0],
        }

    newly_installed = []
    failed = []
    if to_install:
        result = await _install_packages_one(host, to_install)
        if result.get("status") == "success":
            # Observed transition, not intent: re-query the package database
            # whatever the dnf text said (#1583). "Nothing to do" (parsed
            # under LC_ALL=C) means dnf created no transaction -- packages
            # confirmed present by the re-query were present all along, so
            # they are already present, never newly installed; anything the
            # re-query still cannot see is a failure, indeterminate text or
            # not.
            present_after, still_missing, _ = await _query_packages_with_evidence(
                host, to_install
            )
            newly_installed = [
                pkg
                for pkg in present_after
                if "nothing to do" not in (result.get("output") or "").lower()
            ]
            failed = still_missing
            if "nothing to do" in (result.get("output") or "").lower():
                already_present.extend(present_after)
        else:
            failed = to_install

    already_satisfied = not failed and not newly_installed
    return {
        "host": host,
        "already_present": already_present,
        "newly_installed": newly_installed,
        "failed": failed,
        "status": "success" if not failed else "failed",
        "already_satisfied": already_satisfied,
    }


async def _discover_crucible_token_files(
    ssh: SSHExecutor, host: str, install_path: str
) -> list[str]:
    """Read registries.json on the host and extract all referenced token file paths."""
    result = await ssh.run(
        host, f"cat {install_path}/config/registries.json 2>/dev/null"
    )
    if result.exit_code != 0 or not result.stdout.strip():
        return []

    try:
        reg = json.loads(result.stdout)
    except Exception:
        logger.warning(f"[provision] Could not parse registries.json on {host}")
        return []

    paths = []
    if reg.get("controller", {}).get("pull-token"):
        paths.append(reg["controller"]["pull-token"])
    pub = reg.get("engines", {}).get("public", {})
    if pub.get("push-token"):
        paths.append(pub["push-token"])
    if pub.get("quay", {}).get("refresh-expiration", {}).get("token-file"):
        paths.append(pub["quay"]["refresh-expiration"]["token-file"])
    priv = reg.get("engines", {}).get("private", {})
    if priv.get("tokens", {}).get("push"):
        paths.append(priv["tokens"]["push"])
    if priv.get("tokens", {}).get("pull"):
        paths.append(priv["tokens"]["pull"])
    if priv.get("quay", {}).get("refresh-expiration", {}).get("token-file"):
        paths.append(priv["quay"]["refresh-expiration"]["token-file"])
    for ue in reg.get("userenvs", []):
        if ue.get("pull-token"):
            paths.append(ue["pull-token"])

    return paths


async def cleanup_harness(
    ssh: SSHExecutor,
    host: str,
    harness_name: str,
    install_path: str | None = None,
    pre_uninstall_commands: list[str] | None = None,
) -> dict:
    """Remove a harness installation from a host.

    Takes an explicit ssh executor (rather than using the module-global
    _ssh) so it's directly importable and callable by other agents —
    e.g. the resource agent calls this during teardown, outside the
    provisioning MCP server process where _ssh is never initialized.
    """
    path = install_path or f"/opt/{harness_name}"
    cleanup_details = []

    for cmd in pre_uninstall_commands or []:
        logger.info(f"[provision] Pre-uninstall on {host}: {cmd}")
        await ssh.run(host, cmd, timeout=120)

    if harness_name == "crucible":
        token_files = await _discover_crucible_token_files(ssh, host, path)
        if token_files:
            logger.info(
                f"[provision] Found {len(token_files)} token files in "
                f"registries.json on {host}"
            )

        await ssh.run(
            host,
            "podman ps -a --format '{{.Names}}' 2>/dev/null | grep '^crucible-'"
            " | xargs -r podman stop 2>/dev/null"
            " && podman ps -a --format '{{.Names}}' 2>/dev/null | grep '^crucible-'"
            " | xargs -r podman rm 2>/dev/null"
            " ; echo done",
            timeout=120,
        )
        cleanup_details.append("containers: stopped and removed")
        logger.info(f"[provision] Stopped crucible containers on {host}")

        for token_path in token_files:
            await ssh.run(host, f"rm -f {token_path}")
            cleanup_details.append(f"token: {token_path}")
        logger.info(f"[provision] Removed {len(token_files)} token files on {host}")

        for artifact in [
            "/usr/bin/crucible",
            "/etc/sysconfig/crucible",
            "/etc/profile.d/crucible_completions.sh",
        ]:
            await ssh.run(host, f"rm -f {artifact}")
        cleanup_details.append("system: symlinks, sysconfig, profile.d")

        await ssh.run(host, "rm -rf /root/.crucible", timeout=60)
        cleanup_details.append("config: /root/.crucible")

        # Preserve run results — only remove ancillary state
        # (logs, CDM index, container images, etc.), not the
        # run data that operators need for post-hoc analysis.
        await ssh.run(
            host,
            "find /var/lib/crucible -mindepth 1 -maxdepth 1"
            " -not -name 'run' -exec rm -rf {} +",
            timeout=120,
        )
        cleanup_details.append("data: /var/lib/crucible (run/ preserved)")

    logger.info(f"[provision] Removing {harness_name} install dir {path} on {host}")
    result = await ssh.run(host, f"rm -rf {path}", timeout=120)
    if result.exit_code != 0:
        return {
            "host": host,
            "harness": harness_name,
            "status": "failed",
            "cleanup_details": cleanup_details,
            "message": f"Failed to remove {path}: {result.stderr}",
        }

    await ssh.run(host, f"rm -rf {path}-moved-on-*", timeout=60)

    return {
        "host": host,
        "harness": harness_name,
        "status": "success",
        "cleanup_details": cleanup_details,
        "message": f"{harness_name} fully uninstalled from {host}",
    }


async def _validate_and_deploy_contract(host: str, private_config: dict) -> dict:
    """Validate install contract secrets and deploy them to the host."""
    contract = private_config.get("install_contract")
    if not contract:
        return {"status": "ok", "deployed_files": [], "message": "No install contract"}

    secrets_map = private_config.get("secrets", {})
    secret_files = contract.get("secret_files", [])
    missing = []
    resolved = []

    async with AsyncExitStack() as stack:
        for entry in secret_files:
            secret_key = entry["secret_key"]
            secret_path = secrets_map.get(secret_key)
            required = entry.get("required", True)
            description = entry.get("description", secret_key)

            if not secret_path:
                if required:
                    missing.append(f"{secret_key}: no path in secrets config")
                continue

            if _secrets_provider is None:
                if required:
                    missing.append(
                        f"{secret_key}: no secrets provider configured",
                    )
                continue

            local_path = await stack.enter_async_context(
                _secrets_provider.secret_file(secret_path),
            )
            if local_path is None:
                if required:
                    missing.append(
                        f"{description} ({secret_path}): not found in secrets store",
                    )
                continue

            resolved.append(
                {
                    "secret_key": secret_key,
                    "local_path": str(local_path),
                    "remote_path": entry["remote_path"],
                    "description": description,
                }
            )

        if missing:
            return {
                "status": "failed",
                "message": (
                    f"Install contract validation failed. "
                    f"Missing {len(missing)} required input(s):\n"
                    + "\n".join(f"  - {m}" for m in missing)
                ),
                "missing": missing,
            }

        deployed = []
        for item in resolved:
            scp_result = await _ssh.copy_to(
                host,
                item["local_path"],
                item["remote_path"],
                mutating=True,
            )
            if scp_result.exit_code != 0:
                return {
                    "status": "failed",
                    "message": (
                        f"Failed to deploy {item['description']} to "
                        f"{host}:{item['remote_path']}: {scp_result.stderr}"
                    ),
                }
            deployed.append(f"{item['secret_key']} -> {item['remote_path']}")
            logger.info(
                f"[provision] Deployed {item['secret_key']} to "
                f"{host}:{item['remote_path']}",
            )

    for cmd in contract.get("pre_install_commands", []):
        logger.info(f"[provision] Contract pre-install on {host}: {cmd}")
        await _ssh.run(host, cmd, timeout=60)

    return {
        "status": "ok",
        "deployed_files": deployed,
        "message": f"Contract satisfied: {len(deployed)} file(s) deployed",
    }


async def _install_harness_one(
    host: str,
    harness_name: str,
    private_config: dict,
    provisioning: dict,
    constraints: dict,
    branch: str = "",
) -> dict:
    """Install harness on a single host."""
    install_method = provisioning.get("install_method", "git_clone")
    target_path = provisioning.get("install_target_path", f"/opt/{harness_name}")

    if provisioning.get("skip_install") or install_method == "none":
        verify_cmd = provisioning.get("verify_command", "podman --version")
        verify_result = await _ssh.run(host, verify_cmd, timeout=15)
        if verify_result.exit_code == 0:
            return {
                "host": host,
                "harness": harness_name,
                "status": "ready",
                "message": (
                    f"No installation needed for {harness_name}. "
                    f"Runtime verified: {verify_result.stdout.strip()}"
                ),
            }
        else:
            return {
                "host": host,
                "harness": harness_name,
                "status": "missing_runtime",
                "message": (
                    f"{harness_name} requires "
                    f"{provisioning.get('prerequisites', ['podman'])} "
                    f"but verification failed: {verify_result.stderr.strip()}"
                ),
            }

    platform_result = await validate_platform_contract(_ssh, host, private_config)
    if platform_result["status"] == "failed":
        return {
            "host": host,
            "harness": harness_name,
            "status": "platform_incompatible",
            "message": platform_result["message"],
            "detected_os": platform_result.get("detected_os"),
        }

    contract_result = await _validate_and_deploy_contract(host, private_config)
    if contract_result["status"] == "failed":
        return {
            "host": host,
            "harness": harness_name,
            "status": "contract_failed",
            "message": contract_result["message"],
            "missing": contract_result.get("missing", []),
        }

    if install_method == "public_install":
        installer_url = provisioning.get("installer_url")
        if not installer_url:
            return {
                "host": host,
                "status": "failed",
                "message": f"No installer_url in private config for {harness_name}",
            }

        installer_path = "/tmp/harness-install.sh"
        logger.info(f"[provision] Downloading installer from {installer_url}")
        dl_result = await _ssh.run(
            host,
            f"curl --fail --silent --output {installer_path} {installer_url}"
            f" && chmod +x {installer_path}",
            timeout=60,
        )
        if dl_result.exit_code != 0:
            return {
                "host": host,
                "status": "failed",
                "message": f"Failed to download installer: {dl_result.stderr}",
            }

        flags = provisioning.get("install_flags", {})
        flag_parts = []
        for flag, value in flags.items():
            if value is None:
                flag_parts.append(f"--{flag}")
            else:
                flag_parts.append(f"--{flag} {value}")
        if branch and branch.lower() not in ("latest", "default"):
            flag_parts.append(f"--release {branch}")
        flags_str = " ".join(flag_parts)

        cmd = f"{installer_path} {flags_str}"
        logger.info(f"[provision] Running installer on {host}: {cmd}")
        result = await _ssh.run(host, cmd, timeout=1800)

        if result.exit_code != 0:
            return {
                "host": host,
                "harness": harness_name,
                "status": "failed",
                "exit_code": result.exit_code,
                "install_path": target_path,
                "output": result.stdout or "",
                "error": result.stderr or "",
                "message": f"Install failed (exit {result.exit_code})",
            }

        for post_cmd in provisioning.get("post_install_commands", []):
            logger.info(f"[provision] Post-install on {host}: {post_cmd}")
            post_result = await _ssh.run(host, post_cmd, timeout=120)
            if post_result.exit_code != 0:
                logger.warning(
                    f"[provision] Post-install command failed: {post_result.stderr}"
                )

        await _ssh.run(host, f"rm -f {installer_path}")

        return {
            "host": host,
            "harness": harness_name,
            "status": "success",
            "exit_code": 0,
            "install_path": target_path,
            "constraints": constraints,
            "contract": contract_result.get("deployed_files", []),
            "message": f"{harness_name} installed via public installer",
        }

    if install_method == "git_clone":
        git_url = provisioning.get("git_url")
        if not git_url:
            return {
                "host": host,
                "status": "failed",
                "message": f"No git_url in private config for {harness_name}",
            }

        pre_install_steps = provisioning.get("pre_install_steps", [])
        for step in pre_install_steps:
            logger.info(f"[provision] Pre-install step on {host}: {step}")
            pre_result = await _ssh.run(host, step, timeout=300)
            if pre_result.exit_code != 0:
                logger.warning(
                    f"[provision] Pre-install step failed (continuing): "
                    f"{pre_result.stderr}"
                )

        branch_flag = f"-b {branch}" if branch else ""
        logger.info(f"[provision] Cloning {git_url} to {host}:{target_path}")
        await _ssh.run(host, f"rm -rf {target_path}")
        result = await _ssh.run(
            host,
            f"git clone {branch_flag} {git_url} {target_path}",
            timeout=300,
        )
        if result.exit_code != 0:
            return {
                "host": host,
                "status": "failed",
                "message": f"Git clone failed: {result.stderr}",
            }

        install_cmd = provisioning.get("run_install_as_root")
        if not install_cmd:
            install_script = provisioning.get("install_script", "install.sh")
            install_cmd = f"./{install_script}"
        cmd = f"cd {target_path} && {install_cmd}"
        logger.info(f"[provision] Running install on {host}: {cmd}")
        result = await _ssh.run(host, cmd, timeout=900)

        response = {
            "host": host,
            "harness": harness_name,
            "status": "success" if result.exit_code == 0 else "failed",
            "exit_code": result.exit_code,
            "install_path": target_path,
            "message": f"{harness_name} installed"
            if result.exit_code == 0
            else f"Install failed (exit {result.exit_code})",
        }
        if result.exit_code == 0:
            response["constraints"] = constraints
            response["contract"] = contract_result.get("deployed_files", [])
        else:
            response["output"] = result.stdout or ""
            response["error"] = result.stderr or ""
        return response

    if install_method == "binary_download":
        install_cmd = provisioning.get("install_command")
        if not install_cmd:
            return {
                "host": host,
                "status": "failed",
                "message": (f"No install_command in private config for {harness_name}"),
            }

        logger.info(f"[provision] Installing {harness_name} binary on {host}")
        result = await _ssh.run(host, install_cmd, timeout=120)
        response = {
            "host": host,
            "harness": harness_name,
            "status": "success" if result.exit_code == 0 else "failed",
            "exit_code": result.exit_code,
            "install_path": target_path,
            "message": (
                f"{harness_name} binary installed"
                if result.exit_code == 0
                else f"Binary install failed (exit {result.exit_code})"
            ),
        }
        if result.exit_code != 0:
            response["output"] = result.stdout or ""
            response["error"] = result.stderr or ""
        return response

    if install_method == "container_image":
        image = provisioning.get("container_image")
        if not image:
            return {
                "host": host,
                "status": "failed",
                "message": (f"No container_image in private config for {harness_name}"),
            }

        logger.info(f"[provision] Pulling container image {image} on {host}")
        result = await _ssh.run(host, f"podman pull {image}", timeout=300)
        response = {
            "host": host,
            "harness": harness_name,
            "status": "success" if result.exit_code == 0 else "failed",
            "exit_code": result.exit_code,
            "install_path": image,
            "message": (
                f"{harness_name} container image pulled"
                if result.exit_code == 0
                else f"Image pull failed (exit {result.exit_code})"
            ),
        }
        if result.exit_code != 0:
            response["output"] = result.stdout[-1000:] if result.stdout else ""
            response["error"] = result.stderr[-1000:] if result.stderr else ""
        return response

    return {
        "host": host,
        "status": "failed",
        "message": f"Unknown install_method '{install_method}' for {harness_name}",
    }


async def _verify_harness_install_one(
    host: str,
    harness_name: str,
    provisioning: dict,
    install_path: str = "",
) -> dict:
    """Verify harness installation and required controller context read-only.

    Crucible's benchmark agent needs both a working controller installation and
    the controller's bootstrap document.  The latter is deliberately checked
    here without copying, updating, or otherwise modifying the installation so
    that ``on_existing_install=skip`` still gives later agents an accurate
    readiness result.
    """
    path = install_path or provisioning.get(
        "install_target_path", f"/opt/{harness_name}"
    )
    default_verify_cmd = (
        f"{path}/bin/burden -h"
        if harness_name == "zathras"
        else f"{path}/bin/{harness_name} help"
    )
    verify_cmd = provisioning.get("verify_command", default_verify_cmd)
    zathras_help_command = False
    if harness_name == "zathras":
        try:
            verify_args = shlex.split(verify_cmd)
        except ValueError:
            verify_args = []
        if (
            len(verify_args) == 2
            and Path(verify_args[0]).name == "burden"
            and verify_args[-1] in {"-h", "--usage"}
        ):
            zathras_help_command = True
            # Normalize the older organization setting while it is updated.
            if verify_args[-1] == "--usage":
                verify_args[-1] = "-h"
                verify_cmd = shlex.join(verify_args)

    result = await _ssh.run(host, verify_cmd)
    help_output = f"{result.stdout or ''}\n{result.stderr or ''}"
    zathras_help_succeeded = (
        zathras_help_command
        and result.exit_code == 1
        and re.search(r"\busage\b", help_output, re.IGNORECASE) is not None
    )
    harness_verified = result.exit_code == 0 or zathras_help_succeeded
    context: dict[str, Any] | None = None
    identity_ready: bool | None = None

    # The context gateway bootstraps Crucible from the controller's installed
    # tree.  Keep this harness-specific detail in the provisioning result, not
    # in the generic agent prompt or a static local catalog.
    if harness_name == "crucible":
        bootstrap = provisioning.get("context_bootstrap", "AGENTS.md")
        bootstrap_path = f"{path.rstrip('/')}/{bootstrap.lstrip('/')}"
        quoted_path = shlex.quote(bootstrap_path)
        context_probe = (
            f"if [ -r {quoted_path} ]; then "
            f"printf 'available=1\\nbytes='; wc -c < {quoted_path}; "
            "else printf 'available=0\\n'; exit 1; fi"
        )
        context_result = await _ssh.run(host, context_probe, timeout=30)
        # Controller context documents are served by the skill gateway; do not
        # advertise a host path that callers might turn into a context ref.
        context = {
            "ready": context_result.exit_code == 0,
            "bytes": 0,
        }
        if context_result.stdout:
            match = re.search(r"bytes=(\d+)", context_result.stdout)
            if match:
                context["bytes"] = int(match.group(1))
        if context_result.exit_code != 0:
            context["error"] = (
                context_result.stderr[:300]
                if context_result.stderr
                else "bootstrap document is not readable"
            )

        # Run-file validation requires a non-empty run email, which comes
        # from the controller's crucible identity; a fresh host has none
        # and the failure otherwise appears only much later as a schema
        # error far from the cause. Surface it read-only at verification
        # time (#1233). The services themselves are run-dynamic (crucible
        # starts valkey/opensearch/cdm with the run), so they are not
        # probed here — the skill doc covers the preflight instead.
        identity_probe = _crucible_identity_probe_command()
        try:
            identity_result = await _ssh.run(host, identity_probe, timeout=15)
        except Exception:
            logger.warning(
                "Read-only Crucible identity probe failed for %s",
                host,
                exc_info=True,
            )
        else:
            if identity_result.exit_code == 0:
                probe_lines = (identity_result.stdout or "").strip().splitlines()
                if probe_lines and probe_lines[-1] in {"identity=0", "identity=1"}:
                    identity_ready = probe_lines[-1] == "identity=1"

    containers: list[dict] | None = None
    container_inventory_error: str | None = None
    if harness_name == "crucible" and not _container_image_install(provisioning):
        # #1356: a bind mount captures the directory inode at container
        # start. When the installer replaces the install tree (rm + clone),
        # running crucible-* containers keep the emptied old inode: every
        # path check inside the container fails while the same paths look
        # healthy from the host. Verification is read-only — it reports the
        # divergence and never restarts anything (remediation belongs to the
        # mutating install path). An inventory that cannot be established
        # fails verification: passing with an unverified container set is
        # the fail-open disease this check exists to cure. Container-image
        # installs have no host install tree, so the bind-mount check does
        # not apply to them.
        try:
            containers = await _inspect_crucible_containers(host, path)
        except ContainerInspectionError as exc:
            container_inventory_error = str(exc)
            containers = None

    context_ready = context is None or context["ready"]
    # A stopped container cannot be probed and is reported without failing
    # verification; an uninspectable one fails closed because its state is
    # unknown.
    failing_containers = [
        c
        for c in (containers or [])
        if c.get("state") not in ("healthy", "stopped", "not_mounted")
    ]
    stale_containers = [
        c for c in failing_containers if c.get("state") == "stale_bind_mount"
    ]
    uninspectable_containers = [
        c for c in failing_containers if c.get("state") == "uninspectable"
    ]
    verified = (
        harness_verified
        and context_ready
        and not failing_containers
        and container_inventory_error is None
    )
    # A changed remote host key (lab reimage) surfaces here as a failed
    # verification; annotate the stderr with the refresh recipe so the
    # operator guidance reaches the agent and the comment verbatim.
    error_output = annotate_host_key_error(result.stderr or "")
    message = (
        f"{harness_name} verified"
        if verified
        else (
            f"{harness_name} executable verified but controller context is not ready"
            if harness_verified and context is not None and not context_ready
            else f"Verification failed: {error_output[:200]}"
        )
    )
    if harness_name == "crucible" and container_inventory_error is not None:
        message += (
            f" (warning: the crucible container inventory could not be "
            f"verified — {container_inventory_error})"
        )
    if harness_name == "crucible" and stale_containers:
        names = ", ".join(c["name"] for c in stale_containers[:5])
        message += (
            f" (warning: stale bind mount detected in container(s) {names} — "
            "the container sees an empty or missing install tree while the "
            "host-side path is present; the container predates the current "
            "install and must be restarted. ensure_harness_installed "
            "restarts stale containers on its mutating path; it is the "
            "sanctioned remediation for this state)"
        )
    if harness_name == "crucible" and uninspectable_containers:
        names = ", ".join(c["name"] for c in uninspectable_containers[:5])
        message += (
            f" (warning: container(s) {names} could not be inspected — "
            "podman exec failed, so the bind-mount state is unknown)"
        )
    if harness_name == "crucible" and verified:
        if identity_ready is False:
            message += (
                " (warning: /root/.crucible/identity is missing CRUCIBLE_EMAIL — "
                "run-file validation will fail until it is set)"
            )
        elif identity_ready is None:
            message += (
                " (warning: the read-only Crucible identity probe did not "
                "complete successfully, so CRUCIBLE_EMAIL could not be checked)"
            )
    return {
        "host": host,
        "harness": harness_name,
        "verified": verified,
        "harness_verified": harness_verified,
        "context_ready": context_ready,
        "identity_ready": identity_ready if harness_name == "crucible" else None,
        "install_path": path,
        "output": result.stdout[:500] if result.stdout else "",
        "error": error_output[:500] if error_output else "",
        "context": context,
        "containers": containers,
        "message": message,
    }


_MAX_CONTAINER_INSPECT = 16

# Marker subtrees used by the bind-mount staleness probe. A container is
# healthy when the mounted root is a non-empty directory AND at least one
# marker exists — multiple markers avoid single-subtree false negatives
# when an install layout shifts.
_CRUCIBLE_BIND_MOUNT_MARKERS = (
    "subprojects/core/toolbox/python",
    "subprojects",
)

# `podman ps` states in which the container is not running, so an exec
# probe cannot be issued against it. A paused container is deliberately
# NOT here: it keeps its mount namespace (and any stale bind mount) and
# will resume, so it is probed — and fails closed as uninspectable when
# exec is frozen — rather than waved through as stopped.
_CONTAINER_STOPPED_STATES = frozenset({"created", "exited", "dead"})


class ContainerInspectionError(Exception):
    """The crucible container inventory could not be established."""


async def _list_crucible_containers(host: str) -> list[dict]:
    """Crucible containers from `podman ps -a`, fail-closed.

    Returns one ``{"id", "name", "ps_state"}`` entry per crucible-*
    container (running or stopped — a stopped container that predates a
    reinstall carries the same stale bind mount and must at least be
    reported). The immutable container ID is captured so later restarts
    target the inspected instance, not whatever currently owns the name.
    Raises ContainerInspectionError when podman cannot be queried or the
    container count exceeds the inspection cap: an unverifiable inventory
    must fail verification, not pass it with an incomplete container set.
    """
    listing = await _ssh.run(
        host,
        "podman ps -a --format '{{.ID}}\t{{.Names}}\t{{.State}}'",
        timeout=30,
    )
    if listing.exit_code != 0:
        raise ContainerInspectionError(
            f"podman ps failed (exit {listing.exit_code}): "
            f"{(listing.stderr or '').strip()[:200]}"
        )
    entries: list[dict] = []
    for line in (listing.stdout or "").splitlines():
        line = line.strip()
        parts = line.split("\t")
        if len(parts) >= 3:
            cid, name, state = parts[0], parts[1], parts[2]
        elif len(parts) == 2:
            cid, name, state = "", parts[0], parts[1]
        else:
            cid, name, state = "", parts[0] or "", "unknown"
        if not name.startswith("crucible-"):
            continue
        entries.append({"id": cid, "name": name, "ps_state": state or "unknown"})
    if len(entries) > _MAX_CONTAINER_INSPECT:
        raise ContainerInspectionError(
            f"{len(entries)} crucible containers exceed the inspection cap of "
            f"{_MAX_CONTAINER_INSPECT}; the inventory cannot be verified"
        )
    return entries


def _mounts_touch_install(mounts: object, install_path: str) -> bool:
    """Whether any bind mount relates a container to the install tree.

    Related means the mount destination is the install path, is inside
    it, or contains it — any of which means the container's view of the
    install tree comes from that bind mount and can go stale when the
    tree's inode is replaced.
    """
    if not isinstance(mounts, list):
        return False
    for mount in mounts:
        if not isinstance(mount, dict):
            continue
        destination = str(mount.get("Destination") or "").rstrip("/")
        if not destination:
            continue
        if (
            destination == install_path
            or destination.startswith(f"{install_path}/")
            or install_path.startswith(f"{destination}/")
        ):
            return True
    return False


async def _inspect_crucible_containers(
    host: str,
    install_path: str,
    containers: list[dict] | None = None,
) -> list[dict]:
    """Read-only in-container check of crucible service containers.

    Returns one entry per crucible-* container with its state:
    ``healthy`` (the container bind-mounts the install tree and the
    in-container tree is present and non-empty), ``stale_bind_mount``
    (host-side path exists but the container sees an empty or missing
    tree — the bind mount predates a reinstall), ``not_mounted`` (the
    container does not bind-mount anything related to the install tree —
    e.g. a benchmark-run container — and is neither failed nor
    restarted), ``stopped`` (not running; an exec probe is impossible
    and the state is untestable until it starts), or
    ``uninspectable`` (podman exec or mount inspection itself failed —
    the container may be dying — which must not be diagnosed as a stale
    mount). Raises ContainerInspectionError when the inventory itself
    cannot be established — never a silently truncated or empty
    container set.
    """
    if containers is None:
        containers = await _list_crucible_containers(host)
    results: list[dict] = []
    marker_tests = " || ".join(
        f'test -d "$1"/{marker}' for marker in _CRUCIBLE_BIND_MOUNT_MARKERS
    )
    for container in containers:
        name = container["name"]
        # Prefer the immutable ID: between inspection and restart the name
        # could be recycled onto a different (healthy) container.
        handle = container.get("id") or name
        quoted_handle = shlex.quote(handle)
        if container.get("ps_state") in _CONTAINER_STOPPED_STATES:
            results.append({"id": handle, "name": name, "state": "stopped"})
            continue
        # Only containers that actually bind-mount the install tree (or a
        # parent of it) can hold a stale mount. Probing a container that
        # never mounted the tree would classify it stale by construction —
        # and restarting it could kill an in-flight benchmark run.
        mount_result = await _ssh.run(
            host,
            f"podman inspect {quoted_handle} --format '{{{{json .Mounts}}}}'",
            timeout=30,
        )
        if mount_result.exit_code != 0:
            results.append({"id": handle, "name": name, "state": "uninspectable"})
            continue
        try:
            mounts = json.loads(mount_result.stdout or "[]")
        except ValueError:
            results.append({"id": handle, "name": name, "state": "uninspectable"})
            continue
        if not _mounts_touch_install(mounts, install_path):
            results.append({"id": handle, "name": name, "state": "not_mounted"})
            continue
        # The stale-bind-mount signature: the bind-mounted root stays a
        # directory, but its contents belong to the replaced inode — the
        # incident (PERF-DBE37C84) showed `ls` inside the container
        # returning empty while the host path was fully populated. The
        # install path travels as "$1" so spaces and quotes in it cannot
        # break out of the quoted sh -c script.
        probe = (
            f"podman exec {quoted_handle} sh -c "
            f'\'test -d "$1" && test -n "$(ls -A "$1")" '
            f"&& ( {marker_tests} )' _ "
            f"{shlex.quote(install_path)} 2>/dev/null"
        )
        check = await _ssh.run(host, probe, timeout=30)
        if check.exit_code == 0:
            state = "healthy"
        else:
            # A non-zero exit may mean the probe failed (stale mount) or
            # that exec itself is broken (container exiting, no shell). A
            # trivial exec succeeding rules the latter out; otherwise the
            # container is uninspectable, not stale — restarting on a false
            # positive is exactly the needless churn this avoids.
            sanity = await _ssh.run(
                host, f"podman exec {quoted_handle} true", timeout=30
            )
            state = "stale_bind_mount" if sanity.exit_code == 0 else "uninspectable"
        results.append({"id": handle, "name": name, "state": state})
    return results


async def _restart_crucible_containers(
    host: str,
    install_path: str,
    containers: list[dict] | None = None,
) -> dict:
    """Restart stale crucible containers after an install (mutating).

    An install that replaces the install tree (rm + clone) invalidates the
    bind mounts of containers that captured the old directory inode.
    Only containers whose probe reports ``stale_bind_mount`` are restarted
    — a container that still sees a healthy tree (e.g. a benchmark-run
    container that does not mount the install tree) is left running, so an
    in-flight run is never killed by a reinstall. Called only from the
    mutating install paths (_ensure_harness_one / install_harness), never
    from verification. Returns ``{"restarted": [names], "errors":
    {name: reason}}``; per-container restart failures are reported, not
    silently logged.
    """
    if containers is None:
        containers = await _inspect_crucible_containers(host, install_path)
    restarted: list[str] = []
    errors: dict[str, str] = {}
    for container in containers:
        if container.get("state") != "stale_bind_mount":
            if container.get("state") == "uninspectable":
                errors[container["name"]] = "container could not be inspected"
            continue
        # Restart by immutable ID when available: between inspection and
        # restart the name could be recycled onto a different container.
        handle = container.get("id") or container["name"]
        result = await _ssh.run(
            host,
            f"podman restart {shlex.quote(handle)}",
            timeout=120,
        )
        if result.exit_code == 0:
            restarted.append(container["name"])
        else:
            errors[container["name"]] = (
                f"podman restart failed (exit {result.exit_code}): "
                f"{(result.stderr or '').strip()[:200]}"
            )
    return {"restarted": restarted, "errors": errors}


def _crucible_identity_probe_command(
    identity_path: str = "/root/.crucible/identity",
) -> str:
    """Build a read-only shell probe for a non-empty Crucible email value.

    Kept as a thin alias so existing imports keep working; the command lives
    in :mod:`providers.crucible_identity` so the benchmark execution preflight
    and provisioning verification share one implementation.
    """
    return crucible_identity_probe_command(identity_path)


async def _check_existing_install_one(
    host: str,
    harness_name: str,
    provisioning: dict,
    install_path: str = "",
) -> dict:
    """Check for existing harness installation on a single host."""
    if provisioning.get("skip_install") or provisioning.get("install_method") == "none":
        verify_cmd = provisioning.get("verify_command", "podman --version")
        result = await _ssh.run(host, verify_cmd, timeout=15)
        return {
            "host": host,
            "harness": harness_name,
            "installed": result.exit_code == 0,
            "install_path": "(container-based, no install path)",
            "output": result.stdout.strip() if result.stdout else "",
            "message": (
                f"Runtime available: {result.stdout.strip()}"
                if result.exit_code == 0
                else "Runtime not found"
            ),
        }

    path = install_path or provisioning.get(
        "install_target_path", f"/opt/{harness_name}"
    )
    verify_cmd = provisioning.get("verify_command", f"{path}/bin/{harness_name} help")

    result = await _ssh.run(host, f"{verify_cmd} > /dev/null 2>&1")
    if result.exit_code == 0:
        version_result = await _ssh.run(
            host, f"cd {path} && git log --oneline -1 2>/dev/null"
        )
        return {
            "host": host,
            "harness": harness_name,
            "installed": True,
            "install_path": path,
            "version": version_result.stdout.strip()
            if version_result.exit_code == 0
            else "unknown",
            "message": f"{harness_name} is already installed at {path}",
        }
    return {
        "host": host,
        "harness": harness_name,
        "installed": False,
        "install_path": path,
        "exit_code": result.exit_code,
        "stderr": result.stderr[:500] if result.stderr else "",
        "message": (
            f"No {harness_name} installation found at {path} "
            f"(exit_code={result.exit_code})"
        ),
    }


async def _update_install_one(
    host: str,
    harness_name: str,
    provisioning: dict,
    install_path: str = "",
) -> dict:
    """Update harness on a single host."""
    path = install_path or provisioning.get(
        "install_target_path", f"/opt/{harness_name}"
    )
    update_cmd = provisioning.get("update_command", f"cd {path} && git pull")

    logger.info(f"[provision] Running {harness_name} update on {host}")
    result = await _ssh.run(host, update_cmd, timeout=600)
    return {
        "host": host,
        "harness": harness_name,
        "status": "success" if result.exit_code == 0 else "failed",
        "exit_code": result.exit_code,
        "output": result.stdout or "",
        "error": result.stderr or "",
        "message": "Update completed"
        if result.exit_code == 0
        else f"Update failed (exit {result.exit_code})",
    }


async def _install_k3s_one(host: str) -> dict:
    """Install K3s on a single host."""
    logger.info(f"[provision] Installing K3s on {host}")

    selinux_result = await _ssh.run(host, "getenforce 2>/dev/null")
    if selinux_result.exit_code == 0 and selinux_result.stdout.strip() == "Enforcing":
        logger.info(f"[provision] Setting SELinux to permissive on {host}")
        await _ssh.run(host, "setenforce 0")

    result = await _ssh.run(
        host,
        "curl -sfL https://get.k3s.io | sh -",
        timeout=300,
    )
    if result.exit_code != 0:
        return {
            "host": host,
            "status": "failed",
            "message": f"K3s install failed: {result.stderr or ''}",
        }

    for _attempt in range(12):
        check = await _ssh.run(host, "k3s kubectl cluster-info 2>/dev/null")
        if check.exit_code == 0:
            break
        await _ssh.run(host, "sleep 5")
    else:
        return {
            "host": host,
            "status": "failed",
            "message": "K3s API server did not become ready within 60s",
        }

    await _ssh.run(
        host,
        "k3s kubectl wait --for=condition=ready pod -l k8s-app=kube-dns "
        "-n kube-system --timeout=120s",
        timeout=150,
    )

    await _ssh.run(
        host,
        "mkdir -p /root/.kube && ln -sf /etc/rancher/k3s/k3s.yaml /root/.kube/config",
    )

    kubectl_check = await _ssh.run(host, "test -x /usr/local/bin/kubectl")
    if kubectl_check.exit_code != 0:
        await _ssh.run(host, "ln -sf /usr/local/bin/k3s /usr/local/bin/kubectl")

    self_ssh_ok = False
    keygen = await _ssh.run(
        host,
        "test -f /root/.ssh/id_rsa || "
        'ssh-keygen -t rsa -b 4096 -f /root/.ssh/id_rsa -C "k3s-self-ssh" -N ""',
    )
    if keygen.exit_code == 0:
        await _ssh.run(
            host,
            "cat /root/.ssh/id_rsa.pub >> /root/.ssh/authorized_keys && "
            "chmod 600 /root/.ssh/authorized_keys && "
            "sort -u /root/.ssh/authorized_keys -o /root/.ssh/authorized_keys",
        )
        verify = await _ssh.run(
            host,
            "ssh -o StrictHostKeyChecking=accept-new "
            "-o BatchMode=yes localhost hostname",
            timeout=15,
        )
        self_ssh_ok = verify.exit_code == 0

    node_result = await _ssh.run(host, "kubectl get nodes -o wide --no-headers")
    version_result = await _ssh.run(host, "k3s --version 2>/dev/null | head -1")

    return {
        "host": host,
        "status": "success",
        "k3s_version": version_result.stdout.strip()
        if version_result.exit_code == 0
        else "unknown",
        "node_info": node_result.stdout.strip() if node_result.exit_code == 0 else "",
        "kubeconfig_path": "/root/.kube/config",
        "self_ssh": self_ssh_ok,
        "message": "K3s installed and cluster ready",
    }


def _container_image_install(provisioning: dict) -> bool:
    """Whether the harness install is container-image based.

    Container-image installs never replace a host-side install tree, so
    the bind-mount staleness probe does not apply to them (their
    containers do not bind-mount an install path; probing would classify
    everything stale and force needless restarts on every install).
    """
    return provisioning.get("install_method") == "container_image"


def _attach_restart_outcome(
    result: dict, restarted: list[str], restart_errors: dict[str, str]
) -> None:
    """Record the container-restart outcome on a tool result.

    Per-container restart failures are surfaced on the result instead of
    being logged away, so "restarted N" can never overstate success.
    """
    if restarted:
        result.setdefault("restarted_containers", []).extend(restarted)
    if restart_errors:
        result.setdefault("restart_errors", {}).update(restart_errors)


async def _ensure_harness_one(
    host: str,
    harness_name: str,
    private_config: dict,
    provisioning: dict,
    constraints: dict,
    branch: str = "",
    install_path: str = "",
) -> dict:
    """Check → install → verify for a single host."""
    existing = await _check_existing_install_one(
        host, harness_name, provisioning, install_path
    )
    if existing.get("installed"):
        verify_result = await _verify_harness_install_one(
            host, harness_name, provisioning, install_path
        )
        if not verify_result.get("verified"):
            # B1: a stale bind mount is remediable, and remediation is a
            # mutation — so it lives here on the mutating ensure path, not
            # in read-only verification. Restart the stale containers once
            # and re-verify; without this the "skip" policy is a dead end
            # (every verification reports stale forever while the prompt
            # forbids retrying install_harness).
            stale = [
                c
                for c in verify_result.get("containers") or []
                if c.get("state") == "stale_bind_mount"
            ]
            if stale and not _container_image_install(provisioning):
                install_path_resolved = install_path or provisioning.get(
                    "install_target_path", f"/opt/{harness_name}"
                )
                try:
                    outcome = await _restart_crucible_containers(
                        host, install_path_resolved, verify_result["containers"]
                    )
                    restarted = outcome["restarted"]
                    restart_errors = outcome["errors"]
                    verify_result = await _verify_harness_install_one(
                        host, harness_name, provisioning, install_path
                    )
                    _attach_restart_outcome(verify_result, restarted, restart_errors)
                except ContainerInspectionError as exc:
                    # An inventory failure must not turn a working install
                    # into a tool exception; record it and keep the
                    # (unverified) result for the caller to report.
                    verify_result["restart_error"] = str(exc)
            if not verify_result.get("verified"):
                verify_result["status"] = "installed_verify_failed"
                return verify_result
        verification_warning = verify_result.get("message", "").partition(
            " (warning: "
        )[2]
        message = f"{harness_name} already installed and verified on {host}"
        if verification_warning:
            message += f" (warning: {verification_warning}"
        verify_result.update(
            {
                "status": "already_installed",
                "version": existing.get("version", "unknown"),
                "message": message,
            }
        )
        return verify_result

    install_result = await _install_harness_one(
        host, harness_name, private_config, provisioning, constraints, branch
    )
    if install_result.get("status") not in ("success", "ready"):
        # A failed install never replaced the tree: there is nothing to
        # remediate, and inspecting/restarting containers now would only
        # add risk (a misdiagnosis could kill an in-flight run).
        return install_result

    # #1356: the install replaced the install-tree inode; any container
    # started before it holds a bind mount to the emptied old directory.
    # Restarting is a side effect, so it lives here — on the mutating
    # install path — and never in read-only verification. Container-image
    # installs never replace a host tree, so there is nothing to restart.
    restarted: list[str] = []
    restart_errors: dict[str, str] = {}
    if harness_name == "crucible" and not _container_image_install(provisioning):
        install_path_resolved = install_path or provisioning.get(
            "install_target_path", f"/opt/{harness_name}"
        )
        try:
            outcome = await _restart_crucible_containers(host, install_path_resolved)
            restarted = outcome["restarted"]
            restart_errors = outcome["errors"]
        except ContainerInspectionError as exc:
            # One host's podman hiccup must not discard the install result
            # for this (or, in install_harness, every other) host.
            restart_errors = {"inventory": str(exc)}

    verify_result = await _verify_harness_install_one(
        host, harness_name, provisioning, install_path
    )
    if restarted or restart_errors:
        _attach_restart_outcome(verify_result, restarted, restart_errors)
    if not verify_result.get("verified"):
        verify_result["status"] = "install_succeeded_verify_failed"
        return verify_result

    verify_result["status"] = "success"
    if restarted:
        verify_result["message"] += (
            f" (restarted {len(restarted)} stale container(s) after reinstall)"
        )
    return verify_result


# ---------------------------------------------------------------------------
# MCP Tools — batched
# ---------------------------------------------------------------------------


@mcp.tool()
@_resolve_host_references
async def check_platform_contract(
    hosts: list[str], harness_name: str, user: str = "root"
) -> str:
    """Check if hosts meet the platform requirements (OS, repos, packages) for a benchmark harness. Call this before attempting installation to verify compatibility. Returns detected OS, missing repos, and missing packages per host. OS or repo mismatches are hard failures; missing packages are warnings (they can be installed)."""
    await _ensure_init()
    private_config = await _skill_provider.get_all_private_config(harness_name)
    results = await _gather_for_hosts(
        hosts, lambda h, *a: validate_platform_contract(_ssh, h, *a), private_config
    )
    return json.dumps(_summarize(results))


@mcp.tool()
async def get_capability_catalog() -> str:
    """Return the closed requirement vocabulary and this harness's capabilities."""
    ticket = _ticket or await fetch_ticket()
    default_harness = getattr(_skill_provider, "default_harness", DEFAULT_HARNESS)
    if not isinstance(default_harness, str) or not default_harness.strip():
        default_harness = DEFAULT_HARNESS
    harness = selected_harness_from_ticket(ticket, default_harness=default_harness)
    return json.dumps(
        {
            "requirement_classes": sorted(REQUIREMENT_CLASSES),
            "tools": capability_catalog(harness=harness),
        },
        indent=2,
    )


@mcp.tool()
@_resolve_host_references
async def check_host_prerequisites(hosts: list[str], user: str = "root") -> str:
    """Check if hosts have the required software installed (podman, git, jq, curl). Returns the status of each prerequisite per host."""
    await _ensure_init()
    results = await _gather_for_hosts(hosts, _check_host_prerequisites_one)
    return json.dumps(_summarize(results))


@mcp.tool()
@_resolve_host_references
async def install_packages(targets: list[dict], user: str = "root") -> str:
    """Install required packages on multiple hosts via the system package manager. Each target is {"host": "...", "packages": ["pkg1", "pkg2"]}."""
    await _ensure_init()

    async def install(host: str, packages: list[str]) -> dict:
        # Query state before gating: a read-only role only blocks a mutation
        # that is actually needed, mirroring ensure_prerequisites (#1583) --
        # an already-present package must not raise a policy question.
        present, missing, evidence = await _query_packages_with_evidence(host, packages)
        reason = _install_restriction(host, mutation_required=bool(missing))
        if reason:
            return {
                **package_policy.skipped(host, reason),
                "already_present": present,
                "missing_packages": missing,
                "newly_installed": [],
                "detection_evidence": [
                    item for item in evidence if item["exit_code"] != 0
                ],
            }
        return await _install_packages_one(host, packages)

    coros = [install(t["host"], t["packages"]) for t in targets]
    raw = await asyncio.gather(*coros, return_exceptions=True)
    results: dict[str, dict] = {}
    for target, result in zip(targets, raw):
        host = target["host"]
        if isinstance(result, Exception):
            results[host] = {"status": "error", "message": str(result)}
        else:
            results[host] = result
    return json.dumps(_summarize(results))


@mcp.tool()
@_resolve_host_references
async def ensure_prerequisites(
    hosts: list[str],
    extra_packages: list[str] | None = None,
    controller_host: str = "",
    user: str = "root",
) -> str:
    """Discover prerequisites on all hosts and install missing packages where permitted.

    Protected hosts report missing packages and request guidance. Remotehosts
    endpoints require nmap-ncat. Only the controller requires harness commands.

    Args:
        hosts: List of host IPs to process
        extra_packages: Additional packages to install on all hosts
            beyond the endpoint-specific base host packages
        controller_host: The controller IP — harness prereqs are only
            installed here. If omitted, the controller is resolved from
            the ticket's assigned controller role.
    """
    await _ensure_init()
    custom_fields = _call_fields()
    directives = custom_fields.get("directives", {})
    endpoint_type = (
        directives.get("endpoint_type", "remotehosts")
        if isinstance(directives, dict)
        else "remotehosts"
    )
    if endpoint_type not in {"remotehosts", "kube"}:
        return json.dumps({"error": "endpoint_type must be 'remotehosts' or 'kube'."})
    extras = extra_packages or []
    # Normalize before exact comparison — whitespace-padded controller
    # addresses would otherwise target a bogus host.
    controller = _effective_controller_host(controller_host)
    targets = [h for h in hosts if str(h).strip()]
    if controller and controller not in targets:
        # #1402: harness prerequisites live in controller scope
        # (prompts/crucible.md) — omitting the controller from `hosts`
        # must not silently install them on nobody. Inject it. Base host
        # packages and extras are checked on every listed host.
        targets = [controller] + targets

    async def _run_one(host: str) -> dict:
        is_controller = host == controller
        return await _ensure_prerequisites_one(
            host, is_controller, extras, endpoint_type
        )

    results = await _gather_for_hosts(targets, _run_one)
    return json.dumps(_summarize(results))


@mcp.tool()
@_resolve_host_references
async def install_harness(
    hosts: list[str],
    harness_name: str,
    user: str = "root",
    branch: str = "",
    controller_host: str = "",
) -> str:
    """Install the benchmark harness on multiple hosts. Uses private skill config to determine the install method. Validates and deploys required secrets from the install_contract before running the installer."""
    await _ensure_init()
    private_config = await _skill_provider.get_all_private_config(harness_name)
    provisioning = private_config.get("provisioning", {})
    constraints = private_config.get("constraints", {})
    install_path = provisioning.get("install_target_path", f"/opt/{harness_name}")
    filtered, skipped = _filter_controller_only(
        hosts, _effective_controller_host(controller_host), provisioning, harness_name
    )
    filtered = _filter_installable(filtered, skipped)
    results = await _gather_for_hosts(
        filtered,
        _install_harness_one,
        harness_name,
        private_config,
        provisioning,
        constraints,
        branch,
    )

    # #1356: a reinstall replaces the install-tree inode; containers
    # started before it hold stale bind mounts. Restarting is a mutating
    # side effect and belongs on this mutating path only. Per host: an
    # inventory failure is recorded on that host's result — one host's
    # podman hiccup must not abort the batch and discard every other
    # host's install result.
    if harness_name == "crucible" and not _container_image_install(provisioning):
        for host, result in list(results.items()):
            if not isinstance(result, dict) or result.get("status") not in (
                "success",
                "ready",
            ):
                continue
            path = result.get("install_path") or provisioning.get(
                "install_target_path", f"/opt/{harness_name}"
            )
            try:
                outcome = await _restart_crucible_containers(host, path)
            except ContainerInspectionError as exc:
                _attach_restart_outcome(result, [], {"inventory": str(exc)})
                continue
            _attach_restart_outcome(result, outcome["restarted"], outcome["errors"])
            if outcome["restarted"]:
                result["message"] = (
                    f"{result.get('message', '')} "
                    f"(restarted {len(outcome['restarted'])} stale "
                    "container(s) after reinstall)"
                ).strip()
    results.update(skipped)
    await _record_harness_install_provenance(results, harness_name, install_path)
    return json.dumps(_summarize(results))


@mcp.tool()
@_resolve_host_references
async def verify_harness_install(
    hosts: list[str],
    harness_name: str,
    user: str = "root",
    install_path: str = "",
    controller_host: str = "",
) -> str:
    """Verify that the benchmark harness is correctly installed and functional on multiple hosts."""
    await _ensure_init()
    private_config = await _skill_provider.get_all_private_config(harness_name)
    provisioning = private_config.get("provisioning", {})
    filtered, skipped = _filter_controller_only(
        hosts, _effective_controller_host(controller_host), provisioning, harness_name
    )
    results = await _gather_for_hosts(
        filtered,
        _verify_harness_install_one,
        harness_name,
        provisioning,
        install_path,
    )
    results.update(skipped)
    return json.dumps(_summarize(results))


@mcp.tool()
@_resolve_host_references
async def check_crucible_coordination_ports(
    hosts: list[str],
    controller_host: str = "",
    ports: list[int] | None = None,
) -> str:
    """Check SUT → controller reachability for Crucible coordination ports."""
    await _ensure_init()
    controller = str(controller_host or "").strip()
    if not controller:
        return json.dumps(
            {
                "status": "error",
                "reason": "controller_host_required",
                "message": "controller_host is required.",
            }
        )
    if not re.fullmatch(r"[A-Za-z0-9_.:-]+", controller):
        return json.dumps(
            {
                "status": "error",
                "reason": "invalid_controller_host",
                "message": "controller_host is not a valid hostname or IP.",
            }
        )
    port_list = ports or [6379, 9200, 8000, 8001]
    clean_ports = sorted({int(port) for port in port_list if 0 < int(port) < 65536})
    results: dict[str, dict[str, Any]] = {}
    for sut in hosts:
        checks = []
        for port in clean_ports:
            target = f"</dev/tcp/{controller}/{port}"
            command = (
                f"timeout 3 bash -c {shlex.quote(target)} >/dev/null 2>&1; echo $?"
            )
            result = await _ssh.run(sut, command, timeout=10, mutating=False)
            try:
                connect_code = int((result.stdout or "").strip().splitlines()[-1])
            except (ValueError, IndexError):
                connect_code = None
            # 0 = listener open; 1 = refused (firewall allowed, service idle);
            # 124 = timeout / blocked path.
            state = (
                "open"
                if connect_code == 0
                else "closed"
                if connect_code == 1
                else "blocked"
                if connect_code == 124
                else "error"
            )
            checks.append(
                {
                    "port": port,
                    "state": state,
                    "reachable": state in {"open", "closed"},
                    "connect_code": connect_code,
                    "exit_code": result.exit_code,
                }
            )
        results[str(sut)] = {
            "ok": bool(checks) and all(item["reachable"] for item in checks),
            "checks": checks,
        }
    return json.dumps(
        {
            "controller": controller,
            "ports": clean_ports,
            "results": results,
            "ok": bool(results) and all(item["ok"] for item in results.values()),
        },
        sort_keys=True,
    )


@mcp.tool()
@_resolve_host_references
async def check_existing_install(
    hosts: list[str],
    harness_name: str,
    install_path: str = "",
    user: str = "root",
    controller_host: str = "",
) -> str:
    """Check if the benchmark harness is already installed on multiple hosts. Returns whether an installation exists and its version info per host."""
    await _ensure_init()
    private_config = await _skill_provider.get_all_private_config(harness_name)
    provisioning = private_config.get("provisioning", {})
    filtered, skipped = _filter_controller_only(
        hosts, _effective_controller_host(controller_host), provisioning, harness_name
    )
    results = await _gather_for_hosts(
        filtered,
        _check_existing_install_one,
        harness_name,
        provisioning,
        install_path,
    )
    results.update(skipped)
    return json.dumps(_summarize(results))


@mcp.tool()
@_resolve_host_references
async def update_install(
    hosts: list[str],
    harness_name: str,
    install_path: str = "",
    user: str = "root",
    controller_host: str = "",
) -> str:
    """Update an existing benchmark harness installation on multiple hosts."""
    await _ensure_init()
    private_config = await _skill_provider.get_all_private_config(harness_name)
    provisioning = private_config.get("provisioning", {})
    filtered, skipped = _filter_controller_only(
        hosts, _effective_controller_host(controller_host), provisioning, harness_name
    )
    filtered = _filter_installable(filtered, skipped)
    results = await _gather_for_hosts(
        filtered,
        _update_install_one,
        harness_name,
        provisioning,
        install_path,
    )
    results.update(skipped)
    return json.dumps(_summarize(results))


@mcp.tool()
@_resolve_host_references
async def uninstall_harness(
    hosts: list[str],
    harness_name: str,
    user: str = "root",
    controller_host: str = "",
) -> str:
    """Remove an existing benchmark harness installation from multiple hosts. Must be called BEFORE install_harness when reinstalling."""
    await _ensure_init()
    private_config = await _skill_provider.get_all_private_config(harness_name)
    provisioning = private_config.get("provisioning", {})
    filtered, skipped = _filter_controller_only(
        hosts, _effective_controller_host(controller_host), provisioning, harness_name
    )
    filtered = _filter_installable(filtered, skipped)
    results = await _gather_for_hosts(
        filtered,
        lambda h, *a: cleanup_harness(_ssh, h, *a),
        harness_name,
        provisioning.get("install_target_path"),
        provisioning.get("pre_uninstall_commands"),
    )
    results.update(skipped)
    return json.dumps(_summarize(results))


@mcp.tool()
@_resolve_host_references
async def install_k3s(hosts: list[str], user: str = "root") -> str:
    """Install K3s (lightweight Kubernetes) on multiple hosts. K3s provides a single-node Kubernetes cluster that crucible uses for kube endpoints."""
    await _ensure_init()
    skipped: dict[str, dict] = {}
    results = await _gather_for_hosts(
        _filter_installable(hosts, skipped), _install_k3s_one
    )
    results.update(skipped)
    return json.dumps(_summarize(results))


@mcp.tool()
async def list_skill_docs(harness: str) -> str:
    """List available skill documents for a topic. Use 'general' for host-tuning, connectivity, and network-perf guides. Use a harness name (e.g. 'crucible') for harness-specific docs."""
    category_root = (
        harness.strip().strip("/").removeprefix("skills/").split("/", 1)[0].lower()
    )
    if category_root == "crucible":
        return json.dumps(
            {
                "found": False,
                "message": "Use get_skill_context(subject='harness/crucible', operation='bootstrap').",
            }
        )
    skill_dir = _SKILLS_DIR / harness
    if not skill_dir.is_dir():
        return json.dumps(
            {"found": False, "message": f"No skill directory for '{harness}'"}
        )
    files = [f.name for f in sorted(skill_dir.iterdir()) if f.suffix == ".md"]
    return json.dumps({"found": True, "harness": harness, "files": files})


@mcp.tool()
async def read_skills(docs: list[dict]) -> str:
    """Read one or more skill documents in one call. Each entry in docs must be a dict with 'harness' and 'filename' (e.g. [{'harness': 'general', 'filename': 'host-tuning.md'}]). Always read 'host-tuning.md' in the 'general' harness before applying any host tuning — it defines the required tool ordering, BBR+fq dependency, and irqbalance strategy."""
    allowed = []
    rejected = []
    for doc in docs:
        harness = doc.get("harness") or doc.get("category", "")
        if isinstance(harness, str) and harness.strip().lower() == "crucible":
            rejected.append(
                {
                    "found": False,
                    "harness": harness,
                    "filename": doc.get("filename") or doc.get("name", ""),
                    "message": (
                        "Use get_skill_context(subject='harness/crucible', "
                        "operation='bootstrap')."
                    ),
                }
            )
        else:
            allowed.append(doc)
    return json.dumps(rejected + read_skill_documents(_SKILLS_DIR, allowed))


@mcp.tool()
@_resolve_host_references
async def disable_firewall(host: str, user: str = "root") -> str:
    """Flush all iptables/ip6tables rules and set default policies to ACCEPT on a host. Use this on dedicated benchmark hosts before running connectivity checks or benchmarks — fresh lab hosts often block benchmark ports (30002/30003 for uperf, etc.) by default. Do NOT call this on shared or production hosts."""
    await _ensure_init()
    results = []
    errors = []
    for cmd, label in [
        ("iptables -F", "iptables flush rules"),
        ("iptables -X", "iptables delete chains"),
        ("iptables -P INPUT ACCEPT", "iptables INPUT accept"),
        ("iptables -P FORWARD ACCEPT", "iptables FORWARD accept"),
        ("iptables -P OUTPUT ACCEPT", "iptables OUTPUT accept"),
        ("ip6tables -F 2>/dev/null", "ip6tables flush rules"),
        ("ip6tables -X 2>/dev/null", "ip6tables delete chains"),
        ("ip6tables -P INPUT ACCEPT 2>/dev/null", "ip6tables INPUT accept"),
        ("ip6tables -P FORWARD ACCEPT 2>/dev/null", "ip6tables FORWARD accept"),
        ("ip6tables -P OUTPUT ACCEPT 2>/dev/null", "ip6tables OUTPUT accept"),
        (
            "systemctl stop firewalld 2>/dev/null; systemctl mask firewalld 2>/dev/null; true",
            "firewalld stop+mask",
        ),
    ]:
        r = await _ssh.run(host, cmd + " 2>&1")
        if r.exit_code == 0:
            results.append(label)
        else:
            errors.append(f"{label}: {r.stdout.strip()}")

    r_verify = await _ssh.run(host, "iptables -L INPUT -n | head -5")
    return json.dumps(
        {
            "host": host,
            "status": "error" if errors else "ok",
            "applied": results,
            "errors": errors,
            "iptables_input": r_verify.stdout.strip(),
        }
    )


@mcp.tool()
@_resolve_host_references
async def open_firewall_port(
    host: str,
    ports: list[int],
    protocol: str = "tcp",
    user: str = "root",
) -> str:
    """Open specific TCP/UDP ports in iptables on a host without flushing all rules. Use this when the host firewall should stay active but benchmark ports need to be explicitly allowed. For dedicated benchmark hosts with no firewall requirements, disable_firewall is simpler."""
    await _ensure_init()
    protos = ["tcp", "udp"] if protocol == "both" else [protocol]
    applied = []
    errors = []
    for port in ports:
        for proto in protos:
            cmd = (
                f"iptables -C INPUT -p {proto} --dport {port} -j ACCEPT 2>/dev/null"
                f" || iptables -I INPUT -p {proto} --dport {port} -j ACCEPT"
            )
            r = await _ssh.run(host, cmd + " 2>&1")
            if r.exit_code == 0:
                applied.append(f"{proto}/{port}")
            else:
                errors.append(f"{proto}/{port}: {r.stdout.strip()}")

    return json.dumps(
        {
            "host": host,
            "status": "error" if errors else "ok",
            "opened": applied,
            "errors": errors,
        }
    )


async def _tune_nic_one(
    host: str,
    interface: str,
    channels: int | None = None,
    ring_rx: int | None = None,
    ring_tx: int | None = None,
    offloads: dict | None = None,
    coalesce: dict | None = None,
) -> dict:
    applied = []
    errors = []
    quoted = shlex.quote(interface)

    if channels is not None and (
        isinstance(channels, bool) or not isinstance(channels, int) or channels <= 0
    ):
        errors.append(f"channels must be a positive integer, got {channels!r}")
        channels = None

    if channels is not None:
        # Read current channel count
        r = await _ssh.run(host, f"ethtool -l {quoted} 2>&1", mutating=False)
        channel_info = parse_ethtool_channels(r.stdout)
        before_channels: int | None = channel_info.get("combined", {}).get("current")
        if before_channels is None:
            rx_channels = channel_info.get("rx", {}).get("current")
            tx_channels = channel_info.get("tx", {}).get("current")
            if rx_channels is not None and tx_channels is not None:
                before_channels = rx_channels + tx_channels

        if channels != before_channels:
            r2 = await _ssh.run(
                host, f"ethtool -L {quoted} combined {int(channels)} 2>&1"
            )
            if r2.exit_code == 0:
                applied.append(f"channels: {before_channels} → {channels}")
            else:
                errors.append(f"ethtool -L failed: {r2.stdout.strip()}")
        else:
            applied.append(f"channels: already {channels}")

    coalesce_before = None
    coalesce_after = None
    if coalesce:
        parts: list[str] = []
        for key, value in coalesce.items():
            key = normalize_coalesce_key(key)
            if key not in _COALESCE_ARGS:
                errors.append(f"ethtool -C unsupported key: {key}")
                continue
            try:
                parts.extend([_COALESCE_ARGS[key], _coalesce_argument(key, value)])
            except ValueError as exc:
                errors.append(str(exc))
        if not errors:
            rb = await _ssh.run(host, f"ethtool -c {quoted} 2>&1", mutating=False)
            if rb.exit_code != 0:
                errors.append(f"ethtool -c read-back failed: {rb.stdout.strip()}")
            else:
                coalesce_before = parse_ethtool_coalesce(rb.stdout)
                rc = await _ssh.run(
                    host, f"ethtool -C {quoted} {shlex.join(parts)} 2>&1"
                )
                if rc.exit_code == 0:
                    applied.append(f"coalesce: {' '.join(parts)}")
                    ra = await _ssh.run(
                        host, f"ethtool -c {quoted} 2>&1", mutating=False
                    )
                    if ra.exit_code == 0:
                        coalesce_after = parse_ethtool_coalesce(ra.stdout)
                    else:
                        errors.append(
                            f"ethtool -c after-state read failed: {ra.stdout.strip()}"
                        )
                else:
                    errors.append(f"ethtool -C failed: {rc.stdout.strip()}")

    # Ring buffers
    if ring_rx is not None or ring_tx is not None:
        parts = []
        for name, value in (("rx", ring_rx), ("tx", ring_tx)):
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int):
                errors.append(f"ring {name} must be an integer, got {value!r}")
            elif value < 0:
                errors.append(f"ring {name} must be non-negative, got {value}")
            else:
                parts.extend([name, str(value)])
        if parts and not errors:
            r3 = await _ssh.run(host, f"ethtool -G {quoted} {shlex.join(parts)} 2>&1")
            if r3.exit_code == 0:
                applied.append(f"ring buffers: {' '.join(parts)}")
            else:
                errors.append(f"ethtool -G failed: {r3.stdout.strip()}")

    # Offloads (skip if an earlier stage already failed, like coalesce/ring)
    if not errors:
        for flag, value in (offloads or {}).items():
            r4 = await _ssh.run(
                host,
                f"ethtool -K {quoted} {shlex.quote(str(flag))} "
                f"{shlex.quote(str(value))} 2>&1",
            )
            if r4.exit_code == 0:
                applied.append(f"offload {flag}={value}")
            else:
                errors.append(f"ethtool -K {flag}={value} failed: {r4.stdout.strip()}")

    result = {
        "host": host,
        "interface": interface,
        "status": "error" if errors else "ok",
        "applied": applied,
        "errors": errors,
    }
    if coalesce_before is not None:
        result["coalesce_before"] = coalesce_before
        result["coalesce_after"] = coalesce_after
    return result


@mcp.tool()
@_resolve_host_references
async def tune_nic(
    host: str,
    interface: str,
    channels: int | None = None,
    ring_rx: int | None = None,
    ring_tx: int | None = None,
    offloads: dict | None = None,
    coalesce: dict | None = None,
    user: str = "root",
    ssh_key_path: str = "",
) -> str:
    """Apply ethtool NIC settings on a host for benchmark preparation. Sets queue/channel count and optionally ring buffer sizes, offloads, and interrupt coalescing. MUST be called before pin_irq — changing channel count alters which IRQ numbers the NIC has. Returns before/after state for each setting.

    Omit `channels` to leave the queue count unchanged. Set it explicitly from
    the ticket; never rely on a default that could shrink a live NIC.

    `coalesce` is passed to `ethtool -C` using snake_case keys: adaptive_rx,
    adaptive_tx, rx_usecs, rx_frames, tx_usecs, tx_frames, rx_usecs_irq,
    rx_frames_irq, tx_usecs_irq, tx_frames_irq, cqe_mode_rx, cqe_mode_tx, etc.
    Only supplied keys are touched. Driver rejections are returned verbatim in
    `errors`; fields the driver reports as `n/a` are listed under
    `coalesce_after.not_applicable` rather than treated as failures."""
    await _ensure_init()
    return json.dumps(
        await _tune_nic_one(
            host, interface, channels, ring_rx, ring_tx, offloads, coalesce
        )
    )


async def _possible_cpu_set(host: str) -> set[int]:
    try:
        return await _read_irq_cpu_set(host, "possible")
    except ValueError:
        return set()


async def _possible_cpu_count(
    host: str, possible: set[int] | None = None
) -> int | None:
    """Return the bitmap width for callers reporting host CPU capacity."""
    if possible is None:
        possible = await _possible_cpu_set(host)
    if possible:
        return max(possible) + 1
    r = await _ssh.run(host, "nproc --all 2>/dev/null", mutating=False)
    try:
        return int(r.stdout.strip())
    except ValueError:
        return None


async def _tx_queues(host: str, interface: str) -> list[int]:
    rq = await _ssh.run(
        host,
        f"ls /sys/class/net/{shlex.quote(interface)}/queues/ 2>/dev/null",
        mutating=False,
    )
    if rq.exit_code:
        return []
    return sorted(
        int(match.group(1))
        for name in rq.stdout.split()
        if (match := re.match(r"tx-(\d+)$", name))
    )


async def _read_xps(
    host: str, interface: str, possible: set[int]
) -> tuple[list[dict], int, int, int]:
    """Read XPS masks, including parse counts and command status."""
    quoted = shlex.quote(interface)
    r = await _ssh.run(
        host,
        f"for d in /sys/class/net/{quoted}/queues/tx-*; do "
        '[ -e "$d" ] || continue; '
        'n=${d##*tx-}; case "$n" in ""|*[!0-9]*) continue ;; esac; '
        'mask=$(cat "$d"/xps_cpus) || exit 1; '
        'printf \'{"queue":%s,"cpus":"%s"}\\n\' "$n" "$mask"; done',
        mutating=False,
    )
    queues = []
    malformed_lines = 0
    nonempty_lines = 0
    for line in r.stdout.splitlines():
        if not line.strip():
            malformed_lines += 1
            continue
        nonempty_lines += 1
        try:
            item = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            malformed_lines += 1
            continue
        if not isinstance(item, dict):
            malformed_lines += 1
            continue
        queue = item.get("queue")
        raw_mask = item.get("cpus")
        if type(queue) is not int or queue < 0 or not isinstance(raw_mask, str):
            malformed_lines += 1
            continue
        mask = raw_mask.strip()
        if not re.fullmatch(r"[0-9a-fA-F]{1,8}(?:,[0-9a-fA-F]{8})*", mask):
            malformed_lines += 1
            continue
        cpus = decode_cpu_mask(mask)
        if set(cpus) - possible:
            malformed_lines += 1
            continue
        queues.append(
            {
                "queue": queue,
                "mask": mask,
                "cpus": cpus,
            }
        )
    queues.sort(key=lambda item: item["queue"])
    return queues, malformed_lines, nonempty_lines, r.exit_code


@mcp.tool()
@_resolve_host_references
async def configure_xps(
    host: str,
    interface: str,
    mapping: list[dict] | None = None,
    workload_cpus: list[int] | None = None,
    user: str = "root",
    ssh_key_path: str = "",
) -> str:
    """Set TX packet steering (XPS) so each tx queue is steered by chosen CPUs.

    Writes /sys/class/net/<iface>/queues/tx-N/xps_cpus, which is not an ethtool
    knob — the CPU-to-bitmap math depends on the host's configured CPU count and
    is done server-side, then read back and decoded. Call after tune_nic
    (queues must exist) and before any traffic.

    `mapping` is required and is a list of `{"queue": N, "cpus": [int, ...]}`.
    Queues not listed are cleared (mask "0"), so pass the complete mapping;
    pass `mapping=[]` to clear all steering. An invalid request never writes
    (it is rejected before the first sysfs write). Every CPU must belong to
    the host's possible CPU set.
    Masks that target CPUs outside the device's NUMA node are warned about, and
    when `workload_cpus` is supplied, a mapping where no queue mask covers any
    workload CPU (XPS configured but inert) is warned about.

    Returns every queue's decoded CPU list and raw mask. A channel change
    (`ethtool -L`) recreates the tx queues and wipes these masks — re-apply and
    re-verify after any channel change or reboot."""
    await _ensure_init()
    return json.dumps(await _configure_xps_one(host, interface, mapping, workload_cpus))


async def _configure_xps_one(
    host: str,
    interface: str,
    mapping: list[dict] | None = None,
    workload_cpus: list[int] | None = None,
) -> dict:
    errors: list[str] = []
    warnings: list[str] = []
    malformed_lines = 0
    if not interface:
        return {
            "host": host,
            "status": "error",
            "errors": ["interface is required"],
            "warnings": warnings,
            "queues": [],
            "malformed_lines": malformed_lines,
        }
    if mapping is None:
        return {
            "host": host,
            "interface": interface,
            "status": "error",
            "errors": ["mapping is required; pass [] to clear all XPS masks"],
            "warnings": warnings,
            "queues": [],
            "malformed_lines": malformed_lines,
        }

    possible = await _possible_cpu_set(host)
    if not possible:
        errors.append("could not determine host possible CPU set")

    entries: list[tuple[int, str, list[int]]] = []
    for item in mapping:
        if not isinstance(item, dict):
            errors.append(f"mapping entry must be an object, got {item!r}")
            continue
        queue = item.get("queue")
        cpus = item.get("cpus") or []
        if type(queue) is not int or queue < 0:
            errors.append(f"mapping entry has invalid queue: {queue!r}")
            continue
        if not isinstance(cpus, (list, tuple)) or any(
            type(cpu) is not int for cpu in cpus
        ):
            errors.append(f"queue {queue} cpus must be a list of ints")
            continue
        if possible:
            try:
                mask = encode_cpu_mask(sorted(set(cpus)), possible)
            except ValueError as exc:
                errors.append(f"queue {queue}: {exc}")
                continue
        else:
            mask = ""
        entries.append((queue, mask, sorted(set(cpus))))

    tx_queues = await _tx_queues(host, interface)
    if not tx_queues:
        errors.append(f"no tx queues found for {interface}")
        return {
            "host": host,
            "interface": interface,
            "status": "error",
            "errors": errors,
            "warnings": warnings,
            "queues": [],
            "malformed_lines": malformed_lines,
        }
    for queue, _mask, _cpus in entries:
        if queue not in tx_queues:
            errors.append(
                f"queue {queue} does not exist (device exposes tx queues "
                f"{tx_queues[0]}-{tx_queues[-1]})"
            )

    node_r = await _ssh.run(
        host,
        f"cat /sys/class/net/{shlex.quote(interface)}/device/numa_node 2>/dev/null",
        mutating=False,
    )
    node_text = node_r.stdout.strip()
    device_node: int | None = int(node_text) if node_text.isdigit() else None
    node_cpus: set[int] | None = None
    if device_node is not None and device_node >= 0:
        rn = await _ssh.run(
            host,
            f"cat /sys/devices/system/node/node{device_node}/cpulist 2>/dev/null",
            mutating=False,
        )
        if rn.stdout.strip():
            try:
                node_cpus = set(_parse_cpu_range(rn.stdout))
            except ValueError:
                node_cpus = None
    if node_cpus is not None:
        for queue, _mask, cpus in entries:
            outside = sorted(cpu for cpu in cpus if cpu not in node_cpus)
            if outside:
                warnings.append(
                    f"queue {queue} targets CPU(s) {outside} outside device "
                    f"NUMA node {device_node}"
                )

    # Fail closed: never clear or partially write masks when the request did
    # not validate. Omission is destructive ("unlisted queues are cleared").
    if errors:
        return {
            "host": host,
            "interface": interface,
            "possible_cpus": max(possible) + 1 if possible else None,
            "device_numa_node": device_node,
            "status": "error",
            "errors": errors,
            "warnings": warnings,
            "queues": [],
            "malformed_lines": malformed_lines,
        }

    mask_by_queue = {queue: mask for queue, mask, _cpus in entries}
    quoted = shlex.quote(interface)
    for queue in tx_queues:
        mask = mask_by_queue.get(queue, "0")
        rw = await _ssh.run(
            host,
            f"printf '%s' {shlex.quote(mask)} > "
            f"/sys/class/net/{quoted}/queues/tx-{queue}/xps_cpus 2>&1",
        )
        if rw.exit_code != 0:
            errors.append(f"xps write failed for queue {queue}: {rw.stdout.strip()}")

    readback, malformed_lines, nonempty_lines, read_rc = await _read_xps(
        host, interface, possible
    )
    if read_rc:
        errors.append(f"XPS queue mask read failed (exit status {read_rc})")
    elif nonempty_lines and not readback:
        errors.append(
            "xps readback contained no parseable queue entries "
            f"({malformed_lines} malformed line(s))"
        )
    elif malformed_lines:
        warnings.append(f"{malformed_lines} malformed xps readback line(s) skipped")
    by_queue = {item["queue"]: item for item in readback}
    for queue, _mask, cpus in entries:
        actual = by_queue.get(queue)
        if actual is None:
            errors.append(f"queue {queue} missing from xps readback")
        elif actual["cpus"] != cpus:
            errors.append(
                f"queue {queue} readback {actual['cpus']} != requested {cpus}"
            )

    if workload_cpus:
        covered: set[int] = set()
        for item in readback:
            covered.update(item["cpus"])
        if not (covered & set(workload_cpus)):
            warnings.append(
                "configured but inert: no xps mask contains a workload CPU "
                f"({sorted(set(workload_cpus))})"
            )

    return {
        "host": host,
        "interface": interface,
        "possible_cpus": max(possible) + 1 if possible else None,
        "device_numa_node": device_node,
        "queues": readback,
        "malformed_lines": malformed_lines,
        "status": "error" if errors else "ok",
        "errors": errors,
        "warnings": warnings,
    }


@mcp.tool()
@_resolve_host_references
async def get_nic_state(
    host: str,
    interface: str,
    user: str = "root",
    ssh_key_path: str = "",
) -> str:
    """Record the live NIC baseline in one read-only call.

    Returns the current channel counts, interrupt coalescing, qdisc (including
    per-queue leaf kinds, which is what a flow actually hits on a multiqueue
    device), XPS queue->CPU masks decoded to CPU lists, MTU, driver, addresses,
    and PCI address. Use it to record state before/after tuning without asking
    the operator, and after a benchmark or reboot to detect drift."""
    await _ensure_init()
    return json.dumps(await _get_nic_state_one(host, interface))


async def _get_nic_state_one(host: str, interface: str) -> dict:
    errors: list[str] = []
    warnings: list[str] = []
    result: dict[str, Any] = {
        "host": host,
        "interface": interface,
        "status": "ok",
        "errors": errors,
    }
    quoted = shlex.quote(interface)

    r = await _ssh.run(host, f"ethtool -l {quoted} 2>&1", mutating=False)
    if r.exit_code == 0:
        result["channels"] = parse_ethtool_channels(r.stdout)
    else:
        errors.append(f"ethtool -l failed: {r.stdout.strip()}")

    r = await _ssh.run(host, f"ethtool -c {quoted} 2>&1", mutating=False)
    if r.exit_code == 0:
        result["coalescing"] = parse_ethtool_coalesce(r.stdout)
    else:
        errors.append(f"ethtool -c failed: {r.stdout.strip()}")

    r = await _ssh.run(host, f"tc qdisc show dev {quoted} 2>&1", mutating=False)
    qdisc = parse_tc_qdisc("", strict=True)
    live = None
    try:
        if r.exit_code:
            raise ValueError(f"tc qdisc show failed: {_qdisc_command_error(r)}")
        qdisc = parse_tc_qdisc(r.stdout, strict=True)
        if not qdisc["root"]:
            raise ValueError("missing root qdisc")
        if qdisc["root"] == "mq":
            live = await _tx_queue_count(host, interface)
            _check_mq_parents(qdisc, live, live)
    except ValueError as exc:
        errors.append(f"tc qdisc output could not be parsed or verified: {exc}")
    result["qdisc"] = _qdisc_result(qdisc)
    if qdisc["root"] == "mq":
        result["qdisc"]["expected_tx_queues"] = live

    possible = await _possible_cpu_set(host)
    result["possible_cpus"] = await _possible_cpu_count(host, possible)
    if not possible:
        errors.append("could not determine host possible CPU set")
    xps, malformed_lines, nonempty_lines, read_rc = await _read_xps(
        host, interface, possible
    )
    result["xps"] = xps
    result["malformed_lines"] = malformed_lines
    if read_rc:
        errors.append(f"XPS queue mask read failed (exit status {read_rc})")
    elif nonempty_lines and not xps:
        errors.append(
            "xps readback contained no parseable queue entries "
            f"({malformed_lines} malformed line(s))"
        )
    elif malformed_lines:
        warnings.append(f"{malformed_lines} malformed xps readback line(s) skipped")

    r = await _ssh.run(
        host, f"cat /sys/class/net/{quoted}/mtu 2>/dev/null", mutating=False
    )
    try:
        result["mtu"] = int(r.stdout.strip())
    except ValueError:
        result["mtu"] = None
        errors.append("could not read interface MTU")

    r = await _ssh.run(
        host,
        f"basename $(readlink -f /sys/class/net/{quoted}/device/driver) 2>/dev/null",
        mutating=False,
    )
    result["driver"] = r.stdout.strip() or None
    if result["driver"] is None:
        errors.append("could not resolve driver for interface")
    r = await _ssh.run(
        host,
        f"basename $(readlink -f /sys/class/net/{quoted}/device) 2>/dev/null",
        mutating=False,
    )
    result["pci"] = r.stdout.strip() or None
    if result["pci"] is None:
        errors.append("could not resolve PCI address for interface")

    r = await _ssh.run(
        host, f"ip -o addr show dev {quoted} 2>/dev/null", mutating=False
    )
    if r.exit_code != 0:
        errors.append(f"ip addr show failed: {r.stdout.strip()}")
    addresses = []
    for line in r.stdout.splitlines():
        fields = line.split()
        for family in ("inet", "inet6"):
            if family in fields:
                index = fields.index(family)
                if index + 1 < len(fields):
                    addresses.append({"family": family, "address": fields[index + 1]})
                break
    result["addresses"] = addresses
    result["warnings"] = warnings
    result["status"] = "error" if errors else "ok"
    result["errors"] = [_qdisc_diagnostic(error) for error in errors]
    return result


def _build_flow_rule_cmd(interface: str, rule: dict) -> str:
    """Build an ethtool -N command string from a flow rule dict.

    Supported rule keys:
      flow_type   : "ether"|"ip4"|"tcp4"|"udp4"|"sctp4"|"ip6"|"tcp6"|"udp6"|"sctp6"
                    |"ah4"|"esp4"|"ah6"|"esp6"  (required)
      queue       : int — destination queue, or -1 to drop  (required)
      src_mac / src_mac_mask  : MAC address strings (ether only)
      dst_mac / dst_mac_mask  : MAC address strings (ether or IP flows)
      ethertype / ethertype_mask: raw Ethernet protocol value/mask (ether only)
      vlan_ether_type         : VLAN tag EtherType (vlan-etype extension)
      src_ip / src_ip_mask    : IPv4/IPv6 address strings
      dst_ip / dst_ip_mask    : IPv4/IPv6 address strings
      tos / tos_mask          : int (IPv4 tos / IPv6 tclass)
      src_port / src_port_mask: int (TCP/UDP/SCTP only)
      dst_port / dst_port_mask: int (TCP/UDP/SCTP only)
    Omitting a mask uses the NIC default (exact match for most drivers).
    """
    if not isinstance(rule, dict):
        raise TypeError("rule must be a dictionary")
    allowed_keys = {
        "flow_type",
        "queue",
        "src_mac",
        "src_mac_mask",
        "dst_mac",
        "dst_mac_mask",
        "ethertype",
        "ethertype_mask",
        "vlan_ether_type",
        "src_ip",
        "src_ip_mask",
        "dst_ip",
        "dst_ip_mask",
        "tos",
        "tos_mask",
        "src_port",
        "src_port_mask",
        "dst_port",
        "dst_port_mask",
    }
    unknown_keys = set(rule) - allowed_keys
    if unknown_keys:
        raise ValueError(f"unsupported field(s): {', '.join(sorted(unknown_keys))}")

    ft = rule["flow_type"]
    flow_types = {
        "ether",
        "ip4",
        "tcp4",
        "udp4",
        "sctp4",
        "ah4",
        "esp4",
        "ip6",
        "tcp6",
        "udp6",
        "sctp6",
        "ah6",
        "esp6",
    }
    if not isinstance(ft, str) or ft not in flow_types:
        raise ValueError(f"unsupported flow_type: {ft!r}")
    queue = rule["queue"]
    if type(queue) is not int or queue < -1:
        raise ValueError("queue must be an integer greater than or equal to -1")

    parts = [f"ethtool -N {shlex.quote(interface)} flow-type {ft}"]

    def _field(key: str, arg: str, mask_key: str | None = None) -> None:
        val = rule.get(key)
        if val is None:
            return
        parts.append(f"{arg} {shlex.quote(str(val))}")
        if mask_key:
            mask = rule.get(mask_key)
            if mask is not None:
                parts.append(f"m {shlex.quote(str(mask))}")

    # Raw Ethernet uses src/dst/proto; IP flows use the extended dst-mac option.
    if ft == "ether":
        incompatible_fields = {
            "src_ip",
            "src_ip_mask",
            "dst_ip",
            "dst_ip_mask",
            "tos",
            "tos_mask",
            "src_port",
            "src_port_mask",
            "dst_port",
            "dst_port_mask",
        }
        requested_incompatible = sorted(
            key for key in incompatible_fields if rule.get(key) is not None
        )
        if requested_incompatible:
            raise ValueError(
                "unsupported field(s) for ether flow_type: "
                f"{', '.join(requested_incompatible)}"
            )
        _field("src_mac", "src", "src_mac_mask")
        _field("dst_mac", "dst", "dst_mac_mask")
        _field("ethertype", "proto", "ethertype_mask")
    else:
        if rule.get("src_mac") is not None or rule.get("src_mac_mask") is not None:
            raise ValueError("src_mac is supported only for ether flow_type")
        if rule.get("ethertype") is not None or rule.get("ethertype_mask") is not None:
            raise ValueError("ethertype is supported only for ether flow_type")
        _field("dst_mac", "dst-mac", "dst_mac_mask")
    _field("vlan_ether_type", "vlan-etype")

    # L3 fields
    _field("src_ip", "src-ip", "src_ip_mask")
    _field("dst_ip", "dst-ip", "dst_ip_mask")
    _field("tos", "tclass" if ft.endswith("6") else "tos", "tos_mask")

    # L4 fields
    _field("src_port", "src-port", "src_port_mask")
    _field("dst_port", "dst-port", "dst_port_mask")

    for value_key, mask_key in (
        ("src_mac", "src_mac_mask"),
        ("dst_mac", "dst_mac_mask"),
        ("ethertype", "ethertype_mask"),
        ("src_ip", "src_ip_mask"),
        ("dst_ip", "dst_ip_mask"),
        ("tos", "tos_mask"),
        ("src_port", "src_port_mask"),
        ("dst_port", "dst_port_mask"),
    ):
        if rule.get(mask_key) is not None and rule.get(value_key) is None:
            raise ValueError(f"{mask_key} requires {value_key}")

    parts.append(f"action {queue}")
    return " ".join(parts)


async def _read_flow_steering_rules_one(host: str, interface: str) -> dict:
    """Read the active RX ntuple rules and return parsed entries plus evidence."""
    quoted_interface = shlex.quote(interface)
    try:
        result = await _ssh.run(
            host, f"ethtool -u {quoted_interface} 2>&1", timeout=30, mutating=False
        )
    except Exception as exc:
        return {
            "host": host,
            "interface": interface,
            "status": "error",
            "errors": [f"ethtool -u command failed: {exc}"],
        }
    response = {
        "host": host,
        "interface": interface,
        "exit_code": result.exit_code,
        "stdout": result.stdout,
    }
    if result.exit_code != 0:
        return {
            **response,
            "status": "error",
            "errors": [f"ethtool -u failed: {result.stdout.strip()}"],
        }
    try:
        rules = parse_ethtool_flow_rules(result.stdout)
    except ValueError as exc:
        return {
            **response,
            "status": "error",
            "errors": [f"could not verify ethtool rule table: {exc}"],
        }
    for rule in rules:
        rule["partial"] = bool(rule.get("partial")) or not flow_rule_is_verifiable(rule)
    incomplete_rules = [rule for rule in rules if not flow_rule_is_verifiable(rule)]
    if incomplete_rules:
        ids = [rule["id"] for rule in incomplete_rules]
        return {
            **response,
            "status": "error",
            "partial": True,
            "rule_count": len(rules),
            "rules": rules,
            "errors": [
                "ethtool rule details are incomplete or unsupported for filter(s): "
                f"{ids}"
            ],
        }
    return {
        **response,
        "status": "ok",
        "partial": False,
        "rule_count": len(rules),
        "rules": rules,
    }


async def _configure_flow_steering_one(
    host: str,
    interface: str,
    rules: list[dict],
    clear_existing: bool = True,
) -> dict:
    applied: list[str] = []
    errors: list[str] = []

    commands: list[str] = []
    for i, rule in enumerate(rules):
        try:
            commands.append(_build_flow_rule_cmd(interface, rule))
        except (KeyError, TypeError, ValueError) as exc:
            errors.append(f"rule[{i}] invalid: {exc}")
    if errors:
        return {
            "host": host,
            "interface": interface,
            "status": "error",
            "applied": applied,
            "errors": errors,
            "verification": {"status": "not_checked"},
        }

    quoted_interface = shlex.quote(interface)

    # Enable ntuple filtering
    r = await _ssh.run(host, f"ethtool -K {quoted_interface} ntuple on 2>&1")
    if r.exit_code != 0:
        errors.append(f"failed to enable ntuple: {r.stdout.strip()}")
        return {
            "host": host,
            "interface": interface,
            "status": "error",
            "applied": applied,
            "errors": errors,
        }
    applied.append("ntuple-filters: enabled")

    before = await _read_flow_steering_rules_one(host, interface)
    if before["status"] != "ok":
        errors.extend(before["errors"])
        return {
            "host": host,
            "interface": interface,
            "status": "error",
            "applied": applied,
            "errors": errors,
            "verification": {"status": "not_checked", "before": before},
        }
    previous_rules = before["rules"] if not clear_existing else []

    # Clear existing rules if requested
    if clear_existing:
        rule_ids = [rule["id"] for rule in before["rules"]]
        for rid in rule_ids:
            deleted = await _ssh.run(
                host, f"ethtool -N {quoted_interface} delete {rid} 2>&1"
            )
            if deleted.exit_code != 0:
                errors.append(
                    f"failed to delete existing rule {rid}: {deleted.stdout.strip()}"
                )
        if rule_ids:
            applied.append(f"cleared {len(rule_ids)} existing rule(s)")

    # Add new rules
    rule_ids_added = []
    for i, (rule, cmd) in enumerate(zip(rules, commands)):
        r3 = await _ssh.run(host, f"{cmd} 2>&1")
        if r3.exit_code == 0:
            # Extract assigned rule ID from output
            rule_id = None
            for line in r3.stdout.splitlines():
                if "Added rule with ID" in line:
                    try:
                        rule_id = int(line.split()[-1])
                    except ValueError:
                        pass
            rule_ids_added.append(rule_id)
            applied.append(
                f"rule[{i}]: {rule.get('flow_type')} "
                f"dst-port={rule.get('dst_port', '*')} → queue {rule.get('queue')} "
                f"(id={rule_id})"
            )
        else:
            errors.append(f"rule[{i}] failed: {r3.stdout.strip()}")

    after = await _read_flow_steering_rules_one(host, interface)
    verification: dict[str, Any] = {
        "status": "error",
        "requested_rule_count": len(rules),
        "preserved_rule_count": len(previous_rules),
        "actual_rules": after.get("rules"),
    }
    if after["status"] != "ok":
        errors.extend(after["errors"])
        verification["errors"] = after["errors"]
    else:
        remaining = list(after["rules"])
        missing: list[str] = []
        for old_rule in previous_rules:
            old_index = next(
                (
                    index
                    for index, actual_rule in enumerate(remaining)
                    if same_parsed_flow_rule(actual_rule, old_rule)
                ),
                None,
            )
            if old_index is None:
                missing.append(f"pre-existing rule {old_rule['id']} was not preserved")
            else:
                remaining.pop(old_index)
        unmatched, remaining = compare_flow_rules(remaining, rules)
        missing.extend(
            f"requested rule is missing or mismatched: {rule}" for rule in unmatched
        )
        if missing:
            errors.extend(missing)
        if remaining:
            extra = [rule["id"] for rule in remaining]
            errors.append(f"unexpected RX flow-steering rule(s) remain: {extra}")
        verification.update(
            {
                "status": "verified" if not missing and not remaining else "error",
                "expected_rule_count": len(previous_rules) + len(rules),
                "actual_rule_count": len(after["rules"]),
                "missing": missing,
                "unexpected_rule_ids": [rule["id"] for rule in remaining],
            }
        )
        if len(after["rules"]) != len(previous_rules) + len(rules):
            errors.append(
                "RX rule count mismatch: expected "
                f"{len(previous_rules) + len(rules)}, observed {len(after['rules'])}"
            )
            verification["status"] = "error"

    return {
        "host": host,
        "interface": interface,
        "status": "error" if errors else "ok",
        "applied": applied,
        "errors": errors,
        "rule_ids": rule_ids_added,
        "verification": verification,
    }


async def _reset_flow_steering_one(host: str, interface: str) -> dict:
    """Remove all ntuple flow steering rules and disable ntuple filtering."""
    applied: list[str] = []
    errors: list[str] = []

    quoted_interface = shlex.quote(interface)
    readback = await _read_flow_steering_rules_one(host, interface)
    if readback["status"] != "ok":
        return {
            "host": host,
            "interface": interface,
            "status": "error",
            "applied": applied,
            "errors": readback["errors"],
            "readback": readback,
        }

    rule_ids = [rule["id"] for rule in readback["rules"]]
    deleted_count = 0
    for rid in rule_ids:
        deleted = await _ssh.run(
            host, f"ethtool -N {quoted_interface} delete {rid} 2>&1"
        )
        if deleted.exit_code != 0:
            errors.append(
                f"failed to delete existing rule {rid}: {deleted.stdout.strip()}"
            )
        else:
            deleted_count += 1
    if deleted_count:
        applied.append(f"deleted {deleted_count} of {len(rule_ids)} rule(s)")

    if errors:
        return {
            "host": host,
            "interface": interface,
            "status": "error",
            "applied": applied,
            "errors": errors,
            "readback": readback,
        }

    r2 = await _ssh.run(host, f"ethtool -K {quoted_interface} ntuple off 2>&1")
    if r2.exit_code == 0:
        applied.append("ntuple-filters: disabled")
    else:
        errors.append(f"failed to disable ntuple: {r2.stdout.strip()}")

    return {
        "host": host,
        "interface": interface,
        "status": "error" if errors else "ok",
        "applied": applied,
        "errors": errors,
        "readback": readback,
    }


@mcp.tool()
@_resolve_host_references
async def configure_flow_steering(
    host: str,
    interface: str,
    rules: list[dict],
    clear_existing: bool = True,
    user: str = "root",
    ssh_key_path: str = "",
) -> str:
    """Configure ethtool ntuple flow steering rules on a NIC to direct specific
    traffic to specific RX queues. Enables ntuple filtering, optionally clears
    existing rules, then adds the provided rules in order.

    Each rule is a dict with:
      flow_type (required): "ether"|"ip4"|"tcp4"|"udp4"|"sctp4"|"ip6"|"tcp6"|
                            "udp6"|"sctp6"|"ah4"|"esp4"|"ah6"|"esp6"
      queue     (required): int — destination RX queue, or -1 to drop
      src_mac / src_mac_mask: MAC address strings (ether only)
      dst_mac / dst_mac_mask: MAC address strings (ether or IP flows)
      ethertype / ethertype_mask: raw Ethernet protocol value/mask (ether only)
      vlan_ether_type: VLAN tag EtherType (vlan-etype extension)
      src_ip / src_ip_mask, dst_ip / dst_ip_mask: IP address strings
      tos / tos_mask: int (IPv4 TOS or IPv6 traffic class)
      src_port / src_port_mask, dst_port / dst_port_mask: int (L4 types only)
    Omitting a mask uses the NIC driver default (exact match for most drivers).

    MUST be called AFTER tune_nic (changing channel count invalidates rules)
    and BEFORE pin_irq. The tool reads the active rule table after applying
    changes and returns verification status, including missing, mismatched,
    or unexpected rules. Treat the result as incomplete if status is not
    "ok" or verification.status is not "verified". Use
    get_flow_steering_rules for a read-only inspection or reset_flow_steering
    to undo."""
    await _ensure_init()
    return json.dumps(
        await _configure_flow_steering_one(host, interface, rules, clear_existing)
    )


@mcp.tool()
@_resolve_host_references
async def get_flow_steering_rules(targets: list[FlowSteeringTarget]) -> str:
    """Read the active RX ntuple flow-steering rules from a NIC.

    Returns rule IDs plus raw Rule Type/Flow Type and Action labels and values,
    qualifier labels and value/mask strings, and the original ``ethtool -u``
    output. Partial or unsupported rule details are returned with
    ``partial=true`` and ``status="error"`` rather than discarded. Use it to
    inspect current state independently after configure_flow_steering; a
    malformed table or read failure is reported as status="error", never as
    an empty rule list. Pass
    targets=[{"host": "10.0.0.1", "interface": "ens1f0"}]; each target can
    name its own host and interface.
    """
    await _ensure_init()
    if not targets:
        return json.dumps({"status": "error", "errors": ["targets must not be empty"]})

    async def _read_target(target: FlowSteeringTarget) -> dict:
        host = target.host
        interface = target.interface
        if not host or not interface:
            return {
                "host": host,
                "interface": interface,
                "status": "error",
                "errors": ["each target requires non-empty host and interface"],
            }
        try:
            return await _read_flow_steering_rules_one(host, interface)
        except Exception as exc:
            return {
                "host": host,
                "interface": interface,
                "status": "error",
                "errors": [f"ethtool rule read failed: {exc}"],
            }

    results = await asyncio.gather(*(_read_target(target) for target in targets))
    errors = [result for result in results if result.get("status") != "ok"]
    return json.dumps(
        {
            "status": "error" if errors else "ok",
            "results": results,
            "error_count": len(errors),
        }
    )


@mcp.tool()
@_resolve_host_references
async def reset_flow_steering(
    host: str,
    interface: str,
    user: str = "root",
    ssh_key_path: str = "",
) -> str:
    """Remove all ntuple flow steering rules from the interface and disable
    ntuple filtering. Call this before re-tuning a host that may have stale
    flow rules from a previous ticket."""
    await _ensure_init()
    return json.dumps(await _reset_flow_steering_one(host, interface))


def _parse_preserve_multiqueue(value: object) -> bool:
    if value is None or isinstance(value, bool):
        return value is not False
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        if value.lower() in {"false", "0", "no", "off"}:
            return False
        if value.lower() in {"true", "1", "yes", "on"}:
            return True
    raise ValueError(f"invalid preserve_multiqueue value {value!r}")


_SUPPORTED_TCP_QDISCS = {"fq", "fq_codel", "pfifo", "pfifo_fast", "sfq", "cake"}
_KNOWN_CLASSLESS_QDISCS = _SUPPORTED_TCP_QDISCS | {"bfifo", "noqueue"}
_CLASSFUL_QDISCS = {
    "mqprio",
    "multiq",
    "taprio",
    "htb",
    "prio",
    "ets",
    "cbq",
    "hfsc",
    "drr",
    "qfq",
    "skbprio",
    "dsmark",
    "tbf",
    "netem",
    "red",
    "gred",
    "choke",
    "sfb",
    "cbs",
    "atm",
}
_PROTECTED_LEAF_QDISCS = _CLASSFUL_QDISCS | {"mq"}


class _ProtectedQueueError(ValueError):
    """Replacing this queue would flatten its qdisc hierarchy."""


class _IncompleteQdiscError(ValueError):
    """A read-only snapshot may still be settling after queue recreation."""


def _free_mq_handle(handles: list[str]) -> str:
    used = {int(handle.partition(":")[0], 16) for handle in handles}
    for candidates in (range(0x8001, 0xFFFF), range(1, 0x8001)):
        for major in candidates:
            if major not in used:
                return f"{major:x}:"
    raise ValueError("no free qdisc handle for mq root")


def _qdisc_diagnostic(message: str) -> str:
    ticket = _ticket.get("id") or os.environ.get("TICKET_ID") or "unscoped"
    return get_shared_redactor().redact_string(ticket, message)[:500]


def _qdisc_command_error(result: SSHResult) -> str:
    parts = [f"exit {result.exit_code}", result.stdout.strip(), result.stderr.strip()]
    return _qdisc_diagnostic(": ".join(part for part in parts if part))


async def _tx_queue_count(host: str, interface: str) -> int | None:
    iface = shlex.quote(interface)
    queues = await _ssh.run(
        host,
        f"set -- /sys/class/net/{iface}/queues/tx-*; "
        '[ -d "$1" ] || exit 1; i=0; while [ "$i" -lt "$#" ]; do '
        f'[ -d /sys/class/net/{iface}/queues/tx-"$i" ] || exit 1; '
        'i=$((i+1)); done; echo "$#"',
        mutating=False,
    )
    count = queues.stdout.strip()
    if not queues.exit_code and re.fullmatch(r"[1-9][0-9]*", count):
        return int(count)
    return None


def _check_mq_parents(parsed: dict, live: int | None, expected: int | None) -> None:
    # Descendants of classful queue qdiscs have a different major.
    major = int(parsed["root_handle"][:-1], 16)
    minors = set()
    for leaf in parsed["leaves"]:
        parent = leaf["parent"]
        handle = re.fullmatch(r"([0-9a-fA-F]{0,4}):([0-9a-fA-F]{1,4})", parent)
        if not handle:
            raise ValueError(f"invalid mq queue parent {parent!r}")
        if int(handle[1] or "0", 16) == major:
            minor = int(handle[2], 16)
            if minor in minors:
                raise ValueError(f"duplicate mq queue parent {parent}")
            minors.add(minor)
    observed = len(minors)
    if live is None:
        raise _IncompleteQdiscError(
            f"saw {observed} mq leaves, expected TX queue count unavailable"
        )
    expected = live if expected is None else expected
    message = (
        f"saw {observed} mq leaves, expected {expected} TX queues (live count {live})"
    )
    if observed > expected or live > expected:
        raise ValueError(message)
    if observed != expected or live != expected:
        raise _IncompleteQdiscError(message)
    if minors != set(range(1, live + 1)):
        raise ValueError(f"mq queue parents do not match TX queue minors 1..{live:x}")


def _check_mq_leaf_kinds(parsed: dict, expected: str) -> None:
    for leaf in parsed["leaves"]:
        if leaf["kind"] != expected:
            raise ValueError(
                f"parent {leaf['parent']}: expected {expected}, saw {leaf['kind']}"
            )


def _validate_tcp_qdisc(qdisc: object) -> None:
    if not isinstance(qdisc, str) or qdisc not in _SUPPORTED_TCP_QDISCS:
        raise ValueError(
            f"unsupported requested qdisc {qdisc!r}; "
            f"supported kinds: {', '.join(sorted(_SUPPORTED_TCP_QDISCS))}"
        )


def _qdisc_replace_targets(
    parsed: dict, preserve_multiqueue: bool, interface: str
) -> list[str]:
    if not parsed["root"]:
        if preserve_multiqueue and any(
            leaf["kind"] in _PROTECTED_LEAF_QDISCS for leaf in parsed["leaves"]
        ):
            raise _ProtectedQueueError(
                "protected leaf in snapshot without a root qdisc"
            )
        raise _IncompleteQdiscError(
            f"could not identify the root qdisc. Inspect with `tc qdisc show dev {shlex.quote(interface)}`."
        )
    if not preserve_multiqueue:
        return ["root"]
    if parsed["root"] in _CLASSFUL_QDISCS:
        raise ValueError(
            f"protected {parsed['root']} root; replacing it requires preserve_multiqueue=False"
        )
    if parsed["root"] != "mq":
        if parsed["leaves"]:
            raise ValueError(
                f"{parsed['root']} root has child qdiscs; replacing it requires preserve_multiqueue=False"
            )
        return ["root"]

    # Validate the whole tree before changing any queue. A different major
    # identifies a subtree that replacing its queue's qdisc would destroy.
    root_major = int(parsed["root_handle"][:-1], 16)
    targets = []
    for leaf in parsed["leaves"]:
        parent = leaf["parent"]
        handle = re.fullmatch(r"([0-9a-fA-F]{0,4}):([0-9a-fA-F]{1,4})", parent)
        if not handle or not int(handle[2], 16):
            raise ValueError(f"invalid mq queue parent {parent!r}")
        if int(handle[1] or "0", 16) != root_major:
            raise _ProtectedQueueError(
                f"hierarchical mq leaves at parent {parent}; refusing to flatten"
            )
        if leaf["kind"] in _PROTECTED_LEAF_QDISCS:
            raise _ProtectedQueueError(
                f"classful {leaf['kind']} at parent {parent}; refusing to flatten"
            )
        target = f"parent {root_major:x}:{int(handle[2], 16):x}"
        if target in targets:
            raise ValueError(f"duplicate mq queue parent {parent}")
        targets.append(target)
    return targets


def _check_unknown_qdisc_classes(
    output: str, visible: set[str], unknown: set[str]
) -> None:
    # tc names each class's owning qdisc kind. An mq parent's own classes
    # are normal; a class owned by a would-be replacement is not.
    classid = r"(?:[0-9a-fA-F]{1,4}:[0-9a-fA-F]{0,4}|:[0-9a-fA-F]{1,4})"
    for line in output.splitlines():
        if not line.strip():
            continue
        match = re.fullmatch(
            rf"class\s+(\S+)\s+({classid})\s+(?:root|parent\s+{classid})(?:\s+.*)?",
            line.strip(),
        )
        if not match or match[1] not in visible:
            raise ValueError(f"unrecognized tc class output: {line}")
        if match[1] in unknown:
            raise _ProtectedQueueError(
                f"{match[1]} owns class {match[2]}; refusing to flatten"
            )


def _verify_hook_records(expected: list, observed: list) -> None:
    if observed != expected:
        raise ValueError(f"expected hooks {expected}, saw {observed}")


def _check_qdisc_hooks(result: dict, snapshot: dict) -> None:
    result["hooks"] = snapshot["hooks"]
    result["hook_records"] = snapshot["hook_records"]
    _verify_hook_records(result["before_hook_records"], snapshot["hook_records"])


_QDISC_LIST_LIMIT = 64


def _qdisc_result_leaves(parsed: dict) -> list[dict[str, str]]:
    return [
        {
            "kind": _qdisc_diagnostic(leaf["kind"]),
            "parent": _qdisc_diagnostic(leaf["parent"]),
        }
        for leaf in parsed["leaves"][:_QDISC_LIST_LIMIT]
    ]


def _qdisc_result(parsed: dict) -> dict:
    kinds = effective_qdisc_kinds(parsed)
    effective = [_qdisc_diagnostic(kind) for kind in kinds[:_QDISC_LIST_LIMIT]]
    return {
        "root": _qdisc_diagnostic(parsed["root"]) if parsed["root"] else None,
        "root_handle": _qdisc_diagnostic(parsed["root_handle"])
        if parsed["root_handle"]
        else None,
        "hooks": parsed["hooks"],
        "hook_records": parsed["hook_records"],
        "leaves": _qdisc_result_leaves(parsed),
        "leaf_count": parsed["leaf_count"],
        "effective": effective,
        "effective_count": len(kinds),
        "leaf_kinds": effective if parsed["leaf_kinds"] else [],
        "uniform_leaf": effective[0] if parsed["uniform_leaf"] else None,
    }


def _qdisc_topology(snapshot: dict) -> dict:
    topology = {"hooks": snapshot["hooks"], "hook_records": snapshot["hook_records"]}
    if snapshot["root"] == "mq":
        topology["mq_root"] = {
            k: snapshot[k] for k in ("root_handle", "leaf_count", "hooks")
        }
    return topology


def _initial_tc_qdisc_result(interface: str | None, qdisc: str | None) -> dict:
    return {
        "interface": interface,
        "qdisc": qdisc,
        "ok": False,
        "leaves": None,
        "attempted_parents": [],
        "changed_parents": [],
        "root_recreation_state": "not_attempted",
    }


async def _inspect_qdisc_targets(
    host: str,
    interface: str,
    preserve: bool,
    *,
    expected_queues: int | None = None,
    expected_handle: str | None = None,
    require_mq: bool = False,
) -> tuple[dict, list[str], int | None]:
    attempts = 3
    command = f"tc qdisc show dev {shlex.quote(interface)} 2>&1"
    while True:
        inspection = await _ssh.run(host, command, mutating=False)
        if inspection.exit_code:
            raise ValueError(f"{command}: {_qdisc_command_error(inspection)}")
        before = parse_tc_qdisc(inspection.stdout, strict=True)
        try:
            targets = _qdisc_replace_targets(before, preserve, interface)
            if expected_handle and (before["root"], before["root_handle"]) != (
                "mq",
                expected_handle,
            ):
                raise ValueError(
                    f"expected mq {expected_handle}, saw {before['root']} {before['root_handle']}"
                )
            if before["root"] == "mq":
                live = await _tx_queue_count(host, interface)
                if expected_queues is None:
                    expected_queues = live
                _check_mq_parents(before, live, expected_queues)
            elif require_mq or expected_queues is not None:
                raise ValueError(f"expected mq root, saw {before['root']}")
            # An unrecognized qdisc can expose classes without child qdiscs.
            # Probe only when preservation depends on its classless status.
            if preserve:
                visible = {before["root"], *before["leaf_kinds"]}
                unknown = visible - _KNOWN_CLASSLESS_QDISCS - {"mq"}
                if unknown:
                    classes = await _ssh.run(
                        host,
                        f"tc class show dev {shlex.quote(interface)} 2>&1",
                        mutating=False,
                    )
                    if classes.exit_code:
                        raise ValueError(
                            f"tc class show: {_qdisc_command_error(classes)}"
                        )
                    _check_unknown_qdisc_classes(classes.stdout, visible, unknown)
            return before, targets, expected_queues
        except _IncompleteQdiscError:
            attempts -= 1
            if attempts <= 0:
                raise
            await asyncio.sleep(1)


async def _apply_interface_qdisc(
    host: str,
    interface: str,
    qdisc: str,
    preserve_multiqueue: bool,
    *,
    require_mq: bool = False,
) -> dict:
    iface = shlex.quote(interface)
    show = f"tc qdisc show dev {iface} 2>&1"
    result = _initial_tc_qdisc_result(interface, qdisc)
    operation = f"tc qdisc inspection {interface}"
    try:
        before, targets, expected_queues = await _inspect_qdisc_targets(
            host,
            interface,
            preserve_multiqueue,
            require_mq=require_mq,
        )
        result["before_hooks"] = before["hooks"]
        result["before_hook_records"] = before["hook_records"]
        if targets != ["root"]:
            result["before_leaf_count"] = before["leaf_count"]
            result["before_leaves"] = _qdisc_result_leaves(before)
            # qdisc_lookup(0) returns NULL before mq_find can resolve a queue.
            # Keep mq and give it an addressable major before grafting leaves.
            if int(before["root_handle"][:-1], 16) == 0:
                handle = _free_mq_handle(before["handles"])
                operation = f"tc qdisc replace dev {iface} root handle {handle} mq"
                result["root_recreation_state"] = "unknown"
                recreated = await _ssh.run(host, f"{operation} 2>&1")
                if recreated.exit_code:
                    if 0 < recreated.exit_code < 255:
                        result["root_recreation_state"] = "failed"
                    raise ValueError(_qdisc_command_error(recreated))
                result["root_recreation_state"] = "recreated"
                result["recreated_root_handle"] = handle
                operation = f"tc qdisc inspection after recreating mq {handle}"
                before, targets, expected_queues = await _inspect_qdisc_targets(
                    host,
                    interface,
                    True,
                    expected_queues=expected_queues,
                    expected_handle=handle,
                )
                _check_qdisc_hooks(result, before)
    except Exception as exc:
        result["error"] = _qdisc_diagnostic(
            f"{operation}: {str(exc) or type(exc).__name__}"
        )
        if result["root_recreation_state"] == "unknown":
            # A transport failure can follow a successful remote mutation.
            # A snapshot aids recovery but cannot prove who changed the root.
            try:
                snapshot = await _ssh.run(host, show, timeout=10, mutating=False)
                result["root_recreation_readback"] = (
                    _qdisc_command_error(snapshot)
                    if snapshot.exit_code
                    else _qdisc_diagnostic(snapshot.stdout.strip())
                )
            except Exception as read_error:
                result["root_recreation_readback"] = _qdisc_diagnostic(
                    f"tc qdisc readback failed: {str(read_error) or type(read_error).__name__}"
                )
        return result

    errors = []
    for target in targets:
        parent = target.removeprefix("parent ")
        if target != "root":
            result["attempted_parents"].append(parent)
        try:
            replaced = await _ssh.run(
                host, f"tc qdisc replace dev {iface} {target} {shlex.quote(qdisc)} 2>&1"
            )
            if replaced.exit_code:
                raise ValueError(_qdisc_command_error(replaced))
        except Exception as exc:
            errors.append(
                f"tc qdisc replace {interface} {target}: {str(exc) or type(exc).__name__}"
            )
            break
        if target != "root":
            result["changed_parents"].append(parent)

    try:
        readback = await _ssh.run(host, show, mutating=False)
        result["output"] = _qdisc_diagnostic(readback.stdout.strip())
        if readback.exit_code:
            raise ValueError(_qdisc_command_error(readback))
        after = parse_tc_qdisc(readback.stdout, strict=True)
        result.update(_qdisc_result(after))
        _check_qdisc_hooks(result, after)
        if targets == ["root"]:
            if after["root"] != qdisc or effective_qdisc_kinds(after) != [qdisc]:
                raise ValueError(
                    f"expected root {qdisc}, saw {after['root']} with effective {result['effective']}"
                )
        else:
            if after["root"] != "mq" or after["root_handle"] != before["root_handle"]:
                raise ValueError(
                    f"expected mq {before['root_handle']}, saw {after['root']} {after['root_handle']}"
                )
            live = await _tx_queue_count(host, interface)
            expected = {leaf["parent"] for leaf in before["leaves"]}
            actual = {leaf["parent"] for leaf in after["leaves"]}
            if actual != expected:
                raise ValueError(
                    f"saw {len(actual)} mq parents, expected {expected_queues} TX queues. "
                    f"missing parents {sorted(expected - actual)}, unexpected parents {sorted(actual - expected)}"
                )
            _check_mq_parents(after, live, expected_queues)
            _check_mq_leaf_kinds(after, qdisc)
    except Exception as exc:
        errors.append(
            f"tc qdisc readback {interface}: {str(exc) or type(exc).__name__}"
        )
    if errors:
        result["error"] = _qdisc_diagnostic("; ".join(errors))
    else:
        result["ok"] = True
    return result


async def _tune_tcp_one(
    host: str,
    interface: str | None = None,
    congestion_control: str | None = None,
    qdisc: str | None = None,
    rmem_max: int | None = None,
    wmem_max: int | None = None,
    extra_sysctls: dict | None = None,
    preserve_multiqueue: object = True,
    *,
    require_mq: bool = False,
) -> dict:
    results = {}
    errors = []

    tc_result: dict = {}
    try:
        if extra_sysctls and "net.core.default_qdisc" in extra_sysctls:
            _validate_tcp_qdisc(extra_sysctls["net.core.default_qdisc"])
        if qdisc is not None:
            if isinstance(qdisc, str):
                qdisc = qdisc.strip().casefold()
            _validate_tcp_qdisc(qdisc)
            preserve = _parse_preserve_multiqueue(preserve_multiqueue)
            if interface:
                tc_result = await _apply_interface_qdisc(
                    host,
                    interface,
                    qdisc,
                    preserve,
                    require_mq=require_mq,
                )
    except ValueError as exc:
        tc_result = _initial_tc_qdisc_result(interface, qdisc)
        if isinstance(qdisc, str):
            tc_result["qdisc"] = _qdisc_diagnostic(qdisc)
        tc_result["error"] = _qdisc_diagnostic(str(exc))

    if tc_result and not tc_result["ok"]:
        return {
            "host": host,
            "status": "error",
            "sysctls": {},
            "tc_qdisc": tc_result,
            "errors": [tc_result["error"]],
        }

    sysctls: dict[str, str] = {}
    if congestion_control:
        congestion_control = congestion_control.strip().casefold()
        sysctls["net.ipv4.tcp_congestion_control"] = congestion_control
    if qdisc:
        # net.core.default_qdisc only affects newly-created interfaces;
        # set it for future interfaces AND apply tc qdisc to existing ones.
        sysctls["net.core.default_qdisc"] = qdisc
    if rmem_max is not None:
        sysctls["net.core.rmem_max"] = str(rmem_max)
        sysctls["net.core.rmem_default"] = str(rmem_max)
    if wmem_max is not None:
        sysctls["net.core.wmem_max"] = str(wmem_max)
        sysctls["net.core.wmem_default"] = str(wmem_max)
    if extra_sysctls:
        sysctls.update({str(k): str(v) for k, v in extra_sysctls.items()})

    for key, value in sysctls.items():
        quoted_key = shlex.quote(key)
        rb = await _ssh.run(host, f"sysctl -n {quoted_key} 2>&1", mutating=False)
        before = _qdisc_diagnostic(rb.stdout.strip())
        if rb.exit_code:
            errors.append(f"{key}: initial read exited {rb.exit_code}: {before}")
            results[key] = {
                "before": before,
                "requested": _qdisc_diagnostic(value),
                "ok": False,
            }
            continue
        rw = await _ssh.run(host, f"sysctl -w {shlex.quote(f'{key}={value}')} 2>&1")
        if rw.exit_code != 0:
            errors.append(f"{key}: {rw.stdout.strip()}")
            results[key] = {
                "before": before,
                "requested": _qdisc_diagnostic(value),
                "ok": False,
            }
            continue
        rv = await _ssh.run(host, f"sysctl -n {quoted_key} 2>&1", mutating=False)
        after = rv.stdout.strip()
        if rv.exit_code:
            errors.append(f"{key}: readback exited {rv.exit_code}: {after}")
        elif after != value:
            errors.append(
                f"{key}: expected {_qdisc_diagnostic(value)!r}, read back {_qdisc_diagnostic(after)!r}"
            )
        results[key] = {
            "before": before,
            "after": _qdisc_diagnostic(after),
            "ok": rv.exit_code == 0 and after == value,
        }

    return {
        "host": host,
        "status": "error" if errors else "ok",
        "sysctls": results,
        "tc_qdisc": tc_result,
        "errors": [_qdisc_diagnostic(error) for error in errors],
    }


@mcp.tool()
@_resolve_host_references
async def tune_tcp(
    host: str,
    interface: str | None = None,
    congestion_control: str | None = None,
    qdisc: str | None = None,
    rmem_max: int | None = None,
    wmem_max: int | None = None,
    extra_sysctls: dict | None = None,
    user: str = "root",
    ssh_key_path: str = "",
    preserve_multiqueue: bool = True,
) -> str:
    """Apply congestion control, qdisc and optional socket buffer sizes via sysctl.

    Every qdisc request must use fq, fq_codel, pfifo, pfifo_fast, sfq, or cake.
    Without an interface the qdisc setting only changes net.core.default_qdisc.
    With an interface, verify the live change before writing sysctls. The default
    preserve_multiqueue=True preserves an mq root by rewriting each queue leaf
    and protects known classful or graft-capable kinds and visible subtrees.
    Use False only to intentionally
    replace the whole root, discarding its queue hierarchy. Installing a classful
    root requires a future explicit mechanism. Pair BBR with fq for per-flow pacing.
    """
    await _ensure_init()
    return json.dumps(
        await _tune_tcp_one(
            host,
            interface,
            congestion_control,
            qdisc,
            rmem_max,
            wmem_max,
            extra_sysctls,
            preserve_multiqueue=preserve_multiqueue,
        )
    )


_DEVICE_NAME_RE = re.compile(r"[A-Za-z0-9_.:@-]+")


def _awk_regex_escape(value: str) -> str:
    """Escape only awk/ERE metacharacters (not ``:`` or ``/``)."""
    return re.sub(r"([.^$*+?()\[\]{}|\\])", r"\\\1", value)


def _device_path(interface: str, pci: str) -> str:
    if interface:
        if not _DEVICE_NAME_RE.fullmatch(interface) or ".." in interface:
            raise ValueError(f"invalid interface name: {interface!r}")
        return f"/sys/class/net/{interface}/device"
    if pci:
        if not _DEVICE_NAME_RE.fullmatch(pci) or ".." in pci:
            raise ValueError(f"invalid PCI address: {pci!r}")
        return f"/sys/bus/pci/devices/{pci}"
    return ""


def _parse_affinity_list(text: str) -> list[int]:
    """Parse a live smp_affinity_list value into the CPUs it permits."""
    try:
        return _parse_cpu_range(text)
    except ValueError:
        return []


def _parse_irq_affinity_json(
    text: str,
    *,
    smp_key: str = "smp",
    effective_key: str = "effective",
) -> tuple[str, str] | None:
    """Parse one affinity readback object, or None if malformed."""
    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    smp = payload.get(smp_key)
    effective = payload.get(effective_key)
    if not isinstance(effective, str):
        effective = ""
    if not isinstance(smp, str):
        return None
    return smp.strip(), effective.strip()


def _validate_name_pattern(pattern: str) -> str | None:
    """Return an error message for an invalid vector-name regex, else None."""
    if not pattern:
        return None
    try:
        re.compile(pattern)
    except re.error as exc:
        return f"Invalid name_pattern {pattern!r}: {exc}"
    return None


def _name_pattern_matches(compiled: re.Pattern[str], name: str) -> bool:
    """Match a vector name exactly, never as an implicit prefix.

    The pattern must fullmatch the whole vector name, or the whole base
    name (the part before any ``@`` suffix, e.g. mlx5's
    ``mlx5_comp0@pci:0000:21:00.0``). This prevents ``mlx5_comp[0-3]`` from
    matching ``mlx5_comp10`` … ``mlx5_comp39`` (issue #1624). Select all
    comp vectors explicitly with a pattern like ``mlx5_comp[0-9]+``.
    """
    return bool(compiled.fullmatch(name) or compiled.fullmatch(name.split("@", 1)[0]))


async def _discover_irqs(
    host: str,
    interface: str = "",
    pci: str = "",
    irqs: list[int] | None = None,
    name_pattern: str = "",
) -> tuple[list[int], str]:
    """Resolve IRQ numbers for a device. Returns (irq_numbers, resolved_pci).

    Primary method: list /sys/.../device/msi_irqs/, which has one entry per
    IRQ for any MSI/MSI-X device regardless of how the driver names its
    /proc/interrupts lines. This is required for drivers like mlx5, which
    name interrupts by PCI address (e.g. "mlx5_comp1@pci:0000:21:00.0") with
    no interface name present at all — a substring match against the
    interface name never finds them.

    Falls back to a /proc/interrupts substring match (interface name and/or
    PCI address) only if msi_irqs is unavailable (legacy INTx devices).

    When ``name_pattern`` is set the vectors are selected by their
    /proc/interrupts name (e.g. ``mlx5_comp0``) instead of by device. Matching
    is exact (whole name, or the whole base name before any ``@`` suffix), so
    ``mlx5_comp[0-3]`` selects comp0-comp3 only; use ``mlx5_comp[0-9]+`` for
    every comp vector. The name is the only identifier that is stable across
    reboots; IRQ numbers are not.
    """
    if irqs:
        return sorted({int(i) for i in irqs}), pci

    if name_pattern:
        resolved_pci, vectors = await _irq_name_table(
            host, interface=interface, pci=pci, name_pattern=name_pattern
        )
        return sorted({int(v["irq"]) for v in vectors}), resolved_pci

    try:
        device_path = _device_path(interface, pci)
    except ValueError:
        return [], pci
    resolved_pci = pci

    if device_path and not resolved_pci:
        rp = await _ssh.run(
            host,
            f"basename $(readlink -f {shlex.quote(device_path)}) 2>&1",
            mutating=False,
        )
        candidate = rp.stdout.strip()
        if candidate and "/" not in candidate:
            resolved_pci = candidate

    irq_numbers: list[int] = []
    if device_path:
        rm = await _ssh.run(
            host, f"ls {shlex.quote(device_path + '/msi_irqs/')} 2>&1", mutating=False
        )
        candidates = sorted(int(tok) for tok in rm.stdout.split() if tok.isdigit())
        if candidates:
            # msi_irqs/ lists ALL allocated MSI-X vectors, including inactive
            # ones the driver has not bound to a queue. Inactive vectors have
            # no /proc/irq/N/ entry and smp_affinity writes fail against them.
            # Filter to only vectors the kernel has created irq dirs for.
            ra = await _ssh.run(host, "ls /proc/irq/ 2>/dev/null", mutating=False)
            active = {int(tok) for tok in ra.stdout.split() if tok.isdigit()}
            irq_numbers = (
                sorted(n for n in candidates if n in active) if active else candidates
            )

    if not irq_numbers and (interface or resolved_pci):
        ri = await _ssh.run(host, "cat /proc/interrupts 2>&1", mutating=False)
        seen = set()
        for line in ri.stdout.splitlines():
            if (interface and interface in line) or (
                resolved_pci and resolved_pci in line
            ):
                try:
                    seen.add(int(line.split(":")[0].strip()))
                except ValueError:
                    pass
        irq_numbers = sorted(seen)

    return irq_numbers, resolved_pci


async def _irq_name_table(
    host: str,
    interface: str = "",
    pci: str = "",
    name_pattern: str = "",
) -> tuple[str, list[dict[str, Any]]]:
    """Read IRQ number -> name mappings from a host without dumping counters.

    ``/proc/interrupts`` has one counter per CPU on every line, so a raw read
    is huge on a 768-CPU host and truncates before the name-bearing fields.
    Filter and trim on the host with awk: keep only device lines and emit just
    ``irq<TAB>chip<TAB>name``. That keeps the payload bounded by queue count.
    """
    try:
        device_path = _device_path(interface, pci)
    except ValueError:
        return pci, []
    resolved_pci = pci
    if device_path and not resolved_pci:
        rp = await _ssh.run(
            host,
            f"basename $(readlink -f {shlex.quote(device_path)}) 2>&1",
            mutating=False,
        )
        candidate = rp.stdout.strip()
        if candidate and "/" not in candidate:
            resolved_pci = candidate

    # Scope to the device's own lines when a device was named. Applying the
    # name regex on the host would mix regex dialects and could pull in another
    # NIC's vectors; filter it in Python after the bounded device read instead.
    device_filters = []
    if resolved_pci:
        device_filters.append(_awk_regex_escape(resolved_pci))
    if interface:
        device_filters.append(_awk_interface_token(interface))
    pattern = "|".join(device_filters)
    body = (
        'irq=$1; sub(/:$/,"",irq); '
        "i=2; while (i<=NF && $i ~ /^[0-9]+$/) i++; "
        'print irq "\\t" $i "\\t" $NF; }'
    )
    if pattern:
        program = f"NR>1 {{ if ($0 !~ pat) next; {body}"
        command = (
            f"awk -v pat={shlex.quote(pattern)} {shlex.quote(program)} "
            "/proc/interrupts 2>&1"
        )
    elif name_pattern:
        # No device asked for: scan all vectors (trimmed, so still bounded by
        # IRQ count rather than CPU count) and filter with Python's regex.
        command = f"awk {shlex.quote('NR>1 { ' + body)} /proc/interrupts 2>&1"
    else:
        return resolved_pci, []
    result = await _ssh.run(host, command, mutating=False)
    vectors = parse_irq_name_lines(result.stdout)
    if resolved_pci or interface:

        def _matches_device(vector: dict[str, Any]) -> bool:
            chip = str(vector.get("chip", ""))
            name = str(vector.get("name", ""))
            if resolved_pci:
                return resolved_pci in chip or resolved_pci in name
            if not interface:
                return False
            if name == interface:
                return True
            return bool(re.fullmatch(rf"{re.escape(interface)}-TxRx-\d+", name))

        vectors = [v for v in vectors if _matches_device(v)]
    if name_pattern:
        try:
            compiled = re.compile(name_pattern)
        except re.error:
            return resolved_pci, []
        vectors = [v for v in vectors if _name_pattern_matches(compiled, v["name"])]
    return resolved_pci, vectors


async def _resolve_target_cpus(
    host: str,
    interface: str,
    pci: str,
    cpus: list[int] | None,
    numa_node: int | None,
) -> tuple[list[int], str, list[str]]:
    """Resolve the CPU list to round-robin IRQs across.

    Precedence: explicit `cpus` > explicit `numa_node` > auto-detected local
    NUMA node of the device. Returns (cpu_list, target_mode, errors).
    """
    if cpus:
        return list(cpus), "cpu_list", []

    if numa_node is not None:
        node = numa_node
        mode = f"numa_node:{node}"
    else:
        try:
            device_path = _device_path(interface, pci)
        except ValueError as exc:
            return [], "", [str(exc)]
        if not device_path:
            return [], "", ["Cannot auto-detect NUMA node without interface or pci"]
        rn = await _ssh.run(
            host, f"cat {shlex.quote(device_path + '/numa_node')} 2>&1", mutating=False
        )
        try:
            node = int(rn.stdout.strip())
        except ValueError:
            node = -1
        if node < 0:
            # -1 means "no NUMA affinity" (e.g. single-node or virtualized
            # systems) — node 0 always exists in that case.
            node = 0
        mode = f"numa_node:{node} (auto-detected local node)"

    rc = await _ssh.run(
        host,
        f"cat /sys/devices/system/node/node{int(node)}/cpulist 2>&1",
        mutating=False,
    )
    try:
        cpu_list = _parse_cpu_range(rc.stdout)
    except ValueError:
        cpu_list = []
    if not cpu_list:
        return [], mode, [f"No CPUs found for NUMA node {node}"]
    return cpu_list, mode, []


async def _set_irqbalance_service(host: str, mode: str) -> dict:
    if mode == "disable":
        command = "systemctl mask irqbalance && systemctl stop irqbalance"
        status = "masked"
    else:
        command = "systemctl unmask irqbalance && systemctl enable --now irqbalance"
        status = "started"
    result = await _ssh.run(host, f"{command} 2>&1")
    if result.exit_code:
        detail = _irqbalance_diagnostic(result.stderr or result.stdout)
        return {
            "mode": mode,
            "status": "error",
            "errors": [f"irqbalance {mode} failed: {detail}"],
        }
    return {"mode": mode, "status": status}


_FLOCK_WARNING = "flock unavailable; updating irqbalance without a lock"


def _irqbalance_diagnostic(output: str) -> str:
    # SSH and shell errors can quote the entire encoded Python invocation.
    lines = output.strip().splitlines()
    if any("Traceback (most recent call last)" in line for line in lines):
        lines = lines[-1:]
    detail = re.sub(r"[A-Za-z0-9+/=]{64,}", "[encoded data omitted]", " ".join(lines))
    return detail[:500]


def _irqbalance_command(script: str, *, lock: bool) -> str:
    encoded = base64.b64encode(script.encode()).decode()
    runner = (
        "import base64, subprocess\ntry:\n"
        f'    exec(base64.b64decode("{encoded}").decode())\n'
        "except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:\n"
        "    detail = str(exc)[:320]\n"
        "    if 'snapshot' in globals() and snapshot.exists():\n"
        f"        detail += '. IRQ ban restoration pending; {_PENDING_IRQ_RECOVERY}'\n"
        "    raise SystemExit(detail)"
    )
    command = "python3 -c " + shlex.quote(runner)
    if not lock:
        return command
    return (
        f"set -- {command}; "
        "if command -v flock >/dev/null 2>&1; then "
        "install -d -m 700 /run/agentic-perf || exit 1; "
        'flock -E 75 -w 360 /run/agentic-perf/irqbalance.lock "$@"; rc=$?; '
        'if [ "$rc" = 75 ]; then echo "Timed out waiting 360s for the irqbalance lock; '
        'check for a running host-tuning operation and retry" >&2; fi; exit "$rc"; fi; '
        f'echo {shlex.quote(_FLOCK_WARNING)} >&2; exec "$@"'
    )


def _read_effective_affinity_list(eff_path):
    """Read effective_affinity_list; spliced into the remote restore script."""
    try:
        text = eff_path.read_text().strip()
    except OSError:
        return None
    return text or None


def _validate_capture_entry(key: object, entry: object) -> dict:
    """Validate one IRQ affinity capture entry; raise ValueError on any problem.

    Spliced into the remote capture/restore scripts via inspect.getsource;
    expects ``parse_cpu_range`` (and the ``_parse_cpu_range`` alias) to be
    defined in the generated script.
    """
    if not isinstance(key, str) or re.fullmatch(r"[0-9]+", key) is None:
        raise ValueError(f"invalid IRQ key {key!r}")
    if not isinstance(entry, dict):
        raise ValueError(f"capture entry for IRQ {key} is not an object")
    irq = entry.get("irq")
    if not isinstance(irq, int) or isinstance(irq, bool) or irq != int(key):
        raise ValueError(f"capture entry for IRQ {key} has mismatched irq {irq!r}")
    for field in ("pre_smp_affinity_list", "pre_effective_affinity_list"):
        value = entry.get(field)
        if value is None:
            continue
        if not isinstance(value, str) or not value.strip():
            raise ValueError(
                f"capture entry for IRQ {key}: {field} is missing or empty"
            )
        set(_parse_cpu_range(value))  # raises ValueError on an unreadable mask
    pinned = entry.get("pinned_cpus")
    if pinned is not None:
        if not isinstance(pinned, list) or any(
            not isinstance(cpu, int) or isinstance(cpu, bool) or cpu < 0
            for cpu in pinned
        ):
            raise ValueError(
                f"capture entry for IRQ {key}: pinned_cpus must be a list of CPU numbers"
            )
    name = entry.get("name")
    if name is not None and not isinstance(name, str):
        raise ValueError(f"capture entry for IRQ {key}: name is not a string")
    captured_at = entry.get("captured_at")
    if captured_at is not None and (
        not isinstance(captured_at, int) or isinstance(captured_at, bool)
    ):
        raise ValueError(f"capture entry for IRQ {key}: captured_at is not an integer")
    return entry


def _validate_capture_data(data: object) -> dict:
    """Validate a whole capture file; return its entries dict or raise ValueError.

    Spliced into the remote capture/restore scripts via inspect.getsource.
    """
    if (
        not isinstance(data, dict)
        or type(data.get("version")) is not int
        or data.get("version") != 1
        or not isinstance(data.get("entries"), dict)
    ):
        raise ValueError("expected {'version': 1, 'entries': {irq: {...}}}")
    for key, entry in data["entries"].items():
        _validate_capture_entry(key, entry)
    return data["entries"]


_IRQBALANCE_COMMAND_LIMIT = 500
_IRQBALANCE_SNAPSHOT = "/run/agentic-perf/irqbalance-pending-irqs"
_IRQ_CAPTURE_PATH = "/run/agentic-perf/irq-affinity-capture.json"
_IRQ_CAPTURE_LOCK = "/run/agentic-perf/irq-capture.lock"
_IRQ_PROC_BASE = "/proc"

_PENDING_IRQ_RECOVERY = (
    "retry the ban_cpu apply to restore the saved IRQ bans, or use "
    "reset_irq_pinning with release_irqbalance_bans=true to release all bans"
)

_IRQBALANCE_RPC = f"""
import os, socket, struct, subprocess

def daemon_socket():
    result = subprocess.run(["pgrep", "-x", "irqbalance"], capture_output=True, text=True)
    if result.returncode == 1 and not result.stdout.strip():
        return None
    result.check_returncode()
    pids = result.stdout.split()
    if len(pids) != 1 or not pids[0].isascii() or not pids[0].isdecimal():
        raise ValueError("expected exactly one irqbalance daemon PID, got " + repr(pids))
    path = "/run/irqbalance/irqbalance" + pids[0] + ".sock"
    if not os.path.exists(path):
        raise FileNotFoundError(f"irqbalance socket {{path}} is missing; check HAVE_IRQBALANCEUI support")
    return path

def rpc(path, msg):
    # irqbalance 1.9.x reads each command with one 500-byte recvmsg.
    if len(msg) > {_IRQBALANCE_COMMAND_LIMIT}:
        raise ValueError("irqbalance socket command exceeds 500 bytes")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(10)
        sock.connect(path)
        creds = struct.pack("iii", os.getpid(), os.getuid(), os.getgid())
        if sock.sendmsg([msg], [(socket.SOL_SOCKET, socket.SCM_CREDENTIALS, creds)]) != len(msg):
            raise IOError("short write to irqbalance socket")
        with sock.makefile("rb") as response:
            return response.read().decode()
"""


def _irq_settings_message(irqs: list[str], *, restoring: bool) -> bytes:
    message = ("settings ban irqs " + " ".join(irqs)).encode()
    if len(message) > _IRQBALANCE_COMMAND_LIMIT:
        operation = "restore IRQ bans" if restoring else "pin requested IRQs"
        remedy = (
            "Reduce the set (for example, reset pins) and retry."
            if restoring
            else "Select fewer vectors or reduce the existing IRQ ban set."
        )
        raise ValueError(
            f"cannot {operation}: {len(irqs)} IRQs need {len(message)} bytes, "
            f"which exceeds 500 bytes. {remedy}"
        )
    return message


def _irqbalance_socket_command(
    irqs: list[int] | None = None, *, setup: bool = False, replace: bool = False
) -> str:
    """Read the daemon's setup, optionally merging a new set of IRQ bans.

    ``replace`` sends exactly the given set instead of merging it with the
    live bans; used to restore a captured pre-change ban set verbatim.
    """
    if replace and not irqs:
        # An empty "settings ban irqs" argument is untested on irqbalance
        # 1.9.x; refuse rather than risk the daemon.
        raise ValueError("replace requires a non-empty IRQ ban set")
    script = "from __future__ import annotations\n" + _IRQBALANCE_RPC
    script += f"_IRQBALANCE_COMMAND_LIMIT = {_IRQBALANCE_COMMAND_LIMIT}\n"
    script += inspect.getsource(_irq_settings_message)
    script += _cpu_mask_helpers()
    script += textwrap.dedent(f"""\
        import re
        from pathlib import Path
        if Path("{_IRQBALANCE_SNAPSHOT}").exists():
            raise SystemExit("IRQ ban restoration pending; {_PENDING_IRQ_RECOVERY}")
        sock = daemon_socket()
        if sock is None:
            print("IRQBALANCE_INACTIVE")
            raise SystemExit(0)
        new_irqs = {irqs!r}
        replace = {replace!r}
        setup = rpc(sock, b"setup")
        if {setup!r}:
            _effective_cpu_mask(setup, possible_cpu_set())
            print(setup)
            raise SystemExit(0)
        _, live_irqs, _ = _parse_irqbalance_setup(setup)
        existing = {{int(irq) for irq in live_irqs}}
        merged = sorted(existing if new_irqs is None else existing.union(new_irqs))
        if replace:
            merged = sorted(new_irqs)
        if new_irqs is not None:
            rpc(sock, _irq_settings_message([str(i) for i in merged], restoring=False))
        print(" ".join(str(i) for i in merged))
    """)
    return _irqbalance_command(script, lock=irqs is not None)


def _format_cpu_bitmap(mask: int) -> str:
    highest_word = max(0, (mask.bit_length() - 1) // 32)
    return ",".join(
        f"{(mask >> (32 * word)) & 0xFFFFFFFF:08x}"
        for word in range(highest_word, -1, -1)
    )


def _parse_cpu_bitmap(value: str) -> int:
    if re.fullmatch(r"(?:0[xX])?[0-9a-fA-F]+", value):
        return int(value, 16)
    if re.fullmatch(r"[0-9a-fA-F]{1,8}(?:,[0-9a-fA-F]{8})+", value):
        return int("".join(value.split(",")), 16)
    raise ValueError("invalid irqbalance CPU bitmap")


def _validate_cpu_mask(mask: int, possible: set[int]) -> None:
    possible_mask = sum(1 << cpu for cpu in possible)
    if mask & ~possible_mask:
        raise ValueError("CPU mask sets bits outside host possible CPU set")


def _parse_irqbalance_setup(
    setup: str, possible: set[int] | None = None
) -> tuple[int, set[str], int]:
    record = None
    for line in setup.splitlines():
        match = re.fullmatch(
            r"SLEEP\s+([0-9]+)"
            r"((?:\s+IRQ\s+[0-9]+(?:\s+LOAD\s+[0-9]+"
            r"\s+DIFF\s+[0-9]+\s+CLASS\s+[0-9]+)?)*)"
            r"\s+BANNED\s+([0-9A-F,]+)",
            line.strip().upper(),
        )
        if match is None:
            continue
        try:
            mask = _parse_cpu_bitmap(match[3])
        except ValueError:
            continue
        irqs = set(re.findall(r"IRQ\s+([0-9]+)", match[2]))
        current = (int(match[1]), irqs, mask)
        if record is not None and current != record:
            raise ValueError("conflicting SLEEP records in irqbalance setup")
        record = current
    if record is None:
        raise ValueError("no valid SLEEP ... BANNED record in irqbalance setup")
    if possible is not None:
        _validate_cpu_mask(record[2], possible)
    return record


def _effective_cpu_mask(setup: str, possible: set[int] | None = None) -> int:
    return _parse_irqbalance_setup(setup, possible)[2]


def _cpu_mask_helpers() -> str:
    return "\n".join(
        (
            "from pathlib import Path\nimport re",
            inspect.getsource(_parse_cpu_range),
            inspect.getsource(_parse_cpu_bitmap),
            inspect.getsource(_validate_cpu_mask),
            inspect.getsource(_parse_irqbalance_setup),
            inspect.getsource(_effective_cpu_mask),
            textwrap.dedent("""\
                def possible_cpu_set() -> set[int]:
                    possible = Path("/sys/devices/system/cpu/possible").read_text()
                    return set(parse_cpu_range(possible))
                """),
        )
    )


def _config_value(config: str, key: str) -> str | None:
    value = None
    for line in config.splitlines():
        name, sep, raw = line.partition("=")
        if name.strip() == key and sep:
            value = raw.split("#", 1)[0].strip()
            if (
                len(value) >= 2
                and value.startswith(('"', "'"))
                and value.endswith(value[0])
            ):
                value = value[1:-1]
    return value


def _banned_cpu_mask(config: str) -> int | None:
    value = _config_value(config, "IRQBALANCE_BANNED_CPUS")
    if value is None:
        return None
    return _parse_cpu_bitmap(value) if value else 0


def _mask_cpus(mask: int) -> set[int]:
    return {cpu for cpu in range(mask.bit_length()) if mask & (1 << cpu)}


def _config_cpus(config: str) -> set[int]:
    value = _config_value(config, "IRQBALANCE_BANNED_CPULIST")
    try:
        return set(_parse_cpu_range(value)) if value else set()
    except ValueError as exc:
        raise ValueError(
            "invalid IRQBALANCE_BANNED_CPULIST in /etc/sysconfig/irqbalance"
        ) from exc


def _validate_ban_cpus(cpus: set[int], possible: set[int]) -> None:
    if any(type(cpu) is not int or cpu not in possible for cpu in cpus):
        raise ValueError("irqbalance CPUs outside host possible CPU set")


def _cpu_settings_message(cpulist: str) -> bytes:
    # An absent argument crashes irqbalance 1.9.4 in strtok's caller.
    return ("settings cpus " + (cpulist.strip() or "NULL")).encode()


def _rescan_budget(interval: int) -> int:
    return min(180, max(24, 2 * interval + 5))


def _wait_for_bans(
    read_setup: Callable[[], str],
    possible: set[int],
    desired: set[int],
    removed: set[int],
    irq_bans: list[str] | None,
    budget: int,
) -> None:
    import time

    saved_irqs = set(irq_bans) if irq_bans is not None else None
    deadline = time.monotonic() + budget
    while True:
        _, live_irqs, mask = _parse_irqbalance_setup(read_setup(), possible)
        effective = _mask_cpus(mask)
        irqs_restored = saved_irqs is None or live_irqs == saved_irqs
        if (
            irqs_restored
            and desired <= effective
            and not removed.intersection(effective)
        ):
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if not irqs_restored:
                raise RuntimeError(
                    "irqbalance did not restore IRQ bans after restart: "
                    f"missing {sorted(saved_irqs - live_irqs, key=int)[:10]}, "
                    f"unexpected {sorted(live_irqs - saved_irqs, key=int)[:10]}"
                )
            raise RuntimeError(
                f"irqbalance BANNED differs after {budget} seconds; "
                f"expected bans missing {sorted(desired - effective)[:10]} "
                f"and outstanding removals {sorted(removed & effective)[:10]}. "
                "Check the daemon's SLEEP interval and HAVE_IRQBALANCEUI support."
            )
        time.sleep(min(3, remaining))


def _wait_for_irqbalance_socket(discover: Callable[[], str | None]) -> str:
    import time

    deadline = time.monotonic() + 15
    while True:
        try:
            sock = discover()
            if sock:
                return sock
            reason = "daemon is inactive"
        except (FileNotFoundError, ValueError) as exc:
            reason = str(exc)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError(
                f"irqbalance socket unavailable after 15 seconds: {reason}"
            )
        time.sleep(min(0.5, remaining))


def _irqbalance_cpu_command(cpus: list[int], *, clear: bool = False) -> str:
    """Apply CPU bans, preserving runtime IRQ bans across a partial reset or apply restart.

    Restart clears runtime IRQ bans. The socket replaces the whole set in one
    command, so an oversized restore has to fail before changing sysconfig.
    """
    # Ship the same config and protocol parsers used for verification.
    helpers = "\n".join(
        inspect.getsource(fn)
        for fn in (
            _config_value,
            _banned_cpu_mask,
            _mask_cpus,
            _config_cpus,
            _validate_ban_cpus,
            format_cpu_list,
            _format_cpu_bitmap,
            _cpu_settings_message,
            _rescan_budget,
            _wait_for_bans,
            _wait_for_irqbalance_socket,
            _irq_settings_message,
        )
    )
    script = (
        "from __future__ import annotations\nimport json, os, shutil, tempfile\n"
        f"_IRQBALANCE_COMMAND_LIMIT = {_IRQBALANCE_COMMAND_LIMIT}\n"
        + _IRQBALANCE_RPC
        + _cpu_mask_helpers()
        + helpers
    )
    script += textwrap.dedent(f"""\
        _parse_cpu_range = parse_cpu_range
        path = Path("/etc/sysconfig/irqbalance")
        try:
            config = path.read_text()
        except FileNotFoundError:
            config = ""
        requested = set({cpus!r})
        clear = {clear!r}
        snapshot = Path("{_IRQBALANCE_SNAPSHOT}")
        recovering = snapshot.exists()
        if clear and not requested:
            if path.exists():
                subprocess.run(["sed", "-E", "-i", "/^[[:space:]]*IRQBALANCE_(BANNED_(CPUS|CPULIST|INTERRUPTS)|ARGS)[[:space:]]*=/d", str(path)], check=True)
            subprocess.run(["systemctl", "unmask", "irqbalance"], check=True, timeout=45)
            subprocess.run(["systemctl", "restart", "irqbalance"], check=True, timeout=45)
            _wait_for_irqbalance_socket(daemon_socket)
            if recovering:
                snapshot.unlink()
            raise SystemExit(0)
        if recovering and clear:
            raise SystemExit("IRQ ban restoration pending; {_PENDING_IRQ_RECOVERY}")
        if recovering:
            try:
                saved_irqs = json.loads(snapshot.read_text())
                if not isinstance(saved_irqs, list) or not all(
                    isinstance(irq, str) and re.fullmatch(r"[0-9]{{1,10}}", irq) for irq in saved_irqs
                ):
                    raise ValueError("expected a list of decimal IRQ strings")
            except (OSError, ValueError) as exc:
                raise SystemExit(f"Cannot restore IRQ snapshot {{snapshot}}: {{exc}}. "
                                 "Use reset_irq_pinning with release_irqbalance_bans=true to release all bans.")
        configured = _config_cpus(config)
        possible = possible_cpu_set()
        legacy_mask = _banned_cpu_mask(config) or 0
        _validate_cpu_mask(legacy_mask, possible)
        configured.update(_mask_cpus(legacy_mask))
        _validate_ban_cpus(requested | configured, possible)
        try:
            sock = daemon_socket()
        except FileNotFoundError:
            if not recovering:
                raise
            sock = _wait_for_irqbalance_socket(daemon_socket)
        if sock:
            interval, live_irqs, mask = _parse_irqbalance_setup(rpc(sock, b"setup"), possible)
            configured.update(_mask_cpus(mask))
            budget = _rescan_budget(interval)
        desired = configured - requested if clear else configured | requested
        cpulist = format_cpu_list(desired)
        message = _cpu_settings_message(cpulist)
        overflow = len(message) > {_IRQBALANCE_COMMAND_LIMIT}
        irq_bans = None
        preserve_irqs = recovering or (sock and (overflow or clear))
        if preserve_irqs:
            if not shutil.which("flock"):
                raise RuntimeError("install flock before restarting irqbalance to preserve IRQ bans")
            irq_bans = saved_irqs if recovering else sorted(live_irqs, key=int)
            irq_message = _irq_settings_message(irq_bans, restoring=True)
            snapshot.parent.mkdir(mode=0o700, exist_ok=True)
            # Publish a complete mode-0600 snapshot before the first mutation.
            with tempfile.NamedTemporaryFile(mode="w", dir=snapshot.parent, delete=False) as pending:
                json.dump(irq_bans, pending)
            os.replace(pending.name, snapshot)
        assignment = 'IRQBALANCE_BANNED_CPULIST="' + cpulist + '"'
        if config:
            # A single sed replacement preserves unrelated sysconfig entries and
            # publishes the migrated file atomically, including on a retry.
            edits = ["-e", "$a " + assignment] if desired else []
            edits += ["-e", "/^[[:space:]]*IRQBALANCE_BANNED_CPU(LIST|S)[[:space:]]*=/d"]
            subprocess.run(["sed", "-E", "-i", *edits, str(path)], check=True)
        elif desired:
            path.write_text(assignment + "\\n")
        mechanism = None
        if sock and not overflow and not recovering:
            mechanism = "runtime_override"
            rpc(sock, message)

        if clear:
            subprocess.run(["systemctl", "unmask", "irqbalance"], check=True, timeout=45)
        if clear or preserve_irqs:
            subprocess.run(["systemctl", "restart", "irqbalance"], check=True, timeout=45)
            sock = _wait_for_irqbalance_socket(daemon_socket)
            mechanism = "config_restart"
            if preserve_irqs and irq_bans:
                try:
                    rpc(sock, irq_message)
                except OSError as exc:
                    raise RuntimeError(f"failed to restore IRQ bans after restart: {{exc}}") from exc
            interval, _, _ = _parse_irqbalance_setup(rpc(sock, b"setup"), possible)
            budget = _rescan_budget(interval)
        if sock:
            _wait_for_bans(lambda: rpc(sock, b"setup"), possible, desired,
                           requested if clear else set(), irq_bans, budget)

        if preserve_irqs:
            snapshot.unlink()
        mask = sum(1 << cpu for cpu in desired)
        print(json.dumps(dict(banned_cpus_mask=_format_cpu_bitmap(mask),
                              mechanism=mechanism, recovered_irq_snapshot=recovering, status="banned" if sock else "not_running")))
    """)
    return _irqbalance_command(script, lock=True)


_PRECHANGE_CAPTURE_COMMAND = "agentic_perf_prechange_capture=1"


def _irq_capture_command(payload: dict) -> str:
    """Build a remote one-shot that merges `payload` into the IRQ capture file.

    The capture records each vector's pre-change affinity (mode 0600,
    atomically published, serialized by a host-local flock) so a later
    reset_irq_pinning can restore exactly the selected vectors instead of
    writing default masks. Phase ``pre`` publishes the pre-change snapshot and
    the (deterministic) pin this call intends, in one atomic step — the pin
    map is folded in here so a crash between the affinity writes can never
    leave a capture without the pin. The merge keeps the oldest pre-change
    entry per IRQ, with these deliberate exceptions: the newest pinned_cpus
    always replaces the recorded one (latest pin wins); a live mask that
    differs from the captured pre-change mask is kept untouched when it equals
    the recorded pin (this call's own earlier writes) or when nothing pinned
    is recorded on either side; when the requested pin is unchanged but live
    drifted for another reason (operator change) the observed live mask is
    captured fresh — a later reset must restore what was actually live, never
    a stale mask; anything else — live drifted and the requested pin changed
    too — is refused outright, because an operator change or another pin
    intervened and the pending capture must not silently clobber it. Prints
    JSON
    ``{"phase", "total", "entries"}`` where ``entries`` echoes the merged
    entries for the payload's IRQs.
    """
    encoded = base64.b64encode(json.dumps(payload).encode()).decode()
    script = (
        textwrap.dedent("""\
        import base64, fcntl, json, os, re, tempfile
        from pathlib import Path
    """)
        + inspect.getsource(_parse_cpu_range)
        + textwrap.dedent("""
        _parse_cpu_range = parse_cpu_range
    """)
        + inspect.getsource(_validate_capture_entry)
        + "\n"
        + inspect.getsource(_validate_capture_data)
        + textwrap.dedent(f"""\
        path = Path({_IRQ_CAPTURE_PATH!r})
        if path.is_symlink():
            raise SystemExit(f"{{path}} is a symlink; refusing to touch it")
        parent = path.parent
        if parent.is_symlink():
            raise SystemExit(f"{{parent}} is a symlink; refusing to touch it")
        parent.mkdir(mode=0o700, exist_ok=True)
        try:
            lock_fd = os.open(
                {_IRQ_CAPTURE_LOCK!r}, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
            )
        except OSError as exc:
            raise SystemExit(f"cannot open IRQ capture lock {_IRQ_CAPTURE_LOCK!r}: {{exc}}")
        with os.fdopen(lock_fd, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            except FileNotFoundError:
                raw = None
            except OSError as exc:
                raise SystemExit(f"cannot read IRQ capture {{path}}: {{exc}}")
            else:
                with os.fdopen(fd, "r") as handle:
                    raw = handle.read()
            if raw is None:
                data = {{"version": 1, "entries": {{}}}}
            else:
                try:
                    data = json.loads(raw)
                except ValueError:
                    raise SystemExit(
                        f"corrupt IRQ capture file {{path}}; refusing to overwrite it"
                    )
            try:
                entries = _validate_capture_data(data)
            except ValueError as exc:
                raise SystemExit(
                    f"corrupt IRQ capture file {{path}}: {{exc}}; refusing to overwrite it"
                )
            payload = json.loads(base64.b64decode({encoded!r}).decode())
            phase = payload.get("phase")
            if phase != "pre":
                raise SystemExit("unknown capture phase")
            payload_entries = payload.get("entries")
            if not isinstance(payload_entries, dict):
                raise SystemExit("capture payload has no entries object")
            for key, item in payload_entries.items():
                try:
                    _validate_capture_entry(key, item)
                except ValueError as exc:
                    raise SystemExit(f"invalid capture entry for IRQ {{key}}: {{exc}}")
            for key, item in payload_entries.items():
                existing = entries.get(key)
                if existing is None:
                    entries[key] = dict(item)
                    continue
                cur_raw = item.get("pre_smp_affinity_list")
                pre_raw = existing.get("pre_smp_affinity_list")
                cur = set(_parse_cpu_range(cur_raw)) if cur_raw else set()
                pre = set(_parse_cpu_range(pre_raw)) if pre_raw else set()
                pin = set(existing.get("pinned_cpus") or [])
                newpin = set(item.get("pinned_cpus") or [])
                if cur == pre:
                    pass  # live matches the captured pre-change mask
                elif pin and cur == pin:
                    # Live is exactly what our previous pin wrote; retrying is
                    # safe and the first captured pre-change mask is kept.
                    pass
                elif newpin and newpin == pin:
                    # Same requested pin but live drifted for another reason
                    # (operator change): capture the observed live state fresh
                    # so a later reset restores what was actually live, never
                    # a stale mask.
                    existing["pre_smp_affinity_list"] = cur_raw
                    existing["pre_effective_affinity_list"] = item.get(
                        "pre_effective_affinity_list"
                    )
                elif newpin == pin:
                    # No pin information on either side: keep the oldest
                    # capture; never fabricate a new pre from a live mask
                    # this capture did not pin.
                    pass
                else:
                    raise SystemExit(
                        f"pending IRQ capture for IRQ {{key}} differs from the live "
                        f"state (captured pre '{{pre_raw}}' vs live '{{cur_raw}}', "
                        f"pinned {{sorted(pin) or None}} vs requested "
                        f"{{sorted(newpin) or None}}); an operator change or "
                        f"another pin intervened. Run reset_irq_pinning (or clear "
                        f"{{path}}) deliberately, then retry."
                    )
                if item.get("pinned_cpus") is not None:
                    existing["pinned_cpus"] = sorted(newpin)
                if item.get("name"):
                    existing["name"] = item["name"]
            fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".")
            with os.fdopen(fd, "w") as handle:
                json.dump(data, handle)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
            echoed = {{key: entries[key] for key in payload_entries if key in entries}}
            print(json.dumps({{"phase": phase, "total": len(entries), "entries": echoed}}))
    """)
    )
    return "python3 -c " + shlex.quote(script)


def _irq_capture_restore_command(irqs: list[int]) -> str:
    """Build a remote one-shot that restores the selected vectors from the capture.

    For each selected vector the live smp_affinity_list is compared with the
    captured pre-change mask and with the recorded pinned CPU set:
      current == pre    -> already restored; entry consumed
      current == pinned -> write the captured pre-change list back, verify the
                           readback, consume the entry
      otherwise         -> drift: reported, left untouched, entry kept
    Vectors without a capture entry are reported and left untouched. Consumed
    entries are removed from the capture (atomically); nothing else is written.
    This never touches irqbalance — no config, no daemon, no socket.

    The restore report records what is live AFTER the write: the post-write
    smp_affinity_list readback and a fresh effective_affinity_list read (the
    effective mask is read after the write, never before). If consumed entries
    cannot be removed from the capture file the restore still reports its
    result and adds ``capture_warning``; callers must surface it as a warning,
    never drop it silently.
    """
    selection = ", ".join(str(int(i)) for i in irqs)
    # getsource emits column-0 text, so splice it in after dedenting the
    # surrounding lines instead of interpolating it at an indent.
    script = (
        "import fcntl, json, os, re, tempfile\n"
        "from pathlib import Path\n"
        + inspect.getsource(_read_effective_affinity_list)
        + "\n"
        + inspect.getsource(_parse_cpu_range)
        + "\n_parse_cpu_range = parse_cpu_range\n"
        + inspect.getsource(_validate_capture_entry)
        + "\n"
        + inspect.getsource(_validate_capture_data)
        + textwrap.dedent(f"""\
        path = Path({_IRQ_CAPTURE_PATH!r})
        if path.is_symlink():
            raise SystemExit(f"{{path}} is a symlink; refusing to touch it")
        if not path.exists():
            print(json.dumps({{"capture": None}}))
            raise SystemExit(0)
        parent = path.parent
        if parent.is_symlink():
            raise SystemExit(f"{{parent}} is a symlink; refusing to touch it")
        parent.mkdir(mode=0o700, exist_ok=True)
        try:
            lock_fd = os.open(
                {_IRQ_CAPTURE_LOCK!r}, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
            )
        except OSError as exc:
            raise SystemExit(f"cannot open IRQ capture lock {_IRQ_CAPTURE_LOCK!r}: {{exc}}")
        with os.fdopen(lock_fd, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            except OSError as exc:
                if isinstance(exc, FileNotFoundError):
                    print(json.dumps({{"capture": None}}))
                    raise SystemExit(0)
                raise SystemExit(f"cannot read IRQ capture {{path}}: {{exc}}")
            with os.fdopen(fd, "r") as handle:
                raw = handle.read()
            try:
                data = json.loads(raw)
            except ValueError:
                raise SystemExit(f"corrupt IRQ capture file {{path}}; refusing to use it")
            try:
                entries = _validate_capture_data(data)
            except ValueError as exc:
                raise SystemExit(f"corrupt IRQ capture file {{path}}: {{exc}}; refusing to use it")
            report = {{"capture": True, "restored": [], "already_restored": [],
                       "drifted": [], "skipped_no_capture": [], "errors": []}}
            consumed = []
            for irq in ({selection},):
                key = str(irq)
                smp_path = Path({_IRQ_PROC_BASE!r} + f"/irq/{{irq}}/smp_affinity_list")
                eff_path = Path({_IRQ_PROC_BASE!r} + f"/irq/{{irq}}/effective_affinity_list")
                try:
                    cur_raw = smp_path.read_text().strip()
                    cur = set(parse_cpu_range(cur_raw))
                except (OSError, ValueError) as exc:
                    report["errors"].append(
                        {{"irq": irq, "error": f"cannot read current affinity: {{exc}}"}}
                    )
                    continue
                entry = entries.get(key)
                name = (entry or {{}}).get("name")
                pinned = (entry or {{}}).get("pinned_cpus")
                if not entry or entry.get("pre_smp_affinity_list") is None:
                    report["skipped_no_capture"].append(
                        {{"irq": irq, "name": name, "current": cur_raw,
                          "effective_affinity_list": _read_effective_affinity_list(eff_path)}}
                    )
                    continue
                pre_raw = entry["pre_smp_affinity_list"]
                try:
                    pre = set(parse_cpu_range(pre_raw))
                except ValueError as exc:
                    report["errors"].append(
                        {{"irq": irq, "error": f"captured pre-change mask is unreadable: {{exc}}"}}
                    )
                    continue
                pinned_set = set(pinned) if isinstance(pinned, list) else set()
                if cur == pre:
                    report["already_restored"].append(
                        {{"irq": irq, "name": name,
                          "smp_affinity_list": cur_raw,
                          "effective_affinity_list": _read_effective_affinity_list(eff_path)}}
                    )
                    consumed.append(key)
                    continue
                if not pinned_set or cur != pinned_set:
                    report["drifted"].append(
                        {{"irq": irq, "name": name, "current": cur_raw,
                          "captured_pre": pre_raw,
                          "pinned_cpus": sorted(pinned_set) or None,
                          "effective_affinity_list": _read_effective_affinity_list(eff_path)}}
                    )
                    continue
                try:
                    smp_path.write_text(pre_raw)
                    check = smp_path.read_text().strip()
                    if set(parse_cpu_range(check)) != pre:
                        raise ValueError(f"readback '{{check}}'")
                    eff_after = _read_effective_affinity_list(eff_path)
                except (OSError, ValueError) as exc:
                    report["errors"].append({{"irq": irq, "error": f"restore failed: {{exc}}"}})
                    continue
                report["restored"].append(
                    {{"irq": irq, "name": name,
                      "smp_affinity_list": check,
                      "effective_affinity_list": eff_after}}
                )
                consumed.append(key)
            if consumed:
                for key in consumed:
                    entries.pop(key, None)
                try:
                    if entries:
                        fd, tmp = tempfile.mkstemp(
                            dir=str(path.parent), prefix=path.name + "."
                        )
                        with os.fdopen(fd, "w") as handle:
                            json.dump(data, handle)
                        os.chmod(tmp, 0o600)
                        os.replace(tmp, path)
                    else:
                        path.unlink()
                except OSError as exc:
                    # The vectors are already restored and verified; only the
                    # bookkeeping failed. Say so instead of losing the report.
                    report["capture_warning"] = (
                        f"restored entries could not be removed from {{path}}: {{exc}}. "
                        "The live affinities are restored, but the stale entries "
                        "remain; re-run reset_irq_pinning to consume them."
                    )
            print(json.dumps(report))
    """)
    )
    return "python3 -c " + shlex.quote(script)


def _parse_capture_readout(stdout: str) -> dict[int, dict[str, str]]:
    """Parse the pre-change capture self-report into per-IRQ masks."""
    decoded: dict[int, dict[str, str]] = {}
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if not isinstance(item, dict):
            continue
        try:
            irq = int(item.get("irq"))
        except (TypeError, ValueError):
            continue
        smp = item.get("smp")
        effective = item.get("effective")
        if not isinstance(smp, str) or not smp.strip():
            continue
        decoded[irq] = {
            "smp": smp.strip(),
            "effective": effective.strip() if isinstance(effective, str) else "",
        }
    return decoded


async def _capture_irq_prechange(
    host: str,
    irq_numbers: list[int],
    irq_names: dict[int, str],
    cpu_list: list[int],
) -> tuple[dict[int, dict], list[str]]:
    """Snapshot the pre-change affinity of every targeted IRQ before mutating.

    Reads live ``smp_affinity_list``/``effective_affinity_list`` on the host
    and publishes them to the capture file together with the pin this call
    intends (``pinned_cpus`` is the deterministic round-robin assignment, so
    the full pre-change capture is durable before the first write). On any
    error the caller must abort before the first write; a pin without a
    complete capture cannot be rolled back.
    """
    if not irq_numbers:
        return {}, []
    loop = " ".join(str(int(i)) for i in irq_numbers)
    command = (
        f"{_PRECHANGE_CAPTURE_COMMAND}; for n in {loop}; do "
        f'a=$(cat "{_IRQ_PROC_BASE}/irq/$n/smp_affinity_list" 2>/dev/null); '
        f'e=$(cat "{_IRQ_PROC_BASE}/irq/$n/effective_affinity_list" 2>/dev/null); '
        'printf \'{"capture":"irq","irq":%s,"smp":"%s","effective":"%s"}\\n\' "$n" "$a" "$e"; done'
    )
    read = await _ssh.run(host, command, mutating=False)
    if read.exit_code:
        detail = _irqbalance_diagnostic(read.stderr or read.stdout)
        return {}, [f"cannot read current IRQ affinities: {detail}"]
    decoded = _parse_capture_readout(read.stdout)
    missing = [irq for irq in irq_numbers if irq not in decoded]
    if missing:
        return {}, [
            f"cannot read current affinity for IRQ(s) {missing}; "
            "refusing to pin without a complete pre-change capture"
        ]
    invalid = []
    for irq in irq_numbers:
        smp_raw = decoded[irq]["smp"]
        try:
            set(_parse_cpu_range(smp_raw))
        except ValueError as exc:
            invalid.append(f"IRQ {irq} smp_affinity_list '{smp_raw}' ({exc})")
        effective_raw = decoded[irq]["effective"]
        if effective_raw:
            try:
                set(_parse_cpu_range(effective_raw))
            except ValueError as exc:
                invalid.append(
                    f"IRQ {irq} effective_affinity_list '{effective_raw}' ({exc})"
                )
    if invalid:
        return {}, [
            "unparseable affinity list(s) read from host: "
            + "; ".join(invalid)
            + "; refusing to pin"
        ]
    now = int(time.time())
    entries = {
        str(irq): {
            "irq": irq,
            "name": irq_names.get(irq) or None,
            "pre_smp_affinity_list": decoded[irq]["smp"],
            "pre_effective_affinity_list": decoded[irq]["effective"] or None,
            "pinned_cpus": [cpu_list[i % len(cpu_list)]],
            "captured_at": now,
        }
        for i, irq in enumerate(irq_numbers)
    }
    result = await _ssh.run(
        host,
        _irq_capture_command({"phase": "pre", "entries": entries}),
        timeout=120,
    )
    if result.exit_code:
        detail = _irqbalance_diagnostic(result.stderr or result.stdout)
        return {}, [
            f"cannot publish IRQ affinity capture {_IRQ_CAPTURE_PATH}: {detail}"
        ]
    try:
        published = json.loads(result.stdout)
        echoed = published["entries"]
        pre = {irq: echoed.get(str(irq)) or entries[str(irq)] for irq in irq_numbers}
    except (TypeError, ValueError, KeyError):
        pre = {irq: entries[str(irq)] for irq in irq_numbers}
    return pre, []


async def _restore_irq_capture(host: str, irqs: list[int]) -> dict[str, Any]:
    """Restore the selected vectors from the capture file.

    Never modifies irqbalance — no config, no restart, no socket. Vectors
    without a capture entry, or whose live mask matches neither the captured
    pre-change mask nor the recorded pin, are reported and left untouched.
    """
    empty: dict[str, Any] = {
        "capture": None,
        "restored": [],
        "already_restored": [],
        "drifted": [],
        "skipped_no_capture": [],
        "errors": [],
    }
    result = await _ssh.run(host, _irq_capture_restore_command(irqs), timeout=300)
    if result.exit_code:
        detail = _irqbalance_diagnostic(result.stderr or result.stdout)
        return {**empty, "errors": [f"IRQ capture restore failed: {detail}"]}
    try:
        report = json.loads(result.stdout)
    except (TypeError, ValueError):
        return {**empty, "errors": ["unparseable IRQ capture restore response"]}
    if not isinstance(report, dict):
        return {**empty, "errors": ["unparseable IRQ capture restore response"]}
    for key in (
        "restored",
        "already_restored",
        "drifted",
        "skipped_no_capture",
        "errors",
    ):
        if not isinstance(report.get(key), list):
            report[key] = []
    warning = report.get("capture_warning")
    if warning is not None and not isinstance(warning, str):
        del report["capture_warning"]
    return report


async def _restore_irq_bans(
    host: str, pre_bans: list[int] | None, our_irqs: list[int]
) -> dict[str, Any]:
    """Best-effort restore of the pre-change runtime IRQ ban set after a failed pin.

    irqbalance has no compare-and-swap for the ban list, so this performs a
    three-way check around the replace: re-read the live set first, replace
    only when it equals exactly ``pre ∪ ours``, then re-read to verify. The
    residual race — an external change between the check and the replace —
    cannot be detected through the 1.9.x socket and is accepted; anything
    unexpected is refused, never clobbered.
    """
    our = sorted({int(i) for i in our_irqs})
    if pre_bans is None:
        return {
            "action": "unknown_pre_state",
            "message": (
                "could not determine the pre-change IRQ ban set before "
                f"this pin (daemon busy, inactive, or unreadable), so "
                f"IRQs {our} may remain banned; inspect the daemon's "
                "ban list and restore it manually"
            ),
        }
    pre = sorted({int(i) for i in pre_bans})
    check = await _ssh.run(host, _irqbalance_socket_command(setup=True), timeout=420)
    text = check.stdout.strip() if check.exit_code == 0 else ""
    if check.exit_code != 0 or not text:
        return {
            "action": "unverified",
            "message": (
                f"could not re-read the irqbalance setup before restoring "
                f"the pre-change IRQ ban set {pre}; IRQs {our} may remain "
                "banned; inspect the daemon and restore it manually"
            ),
        }
    if text == "IRQBALANCE_INACTIVE":
        return {
            "action": "daemon_inactive",
            "message": (
                "irqbalance is not running; runtime IRQ bans are not in "
                "effect, so there is nothing to restore"
            ),
        }
    try:
        _, live_irqs, _ = _parse_irqbalance_setup(text)
        live = sorted(int(i) for i in live_irqs)
    except ValueError:
        return {
            "action": "unverified",
            "message": (
                "unparseable irqbalance setup while restoring the "
                f"pre-change IRQ ban set {pre}; IRQs {our} may remain "
                "banned; inspect the daemon and restore it manually"
            ),
        }
    if live == pre:
        return {
            "action": "never_landed",
            "message": (
                f"the IRQ bans this pin requested ({our}) never landed "
                f"(the live ban set matches the pre-change set {pre}); "
                "nothing to restore"
            ),
        }
    if live != sorted(set(pre) | set(our)):
        return {
            "action": "refused",
            "live": live,
            "message": (
                f"refusing to replace the live IRQ ban set {live} with the "
                f"pre-change set {pre}: the live set contains entries beyond "
                f"this pin ({our}), e.g. an operator change. Leaving it "
                f"untouched; remove IRQs {our} manually ('settings ban "
                "irqs' replaces the whole set)"
            ),
        }
    if not pre:
        return {
            "action": "not_reverted",
            "message": (
                f"pre-change IRQ ban set was empty, so IRQs {our} remain "
                "banned. irqbalance runtime bans are cleared when the "
                "daemon restarts; otherwise the operator must re-apply a "
                "known-good ban set with 'settings ban irqs ...' (an empty "
                "replacement set is untested on irqbalance 1.9.x and is "
                "deliberately never sent by this tool)"
            ),
        }
    restore = await _ssh.run(
        host,
        _irqbalance_socket_command(pre, replace=True),
        timeout=420,
    )
    if restore.exit_code:
        return {
            "action": "replace_failed",
            "message": (
                f"could not restore the pre-change IRQ ban set {pre}: "
                f"{_irqbalance_diagnostic(restore.stderr or restore.stdout)}"
            ),
        }
    verify = await _ssh.run(host, _irqbalance_socket_command(setup=True), timeout=420)
    verify_text = verify.stdout.strip() if verify.exit_code == 0 else ""
    try:
        _, verify_irqs, _ = _parse_irqbalance_setup(verify_text)
        live_after = sorted(int(i) for i in verify_irqs)
    except ValueError:
        live_after = []
    if live_after == pre:
        return {
            "action": "restored",
            "message": f"IRQ bans restored to pre-change set {pre}",
        }
    return {
        "action": "replace_unverified",
        "live": live_after,
        "message": (
            f"post-replace verification failed: the live IRQ ban set is "
            f"{live_after}, expected {pre}; inspect the daemon and "
            "restore it manually"
        ),
    }


async def _read_irq_cpu_set(host: str, kind: str) -> set[int]:
    result = await _ssh.run(host, f"cat /sys/devices/system/cpu/{kind}", mutating=False)
    if result.exit_code:
        raise ValueError(f"could not read host {kind} CPUs")
    try:
        return set(_parse_cpu_range(result.stdout))
    except ValueError as exc:
        raise ValueError(f"invalid host {kind} CPUs: {exc}") from exc


async def _validate_irq_cpu_availability(host: str, cpus: list[int]) -> set[int]:
    possible = await _read_irq_cpu_set(host, "possible")
    online = await _read_irq_cpu_set(host, "online")
    for kind, available in (("possible", possible), ("online", online)):
        unavailable = sorted(set(cpus) - available)
        if unavailable:
            raise ValueError(f"Target CPUs {unavailable} are not {kind}")
    return possible


async def _pin_irq_one(
    host: str,
    interface: str = "",
    pci: str = "",
    irqs: list[int] | None = None,
    cpus: list[int] | None = None,
    numa_node: int | None = None,
    irqbalance_mode: str = "ban_irq",
    name_pattern: str = "",
) -> dict:
    errors: list[str] = []
    warnings: list[str] = []
    applied: list[str] = []

    if irqbalance_mode == "enable":
        return {
            "host": host,
            "status": "error",
            "warnings": warnings,
            "errors": [
                "irqbalance_mode=enable cannot be combined with IRQ pinning; use ban_irq, ban_cpu, or disable"
            ],
        }
    if not interface and not pci and not irqs and not name_pattern:
        return {
            "host": host,
            "status": "error",
            "errors": [
                "Must provide interface, pci, or irqs to identify the device "
                "(or name_pattern to select a vector by name)"
            ],
            "warnings": warnings,
        }
    pattern_error = _validate_name_pattern(name_pattern)
    if pattern_error:
        return {
            "host": host,
            "status": "error",
            "errors": [pattern_error],
            "warnings": warnings,
        }

    irq_names: dict[int, str] = {}
    if name_pattern:
        resolved_pci, vectors = await _irq_name_table(
            host, interface=interface, pci=pci, name_pattern=name_pattern
        )
        irq_numbers = sorted({int(v["irq"]) for v in vectors})
        irq_names = {int(v["irq"]): v["name"] for v in vectors}
    else:
        irq_numbers, resolved_pci = await _discover_irqs(host, interface, pci, irqs)
    if not irq_numbers:
        ident = interface or pci or "device"
        return {
            "host": host,
            "interface": interface,
            "pci": resolved_pci,
            "status": "error",
            "errors": [
                f"No IRQs found for {ident} (checked msi_irqs and /proc/interrupts)"
            ],
            "warnings": warnings,
        }

    cpu_list, target_mode, cpu_errors = await _resolve_target_cpus(
        host, interface, pci, cpus, numa_node
    )
    requested_cpus = sorted(set(cpus)) if cpus else None
    if requested_cpus and len(requested_cpus) > len(irq_numbers):
        cpu_errors.append(
            f"Device exposes {len(irq_numbers)} IRQ(s) for {len(requested_cpus)} "
            f"explicitly requested CPU(s) {requested_cpus}"
        )
    if not cpu_errors:
        try:
            await _validate_irq_cpu_availability(host, cpu_list)
        except ValueError as exc:
            cpu_errors.append(str(exc))
    if cpu_errors:
        return {
            "host": host,
            "interface": interface,
            "pci": resolved_pci,
            "irq_numbers": irq_numbers,
            "status": "error",
            "requested_cpus": requested_cpus,
            "applied_cpus": [],
            "errors": cpu_errors,
            "warnings": warnings,
        }

    # Only an explicit CPU list is a contract we can hold pin_irq to exactly.
    # NUMA/auto modes resolve a range from host topology, and a device may
    # expose fewer IRQs than the range has CPUs, so requiring full coverage
    # there would reject legitimate pins.
    allowed_cpus = set(requested_cpus) if requested_cpus is not None else None

    # Snapshot the pre-change affinity of every targeted vector BEFORE any
    # mutation. A pin without a complete capture cannot be rolled back, so a
    # capture failure aborts before the first write.
    _, capture_errors = await _capture_irq_prechange(
        host, irq_numbers, irq_names, cpu_list
    )
    if capture_errors:
        return {
            "host": host,
            "interface": interface,
            "pci": resolved_pci,
            "name_pattern": name_pattern,
            "irq_names": irq_names,
            "irq_numbers": irq_numbers,
            "requested_cpus": requested_cpus,
            "applied_cpus": [],
            "assignments": [],
            "irqbalance": {"mode": irqbalance_mode, "status": "not_started"},
            "status": "error",
            "capture": {"path": _IRQ_CAPTURE_PATH, "published": False},
            "applied": applied,
            "errors": capture_errors,
            "warnings": warnings,
        }

    # Record the pre-change irqbalance state for the selected mode so a
    # failure later in this pin can report (ban_cpu, disable) or restore
    # (ban_irq) exactly what this call changed. Best-effort: an unreadable
    # pre-state is reported as unknown, never guessed.
    pre_bans: list[int] | None = None
    pre_configured_cpus: set[int] | None = None
    pre_service: tuple[str | None, str | None] | None = None
    if irqbalance_mode == "ban_irq":
        bans = await _ssh.run(host, _irqbalance_socket_command(setup=True), timeout=420)
        text = bans.stdout.strip()
        if bans.exit_code == 0 and text == "IRQBALANCE_INACTIVE":
            pre_bans = []
        elif bans.exit_code == 0 and text:
            try:
                _, live_irqs, _ = _parse_irqbalance_setup(text)
                pre_bans = sorted(int(i) for i in live_irqs)
            except ValueError:
                pre_bans = None
        else:
            pre_bans = None
    elif irqbalance_mode == "ban_cpu":
        rc = await _ssh.run(
            host, "cat /etc/sysconfig/irqbalance 2>/dev/null", mutating=False
        )
        if rc.exit_code == 0:
            try:
                pre_configured_cpus = _config_cpus(rc.stdout)
                legacy = _banned_cpu_mask(rc.stdout)
                if legacy:
                    pre_configured_cpus |= _mask_cpus(legacy)
            except ValueError:
                pre_configured_cpus = None
    elif irqbalance_mode == "disable":
        st = await _ssh.run(
            host,
            "systemctl is-enabled irqbalance; systemctl is-active irqbalance",
            mutating=False,
        )
        tokens = st.stdout.split()
        pre_service = (
            (tokens[0] if tokens else None),
            (tokens[1] if len(tokens) > 1 else None),
        )

    irqbalance_attempted = False
    # Apply irqbalance ban/disable BEFORE writing affinities. On a busy host
    # irqbalance fires every 10 seconds; writing 64 IRQs one-by-one takes
    # ~25 seconds of sequential SSH ops, so irqbalance races against the writes
    # and overrides early assignments before the ban lands. Stopping/banning
    # first ensures the writes are never overridden during the loop.
    ib_result = {"mode": irqbalance_mode}
    if irqbalance_mode == "disable":
        irqbalance_attempted = True
        ib_result = await _set_irqbalance_service(host, irqbalance_mode)
        errors.extend(ib_result.get("errors", []))

    elif irqbalance_mode == "ban_irq":
        irqbalance_attempted = True
        # Use the irqbalance socket API to ban IRQs at runtime without
        # restarting the daemon. irqbalance 1.9.x no longer reads
        # IRQBALANCE_BANNED_INTERRUPTS from the environment; the socket
        # command "settings ban irqs ..." is the only reliable mechanism.
        # Runtime bans are cleared automatically when irqbalance restarts;
        # ban_irq never touches the irqbalance config file.
        r4 = await _ssh.run(host, _irqbalance_socket_command(irq_numbers), timeout=420)
        if _FLOCK_WARNING in r4.stderr:
            warnings.append(_FLOCK_WARNING)
        if r4.exit_code != 0:
            errors.append(
                f"irqbalance ban_irq failed: {_irqbalance_diagnostic(r4.stderr or r4.stdout)}"
            )
            ib_result["status"] = "error"
        elif r4.stdout.strip() == "IRQBALANCE_INACTIVE":
            ib_result["status"] = "not_running"
            ib_result["note"] = "irqbalance is inactive; nothing to ban"
        else:
            ib_result["banned_interrupts"] = r4.stdout.strip()
            ib_result["status"] = "banned"

    elif irqbalance_mode == "ban_cpu":
        irqbalance_attempted = True
        response = await _ssh.run(host, _irqbalance_cpu_command(cpu_list), timeout=720)
        if _FLOCK_WARNING in response.stderr:
            warnings.append(_FLOCK_WARNING)
        try:
            if response.exit_code:
                raise ValueError(
                    _irqbalance_diagnostic(response.stderr or response.stdout)
                    or f"exit {response.exit_code}"
                )
            ib_result.update(json.loads(response.stdout))
        except (TypeError, ValueError) as exc:
            ib_result["status"] = "error"
            errors.append(f"irqbalance ban_cpu failed: {exc}")

    assignments: list[dict] = []
    attempted: list[dict[str, Any]] = []
    for i, irq in enumerate(irq_numbers if not errors else []):
        cpu = cpu_list[i % len(cpu_list)]
        attempted.append({"irq": irq, "cpu": cpu, "name": irq_names.get(irq)})
        # Use smp_affinity_list (plain CPU number) rather than smp_affinity
        # (hex bitmask). The bitmask format requires comma-grouped 32-bit words
        # on systems with >32 CPUs (e.g. CPU 192 needs a 24-group mask), and a
        # raw large hex number is silently rejected. smp_affinity_list accepts
        # a plain integer regardless of CPU count — confirmed live on 768-CPU host.
        r2 = await _ssh.run(
            host,
            f"echo {shlex.quote(str(cpu))} > /proc/irq/{int(irq)}/smp_affinity_list 2>&1",
        )
        if r2.exit_code != 0:
            errors.append(
                f"smp_affinity_list write failed for IRQ {irq}: {r2.stdout.strip()}"
            )
            continue
        # Verify the write actually landed. Read both masks in one call so the
        # result records what the kernel reports for smp and effective affinity
        # (managed IRQs on some drivers silently ignore or redirect the write).
        rv = await _ssh.run(
            host,
            f'printf \'{{"smp":"%s","effective":"%s"}}\' '
            f'"$(cat /proc/irq/{int(irq)}/smp_affinity_list 2>/dev/null)" '
            f'"$(cat /proc/irq/{int(irq)}/effective_affinity_list 2>/dev/null)"',
        )
        readback = _parse_irq_affinity_json(rv.stdout)
        actual, actual_effective = readback if readback is not None else ("", "")
        actual_cpus = _parse_affinity_list(actual)
        effective_cpus = _parse_affinity_list(actual_effective)
        smp_ok = True
        if cpu not in actual_cpus:
            errors.append(
                f"smp_affinity_list verify failed for IRQ {irq}: "
                f"wrote {cpu}, got '{actual}'"
            )
            smp_ok = False
        elif allowed_cpus is not None:
            outside = sorted(c for c in actual_cpus if c not in allowed_cpus)
            if outside:
                errors.append(
                    f"smp_affinity_list widened for IRQ {irq}: wrote {cpu}, "
                    f"live mask '{actual}' includes CPU(s) {outside} outside "
                    f"requested {requested_cpus}"
                )
                smp_ok = False
        if not smp_ok:
            continue
        effective = actual_effective or None
        effective_matches: bool | None = None
        if effective is not None:
            effective_matches = set(effective_cpus) == {cpu}
            if not effective_matches:
                warnings.append(
                    f"effective_affinity_list differs for IRQ {irq}: "
                    f"pinned {cpu}, effective '{effective}'"
                )
        applied.append(f"IRQ {irq} → CPU {cpu}")
        assignments.append(
            {
                "irq": irq,
                "cpu": cpu,
                "smp": actual,
                "effective": effective,
                "effective_matches": effective_matches,
            }
        )

    rollback: dict[str, Any] | None = None
    if errors and (attempted or irqbalance_attempted):
        # Fail closed: undo what this call actually changed. Affinity writes
        # are undone from the capture; the live mask is re-checked first, so
        # vectors whose mask matches neither the captured pre-change mask nor
        # this call's recorded pin are reported and left untouched. An
        # irqbalance mutation that happened before the affinity loop is
        # reconciled too (or reported, for modes the tool will not rewrite).
        if attempted:
            rollback = await _restore_irq_capture(
                host, sorted({item["irq"] for item in attempted})
            )
        else:
            rollback = {
                "capture": None,
                "restored": [],
                "already_restored": [],
                "drifted": [],
                "skipped_no_capture": [],
                "errors": [],
            }
        if rollback.get("capture_warning"):
            warnings.append(rollback["capture_warning"])
        for entry in rollback["errors"]:
            # Remote script reports per-vector dicts; transport failures come
            # through as plain strings.
            if isinstance(entry, dict):
                warnings.append(
                    f"rollback error for IRQ {entry.get('irq')}: {entry.get('error')}"
                )
            else:
                warnings.append(f"rollback error: {entry}")
        restored_ids = [entry["irq"] for entry in rollback["restored"]]
        if restored_ids:
            applied.append(
                f"rollback: restored pre-change affinity for IRQ(s) {restored_ids}"
            )
        blocked = [entry["irq"] for entry in rollback["drifted"]]
        if blocked:
            warnings.append(
                f"rollback could not restore IRQ(s) {blocked}: current mask "
                "matches neither the captured pre-change mask nor this call's "
                "pin; left untouched"
            )
        our_irqs = sorted({int(i) for i in irq_numbers})
        if irqbalance_mode == "ban_irq" and ib_result.get("status") in (
            "banned",
            "error",
        ):
            # A ban may land even when the call fails afterwards (or before
            # the SSH layer reports); reconcile against the live set, never
            # against an assumption.
            ban = await _restore_irq_bans(host, pre_bans, our_irqs)
            rollback["irq_bans"] = ban["message"]
            rollback["irq_bans_action"] = ban["action"]
            if ban["action"] == "restored":
                applied.append(ban["message"])
            else:
                warnings.append(ban["message"])
        elif irqbalance_mode == "ban_cpu":
            rollback["irqbalance"] = {
                "action": "not_reverted",
                "note": (
                    "This pin may have changed /etc/sysconfig/irqbalance and "
                    "the running daemon's CPU ban list; the tool does not "
                    "rewrite operator policy on failure. Inspect and restore "
                    "the pre-change state, or pass the pinned CPUs to "
                    "reset_irq_pinning with release_irqbalance_bans=true."
                ),
                "pre_configured_cpus": (
                    sorted(pre_configured_cpus)
                    if pre_configured_cpus is not None
                    else None
                ),
            }
            warnings.append(rollback["irqbalance"]["note"])
        elif irqbalance_mode == "disable":
            rollback["irqbalance"] = {
                "action": "not_reverted",
                "note": (
                    "irqbalance was masked/stopped and is NOT automatically "
                    "restored. To re-enable: systemctl unmask irqbalance && "
                    "systemctl enable --now irqbalance."
                ),
                "pre_is_enabled": pre_service[0] if pre_service else None,
                "pre_is_active": pre_service[1] if pre_service else None,
            }
            warnings.append(rollback["irqbalance"]["note"])

    applied_cpus = sorted({a["cpu"] for a in assignments})
    if requested_cpus is not None:
        uncovered = sorted(set(requested_cpus) - set(applied_cpus))
        if uncovered:
            errors.append(
                f"Applied IRQ CPU set {applied_cpus} does not equal requested "
                f"{requested_cpus} (unused CPU(s): {uncovered}"
                f"; device exposes {len(irq_numbers)} IRQ(s) for"
                f" {len(requested_cpus)} CPU(s))"
            )

    result: dict[str, Any] = {
        "host": host,
        "interface": interface,
        "pci": resolved_pci,
        "name_pattern": name_pattern,
        "irq_names": irq_names,
        "irq_numbers": irq_numbers,
        "cpus": cpu_list,
        "target_mode": target_mode,
        "requested_cpus": requested_cpus,
        "applied_cpus": applied_cpus,
        "assignments": assignments,
        "irqbalance": ib_result,
        "capture": {"path": _IRQ_CAPTURE_PATH, "published": True},
        "status": "error" if errors else "ok",
        "applied": applied,
        "errors": errors,
        "warnings": warnings,
    }
    if rollback is not None:
        result["rollback"] = rollback
    return result


@mcp.tool()
@_resolve_host_references
async def get_irq_affinity(
    host: str,
    interface: str = "",
    pci: str = "",
    name_pattern: str = "",
    user: str = "root",
    ssh_key_path: str = "",
) -> str:
    """Read-only IRQ name -> number -> CPU table for a NIC, filtered on the host.

    IRQ numbers are not stable across reboots (the same server vector was IRQ
    1473 on one boot and 1177 on the next); the /proc/interrupts name is the
    only durable identifier. This returns the NAME -> IRQ -> CPU mapping that
    pinning and verification contracts should refer to.

    Select the device with `interface` or `pci` (or scan all vectors with a
    `name_pattern`). Filtering happens on the host with awk so the payload does
    not depend on CPU count or on reading the full /proc/interrupts dump; only
    lines for this device are returned, trimmed to irq/chip/name.

    `name_pattern` is a regex matched against the vector name. It must match
    the whole name (or the whole base name before any `@` suffix): `mlx5_comp0`
    selects exactly that queue; `mlx5_comp[0-9]+` selects all comp vectors.
    `mlx5_comp[0-3]` does NOT select comp10-39. Works for any driver's naming
    scheme (mlx5 uses `mlx5_compN@pci:...`; other drivers use `<iface>-TxRx-N`).

    The host emits one JSON object per line and each vector reports both affinity
    masks: `irq`, `name`, `chip`, `cpus`/`smp_affinity_list` and
    `effective_cpus`/`effective_affinity_list`, plus `active`. Use this table to
    produce the "identify by name" evidence a tuning contract asks for, and
    pass `name_pattern` to pin_irq to pin a single named vector. Malformed
    affinity lines are counted in `malformed_lines` and reported in `warnings`.
    If no affinity line is parseable, the result is status=error; otherwise the
    remaining vectors are still returned with status=ok."""
    await _ensure_init()
    return json.dumps(await _get_irq_affinity_one(host, interface, pci, name_pattern))


async def _get_irq_affinity_one(
    host: str,
    interface: str = "",
    pci: str = "",
    name_pattern: str = "",
) -> dict:
    errors: list[str] = []
    warnings: list[str] = []
    if not interface and not pci and not name_pattern:
        return {
            "host": host,
            "status": "error",
            "errors": ["provide interface, pci, or name_pattern"],
            "vectors": [],
            "malformed_lines": 0,
            "warnings": warnings,
        }
    pattern_error = _validate_name_pattern(name_pattern)
    if pattern_error:
        return {
            "host": host,
            "status": "error",
            "errors": [pattern_error],
            "vectors": [],
            "malformed_lines": 0,
            "warnings": warnings,
        }

    resolved_pci, vectors = await _irq_name_table(
        host, interface=interface, pci=pci, name_pattern=name_pattern
    )
    if not vectors:
        ident = name_pattern or interface or pci or "device"
        return {
            "host": host,
            "interface": interface,
            "pci": resolved_pci,
            "status": "error",
            "errors": [f"No IRQ names matched {ident} in /proc/interrupts"],
            "vectors": [],
            "malformed_lines": 0,
            "warnings": warnings,
        }

    irq_ids = sorted({int(v["irq"]) for v in vectors})
    loop = " ".join(shlex.quote(str(i)) for i in irq_ids)
    command = (
        f"for n in {loop}; do "
        'a=$(cat "/proc/irq/$n/smp_affinity_list" 2>/dev/null); '
        'e=$(cat "/proc/irq/$n/effective_affinity_list" 2>/dev/null); '
        'printf \'{"irq":%s,"smp":"%s","effective":"%s"}\\n\' '
        '"$n" "$a" "$e"; done'
    )
    ra = await _ssh.run(host, command)
    affinity: dict[int, tuple[str, str]] = {}
    malformed_lines = 0
    for line in ra.stdout.splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            malformed_lines += 1
            continue
        if not isinstance(item, dict):
            malformed_lines += 1
            continue
        try:
            irq = int(item.get("irq"))
        except (TypeError, ValueError):
            malformed_lines += 1
            continue
        smp = item.get("smp")
        effective = item.get("effective")
        if not isinstance(smp, str) or not isinstance(effective, str):
            malformed_lines += 1
            continue
        affinity[irq] = (smp.strip(), effective.strip())

    if malformed_lines:
        warnings.append(
            f"{malformed_lines} malformed affinity readback line(s) skipped"
        )
    if not affinity:
        errors.append(
            "affinity readback contained no parseable vector entries "
            f"({malformed_lines} malformed line(s))"
        )

    table = []
    seen = set()
    for vector in sorted(vectors, key=lambda v: int(v["irq"])):
        irq = int(vector["irq"])
        if irq in seen:
            continue
        seen.add(irq)
        raw_affinity, raw_effective = affinity.get(irq, ("", ""))
        vector.update(
            {
                "cpus": _parse_affinity_list(raw_affinity),
                "effective_cpus": _parse_affinity_list(raw_effective),
                "smp_affinity_list": raw_affinity,
                "effective_affinity_list": raw_effective,
                "active": bool(raw_affinity),
            }
        )
        table.append({"name": vector["name"], "irq": irq, "cpus": vector["cpus"]})

    return {
        "host": host,
        "interface": interface,
        "pci": resolved_pci,
        "name_pattern": name_pattern,
        "count": len(table),
        "table": table,
        "vectors": [v for v in vectors if int(v["irq"]) in seen],
        "status": "ok" if not errors else "error",
        "errors": errors,
        "malformed_lines": malformed_lines,
        "warnings": warnings,
    }


@mcp.tool()
@_resolve_host_references
async def pin_irq(
    host: str,
    interface: str = "",
    pci: str = "",
    irqs: list[int] | None = None,
    name_pattern: str = "",
    cpus: list[int] | None = None,
    numa_node: int | None = None,
    irqbalance_mode: str = "ban_irq",
    user: str = "root",
    ssh_key_path: str = "",
) -> str:
    """Pin NIC IRQ(s) round-robin across CPUs and coordinate irqbalance so the pin is not overridden during a run. Must be called after tune_nic.

    Device selection (provide one): `interface` (e.g. ens1f0np0), `pci` (bus
    address, e.g. 0000:21:00.0), or explicit `irqs` (skips IRQ discovery
    entirely). IRQ discovery uses /sys/.../device/msi_irqs/, which works
    across NIC drivers that don't put the interface name in
    /proc/interrupts (e.g. mlx5/ConnectX). Pass `name_pattern` (regex matched
    exactly, e.g. `mlx5_comp0`) to select vectors by their stable
    /proc/interrupts name instead — the IRQ number is not stable across
    reboots. Matching is exact: `mlx5_comp[0-3]` selects comp0-comp3 only and
    never their comp10-39 counterparts; use `mlx5_comp[0-9]+` for all comp
    vectors. Combine it with `interface`/`pci` to scope the match. The result
    echoes `irq_names` so the NAME -> IRQ mapping is recorded.

    CPU targeting (checked in this order):
    - `cpus`: explicit CPU list — IRQs are round-robin assigned across it.
    - `numa_node`: round-robin across that NUMA node's CPUs (no local-node
      auto-detection — use this to intentionally pin to a non-local node).
    - neither: auto-detects the device's own local NUMA node and
      round-robins across its CPUs.

    Before the first write this call publishes an atomic snapshot of every
    targeted vector's pre-change affinity AND the pin this call intends
    (pinned_cpus) into /run/agentic-perf/irq-affinity-capture.json
    (mode 0600), so a later reset_irq_pinning can restore exactly this pin
    instead of writing default masks. If the snapshot cannot be published the
    pin aborts before mutating anything. If this pin then fails partway, it
    rolls back this call's affinity writes using the capture and reconciles
    the irqbalance ban against the live daemon state (three-way check), and
    reports what it did (and what it could not) under `rollback`.

    With an explicit `cpus` list the applied CPU set must equal the requested
    set. The writable `smp_affinity_list` mask is the enforced contract: the
    call returns status=error if it does not contain the pinned CPU, includes a
    CPU outside the requested list, or not every requested CPU is used. Each
    successful assignment records both the `smp` and `effective` affinity-list
    readbacks plus `effective_matches`. The effective mask is reported for
    managed-IRQ visibility; when it is known and differs from the pinned CPU,
    it is listed in `warnings` without changing status. An inactive irqbalance
    is reported as `not_running`, not as an error.

    irqbalance_mode: 'ban_irq' (default) bans the pinned IRQs at runtime through the
    irqbalance socket ('settings ban irqs ...') without touching the config file, so
    irqbalance keeps running for other IRQs but won't touch these; 'ban_cpu' adds all CPUs used by this pin to
    IRQBALANCE_BANNED_CPULIST and the active daemon via settings cpus; 'disable' masks and stops irqbalance entirely.
    Standalone tune_hosts mode 'enable' starts irqbalance and enables it at boot.
    Use reset_irq_pinning to undo a previous pin."""
    await _ensure_init()
    return json.dumps(
        await _pin_irq_one(
            host,
            interface,
            pci,
            irqs,
            cpus,
            numa_node,
            irqbalance_mode,
            name_pattern,
        )
    )


async def _reset_irq_pinning_one(
    host: str,
    interface: str = "",
    pci: str = "",
    irqs: list[int] | None = None,
    cpus: list[int] | None = None,
    name_pattern: str = "",
    release_irqbalance_bans: bool = False,
) -> dict:
    """Restore the selected vectors from the pre-change capture.

    Never touches irqbalance unless ``release_irqbalance_bans`` is set: no
    config edit, no restart, no socket. Vectors without a capture entry, or
    whose live mask matches neither the captured pre-change mask nor the
    recorded pin, are reported and left untouched.
    """
    errors: list[str] = []
    warnings: list[str] = []
    applied: list[str] = []
    readback: list[dict] = []

    if cpus == []:
        return {
            "host": host,
            "status": "error",
            "errors": ["cpus must be non-empty when given, or omitted entirely"],
            "readback": [],
        }
    if cpus is not None and not release_irqbalance_bans:
        return {
            "host": host,
            "status": "error",
            "errors": [
                "cpus only applies together with release_irqbalance_bans=true "
                "(removing CPUs from IRQBALANCE_BANNED_CPULIST restarts "
                "irqbalance); omit cpus for an affinity-only scoped restore"
            ],
            "readback": [],
        }

    if not interface and not pci and not irqs and not name_pattern:
        return {
            "host": host,
            "status": "error",
            "errors": [
                "Must provide interface, pci, irqs, or name_pattern to identify the device"
            ],
            "readback": readback,
        }

    irq_numbers, resolved_pci = await _discover_irqs(
        host, interface, pci, irqs, name_pattern=name_pattern
    )
    if not irq_numbers:
        ident = interface or pci or "device"
        return {
            "host": host,
            "interface": interface,
            "pci": resolved_pci,
            "status": "error",
            "errors": [
                f"No IRQs found for {ident} (checked msi_irqs and /proc/interrupts)"
            ],
            "readback": readback,
        }

    # Scoped, capture-driven affinity restore. Nothing outside the selected
    # vectors is read or written, and irqbalance is never signalled here.
    restore = await _restore_irq_capture(host, irq_numbers)
    if restore.get("capture_warning"):
        warnings.append(restore["capture_warning"])
    for entry in restore["errors"]:
        # Remote script reports per-vector dicts; transport failures come
        # through as plain strings. Keep top-level errors uniformly strings.
        if isinstance(entry, dict):
            errors.append(
                f"IRQ {entry.get('irq')}: {entry.get('error', 'unknown error')}"
            )
        else:
            errors.append(str(entry))
    for entry in restore["restored"]:
        effective_text = entry.get("effective_affinity_list") or "unknown"
        applied.append(
            f"IRQ {entry['irq']} affinity restored to captured pre-change "
            f"mask '{entry['smp_affinity_list']}' (effective '{effective_text}')"
        )
        readback.append(
            {
                "irq": entry["irq"],
                "smp_affinity_list": entry["smp_affinity_list"],
                "effective_affinity_list": entry.get("effective_affinity_list"),
            }
        )
    for entry in restore["already_restored"]:
        effective_text = entry.get("effective_affinity_list") or "unknown"
        applied.append(
            f"IRQ {entry['irq']} already at captured pre-change mask "
            f"'{entry['smp_affinity_list']}' (effective '{effective_text}')"
        )
        readback.append(
            {
                "irq": entry["irq"],
                "smp_affinity_list": entry["smp_affinity_list"],
                "effective_affinity_list": entry.get("effective_affinity_list"),
            }
        )
    for entry in restore["drifted"]:
        warnings.append(
            f"IRQ {entry['irq']}: live mask '{entry.get('current')}' matches "
            f"neither the captured pre-change mask '{entry.get('captured_pre')}' "
            f"nor the recorded pin {entry.get('pinned_cpus')}; left untouched"
        )
    for entry in restore["skipped_no_capture"]:
        warnings.append(
            f"IRQ {entry['irq']}: no captured pre-change affinity "
            f"(current '{entry.get('current')}'); left untouched"
        )
    if restore["capture"] is None and not release_irqbalance_bans:
        errors.append(
            f"no readable IRQ affinity capture at {_IRQ_CAPTURE_PATH}; "
            "refusing to write default masks blindly and not touching "
            "irqbalance. Re-run with release_irqbalance_bans=true only if "
            "you deliberately want to release host-wide irqbalance bans."
        )

    irqbalance = {}
    if release_irqbalance_bans:
        response = await _ssh.run(
            host, _irqbalance_cpu_command(cpus or [], clear=True), timeout=720
        )
        if _FLOCK_WARNING in response.stderr:
            warnings.append(_FLOCK_WARNING)
        if response.exit_code:
            errors.append(
                f"irqbalance reset failed: {_irqbalance_diagnostic(response.stderr or response.stdout)}"
            )
        else:
            applied.append(
                "irqbalance unmasked and restarted (release_irqbalance_bans=true)"
            )
            if cpus is None:
                applied.extend(
                    [
                        "irqbalance IRQ-ban config and arguments cleared",
                        "All irqbalance CPU bans cleared",
                    ]
                )
            else:
                try:
                    irqbalance.update(json.loads(response.stdout))
                    applied.append(f"IRQBALANCE_BANNED_CPULIST cleared for CPUs {cpus}")
                except (TypeError, ValueError) as exc:
                    errors.append(f"invalid irqbalance reset response: {exc}")
    else:
        applied.append(
            "irqbalance left untouched (pass release_irqbalance_bans=true "
            "to release host-wide bans)"
        )

    return {
        "host": host,
        "interface": interface,
        "pci": resolved_pci,
        "irq_numbers": irq_numbers,
        "irqbalance": irqbalance,
        "capture": restore,
        "status": "error" if errors else "ok",
        "applied": applied,
        "readback": readback,
        "warnings": warnings,
        "errors": errors,
    }


@mcp.tool()
@_resolve_host_references
async def reset_irq_pinning(
    host: str,
    interface: str = "",
    pci: str = "",
    irqs: list[int] | None = None,
    cpus: list[int] | None = None,
    name_pattern: str = "",
    release_irqbalance_bans: bool = False,
    user: str = "root",
    ssh_key_path: str = "",
) -> str:
    """Restore the selected vectors' pre-change IRQ affinity from the capture.

    Restores ONLY the selected vectors (identified with interface, pci,
    explicit irqs, or name_pattern — matching is exact, never implicit prefix,
    so `mlx5_comp[0-3]` selects comp0-comp3 and nothing else) to the affinity
    masks pin_irq captured before its first write (state lives on the host in
    /run/agentic-perf/irq-affinity-capture.json, mode 0600). Vectors without a
    capture entry, or whose live mask matches neither the captured pre-change
    mask nor the recorded pin, are left untouched and reported. This tool
    never writes default masks, and never modifies irqbalance — no config
    edit, no restart, no socket — unless you explicitly pass
    release_irqbalance_bans=true.

    release_irqbalance_bans=true additionally performs the legacy host-wide
    release: the persisted IRQBALANCE_BANNED_CPUS, IRQBALANCE_BANNED_CPULIST,
    IRQBALANCE_BANNED_INTERRUPTS and IRQBALANCE_ARGS entries are removed from
    /etc/sysconfig/irqbalance (destroying operator-maintained arguments such
    as IRQBALANCE_ARGS),
    irqbalance is unmasked and restarted, and any pending IRQ-restore
    snapshot is discarded. Pass cpus with it to remove only those CPUs from
    IRQBALANCE_BANNED_CPULIST instead (partial reset; still restarts
    irqbalance and preserves runtime IRQ bans). This flag exists for
    deliberate host reuse; it is NOT part of a scoped undo.

    If device discovery fails, pass known current IRQ numbers explicitly,
    e.g. reset_irq_pinning(host=host, irqs=[42]). Each readback reports
    smp_affinity_list and effective_affinity_list when available."""
    await _ensure_init()
    return json.dumps(
        await _reset_irq_pinning_one(
            host,
            interface,
            pci,
            irqs,
            cpus,
            name_pattern=name_pattern,
            release_irqbalance_bans=release_irqbalance_bans,
        )
    )


def _validate_irq_expectations(exp: dict) -> None:
    if "irq_name_pattern" in exp and not isinstance(exp["irq_name_pattern"], str):
        raise ValueError("irq_name_pattern must be a string")
    for name in ("expected_assignments", "irq_assignments"):
        if name in exp and not (
            isinstance(exp[name], list)
            and all(
                isinstance(a, dict)
                and type(a.get("irq")) is int
                and type(a.get("cpu")) is int
                for a in exp[name]
            )
        ):
            raise ValueError(
                f"{name} must be a list of objects with integer irq and cpu"
            )


async def _verify_host_tuning_one(
    host: str,
    interface: str,
    expected: dict | None = None,
) -> dict:
    exp = dict(expected or {})
    _validate_irq_expectations(exp)
    if "expected_assignments" in exp:
        exp.setdefault("irq_assignments", exp.pop("expected_assignments"))
    if dynamic_ip(exp.get("ip")):
        del exp["ip"]
        exp["require_address"] = True
    checks: dict[str, dict] = {}
    warnings: list[str] = []
    for key in (
        "qdisc",
        "congestion_control",
        "channels",
        "mtu",
        "coalesce",
        "xps",
        "require_address",
        "rmem_max",
        "wmem_max",
        "irqbalance_mode",
        "flow_steering_rules",
    ):
        if key not in exp:
            continue
        try:
            exp[key] = canonical_value(key, exp[key], diagnostic=True)
            if key == "require_address" and isinstance(exp[key], str):
                exp["ip"] = exp.pop(key)
        except (TypeError, ValueError) as exc:
            checks[f"invalid:{key}"] = {"ok": False, "error": str(exc)}
            del exp[key]
    all_ok = not checks

    # Bind every check below to one boot (issue #1447 review).
    async def read_boot_id() -> str | None:
        try:
            result = await _ssh.run(
                host, "cat /proc/sys/kernel/random/boot_id 2>&1", mutating=False
            )
        except Exception as exc:
            warnings.append(f"boot id read failed: {exc}")
            return None
        value = result.stdout.strip().lower()
        return value if result.exit_code == 0 and valid_boot_id(value) else None

    boot_before_id = await read_boot_id()
    if not await _interface_exists(host, interface):
        checks["interface"] = {
            "ok": False,
            "error": f"missing or inaccessible interface {interface}",
        }
        all_ok = False

    # TCP congestion control (sysctl)
    r = await _ssh.run(
        host, "sysctl -n net.ipv4.tcp_congestion_control 2>&1", mutating=False
    )
    actual_cc = r.stdout.strip()
    expected_cc = exp.get("congestion_control")
    cc_ok = (expected_cc is None) or (actual_cc.casefold() == expected_cc)
    all_ok = all_ok and cc_ok
    checks["net.ipv4.tcp_congestion_control"] = {
        "actual": _qdisc_diagnostic(actual_cc),
        "expected": expected_cc,
        "ok": cc_ok,
    }

    for key in ("rmem_max", "wmem_max"):
        if key in exp:
            readback = await _ssh.run(
                host, f"sysctl -n net.core.{key} 2>&1", mutating=False
            )
            actual = readback.stdout.strip()
            ok = readback.exit_code == 0 and actual == str(exp[key])
            checks[key] = {"actual": actual, "expected": exp[key], "ok": ok}
            all_ok = all_ok and ok

    if "flow_steering_rules" in exp:
        expected_rules = exp["flow_steering_rules"]
        additive = isinstance(expected_rules, dict)
        rules = expected_rules["includes"] if additive else expected_rules
        table = await _read_flow_steering_rules_one(host, interface)
        missing, remaining = compare_flow_rules(table.get("rules", []), rules)
        ok = table["status"] == "ok" and not missing and (additive or not remaining)
        checks["flow_steering_rules"] = {
            "actual": table,
            "expected": expected_rules,
            "missing": missing,
            "ok": ok,
        }
        all_ok = all_ok and ok

    # Qdisc: check via tc on the interface (authoritative) not sysctl
    # (sysctl net.core.default_qdisc only affects new interfaces)
    expected_qdisc = exp.get("qdisc")
    mq_root = exp.get("mq_root")
    qdisc_parsed = parse_tc_qdisc("", strict=True)
    tc_output = ""
    expected_tx_queues = None
    error = None
    try:
        r_tc = await _ssh.run(
            host, f"tc qdisc show dev {shlex.quote(interface)} 2>&1", mutating=False
        )
        tc_output = r_tc.stdout.strip()
        if r_tc.exit_code:
            raise ValueError(f"tc qdisc show failed: {_qdisc_command_error(r_tc)}")
        qdisc_parsed = parse_tc_qdisc(tc_output, strict=True)
        if "hook_records" in exp:
            _verify_hook_records(exp["hook_records"], qdisc_parsed["hook_records"])
        if "hooks" in exp and qdisc_parsed["hooks"] != exp["hooks"]:
            raise ValueError(
                f"expected hooks {exp['hooks']}, saw {qdisc_parsed['hooks']}"
            )
        if mq_root is not None:
            if not isinstance(mq_root, dict):
                raise ValueError(
                    "expected mq_root to contain the applied root_handle, leaf_count and hooks"
                )
            expected_tx_queues = mq_root.get("leaf_count")
            if type(expected_tx_queues) is not int or expected_tx_queues < 1:
                raise ValueError("expected mq_root.leaf_count to be a positive integer")
            if qdisc_parsed["root"] != "mq":
                raise ValueError(f"expected mq root, saw {qdisc_parsed['root']}")
            handle = mq_root.get("root_handle")
            if handle is None:
                raise ValueError("expected mq_root.root_handle from the apply readback")
            if qdisc_parsed["root_handle"] != handle:
                raise ValueError(
                    f"expected mq {handle}, saw mq {qdisc_parsed['root_handle']}"
                )
            if expected_qdisc is None:
                raise ValueError("expected qdisc alongside mq_root")
            if "hooks" not in mq_root:
                raise ValueError("expected mq_root.hooks from the apply readback")
            if qdisc_parsed["hooks"] != mq_root["hooks"]:
                raise ValueError(
                    f"expected hooks {mq_root['hooks']}, saw {qdisc_parsed['hooks']}"
                )
        if qdisc_parsed["root"] == "mq":
            live = await _tx_queue_count(host, interface)
            if expected_tx_queues is None:
                expected_tx_queues = live
            _check_mq_parents(qdisc_parsed, live, expected_tx_queues)
            if qdisc_parsed["leaf_count"] != expected_tx_queues:
                raise ValueError("unexpected descendants under mq queue parents")
            if expected_qdisc is not None:
                _check_mq_leaf_kinds(qdisc_parsed, expected_qdisc)
    except Exception as exc:
        error = _qdisc_diagnostic(str(exc) or type(exc).__name__)
    kinds = effective_qdisc_kinds(qdisc_parsed)
    qdisc_ok = error is None and (expected_qdisc is None or kinds == [expected_qdisc])
    summary = _qdisc_result(qdisc_parsed)
    effective = summary["effective"]
    all_ok = all_ok and qdisc_ok
    actual_qdisc = effective[0] if len(effective) == 1 else effective or None
    checks["qdisc"] = {
        **summary,
        "interface": interface,
        "actual": actual_qdisc,
        "expected_tx_queues": expected_tx_queues,
        "expected": expected_qdisc,
        "ok": qdisc_ok,
        "tc_output": _qdisc_diagnostic(tc_output),
        **({"error": error} if error else {}),
    }

    # Interrupt coalescing: only compare keys the ticket declared. Drivers
    # can report n/a, which cannot prove a requested numeric value.
    expected_coalesce = exp.get("coalesce")
    if expected_coalesce is not None:
        r_c = await _ssh.run(
            host, f"ethtool -c {shlex.quote(interface)} 2>&1", mutating=False
        )
        if r_c.exit_code != 0:
            checks["coalesce"] = {
                "expected": expected_coalesce,
                "error": _qdisc_diagnostic(f"ethtool -c failed: {r_c.stdout.strip()}"),
                "ok": False,
            }
            all_ok = False
        else:
            coalesce_actual = parse_ethtool_coalesce(r_c.stdout)
            values = coalesce_actual["values"]
            reported = {}
            mismatches = []
            not_applicable = []
            for key, want in expected_coalesce.items():
                have = values.get(key)
                reported[key] = (
                    _qdisc_diagnostic(have) if isinstance(have, str) else have
                )
                if have == "n/a":
                    not_applicable.append(key)
                    if want == "n/a":
                        continue
                want_value = (
                    ("on" if want else "off") if isinstance(want, bool) else want
                )
                if have != want_value:
                    mismatches.append(
                        {"key": key, "expected": want_value, "actual": reported[key]}
                    )
            coalesce_ok = not mismatches
            all_ok = all_ok and coalesce_ok
            checks["coalesce"] = {
                "expected": expected_coalesce,
                "actual": reported,
                "mismatches": mismatches,
                "not_applicable": not_applicable,
                "ok": coalesce_ok,
            }

    # TX packet steering (XPS): compare decoded CPU lists per queue.
    expected_xps = exp.get("xps")
    possible = set()
    if expected_xps is not None or "irq_cpus" in exp:
        possible = await _possible_cpu_set(host)
    if expected_xps is not None:
        exposed = set(await _tx_queues(host, interface))
        xps_actual, xps_malformed_lines, _, read_rc = await _read_xps(
            host, interface, possible
        )
        xps_readback_error = None
        if not possible:
            xps_readback_error = "could not determine host possible CPU set"
        elif read_rc:
            xps_readback_error = f"XPS queue mask read failed (exit status {read_rc})"
        elif xps_malformed_lines or not xps_actual:
            xps_readback_error = (
                "incomplete xps queue readback "
                f"({xps_malformed_lines} malformed line(s))"
            )
        if xps_malformed_lines:
            warnings.append(
                f"{xps_malformed_lines} malformed xps readback line(s) skipped"
            )
        wanted_by_queue = {int(queue): cpus for queue, cpus in expected_xps.items()}
        xps_mismatches = []
        seen_queues = set()
        for item in xps_actual:
            queue = item["queue"]
            if queue in seen_queues:
                xps_readback_error = (
                    xps_readback_error or f"duplicate queue {queue} in xps readback"
                )
            seen_queues.add(queue)
            expected_cpus = wanted_by_queue.get(queue, [])
            if item["cpus"] != expected_cpus:
                xps_mismatches.append(
                    {
                        "queue": queue,
                        "expected": expected_cpus,
                        "actual": item["cpus"],
                    }
                )
        if not exposed:
            xps_readback_error = xps_readback_error or "could not enumerate TX queues"
        elif exposed != seen_queues:
            xps_readback_error = (
                xps_readback_error
                or f"TX queue inventory {sorted(exposed)} differs from readback {sorted(seen_queues)}"
            )
        for queue, expected_cpus in wanted_by_queue.items():
            if queue not in seen_queues:
                xps_readback_error = (
                    xps_readback_error or f"queue {queue} missing from xps readback"
                )
                xps_mismatches.append(
                    {"queue": queue, "expected": expected_cpus, "actual": None}
                )
        xps_ok = not xps_mismatches and xps_readback_error is None
        all_ok = all_ok and xps_ok
        checks["xps"] = {
            "expected": expected_xps,
            "actual": xps_actual,
            "mismatches": xps_mismatches,
            "malformed_lines": xps_malformed_lines,
            "readback_error": xps_readback_error,
            "unlisted_queues_expect_empty": True,
            "ok": xps_ok,
        }

    # NIC channel count
    r = await _ssh.run(
        host, f"ethtool -l {shlex.quote(interface)} 2>&1", mutating=False
    )
    channel_info = parse_ethtool_channels(r.stdout)
    actual_channels: int | None = channel_info.get("combined", {}).get("current")
    if actual_channels is None:
        rx_channels = channel_info.get("rx", {}).get("current")
        tx_channels = channel_info.get("tx", {}).get("current")
        if rx_channels is not None and tx_channels is not None:
            actual_channels = rx_channels + tx_channels
    expected_channels = exp.get("channels")
    ch_ok = (expected_channels is None) or (actual_channels == expected_channels)
    all_ok = all_ok and ch_ok
    checks["channels"] = {
        "actual": actual_channels,
        "expected": expected_channels,
        "ok": ch_ok,
    }

    # MTU and IPv4 address are part of the required interface gate when the
    # ticket asks for either. Compare live kernel state and preserve CIDRs so a
    # prefix mismatch cannot pass. Profile persistence is audited separately.
    expected_mtu = exp.get("mtu")
    if expected_mtu is not None:
        r_link = await _ssh.run(
            host,
            f"ip link show dev {shlex.quote(interface)} 2>/dev/null",
            mutating=False,
        )
        mtu_match = re.search(r"mtu (\d+)", r_link.stdout)
        actual_mtu = int(mtu_match.group(1)) if mtu_match else None
        try:
            expected_mtu_value = int(expected_mtu)
        except (TypeError, ValueError):
            expected_mtu_value = None
        mtu_ok = actual_mtu is not None and actual_mtu == expected_mtu_value
        all_ok = all_ok and mtu_ok
        checks["mtu"] = {
            "actual": actual_mtu,
            "expected": expected_mtu,
            "ok": mtu_ok,
        }

    expected_ip = exp.get("ip")
    if expected_ip is not None:
        r_addr = await _ssh.run(
            host,
            f"ip addr show dev {shlex.quote(interface)} 2>/dev/null",
            mutating=False,
        )
        actual_interfaces = [
            fields[1]
            for line in r_addr.stdout.splitlines()
            if (fields := line.split())
            and fields[0] in ("inet", "inet6")
            and len(fields) > 1
        ]
        actual_ips = [interface.split("/", 1)[0] for interface in actual_interfaces]
        ip_ok = any(
            _ip_interface_matches(expected_ip, interface)
            for interface in actual_interfaces
        )
        all_ok = all_ok and ip_ok
        checks["ip"] = {
            "actual": actual_ips,
            "actual_interfaces": actual_interfaces,
            "expected": expected_ip,
            "ok": ip_ok,
        }

    # A test interface that comes back from a reboot up but unaddressed makes
    # the next benchmark hang instead of fail. require_address turns that into
    # an immediate, explicit failure (#1447).
    if exp.get("require_address"):
        r_all = await _ssh.run(
            host,
            f"ip -o addr show dev {shlex.quote(interface)} 2>/dev/null",
            mutating=False,
        )
        live_addresses = []
        for line in r_all.stdout.splitlines():
            fields = line.split()
            for family in ("inet", "inet6"):
                if family in fields:
                    index = fields.index(family)
                    if index + 1 < len(fields):
                        live_addresses.append(fields[index + 1])
                    break
        address_ok = bool(live_addresses)
        all_ok = all_ok and address_ok
        checks["address"] = {
            "interface": interface,
            "actual": live_addresses,
            "require_address": True,
            "expected": True,
            "ok": address_ok,
        }

    # IRQ affinity — verify every assigned IRQ, not just one. `msi_irqs`
    # discovery (via _discover_irqs) works for drivers that don't put the
    # interface name in /proc/interrupts (e.g. mlx5).
    irq_name_pattern = exp.get("irq_name_pattern") or ""
    pattern_error = _validate_name_pattern(irq_name_pattern)
    if irq_name_pattern and not pattern_error:
        irq_numbers, _resolved_pci = await _discover_irqs(
            host, interface=interface, name_pattern=irq_name_pattern
        )
    else:
        irq_numbers, _resolved_pci = await _discover_irqs(host, interface=interface)
    _resolved_pci, all_irq_vectors = await _irq_name_table(
        host,
        interface=interface,
        pci=_resolved_pci,
    )
    excluded_vectors: list[dict[str, Any]] = []
    irq_vectors = all_irq_vectors
    if irq_name_pattern and not pattern_error:
        try:
            compiled_pattern = re.compile(irq_name_pattern)
        except re.error:
            compiled_pattern = None
        if compiled_pattern is not None:
            irq_vectors = [
                vector
                for vector in all_irq_vectors
                if _name_pattern_matches(compiled_pattern, str(vector.get("name", "")))
            ]
            excluded_vectors = [
                vector
                for vector in all_irq_vectors
                if not _name_pattern_matches(
                    compiled_pattern, str(vector.get("name", ""))
                )
            ]
    irq_names = {int(vector["irq"]): vector["name"] for vector in irq_vectors}

    irq_ok = True
    irq_check: dict = {"irq_numbers": irq_numbers}
    if irq_name_pattern:
        irq_check["name_pattern"] = irq_name_pattern
    if excluded_vectors:
        irq_check["excluded_vectors"] = [
            {"name": vector["name"], "irq": int(vector["irq"])}
            for vector in excluded_vectors
        ]
    if pattern_error:
        irq_check["contract_error"] = pattern_error
        irq_ok = False
    if irq_names:
        irq_check["vectors"] = [
            {"name": name, "irq": irq} for irq, name in sorted(irq_names.items())
        ]
    expected_assignments = exp.get("irq_assignments")
    declared_cpus_raw = exp.get("irq_cpus")
    declared_cpus: list[int] | None = None
    if declared_cpus_raw is not None:
        try:
            declared_cpus = _normalize_cpu_contract(declared_cpus_raw)
            if not possible or set(declared_cpus) - possible:
                raise ValueError(
                    "cannot prove declared IRQ CPUs belong to host possible CPU set"
                )
        except ValueError as exc:
            irq_check["contract_error"] = str(exc)
            irq_ok = False
        if not irq_numbers:
            irq_check["error"] = (
                "declared irq_cpus but no IRQs were discovered for the device"
            )
            irq_ok = False
    if irq_numbers:
        raw_affinities: dict[int, str] = {}
        affinities: dict[int, list[int]] = {}
        for irq in irq_numbers:
            ra = await _ssh.run(
                host, f"cat /proc/irq/{int(irq)}/smp_affinity_list 2>&1", mutating=False
            )
            raw_affinities[irq] = ra.stdout.strip()
            affinities[irq] = _parse_affinity_list(raw_affinities[irq])
        irq_check["cpu_affinity"] = raw_affinities
        if declared_cpus is not None:
            allowed = set(declared_cpus)
            irq_check["declared_cpus"] = declared_cpus
            out_of_range = []
            for irq, actual_cpus in affinities.items():
                outside = sorted(c for c in actual_cpus if c not in allowed)
                # An unparseable/empty affinity is just as bad as a widened
                # one: the IRQ is not provably inside the declared contract.
                if not actual_cpus or outside:
                    out_of_range.append(
                        {
                            "irq": irq,
                            "actual": raw_affinities[irq],
                            "outside_cpus": outside,
                        }
                    )
            irq_check["out_of_range"] = out_of_range
            irq_ok = irq_ok and not out_of_range
        if expected_assignments:
            mismatches = []
            for a in expected_assignments:
                irq = a.get("irq")
                exp_cpu = a.get("cpu")
                if exp_cpu not in affinities.get(irq, []):
                    mismatches.append(
                        {
                            "irq": irq,
                            "expected_cpu": exp_cpu,
                            "actual": raw_affinities.get(irq, ""),
                        }
                    )
            irq_check["expected_assignments"] = expected_assignments
            irq_check["mismatches"] = mismatches
            irq_ok = irq_ok and not mismatches
    elif expected_assignments:
        # Expected a pin, but the device exposes no IRQs to check against.
        irq_check["mismatches"] = [
            {"expected_cpu": a.get("cpu"), "actual": "no IRQs discovered"}
            for a in expected_assignments
        ]
        irq_ok = False

    if irq_name_pattern:
        irq_ok = irq_ok and bool(irq_numbers)
    if declared_cpus_raw is not None or expected_assignments or irq_name_pattern:
        irq_check["expected"] = {}
        if declared_cpus_raw is not None:
            irq_check["expected"]["irq_cpus"] = declared_cpus_raw
        if irq_name_pattern:
            irq_check["expected"]["irq_name_pattern"] = irq_name_pattern
        if expected_assignments:
            irq_check["expected"]["irq_assignments"] = expected_assignments
        irq_check["ok"] = irq_ok
        all_ok = all_ok and irq_ok
    checks["irq"] = irq_check

    # irqbalance status
    rib = await _ssh.run(host, "systemctl is-active irqbalance 2>&1", mutating=False)
    ib_active = rib.stdout.strip() == "active"
    expected_ib_mode = exp.get("irqbalance_mode")
    ib_check: dict = {"active": ib_active}
    if expected_ib_mode is not None:
        inactive = rib.stdout.strip() == "inactive" and rib.exit_code in (0, 3)
        ib_ok = (expected_ib_mode != "enable" and inactive) or (
            expected_ib_mode != "disable" and ib_active and rib.exit_code == 0
        )
        if expected_ib_mode in ("enable", "disable") and ib_ok:
            try:
                enabled = await _ssh.run(
                    host, "systemctl is-enabled irqbalance 2>&1", mutating=False
                )
                ib_check["enabled_state"] = enabled.stdout.strip()
                if expected_ib_mode == "disable":
                    ib_ok = enabled.exit_code in (0, 1) and ib_check[
                        "enabled_state"
                    ] in ("masked", "disabled")
                else:
                    ib_ok = enabled.exit_code == 0 and ib_check["enabled_state"] in (
                        "enabled",
                        "enabled-runtime",
                    )
                if not ib_ok:
                    ib_check["error"] = (
                        f"unit state {enabled.stdout.strip()!r} does not satisfy {expected_ib_mode}"
                    )
            except Exception as exc:
                ib_ok = False
                ib_check["error"] = f"could not read irqbalance enablement: {exc}"

        if expected_ib_mode in ("ban_irq", "ban_cpu"):
            ib_check["ban_proven"] = False
            try:
                pending = await _ssh.run(
                    host, f"test ! -e {_IRQBALANCE_SNAPSHOT}", mutating=False
                )
                if pending.exit_code:
                    raise ValueError(
                        f"could not confirm IRQ ban restoration; {_PENDING_IRQ_RECOVERY}"
                    )
                if expected_ib_mode == "ban_cpu":
                    if not declared_cpus:
                        raise ValueError("no IRQ CPU contract to verify")
                    config = await _ssh.run(
                        host, "cat /etc/sysconfig/irqbalance", mutating=False
                    )
                    if config.exit_code:
                        raise ValueError(
                            f"could not read irqbalance config: {_irqbalance_diagnostic(config.stderr) or config.exit_code}"
                        )
                    if not possible:
                        raise ValueError("could not determine host possible CPU set")
                    ib_check["possible_cpus"] = format_cpu_list(possible)
                    _validate_cpu_mask(_banned_cpu_mask(config.stdout) or 0, possible)
                    configured = _config_cpus(config.stdout)
                    _validate_ban_cpus(configured, possible)
                    ib_check["config_cpus"] = sorted(configured)
                    missing = set(declared_cpus) - configured
                    if missing:
                        raise ValueError(
                            f"irqbalance config does not cover CPUs {sorted(missing)}"
                        )
                    if inactive:
                        ib_check["ban_proven"] = True
                if ib_active and rib.exit_code == 0:
                    if expected_ib_mode == "ban_irq":
                        readback = await _ssh.run(
                            host, _irqbalance_socket_command(), mutating=False
                        )
                        if readback.exit_code or not all(
                            token.isascii() and token.isdecimal()
                            for token in readback.stdout.split()
                        ):
                            raise ValueError(
                                f"could not read banned IRQs from irqbalance socket: {_irqbalance_diagnostic(readback.stderr or readback.stdout)}"
                            )
                        banned = sorted(
                            {int(token) for token in readback.stdout.split()}
                        )
                        ib_check["banned_irqs"] = banned
                        required = irq_numbers
                    else:
                        readback = await _ssh.run(
                            host, _irqbalance_socket_command(setup=True), mutating=False
                        )
                        if readback.exit_code:
                            raise ValueError(
                                f"could not read BANNED mask from irqbalance socket: {_irqbalance_diagnostic(readback.stderr or readback.stdout)}"
                            )
                        mask = _effective_cpu_mask(readback.stdout, possible)
                        ib_check["effective_mask"] = mask
                        banned = sorted(_mask_cpus(mask))
                        if configured != set(banned):
                            warnings.append(
                                f"irqbalance config CPUs {sorted(configured)} differ from effective CPUs {banned}"
                            )
                        ib_check["banned_cpus"] = banned
                        required = declared_cpus
                    if not required:
                        raise ValueError("no IRQ pin target to verify")
                    missing = set(required).difference(banned)
                    if missing:
                        raise ValueError(
                            f"{expected_ib_mode} does not cover {sorted(missing)}"
                        )
                    ib_check["ban_proven"] = True
            except Exception as exc:
                ib_check["error"] = (
                    f"could not prove {expected_ib_mode}: {_irqbalance_diagnostic(str(exc))}"
                )
                ib_ok = False
        ib_check["actual"] = rib.stdout.strip()
        ib_check["expected"] = expected_ib_mode
        ib_check["ok"] = ib_ok
        all_ok = all_ok and ib_ok
    checks["irqbalance"] = ib_check

    element_values = {}
    if qdisc_ok and exp.keys() & QDISC_TOPOLOGY_KEYS:
        element_values.update(
            (key, value)
            for key, value in _qdisc_topology(qdisc_parsed).items()
            if key in exp
        )
    aliases = {
        "net.ipv4.tcp_congestion_control": "congestion_control",
        "address": "require_address",
        "irqbalance": "irqbalance_mode",
    }
    for name, check in checks.items():
        if check.get("expected") is None:
            continue
        if name == "irqbalance" and not check["ok"]:
            continue
        if name == "irq":
            element_values.update(check["expected"])
        else:
            # An exact address assertion is stronger than address presence.
            element_values.setdefault(aliases.get(name, name), check["expected"])
    supported = set(element_values) | {
        *QDISC_TOPOLOGY_KEYS,
        "require_address",
        "ip",
        "irq_assignments",
        "irqbalance_mode",
    }
    for key in sorted(exp.keys() - supported):
        warnings.append(f"unsupported tuning expectation: {key}")
        checks[f"unsupported:{key}"] = {"error": warnings[-1], "ok": False}
        all_ok = False

    if possible:
        element_values["possible_cpus"] = format_cpu_list(possible)
    if ib_check.get("ok") and expected_ib_mode in ("ban_irq", "ban_cpu"):
        element_values["irqbalance_state"] = ib_check["actual"]
        if expected_ib_mode == "ban_cpu":
            element_values["config_cpus"] = ib_check["config_cpus"]
        elif inactive:
            element_values["ban_proof"] = "not_applicable_inactive"
        if ib_active and ib_check["ban_proven"]:
            field = "banned_irqs" if expected_ib_mode == "ban_irq" else "banned_cpus"
            element_values[field] = ib_check[field]
    elif ib_check.get("ok") and expected_ib_mode in ("enable", "disable"):
        element_values["irqbalance_enabled_state"] = ib_check["enabled_state"]

    boot_id = await read_boot_id()
    if not boot_id or not boot_before_id or boot_id != boot_before_id:
        checks["boot_id"] = {
            "before": boot_before_id,
            "after": boot_id,
            "ok": False,
            "error": "could not confirm one boot across tuning verification",
        }
        all_ok = False
        boot_id = None

    return {
        "verified_elements": sorted(element_values),
        "element_values": element_values,
        "host": host,
        "interface": interface,
        "all_ok": all_ok,
        "checks": checks,
        "warnings": warnings,
        "boot_id": boot_id or None,
    }


async def _patch_tuning_fields(
    ticket_id: str, fields: dict[str, Any], **operations: Any
) -> dict:
    store_url = os.environ.get("STATE_STORE_URL", "http://localhost:8090")
    async with AuditedAsyncHTTPClient(
        timeout=10.0, headers=ticket_state_headers()
    ) as client:
        response = await client.patch(
            f"{store_url}/api/v1/tickets/{ticket_id}/fields",
            json={"fields": fields, **operations},
        )
        if response.status_code == 422:
            raise ValueError(response.json().get("detail", "invalid tuning update"))
        if response.status_code == 409:
            detail = response.json().get("detail")
            if (
                isinstance(detail, dict)
                and detail.get("field") in fields
                and "current" in detail
            ):
                return detail
        response.raise_for_status()
        return response.json()


async def _interface_exists(host: str, interface: str) -> bool:
    result = await _ssh.run(
        host, f"ip link show dev {shlex.quote(interface)}", timeout=5, mutating=False
    )
    return result.exit_code == 0


def _retain_applied_topology(interfaces: dict, previous: dict) -> dict:
    """Keep the last applied identity until a re-apply proves its replacement.

    The pre-apply declaration always retains the applied topology, including a
    preserved mq root. Only the in-memory expectation of an explicit flatten
    drops mq_root, and the verified evidence update is what later removes it
    from the durable contract. Dropping it here would launder an mq loss whose
    replacement never applied.
    """
    requested = dict(interfaces)
    for nic, entry in interfaces.items():
        old = previous.get("interfaces", {}).get(nic)
        if "qdisc" not in entry["elements"] or not isinstance(old, dict):
            continue
        prior = old.get("elements")
        if isinstance(prior, dict):
            topology = {k: prior[k] for k in prior.keys() & QDISC_TOPOLOGY_KEYS}
            requested[nic] = {**entry, "elements": {**entry["elements"], **topology}}
    return requested


async def _declare_tuning_interfaces(
    targets: dict[str, dict[str, dict]],
    *,
    source: str,
    reason: str,
    replace: bool,
    remove_interfaces: list[str] | None = None,
    warnings_by_host: dict[str, list[str]] | None = None,
    fields: dict | None = None,
    saved_revisions: dict[str, int] | None = None,
    resolved: dict[str, dict[str, dict]] | None = None,
) -> dict:
    ticket_id = os.environ.get("TICKET_ID", "").strip()
    try:
        if fields is None:
            fields = (
                (await fetch_ticket(ticket_id))["custom_fields"] if ticket_id else {}
            )
        declarations: dict[str, dict] = {}
        at = utc_timestamp()
        notes: dict[str, list[str]] = {}
        if not targets:
            raise ValueError(
                "declare at least one host and interface with verifiable settings"
            )
        for host, requested in targets.items():
            if not requested:
                raise ValueError(
                    f"{host}: declare at least one interface with verifiable settings"
                )
            key = canonical_host(host, fields)
            interfaces = declarations.setdefault(key, {})
            for iface, expected in requested.items():
                if iface in interfaces:
                    raise ValueError(f"{key}: duplicate interface {iface}")
                elements = dict(expected)
                notes.setdefault(key, []).extend(
                    f"{iface}: {k} has no readback (#1519)"
                    for k in UNVERIFIED_SETTINGS
                    if elements.pop(k, None) is not None
                )
                if dynamic_ip(elements.get("ip")):
                    del elements["ip"]
                    elements["require_address"] = True
                interfaces[iface] = {
                    "declared_at": at,
                    "source": source,
                    "elements": elements,
                }
            notes[key].extend((warnings_by_host or {}).get(host, []))
        previous = contract_records_by_host(fields)
        for host, interfaces in declarations.items():
            inherited = retained_interfaces(
                previous.get(host, {}).get("interfaces", {}),
                interfaces,
                replace=replace,
                remove=remove_interfaces or [],
                evidence=target_boot_evidence(fields, host),
            )
            validate_contract_interfaces({**inherited, **interfaces})
        for host, requested in targets.items():
            for iface in requested:
                if not await _interface_exists(host, iface):
                    raise ValueError(
                        f"{host}: interface {iface} missing or inaccessible (ip link show dev failed)"
                    )
        if ticket_id:
            updates = {
                contract_field(host): {
                    "version": 2,
                    "host": host,
                    "interfaces": interfaces,
                    "remove_interfaces": remove_interfaces or [],
                    "warnings": sorted(set(notes[host])),
                    "updated_at": at,
                    "updated_by": os.environ.get("AGENT_NAME")
                    or os.environ.get("AGENTIC_PERF_AGENT_NAME")
                    or "provisioning-agent",
                    "complete": True,
                    "reason": reason,
                    "replace": replace,
                }
                for host, interfaces in declarations.items()
            }
            versions = {
                contract_field(h): previous.get(h, {}).get("revision", 0)
                for h in declarations
            }
            for _ in range(len(updates) + 4):
                if source == "tune_hosts":
                    for host, interfaces in declarations.items():
                        updates[contract_field(host)]["interfaces"] = (
                            _retain_applied_topology(interfaces, previous.get(host, {}))
                        )
                response = await _patch_tuning_fields(
                    ticket_id, updates, expected_contract_versions=versions
                )
                if "field" not in response:
                    saved = response["custom_fields"]
                    if saved_revisions is not None:
                        saved_revisions.update(
                            (key, saved[key]["revision"]) for key in updates
                        )
                    if resolved is not None:
                        for host in declarations:
                            resolved[host] = saved[contract_field(host)]["interfaces"]
                    notes = {
                        host: saved[contract_field(host)].get("warnings", [])
                        for host in declarations
                    }
                    break
                key = response["field"]
                current = response["current"] or {}
                previous[updates[key]["host"]] = current
                versions[key] = current.get("revision", 0)
                # A concurrent declaration added targets outside our snapshot.
                updates[key]["replace"] = False
            else:
                raise ValueError("concurrent tuning declarations: retry")
    except Exception as exc:
        logger.warning("Could not record tuning contract for %s: %s", ticket_id, exc)
        return {"all_ok": False, "evidence_recorded": False, "error": str(exc)}
    warnings = [f"{h}: {w}" for h, messages in notes.items() for w in messages]
    return {"status": "ok", "warnings": warnings}


@mcp.tool()
@_resolve_host_references
async def declare_tuning_contract(
    host: str,
    interfaces: list[str] | dict[str, dict],
    reason: str,
    expected: dict[str, dict] | None = None,
    replace: bool = True,
    remove_interfaces: list[str] | None = None,
) -> str:
    """Declare every interface for a host in one audited update. Supply an interface-to-settings map or names with expected settings keyed by name. List renamed or retired NICs in remove_interfaces to drop even interfaces with passing target-boot evidence."""
    await _ensure_init()
    if not os.environ.get("TICKET_ID") or not reason.strip():
        raise ValueError("a ticket and reason are required")
    if isinstance(interfaces, list):
        if set(interfaces) != (expected or {}).keys():
            raise ValueError("expected must provide settings for every named interface")
        settings = expected or {}
    else:
        if expected is not None:
            raise ValueError("provide settings inside the interface map")
        settings = interfaces
    result = await _declare_tuning_interfaces(
        {host: settings},
        source="declare_tuning_contract",
        reason=reason,
        replace=replace,
        remove_interfaces=remove_interfaces,
    )
    return json.dumps(result)


async def _record_tuning_verification(
    result: dict[str, Any],
    expected: dict[str, Any] | None,
    *,
    applied_revisions: dict[str, int] | None = None,
) -> bool:
    """Append ticket evidence and, when present, the active kernel step's audit."""
    from agents.provisioning.kernel import (
        current_kernel_step,
        read_transition,
        write_transition,
    )

    ticket_id = os.environ.get("TICKET_ID", "").strip()
    if not ticket_id or not expected:
        return True
    host, interface = result["host"], result["interface"]
    try:
        ticket = await fetch_ticket(ticket_id)
        phase = ticket["status"]
        if phase != "awaiting_provision":
            result["evidence_recorded"] = False
            result["warnings"].append(
                f"Live verification only in {phase}; evidence is recorded during provisioning."
            )
            return True
        host = canonical_host(host, ticket["custom_fields"])
        record = make_tuning_verification(
            host,
            interface=interface,
            expected=expected,
            ok=result["all_ok"],
            verified_elements=result["verified_elements"],
            element_values=result["element_values"],
            failed=[
                name
                for name, check in result["checks"].items()
                if check.get("ok") is False
            ],
            boot_id=result["boot_id"],
        )
        key = evidence_field(host, interface)
        cf = ticket["custom_fields"]
        if applied_revisions is None:
            await _patch_tuning_fields(ticket_id, {}, append_evidence={key: record})
        else:
            # Bind enrichment to the pre-apply declaration. A stale apply must
            # never restore an interface that a concurrent declaration retired.
            field = contract_field(host)
            contract = cf[field]
            entry = contract["interfaces"][interface]
            update = {
                **{
                    k: contract[k]
                    for k in ("version", "host", "complete", "updated_by", "warnings")
                },
                "interfaces": {
                    interface: {**entry, "elements": contract_elements(expected)}
                },
                "replace": False,
                "updated_at": utc_timestamp(),
                "reason": "record applied qdisc topology",
            }
            response = await _patch_tuning_fields(
                ticket_id,
                {field: update},
                expected_contract_versions={field: applied_revisions[field]},
                append_evidence={key: record},
            )
            if "field" in response:
                raise ValueError("tuning declaration changed during apply")
            applied_revisions[field] = response["custom_fields"][field]["revision"]
    except Exception as exc:
        logger.warning("Could not record tuning verification for %s: %s", host, exc)
        result.update(all_ok=False, evidence_recorded=False)
        result["checks"]["evidence_recorded"] = {
            "ok": False,
            "error": "Topology contract write failed; retry tune_hosts."
            if applied_revisions is not None
            else "Evidence write failed; retry verification.",
        }
        return False
    result["evidence_recorded"] = True
    try:
        step = current_kernel_step(ticket)
        if step and (transition := read_transition(cf, step[0])):
            transition.setdefault("tuning_verifications", []).append(record)
            await write_transition(
                ticket_id,
                step[0],
                transition,
                authoritative_hosts=False,
                appended_verification=record,
            )
            result["transition_recorded"] = True
    except Exception as exc:
        logger.warning("Could not append transition verification for %s: %s", host, exc)
        result["transition_recorded"] = False
        result["warnings"].append(
            "Ticket evidence recorded, but the transition audit append failed."
        )
    return True


@mcp.tool()
@_resolve_host_references
async def verify_host_tuning(
    host: str,
    interface: str,
    expected: dict | None = None,
    user: str = "root",
    ssh_key_path: str = "",
) -> str:
    """Verify that host tuning and interface settings match expected values. Re-reads sysctl, live MTU/IP, ethtool channel count, IRQ CPU affinity, and irqbalance status. Returns pass/fail per parameter with actual values. Pass mtu and ip in expected when the ticket requires them. Call after tuning to confirm settings applied, and after benchmarks to detect drift (e.g. irqbalance overriding a pin mid-run).

    Declare the complete interface set with declare_tuning_contract before verification.

    Pass `expected["irq_cpus"]` with the CPU set/range the ticket declared
    (e.g. "192-207" or [192, ..., 207]). Every discovered IRQ's live affinity
    is then checked against that contract, and any IRQ touching a CPU outside
    it is listed under `checks["irq"]["out_of_range"]` with `all_ok=false`.
    Do not substitute the `assignments` that pin_irq returned as the
    expectation: that validates the tool against its own output and cannot
    catch a pin applied outside the contract.

    `expected["irq_assignments"]` is still supported for an exact per-IRQ
    check (e.g. [{"irq": 407, "cpu": 2}, ...]); each entry is checked against
    its assigned CPU. Pass both when you have the declared range.

    Pass `expected["irq_name_pattern"]` whenever the contract applies only to
    named vectors (for example completion vectors). Without that pattern,
    verification intentionally covers every IRQ discovered for the device, so
    async/eq or allocated-but-idle vectors outside the declared CPU range will
    fail.

    To verify a preserved mq root, pass `expected["mq_root"]` with the applied
    root_handle, leaf_count and hooks list, alongside the requested qdisc.
    For any root, pass the apply readback's hook_records in expected to verify
    each ingress or clsact hook's kind, handle and parent. If hook_records is
    omitted, mq_root.hooks checks only the kinds, so handle or parent drift can pass.

    Also supported: `expected["coalesce"]` (snake_case key -> value; fields the
    driver reports as n/a are listed as not_applicable and cannot prove a requested numeric value),
    `expected["xps"]` ([{"queue": N, "cpus": [...]}] or {queue: cpus}),
    `expected["require_address"]` (true fails when the interface has no live
    address, e.g. after a reboot), and per-element channel/qdisc checks. The
    IRQ check includes the vector `name` next to each number so results can be
    re-identified by name across boots, and per-queue qdisc leaves are checked
    on multiqueue devices instead of only the `mq` root."""
    await _ensure_init()
    try:
        result = await _verify_host_tuning_one(host, interface, expected)
    except ValueError as exc:
        return json.dumps({"evidence_recorded": False, "error": str(exc)})
    await _record_tuning_verification(result, expected)
    return json.dumps(result)


@mcp.tool()
@_resolve_host_references
async def tune_hosts(
    targets: list[TuneHostTarget],
    replace_contract: bool = True,
    remove_interfaces: list[str] | None = None,
) -> str:
    """Apply tuning to multiple hosts in one call. Runs tune_nic → tune_tcp → pin_irq → configure_xps (if requested) → disable_firewall (if requested) → verify_host_tuning for each interface. Hosts run concurrently. Interfaces within one host run sequentially so host-wide irqbalance state is applied and verified deterministically. Use this instead of calling individual tuning tools one host at a time — saves multiple iterations. Declare the complete interface set for each host. Set replace_contract=false to merge only the supplied interfaces. Use standalone irqbalance_mode=enable to start the service and enable it at boot. Always read general/host-tuning.md before calling this. Supply only fields in the target schema.

    preserve_multiqueue is a boolean that defaults to true, including when null.
    Qdisc requests require an interface. Invalid requests and unsafe layouts
    abort that target before mutation. To drop an unsafe queue, shrink channels
    in a separate call first, then apply the qdisc. NIC tuning can recreate
    queues, so the tool inspects the layout again before applying the qdisc.
    A qdisc failure skips the remaining steps, including final verification.
    By default an mq root is preserved, with one SSH replacement per TX queue
    (64–128 on some NICs). An interface with a declared mq root must still show
    that root, so drift fails before any mutation. Set
    preserve_multiqueue=False to deliberately flatten the hierarchy. False
    forms include false, 0, "false", "0", "no", "off".
    True forms include true, 1, "true", "1", "yes", "on".
    String values are case-insensitive.
    """
    await _ensure_init()

    # CPU discovery and interface existence checks use SSH. Check the whole
    # batch first so a later conflict cannot partially execute a request.
    try:
        global_targets: dict[str, dict[str, dict]] = {}
        flatten_targets: set[tuple[str, str]] = set()
        ticket_id = os.environ.get("TICKET_ID", "").strip()
        fields = (await fetch_ticket(ticket_id))["custom_fields"] if ticket_id else {}
        stored = contracts_by_host(fields)
        for target in targets:
            if target.get("qdisc") is not None:
                if not target.get("interface"):
                    raise ValueError(
                        "host-level qdisc verification requires an interface"
                    )
                _validate_tcp_qdisc(canonical_value("qdisc", target["qdisc"]))
                if not _parse_preserve_multiqueue(target.get("preserve_multiqueue")):
                    flatten_targets.add(
                        (
                            canonical_host(target["host"], fields),
                            target["interface"],
                        )
                    )
            pin_requested = target.get("pin_irq") or any(
                target.get(k) is not None
                for k in ("irq_cpus", "irq_numa_node", "irq_name_pattern")
            )
            if pin_requested and target.get("irqbalance_mode") == "enable":
                raise ValueError(
                    "irqbalance_mode=enable cannot be combined with IRQ pinning; use ban_irq, ban_cpu, or disable"
                )
            if not target.get("interface") or not target.get("host"):
                continue
            host = canonical_host(target["host"], fields)
            requested = global_targets.setdefault(host, {})
            if target["interface"] in requested:
                raise ValueError(f"{host}: duplicate interface {target['interface']}")
            requested[target["interface"]] = {
                key: target[key]
                for key in HOST_GLOBAL_KEYS
                if target.get(key) is not None
            }
            if pin_requested:
                requested[target["interface"]].setdefault("irqbalance_mode", "ban_irq")
        for host, requested in global_targets.items():
            inherited = retained_interfaces(
                stored.get(host, {}),
                requested,
                replace=replace_contract,
                remove=remove_interfaces or [],
                evidence=target_boot_evidence(fields, host),
            )
            validate_host_global_settings(
                {
                    **{nic: item["elements"] for nic, item in inherited.items()},
                    **requested,
                }
            )
    except Exception as exc:
        return json.dumps(
            {"evidence_recorded": False, "error": _qdisc_diagnostic(str(exc))}
        )

    declarations: dict[str, dict[str, dict]] = {}
    warnings_by_host: dict[str, list[str]] = {}
    for t in targets:
        unknown = t.keys() - TuneHostTarget.__annotations__.keys()
        if unknown:
            return json.dumps(
                {
                    "evidence_recorded": False,
                    "error": f"unknown tune_hosts target keys: {', '.join(sorted(unknown))}",
                }
            )
        host, iface = t.get("host"), t.get("interface")
        if not host or not iface:
            return json.dumps(
                {
                    "evidence_recorded": False,
                    "error": "tuning targets require a host and interface",
                }
            )
        if iface in declarations.setdefault(host, {}):
            return json.dumps(
                {
                    "evidence_recorded": False,
                    "error": f"{host}: duplicate interface {iface}",
                }
            )
        try:
            _validate_irq_expectations(t)
        except ValueError as exc:
            return json.dumps({"evidence_recorded": False, "error": str(exc)})
        expected = contract_elements(t)
        if "flow_steering_rules" in expected and not t.get(
            "flow_steering_clear_existing", True
        ):
            expected["flow_steering_rules"] = {
                "includes": expected["flow_steering_rules"]
            }
        if t.get("expected_ip") is not None:
            try:
                expected["ip"] = canonical_value("ip", t["expected_ip"])
            except ValueError:
                name = t["expected_ip"]
                if not isinstance(name, str) or not re.fullmatch(
                    r"(?=[\w.-]*[a-zA-Z])[\w-]+(?:\.[\w-]+)*\.?", name
                ):
                    return json.dumps(
                        {
                            "evidence_recorded": False,
                            "error": "expected_ip requires an IP address or hostname",
                        }
                    )
                expected.pop("ip", None)
                expected["require_address"] = True
        if "irq_cpus" not in expected and (
            t.get("pin_irq")
            or t.get("irq_numa_node") is not None
            or t.get("irq_name_pattern")
        ):
            cpus, _, errors = await _resolve_target_cpus(
                t["host"],
                t["interface"],
                t.get("irq_pci", ""),
                None,
                t.get("irq_numa_node"),
            )
            if errors:
                return json.dumps(
                    {"evidence_recorded": False, "error": ", ".join(errors)}
                )
            expected["irq_cpus"] = cpus
        try:
            possible = None
            if "irq_cpus" in expected:
                possible = await _validate_irq_cpu_availability(
                    host, _normalize_cpu_contract(expected["irq_cpus"])
                )
                expected.setdefault("irqbalance_mode", "ban_irq")
            if "xps" in expected:
                xps = canonical_value("xps", expected["xps"])
                if possible is None:
                    possible = await _read_irq_cpu_set(host, "possible")
                for queue, cpus in xps.items():
                    unavailable = sorted(set(cpus) - possible)
                    if unavailable:
                        raise ValueError(
                            f"XPS queue {queue} CPUs {unavailable} are not possible"
                        )
                expected["xps"] = xps
        except ValueError as exc:
            return json.dumps(
                {"evidence_recorded": False, "error": f"{host}/{iface}: {exc}"}
            )
        if (
            t.get("irqbalance_mode") in ("ban_irq", "ban_cpu")
            and "irq_cpus" not in expected
        ):
            return json.dumps(
                {
                    "evidence_recorded": False,
                    "error": f"{t['irqbalance_mode']} requires IRQ pinning; set pin_irq=true or supply irq_cpus.",
                }
            )
        notes = [
            f"{iface}: {k} has no readback (#1519)"
            for k in UNVERIFIED_SETTINGS
            if t.get(k) is not None
        ]
        if not expected and not notes and not t.get("disable_firewall"):
            return json.dumps(
                {
                    "evidence_recorded": False,
                    "error": f"{host}/{iface}: no tuning settings",
                }
            )
        warnings_by_host.setdefault(host, []).extend(notes)
        declarations[host][iface] = expected

    verifiable = {}
    for host, interfaces in declarations.items():
        for iface, expected in interfaces.items():
            if expected:
                verifiable.setdefault(host, {})[iface] = expected
            elif not await _interface_exists(host, iface):
                return json.dumps(
                    {
                        "evidence_recorded": False,
                        "error": f"{host}: interface {iface} missing or inaccessible",
                    }
                )

    saved_revisions: dict[str, int] = {}
    resolved: dict[str, dict[str, dict]] = {}
    declaration_warnings = []
    if verifiable or not targets or remove_interfaces:
        declaration = await _declare_tuning_interfaces(
            verifiable,
            source="tune_hosts",
            reason="apply requested host tuning",
            replace=replace_contract,
            remove_interfaces=remove_interfaces,
            warnings_by_host=warnings_by_host,
            saved_revisions=saved_revisions,
            fields=fields,
            resolved=resolved,
        )
        if declaration.get("error"):
            return json.dumps(declaration)
        declaration_warnings = declaration["warnings"]

    async def _tune_one(t: dict) -> dict:
        h = t.get("host", "")
        iface = t.get("interface", "")
        qdisc = t.get("qdisc")
        canonical = canonical_host(h, fields)
        flatten = (canonical, iface) in flatten_targets
        # Apply the same retention the declaration wrote, so the expectation
        # asserts the applied identity instead of only this target's settings.
        retained = (resolved.get(canonical, {}).get(iface) or {}).get("elements") or {}
        # A default-preserve target with a verified mq identity must fail before
        # mutation if the live root drifted, never replace it as a flatten.
        require_mq = (
            qdisc is not None
            and not flatten
            and isinstance(retained.get("mq_root"), dict)
        )
        tune_nic_requested = any(
            t.get(key) is not None
            for key in ("channels", "ring_rx", "ring_tx", "offloads", "coalesce")
        )
        try:
            if qdisc is not None and (tune_nic_requested or require_mq):
                preserve = _parse_preserve_multiqueue(t.get("preserve_multiqueue"))
                before, _, _ = await _inspect_qdisc_targets(
                    h, iface, preserve, require_mq=require_mq
                )
                require_mq = require_mq or before["root"] == "mq"
        except Exception as exc:
            error = _qdisc_diagnostic(str(exc) or type(exc).__name__)
            if isinstance(exc, _ProtectedQueueError) and t.get("channels") is not None:
                error += (
                    ". Preflight checks queues before changing channels. To drop an "
                    "unsafe queue, shrink channels in a separate call first, then apply the qdisc."
                )
            return {
                "host": h,
                "status": "error",
                "steps": [],
                "errors": [error],
            }
        expected = dict(retained or declarations[h][iface])
        steps = []
        errors = []

        if tune_nic_requested:
            r = await _tune_nic_one(
                host=h,
                interface=iface,
                channels=t.get("channels"),
                ring_rx=t.get("ring_rx"),
                ring_tx=t.get("ring_tx"),
                offloads=t.get("offloads"),
                coalesce=t.get("coalesce"),
            )
            steps.append({"tune_nic": r})
            if r.get("status") == "error":
                errors.extend(r.get("errors", []))

        if any(
            t.get(k) is not None
            for k in ("congestion_control", "qdisc", "rmem_max", "wmem_max")
        ):
            r = await _tune_tcp_one(
                host=h,
                interface=iface,
                congestion_control=t.get("congestion_control"),
                qdisc=qdisc,
                rmem_max=t.get("rmem_max"),
                wmem_max=t.get("wmem_max"),
                preserve_multiqueue=t.get("preserve_multiqueue"),
                require_mq=require_mq,
            )
            steps.append({"tune_tcp": r})
            if r.get("status") == "error":
                errors.extend(r.get("errors", []))
                if r["tc_qdisc"] and not r["tc_qdisc"]["ok"]:
                    return {
                        "host": h,
                        "status": "error",
                        "steps": steps,
                        "errors": errors,
                    }

            if qdisc is not None:
                expected["qdisc"] = qdisc
                expected.update(_qdisc_topology(r["tc_qdisc"]))
                if flatten and r["tc_qdisc"].get("root") != "mq":
                    # Only an explicit flatten retires the preserved identity.
                    # The verified evidence update persists the drop; a
                    # default-preserve re-apply keeps asserting mq.
                    expected.pop("mq_root", None)

        # Flow steering — must run after tune_nic, before pin_irq
        if t.get("flow_steering_rules") is not None:
            r = await _configure_flow_steering_one(
                host=h,
                interface=iface,
                rules=t["flow_steering_rules"],
                clear_existing=t.get("flow_steering_clear_existing", True),
            )
            steps.append({"configure_flow_steering": r})
            if r.get("status") == "error":
                errors.extend(r.get("errors", []))

        pin_irq_result = None
        if "irq_cpus" in declarations[h][iface]:
            pin_irq_result = await _pin_irq_one(
                host=h,
                interface=iface,
                pci=t.get("irq_pci", ""),
                cpus=t.get("irq_cpus"),
                numa_node=t.get("irq_numa_node"),
                irqbalance_mode=declarations[h][iface]["irqbalance_mode"],
                name_pattern=t.get("irq_name_pattern", ""),
            )
            steps.append({"pin_irq": pin_irq_result})
            if pin_irq_result.get("status") == "error":
                errors.extend(pin_irq_result.get("errors", []))

        elif t.get("irqbalance_mode") is not None:
            r = await _set_irqbalance_service(h, t["irqbalance_mode"])
            steps.append({"irqbalance": r})
            errors.extend(r.get("errors", []))

        # XPS depends on the queue count (set by tune_nic) and is wiped by a
        # channel change, so it is applied after the pin and before traffic.
        if t.get("xps") is not None:
            r = await _configure_xps_one(
                host=h,
                interface=iface,
                mapping=[
                    {"queue": int(queue), "cpus": cpus}
                    for queue, cpus in declarations[h][iface]["xps"].items()
                ],
                workload_cpus=t.get("xps_workload_cpus"),
            )
            steps.append({"configure_xps": r})
            if r.get("status") == "error":
                errors.extend(r.get("errors", []))

        if t.get("mtu") is not None:
            r = await _nm_set_mtu_one(host=h, interface=iface, mtu=t["mtu"])
            steps.append({"nm_set_mtu": r})
            if r.get("status") == "error":
                errors.append(r.get("error", "nm_set_mtu failed"))

        if t.get("disable_firewall"):
            r_json = await disable_firewall(host=h)
            r = json.loads(r_json)
            steps.append({"disable_firewall": r})
            if r.get("status") == "error":
                errors.extend(r.get("errors", []))

        warnings = [
            f"{key} has no readback (#1519)"
            for key in UNVERIFIED_SETTINGS
            if t.get(key) is not None
        ]
        if pin_irq_result and pin_irq_result.get("assignments"):
            expected["irq_assignments"] = pin_irq_result["assignments"]
        if expected:
            r = await _verify_host_tuning_one(
                host=h, interface=iface, expected=expected
            )
            qdisc_verified = qdisc is not None and r["checks"]["qdisc"]["ok"]
            if pin_irq_result and pin_irq_result.get("status") == "error":
                r["all_ok"] = False
                r.setdefault("checks", {})["pin_irq"] = {
                    "ok": False,
                    "errors": pin_irq_result.get("errors") or ["IRQ pin failed"],
                }
            steps.append({"verify": r})
            await _record_tuning_verification(
                r,
                expected,
                applied_revisions=saved_revisions if qdisc_verified else None,
            )
            if not r.get("all_ok"):
                errors.append(f"Verification failed: {r.get('checks', {})}")

        return {
            "host": h,
            "status": "error" if errors else "ok",
            "steps": steps,
            "warnings": warnings,
            "errors": errors,
        }

    # Socket and sysconfig ban updates read, merge, and write host-wide state.
    # Keep their apply + verification ordered on each canonical host.
    groups: dict[str, list[int]] = {}
    for index, target in enumerate(targets):
        groups.setdefault(canonical_host(target["host"], fields), []).append(index)

    async def tune_group(indices: list[int]) -> list[tuple[int, dict | Exception]]:
        completed = []
        for index in indices:
            try:
                result = await _tune_one(targets[index])
            except Exception as exc:
                completed.append((index, exc))
            else:
                completed.append((index, result))
        return completed

    batches = await asyncio.gather(
        *(tune_group(indices) for indices in groups.values())
    )
    raw = [result for _, result in sorted(pair for batch in batches for pair in batch)]
    results: dict[str, dict] = {}
    for target, result in zip(targets, raw):
        host = target["host"]
        if isinstance(result, Exception):
            result = {
                "status": "error",
                "steps": [],
                "warnings": [],
                "errors": [str(result)],
            }
        summary = results.setdefault(
            host,
            {
                "host": host,
                "status": "ok",
                "steps": [],
                "warnings": [],
                "errors": [],
                "interfaces": {},
            },
        )
        summary["interfaces"][target["interface"]] = result["status"]
        if result["status"] == "error":
            summary["status"] = "error"
        for field in ("steps", "errors", "warnings"):
            summary[field].extend(result.get(field, []))

    success = sum(1 for r in results.values() if r.get("status") == "ok")
    return json.dumps(
        {
            **(
                {"evidence_recorded": False}
                if any(
                    step.get("verify", {}).get("evidence_recorded") is False
                    for target in raw
                    if isinstance(target, dict)
                    for step in target["steps"]
                )
                else {}
            ),
            "warnings": declaration_warnings,
            "results": results,
            "summary": (
                f"{len(results)} host(s): {success} ok, {len(results) - success} failed"
            ),
        }
    )


async def _nm_find_connection(host: str, interface: str) -> str:
    """Return the NM connection name that owns the interface, or the interface name."""
    r = await _ssh.run(
        host,
        f"nmcli -t -f NAME,DEVICE connection show --active 2>/dev/null"
        f" | grep -E {shlex.quote(':' + re.escape(interface) + '$')} | cut -d: -f1",
    )
    name = r.stdout.strip()
    return name if name else interface


async def _nm_set_mtu_one(host: str, interface: str, mtu: int) -> dict:
    conn = await _nm_find_connection(host, interface)
    r_before = await _ssh.run(
        host,
        f"ip link show dev {shlex.quote(interface)} 2>/dev/null | grep -o 'mtu [0-9]*'",
    )
    before_mtu = r_before.stdout.strip()

    r = await _ssh.run(
        host,
        f"nmcli connection modify {shlex.quote(conn)} 802-3-ethernet.mtu {mtu} 2>&1"
        f" && nmcli connection up {shlex.quote(conn)} 2>&1",
    )
    if r.exit_code != 0:
        return {
            "host": host,
            "interface": interface,
            "status": "error",
            "error": r.stdout.strip(),
        }

    r_after = await _ssh.run(
        host,
        f"ip link show dev {shlex.quote(interface)} 2>/dev/null | grep -o 'mtu [0-9]*'",
    )
    after_mtu = r_after.stdout.strip()
    actual = int(after_mtu.split()[-1]) if after_mtu else None
    return {
        "host": host,
        "interface": interface,
        "connection": conn,
        "before": before_mtu,
        "after": after_mtu,
        "status": "ok" if actual == mtu else "error",
        "ok": actual == mtu,
    }


@mcp.tool()
@_resolve_host_references
async def nm_set_mtu(host: str, interface: str, mtu: int, user: str = "root") -> str:
    """Set the MTU on a network interface persistently via NetworkManager. Using 'ip link set mtu' is NOT persistent — NM overrides it on connection events. This tool modifies the NM connection profile and brings it up. Read skills/general/network-manager.md before calling. MTU 9000 requires end-to-end switch support — do not set it unless the user explicitly requests jumbo frames."""
    await _ensure_init()
    return json.dumps(await _nm_set_mtu_one(host, interface, mtu))


@mcp.tool()
@_resolve_host_references
async def nm_set_ip(
    host: str,
    interface: str,
    ip_cidr: str,
    gateway: str | None = None,
    dns: str | None = None,
    user: str = "root",
) -> str:
    """Configure a static IP address on an interface via NetworkManager. Used when a ticket requests a private test network. Modifies the NM connection profile and brings it up."""
    await _ensure_init()
    conn = await _nm_find_connection(host, interface)
    cmds = [
        f"nmcli connection modify {shlex.quote(conn)} ipv4.method manual "
        f"ipv4.addresses {shlex.quote(ip_cidr)}",
    ]
    if gateway:
        cmds.append(
            f"nmcli connection modify {shlex.quote(conn)} "
            f"ipv4.gateway {shlex.quote(gateway)}"
        )
    if dns:
        cmds.append(
            f"nmcli connection modify {shlex.quote(conn)} ipv4.dns {shlex.quote(dns)}"
        )
    cmds.append(f"nmcli connection up {shlex.quote(conn)}")

    errors = []
    for cmd in cmds:
        r = await _ssh.run(host, cmd + " 2>&1")
        if r.exit_code != 0:
            errors.append(r.stdout.strip())

    r_verify = await _ssh.run(
        host, f"ip addr show dev {shlex.quote(interface)} 2>/dev/null | grep 'inet '"
    )
    return json.dumps(
        {
            "host": host,
            "interface": interface,
            "connection": conn,
            "ip_cidr": ip_cidr,
            "gateway": gateway,
            "live_addresses": r_verify.stdout.strip(),
            "status": "error" if errors else "ok",
            "errors": errors,
        }
    )


@mcp.tool()
@_resolve_host_references
async def nm_set_dhcp(host: str, interface: str, user: str = "root") -> str:
    """Switch an interface to DHCP via NetworkManager."""
    await _ensure_init()
    conn = await _nm_find_connection(host, interface)
    r = await _ssh.run(
        host,
        f"nmcli connection modify {shlex.quote(conn)} ipv4.method auto "
        f"ipv4.addresses '' ipv4.gateway '' 2>&1"
        f" && nmcli connection up {shlex.quote(conn)} 2>&1",
    )
    return json.dumps(
        {
            "host": host,
            "interface": interface,
            "connection": conn,
            "status": "ok" if r.exit_code == 0 else "error",
            "output": r.stdout.strip(),
        }
    )


@mcp.tool()
@_resolve_host_references
async def nm_show_connection(host: str, interface: str, user: str = "root") -> str:
    """Show the current NetworkManager connection profile for an interface. Returns IP method, addresses, MTU, and connection name. Use this to audit actual interface configuration before a benchmark."""
    await _ensure_init()
    conn = await _nm_find_connection(host, interface)
    r = await _ssh.run(
        host,
        f"nmcli connection show {shlex.quote(conn)} 2>/dev/null"
        f" | grep -E 'ipv4\\.method|ipv4\\.addresses|802-3-ethernet\\.mtu|GENERAL\\.STATE'",
    )
    live = await _ssh.run(
        host,
        f"ip link show dev {shlex.quote(interface)} 2>/dev/null | grep -o 'mtu [0-9]*';"
        f" ip addr show dev {shlex.quote(interface)} 2>/dev/null | grep 'inet '",
    )
    return json.dumps(
        {
            "host": host,
            "interface": interface,
            "connection": conn,
            "profile": r.stdout.strip(),
            "live": live.stdout.strip(),
        }
    )


def _parse_dhcp_records(stdout: str) -> dict[str, tuple[int, str]]:
    """Read TAG command_rc base64_rc payload records terminated by DONE."""
    malformed = "malformed DHCP probe output"
    lines = stdout.rstrip("\n").split("\n")
    if lines[-1] != "DONE":
        raise ValueError(malformed)
    tags = {"CONN", "UUID", "METHOD", "LEASE", "LIFE"}
    records: dict[str, tuple[int, str]] = {}
    for line in lines[:-1]:
        fields = line.split(" ", 3)
        if len(fields) != 4:
            raise ValueError(malformed)
        tag, rc_text, b64_rc_text, payload = fields
        if (
            tag not in tags
            or tag in records
            or not all(
                re.fullmatch(r"-?[0-9]+", token) for token in (rc_text, b64_rc_text)
            )
        ):
            raise ValueError(malformed)
        try:
            rc, b64_rc = int(rc_text), int(b64_rc_text)
        except ValueError as exc:
            raise ValueError(malformed) from exc
        if b64_rc:
            raise ValueError(f"{tag} base64 encoding failed (exit {b64_rc})")
        try:
            records[tag] = (
                rc,
                base64.b64decode(payload, validate=True).decode("utf-8", "replace"),
            )
        except ValueError as exc:
            raise ValueError(malformed) from exc
    if records.keys() != tags:
        raise ValueError(malformed)
    return records


def _ip_device_name(output: str, interface: str) -> str | None:
    """Resolve a single iproute2 device header, including peer and altname forms."""
    headers = re.findall(r"(?m)^\d+: (\S+): ", output)
    if len(headers) != 1:
        return None
    primary = headers[0].split("@", 1)[0]
    if interface == primary or interface in re.findall(
        r"(?m)^[ \t]+altname[ \t]+(\S+)[ \t]*$", output
    ):
        return primary
    return None


def _nm_live_lease(lease: str, addresses: str, device: str) -> tuple[dict, dict | None]:
    required = ("ip_address", "subnet_mask", "dhcp_lease_time")
    options: dict[str, str] = {}
    for option in re.split(r"[|\n]", lease):
        key, sep, value = option.partition("=")
        key = key.strip()
        if key in required:
            if key in options:
                raise ValueError(f"duplicate DHCP4 {key}")
            if not sep:
                raise ValueError(f"malformed DHCP4 {key}")
            options[key] = value.strip()
    for key in required:
        if key not in options:
            raise ValueError(f"missing DHCP4 {key}")
    try:
        leased_ip = ipaddress.IPv4Address(options["ip_address"])
    except ValueError as exc:
        raise ValueError("invalid DHCP4 ip_address") from exc
    try:
        mask = ipaddress.IPv4Address(options["subnet_mask"])
        leased_address = ipaddress.IPv4Interface((leased_ip, str(mask)))
    except ValueError as exc:
        raise ValueError("invalid DHCP4 subnet_mask") from exc
    # IPv4Interface also accepts inverse masks. DHCP supplies a netmask.
    if leased_address.netmask != mask:
        raise ValueError("invalid DHCP4 subnet_mask")

    duration = options["dhcp_lease_time"].lower()
    lease_seconds = None
    if duration not in {"0", "infinite", "infinity", "4294967295", "0xffffffff"}:
        if not re.fullmatch(r"[0-9]{1,10}", duration):
            raise ValueError("invalid DHCP4 dhcp_lease_time")
        lease_seconds = int(duration)
        if not 0 < lease_seconds < 0xFFFFFFFF:
            raise ValueError("invalid DHCP4 dhcp_lease_time")
    lease_details = {
        "ip_address": str(leased_ip),
        "subnet_mask": str(mask),
        "prefix_length": leased_address.network.prefixlen,
        "dhcp_lease_time": options["dhcp_lease_time"],
        "infinite": lease_seconds is None,
    }
    lines = addresses.splitlines()
    for address, lifetime in zip(lines, lines[1:]):
        fields = address.split()
        if len(fields) < 3 or fields[0] != "inet":
            continue
        # ip prints the optional address label after the flags.
        flags = fields[2:-1] if fields[-1] == device else fields[2:]
        try:
            live_address = ipaddress.IPv4Interface(fields[1])
            prefix_matches = live_address.network == leased_address.network
            peer = None
            if fields[2] == "peer":
                if len(fields) < 4 or "/" not in fields[3]:
                    continue
                peer = ipaddress.IPv4Interface(fields[3])
                peer_prefix = peer.network.prefixlen
                # A /32 peer is a host route. With no explicit local prefix,
                # the lease supplies the subnet mask for the local address.
                if "/" not in fields[1]:
                    prefix_matches = peer_prefix == 32
                prefix_matches |= peer_prefix == leased_address.network.prefixlen
        except ValueError:
            continue
        tokens = lifetime.split()
        if (
            live_address.ip != leased_ip
            or not prefix_matches
            or tokens[:1] != ["valid_lft"]
            or len(tokens) < 2
        ):
            continue
        valid_lft = tokens[1]
        if lease_seconds is None:
            lifetime_matches = valid_lft == "forever"
        else:
            lifetime_matches = (
                "dynamic" in flags
                and re.fullmatch(r"[1-9][0-9]{0,9}sec", valid_lft) is not None
                and int(valid_lft[:-3]) <= lease_seconds
            )
        if lifetime_matches:
            return lease_details, {
                "address": fields[1],
                "peer": str(peer) if peer else None,
                "valid_lft": valid_lft,
                "dynamic": "dynamic" in flags,
            }
    return lease_details, None


def _nm_dhcp_probe(q_interface: str) -> str:
    # Encoding each value separately keeps multiline profile names and lease
    # options from being interpreted as records.
    return f"""command -v nmcli >/dev/null 2>&1 || {{ printf 'NMCLI_UNAVAILABLE\\nDONE\\n'; exit 0; }}
command -v base64 >/dev/null 2>&1 || {{ printf 'B64_UNAVAILABLE\\nDONE\\n'; exit 0; }}
emit() {{
    payload=$(printf '%s' "$3" | base64 -w0)
    payload_rc=$?
    printf '%s %s %s %s\\n' "$1" "$2" "$payload_rc" "$payload"
}}
conn=$(nmcli -g GENERAL.CONNECTION device show {q_interface} 2>/dev/null)
emit CONN "$?" "$conn"
uuid=$(nmcli -g GENERAL.CON-UUID device show {q_interface} 2>/dev/null)
emit UUID "$?" "$uuid"
method=$(nmcli -g ipv4.method connection show uuid "$uuid" 2>/dev/null)
emit METHOD "$?" "$method"
lease=$(nmcli -g DHCP4.OPTION device show {q_interface} 2>/dev/null)
emit LEASE "$?" "$lease"
life_out=$(ip -4 addr show dev {q_interface} 2>/dev/null)
life_rc=$?
emit LIFE "$life_rc" "$life_out"
printf 'DONE\\n'"""


def _nm_dhcp_check(result: SSHResult, interface: str) -> dict:
    conn_name = conn_uuid = method = ""
    lease_details = matched_address = None
    error = None
    if result.exit_code != 0:
        error = f"DHCP probe failed (exit {result.exit_code})"
    elif result.stdout.rstrip("\n") == "NMCLI_UNAVAILABLE\nDONE":
        error = "nmcli is not available on the host"
    elif result.stdout.rstrip("\n") == "B64_UNAVAILABLE\nDONE":
        error = "base64 is not available on the host"
    else:
        try:
            records = _parse_dhcp_records(result.stdout)
        except ValueError as exc:
            error = str(exc)
        else:
            conn_rc, conn_name = records["CONN"]
            uuid_rc, raw_uuid = records["UUID"]
            if not uuid_rc and re.fullmatch(
                r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", raw_uuid
            ):
                conn_uuid = raw_uuid
            method_rc, method = records["METHOD"]
            lease_rc, lease_text = records["LEASE"]
            life_rc, life_text = records["LIFE"]
            if uuid_rc:
                error = f"connection UUID probe failed (exit {uuid_rc})"
            elif conn_rc:
                error = f"connection name probe failed (exit {conn_rc})"
            elif not conn_name and not raw_uuid:
                error = "no active NetworkManager connection"
            elif not conn_uuid:
                error = f"connection UUID could not be resolved: {raw_uuid[:200]}"
            elif method_rc:
                error = f"ipv4.method probe failed (exit {method_rc})"
            elif lease_rc:
                error = f"DHCP4 lease probe failed (exit {lease_rc})"
            elif life_rc:
                error = f"address lifetime probe failed (exit {life_rc})"
            elif method and method != "auto":
                error = f"ipv4.method is {method}, not auto"
            else:
                device = (
                    _ip_device_name(life_text, interface) if life_text else interface
                )
                if device is None:
                    error = "address lifetime probe returned unexpected device"
                else:
                    if not life_text:
                        error = "no live IPv4 address"
                    try:
                        lease_details, matched_address = _nm_live_lease(
                            lease_text, life_text, device
                        )
                    except ValueError as exc:
                        error = error or str(exc)
    return {
        "connection": conn_name,
        "connection_uuid": conn_uuid,
        "ipv4_method": method,
        "dhcp4_lease": lease_details is not None,
        "lease_details": lease_details,
        "dynamic_address": matched_address is not None,
        "matched_live_address": matched_address,
        "error": error,
        "expected": "auto method with acquired DHCP4 lease and matching live address",
        "ok": error is None and method == "auto" and matched_address is not None,
    }


@mcp.tool()
@_resolve_host_references
async def nm_verify_interface(
    host: str,
    interface: str,
    expected_mtu: int | None = None,
    expected_ip: str | None = None,
    user: str = "root",
    expected_dhcp: bool = False,
) -> str:
    """Verify interface MTU, IPv4 address, DHCP, and link state against live data.

    expected_ip and expected_dhcp are independent assertions. When both are
    supplied, the expected IP must be present and DHCP must be verified on the
    interface. A different live address may satisfy the DHCP check.

    expected_dhcp=True requires an active NetworkManager connection resolved by
    UUID, ipv4.method auto, and a live IPv4 address matching the DHCP4.OPTION
    lease IP and prefix. For point-to-point addresses the local IP must match.
    Either an explicit local prefix or the peer prefix may match the lease mask.
    A bare local IP with a /32 peer may also use the lease mask. Finite leases
    require a dynamic address with positive valid_lft bounded by the granted
    duration. Infinite leases
    (including legacy duration 0) require valid_lft forever and may appear
    permanent. checks["dhcp"]["ok"] is the DHCP verdict and all_ok combines
    all checks. dhcp4_lease means the lease options were parsed. dynamic_address
    means a lease-matching live IPv4 address was found. For an infinite lease
    it can be true while matched_live_address.dynamic (the kernel flag) is false.

    When neither address assertion is requested, the IP status is
    "not_requested" and all_ok asserts nothing about addresses.
    """
    await _ensure_init()
    checks: dict[str, dict] = {}
    all_ok = True

    if not re.fullmatch(
        r"[A-Za-z0-9_.:][A-Za-z0-9_.:-]*(?:@[A-Za-z0-9_.:][A-Za-z0-9_.:-]*)?", interface
    ):
        return json.dumps(
            {
                "host": host,
                "interface": interface,
                "all_ok": False,
                "checks": {},
                "error": "invalid interface name (use letters, digits, _, ., :, or -; no leading -)",
            }
        )
    local_name = interface.partition("@")[0]
    q_interface = shlex.quote(local_name)

    r_link = await _ssh.run(host, f"ip link show dev {q_interface} 2>/dev/null")
    device = (
        _ip_device_name(r_link.stdout, local_name) if r_link.exit_code == 0 else None
    )
    link_output = r_link.stdout if device else ""
    # nmcli device lookups use the primary name even when ip accepted an altname.
    probe_interface = device or local_name
    q_interface = shlex.quote(probe_interface)

    m = re.search(r"mtu (\d+)", link_output)
    actual_mtu = int(m.group(1)) if m else None
    mtu_ok = (expected_mtu is None) or (actual_mtu == expected_mtu)
    all_ok = all_ok and mtu_ok
    checks["mtu"] = {"actual": actual_mtu, "expected": expected_mtu, "ok": mtu_ok}

    r_addr = await _ssh.run(host, f"ip addr show dev {q_interface} 2>/dev/null")
    addr_ok = (
        r_addr.exit_code == 0
        and _ip_device_name(r_addr.stdout, probe_interface) is not None
    )
    actual_interfaces = [
        fields[1]
        for line in (r_addr.stdout.splitlines() if addr_ok else [])
        if (fields := line.split()) and fields[0] == "inet" and len(fields) > 1
    ]
    actual_ips = [interface.split("/", 1)[0] for interface in actual_interfaces]
    if expected_ip is not None:
        ip_ok = any(
            _ip_interface_matches(expected_ip, interface)
            for interface in actual_interfaces
        )
        ip_status = "checked"
    elif expected_dhcp:
        # A DHCP expectation implies at least one live IPv4 address; an UP
        # interface with no address must not pass (#1375).
        ip_ok = bool(actual_ips)
        ip_status = "checked"
    else:
        # Explicitly distinguish "caller did not request an address check"
        # from a verified address, so an unasserted address can never be
        # mistaken for a DHCP lease (#1375).
        ip_ok = True
        ip_status = "not_requested"
    all_ok = all_ok and ip_ok
    checks["ip"] = {
        "actual": actual_ips,
        "actual_interfaces": actual_interfaces,
        "expected": expected_ip,
        "status": ip_status,
        "ok": ip_ok,
    }

    if expected_dhcp:
        result = await _ssh.run(host, _nm_dhcp_probe(q_interface))
        checks["dhcp"] = _nm_dhcp_check(result, probe_interface)
        all_ok = all_ok and checks["dhcp"]["ok"]

    state_ok = "UP" in link_output and "state UP" in link_output
    checks["state"] = {"up": state_ok, "ok": state_ok}
    all_ok = all_ok and state_ok

    return json.dumps(
        {
            "host": host,
            "interface": interface,
            "all_ok": all_ok,
            "checks": checks,
        }
    )


@mcp.tool()
@_resolve_host_references
async def ensure_harness_installed(
    hosts: list[str],
    harness_name: str,
    user: str = "root",
    branch: str = "",
    install_path: str = "",
    controller_host: str = "",
) -> str:
    """Check if harness is installed on each host, install where missing, and verify all installations. Combines check_existing_install + install_harness + verify_harness_install into one batched call. Returns per-host status: already_installed, success, skipped (non-controller hosts under controller_only_install), or failure details."""
    await _ensure_init()
    private_config = await _skill_provider.get_all_private_config(harness_name)
    provisioning = private_config.get("provisioning", {})
    constraints = private_config.get("constraints", {})
    filtered, skipped = _filter_controller_only(
        hosts, _effective_controller_host(controller_host), provisioning, harness_name
    )
    filtered = _filter_installable(filtered, skipped)
    results = await _gather_for_hosts(
        filtered,
        _ensure_harness_one,
        harness_name,
        private_config,
        provisioning,
        constraints,
        branch,
        install_path,
    )
    results.update(skipped)
    await _record_harness_install_provenance(results, harness_name, install_path)
    return json.dumps(_summarize(results))


async def _record_harness_install_provenance(
    results: dict[str, dict], harness_name: str, install_path: str
) -> None:
    """Record which hosts THIS ticket freshly installed the harness on.

    This provenance is the sole authorization for harness removal at
    teardown (#1382). Hosts that were already installed are deliberately
    NOT recorded — this ticket did not install them and must not remove
    them. A recording failure is logged but not fatal: teardown then
    preserves the harness, which is the safe direction.
    """
    ticket_id = os.environ.get("TICKET_ID", "")
    state_store_url = os.environ.get("STATE_STORE_URL", "http://localhost:8090")
    if not ticket_id:
        return
    installed_hosts = [
        host
        for host, result in results.items()
        if isinstance(result, dict) and result.get("status") == "success"
    ]
    if not installed_hosts:
        return
    from agents.server_utils import AuditedAsyncHTTPClient, ticket_state_headers

    body = {
        "records": [
            {
                "host": host,
                "harness": harness_name,
                "install_path": install_path,
            }
            for host in sorted(installed_hosts)
        ]
    }
    try:
        async with AuditedAsyncHTTPClient(
            timeout=15.0, headers=ticket_state_headers()
        ) as client:
            r = await client.post(
                f"{state_store_url}/api/v1/tickets/{ticket_id}/harness-installs",
                json=body,
            )
            r.raise_for_status()
        logger.info(
            "[provisioning] Recorded harness install provenance for %s on %d host(s)",
            harness_name,
            len(installed_hosts),
        )
    except Exception as exc:
        logger.warning(
            "[provisioning] Failed to record harness install provenance "
            "for %s (teardown will preserve the installs): %s",
            harness_name,
            exc,
        )


@mcp.tool(description=SKILL_GATEWAY_TOOL_DESCRIPTION)
async def get_skill_context(
    subject: str,
    operation: str = "bootstrap",
    ref: str = "",
    path: str = "",
    from_ref: str = "",
    query: str = "",
    max_bytes: int = 16384,
    offset_bytes: int = 0,
    cursor: str = "",
) -> str:
    """Retrieve guidance through server-owned subject and source bindings."""
    await _ensure_init()
    return await skill_context_gateway(
        _skill_provider,
        ticket_id=os.environ.get("TICKET_ID", ""),
        agent_name="provisioning-agent",
        phase="provisioning",
        subject=subject,
        operation=operation,
        ref=ref,
        path=path,
        from_ref=from_ref,
        query=query,
        max_bytes=max_bytes,
        offset_bytes=offset_bytes,
        cursor=cursor,
    )


# ---------------------------------------------------------------------------
# Kernel tools
#
# Deterministic RHEL kernel transitions for A/B comparisons.  The LLM only
# supplies the kernel release the plan already names, the ticket's own host
# list, and an approval id; every command, every target address and every
# state decision is made in code (agents/provisioning/kernel.py and
# providers/rhel_kernel.py).
# ---------------------------------------------------------------------------


def _kernel_policy_rejection(ticket: dict[str, Any], hosts: list[str]) -> dict | None:
    # Plan membership and kernel-specific approval still apply independently.
    reason = package_policy.restriction(
        ticket["custom_fields"], "target", planned_kernel=True
    )
    if not reason:
        return None
    return {
        "status": "rejected",
        "reason_code": "package_mutation_restricted",
        "error": f"{reason}. Request operator guidance.",
        "results": {host: package_policy.skipped(host, reason) for host in hosts},
    }


async def _kernel_tool_context(
    kernel: str | dict,
    hosts: list[str],
    *,
    require_coverage: bool,
    mutating: bool = False,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Shared prologue for every kernel tool.

    Confirms the ticket is active in ``awaiting_provision``, that ``kernel``
    is the current plan step's kernel, and canonicalises ``hosts`` against
    the ticket's assigned targets.  With ``require_coverage`` the host set
    must be exactly the authorized set (host lists are an identity, never a
    selection).  Returns ``(context, rejection)``.
    """
    from agents.provisioning.kernel import (
        assert_kernel_matches_step,
        canonicalize_targets,
        current_kernel_step,
        require_full_coverage,
        step_kernel_hosts,
    )
    from agents.server_utils import assert_ticket_active

    active = await assert_ticket_active(expected_status="awaiting_provision")
    if active.get("status") == "rejected":
        return None, active
    ticket = active.get("ticket", active)
    ok, reason = assert_kernel_matches_step(ticket, kernel)
    if not ok:
        rejection: dict[str, Any] = {"status": "rejected", "reason_code": reason}
        if reason == "kernel_not_in_plan":
            # Seen in the lab: the agent called a kernel tool during the
            # harness-install step and then paused for a human.  Tell it
            # exactly what to do instead so the refusal costs nothing.
            rejection["instruction"] = (
                "The current execution-plan step is not a kernel transition "
                "(it has no params.kernel). Do not call any kernel tool now and "
                "do not ask the user about it: finish this step's harness "
                "provisioning and submit. The kernel transition is its own plan "
                "step and will be dispatched to you when the plan reaches it."
            )
        return None, rejection
    step = current_kernel_step(ticket)
    assert step is not None  # assert_kernel_matches_step guarantees this
    step_id, spec = step
    resolution_cache: dict[str, frozenset[str]] = {}
    allowed, refused, requested_as, addresses = canonicalize_targets(
        hosts, ticket, resolution_cache=resolution_cache
    )
    plan_hosts = step_kernel_hosts(ticket)
    if plan_hosts is not None:
        plan_allowed, plan_refused, _, _ = canonicalize_targets(
            plan_hosts, ticket, resolution_cache=resolution_cache
        )
        ok, detail = require_full_coverage(plan_allowed, plan_refused, ticket)
        if not ok:
            return None, {
                "status": "rejected",
                "reason_code": "plan_host_set_mismatch",
                "plan_hosts": plan_hosts,
                **detail,
            }
    if require_coverage:
        ok, detail = require_full_coverage(allowed, refused, ticket)
        if not ok:
            return None, {
                "status": "rejected",
                "reason_code": "host_set_mismatch",
                **detail,
            }
    if mutating and (blocked := _kernel_policy_rejection(ticket, allowed)):
        return None, blocked
    return {
        "ticket": ticket,
        "ticket_id": ticket.get("id", ""),
        "step_id": step_id,
        "spec": spec,
        "allowed": allowed,
        "refused": refused,
        "requested_as": requested_as,
        "addresses": addresses,
    }, None


async def _authorize_or_reject(
    ticket_id: str,
    approval_request_id: str,
    action: str,
    allowed: list[str],
    *,
    step_id: int,
    spec: KernelSpec,
    addresses: dict[str, str],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Authorize a mutating action and check the intent covers ``allowed``."""
    from agents.provisioning.kernel import authorize_action

    ok, reason, detail = await authorize_action(
        ticket_id,
        approval_request_id,
        action,
        step_id=step_id,
        spec=spec,
        addresses=addresses,
    )
    if not ok:
        return None, {"status": "rejected", "reason_code": reason, **detail}
    intent = detail["intent"]
    if set(intent.get("hosts", [])) != set(allowed):
        return None, {
            "status": "rejected",
            "reason_code": "host_set_mismatch",
            "intent_hosts": intent.get("hosts", []),
            "requested_hosts": sorted(allowed),
        }
    return intent, None


async def _progress(message: str, tool_name: str) -> None:
    """Best-effort progress comment; never fails the operation."""
    try:
        from agents.server_utils import tool_progress

        await tool_progress(message, tool_name)
    except Exception as exc:  # pragma: no cover - progress is advisory
        logger.debug("[kernel] progress comment failed: %s", exc)


async def _kernel_inventory_one(
    host: str,
    kernel: str | dict | KernelSpec | None = None,
    address: str | None = None,
) -> dict[str, Any]:
    """Gather kernel inventory for a single host (SSH to the pinned address)."""
    target = address or host
    from providers.rhel_kernel import (
        build_available_command,
        build_inventory_command,
        classify_available,
        inventory_fingerprint,
        parse_inventory,
    )

    spec: KernelSpec | None = None
    spec_error: str | None = None
    if isinstance(kernel, KernelSpec):
        spec = kernel
    elif kernel:
        try:
            spec = KernelSpec.parse(kernel)
        except ValueError as exc:
            spec_error = str(exc)
    package = spec.package if spec else "kernel"

    result = await _ssh.run(target, build_inventory_command(package), timeout=30)
    if result.exit_code in (255, -1):
        return {
            "host": host,
            "state": "unreachable",
            "error": result.stderr or result.stdout,
        }
    # Any other exit code means the host answered; a non-zero status from one
    # of the probed commands (missing tuned-adm, grubby quirks) is judged by
    # whether the sections parse, not by the shell's last status.
    try:
        inv = parse_inventory(result.stdout)
    except ValueError as exc:
        return {
            "host": host,
            "state": "not_checked",
            "error": f"{exc} (exit {result.exit_code})",
        }

    response: dict[str, Any] = {
        "host": host,
        "state": "ok",
        "inventory": inv.to_dict(),
        "fingerprint": inventory_fingerprint(inv),
    }

    if spec_error is not None:
        response["requested"] = {
            "release": str(kernel),
            "state": "not_checked",
            "error": spec_error,
        }
        return response
    if spec is None:
        return response

    if spec.rpm_release in inv.installed:
        response["requested"] = {"release": spec.release, "state": "installed"}
        return response
    avail_result = await _ssh.run(target, build_available_command(spec), timeout=30)
    state = classify_available(avail_result.exit_code, avail_result.stdout)
    response["requested"] = {"release": spec.release, "state": state}
    if state == "not_checked":
        response["requested"]["error"] = avail_result.stderr or avail_result.stdout
    return response


def _actions_for_host(spec: KernelSpec, inventory: dict[str, Any]) -> dict[str, Any]:
    """Compute actions_required for a single host from its inventory."""
    inv = inventory.get("inventory", {})
    installed = inv.get("installed", [])
    default_entry = inv.get("default_entry", "")

    actions: list[str] = []
    if spec.release not in installed:
        actions.append("install")
    if default_entry != spec.vmlinuz:
        actions.append("select_default")
    actions.append("reboot")
    return {
        "actions_required": actions,
        "currently_running": inv.get("running", ""),
        "currently_default": default_entry,
    }


def _url_within_prefix(url: str, prefix: str) -> bool:
    """Path-boundary approval check (review round 2, blocker).

    Both URLs are parsed and canonicalized: scheme, host, and effective port
    must match exactly (no userinfo tricks). The approved prefix's path must
    sit at the URL's path root as complete components (so ``/approved`` never
    approves ``/approvedevil/``), and percent-encoding is decoded before
    dot-segments are resolved (so ``/approved/%2e%2e/unapproved`` cannot
    escape). Ambiguous path parameters and non-dot segments with trailing
    spaces or dots are rejected because some servers normalize them. A prefix
    without a trailing slash is treated as a component boundary anyway.
    Query strings and fragments are ignored — approval is about where
    the packages live, not the fetch parameters.
    """
    import posixpath
    from urllib.parse import unquote, urlsplit

    def _canonical(raw: str) -> tuple[str, str, int, list[str]] | None:
        if not isinstance(raw, str) or any(
            ord(char) < 32 or ord(char) == 127 for char in raw
        ):
            return None
        try:
            parts = urlsplit(raw)
            scheme = parts.scheme.lower()
            if scheme not in {"http", "https"} or not parts.hostname:
                return None
            # Userinfo in either URL is rejected outright: it has no
            # legitimate role in a package repository URL and enables
            # host-confusion bypasses (user@approved/ vs approved/).
            if parts.username or parts.password:
                return None
            # Ports are part of the URL origin. Treat an omitted port and
            # its scheme default as the same origin, but keep custom ports
            # distinct.
            port = parts.port
            effective_port = (
                port if port is not None else (443 if scheme == "https" else 80)
            )

            # Servers may decode escaped separators or dot-segments before
            # routing. Repeatedly decode so nested escapes cannot hide them
            # from the component-boundary check.
            path = parts.path or "/"
            while True:
                decoded = unquote(path)
                if decoded == path:
                    break
                path = decoded
            if "\\" in path or any(ord(char) < 32 or ord(char) == 127 for char in path):
                return None
            path_segments = [segment for segment in path.split("/") if segment]
            for segment in path_segments:
                if ";" in segment:
                    return None
                if segment not in {".", ".."} and segment.endswith((".", " ")):
                    return None
            path = posixpath.normpath(path)
            if not path.startswith("/"):
                path = "/" + path
            segments = [s for s in path.split("/") if s]
            return scheme, (parts.hostname or "").lower(), effective_port, segments
        except ValueError:
            return None

    url_c = _canonical(url)
    prefix_c = _canonical(prefix)
    if url_c is None or prefix_c is None:
        return False
    url_scheme, url_host, url_port, url_segments = url_c
    p_scheme, p_host, p_port, prefix_segments = prefix_c
    if (url_scheme, url_host, url_port) != (p_scheme, p_host, p_port):
        return False
    if len(url_segments) < len(prefix_segments):
        return False
    return url_segments[: len(prefix_segments)] == prefix_segments


async def _resolve_repository_trust(repo_url: str) -> dict[str, Any]:
    """Match a repo URL against the organization's approved repositories.

    Expected shape in the harness private config (e.g.
    private-skills/crucible.json)::

        "approved_repositories": [
            {
                "url_prefix": "https://download.eng.rdu.redhat.com/rhel-9/composes/",
                "gpg_key_secret": "rhel-compose-gpg-key",
                "ca_secret": "rhel-lab-ca-bundle",
                "description": "RDU3 RHEL composes"
            }
        ]

    The secrets resolve through the normal secrets provider (local
    files under ~/.agentic-perf/secrets/ or the configured vault) and
    are never exposed to the LLM. Returns {"approved": bool,
    "entry": <matched entry>}.
    """
    provider = _skill_provider
    get_all = getattr(provider, "get_all_private_config", None)
    config = {}
    if get_all is not None:
        try:
            config = await get_all("crucible") or {}
        except Exception:
            config = {}
    approved: list[Any] = []
    if isinstance(config, dict):
        # The private config may nest the list under "provisioning" or
        # expose it at the suite top level, depending on the file layout.
        nested = config.get("provisioning")
        if isinstance(nested, dict):
            approved = nested.get("approved_repositories") or []
        if not approved:
            approved = config.get("approved_repositories") or []
    for entry in approved:
        prefix = entry.get("url_prefix", "")
        if not prefix:
            continue
        if _url_within_prefix(repo_url, prefix):
            return {"approved": True, "entry": entry}
    return {"approved": False}


async def _deploy_repository_trust(
    target: str, trust: dict[str, Any]
) -> tuple[str, str, bool]:
    """Deploy the approved entry's GPG key and CA bundle to a host.

    Materializes the secrets as root-only files under /etc/pki so the
    repo file can reference them. Returns the GPG path, CA path, and
    whether a failed SSH write may still be active.
    """
    entry = trust.get("entry") or {}
    gpg_secret = entry.get("gpg_key_secret")
    ca_secret = entry.get("ca_secret")
    if not gpg_secret or not ca_secret:
        return "", "", False
    deployed: list[str] = []
    paths: dict[str, str] = {}
    for kind, secret_name, remote in (
        ("gpg", gpg_secret, "/etc/pki/agentic-perf/kernel-repo-gpg.key"),
        ("ca", ca_secret, "/etc/pki/agentic-perf/kernel-repo-ca.pem"),
    ):
        try:
            content = await _read_secret(secret_name)
        except Exception:
            return "", "", False
        if not content:
            return "", "", False
        # Send secret bytes through SSH stdin so they never enter command
        # arguments, logs, or shell parsing. Keep the directory private while
        # writing, then set root ownership and restrictive file permissions.
        result = await _ssh.run(
            target,
            "install -o root -g root -m 0700 -d /etc/pki/agentic-perf"
            " && chmod 0700 /etc/pki/agentic-perf"
            f" && umask 077 && cat > {remote}"
            f" && chown root:root {remote} && chmod 0600 {remote}",
            timeout=30,
            stdin_data=content.encode("utf-8"),
            mutating=True,
        )
        if result.exit_code != 0:
            return "", "", result.exit_code in (-1, 255)
        paths[kind] = remote
        deployed.append(remote)
    if len(deployed) != 2:
        return "", "", False
    return paths["gpg"], paths["ca"], False


async def _read_secret(secret_name: str) -> str:
    """Read a secret's text content through the server's secrets provider."""
    global _secrets_provider
    await _ensure_init()
    provider = _secrets_provider
    if provider is None:
        return ""
    get = getattr(provider, "get_secret", None)
    if get is None:
        return ""
    value = get(secret_name)
    if asyncio.iscoroutine(value):
        value = await value
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


async def _install_kernel_one(
    host: str, spec: KernelSpec, address: str | None = None
) -> dict[str, Any]:
    """Install a kernel on a single host (idempotent; SSH to the pinned address)."""
    target = address or host
    from providers.rhel_kernel import (
        build_install_command,
        build_inventory_command,
        parse_inventory,
    )

    inv_before = await _ssh.run(
        target, build_inventory_command(spec.package), timeout=30
    )
    try:
        before = parse_inventory(inv_before.stdout)
    except ValueError:
        return {
            "host": host,
            "state": "unreachable",
            "remote_write_quiescent": True,
            "reason_code": "inventory_before_install_unavailable",
            "error": "could not read inventory before install",
        }

    if spec.rpm_release in before.installed:
        return {
            "host": host,
            "state": "already_installed",
            "remote_write_quiescent": True,
            "before": before.to_dict(),
        }

    # A step-supplied repo_url bootstraps the repository the kernel comes
    # from (fresh lab hosts have no compose repos). Trust model (review
    # blocker on #1230): the URL must match an organization-approved
    # repository entry, and the entry's GPG key + CA bundle must be
    # deployed to the host before any repo file is written. Unverified
    # repositories are refused — package scriptlets run as root.
    if spec.repo_url:
        from providers.rhel_kernel import build_repo_setup_command

        trust = await _resolve_repository_trust(spec.repo_url)
        if not trust.get("approved"):
            return {
                "host": host,
                "state": "install_failed",
                "remote_write_quiescent": True,
                "reason_code": "repository_not_approved",
                "error": (
                    f"repository {spec.repo_url!r} is not in the "
                    "organization's approved_repositories configuration; "
                    "add an entry with gpg_key_secret and ca_secret before "
                    "using it"
                ),
                "before": before.to_dict(),
            }
        gpg_path, ca_path, trust_write_ambiguous = await _deploy_repository_trust(
            target, trust
        )
        if not gpg_path or not ca_path:
            return {
                "host": host,
                "state": (
                    "indeterminate" if trust_write_ambiguous else "install_failed"
                ),
                "remote_write_quiescent": not trust_write_ambiguous,
                "reason_code": (
                    "repository_trust_material_indeterminate"
                    if trust_write_ambiguous
                    else "repository_trust_material_unavailable"
                ),
                "error": (
                    "repository trust material could not be deployed to "
                    f"{host}; refusing unverified dnf access"
                ),
                "before": before.to_dict(),
            }
        repo_result = await _ssh.run(
            target,
            build_repo_setup_command(spec, gpg_key_path=gpg_path, ca_cert_path=ca_path),
            timeout=300,
            mutating=True,
        )
        if repo_result.exit_code != 0:
            ambiguous = repo_result.exit_code in (-1, 255)
            return {
                "host": host,
                "state": "indeterminate" if ambiguous else "install_failed",
                "remote_write_quiescent": not ambiguous,
                "reason_code": (
                    "repository_setup_indeterminate"
                    if ambiguous
                    else "repository_setup_failed"
                ),
                "error": (
                    "kernel repository bootstrap failed: "
                    f"{repo_result.stderr or repo_result.stdout}"
                ),
                "before": before.to_dict(),
            }

    result = await _ssh.run(
        target, build_install_command(spec), timeout=900, mutating=True
    )
    if result.exit_code in (-1, 255):
        return {
            "host": host,
            "state": "indeterminate",
            "remote_write_quiescent": False,
            "reason_code": "package_install_timed_out",
            "error": (
                "dnf timed out or lost SSH; package installation may still be running"
            ),
            "before": before.to_dict(),
        }
    if result.exit_code != 0:
        return {
            "host": host,
            "state": "install_failed",
            "remote_write_quiescent": True,
            "reason_code": "package_install_failed",
            "error": result.stderr or result.stdout,
            "before": before.to_dict(),
        }

    # Re-read the host state: a timeout leaves the outcome unknown until the
    # inventory says otherwise, and a clean exit still needs proof.
    inv_after = await _ssh.run(
        target, build_inventory_command(spec.package), timeout=30
    )
    try:
        after = parse_inventory(inv_after.stdout)
    except ValueError:
        return {
            "host": host,
            "state": "indeterminate",
            "remote_write_quiescent": True,
            "reason_code": "post_install_inventory_unavailable",
            "error": "could not read inventory after install",
            "before": before.to_dict(),
        }
    if spec.rpm_release in after.installed:
        record = {
            "host": host,
            "state": "installed",
            "remote_write_quiescent": True,
            "before": before.to_dict(),
            "after": after.to_dict(),
        }
        return record
    return {
        "host": host,
        "state": "install_failed",
        "remote_write_quiescent": True,
        "reason_code": "package_install_unconfirmed",
        "error": "package installed but release not in rpm list",
        "before": before.to_dict(),
        "after": after.to_dict(),
    }


async def _select_default_kernel_one(
    host: str, spec: KernelSpec, address: str | None = None
) -> dict[str, Any]:
    """Select a kernel as the default boot entry on a single host (idempotent)."""
    from providers.rhel_kernel import build_select_command

    target = address or host
    before_result = await _ssh.run(target, "grubby --default-kernel 2>&1", timeout=15)
    if before_result.exit_code in (255, -1):
        return {
            "host": host,
            "state": "unreachable",
            "remote_write_quiescent": True,
            "error": before_result.stderr or before_result.stdout,
        }
    before_default = before_result.stdout.strip()
    if before_default == spec.vmlinuz:
        return {
            "host": host,
            "state": "already_default",
            "remote_write_quiescent": True,
            "before": before_default,
            "after": before_default,
        }

    bootable = await _ssh.run(
        target, f"test -f {spec.vmlinuz} && test -f {spec.initramfs}", timeout=10
    )
    if bootable.exit_code != 0:
        return {
            "host": host,
            "state": "not_bootable",
            "remote_write_quiescent": True,
            "error": f"missing {spec.vmlinuz} or {spec.initramfs}",
            "before": before_default,
        }

    result = await _ssh.run(
        target, build_select_command(spec), timeout=30, mutating=True
    )
    if result.exit_code in (-1, 255):
        return {
            "host": host,
            "state": "indeterminate",
            "remote_write_quiescent": False,
            "error": "grubby timed out; default entry could not be confirmed",
            "before": before_default,
        }
    after_default = result.stdout.strip().split("\n")[-1].strip()
    if after_default != spec.vmlinuz:
        return {
            "host": host,
            "state": "selection_failed",
            "remote_write_quiescent": True,
            "error": f"grubby reports {after_default}, expected {spec.vmlinuz}",
            "before": before_default,
            "after": after_default,
        }
    return {
        "host": host,
        "state": "ok",
        "remote_write_quiescent": True,
        "before": before_default,
        "after": after_default,
    }


@mcp.tool()
@_resolve_host_references
async def get_kernel_inventory(
    hosts: list[str],
    kernel: str = "",
) -> str:
    """Get kernel inventory for multiple hosts. Returns running kernel, installed packages, grubby entries, default boot entry, and arch/OS info. When kernel is provided, also checks whether the requested release is installed or available. Only probes hosts assigned to this ticket."""
    await _ensure_init()
    from agents.provisioning.kernel import (
        canonicalize_targets,
        current_kernel_step,
    )
    from agents.server_utils import assert_ticket_active

    active = await assert_ticket_active(expected_status="awaiting_provision")
    if active.get("status") == "rejected":
        return json.dumps(active)
    ticket = active.get("ticket", active)
    allowed, refused, requested_as, addresses = canonicalize_targets(hosts, ticket)
    results: dict[str, Any] = dict(refused)

    # Prefer the plan step's spec so the package (kernel vs kernel-rt) is
    # the one the plan named, even when the caller passed a bare release.
    step = current_kernel_step(ticket)
    query: KernelSpec | str | None = kernel or None
    if (
        kernel
        and step is not None
        and KernelSpec.parse(kernel).release == step[1].release
    ):
        query = step[1]

    raw = await asyncio.gather(
        *[_kernel_inventory_one(h, query, addresses.get(h)) for h in allowed],
        return_exceptions=True,
    )
    for host, result in zip(allowed, raw):
        if isinstance(result, Exception):
            results[host] = {"state": "error", "error": str(result)}
        else:
            results[host] = result
        if isinstance(results[host], dict):
            results[host]["requested_as"] = requested_as.get(host, host)
    return json.dumps(_summarize(results))


@mcp.tool()
@_resolve_host_references
async def prepare_kernel_change(
    hosts: list[str],
    kernel: str,
) -> str:
    """Prepare a kernel change intent. Validates hosts against the plan and ticket (the list must be exactly this ticket's assigned benchmark hosts), takes inventory, computes required actions (install, select_default, reboot), and persists an immutable intent record for approval. Returns the intent_id to pass to present_kernel_change_for_approval."""
    await _ensure_init()
    from agents.provisioning.kernel import (
        new_intent,
        unresolved_kernel_step_operation,
        write_intent,
    )

    ctx, rejection = await _kernel_tool_context(
        kernel, hosts, require_coverage=True, mutating=True
    )
    if rejection:
        return json.dumps(rejection)
    assert ctx is not None
    spec, allowed = ctx["spec"], ctx["allowed"]
    unresolved = unresolved_kernel_step_operation(
        ctx["ticket"],
        ctx["step_id"],
        hosts=ctx["allowed"],
        addresses=list(ctx["addresses"].values()),
    )
    if unresolved:
        return json.dumps(
            {
                "status": "indeterminate",
                "reason_code": "kernel_action_requires_reconciliation",
                "unresolved_operation": unresolved,
                "error": (
                    "a previous kernel or repository cleanup command may still "
                    "be running; a host owner must reconcile it before preparing "
                    "another intent"
                ),
            }
        )

    inventories: dict[str, Any] = {}
    per_host: dict[str, Any] = {}
    unresolved: dict[str, str] = {}
    for host in allowed:
        inv = await _kernel_inventory_one(host, spec, ctx["addresses"].get(host))
        inventories[host] = inv
        if inv.get("state") != "ok":
            unresolved[host] = f"{inv.get('state')}: {inv.get('error', '')}".strip()
            continue
        per_host[host] = _actions_for_host(spec, inv)
    if unresolved:
        return json.dumps(
            {
                "status": "rejected",
                "reason_code": "inventory_unavailable",
                "unresolved": unresolved,
                "per_host": per_host,
            }
        )

    all_actions: set[str] = set()
    for actions in per_host.values():
        all_actions.update(actions.get("actions_required", []))
    actions_list = [
        a for a in ("install", "select_default", "reboot") if a in all_actions
    ]

    intent = new_intent(
        ctx["ticket_id"],
        ctx["step_id"],
        allowed,
        spec,
        actions_list,
        inventories,
        addresses=ctx["addresses"],
        reboot_policy=ctx["ticket"]
        .get("custom_fields", {})
        .get("directives", {})
        .get("kernel_reboot_policy", "always"),
    )
    await write_intent(ctx["ticket_id"], intent)

    return json.dumps(
        {
            "status": "ok",
            "intent_id": intent["intent_id"],
            "intent_digest": intent["intent_digest"],
            "kernel": spec.to_dict(),
            "hosts": intent["hosts"],
            "actions_required": actions_list,
            "per_host": per_host,
            "next": (
                "Call present_kernel_change_for_approval with this intent_id; "
                "install_kernel, select_default_kernel and reboot_hosts_and_verify "
                "will refuse to run without the resulting approval."
            ),
        }
    )


@mcp.tool()
@_resolve_host_references
async def install_kernel(
    hosts: list[str],
    kernel: str,
    approval_request_id: str,
) -> str:
    """Install a specific kernel version on this ticket's benchmark hosts. Requires an approved kernel_change approval bound to the prepared intent (consumed here if this is the intent's first action). Idempotent — already-installed kernels are reported without running dnf."""
    await _ensure_init()
    from agents.provisioning.kernel import complete_action, update_intent

    ctx, rejection = await _kernel_tool_context(
        kernel, hosts, require_coverage=True, mutating=True
    )
    if rejection:
        if rejection.get("reason_code") == "action_requires_reconciliation":
            rejection["status"] = "indeterminate"
            rejection["results"] = {
                host: {
                    "host": host,
                    "state": "indeterminate",
                    "reason_code": "action_requires_reconciliation",
                    "remote_write_quiescent": False,
                    "error": (
                        "a prior remote action may still be in flight; reconcile "
                        "its outcome before retrying"
                    ),
                }
                for host in hosts
            }
        return json.dumps(rejection)
    assert ctx is not None
    spec, allowed = ctx["spec"], ctx["allowed"]
    intent, rejection = await _authorize_or_reject(
        ctx["ticket_id"],
        approval_request_id,
        "install",
        allowed,
        step_id=ctx["step_id"],
        spec=spec,
        addresses=ctx["addresses"],
    )
    if rejection:
        if rejection.get("reason_code") == "action_requires_reconciliation":
            rejection["status"] = "indeterminate"
            rejection["results"] = {
                host: {
                    "host": host,
                    "state": "indeterminate",
                    "reason_code": "action_requires_reconciliation",
                    "remote_write_quiescent": False,
                    "error": (
                        "a prior remote action may still be in flight; reconcile "
                        "its outcome before retrying"
                    ),
                }
                for host in hosts
            }
        return json.dumps(rejection)
    assert intent is not None

    results: dict[str, Any] = dict(ctx["refused"])
    raw = await asyncio.gather(
        *[_install_kernel_one(h, spec, ctx["addresses"].get(h)) for h in allowed],
        return_exceptions=True,
    )
    for host, result in zip(allowed, raw):
        if isinstance(result, Exception):
            results[host] = {
                "host": host,
                "state": "error",
                "remote_write_quiescent": False,
                "error": str(result),
            }
        else:
            results[host] = result
    if all(
        results[h].get("state") in ("installed", "already_installed") for h in allowed
    ):
        await complete_action(ctx["ticket_id"], intent["intent_id"], "install")
    else:
        progress = (
            "indeterminate"
            if any(
                results[h].get("remote_write_quiescent") is not True for h in allowed
            )
            else "failed"
        )
        await update_intent(
            ctx["ticket_id"], intent["intent_id"], progress={"install": progress}
        )
    summary = _summarize(results)
    summary["intent_id"] = intent["intent_id"]
    summary["requested_as"] = ctx.get("requested_as", {})
    return json.dumps(summary)


@mcp.tool()
@_resolve_host_references
async def select_default_kernel(
    hosts: list[str],
    kernel: str,
    approval_request_id: str,
) -> str:
    """Select a kernel as the persistent default boot entry on this ticket's benchmark hosts using grubby. Requires the approved kernel_change approval. Verifies vmlinuz and initramfs exist before selection. Idempotent — already-default kernels are reported without changes."""
    await _ensure_init()
    from agents.provisioning.kernel import complete_action, update_intent

    ctx, rejection = await _kernel_tool_context(
        kernel, hosts, require_coverage=True, mutating=True
    )
    if rejection:
        return json.dumps(rejection)
    assert ctx is not None
    spec, allowed = ctx["spec"], ctx["allowed"]
    intent, rejection = await _authorize_or_reject(
        ctx["ticket_id"],
        approval_request_id,
        "select_default",
        allowed,
        step_id=ctx["step_id"],
        spec=spec,
        addresses=ctx["addresses"],
    )
    if rejection:
        if rejection.get("reason_code") == "action_requires_reconciliation":
            rejection["status"] = "indeterminate"
            rejection["results"] = {
                host: {
                    "host": host,
                    "state": "indeterminate",
                    "reason_code": "action_requires_reconciliation",
                    "remote_write_quiescent": False,
                    "error": (
                        "a prior remote action may still be in flight; reconcile "
                        "its outcome before retrying"
                    ),
                }
                for host in hosts
            }
        return json.dumps(rejection)
    assert intent is not None

    results: dict[str, Any] = dict(ctx["refused"])
    raw = await asyncio.gather(
        *[
            _select_default_kernel_one(h, spec, ctx["addresses"].get(h))
            for h in allowed
        ],
        return_exceptions=True,
    )
    for host, result in zip(allowed, raw):
        if isinstance(result, Exception):
            results[host] = {
                "host": host,
                "state": "error",
                "remote_write_quiescent": False,
                "error": str(result),
            }
        else:
            results[host] = result
    if all(results[h].get("state") in ("ok", "already_default") for h in allowed):
        await complete_action(ctx["ticket_id"], intent["intent_id"], "select_default")
    else:
        progress = (
            "indeterminate"
            if any(
                results[h].get("remote_write_quiescent") is not True for h in allowed
            )
            else "failed"
        )
        await update_intent(
            ctx["ticket_id"],
            intent["intent_id"],
            progress={"select_default": progress},
        )
    summary = _summarize(results)
    summary["intent_id"] = intent["intent_id"]
    summary["requested_as"] = ctx.get("requested_as", {})
    return json.dumps(summary)


async def _probe_host(
    host: str, timeout: int = 15, address: str | None = None
) -> tuple[bool, Any]:
    """Run PROBE once against the pinned address. Returns (reachable, probe)."""
    from providers.rhel_kernel import build_probe_command, parse_probe

    try:
        result = await _ssh.run(
            address or host, build_probe_command(), timeout=timeout, mutating=False
        )
    except Exception:
        return False, None
    if result.exit_code in (255, -1):
        return False, None
    if result.exit_code != 0:
        return True, None
    try:
        return True, parse_probe(result.stdout)
    except ValueError:
        return True, None


def _fresh_host_record(host: str) -> dict[str, Any]:
    import time as _time

    return {
        "host": host,
        "state": "pending",
        "rebooted": False,
        "reboot_pending": False,
        "reboot_issued": False,
        "pre_boot_id": None,
        "post_boot_id": None,
        "pre_kernel": None,
        "observed_kernel": None,
        "default_entry": None,
        "went_down": False,
        "attempts": 0,
        "started_at": _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime()),
        "finished_at": None,
        "error": None,
    }


async def _poll_until_rebooted(
    host: str,
    record: dict[str, Any],
    spec: KernelSpec,
    *,
    budget_seconds: float,
    poll_interval_seconds: int,
    down_grace_seconds: int,
    checkpoint: Any,
    address: str | None = None,
) -> str:
    """Poll with fresh SSH sessions until the host is back on a new boot_id.

    Returns the terminal host state.  ``record`` is updated in place.
    """
    import time as _time

    start = _time.monotonic()
    grace_start = start
    while _time.monotonic() - start < budget_seconds:
        record["attempts"] += 1
        await asyncio.sleep(poll_interval_seconds)
        reachable, probe = await _probe_host(host, timeout=10, address=address)
        if not reachable:
            if not record["went_down"]:
                record["went_down"] = True
                record["state"] = "reconnecting"
                await checkpoint(host, record, "SSH dropped; polling for reconnect")
            continue
        if probe is None:
            record["error"] = "unparsable probe during reconnect"
            return "indeterminate"
        if not record.get("pre_boot_id") or not probe.boot_id:
            record["error"] = "missing boot identity during reconnect"
            return "indeterminate"
        if probe.boot_id != record["pre_boot_id"]:
            record["reboot_pending"] = False
            record["reboot_issued"] = True
            record["post_boot_id"] = probe.boot_id
            record["observed_kernel"] = probe.kernel
            record["default_entry"] = probe.default_entry
            if probe.kernel == spec.release:
                return "verified"
            if probe.kernel == record["pre_kernel"]:
                return "fallback_boot"
            return "kernel_mismatch"
        # Still on the old boot.
        if (
            _time.monotonic() - grace_start > down_grace_seconds
            and not record["went_down"]
        ):
            record["error"] = "host never left the old boot"
            return "reboot_not_observed"
    record["error"] = "no reconnect within the time budget"
    return "reconnect_timeout"


async def _reboot_and_verify_one(
    host: str,
    spec: KernelSpec,
    *,
    prior: dict[str, Any] | None,
    decision: str,
    note: str,
    probe: Any,
    reachable: bool,
    checkpoint: Any,
    reconnect_timeout_seconds: int,
    poll_interval_seconds: int,
    reboot_policy: str,
    down_grace_seconds: int = 120,
    address: str | None = None,
) -> dict[str, Any]:
    """Drive one host through the recovery decision and, if needed, a reboot.

    ``checkpoint(host, record, message)`` persists the record; it is called
    with state ``rebooting`` *before* the reboot command is sent so a crash
    at any later point is recoverable without a second reboot.
    """
    import time as _time

    from providers.rhel_kernel import build_reboot_command

    def _finish(record: dict[str, Any], state: str) -> dict[str, Any]:
        record["state"] = state
        record["finished_at"] = _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime())
        if note and not record.get("note"):
            record["note"] = note
        return record

    # --- recovery decisions that never send a reboot ---------------------
    if decision in ("already_verified", "refresh", "reconciled"):
        record = dict(prior or _fresh_host_record(host))
        record["recovery"] = decision
        if probe is not None:
            record["post_boot_id"] = probe.boot_id
            record["observed_kernel"] = probe.kernel
            record["default_entry"] = probe.default_entry
        if decision == "reconciled":
            record["reconciled"] = True
            record["reboot_pending"] = False
            record["reboot_issued"] = True
        rec = _finish(record, "verified")
        await checkpoint(host, rec, f"{host}: {decision} on {spec.release}")
        return rec
    if decision in ("fallback_boot", "kernel_mismatch", "indeterminate"):
        record = dict(prior or _fresh_host_record(host))
        record["recovery"] = decision
        if probe is not None:
            record["post_boot_id"] = probe.boot_id
            record["observed_kernel"] = probe.kernel
        if decision in ("fallback_boot", "kernel_mismatch") and probe is not None:
            record["reboot_pending"] = False
            record["reboot_issued"] = True
        rec = _finish(record, decision)
        await checkpoint(host, rec, f"{host}: {decision}")
        return rec

    # --- continue a reboot that was already sent ---------------------------
    if decision in ("in_flight", "continue_reconnect"):
        record = dict(prior or _fresh_host_record(host))
        record["recovery"] = decision
        elapsed = 0.0
        try:
            started = _time.strptime(record.get("started_at", ""), "%Y-%m-%dT%H:%M:%SZ")
            elapsed = max(0.0, _time.time() - _time.mktime(started))
        except (TypeError, ValueError):
            elapsed = 0.0
        budget = max(float(poll_interval_seconds), reconnect_timeout_seconds - elapsed)
        state = await _poll_until_rebooted(
            host,
            record,
            spec,
            budget_seconds=budget,
            poll_interval_seconds=poll_interval_seconds,
            down_grace_seconds=down_grace_seconds,
            checkpoint=checkpoint,
            address=address,
        )
        rec = _finish(record, state)
        await checkpoint(host, rec, f"{host}: {state}")
        return rec

    # --- normal flow: fresh record, pre-check, reboot, poll ----------------
    record = _fresh_host_record(host)
    if note:
        record["note"] = note
    if not reachable or probe is None:
        record["error"] = "host unreachable or probe unparsable before reboot"
        rec = _finish(record, "precheck_failed")
        await checkpoint(host, rec, f"{host}: precheck_failed")
        return rec

    record["pre_boot_id"] = probe.boot_id
    record["pre_kernel"] = probe.kernel
    record["default_entry"] = probe.default_entry
    if probe.default_entry != spec.vmlinuz:
        record["error"] = (
            f"default entry {probe.default_entry} != expected {spec.vmlinuz}"
        )
        rec = _finish(record, "precheck_failed")
        await checkpoint(host, rec, f"{host}: precheck_failed (default entry)")
        return rec
    if probe.kernel == spec.release and reboot_policy == "if_needed":
        record["observed_kernel"] = probe.kernel
        record["post_boot_id"] = probe.boot_id
        rec = _finish(record, "verified")
        await checkpoint(host, rec, f"{host}: already running {spec.release}")
        return rec

    # Checkpoint BEFORE the reboot command leaves: this is what makes the
    # recovery table safe after a crash.
    record["state"] = "rebooting"
    record["reboot_pending"] = True
    record["reboot_issued"] = True
    await checkpoint(host, record, f"{host}: rebooting to {spec.release}")
    try:
        reboot_result = await _ssh.run(
            address or host, build_reboot_command(), timeout=15, mutating=True
        )
        # A transport timeout or disconnect can follow a successful send.
        # Only a pre-session SSH diagnostic proves non-delivery.
        rc = reboot_result.exit_code
        if rc in (-1, 255) and re.search(
            r"connection refused|could not resolve hostname|permission denied|no route to host|host key verification failed",
            reboot_result.stderr,
            re.IGNORECASE,
        ):
            record.update(
                reboot_pending=False, reboot_issued=False, reboot_command_failed=True
            )
            record["error"] = "SSH could not deliver the reboot command"
            rec = _finish(record, "indeterminate")
            await checkpoint(host, rec, f"{host}: reboot command not delivered")
            return rec
        if rc:
            record["note"] = (
                f"ambiguous reboot command outcome (rc={rc}): {reboot_result.stderr}; treating it as issued"
            )
        record["rebooted"] = True
        await checkpoint(
            host, record, f"{host}: {record.get('note', 'reboot command issued')}"
        )
        state = await _poll_until_rebooted(
            host,
            record,
            spec,
            budget_seconds=float(reconnect_timeout_seconds),
            poll_interval_seconds=poll_interval_seconds,
            down_grace_seconds=down_grace_seconds,
            checkpoint=checkpoint,
            address=address,
        )
    except Exception:
        record["error"] = "reboot transport failed; command outcome unknown"
        rec = _finish(record, "indeterminate")
        await checkpoint(host, rec, f"{host}: reboot outcome unknown")
        return rec
    except asyncio.CancelledError:
        record["error"] = "operation cancelled while the host was rebooting"
        rec = _finish(record, "indeterminate")
        await checkpoint(host, rec, f"{host}: cancelled mid-reboot")
        raise
    rec = _finish(record, state)
    await checkpoint(host, rec, f"{host}: {state}")
    return rec


@mcp.tool()
@_resolve_host_references
async def reboot_hosts_and_verify(
    hosts: list[str],
    expected_kernel: str,
    approval_request_id: str,
    strategy: str = "serial",
    reconnect_timeout_seconds: int = 900,
    poll_interval_seconds: int = 10,
    reboot_policy: str = "always",
    reason: str = "",
    preserve_tuning: str = "auto",
) -> str:
    """Reboot this ticket's benchmark hosts one at a time and verify each comes back on the expected kernel.

    Every reboot records a per-host intent (``reason``, ``preserve_tuning``) on
    the transition record.  A reboot invalidates the verification of the host's
    tuning, not the declaration of it.  ``preserve_tuning="auto"`` (the
    default) never preserves the declaration implicitly: it resolves to "not
    preserved" in the intent audit. Verify the declared values on the new boot. Pass
    ``preserve_tuning="true"`` only when the declared contract still describes
    the intended target.  ``reason`` is required and audited.

    Long-lived, protected operation. Every invocation probes each host first and
    applies the recovery rules: a reboot that already happened in this plan step
    is never repeated. The host list must be exactly the ticket's assigned
    benchmark hosts. Requires the approved kernel_change approval whenever a
    reboot is actually sent. The next host is rebooted only after the previous
    one is verified; any other outcome pauses the ticket.

    reboot_policy: "always" (default) reboots even when a host already runs the
    expected kernel (fresh boot for A/B parity); "if_needed" skips those hosts.

    Resolve each tuning_gate hold. Declare the complete interface set with
    declare_tuning_contract or tune_hosts when the host contract needs updating.
    Rediscover IRQ vectors by name, use nm_set_ip for declared static addresses,
    and run verify_host_tuning with the full expected contract before benchmarking.
    """
    await _ensure_init()
    from agents.provisioning.kernel import (
        complete_action,
        new_transition,
        pause_ticket,
        read_transition,
        set_host_record,
        write_transition,
    )
    from providers.rhel_kernel import recover_host

    if strategy != "serial":
        return json.dumps(
            {
                "status": "rejected",
                "reason_code": "strategy_unsupported",
                "error": f"Only 'serial' strategy is supported, got {strategy!r}",
            }
        )
    if reboot_policy not in ("always", "if_needed"):
        return json.dumps(
            {
                "status": "rejected",
                "reason_code": "invalid_reboot_policy",
                "error": "reboot_policy must be 'always' or 'if_needed'",
            }
        )
    reboot_reason = (reason or "").strip()
    if not reboot_reason:
        return json.dumps(
            {
                "status": "rejected",
                "reason_code": "reboot_reason_required",
                "error": (
                    "reason is required: the reboot's effect on the tuning "
                    "contract must be auditable"
                ),
            }
        )
    try:
        resolve_preserve_tuning(reboot_reason, preserve_tuning)
    except ValueError as exc:
        return json.dumps(
            {
                "status": "rejected",
                "reason_code": "invalid_preserve_tuning",
                "error": str(exc),
            }
        )

    ctx, rejection = await _kernel_tool_context(
        expected_kernel, hosts, require_coverage=True, mutating=True
    )
    if rejection:
        return json.dumps(rejection)
    assert ctx is not None
    ticket, ticket_id, step_id = ctx["ticket"], ctx["ticket_id"], ctx["step_id"]
    spec, allowed = ctx["spec"], ctx["allowed"]

    # Resume the step's checkpoint when it is for this kernel; otherwise start
    # a fresh transition record.
    cf = ticket.get("custom_fields", {})
    transition = read_transition(cf, step_id)
    from providers.rhel_kernel import host_reboot_pending

    policy = cf.get("directives", {}).get("kernel_reboot_policy", "always")
    if policy not in ("always", "if_needed"):
        return json.dumps(
            {"status": "rejected", "reason_code": "invalid_reboot_policy"}
        )
    old_version = int(transition.get("record_version", 0))
    tuning_required = transition.get("tuning_required") or ticket_requires_tuning(cf)
    changed_binding = transition and (
        transition.get("kernel_spec") != spec.to_dict()
        or transition.get("reboot_policy") != policy
    )
    if changed_binding:
        if any(host_reboot_pending(r) for r in transition.get("hosts", {}).values()):
            return json.dumps(
                {"status": "rejected", "reason_code": "transition_spec_changed"}
            )
        transition = {}
    if not transition:
        transition = new_transition(
            step_id,
            spec,
            allowed,
            intent_id=None,
            approval_request_id=None,
            reboot_policy=policy,
        )
        transition["record_version"] = old_version
    if transition.get("hosts") and transition.get("addresses") != ctx["addresses"]:
        return json.dumps(
            {"status": "rejected", "reason_code": "transition_targets_changed"}
        )
    transition["addresses"] = dict(ctx["addresses"])
    transition["requested_hosts"] = sorted(allowed)
    transition["strategy"] = strategy
    if tuning_required:
        # Keep the requirement even when the next ticket snapshot only carries kernel metadata.
        transition["tuning_required"] = True

    if reboot_policy != policy:
        return json.dumps(
            {"status": "rejected", "reason_code": "approved_policy_changed"}
        )

    # Recovery is read-only, but its SSH destination must still be the pinned
    # identity approved for this attempt. Do not consume/reserve merely to poll.
    if approval_request_id:
        from agents.provisioning.kernel import authorize_action

        ok, refusal, detail = await authorize_action(
            ticket_id,
            approval_request_id,
            "reboot",
            step_id=step_id,
            spec=spec,
            addresses=ctx["addresses"],
            check_only=True,
        )
        if not ok:
            return json.dumps({"status": "rejected", "reason_code": refusal, **detail})
    elif not transition.get("hosts"):
        return json.dumps({"status": "rejected", "reason_code": "approval_required"})

    # Recovery pass: one live probe per host decides what happens next.
    decisions: dict[str, tuple[str, str, Any, bool]] = {}
    for host in allowed:
        reachable, probe = await _probe_host(host, address=ctx["addresses"].get(host))
        prior = transition.get("hosts", {}).get(host)
        decision, note = recover_host(prior, probe, reachable, spec, reboot_policy)
        decisions[host] = (decision, note, probe, reachable)

    needs_reboot = [h for h, (d, _, _, _) in decisions.items() if d == "normal"]
    intent: dict[str, Any] | None = None
    if needs_reboot:
        intent, rejection = await _authorize_or_reject(
            ticket_id,
            approval_request_id,
            "reboot",
            allowed,
            step_id=step_id,
            spec=spec,
            addresses=ctx["addresses"],
        )
        if rejection:
            return json.dumps(rejection)
        assert intent is not None
        transition["intent_id"] = intent["intent_id"]
        transition["approval_request_id"] = approval_request_id

    def _record_reboot_intent(host: str, record: dict[str, Any]) -> None:
        """Append this host's reboot intent before the reboot command leaves.

        Persist the attempt identity with the pre-send host checkpoint so later
        checkpoints can update this intent even without an approval ID.
        """
        at = str(record.get("started_at") or "") or utc_timestamp()
        contracts = {
            iface: contract_hash(entry["elements"])
            for iface, entry in contracts_by_host(cf).get(host, {}).items()
            if isinstance(entry, dict) and isinstance(entry.get("elements"), dict)
        }
        attempt = make_reboot_intent(
            host,
            reason=reboot_reason,
            preserve_tuning=preserve_tuning,
            by=os.environ.get("AGENT_NAME")
            or os.environ.get("AGENTIC_PERF_AGENT_NAME")
            or "provisioning-agent",
            at=at,
            reboot_at=utc_timestamp(),
            boot_id_before=record.get("pre_boot_id"),
            contract_hash=contract_hash(contracts),
            approval_intent_id=approval_request_id or None,
        )
        record["reboot_attempt_id"] = attempt["id"]
        intents = transition.setdefault("reboot_intents", [])
        if not any(
            isinstance(item, dict) and item.get("id") == attempt["id"]
            for item in intents
        ):
            intents.append({**attempt, "interface_contracts": contracts})

    async def _checkpoint(host: str, record: dict[str, Any], message: str) -> None:
        if record.get("reboot_command_failed") or record.get("rebooted"):
            for item in transition.get("reboot_intents", []):
                if (
                    isinstance(item, dict)
                    and item.get("id")
                    and item["id"] == record.get("reboot_attempt_id")
                ):
                    item["issued"] = not record.get("reboot_command_failed", False)
        if (
            record.get("state") == "rebooting"
            and record.get("reboot_issued")
            and not record.get("reboot_attempt_id")
            and not record.get("rebooted")
        ):
            _record_reboot_intent(host, record)
        if decisions[host][0] == "normal" and record.get("state") in (
            "pending",
            "rebooting",
            "precheck_failed",
            "verified",
        ):
            # A fresh attempt replaces any prior terminal record for the host.
            if record.get("state") in ("pending", "rebooting", "precheck_failed"):
                transition.setdefault("hosts", {}).pop(host, None)
            elif transition.get("hosts", {}).get(host, {}).get("state") not in (
                "rebooting",
                "reconnecting",
            ):
                transition.setdefault("hosts", {}).pop(host, None)
        set_host_record(transition, host, dict(record))
        await write_transition(ticket_id, step_id, transition)
        await _progress(message, "reboot_hosts_and_verify")

    results: dict[str, Any] = dict(ctx["refused"])
    stopped_at: str | None = None
    for host in allowed:
        decision, note, probe, reachable = decisions[host]
        record = await _reboot_and_verify_one(
            host,
            spec,
            prior=transition.get("hosts", {}).get(host),
            decision=decision,
            note=note,
            probe=probe,
            reachable=reachable,
            checkpoint=_checkpoint,
            reconnect_timeout_seconds=reconnect_timeout_seconds,
            poll_interval_seconds=poll_interval_seconds,
            reboot_policy=reboot_policy,
            address=ctx["addresses"].get(host),
        )
        results[host] = dict(record)
        if record.get("recovery") == "already_verified":
            results[host]["state"] = "already_verified"
        if record.get("state") != "verified":
            stopped_at = host
            break

    if stopped_at is not None:
        for remaining in allowed[allowed.index(stopped_at) + 1 :]:
            prior = transition.get("hosts", {}).get(remaining)
            if prior:
                # A host with history (verified earlier, or mid-reboot) keeps
                # its record; overwriting it would be an illegal transition
                # and would discard evidence.
                results[remaining] = dict(prior, recovery="untouched")
                continue
            results[remaining] = {"host": remaining, "state": "not_attempted"}
            set_host_record(
                transition, remaining, {"host": remaining, "state": "not_attempted"}
            )
        await write_transition(ticket_id, step_id, transition)
        failed_state = results[stopped_at].get("state")
        comment = (
            f"Kernel transition to {spec.release} stopped at {stopped_at} "
            f"({failed_state}: {results[stopped_at].get('error') or 'see host record'}). "
            f"No further hosts were rebooted. Reply to decide how to proceed; "
            f"verify_kernel_state reconciles without rebooting."
        )
        await pause_ticket(ticket_id, comment)
        return json.dumps(
            {
                "status": "paused",
                "reason_code": failed_state,
                "stopped_at": stopped_at,
                "transition_state": transition.get("state"),
                "kernel": spec.release,
                "requested_as": ctx.get("requested_as", {}),
                "hosts": results,
                "instruction": (
                    "The ticket is paused for the user. Do not call "
                    "submit_provisioning_result with provisioning_complete=true."
                ),
            }
        )

    if intent is not None:
        await complete_action(ticket_id, intent["intent_id"], "reboot")
    tuning_gate: dict[str, Any] = {}
    if transition.get("tuning_required"):
        tuning_gate = gate_for_transition(transition, allowed, cf)
    blocked = tuning_blocking(tuning_gate)
    return json.dumps(
        {
            "status": transition.get("state", "verified"),
            "kernel": spec.release,
            "strategy": strategy,
            "reboot_policy": reboot_policy,
            "requested_as": ctx.get("requested_as", {}),
            "hosts": results,
            "tuning_gate": tuning_gate,
            "tuning_gate_blocked": bool(blocked),
            "instruction": tuning_instructions(blocked)
            or "Kernel verification complete.",
        }
    )


@mcp.tool()
@_resolve_host_references
async def verify_kernel_state(
    hosts: list[str],
    expected_kernel: str,
) -> str:
    """Probe this ticket's benchmark hosts and reconcile the kernel transition checkpoint with what is actually running. Never reboots and needs no approval. Use it after a pause, after a boot_drift report, or to confirm host state before submitting."""
    await _ensure_init()
    from agents.provisioning.kernel import (
        new_transition,
        read_intents,
        read_transition,
        set_host_record,
        unresolved_kernel_step_operation,
        write_transition,
    )

    # Reconciliation covers every assigned host: probing a subset could leave
    # a stale verified record for an unprobed host behind the gate.
    ctx, rejection = await _kernel_tool_context(
        expected_kernel, hosts, require_coverage=True
    )
    if rejection:
        return json.dumps(rejection)
    assert ctx is not None
    ticket, ticket_id, step_id = ctx["ticket"], ctx["ticket_id"], ctx["step_id"]
    spec, allowed = ctx["spec"], ctx["allowed"]

    unresolved = unresolved_kernel_step_operation(
        ticket,
        step_id,
        hosts=allowed,
        addresses=list(ctx["addresses"].values()),
    )
    if unresolved and unresolved.get("kind") != "reboot":
        return json.dumps(
            {
                "status": "indeterminate",
                "reason_code": "kernel_action_requires_reconciliation",
                "unresolved_operation": unresolved,
                "error": (
                    "this read-only probe cannot clear an unresolved install, "
                    "default selection, or repository cleanup command; a host "
                    "owner must reconcile it, and automated resumption is "
                    "currently unavailable"
                ),
            }
        )

    cf = ticket.get("custom_fields", {})
    transition = read_transition(cf, step_id)
    if unresolved and unresolved.get("kind") == "reboot":
        intent = read_intents(cf).get(unresolved.get("record_id"))
        unresolved_step = (
            intent.get("step_id")
            if isinstance(intent, dict)
            else unresolved.get("record_id")
        )
        if str(unresolved_step) != str(step_id):
            return json.dumps(
                {
                    "status": "rejected",
                    "reason_code": "reboot_reconciliation_wrong_step",
                    "error": (
                        "the unresolved reboot belongs to another plan step; restore "
                        "that step before reconciling its recorded reboot"
                    ),
                }
            )
        if isinstance(intent, dict) and not transition:
            return json.dumps(
                {
                    "status": "indeterminate",
                    "reason_code": "reboot_checkpoint_unavailable",
                    "error": (
                        "the reboot reservation has no matching durable checkpoint; "
                        "human host-owner intervention is required and automated "
                        "resumption is unavailable"
                    ),
                }
            )
        if (
            isinstance(intent, dict)
            and transition
            and transition.get("intent_id") != intent.get("intent_id")
        ):
            return json.dumps(
                {
                    "status": "rejected",
                    "reason_code": "reboot_intent_binding_mismatch",
                    "error": (
                        "the reboot checkpoint belongs to a different intent; human "
                        "host-owner intervention is required and automated "
                        "resumption is unavailable"
                    ),
                }
            )
        if isinstance(intent, dict) and (
            set(intent.get("hosts", [])) != set(allowed)
            or intent.get("addresses") != ctx["addresses"]
        ):
            return json.dumps(
                {
                    "status": "rejected",
                    "reason_code": "reboot_target_binding_changed",
                    "error": (
                        "the current host addresses do not match the approved reboot "
                        "pins; reconciliation was not started"
                    ),
                }
            )
    if transition and (
        set(transition.get("requested_hosts", [])) != set(allowed)
        or transition.get("addresses") != ctx["addresses"]
    ):
        return json.dumps(
            {
                "status": "rejected",
                "reason_code": "transition_target_binding_changed",
                "error": (
                    "the current host addresses do not match the recorded kernel "
                    "transition pins; verification was not started"
                ),
            }
        )
    from providers.rhel_kernel import host_reboot_pending

    policy = cf.get("directives", {}).get("kernel_reboot_policy", "always")
    if policy not in ("always", "if_needed"):
        return json.dumps(
            {"status": "rejected", "reason_code": "invalid_reboot_policy"}
        )
    old_version = int(transition.get("record_version", 0))
    tuning_required = transition.get("tuning_required") or ticket_requires_tuning(cf)
    changed_binding = transition and (
        transition.get("kernel_spec") != spec.to_dict()
        or transition.get("reboot_policy") != policy
    )
    if changed_binding:
        if any(host_reboot_pending(r) for r in transition.get("hosts", {}).values()):
            return json.dumps(
                {"status": "rejected", "reason_code": "transition_spec_changed"}
            )
        transition = {}
    if not transition:
        from agents.provisioning.kernel import authorized_kernel_hosts

        reboot_intent_id = (
            unresolved.get("record_id")
            if unresolved and unresolved.get("kind") == "reboot"
            else None
        )
        reboot_intent = read_intents(cf).get(reboot_intent_id, {})

        transition = new_transition(
            step_id,
            spec,
            sorted(authorized_kernel_hosts(ticket)),
            intent_id=reboot_intent_id,
            approval_request_id=reboot_intent.get("approval_request_id"),
            reboot_policy=policy,
        )
        transition["record_version"] = old_version

    if tuning_required:
        transition["tuning_required"] = True
    transition["requested_hosts"] = sorted(allowed)
    transition["addresses"] = dict(ctx["addresses"])
    # Invalidate the whole required set before any await on a probe: failure,
    # cancellation, or a process crash must never leave old success usable.
    prior_hosts = dict(transition.get("hosts", {}))
    for host in allowed:
        transition.setdefault("hosts", {})[host] = dict(
            prior_hosts.get(host, _fresh_host_record(host)),
            state="indeterminate",
            reboot_pending=host_reboot_pending(prior_hosts.get(host)),
            reconciled=False,
            error="reconciliation pending",
            post_boot_id=None,
            observed_kernel=None,
        )
    transition["state"] = "indeterminate"
    await write_transition(ticket_id, step_id, transition)
    results: dict[str, Any] = dict(ctx["refused"])
    for host in allowed:
        reachable, probe = await _probe_host(host, address=ctx["addresses"].get(host))
        prior = dict(prior_hosts.get(host, {}))
        if "dispatch_boot_id" in prior:
            prior["dispatch_boot_id"] = probe.boot_id if reachable and probe else None
        prior["reboot_pending"] = host_reboot_pending(prior_hosts.get(host))
        if not reachable or probe is None:
            record = dict(_fresh_host_record(host), **prior)
            record.update(
                {
                    "host": host,
                    "state": "indeterminate",
                    "post_boot_id": None,
                    "observed_kernel": None,
                    "reconciled": False,
                    "error": "unreachable" if not reachable else "unparsable probe",
                }
            )
            transition.setdefault("hosts", {})[host] = record
            from providers.rhel_kernel import transition_state

            transition["state"] = transition_state(transition["hosts"], allowed)
            await write_transition(ticket_id, step_id, transition)
            results[host] = dict(record)
            continue
        pending = host_reboot_pending(prior)
        changed_boot = bool(
            prior.get("pre_boot_id")
            and probe.boot_id
            and prior["pre_boot_id"] != probe.boot_id
        )
        if pending and not changed_boot:
            record = dict(
                prior,
                host=host,
                state="indeterminate",
                reboot_pending=True,
                post_boot_id=None,
                observed_kernel=probe.kernel,
                error="issued reboot has no changed boot identity",
            )
            transition.setdefault("hosts", {})[host] = record
            transition["state"] = "indeterminate"
            results[host] = dict(record)
            continue
        if changed_boot and pending:
            prior["reboot_pending"] = False
            prior["reboot_issued"] = True
        if probe.kernel == spec.release:
            from providers.rhel_kernel import host_verification_proved

            record = dict(_fresh_host_record(host), **prior)
            record["post_boot_id"] = probe.boot_id
            if not host_verification_proved(record, policy):
                record.update(
                    host=host,
                    state="indeterminate",
                    observed_kernel=probe.kernel,
                    error="approved policy requires a proved reboot",
                )
                transition.setdefault("hosts", {})[host] = record
                transition["state"] = "indeterminate"
                results[host] = dict(record)
                continue
            record.update(
                {
                    "host": host,
                    "post_boot_id": probe.boot_id,
                    "observed_kernel": probe.kernel,
                    "default_entry": probe.default_entry,
                    "reconciled": True,
                }
            )
            record["state"] = "verified"
            # A reconciliation may legitimately supersede a terminal failure
            # record (the operator fixed the host by hand): replace it.
            transition.setdefault("hosts", {}).pop(host, None)
            set_host_record(transition, host, record)
            results[host] = {
                "host": host,
                "state": "verified",
                "kernel": probe.kernel,
                "boot_id": probe.boot_id,
                "default_entry": probe.default_entry,
                "reconciled": True,
            }
        else:
            record = dict(_fresh_host_record(host), **prior)
            record.update(
                {
                    "host": host,
                    "observed_kernel": probe.kernel,
                    "post_boot_id": probe.boot_id,
                    "state": "kernel_mismatch",
                }
            )
            transition.setdefault("hosts", {}).pop(host, None)
            set_host_record(transition, host, record)
            results[host] = {
                "host": host,
                "state": "kernel_mismatch",
                "expected": spec.release,
                "running": probe.kernel,
                "boot_id": probe.boot_id,
            }
    await write_transition(ticket_id, step_id, transition)
    summary = _summarize(results)
    summary["transition_state"] = transition.get("state")
    return json.dumps(summary)


async def _capture_environment_one(
    host: str, address: str | None = None
) -> dict[str, Any]:
    """Capture environment snapshot for a single host (SSH to the pinned address)."""
    from providers.environment import (
        build_env_command,
        environment_fingerprint,
        parse_environment,
    )

    result = await _ssh.run(address or host, build_env_command(), timeout=30)
    if result.exit_code != 0:
        return {
            "host": host,
            "state": "unavailable",
            "error": result.stderr or result.stdout,
        }
    try:
        snapshot = parse_environment(result.stdout)
    except Exception as exc:
        return {"host": host, "state": "unavailable", "error": str(exc)}
    return {
        "host": host,
        "state": "ok",
        "snapshot": snapshot,
        "fingerprint": environment_fingerprint(snapshot),
    }


async def _run_repo_cleanup_one(
    host: str, address: str | None = None
) -> dict[str, Any]:
    """Remove the ticket repository file from one host (idempotent)."""
    from providers.rhel_kernel import build_repo_cleanup_command

    target = address or host
    result = await _ssh.run(
        target, build_repo_cleanup_command(), timeout=60, mutating=True
    )
    if result.exit_code != 0:
        ambiguous = result.exit_code in (-1, 255)
        return {
            "host": host,
            "state": "indeterminate" if ambiguous else "cleanup_failed",
            "remote_write_quiescent": not ambiguous,
            "reason_code": "cleanup_indeterminate" if ambiguous else "cleanup_failed",
            "error": result.stderr or result.stdout,
        }
    return {"host": host, "state": "clean", "remote_write_quiescent": True}


async def _write_repo_cleanup_checkpoint(
    ticket: dict[str, Any],
    step_id: int,
    spec: KernelSpec,
    hosts: list[str],
    addresses: dict[str, str],
    state: str,
) -> dict[str, Any]:
    """CAS the repository cleanup state into the current kernel transition."""
    from agents.provisioning.kernel import (
        new_transition,
        read_transition,
        write_transition,
    )

    cf = ticket.get("custom_fields", {})
    transition = copy.deepcopy(read_transition(cf, step_id))
    if not transition:
        transition = new_transition(
            step_id,
            spec,
            hosts,
            intent_id=None,
            approval_request_id=None,
            reboot_policy=(cf.get("directives") or {}).get(
                "kernel_reboot_policy", "always"
            ),
        )
        transition["addresses"] = dict(addresses)
        transition["requested_hosts"] = sorted(hosts)
    transition["repo_cleanup"] = {"state": state, "hosts": sorted(hosts)}
    stored = await write_transition(ticket.get("id", ""), step_id, transition)
    ticket.setdefault("custom_fields", {}).setdefault("kernel_transitions", {})[
        str(step_id)
    ] = copy.deepcopy(stored)
    return stored


@mcp.tool()
@_resolve_host_references
async def run_repo_cleanup(hosts: list[str]) -> str:
    """Remove this ticket's kernel repository file from the assigned hosts. Idempotent; runs at the end of the final kernel transition so the unauthenticated package source does not outlive the ticket."""
    await _ensure_init()
    from agents.provisioning.kernel import (
        canonicalize_targets,
        current_kernel_step,
        read_intents,
        read_transition,
        require_full_coverage,
        step_kernel_hosts,
        unresolved_kernel_step_operation,
    )
    from agents.server_utils import assert_ticket_active

    active = await assert_ticket_active()
    if active.get("status") == "rejected":
        return json.dumps(active)
    ticket = active.get("ticket", active)
    status = ticket.get("status")
    if status not in {"awaiting_provision", "awaiting_customer_guidance"}:
        return json.dumps(
            {
                "status": "rejected",
                "reason_code": "ticket_status_not_cleanup_safe",
                "error": (
                    "repository cleanup is allowed only while this kernel step "
                    "is provisioning or paused for customer guidance"
                ),
            }
        )
    # Recheck with the concrete status so claim fencing still applies after the
    # first read, including when an action paused the ticket before cleanup.
    fenced = await assert_ticket_active(expected_status=status)
    if fenced.get("status") == "rejected":
        return json.dumps(fenced)
    ticket = fenced.get("ticket", fenced)
    step = current_kernel_step(ticket)
    if step is None or not step[1].repo_url:
        return json.dumps(
            {
                "status": "rejected",
                "reason_code": "kernel_repository_not_in_current_step",
                "error": "the current kernel step does not declare a repository URL",
            }
        )
    step_id, spec = step
    allowed, refused, requested_as, addresses = canonicalize_targets(hosts, ticket)
    covered, detail = require_full_coverage(allowed, refused, ticket)
    if not covered:
        if not hosts or not allowed:
            return json.dumps(
                {
                    "status": "incomplete",
                    "reason_code": "cleanup_targets_empty_or_refused",
                    "results": refused,
                    "error": "no authorized hosts were observed for cleanup",
                }
            )
        return json.dumps(
            {"status": "rejected", "reason_code": "host_set_mismatch", **detail}
        )
    unresolved = unresolved_kernel_step_operation(
        ticket, step_id, hosts=allowed, addresses=list(addresses.values())
    )
    if unresolved:
        return json.dumps(
            {
                "status": "indeterminate",
                "reason_code": "kernel_action_requires_reconciliation",
                "unresolved_operation": unresolved,
                "error": (
                    "a prior kernel or repository cleanup command may still be "
                    "running; reconcile it with the host owner before retrying"
                ),
            }
        )
    existing_transition = read_transition(ticket.get("custom_fields", {}), step_id)
    if existing_transition and (
        set(existing_transition.get("requested_hosts", [])) != set(allowed)
        or existing_transition.get("addresses") != addresses
    ):
        return json.dumps(
            {
                "status": "rejected",
                "reason_code": "cleanup_target_binding_changed",
                "error": (
                    "the current host addresses do not match the kernel transition "
                    "pins; cleanup was not started because repository cleanup must "
                    "target the same machines as the recorded kernel actions"
                ),
                "recorded_hosts": existing_transition.get("requested_hosts", []),
            }
        )
    if not existing_transition:
        prior_intents = [
            intent
            for intent in read_intents(ticket.get("custom_fields", {})).values()
            if str(intent.get("step_id")) == str(step_id)
            and isinstance(intent.get("addresses"), dict)
        ]
        if any(
            set(intent["addresses"].values()) != set(addresses.values())
            for intent in prior_intents
        ):
            return json.dumps(
                {
                    "status": "rejected",
                    "reason_code": "cleanup_target_binding_changed",
                    "error": (
                        "the current host addresses do not match the prepared kernel "
                        "intent pins; cleanup was not started because repository "
                        "cleanup must target the same machines as the kernel actions"
                    ),
                }
            )
    plan_hosts = step_kernel_hosts(ticket)
    if plan_hosts is not None:
        plan_allowed, plan_refused, _, _ = canonicalize_targets(plan_hosts, ticket)
        plan_covered, plan_detail = require_full_coverage(
            plan_allowed, plan_refused, ticket
        )
        if not plan_covered:
            return json.dumps(
                {
                    "status": "rejected",
                    "reason_code": "plan_host_set_mismatch",
                    **plan_detail,
                }
            )

    if blocked := _kernel_policy_rejection(ticket, allowed):
        return json.dumps(blocked)

    try:
        await _write_repo_cleanup_checkpoint(
            ticket, step_id, spec, allowed, addresses, "started"
        )
    except Exception:
        return json.dumps(
            {
                "status": "rejected",
                "reason_code": "cleanup_reservation_failed",
                "error": (
                    "repository cleanup state changed or could not be reserved; "
                    "no host cleanup command was started"
                ),
            }
        )
    results: dict[str, Any] = dict(refused)
    raw = await asyncio.gather(
        *[_run_repo_cleanup_one(h, addresses.get(h)) for h in allowed],
        return_exceptions=True,
    )
    for host, result in zip(allowed, raw):
        if isinstance(result, Exception):
            results[host] = {
                "host": host,
                "state": "indeterminate",
                "remote_write_quiescent": False,
                "error": str(result),
            }
        else:
            results[host] = result
        results[host]["requested_as"] = requested_as.get(host, host)
    states = {r.get("state") for r in results.values() if isinstance(r, dict)}
    quiescent = all(
        isinstance(results.get(host), dict)
        and results[host].get("remote_write_quiescent") is True
        for host in allowed
    )
    cleanup_state = (
        "indeterminate"
        if not quiescent
        else "clean"
        if allowed and not refused and states == {"clean"}
        else "failed"
    )
    try:
        await _write_repo_cleanup_checkpoint(
            ticket, step_id, spec, allowed, addresses, cleanup_state
        )
    except Exception:
        cleanup_state = "indeterminate"
        for host in allowed:
            if isinstance(results.get(host), dict):
                results[host]["cleanup_state_persisted"] = False
    summary = _summarize(results)
    if cleanup_state == "clean":
        summary["status"] = "ok"
    elif cleanup_state == "indeterminate":
        summary["status"] = "indeterminate"
        summary["reason_code"] = "cleanup_outcome_indeterminate"
    else:
        summary["status"] = "incomplete"
    return json.dumps(summary)


@mcp.tool()
@_resolve_host_references
async def capture_environment_fingerprint(
    hosts: list[str],
) -> str:
    """Capture environment fingerprints for this ticket's assigned hosts. Returns per-host snapshots including kernel, arch, CPU topology, NUMA, tuned profile, THP, sysctls, and NIC configuration. The fingerprint is stable across reboots but changes when tuning or hardware changes."""
    await _ensure_init()
    from agents.provisioning.kernel import canonicalize_targets
    from agents.server_utils import assert_ticket_active

    active = await assert_ticket_active(expected_status="awaiting_provision")
    if active.get("status") == "rejected":
        return json.dumps(active)
    ticket = active.get("ticket", active)
    allowed, refused, requested_as, addresses = canonicalize_targets(hosts, ticket)
    results: dict[str, Any] = dict(refused)
    raw = await asyncio.gather(
        *[_capture_environment_one(h, addresses.get(h)) for h in allowed],
        return_exceptions=True,
    )
    for host, result in zip(allowed, raw):
        if isinstance(result, Exception):
            results[host] = {"state": "error", "error": str(result)}
        else:
            results[host] = result
        results[host]["requested_as"] = requested_as.get(host, host)
    return json.dumps(_summarize(results))


@mcp.tool()
async def get_private_config(harness_name: str, key: str) -> str:
    """Get approved harness installation or platform settings. For Crucible, key must be constraints, provisioning, or platform_contract; commands, secret bindings, and installation contracts remain service-only. Read operational guidance through get_skill_context."""
    await _ensure_init()
    if harness_name == "crucible" or organization_manages_harness(
        _skill_provider, harness_name
    ):
        try:
            result = await skill_config_view(
                _skill_provider, harness_name, key, "provisioning"
            )
        except Exception:
            return json.dumps(
                {"key": key, "value": None, "reason": "configuration_view_unavailable"}
            )
        return json.dumps({"key": key, "value": result})
    result = await _skill_provider.get_private_config(harness_name, key)
    if result is None:
        return json.dumps(
            {
                "key": key,
                "value": None,
                "message": f"No private config for {harness_name}.{key}",
            }
        )
    return json.dumps({"key": key, "value": result})


async def get_registered_tools() -> list[ToolDefinition]:
    """Introspect this server's registered @mcp.tool() functions.

    Returns ToolDefinition objects (name, description, input_schema) for
    every tool this server exposes over MCP. Useful for tests and tooling
    that need to inspect schemas without spawning the actual subprocess.
    """
    tools = await mcp.list_tools()
    return [
        ToolDefinition(
            name=t.name,
            description=t.description or "",
            input_schema=t.parameters,
        )
        for t in tools
    ]


if __name__ == "__main__":
    mcp.run()
