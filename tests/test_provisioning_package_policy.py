"""Exercise authorization through the same ticket-bound tools used on retries."""

import json
from unittest.mock import AsyncMock

import pytest

from agents.provisioning import server
from agents.provisioning.agent import ProvisioningAgent
from orchestrator.main import _prepare_step_overrides
from state_store.models import CreateTicketRequest
from state_store.store import TicketStore
from tests.conftest import MockSkillProvider, MockSSHExecutor, SSHResult


@pytest.fixture
def provision(monkeypatch):
    ssh = MockSSHExecutor({"rpm -q": SSHResult(exit_code=1, stdout="")})
    monkeypatch.setattr(server, "_ssh", ssh)
    monkeypatch.setattr(server, "_skill_provider", MockSkillProvider())
    monkeypatch.setattr(server, "_initialized", True)
    fields = {
        "assigned_hardware_ips": {"controller": "ctrl", "targets": ["sut"]},
        "host_bindings": {
            "H1": {"host": "ctrl", "ssh_host": "ctrl-ssh", "roles": ["controller"]},
            "H2": {"host": "sut", "ssh_host": "sut-ssh", "roles": ["client"]},
        },
        "ssh_hardware_ips": {"controller": "ctrl-ssh", "targets": ["sut-ssh"]},
        "directives": {},
    }
    monkeypatch.setenv("TICKET_ID", "PERF-1524")
    monkeypatch.setattr(
        server,
        "_ticket",
        {"custom_fields": {"assigned_hardware_ips": {"controller": "sut-ssh"}}},
    )
    monkeypatch.setattr(
        server,
        "assert_ticket_active",
        AsyncMock(return_value={"custom_fields": fields}),
    )
    return fields, ssh


@pytest.mark.asyncio
async def test_mixed_prerequisites_and_explicit_target_grant(provision):
    fields, ssh = provision
    result = await server.ensure_prerequisites(
        ["host_ref:H1", "host_ref:H2"], controller_host="host_ref:H1"
    )
    assert result.is_error
    payload = json.loads(result.content[0].text)
    assert payload["summary"] == "2 host(s): 1 success, 1 skipped, 0 failed"
    assert payload["results"]["host_ref:H1"]["newly_installed"] == ["nmap-ncat"]
    target = payload["results"]["host_ref:H2"]
    assert target["missing_packages"] == ["nmap-ncat"]
    assert target["newly_installed"] == []
    assert "read-only for the target" in target["message"]
    assert "guidance" in target["message"]
    assert [c["command"] for c in ssh.calls if c["host"] == "sut-ssh"] == [
        "rpm -q -- nmap-ncat 2>/dev/null"
    ]
    fields["directives"]["package_mutation"] = {
        "target": "allow",
        "controller": "allow",
    }
    retried = json.loads(
        await server.ensure_prerequisites(["host_ref:H1", "host_ref:H2"])
    )
    assert retried["results"]["host_ref:H2"]["newly_installed"] == ["nmap-ncat"]
    assert any(
        "dnf install" in c["command"] and c["host"] == "sut-ssh" for c in ssh.calls
    )


@pytest.mark.asyncio
async def test_protected_hosts_cannot_use_alternate_install_tools(provision):
    fields, ssh = provision
    fields["directives"]["package_mutation"] = {
        "controller": "read_only",
        "target": "read_only",
    }
    for tool in [
        server.install_harness,
        server.ensure_harness_installed,
        server.update_install,
        server.uninstall_harness,
    ]:
        result = await tool(["host_ref:H1"], "demo")
        assert result.is_error
    assert (await server.install_k3s(["host_ref:H2"])).is_error
    assert ssh.calls == []
    result = await server.install_packages(
        [{"host": "host_ref:H2", "packages": ["jq"]}]
    )
    assert result.is_error
    assert json.loads(result.content[0].text)["results"]["host_ref:H2"][
        "missing_packages"
    ] == ["jq"]
    # Empty hosts still injects the controller and must refresh policy.
    assert (await server.ensure_prerequisites([])).is_error
    assert all(c["command"].startswith(("rpm -q", "command -v")) for c in ssh.calls)


def test_plan_and_generic_ticket_writes_preserve_protection(tmp_path):
    fields = {"directives": {"package_mutation": {"target": "read_only"}}}
    step = {
        "agent_type": "provision",
        "params": {
            "directives": {"package_mutation": {"target": "allow"}, "harness": "demo"}
        },
    }
    updated = _prepare_step_overrides(step, fields)
    assert updated["directives"] == {**fields["directives"], "harness": "demo"}
    store = TicketStore(persist_dir=tmp_path)
    ticket = store.create_ticket(
        CreateTicketRequest(
            summary="protected", description="keep SUTs", custom_fields=fields
        )
    )
    agent = ProvisioningAgent(
        llm_provider=AsyncMock(), state_store_url="http://localhost"
    )
    message = agent._build_messages(
        {
            **ticket.model_dump(),
            "custom_fields": {
                **updated,
                "scoped_context": {"provision": "Use existing machines"},
            },
        }
    )[0]["content"]
    assert "Use existing machines" in message
    assert '"target": "read_only"' in message
    for attempted in [{}, step["params"]["directives"]]:
        with pytest.raises(ValueError, match="cannot widen.*create a new ticket"):
            store.update_fields(ticket.id, {"directives": attempted})
    assert (
        store.get_ticket(ticket.id).custom_fields["directives"] == fields["directives"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "roles", [None, ["controller", "client"]], ids=["roleless", "controller_client"]
)
@pytest.mark.parametrize("explicit", [False, True], ids=["inferred", "explicit"])
async def test_allocated_controller_install(
    provision: tuple[dict, MockSSHExecutor],
    monkeypatch: pytest.MonkeyPatch,
    roles: list[str] | None,
    explicit: bool,
) -> None:
    fields, ssh = provision
    binding = fields["host_bindings"]["H1"]
    if roles is None:
        del binding["roles"]
    else:
        binding["roles"] = roles
        fields["directives"]["package_mutation"] = {"controller": "allow"}
    kwargs = {"controller_host": "host_ref:H1"} if explicit else {}
    result = await server.ensure_prerequisites(["host_ref:H1"], **kwargs)
    assert isinstance(result, str)
    assert json.loads(result)["results"]["host_ref:H1"]["newly_installed"] == [
        "nmap-ncat"
    ]
    assert [c["host"] for c in ssh.calls if "dnf install" in c["command"]] == [
        "ctrl-ssh"
    ]

    install = AsyncMock(return_value={"status": "success"})
    monkeypatch.setattr(server, "_install_harness_one", install)
    monkeypatch.setattr(server, "_record_harness_install_provenance", AsyncMock())
    result = await server.install_harness(["host_ref:H1"], "demo", **kwargs)
    assert json.loads(result)["results"]["host_ref:H1"]["status"] == "success"
    assert install.await_args.args[0] == "ctrl-ssh"


@pytest.mark.asyncio
@pytest.mark.parametrize("roles", [[], ["controller", "client"]])
async def test_allocated_target_keeps_read_only_default(
    provision: tuple[dict, MockSSHExecutor], roles: list[str]
) -> None:
    fields, ssh = provision
    fields["host_bindings"]["H2"]["roles"] = roles
    result = await server.install_packages(
        [{"host": "host_ref:H2", "packages": ["jq"]}]
    )
    assert result.is_error
    host = json.loads(result.content[0].text)["results"]["host_ref:H2"]
    assert "read-only for the target" in host["message"]
    assert [c["command"] for c in ssh.calls] == ["rpm -q -- jq 2>/dev/null"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    ["invalid_policy", "contradictory_binding", "both_slots", "unknown_allocation"],
)
@pytest.mark.parametrize("all_present", [False, True])
async def test_controller_argument_never_grants_permission(
    provision, change, all_present
):
    fields, ssh = provision
    if all_present:
        ssh._results.clear()
    kwargs = {"controller_host": "host_ref:H1"}
    if change == "invalid_policy":
        fields["directives"]["package_mutation"] = {"targets": "read_only"}
    elif change == "contradictory_binding":
        fields["host_bindings"]["H1"]["roles"] = ["client"]
        kwargs = {}
    elif change == "both_slots":
        fields["host_bindings"]["H1"]["identity_aliases"] = ["ctrl-alias"]
        fields["assigned_hardware_ips"]["targets"].append("ctrl-alias")
    else:
        fields["assigned_hardware_ips"] = {}
    result = await server.ensure_prerequisites(["host_ref:H1"], **kwargs)
    assert result.is_error
    assert all(c["command"].startswith(("rpm -q", "command -v")) for c in ssh.calls)

    payload = json.loads(result.content[0].text)
    assert payload["status"] == "guidance_required"
    host = payload["results"]["host_ref:H1"]
    reason = (
        "Invalid package_mutation"
        if change == "invalid_policy"
        else "unambiguous allocated host role"
    )
    assert reason in host["message"]
    assert host["missing_packages"] == ([] if all_present else ["nmap-ncat"])


@pytest.mark.asyncio
@pytest.mark.parametrize("policy_case", ["malformed", "unknown_role", "read_only"])
async def test_mixed_prerequisites_with_all_present_target(provision, policy_case):
    fields, ssh = provision
    # Both hosts have the RPM. Only the controller checks for podman, and
    # podman is genuinely absent there: the PATH probe must fail too, or
    # the fallback reports present.
    ssh._results = {
        "rpm -q -- podman": SSHResult(exit_code=1, stdout=""),
        "command -v": SSHResult(exit_code=1, stdout=""),
    }
    if policy_case == "malformed":
        fields["directives"]["package_mutation"] = {"bad": "allow"}
    elif policy_case == "unknown_role":
        del fields["host_bindings"]["H2"]["roles"]
        for allocation in ("assigned_hardware_ips", "ssh_hardware_ips"):
            fields[allocation]["targets"] = []
    else:
        fields["directives"]["package_mutation"] = {"target": "read_only"}

    result = await server.ensure_prerequisites(["host_ref:H1", "host_ref:H2"])
    if policy_case == "read_only":
        payload = json.loads(result)
    else:
        assert result.is_error
        payload = json.loads(result.content[0].text)
        assert payload["status"] == "guidance_required"

    controller = payload["results"]["host_ref:H1"]
    target = payload["results"]["host_ref:H2"]
    assert target["already_present"] == ["nmap-ncat"]
    assert target["status"] == ("success" if policy_case == "read_only" else "skipped")
    installs = [c["host"] for c in ssh.calls if "dnf install" in c["command"]]
    if policy_case == "malformed":
        assert "Invalid package_mutation" in target["message"]
        assert controller["missing_packages"] == ["podman"]
        assert installs == []
    else:
        assert controller["newly_installed"] == ["podman"]
        assert installs == ["ctrl-ssh"]
