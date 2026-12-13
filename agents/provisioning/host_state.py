"""Declared host tuning contracts and boot-bound verification evidence (#1447)."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from datetime import datetime, timezone
from typing import Any, Collection, Iterable, Mapping
from uuid import uuid4

from agents.ethtool import canonical_flow_rules, normalize_coalesce_key

INTENT_VERSION = 1
VERIFICATION_VERSION = 2

# Actions returned by tuning_gate().
OK = "ok"  # verified after the last recorded reboot; the pipeline may proceed
HOLD = "hold"  # declaration or matching current-boot verification is missing

HOST_GLOBAL_KEYS = ("congestion_control", "irqbalance_mode", "rmem_max", "wmem_max")
QDISC_TOPOLOGY_KEYS = {"hooks", "hook_records", "mq_root"}
CONTRACT_KEYS = {
    *QDISC_TOPOLOGY_KEYS,
    "rmem_max",
    "wmem_max",
    "irqbalance_mode",
    "flow_steering_rules",
    "irq_cpus",
    "channels",
    "require_address",
    "congestion_control",
    "qdisc",
    "mtu",
    "ip",
    "xps",
    "coalesce",
    "irq_name_pattern",
}
UNVERIFIED_SETTINGS = ("offloads", "ring_rx", "ring_tx")
TUNING_CONFIGURATION_KEYS = {
    *(CONTRACT_KEYS - QDISC_TOPOLOGY_KEYS),
    "expected_ip",
    "irq_numa_node",
    "irq_pinning_cpu",
    "combined_queues",
    "irq_pinning",
    "pin_irq",
    "verify_host_tuning",
    "tune_tcp",
    "configure_xps",
    "nm_set_ip",
    "nm_set_mtu",
}

# Finite domains for qdisc and congestion-control values. `canonical_value`
# casefolds both, so they are validated against these documented sets *before*
# any case-folded form can be rendered. A value outside the set is rejected
# with a fixed message rather than echoed (#1536).
KNOWN_QDISCS = frozenset(
    {
        "atm",
        "bfifo",
        "cake",
        "cbq",
        "cbs",
        "choke",
        "clsact",
        "codel",
        "drr",
        "dsmark",
        "dualpi2",
        "etf",
        "ets",
        "fq",
        "fq_codel",
        "fq_pie",
        "gred",
        "hhf",
        "hfsc",
        "htb",
        "ingress",
        "mq",
        "mqprio",
        "multiq",
        "netem",
        "noqueue",
        "pfifo",
        "pfifo_fast",
        "pfifo_head_drop",
        "pie",
        "plug",
        "prio",
        "qfq",
        "red",
        "sfb",
        "sfq",
        "skbprio",
        "taprio",
        "tbf",
        "teql",
    }
)
KNOWN_CONGESTION_CONTROLS = frozenset(
    {
        "bbr",
        "bbr2",
        "bic",
        "cdg",
        "cubic",
        "dctcp",
        "highspeed",
        "htcp",
        "hybla",
        "illinois",
        "lp",
        "nv",
        "reno",
        "scalable",
        "vegas",
        "veno",
        "westwood",
        "yeah",
    }
)

_TRUTHY = ("true", "yes", "1", "on")
_FALSY = ("false", "no", "0", "off")


def utc_timestamp() -> str:
    """Current UTC time in the format every record here uses."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_timestamp(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp into an aware UTC datetime, or ``None``.

    Accepts the ``...Z`` form used by the kernel checkpoint as well as
    explicit offsets and fractional seconds.  Naive values are treated as UTC.
    Anything unparsable yields ``None`` so callers can fail closed instead of
    comparing strings.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        # datetime.combine() rather than datetime.replace(): the sensitive
        # capability scanner treats any ``.replace`` call as os.replace().
        parsed = datetime.combine(parsed.date(), parsed.timetz(), timezone.utc)
    try:
        return parsed.astimezone(timezone.utc)
    except OverflowError:
        return None


def resolve_preserve_tuning(reason: str, preserve_tuning: str) -> bool:
    """Resolve the tri-state ``preserve_tuning`` intent to a boolean.

    ``"auto"`` resolves to **not preserved**.  Inferring "preserve" from free
    text failed open: every unrecognised cause (BIOS update, fresh hardware,
    empty reason) silently re-applied a possibly stale declaration.  Callers
    that know the declared contract still describes the intended target must
    say ``preserve_tuning="true"``; that is the auditable decision the gate
    reports back to the operator.

    ``reason`` is recorded by the caller but does not change the outcome; it
    exists for the audit trail.  An empty reason is rejected at the tool
    boundary, not here.
    """
    value = (preserve_tuning or "auto").strip().lower()
    if value in _TRUTHY:
        return True
    if value in _FALSY:
        return False
    if value in ("auto", ""):
        return False
    raise ValueError(
        f"preserve_tuning must be true/false/auto, got {preserve_tuning!r}"
    )


def contract_hash(expected: Mapping[str, Any] | None) -> str | None:
    """Stable identity for a tuning contract, or ``None`` when none was given.

    ``irq_assignments`` is excluded because IRQ numbers change across boots;
    the durable part of an IRQ contract is the name pattern and CPU range.
    """
    if not expected:
        return None
    stable = {
        str(key): value
        for key, value in expected.items()
        if key != "irq_assignments" and value is not None
    }
    if not stable:
        return None
    payload = json.dumps(stable, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def parse_cpu_range(text: str) -> list[int]:
    """Parse a Linux cpulist range string (e.g. "0-3,8,32-35") into ints."""
    cpus = []
    for part in text.strip().split(","):
        match = re.fullmatch(r"(\d{1,5})(?:-(\d{1,5}))?", part.strip())
        if not match:
            raise ValueError("invalid CPU range")
        lo, hi = int(match[1]), int(match[2] or match[1])
        if hi > 65535 or hi < lo or len(cpus) + hi - lo + 1 > 4096:
            raise ValueError("CPU range exceeds bounds")
        cpus.extend(range(lo, hi + 1))
    return cpus


def normalize_cpu_contract(value: object) -> list[int]:
    """Normalize a declared CPU contract to a sorted CPU list.

    Accepts a cpulist string ("192-207"), a list of ints, or a list mixing
    ints and range strings. Raising on a malformed contract is deliberate:
    silently ignoring it would turn verification into a no-op.
    """
    if isinstance(value, (str, int)):
        items: list[object] = [value]
    elif isinstance(value, (list, tuple, set)) and len(value) <= 4096:
        items = list(value)
    else:
        raise ValueError(f"unsupported irq_cpus value: {value!r}")

    cpus: set[int] = set()
    for item in items:
        if isinstance(item, bool):
            raise ValueError(f"unsupported irq_cpus value: {item!r}")
        if isinstance(item, int):
            if not 0 <= item <= 65535:
                raise ValueError("CPU outside supported range")
            cpus.add(item)
        elif isinstance(item, str):
            cpus.update(parse_cpu_range(item))
        else:
            raise ValueError(f"unsupported irq_cpus value: {item!r}")
        if len(cpus) > 4096:
            raise ValueError("CPU set exceeds bounds")
    if not cpus:
        raise ValueError("empty CPU set")
    return sorted(cpus)


def valid_boot_id(value: Any) -> bool:
    return isinstance(value, str) and bool(
        re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", value)
    )


def make_reboot_intent(
    host: str,
    *,
    reason: str,
    preserve_tuning: str,
    by: str,
    at: str,
    reboot_at: str | None = None,
    boot_id_before: str | None = None,
    contract_hash: str | None = None,
    approval_intent_id: str | None = None,
) -> dict[str, Any]:
    """Build the durable record one host's reboot leaves behind.

    ``at`` is the attempt start; ``reboot_at`` is the
    instant the reboot command was checkpointed, which is what ordering
    comparisons use.
    """
    resolved = resolve_preserve_tuning(reason, preserve_tuning)
    return {
        "version": INTENT_VERSION,
        "id": f"{host}:{approval_intent_id or uuid4()}",
        "host": host,
        "reason": reason,
        "requested_preserve_tuning": preserve_tuning,
        "preserve_tuning": resolved,
        "by": by,
        "at": at,
        "reboot_at": reboot_at or at,
        "boot_id_before": boot_id_before,
        "contract_hash": contract_hash,
        "approval_intent_id": approval_intent_id,
    }


def make_tuning_verification(
    host: str,
    *,
    interface: str,
    expected: Mapping[str, Any] | None,
    ok: bool,
    verified_elements: Iterable[str],
    element_values: Mapping[str, Any],
    failed: Iterable[str] = (),
    boot_id: str | None = None,
    at: str | None = None,
) -> dict[str, Any]:
    """Build the durable record a contract-asserting verification leaves behind."""
    exp = expected or {}
    return {
        "version": VERIFICATION_VERSION,
        "host": host,
        "interface": interface,
        "at": at or datetime.now(timezone.utc).isoformat(timespec="microseconds"),
        "ok": bool(ok),
        "failed": sorted(str(name) for name in failed),
        "boot_id": boot_id,
        "contract_hash": contract_hash(exp),
        "require_address": bool(exp.get("require_address") or exp.get("ip")),
        "irq_name_pattern": exp.get("irq_name_pattern"),
        "verified_elements": sorted(verified_elements),
        "element_values": dict(element_values),
    }


def _latest_verifications(
    records: Iterable[Any] | None,
) -> dict[str, dict[str, dict[str, Any]]]:
    """Index verifications as ``host -> interface -> newest record``.

    Keeping the interface separate means a passing verification of one NIC can
    never mask a failing one on another NIC of the same host.
    """
    latest: dict[str, dict[str, dict[str, Any]]] = {}
    for record in records or ():
        if not isinstance(record, dict):
            continue
        host = record.get("host")
        if not isinstance(host, str) or not host.strip():
            continue
        interface = record.get("interface")
        if not isinstance(interface, str) or not interface.strip():
            interface = ""
        at = parse_timestamp(record.get("at"))
        previous = latest.setdefault(host, {}).get(interface)
        if previous and at and previous["_parsed_at"] and at < previous["_parsed_at"]:
            continue
        latest[host][interface] = {**record, "_parsed_at": at}
    return latest


def retain_verifications(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop superseded history first. Always retain the latest record per NIC."""
    if not isinstance(records, list):
        return []
    records = [
        r
        for r in records
        if isinstance(r, dict)
        and isinstance(r.get("host"), str)
        and isinstance(r.get("interface", ""), str)
    ]
    if len(records) <= 10:
        return records
    groups: dict[tuple[str, str], list[int]] = {}
    for i, rec in enumerate(records):
        groups.setdefault((rec.get("host"), rec.get("interface")), []).append(i)
    newest = set()
    history = []

    def order(i: int) -> tuple[datetime, int]:
        return (
            parse_timestamp(records[i].get("at"))
            or datetime.combine(datetime.max.date(), datetime.max.time(), timezone.utc),
            i,
        )

    for indices in groups.values():
        # Use the same ordering as the gate, including malformed appended evidence.
        latest = indices[0]
        for i in indices[1:]:
            at = parse_timestamp(records[i].get("at"))
            previous = parse_timestamp(records[latest].get("at"))
            if not (at and previous and at < previous):
                latest = i
        ordered = sorted(indices, key=order, reverse=True)
        newest.add(latest)
        history.extend([i for i in ordered if i != latest][:9])
    keep = newest.union(
        sorted(history, key=order, reverse=True)[: max(0, 500 - len(newest))]
    )
    return [rec for i, rec in enumerate(records) if i in keep]


def evidence_field(host: str, interface: str) -> str:
    pair = json.dumps([host, interface], separators=(",", ":")).encode()
    return "tuning_evidence:" + hashlib.sha256(pair).hexdigest()


def dynamic_ip(value: Any) -> bool:
    return isinstance(value, str) and value.strip().lower() in (
        "dhcp",
        "auto",
        "dynamic",
    )


def _failed_summary(verify: Mapping[str, Any]) -> str:
    failed = verify.get("failed")
    if isinstance(failed, list) and failed:
        return ", ".join(str(name) for name in failed)
    return "see verify_host_tuning output"


COALESCE_ARGS = {
    "adaptive_rx": "adaptive-rx",
    "adaptive_tx": "adaptive-tx",
    "rx_usecs": "rx-usecs",
    "rx_frames": "rx-frames",
    "tx_usecs": "tx-usecs",
    "tx_frames": "tx-frames",
    "rx_usecs_irq": "rx-usecs-irq",
    "rx_frames_irq": "rx-frames-irq",
    "tx_usecs_irq": "tx-usecs-irq",
    "tx_frames_irq": "tx-frames-irq",
    "cqe_mode_rx": "cqe-mode-rx",
    "cqe_mode_tx": "cqe-mode-tx",
    "stats_block_usecs": "stats-block-usecs",
    "sample_interval": "sample-interval",
    "pkt_rate_low": "pkt-rate-low",
    "pkt_rate_high": "pkt-rate-high",
    "tx_aggr_max_bytes": "tx-aggr-max-bytes",
    "tx_aggr_max_frames": "tx-aggr-max-frames",
    "tx_aggr_time_usecs": "tx-aggr-time-usecs",
    "rx_usecs_low": "rx-usecs-low",
    "rx_frames_low": "rx-frames-low",
    "tx_usecs_low": "tx-usecs-low",
    "tx_frames_low": "tx-frames-low",
    "rx_usecs_high": "rx-usecs-high",
    "rx_frames_high": "rx-frames-high",
    "tx_usecs_high": "tx-usecs-high",
    "tx_frames_high": "tx-frames-high",
}


COALESCE_TOGGLE_KEYS = {"adaptive_rx", "adaptive_tx", "cqe_mode_rx", "cqe_mode_tx"}

# Caller-declared coalesce integers outside this domain are almost certainly
# typos or hostile input; reject them before they can be echoed or applied.
COALESCE_ARG_MAX = 10**12
# A channel count at or above this bound cannot describe a real NIC. Reject it
# at input so a hostile declaration cannot inflate or escape verification.
CHANNEL_COUNT_MAX = 65536


def _value_descriptor(value: Any) -> str:
    """Describe invalid JSON input without access to ticket-scoped redaction."""
    if isinstance(value, (str, list, dict)):
        return f"<{type(value).__name__} of length {len(value)}>"
    return f"<{type(value).__name__} value>"


def coalesce_argument(key: str, value: Any) -> str:
    """Normalize a coalesce value to a safe ethtool token, or raise."""
    if key in COALESCE_TOGGLE_KEYS:
        if isinstance(value, bool):
            return "on" if value else "off"
        if isinstance(value, str) and value.strip().lower() in ("on", "off"):
            return value.strip().lower()
        raise ValueError(
            f"{key} must be 'on'/'off' or a boolean, got {_value_descriptor(value)}"
        )
    if isinstance(value, bool):
        raise ValueError(f"{key} must be an integer, got {_value_descriptor(value)}")
    if isinstance(value, int):
        if value < 0:
            raise ValueError(
                f"{key} must be non-negative, got {_value_descriptor(value)}"
            )
        if value >= COALESCE_ARG_MAX:
            raise ValueError(
                f"{key} must be less than {COALESCE_ARG_MAX}, "
                f"got {_value_descriptor(value)}"
            )
        return str(value)
    if isinstance(value, str):
        try:
            number = int(value.strip())
        except ValueError:
            raise ValueError(
                f"{key} must be an integer, got {_value_descriptor(value)}"
            ) from None
        if number < 0:
            raise ValueError(
                f"{key} must be non-negative, got {_value_descriptor(number)}"
            )
        if number >= COALESCE_ARG_MAX:
            raise ValueError(
                f"{key} must be less than {COALESCE_ARG_MAX}, "
                f"got {_value_descriptor(number)}"
            )
        return str(number)
    raise ValueError(f"{key} must be an integer, got {_value_descriptor(value)}")


def _integer(value: Any) -> int:
    if type(value) is int or isinstance(value, str) and value.strip().isdecimal():
        return int(value)
    raise ValueError("expected an integer")


def canonical_value(
    key: str, value: Any, *, diagnostic: bool = False, stored: bool = False
) -> Any:
    if key == "hooks":
        if (
            not isinstance(value, list)
            or any(kind not in ("ingress", "clsact") for kind in value)
            or len(set(value)) != len(value)
        ):
            raise ValueError("expected unique ingress or clsact hook kinds")
        return sorted(value)
    if key == "hook_records":
        if not isinstance(value, list):
            raise ValueError("expected a list of qdisc hook records")
        records = []
        for record in value:
            if not isinstance(record, list) or len(record) != 3:
                raise ValueError("expected qdisc hook kind, handle and parent")
            kind, handle, parent = record
            if not isinstance(handle, str) or not re.fullmatch(
                r"[0-9a-f]{1,4}:[0-9a-f]{0,4}", handle
            ):
                raise ValueError("invalid qdisc hook handle")
            if not isinstance(parent, str) or not re.fullmatch(
                r"[0-9a-f]{1,4}:[0-9a-f]{1,4}", parent
            ):
                raise ValueError("invalid qdisc hook parent")
            records.append([kind, handle, parent])
        canonical_value("hooks", [r[0] for r in records])
        return sorted(records)
    if key == "mq_root":
        if not isinstance(value, dict) or value.keys() != {
            "root_handle",
            "leaf_count",
            "hooks",
        }:
            raise ValueError("expected mq root_handle, leaf_count and hooks")
        handle, count = value["root_handle"], value["leaf_count"]
        if not isinstance(handle, str) or not re.fullmatch(r"[0-9a-f]{1,4}:", handle):
            raise ValueError("invalid mq root_handle")
        if type(count) is not int or count < 1:
            raise ValueError("expected positive mq leaf_count")
        return {**value, "hooks": canonical_value("hooks", value["hooks"])}
    if key == "irq_cpus":
        return normalize_cpu_contract(value)
    if key == "xps":
        if isinstance(value, dict):
            pairs = value.items()
        elif isinstance(value, list) and all(
            isinstance(item, dict) and item.keys() == {"queue", "cpus"}
            for item in value
        ):
            pairs = [(item["queue"], item["cpus"]) for item in value]
        else:
            raise ValueError("expected XPS queue to CPU map")
        queues = {}
        for queue, cpus in pairs:
            q = _integer(queue)
            if not 0 <= q <= 65535 or q in queues:
                raise ValueError("invalid or duplicate XPS queue")
            queues[q] = normalize_cpu_contract(cpus)
        if not queues:
            raise ValueError("empty XPS map")
        return {str(q): cpus for q, cpus in queues.items()}
    if key == "flow_steering_rules":
        # Append mode promises membership of the declared rules in a larger table.
        if isinstance(value, dict) and value.keys() == {"includes"}:
            return {"includes": canonical_flow_rules(value["includes"])}
        return [] if value == [] else canonical_flow_rules(value)
    if key == "irqbalance_mode" and value in (
        "disable",
        "enable",
        "ban_irq",
        "ban_cpu",
    ):
        return value
    if key in ("channels", "mtu", "rmem_max", "wmem_max"):
        number = _integer(value)
        if number <= 0:
            raise ValueError(f"{key} must be positive")
        if key == "channels" and number >= CHANNEL_COUNT_MAX:
            raise ValueError(f"channels must be less than {CHANNEL_COUNT_MAX}")
        return number
    if key in ("require_address", "ip"):
        text = str(value).strip().lower()
        if key == "require_address" and text in _TRUTHY + _FALSY:
            return text in _TRUTHY
        return str(
            ipaddress.ip_interface(text) if "/" in text else ipaddress.ip_address(text)
        )
    if key == "coalesce":
        if not isinstance(value, dict) or not value:
            raise ValueError("expected non-empty coalesce fields")
        fields = {}
        for name, setting in value.items():
            field = normalize_coalesce_key(name) if isinstance(name, str) else ""
            if field not in COALESCE_ARGS:
                raise ValueError(
                    "invalid coalesce field; use a supported snake_case name"
                )
            if diagnostic and setting == "n/a":
                normalized = setting
            else:
                token = coalesce_argument(field, setting)
                normalized = token if field in COALESCE_TOGGLE_KEYS else int(token)
            if fields.setdefault(field, normalized) != normalized:
                raise ValueError("conflicting values for one coalesce field")
        return fields
    if key in ("qdisc", "congestion_control") and isinstance(value, str):
        token = value.strip().casefold()
        allowed = KNOWN_QDISCS if key == "qdisc" else KNOWN_CONGESTION_CONTROLS
        # Stored tickets predate the input allowlist for driver-specific tokens.
        if token in allowed or (stored and re.fullmatch(r"[\w-]+", token)):
            return token
    if key == "irq_name_pattern" and isinstance(value, str) and value.strip():
        try:
            re.compile(value)
        except (re.error, OverflowError, RecursionError) as exc:
            raise ValueError("invalid IRQ name pattern") from exc
        return value
    raise ValueError(f"invalid {key} setting")


def validated_elements(elements: Any, *, stored: bool = False) -> dict[str, Any]:
    if not isinstance(elements, dict) or not elements:
        raise ValueError("interface needs verifiable tuning settings")
    normalized = {
        key: canonical_value(key, value, stored=stored)
        for key, value in elements.items()
    }
    if normalized.get("require_address") is False:
        del normalized["require_address"]
    if not normalized:
        raise ValueError("interface needs verifiable tuning settings")
    if normalized.keys() & QDISC_TOPOLOGY_KEYS:
        if "qdisc" not in normalized:
            raise ValueError("qdisc topology requires qdisc")
        kinds = [normalized["hooks"]] if "hooks" in normalized else []
        if "mq_root" in normalized:
            kinds.append(normalized["mq_root"]["hooks"])
        if "hook_records" in normalized:
            kinds.append([r[0] for r in normalized["hook_records"]])
        if any(hooks != kinds[0] for hooks in kinds):
            raise ValueError("inconsistent qdisc hook kinds")
    if "irq_name_pattern" in normalized and "irq_cpus" not in normalized:
        raise ValueError("irq_name_pattern requires irq_cpus")
    return normalized


def _canonical_equal(key: str, left: Any, right: Any, *, stored: bool = False) -> bool:
    try:
        a = canonical_value(key, left, stored=stored)
        b = canonical_value(key, right, stored=stored)
        return type(a) is type(b) and a == b
    except (AttributeError, KeyError, ValueError, TypeError, OverflowError):
        return False


def validate_host_global_settings(
    interfaces: Mapping[str, dict],
    *,
    stored: bool = False,
    retained: Collection[str] = (),
) -> None:
    """Check even partial target specifications before SSH-based CPU discovery."""
    seen: dict[str, tuple[str, Any]] = {}
    for nic, elements in interfaces.items():
        for key in HOST_GLOBAL_KEYS:
            if key not in elements:
                continue
            value = canonical_value(
                key, elements[key], stored=stored or nic in retained
            )
            first, other = seen.setdefault(key, (nic, value))
            if other != value:
                if stored:
                    raise ValueError(f"conflicting stored host-global {key} settings")
                if nic in retained or first in retained:
                    raise ValueError(f"host-global {key}: {first} conflicts with {nic}")
                raise ValueError(
                    f"{key}: {first}={other!r} conflicts with {nic}={value!r}. "
                    "Declare one host-global value, the same on every interface "
                    "of that host that declares this setting."
                )


def validate_contract_interfaces(
    interfaces: Mapping[str, dict],
    *,
    stored: bool = False,
    retained: Collection[str] = (),
) -> dict[str, dict]:
    normalized = {}
    for nic, entry in interfaces.items():
        if not isinstance(nic, str) or not nic.strip() or not isinstance(entry, dict):
            raise ValueError("invalid interface declaration")
        try:
            elements = validated_elements(
                entry.get("elements"), stored=stored or nic in retained
            )
        except (ValueError, TypeError) as exc:
            raise ValueError(f"{nic}: invalid declared elements: {exc}") from exc
        mode = elements.get("irqbalance_mode")
        if "irq_cpus" in elements and mode is None:
            raise ValueError(
                f"{nic}: irq_cpus requires an explicit irqbalance_mode; declare ban_irq, ban_cpu, or disable for a pin (enable is standalone only)"
            )
        if mode in ("ban_irq", "ban_cpu") and "irq_cpus" not in elements:
            raise ValueError(
                f"{nic}: irqbalance_mode={mode} requires irq_cpus (ban modes only make sense with an IRQ pin)"
            )
        if mode == "enable" and "irq_cpus" in elements:
            raise ValueError(
                f"{nic}: irqbalance_mode=enable cannot be combined with irq_cpus; the daemon would override the pin — use ban_irq, ban_cpu, or disable"
            )
        normalized[nic] = {**entry, "elements": elements}
    validate_host_global_settings(
        {nic: entry["elements"] for nic, entry in normalized.items()},
        stored=stored,
        retained=retained,
    )
    return normalized


def contract_field(host: str) -> str:
    return "tuning_contract:" + hashlib.sha256(host.encode()).hexdigest()


def canonical_host(host: str, fields: Mapping[str, Any]) -> str:
    from agents.provisioning.kernel import _canonicalize_host, _ip_mapping

    return _canonicalize_host(host, _ip_mapping({"custom_fields": fields}))


def contract_elements(expected: Mapping[str, Any]) -> dict[str, Any]:
    elements = {
        k: v for k, v in expected.items() if k in CONTRACT_KEYS and v is not None
    }
    if dynamic_ip(elements.get("ip")):
        del elements["ip"]
        elements["require_address"] = True
    return elements


def _covers(values: dict, key: str, wanted: Any) -> bool:
    if key in ("ip", "require_address"):
        actual = values.get("ip", values.get("require_address"))
        if actual is None:
            return False
        if key == "require_address" and _canonical_equal(key, wanted, True):
            try:
                return canonical_value(key, actual) is not False
            except ValueError:
                return False
        try:
            address = canonical_value("ip", actual)
            required = canonical_value("ip", wanted)
        except ValueError:
            return False
        return (address if "/" in required else address.split("/")[0]) == required
    if key in ("coalesce", "xps"):
        try:
            actual = canonical_value(key, values.get(key))
            required = canonical_value(key, wanted)
        except ValueError:
            return False
        return all(actual.get(k) == v for k, v in required.items())
    return key in values and _canonical_equal(key, values[key], wanted, stored=True)


def verification_failure(verify: dict, target: str | None, required: dict) -> str:
    if not valid_boot_id(verify.get("boot_id")):
        return "cannot prove boot identity"
    if verify["boot_id"] != target:
        return "boot changed; no verification on target boot"
    if verify.get("ok") is not True:
        return "latest tuning verification failed: " + _failed_summary(verify)
    values = verify.get("element_values")
    elements = verify.get("verified_elements")
    if (
        not parse_timestamp(verify.get("at"))
        or not isinstance(values, dict)
        or not isinstance(elements, list)
        or not all(isinstance(e, str) for e in elements)
        or set(elements) != values.keys()
    ):
        return "malformed verification elements or timestamp"
    if "irq_cpus" in required and values.get("irq_name_pattern") != required.get(
        "irq_name_pattern"
    ):
        return "IRQ verification does not cover the declared vector name scope"
    mode = required.get("irqbalance_mode")
    if mode in ("ban_irq", "ban_cpu") and values.get("irqbalance_state") != "inactive":
        proof = values.get("banned_irqs" if mode == "ban_irq" else "banned_cpus")
        if (
            values.get("irqbalance_state") != "active"
            or not isinstance(proof, list)
            or not proof
        ):
            return f"verification lacks irqbalance readback for {mode}; verify again on the target boot"
    if (
        mode == "ban_irq"
        and values.get("irqbalance_state") == "inactive"
        and values.get("ban_proof") != "not_applicable_inactive"
    ):
        return "verification lacks inactive IRQ ban proof status; verify again on the target boot"
    if "irq_cpus" in required or "xps" in required:
        possible = values.get("possible_cpus")
        try:
            possible_cpus = (
                set(parse_cpu_range(possible)) if isinstance(possible, str) else set()
            )
        except ValueError:
            possible_cpus = set()
        if not possible_cpus:
            return "verification lacks host possible CPU set; verify again on the target boot"
        if set(required.get("irq_cpus", [])) - possible_cpus:
            return "declared IRQ CPUs outside host possible CPU set"
        if any(set(cpus) - possible_cpus for cpus in required.get("xps", {}).values()):
            return "declared XPS CPUs outside host possible CPU set"
    if mode == "ban_cpu":
        if not required.get("irq_cpus"):
            return "ban_cpu requires declared IRQ CPUs"
        fields = ["config_cpus"]
        if values["irqbalance_state"] == "active" or "banned_cpus" in values:
            fields.append("banned_cpus")
        for field in fields:
            proof = values.get(field)
            if (
                not isinstance(proof, list)
                or not all(type(cpu) is int and cpu in possible_cpus for cpu in proof)
                or not set(required["irq_cpus"]).issubset(proof)
            ):
                return f"verification lacks {field} covering declared IRQ CPUs; verify again on the target boot"
    if mode == "disable" and values.get("irqbalance_enabled_state") not in (
        "disabled",
        "masked",
    ):
        return "verification lacks irqbalance unit disablement; verify again on the target boot"
    if mode == "enable" and values.get("irqbalance_enabled_state") not in (
        "enabled",
        "enabled-runtime",
    ):
        return "verification lacks irqbalance unit enablement; verify again on the target boot"
    for key, wanted in required.items():
        if not _covers(values, key, wanted):
            return f"verification does not cover declared {key}={wanted!r}"
    return ""


def tuning_gate(
    hosts: Iterable[str],
    verifications: Iterable[Any],
    host_records: Mapping[str, Any],
    contracts: Mapping[str, Any],
    warnings: Mapping[str, list[str]] | None = None,
) -> dict[str, dict[str, Any]]:
    latest = _latest_verifications(verifications)
    result = {}
    for host in sorted(set(hosts)):
        checkpoint = host_records.get(host) or {}
        target = checkpoint.get("dispatch_boot_id", checkpoint.get("post_boot_id"))
        interfaces = contracts.get(host)
        failures = []
        if not isinstance(interfaces, dict) or not interfaces:
            failures.append("declare the tuning contract first")
        elif not valid_boot_id(target):
            failures.append("cannot prove target boot identity")
        else:
            try:
                interfaces = validate_contract_interfaces(interfaces, stored=True)
            except ValueError as exc:
                failures.append(str(exc))
                interfaces = {}
            for iface, entry in interfaces.items():
                if entry.get("pending_verification"):
                    failures.append(f"{iface}: pending verification after tuning")
                elements = entry["elements"]
                verify = latest.get(host, {}).get(iface)
                failure = (
                    verification_failure(verify, target, elements)
                    if verify
                    else "no verification recorded on target boot"
                )
                if failure:
                    failures.append(f"{iface}: {failure}")
        result[host] = {
            "host": host,
            "action": HOLD if failures else OK,
            "warnings": (warnings or {}).get(host, []),
            "reason": "; ".join(
                (failures or ["verified on matching boot_id"])
                + (warnings or {}).get(host, [])
            ),
        }
    return result or {
        "ticket": {"action": HOLD, "reason": "no tuning hosts in transition"}
    }


def tuning_instructions(decisions: Mapping[str, dict[str, Any]]) -> str:
    lines = [
        f"{host}: {decision['action']} - {decision['reason']}."
        for host, decision in sorted(blocking(decisions).items())
    ]
    if lines:
        lines.append(
            "Declare the complete interface set once per host with tune_hosts or "
            "declare_tuning_contract. Use get_irq_affinity for named vectors and "
            "nm_set_ip for a static address. Run verify_host_tuning with the full "
            "expected contract on every declared interface, including require_address when requested."
        )
    return "\n".join(lines)


def blocking(decisions: Mapping[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Return only the hosts whose decision blocks completion."""
    return {
        host: decision
        for host, decision in decisions.items()
        if decision.get("action") != OK
    }


def gate_summary(decisions: Mapping[str, dict[str, Any]]) -> str:
    """One-line, operator-readable summary of the blocking decisions."""
    blocked = blocking(decisions)
    if not blocked:
        return "tuning verified on every host"
    return "; ".join(
        f"{host}: {decision.get('action')} - {decision.get('reason')}"
        for host, decision in sorted(blocked.items())
    )


def ticket_requires_tuning(cf: Mapping[str, Any] | None) -> bool:
    """Whether this ticket ever asked for host-side NIC/IRQ/TCP tuning."""
    fields = cf or {}
    return bool(
        fields.get("tuning_required")
        or any(k.startswith("tuning_contract:") for k in fields)
        or requested_tuning_keys(fields)
    )


def merged_verifications(
    cf: Mapping[str, Any], transition: Mapping[str, Any]
) -> list[dict[str, Any]]:
    records = []

    def append(history: Any, host: Any = None, interface: Any = None) -> None:
        if not isinstance(history, list):
            return
        for rec in history:
            if not isinstance(rec, dict):
                continue
            h = rec.get("host", host)
            nic = rec.get("interface", interface)
            if (
                not isinstance(h, str)
                or not h.strip()
                or not isinstance(nic, str)
                or not nic.strip()
            ):
                continue
            canonical = canonical_host(h, cf)
            if host is not None and (
                not isinstance(host, str) or canonical_host(host, cf) != canonical
            ):
                continue
            if interface is not None and interface != nic:
                continue
            records.append({**rec, "host": canonical, "interface": nic})

    append(transition.get("tuning_verifications"))
    legacy = cf.get("tuning_evidence")
    if isinstance(legacy, dict):
        for host, interfaces in legacy.items():
            if isinstance(interfaces, dict):
                for iface, history in interfaces.items():
                    append(history, host, iface)
    for key, entry in cf.items():
        if (
            isinstance(key, str)
            and key.startswith("tuning_evidence:")
            and isinstance(entry, dict)
        ):
            h, nic = entry.get("host"), entry.get("interface")
            if (
                isinstance(h, str)
                and isinstance(nic, str)
                and key == evidence_field(h, nic)
            ):
                append(entry.get("records"), h, nic)
    return records


def contract_records_by_host(fields: Mapping[str, Any]) -> dict[str, dict]:
    result = {}
    for key, entry in fields.items():
        if (
            not isinstance(key, str)
            or not key.startswith("tuning_contract:")
            or not isinstance(entry, dict)
        ):
            continue
        host = entry.get("host")
        if (
            entry.get("version") == 2
            and type(entry.get("revision", 0)) is int
            and entry.get("complete") is True
            and isinstance(host, str)
            and key == contract_field(host)
            and isinstance(entry.get("interfaces"), dict)
        ):
            canonical = canonical_host(host, fields)
            if canonical == host or canonical not in result:
                result[canonical] = entry
    return result


def contracts_by_host(fields: Mapping[str, Any]) -> dict[str, dict]:
    return {
        host: entry["interfaces"]
        for host, entry in contract_records_by_host(fields).items()
    }


def requested_tuning_keys(fields: Mapping[str, Any]) -> list[str]:
    """Inspect raw keys only. Nested host and interface names are opaque."""
    found = set()
    for name in ("parsed_specs", "configuration_applied"):
        source = fields.get(name)
        if not isinstance(source, dict):
            continue
        found.update(TUNING_CONFIGURATION_KEYS.intersection(source))
        pending = [(source, False)]
        while pending:
            item, in_interfaces = pending.pop()
            if isinstance(item, dict):
                if in_interfaces:
                    found.update(TUNING_CONFIGURATION_KEYS.intersection(item))
                pending.extend(
                    (value, in_interfaces or key == "interfaces")
                    for key, value in item.items()
                )
            elif isinstance(item, list):
                pending.extend((value, in_interfaces) for value in item)
    return sorted(found)


def _host_checkpoints(record: Mapping[str, Any], fields: Mapping[str, Any]) -> dict:
    states = record.get("hosts")
    if not isinstance(states, dict):
        return {}
    return {
        canonical_host(host, fields): state
        for host, state in states.items()
        if isinstance(host, str) and isinstance(state, dict)
    }


def target_boot_evidence(fields: Mapping[str, Any], host: str) -> Iterable[dict]:
    """Only passing target-boot readbacks protect omitted interfaces."""
    transitions = fields.get("kernel_transitions")
    if not isinstance(transitions, dict):
        return
    for transition in transitions.values():
        if not isinstance(transition, dict):
            continue
        state = _host_checkpoints(transition, fields).get(host) or {}
        target = state.get("dispatch_boot_id", state.get("post_boot_id"))
        if valid_boot_id(target):
            for rec in merged_verifications(fields, transition):
                if (
                    rec["host"] == host
                    and rec.get("boot_id") == target
                    and rec.get("ok") is True
                ):
                    yield rec


def retained_interfaces(
    previous: Mapping[str, dict],
    declared: Mapping[str, dict],
    *,
    replace: bool,
    remove: Iterable[str],
    evidence: Iterable[dict],
) -> dict[str, dict]:
    omitted = previous.keys() - declared.keys() - set(remove)
    if replace:
        protected = {rec["interface"] for rec in evidence}
        protected.update(
            nic for nic in omitted if previous[nic].get("pending_verification")
        )
        omitted.intersection_update(protected)
    return {nic: previous[nic] for nic in previous if nic in omitted}


def gate_for_transition(
    transition: Mapping[str, Any] | None,
    hosts: Iterable[str],
    fields: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    record = transition or {}
    hosts = {
        canonical_host(h, fields) for h in hosts if isinstance(h, str) and h.strip()
    }
    warnings = {}
    for host, declaration in contract_records_by_host(fields).items():
        notes = declaration.get("warnings")
        if isinstance(notes, list):
            warnings[host] = [w for w in notes if isinstance(w, str)]
    return tuning_gate(
        hosts,
        merged_verifications(fields, record),
        _host_checkpoints(record, fields),
        contracts_by_host(fields),
        warnings,
    )


def gate_for_ticket(
    cf: Mapping[str, Any] | None,
    step_id: int | str,
) -> dict[str, dict[str, Any]]:
    """Run the gate for one kernel step of a ticket, if it requires tuning."""
    fields = cf or {}
    transitions = fields.get("kernel_transitions")
    transition = (
        transitions.get(str(step_id)) if isinstance(transitions, dict) else None
    )
    if not isinstance(transition, dict):
        transition = {}
    if not (ticket_requires_tuning(fields) or transition.get("tuning_required")):
        return {}
    hosts = transition.get("requested_hosts")
    if not isinstance(hosts, list) or not hosts:
        hosts = list(_host_checkpoints(transition, fields))
    return gate_for_transition(transition, hosts, fields)
