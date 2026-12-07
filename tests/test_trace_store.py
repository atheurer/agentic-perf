"""Tests for durable immutable trace storage."""

from __future__ import annotations

import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from multiprocessing import get_context
from pathlib import Path

import pytest

from providers.tracing import (
    ActionDescriptor,
    ActionType,
    LifecycleDescriptor,
    LifecycleState,
    PayloadDescriptor,
    TraceEventV1,
)
from providers.tracing.query import (
    TraceQuery,
    TraceQueryCancelled,
    TraceQueryTooBroad,
)
from state_store.trace_store import (
    OperationRecord,
    TraceEventConflictError,
    TraceStore,
    TraceStoreWriteError,
)


def event(**updates: object) -> TraceEventV1:
    values = {
        "ticket_id": "PERF-1",
        "action": ActionDescriptor(type=ActionType.STATE),
        "lifecycle": LifecycleDescriptor(state=LifecycleState.STARTED),
    }
    values.update(updates)
    return TraceEventV1(**values)


def _process_insert(path: str) -> tuple[int, int]:
    """Spawn-safe worker used to prove SQLite sequencing across processes."""
    # Spawned workers do not inherit the monkeypatched paths of the parent.
    with TraceStore(
        Path(path), history_db_path=Path(path).with_name("trace-history.db")
    ) as store:
        stored = store.insert_event(event())
    return stored.global_seq, stored.ticket_seq


def _cold_start_insert(
    path: str, ready: object, start: object, results: object
) -> None:
    """Open only after peers are ready to force a cold-start initialization race."""
    ready.put(None)
    start.wait()
    try:
        global_seq, ticket_seq = _process_insert(path)
        results.put((global_seq, ticket_seq, None))
    except Exception as exc:  # pragma: no cover - returned to parent for assertion
        results.put((None, None, repr(exc)))


def test_concurrent_writers_have_gap_free_sequences(tmp_path: Path) -> None:
    path = tmp_path / "trace.db"

    def insert(_: int) -> TraceEventV1:
        with TraceStore(path) as store:
            return store.insert_event(event())

    with ThreadPoolExecutor(max_workers=8) as executor:
        stored = list(executor.map(insert, range(24)))
    assert sorted(item.global_seq for item in stored) == list(range(1, 25))
    assert sorted(item.ticket_seq for item in stored) == list(range(1, 25))


def test_shared_store_serializes_concurrent_event_transactions(tmp_path: Path) -> None:
    """Concurrent ASGI handlers share a store instance without nested BEGINs."""
    with TraceStore(tmp_path / "trace.db") as store:
        with ThreadPoolExecutor(max_workers=8) as executor:
            stored = list(
                executor.map(lambda _: store.insert_event(event()), range(24))
            )
    assert sorted(item.global_seq for item in stored) == list(range(1, 25))


def test_shared_store_serializes_reads_with_write_transactions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with TraceStore(tmp_path / "trace.db") as store:
        lease = store.acquire_operation("key", "hash", "owner", 60)
        entered = threading.Event()
        release = threading.Event()
        original_audit = store._audit

        def blocking_audit(connection, operation, reason):
            if reason == "prepared":
                entered.set()
                assert release.wait(5)
            return original_audit(connection, operation, reason)

        monkeypatch.setattr(store, "_audit", blocking_audit)
        with ThreadPoolExecutor(max_workers=2) as executor:
            writer = executor.submit(
                store.mark_prepared, "key", "owner", lease.fencing_generation
            )
            assert entered.wait(5)
            reader = executor.submit(store.get_operation, "key")
            assert not reader.done()
            release.set()
            assert writer.result().state == "prepared"
            assert reader.result().state == "prepared"


def test_query_waiting_for_store_lock_observes_cancellation(tmp_path: Path) -> None:
    with TraceStore(tmp_path / "trace.db") as store:
        cancelled = threading.Event()
        with ThreadPoolExecutor(max_workers=1) as executor, store._lock:
            future = executor.submit(
                store.query_events,
                TraceQuery(limit=1),
                cancelled=cancelled.is_set,
            )
            time.sleep(0.15)
            assert not future.done()
            cancelled.set()
            with pytest.raises(TraceQueryCancelled):
                future.result(timeout=2)


def test_query_events_uses_bound_filters_and_causal_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    occurred_at = datetime(2026, 11, 12, 20, 0, tzinfo=timezone.utc)
    with TraceStore(tmp_path / "trace.db") as store:
        root = store.insert_event(event(occurred_at=occurred_at))
        child = store.insert_event(
            event(
                trace_id=root.trace_id,
                parent_action_id=root.action_id,
                occurred_at=occurred_at,
            )
        )
        grandchild = store.insert_event(
            event(
                trace_id=root.trace_id,
                parent_action_id=child.action_id,
                occurred_at=occurred_at,
            )
        )
        store.insert_event(event(ticket_id="PERF-other", occurred_at=occurred_at))

        scoped = store.query_events(
            TraceQuery(
                ticket_id="PERF-1",
                since=occurred_at,
                until=occurred_at,
                limit=10,
            )
        )
        assert [item.action_id for item in scoped] == [
            root.action_id,
            child.action_id,
            grandchild.action_id,
        ]

        monkeypatch.setattr(store, "MAX_CAUSAL_EVENTS", 2)
        with pytest.raises(TraceQueryTooBroad):
            store.query_events(
                TraceQuery(
                    ticket_id="PERF-1",
                    action_id=child.action_id,
                    causal=True,
                    limit=10,
                )
            )

        with pytest.raises(TraceQueryCancelled):
            store.query_events(
                TraceQuery(retry_kind="not-present"),
                cancelled=lambda: True,
            )


def test_query_events_enforces_serialized_byte_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with TraceStore(tmp_path / "trace.db") as store:
        store.insert_event(event(attributes={"payload": "\u00e9" * 600}))
        monkeypatch.setattr(store, "MAX_QUERY_RAW_BYTES", 1024)
        statements: list[str] = []
        connection = store._open_connection()
        connection.set_trace_callback(statements.append)

        try:
            with pytest.raises(TraceQueryTooBroad, match="query budget"):
                store.query_events(TraceQuery(limit=10))
        finally:
            connection.set_trace_callback(None)

        assert any("length(CAST(event_json AS BLOB))" in sql for sql in statements)
        assert not any(
            sql.startswith("SELECT event_json FROM trace_events") for sql in statements
        )


def test_query_events_enforces_database_execution_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with TraceStore(tmp_path / "trace.db") as store:
        store.insert_event(event())
        monkeypatch.setattr(store, "MAX_QUERY_PROGRESS_STEPS", 1)
        monkeypatch.setattr(store, "_QUERY_PROGRESS_HANDLER_INTERVAL", 1)

        with pytest.raises(TraceQueryTooBroad, match="database execution budget"):
            store.query_events(TraceQuery(limit=10))


@pytest.mark.parametrize(
    ("query", "expected_index"),
    [
        (
            TraceQuery(lifecycle_state="started", limit=10),
            "trace_events_lifecycle_state_global_seq_idx",
        ),
        (
            TraceQuery(retry_kind="transport_replay", limit=10),
            "trace_events_retry_kind_global_seq_idx",
        ),
        (
            TraceQuery(idempotency_outcome="reused", limit=10),
            "trace_events_idempotency_outcome_global_seq_idx",
        ),
    ],
)
def test_query_filter_indexes_bound_scan_work(
    tmp_path: Path, query: TraceQuery, expected_index: str
) -> None:
    with TraceStore(tmp_path / "trace.db") as store:
        predicates, values = store._query_predicates(query)
        where_clause = " AND ".join(predicates)
        plan = store._open_connection().execute(
            "EXPLAIN QUERY PLAN "
            "SELECT global_seq FROM trace_events "
            f"WHERE {where_clause} ORDER BY global_seq LIMIT ?",
            (*values, query.limit),
        )
        details = " ".join(row["detail"] for row in plan)

        assert expected_index in details


def test_payload_reference_lookup_checks_active_and_history_without_materializing(
    tmp_path: Path,
) -> None:
    digest = "sha256:" + "a" * 64
    with TraceStore(
        tmp_path / "trace.db", history_db_path=tmp_path / "trace-history.db"
    ) as store:
        store.insert_event(event(input=PayloadDescriptor(blob_ref=digest)))
        store.insert_event(
            event(
                ticket_id="PERF-other",
                output=PayloadDescriptor(blob_ref="sha256:" + "b" * 64),
            )
        )

        assert store.payload_is_referenced("PERF-1", digest)
        assert not store.payload_is_referenced("PERF-other", digest)
        with pytest.raises(TraceQueryCancelled):
            store.payload_is_referenced("PERF-1", digest, cancelled=lambda: True)

        plan_query = "EXPLAIN QUERY PLAN " + TraceStore._PAYLOAD_REFERENCE_SQL
        plan = " ".join(
            row["detail"]
            for row in store._open_connection().execute(
                plan_query, ("PERF-1", digest, "PERF-1", digest)
            )
        )
        assert "trace_events_ticket_input_blob_idx" in plan
        assert "trace_events_ticket_output_blob_idx" in plan

        assert store.migrate_ticket_traces("PERF-1") == 1
        assert store.payload_is_referenced("PERF-1", digest)


def test_multiprocess_cold_start_has_gap_free_sequences(tmp_path: Path) -> None:
    path = tmp_path / "trace.db"
    context = get_context("spawn")
    ready = context.Queue()
    start = context.Event()
    results = context.Queue()
    processes = [
        context.Process(
            target=_cold_start_insert, args=(str(path), ready, start, results)
        )
        for _ in range(8)
    ]
    for process in processes:
        process.start()
    for _ in processes:
        ready.get(timeout=10)
    start.set()
    for process in processes:
        process.join(timeout=15)
        assert process.exitcode == 0
    stored = [results.get(timeout=5) for _ in processes]
    assert [failure for _, _, failure in stored if failure] == []
    assert sorted(global_seq for global_seq, _, _ in stored) == list(range(1, 9))
    assert sorted(ticket_seq for _, ticket_seq, _ in stored) == list(range(1, 9))


def test_restart_is_idempotent_and_continues_sequences(tmp_path: Path) -> None:
    path = tmp_path / "trace.db"
    original = event()
    with TraceStore(path) as store:
        first = store.insert_event(original)
    with TraceStore(path) as store:
        assert store.insert_event(original) == first
        second = store.insert_event(event())
    assert second.global_seq == second.ticket_seq == 2


def test_conflicting_event_id_is_rejected(tmp_path: Path) -> None:
    with TraceStore(tmp_path / "trace.db") as store:
        original = event()
        store.insert_event(original)
        changed = original.model_copy(update={"agent_id": "different"})
        with pytest.raises(TraceEventConflictError):
            store.insert_event(changed)


def test_failed_insert_rolls_back_sequence_allocation(tmp_path: Path) -> None:
    with TraceStore(tmp_path / "trace.db") as store:

        def deny_event_insert(action: int, arg1: str, *_: object) -> int:
            if action == sqlite3.SQLITE_INSERT and arg1 == "trace_events":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        store._connection.set_authorizer(deny_event_insert)
        with pytest.raises(TraceStoreWriteError):
            store.insert_event(event())
        store._connection.set_authorizer(None)
        assert store.insert_event(event()).global_seq == 1


def test_busy_database_is_an_explicit_write_error(tmp_path: Path) -> None:
    path = tmp_path / "trace.db"
    with TraceStore(path):
        blocked = TraceStore(path, busy_timeout_ms=1, trace_retention_days=0)
        blocker = sqlite3.connect(path, isolation_level=None)
        try:
            blocker.execute("BEGIN EXCLUSIVE")
            with pytest.raises(TraceStoreWriteError):
                blocked.insert_event(event())
        finally:
            blocker.rollback()
            blocker.close()
            blocked.close()


def test_read_only_database_write_is_explicit(tmp_path: Path) -> None:
    with TraceStore(tmp_path / "trace.db") as store:
        store._connection.execute("PRAGMA query_only = ON")
        with pytest.raises(TraceStoreWriteError):
            store.insert_event(event())


def test_unserializable_event_content_is_explicit(tmp_path: Path) -> None:
    with TraceStore(tmp_path / "trace.db") as store:
        with pytest.raises(TraceStoreWriteError):
            store.insert_event(event(attributes={"not_json": object()}))


def test_operation_crud_preserves_empty_descriptors(tmp_path: Path) -> None:
    operation = OperationRecord(
        operation_key="operation-1",
        request_hash="hash-1",
        state="registered",
        result_descriptor={},
        external_ids={},
    )
    with TraceStore(tmp_path / "trace.db") as store:
        assert store.create_operation(operation) == operation
        assert store.get_operation(operation.operation_key) == operation
        updated = OperationRecord(**{**operation.__dict__, "state": "prepared"})
        assert store.update_operation(updated) == updated
        assert store.get_operation(operation.operation_key) == updated
        store.delete_operation(operation.operation_key)
        assert store.get_operation(operation.operation_key) is None


def test_closed_store_operation_methods_raise_typed_error(tmp_path: Path) -> None:
    store = TraceStore(tmp_path / "trace.db")
    store.close()
    operation = OperationRecord("key", "hash", "registered")
    with pytest.raises(TraceStoreWriteError):
        store.create_operation(operation)
    with pytest.raises(TraceStoreWriteError):
        store.update_operation(operation)
    with pytest.raises(TraceStoreWriteError):
        store.get_operation("key")
    with pytest.raises(TraceStoreWriteError):
        store.delete_operation("key")


def test_startup_configuration_and_close(tmp_path: Path) -> None:
    store = TraceStore(tmp_path / "trace.db", busy_timeout_ms=123)
    assert store._connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert store._connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert store._connection.execute("PRAGMA busy_timeout").fetchone()[0] == 123
    store.close()
    assert store._connection is None


def test_latest_event_time_returns_none_for_empty_store(tmp_path: Path) -> None:
    path = tmp_path / "trace.db"
    with TraceStore(path) as store:
        assert store.latest_event_time("PERF-NONE") is None


def test_latest_event_time_returns_timestamp_after_insert(tmp_path: Path) -> None:
    path = tmp_path / "trace.db"
    with TraceStore(path) as store:
        store.insert_event(event(ticket_id="PERF-T1"))
        ts = store.latest_event_time("PERF-T1")
        assert ts is not None
        assert isinstance(ts, float)
        # Should be recent (within last 5 seconds)
        import time

        assert abs(time.time() - ts) < 5.0


def test_latest_event_time_tracks_most_recent(tmp_path: Path) -> None:
    path = tmp_path / "trace.db"
    with TraceStore(path) as store:
        store.insert_event(event(ticket_id="PERF-T2"))
        ts1 = store.latest_event_time("PERF-T2")

        import time

        time.sleep(0.05)
        store.insert_event(event(ticket_id="PERF-T2"))
        ts2 = store.latest_event_time("PERF-T2")

        assert ts2 is not None
        assert ts1 is not None
        assert ts2 >= ts1


def test_latest_event_time_scoped_to_ticket(tmp_path: Path) -> None:
    path = tmp_path / "trace.db"
    with TraceStore(path) as store:
        store.insert_event(event(ticket_id="PERF-A"))
        store.insert_event(event(ticket_id="PERF-B"))
        assert store.latest_event_time("PERF-A") is not None
        assert store.latest_event_time("PERF-B") is not None
        assert store.latest_event_time("PERF-C") is None


def test_latest_event_time_skips_excluded_state_targets(tmp_path: Path) -> None:
    """Timer-driven store bookkeeping must not count as activity."""
    import time
    from datetime import datetime, timedelta, timezone

    path = tmp_path / "trace.db"
    old = datetime.now(timezone.utc) - timedelta(hours=2)
    with TraceStore(path) as store:
        store.insert_event(
            event(
                ticket_id="PERF-T3",
                occurred_at=old,
                action=ActionDescriptor(type=ActionType.STATE, target="add_comment"),
            )
        )
        store.insert_event(
            event(
                ticket_id="PERF-T3",
                action=ActionDescriptor(type=ActionType.STATE, target="renew_claim"),
            )
        )

        unfiltered = store.latest_event_time("PERF-T3")
        filtered = store.latest_event_time(
            "PERF-T3", exclude_state_targets=("renew_claim",)
        )

    assert unfiltered is not None
    assert filtered is not None
    assert abs(time.time() - unfiltered) < 5.0
    assert abs(filtered - old.timestamp()) < 1.0
