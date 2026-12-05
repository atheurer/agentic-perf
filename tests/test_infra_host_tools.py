"""Unit tests for the targeted host-query tools in agents/infra/server.py."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

import agents.infra.server as srv
from tests.conftest import MockSSHExecutor, SSHResult


@pytest.fixture(autouse=True)
def patch_ssh(monkeypatch):
    """Wire a MockSSHExecutor into the infra server module for each test."""
    monkeypatch.delenv("AGENT_NAME", raising=False)
    monkeypatch.delenv("TICKET_ID", raising=False)
    monkeypatch.setattr(srv, "_ticket_id", None)
    mock = MockSSHExecutor()
    monkeypatch.setattr(srv, "_ssh", mock)
    return mock


# ---------------------------------------------------------------------------
# get_ethtool_info
# ---------------------------------------------------------------------------


class TestGetEthtoolInfo:
    @pytest.mark.asyncio
    async def test_features_mode(self, patch_ssh):
        patch_ssh._results["ethtool -k"] = SSHResult(
            exit_code=0,
            stdout="rx-checksumming: on\ntx-checksumming: on\n",
        )
        result = await srv.get_ethtool_info(
            "10.0.0.1", "eth0", mode="features", active_only=False
        )
        data = json.loads(result)
        assert data["exit_code"] == 0
        assert "rx-checksumming" in data["stdout"]
        assert data["data"]["rx-checksumming"]["active"] is True
        assert any("ethtool -k" in c["command"] for c in patch_ssh.calls)

    @pytest.mark.asyncio
    async def test_features_default_is_compact(self, patch_ssh):
        patch_ssh._results["ethtool -k"] = SSHResult(
            exit_code=0,
            stdout=(
                "rx-checksumming: on\n"
                "tx-checksumming: off\n"
                "scatter-gather: on [fixed]\n"
            ),
        )
        result = await srv.get_ethtool_info("10.0.0.1", "eth0")
        data = json.loads(result)

        assert data["active_only"] is True
        assert set(data["data"]) == {"rx-checksumming"}
        assert "stdout" not in data

    @pytest.mark.asyncio
    async def test_native_json_mode(self, patch_ssh):
        patch_ssh._results["ethtool --json -S"] = SSHResult(
            exit_code=0,
            stdout=json.dumps([{"rx_packets": 100000, "tx_packets": 200000}]),
        )
        result = await srv.get_ethtool_info("10.0.0.1", "eth0", mode="stats")
        data = json.loads(result)
        assert data["exit_code"] == 0
        assert data["data"]["rx_packets"] == 100000
        assert data["data"]["tx_packets"] == 200000

    @pytest.mark.asyncio
    async def test_native_json_features_respect_default_filter(self, patch_ssh):
        patch_ssh._results["ethtool --json -k"] = SSHResult(
            exit_code=0,
            stdout=json.dumps(
                [
                    {
                        "ifname": "eth0",
                        "rx-checksumming": {"active": True, "fixed": False},
                        "tx-checksumming": {"active": False, "fixed": False},
                        "scatter-gather": {"active": True, "fixed": True},
                    }
                ]
            ),
        )

        result = await srv.get_ethtool_info("10.0.0.1", "eth0")
        data = json.loads(result)

        assert set(data["data"]) == {"rx-checksumming"}
        assert "stdout" not in data

    @pytest.mark.asyncio
    async def test_native_json_pattern_omits_unfiltered_stdout(self, patch_ssh):
        counters = {
            **{f"rx_packets_{idx}": idx for idx in range(40)},
            **{f"tx_packets_{idx}": idx for idx in range(40)},
        }
        native_stdout = json.dumps([counters])
        patch_ssh._results["ethtool --json -S"] = SSHResult(
            exit_code=0,
            stdout=native_stdout,
        )

        result = await srv.get_ethtool_info(
            "10.0.0.1", "eth0", mode="stats", pattern=r"^rx_packets_[01]$"
        )
        data = json.loads(result)

        assert set(data["data"]) == {"rx_packets_0", "rx_packets_1"}
        assert data["total_keys"] == 80
        assert data["matched_keys"] == 2
        assert "stdout" not in data
        assert len(result) < len(native_stdout)

    @pytest.mark.asyncio
    async def test_stats_mode_fallback_parsing(self, patch_ssh):
        patch_ssh._results["ethtool -S"] = SSHResult(
            exit_code=0,
            stdout="NIC statistics:\n     rx_packets: 12345\n     gro_packets: 678\n",
        )
        result = await srv.get_ethtool_info("10.0.0.1", "eth0", mode="stats")
        data = json.loads(result)
        assert data["exit_code"] == 0
        assert "gro_packets" in data["stdout"]
        assert data["data"]["rx_packets"] == 12345
        assert data["data"]["gro_packets"] == 678
        assert any("ethtool -S" in c["command"] for c in patch_ssh.calls)

    @pytest.mark.asyncio
    async def test_invalid_mode(self, patch_ssh):
        result = await srv.get_ethtool_info("10.0.0.1", "eth0", mode="badmode")
        data = json.loads(result)
        assert data["success"] is False
        assert "Unknown mode" in data["error"]
        # No SSH calls should have been made.
        assert patch_ssh.calls == []

    @pytest.mark.asyncio
    async def test_channels_mode(self, patch_ssh):
        patch_ssh._results["ethtool -l"] = SSHResult(
            exit_code=0,
            stdout=(
                "Pre-set maximums:\nCombined: 16\n"
                "Current hardware settings:\nCombined: 4\n"
            ),
        )
        result = await srv.get_ethtool_info("10.0.0.1", "eth0", mode="channels")
        data = json.loads(result)
        assert data["data"]["combined"] == {"current": 4, "max": 16}
        assert any("ethtool -l" in c["command"] for c in patch_ssh.calls)

    @pytest.mark.asyncio
    async def test_coalesce_mode(self, patch_ssh):
        patch_ssh._results["ethtool -c"] = SSHResult(
            exit_code=0,
            stdout=(
                "Coalesce parameters for eth0:\n"
                "Adaptive RX: off  TX: off\nrx-usecs: 8\nrx-frames: n/a\n"
            ),
        )
        result = await srv.get_ethtool_info("10.0.0.1", "eth0", mode="coalesce")
        data = json.loads(result)
        assert data["data"]["values"]["rx_usecs"] == 8
        assert data["data"]["values"]["adaptive_rx"] == "off"
        assert data["data"]["not_applicable"] == ["rx_frames"]

    @pytest.mark.asyncio
    async def test_features_no_raw_field(self, patch_ssh):
        """Features output should not include the redundant 'raw' field."""
        patch_ssh._results["ethtool -k"] = SSHResult(
            exit_code=0,
            stdout="rx-checksumming: on\ntx-checksumming: off [fixed]\n",
        )
        result = await srv.get_ethtool_info("10.0.0.1", "eth0", mode="features")
        data = json.loads(result)
        for val in data["data"].values():
            assert "raw" not in val

    @pytest.mark.asyncio
    async def test_pattern_filter_features(self, patch_ssh):
        patch_ssh._results["ethtool -k"] = SSHResult(
            exit_code=0,
            stdout=(
                "rx-checksumming: on\n"
                "tx-checksumming: on\n"
                "scatter-gather: on\n"
                "tcp-segmentation-offload: on\n"
            ),
        )
        result = await srv.get_ethtool_info(
            "10.0.0.1", "eth0", mode="features", pattern="checksum"
        )
        data = json.loads(result)
        assert "rx-checksumming" in data["data"]
        assert "tx-checksumming" in data["data"]
        assert "scatter-gather" not in data["data"]
        assert data["pattern"] == "checksum"
        assert data["total_keys"] == 4
        assert data["matched_keys"] == 2

    @pytest.mark.asyncio
    async def test_pattern_filter_stats(self, patch_ssh):
        patch_ssh._results["ethtool -S"] = SSHResult(
            exit_code=0,
            stdout=(
                "NIC statistics:\n"
                "     rx_packets: 100\n"
                "     tx_packets: 200\n"
                "     rx_errors: 0\n"
                "     tx_errors: 5\n"
            ),
        )
        result = await srv.get_ethtool_info(
            "10.0.0.1", "eth0", mode="stats", pattern="error"
        )
        data = json.loads(result)
        assert "rx_errors" in data["data"]
        assert "tx_errors" in data["data"]
        assert "rx_packets" not in data["data"]

    @pytest.mark.asyncio
    async def test_active_only_features(self, patch_ssh):
        patch_ssh._results["ethtool -k"] = SSHResult(
            exit_code=0,
            stdout=(
                "rx-checksumming: on\n"
                "tx-checksumming: on [fixed]\n"
                "scatter-gather: off\n"
                "generic-receive-offload: on\n"
            ),
        )
        result = await srv.get_ethtool_info(
            "10.0.0.1", "eth0", mode="features", active_only=True
        )
        data = json.loads(result)
        assert "rx-checksumming" in data["data"]
        assert "generic-receive-offload" in data["data"]
        assert "tx-checksumming" not in data["data"]
        assert "scatter-gather" not in data["data"]
        assert data["active_only"] is True

    @pytest.mark.asyncio
    async def test_bad_regex_pattern(self, patch_ssh):
        result = await srv.get_ethtool_info(
            "10.0.0.1", "eth0", mode="features", pattern="[invalid"
        )
        data = json.loads(result)
        assert data["success"] is False
        assert "Invalid regex" in data["error"]
        assert patch_ssh.calls == []

    @pytest.mark.asyncio
    async def test_pattern_and_active_only_combined(self, patch_ssh):
        patch_ssh._results["ethtool -k"] = SSHResult(
            exit_code=0,
            stdout=(
                "rx-checksumming: on\n"
                "rx-vlan-offload: off\n"
                "rx-hash-offload: on [fixed]\n"
                "tx-checksumming: on\n"
            ),
        )
        result = await srv.get_ethtool_info(
            "10.0.0.1",
            "eth0",
            mode="features",
            pattern="^rx",
            active_only=True,
        )
        data = json.loads(result)
        assert "rx-checksumming" in data["data"]
        assert "rx-vlan-offload" not in data["data"]
        assert "rx-hash-offload" not in data["data"]
        assert "tx-checksumming" not in data["data"]


# ---------------------------------------------------------------------------
# list_controller_userenvs
# ---------------------------------------------------------------------------


class FailingCrucibleMCPAdapter:
    async def list_userenvs(self) -> dict:
        raise RuntimeError("MCP service is down")

    def endpoint(self) -> str:
        return "http://controller.example:8889/mcp"

    async def bearer_token(self) -> str:
        return "token"

    def trust(self) -> bool:
        return False

    @classmethod
    def from_config(cls, **kwargs: object) -> "FailingCrucibleMCPAdapter":
        return cls()


class FakeCrucibleMCPAdapter:
    created: list["FakeCrucibleMCPAdapter"] = []

    def __init__(self) -> None:
        self.calls: list[str] = []
        FakeCrucibleMCPAdapter.created.append(self)

    async def list_userenvs(self) -> dict:
        self.calls.append("list_userenvs")
        return {
            "official": [{"name": "fedora44", "label": "Fedora 44"}],
            "external": [],
            "deprecated": [],
        }

    @classmethod
    def from_config(cls, **kwargs: object) -> "FakeCrucibleMCPAdapter":
        return cls()


async def trusted_controller(_ticket_id: str) -> str:
    return "controller.example"


def split_controller_ticket(*, harness: str = "crucible") -> dict:
    return {
        "status": "active",
        "custom_fields": {
            "harness": harness,
            "assigned_hardware_ips": {"controller": "10.0.0.1"},
            "ssh_hardware_ips": {"controller": "198.51.100.1"},
            "host_bindings": {
                "H1": {
                    "host": "10.0.0.1",
                    "ssh_host": "198.51.100.1",
                    "roles": ["controller"],
                }
            },
        },
    }


async def active_split_controller_ticket(_ticket_id: str) -> dict:
    return split_controller_ticket()


async def active_workflow_split_controller_ticket(_ticket_id: str) -> dict:
    ticket = split_controller_ticket(harness="iperf")
    ticket["custom_fields"]["directives"] = {"workflow_source": "test-workflow"}
    return ticket


async def active_legacy_controller_ticket(_ticket_id: str) -> dict:
    return {
        "status": "active",
        "custom_fields": {
            "crucible_controller_context": {"host": "controller.example"}
        },
    }


class TestListControllerUserenvs:
    @pytest.mark.asyncio
    async def test_uses_crucible_mcp_and_caches_adapter(self, monkeypatch):
        monkeypatch.setattr(srv, "_ticket_id", "PERF-TEST")
        monkeypatch.setattr(srv, "_crucible_mcp", {})
        monkeypatch.setattr(srv, "_trusted_ticket_controller", trusted_controller)
        monkeypatch.setattr(
            srv, "_assert_ticket_active", active_legacy_controller_ticket
        )
        monkeypatch.setattr(srv, "CrucibleMCPAdapter", FakeCrucibleMCPAdapter)

        first = await srv.list_controller_userenvs("controller.example")
        second = await srv.list_controller_userenvs("controller.example")

        assert len(srv._crucible_mcp) == 1
        adapter = srv._crucible_mcp["controller.example"]
        assert adapter.calls == ["list_userenvs", "list_userenvs"]

        data = json.loads(first)
        assert data["controller"] == "controller.example"
        assert data["source"] == "crucible_mcp"
        assert data["official"] == [{"name": "fedora44", "label": "Fedora 44"}]
        assert data["external"] == []
        assert data["deprecated"] == []
        assert json.loads(second) == data

    @pytest.mark.asyncio
    async def test_runs_independent_service_probe_after_adapter_failure(
        self, monkeypatch, patch_ssh
    ):
        monkeypatch.setattr(srv, "_ticket_id", "PERF-TEST")
        monkeypatch.setattr(srv, "_crucible_mcp", {})
        monkeypatch.setattr(srv, "_trusted_ticket_controller", trusted_controller)
        monkeypatch.setattr(
            srv, "_assert_ticket_active", active_legacy_controller_ticket
        )
        monkeypatch.setattr(srv, "CrucibleMCPAdapter", FailingCrucibleMCPAdapter)

        result = await srv.list_controller_userenvs("controller.example")

        assert result.is_error is True
        commands = [call["command"] for call in patch_ssh.calls]
        assert any("ss -ltnp" in command for command in commands)
        assert any("podman inspect" in command for command in commands)

    @pytest.mark.asyncio
    async def test_rejects_controller_mismatch_before_adapter_resolution(
        self, monkeypatch, patch_ssh
    ):
        FakeCrucibleMCPAdapter.created.clear()
        monkeypatch.setattr(srv, "_ticket_id", "PERF-TEST")
        monkeypatch.setattr(srv, "_crucible_mcp", {})
        monkeypatch.setattr(srv, "_trusted_ticket_controller", trusted_controller)
        monkeypatch.setattr(
            srv, "_assert_ticket_active", active_legacy_controller_ticket
        )
        monkeypatch.setattr(srv, "CrucibleMCPAdapter", FakeCrucibleMCPAdapter)

        result = await srv.list_controller_userenvs("untrusted.example")

        assert result.is_error is True
        assert result.structured_content == {
            "status": "rejected",
            "error": "controller_context_mismatch",
            "message": (
                "The requested controller does not match the controller assigned "
                "to this ticket."
            ),
        }
        assert FakeCrucibleMCPAdapter.created == []
        assert srv._crucible_mcp == {}
        assert patch_ssh.calls == []

    @pytest.mark.parametrize("controller_ref", ["H1", "host_ref:H1"])
    async def test_userenvs_resolves_controller_handle_to_ssh_identity(
        self, monkeypatch, controller_ref
    ):
        FakeCrucibleMCPAdapter.created.clear()
        monkeypatch.setattr(srv, "_ticket_id", "PERF-TEST")
        monkeypatch.setattr(srv, "_crucible_mcp", {})
        monkeypatch.setattr(
            srv, "_assert_ticket_active", active_workflow_split_controller_ticket
        )
        monkeypatch.setattr(srv, "_trusted_ticket_controller", active_public_controller)
        monkeypatch.setattr(srv, "CrucibleMCPAdapter", FakeCrucibleMCPAdapter)

        result = await srv.list_controller_userenvs(controller_ref)

        payload = json.loads(result)
        assert payload["controller"] == "host_ref:H1"
        assert "198.51.100.1" not in json.dumps(payload)
        assert list(srv._crucible_mcp) == ["198.51.100.1"]


def _public_controller() -> str:
    return "198.51.100.1"


async def active_public_controller(_ticket_id: str) -> str:
    return _public_controller()


def legacy_validated_controller_ticket() -> dict:
    validation_id = "val-" + "a" * 32
    controller = _public_controller()
    return {
        "id": "PERF-LEGACY-CONTROLLER",
        "status": "executing_benchmark",
        "custom_fields": {
            "assigned_hardware_ips": {"controller": controller},
            "benchmark_validations": {
                "schema_version": 1,
                "version": 1,
                "active_validation_id": validation_id,
                "records": {
                    validation_id: {
                        "record_type": "validation",
                        "validation_id": validation_id,
                        "harness": "crucible",
                        "controller": controller,
                        "runfile_fingerprint": "a" * 64,
                    }
                },
            },
        },
    }


async def active_legacy_validated_controller_ticket(_ticket_id: str) -> dict:
    return legacy_validated_controller_ticket()


class TestInfraControllerReferences:
    @pytest.mark.parametrize("controller_ref", ["H1", "host_ref:H1"])
    @pytest.mark.asyncio
    async def test_crucible_probe_uses_public_ssh_identity(
        self, monkeypatch, patch_ssh, controller_ref
    ):
        monkeypatch.setattr(srv, "_ticket_id", "PERF-TEST")
        monkeypatch.setattr(
            srv, "_assert_ticket_active", active_workflow_split_controller_ticket
        )
        monkeypatch.setattr(srv, "_trusted_ticket_controller", active_public_controller)
        seen: list[str] = []

        class Probe:
            async def probe(self, controller: str, **_kwargs: object) -> dict:
                seen.append(controller)
                return {"status": "ok"}

        async def service_context(controller: str):
            seen.append(f"context:{controller}")
            return object(), Probe(), "token", "https", "health.example", 443, True

        monkeypatch.setattr(srv, "_crucible_service_context", service_context)

        result = await srv.crucible_service_probe(controller_ref)

        assert json.loads(result) == {"status": "ok"}
        assert seen == ["context:198.51.100.1", "198.51.100.1"]
        assert patch_ssh.calls == []

    @pytest.mark.asyncio
    async def test_crucible_logs_resolves_bare_controller_handle(self, monkeypatch):
        monkeypatch.setattr(srv, "_ticket_id", "PERF-TEST")
        monkeypatch.setattr(
            srv, "_assert_ticket_active", active_workflow_split_controller_ticket
        )
        monkeypatch.setattr(srv, "_trusted_ticket_controller", active_public_controller)
        seen: list[str] = []

        class Probe:
            async def logs(self, controller: str, **_kwargs: object) -> dict:
                seen.append(controller)
                return {"lines": []}

        async def service_context(controller: str):
            seen.append(f"context:{controller}")
            return object(), Probe(), "token", "https", "health.example", 443, True

        monkeypatch.setattr(srv, "_crucible_service_context", service_context)

        result = await srv.crucible_service_logs("H1")

        assert json.loads(result) == {"lines": []}
        assert seen == ["context:198.51.100.1", "198.51.100.1"]

    @pytest.mark.parametrize("tool_name", ["probe", "logs"])
    @pytest.mark.asyncio
    async def test_legacy_diagnostics_use_only_validated_controller(
        self, monkeypatch, patch_ssh, tool_name
    ):
        monkeypatch.setattr(srv, "_ticket_id", "PERF-LEGACY-CONTROLLER")
        monkeypatch.setattr(
            srv, "_assert_ticket_active", active_legacy_validated_controller_ticket
        )
        monkeypatch.setattr(srv, "_trusted_ticket_controller", active_public_controller)
        seen: list[str] = []

        class Probe:
            async def probe(self, controller: str, **_kwargs: object) -> dict:
                seen.append(controller)
                return {"status": "ok"}

            async def logs(self, controller: str, **_kwargs: object) -> dict:
                seen.append(controller)
                return {"lines": []}

        async def service_context(controller: str):
            seen.append(f"context:{controller}")
            return object(), Probe(), "token", "https", "health.example", 443, True

        monkeypatch.setattr(srv, "_crucible_service_context", service_context)

        if tool_name == "probe":
            result = await srv.crucible_service_probe(_public_controller())
            expected = {"status": "ok"}
        else:
            result = await srv.crucible_service_logs(_public_controller())
            expected = {"lines": []}

        assert json.loads(result) == expected
        assert seen == ["context:198.51.100.1", "198.51.100.1"]
        assert patch_ssh.calls == []

        seen.clear()
        if tool_name == "probe":
            mismatch = await srv.crucible_service_probe("198.51.100.22")
        else:
            mismatch = await srv.crucible_service_logs("198.51.100.22")
        assert json.loads(mismatch)["status"] == "rejected"
        assert seen == []

    @pytest.mark.asyncio
    async def test_non_crucible_controller_keeps_host_identity(self):
        ticket = split_controller_ticket(harness="iperf")

        resolved, error, ref = srv._resolve_infra_host_argument(
            ticket, "host_ref:H1", argument="controller", role="controller"
        )

        assert error is None
        assert resolved == "10.0.0.1"
        assert ref == "H1"

    def test_legacy_snapshot_is_ignored_when_canonical_manifest_is_inactive(self):
        ticket = legacy_validated_controller_ticket()
        fields = ticket["custom_fields"]
        manifest = fields["benchmark_validations"]
        active_id = next(iter(manifest["records"]))
        stale_record = dict(manifest["records"][active_id])
        fields["benchmark_validation"] = stale_record
        manifest["active_validation_id"] = None
        manifest["records"]["sup-stale"] = {
            "record_type": "supersession",
            "state": "superseded",
            "supersedes_validation_id": active_id,
            "replacement_validation_id": None,
        }

        resolved = srv._legacy_validated_controller_for_diagnostics(
            ticket, _public_controller(), tool_name="crucible_service_logs"
        )

        assert resolved is None

    @pytest.mark.parametrize("invalid_record", ["missing_fingerprint", "revoked"])
    def test_legacy_diagnostics_reject_malformed_or_revoked_active_records(
        self, invalid_record
    ):
        ticket = legacy_validated_controller_ticket()
        manifest = ticket["custom_fields"]["benchmark_validations"]
        active_id = manifest["active_validation_id"]
        record = manifest["records"][active_id]
        if invalid_record == "missing_fingerprint":
            record.pop("runfile_fingerprint")
        else:
            record["state"] = "revoked"

        resolved = srv._legacy_validated_controller_for_diagnostics(
            ticket, _public_controller(), tool_name="crucible_service_logs"
        )

        assert resolved is None

    def test_legacy_snapshot_requires_a_well_formed_empty_registry(self):
        ticket = legacy_validated_controller_ticket()
        fields = ticket["custom_fields"]
        manifest = fields.pop("benchmark_validations")
        active_id = manifest["active_validation_id"]
        fields["benchmark_validation"] = manifest["records"][active_id]
        fields["host_bindings"] = "malformed"

        resolved = srv._legacy_validated_controller_for_diagnostics(
            ticket, _public_controller(), tool_name="crucible_service_probe"
        )

        assert resolved is None

    def test_legacy_snapshot_remains_supported_without_canonical_manifest(self):
        ticket = legacy_validated_controller_ticket()
        fields = ticket["custom_fields"]
        manifest = fields.pop("benchmark_validations")
        active_id = manifest["active_validation_id"]
        fields["benchmark_validation"] = manifest["records"][active_id]

        resolved = srv._legacy_validated_controller_for_diagnostics(
            ticket, _public_controller(), tool_name="crucible_service_probe"
        )

        assert resolved == _public_controller()


# ---------------------------------------------------------------------------
# get_sysctl_values
# ---------------------------------------------------------------------------


class TestGetSysctlValues:
    @pytest.mark.asyncio
    async def test_valid_keys(self, patch_ssh):
        patch_ssh._results["sysctl"] = SSHResult(
            exit_code=0,
            stdout="net.core.rmem_max = 4194304\nnet.ipv4.tcp_wmem = 4096 16384 4194304\n",
        )
        result = await srv.get_sysctl_values(
            "10.0.0.1",
            ["net.core.rmem_max", "net.ipv4.tcp_wmem"],
        )
        data = json.loads(result)
        assert data["exit_code"] == 0
        assert "rmem_max" in data["stdout"]

    @pytest.mark.asyncio
    async def test_invalid_key_rejected(self, patch_ssh):
        # Semicolon in key name should fail the regex guard.
        result = await srv.get_sysctl_values(
            "10.0.0.1", ["net.core.rmem_max; rm -rf /"]
        )
        data = json.loads(result)
        assert data["success"] is False
        assert "Invalid sysctl key" in data["error"]
        assert patch_ssh.calls == []

    @pytest.mark.asyncio
    async def test_space_in_key_rejected(self, patch_ssh):
        result = await srv.get_sysctl_values("10.0.0.1", ["net.core rmem_max"])
        data = json.loads(result)
        assert data["success"] is False
        assert patch_ssh.calls == []


# ---------------------------------------------------------------------------
# list_interfaces
# ---------------------------------------------------------------------------


class TestListInterfaces:
    @pytest.mark.asyncio
    async def test_parses_up_interfaces(self, patch_ssh):
        patch_ssh._results["ip -br addr show"] = SSHResult(
            exit_code=0,
            stdout=(
                "lo               UNKNOWN        127.0.0.1/8 ::1/128\n"
                "eth0             UP             10.0.0.1/24 fe80::1/64\n"
                "eth1             DOWN           \n"
                "eno1             UP             192.168.1.5/24\n"
            ),
        )
        result = await srv.list_interfaces("10.0.0.1")
        ifaces = json.loads(result)
        names = [i["iface"] for i in ifaces]
        assert "eth0" in names
        assert "eno1" in names
        # lo is UNKNOWN and eth1 is DOWN — both should be excluded.
        assert "lo" not in names
        assert "eth1" not in names

    @pytest.mark.asyncio
    async def test_ssh_failure_returns_format_result(self, patch_ssh):
        patch_ssh._results["ip -br addr show"] = SSHResult(
            exit_code=1,
            stdout="",
            stderr="permission denied",
        )
        result = await srv.list_interfaces("10.0.0.1")
        data = json.loads(result)
        # _format_result is returned on SSH failure.
        assert data["exit_code"] == 1


# ---------------------------------------------------------------------------
# verify_ssh_path
# ---------------------------------------------------------------------------


class TestVerifySshPath:
    @pytest.mark.asyncio
    async def test_reachable(self, patch_ssh):
        patch_ssh._results["StrictHostKeyChecking=accept-new"] = SSHResult(
            exit_code=0,
            stdout="endpoint-node\n",
        )
        result = await srv.verify_ssh_path("10.0.0.1", "10.0.0.2")
        data = json.loads(result)
        assert data["reachable"] is True
        assert data["from"] == "10.0.0.1"
        assert data["to"] == "10.0.0.2"
        assert data["hostname"] == "endpoint-node"

    @pytest.mark.asyncio
    async def test_unreachable(self, patch_ssh):
        patch_ssh._results["StrictHostKeyChecking=accept-new"] = SSHResult(
            exit_code=255,
            stdout="",
            stderr="Connection refused",
        )
        result = await srv.verify_ssh_path("10.0.0.1", "10.0.0.99")
        data = json.loads(result)
        assert data["reachable"] is False
        assert "hostname" not in data

    @pytest.mark.parametrize("harness", ["crucible", "Crucible", " CRUCIBLE "])
    @pytest.mark.asyncio
    async def test_benchmark_crucible_is_rejected_before_ssh(
        self, patch_ssh, monkeypatch, harness
    ):
        async def fetch_ticket(*args, **kwargs):
            return {"custom_fields": {"directives": {"harness": harness}}}

        monkeypatch.setenv("AGENT_NAME", "benchmark-agent")
        monkeypatch.setattr(srv, "_ticket_id", "PERF-123")
        monkeypatch.setattr(srv, "fetch_ticket", fetch_ticket)

        result = await srv.verify_ssh_path("10.0.0.1", "10.0.0.2")
        data = json.loads(result)

        assert data["status"] == "rejected"
        assert data["reason_code"] == "crucible_owns_controller_ssh"
        assert data["reachable"] is False
        assert patch_ssh.calls == []

    @pytest.mark.asyncio
    async def test_benchmark_non_crucible_keeps_ssh_check(self, patch_ssh, monkeypatch):
        async def fetch_ticket(*args, **kwargs):
            return {
                "custom_fields": {
                    "directives": {"harness": "zathras"},
                    "host_bindings": {
                        "H1": {"host": "10.0.0.1", "roles": ["client"]},
                        "H2": {"host": "10.0.0.2", "roles": ["server"]},
                    },
                }
            }

        async def assert_active(*args, **kwargs):
            return await fetch_ticket()

        monkeypatch.setenv("AGENT_NAME", "benchmark-agent")
        monkeypatch.setattr(srv, "_ticket_id", "PERF-123")
        monkeypatch.setattr(srv, "fetch_ticket", fetch_ticket)
        monkeypatch.setattr(srv, "_assert_ticket_active", assert_active)

        result = await srv.verify_ssh_path("10.0.0.1", "10.0.0.2")
        data = json.loads(result)

        assert data["reachable"] is True
        assert patch_ssh.calls

    @pytest.mark.asyncio
    async def test_benchmark_crucible_rejected_before_ssh_initialization(
        self, patch_ssh, monkeypatch
    ):
        async def fetch_ticket(*args, **kwargs):
            return {"custom_fields": {}}

        async def build_ssh(*args, **kwargs):
            raise AssertionError("build_ssh_from_ticket must not run")

        monkeypatch.setenv("AGENT_NAME", "benchmark-agent")
        monkeypatch.delenv("TICKET_ID", raising=False)
        monkeypatch.setattr(srv, "_ssh", None)
        monkeypatch.setattr(srv, "_ticket_id", "PERF-123")
        monkeypatch.setattr(srv, "fetch_ticket", fetch_ticket)
        monkeypatch.setattr(srv, "build_ssh_from_ticket", build_ssh)

        result = await srv.verify_ssh_path("10.0.0.1", "10.0.0.2")
        data = json.loads(result)

        assert data["status"] == "rejected"
        assert data["reason_code"] == "crucible_owns_controller_ssh"
        assert patch_ssh.calls == []

    @pytest.mark.asyncio
    async def test_benchmark_non_crucible_reuses_prefetched_ticket(
        self, patch_ssh, monkeypatch
    ):
        snapshot = {
            "custom_fields": {
                "directives": {"harness": "zathras"},
                "host_bindings": {
                    "H1": {"host": "10.0.0.1", "roles": ["client"]},
                    "H2": {"host": "10.0.0.2", "roles": ["server"]},
                },
            }
        }
        fetches = []
        built = []

        async def fetch_ticket(*args, **kwargs):
            fetches.append(1)
            return snapshot

        async def assert_active(*args, **kwargs):
            return snapshot

        async def build_ssh(ticket_id, state_store_url, *, ticket=None):
            built.append(ticket)
            return patch_ssh, ticket

        monkeypatch.setenv("AGENT_NAME", "benchmark-agent")
        monkeypatch.delenv("TICKET_ID", raising=False)
        monkeypatch.setattr(srv, "_ssh", None)
        monkeypatch.setattr(srv, "_ticket_id", "PERF-123")
        monkeypatch.setattr(srv, "fetch_ticket", fetch_ticket)
        monkeypatch.setattr(srv, "_assert_ticket_active", assert_active)
        monkeypatch.setattr(srv, "build_ssh_from_ticket", build_ssh)

        result = await srv.verify_ssh_path("10.0.0.1", "10.0.0.2")
        data = json.loads(result)

        assert data["reachable"] is True
        assert fetches == [1]
        assert built == [snapshot]

    @pytest.mark.asyncio
    async def test_verify_ssh_path_rejects_ticket_context_mismatch(
        self, patch_ssh, monkeypatch
    ):
        async def fetch_ticket(*args, **kwargs):
            raise AssertionError("ticket fetch must not run on context mismatch")

        monkeypatch.setenv("AGENT_NAME", "benchmark-agent")
        monkeypatch.setenv("TICKET_ID", "PERF-ENV")
        monkeypatch.setattr(srv, "_ticket_id", "PERF-BOUND")
        monkeypatch.setattr(srv, "fetch_ticket", fetch_ticket)

        result = await srv.verify_ssh_path("10.0.0.1", "10.0.0.2")
        data = json.loads(result)

        assert data["status"] == "rejected"
        assert data["reason_code"] == "ticket_context_mismatch"
        assert patch_ssh.calls == []

    @pytest.mark.asyncio
    async def test_provisioning_crucible_keeps_ssh_check(self, patch_ssh, monkeypatch):
        async def fetch_ticket(*args, **kwargs):
            return {
                "custom_fields": {
                    "directives": {"harness": "crucible"},
                    "host_bindings": {
                        "H1": {"host": "10.0.0.1", "roles": ["client"]},
                        "H2": {"host": "10.0.0.2", "roles": ["server"]},
                    },
                }
            }

        async def assert_active(*args, **kwargs):
            return await fetch_ticket()

        monkeypatch.setenv("AGENT_NAME", "provisioning-agent")
        monkeypatch.setattr(srv, "_ticket_id", "PERF-123")
        monkeypatch.setattr(srv, "fetch_ticket", fetch_ticket)
        monkeypatch.setattr(srv, "_assert_ticket_active", assert_active)

        result = await srv.verify_ssh_path("10.0.0.1", "10.0.0.2")
        data = json.loads(result)

        assert data["reachable"] is True
        assert patch_ssh.calls


# ---------------------------------------------------------------------------
# read_remote_dir
# ---------------------------------------------------------------------------


class TestReadRemoteDir:
    @pytest.mark.asyncio
    async def test_success(self, patch_ssh, monkeypatch):
        # copy_from is on the SSHExecutor, not the module — patch it via
        # the mock already installed on srv._ssh.
        async def _fake_copy_from(host, remote_path, local_path, timeout=120):
            return SSHResult(exit_code=0, stdout="", stderr="")

        monkeypatch.setattr(srv._ssh, "copy_from", _fake_copy_from)

        result = await srv.read_remote_dir(
            "10.0.0.1", "/var/lib/crucible/run/abc/tool-data"
        )
        data = json.loads(result)
        assert data["success"] is True
        assert "local_path" in data

    @pytest.mark.asyncio
    async def test_copy_failure(self, patch_ssh, monkeypatch):
        async def _bad_copy_from(host, remote_path, local_path, timeout=120):
            return SSHResult(exit_code=1, stdout="", stderr="no such file")

        monkeypatch.setattr(srv._ssh, "copy_from", _bad_copy_from)

        result = await srv.read_remote_dir("10.0.0.1", "/nonexistent/path")
        data = json.loads(result)
        assert data["success"] is False
        assert "no such file" in data["error"]


# ---------------------------------------------------------------------------
# get_cache_topology
# ---------------------------------------------------------------------------


class TestGetCacheTopology:
    @pytest.mark.asyncio
    async def test_success(self, patch_ssh):
        topology_payload = {
            "cpus": {
                0: {
                    "cpu_id": 0,
                    "online": True,
                    "physical_package_id": 0,
                    "core_id": 0,
                    "caches": [
                        {
                            "level": 3,
                            "type": "Unified",
                            "id": 0,
                            "size": "32M",
                            "shared_cpu_list": "0-3",
                        }
                    ],
                },
                1: {
                    "cpu_id": 1,
                    "online": True,
                    "physical_package_id": 0,
                    "core_id": 1,
                    "caches": [
                        {
                            "level": 3,
                            "type": "Unified",
                            "id": 0,
                            "size": "32M",
                            "shared_cpu_list": "0-3",
                        }
                    ],
                },
                2: {
                    "cpu_id": 2,
                    "online": True,
                    "physical_package_id": 0,
                    "core_id": 2,
                    "caches": [
                        {
                            "level": 3,
                            "type": "Unified",
                            "id": 0,
                            "size": "32M",
                            "shared_cpu_list": "0-3",
                        }
                    ],
                },
                3: {
                    "cpu_id": 3,
                    "online": True,
                    "physical_package_id": 0,
                    "core_id": 3,
                    "caches": [
                        {
                            "level": 3,
                            "type": "Unified",
                            "id": 0,
                            "size": "32M",
                            "shared_cpu_list": "0-3",
                        }
                    ],
                },
            },
            "nodes": {0: "0-3"},
            "system": {
                "arch": "x86_64",
                "vendor": "AuthenticAMD",
                "model": "AMD EPYC",
            },
        }
        patch_ssh._results["python3 -c"] = SSHResult(
            exit_code=0,
            stdout=json.dumps(topology_payload),
        )
        result = await srv.get_cache_topology("10.0.0.1", socket=0)
        data = json.loads(result)
        assert data["host"] == "10.0.0.1"
        assert data["socket"] == 0
        assert data["total_ccds"] == 1
        assert data["ccds"]["0"] == [0, 1, 2, 3]
        assert data["domains"][0]["cpu_list"] == "0-3"
        assert data["domains"][0]["size"] == "32M"


# ---------------------------------------------------------------------------
# get_hardware_topology
# ---------------------------------------------------------------------------


class TestGetHardwareTopology:
    @pytest.mark.asyncio
    async def test_hardware_topology_with_nic(self, patch_ssh):
        topology_payload = {
            "cpus": {
                0: {
                    "cpu_id": 0,
                    "online": True,
                    "physical_package_id": 0,
                    "core_id": 0,
                    "thread_siblings_list": "0,4",
                    "caches": [
                        {
                            "level": 3,
                            "type": "Unified",
                            "id": 0,
                            "size": "32M",
                            "shared_cpu_list": "0-3,4-7",
                        }
                    ],
                },
                4: {
                    "cpu_id": 4,
                    "online": True,
                    "physical_package_id": 0,
                    "core_id": 0,
                    "thread_siblings_list": "0,4",
                    "caches": [
                        {
                            "level": 3,
                            "type": "Unified",
                            "id": 0,
                            "size": "32M",
                            "shared_cpu_list": "0-3,4-7",
                        }
                    ],
                },
            },
            "nodes": {0: "0-7"},
            "system": {
                "arch": "x86_64",
                "vendor": "AuthenticAMD",
                "model": "AMD EPYC",
            },
            "netdevs": {
                "eno1": {
                    "iface": "eno1",
                    "operstate": "up",
                    "mac": "52:54:00:12:34:56",
                    "speed_mbps": 10000,
                    "numa_node": 0,
                    "pci_address": "0000:01:00.0",
                    "driver": "ixgbe",
                    "ip_addresses": ["192.168.1.100"],
                }
            },
            "block_devices": {
                "nvme0n1": {
                    "device": "nvme0n1",
                    "size_gb": 1000.0,
                    "type": "SSD/NVMe",
                    "rotational": False,
                    "numa_node": 0,
                    "pci_address": "0000:04:00.0",
                    "model": "Samsung SSD 980 PRO",
                }
            },
        }
        patch_ssh._results["python3 -c"] = SSHResult(
            exit_code=0,
            stdout=json.dumps(topology_payload),
        )
        patch_ssh._results["cat /sys/class/net/eth0/device/numa_node"] = SSHResult(
            exit_code=0,
            stdout="0\n",
        )
        patch_ssh._results["readlink -f /sys/class/net/eth0/device"] = SSHResult(
            exit_code=0,
            stdout="/sys/devices/pci0000:c0/0000:c0:01.1/0000:c1:00.0\n",
        )

        result = await srv.get_hardware_topology("10.0.0.1", iface="eth0")
        data = json.loads(result)
        assert data["host"] == "10.0.0.1"
        assert data["thread_siblings"]["0"] == [0, 4]
        assert data["thread_siblings_list"]["0"] == "0,4"
        assert data["netdevs"]["eno1"]["operstate"] == "up"
        assert data["netdevs"]["eno1"]["driver"] == "ixgbe"
        assert data["netdevs"]["eno1"]["speed_mbps"] == 10000
        assert data["block_devices"]["nvme0n1"]["type"] == "SSD/NVMe"
        assert data["block_devices"]["nvme0n1"]["size_gb"] == 1000.0
        assert data["nic"]["iface"] == "eth0"
        assert data["nic"]["numa_node_int"] == 0
        assert data["nic"]["pci_address"] == "0000:c1:00.0"


class _FakeCrucibleServiceProbe:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def probe(self, controller: str, **kwargs):
        self.calls.append(("probe", {"controller": controller, **kwargs}))
        return {
            "controller": controller,
            "classification": "service_unavailable",
            "healthy": False,
        }

    async def logs(self, controller: str, **kwargs):
        self.calls.append(("logs", {"controller": controller, **kwargs}))
        return {
            "controller": controller,
            "status": "privilege_unavailable",
            "attempts": [],
        }

    async def restart(self, controller: str, **kwargs):
        self.calls.append(("restart", {"controller": controller, **kwargs}))
        return {
            "controller": controller,
            "status": "rejected",
            "reason": "approval_required",
        }


class TestCrucibleServiceTools:
    @pytest.mark.asyncio
    async def test_probe_returns_json_classification(self, monkeypatch):
        fake = _FakeCrucibleServiceProbe()

        async def context(_controller):
            return (None, fake, "token", "https", "proxy.example", 9443, True)

        monkeypatch.setattr(srv, "_ticket_id", "PERF-TEST")
        monkeypatch.setattr(
            srv,
            "_assert_ticket_active",
            AsyncMock(
                return_value={
                    "id": "PERF-TEST",
                    "custom_fields": {
                        "assigned_hardware_ips": {"controller": "controller.example"},
                        "host_bindings": {
                            "H1": {
                                "host": "controller.example",
                                "ssh_host": "controller.example",
                                "roles": ["controller"],
                            }
                        },
                    },
                }
            ),
        )
        monkeypatch.setattr(srv, "_trusted_ticket_controller", trusted_controller)
        monkeypatch.setattr(srv, "_crucible_service_context", context)

        result = json.loads(await srv.crucible_service_probe("controller.example"))

        assert result["classification"] == "service_unavailable"
        assert fake.calls[0][1]["token"] == "token"
        assert fake.calls[0][1]["port"] == 9443
        assert fake.calls[0][1]["scheme"] == "https"
        assert fake.calls[0][1]["trust"] is True

    @pytest.mark.asyncio
    async def test_logs_returns_json(self, monkeypatch):
        fake = _FakeCrucibleServiceProbe()

        async def context(_controller):
            return (None, fake, "token", "https", "proxy.example", 9443, True)

        monkeypatch.setattr(srv, "_ticket_id", "PERF-TEST")
        monkeypatch.setattr(
            srv,
            "_assert_ticket_active",
            AsyncMock(
                return_value={
                    "id": "PERF-TEST",
                    "custom_fields": {
                        "assigned_hardware_ips": {"controller": "controller.example"},
                        "host_bindings": {
                            "H1": {
                                "host": "controller.example",
                                "ssh_host": "controller.example",
                                "roles": ["controller"],
                            }
                        },
                    },
                }
            ),
        )
        monkeypatch.setattr(srv, "_trusted_ticket_controller", trusted_controller)
        monkeypatch.setattr(srv, "_crucible_service_context", context)

        result = json.loads(
            await srv.crucible_service_logs("controller.example", lines=25)
        )

        assert result["status"] == "privilege_unavailable"
        assert fake.calls[0][1]["lines"] == 25
        assert fake.calls[0][1]["token"] == "token"
