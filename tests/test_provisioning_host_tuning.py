"""Tests for host tuning MCP tools: tune_nic, tune_tcp, pin_irq, verify_host_tuning."""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import shlex
import subprocess
from pathlib import Path
from typing import get_type_hints

import pytest

from agents.ethtool import encode_cpu_mask, parse_ethtool_coalesce, parse_tc_qdisc
from agents.provisioning.server import (
    _HOST_RESULT_BYTES_LIMIT,
    _OFFLOAD_FLAGS,
    _VERIFICATION_AGGREGATE_LIMIT,
    _awk_regex_escape,
    _banned_cpu_mask,
    _cpu_settings_message,
    _device_path,
    _diagnostic_text,
    _effective_cpu_mask,
    _format_cpu_bitmap,
    _free_mq_handle,
    _irqbalance_cpu_command,
    _irqbalance_socket_command,
    _parse_cpu_bitmap,
    _sanitize_host_result,
    _truncate_json_prefix,
    _verification_diagnostic,
    tune_tcp,
)
from tests.conftest import MockSSHExecutor, SSHResult, make_provisioning_handlers

PROC_INTERRUPTS_ONE_QUEUE = """\
  0:         19   IO-APIC    2-edge      timer
 42:      12345   PCI-MSI    0-edge      eno16695np0-TxRx-0
 43:       9999   PCI-MSI    0-edge      eth0-TxRx-0
"""

PROC_INTERRUPTS_TWO_QUEUES = """\
 42:      12345   PCI-MSI    0-edge      eno16695np0-TxRx-0
 43:      12346   PCI-MSI    0-edge      eno16695np0-TxRx-1
"""

# mlx5-style /proc/interrupts: interrupts are named by PCI address, not
# interface name — a plain interface-name substring match finds nothing.
PROC_INTERRUPTS_MLX5 = """\
407:      12345   PCI-MSI-edge      mlx5_comp0@pci:0000:21:00.0
408:      12346   PCI-MSI-edge      mlx5_comp1@pci:0000:21:00.0
"""

ETHTOOL_L_ONE_QUEUE = """\
Channel parameters for eno16695np0:
Pre-set maximums:
Combined:    16
Current hardware settings:
Combined:    1
"""

ETHTOOL_L_MULTI_QUEUE = """\
Channel parameters for eno16695np0:
Pre-set maximums:
Combined:    16
Current hardware settings:
Combined:    4
"""

ETHTOOL_L_RX_TX_ONLY = """\
Channel parameters for eno16695np0:
Pre-set maximums:
RX:          8
TX:          8
Other:       1
Current hardware settings:
RX:          4
TX:          4
Other:       1
"""


# Number of case-variant spellings used by the offload de-dupe regression.
_OFFLOAD_VARIANTS = 64

CPU_TOPOLOGY_READS = (
    "cat /sys/devices/system/cpu/possible",
    "cat /sys/devices/system/cpu/online",
)


def make_handlers(ssh: MockSSHExecutor):
    ssh._results.setdefault("tc qdisc show", SSHResult(stdout="qdisc fq 0: root"))
    for command in CPU_TOPOLOGY_READS:
        ssh._results.setdefault(command, SSHResult(stdout="0-767"))
    ssh._results.setdefault(
        "/proc/sys/kernel/random/boot_id",
        SSHResult(stdout="11111111-1111-1111-1111-111111111111"),
    )
    return make_provisioning_handlers(ssh)


JSON_IRQ_AFFINITY_READBACK = '{"smp":"%s","effective":"%s"}'
JSON_RESET_AFFINITY_READBACK = '{"smp_affinity":"%s","effective_affinity_list":"%s"}'


def _affinity_readback(smp: str, effective: str | None = None) -> str:
    return json.dumps(
        {"smp": smp, "effective": smp if effective is None else effective},
        separators=(",", ":"),
    )


def _reset_affinity_readback(
    smp_affinity: str, effective_affinity_list: str | None = None
) -> str:
    return json.dumps(
        {
            "smp_affinity": smp_affinity,
            "effective_affinity_list": (
                smp_affinity
                if effective_affinity_list is None
                else effective_affinity_list
            ),
        },
        separators=(",", ":"),
    )


def _irq_affinity_line(irq: int, smp: str, effective: str) -> str:
    return (
        json.dumps(
            {"irq": irq, "smp": smp, "effective": effective},
            separators=(",", ":"),
        )
        + "\n"
    )


# ---------------------------------------------------------------------------
# tune_nic
# ---------------------------------------------------------------------------


class TestTuneNic:
    @pytest.mark.asyncio
    async def test_already_correct_channel_count(self):
        ssh = MockSSHExecutor(
            results={"ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE)}
        )
        handlers = make_handlers(ssh)
        result = await handlers["tune_nic"](
            host="10.0.0.1", interface="eno16695np0", channels=1
        )
        assert result["status"] == "ok"
        assert any("already" in a for a in result["applied"])
        # Should NOT have issued ethtool -L
        assert not any("ethtool -L" in c["command"] for c in ssh.calls)

    @pytest.mark.asyncio
    async def test_reduces_channel_count(self):
        ssh = MockSSHExecutor(
            results={
                "ethtool -l": SSHResult(stdout=ETHTOOL_L_MULTI_QUEUE),
                "ethtool -L": SSHResult(stdout="", exit_code=0),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["tune_nic"](
            host="10.0.0.1", interface="eno16695np0", channels=1
        )
        assert result["status"] == "ok"
        assert any("4 → 1" in a for a in result["applied"])

    @pytest.mark.asyncio
    async def test_sets_ring_buffers(self):
        ssh = MockSSHExecutor(
            results={
                "ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE),
                "ethtool -G": SSHResult(stdout="", exit_code=0),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["tune_nic"](
            host="10.0.0.1",
            interface="eno16695np0",
            channels=1,
            ring_rx=4096,
            ring_tx=4096,
        )
        assert result["status"] == "ok"
        assert any("ring" in a for a in result["applied"])
        g_cmd = next(c["command"] for c in ssh.calls if "ethtool -G" in c["command"])
        # ethtool -G needs four separate tokens, not a quoted "rx 4096" pair.
        assert "rx 4096 tx 4096" in g_cmd
        assert "'rx 4096'" not in g_cmd

    @pytest.mark.asyncio
    async def test_negative_ring_buffer_rejected_before_write(self):
        ssh = MockSSHExecutor(
            results={
                "ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE),
                "ethtool -G": SSHResult(stdout="", exit_code=0),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["tune_nic"](
            host="10.0.0.1",
            interface="eno16695np0",
            ring_rx=-1,
        )
        assert result["status"] == "error"
        assert any("non-negative" in e for e in result["errors"])
        assert not any("ethtool -G" in c["command"] for c in ssh.calls)

    @pytest.mark.asyncio
    async def test_non_positive_channels_rejected(self):
        ssh = MockSSHExecutor()
        handlers = make_handlers(ssh)
        result = await handlers["tune_nic"](
            host="10.0.0.1", interface="eno16695np0", channels=0
        )
        assert result["status"] == "error"
        assert any("channels must be a positive integer" in e for e in result["errors"])
        assert not any("ethtool -L" in c["command"] for c in ssh.calls)

    @pytest.mark.asyncio
    async def test_rx_tx_only_channels_idempotent(self):
        """RX/TX-only drivers are compared by sum and not needlessly reset."""
        ssh = MockSSHExecutor(
            results={"ethtool -l": SSHResult(stdout=ETHTOOL_L_RX_TX_ONLY)}
        )
        handlers = make_handlers(ssh)
        result = await handlers["tune_nic"](
            host="10.0.0.1", interface="eno16695np0", channels=8
        )
        assert result["status"] == "ok"
        assert any("already 8" in a for a in result["applied"])
        assert not any("ethtool -L" in c["command"] for c in ssh.calls)

    @pytest.mark.asyncio
    async def test_coalesce_double_negative_string_rejected_cleanly(self):
        """A malformed numeric string raises a handled ValueError, not a crash."""
        ssh = MockSSHExecutor(
            results={"ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE)}
        )
        handlers = make_handlers(ssh)
        result = await handlers["tune_nic"](
            host="10.0.0.1",
            interface="eno16695np0",
            coalesce={"rx_usecs": "--5"},
        )
        assert result["status"] == "error"
        assert any("rx_usecs" in e for e in result["errors"])
        assert not any("ethtool -C" in c["command"] for c in ssh.calls)

    @pytest.mark.asyncio
    async def test_offloads_skipped_when_earlier_stage_failed(self):
        """Do not apply later tuning after a prior stage errored."""
        ssh = MockSSHExecutor(
            results={"ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE)}
        )
        handlers = make_handlers(ssh)
        result = await handlers["tune_nic"](
            host="10.0.0.1",
            interface="eno16695np0",
            ring_rx=-1,
            offloads={"gro": "on"},
        )
        assert result["status"] == "error"
        assert not any("ethtool -K" in c["command"] for c in ssh.calls)

    @pytest.mark.asyncio
    async def test_sets_offloads(self):
        ssh = MockSSHExecutor(
            results={
                "ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE),
                "ethtool -K": SSHResult(stdout="", exit_code=0),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["tune_nic"](
            host="10.0.0.1",
            interface="eno16695np0",
            offloads={"gro": "on", "lro": "off"},
        )
        assert result["status"] == "ok"
        assert any("gro=on" in a for a in result["applied"])

    @pytest.mark.asyncio
    async def test_ethtool_l_failure_returns_error(self):
        ssh = MockSSHExecutor(
            results={
                "ethtool -l": SSHResult(stdout=ETHTOOL_L_MULTI_QUEUE),
                "ethtool -L": SSHResult(stdout="Operation not supported", exit_code=1),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["tune_nic"](
            host="10.0.0.1", interface="eno16695np0", channels=1
        )
        assert result["status"] == "error"
        assert result["errors"]


# ---------------------------------------------------------------------------
# tune_tcp
# ---------------------------------------------------------------------------


TC_MQ_HANDLES = """\
qdisc mq 8001: root
qdisc fq_codel 0: parent 8001:1
qdisc fq_codel 0: parent 8001:2
"""


TC_MQ_FQ = TC_MQ_HANDLES.replace("fq_codel", "fq")


@pytest.mark.parametrize(
    ("handle", "parent", "error"),
    [
        ("10000:", "ffff:fff1", "unrecognized tc qdisc line"),
        ("ffff:10000", "ffff:fff1", "unrecognized tc qdisc line"),
        ("ffff:", "10000:fff1", "invalid hook parent"),
        ("ffff:", "ffff:fffff", "invalid hook parent"),
        ("ffff:", "ffff:00000", "invalid hook parent"),
    ],
)
def test_strict_qdisc_rejects_overlong_classid(
    handle: str, parent: str, error: str
) -> None:
    with pytest.raises(ValueError, match=error):
        parse_tc_qdisc(f"qdisc clsact {handle} parent {parent}", strict=True)


@pytest.mark.parametrize(("root", "major"), [("0:", ""), ("8001:", "8001")])
def test_strict_qdisc_accepts_valid_classids(root: str, major: str) -> None:
    parsed = parse_tc_qdisc(
        f"qdisc mq {root} root\n"
        f"qdisc fq 8001: parent {major}:1\n"
        f"qdisc fq 0: parent {major}:2\n"
        "qdisc clsact ffff: parent ffff:fff1\n"
        "qdisc ingress FFFF:FFFF parent FFFF:FFFF",
        strict=True,
    )
    assert parsed["root_handle"] == root
    assert parsed["leaves"] == [
        {"kind": "fq", "parent": f"{major}:1"},
        {"kind": "fq", "parent": f"{major}:2"},
    ]
    assert parsed["hook_records"] == [
        ["clsact", "ffff:", "ffff:fff1"],
        ["ingress", "ffff:ffff", "ffff:ffff"],
    ]


class TestTuneTcp:
    @pytest.mark.parametrize(
        ("snapshot", "live_count", "exit_code", "error"),
        [
            pytest.param(
                "qdisc fq 8001: root", 2, 0, "expected mq root, saw fq", id="flattened"
            ),
            pytest.param(
                TC_MQ_FQ.replace("qdisc fq 0: parent 8001:2", ""),
                1,
                0,
                "saw 1 mq leaves, expected 2",
                id="lost-queue",
            ),
            pytest.param(
                TC_MQ_FQ + "qdisc fq 0: parent 8001:3",
                3,
                0,
                "saw 3 mq leaves, expected 2",
                id="extra-queue",
            ),
            pytest.param(
                TC_MQ_FQ.replace("8001:2", "8001:3"),
                2,
                0,
                "queue minors 1..2",
                id="wrong-parent",
            ),
            pytest.param(
                TC_MQ_FQ.replace("8001:", "8002:"),
                2,
                0,
                "expected mq 8001:, saw mq 8002:",
                id="wrong-handle",
            ),
            pytest.param(
                TC_MQ_FQ.replace("fq ", "fq_codel ", 1),
                2,
                0,
                "parent 8001:1: expected fq, saw fq_codel",
                id="wrong-kind",
            ),
            pytest.param(
                "unreadable", 2, 0, "unrecognized tc qdisc line", id="malformed"
            ),
            pytest.param(TC_MQ_FQ, 2, 1, "tc qdisc show failed", id="read-error"),
            pytest.param(
                TC_MQ_FQ, None, 0, "TX queue count unavailable", id="missing-live-count"
            ),
            pytest.param(
                TC_MQ_FQ + "qdisc fq 0: parent 10:1",
                2,
                0,
                "unexpected descendants under mq queue parents",
                id="extra-descendant",
            ),
            pytest.param(TC_MQ_FQ, 2, 0, None, id="preserved"),
        ],
    )
    async def test_tune_hosts_verifies_applied_mq_topology(
        self, snapshot: str, live_count: int | None, exit_code: int, error: str | None
    ) -> None:
        host = await self._tune_hosts_with_final_snapshot(
            snapshot, live_count, exit_code
        )
        assert host["steps"][0]["tune_tcp"]["tc_qdisc"]["ok"]
        verify = host["steps"][1]["verify"]
        assert verify["all_ok"] is (error is None)
        assert verify["checks"]["qdisc"]["ok"] is (error is None)
        if error is None:
            assert host["status"] == "ok"
        else:
            assert host["status"] == "error"
            assert error in verify["checks"]["qdisc"]["error"]
            assert error in host["errors"][0]

    async def _tune_hosts_with_final_snapshot(
        self,
        snapshot: str,
        live_count: int | None,
        exit_code: int,
        applied_hook: str = "",
        *,
        initial_root: str = TC_MQ_HANDLES,
        applied_root: str = TC_MQ_FQ,
        preserve_multiqueue: bool = True,
    ) -> dict:
        reads = iter(
            [
                SSHResult(stdout=initial_root + applied_hook),
                SSHResult(stdout=applied_root + applied_hook),
                SSHResult(stdout=snapshot, exit_code=exit_code),
            ]
        )
        counts = iter([2, 2, live_count])

        async def run(host: str, command: str, **kwargs: object) -> SSHResult:
            if "/proc/sys/kernel/random/boot_id" in command:
                return SSHResult(stdout="11111111-1111-1111-1111-111111111111")
            if command == "ip link show dev eth0":
                return SSHResult(stdout="eth0")
            if command.startswith("tc qdisc show"):
                return next(reads)
            if command.startswith("set -- /sys/class/net/"):
                return SSHResult(stdout=str(next(counts)))
            return SSHResult(stdout="fq")

        ssh = MockSSHExecutor()
        ssh.run = run
        result = await make_handlers(ssh)["tune_hosts"](
            targets=[
                {
                    "host": "sut",
                    "interface": "eth0",
                    "qdisc": "fq",
                    "preserve_multiqueue": preserve_multiqueue,
                }
            ]
        )
        return result["results"]["sut"]

    async def test_final_verification_aggregate_is_bounded(self) -> None:
        """Issue #1536: 64 qdisc leaves must not inflate the error line."""
        leaves = 64
        snapshot = "qdisc mq 8001: root\n" + "".join(
            f"qdisc fq_codel 0: parent 8001:{index}\n" for index in range(1, leaves + 1)
        )
        host = await self._tune_hosts_with_final_snapshot(snapshot, leaves, 0)
        assert host["status"] == "error"
        error = host["errors"][0]
        assert error.startswith("Verification failed:")
        assert len(error) <= 2100
        assert "64 items total" in error
        assert "shown]" in error
        assert "saw 64 mq leaves" in error

    @pytest.mark.parametrize("malformed_at_start", [False, True])
    async def test_tune_hosts_rejects_matching_malformed_readbacks(
        self, malformed_at_start: bool
    ) -> None:
        hook = "qdisc clsact ffff: parent ffff:00000"
        host = await self._tune_hosts_with_final_snapshot(
            TC_MQ_FQ + hook,
            2,
            0,
            initial_root=TC_MQ_HANDLES + (hook if malformed_at_start else ""),
            applied_root=TC_MQ_FQ + hook,
        )
        assert host["status"] == "error"
        tc = host["steps"][0]["tune_tcp"]["tc_qdisc"]
        assert not tc["ok"] and "invalid hook parent" in tc["error"]

    @pytest.mark.parametrize(
        ("applied", "observed"),
        [
            pytest.param("clsact", "", id="dropped-clsact"),
            pytest.param("", "ingress", id="added-ingress"),
        ],
    )
    async def test_tune_hosts_rejects_final_hook_drift(
        self, applied: str, observed: str
    ) -> None:
        def hook_line(kind: str) -> str:
            return f"qdisc {kind} ffff: parent ffff:fff1" if kind else ""

        host = await self._tune_hosts_with_final_snapshot(
            TC_MQ_FQ + hook_line(observed), 2, 0, hook_line(applied)
        )
        assert host["steps"][0]["tune_tcp"]["tc_qdisc"]["ok"]
        check = host["steps"][1]["verify"]["checks"]["qdisc"]
        assert check["hooks"] == ([observed] if observed else [])
        assert not check["ok"] and "expected hooks" in check["error"]
        assert host["status"] == "error"

    @pytest.mark.parametrize(
        ("initial_root", "preserve", "applied", "observed"),
        [
            pytest.param(
                "qdisc fq_codel 0: root\n", True, "clsact ffff:", "", id="plain-dropped"
            ),
            pytest.param(
                "qdisc fq_codel 0: root\n", True, "", "ingress ffff:", id="plain-added"
            ),
            pytest.param(
                TC_MQ_HANDLES, False, "clsact ffff:", "", id="flattened-dropped"
            ),
            pytest.param(
                TC_MQ_HANDLES,
                False,
                "clsact ffff:",
                "clsact 8002:",
                id="flattened-changed-handle",
            ),
        ],
    )
    async def test_final_hook_identity_on_plain_and_flattened_roots(
        self, initial_root: str, preserve: bool, applied: str, observed: str
    ) -> None:
        def hook_line(hook: str) -> str:
            return f"qdisc {hook} parent ffff:fff1" if hook else ""

        plain = "qdisc fq 8001: root\n"
        host = await self._tune_hosts_with_final_snapshot(
            plain + hook_line(observed),
            2,
            0,
            hook_line(applied),
            initial_root=initial_root,
            applied_root=plain,
            preserve_multiqueue=preserve,
        )
        tc = host["steps"][0]["tune_tcp"]["tc_qdisc"]
        assert tc["ok"]
        verify = host["steps"][1]["verify"]
        check = verify["checks"]["qdisc"]
        expected = [[*applied.split(), "ffff:fff1"]] if applied else []
        actual = [[*observed.split(), "ffff:fff1"]] if observed else []
        assert tc["hook_records"] == expected
        assert check["hook_records"] == actual
        assert check["error"] == f"expected hooks {expected}, saw {actual}"
        assert not check["ok"] and not verify["all_ok"] and host["status"] == "error"

    @pytest.mark.parametrize(
        ("hook_lines", "error"),
        [
            ("qdisc clsact ffff: parent ffff", "invalid hook parent"),
            ("qdisc ingress bad!: parent ffff:fff1", "unrecognized tc qdisc line"),
            ("qdisc clsact ffff: parent ffff:fff1\n" * 2, "duplicate hook"),
            (
                "qdisc clsact ffff: parent ffff:fff1\nqdisc clsact 8002: parent ffff:fff2",
                "duplicate hook",
            ),
            ("qdisc clsact ffff: parent ffff:fff2", "ffff:fff2"),
        ],
    )
    async def test_apply_readback_validates_hook_identity(
        self, hook_lines: str, error: str
    ) -> None:
        reads = iter(
            [
                TC_MQ_HANDLES + "qdisc clsact ffff: parent ffff:fff1",
                TC_MQ_FQ + hook_lines,
            ]
        )

        async def run(host: str, command: str, **kwargs: object) -> SSHResult:
            if command.startswith("tc qdisc show"):
                return SSHResult(stdout=next(reads))
            if command.startswith("set -- /sys/class/net/"):
                return SSHResult(stdout="2")
            return SSHResult(stdout="fq")

        ssh = MockSSHExecutor()
        ssh.run = run
        result = await make_handlers(ssh)["tune_tcp"](
            host="sut", interface="eth0", qdisc="fq"
        )
        assert result["status"] == "error" and not result["tc_qdisc"]["ok"]
        assert error in result["tc_qdisc"]["error"]

    def test_free_mq_handle_collisions_and_exhaustion(self) -> None:
        assert _free_mq_handle(["8001:", "8002:"]) == "8003:"
        high = [f"{n:x}:" for n in range(0x8001, 0xFFFF)]
        assert _free_mq_handle(high) == "1:"
        with pytest.raises(ValueError, match="no free qdisc handle"):
            _free_mq_handle(high + [f"{n:x}:" for n in range(1, 0x8001)])

    @pytest.mark.asyncio
    async def test_sets_bbr_and_fq_with_tc(self):
        commands_run = []

        async def smart_run(host, command, timeout=300, **kwargs):
            commands_run.append(command)
            if "sysctl -n net.ipv4.tcp_congestion_control" in command:
                return SSHResult(stdout="bbr")
            if "sysctl -n net.core.default_qdisc" in command:
                return SSHResult(stdout="fq")
            if "tc qdisc show" in command:
                return SSHResult(stdout="qdisc fq 8001: root refcnt 2")
            return SSHResult(stdout="ok")

        ssh = MockSSHExecutor()
        ssh.run = smart_run  # type: ignore[method-assign]
        handlers = make_handlers(ssh)
        result = await handlers["tune_tcp"](
            host="10.0.0.1",
            interface="eno16695np0",
            congestion_control="bbr",
            qdisc="fq",
        )
        assert result["status"] == "ok"
        assert "net.ipv4.tcp_congestion_control" in result["sysctls"]
        assert "tc qdisc replace dev eno16695np0 root fq 2>&1" in commands_run
        assert result["tc_qdisc"]["ok"] is True

        assert commands_run.index("tc qdisc show dev eno16695np0") < commands_run.index(
            "sysctl -w net.core.default_qdisc=fq 2>&1"
        )

    @pytest.mark.parametrize(
        "value,preserve",
        [
            (None, True),
            (False, False),
            ("false", False),
            ("no", False),
            (0, False),
            (1, True),
            ("off", False),
        ],
    )
    async def test_direct_preserve_multiqueue(
        self, value: object, preserve: bool
    ) -> None:
        before = "qdisc mq 8001: root\nqdisc pfifo_fast 0: parent 8001:1"
        after = (
            "qdisc mq 8001: root\nqdisc fq 8001: parent 8001:1"
            if preserve
            else "qdisc fq 8001: root"
        )
        reads = iter([before, after])
        commands = []

        async def run(
            host: str, command: str, timeout: int = 300, **kwargs: object
        ) -> SSHResult:
            if command.startswith("set -- /sys/class/net/"):
                return SSHResult(stdout="1")
            commands.append(command)
            return SSHResult(
                stdout=next(reads) if command.startswith("tc qdisc show") else "fq"
            )

        ssh = MockSSHExecutor()
        ssh.run = run
        result = await make_handlers(ssh)["tune_tcp"](
            host="sut", interface="eth0", qdisc="fq", preserve_multiqueue=value
        )
        assert result["status"] == "ok", result["errors"]
        target = "parent 8001:1" if preserve else "root"
        assert f"tc qdisc replace dev eth0 {target} fq 2>&1" in commands

    @pytest.mark.parametrize(
        "kind",
        [
            "htb",
            "prio",
            "ets",
            "cbq",
            "hfsc",
            "drr",
            "qfq",
            "mqprio",
            "multiq",
            "taprio",
            "skbprio",
            "dsmark",
            "tbf",
            "netem",
            "red",
            "sfb",
            "cbs",
            "atm",
            "unknown_kind",
        ],
    )
    async def test_refuses_unsupported_requested_qdisc_on_mq(self, kind: str) -> None:
        ssh = MockSSHExecutor(results={"tc qdisc show": SSHResult(stdout=TC_MQ_LEAVES)})
        result = await make_handlers(ssh)["tune_tcp"](
            host="sut", interface="eth0", congestion_control="bbr", qdisc=kind
        )
        assert result["status"] == "error"
        assert "unsupported requested qdisc;" in result["tc_qdisc"]["error"]
        assert not ssh.calls

    @pytest.mark.parametrize(
        ("interface", "root", "preserve", "kind"),
        [
            ("eth0", "fq", True, "prio"),
            ("eth0", "mq", False, "htb"),
            ("", "mq", True, "htb"),
        ],
    )
    async def test_rejects_unsupported_qdisc_before_ssh(
        self, interface: str, root: str, preserve: bool, kind: str
    ) -> None:
        ssh = MockSSHExecutor(
            results={"tc qdisc show": SSHResult(stdout=f"qdisc {root} 0: root")}
        )
        result = await make_handlers(ssh)["tune_tcp"](
            host="sut", interface=interface, qdisc=kind, preserve_multiqueue=preserve
        )
        assert result["status"] == "error"
        assert "unsupported requested qdisc;" in result["errors"][0]
        assert not ssh.calls

    async def test_extra_default_qdisc_validated_before_live_change(self) -> None:
        ssh = MockSSHExecutor()
        result = await make_handlers(ssh)["tune_tcp"](
            host="sut",
            interface="eth0",
            qdisc="fq",
            extra_sysctls={"net.core.default_qdisc": "htb"},
        )
        assert result["status"] == "error"
        assert not ssh.calls

    def test_preserve_multiqueue_appended_to_signature(self) -> None:
        params = inspect.signature(tune_tcp).parameters
        assert list(params)[-3:] == ["user", "ssh_key_path", "preserve_multiqueue"]
        assert params["preserve_multiqueue"].default is True
        assert get_type_hints(tune_tcp)["preserve_multiqueue"] is bool

    @pytest.mark.parametrize(
        ("root_handle", "parents", "hook", "options", "preserve"),
        [
            ("8001:", ["8001:2", "8001:1"], "clsact", {}, True),
            ("0:", [f":{n:x}" for n in range(1, 17)], "ingress", {}, True),
            *[
                (
                    "8001:",
                    ["8001:2", "8001:1"],
                    "clsact",
                    {"preserve_multiqueue": value},
                    preserve,
                )
                for value, preserve in [
                    (None, True),
                    (True, True),
                    (1, True),
                    ("TRUE", True),
                    ("Yes", True),
                    ("1", True),
                    ("ON", True),
                    (False, False),
                    (0, False),
                    ("FaLsE", False),
                    ("0", False),
                    ("NO", False),
                    ("OFF", False),
                ]
            ],
        ],
    )
    async def test_tune_hosts_applies_and_verifies_mq(
        self,
        root_handle: str,
        parents: list[str],
        hook: str,
        options: dict,
        preserve: bool,
    ) -> None:
        root = "mq"
        original_handle = root_handle
        queues = {
            parent: "fq_codel" if i % 2 else "pfifo_fast"
            for i, parent in enumerate(parents)
        }
        tc_calls = []
        ssh = MockSSHExecutor()

        async def run(
            host: str, command: str, timeout: int = 300, **kwargs: object
        ) -> SSHResult:
            nonlocal root, root_handle
            if "/proc/sys/kernel/random/boot_id" in command:
                return SSHResult(stdout="11111111-1111-1111-1111-111111111111")
            if command == "ip link show dev eth0":
                return SSHResult(stdout="eth0")
            if command.startswith("set -- /sys/class/net/"):
                return SSHResult(stdout=str(len(queues)))
            assert not command.startswith("tc class show")
            if command.startswith("tc qdisc "):
                tc_calls.append(command)
                if command.startswith("tc qdisc show"):
                    lines = [
                        f"qdisc {root} {root_handle} root",
                        f"qdisc {hook} ffff: parent ffff:fff1",
                    ]
                    lines.extend(
                        f"qdisc {kind} 0: parent {parent}"
                        for parent, kind in queues.items()
                    )
                    return SSHResult(stdout="\n".join(lines))
                words = command.split()
                if words[5] == "root":
                    if words[6] == "handle":
                        root_handle = words[7]
                        reset = {
                            root_handle + p.split(":")[1]: "fq_codel"
                            for p in reversed(queues)
                        }
                        queues.clear()
                        queues.update(reset)
                    else:
                        root = words[6]
                        queues.clear()
                else:
                    queues[words[6]] = words[7]
            return SSHResult(stdout="fq")

        ssh.run = run
        result = await make_handlers(ssh)["tune_hosts"](
            targets=[{"host": "sut", "interface": "eth0", "qdisc": "fq", **options}]
        )
        host = result["results"]["sut"]
        assert host["status"] == "ok", host["errors"]
        tc = host["steps"][0]["tune_tcp"]["tc_qdisc"]
        assert tc["ok"]
        if original_handle != "0:":
            assert tc["root_recreation_state"] == "not_attempted"
        verify = host["steps"][1]["verify"]["checks"]["qdisc"]
        assert verify["root"] == ("mq" if preserve else "fq")
        assert verify["leaf_kinds"] == (["fq"] if preserve else [])
        show = "tc qdisc show dev eth0"
        setup = []
        if preserve and original_handle == "0:":
            setup = ["tc qdisc replace dev eth0 root handle 8001: mq 2>&1", show]
            parents = ["8001" + parent for parent in reversed(parents)]
        targets = [f"parent {parent}" for parent in parents] if preserve else ["root"]
        assert tc_calls == [
            show,
            *setup,
            *(f"tc qdisc replace dev eth0 {target} fq 2>&1" for target in targets),
            show,
            show,
        ]

    @pytest.mark.parametrize(
        ("inspection", "error"),
        [
            (
                SSHResult(
                    stdout="qdisc mq 8001: root\nqdisc fq_codel 0: parent 10:7\nqdisc htb 10: parent 8001:1"
                ),
                "hierarchical mq leaves at parent 10:7",
            ),
            (
                SSHResult(
                    stdout="qdisc mq 0: root\nqdisc fq 0: parent :1\nqdisc fq 0: parent :1"
                ),
                "duplicate mq queue parent :1",
            ),
            (
                SSHResult(stdout="qdisc mq 0: root\nqdisc fq 1: root"),
                "multiple root qdiscs",
            ),
            *[
                (
                    SSHResult(stdout=f"qdisc {kind} 8001: root"),
                    f"protected {kind} root; replacing it requires preserve_multiqueue=False",
                )
                for kind in (
                    "mqprio",
                    "multiq",
                    "taprio",
                    "cbs",
                    "prio",
                    "tbf",
                    "gred",
                    "choke",
                )
            ],
            (
                SSHResult(stdout="qdisc tbf 1: root\nqdisc fq 2: parent 1:1"),
                "protected tbf root",
            ),
            (
                SSHResult(stdout="qdisc new_kind 1: root\nqdisc fq 2: parent 1:1"),
                "[unexpected-qdisc] root has child qdiscs; replacing it requires preserve_multiqueue=False",
            ),
            (
                SSHResult(stdout="qdisc mq 0: root\nqdisc mq 1: parent :1"),
                "classful mq at parent :1",
            ),
            (SSHResult(stdout="unknown"), "unrecognized tc qdisc line"),
            *[
                (
                    SSHResult(
                        stdout=f"qdisc mq 0: root\nqdisc fq 0: parent :1\nqdisc {kind} 10: parent :2"
                    ),
                    f"classful {kind} at parent :2",
                )
                for kind in (
                    "mq",
                    "htb",
                    "prio",
                    "ets",
                    "cbq",
                    "hfsc",
                    "drr",
                    "qfq",
                    "mqprio",
                    "multiq",
                    "taprio",
                    "skbprio",
                    "tbf",
                    "netem",
                    "red",
                    "gred",
                    "choke",
                    "sfb",
                    "dsmark",
                    "cbs",
                    "atm",
                )
            ],
            (SSHResult(stdout="device missing", exit_code=1), "device missing"),
        ],
    )
    async def test_refuses_unsafe_qdisc_replacement(
        self, inspection: SSHResult, error: str
    ) -> None:
        ssh = MockSSHExecutor(results={"tc qdisc show": inspection})
        result = await make_handlers(ssh)["tune_tcp"](
            host="sut", interface="eth0", qdisc="fq"
        )
        assert result["status"] == "error"
        tc = result["tc_qdisc"]
        assert error in tc["error"]
        assert tc["leaves"] is None
        assert tc["attempted_parents"] == []
        assert tc["changed_parents"] == []
        assert [call["command"] for call in ssh.calls] == ["tc qdisc show dev eth0"]

    async def test_explicitly_replace_protected_root(self) -> None:
        show = "tc qdisc show dev eth0"
        reads = iter(["qdisc tbf 1: root\nqdisc fq 2: parent 1:1", "qdisc fq 3: root"])
        commands = []

        async def run(
            host: str, command: str, timeout: int = 300, **kwargs: object
        ) -> SSHResult:
            commands.append(command)
            return SSHResult(stdout=next(reads) if command == show else "fq")

        ssh = MockSSHExecutor()
        ssh.run = run
        result = await make_handlers(ssh)["tune_tcp"](
            host="sut", interface="eth0", qdisc="fq", preserve_multiqueue=False
        )
        assert result["status"] == "ok", result["errors"]
        assert result["tc_qdisc"]["leaves"] == []
        assert commands[:3] == [show, "tc qdisc replace dev eth0 root fq 2>&1", show]

    @pytest.mark.parametrize(
        "layout",
        [
            "qdisc custom_classful 10: root",
            "qdisc mq 8001: root\nqdisc custom_classful 10: parent 8001:1",
        ],
    )
    @pytest.mark.parametrize(
        ("class_dump", "code", "error"),
        [
            ("class custom_classful 10:1 root", 0, "owns class 10:1"),
            ("unparseable", 0, "unrecognized tc class output"),
            ("permission denied", 2, "permission denied"),
            ("", 0, None),
        ],
    )
    async def test_unknown_qdisc_requires_class_inspection(
        self, layout: str, class_dump: str, code: int, error: str | None
    ) -> None:
        mq = "qdisc mq" in layout
        shows = iter([layout, layout.replace("custom_classful", "fq")])
        replacements = []
        probes = []

        async def run(host: str, command: str, **kwargs: object) -> SSHResult:
            if command.startswith("tc qdisc show"):
                return SSHResult(stdout=next(shows))
            if command.startswith("set -- /sys/class/net/"):
                return SSHResult(stdout="1")
            if command.startswith("tc class show"):
                probes.append((command, kwargs.get("mutating")))
                lines = ["class mq 8001:1 root leaf 10:"] if mq else []
                return SSHResult(stdout="\n".join([*lines, class_dump]), exit_code=code)
            if command.startswith("tc qdisc replace"):
                replacements.append(command)
            return SSHResult(stdout="fq")

        ssh = MockSSHExecutor()
        ssh.run = run
        result = await make_handlers(ssh)["tune_tcp"](
            host="sut", interface="eth0", qdisc="fq"
        )
        assert probes == [("tc class show dev eth0", False)]
        if error:
            assert result["status"] == "error" and error in result["tc_qdisc"]["error"]
            assert not replacements
        else:
            assert result["status"] == "ok", result["errors"]
            target = "parent 8001:1" if mq else "root"
            assert replacements == [f"tc qdisc replace dev eth0 {target} fq 2>&1"]

    @pytest.mark.parametrize("drop_at", ["recreation", "readback"])
    async def test_readback_requires_original_clsact_after_mq_recreation(
        self, drop_at: str
    ) -> None:
        original = "qdisc mq 0: root\nqdisc fq 0: parent :1\nqdisc clsact ffff: parent ffff:fff1"
        recreated = "qdisc mq 8001: root\nqdisc fq 0: parent 8001:1"
        # Compare with the original hooks even if the new root's dump already lost one.
        hooks = original.splitlines()[-1]
        reads = iter(
            [
                original,
                recreated if drop_at == "recreation" else recreated + "\n" + hooks,
                recreated,
            ]
        )

        async def run(host: str, command: str, **kwargs: object) -> SSHResult:
            if command.startswith("tc qdisc show"):
                return SSHResult(stdout=next(reads))
            if command.startswith("set -- /sys/class/net/"):
                return SSHResult(stdout="1")
            return SSHResult(stdout="fq")

        ssh = MockSSHExecutor()
        ssh.run = run
        result = await make_handlers(ssh)["tune_tcp"](
            host="sut", interface="eth0", qdisc="fq"
        )
        tc = result["tc_qdisc"]
        assert result["status"] == "error" and not tc["ok"]
        assert tc["changed_parents"] == ([] if drop_at == "recreation" else ["8001:1"])
        assert tc["root_recreation_state"] == "recreated"
        assert tc["before_hooks"] == ["clsact"] and tc["hooks"] == []
        assert "expected hooks" in tc["error"]

    @pytest.mark.parametrize(
        "failure",
        ["rejected", "exception", "disconnected", "timeout", "readback_failed"],
    )
    async def test_mq_recreation_failure_has_no_grafts(self, failure: str) -> None:
        commands = []
        recreate = "tc qdisc replace dev eth0 root handle 8002: mq"
        show = "tc qdisc show dev eth0"
        snapshot = "qdisc mq 8002: root " + "x" * 700

        async def run(host: str, command: str, **kwargs: object) -> SSHResult:
            if command.startswith("set -- /sys/class/net/"):
                return SSHResult(stdout="1")
            commands.append(command)
            if command == show:
                assert kwargs["mutating"] is False
                if failure == "readback_failed" and len(commands) > 1:
                    raise ConnectionError("still disconnected")
                return SSHResult(
                    stdout="qdisc mq 0: root\nqdisc fq 8001: parent :1"
                    if len(commands) == 1
                    else snapshot
                )
            if failure in {"exception", "readback_failed"}:
                raise ConnectionError("connection lost")
            code = {"rejected": 2, "disconnected": 255, "timeout": -1}[failure]
            return SSHResult(
                exit_code=code,
                stderr="device busy" if code == 2 else "transport failure",
            )

        ssh = MockSSHExecutor()
        ssh.run = run
        result = await make_handlers(ssh)["tune_tcp"](
            host="sut", interface="eth0", qdisc="fq"
        )
        tc = result["tc_qdisc"]
        assert not tc["ok"] and recreate in tc["error"]
        assert tc["attempted_parents"] == tc["changed_parents"] == []
        if failure == "rejected":
            assert (
                tc["root_recreation_state"] == "failed" and "device busy" in tc["error"]
            )
            assert commands == [show, recreate + " 2>&1"]
        else:
            assert tc["root_recreation_state"] == "unknown"
            assert tc["root_recreation_readback"] == _diagnostic_text(
                "tc qdisc readback failed: still disconnected"
                if failure == "readback_failed"
                else snapshot
            )
            assert (
                "connection lost"
                if failure in {"exception", "readback_failed"}
                else "transport failure"
            ) in tc["error"]
            assert commands == [show, recreate + " 2>&1", show]

    @pytest.mark.parametrize(
        ("snapshot", "error"),
        [
            (TC_MQ_HANDLES.replace("8001:2", "8001:3"), "queue minors"),
            ("qdisc fq 8001: root", "expected mq 8001:"),
            ("qdisc mq 8002: root\nqdisc fq 0: parent 8002:1", "expected mq 8001:"),
            ("qdisc mq 8001: root\nqdisc htb 10: parent 8001:1", "classful htb"),
        ],
    )
    async def test_recreated_mq_reinspected_before_grafting(
        self, snapshot: str, error: str
    ) -> None:
        show = "tc qdisc show dev eth0"
        reads = iter(
            [TC_MQ_HANDLES.replace("8001:", ":").replace("mq :", "mq 0:"), snapshot]
        )
        commands = []

        async def run(host: str, command: str, **kwargs: object) -> SSHResult:
            if command.startswith("set -- /sys/class/net/"):
                return SSHResult(stdout="2")
            commands.append(command)
            return SSHResult(stdout=next(reads) if command == show else "")

        ssh = MockSSHExecutor()
        ssh.run = run
        result = await make_handlers(ssh)["tune_tcp"](
            host="sut", interface="eth0", qdisc="fq"
        )
        assert commands == [
            show,
            "tc qdisc replace dev eth0 root handle 8001: mq 2>&1",
            show,
        ]
        tc = result["tc_qdisc"]
        assert not tc["ok"] and error in tc["error"]
        assert tc["recreated_root_handle"] == "8001:" and tc["attempted_parents"] == []

    @pytest.mark.asyncio
    async def test_mq_leaf_kind_diagnostic_hides_casefolded_secret(
        self, monkeypatch
    ) -> None:
        """Issue #1536 P4: a secret leaf kind is replaced by the finite marker
        in the apply error while the raw kind still fails the verdict."""
        from agents.provisioning import server as provisioning_server
        from providers.redaction import Redactor

        secret = "AbCdEfGhIjKlMnOp"
        redactor = Redactor()
        redactor.register("unscoped", "tests/leaf-kind", secret)
        monkeypatch.setattr(
            provisioning_server, "get_shared_redactor", lambda: redactor
        )
        show = "tc qdisc show dev eth0"
        state = {"kind": "fq_codel"}

        async def run(host: str, command: str, timeout: int = 300, **kwargs: object):
            if "/proc/sys/kernel/random/boot_id" in command:
                return SSHResult(stdout="11111111-1111-1111-1111-111111111111")
            if command == "ip link show dev eth0":
                return SSHResult(stdout="eth0")
            if command.startswith("set -- /sys/class/net/"):
                return SSHResult(stdout="2")
            if command == show:
                leaves = "\n".join(
                    f"qdisc {state['kind']} 0: parent 8001:{index}" for index in (1, 2)
                )
                return SSHResult(stdout=f"qdisc mq 8001: root\n{leaves}")
            if command.startswith("tc qdisc replace"):
                state["kind"] = secret
                return SSHResult(stdout="")
            return SSHResult(stdout="fq")

        ssh = MockSSHExecutor()
        ssh.run = run
        result = await make_handlers(ssh)["tune_hosts"](
            targets=[{"host": "sut", "interface": "eth0", "qdisc": "fq"}]
        )
        host = result["results"]["sut"]
        assert host["status"] == "error"
        rendered = json.dumps(result)
        assert "[unexpected-qdisc]" in rendered
        assert secret not in rendered
        assert secret.lower() not in rendered

    @pytest.mark.parametrize("nic", [{"channels": 2}, {"ring_tx": 256}])
    @pytest.mark.parametrize(
        ("post_nic", "live_count", "attempts", "error"),
        [
            ([TC_MQ_HANDLES], 2, 1, None),
            (["qdisc mq 8001: root", TC_MQ_HANDLES], 2, 2, None),
            (
                ["qdisc mq 8001: root\nqdisc fq 0: parent 8001:2"],
                1,
                1,
                "queue minors",
            ),
            (
                ["qdisc mq 8001: root\nqdisc fq 0: parent 8001:2"] * 3,
                2,
                3,
                "saw 1 mq leaves, expected 2 TX queues",
            ),
            (["qdisc fq_codel 0: root"], 1, 1, "expected mq root"),
            (
                ["qdisc mq 8001: root"] * 3,
                2,
                3,
                "saw 0 mq leaves, expected 2 TX queues",
            ),
            ([TC_MQ_HANDLES.replace("fq_codel", "htb", 1)], 2, 1, "classful htb"),
            (["qdisc htb 10: parent 8001:1"], 2, 1, "protected leaf"),
        ],
    )
    async def test_post_nic_inspection_before_any_replacement(
        self,
        nic: dict,
        post_nic: list[str],
        live_count: int,
        attempts: int,
        error: str | None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from unittest.mock import AsyncMock

        delay = AsyncMock()
        monkeypatch.setattr(asyncio, "sleep", delay)
        show = "tc qdisc show dev eth0"
        reads = iter([TC_MQ_HANDLES, *post_nic])
        final = TC_MQ_HANDLES.replace("fq_codel", "fq")
        calls = []

        async def run(host: str, command: str, **kwargs: object) -> SSHResult:
            if "/proc/sys/kernel/random/boot_id" in command:
                return SSHResult(stdout="11111111-1111-1111-1111-111111111111")
            if command == "ip link show dev eth0":
                return SSHResult(stdout="eth0")
            if command.startswith("set -- /sys/class/net/"):
                return SSHResult(stdout="2" if calls == [show] else str(live_count))
            calls.append(command)
            if command == show:
                return SSHResult(stdout=next(reads, final))
            if command.startswith("ethtool -l"):
                return SSHResult(
                    stdout=ETHTOOL_L_ONE_QUEUE.replace(
                        "Combined:    1\n", "Combined:    2\n"
                    )
                    if calls.count(command) > 1
                    else ETHTOOL_L_ONE_QUEUE
                )
            return SSHResult(stdout="fq")

        ssh = MockSSHExecutor()
        ssh.run = run
        target = {"host": "sut", "interface": "eth0", **nic, "qdisc": "fq"}
        result = (await make_handlers(ssh)["tune_hosts"](targets=[target]))["results"][
            "sut"
        ]
        nic_calls = (
            ["ethtool -l eth0", "ethtool -L eth0 combined 2 2>&1"]
            if "channels" in nic
            else ["ethtool -G eth0 tx 256 2>&1"]
        )
        inspection = [show, *nic_calls, *([show] * attempts)]
        assert calls[: len(inspection)] == inspection
        assert delay.await_count == attempts - 1
        if error:
            assert result["status"] == "error" and error in result["errors"][0]
            assert calls == inspection
        else:
            assert result["status"] == "ok", result["errors"]
            tc = result["steps"][1]["tune_tcp"]["tc_qdisc"]
            assert tc["changed_parents"] == ["8001:1", "8001:2"]

    @pytest.mark.parametrize(
        ("layout", "sysfs", "expected", "reads"),
        [
            (
                "qdisc mq 8001: root",
                "4",
                "saw 0 mq leaves, expected 4 TX queues",
                3,
            ),
            (
                "qdisc mq 8001: root\nqdisc fq 0: parent 8001:1",
                "4",
                "saw 1 mq leaves, expected 4 TX queues",
                3,
            ),
            (
                TC_MQ_HANDLES,
                "1",
                "saw 2 mq leaves, expected 1 TX queues",
                1,
            ),
            (TC_MQ_HANDLES.replace("8001:2", "8001:3"), "2", "queue minors", 1),
            (TC_MQ_HANDLES, "", "expected TX queue count unavailable", 3),
            ("", "", "could not identify the root", 3),
        ],
    )
    async def test_standalone_incomplete_mq(
        self,
        layout: str,
        sysfs: str,
        expected: str,
        reads: int,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from unittest.mock import AsyncMock

        monkeypatch.setattr(asyncio, "sleep", AsyncMock())
        ssh = MockSSHExecutor(
            results={
                "tc qdisc show": SSHResult(stdout=layout),
                "queues/tx-*": SSHResult(stdout=sysfs),
                "ethtool -l": SSHResult(
                    stdout=ETHTOOL_L_ONE_QUEUE.replace(
                        "Combined:    1\n", "Combined:    2\n"
                    )
                ),
            }
        )
        result = await make_handlers(ssh)["tune_tcp"](
            host="sut", interface="eth0", qdisc="fq"
        )
        assert result["status"] == "error" and expected in result["tc_qdisc"]["error"]
        assert result["tc_qdisc"]["attempted_parents"] == []
        assert sum("tc qdisc show" in c["command"] for c in ssh.calls) == reads

    async def test_tune_hosts_requires_interface_for_qdisc_before_mutation(
        self,
    ) -> None:
        ssh = MockSSHExecutor()
        result = await make_handlers(ssh)["tune_hosts"](
            targets=[{"host": "sut", "qdisc": "fq", "channels": 2}]
        )
        assert (
            result.is_error
            and "host-level qdisc verification requires an interface"
            in result.content[0].text
        )
        assert not ssh.calls

    async def test_tune_hosts_preflights_kind_before_tuning_nic(self) -> None:
        ssh = MockSSHExecutor()
        result = await make_handlers(ssh)["tune_hosts"](
            targets=[
                {"host": "sut", "interface": "eth0", "channels": 2, "qdisc": "htb"}
            ]
        )
        assert (
            result.is_error and "unsupported requested qdisc;" in result.content[0].text
        )
        assert not ssh.calls

    @pytest.mark.parametrize(
        ("directories", "files", "expected"),
        [
            ([f"tx-{i}" for i in range(12)], [], 12),
            (["tx-0", "tx-2"], [], None),
            (["tx-1"], [], None),
            (["tx-0"], ["tx-1"], None),
            ([], [], None),
            (["tx-0", "tx-extra"], [], None),
        ],
    )
    async def test_sysfs_queue_count_command(
        self,
        directories: list[str],
        files: list[str],
        expected: int | None,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from agents.provisioning import server

        for name in directories:
            (tmp_path / name).mkdir()
        for name in files:
            (tmp_path / name).touch()

        async def run(host: str, command: str, *, mutating: bool) -> SSHResult:
            assert mutating is False
            command = command.replace(
                "/sys/class/net/eth0/queues", shlex.quote(str(tmp_path))
            )
            proc = subprocess.run(["sh", "-c", command], capture_output=True, text=True)
            assert (proc.returncode == 0) == (expected is not None)
            return SSHResult(stdout=proc.stdout, exit_code=proc.returncode)

        ssh = MockSSHExecutor()
        ssh.run = run
        monkeypatch.setattr(server, "_ssh", ssh)
        assert await server._tx_queue_count("sut", "eth0") == expected

    @pytest.mark.parametrize(("initial_queues", "live_queues"), [(1, 4), (8, 8)])
    async def test_tune_hosts_reinspects_queues_after_channel_change(
        self, initial_queues: int, live_queues: int
    ) -> None:
        show = "tc qdisc show dev eth0"
        channels = "ethtool -l eth0"
        resize = "ethtool -L eth0 combined 4 2>&1"
        queues = {f"8001:{i}": "fq_codel" for i in range(1, initial_queues + 1)}
        commands = []

        async def run(
            host: str, command: str, timeout: int = 300, **kwargs: object
        ) -> SSHResult:
            if "/proc/sys/kernel/random/boot_id" in command:
                return SSHResult(stdout="11111111-1111-1111-1111-111111111111")
            if command == "ip link show dev eth0":
                return SSHResult(stdout="eth0")
            if command.startswith("set -- /sys/class/net/"):
                return SSHResult(stdout=str(len(queues)))
            if command.startswith(("tc qdisc ", "ethtool -l ", "ethtool -L ")):
                commands.append(command)
            if command == show:
                lines = ["qdisc mq 8001: root"]
                lines.extend(
                    f"qdisc {kind} 0: parent {p}" for p, kind in queues.items()
                )
                return SSHResult(stdout="\n".join(lines))
            if command == channels:
                output = (
                    ETHTOOL_L_ONE_QUEUE
                    if resize not in commands
                    else ETHTOOL_L_MULTI_QUEUE
                )
                return SSHResult(stdout=output)
            if command == resize:
                queues.update(
                    {f"8001:{i}": "fq_codel" for i in range(1, live_queues + 1)}
                )
            if command.startswith("tc qdisc replace"):
                parent, kind = command.split()[6:8]
                queues[parent] = kind
            return SSHResult(stdout="fq")

        ssh = MockSSHExecutor()
        ssh.run = run
        result = await make_handlers(ssh)["tune_hosts"](
            targets=[{"host": "sut", "interface": "eth0", "channels": 4, "qdisc": "fq"}]
        )
        host = result["results"]["sut"]
        assert host["status"] == "ok", host["errors"]
        assert commands == [
            show,
            channels,
            resize,
            show,
            *(
                f"tc qdisc replace dev eth0 parent 8001:{i} fq 2>&1"
                for i in range(1, live_queues + 1)
            ),
            show,  # tune_tcp readback
            show,
            channels,  # final host verification
        ]

    @pytest.mark.parametrize(
        ("nic_options", "layout", "error"),
        [
            ({}, "qdisc taprio 8001: root", "protected taprio root"),
            ({"channels": 2}, "qdisc taprio 8001: root", "protected taprio root"),
            (
                {"channels": 1},
                "qdisc mq 0: root\nqdisc fq 0: parent :1\nqdisc htb 10: parent :2",
                "classful htb at parent :2",
            ),
        ],
    )
    async def test_tune_hosts_stops_target_after_qdisc_refusal(
        self, nic_options: dict, layout: str, error: str
    ) -> None:
        ssh = MockSSHExecutor(
            results={
                "tc qdisc show dev eth0": SSHResult(stdout=layout),
                "ip -o addr show": SSHResult(stdout="2: peer0 inet 192.0.2.1/24"),
            }
        )
        result = await make_handlers(ssh)["tune_hosts"](
            targets=[
                {
                    "host": "sut",
                    "interface": "eth0",
                    "qdisc": "fq",
                    "irq_cpus": [1],
                    "xps": {"0": [1]},
                    "mtu": 9000,
                    "disable_firewall": True,
                    **nic_options,
                },
                {"host": "peer", "interface": "peer0", "require_address": True},
            ]
        )
        host = result["results"]["sut"]
        assert result["results"]["peer"]["status"] == "ok"
        assert host["status"] == "error"
        assert error in host["errors"][0]
        if nic_options.get("channels") == 1:
            assert "before changing channels" in host["errors"][0]
            assert (
                "shrink channels in a separate call first, then apply the qdisc"
                in host["errors"][0]
            )
        assert [list(step) for step in host["steps"]] == (
            [] if nic_options else [["tune_tcp"]]
        )
        assert [call["command"] for call in ssh.calls if call["host"] == "sut"] == [
            *CPU_TOPOLOGY_READS,
            "ip link show dev eth0",
            "tc qdisc show dev eth0",
        ]

    @pytest.mark.parametrize("entry", ["tune_tcp", "tune_hosts"])
    async def test_ignores_preserve_without_qdisc(self, entry: str) -> None:
        ssh = MockSSHExecutor()
        target = {"host": "sut", "preserve_multiqueue": "unused"}
        if entry == "tune_hosts":
            target.update(interface="eth0", require_address=True)
            ssh._results["ip -o addr show"] = SSHResult(
                stdout="2: eth0 inet 192.0.2.1/24"
            )
        args = {"targets": [target]} if entry == "tune_hosts" else target
        result = await make_handlers(ssh)[entry](**args)
        host = result["results"]["sut"] if entry == "tune_hosts" else result
        assert host["status"] == "ok"
        assert not any("tc qdisc replace" in call["command"] for call in ssh.calls)
        if entry == "tune_tcp":
            assert not ssh.calls

    @pytest.mark.parametrize("value", ["maybe", "", 0.0, 2, [], {}])
    async def test_tune_hosts_rejects_invalid_preserve_multiqueue(
        self, value: object
    ) -> None:
        ssh = MockSSHExecutor()
        result = await make_handlers(ssh)["tune_hosts"](
            targets=[
                {
                    "host": "sut",
                    "interface": "eth0",
                    "qdisc": "fq",
                    "preserve_multiqueue": value,
                }
            ]
        )
        assert result.is_error
        assert (
            json.loads(result.content[0].text)["error"]
            == "invalid preserve_multiqueue value"
        )
        assert not ssh.calls

    @pytest.mark.parametrize(
        ("output", "exit_code", "error"),
        [
            (
                "qdisc mq 8001: root\nqdisc fq 0: parent 8001:1\nqdisc fq 0: parent 8001:2",
                2,
                "exit 2",
            ),
            (
                TC_MQ_HANDLES.replace("fq_codel", "fq") + "qdisc fq 0: parent 8001:1",
                0,
                "duplicate mq queue parent",
            ),
            (TC_MQ_HANDLES.replace("8001:2", "8001:3"), 0, "unexpected parents"),
            ("garbage", 0, "unrecognized"),
            ("qdisc fq 0: root", 0, "expected mq 8001:"),
            ("qdisc mq 8002: root", 0, "expected mq 8001:"),
            (
                "qdisc mq 8001: root\nqdisc fq 0: parent 8001:2",
                0,
                "missing parents ['8001:1']",
            ),
            (
                "qdisc mq 8001: root\nqdisc fq 0: parent 8001:2\nqdisc fq 0: parent 8001:1\nqdisc fq 0: parent 8001:3",
                0,
                "unexpected parents ['8001:3']",
            ),
            (
                "qdisc mq 8001: root\nqdisc fq 0: parent 8001:1\nqdisc fq_codel 0: parent 8001:2",
                0,
                "parent 8001:2: expected fq",
            ),
        ],
    )
    async def test_mq_readback_fails_closed(
        self, output: str, exit_code: int, error: str
    ) -> None:
        reads = iter(
            [
                SSHResult(
                    stdout="qdisc mq 8001: root\nqdisc fq_codel 0: parent 8001:1\nqdisc fq_codel 0: parent 8001:2"
                ),
                SSHResult(stdout=output, exit_code=exit_code),
            ]
        )

        async def run(
            host: str, command: str, timeout: int = 300, **kwargs: object
        ) -> SSHResult:
            if command.startswith("set -- /sys/class/net/"):
                return SSHResult(stdout="2")
            return (
                next(reads)
                if command.startswith("tc qdisc show")
                else SSHResult(stdout="fq")
            )

        ssh = MockSSHExecutor()
        ssh.run = run
        result = await make_handlers(ssh)["tune_tcp"](
            host="sut", interface="eth0", qdisc="fq"
        )
        assert result["status"] == "error"
        assert not result["tc_qdisc"]["ok"]
        assert error in result["errors"][0]

    async def test_readback_detects_live_queue_count_change(self) -> None:
        counts = iter(["2", "3"])
        ssh = MockSSHExecutor()

        async def run(host: str, command: str, **kwargs: object) -> SSHResult:
            if command.startswith("set -- /sys/class/net/"):
                return SSHResult(stdout=next(counts))
            return SSHResult(stdout=TC_MQ_HANDLES.replace("fq_codel", "fq"))

        ssh.run = run
        result = await make_handlers(ssh)["tune_tcp"](
            host="sut", interface="eth0", qdisc="fq"
        )
        tc = result["tc_qdisc"]
        assert not tc["ok"] and tc["changed_parents"] == ["8001:1", "8001:2"]
        assert "expected 2 TX queues (live count 3)" in tc["error"]

    async def test_partial_mq_replacement_reports_current_state(self) -> None:
        before = TC_MQ_EXPLICIT
        after = before.replace("fq_codel", "fq", 1)
        reads = iter([before, after])
        commands = []

        async def run(
            host: str, command: str, timeout: int = 300, **kwargs: object
        ) -> SSHResult:
            if command.startswith("set -- /sys/class/net/"):
                return SSHResult(stdout="3")
            if command.startswith("tc qdisc show"):
                return SSHResult(stdout=next(reads))
            if command.startswith("tc qdisc replace"):
                commands.append(command)
                if "parent 8001:2 " in command:
                    return SSHResult(stdout="busy", exit_code=2)
            return SSHResult(stdout="fq")

        ssh = MockSSHExecutor()
        ssh.run = run
        result = await make_handlers(ssh)["tune_tcp"](
            host="sut", interface="eth0", qdisc="fq"
        )
        assert commands == [
            f"tc qdisc replace dev eth0 parent 8001:{i} fq 2>&1" for i in (1, 2)
        ]
        tc = result["tc_qdisc"]
        assert result["status"] == "error" and not tc["ok"]
        assert "parent 8001:2: exit 2: busy" in result["errors"][0]
        assert tc["changed_parents"] == ["8001:1"]
        assert (tc["root"], tc["root_handle"]) == ("mq", "8001:")
        assert tc["leaves"] == [
            {"kind": "fq", "parent": "8001:1"},
            {"kind": "fq_codel", "parent": "8001:2"},
            {"kind": "pfifo_fast", "parent": "8001:3"},
        ]

    @pytest.mark.parametrize("readback_fails", [False, True])
    async def test_mq_transport_failure_reports_partial_state(
        self, readback_fails: bool
    ) -> None:
        show_count = 0
        commands = []

        async def run(
            host: str, command: str, timeout: int = 300, **kwargs: object
        ) -> SSHResult:
            nonlocal show_count
            if command.startswith("set -- /sys/class/net/"):
                return SSHResult(stdout="3")
            commands.append(command)
            if command.startswith("tc qdisc show"):
                show_count += 1
                if show_count == 1:
                    return SSHResult(stdout=TC_MQ_EXPLICIT)
                if readback_fails:
                    raise TimeoutError()
                return SSHResult(stdout=TC_MQ_EXPLICIT.replace("fq_codel", "fq", 1))
            if "parent 8001:2 " in command:
                raise ConnectionError("connection lost")
            return SSHResult(stdout="")

        ssh = MockSSHExecutor()
        ssh.run = run
        result = await make_handlers(ssh)["tune_tcp"](
            host="sut", interface="eth0", qdisc="fq"
        )
        assert result["status"] == "error"
        assert result["sysctls"] == {}
        assert commands == [
            "tc qdisc show dev eth0",
            "tc qdisc replace dev eth0 parent 8001:1 fq 2>&1",
            "tc qdisc replace dev eth0 parent 8001:2 fq 2>&1",
            "tc qdisc show dev eth0",
        ]
        tc = result["tc_qdisc"]
        assert not tc["ok"]
        assert "parent 8001:2: connection lost" in tc["error"]
        assert tc["attempted_parents"] == ["8001:1", "8001:2"]
        assert tc["changed_parents"] == ["8001:1"]
        assert tc["before_leaves"][0] == {"kind": "fq_codel", "parent": "8001:1"}
        if readback_fails:
            assert tc["leaves"] is None
            assert "readback eth0: TimeoutError" in tc["error"]
        else:
            assert tc["leaves"] == [
                {"kind": "fq", "parent": "8001:1"},
                *tc["before_leaves"][1:],
            ]

    @pytest.mark.parametrize("entry", ["tune_tcp", "tune_hosts"])
    @pytest.mark.parametrize("cancel_at", ["replace", "readback"])
    async def test_mq_cancellation_propagates(self, entry: str, cancel_at: str) -> None:
        commands = []

        async def run(
            host: str, command: str, timeout: int = 300, **kwargs: object
        ) -> SSHResult:
            if "/proc/sys/kernel/random/boot_id" in command:
                return SSHResult(stdout="11111111-1111-1111-1111-111111111111")
            if command == "ip link show dev eth0":
                return SSHResult(stdout="eth0")
            if command.startswith("set -- /sys/class/net/"):
                return SSHResult(stdout="3")
            commands.append(command)
            if len(commands) == 1:
                return SSHResult(stdout=TC_MQ_EXPLICIT)
            if cancel_at == "replace" or command.startswith("tc qdisc show"):
                raise asyncio.CancelledError()
            return SSHResult(stdout="")

        ssh = MockSSHExecutor()
        ssh.run = run
        target = {"host": "sut", "interface": "eth0", "qdisc": "fq"}
        kwargs = {"targets": [target]} if entry == "tune_hosts" else target
        with pytest.raises(asyncio.CancelledError):
            await make_handlers(ssh)[entry](**kwargs)
        assert len(commands) == (2 if cancel_at == "replace" else 5)

    @pytest.mark.asyncio
    async def test_qdisc_without_interface_skips_tc(self):
        commands_run = []

        async def tracking_run(host, command, timeout=300, **kwargs):
            commands_run.append(command)
            return SSHResult(stdout="fq")

        ssh = MockSSHExecutor()
        ssh.run = tracking_run  # type: ignore[method-assign]
        handlers = make_handlers(ssh)
        result = await handlers["tune_tcp"](host="10.0.0.1", qdisc="fq")
        assert result["status"] == "ok"
        assert commands_run == [
            "sysctl -n net.core.default_qdisc 2>&1",
            "sysctl -w net.core.default_qdisc=fq 2>&1",
            "sysctl -n net.core.default_qdisc 2>&1",
        ]
        assert result["tc_qdisc"] == {}

    @pytest.mark.asyncio
    async def test_sets_buffer_sizes(self):
        applied = []

        async def tracking_run(host, command, timeout=300, **kwargs):
            if "sysctl -w" in command:
                applied.append(command)
            return SSHResult(stdout="ok")

        ssh = MockSSHExecutor()
        ssh.run = tracking_run  # type: ignore[method-assign]
        handlers = make_handlers(ssh)
        await handlers["tune_tcp"](
            host="10.0.0.1", rmem_max=134217728, wmem_max=134217728
        )
        assert any("rmem_max=134217728" in c for c in applied)
        assert any("wmem_max=134217728" in c for c in applied)

    @pytest.mark.parametrize(
        ("entry", "interface"),
        [("tune_tcp", None), ("tune_tcp", "eth0"), ("tune_hosts", "eth0")],
    )
    @pytest.mark.parametrize(
        ("after", "rc", "error"),
        [
            ("fq_codel", 0, "expected 'fq', read back 'fq_codel'"),
            ("fq", 1, "readback exited 1"),
        ],
    )
    async def test_sysctl_readback_failure(
        self, entry: str, interface: str | None, after: str, rc: int, error: str
    ) -> None:
        key = "net.core.default_qdisc"
        reads = iter(
            [SSHResult(stdout="fq_codel"), SSHResult(stdout=after, exit_code=rc)]
        )
        commands = []

        async def run(
            host: str, command: str, timeout: int = 300, **kwargs: object
        ) -> SSHResult:
            commands.append(command)
            if command.startswith(f"sysctl -n {key} "):
                return next(reads)
            if command.startswith("tc qdisc show"):
                return SSHResult(stdout="qdisc fq 0: root")
            return SSHResult(stdout="ok")

        ssh = MockSSHExecutor()
        ssh.run = run
        target = {"host": "sut", "interface": interface, "qdisc": "fq"}
        args = {"targets": [target]} if entry == "tune_hosts" else target
        result = await make_handlers(ssh)[entry](**args)
        host = result["results"]["sut"] if entry == "tune_hosts" else result
        tcp = host["steps"][0]["tune_tcp"] if entry == "tune_hosts" else host
        assert f"sysctl -w {key}=fq 2>&1" in commands
        assert host["status"] == tcp["status"] == "error"
        assert f"{key}: {error}" in host["errors"][0]
        assert tcp["sysctls"][key] == {
            "before": "fq_codel",
            "after": after,
            "ok": False,
        }
        if interface:
            assert tcp["tc_qdisc"]["ok"]

    async def test_sysctl_initial_read_failure_skips_write(self) -> None:
        key = "net.core.default_qdisc"
        read = f"sysctl -n {key} 2>&1"
        ssh = MockSSHExecutor(
            results={read: SSHResult(stdout="read failed", exit_code=1)}
        )
        result = await make_handlers(ssh)["tune_tcp"](host="sut", qdisc="fq")
        assert result["status"] == "error"
        assert result["errors"] == [f"{key}: initial read exited 1: read failed"]
        assert result["sysctls"][key] == {
            "before": "read failed",
            "requested": "fq",
            "ok": False,
        }
        assert [call["command"] for call in ssh.calls] == [read]

    @pytest.mark.asyncio
    async def test_sysctl_write_failure_reported(self):
        ssh = MockSSHExecutor(
            results={
                "sysctl -w net.ipv4.tcp_congestion_control": SSHResult(
                    stdout="Permission denied", exit_code=1
                ),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["tune_tcp"](host="10.0.0.1", congestion_control="bbr")
        assert result["status"] == "error"
        assert result["errors"]

    @pytest.mark.asyncio
    async def test_extra_sysctls_applied(self):
        applied = []

        async def tracking_run(host, command, timeout=300, **kwargs):
            if "sysctl -w" in command:
                applied.append(command)
            return SSHResult(stdout="ok")

        ssh = MockSSHExecutor()
        ssh.run = tracking_run  # type: ignore[method-assign]
        handlers = make_handlers(ssh)
        await handlers["tune_tcp"](
            host="10.0.0.1",
            extra_sysctls={"net.core.rmem_max": "134217728"},
        )
        assert any("rmem_max" in c for c in applied)


# ---------------------------------------------------------------------------
# pin_irq
# ---------------------------------------------------------------------------


def _pin_handlers(tracking_run):
    ssh = MockSSHExecutor()
    read_topology = ssh.run

    async def run(host, command, timeout=300, mutating=None, **_kwargs):
        if command in CPU_TOPOLOGY_READS:
            return await read_topology(host, command, timeout, mutating=mutating)
        return await tracking_run(host, command, timeout)

    ssh.run = run
    return make_handlers(ssh)


class TestPinIrq:
    @pytest.mark.asyncio
    async def test_happy_path_ban_irq(self):
        # The ban_irq command is a base64-encoded Python script that talks to
        # the irqbalance socket API. The mock returns what the script prints:
        # the space-separated list of now-banned IRQ numbers.
        ssh = MockSSHExecutor(
            results={
                "msi_irqs": SSHResult(stdout="42\n"),
                "smp_affinity_list": SSHResult(
                    stdout=_affinity_readback("194"), exit_code=0
                ),
                "base64": SSHResult(stdout="42"),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["pin_irq"](
            host="10.0.0.1", interface="eno16695np0", cpus=[194]
        )
        assert result["status"] == "ok"
        assert result["irq_numbers"] == [42]
        assert result["assignments"] == [
            {
                "irq": 42,
                "cpu": 194,
                "smp": "194",
                "effective": "194",
                "effective_matches": True,
            }
        ]
        assert result["warnings"] == []
        assert result["irqbalance"]["mode"] == "ban_irq"
        assert result["irqbalance"]["status"] == "banned"

    @pytest.mark.asyncio
    async def test_assignments_report_smp_and_effective_readback(self):
        commands = []

        async def tracking_run(
            host: str, command: str, timeout: int = 300, *, mutating: bool | None = None
        ) -> SSHResult:
            commands.append(command)
            if "msi_irqs" in command:
                return SSHResult(stdout="407\n408\n")
            if "base64" in command:
                return SSHResult(stdout="407 408")
            if JSON_IRQ_AFFINITY_READBACK in command:
                cpu = "194" if "/proc/irq/407/" in command else "195"
                return SSHResult(stdout=_affinity_readback(cpu))
            return SSHResult(stdout="", exit_code=0)

        handlers = _pin_handlers(tracking_run)
        result = await handlers["pin_irq"](
            host="10.0.0.1", interface="eno16695np0", cpus=[194, 195]
        )
        assert result["status"] == "ok"
        assert result["assignments"] == [
            {
                "irq": 407,
                "cpu": 194,
                "smp": "194",
                "effective": "194",
                "effective_matches": True,
            },
            {
                "irq": 408,
                "cpu": 195,
                "smp": "195",
                "effective": "195",
                "effective_matches": True,
            },
        ]
        readback_cmds = [
            command for command in commands if JSON_IRQ_AFFINITY_READBACK in command
        ]
        assert readback_cmds
        assert all("effective_affinity_list" in cmd for cmd in readback_cmds)
        assert all(
            '{"smp":"%s","effective":"%s"}' in command for command in readback_cmds
        )

    @pytest.mark.asyncio
    async def test_wider_effective_affinity_is_warning_not_error(self):
        async def tracking_run(
            host: str, command: str, timeout: int = 300, *, mutating: bool | None = None
        ) -> SSHResult:
            if "msi_irqs" in command:
                return SSHResult(stdout="407\n")
            if "base64" in command:
                return SSHResult(stdout="407")
            if JSON_IRQ_AFFINITY_READBACK in command:
                # Managed IRQ accepted smp_affinity_list but the effective set
                # is still the whole CPU range.
                return SSHResult(stdout=_affinity_readback("193", "0-767"))
            return SSHResult(stdout="", exit_code=0)

        handlers = _pin_handlers(tracking_run)
        result = await handlers["pin_irq"](
            host="10.0.0.1", interface="eno16695np0", cpus=[193]
        )
        assert result["status"] == "ok"
        assert result["errors"] == []
        assert result["applied_cpus"] == [193]
        assert result["assignments"] == [
            {
                "irq": 407,
                "cpu": 193,
                "smp": "193",
                "effective": "0-767",
                "effective_matches": False,
            }
        ]
        assert any(
            "effective_affinity_list differs for IRQ 407" in warning
            and "pinned 193" in warning
            for warning in result["warnings"]
        )

    @pytest.mark.parametrize(
        "readback",
        [_affinity_readback("193", ""), '{"smp":"193"}'],
        ids=["empty", "absent"],
    )
    @pytest.mark.asyncio
    async def test_empty_or_absent_effective_affinity_is_unavailable(self, readback):
        async def tracking_run(
            host: str, command: str, timeout: int = 300, *, mutating: bool | None = None
        ) -> SSHResult:
            if "msi_irqs" in command:
                return SSHResult(stdout="407\n")
            if "base64" in command:
                return SSHResult(stdout="407")
            if JSON_IRQ_AFFINITY_READBACK in command:
                return SSHResult(stdout=readback)
            return SSHResult(stdout="", exit_code=0)

        handlers = _pin_handlers(tracking_run)
        result = await handlers["pin_irq"](
            host="10.0.0.1", interface="eno16695np0", cpus=[193]
        )
        assert result["status"] == "ok"
        assert result["errors"] == []
        assert result["warnings"] == []
        assert result["applied_cpus"] == [193]
        assert result["assignments"] == [
            {
                "irq": 407,
                "cpu": 193,
                "smp": "193",
                "effective": None,
                "effective_matches": None,
            }
        ]

    @pytest.mark.asyncio
    async def test_uses_smp_affinity_list_not_hex_mask(self):
        """Regression test: pin_irq must use smp_affinity_list (plain CPU
        number) rather than smp_affinity (hex bitmask). On systems with large
        CPU counts (e.g. 768 CPUs), the raw large hex number for high-numbered
        CPUs is silently rejected by the kernel — confirmed live on a 768-CPU
        host with CPU 192 (1<<192 hex string fails, smp_affinity_list succeeds)."""
        commands_run = []

        async def tracking_run(
            host: str, command: str, timeout: int = 300, *, mutating: bool | None = None
        ) -> SSHResult:
            commands_run.append(command)
            if "msi_irqs" in command:
                return SSHResult(stdout="408\n")
            if JSON_IRQ_AFFINITY_READBACK in command:
                return SSHResult(stdout=_affinity_readback("2"))
            return SSHResult(stdout="", exit_code=0)

        handlers = _pin_handlers(tracking_run)
        result = await handlers["pin_irq"](
            host="10.0.0.1", interface="ens1f0np0", cpus=[2]
        )
        assert result["status"] == "ok"
        affinity_writes = [
            c for c in commands_run if "smp_affinity_list" in c and "echo" in c
        ]
        assert len(affinity_writes) == 1
        assert "echo 2 >" in affinity_writes[0]
        assert "smp_affinity_list" in affinity_writes[0]
        assert "0x" not in affinity_writes[0]

    @pytest.mark.asyncio
    async def test_ban_irq_dedupes_existing_entries(self):
        """Re-running pin_irq against the same device (retry, or a prior run
        that failed partway through the smp_affinity writes but still ran the
        irqbalance ban step) must not lose IRQs banned by other devices.
        The ban script queries the socket for existing banned IRQs, merges,
        and sends the combined list. The mock simulates the script's output
        for a host that already had IRQ 999 banned by another device."""

        async def tracking_run(
            host: str, command: str, timeout: int = 300, *, mutating: bool | None = None
        ) -> SSHResult:
            if "msi_irqs" in command:
                return SSHResult(stdout="407\n408\n")
            if "base64" in command:
                # Script merges {407,408} with existing {999} → prints all three
                return SSHResult(stdout="407 408 999")
            if JSON_IRQ_AFFINITY_READBACK in command:
                return SSHResult(stdout=_affinity_readback("2"))
            return SSHResult(stdout="", exit_code=0)

        handlers = _pin_handlers(tracking_run)
        result = await handlers["pin_irq"](
            host="10.0.0.1", interface="ens1f0np0", cpus=[2]
        )
        assert result["status"] == "ok"
        banned = result["irqbalance"]["banned_interrupts"]
        assert banned == "407 408 999"

    @pytest.mark.asyncio
    async def test_msi_irqs_discovery_ignores_proc_interrupts_naming(self):
        """Primary regression test for #496/#499: msi_irqs discovery must
        succeed even when /proc/interrupts uses PCI-address naming (mlx5)
        with no interface name present at all."""
        ssh = MockSSHExecutor(
            results={
                "msi_irqs": SSHResult(stdout="407\n408\n"),
                "/proc/interrupts": SSHResult(stdout=PROC_INTERRUPTS_MLX5),
                "smp_affinity_list": SSHResult(
                    stdout=_affinity_readback("2"), exit_code=0
                ),
                "base64": SSHResult(stdout="407 408"),
                "systemctl restart irqbalance": SSHResult(stdout="", exit_code=0),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["pin_irq"](
            host="10.0.0.1", interface="ens1f0np0", cpus=[2]
        )
        assert result["status"] == "ok"
        assert result["irq_numbers"] == [407, 408]

    @pytest.mark.asyncio
    async def test_msi_irqs_filters_inactive_vectors(self):
        """Regression test: msi_irqs/ lists all allocated MSI-X vectors but
        many NICs (ConnectX, etc.) allocate far more than the driver uses.
        Inactive vectors have no /proc/irq/N/ entry; smp_affinity writes fail.
        Only vectors present in /proc/irq/ should be pinned."""
        ssh = MockSSHExecutor(
            results={
                "msi_irqs": SSHResult(
                    stdout="\n".join(str(i) for i in range(1306, 1370))
                ),
                "ls /proc/irq/": SSHResult(stdout="0\n1\n1306\n1307\n1308\n"),
                "smp_affinity_list": SSHResult(
                    stdout=_affinity_readback("192"), exit_code=0
                ),
                "base64": SSHResult(stdout="1306 1307 1308"),
                "systemctl restart irqbalance": SSHResult(stdout="", exit_code=0),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["pin_irq"](
            host="10.0.0.1", interface="eno16695np0", cpus=[192]
        )
        assert result["status"] == "ok"
        assert result["irq_numbers"] == [1306, 1307, 1308]
        assert len(result["assignments"]) == 3
        assert not result["errors"]

    @pytest.mark.asyncio
    async def test_falls_back_to_proc_interrupts_by_pci_when_msi_irqs_missing(self):
        ssh = MockSSHExecutor(
            results={
                "msi_irqs": SSHResult(
                    stdout="ls: cannot access: No such file or directory",
                    exit_code=2,
                ),
                "basename": SSHResult(stdout="0000:21:00.0"),
                "/proc/interrupts": SSHResult(stdout=PROC_INTERRUPTS_MLX5),
                "smp_affinity_list": SSHResult(
                    stdout=_affinity_readback("2"), exit_code=0
                ),
                "base64": SSHResult(stdout="407 408"),
                "systemctl restart irqbalance": SSHResult(stdout="", exit_code=0),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["pin_irq"](
            host="10.0.0.1", interface="ens1f0np0", cpus=[2]
        )
        assert result["status"] == "ok"
        assert result["irq_numbers"] == [407, 408]
        assert result["pci"] == "0000:21:00.0"

    @pytest.mark.asyncio
    async def test_explicit_irqs_skips_discovery(self):
        commands_run = []

        async def tracking_run(
            host: str, command: str, timeout: int = 300, *, mutating: bool | None = None
        ) -> SSHResult:
            commands_run.append(command)
            if JSON_IRQ_AFFINITY_READBACK in command:
                return SSHResult(stdout=_affinity_readback("2"))
            return SSHResult(stdout="", exit_code=0)

        handlers = _pin_handlers(tracking_run)
        result = await handlers["pin_irq"](host="10.0.0.1", irqs=[407], cpus=[2])
        assert result["status"] == "ok"
        assert result["irq_numbers"] == [407]
        assert not any("msi_irqs" in c or "/proc/interrupts" in c for c in commands_run)

    @pytest.mark.asyncio
    async def test_requires_device_identifier(self):
        ssh = MockSSHExecutor()
        handlers = make_handlers(ssh)
        result = await handlers["pin_irq"](host="10.0.0.1", cpus=[2])
        assert result["status"] == "error"
        assert "interface, pci, or irqs" in result["errors"][0]

    @pytest.mark.asyncio
    async def test_no_irqs_found_returns_error(self):
        ssh = MockSSHExecutor(
            results={
                "msi_irqs": SSHResult(
                    stdout="ls: cannot access: No such file or directory",
                    exit_code=2,
                ),
                "/proc/interrupts": SSHResult(stdout="  0:  19  timer\n"),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["pin_irq"](
            host="10.0.0.1", interface="eno16695np0", cpus=[194]
        )
        assert result["status"] == "error"
        assert "No IRQs found" in result["errors"][0]

    @pytest.mark.asyncio
    async def test_explicit_cpu_list_round_robins(self):
        # Readback must return the CPU that was written for each IRQ.
        irq_to_cpu = {407: 2, 408: 3, 409: 2}

        async def tracking_run(
            host: str, command: str, timeout: int = 300, *, mutating: bool | None = None
        ) -> SSHResult:
            if "msi_irqs" in command:
                return SSHResult(stdout="407\n408\n409\n")
            if JSON_IRQ_AFFINITY_READBACK in command:
                for irq, cpu in irq_to_cpu.items():
                    if f"/proc/irq/{irq}/" in command:
                        return SSHResult(stdout=_affinity_readback(str(cpu)))
            return SSHResult(stdout="", exit_code=0)

        handlers = _pin_handlers(tracking_run)
        result = await handlers["pin_irq"](
            host="10.0.0.1", interface="ens1f0np0", cpus=[2, 3]
        )
        assert result["status"] == "ok"
        assert result["assignments"] == [
            {
                "irq": 407,
                "cpu": 2,
                "smp": "2",
                "effective": "2",
                "effective_matches": True,
            },
            {
                "irq": 408,
                "cpu": 3,
                "smp": "3",
                "effective": "3",
                "effective_matches": True,
            },
            {
                "irq": 409,
                "cpu": 2,
                "smp": "2",
                "effective": "2",
                "effective_matches": True,
            },
        ]

    @pytest.mark.asyncio
    async def test_auto_detects_local_numa_node(self):
        ssh = MockSSHExecutor(
            results={
                "msi_irqs": SSHResult(stdout="407\n"),
                "numa_node": SSHResult(stdout="1"),
                "cpulist": SSHResult(stdout="192-199"),
                "smp_affinity_list": SSHResult(
                    stdout=_affinity_readback("192"), exit_code=0
                ),
                "base64": SSHResult(stdout="407 408"),
                "systemctl restart irqbalance": SSHResult(stdout="", exit_code=0),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["pin_irq"](host="10.0.0.1", interface="ens1f0np0")
        assert result["status"] == "ok"
        assert result["target_mode"].startswith("numa_node:1")
        assert result["assignments"] == [
            {
                "irq": 407,
                "cpu": 192,
                "smp": "192",
                "effective": "192",
                "effective_matches": True,
            }
        ]

    @pytest.mark.asyncio
    async def test_explicit_numa_node_skips_local_detection(self):
        commands_run = []

        async def tracking_run(
            host: str, command: str, timeout: int = 300, *, mutating: bool | None = None
        ) -> SSHResult:
            commands_run.append(command)
            if "msi_irqs" in command:
                return SSHResult(stdout="407\n408\n")
            if "cpulist" in command:
                return SSHResult(stdout="64-71")
            if JSON_IRQ_AFFINITY_READBACK in command:
                cpu = "64" if "/407/" in command else "65"
                return SSHResult(stdout=_affinity_readback(cpu))
            return SSHResult(stdout="", exit_code=0)

        handlers = _pin_handlers(tracking_run)
        result = await handlers["pin_irq"](
            host="10.0.0.1", interface="ens1f0np0", numa_node=2
        )
        assert result["status"] == "ok"
        # Explicit numa_node must skip the local-node auto-detection read.
        assert not any("cat" in c and "/device/numa_node" in c for c in commands_run)
        assert result["target_mode"] == "numa_node:2"
        assert result["assignments"] == [
            {
                "irq": 407,
                "cpu": 64,
                "smp": "64",
                "effective": "64",
                "effective_matches": True,
            },
            {
                "irq": 408,
                "cpu": 65,
                "smp": "65",
                "effective": "65",
                "effective_matches": True,
            },
        ]

    @pytest.mark.asyncio
    async def test_disable_mode_masks_irqbalance(self):
        commands_run = []

        async def tracking_run(
            host: str, command: str, timeout: int = 300, *, mutating: bool | None = None
        ) -> SSHResult:
            commands_run.append(command)
            if "msi_irqs" in command:
                return SSHResult(stdout="42\n")
            if JSON_IRQ_AFFINITY_READBACK in command:
                return SSHResult(stdout=_affinity_readback("194"))
            return SSHResult(stdout="", exit_code=0)

        handlers = _pin_handlers(tracking_run)
        result = await handlers["pin_irq"](
            host="10.0.0.1",
            interface="eno16695np0",
            cpus=[194],
            irqbalance_mode="disable",
        )
        assert result["status"] == "ok"
        assert result["irqbalance"]["mode"] == "disable"
        assert any("mask irqbalance" in c for c in commands_run)

    @pytest.mark.asyncio
    async def test_ban_cpu_bans_union_of_used_cpus(self):
        commands_run = []

        async def tracking_run(
            host: str, command: str, timeout: int = 300, *, mutating: bool | None = None
        ) -> SSHResult:
            commands_run.append(command)
            if "msi_irqs" in command:
                return SSHResult(stdout="407\n408\n")
            if command == _irqbalance_cpu_command([2, 3]):
                return SSHResult(
                    stdout='{"status":"banned","banned_cpus_mask":"0000000c"}'
                )
            if JSON_IRQ_AFFINITY_READBACK in command:
                cpu = "2" if "/407/" in command else "3"
                return SSHResult(stdout=_affinity_readback(cpu))
            return SSHResult(stdout="", exit_code=0)

        handlers = _pin_handlers(tracking_run)
        result = await handlers["pin_irq"](
            host="10.0.0.1",
            interface="ens1f0np0",
            cpus=[2, 3],
            irqbalance_mode="ban_cpu",
        )
        assert result["status"] == "ok"
        assert result["irqbalance"]["mode"] == "ban_cpu"
        mask = int(result["irqbalance"]["banned_cpus_mask"], 16)
        assert mask == (1 << 2) | (1 << 3)

    @pytest.mark.asyncio
    async def test_verify_catches_silent_affinity_ignore(self):
        """Regression test: some drivers silently ignore smp_affinity_list writes
        (write returns exit=0 but affinity doesn't change). Readback verify must
        catch this and report an error rather than silently claiming success."""

        async def tracking_run(
            host: str, command: str, timeout: int = 300, *, mutating: bool | None = None
        ) -> SSHResult:
            if "msi_irqs" in command:
                return SSHResult(stdout="407\n")
            if JSON_IRQ_AFFINITY_READBACK in command:
                # Readback shows a different CPU than what was requested
                return SSHResult(stdout=_affinity_readback("0"))
            return SSHResult(stdout="", exit_code=0)

        handlers = _pin_handlers(tracking_run)
        result = await handlers["pin_irq"](
            host="10.0.0.1", interface="ens1f0np0", cpus=[192]
        )
        assert result["status"] == "error"
        assert result["assignments"] == []
        assert any("verify failed" in e for e in result["errors"])

    @pytest.mark.asyncio
    async def test_inactive_irqbalance_is_success(self):
        """Issue #1449: irqbalance already being inactive is a no-op, not an
        error. The ban step has nothing to override the pin, so pin_irq must
        still report success."""
        ssh = MockSSHExecutor(
            results={
                "msi_irqs": SSHResult(stdout="42\n"),
                "smp_affinity_list": SSHResult(
                    stdout=_affinity_readback("194"), exit_code=0
                ),
                "base64": SSHResult(stdout="IRQBALANCE_INACTIVE"),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["pin_irq"](
            host="10.0.0.1", interface="eno16695np0", cpus=[194]
        )
        assert result["status"] == "ok"
        assert result["errors"] == []
        assert result["irqbalance"]["status"] == "not_running"
        assert "inactive" in result["irqbalance"]["note"]

    @pytest.mark.asyncio
    async def test_echoes_requested_and_applied_cpus(self):
        async def tracking_run(
            host: str, command: str, timeout: int = 300, *, mutating: bool | None = None
        ) -> SSHResult:
            if "msi_irqs" in command:
                return SSHResult(stdout="407\n408\n409\n")
            if "base64" in command:
                return SSHResult(stdout="407 408 409")
            if JSON_IRQ_AFFINITY_READBACK in command:
                for irq, cpu in ((407, 192), (408, 193), (409, 192)):
                    if f"/proc/irq/{irq}/" in command:
                        return SSHResult(stdout=_affinity_readback(str(cpu)))
            return SSHResult(stdout="", exit_code=0)

        handlers = _pin_handlers(tracking_run)
        result = await handlers["pin_irq"](
            host="10.0.0.1", interface="eno16695np0", cpus=[192, 193]
        )
        assert result["status"] == "ok"
        assert result["requested_cpus"] == [192, 193]
        assert result["applied_cpus"] == [192, 193]

    @pytest.mark.asyncio
    async def test_errors_when_requested_cpu_set_not_fully_applied(self):
        ssh = MockSSHExecutor(results={"msi_irqs": SSHResult(stdout="407\n408\n")})
        result = await make_handlers(ssh)["pin_irq"](
            host="10.0.0.1", interface="eno16695np0", cpus=[192, 193, 194]
        )
        assert result["status"] == "error"
        assert result["applied_cpus"] == []
        assert "2 IRQ(s) for 3 explicitly requested CPU(s)" in result["errors"][0]

    @pytest.mark.parametrize("mode", ["ban_irq", "ban_cpu", "disable"])
    async def test_rejects_more_explicit_cpus_than_irqs_before_mutation(
        self, mode: str
    ) -> None:
        ssh = MockSSHExecutor()
        result = await make_handlers(ssh)["pin_irq"](
            host="10.0.0.1", irqs=[42], cpus=[2, 3], irqbalance_mode=mode
        )
        assert result["status"] == "error"
        assert result["applied_cpus"] == []
        assert "1 IRQ(s) for 2 explicitly requested CPU(s)" in result["errors"][0]
        assert not ssh.calls

    @pytest.mark.asyncio
    async def test_errors_when_live_affinity_widens_beyond_requested(self):
        """Issue #1449: a live affinity mask that includes CPUs outside the
        requested list must fail pin_irq, not be accepted because the intended
        CPU is present in the mask."""

        async def tracking_run(
            host: str, command: str, timeout: int = 300, *, mutating: bool | None = None
        ) -> SSHResult:
            if "msi_irqs" in command:
                return SSHResult(stdout="407\n")
            if "base64" in command:
                return SSHResult(stdout="407")
            if JSON_IRQ_AFFINITY_READBACK in command:
                # Kernel kept a wider mask than the single requested CPU.
                return SSHResult(stdout=_affinity_readback("193-255", "193"))
            return SSHResult(stdout="", exit_code=0)

        handlers = _pin_handlers(tracking_run)
        result = await handlers["pin_irq"](
            host="10.0.0.1", interface="eno16695np0", cpus=[193]
        )
        assert result["status"] == "error"
        assert result["assignments"] == []
        assert any("widened" in e and "194" in e for e in result["errors"])


# ---------------------------------------------------------------------------
# reset_irq_pinning
# ---------------------------------------------------------------------------


class TestResetIrqPinning:
    @pytest.mark.asyncio
    async def test_reset_restores_default_affinity_and_clears_matching_ban(self):
        commands_run = []

        async def tracking_run(
            host: str, command: str, timeout: int = 300, *, mutating: bool | None = None
        ) -> SSHResult:
            commands_run.append(command)
            if "msi_irqs" in command:
                return SSHResult(stdout="407\n408\n")
            if "default_smp_affinity" in command:
                return SSHResult(stdout="ffffffff")
            if JSON_RESET_AFFINITY_READBACK in command:
                return SSHResult(stdout=_reset_affinity_readback("ff", "0-767"))
            return SSHResult(stdout="", exit_code=0)

        ssh = MockSSHExecutor()
        ssh.run = tracking_run  # type: ignore[method-assign]
        handlers = make_handlers(ssh)
        result = await handlers["reset_irq_pinning"](
            host="10.0.0.1", interface="ens1f0np0"
        )
        assert result["status"] == "ok"
        assert any("restored to default" in a for a in result["applied"])
        assert any("unmasked and restarted" in a for a in result["applied"])
        assert any("All irqbalance CPU bans cleared" in a for a in result["applied"])
        assert _irqbalance_cpu_command([], clear=True) in commands_run

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mechanism", ["runtime_override", "config_restart"])
    async def test_reset_clears_banned_cpus_when_given(self, mechanism: str) -> None:
        async def tracking_run(
            host: str, command: str, timeout: int = 300, *, mutating: bool | None = None
        ) -> SSHResult:
            if "msi_irqs" in command:
                return SSHResult(stdout="407\n")
            if command == _irqbalance_cpu_command([2, 3], clear=True):
                return SSHResult(
                    stdout=json.dumps({"mechanism": mechanism, "status": "banned"})
                )
            if JSON_RESET_AFFINITY_READBACK in command:
                return SSHResult(stdout=_reset_affinity_readback("ff", "0-767"))
            return SSHResult(stdout="", exit_code=0)

        ssh = MockSSHExecutor()
        ssh.run = tracking_run  # type: ignore[method-assign]
        handlers = make_handlers(ssh)
        result = await handlers["reset_irq_pinning"](
            host="10.0.0.1", interface="ens1f0np0", cpus=[2, 3]
        )
        assert result["status"] == "ok"
        assert result["irqbalance"]["mechanism"] == mechanism
        assert any("IRQBALANCE_BANNED_CPULIST cleared" in a for a in result["applied"])

    @pytest.mark.asyncio
    async def test_reset_requires_device_identifier(self):
        ssh = MockSSHExecutor()
        handlers = make_handlers(ssh)
        result = await handlers["reset_irq_pinning"](host="10.0.0.1")
        assert result["status"] == "error"
        assert result["readback"] == []

    @pytest.mark.asyncio
    async def test_reset_accepts_name_pattern_alone(self):
        async def tracking_run(
            host: str, command: str, timeout: int = 300, *, mutating: bool | None = None
        ) -> SSHResult:
            if "awk" in command:
                return SSHResult(stdout=IRQ_NAME_LINES)
            if "default_smp_affinity" in command:
                return SSHResult(stdout="ffffffff")
            if JSON_RESET_AFFINITY_READBACK in command:
                return SSHResult(stdout=_reset_affinity_readback("ff", "0-767"))
            return SSHResult(stdout="", exit_code=0)

        ssh = MockSSHExecutor()
        ssh.run = tracking_run  # type: ignore[method-assign]
        handlers = make_handlers(ssh)
        result = await handlers["reset_irq_pinning"](
            host="10.0.0.1", name_pattern="mlx5_comp0@"
        )
        assert result["status"] == "ok"
        assert not any("Must provide" in e for e in result["errors"])
        assert any("restored to default" in a for a in result["applied"])

    @pytest.mark.asyncio
    async def test_reset_reports_readback_masks(self):
        commands = []

        async def tracking_run(
            host: str, command: str, timeout: int = 300, *, mutating: bool | None = None
        ) -> SSHResult:
            commands.append(command)
            if "msi_irqs" in command:
                return SSHResult(stdout="407\n")
            if "default_smp_affinity" in command:
                return SSHResult(stdout="ffffffff")
            if JSON_RESET_AFFINITY_READBACK in command:
                return SSHResult(stdout=_reset_affinity_readback("ff", "0-767"))
            return SSHResult(stdout="", exit_code=0)

        ssh = MockSSHExecutor()
        ssh.run = tracking_run  # type: ignore[method-assign]
        handlers = make_handlers(ssh)
        result = await handlers["reset_irq_pinning"](
            host="10.0.0.1", interface="ens1f0np0"
        )
        assert result["status"] == "ok"
        assert result["readback"] == [
            {
                "irq": 407,
                "smp_affinity": "ff",
                "effective_affinity_list": "0-767",
            }
        ]
        assert any(
            "readback: smp_affinity='ff', effective_affinity_list='0-767'" in a
            for a in result["applied"]
        )
        readback_cmd = next(
            command for command in commands if JSON_RESET_AFFINITY_READBACK in command
        )
        assert "/proc/irq/407/smp_affinity" in readback_cmd
        assert "/proc/irq/407/effective_affinity_list" in readback_cmd
        assert JSON_RESET_AFFINITY_READBACK in readback_cmd

    @pytest.mark.asyncio
    async def test_reset_allows_missing_effective_readback(self):
        async def tracking_run(
            host: str, command: str, timeout: int = 300, *, mutating: bool | None = None
        ) -> SSHResult:
            if "msi_irqs" in command:
                return SSHResult(stdout="407\n")
            if "default_smp_affinity" in command:
                return SSHResult(stdout="ffffffff")
            if JSON_RESET_AFFINITY_READBACK in command:
                return SSHResult(stdout=_reset_affinity_readback("ff", ""))
            return SSHResult(stdout="", exit_code=0)

        ssh = MockSSHExecutor()
        ssh.run = tracking_run  # type: ignore[method-assign]
        handlers = make_handlers(ssh)
        result = await handlers["reset_irq_pinning"](
            host="10.0.0.1", interface="ens1f0np0"
        )
        assert result["status"] == "ok"
        assert result["errors"] == []
        assert result["readback"] == [
            {
                "irq": 407,
                "smp_affinity": "ff",
                "effective_affinity_list": None,
            }
        ]
        assert any(
            "readback: smp_affinity='ff', effective_affinity_list=unknown" in item
            for item in result["applied"]
        )

    @pytest.mark.asyncio
    async def test_reset_errors_on_unparseable_readback(self):
        async def tracking_run(
            host: str, command: str, timeout: int = 300, *, mutating: bool | None = None
        ) -> SSHResult:
            if "msi_irqs" in command:
                return SSHResult(stdout="407\n")
            if "default_smp_affinity" in command:
                return SSHResult(stdout="ffffffff")
            if JSON_RESET_AFFINITY_READBACK in command:
                return SSHResult(stdout="not-json")
            return SSHResult(stdout="", exit_code=0)

        ssh = MockSSHExecutor()
        ssh.run = tracking_run  # type: ignore[method-assign]
        handlers = make_handlers(ssh)
        result = await handlers["reset_irq_pinning"](
            host="10.0.0.1", interface="ens1f0np0"
        )
        assert result["status"] == "error"
        assert result["readback"] == []
        assert any(
            "affinity readback failed for IRQ 407" in e for e in result["errors"]
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("smp_affinity", "effective_affinity_list", "error_fragment"),
        [
            ("not-hex", "0-767", "unparseable smp_affinity mask"),
            ("ff", "not-a-cpulist", "unparseable effective_affinity_list"),
        ],
    )
    async def test_reset_errors_on_invalid_readback_format(
        self, smp_affinity, effective_affinity_list, error_fragment
    ):
        async def tracking_run(
            host: str, command: str, timeout: int = 300, *, mutating: bool | None = None
        ) -> SSHResult:
            if "msi_irqs" in command:
                return SSHResult(stdout="407\n")
            if "default_smp_affinity" in command:
                return SSHResult(stdout="ffffffff")
            if JSON_RESET_AFFINITY_READBACK in command:
                return SSHResult(
                    stdout=_reset_affinity_readback(
                        smp_affinity, effective_affinity_list
                    )
                )
            return SSHResult(stdout="", exit_code=0)

        ssh = MockSSHExecutor()
        ssh.run = tracking_run  # type: ignore[method-assign]
        handlers = make_handlers(ssh)
        result = await handlers["reset_irq_pinning"](
            host="10.0.0.1", interface="ens1f0np0"
        )
        assert result["status"] == "error"
        assert result["readback"] == []
        assert any(error_fragment in e for e in result["errors"])

    @pytest.mark.asyncio
    async def test_reset_no_irqs_found_returns_error(self):
        ssh = MockSSHExecutor(
            results={
                "msi_irqs": SSHResult(
                    stdout="ls: cannot access: No such file or directory",
                    exit_code=2,
                ),
                "/proc/interrupts": SSHResult(stdout="  0:  19  timer\n"),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["reset_irq_pinning"](
            host="10.0.0.1", interface="eno16695np0"
        )
        assert result["status"] == "error"
        assert result["readback"] == []


# ---------------------------------------------------------------------------
# verify_host_tuning
# ---------------------------------------------------------------------------


class TestVerifyHostTuning:
    @pytest.mark.asyncio
    async def test_all_correct(self):
        ssh = MockSSHExecutor(
            results={
                "net.ipv4.tcp_congestion_control": SSHResult(stdout="bbr"),
                "tc qdisc show": SSHResult(stdout="qdisc fq 8001: root refcnt 2"),
                "ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE),
                "/proc/interrupts": SSHResult(stdout=PROC_INTERRUPTS_ONE_QUEUE),
                "smp_affinity_list": SSHResult(stdout="194"),
                "is-enabled irqbalance": SSHResult(stdout="masked", exit_code=1),
                "is-active irqbalance": SSHResult(stdout="inactive"),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["verify_host_tuning"](
            host="10.0.0.1",
            interface="eno16695np0",
            expected={
                "congestion_control": "bbr",
                "qdisc": "fq",
                "channels": 1,
                "irq_assignments": [{"irq": 42, "cpu": 194}],
                "irqbalance_mode": "disable",
            },
        )
        assert result["all_ok"] is True
        assert result["checks"]["net.ipv4.tcp_congestion_control"]["ok"] is True
        assert result["checks"]["qdisc"]["ok"] is True
        assert result["checks"]["channels"]["ok"] is True
        assert result["checks"]["irq"]["ok"] is True

    @pytest.mark.asyncio
    async def test_channels_rx_tx_summed_when_no_combined(self):
        """Drivers exposing RX/TX instead of Combined are compared by sum."""
        ssh = MockSSHExecutor(
            results={
                "tc qdisc show": SSHResult(stdout="qdisc fq 8001: root refcnt 2"),
                "ethtool -l": SSHResult(stdout=ETHTOOL_L_RX_TX_ONLY),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["verify_host_tuning"](
            host="10.0.0.1",
            interface="eno16695np0",
            expected={"channels": 8},
        )
        assert result["checks"]["channels"]["actual"] == 8
        assert result["checks"]["channels"]["ok"] is True

    @pytest.mark.asyncio
    async def test_irq_mismatch_detected(self):
        ssh = MockSSHExecutor(
            results={
                "net.ipv4.tcp_congestion_control": SSHResult(stdout="bbr"),
                "tc qdisc show": SSHResult(stdout="qdisc fq 8001: root refcnt 2"),
                "ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE),
                "/proc/interrupts": SSHResult(stdout=PROC_INTERRUPTS_TWO_QUEUES),
                "smp_affinity_list": SSHResult(stdout="3"),
                "is-active irqbalance": SSHResult(stdout="inactive"),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["verify_host_tuning"](
            host="10.0.0.1",
            interface="eno16695np0",
            expected={
                "irq_assignments": [
                    {"irq": 42, "cpu": 194},
                    {"irq": 43, "cpu": 195},
                ]
            },
        )
        assert result["all_ok"] is False
        assert len(result["checks"]["irq"]["mismatches"]) == 2

    @pytest.mark.asyncio
    async def test_mtu_and_ip_pass_from_live_interface_state(self):
        ssh = MockSSHExecutor(
            results={
                "net.ipv4.tcp_congestion_control": SSHResult(stdout="bbr"),
                "tc qdisc show": SSHResult(stdout="qdisc fq 8001: root refcnt 2"),
                "ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE),
                "ip link show": SSHResult(
                    stdout="4: eno16695np0: <BROADCAST,MULTICAST,UP,LOWER_UP> "
                    "mtu 1500 qdisc fq state UP"
                ),
                "ip addr show": SSHResult(
                    stdout="    inet 192.168.131.9/24 brd 192.168.131.255 scope global noprefixroute eno16695np0"
                ),
                "/proc/interrupts": SSHResult(stdout=PROC_INTERRUPTS_ONE_QUEUE),
                "smp_affinity_list": SSHResult(stdout="194"),
                "is-active irqbalance": SSHResult(stdout="inactive"),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["verify_host_tuning"](
            host="10.0.0.1",
            interface="eno16695np0",
            expected={"mtu": 1500, "ip": "192.168.131.9/24"},
        )

        assert result["all_ok"] is True
        assert result["checks"]["mtu"] == {
            "actual": 1500,
            "expected": 1500,
            "ok": True,
        }
        assert result["checks"]["ip"] == {
            "actual": ["192.168.131.9"],
            "actual_interfaces": ["192.168.131.9/24"],
            "expected": "192.168.131.9/24",
            "ok": True,
        }

    @pytest.mark.asyncio
    async def test_mtu_and_ip_mismatch_fail_live_interface_gate(self):
        ssh = MockSSHExecutor(
            results={
                "net.ipv4.tcp_congestion_control": SSHResult(stdout="bbr"),
                "tc qdisc show": SSHResult(stdout="qdisc fq 8001: root refcnt 2"),
                "ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE),
                "ip link show": SSHResult(
                    stdout="4: eno16695np0: <BROADCAST,MULTICAST,UP,LOWER_UP> "
                    "mtu 9000 qdisc fq state UP"
                ),
                "ip addr show": SSHResult(
                    stdout="    inet 192.168.131.10/24 brd 192.168.131.255 scope global noprefixroute eno16695np0"
                ),
                "/proc/interrupts": SSHResult(stdout=PROC_INTERRUPTS_ONE_QUEUE),
                "smp_affinity_list": SSHResult(stdout="194"),
                "is-active irqbalance": SSHResult(stdout="inactive"),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["verify_host_tuning"](
            host="10.0.0.1",
            interface="eno16695np0",
            expected={"mtu": 1500, "ip": "192.168.131.9"},
        )

        assert result["all_ok"] is False
        assert result["checks"]["mtu"]["actual"] == 9000
        assert result["checks"]["mtu"]["ok"] is False
        assert result["checks"]["ip"]["actual"] == ["192.168.131.10"]
        assert result["checks"]["ip"]["actual_interfaces"] == ["192.168.131.10/24"]
        assert result["checks"]["ip"]["ok"] is False

    @pytest.mark.asyncio
    async def test_ip_prefix_mismatch_fails_live_interface_gate(self):
        ssh = MockSSHExecutor(
            results={
                "net.ipv4.tcp_congestion_control": SSHResult(stdout="bbr"),
                "tc qdisc show": SSHResult(stdout="qdisc fq 8001: root refcnt 2"),
                "ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE),
                "ip link show": SSHResult(
                    stdout="4: eno16695np0: <BROADCAST,MULTICAST,UP,LOWER_UP> "
                    "mtu 1500 qdisc fq state UP"
                ),
                "ip addr show": SSHResult(
                    stdout="    inet 192.168.131.9/32 brd 192.168.131.9 scope global eno16695np0"
                ),
                "/proc/interrupts": SSHResult(stdout=PROC_INTERRUPTS_ONE_QUEUE),
                "smp_affinity_list": SSHResult(stdout="194"),
                "is-active irqbalance": SSHResult(stdout="inactive"),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["verify_host_tuning"](
            host="10.0.0.1",
            interface="eno16695np0",
            expected={"ip": "192.168.131.9/24"},
        )

        assert result["all_ok"] is False
        assert result["checks"]["ip"] == {
            "actual": ["192.168.131.9"],
            "actual_interfaces": ["192.168.131.9/32"],
            "expected": "192.168.131.9/24",
            "ok": False,
        }

    @pytest.mark.asyncio
    async def test_tune_hosts_fails_on_ip_prefix_mismatch(self):
        ssh = MockSSHExecutor(
            results={
                "net.ipv4.tcp_congestion_control": SSHResult(stdout="bbr"),
                "tc qdisc show": SSHResult(stdout="qdisc fq 8001: root refcnt 2"),
                "ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE),
                "ip link show": SSHResult(
                    stdout="4: eno16695np0: <BROADCAST,MULTICAST,UP,LOWER_UP> "
                    "mtu 1500 qdisc fq state UP"
                ),
                "ip addr show": SSHResult(
                    stdout="    inet 192.168.131.9/32 brd 192.168.131.9 scope global eno16695np0"
                ),
                "/proc/interrupts": SSHResult(stdout=PROC_INTERRUPTS_ONE_QUEUE),
                "smp_affinity_list": SSHResult(stdout="194"),
                "is-active irqbalance": SSHResult(stdout="inactive"),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["tune_hosts"](
            targets=[
                {
                    "host": "10.0.0.1",
                    "interface": "eno16695np0",
                    "expected_ip": "192.168.131.9/24",
                }
            ]
        )

        host_result = result["results"]["10.0.0.1"]
        assert host_result["status"] == "error"
        assert host_result["steps"][0]["verify"]["checks"]["ip"]["ok"] is False

    @pytest.mark.asyncio
    async def test_wrong_qdisc_detected(self):
        async def mock_run(host, command, timeout=300, **kwargs):
            if "tc qdisc show" in command:
                return SSHResult(stdout="qdisc fq_codel 0: root refcnt 2")
            if "tcp_congestion_control" in command:
                return SSHResult(stdout="bbr")
            if "ethtool -l" in command:
                return SSHResult(stdout=ETHTOOL_L_ONE_QUEUE)
            if "/proc/interrupts" in command:
                return SSHResult(stdout=PROC_INTERRUPTS_ONE_QUEUE)
            if "smp_affinity_list" in command:
                return SSHResult(stdout="194")
            if "is-active" in command:
                return SSHResult(stdout="inactive")
            return SSHResult(stdout="ok")

        ssh = MockSSHExecutor()
        ssh.run = mock_run  # type: ignore[method-assign]
        handlers = make_handlers(ssh)
        result = await handlers["verify_host_tuning"](
            host="10.0.0.1",
            interface="eno16695np0",
            expected={"congestion_control": "bbr", "qdisc": "fq"},
        )
        assert result["all_ok"] is False
        assert result["checks"]["qdisc"]["ok"] is False
        assert result["checks"]["qdisc"]["actual"] == "fq_codel"

    @pytest.mark.asyncio
    async def test_irqbalance_drift_detected(self):
        ssh = MockSSHExecutor(
            results={
                "net.ipv4.tcp_congestion_control": SSHResult(stdout="bbr"),
                "net.core.default_qdisc": SSHResult(stdout="fq"),
                "ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE),
                "/proc/interrupts": SSHResult(stdout=PROC_INTERRUPTS_ONE_QUEUE),
                "smp_affinity_list": SSHResult(stdout="194"),
                "is-active irqbalance": SSHResult(stdout="active"),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["verify_host_tuning"](
            host="10.0.0.1",
            interface="eno16695np0",
            expected={"irqbalance_mode": "disable"},
        )
        assert result["all_ok"] is False
        assert result["checks"]["irqbalance"]["active"] is True

    @pytest.mark.asyncio
    async def test_irq_outside_declared_cpu_range_fails(self):
        """Issue #1449: verification must compare live IRQ affinity against the
        declared CPU contract and name the offending IRQ/CPU. Validating only
        pin_irq's own assignments is self-consistent and cannot catch a pin
        applied outside the ticket's range."""

        async def tracking_run(host, command, timeout=300, **kwargs):
            if "/proc/interrupts" in command:
                return SSHResult(stdout=PROC_INTERRUPTS_TWO_QUEUES)
            if "smp_affinity_list" in command and "cat" in command:
                if "/proc/irq/42/" in command:
                    return SSHResult(stdout="193")
                return SSHResult(stdout="224")
            if "is-active" in command:
                return SSHResult(stdout="inactive")
            if "ethtool -l" in command:
                return SSHResult(stdout=ETHTOOL_L_ONE_QUEUE)
            if "tcp_congestion_control" in command:
                return SSHResult(stdout="bbr")
            return SSHResult(stdout="", exit_code=0)

        ssh = MockSSHExecutor()
        ssh.run = tracking_run  # type: ignore[method-assign]
        handlers = make_handlers(ssh)
        result = await handlers["verify_host_tuning"](
            host="10.0.0.1",
            interface="eno16695np0",
            expected={"irq_cpus": "192-199"},
        )
        assert result["all_ok"] is False
        irq_check = result["checks"]["irq"]
        assert irq_check["ok"] is False
        assert irq_check["declared_cpus"] == list(range(192, 200))
        assert irq_check["out_of_range"] == [
            {"irq": 43, "actual": "224", "outside_cpus": [224]}
        ]

    @pytest.mark.asyncio
    async def test_declared_cpu_range_accepts_multi_cpu_affinity(self):
        async def tracking_run(host, command, timeout=300, **kwargs):
            if command == CPU_TOPOLOGY_READS[0]:
                return SSHResult(stdout="0-767")
            if "/proc/sys/kernel/random/boot_id" in command:
                return SSHResult(stdout="11111111-1111-1111-1111-111111111111")
            if "/proc/interrupts" in command:
                return SSHResult(stdout=PROC_INTERRUPTS_TWO_QUEUES)
            if "smp_affinity_list" in command and "cat" in command:
                if "/proc/irq/42/" in command:
                    return SSHResult(stdout="192-193")
                return SSHResult(stdout="207")
            if "is-active" in command:
                return SSHResult(stdout="inactive")
            if "ethtool -l" in command:
                return SSHResult(stdout=ETHTOOL_L_ONE_QUEUE)
            if "tcp_congestion_control" in command:
                return SSHResult(stdout="bbr")
            if "tc qdisc show" in command:
                return SSHResult(stdout="qdisc fq 0: root")
            return SSHResult(stdout="", exit_code=0)

        ssh = MockSSHExecutor()
        ssh.run = tracking_run  # type: ignore[method-assign]
        handlers = make_handlers(ssh)
        result = await handlers["verify_host_tuning"](
            host="10.0.0.1",
            interface="eno16695np0",
            expected={"irq_cpus": [192, "193-194", "200-207"]},
        )
        assert result["all_ok"] is True
        assert result["checks"]["irq"]["out_of_range"] == []

    @pytest.mark.asyncio
    async def test_invalid_declared_cpu_contract_fails_closed(self):
        ssh = MockSSHExecutor(
            results={
                "/proc/interrupts": SSHResult(stdout=PROC_INTERRUPTS_ONE_QUEUE),
                "ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE),
                "is-active irqbalance": SSHResult(stdout="inactive"),
                "smp_affinity_list": SSHResult(stdout="194"),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["verify_host_tuning"](
            host="10.0.0.1",
            interface="eno16695np0",
            expected={"irq_cpus": {"nope": True}},
        )
        assert result["all_ok"] is False
        assert "contract_error" in result["checks"]["irq"]
        assert result["checks"]["irq"]["ok"] is False

    @pytest.mark.asyncio
    async def test_tune_hosts_verifies_against_declared_irq_cpus(self):
        """Issue #1449: tune_hosts must build the IRQ expectation from the
        declared `irq_cpus`, not from pin_irq's own assignments."""

        async def tracking_run(host, command, timeout=300, **kwargs):
            if "msi_irqs" in command:
                return SSHResult(stdout="407\n")
            if "base64" in command:
                return SSHResult(stdout="407")
            if JSON_IRQ_AFFINITY_READBACK in command:
                # Pin readback is correct; verification later sees drift.
                return SSHResult(stdout=_affinity_readback("193"))
            if "smp_affinity_list" in command and "cat" in command:
                return SSHResult(stdout="255")
            if "is-active" in command:
                return SSHResult(stdout="inactive")
            if "ethtool -l" in command:
                return SSHResult(stdout=ETHTOOL_L_ONE_QUEUE)
            if "tcp_congestion_control" in command:
                return SSHResult(stdout="bbr")
            return SSHResult(stdout="", exit_code=0)

        handlers = _pin_handlers(tracking_run)
        result = await handlers["tune_hosts"](
            targets=[
                {
                    "host": "10.0.0.1",
                    "interface": "eno16695np0",
                    "irq_cpus": [193],
                }
            ]
        )

        host_result = result["results"]["10.0.0.1"]
        assert host_result["status"] == "error"
        verify = host_result["steps"][-1]["verify"]
        assert verify["checks"]["irq"]["declared_cpus"] == [193]
        assert verify["checks"]["irq"]["out_of_range"] == [
            {"irq": 407, "actual": "255", "outside_cpus": [255]}
        ]

    @pytest.mark.asyncio
    async def test_no_expected_values_runs_without_error(self):
        ssh = MockSSHExecutor(
            results={
                "tc qdisc show": SSHResult(stdout="qdisc fq 0: root"),
                "net.ipv4.tcp_congestion_control": SSHResult(stdout="bbr"),
                "net.core.default_qdisc": SSHResult(stdout="fq"),
                "ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE),
                "/proc/interrupts": SSHResult(stdout=PROC_INTERRUPTS_ONE_QUEUE),
                "smp_affinity_list": SSHResult(stdout="194"),
                "is-active irqbalance": SSHResult(stdout="inactive"),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["verify_host_tuning"](
            host="10.0.0.1", interface="eno16695np0"
        )
        # With no expected values, all checks are unconstrained — all_ok stays True
        assert result["all_ok"] is True
        assert "checks" in result


# ---------------------------------------------------------------------------
# get_irq_affinity / pin_irq by name (#1454)
# ---------------------------------------------------------------------------

IRQ_NAME_LINES = (
    "1473\tIR-PCI-MSIX-0001:3f:00.0\tmlx5_comp0@pci:0001:3f:00.0\n"
    "1474\tIR-PCI-MSIX-0001:3f:00.0\tmlx5_comp1@pci:0001:3f:00.0\n"
)

COALESCE_TEXT = """\
Coalesce parameters for eno16695np0:
Adaptive RX: off  TX: off
rx-usecs: 8
rx-frames: 128
cqe-mode-rx: on
"""

COALESCE_TEXT_SPACED_CQE = """\
Coalesce parameters for eno16695np0:
Adaptive RX: on  TX: off
rx-usecs: 8
rx-frames: 128
CQE mode RX: on
CQE mode TX: off
"""

TC_MQ_LEAVES = """\
qdisc mq 0: root
qdisc fq_codel 0: parent :1 limit 10240p flows 1024 quantum 1514 target 5ms interval 100ms ecn
qdisc fq_codel 0: parent :2 limit 10240p flows 1024 quantum 1514 target 5ms interval 100ms ecn
qdisc pfifo_fast 0: parent :3 bands 3 priomap 1 2 2 2 1 2 0 0 1 1 1 1 1 1 1 1
"""

TC_MQ_EXPLICIT = TC_MQ_LEAVES.replace("mq 0:", "mq 8001:").replace(
    "parent :", "parent 8001:"
)


class TestGetIrqAffinity:
    @pytest.mark.asyncio
    async def test_invalid_interface_rejected_without_crash(self):
        ssh = MockSSHExecutor()
        handlers = make_handlers(ssh)
        result = await handlers["get_irq_affinity"](
            host="10.0.0.1", interface="../../etc"
        )
        assert result["status"] == "error"
        assert result["vectors"] == []

    @pytest.mark.asyncio
    async def test_mlx5_name_to_irq_to_cpu_table(self):
        ssh = MockSSHExecutor(
            results={
                "readlink -f": SSHResult(stdout="0001:3f:00.0\n"),
                "awk -v pat=": SSHResult(stdout=IRQ_NAME_LINES),
                "for n in ": SSHResult(
                    stdout=_irq_affinity_line(1473, "193", "193")
                    + _irq_affinity_line(1474, "194,195", "194")
                ),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["get_irq_affinity"](
            host="10.0.0.1", interface="eno16695np0"
        )
        assert result["status"] == "ok"
        assert result["pci"] == "0001:3f:00.0"
        assert result["count"] == 2
        assert result["table"][0] == {
            "name": "mlx5_comp0@pci:0001:3f:00.0",
            "irq": 1473,
            "cpus": [193],
        }
        assert result["vectors"][1]["cpus"] == [194, 195]
        assert result["vectors"][1]["effective_cpus"] == [194]
        assert result["vectors"][0]["active"] is True
        awk_cmd = next(c["command"] for c in ssh.calls if "awk -v pat=" in c["command"])
        affinity_cmd = next(
            c["command"] for c in ssh.calls if "for n in " in c["command"]
        )
        assert '"irq":%s' in affinity_cmd
        assert '"smp":"%s"' in affinity_cmd
        assert '"effective":"%s"' in affinity_cmd
        # Bounded read: trim counters on the host instead of head -c a raw dump.
        assert "head -c" not in awk_cmd
        assert "cat /proc/interrupts" not in awk_cmd

    @pytest.mark.asyncio
    async def test_tolerates_malformed_affinity_json_line(self):
        ssh = MockSSHExecutor(
            results={
                "readlink -f": SSHResult(stdout="0001:3f:00.0\n"),
                "awk -v pat=": SSHResult(stdout=IRQ_NAME_LINES),
                "for n in ": SSHResult(
                    stdout=_irq_affinity_line(1473, "193", "193") + "not-json\n"
                ),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["get_irq_affinity"](
            host="10.0.0.1", interface="eno16695np0"
        )
        assert result["status"] == "ok"
        assert result["count"] == 2
        assert result["vectors"][0]["cpus"] == [193]
        assert result["vectors"][0]["effective_cpus"] == [193]
        assert result["vectors"][1]["smp_affinity_list"] == ""
        assert result["vectors"][1]["active"] is False
        assert result["malformed_lines"] == 1
        assert any(
            "1 malformed affinity readback line" in w for w in result["warnings"]
        )

    @pytest.mark.asyncio
    async def test_all_malformed_affinity_lines_is_error(self):
        ssh = MockSSHExecutor(
            results={
                "readlink -f": SSHResult(stdout="0001:3f:00.0\n"),
                "awk -v pat=": SSHResult(stdout=IRQ_NAME_LINES),
                "for n in ": SSHResult(stdout="not-json\nalso-not-json\n"),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["get_irq_affinity"](
            host="10.0.0.1", interface="eno16695np0"
        )
        assert result["status"] == "error"
        assert result["count"] == 2
        assert all(not vector["active"] for vector in result["vectors"])
        assert result["malformed_lines"] == 2
        assert any("no parseable vector entries" in e for e in result["errors"])
        assert any(
            "2 malformed affinity readback line" in w for w in result["warnings"]
        )

    @pytest.mark.asyncio
    async def test_name_pattern_narrows_to_single_vector(self):
        ssh = MockSSHExecutor(
            results={
                "readlink -f": SSHResult(stdout="0001:3f:00.0\n"),
                "awk -v pat=": SSHResult(stdout=IRQ_NAME_LINES),
                "for n in ": SSHResult(stdout=_irq_affinity_line(1473, "193", "193")),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["get_irq_affinity"](
            host="10.0.0.1",
            interface="eno16695np0",
            name_pattern="mlx5_comp0@",
        )
        assert result["count"] == 1
        assert result["vectors"][0]["name"] == "mlx5_comp0@pci:0001:3f:00.0"

    @pytest.mark.asyncio
    async def test_non_mlx5_interface_named_vectors(self):
        """Works for drivers that name vectors <iface>-TxRx-N (e.g. bnxt)."""
        ssh = MockSSHExecutor(
            results={
                "readlink -f": SSHResult(stdout="0000:af:00.0\n"),
                "awk -v pat=": SSHResult(
                    stdout="101\tIR-PCI-MSIX-0000:af:00.0\tbnxt1-TxRx-0\n"
                    "102\tIR-PCI-MSIX-0000:af:00.0\tbnxt1-TxRx-1\n"
                ),
                "for n in ": SSHResult(
                    stdout=_irq_affinity_line(101, "5", "5")
                    + _irq_affinity_line(102, "6", "6")
                ),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["get_irq_affinity"](host="10.0.0.1", interface="bnxt1")
        assert result["status"] == "ok"
        assert [v["name"] for v in result["vectors"]] == [
            "bnxt1-TxRx-0",
            "bnxt1-TxRx-1",
        ]
        assert result["table"][1] == {
            "name": "bnxt1-TxRx-1",
            "irq": 102,
            "cpus": [6],
        }

    @pytest.mark.asyncio
    async def test_device_name_pattern_is_not_sent_to_awk(self):
        """Device scoping happens on the host; the regex is applied in Python."""
        ssh = MockSSHExecutor(
            results={
                "readlink -f": SSHResult(stdout="0001:3f:00.0\n"),
                "awk -v pat=": SSHResult(stdout=IRQ_NAME_LINES),
                "for n in ": SSHResult(stdout=_irq_affinity_line(1473, "193", "193")),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["get_irq_affinity"](
            host="10.0.0.1",
            interface="eno16695np0",
            name_pattern="mlx5_comp0@",
        )
        assert result["count"] == 1
        awk_cmd = next(c["command"] for c in ssh.calls if "awk -v pat=" in c["command"])
        assert "mlx5_comp" not in awk_cmd
        assert "0001:3f:00" in awk_cmd
        assert "eno16695np0" in awk_cmd

    @pytest.mark.asyncio
    async def test_name_pattern_only_scans_all_trimmed_lines(self):
        ssh = MockSSHExecutor(
            results={
                "awk ": SSHResult(stdout=IRQ_NAME_LINES),
                "for n in ": SSHResult(stdout=_irq_affinity_line(1473, "193", "193")),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["get_irq_affinity"](
            host="10.0.0.1", name_pattern="mlx5_comp0@"
        )
        assert result["count"] == 1
        awk_cmd = next(c["command"] for c in ssh.calls if "awk " in c["command"])
        assert "-v pat" not in awk_cmd

    @pytest.mark.asyncio
    async def test_requires_identifier(self):
        handlers = make_handlers(MockSSHExecutor())
        result = await handlers["get_irq_affinity"](host="10.0.0.1")
        assert result["status"] == "error"
        assert "provide interface, pci, or name_pattern" in result["errors"][0]

    @pytest.mark.asyncio
    async def test_invalid_name_pattern_rejected(self):
        handlers = make_handlers(MockSSHExecutor())
        result = await handlers["get_irq_affinity"](
            host="10.0.0.1", interface="eno16695np0", name_pattern="["
        )
        assert result["status"] == "error"
        assert "Invalid name_pattern" in result["errors"][0]

    @pytest.mark.asyncio
    async def test_reports_no_match(self):
        ssh = MockSSHExecutor(
            results={
                "readlink -f": SSHResult(stdout="0001:3f:00.0\n"),
                "awk -v pat=": SSHResult(stdout=""),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["get_irq_affinity"](
            host="10.0.0.1", interface="eno16695np0"
        )
        assert result["status"] == "error"
        assert "No IRQ names matched" in result["errors"][0]


class TestPinIrqByName:
    @pytest.mark.asyncio
    async def test_pins_single_named_vector(self):
        ssh = MockSSHExecutor(
            results={
                "readlink -f": SSHResult(stdout="0001:3f:00.0\n"),
                "awk -v pat=": SSHResult(
                    stdout="1473\tIR-PCI-MSIX-0001:3f:00.0\t"
                    "mlx5_comp0@pci:0001:3f:00.0\n"
                ),
                "smp_affinity_list": SSHResult(stdout=_affinity_readback("193")),
                "base64": SSHResult(stdout="1473"),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["pin_irq"](
            host="10.0.0.1",
            interface="eno16695np0",
            name_pattern="mlx5_comp0",
            cpus=[193],
        )
        assert result["status"] == "ok"
        assert result["irq_numbers"] == [1473]
        # JSON object keys are strings after the tool boundary round-trip.
        assert result["irq_names"] == {"1473": "mlx5_comp0@pci:0001:3f:00.0"}


# ---------------------------------------------------------------------------
# tune_nic coalescing (#1446)
# ---------------------------------------------------------------------------


class TestCoalesceVerification:
    def test_parses_spaced_cqe_mode_labels(self):
        result = parse_ethtool_coalesce(COALESCE_TEXT_SPACED_CQE)

        assert result["values"]["cqe_mode_rx"] == "on"
        assert result["values"]["cqe_mode_tx"] == "off"

    @pytest.mark.asyncio
    async def test_verify_accepts_spaced_cqe_mode_label(self):
        ssh = MockSSHExecutor(
            results={
                "tc qdisc show": SSHResult(stdout="qdisc fq 0: root"),
                "ethtool -c": SSHResult(stdout=COALESCE_TEXT_SPACED_CQE),
            }
        )
        handlers = make_handlers(ssh)

        result = await handlers["verify_host_tuning"](
            host="10.0.0.1",
            interface="eno16695np0",
            expected={"coalesce": {"cqe_mode_rx": "on", "cqe_mode_tx": "off"}},
        )

        assert result["all_ok"] is True
        assert result["checks"]["coalesce"]["ok"] is True
        assert result["checks"]["coalesce"]["actual"] == {
            "cqe_mode_rx": "on",
            "cqe_mode_tx": "off",
        }


class TestTuneNicCoalesce:
    @pytest.mark.asyncio
    async def test_applies_and_reads_back_coalesce(self):
        ssh = MockSSHExecutor(
            results={
                "ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE),
                "ethtool -c": SSHResult(stdout=COALESCE_TEXT),
                "ethtool -C": SSHResult(stdout="", exit_code=0),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["tune_nic"](
            host="10.0.0.1",
            interface="eno16695np0",
            channels=1,
            coalesce={"rx_usecs": 8, "rx_frames": 128, "adaptive_rx": False},
        )
        assert result["status"] == "ok"
        assert result["coalesce_before"]["values"]["rx_usecs"] == 8
        assert result["coalesce_after"]["values"]["cqe_mode_rx"] == "on"
        assert any(a.startswith("coalesce:") for a in result["applied"])
        cmd = next(c["command"] for c in ssh.calls if "ethtool -C" in c["command"])
        assert "adaptive-rx off" in cmd

    @pytest.mark.asyncio
    async def test_unknown_coalesce_key_rejected(self):
        ssh = MockSSHExecutor(
            results={"ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE)}
        )
        handlers = make_handlers(ssh)
        result = await handlers["tune_nic"](
            host="10.0.0.1",
            interface="eno16695np0",
            channels=1,
            coalesce={"bogus_key": 1},
        )
        assert result["status"] == "error"
        assert "unsupported key" in result["errors"][0]

    @pytest.mark.asyncio
    async def test_driver_rejection_surfaced(self):
        ssh = MockSSHExecutor(
            results={
                "ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE),
                "ethtool -c": SSHResult(stdout=COALESCE_TEXT),
                "ethtool -C": SSHResult(
                    stdout="Cannot set coalesce params", exit_code=1
                ),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["tune_nic"](
            host="10.0.0.1",
            interface="eno16695np0",
            channels=1,
            coalesce={"rx_usecs": 8},
        )
        assert result["status"] == "error"
        assert "Cannot set coalesce params" in result["errors"][0]

    @pytest.mark.asyncio
    async def test_coalesce_value_cannot_inject_shell(self):
        ssh = MockSSHExecutor(
            results={"ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE)}
        )
        handlers = make_handlers(ssh)
        result = await handlers["tune_nic"](
            host="10.0.0.1",
            interface="eno16695np0",
            channels=1,
            coalesce={"rx_usecs": "8; touch /tmp/pwned"},
        )
        assert result["status"] == "error"
        assert any("must be an integer" in e for e in result["errors"])
        assert not any("ethtool -C" in c["command"] for c in ssh.calls)

    @pytest.mark.asyncio
    async def test_direct_coalesce_call_does_not_change_channels(self):
        ssh = MockSSHExecutor(
            results={
                "ethtool -c": SSHResult(stdout=COALESCE_TEXT),
                "ethtool -C": SSHResult(stdout="", exit_code=0),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["tune_nic"](
            host="10.0.0.1",
            interface="eno16695np0",
            coalesce={"rx_usecs": 8},
        )
        assert result["status"] == "ok"
        assert not any("ethtool -L" in c["command"] for c in ssh.calls)
        assert not any("ethtool -l" in c["command"] for c in ssh.calls)

    @pytest.mark.asyncio
    async def test_tune_hosts_applies_coalesce_without_channel_change(self):
        ssh = MockSSHExecutor(
            results={
                "tc qdisc show": SSHResult(stdout="qdisc fq 0: root"),
                "ethtool -c": SSHResult(stdout=COALESCE_TEXT),
                "ethtool -C": SSHResult(stdout="", exit_code=0),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["tune_hosts"](
            targets=[
                {
                    "host": "10.0.0.1",
                    "interface": "eno16695np0",
                    "coalesce": {"rx_usecs": 8},
                }
            ]
        )
        assert result["results"]["10.0.0.1"]["status"] == "ok"
        # A coalesce-only contract must not silently shrink the queue count.
        assert not any("ethtool -L" in c["command"] for c in ssh.calls)

    @pytest.mark.asyncio
    async def test_tune_hosts_bounds_hostile_coalesce_verification(self, monkeypatch):
        """Issue #1536 review F2: an unbounded live coalesce int must not leak
        through the tune_hosts aggregate verification step."""
        from agents.provisioning import server as provisioning_server
        from providers.redaction import Redactor

        secret = "AbCdEfGhIjKlMnOp"
        redactor = Redactor()
        redactor.register("unscoped", "tests/tune-hosts-coalesce", secret)
        monkeypatch.setattr(
            provisioning_server, "get_shared_redactor", lambda: redactor
        )
        digits = "9" * 3999
        ssh = MockSSHExecutor(
            results={
                "tc qdisc show": SSHResult(stdout="qdisc fq 0: root"),
                "ethtool -c": SSHResult(
                    stdout="Coalesce parameters for eth0:\n"
                    f"rx-usecs: {digits}\n"
                    f"Adaptive RX: {secret}\n"
                    "rx-frames: 128\n"
                ),
                "ethtool -C": SSHResult(stdout="", exit_code=0),
            }
        )
        result = await make_handlers(ssh)["tune_hosts"](
            targets=[
                {
                    "host": "10.0.0.1",
                    "interface": "eth0",
                    "coalesce": {"rx_usecs": 8},
                }
            ]
        )
        target = result["results"]["10.0.0.1"]
        assert target["status"] == "error"
        verify = next(step["verify"] for step in target["steps"] if "verify" in step)
        coalesce = verify["checks"]["coalesce"]
        assert coalesce["ok"] is False
        assert coalesce["actual"]["rx_usecs"] == "[unexpected-value]"
        assert coalesce["mismatches"][0]["actual"] == "[unexpected-value]"
        rendered = json.dumps(result)
        assert secret not in rendered
        assert secret.lower() not in rendered
        assert digits not in rendered
        assert len(rendered) < 20000


class TestTuneNicDiagnostics:
    @pytest.mark.asyncio
    async def test_ethtool_l_output_redacted_and_bounded(self):
        """Issue #1536: a 600-char secret-bearing -L error must not leak."""
        secret = "S3cr3t" + "A" * 594
        payload = f"Bearer {secret} " + "y" * 600
        ssh = MockSSHExecutor(
            results={
                "ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE),
                "ethtool -L": SSHResult(stdout=payload, exit_code=1),
            }
        )
        result = await make_handlers(ssh)["tune_nic"](
            host="sut", interface="eth0", channels=4
        )
        assert result["status"] == "error"
        error = result["errors"][0]
        assert secret not in error
        assert "[REDACTED:" in error
        assert "[truncated" in error
        assert len(error) <= 500

    @pytest.mark.asyncio
    async def test_failed_channel_read_does_not_apply_channels(self):
        """Issue #1536: a failed ethtool -l must fail closed."""
        ssh = MockSSHExecutor(
            results={"ethtool -l": SSHResult(stdout="boom", exit_code=1)}
        )
        result = await make_handlers(ssh)["tune_nic"](
            host="sut", interface="eth0", channels=4
        )
        assert result["status"] == "error"
        assert any("ethtool -l failed" in e for e in result["errors"])
        assert not any("ethtool -L" in c["command"] for c in ssh.calls)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "stdout",
        [
            pytest.param("", id="empty"),
            pytest.param("not an ethtool channel table\n", id="garbage"),
            pytest.param(
                "Channel parameters for eth0:\n"
                "Pre-set maximums:\nRX: 8\nTX: 8\n"
                "Current hardware settings:\nRX: n/a\nTX: n/a\n",
                id="rx-tx-na",
            ),
        ],
    )
    async def test_zero_exit_unparsable_channel_read_fails_closed(self, stdout):
        """Issue #1536: a zero exit with no usable count must not apply -L."""
        ssh = MockSSHExecutor(
            results={"ethtool -l": SSHResult(stdout=stdout, exit_code=0)}
        )
        result = await make_handlers(ssh)["tune_nic"](
            host="sut", interface="eth0", channels=4
        )
        assert result["status"] == "error"
        assert any("could not be parsed" in e for e in result["errors"])
        assert not any("channels:" in item for item in result["applied"])
        assert not any("ethtool -L" in call["command"] for call in ssh.calls)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "current",
        [
            pytest.param("-1", id="negative"),
            pytest.param("9" * 3999, id="3999-digits"),
        ],
    )
    async def test_absurd_current_channel_count_fails_closed(self, current):
        """Issue #1536 review F3: a zero exit with an absurd live count must
        not reach ethtool -L."""
        ssh = MockSSHExecutor(
            results={
                "ethtool -l": SSHResult(
                    stdout="Channel parameters for eth0:\n"
                    "Current hardware settings:\n"
                    f"Combined:    {current}\n",
                    exit_code=0,
                ),
                "ethtool -L": SSHResult(stdout="", exit_code=0),
            }
        )
        result = await make_handlers(ssh)["tune_nic"](
            host="sut", interface="eth0", channels=4
        )
        assert result["status"] == "error"
        assert any("could not be parsed" in e for e in result["errors"])
        assert result["applied"] == []
        assert not any("ethtool -L" in call["command"] for call in ssh.calls)
        assert all(len(error) <= 500 for error in result["errors"])

    @pytest.mark.asyncio
    async def test_absurd_requested_channel_count_rejected_before_read(self):
        """Issue #1536 review F3: a hostile requested count is rejected at
        input, so it cannot reach ethtool or inflate the applied summary."""
        digits = int("9" * 3999)
        ssh = MockSSHExecutor(
            results={
                "ethtool -l": SSHResult(stdout=ETHTOOL_L_MULTI_QUEUE),
                "ethtool -L": SSHResult(stdout="", exit_code=0),
            }
        )
        result = await make_handlers(ssh)["tune_nic"](
            host="sut", interface="eth0", channels=digits
        )
        assert result["status"] == "error"
        assert result["applied"] == []
        assert any("channels must be less than" in e for e in result["errors"])
        assert all(len(item) <= 500 for item in result["errors"])
        assert not any("ethtool -L" in call["command"] for call in ssh.calls)
        assert "9" * 3999 not in json.dumps(result)

    @pytest.mark.asyncio
    async def test_unsupported_coalesce_key_uses_finite_marker(self, monkeypatch):
        """Issue #1536 P1: a casefolded caller key must never be echoed."""
        from agents.provisioning import server as provisioning_server
        from providers.redaction import Redactor

        secret = "AbCdEfGhIjKlMnOp"
        redactor = Redactor()
        redactor.register("unscoped", "tests/unsupported-coalesce-key", secret)
        monkeypatch.setattr(
            provisioning_server, "get_shared_redactor", lambda: redactor
        )
        ssh = MockSSHExecutor(
            results={"ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE)}
        )
        result = await make_handlers(ssh)["tune_nic"](
            host="sut",
            interface="eth0",
            channels=1,
            coalesce={secret: 8},
        )
        assert result["status"] == "error"
        assert "[unsupported-coalesce-key]" in result["errors"][0]
        rendered = json.dumps(result)
        assert secret not in rendered
        assert secret.lower() not in rendered

    @pytest.mark.asyncio
    async def test_absurd_coalesce_integer_rejected_before_write(self):
        """Issue #1536 P2: an out-of-domain coalesce int fails at input."""
        digits = int("9" * 3999)
        ssh = MockSSHExecutor(
            results={
                "ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE),
                "ethtool -c": SSHResult(stdout=COALESCE_TEXT),
                "ethtool -C": SSHResult(stdout="", exit_code=0),
            }
        )
        result = await make_handlers(ssh)["tune_nic"](
            host="sut",
            interface="eth0",
            channels=1,
            coalesce={"rx_usecs": digits},
        )
        assert result["status"] == "error"
        assert any("must be less than" in e for e in result["errors"])
        assert not any("ethtool -C" in call["command"] for call in ssh.calls)
        rendered = json.dumps(result)
        assert "9" * 3999 not in rendered
        assert len(rendered) < 4096

    @pytest.mark.asyncio
    async def test_tune_hosts_rejects_absurd_coalesce_before_mutation(self):
        """Issue #1536 P2: the full tune_hosts payload stays tiny for a hostile
        coalesce declaration because it is rejected before any step runs."""
        digits = int("9" * 3999)
        ssh = MockSSHExecutor(
            results={
                "tc qdisc show": SSHResult(stdout="qdisc fq 0: root"),
                "ethtool -c": SSHResult(stdout=COALESCE_TEXT),
                "ethtool -C": SSHResult(stdout="", exit_code=0),
            }
        )
        result = await make_handlers(ssh)["tune_hosts"](
            targets=[
                {
                    "host": "10.0.0.1",
                    "interface": "eth0",
                    "coalesce": {"rx_usecs": digits},
                }
            ]
        )
        assert result.is_error
        body = json.loads(result.content[0].text)
        rendered = json.dumps(body)
        assert body["evidence_recorded"] is False
        assert "must be less than" in body["error"]
        assert "9" * 3999 not in rendered
        assert len(rendered) < 4096
        assert not any("ethtool -C" in call["command"] for call in ssh.calls)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "stdout",
        [
            pytest.param(
                "Channel parameters for eth0:\n"
                "Pre-set maximums:\nCombined:    4\n"
                "Current hardware settings:\nCombined:    8\n",
                id="current-gt-max",
            ),
            pytest.param(
                "Channel parameters for eth0:\n"
                "Pre-set maximums:\nCombined:    0\n"
                "Current hardware settings:\nCombined:    4\n",
                id="max-zero",
            ),
            pytest.param(
                "Channel parameters for eth0:\n"
                "Pre-set maximums:\nCombined:    -1\n"
                "Current hardware settings:\nCombined:    4\n",
                id="max-negative",
            ),
            pytest.param(
                "Channel parameters for eth0:\n"
                "Pre-set maximums:\nCombined:    n/a\n"
                "Current hardware settings:\nCombined:    4\n",
                id="max-na",
            ),
            pytest.param(
                "Channel parameters for eth0:\n"
                "Pre-set maximums:\nCombined:    " + "9" * 3999 + "\n"
                "Current hardware settings:\nCombined:    4\n",
                id="max-3999-digits",
            ),
            pytest.param(
                "Channel parameters for eth0:\n"
                "Pre-set maximums:\nCombined:    16\nRX:          8\nTX:          8\n"
                "Current hardware settings:\nCombined:    4\nRX:          4\nTX:          4\n",
                id="combined-rx-tx-mismatch",
            ),
        ],
    )
    async def test_inconsistent_channel_table_fails_closed(self, stdout):
        """Issue #1536 P3: inconsistent max/current or mode sections must not
        reach ethtool -L."""
        ssh = MockSSHExecutor(
            results={
                "ethtool -l": SSHResult(stdout=stdout),
                "ethtool -L": SSHResult(stdout="", exit_code=0),
            }
        )
        result = await make_handlers(ssh)["tune_nic"](
            host="sut", interface="eth0", channels=4
        )
        assert result["status"] == "error"
        assert result["applied"] == []
        assert any("could not be parsed" in e for e in result["errors"])
        assert all(len(error) <= 500 for error in result["errors"])
        assert not any("ethtool -L" in call["command"] for call in ssh.calls)

    @pytest.mark.asyncio
    async def test_unknown_offload_flag_and_value_rejected_before_mutation(
        self, monkeypatch
    ):
        """Issue #1536 review B1: offload flags/values are a finite domain."""
        from agents.provisioning import server as provisioning_server
        from providers.redaction import Redactor

        secret = "AbCdEfGhIjKlMnOp"
        redactor = Redactor()
        redactor.register("unscoped", "tests/offload-domain", secret)
        monkeypatch.setattr(
            provisioning_server, "get_shared_redactor", lambda: redactor
        )
        ssh = MockSSHExecutor()
        result = await make_handlers(ssh)["tune_nic"](
            host="sut",
            interface="eth0",
            offloads={secret: "on", "gro": secret},
        )
        assert result["status"] == "error"
        rendered = json.dumps(result)
        assert secret not in rendered
        assert secret.lower() not in rendered
        assert "[unsupported-offload-flag]" in rendered
        assert "[invalid-offload-value]" in rendered
        assert not any("ethtool -K" in call["command"] for call in ssh.calls)

    @pytest.mark.asyncio
    async def test_offload_cardinality_capped_before_mutation(self):
        """Issue #1536 review B1: cap offload cardinality."""
        ssh = MockSSHExecutor()
        result = await make_handlers(ssh)["tune_nic"](
            host="sut",
            interface="eth0",
            offloads={f"flag-{index}": "on" for index in range(65)},
        )
        assert result["status"] == "error"
        assert any("at most 64" in error for error in result["errors"])
        assert not any("ethtool -K" in call["command"] for call in ssh.calls)

    @pytest.mark.asyncio
    async def test_ring_buffer_upper_bound_rejected_before_write(self):
        """Issue #1536 review B1: an absurd ring value never reaches -G or the
        applied summary."""
        huge = int("9" * 1000)
        ssh = MockSSHExecutor(results={"ethtool -G": SSHResult(stdout="", exit_code=0)})
        result = await make_handlers(ssh)["tune_nic"](
            host="sut", interface="eth0", ring_rx=huge
        )
        assert result["status"] == "error"
        assert result["applied"] == []
        assert any("must be <=" in error for error in result["errors"])
        assert not any("ethtool -G" in call["command"] for call in ssh.calls)
        rendered = json.dumps(result)
        assert "9" * 1000 not in rendered
        assert len(rendered) < 4096

    @pytest.mark.asyncio
    async def test_many_unsupported_coalesce_keys_collapse_to_one_marker(self):
        """Issue #1536 review B5: 1000 unknown keys yield one counted marker."""
        ssh = MockSSHExecutor()
        result = await make_handlers(ssh)["tune_nic"](
            host="sut",
            interface="eth0",
            coalesce={f"k{index}": 1 for index in range(1000)},
        )
        assert result["status"] == "error"
        assert len(result["errors"]) == 1
        assert "(1000 keys)" in result["errors"][0]
        assert "[unsupported-coalesce-key]" in result["errors"][0]
        assert not any("ethtool -C" in call["command"] for call in ssh.calls)
        assert len(json.dumps(result)) < 4096

    @pytest.mark.asyncio
    async def test_channel_table_with_appended_garbage_fails_closed(self):
        """Issue #1536 review B4: valid table + appended garbage is not usable."""
        stdout = ETHTOOL_L_ONE_QUEUE + "garbage line\n"
        ssh = MockSSHExecutor(
            results={
                "ethtool -l": SSHResult(stdout=stdout),
                "ethtool -L": SSHResult(stdout="", exit_code=0),
            }
        )
        result = await make_handlers(ssh)["tune_nic"](
            host="sut", interface="eth0", channels=4
        )
        assert result["status"] == "error"
        assert result["applied"] == []
        assert any("could not be parsed" in error for error in result["errors"])
        assert not any("ethtool -L" in call["command"] for call in ssh.calls)

    @pytest.mark.asyncio
    async def test_offload_case_variants_collapse_to_one_invocation(self):
        """Issue #1536 G2: normalize before de-dupe/cardinality accounting."""
        base = "tx-checksumming"
        variants: set[str] = {base.replace("-", "_")}
        mask = 0
        while len(variants) < _OFFLOAD_VARIANTS:
            variants.add(
                "".join(
                    char.upper() if (mask >> bit) & 1 else char
                    for bit, char in enumerate(base)
                )
            )
            mask += 1
        offloads = {variant: "on" for variant in sorted(variants)}
        assert len(offloads) == _OFFLOAD_VARIANTS
        ssh = MockSSHExecutor(results={"ethtool -K": SSHResult(stdout="", exit_code=0)})
        result = await make_handlers(ssh)["tune_nic"](
            host="sut", interface="eth0", offloads=offloads
        )
        assert result["status"] == "ok", result
        k_calls = [c for c in ssh.calls if "ethtool -K" in c["command"]]
        assert len(k_calls) == 1
        assert result["applied"] == ["offload tx-checksumming=on"]

    @pytest.mark.asyncio
    async def test_invalid_coalesce_blocks_all_mutations(self):
        """Issue #1536 G3: a bad coalesce input must not follow a mutation."""
        ssh = MockSSHExecutor(
            results={
                "ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE),
                "ethtool -L": SSHResult(stdout="", exit_code=0),
                "ethtool -G": SSHResult(stdout="", exit_code=0),
                "ethtool -C": SSHResult(stdout="", exit_code=0),
            }
        )
        result = await make_handlers(ssh)["tune_nic"](
            host="sut",
            interface="eth0",
            channels=4,
            ring_rx=128,
            coalesce={"not_a_real_coalesce_key": 1},
        )
        assert result["status"] == "error"
        assert result["applied"] == []
        commands = [call["command"] for call in ssh.calls]
        assert not any("ethtool -L" in command for command in commands)
        assert not any("ethtool -G" in command for command in commands)
        assert not any("ethtool -C" in command for command in commands)


# ---------------------------------------------------------------------------
# configure_xps / get_nic_state (#1445, #1431, #1371)
# ---------------------------------------------------------------------------


def _xps_readback(masks: dict[int, list[int]]) -> str:
    return "".join(
        json.dumps(
            {"queue": queue, "cpus": encode_cpu_mask(cpus, 768)},
            separators=(",", ":"),
        )
        + "\n"
        for queue, cpus in masks.items()
    )


class TestConfigureXps:
    @pytest.mark.asyncio
    async def test_sets_and_decodes_masks(self):
        ssh = MockSSHExecutor(
            results={
                "for d in": SSHResult(stdout=_xps_readback({0: [192], 1: [193]})),
                "cat /sys/devices/system/cpu/possible": SSHResult(stdout="0-767"),
                "cat /sys/class/net/eno16695np0/device/numa_node": SSHResult(
                    stdout="1"
                ),
                "node1/cpulist": SSHResult(stdout="192-767"),
                "ls /sys/class/net/eno16695np0/queues/": SSHResult(
                    stdout="tx-0\ntx-1\n"
                ),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["configure_xps"](
            host="10.0.0.1",
            interface="eno16695np0",
            mapping=[
                {"queue": 0, "cpus": [192]},
                {"queue": 1, "cpus": [193]},
            ],
            workload_cpus=[192],
        )
        assert result["status"] == "ok"
        assert result["device_numa_node"] == 1
        assert result["queues"][0]["cpus"] == [192]
        assert result["warnings"] == []
        xps_cmd = next(c["command"] for c in ssh.calls if "for d in" in c["command"])
        assert '"queue":%s' in xps_cmd
        assert '"cpus":"%s"' in xps_cmd

    @pytest.mark.asyncio
    async def test_numa_preflight_reads_are_non_mutating(self, monkeypatch):
        from unittest.mock import AsyncMock

        ssh = MockSSHExecutor(
            results={
                "for d in": SSHResult(stdout=_xps_readback({0: [192]})),
                "cat /sys/devices/system/cpu/possible": SSHResult(stdout="0-767"),
                "cat /sys/class/net/eno16695np0/device/numa_node": SSHResult(
                    stdout="1"
                ),
                "node1/cpulist": SSHResult(stdout="192-767"),
                "ls /sys/class/net/eno16695np0/queues/": SSHResult(stdout="tx-0\n"),
            }
        )
        run = AsyncMock(wraps=ssh.run)
        monkeypatch.setattr(ssh, "run", run)
        result = await make_handlers(ssh)["configure_xps"](
            host="10.0.0.1",
            interface="eno16695np0",
            mapping=[{"queue": 0, "cpus": [192]}],
        )
        assert result["status"] == "ok", result

        calls = [(call.args[1], call.kwargs) for call in run.await_args_list]
        reads = [
            kwargs
            for command, kwargs in calls
            if "numa_node" in command or "cpulist" in command
        ]
        assert len(reads) == 2
        assert all(kwargs.get("mutating") is False for kwargs in reads)
        writes = [
            kwargs
            for command, kwargs in calls
            if command.startswith("printf") and "xps_cpus" in command
        ]
        assert writes
        assert all(kwargs.get("mutating") is not False for kwargs in writes)

    @pytest.mark.asyncio
    async def test_counts_partially_malformed_readback_lines(self):
        ssh = MockSSHExecutor(
            results={
                "for d in": SSHResult(stdout=_xps_readback({0: [192]}) + "not-json\n"),
                "cat /sys/devices/system/cpu/possible": SSHResult(stdout="0-767"),
                "ls /sys/class/net/eno16695np0/queues/": SSHResult(stdout="tx-0\n"),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["configure_xps"](
            host="10.0.0.1",
            interface="eno16695np0",
            mapping=[{"queue": 0, "cpus": [192]}],
        )
        assert result["status"] == "ok"
        assert result["malformed_lines"] == 1
        assert result["queues"][0]["cpus"] == [192]
        assert any("1 malformed xps readback line" in w for w in result["warnings"])

    @pytest.mark.asyncio
    async def test_all_malformed_readback_lines_is_error(self):
        ssh = MockSSHExecutor(
            results={
                "for d in": SSHResult(stdout="not-json\n"),
                "cat /sys/devices/system/cpu/possible": SSHResult(stdout="0-767"),
                "ls /sys/class/net/eno16695np0/queues/": SSHResult(stdout="tx-0\n"),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["configure_xps"](
            host="10.0.0.1",
            interface="eno16695np0",
            mapping=[{"queue": 0, "cpus": [192]}],
        )
        assert result["status"] == "error"
        assert result["malformed_lines"] == 1
        assert result["queues"] == []
        assert any("no parseable queue entries" in e for e in result["errors"])

    @pytest.mark.asyncio
    async def test_rejects_cpu_beyond_possible(self):
        ssh = MockSSHExecutor(
            results={
                "cat /sys/devices/system/cpu/possible": SSHResult(stdout="0-767"),
                "ls /sys/class/net/eno16695np0/queues/": SSHResult(stdout="tx-0\n"),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["configure_xps"](
            host="10.0.0.1",
            interface="eno16695np0",
            mapping=[{"queue": 0, "cpus": [768]}],
        )
        assert result["status"] == "error"
        assert any("outside possible range" in e for e in result["errors"])

    @pytest.mark.asyncio
    async def test_warns_wrong_numa_and_inert(self):
        ssh = MockSSHExecutor(
            results={
                "for d in": SSHResult(stdout=_xps_readback({0: [10]})),
                "cat /sys/devices/system/cpu/possible": SSHResult(stdout="0-767"),
                "cat /sys/class/net/eno16695np0/device/numa_node": SSHResult(
                    stdout="1"
                ),
                "node1/cpulist": SSHResult(stdout="192-767"),
                "ls /sys/class/net/eno16695np0/queues/": SSHResult(stdout="tx-0\n"),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["configure_xps"](
            host="10.0.0.1",
            interface="eno16695np0",
            mapping=[{"queue": 0, "cpus": [10]}],
            workload_cpus=[200],
        )
        assert result["status"] == "ok"
        assert any("outside device NUMA node" in w for w in result["warnings"])
        assert any("configured but inert" in w for w in result["warnings"])

    @pytest.mark.asyncio
    async def test_invalid_mapping_writes_nothing(self):
        ssh = MockSSHExecutor(
            results={
                "cat /sys/devices/system/cpu/possible": SSHResult(stdout="0-767"),
                "ls /sys/class/net/eno16695np0/queues/": SSHResult(stdout="tx-0\n"),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["configure_xps"](
            host="10.0.0.1",
            interface="eno16695np0",
            mapping=[{"queue": 0, "cpus": [192]}, {"queue": 5, "cpus": []}],
        )
        assert result["status"] == "error"
        assert not any("xps_cpus" in c["command"] for c in ssh.calls)

    @pytest.mark.asyncio
    async def test_none_mapping_is_rejected_not_destructive(self):
        ssh = MockSSHExecutor()
        handlers = make_handlers(ssh)
        result = await handlers["configure_xps"](
            host="10.0.0.1", interface="eno16695np0", mapping=None
        )
        assert result["status"] == "error"
        assert "mapping is required" in result["errors"][0]
        assert ssh.calls == []


class TestGetNicState:
    async def test_get_nic_state_reports_duplicate_mq_parent(self) -> None:
        ssh = MockSSHExecutor(
            results={
                "tc qdisc show": SSHResult(
                    stdout=TC_MQ_HANDLES + "qdisc fq 0: parent 8001:1"
                ),
                "queues/tx-*": SSHResult(stdout="2"),
            }
        )
        result = await make_handlers(ssh)["get_nic_state"](host="sut", interface="eth0")
        assert result["status"] == "error"
        assert any(
            "duplicate mq queue parent 8001:1" in error for error in result["errors"]
        )

    @pytest.mark.asyncio
    async def test_records_baseline(self):
        ssh = MockSSHExecutor(
            results={
                "ethtool -l": SSHResult(stdout=ETHTOOL_L_MULTI_QUEUE),
                "ethtool -c": SSHResult(stdout=COALESCE_TEXT),
                "tc qdisc show": SSHResult(
                    stdout=TC_MQ_LEAVES + "qdisc clsact FFFF: parent FFFF:FFF1"
                ),
                "set -- /sys/class/net/": SSHResult(stdout="3"),
                "for d in": SSHResult(stdout=_xps_readback({0: [192]})),
                "cat /sys/devices/system/cpu/possible": SSHResult(stdout="0-767"),
                "cat /sys/class/net/eno16695np0/mtu": SSHResult(stdout="9000"),
                "device/driver": SSHResult(stdout="mlx5_core"),
                "readlink -f /sys/class/net/eno16695np0/device": SSHResult(
                    stdout="0001:3f:00.0"
                ),
                "ip -o addr show": SSHResult(
                    stdout="2: eno16695np0    inet 172.16.131.9/24 brd "
                    "172.16.131.255 scope global eno16695np0\n"
                ),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["get_nic_state"](
            host="10.0.0.1", interface="eno16695np0"
        )
        assert result["status"] == "ok"
        assert result["channels"]["combined"]["current"] == 4
        assert result["coalescing"]["values"]["rx_usecs"] == 8
        assert result["qdisc"]["root"] == "mq"
        assert result["qdisc"]["leaf_kinds"] == ["fq_codel", "pfifo_fast"]
        assert result["qdisc"]["hooks"] == ["clsact"]
        assert result["qdisc"]["hook_records"] == [["clsact", "ffff:", "ffff:fff1"]]
        assert result["xps"][0]["cpus"] == [192]
        assert result["mtu"] == 9000
        assert result["driver"] == "mlx5_core"
        assert result["pci"] == "0001:3f:00.0"
        assert result["addresses"] == [{"family": "inet", "address": "172.16.131.9/24"}]

    @pytest.mark.asyncio
    async def test_no_tx_queues_does_not_error_on_xps(self):
        ssh = MockSSHExecutor(
            results={
                "ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE),
                "ethtool -c": SSHResult(stdout=COALESCE_TEXT),
                "tc qdisc show": SSHResult(stdout="qdisc fq 8001: root refcnt 2"),
                "for d in": SSHResult(stdout=""),
                "cat /sys/devices/system/cpu/possible": SSHResult(stdout="0-767"),
                "cat /sys/class/net/eno16695np0/mtu": SSHResult(stdout="1500"),
                "device/driver": SSHResult(stdout="mlx5_core"),
                "readlink -f /sys/class/net/eno16695np0/device": SSHResult(
                    stdout="0001:3f:00.0"
                ),
                "ip -o addr show": SSHResult(stdout=""),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["get_nic_state"](
            host="10.0.0.1", interface="eno16695np0"
        )
        assert result["status"] == "ok"
        assert result["xps"] == []
        assert result["malformed_lines"] == 0
        assert not any("xps readback" in e for e in result["errors"])
        xps_cmd = next(c["command"] for c in ssh.calls if "for d in" in c["command"])
        assert '[ -e "$d" ] || continue' in xps_cmd
        assert 'case "$n" in ""|*[!0-9]*) continue ;; esac' in xps_cmd
        assert 'mask=$(cat "$d"/xps_cpus) || exit 1' in xps_cmd

    @pytest.mark.asyncio
    @pytest.mark.parametrize("prefix", ["", "qdisc fq 0: root\n"])
    async def test_unparsable_qdisc_marks_state_error(self, prefix: str) -> None:
        ssh = MockSSHExecutor(
            results={
                "ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE),
                "ethtool -c": SSHResult(stdout=COALESCE_TEXT),
                "tc qdisc show": SSHResult(
                    stdout=prefix + "garbage that is not a qdisc\n"
                ),
                "for d in": SSHResult(stdout=_xps_readback({0: [192]})),
                "cat /sys/devices/system/cpu/possible": SSHResult(stdout="0-767"),
                "cat /sys/class/net/eno16695np0/mtu": SSHResult(stdout="1500"),
                "device/driver": SSHResult(stdout="mlx5_core"),
                "readlink -f /sys/class/net/eno16695np0/device": SSHResult(
                    stdout="0001:3f:00.0"
                ),
                "ip -o addr show": SSHResult(stdout=""),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["get_nic_state"](
            host="10.0.0.1", interface="eno16695np0"
        )
        assert result["status"] == "error"
        assert any("could not be parsed" in e for e in result["errors"])

    @pytest.mark.asyncio
    async def test_sanitizes_coalesce_remote_text(self):
        """Issue #1536: unknown coalesce text is collapsed, never echoed."""
        ssh = MockSSHExecutor(
            results={
                "ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE),
                "ethtool -c": SSHResult(
                    stdout=(
                        "Coalesce parameters for eth0:\n"
                        "rx-usecs: 8\n"
                        "adaptive-rx: on\n"
                        "vendor-field: Bearer TOP_SECRET_TOKEN_1234567890\n"
                        f"junk-field: {'x' * 600}\n"
                    )
                ),
            }
        )
        result = await make_handlers(ssh)["get_nic_state"](host="sut", interface="eth0")
        coalescing = result["coalescing"]
        assert coalescing["values"] == {
            "rx_usecs": 8,
            "adaptive_rx": "on",
            "[unexpected-field]": 2,
        }
        assert "TOP_SECRET_TOKEN_1234567890" not in json.dumps(coalescing)
        assert "2 unexpected fields collapsed" in coalescing["truncated"]

    @pytest.mark.asyncio
    async def test_sanitizes_coalesce_keys_and_not_applicable(self, monkeypatch):
        """Issue #1536: a 600-char secret field name is never re-emitted."""
        from agents.provisioning import server as provisioning_server
        from providers.redaction import Redactor

        secret = "s3cr3t" + "q" * 594
        redactor = Redactor()
        redactor.register("unscoped", "tests/coalesce-key", secret)
        monkeypatch.setattr(
            provisioning_server, "get_shared_redactor", lambda: redactor
        )
        ssh = MockSSHExecutor(
            results={
                "ethtool -c": SSHResult(
                    stdout=(f"Coalesce parameters for eth0:\nlong_{secret}: n/a\n")
                )
            }
        )
        result = await make_handlers(ssh)["get_nic_state"](host="sut", interface="eth0")
        coalescing = result["coalescing"]
        assert secret not in json.dumps(coalescing)
        assert coalescing["values"] == {"[unexpected-field]": 1}
        assert coalescing["not_applicable"] == []
        assert "1 unexpected fields collapsed" in coalescing["truncated"]

    @pytest.mark.asyncio
    async def test_mixed_case_coalesce_secrets_never_leak(self, monkeypatch):
        """Issue #1536 review: parser lowercasing must not defeat redaction."""
        from agents.provisioning import server as provisioning_server
        from providers.redaction import Redactor

        secret = "AbCdEfGhIjKlMnOp"
        redactor = Redactor()
        redactor.register("unscoped", "tests/coalesce-mixed-case", secret)
        monkeypatch.setattr(
            provisioning_server, "get_shared_redactor", lambda: redactor
        )
        stdout = (
            "Coalesce parameters for eth0:\n"
            f"rx-usecs_{secret}: 8\n"
            f"Adaptive RX: {secret}\n"
            f"CQE mode RX: {secret}\n"
            "rx-usecs: 8\n"
            "rx-frames: 128\n"
        )
        ssh = MockSSHExecutor(
            results={
                "ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE),
                "ethtool -c": SSHResult(stdout=stdout),
                "ethtool -C": SSHResult(stdout="", exit_code=0),
            }
        )
        handlers = make_handlers(ssh)
        state = await handlers["get_nic_state"](host="sut", interface="eth0")
        tuned = await handlers["tune_nic"](
            host="sut", interface="eth0", coalesce={"rx_usecs": 8}
        )
        for coalescing in (
            state["coalescing"],
            tuned["coalesce_before"],
            tuned["coalesce_after"],
        ):
            rendered = json.dumps(coalescing)
            assert secret not in rendered
            assert secret.lower() not in rendered
            assert coalescing["values"]["rx_usecs"] == 8
            assert coalescing["values"]["rx_frames"] == 128
            assert coalescing["values"]["adaptive_rx"] == "[unexpected-value]"
            assert coalescing["values"]["cqe_mode_rx"] == "[unexpected-value]"
            assert coalescing["values"]["[unexpected-field]"] == 1

    @pytest.mark.asyncio
    async def test_coalesce_hostile_payload_is_bounded(self, monkeypatch):
        """Issue #1536: huge numeric fields cannot inflate either path."""
        from agents.provisioning import server as provisioning_server
        from providers.redaction import Redactor

        secret = "ZzYyXxWwVvUuTtSs"
        redactor = Redactor()
        redactor.register("unscoped", "tests/coalesce-hostile", secret)
        monkeypatch.setattr(
            provisioning_server, "get_shared_redactor", lambda: redactor
        )
        digits = "9" * 3999
        lines = [
            "Coalesce parameters for eth0:",
            f"rx-usecs: {digits}",
            f"field-{secret}: 8",
        ]
        lines.extend(f"field-{index:03d}: {digits}" for index in range(255))
        stdout = "\n".join(lines) + "\n"
        ssh = MockSSHExecutor(
            results={
                "ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE),
                "ethtool -c": SSHResult(stdout=stdout),
                "ethtool -C": SSHResult(stdout="", exit_code=0),
            }
        )
        handlers = make_handlers(ssh)
        state = await handlers["get_nic_state"](host="sut", interface="eth0")
        tuned = await handlers["tune_nic"](
            host="sut", interface="eth0", coalesce={"rx_usecs": 8}
        )
        for coalescing in (
            state["coalescing"],
            tuned["coalesce_before"],
            tuned["coalesce_after"],
        ):
            rendered = json.dumps(coalescing)
            assert secret not in rendered
            assert digits not in rendered
            assert len(rendered) < 8192
            assert coalescing["values"]["rx_usecs"] == "[unexpected-value]"
            assert coalescing["values"]["[unexpected-field]"] == 256
            assert "256 unexpected fields collapsed" in coalescing["truncated"]

    @pytest.mark.asyncio
    async def test_sanitizes_driver_and_pci_strings(self):
        """Issue #1536: raw driver/PCI strings are redacted and bounded."""
        secret = "S3cr3t" + "Q" * 594
        payload = f"Bearer {secret} " + "z" * 600
        ssh = MockSSHExecutor(
            results={
                "ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE),
                "ethtool -c": SSHResult(stdout=COALESCE_TEXT),
                "cat /sys/class/net/eno16695np0/mtu": SSHResult(stdout="1500"),
                "device/driver": SSHResult(stdout=payload),
                "readlink -f /sys/class/net/eno16695np0/device": SSHResult(
                    stdout=payload
                ),
            }
        )
        result = await make_handlers(ssh)["get_nic_state"](
            host="10.0.0.1", interface="eno16695np0"
        )
        for field in ("driver", "pci"):
            assert secret not in result[field]
            assert "[REDACTED:" in result[field]
            assert "[truncated" in result[field]
            assert len(result[field]) <= 500

    @pytest.mark.asyncio
    async def test_channels_bounded_but_sane_values_stay_typed(self):
        """Issue #1536 review F4: hostile channel ints are bounded in the
        baseline snapshot while sane counts keep their type."""
        digits = "9" * 3999
        ssh = MockSSHExecutor(
            results={
                "ethtool -l": SSHResult(
                    stdout="Channel parameters for eth0:\n"
                    "Pre-set maximums:\n"
                    f"Combined:    {digits}\n"
                    "Current hardware settings:\n"
                    "Combined:    4\n"
                    "RX:          -1\n"
                ),
                "ethtool -c": SSHResult(stdout=COALESCE_TEXT),
            }
        )
        result = await make_handlers(ssh)["get_nic_state"](host="sut", interface="eth0")
        channels = result["channels"]
        assert channels["combined"]["current"] == 4
        assert channels["combined"]["max"] == "[unexpected-value]"
        assert channels["rx"]["current"] == -1
        rendered = json.dumps(channels)
        assert digits not in rendered
        assert len(rendered) < 4096


# ---------------------------------------------------------------------------
# Extended verify_host_tuning checks (#1371, #1445, #1446, #1447)
# ---------------------------------------------------------------------------


class TestVerifyExtended:
    @pytest.mark.asyncio
    async def test_empty_tc_output_fails_qdisc_check(self) -> None:
        """A declared qdisc needs a root even on a successful tc exit."""
        ssh = MockSSHExecutor(
            results={"tc qdisc show": SSHResult(stdout="", exit_code=0)}
        )
        result = await make_handlers(ssh)["verify_host_tuning"](
            host="sut", interface="eth0", expected={"qdisc": "fq"}
        )
        assert result["all_ok"] is False
        assert result["checks"]["qdisc"]["ok"] is False
        assert "missing root qdisc" in result["checks"]["qdisc"]["error"]

    @pytest.mark.parametrize("require_mq", [False, True])
    async def test_plain_root_requires_explicit_mq_expectation_to_fail(
        self, require_mq: bool
    ) -> None:
        expected = {"qdisc": "fq"}
        if require_mq:
            expected["mq_root"] = {"root_handle": "8001:", "leaf_count": 2, "hooks": []}
        result = await make_handlers(self._base())["verify_host_tuning"](
            host="sut", interface="eth0", expected=expected
        )
        assert result["all_ok"] is (not require_mq)
        if require_mq:
            assert "expected mq root, saw fq" in result["checks"]["qdisc"]["error"]

    @pytest.mark.parametrize(
        ("missing", "error"),
        [
            ("root_handle", "expected mq_root.root_handle"),
            ("hooks", "expected mq_root.hooks"),
            ("qdisc", "expected qdisc alongside mq_root"),
        ],
    )
    async def test_mq_expectation_requires_apply_fields(
        self, missing: str, error: str
    ) -> None:
        ssh = self._base(
            {
                "tc qdisc show": SSHResult(stdout=TC_MQ_FQ),
                "queues/tx-*": SSHResult(stdout="2"),
            }
        )
        mq = {"leaf_count": 2, "hooks": [], "root_handle": "8001:"}
        expected = {"qdisc": "fq", "mq_root": mq}
        if missing == "qdisc":
            del expected[missing]
        else:
            del mq[missing]
        result = await make_handlers(ssh)["verify_host_tuning"](
            host="sut", interface="eth0", expected=expected
        )
        assert not result["all_ok"]
        assert error in result["checks"]["qdisc"]["error"]

    @pytest.mark.asyncio
    async def test_invalid_expected_coalesce_error_is_redacted(self, monkeypatch):
        """Issue #1536 review B2: invalid:* errors must not echo the secret."""
        from agents.provisioning import server as provisioning_server
        from providers.redaction import Redactor

        secret = "AbCdEfGhIjKlMnOp"
        redactor = Redactor()
        redactor.register("unscoped", "tests/invalid-coalesce", secret)
        monkeypatch.setattr(
            provisioning_server, "get_shared_redactor", lambda: redactor
        )
        result = await make_handlers(self._base())["verify_host_tuning"](
            host="sut",
            interface="eth0",
            expected={"coalesce": {"rx_usecs": secret}},
        )
        check = result["checks"]["invalid:coalesce"]
        assert check["ok"] is False
        rendered = json.dumps(result)
        assert secret not in rendered
        assert secret.lower() not in rendered
        assert len(check["error"]) <= 240

    @pytest.mark.asyncio
    async def test_unsupported_expected_key_is_redacted(self, monkeypatch):
        """Issue #1536 review B2: unknown expectation keys must not leak."""
        from agents.provisioning import server as provisioning_server
        from providers.redaction import Redactor

        secret = "AbCdEfGhIjKlMnOp"
        redactor = Redactor()
        redactor.register("unscoped", "tests/unsupported-key", secret)
        monkeypatch.setattr(
            provisioning_server, "get_shared_redactor", lambda: redactor
        )
        result = await make_handlers(self._base())["verify_host_tuning"](
            host="sut", interface="eth0", expected={secret: 1}
        )
        assert result["all_ok"] is False
        rendered = json.dumps(result)
        assert secret not in rendered
        assert secret.lower() not in rendered
        assert any(name.startswith("unsupported:") for name in result["checks"])

    @pytest.mark.asyncio
    async def test_invalid_expected_ip_error_is_redacted(self, monkeypatch):
        """Issue #1536 review B2: ip is canonicalized and its error sanitized."""
        from agents.provisioning import server as provisioning_server
        from providers.redaction import Redactor

        secret = "AbCdEfGhIjKlMnOp"
        redactor = Redactor()
        redactor.register("unscoped", "tests/invalid-ip", secret)
        monkeypatch.setattr(
            provisioning_server, "get_shared_redactor", lambda: redactor
        )
        result = await make_handlers(self._base())["verify_host_tuning"](
            host="sut", interface="eth0", expected={"ip": secret}
        )
        assert "invalid:ip" in result["checks"]
        rendered = json.dumps(result)
        assert secret not in rendered
        assert secret.lower() not in rendered

    @pytest.mark.asyncio
    async def test_expected_flow_rule_list_is_size_bounded(self):
        """Issue #1536 review B2/B3: a 2000-rule expectation is capped with an
        explicit marker instead of inflating the verification payload."""
        rules = [{"flow_type": "tcp4", "queue": index % 4} for index in range(2000)]
        ssh = self._base(
            {"ethtool -u": SSHResult(stdout="8 RX rings available\nTotal 0 rules\n")}
        )
        result = await make_handlers(ssh)["verify_host_tuning"](
            host="sut", interface="eth0", expected={"flow_steering_rules": rules}
        )
        expected = result["checks"]["flow_steering_rules"]["expected"]
        assert isinstance(expected, list)
        assert any(
            isinstance(item, str) and "2000 items total" in item for item in expected
        )
        assert len(json.dumps(result)) < 64 * 1024

    @pytest.mark.asyncio
    async def test_verify_channel_table_with_appended_garbage_fails(self):
        """Issue #1536 review B4: verification rejects a valid table with junk."""
        ssh = self._base(
            {"ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE + "garbage line\n")}
        )
        result = await make_handlers(ssh)["verify_host_tuning"](
            host="sut", interface="eth0", expected={"channels": 1}
        )
        check = result["checks"]["channels"]
        assert check["ok"] is False
        assert "error" in check
        assert result["all_ok"] is False

    def _base(self, extra=None):
        results = {
            "net.ipv4.tcp_congestion_control": SSHResult(stdout="bbr"),
            "tc qdisc show": SSHResult(stdout="qdisc fq 8001: root refcnt 2"),
            "ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE),
            "is-active irqbalance": SSHResult(stdout="inactive"),
        }
        results.update(extra or {})
        return MockSSHExecutor(results=results)

    @pytest.mark.parametrize(
        "snapshot",
        [
            TC_MQ_HANDLES.replace("8001:2", "8001:3"),
            TC_MQ_HANDLES.replace("8001:2", "8001:1"),
            TC_MQ_HANDLES + "bogus extra line",
        ],
    )
    async def test_invalid_mq_snapshot_fails_verification(self, snapshot: str) -> None:
        ssh = self._base(
            {
                "tc qdisc show": SSHResult(stdout=snapshot),
                "queues/tx-*": SSHResult(stdout="2"),
            }
        )
        result = await make_handlers(ssh)["verify_host_tuning"](
            host="sut", interface="eth0", expected={"qdisc": "fq_codel"}
        )
        assert not result["checks"]["qdisc"]["ok"]
        assert result["checks"]["qdisc"]["error"]

    @pytest.mark.asyncio
    async def test_dynamic_address_is_verified_by_presence(self):
        handlers = make_handlers(
            self._base(
                {"ip -o addr show": SSHResult(stdout="2: eno1 inet 10.0.0.1/24")}
            )
        )
        result = await handlers["verify_host_tuning"](
            host="10.0.0.1", interface="eno1", expected={"ip": "dhcp"}
        )
        assert result["all_ok"]
        assert result["element_values"] == {"require_address": True}

    @pytest.mark.asyncio
    async def test_qdisc_checks_every_leaf_not_just_mq_root(self):
        ssh = self._base(
            {
                "tc qdisc show": SSHResult(stdout=TC_MQ_LEAVES),
                "queues/tx-*": SSHResult(stdout="3"),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["verify_host_tuning"](
            host="10.0.0.1", interface="eno16695np0", expected={"qdisc": "fq_codel"}
        )
        assert result["checks"]["qdisc"]["ok"] is False
        assert set(result["checks"]["qdisc"]["leaf_kinds"]) == {
            "fq_codel",
            "pfifo_fast",
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("queues", [1, 2, 4])
    async def test_qdisc_parses_real_handle_parent_syntax(self, queues: int) -> None:
        ssh = self._base(
            {
                "tc qdisc show": SSHResult(stdout=TC_MQ_HANDLES),
                "queues/tx-*": SSHResult(stdout=str(queues)),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["verify_host_tuning"](
            host="10.0.0.1", interface="eno16695np0", expected={"qdisc": "fq_codel"}
        )
        assert result["checks"]["qdisc"]["leaf_count"] == 2
        assert result["checks"]["qdisc"]["expected_tx_queues"] == queues
        assert result["checks"]["qdisc"]["ok"] is (queues == 2)

    @pytest.mark.asyncio
    async def test_coalesce_mismatch_and_not_applicable(self):
        ssh = self._base(
            {
                "ethtool -c": SSHResult(
                    stdout="Coalesce parameters for eno16695np0:\n"
                    "rx-usecs: 8\nrx-frames: n/a\n"
                )
            }
        )
        handlers = make_handlers(ssh)
        ok = await handlers["verify_host_tuning"](
            host="10.0.0.1",
            interface="eno16695np0",
            expected={"coalesce": {"rx_usecs": 8, "rx_frames": "n/a"}},
        )
        assert ok["checks"]["coalesce"]["ok"] is True
        assert ok["checks"]["coalesce"]["not_applicable"] == ["rx_frames"]

        bad = await handlers["verify_host_tuning"](
            host="10.0.0.1",
            interface="eno16695np0",
            expected={"coalesce": {"rx_usecs": 16}},
        )
        assert bad["checks"]["coalesce"]["ok"] is False

        unavailable = await handlers["verify_host_tuning"](
            host="10.0.0.1",
            interface="eno16695np0",
            expected={"coalesce": {"rx_frames": 12}},
        )
        assert unavailable["all_ok"] is False

    @pytest.mark.asyncio
    async def test_coalesce_verification_is_sanitized_but_compares_raw(
        self, monkeypatch
    ):
        """Issue #1536 review F1: verify displays only the closed-domain view
        while the pass/fail verdict still uses raw parsed values."""
        from agents.provisioning import server as provisioning_server
        from providers.redaction import Redactor

        secret = "AbCdEfGhIjKlMnOp"
        redactor = Redactor()
        redactor.register("unscoped", "tests/verify-coalesce", secret)
        monkeypatch.setattr(
            provisioning_server, "get_shared_redactor", lambda: redactor
        )
        digits = "9" * 3999
        ssh = self._base(
            {
                "ethtool -c": SSHResult(
                    stdout="Coalesce parameters for eth0:\n"
                    f"Adaptive RX: {secret}\n"
                    f"CQE mode RX: {secret}\n"
                    f"rx-usecs: {digits}\n"
                    "rx-frames: 128\n"
                    "stats-block-usecs: 1024\n"
                )
            }
        )
        result = await make_handlers(ssh)["verify_host_tuning"](
            host="sut",
            interface="eth0",
            expected={
                "coalesce": {
                    "adaptive_rx": "on",
                    "cqe_mode_rx": "on",
                    "rx_usecs": 8,
                    "rx_frames": 128,
                    "stats_block_usecs": 1024,
                }
            },
        )
        coalesce = result["checks"]["coalesce"]
        assert coalesce["actual"] == {
            "adaptive_rx": "[unexpected-value]",
            "cqe_mode_rx": "[unexpected-value]",
            "rx_usecs": "[unexpected-value]",
            "rx_frames": 128,
            "stats_block_usecs": 1024,
        }
        assert coalesce["ok"] is False
        assert {item["key"] for item in coalesce["mismatches"]} == {
            "adaptive_rx",
            "cqe_mode_rx",
            "rx_usecs",
        }
        assert all(
            item["actual"] == "[unexpected-value]" for item in coalesce["mismatches"]
        )
        # A matching in-domain value stays typed and is not reported.
        assert "stats_block_usecs" not in {
            item["key"] for item in coalesce["mismatches"]
        }
        rendered = json.dumps(result)
        assert secret not in rendered
        assert secret.lower() not in rendered
        assert digits not in rendered
        assert len(json.dumps(coalesce)) < 4096

    @pytest.mark.asyncio
    async def test_verify_rejects_absurd_channel_declaration(self) -> None:
        """Issue #1536 P6: an implausible expected channel count fails closed
        and the whole verification payload stays bounded."""
        digits = "9" * 3999
        ssh = self._base(
            {
                "ethtool -l": SSHResult(
                    stdout="Channel parameters for eth0:\n"
                    "Pre-set maximums:\nCombined:    16\n"
                    "Current hardware settings:\n"
                    f"Combined:    {digits}\n"
                )
            }
        )
        result = await make_handlers(ssh)["verify_host_tuning"](
            host="sut", interface="eth0", expected={"channels": int(digits)}
        )
        assert result["all_ok"] is False
        assert "invalid:channels" in result["checks"]
        rendered = json.dumps(result)
        assert digits not in rendered
        assert len(rendered) < 8192

    @pytest.mark.asyncio
    async def test_verify_absurd_live_channels_fails_closed(self) -> None:
        """Issue #1536 P6: a hostile live channel read cannot pass even when it
        matches the declared value."""
        digits = "9" * 3999
        ssh = self._base(
            {
                "ethtool -l": SSHResult(
                    stdout="Channel parameters for eth0:\n"
                    "Pre-set maximums:\nCombined:    16\n"
                    "Current hardware settings:\n"
                    f"Combined:    {digits}\n"
                )
            }
        )
        result = await make_handlers(ssh)["verify_host_tuning"](
            host="sut", interface="eth0", expected={"channels": 4}
        )
        check = result["checks"]["channels"]
        assert check["ok"] is False
        assert check["actual"] == "[unexpected-value]"
        assert "error" in check
        rendered = json.dumps(result)
        assert digits not in rendered
        assert len(rendered) < 8192

    @pytest.mark.asyncio
    async def test_tune_hosts_rejects_absurd_channels_before_mutation(self) -> None:
        """Issue #1536 P6: tune_hosts bounds an absurd channel declaration."""
        digits = int("9" * 3999)
        ssh = MockSSHExecutor(
            results={"ethtool -l": SSHResult(stdout=ETHTOOL_L_MULTI_QUEUE)}
        )
        result = await make_handlers(ssh)["tune_hosts"](
            targets=[{"host": "10.0.0.1", "interface": "eth0", "channels": digits}]
        )
        assert result.is_error
        body = json.loads(result.content[0].text)
        rendered = json.dumps(body)
        assert body["evidence_recorded"] is False
        assert "channels must be less than" in body["error"]
        assert "9" * 3999 not in rendered
        assert len(rendered) < 4096
        assert not any("ethtool -L" in call["command"] for call in ssh.calls)

    @pytest.mark.asyncio
    async def test_flow_rule_raw_field_keys_are_collapsed(self, monkeypatch):
        """Issue #1536 review F5: lowercased ``raw:*`` field keys must not
        leak a mixed-case secret through the verification aggregate."""
        from agents.provisioning import server as provisioning_server
        from providers.redaction import Redactor
        from tests.test_ethtool_flow_rules import _tcp4_table

        secret = "AbCdEfGhIjKlMnOp"
        redactor = Redactor()
        redactor.register("unscoped", "tests/flow-rule-key", secret)
        monkeypatch.setattr(
            provisioning_server, "get_shared_redactor", lambda: redactor
        )
        table = _tcp4_table(extra_qualifier=f"{secret}: vendor mask: 0xff\n")
        ssh = self._base({"ethtool -u": SSHResult(stdout=table)})
        result = await make_handlers(ssh)["verify_host_tuning"](
            host="10.0.0.1",
            interface="eno16695np0",
            expected={"flow_steering_rules": []},
        )
        actual = result["checks"]["flow_steering_rules"]["actual"]
        fields = actual["rules"][0]["fields"]
        assert "[unexpected-field]" in fields
        assert not any(key.startswith("raw:") for key in fields)
        rendered = json.dumps(result)
        assert secret not in rendered
        assert secret.lower() not in rendered
        assert len(json.dumps(actual)) < 8192

    @pytest.mark.asyncio
    async def test_qdisc_kind_uses_finite_diagnostic_domain(self, monkeypatch):
        """Issue #1536 review F6: a casefolded secret qdisc kind is replaced by
        a bounded marker while the raw kind still drives the verdict."""
        from agents.provisioning import server as provisioning_server
        from providers.redaction import Redactor

        secret = "AbCdEfGhIjKlMnOp"
        redactor = Redactor()
        redactor.register("unscoped", "tests/qdisc-kind", secret)
        monkeypatch.setattr(
            provisioning_server, "get_shared_redactor", lambda: redactor
        )
        ssh = self._base({"tc qdisc show": SSHResult(stdout=f"qdisc {secret} 1: root")})
        result = await make_handlers(ssh)["verify_host_tuning"](
            host="10.0.0.1",
            interface="eno1",
            expected={"qdisc": "fq"},
        )
        check = result["checks"]["qdisc"]
        assert check["root"] == "[unexpected-qdisc]"
        assert check["actual"] == "[unexpected-qdisc]"
        assert check["ok"] is False
        rendered = json.dumps(check)
        assert secret not in rendered
        assert secret.lower() not in rendered
        assert len(rendered) < 4096

    @pytest.mark.asyncio
    @pytest.mark.parametrize("inventory,ok", [("tx-0", True), ("tx-0 tx-1", False)])
    async def test_xps_requires_readback_for_every_exposed_queue(self, inventory, ok):
        ssh = self._base(
            {
                "for d in": SSHResult(stdout=_xps_readback({0: [1]})),
                "ls /sys/class/net/eno1/queues/": SSHResult(stdout=inventory),
            }
        )
        result = await make_handlers(ssh)["verify_host_tuning"](
            host="10.0.0.1", interface="eno1", expected={"xps": {"0": [1]}}
        )
        assert result["all_ok"] is ok
        if not ok:
            assert "inventory" in result["checks"]["xps"]["readback_error"]

    @pytest.mark.asyncio
    async def test_xps_mismatch_detected(self):
        ssh = self._base(
            {
                "for d in": SSHResult(stdout=_xps_readback({0: [193]})),
                "cat /sys/devices/system/cpu/possible": SSHResult(stdout="0-767"),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["verify_host_tuning"](
            host="10.0.0.1",
            interface="eno16695np0",
            expected={"xps": [{"queue": 0, "cpus": [192]}]},
        )
        assert result["checks"]["xps"]["ok"] is False
        assert result["all_ok"] is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("extra", "rc"),
        [("not-json\n", 0), ('{"queue":1,"cpus":"garbage"}', 0), ("", 1)],
    )
    async def test_xps_partial_malformed_readback_surfaces_warning(self, extra, rc):
        ssh = self._base(
            {
                "for d in": SSHResult(
                    stdout=_xps_readback({0: [192]}) + extra, exit_code=rc
                ),
                "cat /sys/devices/system/cpu/possible": SSHResult(stdout="0-767"),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["verify_host_tuning"](
            host="10.0.0.1",
            interface="eno16695np0",
            expected={"xps": [{"queue": 0, "cpus": [192]}]},
        )
        assert result["checks"]["xps"]["ok"] is False
        if rc:
            assert (
                result["checks"]["xps"]["readback_error"]
                == f"XPS queue mask read failed (exit status {rc})"
            )
        else:
            assert "malformed" in result["checks"]["xps"]["readback_error"]
        assert result["all_ok"] is False

    @pytest.mark.asyncio
    async def test_xps_unlisted_queue_must_be_empty(self):
        ssh = self._base(
            {
                "for d in": SSHResult(stdout=_xps_readback({0: [192], 1: [193]})),
                "cat /sys/devices/system/cpu/possible": SSHResult(stdout="0-767"),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["verify_host_tuning"](
            host="10.0.0.1",
            interface="eno16695np0",
            expected={"xps": [{"queue": 0, "cpus": [192]}]},
        )
        assert result["checks"]["xps"]["ok"] is False
        assert any(m["queue"] == 1 for m in result["checks"]["xps"]["mismatches"])

    @pytest.mark.asyncio
    async def test_declared_irq_cpus_with_no_discovered_irqs_fails(self):
        ssh = self._base(
            {
                "msi_irqs": SSHResult(stdout=""),
                "/proc/interrupts": SSHResult(stdout=""),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["verify_host_tuning"](
            host="10.0.0.1",
            interface="eno16695np0",
            expected={"irq_cpus": "192-199"},
        )
        assert result["checks"]["irq"]["ok"] is False
        assert result["all_ok"] is False

    @pytest.mark.asyncio
    async def test_name_scoped_irq_verification_ignores_other_vectors(self):
        ssh = self._base(
            {
                "readlink -f": SSHResult(stdout="0001:3f:00.0\n"),
                "awk -v pat=": SSHResult(
                    stdout="1473\tIR-PCI-MSIX-0001:3f:00.0\t"
                    "mlx5_comp0@pci:0001:3f:00.0\n"
                    "1474\tIR-PCI-MSIX-0001:3f:00.1\t"
                    "mlx5_async0@pci:0001:3f:00.0\n"
                ),
                "smp_affinity_list": SSHResult(stdout="193"),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["verify_host_tuning"](
            host="10.0.0.1",
            interface="eno16695np0",
            expected={"irq_name_pattern": "mlx5_comp0@", "irq_cpus": [193]},
        )
        assert result["checks"]["irq"]["irq_numbers"] == [1473]
        assert result["checks"]["irq"]["excluded_vectors"] == [
            {"name": "mlx5_async0@pci:0001:3f:00.0", "irq": 1474}
        ]
        assert result["checks"]["irq"]["ok"] is True
        assert result["all_ok"] is True

    @pytest.mark.asyncio
    async def test_require_address_fails_when_unaddressed(self):
        ssh = self._base()
        handlers = make_handlers(ssh)
        result = await handlers["verify_host_tuning"](
            host="10.0.0.1",
            interface="eno16695np0",
            expected={"require_address": True},
        )
        assert result["checks"]["address"]["ok"] is False
        assert result["all_ok"] is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("key", ["rmem_max", "wmem_max"])
    async def test_sysctl_actual_is_redacted_and_bounded(self, key: str):
        """Issue #1536: sysctl readback is raw remote evidence."""
        secret = "S3cr3t" + "Q" * 594
        payload = f"Bearer {secret} " + "z" * 600
        ssh = self._base({f"sysctl -n net.core.{key}": SSHResult(stdout=payload)})
        result = await make_handlers(ssh)["verify_host_tuning"](
            host="10.0.0.1", interface="eno16695np0", expected={key: 4096}
        )
        actual = result["checks"][key]["actual"]
        assert secret not in actual
        assert "[REDACTED:" in actual
        assert "[truncated" in actual
        assert len(actual) <= 500
        assert result["checks"][key]["ok"] is False

    @pytest.mark.asyncio
    async def test_flow_steering_actual_is_redacted_and_bounded(self):
        """Issue #1536: parsed rule fields and raw stdout both need sanitizing."""
        from tests.test_ethtool_flow_rules import _tcp4_table

        secret = "S3cr3t" + "Q" * 594
        table = _tcp4_table(
            extra_qualifier=f"Future field: Bearer {secret} mask: 0xffff\n"
            + "z" * 600
            + "\n"
        )
        ssh = self._base({"ethtool -u": SSHResult(stdout=table)})
        result = await make_handlers(ssh)["verify_host_tuning"](
            host="10.0.0.1",
            interface="eno16695np0",
            expected={"flow_steering_rules": []},
        )
        actual = result["checks"]["flow_steering_rules"]["actual"]
        rendered = json.dumps(actual)
        assert secret not in rendered
        assert "[REDACTED:" in rendered
        assert "[truncated" in actual["stdout"]
        assert len(actual["stdout"]) <= 240

    @pytest.mark.asyncio
    async def test_sysctl_verdict_uses_raw_readback(self, monkeypatch):
        """Issue #1536 M3: redaction must not change the pass/fail comparison."""
        from agents.provisioning import server as provisioning_server
        from providers.redaction import Redactor

        secret = "1073741824"
        redactor = Redactor()
        redactor.register("unscoped", "tests/sysctl-readback", secret)
        monkeypatch.setattr(
            provisioning_server, "get_shared_redactor", lambda: redactor
        )
        ssh = self._base({"sysctl -n net.core.rmem_max": SSHResult(stdout=secret)})
        result = await make_handlers(ssh)["verify_host_tuning"](
            host="10.0.0.1", interface="eno16695np0", expected={"rmem_max": int(secret)}
        )
        check = result["checks"]["rmem_max"]
        assert check["actual"] != secret
        assert "[REDACTED:" in check["actual"]
        assert check["ok"] is True
        assert result["all_ok"] is True

    @pytest.mark.asyncio
    async def test_flow_steering_verdict_uses_raw_readback(self, monkeypatch):
        """Issue #1536 M3: sanitized evidence must not drive rule matching."""
        from agents.provisioning import server as provisioning_server
        from providers.redaction import Redactor
        from tests.test_ethtool_flow_rules import _tcp4_table

        secret = "12345678"
        redactor = Redactor()
        redactor.register("unscoped", "tests/flow-rule-readback", secret)
        monkeypatch.setattr(
            provisioning_server, "get_shared_redactor", lambda: redactor
        )
        table = _tcp4_table(action=f"Action: Direct to queue {secret}")
        ssh = self._base({"ethtool -u": SSHResult(stdout=table)})
        result = await make_handlers(ssh)["verify_host_tuning"](
            host="10.0.0.1",
            interface="eno16695np0",
            expected={
                "flow_steering_rules": [
                    {"flow_type": "tcp4", "queue": int(secret), "dst_port": 443}
                ]
            },
        )
        check = result["checks"]["flow_steering_rules"]
        assert "[REDACTED:" in json.dumps(check["actual"])
        assert check["ok"] is True
        assert result["all_ok"] is True

    @pytest.mark.asyncio
    async def test_huge_flow_rule_id_is_bounded(self):
        """Issue #1536 B2: a 3,999-digit rule ID must render as a marker."""
        from tests.test_ethtool_flow_rules import _tcp4_table

        digits = "9" * 3999
        table = _tcp4_table().replace("Filter: 5", f"Filter: {digits}")
        ssh = self._base({"ethtool -u": SSHResult(stdout=table)})
        result = await make_handlers(ssh)["verify_host_tuning"](
            host="10.0.0.1",
            interface="eno16695np0",
            expected={
                "flow_steering_rules": [
                    {"flow_type": "tcp4", "queue": 3, "dst_port": 443}
                ]
            },
        )
        actual = result["checks"]["flow_steering_rules"]["actual"]
        rendered = json.dumps(actual)
        assert actual["rules"][0]["id"] == "[unexpected-value]"
        assert digits not in rendered
        assert len(rendered) < 8192

    def test_verification_diagnostic_includes_all_twelve_failures(self):
        """Issue #1536 I1/F7: twelve failures and their unique errors must all
        fit inside the aggregate budget without an elision marker."""
        checks: dict[str, dict] = {}
        for index in range(12):
            checks[f"fail_{index:02d}"] = {
                "ok": False,
                "error": f"unique error {index:02d}",
            }
        for index in range(12):
            checks[f"pass_{index:02d}"] = {"ok": True}
        rendered = _verification_diagnostic(checks)
        assert rendered.startswith("failed: 12 [")
        for index in range(12):
            name = f"fail_{index:02d}"
            assert f'"{name}"' in rendered
            assert f'"unique error {index:02d}"' in rendered
        assert "more failing checks" not in rendered
        assert len(rendered) <= _VERIFICATION_AGGREGATE_LIMIT

    def test_verification_diagnostic_marks_only_unfittable_failures(self):
        """Issue #1536 I1/F7: a hundred failures stay bounded and report how
        many could not fit in the header."""
        checks: dict[str, dict] = {
            f"fail_{index:03d}": {
                "ok": False,
                "error": f"unique error {index:03d}",
            }
            for index in range(100)
        }
        rendered = _verification_diagnostic(checks)
        assert rendered.startswith("failed: 100 [")
        assert "more failing checks" in rendered
        assert len(rendered) <= _VERIFICATION_AGGREGATE_LIMIT

    def test_verification_diagnostic_bounded_with_max_length_names_and_errors(self):
        """Issue #1536 G1: max-length names/errors stay bounded, keep a count
        header, and still reserve space for at least one full error."""
        prefix = "N" * 76
        checks: dict[str, dict] = {}
        for index in range(12):
            checks[f"{prefix}{index:04d}"] = {
                "ok": False,
                "error": ("E" * 156) + f"{index:04d}",
            }
        rendered = _verification_diagnostic(checks)
        lines = rendered.split("\n")
        assert lines[0].startswith("failed: 12 [")
        assert "more failing checks" in lines[0]
        assert len(rendered) <= _VERIFICATION_AGGREGATE_LIMIT
        # The reserved error section is separate from the verbose evidence.
        error_lines = [line for line in lines[1:] if line.startswith('"')]
        assert error_lines
        assert any(
            json.dumps(("E" * 156) + f"{index:04d}") in line
            for line in error_lines
            for index in range(12)
        )
        assert not rendered.endswith("\\")

    def test_verification_diagnostic_bounded_for_escaped_utf8_errors(self):
        """Issue #1536 G1: truncation never yields an invalid escape suffix."""
        checks = {
            f"f{index}": {"ok": False, "error": ("\u00e9" * 400)} for index in range(12)
        }
        rendered = _verification_diagnostic(checks)
        assert len(rendered) <= _VERIFICATION_AGGREGATE_LIMIT
        rendered.encode("utf-8")

    def test_verification_diagnostic_keeps_late_failure_with_large_evidence(self):
        """Issue #1536 I1: verbose truncation cannot hide a later failure."""
        checks: dict[str, dict] = {}
        for index in range(8):
            checks[f"noise_{index}"] = {
                "ok": True,
                "evidence": ["x" * 240 for _ in range(8)],
            }
        checks["xps"] = {
            "ok": False,
            "error": "queue 3 missing from xps readback",
            "evidence": ["y" * 240 for _ in range(8)],
        }
        checks["address"] = {
            "ok": False,
            "error": "no live address",
            "evidence": ["z" * 240 for _ in range(8)],
        }
        rendered = _verification_diagnostic(checks)
        assert len(rendered) <= _VERIFICATION_AGGREGATE_LIMIT
        assert '"xps"' in rendered
        assert '"address"' in rendered
        assert '"queue 3 missing from xps readback"' in rendered
        assert '"no live address"' in rendered

    def test_verification_render_keeps_late_failing_check(self):
        """Issue #1536: a failing check must survive the render cap."""
        checks = {
            "qdisc": {"ok": True},
            "congestion_control": {"ok": True},
            "channels": {"ok": True},
            "mtu": {"ok": True},
            "coalesce": {"ok": True},
            "xps": {"ok": True},
            "require_address": {"ok": True},
            "rmem_max": {"ok": True},
            "wmem_max": {"ok": True},
            "ip": {
                "actual": [],
                "actual_interfaces": [],
                "expected": "10.0.0.1/24",
                "ok": False,
                "error": "address missing",
            },
        }
        rendered = _verification_diagnostic(checks)
        assert rendered.index('"ip"') < rendered.index('"qdisc"')
        assert "address missing" in rendered
        assert "10 entries total, 8 shown" in rendered

    def test_verification_render_caps_recursion_depth(self):
        """Issue #1536: nested check evidence must not recurse without bound."""
        nested: dict = {"ok": True}
        for _ in range(8):
            nested = {"nested": nested}
        rendered = _verification_diagnostic({"deep": nested})
        assert "[depth-limit]" in rendered

    @pytest.mark.asyncio
    @pytest.mark.parametrize("key", ["qdisc", "congestion_control"])
    async def test_case_variant_secret_expectation_rejected(self, monkeypatch, key):
        """Issue #1536 G5: a case variant of a registered secret in a qdisc or
        congestion-control expectation is redacted before casefolding."""
        from agents.provisioning import server as provisioning_server
        from providers.redaction import Redactor

        secret = {"qdisc": "Fq_Codel", "congestion_control": "Westwood"}[key]
        redactor = Redactor()
        redactor.register("unscoped", f"tests/g5-{key}", secret)
        monkeypatch.setattr(
            provisioning_server, "get_shared_redactor", lambda: redactor
        )
        ssh = MockSSHExecutor(
            results={
                "ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE),
                "tc qdisc show": SSHResult(stdout="qdisc noqueue 0: root"),
            }
        )
        result = await make_handlers(ssh)["verify_host_tuning"](
            host="sut", interface="eth0", expected={key: secret}
        )
        rendered = json.dumps(result)
        assert secret not in rendered
        assert secret.lower() not in rendered
        assert f"invalid:{key}" in result["checks"]
        assert result["checks"][f"invalid:{key}"]["ok"] is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("key", ["qdisc", "congestion_control"])
    async def test_arbitrary_case_variant_secret_rejected_by_allowlist(
        self, monkeypatch, key
    ):
        """Issue #1536 G5: the finite allowlist rejects an arbitrary
        case-variant secret that the case-sensitive redactor cannot see."""
        from agents.provisioning import server as provisioning_server
        from providers.redaction import Redactor

        secret = "ZzTopSecret"
        redactor = Redactor()
        redactor.register("unscoped", f"tests/g5-arb-{key}", secret)
        monkeypatch.setattr(
            provisioning_server, "get_shared_redactor", lambda: redactor
        )
        ssh = MockSSHExecutor(
            results={
                "ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE),
                "tc qdisc show": SSHResult(stdout="qdisc noqueue 0: root"),
            }
        )
        result = await make_handlers(ssh)["verify_host_tuning"](
            host="sut", interface="eth0", expected={key: secret.upper()}
        )
        rendered = json.dumps(result)
        assert secret.lower() not in rendered
        assert f"invalid:{key}" in result["checks"]


class TestDeviceHelpers:
    def test_awk_escape_keeps_colons_and_escapes_dots(self):
        assert _awk_regex_escape("0000:21:00.0") == r"0000:21:00\.0"

    def test_device_path_valid(self):
        assert _device_path("eno1", "") == "/sys/class/net/eno1/device"
        assert _device_path("eth0@if5", "") == "/sys/class/net/eth0@if5/device"
        assert _device_path("", "0000:21:00.0") == "/sys/bus/pci/devices/0000:21:00.0"

    def test_device_path_rejects_traversal_and_slashes(self):
        with pytest.raises(ValueError):
            _device_path("../../etc", "")
        with pytest.raises(ValueError):
            _device_path("/abs", "")
        with pytest.raises(ValueError):
            _device_path("", "0000:21:00.0/../../x")


COALESCE_TEXT_ONE_LINE_CQE = """\
Coalesce parameters for eno16695np0:
Adaptive RX: on  TX: off
rx-usecs: 8
rx-frames: 128
CQE mode RX: on  TX: off
"""


def test_parses_one_line_cqe_mode_rx_tx():
    result = parse_ethtool_coalesce(COALESCE_TEXT_ONE_LINE_CQE)

    assert result["values"]["cqe_mode_rx"] == "on"
    assert result["values"]["cqe_mode_tx"] == "off"


@pytest.mark.asyncio
async def test_irq_name_table_interface_token_is_exact(monkeypatch):
    from agents.provisioning import server

    ssh = MockSSHExecutor(
        results={
            "readlink -f": SSHResult(stdout=""),
            "awk -v pat=": SSHResult(
                stdout="101\tIR-PCI-MSIX\tnp0-TxRx-0\n102\tIR-PCI-MSIX\tnp00-TxRx-0\n103\tIR-PCI-MSIX\tnp0-backup-TxRx-0\n"
            ),
        }
    )
    monkeypatch.setattr(server, "_ssh", ssh)

    _pci, vectors = await server._irq_name_table("10.0.0.1", interface="np0")

    assert [vector["name"] for vector in vectors] == ["np0-TxRx-0"]


@pytest.mark.asyncio
async def test_irq_name_table_pci_matches_chip_field(monkeypatch):
    from agents.provisioning import server

    ssh = MockSSHExecutor(
        results={
            "awk -v pat=": SSHResult(
                stdout="101\tIR-PCI-MSIX-0000:af:00.0\tbnxt1-TxRx-0\n"
            ),
        }
    )
    monkeypatch.setattr(server, "_ssh", ssh)

    _pci, vectors = await server._irq_name_table(
        "10.0.0.1", pci="0000:af:00.0", interface=""
    )

    assert [vector["name"] for vector in vectors] == ["bnxt1-TxRx-0"]


# ---------------------------------------------------------------------------
# Verification evidence recording (issue #1447)
# ---------------------------------------------------------------------------


class TestVerificationRecording:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("append_fails", [True, False])
    async def test_contract_verification_is_recorded_on_the_kernel_step(
        self, monkeypatch, append_fails
    ):
        from agents.provisioning import kernel, server

        ssh = MockSSHExecutor(
            results={
                "tc qdisc show": SSHResult(stdout="qdisc fq 8001: root refcnt 2"),
                "ip -o addr show": SSHResult(
                    stdout="2: eno16695np0    inet 10.0.0.1/24 brd 10.0.0.255 scope global\n"
                ),
            }
        )
        handlers = make_handlers(ssh)
        monkeypatch.setenv("TICKET_ID", "PERF-TEST")

        async def _active(ticket_id=None, **kwargs):
            return {
                "id": "PERF-TEST",
                "status": "awaiting_provision",
                "custom_fields": {
                    "assigned_hardware_ips": {"targets": ["10.0.0.1"]},
                    "host_bindings": {"h1": {"host": "10.0.0.1"}},
                },
            }

        monkeypatch.setattr(server, "assert_ticket_active", _active)
        monkeypatch.setattr(kernel, "current_kernel_step", lambda ticket: (2, object()))
        monkeypatch.setattr(
            kernel, "read_transition", lambda cf, step_id: {"hosts": {}}
        )
        from tests.fake_rhel import FakeKernelStore

        FakeKernelStore.reset({"custom_fields": {}})
        monkeypatch.setattr(server, "AuditedAsyncHTTPClient", FakeKernelStore)
        written: dict = {}

        async def _write(ticket_id, step_id, transition, **kwargs):
            if append_fails:
                raise RuntimeError("transition unavailable")
            written["ticket"] = ticket_id
            written["step"] = step_id
            written["transition"] = transition
            written["authoritative_hosts"] = kwargs.get("authoritative_hosts")
            return transition

        monkeypatch.setattr(kernel, "write_transition", _write)

        async def _fetch(ticket_id=None, state_store_url=None):
            return {
                "id": "PERF-TEST",
                "status": "awaiting_provision",
                "custom_fields": {},
            }

        monkeypatch.setattr(server, "fetch_ticket", _fetch)

        result = await handlers["verify_host_tuning"](
            host="10.0.0.1",
            interface="eno16695np0",
            expected={"qdisc": "fq", "require_address": True},
        )

        assert result.get("all_ok") is True, result
        assert result["evidence_recorded"] is True
        assert result["transition_recorded"] is (not append_fails)
        if append_fails:
            assert any(
                "transition audit append failed" in w for w in result["warnings"]
            )
            assert any(
                key.startswith("tuning_evidence:")
                for key in FakeKernelStore.custom_fields()
            )
            return
        assert written["ticket"] == "PERF-TEST"
        assert written["step"] == 2
        record = written["transition"]["tuning_verifications"][0]
        assert record["host"] == "10.0.0.1"
        assert record["ok"] is True
        assert record["contract_hash"]
        assert record["require_address"] is True
        assert record["verified_elements"] == ["qdisc", "require_address"]
        assert record["element_values"] == {"qdisc": "fq", "require_address": True}
        assert record["failed"] == []
        assert written["authoritative_hosts"] is False

    @pytest.mark.asyncio
    async def test_bare_probe_is_not_recorded_as_evidence(self, monkeypatch):
        from agents.provisioning import kernel, server

        ssh = MockSSHExecutor(
            results={"tc qdisc show": SSHResult(stdout="qdisc fq 8001: root refcnt 2")}
        )
        handlers = make_handlers(ssh)
        monkeypatch.setenv("TICKET_ID", "PERF-TEST")

        async def _active(ticket_id=None, **kwargs):
            return {
                "id": "PERF-TEST",
                "status": "awaiting_provision",
                "custom_fields": {
                    "assigned_hardware_ips": {"targets": ["10.0.0.1"]},
                    "host_bindings": {"h1": {"host": "10.0.0.1"}},
                },
            }

        monkeypatch.setattr(server, "assert_ticket_active", _active)
        called = {"write": False}

        async def _write(*args, **kwargs):  # pragma: no cover - must not run
            called["write"] = True

        monkeypatch.setattr(kernel, "write_transition", _write)

        async def _fetch(ticket_id=None, state_store_url=None):
            return {
                "id": "PERF-TEST",
                "status": "awaiting_provision",
                "custom_fields": {},
            }

        monkeypatch.setattr(server, "fetch_ticket", _fetch)

        await handlers["verify_host_tuning"](
            host="10.0.0.1", interface="eno16695np0", expected=None
        )
        assert called["write"] is False

    @pytest.mark.asyncio
    async def test_evidence_patch_failure_returns_mcp_error(self, monkeypatch):
        from agents.provisioning import kernel, server

        ssh = MockSSHExecutor(
            results={"tc qdisc show": SSHResult(stdout="qdisc fq 8001: root refcnt 2")}
        )
        handlers = make_handlers(ssh)
        monkeypatch.setenv("TICKET_ID", "PERF-TEST")

        async def _active(ticket_id=None, **kwargs):
            return {
                "id": "PERF-TEST",
                "status": "awaiting_provision",
                "custom_fields": {
                    "assigned_hardware_ips": {"targets": ["10.0.0.1"]},
                    "host_bindings": {"h1": {"host": "10.0.0.1"}},
                },
            }

        monkeypatch.setattr(server, "assert_ticket_active", _active)
        monkeypatch.setattr(kernel, "current_kernel_step", lambda ticket: (2, object()))
        monkeypatch.setattr(kernel, "read_transition", lambda cf, step_id: {})

        async def _fetch(ticket_id=None, state_store_url=None):
            return {"status": "awaiting_provision", "custom_fields": {}}

        monkeypatch.setattr(server, "fetch_ticket", _fetch)

        from unittest.mock import AsyncMock

        from tests.fake_rhel import FakeKernelStore

        monkeypatch.setattr(server, "AuditedAsyncHTTPClient", FakeKernelStore)
        monkeypatch.setattr(
            FakeKernelStore,
            "patch",
            AsyncMock(side_effect=RuntimeError("PATCH failed")),
        )
        result = await handlers["verify_host_tuning"](
            host="10.0.0.1", interface="eno16695np0", expected={"qdisc": "fq"}
        )
        assert result.is_error
        payload = json.loads(result.content[0].text)
        assert payload["all_ok"] is False
        assert payload["checks"]["evidence_recorded"]["ok"] is False


class _ChangingBootSSH(MockSSHExecutor):
    """SSH mock whose boot id changes between the two reads."""

    def __init__(self, results, boot_ids):
        super().__init__(results)
        self._boot_ids = list(boot_ids)

    async def run(self, host, command, timeout=300, mutating=None, **kwargs):
        if "/proc/sys/kernel/random/boot_id" in command:
            self.calls.append({"method": "run", "host": host, "command": command})
            value = self._boot_ids.pop(0) if self._boot_ids else ""
            return SSHResult(stdout=value + "\n", exit_code=0)
        return await super().run(
            host, command, timeout=timeout, mutating=mutating, **kwargs
        )


class TestVerificationBootStability:
    @pytest.mark.asyncio
    async def test_reboot_during_verification_is_not_evidence(self):
        ssh = _ChangingBootSSH(
            {"tc qdisc show": SSHResult(stdout="qdisc fq 8001: root refcnt 2")},
            [
                "11111111-1111-1111-1111-111111111111",
                "22222222-2222-2222-2222-222222222222",
            ],
        )
        handlers = make_handlers(ssh)
        result = await handlers["verify_host_tuning"](
            host="10.0.0.1", interface="eno16695np0", expected={"qdisc": "fq"}
        )
        assert result["all_ok"] is False
        assert result["checks"]["boot_id"]["ok"] is False
        assert result["boot_id"] is None

    @pytest.mark.asyncio
    async def test_stable_boot_id_is_recorded(self):
        ssh = _ChangingBootSSH(
            {"tc qdisc show": SSHResult(stdout="qdisc fq 8001: root refcnt 2")},
            [
                "11111111-1111-1111-1111-111111111111",
                "11111111-1111-1111-1111-111111111111",
            ],
        )
        handlers = make_handlers(ssh)
        result = await handlers["verify_host_tuning"](
            host="10.0.0.1", interface="eno16695np0", expected={"qdisc": "fq"}
        )
        assert result["all_ok"] is True
        assert result["boot_id"] == "11111111-1111-1111-1111-111111111111"


@pytest.mark.parametrize(
    "pair",
    [
        ("", "valid"),
        ("valid", ""),
        ("--------" * 4 + "----", "valid"),
        ("valid", "garbage"),
    ],
)
async def test_both_boot_id_reads_must_be_valid(pair):
    ids = ["11111111-1111-1111-1111-111111111111" if v == "valid" else v for v in pair]
    result = await make_handlers(_ChangingBootSSH({}, ids))["verify_host_tuning"](
        host="10.0.0.1", interface="eth0", expected={"channels": 1}
    )
    assert result["all_ok"] is False and result["boot_id"] is None
    assert result["checks"]["boot_id"]["ok"] is False


async def test_unimplemented_readbacks_cannot_be_evidence():
    expected = {"offloads": {"gro": False}, "ring_rx": 128, "ring_tx": 128}
    result = await make_handlers(MockSSHExecutor())["verify_host_tuning"](
        host="10.0.0.1", interface="eth0", expected=expected
    )
    assert result["verified_elements"] == []
    assert result["all_ok"] is False
    for key in expected:
        assert result["checks"][f"unsupported:{key}"]["ok"] is False
        assert any(key in warning for warning in result["warnings"])


async def test_provision_evidence_survives_reboot_per_interface(monkeypatch):
    import asyncio

    from agents import server_utils
    from agents.provisioning import server
    from agents.provisioning.host_state import (
        contract_field,
        evidence_field,
        gate_for_ticket,
    )
    from tests.fake_rhel import FakeKernelStore

    host = "10.0.0.1"
    before = "11111111-1111-1111-1111-111111111111"
    after = "22222222-2222-2222-2222-222222222222"
    canonical = "192.168.0.1"
    fields = {
        "resource_provider_metadata": {"ip_mapping": {host: canonical}},
        "execution_plan": {
            "current_step": 0,
            "steps": [{"id": 0, "agent_type": "provision"}],
        },
        "assigned_hardware_ips": {"targets": [host]},
        "host_bindings": {"h1": {"host": host}},
    }
    FakeKernelStore.reset(
        {"id": "PERF-TEST", "status": "awaiting_provision", "custom_fields": fields}
    )
    monkeypatch.setenv("TICKET_ID", "PERF-TEST")
    monkeypatch.setattr(server_utils, "AuditedAsyncHTTPClient", FakeKernelStore)
    monkeypatch.setattr(server, "AuditedAsyncHTTPClient", FakeKernelStore)
    monkeypatch.setattr(server, "assert_ticket_active", server_utils.fetch_ticket)
    ssh = MockSSHExecutor(
        results={
            "ethtool -l": SSHResult(
                stdout=ETHTOOL_L_MULTI_QUEUE.replace(
                    "Combined:    4", "Combined:    16"
                )
            )
        }
    )
    handlers = make_handlers(ssh)

    async def verify(iface, **kwargs):
        return await handlers["verify_host_tuning"](
            host=host, interface=iface, expected={"channels": 16}, **kwargs
        )

    async def declare(interfaces, channels, replace=True):
        return await handlers["declare_tuning_contract"](
            host=host,
            interfaces=interfaces,
            expected={i: {"channels": channels} for i in interfaces},
            replace=replace,
            reason="test interface set",
        )

    assert (await declare(["typo", "eno1"], 16))["status"] == "ok"
    assert (await declare(["eno2"], 16, replace=False))["status"] == "ok"
    key = contract_field(canonical)
    cf = FakeKernelStore.custom_fields()
    ssh._results["ip link show dev missing"] = SSHResult(exit_code=1)
    missing = await declare(["missing"], 16)
    assert missing.is_error and "missing or inaccessible" in missing.content[0].text
    assert "eno1" in cf[key]["interfaces"]

    # Both writers must read the old snapshot before either PATCH lands.
    barrier = asyncio.Barrier(2)
    original_patch = FakeKernelStore.patch

    async def interleaved_patch(client, url, **kwargs):
        if kwargs["json"].get("append_evidence"):
            await asyncio.wait_for(barrier.wait(), timeout=5)
        return await original_patch(client, url, **kwargs)

    monkeypatch.setattr(FakeKernelStore, "patch", interleaved_patch)
    assert all(
        r["all_ok"] for r in await asyncio.gather(verify("eno1"), verify("eno2"))
    )
    cf = FakeKernelStore.custom_fields()
    monkeypatch.setattr(FakeKernelStore, "patch", original_patch)
    assert set(cf[key]["interfaces"]) == {"eno1", "eno2", "typo"}
    assert cf[evidence_field(canonical, "eno1")]["records"][0]["boot_id"] == before
    cf["kernel_transitions"] = {
        "1": {
            "requested_hosts": [canonical],
            "hosts": {canonical: {"post_boot_id": after}},
        }
    }
    ssh._results["/proc/sys/kernel/random/boot_id"] = SSHResult(stdout=after)
    assert (await verify("eno1"))["all_ok"]

    def decision():
        return gate_for_ticket(cf, 1)[canonical]

    assert decision()["action"] == "hold" and "eno2" in decision()["reason"]
    ssh._results["ethtool -l"] = SSHResult(
        stdout=ETHTOOL_L_MULTI_QUEUE.replace("Combined:    4", "Combined:    63")
    )
    assert not (await verify("eno2"))["all_ok"]
    assert "channels" in decision()["reason"]
    ssh._results["ethtool -l"] = SSHResult(
        stdout=ETHTOOL_L_MULTI_QUEUE.replace("Combined:    4", "Combined:    16")
    )
    assert (await verify("eno2"))["all_ok"]
    assert "typo" in decision()["reason"]
    ssh._results["ip link show dev typo"] = SSHResult(
        exit_code=1, stderr="missing device"
    )
    assert not (await verify("typo"))["all_ok"]
    await declare(["eno1", "eno2"], 16)
    assert "typo" in cf[key]["previous"]["interfaces"]
    assert decision()["action"] == "ok"
    cf["parsed_specs"] = {"combined_queues": 8}
    ssh._results["ethtool -l"] = SSHResult(
        stdout=ETHTOOL_L_MULTI_QUEUE.replace("Combined:    4", "Combined:    8")
    )
    assert decision()["action"] == "ok"
    await declare(["eno1", "eno2"], 8)
    assert decision()["action"] == "hold"
    for iface in ("eno1", "eno2"):
        result = await handlers["verify_host_tuning"](
            host=host, interface=iface, expected={"channels": 8}
        )
        assert result["all_ok"]
    assert decision()["action"] == "ok"

    # The target set is durable even when apply raises before any readback.
    async def failed_apply(**kwargs):
        assert {"eno3", "eno4"} <= cf[key]["interfaces"].keys()
        raise RuntimeError("device unavailable")

    monkeypatch.setattr(server, "_tune_nic_one", failed_apply)
    result = await handlers["tune_hosts"](
        targets=[
            {"host": host, "interface": iface, "channels": 8}
            for iface in ("eno3", "eno4")
        ]
    )
    assert result["results"][host]["status"] == "error"
    assert decision()["action"] == "hold"
    assert all(iface in decision()["reason"] for iface in ("eno3", "eno4"))

    cf.pop("parsed_specs")
    await handlers["tune_hosts"](
        targets=[{"host": host, "interface": "eno1", "offloads": {"gro": "off"}}]
    )
    assert set(cf[key]["interfaces"]) == {"eno1", "eno2", "eno3", "eno4"}
    assert decision()["action"] == "hold"
    original = dict(cf[key])
    error = await declare([], 16)
    assert error.is_error and "at least one interface" in error.content[0].text
    assert cf[key] == original
    renamed = await handlers["tune_hosts"](
        targets=[{"host": host, "interface": "renamed", "channels": 8}],
        remove_interfaces=["eno2"],
    )
    assert "eno2" not in cf[key]["interfaces"] and "eno1" in cf[key]["interfaces"]
    retirement = "eno2: explicitly removed verified interface"
    assert f"{canonical}: {retirement}" in renamed["warnings"]
    assert (await declare(["eno1"], 8))["status"] == "ok"
    assert retirement in decision()["warnings"]
    assert (await declare(["eno1"], 8, replace=False))["status"] == "ok"
    assert retirement in decision()["warnings"]
    assert (await declare(["eno2"], 8, replace=False))["status"] == "ok"
    assert retirement not in decision()["warnings"]


async def test_tune_hosts_warns_for_applied_settings_without_readback():
    from agents.provisioning.host_state import ticket_requires_tuning

    ssh = MockSSHExecutor(results={"ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE)})
    settings = {"offloads": {"gro": "off"}, "ring_rx": 128, "ring_tx": 128}
    host = "10.0.0.1"
    result = await make_handlers(ssh)["tune_hosts"](
        targets=[{"host": host, "interface": "eno1", "channels": 1, **settings}]
    )
    target = result["results"][host]
    assert target["status"] == "ok", target
    assert all(any(key in w for w in target["warnings"]) for key in settings)
    assert target["steps"][-1]["verify"]["verified_elements"] == ["channels"]
    assert not ticket_requires_tuning({"parsed_specs": settings})


@pytest.mark.parametrize(
    ("specs", "expected"),
    [
        (
            {"combined_queues": "max", "mtu": True},
            {"channels": "4", "mtu": "9000", "coalesce": {"rx-usecs": "8"}},
        ),
        ({"qdisc": "FQ", "require_address": False}, {"qdisc": "FQ"}),
        ({"congestion_control": "BBR"}, {"congestion_control": "BBR"}),
        ({"xps": True}, {"xps": {"0": [1]}}),
        ({"coalesce": True}, {"coalesce": {"rx-usecs": 8}}),
        ({"coalesce": {"RX-USECS": "8"}}, {"coalesce": {"rx_usecs": 8}}),
    ],
)
async def test_live_readback_enforces_only_declared_contract(
    monkeypatch, specs: dict, expected: dict
):
    from agents import server_utils
    from agents.provisioning import server
    from agents.provisioning.host_state import contract_field, gate_for_ticket
    from tests.fake_rhel import FakeKernelStore

    host = "10.0.0.1"
    fields = {
        "assigned_hardware_ips": {"targets": [host]},
        "host_bindings": {"h1": {"host": host}},
        "parsed_specs": {**specs, "interfaces": {host: ["eno1/eno9"]}},
        "kernel_transitions": {
            "1": {
                "hosts": {
                    host: {"post_boot_id": "11111111-1111-1111-1111-111111111111"}
                }
            }
        },
    }
    FakeKernelStore.reset(
        {"id": "PERF-TEST", "status": "awaiting_provision", "custom_fields": fields}
    )
    monkeypatch.setenv("TICKET_ID", "PERF-TEST")
    monkeypatch.setenv("AGENT_NAME", "provision-test")
    monkeypatch.setattr(server_utils, "AuditedAsyncHTTPClient", FakeKernelStore)
    monkeypatch.setattr(server, "AuditedAsyncHTTPClient", FakeKernelStore)
    monkeypatch.setattr(server, "assert_ticket_active", server_utils.fetch_ticket)
    handlers = make_handlers(
        MockSSHExecutor(
            results={
                "ethtool -l": SSHResult(stdout=ETHTOOL_L_MULTI_QUEUE),
                "ip link show dev eno1": SSHResult(stdout="mtu 9000"),
                "ip link show dev eno9": SSHResult(
                    exit_code=1, stderr='Device "eno9" does not exist.'
                ),
                "tc qdisc show": SSHResult(stdout="qdisc fq 0: root"),
                "sysctl -n net.ipv4.tcp_congestion_control": SSHResult(stdout="bbr"),
                "ethtool -c": SSHResult(stdout="rx-usecs: 8"),
                "for d in": SSHResult(stdout=_xps_readback({0: [1]})),
                "ls /sys/class/net/eno1/queues/": SSHResult(stdout="tx-0"),
                "cat /sys/devices/system/cpu/possible": SSHResult(stdout="0-767"),
            }
        )
    )
    assert (
        await handlers["declare_tuning_contract"](
            host=host, interfaces={"eno1": expected}, reason="ticket settings"
        )
    )["status"] == "ok"
    cf = FakeKernelStore.custom_fields()
    assert cf[contract_field(host)]["updated_by"] == "provision-test"
    assert gate_for_ticket(cf, 1)[host]["action"] == "hold"
    checked = await handlers["verify_host_tuning"](
        host=host, interface="eno1", expected=expected
    )
    assert checked["all_ok"], checked
    assert gate_for_ticket(cf, 1)[host]["action"] == "ok"

    assert gate_for_ticket(cf, 1)[host]["warnings"] == []
    previous = cf[contract_field(host)]
    for invalid in (
        {"coalesce": {}},
        {"xps": []},
        {"xps": {"0": []}},
        {"require_address": False},
        {"irq_cpus": "0-999999999"},
        {"channels": -1},
    ):
        response = await handlers["declare_tuning_contract"](
            host=host, interfaces={"eno1": invalid}, reason="invalid"
        )
        assert response.is_error
        assert cf[contract_field(host)] == previous
    for key in ("coalesce", "xps"):
        response = await handlers["verify_host_tuning"](
            host=host, interface="eno1", expected={key: {}}
        )
        assert not response["all_ok"]
        assert gate_for_ticket(cf, 1)[host]["action"] == "hold"
    if "mtu" in expected:
        narrowed = await handlers["declare_tuning_contract"](
            host=host, interfaces={"eno1": {"channels": 4}}, reason="drop MTU"
        )
        assert any("dropped verified mtu" in w for w in narrowed["warnings"])
        assert "eno1: dropped verified mtu" in cf[contract_field(host)]["warnings"]
        repeated = await handlers["declare_tuning_contract"](
            host=host, interfaces={"eno1": {"channels": 4}}, reason="same settings"
        )
        assert repeated["warnings"] == narrowed["warnings"]
        restored = await handlers["declare_tuning_contract"](
            host=host,
            interfaces={"eno1": expected},
            reason="restore MTU",
            replace=False,
        )
        assert restored["warnings"] == []
        checked = await handlers["verify_host_tuning"](
            host=host, interface="eno1", expected=expected
        )
        assert checked["all_ok"]
        assert gate_for_ticket(cf, 1)[host]["warnings"] == []


@pytest.mark.parametrize(
    "noop",
    [
        {},
        {"require_address": False},
        {"require_address": []},
        {"xps": []},
        {"coalesce": {}},
    ],
)
async def test_bulk_tuning_rejects_noop_targets_before_applying(noop):
    result = await make_handlers(MockSSHExecutor())["tune_hosts"](
        targets=[{"host": "10.0.0.1", "interface": "eno1", **noop}]
    )
    assert result.is_error
    assert not json.loads(result.content[0].text)["evidence_recorded"]


@pytest.mark.parametrize(
    "expected",
    [
        {"irq_name_pattern": []},
        {"irq_assignments": ["bad"]},
        {"expected_assignments": {}},
        {"irq_assignments": [{"irq": [], "cpu": 1}]},
    ],
)
async def test_malformed_irq_inputs_report_tool_error(expected):
    result = await make_handlers(MockSSHExecutor())["verify_host_tuning"](
        host="10.0.0.1", interface="eno1", expected=expected
    )
    assert result.is_error and "must be" in result.content[0].text


async def test_hostname_expected_ip_checks_address_presence():
    ssh = MockSSHExecutor(
        results={"ip -o addr show": SSHResult(stdout="2: eno1 inet 192.0.2.7/24")}
    )
    result = await make_handlers(ssh)["tune_hosts"](
        targets=[
            {"host": "10.0.0.1", "interface": "eno1", "expected_ip": "node.example"}
        ]
    )
    checked = result["results"]["10.0.0.1"]["steps"][-1]["verify"]
    assert checked["all_ok"] and checked["element_values"] == {"require_address": True}


def test_bulk_target_schema_classifies_every_setting() -> None:
    from pydantic import TypeAdapter

    from agents.provisioning.host_state import (
        CONTRACT_KEYS,
        QDISC_TOPOLOGY_KEYS,
        UNVERIFIED_SETTINGS,
    )
    from agents.provisioning.server import TuneHostTarget

    schema = TypeAdapter(TuneHostTarget).json_schema()
    assert schema["additionalProperties"] is False
    assert set(schema["properties"]) == (CONTRACT_KEYS - QDISC_TOPOLOGY_KEYS) | set(
        UNVERIFIED_SETTINGS
    ) | {
        "host",
        "interface",
        "disable_firewall",
        "expected_ip",
        "flow_steering_clear_existing",
        "irq_numa_node",
        "irq_pci",
        "pin_irq",
        "preserve_multiqueue",
        "xps_workload_cpus",
    }


async def test_unknown_bulk_target_key_rejects_whole_batch() -> None:
    ssh = MockSSHExecutor()
    target = {"host": "10.0.0.1", "interface": "eno1", "rmem_max": 4096}
    result = await make_handlers(ssh)["tune_hosts"](
        targets=[target, {**target, "interface": "eno2", "rmem_mx": 8192}]
    )
    assert result.is_error and "rmem_mx" in result.content[0].text
    assert not ssh.calls


@pytest.fixture
def tuning_ticket(monkeypatch) -> None:
    from agents import server_utils
    from agents.provisioning import server
    from tests.fake_rhel import FakeKernelStore

    host = "10.0.0.1"
    fields = {
        "assigned_hardware_ips": {"targets": [host]},
        "host_bindings": {"h1": {"host": host}},
    }
    FakeKernelStore.reset(
        {"id": "PERF-TEST", "status": "awaiting_provision", "custom_fields": fields}
    )
    monkeypatch.setenv("TICKET_ID", "PERF-TEST")
    monkeypatch.setattr(server_utils, "AuditedAsyncHTTPClient", FakeKernelStore)
    monkeypatch.setattr(server, "AuditedAsyncHTTPClient", FakeKernelStore)


@pytest.fixture
def qdisc_ticket(tuning_ticket) -> tuple:
    from tests.fake_rhel import FakeKernelStore

    hook = "qdisc clsact ffff: parent ffff:fff1"
    ssh = MockSSHExecutor(
        results={
            "sysctl -n net.core.default_qdisc": SSHResult(stdout="fq"),
            "tc qdisc show": SSHResult(stdout=TC_MQ_FQ + hook),
            "set -- /sys/class/net/": SSHResult(stdout="2"),
        }
    )
    pair = {"host": "10.0.0.1", "interface": "eno1"}
    return make_handlers(ssh), ssh, pair, FakeKernelStore.custom_fields()


@pytest.mark.parametrize(
    ("snapshot", "action"),
    [
        (TC_MQ_FQ + "qdisc clsact ffff: parent ffff:fff1", "ok"),
        (TC_MQ_FQ + "qdisc clsact ffff: parent ffff:fff2", "hold"),
        ("qdisc fq 8001: root\nqdisc clsact ffff: parent ffff:fff1", "hold"),
        ("unreadable", "hold"),
    ],
)
async def test_applied_qdisc_topology_reboot_gate(
    qdisc_ticket, snapshot: str, action: str
) -> None:
    from agents.provisioning.host_state import contract_field, gate_for_ticket

    handlers, ssh, pair, cf = qdisc_ticket
    host = pair["host"]
    result = await handlers["tune_hosts"](targets=[{**pair, "qdisc": "fq"}])
    assert result["results"][host]["status"] == "ok", result
    elements = cf[contract_field(host)]["interfaces"]["eno1"]["elements"]
    boot = "22222222-2222-2222-2222-222222222222"
    cf["kernel_transitions"] = {"1": {"hosts": {host: {"post_boot_id": boot}}}}
    ssh._results["/proc/sys/kernel/random/boot_id"] = SSHResult(stdout=boot)
    ssh._results["tc qdisc show"] = SSHResult(stdout=snapshot)
    await handlers["verify_host_tuning"](**pair, expected=elements)
    assert gate_for_ticket(cf, 1)[host]["action"] == action
    if action == "ok":
        checked = await handlers["verify_host_tuning"](**pair, expected={"qdisc": "fq"})
        assert checked["all_ok"]
        assert gate_for_ticket(cf, 1)[host]["action"] == "hold"


async def test_deliberate_flatten_drops_mq_root_only_after_verification(
    qdisc_ticket,
) -> None:
    from agents.provisioning.host_state import contract_field
    from tests.fake_rhel import FakeKernelStore

    handlers, ssh, pair, cf = qdisc_ticket
    host, iface = pair["host"], pair["interface"]
    first = await handlers["tune_hosts"](targets=[{**pair, "qdisc": "fq"}])
    assert first["results"][host]["status"] == "ok", first
    key = contract_field(host)
    assert "mq_root" in cf[key]["interfaces"][iface]["elements"]

    hook = "qdisc clsact ffff: parent ffff:fff1"
    ssh._results["tc qdisc show"] = SSHResult(stdout="qdisc fq 8001: root\n" + hook)
    FakeKernelStore.patches.clear()
    result = await handlers["tune_hosts"](
        targets=[{**pair, "qdisc": "fq", "preserve_multiqueue": False}]
    )
    tuned = result["results"][host]
    assert tuned["status"] == "ok", tuned
    verify = next(step["verify"] for step in tuned["steps"] if "verify" in step)
    assert verify["all_ok"] and verify["checks"]["qdisc"]["ok"]
    elements = cf[key]["interfaces"][iface]["elements"]
    assert "mq_root" not in elements

    # The durable pre-apply declaration keeps the applied mq identity until the
    # verified non-mq readback is recorded; only that rewrite retires it.
    contracts = [
        (field, body["fields"][field])
        for body in FakeKernelStore.patches
        for field in body.get("fields", {})
        if field.startswith("tuning_contract:")
    ]
    declared = [
        entry["interfaces"][iface]["elements"]
        for _, entry in contracts
        if entry.get("reason") == "apply requested host tuning"
    ]
    rewritten = [
        entry["interfaces"][iface]["elements"]
        for _, entry in contracts
        if entry.get("reason") == "record applied qdisc topology"
    ]
    assert declared and all("mq_root" in written for written in declared)
    assert rewritten and all("mq_root" not in written for written in rewritten)


async def test_failed_flatten_keeps_retained_mq_root(qdisc_ticket) -> None:
    from agents.provisioning.host_state import contract_field
    from tests.fake_rhel import FakeKernelStore

    handlers, ssh, pair, cf = qdisc_ticket
    host, iface = pair["host"], pair["interface"]
    first = await handlers["tune_hosts"](targets=[{**pair, "qdisc": "fq"}])
    assert first["results"][host]["status"] == "ok", first
    key = contract_field(host)

    ssh._results["tc qdisc replace dev eno1 root"] = SSHResult(
        stdout="RTNETLINK answers: Operation not supported", exit_code=1
    )
    FakeKernelStore.patches.clear()
    result = await handlers["tune_hosts"](
        targets=[{**pair, "qdisc": "fq", "preserve_multiqueue": False}]
    )
    tuned = result["results"][host]
    assert tuned["status"] == "error", tuned
    assert any("tc qdisc replace eno1 root" in e for e in tuned["errors"]), tuned
    assert "mq_root" in cf[key]["interfaces"][iface]["elements"]
    assert not any(
        entry.get("reason") == "record applied qdisc topology"
        for body in FakeKernelStore.patches
        for entry in body.get("fields", {}).values()
        if isinstance(entry, dict)
    )


async def test_flatten_one_interface_preserves_other_mq_contract(
    qdisc_ticket,
) -> None:
    from agents.provisioning.host_state import contract_field

    handlers, ssh, pair, cf = qdisc_ticket
    host = pair["host"]
    first = await handlers["tune_hosts"](
        targets=[{**pair, "qdisc": "fq"}, {**pair, "interface": "eno2", "qdisc": "fq"}]
    )
    assert first["results"][host]["status"] == "ok", first
    key = contract_field(host)
    assert "mq_root" in cf[key]["interfaces"]["eno2"]["elements"]

    hook = "qdisc clsact ffff: parent ffff:fff1"
    ssh._results["tc qdisc show"] = SSHResult(stdout="qdisc fq 8001: root\n" + hook)
    result = await handlers["tune_hosts"](
        targets=[{**pair, "qdisc": "fq", "preserve_multiqueue": False}],
        replace_contract=False,
    )
    tuned = result["results"][host]
    assert tuned["status"] == "ok", tuned
    interfaces = cf[key]["interfaces"]
    assert "mq_root" not in interfaces["eno1"]["elements"]
    assert "mq_root" in interfaces["eno2"]["elements"]


@pytest.mark.parametrize("failed_write", [False, True])
async def test_flatten_after_provisioning_keeps_durable_mq_contract(
    qdisc_ticket, monkeypatch, failed_write: bool
) -> None:
    from agents.provisioning.host_state import contract_field
    from tests.fake_rhel import FakeKernelStore

    handlers, ssh, pair, cf = qdisc_ticket
    host, iface = pair["host"], pair["interface"]
    first = await handlers["tune_hosts"](targets=[{**pair, "qdisc": "fq"}])
    assert first["results"][host]["status"] == "ok", first
    key = contract_field(host)

    # Outside provisioning _record_tuning_verification records no evidence and
    # rewrites no contract, so the pre-apply declaration is the only durable
    # write and must never launder an mq loss. A benchmark claim keeps the
    # ticket active for the tool's host-reference guard.
    FakeKernelStore.ticket["status"] = "executing_benchmark"
    FakeKernelStore.custom_fields()["claim"] = {
        "claim_id": "claim-test",
        "session_id": "session-test",
        "epoch": 1,
        "owner": "benchmark",
        "status": "executing_benchmark",
        "expires": "2999-01-01T00:00:00+00:00",
    }
    FakeKernelStore.lease = {
        "session_id": "session-test",
        "epoch": 1,
        "expires_at": "2999-01-01T00:00:00+00:00",
        "instance_name": "test",
        "host": "localhost",
        "pid": 1,
    }
    monkeypatch.setenv("AGENTIC_PERF_ORCHESTRATOR_SESSION_ID", "session-test")
    monkeypatch.setenv("AGENTIC_PERF_ORCHESTRATOR_EPOCH", "1")
    monkeypatch.setenv("AGENTIC_PERF_CLAIM_ID", "claim-test")
    if failed_write:
        ssh._results["tc qdisc replace dev eno1 root"] = SSHResult(
            stdout="RTNETLINK answers: Operation not supported", exit_code=1
        )
        failed = await handlers["tune_hosts"](
            targets=[{**pair, "qdisc": "fq", "preserve_multiqueue": False}]
        )
        assert failed["results"][host]["status"] == "error", failed
        assert "mq_root" in cf[key]["interfaces"][iface]["elements"]
        return

    hook = "qdisc clsact ffff: parent ffff:fff1"
    ssh._results["tc qdisc show"] = SSHResult(stdout="qdisc fq 8001: root\n" + hook)
    applied = await handlers["tune_hosts"](
        targets=[{**pair, "qdisc": "fq", "preserve_multiqueue": False}]
    )
    # Outside provisioning the tool reports the missing evidence as a tool
    # error while live verification itself passed.
    payload = json.loads(
        applied.content[0].text if hasattr(applied, "content") else applied
    )
    tuned = payload["results"][host]
    assert tuned["status"] == "ok", tuned
    verify = next(step["verify"] for step in tuned["steps"] if "verify" in step)
    assert verify["all_ok"] and not verify["evidence_recorded"]
    assert "mq_root" in cf[key]["interfaces"][iface]["elements"]


async def test_default_preserve_reapply_fails_on_mq_drift(qdisc_ticket) -> None:
    from agents.provisioning.host_state import contract_field, gate_for_ticket

    handlers, ssh, pair, cf = qdisc_ticket
    host, iface = pair["host"], pair["interface"]
    first = await handlers["tune_hosts"](targets=[{**pair, "qdisc": "fq"}])
    assert first["results"][host]["status"] == "ok", first
    key = contract_field(host)

    # Post-reboot drift: the live root is no longer mq.
    boot = "22222222-2222-2222-2222-222222222222"
    cf["kernel_transitions"] = {"1": {"hosts": {host: {"post_boot_id": boot}}}}
    ssh._results["/proc/sys/kernel/random/boot_id"] = SSHResult(stdout=boot)
    ssh._results["tc qdisc show"] = SSHResult(
        stdout="qdisc fq 8001: root\nqdisc clsact ffff: parent ffff:fff1"
    )
    ssh.calls.clear()
    retry = await handlers["tune_hosts"](targets=[{**pair, "qdisc": "fq"}])
    tuned = retry["results"][host]
    assert tuned["status"] == "error", tuned
    assert any("expected mq root" in e for e in tuned["errors"]), tuned
    assert not any(call["command"].startswith("tc qdisc replace") for call in ssh.calls)
    assert "mq_root" in cf[key]["interfaces"][iface]["elements"]
    assert gate_for_ticket(cf, 1)[host]["action"] == "hold"


async def test_default_preserve_non_mq_readback_keeps_mq_contract(
    qdisc_ticket, monkeypatch
) -> None:
    from agents.provisioning import server
    from agents.provisioning.host_state import contract_field
    from tests.fake_rhel import FakeKernelStore

    handlers, ssh, pair, cf = qdisc_ticket
    host, iface = pair["host"], pair["interface"]
    first = await handlers["tune_hosts"](targets=[{**pair, "qdisc": "fq"}])
    assert first["results"][host]["status"] == "ok", first
    key = contract_field(host)

    # Simulate an apply that reports success while the live root is no longer
    # mq: the default-preserve expectation must not accept the replacement.
    hook = "qdisc clsact ffff: parent ffff:fff1"
    flattened = "qdisc fq 8001: root\n" + hook
    original_run = ssh.run
    shows = {"count": 0}

    async def run(h, command, timeout=300, mutating=None, **kwargs):
        if "tc qdisc show" in command:
            shows["count"] += 1
            if shows["count"] > 1:
                ssh._results["tc qdisc show"] = SSHResult(stdout=flattened)
        return await original_run(h, command, timeout=timeout, mutating=mutating)

    async def applied(*args, **kwargs):
        parsed = server.parse_tc_qdisc(flattened, strict=True)
        return {
            "host": host,
            "status": "ok",
            "sysctls": {},
            "tc_qdisc": {
                **server._qdisc_result(parsed),
                "interface": iface,
                "ok": True,
            },
            "errors": [],
        }

    monkeypatch.setattr(ssh, "run", run)
    monkeypatch.setattr(server, "_tune_tcp_one", applied)
    FakeKernelStore.patches.clear()
    result = await handlers["tune_hosts"](targets=[{**pair, "qdisc": "fq"}])
    tuned = result["results"][host]
    assert tuned["status"] == "error", tuned
    verify = next(step["verify"] for step in tuned["steps"] if "verify" in step)
    assert not verify["checks"]["qdisc"]["ok"]
    assert "expected mq root" in verify["checks"]["qdisc"]["error"]
    assert "mq_root" in cf[key]["interfaces"][iface]["elements"]
    assert not any(
        entry.get("reason") == "record applied qdisc topology"
        for body in FakeKernelStore.patches
        for entry in body.get("fields", {}).values()
        if isinstance(entry, dict)
    )


async def test_firewall_failure_preserves_applied_qdisc_topology_for_reboot_gate(
    qdisc_ticket: tuple,
) -> None:
    from agents.provisioning.host_state import (
        contract_field,
        evidence_field,
        gate_for_ticket,
    )

    handlers, ssh, pair, cf = qdisc_ticket
    host, iface = pair["host"], pair["interface"]
    ssh._results["iptables -F"] = SSHResult(stdout="flush failed", exit_code=1)
    result = await handlers["tune_hosts"](
        targets=[{**pair, "qdisc": "fq", "disable_firewall": True}]
    )
    tuned = result["results"][host]
    assert tuned["status"] == "error"
    assert "iptables flush rules: flush failed" in tuned["errors"]
    verified = tuned["steps"][-1]["verify"]
    assert verified["checks"]["qdisc"]["ok"] and verified["evidence_recorded"]
    assert not verified["all_ok"] and verified["pending_verification"]
    assert cf[evidence_field(host, iface)]["records"][-1]["failed"] == ["apply_failed"]

    elements = cf[contract_field(host)]["interfaces"][iface]["elements"]
    assert {"qdisc", "hooks", "hook_records", "mq_root"} == elements.keys()
    assert cf[evidence_field(host, iface)]["records"][-1]["element_values"] == elements

    boot = "22222222-2222-2222-2222-222222222222"
    cf["kernel_transitions"] = {"1": {"hosts": {host: {"post_boot_id": boot}}}}
    ssh._results["/proc/sys/kernel/random/boot_id"] = SSHResult(stdout=boot)
    ssh._results["tc qdisc show"] = SSHResult(
        stdout=TC_MQ_FQ + "qdisc clsact ffff: parent ffff:fff2"
    )
    checked = await handlers["verify_host_tuning"](**pair, expected=elements)
    assert checked["evidence_recorded"] and not checked["checks"]["qdisc"]["ok"]
    assert gate_for_ticket(cf, 1)[host]["action"] == "hold"


async def test_flow_steering_failure_preserves_verified_qdisc_topology_for_reboot_gate(
    qdisc_ticket: tuple,
) -> None:
    from agents.provisioning.host_state import (
        contract_field,
        evidence_field,
        gate_for_ticket,
    )
    from tests.test_ethtool_flow_rules import _tcp4_table

    handlers, ssh, pair, cf = qdisc_ticket
    host, iface = pair["host"], pair["interface"]
    ssh._results["ethtool -N"] = SSHResult(stdout="rule insertion failed", exit_code=1)
    ssh._results["ethtool -u"] = SSHResult(stdout="Total 0 rules")
    rules = [{"flow_type": "tcp4", "queue": 3, "dst_port": 443}]
    result = await handlers["tune_hosts"](
        targets=[{**pair, "qdisc": "fq", "flow_steering_rules": rules}]
    )
    tuned = result["results"][host]
    assert tuned["status"] == "error"
    assert any("rule insertion failed" in err for err in tuned["errors"])
    verify = tuned["steps"][-1]["verify"]
    assert verify["checks"]["qdisc"]["ok"] and not verify["all_ok"]
    rec = cf[evidence_field(host, iface)]["records"][-1]
    assert not rec["ok"] and rec["failed"] == ["flow_steering_rules"]
    elements = cf[contract_field(host)]["interfaces"][iface]["elements"]
    assert {"hooks", "hook_records", "mq_root"} <= elements.keys()

    boot = "22222222-2222-2222-2222-222222222222"
    cf["kernel_transitions"] = {"1": {"hosts": {host: {"post_boot_id": boot}}}}
    ssh._results["/proc/sys/kernel/random/boot_id"] = SSHResult(stdout=boot)
    ssh._results["ethtool -u"] = SSHResult(stdout=_tcp4_table())
    ssh._results["tc qdisc show"] = SSHResult(
        stdout=TC_MQ_FQ + "qdisc clsact ffff: parent ffff:fff2"
    )
    checked = await handlers["verify_host_tuning"](**pair, expected=elements)
    assert checked["checks"]["flow_steering_rules"]["ok"]
    assert not checked["checks"]["qdisc"]["ok"] and not checked["all_ok"]
    assert (
        checked["evidence_recorded"]
        and gate_for_ticket(cf, 1)[host]["action"] == "hold"
    )


async def test_qdisc_topology_apply_conflict(qdisc_ticket, monkeypatch) -> None:
    from agents.provisioning.host_state import contract_field, evidence_field
    from tests.fake_rhel import FakeKernelStore

    handlers, _, pair, cf = qdisc_ticket
    host = pair["host"]
    patch = FakeKernelStore.patch

    async def race(client, url: str, **kwargs):
        body = kwargs["json"]
        if body.get("append_evidence") and body["fields"]:
            await handlers["declare_tuning_contract"](
                host=host, interfaces={"eno1": {"mtu": 9000}}, reason="new target"
            )
        return await patch(client, url, **kwargs)

    monkeypatch.setattr(FakeKernelStore, "patch", race)
    result = await handlers["tune_hosts"](targets=[{**pair, "qdisc": "fq"}])
    assert result.is_error
    payload = json.loads(result.content[0].text)
    assert payload["results"][host]["status"] == "error"
    assert payload["evidence_recorded"] is False
    assert cf[contract_field(host)]["interfaces"]["eno1"]["elements"] == {"mtu": 9000}
    assert evidence_field(host, "eno1") not in cf


async def test_qdisc_topology_evidence_and_legacy_declaration(qdisc_ticket) -> None:
    from agents.provisioning.host_state import (
        contract_field,
        contract_hash,
        evidence_field,
        gate_for_ticket,
    )
    from agents.provisioning.server import _patch_tuning_fields

    handlers, ssh, pair, cf = qdisc_ticket
    host = pair["host"]
    boot = ssh._results["/proc/sys/kernel/random/boot_id"].stdout
    cf["kernel_transitions"] = {"1": {"hosts": {host: {"post_boot_id": boot}}}}
    legacy = {"qdisc": "fq"}
    await handlers["declare_tuning_contract"](
        host=host, interfaces={"eno1": legacy}, reason="legacy qdisc only"
    )
    await handlers["verify_host_tuning"](**pair, expected=legacy)
    assert gate_for_ticket(cf, 1)[host]["action"] == "ok"
    key = contract_field(host)
    assert cf[key]["interfaces"]["eno1"]["elements"] == legacy
    result = await handlers["tune_hosts"](targets=[{**pair, **legacy}])
    assert result["results"][host]["status"] == "ok", result
    expected = {
        **legacy,
        "hooks": ["clsact"],
        "hook_records": [["clsact", "ffff:", "ffff:fff1"]],
        "mq_root": {"root_handle": "8001:", "leaf_count": 2, "hooks": ["clsact"]},
    }
    assert cf[key]["interfaces"]["eno1"]["elements"] == expected
    assert cf[key]["revision"] == cf[key]["previous"]["revision"] + 1
    evidence = evidence_field(host, "eno1")
    old, applied = cf[evidence]["records"]
    assert applied["element_values"] == expected
    assert applied["verified_elements"] == sorted(expected)
    assert applied["contract_hash"] == contract_hash(expected) != old["contract_hash"]
    await _patch_tuning_fields("PERF-TEST", {}, append_evidence={evidence: applied})
    assert cf[evidence]["records"] == [old, applied]

    # An unsuccessful re-apply must not narrow the durable target to qdisc alone.
    ssh._results["tc qdisc show"] = SSHResult(stdout="cannot read qdisc", exit_code=1)
    result = await handlers["tune_hosts"](targets=[{**pair, **legacy}])
    assert result["results"][host]["status"] == "error"
    assert cf[key]["interfaces"]["eno1"]["elements"] == expected


@pytest.mark.parametrize(
    ("key", "wanted", "command", "good", "bad"),
    [
        ("rmem_max", "4096", "sysctl -n net.core.rmem_max", "4096", "8192"),
        ("wmem_max", 8192, "sysctl -n net.core.wmem_max", "8192", "4096"),
        ("irqbalance_mode", "disable", "is-active irqbalance", "inactive", "active"),
        ("irqbalance_mode", "enable", "is-active irqbalance", "active", "inactive"),
        (
            "flow_steering_rules",
            [{"flow_type": "tcp4", "queue": 3, "dst_port": "0x1bb"}],
            "ethtool -u",
            "flow",
            "wrong queue",
        ),
    ],
)
async def test_bulk_tuning_contract_requires_post_reboot_readback(
    monkeypatch,
    tuning_ticket,
    key: str,
    wanted: object,
    command: str,
    good: str,
    bad: str,
) -> None:
    from agents.provisioning.host_state import (
        canonical_value,
        contract_field,
        evidence_field,
        gate_for_ticket,
    )
    from tests.fake_rhel import FakeKernelStore
    from tests.test_ethtool_flow_rules import _tcp4_table

    if key == "flow_steering_rules":
        good = _tcp4_table()
        bad = _tcp4_table(action="Action: Direct to queue 4")
    host = "10.0.0.1"
    FakeKernelStore.custom_fields()["parsed_specs"] = {key: "auto"}
    ssh = MockSSHExecutor(results={command: SSHResult(stdout=good)})
    if key in ("rmem_max", "wmem_max"):
        ssh._results[command.replace("_max", "_default")] = SSHResult(stdout=good)
    if key == "irqbalance_mode":
        ssh._results[command] = SSHResult(
            stdout=bad, exit_code=3 if bad == "inactive" else 0
        )
        operation = (
            "systemctl mask irqbalance && systemctl stop irqbalance"
            if wanted == "disable"
            else "systemctl unmask irqbalance && systemctl enable --now irqbalance"
        )
        run = ssh.run

        enabled_at_boot = bad == "active"

        async def apply_service(host: str, command_line: str, **kwargs) -> SSHResult:
            nonlocal enabled_at_boot
            if "systemctl mask irqbalance" in command_line:
                enabled_at_boot = False
            if "systemctl enable --now irqbalance" in command_line:
                enabled_at_boot = True
            if "systemctl is-enabled" in command_line:
                return SSHResult(stdout="enabled" if enabled_at_boot else "disabled")
            if operation in command_line:
                ssh._results[command] = SSHResult(
                    stdout=good, exit_code=3 if good == "inactive" else 0
                )
            return await run(host, command_line, **kwargs)

        monkeypatch.setattr(ssh, "run", apply_service)
    handlers = make_handlers(ssh)
    pair = {"host": host, "interface": "eno1"}
    result = await handlers["tune_hosts"](targets=[{**pair, key: wanted}])
    assert result["results"][host]["status"] == "ok", result
    if key == "irqbalance_mode":
        assert any(operation in call["command"] for call in ssh.calls)
    if key in ("rmem_max", "wmem_max"):
        assert any(
            f"sysctl -w net.core.{key}=" in call["command"] for call in ssh.calls
        )
    cf = FakeKernelStore.custom_fields()
    elements = cf[contract_field(host)]["interfaces"]["eno1"]["elements"]
    assert elements == {key: canonical_value(key, wanted)}
    boot = "22222222-2222-2222-2222-222222222222"
    cf["kernel_transitions"] = {"1": {"hosts": {host: {"post_boot_id": boot}}}}
    ssh._results["/proc/sys/kernel/random/boot_id"] = SSHResult(stdout=boot)
    assert gate_for_ticket(cf, 1)[host]["action"] == "hold"
    if key == "irqbalance_mode":
        ssh._results[command] = SSHResult(
            stdout="active" if enabled_at_boot else "inactive",
            exit_code=0 if enabled_at_boot else 3,
        )
        checked = await handlers["verify_host_tuning"](**pair, expected=elements)
        assert checked["all_ok"] and gate_for_ticket(cf, 1)[host]["action"] == "ok"
    for readback, action in [
        (SSHResult(stdout=good, exit_code=3 if good == "inactive" else 0), "ok"),
        (SSHResult(stdout=bad), "hold"),
        (SSHResult(stdout="", exit_code=1), "hold"),
    ]:
        ssh._results[command] = readback
        checked = await handlers["verify_host_tuning"](**pair, expected=elements)
        assert checked["all_ok"] == (action == "ok"), checked
        evidence = cf[evidence_field(host, "eno1")]["records"][-1]
        assert evidence["boot_id"] == boot
        covered = {} if key == "irqbalance_mode" and action == "hold" else elements
        if key == "irqbalance_mode" and action == "ok":
            covered = {
                **covered,
                "irqbalance_enabled_state": "enabled"
                if enabled_at_boot
                else "disabled",
            }
        assert evidence["verified_elements"] == sorted(covered)
        assert evidence["element_values"] == covered
        assert gate_for_ticket(cf, 1)[host]["action"] == action


@pytest.mark.parametrize(
    ("key", "first", "other"),
    [
        ("irqbalance_mode", "disable", "enable"),
        ("rmem_max", 4096, 8192),
    ],
)
async def test_conflicting_bulk_or_merged_targets_precede_ssh(
    tuning_ticket, key, first, other
):
    from agents.provisioning.host_state import contract_field, gate_for_ticket
    from tests.fake_rhel import FakeKernelStore

    host = "10.0.0.1"
    ssh = MockSSHExecutor(
        results={
            "sysctl -n net.core.rmem_max": SSHResult(stdout="4096"),
            "sysctl -n net.core.rmem_default": SSHResult(stdout="4096"),
            "is-enabled irqbalance": SSHResult(stdout="masked", exit_code=1),
            "is-active irqbalance": SSHResult(stdout="inactive", exit_code=3),
        }
    )
    tune = make_handlers(ssh)["tune_hosts"]
    eno1 = {"host": host, "interface": "eno1", key: first}
    eno2 = {**eno1, "interface": "eno2", key: other}
    rejected = await tune(targets=[eno1, eno2])
    assert rejected.is_error and key in rejected.content[0].text
    assert not ssh.calls

    consistent = await tune(targets=[eno1, {**eno2, key: first}])
    assert consistent["results"][host]["interfaces"] == {"eno1": "ok", "eno2": "ok"}
    fields = FakeKernelStore.custom_fields()
    fields["kernel_transitions"] = {
        "1": {"hosts": {host: {"post_boot_id": "11111111-1111-1111-1111-111111111111"}}}
    }
    assert gate_for_ticket(fields, 1)[host]["action"] == "ok"
    ssh.calls.clear()
    for replace in (False, True):
        rejected = await tune(targets=[eno2], replace_contract=replace)
        assert rejected.is_error and "host-global" in rejected.content[0].text
        assert not ssh.calls
    fields[contract_field(host)]["interfaces"]["eno2"]["elements"][key] = other
    decision = gate_for_ticket(fields, 1)[host]
    assert decision["action"] == "hold" and "host-global" in decision["reason"]


@pytest.mark.parametrize(
    "settings",
    [
        {"irqbalance_mode": "ban_irq"},
        {"irqbalance_mode": "ban_cpu"},
        {"irqbalance_mode": "enable", "irq_cpus": [0]},
    ],
)
async def test_invalid_irq_mode_contract_rejected_at_declaration_and_gate(
    tuning_ticket, settings
):
    from agents.provisioning.host_state import contract_field, gate_for_ticket
    from tests.fake_rhel import FakeKernelStore

    host = "10.0.0.1"
    ssh = MockSSHExecutor()
    result = await make_handlers(ssh)["declare_tuning_contract"](
        host=host, interfaces={"eno1": settings}, reason="pin contract"
    )
    assert result.is_error and "irq_cpus" in result.content[0].text
    assert not ssh.calls
    fields = FakeKernelStore.custom_fields()
    fields["kernel_transitions"] = {
        "1": {"hosts": {host: {"post_boot_id": "11111111-1111-1111-1111-111111111111"}}}
    }
    fields[contract_field(host)] = {
        "host": host,
        "version": 2,
        "complete": True,
        "interfaces": {"eno1": {"elements": settings}},
    }
    decision = gate_for_ticket(fields, 1)[host]
    assert decision["action"] == "hold" and "irq_cpus" in decision["reason"]


@pytest.mark.parametrize(
    "indicator",
    [
        {"irq_numa_node": 0},
        {"pin_irq": True},
        {"irq_cpus": [0]},
        {"irq_name_pattern": "mlx5"},
    ],
)
async def test_enable_rejects_pin_before_cpu_discovery(indicator):
    ssh = MockSSHExecutor()
    handlers = make_handlers(ssh)
    pair = {"host": "10.0.0.1", "interface": "eno1", "irqbalance_mode": "enable"}
    rejected = await handlers["tune_hosts"](targets=[{**pair, **indicator}])
    assert rejected.is_error and "pin" in rejected.content[0].text
    result = await handlers["pin_irq"](**pair, cpus=[0])
    assert result["status"] == "error" and "pin" in result["errors"][0]
    assert not ssh.calls


@pytest.mark.parametrize("mode", ["ban_irq", "ban_cpu"])
async def test_standalone_irq_ban_requires_pin(mode: str) -> None:
    ssh = MockSSHExecutor(
        results={"is-active irqbalance": SSHResult(stdout="inactive", exit_code=3)}
    )
    handlers = make_handlers(ssh)
    pair = {"host": "10.0.0.1", "interface": "eno1"}
    result = await handlers["tune_hosts"](targets=[{**pair, "irqbalance_mode": mode}])
    assert result.is_error and "pin_irq=true" in result.content[0].text
    assert not ssh.calls
    checked = await handlers["verify_host_tuning"](
        **pair, expected={"irqbalance_mode": mode}
    )
    assert checked["all_ok"] is (mode == "ban_irq")


@pytest.mark.parametrize("actual", ["fq", "pfifo"])
async def test_review_phase_verifies_without_writing(
    tuning_ticket, actual: str
) -> None:
    from tests.fake_rhel import FakeKernelStore

    FakeKernelStore.ticket["status"] = "awaiting_review"
    ssh = MockSSHExecutor(
        results={"tc qdisc show": SSHResult(stdout=f"qdisc {actual} 0: root")}
    )
    result = await make_handlers(ssh)["verify_host_tuning"](
        host="10.0.0.1", interface="eno1", expected={"qdisc": "fq"}
    )
    assert result["all_ok"] is (actual == "fq")
    assert result["evidence_recorded"] is False
    assert any("awaiting_review" in w for w in result["warnings"])
    assert not FakeKernelStore.patches


@pytest.mark.parametrize("clear_existing", [True, False])
async def test_bulk_flow_table_contract(
    monkeypatch, tuning_ticket, clear_existing: bool
) -> None:
    from agents.provisioning.host_state import canonical_value, contract_field
    from tests.fake_rhel import FakeKernelStore
    from tests.test_ethtool_flow_rules import _tcp4_table

    host = "10.0.0.1"
    key = "flow_steering_rules"
    old = _tcp4_table()
    new = _tcp4_table(action="Action: Direct to queue 4").replace(
        "Filter: 5", "Filter: 6"
    )
    combined = old.replace("Total 1", "Total 2") + new.split("Total 1 rules")[1]
    rules = (
        [] if clear_existing else [{"flow_type": "tcp4", "queue": 4, "dst_port": 443}]
    )
    ssh = MockSSHExecutor(results={"ethtool -u": SSHResult(stdout=old)})
    run = ssh.run

    async def apply_rules(host: str, command: str, **kwargs) -> SSHResult:
        if "ethtool -N eno1 delete 5" in command:
            ssh._results["ethtool -u"] = SSHResult(stdout="Total 0 rules")
        if "ethtool -N eno1 flow-type tcp4" in command:
            ssh._results["ethtool -u"] = SSHResult(stdout=combined)
        return await run(host, command, **kwargs)

    monkeypatch.setattr(ssh, "run", apply_rules)
    handlers = make_handlers(ssh)
    target = {
        "host": host,
        "interface": "eno1",
        key: rules,
        "flow_steering_clear_existing": clear_existing,
    }
    result = await handlers["tune_hosts"](targets=[target])
    assert result["results"][host]["status"] == "ok", result
    elements = FakeKernelStore.custom_fields()[contract_field(host)]["interfaces"][
        "eno1"
    ]["elements"]
    assert elements == {
        key: canonical_value(key, rules if clear_existing else {"includes": rules})
    }
    assert result["results"][host]["steps"][-1]["verify"]["element_values"] == elements
    assert any("delete 5" in call["command"] for call in ssh.calls) == clear_existing
    if clear_existing:
        for table in ("", old):
            ssh._results["ethtool -u"] = SSHResult(stdout=table)
            checked = await handlers["verify_host_tuning"](
                host=host, interface="eno1", expected=elements
            )
            assert not checked["all_ok"]
        invalid = await handlers["tune_hosts"](
            targets=[{**target, "flow_steering_clear_existing": False}]
        )
        assert invalid.is_error and "nonempty" in invalid.content[0].text


@pytest.mark.parametrize(
    ("mode", "query", "response", "field", "expected"),
    [
        ("ban_irq", "base64", "43", "banned_irqs", [43]),
        (
            "ban_cpu",
            "base64",
            "SLEEP 10 IRQ 42 LOAD 0 DIFF 0 CLASS 2 BANNED 00000008",
            "banned_cpus",
            [3],
        ),
        (
            "ban_cpu",
            "base64",
            "SLEEP 10",
            "banned_cpus",
            None,
        ),
        ("ban_irq", "base64", "IRQBALANCE_INACTIVE", "banned_irqs", None),
    ],
)
async def test_active_irqbalance_requires_ban_proof(
    mode, query, response, field, expected
):
    ssh = MockSSHExecutor(
        results={
            "msi_irqs": SSHResult(stdout="42"),
            "smp_affinity_list": SSHResult(stdout="2"),
            "is-active irqbalance": SSHResult(stdout="active"),
            "cat /sys/devices/system/cpu/possible": SSHResult(stdout="0-63"),
            "cat /etc/sysconfig/irqbalance": SSHResult(
                stdout="IRQBALANCE_BANNED_CPULIST=2"
            ),
            query: SSHResult(stdout=response),
        }
    )
    result = await make_handlers(ssh)["verify_host_tuning"](
        host="10.0.0.1",
        interface="eno1",
        expected={"irq_cpus": [2], "irqbalance_mode": mode},
    )
    assert result["checks"]["irq"]["ok"]
    check = result["checks"]["irqbalance"]
    assert not result["all_ok"] and not check["ban_proven"] and check["error"]
    assert check.get(field) == expected
    assert "irqbalance_mode" not in result["element_values"]


@pytest.mark.parametrize(
    ("mask", "encoded"),
    [
        (0, "00000000"),
        (8, "00000008"),
        (1 << 40, "00000100,00000000"),
        ((1 << 64) | 8, "00000001,00000000,00000008"),
    ],
)
def test_irqbalance_bitmap_round_trip(mask, encoded):
    assert _format_cpu_bitmap(mask) == encoded
    assert _parse_cpu_bitmap(encoded) == mask
    assert _banned_cpu_mask(f'IRQBALANCE_BANNED_CPUS="{encoded}"') == mask
    assert _banned_cpu_mask(f"IRQBALANCE_BANNED_CPUS={mask:x}") == mask


@pytest.mark.parametrize(
    ("setup", "mask"),
    [
        ("SLEEP 10 BANNED 00000008", 1 << 3),
        (
            "SLEEP 10 IRQ 42  LOAD 0 DIFF 0 CLASS 2   BANNED   "
            + "00000100"
            + ",00000000" * 6,
            1 << 200,
        ),
        ("SLEEP 10 BANNED 00000000,0000000A,00000000  \t\n", (1 << 35) | (1 << 33)),
    ],
)
def test_irqbalance_setup_bitmap(setup: str, mask: int) -> None:
    assert _effective_cpu_mask(setup) == mask


@pytest.mark.parametrize("value", ["", " ", "\t"])
def test_empty_cpu_settings_always_send_null(value: str) -> None:
    assert _cpu_settings_message(value) == b"settings cpus NULL"


@pytest.mark.parametrize("token", ["0x8", "300000000"])
def test_bitmap_parse_accepts_single_hex_token(token: str) -> None:
    assert _parse_cpu_bitmap(token) == int(token, 16)


@pytest.mark.parametrize("value", ["1,", "0xNO", "1,000000000", '"'])
def test_invalid_config_mask(value):
    with pytest.raises(ValueError):
        _banned_cpu_mask(f"IRQBALANCE_BANNED_CPUS={value}")


@pytest.mark.parametrize(
    ("setup", "ok"),
    [
        ("SLEEP 10 IRQ 42 LOAD 0 DIFF 0 CLASS 2 BANNED 00000100,00000004", True),
        ("sleep 10  bAnNeD\t 10000000004  ", True),
        ("sleep 10\n  bAnNeD\t 10000000004  ", False),
        ("BANNED 00000100,00000000", False),
        ("BANNED unknown", False),
        ("SLEEP 10", False),
        ("BANNED", False),
    ],
)
async def test_ban_cpu_effective_mask_with_persisted_contract(setup, ok):
    ssh = MockSSHExecutor(
        results={
            "msi_irqs": SSHResult(stdout="42"),
            "smp_affinity_list": SSHResult(stdout="2"),
            "is-active irqbalance": SSHResult(stdout="active"),
            "cat /sys/devices/system/cpu/possible": SSHResult(stdout="0-63"),
            "cat /etc/sysconfig/irqbalance": SSHResult(
                stdout="IRQBALANCE_BANNED_CPULIST=2"
            ),
            "base64": SSHResult(stdout=setup),
        }
    )
    result = await make_handlers(ssh)["verify_host_tuning"](
        host="10.0.0.1",
        interface="eno1",
        expected={"irq_cpus": [2], "irqbalance_mode": "ban_cpu"},
    )
    proof = result["checks"]["irqbalance"]
    assert result["all_ok"] is proof["ok"] is proof["ban_proven"] is ok
    assert proof["config_cpus"] == [2]
    if ok:
        assert proof["banned_cpus"] == [2, 40]
        assert any(
            "differ from effective CPUs" in warning for warning in result["warnings"]
        )
    else:
        assert proof["error"]


@pytest.mark.parametrize(
    "command", [_irqbalance_cpu_command([40]), _irqbalance_socket_command([42])]
)
def test_irqbalance_mutations_use_host_lock(command):
    assert "command -v flock" in command
    assert "install -d -m 700 /run/agentic-perf || exit 1" in command
    assert 'flock -E 75 -w 360 /run/agentic-perf/irqbalance.lock "$@"' in command
    assert "without a lock' >&2" in command


@pytest.fixture
def local_irqbalance(tmp_path, monkeypatch):
    import os
    import shlex
    import shutil
    import subprocess
    import sys

    from agents.provisioning import server

    # Run the actual encoded commands. Redirect only host paths and process discovery.
    config = tmp_path / "irqbalance"
    lock_dir = tmp_path / "agentic-perf"
    (tmp_path / "install").symlink_to(shutil.which("install"))
    (tmp_path / "flock").symlink_to(shutil.which("flock"))
    systemctl = tmp_path / "systemctl"
    systemctl.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$CTL_LOG"\n')
    systemctl.chmod(0o755)
    (tmp_path / "python3").symlink_to(sys.executable)
    (tmp_path / "sed").symlink_to(shutil.which("sed"))
    pgrep = tmp_path / "pgrep"
    pgrep.write_text('#!/bin/sh\n[ -n "$PIDS" ] || exit 1\nprintf "%s\\n" "$PIDS"')
    pgrep.chmod(0o755)
    possible = tmp_path / "possible"
    possible.write_text("0-63")
    monkeypatch.setattr(server, "_IRQBALANCE_SNAPSHOT", str(lock_dir / "pending-irqs"))
    original = server._irqbalance_command

    def redirect(script, *, lock):
        return original(
            script.replace('"/etc/sysconfig/irqbalance"', repr(str(config))).replace(
                '"/sys/devices/system/cpu/possible"', repr(str(possible))
            ),
            lock=lock,
        )

    monkeypatch.setattr(server, "_irqbalance_command", redirect)

    def run(command, pids=""):
        return subprocess.run(
            command.replace("/run/agentic-perf", shlex.quote(str(lock_dir))),
            shell=True,
            capture_output=True,
            text=True,
            timeout=15,
            env={
                **os.environ,
                "PIDS": pids,
                "PATH": str(tmp_path),
                "CTL_LOG": str(tmp_path / "ctl.log"),
            },
        )

    return config, run


def test_irqbalance_lock_timeout_reports_contention(local_irqbalance) -> None:
    config, run = local_irqbalance
    flock = config.parent / "flock"
    flock.unlink()
    flock.write_text("#!/bin/sh\nexit 75\n")
    flock.chmod(0o755)
    result = run(_irqbalance_cpu_command([3]))
    assert result.returncode == 75
    assert "Timed out waiting 360s for the irqbalance lock" in result.stderr
    assert not config.exists()


async def test_pending_irq_restore_blocks_inactive_cpu_ban_proof() -> None:
    from agents.provisioning import server

    ssh = MockSSHExecutor(
        results={
            "is-active irqbalance": SSHResult(stdout="inactive", exit_code=3),
            "cat /etc/sysconfig/irqbalance": SSHResult(
                stdout="IRQBALANCE_BANNED_CPULIST=2"
            ),
            f"test ! -e {server._IRQBALANCE_SNAPSHOT}": SSHResult(exit_code=1),
        }
    )
    proof = await make_handlers(ssh)["verify_host_tuning"](
        host="10.0.0.1",
        interface="eno1",
        expected={"irq_cpus": [2], "irqbalance_mode": "ban_cpu"},
    )
    assert not proof["checks"]["irqbalance"]["ok"]
    assert "retry the ban_cpu apply" in proof["checks"]["irqbalance"]["error"]
    assert "irqbalance_mode" not in proof["element_values"]


def test_remote_cpu_migration_inactive_without_flock(local_irqbalance, monkeypatch):
    from agents.provisioning import server

    config, run = local_irqbalance
    config.write_text(
        'OTHER=yes\nIRQBALANCE_BANNED_CPUS=0x8\nIRQBALANCE_BANNED_CPULIST="2,41-47"\n'
    )
    (config.parent / "flock").unlink()
    result = run(_irqbalance_cpu_command([40]))
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["status"] == "not_running"
    assert "without a lock" in result.stderr
    assert config.read_text() == 'OTHER=yes\nIRQBALANCE_BANNED_CPULIST="2-3,40-47"\n'
    # The inactive daemon starts with the persisted list on reset.
    monkeypatch.setattr(
        server,
        "_IRQBALANCE_RPC",
        server._IRQBALANCE_RPC
        + f"""
def daemon_socket():
    log = Path({str(config.parent / "ctl.log")!r})
    return "new" if log.exists() and "restart irqbalance" in log.read_text() else None
def rpc(sock, msg):
    if msg == b"setup":
        cpus = _config_cpus(path.read_text())
        return f"SLEEP 10 BANNED {{sum(1 << cpu for cpu in cpus):x}}"
""",
    )
    assert run(_irqbalance_cpu_command([3, 40], clear=True)).returncode == 0
    assert config.read_text() == 'OTHER=yes\nIRQBALANCE_BANNED_CPULIST="2,41-47"\n'
    config.write_text("IRQBALANCE_BANNED_CPUS=\nIRQBALANCE_BANNED_CPULIST=\n")
    assert run(_irqbalance_cpu_command([3])).returncode == 0
    assert config.read_text() == 'IRQBALANCE_BANNED_CPULIST="3"\n'
    config.write_text("IRQBALANCE_BANNED_CPULIST=broken")
    assert run(_irqbalance_cpu_command([3])).returncode != 0
    assert config.read_text() == "IRQBALANCE_BANNED_CPULIST=broken"


@pytest.mark.parametrize(
    "command", [_irqbalance_cpu_command, _irqbalance_socket_command]
)
def test_ambiguous_daemon_pid_fails_before_mutation(local_irqbalance, command):
    config, run = local_irqbalance
    result = run(command([42]), pids="123\n124")
    assert (
        result.returncode != 0 and "exactly one irqbalance daemon PID" in result.stderr
    )
    assert not config.exists()


def test_concurrent_ban_cpu_preserves_live_and_persistent_bans(
    local_irqbalance, monkeypatch
):
    import socketserver
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from agents.provisioning import server
    from agents.provisioning.host_state import parse_cpu_range

    config, run = local_irqbalance
    config.write_text("IRQBALANCE_BANNED_CPUS=00000008\nIRQBALANCE_BANNED_CPULIST=2")
    # Bind a short relative path within this test's isolated directory.
    monkeypatch.chdir(config.parent)
    address = "irqbalance.sock"
    monkeypatch.setattr(
        server,
        "_IRQBALANCE_RPC",
        server._IRQBALANCE_RPC.replace(
            '"/run/irqbalance/irqbalance" + pids[0] + ".sock"', repr(address)
        ),
    )
    effective = {8}
    commands = []
    pending = None

    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            nonlocal pending
            msg = self.request.recv(500).decode()
            if msg == "setup":
                self.request.sendall(b"SLEEP 10 ")
                mask = sum(1 << cpu for cpu in effective)
                self.request.sendall(f"BANNED {_format_cpu_bitmap(mask)}".encode())
                # settings schedules a rescan. The first readback is still stale.
                if pending is not None:
                    effective.clear()
                    effective.update(pending)
                    pending = None
            else:
                commands.append(msg)
                value = msg.removeprefix("settings cpus ")
                pending = set() if value == "NULL" else set(parse_cpu_range(value))

    with socketserver.UnixStreamServer(address, Handler) as daemon:
        thread = threading.Thread(target=daemon.serve_forever)
        thread.start()
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(
                    pool.map(
                        lambda cpu: run(_irqbalance_cpu_command([cpu]), "123"), [40, 41]
                    )
                )
            for result in results:
                assert result.returncode == 0, result.stderr
                assert json.loads(result.stdout)["status"] == "banned"
                assert json.loads(result.stdout)["mechanism"] == "runtime_override"
            assert commands[-1] == "settings cpus 2-3,8,40-41"
            assert (
                config.read_text()
                == f'IRQBALANCE_BANNED_CPULIST="{commands[-1].split()[2]}"\n'
            )
            assert effective == {2, 3, 8, 40, 41}
            for cpus, expected in [([40, 41], "2-3,8"), ([2, 3, 8], "NULL")]:
                result = run(_irqbalance_cpu_command(cpus, clear=True), "123")
                assert result.returncode == 0, result.stderr
                assert json.loads(result.stdout)["mechanism"] == "config_restart"
                assert commands[-1] == f"settings cpus {expected}"
                assert config.read_text() == (
                    ""
                    if expected == "NULL"
                    else f'IRQBALANCE_BANNED_CPULIST="{expected}"\n'
                )
            result = run(_irqbalance_cpu_command([]), "123")
            assert result.returncode == 0, result.stderr
            assert commands[-1] == "settings cpus NULL"
            assert all(
                command.split()[:2] == ["settings", "cpus"]
                and len(command.split()) == 3
                for command in commands
            )
        finally:
            daemon.shutdown()
            thread.join()


@pytest.mark.parametrize(
    "enabled", ["enabled", "enabled-runtime", "disabled", "masked"]
)
async def test_active_service_enable_requires_unit_enablement(enabled):
    ssh = MockSSHExecutor(
        results={
            "is-active irqbalance": SSHResult(stdout="active"),
            "is-enabled irqbalance": SSHResult(stdout=enabled),
        }
    )
    result = await make_handlers(ssh)["verify_host_tuning"](
        host="10.0.0.1", interface="eno1", expected={"irqbalance_mode": "enable"}
    )
    assert result["all_ok"] == (enabled in ("enabled", "enabled-runtime"))


@pytest.mark.parametrize("mode", ["ban_irq", "ban_cpu"])
async def test_bulk_interfaces_preserve_shared_bans(mode, tuning_ticket):
    import asyncio

    from agents.provisioning.host_state import contract_field, evidence_field
    from tests.fake_rhel import FakeKernelStore

    host = "10.0.0.1"
    bans = set()
    mask = 0
    ssh = MockSSHExecutor(
        results={
            "is-active irqbalance": SSHResult(stdout="active"),
            "cat /sys/devices/system/cpu/possible": SSHResult(stdout="0-63"),
        }
    )
    fallback = ssh.run

    async def shared(host, command, **kwargs):
        nonlocal mask
        if "msi_irqs" in command:
            return SSHResult(stdout="42" if "eno1" in command else "43")
        if "smp_affinity_list" in command:
            cpu = "2" if "/42/" in command else "3"
            return SSHResult(
                stdout=_affinity_readback(cpu)
                if JSON_IRQ_AFFINITY_READBACK in command
                else cpu
            )
        for irq in (42, 43):
            if command == _irqbalance_socket_command([irq]):
                updated = bans | {irq}
                await asyncio.sleep(0)
                bans.clear()
                bans.update(updated)
                return SSHResult(stdout=" ".join(map(str, sorted(bans))))
        if command == _irqbalance_socket_command():
            return SSHResult(stdout=" ".join(map(str, sorted(bans))))
        if command == _irqbalance_socket_command(setup=True):
            return SSHResult(stdout=f"SLEEP 10 BANNED {mask:08x}")
        if command == "cat /etc/sysconfig/irqbalance":
            cpus = ",".join(str(cpu) for cpu in range(4) if mask & (1 << cpu))
            return SSHResult(stdout=f'IRQBALANCE_BANNED_CPULIST="{cpus}"')
        for cpu in (2, 3):
            if command == _irqbalance_cpu_command([cpu]):
                mask |= 1 << cpu
                return SSHResult(
                    stdout=json.dumps(
                        {"status": "banned", "banned_cpus_mask": f"{mask:08x}"}
                    )
                )
        return await fallback(host, command, **kwargs)

    ssh.run = shared
    targets = [
        {
            "host": host,
            "interface": f"eno{i}",
            "irq_cpus": [cpu],
            **({"irqbalance_mode": mode} if mode == "ban_cpu" else {}),
        }
        for i, cpu in ((1, 2), (2, 3))
    ]
    result = await make_handlers(ssh)["tune_hosts"](targets=targets)
    actual = result["results"][host]
    assert actual["status"] == "ok", actual
    if mode == "ban_cpu":
        assert mask == 12
    else:
        assert bans == {42, 43}
    assert list(actual["interfaces"]) == ["eno1", "eno2"]
    verified = [s["verify"] for s in actual["steps"] if "verify" in s]
    assert len(verified) == 2 and all(
        v["checks"]["irqbalance"]["ban_proven"] for v in verified
    )
    cf = FakeKernelStore.custom_fields()
    for nic in actual["interfaces"]:
        assert (
            cf[contract_field(host)]["interfaces"][nic]["elements"]["irqbalance_mode"]
            == mode
        )
        evidence = cf[evidence_field(host, nic)]["records"][-1]
        assert evidence["ok"]
        field = "banned_cpus" if mode == "ban_cpu" else "banned_irqs"
        assert (
            evidence["element_values"][field]
            and evidence["element_values"]["irqbalance_state"] == "active"
        )


async def test_pin_failure_preserves_verified_qdisc_topology_for_reboot_gate(
    qdisc_ticket: tuple,
) -> None:
    from agents.provisioning.host_state import (
        contract_field,
        evidence_field,
        gate_for_ticket,
    )

    handlers, ssh, pair, cf = qdisc_ticket
    host, iface = pair["host"], pair["interface"]
    ssh._results.update(
        {
            "msi_irqs": SSHResult(stdout="42"),
            "is-active irqbalance": SSHResult(stdout="inactive", exit_code=3),
            "base64": SSHResult(stdout="socket failed", exit_code=1),
            JSON_IRQ_AFFINITY_READBACK: SSHResult(stdout=_affinity_readback("2")),
            "smp_affinity_list": SSHResult(stdout="2"),
        }
    )
    result = await handlers["tune_hosts"](
        targets=[{**pair, "qdisc": "fq", "irq_cpus": [2]}]
    )
    tuned = result["results"][host]
    assert tuned["status"] == "error"
    verify = tuned["steps"][-1]["verify"]
    assert verify["checks"]["irq"]["ok"] and verify["checks"]["irqbalance"]["ok"]
    assert verify["checks"]["qdisc"]["ok"] and verify["evidence_recorded"]
    assert not verify["all_ok"] and not verify["checks"]["pin_irq"]["ok"]
    rec = cf[evidence_field(host, iface)]["records"][-1]
    assert not rec["ok"] and rec["failed"] == ["pin_irq"]
    elements = cf[contract_field(host)]["interfaces"][iface]["elements"]
    assert {"hooks", "hook_records", "mq_root"} <= elements.keys()

    boot = "22222222-2222-2222-2222-222222222222"
    cf["kernel_transitions"] = {"1": {"hosts": {host: {"post_boot_id": boot}}}}
    ssh._results["/proc/sys/kernel/random/boot_id"] = SSHResult(stdout=boot)
    ssh._results["tc qdisc show"] = SSHResult(
        stdout=TC_MQ_FQ + "qdisc clsact ffff: parent ffff:fff2"
    )
    checked = await handlers["verify_host_tuning"](**pair, expected=elements)
    assert checked["evidence_recorded"] and not checked["checks"]["qdisc"]["ok"]
    assert gate_for_ticket(cf, 1)[host]["action"] == "hold"


@pytest.mark.parametrize(
    "enabled,ok",
    [
        ("enabled", False),
        ("disabled", True),
        ("masked", True),
        ("masked-runtime", False),
    ],
)
async def test_stopped_unit_boot_policy(enabled: str, ok: bool) -> None:
    ssh = MockSSHExecutor(
        results={
            "is-active irqbalance": SSHResult(stdout="inactive", exit_code=3),
            "is-enabled irqbalance": SSHResult(
                stdout=enabled, exit_code=int(enabled != "enabled")
            ),
        }
    )
    result = await make_handlers(ssh)["verify_host_tuning"](
        host="10.0.0.1", interface="eno1", expected={"irqbalance_mode": "disable"}
    )
    assert result["all_ok"] is ok


@pytest.mark.parametrize(
    "active,config,mask,ok",
    [
        (True, "full", 12, True),
        (True, "full", 4, False),
        (True, "partial", 12, False),
        (True, "missing", 12, False),
        (False, "full", 0, True),
        (False, "partial", 0, False),
        (False, "missing", 0, False),
    ],
)
async def test_numa_cpu_ban_covers_full_name_scoped_contract(
    tuning_ticket, active: bool, config: str, mask: int, ok: bool
) -> None:
    from agents.provisioning.host_state import gate_for_ticket
    from tests.fake_rhel import FakeKernelStore

    host = "10.0.0.1"
    ssh = MockSSHExecutor(
        results={
            "node0/cpulist": SSHResult(stdout="2-3"),
            "readlink -f": SSHResult(stdout="0001:3f:00.0"),
            "awk -v pat=": SSHResult(stdout=IRQ_NAME_LINES),
            JSON_IRQ_AFFINITY_READBACK: SSHResult(stdout=_affinity_readback("2")),
            "smp_affinity_list": SSHResult(stdout="2"),
            "is-active irqbalance": SSHResult(
                stdout="active" if active else "inactive", exit_code=0 if active else 3
            ),
            _irqbalance_cpu_command([2, 3]): SSHResult(stdout='{"status":"banned"}'),
            _irqbalance_socket_command(setup=True): SSHResult(
                stdout=f"SLEEP 10 BANNED {mask:x}"
            ),
            "cat /sys/devices/system/cpu/possible": SSHResult(stdout="0-63"),
            "cat /etc/sysconfig/irqbalance": SSHResult(
                stdout="IRQBALANCE_BANNED_CPULIST="
                + ("2-3,5" if config == "full" else "2,5"),
                exit_code=int(config == "missing"),
            ),
        }
    )
    result = await make_handlers(ssh)["tune_hosts"](
        targets=[
            {
                "host": host,
                "interface": "eno1",
                "irq_numa_node": 0,
                "irq_name_pattern": "mlx5_comp0@",
                "irqbalance_mode": "ban_cpu",
            }
        ]
    )
    steps = result["results"][host]["steps"]
    pin = next(s["pin_irq"] for s in steps if "pin_irq" in s)
    assert pin["status"] == "ok" and pin["applied_cpus"] == [2]
    assert _irqbalance_cpu_command([2, 3]) in [call["command"] for call in ssh.calls]
    verify = steps[-1]["verify"]
    assert verify["checks"]["irq"]["ok"]
    assert verify["all_ok"] is ok
    if not ok:
        assert verify["checks"]["irqbalance"]["error"]
    cf = FakeKernelStore.custom_fields()
    cf["kernel_transitions"] = {
        "1": {"hosts": {host: {"post_boot_id": verify["boot_id"]}}}
    }
    assert gate_for_ticket(cf, 1)[host]["action"] == ("ok" if ok else "hold")


def test_missing_daemon_socket_names_ui_support(local_irqbalance) -> None:
    _, run = local_irqbalance
    result = run(_irqbalance_cpu_command([3]), "99999999")
    assert result.returncode and "is missing; check HAVE_IRQBALANCEUI" in result.stderr


@pytest.mark.parametrize("verify", [True, False])
@pytest.mark.parametrize("mask", ["1,00000000,00000000", "20"])
def test_remote_banned_mask_exceeding_possible_cpus(
    local_irqbalance, monkeypatch, verify: bool, mask: str
) -> None:
    from agents.provisioning import server

    config, run = local_irqbalance
    (config.parent / "possible").write_text("0-3,8-11")
    monkeypatch.setattr(
        server,
        "_IRQBALANCE_RPC",
        f'def daemon_socket(): return "socket"\ndef rpc(*args): return "SLEEP 30 BANNED {mask}"\n',
    )
    command = (
        _irqbalance_socket_command(setup=True)
        if verify
        else _irqbalance_cpu_command([3])
    )
    result = run(command)
    assert result.returncode and "outside host possible CPU set" in result.stderr
    assert not config.exists()


@pytest.mark.parametrize("interval,budget", [(5, 24), (30, 65), (200, 180)])
def test_rescan_timeout_preserves_config(
    local_irqbalance, monkeypatch, interval: int, budget: int
) -> None:
    from agents.provisioning import server

    config, run = local_irqbalance
    monkeypatch.setattr(
        server,
        "_IRQBALANCE_RPC",
        f"""
import time
elapsed = 0
real_sleep = time.sleep
def advance(seconds):
    global elapsed
    elapsed += seconds
time.monotonic = lambda: elapsed
time.sleep = advance
def daemon_socket(): return "socket"
def rpc(sock, message):
    if message.startswith(b"settings"):
        assert message == b"settings cpus 2-3"
        assert Path({str(config)!r}).read_text().strip() == 'IRQBALANCE_BANNED_CPULIST="2-3"'
    print("read at", elapsed)
    return "SLEEP {interval} BANNED 0"
""",
    )
    result = run(_irqbalance_cpu_command([2, 3]))
    assert result.returncode and f"after {budget} seconds" in result.stderr
    assert result.stdout.splitlines()[-1] == f"read at {budget}"
    assert config.read_text().strip() == 'IRQBALANCE_BANNED_CPULIST="2-3"'


@pytest.mark.parametrize(
    "selector",
    [{"pin_irq": True}, {"irq_numa_node": 0}, {"irq_name_pattern": "mlx5_comp0@"}],
)
async def test_auto_cpu_ban_covers_four_cpu_node_with_one_irq(
    selector: dict, tuning_ticket
) -> None:
    from agents.provisioning.host_state import contract_field
    from tests.fake_rhel import FakeKernelStore

    host = "10.0.0.1"
    cpus = [0, 1, 2, 3]
    ssh = MockSSHExecutor(
        results={
            "node0/cpulist": SSHResult(stdout="0-3"),
            "/numa_node": SSHResult(stdout="0"),
            "msi_irqs": SSHResult(stdout="1473"),
            "readlink -f": SSHResult(stdout="0001:3f:00.0"),
            "awk -v pat=": SSHResult(stdout=IRQ_NAME_LINES.splitlines()[0]),
            JSON_IRQ_AFFINITY_READBACK: SSHResult(stdout=_affinity_readback("0")),
            "smp_affinity_list": SSHResult(stdout="0"),
            "is-active irqbalance": SSHResult(stdout="active"),
            _irqbalance_cpu_command(cpus): SSHResult(
                stdout='{"status":"banned","banned_cpus_mask":"0000000f"}'
            ),
            _irqbalance_socket_command(setup=True): SSHResult(
                stdout="SLEEP 10 BANNED f"
            ),
            "cat /sys/devices/system/cpu/possible": SSHResult(stdout="0-63"),
            "cat /etc/sysconfig/irqbalance": SSHResult(
                stdout="IRQBALANCE_BANNED_CPULIST=0-3"
            ),
        }
    )
    result = await make_handlers(ssh)["tune_hosts"](
        targets=[
            {
                "host": host,
                "interface": "eno1",
                "irqbalance_mode": "ban_cpu",
                **selector,
            }
        ]
    )
    actual = result["results"][host]
    assert actual["status"] == "ok", actual
    assert _irqbalance_cpu_command(cpus) in [call["command"] for call in ssh.calls]
    pin = next(step["pin_irq"] for step in actual["steps"] if "pin_irq" in step)
    assert pin["irq_numbers"] == [1473] and pin["applied_cpus"] == [0]
    contract = FakeKernelStore.custom_fields()[contract_field(host)]
    assert contract["interfaces"]["eno1"]["elements"]["irq_cpus"] == cpus
    proof = actual["steps"][-1]["verify"]["checks"]["irqbalance"]
    assert proof["ban_proven"] and proof["banned_cpus"] == proof["config_cpus"] == cpus


@pytest.mark.parametrize(
    "clear,failure", [(False, ""), (True, ""), (True, "stale"), (False, "restart")]
)
def test_fragmented_cpu_bans_restart_and_verify(
    local_irqbalance, monkeypatch, clear: bool, failure: str
) -> None:
    from agents.provisioning import server

    config, run = local_irqbalance
    possible = 2048 if clear else 4096
    (config.parent / "possible").write_text(f"0-{possible - 1}")
    fragmented = set(range(0, possible, 2))
    before = fragmented | {401} if clear else {402}
    desired = fragmented if clear else fragmented | before
    initial_list = ",".join(map(str, sorted(before)))
    config.write_text(
        f'IRQBALANCE_BANNED_CPULIST="{initial_list}"\nIRQBALANCE_ARGS=old\n'
    )
    assert len(_cpu_settings_message(",".join(map(str, sorted(desired))))) > 500
    monkeypatch.setattr(
        server,
        "_IRQBALANCE_RPC",
        f"""
import subprocess, time
elapsed = 0
real_sleep = time.sleep
def advance(seconds):
    global elapsed
    elapsed += seconds
time.monotonic = lambda: elapsed
time.sleep = advance
irq_restored = False
def daemon_socket():
    log = Path({str(config.parent / "ctl.log")!r})
    return "new" if log.exists() and "restart irqbalance" in log.read_text() else "old"
def rpc(sock, msg):
    global irq_restored
    assert sock == daemon_socket()
    if sock == "old":
        assert msg == b"setup"
        return "IRQ 99\\nSLEEP 10 IRQ 42 BANNED {sum(1 << c for c in before):x}"
    assert _config_cpus(path.read_text()) == {desired!r}
    if msg == b"settings ban irqs 42":
        irq_restored = True
        return ""
    assert msg == b"setup"
    irqs = "IRQ 42 " if irq_restored else ""
    return f"SLEEP 10 {{irqs}}BANNED {sum(1 << c for c in (before if failure == "stale" else desired)):x}"
""",
    )
    if failure == "restart":
        systemctl = config.parent / "systemctl"
        systemctl.write_text(systemctl.read_text() + "exit 1\n")
    result = run(
        _irqbalance_cpu_command([401] if clear else sorted(fragmented), clear=clear)
    )
    assert (config.parent / "ctl.log").read_text().splitlines() == (
        ["unmask irqbalance", "restart irqbalance"] if clear else ["restart irqbalance"]
    )
    if failure == "restart":
        assert result.returncode != 0 and "restart" in result.stderr
        assert server._config_cpus(config.read_text()) == desired
    elif failure == "stale":
        assert json.loads(
            (config.parent / "agentic-perf/pending-irqs").read_text()
        ) == ["42"]
        assert "IRQ ban restoration pending" in result.stderr
        assert (
            result.returncode != 0
            and "expected bans" in result.stderr
            and "removals [401]" in result.stderr
        )
    else:
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["mechanism"] == "config_restart"


@pytest.mark.parametrize("failure", ["", "missing_socket", "lost_bans", "extra_ban"])
def test_replacement_setup_preserves_irq_bans(
    local_irqbalance, monkeypatch, failure: str
) -> None:
    import re

    from agents.provisioning import server

    config, run = local_irqbalance
    root = config.parent
    (root / "possible").write_text("0-2047")
    (root / "pid").write_text("123")
    (root / "sock123").touch()
    (root / "pgrep").write_text(
        f'#!/bin/sh\nread -r pid < "{root}/pid"\n[ -n "$pid" ] || exit 1\necho "$pid"\n'
    )
    systemctl = root / "systemctl"
    systemctl.write_text(systemctl.read_text() + f'echo 456 > "{root}/pid"\n')
    cpus = list(range(0, 2048, 2))
    expected_irqs = {"42", "73"}
    # Use real PID/socket discovery, a virtual clock, and independent setup
    # records for the two daemon lifetimes. Only a settings RPC can restore IRQs.
    monkeypatch.setattr(
        server,
        "_IRQBALANCE_RPC",
        server._IRQBALANCE_RPC.replace(
            '"/run/irqbalance/irqbalance"', repr(str(root / "sock"))
        ).replace(' + ".sock"', "")
        + f"""
import time
from pathlib import Path
root = Path({str(root)!r})
elapsed = 0
real_sleep = time.sleep
def advance(seconds):
    global elapsed
    elapsed += seconds
    if seconds != 0.5:
        return
    with (root / "readiness-sleeps").open("a") as log:
        print(seconds, file=log)
    if (root / "readiness-sleeps").read_text().count("0.5") >= 2 and not (root / "missing_socket").exists():
        (root / "sock456").touch()
time.monotonic = lambda: elapsed
time.sleep = advance
def rpc(sock, msg):
    if sock.endswith("123"):
        assert msg == b"setup"
        return "SLEEP 10 IRQ 42 IRQ 73 BANNED 0"
    assert sock.endswith("456")
    record = root / "replacement-setup"
    if msg.startswith(b"settings ban irqs "):
        irqs = [] if (root / "lost_bans").exists() else msg.decode().split()[3:]
        if (root / "extra_ban").exists():
            irqs.append("99")
        record.write_text("SLEEP 10 " + " ".join("IRQ " + irq for irq in irqs) + " BANNED {sum(1 << c for c in cpus):x}")
        return ""
    assert msg == b"setup"
    if not record.exists():
        record.write_text("SLEEP 10 BANNED {sum(1 << c for c in cpus):x}")
    return record.read_text()
""",
    )
    if failure:
        (root / failure).touch()
    command = _irqbalance_cpu_command(cpus)
    result = run(command)
    snapshot = root / "agentic-perf/pending-irqs"
    assert (root / "readiness-sleeps").read_text().splitlines()[:2] == ["0.5", "0.5"]
    if failure:
        assert result.returncode and not result.stdout
        reason = (
            "socket unavailable after 15 seconds"
            if failure == "missing_socket"
            else "did not restore IRQ bans"
        )
        assert reason in result.stderr
        assert snapshot.stat().st_mode & 0o777 == 0o600
        assert set(json.loads(snapshot.read_text())) == expected_irqs
        (root / failure).unlink()
        if failure != "extra_ban":
            (root / "pid").write_text("")
        result = run(command)
    assert result.returncode == 0, result.stderr
    reported = json.loads(result.stdout)
    assert reported["mechanism"] == "config_restart" and reported["status"] == "banned"
    assert reported["recovered_irq_snapshot"] == bool(failure)
    assert (root / "ctl.log").read_text().splitlines() == ["restart irqbalance"] * (
        1 + bool(failure)
    )
    assert (
        set(re.findall(r"IRQ (\d+)", (root / "replacement-setup").read_text()))
        == expected_irqs
    )
    assert not snapshot.exists()


@pytest.mark.parametrize("restart_ok", [True, False])
def test_full_reset_releases_pending_snapshot_and_stale_config(
    local_irqbalance, monkeypatch, restart_ok: bool
) -> None:
    from agents.provisioning import server

    monkeypatch.setattr(
        server,
        "_IRQBALANCE_RPC",
        "import subprocess\ndef daemon_socket(): return 'new'\n",
    )
    config, run = local_irqbalance
    snapshot = config.parent / "agentic-perf/pending-irqs"
    snapshot.parent.mkdir(mode=0o700)
    snapshot.write_text("broken")
    config.write_text(
        "OTHER=yes\nIRQBALANCE_BANNED_INTERRUPTS=42\nIRQBALANCE_ARGS=old\n"
        "IRQBALANCE_BANNED_CPUS=10000000000000000\nIRQBALANCE_BANNED_CPULIST=64-70\n"
    )
    if not restart_ok:
        (config.parent / "systemctl").write_text('#!/bin/sh\n[ "$1" != restart ]\n')
    result = run(_irqbalance_cpu_command([], clear=True))
    assert (result.returncode == 0) == restart_ok, result.stderr
    assert config.read_text() == "OTHER=yes\n"
    assert snapshot.exists() != restart_ok
    assert (snapshot.parent / "irqbalance.lock").exists()


@pytest.mark.parametrize("action", ["pin", "read", "partial_reset"])
def test_pending_snapshot_guards_preserve_bans(local_irqbalance, action: str) -> None:
    config, run = local_irqbalance
    snapshot = config.parent / "agentic-perf/pending-irqs"
    snapshot.parent.mkdir(mode=0o700)
    snapshot.write_text('["42"]')
    config.write_text("IRQBALANCE_BANNED_CPULIST=2\n")
    command = {
        "pin": _irqbalance_socket_command([42]),
        "read": _irqbalance_socket_command(),
        "partial_reset": _irqbalance_cpu_command([2], clear=True),
    }[action]
    result = run(command)
    assert result.returncode and "IRQ ban restoration pending" in result.stderr
    assert "reset_irq_pinning without cpus" in result.stderr
    assert snapshot.read_text() == '["42"]'
    assert config.read_text() == "IRQBALANCE_BANNED_CPULIST=2\n"
    assert not (config.parent / "ctl.log").exists()


@pytest.mark.parametrize(
    "data", ["", "broken", '{"42": 1}', '"42"', "[42]", '["oops"]']
)
def test_corrupt_snapshot_names_recovery_without_mutation(
    local_irqbalance, data: str
) -> None:
    config, run = local_irqbalance
    snapshot = config.parent / "agentic-perf/pending-irqs"
    snapshot.parent.mkdir(mode=0o700)
    snapshot.write_text(data)
    result = run(_irqbalance_cpu_command([2]))
    assert result.returncode and str(snapshot) in result.stderr
    assert (
        "reset_irq_pinning without cpus" in result.stderr
        and "Traceback" not in result.stderr
    )
    assert snapshot.read_text() == data and not config.exists()
    assert not (config.parent / "ctl.log").exists()


@pytest.mark.parametrize("size", [500, 501])
def test_irq_ban_command_socket_limit(local_irqbalance, monkeypatch, size: int) -> None:
    import socketserver
    import threading

    from agents.provisioning import server

    config, run = local_irqbalance
    monkeypatch.chdir(config.parent)
    address = "irqbalance.sock"
    monkeypatch.setattr(
        server,
        "_IRQBALANCE_RPC",
        server._IRQBALANCE_RPC + f"\ndef daemon_socket(): return {address!r}\n",
    )
    irqs = list(range(1000, 1095))
    prefix = "settings ban irqs " + " ".join(map(str, irqs)) + " "
    irqs.append(int("9" * (size - len(prefix))))
    expected = ("settings ban irqs " + " ".join(map(str, sorted(irqs)))).encode()
    assert len(expected) == size
    received = []

    class Handler(socketserver.BaseRequestHandler):
        def handle(self) -> None:
            message = self.request.recv(500)
            received.append(message)
            if message == b"setup":
                self.request.sendall(b"SLEEP 10 BANNED 0")

    with socketserver.UnixStreamServer(address, Handler) as daemon:
        thread = threading.Thread(target=daemon.serve_forever)
        thread.start()
        try:
            result = run(_irqbalance_socket_command(irqs))
        finally:
            daemon.shutdown()
            thread.join()
    if size == 500:
        assert result.returncode == 0 and received == [b"setup", expected]
    else:
        assert result.returncode and "cannot pin requested IRQs" in result.stderr
        assert "Traceback" not in result.stderr
        assert "exceeds 500 bytes" in result.stderr
        assert received == [b"setup"]


@pytest.mark.parametrize("active", [True, False])
async def test_verify_requires_migrated_cpulist(local_irqbalance, active: bool) -> None:
    config, run = local_irqbalance
    config.write_text("IRQBALANCE_BANNED_CPUS=4")
    ssh = MockSSHExecutor(
        results={
            "msi_irqs": SSHResult(stdout="42"),
            "smp_affinity_list": SSHResult(stdout="2"),
            "is-active irqbalance": SSHResult(
                stdout="active" if active else "inactive", exit_code=0 if active else 3
            ),
            "cat /sys/devices/system/cpu/possible": SSHResult(stdout="0-3,8-11"),
            "base64": SSHResult(stdout="SLEEP 10 BANNED 4"),
        }
    )
    verify = make_handlers(ssh)["verify_host_tuning"]
    for migrated in (False, True):
        if migrated:
            result = run(_irqbalance_cpu_command([3]))
            assert result.returncode == 0, result.stderr
            assert config.read_text().strip() == 'IRQBALANCE_BANNED_CPULIST="2-3"'
        ssh._results["cat /etc/sysconfig/irqbalance"] = SSHResult(
            stdout=config.read_text()
        )
        proof = await verify(
            host="10.0.0.1",
            interface="eno1",
            expected={"irq_cpus": [2], "irqbalance_mode": "ban_cpu"},
        )
        assert proof["all_ok"] is migrated
        if migrated:
            assert proof["element_values"]["possible_cpus"] == "0-3,8-11"
            assert proof["element_values"]["config_cpus"] == [2, 3]


@pytest.mark.parametrize("clear", [False, True])
@pytest.mark.parametrize(
    "requested,config_line",
    [
        ([5], "IRQBALANCE_BANNED_CPULIST=2"),
        ([2], "IRQBALANCE_BANNED_CPULIST=2,5"),
        ([2], "IRQBALANCE_BANNED_CPUS=24"),
        ([64], "IRQBALANCE_BANNED_CPULIST=2"),
        ([2], "IRQBALANCE_BANNED_CPULIST=2,64"),
        ([2], "IRQBALANCE_BANNED_CPUS=10000000000000004"),
    ],
)
def test_invalid_inactive_ban_precedes_mutation(
    local_irqbalance, clear: bool, requested: list[int], config_line: str
) -> None:
    config, run = local_irqbalance
    (config.parent / "possible").write_text("0-3,8-11")
    initial = config_line + "\nIRQBALANCE_ARGS=old\n"
    config.write_text(initial)
    result = run(_irqbalance_cpu_command(requested, clear=clear))
    assert result.returncode and "outside host possible CPU set" in result.stderr
    assert config.read_text() == initial
    assert not (config.parent / "ctl.log").exists()


@pytest.mark.parametrize(
    "configured,mask",
    [("2,64", "4"), ("2", "10000000000000004"), ("2,5", "4"), ("2", "24")],
)
async def test_verify_rejects_excess_cpu_in_config_or_setup(
    configured: str, mask: str
) -> None:
    ssh = MockSSHExecutor(
        results={
            "msi_irqs": SSHResult(stdout="42"),
            "smp_affinity_list": SSHResult(stdout="2"),
            "is-active irqbalance": SSHResult(stdout="active"),
            "cat /sys/devices/system/cpu/possible": SSHResult(stdout="0-3,8-11"),
            "cat /etc/sysconfig/irqbalance": SSHResult(
                stdout="IRQBALANCE_BANNED_CPULIST=" + configured
            ),
            "base64": SSHResult(stdout="SLEEP 10 BANNED " + mask),
        }
    )
    proof = await make_handlers(ssh)["verify_host_tuning"](
        host="10.0.0.1",
        interface="eno1",
        expected={"irq_cpus": [2], "irqbalance_mode": "ban_cpu"},
    )
    assert (
        not proof["all_ok"]
        and "outside host possible CPU set" in proof["checks"]["irqbalance"]["error"]
    )
    assert "irqbalance_mode" not in proof["element_values"]


@pytest.mark.parametrize("mode,state", [("enable", "active"), ("disable", "inactive")])
async def test_irqbalance_unit_file_absent_fails_verification(
    mode: str, state: str
) -> None:
    ssh = MockSSHExecutor(
        results={
            "is-active irqbalance": SSHResult(
                stdout=state, exit_code=3 if state == "inactive" else 0
            ),
            "is-enabled irqbalance": SSHResult(
                stdout="Failed to get unit file state: No such file or directory",
                exit_code=1,
            ),
        }
    )
    proof = await make_handlers(ssh)["verify_host_tuning"](
        host="10.0.0.1", interface="eno1", expected={"irqbalance_mode": mode}
    )
    assert not proof["all_ok"]
    assert "irqbalance_mode" not in proof["element_values"]


@pytest.mark.parametrize("size,short_ids", [(500, 3), (501, 2)])
def test_cpu_ban_message_boundary(
    local_irqbalance, monkeypatch, size: int, short_ids: int
) -> None:
    from agents.provisioning import server

    config, run = local_irqbalance
    (config.parent / "possible").write_text("0-2047")
    cpus = list(range(100, 100 + 2 * short_ids, 2)) + list(
        range(1000, 1000 + 2 * (98 - short_ids), 2)
    )
    message = _cpu_settings_message(",".join(map(str, cpus)))
    assert len(message) == size
    monkeypatch.setattr(
        server,
        "_IRQBALANCE_RPC",
        f"""
import subprocess
updated = False
def daemon_socket():
    return "new" if Path({str(config.parent / "ctl.log")!r}).exists() else "old"
def rpc(sock, msg):
    global updated
    if msg != b"setup":
        assert {size} == 500 and sock == "old" and msg == {message!r}
        updated = True
    if updated or sock == "new":
        assert _config_cpus(path.read_text()) == set({cpus!r})
        return "SLEEP 10 BANNED {sum(1 << c for c in cpus):x}"
    return "SLEEP 10 BANNED 0"
""",
    )
    result = run(_irqbalance_cpu_command(cpus))
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["mechanism"] == (
        "runtime_override" if size == 500 else "config_restart"
    )
    assert (config.parent / "ctl.log").exists() == (size == 501)


def test_oversized_irq_restore_aborts_cpu_fallback_before_mutation(
    local_irqbalance, monkeypatch
) -> None:
    from agents.provisioning import server

    config, run = local_irqbalance
    (config.parent / "possible").write_text("0-2047")
    initial = "IRQBALANCE_BANNED_CPUS=4\n"
    config.write_text(initial)
    monkeypatch.setattr(
        server,
        "_IRQBALANCE_RPC",
        """
def daemon_socket(): return "old"
def rpc(sock, msg):
    assert msg == b"setup"
    return "SLEEP 10 " + " ".join(f"IRQ {irq}" for irq in range(1000, 1100)) + " BANNED 4"
""",
    )
    result = run(_irqbalance_cpu_command(list(range(0, 2048, 2))))
    assert result.returncode and "cannot restore IRQ bans" in result.stderr
    assert not (config.parent / "agentic-perf/pending-irqs").exists()
    assert "100 IRQs need 517 bytes" in result.stderr and "reset pins" in result.stderr
    assert config.read_text() == initial
    assert not (config.parent / "ctl.log").exists()


async def test_cpu_ban_preflight_failure_skips_affinity_writes() -> None:
    command = _irqbalance_cpu_command([64])
    ssh = MockSSHExecutor(
        results={
            command: SSHResult(exit_code=1, stderr="outside host possible CPU set")
        }
    )
    result = await make_handlers(ssh)["pin_irq"](
        host="10.0.0.1", irqs=[42], cpus=[64], irqbalance_mode="ban_cpu"
    )
    assert result["status"] == "error" and result["applied_cpus"] == []
    assert [call["command"] for call in ssh.calls] == [*CPU_TOPOLOGY_READS, command]


@pytest.mark.parametrize("mode", ["ban_irq", "ban_cpu", "disable"])
@pytest.mark.parametrize(
    "cpu, reason", [(999999, "not possible"), (5, "not possible"), (11, "not online")]
)
async def test_pin_rejects_unavailable_cpu_before_mutation(
    mode: str, cpu: int, reason: str
) -> None:
    from unittest.mock import AsyncMock

    ssh = MockSSHExecutor(
        results={
            CPU_TOPOLOGY_READS[0]: SSHResult(stdout="0-3,8-11"),
            CPU_TOPOLOGY_READS[1]: SSHResult(stdout="0-3,8-10"),
        }
    )
    ssh.run = AsyncMock(wraps=ssh.run)
    result = await make_handlers(ssh)["pin_irq"](
        host="10.0.0.1", irqs=[42, 43], cpus=[cpu], irqbalance_mode=mode
    )
    assert result["status"] == "error" and result["applied_cpus"] == []
    assert any(reason in error for error in result["errors"])
    assert [call["command"] for call in ssh.calls] == list(CPU_TOPOLOGY_READS)
    assert all(call.kwargs["mutating"] is False for call in ssh.run.await_args_list)


async def test_pin_rejects_offline_member_of_resolved_node() -> None:
    ssh = MockSSHExecutor(
        results={
            "node0/cpulist": SSHResult(stdout="2-3"),
            CPU_TOPOLOGY_READS[1]: SSHResult(stdout="0-2"),
        }
    )
    result = await make_handlers(ssh)["pin_irq"](
        host="10.0.0.1", irqs=[42], numa_node=0
    )
    assert result["status"] == "error" and result["errors"] == [
        "Target CPUs [3] are not online"
    ]
    assert [call["command"] for call in ssh.calls] == [
        "cat /sys/devices/system/node/node0/cpulist 2>&1",
        *CPU_TOPOLOGY_READS,
    ]


async def test_bulk_offline_cpu_rejected_before_any_interface_changes(
    tuning_ticket,
) -> None:
    ssh = MockSSHExecutor(results={CPU_TOPOLOGY_READS[1]: SSHResult(stdout="0-3")})
    result = await make_handlers(ssh)["tune_hosts"](
        targets=[
            {"host": "10.0.0.1", "interface": "eno1", "channels": 2},
            {"host": "10.0.0.1", "interface": "eno2", "irq_cpus": [40]},
        ]
    )
    assert (
        result.is_error and "Target CPUs [40] are not online" in result.content[0].text
    )
    assert [call["command"] for call in ssh.calls] == list(CPU_TOPOLOGY_READS)


@pytest.mark.parametrize("xps", [{"0": [2], "1": [5]}, [{"queue": 0, "cpus": [5]}]])
async def test_bulk_xps_rejects_impossible_cpu_before_any_mutation(
    tuning_ticket, xps
) -> None:
    from unittest.mock import AsyncMock

    ssh = MockSSHExecutor(results={CPU_TOPOLOGY_READS[0]: SSHResult(stdout="0-3,8-11")})
    ssh.run = AsyncMock(wraps=ssh.run)
    result = await make_handlers(ssh)["tune_hosts"](
        targets=[
            {"host": "10.0.0.1", "interface": "eno1", "channels": 2},
            {"host": "10.0.0.1", "interface": "eno2", "channels": 1, "xps": xps},
        ]
    )
    assert [call["command"] for call in ssh.calls] == [CPU_TOPOLOGY_READS[0]]
    assert ssh.run.await_args.kwargs["mutating"] is False
    assert result.is_error and "CPUs [5] are not possible" in result.content[0].text


async def test_inactive_irq_ban_records_runtime_proof_as_inapplicable() -> None:
    ssh = MockSSHExecutor(
        results={
            "is-active irqbalance": SSHResult(stdout="inactive", exit_code=3),
            "msi_irqs": SSHResult(stdout="42"),
            "smp_affinity_list": SSHResult(stdout="2"),
        }
    )
    proof = await make_handlers(ssh)["verify_host_tuning"](
        host="10.0.0.1",
        interface="eno1",
        expected={"irq_cpus": [2], "irqbalance_mode": "ban_irq"},
    )
    assert proof["all_ok"]
    assert proof["element_values"]["ban_proof"] == "not_applicable_inactive"
    assert "banned_irqs" not in proof["element_values"]


async def test_xps_sparse_possible_rejects_before_writes_and_at_readback() -> None:
    ssh = MockSSHExecutor(
        results={
            CPU_TOPOLOGY_READS[0]: SSHResult(stdout="0-3,8-11"),
            "queues/": SSHResult(stdout="tx-0"),
        }
    )
    handlers = make_handlers(ssh)
    result = await handlers["configure_xps"](
        host="10.0.0.1", interface="eno1", mapping=[{"queue": 0, "cpus": [5]}]
    )
    assert result["status"] == "error"
    assert not any(" > " in call["command"] for call in ssh.calls)
    ssh._results = {
        "for d in": SSHResult(stdout=_xps_readback({0: [5]})),
        **ssh._results,
    }
    result = await handlers["verify_host_tuning"](
        host="10.0.0.1", interface="eno1", expected={"xps": {"0": [5]}}
    )
    assert not result["all_ok"] and result["checks"]["xps"]["malformed_lines"] == 1
    assert result["element_values"]["possible_cpus"] == "0-3,8-11"


@pytest.mark.parametrize("mode", ["ban_irq", "disable"])
async def test_verify_irq_declared_cpu_in_possible_hole(mode: str) -> None:
    ssh = MockSSHExecutor(
        results={
            CPU_TOPOLOGY_READS[0]: SSHResult(stdout="0-3,8-11"),
            "is-active irqbalance": SSHResult(
                stdout="active" if mode == "ban_irq" else "inactive"
            ),
            "is-enabled irqbalance": SSHResult(stdout="masked"),
            "msi_irqs": SSHResult(stdout="42"),
            "smp_affinity_list": SSHResult(stdout="0"),
            "base64": SSHResult(stdout="42"),
        }
    )
    proof = await make_handlers(ssh)["verify_host_tuning"](
        host="10.0.0.1",
        interface="eno1",
        expected={"irq_cpus": [0, 5], "irqbalance_mode": mode},
    )
    assert proof["checks"]["irqbalance"]["ok"]
    assert (
        not proof["all_ok"]
        and "possible CPU set" in proof["checks"]["irq"]["contract_error"]
    )
    assert proof["element_values"]["possible_cpus"] == "0-3,8-11"


@pytest.mark.parametrize(
    ("readback", "error"),
    [
        ("SLEEP 10 IRQ 42 BANNED 0", ""),
        ("SLEEP 10 IRQ 42 IRQ 99 BANNED 0", "unexpected ['99']"),
        ("IRQ 42\nSLEEP 10 BANNED 0", "missing ['42']"),
        ("SLEEP 10 IRQ 42 BANNED 0\nIRQ 99", ""),
        ("SLEEP 10 IRQ 42 BANNED 0\nSLEEP 10 IRQ 99 BANNED invalid", ""),
        ("IRQ 42\nBANNED 0", "no valid SLEEP"),
        ("SLEEP 10 IRQ 42x BANNED 0", "no valid SLEEP"),
        ("SLEEP 10 IRQ 42 BANNED 0\nSLEEP 10 BANNED 0", "conflicting SLEEP"),
        ("SLEEP 10 IRQ 42 BANNED 1\nSLEEP 11 IRQ 42 BANNED 1", "conflicting SLEEP"),
        ("SLEEP 10 IRQ 42 BANNED 1\nSLEEP 10 IRQ 42 BANNED 2", "conflicting SLEEP"),
        ("SLEEP 10 IRQ 42 BANNED 0\nSLEEP 10 IRQ 42 BANNED 00000000", ""),
    ],
)
def test_partial_reset_restores_irq_bans_after_rescan(
    local_irqbalance, monkeypatch, readback: str, error: str
) -> None:
    from agents.provisioning import server

    config, run = local_irqbalance
    config.write_text("IRQBALANCE_BANNED_CPULIST=2")
    monkeypatch.setattr(
        server,
        "_IRQBALANCE_RPC",
        f"""
import subprocess, time
elapsed = 0
def advance(seconds):
    global elapsed
    elapsed += seconds
time.sleep = advance
time.monotonic = lambda: elapsed
restored = False
def daemon_socket():
    return "new" if Path({str(config.parent / "ctl.log")!r}).exists() else "old"
def rpc(sock,msg):
    global restored
    if sock == "old" and msg == b"setup":
        return "SLEEP 10 IRQ 42 BANNED 4"
    assert snapshot.stat().st_mode & 0o777 == 0o600
    assert json.loads(snapshot.read_text()) == ["42"]
    if sock == "old":
        assert msg == b"settings cpus NULL"
    elif msg == b"settings ban irqs 42":
        restored = True
    else:
        assert msg == b"setup"
        if restored and elapsed >= 3:
            return {readback!r}
        return "SLEEP 10 BANNED 0"
""",
    )
    result = run(_irqbalance_cpu_command([2], clear=True))
    snapshot = config.parent / "agentic-perf/pending-irqs"
    if error:
        assert result.returncode != 0
        assert error in result.stderr
        assert "restoration pending" in result.stderr
        assert snapshot.stat().st_mode & 0o777 == 0o600
        assert json.loads(snapshot.read_text()) == ["42"]
    else:
        assert result.returncode == 0, result.stderr
        assert not snapshot.exists()


@pytest.mark.parametrize("new_irqs", [None, [73]])
def test_socket_ban_read_and_merge_ignore_stale_irq_line(
    local_irqbalance, monkeypatch, new_irqs: list[int] | None
) -> None:
    from agents.provisioning import server

    _, run = local_irqbalance
    monkeypatch.setattr(
        server,
        "_IRQBALANCE_RPC",
        """
def daemon_socket(): return "socket"
def rpc(sock, msg):
    if msg == b"setup":
        return "IRQ 99\\nSLEEP 10 IRQ 42 BANNED 0"
    assert msg == b"settings ban irqs 42 73"
""",
    )
    result = run(_irqbalance_socket_command(new_irqs))
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == (["42"] if new_irqs is None else ["42", "73"])


async def test_empty_cpu_reset_requires_explicit_full_reset() -> None:
    ssh = MockSSHExecutor()
    result = await make_handlers(ssh)["reset_irq_pinning"](
        host="10.0.0.1", irqs=[42], cpus=[]
    )
    assert result["status"] == "error" and not ssh.calls


@pytest.mark.parametrize("mode", ["ban_irq", "ban_cpu", "disable"])
async def test_verification_reads_are_classified_read_only(mode: str) -> None:
    from unittest.mock import AsyncMock

    ssh = MockSSHExecutor(
        results={
            "msi_irqs": SSHResult(stdout="42"),
            "is-active irqbalance": SSHResult(
                stdout="inactive" if mode == "disable" else "active"
            ),
            "cat /etc/sysconfig/irqbalance": SSHResult(
                stdout="IRQBALANCE_BANNED_CPULIST=2"
            ),
        }
    )
    ssh.run = AsyncMock(wraps=ssh.run)
    handlers = make_handlers(ssh)
    await handlers["verify_host_tuning"](
        host="10.0.0.1",
        interface="eno1",
        expected={
            "irq_cpus": [2],
            "irqbalance_mode": mode,
            "xps": {"0": [2]},
            "mtu": 9000,
            "require_address": True,
            "coalesce": {"rx-usecs": 3},
            "rmem_max": 8192,
            "wmem_max": 8192,
            "flow_steering_rules": [],
        },
    )
    assert all(call.kwargs.get("mutating") is False for call in ssh.run.await_args_list)
    ssh.run.reset_mock()
    await handlers["pin_irq"](
        host="10.0.0.1", irqs=[42], cpus=[2], irqbalance_mode=mode
    )
    assert any(
        call.kwargs.get("mutating") is not False for call in ssh.run.await_args_list
    )


async def test_malformed_irqbalance_config_has_bounded_tool_diagnostic(
    local_irqbalance,
) -> None:
    config, run = local_irqbalance
    config.write_text("IRQBALANCE_BANNED_CPULIST=broken")
    command = _irqbalance_cpu_command([2])
    failure = run(command)
    assert failure.returncode and len(failure.stderr) < 500
    assert "IRQBALANCE_BANNED_CPULIST" in failure.stderr
    assert "Traceback" not in failure.stderr and "b64decode" not in failure.stderr
    payload = "YWFh" * 4000
    ssh = MockSSHExecutor(
        results={
            command: SSHResult(
                exit_code=1,
                stderr="Traceback (most recent call last):\n"
                + failure.stderr.strip()
                + " "
                + payload
                + " detail" * 1000,
            )
        }
    )
    result = await make_handlers(ssh)["pin_irq"](
        host="10.0.0.1", irqs=[42], cpus=[2], irqbalance_mode="ban_cpu"
    )
    error = next(e for e in result["errors"] if "irqbalance ban_cpu failed" in e)
    assert len(error) <= 530 and "IRQBALANCE_BANNED_CPULIST" in error
    assert "Traceback" not in error and "YWFh" not in error


class TestTuneHostsBoundary:
    """Systemic tune_hosts boundary sanitizer + per-host byte budget (#1536)."""

    @staticmethod
    def _redactor(monkeypatch, scope: str, secret: str):
        from agents.provisioning import server as provisioning_server
        from providers.redaction import Redactor

        redactor = Redactor()
        redactor.register("unscoped", scope, secret)
        monkeypatch.setattr(
            provisioning_server, "get_shared_redactor", lambda: redactor
        )

    @pytest.mark.asyncio
    async def test_bounds_ethtool_u_20kb_secret(self, monkeypatch):
        secret = "AbCdEfGhIjKlMnOp"
        self._redactor(monkeypatch, "tests/tune-hosts-ethtool-u", secret)
        payload = f"Bearer {secret} " + "u" * 20000
        ssh = MockSSHExecutor(
            results={
                "ethtool -u": SSHResult(stdout=payload, exit_code=1),
                "tc qdisc show": SSHResult(stdout="qdisc fq 0: root"),
            }
        )
        result = await make_handlers(ssh)["tune_hosts"](
            targets=[
                {
                    "host": "10.0.0.1",
                    "interface": "eth0",
                    "flow_steering_rules": [],
                }
            ]
        )
        target = result["results"]["10.0.0.1"]
        rendered = json.dumps(result)
        assert target["status"] == "error"
        assert secret not in rendered
        assert secret.lower() not in rendered
        assert "u" * 20000 not in rendered
        assert len(rendered) < 64 * 1024

    @pytest.mark.asyncio
    async def test_bounds_nmcli_20kb_error(self, monkeypatch):
        secret = "AbCdEfGhIjKlMnOp"
        self._redactor(monkeypatch, "tests/tune-hosts-nmcli", secret)
        payload = f"Bearer {secret} " + "n" * 20000
        ssh = MockSSHExecutor(
            results={
                "nmcli connection modify": SSHResult(stdout=payload, exit_code=1),
                "tc qdisc show": SSHResult(stdout="qdisc fq 0: root"),
            }
        )
        result = await make_handlers(ssh)["tune_hosts"](
            targets=[{"host": "10.0.0.1", "interface": "eth0", "mtu": 9000}]
        )
        target = result["results"]["10.0.0.1"]
        rendered = json.dumps(result)
        assert target["status"] == "error"
        assert secret not in rendered
        assert secret.lower() not in rendered
        assert "n" * 20000 not in rendered
        assert len(rendered) < 64 * 1024

    @pytest.mark.asyncio
    async def test_bounds_xps_20kb_write_error(self, monkeypatch):
        secret = "AbCdEfGhIjKlMnOp"
        self._redactor(monkeypatch, "tests/tune-hosts-xps", secret)
        payload = f"Bearer {secret} " + "x" * 20000
        ssh = MockSSHExecutor(
            results={
                "cat /sys/devices/system/cpu/possible": SSHResult(stdout="0-3"),
                "cat /sys/devices/system/cpu/online": SSHResult(stdout="0-3"),
                "ls /sys/class/net/eth0/queues/": SSHResult(stdout="tx-0"),
                "cat /sys/class/net/eth0/device/numa_node": SSHResult(stdout="-1"),
                "printf": SSHResult(stdout=payload, exit_code=1),
                "for d in": SSHResult(stdout=_xps_readback({0: [1]})),
                "tc qdisc show": SSHResult(stdout="qdisc fq 0: root"),
            }
        )
        result = await make_handlers(ssh)["tune_hosts"](
            targets=[{"host": "10.0.0.1", "interface": "eth0", "xps": {"0": [1]}}]
        )
        target = result["results"]["10.0.0.1"]
        rendered = json.dumps(result)
        assert target["status"] == "error"
        assert secret not in rendered
        assert secret.lower() not in rendered
        assert "x" * 20000 not in rendered
        assert len(rendered) < 64 * 1024

    @pytest.mark.asyncio
    async def test_bounds_2000_flow_rule_expectation(self):
        rules = [{"flow_type": "tcp4", "queue": index % 4} for index in range(2000)]
        ssh = MockSSHExecutor(
            results={"tc qdisc show": SSHResult(stdout="qdisc fq 0: root")}
        )
        result = await make_handlers(ssh)["tune_hosts"](
            targets=[
                {
                    "host": "10.0.0.1",
                    "interface": "eth0",
                    "flow_steering_rules": rules,
                }
            ]
        )
        rendered = json.dumps(result)
        assert result["results"]["10.0.0.1"]["status"] == "error"
        assert "2000 items total" in rendered
        assert len(rendered) < 64 * 1024


def test_host_result_budget_preserves_verdict_and_marks_truncation() -> None:
    """Issue #1536 review B3: the per-host budget keeps status/ok/error."""

    result = {
        "host": "10.0.0.1",
        "status": "error",
        "ok": False,
        "error": "boom",
        "steps": [
            {
                "verify": {
                    "status": "error",
                    "ok": False,
                    "error": "boom",
                    "evidence": ["z" * 2000 for _ in range(200)],
                }
            }
        ],
    }
    bounded = _sanitize_host_result(result)
    assert bounded["status"] == "error"
    assert bounded["ok"] is False
    assert bounded["error"] == "boom"
    assert len(json.dumps(bounded)) <= 64 * 1024
    assert "truncated" in bounded


def test_host_result_budget_hard_recheck_bounds_adversarial_shape() -> None:
    """Issue #1536 D2: the final hard re-check bounds a ~940 KB shape."""

    result: dict = {
        "host": "10.0.0.1",
        "status": "ok",
        "steps": [],
        "warnings": [],
        "errors": [],
    }
    result.update(errors=["read failed"], all_ok=False, interfaces={"eno1": "error"})
    for index in range(60):
        result[f"blob_{index}"] = [{"evidence": "A" * 2000} for _ in range(8)]
    bounded = _sanitize_host_result(result)
    assert bounded["status"] == "ok"
    assert "truncated" in bounded
    assert len(json.dumps(bounded, default=str)) <= _HOST_RESULT_BYTES_LIMIT
    assert "hard" in bounded["truncated"]
    assert bounded["errors"] == ["read failed"]
    assert bounded["all_ok"] is False
    assert bounded["interfaces"] == {"eno1": "error"}


@pytest.mark.parametrize("cut", range(2, 6))
def test_json_prefix_inside_unicode_escape(cut: int) -> None:
    encoded = json.dumps("xé")
    keep = encoded.index("\\") + cut
    out = _truncate_json_prefix(encoded, keep)
    assert re.search(r"\\u[0-9a-fA-F]{0,3}$", out) is None
    assert out == '"x'


@pytest.mark.parametrize("key", ["congestion_control", "qdisc"])
async def test_tcp_rejects_casefolded_secret_before_ssh(monkeypatch, key: str) -> None:
    secret = "ZzTopSecret"
    TestTuneHostsBoundary._redactor(monkeypatch, "tests/tcp-token", secret)
    ssh = MockSSHExecutor()
    result = await make_handlers(ssh)["tune_tcp"](
        host="sut", interface="eth0", **{"qdisc": "fq", key: secret}
    )
    assert result["status"] == "error" and not ssh.calls
    assert secret.casefold() not in json.dumps(result).casefold()


@pytest.mark.parametrize("tool", ["tune_nic", "tune_hosts", "verify_host_tuning"])
async def test_long_registered_argument_never_exposes_prefix(
    monkeypatch, tool: str
) -> None:
    secret = "ZzLongSecret" * 50
    TestTuneHostsBoundary._redactor(monkeypatch, "tests/invalid-arg", secret)
    pair = {"host": "sut", "interface": "eth0"}
    args = {**pair, "ring_rx": secret}
    if tool == "tune_hosts":
        args = {"targets": [args]}
    elif tool == "verify_host_tuning":
        args = {**pair, "expected": {"coalesce": {"rx_usecs": secret}}}
    result = await make_handlers(MockSSHExecutor())[tool](**args)
    rendered = json.dumps(result)
    assert "integer" in rendered
    for fragment in (secret, secret[:32], secret[:64]):
        assert fragment not in rendered


async def test_long_invalid_contract_value_no_prefix(tuning_ticket) -> None:
    secret = "ZzLongSecret" * 50
    result = await make_handlers(MockSSHExecutor())["declare_tuning_contract"](
        host="10.0.0.1",
        interfaces={"eno1": {"coalesce": {"rx_usecs": secret}}},
        reason="test",
    )
    assert result.is_error
    error = result.content[0].text
    assert "integer" in error and secret[:32] not in error


async def test_offload_kernel_feature_spellings() -> None:
    flags = {flag for flag in _OFFLOAD_FLAGS if "_" in flag} | {
        "tx-udp_tnl-segmentation",
        "tx-udp_tnl-csum-segmentation",
        "rx-udp_tunnel-port-offload",
        "tx-tcp-accecn-segmentation",
        "tx-tunnel-remcsum-segmentation",
        "rx-vlan-stag-filter",
        "macsec-hw-offload",
    }
    ssh = MockSSHExecutor()
    result = await make_handlers(ssh)["tune_nic"](
        host="sut", interface="eth0", offloads=dict.fromkeys(flags, "on")
    )
    assert result["status"] == "ok"
    assert {call["command"] for call in ssh.calls} == {
        f"ethtool -K eth0 {flag} on 2>&1" for flag in flags
    }


@pytest.mark.parametrize("value", [1, 2, "bad"])
async def test_coalesce_aliases_have_one_outcome(value: object) -> None:
    ssh = MockSSHExecutor()
    aliases = {"rx_usecs": 1, "RX-USECS": value, "rx-usecs": value}
    result = await make_handlers(ssh)["tune_nic"](
        host="sut", interface="eth0", coalesce=aliases
    )
    writes = [c["command"] for c in ssh.calls if "ethtool -C" in c["command"]]
    if value == 1:
        assert result["status"] == "ok" and writes == [
            "ethtool -C eth0 rx-usecs 1 2>&1"
        ]
    else:
        assert result["status"] == "error" and not writes
        assert len(result["errors"]) == 1
        assert ("integer" if value == "bad" else "conflicting") in result["errors"][0]


@pytest.mark.parametrize("next_setting", [{"ring_rx": 32}, {"mtu": 9000}, {}])
async def test_partial_channel_mutation_survives_transport_error(
    next_setting: dict,
) -> None:
    ssh = MockSSHExecutor(results={"ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE)})
    run = ssh.run
    snapshots = []

    async def interrupted(host: str, command: str, **kwargs) -> SSHResult:
        if command.startswith(("ethtool -G", "nmcli connection modify")) or (
            not next_setting and command.startswith("sysctl -n")
        ):
            raise ConnectionError("connection lost")
        if command == "ethtool -l eth0" and kwargs.get("timeout") == 5:
            snapshots.append(kwargs["mutating"])
            return SSHResult(stdout=ETHTOOL_L_MULTI_QUEUE)
        return await run(host, command, **kwargs)

    ssh.run = interrupted
    result = await make_handlers(ssh)["tune_hosts"](
        targets=[{"host": "sut", "interface": "eth0", "channels": 4, **next_setting}]
    )
    target = result["results"]["sut"]
    assert target["status"] == "error" and "connection lost" in target["errors"]
    assert target["steps"][0]["tune_nic"]["applied"] == ["channels: 1 → 4"]
    failed = next(iter(target["steps"][-1].values()))
    assert failed["mutation_state"] == "unknown"
    assert failed["channels_after_failure"]["combined"]["current"] == 4
    assert snapshots == [False]


@pytest.mark.parametrize("tool", ["tune_nic", "verify_host_tuning"])
async def test_channel_table_is_stdout_only(tool: str) -> None:
    ssh = MockSSHExecutor()
    run = ssh.run

    async def separate_streams(host: str, command: str, **kwargs) -> SSHResult:
        if command.startswith("ethtool -l "):
            warning = "driver warning"
            return SSHResult(
                stdout=ETHTOOL_L_ONE_QUEUE + (warning if "2>&1" in command else ""),
                stderr=warning,
            )
        return await run(host, command, **kwargs)

    ssh.run = separate_streams
    args = {"channels": 1} if tool == "tune_nic" else {"expected": {"channels": 1}}
    result = await make_handlers(ssh)[tool](host="sut", interface="eth0", **args)
    if tool == "tune_nic":
        assert result["status"] == "ok"
    else:
        assert result["all_ok"] is True


@pytest.mark.parametrize("kind", ["teql", "dualpi2"])
async def test_diagnostic_only_qdisc_kinds(kind: str) -> None:
    ssh = MockSSHExecutor(
        results={"tc qdisc show": SSHResult(stdout=f"qdisc {kind} 0: root")}
    )
    handlers = make_handlers(ssh)
    proof = await handlers["verify_host_tuning"](
        host="sut", interface="eth0", expected={"qdisc": kind}
    )
    assert proof["all_ok"] and proof["checks"]["qdisc"]["expected"] == kind
    assert (await handlers["tune_tcp"](host="sut", qdisc=kind))["status"] == "error"


async def test_large_contract_records_full_gate_evidence(tuning_ticket) -> None:
    from agents.provisioning.host_state import (
        contract_hash,
        evidence_field,
        gate_for_ticket,
    )
    from tests.fake_rhel import FakeKernelStore
    from tests.test_ethtool_flow_rules import _tcp4_table

    host, iface = "10.0.0.1", "eno1"
    queues = range(24)
    xps = {q: [q] for q in queues}
    rules = [{"flow_type": "tcp4", "queue": q, "dst_port": 443} for q in queues]
    pattern = "eno1" + "(?:)" * 64
    expected = {
        "irq_cpus": list(range(32)),
        "irq_name_pattern": pattern,
        "irqbalance_mode": "ban_irq",
        "xps": {str(q): cpus for q, cpus in xps.items()},
        "flow_steering_rules": rules,
    }
    table = "Total 24 rules\n" + "".join(
        _tcp4_table(action=f"Action: Direct to queue {q}")
        .split("\n", 1)[1]
        .replace("Filter: 5", f"Filter: {q}")
        for q in queues
    )
    ssh = MockSSHExecutor(
        results={
            "basename $(readlink": SSHResult(stdout=""),
            "awk -v pat": SSHResult(stdout="42\tPCI-MSI\teno1-TxRx-0\n"),
            "/proc/irq/42/smp_affinity_list": SSHResult(stdout="0-31"),
            "is-active irqbalance": SSHResult(stdout="inactive", exit_code=3),
            "ls /sys/class/net/eno1/queues/": SSHResult(
                stdout=" ".join(f"tx-{q}" for q in queues)
            ),
            "for d in": SSHResult(stdout=_xps_readback(xps)),
            "ethtool -u": SSHResult(stdout=table),
        }
    )
    handlers = make_handlers(ssh)
    assert (
        await handlers["declare_tuning_contract"](
            host=host, interfaces={iface: expected}, reason="test"
        )
    )["status"] == "ok"
    result = await handlers["verify_host_tuning"](
        host=host, interface=iface, expected=expected
    )
    assert result["all_ok"] and result["evidence_recorded"], {
        k: v for k, v in result["checks"].items() if v.get("ok") is False
    }
    assert "24 items total" in str(result["checks"]["flow_steering_rules"]["expected"])
    cf = FakeKernelStore.custom_fields()
    record = cf[evidence_field(host, iface)]["records"][-1]
    assert record["contract_hash"] == contract_hash(expected)
    cf["kernel_transitions"] = {
        "1": {"hosts": {host: {"post_boot_id": record["boot_id"]}}}
    }
    decision = gate_for_ticket(cf, 1)[host]
    assert decision["action"] == "ok", decision


@pytest.mark.parametrize(
    ("count", "write_fails"), [(1, False), (60, False), (60, True)]
)
async def test_direct_verification_bounds_irq_evidence(
    monkeypatch, tuning_ticket, count: int, write_fails: bool
) -> None:
    from agents.provisioning import server
    from providers.redaction import Redactor

    secret = "ZzTopSecret"
    redactor = Redactor()
    redactor.register("PERF-TEST", "tests/affinity", secret)
    monkeypatch.setattr(server, "get_shared_redactor", lambda: redactor)
    ssh = MockSSHExecutor(
        results={
            "msi_irqs/": SSHResult(stdout=" ".join(map(str, range(1, count + 1)))),
            "smp_affinity_list": SSHResult(stdout=secret + "q" * 2500),
        }
    )
    if write_fails:

        async def failed_patch(*args, **kwargs):
            raise ValueError("store unavailable")

        monkeypatch.setattr(server, "_patch_tuning_fields", failed_patch)
    result = await make_handlers(ssh)["verify_host_tuning"](
        host="10.0.0.1", interface="eno1", expected={"irq_cpus": [0]}
    )
    if write_fails:
        assert result.is_error
        result = json.loads(result.content[0].text)
        assert "Evidence write failed" in result["error"]
    rendered = json.dumps(result)
    assert result["all_ok"] is False and result["evidence_recorded"] is (
        not write_fails
    )
    assert secret.casefold() not in rendered.casefold()
    assert len(rendered) <= _HOST_RESULT_BYTES_LIMIT
    if count == 1:
        assert "[REDACTED:" in result["checks"]["irq"]["cpu_affinity"]["1"]
    else:
        assert "truncated" in result


@pytest.mark.parametrize("tool", ["tune_nic", "tune_tcp", "get_nic_state"])
async def test_direct_tool_redacts_result_fields(monkeypatch, tool: str) -> None:
    secret = "ZzSensitiveField"
    TestTuneHostsBoundary._redactor(monkeypatch, "tests/direct", secret)
    ssh = MockSSHExecutor(
        results={"ip -o addr": SSHResult(stdout=f"2: eth0 inet {secret}")}
    )
    args = {"host": "sut", "interface": "eth0"}
    if tool == "tune_nic":
        args["interface"] = secret
    elif tool == "tune_tcp":
        args["extra_sysctls"] = {secret: "ok"}
    result = await make_handlers(ssh)[tool](**args)
    assert secret not in json.dumps(result)
    assert "[REDACTED:" in json.dumps(result)


@pytest.mark.parametrize(
    "tool,options,command",
    [
        ("tune_nic", {"ring_rx": 64}, "ethtool -G"),
        ("tune_tcp", {"rmem_max": 65536}, "sysctl -w"),
        (
            "configure_xps",
            {"mapping": []},
            "> /sys/class/net/eth0/queues/tx-0/xps_cpus",
        ),
        (
            "pin_irq",
            {"irqs": [42], "cpus": [1], "irqbalance_mode": "disable"},
            "> /proc/irq/42/smp_affinity_list",
        ),
        ("reset_irq_pinning", {"irqs": [42]}, "> /proc/irq/42/smp_affinity "),
        ("configure_flow_steering", {"rules": []}, "ethtool -u"),
        ("reset_flow_steering", {}, "ethtool -u"),
        ("nm_set_mtu", {"mtu": 1500}, "nmcli connection modify"),
        ("nm_set_ip", {"ip_cidr": "192.0.2.1/24"}, "nmcli connection modify"),
        ("nm_set_dhcp", {}, "nmcli connection modify"),
    ],
)
async def test_direct_tool_bounds_ssh_streams(
    monkeypatch, tool: str, options: dict, command: str
) -> None:
    secret = "ZzSensitiveField" * 4
    TestTuneHostsBoundary._redactor(monkeypatch, "tests/direct-streams", secret)
    output = secret + "!" * _HOST_RESULT_BYTES_LIMIT
    ssh = MockSSHExecutor(
        results={
            command: SSHResult(exit_code=1, stdout=output, stderr=output),
            "queues/ 2>": SSHResult(stdout="tx-0"),
        }
    )
    result = await make_handlers(ssh)[tool](host="sut", interface="eth0", **options)
    rendered = json.dumps(result)
    assert result["status"] == "error"
    assert secret not in rendered and "[REDACTED:" in rendered
    assert len(rendered) <= _HOST_RESULT_BYTES_LIMIT


@pytest.mark.parametrize(
    ("key", "secret"), [("qdisc", "PfiFo_Fast"), ("congestion_control", "HighSpeed")]
)
async def test_registered_tcp_token_is_rejected_before_normalization(
    monkeypatch, key, secret
) -> None:
    TestTuneHostsBoundary._redactor(monkeypatch, "tests/registered-token", secret)
    ssh = MockSSHExecutor()
    result = await make_handlers(ssh)["tune_tcp"](host="sut", **{key: secret})
    assert result["status"] == "error" and not ssh.calls


def test_argument_repr_redacts_before_escaping(monkeypatch) -> None:
    from agents.provisioning.server import _bounded_argument_repr

    secret = "AbCdSecret" * 12 + "\\tail"
    TestTuneHostsBoundary._redactor(monkeypatch, "tests/escaping", secret)
    for value in (secret, [secret], {"setting": secret}):
        rendered = _bounded_argument_repr(value)
        assert secret[:32] not in rendered and len(rendered) <= 80


@pytest.mark.parametrize(
    "response",
    [SSHResult(exit_code=1, stderr="read failed"), SSHResult(stdout="garbage")],
)
async def test_failed_channel_snapshot_keeps_original_error(
    monkeypatch, response
) -> None:
    from agents.provisioning import server

    ssh = MockSSHExecutor(results={"ethtool -l": response})
    monkeypatch.setattr(server, "_ssh", ssh)
    snapshot = await server._channel_failure_snapshot("sut", "eth0")
    assert ("read failed" if response.exit_code else "preamble") in snapshot["error"]


def test_hard_budget_limits_nested_verdict_fields() -> None:
    nested = {f"field{i}": ["😀" * 2000] * 4 for i in range(4)}
    result = {
        "status": "error",
        "ok": False,
        "errors": [nested] * 4,
        "interfaces": nested,
        "checks": ["x" * 2000] * 64,
    }
    bounded = _sanitize_host_result(result)
    assert bounded["status"] == "error" and bounded["ok"] is False
    assert len(json.dumps(bounded)) <= _HOST_RESULT_BYTES_LIMIT
    assert bounded["interfaces"] == "[field omitted to fit host result budget]"


def test_verdict_precedes_node_exhaustion() -> None:
    result = {
        "checks": {str(i): list(range(64)) for i in range(64)},
        "all_ok": False,
        "evidence_recorded": True,
        "errors": ["failed"],
        "interfaces": {"eth0": "error"},
    }
    bounded = _sanitize_host_result(result)
    assert bounded["all_ok"] is False and bounded["evidence_recorded"] is True
    assert bounded["errors"] == ["failed"] and bounded["interfaces"] == {
        "eth0": "error"
    }


async def test_boot_warning_redacted_at_construction(monkeypatch) -> None:
    from agents.provisioning import server

    secret = "SecretInBootWarning"
    TestTuneHostsBoundary._redactor(monkeypatch, "tests/boot", secret)
    ssh = MockSSHExecutor()
    run = ssh.run

    async def fail_boot(host: str, command: str, **kwargs) -> SSHResult:
        if "random/boot_id" in command:
            raise ConnectionError(secret + "x" * 3000)
        return await run(host, command, **kwargs)

    ssh.run = fail_boot
    make_handlers(ssh)
    proof = await server._verify_host_tuning_one("sut", "eno1")
    assert proof["warnings"]
    assert all(secret not in w and len(w) <= 500 for w in proof["warnings"])


@pytest.mark.parametrize("flag", ["-l", "-L"])
async def test_channel_transport_failure_before_or_during_write(flag: str) -> None:
    ssh = MockSSHExecutor(results={"ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE)})
    run = ssh.run

    async def interrupted(host: str, command: str, **kwargs) -> SSHResult:
        if command.startswith(f"ethtool {flag} ") and kwargs.get("timeout") != 5:
            raise ConnectionError("connection lost")
        return await run(host, command, **kwargs)

    ssh.run = interrupted
    result = await make_handlers(ssh)["tune_nic"](
        host="sut", interface="eth0", channels=4
    )
    assert result["status"] == "error" and result["applied"] == []
    if flag == "-L":
        assert result["mutation_state"] == "unknown"
        assert result["channels_after_failure"]["combined"]["current"] == 1
    else:
        assert "mutation_state" not in result and "channels_after_failure" not in result


async def test_nic_state_bounds_xps_and_redacts_identity(monkeypatch) -> None:
    secret = "NicIdentitySecret"
    TestTuneHostsBoundary._redactor(monkeypatch, "tests/nic-identity", secret)
    ssh = MockSSHExecutor(
        results={
            "for d in": SSHResult(stdout=_xps_readback({q: [0] for q in range(5000)})),
        }
    )
    result = await make_handlers(ssh)["get_nic_state"](host=secret, interface=secret)
    rendered = json.dumps(result)
    assert len(rendered.encode()) <= _HOST_RESULT_BYTES_LIMIT
    assert secret not in rendered
    assert "5000 items total" in result["xps"][-1]


@pytest.mark.parametrize("separator", ["\\", "\n", "\t", "'", '"'])
def test_invalid_tuning_arguments_keep_escaped_secrets_private(
    monkeypatch, separator: str
) -> None:
    from agents.provisioning.server import (
        _parse_preserve_multiqueue,
        _validate_name_pattern,
    )

    secret = f"AbCdSecret{separator}tail"
    TestTuneHostsBoundary._redactor(monkeypatch, "tests/invalid", secret)
    with pytest.raises(ValueError) as exc:
        _parse_preserve_multiqueue(secret)
    for message in (str(exc.value), _validate_name_pattern("[" + secret)):
        assert message and secret not in message and repr(secret)[1:-1] not in message


@pytest.mark.parametrize("legacy_readback", [False, True])
async def test_ethtool_coalesce_threshold_and_aggregation_fields(
    legacy_readback: bool,
) -> None:
    fields = [
        "rx-frames-low",
        "tx-frames-low",
        "rx-frames-high",
        "tx-frames-high",
        "tx-aggr-max-bytes",
        "tx-aggr-max-frames",
        "tx-aggr-time-usecs",
    ]
    readback = "Coalesce parameters for eth0:\n" + "\n".join(
        f"{k.replace('-frames-', '-frame-') if legacy_readback else k}: {i}"
        for i, k in enumerate(fields)
    )
    ssh = MockSSHExecutor(results={"ethtool -c": SSHResult(stdout=readback)})
    handlers = make_handlers(ssh)
    settings = {k.replace("-", "_"): i for i, k in enumerate(fields)}
    request = {k.replace("_frames_", "_frame_"): v for k, v in settings.items()}
    tuned = await handlers["tune_nic"](host="sut", interface="eth0", coalesce=request)
    command = (
        "ethtool -C eth0 "
        + " ".join(f"{k} {i}" for i, k in enumerate(fields))
        + " 2>&1"
    )
    assert command in [call["command"] for call in ssh.calls]
    assert tuned["coalesce_after"]["values"] == settings
    proof = await handlers["verify_host_tuning"](
        host="sut", interface="eth0", expected={"coalesce": request}
    )
    assert proof["all_ok"] and proof["checks"]["coalesce"]["actual"] == settings
    conflict = await handlers["tune_nic"](
        host="sut", interface="eth0", coalesce={"rx_frame_low": 1, "rx_frames_low": 2}
    )
    assert conflict["status"] == "error" and "conflicting" in str(conflict["errors"])


async def test_unknown_mutation_supersedes_same_boot_success(qdisc_ticket) -> None:
    from agents.provisioning.host_state import evidence_field, gate_for_ticket

    handlers, ssh, pair, cf = qdisc_ticket
    host = pair["host"]
    boot = "11111111-1111-1111-1111-111111111111"
    cf["kernel_transitions"] = {"1": {"hosts": {host: {"post_boot_id": boot}}}}
    request = [{**pair, "channels": 4}]
    ssh._results["ethtool -l"] = SSHResult(stdout=ETHTOOL_L_MULTI_QUEUE)
    first = await handlers["tune_hosts"](targets=request)
    assert first["results"][host]["status"] == "ok"
    assert gate_for_ticket(cf, 1)[host]["action"] == "ok"
    run = ssh.run

    async def interrupted(host: str, command: str, **kwargs) -> SSHResult:
        if command.startswith("ethtool -L"):
            raise ConnectionError("reply lost")
        return await run(host, command, **kwargs)

    ssh.run = interrupted
    ssh._results["ethtool -l"] = SSHResult(stdout=ETHTOOL_L_ONE_QUEUE)
    failed = await handlers["tune_hosts"](targets=request)
    assert failed["results"][host]["status"] == "error"
    decision = gate_for_ticket(cf, 1)[host]
    assert (
        decision["action"] == "hold" and "mutation_state:unknown" in decision["reason"]
    )
    record = cf[evidence_field(host, pair["interface"])]["records"][-1]
    assert record["boot_id"] == boot and record["ok"] is False
    ssh._results["ethtool -l"] = SSHResult(stdout=ETHTOOL_L_MULTI_QUEUE)
    await handlers["verify_host_tuning"](**pair, expected={"channels": 4})
    assert gate_for_ticket(cf, 1)[host]["action"] == "ok"


async def test_qdisc_readbacks_ignore_success_stderr() -> None:
    ssh = MockSSHExecutor(
        results={"sysctl -n net.core.default_qdisc": SSHResult(stdout="fq")}
    )
    run = ssh.run

    async def separate_streams(host: str, command: str, **kwargs) -> SSHResult:
        if command.startswith("tc qdisc show"):
            warning = "driver advisory"
            return SSHResult(
                stdout="qdisc fq 0: root\n" + (warning if "2>&1" in command else ""),
                stderr=warning,
            )
        return await run(host, command, **kwargs)

    ssh.run = separate_streams
    handlers = make_handlers(ssh)
    pair = {"host": "sut", "interface": "eth0"}
    state = await handlers["get_nic_state"](**pair)
    assert state["qdisc"]["root"] == "fq"
    tuned = await handlers["tune_hosts"](targets=[{**pair, "qdisc": "fq"}])
    assert tuned["results"]["sut"]["status"] == "ok", tuned


@pytest.mark.parametrize(
    "expected,ok",
    [
        ({}, True),
        ({"qdisc": "fq"}, False),
        ({"hooks": []}, False),
        ({"hook_records": []}, False),
    ],
)
async def test_empty_qdisc_readback_needs_expectation(expected: dict, ok: bool) -> None:
    ssh = MockSSHExecutor(results={"tc qdisc show": SSHResult(stdout="")})
    proof = await make_handlers(ssh)["verify_host_tuning"](
        host="sut", interface="eth0", expected=expected
    )
    assert proof["all_ok"] is ok and proof["checks"]["qdisc"]["ok"] is ok


def test_serialized_size_counts_encoded_bytes(monkeypatch) -> None:
    from functools import partial

    from agents.provisioning import server

    monkeypatch.setattr(server.json, "dumps", partial(json.dumps, ensure_ascii=False))
    assert server._serialized_size("測") == len('"測"'.encode())


def test_hard_budget_preserves_failed_check_reason() -> None:
    bounded = _sanitize_host_result(
        {
            "all_ok": False,
            "checks": {
                **{f"readback-{i}": {"detail": ["x" * 2000] * 64} for i in range(65)},
                "irq": {"ok": False, "error": "affinity drift"},
            },
        }
    )
    assert "hard" in bounded["truncated"]
    assert "irq" in bounded["checks"] and "affinity drift" in bounded["checks"]
    assert len(json.dumps(bounded).encode()) <= _HOST_RESULT_BYTES_LIMIT


@pytest.mark.parametrize(
    "failure", ["partial_leaf", "flatten", "recreation", "readback"]
)
async def test_failed_qdisc_reapply_invalidates_same_boot_pass(
    qdisc_ticket, failure: str
) -> None:
    from agents.provisioning.host_state import (
        contract_field,
        evidence_field,
        gate_for_ticket,
    )

    handlers, ssh, pair, fields = qdisc_ticket
    host, iface = pair["host"], pair["interface"]
    boot = "11111111-1111-1111-1111-111111111111"
    fields["kernel_transitions"] = {"1": {"hosts": {host: {"post_boot_id": boot}}}}
    target = {**pair, "qdisc": "fq"}
    assert (await handlers["tune_hosts"](targets=[target]))["results"][host][
        "status"
    ] == "ok"
    assert gate_for_ticket(fields, 1)[host]["action"] == "ok"

    original = ssh._results["tc qdisc show"]
    if failure == "recreation":
        ssh._results["tc qdisc show"] = SSHResult(
            stdout=original.stdout.replace("8001: root", "0: root").replace(
                "parent 8001:", "parent :"
            )
        )
    if failure == "flatten":
        target["preserve_multiqueue"] = False
    run = ssh.run
    writes = []

    async def interrupt(host: str, command: str, **kwargs) -> SSHResult:
        if command.startswith("tc qdisc replace"):
            writes.append(command)
            if failure in {"flatten", "recreation"} or (
                failure == "partial_leaf" and len(writes) == 2
            ):
                raise ConnectionError("lost qdisc reply")
        if failure == "readback" and writes and command.startswith("tc qdisc show"):
            raise ConnectionError("lost readback")
        return await run(host, command, **kwargs)

    ssh.run = interrupt
    tuned = (await handlers["tune_hosts"](targets=[target]))["results"][host]
    assert tuned["status"] == "error"
    step = tuned["steps"][0]["tune_tcp"]
    if failure == "readback":
        assert "mutation_state" not in step and "recovery" not in step
    else:
        assert step["mutation_state"] == "unknown"
    tc = step["tc_qdisc"]
    if failure == "partial_leaf":
        assert tc["changed_parents"] == ["8001:1"] and len(writes) == 2
    elif failure == "recreation":
        assert tc["root_recreation_state"] == "unknown" and " root handle " in writes[0]
    elif failure == "flatten":
        assert " root fq " in writes[0]
    else:
        assert tc["changed_parents"] == ["8001:1", "8001:2"]
    history = fields[evidence_field(host, iface)]["records"]
    assert [r["ok"] for r in history] == [True, False]
    assert history[-1]["boot_id"] == boot and history[-1]["failed"] == [
        "apply_failed" if failure == "readback" else "mutation_state:unknown"
    ]
    assert gate_for_ticket(fields, 1)[host]["action"] == "hold"

    ssh.run = run
    ssh._results["tc qdisc show"] = original
    entry = fields[contract_field(host)]["interfaces"][iface]
    partial = await handlers["verify_host_tuning"](**pair, expected={"qdisc": "fq"})
    assert partial["all_ok"] and partial["evidence_recorded"]
    assert (
        partial["pending_verification"]
        and "Full passing verification" in partial["pending_reason"]
    )
    assert fields[contract_field(host)]["interfaces"][iface]["pending_verification"]
    expected = entry["elements"]
    checked = await handlers["verify_host_tuning"](**pair, expected=expected)
    assert checked["all_ok"] and gate_for_ticket(fields, 1)[host]["action"] == "ok"


async def test_store_outage_after_channel_write_holds_until_proof_commits(
    qdisc_ticket, monkeypatch
) -> None:
    from agents.provisioning import server
    from agents.provisioning.host_state import (
        contract_field,
        evidence_field,
        gate_for_ticket,
    )

    handlers, ssh, pair, fields = qdisc_ticket
    host, iface = pair["host"], pair["interface"]
    fields["kernel_transitions"] = {
        "1": {"hosts": {host: {"post_boot_id": "11111111-1111-1111-1111-111111111111"}}}
    }
    request = [{**pair, "channels": 4}]
    expected = {"channels": 4}
    ssh._results["ethtool -l"] = SSHResult(stdout=ETHTOOL_L_MULTI_QUEUE)
    await handlers["tune_hosts"](targets=request)
    assert gate_for_ticket(fields, 1)[host]["action"] == "ok"
    run, patch = ssh.run, server._patch_tuning_fields
    attempts = []

    async def interrupted(host: str, command: str, **kwargs) -> SSHResult:
        if command.startswith("ethtool -L"):
            assert gate_for_ticket(fields, 1)[host]["action"] == "hold"
            ssh._results["ethtool -l"] = SSHResult(stdout=ETHTOOL_L_MULTI_QUEUE)
            revision = fields[contract_field(host)]["revision"]
            concurrent = await handlers["verify_host_tuning"](**pair, expected=expected)
            assert concurrent["all_ok"] and concurrent["evidence_recorded"]
            assert fields[contract_field(host)]["revision"] == revision
            assert (
                concurrent["pending_verification"]
                and "progress" in concurrent["pending_reason"]
            )
            ssh._results["ethtool -l"] = SSHResult(stdout=ETHTOOL_L_ONE_QUEUE)
            attempts.append(command)
            raise ConnectionError("reply lost")
        return await run(host, command, **kwargs)

    async def store_outage(ticket_id: str, updates: dict, **operations) -> dict:
        if attempts and operations.get("append_evidence"):
            attempts.append("evidence append")
            raise ValueError("store unavailable")
        return await patch(ticket_id, updates, **operations)

    ssh.run = interrupted
    ssh._results["ethtool -l"] = SSHResult(stdout=ETHTOOL_L_ONE_QUEUE)
    monkeypatch.setattr(server, "_patch_tuning_fields", store_outage)
    failed = await handlers["tune_hosts"](targets=request)
    assert failed.is_error and "Evidence write failed" in failed.content[0].text
    assert len(attempts) == 2 and attempts[-1] == "evidence append"
    history = fields[evidence_field(host, iface)]["records"]
    assert history[-1]["ok"]
    assert not (await server._verify_host_tuning_one(host, iface, expected))["all_ok"]
    assert gate_for_ticket(fields, 1)[host]["action"] == "hold"

    # An ordinary declaration and a passing read with a failed append both
    # leave the old pass unusable.
    await handlers["declare_tuning_contract"](
        host=host, interfaces={iface: expected}, reason="redeclare"
    )
    ssh._results["ethtool -l"] = SSHResult(stdout=ETHTOOL_L_MULTI_QUEUE)
    checked = await handlers["verify_host_tuning"](**pair, expected=expected)
    assert checked.is_error and "Evidence write failed" in checked.content[0].text
    assert gate_for_ticket(fields, 1)[host]["action"] == "hold"
    monkeypatch.setattr(server, "_patch_tuning_fields", patch)
    key = contract_field(host)
    contract = fields[key]
    entry = contract["interfaces"][iface]
    assert entry["apply_state"] == "applying"
    recovery = {
        **contract,
        "reason": "operator confirmed old worker stopped",
        "replace": False,
        "interfaces": {iface: {**entry, "recover_apply_id": entry["apply_id"]}},
    }
    await patch(
        "PERF-TEST",
        {key: recovery},
        expected_contract_versions={key: contract["revision"]},
    )
    assert fields[key]["interfaces"][iface]["apply_state"] == "awaiting_proof"
    assert gate_for_ticket(fields, 1)[host]["action"] == "hold"
    checked = await handlers["verify_host_tuning"](**pair, expected=expected)
    assert checked["all_ok"] and checked["evidence_recorded"]
    assert (
        "pending_verification" not in fields[contract_field(host)]["interfaces"][iface]
    )
    assert gate_for_ticket(fields, 1)[host]["action"] == "ok"


@pytest.mark.parametrize(
    "failure", ["write_error", "pending_verification", "apply_state", "apply_id"]
)
async def test_unconfirmed_pending_marker_prevents_mutation(
    qdisc_ticket, monkeypatch, failure: str
) -> None:
    from agents.provisioning import server

    handlers, ssh, pair, _ = qdisc_ticket

    async def failed_declaration(ticket_id: str, updates: dict, **operations) -> dict:
        if failure == "write_error":
            raise ConnectionError("store unavailable")
        for contract in updates.values():
            contract["revision"] = 1
            contract["interfaces"][pair["interface"]].pop(failure)
        return {"custom_fields": updates}

    monkeypatch.setattr(server, "_patch_tuning_fields", failed_declaration)
    result = await handlers["tune_hosts"](targets=[{**pair, "qdisc": "fq"}])
    assert result.is_error
    assert [call["command"] for call in ssh.calls] == ["ip link show dev eno1"]


async def test_unverified_only_ticket_mutation_requires_contract(qdisc_ticket) -> None:
    from agents.provisioning.host_state import contract_field

    handlers, ssh, pair, fields = qdisc_ticket
    request = [{**pair, "offloads": {"gro": "off"}}]
    rejected = await handlers["tune_hosts"](targets=request)
    assert (
        rejected.is_error and "include a verifiable setting" in rejected.content[0].text
    )
    assert not ssh.calls
    await handlers["declare_tuning_contract"](
        host=pair["host"],
        interfaces={pair["interface"]: {"channels": 4}},
        reason="channels",
    )
    run = ssh.run
    observed = []

    async def check_pending(host: str, command: str, **kwargs) -> SSHResult:
        if command.startswith("ethtool -K"):
            observed.append(
                fields[contract_field(host)]["interfaces"][pair["interface"]][
                    "pending_verification"
                ]
            )
        return await run(host, command, **kwargs)

    ssh.run = check_pending
    ssh._results["ethtool -l"] = SSHResult(stdout=ETHTOOL_L_MULTI_QUEUE)
    tuned = await handlers["tune_hosts"](targets=request)
    assert observed == [True]
    assert tuned["results"][pair["host"]]["status"] == "ok"


async def test_verify_cannot_clear_redeclared_pending_interface(
    qdisc_ticket, monkeypatch
) -> None:
    from agents.provisioning import server
    from agents.provisioning.host_state import contract_field

    handlers, ssh, pair, fields = qdisc_ticket
    host, iface = pair["host"], pair["interface"]
    ssh._results["tc qdisc replace"] = SSHResult(exit_code=255)
    await handlers["tune_hosts"](targets=[{**pair, "qdisc": "fq"}])
    verify = server._verify_host_tuning_one

    async def racing_verify(*args, **kwargs) -> dict:
        result = await verify(*args, **kwargs)
        assert result["all_ok"]
        await handlers["declare_tuning_contract"](
            host=host,
            interfaces={iface: {"qdisc": "fq"}},
            reason="redeclare during readback",
        )
        return result

    monkeypatch.setattr(server, "_verify_host_tuning_one", racing_verify)
    checked = await handlers["verify_host_tuning"](**pair, expected={"qdisc": "fq"})
    assert checked.is_error and "Evidence write failed" in checked.content[0].text
    assert fields[contract_field(host)]["interfaces"][iface]["pending_verification"]


@pytest.mark.parametrize(
    "tool,options",
    [
        ("tune_tcp", {"qdisc": "fq"}),
        ("tune_nic", {"channels": 4}),
        ("configure_xps", {"mapping": []}),
        ("pin_irq", {"cpus": [1]}),
        ("reset_irq_pinning", {}),
        ("configure_flow_steering", {"rules": []}),
        ("reset_flow_steering", {}),
        ("nm_set_mtu", {"mtu": 1500}),
        ("nm_set_ip", {"ip_cidr": "192.0.2.1/24"}),
        ("nm_set_dhcp", {}),
    ],
)
async def test_direct_tuning_rejected_before_ambiguous_write(
    qdisc_ticket, tool: str, options: dict
) -> None:
    from agents.provisioning.host_state import gate_for_ticket

    handlers, ssh, pair, fields = qdisc_ticket
    host = pair["host"]
    fields["kernel_transitions"] = {
        "1": {"hosts": {host: {"post_boot_id": "11111111-1111-1111-1111-111111111111"}}}
    }
    target = {**pair, "qdisc": "fq"}
    await handlers["tune_hosts"](targets=[target])
    assert gate_for_ticket(fields, 1)[host]["action"] == "ok"
    ssh._results["tc qdisc replace"] = SSHResult(exit_code=255)
    calls = len(ssh.calls)
    rejected = await handlers[tool](**pair, **options)
    assert rejected.is_error and "use tune_hosts" in rejected.content[0].text
    assert len(ssh.calls) == calls
    if tool == "tune_tcp":
        result = await handlers["tune_hosts"](targets=[target])
        assert (
            result["results"][host]["steps"][0]["tune_tcp"]["mutation_state"]
            == "unknown"
        )
        assert gate_for_ticket(fields, 1)[host]["action"] == "hold"


async def test_replacement_retains_failed_pending_interface(qdisc_ticket) -> None:
    from agents.provisioning.host_state import contract_field, gate_for_ticket

    handlers, ssh, pair, fields = qdisc_ticket
    host = pair["host"]
    key = contract_field(host)
    fields["kernel_transitions"] = {
        "1": {"hosts": {host: {"post_boot_id": "11111111-1111-1111-1111-111111111111"}}}
    }
    ssh._results["tc qdisc replace"] = SSHResult(exit_code=255)
    await handlers["tune_hosts"](targets=[{**pair, "qdisc": "fq"}])
    pending = fields[key]["interfaces"]["eno1"]
    assert (
        pending["apply_state"] == "awaiting_proof" and pending["pending_verification"]
    )
    request = dict(
        host=host,
        interfaces={"eno2": {"qdisc": "fq"}},
        reason="replacement",
        replace=True,
    )
    declared = await handlers["declare_tuning_contract"](**request)
    assert (
        f"{host}: eno1: retained pending verification; verify or list in remove_interfaces"
        in declared["warnings"]
    )
    assert fields[key]["interfaces"]["eno1"] == pending
    await handlers["verify_host_tuning"](
        host=host, interface="eno2", expected={"qdisc": "fq"}
    )
    assert gate_for_ticket(fields, 1)[host]["action"] == "hold"
    removed = await handlers["declare_tuning_contract"](
        **request, remove_interfaces=["eno1"]
    )
    assert f"{host}: eno1: explicitly removed pending interface" in removed["warnings"]
    assert fields[key]["interfaces"].keys() == {"eno2"}
    assert gate_for_ticket(fields, 1)[host]["action"] == "ok"


@pytest.mark.parametrize(
    "tool,options,prior_dispatches",
    [
        ("tune_tcp", {"qdisc": "fq_codel"}, 0),
        ("tune_nic", {"ring_rx": 64, "offloads": {"gro": "off"}}, 1),
        ("configure_xps", {"mapping": []}, 1),
        ("pin_irq", {"irqs": [42], "cpus": [1], "irqbalance_mode": "disable"}, 1),
        ("reset_irq_pinning", {"irqs": [42]}, 0),
        ("configure_flow_steering", {"rules": [{"flow_type": "tcp4", "queue": 0}]}, 1),
        ("reset_flow_steering", {}, 0),
        ("nm_set_mtu", {"mtu": 1500}, 0),
        ("nm_set_ip", {"ip_cidr": "192.0.2.1/24"}, 1),
        ("nm_set_dhcp", {}, 0),
    ],
)
async def test_contract_revokes_direct_writer_between_commands(
    qdisc_ticket, monkeypatch, tool: str, options: dict, prior_dispatches: int
) -> None:
    from agents.provisioning import server
    from agents.provisioning.host_state import gate_for_ticket
    from state_store.models import TUNING_LEASE

    handlers, ssh, pair, fields = qdisc_ticket
    host = pair["host"]
    fields["kernel_transitions"] = {
        "1": {"hosts": {host: {"post_boot_id": "11111111-1111-1111-1111-111111111111"}}}
    }
    ssh._results.update(
        {
            "queues/ 2>": SSHResult(stdout="tx-0 tx-1"),
            "ethtool -u": SSHResult(stdout="Total 0 rules"),
        }
    )
    transition = server._transition_direct_lease
    paused, resume = asyncio.Event(), asyncio.Event()
    completed = 0

    async def pause_before_write(lease, action):
        nonlocal completed
        if action == "begin" and completed == prior_dispatches:
            paused.set()
            await resume.wait()
        await transition(lease, action)
        if action == "end":
            completed += 1

    monkeypatch.setattr(server, "_transition_direct_lease", pause_before_write)
    direct = asyncio.create_task(handlers[tool](**pair, **options))
    try:
        await asyncio.wait_for(paused.wait(), 3)
        if tool == "tune_tcp":
            assert any(
                call["command"].startswith("tc qdisc show") for call in ssh.calls
            )
        assert fields[TUNING_LEASE]["state"] == "idle"
        await handlers["tune_hosts"](targets=[{**pair, "qdisc": "fq"}])
        assert fields[TUNING_LEASE] is None
        assert gate_for_ticket(fields, 1)[host]["action"] == "ok"
        writes_before_resume = len(ssh.calls)
    finally:
        resume.set()
        result = await direct
    assert result.is_error and "use tune_hosts" in result.content[0].text
    # NIC diagnostics and tc readbacks can still run after dispatch rejection.
    assert all(
        call["command"].startswith(
            (
                "tc qdisc show",
                "ethtool -l",
                "ls /sys/class/net/",
                "set -- /sys/class/net/",
            )
        )
        for call in ssh.calls[writes_before_resume:]
    )
    assert not any(
        "tc qdisc replace" in call["command"] and "fq_codel" in call["command"]
        for call in ssh.calls
    )
    assert completed == prior_dispatches


@pytest.mark.parametrize("failure", ["readiness", "requested", "spawn"])
async def test_direct_lease_releases_before_spawn(
    qdisc_ticket, monkeypatch, failure: str
) -> None:
    from unittest.mock import AsyncMock, Mock

    from agents.provisioning import server
    from providers.ssh import SSHExecutor
    from providers.tracing import new_trace_context
    from state_store.models import TUNING_LEASE

    handlers, ssh, pair, fields = qdisc_ticket
    recorder = Mock()
    if failure == "requested":
        recorder.record_critical.side_effect = RuntimeError("trace unavailable")
    executor = SSHExecutor(
        trace_context=new_trace_context(ticket_id="PERF-TEST"),
        trace_recorder=None if failure == "readiness" else recorder,
    )
    spawn = Mock(side_effect=FileNotFoundError("ssh unavailable"))
    monkeypatch.setattr("providers.ssh.subprocess.Popen", spawn)
    monkeypatch.setattr(server, "_nm_find_connection", AsyncMock(return_value="eno1"))
    with monkeypatch.context() as patch:
        patch.setattr(server, "_ssh", server._ProvisioningSSH(executor))
        rejected = await handlers["nm_set_dhcp"](**pair)
    assert rejected.is_error and "could not be dispatched" in rejected.content[0].text
    assert spawn.call_count == int(failure == "spawn")
    assert fields[TUNING_LEASE] is None
    assert (await handlers["nm_set_dhcp"](**pair))["status"] == "ok"


@pytest.mark.parametrize("setting", ["qdisc", "congestion_control"])
async def test_merge_retains_legacy_tuning_token(qdisc_ticket, setting: str) -> None:
    from agents.provisioning.host_state import contract_field

    handlers, _, pair, fields = qdisc_ticket
    host = pair["host"]
    key = contract_field(host)
    legacy = {"elements": {setting: "vendor_mode"}}
    fields[key] = {
        "host": host,
        "complete": True,
        "version": 2,
        "revision": 1,
        "interfaces": {"eno1": legacy, "eno2": {"elements": {"mtu": 1500}}},
    }
    args = {"host": host, "replace": False, "reason": "replace eno2"}
    result = await handlers["declare_tuning_contract"](
        **args, interfaces={"eno3": {"mtu": 9000}}, remove_interfaces=["eno2"]
    )
    assert result["status"] == "ok"
    assert fields[key]["interfaces"].keys() == {"eno1", "eno3"}
    assert fields[key]["interfaces"]["eno1"] == legacy
    invalid = await handlers["declare_tuning_contract"](
        **args, interfaces={"eno3": {setting: "vendor_mode"}}
    )
    assert invalid.is_error and f"invalid {setting}" in invalid.content[0].text


@pytest.mark.parametrize(
    "cancel,exit_code",
    [
        (False, 0),
        (False, 1),
        (True, 0),
        (False, 255),
        (False, -1),
        (False, -9),
        (True, 255),
    ],
)
async def test_direct_lease_covers_inflight_ssh(
    qdisc_ticket, monkeypatch, cancel, exit_code
) -> None:
    from agents.provisioning import server
    from state_store.models import TUNING_LEASE

    handlers, ssh, pair, fields = qdisc_ticket
    # Exercise the real lazy initializer as well as its injectable SSH transport.
    from unittest.mock import AsyncMock

    monkeypatch.setattr(server, "_initialized", False)
    monkeypatch.setattr(server, "_ticket", {})
    monkeypatch.setattr(
        server, "build_ssh_from_ticket", AsyncMock(return_value=(ssh, {}))
    )
    monkeypatch.setattr(server, "build_skill_provider_async", AsyncMock())
    monkeypatch.setattr(server, "build_secrets_provider", lambda: None)
    run = ssh.run
    sent, finish = asyncio.Event(), asyncio.Event()

    async def paused(host, command, **kwargs):
        if command.startswith("nmcli connection modify"):
            sent.set()
            await finish.wait()
            return SSHResult(exit_code=exit_code)
        return await run(host, command, **kwargs)

    monkeypatch.setattr(ssh, "run", paused)
    direct = asyncio.create_task(handlers["nm_set_dhcp"](**pair))
    try:
        await asyncio.wait_for(sent.wait(), 3)
        lease = fields[TUNING_LEASE]
        assert lease["state"] == "writing"
        if cancel:
            direct.cancel()
            await asyncio.sleep(0)
        rejected = await handlers["tune_hosts"](targets=[{**pair, "qdisc": "fq"}])
        assert rejected.is_error and "write in progress" in rejected.content[0].text
        assert fields[TUNING_LEASE] == lease
    finally:
        finish.set()
    if cancel:
        with pytest.raises(asyncio.CancelledError):
            await direct
    else:
        result = await direct
        if exit_code in (-9, -1, 255):
            assert result.is_error
        else:
            assert result["status"] == ("error" if exit_code else "ok")
    if exit_code in (-9, -1, 255):
        assert fields[TUNING_LEASE] == lease
        await server._patch_tuning_fields(
            "PERF-TEST",
            {
                TUNING_LEASE: {
                    "action": "recover",
                    "id": lease["id"],
                    "reason": "worker and SSH stopped",
                }
            },
        )
    assert fields[TUNING_LEASE] is None
    assert (await handlers["tune_hosts"](targets=[{**pair, "qdisc": "fq"}]))["results"][
        pair["host"]
    ]["status"] == "ok"


@pytest.mark.parametrize(
    "action,receipt",
    [
        ("acquire", {"id": "other", "state": "idle"}),
        ("begin", {"id": "owner", "state": "idle"}),
        ("end", {"id": "owner", "state": "writing"}),
        ("release", {"id": "owner", "state": "idle"}),
    ],
)
async def test_direct_lease_rejects_unconfirmed_receipt(
    monkeypatch, action, receipt
) -> None:
    from agents.provisioning import server
    from state_store.models import TUNING_LEASE

    async def unconfirmed(ticket_id, fields):
        return {"custom_fields": {TUNING_LEASE: receipt}}

    monkeypatch.setattr(server, "_patch_tuning_fields", unconfirmed)
    with pytest.raises(server._DirectTuningConflict):
        await server._transition_direct_lease(("ticket", "owner"), action)


@pytest.mark.parametrize("fd", [1, 2])
async def test_direct_lease_on_ssh_capture_overflow(
    qdisc_ticket, monkeypatch, fd: int
) -> None:
    import sys
    from unittest.mock import AsyncMock, Mock

    from agents.provisioning import server
    from providers.ssh import SSHExecutor
    from providers.tracing import new_trace_context
    from state_store.models import TUNING_LEASE

    handlers, _, pair, fields = qdisc_ticket
    executor = SSHExecutor(
        trace_context=new_trace_context(ticket_id="PERF-TEST"), trace_recorder=Mock()
    )
    import subprocess

    spawn = subprocess.Popen
    children = []

    def local_writer(args, **pipes):
        child = spawn(
            [
                sys.executable,
                "-c",
                f"import os; os.read(0, 1)\nfor _ in range(4096): os.write({fd}, b'x' * 4096)",
            ],
            **pipes,
        )
        children.append(child)
        return child

    monkeypatch.setattr(subprocess, "Popen", local_writer)
    monkeypatch.setattr(server, "_nm_find_connection", AsyncMock(return_value="eno1"))
    run = executor.run
    results = []

    async def observed(*args, **kwargs):
        result = await run(*args, **kwargs)
        results.append(result)
        return result

    monkeypatch.setattr(executor, "run", observed)
    monkeypatch.setattr(server, "_ssh", server._ProvisioningSSH(executor))
    rejected = await handlers["nm_set_dhcp"](**pair)
    result = results[0]
    stream = result.stdout if fd == 1 else result.stderr
    assert stream.startswith("x" * (1024 * 1024))
    assert len(stream) <= 1024 * 1024 + 100 and "truncated" in stream
    assert children[0].returncode < 0 and result.exit_code < 0
    assert rejected.is_error and "truncated" in rejected.content[0].text
    assert fields[TUNING_LEASE]["state"] == "writing"


@pytest.mark.parametrize(
    "phase",
    [
        "begin",
        "cancelled_begin",
        "setup",
        "cancelled_setup",
        "after_gate",
        "end",
        "release",
    ],
)
async def test_cancelled_direct_dispatch(qdisc_ticket, monkeypatch, phase: str) -> None:
    import subprocess
    from unittest.mock import AsyncMock, Mock

    from agents.provisioning import server
    from providers import ssh
    from providers.tracing import new_trace_context
    from state_store.models import TUNING_LEASE

    handlers, _, pair, fields = qdisc_ticket
    reached, resume = asyncio.Event(), asyncio.Event()
    children = []
    spawn = subprocess.Popen
    transition = server._transition_direct_lease
    connect = ssh._GuardedProcess.connect_pipes

    def local_child(args, **pipes):
        rc = 0 if phase in {"end", "release"} else 255
        child = spawn(["sh", "-c", f"read gate || exit 1; exit {rc}"], **pipes)
        children.append(child)
        return child

    async def pause_transition(lease, action):
        if action == phase and phase in {"end", "release"}:
            reached.set()
            await resume.wait()
        await transition(lease, action)
        if phase == "cancelled_begin" and action == "begin":
            raise asyncio.CancelledError
        if phase == "begin" and action == "begin":
            reached.set()
            await resume.wait()

    async def setup(proc):
        await connect(proc)
        if phase == "cancelled_setup":
            raise asyncio.CancelledError
        if phase == "setup":
            reached.set()
            await resume.wait()

    capture = ssh._capture_command

    async def capture_after_gate(proc, data):
        if phase == "after_gate":
            reached.set()
            await resume.wait()
        return await capture(proc, data)

    with monkeypatch.context() as patch:
        patch.setattr(server, "_nm_find_connection", AsyncMock(return_value="eno1"))
        patch.setattr(subprocess, "Popen", local_child)
        patch.setattr(server, "_transition_direct_lease", pause_transition)
        patch.setattr(ssh._GuardedProcess, "connect_pipes", setup)
        patch.setattr(ssh, "_capture_command", capture_after_gate)
        patch.setattr(
            server,
            "_ssh",
            server._ProvisioningSSH(
                ssh.SSHExecutor(
                    trace_context=new_trace_context(ticket_id="PERF-TEST"),
                    trace_recorder=Mock(),
                )
            ),
        )
        task = asyncio.create_task(handlers["nm_set_dhcp"](**pair))
        if phase not in {"cancelled_setup", "cancelled_begin"}:
            await asyncio.wait_for(reached.wait(), 3)
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            resume.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    if phase in {"begin", "cancelled_begin"}:
        assert not children
    else:
        assert len(children) == 1 and children[0].returncode is not None
    if phase in {"setup", "cancelled_setup"}:
        assert children[0].returncode == -9
    if phase == "after_gate":
        assert (
            children[0].returncode == 255 and fields[TUNING_LEASE]["state"] == "writing"
        )
    else:
        assert fields[TUNING_LEASE] is None
        assert (await handlers["nm_set_dhcp"](**pair))["status"] == "ok"


@pytest.mark.parametrize("dispatched", [True, False], ids=["unknown", "not_dispatched"])
@pytest.mark.parametrize(
    "tool,options",
    [
        ("tune_tcp", {"congestion_control": "bbr"}),
        ("tune_tcp", {"qdisc": "fq_codel"}),
        ("tune_tcp", {"qdisc": "fq_codel", "preserve_multiqueue": False}),
        ("tune_nic", {"channels": 4}),
        ("configure_xps", {"mapping": []}),
        ("pin_irq", {"irqs": [42], "cpus": [1], "irqbalance_mode": "disable"}),
        ("reset_irq_pinning", {"irqs": [42]}),
        ("configure_flow_steering", {"rules": [{"flow_type": "tcp4", "queue": 0}]}),
        ("reset_flow_steering", {}),
        ("nm_set_mtu", {"mtu": 1500}),
        ("nm_set_ip", {"ip_cidr": "192.0.2.1/24"}),
        ("nm_set_dhcp", {}),
    ],
)
async def test_direct_dispatch_outcome(
    qdisc_ticket, monkeypatch, tool: str, options: dict, dispatched: bool
) -> None:
    import hashlib

    from agents.provisioning import server
    from providers.redaction import Redactor
    from providers.ssh import SSHNotDispatched
    from state_store.models import TUNING_LEASE

    handlers, ssh, pair, fields = qdisc_ticket
    secret = "SecretInDispatchEvidence"
    redactor = Redactor()
    redactor.register("PERF-TEST", "tests/dispatch", secret)
    monkeypatch.setattr(server, "get_shared_redactor", lambda: redactor)
    ssh._results.update(
        {
            "queues/ 2>": SSHResult(stdout="tx-0 tx-1"),
            "ethtool -u": SSHResult(stdout="Total 0 rules"),
            "ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE),
        }
    )
    if options == {"qdisc": "fq_codel"}:
        ssh._results["tc qdisc show"] = SSHResult(
            stdout=TC_MQ_FQ.replace("8001:", "0:")
        )
    writes = []
    run = ssh.run
    stream = secret + "x" * 3000

    async def fail_write(host: str, command: str, **kwargs) -> SSHResult:
        if kwargs.get("mutating") is False:
            return await run(host, command, **kwargs)
        writes.append(command)
        assert fields[TUNING_LEASE]["state"] == "writing"
        if dispatched:
            return SSHResult(
                exit_code=255, stdout="stdout " + stream, stderr="stderr " + stream
            )
        raise SSHNotDispatched("pre-dispatch " + stream)

    monkeypatch.setattr(ssh, "run", fail_write)
    result = await handlers[tool](**pair, **options)
    assert result.is_error
    assert len(writes) == 1
    if "congestion_control" in options:
        assert writes[0].startswith("sysctl -w")
    if "qdisc" in options:
        assert writes[0].startswith("tc qdisc replace")
    content = result.content[0].text
    assert secret not in content
    detail = json.loads(content)
    diagnostics = detail["diagnostics"]
    assert diagnostics["host"] == pair["host"]
    assert (
        diagnostics["command_digest"] == hashlib.sha256(writes[0].encode()).hexdigest()
    )
    steps = " ".join(detail["recovery"]["steps"])
    if dispatched:
        assert detail["mutation_state"] == "unknown"
        assert fields[TUNING_LEASE] == {"id": detail["lease_id"], "state": "writing"}
        assert diagnostics["exit_code"] == 255
        assert all(
            word in steps
            for word in (
                "worker",
                "remote command",
                "claim",
                "recover",
                "reason",
                "Verify",
            )
        )
        prefixes = {"stdout": "stdout ", "stderr": "stderr "}
    else:
        assert detail["mutation_state"] == "not_dispatched"
        assert fields[TUNING_LEASE] is None and "lease_id" not in detail
        assert "retry" in steps
        prefixes = {"error": "pre-dispatch "}
    for key, prefix in prefixes.items():
        value = diagnostics[key]
        assert value.startswith(prefix + "[REDACTED:tests/dispatch]")
        assert len(value) <= server._DIAGNOSTIC_LIMIT and "truncated" in value


@pytest.mark.parametrize("failure", ["transport_exception", "negative_exit"])
async def test_direct_write_lost_reply(qdisc_ticket, monkeypatch, failure: str) -> None:
    from state_store.models import TUNING_LEASE

    handlers, ssh, pair, fields = qdisc_ticket
    run = ssh.run

    async def lost_reply(host: str, command: str, **kwargs) -> SSHResult:
        if command.startswith("sysctl -w"):
            if failure == "transport_exception":
                raise ConnectionError("lost reply")
            return SSHResult(exit_code=-9, stderr="lost reply")
        return await run(host, command, **kwargs)

    monkeypatch.setattr(ssh, "run", lost_reply)
    result = await handlers["tune_tcp"](**pair, congestion_control="bbr")
    detail = json.loads(result.content[0].text)
    assert result.is_error and detail["mutation_state"] == "unknown"
    assert fields[TUNING_LEASE] == {"id": detail["lease_id"], "state": "writing"}
    assert detail["diagnostics"]["exit_code"] == (
        None if failure == "transport_exception" else -9
    )
    assert detail["diagnostics"]["stderr"] == "lost reply"


@pytest.mark.parametrize("failure", ["nic_readback", "mq_root", "qdisc_leaf"])
async def test_direct_confirmed_write_has_no_recovery(
    qdisc_ticket, monkeypatch, failure: str
) -> None:
    from state_store.models import TUNING_LEASE

    handlers, ssh, pair, fields = qdisc_ticket
    run = ssh.run
    writes = []

    async def confirmed(host: str, command: str, **kwargs) -> SSHResult:
        if kwargs.get("mutating") is False:
            if failure == "nic_readback" and writes:
                raise ConnectionError("readback interrupted")
            return await run(host, command, **kwargs)
        writes.append(command)
        return SSHResult(exit_code=0 if failure == "nic_readback" else 2)

    monkeypatch.setattr(ssh, "run", confirmed)
    if failure == "nic_readback":
        result = await handlers["tune_nic"](**pair, coalesce={"rx_usecs": 1})
    else:
        if failure == "mq_root":
            ssh._results["tc qdisc show"] = SSHResult(
                stdout=TC_MQ_FQ.replace("8001:", "0:")
            )
        result = await handlers["tune_tcp"](**pair, qdisc="fq_codel")
        assert "mutation_state" not in result["tc_qdisc"]
    assert len(writes) == 1 and fields[TUNING_LEASE] is None
    assert result["status"] == "error" and "mutation_state" not in result


async def test_ambiguous_result_requires_same_writing_lease(
    qdisc_ticket, monkeypatch
) -> None:
    from state_store.models import TUNING_LEASE

    handlers, ssh, pair, fields = qdisc_ticket
    run = ssh.run

    async def replace_owner(host: str, command: str, **kwargs) -> SSHResult:
        if command.startswith("tc qdisc replace"):
            fields[TUNING_LEASE] = {"id": "another-writer", "state": "writing"}
            return SSHResult(exit_code=255)
        return await run(host, command, **kwargs)

    monkeypatch.setattr(ssh, "run", replace_owner)
    result = await handlers["tune_tcp"](**pair, qdisc="fq_codel")
    assert result.is_error and result.content[0].text.startswith(
        "Direct tuning lease unavailable"
    )
    assert fields[TUNING_LEASE]["id"] == "another-writer"


@pytest.mark.parametrize(
    "tool,options,read",
    [
        ("nm_set_ip", {"ip_cidr": "192.0.2.1/24"}, "ip addr show"),
        ("nm_set_mtu", {"mtu": 9000}, "nmcli -t"),
        ("nm_set_mtu", {"mtu": 9000}, "ip link show"),
        ("nm_set_mtu", {"mtu": 9000}, "second ip link show"),
        (
            "pin_irq",
            {"irqs": [42], "cpus": [1], "irqbalance_mode": "disable"},
            JSON_IRQ_AFFINITY_READBACK,
        ),
        ("reset_irq_pinning", {"irqs": [42]}, "cat /proc/irq/default_smp_affinity"),
        ("reset_irq_pinning", {"irqs": [42]}, JSON_RESET_AFFINITY_READBACK),
    ],
)
async def test_read_failure_releases_direct_lease(
    qdisc_ticket, tool, options, read
) -> None:
    from state_store.models import TUNING_LEASE

    handlers, ssh, pair, fields = qdisc_ticket
    ssh._results["ip link show"] = SSHResult(stdout="mtu 9000")
    run = ssh.run
    calls = 0

    async def failed_read(host: str, command: str, **kwargs) -> SSHResult:
        nonlocal calls
        reply = await run(host, command, **kwargs)
        if read.removeprefix("second ") in command:
            calls += 1
            if calls == (2 if read.startswith("second ") else 1):
                return SSHResult(exit_code=255)
        return reply

    ssh.run = failed_read
    result = await handlers[tool](**pair, **options)
    assert result.is_error and "SSH read failed" in result.content[0].text
    assert read.removeprefix("second ") in ssh.calls[-1]["command"]
    assert fields[TUNING_LEASE] is None


@pytest.mark.parametrize(
    ("step", "options", "command_fragment"),
    [
        ("tune_nic", {"channels": 4, "congestion_control": "cubic"}, "ethtool -L"),
        ("tune_tcp", {"rmem_max": 4096}, "sysctl -w net.core.rmem_max"),
        ("tune_tcp", {"qdisc": "fq"}, "tc qdisc replace"),
        ("configure_flow_steering", {"flow_steering_rules": []}, "ethtool -K"),
        ("irqbalance", {"irqbalance_mode": "enable"}, "systemctl unmask"),
        ("pin_irq", {"irq_cpus": [0], "irqbalance_mode": "disable"}, "> /proc/irq/42/"),
        (
            "configure_xps",
            {"xps": [{"queue": 0, "cpus": [0]}]},
            "> /sys/class/net/eno1/queues/tx-0/xps_cpus",
        ),
        ("nm_set_mtu", {"mtu": 9000}, "nmcli connection modify"),
        ("disable_firewall", {"channels": 1}, "iptables -F"),
    ],
)
async def test_bulk_ambiguous_write_stops_target(
    qdisc_ticket,
    monkeypatch,
    tmp_path: Path,
    step: str,
    options: dict,
    command_fragment: str,
) -> None:
    from agents.provisioning import server
    from agents.provisioning.host_state import contract_field, evidence_field
    from providers.redaction import Redactor
    from providers.ssh import SSHExecutor
    from providers.tracing import LifecycleState, new_trace_context
    from state_store.trace_store import TraceStore

    handlers, ssh, pair, fields = qdisc_ticket
    host, iface = pair["host"], pair["interface"]
    ssh._results.update(
        {
            "ethtool -l": SSHResult(stdout=ETHTOOL_L_ONE_QUEUE),
            "msi_irqs/": SSHResult(stdout="42 43"),
            "queues/ 2>": SSHResult(stdout="tx-0 tx-1"),
        }
    )
    secret = "bulk-write-secret"
    redactor = Redactor()
    redactor.register("PERF-TEST", "tests/bulk", secret)
    monkeypatch.setattr(server, "get_shared_redactor", lambda: redactor)
    output = secret + "x" * 3000
    writes = []
    run = ssh.run
    with TraceStore(tmp_path / "trace.db") as store:
        executor = SSHExecutor(
            trace_context=new_trace_context(ticket_id="PERF-TEST"), trace_recorder=store
        )
        # Emulate the remote endpoint locally. Consume the dispatch gate, then
        # lose the session with a sensitive diagnostic in each stream.
        monkeypatch.setattr(
            executor,
            "_ssh_args",
            lambda *a, **kw: [
                "sh",
                "-c",
                f"read gate; echo {output}; echo {output} >&2; exit 255",
            ],
        )

        async def interrupt(host: str, command: str, **kwargs) -> SSHResult:
            if kwargs.get("mutating") is not False:
                writes.append(command)
                if command_fragment in command:
                    return await executor.run(host, command, **kwargs)
            return await run(host, command, **kwargs)

        monkeypatch.setattr(ssh, "run", interrupt)
        response = await handlers["tune_hosts"](
            targets=[{**pair, **options, "disable_firewall": True}]
        )
        events = store.list_events("PERF-TEST")
    assert [event.lifecycle.state for event in events] == [
        LifecycleState.REQUESTED,
        LifecycleState.LAUNCHED,
        LifecycleState.FAILED,
    ], response
    assert events[-1].attributes["mutation_state"] == "unknown"
    assert all(secret not in event.model_dump_json() for event in events)
    assert command_fragment in writes[-1]
    assert sum(command_fragment in command for command in writes) == 1
    result = response["results"][host]
    assert result["status"] == "error" and secret not in json.dumps(response)
    failed, verification = result["steps"][-2:]
    payload = failed[step]
    assert payload["mutation_state"] == "unknown"
    diagnostics = payload["diagnostics"]
    assert diagnostics["exit_code"] == 255
    assert diagnostics["command_digest"] == events[0].attributes["command_digest"]
    for stream in ("stdout", "stderr"):
        assert "[REDACTED:tests/bulk]" in diagnostics[stream]
        assert len(diagnostics[stream]) <= server._DIAGNOSTIC_LIMIT
    assert "verify_host_tuning" in " ".join(payload["recovery"]["steps"])
    entry = fields[contract_field(host)]["interfaces"][iface]
    assert entry["apply_id"] == payload["apply_id"]
    assert entry["apply_state"] == "awaiting_proof" and entry["pending_verification"]
    assert verification["verify"]["evidence_recorded"]
    (record,) = fields[evidence_field(host, iface)]["records"]
    assert record["failed"] == ["mutation_state:unknown"] and not record["ok"]


@pytest.mark.parametrize("exit_code", [1, 2, 255, -1])
async def test_bulk_qdisc_exit_classification(
    qdisc_ticket: tuple, exit_code: int
) -> None:
    from agents.provisioning.host_state import contract_field, evidence_field

    handlers, ssh, pair, fields = qdisc_ticket
    host, iface = pair["host"], pair["interface"]
    ssh._results["tc qdisc replace"] = SSHResult(
        exit_code=exit_code, stderr="tc failed"
    )
    response = await handlers["tune_hosts"](
        targets=[{**pair, "qdisc": "fq", "preserve_multiqueue": False, "mtu": 9000}]
    )
    result = response["results"][host]
    assert result["status"] == "error"
    failed, verification = result["steps"]
    payload = failed["tune_tcp"]
    assert payload["status"] == "error"
    assert "tc failed" in payload["tc_qdisc"]["error"]
    assert verification["verify"]["evidence_recorded"]
    (record,) = fields[evidence_field(host, iface)]["records"]
    assert not record["ok"]
    if exit_code in (1, 2):
        assert "mutation_state" not in payload["tc_qdisc"]
        assert "mutation_state" not in payload and "recovery" not in payload
        assert record["failed"] == ["apply_failed"]
    else:
        assert (
            payload["tc_qdisc"]["mutation_state"]
            == payload["mutation_state"]
            == "unknown"
        )
        assert payload["diagnostics"]["exit_code"] == exit_code
        assert "verify_host_tuning" in " ".join(payload["recovery"]["steps"])
        assert record["failed"] == ["mutation_state:unknown"]
        assert (
            fields[contract_field(host)]["interfaces"][iface]["apply_state"]
            == "awaiting_proof"
        )


@pytest.mark.parametrize("exit_code", [-9, 2])
async def test_bulk_channel_exit_classification(qdisc_ticket, exit_code: int) -> None:
    from agents.provisioning.host_state import evidence_field

    handlers, ssh, pair, fields = qdisc_ticket
    ssh._results["ethtool -l"] = SSHResult(stdout=ETHTOOL_L_ONE_QUEUE)
    ssh._results["ethtool -L"] = SSHResult(exit_code=exit_code, stdout="driver error")
    response = await handlers["tune_hosts"](
        targets=[{**pair, "channels": 4, "congestion_control": "cubic"}]
    )
    result = response["results"][pair["host"]]
    assert result["status"] == "error"
    nic = result["steps"][0]["tune_nic"]
    assert (nic.get("mutation_state") == "unknown") == (exit_code < 0)
    assert any(c["command"].startswith("sysctl -w") for c in ssh.calls) == (
        exit_code == 2
    )
    (record,) = fields[evidence_field(pair["host"], pair["interface"])]["records"]
    assert ("mutation_state:unknown" in record["failed"]) == (exit_code < 0)


@pytest.mark.parametrize("failure", ["timeout", "cancelled", "lost", "not_dispatched"])
async def test_bulk_dispatch_exception(qdisc_ticket, monkeypatch, failure: str) -> None:
    from unittest.mock import Mock

    from agents.provisioning.host_state import evidence_field
    from providers import ssh as transport
    from providers.tracing import LifecycleState, new_trace_context

    handlers, ssh, pair, fields = qdisc_ticket
    recorder = Mock()
    executor = transport.SSHExecutor(
        trace_context=new_trace_context(ticket_id="PERF-TEST"), trace_recorder=recorder
    )
    monkeypatch.setattr(executor, "_ssh_args", lambda *a, **kw: ["sh", "-c", "cat"])

    async def disconnect(*args: object) -> None:
        raise {
            "timeout": TimeoutError,
            "cancelled": asyncio.CancelledError,
            "lost": ConnectionError,
        }[failure]("interrupted")

    if failure == "not_dispatched":
        monkeypatch.setattr(
            transport.subprocess, "Popen", Mock(side_effect=OSError("no ssh"))
        )
    else:
        monkeypatch.setattr(transport, "_capture_command", disconnect)
    writes = []
    run = ssh.run

    async def dispatch(host: str, command: str, **kwargs) -> SSHResult:
        if kwargs.get("guard_dispatch"):
            writes.append(command)
            return await executor.run(host, command, **kwargs)
        return await run(host, command, **kwargs)

    monkeypatch.setattr(ssh, "run", dispatch)
    request = handlers["tune_hosts"](targets=[{**pair, "rmem_max": 4096, "mtu": 9000}])
    dispatched = failure != "not_dispatched"
    if failure == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await request
    else:
        response = await request
        payload = response["results"][pair["host"]]["steps"][0]["tune_tcp"]
        assert payload["mutation_state"] == (
            "unknown" if dispatched else "not_dispatched"
        )
        diagnostics = payload["diagnostics"]
        if dispatched:
            assert diagnostics["exit_code"] == (-1 if failure == "timeout" else None)
            assert (
                "timed out" in diagnostics["stderr"]
                if failure == "timeout"
                else diagnostics["stderr"] == "interrupted"
            )
        else:
            assert diagnostics["error"] == "no ssh"
    assert len(writes) == 1 and writes[0].startswith("sysctl -w")
    events = [call.args[0] for call in recorder.record_critical.call_args_list]
    assert [event.lifecycle.state for event in events] == [
        LifecycleState.REQUESTED,
        *([LifecycleState.LAUNCHED] if dispatched else []),
        {
            "timeout": LifecycleState.TIMED_OUT,
            "cancelled": LifecycleState.CANCELLED,
        }.get(failure, LifecycleState.FAILED),
    ]
    assert events[-1].attributes.get("mutation_state") == (
        "unknown" if dispatched else None
    )
    (record,) = fields[evidence_field(pair["host"], pair["interface"])]["records"]
    assert record["failed"] == [
        "mutation_state:unknown" if dispatched else "apply_failed"
    ]
