"""End-to-end ticket scope for historical reads, using an in-memory MCP peer."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agents import crucible_tools as ct
from agents.analyze import server as analyze
from agents.analyze.agent import AnalyzeAgent
from agents.mcp_client import MCPToolCallError
from agents.review import server as review
from agents.review.agent import ReviewAgent
from agents.tool_ownership import owner_harness_from_tool
from providers.skills.local_context import LocalContextSource

CLEAN = "332eb9b7-92a7-4511-bf95-e307cae86405"
PROFILED = "0dd5b9cc-e20a-4b7d-952b-d52eda790f29"
RUN_PATH = f"/var/lib/crucible/run/test--2026-12-03--{CLEAN}"


def failure(code):
    return MCPToolCallError(
        json.dumps({"code": code, "message": "controller rejected query"}),
        "request_rejected",
    )


class Controller:
    def __init__(self):
        self.created = []
        self.calls = []
        self.inventory = True
        self.periods = {
            CLEAN: ["hunt", "measurement"],
            PROFILED: ["profiled-measurement"],
        }
        self.failures = {}
        self.ticket = {
            "id": "PERF-ANALYZE",
            "summary": "Compare historical runs",
            "description": f"Clean run {CLEAN}. Profiled run {PROFILED}.",
            "custom_fields": {
                "harness": "crucible",
                "host_bindings": {
                    "H1": {"host": "ctl.example", "roles": ["controller"]}
                },
            },
        }

    async def snapshot(self):
        return self.ticket

    def connect(self, **kwargs):
        self.created.append(kwargs)
        return self

    async def list_tools(self):
        options = (
            {"include_metric_types": {"type": "boolean"}} if self.inventory else {}
        )
        return [
            {"name": "get_indexed_result", "inputSchema": {"properties": options}},
            {"name": "list_local_runs"},
            {"name": "start_run"},
        ]

    async def call_tool(self, name, args):
        self.calls.append((name, args))
        if code := self.failures.get(args.get("period")) or self.failures.get(name):
            raise failure(code)
        if name == "get_run_summary":
            return json.dumps({"summary": {"status": "completed"}})
        if name == "get_indexed_result":
            result = {"run_id": args["run"], "metric_sources": ["mpstat"]}
            if args.get("include_metric_types"):
                result["metric_inventory"] = [
                    {"source": "mpstat", "types": ["Busy-CPU"]}
                ]
            return json.dumps(result)
        if name == "list_indexed_periods":
            return json.dumps(
                {
                    "periods": [
                        {"primary_period_id": p} for p in self.periods[args["run"]]
                    ]
                }
            )
        if name == "get_indexed_metric":
            return json.dumps({"values": {"": [{"value": 25, "duration": 1000}]}})
        if name == "list_local_runs":
            return json.dumps(
                {"runs": [{"run_id": CLEAN, "path": RUN_PATH}], "complete": True}
            )
        if name == "list_run_artifacts":
            if "mcp_job_id" in args:
                raise failure("unknown_mcp_job")
            return json.dumps(
                {
                    "artifacts": [
                        {
                            "artifact_path": "results.json",
                            "size": 12,
                            "retrievable": True,
                        }
                    ],
                    "complete": True,
                }
            )
        if name == "get_run_artifact":
            return json.dumps(
                {"text": "[REDACTED]", "offset": args["offset"], "complete": True}
            )
        pytest.fail(f"Unexpected tool {name}")


@pytest.fixture
def peer(monkeypatch):
    peer = Controller()
    monkeypatch.setattr(ct, "_ADAPTERS", {})
    monkeypatch.setattr(ct, "_fetch_ticket_snapshot", peer.snapshot)
    monkeypatch.setattr(ct.CrucibleMCPAdapter, "from_config", peer.connect)
    return peer


async def test_named_indexed_summary_and_comparison_without_provisioning(peer):
    result = json.loads(
        await analyze.get_run_summary(CLEAN, controller="H1", include_metric_types=True)
    )
    assert result["metric_inventory"][0]["types"] == ["Busy-CPU"]
    periods = json.loads(await analyze.list_cdm_periods(CLEAN))
    assert periods["periods"][1]["primary_period_id"] == "measurement"
    metric = json.loads(
        await analyze.get_cdm_metric(
            CLEAN,
            "mpstat",
            "Busy-CPU",
            period="measurement",
            breakout=["hostname=server"],
        )
    )
    assert metric["values"][""][0]["value"] == 25
    assert peer.calls[-1][1]["breakout"] == ["hostname=server"]
    ambiguous = json.loads(
        await analyze.compare_results([CLEAN, PROFILED], "mpstat::Busy-CPU")
    )
    assert ambiguous["status"] == "ambiguous_period"
    mapping = {CLEAN: "measurement", PROFILED: "profiled-measurement"}
    comparison = json.loads(
        await analyze.compare_results(
            [CLEAN, PROFILED], "mpstat::Busy-CPU", periods=mapping
        )
    )
    assert comparison["periods"] == mapping
    assert [args["period"] for _, args in peer.calls[-2:]] == list(mapping.values())
    assert peer.created == [
        {
            "agent_id": "analyze-agent",
            "controller": "ctl.example",
            "ticket_id": "PERF-ANALYZE",
        }
    ]


async def test_older_controllers_keep_the_plain_summary_contract(peer):
    peer.inventory = False
    result = json.loads(await analyze.get_run_summary(CLEAN, include_metric_types=True))
    assert result["metric_sources"] == ["mpstat"]
    assert result["inventory_status"] == "types_unavailable"
    assert peer.calls == [("get_indexed_result", {"run": CLEAN})]


async def test_scope_checked_before_dispatch_for_all_requested_runs(peer):
    peer.ticket["custom_fields"]["analysis_result"] = {"evidence": "unlisted-1"}
    for run in (
        "Compare",
        "historical",
        "unlisted-1",
        CLEAN[:12],
        "../run",
        CLEAN + "-extra",
        "x" * 8192,
    ):
        result = json.loads(await analyze.get_run_summary(run))
        assert result["reason"] in {"run_not_authorized", "invalid_run_id"}
    assert (
        json.loads(
            await analyze.compare_results([CLEAN, "other-run"], "mpstat::Busy-CPU")
        )["reason"]
        == "run_not_authorized"
    )
    assert (
        json.loads(await analyze.get_run_summary(CLEAN, "other.example"))["reason"]
        == "controller_mismatch"
    )
    peer.ticket["custom_fields"]["host_bindings"]["H2"] = {
        "host": "second.example",
        "role": "controller",
    }
    assert (
        json.loads(await analyze.get_run_summary(CLEAN))["reason"]
        == "controller_unresolved"
    )
    peer.ticket["custom_fields"]["harness"] = "boot-time"
    assert (
        json.loads(await analyze.get_run_summary(CLEAN))["reason"]
        == "unsupported_harness"
    )
    assert peer.created == []


@pytest.mark.parametrize(
    ("name", "args", "code"),
    [
        ("list_local_runs", {}, "tool_not_allowed"),
        ("get_run_artifact", {"run_path": RUN_PATH}, "invalid_arguments"),
        (
            "get_indexed_metric",
            {"run": CLEAN, "source": "x", "type": "y"},
            "period_required",
        ),
        ("get_indexed_result", {"run": "outside"}, "run_not_authorized"),
        ("get_indexed_result", {"run": None}, "invalid_run_id"),
        ("start_run", {}, "tool_not_allowed"),
    ],
)
async def test_raw_forwarding_cannot_expand_scope(peer, name, args, code):
    peer.ticket["custom_fields"]["analysis_result"] = {"conclusive": True}
    for server in (analyze, review):
        assert json.loads(await server.call_crucible_tool(name, args))["error"] == code
    assert peer.created == []
    assert [
        tool["name"] for tool in json.loads(await analyze.list_crucible_tools())
    ] == ["get_indexed_result"]


async def test_historical_artifact_listing_and_bounded_read(peer):
    listed = json.loads(await analyze.read_run_results(CLEAN))
    assert listed["files"] == [
        {"path": "results.json", "size_bytes": 12, "retrievable": True}
    ]
    page = json.loads(
        await analyze.read_run_results(
            CLEAN, "results.json", max_bytes=999999, offset=3
        )
    )
    assert "[REDACTED]" in page.values()
    assert peer.calls[-1] == (
        "get_run_artifact",
        {
            "run_path": RUN_PATH,
            "artifact_path": "results.json",
            "offset": 3,
            "limit": 50000,
        },
    )


async def test_controller_change_prevents_stale_artifact_read(peer, monkeypatch):
    async def snapshot():
        if peer.calls:
            peer.ticket["custom_fields"]["host_bindings"]["H1"]["host"] = (
                "moved.example"
            )
        return peer.ticket

    class Replacement:
        pass

    monkeypatch.setattr(ct, "_fetch_ticket_snapshot", snapshot)
    monkeypatch.setattr(
        ct.CrucibleMCPAdapter,
        "from_config",
        lambda **kw: peer if kw["controller"] == "ctl.example" else Replacement(),
    )
    result = json.loads(await analyze.read_run_results(CLEAN, "results.json"))
    assert result["reason"] == "controller_mismatch"
    assert all(name != "get_run_artifact" for name, _ in peer.calls)


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("get_indexed_result", "not_found"),
        ("get_indexed_result", "result_query_failed"),
        ("get_indexed_metric", "metric_unsupported"),
        ("get_indexed_metric", "metric_query_failed"),
        ("get_run_artifact", "artifact_not_retrievable"),
    ],
)
async def test_preserves_distinct_upstream_errors(peer, name, code):
    peer.failures[name] = code
    if name == "get_indexed_result":
        result = await analyze.get_run_summary(CLEAN)
    elif name == "get_indexed_metric":
        result = await analyze.get_cdm_metric(
            CLEAN, "mpstat", "unknown", period="measurement"
        )
    else:
        result = await analyze.read_run_results(CLEAN, "results.json")
    payload = json.loads(result)
    assert payload["reason"] == payload["mcp_error"]["code"] == code
    assert payload["retry_classification"] == "request_rejected"
    if code in {"metric_query_failed", "result_query_failed", "metric_unsupported"}:
        assert payload["recovery"]


@pytest.mark.parametrize("partial", [True, False])
async def test_oversized_period_query_exposes_cause_without_hidden_retry(peer, partial):
    peer.failures["measurement"] = "result_too_large"
    if not partial:
        peer.failures["hunt"] = "result_too_large"
    payload = json.loads(
        await analyze.get_run_metric_by_period(
            CLEAN, "mpstat", "Busy-CPU", resolution=30
        )
    )
    assert payload["partial"] is partial
    assert payload["failure_reasons"] == ["result_too_large"]
    assert "breakout" in payload["recovery"]
    assert "measurement" in payload["failed_periods"]
    assert [
        args["resolution"] for name, args in peer.calls if name == "get_indexed_metric"
    ] == [30, 30]


async def test_untrusted_period_count_and_resolution_are_bounded(peer):
    payload = json.loads(
        await analyze.get_cdm_metric(
            CLEAN, "mpstat", "Busy-CPU", period="p", resolution=100001
        )
    )
    assert payload["reason"] == "invalid_arguments"
    peer.periods[CLEAN] = [str(i) for i in range(129)]
    payload = json.loads(
        await analyze.get_run_metric_by_period(CLEAN, "mpstat", "Busy-CPU")
    )
    assert payload["reason"] == "period_limit_exceeded"
    assert peer.calls == [("list_indexed_periods", {"run": CLEAN})]


async def test_review_can_verify_cited_run_but_evidence_cannot_authorize_new_runs(
    peer, review_ticket
):
    citation = f"{CLEAN} measurement mpstat::Busy-CPU 25%, results.json"
    peer.ticket["custom_fields"]["analysis_result"] = json.loads(
        await analyze.submit_analysis_result(
            True, "Measured", citation + " " + "x" * 4000 + " outside-id"
        )
    )
    agent = ReviewAgent.__new__(ReviewAgent)
    agent._skill_provider = None
    agent._repo_cache = None
    content = agent._build_messages(peer.ticket)[0]["content"]
    assert citation in content and "outside-id" not in content

    agent.tools = [
        SimpleNamespace(name=name)
        for name in (
            "get_skill_context",
            "get_run_summary",
            "get_cdm_metric",
            "read_run_results",
            "read_harness_doc",
        )
    ]
    agent._apply_review_tool_scoping(peer.ticket)
    assert {t.name for t in agent.tools} == {
        "get_skill_context",
        "get_run_summary",
        "get_cdm_metric",
        "read_run_results",
    }
    assert 'get_skill_context(subject="harness/crucible"' in agent._system_prompt(
        peer.ticket
    )
    assert (
        json.loads(await review.get_run_summary("H1", "outside-id"))["reason"]
        == "run_not_authorized"
    )
    assert (
        json.loads(
            await review.get_run_summary("H1", CLEAN, include_metric_types=True)
        )["run_id"]
        == CLEAN
    )
    assert peer.created[0]["agent_id"] == "review-agent"


async def test_curated_tools_are_owned_by_crucible():
    tools = {tool.name: tool for tool in await analyze.mcp.list_tools()}
    for name in (
        "get_run_summary",
        "list_cdm_periods",
        "get_cdm_metric",
        "get_run_metric_by_period",
        "read_run_results",
        "compare_results",
    ):
        assert owner_harness_from_tool(tools[name]) == "crucible"


@pytest.fixture
def review_ticket(peer, monkeypatch):
    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return peer.ticket

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def get(self, url):
            return Response()

    monkeypatch.setattr(review, "_ticket", peer.ticket)
    monkeypatch.setattr(review, "_cdm_initialized", True)
    monkeypatch.setattr(review, "AuditedAsyncHTTPClient", lambda **kw: Client())


async def test_default_review_summary_still_loads_recorded_job(peer, review_ticket):
    peer.ticket["custom_fields"].update(
        analysis_result={"conclusive": True}, crucible_mcp_job_id="job-123"
    )
    result = json.loads(await review.get_run_summary("H1", "job-123"))
    assert result["identifier_type"] == "mcp_job"
    assert peer.calls == [("get_run_summary", {"mcp_job_id": "job-123"})]


@pytest.mark.parametrize("status", ["closed", "archived", "rejected"])
async def test_terminal_tickets_block_raw_and_curated_reads(
    peer, review_ticket, status
):
    peer.ticket["status"] = status
    for server in (analyze, review):
        assert (
            json.loads(await server.list_crucible_tools())["error"]
            == "ticket_not_active"
        )
        assert (
            json.loads(
                await server.call_crucible_tool("get_indexed_result", {"run": CLEAN})
            )["error"]
            == "ticket_not_active"
        )
        result = json.loads(await server.get_run_summary(controller="H1", run_id=CLEAN))
        assert result["reason"] in {"ticket_not_active", "ticket_inactive"}
    assert peer.created == []


async def test_prefetch_never_queries_a_numeric_uuid_prefix(peer):
    agent = AnalyzeAgent.__new__(AnalyzeAgent)
    agent.tools = [SimpleNamespace(name="get_run_info")]
    agent._mcp = peer
    peer.ticket["description"] = "Run 12345678-abcd-1234-1234-123456789012"
    assert await agent._prefetch_cited_runs(peer.ticket) == {}
    agent.tools = []
    peer.ticket["description"] = "Run 12345678"
    assert await agent._prefetch_cited_runs(peer.ticket) == {}
    assert peer.calls == []


def test_cdm_query_guide_available_to_analysis_and_review():
    root = Path(__file__).resolve().parents[1]
    snapshot = LocalContextSource(
        root / "skills/context-manifest.json", root=root
    ).capture_snapshot()
    for phase in ("analyze", "review"):
        docs = snapshot.list_documents(
            harness="crucible", phase=phase, agent=f"{phase}-agent", subject_area="cdm"
        )
        assert "skills/crucible/cdm-query-guide.md" in {
            doc["source_path"] for doc in docs
        }
