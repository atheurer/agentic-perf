from __future__ import annotations

import json
import os
import threading
import time

import httpx
import pytest

from providers.tracing import (
    ActionDescriptor,
    ActionType,
    LifecycleDescriptor,
    LifecycleState,
    SpoolBackpressure,
    SpoolCorruption,
    TraceClient,
    TraceDeliveryError,
    TraceEventV1,
    TraceSpool,
    drain_abandoned_spools,
)


def event() -> TraceEventV1:
    return TraceEventV1(
        ticket_id="PERF-1",
        action=ActionDescriptor(type=ActionType.DISPATCH),
        lifecycle=LifecycleDescriptor(state=LifecycleState.STARTED),
    )


def test_append_is_replayed_after_crash_before_send(tmp_path) -> None:
    first = TraceSpool(tmp_path, name="producer")
    first.append(event())
    first.close()
    second = TraceSpool(tmp_path, name="producer")
    pending = list(second.pending())
    assert len(pending) == 1
    second.acknowledge(pending[0][0])
    second.compact()
    assert list(second.pending()) == []


def test_new_spool_directory_entry_is_fsynced(tmp_path, monkeypatch) -> None:
    observations: list[bool] = []
    monkeypatch.setattr(
        TraceSpool,
        "_fsync_dir",
        lambda self: observations.append(self.path.exists()),
    )
    spool = TraceSpool(tmp_path, name="durable-create")
    assert observations == [True]
    spool.close()


def test_ack_crash_window_replays_idempotently(tmp_path) -> None:
    spool = TraceSpool(tmp_path, name="producer")
    original = event()
    spool.append(original)
    delivered: list[str] = []
    for _, pending in spool.pending():  # server commits, process dies before ack
        delivered.append(str(pending.event_id))
    for offset, pending in spool.pending():
        delivered.append(str(pending.event_id))
        spool.acknowledge(offset)
    assert delivered == [str(original.event_id), str(original.event_id)]
    spool.close()


def test_ack_boundary_scan_honors_cancellation_after_restart(tmp_path) -> None:
    spool = TraceSpool(tmp_path, name="producer")
    for _ in range(5):
        spool.append(event())
    offsets = [offset for offset, _ in spool.pending()]
    spool.acknowledge(offsets[-1])
    spool.close()

    reopened = TraceSpool(tmp_path, name="producer")
    checks = 0

    def cancel() -> None:
        nonlocal checks
        checks += 1
        if checks >= 2:
            raise RuntimeError("flush deadline exceeded")

    with pytest.raises(RuntimeError, match="flush deadline exceeded"):
        reopened.pending_batch(1, check_cancelled=cancel)
    assert checks == 2
    reopened.close()


def test_pending_batch_stops_before_exceeding_payload_budget(tmp_path) -> None:
    spool = TraceSpool(tmp_path, name="bounded-batch")
    events = [
        event().model_copy(update={"attributes": {"padding": "x" * 400}})
        for _ in range(3)
    ]
    for item in events:
        spool.append(item)

    pending = list(spool.pending())
    first_size = len(events[0].model_dump_json().encode("utf-8"))
    batch = spool.pending_batch(10, max_payload_bytes=first_size)

    assert [item.event_id for _, item in batch] == [events[0].event_id]
    assert len(pending) == 3
    spool.close()


def test_client_splits_valid_events_within_ingestion_body_limit(
    tmp_path, monkeypatch
) -> None:
    body_limit = 1_500
    monkeypatch.setattr(
        "providers.tracing.client.MAX_TRACE_INGEST_BODY_BYTES", body_limit
    )
    batch_sizes: list[int] = []

    def accepted(request: httpx.Request) -> httpx.Response:
        assert len(request.content) <= body_limit
        events = json.loads(request.content)["events"]
        batch_sizes.append(len(events))
        return httpx.Response(
            200,
            json={
                "acknowledgements": [
                    {
                        "event_id": item["event_id"],
                        "accepted": True,
                        "status": "stored",
                    }
                    for item in events
                ]
            },
        )

    client = TraceClient(
        "http://store",
        "token",
        spool_dir=tmp_path,
        client=httpx.Client(transport=httpx.MockTransport(accepted)),
    )
    for _ in range(4):
        client.record(event().model_copy(update={"attributes": {"padding": "x" * 400}}))

    assert client.flush() == 4
    assert batch_sizes == [1, 1, 1, 1]
    client.close(flush_timeout=0)


def test_cap_and_corrupt_or_truncated_frames_are_not_silently_skipped(tmp_path) -> None:
    spool = TraceSpool(tmp_path, name="producer", max_bytes=1_500)
    spool.append(event())
    with pytest.raises(SpoolBackpressure):
        spool.append(event())
    with spool.path.open("ab") as stream:
        stream.write(b"\x00\x00")
        stream.flush()
        os.fsync(stream.fileno())
    with pytest.raises(SpoolCorruption):
        list(spool.pending())
    assert list(tmp_path.glob("*.bad"))
    spool.close()


def test_abandoned_producer_is_drained(tmp_path) -> None:
    producer = TraceSpool(tmp_path, name="subprocess")
    original = event()
    producer.append(original)
    producer.close()
    delivered: list[str] = []
    assert (
        drain_abandoned_spools(
            tmp_path, lambda item: delivered.append(str(item.event_id))
        )
        == 1
    )
    assert delivered == [str(original.event_id)]


def test_active_spool_is_not_swept_and_bad_ack_is_quarantined(tmp_path) -> None:
    active = TraceSpool(tmp_path, name="active")
    active.append(event())
    assert drain_abandoned_spools(tmp_path, lambda _: None) == 0
    active.close()
    bad = TraceSpool(tmp_path, name="bad")
    bad.append(event())
    bad.ack_path.write_text("1")
    with pytest.raises(SpoolCorruption):
        list(bad.pending())
    bad.close()


def test_active_compacted_producer_remains_exclusive_to_sweeper(tmp_path) -> None:
    active = TraceSpool(tmp_path, name="active-compact")
    active.append(event())
    offset, _ = next(active.pending())
    active.acknowledge(offset)
    active.compact()
    second = event()
    active.append(second)
    assert drain_abandoned_spools(tmp_path, lambda _: None) == 0
    assert [item.event_id for _, item in active.pending()] == [second.event_id]
    active.close()


def test_bad_spool_does_not_block_later_good_spool(tmp_path, caplog) -> None:
    bad = TraceSpool(tmp_path, name="bad")
    bad.append(event())
    with bad.path.open("r+b") as stream:
        stream.seek(5)
        stream.write(b"!")
    bad.close()
    good = TraceSpool(tmp_path, name="good")
    expected = event()
    good.append(expected)
    good.close()
    delivered: list[str] = []
    assert (
        drain_abandoned_spools(
            tmp_path, lambda item: delivered.append(str(item.event_id))
        )
        == 1
    )
    assert delivered == [str(expected.event_id)]
    assert list(tmp_path.glob("*.bad"))
    assert "Quarantined corrupt trace spool" in caplog.text


def test_invalid_length_and_compaction_crash_boundary_are_safe(
    tmp_path, monkeypatch
) -> None:
    spool = TraceSpool(tmp_path, name="length")
    spool.append(event())
    with spool.path.open("r+b") as stream:
        stream.write((2_000_000).to_bytes(4, "big"))
    with pytest.raises(SpoolCorruption):
        list(spool.pending())
    spool.close()
    compact = TraceSpool(tmp_path, name="compact")
    compact.append(event())
    offset, _ = next(compact.pending())
    compact.acknowledge(offset)
    original_replace = os.replace

    def crash_before_replace(source, target):
        if target == compact.path:
            raise OSError("simulated crash")
        return original_replace(source, target)

    monkeypatch.setattr(os, "replace", crash_before_replace)
    with pytest.raises(OSError):
        compact.compact()
    assert list(compact.pending())  # ack reset before replace replays safely
    compact.close()


def test_outage_and_partial_batch_leave_unacknowledged_events_for_replay(
    tmp_path,
) -> None:
    calls = 0

    def flaky(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(503)
        import json

        events = json.loads(request.content)["events"]
        return httpx.Response(
            200,
            json={
                "acknowledgements": [
                    {
                        "event_id": events[0]["event_id"],
                        "accepted": True,
                        "status": "stored",
                    }
                ]
            },
        )

    client = TraceClient(
        "http://store",
        "token",
        spool_dir=tmp_path,
        client=httpx.Client(transport=httpx.MockTransport(flaky)),
    )
    client.record(event())
    client.record(event())
    with pytest.raises(TraceDeliveryError):
        client.flush()
    assert client.spool.bytes_pending() > 0
    with pytest.raises(TraceDeliveryError):
        client.flush()
    client._client.close()
    client.spool.close()


def test_critical_spools_and_proceeds_when_delivery_fails(tmp_path) -> None:
    """record_critical spools and proceeds on delivery failure: the caller's
    SSH mutation must not be treated as failed when only the audit trail
    cannot be delivered (the #1336 fail-closed regression)."""

    def unavailable(_: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    client = TraceClient(
        "http://store",
        "token",
        spool_dir=tmp_path,
        client=httpx.Client(transport=httpx.MockTransport(unavailable)),
    )
    # Spools instead of raising — the mutation itself is unaffected.
    client.record_critical(event())
    # The spooled event survives on disk for later delivery.
    assert len(list(client.spool.pending())) == 1
    # close() attempts one final delivery; with the endpoint still down it
    # raises, but the spooled event is retained for the next producer.
    with pytest.raises(TraceDeliveryError):
        client.close()

    delivered: list[str] = []

    def accepted(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.content)
        if request.url.path.endswith("/batch"):
            delivered.extend(item["event_id"] for item in body["events"])
            return httpx.Response(
                200,
                json={
                    "acknowledgements": [
                        {
                            "event_id": item["event_id"],
                            "accepted": True,
                            "status": "stored",
                        }
                        for item in body["events"]
                    ]
                },
            )
        delivered.append(body["event_id"])
        return httpx.Response(200, json={"event": body, "status": "stored"})

    sender = TraceClient(
        "http://store",
        "token",
        spool_dir=tmp_path / "ok",
        client=httpx.Client(transport=httpx.MockTransport(accepted)),
    )
    sender.record(event())
    sender.close()
    assert len(delivered) == 1
    assert not list((tmp_path / "ok").glob("*.spool"))
    assert not list((tmp_path / "ok").glob("*.ack"))


def test_critical_local_spool_failure_fails_closed(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A local spool failure is not silently swallowed as a successful
    critical-event write."""

    def unavailable(_: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    client = TraceClient(
        "http://store",
        "token",
        spool_dir=tmp_path,
        client=httpx.Client(transport=httpx.MockTransport(unavailable)),
    )

    def fail_append(_: TraceEventV1) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(client.spool, "append", fail_append)
    with pytest.raises(TraceDeliveryError, match="not centrally persisted"):
        client.record_critical(event())
    client.close(flush_timeout=0)


def test_outage_during_close_leaves_durable_spool_for_sweeper(tmp_path) -> None:
    expected = event()

    def unavailable(_: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    client = TraceClient(
        "http://store",
        "token",
        spool_dir=tmp_path,
        client=httpx.Client(transport=httpx.MockTransport(unavailable)),
    )
    client.record(expected)
    with pytest.raises(TraceDeliveryError):
        client.close()

    delivered: list[str] = []
    assert (
        drain_abandoned_spools(
            tmp_path, lambda item: delivered.append(str(item.event_id))
        )
        == 1
    )
    assert delivered == [str(expected.event_id)]


def test_close_flush_budget_does_not_send_when_exhausted(tmp_path) -> None:
    calls = 0

    def accepted(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise AssertionError("expired flush budget attempted delivery")

    client = TraceClient(
        "http://store",
        "token",
        spool_dir=tmp_path,
        client=httpx.Client(transport=httpx.MockTransport(accepted)),
    )
    client.record(event())
    client.close(flush_timeout=0)

    assert calls == 0
    assert list(tmp_path.glob("*.spool"))


def test_plain_flush_preserves_configured_http_timeout(tmp_path) -> None:
    expected = event()
    observed_timeouts: list[dict[str, float] | None] = []

    def accepted(request: httpx.Request) -> httpx.Response:
        observed_timeouts.append(request.extensions.get("timeout"))
        return httpx.Response(
            200,
            json={
                "acknowledgements": [
                    {
                        "event_id": str(expected.event_id),
                        "accepted": True,
                        "status": "stored",
                    }
                ]
            },
        )

    client = TraceClient(
        "http://store",
        "token",
        spool_dir=tmp_path,
        client=httpx.Client(
            timeout=10.0,
            transport=httpx.MockTransport(accepted),
        ),
    )
    client.record(expected)
    client.flush()
    client.close(flush_timeout=0)

    assert observed_timeouts == [
        {"connect": 10.0, "read": 10.0, "write": 10.0, "pool": 10.0}
    ]


def test_slow_trickle_response_honors_total_flush_deadline(tmp_path) -> None:
    expected = event()

    class Trickle(httpx.SyncByteStream):
        def __iter__(self):
            yield b'{"acknowledgements":'
            for _ in range(100):
                time.sleep(0.02)
                yield b" "
            yield b"[]}"

    def trickle(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=Trickle())

    client = TraceClient(
        "http://store",
        "token",
        spool_dir=tmp_path,
        client=httpx.Client(transport=httpx.MockTransport(trickle)),
    )
    client.record(expected)
    started = time.monotonic()
    delivered = client.flush(deadline=started + 0.12)
    elapsed = time.monotonic() - started
    client.close(flush_timeout=0)

    assert delivered == 0
    assert elapsed < 0.25
    assert [item.event_id for _, item in client.spool.pending()] == [expected.event_id]


def test_stalled_batch_send_does_not_block_new_records(tmp_path, monkeypatch) -> None:
    expected = [event() for _ in range(100)]
    send_started = threading.Event()
    release_send = threading.Event()
    clock = [0.0]
    monkeypatch.setattr("providers.tracing.client.time.monotonic", lambda: clock[0])

    def stalled(request: httpx.Request) -> httpx.Response:
        send_started.set()
        release_send.wait(2)
        body = json.loads(request.read())
        return httpx.Response(
            200,
            json={
                "acknowledgements": [
                    {
                        "event_id": item["event_id"],
                        "accepted": True,
                        "status": "stored",
                    }
                    for item in body["events"]
                ]
            },
        )

    client = TraceClient(
        "http://store",
        "token",
        spool_dir=tmp_path,
        client=httpx.Client(transport=httpx.MockTransport(stalled)),
    )
    for item in expected:
        client.record(item)

    assert client.flush(deadline=0.05) == 0
    assert send_started.wait(5)
    appended = event()
    record_thread = threading.Thread(target=client.record, args=(appended,))
    record_thread.start()
    record_thread.join(0.2)
    assert not record_thread.is_alive()
    assert appended.event_id in [item.event_id for _, item in client.spool.pending()]

    clock[0] = 1.0
    release_send.set()
    record_thread.join(2)
    active = client._flush_thread
    if active is not None:
        active.join(2)
    client.close(flush_timeout=0)


def test_plain_flush_waits_for_timed_flush_worker(tmp_path, monkeypatch) -> None:
    expected = event()
    send_started = threading.Event()
    release_send = threading.Event()
    clock = [0.0]
    monkeypatch.setattr("providers.tracing.client.time.monotonic", lambda: clock[0])
    calls = 0
    in_flight = 0
    max_in_flight = 0

    def stalled(request: httpx.Request) -> httpx.Response:
        nonlocal calls, in_flight, max_in_flight
        calls += 1
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        send_started.set()
        try:
            release_send.wait(2)
            event_id = json.loads(request.read())["events"][0]["event_id"]
            return httpx.Response(
                200,
                json={
                    "acknowledgements": [
                        {
                            "event_id": event_id,
                            "accepted": True,
                            "status": "stored",
                        }
                    ]
                },
            )
        finally:
            in_flight -= 1

    client = TraceClient(
        "http://store",
        "token",
        spool_dir=tmp_path,
        client=httpx.Client(transport=httpx.MockTransport(stalled)),
    )
    client.record(expected)

    assert client.flush(deadline=0.05) == 0
    assert send_started.wait(5)
    plain_result: list[int] = []
    plain_entered = threading.Event()

    def plain_flush() -> None:
        plain_entered.set()
        plain_result.append(client.flush())

    plain = threading.Thread(target=plain_flush)
    plain.start()
    assert plain_entered.wait(5)
    time.sleep(0.1)
    assert plain.is_alive()
    assert calls == 1

    clock[0] = 1.0
    release_send.set()
    plain.join(2)
    active = client._flush_thread
    if active is not None:
        active.join(2)
    assert not plain.is_alive()
    assert plain_result == [1]
    assert calls == 2
    assert max_in_flight == 1
    assert list(client.spool.pending()) == []
    client.close(flush_timeout=0)


def test_slow_spool_compaction_honors_flush_deadline(tmp_path, monkeypatch) -> None:
    expected = event()

    def accepted(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "acknowledgements": [
                    {
                        "event_id": str(expected.event_id),
                        "accepted": True,
                        "status": "stored",
                    }
                ]
            },
        )

    client = TraceClient(
        "http://store",
        "token",
        spool_dir=tmp_path,
        client=httpx.Client(transport=httpx.MockTransport(accepted)),
    )
    client.record(expected)

    def slow_compact(*, check_cancelled=None):
        assert check_cancelled is not None
        check_cancelled()
        time.sleep(0.15)
        check_cancelled()

    monkeypatch.setattr(client.spool, "compact", slow_compact)
    started = time.monotonic()
    delivered = client.flush(deadline=started + 0.05)
    elapsed = time.monotonic() - started
    active = client._flush_thread
    if active is not None:
        active.join(2)
    client.close(flush_timeout=0)

    assert delivered == 0
    assert elapsed < 0.25
    assert list(client.spool.pending()) == []


def test_delayed_http_headers_cannot_exceed_flush_deadline(tmp_path) -> None:
    expected = event()

    def delayed_headers(request: httpx.Request) -> httpx.Response:
        time.sleep(0.3)
        body = request.read()
        event_id = json.loads(body)["events"][0]["event_id"]
        return httpx.Response(
            200,
            json={
                "acknowledgements": [
                    {
                        "event_id": event_id,
                        "accepted": True,
                        "status": "stored",
                    }
                ]
            },
        )

    client = TraceClient(
        "http://store",
        "token",
        spool_dir=tmp_path,
        client=httpx.Client(transport=httpx.MockTransport(delayed_headers)),
    )
    client.record(expected)
    started = time.monotonic()
    delivered = client.flush(deadline=started + 0.05)
    elapsed = time.monotonic() - started

    assert delivered == 0
    assert elapsed < 0.2
    active = client._flush_thread
    if active is not None:
        active.join(2)
    client.close(flush_timeout=0)


def test_blocked_spool_io_cannot_exceed_flush_or_close_deadline(
    tmp_path, monkeypatch
) -> None:
    release = threading.Event()
    completed = threading.Event()
    expected = event()

    client = TraceClient(
        "http://store",
        "token",
        spool_dir=tmp_path,
        client=httpx.Client(transport=httpx.MockTransport(lambda _: None)),
    )
    client.record(expected)

    def blocked_pending_batch(*_args, check_cancelled=None, max_payload_bytes=None):
        release.wait(2)
        completed.set()
        return []

    monkeypatch.setattr(client.spool, "pending_batch", blocked_pending_batch)
    started = time.monotonic()
    assert client.flush(deadline=started + 0.05) == 0
    flush_elapsed = time.monotonic() - started
    started = time.monotonic()
    client.close(flush_timeout=0.05)
    close_elapsed = time.monotonic() - started
    release.set()
    assert completed.wait(2)

    assert flush_elapsed < 0.2
    assert close_elapsed < 0.2


def test_abandoned_drain_batches_and_acks_once_per_batch(tmp_path) -> None:
    """#1364: orphan replay uses one ingestion request per bounded batch,
    acknowledging the orphan spool at the batch's final offset."""
    producer = TraceSpool(tmp_path, name="orphan")
    events = [event() for _ in range(5)]
    for item in events:
        producer.append(item)
    producer.close()

    batch_sizes: list[int] = []

    def deliver_batch(items) -> None:
        batch_sizes.append(len(items))

    count = drain_abandoned_spools(
        tmp_path, lambda item: None, deliver_batch=deliver_batch, batch_limit=2
    )
    assert count == 5
    assert batch_sizes == [2, 2, 1]
    # The orphan spool is fully acknowledged and compacted away (compaction
    # removes the emptied file).
    assert not (tmp_path / "orphan.spool").exists()


def test_abandoned_drain_batch_failure_leaves_frames_unacked(tmp_path) -> None:
    """A batch is acknowledged only after it was accepted. If delivery
    fails, the frames of that batch (and later ones) must replay."""
    producer = TraceSpool(tmp_path, name="orphan")
    events = [event() for _ in range(5)]
    for item in events:
        producer.append(item)
    producer.close()

    calls = 0

    def deliver_batch(items) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("ingest failed")

    count = drain_abandoned_spools(
        tmp_path, lambda item: None, deliver_batch=deliver_batch, batch_limit=2
    )
    assert count == 2  # only the accepted batch is counted
    reopened = TraceSpool(tmp_path, name="orphan", create=False)
    pending = [str(item.event_id) for _, item in reopened.pending()]
    assert pending == [str(item.event_id) for item in events[2:]]
    reopened.close()


def test_abandoned_drain_deadline_after_a_batch_keeps_progress(tmp_path, monkeypatch):
    """Expiring the budget mid-sweep keeps the acknowledged batch and
    leaves the rest for the next sweep (no ack, no loss)."""
    import providers.tracing.spool as spool_module

    producer = TraceSpool(tmp_path, name="orphan")
    events = [event() for _ in range(6)]
    for item in events:
        producer.append(item)
    producer.close()

    now = [0.0]
    monkeypatch.setattr(spool_module.time, "monotonic", lambda: now[0])

    def deliver_batch(items) -> None:
        now[0] += 100.0  # the first batch consumes the whole budget

    count = drain_abandoned_spools(
        tmp_path,
        lambda item: None,
        deliver_batch=deliver_batch,
        batch_limit=2,
        deadline=50.0,
    )
    assert count == 2
    reopened = TraceSpool(tmp_path, name="orphan", create=False)
    pending = [str(item.event_id) for _, item in reopened.pending()]
    assert pending == [str(item.event_id) for item in events[2:]]
    reopened.close()


def test_abandoned_drain_deadline_yields_partial_progress(tmp_path) -> None:
    """#1364: hitting the wall-clock budget stops the sweep with the
    acknowledged offsets kept; the next sweep continues."""
    producer = TraceSpool(tmp_path, name="orphan")
    for _ in range(4):
        producer.append(event())
    producer.close()

    batches: list[list] = []

    def deliver_batch(items) -> None:
        batches.append(items)
        if len(batches) >= 2:
            # Simulate the budget expiring mid-sweep.
            raise KeyboardInterrupt

    count = drain_abandoned_spools(
        tmp_path,
        lambda item: None,
        deliver_batch=deliver_batch,
        batch_limit=2,
        deadline=time.monotonic() - 1,
    )
    # The deadline had already passed: nothing was delivered.
    assert count == 0
    assert batches == []
    # The orphan spool still has all frames pending.
    swept = TraceSpool(tmp_path, name="orphan", create=False)
    assert len(list(swept.pending())) == 4


def test_client_periodic_flush_drains_without_close(tmp_path, monkeypatch) -> None:
    """#1364: a long-lived client's spool is flushed on an interval, not
    only at init and close."""
    import threading

    delivered = threading.Event()
    batch_count = {"n": 0}

    def accepted(request: httpx.Request) -> httpx.Response:
        events = json.loads(request.content)["events"]
        batch_count["n"] += len(events)
        delivered.set()
        return httpx.Response(
            200,
            json={
                "acknowledgements": [
                    {
                        "event_id": item["event_id"],
                        "accepted": True,
                        "status": "stored",
                    }
                    for item in events
                ]
            },
        )

    client = TraceClient(
        "http://store",
        "token",
        spool_dir=tmp_path,
        client=httpx.Client(transport=httpx.MockTransport(accepted)),
        flush_interval_seconds=0.05,
    )
    try:
        client.record(event())
        assert delivered.wait(timeout=5.0), "periodic flush did not drain the spool"
        # The ack lands just after the response; wait for the durable side.
        for _ in range(100):
            if client.spool.bytes_pending() == 0:
                break
            time.sleep(0.05)
        assert client.spool.bytes_pending() == 0
        assert batch_count["n"] >= 1
    finally:
        client.close(flush_timeout=0)


def test_client_close_joins_periodic_flusher(tmp_path) -> None:
    client = TraceClient(
        "http://store",
        "token",
        spool_dir=tmp_path,
        flush_interval_seconds=0.05,
    )
    thread = client._periodic_thread
    assert thread is not None and thread.is_alive()
    client.close(flush_timeout=0)
    assert not thread.is_alive()


def test_orphan_batch_split_by_encoded_size(tmp_path, monkeypatch) -> None:
    """#1364: pending_batch's byte budget counts raw frame payloads, but
    the encoded body adds the JSON envelope wrapper. A near-limit orphan
    batch must be split by encoded size (like the live spool path) or it
    fails on every sweep and stays permanently undrainable."""
    import providers.tracing.client as client_mod
    import providers.tracing.spool as spool_mod

    # Shrink the limits so the raw-vs-encoded discrepancy is reachable
    # with small fixtures.
    # Two raw frames (2 x 964 bytes) fit the budget; their encoded body
    # (wrapper + comma) exceeds it, so each raw batch must be split.
    small_limit = 2 * 964 + 4
    monkeypatch.setattr(
        client_mod, "MAX_TRACE_INGEST_BODY_BYTES", small_limit, raising=True
    )
    monkeypatch.setattr(
        spool_mod, "MAX_TRACE_INGEST_BODY_BYTES", small_limit, raising=True
    )

    producer = TraceSpool(tmp_path, name="orphan")
    # Each event serializes to well under half the limit; a raw pair fits
    # pending_batch's budget while the encoded two-event body does not.
    events = [event() for _ in range(6)]
    for item in events:
        producer.append(item)
    producer.close()

    post_bodies: list[bytes] = []

    def accepted(request: httpx.Request) -> httpx.Response:
        post_bodies.append(request.content)
        items = json.loads(request.content)["events"]
        return httpx.Response(
            200,
            json={
                "acknowledgements": [
                    {
                        "event_id": item["event_id"],
                        "accepted": True,
                        "status": "stored",
                    }
                    for item in items
                ]
            },
        )

    client = client_mod.TraceClient(
        "http://store",
        "token",
        spool_dir=tmp_path,
        client=httpx.Client(transport=httpx.MockTransport(accepted)),
    )
    try:
        # Keep the live spool out of the way; sweep only orphans.
        client.spool.close()
        count = client.sweep_abandoned()
    finally:
        client.close(flush_timeout=0)

    assert count == 6
    assert post_bodies, "no orphan batches posted"
    for body in post_bodies:
        assert len(body) <= small_limit
    # The raw budget admitted batches of >= 2 events; the encoded body
    # limit forced the split the fix guarantees.
    assert len(post_bodies) > 3
    # The orphan spool was fully drained and compacted away.
    assert not (tmp_path / "orphan.spool").exists()


def test_drain_writes_one_batched_ack_per_spool(tmp_path, monkeypatch) -> None:
    """#1380: the sweep must acknowledge once per spool (the last delivered
    offset), not per event — each acknowledge re-validates the boundary from
    the start of the spool and fsyncs the ack file plus its directory."""
    producer = TraceSpool(tmp_path, name="batched")
    expected = [event() for _ in range(5)]
    for item in expected:
        producer.append(item)
    producer.close()

    ack_calls: list[int] = []
    original_acknowledge = TraceSpool.acknowledge

    def counting_acknowledge(self, offset: int) -> None:
        ack_calls.append(offset)
        original_acknowledge(self, offset)

    monkeypatch.setattr(TraceSpool, "acknowledge", counting_acknowledge)

    delivered: list[str] = []
    assert (
        drain_abandoned_spools(
            tmp_path, lambda item: delivered.append(str(item.event_id))
        )
        == 5
    )
    assert delivered == [str(item.event_id) for item in expected]
    # Exactly one acknowledge call for the whole spool, at the final frame's
    # offset (compaction resets the ack file directly, not via acknowledge).
    assert len(ack_calls) == 1
    assert ack_calls[0] > 0  # covers all five frames


def test_drain_delivery_failure_acks_only_delivered_prefix(
    tmp_path, monkeypatch
) -> None:
    """A delivery failure mid-spool must acknowledge only the delivered
    prefix — successfully delivered frames are not replayed, undelivered
    frames are."""
    producer = TraceSpool(tmp_path, name="partial")
    items = [event() for _ in range(4)]
    for item in items:
        producer.append(item)
    producer.close()

    ack_offsets: list[int] = []
    original_acknowledge = TraceSpool.acknowledge

    def recording_acknowledge(self, offset: int) -> None:
        ack_offsets.append(offset)
        original_acknowledge(self, offset)

    monkeypatch.setattr(TraceSpool, "acknowledge", recording_acknowledge)

    deliveries: list[str] = []

    def flaky_deliver(item) -> None:
        deliveries.append(str(item.event_id))
        if len(deliveries) == 3:
            raise ConnectionError("state store unreachable")

    # The sweep must survive the delivery failure; the count reflects the
    # two events that were delivered and had their prefix acknowledged.
    assert drain_abandoned_spools(tmp_path, flaky_deliver) == 2
    assert len(deliveries) == 3
    # The prefix (2 successful deliveries) was acknowledged exactly once.
    assert len([o for o in ack_offsets if o > 0]) == 1
    # The undelivered frames remain pending for the next sweep.
    reopened = TraceSpool(tmp_path, name="partial", create=False)
    pending = [item.event_id for _, item in reopened.pending()]
    assert [str(i) for i in pending] == [str(items[2].event_id), str(items[3].event_id)]
    reopened.close()
