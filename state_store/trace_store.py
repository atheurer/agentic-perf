"""Durable, append-only SQLite storage for trace event envelopes."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from paths import TRACE_HISTORY_DB_PATH
from providers.tracing import (
    ActionDescriptor,
    ActionType,
    LifecycleDescriptor,
    LifecycleState,
    OperationOutcome,
    PayloadDescriptor,
    TraceEventV1,
)
from providers.tracing.query import (
    TraceQuery,
    TraceQueryCancelled,
    TraceQueryTooBroad,
    expand_causal_events,
)

from .trace_migrations import benchmark_validation_key, migrate

logger = logging.getLogger(__name__)


class TraceStoreError(RuntimeError):
    """Base class for trace persistence failures."""


class TraceStoreMigrationError(TraceStoreError):
    """The database could not be checked or migrated safely."""


class TraceStoreWriteError(TraceStoreError):
    """A trace write could not be committed."""


class TraceEventConflictError(TraceStoreError):
    """An event ID was reused with different immutable content."""


class TracePayloadConflictError(TraceStoreWriteError):
    """A payload digest was reused with incompatible safe metadata."""


class OperationConflictError(TraceStoreWriteError):
    """An idempotency key was reused for different immutable input."""


class OperationLeaseError(TraceStoreWriteError):
    """An operation write was attempted by a stale or unauthorized owner."""


class OperationTransitionError(TraceStoreWriteError):
    """An operation state transition is not legal."""


@dataclass(frozen=True)
class OperationRecord:
    operation_key: str
    request_hash: str
    state: str
    owner: str | None = None
    lease_expires_at: str | None = None
    fencing_generation: int = 0
    result_descriptor: dict[str, Any] | None = None
    external_ids: dict[str, Any] | None = None
    terminal_outcome: str | None = None


class TraceStore:
    """The authoritative SQLite store, with one connection per store instance."""

    DEFAULT_RETENTION_DAYS = 14
    MAX_CAUSAL_EVENTS = 50_000
    MAX_CAUSAL_SCOPES = 100
    MAX_QUERY_RAW_BYTES = 64 * 1024 * 1024
    MAX_QUERY_PROGRESS_STEPS = 10_000
    _QUERY_PROGRESS_HANDLER_INTERVAL = 1000
    _PAYLOAD_REFERENCE_SQL = (
        "SELECT 1 FROM trace_events "
        "INDEXED BY trace_events_ticket_input_blob_idx "
        "WHERE ticket_id = ? AND "
        "json_extract(event_json, '$.input.blob_ref') = ? "
        "UNION ALL "
        "SELECT 1 FROM trace_events "
        "INDEXED BY trace_events_ticket_output_blob_idx "
        "WHERE ticket_id = ? AND "
        "json_extract(event_json, '$.output.blob_ref') = ? LIMIT 1"
    )

    def __init__(
        self,
        db_path: Path,
        *,
        history_db_path: Path | None = None,
        busy_timeout_ms: int = 120_000,
        trace_retention_days: int | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.history_db_path = (
            Path(history_db_path)
            if history_db_path is not None
            else (
                TRACE_HISTORY_DB_PATH
                if self.db_path.name == "trace.db"
                else self.db_path.parent
                / f"{self.db_path.stem}-history{self.db_path.suffix}"
            )
        )
        # ASGI handlers may write concurrently while this store deliberately
        # shares one SQLite connection. Serialize transaction ownership.
        self._write_lock = threading.RLock()
        from providers.execution import AuditedFilesystem

        AuditedFilesystem.system(self.db_path.parent).mkdir(".", mode=0o777)
        if self.history_db_path.parent != self.db_path.parent:
            AuditedFilesystem.system(self.history_db_path.parent).mkdir(".", mode=0o777)
        # Serialize all transaction-bearing operations on the
        # shared connection.  Multiple callers (audit log,
        # store mutations, API handlers) access this store
        # concurrently; without the lock the manual BEGIN/COMMIT
        # calls collide.
        self._lock = threading.RLock()
        self._connection: sqlite3.Connection | None = None
        self._history_connection: sqlite3.Connection | None = None
        self._count_connection: sqlite3.Connection | None = None
        try:
            self._connection = self._init_db_connection(self.db_path, busy_timeout_ms)
            if self.history_db_path != self.db_path:
                self._history_connection = self._init_db_connection(
                    self.history_db_path, busy_timeout_ms
                )
                self._count_connection = sqlite3.connect(
                    ":memory:",
                    timeout=busy_timeout_ms / 1000,
                    isolation_level=None,
                    check_same_thread=False,
                )
                self._count_connection.execute(
                    f"PRAGMA busy_timeout = {busy_timeout_ms}"
                )
                self._count_connection.execute(
                    "ATTACH DATABASE ? AS trace_active", (str(self.db_path),)
                )
                self._count_connection.execute(
                    "ATTACH DATABASE ? AS trace_history",
                    (str(self.history_db_path),),
                )
                self._count_connection.execute("PRAGMA query_only = ON")
        except TraceStoreMigrationError:
            self.close()
            raise
        except (sqlite3.DatabaseError, OSError, RuntimeError) as exc:
            self.close()
            raise TraceStoreMigrationError(
                "could not initialize trace database"
            ) from exc

        self._retention_days = (
            trace_retention_days
            if trace_retention_days is not None
            else self.DEFAULT_RETENTION_DAYS
        )
        if self._retention_days > 0:
            # Run retention in a background thread so DELETE batches
            # don't block startup.

            def _deferred_prune() -> None:
                try:
                    self.prune_old_traces(self._retention_days)
                except Exception:
                    logger.warning(
                        "deferred trace retention pruning failed",
                        exc_info=True,
                    )

            threading.Thread(
                target=_deferred_prune, daemon=True, name="trace-retention"
            ).start()

    def _init_db_connection(
        self, db_path: Path, busy_timeout_ms: int
    ) -> sqlite3.Connection:
        conn = sqlite3.connect(
            db_path,
            timeout=busy_timeout_ms / 1000,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(f"PRAGMA busy_timeout = {busy_timeout_ms}")
        deadline = time.monotonic() + busy_timeout_ms / 1000
        self._startup_execute(conn, "PRAGMA journal_mode = WAL", deadline)
        conn.execute("PRAGMA wal_autocheckpoint = 100")
        try:
            row = conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
            if row and row[0]:
                logger.debug(
                    "startup WAL checkpoint was busy "
                    "(pages written=%s, checkpointed=%s)",
                    row[1],
                    row[2],
                )
        except Exception:
            pass  # Non-fatal — best-effort reclamation
        # integrity_check reads the entire database file. On large databases
        # over network storage this can take minutes, so leave it opt-in for
        # diagnostic runs.
        if os.environ.get("TRACE_INTEGRITY_CHECK") == "1":
            logger.info("Running trace database integrity check for %s...", db_path)
            check = self._startup_execute(
                conn, "PRAGMA integrity_check", deadline
            ).fetchone()[0]
            if check != "ok":
                conn.close()
                raise TraceStoreMigrationError(
                    f"trace database integrity check failed for {db_path}: {check}"
                )
            logger.info("Integrity check passed for %s", db_path)
        conn.execute("BEGIN IMMEDIATE")
        try:
            migrate(conn)
            conn.commit()
        except Exception:
            conn.rollback()
            conn.close()
            raise
        return conn

    def _startup_execute(
        self, connection: sqlite3.Connection, statement: str, deadline: float
    ) -> sqlite3.Cursor:
        """Run startup pragmas while other processes initialize the same DB."""
        while True:
            try:
                return connection.execute(statement)
            except sqlite3.OperationalError as exc:
                message = str(exc).lower()
                if "locked" not in message and "busy" not in message:
                    raise
                if time.monotonic() >= deadline:
                    raise
                time.sleep(min(0.025, max(0, deadline - time.monotonic())))
        while True:
            try:
                return self._connection.execute(statement)
            except sqlite3.OperationalError as exc:
                message = str(exc).lower()
                if "locked" not in message and "busy" not in message:
                    raise
                if time.monotonic() >= deadline:
                    raise
                time.sleep(min(0.025, max(0, deadline - time.monotonic())))

    def checkpoint(self) -> None:
        """Force a WAL checkpoint to reclaim disk and memory.

        Call periodically (e.g., every 5 minutes) to prevent the
        WAL file from growing unbounded.  TRUNCATE mode resets
        the WAL file to zero bytes after checkpointing.
        """
        with self._lock:
            conn = getattr(self, "_connection", None)
            if conn is not None:
                try:
                    row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                    # row = (busy_flag, pages_written, pages_checkpointed)
                    if row and row[0]:
                        logger.warning(
                            "Periodic WAL checkpoint was busy "
                            "(pages written=%s, checkpointed=%s)",
                            row[1],
                            row[2],
                        )
                except Exception:
                    logger.warning("WAL checkpoint failed", exc_info=True)

    _PRUNE_BATCH_SIZE = 1000

    def _prune_connection_is_open(self, connection: sqlite3.Connection) -> bool:
        """Return whether *connection* is still owned by this store.

        Accepts either the active or the history connection because both
        prune paths share this check and this helper's batch loop. The
        identity (``is``) comparison is deliberate: ``close()`` clears the
        store's connection attributes, so a captured connection that no
        longer matches is by definition closed or superseded. Do not
        tighten this to a single attribute — the history path relies on it.
        """
        return connection is self._connection or connection is self._history_connection

    def _prune_trace_events_batched(
        self, connection: sqlite3.Connection, cutoff_iso: str
    ) -> int:
        """Delete old trace_events in batches, releasing the lock between each."""
        total = 0
        while True:
            with self._lock:
                if not self._prune_connection_is_open(connection):
                    logger.info(
                        "Trace retention stopped because the trace store closed"
                    )
                    return total
                connection.execute("BEGIN IMMEDIATE")
                try:
                    cursor = connection.execute(
                        "DELETE FROM trace_events WHERE rowid IN "
                        "(SELECT rowid FROM trace_events "
                        "WHERE occurred_at < ? LIMIT ?)",
                        (cutoff_iso, self._PRUNE_BATCH_SIZE),
                    )
                    batch = cursor.rowcount
                    connection.commit()
                except Exception:
                    connection.rollback()
                    raise
            total += batch
            if batch < self._PRUNE_BATCH_SIZE:
                break
        return total

    def _prune_operation_history_batched(
        self, connection: sqlite3.Connection, cutoff_iso: str
    ) -> int:
        """Delete old terminal operation_history rows in batches."""
        with self._lock:
            if not self._prune_connection_is_open(connection):
                logger.info("Trace retention stopped because the trace store closed")
                return 0
            connection.execute(
                "CREATE INDEX IF NOT EXISTS "
                "operation_history_occurred_at_idx "
                "ON operation_history(occurred_at)"
            )
        total = 0
        while True:
            with self._lock:
                if not self._prune_connection_is_open(connection):
                    logger.info(
                        "Trace retention stopped because the trace store closed"
                    )
                    return total
                connection.execute("BEGIN IMMEDIATE")
                try:
                    cursor = connection.execute(
                        "DELETE FROM operation_history WHERE rowid IN "
                        "(SELECT operation_history.rowid "
                        "FROM operation_history "
                        "JOIN operations USING (operation_key) "
                        "WHERE operation_history.occurred_at < ? "
                        "AND operations.state = 'terminal' "
                        "LIMIT ?)",
                        (cutoff_iso, self._PRUNE_BATCH_SIZE),
                    )
                    batch = cursor.rowcount
                    connection.commit()
                except Exception:
                    connection.rollback()
                    raise
            total += batch
            if batch < self._PRUNE_BATCH_SIZE:
                break
        return total

    def prune_old_traces(self, retention_days: int | None = None) -> int:
        """Delete trace records older than *retention_days* and reclaim space.

        Returns the number of trace event rows deleted.  Freed pages
        are reused by SQLite for new inserts; no VACUUM is performed
        because it requires an exclusive lock that would block event
        loop trace writes and stall lease renewal.

        Deletes are performed in batches of ~1000 rows with the lock
        released between batches so that ``insert_event()`` calls on the
        event loop thread are not starved.

        Both the active trace DB and the history DB (if present) are
        pruned.
        """
        days = retention_days if retention_days is not None else self._retention_days
        if days <= 0:
            return 0

        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        cutoff_iso = cutoff.isoformat()

        total_deleted = 0

        with self._lock:
            if self._connection is None:
                logger.info("Trace retention skipped because the trace store is closed")
                return 0
            connection = self._connection
            history_conn = self._history_connection

        # --- prune active trace DB ---
        total_deleted += self._prune_trace_events_batched(connection, cutoff_iso)
        total_deleted += self._prune_operation_history_batched(connection, cutoff_iso)

        # --- prune history DB ---
        # Reads the captured local, not self._history_connection, so this is
        # safe outside the lock; close() clearing the attribute does not
        # affect the connection object we hold here (the identity check
        # inside the prune loop stops it if it is no longer owned).
        if history_conn is not None:
            total_deleted += self._prune_trace_events_batched(history_conn, cutoff_iso)

        if total_deleted > 0:
            logger.info(
                "Trace retention: pruned %d record(s) older than %d days",
                total_deleted,
                days,
            )
        else:
            logger.info(
                "Trace retention: no records older than %d days to prune",
                days,
            )

        # No VACUUM — SQLite reuses freed pages for new inserts, so
        # the steady-state DB size is bounded by the retention window.
        # VACUUM rebuilds the entire file and requires an exclusive
        # lock that blocks ALL writers (even on separate connections
        # in WAL mode).  Since trace writes happen on the asyncio
        # event loop thread, a blocked write stalls lease renewal
        # and crashes the pod.

        return total_deleted

    def close(self) -> None:
        """Close the connections; safe to call after a failed initialization."""
        with self._lock:
            count_connection = getattr(self, "_count_connection", None)
            if count_connection is not None:
                count_connection.close()
                self._count_connection = None
            connection = getattr(self, "_connection", None)
            if connection is not None:
                connection.close()
                self._connection = None
            history_connection = getattr(self, "_history_connection", None)
            if history_connection is not None:
                history_connection.close()
                self._history_connection = None

    def _open_connection(self) -> sqlite3.Connection:
        if self._connection is None:
            raise TraceStoreWriteError("trace store is closed")
        return self._connection

    def _open_history_connection(self) -> sqlite3.Connection | None:
        return self._history_connection

    def _rollback_if_open(self) -> None:
        """Leave no transaction open when a pre-commit policy check raises."""
        connection = getattr(self, "_connection", None)
        if connection is not None and connection.in_transaction:
            connection.rollback()
        history_connection = getattr(self, "_history_connection", None)
        if history_connection is not None and history_connection.in_transaction:
            history_connection.rollback()

    def __enter__(self) -> TraceStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @staticmethod
    def _content(event: TraceEventV1) -> tuple[str, str]:
        data = event.model_dump(mode="json")
        data.update({"recorded_at": None, "global_seq": None, "ticket_seq": None})
        encoded = json.dumps(data, sort_keys=True, separators=(",", ":"))
        return encoded, hashlib.sha256(encoded.encode()).hexdigest()

    @staticmethod
    def _event_from_row(row: sqlite3.Row) -> TraceEventV1:
        return TraceEventV1.model_validate_json(row["event_json"])

    def insert_event(self, event: TraceEventV1) -> TraceEventV1:
        """Append an event, or return its original record for an exact replay."""
        return self.insert_event_result(event)[0]

    def insert_event_result(self, event: TraceEventV1) -> tuple[TraceEventV1, bool]:
        """Atomically insert or return ``(event, duplicate)`` for a replay."""
        with self._lock:
            return self._insert_event_locked(event)

    def _insert_event_locked(
        self,
        event: TraceEventV1,
    ) -> tuple[TraceEventV1, bool]:
        try:
            with self._write_lock:
                connection = self._open_connection()
                connection.execute("BEGIN IMMEDIATE")
                stored, duplicate = self._insert_event_in_transaction(connection, event)
                if duplicate:
                    connection.rollback()
                    return stored, True
                connection.commit()
                return stored, False
        except TraceEventConflictError:
            # Rollback before re-raising — the BEGIN IMMEDIATE
            # opened a transaction that must be closed.
            connection = getattr(self, "_connection", None)
            if connection is not None and connection.in_transaction:
                connection.rollback()
            raise
        except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
            connection = getattr(self, "_connection", None)
            with self._write_lock:
                if connection is not None and connection.in_transaction:
                    connection.rollback()
            raise TraceStoreWriteError("could not write trace event") from exc

    def _insert_event_in_transaction(
        self, connection: sqlite3.Connection, event: TraceEventV1
    ) -> tuple[TraceEventV1, bool]:
        """Insert an event in the caller's immediate transaction."""
        _, content_hash = self._content(event)
        existing = connection.execute(
            "SELECT content_hash, event_json FROM trace_events WHERE event_id = ?",
            (str(event.event_id),),
        ).fetchone()
        if existing:
            if existing["content_hash"] != content_hash:
                raise TraceEventConflictError(
                    f"event {event.event_id} already exists with different content"
                )
            return TraceEventV1.model_validate_json(existing["event_json"]), True
        history_conn = self._open_history_connection()
        if history_conn is not None:
            history_existing = history_conn.execute(
                "SELECT content_hash, event_json FROM trace_events WHERE event_id = ?",
                (str(event.event_id),),
            ).fetchone()
            if history_existing:
                if history_existing["content_hash"] != content_hash:
                    raise TraceEventConflictError(
                        f"event {event.event_id} already exists with different content"
                    )
                return TraceEventV1.model_validate_json(
                    history_existing["event_json"]
                ), True
        active_global_seq = connection.execute(
            "SELECT COALESCE(MAX(global_seq), 0) FROM trace_events"
        ).fetchone()[0]
        history_global_seq = 0
        if history_conn is not None:
            history_global_seq = history_conn.execute(
                "SELECT COALESCE(MAX(global_seq), 0) FROM trace_events"
            ).fetchone()[0]
        global_seq = max(active_global_seq, history_global_seq) + 1
        active_ticket_seq = connection.execute(
            "SELECT COALESCE(MAX(ticket_seq), 0) + 1 FROM trace_events "
            "WHERE ticket_id = ?",
            (event.ticket_id,),
        ).fetchone()[0]
        history_ticket_seq = 1
        if history_conn is not None:
            history_ticket_seq = history_conn.execute(
                "SELECT COALESCE(MAX(ticket_seq), 0) + 1 FROM trace_events "
                "WHERE ticket_id = ?",
                (event.ticket_id,),
            ).fetchone()[0]
        ticket_seq = max(active_ticket_seq, history_ticket_seq)
        stored = event.model_copy(
            update={
                "global_seq": global_seq,
                "ticket_seq": ticket_seq,
                "recorded_at": datetime.now(timezone.utc),
            }
        )
        event_json = stored.model_dump_json()
        connection.execute(
            "INSERT INTO trace_events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                str(stored.event_id),
                content_hash,
                global_seq,
                stored.ticket_id,
                ticket_seq,
                stored.trace_id,
                str(stored.invocation_id) if stored.invocation_id else None,
                stored.action_id,
                stored.parent_action_id,
                stored.action.type.value,
                stored.lifecycle.state.value,
                stored.outcome.value if stored.outcome else None,
                stored.producer.component,
                stored.occurred_at.isoformat(),
                event_json,
            ),
        )
        return stored, False

    def count_events(self, ticket_id: str) -> int:
        """Return the number of trace events for a ticket.

        Cheaper than list_events — no Pydantic validation.
        """
        with self._lock:
            try:
                active_conn = self._open_connection()
                history_conn = self._open_history_connection()
                if history_conn is None:
                    return active_conn.execute(
                        "SELECT COUNT(DISTINCT event_id) FROM trace_events "
                        "WHERE ticket_id = ?",
                        (ticket_id,),
                    ).fetchone()[0]
                count_conn = self._count_connection
                if count_conn is None:
                    return active_conn.execute(
                        "SELECT COUNT(DISTINCT event_id) FROM trace_events "
                        "WHERE ticket_id = ?",
                        (ticket_id,),
                    ).fetchone()[0]
                return count_conn.execute(
                    "SELECT COUNT(*) FROM ("
                    "SELECT event_id FROM trace_active.trace_events "
                    "WHERE ticket_id = ? "
                    "UNION "
                    "SELECT event_id FROM trace_history.trace_events "
                    "WHERE ticket_id = ?"
                    ")",
                    (ticket_id, ticket_id),
                ).fetchone()[0]
            except (sqlite3.Error, OSError):
                return 0

    def latest_event_time(
        self,
        ticket_id: str,
        *,
        exclude_state_targets: tuple[str, ...] = (),
        exclude_event_phases: tuple[str, ...] = (),
        scan_limit: int = 500,
    ) -> float | None:
        """Return the wall-clock time of the most recent trace event.

        Queries the shared SQLite DB directly, so events written
        by MCP child processes are visible to the parent.
        Returns a Unix timestamp, or None if no events exist.

        ``exclude_state_targets`` skips store-side ``state``
        mutations with those targets.  Claim renewal writes one
        every lease interval regardless of agent progress, so a
        staleness check must not treat it as activity.

        ``exclude_event_phases`` skips events whose action phase
        matches (legacy events like ``llm_request`` are stored with
        action type ``state`` and the legacy event type as the
        phase).  ``llm_request`` is emitted immediately BEFORE the
        LLM await — counting it as activity resets the staleness
        clock with the very event that precedes a freeze (#1341).
        """
        with self._lock:
            try:
                rows = (
                    self._open_connection()
                    .execute(
                        "SELECT occurred_at, action_type, event_json "
                        "FROM trace_events WHERE ticket_id = ? "
                        "ORDER BY occurred_at DESC LIMIT ?",
                        (ticket_id, scan_limit),
                    )
                    .fetchall()
                )
            except Exception:
                return None

        for occurred_at, action_type, event_json in rows:
            if (exclude_state_targets or exclude_event_phases) and action_type == (
                "state"
            ):
                try:
                    action = (json.loads(event_json) or {}).get("action") or {}
                except (TypeError, ValueError):
                    action = {}
                if action.get("target") in exclude_state_targets:
                    continue
                if action.get("phase") in exclude_event_phases:
                    continue
            if not occurred_at:
                continue
            try:
                dt = datetime.fromisoformat(occurred_at)
            except ValueError:
                continue
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        return None

    def latest_ticket_seq(self, ticket_id: str) -> int:
        """Return the highest ticket_seq for a ticket.

        Uses a SQL MAX query — cheaper than loading all events.
        """
        with self._lock:
            try:
                row = (
                    self._open_connection()
                    .execute(
                        "SELECT COALESCE(MAX(ticket_seq), 0) FROM trace_events WHERE ticket_id = ?",
                        (ticket_id,),
                    )
                    .fetchone()
                )
                active_max = row[0] if row else 0
                history_conn = self._open_history_connection()
                hist_max = 0
                if history_conn is not None:
                    hist_row = history_conn.execute(
                        "SELECT COALESCE(MAX(ticket_seq), 0) FROM trace_events WHERE ticket_id = ?",
                        (ticket_id,),
                    ).fetchone()
                    hist_max = hist_row[0] if hist_row else 0
                return max(active_max, hist_max)
            except (sqlite3.Error, OSError):
                return 0

    def list_events(
        self,
        ticket_id: str | None = None,
        *,
        ticket_ids: Collection[str] | None = None,
        action_type: str | None = None,
        legacy_event_type: str | None = None,
    ) -> list[TraceEventV1]:
        """Return immutable events in their authoritative insertion order."""
        with self._lock:
            try:
                predicates: list[str] = []
                values: list[str] = []
                if ticket_id is not None:
                    predicates.append("ticket_id = ?")
                    values.append(ticket_id)
                if ticket_ids is not None:
                    if not ticket_ids:
                        return []
                    placeholders = ", ".join("?" for _ in ticket_ids)
                    predicates.append(f"ticket_id IN ({placeholders})")
                    values.extend(ticket_ids)
                if action_type is not None:
                    predicates.append("action_type = ?")
                    values.append(action_type)
                if legacy_event_type is not None:
                    predicates.append(
                        "json_extract(event_json, "
                        "'$.attributes.legacy_event.event_type') = ?"
                    )
                    values.append(legacy_event_type)
                where_clause = ""
                if predicates:
                    where_clause = " WHERE " + " AND ".join(predicates)

                query = f"SELECT global_seq, event_json FROM trace_events{where_clause} ORDER BY global_seq"
                raw_rows: list[tuple[int, str]] = [
                    (row["global_seq"], row["event_json"])
                    for row in self._open_connection().execute(query, tuple(values))
                ]

                # Check history connection if configured
                history_conn = self._open_history_connection()
                if history_conn is not None:
                    hist_rows: list[tuple[int, str]] = []
                    if ticket_id is not None:
                        # Always check history — a migrated ticket may
                        # have events in both active and history DBs.
                        hist_rows = [
                            (row["global_seq"], row["event_json"])
                            for row in history_conn.execute(query, tuple(values))
                        ]
                    elif ticket_ids is not None:
                        # Find which tickets had rows in active DB
                        found_tickets = {
                            json.loads(r[1]).get("ticket_id") for r in raw_rows
                        }
                        missing_ticket_ids = [
                            tid for tid in ticket_ids if tid not in found_tickets
                        ]
                        if missing_ticket_ids:
                            placeholders = ", ".join("?" for _ in missing_ticket_ids)
                            # Reconstruct predicates for missing tickets
                            h_preds: list[str] = []
                            h_vals: list[str] = []
                            h_preds.append(f"ticket_id IN ({placeholders})")
                            h_vals.extend(missing_ticket_ids)
                            if action_type is not None:
                                h_preds.append("action_type = ?")
                                h_vals.append(action_type)
                            if legacy_event_type is not None:
                                h_preds.append(
                                    "json_extract(event_json, "
                                    "'$.attributes.legacy_event.event_type') = ?"
                                )
                                h_vals.append(legacy_event_type)
                            h_query = f"SELECT global_seq, event_json FROM trace_events WHERE {' AND '.join(h_preds)} ORDER BY global_seq"
                            hist_rows = [
                                (row["global_seq"], row["event_json"])
                                for row in history_conn.execute(h_query, tuple(h_vals))
                            ]
                    if hist_rows:
                        raw_rows.extend(hist_rows)
                        raw_rows.sort(key=lambda item: item[0])

                events: list[TraceEventV1] = []
                seen_event_ids: set[str] = set()
                for _, event_json in raw_rows:
                    event = TraceEventV1.model_validate_json(event_json)
                    event_id = str(event.event_id)
                    if event_id in seen_event_ids:
                        continue
                    seen_event_ids.add(event_id)
                    events.append(event)
                return events
            except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
                raise TraceStoreWriteError("could not read trace events") from exc

    def query_events(
        self,
        query: TraceQuery,
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> list[TraceEventV1]:
        """Query trace events with indexed predicates and a bounded causal scope."""
        events, _ = self._query_events(query, cancelled=cancelled)
        return events

    def query_events_with_diagnostics(
        self,
        query: TraceQuery,
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> tuple[list[TraceEventV1], list[TraceEventV1] | None]:
        """Return paged events plus the complete bounded causal diagnostic scope."""
        return self._query_events(query, cancelled=cancelled, include_scope=True)

    def payload_is_referenced(
        self,
        ticket_id: str,
        blob_ref: str,
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> bool:
        """Check a payload reference without materializing ticket event history."""

        def interrupted() -> int:
            return int(cancelled is not None and cancelled())

        def check_cancelled() -> None:
            if cancelled is not None and cancelled():
                raise TraceQueryCancelled("trace query cancelled")

        lock_held = False
        try:
            while not self._lock.acquire(timeout=0.1):
                check_cancelled()
            lock_held = True
            try:
                connections = [self._open_connection()]
                history_connection = self._open_history_connection()
                if history_connection is not None:
                    connections.append(history_connection)
                for connection in connections:
                    connection.set_progress_handler(interrupted, 1000)
                    try:
                        check_cancelled()
                        if (
                            connection.execute(
                                self._PAYLOAD_REFERENCE_SQL,
                                (ticket_id, blob_ref, ticket_id, blob_ref),
                            ).fetchone()
                            is not None
                        ):
                            return True
                        check_cancelled()
                    finally:
                        connection.set_progress_handler(None, 0)
                return False
            except TraceQueryCancelled:
                raise
            except sqlite3.OperationalError as exc:
                if cancelled is not None and cancelled():
                    raise TraceQueryCancelled("trace query cancelled") from exc
                raise
            except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
                raise TraceStoreWriteError(
                    "could not verify payload reference"
                ) from exc
        finally:
            if lock_held:
                self._lock.release()

    def _query_events(
        self,
        query: TraceQuery,
        *,
        cancelled: Callable[[], bool] | None = None,
        include_scope: bool = False,
    ) -> tuple[list[TraceEventV1], list[TraceEventV1] | None]:
        predicates, values = self._query_predicates(query)
        direct_limit = self.MAX_CAUSAL_EVENTS + 1 if query.causal else query.limit
        remaining_bytes = self.MAX_QUERY_RAW_BYTES
        remaining_steps = self.MAX_QUERY_PROGRESS_STEPS
        direct, direct_bytes, direct_steps = self._query_rows(
            predicates,
            values,
            direct_limit,
            cancelled=cancelled,
            byte_limit=remaining_bytes,
            scan_step_limit=remaining_steps,
        )
        remaining_bytes -= direct_bytes
        remaining_steps -= direct_steps
        if not query.causal or not direct:
            return direct[: query.limit], None
        if len(direct) > self.MAX_CAUSAL_EVENTS:
            raise TraceQueryTooBroad(
                "trace query is too broad; narrow it with ticket, trace, "
                "action, or time filters"
            )

        scopes = {(event.ticket_id, event.trace_id) for event in direct}
        if len(scopes) > self.MAX_CAUSAL_SCOPES:
            raise TraceQueryTooBroad(
                "trace query is too broad; causal expansion spans "
                f"{len(scopes)} ticket/trace scopes"
            )
        scoped: list[TraceEventV1] = []
        for ticket_id, trace_id in scopes:
            remaining = self.MAX_CAUSAL_EVENTS + 1 - len(scoped)
            if remaining <= 0:
                raise TraceQueryTooBroad(
                    "trace query is too broad; narrow it with ticket, trace, "
                    "action, or time filters"
                )
            scoped_rows, scoped_bytes, scoped_steps = self._query_rows(
                [
                    "ticket_id = ?",
                    "trace_id = ?",
                ],
                [ticket_id, trace_id],
                remaining,
                cancelled=cancelled,
                byte_limit=remaining_bytes,
                scan_step_limit=remaining_steps,
            )
            scoped.extend(scoped_rows)
            remaining_bytes -= scoped_bytes
            remaining_steps -= scoped_steps
            if len(scoped) > self.MAX_CAUSAL_EVENTS:
                raise TraceQueryTooBroad(
                    "trace query is too broad; causal expansion exceeded "
                    f"{self.MAX_CAUSAL_EVENTS} events"
                )
        expanded = expand_causal_events(
            direct,
            scoped,
            limit=self.MAX_CAUSAL_EVENTS + 1,
            cancelled=cancelled,
        )
        if len(expanded) > self.MAX_CAUSAL_EVENTS:
            raise TraceQueryTooBroad(
                "trace query is too broad; causal expansion exceeded "
                f"{self.MAX_CAUSAL_EVENTS} events"
            )
        if query.cursor:
            expanded_page = [
                event for event in expanded if (event.global_seq or 0) > query.cursor
            ]
        else:
            expanded_page = expanded
        return (
            expanded_page[: query.limit],
            expanded if include_scope else None,
        )

    @staticmethod
    def _query_predicates(query: TraceQuery) -> tuple[list[str], list[object]]:
        predicates: list[str] = []
        values: list[object] = []
        columns = (
            ("ticket_id", query.ticket_id),
            ("trace_id", query.trace_id),
            ("invocation_id", query.invocation_id),
            ("action_id", query.action_id),
            ("parent_action_id", query.parent_action_id),
            ("action_type", query.action_type),
            ("lifecycle_state", query.lifecycle_state),
            ("outcome", query.outcome),
            ("producer_component", query.producer_component),
        )
        for column, value in columns:
            if value is not None:
                predicates.append(f"{column} = ?")
                values.append(value)
        json_fields = (
            ("$.lifecycle.retry_kind", query.retry_kind),
            ("$.idempotency.outcome", query.idempotency_outcome),
        )
        for path, value in json_fields:
            if value is not None:
                predicates.append(f"json_extract(event_json, '{path}') = ?")
                values.append(value)
        if query.since is not None:
            predicates.append("occurred_at >= ?")
            values.append(query.since.isoformat())
        if query.until is not None:
            predicates.append("occurred_at <= ?")
            values.append(query.until.isoformat())
        if query.cursor and not query.causal:
            predicates.append("global_seq > ?")
            values.append(query.cursor)
        return predicates, values

    def _query_rows(
        self,
        predicates: list[str],
        values: list[object],
        limit: int,
        *,
        cancelled: Callable[[], bool] | None = None,
        byte_limit: int = MAX_QUERY_RAW_BYTES,
        scan_step_limit: int = MAX_QUERY_PROGRESS_STEPS,
    ) -> tuple[list[TraceEventV1], int, int]:
        where_clause = f" WHERE {' AND '.join(predicates)}" if predicates else ""
        size_sql = (
            "SELECT global_seq, length(CAST(event_json AS BLOB)) AS event_bytes "
            "FROM trace_events"
            f"{where_clause} ORDER BY global_seq LIMIT ?"
        )
        row_sql = "SELECT event_json FROM trace_events WHERE global_seq = ?"

        progress_steps = 0
        budget_exhausted = False

        def interrupted() -> int:
            nonlocal budget_exhausted, progress_steps
            if cancelled is not None and cancelled():
                return 1
            progress_steps += 1
            if progress_steps > scan_step_limit:
                budget_exhausted = True
                return 1
            return 0

        def check_cancelled() -> None:
            if cancelled is not None and cancelled():
                raise TraceQueryCancelled("trace query cancelled")

        lock_held = False
        try:
            while not self._lock.acquire(timeout=0.1):
                check_cancelled()
            lock_held = True
            try:
                connections = [self._open_connection()]
                history_connection = self._open_history_connection()
                if history_connection is not None:
                    connections.append(history_connection)
                sized_rows: list[tuple[int, sqlite3.Connection, int]] = []
                raw_bytes = 0
                for connection in connections:
                    connection.set_progress_handler(
                        interrupted, self._QUERY_PROGRESS_HANDLER_INTERVAL
                    )
                    try:
                        check_cancelled()
                        cursor = connection.execute(size_sql, (*values, limit))
                        check_cancelled()
                        for row in cursor:
                            check_cancelled()
                            event_bytes = row["event_bytes"]
                            if (
                                isinstance(event_bytes, bool)
                                or not isinstance(event_bytes, int)
                                or event_bytes < 0
                            ):
                                raise TraceStoreWriteError(
                                    "trace row has invalid serialized size"
                                )
                            raw_bytes += event_bytes
                            if raw_bytes > byte_limit:
                                raise TraceQueryTooBroad(
                                    "trace query is too broad; serialized events "
                                    f"exceed the {byte_limit}-byte query budget"
                                )
                            sized_rows.append(
                                (row["global_seq"], connection, event_bytes)
                            )
                        check_cancelled()
                    finally:
                        connection.set_progress_handler(None, 0)
                rows: list[tuple[int, str]] = []
                for global_seq, connection, _event_bytes in sized_rows:
                    check_cancelled()
                    row = connection.execute(row_sql, (global_seq,)).fetchone()
                    if row is None:
                        raise TraceStoreWriteError(
                            "trace row changed while query was running"
                        )
                    rows.append((global_seq, row["event_json"]))
                    check_cancelled()
            except TraceQueryCancelled:
                raise
            except TraceQueryTooBroad:
                raise
            except sqlite3.OperationalError as exc:
                if budget_exhausted:
                    raise TraceQueryTooBroad(
                        "trace query is too broad; database execution budget exhausted"
                    ) from exc
                if cancelled is not None and cancelled():
                    raise TraceQueryCancelled("trace query cancelled") from exc
                raise
            except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
                raise TraceStoreWriteError("could not query trace events") from exc
        finally:
            if lock_held:
                self._lock.release()

        rows.sort(key=lambda item: item[0])
        events: list[TraceEventV1] = []
        seen_event_ids: set[str] = set()
        try:
            for _, event_json in rows:
                if cancelled is not None and cancelled():
                    raise TraceQueryCancelled("trace query cancelled")
                event = TraceEventV1.model_validate_json(event_json)
                event_id = str(event.event_id)
                if event_id in seen_event_ids:
                    continue
                seen_event_ids.add(event_id)
                events.append(event)
        except TraceQueryCancelled:
            raise
        except (TypeError, ValueError) as exc:
            raise TraceStoreWriteError("could not query trace events") from exc
        return events[:limit], raw_bytes, progress_steps

    def migrate_ticket_traces(self, ticket_id: str) -> int:
        """Migrate all trace events for ticket_id from active store to history store.

        Returns the number of events moved. If no events exist in active store,
        returns 0.
        """
        history_conn = self._open_history_connection()
        if history_conn is None:
            return 0
        with self._lock:
            with self._write_lock:
                active_conn = self._open_connection()
                cursor = active_conn.execute(
                    "SELECT event_id, content_hash, global_seq, ticket_id, ticket_seq, "
                    "trace_id, invocation_id, action_id, parent_action_id, action_type, "
                    "lifecycle_state, outcome, producer_component, occurred_at, event_json "
                    "FROM trace_events WHERE ticket_id = ?",
                    (ticket_id,),
                )
                rows = cursor.fetchall()
                if not rows:
                    return 0

                history_conn.execute("BEGIN IMMEDIATE")
                active_conn.execute("BEGIN IMMEDIATE")
                try:
                    history_conn.executemany(
                        "INSERT OR IGNORE INTO trace_events ("
                        "event_id, content_hash, global_seq, ticket_id, ticket_seq, "
                        "trace_id, invocation_id, action_id, parent_action_id, action_type, "
                        "lifecycle_state, outcome, producer_component, occurred_at, event_json"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        [tuple(r) for r in rows],
                    )
                    active_conn.execute(
                        "DELETE FROM trace_events WHERE ticket_id = ?",
                        (ticket_id,),
                    )
                    history_conn.commit()
                    active_conn.commit()
                except Exception:
                    history_conn.rollback()
                    active_conn.rollback()
                    raise
                return len(rows)

    def put_payload_descriptor(self, descriptor: PayloadDescriptor) -> None:
        """Persist safe payload metadata only; payload bytes are never stored in SQLite."""
        if not descriptor.digest:
            raise TraceStoreWriteError("payload descriptor requires a digest")
        with self._lock:
            self._put_payload_locked(descriptor)

    def _put_payload_locked(self, descriptor: PayloadDescriptor) -> None:
        try:
            connection = self._open_connection()
            connection.execute("BEGIN IMMEDIATE")
            encoded = descriptor.model_dump_json()
            existing = connection.execute(
                "SELECT descriptor_json FROM trace_payloads WHERE digest = ?",
                (descriptor.digest,),
            ).fetchone()
            if existing is not None:
                connection.rollback()
                if existing["descriptor_json"] != encoded:
                    raise TracePayloadConflictError(
                        f"payload {descriptor.digest} already has different metadata"
                    )
                return
            connection.execute(
                "INSERT INTO trace_payloads(digest, descriptor_json) VALUES (?, ?)",
                (descriptor.digest, encoded),
            )
            connection.commit()
        except TracePayloadConflictError:
            connection = getattr(self, "_connection", None)
            if connection is not None and connection.in_transaction:
                connection.rollback()
            raise
        except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
            connection = getattr(self, "_connection", None)
            if connection is not None and connection.in_transaction:
                connection.rollback()
            raise TraceStoreWriteError("could not write payload metadata") from exc

    def get_payload_descriptor(self, digest: str) -> PayloadDescriptor | None:
        """Return a safe descriptor; this API intentionally cannot retrieve blobs."""
        with self._lock:
            try:
                row = (
                    self._open_connection()
                    .execute(
                        "SELECT descriptor_json FROM trace_payloads WHERE digest = ?",
                        (digest,),
                    )
                    .fetchone()
                )
                return (
                    PayloadDescriptor.model_validate_json(row["descriptor_json"])
                    if row is not None
                    else None
                )
            except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
                raise TraceStoreWriteError("could not read payload metadata") from exc

    def create_operation(self, operation: OperationRecord) -> OperationRecord:
        """Persist an operation record; operation lifecycle policy lives elsewhere."""
        return self._write_operation(operation, insert=True)

    def update_operation(self, operation: OperationRecord) -> OperationRecord:
        """Replace stored operation fields without applying state-machine semantics."""
        return self._write_operation(operation, insert=False)

    def _write_operation(
        self, operation: OperationRecord, *, insert: bool
    ) -> OperationRecord:
        with self._lock:
            return self._write_operation_locked(operation, insert=insert)

    def _write_operation_locked(
        self,
        operation: OperationRecord,
        *,
        insert: bool,
    ) -> OperationRecord:
        try:
            connection = self._open_connection()
            statement = (
                "INSERT INTO operations(operation_key,request_hash,state,owner,lease_expires_at,fencing_generation,result_descriptor,external_ids,terminal_outcome) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
                if insert
                else "UPDATE operations SET request_hash=?, state=?, owner=?, "
                "lease_expires_at=?, fencing_generation=?, result_descriptor=?, "
                "external_ids=?, terminal_outcome=? WHERE operation_key=?"
            )
            values = (
                operation.operation_key,
                operation.request_hash,
                operation.state,
                operation.owner,
                operation.lease_expires_at,
                operation.fencing_generation,
                json.dumps(operation.result_descriptor)
                if operation.result_descriptor is not None
                else None,
                json.dumps(operation.external_ids)
                if operation.external_ids is not None
                else None,
                operation.terminal_outcome,
            )
            if not insert:
                values = values[1:] + values[:1]
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(statement, values)
            if not insert and cursor.rowcount != 1:
                connection.rollback()
                raise TraceStoreWriteError(
                    f"operation {operation.operation_key} was not found"
                )
            connection.commit()
            return operation
        except (
            TraceStoreWriteError,
            sqlite3.Error,
            OSError,
            TypeError,
            ValueError,
        ) as exc:
            connection = getattr(self, "_connection", None)
            if connection is not None and connection.in_transaction:
                connection.rollback()
            if isinstance(exc, TraceStoreWriteError):
                raise
            raise TraceStoreWriteError("could not write operation") from exc

    def get_operation(self, operation_key: str) -> OperationRecord | None:
        with self._lock:
            try:
                row = (
                    self._open_connection()
                    .execute(
                        "SELECT * FROM operations WHERE operation_key = ?",
                        (operation_key,),
                    )
                    .fetchone()
                )
                if row is None:
                    return None
                values = dict(row)
                values["result_descriptor"] = (
                    json.loads(values["result_descriptor"])
                    if values["result_descriptor"] is not None
                    else None
                )
                values["external_ids"] = (
                    json.loads(values["external_ids"])
                    if values["external_ids"] is not None
                    else None
                )
                return OperationRecord(**values)
            except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
                raise TraceStoreWriteError("could not read operation") from exc

    @staticmethod
    def _lease_time(value: datetime | None = None) -> str:
        """Use one UTC policy for every lease comparison and persisted expiry."""
        value = value or datetime.now(timezone.utc)
        if value.tzinfo is None or value.utcoffset() != timezone.utc.utcoffset(value):
            raise OperationTransitionError("lease times must be timezone-aware UTC")
        return value.isoformat()

    @staticmethod
    def _bounded_descriptor(value: dict[str, Any] | None) -> dict[str, Any] | None:
        if value is None:
            return None
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":"))
        if len(encoded.encode()) > 4096:
            raise OperationTransitionError("terminal descriptor exceeds 4096 bytes")
        return json.loads(encoded)

    @staticmethod
    def _from_operation_row(row: sqlite3.Row) -> OperationRecord:
        values = dict(row)
        for key in ("result_descriptor", "external_ids"):
            if values[key] is not None:
                values[key] = json.loads(values[key])
        return OperationRecord(**values)

    def _history(
        self, connection: sqlite3.Connection, operation: OperationRecord, reason: str
    ) -> None:
        connection.execute(
            "INSERT INTO operation_history(operation_key,state,owner,fencing_generation,reason,occurred_at,terminal_outcome) "
            "VALUES (?, ?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), ?)",
            (
                operation.operation_key,
                operation.state,
                operation.owner,
                operation.fencing_generation,
                reason,
                operation.terminal_outcome,
            ),
        )

    def _audit(
        self,
        connection: sqlite3.Connection,
        operation: OperationRecord,
        reason: str,
        **attributes: str,
    ) -> None:
        """Append operation history and its canonical trace envelope atomically."""
        self._history(connection, operation, reason)
        rejected = reason.startswith("rejected:")
        terminal = operation.state == "terminal"
        state = (
            LifecycleState.REJECTED
            if rejected
            else {
                "success": LifecycleState.COMPLETED,
                "failure": LifecycleState.FAILED,
                "cancelled": LifecycleState.CANCELLED,
                "rejected": LifecycleState.REJECTED,
                "indeterminate": LifecycleState.INDETERMINATE,
            }.get(operation.terminal_outcome or "success", LifecycleState.INDETERMINATE)
            if terminal
            else LifecycleState(operation.state)
        )
        event = TraceEventV1(
            ticket_id=operation.operation_key,
            action=ActionDescriptor(
                type=ActionType.OPERATION, target=operation.operation_key
            ),
            lifecycle=LifecycleDescriptor(state=state),
            idempotency={
                "key": operation.operation_key,
                "request_hash": operation.request_hash,
                "fencing_token": operation.fencing_generation,
                "outcome": "rejected" if rejected else "claimed",
            },
            outcome=(
                OperationOutcome.REJECTED
                if rejected
                else OperationOutcome(operation.terminal_outcome or "success")
                if terminal
                else None
            ),
            duration_ms=0 if rejected or terminal else None,
            attributes={
                **attributes,
                "operation_owner": operation.owner,
                "operation_state": operation.state,
                "reason": reason,
            },
        )
        self._insert_event_in_transaction(connection, event)

    def operation_history(self, operation_key: str) -> list[dict[str, Any]]:
        with self._lock:
            try:
                return [
                    dict(row)
                    for row in self._open_connection().execute(
                        "SELECT state, owner, fencing_generation, reason, occurred_at, terminal_outcome "
                        "FROM operation_history WHERE operation_key=? ORDER BY history_id",
                        (operation_key,),
                    )
                ]
            except sqlite3.Error as exc:
                raise TraceStoreWriteError("could not read operation history") from exc

    def register_or_get(
        self, operation: OperationRecord
    ) -> tuple[OperationRecord, bool]:
        """Atomically register immutable input, returning ``(record, existed)``."""
        if not operation.operation_key or not operation.request_hash:
            raise OperationTransitionError(
                "operation key and request hash are required"
            )
        with self._lock:
            return self._register_or_get_locked(operation)

    def _register_or_get_locked(
        self,
        operation: OperationRecord,
    ) -> tuple[OperationRecord, bool]:
        try:
            connection = self._open_connection()
            connection.execute("BEGIN IMMEDIATE")
            found = self._find_operation_tx(
                connection, operation.operation_key, operation.request_hash
            )
            if found is not None:
                connection.rollback()
                return found, True
            registered = OperationRecord(
                operation.operation_key, operation.request_hash, "registered"
            )
            self._insert_registered_tx(connection, registered)
            connection.commit()
            return registered, False
        except (OperationConflictError, OperationTransitionError):
            raise
        except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
            if self._connection is not None and self._connection.in_transaction:
                self._connection.rollback()
            raise TraceStoreWriteError("could not register operation") from exc

    def _find_operation_tx(
        self, connection: sqlite3.Connection, operation_key: str, request_hash: str
    ) -> OperationRecord | None:
        row = connection.execute(
            "SELECT * FROM operations WHERE operation_key=?",
            (operation_key,),
        ).fetchone()
        if row is not None:
            found = self._from_operation_row(row)
            if found.request_hash != request_hash:
                self._audit(connection, found, "rejected:request_hash_conflict")
                connection.commit()
                raise OperationConflictError(
                    "operation key is already bound to different input"
                )
            return found
        return None

    def _insert_registered_tx(
        self, connection: sqlite3.Connection, registered: OperationRecord
    ) -> None:
        connection.execute(
            "INSERT INTO operations(operation_key,request_hash,state) VALUES (?, ?, ?)",
            (registered.operation_key, registered.request_hash, registered.state),
        )
        self._audit(connection, registered, "registered")

    def acquire_operation(
        self, operation_key: str, request_hash: str, owner: str, ttl_seconds: float
    ) -> OperationRecord:
        """Claim and return a record; use ``acquire_operation_result`` for launch policy."""
        record, status = self.acquire_operation_result(
            operation_key, request_hash, owner, ttl_seconds
        )
        if status == "attempt_in_progress":
            raise OperationLeaseError(f"Resume or reconcile {record.operation_key}")
        return record

    def acquire_operation_result(
        self,
        operation_key: str,
        request_hash: str,
        owner: str,
        ttl_seconds: float,
        benchmark_aliases: tuple[str, str] | None = None,
    ) -> tuple[OperationRecord, str]:
        """Only an acquired lease permits launch.

        Benchmark callers pass (validation_id, legacy_execution_intent_id) from
        the immutable validation. Older clients use the scope encoded in the key.
        An attempt_in_progress disposition identifies the occupying operation.
        """
        if not owner or ttl_seconds <= 0:
            raise OperationTransitionError("owner and positive lease TTL are required")
        with self._lock:
            return self._acquire_operation_locked(
                operation_key, request_hash, owner, ttl_seconds, benchmark_aliases
            )

    def _acquire_operation_locked(
        self,
        operation_key: str,
        request_hash: str,
        owner: str,
        ttl_seconds: float,
        benchmark_aliases: tuple[str, str] | None,
    ) -> tuple[OperationRecord, str]:
        try:
            connection = self._open_connection()
            connection.execute("BEGIN IMMEDIATE")
            found = self._find_operation_tx(connection, operation_key, request_hash)
            current = found or OperationRecord(
                operation_key, request_hash, "registered"
            )
            now = datetime.now(timezone.utc)
            expired = (
                current.lease_expires_at is None
                or datetime.fromisoformat(current.lease_expires_at) <= now
            )
            if current.state == "terminal":
                connection.rollback()
                return current, "terminal"
            if current.state == "side_effect_started":
                self._audit(connection, current, "rejected:post_launch_takeover")
                connection.commit()
                raise OperationTransitionError(
                    "post-launch operations require reconciliation"
                )
            if current.owner and not expired and current.owner == owner:
                connection.rollback()
                return current, "existing"
            if current.owner and not expired and current.owner != owner:
                self._audit(connection, current, "rejected:lease_held")
                connection.commit()
                raise OperationLeaseError("operation lease is held by another owner")
            if current.fencing_generation >= 2**63 - 1:
                raise OperationTransitionError("fencing generation exhausted")
            scopes = set()
            if operation_key.startswith("benchmark-execution:"):
                namespace, ticket, _ = operation_key.split(":", 2)
                if benchmark_aliases is not None:
                    scopes = {
                        f"{namespace}:{ticket}:{alias}" for alias in benchmark_aliases
                    }
                if found is not None:
                    bound = {
                        row[0]
                        for row in connection.execute(
                            "SELECT validation_key FROM benchmark_operation_scopes WHERE operation_key=?",
                            (operation_key,),
                        )
                    }
                    if bound and scopes and bound.isdisjoint(scopes):
                        self._audit(
                            connection, current, "rejected:validation_scope_conflict"
                        )
                        connection.commit()
                        raise OperationConflictError(
                            "operation is bound to a different validation"
                        )
                    scopes.update(bound)
                if not scopes:
                    scopes = {operation_key, benchmark_validation_key(operation_key)}
                placeholders = ",".join("?" for _ in scopes)
                blocker = connection.execute(
                    "SELECT operations.* FROM benchmark_operation_scopes JOIN operations USING (operation_key) "
                    f"WHERE validation_key IN ({placeholders}) AND operation_key != ? "
                    "AND state IN ('lease_acquired','prepared','side_effect_started','released') "
                    "ORDER BY CASE state WHEN 'side_effect_started' THEN 0 WHEN 'prepared' THEN 1 "
                    "WHEN 'lease_acquired' THEN 2 ELSE 3 END, operation_key LIMIT 1",
                    (*scopes, operation_key),
                ).fetchone()
                if blocker is not None:
                    active = self._from_operation_row(blocker)
                    self._audit(
                        connection,
                        active,
                        "rejected:attempt_in_progress",
                        attempted_operation_key=operation_key,
                    )
                    connection.commit()
                    return active, "attempt_in_progress"
            if found is None:
                self._insert_registered_tx(connection, current)
            if scopes:
                connection.executemany(
                    "INSERT INTO benchmark_operation_scopes(operation_key, validation_key) VALUES (?, ?) "
                    "ON CONFLICT(operation_key, validation_key) DO NOTHING",
                    ((operation_key, scope) for scope in scopes),
                )
            updated = OperationRecord(
                operation_key,
                current.request_hash,
                "lease_acquired",
                owner,
                self._lease_time(
                    datetime.fromtimestamp(now.timestamp() + ttl_seconds, timezone.utc)
                ),
                current.fencing_generation + 1,
                current.result_descriptor,
                current.external_ids,
            )
            self._update_operation_tx(connection, updated)
            self._audit(connection, updated, "lease_acquired")
            connection.commit()
            return updated, "acquired"
        except TraceStoreError:
            self._rollback_if_open()
            raise
        except (sqlite3.Error, TypeError, ValueError, OSError) as exc:
            if self._connection is not None and self._connection.in_transaction:
                self._connection.rollback()
            raise TraceStoreWriteError("could not acquire operation lease") from exc

    def _update_operation_tx(
        self, connection: sqlite3.Connection, operation: OperationRecord
    ) -> None:
        connection.execute(
            "UPDATE operations SET state=?,owner=?,lease_expires_at=?,fencing_generation=?,result_descriptor=?,external_ids=?,terminal_outcome=? WHERE operation_key=?",
            (
                operation.state,
                operation.owner,
                operation.lease_expires_at,
                operation.fencing_generation,
                json.dumps(operation.result_descriptor)
                if operation.result_descriptor is not None
                else None,
                json.dumps(operation.external_ids)
                if operation.external_ids is not None
                else None,
                operation.terminal_outcome,
                operation.operation_key,
            ),
        )

    def transition_operation(
        self,
        operation_key: str,
        owner: str,
        fencing_token: int,
        state: str,
        *,
        descriptor: dict[str, Any] | None = None,
        external_ids: dict[str, Any] | None = None,
        terminal_outcome: str | None = None,
        allow_expired_reconciliation: bool = False,
    ) -> OperationRecord:
        """Perform a fenced legal transition and append immutable history atomically."""
        with self._lock:
            return self._transition_operation_locked(
                operation_key,
                owner,
                fencing_token,
                state,
                descriptor=descriptor,
                external_ids=external_ids,
                terminal_outcome=terminal_outcome,
                allow_expired_reconciliation=allow_expired_reconciliation,
            )

    def _transition_operation_locked(
        self,
        operation_key: str,
        owner: str,
        fencing_token: int,
        state: str,
        *,
        descriptor: dict[str, Any] | None = None,
        external_ids: dict[str, Any] | None = None,
        terminal_outcome: str | None = None,
        allow_expired_reconciliation: bool = False,
    ) -> OperationRecord:
        legal = {
            "lease_acquired": {"prepared", "terminal"},
            "prepared": {"side_effect_started", "terminal"},
            "side_effect_started": {"terminal"},
        }
        try:
            connection = self._open_connection()
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM operations WHERE operation_key=?", (operation_key,)
            ).fetchone()
            if row is None:
                raise OperationTransitionError("operation was not found")
            current = self._from_operation_row(row)
            if current.owner != owner or current.fencing_generation != fencing_token:
                self._audit(connection, current, "rejected:stale_fence")
                connection.commit()
                raise OperationLeaseError("stale owner or fencing token")
            if (
                current.state != "terminal"
                and current.lease_expires_at is not None
                and not allow_expired_reconciliation
                and datetime.fromisoformat(current.lease_expires_at)
                <= datetime.now(timezone.utc)
            ):
                self._audit(connection, current, "rejected:expired_lease")
                connection.commit()
                raise OperationLeaseError("operation lease has expired")
            if allow_expired_reconciliation:
                # Expired-lease reconciliation (#1357): a launched operation
                # may always be reconciled; a pre-side-effect operation
                # (lease_acquired/prepared) only once its lease has actually
                # expired — generic callers must not terminalize a live
                # worker's lease, and there is no operator identity beyond
                # the shared service principal to authorize otherwise.
                expired_now = (
                    current.lease_expires_at is None
                    or datetime.fromisoformat(current.lease_expires_at)
                    <= datetime.now(timezone.utc)
                )
                reconcilable = current.state == "side_effect_started" or (
                    current.state in {"lease_acquired", "prepared"} and expired_now
                )
                if not reconcilable:
                    self._audit(connection, current, "rejected:illegal_transition")
                    connection.commit()
                    raise OperationTransitionError("illegal operation transition")
            elif state not in legal.get(current.state, set()):
                self._audit(connection, current, "rejected:illegal_transition")
                connection.commit()
                raise OperationTransitionError("illegal operation transition")
            terminal = state == "terminal"
            if terminal and terminal_outcome not in {
                "success",
                "failure",
                "cancelled",
                "rejected",
                "indeterminate",
            }:
                raise OperationTransitionError(
                    "a distinct terminal outcome is required"
                )
            updated = OperationRecord(
                operation_key,
                current.request_hash,
                state,
                owner,
                None if terminal else current.lease_expires_at,
                fencing_token,
                self._bounded_descriptor(descriptor)
                if terminal
                else current.result_descriptor,
                external_ids if external_ids is not None else current.external_ids,
                terminal_outcome if terminal else None,
            )
            self._update_operation_tx(connection, updated)
            self._audit(
                connection,
                updated,
                "reconciled" if allow_expired_reconciliation else state,
            )
            connection.commit()
            return updated
        except (OperationLeaseError, OperationTransitionError):
            self._rollback_if_open()
            raise
        except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
            if self._connection is not None and self._connection.in_transaction:
                self._connection.rollback()
            raise TraceStoreWriteError("could not transition operation") from exc

    def renew_operation(
        self, operation_key: str, owner: str, fencing_token: int, ttl_seconds: float
    ) -> OperationRecord:
        if ttl_seconds <= 0:
            raise OperationTransitionError("lease TTL must be positive")
        with self._lock:
            return self._renew_operation_locked(
                operation_key,
                owner,
                fencing_token,
                ttl_seconds,
            )

    def _renew_operation_locked(
        self,
        operation_key: str,
        owner: str,
        fencing_token: int,
        ttl_seconds: float,
    ) -> OperationRecord:
        try:
            connection = self._open_connection()
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM operations WHERE operation_key=?", (operation_key,)
            ).fetchone()
            if row is None:
                raise OperationTransitionError("operation was not found")
            current = self._from_operation_row(row)
            expired = not current.lease_expires_at or datetime.fromisoformat(
                current.lease_expires_at
            ) <= datetime.now(timezone.utc)
            if (
                current.owner != owner
                or current.fencing_generation != fencing_token
                or expired
            ):
                self._audit(connection, current, "rejected:stale_renew")
                connection.commit()
                raise OperationLeaseError("cannot renew a stale operation lease")
            updated = OperationRecord(
                **{
                    **current.__dict__,
                    "lease_expires_at": self._lease_time(
                        datetime.fromtimestamp(
                            datetime.now(timezone.utc).timestamp() + ttl_seconds,
                            timezone.utc,
                        )
                    ),
                }
            )
            self._update_operation_tx(connection, updated)
            self._audit(connection, updated, "renewed")
            connection.commit()
            return updated
        except (OperationLeaseError, OperationTransitionError):
            self._rollback_if_open()
            raise
        except (sqlite3.Error, OSError, ValueError) as exc:
            if self._connection is not None and self._connection.in_transaction:
                self._connection.rollback()
            raise TraceStoreWriteError("could not renew operation lease") from exc

    def attach_external_id(
        self,
        operation_key: str,
        owner: str,
        fencing_token: int,
        external_ids: dict[str, Any],
    ) -> OperationRecord:
        with self._lock:
            return self._fenced_update(
                operation_key,
                owner,
                fencing_token,
                external_ids=external_ids,
            )

    def _fenced_update(
        self,
        operation_key: str,
        owner: str,
        fencing_token: int,
        *,
        external_ids: dict[str, Any],
    ) -> OperationRecord:
        try:
            connection = self._open_connection()
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM operations WHERE operation_key=?", (operation_key,)
            ).fetchone()
            if row is None:
                raise OperationTransitionError("operation was not found")
            current = self._from_operation_row(row)
            if current.owner != owner or current.fencing_generation != fencing_token:
                self._audit(connection, current, "rejected:stale_external_id")
                connection.commit()
                raise OperationLeaseError("stale owner or fencing token")
            if current.state == "terminal" or (
                current.lease_expires_at is not None
                and datetime.fromisoformat(current.lease_expires_at)
                <= datetime.now(timezone.utc)
            ):
                self._audit(
                    connection, current, "rejected:immutable_or_expired_external_id"
                )
                connection.commit()
                raise OperationLeaseError("cannot modify terminal or expired operation")
            updated = OperationRecord(
                **{
                    **current.__dict__,
                    "external_ids": self._bounded_descriptor(external_ids),
                }
            )
            self._update_operation_tx(connection, updated)
            self._audit(connection, updated, "external_id_attached")
            connection.commit()
            return updated
        except (OperationLeaseError, OperationTransitionError):
            self._rollback_if_open()
            raise
        except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
            if self._connection is not None and self._connection.in_transaction:
                self._connection.rollback()
            raise TraceStoreWriteError("could not attach external ID") from exc

    def mark_prepared(
        self, operation_key: str, owner: str, fencing_token: int
    ) -> OperationRecord:
        return self.transition_operation(
            operation_key, owner, fencing_token, "prepared"
        )

    def mark_side_effect_started(
        self, operation_key: str, owner: str, fencing_token: int
    ) -> OperationRecord:
        return self.transition_operation(
            operation_key, owner, fencing_token, "side_effect_started"
        )

    def complete(
        self,
        operation_key: str,
        owner: str,
        fencing_token: int,
        descriptor: dict[str, Any],
    ) -> OperationRecord:
        return self.transition_operation(
            operation_key,
            owner,
            fencing_token,
            "terminal",
            descriptor=descriptor,
            terminal_outcome="success",
        )

    def fail(
        self,
        operation_key: str,
        owner: str,
        fencing_token: int,
        descriptor: dict[str, Any],
    ) -> OperationRecord:
        return self.transition_operation(
            operation_key,
            owner,
            fencing_token,
            "terminal",
            descriptor=descriptor,
            terminal_outcome="failure",
        )

    def reject(
        self,
        operation_key: str,
        owner: str,
        fencing_token: int,
        descriptor: dict[str, Any],
    ) -> OperationRecord:
        return self.transition_operation(
            operation_key,
            owner,
            fencing_token,
            "terminal",
            descriptor=descriptor,
            terminal_outcome="rejected",
        )

    def release(
        self,
        operation_key: str,
        owner: str,
        fencing_token: int,
    ) -> OperationRecord:
        """Relinquish a pre-side-effect lease without terminalizing (#1357).

        A deterministic rejection after acquire() but before any side effect
        (approval binding mismatch, retryable approval failure) used to
        leave the record in lease_acquired with a live lease: every retry
        for the same intent was rejected existing_operation until the TTL
        lapsed, and terminalizing instead would cache the failure forever
        (the retry would replay it). Release clears owner and expiry so the
        next attempt acquires cleanly; only lease_acquired and prepared may
        be released — a launched operation still requires reconciliation.
        """
        with self._lock:
            return self._release_locked(operation_key, owner, fencing_token)

    def _release_locked(
        self,
        operation_key: str,
        owner: str,
        fencing_token: int,
    ) -> OperationRecord:
        try:
            connection = self._open_connection()
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM operations WHERE operation_key=?", (operation_key,)
            ).fetchone()
            if row is None:
                raise OperationTransitionError("operation was not found")
            current = self._from_operation_row(row)
            if current.owner != owner or current.fencing_generation != fencing_token:
                self._audit(connection, current, "rejected:stale_fence")
                connection.commit()
                raise OperationLeaseError("stale owner or fencing token")
            if current.state not in {"lease_acquired", "prepared"}:
                self._audit(connection, current, "rejected:illegal_transition")
                connection.commit()
                raise OperationTransitionError(
                    "only pre-side-effect operations can be released; "
                    "launched operations require reconciliation"
                )
            updated = OperationRecord(
                operation_key,
                current.request_hash,
                "released",
                "",  # no owner: the next acquire takes over cleanly
                None,  # no lease: nothing to expire
                fencing_token,
                current.result_descriptor,
                current.external_ids,
                None,
            )
            self._update_operation_tx(connection, updated)
            self._audit(connection, updated, "released")
            connection.commit()
            return updated
        except (OperationLeaseError, OperationTransitionError):
            self._rollback_if_open()
            raise
        except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
            if self._connection is not None and self._connection.in_transaction:
                self._connection.rollback()
            raise TraceStoreWriteError("could not release operation") from exc

    def mark_indeterminate(
        self,
        operation_key: str,
        owner: str,
        fencing_token: int,
        descriptor: dict[str, Any],
    ) -> OperationRecord:
        return self.transition_operation(
            operation_key,
            owner,
            fencing_token,
            "terminal",
            descriptor=descriptor,
            terminal_outcome="indeterminate",
        )

    def reconcile(
        self,
        operation_key: str,
        owner: str,
        fencing_token: int,
        descriptor: dict[str, Any],
        outcome: str = "indeterminate",
    ) -> OperationRecord:
        """Only reconciliation may terminalize a launched expired operation."""
        return self.transition_operation(
            operation_key,
            owner,
            fencing_token,
            "terminal",
            descriptor=descriptor,
            terminal_outcome=outcome,
            allow_expired_reconciliation=True,
        )

    def delete_operation(self, operation_key: str) -> None:
        """Delete an operation record; event rows intentionally have no equivalent API."""
        with self._lock:
            self._delete_operation_locked(operation_key)

    def _delete_operation_locked(self, operation_key: str) -> None:
        try:
            connection = self._open_connection()
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "DELETE FROM operations WHERE operation_key = ?", (operation_key,)
            )
            connection.commit()
        except (TraceStoreWriteError, sqlite3.Error, OSError) as exc:
            connection = getattr(self, "_connection", None)
            if connection is not None and connection.in_transaction:
                connection.rollback()
            if isinstance(exc, TraceStoreWriteError):
                raise
            raise TraceStoreWriteError("could not delete operation") from exc
