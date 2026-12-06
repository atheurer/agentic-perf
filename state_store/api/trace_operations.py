"""Authenticated service API for durable fenced operations."""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from ..auth import Principal
from ..trace_store import (
    OperationConflictError,
    OperationLeaseError,
    OperationRecord,
    OperationTransitionError,
    TraceStoreWriteError,
)
from .traces import _service_principal

router = APIRouter(prefix="/traces/operations", tags=["traces"])


class RegisterRequest(BaseModel):
    operation_key: str = Field(min_length=1, max_length=512)
    request_hash: str = Field(min_length=1, max_length=256)


class LeaseRequest(RegisterRequest):
    benchmark_aliases: tuple[str, str] | None = None
    ttl_seconds: float = Field(gt=0, le=86_400)


class FencedRequest(BaseModel):
    fencing_token: int = Field(ge=1)
    descriptor: dict[str, Any] | None = None
    external_ids: dict[str, Any] | None = None
    ttl_seconds: float | None = Field(default=None, gt=0, le=86_400)
    reconciliation_outcome: str = "indeterminate"


@router.get("")
async def get_operation(
    request: Request,
    _: Annotated[Principal, Depends(_service_principal)],
    operation_key: Annotated[str, Query(min_length=1, max_length=512)],
) -> dict[str, Any]:
    """Read one durable operation for service-side result reconciliation."""
    try:
        record = await asyncio.to_thread(
            request.app.state.trace_store.get_operation, operation_key
        )
        if record is None:
            raise HTTPException(404, "operation not found")
        return {"operation": record.__dict__}
    except HTTPException:
        raise
    except TraceStoreWriteError as exc:
        raise _error(exc) from exc


def _error(exc: Exception) -> HTTPException:
    if isinstance(exc, OperationConflictError):
        return HTTPException(409, str(exc))
    if isinstance(exc, (OperationLeaseError, OperationTransitionError)):
        return HTTPException(409, str(exc))
    return HTTPException(503, "trace store unavailable")


def _dispatch_transition(
    store: Any,
    action: str,
    operation_key: str,
    principal_username: str,
    body: FencedRequest,
) -> dict[str, Any]:
    """Synchronous dispatch for all transition actions.

    Called via asyncio.to_thread() so SQLite writes stay off the event loop.
    HTTPException is propagated normally by the caller.
    """
    if action == "renew":
        if body.ttl_seconds is None:
            raise HTTPException(422, "ttl_seconds is required for renew")
        record = store.renew_operation(
            operation_key, principal_username, body.fencing_token, body.ttl_seconds
        )
    elif action == "prepared":
        record = store.mark_prepared(
            operation_key, principal_username, body.fencing_token
        )
    elif action == "side-effect-started":
        record = store.mark_side_effect_started(
            operation_key, principal_username, body.fencing_token
        )
    elif action == "complete":
        record = store.complete(
            operation_key, principal_username, body.fencing_token, body.descriptor or {}
        )
    elif action == "fail":
        record = store.fail(
            operation_key, principal_username, body.fencing_token, body.descriptor or {}
        )
    elif action == "reject":
        record = store.reject(
            operation_key, principal_username, body.fencing_token, body.descriptor or {}
        )
    elif action == "release":
        # Pre-side-effect lease relinquish (#1357): clears owner and expiry
        # without terminalizing, so a retry can acquire cleanly instead of
        # waiting out the lease TTL or replaying a cached failure.
        record = store.release(operation_key, principal_username, body.fencing_token)
    elif action == "indeterminate":
        record = store.mark_indeterminate(
            operation_key, principal_username, body.fencing_token, body.descriptor or {}
        )
    elif action == "reconcile":
        if body.reconciliation_outcome not in {
            "success",
            "failure",
            "rejected",
            "indeterminate",
        }:
            raise HTTPException(422, "invalid reconciliation outcome")
        record = store.reconcile(
            operation_key,
            principal_username,
            body.fencing_token,
            body.descriptor or {},
            body.reconciliation_outcome,
        )
    elif action == "external-id":
        record = store.attach_external_id(
            operation_key,
            principal_username,
            body.fencing_token,
            body.external_ids or {},
        )
    else:
        raise HTTPException(404, "unknown operation action")
    return {"operation": record.__dict__}


@router.post("/register")
async def register(
    body: RegisterRequest,
    request: Request,
    _: Annotated[Principal, Depends(_service_principal)],
) -> dict[str, Any]:
    try:
        record, existed = await asyncio.to_thread(
            request.app.state.trace_store.register_or_get,
            OperationRecord(body.operation_key, body.request_hash, "registered"),
        )
        return {
            "operation": record.__dict__,
            "status": "existing" if existed else "registered",
        }
    except (
        OperationConflictError,
        OperationLeaseError,
        OperationTransitionError,
        TraceStoreWriteError,
    ) as exc:
        raise _error(exc) from exc


@router.post("/acquire")
async def acquire(
    body: LeaseRequest,
    request: Request,
    principal: Annotated[Principal, Depends(_service_principal)],
) -> dict[str, Any]:
    try:
        record, status = await asyncio.to_thread(
            request.app.state.trace_store.acquire_operation_result,
            body.operation_key,
            body.request_hash,
            principal.username,
            body.ttl_seconds,
            body.benchmark_aliases,
        )
        return {"operation": record.__dict__, "status": status}
    except (
        OperationConflictError,
        OperationLeaseError,
        OperationTransitionError,
        TraceStoreWriteError,
    ) as exc:
        raise _error(exc) from exc


@router.post("/{operation_key}/{action}")
async def transition(
    operation_key: str,
    action: str,
    body: FencedRequest,
    request: Request,
    principal: Annotated[Principal, Depends(_service_principal)],
) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(
            _dispatch_transition,
            request.app.state.trace_store,
            action,
            operation_key,
            principal.username,
            body,
        )
    except HTTPException:
        raise
    except (OperationLeaseError, OperationTransitionError, TraceStoreWriteError) as exc:
        raise _error(exc) from exc
