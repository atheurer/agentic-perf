"""Large-store regression for causal query cost and state-store responsiveness."""

import asyncio
import logging
import sqlite3
import threading
import time
import tracemalloc
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from providers.tracing import TraceEventV1
from providers.tracing.query import TraceQuery
from state_store.main import create_app
from tests.test_trace_store import event


def _bulk_insert_events(
    connection: sqlite3.Connection, count: int, in_scope: int
) -> None:
    template = event(trace_id="a" * 32)
    # Keep the fixture on disk. The envelopes are readable even if a regression
    # accidentally selects them, so a schema error cannot mask an unbounded read.
    connection.execute(
        """
        WITH RECURSIVE seq(n) AS (
            VALUES(1) UNION ALL SELECT n + 1 FROM seq WHERE n < :count
        ), ids AS (
            SELECT n, printf('%032x', n) AS eid, printf('%016x', n) AS aid,
                   CASE WHEN n <= :in_scope THEN :trace ELSE printf('%032x', n) END AS trace
            FROM seq
        )
        INSERT INTO trace_events (
            event_id, content_hash, global_seq, ticket_id, ticket_seq, trace_id,
            action_id, action_type, lifecycle_state, occurred_at, event_json
        )
        SELECT eid, '', n, :ticket, n, trace, aid, 'state', 'started',
               :at, json_set(:template, '$.event_id', eid, '$.action_id', aid,
                             '$.trace_id', trace,
                             '$.global_seq', n, '$.ticket_seq', n)
        FROM ids
        """,
        {
            "count": count,
            "in_scope": in_scope,
            "ticket": template.ticket_id,
            "trace": template.trace_id,
            "at": template.occurred_at.isoformat(),
            "template": template.model_dump_json(exclude_defaults=True),
        },
    )
    connection.commit()


@pytest.mark.parametrize(
    ("rows", "in_scope", "max_seconds", "max_heap_mib"),
    [
        pytest.param(300_001, 512, 5, 16, id="large-store"),
        # The 384 MiB heap bound is calibrated for this fixture's small events
        # (about 251 bytes in the JSON template, 285 bytes in most stored rows).
        pytest.param(49_997, 49_997, 30, 384, id="full-causal-scope"),
    ],
)
async def test_causal_query_keeps_health_responsive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rows: int,
    in_scope: int,
    max_seconds: int,
    max_heap_mib: int,
) -> None:
    monkeypatch.setattr("state_store.main.TRACE_DB_PATH", tmp_path / "causal.db")
    app = create_app()
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client,
    ):
        store = app.state.trace_store
        with store._lock:
            connection = store._open_connection()
            _bulk_insert_events(connection, rows, in_scope)
        root = store.insert_event(event(trace_id="a" * 32, action_id="b" * 16))
        child = store.insert_event(
            event(
                trace_id=root.trace_id,
                action_id="c" * 16,
                parent_action_id=root.action_id,
            )
        )
        leaf = store.insert_event(
            event(
                trace_id=root.trace_id,
                action_id="d" * 16,
                parent_action_id=child.action_id,
            )
        )
        with store._lock:
            assert (
                connection.execute("SELECT COUNT(*) FROM trace_events").fetchone()[0]
                == rows + 3
            )
            assert (
                connection.execute(
                    "SELECT COUNT(*) FROM trace_events WHERE ticket_id = ?",
                    (root.ticket_id,),
                ).fetchone()[0]
                == rows + 3
            )

            assert (
                connection.execute(
                    "SELECT COUNT(*) FROM trace_events WHERE ticket_id = ? AND trace_id = ?",
                    (root.ticket_id, root.trace_id),
                ).fetchone()[0]
                == in_scope + 3
            )

        query_rows = store._query_rows
        materialized_counts: list[int] = []

        def observed_query_rows(
            *args: object, **kwargs: object
        ) -> tuple[list[TraceEventV1], int, int]:
            result = query_rows(*args, **kwargs)
            materialized_counts.append(len(result[0]))
            return result

        monkeypatch.setattr(store, "_query_rows", observed_query_rows)
        read = store.query_events_with_diagnostics
        loop = asyncio.get_running_loop()
        started = loop.create_future()
        health_done = threading.Event()

        def observed_read(
            query: TraceQuery, *, cancelled: Callable[[], bool]
        ) -> tuple[list[TraceEventV1], list[TraceEventV1] | None]:
            # Timestamp before waking the probe so a stalled loop counts toward
            # latency. Keep even a very fast read in flight until health replies.
            loop.call_soon_threadsafe(started.set_result, time.monotonic())
            result = read(query, cancelled=cancelled)
            health_done.wait(timeout=4)
            return result

        monkeypatch.setattr(store, "query_events_with_diagnostics", observed_read)
        tracing = tracemalloc.is_tracing()
        if not tracing:
            tracemalloc.start()
        tracemalloc.reset_peak()
        baseline, _ = tracemalloc.get_traced_memory()
        begin = time.monotonic()
        try:
            async with asyncio.TaskGroup() as group:
                request = group.create_task(
                    client.get(
                        "/api/v1/traces/query",
                        params={
                            "ticket_id": root.ticket_id,
                            "action_id": child.action_id,
                            "causal": True,
                            "limit": 10,
                        },
                        headers={"Authorization": f"Bearer {app.state.api_token}"},
                    )
                )
                try:
                    probe_start = await asyncio.wait_for(started, timeout=10)
                    health = await client.get("/api/v1/health")
                    latency = time.monotonic() - probe_start
                finally:
                    health_done.set()
            elapsed = time.monotonic() - begin
            _, peak = tracemalloc.get_traced_memory()
        finally:
            if not tracing:
                tracemalloc.stop()

        response = request.result()
        assert response.status_code == 200, response.text
        page = response.json()
        assert [row["action_id"] for row in page["events"]] == [
            root.action_id,
            child.action_id,
            leaf.action_id,
        ]
        assert not page["has_more"]
        assert health.status_code == 200 and health.json()["status"] == "ok"
        # Peak Python heap growth during the requests, excluding fixture creation
        # and SQLite's native page cache.
        heap_mib = (peak - baseline) / (1024 * 1024)
        logging.getLogger(__name__).info(
            "scope=%d elapsed=%.3fs peak_heap=%.1fMiB health=%.3fs materialized=%s",
            in_scope + 3,
            elapsed,
            heap_mib,
            latency,
            materialized_counts,
        )
        # The direct lookup matches only the child. Expansion may read its trace.
        direct_count, *scope_counts = materialized_counts
        assert direct_count == 1
        assert scope_counts and max(scope_counts) <= in_scope + 3
        assert latency < 1.5
        assert elapsed < max_seconds
        assert heap_mib < max_heap_mib
