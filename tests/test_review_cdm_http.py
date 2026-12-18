from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

import agents.review.server as review
from agents.mcp_client import MCPToolCallError


class ReviewMCP:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        self.calls.append((name, arguments))
        if name == "get_run_summary":
            if arguments.get("mcp_job_id") == "job-1":
                return json.dumps({"summary": {"status": "completed"}})
            raise RuntimeError("unknown mcp job")
        if name == "list_local_runs":
            assert arguments == {"limit": 1000, "offset": 0}
            return json.dumps(
                {
                    "runs": [
                        {
                            "run_id": "historical-1",
                            "path": "/var/lib/crucible/run/iperf--2026-12-03--historical-1",
                            "status": "failed",
                        }
                    ],
                    "complete": True,
                }
            )
        if name == "get_local_run_summary":
            if arguments["run_path"].endswith("no-summary"):
                raise RuntimeError("result-summary unavailable")
            return json.dumps({"summary": {"status": "historical"}})
        if name == "list_run_artifacts":
            if "mcp_job_id" in arguments and arguments["mcp_job_id"] != "job-1":
                raise RuntimeError("unknown mcp job")
            artifacts = [
                {"artifact_path": "results.json", "size": 12, "retrievable": True},
                {"artifact_path": "raw/result.json", "size": 20, "retrievable": True},
            ]
            offset = arguments.get("offset", 0)
            page = artifacts[offset : offset + 1]
            return json.dumps(
                {
                    "artifacts": page,
                    "complete": offset + 1 >= len(artifacts),
                    "next_offset": None if offset + 1 >= len(artifacts) else offset + 1,
                }
            )
        if name == "get_run_artifact":
            return json.dumps(
                {
                    "text": "metric payload",
                    "artifact_path": arguments["artifact_path"],
                    "run_path": arguments.get("run_path"),
                    "size": 13,
                    "offset": arguments.get("offset", 0),
                    "next_offset": None,
                    "complete": True,
                }
            )
        if name == "list_indexed_periods":
            periods = {
                "run-1": ["p1"],
                "run-2": ["p1"],
                "run-3": ["p1", "p2"],
                "run-4": ["p2"],
            }
            return json.dumps(
                {
                    "periods": [
                        {"primary_period_id": period}
                        for period in periods[arguments["run"]]
                    ]
                }
            )
        if name == "get_indexed_metric":
            return json.dumps({"values": {"all": [{"value": 4}, {"value": 6}]}})
        raise AssertionError(f"unexpected MCP tool {name}")


@pytest.fixture
def review_mcp(monkeypatch):
    adapter = ReviewMCP()
    monkeypatch.setattr(review, "_cdm_initialized", True)
    monkeypatch.setattr(review, "_initialized", False)
    ticket = {
        "id": "PERF-REVIEW",
        "custom_fields": {
            "assigned_hardware_ips": {"controller": "controller.example"},
            "host_bindings": {
                "H1": {
                    "host": "controller.example",
                    "roles": ["controller"],
                }
            },
        },
    }
    monkeypatch.setattr(review, "_ticket", ticket)
    monkeypatch.setattr(review, "_crucible_mcp", adapter)

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return ticket

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, _url):
            return Response()

    monkeypatch.setattr(review, "AuditedAsyncHTTPClient", lambda **_kwargs: Client())
    return adapter


@pytest.mark.asyncio
@pytest.mark.parametrize("details", [["runfile"], ["summary", "runfile"]])
async def test_indexed_summary_rejects_mixed_runfile_request(
    review_mcp: ReviewMCP, details: list[str]
) -> None:
    result = json.loads(
        await review.get_run_summary(
            "H1", "job-1", requested_details=details, include_metric_types=True
        )
    )
    assert result["reason"] == "invalid_details"
    assert not review_mcp.calls


@pytest.mark.asyncio
async def test_summary_uses_direct_mcp_job_and_bounded_historical_lookup(review_mcp):
    direct = json.loads(await review.get_run_summary("H1", "job-1"))
    assert direct["identifier_type"] == "mcp_job"
    assert direct["summary"] == {"status": "completed"}
    assert ("get_run_summary", {"mcp_job_id": "job-1"}) in review_mcp.calls

    historical = json.loads(await review.get_run_summary("H1", "historical-1"))
    assert historical["identifier_type"] == "historical_run"
    assert historical["summary"] == {"status": "historical"}
    assert (
        "get_local_run_summary",
        {"run_path": "/var/lib/crucible/run/iperf--2026-12-03--historical-1"},
    ) in (review_mcp.calls)


@pytest.mark.asyncio
async def test_summary_only_uses_ssh_when_mcp_is_unavailable(review_mcp, monkeypatch):
    monkeypatch.setattr(review, "_crucible_mcp", None)

    class SSH:
        async def run(self, _host, command, *, timeout, mutating):
            if "result-summary.json" in command:
                payload = {
                    "summary": {
                        "status": "status-from-file",
                        "run_status": "run-status-from-file",
                        "run_id": "run-id-from-file",
                        "runs": [{"throughput": 84}],
                    }
                }
            elif '"run_root":str(configured_run_root())' in command:
                payload = {"run_root": "/var/lib/crucible/run"}
            else:
                payload = {
                    "complete": True,
                    "runs": [
                        {
                            "run_id": "historical-1",
                            "path": (
                                "/var/lib/crucible/run/iperf--2026-12-03--historical-1"
                            ),
                            "status": "failed",
                        }
                    ],
                    "run_root": "/var/lib/crucible/run",
                    "scanned": 1,
                }
            return SimpleNamespace(exit_code=0, stdout=json.dumps(payload), stderr="")

    ssh = SSH()

    async def ensure_ssh():
        monkeypatch.setattr(review, "_ssh", ssh)

    async def missing_mcp_adapter(*_args, **_kwargs):
        return None, None

    monkeypatch.setattr(review, "_ssh", None)
    monkeypatch.setattr(review, "_ensure_init", ensure_ssh)
    monkeypatch.setattr(review, "_review_adapter", missing_mcp_adapter)

    result = json.loads(await review.get_run_summary("H1", "historical-1"))

    assert result["status"] == "ok"
    assert result["summary_status"] == "available"
    assert result["identifier_type"] == "historical_run"
    assert result["run_id"] == "historical-1"
    assert result["run_status"] == "failed"
    assert "summary_error" not in result
    assert result["summary"] == {
        "status": "status-from-file",
        "run_status": "run-status-from-file",
        "run_id": "run-id-from-file",
        "runs": [{"throughput": 84}],
    }


@pytest.mark.asyncio
async def test_summary_only_uses_ssh_when_mcp_transport_fails(review_mcp, monkeypatch):
    class TransportDown:
        async def call_tool(self, _name, _arguments):
            raise OSError("connection refused")

    adapter = TransportDown()

    class SSH:
        async def run(self, _host, command, *, timeout, mutating):
            if "result-summary.json" in command:
                payload = {
                    "summary": {
                        "status": "summary-file-status",
                        "runs": [{"throughput": 84}],
                    }
                }
            elif '"run_root":str(configured_run_root())' in command:
                payload = {"run_root": "/var/lib/crucible/run"}
            else:
                payload = {
                    "complete": True,
                    "runs": [
                        {
                            "run_id": "historical-1",
                            "path": "/var/lib/crucible/run/iperf--2026-12-03--historical-1",
                            "status": "failed",
                        }
                    ],
                    "run_root": "/var/lib/crucible/run",
                    "scanned": 1,
                }
            return SimpleNamespace(exit_code=0, stdout=json.dumps(payload), stderr="")

    ssh = SSH()

    async def ensure_ssh():
        monkeypatch.setattr(review, "_ssh", ssh)

    async def transport_failed_adapter(*_args, **_kwargs):
        return adapter, None

    monkeypatch.setattr(review, "_crucible_mcp", adapter)
    monkeypatch.setattr(review, "_ssh", None)
    monkeypatch.setattr(review, "_ensure_init", ensure_ssh)
    monkeypatch.setattr(review, "_review_adapter", transport_failed_adapter)

    result = json.loads(await review.get_run_summary("H1", "historical-1"))

    assert result["status"] == "ok"
    assert result["run_id"] == "historical-1"
    assert result["run_status"] == "failed"
    assert result["summary"] == {
        "status": "summary-file-status",
        "runs": [{"throughput": 84}],
    }


@pytest.mark.asyncio
async def test_summary_only_uses_ssh_when_mcp_secret_is_missing(
    review_mcp, monkeypatch
):
    from agents.crucible_mcp import CrucibleMCPAdapter, CrucibleMCPSettings

    class MissingSecretProvider:
        async def get_secret(self, _name):
            return None

    adapter = CrucibleMCPAdapter(
        controller="controller.example",
        ticket_id="PERF-REVIEW",
        agent_id="review-agent",
        settings=CrucibleMCPSettings(),
        secrets_provider=MissingSecretProvider(),
    )

    class SSH:
        async def run(self, _host, command, *, timeout, mutating):
            if "result-summary.json" in command:
                payload = {"summary": {"runs": [{"throughput": 84}]}}
            elif '"run_root":str(configured_run_root())' in command:
                payload = {"run_root": "/var/lib/crucible/run"}
            else:
                payload = {
                    "complete": True,
                    "runs": [
                        {
                            "run_id": "historical-1",
                            "path": "/var/lib/crucible/run/iperf--2026-12-03--historical-1",
                            "status": "failed",
                        }
                    ],
                    "run_root": "/var/lib/crucible/run",
                    "scanned": 1,
                }
            return SimpleNamespace(exit_code=0, stdout=json.dumps(payload), stderr="")

    ssh = SSH()

    async def ensure_ssh():
        monkeypatch.setattr(review, "_ssh", ssh)

    async def return_adapter(*_args, **_kwargs):
        return adapter, None

    monkeypatch.setattr(review, "_crucible_mcp", adapter)
    monkeypatch.setattr(review, "_ssh", None)
    monkeypatch.setattr(review, "_ensure_init", ensure_ssh)
    monkeypatch.setattr(review, "_review_adapter", return_adapter)

    result = json.loads(await review.get_run_summary("H1", "historical-1"))

    assert result["status"] == "ok"
    assert result["summary_status"] == "available"
    assert result["summary"]["runs"] == [{"throughput": 84}]


@pytest.mark.asyncio
@pytest.mark.parametrize("raises", [False, True])
async def test_summary_missing_mcp_secret_is_preserved_when_ssh_fails(
    review_mcp, monkeypatch, raises
):
    from agents.crucible_mcp import CrucibleMCPAdapter, CrucibleMCPSettings

    class MissingSecretProvider:
        async def get_secret(self, _name):
            return None

    adapter = CrucibleMCPAdapter(
        controller="controller.example",
        ticket_id="PERF-REVIEW",
        agent_id="review-agent",
        settings=CrucibleMCPSettings(),
        secrets_provider=MissingSecretProvider(),
    )

    class UnavailableSSH:
        async def run(self, _host, _command, *, timeout, mutating):
            if raises:
                raise OSError("SSH connection refused")
            return SimpleNamespace(exit_code=255, stdout="", stderr="SSH unavailable")

    ssh = UnavailableSSH()

    async def ensure_ssh():
        monkeypatch.setattr(review, "_ssh", ssh)

    async def return_adapter(*_args, **_kwargs):
        return adapter, None

    monkeypatch.setattr(review, "_crucible_mcp", adapter)
    monkeypatch.setattr(review, "_ssh", None)
    monkeypatch.setattr(review, "_ensure_init", ensure_ssh)
    monkeypatch.setattr(review, "_review_adapter", return_adapter)

    result = json.loads(await review.get_run_summary("H1", "historical-1"))

    assert result["status"] == "error"
    assert result["reason"] == "secret_missing"
    assert "bearer token is missing" in result["message"]
    assert result["ssh_fallback_error"] == (
        "The authorized SSH historical run lookup also failed."
    )


@pytest.mark.asyncio
async def test_summary_only_preserves_structured_mcp_application_error(
    review_mcp, monkeypatch
):
    adapter = StructuredErrorMCP()
    monkeypatch.setattr(review, "_crucible_mcp", adapter)

    result = json.loads(await review.get_run_summary("H1", "historical-1"))

    assert result["status"] == "error"
    assert result["reason"] == "result_unavailable"
    assert result["message"] == "local run summary is unavailable"


@pytest.mark.asyncio
async def test_artifacts_use_full_pages_and_bounded_reads(review_mcp):
    first_page = json.loads(
        await review.read_run_results("controller.example", "job-1", listing_offset=0)
    )
    assert first_page["status"] == "ok"
    assert [item["path"] for item in first_page["files"]] == ["results.json"]
    assert first_page["listing_offset"] == 0
    assert first_page["next_offset"] == 1
    assert not first_page["complete"]
    assert (
        "list_run_artifacts",
        {"mcp_job_id": "job-1", "limit": 1000, "offset": 0},
    ) in review_mcp.calls

    second_page = json.loads(
        await review.read_run_results("controller.example", "job-1", listing_offset=1)
    )
    assert second_page["status"] == "ok"
    assert [item["path"] for item in second_page["files"]] == ["raw/result.json"]
    assert second_page["listing_offset"] == 1
    assert second_page["next_offset"] is None
    assert second_page["complete"]
    assert (
        "list_run_artifacts",
        {"mcp_job_id": "job-1", "limit": 1000, "offset": 1},
    ) in review_mcp.calls

    historical_first = json.loads(
        await review.read_run_results(
            "controller.example", "historical-1", listing_offset=0
        )
    )
    historical_second = json.loads(
        await review.read_run_results(
            "controller.example", "historical-1", listing_offset=1
        )
    )
    assert historical_first["next_offset"] == 1
    assert historical_second["complete"]
    assert (
        "list_run_artifacts",
        {
            "run_path": "/var/lib/crucible/run/iperf--2026-12-03--historical-1",
            "limit": 1000,
            "offset": 1,
        },
    ) in review_mcp.calls

    payload = json.loads(
        await review.read_run_results(
            "controller.example",
            "historical-1",
            file_path="results.json",
            max_bytes=100,
            offset=13,
        )
    )
    assert payload["status"] == "ok"
    assert payload["content"] == "metric payload"
    assert (
        "get_run_artifact",
        {
            "run_path": "/var/lib/crucible/run/iperf--2026-12-03--historical-1",
            "artifact_path": "results.json",
            "offset": 13,
            "limit": 100,
        },
    ) in review_mcp.calls

    invalid_offset = json.loads(
        await review.read_run_results("controller.example", "job-1", listing_offset=-1)
    )
    assert invalid_offset["status"] == "error"
    assert invalid_offset["reason"] == "invalid_listing_offset"

    compressed = json.loads(
        await review.read_run_results(
            "controller.example", "job-1", file_path="results.json.xz"
        )
    )
    assert compressed["status"] == "unsupported"
    assert compressed["reason"] == "compressed_artifact_not_supported"


@pytest.mark.asyncio
@pytest.mark.parametrize("complete", [True, False])
async def test_artifact_cursors_stop_on_completion_or_stalled_page(
    review_mcp: ReviewMCP, monkeypatch: pytest.MonkeyPatch, complete: bool
) -> None:
    async def call(name: str, arguments: dict[str, Any]) -> str:
        return json.dumps(
            {
                "artifacts": [],
                "text": "last",
                "compression": "xz",
                "complete": complete,
                "next_offset": arguments["offset"] + (4 if complete else 0),
            }
        )

    monkeypatch.setattr(review_mcp, "call_tool", call)
    listing = json.loads(await review.read_run_results("H1", "job-1", listing_offset=2))
    page = json.loads(
        await review.read_run_results("H1", "job-1", "log.txt.xz", offset=16)
    )
    if complete:
        assert page["content"] == "last"
        assert page["truncated"] is False
        assert listing["next_offset"] is page["next_offset"] is None
    else:
        assert listing["reason"] == page["reason"] == "invalid_artifact_response"


@pytest.mark.asyncio
async def test_xz_artifact_uses_controller_cursor_for_decompressed_content(
    review_mcp, monkeypatch
):
    path = "run/tool-data/profiler/bpf/rx-dim-stdout.txt.xz"
    original = review_mcp.call_tool

    async def call(name, arguments):
        if name != "get_run_artifact":
            return await original(name, arguments)
        assert arguments == {
            "mcp_job_id": "job-1",
            "artifact_path": path,
            "offset": 100,
            "limit": 50_000,
        }
        return json.dumps(
            {
                "artifact_path": path,
                "compression": "xz",
                "stored_size": 96,
                "size": 60000,
                "offset": 100,
                "next_offset": 50100,
                "complete": False,
                "text": "[REDACTED]",
            }
        )

    monkeypatch.setattr(review_mcp, "call_tool", call)
    page = json.loads(
        await review.read_run_results("H1", "job-1", path, max_bytes=99999, offset=100)
    )
    assert page["status"] == "ok"
    assert page["content"] == "[REDACTED]"
    assert page["offset_unit"] == "decompressed_bytes"
    assert page["next_offset"] == 50100
    assert page["truncated"] is True
    assert page["file_size"] == 60000
    assert page["stored_size"] == 96
    assert page["compression"] == "xz"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code,reason,status",
    [
        ("artifact_not_text", "compressed_artifact_not_supported", "unsupported"),
        ("artifact_not_retrievable", "artifact_not_retrievable", "unsupported"),
        ("result_too_large", "result_too_large", "unsupported"),
        ("artifact_not_found", "artifact_not_found", "error"),
        ("invalid_artifact", "invalid_artifact", "error"),
    ],
)
async def test_xz_artifact_preserves_mcp_rejection(
    review_mcp, monkeypatch, code, reason, status
):
    original = review_mcp.call_tool

    async def call(name, arguments):
        if name == "get_run_artifact":
            raise MCPToolCallError(
                json.dumps({"code": code, "message": "Rejected by controller"}),
                "request_rejected",
            )
        return await original(name, arguments)

    monkeypatch.setattr(review_mcp, "call_tool", call)
    result = json.loads(
        await review.read_run_results("H1", "historical-1", "run/tool-data/a.txt.xz")
    )
    assert result["status"] == status
    assert result["reason"] == reason
    assert result["mcp_error"]["code"] == code
    assert result["retry_classification"] == "request_rejected"
    assert "content" not in result


@pytest.mark.asyncio
async def test_structured_metric_tools_map_period_queries(review_mcp):
    periods = json.loads(await review.list_cdm_periods("controller.example", "run-1"))
    assert periods["periods"] == [{"primary_period_id": "p1"}]

    metric = json.loads(
        await review.get_cdm_metric(
            "controller.example",
            "run-1",
            source="cpu",
            metric_type="throughput",
            period="p1",
            aggregation="avg",
            breakout=["host"],
            filter="role=client",
        )
    )
    assert metric["values"]["all"] == [{"value": 4}, {"value": 6}]
    assert (
        "get_indexed_metric",
        {
            "run": "run-1",
            "source": "cpu",
            "type": "throughput",
            "resolution": 1,
            "period": "p1",
            "aggregation": "avg",
            "breakout": ["host"],
            "filter": "role=client",
        },
    ) in review_mcp.calls


class StructuredErrorMCP(ReviewMCP):
    """Return the structured errors observed from Crucible MCP tools."""

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        if name == "get_local_run_summary":
            raise MCPToolCallError(
                json.dumps(
                    {
                        "category": "user",
                        "code": "result_unavailable",
                        "message": "local run summary is unavailable",
                    }
                ),
                "intentional_agent_retry",
            )
        if name == "get_indexed_metric" and arguments.get("type") == "tx-packets":
            raise MCPToolCallError(
                json.dumps(
                    {
                        "category": "framework",
                        "code": "result_query_failed",
                        "message": (
                            "the metric-type [tx-packets] was not found; "
                            "available types: packets-sec"
                        ),
                    }
                ),
                "intentional_agent_retry",
            )
        return await super().call_tool(name, arguments)


@pytest.mark.asyncio
async def test_structured_mcp_errors_and_metric_contract_recovery(
    review_mcp, monkeypatch
):
    adapter = StructuredErrorMCP()
    monkeypatch.setattr(review, "_crucible_mcp", adapter)

    summary = json.loads(
        await review.get_run_summary("controller.example", "historical-1")
    )
    assert summary["status"] == "error"
    assert summary["reason"] == "result_unavailable"
    assert summary["message"] == "local run summary is unavailable"
    assert summary["mcp_error"] == {
        "category": "user",
        "code": "result_unavailable",
        "message": "local run summary is unavailable",
    }
    assert summary["retry_classification"] == "intentional_agent_retry"

    invalid_metric = json.loads(
        await review.get_cdm_metric(
            "controller.example",
            "run-1",
            source="ethtool",
            metric_type="tx-packets",
            period="p1",
        )
    )
    assert invalid_metric["status"] == "error"
    assert invalid_metric["reason"] == "result_query_failed"
    assert "packets-sec" in invalid_metric["message"]
    assert invalid_metric["mcp_error"]["category"] == "framework"
    assert invalid_metric["retry_classification"] == "intentional_agent_retry"

    period_error = json.loads(
        await review.get_run_metric_by_period(
            "controller.example",
            "run-1",
            source="ethtool",
            type="tx-packets",
        )
    )
    assert period_error["status"] == "error"
    assert period_error["reason"] == "metric_query_failed"
    first_period = period_error["period_results"][0]
    assert first_period["reason"] == "result_query_failed"
    assert "packets-sec" in first_period["error"]
    assert first_period["mcp_error"]["code"] == "result_query_failed"

    corrected = json.loads(
        await review.get_run_metric_by_period(
            "controller.example",
            "run-1",
            source="ethtool",
            type="packets-sec",
        )
    )
    assert corrected["status"] == "ok"
    assert corrected["aggregate"]["all"]["mean"] == 5.0


class DirectSummaryErrorMCP(ReviewMCP):
    async def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        if name == "get_run_summary" and arguments.get("mcp_job_id") == "direct-error":
            raise MCPToolCallError(
                json.dumps(
                    {
                        "category": "framework",
                        "code": "result_unavailable",
                        "message": "direct run summary is not found",
                    }
                ),
                "intentional_agent_retry",
            )
        return await super().call_tool(name, arguments)


@pytest.mark.asyncio
async def test_direct_summary_structured_error_is_preserved(review_mcp, monkeypatch):
    monkeypatch.setattr(review, "_crucible_mcp", DirectSummaryErrorMCP())
    parsed = json.loads(
        await review.get_run_summary("controller.example", "direct-error")
    )
    assert parsed["status"] == "error"
    assert parsed["reason"] == "result_unavailable"
    assert parsed["message"] == "direct run summary is not found"
    assert parsed["mcp_error"]["category"] == "framework"
    assert parsed["retry_classification"] == "intentional_agent_retry"


class LocalRunTransportErrorMCP(ReviewMCP):
    async def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        if name == "list_local_runs":
            raise MCPToolCallError(
                "connection reset after request send", "ambiguous_after_send"
            )
        return await super().call_tool(name, arguments)


@pytest.mark.asyncio
async def test_historical_lookup_transport_error_is_structured(review_mcp, monkeypatch):
    adapter = LocalRunTransportErrorMCP()
    monkeypatch.setattr(review, "_crucible_mcp", adapter)

    summary = json.loads(
        await review.get_run_summary("controller.example", "historical-1")
    )
    assert summary["status"] == "error"
    assert summary["reason"] == "mcp_transport_error"
    assert summary["message"] == "connection reset after request send"
    assert summary["retry_classification"] == "ambiguous_after_send"

    artifact = json.loads(
        await review.read_run_results("controller.example", "historical-1")
    )
    assert artifact["status"] == "error"
    assert artifact["reason"] == "mcp_transport_error"
    assert artifact["retry_classification"] == "ambiguous_after_send"


class LocalRunInvalidResponseMCP(ReviewMCP):
    async def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        if name == "list_local_runs":
            return "not-json"
        return await super().call_tool(name, arguments)


@pytest.mark.asyncio
async def test_historical_lookup_invalid_response_is_structured(
    review_mcp, monkeypatch
):
    monkeypatch.setattr(review, "_crucible_mcp", LocalRunInvalidResponseMCP())
    parsed = json.loads(
        await review.get_run_summary("controller.example", "historical-1")
    )
    assert parsed["status"] == "error"
    assert parsed["reason"] == "invalid_mcp_response"
    assert parsed["message"] == "Crucible MCP returned an invalid response."
    assert parsed["exception_type"] == "ValueError"


class ArtifactErrorMCP(ReviewMCP):
    async def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        if name == "get_run_artifact":
            raise MCPToolCallError(
                json.dumps(
                    {
                        "category": "user",
                        "code": "artifact_not_retrievable",
                        "message": "artifact is outside the retrievable set",
                    }
                ),
                "intentional_agent_retry",
            )
        return await super().call_tool(name, arguments)


@pytest.mark.asyncio
async def test_artifact_structured_error_is_preserved(review_mcp, monkeypatch):
    monkeypatch.setattr(review, "_crucible_mcp", ArtifactErrorMCP())
    parsed = json.loads(
        await review.read_run_results(
            "controller.example", "historical-1", file_path="results.json"
        )
    )
    assert parsed["status"] == "unsupported"
    assert parsed["reason"] == "artifact_not_retrievable"
    assert parsed["message"] == "artifact is outside the retrievable set"
    assert parsed["mcp_error"]["category"] == "user"
    assert parsed["retry_classification"] == "intentional_agent_retry"


class BreakoutErrorMCP(ReviewMCP):
    async def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        if name == "get_indexed_metric" and arguments.get("breakout") == ["direction"]:
            raise MCPToolCallError(
                json.dumps(
                    {
                        "category": "user",
                        "code": "result_query_failed",
                        "message": (
                            "the breakout [direction] was not found; "
                            "available breakouts: hostname,irq"
                        ),
                    }
                ),
                "intentional_agent_retry",
            )
        return await super().call_tool(name, arguments)


class RawConnectionErrorMCP(ReviewMCP):
    async def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        if name == "get_indexed_metric":
            raise RuntimeError("raw connection details must not be exposed")
        return await super().call_tool(name, arguments)


@pytest.mark.asyncio
async def test_unclassified_connection_error_uses_safe_transport_error(
    review_mcp, monkeypatch
):
    monkeypatch.setattr(review, "_crucible_mcp", RawConnectionErrorMCP())
    parsed = json.loads(
        await review.get_cdm_metric(
            "controller.example",
            "run-1",
            source="ethtool",
            metric_type="packets-sec",
            period="p1",
        )
    )
    assert parsed["status"] == "error"
    assert parsed["reason"] == "mcp_transport_error"
    assert parsed["message"] == "The structured CDM metric query failed."
    assert parsed["exception_type"] == "RuntimeError"
    assert parsed["retry_classification"] is None
    assert "raw connection details" not in parsed["message"]


class AfterSendMetricTransportErrorMCP(ReviewMCP):
    async def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        if name == "get_indexed_metric":
            raise MCPToolCallError(
                "connection reset after request send", "ambiguous_after_send"
            )
        return await super().call_tool(name, arguments)


@pytest.mark.asyncio
async def test_after_send_metric_transport_error_is_classified_as_transport(
    review_mcp, monkeypatch
):
    monkeypatch.setattr(review, "_crucible_mcp", AfterSendMetricTransportErrorMCP())
    parsed = json.loads(
        await review.get_cdm_metric(
            "controller.example",
            "run-1",
            source="ethtool",
            metric_type="packets-sec",
            period="p1",
        )
    )
    assert parsed["status"] == "error"
    assert parsed["reason"] == "mcp_transport_error"
    assert parsed["message"] == "connection reset after request send"
    assert parsed["exception_type"] == "MCPToolCallError"
    assert parsed["retry_classification"] == "ambiguous_after_send"


class InvalidResponseMCP(ReviewMCP):
    async def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        if name == "get_indexed_metric":
            return "not-json"
        return await super().call_tool(name, arguments)


@pytest.mark.asyncio
async def test_invalid_metric_response_is_classified_separately(
    review_mcp, monkeypatch
):
    monkeypatch.setattr(review, "_crucible_mcp", InvalidResponseMCP())
    parsed = json.loads(
        await review.get_cdm_metric(
            "controller.example",
            "run-1",
            source="ethtool",
            metric_type="packets-sec",
            period="p1",
        )
    )
    assert parsed["status"] == "error"
    assert parsed["reason"] == "invalid_mcp_response"
    assert parsed["message"] == "Crucible MCP returned an invalid response."
    assert parsed["exception_type"] == "ValueError"


class ArtifactTransportErrorMCP(ReviewMCP):
    async def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        if name == "get_run_artifact":
            raise RuntimeError("raw socket details must not be exposed")
        return await super().call_tool(name, arguments)


@pytest.mark.asyncio
async def test_artifact_transport_error_is_safe_and_distinct(review_mcp, monkeypatch):
    monkeypatch.setattr(review, "_crucible_mcp", ArtifactTransportErrorMCP())
    parsed = json.loads(
        await review.read_run_results(
            "controller.example", "historical-1", file_path="results.json"
        )
    )
    assert parsed["status"] == "error"
    assert parsed["reason"] == "mcp_transport_error"
    assert parsed["message"] == (
        "The artifact is not retrievable through the bounded MCP artifact contract."
    )
    assert parsed["exception_type"] == "RuntimeError"
    assert "raw socket details" not in parsed["message"]


class AfterSendArtifactTransportErrorMCP(ReviewMCP):
    async def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        if name == "get_run_artifact":
            raise MCPToolCallError(
                "connection reset after request send", "ambiguous_after_send"
            )
        return await super().call_tool(name, arguments)


@pytest.mark.asyncio
async def test_after_send_artifact_transport_error_is_not_unsupported(
    review_mcp, monkeypatch
):
    monkeypatch.setattr(review, "_crucible_mcp", AfterSendArtifactTransportErrorMCP())
    parsed = json.loads(
        await review.read_run_results(
            "controller.example", "historical-1", file_path="results.json"
        )
    )
    assert parsed["status"] == "error"
    assert parsed["reason"] == "mcp_transport_error"
    assert parsed["message"] == "connection reset after request send"
    assert parsed["exception_type"] == "MCPToolCallError"
    assert parsed["retry_classification"] == "ambiguous_after_send"


@pytest.mark.asyncio
async def test_breakout_contract_error_supports_recovery(review_mcp, monkeypatch):
    adapter = BreakoutErrorMCP()
    monkeypatch.setattr(review, "_crucible_mcp", adapter)

    invalid = json.loads(
        await review.get_cdm_metric(
            "controller.example",
            "run-1",
            source="procstat",
            metric_type="interrupts-sec",
            period="p1",
            breakout=["direction"],
        )
    )
    assert invalid["status"] == "error"
    assert invalid["reason"] == "result_query_failed"
    assert "hostname,irq" in invalid["message"]
    assert invalid["mcp_error"]["category"] == "user"
    assert invalid["retry_classification"] == "intentional_agent_retry"

    corrected = json.loads(
        await review.get_cdm_metric(
            "controller.example",
            "run-1",
            source="procstat",
            metric_type="interrupts-sec",
            period="p1",
            breakout=["hostname", "irq"],
        )
    )
    assert corrected["values"]["all"] == [{"value": 4}, {"value": 6}]
    assert (
        "get_indexed_metric",
        {
            "run": "run-1",
            "source": "procstat",
            "type": "interrupts-sec",
            "resolution": 1,
            "period": "p1",
            "breakout": ["hostname", "irq"],
        },
    ) in adapter.calls


@pytest.mark.asyncio
async def test_plain_pre_send_mcp_error_remains_transport_error(
    review_mcp, monkeypatch
):
    class PreSendErrorMCP(ReviewMCP):
        async def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
            if name == "get_indexed_metric":
                raise MCPToolCallError(
                    "connection reset before request send", "transport_before_send"
                )
            return await super().call_tool(name, arguments)

    monkeypatch.setattr(review, "_crucible_mcp", PreSendErrorMCP())
    parsed = json.loads(
        await review.get_cdm_metric(
            "controller.example",
            "run-1",
            source="ethtool",
            metric_type="packets-sec",
            period="p1",
        )
    )
    assert parsed["status"] == "error"
    assert parsed["reason"] == "mcp_transport_error"
    assert parsed["message"] == "connection reset before request send"
    assert parsed["exception_type"] == "MCPToolCallError"
    assert parsed["retry_classification"] == "transport_before_send"


@pytest.mark.asyncio
async def test_comparison_discovers_periods_before_metric_queries(review_mcp):
    comparison = json.loads(
        await review.compare_results(
            "controller.example",
            ["run-1", "run-2"],
            "cpu::throughput",
            aggregation="avg",
            breakout=["host"],
            filter="role=client",
        )
    )
    assert comparison["status"] == "ok"
    assert comparison["periods"] == {"run-1": "p1", "run-2": "p1"}
    assert comparison["discovered_periods"] == {"run-1": ["p1"], "run-2": ["p1"]}
    assert comparison["results"]["run-1"]["period"] == "p1"
    assert comparison["results"]["run-1"]["aggregates"]["all"]["value"] == 5
    period_calls = [
        call for call in review_mcp.calls if call[0] == "list_indexed_periods"
    ]
    metric_calls = [
        call for call in review_mcp.calls if call[0] == "get_indexed_metric"
    ]
    assert len(period_calls) == 2
    assert len(metric_calls) == 2


@pytest.mark.asyncio
async def test_comparison_uses_per_run_period_mappings(review_mcp):
    comparison = json.loads(
        await review.compare_results(
            "controller.example",
            ["run-3", "run-4"],
            "cpu::throughput",
            periods={"run-3": "p1", "run-4": "p2"},
        )
    )
    assert comparison["status"] == "ok"
    assert comparison["periods"] == {"run-3": "p1", "run-4": "p2"}
    assert comparison["discovered_periods"] == {
        "run-3": ["p1", "p2"],
        "run-4": ["p2"],
    }
    metric_periods = {
        arguments["run"]: arguments["period"]
        for name, arguments in review_mcp.calls
        if name == "get_indexed_metric"
    }
    assert metric_periods == {"run-3": "p1", "run-4": "p2"}


@pytest.mark.asyncio
async def test_comparison_validates_per_run_period_mappings(review_mcp):
    invalid = json.loads(
        await review.compare_results(
            "controller.example",
            ["run-1", "run-2"],
            "cpu::throughput",
            periods={"run-1": "missing-period"},
        )
    )
    assert invalid["status"] == "invalid_period"
    assert invalid["run_id"] == "run-1"
    assert invalid["requested_period"] == "missing-period"
    assert invalid["discovered_periods"] == ["p1"]
    assert not any(call[0] == "get_indexed_metric" for call in review_mcp.calls)


@pytest.mark.asyncio
async def test_comparison_rejects_unknown_period_mapping_runs(review_mcp):
    result = json.loads(
        await review.compare_results(
            "controller.example",
            ["run-1", "run-2"],
            "cpu::throughput",
            periods={"unknown-run": "p1"},
        )
    )
    assert result["status"] == "invalid_period_mapping"
    assert result["unknown_run_ids"] == ["unknown-run"]
    assert not review_mcp.calls


@pytest.mark.asyncio
async def test_comparison_reports_ambiguous_periods_without_query(review_mcp):
    result = json.loads(
        await review.compare_results(
            "controller.example", ["run-1", "run-3"], "cpu::throughput"
        )
    )
    assert result["status"] == "ambiguous_period"
    assert result["periods"]["run-3"] == ["p1", "p2"]
    assert not any(call[0] == "get_indexed_metric" for call in review_mcp.calls)


@pytest.mark.asyncio
async def test_review_tools_reject_controller_and_contract_mismatches(
    review_mcp, monkeypatch
):
    monkeypatch.setattr(review, "_cdm_initialized", True)
    monkeypatch.setattr(review, "_crucible_mcp", None)
    monkeypatch.setattr(
        review.CrucibleMCPAdapter, "from_config", lambda **_kwargs: None
    )
    mismatch = json.loads(await review.get_run_summary("other.example", "job-1"))
    assert mismatch["reason"] == "controller_mismatch"

    unsupported = json.loads(
        await review.get_run_summary("controller.example", "job-1")
    )
    assert unsupported["reason"] == "historical_lookup_unavailable"


def _install_legacy_review_ticket(monkeypatch, *, run_id="historical-1"):
    ticket = {
        "id": "PERF-LEGACY-REVIEW",
        "custom_fields": {
            "assigned_hardware_ips": {"controller": "controller.example"},
            "run_id": run_id,
            "benchmark_validation": {
                "validation_id": "legacy-validation-1",
                "harness": "crucible",
                "controller": "controller.example",
            },
        },
    }
    monkeypatch.setattr(review, "_ticket", ticket)

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return ticket

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, _url):
            return Response()

    monkeypatch.setattr(review, "AuditedAsyncHTTPClient", lambda **_kwargs: Client())


@pytest.mark.asyncio
async def test_legacy_inflight_review_uses_only_validated_ticket_run(
    review_mcp, monkeypatch
):
    monkeypatch.setattr(review, "_cdm_initialized", True)
    _install_legacy_review_ticket(monkeypatch)

    summary = json.loads(
        await review.get_run_summary("controller.example", "historical-1")
    )
    assert summary["summary_status"] == "available"
    assert summary["identifier_type"] == "historical_run"
    assert summary["run_id"] == "historical-1"
    assert any(call[0] == "get_run_summary" for call in review_mcp.calls)


@pytest.mark.asyncio
async def test_legacy_review_rejects_unrecorded_run_and_controller(
    review_mcp, monkeypatch
):
    monkeypatch.setattr(review, "_cdm_initialized", True)
    _install_legacy_review_ticket(monkeypatch)

    unknown_run = json.loads(
        await review.get_run_summary("controller.example", "agent-invented-run")
    )
    assert unknown_run["reason"] == "controller_mismatch"
    wrong_controller = json.loads(
        await review.get_run_summary("other.example", "historical-1")
    )
    assert wrong_controller["reason"] == "controller_mismatch"
    assert review_mcp.calls == []
