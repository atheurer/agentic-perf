"""Benchmark controller-MCP error messages must be ticket-redacted."""

from __future__ import annotations

import agents.benchmark.server as benchmark


def test_redact_ticket_text_uses_ticket_scoped_redactor(monkeypatch) -> None:
    class _Redactor:
        def redact(self, ticket_id: str, value: str) -> str:
            assert ticket_id == "PERF-TEST"
            return value.replace("SECRET-TOKEN", "[REDACTED]")

    monkeypatch.setattr(
        "providers.redaction.get_shared_redactor",
        lambda: _Redactor(),
    )
    monkeypatch.setattr(benchmark, "_ticket", {"id": "PERF-TEST"})

    assert benchmark._redact_ticket_text("bearer SECRET-TOKEN") == "bearer [REDACTED]"


def test_redact_ticket_text_without_ticket_returns_unchanged(monkeypatch) -> None:
    monkeypatch.setattr(benchmark, "_ticket", {})
    monkeypatch.delenv("TICKET_ID", raising=False)

    assert benchmark._redact_ticket_text("SECRET-TOKEN") == "SECRET-TOKEN"
