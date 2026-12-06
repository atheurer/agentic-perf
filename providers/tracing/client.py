"""Authenticated producer client with durable-before-send semantics."""

from __future__ import annotations

import json
import logging
import os
import socket
import threading
import time
from pathlib import Path
from typing import Any

import httpx

from paths import TRACE_SPOOL_DIR

logger = logging.getLogger(__name__)

from .limits import MAX_TRACE_INGEST_BODY_BYTES
from .models import TraceEventV1
from .spool import (
    DEFAULT_TRACE_SPOOL_MAX_BYTES,
    SpoolError,
    TraceSpool,
    drain_abandoned_spools,
)


class TraceDeliveryError(RuntimeError):
    """Central trace persistence did not succeed."""


class _TraceFlushDeadlineExceeded(Exception):
    """Internal control flow used to stop a best-effort flush at its deadline."""


def _check_deadline(deadline: float | None) -> None:
    if deadline is not None and time.monotonic() >= deadline:
        raise _TraceFlushDeadlineExceeded


class TraceClient:
    def __init__(
        self,
        url: str,
        token: str,
        *,
        spool_dir: Path = TRACE_SPOOL_DIR,
        instance_id: str | None = None,
        max_spool_bytes: int = DEFAULT_TRACE_SPOOL_MAX_BYTES,
        client: httpx.Client | None = None,
        flush_interval_seconds: float | None = None,
    ) -> None:
        if flush_interval_seconds is None:
            try:
                flush_interval_seconds = float(
                    os.environ.get("AGENTIC_PERF_TRACE_FLUSH_INTERVAL_SECONDS", "30")
                )
            except ValueError:
                flush_interval_seconds = 30.0
        self.url = url.rstrip("/") + "/api/v1/traces/events"
        self.instance_id = instance_id or socket.gethostname()
        self.spool = TraceSpool(spool_dir, max_bytes=max_spool_bytes)
        self._client = client or httpx.Client(timeout=10.0)
        self._headers = {
            "Authorization": f"Bearer {token}",
            "X-Trace-Instance": self.instance_id,
        }
        self._closed = False
        self._flush_state_lock = threading.Lock()
        self._flush_run_lock = threading.Lock()
        self._flush_thread: threading.Thread | None = None
        self._resources_closed = False
        self._resource_close_lock = threading.Lock()
        self._flush_interval_seconds = flush_interval_seconds
        self._periodic_stop = threading.Event()
        self._periodic_thread: threading.Thread | None = None
        if self._flush_interval_seconds > 0:
            # #1364: flush() used to run only here and in close(), so a
            # long-lived process buffered every event it produced for its
            # entire life and delivered once at shutdown. A distinct
            # periodic worker (never _flush_thread, which belongs to the
            # one-shot deadline path) drains the spool on an interval.
            self._periodic_thread = threading.Thread(
                target=self._run_periodic_flush,
                name="trace-flush-periodic",
                daemon=True,
            )
            self._periodic_thread.start()
        # Best effort at startup: an outage must not prevent the caller from
        # recording new durable events, which can be replayed on a later flush.
        try:
            self.flush(deadline=time.monotonic() + 5.0)
        except TraceDeliveryError:
            pass

    def _run_periodic_flush(self) -> None:
        while not self._periodic_stop.wait(self._flush_interval_seconds):
            if self._closed:
                return
            try:
                if self.spool.bytes_pending() > 0:
                    # Bounded so a wedged store cannot pin the worker; a
                    # failure degrades and retries on the next interval.
                    self._flush_until_deadline(time.monotonic() + 10.0)
            except Exception:
                logger.debug(
                    "periodic trace flush failed; will retry next interval",
                    exc_info=True,
                )

    def record(self, event: TraceEventV1) -> None:
        if self._closed:
            raise TraceDeliveryError("trace client is closed")
        self.spool.append(event)

    def record_critical(self, event: TraceEventV1) -> TraceEventV1:
        if self._closed:
            raise TraceDeliveryError("trace client is closed")
        try:
            response = self._client.post(
                self.url, headers=self._headers, json=event.model_dump(mode="json")
            )
            response.raise_for_status()
            body = response.json()
            stored = TraceEventV1.model_validate(body["event"])
            if stored.event_id != event.event_id or body.get("status") not in {
                "stored",
                "duplicate",
            }:
                raise TraceDeliveryError("critical trace acknowledgement is invalid")
            return stored
        except (httpx.HTTPError, ValueError, KeyError):
            # Delivery failed — spool the event for later replay rather
            # than failing the calling operation. The spool is flushed on
            # the next successful delivery, so the audit trail is
            # eventually consistent.
            try:
                self.spool.append(event)
            except (SpoolError, OSError) as exc:
                raise TraceDeliveryError(
                    "critical trace event was not centrally persisted"
                ) from exc
            return event

    def flush(self, *, deadline: float | None = None) -> int:
        """Flush the spool while honoring a hard caller-visible deadline.

        A thread boundary is required because an already-blocked read, fsync,
        mutex wait, or HTTP request cannot be interrupted reliably from Python.
        The worker keeps the durable spool safe if it outlives the deadline;
        subsequent bounded flushes return immediately until that worker exits.
        """
        if deadline is None:
            return self._flush_until_deadline(None)

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return 0
        with self._flush_state_lock:
            active = self._flush_thread
            if active is not None and active.is_alive():
                return 0
            outcome: list[tuple[bool, Any]] = []

            def run() -> None:
                try:
                    outcome.append((True, self._flush_until_deadline(deadline)))
                except BaseException as exc:  # re-raised in the caller thread
                    outcome.append((False, exc))

            worker = threading.Thread(
                target=run,
                name="trace-flush",
                daemon=True,
            )
            self._flush_thread = worker
            worker.start()

        worker.join(remaining)
        if worker.is_alive():
            return 0
        with self._flush_state_lock:
            if self._flush_thread is worker:
                self._flush_thread = None
        if not outcome:
            return 0
        succeeded, value = outcome[0]
        if not succeeded:
            raise value
        return int(value)

    def _flush_until_deadline(self, deadline: float | None) -> int:
        with self._flush_run_lock:
            return self._flush_locked(deadline)

    def _flush_locked(self, deadline: float | None) -> int:
        delivered = 0

        def check_cancelled() -> None:
            _check_deadline(deadline)

        try:
            while True:
                batch = self.spool.pending_batch(
                    100,
                    check_cancelled=check_cancelled,
                    max_payload_bytes=MAX_TRACE_INGEST_BODY_BYTES,
                )
                if not batch:
                    break
                check_cancelled()
                while batch:
                    sendable, batch = self._split_batch(batch)
                    delivered += self._send_batch(sendable, deadline=deadline)
            self.spool.compact(check_cancelled=check_cancelled)
            return delivered
        except _TraceFlushDeadlineExceeded:
            return delivered
        except (httpx.HTTPError, ValueError, KeyError, SpoolError, OSError) as exc:
            if deadline is not None and time.monotonic() >= deadline:
                return delivered
            raise TraceDeliveryError("trace spool delivery failed") from exc

    def _send_batch(
        self,
        batch: list[tuple[int, TraceEventV1]],
        *,
        deadline: float | None = None,
    ) -> int:
        _check_deadline(deadline)

        def check_cancelled() -> None:
            _check_deadline(deadline)

        self._deliver_batch(batch, deadline=deadline)
        # Acknowledge the batch's final offset once instead of per frame:
        # every acknowledge() performs a validated durable write under the
        # spool mutex, and per-frame acks stall producers in record() for
        # the whole batch length (#1364).
        self.spool.acknowledge(batch[-1][0], check_cancelled=check_cancelled)
        return len(batch)

    def _deliver_batch(
        self,
        batch: list[tuple[int, TraceEventV1]],
        *,
        deadline: float | None = None,
    ) -> None:
        """Transport one batch to the ingestion endpoint and validate acks.

        Acknowledgement is deliberately NOT performed here: the orphan
        spool drain (#1364) reuses this transport with frames belonging to
        a different spool, and must acknowledge that spool — never the
        live client's own.
        """
        _check_deadline(deadline)

        def check_cancelled() -> None:
            _check_deadline(deadline)

        body = self._encode_batch(batch)
        headers = {**self._headers, "Content-Type": "application/json"}
        if deadline is None:
            response = self._client.post(
                self.url + "/batch", headers=headers, content=body
            )
            response.raise_for_status()
            payload = response.json()
        else:
            remaining = max(0.01, deadline - time.monotonic())
            timeout = httpx.Timeout(remaining)
            with self._client.stream(
                "POST",
                self.url + "/batch",
                headers=headers,
                content=body,
                timeout=timeout,
            ) as response:
                watchdog = threading.Timer(remaining, response.close)
                watchdog.daemon = True
                watchdog.start()
                try:
                    response.raise_for_status()
                    content = bytearray()
                    for chunk in response.iter_bytes():
                        _check_deadline(deadline)
                        content.extend(chunk)
                    _check_deadline(deadline)
                finally:
                    watchdog.cancel()
            payload = json.loads(content)
        acks = payload["acknowledgements"]
        if len(acks) != len(batch):
            raise TraceDeliveryError("incomplete trace batch acknowledgement")
        for (offset, event), ack in zip(batch, acks, strict=True):
            _check_deadline(deadline)
            if (
                ack.get("event_id") != str(event.event_id)
                or not ack.get("accepted")
                or ack.get("status") not in {"stored", "duplicate"}
            ):
                raise TraceDeliveryError("trace batch event was not acknowledged")

    @staticmethod
    def _encode_batch(batch: list[tuple[int, TraceEventV1]]) -> bytes:
        body = json.dumps(
            {"events": [event.model_dump(mode="json") for _, event in batch]},
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        if len(body) > MAX_TRACE_INGEST_BODY_BYTES:
            raise TraceDeliveryError("trace batch exceeds ingestion body limit")
        return body

    @classmethod
    def _split_batch(
        cls, batch: list[tuple[int, TraceEventV1]]
    ) -> tuple[list[tuple[int, TraceEventV1]], list[tuple[int, TraceEventV1]]]:
        """Return a prefix whose serialized request body fits the server limit."""
        empty_size = len(b'{"events":[]}')
        size = empty_size
        split = 0
        for item in batch:
            _, event = item
            event_size = len(
                json.dumps(
                    event.model_dump(mode="json"),
                    separators=(",", ":"),
                    ensure_ascii=False,
                ).encode("utf-8")
            )
            addition = event_size + (1 if split else 0)
            if size + addition > MAX_TRACE_INGEST_BODY_BYTES:
                break
            size += addition
            split += 1
        if split == 0:
            raise TraceDeliveryError("trace event exceeds ingestion body limit")
        return batch[:split], batch[split:]

    def close(self, *, flush_timeout: float | None = 5.0) -> None:
        if self._closed:
            return
        self._closed = True
        # Stop the periodic flusher before the final flush and resource
        # shutdown so it cannot race either.
        self._periodic_stop.set()
        periodic = self._periodic_thread
        if periodic is not None and periodic is not threading.current_thread():
            periodic.join(min(5.0, self._flush_interval_seconds))
        failure: BaseException | None = None
        try:
            deadline = (
                None
                if flush_timeout is None
                else time.monotonic() + max(0.0, flush_timeout)
            )
            self.flush(deadline=deadline)
        except BaseException as exc:
            failure = exc

        with self._flush_state_lock:
            active_flush = self._flush_thread
        # Resource shutdown can itself wait on a wedged spool mutex. Keep it
        # behind the same caller deadline and detach when that deadline wins;
        # process exit is then independent of the durable spool.
        cleanup = threading.Thread(
            target=self._close_after_flush,
            args=(active_flush,),
            name="trace-flush-cleanup",
            daemon=True,
        )
        cleanup.start()
        if flush_timeout is None:
            cleanup.join()
        elif deadline is not None:
            cleanup.join(max(0.0, deadline - time.monotonic()))
        if failure is not None:
            raise failure

    def _close_after_flush(self, active_flush: threading.Thread | None) -> None:
        if active_flush is not None:
            active_flush.join()
        self._close_resources()

    def _close_resources(self) -> None:
        with self._resource_close_lock:
            if self._resources_closed:
                return
            self._resources_closed = True
            try:
                self._client.close()
            finally:
                self.spool.close()

    def sweep_abandoned(self, *, deadline: float | None = None) -> int:
        """Drain other producer spools using this authenticated transport.

        #1364: orphan spools are replayed through the batched ingestion
        endpoint instead of one POST per event, and the sweep honors a
        wall-clock budget — partial progress at the deadline is normal and
        the next sweep continues from the acknowledged offset.
        """

        def deliver(event: TraceEventV1) -> None:
            self.record_critical(event)

        def deliver_batch(events: list[TraceEventV1]) -> None:
            # Offsets are irrelevant to the transport; the drain
            # acknowledges the orphan spool itself after batch success.
            # Split by encoded size exactly like the live-spool path:
            # pending_batch's byte budget counts raw payloads, and the
            # encoded body adds the JSON envelope — a near-limit batch
            # would otherwise fail _encode_batch on every sweep and stay
            # permanently undrainable.
            remaining = [(0, event) for event in events]
            while remaining:
                sendable, remaining = self._split_batch(remaining)
                self._deliver_batch(sendable, deadline=deadline)

        return drain_abandoned_spools(
            self.spool.directory,
            deliver,
            deliver_batch=deliver_batch,
            deadline=deadline,
        )

    def operation_register(self, operation_key: str, request_hash: str) -> dict:
        """Register immutable operation input through authenticated service API."""
        return self._operation_post(
            "/operations/register",
            {"operation_key": operation_key, "request_hash": request_hash},
        )

    def operation_acquire(
        self,
        operation_key: str,
        request_hash: str,
        ttl_seconds: float,
        benchmark_aliases: tuple[str, str] | None = None,
    ) -> dict:
        return self._operation_post(
            "/operations/acquire",
            {
                "operation_key": operation_key,
                "request_hash": request_hash,
                "ttl_seconds": ttl_seconds,
                **(
                    {"benchmark_aliases": benchmark_aliases}
                    if benchmark_aliases
                    else {}
                ),
            },
        )

    def operation_get(self, operation_key: str) -> dict:
        """Read one durable operation without claiming it (#1425 replay)."""
        if self._closed:
            raise TraceDeliveryError("trace client is closed")
        try:
            response = self._client.get(
                self.url.removesuffix("/events") + "/operations",
                headers=self._headers,
                params={"operation_key": operation_key},
            )
            response.raise_for_status()
            body = response.json()
            if not isinstance(body, dict) or "operation" not in body:
                raise ValueError("invalid operation response")
            return body
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            raise TraceDeliveryError("operation request was not accepted") from exc

    def operation_transition(
        self,
        operation_key: str,
        action: str,
        fencing_token: int,
        *,
        descriptor: dict | None = None,
        external_ids: dict | None = None,
        ttl_seconds: float | None = None,
        reconciliation_outcome: str | None = None,
    ) -> dict:
        """Submit a server-authorized fenced operation mutation."""
        payload: dict = {"fencing_token": fencing_token}
        if descriptor is not None:
            payload["descriptor"] = descriptor
        if external_ids is not None:
            payload["external_ids"] = external_ids
        if ttl_seconds is not None:
            payload["ttl_seconds"] = ttl_seconds
        if reconciliation_outcome is not None:
            payload["reconciliation_outcome"] = reconciliation_outcome
        return self._operation_post(
            f"/operations/{operation_key}/{action}",
            payload,
        )

    def _operation_post(self, suffix: str, payload: dict) -> dict:
        if self._closed:
            raise TraceDeliveryError("trace client is closed")
        try:
            response = self._client.post(
                self.url.removesuffix("/events") + suffix,
                headers=self._headers,
                json=payload,
            )
            response.raise_for_status()
            body = response.json()
            if not isinstance(body, dict) or "operation" not in body:
                raise ValueError("invalid operation acknowledgement")
            return body
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            raise TraceDeliveryError("operation request was not accepted") from exc
