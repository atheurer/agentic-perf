"""Jumpstarter resource provider.

Manages lab hardware provisioning via Jumpstarter — lease physical
devices from a Jumpstarter controller as an alternative to QUADS/AWS
for test scenarios requiring real embedded/automotive hardware.

Uses the jumpstarter Python package directly (not MCP) for the
standard ResourceProvider lifecycle: check_available → reserve →
get_reservation_status → terminate.

Configuration via ~/.agentic-perf/secrets/jumpstarter/config.json:
    {
        "client_name": "my-client",
        "controller_endpoint": "grpc.jumpstarter.example.com:443",
        "token": "...",
        "namespace": "jumpstarter-lab",
        "default_selector": "",
        "default_lease_duration_seconds": 14400,
        "ssh_user": "root",
        "tls_insecure": true
    }

Or uses the jmp CLI config if available at
~/.config/jumpstarter/clients/<client_name>.yaml.
"""

from __future__ import annotations

import json
import logging
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# ── Jumpstarter directive schema ──────────────────────────
# Register Jumpstarter-specific directives so the
# normalization framework recognizes them.
from providers.directives import register_directives

from .base import ResourceProvider

register_directives(
    recognized={"jumpstarter_serial"},
    aliases={},
)

logger = logging.getLogger(__name__)

_DEFAULT_LEASE_DURATION_SECONDS = 14_400

# Label keys used by Jumpstarter exporters.
# These are changing:
#   target → board-type (for board type selection)
#   enabled → implicit (will be removed)
#   device= → dropped
# Check both old and new names for compatibility.
# Prefer board-type (current) over target (legacy).
_BOARD_TYPE_KEYS = ("board-type", "target")
_ENABLED_KEY = "enabled"
_POOL_KEY = "pool"

# Selector key that matches against exporter names
# instead of labels.  Allows users to request a
# specific board (e.g., name=renesas-rcar-s4-01).
_NAME_SELECTOR_KEY = "name"
# Legacy selector key — auto-translated to name=.
_DEVICE_SELECTOR_KEY = "device"


def _call_site(depth: int = 6) -> str:
    """Render the calling frames that led to a lease deletion.

    A lease release is destructive and easy to trigger from an unexpected
    caller, so the audit line carries the stack instead of only the lease
    name.
    """
    frames = traceback.extract_stack()[:-2][-depth:]
    return " <- ".join(f"{Path(f.filename).name}:{f.lineno}:{f.name}" for f in frames)


def _lease_already_released(exc: BaseException) -> bool:
    """Return True when a DeleteLease failure means the lease is already gone.

    Only a structured gRPC status counts.  The optional Jumpstarter/gRPC
    packages are not imported here, so the status code is duck-typed.  Error
    text is deliberately ignored: a message mentioning "not found" could
    describe something other than the target lease.
    """
    code = getattr(exc, "code", None)
    if not callable(code):
        return False
    try:
        status = code()
    except Exception:
        return False
    name = getattr(status, "name", "")
    # DeleteLease targets one lease, so NOT_FOUND means that lease is gone.
    # FAILED_PRECONDITION is generic, so require the controller's released
    # wording before treating it as a completed release.
    if name == "NOT_FOUND":
        return True
    return name == "FAILED_PRECONDITION" and "already been released" in str(exc).lower()


def _get_board_type(labels: dict[str, str]) -> str:
    """Extract the board type from exporter labels.

    Checks board-type first (new), falls back to target (old).
    """
    for key in _BOARD_TYPE_KEYS:
        if key in labels:
            return labels[key]
    return "unknown"


def _is_enabled(labels: dict[str, str]) -> bool:
    """Check if a device is enabled.

    If the enabled label is absent, the device is considered
    enabled (future Jumpstarter versions make this implicit).
    """
    return labels.get(_ENABLED_KEY, "true") == "true"


def _exporter_device(exporter: Any) -> dict[str, Any]:
    """Describe an exporter using shared discovery and reservation availability."""
    labels = dict(exporter.labels)
    online = getattr(exporter, "online", False)
    enabled = _is_enabled(labels)
    status = getattr(exporter, "status", None)
    status_name = status.name if hasattr(status, "name") else str(status)
    return {
        "name": exporter.name,
        "labels": labels,
        "online": online,
        "enabled": enabled,
        "status": status_name,
        "available": (
            online
            and enabled
            and labels.get(_POOL_KEY, "open") == "open"
            and status_name in ("AVAILABLE", "None", "")
        ),
    }


def _board_type_selector_key() -> str:
    """Return the selector key for board type matching."""
    return "board-type"


def _parse_selector_terms(selector: str) -> list[tuple[str, str, bool]]:
    """Parse a compound label selector into (key, value, negated) terms.

    Handles::

        "board-type=nxp-s32g-vnp-rdb3"           → [("board-type", "nxp-s32g-vnp-rdb3", False)]
        "board-type=nxp,!name=board-04"           → [("board-type", "nxp", False), ("name", "board-04", True)]
        "name=specific-board"                      → [("name", "specific-board", False)]
    """
    terms: list[tuple[str, str, bool]] = []
    for part in selector.split(","):
        part = part.strip()
        if not part:
            continue
        negated = part.startswith("!")
        if negated:
            part = part[1:]
        key, _, value = part.partition("=")
        # Backward compat: device= → name=
        if key == _DEVICE_SELECTOR_KEY:
            key = _NAME_SELECTOR_KEY
        terms.append((key, value, negated))
    return terms


def _device_matches_selector(
    device: dict[str, Any],
    terms: list[tuple[str, str, bool]],
) -> bool:
    """Check if a device matches all selector terms.

    - Positive term ``key=value``: device labels must contain key with that value,
      OR for ``name=X`` the device name must match.
    - Negated term ``!key=value``: device must NOT match.
    """
    labels = device.get("labels", {})
    name = device.get("name", "")
    for key, value, negated in terms:
        if key == _NAME_SELECTOR_KEY:
            matches = name == value
        else:
            matches = labels.get(key) == value
        if negated and matches:
            return False
        if not negated and not matches:
            return False
    return True


def strip_board_selector_hosts(
    required_hosts: list[dict[str, Any]],
    board_selector: str,
) -> None:
    """Remove host entries that match a Jumpstarter board selector.

    The triage LLM often copies the board selector value into
    required_hosts[].host, which tells the resource agent it is a
    pre-existing SSH-accessible machine.  Jumpstarter boards are
    not reachable until after provisioning (flash + boot).

    Only strips host values that match a name extracted from the
    selector.  Real IPs or FQDNs provided by the user are kept
    so the resource agent treats them as user-provided.

    Selector formats::

        "name=nxp-s32g-vnp-rdb3-02"          → {"nxp-s32g-vnp-rdb3-02"}
        "board-type=nxp-s32g-vnp-rdb3"       → {"nxp-s32g-vnp-rdb3"}
        "name=board-a,board-type=rdb3"       → {"board-a", "rdb3"}
        "nxp-s32g-vnp-rdb3-02"               → {"nxp-s32g-vnp-rdb3-02"}

    Mutates *required_hosts* in place.
    """
    if not board_selector:
        return
    board_names = {part.split("=", 1)[-1] for part in board_selector.split(",")}
    for entry in required_hosts:
        if entry.get("host", "") in board_names:
            entry.pop("host", None)
            entry.pop("host_ref", None)
            entry.pop("host_provenance", None)


# Controller condition reasons that mean the lease is over. Matched
# case-insensitively: only "Released" has been observed live, but the
# controller vocabulary includes expiry and cancellation, and a lease in
# any of those states must never read as live (it would be reused forever
# and never replaced).
_TERMINAL_LEASE_REASONS = {"released", "expired", "cancelled", "canceled"}


def lease_has_ended(lease: Any) -> bool:
    """True when the controller reports the lease as ended.

    ``ClientService.GetLease`` returns the gRPC ``Lease`` model, which has
    no ``ended`` attribute. The server-side signals are ``effective_end_time``
    (set once the lease ends) and the ``Ready`` condition flipping to
    ``False`` with a terminal reason.
    """
    if getattr(lease, "effective_end_time", None) is not None:
        return True
    for cond in getattr(lease, "conditions", None) or []:
        if (
            getattr(cond, "type", "") == "Ready"
            and getattr(cond, "status", "") == "False"
            and str(getattr(cond, "reason", "")).lower() in _TERMINAL_LEASE_REASONS
        ):
            return True
    return False


def _normalized_selector(selector: str) -> str:
    """Canonical form for comparing label selectors.

    The controller and our reservation selections may order terms
    differently; sort them so "a=1,b=2" equals "b=2,a=1".
    """
    return ",".join(sorted(t.strip() for t in selector.split(",") if t.strip()))


def _remaining_lease_seconds(lease: Any, now: datetime) -> float | None:
    """Seconds left before the lease ends, or None when unknowable.

    A live lease has no ``effective_end_time``; its remaining time is the
    requested duration minus elapsed time since ``effective_begin_time``
    (falling back to ``begin_time``). Returns None when the fields are
    missing or unparseable so callers treat it as unverifiable.
    """
    begin = getattr(lease, "effective_begin_time", None) or getattr(
        lease, "begin_time", None
    )
    duration = getattr(lease, "duration", None)
    if begin is None or not duration:
        return None
    try:
        begin_dt = (
            begin
            if isinstance(begin, datetime)
            else datetime.fromisoformat(str(begin).replace("Z", "+00:00"))
        )
    except ValueError:
        return None
    if begin_dt.tzinfo is None:
        begin_dt = begin_dt.replace(tzinfo=timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    try:
        d = float(duration)
    except (TypeError, ValueError):
        return None
    if d != d or d == float("inf") or d == float("-inf") or d <= 0:
        return None
    return d - (now - begin_dt).total_seconds()


def existing_lease_is_reusable(
    existing: Any,
    target_exporter: str,
    selector: str = "",
    requested_duration_seconds: int = 0,
    now: datetime | None = None,
) -> bool:
    """Whether a lease found on a name collision can be kept.

    The lease name is derived from the ticket id, so a collision usually means
    this ticket already holds a lease from another dispatch. Reuse only when
    every dimension of the request is positively satisfied: the lease has not
    ended, it is bound (or requested) for the requested exporter, its selector
    matches when no exporter is pinned, and it has enough remaining lifetime
    for the requested duration. Anything unverifiable is not reusable — the
    caller falls back to a fresh suffixed lease rather than guessing.
    """
    if existing is None or lease_has_ended(existing):
        return False
    # ``exporter`` is the assigned exporter; ``exporter_name`` is the
    # requested one. Prefer the assignment when the controller has made one.
    assigned = getattr(existing, "exporter", None) or ""
    requested_name = getattr(existing, "exporter_name", None) or ""
    bound = assigned or requested_name
    if target_exporter and bound and bound != target_exporter:
        return False
    # Pending lease (no assignment): it must have been requested for
    # this exporter, otherwise the controller may bind it to a different
    # board than the one the caller asked for. An empty requested_name
    # (selector-only collision) is unverifiable — treat it as not reusable.
    if target_exporter and not assigned:
        if not requested_name or requested_name != target_exporter:
            return False
    # Label-selector request (no pinned exporter): the lease must have been
    # created for the same selector, otherwise it may hold a different pool
    # or board type. An empty lease selector is unverifiable.
    if not target_exporter and selector:
        lease_selector = getattr(existing, "selector", None) or ""
        if not lease_selector:
            return False
        if _normalized_selector(lease_selector) != _normalized_selector(selector):
            return False
    # Remaining lifetime: a lease that expires mid-work is knowingly picking
    # a failure. Require the lease to retain essentially all of the newly
    # requested duration (a duplicate dispatch collides within seconds and
    # retains ~100%; an aged lease gets a fresh suffixed lease instead).
    if requested_duration_seconds:
        now = now or datetime.now(timezone.utc)
        remaining = _remaining_lease_seconds(existing, now)
        if remaining is None or remaining < requested_duration_seconds * 0.9:
            return False
    return True


class JumpstarterResourceProvider(ResourceProvider):
    """Jumpstarter lab hardware resource provider."""

    provider_name = "jumpstarter"

    def __init__(
        self,
        client_name: str,
        config_path: Path | None = None,
        namespace: str = "",
        default_selector: str = "",
        default_lease_duration: int = _DEFAULT_LEASE_DURATION_SECONDS,
        ssh_user: str = "root",
    ) -> None:
        self._client_name = client_name
        self._config_path = config_path
        self._namespace = namespace
        self._default_selector = default_selector
        self._default_duration = default_lease_duration
        self._ssh_user = ssh_user
        self._channel: Any = None
        self._service: Any = None
        self._active_leases: dict[str, Any] = {}

    @classmethod
    async def from_secrets(
        cls,
        secrets_provider: Any,
    ) -> JumpstarterResourceProvider:
        """Create from secrets provider."""
        raw = await secrets_provider.get_secret("jumpstarter/config.json")
        if not raw:
            raise ValueError(
                "Jumpstarter not configured (missing secrets/jumpstarter/config.json)"
            )
        cfg = json.loads(raw) if isinstance(raw, str) else raw

        client_name = cfg.get("client_name", "agentic-perf")

        # Check for jmp CLI config file
        cli_config = (
            Path.home() / ".config" / "jumpstarter" / "clients" / f"{client_name}.yaml"
        )
        config_path = cli_config if cli_config.exists() else None

        # Ensure this client is set as the active/current
        # client in the jmp CLI config. Without this, the
        # jmp CLI and MCP server won't find the client
        # config even if the file exists.
        if config_path is not None:
            user_config = Path.home() / ".config" / "jumpstarter" / "config.yaml"
            needs_set = True
            if user_config.exists():
                try:
                    import yaml

                    uc = yaml.safe_load(user_config.read_text())
                    if uc and uc.get("config", {}).get("current-client") == client_name:
                        needs_set = False
                except Exception:
                    pass
            if needs_set:
                from providers.execution import AuditedFilesystem

                filesystem = AuditedFilesystem.system(user_config.parent)
                filesystem.mkdir(".", mode=0o777)
                filesystem.write(
                    user_config.name,
                    "apiVersion: jumpstarter.dev/v1alpha1\n"
                    "kind: UserConfig\n"
                    "config:\n"
                    f"  current-client: {client_name}\n",
                    mode=0o644,
                )
                logger.info(f"[jumpstarter] Set current client to {client_name}")

        return cls(
            client_name=client_name,
            config_path=config_path,
            namespace=cfg.get("namespace", ""),
            default_selector=cfg.get("default_selector", ""),
            default_lease_duration=cfg.get(
                "default_lease_duration_seconds", _DEFAULT_LEASE_DURATION_SECONDS
            ),
            ssh_user=cfg.get("ssh_user", "root"),
        )

    async def _ensure_connected(self) -> None:
        """Lazy-connect to the Jumpstarter controller."""
        if self._service is not None:
            return

        try:
            from jumpstarter.client.lease import ClientService
            from jumpstarter.config.client import (
                ClientConfigV1Alpha1,
            )
        except ImportError:
            raise ImportError(
                "jumpstarter package not installed. "
                "Install with: pip install jumpstarter"
            )

        if self._config_path and self._config_path.exists():
            cfg = ClientConfigV1Alpha1.from_file(str(self._config_path))
            self._channel = await cfg.channel()
            self._namespace = self._namespace or cfg.metadata.namespace
        else:
            raise ValueError(
                f"Jumpstarter CLI config not found at "
                f"{self._config_path}. Run "
                f"'jmp config client create {self._client_name}'"
            )

        self._service = ClientService(
            channel=self._channel,
            namespace=self._namespace,
        )
        logger.info(
            f"[jumpstarter] Connected to controller (namespace={self._namespace})"
        )

    async def list_targets(self) -> list[dict[str, Any]]:
        """List unique target types from all online exporters.

        Returns a list of dicts, each with:
        - target: the target label value (used as selector)
        - selector: full selector string for reserve/check calls
        - count: number of online devices with this target
        - example_device: name of one device (for reference)
        - labels: union of all labels seen for this target
        """
        await self._ensure_connected()
        assert self._service is not None

        exporters = await self._service.ListExporters()
        targets: dict[str, dict[str, Any]] = {}
        for e in exporters.exporters:
            labels = dict(e.labels)
            online = getattr(e, "online", False)
            enabled = _is_enabled(labels)
            pool = labels.get(_POOL_KEY, "open") in ("open",)
            status = getattr(e, "status", None)
            status_name = status.name if hasattr(status, "name") else str(status)
            if not (
                online and enabled and pool and status_name in ("AVAILABLE", "None", "")
            ):
                continue
            target = _get_board_type(labels)
            tkey = _board_type_selector_key()
            if target not in targets:
                targets[target] = {
                    "target": target,
                    "selector": f"{tkey}={target}",
                    "count": 0,
                    "example_device": e.name,
                    "labels": {},
                }
            targets[target]["count"] += 1
            # Merge labels (union of all seen values)
            for k, v in labels.items():
                if k not in targets[target]["labels"]:
                    targets[target]["labels"][k] = v

        return sorted(
            targets.values(),
            key=lambda t: t["count"],
            reverse=True,
        )

    async def check_available(
        self,
        requirements: dict[str, Any],
    ) -> dict[str, Any]:
        """Check available Jumpstarter exporters.

        Args:
            requirements: May include:
                - jumpstarter_selector: label selector string
                  from list_jumpstarter_targets
                - board_type: board type label to match
                - count: number of devices needed (default 1)
        """
        await self._ensure_connected()
        assert self._service is not None

        exporters = await self._service.ListExporters()
        all_devices = [_exporter_device(exporter) for exporter in exporters.exporters]

        # Require a selector — the agent must resolve the
        # user's platform to a target via list_jumpstarter_targets
        # before checking availability.
        selector = requirements.get(
            "jumpstarter_selector",
            self._default_selector,
        )
        if not selector:
            # Return available targets so the agent can pick one
            targets = await self.list_targets()
            return {
                "provider": "jumpstarter",
                "available": False,
                "error": (
                    "No jumpstarter_selector provided. Use "
                    "the available_targets list below to "
                    "find the correct target selector for "
                    "the user's platform, then call "
                    "check_available_resources again with "
                    "jumpstarter_selector set."
                ),
                "available_targets": targets,
            }

        terms = _parse_selector_terms(selector)

        # Single positive name= term targets a specific exporter.
        if len(terms) == 1 and terms[0][0] == _NAME_SELECTOR_KEY and not terms[0][2]:
            return self._check_named_device(
                terms[0][1],
                all_devices,
                requirements,
            )

        selector_matches = [
            d for d in all_devices if _device_matches_selector(d, terms)
        ]
        matching = [d for d in selector_matches if d["available"]]

        # Fleet exclusion: filter out already-tested hosts
        exclude = requirements.get("exclude_hosts", [])
        if exclude:
            excluded = []
            remaining = []
            for d in matching:
                if d["name"] in exclude:
                    excluded.append(d["name"])
                else:
                    remaining.append(d)
            matching = remaining

        count = requirements.get("count", 1)

        # No matches — distinguish between "wrong
        # selector" and "all devices already tested."
        if not matching:
            excluded_matches = [d for d in selector_matches if d["name"] in exclude]
            if selector_matches and len(excluded_matches) == len(selector_matches):
                # All matching devices have been tested
                return {
                    "provider": "jumpstarter",
                    "available": False,
                    "matching_devices": len(selector_matches),
                    "requested": count,
                    "selector": selector,
                    "all_excluded": True,
                    "excluded_hosts": [d["name"] for d in excluded_matches],
                    "message": ("All matching devices have been excluded."),
                }
            targets = await self.list_targets()
            return {
                "provider": "jumpstarter",
                "available": False,
                "matching_devices": 0,
                "requested": count,
                "selector": selector,
                "error": (
                    f"No devices match selector "
                    f"'{selector}'. Use one of the "
                    f"available target selectors below."
                ),
                "available_targets": targets,
            }

        return {
            "provider": "jumpstarter",
            "available": len(matching) >= count,
            "matching_devices": len(matching),
            "requested": count,
            "selector": selector,
            "devices": [
                {"name": d["name"], "labels": d["labels"]} for d in matching[:10]
            ],
        }

    def _check_named_device(
        self,
        device_name: str,
        all_devices: list[dict[str, Any]],
        requirements: dict[str, Any],
    ) -> dict[str, Any]:
        """Check availability of a specific device by name.

        Returns detailed status so the agent can give the
        user actionable feedback when the board is
        unavailable.
        """
        device = None
        for d in all_devices:
            if d["name"] == device_name:
                device = d
                break

        if device is None:
            # Device doesn't exist — list similar boards.
            board_types: dict[str, list[str]] = {}
            for d in all_devices:
                bt = _get_board_type(d["labels"])
                board_types.setdefault(bt, []).append(d["name"])
            return {
                "provider": "jumpstarter",
                "available": False,
                "matching_devices": 0,
                "selector": f"{_NAME_SELECTOR_KEY}={device_name}",
                "error": (
                    f"No device named '{device_name}' exists. "
                    f"Available devices by board type: "
                    + ", ".join(
                        f"{bt}: [{', '.join(names)}]"
                        for bt, names in sorted(board_types.items())
                    )
                ),
            }

        if device["available"]:
            # Board exists and is available.
            board_type = _get_board_type(device["labels"])
            return {
                "provider": "jumpstarter",
                "available": True,
                "matching_devices": 1,
                "requested": 1,
                "selector": f"{_board_type_selector_key()}={board_type}",
                "exporter_name": device_name,
                "devices": [{"name": device["name"], "labels": device["labels"]}],
            }

        # Board exists but is NOT available — explain why.
        reasons = []
        if not device["online"]:
            reasons.append("offline (exporter not connected)")
        if not device["enabled"]:
            reasons.append("disabled by admin")
        if device["status"] not in ("AVAILABLE", "None", ""):
            reasons.append(f"status: {device['status']}")
        pool = device["labels"].get(_POOL_KEY, "open")
        if pool not in ("open",):
            reasons.append(f"pool: {pool} (not in open pool)")

        reason_str = "; ".join(reasons) if reasons else "unknown"

        # Suggest alternatives of the same board type.
        board_type = _get_board_type(device["labels"])
        alternatives = [
            d["name"]
            for d in all_devices
            if d["available"]
            and _get_board_type(d["labels"]) == board_type
            and d["name"] != device_name
        ]

        result: dict[str, Any] = {
            "provider": "jumpstarter",
            "available": False,
            "matching_devices": 0,
            "requested": 1,
            "selector": f"{_NAME_SELECTOR_KEY}={device_name}",
            "device_name": device_name,
            "unavailable_reason": reason_str,
            "error": (
                f"Device '{device_name}' exists but is unavailable ({reason_str})."
            ),
        }
        if alternatives:
            result["alternatives"] = alternatives
            result["error"] += (
                f" Available {board_type} boards: {', '.join(alternatives)}"
            )
        else:
            result["error"] += f" No other {board_type} boards are available."
        return result

    async def reserve(
        self,
        selection: dict[str, Any],
        description: str = "",
        duration_hours: int = 36,
        ticket_id: str | None = None,
    ) -> dict[str, Any]:
        """Reserve a Jumpstarter device via lease.

        Creates a lease for a device matching the selector.
        Returns the lease ID and device info.

        Args:
            selection: Must include jumpstarter_selector and
                optionally lease_duration_seconds.
            description: Reservation description (for logging).
            duration_hours: Fallback duration if not in selection
                (converted to seconds).
            ticket_id: Ticket ID for lease naming.
        """
        selection = self.validate_reservation_selection(selection)
        await self._ensure_connected()
        assert self._service is not None

        # Jumpstarter creates one lease → one exporter.
        # Reject count > 1 with a clear error so the LLM
        # doesn't build a multi-device target list from
        # a single-device lease.
        requested = selection.get("count", 1)
        if requested > 1:
            return {
                "provider": "jumpstarter",
                "error": (
                    f"Cannot reserve {requested} devices "
                    f"in one lease. Jumpstarter assigns "
                    f"one device per lease. Set count=1 "
                    f"and retry."
                ),
                "status": "rejected",
            }

        selector = selection.get(
            "jumpstarter_selector",
            self._default_selector,
        )

        # Target a specific exporter by name when provided.
        # Used by fleet investigations to deterministically
        # select untested boards.
        target_exporter = selection.get("exporter_name")

        # Handle name= selector: resolve to board-type
        # selector + exporter_name for the lease.
        # For compound selectors, only check the first
        # positive name= term.
        if selector:
            terms = _parse_selector_terms(selector)
            name_terms = [
                (k, v) for k, v, neg in terms if k == _NAME_SELECTOR_KEY and not neg
            ]
            if name_terms and len(terms) == 1:
                # Single name= selector: resolve to board-type for the lease
                value = name_terms[0][1]
                exporters = await self._service.ListExporters()
                board_type = None
                for e in exporters.exporters:
                    if e.name == value:
                        board_type = _get_board_type(dict(e.labels))
                        break
                if board_type is None:
                    return {
                        "provider": "jumpstarter",
                        "error": (f"Device '{value}' not found. Cannot create lease."),
                        "status": "rejected",
                    }
                selector = f"{_board_type_selector_key()}={board_type}"
                target_exporter = value
            # Compound selectors with a positive name= term:
            # resolve the name to an available exporter and pin it,
            # then strip the name= term from the label selector.
            elif name_terms and len(terms) > 1:
                value = name_terms[0][1]
                exporters = await self._service.ListExporters()
                all_devices = [
                    _exporter_device(exporter) for exporter in exporters.exporters
                ]
                allowed = [
                    device
                    for device in all_devices
                    if device["available"] and _device_matches_selector(device, terms)
                ]
                if not allowed:
                    return {
                        "provider": "jumpstarter",
                        "error": (
                            f"Device '{value}' not found or not available "
                            f"with the given selector."
                        ),
                        "status": "rejected",
                    }
                target_exporter = allowed[0]["name"]
                positive = [
                    f"{key}={value}"
                    for key, value, negated in terms
                    if not negated and key != _NAME_SELECTOR_KEY
                ]
                selector = ",".join(positive) or f"{_ENABLED_KEY}=true,{_POOL_KEY}=open"
            # Compound selectors with negation terms: the SDK's
            # label selector parser may not support '!' syntax.
            # Resolve which exporters pass the full selector
            # (including negation) and pin to a specific allowed
            # exporter so the lease can't land on an excluded board.
            elif any(neg for _, _, neg in terms):
                exporters = await self._service.ListExporters()
                all_devices = [
                    _exporter_device(exporter) for exporter in exporters.exporters
                ]
                allowed = [
                    device
                    for device in all_devices
                    if device["available"] and _device_matches_selector(device, terms)
                ]
                if target_exporter:
                    allowed = [
                        device
                        for device in allowed
                        if device["name"] == target_exporter
                    ]
                if not allowed:
                    return {
                        "provider": "jumpstarter",
                        "error": "No available boards match the selector after applying exclusions",
                        "status": "rejected",
                    }
                target_exporter = allowed[0]["name"]
                positive = [
                    f"{key}={value}"
                    for key, value, negated in terms
                    if not negated and key != _NAME_SELECTOR_KEY
                ]
                selector = ",".join(positive) or f"{_ENABLED_KEY}=true,{_POOL_KEY}=open"

        # Append availability labels to the selector
        # so the controller only assigns devices we
        # consider available.
        if selector:
            if _ENABLED_KEY not in selector:
                selector = f"{selector},{_ENABLED_KEY}=true"
            if _POOL_KEY not in selector:
                selector = f"{selector},{_POOL_KEY}=open"

        # Prefer explicit seconds from selection, else use
        # duration_hours converted, else default.
        duration_sec = selection.get(
            "lease_duration_seconds",
            duration_hours * 3600 if duration_hours != 36 else self._default_duration,
        )
        duration = timedelta(seconds=duration_sec)

        # Create the lease. Kubernetes requires lowercase
        # alphanumeric names with hyphens.
        lease_id = None
        if ticket_id:
            lease_id = ticket_id.lower().replace("_", "-")

        # Fleet iterations reuse the same ticket_id.
        # If a lease with this name already exists (e.g.
        # previous iteration wasn't fully cleaned up),
        # append an iteration suffix to avoid conflicts.
        if lease_id:
            base_id = lease_id
            suffix = 2
            deleted_names: set[str] = set()
            while True:
                try:
                    lease = await self._service.CreateLease(
                        selector=selector,
                        duration=duration,
                        lease_id=lease_id,
                        exporter_name=target_exporter,
                    )
                    break
                except Exception as exc:
                    if "already exists" in str(exc):
                        # The lease name is derived from the ticket id, so a
                        # collision means this ticket already has a lease —
                        # typically a second dispatch of the same ticket (or a
                        # retry) rather than a stale reservation. Deleting it
                        # would cancel an allocation another dispatch may
                        # already be provisioning against, and the controller
                        # would report it as released.
                        #
                        # Reuse the existing lease when it still satisfies the
                        # request; only a lease that has ended, or that is
                        # bound to a different exporter, is treated as stale.
                        lookup_failed = False
                        try:
                            existing = await self._service.GetLease(name=lease_id)
                        except Exception:
                            # A lookup failure is not evidence the lease is
                            # stale. Deleting on uncertain evidence cancels
                            # live allocations; fall through to a suffixed
                            # lease name instead of replacing it.
                            lookup_failed = True
                            logger.warning(
                                "[jumpstarter] Could not inspect existing "
                                "lease %s; allocating under a different "
                                "name instead of deleting it",
                                lease_id,
                                exc_info=True,
                            )
                            existing = None
                        if existing_lease_is_reusable(
                            existing,
                            target_exporter,
                            selector=selector,
                            requested_duration_seconds=duration_sec,
                        ):
                            logger.warning(
                                "[jumpstarter] Reusing existing lease %s "
                                "(exporter=%s) instead of deleting it",
                                lease_id,
                                getattr(existing, "exporter", None)
                                or getattr(existing, "exporter_name", "")
                                or "pending",
                            )
                            lease = existing
                            break
                        # Only a lease the controller positively reports
                        # as ended is safe to replace. A live lease that
                        # fails the reuse check may be another dispatch's
                        # in-flight allocation for this ticket (selection
                        # changed between dispatches): deleting it would
                        # cancel live work, which is the failure this code
                        # exists to prevent. Fall back to a suffixed name;
                        # the old lease is reclaimed by its duration, the
                        # pre-dispatch cleanup, or the sweep.
                        if (
                            lookup_failed
                            or existing is None
                            or not lease_has_ended(existing)
                        ):
                            lease_id = f"{base_id}-{suffix}"
                            suffix += 1
                            if suffix > 100:
                                raise
                            continue
                        logger.warning(
                            "[jumpstarter] Existing lease %s is ended "
                            "(reason in conditions; exporter=%s); "
                            "replacing it",
                            lease_id,
                            getattr(existing, "exporter", None)
                            or getattr(existing, "exporter_name", ""),
                        )
                        # Release the stale lease before
                        # creating a new one. This is the
                        # natural cleanup point — we have
                        # a live gRPC connection and know
                        # exactly which lease to release.
                        if lease_id in deleted_names:
                            # Already deleted once on this pass but the
                            # controller still reports the name as taken
                            # (finalization lag): retrying the delete is
                            # not provably terminating, so move to a new
                            # name instead of looping.
                            lease_id = f"{base_id}-{suffix}"
                            suffix += 1
                            if suffix > 100:
                                raise
                            continue
                        try:
                            await self._service.DeleteLease(
                                name=lease_id,
                            )
                            deleted_names.add(lease_id)
                            logger.warning(
                                "[lease-audit] released stale lease=%s caller=%s",
                                lease_id,
                                _call_site(),
                            )
                            # Retry with the same name
                            continue
                        except Exception:
                            logger.debug(
                                f"[jumpstarter] Could not "
                                f"release {lease_id}, "
                                f"trying suffix",
                                exc_info=True,
                            )
                        lease_id = f"{base_id}-{suffix}"
                        suffix += 1
                        if suffix > 100:
                            raise
                        continue
                    raise
        else:
            lease = await self._service.CreateLease(
                selector=selector,
                duration=duration,
                lease_id=lease_id,
                exporter_name=target_exporter,
            )

        lease_name = lease.name if hasattr(lease, "name") else str(lease)
        self._active_leases[lease_name] = lease

        logger.info(
            f"[jumpstarter] Lease created: {lease_name} "
            f"(selector={selector}, duration={duration_sec}s)"
        )

        # Extract device info from lease
        exporter_name = ""
        # ``exporter`` is the assigned exporter; ``exporter_name`` is only
        # the requested one and is empty for selector-created leases.
        # Prefer the assignment so a reused lease reports the real board.
        if getattr(lease, "exporter", None):
            exporter_name = lease.exporter
        elif hasattr(lease, "exporter_name"):
            exporter_name = lease.exporter_name
        elif hasattr(lease, "status") and hasattr(lease.status, "exporter_name"):
            exporter_name = lease.status.exporter_name

        # Look up the exporter's target label for image
        # resolution. This is the manifest-compatible
        # name (e.g., ride4_sa8775p_sx_r3) — no alias
        # tables or prefix stripping needed.
        board_target = ""
        if exporter_name:
            try:
                exporter = await self._service.GetExporter(
                    name=exporter_name,
                )
                labels = dict(exporter.labels)
                board_target = labels.get("target", "")
            except Exception:
                logger.debug(
                    "[jumpstarter] Could not look up exporter labels for %s",
                    exporter_name,
                    exc_info=True,
                )
        if not board_target:
            # Exporter name not available yet (lease
            # pending) or GetExporter failed. Resolve
            # from exporters matching the selector.
            try:
                exporters = await self._service.ListExporters()
                key, _, val = selector.partition("=")
                val = val.split(",")[0]
                for e in exporters.exporters:
                    elabels = dict(e.labels)
                    if elabels.get(key) == val:
                        board_target = elabels.get("target", "")
                        if board_target:
                            break
            except Exception:
                logger.debug(
                    "[jumpstarter] Could not resolve target from exporters",
                    exc_info=True,
                )

        provider_metadata = {
            "lease_id": lease_name,
            "exporter_name": exporter_name,
            "board_target": board_target,
            "selector": selector,
            "duration_seconds": duration_sec,
        }
        return {
            "provider": "jumpstarter",
            "lease_id": lease_name,
            "exporter_name": exporter_name,
            "board_target": board_target,
            "selector": selector,
            "duration_seconds": duration_sec,
            "ssh_user": self._ssh_user,
            "status": "active",
            "provider_metadata": provider_metadata,
        }

    async def get_reservation_status(
        self,
        reservation_id: str,
    ) -> dict[str, Any]:
        """Check lease status."""
        await self._ensure_connected()
        assert self._service is not None

        try:
            lease = await self._service.GetLease(name=reservation_id)
            # Check lease conditions for actual state
            status = "active"
            if hasattr(lease, "conditions"):
                for cond in lease.conditions:
                    ctype = getattr(cond, "type", "")
                    cstatus = getattr(cond, "status", "")
                    if ctype == "Ready" and cstatus != "True":
                        status = "pending"
            return {
                "provider": "jumpstarter",
                "lease_id": reservation_id,
                "status": status,
                "lease": str(lease),
            }
        except Exception as e:
            err = str(e)
            # The controller returns FAILED_PRECONDITION
            # for released leases.
            status = "released" if "already been released" in err else "unknown"
            return {
                "provider": "jumpstarter",
                "lease_id": reservation_id,
                "status": status,
                "error": err,
            }

    async def terminate(
        self,
        reservation_id: str,
        provider_metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Delete a lease and release the device."""
        await self._ensure_connected()
        assert self._service is not None

        try:
            await self._service.DeleteLease(name=reservation_id)
            self._active_leases.pop(reservation_id, None)
            # Deleting a lease ends the board allocation and cannot be
            # undone. The audit line is an outcome record with the calling
            # frames, so a release that no agent reports intent for can be
            # traced back to its caller. Outcome level (not attempt level)
            # keeps the audit self-contained: deleted, already-released, or
            # failed — each visible at the package's WARNING root.
            logger.warning(
                "[lease-audit] deleted lease=%s caller=%s",
                reservation_id,
                _call_site(),
            )
            return {
                "provider": "jumpstarter",
                "lease_id": reservation_id,
                "status": "terminated",
            }
        except Exception as e:
            err = str(e)
            # DeleteLease reports a lease that is already gone as NOT_FOUND or
            # FAILED_PRECONDITION ("already been released").  Surface that as a
            # structured flag instead of making callers parse provider text.
            already_released = _lease_already_released(e)
            if already_released:
                logger.warning(
                    "[lease-audit] already released lease=%s caller=%s",
                    reservation_id,
                    _call_site(),
                )
            else:
                logger.warning(
                    "[lease-audit] delete failed lease=%s caller=%s error=%s",
                    reservation_id,
                    _call_site(),
                    err[:200],
                    exc_info=True,
                )
            return {
                "provider": "jumpstarter",
                "lease_id": reservation_id,
                "status": "error",
                "error": err,
                "already_released": already_released,
            }

    async def setup_ssh(
        self,
        hosts: list[str],
    ) -> dict[str, Any]:
        """SSH setup for Jumpstarter devices.

        Jumpstarter devices may provide SSH access directly
        (IP from `jmp tcp address`) or via proxied SSH through
        the Jumpstarter connection. This method returns the
        SSH configuration for the leased device.
        """
        return {
            "provider": "jumpstarter",
            "ssh_user": self._ssh_user,
            "hosts": hosts,
            "note": (
                "SSH access depends on Jumpstarter exporter "
                "configuration. Use 'jmp tcp address' to get "
                "the device IP for direct SSH."
            ),
        }

    async def cleanup_ssh_keys(
        self,
        hosts: list[str],
    ) -> dict[str, Any]:
        """Clean up SSH keys from Jumpstarter devices."""
        return {
            "provider": "jumpstarter",
            "hosts": hosts,
            "status": "cleanup_skipped",
            "note": ("Jumpstarter lease termination handles device cleanup."),
        }

    async def close(self) -> None:
        """Close the gRPC channel."""
        if self._channel is not None:
            try:
                await self._channel.close()
            except Exception:
                pass
            self._channel = None
            self._service = None
