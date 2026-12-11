"""#1422: controller document reads work from the installed tree over SSH,
with MCP as an additive channel rather than a requirement."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

import agents.server_utils as server_utils
from agents.server_utils import controller_context_gateway

# macOS realpath lacks -e; the remote contract is coreutils realpath, so
# local functional tests run the generated scripts against a shim that
# implements the -e semantics.
_REALPATH_SHIM = """#!/bin/bash
args=()
for a in "$@"; do
  case "$a" in
    -e|-q|--) ;;
    *) args+=("$a") ;;
  esac
done
for p in "${args[@]}"; do
  if [ -e "$p" ]; then
    # Resolve the leaf component too: coreutils "realpath -e" resolves a
    # symlink at the leaf, which the exclusion guard relies on.
    readlink -f -- "$p" || exit 1
  else
    echo "$p: No such file or directory" >&2
    exit 1
  fi
done
"""


class ShimSSH:
    """Executes the generated controller scripts against a local tree."""

    def __init__(self, root: Path, tmp_path: Path) -> None:
        self.root = root
        shim_dir = tmp_path / "shim"
        shim_dir.mkdir(exist_ok=True)
        shim = shim_dir / "realpath"
        shim.write_text(_REALPATH_SHIM)
        shim.chmod(0o755)
        self.env = dict(os.environ, PATH=f"{shim_dir}:{os.environ['PATH']}")
        self.commands: list[str] = []

    async def run(self, host, command, timeout=30, **kwargs):
        self.commands.append(command)
        result = subprocess.run(
            ["bash", "-c", command],
            capture_output=True,
            text=True,
            env=self.env,
        )
        return SimpleNamespace(
            stdout=result.stdout,
            stderr=result.stderr,
            exit_code=result.returncode,
        )


@pytest.fixture
def controller_tree(tmp_path):
    root = tmp_path / "opt" / "crucible"
    root.mkdir(parents=True)
    (root / "AGENTS.md").write_text("# controller guide\n" + "x" * 100)
    (root / "docs").mkdir()
    (root / "docs" / "run.md").write_text("# run\n")
    (root / "secrets").mkdir()
    (root / "secrets" / "token.txt").write_text("secret")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("[core]")
    (root / "escape").symlink_to("/etc")
    return root


def _ssh(controller_tree, tmp_path):
    return ShimSSH(controller_tree, tmp_path)


def _force_controller_present(monkeypatch):
    """Make the crucible-install probe deterministic regardless of host."""

    async def _present(*_args, **_kwargs):
        return "present"

    monkeypatch.setattr("agents.skill_gateway._controller_install_state", _present)


@pytest.mark.asyncio
async def test_read_with_mcp_disabled(controller_tree, tmp_path):
    """The incident: AGENTS.md exists on the controller but is not among
    the MCP resources — the read must still work."""
    result = json.loads(
        await controller_context_gateway(
            ssh=_ssh(controller_tree, tmp_path),
            controller_host="controller",
            mcp_adapter=None,
            install_root=str(controller_tree),
            ticket_id="PERF-1422B",
            agent_name="benchmark",
            phase="benchmark",
            operation="read",
            path="AGENTS.md",
        )
    )
    assert result["found"] is True
    assert "controller guide" in result["document"]["content"]


@pytest.mark.asyncio
async def test_mcp_failure_falls_back_to_host(controller_tree, tmp_path):
    class FailingAdapter:
        async def read_resource(self, uri):
            raise RuntimeError("resource not exposed")

        async def list_resources(self):
            return []

    result = json.loads(
        await controller_context_gateway(
            ssh=_ssh(controller_tree, tmp_path),
            controller_host="controller",
            mcp_adapter=FailingAdapter(),
            install_root=str(controller_tree),
            ticket_id="PERF-1422B",
            agent_name="benchmark",
            phase="benchmark",
            operation="read",
            path="AGENTS.md",
        )
    )
    assert result["found"] is True
    assert result.get("reason") != "controller_transport_error"


@pytest.mark.asyncio
async def test_path_outside_root_is_rejected(controller_tree, tmp_path):
    """`..` pointers are rejected by the client-side path validator before
    any controller contact; the symlink-escape test covers confinement of
    otherwise-valid pointers."""
    result = json.loads(
        await controller_context_gateway(
            ssh=_ssh(controller_tree, tmp_path),
            controller_host="controller",
            mcp_adapter=None,
            install_root=str(controller_tree),
            ticket_id="PERF-1422A",
            agent_name="benchmark",
            phase="benchmark",
            operation="read",
            path="../etc/passwd",
        )
    )
    assert result["found"] is False
    assert result["reason"] == "invalid_controller_path"
    assert not any("/etc/passwd" in c for c in _ssh(controller_tree, tmp_path).commands)


@pytest.mark.asyncio
async def test_ssh_reader_excludes_secret_paths(controller_tree, tmp_path):
    """The shell-level exclusion guard (exit 27) fires for paths the
    client-side validator cannot see (e.g. .git internals of a linked
    tree)."""
    ssh = _ssh(controller_tree, tmp_path)
    result = await server_utils._read_controller_document_ssh(
        ssh, "controller", str(controller_tree), ".git/config"
    )
    assert result.exit_code == 27


@pytest.mark.asyncio
async def test_symlink_escape_is_confined(controller_tree, tmp_path):
    result = json.loads(
        await controller_context_gateway(
            ssh=_ssh(controller_tree, tmp_path),
            controller_host="controller",
            mcp_adapter=None,
            install_root=str(controller_tree),
            ticket_id="PERF-1422B",
            agent_name="benchmark",
            phase="benchmark",
            operation="read",
            path="escape/passwd",
        )
    )
    assert result["found"] is False
    assert result["reason"] == "controller_path_outside_root"


@pytest.mark.asyncio
async def test_missing_file_is_not_found(controller_tree, tmp_path):
    result = json.loads(
        await controller_context_gateway(
            ssh=_ssh(controller_tree, tmp_path),
            controller_host="controller",
            mcp_adapter=None,
            install_root=str(controller_tree),
            ticket_id="PERF-1422B",
            agent_name="benchmark",
            phase="benchmark",
            operation="read",
            path="nope.md",
        )
    )
    assert result["found"] is False
    assert result["reason"] == "controller_document_not_found"


@pytest.mark.asyncio
async def test_directory_read_reports_is_directory(controller_tree, tmp_path):
    result = json.loads(
        await controller_context_gateway(
            ssh=_ssh(controller_tree, tmp_path),
            controller_host="controller",
            mcp_adapter=None,
            install_root=str(controller_tree),
            ticket_id="PERF-1422B",
            agent_name="benchmark",
            phase="benchmark",
            operation="read",
            path="docs",
        )
    )
    assert result["found"] is False
    assert result["reason"] == "controller_path_is_directory"


@pytest.mark.asyncio
async def test_list_over_ssh(controller_tree, tmp_path):
    result = json.loads(
        await controller_context_gateway(
            ssh=_ssh(controller_tree, tmp_path),
            controller_host="controller",
            mcp_adapter=None,
            install_root=str(controller_tree),
            ticket_id="PERF-1422B",
            agent_name="benchmark",
            phase="benchmark",
            operation="list",
            path="",
        )
    )
    assert result["found"] is True
    paths = {entry["path"] for entry in result["results"]}
    assert "AGENTS.md" in paths
    assert "docs" in paths
    # Excluded paths never appear in listings.
    assert "secrets" not in paths


@pytest.mark.asyncio
async def test_metadata_selectors_still_require_mcp(controller_tree, tmp_path):
    """endpoints/tools/benchmarks are structured MCP metadata, not files."""
    result = json.loads(
        await controller_context_gateway(
            ssh=_ssh(controller_tree, tmp_path),
            controller_host="controller",
            mcp_adapter=None,
            install_root=str(controller_tree),
            ticket_id="PERF-1422B",
            agent_name="benchmark",
            phase="benchmark",
            operation="read",
            path="endpoints",
        )
    )
    assert result["found"] is False
    assert result["reason"] == "controller_metadata_unavailable"


@pytest.mark.asyncio
async def test_install_root_resolution_is_provider_owned():
    """Non-crucible harnesses get a controller source only through their
    provider-configured install root — never by guessing /opt/<name>."""
    from agents.skill_gateway import _controller_install_root

    class Provider:
        async def get_all_private_config(self, harness):
            if harness == "kube-burner":
                return {"provisioning": {"install_target_path": "/opt/kb"}}
            return {}

    assert (
        await _controller_install_root(Provider(), "harness/kube-burner") == "/opt/kb"
    )
    # No configured root: no controller source.
    assert await _controller_install_root(Provider(), "harness/k8s-netperf") == ""
    # Crucible resolves through the controller contract (CRUCIBLE_HOME).
    assert (
        await _controller_install_root(Provider(), "harness/crucible")
        == "/opt/crucible"
    )
    # Non-harness subjects never resolve a root.
    assert await _controller_install_root(Provider(), "platform/kernel") == ""


@pytest.mark.asyncio
async def test_no_adapter_and_no_root_is_unsupported(tmp_path):
    result = json.loads(
        await controller_context_gateway(
            ssh=None,
            controller_host="controller",
            mcp_adapter=None,
            ticket_id="PERF-1422Z",
            agent_name="benchmark",
            phase="benchmark",
            operation="read",
            path="AGENTS.md",
        )
    )
    assert result["found"] is False
    assert result["reason"] == "unsupported_controller"


@pytest.mark.asyncio
async def test_security_verdict_is_final_over_mcp(controller_tree, tmp_path):
    """A host confinement or exclusion verdict must not be overridden by an
    MCP resource exposed under an alias — MCP is only a fallback when the
    host read itself could not classify the path."""
    ssh = _ssh(controller_tree, tmp_path)

    class ServingMCP:
        async def read_resource(self, uri):
            return json.dumps({"contents": [{"text": "leaked"}]})

    result = json.loads(
        await controller_context_gateway(
            ssh=ssh,
            controller_host="controller",
            mcp_adapter=ServingMCP(),
            install_root=str(controller_tree),
            ticket_id="PERF-1422K",
            agent_name="benchmark",
            phase="benchmark",
            operation="read",
            path="escape/passwd",
        )
    )
    assert result["found"] is False
    assert result["reason"] == "controller_path_outside_root"


@pytest.mark.asyncio
async def test_transport_failure_falls_back_to_mcp(controller_tree, tmp_path):
    """When the host read cannot classify the path (transport failure), MCP
    still serves the read."""
    ssh = _ssh(controller_tree, tmp_path)

    async def fail_all(self, host, command, timeout=30, **kwargs):
        return SimpleNamespace(stdout="", stderr="connection refused", exit_code=255)

    ssh.run = fail_all  # type: ignore[method-assign]

    class ServingMCP:
        async def read_resource(self, uri):
            return json.dumps({"contents": [{"text": "# from mcp\n" + "y" * 20}]})

    result = json.loads(
        await controller_context_gateway(
            ssh=ssh,
            controller_host="controller",
            mcp_adapter=ServingMCP(),
            install_root=str(controller_tree),
            ticket_id="PERF-1422L",
            agent_name="benchmark",
            phase="benchmark",
            operation="read",
            path="AGENTS.md",
        )
    )
    assert result["found"] is True


@pytest.mark.asyncio
async def test_secrets_descendants_via_symlink_alias_are_excluded(
    controller_tree, tmp_path
):
    """A benign-looking in-root symlink pointing at an excluded directory
    must not expose the directory's contents: exclusions apply to
    descendants, not just the directory itself."""
    (controller_tree / "docs" / "private").symlink_to("../secrets")
    (controller_tree / "secrets" / "notes.txt").write_text("secret notes")

    result = json.loads(
        await controller_context_gateway(
            ssh=_ssh(controller_tree, tmp_path),
            controller_host="controller",
            mcp_adapter=None,
            install_root=str(controller_tree),
            ticket_id="PERF-1422M",
            agent_name="benchmark",
            phase="benchmark",
            operation="read",
            path="docs/private/notes.txt",
        )
    )
    assert result["found"] is False
    assert result["reason"] == "controller_path_excluded"


@pytest.mark.asyncio
async def test_dotenv_alias_is_excluded(controller_tree, tmp_path):
    """``.env`` is not caught by the token/password patterns, and a benign
    in-root symlink must not turn it into a readable document."""
    (controller_tree / ".env").write_text("API_TOKEN=secret")
    (controller_tree / "docs" / "env-link").symlink_to("../.env")

    result = json.loads(
        await controller_context_gateway(
            ssh=_ssh(controller_tree, tmp_path),
            controller_host="controller",
            mcp_adapter=None,
            install_root=str(controller_tree),
            ticket_id="PERF-1422N",
            agent_name="benchmark",
            phase="benchmark",
            operation="read",
            path="docs/env-link",
        )
    )
    assert result["found"] is False
    assert result["reason"] == "controller_path_excluded"


@pytest.mark.asyncio
async def test_ssh_key_files_are_excluded(controller_tree, tmp_path):
    """Private keys at the install root are never served.

    The ref validator rejects the bare name before any SSH call, so the
    reason is ``invalid_controller_path``; the shell exclusion list also
    carries the same patterns for aliased reads.
    """
    (controller_tree / "id_rsa").write_text("PRIVATE KEY")

    result = json.loads(
        await controller_context_gateway(
            ssh=_ssh(controller_tree, tmp_path),
            controller_host="controller",
            mcp_adapter=None,
            install_root=str(controller_tree),
            ticket_id="PERF-1422P",
            agent_name="benchmark",
            phase="benchmark",
            operation="read",
            path="id_rsa",
        )
    )
    assert result["found"] is False
    assert result["reason"] in {
        "controller_path_excluded",
        "invalid_controller_path",
    }


@pytest.mark.asyncio
async def test_skill_gateway_serves_crucible_documents_from_host(
    controller_tree, tmp_path, monkeypatch
):
    """Integration: the model-facing skill_context_gateway path resolves
    crucible's controller root (CRUCIBLE_HOME) and serves installed
    documents with no MCP adapter at all."""
    monkeypatch.setenv("CRUCIBLE_HOME", str(controller_tree))

    from providers.skills.gateway import OrganizationSkillResolver

    class Provider:
        organization_resolver = OrganizationSkillResolver.from_instance_config({})

    from agents.skill_gateway import skill_context_gateway

    result = json.loads(
        await skill_context_gateway(
            Provider(),
            ssh=_ssh(controller_tree, tmp_path),
            controller_host="controller",
            ticket_id="PERF-1422N",
            agent_name="benchmark",
            phase="benchmark",
            subject="harness/crucible",
            operation="read",
            ref="skill://software/controller/harness/crucible/AGENTS.md",
        )
    )
    assert result["found"] is True
    content = json.dumps(result)
    assert "controller guide" in content


@pytest.mark.asyncio
async def test_skill_gateway_reads_bare_controller_path(
    controller_tree, tmp_path, monkeypatch
):
    """#1591: a controller path is a first-class read origin, no ref needed."""
    monkeypatch.setenv("CRUCIBLE_HOME", str(controller_tree))

    from providers.skills.gateway import OrganizationSkillResolver

    class Provider:
        organization_resolver = OrganizationSkillResolver.from_instance_config({})

    from agents.skill_gateway import skill_context_gateway

    result = json.loads(
        await skill_context_gateway(
            Provider(),
            ssh=_ssh(controller_tree, tmp_path),
            controller_host="controller",
            ticket_id="PERF-1591R",
            agent_name="benchmark",
            phase="benchmark",
            subject="harness/crucible",
            operation="read",
            path="docs/run.md",
        )
    )
    assert result["found"] is True
    assert result["document"]["status"] == "ok"
    assert "# run" in result["document"]["content"]


@pytest.mark.asyncio
async def test_gateway_read_redacts_registered_secret(controller_tree, tmp_path):
    """The gateway read path applies ticket-scoped registered-secret redaction."""
    from providers.redaction import get_shared_redactor

    ticket_id = "PERF-GWSECRET"
    secret = "unittest-gateway-secret-abc123"
    get_shared_redactor().register(ticket_id, "unittest-secret", secret)
    secret_doc = controller_tree / "docs" / "secret-note.md"
    secret_doc.write_text(f"# note\n{secret}\n")

    result = json.loads(
        await controller_context_gateway(
            ssh=_ssh(controller_tree, tmp_path),
            controller_host="controller",
            mcp_adapter=None,
            install_root=str(controller_tree),
            ticket_id=ticket_id,
            agent_name="benchmark",
            phase="benchmark",
            operation="read",
            path="docs/secret-note.md",
        )
    )
    assert result["found"] is True
    assert secret not in json.dumps(result)


@pytest.mark.asyncio
async def test_gateway_searches_with_symlinked_install_root(tmp_path, monkeypatch):
    _force_controller_present(monkeypatch)
    """A symlinked CRUCIBLE_HOME still yields correct relative refs."""
    real = tmp_path / "realroot"
    real.mkdir()
    (real / "docs").mkdir()
    (real / "docs" / "run.md").write_text("# run\n")
    link = tmp_path / "linkroot"
    link.symlink_to(real)
    monkeypatch.setenv("CRUCIBLE_HOME", str(link))

    from providers.skills.gateway import OrganizationSkillResolver

    class Provider:
        organization_resolver = OrganizationSkillResolver.from_instance_config({})

    from agents.skill_gateway import skill_context_gateway

    result = json.loads(
        await skill_context_gateway(
            Provider(),
            ssh=_ssh(link, tmp_path),
            controller_host="controller",
            ticket_id="PERF-SYMLINK",
            agent_name="benchmark",
            phase="benchmark",
            subject="harness/crucible",
            operation="search",
            query="run",
            path="docs",
        )
    )
    assert result["found"] is True
    controller = [s for s in result["sources"] if s.get("source") == "controller"]
    assert controller and controller[0]["results"]
    assert any(
        (item.get("path") or item.get("ref") or "").endswith("docs/run.md")
        for item in controller[0]["results"]
    )


@pytest.mark.asyncio
async def test_gateway_searches_with_relative_install_root(tmp_path, monkeypatch):
    _force_controller_present(monkeypatch)
    """A relative CRUCIBLE_HOME still yields correct relative refs."""
    real = tmp_path / "relroot"
    real.mkdir()
    (real / "docs").mkdir()
    (real / "docs" / "run.md").write_text("# run\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CRUCIBLE_HOME", "relroot")

    from providers.skills.gateway import OrganizationSkillResolver

    class Provider:
        organization_resolver = OrganizationSkillResolver.from_instance_config({})

    from agents.skill_gateway import skill_context_gateway

    result = json.loads(
        await skill_context_gateway(
            Provider(),
            ssh=_ssh(real, tmp_path),
            controller_host="controller",
            ticket_id="PERF-RELROOT",
            agent_name="benchmark",
            phase="benchmark",
            subject="harness/crucible",
            operation="search",
            query="run",
            path="docs",
        )
    )
    assert result["found"] is True


@pytest.mark.asyncio
async def test_gateway_searches_with_absolute_path_under_custom_root(
    tmp_path, monkeypatch
):
    _force_controller_present(monkeypatch)
    """In-root absolute search scope works with a non-default CRUCIBLE_HOME."""
    real = tmp_path / "customroot"
    real.mkdir()
    (real / "docs").mkdir()
    (real / "docs" / "run.md").write_text("# run\n")
    monkeypatch.setenv("CRUCIBLE_HOME", str(real))

    from providers.skills.gateway import OrganizationSkillResolver

    class Provider:
        organization_resolver = OrganizationSkillResolver.from_instance_config({})

    from agents.skill_gateway import skill_context_gateway

    result = json.loads(
        await skill_context_gateway(
            Provider(),
            ssh=_ssh(real, tmp_path),
            controller_host="controller",
            ticket_id="PERF-ABSROOT",
            agent_name="benchmark",
            phase="benchmark",
            subject="harness/crucible",
            operation="search",
            query="run",
            path=str(real / "docs"),
        )
    )
    assert result["found"] is True


@pytest.mark.asyncio
async def test_skill_gateway_lists_bare_controller_directory(
    controller_tree, tmp_path, monkeypatch
):
    """#1591: a controller directory path is a first-class list origin."""
    monkeypatch.setenv("CRUCIBLE_HOME", str(controller_tree))

    from providers.skills.gateway import OrganizationSkillResolver

    class Provider:
        organization_resolver = OrganizationSkillResolver.from_instance_config({})

    from agents.skill_gateway import skill_context_gateway

    result = json.loads(
        await skill_context_gateway(
            Provider(),
            ssh=_ssh(controller_tree, tmp_path),
            controller_host="controller",
            ticket_id="PERF-1591L",
            agent_name="benchmark",
            phase="benchmark",
            subject="harness/crucible",
            operation="list",
            path="docs",
        )
    )
    assert result["found"] is True
    controller = [s for s in result["sources"] if s.get("source") == "controller"]
    assert controller and controller[0]["results"]


@pytest.mark.asyncio
async def test_skill_gateway_searches_bare_controller_directory(
    controller_tree, tmp_path, monkeypatch
):
    _force_controller_present(monkeypatch)
    """#1591: search runs over the controller tree, not only MCP resources."""
    monkeypatch.setenv("CRUCIBLE_HOME", str(controller_tree))

    from providers.skills.gateway import OrganizationSkillResolver

    class Provider:
        organization_resolver = OrganizationSkillResolver.from_instance_config({})

    from agents.skill_gateway import skill_context_gateway

    result = json.loads(
        await skill_context_gateway(
            Provider(),
            ssh=_ssh(controller_tree, tmp_path),
            controller_host="controller",
            ticket_id="PERF-1591S",
            agent_name="benchmark",
            phase="benchmark",
            subject="harness/crucible",
            operation="search",
            query="run",
            path="docs",
        )
    )
    assert result["found"] is True
    controller = [s for s in result["sources"] if s.get("source") == "controller"]
    assert controller and controller[0]["results"]
    assert any(
        (item.get("path") or item.get("ref") or "").endswith("docs/run.md")
        for item in controller[0]["results"]
    )


class InstalledMetadataMCP:
    """Controller MCP stand-in with the structured installed benchmark tools."""

    def __init__(self) -> None:
        self.read_resource_calls: list[str] = []
        self.tool_calls: list[tuple[str, dict[str, object]]] = []
        self.health_checks = 0

    async def health_check(self) -> None:
        self.health_checks += 1

    async def list_resources(self):
        return [{"uri": "crucible://docs/agentic-perf-workflow"}]

    async def read_resource(self, uri: str) -> str:
        self.read_resource_calls.append(uri)
        raise RuntimeError("the logical alias is not a readable MCP resource")

    async def call_tool(self, name: str, arguments: dict[str, object]) -> str:
        self.tool_calls.append((name, arguments))
        if name == "list_benchmarks":
            assert arguments == {}
            return json.dumps(
                {"benchmarks": [{"name": "iperf"}], "revision": "benchmarks-v1"}
            )
        if name == "describe_benchmark":
            assert arguments == {"name": "iperf"}
            return json.dumps(
                {
                    "name": "iperf",
                    "parameters": {
                        "mv-params": {"required": True},
                        "version-specific-option": {
                            "type": "integer",
                            "default": 1,
                        },
                    },
                    "parameter_validation": {
                        "complete": True,
                        "required": ["mv-params"],
                    },
                    "revision": "iperf-v1",
                }
            )
        if name == "list_endpoints":
            assert arguments == {}
            return json.dumps({"endpoints": [{"name": "remotehosts"}]})
        if name == "list_tools":
            if not arguments:
                return json.dumps({"tools": [{"name": "sysstat"}]})
            assert arguments == {"name": "sysstat"}
            return json.dumps(
                {"name": "sysstat", "description": "installed sysstat collector"}
            )
        raise AssertionError(f"unexpected MCP tool {name}")


class InstalledCrucibleSSH(ShimSSH):
    """ShimSSH that also answers the Crucible installation probe."""

    async def run(self, host, command, timeout=30, **kwargs):
        if command == "test -x /opt/crucible/bin/crucible":
            self.commands.append(command)
            return SimpleNamespace(stdout="", stderr="", exit_code=0)
        return await super().run(host, command, timeout=timeout, **kwargs)


@pytest.fixture
def production_controller_tree(tmp_path):
    """Production shape: the physical docs use the ``mcp-`` prefixed name."""
    root = tmp_path / "opt" / "crucible"
    root.mkdir(parents=True)
    (root / "docs").mkdir()
    (root / "docs" / "mcp-agentic-perf-workflow.md").write_text(
        "# installed workflow\nUse the installed benchmark metadata.\n"
    )
    (root / "secrets").mkdir()
    (root / "secrets" / "token.txt").write_text("secret")
    return root


@pytest.mark.asyncio
async def test_bootstrap_resolves_physical_alias_name(
    production_controller_tree, tmp_path, monkeypatch
):
    """The logical bootstrap ref resolves to docs/mcp-agentic-perf-workflow.md."""
    from providers.workspace.manager import WorkspaceManager

    monkeypatch.setattr("paths.TICKET_DIR", tmp_path / "tickets")
    tree = production_controller_tree
    result = json.loads(
        await controller_context_gateway(
            ssh=_ssh(tree, tmp_path),
            controller_host="controller",
            mcp_adapter=None,
            install_root=str(tree),
            ticket_id="PERF-1491-ALIAS",
            subject="harness/crucible",
            agent_name="benchmark",
            phase="benchmark",
            operation="bootstrap",
        )
    )

    assert result["found"] is True
    assert result["status"] == "partial"
    assert result["reason"] == "controller_metadata_unavailable"
    assert result["requested_ref"] == "docs/agentic-perf-workflow"
    assert result["resolved_ref"] == "docs/mcp-agentic-perf-workflow.md"
    assert result["document"]["ref"] == "docs/agentic-perf-workflow"
    assert result["document"]["entrypoint"] is True
    assert "installed workflow" in result["document"]["content"]
    assert result["metadata_selectors"] == []
    assert result["metadata_status"] == "not_configured"
    assert "Configure the controller Crucible MCP" in result["next_action"]
    cached = WorkspaceManager(
        ticket_id="PERF-1491-ALIAS", agent_name="benchmark", phase="benchmark"
    ).read_document("docs/agentic-perf-workflow")
    assert cached["status"] == "ok"
    assert cached["provenance"] == {
        "effective_source": "controller",
        "subject": "harness/crucible",
        "controller": "controller",
        "path": result["requested_ref"],
        "resolved_path": result["resolved_ref"],
    }


@pytest.mark.asyncio
async def test_bootstrap_missing_document_keeps_metadata_selectors(
    controller_tree, tmp_path, monkeypatch
):
    """A missing optional document must not hide the installed metadata channel,
    and a structured missing verdict must not consult the MCP alias."""
    monkeypatch.setattr("paths.TICKET_DIR", tmp_path / "tickets")
    adapter = InstalledMetadataMCP()
    result = json.loads(
        await controller_context_gateway(
            ssh=_ssh(controller_tree, tmp_path),
            controller_host="controller",
            mcp_adapter=adapter,
            install_root=str(controller_tree),
            ticket_id="PERF-1491-METADATA",
            agent_name="benchmark",
            phase="benchmark",
            operation="bootstrap",
        )
    )

    assert result["found"] is True
    assert result["status"] == "partial"
    assert result["reason"] == "controller_document_not_found"
    assert result["metadata_status"] == "available"
    assert {item["ref"] for item in result["metadata_selectors"]} == {
        "endpoints",
        "tools",
        "benchmarks",
    }
    assert {item["ref"] for item in result["documents"]} == {
        "endpoints",
        "tools",
        "benchmarks",
    }
    assert "Check the exact ref" in result["next_action"]
    assert adapter.read_resource_calls == []
    assert adapter.health_checks == 1

    benchmark = json.loads(
        await controller_context_gateway(
            ssh=_ssh(controller_tree, tmp_path),
            controller_host="controller",
            mcp_adapter=adapter,
            install_root=str(controller_tree),
            ticket_id="PERF-1491-METADATA",
            agent_name="benchmark",
            phase="benchmark",
            operation="read",
            path="benchmark/iperf",
        )
    )
    assert benchmark["found"] is True
    assert benchmark["document"]["benchmark"] == "iperf"
    assert benchmark["document"]["revision"] == "iperf-v1"
    content = json.loads(benchmark["document"]["content"])
    assert content["parameters"]["version-specific-option"]["default"] == 1
    assert adapter.tool_calls == [("describe_benchmark", {"name": "iperf"})]
    # A plain read must not add another metadata health round trip.
    assert adapter.health_checks == 1


@pytest.mark.asyncio
async def test_bootstrap_structured_denial_stays_denied(
    controller_tree, tmp_path, monkeypatch
):
    """A confinement verdict is final; metadata is still advertised but the
    denied logical alias is never replaced by an MCP resource lookup."""
    monkeypatch.setattr("paths.TICKET_DIR", tmp_path / "tickets")
    (controller_tree / "docs" / "mcp-agentic-perf-workflow.md").write_text(
        "must not be served"
    )
    (controller_tree / "docs" / "agentic-perf-workflow").symlink_to(
        "../secrets/token.txt"
    )
    adapter = InstalledMetadataMCP()
    result = json.loads(
        await controller_context_gateway(
            ssh=_ssh(controller_tree, tmp_path),
            controller_host="controller",
            mcp_adapter=adapter,
            install_root=str(controller_tree),
            ticket_id="PERF-1491-DENIED",
            agent_name="benchmark",
            phase="benchmark",
            operation="bootstrap",
        )
    )

    assert result["found"] is True
    assert result["status"] == "partial"
    assert result["reason"] == "controller_path_excluded"
    assert result["path_type"] == "excluded"
    assert result["metadata_selectors"]
    assert "document" not in result
    assert "must not be served" not in json.dumps(result)
    assert adapter.read_resource_calls == []


@pytest.mark.asyncio
async def test_bootstrap_alias_candidate_denial_is_reported(
    production_controller_tree, tmp_path, monkeypatch
):
    """Denial of the physical alias target is surfaced, not masked as missing."""
    monkeypatch.setattr("paths.TICKET_DIR", tmp_path / "tickets")
    (production_controller_tree / "docs" / "mcp-agentic-perf-workflow.md").unlink()
    (production_controller_tree / "docs" / "mcp-agentic-perf-workflow.md").symlink_to(
        "/etc/hostname"
    )
    result = json.loads(
        await controller_context_gateway(
            ssh=_ssh(production_controller_tree, tmp_path),
            controller_host="controller",
            mcp_adapter=None,
            install_root=str(production_controller_tree),
            ticket_id="PERF-1491-ALIAS-DENIED",
            agent_name="benchmark",
            phase="benchmark",
            operation="bootstrap",
        )
    )

    assert result["found"] is False
    assert result["status"] == "unavailable"
    assert result["reason"] == "controller_path_outside_root"
    assert result["resolved_ref"] == "docs/mcp-agentic-perf-workflow.md"


@pytest.mark.asyncio
async def test_bootstrap_without_metadata_service_is_actionable(
    controller_tree, tmp_path, monkeypatch
):
    """No document and no metadata service is an explicit unavailable result."""
    monkeypatch.setattr("paths.TICKET_DIR", tmp_path / "tickets")
    result = json.loads(
        await controller_context_gateway(
            ssh=_ssh(controller_tree, tmp_path),
            controller_host="controller",
            mcp_adapter=None,
            install_root=str(controller_tree),
            ticket_id="PERF-1491-NO-METADATA",
            agent_name="benchmark",
            phase="benchmark",
            operation="bootstrap",
        )
    )

    assert result["found"] is False
    assert result["status"] == "unavailable"
    assert result["reason"] == "controller_document_not_found"
    assert result["metadata_status"] == "not_configured"
    assert result["metadata_selectors"] == []
    assert result["documents"] == []
    assert "Configure the controller Crucible MCP" in result["next_action"]


class UnavailableMetadataMCP(InstalledMetadataMCP):
    def __init__(self) -> None:
        super().__init__()
        self.health_checks = 0

    async def health_check(self) -> None:
        self.health_checks += 1
        raise RuntimeError("metadata service down")


@pytest.mark.asyncio
async def test_bootstrap_reports_unreachable_metadata_service(
    controller_tree, tmp_path, monkeypatch
):
    """A configured but unreachable metadata service is explicit, not assumed
    available from adapter presence."""
    monkeypatch.setattr("paths.TICKET_DIR", tmp_path / "tickets")
    adapter = UnavailableMetadataMCP()
    missing = json.loads(
        await controller_context_gateway(
            ssh=_ssh(controller_tree, tmp_path),
            controller_host="controller",
            mcp_adapter=adapter,
            install_root=str(controller_tree),
            ticket_id="PERF-1491-METADATA-DOWN",
            agent_name="benchmark",
            phase="benchmark",
            operation="bootstrap",
        )
    )
    assert missing["found"] is False
    assert missing["status"] == "unavailable"
    assert missing["metadata_status"] == "unavailable"
    assert missing["metadata_selectors"] == []


@pytest.mark.asyncio
async def test_bootstrap_document_present_metadata_unreachable_is_partial(
    production_controller_tree, tmp_path, monkeypatch
):
    monkeypatch.setattr("paths.TICKET_DIR", tmp_path / "tickets")
    adapter = UnavailableMetadataMCP()
    present = json.loads(
        await controller_context_gateway(
            ssh=_ssh(production_controller_tree, tmp_path),
            controller_host="controller",
            mcp_adapter=adapter,
            install_root=str(production_controller_tree),
            ticket_id="PERF-1491-METADATA-DOWN",
            agent_name="benchmark",
            phase="benchmark",
            operation="bootstrap",
        )
    )
    assert present["found"] is True
    assert present["status"] == "partial"
    assert present["reason"] == "controller_metadata_unavailable"
    assert present["metadata_status"] == "unavailable"
    assert present["metadata_selectors"] == []
    assert "not available" in present["message"]


@pytest.mark.asyncio
async def test_skill_gateway_reports_partial_controller_source_and_reads_schema(
    controller_tree, tmp_path, monkeypatch
):
    """End-to-end: source status is partial, selectors are visible, and the
    installed benchmark schema is readable through the normal selector ref."""
    import paths
    from agents.skill_gateway import skill_context_gateway
    from providers.skills.gateway import OrganizationSkillResolver

    monkeypatch.setattr(paths, "TICKET_DIR", tmp_path / "tickets")
    monkeypatch.setenv("CRUCIBLE_HOME", str(controller_tree))

    class Provider:
        organization_resolver = OrganizationSkillResolver.from_instance_config({})

        async def get_all_private_config(self, harness):
            return {}

    adapter = InstalledMetadataMCP()
    bootstrap = json.loads(
        await skill_context_gateway(
            Provider(),
            ssh=InstalledCrucibleSSH(controller_tree, tmp_path),
            controller_host="controller",
            mcp_adapter=adapter,
            ticket_id="PERF-1491-SKILL",
            agent_name="benchmark-agent",
            phase="benchmark",
            subject="harness/crucible",
            operation="bootstrap",
        )
    )

    assert bootstrap["found"] is True
    controller_source = next(
        item for item in bootstrap["sources"] if item["source"] == "controller"
    )
    assert controller_source["status"] == "partial"
    assert controller_source["reason"] == "controller_document_not_found"
    assert controller_source["metadata_selectors"]
    assert controller_source["next_action"]
    assert any(
        item["ref"] == "skill://software/controller/harness/crucible/benchmarks"
        for item in bootstrap["documents"]
    )

    benchmark = json.loads(
        await skill_context_gateway(
            Provider(),
            ssh=InstalledCrucibleSSH(controller_tree, tmp_path),
            controller_host="controller",
            mcp_adapter=adapter,
            ticket_id="PERF-1491-SKILL",
            agent_name="benchmark-agent",
            phase="benchmark",
            subject="harness/crucible",
            operation="read",
            ref="skill://software/controller/harness/crucible/benchmark/iperf",
        )
    )
    assert benchmark["found"] is True
    assert benchmark["document"]["ref"] == (
        "skill://software/controller/harness/crucible/benchmark/iperf"
    )
    assert benchmark["document"]["benchmark"] == "iperf"
    assert "version-specific-option" in benchmark["document"]["content"]


@pytest.mark.asyncio
async def test_selector_reads_recover_through_inventory_and_named_metadata(
    production_controller_tree: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock, Mock

    from agents.benchmark import server
    from providers.skills.gateway import OrganizationSkillResolver

    class Provider:
        organization_resolver = OrganizationSkillResolver.from_instance_config({})

        async def get_all_private_config(self, harness: str) -> dict:
            return {}

    adapter = InstalledMetadataMCP()
    ssh = InstalledCrucibleSSH(production_controller_tree, tmp_path)
    monkeypatch.setattr("paths.TICKET_DIR", tmp_path / "tickets")
    monkeypatch.setenv("CRUCIBLE_HOME", str(production_controller_tree))
    monkeypatch.setenv("TICKET_ID", "PERF-1534")
    monkeypatch.setattr(server, "_ensure_init", AsyncMock())
    monkeypatch.setattr(server, "_skill_provider", Provider())
    monkeypatch.setattr(server, "_ssh", ssh)
    monkeypatch.setattr(server, "_controller_host", lambda: "controller")
    monkeypatch.setattr(server, "_crucible_mcp", adapter)
    monkeypatch.setattr(
        server,
        "_crucible_context",
        SimpleNamespace(get_runfile_contract=lambda: {"guidance": "x" * 512}),
    )

    audit = Mock()
    monkeypatch.setattr(server_utils, "emit_private_tool_audit_event", audit)
    subject = "harness/crucible"
    controller = AsyncMock(wraps=server_utils.controller_context_gateway)
    monkeypatch.setattr(server_utils, "controller_context_gateway", controller)
    list_resources = AsyncMock(wraps=adapter.list_resources)
    monkeypatch.setattr(adapter, "list_resources", list_resources)
    for selector in (
        "benchmark/iperf",
        "tools/sysstat",
        "tools/password",
        "tools/key",
        "tools/envvars",
        "tools/aws-credentials",
        "tools/token",
    ):
        error = json.loads(
            await server.get_skill_context(subject, operation="read", ref=selector)
        )
        assert error == {
            "found": False,
            "subject": subject,
            "operation": "read",
            "ref": selector,
            "reason": "selector_not_a_document",
            "message": (
                "This is a metadata selector, not a document ref. "
                "Call get_skill_context(operation='bootstrap') for this subject and follow the "
                "returned inventory document read_actions for tools, benchmarks, or endpoints. "
                "For a name listed in the matching inventory, read "
                "skill://software/controller/<subject>/benchmark/<name> or "
                "skill://software/controller/<subject>/tools/<name> with the same subject."
            ),
        }
    controller.assert_not_awaited()
    list_resources.assert_not_awaited()
    audit.assert_not_called()
    assert ssh.commands == []
    assert adapter.health_checks == 0
    assert adapter.read_resource_calls == []
    assert adapter.tool_calls == []

    discovery = json.loads(
        await server.get_skill_context(subject, operation="bootstrap")
    )
    documents = {item.get("path"): item for item in discovery["documents"]}
    assert "benchmark/iperf" not in documents
    assert "tools/sysstat" not in documents
    names = {}
    for inventory in ("endpoints", "tools", "benchmarks"):
        action = documents[inventory]["read_action"]
        assert action["tool"] == "get_skill_context"
        read = json.loads(await server.get_skill_context(**action["arguments"]))
        assert read["found"] is True
        [entry] = json.loads(read["document"]["content"])[inventory]
        names[inventory] = entry["name"]
    assert names == {
        "endpoints": "remotehosts",
        "tools": "sysstat",
        "benchmarks": "iperf",
    }

    benchmark_ref = (
        f"skill://software/controller/{subject}/benchmark/{names['benchmarks']}"
    )
    benchmark = json.loads(
        await server.get_skill_context(subject, operation="read", ref=benchmark_ref)
    )
    document = benchmark["document"]
    assert benchmark["found"] is True
    assert document["ref"] == benchmark_ref
    assert json.loads(document["content"])["parameter_validation"] == {
        "complete": True,
        "required": ["mv-params"],
    }

    tool_ref = f"skill://software/controller/{subject}/tools/{names['tools']}"
    tool = json.loads(
        await server.get_skill_context(subject, operation="read", ref=tool_ref)
    )
    assert tool["found"] is True
    assert (
        json.loads(tool["document"]["content"])["description"]
        == "installed sysstat collector"
    )
    assert adapter.tool_calls == [
        ("list_endpoints", {}),
        ("list_tools", {}),
        ("list_benchmarks", {}),
        ("describe_benchmark", {"name": "iperf"}),
        ("list_tools", {"name": "sysstat"}),
    ]
    assert controller.await_count == audit.call_count == 6
    assert [
        (call.kwargs["data"]["operation"], call.kwargs["data"]["requested_ref"])
        for call in audit.call_args_list
    ] == [
        ("bootstrap", "docs/agentic-perf-workflow"),
        ("read", "endpoints"),
        ("read", "tools"),
        ("read", "benchmarks"),
        ("read", "benchmark/iperf"),
        ("read", "tools/sysstat"),
    ]


@pytest.mark.asyncio
async def test_skill_gateway_alias_document_is_available_through_software_ref(
    production_controller_tree, tmp_path, monkeypatch
):
    """With both sources present, bootstrap reports available and the entrypoint
    ref reads the physical alias file through the host reader."""
    import paths
    from agents.skill_gateway import skill_context_gateway
    from providers.skills.gateway import OrganizationSkillResolver

    monkeypatch.setattr(paths, "TICKET_DIR", tmp_path / "tickets")
    monkeypatch.setenv("CRUCIBLE_HOME", str(production_controller_tree))

    class Provider:
        organization_resolver = OrganizationSkillResolver.from_instance_config({})

        async def get_all_private_config(self, harness):
            return {}

    adapter = InstalledMetadataMCP()
    bootstrap = json.loads(
        await skill_context_gateway(
            Provider(),
            ssh=InstalledCrucibleSSH(production_controller_tree, tmp_path),
            controller_host="controller",
            mcp_adapter=adapter,
            ticket_id="PERF-1491-SKILL-ALIAS",
            agent_name="benchmark-agent",
            phase="benchmark",
            subject="harness/crucible",
            operation="bootstrap",
        )
    )

    controller_source = next(
        item for item in bootstrap["sources"] if item["source"] == "controller"
    )
    assert controller_source["status"] == "available"
    entrypoint = next(
        ref for ref in bootstrap["entrypoints"] if "agentic-perf-workflow" in ref
    )
    document = json.loads(
        await skill_context_gateway(
            Provider(),
            ssh=InstalledCrucibleSSH(production_controller_tree, tmp_path),
            controller_host="controller",
            mcp_adapter=adapter,
            ticket_id="PERF-1491-SKILL-ALIAS-READ",
            agent_name="benchmark-agent",
            phase="benchmark",
            subject="harness/crucible",
            operation="read",
            ref=entrypoint,
        )
    )
    assert document["found"] is True
    assert document["resolved_ref"] == "docs/mcp-agentic-perf-workflow.md"
    assert "installed workflow" in document["document"]["content"]


class AliasScriptedSSH:
    """The logical ref is missing; the physical alias returns a chosen verdict."""

    def __init__(self, candidate_exit: int, candidate_stdout: str = "") -> None:
        self.candidate_exit = candidate_exit
        self.candidate_stdout = candidate_stdout
        self.commands: list[str] = []

    async def run(self, host, command, timeout=30, **kwargs):
        self.commands.append(command)
        if "mcp-agentic-perf-workflow.md" in command:
            return SimpleNamespace(
                stdout=self.candidate_stdout,
                stderr="candidate",
                exit_code=self.candidate_exit,
            )
        return SimpleNamespace(stdout="", stderr="", exit_code=21)


class ServingAliasMCP:
    """Serves the logical alias only through MCP; tracks resource reads."""

    def __init__(self) -> None:
        self.read_resource_calls: list[str] = []

    async def list_resources(self):
        return [{"uri": "crucible://docs/agentic-perf-workflow"}]

    async def read_resource(self, uri: str) -> str:
        self.read_resource_calls.append(uri)
        return json.dumps(
            {"contents": [{"uri": uri, "text": "# MCP alias fallback\n"}]}
        )

    async def call_tool(self, name: str, arguments: dict[str, object]) -> str:
        raise AssertionError(f"unexpected MCP tool {name}")


@pytest.mark.asyncio
@pytest.mark.parametrize("candidate_exit", [20, 255])
async def test_alias_candidate_non_missing_failure_is_propagated(
    candidate_exit, production_controller_tree, tmp_path
):
    """Root/transport failures from the alias candidate must not be masked as
    the logical ref's clean missing verdict."""
    ssh = AliasScriptedSSH(candidate_exit)
    result, resolved = await server_utils._read_controller_document_ssh_with_alias(
        ssh,
        "controller",
        str(production_controller_tree),
        "docs/agentic-perf-workflow",
    )
    assert result.exit_code == candidate_exit
    assert resolved == "docs/mcp-agentic-perf-workflow.md"


@pytest.mark.asyncio
async def test_alias_candidate_transport_failure_still_allows_mcp_fallback(
    production_controller_tree, tmp_path, monkeypatch
):
    """A transport failure while checking the physical candidate is not a
    structured missing verdict, so the documented MCP alias remains a fallback."""
    monkeypatch.setattr("paths.TICKET_DIR", tmp_path / "tickets")
    adapter = ServingAliasMCP()
    result = json.loads(
        await controller_context_gateway(
            ssh=AliasScriptedSSH(255),
            controller_host="controller",
            mcp_adapter=adapter,
            install_root=str(production_controller_tree),
            ticket_id="PERF-1491-ALIAS-TRANSPORT",
            agent_name="benchmark",
            phase="benchmark",
            operation="bootstrap",
        )
    )
    assert result["found"] is True
    assert "MCP alias fallback" in result["document"]["content"]
    assert adapter.read_resource_calls == ["crucible://docs/agentic-perf-workflow"]


@pytest.mark.asyncio
async def test_alias_candidate_exit_20_is_reported_not_masked(
    production_controller_tree, tmp_path, monkeypatch
):
    monkeypatch.setattr("paths.TICKET_DIR", tmp_path / "tickets")
    result = json.loads(
        await controller_context_gateway(
            ssh=AliasScriptedSSH(20),
            controller_host="controller",
            mcp_adapter=InstalledMetadataMCP(),
            install_root=str(production_controller_tree),
            ticket_id="PERF-1491-ALIAS-ROOT",
            agent_name="benchmark",
            phase="benchmark",
            operation="bootstrap",
        )
    )
    assert result["found"] is True
    assert result["status"] == "partial"
    assert result["reason"] == "controller_root_unavailable"
    assert result["resolved_ref"] == "docs/mcp-agentic-perf-workflow.md"
    assert result["metadata_selectors"]


class SlowMetadataMCP(InstalledMetadataMCP):
    async def health_check(self) -> None:
        import asyncio

        await asyncio.sleep(0.5)


@pytest.mark.asyncio
async def test_metadata_probe_is_bounded(controller_tree, tmp_path, monkeypatch):
    """A hung metadata health check must not stall bootstrap."""
    import time

    monkeypatch.setattr("paths.TICKET_DIR", tmp_path / "tickets")
    monkeypatch.setattr(
        server_utils, "_CONTROLLER_METADATA_PROBE_TIMEOUT_SECONDS", 0.01
    )
    started = time.monotonic()
    result = json.loads(
        await controller_context_gateway(
            ssh=_ssh(controller_tree, tmp_path),
            controller_host="controller",
            mcp_adapter=SlowMetadataMCP(),
            install_root=str(controller_tree),
            ticket_id="PERF-1491-PROBE-TIMEOUT",
            agent_name="benchmark",
            phase="benchmark",
            operation="bootstrap",
        )
    )
    assert time.monotonic() - started < 0.4
    assert result["metadata_status"] == "unavailable"
    assert result["metadata_selectors"] == []


@pytest.mark.asyncio
async def test_bootstrap_audit_outcomes_preserve_denial(
    controller_tree, tmp_path, monkeypatch
):
    """Partial metadata discovery is audited as partial, but a path denial
    remains a rejected terminal outcome."""
    monkeypatch.setattr("paths.TICKET_DIR", tmp_path / "tickets")
    events: list[dict[str, object]] = []
    monkeypatch.setattr(
        server_utils,
        "emit_private_tool_audit_event",
        lambda *args, **kwargs: events.append(kwargs),
    )

    partial = json.loads(
        await controller_context_gateway(
            ssh=_ssh(controller_tree, tmp_path),
            controller_host="controller",
            mcp_adapter=InstalledMetadataMCP(),
            install_root=str(controller_tree),
            ticket_id="PERF-1491-AUDIT-PARTIAL",
            agent_name="benchmark",
            phase="benchmark",
            operation="bootstrap",
        )
    )
    assert partial["found"] is True
    assert len(events) == 1
    assert events[0]["data"]["outcome"] == "partial"

    (controller_tree / "docs" / "mcp-agentic-perf-workflow.md").write_text(
        "must not be served"
    )
    (controller_tree / "docs" / "agentic-perf-workflow").symlink_to(
        "../secrets/token.txt"
    )
    denied = json.loads(
        await controller_context_gateway(
            ssh=_ssh(controller_tree, tmp_path),
            controller_host="controller",
            mcp_adapter=InstalledMetadataMCP(),
            install_root=str(controller_tree),
            ticket_id="PERF-1491-AUDIT-DENIED",
            agent_name="benchmark",
            phase="benchmark",
            operation="bootstrap",
        )
    )
    assert denied["found"] is True
    assert len(events) == 2
    assert events[1]["data"]["outcome"] == "rejected"
    assert events[1]["data"]["reason"] == "controller_path_excluded"


@pytest.mark.asyncio
async def test_bootstrap_directory_document_audits_rejected(
    controller_tree, tmp_path, monkeypatch
):
    """A directory where the bootstrap document is expected is an invalid
    request, even when metadata selectors keep the response partial."""
    monkeypatch.setattr("paths.TICKET_DIR", tmp_path / "tickets")
    (controller_tree / "docs" / "agentic-perf-workflow").mkdir()
    events: list[dict[str, object]] = []
    monkeypatch.setattr(
        server_utils,
        "emit_private_tool_audit_event",
        lambda *args, **kwargs: events.append(kwargs),
    )
    result = json.loads(
        await controller_context_gateway(
            ssh=_ssh(controller_tree, tmp_path),
            controller_host="controller",
            mcp_adapter=InstalledMetadataMCP(),
            install_root=str(controller_tree),
            ticket_id="PERF-1491-AUDIT-DIRECTORY",
            agent_name="benchmark",
            phase="benchmark",
            operation="bootstrap",
        )
    )
    assert result["found"] is True
    assert result["reason"] == "controller_path_is_directory"
    assert result["metadata_selectors"]
    assert len(events) == 1
    assert events[0]["data"]["outcome"] == "rejected"


@pytest.mark.asyncio
async def test_ordinary_read_keeps_legacy_metadata_shape(
    controller_tree, tmp_path, monkeypatch
):
    """Plain reads keep the legacy selector advertisement without claiming a
    probed metadata status."""
    monkeypatch.setattr("paths.TICKET_DIR", tmp_path / "tickets")
    result = json.loads(
        await controller_context_gateway(
            ssh=_ssh(controller_tree, tmp_path),
            controller_host="controller",
            mcp_adapter=None,
            install_root=str(controller_tree),
            ticket_id="PERF-1491-READ-SHAPE",
            agent_name="benchmark",
            phase="benchmark",
            operation="read",
            path="AGENTS.md",
        )
    )
    assert result["found"] is True
    assert "status" not in result
    assert "metadata_status" not in result
    assert {item["ref"] for item in result["metadata_selectors"]} == {
        "endpoints",
        "tools",
        "benchmarks",
    }
    assert {item["ref"] for item in result["documents"]} >= {
        "endpoints",
        "tools",
        "benchmarks",
    }


@pytest.mark.asyncio
async def test_bootstrap_origin_alias_resolves_relative_pointer(
    production_controller_tree, tmp_path, monkeypatch
):
    """The logical bootstrap entrypoint may be used as a from_ref origin."""
    monkeypatch.setattr("paths.TICKET_DIR", tmp_path / "tickets")
    result = json.loads(
        await controller_context_gateway(
            ssh=_ssh(production_controller_tree, tmp_path),
            controller_host="controller",
            mcp_adapter=None,
            install_root=str(production_controller_tree),
            ticket_id="PERF-1491-ORIGIN-ALIAS",
            agent_name="benchmark",
            phase="benchmark",
            operation="read",
            from_ref="docs/agentic-perf-workflow",
            path="mcp-agentic-perf-workflow.md",
        )
    )
    assert result["found"] is True
    assert "installed workflow" in result["document"]["content"]


@pytest.mark.asyncio
async def test_skill_gateway_propagates_metadata_status_unavailable(
    controller_tree, tmp_path, monkeypatch
):
    import paths
    from agents.skill_gateway import skill_context_gateway
    from providers.skills.gateway import OrganizationSkillResolver

    monkeypatch.setattr(paths, "TICKET_DIR", tmp_path / "tickets")
    monkeypatch.setenv("CRUCIBLE_HOME", str(controller_tree))

    class Provider:
        organization_resolver = OrganizationSkillResolver.from_instance_config({})

        async def get_all_private_config(self, harness):
            return {}

    bootstrap = json.loads(
        await skill_context_gateway(
            Provider(),
            ssh=InstalledCrucibleSSH(controller_tree, tmp_path),
            controller_host="controller",
            mcp_adapter=UnavailableMetadataMCP(),
            ticket_id="PERF-1491-SKILL-METADATA-DOWN",
            agent_name="benchmark-agent",
            phase="benchmark",
            subject="harness/crucible",
            operation="bootstrap",
        )
    )
    controller_source = next(
        item for item in bootstrap["sources"] if item["source"] == "controller"
    )
    assert controller_source["status"] == "unavailable"
    assert controller_source["reason"] == "controller_document_not_found"
    assert controller_source["metadata_status"] == "unavailable"
    assert controller_source["metadata_selectors"] == []


@pytest.mark.asyncio
async def test_origin_alias_resolution_does_not_override_invalid_origin(
    production_controller_tree, tmp_path, monkeypatch
):
    """An existing-but-unsupported logical origin is a structured verdict and
    must not be replaced by the physical alias."""
    monkeypatch.setattr("paths.TICKET_DIR", tmp_path / "tickets")
    os.mkfifo(production_controller_tree / "docs" / "agentic-perf-workflow")
    ssh = _ssh(production_controller_tree, tmp_path)
    result = json.loads(
        await controller_context_gateway(
            ssh=ssh,
            controller_host="controller",
            mcp_adapter=None,
            install_root=str(production_controller_tree),
            ticket_id="PERF-1491-ORIGIN-INVALID",
            agent_name="benchmark",
            phase="benchmark",
            operation="read",
            from_ref="docs/agentic-perf-workflow",
            path="mcp-agentic-perf-workflow.md",
        )
    )
    assert result["found"] is False
    assert result["reason"] == "controller_origin_invalid"
    assert not any(
        "mcp-agentic-perf-workflow.md" in command for command in ssh.commands
    )


@pytest.mark.asyncio
async def test_non_alias_missing_path_has_no_alias_or_mcp_lookup(
    controller_tree, tmp_path, monkeypatch
):
    """An arbitrary missing controller path gets one host attempt only; the
    bootstrap alias must not become a general missing-path bypass."""
    monkeypatch.setattr("paths.TICKET_DIR", tmp_path / "tickets")
    ssh = _ssh(controller_tree, tmp_path)
    adapter = ServingAliasMCP()
    result = json.loads(
        await controller_context_gateway(
            ssh=ssh,
            controller_host="controller",
            mcp_adapter=adapter,
            install_root=str(controller_tree),
            ticket_id="PERF-1491-NON-ALIAS",
            agent_name="benchmark",
            phase="benchmark",
            operation="read",
            path="docs/missing.md",
        )
    )
    assert result["found"] is False
    assert result["reason"] == "controller_document_not_found"
    assert sum("docs/missing.md" in command for command in ssh.commands) == 1
    assert not any(
        "mcp-agentic-perf-workflow.md" in command for command in ssh.commands
    )
    assert adapter.read_resource_calls == []
