"""Tests for NetworkManager provisioning tools."""

from __future__ import annotations

import shlex

import pytest

from tests.conftest import MockSSHExecutor, SSHResult, make_provisioning_handlers


def make_handlers(ssh: MockSSHExecutor):
    return make_provisioning_handlers(ssh)


def _b64(value: str) -> str:
    import base64

    return base64.b64encode(value.encode()).decode()


def dhcp_stdout(
    conn: str,
    uuid: str,
    method: str,
    lease: str,
    life: str,
    *,
    conn_rc: int = 0,
    uuid_rc: int = 0,
    method_rc: int = 0,
    lease_rc: int = 0,
    life_rc: int = 0,
) -> str:
    """Build the base64-framed DHCP probe output the tool parses."""
    return (
        f"CONN {conn_rc} {_b64(conn)}\n"
        f"UUID {uuid_rc} {_b64(uuid)}\n"
        f"METHOD {method_rc} {_b64(method)}\n"
        f"LEASE {lease_rc} {_b64(lease)}\n"
        f"LIFE {life_rc} {_b64(life)}\n"
        "DONE\n"
    )


# ---------------------------------------------------------------------------
# nm_set_mtu
# ---------------------------------------------------------------------------


class TestNmSetMtu:
    @pytest.mark.asyncio
    async def test_sets_mtu_via_nmcli(self):
        commands = []

        async def tracking_run(host, command, timeout=300):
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

        async def tracking_run(host, command, timeout=300):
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

        async def tracking_run(host, command, timeout=300):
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

        async def tracking_run(host, command, timeout=300):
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
        async def tracking_run(host, command, timeout=300):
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
    async def test_correct_mtu_and_ip(self):
        ssh = MockSSHExecutor(
            results={
                "ip link show": SSHResult(
                    stdout="4: eno16695np0: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 9000 qdisc fq state UP"
                ),
                "ip addr show": SSHResult(
                    stdout="    inet 172.16.0.1/24 brd 172.16.0.255 scope global eno16695np0\n"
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
                "ip addr show": SSHResult(stdout="    inet 172.16.0.1/24\n"),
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
                "ip addr show": SSHResult(stdout="    inet 172.16.0.1/32\n"),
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
                "ip addr show": SSHResult(
                    stdout="    inet 192.0.2.9 peer 192.0.2.10/24 scope global tun0\n"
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
                "ip addr show": SSHResult(
                    stdout="    inet 172.16.0.1/32 scope global eno16695np0\n"
                    "    inet 172.16.0.1/24 scope global secondary eno16695np0\n"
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
                "ip addr show": SSHResult(stdout="    inet 172.16.0.1/24\n"),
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
                "ip addr show": SSHResult(stdout=""),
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
                "ip addr show": SSHResult(stdout="    inet 172.16.0.1/24\n"),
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
                "ip addr show": SSHResult(
                    stdout=(
                        "    inet 192.0.2.10/24 brd 192.0.2.255 scope global "
                        "dynamic eno1\n       valid_lft 2334sec preferred_lft 2334sec\n"
                    )
                ),
                "command -v nmcli": SSHResult(
                    stdout=dhcp_stdout(
                        "Wired connection 1",
                        "1b2c3d4e-5f60-4a7b-8c9d-0e1f2a3b4c5d",
                        "auto",
                        "option:dhcp-lease-time  60\nip_address   192.0.2.10",
                        "2334sec",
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
            "dynamic_address": True,
            "error": None,
            "expected": "auto method with acquired DHCP4 lease and dynamic address",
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
                "ip addr show": SSHResult(stdout=""),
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
                "ip addr show": SSHResult(
                    stdout="    inet 192.0.2.10/24 scope global eno1\n"
                ),
                "command -v nmcli": SSHResult(
                    stdout=dhcp_stdout(
                        "static-profile",
                        "1b2c3d4e-5f60-4a7b-8c9d-0e1f2a3b4c5d",
                        "manual",
                        "opt 60",
                        "2334sec",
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
                "ip addr show": SSHResult(
                    stdout="    inet 192.0.2.10/24 scope global eno1\n"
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
                "ip addr show": SSHResult(
                    stdout="    inet 192.0.2.10/24 scope global dynamic eno1\n"
                ),
                "command -v nmcli": SSHResult(stdout="NMCLI_UNAVAILABLE\n"),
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
        """N2: an nmcli device error goes into the error field with the
        nmcli text, instead of being discarded by 2>/dev/null."""
        ssh = MockSSHExecutor(
            results={
                "ip link show": SSHResult(
                    stdout="2: eno1: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 state UP"
                ),
                "ip addr show": SSHResult(
                    stdout="    inet 192.0.2.10/24 scope global dynamic eno1\n"
                ),
                "command -v nmcli": SSHResult(
                    stdout=dhcp_stdout(
                        "",
                        "Error: unknown device 'eno1'.",
                        "",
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
        error = result["checks"]["dhcp"]["error"]
        assert error is not None and "unknown device" in error

    @pytest.mark.asyncio
    async def test_stale_permanent_address_fails_freshness(self):
        """N1: a lease recorded plus a permanent (valid_lft forever) live
        address can be stale client data; it must not pass."""
        ssh = MockSSHExecutor(
            results={
                "ip link show": SSHResult(
                    stdout="2: eno1: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 state UP"
                ),
                "ip addr show": SSHResult(
                    stdout=(
                        "    inet 192.0.2.10/24 scope global eno1\n"
                        "       valid_lft forever preferred_lft forever\n"
                    )
                ),
                "command -v nmcli": SSHResult(
                    stdout=dhcp_stdout(
                        "Wired connection 1",
                        "1b2c3d4e-5f60-4a7b-8c9d-0e1f2a3b4c5d",
                        "auto",
                        "option:dhcp-lease-time  60",
                        "forever",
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
                "ip addr show": SSHResult(
                    stdout="    inet6 2001:db8::1/64 scope global enn1\n"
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
    async def test_interface_quoting_reaches_dhcp_command(self):
        """The LLM-supplied interface name must stay quoted in the DHCP
        probe too."""
        ssh = MockSSHExecutor()
        ssh_run_calls = []

        async def run(host, command, timeout=300, **kwargs):
            ssh_run_calls.append(command)
            if command.startswith("ip link show"):
                return SSHResult(stdout="")
            if command.startswith("ip addr show"):
                return SSHResult(stdout="")
            return SSHResult(stdout="")

        ssh.run = run  # type: ignore[method-assign]
        handlers = make_handlers(ssh)
        await handlers["nm_verify_interface"](
            host="10.0.0.1",
            interface="eth0; reboot",
            expected_dhcp=True,
        )
        dhcp_commands = [c for c in ssh_run_calls if "nmcli" in c]
        assert dhcp_commands
        for command in dhcp_commands:
            assert "eth0; reboot" not in command.replace("'eth0; reboot'", "")
            assert "'eth0; reboot'" in command or '"eth0; reboot"' in command

    @pytest.mark.asyncio
    async def test_ip_check_labeled_not_requested_when_unasserted(self):
        """Distinguish 'not requested' from a verified address so callers
        cannot accidentally treat an unasserted address as verified."""
        ssh = MockSSHExecutor(
            results={
                "ip link show": SSHResult(
                    stdout="2: eno1: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 9000 state UP"
                ),
                "ip addr show": SSHResult(stdout=""),
            }
        )
        handlers = make_handlers(ssh)
        result = await handlers["nm_verify_interface"](
            host="10.0.0.1",
            interface="eno1",
            expected_mtu=9000,
        )
        assert result["all_ok"] is True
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
                "ip addr show": SSHResult(
                    stdout="    inet 192.0.2.10/24 scope global eno1\n"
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
    async def test_interface_name_is_shell_quoted_in_commands(self):
        """The interface name is LLM-supplied; hostile values must stay data."""
        ssh = MockSSHExecutor(
            results={
                "ip link show": SSHResult(
                    stdout="2: eno1: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 state UP"
                ),
                "ip addr show": SSHResult(stdout=""),
            }
        )
        handlers = make_handlers(ssh)
        await handlers["nm_verify_interface"](
            host="10.0.0.1",
            interface="eno1; reboot",
        )
        # The mock answers any `ip link show` with a healthy interface, so
        # all_ok is irrelevant here; what matters is that the hostile value
        # reached the remote shell only as quoted data.
        ran = [c for c in ssh.calls if c["method"] == "run"]
        assert ran
        for call in ran:
            # After shell parsing, the hostile name must survive as a single
            # intact token, never as shell syntax (unquoted, shlex.split
            # would yield "eno1;" and "reboot" as separate tokens).
            assert "eno1; reboot" in shlex.split(call["command"])


class TestNmVerifyInterfaceDhcpFraming:
    """The DHCP probe output must not be forgeable by device/profile text."""

    @staticmethod
    def _handlers(dhcp_output: str, *, inet: str = "192.0.2.10/24 dynamic"):
        ssh = MockSSHExecutor(
            results={
                "ip link show": SSHResult(
                    stdout="2: eno1: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 state UP"
                ),
                "ip addr show": SSHResult(
                    stdout=f"    inet {inet} scope global eno1\n"
                ),
                "command -v nmcli": SSHResult(stdout=dhcp_output),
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
        assert result["checks"]["dhcp"]["dhcp4_lease"] is False
        assert result["checks"]["dhcp"]["dynamic_address"] is False

    @pytest.mark.asyncio
    async def test_probe_failures_are_reported_not_read_as_no_lease(self):
        uuid = "1b2c3d4e-5f60-4a7b-8c9d-0e1f2a3b4c5d"
        for kwargs, expected in (
            ({"method_rc": 1}, "ipv4.method probe failed"),
            ({"lease_rc": 1}, "DHCP4 lease probe failed"),
            ({"life_rc": 1}, "address lifetime probe failed"),
        ):
            handlers = self._handlers(
                dhcp_stdout(
                    "Wired connection 1",
                    uuid,
                    "auto",
                    "option:dhcp-lease-time  60",
                    "60sec",
                    **kwargs,
                )
            )
            result = await handlers["nm_verify_interface"](
                host="10.0.0.1", interface="eno1", expected_dhcp=True
            )
            assert result["all_ok"] is False
            assert result["checks"]["dhcp"]["error"] == expected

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
                "option:dhcp-lease-time  60",
                lifetime,
            )
        )
        result = await handlers["nm_verify_interface"](
            host="10.0.0.1", interface="eno1", expected_dhcp=True
        )
        assert result["all_ok"] is False
        assert result["checks"]["dhcp"]["dynamic_address"] is False

    @pytest.mark.asyncio
    async def test_positive_finite_lifetime_passes(self):
        handlers = self._handlers(
            dhcp_stdout(
                "Wired connection 1",
                "1b2c3d4e-5f60-4a7b-8c9d-0e1f2a3b4c5d",
                "auto",
                "option:dhcp-lease-time  60",
                "60sec",
            )
        )
        result = await handlers["nm_verify_interface"](
            host="10.0.0.1", interface="eno1", expected_dhcp=True
        )
        assert result["all_ok"] is True
        assert result["checks"]["dhcp"]["ok"] is True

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
