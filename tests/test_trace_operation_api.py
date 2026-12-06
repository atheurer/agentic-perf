"""Authenticated operation API contract."""

from __future__ import annotations

import json

import httpx
import pytest

from providers.tracing.client import TraceClient, TraceDeliveryError
from tests.test_trace_ingestion import make_app


async def test_service_acquire_existing_terminal_and_actions(tmp_path) -> None:
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=make_app(tmp_path)), base_url="http://test"
    )
    headers = {"Authorization": "Bearer service"}
    body = {"operation_key": "key", "request_hash": "hash", "ttl_seconds": 60}
    first = await client.post(
        "/api/v1/traces/operations/acquire", json=body, headers=headers
    )
    assert first.status_code == 200 and first.json()["status"] == "acquired"
    token = first.json()["operation"]["fencing_generation"]
    second = await client.post(
        "/api/v1/traces/operations/acquire", json=body, headers=headers
    )
    assert second.json()["status"] == "existing"
    assert (
        await client.post(
            "/api/v1/traces/operations/key/prepared",
            json={"fencing_token": token},
            headers=headers,
        )
    ).status_code == 200
    assert (
        await client.post(
            "/api/v1/traces/operations/key/complete",
            json={"fencing_token": token, "descriptor": {"id": "safe"}},
            headers=headers,
        )
    ).status_code == 200
    cached = await client.post(
        "/api/v1/traces/operations/acquire", json=body, headers=headers
    )
    assert cached.json()["status"] == "terminal"
    assert cached.json()["operation"]["result_descriptor"] == {"id": "safe"}
    receipt = await client.get(
        "/api/v1/traces/operations",
        params={"operation_key": "key"},
        headers=headers,
    )
    assert receipt.status_code == 200
    assert receipt.json()["operation"]["operation_key"] == "key"
    assert receipt.json()["operation"]["terminal_outcome"] == "success"
    missing = await client.get(
        "/api/v1/traces/operations",
        params={"operation_key": "missing"},
        headers=headers,
    )
    assert missing.status_code == 404
    conflict = await client.post(
        "/api/v1/traces/operations/register",
        json={"operation_key": "key", "request_hash": "other"},
        headers=headers,
    )
    assert conflict.status_code == 409
    assert (
        await client.post(
            "/api/v1/traces/operations/key/renew",
            json={"fencing_token": token},
            headers=headers,
        )
    ).status_code == 422
    assert (
        await client.post(
            "/api/v1/traces/operations/key/nope",
            json={"fencing_token": token},
            headers=headers,
        )
    ).status_code == 404
    assert (
        await client.post(
            "/api/v1/traces/operations/key/reconcile",
            json={"fencing_token": token, "reconciliation_outcome": "unknown"},
            headers=headers,
        )
    ).status_code == 422
    await client.aclose()


async def test_operation_api_requires_service_principal(tmp_path) -> None:
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=make_app(tmp_path)), base_url="http://test"
    )
    response = await client.post(
        "/api/v1/traces/operations/register",
        json={"operation_key": "key", "request_hash": "hash"},
    )
    assert response.status_code == 401
    response = await client.get(
        "/api/v1/traces/operations", params={"operation_key": "key"}
    )
    assert response.status_code == 401
    await client.aclose()


def test_trace_client_reserves_validation_and_reads_blocking_attempt(tmp_path) -> None:
    from fastapi.testclient import TestClient

    app = make_app(tmp_path)
    api = TestClient(app)
    client = TraceClient(
        "http://store", "service", spool_dir=tmp_path / "spool", client=api
    )
    first = "benchmark-execution:T:opaque-1"
    second = "benchmark-execution:T:opaque-2"
    aliases = ("val", "legacy-intent")
    try:
        claim = client.operation_acquire(first, "hash-1", 60, aliases)
        assert claim["status"] == "acquired"
        blocked = client.operation_acquire(second, "hash-2", 60, aliases)
        assert blocked["status"] == "attempt_in_progress"
        assert blocked["operation"]["operation_key"] == first
        from providers.tracing.query import TraceQuery

        events = app.state.trace_store.query_events(TraceQuery(ticket_id=first))
        assert [
            e.attributes["attempted_operation_key"]
            for e in events
            if e.attributes.get("reason") == "rejected:attempt_in_progress"
        ] == [second]
        for key, scope in [
            ("benchmark-execution:another-ticket:opaque", aliases),
            ("benchmark-execution:T:another-validation", ("other", "other")),
        ]:
            assert (
                client.operation_acquire(key, "other-hash", 60, scope)["status"]
                == "acquired"
            )
        token = claim["operation"]["fencing_generation"]
        client.operation_transition(first, "fail", token)
        assert client.operation_get(first)["operation"]["terminal_outcome"] == "failure"
        assert (
            client.operation_acquire(second, "hash-2", 60, aliases)["status"]
            == "acquired"
        )
        current = client.operation_get(second)["operation"]
        client.operation_transition(second, "release", current["fencing_generation"])
        conflict = api.post(
            "/api/v1/traces/operations/acquire",
            headers={"Authorization": "Bearer service"},
            json={
                "operation_key": second,
                "request_hash": "hash-2",
                "ttl_seconds": 60,
                "benchmark_aliases": ["unrelated", "unrelated"],
            },
        )
        assert conflict.status_code == 409
        assert client.operation_acquire(second, "hash-2", 60)["status"] == "acquired"
    finally:
        client.close()
        app.state.trace_store.close()


def test_trace_client_forwards_only_requested_transition_fields(tmp_path) -> None:
    requests: list[tuple[str, dict]] = []

    def accepted(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append((request.url.path, body))
        return httpx.Response(200, json={"operation": {}, "status": "existing"})

    client = TraceClient(
        "http://store",
        "token",
        spool_dir=tmp_path,
        client=httpx.Client(transport=httpx.MockTransport(accepted)),
    )
    assert client.operation_transition("key", "prepared", 1)["status"] == "existing"
    client.operation_transition("key", "renew", 1, ttl_seconds=30)
    client.operation_transition(
        "key",
        "reconcile",
        1,
        descriptor={"id": "safe"},
        reconciliation_outcome="success",
    )
    client.close()

    assert requests == [
        ("/api/v1/traces/operations/key/prepared", {"fencing_token": 1}),
        (
            "/api/v1/traces/operations/key/renew",
            {"fencing_token": 1, "ttl_seconds": 30},
        ),
        (
            "/api/v1/traces/operations/key/reconcile",
            {
                "fencing_token": 1,
                "descriptor": {"id": "safe"},
                "reconciliation_outcome": "success",
            },
        ),
    ]


def test_trace_client_maps_operation_http_errors(tmp_path) -> None:
    client = TraceClient(
        "http://store",
        "token",
        spool_dir=tmp_path,
        client=httpx.Client(
            transport=httpx.MockTransport(lambda _: httpx.Response(409))
        ),
    )
    with pytest.raises(TraceDeliveryError):
        client.operation_acquire("key", "hash", 30)
    client._client.close()
    client.spool.close()


async def test_service_release_clears_lease_for_retry(tmp_path) -> None:
    """#1357: the release action lets a retry acquire cleanly over the API."""
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=make_app(tmp_path)), base_url="http://test"
    )
    headers = {"Authorization": "Bearer service"}
    body = {"operation_key": "key", "request_hash": "hash", "ttl_seconds": 60}
    first = await client.post(
        "/api/v1/traces/operations/acquire", json=body, headers=headers
    )
    assert first.json()["status"] == "acquired"
    token = first.json()["operation"]["fencing_generation"]
    released = await client.post(
        "/api/v1/traces/operations/key/release",
        json={"fencing_token": token},
        headers=headers,
    )
    assert released.status_code == 200
    assert released.json()["operation"]["state"] == "released"
    retry = await client.post(
        "/api/v1/traces/operations/acquire", json=body, headers=headers
    )
    assert retry.json()["status"] == "acquired"
    assert retry.json()["operation"]["fencing_generation"] > token


def test_validation_exclusivity_check_holds_write_transaction(tmp_path) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from state_store.trace_store import TraceStore

    ready = Barrier(2)

    def acquire(worker: str) -> tuple[str, list[tuple[bool, bool]]]:
        with TraceStore(
            tmp_path / "race.db", trace_retention_days=0, busy_timeout_ms=3000
        ) as store:
            connection = store._connection
            checks = []
            immediate = False

            def observe(sql: str) -> None:
                nonlocal immediate
                statement = " ".join(sql.upper().split())
                if statement == "BEGIN IMMEDIATE":
                    # Pause before SQLite obtains the writer lock. A mutant
                    # that reads before BEGIN must finish both stale reads
                    # before either worker can insert.
                    ready.wait(timeout=5)
                    immediate = True
                elif statement.startswith(("COMMIT", "ROLLBACK", "BEGIN")):
                    immediate = False
                elif (
                    statement.startswith("SELECT")
                    and "BENCHMARK_OPERATION_SCOPES" in statement
                ):
                    checks.append((connection.in_transaction, immediate))

            connection.set_trace_callback(observe)
            _, status = store.acquire_operation_result(
                f"benchmark-execution:T:{worker}", "hash", worker, 60, ("val", "legacy")
            )
            return status, checks

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(acquire, ("one", "two")))
    assert [checks for _, checks in results] == [[(True, True)], [(True, True)]]
    assert sorted(status for status, _ in results) == [
        "acquired",
        "attempt_in_progress",
    ]
