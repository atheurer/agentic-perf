"""Jumpstarter lease lifecycle management.

Extracted from orchestrator/main.py for modularity.
These functions handle lease cleanup, image resolution,
and pre-dispatch preparation — all deterministic code
that runs outside the LLM loop.

Functions are called by the orchestrator's poll loop
and agent task lifecycle. They share the auth_headers
helper via a parameter to avoid circular imports.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from providers.execution import AuditedAsyncHTTPClient, AuditedSubprocessRunner
from state_store.models import TERMINAL_STATUSES

logger = logging.getLogger(__name__)

# Release leases only for truly terminal statuses.
LEASE_RELEASE_STATUSES = frozenset(s.value for s in TERMINAL_STATUSES)


async def release_lease_for_ticket(
    ticket: dict[str, Any],
    auth_headers: dict[str, str] | None = None,
) -> None:
    """Release a Jumpstarter lease if one exists on the ticket.

    Called before dispatching the resource agent at
    awaiting_hardware. Ensures stale leases from a
    previous provisioning attempt are cleaned up before
    acquiring a new board.
    """
    cf = ticket.get("custom_fields", {})
    if cf.get("resource_provider") != "jumpstarter":
        return

    lease_id = cf.get("resource_reservation_id") or cf.get(
        "resource_provider_metadata", {}
    ).get("lease_id", "")
    if not lease_id:
        return

    try:
        _r = await AuditedSubprocessRunner().run(
            ["jmp", "delete", "leases", lease_id],
            timeout=15,
            mutating=True,
        )
        if _r.returncode == 0:
            logger.info(
                f"[lease-cleanup] Released {lease_id} before new resource acquisition"
            )
    except Exception:
        logger.debug(
            f"[lease-cleanup] Failed to release {lease_id}",
            exc_info=True,
        )


# Leases whose unknown-ticket skip has already been reported, keyed by
# (store_url, lease_name): a foreign deployment's lease persists across
# sweep cycles, so logging every cycle would be spam; one WARNING per
# lease per store keeps the skip observable without noise.
_reported_unknown_skips: set[tuple[str, str]] = set()

# A live lease cannot outlive its requested duration (the controller ends
# it at expiry), so an unknown-ticket lease older than its duration plus
# this margin is reclaimable: it is either already ended (CR clutter) or
# anomalous. The margin absorbs clock skew and controller lag.
_SWEEP_AGE_MARGIN_SECONDS = 3600.0


def _lease_is_reclaimable(lease: dict[str, Any], now: datetime) -> bool:
    """Whether an unknown-ticket lease is safe to reclaim despite the 404.

    Ended leases (effective_end_time set) hold no board and are pure CR
    clutter. A live lease past its requested duration (plus margin) cannot
    still be in legitimate use, because the controller ends leases at
    expiry; our provider never extends them. Anything else — live and
    within its lifetime — may belong to another deployment and is skipped.
    Unparseable or missing timestamps are treated as not reclaimable.
    """
    if lease.get("effective_end_time"):
        return True
    begin = lease.get("effective_begin_time") or lease.get("begin_time")
    duration = lease.get("duration")
    if not begin or not duration:
        return False
    try:
        begin_dt = datetime.fromisoformat(str(begin).replace("Z", "+00:00"))
        age = (now - begin_dt).total_seconds()
    except (ValueError, TypeError, OverflowError):
        return False
    # Treat offsetless timestamps as UTC (the controller writes Z/aware,
    # but a future SDK or JSON-serialized value could be naive) and reject
    # duration strings/NaN/inf.
    try:
        d = float(duration)
    except (TypeError, ValueError):
        return False
    if d != d or d == float("inf") or d == float("-inf") or d <= 0:
        return False
    # now and begin_dt are both aware UTC (now is, begin_dt normalized in
    # the try above); subtract directly — no naive/aware TypeError.
    return age > d + _SWEEP_AGE_MARGIN_SECONDS


async def sweep_orphaned_leases(
    store_url: str,
    auth_headers: dict[str, str] | None = None,
) -> None:
    """Release Jumpstarter leases whose tickets are terminal.

    Lists all leases from the jmp CLI, extracts ticket IDs
    from lease names (format: perf-<hex>), checks ticket
    status, and releases leases for terminal tickets.

    Lease lifecycle:
    - Normal: teardown agent calls terminate() → DeleteLease
    - Re-acquire: release_lease_for_ticket() at awaiting_hardware
    - Failsafe: this sweep catches orphans from crashed
      orchestrators, skipped teardown, or manual intervention.

    The orchestrator runs this on its own configurable interval,
    independently of ticket polling. Ticket status checks are batched.
    """
    try:
        result = await AuditedSubprocessRunner().run(
            ["jmp", "get", "leases", "-o", "json"],
            timeout=15,
        )
        if result.returncode != 0:
            stderr = result.stderr.decode(errors="replace").strip()
            logger.warning(
                "[lease-sweep] jmp get leases failed (exit=%d): %s",
                result.returncode,
                stderr[:500] or "no error output",
            )
            return

        try:
            data = json.loads(result.stdout.decode(errors="replace"))
        except (ValueError, TypeError):
            logger.warning("[lease-sweep] jmp get leases returned invalid JSON")
            return
        # jmp get leases -o json returns
        # {"leases": [...]} or a bare list.
        if isinstance(data, dict):
            leases = data.get("leases", [])
        elif isinstance(data, list):
            leases = data
        else:
            logger.warning("[lease-sweep] jmp get leases returned an unexpected shape")
            return
        if not isinstance(leases, list):
            logger.warning("[lease-sweep] jmp get leases returned a non-list lease set")
            return

        # Extract ticket IDs from lease names.
        # Lease names: perf-<8hex>, perf-<8hex>-<suffix>,
        # or UUIDs (not ours).
        _TICKET_RE = re.compile(r"^(perf-[0-9a-f]{8})(?:-|$)", re.IGNORECASE)

        to_release: list[tuple[str, str]] = []
        for lease in leases:
            name = lease.get("name", "") if isinstance(lease, dict) else str(lease)
            m = _TICKET_RE.match(name)
            if not m:
                continue
            # perf-abcd1234 → PERF-ABCD1234
            ticket_id = m.group(1).upper()
            to_release.append((name, ticket_id))

        if not to_release:
            # Even an empty inventory prunes: recycled names after an empty
            # cycle would otherwise stay suppressed.
            _reported_unknown_skips.intersection_update(
                {(store_url, name) for name, _ in to_release}
            )
            return

        # Foreign leases come and go; prune the skip-report set so it
        # tracks only names still present (bounded memory, and a recycled
        # name gets reported again rather than being silenced forever).
        _reported_unknown_skips.intersection_update(
            {(store_url, name) for name, _ in to_release}
        )

        failures: list[str] = []
        # Unknown-ticket leases that are provably safe to reclaim
        # (ended, or aged past their requested duration).
        reclaimable: list[str] = []
        # Check ticket statuses in batch.
        async with AuditedAsyncHTTPClient(
            timeout=10.0, headers=auth_headers or {}
        ) as client:
            for lease_name, ticket_id in to_release:
                try:
                    r = await client.get(f"{store_url}/api/v1/tickets/{ticket_id}")
                    if r.status_code == 404:
                        # Staging and production serve the same
                        # Jumpstarter leases (one client identity, two
                        # ticket stores) and sweep on the same host.
                        # A lease whose ticket is unknown to this store
                        # usually belongs to the other deployment and
                        # must not be deleted as an orphan here. Two
                        # exceptions make the skip bounded rather than
                        # forever: an ended lease holds no board (CR
                        # clutter), and a live lease cannot outlive its
                        # requested duration — so a lease aged past its
                        # duration is reclaimable even though its ticket
                        # 404s (e.g. archived locally after a teardown
                        # leak). Report skips once per lease per store.
                        lease_record = next(
                            (
                                item
                                for item in leases
                                if isinstance(item, dict)
                                and item.get("name") == lease_name
                            ),
                            {},
                        )
                        if _lease_is_reclaimable(
                            lease_record, datetime.now(timezone.utc)
                        ):
                            reclaimable.append(lease_name)
                            continue
                        if (store_url, lease_name) not in _reported_unknown_skips:
                            _reported_unknown_skips.add((store_url, lease_name))
                            logger.warning(
                                "[lease-sweep] Skipping %s: ticket %s is "
                                "unknown to this store (another "
                                "deployment's lease, or not yet aged out); "
                                "not releasing",
                                lease_name,
                                ticket_id,
                            )
                        continue
                    elif r.status_code == 200:
                        status = r.json().get("status", "")
                    else:
                        failures.append(
                            f"ticket {ticket_id} lookup returned HTTP {r.status_code}"
                        )
                        continue
                except Exception as exc:
                    failures.append(
                        f"ticket {ticket_id} lookup failed ({type(exc).__name__})"
                    )
                    continue

                if status in LEASE_RELEASE_STATUSES:
                    try:
                        _dr = await AuditedSubprocessRunner().run(
                            ["jmp", "delete", "leases", lease_name],
                            timeout=15,
                            mutating=True,
                            # The periodic orphan sweep is a daemon failsafe,
                            # not an agent-owned ticket operation.  Mark this
                            # narrow maintenance action explicitly rather than
                            # weakening ticket-bound mutation checks globally.
                            system_context=True,
                        )
                        if _dr.returncode == 0:
                            logger.info(
                                f"[lease-sweep] Released "
                                f"orphaned lease {lease_name}"
                                f" (ticket {ticket_id} at "
                                f"{status})"
                            )
                        else:
                            stderr = _dr.stderr.decode(errors="replace").strip()
                            failures.append(
                                f"lease {lease_name} release exited "
                                f"{_dr.returncode}: "
                                f"{stderr[:250] or 'no error output'}"
                            )
                    except Exception as exc:
                        failures.append(
                            f"lease {lease_name} release failed ({type(exc).__name__})"
                        )
        # Release unknown-ticket leases that are provably safe to
        # reclaim: ended (no board held) or aged past their requested
        # duration. Same audited path and system context as above.
        for lease_name in reclaimable:
            try:
                _dr = await AuditedSubprocessRunner().run(
                    ["jmp", "delete", "leases", lease_name],
                    timeout=15,
                    mutating=True,
                    system_context=True,
                )
                if _dr.returncode == 0:
                    logger.warning(
                        "[lease-sweep] Reclaimed unknown-ticket lease %s "
                        "(ended or aged past its duration)",
                        lease_name,
                    )
                else:
                    stderr = _dr.stderr.decode(errors="replace").strip()
                    failures.append(
                        f"lease {lease_name} reclaim exited "
                        f"{_dr.returncode}: "
                        f"{stderr[:250] or 'no error output'}"
                    )
            except Exception as exc:
                failures.append(
                    f"lease {lease_name} reclaim failed ({type(exc).__name__})"
                )

        if failures:
            summary = "; ".join(failures[:10])
            if len(failures) > 10:
                summary += f"; and {len(failures) - 10} more"
            logger.warning(
                "[lease-sweep] Completed with %d failure(s): %s",
                len(failures),
                summary,
            )

    except Exception:
        logger.warning(
            "[lease-sweep] Sweep failed",
            exc_info=True,
        )


# Image server base URLs by OS ID. The base URL includes
# any path prefix needed for that server's layout.
_IMAGE_SERVERS: dict[str, str] = {
    "rhivos": "https://rhivos.auto-toolchain.redhat.com/in-vehicle-os",
    "autosd": "https://autosd.sig.centos.org/",
}


def _derive_image_server(
    labels: dict[str, Any],
    os_id: str,
    image_version: str = "",
) -> str:
    """Derive image server URL from run metadata or image version."""
    if os_id and os_id in _IMAGE_SERVERS:
        return _IMAGE_SERVERS[os_id]
    label_os = labels.get("RHIVOS OS ID", "")
    if label_os and label_os in _IMAGE_SERVERS:
        return _IMAGE_SERVERS[label_os]
    # For manual tickets without run metadata, derive
    # the server from image_version (e.g., RHIVOS-2 → rhivos).
    if image_version:
        version_lower = image_version.lower()
        for key in _IMAGE_SERVERS:
            if version_lower.startswith(key):
                return _IMAGE_SERVERS[key]
    return ""


def _derive_release(
    labels: dict[str, Any],
    os_id: str,
) -> str:
    """Derive the release path component from run metadata.

    AutoSD uses 'nightly'. RHIVOS uses the full release label
    as the path component (e.g., 'latest-RHIVOS-2-202607240103').
    """
    if os_id == "rhivos":
        release = labels.get("RHIVOS Release", "")
        if release:
            return release
    return "nightly"


def _derive_image_version(labels: dict[str, Any]) -> str:
    """Derive image_version from Horreum run labels.

    Parses the RHIVOS Release label to extract the image
    stream name (e.g., 'latest-RHIVOS-2-202607240103' → 'RHIVOS-2').
    Falls back to OS Release for AutoSD.
    """
    release = labels.get("RHIVOS Release", "")
    if release:
        s = release
        if s.startswith("latest-"):
            s = s[7:]
        # Strip trailing date stamp (8+ digits)
        parts = s.rsplit("-", 1)
        if len(parts) == 2 and re.match(r"^\d{8,}$", parts[1]):
            s = parts[0]
        # Normalize AutoSD release labels to image path
        # format: 'autosd10' → 'AutoSD-10'
        autosd_match = re.match(r"^autosd(\d+)$", s, re.IGNORECASE)
        if autosd_match:
            s = f"AutoSD-{autosd_match.group(1)}"
        if s:
            return s

    # Fallback: try OS Release for AutoSD
    os_release = labels.get("OS Release", "")
    if "AutoSD" in os_release:
        # Extract version number: "AutoSD 10" → "AutoSD-10"
        parts = os_release.split()
        for i, p in enumerate(parts):
            if p.lower() == "autosd" and i + 1 < len(parts):
                return f"AutoSD-{parts[i + 1]}"

    return ""


async def resolve_images(
    store_url: str,
    ticket_id: str,
    auth_headers: dict[str, str] | None = None,
    image_config: dict[str, Any] | None = None,
) -> None:
    """Resolve Jumpstarter image URLs before provisioning.

    Fetches the build server manifest and resolves the flash
    command for the board. Stores the result in
    custom_fields.jumpstarter_flash so the provisioning agent
    can flash without needing to resolve URLs itself.

    This is deterministic code — no LLM reasoning needed.
    """
    _headers = auth_headers or {}

    try:
        async with AuditedAsyncHTTPClient(timeout=10.0, headers=_headers) as client:
            r = await client.get(f"{store_url}/api/v1/tickets/{ticket_id}")
            if r.status_code != 200:
                return
            cf = r.json().get("custom_fields", {})

        if cf.get("resource_provider") != "jumpstarter":
            return

        # Already resolved?  Skip only if the previous result was
        # successful.  An error result (e.g. from a prior failed
        # attempt) must NOT block re-resolution after the user
        # corrects the directives.  See #1119.
        flash = cf.get("jumpstarter_flash")
        flash_targets = flash.get("flash_targets") if isinstance(flash, dict) else None
        flash_command = flash.get("flash_command") if isinstance(flash, dict) else None
        has_flash_targets = isinstance(flash_targets, list) and any(
            isinstance(target, dict)
            and isinstance(target.get("url"), str)
            and target["url"].strip()
            for target in flash_targets
        )
        has_flash_command = isinstance(flash_command, str) and bool(
            flash_command.strip()
        )
        if (
            isinstance(flash, dict)
            and not flash.get("error")
            and (has_flash_targets or has_flash_command)
        ):
            return

        # Custom CAIB build: use the built image instead
        # of resolving from the nightly server.
        build_result = cf.get("image_build_result", {})
        if build_result.get("status") == "completed":
            build_name = build_result.get("build_name", "")
            image_url = build_result.get("image_url", "")
            logger.info(
                "[jumpstarter-images] Using custom build: %s",
                build_name,
            )
            if image_url:
                # Store as a standard flash target so the
                # platform agent's existing code handles it.
                board_target = cf.get("resource_provider_metadata", {}).get(
                    "board_target", ""
                )
                async with AuditedAsyncHTTPClient(
                    timeout=10.0, headers=_headers
                ) as client:
                    await client.patch(
                        f"{store_url}/api/v1/tickets/{ticket_id}/fields",
                        json={
                            "fields": {
                                "jumpstarter_flash": {
                                    "custom_build": True,
                                    "build_name": build_name,
                                    "flash_targets": [
                                        {
                                            "partition": "default",
                                            "url": f"oci://{image_url.removeprefix('oci://')}",
                                        }
                                    ],
                                    "flash_command": (
                                        f"j storage flash oci://{image_url.removeprefix('oci://')}"
                                    ),
                                    "board_target": board_target,
                                },
                            },
                        },
                    )
            return

        directives = cf.get("directives", {})
        if not isinstance(directives, dict):
            logger.warning(
                "[jumpstarter-images] Ignoring non-object directives for %s",
                ticket_id,
            )
            directives = {}
        metadata = cf.get("resource_provider_metadata", {})

        # Resolve image source. No hardcoded OS defaults
        # — if the user didn't specify and there's no
        # config, the provisioning agent must ask.
        img_cfg = image_config or {}

        run_meta = cf.get("run_metadata", {})
        run_labels = run_meta.get("labels", {})

        # Image server priority:
        # 1. Explicit directive (user override)
        # 2. Run metadata (knows which OS produced the alert)
        # 3. Config default (jumpstarter_images.server)
        # 4. Hardcoded AutoSD fallback
        image_version = directives.get("image_version")
        if image_version is None:
            image_version = img_cfg.get("image_version", "")
        if not isinstance(image_version, str):
            logger.warning(
                "[jumpstarter-images] Ignoring non-string image_version for %s",
                ticket_id,
            )
            image_version = ""
        else:
            image_version = image_version.strip()

        release = directives.get("release", "")
        if not isinstance(release, str):
            logger.warning(
                "[jumpstarter-images] Ignoring non-string release for %s",
                ticket_id,
            )
            release = ""
        else:
            release = release.strip()

        # Normalize image directives — the chat agent or triage
        # may conflate fields (e.g., image_version="AutoSD-10-nightly"
        # instead of image_version="AutoSD-10" + release="nightly").
        # Strip known release suffixes from image_version (#992).
        _RELEASE_SUFFIXES = ("-nightly", "-monthly")
        for suffix in _RELEASE_SUFFIXES:
            if image_version.lower().endswith(suffix):
                extracted_release = suffix.lstrip("-")
                image_version = image_version[: -len(suffix)]
                if not release:
                    release = extracted_release
                logger.info(
                    "[jumpstarter-images] Normalized image_version "
                    "for %s: stripped '%s' suffix, release=%s",
                    ticket_id,
                    suffix,
                    extracted_release,
                )
                break

        base_url = directives.get("image_server", "")
        if not base_url:
            base_url = _derive_image_server(
                run_labels,
                run_meta.get("os_id", ""),
                image_version=image_version,
            )
        if not base_url:
            base_url = img_cfg.get("server", "")
        if not base_url:
            base_url = "https://autosd.sig.centos.org/"

        # Fall back to run_metadata from webhook enrichment.
        # Derive image parameters from the run that triggered
        # the alert — no config or mapping needed.
        if not image_version:
            image_version = _derive_image_version(run_labels)

        os_id = run_meta.get("os_id", "")
        if not os_id:
            os_id = run_labels.get("RHIVOS OS ID", "")

        # Release path: RHIVOS uses full release label,
        # AutoSD uses 'nightly'.
        if not release:
            release = _derive_release(run_labels, os_id)

        # Read image name and type from run metadata labels
        # when available (webhook tickets). For manual tickets
        # where run_metadata is absent, preserve the original
        # defaults (ps/regular).
        mode = run_labels.get("RHIVOS Mode", "")
        if run_labels:
            default_name = run_labels.get("RHIVOS image name", "")
            if not default_name:
                default_name = "ps" if mode in ("bootc", "ostree") else "qa"
            default_type = "ostree" if mode in ("bootc", "ostree") else "regular"
        else:
            # Manual ticket — no run metadata, use original defaults
            default_name = "ps"
            default_type = "regular"

        if not isinstance(default_name, str) or not default_name.strip():
            default_name = "ps" if mode in ("bootc", "ostree") else "qa"
        else:
            default_name = default_name.strip()

        image_name = directives.get("image_name", default_name)
        image_type = directives.get("image_type", default_type)

        # Detect version/release info mistakenly placed in
        # image_name or image_type by the chat agent (#992).
        # Only override when the value is clearly wrong (looks
        # like a version string, not a variant name).  Valid
        # variants are dynamic (ps, qa, developer-vm, etc.)
        # so we cannot use a static allowlist.
        _KNOWN_IMAGE_TYPES = {"regular", "ostree"}
        if not isinstance(image_name, str) or not image_name.strip():
            logger.warning(
                "[jumpstarter-images] Invalid image_name for %s — falling back to '%s'",
                ticket_id,
                default_name,
            )
            image_name = default_name
        else:
            image_name = image_name.strip()
        if image_name.lower().startswith(("autosd", "rhivos", "centos")):
            logger.warning(
                "[jumpstarter-images] image_name '%s' looks like "
                "a version string for %s — falling back to '%s'",
                image_name,
                ticket_id,
                default_name,
            )
            image_name = default_name

        if isinstance(image_type, str):
            image_type = image_type.strip().lower()
        else:
            image_type = ""
        if image_type not in _KNOWN_IMAGE_TYPES:
            logger.warning(
                "[jumpstarter-images] Unrecognized image_type '%s' "
                "for %s — falling back to '%s'",
                image_type,
                ticket_id,
                default_type,
            )
            image_type = default_type

        if not image_version:
            logger.info(
                f"[jumpstarter-images] No image_version "
                f"for {ticket_id} — provisioning agent "
                f"will need to ask the user"
            )
            async with AuditedAsyncHTTPClient(timeout=10.0, headers=_headers) as client:
                await client.patch(
                    f"{store_url}/api/v1/tickets/{ticket_id}/fields",
                    json={
                        "fields": {
                            "jumpstarter_flash": {
                                "error": (
                                    "No OS image version"
                                    " specified. Set "
                                    "image_version in "
                                    "ticket directives "
                                    "(e.g., AutoSD-10, "
                                    "RHIVOS-2) or "
                                    "configure "
                                    "jumpstarter_images."
                                    "image_version in "
                                    "config.json."
                                ),
                            },
                        },
                    },
                )
            return

        # Board target for manifest lookup. Prefer the
        # exporter's `target` label (set by reserve()),
        # which matches the manifest key exactly. Fall
        # back to selector parsing only for legacy paths.
        board_target = cf.get("resource_provider_metadata", {}).get("board_target", "")
        if not board_target:
            # Fallback: derive from selector.
            selector = (
                directives.get("board_selector")
                or cf.get("board_selector", "")
                or metadata.get("selector", "")
                or metadata.get("jumpstarter_selector", "")
            )
            board_target = ""
            for key in ("target", "board-type", "board", "device"):
                for part in selector.split(","):
                    if part.strip().startswith(f"{key}="):
                        board_target = part.strip().split("=", 1)[1]
                        break
                if board_target:
                    break
            if not board_target:
                board_target = selector.split(",")[0] if selector else ""
            # Device names include an instance suffix.
            board_target = re.sub(r"-\d+$", "", board_target)
            # Normalize hyphens and vendor prefixes.
            board_target = board_target.replace("-", "_")
            _BOARD_ALIASES: dict[str, str] = {
                "qc8775": "ride4_sa8775p_sx_r3",
                "qc8650": "ride4_sa8650p_sx_r3",
            }
            if board_target in _BOARD_ALIASES:
                board_target = _BOARD_ALIASES[board_target]
            else:
                for prefix in ("renesas_", "nxp_", "ti_jacinto_"):
                    if board_target.startswith(prefix):
                        stripped = board_target[len(prefix) :]
                        if stripped:
                            board_target = stripped
                            break

        from providers.resource.jumpstarter_images import (
            resolve_image_urls,
        )

        logger.info(
            f"[jumpstarter-images] Resolving for {ticket_id}:"
            f" server={base_url}"
            f" version={image_version}"
            f" release={release}"
            f" target={board_target}"
            f" name={image_name}"
            f" type={image_type}"
        )

        # Internal image servers may use self-signed certs
        # or internal CAs. Skip TLS verification for servers
        # resolved from run metadata (not user-specified).
        trust = not directives.get("image_server")

        result = await resolve_image_urls(
            base_url=base_url,
            image_version=image_version,
            release=release,
            board_target=board_target,
            image_name=image_name,
            image_type=image_type,
            trust_server=trust,
        )

        # If exact match failed, try fallbacks
        if result.get("error") and result.get("available_variants"):
            variants = result["available_variants"]
            for v in variants:
                if v["image_name"] == image_name:
                    result = await resolve_image_urls(
                        base_url=base_url,
                        image_version=image_version,
                        release=release,
                        board_target=board_target,
                        image_name=v["image_name"],
                        image_type=v["image_type"],
                        trust_server=trust,
                    )
                    if not result.get("error"):
                        break

        # Flash duration estimate. Check config first,
        # fall back to built-in defaults.
        _DEFAULTS: dict[str, int] = {
            "ride4_sa8775p_sx_r3": 8,
            "ride4_sa8775p_sx": 8,
            "ride4_sa8775p_sx_legacy": 8,
            "ride4_sa8650p_sx_r3": 8,
            "rcar_s4": 20,
            "s32g_vnp_rdb3": 20,
            "j784s4evm": 20,
        }
        flash_durations = img_cfg.get("flash_duration_mins", {})
        result["expected_duration_mins"] = flash_durations.get(
            board_target, _DEFAULTS.get(board_target, 15)
        )

        # Include the orchestrator's SSH public key so
        # the provisioning agent can inject it into the
        # board without needing a local file-read tool.
        try:
            pub_key_path = Path.home() / ".ssh" / "id_rsa.pub"
            if pub_key_path.exists():
                result["ssh_public_key"] = pub_key_path.read_text().strip()
                result["ssh_key_path"] = str(pub_key_path.with_suffix(""))
        except Exception:
            pass

        # Store on ticket
        async with AuditedAsyncHTTPClient(timeout=10.0, headers=_headers) as client:
            await client.patch(
                f"{store_url}/api/v1/tickets/{ticket_id}/fields",
                json={
                    "fields": {
                        "jumpstarter_flash": result,
                    },
                },
            )

        if result.get("error"):
            logger.warning(
                f"[jumpstarter-images] Resolution failed "
                f"for {ticket_id}: {result['error']}"
            )
        else:
            logger.info(
                f"[jumpstarter-images] Resolved "
                f"{len(result.get('flash_targets', []))} "
                f"partition(s) for {ticket_id}"
            )

    except Exception:
        logger.warning(
            "[jumpstarter-images] Resolution failed with exception",
            exc_info=True,
        )
