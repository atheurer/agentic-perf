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
