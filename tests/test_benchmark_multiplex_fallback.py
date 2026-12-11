"""Regression tests for the benchmark agent's controller multiplex fallback (#1489).

The benchmark agent invented run-file params (``perf-record-opts``,
``interface``) when the Crucible MCP metadata service could not be used to
discover the tool's parameter vocabulary, and at least once presented the
result as validated. These tests pin the deterministic fallback: when the
MCP path cannot provide parameter validations, the agent-facing tools read
the controller's installed ``multiplex.json`` (the Crucible source of truth)
through the confined host reader instead.
"""

from __future__ import annotations

import json
import os

import pytest

import agents.benchmark.server as srv
from providers.ssh import SSHResult
from tests.conftest import MockSkillProvider, MockSSHExecutor

# Trim of the validations only, from the controller's installed
# /opt/crucible/subprojects/tools/kernel/multiplex.json (verified live on
# 10.26.9.243, 2026-12-08). Note: there is no ``perf-record-opts`` arg.
KERNEL_MULTIPLEX = {
    "presets": {"defaults": []},
    "validations": {
        "subtool_list": {
            "description": "comma-separated list of kernel subtools",
            "args": ["subtools"],
            "vals": "^(turbostat|perf|intel-speed-select|trace-cmd|sysfs-trace)(,(turbostat|perf|intel-speed-select|trace-cmd|sysfs-trace))*$",
        },
        "positive_integer": {
            "description": "a whole number greater than 0",
            "args": ["turbostat-interval", "perf-bucket-ms"],
            "vals": "^[1-9][0-9]*$",
        },
        "generic_string": {
            "description": "all types of strings",
            "args": ["record-opts", "trace-cmd-record-opts"],
            "vals": ".+",
        },
        "on_off": {
            "description": "on/off flags",
            "args": ["perf-gen-local-report"],
            "vals": "^(ON|OFF)$",
        },
    },
}

# Trim of the validations only, from the controller's installed
# /opt/crucible/subprojects/tools/ethtool/multiplex.json. Note: the arg is
# ``interfaces`` (plural); there is no ``interface`` arg.
ETHTOOL_MULTIPLEX = {
    "presets": {"defaults": []},
    "validations": {
        "positive_integer": {
            "description": "a whole number greater than 0",
            "args": ["interval"],
            "vals": "^[1-9][0-9]*$",
        },
        "interface_list": {
            "description": "comma-separated list of network interface names",
            "args": ["interfaces"],
            "vals": "^[A-Za-z0-9_.:@-]+(,[A-Za-z0-9_.:@-]+)*$",
        },
    },
}

IPERF_MULTIPLEX = {
    "presets": {"basic": []},
    "validations": {
        "protocols": {
            "args": ["protocol"],
            "vals": "^(tcp|udp)$",
        },
        "ipv": {
            "args": ["ipv"],
            "vals": "^4$|^6$",
        },
    },
}


def _ticket(host: str = "10.26.9.243") -> dict:
    return {
        "custom_fields": {
            "directives": {"harness": "crucible"},
            "ssh_hardware_ips": {"controller": host},
        }
    }


@pytest.fixture(autouse=True)
def _crucible_ticket_context(tmp_path, monkeypatch):
    import paths

    original_api_token = os.environ.get("AGENTIC_PERF_API_TOKEN")
    monkeypatch.setattr(paths, "TRACE_DB_PATH", tmp_path / "trace.db")
    monkeypatch.delenv("AGENTIC_PERF_API_TOKEN", raising=False)
    monkeypatch.delenv("TICKET_ID", raising=False)
    monkeypatch.delenv("CRUCIBLE_HOME", raising=False)
    yield
    if original_api_token is None:
        os.environ.pop("AGENTIC_PERF_API_TOKEN", None)
    else:
        os.environ["AGENTIC_PERF_API_TOKEN"] = original_api_token


def _wire(monkeypatch, ssh, ticket=None):
    monkeypatch.setattr(srv, "_ssh", ssh)
    monkeypatch.setattr(srv, "_ticket", ticket or _ticket())
    monkeypatch.setattr(srv, "_skill_provider", MockSkillProvider())
    monkeypatch.setattr(srv, "_repo_cache", None)
    monkeypatch.setattr(srv, "_initialized", True)


def _ssh_for(mapping: dict[str, SSHResult]) -> MockSSHExecutor:
    return MockSSHExecutor(mapping)


@pytest.mark.asyncio
async def test_get_tool_params_returns_controller_multiplex(monkeypatch):
    ssh = _ssh_for(
        {
            "subprojects/tools/kernel/multiplex.json": SSHResult(
                exit_code=0, stdout=json.dumps(KERNEL_MULTIPLEX), stderr=""
            )
        }
    )
    _wire(monkeypatch, ssh)
    result = json.loads(await srv.get_tool_params(tool="kernel", harness="crucible"))
    assert result["found"] is True
    assert result["source"] == "controller_multiplex"
    validations = result["multiplex"]["validations"]
    args = {arg for spec in validations.values() for arg in spec["args"]}
    # Regression: the invented args seen on PERF-EFF05D77 must not be valid.
    assert "record-opts" in args
    assert "perf-record-opts" not in args


@pytest.mark.asyncio
async def test_get_tool_params_ethtool_args(monkeypatch):
    ssh = _ssh_for(
        {
            "subprojects/tools/ethtool/multiplex.json": SSHResult(
                exit_code=0, stdout=json.dumps(ETHTOOL_MULTIPLEX), stderr=""
            )
        }
    )
    _wire(monkeypatch, ssh)
    result = json.loads(await srv.get_tool_params(tool="ethtool", harness="crucible"))
    assert result["found"] is True
    args = {
        arg
        for spec in result["multiplex"]["validations"].values()
        for arg in spec["args"]
    }
    # Regression: the invented arg seen on PERF-EFF05D77 must not be valid.
    assert "interfaces" in args
    assert "interface" not in args


@pytest.mark.asyncio
async def test_get_tool_params_falls_back_to_repo_checkout(monkeypatch):
    ssh = _ssh_for(
        {
            "subprojects/tools/kernel/multiplex.json": SSHResult(
                exit_code=21, stdout="", stderr="realpath: missing"
            ),
            "repos/https:github.com:perftool-incubator/tool-kernel": SSHResult(
                exit_code=0, stdout=json.dumps(KERNEL_MULTIPLEX), stderr=""
            ),
        }
    )
    _wire(monkeypatch, ssh)
    result = json.loads(await srv.get_tool_params(tool="kernel", harness="crucible"))
    assert result["found"] is True
    assert result["multiplex"]["validations"]["generic_string"]["args"] == [
        "record-opts",
        "trace-cmd-record-opts",
    ]


@pytest.mark.asyncio
async def test_get_tool_params_redirects_when_multiplex_unreadable(monkeypatch):
    ssh = _ssh_for(
        {
            "multiplex.json": SSHResult(
                exit_code=21, stdout="", stderr="realpath: missing"
            )
        }
    )
    _wire(monkeypatch, ssh)
    result = json.loads(await srv.get_tool_params(tool="kernel", harness="crucible"))
    assert result["found"] is False
    assert result["reason_code"] == "controller_document_not_found"
    assert (
        "skill://software/controller/harness/crucible/tools/<name>" in result["message"]
    )


@pytest.mark.asyncio
async def test_get_tool_params_invalid_multiplex_json(monkeypatch):
    ssh = _ssh_for(
        {
            "subprojects/tools/kernel/multiplex.json": SSHResult(
                exit_code=0, stdout="<not json>", stderr=""
            )
        }
    )
    _wire(monkeypatch, ssh)
    result = json.loads(await srv.get_tool_params(tool="kernel", harness="crucible"))
    assert result["found"] is False
    assert result["reason_code"] == "controller_document_invalid"


@pytest.mark.asyncio
async def test_get_tool_params_rejects_traversal_name(monkeypatch):
    ssh = _ssh_for({})
    _wire(monkeypatch, ssh)
    result = json.loads(
        await srv.get_tool_params(tool="../../etc/passwd", harness="crucible")
    )
    assert result["found"] is False
    assert result["reason_code"] == "invalid_name"
    assert ssh.calls == []


@pytest.mark.asyncio
async def test_get_benchmark_params_returns_controller_multiplex(monkeypatch):
    ssh = _ssh_for(
        {
            "subprojects/benchmarks/iperf/multiplex.json": SSHResult(
                exit_code=0, stdout=json.dumps(IPERF_MULTIPLEX), stderr=""
            )
        }
    )
    _wire(monkeypatch, ssh)
    result = json.loads(
        await srv.get_benchmark_params(benchmark="iperf", harness="crucible")
    )
    assert result["found"] is True
    assert result["source"] == "controller_multiplex"
    assert "protocol" in {
        arg
        for spec in result["multiplex"]["validations"].values()
        for arg in spec["args"]
    }


@pytest.mark.asyncio
async def test_get_benchmark_params_flattens_validations(monkeypatch):
    """#1591: validators are inverted into an arg -> {validator, vals} table."""
    multiplex = {
        "presets": {"basic": [{"arg": "time", "vals": ["60"]}]},
        "validations": {
            "offload": {
                "description": "GSO/GRO",
                "args": ["gso", "gro"],
                "vals": "^(true|false)$",
            },
            "fanout": {"args": ["fanout-affinity"], "vals": "^[0-9,-]+$"},
        },
    }
    ssh = _ssh_for(
        {
            "subprojects/benchmarks/iperf/multiplex.json": SSHResult(
                exit_code=0, stdout=json.dumps(multiplex), stderr=""
            )
        }
    )
    _wire(monkeypatch, ssh)
    result = json.loads(
        await srv.get_benchmark_params(benchmark="iperf", harness="crucible")
    )
    params = result["parameters"]
    assert params["gso"]["validator"] == "offload"
    assert params["gro"]["vals"] == "^(true|false)$"
    assert params["fanout-affinity"]["validator"] == "fanout"
    assert result["parameter_count"] == 3
    assert result["presets"]["basic"] == {"time": ["60"]}
    # Invented args are still absent from the derived table.
    assert "udp-fanout-affinity" not in params


@pytest.mark.asyncio
async def test_get_benchmark_params_flatten_edge_cases(monkeypatch):
    """Edge cases in the validation->parameter inversion."""
    multiplex = {
        "presets": {
            "basic": [{"arg": "time", "vals": ["60"]}],
            "odd": [{"arg": "threads"}],
            "dictform": {"bitrate": "1G", "length": 16},
        },
        "validations": {
            # string args (not list) are accepted
            "scalar": {"args": "time", "vals": "^60$"},
            # array vals are preserved as alternatives
            "arr": {"args": ["length"], "vals": ["^16$", "^64$"]},
            # first validator wins on duplicate args (document order)
            "first": {"args": ["gso"], "vals": "^true$"},
            "second": {"args": ["gso"], "vals": "^(true|false)$"},
            # args entries that are not strings are skipped
            "junk": {"args": [123, None], "vals": "^x$"},
            # missing vals is fine
            "novals": {"args": ["fanout"]},
        },
    }
    ssh = _ssh_for(
        {
            "subprojects/benchmarks/iperf/multiplex.json": SSHResult(
                exit_code=0, stdout=json.dumps(multiplex), stderr=""
            )
        }
    )
    _wire(monkeypatch, ssh)
    result = json.loads(
        await srv.get_benchmark_params(benchmark="iperf", harness="crucible")
    )
    params = result["parameters"]
    assert params["time"] == {"validator": "scalar", "vals": "^60$"}
    assert params["length"]["vals"] == ["^16$", "^64$"]
    # first-wins on duplicate arg across validators
    assert params["gso"]["validator"] == "first"
    assert params["gso"]["vals"] == "^true$"
    # junk args skipped, no crash
    assert "123" not in params
    # missing vals -> no vals key, still present
    assert params["fanout"]["validator"] == "novals"
    assert "vals" not in params["fanout"]
    # presets: list form with missing vals -> None; dict form preserved
    assert result["presets"]["odd"] == {"threads": None}
    assert result["presets"]["dictform"] == {"bitrate": "1G", "length": 16}
    # message documents the alternatives-array and first-wins contract
    assert "alternative regex" in result["message"]
    assert "first validator wins" in result["message"]


@pytest.mark.asyncio
async def test_get_benchmark_params_rejects_traversal_name(monkeypatch):
    ssh = _ssh_for({})
    _wire(monkeypatch, ssh)
    result = json.loads(
        await srv.get_benchmark_params(benchmark="../escape", harness="crucible")
    )
    assert result["found"] is False
    assert result["reason_code"] == "invalid_name"
    assert ssh.calls == []


@pytest.mark.asyncio
async def test_get_benchmark_params_redirects_when_unreadable(monkeypatch):
    ssh = _ssh_for(
        {
            "multiplex.json": SSHResult(
                exit_code=21, stdout="", stderr="realpath: missing"
            )
        }
    )
    _wire(monkeypatch, ssh)
    result = json.loads(
        await srv.get_benchmark_params(benchmark="iperf", harness="crucible")
    )
    assert result["found"] is False
    assert result["reason_code"] == "controller_document_not_found"
    assert "get_skill_context" in result["message"]
    assert (
        "skill://software/controller/harness/crucible/benchmark/<name>"
        in result["message"]
    )


@pytest.mark.asyncio
async def test_read_controller_file_ok(monkeypatch):
    ssh = _ssh_for(
        {
            "subprojects/tools/kernel/multiplex.json": SSHResult(
                exit_code=0, stdout=json.dumps(KERNEL_MULTIPLEX), stderr=""
            )
        }
    )
    _wire(monkeypatch, ssh)
    result = json.loads(
        await srv.read_controller_file(
            host="10.26.9.243",
            remote_path="subprojects/tools/kernel/multiplex.json",
        )
    )
    assert result["status"] == "ok"
    assert "validations" in result["content"]
    assert result["truncated"] is False


@pytest.mark.asyncio
async def test_read_controller_file_absolute_path_under_root(monkeypatch):
    ssh = _ssh_for(
        {
            "subprojects/tools/kernel/multiplex.json": SSHResult(
                exit_code=0, stdout="{}", stderr=""
            )
        }
    )
    _wire(monkeypatch, ssh)
    result = json.loads(
        await srv.read_controller_file(
            host="10.26.9.243",
            remote_path="/opt/crucible/subprojects/tools/kernel/multiplex.json",
        )
    )
    assert result["status"] == "ok"
    assert result["path"] == "subprojects/tools/kernel/multiplex.json"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    [
        "/etc/passwd",
        "../../etc/passwd",
        "subprojects/../../etc/passwd",
        "subprojects/tools/../../../secrets/token",
        "",
    ],
)
async def test_read_controller_file_rejects_escapes(monkeypatch, path):
    ssh = _ssh_for({})
    _wire(monkeypatch, ssh)
    result = json.loads(
        await srv.read_controller_file(host="10.26.9.243", remote_path=path)
    )
    assert result["status"] == "rejected"
    assert result["reason_code"] == "path_outside_controller_root"
    assert ssh.calls == []


@pytest.mark.asyncio
async def test_read_controller_file_host_mismatch(monkeypatch):
    ssh = _ssh_for({})
    _wire(monkeypatch, ssh)
    result = json.loads(
        await srv.read_controller_file(
            host="10.0.0.1",
            remote_path="subprojects/tools/kernel/multiplex.json",
        )
    )
    assert result["status"] == "rejected"
    assert result["reason_code"] == "controller_mismatch"
    assert ssh.calls == []


@pytest.mark.asyncio
async def test_read_controller_file_reports_missing_file(monkeypatch):
    ssh = _ssh_for(
        {
            "multiplex.json": SSHResult(
                exit_code=21, stdout="", stderr="realpath: missing"
            )
        }
    )
    _wire(monkeypatch, ssh)
    result = json.loads(
        await srv.read_controller_file(
            host="10.26.9.243",
            remote_path="subprojects/tools/nonexistent/multiplex.json",
        )
    )
    assert result["status"] == "error"
    assert result["reason_code"] == "controller_document_not_found"


@pytest.mark.asyncio
async def test_crucible_service_probe_rejects_foreign_controller(monkeypatch):
    ssh = _ssh_for({})
    _wire(monkeypatch, ssh)
    result = json.loads(await srv.crucible_service_probe(controller="10.0.0.1"))
    assert result["status"] == "rejected"
    assert result["reason_code"] == "controller_mismatch"
    assert ssh.calls == []


@pytest.mark.asyncio
async def test_crucible_service_probe_returns_health(monkeypatch):
    class _Probe:
        async def probe(self, controller, **kwargs):
            return {
                "controller": controller,
                "classification": "healthy",
                "healthy": True,
                "listener": {"listening": True},
                "container": {"state": {"Status": "running"}},
                "health": {"status": "ok", "http_status": 200},
            }

    async def _context():
        return (_Probe(), "token", "https", "10.26.9.243", 8889, True)

    _wire(monkeypatch, _ssh_for({}))
    monkeypatch.setattr(srv, "_controller_diagnostic_context", _context)
    result = json.loads(await srv.crucible_service_probe(controller="10.26.9.243"))
    assert result["classification"] == "healthy"
    assert result["healthy"] is True


# ---------------------------------------------------------------------------
# Confined-reader contract: run the *actual generated script* against a local
# tree (mirrors tests/test_controller_host_reads.py). These tests fail if the
# confinement, the head -c bound, the exit-code contract, or the exclusions
# regress — none of which MockSSHExecutor can see.
# ---------------------------------------------------------------------------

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
    readlink -f -- "$p" || exit 1
  else
    echo "$p: No such file or directory" >&2
    exit 1
  fi
done
"""

import subprocess
from types import SimpleNamespace


class _ShimSSH:
    """Executes the generated controller script against a local tree."""

    def __init__(self, tmp_path) -> None:
        shim_dir = tmp_path / "shim"
        shim_dir.mkdir(exist_ok=True)
        shim = shim_dir / "realpath"
        shim.write_text(_REALPATH_SHIM)
        shim.chmod(0o755)
        self.env = dict(os.environ, PATH=f"{shim_dir}:{os.environ['PATH']}")
        self.calls: list[dict] = []

    async def run(self, host, command, timeout=30, **kwargs):
        self.calls.append({"host": host, "command": command, "kwargs": kwargs})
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
    (root / "subprojects" / "tools" / "kernel").mkdir(parents=True)
    (root / "subprojects" / "tools" / "kernel" / "multiplex.json").write_text(
        json.dumps(KERNEL_MULTIPLEX) + "\n" + "x" * 1000
    )
    (root / "secrets").mkdir()
    (root / "secrets" / "token.txt").write_text("secret")
    (root / "escape").symlink_to("/etc")
    (root / "docs").mkdir()
    return root


@pytest.mark.asyncio
async def test_confined_read_head_bound(controller_tree, tmp_path):
    from agents.server_utils import read_controller_file_ssh

    ssh = _ShimSSH(tmp_path)
    result = await read_controller_file_ssh(
        ssh,
        "controller",
        str(controller_tree),
        "subprojects/tools/kernel/multiplex.json",
        max_bytes=10,
    )
    assert result.exit_code == 0
    assert len(result.stdout) == 10
    assert "realpath" in ssh.calls[0]["command"]
    assert "head -c 10" in ssh.calls[0]["command"]
    assert ssh.calls[0]["kwargs"].get("mutating") is False


@pytest.mark.asyncio
async def test_confined_read_rejects_directory(controller_tree, tmp_path):
    from agents.server_utils import read_controller_file_ssh

    ssh = _ShimSSH(tmp_path)
    result = await read_controller_file_ssh(
        ssh, "controller", str(controller_tree), "subprojects/tools/kernel"
    )
    assert result.exit_code == 23


@pytest.mark.asyncio
async def test_confined_read_missing_file(controller_tree, tmp_path):
    from agents.server_utils import read_controller_file_ssh

    ssh = _ShimSSH(tmp_path)
    result = await read_controller_file_ssh(
        ssh, "controller", str(controller_tree), "subprojects/tools/nope.json"
    )
    assert result.exit_code == 21


@pytest.mark.asyncio
async def test_confined_read_missing_root(tmp_path):
    from agents.server_utils import read_controller_file_ssh

    ssh = _ShimSSH(tmp_path)
    result = await read_controller_file_ssh(
        ssh, "controller", str(tmp_path / "does-not-exist"), "x.json"
    )
    assert result.exit_code == 20


@pytest.mark.asyncio
async def test_confined_read_exclusion(controller_tree, tmp_path):
    from agents.server_utils import read_controller_file_ssh

    ssh = _ShimSSH(tmp_path)
    result = await read_controller_file_ssh(
        ssh, "controller", str(controller_tree), "secrets/token.txt"
    )
    assert result.exit_code == 27


@pytest.mark.asyncio
async def test_confined_read_symlink_escape(controller_tree, tmp_path):
    from agents.server_utils import read_controller_file_ssh

    ssh = _ShimSSH(tmp_path)
    result = await read_controller_file_ssh(
        ssh, "controller", str(controller_tree), "escape/passwd"
    )
    assert result.exit_code == 22


# ---------------------------------------------------------------------------
# Tool-level edge paths
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_read_controller_file_truncates_at_max_bytes(monkeypatch):
    ssh = _ssh_for(
        {"multiplex.json": SSHResult(exit_code=0, stdout="x" * 5000, stderr="")}
    )
    _wire(monkeypatch, ssh)
    result = json.loads(
        await srv.read_controller_file(
            host="10.26.9.243",
            remote_path="subprojects/tools/kernel/multiplex.json",
            max_bytes=100,
        )
    )
    assert result["status"] == "ok"
    assert result["truncated"] is True
    assert len(result["content"]) == 100
    assert result["size_bytes"] == 100
    # one byte past the cap was requested to detect truncation
    assert "head -c 101" in ssh.calls[0]["command"]


@pytest.mark.asyncio
async def test_read_controller_file_max_bytes_clamped(monkeypatch):
    ssh = _ssh_for({"multiplex.json": SSHResult(exit_code=0, stdout="{}", stderr="")})
    _wire(monkeypatch, ssh)
    result = json.loads(
        await srv.read_controller_file(
            host="10.26.9.243",
            remote_path="subprojects/tools/kernel/multiplex.json",
            max_bytes=10**9,
        )
    )
    assert result["status"] == "ok"
    assert f"head -c {(1 << 20) + 1}" in ssh.calls[0]["command"]


@pytest.mark.asyncio
async def test_read_controller_file_redacts_registered_secret(monkeypatch):
    # Use a unique ticket id and secret value: the shared redactor registry
    # is process-global and has no unregister API.
    from providers.redaction import get_shared_redactor

    ticket_id = "PERF-DEADBEEF"
    secret = "s3cr3t-DEADBEEF-value-abc123"
    get_shared_redactor().register(ticket_id, "unittest-secret", secret)

    ssh = _ssh_for(
        {
            "multiplex.json": SSHResult(
                exit_code=0,
                stdout='{"note": "s3cr3t-DEADBEEF-value-abc123"}',
                stderr="",
            )
        }
    )
    _wire(monkeypatch, ssh)
    monkeypatch.setattr(
        srv,
        "_ticket",
        {
            "id": ticket_id,
            "custom_fields": {
                "directives": {"harness": "crucible"},
                "ssh_hardware_ips": {"controller": "10.26.9.243"},
            },
        },
    )
    result = json.loads(
        await srv.read_controller_file(
            host="10.26.9.243",
            remote_path="subprojects/tools/kernel/multiplex.json",
        )
    )
    assert result["status"] == "ok"
    assert secret not in result["content"]
    # size_bytes reflects the post-redaction content, not the raw file.
    assert result["size_bytes"] == len(result["content"].encode("utf-8"))


@pytest.mark.asyncio
async def test_read_controller_file_empty_root_rejected(monkeypatch):
    monkeypatch.setenv("CRUCIBLE_HOME", "/")
    ssh = _ssh_for({})
    _wire(monkeypatch, ssh)
    result = json.loads(
        await srv.read_controller_file(host="10.26.9.243", remote_path="/etc/passwd")
    )
    assert result["status"] == "rejected"
    assert result["reason_code"] == "path_outside_controller_root"


@pytest.mark.asyncio
async def test_crucible_service_probe_unavailable_without_adapter(monkeypatch):
    _wire(monkeypatch, _ssh_for({}))
    monkeypatch.setattr(srv, "_crucible_mcp", None)
    result = json.loads(await srv.crucible_service_probe(controller="10.26.9.243"))
    assert result["status"] == "unavailable"
    assert result["reason_code"] == "probe_unavailable"


@pytest.mark.asyncio
async def test_crucible_service_probe_raising_probe(monkeypatch):
    class _Probe:
        async def probe(self, controller, **kwargs):
            raise RuntimeError("boom")

    async def _context():
        return (_Probe(), "token", "https", "10.26.9.243", 8889, True)

    _wire(monkeypatch, _ssh_for({}))
    monkeypatch.setattr(srv, "_controller_diagnostic_context", _context)
    result = json.loads(await srv.crucible_service_probe(controller="10.26.9.243"))
    assert result["status"] == "error"
    assert result["reason_code"] == "service_probe_failed"


@pytest.mark.asyncio
async def test_multiplex_oversized_file_reports_too_large(monkeypatch):
    big = json.dumps(
        {"validations": {"v": {"args": ["x"], "vals": ".+", "pad": "y" * (300 * 1024)}}}
    )
    ssh = _ssh_for(
        {
            "subprojects/tools/kernel/multiplex.json": SSHResult(
                exit_code=0, stdout=big, stderr=""
            )
        }
    )
    _wire(monkeypatch, ssh)
    result = json.loads(await srv.get_tool_params(tool="kernel", harness="crucible"))
    assert result["found"] is False
    assert result["reason_code"] == "controller_document_too_large"


# ---------------------------------------------------------------------------
# Exact-boundary truncation contract
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_read_controller_file_exact_max_bytes_not_truncated(monkeypatch):
    # The reader asks for max_bytes + 1; a remote returning exactly
    # max_bytes must report truncated=False.
    ssh = _ssh_for(
        {"multiplex.json": SSHResult(exit_code=0, stdout="x" * 100, stderr="")}
    )
    _wire(monkeypatch, ssh)
    result = json.loads(
        await srv.read_controller_file(
            host="10.26.9.243",
            remote_path="subprojects/tools/kernel/multiplex.json",
            max_bytes=100,
        )
    )
    assert result["status"] == "ok"
    assert result["truncated"] is False
    assert result["size_bytes"] == 100


# ---------------------------------------------------------------------------
# Reader exit-code -> reason_code mapping (tool level); the confined-reader
# section above covers the exit codes themselves.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exit_code,reason_code",
    [
        (20, "controller_root_unavailable"),
        (22, "controller_path_outside_root"),
        (23, "controller_path_is_directory"),
        (24, "controller_path_not_file"),
        (25, "controller_path_inaccessible"),
        (26, "controller_read_failed"),
        (27, "controller_path_excluded"),
    ],
)
async def test_read_controller_file_maps_reader_exit_codes(
    monkeypatch, exit_code, reason_code
):
    ssh = _ssh_for(
        {"multiplex.json": SSHResult(exit_code=exit_code, stdout="", stderr="")}
    )
    _wire(monkeypatch, ssh)
    result = json.loads(
        await srv.read_controller_file(
            host="10.26.9.243",
            remote_path="subprojects/tools/kernel/multiplex.json",
        )
    )
    assert result["status"] == "error"
    assert result["reason_code"] == reason_code
    assert result["path"] == "subprojects/tools/kernel/multiplex.json"


# ---------------------------------------------------------------------------
# Fallback candidate semantics
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tool_params_non_missing_error_stops_fallback(monkeypatch):
    # A transport/read failure (not a clean "missing") must not fall through
    # to the repo-checkout candidate.
    ssh = _ssh_for(
        {
            "subprojects/tools/kernel/multiplex.json": SSHResult(
                exit_code=26, stdout="", stderr="head: read error"
            )
        }
    )
    _wire(monkeypatch, ssh)
    result = json.loads(await srv.get_tool_params(tool="kernel", harness="crucible"))
    assert result["found"] is False
    assert result["reason_code"] == "controller_read_failed"
    assert len(ssh.calls) == 1
    assert all("repos/https" not in call["command"] for call in ssh.calls)


@pytest.mark.asyncio
async def test_tool_params_excluded_candidates_never_reach_ssh(monkeypatch):
    # Candidates whose names trip the path exclusions ("token") are rejected
    # locally before any SSH call is attempted.
    ssh = _ssh_for({})
    _wire(monkeypatch, ssh)
    result = json.loads(
        await srv.get_tool_params(tool="tokencounter", harness="crucible")
    )
    assert result["found"] is False
    assert result["reason_code"] == "invalid_controller_path"
    assert ssh.calls == []


# ---------------------------------------------------------------------------
# Redaction covers dict keys, not just string leaves
# ---------------------------------------------------------------------------


def test_redact_payload_strings_redacts_dict_keys(monkeypatch):
    from providers.redaction import get_shared_redactor

    ticket_id = "PERF-DEADBEEF"
    secret = "s3cr3t-KEY-DEADBEEF-xyz"
    get_shared_redactor().register(ticket_id, "unittest-key", secret)
    monkeypatch.setattr(
        srv,
        "_ticket",
        {
            "id": ticket_id,
            "custom_fields": {
                "directives": {"harness": "crucible"},
                "ssh_hardware_ips": {"controller": "10.26.9.243"},
            },
        },
    )
    result = srv._redact_payload_strings({secret: "value", 42: "numeric-key"})
    assert secret not in result
    assert result["[REDACTED:unittest-key]"] == "value"
    assert result["42"] == "numeric-key"


@pytest.mark.asyncio
async def test_read_controller_file_empty_root_rejects_relative_path(monkeypatch):
    # CRUCIBLE_HOME="/" would confine nothing; relative paths must be
    # rejected too, not just absolute ones.
    monkeypatch.setenv("CRUCIBLE_HOME", "/")
    ssh = _ssh_for({})
    _wire(monkeypatch, ssh)
    result = json.loads(
        await srv.read_controller_file(
            host="10.26.9.243",
            remote_path="subprojects/tools/kernel/multiplex.json",
        )
    )
    assert result["status"] == "rejected"
    assert result["reason_code"] == "path_outside_controller_root"
    assert ssh.calls == []


# ---------------------------------------------------------------------------
# Confined reader: fifo and unreadable-file exits (24/25)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_confined_read_fifo_is_not_regular_file(controller_tree, tmp_path):
    from agents.server_utils import read_controller_file_ssh

    os.mkfifo(controller_tree / "pipe")
    ssh = _ShimSSH(tmp_path)
    result = await read_controller_file_ssh(
        ssh, "controller", str(controller_tree), "pipe"
    )
    assert result.exit_code == 24


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read any file")
@pytest.mark.asyncio
async def test_confined_read_unreadable_file(controller_tree, tmp_path):
    from agents.server_utils import read_controller_file_ssh

    locked = controller_tree / "docs" / "locked.json"
    locked.write_text("{}")
    locked.chmod(0o000)
    try:
        ssh = _ShimSSH(tmp_path)
        result = await read_controller_file_ssh(
            ssh, "controller", str(controller_tree), "docs/locked.json"
        )
        assert result.exit_code == 25
    finally:
        locked.chmod(0o600)  # allow tmp cleanup
