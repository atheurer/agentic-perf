"""Durable benchmark execution intent and launch-claim tests."""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import agents.benchmark.server as benchmark_server
import agents.server_utils as server_utils
from agents.benchmark.server import _benchmark_intent_identity, _BenchmarkOperation
from agents.mcp_client import MCPToolCallError
from tests.test_benchmark_tools import BenchmarkMCP


def _set_crucible_context(monkeypatch, ticket):
    """Provide the ticket-bound harness context normally loaded by init."""
    monkeypatch.setattr(benchmark_server, "_ticket", ticket)
    monkeypatch.setattr(
        benchmark_server,
        "_skill_provider",
        SimpleNamespace(default_harness="crucible"),
    )


def _crucible_fixture(
    tmp_path,
    monkeypatch,
    *,
    launch=None,
    run_error=None,
    prepare_error=None,
    retry_start_error=None,
    retry_prepare_error=None,
    expire_first_start: bool = False,
    fence_claim_lost_after_commit: bool = False,
    fence_claim_lost_response_count: int = 0,
    fence_claim_cancel_after_commit: bool = False,
    fence_release_lost: str | None = None,
    statuses=None,
    on_fence_claim=None,
):
    """Wire the real execute handler to a deterministic contract-v3 controller."""
    import paths
    from providers.host_identity import host_bindings_fingerprint

    monkeypatch.setattr(paths, "TRACE_DB_PATH", tmp_path / "trace.db")
    monkeypatch.delenv("AGENTIC_PERF_API_TOKEN", raising=False)
    monkeypatch.setenv("TICKET_ID", "T-788")
    record = {
        "validation_id": "val-788",
        "attempt_id": "attempt-1",
        "execution_intent_id": "intent-1",
        "run_file": {"benchmarks": [{"name": "uperf"}], "tags": {}},
        "runfile_fingerprint": benchmark_server._runfile_fingerprint(
            {"benchmarks": [{"name": "uperf"}], "tags": {}}
        ),
        "harness": "crucible",
        "controller": "controller",
        "params_fingerprint": "no-mv-params",
        "execution_plan_fingerprint": benchmark_server._execution_plan_fingerprint({}),
        "run_command": "crucible run",
        "execution_transport": "crucible_mcp",
        "mcp_contract_version": "3",
        "crucible_idempotency_key": "T-788:crucible:val-788",
        "state": "executable",
    }
    host_bindings = {
        "H1": {
            "host": "controller",
            "ssh_host": "controller",
            "roles": ["controller"],
            "source": "controller_allocation",
        }
    }
    record["host_bindings_fingerprint"] = host_bindings_fingerprint(host_bindings)
    ticket = {
        "id": "T-788",
        "status": "executing_benchmark",
        "custom_fields": {
            "assigned_hardware_ips": {"controller": "controller"},
            "host_bindings": host_bindings,
            "benchmark_validations": {"records": {"val-788": record}},
        },
    }
    _set_crucible_context(monkeypatch, ticket)
    monkeypatch.setattr(
        benchmark_server,
        "observe_crucible_run_keys",
        AsyncMock(return_value=("present", "absent")),
    )
    calls = []

    class TicketBenchmarkMCP(BenchmarkMCP):
        async def call_tool(self, name: str, arguments: dict) -> str:
            if name == "start_run":
                calls.append(("launch", arguments))
            return await super().call_tool(name, arguments)

    adapter = TicketBenchmarkMCP(
        launch=launch,
        run_error=run_error,
        prepare_error=prepare_error,
        retry_start_error=retry_start_error,
        retry_prepare_error=retry_prepare_error,
        expire_first_start=expire_first_start,
        statuses=statuses,
    )
    monkeypatch.setattr(benchmark_server, "_crucible_mcp", adapter)

    async def ensure_init():
        benchmark_server._ssh = object()

    async def active_check(**kwargs):
        return ticket

    monkeypatch.setattr(benchmark_server, "_ensure_init", ensure_init)
    monkeypatch.setattr(server_utils, "assert_ticket_active", active_check)
    monkeypatch.setattr(server_utils, "_state_store_token", lambda: "")
    monkeypatch.setattr(
        benchmark_server,
        "_get_validated_runfile",
        lambda *_args: (record["run_file"], None),
    )

    fences = {}
    fence_claim_ids = []
    claim_lost = [
        max(int(fence_claim_lost_after_commit), fence_claim_lost_response_count)
    ]
    claim_cancel = [fence_claim_cancel_after_commit]
    release_lost = [fence_release_lost]

    class Approval:
        status_code = 200

        def __init__(self, *args, **kwargs):
            self.fences = fences

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def post(self, url, *args, **kwargs):
            payload = kwargs.get("json", {})
            if str(url).endswith("/host-bindings/launch-fence"):
                launch_id = payload.get("launch_id")
                fingerprint = payload.get("host_bindings_fingerprint")
                fence_claim_ids.append(launch_id)
                if not launch_id or not isinstance(fingerprint, str):
                    self.status_code = 422
                else:
                    existing = next(iter(self.fences.values()), None)
                    if existing is not None and existing != payload:
                        self.status_code = 409
                        return self
                    self.fences[launch_id] = payload
                    self.status_code = 200
                    if on_fence_claim is not None:
                        on_fence_claim()
                    if claim_cancel[0]:
                        claim_cancel[0] = False
                        raise asyncio.CancelledError()
                    if claim_lost[0]:
                        claim_lost[0] -= 1
                        from providers.execution.http import AmbiguousHTTPReplayError

                        raise AmbiguousHTTPReplayError("claim committed, response lost")
            if "/transition" in str(url):
                calls.append(("pause", payload))
            return self

        async def delete(self, url, *args, **kwargs):
            if "/host-bindings/launch-fence/" in str(url):
                launch_id = str(url).rsplit("/", 1)[-1]
                mode = release_lost[0]
                if mode == "before_commit":
                    release_lost[0] = None
                    raise ConnectionError("release not committed, response lost")
                self.fences.pop(launch_id, None)
                self.status_code = 200
                if mode == "after_commit":
                    release_lost[0] = None
                    raise ConnectionError("release committed, response lost")
            return self

        def json(self):
            return {
                "detail": {
                    "reason": "active_fence",
                    "active_launch_id": next(iter(self.fences), None),
                }
            }

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"unexpected test response: {self.status_code}")

    Approval.fences = fences
    Approval.fence_claim_ids = fence_claim_ids

    monkeypatch.setattr("providers.execution.AuditedAsyncHTTPClient", Approval)
    return record, calls


async def _execute():
    return json.loads(
        await benchmark_server.execute_benchmark(
            "controller", validation_id="val-788", approval_request_id="approval-1"
        )
    )


def _crucible_fence_id(
    record: dict,
    validation_id: str = "val-788",
    scoped_intent: str | None = None,
) -> str:
    """Recompute the Crucible fence ID the start boundary derives."""
    operation_id = benchmark_server._crucible_launch_operation_id(
        ticket_id="T-788",
        record=record,
        validation_id=validation_id,
        scoped_intent=scoped_intent,
    )
    return benchmark_server._host_bindings_launch_fence_id("T-788", operation_id)


@pytest.mark.asyncio
async def test_fence_claim_lost_response_retries_same_id_and_launches_once(
    tmp_path, monkeypatch
):
    record, calls = _crucible_fixture(
        tmp_path, monkeypatch, fence_claim_lost_after_commit=True
    )

    result = await _execute()

    assert result["status"] == "completed"
    client = __import__("providers.execution", fromlist=["AuditedAsyncHTTPClient"])
    assert len(client.AuditedAsyncHTTPClient.fence_claim_ids) == 2
    assert len(set(client.AuditedAsyncHTTPClient.fence_claim_ids)) == 1
    assert client.AuditedAsyncHTTPClient.fences == {}
    assert len([call for call in calls if call[0] == "launch"]) == 1

    intent_key, intent_hash, _ = _benchmark_intent_identity(
        "T-788", "val-788", record, "controller", "crucible", "crucible run"
    )
    operation = _BenchmarkOperation(intent_key, intent_hash, "restart-check")
    finished, status = await operation.acquire()
    assert status == "terminal"
    assert finished["external_ids"]["crucible_mcp_job_id"] == "mcp-job-1"
    assert "host_bindings_launch_fence_id" in finished["external_ids"]
    await operation.close()


@pytest.mark.asyncio
async def test_unconfirmed_fence_claim_returns_recovery_id_without_start(
    tmp_path, monkeypatch
):
    record, calls = _crucible_fixture(
        tmp_path, monkeypatch, fence_claim_lost_response_count=2
    )

    result = await _execute()

    expected_id = _crucible_fence_id(record)
    assert result["status"] == "indeterminate"
    assert result["reason_code"] == "host_bindings_launch_fence_claim_uncertain"
    assert result["launch_fence_id"] == expected_id
    assert "launch_not_started" in result["message"]
    assert not [call for call in calls if call[0] == "launch"]
    client = __import__("providers.execution", fromlist=["AuditedAsyncHTTPClient"])
    assert expected_id in client.AuditedAsyncHTTPClient.fences

    intent_key, intent_hash, _ = _benchmark_intent_identity(
        "T-788", "val-788", record, "controller", "crucible", "crucible run"
    )
    operation = _BenchmarkOperation(intent_key, intent_hash, "recovery-check")
    terminal, status = await operation.acquire()
    assert status == "terminal"
    assert terminal["external_ids"]["host_bindings_launch_fence_id"] == expected_id
    await operation.close()


@pytest.mark.asyncio
async def test_fence_claim_cancellation_records_id_and_resumes_after_restart(
    tmp_path, monkeypatch
):
    record, _calls = _crucible_fixture(
        tmp_path, monkeypatch, fence_claim_cancel_after_commit=True
    )

    with pytest.raises(asyncio.CancelledError):
        await _execute()

    client = __import__("providers.execution", fromlist=["AuditedAsyncHTTPClient"])
    launch_id = _crucible_fence_id(record)
    assert launch_id in client.AuditedAsyncHTTPClient.fences
    assert not [
        call for call in benchmark_server._crucible_mcp.calls if call[0] == "start_run"
    ]
    intent_key, intent_hash, _ = _benchmark_intent_identity(
        "T-788", "val-788", record, "controller", "crucible", "crucible run"
    )
    operation = _BenchmarkOperation(intent_key, intent_hash, "restart-check")
    cancelled, status = await operation.acquire()
    assert status == "terminal"
    assert (
        cancelled["result_descriptor"]["known_external_ids"][
            "host_bindings_launch_fence_id"
        ]
        == launch_id
    )
    await operation.close()

    # A resumed process computes the same ID, but an active fence rejects any
    # new claim (including this one). It must fail closed with reconciliation
    # guidance instead of adopting the interrupted launch.
    with pytest.raises(
        server_utils.HostBindingsLaunchFenceClaimRejected, match="reconcile-release"
    ) as rejected:
        await benchmark_server._claim_host_bindings_launch_fence(
            "T-788", "val-788", benchmark_server._ticket, "different-intent"
        )
    assert rejected.value.launch_id == launch_id
    assert len(client.AuditedAsyncHTTPClient.fences) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("lost_response", ["before_commit", "after_commit"])
async def test_fence_release_lost_response_preserves_job_and_monitoring(
    tmp_path, monkeypatch, lost_response
):
    _, calls = _crucible_fixture(
        tmp_path, monkeypatch, fence_release_lost=lost_response
    )

    result = await _execute()

    assert result["status"] == "completed"
    assert result["crucible_mcp_job_id"] == "mcp-job-1"
    assert [name for name, _arguments in benchmark_server._crucible_mcp.calls].count(
        "get_run_status"
    ) >= 1
    client = __import__("providers.execution", fromlist=["AuditedAsyncHTTPClient"])
    assert client.AuditedAsyncHTTPClient.fences == {}
    assert len([call for call in calls if call[0] == "launch"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", ["retry_prepare", "retry_prepare_cancel", "retry_start"]
)
async def test_expired_plan_retry_releases_fence_when_no_run_started(
    tmp_path, monkeypatch, failure
):
    options = {"expire_first_start": True}
    if failure == "retry_prepare":
        options["retry_prepare_error"] = ConnectionError("retry prepare failed")
    elif failure == "retry_prepare_cancel":
        options["retry_prepare_error"] = asyncio.CancelledError()
    else:
        options["retry_start_error"] = MCPToolCallError(
            "request rejected before send", "transport_before_send"
        )
    _crucible_fixture(tmp_path, monkeypatch, **options)

    if failure == "retry_prepare_cancel":
        with pytest.raises(asyncio.CancelledError):
            await _execute()
        assert benchmark_server._crucible_mcp.start_count == 1
    else:
        result = await _execute()
        assert result["status"] == "failed"
        assert benchmark_server._crucible_mcp.start_count == 1

    client = __import__("providers.execution", fromlist=["AuditedAsyncHTTPClient"])
    assert client.AuditedAsyncHTTPClient.fences == {}


async def _wait_for_event_or_producer(
    event: asyncio.Event,
    producer: asyncio.Task,
    *,
    operation: str,
    timeout: float = 5.0,
) -> None:
    """Wait for a signal, or fail promptly if its producer returns first."""
    event_waiter = asyncio.create_task(event.wait())
    done, _ = await asyncio.wait(
        {event_waiter, producer},
        timeout=timeout,
        return_when=asyncio.FIRST_COMPLETED,
    )
    if event.is_set():
        await asyncio.gather(event_waiter, return_exceptions=True)
        return

    event_waiter.cancel()
    await asyncio.gather(event_waiter, return_exceptions=True)
    if producer in done:
        result = await producer
        pytest.fail(
            f"{operation} producer completed before signaling its start event: "
            f"{result!r}"
        )

    producer.cancel()
    try:
        await asyncio.wait_for(producer, timeout=timeout)
    except asyncio.CancelledError:
        pass
    pytest.fail(f"{operation} did not signal its start event within {timeout}s")


def test_execution_intent_identity_is_stable_for_replay() -> None:
    record = {"runfile_fingerprint": "abc", "attempt_id": "attempt-1"}
    first = _benchmark_intent_identity(
        "T-1", "val-1", record, "ctrl", "crucible", "crucible run"
    )
    second = _benchmark_intent_identity(
        "T-1", "val-1", record, "ctrl", "crucible", "crucible run"
    )
    assert first == second
    assert first[0] == "benchmark-execution:T-1:val-1"


@pytest.mark.asyncio
async def test_operation_claims_once_and_caches_terminal_result(
    tmp_path, monkeypatch
) -> None:
    import paths

    monkeypatch.setattr(paths, "TRACE_DB_PATH", tmp_path / "trace.db")
    monkeypatch.delenv("AGENTIC_PERF_API_TOKEN", raising=False)
    first = _BenchmarkOperation("benchmark-execution:T-1:val-1", "hash", "worker-1")
    record, status = await first.acquire()
    assert status == "acquired"
    await first.transition("prepared", record, descriptor={"intent": {}})
    await first.transition("side-effect-started", record)
    await first.transition(
        "complete", record, descriptor={"benchmark_result": {"status": "completed"}}
    )
    await first.close()

    second = _BenchmarkOperation("benchmark-execution:T-1:val-1", "hash", "worker-2")
    cached, status = await second.acquire()
    assert status == "terminal"
    assert cached["result_descriptor"]["benchmark_result"]["status"] == "completed"
    await second.close()


@pytest.mark.asyncio
async def test_terminal_write_failure_is_reclassified_indeterminate(
    monkeypatch,
) -> None:
    operation = _BenchmarkOperation("benchmark-execution:T-3:val-1", "hash", "worker")
    calls: list[str] = []

    async def transition(action: str, _record: dict, **_kwargs: object) -> dict:
        calls.append(action)
        if action == "complete":
            raise RuntimeError("lost terminal acknowledgement")
        return {}

    monkeypatch.setattr(operation, "transition", transition)
    assert not await operation.terminalize({}, "complete", {"result": "ok"})
    assert calls == ["complete", "indeterminate"]


@pytest.mark.asyncio
async def test_execute_rejects_invalid_validation_without_controller_mutation(
    monkeypatch,
) -> None:
    ticket = {
        "id": "T-4",
        "status": "executing_benchmark",
        "custom_fields": {"benchmark_validations": {"records": {}}},
    }
    _set_crucible_context(monkeypatch, ticket)

    async def no_init() -> None:
        benchmark_server._ssh = type("Unused", (), {})()

    async def active(**_kwargs: object) -> dict:
        return ticket

    monkeypatch.setattr(benchmark_server, "_ensure_init", no_init)
    monkeypatch.setattr(server_utils, "assert_ticket_active", active)
    result = await benchmark_server.execute_benchmark(
        "controller", validation_id="missing", approval_request_id="approval"
    )
    assert '"status": "rejected"' in result


@pytest.mark.asyncio
async def test_execute_path_duplicate_replay_does_not_launch(monkeypatch) -> None:
    """The actual server entrypoint returns the durable cached operation."""
    record = {
        "validation_id": "val-1",
        "run_file": {"benchmark": "demo", "tags": {}},
        "runfile_fingerprint": "fp",
        "harness": "crucible",
        "controller": "controller",
        "params_fingerprint": "no-mv-params",
        "execution_plan_fingerprint": "x",
        "run_command": "crucible run",
        "execution_transport": "crucible_mcp",
        "mcp_contract_version": "3",
        "crucible_idempotency_key": "external:crucible:val-1",
        "state": "executable",
    }
    active = {"id": "", "status": "executing_benchmark", "custom_fields": {}}
    calls: list[str] = []
    _set_crucible_context(monkeypatch, active)
    monkeypatch.setattr(benchmark_server, "_crucible_mcp", BenchmarkMCP())

    async def no_init() -> None:
        benchmark_server._ssh = object()

    async def active_check(**_kwargs: object) -> dict:
        return active

    monkeypatch.setattr(benchmark_server, "_ensure_init", no_init)
    monkeypatch.setattr(server_utils, "assert_ticket_active", active_check)
    monkeypatch.setattr(
        benchmark_server,
        "_get_validated_runfile",
        lambda *_: (record["run_file"], None),
    )
    monkeypatch.setattr(benchmark_server, "_validation_records", {"val-1": record})

    class DuplicateOperation:
        async def peek_terminal(self):
            # #1425: the read-only peek runs before the preflight; this fake
            # has no durable terminal record (acquire reports the duplicate).
            return None

        async def acquire(self):
            calls.append("acquire")
            return (
                {"result_descriptor": {"benchmark_result": {"status": "completed"}}},
                "terminal",
            )

        async def close(self):
            calls.append("close")

    monkeypatch.setattr(
        benchmark_server, "_BenchmarkOperation", lambda *_: DuplicateOperation()
    )
    result = await benchmark_server.execute_benchmark(
        "controller", validation_id="val-1"
    )
    assert '"existing_operation": true' in result
    assert calls == ["acquire", "close"]


@pytest.mark.asyncio
async def test_execute_sequential_duplicate_replays_terminal_without_second_launch(
    tmp_path, monkeypatch
):
    _, calls = _crucible_fixture(tmp_path, monkeypatch)
    first, second = await _execute(), await _execute()
    assert first["status"] == "completed"
    assert second["status"] == "completed"
    assert second["existing_operation"] is True
    assert len([c for c in calls if c[0] == "launch"]) == 1


@pytest.mark.asyncio
async def test_execute_concurrent_workers_only_one_launches(tmp_path, monkeypatch):
    entered = asyncio.Event()
    release = asyncio.Event()

    async def launch():
        entered.set()
        await release.wait()

    _, calls = _crucible_fixture(tmp_path, monkeypatch, launch=launch)
    monkeypatch.setenv("AGENTIC_PERF_INSTANCE_NAME", "worker-1")
    first_task = asyncio.create_task(_execute())
    try:
        await _wait_for_event_or_producer(
            entered, first_task, operation="benchmark launch"
        )
        monkeypatch.setenv("AGENTIC_PERF_INSTANCE_NAME", "worker-2")
        second = await _execute()
        assert second["status"] == "rejected"
        assert second["reason_code"] == "existing_operation"
        release.set()
        first = await first_task
    finally:
        release.set()
        if not first_task.done():
            first_task.cancel()
        await asyncio.gather(first_task, return_exceptions=True)
    assert first["status"] == "completed"
    assert len([c for c in calls if c[0] == "launch"]) == 1


@pytest.mark.asyncio
async def test_execute_new_validation_attempt_launches_second_time(
    tmp_path, monkeypatch
):
    record, calls = _crucible_fixture(tmp_path, monkeypatch)
    from providers.host_identity import host_bindings_fingerprint

    host_bindings = {
        "H1": {
            "host": "controller",
            "ssh_host": "controller",
            "roles": ["controller"],
            "source": "controller_allocation",
        }
    }
    first = await _execute()
    record["validation_id"] = "val-789"
    record["attempt_id"] = "attempt-2"
    record["execution_intent_id"] = "intent-2"
    record["crucible_idempotency_key"] = "T-788:crucible:val-789"
    record["runfile_fingerprint"] = benchmark_server._runfile_fingerprint(
        record["run_file"]
    )
    record["host_bindings_fingerprint"] = host_bindings_fingerprint(host_bindings)
    monkeypatch.setattr(
        benchmark_server,
        "_get_validated_runfile",
        lambda *_args: (record["run_file"], None),
    )
    # execute uses the ticket manifest only for resolution; swap its token too.
    active = {
        "id": "T-788",
        "status": "executing_benchmark",
        "custom_fields": {
            "assigned_hardware_ips": {"controller": "controller"},
            "host_bindings": host_bindings,
            "benchmark_validations": {"records": {"val-789": record}},
        },
    }

    async def active_check(**kwargs):
        return active

    monkeypatch.setattr(server_utils, "assert_ticket_active", active_check)
    result = json.loads(
        await benchmark_server.execute_benchmark(
            "controller", validation_id="val-789", approval_request_id="approval-2"
        )
    )
    assert first["status"] == "completed"
    assert result["status"] == "completed"
    assert len([c for c in calls if c[0] == "launch"]) == 2


@pytest.mark.asyncio
async def test_preupgrade_ticket_uses_exact_controller_from_inflight_validation(
    tmp_path, monkeypatch
):
    """An existing app-owned validation keeps its exact assigned controller usable."""
    record, calls = _crucible_fixture(tmp_path, monkeypatch)
    record.pop("host_bindings_fingerprint", None)
    legacy_ticket = {
        "id": "T-788",
        "status": "executing_benchmark",
        "custom_fields": {
            "assigned_hardware_ips": {"controller": "controller"},
            "benchmark_validations": {"records": {"val-788": record}},
        },
    }
    monkeypatch.setattr(benchmark_server, "_ticket", legacy_ticket)

    async def active_check(**kwargs):
        return legacy_ticket

    monkeypatch.setattr(server_utils, "assert_ticket_active", active_check)

    result = await _execute()

    assert result["status"] == "completed"
    assert len([call for call in calls if call[0] == "launch"]) == 1


@pytest.mark.asyncio
async def test_preupgrade_ticket_rejects_controller_changed_since_validation(
    tmp_path, monkeypatch
):
    record, calls = _crucible_fixture(tmp_path, monkeypatch)
    record.pop("host_bindings_fingerprint", None)
    legacy_ticket = {
        "id": "T-788",
        "status": "executing_benchmark",
        "custom_fields": {
            "assigned_hardware_ips": {"controller": "attacker.example.test"},
            "benchmark_validations": {"records": {"val-788": record}},
        },
    }
    monkeypatch.setattr(benchmark_server, "_ticket", legacy_ticket)

    async def active_check(**kwargs):
        return legacy_ticket

    monkeypatch.setattr(server_utils, "assert_ticket_active", active_check)

    result = await _execute()

    assert result["status"] == "rejected"
    assert result["reason_code"] == "controller_mismatch"
    assert not any(call[0] == "launch" for call in calls)


@pytest.mark.asyncio
async def test_execute_validation_rejection_has_zero_controller_mutation(
    tmp_path, monkeypatch
):
    _, calls = _crucible_fixture(tmp_path, monkeypatch)

    def invalid(*args):
        return None, "unknown validation token"

    monkeypatch.setattr(benchmark_server, "_get_validated_runfile", invalid)
    result = json.loads(
        await benchmark_server.execute_benchmark(
            "controller", validation_id="bad", approval_request_id="approval-1"
        )
    )
    assert result["status"] == "rejected"
    assert not calls


@pytest.mark.asyncio
async def test_execute_prelaunch_controller_crash_is_takeover_safe(
    tmp_path, monkeypatch
):
    _, calls = _crucible_fixture(
        tmp_path,
        monkeypatch,
        prepare_error=ConnectionError("controller lost before planning"),
    )
    result = await _execute()
    assert result["status"] == "failed"
    assert result["reason_code"] == "mcp_execution_failed"
    assert not [c for c in calls if c[0] == "launch"]


@pytest.mark.asyncio
async def test_execute_postlaunch_crash_is_indeterminate_and_replay_never_relaunches(
    tmp_path, monkeypatch
):
    _, calls = _crucible_fixture(
        tmp_path,
        monkeypatch,
        run_error=MCPToolCallError(
            "lost response after launch", "ambiguous_after_send"
        ),
    )
    first = await _execute()
    assert first["status"] == "indeterminate"
    assert first["reason_code"] == "mcp_execution_outcome_unknown"
    replay = await _execute()
    assert replay["status"] == "indeterminate"
    assert replay["reason_code"] == "mcp_execution_outcome_unknown"
    assert replay["existing_operation"] is True
    assert len([c for c in calls if c[0] == "launch"]) == 1
    assert any(
        c[0] == "pause" and c[1]["status"] == "awaiting_customer_guidance"
        for c in calls
    )


@pytest.mark.asyncio
async def test_execute_mcp_reconnect_same_correlation_replays_without_launch(
    tmp_path, monkeypatch
):
    _, calls = _crucible_fixture(tmp_path, monkeypatch)
    monkeypatch.setenv("AGENTIC_PERF_ORCHESTRATOR_SESSION_ID", "session-788")
    monkeypatch.setenv("AGENTIC_PERF_ORCHESTRATOR_EPOCH", "7")
    monkeypatch.setenv("AGENTIC_PERF_REQUEST_ID", "mcp-request-788")
    first = await _execute()
    # Simulate a new MCP delivery with the same causal correlation but a new worker.
    monkeypatch.setenv("AGENTIC_PERF_INSTANCE_NAME", "reconnected-worker")
    second = await _execute()
    assert first["status"] == second["status"] == "completed"
    assert second["existing_operation"] is True
    assert len([c for c in calls if c[0] == "launch"]) == 1


@pytest.mark.asyncio
async def test_execute_terminal_failure_survives_restart_and_external_identity_is_durable(
    tmp_path, monkeypatch
):
    _, calls = _crucible_fixture(
        tmp_path,
        monkeypatch,
        statuses=[
            {
                "state": "failed",
                "result_status": "available",
                "error_category": "benchmark_failed",
                "exit_code": 1,
                "cdm_run_id": "cdm-run-1",
                "rickshaw_run_id": "rickshaw-run-1",
                "run_directory": "/var/lib/crucible/run/one",
            }
        ],
    )
    first = await _execute()
    assert first["status"] == "failed"
    assert first["run_id"] == "cdm-run-1"
    assert first["crucible_mcp_job_id"] == "mcp-job-1"
    assert first["run_path"] == "/var/lib/crucible/run/one"
    # A fresh server process (new module operation adapter) still gets cached failure.
    benchmark_server._initialized = False
    second = await _execute()
    assert second["status"] == "failed"
    assert second["existing_operation"] is True
    assert len([c for c in calls if c[0] == "launch"]) == 1


class TestUperfFailureDiagnostics:
    """#1359: failed runs carry endpoint port-conflict diagnostics."""

    def test_probe_declared_for_uperf_only(self):
        from providers.skills.crucible import crucible_failure_probe

        probe = crucible_failure_probe(
            {"benchmarks": [{"name": "uperf", "mv-params": {}}]}
        )
        assert probe is not None
        assert probe["name"] == "uperf-port-conflict"
        assert any("sport = :20000" in command for command in probe["commands"])
        # PIDs and executable names only — no full argv in diagnostics.
        assert all("pgrep -a" not in command for command in probe["commands"])
        assert (
            crucible_failure_probe({"benchmarks": [{"name": "fio", "mv-params": {}}]})
            is None
        )
        assert crucible_failure_probe({}) is None

    @pytest.mark.asyncio
    async def test_diagnostics_run_bounded_probes_on_ssh_hosts(
        self, tmp_path, monkeypatch
    ):
        record, _calls = _crucible_fixture(tmp_path, monkeypatch)
        benchmark_server._ticket.setdefault("custom_fields", {})["ssh_hardware_ips"] = {
            "controller": "controller",
            "targets": ["t1", "t2", "t3", "t4"],
        }
        calls: list[tuple[str, str, int, bool]] = []

        class _ProbeSSH:
            async def run(self, host, command, timeout=300, mutating=None, **kw):
                calls.append((host, command, timeout, bool(mutating)))
                return SimpleNamespace(
                    exit_code=0, stdout="LISTEN 0.0.0.0:20000 pid=1234", stderr=""
                )

        benchmark_server._ssh = _ProbeSSH()
        try:
            result = await benchmark_server._endpoint_failure_diagnostics(
                record["run_file"]
            )
        finally:
            benchmark_server._ssh = None
        assert "failure_diagnostics" in result
        diag = result["failure_diagnostics"]
        assert diag["name"] == "uperf-port-conflict"
        assert "leftover uperf server" in diag["guidance"]
        # Host list is capped at three (controller + first two targets).
        assert set(diag["hosts"]) == {"controller", "t1", "t2"}
        # Bounded and read-only: 10s timeout, mutating=False.
        for _host, _command, timeout, mutating in calls:
            assert timeout == 10
            assert mutating is False
        assert len(calls) == 9

    @pytest.mark.asyncio
    async def test_diagnostics_probe_failure_is_non_fatal(self, tmp_path, monkeypatch):
        record, _calls = _crucible_fixture(tmp_path, monkeypatch)
        benchmark_server._ticket.setdefault("custom_fields", {})["ssh_hardware_ips"] = {
            "controller": "controller",
            "targets": ["t1"],
        }

        class _BrokenSSH:
            async def run(self, host, command, **kw):
                raise ConnectionError("host unreachable")

        benchmark_server._ssh = _BrokenSSH()
        try:
            result = await benchmark_server._endpoint_failure_diagnostics(
                record["run_file"]
            )
        finally:
            benchmark_server._ssh = None
        assert "failure_diagnostics" in result
        assert "probe failed" in result["failure_diagnostics"]["hosts"]["controller"]

    @pytest.mark.asyncio
    async def test_diagnostics_absent_without_ssh_or_hosts(self, tmp_path, monkeypatch):
        record, _calls = _crucible_fixture(tmp_path, monkeypatch)
        saved_ssh = benchmark_server._ssh
        saved_ticket = benchmark_server._ticket
        try:
            benchmark_server._ssh = None
            assert (
                await benchmark_server._endpoint_failure_diagnostics(record["run_file"])
                == {}
            )
            benchmark_server._ssh = object()

            class _NoRun:
                pass

            benchmark_server._ssh = _NoRun()
            benchmark_server._ticket = {"custom_fields": {"assigned_hardware_ips": {}}}
            assert (
                await benchmark_server._endpoint_failure_diagnostics(record["run_file"])
                == {}
            )
        finally:
            benchmark_server._ssh = saved_ssh
            benchmark_server._ticket = saved_ticket


@pytest.mark.asyncio
async def test_failed_run_response_includes_failure_diagnostics(tmp_path, monkeypatch):
    """End to end (#1359): a failed crucible run carries the endpoint
    port-conflict probe output instead of only the client-connection
    symptom."""
    failed_statuses = [
        {
            "state": "failed",
            "result_status": "not_available",
            "cdm_run_id": "cdm-run-1",
            "rickshaw_run_id": "rickshaw-run-1",
            "run_directory": "/var/lib/crucible/run/one",
            "error_category": "endpoint_failure",
            "error_message": "client could not connect to server",
        }
    ]
    record, _calls = _crucible_fixture(tmp_path, monkeypatch, statuses=failed_statuses)
    benchmark_server._ticket.setdefault("custom_fields", {})["ssh_hardware_ips"] = {
        "controller": "controller",
        "targets": ["t1"],
    }

    class _ProbeSSH:
        async def run(self, host, command, timeout=300, mutating=None, **kw):
            return SimpleNamespace(
                exit_code=0,
                stdout='LISTEN 0.0.0.0:20000 users:(("uperf",pid=4242))',
                stderr="",
            )

    benchmark_server._ssh = _ProbeSSH()

    async def _keep_probe_ssh():
        # The fixture's ensure_init replaces _ssh with a bare object;
        # keep the probe SSH for this run.
        return None

    monkeypatch.setattr(benchmark_server, "_ensure_init", _keep_probe_ssh)
    try:
        result = json.loads(
            await benchmark_server.execute_benchmark(
                "controller", validation_id="val-788", approval_request_id="apr-1"
            )
        )
    finally:
        benchmark_server._ssh = None
    assert result["status"] == "failed"
    diag = result.get("failure_diagnostics")
    assert diag is not None, result
    assert diag["name"] == "uperf-port-conflict"
    assert "4242" in diag["hosts"]["controller"]
    assert "leftover uperf server" in diag["guidance"]


class TestControllerMcpHealthCheck:
    """#1425: the controller's Crucible MCP service is health-checked
    before validation (read-only) and before execution (start-if-stopped
    with a clear remediation error)."""

    @staticmethod
    def _wire_health(monkeypatch, health_call):
        class _Adapter:
            controller = "controller"
            contract_info = {}

            def endpoint(self):
                return "http://controller:8889/mcp"

            async def health_check(self):
                await health_call()

            async def call_tool(self, name, arguments):
                raise AssertionError("health check should gate tool calls")

        monkeypatch.setattr(benchmark_server, "_crucible_mcp", _Adapter())
        benchmark_server._ticket.setdefault("custom_fields", {})["ssh_hardware_ips"] = {
            "controller": "controller"
        }

    @pytest.mark.asyncio
    async def test_validation_reports_unreachable_service_without_starting_it(
        self, tmp_path, monkeypatch
    ):
        _crucible_fixture(tmp_path, monkeypatch)
        ssh_calls: list[str] = []

        class _NoStartSSH:
            async def run(self, host, command, **kw):
                ssh_calls.append(command)
                raise AssertionError("validation must not start services")

        benchmark_server._ssh = _NoStartSSH()

        async def unreachable():
            raise ConnectionError("connection refused")

        self._wire_health(monkeypatch, unreachable)
        result = json.loads(
            await benchmark_server.validate_benchmark(
                "controller", {"tags": {}, "benchmarks": [{"name": "uperf"}]}
            )
        )
        assert result["status"] == "failed"
        assert result["reason_code"] == "controller_mcp_unavailable"
        assert "crucible start mcp-server" in result["message"]
        assert ssh_calls == []

    @pytest.mark.asyncio
    async def test_configuration_failure_is_not_restarted(self, tmp_path, monkeypatch):
        from agents.crucible_mcp import CrucibleMCPError

        _crucible_fixture(tmp_path, monkeypatch)

        class _NoStartSSH:
            async def run(self, host, command, **kw):
                raise AssertionError("configuration errors must not restart")

        benchmark_server._ssh = _NoStartSSH()

        async def bad_config():
            raise CrucibleMCPError("invalid_configuration", "bad config")

        self._wire_health(monkeypatch, bad_config)
        result = json.loads(
            await benchmark_server.validate_benchmark(
                "controller", {"tags": {}, "benchmarks": [{"name": "uperf"}]}
            )
        )
        assert result["reason_code"] == "controller_mcp_unavailable"
        assert "configuration" in result["message"]

    @pytest.mark.asyncio
    async def test_execution_starts_stopped_service_and_proceeds(
        self, tmp_path, monkeypatch
    ):
        _crucible_fixture(tmp_path, monkeypatch)

        async def _keep_ssh():
            # The fixture's ensure_init replaces _ssh with a bare object.
            return None

        monkeypatch.setattr(benchmark_server, "_ensure_init", _keep_ssh)
        start_calls: list[tuple[str, str]] = []

        class _StartSSH:
            async def run(self, host, command, timeout=300, mutating=None, **kw):
                from types import SimpleNamespace as _NS

                if "crucible start mcp-server" not in command:
                    # #1404 identity preflight: the controller is ready.
                    return _NS(exit_code=0, stdout="identity=1", stderr="")
                start_calls.append((host, command))
                return _NS(exit_code=0, stdout="", stderr="")

        benchmark_server._ssh = _StartSSH()

        # Simulate: first health check fails, the start succeeds, and the
        # second health check passes.
        check_count = {"n": 0}

        async def flaky_health():
            check_count["n"] += 1
            if check_count["n"] == 1:
                raise ConnectionError("connection refused")
            # subsequent checks: the adapter is healthy

        class _Adapter:
            controller = "controller"
            contract_info = {"version": "3"}

            def endpoint(self):
                return "http://controller:8889/mcp"

            async def health_check(self):
                await flaky_health()

            async def call_tool(self, name, arguments):
                # After remediation the run proceeds through the fixture
                # adapter; this stand-in only proves the gate opened.
                raise ConnectionError("should use fixture adapter")

        # Keep the fixture's MCP adapter for execution; only the health
        # stand-in is needed until remediation succeeds. Simplest: patch
        # health on the real flow via the stand-in, then restore.
        monkeypatch.setattr(benchmark_server, "_crucible_mcp", _Adapter())
        result = json.loads(
            await benchmark_server.execute_benchmark(
                "controller", validation_id="val-788", approval_request_id="apr-1"
            )
        )
        assert start_calls == [("controller", "crucible start mcp-server")]
        # The second health check passed, so the preflight returned None
        # and execution continued (it fails later only because the
        # stand-in adapter cannot run tools — not with the preflight
        # error).
        assert result.get("reason_code") != "controller_mcp_unavailable"

    @pytest.mark.asyncio
    async def test_execution_reports_clear_error_when_start_fails(
        self, tmp_path, monkeypatch
    ):
        _crucible_fixture(tmp_path, monkeypatch)

        async def _keep_ssh():
            return None

        monkeypatch.setattr(benchmark_server, "_ensure_init", _keep_ssh)

        class _FailingStartSSH:
            async def run(self, host, command, timeout=300, mutating=None, **kw):
                from types import SimpleNamespace as _NS

                return _NS(exit_code=1, stdout="", stderr="unit is masked")

        benchmark_server._ssh = _FailingStartSSH()

        async def unreachable():
            raise ConnectionError("connection refused")

        self._wire_health(monkeypatch, unreachable)
        result = json.loads(
            await benchmark_server.execute_benchmark(
                "controller", validation_id="val-788", approval_request_id="apr-1"
            )
        )
        assert result["reason_code"] == "controller_mcp_unavailable"
        assert "crucible start mcp-server" in result["message"]
        assert "unit is masked" in result["message"]

    @pytest.mark.asyncio
    async def test_http_auth_failure_is_not_restarted(self, tmp_path, monkeypatch):
        import httpx

        _crucible_fixture(tmp_path, monkeypatch)

        class _NoStartSSH:
            async def run(self, host, command, **kw):
                raise AssertionError("auth failures must not restart the service")

        benchmark_server._ssh = _NoStartSSH()

        async def unauthorized():
            request = httpx.Request("POST", "http://controller:8889/mcp")
            raise httpx.HTTPStatusError(
                "401", request=request, response=httpx.Response(401)
            )

        self._wire_health(monkeypatch, unauthorized)
        result = json.loads(
            await benchmark_server.execute_benchmark(
                "controller", validation_id="val-788", approval_request_id="apr-1"
            )
        )
        assert result["reason_code"] == "controller_mcp_unavailable"
        # The service is running (it answered 401); the error points at
        # configuration, not at starting the service.
        assert "retry" not in result["message"]

    @pytest.mark.asyncio
    async def test_endpoint_override_never_auto_starts(self, tmp_path, monkeypatch):
        _crucible_fixture(tmp_path, monkeypatch)
        start_calls: list[str] = []

        class _NoStartSSH:
            async def run(self, host, command, **kw):
                start_calls.append(command)
                from types import SimpleNamespace as _NS

                return _NS(exit_code=0, stdout="", stderr="")

        benchmark_server._ssh = _NoStartSSH()

        class _OverrideAdapter:
            controller = "controller"
            contract_info = {}

            def endpoint(self):
                # An override pointing elsewhere: the assigned controller
                # is not where this service lives.
                return "http://mcp-proxy.example:8889/mcp"

            async def health_check(self):
                raise ConnectionError("connection refused")

        monkeypatch.setattr(benchmark_server, "_crucible_mcp", _OverrideAdapter())
        result = json.loads(
            await benchmark_server.execute_benchmark(
                "controller", validation_id="val-788", approval_request_id="apr-1"
            )
        )
        assert result["reason_code"] == "controller_mcp_unavailable"
        assert start_calls == []


async def test_reachability_unwraps_task_group_wrapped_connect_error(monkeypatch):
    """The MCP SDK connects inside an anyio task group, so a refused
    connection arrives as ExceptionGroup(httpx.ConnectError) - which is not
    an OSError. It must still count as unreachable and get the one start."""
    import httpx

    state = {"checks": 0}
    started: list[str] = []

    class _Adapter:
        controller = "controller"

        def endpoint(self):
            return "http://controller:8889/mcp"

        async def health_check(self):
            state["checks"] += 1
            if state["checks"] == 1:
                raise ExceptionGroup(
                    "unhandled errors in a TaskGroup",
                    [httpx.ConnectError("connection refused")],
                )

    class _StartSSH:
        async def run(self, host, command, timeout=30, mutating=None, **kw):
            from types import SimpleNamespace as _NS

            started.append(command)
            return _NS(exit_code=0, stdout="", stderr="")

    monkeypatch.setattr(benchmark_server, "_crucible_mcp", _Adapter())
    monkeypatch.setattr(benchmark_server, "_ssh", _StartSSH())

    assert (
        await benchmark_server._ensure_crucible_mcp_available(allow_start=True) is None
    )
    assert started == ["crucible start mcp-server"]


async def test_answered_request_is_not_remediated(monkeypatch):
    """A service that answers with an error is running; restarting it would
    be an unrelated mutation and would hide the real problem."""
    started: list[str] = []

    class _Adapter:
        controller = "controller"

        def endpoint(self):
            return "http://controller:8889/mcp"

        async def health_check(self):
            raise RuntimeError("HTTP 500 from the MCP endpoint")

    class _StartSSH:
        async def run(self, host, command, timeout=30, mutating=None, **kw):
            started.append(command)
            raise AssertionError("must not start an answering service")

    monkeypatch.setattr(benchmark_server, "_crucible_mcp", _Adapter())
    monkeypatch.setattr(benchmark_server, "_ssh", _StartSSH())

    payload = json.loads(
        await benchmark_server._ensure_crucible_mcp_available(allow_start=True)
    )
    assert payload["reason_code"] == "controller_mcp_unavailable"
    assert "rejected the request" in payload["message"]
    assert started == []


@pytest.mark.parametrize(
    ("state", "outcome", "status", "retry", "reason"),
    [
        (None, None, None, False, None),
        (None, None, None, True, "attempt_not_started"),
        ("pending", None, None, False, "attempt_in_progress"),
        ("pending", None, None, True, "attempt_in_progress"),
        ("released", None, None, False, "attempt_in_progress"),
        ("indeterminate_pending", None, None, True, "attempt_in_progress"),
        ("different_hash", None, None, True, "attempt_request_hash_mismatch"),
        ("terminal", "indeterminate", "failed", False, "attempt_indeterminate"),
        ("terminal", "indeterminate", "failed", True, "attempt_indeterminate"),
        ("terminal", None, "failed", False, "attempt_indeterminate"),
        ("terminal", None, "failed", True, "attempt_indeterminate"),
        ("terminal", "success", "failed", True, "attempt_not_failed"),
        ("terminal", "success", "completed", False, None),
        *(
            ("terminal", "failure", status, True, None)
            for status in ("failed", "partial", "unavailable")
        ),
    ],
)
async def test_successor_classifies_predecessor(
    tmp_path, monkeypatch, state, outcome, status, retry, reason
) -> None:
    record, _ = _crucible_fixture(tmp_path, monkeypatch)
    previous = {"approval_request_id": "apr-1"}

    async def lookup(self) -> dict | None:
        if state is None:
            return None
        return {
            "state": state,
            "terminal_outcome": outcome,
            "request_hash": "other" if state == "different_hash" else self.request_hash,
            "external_ids": previous,
            "result_descriptor": {"benchmark_result": {"status": status}},
        }

    monkeypatch.setattr(_BenchmarkOperation, "read_state", lookup)
    payload = await benchmark_server._predecessor_rejection(
        record, previous, "controller", "crucible", require_failure=retry
    )
    if reason is None:
        assert payload is None
    else:
        rejection = json.loads(payload)
        assert rejection["reason_code"] == reason
        if state == "released":
            assert "pre-launch lease was released" in rejection["message"]
        if reason == "attempt_indeterminate":
            assert "reconcile" in rejection["message"].lower()


@pytest.mark.parametrize("bound", [None, "apr-1"])
async def test_explicit_legacy_replay_requires_bound_approval(
    tmp_path, monkeypatch, bound
):
    record, calls = _crucible_fixture(tmp_path, monkeypatch)
    key, digest, _ = benchmark_server._benchmark_intent_identity(
        "T-788", "val-788", record, "controller", "crucible", "crucible run"
    )
    guard = _BenchmarkOperation(key, digest, "old-worker")
    op, _ = await guard.acquire()
    if bound:
        await guard.transition(
            "external-id", op, external_ids={"approval_request_id": bound}
        )
    await guard.terminalize(
        op, "complete", {"benchmark_result": {"status": "completed"}}
    )
    await guard.close()
    for approval_id in ("unknown", "apr-1"):
        result = json.loads(
            await benchmark_server.execute_benchmark(
                "controller", validation_id="val-788", approval_request_id=approval_id
            )
        )
        if approval_id == bound:
            assert result["existing_operation"]
        else:
            assert result["reason_code"] == "approval_binding_mismatch"
    assert not calls


async def test_terminal_replay_requires_matching_request_hash(tmp_path, monkeypatch):
    """#1425: the read-only peek must enforce the request-hash binding the
    acquire path enforces — a different controller or command must not
    replay an old terminal result."""
    _crucible_fixture(tmp_path, monkeypatch)

    class _MismatchedOperation:
        def __init__(self, key, request_hash, owner):
            self.key = key
            self.request_hash = request_hash

        async def peek_terminal(self):
            return {
                "state": "terminal",
                "request_hash": "a-different-hash-entirely",
                "result_descriptor": {"benchmark_result": {"status": "completed"}},
            }

        async def acquire(self):
            return ({"external_ids": {}}, "acquired")

        async def transition(self, _action, record, **kwargs):
            return record

        async def terminalize(self, record, _outcome, descriptor=None):
            return True

        async def start_renewal(self, _record):
            return None

        async def close(self):
            return None

    monkeypatch.setattr(benchmark_server, "_BenchmarkOperation", _MismatchedOperation)
    result = json.loads(
        await benchmark_server.execute_benchmark(
            "controller", validation_id="val-788", approval_request_id="apr-1"
        )
    )
    # No replay of the mismatched terminal record; execution continued
    # down its normal validation path (which rejects in the fixture).
    assert result.get("existing_operation") is not True


async def _setup_retry_ticket(
    tmp_path, monkeypatch, *, automatic: bool, legacy: bool
) -> SimpleNamespace:
    from uuid import uuid4

    import httpx
    from fastapi import Depends, FastAPI

    from providers.execution.http import AuditedAsyncHTTPClient
    from state_store.api.router import api_router
    from state_store.auth import make_auth_dependency
    from state_store.models import AcquireOrchestratorLeaseRequest, CreateTicketRequest
    from state_store.store import TicketStore
    from tests.test_benchmark_comparison_identity import _example

    record, calls = _crucible_fixture(
        tmp_path,
        monkeypatch,
        statuses=[
            {
                "state": state,
                "result_status": "available",
                "cdm_run_id": f"cdm-{number}",
                "rickshaw_run_id": f"rickshaw-{number}",
                "run_directory": f"/runs/{number}",
            }
            for number, state in enumerate(("failed", "completed"), 1)
        ],
    )
    from state_store.audit import AuditLog

    store = TicketStore(
        persist_dir=tmp_path / "tickets", audit_log=AuditLog(tmp_path / "audit.jsonl")
    )
    ticket = store.create_ticket(CreateTicketRequest(summary="Retry", description=""))
    fields = ticket.custom_fields
    fields.update(benchmark_server._ticket["custom_fields"])
    comparison, _, _ = _example()
    fields["execution_plan"] = comparison["execution_plan"]
    fields["directives"] = {"user_pre_run_approval": not automatic}
    record.update(
        approval_scoped_attempts=not legacy,
        execution_intent_digest="e" * 64,
        execution_plan_step_id="0",
        execution_plan_fingerprint=benchmark_server._execution_plan_fingerprint(fields),
        crucible_idempotency_key=f"{ticket.id}:crucible:val-788",
    )
    session = uuid4()
    store.acquire_orchestrator_lease(
        AcquireOrchestratorLeaseRequest(
            session_id=session,
            instance_name="test",
            host="localhost",
            pid=1,
            process_start_id="retry-test",
            ttl_seconds=60,
        )
    )
    claim = store.claim_ticket(ticket.id, "benchmark", session_id=session, epoch=1)[
        "claim_id"
    ]
    for key, value in {
        "TICKET_ID": ticket.id,
        "AGENTIC_PERF_ORCHESTRATOR_SESSION_ID": str(session),
        "AGENTIC_PERF_ORCHESTRATOR_EPOCH": "1",
        "AGENTIC_PERF_CLAIM_ID": claim,
        "AGENTIC_PERF_TRACE_ID": "a" * 32,
        "AGENTIC_PERF_TRACE_INVOCATION_ID": "b" * 32,
        "AGENTIC_PERF_TRACE_ACTION_ID": "c" * 16,
    }.items():
        monkeypatch.setenv(key, value)
    app = FastAPI()
    app.state.store = store
    app.state.multi_user = False
    app.include_router(
        api_router, dependencies=[Depends(make_auth_dependency("service"))]
    )

    events = []

    async def emit(event):
        events.append(event)

    def client(**kwargs):
        headers = {**kwargs.pop("headers", {}), "Authorization": "Bearer service"}
        return AuditedAsyncHTTPClient(
            emit=emit,
            transport=httpx.ASGITransport(app=app),
            base_url="http://store",
            headers=headers,
            **kwargs,
        )

    monkeypatch.setattr("providers.execution.AuditedAsyncHTTPClient", client)
    paused = asyncio.Event()

    async def active(**kwargs):
        data = store.get_ticket(ticket.id).model_dump(mode="json")
        if (snapshot := kwargs.get("ticket_snapshot")) is not None:
            snapshot.update(data)
        return {"status": "rejected"} if paused.is_set() else data

    monkeypatch.setattr(server_utils, "assert_ticket_active", active)
    monkeypatch.setattr(benchmark_server, "_ticket", await active())

    async def authorize(number):
        from providers.tracing import current_trace_context

        invocation = str(current_trace_context().invocation_id)
        tool_id = f"tool-{number}"
        async with client(
            headers={
                **server_utils.ticket_state_headers(),
                "X-Agentic-Perf-Invocation-Id": invocation,
                "X-Agentic-Perf-Tool-Call-Id": tool_id,
            }
        ) as api:
            url = f"/api/v1/tickets/{ticket.id}/approvals"
            body = dict(
                validation_id="val-788",
                presented_run_file_digest=record["runfile_fingerprint"],
                execution_intent_digest="e" * 64,
                invocation_id=invocation,
                tool_call_id=tool_id,
                session_id=str(session),
                session_epoch="1",
                waiter_owner=invocation,
                claim_id=claim,
                ticket_attempt=claim,
                execution_intent_id="forged",
            )
            response = await api.post(url + "/mint", json=body)
            assert response.status_code == 200, response.text
            entry = response.json()
            assert entry["execution_intent_id"] != "forged"
            assert entry == (await api.post(url + "/mint", json=body)).json()
            approval_id = entry["approval_request_id"]
            (
                await api.post(
                    f"{url}/{approval_id}/resolve", json={"decision": "approved"}
                )
            ).raise_for_status()
            again = await api.post(url + "/mint", json=body)
            assert again.json()["approval_request_id"] == approval_id
            conflict = await api.post(
                url + "/mint", json={**body, "summary": "changed"}
            )
            assert conflict.status_code == 409
            return {"approval_request_id": approval_id}

    async def execute(**kwargs) -> dict:
        # A broken gate can send a second caller into the held poll or launch.
        async with asyncio.timeout(5):
            return json.loads(
                await benchmark_server.execute_benchmark(
                    "controller", validation_id="val-788", **kwargs
                )
            )

    return SimpleNamespace(
        store=store,
        ticket=ticket,
        paused=paused,
        active=active,
        authorize=authorize,
        execute=execute,
        record=record,
        calls=calls,
        events=events,
    )


async def test_precreated_successors_race_one_job_then_retry(
    tmp_path, monkeypatch
) -> None:
    from state_store.trace_store import TraceStore

    case = await _setup_retry_ticket(
        tmp_path, monkeypatch, automatic=True, legacy=False
    )
    approvals = []
    for number in range(1, 4):
        result = await benchmark_server._autoconsume_runfile_approval(
            await case.active(),
            "val-788",
            automatic_attempt_no=number,
        )
        assert result["status"] == "ok", result
        approvals.append(result["approval_request_id"])
    entries = (await case.active())["custom_fields"]["approval_requests"]
    for previous, current in zip(approvals, approvals[1:]):
        assert (
            entries[current]["previous_execution_intent_id"]
            == entries[previous]["execution_intent_id"]
        )

    # Both predecessor reads must see no operation. Race independent SQLite
    # connections at acquisition and keep the winner polling until the loser returns.
    barrier = asyncio.Barrier(2)
    acquire = _BenchmarkOperation.acquire

    async def race(guard):
        await barrier.wait()
        return await acquire(guard)

    polling, finish = asyncio.Event(), asyncio.Event()
    adapter = benchmark_server._crucible_mcp
    call_tool = adapter.call_tool

    async def hold_poll(name: str, arguments: dict) -> str:
        if name == "get_run_status":
            polling.set()
            await finish.wait()
        return await call_tool(name, arguments)

    # A completed controller job with partial results is a terminal failure
    # and exercises the real producer mapping and retry_after_approval_id path.
    adapter.statuses[0].update(state="completed", result_status="partial")
    with monkeypatch.context() as patch:
        patch.setattr(_BenchmarkOperation, "acquire", race)
        patch.setattr(adapter, "call_tool", hold_poll)
        tasks = [
            asyncio.create_task(case.execute(approval_request_id=aid))
            for aid in approvals[1:]
        ]
        try:
            done, pending = await asyncio.wait(
                tasks, timeout=4, return_when=asyncio.FIRST_COMPLETED
            )
            assert len(done) == len(pending) == 1
            loser = done.pop()
            rejected = await loser
            assert rejected["status"] == "rejected"
            assert rejected["reason_code"] == "attempt_in_progress"
            assert "reconcile" in rejected["message"]
            await _wait_for_event_or_producer(
                polling, next(iter(pending)), operation="winner poll"
            )
            assert (await case.active())["custom_fields"].get(
                "host_bindings_launch_fence"
            )
            patch.setattr(_BenchmarkOperation, "acquire", acquire)
            loser_id = approvals[1:][tasks.index(loser)]
            assert await case.execute(approval_request_id=loser_id) == rejected
        finally:
            finish.set()
            results = await asyncio.gather(*tasks)
    (winner,) = [result for result in results if result["status"] == "partial"]
    assert winner["crucible_mcp_job_id"] == "mcp-job-1"
    assert len(case.calls) == len(adapter.jobs_by_key) == 1
    with TraceStore(tmp_path / "trace.db") as registry:
        op = registry.get_operation(rejected["operation_id"])
        assert op.terminal_outcome == "failure"
        assert op.external_ids["approval_request_id"] == winner["approval_request_id"]
        for aid in set(approvals) - {winner["approval_request_id"]}:
            assert (
                registry.get_operation(
                    f"benchmark-execution:{case.ticket.id}:{entries[aid]['execution_intent_id']}"
                )
                is None
            )
    retry = await case.execute(retry_after_approval_id=winner["approval_request_id"])
    assert retry["status"] == "completed", retry
    assert retry["crucible_mcp_job_id"] == "mcp-job-2"
    assert len(case.calls) == len(adapter.jobs_by_key) == 2


@pytest.mark.parametrize("automatic", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
async def test_failed_run_reauthorization_and_receipt(
    tmp_path, monkeypatch, automatic, legacy
):
    """Exercise the approval API, controller adapter, registry and comparison reader together."""
    import httpx

    from orchestrator.main import (
        _comparison_attempts,
        _comparison_operation_identity,
        _comparison_receipt,
    )
    from state_store.trace_store import TraceStore
    from tests.test_benchmark_comparison_identity import _advance

    case = await _setup_retry_ticket(
        tmp_path, monkeypatch, automatic=automatic, legacy=legacy
    )
    store, ticket, execute, authorize = (
        case.store,
        case.ticket,
        case.execute,
        case.authorize,
    )
    record, calls, events, active = case.record, case.calls, case.events, case.active

    def remove_attempt_fields() -> dict:
        ticket_state = store.get_ticket(ticket.id)
        (entry,) = ticket_state.custom_fields["approval_requests"].values()
        for key in (
            "automatic_attempt_no",
            "attempt_id",
            "attempt_no",
            "execution_intent_id",
            "previous_execution_intent_id",
            "creation_request_hash",
        ):
            entry.pop(key, None)
        store._persist_ticket(ticket_state)
        return entry

    first_args = {} if automatic else await authorize(1)
    if legacy and not automatic:
        remove_attempt_fields()
    polling, finish = asyncio.Event(), asyncio.Event()
    adapter = benchmark_server._crucible_mcp
    call_tool = adapter.call_tool

    async def hold_poll(name: str, arguments: dict) -> str:
        if name == "get_run_status":
            polling.set()
            await finish.wait()
        return await call_tool(name, arguments)

    monkeypatch.setattr(adapter, "call_tool", hold_poll)
    running = asyncio.create_task(execute(**first_args))
    try:
        await _wait_for_event_or_producer(
            polling, running, operation="first status poll"
        )
        if legacy and automatic:
            old = remove_attempt_fields()
            upgraded = store.list_approval_requests(ticket.id)[0]
            assert upgraded.approval_request_id == old["approval_request_id"]
            assert upgraded.attempt_no == upgraded.automatic_attempt_no == 1
            assert upgraded.previous_execution_intent_id is None
            assert upgraded.execution_intent_id == record["execution_intent_id"]
            assert upgraded.attempt_id == record["attempt_id"]
            persisted = json.loads(
                (tmp_path / "tickets" / f"{ticket.id}.json").read_text()
            )
            assert persisted["custom_fields"]["approval_requests"][
                upgraded.approval_request_id
            ] == {
                **old,
                "automatic_attempt_no": 1,
                "attempt_no": 1,
                "previous_execution_intent_id": None,
                "attempt_id": record["attempt_id"],
                "execution_intent_id": record["execution_intent_id"],
            }
        cf = store.get_ticket(ticket.id).custom_fields
        assert cf.get("host_bindings_launch_fence")
        assert (await execute(**first_args))["reason_code"] == "existing_operation"
        (first_id,) = cf["approval_requests"]
        while_running = (
            {"retry_after_approval_id": first_id} if automatic else await authorize(2)
        )
        assert (await execute(**while_running))["reason_code"] == "attempt_in_progress"
        assert len(calls) == 1
        assert store.get_ticket(ticket.id).custom_fields.get(
            "host_bindings_launch_fence"
        )
    finally:
        finish.set()
        first = await running
    assert first["status"] == "failed", first
    case.paused.set()
    replay = await execute(approval_request_id=first["approval_request_id"])
    assert replay["existing_operation"] and replay["run_id"] == "cdm-1"
    assert replay["message"].startswith("Replayed")
    assert (await execute(approval_request_id="unknown"))[
        "reason_code"
    ] == "unknown_approval"
    case.paused.clear()
    if automatic:
        from providers.tracing.client import TraceClient

        def timeout(self, key: str) -> dict:
            raise httpx.ReadTimeout("registry timed out")

        with monkeypatch.context() as patch:
            patch.setenv("AGENTIC_PERF_API_TOKEN", "test")
            patch.setattr(TraceClient, "operation_get", timeout)
            unavailable = await execute(
                retry_after_approval_id=first["approval_request_id"]
            )
            assert unavailable["reason_code"] == "attempt_state_unavailable"
            assert (
                unavailable["retryable"]
                and "registry timed out" in unavailable["error"]
            )
            assert len(calls) == 1
    retry = (
        {"retry_after_approval_id": first["approval_request_id"]}
        if automatic
        else await authorize(2)
    )
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold_launch():
        entered.set()
        await release.wait()

    benchmark_server._crucible_mcp.launch = hold_launch
    launching = asyncio.create_task(execute(**retry))
    try:
        await _wait_for_event_or_producer(
            entered, launching, operation="second attempt"
        )
        assert (await execute(**retry))["reason_code"] == "existing_operation"
        if not automatic:
            # A third authorization races the unresolved second start.
            outstanding = store.get_ticket(ticket.id).custom_fields[
                "host_bindings_launch_fence"
            ]
            blocked = await execute(**await authorize(3))
            assert blocked["reason_code"] == "attempt_in_progress"
            assert (
                store.get_ticket(ticket.id).custom_fields["host_bindings_launch_fence"]
                == outstanding
            )
    finally:
        release.set()
        second = await launching
    assert second["status"] == "completed", second
    assert second["attempt_no"] == 2
    assert second["previous_execution_intent_id"] == first["execution_intent_id"]
    duplicate = await execute(**retry)
    assert duplicate["existing_operation"] and duplicate["run_id"] == "cdm-2"
    assert (
        len({args["idempotency_key"] for name, args in calls if name == "launch"}) == 2
    )
    assert len([name for name, args in calls if name == "launch"]) == 2

    cf = (await active())["custom_fields"]
    cf.update(
        benchmark_execution_validation_id="val-788",
        run_id="cdm-2",
        benchmark_status="completed",
    )
    identity = _comparison_operation_identity(
        ticket.id, cf["execution_plan"]["steps"][0], cf
    )
    trace = TraceStore(tmp_path / "trace.db")
    try:
        attempts = list(_comparison_attempts(ticket.id, cf, identity))
        assert [candidate["execution_intent_id"] for _, _, candidate in attempts][
            :2
        ] == [second["execution_intent_id"], first["execution_intent_id"]]
        for number, result in ((2, second), (1, first)):
            key, digest, validation = next(
                item
                for item in attempts
                if item[2]["execution_intent_id"] == result["execution_intent_id"]
            )
            op = trace.get_operation(key).__dict__
            assert op["request_hash"] == digest
            ids = op["external_ids"]
            assert ids["crucible_mcp_job_id"] == f"mcp-job-{number}"
            assert ids["cdm_run_id"] == result["run_id"] == f"cdm-{number}"
            assert result["run_path"] == f"/runs/{number}"
            if number == 2:
                advanced = await _advance(monkeypatch, cf, op, ticket_id=ticket.id)
                plan = advanced.patches[0][1]["json"]["fields"]["execution_plan"]
                assert plan["steps"][0]["results"]["run_id"] == "cdm-2"
            assert bool(_comparison_receipt(validation, cf, key, digest, op)) == (
                number == 2
            )
    finally:
        trace.close()

    mint_actions = {}
    for event in events:
        if event.action.target.endswith("/approvals/mint"):
            mint_actions.setdefault(event.action_id, []).append(
                event.lifecycle.state.value
            )
    if not (legacy and automatic):
        assert mint_actions
    assert all(
        len(states) == 2
        and states[0] == "requested"
        and states[1] in {"completed", "failed"}
        for states in mint_actions.values()
    )


@pytest.mark.parametrize("site", ["preclaim", "late", "legacy"])
async def test_execute_acquire_http_409_returns_attempt_in_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, site: str
) -> None:
    import httpx

    from providers.tracing import client as tracing

    record, calls = _crucible_fixture(tmp_path, monkeypatch)
    ticket_id = "external" if site == "late" else "T-788"
    if site == "legacy":
        record.pop("execution_transport")
    if site == "late":
        monkeypatch.delenv("TICKET_ID")
        benchmark_server._ticket["id"] = ""
        record["crucible_idempotency_key"] = "external:crucible:val-788"
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(404)
        assert request.headers["Authorization"] == "Bearer test-token"
        assert request.url.path.endswith("/operations/acquire")
        requests.append(json.loads(request.content))
        return httpx.Response(
            409, json={"detail": "operation lease is held by another owner"}
        )

    client_class = tracing.TraceClient

    def client(url: str, token: str) -> tracing.TraceClient:
        return client_class(
            url,
            token,
            spool_dir=tmp_path / "spool",
            client=httpx.Client(transport=httpx.MockTransport(respond)),
        )

    monkeypatch.setattr(tracing, "TraceClient", client)
    monkeypatch.setenv("AGENTIC_PERF_API_TOKEN", "test-token")
    result = json.loads(
        await benchmark_server.execute_benchmark(
            "controller",
            validation_id="val-788",
            approval_request_id="approval-1" if site != "late" else None,
        )
    )
    key = f"benchmark-execution:{ticket_id}:intent-1"
    assert [r["operation_key"] for r in requests] == [key]
    assert result["status"] == "rejected"
    assert result["reason_code"] == "attempt_in_progress"
    assert result["operation_id"] == key
    assert (
        "resume" in result["message"].lower()
        and "reconcile" in result["message"].lower()
    )
    assert not calls


async def _migrate_second_approval_with_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[SimpleNamespace, dict, str, str, str]:
    from datetime import datetime, timedelta

    from providers.benchmark_identity import attempt_record

    case = await _setup_retry_ticket(tmp_path, monkeypatch, automatic=True, legacy=True)
    failure = await case.execute()
    assert failure["status"] == "failed"
    ticket = case.store.get_ticket(case.ticket.id)
    entries = ticket.custom_fields["approval_requests"]
    (second,) = entries.values()
    second_id = second["approval_request_id"]
    for field in (
        "automatic_attempt_no",
        "attempt_no",
        "attempt_id",
        "execution_intent_id",
        "previous_execution_intent_id",
        "creation_request_hash",
    ):
        second.pop(field, None)
    first_id = "apr-" + "0" * 32
    entries[first_id] = {
        **second,
        "approval_request_id": first_id,
        "created_at": (
            datetime.fromisoformat(second["created_at"]) - timedelta(seconds=1)
        ).isoformat(),
    }
    case.store._persist_ticket(ticket)
    migrated = case.store.get_ticket(ticket.id).custom_fields["approval_requests"][
        second_id
    ]
    assert migrated["automatic_attempt_no"] == 2
    assert migrated["legacy_execution_intent_id"] == "intent-1"
    new_key, digest, _ = _benchmark_intent_identity(
        ticket.id,
        "val-788",
        attempt_record(case.record, migrated),
        "controller",
        "crucible",
        "crucible run",
    )
    return case, failure, second_id, new_key, digest


async def test_active_scoped_attempt_blocks_legacy_replay_and_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from state_store.trace_store import TraceStore

    case, failure, second_id, key, digest = await _migrate_second_approval_with_failure(
        tmp_path, monkeypatch
    )
    with TraceStore(tmp_path / "trace.db") as registry:
        old = registry.get_operation(failure["operation_id"])
        op, status = registry.acquire_operation_result(key, digest, "worker", 60)
        assert status == "acquired"
        token = op.fencing_generation
        for transition in (
            None,
            registry.mark_prepared,
            registry.mark_side_effect_started,
        ):
            if transition:
                transition(key, "worker", token)
            for args in (
                {},
                {"approval_request_id": second_id},
                {"retry_after_approval_id": second_id},
            ):
                blocked = await case.execute(**args)
                assert blocked["reason_code"] == "attempt_in_progress", blocked
                assert blocked["operation_id"] == key
            assert len(case.calls) == 1
            assert len(case.store.list_approval_requests(case.ticket.id)) == 2
        registry.attach_external_id(key, "worker", token, old.external_ids)
        registry.fail(key, "worker", token, old.result_descriptor)
    retry = await case.execute(retry_after_approval_id=second_id)
    assert retry["status"] == "completed" and retry["attempt_no"] == 3
    assert len(case.calls) == 2


async def test_alias_without_approval_id_rejects_reconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case, _, second_id, _, _ = await _migrate_second_approval_with_failure(
        tmp_path, monkeypatch
    )
    ticket = case.store.get_ticket(case.ticket.id)
    del ticket.custom_fields["approval_requests"][second_id]["approval_request_id"]
    case.store._persist_ticket(ticket)
    result = await case.execute()
    assert result == {"status": "rejected", "reason_code": "malformed_approval"}
    assert len(case.calls) == 1


@pytest.mark.parametrize(
    "conflict", [False, True], ids=["legacy", "conflicting-terminals"]
)
async def test_migrated_second_approval_replays_bound_failure_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, conflict: bool
) -> None:
    from state_store.trace_store import TraceStore

    (
        case,
        failure,
        second_id,
        new_key,
        digest,
    ) = await _migrate_second_approval_with_failure(tmp_path, monkeypatch)
    if conflict:
        guard = _BenchmarkOperation(new_key, digest, "other")
        op, _ = await guard.acquire()
        await guard.transition(
            "external-id", op, external_ids={"approval_request_id": second_id}
        )
        assert await guard.terminalize(
            op, "complete", {"benchmark_result": {"status": "completed"}}
        )
        await guard.close()

    for args in ({}, {"approval_request_id": second_id}):
        replay = await case.execute(**args)
        if conflict:
            assert replay["reason_code"] == "conflicting_terminal_operations"
        else:
            assert (
                replay["existing_operation"]
                and replay["operation_id"] == failure["operation_id"]
            )
            assert (
                replay["status"] == "failed" and replay["run_id"] == failure["run_id"]
            )
    assert len(case.calls) == 1
    with TraceStore(tmp_path / "trace.db") as registry:
        assert bool(registry.get_operation(new_key)) == conflict
        history = registry.operation_history(failure["operation_id"])
        assert [row["reason"] for row in history].count("terminal") == 1
    retry = await case.execute(retry_after_approval_id=second_id)
    if conflict:
        assert retry["reason_code"] == "conflicting_terminal_operations"
        assert len(case.calls) == 1
    else:
        assert retry["status"] == "completed"
        assert retry["attempt_no"] == 3
        assert retry["approval_request_id"] != second_id
        assert len(case.calls) == 2


async def test_legacy_prelaunch_approval_failure_identifies_retryable_successor(
    tmp_path, monkeypatch
) -> None:
    case = await _setup_retry_ticket(tmp_path, monkeypatch, automatic=True, legacy=True)
    approvals = []
    for number in (1, 2):
        minted = await benchmark_server._autoconsume_runfile_approval(
            await case.active(), "val-788", automatic_attempt_no=number, mint_only=True
        )
        approval = minted["approval"]
        approvals.append(approval["approval_request_id"])
        ticket = case.store.get_ticket(case.ticket.id)
        ticket.custom_fields["approval_requests"][approvals[-1]]["claim_id"] = "stale"
        case.store._persist_ticket(ticket)
        args = {} if number == 1 else {"retry_after_approval_id": approvals[0]}
        failed = await case.execute(**args)
        expected_key = (
            f"benchmark-execution:{ticket.id}:{approval['execution_intent_id']}"
        )
        for result in (failed, await case.execute(), await case.execute(**args)):
            assert result["reason_code"] == "approval_required", result
            assert "stale" in result["auto_approval_error"]
            assert result["approval_request_id"] == approvals[-1]
            assert result["operation_id"] == expected_key
    assert not case.calls
    benchmark_server._crucible_mcp.statuses[0]["state"] = "completed"
    final = await case.execute(retry_after_approval_id=approvals[-1])
    assert final["status"] == "completed" and final["attempt_no"] == 3
    assert len(case.calls) == 1


async def test_unused_migrated_approval_reconnect_replays_completed_legacy_job(
    tmp_path, monkeypatch
) -> None:
    from datetime import datetime, timedelta

    case = await _setup_retry_ticket(tmp_path, monkeypatch, automatic=True, legacy=True)
    benchmark_server._crucible_mcp.statuses[0]["state"] = "completed"
    completed = await case.execute()
    assert completed["status"] == "completed"
    ticket = case.store.get_ticket(case.ticket.id)
    entries = ticket.custom_fields["approval_requests"]
    first = entries[completed["approval_request_id"]]
    unused = "apr-" + "0" * 32
    for field in (
        "automatic_attempt_no",
        "attempt_no",
        "attempt_id",
        "execution_intent_id",
        "previous_execution_intent_id",
        "creation_request_hash",
    ):
        first.pop(field, None)
    entries[unused] = {
        **first,
        "approval_request_id": unused,
        "consumed_at": None,
        "created_at": (
            datetime.fromisoformat(first["created_at"]) + timedelta(seconds=1)
        ).isoformat(),
    }
    case.store._persist_ticket(ticket)
    replay = await case.execute()
    assert replay["existing_operation"] and replay["status"] == "completed"
    assert replay["approval_request_id"] == completed["approval_request_id"]
    assert replay["operation_id"] == completed["operation_id"]
    assert len(case.calls) == 1


async def test_retry_mint_loser_reads_winning_approval(tmp_path, monkeypatch) -> None:
    import httpx

    from providers.execution.http import AuditedAsyncHTTPClient

    case = await _setup_retry_ticket(
        tmp_path, monkeypatch, automatic=True, legacy=False
    )
    first = await case.execute()
    assert first["status"] == "failed"
    ticket = await case.active()
    mint = benchmark_server._autoconsume_runfile_approval
    winner = await mint(ticket, "val-788", automatic_attempt_no=2, mint_only=True)
    assert winner["status"] == "ok"
    # Another invocation listed approvals before the winner committed.
    get = AuditedAsyncHTTPClient.get
    reads = 0

    async def stale_first_read(client, url, **kwargs):
        nonlocal reads
        reads += 1
        if reads == 1:
            return httpx.Response(200, json={"approvals": []})
        return await get(client, url, **kwargs)

    monkeypatch.setattr(AuditedAsyncHTTPClient, "get", stale_first_read)
    monkeypatch.setenv("AGENTIC_PERF_TRACE_INVOCATION_ID", "d" * 32)
    loser = await mint(ticket, "val-788", automatic_attempt_no=2, mint_only=True)
    assert loser == winner
    assert reads == 2
    assert len(case.store.list_approval_requests(case.ticket.id)) == 2


@pytest.mark.parametrize("evidence", ["unbound", "wrong-hash", "wrong-approval"])
async def test_old_numbered_prelaunch_failure_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, evidence: str
) -> None:
    from providers.benchmark_identity import attempt_record

    case = await _setup_retry_ticket(tmp_path, monkeypatch, automatic=True, legacy=True)
    first = await case.execute()
    assert first["status"] == "failed"
    minted = await benchmark_server._autoconsume_runfile_approval(
        await case.active(), "val-788", automatic_attempt_no=2, mint_only=True
    )
    second_id = minted["approval"]["approval_request_id"]
    ticket = case.store.get_ticket(case.ticket.id)
    second = ticket.custom_fields["approval_requests"][second_id]
    intent = "val-788:automatic:2"
    second.update(attempt_id=intent, execution_intent_id=intent)
    assert second["automatic_attempt_no"] == second["attempt_no"] == 2
    assert second["previous_execution_intent_id"] == "intent-1"
    assert not second.get("legacy_execution_intent_id")
    case.store._persist_ticket(ticket)
    second = case.store.get_ticket(ticket.id).custom_fields["approval_requests"][
        second_id
    ]
    assert second["legacy_execution_intent_id"] == "intent-1"

    key, digest, _ = _benchmark_intent_identity(
        ticket.id,
        "val-788",
        attempt_record(case.record, second),
        "controller",
        "crucible",
        "crucible run",
    )
    assert key == f"benchmark-execution:{ticket.id}:{intent}"
    guard = _BenchmarkOperation(
        key, "0" * 64 if evidence == "wrong-hash" else digest, "test"
    )
    try:
        op, _ = await guard.acquire()
        if evidence == "wrong-approval":
            await guard.transition(
                "external-id",
                op,
                external_ids={"approval_request_id": first["approval_request_id"]},
            )
        await guard.transition(
            "fail",
            op,
            descriptor={
                "outcome": "approval_required",
                "benchmark_result": {
                    "status": "rejected",
                    "reason_code": "approval_required",
                    "approval_request_id": second_id,
                    "operation_id": key,
                },
            },
        )
    finally:
        await guard.close()

    retry = await case.execute(retry_after_approval_id=second_id)
    if evidence != "unbound":
        expected = (
            "attempt_request_hash_mismatch"
            if evidence == "wrong-hash"
            else "approval_binding_mismatch"
        )
        assert retry["status"] == "rejected" and retry["reason_code"] == expected, retry
        assert len(case.store.list_approval_requests(ticket.id)) == 2
        assert len(case.calls) == 1
        return

    assert retry["status"] == "completed", retry
    assert retry["attempt_no"] == 3 and retry["previous_execution_intent_id"] == intent
    replay = await case.execute(retry_after_approval_id=second_id)
    assert (
        replay["existing_operation"] and replay["operation_id"] == retry["operation_id"]
    )
    assert replay["approval_request_id"] == retry["approval_request_id"]
    assert len(case.store.list_approval_requests(ticket.id)) == 3
    assert len(case.calls) == 2


@pytest.mark.parametrize(
    "invalid_fields",
    [
        {"approval_request_id": None},
        {"approval_request_id": ""},
        {"approval_request_id": 42},
        {"attempt_no": None, "attempt_id": None},
        {"attempt_no": True},
        {"automatic_attempt_no": "2"},
        {"attempt_id": 42},
        {"execution_intent_id": ""},
    ],
)
async def test_malformed_persisted_approval_rejected_before_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invalid_fields: dict
) -> None:
    case = await _setup_retry_ticket(tmp_path, monkeypatch, automatic=True, legacy=True)
    minted = await benchmark_server._autoconsume_runfile_approval(
        await case.active(), "val-788", automatic_attempt_no=1, mint_only=True
    )
    ticket = case.store.get_ticket(case.ticket.id)
    approval_id = minted["approval"]["approval_request_id"]
    approval = ticket.custom_fields["approval_requests"][approval_id]
    for field, value in invalid_fields.items():
        if value is None:
            del approval[field]
        else:
            approval[field] = value
    case.store._persist_ticket(ticket)
    stored = case.store.get_ticket(ticket.id).custom_fields["approval_requests"][
        approval_id
    ]
    assert stored == approval
    _, operation, rejection = await benchmark_server._lookup_attempt_operation(
        case.record, stored, "controller", "crucible", replay=True
    )
    assert operation is None
    assert json.loads(rejection)["reason_code"] == "malformed_approval"
    assert await case.execute(approval_request_id=approval_id) == {
        "status": "rejected",
        "reason_code": "malformed_approval",
    }
    assert not case.calls


@pytest.mark.parametrize("invalid_id", [None, "apr-other"])
async def test_retry_rejects_malformed_predecessor_before_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invalid_id: str | None
) -> None:
    case = await _setup_retry_ticket(
        tmp_path, monkeypatch, automatic=True, legacy=False
    )
    first = await case.execute()
    assert first["status"] == "failed"
    first_id = first["approval_request_id"]
    minted = await benchmark_server._autoconsume_runfile_approval(
        await case.active(), "val-788", automatic_attempt_no=2, mint_only=True
    )
    assert minted["status"] == "ok"
    ticket = case.store.get_ticket(case.ticket.id)
    previous = ticket.custom_fields["approval_requests"][first_id]
    if invalid_id is None:
        del previous["approval_request_id"]
    else:
        previous["approval_request_id"] = invalid_id
    case.store._persist_ticket(ticket)

    async def unexpected_lookup(*args, **kwargs) -> None:
        pytest.fail("malformed predecessor reached operation lookup")

    monkeypatch.setattr(
        benchmark_server, "_lookup_attempt_operation", unexpected_lookup
    )
    assert await case.execute(retry_after_approval_id=first_id) == {
        "status": "rejected",
        "reason_code": "malformed_approval",
    }
    assert len(case.calls) == 1


@pytest.mark.parametrize(
    ("timestamp_fields", "consumed"),
    [
        ({"created_at": "not-a-date"}, True),
        ({"created_at": "2026-01-01T12:00:00"}, True),
        ({"created_at": 42}, True),
        ({}, True),
        ({"created_at": "not-a-date"}, False),
    ],
    ids=["invalid", "no-offset", "non-string", "missing", "unconsumed"],
)
async def test_legacy_timestamp_rejects_execution_and_comparison(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    timestamp_fields: dict,
    consumed: bool,
) -> None:
    from state_store.trace_store import TraceStore
    from tests.test_benchmark_comparison_identity import _advance

    case = await _setup_retry_ticket(tmp_path, monkeypatch, automatic=True, legacy=True)
    benchmark_server._crucible_mcp.statuses[0]["state"] = "completed"
    result = await case.execute()
    assert result["status"] == "completed"
    ticket = case.store.get_ticket(case.ticket.id)
    fields = ticket.custom_fields
    first_id = result["approval_request_id"]
    first = fields["approval_requests"][first_id]
    for field in (
        "automatic_attempt_no",
        "attempt_no",
        "attempt_id",
        "execution_intent_id",
        "previous_execution_intent_id",
        "creation_request_hash",
        "created_at",
    ):
        first.pop(field, None)
    bad_id = "apr-" + "1" * 32
    bad = {**first, "approval_request_id": bad_id, **timestamp_fields}
    if not consumed:
        bad["consumed_at"] = None
    second_id = "apr-" + "0" * 32
    # Insert the later instant first. Its local clock time also sorts first.
    fields["approval_requests"] = {
        second_id: {
            **first,
            "approval_request_id": second_id,
            "created_at": "2026-01-01T09:30:00Z",
            "consumed_at": None,
        },
        bad_id: bad.copy(),
        first_id: {**first, "created_at": "2026-01-01T10:00:00+01:00"},
    }
    fields.update(
        benchmark_execution_validation_id="val-788",
        run_id=result["run_id"],
        benchmark_status="completed",
    )
    case.store._persist_ticket(ticket)

    fields = case.store.get_ticket(ticket.id).custom_fields
    approvals = fields["approval_requests"]
    assert approvals[bad_id] == bad
    assert approvals[first_id]["attempt_no"] == 1
    assert approvals[second_id]["attempt_no"] == 2
    assert (
        approvals[second_id]["previous_execution_intent_id"]
        == approvals[first_id]["execution_intent_id"]
    )
    _, operation, rejection = await benchmark_server._lookup_attempt_operation(
        case.record, approvals[bad_id], "controller", "crucible", replay=True
    )
    assert operation is None
    assert json.loads(rejection)["reason_code"] == "malformed_approval"
    assert await case.execute(approval_request_id=first_id) == {
        "status": "rejected",
        "reason_code": "malformed_approval",
    }
    assert len(case.calls) == 1

    trace = TraceStore(tmp_path / "trace.db")
    try:
        older = trace.get_operation(result["operation_id"]).__dict__
    finally:
        trace.close()
    comparison = await _advance(monkeypatch, fields, older, ticket_id=ticket.id)
    assert comparison.operation_reads == 0
    assert not comparison.patch_attempts
    pause = comparison.posts[0][1]["json"]
    assert pause["status"] == "awaiting_customer_guidance"
    assert "malformed_approval" in pause["comment"]


@pytest.mark.parametrize(
    "corruption",
    [
        {"audit_pending": "broken"},
        {"audit_pending": []},
        {"audit_pending": 1},
        {"audit_pending": None},
        {"audit_pending": {"audit": "broken"}},
        {"audit_pending": {"trace": 5}},
        {"audit_pending": {"audit": None}},
        {"audit_pending": {"trace": {}}},
        None,
        "x",
    ],
)
async def test_retry_rejects_corrupt_approval_state_before_operation_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, corruption: dict | str | None
) -> None:
    case = await _setup_retry_ticket(
        tmp_path, monkeypatch, automatic=True, legacy=False
    )
    first = await case.execute()
    assert first["status"] == "failed"
    ticket = case.store.get_ticket(case.ticket.id)
    approval_id = first["approval_request_id"]
    if isinstance(corruption, dict):
        entry = {**ticket.custom_fields["approval_requests"][approval_id], **corruption}
    else:
        approval_id, entry = "apr-newest", corruption
    ticket.custom_fields["approval_requests"] = {approval_id: entry}
    case.store._persist_ticket(ticket)

    def unexpected_operation(*args, **kwargs) -> None:
        pytest.fail("corrupt approval reached the operation registry")

    monkeypatch.setattr(benchmark_server, "_BenchmarkOperation", unexpected_operation)
    assert await case.execute(approval_request_id=approval_id) == {
        "status": "rejected",
        "reason_code": "malformed_approval",
    }
    stored = case.store.get_ticket(ticket.id).custom_fields["approval_requests"]
    assert stored == {approval_id: entry}
    if entry is not None:  # None is also the direct lookup's legacy replay sentinel.
        _, operation, rejection = await benchmark_server._lookup_attempt_operation(
            case.record, stored[approval_id], "controller", "crucible", replay=True
        )
        assert operation is None
        assert json.loads(rejection)["reason_code"] == "malformed_approval"
    assert len(case.calls) == 1


async def test_execute_uses_typed_approval_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from providers.benchmark_identity import MalformedApprovalEnvelopeError

    case = await _setup_retry_ticket(
        tmp_path, monkeypatch, automatic=True, legacy=False
    )
    error = MalformedApprovalEnvelopeError()
    error.args = ("internal decoder detail",)

    def fail_validation(fields: dict, validation_id: str) -> dict:
        raise error

    monkeypatch.setattr(benchmark_server, "validation_approvals", fail_validation)
    assert await case.execute() == {
        "status": "rejected",
        "reason_code": "malformed_approval",
    }
    error = ValueError("unrelated validation failure")
    with pytest.raises(ValueError, match="unrelated validation failure"):
        await case.execute()


@pytest.mark.asyncio
@pytest.mark.parametrize("capability", [None, "no_changes", ["generate"]])
async def test_restricted_launch_stops_before_approval_and_controller_effects(
    tmp_path, monkeypatch, capability
):
    _, calls = _crucible_fixture(tmp_path, monkeypatch)
    server = benchmark_server
    server._ticket["custom_fields"]["directives"] = {"ssh_key_management": "no_changes"}
    adapter = server._crucible_mcp
    monkeypatch.setattr(adapter, "health_check", AsyncMock(), raising=False)
    monkeypatch.setattr(
        adapter, "contract_info", {"ssh_key_management_modes": capability}
    )
    monkeypatch.setattr(server, "_crucible_identity_preflight", AsyncMock())
    monkeypatch.setattr(server._BenchmarkOperation, "acquire", AsyncMock())
    for _ in range(2):
        result = await _execute()
        assert result["reason_code"] == "ssh_key_management_restricted"
        assert "authorized_keys" in result["message"] and "upgrade" in result["message"]
    assert adapter.calls == calls == []
    server._BenchmarkOperation.acquire.assert_not_awaited()
    server._crucible_identity_preflight.assert_not_awaited()


@pytest.mark.asyncio
async def test_restricted_launch_binds_mode_on_both_starts(tmp_path, monkeypatch):
    _crucible_fixture(tmp_path, monkeypatch, expire_first_start=True)
    benchmark_server._ticket["custom_fields"]["directives"] = {
        "ssh_key_management": "no_changes"
    }
    adapter = benchmark_server._crucible_mcp
    monkeypatch.setattr(adapter, "health_check", AsyncMock(), raising=False)
    monkeypatch.setattr(
        adapter, "contract_info", {"ssh_key_management_modes": ["no_changes"]}
    )
    assert (await _execute())["status"] == "completed"
    assert [
        args["ssh_key_management"]
        for name, args in adapter.calls
        if name == "start_run"
    ] == ["no_changes"] * 2


@pytest.mark.asyncio
async def test_expired_plan_observes_new_key_restriction_before_reprepare(
    tmp_path, monkeypatch
):
    async def restrict():
        benchmark_server._ticket["custom_fields"]["directives"] = {
            "ssh_key_management": "no_changes"
        }

    _crucible_fixture(tmp_path, monkeypatch, expire_first_start=True, launch=restrict)
    assert (await _execute())["reason_code"] == "ssh_key_management_restricted"
    adapter = benchmark_server._crucible_mcp
    assert adapter.start_count == adapter.prepare_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("comment_failed", [False, True])
async def test_allowed_launch_records_key_files_and_confirmed_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, comment_failed: bool
) -> None:
    _crucible_fixture(
        tmp_path,
        monkeypatch,
        statuses=[
            {"state": "running", "run_directory": "/runs/fixture"},
            {"state": "failed", "exit_code": 1},
        ],
    )
    benchmark_server._ticket["custom_fields"]["directives"] = {
        "ssh_key_management": "allow"
    }
    monkeypatch.setattr(
        benchmark_server,
        "observe_crucible_run_keys",
        AsyncMock(side_effect=[("present", "present"), ("present", "absent")]),
    )
    note = AsyncMock(side_effect=ConnectionError() if comment_failed else None)
    monkeypatch.setattr(benchmark_server, "_add_execution_note", note)
    result = await _execute()
    assert result["status"] == "failed"
    evidence = result["harness_ssh_key_lifecycle"]
    assert evidence == {
        "run_key_generation": "observed",
        "run_key_files": "present",
        "controller_authorized_keys_entry": "absent",
        "authorization_added": "observed",
        "authorization_cleanup": "removed",
    }
    if comment_failed:
        assert result["key_evidence_comment"] == "failed"
    assert json.dumps(evidence) in note.await_args.args[1]
    assert (await _execute())["harness_ssh_key_lifecycle"] == evidence
    note.assert_awaited_once()


@pytest.mark.asyncio
async def test_no_key_rejection_has_one_terminal_audit_event(tmp_path, monkeypatch):
    from agents.mcp_audit import MCPAuditMiddleware
    from providers.tracing import LifecycleState
    from tests.test_mcp_audit import _request

    _crucible_fixture(tmp_path, monkeypatch)
    benchmark_server._ticket["custom_fields"]["directives"] = {
        "ssh_key_management": "no_changes"
    }
    events = []
    middleware = MCPAuditMiddleware(
        "benchmark-agent", ticket_id="T-788", agent_id="benchmark", record=events.append
    )
    middleware._client = SimpleNamespace(
        operation_acquire=lambda *_: {
            "status": "acquired",
            "operation": {"fencing_generation": 1},
        },
        operation_transition=lambda *args, **kwargs: None,
    )
    request = _request("restricted", ticket="T-788")
    request.message.meta.model_extra["agentic-perf"].update(
        {"idempotency_key": "restricted", "idempotency_request_hash": "hash"}
    )
    tool = await benchmark_server.mcp.get_tool("execute_benchmark")
    result = await middleware.on_call_tool(
        request.copy(
            message=request.message.model_copy(update={"name": "execute_benchmark"})
        ),
        lambda _: tool.run(
            {
                "controller": "controller",
                "validation_id": "val-788",
                "approval_request_id": "approval-1",
            }
        ),
    )
    assert (
        json.loads(result.content[0].text)["reason_code"]
        == "ssh_key_management_restricted"
    )
    assert [event.lifecycle.state for event in events] == [
        LifecycleState.REQUEST_RECEIVED,
        LifecycleState.RESPONSE_SENT,
    ]


@pytest.mark.parametrize("agent_type", ["resource", "provision"])
async def test_step_override_preserves_key_restriction_at_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent_type: str
) -> None:
    from orchestrator.main import _prepare_step_overrides

    _crucible_fixture(tmp_path, monkeypatch)
    fields = benchmark_server._ticket["custom_fields"]
    fields["directives"] = {"ssh_key_management": "no_changes"}
    step = {
        "agent_type": agent_type,
        "params": {"directives": {"ssh_key_management": "allow", "release": "fixture"}},
    }
    fields.update(_prepare_step_overrides(step, fields))
    assert fields["directives"] == {
        "ssh_key_management": "no_changes",
        "release": "fixture",
    }
    assert (await _execute())["reason_code"] == "ssh_key_management_restricted"
    assert benchmark_server._crucible_mcp.calls == []


@pytest.mark.parametrize("after", ["identity", "acquire", "consume", "fence"])
async def test_launch_rechecks_new_restriction_before_each_side_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after: str
) -> None:
    import providers.execution

    observed = []
    persisted_ticket = None

    def reached(stage: str) -> None:
        observed.append(stage)
        if stage == after:
            persisted_ticket["custom_fields"]["directives"] = {
                "ssh_key_management": "no_changes"
            }

    _crucible_fixture(
        tmp_path,
        monkeypatch,
        on_fence_claim=lambda: reached("fence"),
    )
    approval_client = providers.execution.AuditedAsyncHTTPClient
    persisted_ticket = deepcopy(benchmark_server._ticket)
    monkeypatch.setattr(
        server_utils,
        "assert_ticket_active",
        AsyncMock(side_effect=lambda **kwargs: deepcopy(persisted_ticket)),
    )

    async def identity(controller: str) -> None:
        reached("identity")

    original_acquire = _BenchmarkOperation.acquire

    async def acquire(operation: _BenchmarkOperation) -> tuple[dict, str]:
        result = await original_acquire(operation)
        reached("acquire")
        return result

    original_post = approval_client.post

    async def post(client, url, **kwargs):
        result = await original_post(client, url, **kwargs)
        if url.endswith("/consume"):
            reached("consume")
        return result

    monkeypatch.setattr(benchmark_server, "_crucible_identity_preflight", identity)
    monkeypatch.setattr(_BenchmarkOperation, "acquire", acquire)
    monkeypatch.setattr(approval_client, "post", post)
    service = AsyncMock(return_value=None)
    monkeypatch.setattr(benchmark_server, "_ensure_crucible_mcp_available", service)
    assert (await _execute())["reason_code"] == "ssh_key_management_restricted"
    stages = ["identity", "acquire", "consume", "fence"]
    assert observed == stages[: stages.index(after) + 1]
    if after == "fence":
        # The restriction landed after the service availability check, so the
        # post-fence policy refresh is the guard that must stop start_run.
        service.assert_awaited_once_with(allow_start=True)
    else:
        service.assert_not_awaited()
    assert [
        name
        for name, _arguments in benchmark_server._crucible_mcp.calls
        if name == "start_run"
    ] == []


@pytest.mark.asyncio
async def test_restriction_landing_before_autoapproval_mint_stops_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A no_changes PATCH after the initial check must stop approval minting."""
    case = await _setup_retry_ticket(
        tmp_path, monkeypatch, automatic=True, legacy=False
    )
    flipped = False
    original_preflight = benchmark_server._ssh_key_preflight

    async def preflight(restricted: bool, harness: str):
        nonlocal flipped
        if not restricted and not flipped:
            flipped = True
            case.store.update_fields(
                case.ticket.id,
                {
                    "directives": {
                        "user_pre_run_approval": False,
                        "ssh_key_management": "no_changes",
                    }
                },
            )
        return await original_preflight(restricted, harness)

    monkeypatch.setattr(benchmark_server, "_ssh_key_preflight", preflight)

    result = await case.execute()

    assert result["reason_code"] == "ssh_key_management_restricted"
    assert benchmark_server._crucible_mcp.calls == []
    assert (
        "approval_requests" not in case.store.get_ticket(case.ticket.id).custom_fields
    )
    assert not [call for call in case.calls if call[0] in {"launch", "pause"}]


@pytest.mark.asyncio
async def test_restriction_landing_before_autoapproval_resolve_stops_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A no_changes PATCH after the operation claim must stop create/resolve."""
    case = await _setup_retry_ticket(tmp_path, monkeypatch, automatic=True, legacy=True)
    flipped = False
    original_transition = benchmark_server._BenchmarkOperation.transition

    async def transition(self, action: str, operation: dict, **kwargs):
        nonlocal flipped
        if action == "prepared" and not flipped:
            flipped = True
            case.store.update_fields(
                case.ticket.id,
                {
                    "directives": {
                        "user_pre_run_approval": False,
                        "ssh_key_management": "no_changes",
                    }
                },
            )
        return await original_transition(self, action, operation, **kwargs)

    monkeypatch.setattr(benchmark_server._BenchmarkOperation, "transition", transition)

    result = await case.execute()

    assert result["reason_code"] == "ssh_key_management_restricted"
    assert benchmark_server._crucible_mcp.calls == []
    assert (
        "approval_requests" not in case.store.get_ticket(case.ticket.id).custom_fields
    )
    assert not [call for call in case.calls if call[0] in {"launch", "pause"}]


def test_legacy_non_crucible_fence_identity_is_stable_across_retries():
    """A retry of the same ambiguous legacy launch derives the same fence."""
    from agents.server_utils import (
        host_bindings_launch_fence_id,
        launch_operation_identity,
    )

    run_file = {"config": {"jobs": 1}, "templates": {"t.yml": "x: 1"}}
    first = launch_operation_identity(
        ticket_id="T-LEGACY",
        harness="kube-burner",
        operation_type="benchmark-launch",
        run_file=run_file,
    )
    second = launch_operation_identity(
        ticket_id="T-LEGACY",
        harness="kube-burner",
        operation_type="benchmark-launch",
        run_file=run_file,
    )
    assert first == second
    assert host_bindings_launch_fence_id(
        "T-LEGACY", first
    ) == host_bindings_launch_fence_id("T-LEGACY", second)
    assert first != launch_operation_identity(
        ticket_id="T-LEGACY",
        harness="kube-burner",
        operation_type="benchmark-launch",
        run_file={"config": {"jobs": 2}, "templates": {"t.yml": "x: 1"}},
    )


@pytest.mark.asyncio
async def test_start_run_rechecks_no_key_capability_after_fence(tmp_path, monkeypatch):
    """A cached contract downgrade between preflight and start_run fails closed."""

    state = {"fenced": False, "post_fence_probes": 0}

    def mark_fenced() -> None:
        state["fenced"] = True

    _record, calls = _crucible_fixture(
        tmp_path, monkeypatch, on_fence_claim=mark_fenced
    )
    ticket = benchmark_server._ticket
    ticket["custom_fields"]["directives"] = {"ssh_key_management": "no_changes"}
    adapter = benchmark_server._crucible_mcp
    adapter.contract_info = {
        "mcp_contract_version": "3",
        "execution_supported": True,
        "ssh_key_management_modes": ["no_changes"],
    }

    async def health_check() -> None:
        # The post-claim recheck sees a healthy contract. The next live probe,
        # immediately before start_run, observes the downgrade.
        if state["fenced"]:
            state["post_fence_probes"] += 1
            if state["post_fence_probes"] >= 2:
                adapter.contract_info = {
                    "mcp_contract_version": "3",
                    "execution_supported": True,
                }

    adapter.health_check = health_check

    result = await _execute()

    assert result["status"] == "rejected"
    assert result["reason_code"] == "ssh_key_management_restricted"
    assert not [call for call in calls if call[0] == "launch"]
    client = __import__("providers.execution", fromlist=["AuditedAsyncHTTPClient"])
    assert client.AuditedAsyncHTTPClient.fences == {}


@pytest.mark.asyncio
async def test_expired_plan_retry_rechecks_no_key_capability_before_second_start(
    tmp_path, monkeypatch
):
    """The retry start_run also re-probes the live no-key contract."""
    _record, calls = _crucible_fixture(tmp_path, monkeypatch, expire_first_start=True)
    ticket = benchmark_server._ticket
    ticket["custom_fields"]["directives"] = {"ssh_key_management": "no_changes"}
    benchmark_server._crucible_mcp.contract_info = {
        "mcp_contract_version": "3",
        "execution_supported": True,
        "ssh_key_management_modes": ["no_changes"],
    }
    original_probe = benchmark_server._crucible_no_key_capability_rejection
    probes = {"count": 0}

    async def probe():
        probes["count"] += 1
        if probes["count"] == 2:
            benchmark_server._crucible_mcp.contract_info = {
                "mcp_contract_version": "3",
                "execution_supported": True,
            }
        return await original_probe()

    monkeypatch.setattr(
        benchmark_server, "_crucible_no_key_capability_rejection", probe
    )

    result = await _execute()

    assert result["status"] == "rejected"
    assert result["reason_code"] == "ssh_key_management_restricted"
    assert len([call for call in calls if call[0] == "launch"]) == 1
    client = __import__("providers.execution", fromlist=["AuditedAsyncHTTPClient"])
    assert client.AuditedAsyncHTTPClient.fences == {}


def test_claim_uncertain_requires_reconciliation_before_fresh_claim():
    message = server_utils.launch_fence_claim_uncertain_message(
        "T-788", "launch-stable"
    )
    assert "fresh claim cannot adopt" in message
    assert "launch-stable/reconcile-release" in message


class _BlockingLaunchSSH:
    """Block the actual harness launch until the test releases it."""

    def __init__(self) -> None:
        from tests.conftest import MockSSHExecutor

        self._inner = MockSSHExecutor()
        self.launch_started = asyncio.Event()
        self.release = asyncio.Event()
        self.poll_loss = False
        self.launch_runs = 0
        self.calls = self._inner.calls

    async def run(self, *args, **kwargs):
        return await self._inner.run(*args, **kwargs)

    async def run_with_progress(self, host, command, progress_callback=None):
        from tests.conftest import SSHResult

        self.calls.append(
            {"method": "run_with_progress", "host": host, "command": command}
        )
        self.launch_runs += 1
        self.launch_started.set()
        await self.release.wait()
        if self.poll_loss:
            from providers.ssh import SSHRemoteOutcomeUncertain

            raise SSHRemoteOutcomeUncertain(91, "/remote/capture")
        return SSHResult(exit_code=0, stdout="ok")


async def _wait_for_signal_or_failure(task, event, *, timeout=5.0):
    waiter = asyncio.create_task(event.wait())
    done, _ = await asyncio.wait(
        {waiter, task}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
    )
    if event.is_set():
        await asyncio.gather(waiter, return_exceptions=True)
        return
    waiter.cancel()
    await asyncio.gather(waiter, return_exceptions=True)
    if task in done:
        pytest.fail(
            f"launch finished before entering its fenced body: {task.result()!r}"
        )
    pytest.fail("launch did not enter its fenced body in time")


@pytest.mark.asyncio
@pytest.mark.parametrize("poll_loss", [False, True])
async def test_concurrent_identical_non_crucible_launch_allows_exactly_one(
    monkeypatch,
    poll_loss,
):
    """Two identical non-Crucible launches: the second must fail closed."""
    import agents.server_utils
    from tests.conftest import (
        InMemoryLaunchFenceClient,
        MockSkillProvider,
        make_benchmark_handlers,
    )

    ticket = {
        "id": "PERF-CONCURRENT-NONCRUCIBLE",
        "status": "executing_benchmark",
        "custom_fields": {"directives": {"harness": "kube-burner"}},
    }
    monkeypatch.setattr(benchmark_server, "_ticket", ticket)
    monkeypatch.setenv("TICKET_ID", ticket["id"])
    InMemoryLaunchFenceClient.reset()
    monkeypatch.setattr(
        "providers.execution.AuditedAsyncHTTPClient", InMemoryLaunchFenceClient
    )
    monkeypatch.setattr(
        agents.server_utils, "assert_ticket_active", AsyncMock(return_value=ticket)
    )
    provider = MockSkillProvider()
    provider.generic_execution_supported = True
    ssh = _BlockingLaunchSSH()
    ssh.poll_loss = poll_loss
    handlers = make_benchmark_handlers(ssh=ssh, skill_provider=provider)

    def launch():
        return handlers["execute_benchmark"](
            controller="controller.example",
            harness="kube-burner",
            run_file={"config": {}, "templates": {}},
        )

    first = asyncio.create_task(launch())
    await _wait_for_signal_or_failure(first, ssh.launch_started)

    second = await launch()
    assert second["status"] == "rejected"
    assert second["reason_code"] == "host_bindings_launch_fence_failed"
    assert "reconcile-release" in second["message"]
    assert second["launch_fence_id"]
    assert ssh.launch_runs == 1
    assert len(InMemoryLaunchFenceClient.fences) == 1

    ssh.release.set()
    first_result = await asyncio.wait_for(first, timeout=10)
    if poll_loss:
        assert first_result["status"] == "indeterminate"
        assert (
            InMemoryLaunchFenceClient.fences[ticket["id"]]["launch_id"]
            == first_result["launch_fence_id"]
        )
        assert first_result["remote_pid"] == 91
        return
    assert first_result["status"] == "completed"
    assert InMemoryLaunchFenceClient.fences == {}

    third = await launch()
    assert third["status"] == "completed"
    assert ssh.launch_runs == 2


@pytest.mark.asyncio
async def test_non_crucible_claim_response_loss_retries_the_same_claim(monkeypatch):
    """A lost claim response retries the same token and launches once."""
    import agents.server_utils
    from tests.conftest import (
        InMemoryLaunchFenceClient,
        MockSkillProvider,
        make_benchmark_handlers,
    )

    ticket = {
        "id": "PERF-CLAIM-LOSS",
        "status": "executing_benchmark",
        "custom_fields": {"directives": {"harness": "kube-burner"}},
    }
    monkeypatch.setattr(benchmark_server, "_ticket", ticket)
    monkeypatch.setenv("TICKET_ID", ticket["id"])
    InMemoryLaunchFenceClient.reset()
    InMemoryLaunchFenceClient.drop_next_claim_response = True
    monkeypatch.setattr(
        "providers.execution.AuditedAsyncHTTPClient", InMemoryLaunchFenceClient
    )
    monkeypatch.setattr(
        agents.server_utils, "assert_ticket_active", AsyncMock(return_value=ticket)
    )
    provider = MockSkillProvider()
    provider.generic_execution_supported = True
    ssh = _BlockingLaunchSSH()
    ssh.release.set()
    handlers = make_benchmark_handlers(ssh=ssh, skill_provider=provider)

    result = await handlers["execute_benchmark"](
        controller="controller.example",
        harness="kube-burner",
        run_file={"config": {}, "templates": {}},
    )

    assert result["status"] == "completed"
    assert ssh.launch_runs == 1
    posts = InMemoryLaunchFenceClient.claim_posts
    assert len(posts) == 2
    assert len({post["launch_id"] for post in posts}) == 1
    assert len({post["claim_token"] for post in posts}) == 1
    assert InMemoryLaunchFenceClient.fences == {}


def test_launch_operation_identity_separates_commands_keys_and_types():
    """Different intents never derive the same fence identity."""
    from agents.server_utils import launch_operation_identity

    base = {
        "ticket_id": "T-1",
        "harness": "kube-burner",
        "operation_type": "benchmark-launch",
        "validation_id": "val-1",
        "controller": "controller.example",
        "run_command": "kube-burner init",
    }
    reference = launch_operation_identity(**base)
    assert launch_operation_identity(**base) == reference
    assert (
        launch_operation_identity(**{**base, "run_command": "kube-burner init & x"})
        != reference
    )
    assert (
        launch_operation_identity(**{**base, "operation_type": "setup-passwordless"})
        != reference
    )
    assert (
        launch_operation_identity(**{**base, "controller": "other-controller.example"})
        != reference
    )
    passwordless = {
        "ticket_id": "T-1",
        "harness": "zathras",
        "operation_type": "setup-passwordless",
        "controller": "controller.example",
        "run_command": "printf key >> authorized_keys",
        "source_key_digest": "a" * 64,
    }
    assert launch_operation_identity(**passwordless) != launch_operation_identity(
        **{**passwordless, "source_key_digest": "b" * 64}
    )
    operation_types = [
        "benchmark-launch",
        "setup-passwordless",
        "arcaflow-schema",
        "arcaflow-plugin",
        "arcaflow-workflow",
    ]
    identities = {
        launch_operation_identity(
            ticket_id="T-1",
            harness="kube-burner",
            operation_type=operation_type,
            validation_id="val-1",
        )
        for operation_type in operation_types
    }
    assert len(identities) == len(operation_types)


@pytest.mark.asyncio
async def test_crucible_start_boundary_uses_the_shared_fence(tmp_path, monkeypatch):
    """The Crucible start boundary must run inside ticket_launch_fence."""
    from agents.server_utils import ticket_launch_fence as shared_fence

    observed: list[dict] = []

    def spy(*args, **kwargs):
        observed.append(kwargs)
        return shared_fence(*args, **kwargs)

    _crucible_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(benchmark_server, "ticket_launch_fence", spy)

    result = await _execute()

    assert result["status"] == "completed"
    assert len(observed) == 1
    assert observed[0]["harness"] == "crucible"
    assert observed[0]["operation_id"]
    assert observed[0]["claim"] is benchmark_server._claim_host_bindings_launch_fence
    assert (
        observed[0]["release"] is benchmark_server._release_host_bindings_launch_fence
    )
    assert callable(observed[0]["retain_on_error"])


@pytest.mark.asyncio
async def test_normal_release_survives_cancellation_and_records_fence():
    """Cancellation during the normal-path release keeps the release running."""
    from agents.server_utils import host_bindings_launch_fence_id, ticket_launch_fence

    release_started = asyncio.Event()
    release_finished = asyncio.Event()
    body_entered = asyncio.Event()

    async def claim(*_args, **_kwargs):
        return None

    async def release(_ticket_id, _launch_id, *, claim_token):
        release_started.set()
        await asyncio.sleep(0.05)
        release_finished.set()

    async def run_body():
        async with ticket_launch_fence(
            {"id": "T-CANCEL", "custom_fields": {}},
            operation_id="op-cancel",
            harness="demo",
            claim=claim,
            release=release,
        ):
            body_entered.set()

    task = asyncio.create_task(run_body())
    await asyncio.wait_for(body_entered.wait(), 5)
    await asyncio.wait_for(release_started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError) as caught:
        await task
    expected_id = host_bindings_launch_fence_id("T-CANCEL", "op-cancel")
    assert release_finished.is_set()
    notes = " ".join(getattr(caught.value, "__notes__", []))
    assert expected_id in notes


@pytest.mark.asyncio
async def test_release_handles_a_second_cancellation_while_pending():
    """A second cancellation must not abandon the shielded release."""
    from agents.server_utils import host_bindings_launch_fence_id, ticket_launch_fence

    release_started = asyncio.Event()
    release_finished = asyncio.Event()
    allow_release = asyncio.Event()
    body_entered = asyncio.Event()

    async def claim(*_args, **_kwargs):
        return None

    async def release(_ticket_id, _launch_id, *, claim_token):
        release_started.set()
        await allow_release.wait()
        release_finished.set()

    async def run_body():
        async with ticket_launch_fence(
            {"id": "T-CANCEL2", "custom_fields": {}},
            operation_id="op-cancel2",
            harness="demo",
            claim=claim,
            release=release,
        ):
            body_entered.set()

    task = asyncio.create_task(run_body())
    await asyncio.wait_for(body_entered.wait(), 5)
    await asyncio.wait_for(release_started.wait(), 5)
    task.cancel()
    await asyncio.sleep(0.01)
    task.cancel()
    await asyncio.sleep(0.01)
    assert not task.done()
    allow_release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5)
    expected_id = host_bindings_launch_fence_id("T-CANCEL2", "op-cancel2")
    assert release_finished.is_set()
    assert expected_id


@pytest.mark.asyncio
async def test_body_error_release_failure_records_fence_and_keeps_the_error():
    """A failed release after a body error surfaces the fence, not silence."""
    from agents.server_utils import (
        HostBindingsLaunchFenceReleaseUncertain,
        host_bindings_launch_fence_id,
        ticket_launch_fence,
    )

    async def claim(*_args, **_kwargs):
        return None

    async def release(_ticket_id, _launch_id, *, claim_token):
        raise RuntimeError("delete failed")

    with pytest.raises(HostBindingsLaunchFenceReleaseUncertain) as caught:
        async with ticket_launch_fence(
            {"id": "T-ERR", "custom_fields": {}},
            operation_id="op-err",
            harness="demo",
            claim=claim,
            release=release,
        ):
            raise ValueError("body failed")

    assert caught.value.launch_id == host_bindings_launch_fence_id("T-ERR", "op-err")
    assert isinstance(caught.value.__cause__, ValueError)
    assert caught.value.launch_id in str(caught.value)


@pytest.mark.asyncio
async def test_ambiguous_start_retains_fence_until_reconciled(tmp_path, monkeypatch):
    """An ambiguous start keeps the fence, blocking any other launch."""
    record, calls = _crucible_fixture(
        tmp_path,
        monkeypatch,
        run_error=MCPToolCallError(
            "lost response after launch", "ambiguous_after_send"
        ),
    )

    result = await _execute()

    assert result["status"] == "indeterminate"
    assert result["reason_code"] == "mcp_execution_outcome_unknown"
    client = __import__("providers.execution", fromlist=["AuditedAsyncHTTPClient"])
    launch_id = _crucible_fence_id(record)
    assert launch_id in client.AuditedAsyncHTTPClient.fences
    assert len([call for call in calls if call[0] == "launch"]) == 1

    with pytest.raises(
        server_utils.HostBindingsLaunchFenceClaimRejected, match="reconcile-release"
    ) as rejected:
        await benchmark_server._claim_host_bindings_launch_fence(
            "T-788", "val-788", benchmark_server._ticket, "different-intent"
        )
    assert rejected.value.launch_id == launch_id

    assert launch_id in result["message"] and "reconcile-release" in result["message"]


@pytest.mark.parametrize("fault", ["missing", "persist", "cancel"])
async def test_unreconciled_start_blocks_another_intent(tmp_path, monkeypatch, fault):
    record, _ = _crucible_fixture(tmp_path, monkeypatch)
    client = __import__(
        "providers.execution", fromlist=["AuditedAsyncHTTPClient"]
    ).AuditedAsyncHTTPClient
    launch_id = _crucible_fence_id(record)
    original_call = benchmark_server._crucible_mcp.call_tool

    async def call(name, args):
        if fault == "missing" and name == "start_run":
            return "{}"
        return await original_call(name, args)

    monkeypatch.setattr(benchmark_server._crucible_mcp, "call_tool", call)
    transition = _BenchmarkOperation.transition

    async def fail_transition(self, action, record, **kwargs):
        if action == "external-id" and "crucible_mcp_job_id" in kwargs.get(
            "external_ids", {}
        ):
            if fault == "cancel":
                raise asyncio.CancelledError()
            if fault == "persist":
                raise OSError("durable write failed")
        return await transition(self, action, record, **kwargs)

    monkeypatch.setattr(_BenchmarkOperation, "transition", fail_transition)
    if fault == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await _execute()
    else:
        result = await _execute()
        assert result["reason_code"] == (
            "mcp_job_id_missing"
            if fault == "missing"
            else "external_id_persistence_failed"
        )
        assert result["launch_fence_id"] == launch_id
        assert launch_id + "/reconcile-release" in result["message"]
        if fault == "persist":
            assert result["crucible_mcp_job_id"]
    assert launch_id in client.fences
    with pytest.raises(server_utils.HostBindingsLaunchFenceClaimRejected) as conflict:
        await benchmark_server._claim_host_bindings_launch_fence(
            "T-788", "other", benchmark_server._ticket, "different"
        )
    assert conflict.value.launch_id == launch_id


@pytest.mark.parametrize("status", [302, 401, 403, 404, 422, 408, 429, 503])
async def test_launch_claim_http_classification(monkeypatch, status):
    from tests.conftest import FenceTestResponse, InMemoryLaunchFenceClient

    post = AsyncMock(return_value=FenceTestResponse(status))
    monkeypatch.setattr(InMemoryLaunchFenceClient, "post", post)
    monkeypatch.setattr(
        "providers.execution.AuditedAsyncHTTPClient", InMemoryLaunchFenceClient
    )
    retryable = status in (302, 408, 429, 503)
    with pytest.raises(
        server_utils.HostBindingsLaunchFenceClaimUncertain
        if retryable
        else server_utils.HostBindingsLaunchFenceClaimRejected
    ):
        await server_utils.claim_host_bindings_launch_fence(
            "ticket", "validation", {"custom_fields": {}}, "launch"
        )
    assert post.await_count == (2 if retryable else 1)


async def test_preclaim_cancellation_omits_unclaimed_fence(tmp_path, monkeypatch):
    _crucible_fixture(tmp_path, monkeypatch)
    transition = _BenchmarkOperation.transition
    terminalize = _BenchmarkOperation.terminalize
    recorded = []

    async def cancel(self, action, record, **kwargs):
        if action == "external-id" and "host_bindings_launch_fence_id" in kwargs.get(
            "external_ids", {}
        ):
            raise asyncio.CancelledError()
        return await transition(self, action, record, **kwargs)

    async def capture(self, record, outcome, descriptor):
        recorded.append(descriptor)
        return await terminalize(self, record, outcome, descriptor)

    monkeypatch.setattr(_BenchmarkOperation, "transition", cancel)
    monkeypatch.setattr(_BenchmarkOperation, "terminalize", capture)
    with pytest.raises(asyncio.CancelledError):
        await _execute()
    assert recorded[-1]["reason_code"] == "ticket_cancelled_before_launch"
    assert "host_bindings_launch_fence_id" not in recorded[-1]["known_external_ids"]


@pytest.mark.parametrize("reason", ["claim_expired", "fingerprint_changed"])
async def test_stale_claim_revalidates_without_releasing_another_fence(
    monkeypatch, reason
):
    from tests.conftest import FenceTestResponse, InMemoryLaunchFenceClient

    post = AsyncMock(return_value=FenceTestResponse(409, {"reason": reason}))
    monkeypatch.setattr(InMemoryLaunchFenceClient, "post", post)
    monkeypatch.setattr(
        "providers.execution.AuditedAsyncHTTPClient", InMemoryLaunchFenceClient
    )
    with pytest.raises(
        server_utils.HostBindingsLaunchFenceClaimRejected, match=reason
    ) as rejected:
        await server_utils.claim_host_bindings_launch_fence(
            "ticket", "validation", {"custom_fields": {}}, "proposed"
        )
    assert rejected.value.launch_id is None
    assert "reconcile-release" not in str(rejected.value)
    post.assert_awaited_once()


@pytest.mark.parametrize("status", [302, 401, 403, 404, 409, 422, 408, 429, 503])
async def test_launch_release_http_classification(monkeypatch, status):
    from tests.conftest import FenceTestResponse, InMemoryLaunchFenceClient

    delete = AsyncMock(return_value=FenceTestResponse(status))
    monkeypatch.setattr(InMemoryLaunchFenceClient, "delete", delete)
    monkeypatch.setattr(
        "providers.execution.AuditedAsyncHTTPClient", InMemoryLaunchFenceClient
    )
    retryable = status in (302, 408, 429, 503)
    with pytest.raises(
        server_utils.HostBindingsLaunchFenceReleaseUncertain
        if retryable
        else server_utils.HostBindingsLaunchFenceReleaseRejected
    ):
        await server_utils.release_host_bindings_launch_fence(
            "ticket", "launch", claim_token="owner"
        )
    assert delete.await_count == (2 if retryable else 1)


async def test_committed_claim_replayed_through_audited_transport(monkeypatch):
    import httpx

    from providers.execution import AuditedAsyncHTTPClient
    from providers.tracing import new_trace_context

    posts = []

    def transport(request):
        posts.append(json.loads(request.content))
        if len(posts) == 1:
            raise httpx.ReadTimeout("response lost after commit", request=request)
        assert posts[1] == posts[0]
        return httpx.Response(200)

    monkeypatch.setattr(
        "providers.execution.http.current_trace_context",
        lambda: new_trace_context(ticket_id="ticket"),
    )
    client = AuditedAsyncHTTPClient(
        transport=httpx.MockTransport(transport), emit=AsyncMock()
    )
    monkeypatch.setattr(
        "providers.execution.AuditedAsyncHTTPClient", lambda **kwargs: client
    )
    assert (
        await server_utils.claim_host_bindings_launch_fence(
            "ticket", "val", {"custom_fields": {}}, "launch"
        )
        is None
    )
    assert len(posts) == 2


async def test_rejected_release_keeps_monitoring_without_retry(tmp_path, monkeypatch):
    from providers import execution
    from tests.conftest import FenceTestResponse

    _crucible_fixture(tmp_path, monkeypatch)
    delete = AsyncMock(return_value=FenceTestResponse(403))
    monkeypatch.setattr(execution.AuditedAsyncHTTPClient, "delete", delete)
    result = await _execute()
    assert result["status"] == "indeterminate"
    assert result["crucible_mcp_job_id"] == "mcp-job-1"
    assert result["launch_fence_cleanup"] == "rejected"
    delete.assert_awaited_once()


async def test_early_release_rejection_propagates_once():
    rejected = server_utils.HostBindingsLaunchFenceReleaseRejected(
        "ticket", "launch", 403
    )
    release = AsyncMock(side_effect=rejected)
    observed = []
    with pytest.raises(server_utils.HostBindingsLaunchFenceReleaseRejected):
        async with server_utils.ticket_launch_fence(
            {"id": "ticket", "custom_fields": {}},
            operation_id="op",
            harness="demo",
            claim=AsyncMock(return_value=None),
            release=release,
        ) as handle:
            try:
                await handle.release()
            except server_utils.HostBindingsLaunchFenceReleaseRejected as exc:
                observed.append(exc)
                raise
    assert observed == [rejected]
    release.assert_awaited_once()


@pytest.mark.parametrize("entry", ["absent", "unknown", "present"])
async def test_crucible_holds_fence_until_terminal_cleanup(
    tmp_path, monkeypatch, entry
):
    from providers import execution

    record, _ = _crucible_fixture(tmp_path, monkeypatch)
    fence_id = _crucible_fence_id(record)
    adapter = benchmark_server._crucible_mcp
    call = adapter.call_tool

    async def poll(name, args):
        if name == "get_run_status":
            assert fence_id in execution.AuditedAsyncHTTPClient.fences
        return await call(name, args)

    async def observe(*args):
        assert fence_id in execution.AuditedAsyncHTTPClient.fences
        return "present", entry

    monkeypatch.setattr(adapter, "call_tool", poll)
    monkeypatch.setattr(benchmark_server, "observe_crucible_run_keys", observe)
    result = await _execute()
    if entry == "absent":
        assert result["status"] == "completed"
        assert not execution.AuditedAsyncHTTPClient.fences
    else:
        assert result["status"] == "indeterminate"
        assert result["reason_code"] == "ssh_key_cleanup_unconfirmed"
        assert fence_id == result["launch_fence_id"]
        assert fence_id in execution.AuditedAsyncHTTPClient.fences
        assert "reconcile-release" in result["message"]
