"""Tests for agents/benchmark/arcaflow_plugin_server.py."""

from __future__ import annotations

import json
import re
from unittest.mock import AsyncMock

import pytest

from agents.benchmark.arcaflow_plugin_server import (
    _validate_plugin_host,
    _validate_plugin_image,
)


class TestPluginImageValidation:
    def test_valid_image(self):
        ok, _ = _validate_plugin_image(
            "quay.io/arcalot/arcaflow-plugin-sysbench:latest"
        )
        assert ok

    def test_valid_image_with_digest(self):
        ok, _ = _validate_plugin_image(
            "quay.io/arcalot/arcaflow-plugin-fio@sha256:" + "a" * 64
        )
        assert ok

    def test_rejects_empty(self):
        ok, msg = _validate_plugin_image("")
        assert not ok
        assert "non-empty" in msg

    def test_rejects_none(self):
        ok, msg = _validate_plugin_image(None)  # type: ignore[arg-type]
        assert not ok

    def test_rejects_shell_injection(self):
        ok, msg = _validate_plugin_image(
            "quay.io/arcalot/arcaflow-plugin-fio:latest; rm -rf /"
        )
        assert not ok
        assert "quay.io/arcalot/arcaflow-plugin" in msg

    def test_rejects_non_arcalot_registry(self):
        ok, _ = _validate_plugin_image("docker.io/malicious/arcaflow-plugin-fio:latest")
        assert not ok

    def test_rejects_path_traversal(self):
        ok, _ = _validate_plugin_image(
            "quay.io/arcalot/../evil/arcaflow-plugin-fio:latest"
        )
        assert not ok


class TestPluginHostValidation:
    def test_rejects_empty(self):
        ok, msg = _validate_plugin_host("")
        assert not ok
        assert "No target" in msg

    def test_rejects_unassigned_host(self):
        ok, msg = _validate_plugin_host("10.0.0.99")
        assert not ok
        assert "not assigned" in msg


@pytest.mark.asyncio
async def test_plugin_execute_rechecks_key_policy_before_podman(monkeypatch):
    """A no_changes PATCH after the initial check must stop plugin execution."""
    import agents.benchmark.arcaflow_plugin_server as plugin
    import agents.server_utils as server_utils
    from tests.conftest import MockSSHExecutor

    allow = {
        "custom_fields": {
            "directives": {"harness": "arcaflow-plugins"},
            "assigned_hardware_ips": {"controller": "10.0.0.10"},
        }
    }
    restricted = {
        "custom_fields": {
            "directives": {
                "harness": "arcaflow-plugins",
                "ssh_key_management": "no_changes",
            },
            "assigned_hardware_ips": {"controller": "10.0.0.10"},
        }
    }
    ssh = MockSSHExecutor()

    async def initial_ticket(*_args, **_kwargs):
        return allow

    async def refreshed_ticket(_ticket_id: str | None = None):
        return restricted

    monkeypatch.setenv("TICKET_ID", "PERF-PLUGIN-RACE")
    monkeypatch.setattr(plugin, "_initialized", True)
    monkeypatch.setattr(plugin, "_ssh", ssh)
    monkeypatch.setattr(plugin, "_ticket", allow)
    monkeypatch.setattr(plugin, "fetch_ticket", initial_ticket)
    monkeypatch.setattr(server_utils, "fetch_ticket", refreshed_ticket)

    result = json.loads(
        await plugin.execute_arcaflow_plugin(
            "quay.io/arcalot/arcaflow-plugin-fio:latest",
            "run",
            {},
            host="10.0.0.10",
        )
    )

    assert result["status"] == "rejected"
    assert result["reason_code"] == "ssh_key_management_restricted"
    assert ssh.calls == []


@pytest.mark.asyncio
async def test_plugin_schema_rejects_no_changes_before_any_ssh(monkeypatch):
    """get_plugin_schema must not query the remote image under no_changes."""
    import agents.benchmark.arcaflow_plugin_server as plugin
    from tests.conftest import MockSSHExecutor

    restricted = {
        "custom_fields": {
            "directives": {
                "harness": "arcaflow-plugins",
                "ssh_key_management": "no_changes",
            },
            "assigned_hardware_ips": {"controller": "10.0.0.10"},
        }
    }
    ssh = MockSSHExecutor()

    async def ticket(*_args, **_kwargs):
        return restricted

    monkeypatch.setenv("TICKET_ID", "PERF-PLUGIN-SCHEMA")
    monkeypatch.setattr(plugin, "_initialized", True)
    monkeypatch.setattr(plugin, "_ssh", ssh)
    monkeypatch.setattr(plugin, "_ticket", restricted)
    monkeypatch.setattr(plugin, "fetch_ticket", ticket)

    result = json.loads(
        await plugin.get_plugin_schema(
            "quay.io/arcalot/arcaflow-plugin-fio:latest",
            host="10.0.0.10",
        )
    )

    assert result["status"] == "rejected"
    assert result["reason_code"] == "ssh_key_management_restricted"
    assert ssh.calls == []


@pytest.mark.asyncio
async def test_plugin_execute_rechecks_key_policy_after_which_podman(monkeypatch):
    """A no_changes PATCH during `which podman` must stop before input/launch."""
    import agents.benchmark.arcaflow_plugin_server as plugin
    import agents.server_utils as server_utils
    from tests.conftest import MockSSHExecutor, SSHResult

    allow = {
        "custom_fields": {
            "directives": {"harness": "arcaflow-plugins"},
            "assigned_hardware_ips": {"controller": "10.0.0.10"},
        }
    }
    restricted = {
        "custom_fields": {
            "directives": {
                "harness": "arcaflow-plugins",
                "ssh_key_management": "no_changes",
            },
            "assigned_hardware_ips": {"controller": "10.0.0.10"},
        }
    }
    state = {"restricted": False}

    async def refreshed_ticket(_ticket_id: str | None = None):
        return restricted if state["restricted"] else allow

    class FlipOnWhichSSH(MockSSHExecutor):
        async def run(
            self, host, command, timeout=300, mutating=None, **_kwargs
        ) -> SSHResult:
            result = await super().run(
                host, command, timeout=timeout, mutating=mutating
            )
            if command == "which podman":
                state["restricted"] = True
            return result

    ssh = FlipOnWhichSSH()
    monkeypatch.setenv("TICKET_ID", "PERF-PLUGIN-EXEC-RACE")
    monkeypatch.setattr(plugin, "_initialized", True)
    monkeypatch.setattr(plugin, "_ssh", ssh)
    monkeypatch.setattr(plugin, "_ticket", allow)
    monkeypatch.setattr(plugin, "fetch_ticket", refreshed_ticket)
    monkeypatch.setattr(server_utils, "fetch_ticket", refreshed_ticket)
    monkeypatch.setattr(
        server_utils,
        "claim_host_bindings_launch_fence",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        server_utils,
        "release_host_bindings_launch_fence",
        AsyncMock(return_value=None),
    )

    result = json.loads(
        await plugin.execute_arcaflow_plugin(
            "quay.io/arcalot/arcaflow-plugin-fio:latest",
            "run",
            {},
            host="10.0.0.10",
        )
    )

    assert result["status"] == "rejected"
    assert result["reason_code"] == "ssh_key_management_restricted"
    assert [call["command"] for call in ssh.calls] == ["which podman"]


@pytest.mark.asyncio
async def test_plugin_input_is_staged_with_stdin_not_a_heredoc(monkeypatch):
    """Hostile input must travel as stdin_data, never in the shell command."""
    import agents.benchmark.arcaflow_plugin_server as plugin
    import agents.server_utils as server_utils
    from tests.conftest import MockSSHExecutor, SSHResult

    allow = {
        "id": "PERF-PLUGIN-STDIN",
        "custom_fields": {
            "directives": {"harness": "arcaflow-plugins"},
            "assigned_hardware_ips": {"controller": "10.0.0.10"},
        },
    }
    hostile = "ARCAEOF\n; rm -rf / `id` 'single' \"double\" $(touch /tmp/pwned)"

    class CaptureSSH(MockSSHExecutor):
        async def run(
            self, host, command, timeout=300, mutating=None, **kwargs
        ) -> SSHResult:
            self.calls.append(
                {
                    "method": "run",
                    "host": host,
                    "command": command,
                    "stdin_data": kwargs.get("stdin_data"),
                }
            )
            return SSHResult(exit_code=0, stdout="ok")

    ssh = CaptureSSH()

    async def ticket(*_args, **_kwargs):
        return allow

    monkeypatch.setenv("TICKET_ID", allow["id"])
    monkeypatch.setattr(plugin, "_initialized", True)
    monkeypatch.setattr(plugin, "_ssh", ssh)
    monkeypatch.setattr(plugin, "_ticket", allow)
    monkeypatch.setattr(plugin, "fetch_ticket", ticket)
    monkeypatch.setattr(server_utils, "fetch_ticket", ticket)
    monkeypatch.setattr(
        server_utils,
        "claim_host_bindings_launch_fence",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        server_utils,
        "release_host_bindings_launch_fence",
        AsyncMock(return_value=None),
    )

    result = json.loads(
        await plugin.execute_arcaflow_plugin(
            "quay.io/arcalot/arcaflow-plugin-fio:latest",
            "run",
            {"payload": hostile},
            host="10.0.0.10",
        )
    )

    assert result["status"] == "completed"
    staging = [
        call
        for call in ssh.calls
        if call["command"].startswith("cat > /tmp/arcaflow-input-")
    ]
    assert len(staging) == 1
    assert re.fullmatch(
        r"cat > /tmp/arcaflow-input-[0-9a-f]{8}\.yaml", staging[0]["command"]
    )
    assert staging[0]["stdin_data"] is not None
    assert b"ARCAEOF" in staging[0]["stdin_data"]
    assert "ARCAEOF" not in staging[0]["command"]
    assert ";" not in staging[0]["command"]
    assert "`" not in staging[0]["command"]
    assert all("<<" not in call["command"] for call in ssh.calls)
