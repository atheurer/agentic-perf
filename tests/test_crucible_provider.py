from __future__ import annotations

import json
import os
from unittest.mock import AsyncMock

import pytest

from providers.skills.crucible import (
    CrucibleContextGateway as CrucibleSkillProvider,
)
from providers.skills.crucible import (
    CrucibleSourceResolver,
    select_crucible_context,
)
from providers.skills.local_context import LocalContextSource

CRUCIBLE_HOME = os.environ.get("CRUCIBLE_HOME", "/opt/crucible")
HAS_CRUCIBLE = os.path.isdir(os.path.join(CRUCIBLE_HOME, "subprojects", "benchmarks"))


@pytest.fixture
def provider() -> CrucibleSkillProvider:
    return CrucibleSkillProvider(CRUCIBLE_HOME)


@pytest.mark.skipif(not HAS_CRUCIBLE, reason="CRUCIBLE_HOME not available")
@pytest.mark.asyncio
async def test_harness_field_set(provider: CrucibleSkillProvider):
    benchmarks = await provider.list_benchmarks()
    assert len(benchmarks) > 0
    for b in benchmarks:
        assert b.harness == "crucible"


@pytest.mark.skipif(not HAS_CRUCIBLE, reason="CRUCIBLE_HOME not available")
@pytest.mark.asyncio
async def test_generate_runfile_with_endpoints(provider: CrucibleSkillProvider):
    result = await provider.generate_runfile(
        "fio",
        {
            "endpoints": [{"host": "10.0.0.1", "roles": ["client"]}],
            "userenv": "alma8",
            "osruntime": "podman",
        },
    )
    template = result.template
    assert "harness" not in template
    assert "endpoints" in template
    ep = template["endpoints"][0]
    assert ep["type"] == "remotehosts"
    assert ep["settings"]["userenv"] == "alma8"
    assert ep["remotes"][0]["config"]["host"] == "10.0.0.1"
    assert ep["remotes"][0]["config"]["settings"]["osruntime"] == "podman"


@pytest.mark.skipif(not HAS_CRUCIBLE, reason="CRUCIBLE_HOME not available")
@pytest.mark.asyncio
async def test_generate_runfile_with_tags(provider: CrucibleSkillProvider):
    result = await provider.generate_runfile(
        "fio",
        {
            "endpoints": [{"host": "10.0.0.1", "roles": ["client"]}],
            "tags": {"environment": "test", "ticket": "PERF-100"},
        },
    )
    assert result.template["tags"] == {"environment": "test", "ticket": "PERF-100"}


@pytest.mark.asyncio
async def test_generate_runfile_no_endpoints():
    # Isolate run-file generation from examples in the developer's Crucible
    # checkout, which may carry ticket-specific tags of its own.
    provider = CrucibleSkillProvider("/nonexistent")
    result = await provider.generate_runfile("fio", {})
    assert "endpoints" not in result.template
    assert result.template["tags"] == {}


@pytest.mark.asyncio
async def test_generate_runfile_defaults_tags_to_object():
    provider = CrucibleSkillProvider("/nonexistent")

    result = await provider.generate_runfile("uperf", {})

    assert result.template["tags"] == {}


@pytest.mark.asyncio
async def test_validate_runfile_requires_object_tags_without_controller_schema():
    provider = CrucibleSkillProvider("/nonexistent")

    missing = await provider.validate_runfile({"benchmarks": []})
    malformed = await provider.validate_runfile({"benchmarks": [], "tags": ["network"]})

    assert missing == {
        "valid": False,
        "errors": ["missing required top-level key: tags"],
    }
    assert malformed == {
        "valid": False,
        "errors": ["top-level tags must be an object"],
    }


@pytest.mark.asyncio
async def test_get_runfile_schema_requires_tags_without_mutating_source(monkeypatch):
    provider = CrucibleSkillProvider("/nonexistent")
    source_schema = {
        "type": "object",
        "properties": {"benchmarks": {"type": "array"}},
        "required": ["benchmarks"],
    }
    monkeypatch.setattr(provider, "_load_schema", lambda: source_schema)

    schema = await provider.get_runfile_schema()

    assert schema["properties"]["tags"] == {"type": "object", "default": {}}
    assert schema["required"] == ["benchmarks", "tags"]
    assert "tags" not in source_schema["properties"]
    assert source_schema["required"] == ["benchmarks"]


@pytest.mark.asyncio
async def test_validate_runfile_uses_required_tags_schema_copy(monkeypatch):
    provider = CrucibleSkillProvider("/nonexistent")
    source_schema = {
        "type": "object",
        "properties": {"benchmarks": {"type": "array"}},
        "required": ["benchmarks"],
        "additionalProperties": False,
    }
    monkeypatch.setattr(provider, "_load_schema", lambda: source_schema)

    validation = await provider.validate_runfile({"benchmarks": [], "tags": {}})

    assert validation["valid"] is True
    assert source_schema["required"] == ["benchmarks"]
    assert "tags" not in source_schema["properties"]


@pytest.mark.skipif(not HAS_CRUCIBLE, reason="CRUCIBLE_HOME not available")
@pytest.mark.asyncio
async def test_get_runfile_schema(provider: CrucibleSkillProvider):
    schema = await provider.get_runfile_schema()
    assert schema is not None
    assert "properties" in schema
    assert "benchmarks" in schema["properties"]


@pytest.mark.skipif(not HAS_CRUCIBLE, reason="CRUCIBLE_HOME not available")
@pytest.mark.asyncio
async def test_get_benchmark_params(provider: CrucibleSkillProvider):
    params = await provider.get_benchmark_params("uperf")
    if params is not None:
        assert isinstance(params, dict)


@pytest.mark.skipif(not HAS_CRUCIBLE, reason="CRUCIBLE_HOME not available")
@pytest.mark.asyncio
async def test_get_example_runfile(provider: CrucibleSkillProvider):
    example = await provider.get_example_runfile("fio")
    if example is not None:
        assert "benchmarks" in example


@pytest.mark.asyncio
async def test_get_runfile_schema_missing():
    provider = CrucibleSkillProvider("/nonexistent")
    schema = await provider.get_runfile_schema()
    assert schema is None


@pytest.mark.asyncio
async def test_get_benchmark_params_nonexistent():
    provider = CrucibleSkillProvider("/nonexistent")
    params = await provider.get_benchmark_params("fio")
    assert params is None


@pytest.mark.asyncio
async def test_get_tool_params_nonexistent():
    provider = CrucibleSkillProvider("/nonexistent")
    params = await provider.get_tool_params("sysstat")
    assert params is None


@pytest.mark.asyncio
async def test_get_tool_metadata_nonexistent():
    provider = CrucibleSkillProvider("/nonexistent")
    meta = await provider.get_tool_metadata("sysstat")
    assert meta is None


@pytest.mark.asyncio
async def test_list_tools_nonexistent():
    provider = CrucibleSkillProvider("/nonexistent")
    tools = await provider.list_tools()
    assert tools == []


@pytest.mark.asyncio
async def test_tool_params_and_metadata_discovery(tmp_path):
    tools_dir = tmp_path / "subprojects" / "tools" / "sysstat"
    tools_dir.mkdir(parents=True)
    multiplex_json = tools_dir / "multiplex.json"
    multiplex_json.write_text('{"presets": {"defaults": {"interval": "3"}}}')
    metadata_json = tools_dir / "tool-metadata.json"
    metadata_json.write_text('{"description": "sysstat profiler"}')

    provider = CrucibleSkillProvider(tmp_path)
    tools = await provider.list_tools()
    assert "sysstat" in tools

    params = await provider.get_tool_params("sysstat")
    assert params == {"presets": {"defaults": {"interval": "3"}}}

    meta = await provider.get_tool_metadata("sysstat")
    assert meta == {"description": "sysstat profiler"}


@pytest.mark.asyncio
async def test_source_catalog_discovers_benchmark_repositories(tmp_path):
    """The core Crucible repo is an index; benchmark metadata lives elsewhere."""
    source = tmp_path / "crucible"
    (source / "config").mkdir(parents=True)
    (source / "config" / "repos.json").write_text(
        json.dumps(
            {
                "official": [
                    {
                        "name": "perftest",
                        "type": "benchmark",
                        "repository": "https://example.test/bench-perftest",
                        "checkout": {"mode": "follow", "target": "main"},
                    }
                ],
                "unofficial": [],
            }
        )
    )
    bench = tmp_path / "bench-perftest"
    bench.mkdir()
    (bench / "multiplex.json").write_text(
        '{"presets": {"short": [{"arg": "duration", "vals": ["5"]}]}}'
    )
    (bench / "rickshaw.json").write_text(
        '{"benchmark": "perftest", "client": {}, "server": {}}'
    )

    provider = CrucibleSkillProvider(
        tmp_path / "missing-controller", source_repo=source
    )
    benchmarks = await provider.list_benchmarks()
    perftest = next(b for b in benchmarks if b.name == "perftest")
    assert perftest.roles == ["client", "server"]
    assert perftest.min_hosts == 2
    assert perftest.supported_params["presets"]["short"]
    assert perftest.source["repository"] == "https://example.test/bench-perftest"
    assert perftest.source["ref"] == "main"


@pytest.mark.asyncio
async def test_source_catalog_exact_match_and_no_generic_rdma_fallback(tmp_path):
    source = tmp_path / "crucible"
    (source / "config").mkdir(parents=True)
    (source / "config" / "repos.json").write_text(
        '{"official": [{"name": "perftest", "type": "benchmark", '
        '"repository": "https://example.test/bench-perftest", '
        '"checkout": {"mode": "follow", "target": "main"}}], '
        '"unofficial": []}'
    )
    provider = CrucibleSkillProvider(
        tmp_path / "missing-controller", source_repo=source
    )

    assert (
        await provider.resolve_benchmark(
            {"description": "run perftest for RDMA throughput"}
        )
        == "perftest"
    )

    without_source = CrucibleSkillProvider(tmp_path / "missing-controller")
    assert (
        await without_source.resolve_benchmark(
            {"description": "run ib_write_bw for RDMA throughput"}
        )
        is None
    )


@pytest.mark.asyncio
async def test_benchmark_context_retrieves_allowlisted_root_files(tmp_path):
    source = tmp_path / "crucible"
    (source / "config").mkdir(parents=True)
    (source / "config" / "repos.json").write_text(
        json.dumps(
            {
                "official": [
                    {
                        "name": "perftest",
                        "type": "benchmark",
                        "repository": "https://example.test/bench-perftest",
                        "checkout": {"mode": "follow", "target": "main"},
                    }
                ]
            }
        )
    )
    benchmark_repo = tmp_path / "fetched-perftest"
    benchmark_repo.mkdir()
    (benchmark_repo / "AGENTS.md").write_text("Use role=all for ifname.\n")
    (benchmark_repo / "multiplex.json").write_text('{"presets": {}}')
    (benchmark_repo / "outside.txt").write_text("must not be read")

    class Cache:
        def get_path(self, name):
            if name == "crucible-benchmark-perftest":
                return benchmark_repo
            return None

        def ensure_repo(self, name, url):
            assert name == "crucible-benchmark-perftest"
            assert url == "https://example.test/bench-perftest"
            return benchmark_repo

    provider = CrucibleSkillProvider(
        tmp_path / "missing-controller", source_repo=source, repo_cache=Cache()
    )
    result = await provider.get_benchmark_context("perftest")

    assert result["found"] is True
    assert result["effective_source"] == "github"
    assert result["repository"] == "https://example.test/bench-perftest"
    assert result["ref"] == "main"
    assert result["files"] == ["AGENTS.md", "multiplex.json"]
    assert result["context"]["AGENTS.md"].startswith("Use role=all")
    assert "outside.txt" not in result["context"]
    assert "README.md" in result["missing_files"]


@pytest.mark.asyncio
async def test_benchmark_context_reports_catalog_and_checkout_failures(tmp_path):
    source = tmp_path / "crucible"
    (source / "config").mkdir(parents=True)
    (source / "config" / "repos.json").write_text(
        '{"official": [{"name": "fio", "type": "benchmark", '
        '"repository": "https://example.test/bench-fio"}]}'
    )

    class Cache:
        def get_path(self, name):
            return None

        def ensure_repo(self, name, url):
            return tmp_path / "not-created"

    provider = CrucibleSkillProvider(
        tmp_path / "missing-controller", source_repo=source, repo_cache=Cache()
    )
    missing = await provider.get_benchmark_context("fio")
    unknown = await provider.get_benchmark_context("not-in-catalog")

    assert missing["found"] is False
    assert missing["reason"] == "benchmark_repository_unavailable"
    assert unknown == {
        "found": False,
        "benchmark": "not-in-catalog",
        "effective_source": None,
        "reason": "benchmark_not_in_catalog",
    }


@pytest.mark.asyncio
async def test_benchmark_context_mcp_tool_delegates_to_crucible_provider(
    tmp_path, monkeypatch
):
    source = tmp_path / "crucible"
    (source / "config").mkdir(parents=True)
    (source / "config" / "repos.json").write_text(
        '{"official": [{"name": "fio", "type": "benchmark", '
        '"repository": "https://example.test/bench-fio"}]}'
    )

    class Cache:
        def get_path(self, name):
            if name == "crucible-benchmark-fio":
                repo = tmp_path / "bench-fio"
                repo.mkdir()
                (repo / "README.md").write_text("fio guidance")
                return repo
            return None

        def ensure_repo(self, name, url):
            repo = tmp_path / "bench-fio"
            repo.mkdir()
            (repo / "README.md").write_text("fio guidance")
            return repo

    provider = CrucibleSkillProvider(
        tmp_path / "missing-controller", source_repo=source, repo_cache=Cache()
    )
    import agents.benchmark.server as server
    import paths

    monkeypatch.setattr(server, "_crucible_context", provider)
    monkeypatch.setattr(server, "_initialized", True)
    monkeypatch.setattr(paths, "TICKET_DIR", tmp_path / "tickets")
    monkeypatch.setenv("TICKET_ID", "PERF-CONTEXT")
    result = json.loads(await server.get_crucible_benchmark_context("fio"))

    assert result["found"] is True
    assert result["context"]["README.md"] == "fio guidance"
    assert result["context_manifest"]["document_count"] >= 1
    assert all("source" not in item for item in result["context_manifest"]["documents"])
    assert (
        tmp_path
        / "tickets"
        / "PERF-CONTEXT"
        / "workspace"
        / "context"
        / "sources"
        / "github"
        / "benchmarks"
        / "fio"
        / "README.md"
    ).read_text() == "fio guidance"


@pytest.mark.asyncio
async def test_benchmark_context_uses_github_before_controller_assignment(
    tmp_path, monkeypatch
):
    source = tmp_path / "crucible"
    (source / "config").mkdir(parents=True)
    (source / "config" / "repos.json").write_text(
        '{"official": [{"name": "fio", "type": "benchmark", '
        '"repository": "https://example.test/bench-fio"}]}'
    )

    class Cache:
        def get_path(self, name):
            if name == "crucible-benchmark-fio":
                repo = tmp_path / "bench-fio"
                repo.mkdir(exist_ok=True)
                (repo / "README.md").write_text("github guidance")
                return repo
            return None

        def ensure_repo(self, name, url):
            repo = tmp_path / "bench-fio"
            repo.mkdir()
            (repo / "README.md").write_text("github guidance")
            return repo

    provider = CrucibleSkillProvider(
        tmp_path / "missing-controller", source_repo=source, repo_cache=Cache()
    )
    import agents.benchmark.server as server
    import paths
    from providers.workspace.manager import WorkspaceManager

    monkeypatch.setattr(paths, "TICKET_DIR", tmp_path / "tickets")
    monkeypatch.setenv("TICKET_ID", "PERF-CONTROLLER")
    manager = WorkspaceManager(ticket_id="PERF-CONTROLLER")
    manager.save_source_snapshot(
        "controller",
        {"commit": "controller-pin"},
        {"README.md": "controller guidance"},
        benchmark="fio",
    )
    monkeypatch.setattr(server, "_crucible_context", provider)
    monkeypatch.setattr(server, "_initialized", True)
    monkeypatch.setattr(
        server,
        "_ticket",
        {
            "custom_fields": {
                "crucible_update_policy": "no_update",
                "crucible_controller_context": {
                    "identified": True,
                    "reachable": True,
                    "crucible_installed": True,
                },
            }
        },
    )

    result = json.loads(await server.get_crucible_benchmark_context("fio"))

    assert result["context"]["README.md"] == "github guidance"
    manifest = json.loads(
        (manager.workspace_dir / "context/effective-context.json").read_text()
    )
    assert "effective_source" not in manifest
    assert "sources" not in manifest
    assert "workspace_refs" not in manifest


@pytest.mark.asyncio
async def test_crucible_context_gateway_discovers_namespaces_and_reads_safe_paths(
    tmp_path,
):
    source = tmp_path / "crucible"
    (source / "config").mkdir(parents=True)
    (source / "docs").mkdir()
    (source / "docs" / "renamed-run-guide.md").write_text("run guidance")
    (source / "config" / "repos.json").write_text(
        '{"official": [{"name": "fio", "type": "benchmark", '
        '"repository": "https://example.test/bench-fio"}]}'
    )

    class Cache:
        def get_path(self, name):
            if name == "crucible-benchmark-fio":
                repo = tmp_path / "bench-fio"
                (repo / "docs").mkdir(parents=True, exist_ok=True)
                (repo / "docs" / "new-semantics.md").write_text("benchmark semantics")
                return repo
            return None

        def ensure_repo(self, name, url):
            repo = tmp_path / "bench-fio"
            (repo / "docs").mkdir(parents=True, exist_ok=True)
            (repo / "docs" / "new-semantics.md").write_text("benchmark semantics")
            return repo

    provider = CrucibleSkillProvider(
        tmp_path / "missing-controller",
        source_repo=source,
        repo_cache=Cache(),
        source_provenance={"commit": "core-pin", "ref": "main"},
    )
    listing = await provider.get_crucible_context(
        "fio", operation="list", subject_area="all"
    )
    refs = {item["path"] for item in listing["documents"]}
    assert "core/docs/renamed-run-guide.md" in refs
    assert "benchmark/fio/docs/new-semantics.md" in refs
    assert all(item["path"] == item["ref"] for item in listing["documents"])
    assert all("provenance" in item for item in listing["documents"])
    multi = await provider.get_crucible_context(
        "fio", operation="list", subject_area=["run-file", "benchmark"]
    )
    assert "benchmark/fio/docs/new-semantics.md" in {
        item["path"] for item in multi["documents"]
    }
    comma_compatible = await provider.get_crucible_context(
        "fio", operation="list", subject_area="run-file,benchmark"
    )
    assert comma_compatible["documents"] == multi["documents"]

    document = await provider.get_crucible_context(
        "fio",
        operation="read",
        namespace="benchmark/fio",
        path=next(
            item["path"]
            for item in listing["documents"]
            if item["path"].endswith("new-semantics.md")
        ),
    )
    assert document["document"]["content"] == "benchmark semantics"
    unsafe = await provider.get_crucible_context(
        "fio", operation="read", namespace="core", path="../secret.txt"
    )
    assert unsafe["found"] is False


@pytest.mark.asyncio
async def test_manifest_local_context_is_filtered_and_provenance_is_returned(tmp_path):
    source = tmp_path / "crucible"
    (source / "config").mkdir(parents=True)
    (source / "config" / "repos.json").write_text("{}")
    (tmp_path / "skills" / "crucible").mkdir(parents=True)
    (tmp_path / "skills" / "crucible" / "uperf-run-file.md").write_text(
        "uperf local guidance"
    )
    (tmp_path / "skills" / "crucible" / "perftest.md").write_text(
        "perftest local guidance"
    )
    manifest = tmp_path / "skills" / "context-manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "entries": [
                    {
                        "id": "uperf-overlay",
                        "path": "skills/crucible/uperf-run-file.md",
                        "harness": "crucible",
                        "benchmark": "uperf",
                        "phase": "benchmark",
                        "agent": "benchmark-agent",
                        "subjects": ["run-file"],
                        "provenance": {"reason": "test overlay"},
                    },
                    {
                        "id": "perftest-overlay",
                        "path": "skills/crucible/perftest.md",
                        "harness": "crucible",
                        "benchmark": "perftest",
                        "phase": "benchmark",
                        "agent": "benchmark-agent",
                        "subjects": ["run-file"],
                    },
                ],
            }
        )
    )
    provider = CrucibleSkillProvider(
        tmp_path / "controller",
        source_repo=source,
        local_context_source=LocalContextSource(manifest, root=tmp_path),
    )

    uperf = await provider.get_crucible_context(
        "uperf",
        operation="list",
        namespace="benchmark/uperf",
        subject_area="run-file",
        phase="benchmark",
        agent="benchmark-agent",
    )
    local = [item for item in uperf["documents"] if item["source"] == "local"]
    assert [item["path"] for item in local] == [
        "local/skills/crucible/uperf-run-file.md"
    ]
    assert local[0]["provenance"]["entry_id"] == "uperf-overlay"
    assert local[0]["provenance"]["reason"] == "test overlay"

    read = await provider.get_crucible_context(
        "uperf",
        operation="read",
        namespace="benchmark/uperf",
        path="local/skills/crucible/uperf-run-file.md",
        phase="benchmark",
        agent="benchmark-agent",
    )
    assert read["document"]["content"] == "uperf local guidance"

    perftest = await provider.get_crucible_context(
        "perftest",
        operation="list",
        namespace="benchmark/perftest",
        subject_area="run-file",
        phase="benchmark",
        agent="benchmark-agent",
    )
    assert "local/skills/crucible/uperf-run-file.md" not in {
        item["path"] for item in perftest["documents"]
    }
    assert "local/skills/crucible/perftest.md" in {
        item["path"] for item in perftest["documents"]
    }

    wrong_phase = await provider.get_crucible_context(
        "uperf",
        operation="list",
        namespace="benchmark/uperf",
        phase="review",
        agent="benchmark-agent",
    )
    assert "local/skills/crucible/uperf-run-file.md" not in {
        item["path"] for item in wrong_phase["documents"]
    }

    wrong_agent = await provider.get_crucible_context(
        "uperf",
        operation="list",
        namespace="benchmark/uperf",
        phase="benchmark",
        agent="review-agent",
    )
    assert "local/skills/crucible/uperf-run-file.md" not in {
        item["path"] for item in wrong_agent["documents"]
    }

    wrong_subject = await provider.get_crucible_context(
        "uperf",
        operation="list",
        namespace="benchmark/uperf",
        subject_area="results",
        phase="benchmark",
        agent="benchmark-agent",
    )
    wrong_subject_doc = next(
        item
        for item in wrong_subject["documents"]
        if item["path"] == "local/skills/crucible/uperf-run-file.md"
    )
    assert wrong_subject_doc["subject_match"] is False


@pytest.mark.asyncio
async def test_local_context_gateway_persists_supplemental_source(
    tmp_path, monkeypatch
):
    source = tmp_path / "crucible"
    (source / "config").mkdir(parents=True)
    (source / "config" / "repos.json").write_text("{}")
    (tmp_path / "skills" / "crucible").mkdir(parents=True)
    (tmp_path / "skills" / "crucible" / "uperf-run-file.md").write_text(
        "uperf local guidance"
    )
    manifest = tmp_path / "skills" / "context-manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "id": "uperf-overlay",
                        "path": "skills/crucible/uperf-run-file.md",
                        "harness": "crucible",
                        "benchmark": "uperf",
                        "phase": "benchmark",
                        "agent": "benchmark-agent",
                    }
                ]
            }
        )
    )
    provider = CrucibleSkillProvider(
        source,
        source_repo=source,
        local_context_source=LocalContextSource(manifest, root=tmp_path),
    )
    import paths
    from agents.server_utils import crucible_context_gateway

    monkeypatch.setattr(paths, "TICKET_DIR", tmp_path / "tickets")
    result = json.loads(
        await crucible_context_gateway(
            provider,
            ticket_id="PERF-LOCAL-GATEWAY",
            agent_name="benchmark-agent",
            phase="benchmark",
            benchmark="uperf",
            operation="read",
            namespace="benchmark/uperf",
            path="local/skills/crucible/uperf-run-file.md",
        )
    )
    assert "source" not in result["document"]
    assert "context_manifest" in result
    saved = (
        tmp_path
        / "tickets"
        / "PERF-LOCAL-GATEWAY"
        / "workspace"
        / "context"
        / "sources"
        / "local"
        / "benchmarks"
        / "uperf"
        / "skills"
        / "crucible"
        / "uperf-run-file.md"
    )
    assert saved.read_text() == "uperf local guidance"


@pytest.mark.asyncio
async def test_benchmark_metadata_is_available_via_context_without_legacy_tools(
    tmp_path, monkeypatch
):
    source = tmp_path / "crucible"
    (source / "config").mkdir(parents=True)
    (source / "config" / "repos.json").write_text(
        '{"official": [{"name": "fio", "type": "benchmark", '
        '"repository": "https://example.test/bench-fio"}]}'
    )

    class Cache:
        def get_path(self, name):
            if name == "crucible-benchmark-fio":
                repo = tmp_path / "bench-fio"
                repo.mkdir(exist_ok=True)
                (repo / "multiplex.json").write_text('{"presets": {"default": {}}}')
                (repo / "rickshaw.json").write_text(
                    '{"benchmark": "fio", "client": {}}'
                )
                return repo
            return None

        def ensure_repo(self, name, url):
            repo = tmp_path / "bench-fio"
            repo.mkdir(exist_ok=True)
            (repo / "multiplex.json").write_text('{"presets": {"default": {}}}')
            (repo / "rickshaw.json").write_text('{"benchmark": "fio", "client": {}}')
            return repo

    async def unavailable(*args, **kwargs):
        raise AssertionError("legacy benchmark discovery tool was called")

    monkeypatch.setattr(CrucibleSkillProvider, "get_benchmark_params", unavailable)
    monkeypatch.setattr(CrucibleSkillProvider, "get_example_runfile", unavailable)
    provider = CrucibleSkillProvider(
        tmp_path / "missing-controller", source_repo=source, repo_cache=Cache()
    )

    listing = await provider.get_crucible_context(
        "fio", operation="list", namespace="benchmark/fio", subject_area="benchmark"
    )
    paths = {item["path"] for item in listing["documents"]}
    assert "benchmark/fio/multiplex.json" in paths
    assert "benchmark/fio/rickshaw.json" in paths

    for metadata_path, expected in (
        ("benchmark/fio/multiplex.json", '"default"'),
        ("benchmark/fio/rickshaw.json", '"client"'),
    ):
        document = await provider.get_crucible_context(
            "fio",
            operation="read",
            namespace="benchmark/fio",
            path=metadata_path,
            subject_area="benchmark",
        )
        assert expected in document["document"]["content"]


@pytest.mark.asyncio
async def test_benchmark_inventory_never_hides_owned_readme_by_subject(tmp_path):
    source = tmp_path / "crucible"
    (source / "config").mkdir(parents=True)
    (source / "config" / "repos.json").write_text(
        '{"official": [{"name": "perftest", "type": "benchmark", '
        '"repository": "https://example.test/bench-perftest"}]}'
    )

    class Cache:
        def get_path(self, name):
            if name == "crucible-benchmark-perftest":
                repo = tmp_path / "bench-perftest"
                (repo / "docs").mkdir(parents=True, exist_ok=True)
                (repo / "README.md").write_text(
                    "client and server use the same benchmark instance ID"
                )
                (repo / "docs" / "pairing.md").write_text("role pairing guidance")
                (repo / "multiplex.json").write_text('{"validations": {}}')
                (repo / "rickshaw.json").write_text(
                    '{"benchmark": "perftest", "client": {}, "server": {}}'
                )
                return repo
            return None

        def ensure_repo(self, name, url):
            repo = tmp_path / "bench-perftest"
            (repo / "docs").mkdir(parents=True, exist_ok=True)
            (repo / "README.md").write_text(
                "client and server use the same benchmark instance ID"
            )
            (repo / "docs" / "pairing.md").write_text("role pairing guidance")
            (repo / "multiplex.json").write_text('{"validations": {}}')
            (repo / "rickshaw.json").write_text(
                '{"benchmark": "perftest", "client": {}, "server": {}}'
            )
            return repo

    provider = CrucibleSkillProvider(
        tmp_path / "missing-controller", source_repo=source, repo_cache=Cache()
    )
    result = await provider.get_crucible_context(
        "perftest",
        operation="list",
        namespace="benchmark/perftest",
        subject_area=["run-file", "benchmark"],
    )

    paths = {item["path"] for item in result["documents"]}
    assert paths == {
        "benchmark/perftest/README.md",
        "benchmark/perftest/docs/pairing.md",
        "benchmark/perftest/multiplex.json",
        "benchmark/perftest/rickshaw.json",
    }
    readme = next(
        item for item in result["documents"] if item["path"].endswith("README.md")
    )
    assert readme["entrypoint"] is True
    assert readme["subject_match"] is False
    assert result["inventory"]["complete"] is True
    assert result["inventory"]["excluded"] == 0


def test_context_inventory_excludes_hidden_nested_documents(tmp_path):
    repo = tmp_path / "bench"
    (repo / "docs" / ".private").mkdir(parents=True)
    (repo / "docs" / "public.md").write_text("public")
    (repo / "docs" / ".private" / "secret.md").write_text("secret")

    files, exclusions = CrucibleSkillProvider._discover_context_inventory(
        repo, benchmark_namespace=True
    )

    assert files == ["docs/public.md"]
    assert exclusions == {"hidden_or_repository_internal": 1}


@pytest.mark.asyncio
async def test_gateway_materializes_inventory_for_workspace_read_and_search(
    tmp_path, monkeypatch
):
    source = tmp_path / "crucible"
    (source / "config").mkdir(parents=True)
    (source / "config" / "repos.json").write_text(
        '{"official": [{"name": "perftest", "type": "benchmark", '
        '"repository": "https://example.test/bench-perftest"}]}'
    )

    class Cache:
        def get_path(self, name):
            if name == "crucible-benchmark-perftest":
                repo = tmp_path / "bench-perftest"
                repo.mkdir(exist_ok=True)
                (repo / "README.md").write_text(
                    "client-1 and server-1 form one perftest pair"
                )
                return repo
            return None

        def ensure_repo(self, name, url):
            repo = tmp_path / "bench-perftest"
            repo.mkdir(exist_ok=True)
            (repo / "README.md").write_text(
                "client-1 and server-1 form one perftest pair"
            )
            return repo

    provider = CrucibleSkillProvider(
        tmp_path / "missing-controller", source_repo=source, repo_cache=Cache()
    )
    import paths
    from agents.server_utils import crucible_context_gateway

    monkeypatch.setattr(paths, "TICKET_DIR", tmp_path / "tickets")
    listing = json.loads(
        await crucible_context_gateway(
            provider,
            ticket_id="PERF-WORKSPACE-CONTEXT",
            agent_name="benchmark-agent",
            phase="benchmark",
            benchmark="perftest",
            operation="list",
            namespace="benchmark/perftest",
            subject_area="benchmark",
        )
    )
    readme = next(
        item for item in listing["documents"] if item["ref"].endswith("README.md")
    )
    assert "workspace_ref" not in readme

    read = json.loads(
        await crucible_context_gateway(
            provider,
            ticket_id="PERF-WORKSPACE-CONTEXT",
            agent_name="benchmark-agent",
            phase="benchmark",
            benchmark="perftest",
            operation="read",
            namespace="benchmark/perftest",
            path=readme["ref"],
            max_bytes=8,
        )
    )
    assert read["document"]["content"] == "client-1"
    assert read["document"]["size_bytes"] == len(
        b"client-1 and server-1 form one perftest pair"
    )
    assert read["document"]["next_offset_bytes"] == 8
    continued_read = json.loads(
        await crucible_context_gateway(
            provider,
            ticket_id="PERF-WORKSPACE-CONTEXT",
            agent_name="benchmark-agent",
            phase="benchmark",
            benchmark="perftest",
            operation="read",
            namespace="benchmark/perftest",
            path=readme["ref"],
            max_bytes=64,
            offset_bytes=read["document"]["next_offset_bytes"],
        )
    )
    assert read["document"]["content"] + continued_read["document"]["content"] == (
        "client-1 and server-1 form one perftest pair"
    )
    assert continued_read["document"]["next_offset_bytes"] is None

    search = json.loads(
        await crucible_context_gateway(
            provider,
            ticket_id="PERF-WORKSPACE-CONTEXT",
            agent_name="benchmark-agent",
            phase="benchmark",
            benchmark="perftest",
            operation="search",
            namespace="benchmark/perftest",
            query="server-1",
        )
    )
    assert search["total_documents_matched"] == 1
    assert search["results"][0]["ref"] == readme["ref"]


@pytest.mark.asyncio
async def test_crucible_context_gateway_persists_phase_owned_effective_manifest(
    tmp_path, monkeypatch
):
    source = tmp_path / "crucible"
    (source / "docs").mkdir(parents=True)
    (source / "docs" / "execution.md").write_text("execution")
    (source / "config" / "repos.json").parent.mkdir()
    (source / "config" / "repos.json").write_text("{}")
    provider = CrucibleSkillProvider(source, source_repo=source)
    import paths
    from agents.server_utils import crucible_context_gateway

    monkeypatch.setattr(paths, "TICKET_DIR", tmp_path / "tickets")
    monkeypatch.setattr(paths, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(paths, "TRACE_DB_PATH", tmp_path / "trace.db")
    _ = json.loads(
        await crucible_context_gateway(
            provider,
            ticket_id="PERF-GATEWAY",
            agent_name="benchmark-agent",
            phase="benchmark",
            operation="read",
            namespace="core",
            path="core/docs/execution.md",
            subject_area="execution",
        )
    )
    manifest = json.loads(
        (
            tmp_path
            / "tickets"
            / "PERF-GATEWAY"
            / "workspace"
            / "context"
            / "effective-context.json"
        ).read_text()
    )
    assert manifest["phase"] == "benchmark"
    assert manifest["audience"] == "benchmark"
    assert manifest["agent"] == "benchmark-agent"
    assert "effective_source" not in manifest
    assert "workspace_refs" not in manifest
    from providers.events import EventBus

    bus = EventBus(log_dir=tmp_path / "logs")
    try:
        events = bus.get_events("PERF-GATEWAY", limit=100)
    finally:
        bus.close()
    resolution = next(
        event for event in events if event["event_type"] == "context_resolution"
    )
    assert resolution["data"]["tool"] == "get_skill_context"
    assert resolution["data"]["details"]["effective_source"] == "github"
    assert resolution["data"]["details"]["phase"] == "benchmark"


@pytest.mark.asyncio
async def test_benchmark_gateway_prefers_controller_params_and_requires_mcp(
    tmp_path, monkeypatch
):
    github = tmp_path / "github-crucible"
    (github / "config").mkdir(parents=True)
    (github / "docs").mkdir()
    (github / "docs" / "execution.md").write_text("github execution")
    (github / "config" / "repos.json").write_text(
        '{"official": [{"name": "perftest", "type": "benchmark", '
        '"repository": "https://example.test/bench-perftest"}]}'
    )
    controller = tmp_path / "controller"
    (controller / "config").mkdir(parents=True)
    (controller / "repos" / "bench-perftest").mkdir(parents=True)
    (controller / "config" / "repos.json").write_text(
        '{"official": [{"name": "perftest", "type": "benchmark", '
        '"repository": "https://example.test/bench-perftest"}]}'
    )
    (controller / "repos" / "bench-perftest" / "README.md").write_text(
        "controller benchmark guidance"
    )
    (controller / "repos" / "bench-perftest" / "multiplex.json").write_text(
        '{"presets": {"default": {"size": "64K"}}}'
    )

    class Cache:
        def get_path(self, name):
            return None

        def ensure_repo(self, name, url):
            repo = tmp_path / "github-bench-perftest"
            repo.mkdir(exist_ok=True)
            (repo / "README.md").write_text("github benchmark guidance")
            return repo

    provider = CrucibleSkillProvider(
        controller,
        source_repo=github,
        repo_cache=Cache(),
        source_provenance={"core_catalog_commit": "github-pin"},
    )
    result = await provider.get_crucible_context(
        "perftest",
        operation="read",
        namespace="benchmark/perftest",
        path="benchmark/perftest/README.md",
        phase="benchmark",
        controller={"identified": True, "reachable": True, "crucible_installed": True},
        update_policy="no_update",
    )
    assert result["effective_source"] == "controller"
    assert result["document"]["content"] == "controller benchmark guidance"
    assert result["document"]["source"] == "controller"
    assert any(
        item["source"] == "controller" and item["selected"]
        for item in result["sources_considered"]
    )
    assert any(
        item["source"] == "github" and item["skipped_reason"]
        for item in result["sources_considered"]
    )
    params = await provider.get_benchmark_params("perftest")
    assert params["presets"]["default"]["size"] == "64K"

    import agents.benchmark.server as server
    import paths

    monkeypatch.setattr(paths, "TICKET_DIR", tmp_path / "tickets")
    monkeypatch.setenv("TICKET_ID", "PERF-A3D7B59F")
    monkeypatch.setattr(server, "_crucible_context", provider)
    monkeypatch.setattr(server, "_crucible_mcp", None)
    monkeypatch.setattr(server, "_ssh", None)
    monkeypatch.setattr(server, "_initialized", True)
    monkeypatch.setattr(
        server,
        "_ticket",
        {
            "custom_fields": {
                "crucible_update_policy": "no_update",
                "crucible_controller_context": {
                    "host": "controller.example.test",
                    "identified": True,
                    "reachable": True,
                    "crucible_installed": True,
                },
            }
        },
    )
    mcp_result = json.loads(
        await server.get_crucible_benchmark_context(
            "perftest",
            operation="read",
            namespace="benchmark/perftest",
            path="benchmark/perftest/README.md",
        )
    )
    assert mcp_result["reason"] == "unsupported_controller"
    assert "documents" not in mcp_result


@pytest.mark.asyncio
async def test_source_gateway_resolves_core_and_tool_repositories_from_catalog(
    tmp_path,
):
    source = tmp_path / "crucible"
    (source / "config").mkdir(parents=True)
    (source / "config" / "repos.json").write_text(
        json.dumps(
            {
                "official": [
                    {
                        "name": "rickshaw",
                        "type": "core",
                        "repository": "https://example.test/rickshaw",
                    },
                    {
                        "name": "sysstat",
                        "type": "tool",
                        "repository": "https://example.test/tool-sysstat",
                    },
                ]
            }
        )
    )
    (tmp_path / "rickshaw" / "docs").mkdir(parents=True)
    (tmp_path / "rickshaw" / "docs" / "execution.md").write_text(
        "core execution guidance"
    )
    (tmp_path / "tool-sysstat").mkdir()
    (tmp_path / "tool-sysstat" / "multiplex.json").write_text(
        '{"presets": {"default": []}}'
    )

    provider = CrucibleSkillProvider(source, source_repo=source)
    core = await provider.get_crucible_context(
        operation="list",
        namespace="core/rickshaw",
        phase="benchmark",
    )
    tool = await provider.get_crucible_context(
        operation="read",
        namespace="tool/sysstat",
        path="tool/sysstat/multiplex.json",
        phase="benchmark",
    )
    search = await provider.get_crucible_context(
        operation="search",
        namespace="tool/sysstat",
        query="presets",
        phase="benchmark",
    )

    assert core["inventory"]["complete"] is True
    assert "core/rickshaw/docs/execution.md" in {
        item["ref"] for item in core["documents"]
    }
    assert tool["document"]["content"] == '{"presets": {"default": []}}'
    assert search["documents"][0]["path"] == "tool/sysstat/multiplex.json"


@pytest.mark.asyncio
async def test_provisioning_does_not_expose_crucible_context_gateway():
    import agents.provisioning.server as server

    registered = await server.get_registered_tools()
    assert not any(tool.name == "get_crucible_benchmark_context" for tool in registered)


def test_crucible_source_resolver_uses_existing_local_checkout(tmp_path):
    source = tmp_path / "source"
    (source / "config").mkdir(parents=True)
    (source / "config" / "repos.json").write_text("{}")

    class Cache:
        def __init__(self):
            self.lookups = 0

        def get_path(self, name):
            self.lookups += 1
            return source if name == "crucible" else None

    cache = Cache()
    resolver = CrucibleSourceResolver(cache, "https://example.test/crucible.git")
    first = resolver.resolve()
    second = resolver.resolve()

    assert first is second
    assert cache.lookups == 1
    assert first.path == source
    assert first.provenance["effective_source"] == "local"
    assert first.provenance["source_reason"] == "local_checkout"
    assert first.provenance["refresh_attempted"] is False


def test_crucible_source_resolver_uses_explicit_local_fallback(tmp_path):
    fallback = tmp_path / "fallback"
    (fallback / "config").mkdir(parents=True)
    (fallback / "config" / "repos.json").write_text("{}")

    class Cache:
        def ensure_repo(self, name, url):
            raise RuntimeError("network unavailable")

        def get_path(self, name):
            return None

    result = CrucibleSourceResolver(
        Cache(), "https://example.test/crucible.git", local_fallback=fallback
    ).resolve()

    assert result.path == fallback
    assert result.provenance["effective_source"] == "local"
    assert result.provenance["source_reason"] == "local_checkout"
    assert result.provenance["refresh_attempted"] is False


def test_build_skill_provider_does_not_register_crucible(tmp_path, monkeypatch):
    from agents.server_utils import build_skill_provider

    provider = build_skill_provider(
        crucible_home=tmp_path / "controller", repo_cache=object()
    )
    assert provider.get_provider("crucible") is None


def test_build_skill_provider_never_resolves_crucible_source(tmp_path, monkeypatch):
    from agents.server_utils import build_skill_provider

    provider = build_skill_provider(
        crucible_home=tmp_path / "controller",
        repo_cache=object(),
        resolve_source=False,
    )
    assert provider.get_provider("crucible") is None


def test_build_skill_provider_catalog_only_registers_crucible_catalog(tmp_path):
    from agents.server_utils import build_skill_provider

    provider = build_skill_provider(
        crucible_home=tmp_path / "controller",
        repo_cache=object(),
        catalog_only=True,
    )
    catalog = provider.get_provider("crucible")
    assert catalog is not None
    assert catalog.__class__.__name__ == "CrucibleCatalogSkillProvider"


@pytest.mark.asyncio
async def test_triage_catalog_uses_bounded_files_without_local_checkout(tmp_path):
    class Fetcher:
        def read_json(self, path, *, repository=None, ref="main"):
            if path == "config/repos.json":
                return {
                    "official": [
                        {
                            "name": "perftest",
                            "type": "benchmark",
                            "repository": "https://github.com/example/bench-perftest.git",
                            "checkout": {"target": "main"},
                        }
                    ]
                }
            if path == "multiplex.json":
                assert repository.endswith("bench-perftest.git")
                return {"params": {"ifname": {"role": "all"}}}
            if path == "rickshaw.json":
                return {"client": {}, "server": {}}
            return None

    provider = CrucibleSkillProvider(
        tmp_path / "does-not-exist", catalog_fetcher=Fetcher(), catalog_only=True
    )

    benchmark = await provider.get_benchmark("perftest")
    resolved = await provider.resolve_benchmark(
        {"description": "RDMA throughput with perftest"}
    )

    assert benchmark is not None
    assert benchmark.roles == ["client", "server"]
    assert benchmark.min_hosts == 2
    assert benchmark.supported_params == {"params": {"ifname": {"role": "all"}}}
    assert resolved == "perftest"


@pytest.mark.asyncio
async def test_runtime_provider_does_not_fallback_to_remote_catalog(tmp_path):
    crucible_home = tmp_path / "crucible"
    crucible_home.mkdir()

    class Fetcher:
        def read_json(self, *args, **kwargs):
            raise AssertionError("runtime context must not fetch the remote catalog")

    provider = CrucibleSkillProvider(
        crucible_home,
        catalog_fetcher=Fetcher(),
    )

    assert await provider.get_benchmark("perftest") is None


@pytest.mark.asyncio
async def test_catalog_only_provider_ignores_local_crucible_tree(tmp_path):
    local = tmp_path / "crucible" / "subprojects" / "benchmarks" / "local-only"
    local.mkdir(parents=True)
    (local / "multiplex.json").write_text("{}")

    class Fetcher:
        def read_json(self, path, *, repository=None, ref="main"):
            if path == "config/repos.json":
                return {
                    "official": [
                        {
                            "name": "perftest",
                            "type": "benchmark",
                            "repository": "https://github.com/example/bench-perftest.git",
                        }
                    ]
                }
            return None

    provider = CrucibleSkillProvider(
        tmp_path / "crucible",
        catalog_fetcher=Fetcher(),
        catalog_only=True,
    )

    names = {benchmark.name for benchmark in await provider.list_benchmarks()}

    assert names == {"perftest"}


def test_crucible_catalog_fetcher_uses_crucible_default_branch():
    from providers.skills.crucible import CrucibleCatalogFetcher

    assert CrucibleCatalogFetcher._raw_url(
        "https://github.com/perftool-incubator/crucible.git",
        "config/repos.json",
    ) == (
        "https://raw.githubusercontent.com/perftool-incubator/crucible/"
        "master/config/repos.json"
    )


def test_crucible_context_policy_is_explicit_and_phase_specific():
    assert select_crucible_context(phase="triage")["effective_source"] == "github"
    controller = {
        "identified": True,
        "reachable": True,
        "crucible_installed": True,
        "snapshot_available": True,
    }
    selected = select_crucible_context(
        phase="benchmark", controller=controller, update_policy="no_update"
    )
    assert selected["effective_source"] == "controller"
    assert selected["source_assumption"] is False

    unknown = select_crucible_context(phase="benchmark", controller=controller)
    assert unknown["effective_source"] == "controller"
    assert unknown["source_assumption"] is True
    assert unknown["assumption"] == "no_update"

    planned = select_crucible_context(
        phase="benchmark", controller=controller, update_policy="update"
    )
    assert planned["effective_source"] == "github"
    assert planned["source_reason"] == "github_until_controller_refresh"


@pytest.mark.asyncio
async def test_get_example_runfile_missing():
    provider = CrucibleSkillProvider("/nonexistent")
    example = await provider.get_example_runfile("fio")
    assert example is None


@pytest.mark.skipif(not HAS_CRUCIBLE, reason="CRUCIBLE_HOME not available")
@pytest.mark.asyncio
async def test_generate_runfile_kube_endpoint(provider: CrucibleSkillProvider):
    """Kube endpoint with client+server roles produces correct flat structure."""
    result = await provider.generate_runfile(
        "uperf",
        {
            "endpoint_type": "kube",
            "endpoints": [
                {"host": "10.0.0.1", "roles": ["client"]},
                {"host": "10.0.0.2", "roles": ["server"]},
            ],
            "controller_ip": "10.0.0.1",
            "kube_host": "10.0.0.1",
            "userenv": "default",
        },
    )
    template = result.template
    assert "endpoints" in template
    ep = template["endpoints"][0]
    assert ep["type"] == "kube"
    assert ep["host"] == "10.0.0.1"
    assert ep["controller-ip-address"] == "10.0.0.1"
    assert ep["user"] == "root"
    assert "client" in ep["engines"]
    assert "server" in ep["engines"]
    assert "remotes" not in ep
    assert "settings" not in ep


@pytest.mark.skipif(not HAS_CRUCIBLE, reason="CRUCIBLE_HOME not available")
@pytest.mark.asyncio
async def test_generate_runfile_kube_single_role(provider: CrucibleSkillProvider):
    """Kube endpoint with only client role omits server from engines."""
    result = await provider.generate_runfile(
        "fio",
        {
            "endpoint_type": "kube",
            "endpoints": [{"host": "10.0.0.1", "roles": ["client"]}],
            "controller_ip": "10.0.0.1",
            "kube_host": "10.0.0.1",
        },
    )
    ep = result.template["endpoints"][0]
    assert ep["engines"] == {"client": "1"}
    assert "server" not in ep["engines"]


@pytest.mark.skipif(not HAS_CRUCIBLE, reason="CRUCIBLE_HOME not available")
@pytest.mark.asyncio
async def test_generate_runfile_remotehosts_unchanged(provider: CrucibleSkillProvider):
    """Remotehosts generation still works when endpoint_type is not specified."""
    result = await provider.generate_runfile(
        "fio",
        {
            "endpoints": [{"host": "10.0.0.1", "roles": ["client"]}],
            "userenv": "alma8",
            "osruntime": "podman",
        },
    )
    ep = result.template["endpoints"][0]
    assert ep["type"] == "remotehosts"
    assert "remotes" in ep
    assert ep["settings"]["userenv"] == "alma8"


@pytest.mark.skipif(not HAS_CRUCIBLE, reason="CRUCIBLE_HOME not available")
@pytest.mark.asyncio
async def test_generate_runfile_kube_has_config(provider: CrucibleSkillProvider):
    """Kube endpoint includes config array with userenv when non-default."""
    result = await provider.generate_runfile(
        "fio",
        {
            "endpoint_type": "kube",
            "endpoints": [{"host": "10.0.0.1", "roles": ["client"]}],
            "controller_ip": "10.0.0.1",
            "kube_host": "10.0.0.1",
            "userenv": "alma8",
        },
    )
    ep = result.template["endpoints"][0]
    assert ep["config"] == [{"targets": "default", "settings": {"userenv": "alma8"}}]


@pytest.mark.skipif(not HAS_CRUCIBLE, reason="CRUCIBLE_HOME not available")
@pytest.mark.asyncio
async def test_generate_runfile_kube_default_userenv_no_config(
    provider: CrucibleSkillProvider,
):
    """Kube endpoint omits config when userenv is 'default'."""
    result = await provider.generate_runfile(
        "fio",
        {
            "endpoint_type": "kube",
            "endpoints": [{"host": "10.0.0.1", "roles": ["client"]}],
            "controller_ip": "10.0.0.1",
            "kube_host": "10.0.0.1",
            "userenv": "default",
        },
    )
    ep = result.template["endpoints"][0]
    assert "config" not in ep


ALLOWED_RUNFILE_KEYS = {
    "benchmarks",
    "endpoints",
    "run-params",
    "schema",
    "tags",
    "tool-params",
}


@pytest.mark.skipif(not HAS_CRUCIBLE, reason="CRUCIBLE_HOME not available")
@pytest.mark.asyncio
async def test_generate_runfile_only_valid_keys(provider: CrucibleSkillProvider):
    """Run-file template must only contain keys that crucible's blockbreaker schema allows."""
    result = await provider.generate_runfile(
        "fio",
        {
            "endpoints": [{"host": "10.0.0.1", "roles": ["client"]}],
            "tags": {"env": "test"},
        },
    )
    extra = set(result.template.keys()) - ALLOWED_RUNFILE_KEYS
    assert not extra, f"Run-file contains keys rejected by crucible schema: {extra}"


@pytest.mark.skipif(not HAS_CRUCIBLE, reason="CRUCIBLE_HOME not available")
@pytest.mark.asyncio
async def test_generate_runfile_minimal_only_valid_keys(
    provider: CrucibleSkillProvider,
):
    """Even a minimal run-file (no endpoints/tags) must not have extra keys."""
    result = await provider.generate_runfile("fio", {})
    extra = set(result.template.keys()) - ALLOWED_RUNFILE_KEYS
    assert not extra, f"Run-file contains keys rejected by crucible schema: {extra}"


@pytest.mark.skipif(not HAS_CRUCIBLE, reason="CRUCIBLE_HOME not available")
@pytest.mark.asyncio
async def test_validate_runfile_passes_for_generated(provider: CrucibleSkillProvider):
    """A run-file from generate_runfile must pass schema validation."""
    result = await provider.generate_runfile(
        "fio",
        {
            "endpoints": [{"host": "10.0.0.1", "roles": ["client"]}],
            "userenv": "default",
            "osruntime": "podman",
        },
    )
    validation = await provider.validate_runfile(result.template)
    assert validation["valid"], (
        f"Generated run-file failed validation: {validation['errors']}"
    )


@pytest.mark.asyncio
async def test_validate_runfile_rejects_extra_keys(
    monkeypatch,
):
    """Run-file with extra top-level keys must fail validation."""
    provider = CrucibleSkillProvider("/nonexistent")
    monkeypatch.setattr(
        provider,
        "_load_schema",
        lambda: {
            "type": "object",
            "properties": {"benchmarks": {"type": "array"}},
            "required": ["benchmarks"],
            "additionalProperties": False,
        },
    )
    bad_runfile = {"benchmarks": [], "tags": {}, "harness": "crucible"}
    validation = await provider.validate_runfile(bad_runfile)
    assert not validation["valid"]
    assert any("harness" in e for e in validation["errors"])


class TestEndpointUserEnforcement:
    """Crucible requires root — non-root endpoint_user must be overridden."""

    def test_remotehosts_overrides_non_root(self):
        p = CrucibleSkillProvider("/nonexistent")
        template: dict = {}
        p._build_remotehosts_endpoints(
            template,
            {"endpoint_user": "ec2-user"},
            [{"host": "10.0.0.1", "roles": ["client"]}],
        )
        assert template["endpoints"][0]["settings"]["user"] == "root"

    def test_remotehosts_keeps_root(self):
        p = CrucibleSkillProvider("/nonexistent")
        template: dict = {}
        p._build_remotehosts_endpoints(
            template,
            {"endpoint_user": "root"},
            [{"host": "10.0.0.1", "roles": ["client"]}],
        )
        assert template["endpoints"][0]["settings"]["user"] == "root"

    def test_kube_overrides_non_root(self):
        p = CrucibleSkillProvider("/nonexistent")
        template: dict = {}
        p._build_kube_endpoints(
            template,
            {"endpoint_user": "ec2-user", "kube_host": "10.0.0.1"},
            [{"host": "10.0.0.1", "roles": ["client"]}],
            "fio",
        )
        assert template["endpoints"][0]["user"] == "root"

    def test_default_is_root(self):
        p = CrucibleSkillProvider("/nonexistent")
        template: dict = {}
        p._build_remotehosts_endpoints(
            template,
            {},
            [{"host": "10.0.0.1", "roles": ["client"]}],
        )
        assert template["endpoints"][0]["settings"]["user"] == "root"


@pytest.mark.asyncio
async def test_skill_context_mcp_schema_exposes_generic_request_fields():
    import agents.benchmark.server as benchmark_server
    import agents.provisioning.server as provisioning_server
    import agents.resource.server as resource_server
    import agents.review.server as review_server
    import agents.triage.server as triage_server

    for server in (
        benchmark_server,
        provisioning_server,
        resource_server,
        review_server,
        triage_server,
    ):
        tools = await server.mcp.list_tools()
        tool = next(item for item in tools if item.name == "get_skill_context")
        assert set(tool.parameters["properties"]) == {
            "subject",
            "operation",
            "ref",
            "path",
            "from_ref",
            "query",
            "max_bytes",
            "offset_bytes",
            "cursor",
        }
        assert tool.parameters["additionalProperties"] is False


@pytest.mark.asyncio
async def test_registered_skill_context_tool_includes_provider_runfile_contract(
    tmp_path, monkeypatch
):
    import agents.benchmark.server as benchmark_server

    provider = CrucibleSkillProvider(tmp_path / "missing-controller")
    monkeypatch.setattr(benchmark_server, "_initialized", True)
    monkeypatch.setattr(benchmark_server, "_crucible_context", provider)
    monkeypatch.setattr(benchmark_server, "_ssh", object())
    monkeypatch.setattr(
        benchmark_server,
        "_controller_host",
        lambda: "controller.example.test",
    )
    calls = []

    async def fake_skill_context_gateway(*_args, **kwargs):
        calls.append(kwargs)
        return json.dumps(
            {
                "found": True,
                "operation": "bootstrap",
                "document": {"ref": "AGENTS.md", "content": "controller guidance"},
            }
        )

    monkeypatch.setattr(
        benchmark_server,
        "skill_context_gateway",
        fake_skill_context_gateway,
    )

    tools = await benchmark_server.mcp.list_tools()
    assert any(tool.name == "get_skill_context" for tool in tools)

    response = json.loads(
        await benchmark_server.get_skill_context(
            subject="harness/crucible", operation="bootstrap"
        )
    )

    assert response["document"]["content"] == "controller guidance"
    assert response["runfile_contract"] == provider.get_runfile_contract()
    assert response["runfile_contract"]["required_top_level_fields"] == ["tags"]
    assert response["runfile_contract"]["properties"]["tags"] == {
        "type": "object",
        "default": {},
    }
    assert "Use {} when no tags apply" in response["runfile_contract"]["guidance"]
    assert calls[0]["operation"] == "bootstrap"
    assert calls[0]["subject"] == "harness/crucible"


@pytest.mark.asyncio
async def test_benchmark_search_budget_includes_runfile_contract(tmp_path, monkeypatch):
    import agents.benchmark.server as benchmark_server

    class LargeContractProvider:
        def get_runfile_contract(self):
            return {"guidance": "run-file contract " * 100}

    monkeypatch.setattr(benchmark_server, "_initialized", True)
    monkeypatch.setattr(benchmark_server, "_crucible_context", LargeContractProvider())
    calls = []

    async def too_small(*_args, **kwargs):
        calls.append(kwargs)
        return json.dumps(
            {
                "found": False,
                "operation": "search",
                "reason": "page_too_small",
                "message": "max_bytes must leave room for one result page.",
            },
            separators=(",", ":"),
        )

    monkeypatch.setattr(benchmark_server, "skill_context_gateway", too_small)
    response = await benchmark_server.get_skill_context(
        subject="harness/crucible",
        operation="search",
        query="README",
        max_bytes=512,
    )

    payload = json.loads(response)
    assert len(response.encode("utf-8")) <= 512
    assert payload["reason"] == "page_too_small"
    assert "runfile_contract" not in payload
    assert calls[0]["response_overhead_bytes"] > 512


@pytest.mark.asyncio
class FakeCrucibleMCP:
    contract_info = {
        "mcp_contract_version": "3",
        "execution_supported": True,
    }

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.resources = [
            {
                "uri": "crucible://docs/agentic-perf-workflow",
                "mimeType": "text/markdown",
                "size": 35,
            },
            {
                "uri": "crucible://repos/example/README.md",
                "mimeType": "text/markdown",
                "size": 17,
            },
            {
                "uri": "crucible://repos/example/docs/guide.md",
                "mimeType": "text/markdown",
                "size": 21,
            },
        ]

    async def list_resources(self) -> list[dict[str, object]]:
        self.calls.append(("resources/list", {}))
        return self.resources

    async def read_resource(self, uri: str) -> str:
        self.calls.append(("resources/read", {"uri": uri}))
        content = {
            "crucible://docs/agentic-perf-workflow": (
                "Read repos/example/README.md next."
            ),
            "crucible://repos/example/README.md": "perftest guidance",
        }.get(uri)
        if content is None:
            raise RuntimeError(f"unsupported resource {uri}")
        return json.dumps({"contents": [{"uri": uri, "text": content}]})

    async def call_tool(self, name: str, arguments: dict[str, object]) -> str:
        self.calls.append((name, arguments))
        if name == "list_endpoints":
            if set(arguments) != set():
                raise AssertionError(f"invalid endpoint arguments {arguments}")
            return json.dumps(
                {
                    "endpoints": [{"type": "remotehosts", "capabilities": ["ssh"]}],
                    "revision": "endpoints-v1",
                }
            )
        if name == "list_tools":
            if set(arguments) - {"name"}:
                raise AssertionError(f"invalid tool arguments {arguments}")
            tool_name = arguments.get("name", "uperf")
            return json.dumps(
                {
                    "tools": [{"name": tool_name, "parameters": {"throughput": {}}}],
                    "revision": "tools-v1",
                }
            )
        if name == "list_benchmarks":
            if set(arguments) != set():
                raise AssertionError(f"invalid benchmark arguments {arguments}")
            return json.dumps(
                {
                    "benchmarks": [
                        {"name": "uperf"},
                        {"name": "sysstat"},
                    ],
                }
            )
        if name == "describe_benchmark":
            if set(arguments) != {"name"}:
                raise AssertionError(f"invalid benchmark arguments {arguments}")
            return json.dumps(
                {
                    "name": arguments["name"],
                    "parameters": {"mv-params": {"required": True}},
                    "revision": "benchmark-v1",
                }
            )
        if name != "search_documentation":
            raise AssertionError(f"unexpected MCP tool {name}")
        if set(arguments) != {"query", "limit"}:
            raise AssertionError(f"invalid search arguments {arguments}")
        return json.dumps(
            {
                "resources": [
                    {
                        "uri": "context://crucible/repos/example/README.md",
                        "path": "repos/example/README.md",
                        "snippet": "device guidance",
                    }
                ],
                "complete": True,
                "truncated": False,
            }
        )


@pytest.mark.asyncio
async def test_controller_context_gateway_uses_scoped_mcp_resources(
    tmp_path, monkeypatch
):
    import paths
    from agents.server_utils import controller_context_gateway
    from providers.workspace.manager import WorkspaceManager

    monkeypatch.setattr(paths, "TICKET_DIR", tmp_path / "tickets")
    adapter = FakeCrucibleMCP()
    ticket_id = "PERF-MCP-CONTEXT"
    common = {
        "mcp_adapter": adapter,
        "controller_host": "controller.example.test",
        "ssh": None,
        "ticket_id": ticket_id,
        "agent_name": "benchmark-agent",
        "phase": "benchmark",
    }

    bootstrap = json.loads(
        await controller_context_gateway(**common, operation="bootstrap")
    )
    assert bootstrap["document"]["ref"] == "docs/agentic-perf-workflow"
    assert bootstrap["document"]["uri"] == ("crucible://docs/agentic-perf-workflow")
    assert bootstrap["document"]["entrypoint"] is True
    assert bootstrap["document"]["content"] == "Read repos/example/README.md next."

    read = json.loads(
        await controller_context_gateway(
            **common,
            operation="read",
            path="repos/example/README.md",
            max_bytes=8,
        )
    )
    assert read["document"]["ref"] == "repos/example/README.md"
    assert read["document"]["content"] == "perftest"
    assert read["document"]["size_bytes"] == len(b"perftest guidance")
    assert read["document"]["next_offset_bytes"] == 8

    listing = json.loads(
        await controller_context_gateway(
            **common, operation="list", path="repos/example"
        )
    )
    assert listing["path_type"] == "directory"
    assert [(item["path"], item["type"]) for item in listing["results"]] == [
        ("repos/example/README.md", "file"),
        ("repos/example/docs", "directory"),
    ]

    search = json.loads(
        await controller_context_gateway(
            **common, operation="search", query="device", max_bytes=4096
        )
    )
    assert search["found"] is True
    assert search["results"][0]["ref"] == "repos/example/README.md"
    assert search["results"][0]["uri"] == ("context://crucible/repos/example/README.md")
    assert search["complete"] is True
    assert search["truncated"] is False
    assert ("search_documentation", {"query": "device", "limit": 20}) in adapter.calls
    assert all(name != "benchmark_list" for name, _ in adapter.calls)

    manager = WorkspaceManager(
        ticket_id=ticket_id, agent_name="benchmark-agent", phase="benchmark"
    )
    assert manager.read_document("repos/example/README.md")["status"] == "ok"


@pytest.mark.asyncio
async def test_controller_context_gateway_snapshots_structured_mcp_metadata(
    tmp_path, monkeypatch
):
    import paths
    from agents.server_utils import controller_context_gateway
    from providers.workspace.manager import WorkspaceManager

    monkeypatch.setattr(paths, "TICKET_DIR", tmp_path / "tickets")
    adapter = FakeCrucibleMCP()
    ticket_id = "PERF-MCP-METADATA"
    common = {
        "subject": "harness/crucible",
        "mcp_adapter": adapter,
        "controller_host": "controller.example.test",
        "ssh": None,
        "ticket_id": ticket_id,
        "agent_name": "benchmark-agent",
        "phase": "benchmark",
    }

    benchmark = json.loads(
        await controller_context_gateway(
            **common,
            operation="read",
            path="benchmark/uperf",
            max_bytes=64,
        )
    )
    assert benchmark["document"]["ref"] == "benchmark/uperf"
    assert benchmark["document"]["benchmark"] == "uperf"
    assert benchmark["document"]["revision"] == "benchmark-v1"
    assert benchmark["document"]["captured_at"]
    assert benchmark["document"]["next_offset_bytes"] == 64
    cached = json.loads(
        await controller_context_gateway(
            **common, path="benchmark/uperf", offset_bytes=64
        )
    )
    assert cached["document"]["offset_bytes"] == 64
    manager = WorkspaceManager(
        ticket_id=ticket_id, agent_name="benchmark-agent", phase="benchmark"
    )
    assert manager.read_document("benchmark/uperf")["provenance"] == {
        "effective_source": "controller",
        "subject": common["subject"],
        "controller": common["controller_host"],
        "path": "benchmark/uperf",
        "mcp_tool": "describe_benchmark",
        "mcp_contract_version": "3",
        "revision": "benchmark-v1",
        "captured_at": benchmark["document"]["captured_at"],
    }

    endpoints = json.loads(
        await controller_context_gateway(
            **common,
            operation="read",
            path="endpoints",
            max_bytes=4096,
        )
    )
    assert endpoints["document"]["ref"] == "endpoints"
    assert endpoints["document"]["revision"] == "endpoints-v1"

    tool = json.loads(
        await controller_context_gateway(
            **common,
            operation="read",
            path="tools/uperf",
            max_bytes=4096,
        )
    )
    assert tool["document"]["ref"] == "tools/uperf"
    assert tool["document"]["revision"] == "tools-v1"

    inventory = json.loads(
        await controller_context_gateway(
            **common,
            operation="read",
            path="benchmarks",
            max_bytes=4096,
        )
    )
    assert inventory["document"]["ref"] == "benchmarks"
    assert json.loads(inventory["document"]["content"])["benchmarks"] == [
        {"name": "uperf"},
        {"name": "sysstat"},
    ]
    assert inventory["document"]["revision"]

    assert [
        ("describe_benchmark", {"name": "uperf"}),
        ("list_endpoints", {}),
        ("list_tools", {"name": "uperf"}),
        ("list_benchmarks", {}),
    ] == [call for call in adapter.calls if call[0] != "resources/list"]
    assert manager.read_document("benchmark/uperf")["status"] == "ok"
    assert manager.read_document("endpoints")["status"] == "ok"
    assert manager.read_document("tools/uperf")["status"] == "ok"
    assert manager.read_document("benchmarks")["status"] == "ok"
    assert (
        len(
            {
                manager.read_document(ref)["workspace_ref"]
                for ref in ("benchmark/uperf", "endpoints", "tools/uperf", "benchmarks")
            }
        )
        == 4
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "order",
    [("benchmarks", "benchmark/uperf"), ("benchmark/uperf", "benchmarks")],
)
async def test_controller_context_gateway_benchmark_snapshots_coexist(
    tmp_path, monkeypatch, order
):
    import paths
    from agents.server_utils import controller_context_gateway
    from providers.workspace.manager import WorkspaceManager

    monkeypatch.setattr(paths, "TICKET_DIR", tmp_path / "tickets")
    adapter = FakeCrucibleMCP()
    ticket_id = "PERF-MCP-BENCHMARKS-COEXIST"
    manager = WorkspaceManager(
        ticket_id=ticket_id, agent_name="benchmark-agent", phase="benchmark"
    )

    for path in order:
        result = json.loads(
            await controller_context_gateway(
                mcp_adapter=adapter,
                controller_host="controller.example.test",
                ssh=None,
                ticket_id=ticket_id,
                agent_name="benchmark-agent",
                phase="benchmark",
                operation="read",
                path=path,
                max_bytes=4096,
            )
        )
        assert result["document"]["ref"] == path

    assert manager.read_document("benchmarks")["status"] == "ok"
    assert manager.read_document("benchmark/uperf")["status"] == "ok"
    inventory_ref = manager.read_document("benchmarks")["workspace_ref"]
    benchmark_ref = manager.read_document("benchmark/uperf")["workspace_ref"]
    assert inventory_ref != benchmark_ref
    assert inventory_ref.endswith("benchmarks/index.json")
    assert benchmark_ref.endswith("benchmark/uperf.json")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "order",
    [("tools", "tools/sysstat"), ("tools/sysstat", "tools")],
)
async def test_controller_context_gateway_tool_snapshots_coexist(
    tmp_path, monkeypatch, order
):
    import paths
    from agents.server_utils import controller_context_gateway
    from providers.workspace.manager import WorkspaceManager

    monkeypatch.setattr(paths, "TICKET_DIR", tmp_path / "tickets")
    adapter = FakeCrucibleMCP()
    ticket_id = "PERF-MCP-TOOLS-COEXIST"
    manager = WorkspaceManager(
        ticket_id=ticket_id, agent_name="benchmark-agent", phase="benchmark"
    )
    documents = []

    for path in order:
        result = json.loads(
            await controller_context_gateway(
                mcp_adapter=adapter,
                controller_host="controller.example.test",
                ssh=None,
                ticket_id=ticket_id,
                agent_name="benchmark-agent",
                phase="benchmark",
                operation="read",
                path=path,
                max_bytes=4096,
            )
        )
        assert result["document"]["ref"] == path
        documents.append(result["document"])

    assert manager.read_document("tools")["status"] == "ok"
    assert manager.read_document("tools/sysstat")["status"] == "ok"
    tools_ref = manager.read_document("tools")["workspace_ref"]
    sysstat_ref = manager.read_document("tools/sysstat")["workspace_ref"]
    assert tools_ref != sysstat_ref
    assert tools_ref.endswith("tools/index.json")
    assert sysstat_ref.endswith("tools/sysstat.json")


@pytest.mark.asyncio
async def test_controller_context_gateway_rejects_missing_mcp_contract(
    tmp_path, monkeypatch
):
    import paths
    from agents.server_utils import controller_context_gateway

    monkeypatch.setattr(paths, "TICKET_DIR", tmp_path / "tickets")
    common = {
        "ticket_id": "PERF-MCP-CONTRACT",
        "agent_name": "benchmark-agent",
        "phase": "benchmark",
        "operation": "bootstrap",
    }

    no_controller = json.loads(
        await controller_context_gateway(
            **common, ssh=None, controller_host=None, mcp_adapter=None
        )
    )
    assert no_controller["reason"] == "controller_not_identified"

    unsupported = json.loads(
        await controller_context_gateway(
            **common,
            ssh=None,
            controller_host="controller.example.test",
            mcp_adapter=None,
        )
    )
    assert unsupported["reason"] == "unsupported_controller"
    assert "MCP contract v3" in unsupported["message"]


@pytest.mark.asyncio
async def test_controller_context_gateway_transport_errors_are_safe_and_audited(
    tmp_path, monkeypatch
):
    import agents.server_utils as server_utils
    import paths
    from agents.server_utils import controller_context_gateway

    events = []
    monkeypatch.setattr(paths, "TICKET_DIR", tmp_path / "tickets")
    monkeypatch.setattr(
        server_utils,
        "emit_private_tool_audit_event",
        lambda *args, **kwargs: events.append(kwargs["data"]),
    )

    class FailingMCP:
        async def read_resource(self, uri: str) -> str:
            raise RuntimeError("credential-bearing MCP failure")

    result = json.loads(
        await controller_context_gateway(
            ssh=None,
            controller_host="controller.example.test",
            mcp_adapter=FailingMCP(),
            ticket_id="PERF-MCP-TRANSPORT",
            agent_name="benchmark-agent",
            phase="benchmark",
            operation="read",
            path="repos/example/README.md",
        )
    )

    assert result["reason"] == "controller_transport_error"
    assert "credential-bearing" not in json.dumps(result)
    assert events[-1]["outcome"] == "rejected"
    assert events[-1]["reason"] == "controller_transport_error"
    assert "credential-bearing" not in json.dumps(events)


@pytest.mark.asyncio
async def test_software_mcp_refs_are_reusable_and_directory_reads_explain_list(
    tmp_path, monkeypatch
):
    import agents.skill_gateway as skill_gateway
    import paths
    from agents.skill_gateway import skill_context_gateway
    from providers.skills.gateway import OrganizationSkillResolver

    monkeypatch.setattr(paths, "TICKET_DIR", tmp_path / "tickets")
    directory = "repos/example"
    adapter = FakeCrucibleMCP()

    class Provider:
        organization_resolver = OrganizationSkillResolver.from_instance_config({})

    provider = Provider()

    listing = json.loads(
        await skill_context_gateway(
            provider,
            ticket_id="PERF-MCP-SOFTWARE-REFS",
            agent_name="benchmark-agent",
            phase="benchmark",
            ssh=None,
            controller_host="controller.example.test",
            mcp_adapter=adapter,
            operation="list",
            ref=skill_gateway._software_ref(directory),
        )
    )
    source = next(item for item in listing["sources"] if item["scope"] == "software")
    assert [(item["path"], item["type"]) for item in source["results"]] == [
        ("repos/example/README.md", "file"),
        ("repos/example/docs", "directory"),
    ]

    directory_ref = next(
        item["ref"] for item in source["results"] if item["type"] == "directory"
    )
    read = json.loads(
        await skill_context_gateway(
            provider,
            ticket_id="PERF-MCP-SOFTWARE-REFS",
            agent_name="benchmark-agent",
            phase="benchmark",
            ssh=None,
            controller_host="controller.example.test",
            mcp_adapter=adapter,
            operation="read",
            ref=directory_ref,
        )
    )
    assert read["reason"] == "controller_path_is_directory"
    assert read["path_type"] == "directory"
    assert "operation='list'" in read["next_action"]

    search = json.loads(
        await skill_context_gateway(
            provider,
            ticket_id="PERF-MCP-SOFTWARE-REFS",
            agent_name="benchmark-agent",
            phase="benchmark",
            ssh=None,
            controller_host="controller.example.test",
            mcp_adapter=adapter,
            operation="search",
            query="device",
            from_ref=skill_gateway._software_ref(directory),
        )
    )
    source = next(item for item in search["sources"] if item["scope"] == "software")
    assert source["results"][0]["ref"] == skill_gateway._software_ref(
        "repos/example/README.md"
    )
    assert ("search_documentation", {"query": "device", "limit": 20}) in adapter.calls


@pytest.fixture
def installed_gateway(tmp_path, monkeypatch) -> dict:
    import paths
    from providers.skills.gateway import OrganizationSkillResolver

    monkeypatch.setattr(paths, "TICKET_DIR", tmp_path / "tickets")
    adapter = FakeCrucibleMCP()

    class InstalledControllerSSH:
        """Crucible is installed on the controller (probe exits 0)."""

        content = "installed guidance"

        async def run(self, host, command, timeout=30):
            from types import SimpleNamespace

            return SimpleNamespace(stdout=self.content, stderr="", exit_code=0)

    class Provider:
        organization_resolver = OrganizationSkillResolver.from_instance_config({})

        async def get_all_private_config(self, harness: str) -> dict:
            return {
                "execution": {"endpoint_type": "remotehosts"},
                "provisioning": {"install_target_path": "/opt/example"},
            }

    provider = Provider()
    return {
        "provider": provider,
        "ticket_id": "PERF-MCP-METADATA-REFS",
        "agent_name": "benchmark-agent",
        "phase": "benchmark",
        "ssh": InstalledControllerSSH(),
        "controller_host": "controller.example.test",
        "mcp_adapter": adapter,
    }


@pytest.mark.asyncio
async def test_bootstrap_controller_and_configuration_read_actions(
    installed_gateway, monkeypatch
) -> None:
    from agents.skill_gateway import skill_context_gateway
    from providers.workspace.manager import WorkspaceManager

    common = installed_gateway
    bootstrap = json.loads(
        await skill_context_gateway(
            **common, subject="harness/crucible", operation="bootstrap"
        )
    )
    manager = WorkspaceManager(
        ticket_id=common["ticket_id"],
        agent_name=common["agent_name"],
        phase=common["phase"],
    )

    async def read(action: dict, **paging: int) -> dict:
        assert action["tool"] == "get_skill_context"
        return json.loads(
            await skill_context_gateway(**common, **action["arguments"], **paging)
        )

    entry = next(
        doc
        for doc in bootstrap["documents"]
        if doc["scope"] == "software" and doc["ref"] in bootstrap["entrypoints"]
    )
    gateway_doc = (await read(entry["read_action"]))["document"]
    assert gateway_doc["source"] == "controller"
    assert gateway_doc["content"] == "installed guidance"

    view = next(
        view for view in bootstrap["configuration_views"] if view["name"] == "execution"
    )
    redirect = manager.read_document(view["ref"])
    assert redirect["read_action"] == view["read_action"]
    page = (await read(redirect["read_action"], max_bytes=20))["document"]
    assert page["role"] == "configuration-view"
    assert page["revision"] in view["ref"]
    end = (
        await read(
            view["read_action"], offset_bytes=page["next_offset_bytes"], max_bytes=20
        )
    )["document"]
    assert json.loads(page["content"] + end["content"]) == {
        "endpoint_type": "remotehosts"
    }
    assert end["next_offset_bytes"] is None

    bootstrap_org = common["provider"].organization_resolver.bootstrap
    monkeypatch.setattr(
        common["provider"].organization_resolver,
        "bootstrap",
        lambda subject: {**bootstrap_org(subject), "runtime_config_conflict": True},
    )
    conflict = json.loads(await skill_context_gateway(**common, operation="bootstrap"))
    assert conflict["configuration_views"] == []
    assert (await read(view["read_action"]))["reason"] == "configuration_view_denied"


@pytest.mark.asyncio
async def test_controller_read_action_refreshes_after_other_subject_bootstrap(
    installed_gateway: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agents import server_utils
    from agents.skill_gateway import skill_context_gateway

    controller_read = AsyncMock(
        wraps=server_utils._read_controller_document_ssh_with_alias
    )
    monkeypatch.setattr(
        server_utils, "_read_controller_document_ssh_with_alias", controller_read
    )
    ssh = installed_gateway["ssh"]

    async def bootstrap(subject: str) -> dict:
        ssh.content = f"guidance for {subject}"
        result = json.loads(
            await skill_context_gateway(
                **installed_gateway, subject=subject, operation="bootstrap"
            )
        )
        assert "workspace_read_action" not in json.dumps(result)
        return next(
            doc
            for doc in result["documents"]
            if doc["scope"] == "software" and doc["ref"] in result["entrypoints"]
        )

    alpha = await bootstrap("harness/alpha")
    action = alpha["read_action"]["arguments"]

    async def read_alpha() -> dict:
        result = json.loads(await skill_context_gateway(**installed_gateway, **action))
        return result["document"]

    controller_read.reset_mock()
    assert (await read_alpha())["content"] == "guidance for harness/alpha"
    controller_read.assert_not_awaited()

    await bootstrap("harness/beta")
    controller_read.reset_mock()
    ssh.content = "current guidance for harness/alpha"
    document = await read_alpha()
    assert document["content"] == ssh.content
    assert document["ref"] == alpha["ref"]
    assert "/harness/alpha/" in document["ref"]
    controller_read.assert_awaited_once()


@pytest.mark.asyncio
async def test_controller_read_refreshes_legacy_snapshot_once(
    installed_gateway: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agents.server_utils import BOOTSTRAP_LOGICAL_REF, controller_context_gateway
    from providers.workspace.manager import WorkspaceManager

    session = {
        key: installed_gateway[key] for key in ("ticket_id", "agent_name", "phase")
    }
    manager = WorkspaceManager(**session)
    path = BOOTSTRAP_LOGICAL_REF
    host = installed_gateway["controller_host"]
    provenance = {"controller": host, "path": path}
    saved = manager.save_source_snapshot(
        "controller", provenance, {path: "legacy guidance"}
    )
    manager.index_context_documents(
        [
            {
                "ref": path,
                "source": "controller",
                "authority": "effective",
                "provenance": provenance,
                "workspace_ref": saved["files"][path],
            }
        ]
    )

    ssh = installed_gateway["ssh"]
    controller_read = AsyncMock(wraps=ssh.run)
    monkeypatch.setattr(ssh, "run", controller_read)
    args = {
        **session,
        "controller_host": host,
        "ssh": ssh,
        "install_root": "/opt/example",
        "path": path,
    }
    legacy = json.loads(await controller_context_gateway(**args))
    assert legacy["document"]["content"] == "legacy guidance"
    controller_read.assert_not_awaited()
    for _ in range(2):
        result = json.loads(
            await controller_context_gateway(**args, subject="harness/example")
        )
        assert result["document"]["content"] == ssh.content
    controller_read.assert_awaited_once()
    assert manager.read_document(path)["provenance"] == {
        **provenance,
        "effective_source": "controller",
        "resolved_path": path,
        "subject": "harness/example",
    }


@pytest.mark.asyncio
async def test_legacy_software_ref_requires_bootstrap_for_originating_subject(
    installed_gateway,
) -> None:
    from agents.skill_gateway import skill_context_gateway
    from providers.workspace.manager import WorkspaceManager

    subject = "harness/example"
    bootstrap = json.loads(
        await skill_context_gateway(
            **installed_gateway, subject=subject, operation="bootstrap"
        )
    )
    entry = next(
        doc for doc in bootstrap["documents"] if doc["ref"] in bootstrap["entrypoints"]
    )
    manager = WorkspaceManager(
        ticket_id=installed_gateway["ticket_id"],
        agent_name=installed_gateway["agent_name"],
        phase=installed_gateway["phase"],
    )
    prefix = f"skill://software/controller/{subject}/"
    assert entry["ref"].startswith(prefix)
    legacy_ref = "skill://software/controller/harness/crucible/" + entry[
        "ref"
    ].removeprefix(prefix)
    for ref in (legacy_ref, entry["ref"]):
        redirect = manager.read_document(ref)
        assert redirect["error"] == "gateway_read_required"
        assert "read_action" not in redirect
        assert redirect["message"] == (
            "Re-run get_skill_context(operation='bootstrap') with the ticket's subject "
            "and use the returned read_action for this ref."
        )

    action = entry["read_action"]
    assert action["arguments"]["subject"] == subject
    read = json.loads(
        await skill_context_gateway(**installed_gateway, **action["arguments"])
    )
    assert read["document"]["content"] == "installed guidance"
    read = json.loads(
        await skill_context_gateway(
            **installed_gateway, subject=subject, operation="read", ref=legacy_ref
        )
    )
    assert read["document"]["content"] == "installed guidance"


@pytest.mark.asyncio
async def test_software_mcp_metadata_refs_stay_behind_skill_gateway(installed_gateway):
    import agents.skill_gateway as skill_gateway
    from agents.skill_gateway import skill_context_gateway

    common = {**installed_gateway, "subject": "harness/crucible"}
    adapter = common["mcp_adapter"]
    bootstrap = json.loads(await skill_context_gateway(**common, operation="bootstrap"))
    software_source = next(
        source for source in bootstrap["sources"] if source["scope"] == "software"
    )
    assert {item["ref"] for item in software_source["metadata_selectors"]} == {
        "endpoints",
        "tools",
        "tools/<name>",
        "benchmarks",
        "benchmark/<name>",
    }
    document_refs = {item["path"] for item in bootstrap["documents"]}
    assert {"endpoints", "tools", "benchmarks"} <= document_refs
    assert ("list_benchmarks", {}) not in adapter.calls

    result = json.loads(
        await skill_context_gateway(
            **common,
            operation="read",
            ref=skill_gateway._software_ref("benchmark/uperf"),
            max_bytes=4096,
        )
    )
    assert result["document"]["ref"] == skill_gateway._software_ref("benchmark/uperf")
    assert json.loads(result["document"]["content"])["name"] == "uperf"
    assert ("describe_benchmark", {"name": "uperf"}) in adapter.calls

    inventory = json.loads(
        await skill_context_gateway(
            **common,
            operation="read",
            ref=skill_gateway._software_ref("benchmarks"),
            max_bytes=4096,
        )
    )
    assert inventory["document"]["ref"] == skill_gateway._software_ref("benchmarks")
    assert json.loads(inventory["document"]["content"])["benchmarks"][0]["name"] == (
        "uperf"
    )
    assert ("list_benchmarks", {}) in adapter.calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("subject", "phase", "ref"),
    [
        ("harness/crucible", "triage", "tools/sysstat"),
        ("harness/example", "benchmark", "benchmark/iperf"),
        ("harness/crucible", "review", "unregistered/ref"),
        ("harness/crucible", "benchmark", "tools/.."),
        ("harness/crucible", "benchmark", "benchmark/../secrets"),
        ("harness/crucible", "benchmark", "tools/%2e%2e"),
        ("harness/crucible", "benchmark", "tools/password"),
        ("harness/crucible", "benchmark", "benchmark/password"),
        ("harness/crucible", "benchmark", "tools/mypassword"),
        ("harness/crucible", "benchmark", "tools/db-password-rotation"),
        ("harness/crucible", "benchmark", "tools/db-PassWord-rotation"),
        ("harness/crucible", "benchmark", "tools/" + "a" * 129),
    ],
)
async def test_selector_recovery_rejects_out_of_scope_refs(
    installed_gateway: dict,
    subject: str,
    phase: str,
    ref: str,
) -> None:
    from agents.skill_gateway import skill_context_gateway

    common = {**installed_gateway, "subject": subject, "phase": phase}
    result = json.loads(
        await skill_context_gateway(**common, operation="read", ref=ref)
    )
    assert result["reason"] == "invalid_ref"
    assert "next_action" not in result
    assert common["mcp_adapter"].calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ref",
    [
        "tools/key",
        "tools/mykey",
        "tools/KEY",
        "tools/MyKey",
        "tools/ApiKey",
        "tools/api_key",
        "tools/API_KEY",
        "tools/apikey",
        "tools/api-key",
        "tools/Api-Key",
        "benchmark/key",
        "tools/secret",
        "benchmark/secret",
        "benchmark/Secret",
        "tools/prod.env",
        "tools/Prod.ENV",
        "tools/.env",
        "tools/secrets.env",
        "tools/env",
        "tools/Env",
    ],
)
async def test_secret_selector_is_rejected_before_discovery(
    installed_gateway: dict, ref: str
) -> None:
    from agents.skill_gateway import skill_context_gateway

    result = json.loads(
        await skill_context_gateway(
            **installed_gateway, subject="harness/crucible", operation="read", ref=ref
        )
    )
    assert result["reason"] == "invalid_ref"
    assert "next_action" not in result
    assert installed_gateway["mcp_adapter"].calls == []


@pytest.mark.asyncio
async def test_selector_recovery_budget_and_unavailable_metadata(
    installed_gateway: dict,
) -> None:
    from agents.skill_gateway import skill_context_gateway

    common = {**installed_gateway, "mcp_adapter": None}
    for budget in (4, 128, 512):
        response = await skill_context_gateway(
            **common,
            subject="harness/crucible",
            operation="read",
            ref="tools/sysstat",
            max_bytes=budget,
        )
        assert len(response.encode()) <= budget
    error = json.loads(response)
    discovery = json.loads(
        await skill_context_gateway(
            **common,
            **error["next_action"]["arguments"],
        )
    )
    controller = next(
        item for item in discovery["sources"] if item["source"] == "controller"
    )
    assert controller["metadata_selectors"] == []
    assert all(item.get("path") != "tools/sysstat" for item in discovery["documents"])


@pytest.mark.asyncio
async def test_selector_discovery_respects_required_organization(
    installed_gateway: dict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agents.skill_gateway import skill_context_gateway

    resolver = installed_gateway["provider"].organization_resolver
    monkeypatch.setattr(
        resolver,
        "bootstrap",
        lambda subject: {"status": "unavailable", "required": True},
    )
    for operation in ("read", "bootstrap"):
        result = json.loads(
            await skill_context_gateway(
                **installed_gateway,
                operation=operation,
                subject="harness/crucible",
                ref="tools/sysstat",
            )
        )
        assert result["reason"] == "organization_unavailable"
        assert "documents" not in result
        assert "next_action" not in result
    assert installed_gateway["mcp_adapter"].calls == []


class TestMvParamsRoleContract:
    """#1432: paired run files must carry role-scoped mv-params.

    agentic-perf policy for generated run files: rickshaw defaults a
    roleless parameter to the client engine, so a server-intent
    parameter silently misroutes. Per-benchmark pairing, no per-set
    client/server coverage rule (upstream CI accepts all-client
    paired files)."""

    @staticmethod
    def _paired_run_file(params):
        return {
            "tags": {},
            "endpoints": [
                {"host": "10.0.0.1", "engines": ["client"]},
                {"host": "10.0.0.2", "engines": ["server"]},
            ],
            "benchmarks": [
                {"name": "uperf", "mv-params": {"sets": [{"params": params}]}}
            ],
        }

    def test_roleless_params_in_paired_run_file_are_rejected(self):
        from providers.skills.crucible import crucible_runfile_contract_errors

        run_file = self._paired_run_file([{"arg": "ifname", "vals": ["eth0"]}])
        errors = crucible_runfile_contract_errors(run_file)
        assert len(errors) == 1
        assert "ifname" in errors[0]
        assert "agentic-perf requires" in errors[0]
        assert "role=client" in errors[0]

    def test_invalid_role_value_is_rejected(self):
        from providers.skills.crucible import crucible_runfile_contract_errors

        run_file = self._paired_run_file(
            [{"arg": "ifname", "vals": ["eth0"], "role": "controller"}]
        )
        errors = crucible_runfile_contract_errors(run_file)
        assert len(errors) == 1
        assert "ifname" in errors[0]

    def test_client_and_server_roles_pass(self):
        from providers.skills.crucible import crucible_runfile_contract_errors

        run_file = self._paired_run_file(
            [
                {"arg": "ifname", "vals": ["eth0"], "role": "server"},
                {"arg": "seconds", "vals": ["30"], "role": "client"},
            ]
        )
        assert crucible_runfile_contract_errors(run_file) == []

    def test_role_all_passes(self):
        from providers.skills.crucible import crucible_runfile_contract_errors

        run_file = self._paired_run_file(
            [{"arg": "seconds", "vals": ["30"], "role": "all"}]
        )
        assert crucible_runfile_contract_errors(run_file) == []

    def test_client_only_params_pass(self):
        """#1433 review: rickshaw accepts paired run files whose params
        are all client-role (upstream CI: cyclictest/oslat.remotehosts.json)
        — no per-set client/server coverage is demanded."""
        from providers.skills.crucible import crucible_runfile_contract_errors

        run_file = self._paired_run_file(
            [
                {"arg": "ifname", "vals": ["eth0"], "role": "client"},
                {"arg": "seconds", "vals": ["30"], "role": "client"},
            ]
        )
        assert crucible_runfile_contract_errors(run_file) == []

    def test_non_dict_param_entry_is_an_error_not_a_crash(self):
        """#1433 review: a string params entry must return a structured
        error, never raise AttributeError."""
        from providers.skills.crucible import crucible_runfile_contract_errors

        run_file = self._paired_run_file(["ifname"])
        errors = crucible_runfile_contract_errors(run_file)
        assert len(errors) == 1
        assert "non-object entries" in errors[0]

    def test_string_params_value_is_an_error_not_a_crash(self):
        from providers.skills.crucible import crucible_runfile_contract_errors

        run_file = {
            "tags": {},
            "endpoints": [
                {"engines": ["client"]},
                {"engines": ["server"]},
            ],
            "benchmarks": [
                {
                    "name": "uperf",
                    "mv-params": {"sets": [{"params": "ifname"}]},
                }
            ],
        }
        errors = crucible_runfile_contract_errors(run_file)
        assert len(errors) == 1
        assert "'params' must be an array" in errors[0]

    def test_array_form_mv_params_are_validated(self):
        """#1433 review: a bare array of parameters must not bypass
        validation."""
        from providers.skills.crucible import crucible_runfile_contract_errors

        run_file = {
            "tags": {},
            "endpoints": [
                {"engines": ["client"]},
                {"engines": ["server"]},
            ],
            "benchmarks": [
                {
                    "name": "uperf",
                    "mv-params": [{"arg": "ifname", "vals": ["eth0"]}],
                }
            ],
        }
        errors = crucible_runfile_contract_errors(run_file)
        assert len(errors) == 1
        assert "ifname" in errors[0]

    def test_array_form_mv_params_with_roles_pass(self):
        from providers.skills.crucible import crucible_runfile_contract_errors

        run_file = {
            "tags": {},
            "endpoints": [
                {"engines": ["client"]},
                {"engines": ["server"]},
            ],
            "benchmarks": [
                {
                    "name": "uperf",
                    "mv-params": [
                        {"arg": "ifname", "vals": ["eth0"], "role": "client"}
                    ],
                }
            ],
        }
        assert crucible_runfile_contract_errors(run_file) == []

    def test_pairing_is_per_benchmark(self):
        """#1433 review: a single-role benchmark in a paired run file
        must not inherit the paired benchmark's role rules — including
        when it carries its own endpoints."""
        from providers.skills.crucible import crucible_runfile_contract_errors

        run_file = {
            "tags": {},
            "endpoints": [
                {"engines": ["client"]},
                {"engines": ["server"]},
            ],
            "benchmarks": [
                {
                    "name": "uperf",
                    "mv-params": {
                        "sets": [
                            {
                                "params": [
                                    {
                                        "arg": "ifname",
                                        "vals": ["eth0"],
                                        "role": "client",
                                    }
                                ]
                            }
                        ]
                    },
                },
                {
                    "name": "sleep",
                    # Own single-role endpoints: not paired, roleless ok.
                    "endpoints": [{"engines": ["client"]}],
                    "mv-params": {
                        "sets": [{"params": [{"arg": "seconds", "vals": ["30"]}]}]
                    },
                },
            ],
        }
        assert crucible_runfile_contract_errors(run_file) == []

    def test_benchmark_level_endpoints_can_pair(self):
        from providers.skills.crucible import crucible_runfile_contract_errors

        run_file = {
            "tags": {},
            "endpoints": [{"engines": ["client"]}],
            "benchmarks": [
                {
                    "name": "uperf",
                    # Own paired endpoints: role rules apply here.
                    "endpoints": [
                        {"engines": ["client"]},
                        {"engines": ["server"]},
                    ],
                    "mv-params": {
                        "sets": [{"params": [{"arg": "ifname", "vals": ["eth0"]}]}]
                    },
                }
            ],
        }
        errors = crucible_runfile_contract_errors(run_file)
        assert len(errors) == 1
        assert "ifname" in errors[0]

    def test_uppercase_engine_roles_still_pair(self):
        """#1433 review: engine roles are lowercased like param roles."""
        from providers.skills.crucible import crucible_runfile_contract_errors

        run_file = {
            "tags": {},
            "endpoints": [
                {"engines": ["CLIENT"]},
                {"engines": ["Server"]},
            ],
            "benchmarks": [
                {
                    "name": "uperf",
                    "mv-params": {
                        "sets": [{"params": [{"arg": "ifname", "vals": ["eth0"]}]}]
                    },
                }
            ],
        }
        errors = crucible_runfile_contract_errors(run_file)
        assert len(errors) == 1
        assert "ifname" in errors[0]

    def test_include_as_list_of_groups(self):
        """#1433 review: include may name several global-options groups."""
        from providers.skills.crucible import crucible_runfile_contract_errors

        run_file = {
            "tags": {},
            "endpoints": [
                {"engines": ["client"]},
                {"engines": ["server"]},
            ],
            "benchmarks": [
                {
                    "name": "uperf",
                    "mv-params": {
                        "global-options": [
                            {
                                "name": "sizes",
                                "params": [
                                    {"arg": "wsize", "vals": ["64"], "role": "all"}
                                ],
                            },
                            {
                                "name": "times",
                                "params": [
                                    {"arg": "seconds", "vals": ["30"], "role": "all"}
                                ],
                            },
                        ],
                        "sets": [{"include": ["sizes", "times"]}],
                    },
                }
            ],
        }
        assert crucible_runfile_contract_errors(run_file) == []

    def test_single_role_benchmark_does_not_require_roles(self):
        """Controller-local / single-role benchmarks (e.g. sleep) may carry
        roleless mv-params — there is no peer binding to lose."""
        from providers.skills.crucible import crucible_runfile_contract_errors

        run_file = {
            "tags": {},
            "endpoints": [{"host": "10.0.0.1", "engines": ["client"]}],
            "benchmarks": [
                {
                    "name": "sleep",
                    "mv-params": {
                        "sets": [{"params": [{"arg": "seconds", "vals": ["30"]}]}]
                    },
                }
            ],
        }
        assert crucible_runfile_contract_errors(run_file) == []

    def test_run_file_without_endpoints_does_not_require_roles(self):
        from providers.skills.crucible import crucible_runfile_contract_errors

        run_file = {
            "tags": {},
            "benchmarks": [
                {
                    "name": "sleep",
                    "mv-params": {
                        "sets": [{"params": [{"arg": "seconds", "vals": ["30"]}]}]
                    },
                }
            ],
        }
        assert crucible_runfile_contract_errors(run_file) == []

    @staticmethod
    def _remotehosts_run_file(params):
        # The shape this provider actually generates for remotehost
        # endpoints: engines live under remotes[].engines as objects.
        return {
            "tags": {},
            "endpoints": [
                {
                    "type": "remotehosts",
                    "settings": {"user": "root", "userenv": "default"},
                    "remotes": [
                        {
                            "engines": [{"role": "client", "ids": [1]}],
                            "config": {"host": "10.0.0.1", "settings": {}},
                        },
                        {
                            "engines": [{"role": "server", "ids": [1]}],
                            "config": {"host": "10.0.0.2", "settings": {}},
                        },
                    ],
                }
            ],
            "benchmarks": [
                {"name": "uperf", "mv-params": {"sets": [{"params": params}]}}
            ],
        }

    def test_remotehosts_endpoint_shape_is_recognized_as_paired(self):
        from providers.skills.crucible import crucible_runfile_contract_errors

        # Generated remotehost run files must be treated as paired, so
        # roleless parameters in them are rejected (#1432 review finding).
        run_file = self._remotehosts_run_file([{"arg": "ifname", "vals": ["eth0"]}])
        errors = crucible_runfile_contract_errors(run_file)
        assert len(errors) == 1
        assert "ifname" in errors[0]

    def test_kube_endpoint_shape_is_recognized_as_paired(self):
        from providers.skills.crucible import crucible_runfile_contract_errors

        run_file = {
            "tags": {},
            "endpoints": [
                {
                    "type": "kube",
                    "host": "kube.example",
                    "engines": {"client": "1", "server": "1"},
                }
            ],
            "benchmarks": [
                {
                    "name": "uperf",
                    "mv-params": {
                        "sets": [{"params": [{"arg": "ifname", "vals": ["eth0"]}]}]
                    },
                }
            ],
        }
        errors = crucible_runfile_contract_errors(run_file)
        assert len(errors) == 1
        assert "ifname" in errors[0]

    def test_included_global_options_are_checked(self):
        from providers.skills.crucible import crucible_runfile_contract_errors

        # A set that only includes a global-options group still executes
        # the group's parameters; roleless ones there must be caught.
        run_file = self._paired_run_file([])
        run_file["benchmarks"][0]["mv-params"] = {
            "global-options": [
                {
                    "name": "global",
                    "params": [{"arg": "ifname", "vals": ["eth0"]}],
                }
            ],
            "sets": [{"include": "global", "params": []}],
        }
        errors = crucible_runfile_contract_errors(run_file)
        assert len(errors) == 1
        assert "ifname" in errors[0]

    def test_included_global_options_roleless_is_rejected(self):
        from providers.skills.crucible import crucible_runfile_contract_errors

        # A roleless global included by a set is part of the effective
        # parameter set: same roleless rejection as inline params.
        run_file = self._paired_run_file([])
        run_file["benchmarks"][0]["mv-params"] = {
            "global-options": [
                {
                    "name": "global",
                    "params": [{"arg": "ifname", "vals": ["eth0"]}],
                }
            ],
            "sets": [{"include": "global", "params": []}],
        }
        errors = crucible_runfile_contract_errors(run_file)
        assert len(errors) == 1
        assert "ifname" in errors[0]

    def test_included_client_only_globals_pass(self):
        """#1433 review: client-only included globals are valid (no
        per-set coverage rule)."""
        from providers.skills.crucible import crucible_runfile_contract_errors

        run_file = self._paired_run_file([])
        run_file["benchmarks"][0]["mv-params"] = {
            "global-options": [
                {
                    "name": "global",
                    "params": [{"arg": "ifname", "vals": ["eth0"], "role": "client"}],
                }
            ],
            "sets": [{"include": "global", "params": []}],
        }
        assert crucible_runfile_contract_errors(run_file) == []
