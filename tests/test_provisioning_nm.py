"""Tests for NetworkManager provisioning tools."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.conftest import MockSSHExecutor, SSHResult, make_provisioning_handlers


def make_handlers(ssh: MockSSHExecutor):
    return make_provisioning_handlers(ssh)


def _b64(value: str) -> str:
    import base64

    return base64.b64encode(value.encode()).decode()


LEASE = "dhcp_lease_time = 60 | ip_address = 192.0.2.10 | subnet_mask = 255.255.255.0"


def address_record(
    lifetime: str, address: str = "192.0.2.10", flags: str = "dynamic"
) -> str:
    return f"    inet {address}/24 scope global {flags} eno1\n       valid_lft {lifetime} preferred_lft 30sec\n"


def addr_result(interface: str, stdout: str) -> SSHResult:
    return SSHResult(stdout=f"2: {interface}: <UP> mtu 1500 state UP\n" + stdout)


def dhcp_stdout(
    conn: str,
    uuid: str,
    method: str,
    lease: str,
    life: str | None,
    *,
    device: str = "eno1",
    conn_rc: int = 0,
    uuid_rc: int = 0,
    method_rc: int = 0,
    lease_rc: int = 0,
    life_rc: int = 0,
) -> str:
    """Build the base64-framed DHCP probe output the tool parses."""
    life_text = "" if life is None else addr_result(device, life).stdout
    return (
        f"CONN {conn_rc} 0 {_b64(conn)}\n"
        f"UUID {uuid_rc} 0 {_b64(uuid)}\n"
        f"METHOD {method_rc} 0 {_b64(method)}\n"
        f"LEASE {lease_rc} 0 {_b64(lease)}\n"
        f"LIFE {life_rc} 0 {_b64(life_text)}\n"
        "DONE\n"
    )


# ---------------------------------------------------------------------------
# nm_set_mtu
# ---------------------------------------------------------------------------


class TestNmSetMtu:
    @pytest.mark.asyncio
    async def test_sets_mtu_via_nmcli(self):
        commands = []

        async def tracking_run(
            host: str, command: str, timeout: int = 300, *, mutating: bool | None = None
        ) -> SSHResult:
            commands.append(command)
            if "ip link show" in command and "grep" in command:
                # before: 1500, after: 9000
                call_n = sum(1 for c in commands if "ip link show" in c and "grep" in c)
                return SSHResult(stdout=f"mtu {1500 if call_n == 1 else 9000}")
            if "nmcli connection show --active" in command:
                return SSHResult(stdout="eno16695np0:eno16695np0")
            return SSHResult(stdout="", exit_code=0)

        ssh = MockSSHExecutor()
        ssh.run = tracking_run  # type: ignore[method-assign]
        handlers = make_handlers(ssh)
        result = await handlers["nm_set_mtu"](
            host="10.0.0.1", interface="eno16695np0", mtu=9000
        )
        assert result["status"] == "ok"
        assert result["ok"] is True
        assert any("802-3-ethernet.mtu 9000" in c for c in commands)
        assert any("nmcli connection up" in c for c in commands)

    @pytest.mark.asyncio
    async def test_returns_error_on_nmcli_failure(self):
        ssh = MockSSHExecutor(
            results={
                "nmcli connection show --active": SSHResult(
                    stdout="eno16695np0:eno16695np0"
                ),
                "nmcli connection modify": SSHResult(
                    stdout="Error: unknown connection", exit_code=1
                ),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["nm_set_mtu"](
            host="10.0.0.1", interface="eno16695np0", mtu=9000
        )
        assert result["status"] == "error"


# ---------------------------------------------------------------------------
# nm_set_ip
# ---------------------------------------------------------------------------


class TestNmSetIp:
    @pytest.mark.asyncio
    async def test_sets_static_ip(self):
        commands = []

        async def tracking_run(
            host: str, command: str, timeout: int = 300, *, mutating: bool | None = None
        ) -> SSHResult:
            commands.append(command)
            if "ip addr show" in command:
                return SSHResult(
                    stdout="    inet 172.16.0.1/24 brd 172.16.0.255 scope global eno16695np0"
                )
            if "nmcli connection show --active" in command:
                return SSHResult(stdout="eno16695np0:eno16695np0")
            return SSHResult(stdout="", exit_code=0)

        ssh = MockSSHExecutor()
        ssh.run = tracking_run  # type: ignore[method-assign]
        handlers = make_handlers(ssh)
        result = await handlers["nm_set_ip"](
            host="10.0.0.1",
            interface="eno16695np0",
            ip_cidr="172.16.0.1/24",
        )
        assert result["status"] == "ok"
        assert "172.16.0.1" in result["live_addresses"]
        assert any("ipv4.method manual" in c for c in commands)
        assert any("172.16.0.1/24" in c for c in commands)
        assert any("nmcli connection up" in c for c in commands)

    @pytest.mark.asyncio
    async def test_sets_gateway_and_dns_when_provided(self):
        commands = []

        async def tracking_run(
            host: str, command: str, timeout: int = 300, *, mutating: bool | None = None
        ) -> SSHResult:
            commands.append(command)
            if "nmcli connection show --active" in command:
                return SSHResult(stdout="eno16695np0:eno16695np0")
            return SSHResult(stdout="", exit_code=0)

        ssh = MockSSHExecutor()
        ssh.run = tracking_run  # type: ignore[method-assign]
        handlers = make_handlers(ssh)
        await handlers["nm_set_ip"](
            host="10.0.0.1",
            interface="eno16695np0",
            ip_cidr="172.16.0.1/24",
            gateway="172.16.0.254",
            dns="8.8.8.8",
        )
        assert any("ipv4.gateway" in c and "172.16.0.254" in c for c in commands)
        assert any("ipv4.dns" in c and "8.8.8.8" in c for c in commands)


# ---------------------------------------------------------------------------
# nm_set_dhcp
# ---------------------------------------------------------------------------


class TestNmSetDhcp:
    @pytest.mark.asyncio
    async def test_switches_to_dhcp(self):
        commands = []

        async def tracking_run(
            host: str, command: str, timeout: int = 300, *, mutating: bool | None = None
        ) -> SSHResult:
            commands.append(command)
            if "nmcli connection show --active" in command:
                return SSHResult(stdout="eno16695np0:eno16695np0")
            return SSHResult(stdout="", exit_code=0)

        ssh = MockSSHExecutor()
        ssh.run = tracking_run  # type: ignore[method-assign]
        handlers = make_handlers(ssh)
        result = await handlers["nm_set_dhcp"](host="10.0.0.1", interface="eno16695np0")
        assert result["status"] == "ok"
        assert any("ipv4.method auto" in c for c in commands)


# ---------------------------------------------------------------------------
# nm_show_connection
# ---------------------------------------------------------------------------


class TestNmShowConnection:
    @pytest.mark.asyncio
    async def test_returns_profile_and_live_state(self):
        async def tracking_run(
            host: str, command: str, timeout: int = 300, *, mutating: bool | None = None
        ) -> SSHResult:
            if "--active" in command:
                return SSHResult(stdout="eno16695np0:eno16695np0")
            if "nmcli connection show" in command:
                return SSHResult(
                    stdout="ipv4.method: manual\nipv4.addresses: 172.16.0.1/24\n802-3-ethernet.mtu: 9000"
                )
            if "ip link show" in command:
                return SSHResult(stdout="mtu 9000")
            if "ip addr show" in command:
                return SSHResult(stdout="    inet 172.16.0.1/24")
            return SSHResult(stdout="", exit_code=0)

        ssh = MockSSHExecutor()
        ssh.run = tracking_run  # type: ignore[method-assign]
        handlers = make_handlers(ssh)
        result = await handlers["nm_show_connection"](
            host="10.0.0.1", interface="eno16695np0"
        )
        assert "9000" in result["profile"] or "9000" in result["live"]
        assert "eno16695np0" in result["connection"]


# ---------------------------------------------------------------------------
# nm_verify_interface
# ---------------------------------------------------------------------------


class TestNmVerifyInterface:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("interface", "header", "primary"),
        [
            ("up", "up", "up"),
            ("down", "down", "down"),
            ("type", "type", "type"),
            ("eth0.100", "eth0.100@eth0", "eth0.100"),
            ("eno1@if3", "eno1@if3", "eno1"),
            ("enp5s0", "eno1@if3", "eno1"),
        ],
    )
    async def test_device_selector_and_identity(
        self, interface: str, header: str, primary: str
    ) -> None:
        link = f"2: {header}: <UP> mtu 1500 state UP\n"
        selector = interface.partition("@")[0]
        if selector != primary:
            link += f"    altname {selector}\n"
        ssh = MockSSHExecutor(
            results={
                f"ip link show dev {selector} ": SSHResult(stdout=link),
                f"ip addr show dev {primary} ": addr_result(
                    primary, address_record("60sec")
                ),
                "command -v nmcli": SSHResult(
                    stdout=dhcp_stdout(
                        "profile",
                        "1b2c3d4e-5f60-4a7b-8c9d-0e1f2a3b4c5d",
                        "auto",
                        LEASE,
                        address_record("60sec"),
                        device=primary,
                    )
                ),
            }
        )
        result = await make_handlers(ssh)["nm_verify_interface"](
            host="host", interface=interface, expected_dhcp=True
        )
        assert result["all_ok"] is True
        assert f"ip -4 addr show dev {primary} " in ssh.calls[-1]["command"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("probe", "rc", "name", "check"),
        [
            ("link", 1, "eno1", "state"),
            ("link", 0, "other", "state"),
            ("addr", 1, "eno1", "ip"),
            ("addr", 0, "other", "ip"),
            ("life", 0, "other", "dhcp"),
        ],
    )
    async def test_failed_or_wrong_device_output(
        self, probe: str, rc: int, name: str, check: str
    ) -> None:
        ssh = MockSSHExecutor(
            results={
                "ip link show dev eno1": SSHResult(
                    stdout=addr_result(name if probe == "link" else "eno1", "").stdout,
                    exit_code=rc if probe == "link" else 0,
                ),
                "ip addr show dev eno1": SSHResult(
                    stdout=addr_result(
                        name if probe == "addr" else "eno1", address_record("60sec")
                    ).stdout,
                    exit_code=rc if probe == "addr" else 0,
                ),
                "command -v nmcli": SSHResult(
                    stdout=dhcp_stdout(
                        "profile",
                        "1b2c3d4e-5f60-4a7b-8c9d-0e1f2a3b4c5d",
                        "auto",
                        LEASE,
                        address_record("60sec"),
                        device=name if probe == "life" else "eno1",
                    )
                ),
            }
        )
        result = await make_handlers(ssh)["nm_verify_interface"](
            host="host", interface="eno1", expected_dhcp=True
        )
        assert result["all_ok"] is False
        assert result["checks"][check]["ok"] is False

    @pytest.mark.asyncio
    async def test_correct_mtu_and_ip(self):
        ssh = MockSSHExecutor(
            results={
                "ip link show": SSHResult(
                    stdout="4: eno16695np0: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 9000 qdisc fq state UP"
                ),
                "ip addr show": addr_result(
                    "eno16695np0",
                    stdout="    inet 172.16.0.1/24 brd 172.16.0.255 scope global eno16695np0\n",
                ),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["nm_verify_interface"](
            host="10.0.0.1",
            interface="eno16695np0",
            expected_mtu=9000,
            expected_ip="172.16.0.1",
        )
        assert result["all_ok"] is True
        assert result["checks"]["mtu"]["ok"] is True
        assert result["checks"]["ip"]["ok"] is True
        assert result["checks"]["state"]["ok"] is True

    @pytest.mark.asyncio
    async def test_wrong_mtu_detected(self):
        ssh = MockSSHExecutor(
            results={
                "ip link show": SSHResult(
                    stdout="4: eno16695np0: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 qdisc fq state UP"
                ),
                "ip addr show": addr_result(
                    "eno16695np0", stdout="    inet 172.16.0.1/24\n"
                ),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["nm_verify_interface"](
            host="10.0.0.1",
            interface="eno16695np0",
            expected_mtu=9000,
        )
        assert result["all_ok"] is False
        assert result["checks"]["mtu"]["ok"] is False
        assert result["checks"]["mtu"]["actual"] == 1500

    @pytest.mark.asyncio
    async def test_ip_prefix_mismatch_detected(self):
        ssh = MockSSHExecutor(
            results={
                "ip link show": SSHResult(
                    stdout="4: eno16695np0: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 qdisc fq state UP"
                ),
                "ip addr show": addr_result(
                    "eno16695np0", stdout="    inet 172.16.0.1/32\n"
                ),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["nm_verify_interface"](
            host="10.0.0.1",
            interface="eno16695np0",
            expected_ip="172.16.0.1/24",
        )
        assert result["all_ok"] is False
        assert result["checks"]["ip"]["actual"] == ["172.16.0.1"]
        assert result["checks"]["ip"]["actual_interfaces"] == ["172.16.0.1/32"]
        assert result["checks"]["ip"]["ok"] is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("expected_ip", "expected_ok"),
        [
            ("192.0.2.9/32", False),
            ("192.0.2.9/24", False),
            ("192.0.2.9", True),
        ],
    )
    async def test_point_to_point_bare_address_has_no_local_prefix(
        self, expected_ip, expected_ok
    ):
        ssh = MockSSHExecutor(
            results={
                "ip link show": SSHResult(
                    stdout="4: tun0: <POINTOPOINT,UP,LOWER_UP> mtu 1500 state UP"
                ),
                "ip addr show": addr_result(
                    "tun0",
                    stdout="    inet 192.0.2.9 peer 192.0.2.10/24 scope global tun0\n",
                ),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["nm_verify_interface"](
            host="10.0.0.1",
            interface="tun0",
            expected_ip=expected_ip,
        )

        assert result["all_ok"] is expected_ok
        assert result["checks"]["ip"] == {
            "actual": ["192.0.2.9"],
            "actual_interfaces": ["192.0.2.9"],
            "expected": expected_ip,
            "status": "checked",
            "ok": expected_ok,
        }

    @pytest.mark.asyncio
    async def test_multiple_live_addresses_match_any_interface(self):
        ssh = MockSSHExecutor(
            results={
                "ip link show": SSHResult(
                    stdout="4: eno16695np0: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 state UP"
                ),
                "ip addr show": addr_result(
                    "eno16695np0",
                    stdout="    inet 172.16.0.1/32 scope global eno16695np0\n"
                    "    inet 172.16.0.1/24 scope global secondary eno16695np0\n",
                ),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["nm_verify_interface"](
            host="10.0.0.1",
            interface="eno16695np0",
            expected_ip="172.16.0.1/24",
        )

        assert result["all_ok"] is True
        assert result["checks"]["ip"]["actual_interfaces"] == [
            "172.16.0.1/32",
            "172.16.0.1/24",
        ]
        assert result["checks"]["ip"]["ok"] is True

    @pytest.mark.asyncio
    async def test_malformed_cidr_expectation_fails_closed(self):
        ssh = MockSSHExecutor(
            results={
                "ip link show": SSHResult(
                    stdout="4: eno16695np0: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 state UP"
                ),
                "ip addr show": addr_result(
                    "eno16695np0", stdout="    inet 172.16.0.1/24\n"
                ),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["nm_verify_interface"](
            host="10.0.0.1",
            interface="eno16695np0",
            expected_ip="172.16.0.1/33",
        )

        assert result["all_ok"] is False
        assert result["checks"]["ip"]["ok"] is False

    @pytest.mark.asyncio
    async def test_interface_down_detected(self):
        ssh = MockSSHExecutor(
            results={
                "ip link show": SSHResult(
                    stdout="4: eno16695np0: <BROADCAST,MULTICAST> mtu 1500 qdisc fq state DOWN"
                ),
                "ip addr show": addr_result("eno16695np0", stdout=""),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["nm_verify_interface"](
            host="10.0.0.1", interface="eno16695np0"
        )
        assert result["checks"]["state"]["ok"] is False
        assert result["all_ok"] is False

    @pytest.mark.asyncio
    async def test_no_expected_values_still_checks_state(self):
        ssh = MockSSHExecutor(
            results={
                "ip link show": SSHResult(
                    stdout="4: eno16695np0: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 9000 qdisc fq state UP"
                ),
                "ip addr show": addr_result(
                    "eno16695np0", stdout="    inet 172.16.0.1/24\n"
                ),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["nm_verify_interface"](
            host="10.0.0.1", interface="eno16695np0"
        )
        assert result["checks"]["state"]["ok"] is True
        assert result["all_ok"] is True


class TestNmVerifyInterfaceDhcp:
    """Regression tests for #1375: DHCP verification cannot pass without
    an acquired DHCP4 lease, and an unasserted address check is labeled
    as not requested rather than silently passing."""

    @pytest.mark.asyncio
    async def test_dhcp_passes_with_auto_method_and_lease(self):
        ssh = MockSSHExecutor(
            results={
                "ip link show": SSHResult(
                    stdout="2: eno1: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 state UP"
                ),
                "ip addr show": addr_result(
                    "eno1",
                    stdout=(
                        "    inet 192.0.2.10/24 brd 192.0.2.255 scope global "
                        "dynamic eno1\n       valid_lft 60sec preferred_lft 60sec\n"
                    ),
                ),
                "command -v nmcli": SSHResult(
                    stdout=dhcp_stdout(
                        "Wired connection 1",
                        "1b2c3d4e-5f60-4a7b-8c9d-0e1f2a3b4c5d",
                        "auto",
                        LEASE,
                        address_record("60sec"),
                    )
                ),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["nm_verify_interface"](
            host="10.0.0.1",
            interface="eno1",
            expected_dhcp=True,
        )
        assert result["all_ok"] is True
        assert result["checks"]["dhcp"] == {
            "connection": "Wired connection 1",
            "connection_uuid": "1b2c3d4e-5f60-4a7b-8c9d-0e1f2a3b4c5d",
            "ipv4_method": "auto",
            "dhcp4_lease": True,
            "lease_details": {
                "ip_address": "192.0.2.10",
                "subnet_mask": "255.255.255.0",
                "prefix_length": 24,
                "dhcp_lease_time": "60",
                "infinite": False,
            },
            "matched_live_address": {
                "address": "192.0.2.10/24",
                "peer": None,
                "valid_lft": "60sec",
                "dynamic": True,
            },
            "dynamic_address": True,
            "error": None,
            "expected": "auto method with acquired DHCP4 lease and matching live address",
            "ok": True,
        }
        assert result["checks"]["ip"]["status"] == "checked"
        assert result["checks"]["ip"]["ok"] is True

    @pytest.mark.asyncio
    async def test_up_interface_without_address_fails_dhcp(self):
        """The headline bug: an UP interface with no IPv4 address (no lease
        acquired) must not pass DHCP verification."""
        ssh = MockSSHExecutor(
            results={
                "ip link show": SSHResult(
                    stdout="2: eno1: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 state UP"
                ),
                "ip addr show": addr_result("eno1", stdout=""),
                "command -v nmcli": SSHResult(
                    stdout=dhcp_stdout(
                        "Wired connection 1",
                        "1b2c3d4e-5f60-4a7b-8c9d-0e1f2a3b4c5d",
                        "auto",
                        "",
                        "",
                    )
                ),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["nm_verify_interface"](
            host="10.0.0.1",
            interface="eno1",
            expected_dhcp=True,
        )
        assert result["all_ok"] is False
        # Both the ip check (no live address) and the dhcp check (no lease)
        # must fail.
        assert result["checks"]["ip"]["ok"] is False
        assert result["checks"]["dhcp"]["ok"] is False
        assert result["checks"]["dhcp"]["dhcp4_lease"] is False

    @pytest.mark.asyncio
    async def test_manual_method_with_live_address_fails_dhcp(self):
        """A live address plus a non-auto profile is not a DHCP lease."""
        ssh = MockSSHExecutor(
            results={
                "ip link show": SSHResult(
                    stdout="2: eno1: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 state UP"
                ),
                "ip addr show": addr_result(
                    "eno1", stdout="    inet 192.0.2.10/24 scope global eno1\n"
                ),
                "command -v nmcli": SSHResult(
                    stdout=dhcp_stdout(
                        "static-profile",
                        "1b2c3d4e-5f60-4a7b-8c9d-0e1f2a3b4c5d",
                        "manual",
                        LEASE,
                        address_record("60sec"),
                    )
                ),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["nm_verify_interface"](
            host="10.0.0.1",
            interface="eno1",
            expected_dhcp=True,
        )
        assert result["all_ok"] is False
        assert result["checks"]["dhcp"]["ipv4_method"] == "manual"
        assert result["checks"]["dhcp"]["error"] == "ipv4.method is manual, not auto"
        assert result["checks"]["dhcp"]["ok"] is False

    @pytest.mark.asyncio
    async def test_auto_method_without_lease_fails_dhcp(self):
        """ipv4.method=auto alone proves nothing — a stale or manually added
        address can coexist with an auto profile. The nmcli DHCP4 state must
        be non-empty for the check to pass."""
        ssh = MockSSHExecutor(
            results={
                "ip link show": SSHResult(
                    stdout="2: eno1: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 state UP"
                ),
                "ip addr show": addr_result(
                    "eno1", stdout="    inet 192.0.2.10/24 scope global eno1\n"
                ),
                "command -v nmcli": SSHResult(
                    stdout=dhcp_stdout(
                        "Wired connection 1",
                        "1b2c3d4e-5f60-4a7b-8c9d-0e1f2a3b4c5d",
                        "auto",
                        "",
                        "",
                    )
                ),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["nm_verify_interface"](
            host="10.0.0.1",
            interface="eno1",
            expected_dhcp=True,
        )
        assert result["all_ok"] is False
        assert result["checks"]["dhcp"]["ok"] is False
        assert result["checks"]["dhcp"]["dhcp4_lease"] is False

    @pytest.mark.asyncio
    async def test_missing_nmcli_is_an_error_not_a_silent_no_lease(self):
        """N2/N5: a broken or missing nmcli must surface as an explicit
        error field, not read as 'no lease'."""
        ssh = MockSSHExecutor(
            results={
                "ip link show": SSHResult(
                    stdout="2: eno1: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 state UP"
                ),
                "ip addr show": addr_result(
                    "eno1", stdout="    inet 192.0.2.10/24 scope global dynamic eno1\n"
                ),
                "command -v nmcli": SSHResult(stdout="NMCLI_UNAVAILABLE\nDONE\n"),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["nm_verify_interface"](
            host="10.0.0.1",
            interface="eno1",
            expected_dhcp=True,
        )
        assert result["all_ok"] is False
        assert result["checks"]["dhcp"]["ok"] is False
        assert result["checks"]["dhcp"]["error"] == "nmcli is not available on the host"

    @pytest.mark.asyncio
    async def test_nmcli_device_error_is_captured(self):
        ssh = MockSSHExecutor(
            results={
                "ip link show": SSHResult(
                    stdout="2: eno1: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 state UP"
                ),
                "ip addr show": addr_result(
                    "eno1", stdout="    inet 192.0.2.10/24 scope global dynamic eno1\n"
                ),
                "command -v nmcli": SSHResult(
                    stdout=dhcp_stdout(
                        "",
                        "",
                        "",
                        "",
                        "",
                        uuid_rc=10,
                    )
                ),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["nm_verify_interface"](
            host="10.0.0.1",
            interface="eno1",
            expected_dhcp=True,
        )
        assert result["all_ok"] is False
        error = result["checks"]["dhcp"]["error"]
        assert error == "connection UUID probe failed (exit 10)"

    @pytest.mark.asyncio
    async def test_stale_permanent_address_fails_freshness(self):
        """N1: a lease recorded plus a permanent (valid_lft forever) live
        address can be stale client data; it must not pass."""
        ssh = MockSSHExecutor(
            results={
                "ip link show": SSHResult(
                    stdout="2: eno1: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 state UP"
                ),
                "ip addr show": addr_result(
                    "eno1",
                    stdout=(
                        "    inet 192.0.2.10/24 scope global eno1\n"
                        "       valid_lft forever preferred_lft forever\n"
                    ),
                ),
                "command -v nmcli": SSHResult(
                    stdout=dhcp_stdout(
                        "Wired connection 1",
                        "1b2c3d4e-5f60-4a7b-8c9d-0e1f2a3b4c5d",
                        "auto",
                        LEASE,
                        address_record("forever", flags=""),
                    )
                ),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["nm_verify_interface"](
            host="10.0.0.1",
            interface="eno1",
            expected_dhcp=True,
        )
        assert result["all_ok"] is False
        assert result["checks"]["dhcp"]["dhcp4_lease"] is True
        assert result["checks"]["dhcp"]["dynamic_address"] is False
        assert result["checks"]["dhcp"]["ok"] is False

    @pytest.mark.asyncio
    async def test_ipv6_only_address_fails_dhcp(self):
        """N5: an IPv6-only interface has no IPv4 lease to verify."""
        ssh = MockSSHExecutor(
            results={
                "ip link show": SSHResult(
                    stdout="2: eno1: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 state UP"
                ),
                "ip addr show": addr_result(
                    "eno1", stdout="    inet6 2001:db8::1/64 scope global enn1\n"
                ),
                "command -v nmcli": SSHResult(
                    stdout=dhcp_stdout(
                        "Wired connection 1",
                        "1b2c3d4e-5f60-4a7b-8c9d-0e1f2a3b4c5d",
                        "auto",
                        "",
                        "",
                    )
                ),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["nm_verify_interface"](
            host="10.0.0.1",
            interface="eno1",
            expected_dhcp=True,
        )
        assert result["all_ok"] is False
        assert result["checks"]["ip"]["ok"] is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("addr_rc", [0, 1])
    async def test_ip_check_labeled_not_requested_when_unasserted(
        self, addr_rc: int
    ) -> None:
        """Distinguish 'not requested' from a verified address so callers
        cannot accidentally treat an unasserted address as verified."""
        ssh = MockSSHExecutor(
            results={
                "ip link show": SSHResult(
                    stdout="2: eno1: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 9000 state UP"
                ),
                "ip addr show": SSHResult(
                    stdout=addr_result("eno1", "").stdout, exit_code=addr_rc
                ),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["nm_verify_interface"](
            host="10.0.0.1",
            interface="eno1",
            expected_mtu=9000,
        )
        assert result["all_ok"] is True
        assert result["checks"]["mtu"]["ok"] is True
        assert result["checks"]["ip"]["ok"] is True
        assert result["checks"]["ip"]["status"] == "not_requested"
        assert result["checks"]["ip"]["expected"] is None
        # No DHCP check is emitted when it was not requested.
        assert "dhcp" not in result["checks"]

    @pytest.mark.asyncio
    async def test_expected_ip_check_is_labeled_checked(self):
        ssh = MockSSHExecutor(
            results={
                "ip link show": SSHResult(
                    stdout="2: eno1: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 state UP"
                ),
                "ip addr show": addr_result(
                    "eno1", stdout="    inet 192.0.2.10/24 scope global eno1\n"
                ),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["nm_verify_interface"](
            host="10.0.0.1",
            interface="eno1",
            expected_ip="192.0.2.10/24",
        )
        assert result["all_ok"] is True
        assert result["checks"]["ip"]["status"] == "checked"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "interface",
        [
            "eth0; reboot",
            "-brief",
            "",
            "eth0\n",
            "eno1@if3;bad",
            "-brief@if3",
            "eno1@-brief",
        ],
    )
    async def test_invalid_interface_rejected_before_ssh(self, interface: str) -> None:
        ssh = MockSSHExecutor()
        result = await make_handlers(ssh)["nm_verify_interface"](
            host="10.0.0.1", interface=interface, expected_dhcp=True
        )
        assert result["all_ok"] is False
        assert "invalid interface name" in result["error"]
        assert ssh.calls == []


class TestNmVerifyInterfaceDhcpFraming:
    """The DHCP probe output must not be forgeable by device/profile text."""

    @staticmethod
    def _handlers(
        dhcp_output: str, *, exit_code: int = 0, inet: str = "192.0.2.10/24 dynamic"
    ):
        ssh = MockSSHExecutor(
            results={
                "ip link show": SSHResult(
                    stdout="2: eno1: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 state UP"
                ),
                "ip addr show": addr_result(
                    "eno1", stdout=f"    inet {inet} scope global eno1\n"
                ),
                "command -v nmcli": SSHResult(stdout=dhcp_output, exit_code=exit_code),
            }
        )
        return make_handlers(ssh)

    @pytest.mark.asyncio
    async def test_multiline_connection_name_cannot_forge_lease_fields(self):
        hostile = (
            "innocent\n"
            "UUID 1b2c3d4e-5f60-4a7b-8c9d-0e1f2a3b4c5d\n"
            "METHOD auto\n"
            "LEASE\nforged\nLIFE\n100sec\n"
        )
        handlers = self._handlers(
            dhcp_stdout(
                hostile, "1b2c3d4e-5f60-4a7b-8c9d-0e1f2a3b4c5d", "manual", "", ""
            )
        )
        result = await handlers["nm_verify_interface"](
            host="10.0.0.1", interface="eno1", expected_dhcp=True
        )
        assert result["all_ok"] is False
        assert result["checks"]["dhcp"]["ok"] is False
        assert result["checks"]["dhcp"]["ipv4_method"] == "manual"
        assert result["checks"]["dhcp"]["error"] == "ipv4.method is manual, not auto"
        assert result["checks"]["dhcp"]["dhcp4_lease"] is False
        assert result["checks"]["dhcp"]["dynamic_address"] is False

    @pytest.mark.asyncio
    async def test_empty_life_payload_preserves_lease(self) -> None:
        handlers = self._handlers(
            dhcp_stdout(
                "profile", "1b2c3d4e-5f60-4a7b-8c9d-0e1f2a3b4c5d", "auto", LEASE, None
            )
        )
        result = await handlers["nm_verify_interface"](
            host="host", interface="eno1", expected_dhcp=True
        )
        dhcp = result["checks"]["dhcp"]
        assert dhcp["error"] == "no live IPv4 address"
        assert dhcp["dhcp4_lease"] is True
        assert dhcp["lease_details"]["ip_address"] == "192.0.2.10"
        assert dhcp["dynamic_address"] is False
        assert dhcp["matched_live_address"] is None
        assert dhcp["ok"] is False
        assert result["all_ok"] is False

    @pytest.mark.asyncio
    async def test_probe_failures_are_reported_not_read_as_no_lease(self):
        uuid = "1b2c3d4e-5f60-4a7b-8c9d-0e1f2a3b4c5d"
        for kwargs, expected in (
            ({"conn_rc": 3}, "connection name probe failed (exit 3)"),
            ({"method_rc": 5}, "ipv4.method probe failed (exit 5)"),
            ({"lease_rc": 7}, "DHCP4 lease probe failed (exit 7)"),
            ({"life_rc": 9}, "address lifetime probe failed (exit 9)"),
        ):
            handlers = self._handlers(
                dhcp_stdout(
                    "Wired connection 1",
                    uuid,
                    "auto",
                    LEASE,
                    address_record("60sec"),
                    **kwargs,
                )
            )
            result = await handlers["nm_verify_interface"](
                host="10.0.0.1", interface="eno1", expected_dhcp=True
            )
            assert result["all_ok"] is False
            assert result["checks"]["dhcp"]["error"] == expected
            assert result["checks"]["dhcp"]["connection_uuid"] == uuid

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("old", "new", "exit_code", "error"),
        [
            ("DONE\n", "", 0, "malformed DHCP probe output"),
            ("DONE\n", "DONE\nDONE\n", 0, "malformed DHCP probe output"),
            ("CONN ", "DONE\nCONN ", 0, "malformed DHCP probe output"),
            ("DONE\n", "DONE\nCONN 0 0 \n", 0, "malformed DHCP probe output"),
            ("UUID 0", "UUID --1", 0, "malformed DHCP probe output"),
            ("UUID 0", "UUID ０", 0, "malformed DHCP probe output"),
            ("UUID 0 0", "UUID 0 ٢", 0, "malformed DHCP probe output"),
            ("UUID 0 0", "UUID 0 2", 0, "UUID base64 encoding failed (exit 2)"),
            ("DONE", "DONE", 1, "DHCP probe failed (exit 1)"),
        ],
    )
    async def test_invalid_probe(
        self, old: str, new: str, exit_code: int, error: str
    ) -> None:
        frame = dhcp_stdout(
            "profile", "1b2c3d4e-5f60-4a7b-8c9d-0e1f2a3b4c5d", "auto", "lease", "60sec"
        )
        handlers = self._handlers(frame.replace(old, new), exit_code=exit_code)
        result = await handlers["nm_verify_interface"](
            host="10.0.0.1", interface="eno1", expected_dhcp=True
        )
        assert result["all_ok"] is False
        assert result["checks"]["dhcp"]["error"] == error

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("stdout", "rc", "error"),
        [
            ("NMCLI_UNAVAILABLE\nDONE\n\n", 0, "nmcli is not available on the host"),
            ("NMCLI_UNAVAILABLE\n", 0, "malformed DHCP probe output"),
            ("NMCLI_UNAVAILABLE-extra\nDONE\n", 0, "malformed DHCP probe output"),
            ("NMCLI_UNAVAILABLE\nDONE\n", 1, "DHCP probe failed (exit 1)"),
        ],
    )
    async def test_unavailable_requires_exact_response(
        self, stdout: str, rc: int, error: str
    ) -> None:
        handlers = self._handlers(stdout, exit_code=rc)
        result = await handlers["nm_verify_interface"](
            host="10.0.0.1", interface="eno1", expected_dhcp=True
        )
        assert result["checks"]["dhcp"]["error"] == error

    @pytest.mark.asyncio
    async def test_malformed_framing_is_an_explicit_error(self):
        handlers = self._handlers("CONN 0\nnot framed\n")
        result = await handlers["nm_verify_interface"](
            host="10.0.0.1", interface="eno1", expected_dhcp=True
        )
        assert result["all_ok"] is False
        assert result["checks"]["dhcp"]["error"] == "malformed DHCP probe output"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("lifetime", ["0sec", "garbage", "forever", ""])
    async def test_only_a_positive_finite_lifetime_is_a_live_lease(self, lifetime):
        handlers = self._handlers(
            dhcp_stdout(
                "Wired connection 1",
                "1b2c3d4e-5f60-4a7b-8c9d-0e1f2a3b4c5d",
                "auto",
                LEASE,
                address_record(lifetime),
            )
        )
        result = await handlers["nm_verify_interface"](
            host="10.0.0.1", interface="eno1", expected_dhcp=True
        )
        assert result["all_ok"] is False
        assert result["checks"]["dhcp"]["dynamic_address"] is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("lease", "records", "ok"),
        [
            (LEASE, address_record("60sec"), True),
            (LEASE, address_record("59sec"), True),
            (LEASE, address_record("61sec"), False),
            (LEASE, address_record("86400sec"), False),
            (LEASE, address_record("60sec", "192.0.2.11"), False),
            (
                LEASE,
                address_record("forever") + address_record("60sec", "192.0.2.11"),
                False,
            ),
            (
                LEASE,
                address_record("60sec", "192.0.2.11") + address_record("60sec"),
                True,
            ),
            (LEASE, address_record("60sec", flags="secondary"), False),
            ("dhcp_lease_time = 60", address_record("60sec"), False),
            ("ip_address = invalid", address_record("60sec"), False),
            (
                LEASE,
                "    inet6 2001:db8::1/64 scope global dynamic\n       valid_lft 60sec",
                False,
            ),
            (LEASE, address_record("60sec").replace("/24", "/32"), False),
            (
                LEASE,
                address_record("60sec").replace("/24", "/32")
                + address_record("60sec", "192.0.2.11", "secondary dynamic").replace(
                    " eno1", " eno1:1"
                ),
                False,
            ),
            (
                LEASE,
                address_record("60sec", "192.0.2.11")
                + address_record("60sec", flags="secondary dynamic").replace(
                    " eno1", " eno1:1"
                ),
                True,
            ),
            (
                LEASE.replace("60", "INFINITE"),
                address_record("forever", flags=""),
                True,
            ),
            (
                LEASE.replace("60", "4294967295"),
                address_record("forever", flags=""),
                True,
            ),
            (
                LEASE.replace("60", "0XFFFFFFFF"),
                address_record("forever", flags=""),
                True,
            ),
            (
                LEASE.replace("60", "Infinity"),
                address_record("forever", flags=""),
                True,
            ),
            (LEASE.replace("60", "infinite"), address_record("60sec"), False),
            (LEASE.replace("60", "0"), address_record("forever", flags=""), True),
            (LEASE.replace("60", "0"), address_record("60sec"), False),
        ],
    )
    async def test_lease_matches_live_address(
        self, lease: str, records: str, ok: bool
    ) -> None:
        handlers = self._handlers(
            dhcp_stdout(
                "profile",
                "1b2c3d4e-5f60-4a7b-8c9d-0e1f2a3b4c5d",
                "auto",
                lease,
                records,
            )
        )
        result = await handlers["nm_verify_interface"](
            host="10.0.0.1", interface="eno1", expected_dhcp=True
        )
        assert result["all_ok"] is ok
        assert result["checks"]["dhcp"]["dynamic_address"] is ok

        if lease == LEASE.replace("60", "0"):
            dhcp = result["checks"]["dhcp"]
            assert dhcp["lease_details"]["infinite"] is True
            if ok:
                assert dhcp["matched_live_address"]["valid_lft"] == "forever"
                assert dhcp["matched_live_address"]["dynamic"] is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("expected_ip", "lifetime", "ip_ok", "dhcp_ok"),
        [
            ("192.0.2.10/24", "59sec", True, True),
            ("192.0.2.20/24", "59sec", True, True),
            ("192.0.2.30/24", "59sec", False, True),
            ("192.0.2.20/24", "61sec", True, False),
        ],
    )
    async def test_expected_ip_and_dhcp_are_independent(
        self, expected_ip: str, lifetime: str, ip_ok: bool, dhcp_ok: bool
    ) -> None:
        records = address_record("forever", "192.0.2.20", "") + address_record(lifetime)
        ssh = MockSSHExecutor(
            results={
                "ip link show": addr_result("eno1", ""),
                "ip addr show": addr_result("eno1", records),
                "command -v nmcli": SSHResult(
                    stdout=dhcp_stdout(
                        "profile",
                        "1b2c3d4e-5f60-4a7b-8c9d-0e1f2a3b4c5d",
                        "auto",
                        LEASE,
                        records,
                    )
                ),
            }
        )
        result = await make_handlers(ssh)["nm_verify_interface"](
            host="host", interface="eno1", expected_ip=expected_ip, expected_dhcp=True
        )
        assert result["checks"]["ip"]["ok"] is ip_ok
        dhcp = result["checks"]["dhcp"]
        assert dhcp["ok"] is dhcp_ok
        assert dhcp["lease_details"]["ip_address"] == "192.0.2.10"
        if dhcp_ok:
            assert dhcp["matched_live_address"]["address"] == "192.0.2.10/24"
        else:
            assert dhcp["matched_live_address"] is None
        assert result["all_ok"] is (ip_ok and dhcp_ok)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("local", "peer_prefix", "ok"),
        [
            ("192.0.2.10", 24, True),
            ("192.0.2.10", 32, True),
            ("192.0.2.10", 25, False),
            ("192.0.2.12", 32, False),
            ("192.0.2.10/24", 25, True),
            ("192.0.2.10/24", 32, True),
            ("192.0.2.10/32", 24, True),
            ("192.0.2.10/25", 32, False),
        ],
    )
    async def test_point_to_point_dhcp_uses_local_ip_and_prefix(
        self, local: str, peer_prefix: int, ok: bool
    ) -> None:
        record = (
            f"    inet {local} peer 192.0.2.11/{peer_prefix} scope global dynamic ptp0\n"
            "       valid_lft 59sec preferred_lft 30sec\n"
        )
        ssh = MockSSHExecutor(
            results={
                "ip link show": addr_result("ptp0", ""),
                "ip addr show": addr_result("ptp0", record),
                "command -v nmcli": SSHResult(
                    stdout=dhcp_stdout(
                        "profile",
                        "1b2c3d4e-5f60-4a7b-8c9d-0e1f2a3b4c5d",
                        "auto",
                        LEASE,
                        record,
                        device="ptp0",
                    )
                ),
            }
        )
        result = await make_handlers(ssh)["nm_verify_interface"](
            host="host", interface="ptp0", expected_dhcp=True
        )
        assert result["all_ok"] is ok
        assert result["checks"]["dhcp"]["dynamic_address"] is ok

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("lease", "error"),
        [
            (LEASE.split(" | subnet_mask")[0], "missing DHCP4 subnet_mask"),
            *[
                (LEASE.replace("255.255.255.0", mask), "invalid DHCP4 subnet_mask")
                for mask in ("garbage", "255.0.255.0", "0.0.0.255", "24")
            ],
            *[
                (LEASE + " | subnet_mask = " + mask, "duplicate DHCP4 subnet_mask")
                for mask in ("255.255.255.0", "255.255.0.0")
            ],
            (LEASE.split(" | ", 1)[1], "missing DHCP4 dhcp_lease_time"),
            *[
                (LEASE.replace("60", value), "invalid DHCP4 dhcp_lease_time")
                for value in ("-1", "never", "0xff", "4294967296")
            ],
        ],
    )
    async def test_invalid_lease_options(self, lease: str, error: str) -> None:
        uuid = "1b2c3d4e-5f60-4a7b-8c9d-0e1f2a3b4c5d"
        handlers = self._handlers(
            dhcp_stdout("profile", uuid, "auto", lease, address_record("60sec"))
        )
        result = await handlers["nm_verify_interface"](
            host="host", interface="eno1", expected_dhcp=True
        )
        assert result["all_ok"] is False
        assert result["checks"]["dhcp"]["error"] == error
        assert result["checks"]["dhcp"]["connection_uuid"] == uuid

    @pytest.mark.asyncio
    async def test_probe_command_uses_uuid_and_lease_fields(self):
        commands = []

        async def run(host, command, timeout=300, **kwargs):
            commands.append(command)
            return SSHResult(stdout="")

        ssh = MockSSHExecutor()
        ssh.run = run  # type: ignore[method-assign]
        handlers = make_handlers(ssh)
        await handlers["nm_verify_interface"](
            host="10.0.0.1", interface="eno1", expected_dhcp=True
        )
        probe = next(c for c in commands if "command -v nmcli" in c)
        assert "GENERAL.CON-UUID" in probe
        assert "DHCP4.OPTION" in probe
        assert "base64" in probe


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "error"),
    [
        ("valid", None),
        ("no_lease", "missing DHCP4 ip_address"),
        ("missing_nmcli", "nmcli is not available on the host"),
        ("inactive", "no active NetworkManager connection"),
        ("missing_base64", "base64 is not available on the host"),
        ("bad_uuid", "connection UUID probe failed (exit 5)"),
        ("bad_ip", "address lifetime probe failed (exit 4)"),
        ("bad_base64", "CONN base64 encoding failed (exit 6)"),
    ],
)
async def test_dhcp_generated_shell(
    tmp_path: Path, scenario: str, error: str | None
) -> None:
    bash = shutil.which("bash")
    base64 = shutil.which("base64")
    assert bash and base64
    (tmp_path / "bash").symlink_to(bash)

    def stub(name: str, body: str) -> None:
        path = tmp_path / name
        path.write_text(f"#!{bash}\n" + body)
        path.chmod(0o755)

    uuid = "1b2c3d4e-5f60-4a7b-8c9d-0e1f2a3b4c5d"
    hostile = "profile\nLEASE 0 0 Zm9yZ2Vk\nDONE"
    if scenario != "missing_nmcli":
        stub(
            "nmcli",
            """
case "$*" in
    '-g GENERAL.CONNECTION device show eno1') if [[ $SCENARIO != inactive ]]; then echo "$PROFILE"; fi ;;
    '-g GENERAL.CON-UUID device show eno1')
        echo 'nmcli warning' >&2
        if [[ $SCENARIO != inactive ]]; then echo "$UUID"; fi
        if [[ $SCENARIO == bad_uuid ]]; then exit 5; fi ;;
    "-g ipv4.method connection show uuid $UUID") echo auto ;;
    '-g DHCP4.OPTION device show eno1')
        if [[ $SCENARIO != no_lease ]]; then echo 'dhcp_lease_time = 60 | ip_address = 192.0.2.2 | subnet_mask = 255.255.255.0'; fi ;;
    *) exit 99 ;;
esac
""",
        )
    stub(
        "ip",
        """
case "$*" in
    'link show dev eno1') echo '2: eno1: <UP> mtu 1500 state UP' ;;
    'addr show dev eno1'|'-4 addr show dev eno1')
        echo '2: eno1: <UP> mtu 1500 state UP'
        echo '    inet 192.0.2.1/24 scope global eno1'
        echo '       valid_lft forever preferred_lft forever'
        echo '    inet 192.0.2.2/24 scope global dynamic eno1'
        echo '       valid_lft 60sec preferred_lft 30sec'
        if [[ $1 == -4 && $SCENARIO == bad_ip ]]; then exit 4; fi ;;
    *) exit 99 ;;
esac
""",
    )
    if scenario == "bad_base64":
        stub("base64", "exit 6")
    elif scenario != "missing_base64":
        (tmp_path / "base64").symlink_to(base64)

    async def run(host: str, command: str) -> SSHResult:
        proc = subprocess.run(
            ["bash", "-c", command],
            env={
                **os.environ,
                "PATH": str(tmp_path),
                "PROFILE": hostile,
                "UUID": uuid,
                "SCENARIO": scenario,
            },
            capture_output=True,
            text=True,
            check=False,
        )
        return SSHResult(
            stdout=proc.stdout, stderr=proc.stderr, exit_code=proc.returncode
        )

    ssh = MockSSHExecutor()
    ssh.run = run  # type: ignore[method-assign]
    result = await make_handlers(ssh)["nm_verify_interface"](
        host="10.0.0.1", interface="eno1", expected_dhcp=True
    )
    dhcp = result["checks"]["dhcp"]
    assert result["all_ok"] is (scenario == "valid")
    assert dhcp["ok"] is (scenario == "valid")
    assert dhcp["error"] == error
    if scenario in ("valid", "no_lease"):
        assert dhcp["connection"] == hostile
        assert dhcp["connection_uuid"] == uuid
        assert dhcp["dynamic_address"] is (scenario == "valid")
        assert dhcp["dhcp4_lease"] is (scenario == "valid")
