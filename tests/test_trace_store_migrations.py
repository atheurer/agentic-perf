"""Migration and startup failure tests for TraceStore."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from providers.tracing.query import TraceQuery
from state_store import trace_migrations, trace_store
from state_store.trace_migrations import LATEST_SCHEMA_VERSION
from state_store.trace_store import TraceStore, TraceStoreMigrationError
from tests.test_trace_store import event


def test_empty_database_is_migrated(tmp_path: Path) -> None:
    path = tmp_path / "trace.db"
    with TraceStore(path):
        connection = sqlite3.connect(path)
        try:
            assert (
                connection.execute(
                    "SELECT MAX(version) FROM schema_migrations"
                ).fetchone()[0]
                == LATEST_SCHEMA_VERSION
            )
        finally:
            connection.close()


def test_preceding_version_zero_is_migrated(tmp_path: Path) -> None:
    path = tmp_path / "trace.db"
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "CREATE TABLE schema_migrations "
            "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        connection.commit()
    finally:
        connection.close()
    with TraceStore(path):
        connection = sqlite3.connect(path)
        try:
            assert (
                connection.execute(
                    "SELECT MAX(version) FROM schema_migrations"
                ).fetchone()[0]
                == LATEST_SCHEMA_VERSION
            )
        finally:
            connection.close()


def test_version_six_upgrade_indexes_the_ordered_causal_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "upgrade.db"
    index = "trace_events_causal_scope_idx"
    with monkeypatch.context() as before_upgrade:
        before_upgrade.setattr(trace_migrations, "LATEST_SCHEMA_VERSION", 6)
        with TraceStore(path) as store:
            root = store.insert_event(event())
            connection = store._open_connection()
            assert (
                connection.execute(
                    "SELECT MAX(version) FROM schema_migrations"
                ).fetchone()[0]
                == 6
            )
            assert not connection.execute(
                "SELECT 1 FROM sqlite_schema WHERE name = ?", (index,)
            ).fetchone()

    with TraceStore(path) as store:
        connection = store._open_connection()
        statements: list[str] = []
        connection.set_trace_callback(statements.append)
        try:
            selected = store.query_events(
                TraceQuery(
                    ticket_id=root.ticket_id, action_id=root.action_id, causal=True
                )
            )
        finally:
            connection.set_trace_callback(None)
        assert [item.event_id for item in selected] == [root.event_id]
        assert connection.execute(
            "SELECT 1 FROM schema_migrations WHERE version = 7"
        ).fetchone()
        (scope_sql,) = (
            sql
            for sql in statements
            if sql.startswith("SELECT global_seq") and "trace_id =" in sql
        )
        # Pin the captured production statement itself: the relaxed plan
        # assertion below cannot distinguish a bounded, index-only size query
        # from the same query without LIMIT or with a different projection.
        assert scope_sql == (
            "SELECT global_seq, length(CAST(event_json AS BLOB)) AS event_bytes "
            f"FROM trace_events WHERE ticket_id = '{root.ticket_id}' "
            f"AND trace_id = '{root.trace_id}' ORDER BY global_seq "
            f"LIMIT {store.MAX_CAUSAL_EVENTS + 1}"
        )
        plan = " ".join(
            row["detail"]
            for row in connection.execute("EXPLAIN QUERY PLAN " + scope_sql)
        )
        # SQLite reports expression indexes as covering only on some builds
        # (e.g. 3.40 in the Python 3.13 CI image reports "USING INDEX"), so
        # accept either form as long as the ordered scan uses the index and
        # needs no TEMP B-TREE sort.
        assert (
            f"SEARCH trace_events USING COVERING INDEX {index} " in plan
            or f"SEARCH trace_events USING INDEX {index} " in plan
        )
        assert "SCAN trace_events" not in plan
        assert "TEMP B-TREE" not in plan


@pytest.mark.parametrize(
    ("state", "intent"),
    [
        ("lease_acquired", "legacy-intent"),
        ("prepared", "val:automatic:2"),
        ("side_effect_started", "val:apr-old"),
    ],
)
def test_upgrade_reserves_validation_until_preexisting_attempt_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str, intent: str
) -> None:
    path = tmp_path / "upgrade.db"
    key = f"benchmark-execution:T:{intent}"
    with monkeypatch.context() as patch:
        patch.setattr(trace_migrations, "LATEST_SCHEMA_VERSION", 7)
        with TraceStore(path) as old:
            old._connection.execute(
                "INSERT INTO operations(operation_key,request_hash,state,owner,fencing_generation) "
                "VALUES (?, 'hash', ?, 'old', 1)",
                (key, state),
            )

    def acquire(registry: TraceStore, intent: str):
        return registry.acquire_operation_result(
            f"benchmark-execution:T:{intent}",
            "hash",
            "worker",
            60,
            ("val", "legacy-intent"),
        )

    with TraceStore(path) as registry:
        blocker, status = acquire(registry, "opaque-1")
        assert (blocker.operation_key, status) == (key, "attempt_in_progress")
        registry.reconcile(key, "old", 1, {}, outcome="failure")
        first, status = acquire(registry, "opaque-1")
        assert status == "acquired"
    with TraceStore(path) as registry:
        second, status = acquire(registry, "opaque-2")
        assert (second.operation_key, status) == (
            first.operation_key,
            "attempt_in_progress",
        )
        assert registry.get_operation("benchmark-execution:T:opaque-2") is None


def test_failed_migration_is_wrapped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_migration(_: sqlite3.Connection) -> None:
        raise RuntimeError("injected migration failure")

    monkeypatch.setattr(trace_store, "migrate", fail_migration)
    with pytest.raises(TraceStoreMigrationError):
        TraceStore(tmp_path / "trace.db")


def test_corrupt_database_is_explicit(tmp_path: Path) -> None:
    path = tmp_path / "trace.db"
    path.write_text("this is not sqlite")
    with pytest.raises(TraceStoreMigrationError):
        TraceStore(path)


def test_integrity_check_is_skipped_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TRACE_INTEGRITY_CHECK", raising=False)
    statements: list[str] = []
    execute = TraceStore._startup_execute

    def capture_statement(
        self: TraceStore,
        connection: sqlite3.Connection,
        statement: str,
        deadline: float,
    ) -> sqlite3.Cursor:
        statements.append(statement)
        return execute(self, connection, statement, deadline)

    monkeypatch.setattr(TraceStore, "_startup_execute", capture_statement)
    with TraceStore(tmp_path / "trace.db"):
        pass

    assert "PRAGMA integrity_check" not in statements


def test_integrity_check_can_be_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TRACE_INTEGRITY_CHECK", "1")
    statements: list[str] = []
    execute = TraceStore._startup_execute

    def capture_statement(
        self: TraceStore,
        connection: sqlite3.Connection,
        statement: str,
        deadline: float,
    ) -> sqlite3.Cursor:
        statements.append(statement)
        return execute(self, connection, statement, deadline)

    monkeypatch.setattr(TraceStore, "_startup_execute", capture_statement)
    path = tmp_path / "trace.db"
    with TraceStore(path, history_db_path=tmp_path / "history.db"):
        pass

    assert statements.count("PRAGMA integrity_check") == 2


def test_upgrade_reserves_released_attempt_until_original_key_resumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "released.db"
    key = "benchmark-execution:T:legacy"
    successor = "benchmark-execution:T:val:automatic:2"
    with monkeypatch.context() as patch:
        patch.setattr(trace_migrations, "LATEST_SCHEMA_VERSION", 7)
        with TraceStore(path) as old:
            old._connection.execute(
                "INSERT INTO operations(operation_key,request_hash,state,owner,fencing_generation) "
                "VALUES (?, 'hash', 'released', '', 1)",
                (key,),
            )
    with TraceStore(path) as registry:
        blocker, status = registry.acquire_operation_result(
            successor, "hash", "worker", 60, ("val", "legacy")
        )
        assert (blocker.operation_key, status) == (key, "attempt_in_progress")
        assert registry.get_operation(successor) is None
        resumed, status = registry.acquire_operation_result(
            key, "hash", "worker", 60, ("val", "legacy")
        )
        assert status == "acquired"
        assert resumed.fencing_generation == 2
        registry.fail(key, "worker", resumed.fencing_generation, {})
        acquired, status = registry.acquire_operation_result(
            successor, "hash", "worker", 60, ("val", "legacy")
        )
        assert (acquired.operation_key, status) == (successor, "acquired")


@pytest.mark.parametrize("version", [7, 8])
def test_upgrade_reserves_full_legacy_intent_and_both_supplied_aliases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    path = tmp_path / "aliases.db"
    prefix = "benchmark-execution:T:"
    key = prefix + "legacy:foo"
    aliases = ("val", "legacy:foo")
    with monkeypatch.context() as patch:
        patch.setattr(trace_migrations, "LATEST_SCHEMA_VERSION", version)
        with TraceStore(path, trace_retention_days=0) as old:
            old._connection.execute(
                "INSERT INTO operations(operation_key,request_hash,state) VALUES (?, 'hash', 'released')",
                (key,),
            )
            if version == 8:
                old._connection.execute(
                    "INSERT INTO benchmark_operation_scopes VALUES (?, ?)",
                    (key, prefix + "legacy"),
                )
    for _ in range(2):
        with TraceStore(path, trace_retention_days=0) as registry:
            occupant, status = registry.acquire_operation_result(
                prefix + "successor", "hash", "worker", 60, aliases
            )
            assert (occupant.operation_key, status) == (key, "attempt_in_progress")
    with TraceStore(path, trace_retention_days=0) as registry:
        original, status = registry.acquire_operation_result(
            key, "hash", "worker", 60, aliases
        )
        assert status == "acquired"
        registry.fail(key, "worker", original.fencing_generation, {})
        successor, status = registry.acquire_operation_result(
            prefix + "successor", "hash", "worker", 60, aliases
        )
        assert status == "acquired"
    with TraceStore(path, trace_retention_days=0) as registry:
        for alias in aliases:
            occupant, status = registry.acquire_operation_result(
                prefix + "third", "hash", "worker", 60, (alias, alias)
            )
            assert (occupant.operation_key, status) == (
                successor.operation_key,
                "attempt_in_progress",
            )


def test_scope_blocker_prefers_advanced_state_then_operation_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "occupants.db"
    prefix = "benchmark-execution:T:val:"
    with monkeypatch.context() as patch:
        patch.setattr(trace_migrations, "LATEST_SCHEMA_VERSION", 7)
        with TraceStore(path, trace_retention_days=0) as old:
            old._connection.executemany(
                "INSERT INTO operations(operation_key,request_hash,state) VALUES (?, 'hash', ?)",
                [
                    (prefix + "apr-a", "released"),
                    (prefix + "apr-c", "prepared"),
                    (prefix + "apr-b", "prepared"),
                ],
            )
    with TraceStore(path, trace_retention_days=0) as registry:
        occupant, status = registry.acquire_operation_result(
            prefix + "apr-new", "hash", "worker", 60, ("val", "val")
        )
        assert (occupant.operation_key, status) == (
            prefix + "apr-b",
            "attempt_in_progress",
        )
