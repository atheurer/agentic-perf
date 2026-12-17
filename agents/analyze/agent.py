"""Analysis agent: investigate using existing data before provisioning hardware.

Queries external MCP tools (Domain MCP), prior ticket results, and
investigation records to answer performance questions. If the
available data is sufficient, submits findings and advances to
review. If inconclusive, explains what's missing and advances to
hardware provisioning for new measurements.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from agents.base import AgentBase
from agents.mcp_client import AgentMCPClient
from agents.skill_context import skill_context_prompt
from agents.tool_ownership import selected_harness_from_ticket
from providers.events import EventBus
from providers.llm.base import LLMProvider, LLMResponse, ToolCall, ToolDefinition

from .prompts import ANALYZE_SYSTEM_PROMPT

logger = logging.getLogger(__name__)

_LOCAL_TOOLS = [
    ToolDefinition(
        name="request_clarification",
        description=(
            "Ask the user for guidance. Pauses the ticket until the user replies."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "Question to ask"},
            },
            "required": ["question"],
        },
    ),
]


class AnalyzeAgent(AgentBase):
    """Analyze existing data to investigate performance questions."""

    def __init__(
        self,
        llm_provider: LLMProvider,
        state_store_url: str,
        event_bus: EventBus | None = None,
        skill_provider: Any | None = None,
    ) -> None:
        async def _request_clarification(question: str) -> str:
            return await self._do_request_clarification(question)

        super().__init__(
            agent_name="analyze-agent",
            llm_provider=llm_provider,
            state_store_url=state_store_url,
            tools=list(_LOCAL_TOOLS),
            tool_handlers={"request_clarification": _request_clarification},
            event_bus=event_bus,
        )
        self._skill_provider = skill_provider

    async def _do_request_clarification(self, question: str) -> str:
        if self._current_ticket_id:
            return await self._request_human_input(self._current_ticket_id, question)
        return "No ticket context available."

    def _selected_harness(self, ticket: dict[str, Any]) -> str:
        return selected_harness_from_ticket(
            ticket,
            default_harness=getattr(self._skill_provider, "default_harness", ""),
        )

    def _system_prompt(self, ticket: dict[str, Any]) -> str:
        prompt = ANALYZE_SYSTEM_PROMPT
        if self._selected_harness(ticket) == "crucible":
            prompt += "\n\n" + skill_context_prompt("harness/crucible")
        return prompt

    def _build_messages(
        self,
        ticket: dict[str, Any],
    ) -> list[dict[str, Any]]:
        cf = ticket.get("custom_fields", {})
        return [{"role": "user", "content": self._build_context(ticket, cf)}]

    async def _validate_submit_call(
        self,
        ticket_id: str,
        submit_call: ToolCall,
    ) -> str | None:
        """Reject conclusive results with no root_cause for alert-triggered tickets.

        Alert-triggered tickets (those with anomaly_context) must identify
        a root cause before analysis can be declared conclusive. Confirming
        that a regression is real is not sufficient — the agent must explain
        why it occurred, or declare inconclusive so the benchmark path can
        gather the evidence needed to do so.
        """
        payload = submit_call.input
        if not isinstance(payload, dict):
            return None
        if not payload.get("conclusive"):
            return None
        root_cause = payload.get("root_cause")
        if isinstance(root_cause, str) and root_cause.strip():
            return None

        try:
            ticket = await self._get_ticket(ticket_id)
        except Exception:
            # The review handoff checks again using the stored ticket.
            logger.warning(
                "Unable to check alert context for analysis submission on %s",
                ticket_id,
                exc_info=True,
            )
            return None
        cf = ticket.get("custom_fields", {}) if ticket else {}
        if not cf.get("anomaly_context"):
            return None

        return (
            "REJECTED: This is an alert-triggered ticket. A conclusive result "
            "requires root_cause to identify the causal change (e.g. kernel "
            "version delta, build change, configuration update). Confirming "
            "the regression is real is not sufficient. If the cause cannot be "
            "determined from available data, set conclusive=false and populate "
            "benchmark_needed_reason."
        )

    async def _handle_completion(
        self,
        ticket_id: str,
        response: LLMResponse,
    ) -> None:
        """Process the analysis result and transition the ticket."""
        analysis = self._get_submit_result(response)
        if analysis is None:
            analysis = self._parse_json_response(response.text)

        if analysis is None:
            analysis = {
                "conclusive": False,
                "finding": ("Analysis agent completed without submitting findings."),
            }

        await self._update_fields(
            ticket_id,
            {"analysis_result": analysis},
        )

        conclusive = analysis.get("conclusive", False)
        finding = analysis.get("finding", "")

        if conclusive:
            summary = f"**Analysis Complete** (conclusive)\n\n**Finding:** {finding}\n"
            root_cause = analysis.get("root_cause", "")
            if root_cause:
                summary += f"\n**Root Cause:** {root_cause}\n"
            await self._add_comment(ticket_id, summary)

            if not await self._plan_controls_next_transition(
                ticket_id,
            ):
                await self._transition_ticket(
                    ticket_id,
                    "awaiting_review",
                    comment="Analysis conclusive, advancing to review",
                )
        else:
            benchmark_info = analysis.get("benchmark_needed", {})
            reason = benchmark_info.get(
                "reason",
                "Insufficient data for conclusive analysis",
            )
            summary = (
                "**Analysis Complete** (inconclusive)\n\n"
                f"**Finding:** {finding}\n"
                f"\n**Benchmark Needed:** {reason}\n"
            )
            suggested = benchmark_info.get("suggested_params")
            if suggested:
                summary += (
                    f"\n**Suggested Parameters:** {json.dumps(suggested, indent=2)}\n"
                )
            await self._add_comment(ticket_id, summary)

            if not await self._plan_controls_next_transition(
                ticket_id,
            ):
                await self._transition_ticket(
                    ticket_id,
                    "awaiting_hardware",
                    comment=("Analysis inconclusive, need benchmark data"),
                )

    async def run(self, ticket_id: str) -> None:
        """Run the analysis agent with MCP tool connections."""
        # Connect the analysis agent's own MCP server
        server_path = str(Path(__file__).with_name("server.py"))
        ticket = await self._get_ticket(ticket_id)
        mcp = AgentMCPClient()
        mcp.set_harness_context(self._selected_harness(ticket))
        await mcp.connect_ticket_server(
            server_path,
            name="analyze",
            ticket_id=ticket_id,
            state_store_url=self.store_url,
            agent_name=self.agent_name,
        )

        # Connect external MCP servers (Domain MCP, etc.)
        from agents.mcp_client import connect_external_servers

        connected_ext, ext_tools = await connect_external_servers(mcp, "analyze")

        self._mcp = mcp

        mcp_tools = await mcp.list_tools()
        if ext_tools:
            from agents.mcp_client import filter_external_tools

            mcp_tools = filter_external_tools(
                mcp_tools, mcp._tool_routing, connected_ext, ext_tools
            )
        self._install_mcp_tools(mcp_tools)

        # Pre-fetch run info for cited run IDs so the LLM
        # has the data without needing to call get_run_info.
        self._prefetched_run_info = await self._prefetch_cited_runs(
            ticket,
        )
        # Pre-fetch artifact paths for referenced tickets.
        await self._resolve_referenced_artifacts(ticket)

        try:
            await super().run(ticket_id)
        finally:
            await mcp.disconnect()
            self._mcp = None
            self._prefetched_run_info = {}

    async def _prefetch_cited_runs(
        self,
        ticket: dict[str, Any],
    ) -> dict[str, Any]:
        """Pre-fetch run info for cited run IDs.

        Extracts run IDs from the ticket description and
        anomaly context, queries each via get_run_info,
        and returns a dict of run_id → metadata.
        """
        import re

        if not any(tool.name == "get_run_info" for tool in self.tools):
            return {}
        cf = ticket.get("custom_fields", {})
        description = ticket.get("description", "")
        anomaly = cf.get("anomaly_context", {})

        cited_ids: list[str] = []
        for match in re.findall(
            r"(?:Run|run_id|run)[:\s]+?(\d{5,})(?![\w-])",
            description,
        ):
            if match not in cited_ids:
                cited_ids.append(match)
        if anomaly.get("run_id"):
            rid = str(anomaly["run_id"])
            if rid not in cited_ids:
                cited_ids.append(rid)

        if not cited_ids or not self._mcp:
            return {}

        results: dict[str, Any] = {}
        for run_id in cited_ids:
            try:
                resp = await self._mcp.call_tool(
                    "get_run_info",
                    {"run_id": int(run_id)},
                )
                if resp:
                    data = json.loads(resp)
                    if not data.get("error"):
                        # Extract only metadata — the full
                        # payload can be hundreds of MB for
                        # boot-time-verbose runs with
                        # thousands of per-sample log entries.
                        summary = {
                            k: data[k]
                            for k in (
                                "target",
                                "os_id",
                                "build",
                                "start_time",
                                "stop_time",
                                "run_id",
                                "dataset_id",
                                "description",
                                "mode",
                                "error",
                            )
                            if k in data
                        }
                        results[run_id] = summary
                        logger.info(f"[analyze] Pre-fetched run {run_id}")
            except Exception as e:
                logger.debug(f"[analyze] Failed to pre-fetch run {run_id}: {e}")
        return results

    def _build_context(
        self,
        ticket: dict[str, Any],
        cf: dict[str, Any],
    ) -> str:
        """Build the initial context message for the LLM."""
        parts = [
            f"## Investigation: {ticket.get('summary', '')}",
            "",
            f"**Description:** {ticket.get('description', '')}",
            "",
        ]

        hypothesis = cf.get("hypothesis")
        if hypothesis:
            parts.append(f"**Hypothesis:** {hypothesis}")
            parts.append("")

        directives = cf.get("directives", {})
        if directives:
            parts.append(f"**Directives:** {json.dumps(directives, indent=2)}")
            parts.append("")

        anomaly = cf.get("anomaly_context")
        if anomaly:
            parts.append(f"**Anomaly Context:** {json.dumps(anomaly, indent=2)}")
            parts.append("")

        run_meta = cf.get("run_metadata")
        if run_meta:
            parts.append(f"**Run Metadata:** {json.dumps(run_meta, indent=2)}")
            parts.append("")

        ref_tickets = cf.get("reference_tickets", [])
        if ref_tickets:
            parts.append(f"**Reference Tickets:** {', '.join(ref_tickets)}")
            parts.append(
                "Use get_ticket_results to retrieve data from "
                "these tickets for comparison."
            )
            parts.append("")

        # Extract run IDs mentioned in the description
        # or anomaly context for direct querying
        import re

        cited_run_ids: list[str] = []
        description = ticket.get("description", "")
        # Match patterns like "Run 234571" or "run_id: 283494"
        for match in re.findall(
            r"(?:Run|run_id|run)[:\s]+?(\d{5,})(?![\w-])",
            description,
        ):
            if match not in cited_run_ids:
                cited_run_ids.append(match)
        # Also check anomaly_context.run_id
        if anomaly and anomaly.get("run_id"):
            rid = str(anomaly["run_id"])
            if rid not in cited_run_ids:
                cited_run_ids.append(rid)

        # Include pre-fetched run data if available
        prefetched = getattr(self, "_prefetched_run_info", {})
        if prefetched:
            parts.append("## Pre-Fetched Run Data")
            parts.append("")
            for rid, info in prefetched.items():
                parts.append(f"**Run {rid}:**")
                parts.append(f"```json\n{json.dumps(info, indent=2, default=str)}\n```")
                parts.append("")
        elif cited_run_ids and any(tool.name == "get_run_info" for tool in self.tools):
            parts.append(f"**Cited Run IDs:** {', '.join(cited_run_ids)}")
            parts.append(
                "Use `get_run_info` to query each run ID "
                "for metadata (target, OS, build, timing). "
                "These are specific data points referenced "
                "in the investigation."
            )
            parts.append("")

        harness = self._selected_harness(ticket)
        if harness:
            if harness == "crucible":
                parts.append(
                    "**Harness:** Crucible — retrieve applicable context through "
                    "`get_skill_context(subject='harness/crucible', "
                    "operation='bootstrap')`."
                )
            else:
                parts.append(
                    f"**Harness:** {harness} — start by reading "
                    f"the investigation methodology skill: "
                    f"`list_skill_docs('{harness}')` then "
                    f"`read_skills(docs=[{{'harness': '{harness}', "
                    f"'filename': 'investigation-methodology.md'}}])`"
                )
            parts.append("")

        parts.append(
            "Analyze the available data using the tools provided. "
            "Query external data sources, prior tickets, and "
            "investigation records. Then submit your findings "
            "via submit_analysis_result."
        )

        # Cross-ticket artifact resolution
        refs = getattr(self, "_referenced_artifacts", {})
        if refs:
            parts.append("## Referenced Ticket Artifacts")
            parts.append("")
            for rid, rinfo in refs.items():
                rdir = rinfo.get("output_dir", "")
                rrun = rinfo.get("run_id", "")
                if rdir:
                    parts.append(
                        f"**{rid}:**\n"
                        f"- output_dir: `{rdir}`\n"
                        f"- run_id: `{rrun}`\n"
                        f"Use `list_benchmark_artifacts` + "
                        f"`read_benchmark_artifact` with "
                        f"this output_dir."
                    )
                    parts.append("")

        return "\n".join(parts)
