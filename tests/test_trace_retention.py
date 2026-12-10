"""Tests for trace database retention / pruning."""

from __future__ import annotations

import contextlib
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from providers.tracing import (
    ActionDescriptor,
    ActionType,
    LifecycleDescriptor,
    LifecycleState,
    ProducerIdentity,
    TraceEventV1,
)
from state_store.trace_store import TraceStore


def _make_event(
    ticket_id: str = "t1",
    occurred_at: datetime | None = None,
) -> TraceEventV1:
    return TraceEventV1(
        ticket_id=ticket_id,
        action=ActionDescriptor(type=ActionType.OPERATION, target="test"),
        lifecycle=LifecycleDescriptor(state=LifecycleState.STARTED),
        producer=ProducerIdentity(component="test"),
        occurred_at=occurred_at or datetime.now(timezone.utc),
    )


class TestPruneOldTraces:
    """prune_old_traces deletes old records and stops cleanly after store shutdown."""

    def test_old_events_are_deleted(self, tmp_path: Path) -> None:
        store = TraceStore(tmp_path / "trace.db", trace_retention_days=0)
        old = datetime.now(timezone.utc) - timedelta(days=30)
        store.insert_event(_make_event(ticket_id="old", occurred_at=old))
        store.insert_event(_make_event(ticket_id="new"))

        deleted = store.prune_old_traces(retention_days=14)

        assert deleted >= 1
        assert store.count_events("old") == 0
        assert store.count_events("new") == 1

    def test_no_deletion_when_nothing_is_old(self, tmp_path: Path) -> None:
        store = TraceStore(tmp_path / "trace.db", trace_retention_days=0)
        store.insert_event(_make_event())

        deleted = store.prune_old_traces(retention_days=14)
        assert deleted == 0

    def test_zero_retention_days_skips(self, tmp_path: Path) -> None:
        store = TraceStore(tmp_path / "trace.db", trace_retention_days=0)
        old = datetime.now(timezone.utc) - timedelta(days=30)
        store.insert_event(_make_event(occurred_at=old))

        deleted = store.prune_old_traces(retention_days=0)
        assert deleted == 0

    def test_startup_prunes_automatically(self, tmp_path: Path) -> None:
        """When trace_retention_days > 0, __init__ prunes old records."""
        db = tmp_path / "trace.db"
        # First: create a store with retention disabled and insert old data
        store = TraceStore(db, trace_retention_days=0)
        old = datetime.now(timezone.utc) - timedelta(days=30)
        store.insert_event(_make_event(ticket_id="old", occurred_at=old))
        store.insert_event(_make_event(ticket_id="new"))
        store.close()

        # Second: reopen with retention enabled — old data should be pruned
        store2 = TraceStore(db, trace_retention_days=14)
        assert store2.count_events("old") == 0
        assert store2.count_events("new") == 1
        store2.close()

    def test_default_retention_is_14_days(self, tmp_path: Path) -> None:
        store = TraceStore(tmp_path / "trace.db")
        assert store._retention_days == 14
        store.close()

    def test_prune_stops_cleanly_when_store_closes_before_history_prune(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A store closed between the active and history prune stages must
        not prune the history database."""
        history_db = tmp_path / "trace-history.db"
        store = TraceStore(
            tmp_path / "trace.db",
            history_db_path=history_db,
            trace_retention_days=0,
        )
        old = datetime.now(timezone.utc) - timedelta(days=30)
        store.insert_event(_make_event(ticket_id="old-active", occurred_at=old))
        store.insert_event(_make_event(ticket_id="old-history", occurred_at=old))
        # Move the second event into the history DB so the post-close history
        # prune would delete it if the shutdown guard regressed.
        assert store.migrate_ticket_traces("old-history") == 1

        active_stage_done = threading.Event()
        release_history_stage = threading.Event()
        original = store._prune_trace_events_batched

        def controlled_prune(connection: sqlite3.Connection, cutoff_iso: str) -> int:
            deleted = original(connection, cutoff_iso)
            active_stage_done.set()
            if not release_history_stage.wait(5):
                pytest.fail("timed out waiting to release the history prune stage")
            return deleted

        monkeypatch.setattr(store, "_prune_trace_events_batched", controlled_prune)
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(store.prune_old_traces, 14)
            assert active_stage_done.wait(5)
            store.close()
            release_history_stage.set()
            deleted = future.result(timeout=5)

        assert deleted >= 1
        # The history row must survive: the post-close prune stage stops at the
        # ownership check instead of executing on the closed connection.
        with contextlib.closing(sqlite3.connect(history_db)) as history:
            row = history.execute(
                "SELECT COUNT(*) FROM trace_events WHERE ticket_id = ?",
                ("old-history",),
            ).fetchone()
        assert row[0] == 1

    def test_prune_after_close_returns_zero(self, tmp_path: Path) -> None:
        """prune_old_traces on an already-closed store is a no-op, not an error."""
        store = TraceStore(tmp_path / "trace.db", trace_retention_days=0)
        old = datetime.now(timezone.utc) - timedelta(days=30)
        store.insert_event(_make_event(occurred_at=old))
        store.close()

        assert store.prune_old_traces(retention_days=14) == 0
