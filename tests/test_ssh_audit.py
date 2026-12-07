"""Regression coverage for bounded, correlated SSH trace metadata."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from providers.ssh import SSHExecutor, SSHNotDispatched, SSHResult
from providers.tracing import LifecycleState, new_trace_context
from state_store.trace_store import TraceStore


class _Process:
    def __init__(
        self, pid: int, returncode: int | None, stdout: bytes = b"", stderr: bytes = b""
    ) -> None:
        self.pid = pid
        self.returncode = returncode
        self.stdin = None
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.stdout.feed_data(stdout)
        self.stderr.feed_data(stderr)
        if returncode is not None:
            self.stdout.feed_eof()
            self.stderr.feed_eof()

    def kill(self) -> None:
        self.returncode = -9
        self.stdout.feed_eof()
        self.stderr.feed_eof()

    async def wait(self) -> int:
        assert self.returncode is not None
        return self.returncode


def test_ssh_trace_is_correlated_and_never_contains_command_secret(
    tmp_path: Path,
) -> None:
    secret = "do-not-persist"
    with TraceStore(tmp_path / "trace.db") as store:
        executor = SSHExecutor(
            trace_context=new_trace_context(ticket_id="PERF-SSH", agent_id="agent"),
            trace_recorder=store,
        )
        executor._trace(
            "ssh",
            LifecycleState.REQUESTED,
            "host.example",
            command_digest=executor._digest(f"echo {secret}"),
            stdin_digest=executor._digest(secret),
        )
        event = store.list_events("PERF-SSH")[0]
        assert event.parent_action_id is None
        assert secret not in event.model_dump_json()
        assert event.attributes["command_digest"]


def test_trace_recorder_failure_blocks_audit_enabled_launch(tmp_path: Path) -> None:
    class BrokenRecorder:
        def record_critical(self, _: object) -> None:
            raise RuntimeError("trace unavailable")

    executor = SSHExecutor(
        trace_context=new_trace_context(ticket_id="PERF-SSH"),
        trace_recorder=BrokenRecorder(),
    )
    try:
        executor._trace("ssh", LifecycleState.REQUESTED, "host")
    except RuntimeError as exc:
        assert "trace unavailable" in str(exc)
    else:  # pragma: no cover - explicit critical persistence guard
        raise AssertionError("critical trace failure must block launch")


async def test_progress_missing_pid_records_closed_failure(tmp_path: Path) -> None:
    events: list[object] = []

    class Recorder:
        def record_critical(self, event: object) -> None:
            events.append(event)

    executor = SSHExecutor(
        trace_context=new_trace_context(ticket_id="PERF-SSH"), trace_recorder=Recorder()
    )
    calls = 0

    async def fake_run(*_: object, **__: object):
        nonlocal calls
        from providers.ssh import SSHResult

        calls += 1
        return SSHResult("/tmp/run\n", "", 0) if calls == 1 else SSHResult("bad", "", 0)

    executor.run = fake_run
    result = await executor.run_with_progress("host", "command")
    assert result.exit_code == 1
    progress = [event for event in events if event.action.phase == "ssh_progress"]
    assert progress[-1].lifecycle.state == LifecycleState.FAILED
    assert progress[-1].attributes["capture_status"] == "missing"


async def test_progress_poll_loss_closes_parent_failure() -> None:
    events: list[object] = []

    class Recorder:
        def record_critical(self, event: object) -> None:
            events.append(event)

    executor = SSHExecutor(
        trace_context=new_trace_context(ticket_id="PERF-SSH"), trace_recorder=Recorder()
    )
    calls = 0

    async def fake_run(*_: object, **__: object):
        nonlocal calls
        from providers.ssh import SSHResult

        calls += 1
        if calls == 1:
            return SSHResult("/tmp/run\n", "", 0)
        if calls == 2:
            return SSHResult("__PID:9\n", "", 0)
        return SSHResult("", "lost", 255)

    executor.run = fake_run
    import asyncio

    original_sleep = asyncio.sleep
    asyncio.sleep = lambda _: original_sleep(0)
    try:
        result = await executor.run_with_progress("host", "command", poll_interval=1)
    finally:
        asyncio.sleep = original_sleep
    assert result.exit_code == 1
    progress = [event for event in events if event.action.phase == "ssh_progress"]
    assert progress[-1].lifecycle.state == LifecycleState.FAILED


async def test_progress_output_collection_failure_closes_parent() -> None:
    events: list[object] = []
    executor = SSHExecutor(
        trace_context=new_trace_context(ticket_id="PERF-SSH"),
        trace_recorder=type(
            "Recorder", (), {"record_critical": lambda _, e: events.append(e)}
        )(),
    )
    from providers.ssh import SSHResult

    replies = iter(
        [
            SSHResult("/tmp/run\n", "", 0),
            SSHResult("__PID:9\n", "", 0),
            SSHResult("", "", 0),
            SSHResult("", "read failed", 255),
        ]
    )

    async def fake_run(*_: object, **__: object):
        return next(replies)

    executor.run = fake_run
    import asyncio

    original = asyncio.sleep
    asyncio.sleep = lambda _: original(0)
    try:
        result = await executor.run_with_progress("host", "command", poll_interval=1)
    finally:
        asyncio.sleep = original
    assert result.exit_code == 255
    assert [e for e in events if e.action.phase == "ssh_progress"][-1].attributes[
        "output_collection_failed"
    ]


async def test_progress_cleanup_failure_closes_parent() -> None:
    events: list[object] = []
    executor = SSHExecutor(
        trace_context=new_trace_context(ticket_id="PERF-SSH"),
        trace_recorder=type(
            "Recorder", (), {"record_critical": lambda _, e: events.append(e)}
        )(),
    )
    from providers.ssh import SSHResult

    replies = iter(
        [
            SSHResult("/tmp/run\n", "", 0),
            SSHResult("__PID:9\n", "", 0),
            SSHResult("", "", 0),
            SSHResult("out", "", 0),
            SSHResult("0", "", 0),
            SSHResult("", "rm failed", 1),
        ]
    )

    async def fake_run(*_: object, **__: object):
        return next(replies)

    executor.run = fake_run
    import asyncio

    original = asyncio.sleep
    asyncio.sleep = lambda _: original(0)
    try:
        result = await executor.run_with_progress("host", "command", poll_interval=1)
    finally:
        asyncio.sleep = original
    assert result.stderr == "rm failed"
    assert [e for e in events if e.action.phase == "ssh_progress"][-1].attributes[
        "cleanup_failed"
    ]


@pytest.mark.asyncio
async def test_progress_mktemp_cancellation_closes_parent() -> None:
    """Cancellation before the capture directory exists still closes progress."""
    events: list[object] = []
    executor = SSHExecutor(
        trace_context=new_trace_context(ticket_id="PERF-SSH"),
        trace_recorder=type(
            "Recorder", (), {"record_critical": lambda _, event: events.append(event)}
        )(),
    )

    async def cancelled(*_: object, **__: object) -> SSHResult:
        raise asyncio.CancelledError

    executor.run = cancelled
    with pytest.raises(asyncio.CancelledError):
        await executor.run_with_progress("host", "command")

    progress = [event for event in events if event.action.phase == "ssh_progress"]
    assert [event.lifecycle.state for event in progress] == [
        LifecycleState.REQUESTED,
        LifecycleState.CANCELLED,
    ]


async def test_progress_callback_failure_has_closed_child_lifecycle() -> None:
    events: list[object] = []
    executor = SSHExecutor(
        trace_context=new_trace_context(ticket_id="PERF-SSH"),
        trace_recorder=type(
            "Recorder", (), {"record_critical": lambda _, event: events.append(event)}
        )(),
    )
    from providers.ssh import SSHResult

    replies = iter(
        [
            SSHResult("/tmp/run\n", "", 0),
            SSHResult("__PID:9\n", "", 0),
            SSHResult("", "", 0),
            SSHResult("progress\n", "", 0),
            SSHResult("output", "", 0),
            SSHResult("3", "", 0),
            SSHResult("", "", 0),
        ]
    )

    async def fake_run(*_: object, **__: object) -> SSHResult:
        return next(replies)

    async def broken_callback(*_: object) -> None:
        raise RuntimeError("callback failure")

    executor.run = fake_run
    import asyncio

    original = asyncio.sleep
    asyncio.sleep = lambda _: original(0)
    try:
        result = await executor.run_with_progress(
            "host", "command", broken_callback, poll_interval=1
        )
    finally:
        asyncio.sleep = original
    assert result.exit_code == 3
    callback = [e for e in events if e.action.phase == "ssh_progress_callback"]
    assert [e.lifecycle.state for e in callback] == [
        LifecycleState.REQUESTED,
        LifecycleState.FAILED,
    ]
    assert callback[0].action_id == callback[1].action_id
    progress = [e for e in events if e.action.phase == "ssh_progress"]
    assert progress[-1].lifecycle.state == LifecycleState.FAILED


@pytest.mark.parametrize("method", ["copy_to", "copy_from"])
@pytest.mark.parametrize(
    ("exit_code", "terminal"),
    [
        (0, LifecycleState.COMPLETED),
        (1, LifecycleState.FAILED),
        (255, LifecycleState.FAILED),
    ],
)
async def test_scp_transfer_audits_success_and_remote_failures(
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    exit_code: int,
    terminal: LifecycleState,
) -> None:
    events: list[object] = []

    class Process:
        pid = 4242
        returncode = exit_code

        async def communicate(self):
            return b"output", b"failure"

    async def spawn(*_args: object, **_kwargs: object) -> Process:
        return Process()

    monkeypatch.setattr("providers.ssh.asyncio.create_subprocess_exec", spawn)
    executor = SSHExecutor(
        trace_context=new_trace_context(ticket_id="PERF-SCP"),
        trace_recorder=type(
            "Recorder", (), {"record_critical": lambda _, event: events.append(event)}
        )(),
    )
    result = await getattr(executor, method)("host", "source", "destination")
    assert result.exit_code == exit_code
    assert [event.lifecycle.state for event in events] == [
        LifecycleState.REQUESTED,
        LifecycleState.LAUNCHED,
        terminal,
    ]
    assert events[-1].attributes["local_pid"] == 4242
    assert "source" not in str(events)
    assert "destination" not in str(events)


async def test_mutating_ssh_fails_closed_without_durable_recorder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def must_not_spawn(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("must not spawn before critical audit readiness")

    monkeypatch.setattr("providers.ssh.asyncio.create_subprocess_exec", must_not_spawn)
    executor = SSHExecutor(trace_context=new_trace_context(ticket_id="PERF-SSH"))
    with pytest.raises(RuntimeError, match="durable trace readiness"):
        await executor.run("host", "touch /mutating", mutating=True)


async def test_unclassified_ticket_ssh_without_recorder_blocks_before_spawn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ticket commands default to mutating until a call site marks read-only."""

    async def must_not_spawn(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("must not spawn before audit readiness")

    monkeypatch.setattr("providers.ssh.asyncio.create_subprocess_exec", must_not_spawn)
    executor = SSHExecutor(trace_context=new_trace_context(ticket_id="PERF-SSH"))
    with pytest.raises(RuntimeError, match="ticket-scoped SSH"):
        await executor.run("host", "mkdir -p /remote/path")

    with pytest.raises(RuntimeError, match="ticket-scoped SSH"):
        await executor.run("host", "echo read-only", mutating=False)


async def test_explicit_no_ticket_read_only_ssh_remains_compatible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """System/no-ticket probes may explicitly remain outside ticket auditing."""

    async def spawn(*_args: object, **_kwargs: object) -> _Process:
        return _Process(22, 0, b"ok")

    monkeypatch.setattr("providers.ssh.asyncio.create_subprocess_exec", spawn)
    assert (await SSHExecutor().run("host", "echo ok", mutating=False)).stdout == "ok"


async def test_ssh_run_is_detached_from_callers_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Automation SSH must not inherit terminal input or request a remote PTY."""
    captured: dict[str, object] = {}

    async def spawn(*args: object, **kwargs: object) -> _Process:
        captured["args"] = args
        captured["kwargs"] = kwargs
        return _Process(123, 0, b"ok")

    monkeypatch.setattr("providers.ssh.asyncio.create_subprocess_exec", spawn)
    result = await SSHExecutor().run("host", "true")

    assert result.exit_code == 0
    assert "-tt" not in captured["args"]
    assert captured["kwargs"]["stdin"] is asyncio.subprocess.DEVNULL


@pytest.mark.parametrize("failure", ["preflight", "readback"])
async def test_qdisc_inspections_record_read_only_and_redact_errors(
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    from agents.provisioning import server
    from providers.redaction import Redactor

    secret = "secret-for-preflight-test"
    redactor = Redactor()
    redactor.register("PERF-SSH", "ssh.password", secret)
    monkeypatch.setattr(server, "get_shared_redactor", lambda: redactor)
    ticket = {
        "id": "PERF-SSH",
        "custom_fields": {"host_bindings": {"H1": {"ssh_host": "host"}}},
    }

    async def active_ticket(ticket_id: str) -> dict:
        return ticket

    monkeypatch.setattr(server, "assert_ticket_active", active_ticket)
    monkeypatch.setattr(server, "_ticket", ticket)
    events: list[object] = []

    failure_output = (
        255,
        b"remote output",
        f"Connection lost {secret} {'x' * 800}tail".encode(),
    )
    responses = iter(
        [(0, b"eth0", b""), failure_output]
        if failure == "preflight"
        else [
            (0, b"eth0", b""),
            (0, b"qdisc fq_codel 0: root", b""),
            (0, b"", b""),
            (255, f"{secret} remote output {'x' * 800}tail".encode(), b""),
        ]
    )

    async def spawn(*_args: object, **_kwargs: object) -> _Process:
        return _Process(23, *next(responses))

    monkeypatch.setattr("providers.ssh.asyncio.create_subprocess_exec", spawn)
    executor = SSHExecutor(
        trace_context=new_trace_context(ticket_id="PERF-SSH"),
        trace_recorder=type(
            "Recorder", (), {"record_critical": lambda _, event: events.append(event)}
        )(),
    )
    monkeypatch.setattr(server, "_initialized", True)
    monkeypatch.setattr(server, "_ssh", executor)
    target = {"host": "host", "interface": "eth0", "qdisc": "fq"}
    if failure == "preflight":
        target["channels"] = 2
    result = json.loads(await server.tune_hosts(targets=[target]))["results"]["host"]
    assert result["status"] == "error"
    requested = [
        event.attributes["resolved_mutating"]
        for event in events
        if event.lifecycle.state == LifecycleState.REQUESTED
    ]
    if failure == "preflight":
        assert result["steps"] == [] and requested == [False, False]
        assert "Connection lost" in result["errors"][0]
    else:
        assert requested == [False, False, True, False]
        tc = result["steps"][0]["tune_tcp"]["tc_qdisc"]
        assert len(tc["output"]) <= 500
    (message,) = result["errors"]
    assert "remote output" in message and len(message) <= 500
    assert secret not in str(result) and "tail" not in str(result)


async def test_sysctl_and_final_verification_reads_are_audited_and_redacted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    from agents.provisioning import server
    from providers.redaction import Redactor
    from tests.conftest import MockSSHExecutor, SSHResult

    secret = "ticket-test-secret"
    redactor = Redactor()
    redactor.register("PERF-SSH", "ssh.password", secret)
    monkeypatch.setattr(server, "get_shared_redactor", lambda: redactor)
    monkeypatch.setattr(server, "_ticket", {"id": "PERF-SSH"})
    remote = secret + "x" * 600
    snapshot = "qdisc mq 8001: root\n" + "\n".join(
        f"qdisc {i}-{remote} 0: parent 8001:{i:x}" for i in range(1, 70)
    )
    ssh = MockSSHExecutor(
        results={
            "sysctl -n": SSHResult(stdout=remote),
            "ethtool -l": SSHResult(
                stdout="Channel parameters for eth0:\n"
                "Pre-set maximums:\nCombined: 16\n"
                "Current hardware settings:\nCombined: 1\n"
            ),
            "tc qdisc show": SSHResult(stdout=snapshot),
            "queues/tx-*": SSHResult(stdout="69"),
            "tc class show": SSHResult(stdout=""),
            "msi_irqs/": SSHResult(stdout="42"),
            "ls /proc/irq/": SSHResult(stdout="42"),
        }
    )
    run = AsyncMock(wraps=ssh.run)
    monkeypatch.setattr(ssh, "run", run)
    monkeypatch.setattr(server, "_ssh", ssh)
    tuned = await server._tune_tcp_one("host", congestion_control="bbr")
    await server._tune_nic_one("host", "eth0", channels=4, coalesce={"rx_usecs": 1})
    # Keep the tuning before/after reads successful, then exercise an error in verification.
    ssh._results["ethtool -c"] = SSHResult(exit_code=1, stdout=remote)
    verified = await server._verify_host_tuning_one(
        "host",
        "eth0",
        {
            "coalesce": {"rx_usecs": 1},
            "mtu": 1500,
            "ip": "192.0.2.1",
            "require_address": True,
        },
    )
    nic = await server._get_nic_state_one("host", "eth0")
    applied = await server._apply_interface_qdisc("host", "eth0", "fq", True)
    assert secret not in str((tuned, verified, nic, applied))
    assert len(tuned["errors"][0]) <= 500
    values = tuned["sysctls"]["net.ipv4.tcp_congestion_control"]
    assert len(values["before"]) <= 500 and len(values["after"]) <= 500
    check = verified["checks"]["qdisc"]
    assert check["ok"] and len(check["tc_output"]) <= 500
    # The unchanged mock readback fails verification, but every parent was targeted.
    assert not applied["ok"] and len(applied["changed_parents"]) == 69
    assert len(applied["before_leaves"]) == 64 and applied["before_leaf_count"] == 69
    for snapshot in (check, nic["qdisc"], applied):
        assert len(snapshot["leaves"]) == 64 and snapshot["leaf_count"] == 69
        assert len(snapshot["effective"]) == 64 and snapshot["effective_count"] == 69
        assert all(len(kind) <= 500 for kind in snapshot["effective"])
    commands = []
    for call in run.await_args_list:
        command = call.args[1]
        commands.append(command)
        if not command.startswith(
            ("sysctl -w ", "ethtool -L ", "ethtool -C ", "tc qdisc replace ")
        ):
            assert call.kwargs.get("mutating") is False, command
    assert commands.count("ethtool -c eth0 2>&1") == 4
    assert commands.count("ethtool -l eth0") == 2
    assert commands.count("ethtool -l eth0 2>&1") == 1
    assert commands.count("ip -o addr show dev eth0 2>/dev/null") == 2
    assert {
        "ip link show dev eth0 2>/dev/null",
        "ip addr show dev eth0 2>/dev/null",
        "cat /proc/irq/42/smp_affinity_list 2>&1",
        "systemctl is-active irqbalance 2>&1",
    } <= set(commands)


@pytest.mark.parametrize("exit_code", [0, 1, 255])
async def test_ssh_run_audits_success_and_remote_failures(
    monkeypatch: pytest.MonkeyPatch, exit_code: int
) -> None:
    """SSH records request, spawn, and exactly one terminal for all RCs."""
    events: list[object] = []

    async def spawn(*_args: object, **_kwargs: object) -> _Process:
        return _Process(17, exit_code, b"visible-output", b"visible-error")

    monkeypatch.setattr("providers.ssh.asyncio.create_subprocess_exec", spawn)
    executor = SSHExecutor(
        trace_context=new_trace_context(ticket_id="PERF-SSH"),
        trace_recorder=type(
            "Recorder", (), {"record_critical": lambda _, event: events.append(event)}
        )(),
    )
    result = await executor.run("host", "command")
    assert result.exit_code == exit_code
    assert [event.lifecycle.state for event in events] == [
        LifecycleState.REQUESTED,
        LifecycleState.LAUNCHED,
        LifecycleState.COMPLETED if exit_code == 0 else LifecycleState.FAILED,
    ]
    assert events[-1].attributes["local_pid"] == 17


async def test_ssh_run_timeout_cancellation_and_launch_failure_are_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Timeout, task cancellation, and spawn errors each close the action."""

    for mode, expected in (
        ("timeout", LifecycleState.TIMED_OUT),
        ("cancel", LifecycleState.CANCELLED),
        ("launch", LifecycleState.FAILED),
    ):
        events: list[object] = []

        async def spawn(*_args: object, **_kwargs: object) -> _Process:
            if mode == "launch":
                raise OSError("spawn failed")
            return _Process(18, None)

        monkeypatch.setattr("providers.ssh.asyncio.create_subprocess_exec", spawn)
        executor = SSHExecutor(
            trace_context=new_trace_context(ticket_id="PERF-SSH"),
            trace_recorder=type(
                "Recorder",
                (),
                {"record_critical": lambda _, event: events.append(event)},
            )(),
        )
        if mode == "timeout":
            assert (await executor.run("host", "command", timeout=0.01)).exit_code == -1
        elif mode == "cancel":
            task = asyncio.create_task(executor.run("host", "command"))
            await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(OSError, match="spawn failed"):
                await executor.run("host", "command")
        assert events[-1].lifecycle.state == expected


@pytest.mark.parametrize("failure", ["pipe setup", "launch receipt"])
async def test_guarded_ssh_waits_for_dispatch_before_running_command(
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    import subprocess

    from providers.ssh import _GuardedProcess

    spawn = subprocess.Popen
    children = []
    fail_setup = True

    class Recorder:
        def record_critical(self, event) -> None:
            if (
                fail_setup
                and failure == "launch receipt"
                and event.lifecycle.state == LifecycleState.LAUNCHED
            ):
                raise RuntimeError("launch receipt failed")

    def local_shell(args, **pipes):
        child = spawn(["sh", "-c", args[-1]], **pipes)
        children.append(child)
        return child

    connect = _GuardedProcess.connect_pipes

    async def setup(proc):
        if fail_setup and failure == "pipe setup":
            raise OSError("pipe setup failed")
        await connect(proc)

    monkeypatch.setattr(subprocess, "Popen", local_shell)
    monkeypatch.setattr(_GuardedProcess, "connect_pipes", setup)
    executor = SSHExecutor(
        trace_context=new_trace_context(ticket_id="PERF-SSH"), trace_recorder=Recorder()
    )
    args = {"guard_dispatch": True, "stdin_data": b"payload"}
    with pytest.raises(SSHNotDispatched, match=f"{failure} failed"):
        await executor.run("host", "echo dispatched && cat", **args)
    assert children[0].returncode is not None and children[0].returncode != 0
    fail_setup = False
    result = await executor.run("host", "echo dispatched && cat", **args)
    assert result.exit_code == 0 and result.stdout == "dispatched\npayload"


@pytest.mark.parametrize("method", ["copy_to", "copy_from"])
@pytest.mark.parametrize("mode", ["timeout", "cancel", "launch"])
async def test_scp_timeout_cancellation_and_launch_failure_are_audited(
    monkeypatch: pytest.MonkeyPatch, method: str, mode: str
) -> None:
    events: list[object] = []

    class Process:
        pid = 19
        returncode = None

        async def communicate(self):
            await asyncio.Event().wait()

        def kill(self) -> None:
            self.returncode = -9

        async def wait(self) -> None:
            return None

    async def spawn(*_args: object, **_kwargs: object) -> Process:
        if mode == "launch":
            raise OSError("spawn failed")
        return Process()

    monkeypatch.setattr("providers.ssh.asyncio.create_subprocess_exec", spawn)
    executor = SSHExecutor(
        trace_context=new_trace_context(ticket_id="PERF-SCP"),
        trace_recorder=type(
            "Recorder", (), {"record_critical": lambda _, event: events.append(event)}
        )(),
    )
    call = getattr(executor, method)
    if mode == "timeout":
        assert (
            await call("host", "source", "destination", timeout=0.01)
        ).exit_code == -1
        expected = LifecycleState.TIMED_OUT
    elif mode == "cancel":
        task = asyncio.create_task(call("host", "source", "destination"))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        expected = LifecycleState.CANCELLED
    else:
        with pytest.raises(OSError, match="spawn failed"):
            await call("host", "source", "destination")
        expected = LifecycleState.FAILED
    assert events[-1].lifecycle.state == expected


async def test_progress_callback_success_retains_progress_ancestor() -> None:
    events: list[object] = []
    executor = SSHExecutor(
        trace_context=new_trace_context(ticket_id="PERF-SSH"),
        trace_recorder=type(
            "Recorder", (), {"record_critical": lambda _, event: events.append(event)}
        )(),
    )
    replies = iter(
        [
            SSHResult("/tmp/run\n", "", 0),
            SSHResult("__PID:9\n", "", 0),
            SSHResult("", "", 0),
            SSHResult("progress\n", "", 0),
            SSHResult("output", "", 0),
            SSHResult("0", "", 0),
            SSHResult("", "", 0),
        ]
    )
    observed: list[str] = []

    async def fake_run(*_: object, **__: object) -> SSHResult:
        return next(replies)

    async def callback(line: str, _: int) -> None:
        observed.append(line)

    executor.run = fake_run
    original_sleep = asyncio.sleep
    asyncio.sleep = lambda _: original_sleep(0)
    try:
        assert (
            await executor.run_with_progress("host", "command", callback, 1)
        ).exit_code == 0
    finally:
        asyncio.sleep = original_sleep
    progress = [event for event in events if event.action.phase == "ssh_progress"]
    callback_events = [
        event for event in events if event.action.phase == "ssh_progress_callback"
    ]
    assert observed == ["progress"]
    assert progress[-1].lifecycle.state == LifecycleState.COMPLETED
    assert [event.lifecycle.state for event in callback_events] == [
        LifecycleState.REQUESTED,
        LifecycleState.COMPLETED,
    ]
    assert callback_events[0].parent_action_id == progress[0].action_id


@pytest.mark.parametrize("failure", ["output", "rc"])
async def test_progress_collection_failures_still_attempt_cleanup(failure: str) -> None:
    """Output and malformed-RC failures both remove the capture directory."""
    executor = SSHExecutor(
        trace_context=new_trace_context(ticket_id="PERF-SSH"),
        trace_recorder=type("Recorder", (), {"record_critical": lambda *_: None})(),
    )
    replies = [
        SSHResult("/tmp/run\n", "", 0),
        SSHResult("__PID:9\n", "", 0),
        SSHResult("", "", 0),
    ]
    if failure == "output":
        replies.extend([SSHResult("", "cannot read", 255), SSHResult("", "", 0)])
    else:
        replies.extend(
            [
                SSHResult("output", "", 0),
                SSHResult("not-an-int", "", 0),
                SSHResult("", "", 0),
            ]
        )
    commands: list[str] = []

    async def fake_run(_host: str, command: str, **_: object) -> SSHResult:
        commands.append(command)
        return replies.pop(0)

    executor.run = fake_run
    original_sleep = asyncio.sleep
    asyncio.sleep = lambda _: original_sleep(0)
    try:
        result = await executor.run_with_progress("host", "command", poll_interval=1)
    finally:
        asyncio.sleep = original_sleep
    assert result.exit_code != 0
    assert "rm -rf /tmp/run" in commands


async def test_progress_post_launch_cancellation_attempts_cleanup() -> None:
    """Cancellation after PID capture has a cancelled parent and cleanup action."""
    events: list[object] = []
    executor = SSHExecutor(
        trace_context=new_trace_context(ticket_id="PERF-SSH"),
        trace_recorder=type(
            "Recorder", (), {"record_critical": lambda _, event: events.append(event)}
        )(),
    )
    replies = iter([SSHResult("/tmp/run\n", "", 0), SSHResult("__PID:9\n", "", 0)])
    commands: list[str] = []

    async def fake_run(_host: str, command: str, **_: object) -> SSHResult:
        commands.append(command)
        if command.startswith("rm -rf"):
            return SSHResult("", "", 0)
        return next(replies)

    async def cancelled(_: float) -> None:
        raise asyncio.CancelledError

    executor.run = fake_run
    original_sleep = asyncio.sleep
    asyncio.sleep = cancelled
    try:
        with pytest.raises(asyncio.CancelledError):
            await executor.run_with_progress("host", "command", poll_interval=1)
    finally:
        asyncio.sleep = original_sleep
    assert "rm -rf /tmp/run" in commands
    progress = [event for event in events if event.action.phase == "ssh_progress"]
    assert progress[-1].lifecycle.state == LifecycleState.CANCELLED


def test_audit_events_never_persist_command_stdin_or_stream_secrets(
    tmp_path: Path,
) -> None:
    """The durable fixture proves all three sensitive values stay out of traces."""
    secret = "audit-secret-must-not-persist"

    async def spawn(*_args: object, **_kwargs: object) -> _Process:
        return _Process(20, 0, f"output {secret}".encode(), f"error {secret}".encode())

    async def exercise() -> None:
        with TraceStore(tmp_path / "trace.db") as store:
            executor = SSHExecutor(
                trace_context=new_trace_context(ticket_id="PERF-SECRET"),
                trace_recorder=store,
            )
            original = asyncio.create_subprocess_exec
            asyncio.create_subprocess_exec = spawn
            try:
                await executor.run("host", f"echo {secret}", stdin_data=secret.encode())
            finally:
                asyncio.create_subprocess_exec = original

    asyncio.run(exercise())
    assert secret.encode() not in (tmp_path / "trace.db").read_bytes()


def test_requested_and_launched_actions_have_one_terminal() -> None:
    """The action lifecycle invariant holds for a concrete SSH operation."""
    events: list[object] = []

    async def spawn(*_args: object, **_kwargs: object) -> _Process:
        return _Process(21, 0)

    async def exercise() -> None:
        executor = SSHExecutor(
            trace_context=new_trace_context(ticket_id="PERF-INVARIANT"),
            trace_recorder=type(
                "Recorder",
                (),
                {"record_critical": lambda _, event: events.append(event)},
            )(),
        )
        original = asyncio.create_subprocess_exec
        asyncio.create_subprocess_exec = spawn
        try:
            await executor.run("host", "command")
        finally:
            asyncio.create_subprocess_exec = original

    asyncio.run(exercise())
    terminal = {
        LifecycleState.COMPLETED,
        LifecycleState.FAILED,
        LifecycleState.TIMED_OUT,
        LifecycleState.CANCELLED,
    }
    actions: dict[str, list[object]] = {}
    for event in events:
        actions.setdefault(event.action_id, []).append(event)
    for lifecycle in actions.values():
        if any(
            event.lifecycle.state in {LifecycleState.REQUESTED, LifecycleState.LAUNCHED}
            for event in lifecycle
        ):
            assert sum(event.lifecycle.state in terminal for event in lifecycle) == 1


@pytest.mark.parametrize(
    "path", ["success", "failure", "exception", "progress", "copy_to", "copy_from"]
)
async def test_provider_logs_exclude_registered_secret(
    path: str, caplog, monkeypatch
) -> None:
    from unittest.mock import Mock

    from providers.redaction import get_shared_redactor

    secret = "log-test-credential"
    ticket = "PERF-LOG-TEST"
    redactor = get_shared_redactor()
    redactor.register(ticket, "ssh.password", secret)
    executor = SSHExecutor(
        trace_context=new_trace_context(ticket_id=ticket), trace_recorder=Mock()
    )
    caplog.set_level("DEBUG", logger="providers.ssh")
    local_spawn = asyncio.create_subprocess_exec

    async def spawn(*args: str, **pipes: object) -> asyncio.subprocess.Process:
        if path == "exception":
            raise OSError(secret)
        return await local_spawn(
            "sh",
            "-c",
            'echo "$1" >&2; exit "$2"',
            "sh",
            secret,
            "1" if path == "failure" else "0",
            **pipes,
        )

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    try:
        if path == "progress":
            replies = iter(["dir", "__PID:17", "", "output", "0"])

            async def run(host: str, command: str, **kwargs: object) -> SSHResult:
                if command.startswith("rm -rf"):
                    raise OSError(secret)
                return SSHResult(next(replies), "", 0)

            monkeypatch.setattr(executor, "run", run)
            await executor.run_with_progress("host", secret, poll_interval=0)
        elif path.startswith("copy_"):
            await getattr(executor, path)("host", secret, secret)
        elif path == "exception":
            with pytest.raises(OSError):
                await executor.run("host", secret)
        else:
            result = await executor.run("host", secret)
            assert result.exit_code == int(path == "failure")
        assert secret not in caplog.text
    finally:
        redactor.deregister_ticket(ticket)


@pytest.mark.parametrize("guarded", [True, False])
async def test_timeout_bounds_drain_with_inherited_pipe(
    monkeypatch, guarded: bool
) -> None:
    import os
    import subprocess

    from providers import ssh

    spawn = subprocess.Popen
    held = []
    children = []

    def hold_pipe(args, **kwargs):
        child = spawn(["sleep", "60"], **kwargs)
        children.append(child)
        # Keep the same write end that a descendant inheriting stdout would own.
        held.append(os.open(f"/proc/{child.pid}/fd/1", os.O_WRONLY))
        return child

    monkeypatch.setattr(subprocess, "Popen", hold_pipe)
    monkeypatch.setattr(ssh, "_DRAIN_TIMEOUT", 0.03)
    task = asyncio.create_task(
        SSHExecutor().run("host", "ignored", guard_dispatch=guarded, timeout=0.05)
    )
    try:
        done, _ = await asyncio.wait([task], timeout=2)
        assert task in done
        assert task.result().exit_code == -1
        assert children[0].poll() is not None
    finally:
        for fd in held:
            os.close(fd)
        await task
