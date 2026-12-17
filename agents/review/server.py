"""FastMCP server for review agent tools.

Exposes result-retrieval, skill/doc, and config tools over stdio.
SSH credentials are resolved from the ticket via _ensure_init(),
never passed as tool parameters — this is a security improvement
over the original mcp_server.py which exposed ssh_key_path to the LLM.

Run directly:  python agents/review/server.py
Connected via: AgentMCPClient (agents/mcp_client.py)
"""

import asyncio
import json
import logging
import os
import sys
from functools import partial
from pathlib import Path
from typing import Any

_project_root = str(Path(__file__).resolve().parents[2])
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)

from agents import crucible_evidence as evidence
from agents import crucible_tools
from agents.crucible_mcp import CrucibleMCPAdapter, CrucibleMCPError
from agents.crucible_tools import (
    assigned_or_registry_controller as _assigned_or_registry_controller,
)
from agents.crucible_tools import (
    call_crucible_tool as _call_crucible_tool,
)
from agents.crucible_tools import (
    error_json as _error_json,
)
from agents.crucible_tools import (
    list_crucible_tools as _list_crucible_tools,
)
from agents.crucible_tools import (
    registry_controller as _registry_controller_impl,
)
from agents.mcp_audit import create_ticket_mcp
from agents.mcp_client import MCPToolCallError, _exception_leaves
from agents.server_utils import (
    build_crucible_context_gateway,
    build_repo_cache,
    build_skill_provider_async,
    build_ssh_from_ticket,
    controller_context_gateway,
    crucible_context_gateway,
    crucible_controller_root,
    read_skill_documents,
    ticket_controller_host,
    ticket_state_headers,
)
from agents.skill_gateway import (
    SKILL_GATEWAY_TOOL_DESCRIPTION,
    organization_manages_harness,
    skill_config_view,
    skill_context_gateway,
)
from providers.crucible_runs import (
    find_local_crucible_run,
    get_local_crucible_run_summary,
    page_runfile_text,
    read_crucible_runfile,
    redact_runfile_text,
    validate_crucible_run_path,
)
from providers.execution import AuditedAsyncHTTPClient

logger = logging.getLogger(__name__)

mcp = create_ticket_mcp("review-agent")


def _registry_controller(ticket: dict[str, Any]) -> str | None:
    """Unique app-registered controller host (see agents.crucible_tools)."""
    return _registry_controller_impl(ticket)


def _review_assigned_controller(ticket: dict[str, Any]) -> str | None:
    """Assigned controller from allocation fields, else the registry entry."""
    return _assigned_or_registry_controller(ticket)


SKILLS_DIR = Path(__file__).resolve().parent.parent.parent / "skills"

# Module-level globals — lazily initialized by _ensure_init()
_initialized = False
_cdm_initialized = False
_cdm_init_lock = asyncio.Lock()
_ssh = None
_skill_provider = None
_crucible_context = None
_repo_cache = None
_ticket: dict[str, Any] = {}
_crucible_mcp: CrucibleMCPAdapter | None = None


async def _ensure_init():
    """Lazily initialize providers and SSH from env vars on first tool call."""
    global \
        _initialized, \
        _ssh, \
        _skill_provider, \
        _crucible_context, \
        _repo_cache, \
        _ticket, \
        _crucible_mcp
    if _initialized:
        return
    async with _cdm_init_lock:
        if _initialized:
            return
        ssh, ticket = await build_ssh_from_ticket()
        provider = await build_skill_provider_async(skill_phase="review")
        context = build_crucible_context_gateway(catalog_only=False)
        try:
            repo_cache = await build_repo_cache()
        except Exception:
            repo_cache = None
        _ssh, _ticket, _skill_provider, _crucible_context, _repo_cache = (
            ssh,
            ticket,
            provider,
            context,
            repo_cache,
        )
        controller = _review_assigned_controller(ticket)
        ticket_id = str(ticket.get("id") or os.environ.get("TICKET_ID", ""))
        if controller and ticket_id:
            _crucible_mcp = CrucibleMCPAdapter.from_config(
                controller=controller,
                ticket_id=ticket_id,
                agent_id="review-agent",
            )
        _initialized = True


async def _ensure_cdm_init():
    """Load ticket and review configuration without resolving SSH credentials."""
    global _cdm_initialized, _ticket, _skill_provider, _crucible_mcp
    if _initialized or _cdm_initialized:
        return
    async with _cdm_init_lock:
        if _initialized or _cdm_initialized:
            return
        ticket_id = os.environ.get("TICKET_ID", "")
        if ticket_id:
            store_url = os.environ.get("STATE_STORE_URL", "http://localhost:8090")
            async with AuditedAsyncHTTPClient(
                timeout=15.0, headers=ticket_state_headers()
            ) as client:
                response = await client.get(f"{store_url}/api/v1/tickets/{ticket_id}")
                response.raise_for_status()
                ticket = response.json()
        else:
            ticket = {}
        provider = await build_skill_provider_async(skill_phase="review")
        _ticket = ticket
        _skill_provider = provider
        controller = _review_assigned_controller(ticket)
        ticket_id = str(ticket.get("id") or os.environ.get("TICKET_ID", ""))
        if controller and ticket_id:
            _crucible_mcp = CrucibleMCPAdapter.from_config(
                controller=controller,
                ticket_id=ticket_id,
                agent_id="review-agent",
            )
        _cdm_initialized = True


# ---------------------------------------------------------------------------
# Skill / Doc tools
# ---------------------------------------------------------------------------


@mcp.tool(description=SKILL_GATEWAY_TOOL_DESCRIPTION)
async def get_skill_context(
    subject: str,
    operation: str = "bootstrap",
    ref: str = "",
    path: str = "",
    from_ref: str = "",
    query: str = "",
    max_bytes: int = 16384,
    offset_bytes: int = 0,
    cursor: str = "",
) -> str:
    """Retrieve guidance through server-owned subject and source bindings."""
    await _ensure_init()
    return await skill_context_gateway(
        _skill_provider,
        ticket_id=os.environ.get("TICKET_ID", ""),
        agent_name="review-agent",
        phase="review",
        ssh=_ssh,
        controller_host=_review_assigned_controller(_ticket),
        mcp_adapter=_crucible_mcp,
        subject=subject,
        operation=operation,
        ref=ref,
        path=path,
        from_ref=from_ref,
        query=query,
        max_bytes=max_bytes,
        offset_bytes=offset_bytes,
        cursor=cursor,
        local_skills_dir=SKILLS_DIR,
        repo_cache=_repo_cache,
    )


@mcp.tool()
async def read_skills(docs: list[dict]) -> str:
    """Read one or more skill documents in one call. Each entry in docs must be a dict with 'harness' and 'filename' (e.g. [{'harness': 'zathras', 'filename': 'local-config-guide.md'}]). These may contain guidance on interpreting results for specific harnesses or benchmarks."""
    await _ensure_init()
    results = []
    for doc in docs:
        harness = doc.get("harness") or doc.get("category", "")
        filename = doc.get("filename") or doc.get("name", "")
        if isinstance(harness, str) and harness.strip().lower() == "crucible":
            results.append(
                {
                    "found": False,
                    "harness": harness,
                    "filename": filename,
                    "message": (
                        "Use get_skill_context(subject='harness/crucible', "
                        "operation='bootstrap')."
                    ),
                }
            )
        elif harness == "kube-burner":
            results.append(
                {
                    "found": False,
                    "harness": harness,
                    "filename": filename,
                    "message": (
                        "Use get_skill_context(subject='harness/kube-burner', "
                        "operation='bootstrap')."
                    ),
                }
            )
        else:
            results.extend(read_skill_documents(SKILLS_DIR, [doc]))
    return json.dumps(results)


async def _get_crucible_benchmark_context_tool(
    operation: str = "bootstrap",
    path: str = "",
    query: str = "",
    max_bytes: int = 16384,
    offset_bytes: int = 0,
) -> str:
    """Use generic context primitives for the designated Crucible controller."""
    await _ensure_init()
    if operation not in {"bootstrap", "read", "search"}:
        return json.dumps(
            {
                "found": False,
                "operation": operation,
                "reason": "unsupported_operation",
                "guidance": "Use bootstrap, read, or search.",
            }
        )
    return await controller_context_gateway(
        ssh=_ssh,
        controller_host=_review_assigned_controller(_ticket),
        mcp_adapter=_crucible_mcp,
        install_root=crucible_controller_root(),
        ticket_id=os.environ.get("TICKET_ID", ""),
        agent_name="review-agent",
        phase="review",
        operation=operation,
        path=path,
        query=query,
        benchmark="",
        include_alternates=False,
        max_bytes=max_bytes,
        offset_bytes=offset_bytes,
    )


async def _legacy_get_crucible_benchmark_context(
    benchmark: str = "",
    operation: str = "list",
    namespace: str = "all",
    path: str = "",
    subject_area: str | list[str] = "all",
    include_alternates: bool = False,
    query: str = "",
    max_bytes: int = 16384,
    offset_bytes: int = 0,
) -> str:
    """Compatibility implementation for pre-gateway internal callers."""
    await _ensure_init()
    if operation in {"bootstrap", "list", "read", "search"}:
        gateway_operation = "manifest" if operation == "list" else operation
        return await controller_context_gateway(
            ssh=_ssh,
            controller_host=_review_assigned_controller(_ticket),
            mcp_adapter=_crucible_mcp,
            install_root=crucible_controller_root(),
            ticket_id=os.environ.get("TICKET_ID", ""),
            agent_name="review-agent",
            phase="review",
            benchmark=benchmark,
            operation=gateway_operation,
            path=path,
            query=query,
            include_alternates=include_alternates,
            max_bytes=max_bytes,
            offset_bytes=offset_bytes,
        )
    return await crucible_context_gateway(
        _crucible_context,
        ticket_id=os.environ.get("TICKET_ID", ""),
        agent_name="review-agent",
        phase="review",
        benchmark=benchmark,
        operation=operation,
        namespace=namespace,
        path=path,
        subject_area=subject_area,
        include_alternates=include_alternates,
        query=query,
        max_bytes=max_bytes,
        offset_bytes=offset_bytes,
    )


async def get_crucible_benchmark_context(*args, **kwargs) -> str:
    """Compatibility wrapper for direct in-process callers only."""
    return await _legacy_get_crucible_benchmark_context(*args, **kwargs)


@mcp.tool()
async def list_harness_docs(harness: str) -> str:
    """List documentation files available for a benchmark harness. Use this to discover reference material about result formats and interpretation."""
    await _ensure_init()
    if isinstance(harness, str) and harness.strip().lower() == "crucible":
        return json.dumps(
            {
                "found": False,
                "message": "Use get_skill_context(subject='harness/crucible', operation='bootstrap').",
            }
        )
    if harness == "kube-burner":
        return json.dumps(
            {
                "harness": harness,
                "docs": [],
                "message": "Use get_skill_context(subject='harness/kube-burner', operation='bootstrap').",
            }
        )
    if not _repo_cache:
        return json.dumps({"status": "error", "message": "No repo cache configured"})
    docs = _repo_cache.list_docs(harness, subdirs=["docs", "config"])
    return json.dumps({"harness": harness, "docs": docs})


@mcp.tool()
async def read_harness_doc(harness: str, doc_path: str) -> str:
    """Read a documentation file from a benchmark harness repository (e.g. harness='crucible', doc_path='docs/how-run-files-work.md'). Use this to learn about result formats, metric interpretation, or any other harness-specific details."""
    await _ensure_init()
    if not _repo_cache:
        return json.dumps({"status": "error", "message": "No repo cache configured"})
    if not harness and "/" in doc_path:
        harness, doc_path = doc_path.strip().lstrip("/").split("/", 1)
    if isinstance(harness, str) and harness.strip().lower() == "crucible":
        return json.dumps(
            {
                "found": False,
                "message": "Use get_skill_context(subject='harness/crucible', operation='bootstrap').",
            }
        )
    if harness == "kube-burner":
        return json.dumps(
            {
                "status": "gateway_required",
                "message": "Use get_skill_context(subject='harness/kube-burner', operation='bootstrap').",
            }
        )
    content = _repo_cache.read_file(harness, doc_path)
    if content is None:
        return json.dumps({"status": "not_found", "harness": harness, "path": doc_path})
    return json.dumps({"status": "ok", "path": doc_path, "content": content[:15000]})


# ---------------------------------------------------------------------------
# MCP-backed result and indexed-metric tools
# ---------------------------------------------------------------------------


def _mcp_controller_error_with_ssh_fallback_failure(exc: Exception) -> str:
    """Keep the primary MCP setup/transport cause when its SSH fallback fails."""
    try:
        payload = json.loads(
            evidence.mcp_controller_error(
                exc,
                "The Crucible MCP summary request failed.",
                fallback_reason="summary_query_failed",
            )
        )
    except (TypeError, json.JSONDecodeError):
        payload = {
            "status": "error",
            "reason": "mcp_transport_error",
            "message": "The Crucible MCP summary request failed.",
        }
    if not isinstance(payload, dict):
        payload = {
            "status": "error",
            "reason": "mcp_transport_error",
            "message": "The Crucible MCP summary request failed.",
        }
    payload["ssh_fallback_error"] = (
        "The authorized SSH historical run lookup also failed."
    )
    return json.dumps(payload)


async def _review_adapter(
    controller: str,
    *,
    allow_missing: bool = False,
    run_ids: str | list[str] | tuple[str, ...] | None = None,
) -> tuple[Any | None, str | None]:
    """Resolve the controller from a freshly fetched ticket snapshot."""
    global _ticket, _crucible_mcp
    ticket_id = str(os.environ.get("TICKET_ID") or (_ticket or {}).get("id") or "")
    if ticket_id:
        try:
            async with AuditedAsyncHTTPClient(
                timeout=15.0, headers=ticket_state_headers()
            ) as client:
                response = await client.get(
                    f"{os.environ.get('STATE_STORE_URL', 'http://localhost:8090')}"
                    f"/api/v1/tickets/{ticket_id}"
                )
                response.raise_for_status()
                fresh_ticket = response.json()
            if (
                not isinstance(fresh_ticket, dict)
                or fresh_ticket.get("id") != ticket_id
            ):
                raise ValueError("ticket response did not match the owning ticket")
            if (
                str(fresh_ticket.get("status") or "").casefold()
                in crucible_tools.INACTIVE_STATUSES
            ):
                return None, evidence.controller_error(
                    "ticket_inactive", "The owning ticket is no longer active."
                )
            _ticket = fresh_ticket
        except Exception:
            logger.exception(
                "Could not refresh ticket before resolving review controller"
            )
            return None, evidence.controller_error(
                "ticket_state_unavailable",
                "Current ticket state is unavailable; controller resolution failed closed.",
            )

    if crucible_tools.analysis_ticket(_ticket):
        try:
            return await crucible_tools.named_run_adapter(
                "review-agent", _ticket, controller, run_ids or []
            ), None
        except Exception as exc:
            return None, evidence.mcp_controller_error(
                exc, "Unable to resolve the review controller."
            )
    assigned_controller = _review_assigned_controller(_ticket)
    if not ticket_id and not (_ticket or {}).get("id"):
        # Preserve direct in-process callers that have no ticket identity.
        # Authenticated agent sessions always carry a ticket ID and must use
        # the app-owned controller binding below.
        assigned_controller = (
            controller.strip() if isinstance(controller, str) else None
        )
        resolved_controller, error = assigned_controller, None
    else:
        fields = _ticket.get("custom_fields") if isinstance(_ticket, dict) else None
        bindings = fields.get("host_bindings", {}) if isinstance(fields, dict) else {}
        from providers.host_identity import resolve_app_host_reference

        resolved_controller, error = resolve_app_host_reference(
            controller,
            bindings,
            role="controller",
            allow_exact_hosts={assigned_controller} if assigned_controller else set(),
            identity_field="ssh_host",
        )
        if error and not (isinstance(bindings, dict) and bindings):
            legacy_controller = _legacy_review_controller(controller, _ticket, run_ids)
            if legacy_controller is not None:
                resolved_controller, error = legacy_controller, None
    if (
        not assigned_controller
        or error
        or resolved_controller is None
        or resolved_controller.rstrip(".").casefold()
        != assigned_controller.rstrip(".").casefold()
    ):
        return None, evidence.controller_error(
            "controller_mismatch",
            error
            or "The controller must match the ticket's assigned Crucible controller.",
        )
    if (
        _crucible_mcp is None
        or getattr(_crucible_mcp, "controller", assigned_controller)
        != assigned_controller
    ):
        ticket_id = str(_ticket.get("id") or os.environ.get("TICKET_ID", ""))
        if assigned_controller and ticket_id:
            _crucible_mcp = CrucibleMCPAdapter.from_config(
                controller=assigned_controller,
                ticket_id=ticket_id,
                agent_id="review-agent",
            )
    if _crucible_mcp is None:
        if allow_missing:
            return None, None
        return None, evidence.controller_error(
            "unsupported_controller",
            "The assigned Crucible controller does not support MCP contract v3.",
        )
    return _crucible_mcp, None


def _legacy_review_controller(
    controller: str,
    ticket: dict[str, Any],
    requested_run_ids: str | list[str] | tuple[str, ...] | None,
) -> str | None:
    """Resolve a pre-registry controller only for app-recorded in-flight runs.

    Older tickets can lack ``host_bindings`` while retaining an app-owned
    Crucible validation and run identity. This compatibility path is read-only
    and limited to that exact controller/run pair; it cannot authorize a new
    validation or an arbitrary model-supplied historical run ID.
    """
    if not isinstance(controller, str) or not controller.strip():
        return None
    fields = ticket.get("custom_fields") if isinstance(ticket, dict) else None
    if not isinstance(fields, dict):
        return None
    bindings = fields.get("host_bindings")
    if isinstance(bindings, dict) and bindings:
        return None
    assigned = ticket_controller_host(ticket)
    if not isinstance(assigned, str) or controller.strip() != assigned.strip():
        return None

    values = (
        [requested_run_ids]
        if isinstance(requested_run_ids, str)
        else list(requested_run_ids or ())
    )
    run_ids = {
        value.strip() for value in values if isinstance(value, str) and value.strip()
    }
    if not run_ids:
        return None

    authorized_ids: set[str] = set()
    for key in ("run_id", "crucible_run_id", "crucible_mcp_job_id"):
        value = fields.get(key)
        if isinstance(value, str) and value.strip():
            authorized_ids.add(value.strip())
    result = fields.get("benchmark_result")
    if isinstance(result, dict):
        for key in ("run_id", "crucible_run_id", "crucible_mcp_job_id"):
            value = result.get(key)
            if isinstance(value, str) and value.strip():
                authorized_ids.add(value.strip())
    plan = fields.get("execution_plan")
    if isinstance(plan, dict) and isinstance(plan.get("run_ids"), list):
        authorized_ids.update(
            value.strip()
            for value in plan["run_ids"]
            if isinstance(value, str) and value.strip()
        )
    if not run_ids.issubset(authorized_ids):
        return None

    manifest = fields.get("benchmark_validations")
    records = manifest.get("records") if isinstance(manifest, dict) else None
    if not isinstance(records, dict):
        legacy = fields.get("benchmark_validation")
        records = (
            {legacy.get("validation_id", "legacy"): legacy}
            if isinstance(legacy, dict)
            else {}
        )
    for record in records.values():
        if (
            isinstance(record, dict)
            and record.get("harness") == "crucible"
            and "host_bindings_fingerprint" not in record
            and record.get("record_type", "validation")
            in {"validation", "legacy_validation"}
            and isinstance(record.get("controller"), str)
            and record["controller"].strip() == assigned.strip()
        ):
            return assigned.strip()
    return None


def _mcp_transport_unavailable(exc: BaseException) -> bool:
    """Allow safe SSH reads when MCP itself is unreachable."""
    for leaf in _exception_leaves(exc):
        if isinstance(leaf, (ConnectionError, OSError, TimeoutError)):
            return True
        if isinstance(leaf, CrucibleMCPError) and getattr(leaf, "code", None) in {
            "secret_missing",
            "secret_unavailable",
        }:
            return True
        if isinstance(leaf, MCPToolCallError) and getattr(
            leaf, "retry_classification", None
        ) in {"transport_before_send", "ambiguous_after_send", "service_unavailable"}:
            return True
    return False


@mcp.tool()
async def read_run_results(
    controller: str,
    run_id: str,
    file_path: str = "",
    max_bytes: int = 4000,
    offset: int = 0,
    listing_offset: int = 0,
) -> str:
    """List or read approved text. For XZ, follow next_offset in decompressed bytes."""
    await _ensure_cdm_init()
    return await evidence.read_run_results(
        partial(_review_adapter, controller, run_ids=run_id),
        controller,
        run_id,
        file_path,
        max_bytes,
        offset,
        listing_offset,
        ssh=_ssh,
    )


@mcp.tool()
async def get_run_summary(
    controller: str,
    run_id: str,
    harness: str = "crucible",
    requested_details: list[str] | None = None,
    runfile_offset: int = 0,
    runfile_max_bytes: int = 4000,
    include_metric_types: bool = False,
) -> str:
    """Get a Crucible summary and optionally a paged historical run file.

    The default summary-only response preserves the existing interface. Add
    ``"runfile"`` to ``requested_details`` to read the exact stored config
    through the assigned controller's bounded SSH reader. Run-file content is
    read-only and secret-redacted. For indexed runs, set include_metric_types
    to request the source and type inventory where supported. Request the
    run file separately from the indexed summary.
    """
    details = requested_details or []
    if any(item not in {"summary", "runfile"} for item in details):
        return evidence.controller_error(
            "invalid_details", "Unsupported requested detail."
        )
    if not details:
        details = ["summary"]
    if include_metric_types and "runfile" in details:
        return evidence.controller_error(
            "invalid_details",
            "Request the indexed metric inventory and run file separately.",
        )
    if type(runfile_offset) is not int or runfile_offset < 0:
        return evidence.controller_error(
            "invalid_offset", "runfile_offset must be nonnegative."
        )
    if "runfile" in details:
        await _ensure_init()
    else:
        await _ensure_cdm_init()
    if harness != "crucible":
        return evidence.controller_error(
            "unsupported_harness", "Run summaries are only available for Crucible."
        )
    try:
        adapter, error = await _review_adapter(
            controller, allow_missing=True, run_ids=run_id
        )
    except Exception:
        logger.warning("Crucible MCP adapter is unavailable for run summary")
        adapter, error = None, None
    if error is not None:
        return error
    wants_summary = "summary" in details
    wants_runfile = "runfile" in details
    if include_metric_types:
        return await evidence.indexed_summary(adapter, run_id, include_metric_types)
    ticket_id = str((_ticket or {}).get("id") or os.environ.get("TICKET_ID", ""))
    runfile_controller = _review_assigned_controller(_ticket) or controller
    result: dict[str, Any] = {"run_id": run_id}
    run_record: dict[str, Any] | None = None
    mcp_summary_error: BaseException | None = None
    if wants_summary and adapter is None:
        result["summary_status"] = "unavailable"
    elif wants_summary:
        try:
            raw = await adapter.call_tool("get_run_summary", {"mcp_job_id": run_id})
            summary = evidence.decode_mcp_result(raw)
            result.update(summary)
            result["identifier_type"] = "mcp_job"
            result["summary_status"] = "available"
        except Exception as exc:
            mcp_summary_error = exc
            if not evidence.unknown_mcp_identifier(
                exc
            ) and not _mcp_transport_unavailable(exc):
                if not wants_runfile:
                    return evidence.mcp_controller_error(
                        exc,
                        "The Crucible MCP summary request failed.",
                        fallback_reason="summary_query_failed",
                    )
                result["summary_status"] = "unavailable"
            else:
                result["summary_status"] = "unavailable"

    if wants_summary and result.get("summary_status") == "unavailable":
        if _ssh is None:
            try:
                await _ensure_init()
            except Exception:
                logger.warning("SSH initialization failed for historical run summary")
        try:
            summary, run_record, summary_error = await get_local_crucible_run_summary(
                adapter,
                run_id,
                ssh=_ssh,
                controller=runfile_controller,
                ticket_id=ticket_id,
            )
        except Exception as exc:
            if not wants_runfile:
                if mcp_summary_error is not None and _mcp_transport_unavailable(
                    mcp_summary_error
                ):
                    return _mcp_controller_error_with_ssh_fallback_failure(
                        mcp_summary_error
                    )
                return evidence.mcp_controller_error(
                    exc,
                    "The Crucible local-run lookup failed.",
                    fallback_reason="local_run_lookup_failed",
                )
            result.update(
                {
                    "status": "partial",
                    "summary_status": "unavailable",
                    "summary_error": "The Crucible local-run lookup failed.",
                }
            )
            summary = None
            summary_error = "The Crucible local-run lookup failed."
        if run_record is None:
            if wants_runfile:
                result.update(
                    {
                        "status": "partial",
                        "summary_status": "unavailable",
                        "summary_error": summary_error,
                    }
                )
            else:
                if mcp_summary_error is not None:
                    if _mcp_transport_unavailable(mcp_summary_error):
                        return _mcp_controller_error_with_ssh_fallback_failure(
                            mcp_summary_error
                        )
                    return evidence.mcp_controller_error(
                        mcp_summary_error,
                        "The Crucible MCP summary request failed.",
                        fallback_reason="summary_query_failed",
                    )
                if summary_error and "not found" not in summary_error.casefold():
                    return evidence.controller_error(
                        "historical_lookup_unavailable", summary_error
                    )
                return evidence.controller_error(
                    "run_not_found", summary_error or "Run not found."
                )
        else:
            result["identifier_type"] = "historical_run"
            result["run_status"] = run_record.get("status")
            if summary is None:
                if isinstance(summary_error, BaseException) and not wants_runfile:
                    return evidence.mcp_controller_error(
                        summary_error,
                        "The historical Crucible result summary is unavailable.",
                        fallback_reason="result_unavailable",
                    )
                result.update(
                    {
                        "status": "partial",
                        "summary_status": "unavailable",
                        "summary_error": str(summary_error)
                        or "The historical result summary is unavailable.",
                    }
                )
            else:
                result.update(summary)
                result["summary_status"] = "available"
                result["status"] = "ok"
                result.pop("summary_error", None)

    if wants_runfile and run_record is None:
        try:
            run_record, lookup_error = await find_local_crucible_run(
                adapter,
                run_id,
                ssh=_ssh,
                controller=runfile_controller,
            )
        except Exception:
            result.update(
                {
                    "status": "partial",
                    "runfile_status": "unavailable",
                    "runfile_error": "The Crucible local-run lookup failed.",
                }
            )
            return json.dumps(result)
        if run_record is None:
            result.update(
                {
                    "status": "partial",
                    "runfile_status": "unavailable",
                    "runfile_error": lookup_error,
                }
            )
            return json.dumps(result)

    run_path: str | None = None
    if run_record is not None:
        run_root = run_record.pop("_run_root", None)
        run_path, path_error = validate_crucible_run_path(
            run_record.get("path"), run_root=run_root
        )
        if path_error or run_path is None:
            if wants_runfile:
                result.update(
                    {
                        "status": "partial",
                        "runfile_status": "unavailable",
                        "runfile_error": path_error,
                    }
                )
                return json.dumps(result)
            return evidence.controller_error(
                "run_not_found", path_error or "Invalid run path."
            )
        run_record["path"] = run_path

    if wants_runfile and run_record is not None and run_path is not None:
        runfile, read_error = await read_crucible_runfile(
            _ssh, runfile_controller, run_path
        )
        if read_error or runfile is None:
            result.update(
                {
                    "status": "partial",
                    "runfile_status": "unavailable",
                    "runfile_error": read_error,
                }
            )
        else:
            safe_text, redact_error = redact_runfile_text(ticket_id, runfile["text"])
            if safe_text is None:
                result.update(
                    {
                        "status": "partial",
                        "runfile_status": "unavailable",
                        "runfile_error": redact_error,
                    }
                )
            else:
                chunk, next_offset, page_error = page_runfile_text(
                    safe_text,
                    offset=runfile_offset,
                    max_bytes=runfile_max_bytes,
                )
                if page_error or chunk is None:
                    result.update(
                        {
                            "status": "partial",
                            "runfile_status": "unavailable",
                            "runfile_error": page_error,
                        }
                    )
                else:
                    result.update(
                        {
                            "runfile_status": "available",
                            "run_path": run_path,
                            "runfile": {
                                "content": chunk,
                                "offset": runfile_offset,
                                "next_offset": next_offset,
                                "size_bytes": len(safe_text.encode("utf-8")),
                                "sha256": runfile["sha256"],
                                "truncated": next_offset is not None,
                            },
                        }
                    )
    return json.dumps(result)


async def _review_cdm_adapter(
    controller: str, run_ids: str | list[str]
) -> tuple[Any | None, str | None]:
    await _ensure_cdm_init()
    return await _review_adapter(controller, run_ids=run_ids)


@mcp.tool()
async def list_cdm_periods(
    controller: str,
    run_id: str,
) -> str:
    """Discover indexed primary periods for a historical Crucible CDM run."""
    return await evidence.list_cdm_periods(
        partial(_review_cdm_adapter, controller, run_id), run_id
    )


@mcp.tool()
async def get_cdm_metric(
    controller: str,
    run_id: str,
    source: str,
    metric_type: str,
    period: str = "",
    begin: int | None = None,
    end: int | None = None,
    aggregation: str | None = None,
    breakout: list[str] | None = None,
    filter: str = "",
    resolution: int = 1,
) -> str:
    """Query one structured CDM metric after period discovery.

    Refine progressively instead of pulling everything at once: start with
    no breakout to establish the headline value, then breakout by
    ``hostname`` to isolate the bottleneck host (for a receive-side
    bottleneck, the server), then the per-CPU dimension for that source
    (``num`` for mpstat, ``cpu`` for procstat) to isolate the hot CPU on
    that host. To pull one series, use the value-filtered breakout syntax
    (for example ``["hostname=<host>", "num=192"]`` for mpstat); the
    ``filter`` argument is not a breakout filter. Each response lists
    ``remainingBreakouts``, the dimensions still available for
    disaggregation; use it to choose the next refinement instead of
    guessing. Keep source, type, aggregation, breakout, filter, and
    period identical across runs you compare —
    deltas between unlike queries are meaningless.
    """
    return await evidence.get_cdm_metric(
        partial(_review_cdm_adapter, controller, run_id),
        run_id,
        source,
        metric_type,
        period,
        begin,
        end,
        aggregation,
        breakout,
        filter,
        resolution,
    )


@mcp.tool()
async def compare_results(
    controller: str,
    run_ids: list[str],
    metric_name: str,
    period: str = "",
    periods: dict[str, str] | None = None,
    aggregation: str = "avg",
    breakout: list[str] | None = None,
    filter: str = "",
) -> str:
    """Compare a period-scoped CDM metric across two or more historical runs.

    Keep breakout, aggregation, and filter identical across runs — deltas
    between unlike queries are meaningless. Refine breakouts the same way
    as ``get_cdm_metric``: establish whole-run values first, then breakout
    by ``hostname`` to scope to the bottleneck host (for a receive-side
    bottleneck, the server), then by ``cpu`` to pin the hot CPU. Use
    value-filtered breakouts (``["hostname=<host>", "cpu=192"]``) to
    retrieve a single series. When the runs' period IDs differ, pass
    ``periods`` mapping each run ID to its discovered period instead of
    ``period``.
    """
    return await evidence.compare_results(
        partial(_review_cdm_adapter, controller, run_ids),
        run_ids,
        metric_name,
        period,
        periods,
        aggregation,
        breakout,
        filter,
    )


@mcp.tool()
async def get_run_metric_by_period(
    controller: str,
    run_id: str,
    source: str,
    type: str,
    breakout: list[str] | None = None,
    filter: str = "",
    resolution: int = 1,
) -> str:
    """Fetch one Crucible tool/benchmark metric bounded to each discovered primary period.

    Continuously sampled tool metrics (mpstat CPU, sar-net, procstat, ...) are
    averaged over the whole run by default, which dilutes active-time values
    with the idle time between periods. This tool discovers the run's indexed
    primary periods and queries the metric once per period, returning a
    duration-weighted mean for each period plus an aggregate across periods.
    The caller supplies only source/type (e.g. source='mpstat',
    type='Busy-CPU') and an optional breakout (e.g. ['cpu']); the tool does all
    period time math. Crucible only.

    Refine breakouts to the part of the system under investigation: query
    without a breakout first, then breakout ['hostname'] to scope to the
    bottleneck host (for a receive-side bottleneck, the server), then
    ['hostname', 'cpu'] or ['cpu'] to isolate the hot CPU once identified.
    Keep breakout and filter identical across runs you compare.
    """
    return await evidence.get_run_metric_by_period(
        partial(_review_cdm_adapter, controller, run_id),
        run_id,
        source,
        type,
        breakout,
        filter,
        resolution,
    )


# ---------------------------------------------------------------------------
# Config tools
# ---------------------------------------------------------------------------


@mcp.tool()
async def get_review_config(harness_name: str) -> str:
    """Get review/results-retrieval settings for the benchmark harness. Crucible returns approved method, port, and result-location fields; read interpretation guidance through get_skill_context. Check ticket artifacts before retrieving remote results."""
    await _ensure_cdm_init()

    if harness_name == "crucible" or organization_manages_harness(
        _skill_provider, harness_name
    ):
        try:
            review = await skill_config_view(
                _skill_provider, harness_name, "review", "review"
            )
        except Exception:
            return json.dumps(
                {"status": "error", "reason": "configuration_view_unavailable"}
            )
        return json.dumps(
            {
                "status": "ok" if review else "no_review_config",
                "harness": harness_name,
                "review_config": review,
            }
        )
    if not _skill_provider:
        return json.dumps(
            {
                "status": "error",
                "message": "No skill provider configured — cannot look up review config",
            }
        )
    try:
        config = await _skill_provider.get_all_private_config(harness_name)
    except Exception as e:
        return json.dumps(
            {
                "status": "error",
                "message": f"Failed to load private config for {harness_name}: {e}",
            }
        )
    review = config.get("review", {})
    if not review:
        execution = config.get("execution", {})
        return json.dumps(
            {
                "status": "no_review_config",
                "harness": harness_name,
                "message": (
                    f"No 'review' section found in {harness_name} private-skills config. "
                    f"Check output_dir/output_dirs on the ticket for local artifacts "
                    f"(use list_benchmark_artifacts + read_benchmark_artifact). "
                    f"For Crucible, use get_run_summary and read_run_results "
                    f"through MCP."
                ),
                "results_dir_pattern": execution.get("results_dir_pattern", ""),
                "execution_keys": list(execution.keys()),
            }
        )
    return json.dumps(
        {
            "status": "ok",
            "harness": harness_name,
            "review_config": review,
        }
    )


async def get_registered_tools():
    """Introspect this server's registered @mcp.tool() functions."""
    from providers.llm.base import ToolDefinition

    tools = await mcp.list_tools()
    return [
        ToolDefinition(
            name=t.name,
            description=t.description or "",
            input_schema=t.parameters,
        )
        for t in tools
    ]


@mcp.tool()
async def list_crucible_tools() -> str:
    """List the read-only tools available on this ticket's Crucible controller.

    Inspect inputSchema before calling a raw tool. For analysis and its review
    handoff, only exact ticket run IDs are allowed. Use get_run_summary for
    indexed metadata and read_run_results for bounded historical artifacts.
    """
    try:
        return await _list_crucible_tools("review-agent")
    except Exception as exc:
        return _error_json(exc)


@mcp.tool()
async def call_crucible_tool(tool_name: str, arguments: dict | None = None) -> str:
    """Call a tool on this ticket's Crucible controller MCP server.

    arguments must satisfy the tool's inputSchema from list_crucible_tools.
    Controller-scoped: only the ticket's assigned/registered controller is
    reachable. A read-only allowlist is enforced — tools that start,
    modify, post-process, index, or archive runs are rejected with
    tool_not_allowed, regardless of ticket directives.
    """
    try:
        return await _call_crucible_tool("review-agent", tool_name, arguments)
    except Exception as exc:
        return _error_json(exc)


if __name__ == "__main__":
    mcp.run()
