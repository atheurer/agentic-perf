"""Platform agent — system provisioning via MCP tool pattern.

Prepares hardware for benchmark use by getting the OS running
and SSH accessible. The LLM calls a provision_platform MCP tool
which runs deterministic code internally (flash, boot, verify).

The LLM adds value by:
- Reading investigation context to adjust provisioning params
- Interpreting failure diagnostics for recovery decisions
- Escalating to HITL with actionable context

For providers that return ready hosts (AWS, pre-provisioned
QUADS), the LLM verifies and submits immediately.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from agents.base import AgentBase
from agents.mcp_client import AgentMCPClient
from providers.directives import ticket_directives
from providers.events import EventBus
from providers.llm.base import LLMProvider, LLMResponse

from .prompts import PLATFORM_SYSTEM_PROMPT

logger = logging.getLogger(__name__)


class PlatformAgent(AgentBase):
    """Platform setup via standard LLM + MCP tool pattern."""

    def __init__(
        self,
        llm_provider: LLMProvider,
        state_store_url: str,
        event_bus: EventBus | None = None,
        skill_provider=None,
        **kwargs: Any,
    ) -> None:
        self._skill_provider = skill_provider
        super().__init__(
            agent_name="platform-agent",
            llm_provider=llm_provider,
            state_store_url=state_store_url,
            event_bus=event_bus,
            tool_handlers={},
            max_iterations=10,
            **kwargs,
        )

    async def run(self, ticket_id: str) -> None:
        """Standard agent run with MCP server."""
        self._ticket_id = ticket_id

        ticket = await self._get_ticket(ticket_id)
        cf = ticket.get("custom_fields", {})
        flash_info = cf.get("jumpstarter_flash") or {}
        flash_error = flash_info.get("error", "")
        if flash_error and "image_version" in flash_error.lower():
            self._emit(
                ticket_id,
                "agent_started",
                {"reason": "missing_image_version"},
            )
            try:
                await self._add_comment(
                    ticket_id,
                    f"**Platform setup blocked — missing user input**\n\n"
                    f"{flash_error}\n\n"
                    f"Please update the ticket directives with the "
                    f"required image_version and retry.",
                )
                await self._transition_ticket(
                    ticket_id,
                    "awaiting_customer_guidance",
                    comment=(
                        "Platform agent: missing image_version — user input required"
                    ),
                )
            except Exception as exc:
                self._emit(ticket_id, "agent_error", {"reason": str(exc)})
                raise
            self._emit(ticket_id, "agent_finished")
            return

        platform_server = str(Path(__file__).with_name("server.py"))
        mcp = AgentMCPClient()
        self._mcp = mcp
        try:
            await mcp.connect_ticket_server(
                platform_server,
                name="platform",
                ticket_id=ticket_id,
                state_store_url=self.store_url,
                agent_name=self.agent_name,
            )
            mcp_tools = await mcp.list_tools()
            self._install_mcp_tools(mcp_tools)
            await super().run(ticket_id)
        finally:
            try:
                await mcp.disconnect()
            finally:
                self._mcp = None

    def _system_prompt(self, ticket: dict[str, Any]) -> str:
        return PLATFORM_SYSTEM_PROMPT

    def _build_messages(self, ticket: dict[str, Any]) -> list[dict[str, Any]]:
        cf = ticket.get("custom_fields", {})
        provider = cf.get("resource_provider", "unknown")
        metadata = cf.get("resource_provider_metadata", {})
        flash_info = cf.get("jumpstarter_flash") or {}
        directives = ticket_directives(cf)

        content = f"## Platform Setup for {ticket['id']}\n\n"
        content += f"- **Provider:** {provider}\n"

        if provider == "jumpstarter":
            content += (
                f"- **Board:** "
                f"{metadata.get('exporter_name', 'unknown')}\n"
                f"- **Lease:** "
                f"{metadata.get('lease_id', 'unknown')}\n"
            )
            if flash_info.get("error"):
                content += f"\n## Image Resolution Error\n{flash_info['error']}\n"
                if flash_info.get("available_variants"):
                    content += (
                        f"Available variants: "
                        f"{json.dumps(flash_info['available_variants'])}\n"
                    )
                content += (
                    "\nCall submit_platform_result with "
                    "platform_ready=false and include this error.\n"
                )
            elif flash_info.get("flash_command"):
                content += (
                    f"\n## Flash Command (pre-resolved)\n"
                    f"```\n{flash_info['flash_command']}\n```\n"
                    f"\nCall provision_platform to flash "
                    f"and boot the board.\n"
                )
        elif isinstance(directives, dict) and "platform_reinstall" in directives:
            ips = cf.get("assigned_hardware_ips", {})
            content += (
                f"- **Hosts:** {json.dumps(ips)}\n"
                f"- **Requested platform reinstall:** "
                f"{json.dumps(directives['platform_reinstall'])}\n"
                "\nCall provision_platform to execute the requested reinstall; "
                "submit success only if the tool reports success.\n"
            )
        else:
            ips = cf.get("assigned_hardware_ips", {})
            content += (
                f"- **Hosts:** {json.dumps(ips)}\n"
                f"\nHosts are already provisioned. Call "
                f"provision_platform to verify, then "
                f"submit_platform_result.\n"
            )

        # Include investigation context if present
        if cf.get("anomaly_context"):
            content += (
                f"\n## Investigation Context\n"
                f"{json.dumps(cf['anomaly_context'], indent=2)}\n"
            )

        user_comments = self._user_comments(ticket)
        if user_comments:
            content += "\n## Previous Comments\n"
            for comment in user_comments:
                content += f"\n**{comment['author']}:** {comment['body']}\n"

        return [{"role": "user", "content": content}]

    async def _handle_completion(
        self,
        ticket_id: str,
        response: LLMResponse,
    ) -> None:
        """Process submit_platform_result."""
        result = self._get_submit_result(response)
        if not result:
            result = self._parse_json_response(response.text)
        if not result:
            result = {
                "platform_ready": False,
                "diagnostics": "No structured output",
            }

        platform_ready = result.get("platform_ready", False)
        hosts = result.get("hosts_provisioned", [])
        ticket: dict[str, Any] | None = None
        if platform_ready:
            ticket = await self._get_ticket(ticket_id)
            directives = ticket_directives(ticket.get("custom_fields", {}))
            if "platform_reinstall" in directives:
                from agents.platform.foreman_workflow import (
                    reinstall_verified,
                    selected_hosts,
                )

                # Only durable, code-verified results authorize handoff.
                if not reinstall_verified(ticket.get("custom_fields", {})):
                    platform_ready = False
                    result["diagnostics"] = "Foreman reinstall has not been verified"
                else:
                    try:
                        if not self._mcp:
                            raise RuntimeError("Platform service unavailable")
                        raw = await self._mcp.call_tool("provision_platform", {})
                        verified = json.loads(raw)
                        if (
                            not isinstance(verified, dict)
                            or verified.get("success") is not True
                        ):
                            raise RuntimeError("Fresh platform verification failed")
                        hosts = selected_hosts(
                            ticket["custom_fields"], directives["platform_reinstall"]
                        )
                    except Exception:
                        platform_ready = False
                        hosts = []
                        result["diagnostics"] = "Fresh Foreman host verification failed"

        fields: dict[str, Any] = {
            "platform_ready": platform_ready,
        }
        if hosts:
            fields["hosts_provisioned"] = hosts
            # Only write assigned_hardware_ips for Jumpstarter
            # — that provider owns hardware identity. Other
            # providers already have roles set by the resource
            # agent (AGENTS.md field-ownership rule).
            try:
                ticket = await self._get_ticket(ticket_id)
                provider = ticket.get("custom_fields", {}).get("resource_provider", "")
            except Exception:
                ticket = None
                provider = ""
            if provider == "jumpstarter":
                cf = ticket.get("custom_fields", {})
                if "execution_model" in cf:
                    execution_model = cf["execution_model"]
                else:
                    from providers.skills.catalog import resolve_ticket_execution_model

                    execution_model = await resolve_ticket_execution_model(
                        self._skill_provider, ticket
                    )
                from providers.skills.base import EXECUTION_MODEL_DIRECT

                if execution_model == EXECUTION_MODEL_DIRECT:
                    # Direct harnesses: all discovered IPs are
                    # targets.  The orchestrator runs tools —
                    # no dedicated controller host exists.
                    fields["assigned_hardware_ips"] = {
                        "controller": "",
                        "targets": hosts,
                    }
                else:
                    # Controller harnesses: first host is the
                    # controller, rest are targets.
                    fields["assigned_hardware_ips"] = {
                        "controller": hosts[0],
                        "targets": [h for h in hosts[1:] if h != hosts[0]],
                    }
        if result.get("ssh_user"):
            fields["ssh_user"] = result["ssh_user"]
        if result.get("ssh_key_path"):
            fields["ssh_key_path"] = result["ssh_key_path"]
        if result.get("board_name"):
            fields["platform_board"] = result["board_name"]

        board = result.get("board_name", "unknown")
        if not platform_ready:
            # The ticket owns the authoritative Jumpstarter exporter name.
            # Early provisioning failures may not return a board name.
            if ticket is None:
                ticket = await self._get_ticket(ticket_id)
            cf = ticket.get("custom_fields", {})
            if (
                not result.get("board_name")
                and cf.get("resource_provider") == "jumpstarter"
            ):
                board = (
                    cf.get("resource_provider_metadata", {}).get("exporter_name")
                    or "unknown"
                )
                if board != "unknown":
                    fields["platform_board"] = board

        if result.get("flash_duration_s"):
            fields["platform_flash_duration_s"] = result["flash_duration_s"]
        if result.get("boot_duration_s"):
            fields["platform_boot_duration_s"] = result["boot_duration_s"]
        if result.get("serial_log_path"):
            fields["platform_serial_log"] = result["serial_log_path"]

        await self._update_fields(ticket_id, fields)

        if platform_ready:
            summary = "**Platform Ready**\n\n"
            if hosts:
                summary += f"- **Hosts:** {', '.join(hosts)}\n"
            if result.get("board_name"):
                summary += f"- **Board:** {result['board_name']}\n"
            await self._add_comment(ticket_id, summary)

            if not await self._plan_controls_next_transition(ticket_id):
                await self._transition_ticket(
                    ticket_id,
                    "awaiting_provision",
                    comment="Platform ready",
                )
        else:
            diag = result.get("diagnostics", "No details")
            summary = f"**Platform Setup Failed**\n\n- **Diagnostics:** {diag}\n"
            if board != "unknown":
                summary += f"- **Board:** {board}\n"
            await self._add_comment(ticket_id, summary)

            # Fleet investigation: coordinator handles
            # recording and routing to next board.
            from providers.fleet import is_fleet_investigation

            cf = ticket.get("custom_fields", {})
            if is_fleet_investigation(cf):
                await self._transition_ticket(
                    ticket_id,
                    "coordinating_fleet",
                    comment=(f"Fleet: {board} provisioning failed, coordinating"),
                )
            else:
                await self._transition_ticket(
                    ticket_id,
                    "awaiting_customer_guidance",
                    comment="Platform setup failed",
                )
