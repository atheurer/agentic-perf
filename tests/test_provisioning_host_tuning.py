"""Tests for host tuning MCP tools: tune_nic, tune_tcp, pin_irq, verify_host_tuning."""

from __future__ import annotations

import asyncio
import inspect
import json
import shlex
import subprocess
from pathlib import Path
from typing import get_type_hints

import pytest

from agents.ethtool import encode_cpu_mask, parse_ethtool_coalesce, parse_tc_qdisc
from agents.provisioning.server import (
    _awk_regex_escape,
    _device_path,
    _free_mq_handle,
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


def make_handlers(ssh: MockSSHExecutor):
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

        assert commands_run.index(
            "tc qdisc show dev eno16695np0 2>&1"
        ) < commands_run.index("sysctl -w net.core.default_qdisc=fq 2>&1")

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
        assert f"unsupported requested qdisc {kind!r}" in result["tc_qdisc"]["error"]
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
        assert f"unsupported requested qdisc {kind!r}" in result["errors"][0]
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
        show = "tc qdisc show dev eth0 2>&1"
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
                "new_kind root has child qdiscs; replacing it requires preserve_multiqueue=False",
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
        assert [call["command"] for call in ssh.calls] == [
            "tc qdisc show dev eth0 2>&1"
        ]

    async def test_explicitly_replace_protected_root(self) -> None:
        show = "tc qdisc show dev eth0 2>&1"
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
        assert probes == [("tc class show dev eth0 2>&1", False)]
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
        show = "tc qdisc show dev eth0 2>&1"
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
            assert tc["root_recreation_readback"] == (
                "tc qdisc readback failed: still disconnected"
                if failure == "readback_failed"
                else snapshot[:500]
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
        show = "tc qdisc show dev eth0 2>&1"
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
        show = "tc qdisc show dev eth0 2>&1"
        reads = iter([TC_MQ_HANDLES, *post_nic])
        final = TC_MQ_HANDLES.replace("fq_codel", "fq")
        calls = []

        async def run(host: str, command: str, **kwargs: object) -> SSHResult:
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
            ["ethtool -l eth0 2>&1", "ethtool -L eth0 combined 2 2>&1"]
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
        host = result["results"]["sut"]
        assert host["status"] == "error"
        assert host["errors"] == ["host-level qdisc verification requires an interface"]
        assert host["steps"] == []
        assert not ssh.calls

    async def test_tune_hosts_preflights_kind_before_tuning_nic(self) -> None:
        ssh = MockSSHExecutor()
        result = await make_handlers(ssh)["tune_hosts"](
            targets=[
                {"host": "sut", "interface": "eth0", "channels": 2, "qdisc": "htb"}
            ]
        )
        host = result["results"]["sut"]
        assert host["status"] == "error"
        assert "unsupported requested qdisc 'htb'" in host["errors"][0]
        assert host["steps"] == []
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
        show = "tc qdisc show dev eth0 2>&1"
        channels = "ethtool -l eth0 2>&1"
        resize = "ethtool -L eth0 combined 4 2>&1"
        queues = {f"8001:{i}": "fq_codel" for i in range(1, initial_queues + 1)}
        commands = []

        async def run(
            host: str, command: str, timeout: int = 300, **kwargs: object
        ) -> SSHResult:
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
        ssh = MockSSHExecutor(results={"tc qdisc show": SSHResult(stdout=layout)})
        result = await make_handlers(ssh)["tune_hosts"](
            targets=[
                {
                    "host": "sut",
                    "interface": "eth0",
                    "qdisc": "fq",
                    "irq_cpus": [1],
                    "xps": [],
                    "mtu": 9000,
                    "disable_firewall": True,
                    **nic_options,
                },
                {"host": "peer"},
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
        assert [call["command"] for call in ssh.calls] == [
            "tc qdisc show dev eth0 2>&1"
        ]

    @pytest.mark.parametrize("entry", ["tune_tcp", "tune_hosts"])
    async def test_ignores_preserve_without_qdisc(self, entry: str) -> None:
        ssh = MockSSHExecutor()
        target = {"host": "sut", "preserve_multiqueue": "unused"}
        args = {"targets": [target]} if entry == "tune_hosts" else target
        result = await make_handlers(ssh)[entry](**args)
        host = result["results"]["sut"] if entry == "tune_hosts" else result
        assert host["status"] == "ok"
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
        host = result["results"]["sut"]
        assert host["status"] == "error"
        assert host["host"] == "sut"
        assert host["steps"] == []
        assert f"preserve_multiqueue value {value!r}" in host["errors"][0]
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
            "tc qdisc show dev eth0 2>&1",
            "tc qdisc replace dev eth0 parent 8001:1 fq 2>&1",
            "tc qdisc replace dev eth0 parent 8001:2 fq 2>&1",
            "tc qdisc show dev eth0 2>&1",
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

        ssh = MockSSHExecutor()
        ssh.run = tracking_run  # type: ignore[method-assign]
        handlers = make_handlers(ssh)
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

        ssh = MockSSHExecutor()
        ssh.run = tracking_run  # type: ignore[method-assign]
        handlers = make_handlers(ssh)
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

        ssh = MockSSHExecutor()
        ssh.run = tracking_run  # type: ignore[method-assign]
        handlers = make_handlers(ssh)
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

        ssh = MockSSHExecutor()
        ssh.run = tracking_run  # type: ignore[method-assign]
        handlers = make_handlers(ssh)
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

        ssh = MockSSHExecutor()
        ssh.run = tracking_run  # type: ignore[method-assign]
        handlers = make_handlers(ssh)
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

        ssh = MockSSHExecutor()
        ssh.run = tracking_run  # type: ignore[method-assign]
        handlers = make_handlers(ssh)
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

        ssh = MockSSHExecutor()
        ssh.run = tracking_run  # type: ignore[method-assign]
        handlers = make_handlers(ssh)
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

        ssh = MockSSHExecutor()
        ssh.run = tracking_run  # type: ignore[method-assign]
        handlers = make_handlers(ssh)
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

        ssh = MockSSHExecutor()
        ssh.run = tracking_run  # type: ignore[method-assign]
        handlers = make_handlers(ssh)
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
            if "IRQBALANCE_BANNED_CPUS" in command:
                return SSHResult(stdout="")
            if JSON_IRQ_AFFINITY_READBACK in command:
                cpu = "2" if "/407/" in command else "3"
                return SSHResult(stdout=_affinity_readback(cpu))
            return SSHResult(stdout="", exit_code=0)

        ssh = MockSSHExecutor()
        ssh.run = tracking_run  # type: ignore[method-assign]
        handlers = make_handlers(ssh)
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

        ssh = MockSSHExecutor()
        ssh.run = tracking_run  # type: ignore[method-assign]
        handlers = make_handlers(ssh)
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

        ssh = MockSSHExecutor()
        ssh.run = tracking_run  # type: ignore[method-assign]
        handlers = make_handlers(ssh)
        result = await handlers["pin_irq"](
            host="10.0.0.1", interface="eno16695np0", cpus=[192, 193]
        )
        assert result["status"] == "ok"
        assert result["requested_cpus"] == [192, 193]
        assert result["applied_cpus"] == [192, 193]

    @pytest.mark.asyncio
    async def test_errors_when_requested_cpu_set_not_fully_applied(self):
        """Issue #1449: an explicit CPU list is a contract. If the device
        exposes fewer IRQs than requested CPUs, the applied set cannot equal
        the request and pin_irq must report an error instead of silently
        pinning a subset."""
        ssh = MockSSHExecutor(
            results={
                "msi_irqs": SSHResult(stdout="407\n408\n"),
                "smp_affinity_list": SSHResult(
                    stdout=_affinity_readback("192"), exit_code=0
                ),
                "base64": SSHResult(stdout="407 408"),
            }
        )

        async def tracking_run(
            host: str, command: str, timeout: int = 300, *, mutating: bool | None = None
        ) -> SSHResult:
            if "msi_irqs" in command:
                return SSHResult(stdout="407\n408\n")
            if "base64" in command:
                return SSHResult(stdout="407 408")
            if JSON_IRQ_AFFINITY_READBACK in command:
                cpu = 192 if "/proc/irq/407/" in command else 193
                return SSHResult(stdout=_affinity_readback(str(cpu)))
            return SSHResult(stdout="", exit_code=0)

        ssh.run = tracking_run  # type: ignore[method-assign]
        handlers = make_handlers(ssh)
        result = await handlers["pin_irq"](
            host="10.0.0.1", interface="eno16695np0", cpus=[192, 193, 194]
        )
        assert result["status"] == "error"
        assert result["applied_cpus"] == [192, 193]
        assert any("does not equal requested" in e for e in result["errors"])
        assert any("194" in e for e in result["errors"])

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

        ssh = MockSSHExecutor()
        ssh.run = tracking_run  # type: ignore[method-assign]
        handlers = make_handlers(ssh)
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
        # Stale config-file ban entries from older runs must be scrubbed.
        assert any(
            "IRQBALANCE_BANNED_INTERRUPTS" in c and "sed" in c for c in commands_run
        )

    @pytest.mark.asyncio
    async def test_reset_clears_banned_cpus_when_given(self):
        async def tracking_run(
            host: str, command: str, timeout: int = 300, *, mutating: bool | None = None
        ) -> SSHResult:
            if "msi_irqs" in command:
                return SSHResult(stdout="407\n")
            if "IRQBALANCE_BANNED_CPUS" in command:
                return SSHResult(stdout='IRQBALANCE_BANNED_CPUS="0xc"')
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
        assert any("IRQBALANCE_BANNED_CPUS cleared" in a for a in result["applied"])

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

        ssh = MockSSHExecutor()
        ssh.run = tracking_run  # type: ignore[method-assign]
        handlers = make_handlers(ssh)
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


# ---------------------------------------------------------------------------
# Extended verify_host_tuning checks (#1371, #1445, #1446, #1447)
# ---------------------------------------------------------------------------


class TestVerifyExtended:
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
    async def test_xps_partial_malformed_readback_surfaces_warning(self):
        ssh = self._base(
            {
                "for d in": SSHResult(stdout=_xps_readback({0: [192]}) + "not-json\n"),
                "cat /sys/devices/system/cpu/possible": SSHResult(stdout="0-767"),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["verify_host_tuning"](
            host="10.0.0.1",
            interface="eno16695np0",
            expected={"xps": [{"queue": 0, "cpus": [192]}]},
        )
        assert result["checks"]["xps"]["ok"] is True
        assert result["checks"]["xps"]["malformed_lines"] == 1
        assert result["all_ok"] is True
        assert any("1 malformed xps readback line" in w for w in result["warnings"])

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
