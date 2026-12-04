"""Benchmark controller-MCP error messages must be ticket-redacted."""

from __future__ import annotations

import agents.benchmark.server as benchmark
from agents.crucible_mcp import CrucibleMCPError


def test_redact_ticket_text_uses_ticket_scoped_string_redactor(monkeypatch) -> None:
    seen: list[tuple[str, str]] = []

    class _Redactor:
        def redact_string(self, ticket_id: str, text: str) -> str:
            seen.append((ticket_id, text))
            return text.replace("SECRET-TOKEN", "[REDACTED]")

    monkeypatch.setattr(
        "providers.redaction.get_shared_redactor",
        lambda: _Redactor(),
    )
    monkeypatch.setattr(benchmark, "_ticket", {"id": "PERF-TEST"})

    assert benchmark._redact_ticket_text("bearer SECRET-TOKEN") == "bearer [REDACTED]"
    assert seen == [("PERF-TEST", "bearer SECRET-TOKEN")]


def test_redact_ticket_text_without_ticket_uses_unscoped_scope(monkeypatch) -> None:
    seen: list[tuple[str, str]] = []

    class _Redactor:
        def redact_string(self, ticket_id: str, text: str) -> str:
            seen.append((ticket_id, text))
            return text.replace("SECRET-TOKEN", "[REDACTED]")

    monkeypatch.setattr(
        "providers.redaction.get_shared_redactor",
        lambda: _Redactor(),
    )
    monkeypatch.setattr(benchmark, "_ticket", {})
    monkeypatch.delenv("TICKET_ID", raising=False)

    assert benchmark._redact_ticket_text("SECRET-TOKEN") == "[REDACTED]"
    assert seen == [("unscoped", "SECRET-TOKEN")]


def test_redact_ticket_text_fails_closed_when_redactor_raises(monkeypatch) -> None:
    class _Redactor:
        def redact_string(self, ticket_id: str, text: str) -> str:
            raise RuntimeError("redactor unavailable")

    monkeypatch.setattr(
        "providers.redaction.get_shared_redactor",
        lambda: _Redactor(),
    )
    monkeypatch.setattr(benchmark, "_ticket", {"id": "PERF-TEST"})

    assert (
        benchmark._redact_ticket_text("bearer SECRET-TOKEN")
        == "[REDACTED:redaction_unavailable]"
    )


def test_summary_mcp_failure_redacts_registered_values_and_sensitive_keys(
    monkeypatch,
) -> None:
    import json

    from agents.mcp_client import MCPToolCallError
    from providers.redaction import Redactor

    redactor = Redactor()
    redactor.register("PERF-TEST", "registered_secret", "registered-secret-value")
    monkeypatch.setattr(
        "providers.redaction.get_shared_redactor",
        lambda: redactor,
    )
    monkeypatch.setattr(benchmark, "_ticket", {"id": "PERF-TEST"})

    payload = {
        "category": "framework",
        "code": "summary_backend_failed",
        "message": (
            "Authorization: Bearer bearer-secret-value; "
            "registered-secret-value; credential rejected: password=demo-secret; "
            'password="alpha\\"omega"; database unavailable; '
            "password_policy=mandatory; token_count=3; "
            "api_token='beta\\'omega'; service ready"
        ),
        "details": {
            "password": "nested-password-secret",
            "api_token": "nested-api-token-secret",
            "info": "api_token=demo-token",
            "timeout_seconds": 30,
        },
    }
    failure = MCPToolCallError(json.dumps(payload), "intentional_agent_retry")

    result = benchmark._crucible_summary_mcp_failure(failure, "run-1")
    rendered = json.dumps(result)

    assert result["reason_code"] == "summary_backend_failed"
    assert result["mcp_error"]["category"] == "framework"
    assert result["mcp_error"]["details"]["password"] == "[REDACTED:sensitive_key]"
    assert result["mcp_error"]["details"]["api_token"] == "[REDACTED:sensitive_key]"
    assert result["mcp_error"]["details"]["timeout_seconds"] == 30
    assert "database unavailable" in result["message"]
    assert "service ready" in result["message"]
    assert "password_policy=mandatory" in result["message"]
    assert "token_count=3" in result["message"]
    assert "registered-secret-value" not in rendered
    assert "bearer-secret-value" not in rendered
    assert "demo-secret" not in rendered
    assert "demo-token" not in rendered
    assert "alpha" not in rendered
    assert "beta" not in rendered
    assert "omega" not in rendered
    assert "nested-password-secret" not in rendered
    assert "nested-api-token-secret" not in rendered


import json
from types import SimpleNamespace

import httpx
import pytest


class _Redactor:
    def redact_string(self, ticket_id: str, text: str) -> str:
        assert ticket_id == "PERF-TEST"
        return text.replace("SECRET-TOKEN", "[REDACTED]")


class _ReachableAdapter:
    controller = "controller.example"

    def endpoint(self) -> str:
        return "http://controller.example:8889/mcp"

    async def health_check(self) -> None:
        raise ExceptionGroup(
            "unhandled errors in a TaskGroup",
            [httpx.ConnectError("Bearer SECRET-TOKEN")],
        )


@pytest.mark.asyncio
async def test_crucible_unavailable_message_redacts_health_check_leaf(monkeypatch):
    monkeypatch.setattr(
        "providers.redaction.get_shared_redactor",
        lambda: _Redactor(),
    )
    monkeypatch.setattr(benchmark, "_ticket", {"id": "PERF-TEST"})
    monkeypatch.setattr(benchmark, "_crucible_mcp", _ReachableAdapter())
    monkeypatch.setattr(benchmark, "_ssh", None)

    result = json.loads(
        await benchmark._ensure_crucible_mcp_available(allow_start=False)
    )

    message = result["message"]
    assert "SECRET-TOKEN" not in message
    assert "[REDACTED]" in message
    assert "TaskGroup" not in message


@pytest.mark.asyncio
async def test_crucible_start_failure_redacts_stderr_before_truncation(monkeypatch):
    class _StartSSH:
        async def run(self, host, command, timeout=30, mutating=None, **kwargs):
            return SimpleNamespace(
                exit_code=1,
                stderr="Bearer SECRET-TOKEN failed",
            )

    monkeypatch.setattr(
        "providers.redaction.get_shared_redactor",
        lambda: _Redactor(),
    )
    monkeypatch.setattr(benchmark, "_ticket", {"id": "PERF-TEST"})
    monkeypatch.setattr(benchmark, "_crucible_mcp", _ReachableAdapter())
    monkeypatch.setattr(benchmark, "_ssh", _StartSSH())

    result = json.loads(
        await benchmark._ensure_crucible_mcp_available(allow_start=True)
    )

    message = result["message"]
    assert "SECRET-TOKEN" not in message
    assert "[REDACTED]" in message


@pytest.mark.asyncio
async def test_crucible_post_start_failure_redacts_leaf(monkeypatch):
    class _PostStartAdapter(_ReachableAdapter):
        checks = 0

        async def health_check(self) -> None:
            self.checks += 1
            if self.checks == 1:
                raise httpx.ConnectError("connection refused")
            raise ExceptionGroup(
                "unhandled errors in a TaskGroup",
                [RuntimeError("Bearer SECRET-TOKEN")],
            )

    class _StartSSH:
        async def run(self, host, command, timeout=30, mutating=None, **kwargs):
            return SimpleNamespace(exit_code=0, stderr="")

    monkeypatch.setattr(
        "providers.redaction.get_shared_redactor",
        lambda: _Redactor(),
    )
    monkeypatch.setattr(benchmark, "_ticket", {"id": "PERF-TEST"})
    monkeypatch.setattr(benchmark, "_crucible_mcp", _PostStartAdapter())
    monkeypatch.setattr(benchmark, "_ssh", _StartSSH())

    result = json.loads(
        await benchmark._ensure_crucible_mcp_available(allow_start=True)
    )

    message = result["message"]
    assert "SECRET-TOKEN" not in message
    assert "[REDACTED]" in message
    assert "TaskGroup" not in message


@pytest.mark.asyncio
async def test_crucible_contract_error_branch_redacts_message(monkeypatch):
    class _ContractAdapter(_ReachableAdapter):
        async def health_check(self) -> None:
            raise CrucibleMCPError(
                "invalid_configuration",
                "Bearer SECRET-TOKEN",
            )

    monkeypatch.setattr(
        "providers.redaction.get_shared_redactor",
        lambda: _Redactor(),
    )
    monkeypatch.setattr(benchmark, "_ticket", {"id": "PERF-TEST"})
    monkeypatch.setattr(benchmark, "_crucible_mcp", _ContractAdapter())
    monkeypatch.setattr(benchmark, "_ssh", None)

    result = json.loads(
        await benchmark._ensure_crucible_mcp_available(allow_start=False)
    )

    message = result["message"]
    assert "SECRET-TOKEN" not in message
    assert "[REDACTED]" in message


@pytest.mark.asyncio
async def test_crucible_start_exception_branch_redacts_message(monkeypatch):
    class _StartSSH:
        async def run(self, host, command, timeout=30, mutating=None, **kwargs):
            raise RuntimeError("Bearer SECRET-TOKEN")

    monkeypatch.setattr(
        "providers.redaction.get_shared_redactor",
        lambda: _Redactor(),
    )
    monkeypatch.setattr(benchmark, "_ticket", {"id": "PERF-TEST"})
    monkeypatch.setattr(benchmark, "_crucible_mcp", _ReachableAdapter())
    monkeypatch.setattr(benchmark, "_ssh", _StartSSH())

    result = json.loads(
        await benchmark._ensure_crucible_mcp_available(allow_start=True)
    )

    message = result["message"]
    assert "SECRET-TOKEN" not in message
    assert "[REDACTED]" in message


@pytest.mark.asyncio
async def test_grouped_http_rejection_never_triggers_service_start(monkeypatch):
    class _MixedRejectionAdapter(_ReachableAdapter):
        async def health_check(self) -> None:
            request = httpx.Request("GET", "http://controller.example:8889/mcp")
            response = httpx.Response(401, request=request)
            raise ExceptionGroup(
                "unhandled errors in a TaskGroup",
                [
                    httpx.HTTPStatusError(
                        "unauthorized",
                        request=request,
                        response=response,
                    ),
                    httpx.ReadError("read failed"),
                ],
            )

    class _StartSSH:
        calls = 0

        async def run(self, host, command, timeout=30, mutating=None, **kwargs):
            self.calls += 1
            return SimpleNamespace(exit_code=0, stderr="")

    ssh = _StartSSH()
    monkeypatch.setattr(
        "providers.redaction.get_shared_redactor",
        lambda: _Redactor(),
    )
    monkeypatch.setattr(benchmark, "_ticket", {"id": "PERF-TEST"})
    monkeypatch.setattr(benchmark, "_crucible_mcp", _MixedRejectionAdapter())
    monkeypatch.setattr(benchmark, "_ssh", ssh)

    result = json.loads(
        await benchmark._ensure_crucible_mcp_available(allow_start=True)
    )

    assert ssh.calls == 0
    assert "rejected the request" in result["message"]
    assert "not reachable" not in result["message"]
