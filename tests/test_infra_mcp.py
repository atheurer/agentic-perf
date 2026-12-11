"""Integration tests for the infra MCP server and multi-server MCP client."""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

import pytest

from agents.mcp_client import AgentMCPClient


@pytest.fixture
def mock_infra_server(tmp_path: Path) -> Path:
    """Minimal infra MCP server that doesn't require real SSH or secrets."""
    script = tmp_path / "mock_infra.py"
    script.write_text(
        textwrap.dedent("""\
        import json
        from fastmcp import FastMCP

        mcp = FastMCP("infra-test")

        _context = {"ready": False, "user": None}

        @mcp.tool()
        async def set_ssh_context(ticket_id: str) -> str:
            \"\"\"Set SSH context from ticket.\"\"\"
            _context["ready"] = True
            _context["user"] = "root"
            return json.dumps({
                "status": "ok",
                "ssh_user": "root",
                "has_key": True,
            })

        @mcp.tool()
        async def check_host(host: str) -> str:
            \"\"\"Check host connectivity.\"\"\"
            if not _context["ready"]:
                return json.dumps({"error": "SSH context not set"})
            return json.dumps({
                "reachable": True,
                "host": host,
                "system_info": "mockhost\\nNAME=MockOS\\n4\\n16",
            })

        @mcp.tool()
        async def write_remote_file(host: str, remote_path: str, content: str) -> str:
            \"\"\"Write file to remote host.\"\"\"
            return json.dumps({
                "success": True,
                "remote_path": remote_path,
                "bytes_written": len(content),
            })

        @mcp.tool()
        async def read_remote_file(host: str, remote_path: str, max_bytes: int = 10000) -> str:
            \"\"\"Read file from remote host.\"\"\"
            return json.dumps({
                "exit_code": 0,
                "stdout": f"mock content of {remote_path}",
            })

        @mcp.tool()
        async def list_controller_userenvs(controller: str) -> str:
            return json.dumps({
                "controller": controller,
                "source": "crucible_mcp",
                "official": [{"name": "fedora44", "label": "Fedora 44"}],
                "external": [],
                "deprecated": [],
            })

        @mcp.tool()
        async def read_remote_dir(host: str, remote_path: str, max_mb: int = 100) -> str:
            \"\"\"Copy a remote directory to a local temp directory.\"\"\"
            return json.dumps({"success": True, "local_path": "/tmp/remote-dir-mock"})

        @mcp.tool()
        async def get_ethtool_info(host: str, iface: str, mode: str = "features") -> str:
            \"\"\"Get ethtool info for a NIC.\"\"\"
            return json.dumps({"exit_code": 0, "stdout": f"mock ethtool {mode} for {iface}"})

        @mcp.tool()
        async def get_sysctl_values(host: str, params: list) -> str:
            \"\"\"Read sysctl parameter values.\"\"\"
            return json.dumps({"exit_code": 0, "stdout": "net.core.rmem_max = 4194304"})

        @mcp.tool()
        async def get_hardware_topology(host: str, iface: str = None, socket: int = None) -> str:
            \"\"\"Discover comprehensive hardware topology for a host.\"\"\"
            return json.dumps({"host": host, "iface": iface, "socket": socket, "total_cpus": 2})

        @mcp.tool()
        async def get_cache_topology(host: str, socket: int = None) -> str:
            \"\"\"Discover CPU cache / CCD topology for a host.\"\"\"
            return json.dumps({"host": host, "socket": socket, "ccds": {"0": [0, 1]}, "domains": [], "total_ccds": 1, "total_cpus": 2})

        @mcp.tool()
        async def verify_ssh_path(host: str, target_host: str) -> str:
            \"\"\"Verify SSH reachability from one host to another.\"\"\"
            return json.dumps({"reachable": True, "from": host, "to": target_host, "hostname": "mock-host"})

        @mcp.tool()
        async def list_interfaces(host: str) -> str:
            \"\"\"List UP network interfaces.\"\"\"
            return json.dumps([{"iface": "eth0", "state": "UP", "addresses": ["10.0.0.1/24"]}])

        @mcp.tool()
        async def deploy_secret(host: str, secret_path: str, remote_path: str) -> str:
            \"\"\"Deploy secret to remote host.\"\"\"
            return json.dumps({
                "success": True,
                "secret_path": secret_path,
                "remote_path": remote_path,
            })

        @mcp.tool()
        async def transfer_file(host: str, local_path: str, remote_path: str, direction: str = "push") -> str:
            \"\"\"Transfer file via SCP.\"\"\"
            return json.dumps({
                "success": True,
                "direction": direction,
            })

        @mcp.tool()
        async def check_hosts(hosts: list) -> str:
            \"\"\"Batch check hosts.\"\"\"
            results = {}
            reachable = []
            for h in hosts:
                results[h] = {"host": h, "reachable": True, "system_info": "mock"}
                reachable.append(h)
            return json.dumps({"results": results, "reachable": reachable, "unreachable": []})

        @mcp.tool()
        async def test_port_connectivity(server_ssh_host: str, client_ssh_host: str, server_test_ip: str, port: int, client_test_ip: str = "", timeout: int = 10) -> str:
            \"\"\"Test port connectivity.\"\"\"
            tests = [{"direction": f"client -> server:{port}", "port": port, "reachable": True, "error": ""}]
            return json.dumps({"all_reachable": True, "tests": tests})

        if __name__ == "__main__":
            mcp.run()
    """)
    )
    return script


@pytest.fixture
def mock_triage_server(tmp_path: Path) -> Path:
    """Minimal triage server for multi-server testing."""
    script = tmp_path / "mock_triage.py"
    script.write_text(
        textwrap.dedent("""\
        import json
        from fastmcp import FastMCP

        mcp = FastMCP("triage-test")

        @mcp.tool()
        async def list_benchmarks() -> str:
            \"\"\"List benchmarks.\"\"\"
            return json.dumps([{"name": "uperf", "description": "network test"}])

        @mcp.tool()
        async def resolve_benchmark(description: str) -> str:
            \"\"\"Resolve a benchmark.\"\"\"
            return json.dumps({"matched_suite": "uperf"})

        if __name__ == "__main__":
            mcp.run()
    """)
    )
    return script


@pytest.mark.asyncio
async def test_infra_server_tools(mock_infra_server: Path):
    """Verify infra server exposes all expected tools."""
    client = AgentMCPClient()
    await client.connect(str(mock_infra_server), name="infra")
    try:
        tools = await client.list_tools()
        names = {t.name for t in tools}
        expected = {
            "set_ssh_context",
            "check_host",
            "check_hosts",
            "write_remote_file",
            "read_remote_file",
            "list_controller_userenvs",
            "read_remote_dir",
            "get_ethtool_info",
            "get_sysctl_values",
            "get_hardware_topology",
            "get_cache_topology",
            "verify_ssh_path",
            "list_interfaces",
            "deploy_secret",
            "transfer_file",
            "test_port_connectivity",
        }
        assert expected == names
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_infra_set_context_then_check_host(mock_infra_server: Path):
    """Verify set_ssh_context enables subsequent SSH operations."""
    client = AgentMCPClient()
    await client.connect(str(mock_infra_server), name="infra")
    try:
        result = await client.call_tool(
            "set_ssh_context",
            {"ticket_id": "PERF-TEST"},
        )
        ctx = json.loads(result)
        assert ctx["status"] == "ok"
        assert ctx["ssh_user"] == "root"

        result = await client.call_tool("check_host", {"host": "10.0.0.1"})
        host_info = json.loads(result)
        assert host_info["reachable"] is True
        assert host_info["host"] == "10.0.0.1"
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_infra_write_read_file(mock_infra_server: Path):
    client = AgentMCPClient()
    await client.connect(str(mock_infra_server), name="infra")
    try:
        result = await client.call_tool(
            "write_remote_file",
            {
                "host": "10.0.0.1",
                "remote_path": "/tmp/test.yaml",
                "content": "key: value\n",
            },
        )
        data = json.loads(result)
        assert data["success"] is True
        assert data["bytes_written"] == 11

        result = await client.call_tool(
            "read_remote_file",
            {"host": "10.0.0.1", "remote_path": "/tmp/test.yaml"},
        )
        data = json.loads(result)
        assert data["exit_code"] == 0
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_infra_deploy_secret(mock_infra_server: Path):
    client = AgentMCPClient()
    await client.connect(str(mock_infra_server), name="infra")
    try:
        result = await client.call_tool(
            "deploy_secret",
            {
                "host": "10.0.0.1",
                "secret_path": "crucible/token.json",
                "remote_path": "/root/token.json",
            },
        )
        data = json.loads(result)
        assert data["success"] is True
        assert data["secret_path"] == "crucible/token.json"
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_multi_server_routing(mock_triage_server: Path, mock_infra_server: Path):
    """Verify multi-server client merges tools and routes calls correctly."""
    client = AgentMCPClient()
    await client.connect(str(mock_triage_server), name="triage")
    await client.connect(str(mock_infra_server), name="infra")
    try:
        tools = await client.list_tools()
        names = {t.name for t in tools}
        assert "list_benchmarks" in names
        assert "resolve_benchmark" in names
        assert "set_ssh_context" in names
        assert "get_ethtool_info" in names
        assert "get_cache_topology" in names
        assert len(names) == 18

        result = await client.call_tool("list_benchmarks", {})
        benchmarks = json.loads(result)
        assert benchmarks[0]["name"] == "uperf"

        result = await client.call_tool("set_ssh_context", {"ticket_id": "PERF-TEST"})
        ctx = json.loads(result)
        assert ctx["status"] == "ok"
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_multi_server_tool_conflict(tmp_path: Path):
    """Duplicate tool names across servers are skipped, first registration wins."""
    server_a = tmp_path / "server_a.py"
    server_b = tmp_path / "server_b.py"

    for script in (server_a, server_b):
        script.write_text(
            textwrap.dedent("""\
            from fastmcp import FastMCP
            mcp = FastMCP("dup-test")

            @mcp.tool()
            async def duplicate_tool() -> str:
                \"\"\"Duplicate.\"\"\"
                return "ok"

            if __name__ == "__main__":
                mcp.run()
        """)
        )

    client = AgentMCPClient()
    await client.connect(str(server_a), name="a")
    # A second server that re-exposes the same tool name is still connected, but
    # the duplicate is skipped so the first server keeps routing for that name.
    await client.connect(str(server_b), name="b")
    assert client._tool_routing.get("duplicate_tool") == "a"
    assert "b" in client._servers
    await client.disconnect()


@pytest.mark.asyncio
async def test_multi_server_disconnect_all(
    mock_triage_server: Path, mock_infra_server: Path
):
    """Verify disconnect clears all servers and routing."""
    client = AgentMCPClient()
    await client.connect(str(mock_triage_server), name="triage")
    await client.connect(str(mock_infra_server), name="infra")
    assert len(client._servers) == 2
    assert len(client._tool_routing) == 18

    await client.disconnect()
    assert len(client._servers) == 0
    assert len(client._tool_routing) == 0


@pytest.mark.asyncio
async def test_base_agent_mcp_dispatch_multi_server():
    """Verify AgentBase._execute_tool works with multi-server MCP client."""
    from unittest.mock import AsyncMock, MagicMock

    from agents.base import AgentBase
    from providers.llm.base import ToolCall, ToolDefinition

    class _TestAgent(AgentBase):
        def _system_prompt(self, ticket):
            return "test"

        def _build_messages(self, ticket):
            return []

        async def _handle_completion(self, ticket_id, response):
            pass

    agent = _TestAgent(
        agent_name="test",
        llm_provider=MagicMock(),
        state_store_url="http://localhost:9999",
        tools=[
            ToolDefinition(
                name="local_tool",
                description="",
                input_schema={"type": "object"},
                owner_harness=None,
            ),
            ToolDefinition(
                name="check_host",
                description="",
                input_schema={"type": "object"},
                owner_harness=None,
            ),
        ],
        tool_handlers={"local_tool": AsyncMock(return_value="local ok")},
    )

    mock_mcp = AsyncMock()
    mock_mcp.call_tool = AsyncMock(return_value='{"remote": "ok"}')
    agent._mcp = mock_mcp

    local_result = await agent._execute_tool(
        ToolCall(id="1", name="local_tool", input={})
    )
    assert local_result.content == "local ok"
    mock_mcp.call_tool.assert_not_called()

    remote_result = await agent._execute_tool(
        ToolCall(id="2", name="check_host", input={"host": "10.0.0.1"})
    )
    assert remote_result.content == '{"remote": "ok"}'
    mock_mcp.call_tool.assert_called_once()
