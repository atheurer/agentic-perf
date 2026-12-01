"""Crash-safe, per-process spool files for trace delivery.

Frames are ``length | JSON | sha256(JSON)``.  The acknowledgement is an
offset, written only after the server has acknowledged a frame; therefore a
crash can cause a replay but cannot discard an accepted event.
"""

from __future__ import annotations

import fcntl
import hashlib
import logging
import os
import socket
import stat
import struct
import threading
import time
from pathlib import Path
from typing import BinaryIO, Callable, Iterator

from paths import TRACE_SPOOL_DIR

from .limits import MAX_TRACE_INGEST_BODY_BYTES
from .models import TraceEventV1

_HEADER = struct.Struct("!I")
_DIGEST_SIZE = 32
_MAX_FRAME = 1_048_576
_WARN_AT_PERCENTAGES = (80, 90, 95)
DEFAULT_TRACE_SPOOL_MAX_BYTES = 512 * 1024 * 1024
logger = logging.getLogger(__name__)


class SpoolError(RuntimeError):
    """A local spool cannot be safely used."""


class SpoolBackpressure(SpoolError):
    """The durable spool has reached its configured cap."""


class SpoolCorruption(SpoolError):
    """A malformed frame was found and quarantined."""


class TraceSpool:
    """An append-only durable spool owned by exactly one producer process."""

    def __init__(
        self,
        directory: Path = TRACE_SPOOL_DIR,
        *,
        name: str | None = None,
        max_bytes: int = DEFAULT_TRACE_SPOOL_MAX_BYTES,
        create: bool = True,
    ) -> None:
        if max_bytes < _HEADER.size + _DIGEST_SIZE:
            raise ValueError("max_bytes is too small for a trace frame")
        from providers.execution import AuditedFilesystem

        self.directory = Path(directory)
        self._filesystem = AuditedFilesystem.system(self.directory)
        self._filesystem.mkdir(".")
        if not os.path.isdir(self.directory) or os.path.islink(self.directory):
            raise SpoolError("trace spool directory must not be a symlink")
        self._filesystem.chmod(".", 0o700)
        identity = name or f"{socket.gethostname()}-{os.getpid()}-{time.time_ns()}"
        if "/" in identity or identity in {"", ".", ".."}:
            raise ValueError("invalid spool name")
        self.path = self.directory / f"{identity}.spool"
        self.ack_path = self.directory / f"{identity}.ack"
        self.lock_path = self.directory / f"{identity}.lock"
        self.max_bytes = max_bytes
        self._warned_percentages: set[int] = set()
        self._full_logged = False
        self._verified_ack_offset: int | None = None
        created = not self.path.exists()
        if created and not create:
            raise FileNotFoundError(self.path)
        lock_fd = self._filesystem.open_descriptor(
            self.lock_path.name,
            os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
            mode=0o600,
        )
        try:
            if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
                raise SpoolError("trace spool lock must be a regular file")
            self._filesystem.set_descriptor_mode(lock_fd, 0o600)
            self._filesystem.lock_descriptor(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            self._filesystem.forget_descriptor(lock_fd)
            os.close(lock_fd)
            raise
        self._lock_fd = lock_fd
        try:
            if not create and not self.path.exists():
                self._filesystem.unlink(self.lock_path.name, missing_ok=True)
                raise FileNotFoundError(self.path)
            if created:
                flags = (
                    os.O_CREAT
                    | os.O_APPEND
                    | os.O_WRONLY
                    | getattr(os, "O_NOFOLLOW", 0)
                )
                fd = self._filesystem.open_descriptor(self.path.name, flags, mode=0o600)
                self._filesystem.forget_descriptor(fd)
                os.close(fd)
                self._fsync_dir()
            if self.path.is_symlink() or not self.path.is_file():
                raise SpoolError("trace spool must be a regular file")
            self._filesystem.chmod(self.path.name, 0o600)
        except BaseException:
            self._filesystem.lock_descriptor(lock_fd, fcntl.LOCK_UN)
            self._filesystem.forget_descriptor(lock_fd)
            os.close(lock_fd)
            self._lock_fd = None
            raise
        self._mutex = threading.RLock()

    def append(self, event: TraceEventV1) -> None:
        with self._mutex:
            payload = event.model_dump_json().encode("utf-8")
            if len(payload) > _MAX_FRAME:
                raise SpoolBackpressure("trace event exceeds maximum frame size")
            frame = (
                _HEADER.pack(len(payload)) + payload + hashlib.sha256(payload).digest()
            )
            current_size = self.path.stat().st_size
            projected_size = current_size + len(frame)
            if projected_size > self.max_bytes:
                if not self._full_logged:
                    logger.error(
                        "Trace spool %s cannot fit a trace event under its cap "
                        "(%d bytes used + %d requested > %d-byte cap)",
                        self.path.name,
                        current_size,
                        len(frame),
                        self.max_bytes,
                    )
                    self._full_logged = True
                raise SpoolBackpressure("trace spool size cap reached")
            self._filesystem.append(self.path.name, frame, sync=True)
            current_size = self.path.stat().st_size
            for percentage in _WARN_AT_PERCENTAGES:
                if (
                    current_size * 100 >= self.max_bytes * percentage
                    and percentage not in self._warned_percentages
                ):
                    logger.warning(
                        "Trace spool %s reached %d%% capacity (%d/%d bytes)",
                        self.path.name,
                        percentage,
                        current_size,
                        self.max_bytes,
                    )
                    self._warned_percentages.add(percentage)

    def _ack_offset(self) -> int:
        if self.ack_path.is_symlink():
            raise SpoolCorruption("spool acknowledgement must not be a symlink")
        try:
            value = int(self.ack_path.read_text().strip())
        except FileNotFoundError:
            return 0
        except (OSError, ValueError) as exc:
            raise SpoolCorruption("invalid spool acknowledgement") from exc
        return max(value, 0)

    def _write_ack(self, offset: int) -> None:
        self._filesystem.write(self.ack_path.name, str(offset), mode=0o600)
        self._fsync_dir()

    def _iter_pending(
        self,
        stream: BinaryIO,
        offset: int,
        *,
        check_cancelled: Callable[[], None] | None = None,
        limit: int | None = None,
        max_payload_bytes: int | None = None,
    ) -> Iterator[tuple[int, TraceEventV1]]:
        stream.seek(offset)
        count = 0
        payload_bytes = 0
        while limit is None or count < limit:
            if check_cancelled is not None:
                check_cancelled()
            header = stream.read(_HEADER.size)
            if not header:
                return
            if len(header) != _HEADER.size:
                self._quarantine("truncated-header")
                raise SpoolCorruption("truncated spool frame")
            length = _HEADER.unpack(header)[0]
            if length > _MAX_FRAME:
                self._quarantine("invalid-length")
                raise SpoolCorruption("untrusted spool frame length")
            payload = stream.read(length)
            digest = stream.read(_DIGEST_SIZE)
            if check_cancelled is not None:
                check_cancelled()
            if len(payload) != length or len(digest) != _DIGEST_SIZE:
                self._quarantine("truncated-frame")
                raise SpoolCorruption("truncated spool frame")
            if hashlib.sha256(payload).digest() != digest:
                self._quarantine("checksum")
                raise SpoolCorruption("spool checksum failure")
            try:
                event = TraceEventV1.model_validate_json(payload)
            except ValueError as exc:
                self._quarantine("invalid-json")
                raise SpoolCorruption("invalid spool event") from exc
            if (
                max_payload_bytes is not None
                and count > 0
                and payload_bytes + length > max_payload_bytes
            ):
                return
            payload_bytes += length
            count += 1
            boundary = stream.tell()
            self._verified_ack_offset = boundary
            yield boundary, event

    def pending(
        self, *, check_cancelled: Callable[[], None] | None = None
    ) -> Iterator[tuple[int, TraceEventV1]]:
        with self._mutex, self.path.open("rb") as stream:
            if check_cancelled is not None:
                check_cancelled()
            offset = self._validate_ack_boundary(
                stream, self._ack_offset(), check_cancelled=check_cancelled
            )
            yield from self._iter_pending(
                stream, offset, check_cancelled=check_cancelled
            )

    def pending_batch(
        self,
        limit: int,
        *,
        check_cancelled: Callable[[], None] | None = None,
        max_payload_bytes: int | None = None,
    ) -> list[tuple[int, TraceEventV1]]:
        """Read one bounded batch without holding the spool mutex during I/O."""
        if limit <= 0:
            raise ValueError("pending batch limit must be positive")
        if max_payload_bytes is not None and max_payload_bytes <= 0:
            raise ValueError("pending batch byte limit must be positive")
        with self._mutex, self.path.open("rb") as stream:
            if check_cancelled is not None:
                check_cancelled()
            offset = self._validate_ack_boundary(
                stream, self._ack_offset(), check_cancelled=check_cancelled
            )
            return list(
                self._iter_pending(
                    stream,
                    offset,
                    check_cancelled=check_cancelled,
                    limit=limit,
                    max_payload_bytes=max_payload_bytes,
                )
            )

    def acknowledge(
        self, offset: int, *, check_cancelled: Callable[[], None] | None = None
    ) -> None:
        with self._mutex:
            with self.path.open("rb") as stream:
                self._validate_ack_boundary(
                    stream, offset, check_cancelled=check_cancelled
                )
            self._write_ack(offset)

    def compact(self, *, check_cancelled: Callable[[], None] | None = None) -> None:
        """Atomically discard acknowledged bytes; old file remains on crash."""
        with self._mutex:
            offset = self._ack_offset()
            if not offset:
                return
            with self.path.open("rb") as source:
                self._validate_ack_boundary(
                    source, offset, check_cancelled=check_cancelled
                )
                source.seek(offset)
                temporary = self._filesystem.temporary_file(prefix=".spool-")
                try:
                    self._filesystem.write_stream(
                        temporary,
                        source,
                        mode=0o600,
                        check_cancelled=check_cancelled,
                    )
                    if check_cancelled is not None:
                        check_cancelled()
                    # Reset before replace: either crash window replays the old file
                    # or uses the compacted file from offset zero; neither loses data.
                    self._write_ack(0)
                    self._filesystem.rename(temporary, self.path.name)
                    self._verified_ack_offset = 0
                    self._fsync_dir()
                    self._warned_percentages.clear()
                    self._full_logged = False
                finally:
                    self._filesystem.unlink(temporary, missing_ok=True)

    def bytes_pending(self) -> int:
        return max(0, self.path.stat().st_size - self._ack_offset())

    def close(self) -> None:
        with self._mutex:
            if self._lock_fd is not None:
                if self.path.exists() and self.path.stat().st_size == 0:
                    self._filesystem.unlink(self.path.name)
                    self._filesystem.unlink(self.ack_path.name, missing_ok=True)
                    self._filesystem.unlink(self.lock_path.name, missing_ok=True)
                self._filesystem.lock_descriptor(self._lock_fd, fcntl.LOCK_UN)
                self._filesystem.forget_descriptor(self._lock_fd)
                os.close(self._lock_fd)
                self._lock_fd = None
                self._fsync_dir()

    def _quarantine(self, reason: str) -> None:
        target = self.directory / f"{self.path.name}.{reason}.{time.time_ns()}.bad"
        try:
            self._filesystem.rename(self.path.name, target.name)
            self._filesystem.touch(self.path.name, mode=0o600)
            self._filesystem.unlink(self.ack_path.name, missing_ok=True)
            self._verified_ack_offset = None
            self._fsync_dir()
            self._warned_percentages.clear()
            self._full_logged = False
        except OSError:
            pass

    def _fsync_dir(self) -> None:
        fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def _validate_ack_boundary(
        self,
        stream: BinaryIO,
        offset: int,
        *,
        check_cancelled: Callable[[], None] | None = None,
    ) -> int:
        """Reject acknowledgement offsets that could skip a partial frame."""
        if offset < 0:
            raise SpoolCorruption("negative spool acknowledgement")
        if check_cancelled is not None:
            check_cancelled()
        stream.seek(0, os.SEEK_END)
        size = stream.tell()
        if offset > size:
            self._quarantine("invalid-ack")
            raise SpoolCorruption("spool acknowledgement exceeds spool length")
        if self._verified_ack_offset == offset:
            return offset
        position = self._verified_ack_offset or 0
        if position > offset:
            position = 0
        stream.seek(position)
        while position < offset:
            if check_cancelled is not None:
                check_cancelled()
            header = stream.read(_HEADER.size)
            if len(header) != _HEADER.size:
                self._quarantine("invalid-ack")
                raise SpoolCorruption("spool acknowledgement is not frame aligned")
            length = _HEADER.unpack(header)[0]
            if length > _MAX_FRAME:
                self._quarantine("invalid-ack")
                raise SpoolCorruption("spool acknowledgement crosses invalid frame")
            stream.seek(length + _DIGEST_SIZE, os.SEEK_CUR)
            position = stream.tell()
        if position != offset:
            self._quarantine("invalid-ack")
            raise SpoolCorruption("spool acknowledgement is not frame aligned")
        self._verified_ack_offset = offset
        return offset


_PRUNE_MAX_BYTES = 100 * 1024 * 1024  # 100 MB
_PRUNE_MAX_AGE_SECONDS = 3600  # 1 hour


def _is_spool_locked(spool_name: str, spool_dir: Path) -> bool:
    """Check if a spool's lock file is held by an active producer."""
    from providers.execution import AuditedFilesystem

    lock_name = spool_name.removesuffix(".spool") + ".lock"
    lock_path = spool_dir / lock_name
    if not lock_path.exists():
        return False
    fs = AuditedFilesystem.system(spool_dir)
    try:
        fd = fs.open_descriptor(
            lock_name,
            os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
            mode=0o600,
        )
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False  # lock acquired — not actively owned
        except BlockingIOError:
            return True  # actively owned
        finally:
            fs.forget_descriptor(fd)
            try:
                os.close(fd)
            except OSError:
                pass
    except OSError:
        return True  # fail closed: assume locked when we cannot check


def _try_prune_file(path: Path, spool_dir: Path) -> bool:
    """Try to remove a spool or ack file, respecting active locks.

    For .spool and .ack files, check the corresponding .lock file.
    If the lock is held (producer active), skip the file.
    When a .spool file is pruned, also remove its .ack and .lock
    sidecars.
    """
    from providers.execution import AuditedFilesystem

    name = str(path.name)
    fs = AuditedFilesystem.system(spool_dir)

    # Determine the spool base name for lock checking
    if name.endswith(".spool"):
        spool_name = name
    elif name.endswith(".ack"):
        spool_name = name.removesuffix(".ack") + ".spool"
    else:
        spool_name = ""  # .bad files — no lock to check

    # Check if the corresponding spool is actively owned
    if spool_name and _is_spool_locked(spool_name, spool_dir):
        return False

    try:
        fs.unlink(path.name, missing_ok=True)
        logger.debug("Pruned spool file %s", path.name)
        # Clean up sidecars when removing a .spool file
        if name.endswith(".spool"):
            for suffix in (".ack", ".lock"):
                sidecar = name.removesuffix(".spool") + suffix
                fs.unlink(sidecar, missing_ok=True)
        return True
    except OSError:
        return False


def prune_spool_directory(
    directory: Path,
    *,
    max_total_bytes: int = _PRUNE_MAX_BYTES,
    max_age_seconds: float = _PRUNE_MAX_AGE_SECONDS,
) -> int:
    """Remove oldest spool files until total size is under *max_total_bytes*.

    Files older than *max_age_seconds* are removed unconditionally.  Locked
    (actively-owned) spool files are skipped.

    Returns the number of files removed.
    """
    root = Path(directory)
    if not root.exists():
        return 0
    if root.is_symlink() or not root.is_dir():
        return 0

    now = time.time()
    entries: list[tuple[Path, float, int]] = []  # (path, mtime, size)
    # .lock files are NOT pruned independently — they are only
    # removed alongside their .spool file in _try_prune_file.
    suffixes = (".spool", ".ack", ".bad")
    for path in root.iterdir():
        if path.is_symlink() or not path.is_file():
            continue
        if not any(path.name.endswith(s) or s in path.name for s in suffixes):
            continue
        try:
            st = path.stat()
        except OSError:
            continue
        entries.append((path, st.st_mtime, st.st_size))

    removed = 0

    # Phase 1: remove files older than max_age_seconds
    remaining: list[tuple[Path, float, int]] = []
    for path, mtime, size in entries:
        if now - mtime > max_age_seconds:
            if _try_prune_file(path, root):
                removed += 1
            else:
                remaining.append((path, mtime, size))
        else:
            remaining.append((path, mtime, size))

    # Phase 2: prune oldest first until under budget
    remaining.sort(key=lambda e: e[1])  # oldest first
    total = sum(s for _, _, s in remaining)
    for path, _mtime, size in remaining:
        if total <= max_total_bytes:
            break
        if _try_prune_file(path, root):
            removed += 1
            total -= size

    return removed


def drain_abandoned_spools(
    directory: Path,
    deliver: Callable[[TraceEventV1], None],
    *,
    deliver_batch: Callable[[list[TraceEventV1]], None] | None = None,
    deadline: float | None = None,
    batch_limit: int = 100,
) -> int:
    """Drain regular orphan spool files; symlinks are never followed.

    This intentionally only acknowledges a frame after the supplied central
    delivery callback returns.  It is suitable for the orchestrator restart
    sweeper as well as a supervisor that reaps MCP subprocesses.

    #1364: when ``deliver_batch`` is supplied, frames are delivered in
    bounded batches (one ingestion request per batch instead of one per
    event) and the orphan spool is acknowledged at the batch's final
    offset after the whole batch is accepted. ``deadline`` bounds the
    sweep's wall clock; hitting it stops with the partial progress kept
    (acknowledged offsets persist), which is normal for large backlogs.

    Without ``deliver_batch`` the frames go through ``deliver`` one at a
    time but are still acknowledged in ONE batch per spool (the offset of
    the last delivered frame) rather than per event (#1380): each
    acknowledge() writes the ack file atomically (temp file + fsync +
    rename) and fsyncs its directory, so per-event acks cost two fsyncs
    and a rename per frame. Delivery is at-least-once either way:
    undelivered frames are never acknowledged, so a crash between
    delivery and the batch ack merely redelivers them on the next sweep
    (consumers are already required to be idempotent).
    """
    root = Path(directory)
    if not root.exists():
        return 0
    if root.is_symlink() or not root.is_dir():
        raise SpoolError("trace spool directory is unsafe")
    count = 0
    for path in root.glob("*.spool"):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            spool = TraceSpool(
                root, name=path.name.removesuffix(".spool"), create=False
            )
        except (BlockingIOError, FileNotFoundError):
            continue
        try:
            if deliver_batch is not None:
                while True:
                    if deadline is not None and time.monotonic() >= deadline:
                        return count
                    batch = spool.pending_batch(
                        batch_limit,
                        max_payload_bytes=MAX_TRACE_INGEST_BODY_BYTES,
                    )
                    if not batch:
                        break
                    # The batch is acknowledged only after the whole batch was
                    # accepted; an exception leaves every frame un-acked.
                    deliver_batch([event for _, event in batch])
                    spool.acknowledge(batch[-1][0])
                    count += len(batch)
            else:
                delivered = 0
                last_offset: int | None = None
                try:
                    for offset, event in spool.pending():
                        deliver(event)
                        delivered += 1
                        last_offset = offset
                except SpoolCorruption:
                    # pending() already quarantined the corrupt spool
                    # (renamed it and left an empty replacement);
                    # acknowledging the delivered prefix would target the
                    # wrong file. The prefix did reach the store and is
                    # preserved in the quarantined file, so the drained
                    # count must still include it. Let the corruption reach
                    # the outer handler with no ack.
                    count += delivered
                    raise
                except Exception:
                    # Delivery failed mid-spool: acknowledge only the
                    # delivered prefix so successfully delivered frames are
                    # not replayed, then let the failure propagate.
                    if last_offset is not None:
                        spool.acknowledge(last_offset)
                        count += delivered
                    raise
                if last_offset is not None:
                    spool.acknowledge(last_offset)
                count += delivered
            spool.compact()
        except SpoolCorruption as exc:
            logger.warning("Quarantined corrupt trace spool %s: %s", path, exc)
            continue
        except Exception as exc:
            if exc.__class__.__name__ == "_TraceFlushDeadlineExceeded":
                # Hitting the flush deadline is the documented normal end of
                # a bounded sweep (partial progress is kept); do not report
                # it, with a traceback, as a delivery failure.
                logger.debug("Trace spool sweep reached its flush deadline at %s", path)
                continue
            # A delivery failure on one spool must not abort the sweep of
            # the remaining spools; the prefix was already acknowledged.
            logger.exception("Failed to drain trace spool %s", path)
            continue
        finally:
            spool.close()
    return count
