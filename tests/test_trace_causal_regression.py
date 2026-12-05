"""Large-store regression for causal query cost and state-store responsiveness."""

import asyncio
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


def _bulk_insert_unrelated(connection: sqlite3.Connection) -> None:
    # Keep the fixture on disk. The envelopes are readable even if a regression
    # accidentally selects them, so a schema error cannot mask an unbounded read.
    connection.execute(
        """
        WITH RECURSIVE seq(n) AS (
            VALUES(1) UNION ALL SELECT n + 1 FROM seq WHERE n < 300001
        ), ids AS (
            SELECT n, printf('%032x', n) AS eid, printf('%016x', n) AS aid,
                   CASE WHEN n <= 512 THEN 'PERF-1' ELSE 'PERF-background' END AS ticket
            FROM seq
        )
        INSERT INTO trace_events (
            event_id, content_hash, global_seq, ticket_id, ticket_seq, trace_id,
            action_id, action_type, lifecycle_state, occurred_at, event_json
        )
        SELECT eid, '', n, ticket, n, :trace, aid, 'state', 'started',
               :at, json_set(:template, '$.event_id', eid, '$.action_id', aid,
                             '$.ticket_id', ticket,
                             '$.global_seq', n, '$.ticket_seq', n)
        FROM ids
        """,
        {
            "trace": "a" * 32,
            "at": "2026-01-01T00:00:00Z",
            "template": event(
                ticket_id="PERF-background",
                trace_id="a" * 32,
                occurred_at="2026-01-01T00:00:00Z",
            ).model_dump_json(exclude_defaults=True),
        },
    )
    connection.commit()


async def test_large_store_causal_query_keeps_health_responsive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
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
        _bulk_insert_unrelated(store._open_connection())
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
        assert (
            store._open_connection()
            .execute("SELECT COUNT(*) FROM trace_events")
            .fetchone()[0]
            == 300_004
        )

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
        assert latency < 1.5
        assert elapsed < 5
        # Peak Python heap growth during the requests, excluding fixture creation
        # and SQLite's native page cache. Materializing the corpus exceeds this.
        assert peak - baseline < 16 * 1024 * 1024
