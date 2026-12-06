"""Schema migrations for the canonical trace SQLite database."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable

Migration = Callable[[sqlite3.Connection], None]
LATEST_SCHEMA_VERSION = 9


def _migration_1(connection: sqlite3.Connection) -> None:
    # ``executescript`` implicitly commits before running, which would create a
    # migration race between processes opening a new database.
    statements = """
        CREATE TABLE trace_events (
            event_id TEXT PRIMARY KEY,
            content_hash TEXT NOT NULL,
            global_seq INTEGER NOT NULL UNIQUE,
            ticket_id TEXT NOT NULL,
            ticket_seq INTEGER NOT NULL,
            trace_id TEXT NOT NULL,
            invocation_id TEXT,
            action_id TEXT NOT NULL,
            parent_action_id TEXT,
            action_type TEXT NOT NULL,
            lifecycle_state TEXT NOT NULL,
            outcome TEXT,
            producer_component TEXT,
            occurred_at TEXT NOT NULL,
            event_json TEXT NOT NULL,
            UNIQUE(ticket_id, ticket_seq)
        );
        CREATE TABLE operations (
            operation_key TEXT PRIMARY KEY,
            request_hash TEXT NOT NULL,
            state TEXT NOT NULL,
            owner TEXT,
            lease_expires_at TEXT,
            fencing_generation INTEGER NOT NULL DEFAULT 0,
            result_descriptor TEXT,
            external_ids TEXT
        );
        CREATE TABLE trace_payloads (
            digest TEXT PRIMARY KEY,
            descriptor_json TEXT NOT NULL
        );
        CREATE INDEX trace_events_ticket_seq_idx ON trace_events(ticket_id, ticket_seq);
        CREATE INDEX trace_events_trace_idx ON trace_events(trace_id);
        CREATE INDEX trace_events_invocation_idx ON trace_events(invocation_id);
        CREATE INDEX trace_events_action_idx ON trace_events(action_id);
        CREATE INDEX trace_events_parent_action_idx ON trace_events(parent_action_id);
        CREATE INDEX trace_events_type_idx ON trace_events(action_type);
        CREATE INDEX trace_events_outcome_idx ON trace_events(outcome);
        CREATE INDEX trace_events_producer_idx ON trace_events(producer_component);
        CREATE INDEX trace_events_occurred_at_idx ON trace_events(occurred_at);
    """.split(";")
    for statement in statements:
        if statement.strip():
            connection.execute(statement)


def _migration_2(connection: sqlite3.Connection) -> None:
    """Add immutable operation history without changing the v1 operation row."""
    connection.execute(
        "CREATE TABLE operation_history ("
        "history_id INTEGER PRIMARY KEY, operation_key TEXT NOT NULL, "
        "state TEXT NOT NULL, owner TEXT, fencing_generation INTEGER NOT NULL, "
        "reason TEXT, occurred_at TEXT NOT NULL, "
        "FOREIGN KEY(operation_key) REFERENCES operations(operation_key))"
    )
    connection.execute(
        "CREATE INDEX operation_history_key_idx "
        "ON operation_history(operation_key, history_id)"
    )


def _migration_3(connection: sqlite3.Connection) -> None:
    """Preserve the distinct terminal result under the fixed terminal state."""
    connection.execute("ALTER TABLE operations ADD COLUMN terminal_outcome TEXT")


def _migration_4(connection: sqlite3.Connection) -> None:
    """Keep terminal/reconciliation conclusions in immutable history."""
    connection.execute("ALTER TABLE operation_history ADD COLUMN terminal_outcome TEXT")


def _migration_5(connection: sqlite3.Connection) -> None:
    """Index payload references so authorization checks do not scan a ticket."""
    connection.execute(
        "CREATE INDEX trace_events_ticket_input_blob_idx "
        "ON trace_events(ticket_id, json_extract(event_json, '$.input.blob_ref'))"
    )
    connection.execute(
        "CREATE INDEX trace_events_ticket_output_blob_idx "
        "ON trace_events(ticket_id, json_extract(event_json, '$.output.blob_ref'))"
    )


def _migration_6(connection: sqlite3.Connection) -> None:
    """Index every supported trace-query filter to bound scan work."""
    connection.execute(
        "CREATE INDEX trace_events_lifecycle_state_global_seq_idx "
        "ON trace_events(lifecycle_state, global_seq)"
    )
    connection.execute(
        "CREATE INDEX trace_events_retry_kind_global_seq_idx "
        "ON trace_events("
        "json_extract(event_json, '$.lifecycle.retry_kind'), global_seq)"
    )
    connection.execute(
        "CREATE INDEX trace_events_idempotency_outcome_global_seq_idx "
        "ON trace_events("
        "json_extract(event_json, '$.idempotency.outcome'), global_seq)"
    )


def _migration_7(connection: sqlite3.Connection) -> None:
    """Cover the ordered causal scope scan, including its byte-budget check."""
    connection.execute(
        "CREATE INDEX trace_events_causal_scope_idx "
        "ON trace_events(ticket_id, trace_id, global_seq, length(CAST(event_json AS BLOB)))"
    )


def benchmark_validation_key(key: str) -> str:
    """Legacy intents are opaque. Only minted suffixes also identify a validation."""
    namespace, ticket, intent = key.split(":", 2)
    validation, _, suffix = intent.rpartition(":")
    if validation and suffix.startswith("apr-"):
        return f"{namespace}:{ticket}:{validation}"
    if suffix.isdecimal() and validation.endswith(":automatic"):
        return f"{namespace}:{ticket}:{validation.removesuffix(':automatic')}"
    return key


def _migration_8(connection: sqlite3.Connection) -> None:
    """Bind outstanding benchmark operations to their pre-upgrade validation keys."""
    connection.execute(
        "CREATE TABLE benchmark_operation_scopes ("
        "operation_key TEXT PRIMARY KEY REFERENCES operations(operation_key) ON DELETE CASCADE, "
        "validation_key TEXT NOT NULL)"
    )
    connection.execute(
        "CREATE INDEX benchmark_validation_key_idx ON benchmark_operation_scopes(validation_key)"
    )
    active = connection.execute(
        "SELECT operation_key FROM operations WHERE operation_key GLOB 'benchmark-execution:*:*' "
        "AND state IN ('lease_acquired','prepared','side_effect_started','released')"
    )
    # Pre-upgrade keys are namespace:ticket:validation with an optional attempt suffix.
    # A validation with a distinct legacy intent is also looked up by its legacy key.
    connection.executemany(
        "INSERT INTO benchmark_operation_scopes VALUES (?, ?)",
        ((key, benchmark_validation_key(key)) for (key,) in active),
    )


def _migration_9(connection: sqlite3.Connection) -> None:
    """Keep existing validation bindings and reserve the full pre-upgrade intent."""
    connection.execute(
        "ALTER TABLE benchmark_operation_scopes RENAME TO benchmark_scopes_v8"
    )
    connection.execute(
        "CREATE TABLE benchmark_operation_scopes ("
        "operation_key TEXT NOT NULL REFERENCES operations(operation_key) ON DELETE CASCADE, "
        "validation_key TEXT NOT NULL, PRIMARY KEY(operation_key, validation_key))"
    )
    connection.execute(
        "INSERT INTO benchmark_operation_scopes SELECT operation_key, validation_key FROM benchmark_scopes_v8"
    )
    keys = connection.execute("SELECT operation_key FROM benchmark_scopes_v8")
    connection.executemany(
        "INSERT INTO benchmark_operation_scopes VALUES (?, ?) ON CONFLICT DO NOTHING",
        (
            (key, alias)
            for (key,) in keys
            for alias in {key, benchmark_validation_key(key)}
        ),
    )
    connection.execute("DROP TABLE benchmark_scopes_v8")
    connection.execute(
        "CREATE INDEX benchmark_validation_key_idx ON benchmark_operation_scopes(validation_key)"
    )


MIGRATIONS: dict[int, Migration] = {
    1: _migration_1,
    2: _migration_2,
    3: _migration_3,
    4: _migration_4,
    5: _migration_5,
    6: _migration_6,
    7: _migration_7,
    8: _migration_8,
    9: _migration_9,
}


def migrate(connection: sqlite3.Connection) -> None:
    """Bring a database to the current schema inside the caller transaction."""
    connection.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations "
        "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    row = connection.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
    current = row[0] or 0
    if current > LATEST_SCHEMA_VERSION:
        raise RuntimeError(f"database schema {current} is newer than supported")
    for version in range(current + 1, LATEST_SCHEMA_VERSION + 1):
        MIGRATIONS[version](connection)
        connection.execute(
            "INSERT INTO schema_migrations(version, applied_at) "
            "VALUES (?, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))",
            (version,),
        )
