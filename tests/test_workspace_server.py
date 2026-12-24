from __future__ import annotations

import inspect
import json

import pytest

import paths
from agents.workspace import server as ws_server
from agents.workspace.tools import WORKSPACE_TOOLS
from providers.workspace.manager import WorkspaceManager


@pytest.fixture
def ws_env(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "TICKET_DIR", tmp_path / "tickets")
    manager = WorkspaceManager(ticket_id="PERF-TEST-MCP")
    # Reset global manager in ws_server
    monkeypatch.setattr(ws_server, "_manager", manager)
    return manager


def test_chart_tool_schema_matches_mcp_signature():
    tool = next(
        item for item in WORKSPACE_TOOLS if item.name == "generate_chart_from_workspace"
    )

    assert set(tool.input_schema["properties"]) == set(
        inspect.signature(ws_server.generate_chart_from_workspace).parameters
    )


async def test_mcp_jq_file_from_workspace(ws_env):
    data = {
        "summary": {"pass": True, "score": 98.6},
        "samples": [10, 20, 30, 40],
    }
    ws_env.save_file("run_summary.json", json.dumps(data))

    raw_resp = await ws_server.jq_file_from_workspace(
        file_ref="workspace://run_summary.json", filter=".summary.score"
    )
    resp = json.loads(raw_resp)
    assert resp["status"] == "ok"
    assert resp["result"] == 98.6


async def test_mcp_grep_file_from_workspace(ws_env):
    ws_env.save_file("dmesg.txt", "eth0: link up\neth0: NIC reset\neth1: link up\n")

    raw_resp = await ws_server.grep_file_from_workspace(
        file_ref="workspace://dmesg.txt", pattern="NIC reset"
    )
    resp = json.loads(raw_resp)
    assert resp["status"] == "ok"
    assert resp["total_matches"] == 1
    assert "NIC reset" in resp["lines"][0]["content"]


async def test_mcp_grep_compact_json_returns_individual_matches(ws_env):
    """Compact (single-line) JSON should be pretty-printed before grepping
    so that matches return individual fields, not the entire file blob."""
    data = {f"key_{i}": f"value_{i}" for i in range(200)}
    data["target_field"] = "needle_in_haystack"
    compact_json = json.dumps(data)  # single line, no newlines
    assert "\n" not in compact_json
    assert len(compact_json) > 1000  # large enough to trigger pretty-print

    ws_env.save_file("compact.json", compact_json)

    raw_resp = await ws_server.grep_file_from_workspace(
        file_ref="workspace://compact.json", pattern="needle_in_haystack"
    )
    resp = json.loads(raw_resp)
    assert resp["status"] == "ok"
    assert resp["total_matches"] >= 1
    # The matched line should be short (individual JSON field), not the whole file
    matched_line = resp["lines"][0]["content"]
    assert "needle_in_haystack" in matched_line
    assert len(matched_line) < 200  # individual field line, not the whole blob


async def test_mcp_grep_compact_json_multiple_matches(ws_env):
    """Multiple fields matching a pattern in compact JSON should return
    separate match entries."""
    data = {f"padding_{i}": f"filler_{i}" for i in range(100)}
    data["error_1"] = "connection timeout error"
    data["error_2"] = "disk read error"
    data["error_3"] = "memory allocation error"
    compact = json.dumps(data)
    assert len(compact) > 1000  # must exceed _GREP_LINE_LIMIT
    ws_env.save_file("errors.json", compact)

    raw_resp = await ws_server.grep_file_from_workspace(
        file_ref="workspace://errors.json", pattern="error"
    )
    resp = json.loads(raw_resp)
    assert resp["status"] == "ok"
    # Should find multiple separate matches, not just 1 giant line
    assert resp["total_matches"] >= 3


async def test_mcp_grep_compact_json_duplicate_keys_preserves_earlier_match(ws_env):
    """Duplicate JSON keys must not hide earlier values during reformatting."""
    compact = json.dumps(
        {
            "duplicate": "earlier-needle",
            "padding": "x" * 1200,
        }
    )
    # Add a later duplicate after the matching value in the compact source.
    compact = compact[:-1] + ', "duplicate": "later-value"}'
    assert len(compact) > WorkspaceManager._GREP_LINE_LIMIT
    ws_env.save_file("duplicate-keys.json", compact)

    raw_resp = await ws_server.grep_file_from_workspace(
        file_ref="workspace://duplicate-keys.json", pattern="earlier-needle"
    )
    resp = json.loads(raw_resp)

    assert resp["status"] == "ok"
    assert resp["total_matches"] == 1
    assert "earlier-needle" in resp["lines"][0]["content"]


def test_workspace_grep_skips_reformat_for_oversized_compact_json(ws_env, monkeypatch):
    """Files over the parse cap still use ordinary bounded grep behavior."""
    import providers.workspace.manager as manager_module

    parse_limit = WorkspaceManager._COMPACT_JSON_PARSE_MAX_CHARS
    padding = "x" * (parse_limit + 1)
    compact = json.dumps({"needle": "oversized-match", "padding": padding})
    assert len(compact) > parse_limit
    ws_env.save_file("oversized.json", compact)
    original_loads = json.loads

    def reject_oversized_parse(value, *args, **kwargs):
        if len(value) > parse_limit:
            raise AssertionError("oversized compact JSON should not be parsed")
        return original_loads(value, *args, **kwargs)

    monkeypatch.setattr(manager_module.json, "loads", reject_oversized_parse)

    result = ws_env.grep_file("workspace://oversized.json", "oversized-match")

    assert result["status"] == "ok"
    assert result["total_matches"] == 1
    assert "oversized-match" in result["lines"][0]["content"]
    assert result["lines"][0]["truncated"] is True


async def test_mcp_grep_deep_compact_json_keeps_match_visible(ws_env):
    """Deep JSON indentation must not hide a matched value behind truncation."""
    # Stay within Python 3.12/3.13 parser depth while making indent=2 exceed
    # the 1,000-character grep line limit.
    compact = "[" * 510 + '"deep-marker"' + "]" * 510
    ws_env.save_file("deep.json", compact)

    raw_resp = await ws_server.grep_file_from_workspace(
        file_ref="workspace://deep.json", pattern="deep-marker"
    )
    resp = json.loads(raw_resp)

    assert resp["status"] == "ok"
    assert resp["total_matches"] == 1
    assert "deep-marker" in resp["lines"][0]["content"]
    assert not resp["lines"][0].get("truncated", False)


async def test_mcp_grep_normal_multiline_file_unaffected(ws_env):
    """Normal multi-line text files should not be affected by the
    compact JSON pretty-print logic."""
    content = "line 1: hello\nline 2: world\nline 3: hello again\n"
    ws_env.save_file("normal.txt", content)

    raw_resp = await ws_server.grep_file_from_workspace(
        file_ref="workspace://normal.txt", pattern="hello"
    )
    resp = json.loads(raw_resp)
    assert resp["status"] == "ok"
    assert resp["total_matches"] == 2
    assert resp["lines"][0]["content"] == "line 1: hello"
    assert resp["lines"][1]["content"] == "line 3: hello again"


async def test_mcp_read_file_from_workspace(ws_env):
    ws_env.save_file("test.txt", "Line 1\nLine 2\nLine 3\nLine 4\n")

    raw_resp = await ws_server.read_file_from_workspace(
        file_ref="workspace://test.txt", offset_bytes=7, max_bytes=8
    )
    resp = json.loads(raw_resp)
    assert resp["status"] == "ok"
    assert resp["content"] == "Line 2\nL"
    assert resp["next_offset_bytes"] == 15


@pytest.mark.parametrize(
    ("arguments", "field"),
    [
        ({"start_line": 0, "max_lines": 0}, "max_lines"),
        ({"start_line": 0}, "start_line"),
        ({"max_lines": 0}, "max_lines"),
        ({"start_line": -1}, "start_line"),
        ({"max_lines": -1}, "max_lines"),
    ],
)
async def test_registered_read_file_rejects_invalid_line_arguments(
    ws_env: WorkspaceManager, arguments: dict[str, int], field: str
) -> None:
    ref, _ = ws_env.save_file("test.txt", "one\ntwo")
    tool = await ws_server.mcp.get_tool("read_file_from_workspace")
    result = await tool.run({"file_ref": ref, **arguments})
    payload = json.loads(result.content[0].text)
    assert payload["status"] == "error"
    assert f"{field} must be >= 1" in payload["error"]


@pytest.mark.parametrize(
    "tool_name",
    ["grep_file_from_workspace", "read_file_from_workspace"],
)
async def test_registered_tools_reject_boolean_line_arguments(
    ws_env: WorkspaceManager, tool_name: str
) -> None:
    """Pydantic's lax mode coerces true/false to the integers 1/0, so the MCP
    boundary must validate strictly: a boolean line argument has to be a tool
    error, not a silently narrowed read (#1541)."""
    ref, _ = ws_env.save_file("test.txt", "one\ntwo\nthree")
    tool = await ws_server.mcp.get_tool(tool_name)
    base = {
        "grep_file_from_workspace": {"pattern": "t"},
        "read_file_from_workspace": {},
    }[tool_name]
    with pytest.raises(Exception):
        await tool.run({"file_ref": ref, "max_lines": True, **base})
    with pytest.raises(Exception):
        await tool.run({"file_ref": ref, "start_line": True, **base})


async def test_mcp_list_files_from_workspace(ws_env):
    ws_env.save_file("file1.json", "{}")
    ws_env.save_file("file2.txt", "abc")

    raw_resp = await ws_server.list_files_from_workspace()
    resp = json.loads(raw_resp)
    assert resp["status"] == "ok"
    assert resp["count"] == 2
    files = {f["filename"] for f in resp["files"]}
    assert files == {"file1.json", "file2.txt"}
    sizes = {f["filename"]: f["size_bytes"] for f in resp["files"]}
    assert sizes == {"file1.json": 2, "file2.txt": 3}


async def test_mcp_jq_file_from_workspace_paginates_and_bounds_size(ws_env):
    text = "x" * 20000
    ws_env.save_file("long.json", json.dumps({"content": text}))

    first = json.loads(
        await ws_server.jq_file_from_workspace(
            file_ref="workspace://long.json",
            filter=".content",
            max_bytes=16384,
        )
    )
    assert first["bytes_returned"] == 16384
    second = json.loads(
        await ws_server.jq_file_from_workspace(
            file_ref="workspace://long.json",
            filter=".content",
            max_bytes=16384,
            offset_bytes=first["next_offset_bytes"],
        )
    )
    assert first["result_slice"] + second["result_slice"] == text
    assert second["next_offset_bytes"] is None


async def test_mcp_context_document_pages_are_accessible_by_generic_reader(ws_env):
    snapshot = ws_env.save_source_snapshot(
        "github", {"commit": "abc"}, {"README.md": "context body"}, "fio"
    )
    ws_env.index_context_documents(
        [
            {
                "ref": "benchmark/fio/README.md",
                "namespace": "benchmark/fio",
                "source": "github",
                "authority": "effective",
                "workspace_ref": snapshot["files"]["README.md"],
            }
        ]
    )
    raw_resp = await ws_server.read_file_from_workspace(
        file_ref="benchmark/fio/README.md", offset_bytes=0, max_bytes=8
    )
    resp = json.loads(raw_resp)
    assert resp["content"] == "context "
    assert resp["next_offset_bytes"] == 8


async def test_workspace_tool_schemas_advertise_paging_parameters():
    definitions = {item.name: item for item in WORKSPACE_TOOLS}
    reader = "read_file_from_workspace"
    native = definitions[reader].input_schema["properties"]
    registered = await ws_server.mcp.get_tool(reader)
    for field in ("start_line", "max_lines"):
        assert native[field]["minimum"] == 1
        variants = registered.parameters["properties"][field]["anyOf"]
        assert {"type": "integer", "minimum": 1} in variants
    jq_properties = definitions["jq_file_from_workspace"].input_schema["properties"]
    assert {"max_bytes", "offset_bytes"} <= set(jq_properties)
    document_properties = definitions["read_document_from_workspace"].input_schema[
        "properties"
    ]
    assert {"max_bytes", "offset_bytes"} <= set(document_properties)


async def test_mcp_generate_chart_applies_jq_filter_to_source(ws_env):
    source = {
        "selected": {
            "usedBreakouts": ["engine-id"],
            "remainingBreakouts": [],
            "values": {
                "<1>": [
                    {"begin": 1000, "value": 10.0},
                    {"begin": 2000, "value": 11.0},
                ],
                "<2>": [
                    {"begin": 1000, "value": 20.0},
                    {"begin": 2000, "value": 21.0},
                ],
            },
        }
    }
    ws_env.save_file("metrics.json", json.dumps(source))

    raw_resp = await ws_server.generate_chart_from_workspace(
        file_ref="workspace://metrics.json",
        chart_type="line",
        harness="crucible",
        output_name="filtered",
        max_points=2,
        jq_filter=".selected",
    )

    resp = json.loads(raw_resp)
    assert resp["status"] == "ok"
    assert resp["chart_ref"] == "workspace://charts/filtered.json"
    assert resp["labels"] == 2
    assert resp["datasets"] == 2
    chart = ws_env.read_chart(resp["chart_ref"])
    assert chart["chart_data"]["datasets"][0]["values"] == [10.0, 11.0]


async def test_mcp_read_and_search_indexed_documents(ws_env):
    snapshot = ws_env.save_source_snapshot(
        "github",
        {"repository": "example/bench-perftest", "commit": "abc123"},
        {"README.md": "Perftest requires matching client and server IDs.\n"},
        benchmark="perftest",
    )
    workspace_ref = snapshot["files"]["README.md"]
    ws_env.save_effective_context(
        {
            "effective_source": "github",
            "workspace_refs": [workspace_ref],
        }
    )
    ws_env.index_context_documents(
        [
            {
                "ref": "benchmark/perftest/README.md",
                "uri": "crucible://benchmark/perftest/README.md",
                "namespace": "benchmark/perftest",
                "source": "github",
                "authority": "effective",
                "workspace_ref": workspace_ref,
                "provenance": {"commit": "abc123"},
            }
        ]
    )

    read_resp = json.loads(
        await ws_server.read_document_from_workspace("benchmark/perftest/README.md")
    )
    assert read_resp["status"] == "ok"
    assert "matching client and server IDs" in read_resp["content"]
    assert read_resp["provenance"]["commit"] == "abc123"

    search_resp = json.loads(
        await ws_server.search_documents_from_workspace(
            "matching.*IDs", namespace="benchmark/perftest"
        )
    )
    assert search_resp["status"] == "ok"
    assert search_resp["total_documents_matched"] == 1
    assert search_resp["results"][0]["ref"] == "benchmark/perftest/README.md"

    manifest_resp = json.loads(
        await ws_server.read_document_from_workspace(
            "workspace://context/effective-context.json"
        )
    )
    assert manifest_resp["status"] == "ok"
    assert manifest_resp["workspace_ref"] == (
        "workspace://context/effective-context.json"
    )


@pytest.mark.parametrize(
    ("ref", "subject"),
    [
        (
            "skill://configuration/legacy/harness/crucible/execution.json",
            "harness/crucible",
        ),
        (
            f"skill://organization/{'a' * 64}/resource/example/guide.md",
            "resource/example",
        ),
        ("skill://local/resource/aws/README.md", "resource/aws"),
        (
            f"skill://upstream/harness/example/docs/workflow?revision={'b' * 40}",
            "harness/example",
        ),
        ("skill://software/controller/harness/crucible/docs/workflow", None),
        ("skill://project/skills/common/README.md", None),
    ],
)
async def test_workspace_reader_redirects_gateway_refs(
    ws_env, ref: str, subject: str | None
) -> None:
    result = json.loads(await ws_server.read_document_from_workspace(ref))
    assert result["error"] == "gateway_read_required"
    assert result["ref"] == ref
    if subject:
        assert result["read_action"] == {
            "tool": "get_skill_context",
            "arguments": {"subject": subject, "operation": "read", "ref": ref},
        }
    else:
        assert "read_action" not in result
        assert "bootstrap_read_action" not in result
        assert result["message"] == (
            "Re-run get_skill_context(operation='bootstrap') with the ticket's subject "
            "and use the returned read_action for this ref."
        )


async def test_workspace_reader_preserves_alternate_visibility(ws_env) -> None:
    snapshot = ws_env.save_source_snapshot(
        "github", {"commit": "alternate-revision"}, {"README.md": "alternate"}
    )
    ref = snapshot["files"]["README.md"]
    ws_env.index_context_documents(
        [
            {
                "ref": "guide",
                "workspace_ref": ref,
                "source": "github",
                "authority": "alternate",
            }
        ]
    )
    assert (
        json.loads(await ws_server.read_document_from_workspace(ref))["error"]
        == "document_not_found"
    )
    allowed = json.loads(
        await ws_server.read_document_from_workspace(ref, include_alternates=True)
    )
    assert allowed["source"] == "github"
    assert allowed["content"] == "alternate"
