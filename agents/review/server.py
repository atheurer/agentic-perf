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
import math
import os
import statistics
import sys
from pathlib import Path
from typing import Any

_project_root = str(Path(__file__).resolve().parents[2])
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)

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


def _decode_mcp_result(raw: str) -> dict[str, Any]:
    try:
        decoded = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError("Crucible MCP returned an invalid response") from exc
    if not isinstance(decoded, dict):
        raise ValueError("Crucible MCP returned an invalid response")
    return decoded


def _controller_error(reason: str, message: str) -> str:
    return json.dumps({"status": "error", "reason": reason, "message": message})


def _structured_mcp_error(exc: Exception) -> dict[str, Any] | None:
    """Return a structured body from a redacted MCP tool-call error."""

    if not isinstance(exc, MCPToolCallError):
        return None
    try:
        decoded = json.loads(str(exc))
    except (TypeError, json.JSONDecodeError):
        return None
    return decoded if isinstance(decoded, dict) else None


def _mcp_controller_error(
    exc: Exception,
    fallback_message: str,
    fallback_reason: str = "mcp_tool_error",
) -> str:
    """Preserve controller tool errors without exposing raw transport details.

    Crucible MCP tool failures can carry a JSON body with ``category``,
    ``code``, and ``message``. That body is the actionable contract for review
    agents: for example, CDM reports the available metric types and breakouts
    when a query uses an unsupported name. Raw adapter and connection
    exceptions do not carry that contract and are reported with a safe generic
    transport message instead of their unredacted string representation.
    """
    retry_classification = getattr(exc, "retry_classification", None)
    upstream_error = _structured_mcp_error(exc)
    if (
        upstream_error is None
        and isinstance(exc, MCPToolCallError)
        and retry_classification
        in {
            "transport_before_send",
            "ambiguous_after_send",
            "service_unavailable",
        }
    ):
        fallback_reason = "mcp_transport_error"
    if upstream_error is not None:
        code = upstream_error.get("code")
        reason = code if isinstance(code, str) and code else fallback_reason
        message = upstream_error.get("message")
        if not isinstance(message, str) or not message:
            message = fallback_message
        return json.dumps(
            {
                "status": "error",
                "reason": reason,
                "message": message,
                "mcp_error": upstream_error,
                "retry_classification": retry_classification,
            }
        )

    if isinstance(exc, MCPToolCallError):
        raw_message = str(exc).strip()
        return json.dumps(
            {
                "status": "error",
                "reason": fallback_reason,
                "message": raw_message or fallback_message,
                "exception_type": type(exc).__name__,
                "retry_classification": retry_classification,
            }
        )

    if isinstance(exc, CrucibleMCPError):
        code = exc.code if isinstance(exc.code, str) and exc.code else "mcp_setup_error"
        return json.dumps(
            {
                "status": "error",
                "reason": code,
                "message": str(exc).strip() or fallback_message,
                "exception_type": type(exc).__name__,
                "retry_classification": retry_classification,
            }
        )

    if isinstance(exc, ValueError):
        return json.dumps(
            {
                "status": "error",
                "reason": "invalid_mcp_response",
                "message": "Crucible MCP returned an invalid response.",
                "exception_type": type(exc).__name__,
                "retry_classification": retry_classification,
            }
        )

    return json.dumps(
        {
            "status": "error",
            "reason": "mcp_transport_error",
            "message": fallback_message,
            "exception_type": type(exc).__name__,
            "retry_classification": retry_classification,
        }
    )


def _mcp_controller_error_with_ssh_fallback_failure(exc: Exception) -> str:
    """Keep the primary MCP setup/transport cause when its SSH fallback fails."""
    try:
        payload = json.loads(
            _mcp_controller_error(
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
    ticket_id = str((_ticket or {}).get("id") or os.environ.get("TICKET_ID", ""))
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
            if not isinstance(fresh_ticket, dict):
                raise ValueError("ticket response is not an object")
            if fresh_ticket.get("status") == "rejected":
                return None, _controller_error(
                    "ticket_inactive", "The owning ticket is no longer active."
                )
            _ticket = fresh_ticket
        except Exception:
            logger.exception(
                "Could not refresh ticket before resolving review controller"
            )
            return None, _controller_error(
                "ticket_state_unavailable",
                "Current ticket state is unavailable; controller resolution failed closed.",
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
        return None, _controller_error(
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
        return None, _controller_error(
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


def _unknown_mcp_identifier(exc: Exception) -> bool:
    upstream_error = _structured_mcp_error(exc)
    if upstream_error is not None:
        code = str(upstream_error.get("code") or "").casefold()
        if code in {"jobnotfound", "unknown_mcp_job", "unknown_mcp_job_id"}:
            return True
        message = str(upstream_error.get("message") or "").casefold()
    else:
        message = str(exc).casefold()
    return any(
        marker in message
        for marker in ("unknown mcp job", "jobnotfound", "no such job")
    )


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


async def _find_local_run_path(
    adapter: Any,
    run_id: str,
    *,
    ssh: Any | None = None,
    controller: str | None = None,
) -> tuple[str | None, str | None]:
    run, error = await find_local_crucible_run(
        adapter, run_id, ssh=ssh, controller=controller
    )
    if error or run is None:
        return None, error
    run_root = run.pop("_run_root", None)
    return validate_crucible_run_path(run.get("path"), run_root=run_root)


async def _run_artifact_context(
    controller: str,
    run_id: str,
    *,
    full_listing: bool,
    listing_offset: int = 0,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str | None]:
    adapter, error = await _review_adapter(controller, run_ids=run_id)
    if adapter is None or error is not None:
        return None, None, error
    try:
        raw = await adapter.call_tool(
            "list_run_artifacts",
            {
                "mcp_job_id": run_id,
                "limit": 1000 if full_listing else 1,
                "offset": listing_offset,
            },
        )
        return {"mcp_job_id": run_id}, _decode_mcp_result(raw), None
    except Exception as exc:
        if not _unknown_mcp_identifier(exc):
            return (
                None,
                None,
                _mcp_controller_error(exc, "The Crucible MCP artifact request failed."),
            )
    try:
        run_path, lookup_error = await _find_local_run_path(
            adapter, run_id, ssh=_ssh, controller=controller
        )
    except Exception as exc:
        return (
            None,
            None,
            _mcp_controller_error(
                exc,
                "The Crucible local-run lookup failed.",
                fallback_reason="local_run_lookup_failed",
            ),
        )
    if run_path is None:
        return (
            None,
            None,
            _controller_error(
                "run_not_found", lookup_error or "The run was not found."
            ),
        )
    try:
        raw = await adapter.call_tool(
            "list_run_artifacts",
            {
                "run_path": run_path,
                "limit": 1000 if full_listing else 1,
                "offset": listing_offset,
            },
        )
        return {"run_path": run_path}, _decode_mcp_result(raw), None
    except Exception as exc:
        return (
            None,
            None,
            _mcp_controller_error(exc, "The Crucible MCP artifact request failed."),
        )


@mcp.tool()
async def read_run_results(
    controller: str,
    run_id: str,
    file_path: str = "",
    max_bytes: int = 4000,
    offset: int = 0,
    listing_offset: int = 0,
) -> str:
    """List or read bounded, approved artifacts for a Crucible MCP job or historical run."""
    await _ensure_cdm_init()
    if type(listing_offset) is not int or listing_offset < 0:
        return json.dumps(
            {
                "status": "error",
                "reason": "invalid_listing_offset",
                "message": "listing_offset must be a nonnegative integer.",
            }
        )
    target, listing, error = await _run_artifact_context(
        controller,
        run_id,
        full_listing=not file_path,
        listing_offset=listing_offset if not file_path else 0,
    )
    if target is None or listing is None or error is not None:
        return error or _controller_error("run_not_found", "The run was not found.")

    run_path = target.get("run_path") or listing.get("run_path")
    if not file_path:
        files = []
        for artifact in listing.get("artifacts", []):
            if not isinstance(artifact, dict):
                continue
            artifact_path = artifact.get("artifact_path")
            if not isinstance(artifact_path, str):
                continue
            files.append(
                {
                    "path": artifact_path,
                    "size_bytes": artifact.get("size"),
                    "retrievable": artifact.get("retrievable") is True,
                }
            )
        return json.dumps(
            {
                "status": "ok",
                "run_id": run_id,
                "run_path": run_path,
                "files": files,
                "complete": listing.get("complete") is True,
                "listing_offset": listing_offset,
                "next_offset": listing.get("next_offset"),
                "message": (
                    "Use a returned relative artifact_path. Compressed artifacts "
                    "and artifacts over the MCP bound are reported as unsupported."
                ),
            }
        )

    if file_path.endswith(".xz"):
        return json.dumps(
            {
                "status": "unsupported",
                "run_id": run_id,
                "file_path": file_path,
                "reason": "compressed_artifact_not_supported",
                "message": "MCP artifact reads do not decompress .xz artifacts.",
            }
        )
    if type(offset) is not int or offset < 0:
        return json.dumps(
            {
                "status": "error",
                "reason": "invalid_offset",
                "message": "offset must be a nonnegative integer.",
            }
        )
    limit = min(max(max_bytes, 100), 50_000)
    adapter, adapter_error = await _review_adapter(controller, run_ids=run_id)
    if adapter is None or adapter_error is not None:
        return adapter_error or _controller_error(
            "unsupported_controller", "Crucible MCP is unavailable."
        )
    try:
        raw = await adapter.call_tool(
            "get_run_artifact",
            {
                **target,
                "artifact_path": file_path,
                "offset": offset,
                "limit": limit,
            },
        )
        artifact = _decode_mcp_result(raw)
    except Exception as exc:
        error = json.loads(
            _mcp_controller_error(
                exc,
                (
                    "The artifact is not retrievable through the bounded MCP "
                    "artifact contract."
                ),
                fallback_reason="artifact_not_retrievable",
            )
        )
        status = (
            "unsupported"
            if error.get("reason") in {"artifact_not_retrievable", "result_too_large"}
            else "error"
        )
        return json.dumps(
            {
                **error,
                "status": status,
                "run_id": run_id,
                "file_path": file_path,
            }
        )
    text = artifact.get("text")
    if not isinstance(text, str):
        return json.dumps(
            {
                "status": "error",
                "run_id": run_id,
                "file_path": file_path,
                "reason": "invalid_artifact_response",
                "message": "Crucible returned an invalid artifact response.",
            }
        )
    return json.dumps(
        {
            "status": "ok",
            "run_id": run_id,
            "file_path": file_path,
            "resolved_path": artifact.get("artifact_path", file_path),
            "run_path": artifact.get("run_path", run_path),
            "bytes_read": len(text.encode("utf-8")),
            "file_size": artifact.get("size"),
            "offset": artifact.get("offset", offset),
            "next_offset": artifact.get("next_offset"),
            "truncated": artifact.get("complete") is not True,
            "content": text,
        }
    )


@mcp.tool()
async def get_run_summary(
    controller: str,
    run_id: str,
    harness: str = "crucible",
    requested_details: list[str] | None = None,
    runfile_offset: int = 0,
    runfile_max_bytes: int = 4000,
) -> str:
    """Get a Crucible summary and optionally a paged historical run file.

    The default summary-only response preserves the existing interface. Add
    ``"runfile"`` to ``requested_details`` to read the exact stored config
    through the assigned controller's bounded SSH reader. Run-file content is
    read-only and secret-redacted.
    """
    details = requested_details or []
    if any(item not in {"summary", "runfile"} for item in details):
        return _controller_error("invalid_details", "Unsupported requested detail.")
    if not details:
        details = ["summary"]
    if type(runfile_offset) is not int or runfile_offset < 0:
        return _controller_error(
            "invalid_offset", "runfile_offset must be nonnegative."
        )
    if "runfile" in details:
        await _ensure_init()
    else:
        await _ensure_cdm_init()
    if harness != "crucible":
        return _controller_error(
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
            summary = _decode_mcp_result(raw)
            result.update(summary)
            result["identifier_type"] = "mcp_job"
            result["summary_status"] = "available"
        except Exception as exc:
            mcp_summary_error = exc
            if not _unknown_mcp_identifier(exc) and not _mcp_transport_unavailable(exc):
                if not wants_runfile:
                    return _mcp_controller_error(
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
                return _mcp_controller_error(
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
                    return _mcp_controller_error(
                        mcp_summary_error,
                        "The Crucible MCP summary request failed.",
                        fallback_reason="summary_query_failed",
                    )
                if summary_error and "not found" not in summary_error.casefold():
                    return _controller_error(
                        "historical_lookup_unavailable", summary_error
                    )
                return _controller_error(
                    "run_not_found", summary_error or "Run not found."
                )
        else:
            result["identifier_type"] = "historical_run"
            result["run_status"] = run_record.get("status")
            if summary is None:
                if isinstance(summary_error, BaseException) and not wants_runfile:
                    return _mcp_controller_error(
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
            return _controller_error("run_not_found", path_error or "Invalid run path.")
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


@mcp.tool()
async def list_cdm_periods(
    controller: str,
    run_id: str,
) -> str:
    """Discover indexed primary periods for a historical Crucible CDM run."""
    await _ensure_cdm_init()
    adapter, error = await _review_adapter(controller, run_ids=run_id)
    if adapter is None or error is not None:
        return error
    try:
        raw = await adapter.call_tool("list_indexed_periods", {"run": run_id})
        return json.dumps(_decode_mcp_result(raw))
    except Exception as exc:
        return _mcp_controller_error(
            exc,
            "The Crucible period discovery request failed.",
            fallback_reason="period_discovery_failed",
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
    await _ensure_cdm_init()
    adapter, error = await _review_adapter(controller, run_ids=run_id)
    if adapter is None or error is not None:
        return error
    if not period and (begin is None or end is None):
        return _controller_error(
            "period_required",
            "Provide a discovered period or both begin and end.",
        )
    if aggregation is not None and aggregation not in {"sum", "avg", "max", "min"}:
        return _controller_error(
            "invalid_aggregation",
            "aggregation must be sum, avg, max, or min.",
        )
    arguments: dict[str, Any] = {
        "run": run_id,
        "source": source,
        "type": metric_type,
        "resolution": resolution,
    }
    if period:
        arguments["period"] = period
    if begin is not None:
        arguments["begin"] = begin
    if end is not None:
        arguments["end"] = end
    if aggregation is not None:
        arguments["aggregation"] = aggregation
    if breakout:
        arguments["breakout"] = breakout
    if filter:
        arguments["filter"] = filter
    try:
        raw = await adapter.call_tool("get_indexed_metric", arguments)
        return json.dumps(_decode_mcp_result(raw))
    except Exception as exc:
        return _mcp_controller_error(
            exc,
            "The structured CDM metric query failed.",
            fallback_reason="metric_query_failed",
        )


def _metric_aggregates(
    result: dict[str, Any], aggregation: str
) -> tuple[dict[str, Any], int]:
    values = result.get("values")
    if not isinstance(values, dict):
        return {}, 0
    aggregates: dict[str, Any] = {}
    non_numeric = 0
    for breakout_key, samples in values.items():
        if not isinstance(samples, list):
            continue
        numeric = []
        for sample in samples:
            if not isinstance(sample, dict):
                continue
            value = sample.get("value")
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                numeric.append(float(value))
            else:
                non_numeric += 1
        if not numeric:
            continue
        if aggregation == "sum":
            aggregate = sum(numeric)
        elif aggregation == "min":
            aggregate = min(numeric)
        elif aggregation == "max":
            aggregate = max(numeric)
        else:
            aggregate = sum(numeric) / len(numeric)
        aggregates[str(breakout_key)] = {
            "aggregation": aggregation,
            "value": aggregate,
            "samples": len(numeric),
        }
    return aggregates, non_numeric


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
    await _ensure_cdm_init()
    adapter, error = await _review_adapter(controller, run_ids=run_ids)
    if adapter is None or error is not None:
        return error
    if len(run_ids) < 2:
        return _controller_error(
            "invalid_comparison", "At least two run IDs are required."
        )
    if aggregation not in {"sum", "avg", "max", "min"}:
        return _controller_error(
            "invalid_aggregation",
            "aggregation must be sum, avg, max, or min.",
        )
    separator = "::" if "::" in metric_name else "/" if "/" in metric_name else ""
    if not separator:
        return _controller_error(
            "invalid_metric_name",
            "metric_name must use source::type or source/type.",
        )
    source, metric_type = metric_name.split(separator, 1)
    if not source or not metric_type:
        return _controller_error(
            "invalid_metric_name",
            "metric_name must include both source and type.",
        )

    period_mapping = periods or {}
    if not isinstance(period_mapping, dict):
        return _controller_error(
            "invalid_period_mapping",
            "periods must map each run ID to a nonempty period ID.",
        )
    unknown_run_ids = [run_id for run_id in period_mapping if run_id not in run_ids]
    if unknown_run_ids:
        return json.dumps(
            {
                "status": "invalid_period_mapping",
                "run_ids": run_ids,
                "metric_name": metric_name,
                "unknown_run_ids": unknown_run_ids,
                "message": "The period mapping contains unknown run IDs.",
            }
        )
    invalid_period_ids = [
        run_id
        for run_id, mapped_period in period_mapping.items()
        if not isinstance(mapped_period, str) or not mapped_period
    ]
    if invalid_period_ids:
        return json.dumps(
            {
                "status": "invalid_period_mapping",
                "run_ids": run_ids,
                "metric_name": metric_name,
                "run_ids_with_invalid_periods": invalid_period_ids,
                "message": "Each period mapping value must be a nonempty string.",
            }
        )

    selected_period_by_run: dict[str, str] = {}
    discovered_periods: dict[str, list[str]] = {}
    for run_id in run_ids:
        try:
            raw = await adapter.call_tool("list_indexed_periods", {"run": run_id})
            period_result = _decode_mcp_result(raw)
        except Exception as exc:
            return _mcp_controller_error(
                exc,
                f"Period discovery failed for run {run_id}.",
                fallback_reason="period_discovery_failed",
            )
        periods = []
        for item in period_result.get("periods", []):
            if isinstance(item, dict) and isinstance(
                item.get("primary_period_id"), str
            ):
                periods.append(item["primary_period_id"])
        discovered_periods[run_id] = periods
        unique_periods = list(dict.fromkeys(periods))

        selected_period = period_mapping.get(run_id)
        if selected_period is None and period:
            selected_period = period
        if selected_period is None and len(unique_periods) == 1:
            selected_period = unique_periods[0]

        if selected_period and selected_period not in unique_periods:
            return json.dumps(
                {
                    "status": "invalid_period",
                    "run_ids": run_ids,
                    "metric_name": metric_name,
                    "run_id": run_id,
                    "requested_period": selected_period,
                    "discovered_periods": unique_periods,
                    "message": "The requested period was not discovered for this run.",
                }
            )
        if selected_period:
            selected_period_by_run[run_id] = selected_period

    ambiguous = {
        run_id: periods
        for run_id, periods in discovered_periods.items()
        if run_id not in selected_period_by_run
    }
    if ambiguous:
        return json.dumps(
            {
                "status": "ambiguous_period",
                "run_ids": run_ids,
                "metric_name": metric_name,
                "periods": ambiguous,
                "message": (
                    "Period discovery returned zero or multiple periods; select "
                    "an explicit period instead of choosing arbitrarily."
                ),
            }
        )

    results: dict[str, Any] = {}
    for run_id in run_ids:
        arguments: dict[str, Any] = {
            "run": run_id,
            "source": source,
            "type": metric_type,
            "period": selected_period_by_run[run_id],
            "aggregation": aggregation,
        }
        if breakout:
            arguments["breakout"] = breakout
        if filter:
            arguments["filter"] = filter
        try:
            raw = await adapter.call_tool("get_indexed_metric", arguments)
            metric_result = _decode_mcp_result(raw)
        except Exception as exc:
            return _mcp_controller_error(
                exc,
                f"The structured CDM metric query failed for run {run_id}.",
                fallback_reason="metric_query_failed",
            )
        aggregates, non_numeric = _metric_aggregates(metric_result, aggregation)
        results[run_id] = {
            "period": selected_period_by_run[run_id],
            "metric": metric_result,
            "aggregates": aggregates,
            "non_numeric_samples": non_numeric,
        }
    return json.dumps(
        {
            "status": "ok",
            "run_ids": run_ids,
            "metric_name": metric_name,
            "aggregation": aggregation,
            "periods": selected_period_by_run,
            "discovered_periods": discovered_periods,
            "results": results,
        }
    )


# ---------------------------------------------------------------------------
# Deterministic per-period metric querying
#
# Crucible records tool metrics (mpstat CPU, sar-net, procstat, ...)
# continuously, but a benchmark is only active inside its periods. The idle
# gaps between periods carry no load, so a whole-run average dilutes real
# busy-time utilization with idle time. These helpers discover the run's
# indexed primary periods in code and query the metric once per period,
# returning a duration-weighted mean for each period plus an aggregate across
# periods. The LLM chooses only the metric (source/type/breakout), never the
# time math. No caller-supplied time window is involved, so the "per period"
# scoping cannot be bypassed by a model that miscomputes timestamps.
# ---------------------------------------------------------------------------

_MAX_CONCURRENT_PERIOD_QUERIES = 8


def _weighted_point_mean(points: Any) -> tuple[float | None, int, float]:
    """Duration-weighted mean of metric-data points within one period.

    Returns ``(mean, point_count, total_duration_ms)``. ``mean`` is ``None``
    when there are no usable numeric points. Point durations weight each
    sample of the period; points without a duration (or with a non-finite one)
    still count toward ``point_count`` but contribute no weight. Falls back to
    an unweighted mean when no usable durations remain. Non-finite values and
    durations are dropped so the result is always JSON-safe. Booleans are
    rejected because ``bool`` is a subclass of ``int``.
    """
    vals: list[tuple[float, float | None]] = []
    if isinstance(points, list):
        for p in points:
            if not isinstance(p, dict):
                continue
            v = p.get("value")
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                continue
            v_float = float(v)
            if not math.isfinite(v_float):
                continue
            d = p.get("duration")
            d_val: float | None = None
            if isinstance(d, (int, float)) and not isinstance(d, bool):
                d_float = float(d)
                if math.isfinite(d_float) and d_float > 0:
                    d_val = d_float
            vals.append((v_float, d_val))
    if not vals:
        return None, 0, 0.0
    total_dur = sum(d for _, d in vals if d is not None)
    if total_dur > 0:
        weighted = sum(v * d for v, d in vals if d is not None) / total_dur
        return weighted, len(vals), total_dur
    return sum(v for v, _ in vals) / len(vals), len(vals), 0.0


def _aggregate_across_samples(samples: list[Any]) -> dict:
    """Summarize per-period means across periods.

    Each item is either a bare mean or a ``(mean, duration_ms)`` pair (as
    produced by ``_weighted_point_mean``). ``n_samples`` is the number of
    periods that produced a usable mean, not the number of raw metric points.
    The cross-period ``mean`` is duration-weighted whenever every contributing
    period reports a positive duration, so a long period is not outvoted by a
    short one; otherwise it falls back to the unweighted mean. The
    ``weighting`` field reports which mode produced ``mean`` (``"duration"`` or
    ``"unweighted"``). ``min``/``max``/``stddev`` are unweighted statistics over
    the per-period means, and
    ``stddev`` is the sample standard deviation (``n - 1`` denominator, ``0.0``
    for a single period). Returns ``{"n_samples": 0}`` when no period produced
    a usable mean.
    """
    means: list[float] = []
    durations: list[float | None] = []
    for item in samples:
        mean: Any = item
        duration: Any = None
        if isinstance(item, (tuple, list)) and len(item) == 2:
            mean, duration = item
        if isinstance(mean, bool) or not isinstance(mean, (int, float)):
            continue
        mean_float = float(mean)
        if not math.isfinite(mean_float):
            continue
        duration_float: float | None = None
        if isinstance(duration, (int, float)) and not isinstance(duration, bool):
            candidate = float(duration)
            if math.isfinite(candidate) and candidate > 0:
                duration_float = candidate
        means.append(mean_float)
        durations.append(duration_float)
    if not means:
        return {"n_samples": 0}
    if all(d is not None for d in durations):
        total_dur = sum(d for d in durations if d is not None)
        aggregate_mean = (
            sum(m * d for m, d in zip(means, durations) if d is not None) / total_dur
        )
        weighting = "duration"
    else:
        aggregate_mean = statistics.fmean(means)
        weighting = "unweighted"
    return {
        "n_samples": len(means),
        "mean": aggregate_mean,
        "weighting": weighting,
        "min": min(means),
        "max": max(means),
        "stddev": statistics.stdev(means) if len(means) > 1 else 0.0,
    }


def _discovered_period_ids(period_result: Any) -> list[str]:
    """Return unique, nonempty primary period IDs in discovery order."""
    periods: list[str] = []
    if not isinstance(period_result, dict):
        return periods
    raw_periods = period_result.get("periods")
    if not isinstance(raw_periods, list):
        return periods
    for item in raw_periods:
        if isinstance(item, dict):
            period_id = item.get("primary_period_id")
            if isinstance(period_id, str) and period_id:
                periods.append(period_id)
    return list(dict.fromkeys(periods))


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
    if not run_id or not source or not type:
        return json.dumps(
            {
                "status": "error",
                "reason": "invalid_arguments",
                "message": "run_id, source, and type must be non-empty.",
            }
        )
    if (
        not isinstance(resolution, int)
        or isinstance(resolution, bool)
        or resolution < 1
    ):
        return json.dumps(
            {
                "status": "error",
                "reason": "invalid_arguments",
                "message": "resolution must be an integer >= 1.",
            }
        )

    await _ensure_cdm_init()
    adapter, error = await _review_adapter(controller, run_ids=run_id)
    if adapter is None or error is not None:
        return error

    breakout = breakout or []
    try:
        raw = await adapter.call_tool("list_indexed_periods", {"run": run_id})
        period_result = _decode_mcp_result(raw)
    except Exception as exc:
        logger.warning(
            "Period discovery failed for run %s: %s",
            run_id,
            exc.__class__.__name__,
        )
        return _mcp_controller_error(
            exc,
            f"Period discovery failed for run {run_id}.",
            fallback_reason="period_discovery_failed",
        )

    periods = _discovered_period_ids(period_result)
    if not periods:
        return json.dumps(
            {
                "status": "no_data",
                "run_id": run_id,
                "source": source,
                "type": type,
                "message": "Run has no indexed primary periods (not indexed yet?).",
            }
        )

    async def _metric(period_id: str) -> dict[str, Any]:
        arguments: dict[str, Any] = {
            "run": run_id,
            "source": source,
            "type": type,
            "resolution": resolution,
            "period": period_id,
        }
        if breakout:
            arguments["breakout"] = breakout
        if filter:
            arguments["filter"] = filter
        try:
            raw = await adapter.call_tool("get_indexed_metric", arguments)
            metric_result = _decode_mcp_result(raw)
        except Exception as exc:
            logger.warning(
                "Period-scoped metric query failed for run %s period %s: %s",
                run_id,
                period_id,
                exc.__class__.__name__,
            )
            error = json.loads(
                _mcp_controller_error(
                    exc,
                    "The structured CDM metric query failed for this period.",
                    fallback_reason="metric_query_failed",
                )
            )
            return {
                "period": period_id,
                "error": error["message"],
                **error,
            }
        values = metric_result.get("values")
        per_breakout: dict[str, dict[str, Any]] = {}
        if isinstance(values, dict):
            for key, points in values.items():
                mean, count, duration = _weighted_point_mean(points)
                per_breakout[str(key)] = {
                    "mean": mean,
                    "points": count,
                    "duration_ms": duration,
                }
        return {"period": period_id, "values": per_breakout}

    semaphore = asyncio.Semaphore(_MAX_CONCURRENT_PERIOD_QUERIES)

    async def _metric_limited(period_id: str) -> dict[str, Any]:
        async with semaphore:
            return await _metric(period_id)

    period_results = await asyncio.gather(*[_metric_limited(p) for p in periods])

    by_breakout: dict[str, list[Any]] = {}
    for result in period_results:
        values = result.get("values")
        if not isinstance(values, dict):
            continue
        for key, info in values.items():
            if not isinstance(info, dict):
                continue
            by_breakout.setdefault(key, []).append(
                (info.get("mean"), info.get("duration_ms"))
            )
    aggregate = {
        key: _aggregate_across_samples(means) for key, means in by_breakout.items()
    }

    failed = [r["period"] for r in period_results if "error" in r]
    if len(failed) == len(period_results):
        return json.dumps(
            {
                "status": "error",
                "run_id": run_id,
                "source": source,
                "type": type,
                "reason": "metric_query_failed",
                "message": "Every period-scoped metric query failed.",
                "period_results": period_results,
            }
        )

    payload: dict[str, Any] = {
        "status": "ok",
        "run_id": run_id,
        "source": source,
        "type": type,
        "breakout": breakout,
        "period_bounded": True,
        "note": (
            "Values are bounded to each discovered primary period; "
            "inter-period idle time is excluded."
        ),
        "period_results": period_results,
        "aggregate": aggregate,
    }
    if failed:
        payload["failed_periods"] = failed
    return json.dumps(payload)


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

    Call this first to discover the callable catalog (names, descriptions,
    inputSchema). Only read-only tools are listed and callable: the CDM
    tools you will usually want are list_indexed_periods, get_indexed_metric,
    get_indexed_result, list_indexed_results, get_run_summary,
    get_run_status, list_run_artifacts, get_run_artifact,
    get_local_run_summary. Tools that start, modify, post-process, index,
    or archive runs are not available to investigation agents.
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
