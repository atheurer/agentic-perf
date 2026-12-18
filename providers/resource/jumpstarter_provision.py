"""Deterministic Jumpstarter provisioning via Python API.

Uses the Jumpstarter client SDK directly for flash, boot,
IP discovery, and SSH key injection. The lease context
(serve_unix_async) keeps the gRPC tunnel alive across
power cycles — unlike jmp shell which dies on flash.

The provisioning sequence is fully deterministic:
flash → power on → wait → tcp address → SSH key inject.
No LLM reasoning. Structured error capture at each step.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

from providers.execution import FilesystemAuditError

logger = logging.getLogger(__name__)

# Timeout defaults (seconds)
_FLASH_TIMEOUT = 600
_BOOT_WAIT = 60
_TCP_TIMEOUT = 30
_SSH_TIMEOUT = 30


# Error details that indicate infrastructure failures (not image problems).
# Retrying a failed provision with a different image variant will not help —
# the error is in the environment, not the artifact.
_INFRASTRUCTURE_ERROR_PATTERNS = (
    "failed to get u-boot prompt",
    "connection refused",
    "connection reset",
    "connection timed out",
    "broken pipe",
    "transport endpoint is not connected",
    "network is unreachable",
    "no route to host",
    "grpc",
    "lease expired",
    "exporter disconnected",
)
# A tunnel that never became usable, or died mid-operation. These are
# recoverable by reconnecting: the lease survives, only the local gRPC
# channel and its unix socket are gone. Retrying on the same client can
# never succeed, because the client holds the dead channel.
# Empirically collected from observed gRPC/tunnel failures on the
# Jumpstarter controller (Dec 2026 incidents: SETTINGS-frame timeouts,
# UNAVAILABLE transports). Note the concatenated "exporterunreachable"
# form appears in wrapped AioRpcError details. Known limitation: board
# logs echoed as tool *data* can contain "transport is closing" and
# match; classification only affects retry/infra-flag decisions, and
# mixed groups are never reduced to a single leaf.
_TUNNEL_DEAD_PATTERNS = (
    "connection attempt timed out before receiving settings frame",
    "recvmsg:connection reset by peer",
    "transport is closing",
    "exporterunreachable",
    "failed to connect to all addresses",
)


class TunnelDeadError(Exception):
    """The Jumpstarter tunnel must be re-established before continuing."""


class LeaseReleasedError(Exception):
    """The lease no longer exists, so no reconnect can succeed.

    The controller reports the lease as ended while a flash is running. The
    lease object is gone from the controller, so reattaching with a fresh
    channel cannot work; report it rather than spending a second attempt.
    """


def _iter_exception_leaves(exc: BaseException):
    """Yield every leaf exception, flattening nested exception groups."""
    if isinstance(exc, BaseExceptionGroup):
        for sub in exc.exceptions:
            yield from _iter_exception_leaves(sub)
    else:
        yield exc


def _is_control_flow(exc: BaseException) -> bool:
    """True for exceptions that must never be retried or converted.

    CancelledError, KeyboardInterrupt and SystemExit travel through task
    groups alongside the error that triggered teardown; classifying such a
    group by its other leaf would retry an interrupt.
    """
    return isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt, SystemExit))


def _contains_control_flow(exc: BaseException) -> bool:
    """True when any leaf of *exc* is a control-flow exception."""
    return any(_is_control_flow(leaf) for leaf in _iter_exception_leaves(exc))


def _all_leaves(exc: BaseException, predicate) -> bool:  # noqa: ANN001
    """True when *exc* has leaves and every leaf satisfies *predicate*.

    A group must classify uniformly before it is reduced to one of its
    leaves: a tunnel error bundled with an image failure (or any unrelated
    error) is not "a tunnel error", and retrying it as one would silently
    discard the other failure. Mixed groups propagate untouched; the full
    group is already in the diagnostics.
    """
    leaves = list(_iter_exception_leaves(exc))
    return bool(leaves) and all(predicate(leaf) for leaf in leaves)


def _exception_texts(exc: BaseException) -> list[str]:
    """Repr of *exc* and of every leaf below it, flattened."""
    texts = [repr(exc)]
    if isinstance(exc, BaseExceptionGroup):
        for sub in exc.exceptions:
            texts.extend(_exception_texts(sub))
    return texts


def is_tunnel_dead(exc: BaseException) -> bool:
    """Return True when *exc* means the tunnel needs reconnecting."""
    messages = (text.lower() for text in _exception_texts(exc))
    return any(
        pattern in message for message in messages for pattern in _TUNNEL_DEAD_PATTERNS
    )


# Anchored to the controller's observed error phrasings rather than a
# loose word-proximity window: an 80-char span containing both words
# matched unrelated quoted payloads and log pastes, downgrading real
# failures to infrastructure. Observed shapes:
#   "lease perf-9c1e9de5 released"            (SDK LeaseError)
#   'lease "ns/.../perf-x" has already been released'  (FAILED_PRECONDITION)
#   "no such lease" / "lease not found"
_LEASE_RELEASED_PATTERNS = (
    re.compile(r"\blease\s+\S{1,200}\s+released\b"),
    re.compile(r"\blease\s+(?:\S{1,200}\s+)?has already been released\b"),
    re.compile(r"\blease\s+\S{1,200}\s+expired\b"),
    re.compile(r"\bno such lease\b"),
    re.compile(r"\blease not found\b"),
)


def is_lease_released(exc: BaseException) -> bool:
    """Return True when *exc* means the lease itself no longer exists."""
    messages = (text.lower() for text in _exception_texts(exc))
    return any(
        pattern.search(message)
        for message in messages
        for pattern in _LEASE_RELEASED_PATTERNS
    )


_INFRASTRUCTURE_ERROR_DIAGNOSTIC = (
    "INFRASTRUCTURE_ERROR: This failure is caused by the "
    "test environment (not the OS image). Retrying with "
    "a different image variant will not help."
)


def is_infrastructure_error(exc: BaseException) -> bool:
    """Return True if *exc* looks like an infrastructure error.

    Infrastructure errors are failures in the test environment (network,
    board firmware, gRPC tunnel, lease management) rather than problems
    with the OS image. Retrying with a different image variant will not fix
    them.
    """
    # ExceptionGroup / TaskGroup wrappers are always infrastructure.
    if isinstance(exc, (ExceptionGroup, BaseExceptionGroup)):
        return True
    # A released lease is gone from the controller: no image variant can
    # fix it. The SDK raises this as a plain LeaseError whose text is
    # "lease <id> released", which the substring patterns below miss.
    if is_lease_released(exc):
        return True
    # A dead tunnel is recoverable by reconnecting, but never by a
    # different image variant; the tunnel patterns (exporter unreachable,
    # transport closing) are absent from the substring list below.
    if is_tunnel_dead(exc):
        return True

    msg = repr(exc).lower()
    return any(p in msg for p in _INFRASTRUCTURE_ERROR_PATTERNS)


@dataclass
class ProvisionResult:
    """Structured result from deterministic provisioning."""

    success: bool = False
    ip: str = ""
    board_name: str = ""
    ssh_user: str = "root"
    ssh_key_path: str = ""
    diagnostics: list[str] = field(default_factory=list)
    flash_duration_s: float = 0.0
    boot_duration_s: float = 0.0
    serial_log_path: str = ""
    infrastructure_error: bool = False

    def to_tool_response(self, artifact_dir: str = "") -> dict[str, Any]:
        """Build a provider-agnostic tool response dict.

        Keeps Jumpstarter-specific field names (flash_duration_s,
        board_name, infrastructure_error) in the Jumpstarter module
        instead of the generic platform server.
        """
        response: dict[str, Any] = {
            "success": self.success,
            "ip": self.ip,
            "board_name": self.board_name,
            "ssh_user": self.ssh_user,
            "ssh_key_path": self.ssh_key_path,
            "diagnostics": self.diagnostics,
            "flash_duration_s": self.flash_duration_s,
            "boot_duration_s": self.boot_duration_s,
            "infrastructure_error": self.infrastructure_error,
        }
        if artifact_dir:
            artifact_files = []
            _ad = Path(artifact_dir)
            for name in ("flash-diagnostics.json", "serial-capture.log"):
                if (_ad / name).exists():
                    artifact_files.append(str(_ad / name))
            if artifact_files:
                response["full_output_hint"] = (
                    "Full diagnostics available via read_artifact_file(): "
                    + ", ".join(artifact_files)
                )
        return response


def lease_release_on_exit(lease_name: str) -> bool:
    """Whether the SDK will delete the lease when its context exits.

    Mirrors ``ClientConfigV1Alpha1.lease_async``: the SDK sets
    ``release_lease = lease_name == ""`` (with ``JMP_LEASE`` as a fallback
    source for the name) and issues DeleteLease on exit when that is true.

    Logged at acquisition so a client-side record can prove whether this
    process was even able to release the lease, instead of inferring it from
    the absence of other log lines.
    """
    env_lease = os.environ.get("JMP_LEASE", "")
    if env_lease:
        # A stale inherited JMP_LEASE silently flips the audit
        # classification; make its presence visible at debug level.
        logger.debug(
            "[lease-audit] JMP_LEASE=%r is set in the environment and "
            "affects the release-on-exit classification",
            env_lease,
        )
    return not (lease_name or os.environ.get("JMP_LEASE", ""))


_DEFAULT_PROVISION_LEASE_DURATION_SECONDS = 14_400


async def _probe_board_after_flash_failure(
    client: Any,
    diag: list[str],
) -> None:
    """Best-effort board state probe after flash failure.

    Captures power and serial state so the synthesis agent can
    distinguish power control, serial/USB, and firmware issues
    instead of just reporting 'U-Boot prompt timeout'.
    """
    from anyio import to_thread

    # Power off/on to see if power control works
    try:
        await asyncio.wait_for(
            to_thread.run_sync(client.power.off, abandon_on_cancel=True),
            timeout=30,
        )
        diag.append("Post-flash probe: power off OK")
    except TimeoutError:
        diag.append("Post-flash probe: power off timed out")
        return
    except Exception as exc:
        diag.append(f"Post-flash probe: power off failed: {exc}")
        return  # No point continuing if we can't control power

    await asyncio.sleep(20)

    try:
        await asyncio.wait_for(
            to_thread.run_sync(client.power.on, abandon_on_cancel=True),
            timeout=30,
        )
        diag.append("Post-flash probe: power on OK")
    except TimeoutError:
        diag.append("Post-flash probe: power on timed out")
        return
    except Exception as exc:
        diag.append(f"Post-flash probe: power on failed: {exc}")
        return

    # Brief serial read to see if the board outputs anything
    console = getattr(client, "console", None)
    if console is None:
        diag.append("Post-flash probe: no console driver available")
        return
    try:
        serial_data = await asyncio.wait_for(
            to_thread.run_sync(
                lambda: console.read(4096),
                abandon_on_cancel=True,
            ),
            timeout=10,
        )
        if serial_data:
            preview = (
                serial_data[:500]
                if isinstance(serial_data, bytes)
                else str(serial_data)[:500]
            )
            diag.append(
                f"Post-flash probe: serial output ({len(serial_data)} bytes): "
                f"{preview!r}"
            )
        else:
            diag.append("Post-flash probe: no serial output in 10s")
    except TimeoutError:
        diag.append(
            "Post-flash probe: serial read timed out (10s) "
            "\u2014 board may not be outputting"
        )
    except Exception as exc:
        diag.append(f"Post-flash probe: serial read failed: {exc}")


def _write_flash_diagnostics(
    artifact_dir: str,
    ticket_id: str,
    diag: list[str],
) -> None:
    """Write flash diagnostics to artifact file and log.

    Called on flash failure so diagnostics are durable even
    if the LLM is unavailable to process the tool result.
    """
    from providers.execution import (
        AuditedFilesystem,
        RootedPath,
        durable_filesystem_emitter,
    )
    from providers.redaction import get_shared_redactor

    redactor = get_shared_redactor()
    safe_diagnostics = [
        _redact_flash_detail(ticket_id, item, redactor=redactor) for item in diag
    ]
    summary = "\n".join(safe_diagnostics)
    logger.warning(
        "[platform] Flash diagnostics for %s:\n%s",
        ticket_id,
        summary,
    )
    if artifact_dir:
        payload = json.dumps(
            {
                "ticket_id": ticket_id,
                "diagnostics": safe_diagnostics,
            },
            indent=2,
        )
        if ticket_id:
            filesystem = AuditedFilesystem(
                RootedPath(
                    artifact_dir,
                    "artifact",
                    logical_prefix="platform-provision",
                ),
                ticket_id=ticket_id,
                emit=durable_filesystem_emitter(),
                critical=True,
            )
        else:
            filesystem = AuditedFilesystem.system(artifact_dir)
        filesystem.write("flash-diagnostics.json", payload, mode=0o600)
        logger.info(
            "[platform] Flash diagnostics written to %s",
            f"{artifact_dir}/flash-diagnostics.json",
        )


def _format_exception_chain(exc: BaseException) -> str:
    """Recursively unwrap exception chains and ExceptionGroups.

    FlashError wraps ExceptionGroup whose str() hides
    sub-exceptions.  This produces a flat, readable summary
    of the full chain.
    """
    parts: list[str] = []
    seen: set[int] = set()
    queue: list[BaseException] = [exc]
    while queue:
        e = queue.pop(0)
        if id(e) in seen:
            continue
        seen.add(id(e))
        parts.append(f"{type(e).__name__}: {e}")
        # Unwrap ExceptionGroup sub-exceptions
        if isinstance(e, BaseExceptionGroup):
            for sub in e.exceptions:
                queue.append(sub)
        # Follow the cause/context chain
        if e.__cause__ is not None:
            queue.append(e.__cause__)
        elif e.__context__ is not None:
            queue.append(e.__context__)
    return "; ".join(parts)


def _redact_flash_detail(
    ticket_id: str,
    detail: str,
    *,
    redactor: Any | None = None,
) -> str:
    """Redact exception text and remove potentially signed URL parameters."""
    from urllib.parse import urlsplit, urlunsplit

    from providers.redaction import get_shared_redactor

    safe_detail = (redactor or get_shared_redactor()).redact_string(ticket_id, detail)
    url_pattern = re.compile(r"\b(?:https?|s3|gs)://[^\s\"'<>]+", re.IGNORECASE)
    trailing_punctuation = ".,;:!?)]}"

    def strip_query(match: re.Match[str]) -> str:
        candidate = match.group(0)
        suffix = ""
        while candidate and candidate[-1] in trailing_punctuation:
            suffix = candidate[-1] + suffix
            candidate = candidate[:-1]
        try:
            parts = urlsplit(candidate)
        except ValueError:
            return "[REDACTED:url]" + suffix
        if parts.query or parts.fragment:
            candidate = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
        return candidate + suffix

    return url_pattern.sub(strip_query, safe_detail)


async def provision_jumpstarter(
    lease_name: str,
    flash_url: str | dict[str, str],
    ssh_public_key: str,
    ssh_key_path: str = "",
    board_name: str = "",
    client_config_path: str = "",
    selector: str = "",
    serial_capture: bool = False,
    artifact_dir: str = "",
    ticket_id: str = "",
    lease_duration_seconds: int = _DEFAULT_PROVISION_LEASE_DURATION_SECONDS,
) -> ProvisionResult:
    """Run the deterministic flash + boot + verify sequence.

    Uses the Jumpstarter Python SDK directly. The lease
    context (serve_unix_async) keeps the gRPC tunnel alive
    across flash and power cycles.

    Args:
        lease_name: Jumpstarter lease ID.
        flash_url: URL of the OS image to flash (single
            string for EBBR), or dict of {partition: url}
            for multi-partition boards (SA8775P).
        ssh_public_key: Public key to inject.
        ssh_key_path: Path to the private key.
        board_name: Exporter name for diagnostics.
        client_config_path: Path to Jumpstarter client
            config. Auto-detected if empty.
        serial_capture: If True, capture serial output
            during provisioning via jmp serial pipe.
        artifact_dir: Directory for serial log. Falls
            back to a temp file if empty.
        lease_duration_seconds: Lease duration to retain while provisioning.
            Defaults to the resource-agent allocation default of four hours.

    Returns:
        ProvisionResult with success/failure and diagnostics.
    """
    diag: list[str] = []
    result = ProvisionResult(
        board_name=board_name,
        ssh_key_path=ssh_key_path,
    )

    # NOTE: serial capture (j serial pipe) is intentionally NOT
    # started during provisioning.  The serial pipe subprocess
    # opens a gRPC tunnel to the board's serial port, which
    # conflicts with the flash tool's own serial/pexpect
    # connection inside reboot_to_console().  Running both
    # concurrently on the same lease causes pexpect EOF — the
    # flash tool's TCP port-forward gets closed because the
    # serial port is already held by the pipe subprocess.
    #
    # Diagnosed by reproducing: "jmp shell -- j storage flash"
    # succeeds from the pod when no serial pipe is running, but
    # provision code that started serial pipe first failed
    # consistently with pexpect EOF on the U-Boot '=>' prompt.
    #
    # Flash diagnostics come from _format_exception_chain() and
    # flash-diagnostics.json.  Boot-phase serial capture is the
    # benchmark agent's responsibility.
    if serial_capture and lease_name:
        logger.info(
            "[platform] Skipping pre-flash serial capture (conflicts "
            "with flash tool serial access); boot-phase capture is "
            "handled by the benchmark agent"
        )

    try:
        # Run the blocking Jumpstarter SDK calls in a
        # thread to avoid blocking the asyncio loop.
        loop = asyncio.get_event_loop()
        prov_result = await loop.run_in_executor(
            None,
            _provision_sync,
            lease_name,
            flash_url,
            ssh_public_key,
            board_name,
            client_config_path,
            selector,
            lease_duration_seconds,
            ticket_id,
            artifact_dir,
        )
        result = prov_result
    except asyncio.CancelledError:
        # Cancellation is a control-flow signal.  The finally block still
        # stops serial capture, but the caller must observe cancellation.
        raise
    except FilesystemAuditError:
        # A critical ticket artifact must not be reported as safely handled
        # when its audit record could not be durably delivered.
        raise
    except Exception as exc:
        # Unwrap ExceptionGroup/TaskGroup to expose the
        # real error (e.g., 'Failed to get U-Boot prompt')
        # instead of the generic wrapper message.
        real_errors = []
        if hasattr(exc, "exceptions"):
            for sub in exc.exceptions:
                real_errors.append(str(sub))
                if hasattr(sub, "exceptions"):
                    for nested in sub.exceptions:
                        real_errors.append(str(nested))
        if real_errors:
            diag.append(f"Provisioning failed: {'; '.join(real_errors)}")
        else:
            diag.append(f"Provisioning exception: {exc}")
        if is_infrastructure_error(exc):
            result.infrastructure_error = True
            diag.append(
                "INFRASTRUCTURE_ERROR: This failure is caused by the test "
                "environment (not the OS image). Retrying with a different "
                "image variant will not help."
            )
        logger.error(
            "[platform] Provisioning failed: %s",
            exc,
            exc_info=True,
        )
    finally:
        pass

    if diag:
        result.diagnostics.extend(diag)
    return result


def _provision_sync(
    lease_name: str,
    flash_url: str | dict[str, str],
    ssh_public_key: str,
    board_name: str,
    client_config_path: str,
    selector: str = "",
    lease_duration_seconds: int = _DEFAULT_PROVISION_LEASE_DURATION_SECONDS,
    ticket_id: str = "",
    artifact_dir: str = "",
) -> ProvisionResult:
    """Synchronous provisioning — runs in executor thread.

    Uses anyio.from_thread.BlockingPortal internally
    (required by the Jumpstarter SDK).
    """
    from anyio import run as anyio_run

    return anyio_run(
        _provision_async,
        lease_name,
        flash_url,
        ssh_public_key,
        board_name,
        client_config_path,
        selector,
        lease_duration_seconds,
        ticket_id,
        artifact_dir,
    )


def _parse_exporter_address(addr: Any) -> str:
    """Extract IP from an exporter address string.

    Handles formats: 'host:port', 'tcp://host:port', bare IP.
    """
    from urllib.parse import urlparse

    addr_str = str(addr)
    if "://" in addr_str:
        parsed = urlparse(addr_str)
        return parsed.hostname or ""
    if ":" in addr_str:
        return addr_str.split(":")[0]
    return addr_str


def _record_tunnel_lost(
    result: ProvisionResult,
    diag: list[str],
    *,
    board_name: str,
    ticket_id: str,
    attempt: int,
    attempts: int,
    exc: BaseException,
    artifact_dir: str,
) -> ProvisionResult | None:
    """Record a tunnel loss.

    Returns a terminal result when no attempts remain, or None when the
    caller should reconnect with a fresh tunnel on its next attempt.
    """
    safe_exc = _redact_flash_detail(ticket_id, _format_exception_chain(exc))
    logger.warning(
        "[platform] Jumpstarter tunnel lost for %s (%s) on attempt %d/%d: %s",
        board_name,
        ticket_id,
        attempt,
        attempts,
        safe_exc,
    )
    if attempt == attempts:
        diag.append(f"Tunnel lost on all {attempts} attempts: {safe_exc}")
        # A dead tunnel is infrastructure by definition: the
        # test environment's gRPC channel failed, not the image.
        result.infrastructure_error = True
        diag.append(_INFRASTRUCTURE_ERROR_DIAGNOSTIC)
        _write_flash_diagnostics(artifact_dir, ticket_id, diag)
        result.diagnostics = diag
        return result
    diag.append(f"Tunnel lost (attempt {attempt}); reconnecting with a fresh channel")
    return None


def _finish_lease_ended(
    result: ProvisionResult,
    diag: list[str],
    *,
    board_name: str,
    ticket_id: str,
    attempt: int,
    attempts: int,
    exc: BaseException,
    artifact_dir: str,
) -> ProvisionResult:
    """Record a lease-ended failure and stop: no reconnect can succeed."""
    safe_exc = _redact_flash_detail(ticket_id, _format_exception_chain(exc))
    logger.error(
        "[platform] Lease ended during provisioning for %s (%s) on attempt %d/%d: %s",
        board_name,
        ticket_id,
        attempt,
        attempts,
        safe_exc,
    )
    diag.append(f"Lease ended during provisioning: {safe_exc}")
    result.infrastructure_error = True
    diag.append(_INFRASTRUCTURE_ERROR_DIAGNOSTIC)
    _write_flash_diagnostics(artifact_dir, ticket_id, diag)
    result.diagnostics = diag
    return result


async def _provision_async(
    lease_name: str,
    flash_url: str | dict[str, str],
    ssh_public_key: str,
    board_name: str,
    client_config_path: str,
    selector: str = "",
    lease_duration_seconds: int = _DEFAULT_PROVISION_LEASE_DURATION_SECONDS,
    ticket_id: str = "",
    artifact_dir: str = "",
) -> ProvisionResult:
    """Async provisioning using the Jumpstarter SDK."""
    from anyio.from_thread import BlockingPortal
    from jumpstarter.client.client import client_from_path
    from jumpstarter.config.client import ClientConfigV1Alpha1

    diag: list[str] = []
    result = ProvisionResult(board_name=board_name)
    # Per-attempt success/ip must not leak through teardown: the inner
    # _run_provision_steps can set success=True before its async contexts
    # exit, and a failure during exit could otherwise return the already-
    # published success. Track the boundary and restore on failure.
    _attempt_saved: dict[str, object] | None = None

    # Load client config
    if not client_config_path:
        config_dir = Path.home() / ".config" / "jumpstarter" / "clients"
        configs = list(config_dir.glob("*.yaml"))
        if not configs:
            result.diagnostics = ["No Jumpstarter client config found"]
            return result
        client_config_path = str(configs[0])

    # Two tunnel attempts. A dead tunnel is recoverable: the lease is a
    # cluster resource that outlives this process's gRPC channel, so
    # re-entering lease_async reattaches and serve_unix_async opens a
    # fresh local socket. Retrying on the same client cannot work, since
    # it still holds the dead channel. The config and portal are rebuilt
    # per attempt so the retry cannot inherit a dead channel through
    # either object; the diag list is intentionally cumulative across
    # attempts so the artifact shows the full history of the run.
    attempts = 2
    for attempt in range(1, attempts + 1):
        config = ClientConfigV1Alpha1.from_file(client_config_path)
        async with BlockingPortal() as portal:
            try:
                # When lease_name is set, the resource agent already
                # created the lease. Don't pass selector — it causes
                # a mismatch if the key order differs and the SDK
                # creates a new lease instead of reusing the existing.
                async with config.lease_async(
                    selector=None if lease_name else (selector or None),
                    exporter_name=None,
                    lease_name=lease_name,
                    duration=timedelta(seconds=lease_duration_seconds),
                    portal=portal,
                ) as lease:
                    result.board_name = (
                        getattr(lease, "exporter_name", "") or board_name
                    )
                    diag.append(
                        f"Lease acquired: {lease.name} "
                        f"(exporter={result.board_name}, attempt {attempt})"
                    )
                    release_on_exit = lease_release_on_exit(lease_name)
                    # Warning level: the package root logger sits at WARNING,
                    # so an INFO line here is never emitted. One line per
                    # lease attachment is cheap and it is the record that
                    # proves whether this process could have released it.
                    logger.warning(
                        "[lease-audit] acquire lease=%s attempt=%d/%d "
                        "exporter=%s release_on_exit=%s pid=%d",
                        lease.name,
                        attempt,
                        attempts,
                        result.board_name,
                        release_on_exit,
                        os.getpid(),
                    )
                    if release_on_exit:
                        # The SDK deletes the lease when this context exits.
                        # Provisioning must reattach by name so a running
                        # flash cannot be cancelled by our own teardown.
                        logger.warning(
                            "[lease-audit] release_on_exit is true for %s; "
                            "the SDK will delete this lease when the context "
                            "exits",
                            lease.name,
                        )

                    async with lease.serve_unix_async() as path:
                        with ExitStack() as stack:
                            async with client_from_path(
                                path,
                                portal,
                                stack,
                                allow=config.drivers.allow,
                                unsafe=config.drivers.unsafe,
                            ) as client:
                                return await _run_provision_steps(
                                    client,
                                    flash_url,
                                    ssh_public_key,
                                    result,
                                    diag,
                                    board_name=board_name,
                                    ticket_id=ticket_id,
                                    artifact_dir=artifact_dir,
                                )
            except LeaseReleasedError as exc:
                # The lease ended during provisioning. Reconnecting cannot
                # succeed because the lease object is gone from the
                # controller, so record the cause and stop.
                return _finish_lease_ended(
                    result,
                    diag,
                    board_name=board_name,
                    ticket_id=ticket_id,
                    attempt=attempt,
                    attempts=attempts,
                    exc=exc,
                    artifact_dir=artifact_dir,
                )
            except (TunnelDeadError, BaseExceptionGroup) as caught:
                # Cancellation bundled into a group must propagate, not be
                # retried: retrying would delay teardown by up to a full
                # flash.
                if _contains_control_flow(caught):
                    raise
                # The SDK's DriverClient runs nested task groups
                # internally; a terminal error can arrive directly, wrapped
                # one level deep, or nested several levels deep. Classify
                # from the leaves so depth does not matter — but only when
                # the group classifies uniformly: a tunnel error bundled
                # with an unrelated failure is not "a tunnel error", and a
                # mixed group propagates untouched rather than being
                # retried as its most recognizable leaf.
                leaves = list(_iter_exception_leaves(caught))
                released = next(
                    (
                        leaf
                        for leaf in leaves
                        if isinstance(leaf, LeaseReleasedError)
                        or is_lease_released(leaf)
                    ),
                    None,
                )
                if released is not None and _all_leaves(
                    caught,
                    lambda leaf: (
                        isinstance(leaf, LeaseReleasedError) or is_lease_released(leaf)
                    ),
                ):
                    return _finish_lease_ended(
                        result,
                        diag,
                        board_name=board_name,
                        ticket_id=ticket_id,
                        attempt=attempt,
                        attempts=attempts,
                        exc=released,
                        artifact_dir=artifact_dir,
                    )
                tunnel_dead = next(
                    (
                        leaf
                        for leaf in leaves
                        if isinstance(leaf, TunnelDeadError) or is_tunnel_dead(leaf)
                    ),
                    None,
                )
                if tunnel_dead is not None and _all_leaves(
                    caught,
                    lambda leaf: (
                        isinstance(leaf, TunnelDeadError) or is_tunnel_dead(leaf)
                    ),
                ):
                    outcome = _record_tunnel_lost(
                        result,
                        diag,
                        board_name=board_name,
                        ticket_id=ticket_id,
                        attempt=attempt,
                        attempts=attempts,
                        exc=tunnel_dead,
                        artifact_dir=artifact_dir,
                    )
                    if outcome is not None:
                        return outcome
                    # Outcome None: reconnect with a fresh tunnel on the
                    # next attempt (the for-loop continues).
                else:
                    # Mixed or unrecognized group: propagate untouched.
                    raise
            except Exception as exc:
                # A raw SDK LeaseError("lease X released") or an unwrapped
                # tunnel-death error raised while entering lease_async() or
                # serve_unix_async() is a plain exception: it reaches
                # neither the marker handlers nor the group handler.
                # Normalize both here so the ticket gets the precise
                # outcome — lease-ended or reconnect — instead of a generic
                # failure that looks image-related.
                if is_lease_released(exc):
                    return _finish_lease_ended(
                        result,
                        diag,
                        board_name=board_name,
                        ticket_id=ticket_id,
                        attempt=attempt,
                        attempts=attempts,
                        exc=exc,
                        artifact_dir=artifact_dir,
                    )
                if is_tunnel_dead(exc):
                    outcome = _record_tunnel_lost(
                        result,
                        diag,
                        board_name=board_name,
                        ticket_id=ticket_id,
                        attempt=attempt,
                        attempts=attempts,
                        exc=exc,
                        artifact_dir=artifact_dir,
                    )
                    if outcome is not None:
                        return outcome
                    # Fall through: the for-loop reconnects with a fresh
                    # tunnel on the next attempt.
                    continue
                raise

    # Unreachable: the loop either returns a result or raises.
    result.diagnostics = diag
    return result


async def _run_driver_call(fn: Any, *args: Any) -> Any:
    """Run one driver call, converting terminal failures to markers.

    The post-flash stages (power, IP discovery, SSH) funnel through this
    so classification is uniform: a dead tunnel unwinds to the reconnect
    loop instead of being retried against the client that holds the dead
    channel, and an ended lease is reported rather than retried. The flash
    step keeps its own inline classification because it has stage-specific
    retry and diagnostics around it.
    """
    from anyio import to_thread

    try:
        return await to_thread.run_sync(lambda: fn(*args))
    except asyncio.CancelledError:
        raise
    except BaseException as exc:
        if isinstance(exc, (TunnelDeadError, LeaseReleasedError)):
            raise
        # Control flow (cancellation, interrupts) bundled with an error
        # must not be converted into a retryable marker.
        if _contains_control_flow(exc):
            raise
        # Convert only when the exception classifies uniformly: a group
        # mixing a tunnel error with an unrelated failure propagates
        # untouched rather than being retried as its recognizable leaf.
        if _all_leaves(exc, is_lease_released):
            raise LeaseReleasedError(str(exc)) from exc
        if _all_leaves(exc, is_tunnel_dead):
            raise TunnelDeadError(str(exc)) from exc
        raise


async def _run_provision_steps(
    client: Any,
    flash_url: str | dict[str, str],
    ssh_public_key: str,
    result: ProvisionResult,
    diag: list[str],
    *,
    board_name: str = "",
    ticket_id: str = "",
    artifact_dir: str = "",
) -> ProvisionResult:
    """Execute the deterministic provision steps."""
    # ── Step 1: Flash ────────────────────────────────
    # Ensure the board is in a known power state before
    # The flash tool (client.storage.flash) does its own
    # internal power cycle via reboot_to_console().  A
    # pre-flash power cycle through the same client session
    # leaves stale serial/port-forward state that causes
    # the flash tool's pexpect to get EOF on the U-Boot
    # prompt.  Diagnosed by comparing pod SDK calls (fail)
    # vs separate jmp shell sessions (succeed) — the latter
    # get fresh gRPC connections with no carried-over state.
    from anyio import to_thread

    if isinstance(flash_url, dict):
        logger.info(
            "[platform] Flashing %s (%d partitions: %s)",
            result.board_name,
            len(flash_url),
            ", ".join(flash_url.keys()),
        )
    else:
        logger.info("[platform] Flashing %s", result.board_name)
    t0 = time.monotonic()
    try:
        await to_thread.run_sync(lambda: client.storage.flash(flash_url))
        result.flash_duration_s = time.monotonic() - t0
        diag.append(f"Flash succeeded in {result.flash_duration_s:.0f}s")
    except Exception as exc:
        result.flash_duration_s = time.monotonic() - t0
        # An ended lease cannot be recovered by reconnecting: the lease
        # object is gone from the controller. Report it as its own failure so
        # the ticket says what happened instead of retrying a vanished lease.
        if _all_leaves(exc, is_lease_released):
            diag.append(
                "Flash aborted: the lease ended during provisioning "
                f"({_format_exception_chain(exc)[:200]})"
            )
            result.diagnostics = diag
            raise LeaseReleasedError(str(exc)) from exc
        # A dead tunnel cannot be retried on this client: it holds the dead
        # channel. Reconnect by unwinding to the caller, which owns the
        # lease/socket/client context and can retry with a fresh tunnel.
        if _all_leaves(exc, is_tunnel_dead):
            diag.append(
                "Flash aborted: Jumpstarter tunnel lost after "
                f"{result.flash_duration_s:.0f}s; reconnecting"
            )
            result.diagnostics = diag
            raise TunnelDeadError(str(exc)) from exc
        # Use repr() for ExceptionGroup/TaskGroup so sub-exception
        # messages are visible in diagnostics, not just the group label.
        safe_exc = _redact_flash_detail(ticket_id, _format_exception_chain(exc))
        diag.append(f"Flash failed ({result.flash_duration_s:.0f}s): {safe_exc}")
        logger.error(
            "[platform] Flash failed for %s (%s) after %.0fs: %s",
            board_name,
            ticket_id,
            result.flash_duration_s,
            safe_exc,
        )
        # Retry once
        logger.warning("[platform] Flash failed, retrying")
        diag.append("Retrying flash...")
        t0 = time.monotonic()
        try:
            await to_thread.run_sync(lambda: client.storage.flash(flash_url))
            result.flash_duration_s = time.monotonic() - t0
            diag.append(f"Flash retry succeeded in {result.flash_duration_s:.0f}s")
        except Exception as exc2:
            retry_duration = time.monotonic() - t0
            safe_exc2 = _redact_flash_detail(ticket_id, _format_exception_chain(exc2))
            diag.append(f"Flash retry failed ({retry_duration:.0f}s): {safe_exc2}")
            logger.error(
                "[platform] Flash retry failed for %s (%s) after %.0fs: %s",
                board_name,
                ticket_id,
                retry_duration,
                safe_exc2,
            )
            if _all_leaves(exc2, is_lease_released):
                # The lease ended during the retry. No probe or further
                # step can succeed against a vanished lease, and no image
                # variant can fix it.
                diag.append(
                    "Flash retry aborted: the lease ended during "
                    f"provisioning ({safe_exc2[:200]})"
                )
                result.infrastructure_error = True
                diag.append(_INFRASTRUCTURE_ERROR_DIAGNOSTIC)
                _write_flash_diagnostics(artifact_dir, ticket_id, diag)
                result.diagnostics = diag
                return result
            if _all_leaves(exc2, is_tunnel_dead):
                # The tunnel died on the retry. The client holds the dead
                # channel, so unwinding to the reconnect loop (a fresh
                # tunnel and a full re-flash) is the only recovery.
                diag.append(
                    "Flash retry aborted: Jumpstarter tunnel lost; "
                    "reconnecting with a fresh channel"
                )
                result.diagnostics = diag
                raise TunnelDeadError(str(exc2)) from exc2
            if is_infrastructure_error(exc) or is_infrastructure_error(exc2):
                result.infrastructure_error = True
                diag.append(_INFRASTRUCTURE_ERROR_DIAGNOSTIC)
            # Probe board state after flash failure so the synthesis
            # agent can distinguish power, serial, and firmware issues.
            await _probe_board_after_flash_failure(client, diag)
            # Write diagnostics directly to artifact so they
            # survive even if the LLM is unavailable to process
            # the tool result.
            _write_flash_diagnostics(artifact_dir, ticket_id, diag)
            result.diagnostics = diag
            return result

    # ── Step 2: Power on ─────────────────────────────
    try:
        await _run_driver_call(client.power.on)
        diag.append("Power on OK")
    except (TunnelDeadError, LeaseReleasedError):
        # A dead tunnel or ended lease is terminal for this attempt:
        # unwind to the reconnect loop instead of continuing on a client
        # that can no longer reach the board.
        raise
    except Exception as exc:
        diag.append(f"Power on failed: {exc}")
        # Not fatal — flash may include power cycle

    # ── Step 3: Wait for boot ────────────────────────
    logger.info("[platform] Waiting %ds for boot", _BOOT_WAIT)
    diag.append(f"Waiting {_BOOT_WAIT}s for boot...")
    t0 = time.monotonic()
    await asyncio.sleep(_BOOT_WAIT)
    result.boot_duration_s = time.monotonic() - t0

    # ── Step 4: Discover IP ──────────────────────────
    ip = ""
    address_errors: list[BaseException] = []
    try:
        addr = await _run_driver_call(client.tcp.address)
        ip = _parse_exporter_address(addr)
        diag.append(f"IP discovered: {ip}")
    except (TunnelDeadError, LeaseReleasedError):
        # The tunnel died or the lease ended: retrying against this client
        # cannot work, and the 30/45/60s recovery sleeps below would only
        # delay the reconnect. Unwind immediately.
        raise
    except Exception as exc:
        address_errors.append(exc)
        diag.append(f"TCP address failed: {exc}")
        # The exporter may have temporarily disconnected
        # during reboot. Retry with backoff — the gRPC
        # session often recovers after 30-60s.
        _ADDR_RETRIES = 3
        _ADDR_BACKOFF = [30, 45, 60]  # seconds between retries
        for attempt in range(_ADDR_RETRIES):
            wait = _ADDR_BACKOFF[attempt]
            diag.append(
                f"Retry {attempt + 1}/{_ADDR_RETRIES}: "
                f"waiting {wait}s for exporter recovery..."
            )
            try:
                await _run_driver_call(lambda: client.power.cycle())
            except (TunnelDeadError, LeaseReleasedError):
                # The power cycle already shows the tunnel is dead: stop
                # before sleeping another 30-60s against a dead client.
                raise
            except Exception:
                pass
            await asyncio.sleep(wait)
            try:
                addr = await _run_driver_call(client.tcp.address)
                ip = _parse_exporter_address(addr)
                diag.append(f"IP discovered on retry {attempt + 1}: {ip}")
                break
            except (TunnelDeadError, LeaseReleasedError):
                raise
            except Exception as exc2:
                address_errors.append(exc2)
                diag.append(f"Retry {attempt + 1} failed: {exc2}")

    if not ip:
        diag.append("IP discovery failed")
        if any(is_infrastructure_error(exc) for exc in address_errors):
            result.infrastructure_error = True
            diag.append(_INFRASTRUCTURE_ERROR_DIAGNOSTIC)
        result.diagnostics = diag
        return result

    # Validate IP format
    if not re.match(r"^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}$", ip):
        diag.append(f"Invalid IP format: {ip!r}")
        result.diagnostics = diag
        return result

    result.ip = ip

    # Validate SSH connectivity before declaring the
    # platform ready. Catches: wrong/stale IP, network
    # not up, SSH not running, initramfs failures that
    # leave a login prompt but no network stack.
    import socket as _socket

    ssh_reachable = False
    for attempt in range(6):
        try:
            s = _socket.create_connection((ip, 22), timeout=10)
            s.close()
            ssh_reachable = True
            diag.append(f"SSH port 22 reachable on {ip} (attempt {attempt + 1})")
            break
        except (OSError, ConnectionRefusedError):
            if attempt < 5:
                await asyncio.sleep(10)

    if not ssh_reachable:
        diag.append(
            f"SSH port 22 unreachable on {ip} after 6"
            f" attempts (60s). The board may have booted"
            f" with no network, wrong IP, or a corrupt"
            f" image. Check serial output for boot errors."
        )
        result.diagnostics = diag
        return result

    # ── Step 5: Inject SSH key ───────────────────────
    if ssh_public_key:
        try:
            from jumpstarter_driver_ssh.client import (
                SSHCommandRunOptions,
            )

            # Pass the full command as a single string.
            # SSH concatenates argv with spaces for the
            # remote command. With ["bash", "-c", cmd],
            # SSH sends "bash -c mkdir ..." where bash
            # only sees "mkdir" as the -c argument.
            # A single string avoids the split.
            inject_cmd = (
                "mkdir -p /root/.ssh"
                " && chmod 700 /root/.ssh"
                " && echo '" + ssh_public_key + "'"
                " >> /root/.ssh/authorized_keys"
                " && chmod 600 /root/.ssh/authorized_keys"
            )
            ssh_result = await _run_driver_call(
                lambda: client.ssh.run(
                    SSHCommandRunOptions(capture_output=True),
                    [inject_cmd],
                )
            )
            if ssh_result.return_code != 0:
                stderr = getattr(ssh_result, "stderr", "")
                diag.append(
                    f"SSH key injection failed "
                    f"(exit={ssh_result.return_code}): "
                    f"{stderr[:200]}"
                )
                result.diagnostics = diag
                return result
            diag.append("SSH key injected")

            # Verify SSH works
            verify = await _run_driver_call(
                lambda: client.ssh.run(
                    SSHCommandRunOptions(capture_output=True),
                    ["echo", "SSH_OK"],
                )
            )
            stdout = getattr(verify, "stdout", "")
            if "SSH_OK" not in str(stdout):
                stderr = getattr(verify, "stderr", "")
                diag.append(f"SSH verification failed: {stderr[:200]}")
                result.diagnostics = diag
                return result
            diag.append("SSH verified")
        except (TunnelDeadError, LeaseReleasedError):
            # A dead tunnel or ended lease during key injection is terminal
            # for this attempt: unwind to the reconnect loop.
            raise
        except Exception as exc:
            diag.append(f"SSH key injection error: {exc}")
            result.diagnostics = diag
            return result

    # ── Success ──────────────────────────────────────
    result.success = True
    result.ssh_user = "root"
    result.diagnostics = diag
    logger.info(
        "[platform] Provisioning complete: %s → %s",
        result.board_name,
        ip,
    )
    return result


async def prepare_and_provision(
    custom_fields: dict[str, Any],
    ticket_id: str = "",
) -> tuple[ProvisionResult, str]:
    """Prepare arguments from ticket fields and run provisioning.

    Maps Jumpstarter ticket metadata (jumpstarter_flash,
    resource_provider_metadata, directives) to provision_jumpstarter()
    parameters.  This keeps ticket-field parsing in the Jumpstarter
    module instead of the generic platform server.

    Returns:
        (ProvisionResult, artifact_dir) tuple.
    """
    flash_info = custom_fields.get("jumpstarter_flash") or {}
    metadata = custom_fields.get("resource_provider_metadata") or {}

    if flash_info.get("error"):
        return (
            ProvisionResult(
                diagnostics=[
                    f"Flash resolution error: {flash_info['error']}",
                    f"Available variants: {flash_info.get('available_variants', [])}",
                ],
            ),
            "",
        )

    # Resolve flash URL(s) from structured targets or legacy command string.
    flash_targets = flash_info.get("flash_targets", [])
    if flash_targets:
        if len(flash_targets) == 1:
            flash_url: str | dict[str, str] = flash_targets[0].get("url", "")
        else:
            flash_url = {
                t["partition"]: t["url"]
                for t in flash_targets
                if t.get("partition") and t.get("url")
            }
    else:
        flash_command = flash_info.get("flash_command", "")
        if not flash_command:
            return (
                ProvisionResult(
                    diagnostics=[
                        "No flash_targets or flash_command in jumpstarter_flash"
                    ],
                ),
                "",
            )
        flash_url = ""
        for part in flash_command.split():
            if part.startswith("http"):
                flash_url = part
                break
        if not flash_url:
            flash_url = flash_command.replace("j storage flash ", "").strip()

    ssh_public_key = flash_info.get("ssh_public_key", "")
    ssh_key_path = flash_info.get("ssh_key_path", "") or custom_fields.get(
        "ssh_key_path", ""
    )

    if not ssh_public_key and ssh_key_path:
        pub_path = (
            Path(ssh_key_path)
            .expanduser()
            .with_suffix(Path(ssh_key_path).suffix + ".pub")
        )
        if pub_path.exists():
            ssh_public_key = pub_path.read_text().strip()

    board_name = metadata.get("exporter_name", "")
    lease_id = metadata.get("lease_id", "")
    selector = metadata.get("selector", "")
    lease_duration_seconds = metadata.get("duration_seconds")

    directives = custom_fields.get("directives") or {}
    serial_enabled = directives.get("serial_capture", False)

    artifact_dir = ""
    if ticket_id:
        from paths import create_artifact_dir

        artifact_dir = str(create_artifact_dir(ticket_id, "platform-provision"))

    provision_kwargs: dict[str, Any] = {
        "lease_name": lease_id,
        "flash_url": flash_url,
        "ssh_public_key": ssh_public_key,
        "ssh_key_path": ssh_key_path,
        "board_name": board_name,
        "selector": selector,
        "serial_capture": serial_enabled,
        "artifact_dir": artifact_dir,
        "ticket_id": ticket_id,
    }
    if isinstance(lease_duration_seconds, int) and lease_duration_seconds > 0:
        provision_kwargs["lease_duration_seconds"] = lease_duration_seconds

    result = await provision_jumpstarter(**provision_kwargs)
    return result, artifact_dir
