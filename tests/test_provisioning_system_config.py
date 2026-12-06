"""Tests for post-flash system_config directives in provisioning agent."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agents.provisioning.agent import ProvisioningAgent


class TestProvisioningSystemConfig:
    """Tests for system_config post-flash provisioning configuration."""

    @pytest.fixture
    def agent(self) -> ProvisioningAgent:
        agent = ProvisioningAgent(
            llm_provider=AsyncMock(),
            state_store_url="http://localhost:8090",
        )
        agent._update_fields = AsyncMock()
        agent._add_comment = AsyncMock()
        return agent

    @pytest.mark.asyncio
    @patch("asyncio.create_subprocess_exec")
    async def test_apply_system_config_success(self, mock_create, agent):
        """Test happy path with write_file and run_command."""
        mock_proc = AsyncMock()
        mock_proc.returncode = 0
        mock_proc.communicate.return_value = (b"stdout_msg", b"stderr_msg")
        mock_create.return_value = mock_proc

        config_ops = [
            {
                "action": "write_file",
                "path": "/etc/foo.conf",
                "content": "some content\n",
            },
            {
                "action": "run_command",
                "command": "systemctl daemon-reload",
                "timeout": 15,
            },
        ]
        cf = {
            "assigned_hardware_ips": {"controller": "192.168.1.10"},
            "ssh_user": "testuser",
            "ssh_password": "testpassword",
        }

        await agent._apply_system_config(
            ticket_id="T123",
            hosts=["192.168.1.10"],
            config_ops=config_ops,
            cf=cf,
        )

        # Verify ssh runs were called (mkdir, write_file, run_command)
        assert mock_create.call_count == 3

        # Verify status reports saved on ticket
        agent._update_fields.assert_called_once_with(
            "T123",
            {
                "system_config_applied": [
                    "write_file: /etc/foo.conf",
                    "run_command: systemctl daemon-reload -> stdout_msg",
                ],
                "system_config_errors": [],
            },
        )
        assert agent._add_comment.call_count == 1

    @pytest.mark.asyncio
    @patch("asyncio.create_subprocess_exec")
    async def test_apply_system_config_failures(self, mock_create, agent):
        """Test failing commands are logged as errors instead of crashing."""
        mock_proc = AsyncMock()
        mock_proc.returncode = 1
        mock_proc.communicate.return_value = (b"", b"permission denied")
        mock_create.return_value = mock_proc

        config_ops = [
            {
                "action": "run_command",
                "command": "systemctl restart missing.service",
            },
            {
                "action": "unknown_action",
            },
        ]

        await agent._apply_system_config(
            ticket_id="T123",
            hosts=["192.168.1.10"],
            config_ops=config_ops,
            cf={"assigned_hardware_ips": {"controller": "192.168.1.10"}},
        )

        agent._update_fields.assert_called_once_with(
            "T123",
            {
                "system_config_applied": [],
                "system_config_errors": [
                    "Op 0: run_command 'systemctl restart missing.service' failed (exit 1): permission denied",
                    "Op 1: unknown action 'unknown_action'",
                ],
            },
        )

    @pytest.mark.asyncio
    @patch("asyncio.create_subprocess_exec")
    async def test_apply_system_config_jumpstarter_host_resolution(
        self, mock_create, agent
    ):
        """Test resolving hosts starting with 'jumpstarter:'."""
        mock_proc = AsyncMock()
        mock_proc.returncode = 0
        mock_proc.communicate.return_value = (b"", b"")
        mock_create.return_value = mock_proc

        config_ops = [
            {
                "action": "run_command",
                "command": "hostname",
            }
        ]
        cf = {
            "assigned_hardware_ips": {
                "controller": "10.0.0.5",
            }
        }

        await agent._apply_system_config(
            ticket_id="T123",
            hosts=["jumpstarter:node-1"],
            config_ops=config_ops,
            cf=cf,
        )

        # Check that ssh was called with resolved host
        mock_create.assert_any_call(
            "sshpass",
            "-p",
            "password",
            "ssh",
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "root@10.0.0.5",
            "hostname",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

    @pytest.mark.asyncio
    async def test_apply_system_config_invalid_types(self, agent):
        """Test that malformed datatypes for config_ops are handled gracefully."""
        # config_ops is not a list
        await agent._apply_system_config(
            ticket_id="T123",
            hosts=["192.168.1.10"],
            config_ops="not a list",
            cf={"assigned_hardware_ips": {"controller": "192.168.1.10"}},
        )
        agent._add_comment.assert_any_call(
            "T123",
            "**System Configuration Error:** system_config must be a list, got `str`",
        )

        # list contains elements that are not dicts
        agent._add_comment.reset_mock()
        await agent._apply_system_config(
            ticket_id="T123",
            hosts=["192.168.1.10"],
            config_ops=["not a dict"],
            cf={"assigned_hardware_ips": {"controller": "192.168.1.10"}},
        )
        agent._update_fields.assert_any_call(
            "T123",
            {
                "system_config_applied": [],
                "system_config_errors": [
                    "Op 0: expected dictionary configuration, got str"
                ],
            },
        )

    @pytest.mark.asyncio
    @patch("asyncio.create_subprocess_exec")
    async def test_apply_system_config_timeout_kill(self, mock_create, agent):
        """Test subprocess is terminated/killed on timeout to prevent connections/process leaks."""
        mock_proc = AsyncMock()
        mock_proc.kill = MagicMock()
        mock_proc.wait = AsyncMock()
        mock_proc.communicate.side_effect = asyncio.TimeoutError
        mock_create.return_value = mock_proc

        config_ops = [
            {
                "action": "run_command",
                "command": "sleep 100",
                "timeout": 1,
            }
        ]

        await agent._apply_system_config(
            ticket_id="T123",
            hosts=["192.168.1.10"],
            config_ops=config_ops,
            cf={"assigned_hardware_ips": {"controller": "192.168.1.10"}},
        )

        # Verify kill was called
        mock_proc.kill.assert_called_once()
        # Verify wait was called to reap/cleanup the process
        mock_proc.wait.assert_called_once()

        # Verify timeout error was logged
        agent._update_fields.assert_called_once_with(
            "T123",
            {
                "system_config_applied": [],
                "system_config_errors": ["Op 0: run_command timed out after 1s"],
            },
        )

    @pytest.mark.asyncio
    @patch("asyncio.create_subprocess_exec")
    async def test_read_only_target_blocks_shell_configuration(
        self, mock_create, agent
    ):
        await agent._apply_system_config(
            "T123",
            ["sut"],
            [{"action": "run_command", "command": "dnf install -y jq"}],
            {"assigned_hardware_ips": {"targets": ["sut"]}},
        )
        mock_create.assert_not_called()
        fields = agent._update_fields.await_args.args[1]
        assert not fields["system_config_applied"]
        assert "read-only for the target" in fields["system_config_errors"][0]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "change",
        [
            "narrowed",
            "reclassified",
            "refresh_error",
            "no_config",
            "removed",
            "unchanged",
        ],
    )
    async def test_run_authorizes_system_config_from_current_ticket(
        self, agent, change
    ):
        initial = {
            "resource_provider": "jumpstarter",
            "platform_ready": True,
            "hosts_provisioned": ["node"],
            "assigned_hardware_ips": {"controller": "node"},
            "directives": {
                "package_mutation": {"controller": "allow"},
                "system_config": [
                    {
                        "action": "write_file",
                        "path": "/etc/example.conf",
                        "content": "enabled",
                    },
                    {"action": "run_command", "command": "hostname"},
                ],
            },
        }
        if change == "no_config":
            del initial["directives"]["system_config"]
        current = deepcopy(initial)
        if change == "removed":
            del current["directives"]["system_config"]
        if change == "narrowed":
            current["directives"]["package_mutation"]["controller"] = "read_only"
        if change == "reclassified":
            current["assigned_hardware_ips"] = {"targets": ["node"]}

        async def save_fields(ticket_id, updates):
            current.update(updates)

        refresh = (
            OSError("ticket unavailable")
            if change in {"no_config", "refresh_error"}
            else {"custom_fields": current}
        )
        agent._get_ticket = AsyncMock(
            side_effect=[
                {"custom_fields": initial},
                refresh,
                {"custom_fields": current},
            ]
        )
        agent._update_fields.side_effect = save_fields
        agent._transition_ticket = AsyncMock()
        agent._auto_complete_jumpstarter = AsyncMock()
        agent._is_self_installing = AsyncMock(return_value=True)
        with (
            patch("agents.provisioning.agent.AgentMCPClient", return_value=AsyncMock()),
            patch("asyncio.create_subprocess_exec", new_callable=AsyncMock) as ssh,
        ):
            ssh.return_value.returncode = 0
            ssh.return_value.communicate.return_value = (b"", b"")
            await agent.run("T123")

        if change in {"no_config", "removed"}:
            ssh.assert_not_called()
            agent._auto_complete_jumpstarter.assert_awaited_once()
            agent._transition_ticket.assert_not_awaited()
            assert agent._get_ticket.await_count == (1 if change == "no_config" else 2)
        elif change == "unchanged":
            assert ssh.await_count == 3
            assert current["system_config_applied"] == [
                "write_file: /etc/example.conf",
                "run_command: hostname",
            ]
            agent._auto_complete_jumpstarter.assert_awaited_once()
            agent._transition_ticket.assert_not_awaited()
        else:
            ssh.assert_not_called()
            agent._auto_complete_jumpstarter.assert_not_awaited()
            assert agent._transition_ticket.await_args.args == (
                "T123",
                "awaiting_customer_guidance",
            )
            if change == "refresh_error":
                assert (
                    "Could not refresh"
                    in agent._transition_ticket.await_args.kwargs["comment"]
                )
            else:
                role = "controller" if change == "narrowed" else "target"
                assert f"read-only for the {role}" in current["system_config_errors"][0]
