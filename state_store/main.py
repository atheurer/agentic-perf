from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from orchestrator.config import ConfigFileError, _load_config_file
from paths import (
    AGENTIC_PERF_HOME,
    TRACE_DB_PATH,
    get_instance_name,
    persistence_root_fingerprint,
)
from providers.benchmark_identity import (
    ApprovalEnvelopeBindingError,
    MalformedApprovalEntryError,
)
from providers.events import EventBus
from providers.tracing import TraceContext, bind_trace_context, reset_trace_context

from .api.executors import BoundedThreadPoolExecutor
from .api.router import api_router, chat_router, health_router, webhook_router
from .api.traces import TraceIngestBodyLimitMiddleware
from .audit import AuditLog, set_actor
from .auth import (
    load_or_generate_token,
    load_or_generate_validator_token,
    make_auth_dependency,
)
from .config import (
    MAX_EXECUTOR_QUEUE_SIZE,
    MAX_EXECUTOR_WORKERS,
    _auth_settings,
    _executor_settings,
    _rate_limit_settings,
    validate_runtime_config,
)
from .config import (
    _validate_positive_int as _validate_positive_int,
)
from .process_lock import PersistenceRootLock
from .ratelimit import (
    AuthFailureLimiter,
    RateLimiter,
    make_rate_limit_dependency,
)
from .store import TicketStore, UnverifiedIterationWrite
from .trace_store import TraceStore, TraceStoreWriteError

__all__ = ["MAX_EXECUTOR_QUEUE_SIZE", "MAX_EXECUTOR_WORKERS"]

STATIC_DIR = Path(__file__).parent / "static"
_EXECUTOR_SHUTDOWN_TIMEOUT_SECONDS = 5.0

logger = logging.getLogger(__name__)

# Static structured 409 detail for a persisted approval audit envelope that
# is bound to another ticket/approval. Every ticket-reading route maps the
# underlying ApprovalEnvelopeBindingError to this exact body.
APPROVAL_ENVELOPE_BINDING_CONFLICT: dict[str, str] = {
    "reason": ApprovalEnvelopeBindingError.reason_code,
    "message": (
        "Persisted approval identity mismatch. Check the state-store log for the "
        "ticket and approval IDs, then follow Manual approval repair in "
        "docs/http-audit-inventory.md."
    ),
}
# Ensure startup logs are visible even when uvicorn uses
# --log-level warning (which only affects uvicorn's loggers).
if not logger.handlers and not logging.root.handlers:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

_runtime_locks: dict[Path, tuple[PersistenceRootLock, int]] = {}
_runtime_locks_guard = threading.Lock()


async def _set_audit_actor(request: Request) -> None:
    principal = getattr(request.state, "principal", None)
    ip = request.client.host if request.client else "unknown"
    if principal:
        set_actor(principal.kind, principal.username, ip)


def mount_routers(
    app: FastAPI,
    auth: Any,
    rate_limit: Any = None,
) -> None:
    """Mount API, health, and webhook routers with dependencies.

    Factored out so test helpers (which clear and re-mount routers)
    can use the same wiring as production. ``rate_limit`` may be
    ``None`` to skip the rate-limit dependency.
    """
    deps: list = [Depends(auth), Depends(_set_audit_actor)]
    if rate_limit is not None:
        deps.append(Depends(rate_limit))
    app.include_router(api_router, dependencies=deps)
    app.include_router(health_router)
    app.include_router(webhook_router)
    app.include_router(chat_router)


def _trace_read_operation(path: str) -> str | None:
    if path == "/api/v1/traces/export":
        return "trace_export"
    if path == "/api/v1/traces/query":
        return "trace_query"
    trace_prefix = "/api/v1/traces/"
    trace_parts = path[len(trace_prefix) :].split("/")
    if (
        path.startswith(trace_prefix)
        and len(trace_parts) >= 3
        and trace_parts[1] == "payloads"
    ):
        return "trace_payload_read"
    if path.startswith(
        (
            "/api/v1/traces/tickets/",
            "/api/v1/traces/invocations/",
            "/api/v1/traces/actions/",
        )
    ):
        return "trace_query"
    return None


def _trace_read_ticket_id(request: Request) -> str | None:
    ticket_id = request.query_params.get("ticket_id")
    if ticket_id:
        return ticket_id
    prefix = "/api/v1/traces/tickets/"
    if request.url.path.startswith(prefix):
        return unquote(request.url.path[len(prefix) :].split("/", 1)[0]) or None
    prefix = "/api/v1/traces/"
    parts = request.url.path[len(prefix) :].split("/")
    if (
        request.url.path.startswith(prefix)
        and len(parts) >= 3
        and parts[1] == "payloads"
    ):
        return unquote(parts[0]) or None
    return None


def _initialize_runtime(app: FastAPI, port: int, cfg: dict) -> None:
    """Construct writable runtime components only after the root lock is held."""
    logger.info("Initializing trace store...")
    from .status import record_store_status

    record_store_status("initializing_trace_store")
    app.state.trace_store = TraceStore(TRACE_DB_PATH)
    app.state.trace_instance_id = get_instance_name()
    executor_settings = _executor_settings(cfg)
    app.state.trace_query_shutdown = threading.Event()
    app.state.trace_query_executor = BoundedThreadPoolExecutor(
        max_workers=executor_settings["query_workers"],
        queue_size=executor_settings["query_queue_size"],
        thread_name_prefix="trace-query",
    )
    app.state.trace_query_slots = app.state.trace_query_executor.slots
    app.state.trace_ingestion_executor = BoundedThreadPoolExecutor(
        max_workers=executor_settings["ingestion_workers"],
        queue_size=executor_settings["ingestion_queue_size"],
        thread_name_prefix="trace-ingestion",
    )
    app.state.trace_ingestion_slots = app.state.trace_ingestion_executor.slots
    app.state.trace_query_audit_executor = BoundedThreadPoolExecutor(
        max_workers=1,
        queue_size=executor_settings["query_queue_size"],
        thread_name_prefix="trace-query-audit",
    )
    app.state.trace_query_audit_slots = app.state.trace_query_audit_executor.slots
    app.state.trace_query_audit_fallback_executor = BoundedThreadPoolExecutor(
        max_workers=1,
        queue_size=0,
        thread_name_prefix="trace-query-audit-fallback",
    )
    app.state.trace_query_audit_fallback_slots = (
        app.state.trace_query_audit_fallback_executor.slots
    )
    app.state.control_executor = BoundedThreadPoolExecutor(
        max_workers=executor_settings["control_workers"],
        queue_size=0,
        thread_name_prefix="state-store-control",
    )
    app.state.control_slots = app.state.control_executor.slots
    app.state.lease_executor = BoundedThreadPoolExecutor(
        max_workers=executor_settings["lease_workers"],
        queue_size=0,
        thread_name_prefix="state-store-lease",
    )
    app.state.lease_slots = app.state.lease_executor.slots
    app.state.trace_query_max_rss_bytes = executor_settings["max_rss_mb"] * 1024 * 1024
    app.state.trace_health = {
        "ingested": 0,
        "ingestion_failures": 0,
        "schema_rejections": 0,
        "quarantined_frames": 0,
        "audit_queue_fallbacks": 0,
        "ingestion_queue_rejections": 0,
        "ingestion_body_rejections": 0,
    }

    token = load_or_generate_token()
    app.state.api_token = token
    app.state.benchmark_validator_token = load_or_generate_validator_token()
    app.state.benchmark_validation_capabilities = {}

    multi_user, anonymous_read, token_ttl_days = _auth_settings(cfg)
    app.state.multi_user = multi_user
    app.state.anonymous_read = anonymous_read
    app.state.token_ttl_days = token_ttl_days
    if anonymous_read:
        logger.info("Anonymous read-only access enabled")

    user_store = None
    if multi_user:
        from .identity import UserStore

        user_store = UserStore()
    app.state.user_store = user_store

    if token_ttl_days > 0 and multi_user and user_store is not None:
        now = datetime.now(timezone.utc)

        def _token_age_days(u) -> int:
            issued = u.token_issued_at or u.created_at
            if issued.tzinfo is None:
                issued = issued.replace(tzinfo=timezone.utc)
            return (now - issued).days

        expired = [
            u.username
            for u in user_store.list_users()
            if _token_age_days(u) >= token_ttl_days
        ]
        if expired:
            logger.warning(
                "Token TTL is %d days — %d user(s) have already-expired tokens: %s",
                token_ttl_days,
                len(expired),
                ", ".join(sorted(expired)),
            )

    # ── Rate limiting ────────────────────────────────────────
    (
        rl_enabled,
        rl_per_user_rpm,
        rl_burst,
        rl_exempt_service,
        rl_auth_failures_per_min,
    ) = _rate_limit_settings(cfg)

    auth_failure_limiter: AuthFailureLimiter | None = None
    rate_limiter: RateLimiter | None = None
    rate_limit_dep = None

    if rl_enabled:
        auth_failure_limiter = AuthFailureLimiter(
            failures_per_min=rl_auth_failures_per_min,
        )
        if multi_user:
            rate_limiter = RateLimiter(
                rpm=rl_per_user_rpm,
                burst=rl_burst,
                exempt_service=rl_exempt_service,
            )
            rate_limit_dep = make_rate_limit_dependency(rate_limiter)
            logger.info(
                "Rate limiting enabled: %d rpm, burst %d, service exempt=%s",
                rl_per_user_rpm,
                rl_burst,
                rl_exempt_service,
            )
        logger.info(
            "Auth failure limiting enabled: %d failures/min",
            rl_auth_failures_per_min,
        )

    app.state.rate_limiter = rate_limiter
    app.state.auth_failure_limiter = auth_failure_limiter

    auth = make_auth_dependency(
        token,
        multi_user=multi_user,
        user_store=user_store,
        token_ttl_days=token_ttl_days,
        auth_failure_limiter=auth_failure_limiter,
        anonymous_read=anonymous_read,
    )
    app.state.auth_dependency = auth

    from providers.redaction import Redactor

    audit_redactor = Redactor()
    # EventBus and AuditLog reuse the authoritative app.state.trace_store
    # instance to avoid opening redundant SQLite connections and repeated checks.
    # Security wiring: AuditLog(redactor=...) must remain connected to the
    # same redactor as EventBus so sensitive audit fields are scrubbed.
    audit_log = AuditLog(
        redactor=audit_redactor,
        trace_store=app.state.trace_store,
        process_identity=getattr(app.state, "store_diagnostics", {}),
    )
    app.state.audit_log = audit_log
    app.state.event_bus = EventBus(
        redactor=audit_redactor, trace_store=app.state.trace_store
    )
    record_store_status("loading_tickets")
    logger.info("Loading tickets from disk...")
    app.state.store = TicketStore(
        audit_log=audit_log,
        event_bus=app.state.event_bus,
        trace_store=app.state.trace_store,
    )
    record_store_status("mounting_routers")
    mount_routers(app, auth, rate_limit_dep)

    moderation_cfg = cfg.get("moderation", {})
    if not isinstance(moderation_cfg, dict):
        raise ValueError("moderation must be an object")
    moderation_enabled = moderation_cfg.get("enabled", True)
    if not isinstance(moderation_enabled, bool):
        raise ValueError("moderation.enabled must be a boolean")

    chat_cfg = cfg.get("chat", {})
    if chat_cfg.get("enabled", False):
        try:
            from agents.chat.agent import ChatAgent
            from providers.llm.factory import create_llm_provider

            llm_cfg = cfg.get("llm", {})
            if not moderation_enabled:
                logger.warning("Content moderation explicitly disabled for chat")
            chat_model_cfg = cfg.get("agent_models", {}).get("chat", {})
            provider = llm_cfg.get("provider", "")
            model = chat_model_cfg.get("model", llm_cfg.get("model", ""))
            if provider and model:
                chat_llm = create_llm_provider(
                    provider=provider,
                    model=model,
                    api_key=llm_cfg.get("api_key", ""),
                    backend=llm_cfg.get("backend", ""),
                    project_id=llm_cfg.get("project_id", ""),
                    region=llm_cfg.get("region", ""),
                    moderation={"enabled": moderation_enabled},
                )
                if max_tokens := chat_model_cfg.get("max_tokens"):
                    chat_llm.max_tokens = int(max_tokens)
                if timeout := chat_model_cfg.get("timeout"):
                    chat_llm.timeout = float(timeout)
                app.state.chat_agent = ChatAgent(
                    llm=chat_llm,
                    store_url=f"http://localhost:{port}",
                    max_tool_rounds=int(chat_model_cfg.get("max_tool_rounds", 10)),
                    audit_token=token,
                    moderation_enabled=moderation_enabled,
                )
                logger.info("Chat LLM safety profile: %s", chat_llm.safety_profile())
                logger.info("Chat agent enabled (model=%s)", model)
            else:
                logger.warning("Chat enabled but no LLM provider/model configured")
        except Exception:
            logger.exception("Failed to initialize chat agent")


def _acquire_runtime_lock(port: int) -> PersistenceRootLock:
    """Acquire one process-wide reference to the authoritative root lock."""
    root = AGENTIC_PERF_HOME.resolve()
    with _runtime_locks_guard:
        shared = _runtime_locks.get(root)
        if shared is not None:
            lock, references = shared
            _runtime_locks[root] = (lock, references + 1)
            return lock
        lock = PersistenceRootLock(root, port)
        lock.acquire()
        _runtime_locks[root] = (lock, 1)
        return lock


def _release_runtime_lock(lock: PersistenceRootLock) -> None:
    root = lock.root.resolve()
    with _runtime_locks_guard:
        shared = _runtime_locks.get(root)
        if shared is None:
            return
        _, references = shared
        if references > 1:
            _runtime_locks[root] = (lock, references - 1)
            return
        del _runtime_locks[root]
        lock.release()


def _reset_runtime_locks_after_fork() -> None:
    """Discard parent lock descriptors and cache state in a forked child."""
    global _runtime_locks_guard
    for lock, _ in _runtime_locks.values():
        lock.close_inherited()
    _runtime_locks.clear()
    # A thread other than the forking thread may have held the old mutex.
    _runtime_locks_guard = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_runtime_locks_after_fork)


def _start_runtime(app: FastAPI, port: int) -> None:
    """Acquire the root lock before constructing any writable backend."""
    from .status import record_store_status

    if getattr(app.state, "runtime_initialized", False):
        if getattr(app.state, "runtime_pid", None) == os.getpid():
            return
        _discard_inherited_runtime(app)
    # Auth defaults are safe only when the config is absent. A present but
    # unreadable config must never silently replace the configured policy.
    try:
        cfg = _load_config_file(strict=True)
        validate_runtime_config(cfg)
    except (ConfigFileError, ValueError) as exc:
        logger.error("State store refused startup: %s", exc)
        raise
    logger.info("Acquiring persistence root lock...")
    lock = _acquire_runtime_lock(port)
    record_store_status("lock_acquired")
    logger.info("Lock acquired (store_id=%s)", lock.store_id)
    app.state.process_lock = lock
    app.state.store_diagnostics = {
        "store_id": lock.store_id,
        "process_session_id": lock.session_id,
        "persistence_root_fingerprint": persistence_root_fingerprint(),
        "instance_name": get_instance_name(),
        "process": lock.metadata,
    }
    try:
        _initialize_runtime(app, port, cfg)
        app.state.runtime_initialized = True
        app.state.runtime_pid = os.getpid()
        record_store_status("runtime_ready")
        logger.info(
            "State store started: store_id=%s session_id=%s root=%s",
            lock.store_id,
            lock.session_id,
            app.state.store_diagnostics["persistence_root_fingerprint"],
        )
    except Exception:
        _release_runtime_lock(lock)
        app.state.process_lock = None
        raise


def _discard_inherited_runtime(app: FastAPI) -> None:
    """Close fork-inherited backend objects without touching parent locks."""
    for name in ("event_bus", "audit_log"):
        adapter = getattr(app.state, name, None)
        if adapter is not None:
            adapter.close()
    trace_store = getattr(app.state, "trace_store", None)
    if trace_store is not None:
        trace_store.close()
    app.state.runtime_initialized = False
    app.state.runtime_pid = None
    app.state.process_lock = None


def _close_runtime(app: FastAPI) -> None:
    from .status import clear_store_status

    if not getattr(app.state, "runtime_initialized", False):
        return
    if getattr(app.state, "runtime_shutdown_blocked", False):
        return
    if getattr(app.state, "runtime_pid", None) != os.getpid():
        _discard_inherited_runtime(app)
        return
    shutdown = getattr(app.state, "trace_query_shutdown", None)
    if shutdown is not None:
        shutdown.set()
    executors = []
    for name in (
        "trace_query_executor",
        "trace_ingestion_executor",
        "control_executor",
        "lease_executor",
        "trace_query_audit_executor",
        "trace_query_audit_fallback_executor",
    ):
        executor = getattr(app.state, name, None)
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)
            setattr(app.state, name, None)
            executors.append(executor)
    deadline = time.monotonic() + _EXECUTOR_SHUTDOWN_TIMEOUT_SECONDS
    for executor in executors:
        wait_for_idle = getattr(executor, "wait_for_idle", None)
        if wait_for_idle is None:
            continue
        if not wait_for_idle(max(0.0, deadline - time.monotonic())):
            logger.error(
                "State-store worker did not stop within %.1fs; leaving shared "
                "stores open for forced process termination",
                _EXECUTOR_SHUTDOWN_TIMEOUT_SECONDS,
            )
            app.state.runtime_shutdown_blocked = True
            return
    for name in ("event_bus", "audit_log"):
        adapter = getattr(app.state, name, None)
        if adapter is not None:
            adapter.close()
    app.state.trace_store.close()
    app.state.runtime_initialized = False
    app.state.runtime_pid = None
    app.state.runtime_shutdown_blocked = False
    lock = getattr(app.state, "process_lock", None)
    if lock is not None:
        _release_runtime_lock(lock)
        app.state.process_lock = None
    clear_store_status()


def create_app(*, initialize_immediately: bool = False) -> FastAPI:
    port = int(os.environ.get("STORE_PORT", "8090"))

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if not getattr(app.state, "runtime_initialized", False):
            _start_runtime(app, port)

        # Periodic WAL checkpoint task to prevent trace.db WAL
        # growth.  The WAL is memory-mapped by readers; an
        # unbounded WAL causes linear memory growth (#1074).
        async def _periodic_wal_checkpoint() -> None:
            while True:
                await asyncio.sleep(300)  # every 5 minutes
                ts = getattr(app.state, "trace_store", None)
                if ts is not None and hasattr(ts, "checkpoint"):
                    await asyncio.to_thread(ts.checkpoint)

        checkpoint_task = asyncio.create_task(_periodic_wal_checkpoint())
        try:
            yield
        finally:
            checkpoint_task.cancel()
            _close_runtime(app)

    app = FastAPI(title="Agentic Perf State Store", version="0.1.0", lifespan=lifespan)
    app.state.trace_health = {
        "ingested": 0,
        "ingestion_failures": 0,
        "schema_rejections": 0,
        "quarantined_frames": 0,
        "ingestion_queue_rejections": 0,
        "ingestion_body_rejections": 0,
    }

    @app.middleware("http")
    async def restore_trace_context(request: Request, call_next):
        """Restore correlation only from an authenticated internal caller.

        Middleware runs before route dependencies, so authenticate here before
        binding anything.  A user token (or a forged marker) may authorize the
        route but can never choose its causal parent.
        """
        if request.headers.get("X-Agentic-Perf-Causal-Context") != "v1":
            return await call_next(request)
        auth = getattr(request.app.state, "auth_dependency", None)
        if auth is None:
            return await call_next(request)
        try:
            principal = await auth(request)
        except HTTPException:
            # The route dependency returns the normal authentication response;
            # importantly, no untrusted context is bound on that path.
            return await call_next(request)
        if principal.kind != "service":
            return await call_next(request)
        traceparent = request.headers.get("traceparent", "").split("-")
        try:
            context = TraceContext(
                ticket_id=request.headers.get("X-Agentic-Perf-Ticket-Id") or None,
                agent_id=request.headers.get("X-Agentic-Perf-Agent-Id") or None,
                invocation_id=request.headers.get("X-Agentic-Perf-Invocation-Id")
                or None,
                trace_id=traceparent[1],
                action_id=request.headers.get("X-Agentic-Perf-Action-Id")
                or traceparent[2],
                parent_action_id=request.headers.get("X-Agentic-Perf-Parent-Action-Id")
                or None,
            )
        except (IndexError, ValueError):
            return await call_next(request)
        token = bind_trace_context(context)
        try:
            return await call_next(request)
        finally:
            reset_trace_context(token)

    @app.middleware("http")
    async def audit_trace_auth_attempt(request: Request, call_next):
        """Audit trace reads rejected before endpoint code runs."""
        response = await call_next(request)
        operation = _trace_read_operation(request.url.path)
        if operation and response.status_code in (401, 422, 429):
            audit_log = getattr(request.app.state, "audit_log", None)
            if audit_log is not None:
                error = {
                    401: "authentication rejected",
                    422: "request validation rejected",
                    429: "rate limit rejected",
                }[response.status_code]
                from .api.traces import (
                    TraceAuditFallbackUnavailable,
                    _audit_write,
                    _run_trace_audit_worker,
                )

                # Route dependencies run in a task context that does not flow
                # back into BaseHTTPMiddleware. Restore the principal here so
                # the audit worker inherits the authenticated identity.
                await _set_audit_actor(request)
                try:
                    await _run_trace_audit_worker(
                        request,
                        _audit_write(audit_log),
                        operation,
                        _trace_read_ticket_id(request) or "*",
                        {"outcome": "denied", "error": error},
                    )
                except (TraceAuditFallbackUnavailable, TraceStoreWriteError):
                    logger.exception(
                        "Failed to audit denied trace request for %s",
                        request.url.path,
                    )
        return response

    @app.exception_handler(RequestValidationError)
    async def count_trace_schema_rejections(
        request: Request, exc: RequestValidationError
    ) -> Response:
        if request.url.path.startswith("/api/v1/traces/events"):
            app.state.trace_health["schema_rejections"] += 1
        return await request_validation_exception_handler(request, exc)

    @app.exception_handler(UnverifiedIterationWrite)
    async def unverified_iteration_write(
        request: Request, exc: UnverifiedIterationWrite
    ) -> JSONResponse:
        logger.warning("Could not verify a pending iteration write: %s", exc)
        return JSONResponse(
            status_code=409,
            content={"detail": {"reason": "unverified_iteration_write"}},
        )

    @app.exception_handler(MalformedApprovalEntryError)
    async def malformed_approval_entry(
        request: Request, exc: MalformedApprovalEntryError
    ) -> JSONResponse:
        logger.warning("Malformed approval entry: %s", exc)
        return JSONResponse(
            status_code=409, content={"detail": {"reason": exc.reason_code}}
        )

    @app.exception_handler(ApprovalEnvelopeBindingError)
    async def approval_envelope_binding_conflict(
        request: Request, exc: ApprovalEnvelopeBindingError
    ) -> JSONResponse:
        logger.warning("Approval audit envelope binding conflict: %s", exc)
        return JSONResponse(
            status_code=409,
            content={"detail": dict(APPROVAL_ENVELOPE_BINDING_CONFLICT)},
        )

    app.add_middleware(TraceIngestBodyLimitMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            f"http://localhost:{port}",
            f"http://127.0.0.1:{port}",
        ],
        allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE"],
        allow_headers=["Authorization", "Content-Type"],
    )

    if initialize_immediately:
        _start_runtime(app, port)

    def close_compatibility_runtime() -> None:
        """Keep direct in-process app users able to release test resources."""
        _close_runtime(app)

    app.router.on_shutdown.append(close_compatibility_runtime)
    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

        @app.get("/")
        def serve_dashboard():
            index_path = STATIC_DIR / "index.html"
            html = index_path.read_text()
            inject_token = "" if app.state.multi_user else app.state.api_token
            token_script = f'<script>window.API_TOKEN="{inject_token}";</script>'
            html = html.replace("</head>", f"{token_script}</head>", 1)
            return HTMLResponse(
                content=html,
                headers={"Cache-Control": "no-cache"},
            )

    return app


app = create_app(initialize_immediately=False)

if __name__ == "__main__":
    uvicorn.run(
        "state_store.main:app",
        host="0.0.0.0",
        port=8090,
    )
