"""Provisioning and resource SSH tools resolve ticket-owned host handles."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


def _ticket():
    return {
        "id": "PERF-1490",
        "status": "executing_benchmark",
        "custom_fields": {
            "assigned_hardware_ips": {"controller": "controller.example.test"},
            "host_bindings": {
                "H1": {
                    "host": "endpoint.example.test",
                    "roles": ["client"],
                    "provenance": {
                        "source": "crucible_get_local_run_metadata",
                        "source_id": "crucible:controller.example.test:run-1",
                    },
                }
            },
        },
    }


@pytest.mark.asyncio
async def test_provisioning_host_lists_and_target_objects_resolve_and_redact(
    monkeypatch,
):
    import agents.provisioning.server as server

    monkeypatch.setenv("TICKET_ID", "PERF-1490")
    ticket = _ticket()
    ticket["custom_fields"]["assigned_hardware_ips"]["targets"] = [
        "endpoint.example.test"
    ]
    ticket["custom_fields"]["directives"] = {"package_mutation": {"target": "allow"}}

    async def active(_ticket_id: str) -> dict:
        return ticket

    monkeypatch.setattr(server, "assert_ticket_active", active)
    monkeypatch.setattr(server, "_ensure_init", _no_init)
    seen: list[str] = []

    async def check_one(host: str) -> dict:
        seen.append(host)
        return {"host": host, "status": "ready"}

    async def install_one(host: str, packages: list[str]) -> dict:
        seen.append(host)
        return {"host": host, "packages": packages, "status": "success"}

    monkeypatch.setattr(server, "_check_host_prerequisites_one", check_one)
    monkeypatch.setattr(server, "_install_packages_one", install_one)

    async def query(host: str, packages: list[str]):
        # install_packages queries observed state before gating (#1583) so
        # an already-present package on a read_only host raises no question.
        return [], list(packages), []

    monkeypatch.setattr(server, "_query_packages_with_evidence", query)

    checks = json.loads(await server.check_host_prerequisites(["host_ref:H1"]))
    installs = json.loads(
        await server.install_packages([{"host": "host_ref:H1", "packages": ["iperf3"]}])
    )
    exact_identity = json.loads(
        await server.check_host_prerequisites(["endpoint.example.test"])
    )
    arbitrary_identity = json.loads(
        await server.check_host_prerequisites(["unassigned.example.test"])
    )

    assert seen == [
        "endpoint.example.test",
        "endpoint.example.test",
        "endpoint.example.test",
    ]
    assert arbitrary_identity["status"] == "rejected"
    assert arbitrary_identity["reason_code"] == "host_identity_unresolved"
    assert "endpoint.example.test" not in json.dumps([checks, installs])
    assert "host_ref:H1" in json.dumps([checks, installs])
    assert exact_identity["results"]["endpoint.example.test"]["status"] == "ready"


@pytest.mark.asyncio
async def test_provisioning_host_reference_fails_closed_when_registry_is_missing(
    monkeypatch,
):
    import agents.provisioning.server as server

    monkeypatch.setenv("TICKET_ID", "PERF-1490")
    ticket = _ticket()
    ticket["custom_fields"]["host_bindings"] = {}

    async def active_without_bindings(_ticket_id):
        return ticket

    monkeypatch.setattr(server, "assert_ticket_active", active_without_bindings)
    monkeypatch.setattr(server, "_ensure_init", _no_init)

    result = json.loads(await server.check_host_prerequisites(["host_ref:H1"]))
    assert result["status"] == "rejected"
    assert result["reason_code"] == "host_identity_unresolved"


@pytest.mark.asyncio
async def test_controller_reference_resolves_only_for_controller_role(monkeypatch):
    import agents.provisioning.server as server

    monkeypatch.setenv("TICKET_ID", "PERF-1490")
    ticket = _ticket()
    ticket["custom_fields"]["host_bindings"]["H2"] = {
        "host": "controller.example.test",
        "roles": ["controller"],
        "provenance": {
            "source": "resource_allocation",
            "source_id": "allocation-1",
        },
    }

    async def active_ticket(_ticket_id):
        return ticket

    class SSH:
        def __init__(self):
            self.calls = []

        async def run(self, host, command, **_kwargs):
            self.calls.append((host, command))
            return SimpleNamespace(exit_code=0, stdout="1\n", stderr="")

    ssh = SSH()
    monkeypatch.setattr(server, "assert_ticket_active", active_ticket)
    monkeypatch.setattr(server, "_ensure_init", _no_init)
    monkeypatch.setattr(server, "_ssh", ssh)

    result = json.loads(
        await server.check_crucible_coordination_ports(
            ["host_ref:H1"], "host_ref:H2", ports=[6379]
        )
    )
    wrong_role = json.loads(
        await server.check_crucible_coordination_ports(
            ["host_ref:H1"], "host_ref:H1", ports=[6379]
        )
    )

    assert ssh.calls == [
        (
            "endpoint.example.test",
            "timeout 3 bash -c '</dev/tcp/controller.example.test/6379' "
            ">/dev/null 2>&1; echo $?",
        )
    ]
    assert result["controller"] == "host_ref:H2"
    assert "endpoint.example.test" not in json.dumps(result)
    assert "controller.example.test" not in json.dumps(result)
    assert wrong_role["status"] == "rejected"
    assert wrong_role["reason_code"] == "host_identity_unresolved"


@pytest.mark.asyncio
async def test_provisioning_direct_hosts_keep_true_no_ticket_compatibility(monkeypatch):
    import agents.provisioning.server as server

    monkeypatch.delenv("TICKET_ID", raising=False)
    monkeypatch.setattr(server, "_ticket", {})
    monkeypatch.setattr(server, "_ensure_init", _no_init)
    seen: list[str] = []

    async def check_one(host: str) -> dict:
        seen.append(host)
        return {"host": host, "status": "ready"}

    monkeypatch.setattr(server, "_check_host_prerequisites_one", check_one)
    result = json.loads(
        await server.check_host_prerequisites(["lab-host.example.test"])
    )

    assert result["summary"] == "1 host(s): 1 success, 0 skipped, 0 failed"
    assert seen == ["lab-host.example.test"]


@pytest.mark.asyncio
async def test_resource_validate_host_resolves_handle_before_ssh_and_redacts_result(
    monkeypatch,
):
    import agents.resource.server as server

    monkeypatch.setenv("TICKET_ID", "PERF-1490")
    monkeypatch.setattr(server, "assert_ticket_active", _active_ticket)
    monkeypatch.setattr(server, "_ensure_init", _no_init)
    ssh = _ResourceSSH()
    monkeypatch.setattr(server, "_ssh", ssh)

    result = json.loads(await server.validate_host("host_ref:H1"))

    assert ssh.hosts
    assert set(ssh.hosts) == {"endpoint.example.test"}
    assert result["host"] == "host_ref:H1"
    assert result["message"] == "Host endpoint.example.test validated via SSH"
    assert result["host"] == "host_ref:H1"

    ssh.hosts.clear()
    unauthorized = json.loads(await server.validate_host("unassigned.example.test"))
    assert unauthorized["status"] == "rejected"
    assert ssh.hosts == []

    exact = json.loads(await server.validate_host("endpoint.example.test"))
    assert exact["reachable"] is True
    assert set(ssh.hosts) == {"endpoint.example.test"}


async def _active_ticket(_ticket_id=None):
    return _ticket()


async def _no_init():
    return None


class _ResourceSSH:
    def __init__(self):
        self.hosts: list[str] = []

    async def run(self, host: str, command: str, **_kwargs):
        self.hosts.append(host)
        if command == "echo SSH_OK":
            stdout = "SSH_OK"
        elif command.startswith("hostname -f"):
            stdout = "endpoint.example.test\nRHEL 9\n16\n128"
        else:
            stdout = ""
        return SimpleNamespace(exit_code=0, stdout=stdout, stderr="")


def test_agent_registry_writers_have_fixed_application_sources() -> None:
    writers = {}
    for path in (Path(__file__).parents[1] / "agents").rglob("*.py"):
        code = path.read_text()
        assert "authorized_operator_correction" not in code
        if "/host-bindings" not in code:
            continue
        for call in ast.walk(ast.parse(code)):
            if not isinstance(call, ast.Call) or not isinstance(
                call.func, ast.Attribute
            ):
                continue
            if call.func.attr != "patch" or "/host-bindings" not in ast.unparse(
                call.args[0]
            ):
                continue
            payload = next(kw.value for kw in call.keywords if kw.arg == "json")
            assert isinstance(payload, ast.Dict)
            keys = [ast.literal_eval(key) for key in payload.keys]
            source = ast.literal_eval(payload.values[keys.index("source")])
            writers.setdefault(path.parent.name, []).append(source)
    assert writers == {
        "benchmark": ["crucible_run_config"],
        "triage": ["ticket_allocation"],
        "resource": ["resource_allocation"],
    }
