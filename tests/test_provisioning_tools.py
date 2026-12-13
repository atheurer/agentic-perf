from __future__ import annotations

import json
import os
import subprocess
from unittest.mock import AsyncMock, patch

import pytest

from agents.provisioning.prompts import PROVISIONING_BASE_PROMPT
from agents.provisioning.server import (
    _crucible_identity_probe_command,
    _effective_controller_host,
    _filter_controller_only,
    _parse_os_release,
    _summarize,
    _verify_harness_install_one,
    validate_platform_contract,
)
from tests.conftest import (
    MockSecretsProvider,
    MockSkillProvider,
    MockSSHExecutor,
    SSHResult,
    make_provisioning_handlers,
)

# Bind mounts covering /opt/crucible (the install tree) and not, for
# mocking `podman inspect --format '{{json .Mounts}}'`.
CRUCIBLE_MOUNTS_COVERING = (
    '[{"Type": "bind", "Source": "/opt/crucible", "Destination": "/opt/crucible"}]'
)
CRUCIBLE_MOUNTS_UNRELATED = (
    '[{"Type": "bind", "Source": "/var/run", "Destination": "/var/run"}]'
)


ZATHRAS_PRIVATE_CONFIG = {
    "constraints": {
        "supported_os": ["rhel8", "rhel9", "centos"],
        "requires_epel": True,
    },
    "platform_contract": {
        "supported_os": ["rhel8", "rhel9", "centos"],
        "required_repos": ["epel"],
        "required_packages": ["git"],
    },
    "provisioning": {
        "install_method": "git_clone",
        "controller_only_install": True,
        "git_url": "https://github.com/redhat-performance/zathras.git",
        "install_script": "install.sh",
        "install_target_path": "/opt/zathras",
        "verify_command": "/opt/zathras/bin/burden -h",
        "update_command": "cd /opt/zathras && git pull && ./install.sh",
        "run_install_as_root": "yes | ./install.sh",
        "pre_install_steps": [
            "dnf install -y epel-release || true",
            "dnf install -y git",
        ],
        "on_existing_install": "skip",
    },
}


def test_skip_existing_install_preserves_existing_but_installs_when_missing():
    prompt = " ".join(PROVISIONING_BASE_PROMPT.split())

    assert '"skip": preserve and verify an existing installation' in prompt
    assert (
        "if it is missing, install it from the approved provisioning config" in prompt
    )
    assert "Use ensure_harness_installed for this behavior" in prompt


def test_network_configuration_tools_and_verification_route_are_prompted():
    prompt = " ".join(PROVISIONING_BASE_PROMPT.split())

    for tool_name in (
        "nm_show_connection",
        "nm_set_mtu",
        "nm_set_ip",
        "nm_set_dhcp",
        "nm_verify_interface",
        "tune_hosts",
    ):
        assert f"`{tool_name}`" in prompt

    assert "network-manager.md" in prompt
    assert "These requirements may appear only in verbatim directives" in prompt
    assert "expected_mtu" in prompt
    assert "including the complete CIDR when a subnet is required" in prompt
    assert "expected_dhcp=true" in prompt
    assert "acquired DHCP4 lease" in prompt
    assert "an UP interface with no address can never" in prompt
    assert "If `all_ok` is false, do not report provisioning as complete" in prompt
    assert "Do not call submit_provisioning_result in the same response" in prompt


def test_irq_scope_and_operator_acceptance_are_prompted():
    prompt = " ".join(PROVISIONING_BASE_PROMPT.split())

    assert "pass the same `irq_name_pattern` in `expected`" in prompt
    assert "Omitting it intentionally checks every discovered device IRQ" in prompt
    assert "If the user explicitly accepts provisioning" in prompt
    assert (
        "Do not end the turn by explaining that the benchmark agent owns execution"
        in prompt
    )


CRUCIBLE_PRIVATE_CONFIG = {
    "platform_contract": {
        "supported_os": ["rhel8", "rhel9", "rhel10", "fedora", "centos"],
        "required_packages": ["podman", "git", "jq", "curl"],
    },
    "provisioning": {
        "install_method": "public_install",
        "controller_only_install": True,
        "installer_url": "https://raw.githubusercontent.com/perftool-incubator/crucible/master/crucible-install.sh",
        "install_flags": {
            "engine-registry": "quay.io/crucible/client-server",
            "engine-auth-file": "/root/crucible-client-server-token.json",
            "engine-tls-verify": "true",
            "quay-engine-expiration-refresh-token": "/root/crucible-production-quay-oauth.token",
            "quay-engine-expiration-refresh-api-url": "https://quay.io/api/v1/repository/crucible/client-server",
            "verbose": None,
        },
        "install_target_path": "/opt/crucible",
        "verify_command": "/opt/crucible/bin/crucible help",
        "update_command": "crucible update",
        "on_existing_install": "skip",
        "post_install_commands": [
            "crucible registries add private-engine url=quay.io/crucible/private-engines push-token=/root/private-engines-token.json pull-token=/root/private-engines-token.json tls-verify=true",
        ],
    },
    "secrets": {
        "client_server_auth": "crucible/crucible-client-server-token.json",
        "engine_oauth": "crucible/crucible-production-quay-oauth.token",
    },
    "install_contract": {
        "secret_files": [
            {
                "secret_key": "client_server_auth",
                "remote_path": "/root/crucible-client-server-token.json",
                "required": True,
                "description": "Container registry auth for crucible images",
            },
            {
                "secret_key": "engine_oauth",
                "remote_path": "/root/crucible-production-quay-oauth.token",
                "required": True,
                "description": "OAuth token for engine images",
            },
        ],
        "pre_install_commands": [
            "systemctl mask firewalld 2>/dev/null; true",
        ],
    },
}


@pytest.fixture
def mock_provider() -> MockSkillProvider:
    return MockSkillProvider(
        private_config={
            "zathras": ZATHRAS_PRIVATE_CONFIG,
            "crucible": CRUCIBLE_PRIVATE_CONFIG,
        },
    )


@pytest.fixture
def mock_ssh() -> MockSSHExecutor:
    return MockSSHExecutor()


@pytest.fixture
def mock_secrets() -> MockSecretsProvider:
    return MockSecretsProvider(
        files={
            "crucible/crucible-client-server-token.json": "/fake/secrets/crucible-client-server-token.json",
            "crucible/crucible-production-quay-oauth.token": "/fake/secrets/crucible-production-quay-oauth.token",
        }
    )


@pytest.fixture
def mock_secrets_missing() -> MockSecretsProvider:
    return MockSecretsProvider(files={})


@pytest.fixture
def handlers(mock_provider, mock_ssh, mock_secrets):
    return make_provisioning_handlers(
        mock_ssh, skill_provider=mock_provider, secrets_provider=mock_secrets
    )


@pytest.mark.asyncio
async def test_get_private_config_constraints(mock_provider):
    result = await mock_provider.get_private_config("zathras", "constraints")
    assert result is not None
    assert "rhel8" in result["supported_os"]
    assert result["requires_epel"] is True


@pytest.mark.asyncio
async def test_get_private_config_not_found(mock_provider):
    result = await mock_provider.get_private_config("unknown", "constraints")
    assert result is None


@pytest.mark.asyncio
async def test_install_harness_git_clone_has_pre_install(mock_provider):
    """Verify that zathras config includes pre_install_steps and run_install_as_root."""
    config = await mock_provider.get_all_private_config("zathras")
    provisioning = config["provisioning"]
    assert provisioning["install_method"] == "git_clone"
    assert len(provisioning["pre_install_steps"]) == 2
    assert "epel-release" in provisioning["pre_install_steps"][0]
    assert provisioning["run_install_as_root"] == "yes | ./install.sh"


@pytest.mark.asyncio
async def test_install_harness_public_install_config(mock_provider):
    """Verify crucible config uses public_install method with skill-driven flags."""
    config = await mock_provider.get_all_private_config("crucible")
    assert config["provisioning"]["install_method"] == "public_install"
    assert "crucible-install.sh" in config["provisioning"]["installer_url"]
    flags = config["provisioning"]["install_flags"]
    assert flags["engine-registry"] == "quay.io/crucible/client-server"
    assert flags["engine-auth-file"] == "/root/crucible-client-server-token.json"


@pytest.mark.asyncio
async def test_install_harness_records_fresh_install_provenance(handlers, monkeypatch):
    """Fresh installs through the primary tool record teardown authorization."""
    from agents.provisioning import server

    async def install_one(host, *_args, **_kwargs):
        if host == "fresh-host":
            return {"host": host, "status": "success"}
        return {"host": host, "status": "failed", "message": "install failed"}

    monkeypatch.setattr(
        server,
        "_ticket",
        {
            "custom_fields": {
                "assigned_hardware_ips": {"targets": ["fresh-host", "failed-host"]},
                "directives": {"package_mutation": {"target": "allow"}},
            }
        },
    )
    record_provenance = AsyncMock()
    monkeypatch.setattr(server, "_install_harness_one", install_one)
    monkeypatch.setattr(server, "_record_harness_install_provenance", record_provenance)

    result = await handlers["install_harness"](
        hosts=["fresh-host", "failed-host"], harness_name="zathras"
    )

    record_provenance.assert_awaited_once()
    results, harness_name, install_path = record_provenance.await_args.args
    assert results["fresh-host"]["status"] == "success"
    assert results["failed-host"]["status"] == "failed"
    assert harness_name == "zathras"
    assert install_path == "/opt/zathras"
    assert result["summary"] == "2 host(s): 1 success, 0 skipped, 1 failed"


@pytest.mark.asyncio
async def test_check_existing_reads_from_config(mock_provider):
    """Verify that harness config provides the paths needed for check_existing_install."""
    zathras_config = await mock_provider.get_all_private_config("zathras")
    assert (
        zathras_config["provisioning"]["verify_command"] == "/opt/zathras/bin/burden -h"
    )
    assert zathras_config["provisioning"]["install_target_path"] == "/opt/zathras"

    crucible_config = await mock_provider.get_all_private_config("crucible")
    assert (
        crucible_config["provisioning"]["verify_command"]
        == "/opt/crucible/bin/crucible help"
    )
    assert crucible_config["provisioning"]["install_target_path"] == "/opt/crucible"


@pytest.mark.asyncio
async def test_verify_crucible_is_read_only_and_reports_context(mock_ssh, monkeypatch):
    """Crucible verification checks executable, context, and identity read-only."""
    from agents.provisioning import server

    monkeypatch.setattr(server, "_ssh", mock_ssh)
    mock_ssh._results = {
        "/opt/crucible/bin/crucible help": SSHResult(stdout="crucible help"),
        "if [ -r": SSHResult(stdout="available=1\nbytes=1234\n"),
        "/root/.crucible/identity": SSHResult(stdout="identity=1"),
    }

    result = await _verify_harness_install_one(
        "controller",
        "crucible",
        CRUCIBLE_PRIVATE_CONFIG["provisioning"],
    )

    assert result["verified"] is True
    assert result["harness_verified"] is True
    assert result["context_ready"] is True
    assert result["identity_ready"] is True
    assert "warning" not in result["message"]
    assert result["context"] == {
        "ready": True,
        "bytes": 1234,
    }
    assert all(
        not any(token in call["command"] for token in ("install", "update", "rm "))
        for call in mock_ssh.calls
    )


@pytest.mark.asyncio
async def test_verify_crucible_fails_readiness_when_context_missing(
    mock_ssh, monkeypatch
):
    """A working executable is insufficient if the gateway bootstrap is absent."""
    from agents.provisioning import server

    monkeypatch.setattr(server, "_ssh", mock_ssh)
    mock_ssh._results = {
        "/opt/crucible/bin/crucible help": SSHResult(stdout="crucible help"),
        "if [ -r": SSHResult(exit_code=1, stderr="not readable"),
    }

    result = await _verify_harness_install_one(
        "controller",
        "crucible",
        CRUCIBLE_PRIVATE_CONFIG["provisioning"],
    )

    assert result["harness_verified"] is True
    assert result["context_ready"] is False
    assert result["verified"] is False
    assert "context" in result["message"]


@pytest.mark.asyncio
async def test_verify_zathras_accepts_help_exit_one_and_normalizes_legacy_command(
    mock_ssh, monkeypatch
):
    """Zathras help exits 1; usage output proves the installation is present."""
    from agents.provisioning import server

    monkeypatch.setattr(server, "_ssh", mock_ssh)
    mock_ssh._results = {
        "/opt/zathras/bin/burden -h": SSHResult(
            exit_code=1,
            stdout="Zathras burden version 3.2\nUsage: burden [options]",
        ),
    }
    provisioning = {
        "install_target_path": "/opt/zathras",
        "verify_command": "/opt/zathras/bin/burden --usage",
    }

    result = await _verify_harness_install_one("controller", "zathras", provisioning)

    assert result["verified"] is True
    assert result["harness_verified"] is True
    assert result["output"].startswith("Zathras burden version 3.2")
    assert mock_ssh.calls[0]["command"] == "/opt/zathras/bin/burden -h"


@pytest.mark.asyncio
async def test_verify_zathras_does_not_accept_exit_one_without_usage(
    mock_ssh, monkeypatch
):
    """An arbitrary failing Zathras command remains a verification failure."""
    from agents.provisioning import server

    monkeypatch.setattr(server, "_ssh", mock_ssh)
    mock_ssh._results = {
        "/opt/zathras/bin/burden -h": SSHResult(
            exit_code=1,
            stderr="unable to load required config",
        ),
    }

    result = await _verify_harness_install_one(
        "controller",
        "zathras",
        {
            "install_target_path": "/opt/zathras",
            "verify_command": "/opt/zathras/bin/burden -h",
        },
    )

    assert result["verified"] is False
    assert result["harness_verified"] is False


@pytest.mark.asyncio
async def test_update_install_reads_from_config(mock_provider):
    """Verify that zathras config provides an update command."""
    config = await mock_provider.get_all_private_config("zathras")
    assert "git pull" in config["provisioning"]["update_command"]


@pytest.mark.asyncio
async def test_contract_validation_passes(mock_provider, mock_secrets):
    """Contract validation succeeds when all required secrets are present."""
    config = await mock_provider.get_all_private_config("crucible")
    contract = config["install_contract"]
    assert len(contract["secret_files"]) == 2
    for entry in contract["secret_files"]:
        secret_path = config["secrets"][entry["secret_key"]]
        local = await mock_secrets.get_secret_file(secret_path)
        assert local is not None, f"Secret {entry['secret_key']} should be available"


@pytest.mark.asyncio
async def test_contract_validation_fails_missing_secret(
    mock_provider, mock_secrets_missing
):
    """Contract validation fails when required secrets are missing."""
    config = await mock_provider.get_all_private_config("crucible")
    for entry in config["install_contract"]["secret_files"]:
        secret_path = config["secrets"][entry["secret_key"]]
        local = await mock_secrets_missing.get_secret_file(secret_path)
        assert local is None, f"Secret {entry['secret_key']} should be missing"


@pytest.mark.asyncio
async def test_contract_absent_is_ok(mock_provider):
    """Harnesses without install_contract (like zathras) have no contract to validate."""
    config = await mock_provider.get_all_private_config("zathras")
    assert "install_contract" not in config


# --- Platform contract tests ---

RHEL9_OS_RELEASE = """\
NAME="Red Hat Enterprise Linux"
VERSION="9.4 (Plow)"
ID="rhel"
VERSION_ID="9.4"
PLATFORM_ID="platform:el9"
"""

UBUNTU_OS_RELEASE = """\
NAME="Ubuntu"
VERSION="22.04.3 LTS (Jammy Jellyfish)"
ID=ubuntu
VERSION_ID="22.04"
"""

ROCKY9_OS_RELEASE = """\
NAME="Rocky Linux"
VERSION="9.3 (Blue Onyx)"
ID="rocky"
VERSION_ID="9.3"
"""


def test_parse_os_release_rhel():
    assert _parse_os_release(RHEL9_OS_RELEASE) == "rhel9"


def test_parse_os_release_ubuntu():
    assert _parse_os_release(UBUNTU_OS_RELEASE) == "ubuntu22"


def test_parse_os_release_rocky_normalizes_to_rhel():
    assert _parse_os_release(ROCKY9_OS_RELEASE) == "rhel9"


@pytest.mark.asyncio
async def test_platform_contract_os_match():
    """Platform validation passes when OS matches supported list."""
    ssh = MockSSHExecutor(
        results={
            "os-release": SSHResult(stdout=RHEL9_OS_RELEASE),
            "repolist": SSHResult(
                stdout="repo id              repo name\nepel               Extra Packages"
            ),
            "which git": SSHResult(stdout="/usr/bin/git"),
        }
    )
    config = {
        "platform_contract": {
            "supported_os": ["rhel8", "rhel9"],
            "required_repos": ["epel"],
            "required_packages": ["git"],
        }
    }
    result = await validate_platform_contract(ssh, "testhost", config)
    assert result["status"] == "ok"
    assert result["detected_os"] == "rhel9"
    assert result["os_match"] is True
    assert result["missing_repos"] == []
    assert result["missing_packages"] == []


@pytest.mark.asyncio
async def test_platform_contract_os_mismatch():
    """Platform validation fails when OS is not in supported list."""
    ssh = MockSSHExecutor(
        results={
            "os-release": SSHResult(stdout=UBUNTU_OS_RELEASE),
        }
    )
    config = {
        "platform_contract": {
            "supported_os": ["rhel8", "rhel9", "fedora"],
        }
    }
    result = await validate_platform_contract(ssh, "testhost", config)
    assert result["status"] == "failed"
    assert result["detected_os"] == "ubuntu22"
    assert result["os_match"] is False
    assert "ubuntu22" in result["message"]


@pytest.mark.asyncio
async def test_platform_contract_missing_repo():
    """Platform validation fails when required repo is missing."""
    ssh = MockSSHExecutor(
        results={
            "os-release": SSHResult(stdout=RHEL9_OS_RELEASE),
            "repolist": SSHResult(
                stdout="repo id              repo name\nbaseos             BaseOS"
            ),
        }
    )
    config = {
        "platform_contract": {
            "supported_os": ["rhel9"],
            "required_repos": ["epel"],
        }
    }
    result = await validate_platform_contract(ssh, "testhost", config)
    assert result["status"] == "failed"
    assert "epel" in result["missing_repos"]


@pytest.mark.asyncio
async def test_platform_contract_missing_package_is_warning():
    """Missing packages produce a warning (ok status), not a failure."""
    ssh = MockSSHExecutor(
        results={
            "os-release": SSHResult(stdout=RHEL9_OS_RELEASE),
            "which podman": SSHResult(exit_code=1, stdout=""),
            "rpm -q podman": SSHResult(exit_code=1, stdout=""),
        }
    )
    config = {
        "platform_contract": {
            "supported_os": ["rhel9"],
            "required_packages": ["podman"],
        }
    }
    result = await validate_platform_contract(ssh, "testhost", config)
    assert result["status"] == "ok"
    assert "podman" in result["missing_packages"]


@pytest.mark.asyncio
async def test_platform_contract_absent():
    """No platform_contract in config means no validation (passthrough)."""
    ssh = MockSSHExecutor()
    result = await validate_platform_contract(ssh, "testhost", {"provisioning": {}})
    assert result["status"] == "ok"
    assert ssh.calls == []


# --- Summarize helper tests ---


def test_summarize_all_success():
    results = {
        "h1": {"status": "success"},
        "h2": {"status": "ok"},
    }
    s = _summarize(results)
    assert s["summary"] == "2 host(s): 2 success, 0 skipped, 0 failed"
    assert "h1" in s["results"]
    assert "h2" in s["results"]


def test_summarize_mixed():
    results = {
        "h1": {"status": "success"},
        "h2": {"status": "failed"},
        "h3": {"status": "already_installed"},
    }
    s = _summarize(results)
    assert s["summary"] == "3 host(s): 2 success, 0 skipped, 1 failed"


def test_summarize_counts_skipped_separately():
    """Expected controller-only skips must not read as failures."""
    results = {
        "controller": {"status": "success"},
        "client": {"status": "skipped"},
        "server": {"status": "skipped"},
    }
    s = _summarize(results)
    assert s["summary"] == "3 host(s): 1 success, 2 skipped, 0 failed"


def test_summarize_boolean_fields():
    results = {
        "h1": {"all_met": True},
        "h2": {"installed": True},
        "h3": {"verified": True},
        "h4": {"installed": False},
    }
    s = _summarize(results)
    assert s["summary"] == "4 host(s): 3 success, 0 skipped, 1 failed"


# --- Batched tool handler tests ---


@pytest.mark.asyncio
async def test_batched_check_platform_contract(mock_provider):
    """check_platform_contract with multiple hosts returns per-host results."""
    ssh = MockSSHExecutor(
        results={
            "os-release": SSHResult(stdout=RHEL9_OS_RELEASE),
            "repolist": SSHResult(
                stdout="repo id              repo name\nepel               Extra Packages"
            ),
            "which git": SSHResult(stdout="/usr/bin/git"),
        }
    )
    config = {
        "platform_contract": {
            "supported_os": ["rhel8", "rhel9"],
            "required_repos": ["epel"],
            "required_packages": ["git"],
        }
    }
    from agents.provisioning.server import _gather_for_hosts

    async def _check_one(host: str) -> dict:
        return await validate_platform_contract(ssh, host, config)

    results = await _gather_for_hosts(
        ["h1", "h2", "h3"],
        _check_one,
    )
    assert len(results) == 3
    for host in ["h1", "h2", "h3"]:
        assert results[host]["status"] == "ok"
        assert results[host]["detected_os"] == "rhel9"


@pytest.mark.asyncio
async def test_batched_check_platform_contract_partial_failure(mock_provider):
    """When one host has a different OS, only that host fails."""
    rhel_ssh = MockSSHExecutor(
        results={
            "os-release": SSHResult(stdout=RHEL9_OS_RELEASE),
        }
    )
    ubuntu_ssh = MockSSHExecutor(
        results={
            "os-release": SSHResult(stdout=UBUNTU_OS_RELEASE),
        }
    )
    config = {
        "platform_contract": {
            "supported_os": ["rhel9"],
        }
    }

    # Test individually since MockSSHExecutor doesn't differentiate by host
    r1 = await validate_platform_contract(rhel_ssh, "h1", config)
    r2 = await validate_platform_contract(ubuntu_ssh, "h2", config)

    results = {"h1": r1, "h2": r2}
    s = _summarize(results)
    assert s["summary"] == "2 host(s): 1 success, 0 skipped, 1 failed"
    assert results["h1"]["status"] == "ok"
    assert results["h2"]["status"] == "failed"


@pytest.mark.asyncio
async def test_batched_check_host_prerequisites():
    """check_host_prerequisites returns per-host prerequisite status."""
    ssh = MockSSHExecutor(
        results={
            "which podman": SSHResult(stdout="/usr/bin/podman\npodman 4.9"),
            "which git": SSHResult(stdout="/usr/bin/git\ngit 2.43"),
            "which jq": SSHResult(stdout="/usr/bin/jq\njq-1.7"),
            "which curl": SSHResult(stdout="/usr/bin/curl\ncurl 8.5"),
        }
    )
    from agents.provisioning.server import _gather_for_hosts

    async def _check_one(host: str) -> dict:
        prereqs = {}
        for cmd in ["podman", "git", "jq", "curl"]:
            result = await ssh.run(
                host,
                f"which {cmd} 2>/dev/null && {cmd} --version 2>/dev/null | head -1",
            )
            if result.exit_code == 0 and result.stdout.strip():
                lines = result.stdout.strip().split("\n")
                prereqs[cmd] = {
                    "installed": True,
                    "version": lines[-1] if len(lines) > 1 else lines[0],
                }
            else:
                prereqs[cmd] = {"installed": False, "version": None}
        all_met = all(p["installed"] for p in prereqs.values())
        return {
            "host": host,
            "prerequisites": prereqs,
            "all_met": all_met,
            "message": f"All prerequisites met on {host}"
            if all_met
            else f"Missing prerequisites on {host}",
        }

    results = await _gather_for_hosts(["h1", "h2"], _check_one)
    s = _summarize(results)
    assert s["summary"] == "2 host(s): 2 success, 0 skipped, 0 failed"
    for host in ["h1", "h2"]:
        assert results[host]["all_met"] is True


@pytest.mark.asyncio
async def test_batched_install_packages():
    """install_packages with targets executes per-host with different packages."""
    ssh = MockSSHExecutor(
        results={
            "dnf install": SSHResult(stdout="Complete!"),
        }
    )

    async def _install_one(host: str, packages: list[str]) -> dict:
        pkg_list = " ".join(packages)
        result = await ssh.run(host, f"dnf install -y {pkg_list}", timeout=300)
        return {
            "host": host,
            "packages": packages,
            "status": "success" if result.exit_code == 0 else "failed",
        }

    import asyncio

    targets = [
        {"host": "h1", "packages": ["fio", "iperf3"]},
        {"host": "h2", "packages": ["fio"]},
    ]
    coros = [_install_one(t["host"], t["packages"]) for t in targets]
    raw = await asyncio.gather(*coros)
    results = {t["host"]: r for t, r in zip(targets, raw)}
    s = _summarize(results)
    assert s["summary"] == "2 host(s): 2 success, 0 skipped, 0 failed"

    # Verify different packages were used per host
    h1_calls = [c for c in ssh.calls if c["host"] == "h1"]
    h2_calls = [c for c in ssh.calls if c["host"] == "h2"]
    assert any("iperf3" in c["command"] for c in h1_calls)
    assert not any("iperf3" in c["command"] for c in h2_calls)


@pytest.mark.asyncio
async def test_gather_for_hosts_handles_exceptions():
    """_gather_for_hosts converts exceptions to error results."""
    from agents.provisioning.server import _gather_for_hosts

    async def _fail_on_h2(host: str) -> dict:
        if host == "h2":
            raise ConnectionError("SSH connection refused")
        return {"status": "ok"}

    results = await _gather_for_hosts(["h1", "h2", "h3"], _fail_on_h2)
    assert results["h1"]["status"] == "ok"
    assert results["h2"]["status"] == "error"
    assert "SSH connection refused" in results["h2"]["message"]
    assert results["h3"]["status"] == "ok"


@pytest.mark.asyncio
async def test_single_host_list_works():
    """Passing a single-element list produces the same result as the old API."""
    from agents.provisioning.server import _gather_for_hosts

    async def _simple(host: str) -> dict:
        return {"host": host, "status": "success"}

    results = await _gather_for_hosts(["h1"], _simple)
    assert len(results) == 1
    assert results["h1"]["status"] == "success"


@pytest.mark.parametrize("harness", ["crucible", "Crucible", " CRUCIBLE "])
@pytest.mark.asyncio
async def test_get_capability_catalog_filters_selected_harness(monkeypatch, harness):
    import agents.provisioning.server as srv

    handlers = make_provisioning_handlers(MockSSHExecutor(), MockSkillProvider())

    monkeypatch.setattr(
        srv, "_ticket", {"custom_fields": {"directives": {"harness": harness}}}
    )
    crucible = await handlers["get_capability_catalog"]()
    crucible_tools = {entry["tool"] for entry in crucible["tools"]}
    assert "setup_passwordless_ssh" not in crucible_tools
    assert "verify_ssh_path" in crucible_tools

    monkeypatch.setattr(
        srv, "_ticket", {"custom_fields": {"directives": {"harness": "zathras"}}}
    )
    zathras = await handlers["get_capability_catalog"]()
    assert "setup_passwordless_ssh" in {entry["tool"] for entry in zathras["tools"]}


@pytest.mark.asyncio
async def test_ensure_harness_installed_tool_in_definitions():
    """ensure_harness_installed tool exists in the tool definitions."""
    from agents.provisioning.server import get_registered_tools

    tools = await get_registered_tools()
    names = [t.name for t in tools]
    assert "ensure_harness_installed" in names

    tool = next(t for t in tools if t.name == "ensure_harness_installed")
    assert "hosts" in tool.input_schema["properties"]
    assert tool.input_schema["properties"]["hosts"]["type"] == "array"


@pytest.mark.asyncio
async def test_all_tools_use_hosts_or_targets():
    """All host-facing tools use 'hosts' (array) or 'targets' (array), not 'host' (string)."""
    from agents.provisioning.server import get_registered_tools

    tools = await get_registered_tools()
    host_facing = [
        t
        for t in tools
        if t.name
        not in (
            "get_private_config",
            "get_capability_catalog",
            "request_clarification",
            "submit_provisioning_result",
            # Skill doc tools — no host param at all
            "get_skill_context",
            "list_skill_docs",
            "read_skills",
            # Per-host tuning tools — parameters vary per host (CPU, interface)
            # so batching via a hosts array doesn't fit; each call is intentionally
            # for one host with its specific tuning values.
            "tune_nic",
            "tune_tcp",
            "pin_irq",
            "reset_irq_pinning",
            "declare_tuning_contract",
            "verify_host_tuning",
            "get_nic_state",
            "get_irq_affinity",
            "configure_xps",
            # Per-host flow steering — rules vary per host/interface
            "configure_flow_steering",
            "reset_flow_steering",
            # Per-host NM tools — parameters vary per host so no hosts array
            # Per-host flow steering — rules vary per host/interface
            "configure_flow_steering",
            "reset_flow_steering",
            # Per-host NM tools — parameters vary per host so no hosts array
            "nm_set_mtu",
            "nm_set_ip",
            "nm_set_dhcp",
            "nm_show_connection",
            "nm_verify_interface",
            "disable_firewall",
            "read_skills",
            "tune_hosts",
            "open_firewall_port",
        )
    ]
    for t in host_facing:
        props = t.input_schema["properties"]
        assert "host" not in props, (
            f"Tool {t.name} still uses 'host' (string) — should use "
            f"'hosts' (array) or 'targets' (array)"
        )
        has_hosts = "hosts" in props and props["hosts"]["type"] == "array"
        has_targets = "targets" in props and props["targets"]["type"] == "array"
        assert has_hosts or has_targets, (
            f"Tool {t.name} must have either 'hosts' or 'targets' array"
        )


@pytest.mark.asyncio
async def test_ensure_prerequisites_tool_in_definitions():
    """ensure_prerequisites tool exists in the tool definitions."""
    from agents.provisioning.server import get_registered_tools

    tools = await get_registered_tools()
    names = [t.name for t in tools]
    assert "ensure_prerequisites" in names

    tool = next(t for t in tools if t.name == "ensure_prerequisites")
    assert "hosts" in tool.input_schema["properties"]
    assert "extra_packages" in tool.input_schema["properties"]
    assert "controller_host" in tool.input_schema["properties"]


@pytest.mark.asyncio
async def test_ensure_prerequisites_controller_gets_harness_prereqs(monkeypatch):
    """Controller host gets harness prereqs + base host packages."""
    from agents.provisioning.server import (
        _ensure_prerequisites_one,
    )

    call_log: list[tuple[str, str]] = []
    installed = {"jq", "curl", "nmap-ncat"}

    async def mock_run(host, cmd, **kwargs):
        call_log.append((host, cmd))
        for pkg in ("podman", "git", "jq", "curl", "nmap-ncat"):
            if f"rpm -q -- {pkg}" in cmd:
                if pkg in installed:
                    return SSHResult(stdout=f"{pkg}-1.0-1.el10.x86_64\n")
                return SSHResult(exit_code=1, stdout="")
        if "command -v" in cmd:
            return SSHResult(exit_code=1, stdout="", stderr="")
        if "dnf install" in cmd:
            installed.update({"podman", "git"})
            return SSHResult(stdout="Complete!", exit_code=0)
        return SSHResult(stdout="ok")

    import agents.provisioning.server as prov

    monkeypatch.setattr(
        prov,
        "_ticket",
        {
            "custom_fields": {
                "assigned_hardware_ips": {"controller": "10.0.0.1"},
                "directives": {},
            }
        },
    )
    with patch.object(prov, "_ssh", type("SSH", (), {"run": staticmethod(mock_run)})()):
        result = await _ensure_prerequisites_one(
            "10.0.0.1",
            is_controller=True,
            extra_packages=[],
            endpoint_type="remotehosts",
        )

    assert "jq" in result["already_present"]
    assert "curl" in result["already_present"]
    assert "podman" in result["newly_installed"] or "podman" in result["failed"]
    assert "git" in result["newly_installed"] or "git" in result["failed"]
    assert result["status"] == "success"
    # Detection runs through rpm, not a shell lookup (#1583).
    assert not any("which " in c for _, c in call_log)


@pytest.mark.asyncio
async def test_ensure_prerequisites_fully_installed_read_only_host_unstalled(
    monkeypatch,
):
    """Issue #1583: a present package misread as missing stalled read_only
    tickets for half an hour. With rpm-based detection a fully provisioned
    controller reports already satisfied and never raises a policy
    question."""
    from agents.provisioning.server import (
        _ensure_prerequisites_one,
    )

    async def mock_run(host, cmd, **kwargs):
        if "rpm -q --" in cmd:
            return SSHResult(stdout="pkg-1.0-1.el10.x86_64\n")
        return SSHResult(stdout="ok")

    import agents.provisioning.server as prov

    monkeypatch.setattr(
        prov,
        "_ticket",
        {
            "custom_fields": {
                "assigned_hardware_ips": {"controller": "10.0.0.1"},
                "directives": {
                    "package_mutation": {"controller": "read_only"},
                },
            }
        },
    )
    with patch.object(prov, "_ssh", type("SSH", (), {"run": staticmethod(mock_run)})()):
        result = await _ensure_prerequisites_one(
            "10.0.0.1",
            is_controller=True,
            extra_packages=[],
            endpoint_type="remotehosts",
        )

    assert result["status"] == "success"
    assert result["newly_installed"] == []
    assert result["failed"] == []
    assert result["already_satisfied"] is True
    assert "podman" in result["already_present"]


@pytest.mark.asyncio
async def test_ensure_prerequisites_nothing_to_do_is_not_a_mutation(monkeypatch):
    """Issue #1583 case 2: dnf reporting "Nothing to do" means the packages
    were present all along -- reporting them as newly installed turned a
    no-op into an apparent policy violation. Observed state wins."""
    from agents.provisioning.server import (
        _ensure_prerequisites_one,
    )

    dnf_ran = False

    async def mock_run(host, cmd, **kwargs):
        if "dnf install" in cmd:
            # Model the scenario faithfully: pkg-1 was present all along,
            # so the pre-read was wrong and dnf creates no transaction.
            nonlocal dnf_ran
            dnf_ran = True
            return SSHResult(
                stdout="Package pkg-1 already installed.\nNothing to do.\n",
                exit_code=0,
            )
        if "rpm -q" in cmd:
            if dnf_ran:
                return SSHResult(stdout="pkg-1-2.0-1.el10.x86_64\n")
            return SSHResult(exit_code=1, stdout="")
        return SSHResult(stdout="ok")

    import agents.provisioning.server as prov

    monkeypatch.setattr(
        prov,
        "_ticket",
        {
            "custom_fields": {
                "assigned_hardware_ips": {"targets": ["10.0.0.2"]},
                # The default target role is read_only, which would skip
                # before reaching the install path under test.
                "directives": {"package_mutation": {"target": "allow"}},
            }
        },
    )
    with patch.object(prov, "_ssh", type("SSH", (), {"run": staticmethod(mock_run)})()):
        result = await _ensure_prerequisites_one(
            "10.0.0.2",
            is_controller=False,
            extra_packages=["pkg-1"],
            endpoint_type="remotehosts",
        )

    assert result["status"] == "success"
    assert result["newly_installed"] == []
    assert result["failed"] == []
    assert "pkg-1" in result["already_present"]
    assert result["already_satisfied"] is True


@pytest.mark.asyncio
async def test_newly_installed_requires_observed_presence(monkeypatch):
    """dnf exiting 0 is not proof: only packages observed missing before and
    present after count as newly installed, and a silent no-op failure (dnf 0
    but package still absent) is reported as failed, not installed."""
    from agents.provisioning.server import (
        _ensure_prerequisites_one,
    )

    async def mock_run(host, cmd, **kwargs):
        if "rpm -q" in cmd:
            return SSHResult(exit_code=1, stdout="")
        if "dnf install" in cmd:
            return SSHResult(stdout="Complete!", exit_code=0)
        return SSHResult(stdout="ok")

    import agents.provisioning.server as prov

    monkeypatch.setattr(
        prov,
        "_ticket",
        {
            "custom_fields": {
                "assigned_hardware_ips": {"targets": ["10.0.0.2"]},
                # The default target role is read_only, which would skip
                # before reaching the install path under test.
                "directives": {"package_mutation": {"target": "allow"}},
            }
        },
    )
    with patch.object(prov, "_ssh", type("SSH", (), {"run": staticmethod(mock_run)})()):
        result = await _ensure_prerequisites_one(
            "10.0.0.2",
            is_controller=False,
            extra_packages=["ghost"],
            endpoint_type="remotehosts",
        )

    assert result["newly_installed"] == []
    # ghost is the extra under test; nmap-ncat is the base package sharing
    # the same failing mock.
    assert result["failed"] == ["nmap-ncat", "ghost"]
    assert result["status"] == "failed"


@pytest.mark.asyncio
async def test_path_binary_outside_rpm_counts_as_present(monkeypatch):
    """An executable on PATH outside the rpm database (distroless image,
    static binary, container mount) still satisfies the requirement."""

    async def mock_run(host, cmd, **kwargs):
        if cmd.startswith("rpm -q --"):
            return SSHResult(exit_code=1, stdout="")
        if "command -v" in cmd:
            return SSHResult(stdout="/usr/local/bin/stub\nStub version 1.2\n")
        return SSHResult(stdout="ok")

    import agents.provisioning.server as prov

    with patch.object(prov, "_ssh", type("SSH", (), {"run": staticmethod(mock_run)})()):
        result = await prov._check_host_prerequisites_one("10.0.0.1")

    assert result["all_met"] is True
    entry = result["prerequisites"]["podman"]
    assert entry["installed"] is True
    assert entry["detection"]["command"] == "rpm -q -- podman"
    assert "fallback_output" in entry["detection"]


@pytest.mark.asyncio
async def test_ensure_prerequisites_target_reports_missing_base_packages(monkeypatch):
    """Protected targets report missing base packages for operator guidance."""
    from agents.provisioning.server import (
        _ensure_prerequisites_one,
    )

    async def mock_run(host, cmd, **kwargs):
        if "rpm -q -- nmap-ncat" in cmd:
            return SSHResult(exit_code=1, stdout="", stderr="")
        if "dnf install" in cmd:
            return SSHResult(stdout="Complete!")
        return SSHResult(stdout="ok")

    import agents.provisioning.server as prov

    monkeypatch.setattr(
        prov,
        "_ticket",
        {
            "custom_fields": {
                "assigned_hardware_ips": {"targets": ["10.0.0.2"]},
                "directives": {},
            }
        },
    )
    with patch.object(prov, "_ssh", type("SSH", (), {"run": staticmethod(mock_run)})()):
        result = await _ensure_prerequisites_one(
            "10.0.0.2",
            is_controller=False,
            extra_packages=[],
            endpoint_type="remotehosts",
        )

    assert result["missing_packages"] == ["nmap-ncat"]
    assert result["newly_installed"] == []
    assert result["status"] == "skipped"
    assert "podman" not in result.get("newly_installed", [])
    assert "podman" not in result.get("already_present", [])
    # The guidance payload carries the exact read that reported the
    # package missing, so the operator can contest it (#1583).
    evidence = result["detection_evidence"]
    assert evidence and evidence[0]["package"] == "nmap-ncat"
    assert evidence[0]["command"] == "rpm -q -- nmap-ncat 2>/dev/null"


@pytest.mark.asyncio
async def test_ensure_prerequisites_no_output_on_success(monkeypatch):
    """Successful installs don't include verbose dnf output."""
    from agents.provisioning.server import (
        _ensure_prerequisites_one,
    )

    async def mock_run(host, cmd, **kwargs):
        if "rpm -q" in cmd:
            return SSHResult(exit_code=1, stdout="", stderr="")
        if "dnf install" in cmd:
            return SSHResult(stdout="Lots of dnf output here...")
        return SSHResult(stdout="ok")

    import agents.provisioning.server as prov

    monkeypatch.setattr(
        prov,
        "_ticket",
        {
            "custom_fields": {
                "assigned_hardware_ips": {"targets": ["10.0.0.1"]},
                "directives": {"package_mutation": {"target": "allow"}},
            }
        },
    )
    with patch.object(prov, "_ssh", type("SSH", (), {"run": staticmethod(mock_run)})()):
        result = await _ensure_prerequisites_one(
            "10.0.0.1",
            is_controller=False,
            extra_packages=[],
            endpoint_type="remotehosts",
        )

    assert "output" not in result
    assert "Lots of dnf" not in str(result)


@pytest.mark.asyncio
async def test_ensure_prerequisites_reports_failures(monkeypatch):
    """Failed installs are reported in the failed list."""
    from agents.provisioning.server import (
        _ensure_prerequisites_one,
    )

    async def mock_run(host, cmd, **kwargs):
        if "rpm -q" in cmd:
            return SSHResult(exit_code=1, stdout="", stderr="")
        if "dnf install" in cmd:
            return SSHResult(exit_code=1, stdout="", stderr="No package found")
        return SSHResult(stdout="ok")

    import agents.provisioning.server as prov

    monkeypatch.setattr(
        prov,
        "_ticket",
        {
            "custom_fields": {
                "assigned_hardware_ips": {"targets": ["10.0.0.1"]},
                "directives": {"package_mutation": {"target": "allow"}},
            }
        },
    )
    with patch.object(prov, "_ssh", type("SSH", (), {"run": staticmethod(mock_run)})()):
        result = await _ensure_prerequisites_one(
            "10.0.0.1",
            is_controller=False,
            extra_packages=["nonexistent-pkg"],
            endpoint_type="remotehosts",
        )

    assert "nonexistent-pkg" in result["failed"]
    assert result["status"] == "failed"


# --- controller_only_install tests ---


def test_filter_controller_only_skips_non_controller():
    """When controller_only_install is true, non-controller hosts are skipped."""
    from agents.provisioning.server import _filter_controller_only

    hosts = ["ctrl", "target1", "target2"]
    provisioning = {"controller_only_install": True}
    filtered, skipped = _filter_controller_only(hosts, "ctrl", provisioning, "crucible")
    assert filtered == ["ctrl"]
    assert set(skipped.keys()) == {"target1", "target2"}
    for h in ["target1", "target2"]:
        assert skipped[h]["status"] == "skipped"
        assert "controller_only_install" in skipped[h]["message"]


def test_filter_controller_only_false_installs_all():
    """When controller_only_install is false, all hosts pass through."""
    from agents.provisioning.server import _filter_controller_only

    hosts = ["ctrl", "target1", "target2"]
    provisioning = {"controller_only_install": False}
    filtered, skipped = _filter_controller_only(hosts, "ctrl", provisioning, "crucible")
    assert filtered == hosts
    assert skipped == {}


def test_filter_controller_only_no_controller_host_passes_all():
    """When controller_host is empty, all hosts pass through regardless of flag."""
    from agents.provisioning.server import _filter_controller_only

    hosts = ["h1", "h2", "h3"]
    provisioning = {"controller_only_install": True}
    filtered, skipped = _filter_controller_only(hosts, "", provisioning, "crucible")
    assert filtered == hosts
    assert skipped == {}


def test_effective_controller_host_prefers_explicit_then_ticket(monkeypatch):
    from agents.provisioning import server

    monkeypatch.setattr(
        server,
        "_ticket",
        {
            "custom_fields": {
                "assigned_hardware_ips": {"controller": "ticket-controller"}
            }
        },
    )

    assert _effective_controller_host(" explicit-controller ") == "explicit-controller"
    assert _effective_controller_host("") == "ticket-controller"

    monkeypatch.setattr(server, "_ticket", {})
    assert _effective_controller_host("") == ""


@pytest.mark.asyncio
async def test_ensure_harness_defaults_controller_from_ticket(monkeypatch):
    """Omitting controller_host must not turn targets into install hosts."""
    from agents.provisioning import server

    provider = MockSkillProvider(private_config={"crucible": CRUCIBLE_PRIVATE_CONFIG})
    handlers = make_provisioning_handlers(MockSSHExecutor(), provider)
    monkeypatch.setattr(
        server,
        "_ticket",
        {
            "custom_fields": {
                "assigned_hardware_ips": {
                    "controller": "controller",
                    "targets": ["client", "server"],
                }
            }
        },
    )
    called: list[str] = []

    async def ensure_one(host: str, *args: object, **kwargs: object) -> dict:
        called.append(host)
        return {"host": host, "status": "already_installed"}

    monkeypatch.setattr(server, "_ensure_harness_one", ensure_one)

    result = await handlers["ensure_harness_installed"](
        hosts=["client", "server"], harness_name="crucible"
    )

    assert called == ["controller"]
    assert result["results"]["controller"]["status"] == "already_installed"
    assert result["results"]["client"]["status"] == "skipped"
    assert result["results"]["server"]["status"] == "skipped"
    assert "1 success, 2 skipped, 0 failed" in result["summary"]


@pytest.mark.asyncio
async def test_verify_harness_defaults_controller_from_ticket(monkeypatch):
    """Harness verification follows the same ticket-owned controller scope."""
    from agents.provisioning import server

    provider = MockSkillProvider(private_config={"crucible": CRUCIBLE_PRIVATE_CONFIG})
    handlers = make_provisioning_handlers(MockSSHExecutor(), provider)
    monkeypatch.setattr(
        server,
        "_ticket",
        {
            "custom_fields": {
                "assigned_hardware_ips": {
                    "controller": "controller",
                    "targets": ["client", "server"],
                }
            }
        },
    )
    called: list[str] = []

    async def verify_one(host: str, *args: object, **kwargs: object) -> dict:
        called.append(host)
        return {"host": host, "verified": True, "status": "verified"}

    monkeypatch.setattr(server, "_verify_harness_install_one", verify_one)

    result = await handlers["verify_harness_install"](
        hosts=["client", "server"], harness_name="crucible"
    )

    assert called == ["controller"]
    assert result["results"]["client"]["status"] == "skipped"
    assert result["results"]["server"]["status"] == "skipped"
    assert "1 success, 2 skipped, 0 failed" in result["summary"]


def test_filter_controller_only_default_is_true():
    """When controller_only_install is absent, it defaults to True."""
    from agents.provisioning.server import _filter_controller_only

    hosts = ["ctrl", "target1"]
    provisioning = {}
    filtered, skipped = _filter_controller_only(
        hosts, "ctrl", provisioning, "myharness"
    )
    assert filtered == ["ctrl"]
    assert "target1" in skipped


def test_filter_controller_only_server_module():
    """The server.py module has its own _filter_controller_only."""
    from agents.provisioning.server import _filter_controller_only

    hosts = ["ctrl", "target1", "target2"]
    provisioning = {"controller_only_install": True}
    filtered, skipped = _filter_controller_only(hosts, "ctrl", provisioning, "crucible")
    assert filtered == ["ctrl"]
    assert set(skipped.keys()) == {"target1", "target2"}


@pytest.mark.asyncio
async def test_install_harness_tool_has_controller_host():
    """install_harness tool schema includes controller_host property."""
    from agents.provisioning.server import get_registered_tools

    tools = await get_registered_tools()
    tool = next(t for t in tools if t.name == "install_harness")
    assert "controller_host" in tool.input_schema["properties"]


@pytest.mark.asyncio
async def test_ensure_harness_installed_tool_has_controller_host():
    """ensure_harness_installed tool schema includes controller_host property."""
    from agents.provisioning.server import get_registered_tools

    tools = await get_registered_tools()
    tool = next(t for t in tools if t.name == "ensure_harness_installed")
    assert "controller_host" in tool.input_schema["properties"]


@pytest.mark.asyncio
async def test_all_install_tools_have_controller_host():
    """All install-related tools have controller_host in their schema."""
    from agents.provisioning.server import get_registered_tools

    tools = await get_registered_tools()
    install_tools = [
        "install_harness",
        "ensure_harness_installed",
        "uninstall_harness",
        "verify_harness_install",
        "check_existing_install",
        "update_install",
    ]
    for name in install_tools:
        tool = next(t for t in tools if t.name == name)
        assert "controller_host" in tool.input_schema["properties"], (
            f"Tool {name} missing controller_host property"
        )


@pytest.mark.asyncio
async def test_verify_crucible_warns_when_identity_is_missing(mock_ssh, monkeypatch):
    """A fresh host has no crucible identity; verification stays verified
    (services and harness are fine) but the message must carry the
    warning so the run-file email failure is surfaced near the cause."""
    from agents.provisioning import server

    monkeypatch.setattr(server, "_ssh", mock_ssh)
    mock_ssh._results = {
        "/opt/crucible/bin/crucible help": SSHResult(stdout="crucible help"),
        "if [ -r": SSHResult(stdout="available=1\nbytes=1234\n"),
        "/root/.crucible/identity": SSHResult(stdout="identity=0"),
    }

    result = await _verify_harness_install_one(
        "controller",
        "crucible",
        CRUCIBLE_PRIVATE_CONFIG["provisioning"],
    )

    assert result["verified"] is True
    assert result["identity_ready"] is False
    assert "CRUCIBLE_EMAIL" in result["message"]


@pytest.mark.asyncio
async def test_identity_probe_failure_is_not_reported_as_missing_email(
    mock_ssh, monkeypatch
):
    from agents.provisioning import server

    monkeypatch.setattr(server, "_ssh", mock_ssh)
    mock_ssh._results = {
        "/opt/crucible/bin/crucible help": SSHResult(stdout="crucible help"),
        "if [ -r": SSHResult(stdout="available=1\nbytes=1234\n"),
        "/root/.crucible/identity": SSHResult(
            stdout="", stderr="SSH probe failed", exit_code=255
        ),
    }

    result = await _verify_harness_install_one(
        "controller",
        "crucible",
        CRUCIBLE_PRIVATE_CONFIG["provisioning"],
    )

    assert result["verified"] is True
    assert result["identity_ready"] is None
    assert "identity probe did not complete" in result["message"]
    assert "missing CRUCIBLE_EMAIL" not in result["message"]


@pytest.mark.asyncio
async def test_identity_probe_spawn_exception_leaves_readiness_unknown(
    mock_ssh, monkeypatch
):
    from agents.provisioning import server

    original_run = mock_ssh.run

    async def fail_identity_probe(host, command, timeout=300):
        if "/root/.crucible/identity" in command:
            raise OSError("could not create SSH subprocess")
        return await original_run(host, command, timeout=timeout)

    monkeypatch.setattr(server, "_ssh", mock_ssh)
    monkeypatch.setattr(mock_ssh, "run", fail_identity_probe)

    result = await _verify_harness_install_one(
        "controller",
        "crucible",
        CRUCIBLE_PRIVATE_CONFIG["provisioning"],
    )

    assert result["verified"] is True
    assert result["identity_ready"] is None
    assert "identity probe did not complete" in result["message"]
    assert "missing CRUCIBLE_EMAIL" not in result["message"]


@pytest.mark.parametrize(
    ("identity_contents", "expected"),
    [
        ('CRUCIBLE_EMAIL="person@example.com"\n', "identity=1"),
        ("export CRUCIBLE_EMAIL='person@example.com'\n", "identity=1"),
        ('CRUCIBLE_EMAIL=""\n', "identity=0"),
        ("CRUCIBLE_EMAIL=''\n", "identity=0"),
        ("# CRUCIBLE_EMAIL=person@example.com\n", "identity=0"),
        ("CRUCIBLE_EMAIL= # not configured\n", "identity=0"),
        (
            'CRUCIBLE_EMAIL="person@example.com"\nCRUCIBLE_EMAIL=""\n',
            "identity=0",
        ),
        (
            'CRUCIBLE_EMAIL=""\nCRUCIBLE_EMAIL="person@example.com"\n',
            "identity=1",
        ),
    ],
    ids=[
        "double-quoted",
        "single-quoted",
        "empty-double",
        "empty-single",
        "commented",
        "empty-with-comment",
        "last-empty-wins",
        "last-nonempty-wins",
    ],
)
def test_crucible_identity_probe_requires_active_nonempty_email(
    tmp_path, identity_contents, expected
):
    identity_file = tmp_path / "identity"
    identity_file.write_text(identity_contents)

    result = subprocess.run(
        ["bash", "-c", _crucible_identity_probe_command(str(identity_file))],
        check=True,
        capture_output=True,
        text=True,
    )

    assert result.stdout == expected


@pytest.mark.asyncio
async def test_ensure_existing_install_preserves_identity_warning(monkeypatch):
    from agents.provisioning import server

    async def existing_install(*args, **kwargs):
        return {"installed": True, "version": "1.2.3"}

    async def verified_install(*args, **kwargs):
        return {
            "verified": True,
            "identity_ready": False,
            "message": (
                "crucible verified (warning: /root/.crucible/identity is "
                "missing CRUCIBLE_EMAIL — run-file validation will fail until "
                "it is set)"
            ),
        }

    monkeypatch.setattr(server, "_check_existing_install_one", existing_install)
    monkeypatch.setattr(server, "_verify_harness_install_one", verified_install)

    result = await server._ensure_harness_one("controller", "crucible", {}, {}, {})

    assert result["status"] == "already_installed"
    assert "warning:" in result["message"]
    assert "missing CRUCIBLE_EMAIL" in result["message"]


@pytest.mark.asyncio
async def test_verify_annotates_changed_host_key_with_tool_guidance(
    mock_ssh, monkeypatch
):
    """Report the target and point to tool-based handling."""
    from agents.provisioning import server

    monkeypatch.setattr(server, "_ssh", mock_ssh)
    mock_ssh._results = {
        "/opt/crucible/bin/crucible help": SSHResult(
            exit_code=255,
            stderr=(
                "@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@\n"
                "@    WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!     @\n"
                "@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@\n"
                "Offending ED25519 key in /root/.ssh/known_hosts:61\n"
                "Host key for 10.6.60.88 has changed and you have requested strict checking.\n"
                "Host key verification failed.\n"
            ),
        ),
    }

    result = await _verify_harness_install_one(
        "controller",
        "crucible",
        CRUCIBLE_PRIVATE_CONFIG["provisioning"],
    )

    assert result["verified"] is False
    assert "10.6.60.88" in result["error"]
    assert "host-key replacement tool" in result["error"]
    assert "ssh-keygen" not in result["error"]


def test_filter_controller_only_injects_missing_controller():
    """controller_host is authoritative: scope to it even when hosts omits it."""
    filtered, skipped = _filter_controller_only(
        ["client", "server"], "ctrl", {"controller_only_install": True}
    )
    assert filtered == ["ctrl"]
    assert set(skipped) == {"client", "server"}
    assert all(r["status"] == "skipped" for r in skipped.values())


def test_filter_controller_only_keeps_controller_when_listed():
    filtered, skipped = _filter_controller_only(
        ["ctrl", "client"], "ctrl", {"controller_only_install": True}
    )
    assert filtered == ["ctrl"]
    assert set(skipped) == {"client"}


def test_filter_controller_only_noop_without_flag_or_host():
    assert _filter_controller_only(["h1"], "", {"controller_only_install": True}) == (
        ["h1"],
        {},
    )
    assert _filter_controller_only(
        ["h1"], "ctrl", {"controller_only_install": False}
    ) == (["h1"], {})


@pytest.mark.asyncio
async def test_ensure_prerequisites_injects_controller_end_to_end(monkeypatch):
    """#1402: with hosts=['client','server'] and a dedicated controller
    omitted from the list, harness prerequisites were installed on nobody
    while both endpoints reported success. The controller must be injected;
    base packages still run on every listed host."""
    import agents.provisioning.server as srv
    from tests.conftest import make_provisioning_handlers

    harness_calls: dict[str, list[str]] = {}
    installed: set[tuple[str, str]] = set()

    async def run(host, cmd, timeout=300, **kwargs):
        for pkg in ("podman", "git", "jq", "curl", "nmap-ncat"):
            if f"rpm -q -- {pkg}" in cmd:
                if (host, pkg) in installed or pkg != "podman":
                    return SSHResult(stdout=f"{pkg}-1.0-1.el10.x86_64")
                return SSHResult(exit_code=1, stdout="")
        if "command -v" in cmd:
            return SSHResult(exit_code=1, stdout="", stderr="")
        if "dnf install" in cmd:
            harness_calls.setdefault(host, []).append(cmd)
            installed.add((host, "podman"))
            return SSHResult(stdout="Complete!")
        return SSHResult(stdout="ok")

    ssh = MockSSHExecutor()
    ssh.run = run  # type: ignore[method-assign]
    monkeypatch.setattr(
        srv,
        "_ticket",
        {
            "custom_fields": {
                "assigned_hardware_ips": {
                    "controller": "10.0.0.1",
                    "targets": ["10.0.0.2", "10.0.0.3"],
                },
                "directives": {"endpoint_type": "remotehosts"},
            }
        },
    )
    handlers = make_provisioning_handlers(ssh)

    result = await handlers["ensure_prerequisites"](
        hosts=["10.0.0.2", "10.0.0.3"], controller_host="10.0.0.1"
    )

    # All three hosts appear; the injected controller is present.
    assert set(result["results"]) == {"10.0.0.1", "10.0.0.2", "10.0.0.3"}
    # Nothing is skipped — base packages run everywhere.
    assert all(r.get("status") != "skipped" for r in result["results"].values())
    # Harness prereqs (podman/git) were only attempted on the controller.
    controller_cmds = harness_calls.get("10.0.0.1", [])
    assert any("podman" in c or "git" in c for c in controller_cmds)
    for host in ("10.0.0.2", "10.0.0.3"):
        assert not any("podman" in c or "git" in c for c in harness_calls.get(host, []))
    assert "3 host(s)" in result["summary"]


@pytest.mark.asyncio
async def test_ensure_prerequisites_whitespace_controller_matches(monkeypatch):
    """A whitespace-padded controller_host must match the listed host, not
    inject a bogus target."""

    async def run(host, cmd, timeout=300, **kwargs):
        if "which podman" in cmd or "which git" in cmd:
            return SSHResult(exit_code=1, stdout="", stderr="")
        if "rpm -q -- nmap-ncat" in cmd:
            return SSHResult(stdout="nmap-ncat-2")
        if "dnf install" in cmd:
            return SSHResult(stdout="Complete!")
        return SSHResult(stdout="ok")

    ssh = MockSSHExecutor()
    ssh.run = run  # type: ignore[method-assign]
    import agents.provisioning.server as srv

    monkeypatch.setattr(
        srv,
        "_ticket",
        {
            "custom_fields": {
                "assigned_hardware_ips": {
                    "controller": "10.0.0.1",
                    "targets": ["10.0.0.2", "10.0.0.3"],
                },
                "directives": {"endpoint_type": "remotehosts"},
            }
        },
    )
    handlers = make_provisioning_handlers(ssh)

    result = await handlers["ensure_prerequisites"](
        hosts=["10.0.0.1"], controller_host=" 10.0.0.1 "
    )
    # No duplicate/injected bogus host.
    assert set(result["results"]) == {"10.0.0.1"}


def test_summarize_skipped_not_double_counted():
    """A result carrying status='skipped' plus an installed marker must stay
    in the skipped bucket only."""
    from agents.provisioning.server import _summarize

    summary = _summarize(
        {
            "ctrl": {"status": "success", "installed": True},
            "ep1": {"status": "skipped", "installed": True},
        }
    )
    assert "1 success, 1 skipped, 0 failed" in summary["summary"]


def test_effective_controller_host_prefers_allocation_over_stale_context(monkeypatch):
    from agents.provisioning import server

    monkeypatch.setattr(
        server,
        "_ticket",
        {
            "custom_fields": {
                "assigned_hardware_ips": {"controller": "current-controller"},
                "crucible_controller_context": {"host": "stale-controller"},
            }
        },
    )

    assert _effective_controller_host("") == "current-controller"


def test_effective_controller_host_prefers_ssh_projection(monkeypatch):
    from agents.provisioning import server

    monkeypatch.setattr(
        server,
        "_ticket",
        {
            "custom_fields": {
                "ssh_hardware_ips": {"controller": "ssh-controller"},
                "assigned_hardware_ips": {"controller": "private-controller"},
                "crucible_controller_context": {"host": "stale-controller"},
            }
        },
    )

    assert _effective_controller_host("") == "ssh-controller"


def test_effective_controller_host_respects_empty_allocation(monkeypatch):
    from agents.provisioning import server

    monkeypatch.setattr(
        server,
        "_ticket",
        {
            "custom_fields": {
                "ssh_hardware_ips": {"controller": "stale-ssh-controller"},
                "assigned_hardware_ips": {"controller": ""},
                "crucible_controller_context": {"host": "stale-controller"},
            }
        },
    )

    assert _effective_controller_host("") == ""


def test_effective_controller_host_uses_assigned_when_ssh_is_empty(monkeypatch):
    from agents.provisioning import server

    monkeypatch.setattr(
        server,
        "_ticket",
        {
            "custom_fields": {
                "ssh_hardware_ips": {"controller": ""},
                "assigned_hardware_ips": {"controller": "assigned-controller"},
            }
        },
    )

    assert _effective_controller_host("") == "assigned-controller"


def test_effective_controller_host_treats_targets_only_allocation_as_no_controller(
    monkeypatch,
):
    from agents.provisioning import server

    monkeypatch.setattr(
        server,
        "_ticket",
        {
            "custom_fields": {
                "ssh_hardware_ips": {"client": "ssh-client"},
                "assigned_hardware_ips": {"client": "private-client"},
                "crucible_controller_context": {"host": "stale-controller"},
            }
        },
    )

    assert _effective_controller_host("") == ""


def test_effective_controller_host_ignores_stale_ssh_for_targets_only_allocation(
    monkeypatch,
):
    from agents.provisioning import server

    monkeypatch.setattr(
        server,
        "_ticket",
        {
            "custom_fields": {
                "assigned_hardware_ips": {"client": "private-client"},
                "ssh_hardware_ips": {"controller": "stale-controller"},
            }
        },
    )

    assert _effective_controller_host("") == ""


@pytest.mark.asyncio
async def test_check_crucible_coordination_ports_reports_failure(mock_ssh, monkeypatch):
    from agents.provisioning import server

    monkeypatch.setattr(server, "_initialized", True)
    monkeypatch.setattr(server, "_ssh", mock_ssh)
    mock_ssh._results = {
        "</dev/tcp/controller/6379": SSHResult(stdout="124\n"),
    }

    result = json.loads(
        await server.check_crucible_coordination_ports(
            ["sut"], "controller", ports=[6379]
        )
    )

    assert result["ok"] is False
    assert result["results"]["sut"]["checks"][0]["state"] == "blocked"
    assert result["results"]["sut"]["checks"][0]["reachable"] is False


@pytest.mark.asyncio
async def test_check_crucible_coordination_ports_reports_success(mock_ssh, monkeypatch):
    from agents.provisioning import server

    monkeypatch.setattr(server, "_initialized", True)
    monkeypatch.setattr(server, "_ssh", mock_ssh)
    mock_ssh._results = {
        "</dev/tcp/controller/6379": SSHResult(stdout="0\n"),
    }

    result = json.loads(
        await server.check_crucible_coordination_ports(
            ["sut"], "controller", ports=[6379]
        )
    )

    assert result["ok"] is True
    assert result["results"]["sut"]["checks"][0]["reachable"] is True


@pytest.mark.asyncio
async def test_check_crucible_coordination_ports_refused_is_firewall_open(
    mock_ssh, monkeypatch
):
    from agents.provisioning import server

    monkeypatch.setattr(server, "_initialized", True)
    monkeypatch.setattr(server, "_ssh", mock_ssh)
    mock_ssh._results = {
        "</dev/tcp/controller/6379": SSHResult(stdout="1\n"),
    }

    result = json.loads(
        await server.check_crucible_coordination_ports(
            ["sut"], "controller", ports=[6379]
        )
    )

    assert result["ok"] is True
    assert result["results"]["sut"]["checks"][0]["state"] == "closed"


@pytest.mark.asyncio
async def test_verify_crucible_detects_stale_bind_mount_without_restarting(
    mock_ssh, monkeypatch
):
    """#1356: verification reports a stale container bind mount read-only —
    the container sees an empty install tree while the host path is fine —
    and never restarts anything."""
    from agents.provisioning import server

    monkeypatch.setattr(server, "_ssh", mock_ssh)

    commands: list[str] = []

    async def run(host, command, timeout=300):
        commands.append(command)
        if "podman ps" in command:
            return SSHResult(stdout="crucible-image-sourcing-x86_64\n")
        if "podman inspect" in command:
            return SSHResult(stdout=CRUCIBLE_MOUNTS_COVERING)
        if command.endswith(" true"):
            # The exec sanity probe succeeds: the container is alive, so a
            # failed install-tree probe is a genuine stale bind mount.
            return SSHResult(exit_code=0, stdout="")
        if "podman exec" in command:
            return SSHResult(exit_code=1, stdout="", stderr="")
        if "crucible help" in command:
            return SSHResult(stdout="crucible help")
        if "if [ -r" in command:
            return SSHResult(stdout="available=1\nbytes=1234\n")
        if "/root/.crucible/identity" in command:
            return SSHResult(stdout="identity=1")
        return SSHResult(stdout="ok")

    mock_ssh.run = run  # type: ignore[method-assign]

    result = await _verify_harness_install_one(
        "controller",
        "crucible",
        CRUCIBLE_PRIVATE_CONFIG["provisioning"],
    )

    assert result["harness_verified"] is True
    assert result["context_ready"] is True
    # The stale container fails verification with a named warning.
    assert result["verified"] is False
    assert result["containers"] == [
        {
            "id": "crucible-image-sourcing-x86_64",
            "name": "crucible-image-sourcing-x86_64",
            "state": "stale_bind_mount",
        }
    ]
    assert "stale bind mount" in result["message"]
    assert "crucible-image-sourcing-x86_64" in result["message"]
    # Read-only: no restart was issued.
    assert not any("podman restart" in command for command in commands)


@pytest.mark.asyncio
async def test_verify_crucible_healthy_containers_pass(mock_ssh, monkeypatch):
    from agents.provisioning import server

    monkeypatch.setattr(server, "_ssh", mock_ssh)
    mock_ssh._results = {
        "/opt/crucible/bin/crucible help": SSHResult(stdout="crucible help"),
        "if [ -r": SSHResult(stdout="available=1\nbytes=1234\n"),
        "/root/.crucible/identity": SSHResult(stdout="identity=1"),
        "podman ps": SSHResult(stdout="crucible-cdm\ncrucible-valkey\n"),
        "podman inspect": SSHResult(stdout=CRUCIBLE_MOUNTS_COVERING),
        "podman exec": SSHResult(exit_code=0, stdout=""),
    }

    result = await _verify_harness_install_one(
        "controller",
        "crucible",
        CRUCIBLE_PRIVATE_CONFIG["provisioning"],
    )

    assert result["verified"] is True
    assert all(c["state"] == "healthy" for c in result["containers"])
    assert "warning" not in result["message"]


@pytest.mark.asyncio
async def test_install_path_restarts_stale_containers(mock_ssh, monkeypatch):
    """#1356: the mutating install path restarts pre-existing crucible
    containers — an install that replaces the install tree invalidates
    every prior bind mount by construction."""
    from agents.provisioning import server

    monkeypatch.setattr(server, "_ssh", mock_ssh)

    async def fake_install(
        host, harness_name, private_config, provisioning, constraints, branch=""
    ):
        return {
            "host": host,
            "harness": harness_name,
            "status": "success",
            "install_path": "/opt/crucible",
            "message": "installed",
        }

    async def fake_check(host, harness_name, provisioning, install_path=""):
        return {"host": host, "installed": False}

    monkeypatch.setattr(server, "_install_harness_one", fake_install)
    monkeypatch.setattr(server, "_check_existing_install_one", fake_check)
    # The container is stale until the restart, healthy after it.
    restarted = {"done": False}

    async def run(host, command, timeout=300):
        if "podman restart" in command:
            restarted["done"] = True
            return SSHResult(exit_code=0, stdout="")
        if command.endswith(" true"):
            # Exec sanity probe: the container is alive.
            return SSHResult(exit_code=0, stdout="")
        if "podman exec" in command:
            return SSHResult(
                exit_code=0 if restarted["done"] else 1, stdout="", stderr=""
            )
        if "podman ps" in command:
            return SSHResult(stdout="crucible-image-sourcing-x86_64\n")
        if "podman inspect" in command:
            return SSHResult(stdout=CRUCIBLE_MOUNTS_COVERING)
        if "crucible help" in command:
            return SSHResult(stdout="crucible help")
        if "if [ -r" in command:
            return SSHResult(stdout="available=1\nbytes=1234\n")
        return SSHResult(stdout="ok")

    mock_ssh.run = run  # type: ignore[method-assign]

    result = await server._ensure_harness_one(
        "controller",
        "crucible",
        CRUCIBLE_PRIVATE_CONFIG,
        CRUCIBLE_PRIVATE_CONFIG["provisioning"],
        CRUCIBLE_PRIVATE_CONFIG.get("constraints", {}),
    )

    assert restarted["done"] is True
    assert result["status"] == "success"
    assert result["restarted_containers"] == ["crucible-image-sourcing-x86_64"]
    assert "restarted 1 stale container" in result["message"]


@pytest.mark.asyncio
async def test_install_path_skips_restart_without_containers(mock_ssh, monkeypatch):
    from agents.provisioning import server

    monkeypatch.setattr(server, "_ssh", mock_ssh)

    async def fake_install(
        host, harness_name, private_config, provisioning, constraints, branch=""
    ):
        return {
            "host": host,
            "harness": harness_name,
            "status": "success",
            "install_path": "/opt/crucible",
            "message": "installed",
        }

    async def fake_check(host, harness_name, provisioning, install_path=""):
        return {"host": host, "installed": False}

    monkeypatch.setattr(server, "_install_harness_one", fake_install)
    monkeypatch.setattr(server, "_check_existing_install_one", fake_check)
    mock_ssh._results = {
        "podman ps": SSHResult(stdout="", exit_code=0),
    }

    result = await server._ensure_harness_one(
        "controller",
        "crucible",
        CRUCIBLE_PRIVATE_CONFIG,
        CRUCIBLE_PRIVATE_CONFIG["provisioning"],
        CRUCIBLE_PRIVATE_CONFIG.get("constraints", {}),
    )

    # Fresh install: no containers to restart, no restart command issued.
    assert not any("restart" in call["command"] for call in mock_ssh.calls)
    assert "restarted_containers" not in result


@pytest.mark.asyncio
async def test_verify_crucible_fails_closed_when_inventory_unavailable(
    mock_ssh, monkeypatch
):
    """#1356: a podman failure must fail verification, not pass it with an
    empty container list."""
    from agents.provisioning import server

    monkeypatch.setattr(server, "_ssh", mock_ssh)
    mock_ssh._results = {
        "/opt/crucible/bin/crucible help": SSHResult(stdout="crucible help"),
        "if [ -r": SSHResult(stdout="available=1\nbytes=1234\n"),
        "/root/.crucible/identity": SSHResult(stdout="identity=1"),
        "podman ps": SSHResult(
            exit_code=1, stdout="", stderr="cannot connect to podman socket"
        ),
    }

    result = await _verify_harness_install_one(
        "controller",
        "crucible",
        CRUCIBLE_PRIVATE_CONFIG["provisioning"],
    )

    assert result["verified"] is False
    assert "container inventory could not be verified" in result["message"]
    assert "podman socket" in result["message"]


@pytest.mark.asyncio
async def test_verify_crucible_fails_closed_when_containers_exceed_cap(
    mock_ssh, monkeypatch
):
    """#1356: truncating the container list would let a stale 17th container
    pass verification; the cap must fail closed instead."""
    from agents.provisioning import server

    monkeypatch.setattr(server, "_ssh", mock_ssh)
    monkeypatch.setattr(server, "_MAX_CONTAINER_INSPECT", 2)
    mock_ssh._results = {
        "/opt/crucible/bin/crucible help": SSHResult(stdout="crucible help"),
        "if [ -r": SSHResult(stdout="available=1\nbytes=1234\n"),
        "/root/.crucible/identity": SSHResult(stdout="identity=1"),
        "podman ps": SSHResult(stdout="crucible-a\ncrucible-b\ncrucible-c\n"),
    }

    result = await _verify_harness_install_one(
        "controller",
        "crucible",
        CRUCIBLE_PRIVATE_CONFIG["provisioning"],
    )

    assert result["verified"] is False
    assert "inspection cap" in result["message"]


@pytest.mark.asyncio
async def test_install_path_container_inventory_failure_keeps_result(
    mock_ssh, monkeypatch
):
    """B2: an inventory failure during the post-install restart must not
    raise out of _ensure_harness_one — the successful install result is
    kept and the failure recorded for the caller."""
    from agents.provisioning import server

    monkeypatch.setattr(server, "_ssh", mock_ssh)

    async def fake_install(
        host, harness_name, private_config, provisioning, constraints, branch=""
    ):
        return {
            "host": host,
            "harness": harness_name,
            "status": "success",
            "install_path": "/opt/crucible",
            "message": "installed",
        }

    async def fake_check(host, harness_name, provisioning, install_path=""):
        return {"host": host, "installed": False}

    monkeypatch.setattr(server, "_install_harness_one", fake_install)
    monkeypatch.setattr(server, "_check_existing_install_one", fake_check)

    async def run(host, command, timeout=300):
        if "podman ps" in command:
            return SSHResult(
                exit_code=1, stdout="", stderr="cannot connect to podman socket"
            )
        if "crucible help" in command:
            return SSHResult(stdout="crucible help")
        if "if [ -r" in command:
            return SSHResult(stdout="available=1\nbytes=1234\n")
        return SSHResult(stdout="ok")

    mock_ssh.run = run  # type: ignore[method-assign]

    result = await server._ensure_harness_one(
        "controller",
        "crucible",
        CRUCIBLE_PRIVATE_CONFIG,
        CRUCIBLE_PRIVATE_CONFIG["provisioning"],
        CRUCIBLE_PRIVATE_CONFIG.get("constraints", {}),
    )

    # The install result survives; the restart failure is recorded.
    assert result["status"] == "install_succeeded_verify_failed"
    assert "podman socket" in result["restart_errors"]["inventory"]
    # No container was restarted: the inventory never existed.
    assert "restarted_containers" not in result


@pytest.mark.asyncio
async def test_batch_install_container_inventory_failure_keeps_other_hosts(
    mock_ssh, monkeypatch
):
    """B2: in install_harness, one host's inventory failure must not abort
    the batch — every host keeps its install result."""
    import json

    from agents.provisioning import server

    monkeypatch.setattr(server, "_ssh", mock_ssh)

    async def fake_install(
        host, harness_name, private_config, provisioning, constraints, branch=""
    ):
        return {
            "host": host,
            "harness": harness_name,
            "status": "success",
            "install_path": "/opt/crucible",
            "message": "installed",
        }

    async def fake_gather(hosts, fn, *args, **kwargs):
        return {host: await fn(host, *args, **kwargs) for host in hosts}

    monkeypatch.setattr(server, "_install_harness_one", fake_install)
    monkeypatch.setattr(server, "_gather_for_hosts", fake_gather)

    async def fake_init() -> None:
        return None

    monkeypatch.setattr(server, "_ensure_init", fake_init)

    class FakeSkillProvider:
        async def get_all_private_config(self, harness_name: str) -> dict:
            return CRUCIBLE_PRIVATE_CONFIG

    monkeypatch.setattr(server, "_skill_provider", FakeSkillProvider())
    monkeypatch.setattr(
        server,
        "_ticket",
        {
            "custom_fields": {
                "assigned_hardware_ips": {"targets": ["good-host", "bad-host"]},
                "directives": {"package_mutation": {"target": "allow"}},
            }
        },
    )

    async def run(host, command, timeout=300):
        if "podman ps" in command:
            if host == "bad-host":
                return SSHResult(
                    exit_code=1, stdout="", stderr="cannot connect to podman socket"
                )
            return SSHResult(stdout="", exit_code=0)
        return SSHResult(stdout="ok")

    mock_ssh.run = run  # type: ignore[method-assign]

    summary = json.loads(
        await server.install_harness(
            ["good-host", "bad-host"],
            "crucible",
        )
    )

    assert summary["summary"] == "2 host(s): 2 success, 0 skipped, 0 failed"
    by_host = {r["host"]: r for r in summary["results"].values()}
    assert "podman socket" in by_host["bad-host"]["restart_errors"]["inventory"]
    assert "restart_errors" not in by_host["good-host"]
    assert "restart_error" not in by_host["good-host"]


@pytest.mark.asyncio
async def test_container_dying_mid_inspect_is_uninspectable_not_stale(
    mock_ssh, monkeypatch
):
    """N1: a non-zero podman exec that also fails the trivial exec probe
    means the container is dying — that must not be diagnosed as a stale
    bind mount (which would trigger a needless restart)."""
    from agents.provisioning import server

    monkeypatch.setattr(server, "_ssh", mock_ssh)

    async def run(host, command, timeout=300):
        if "podman ps" in command:
            return SSHResult(stdout="crucible-cdm\trunning\n")
        if "podman exec" in command:
            # Both the probe and the sanity exec fail: no shell inside.
            return SSHResult(exit_code=126, stdout="", stderr="permission denied")
        if "crucible help" in command:
            return SSHResult(stdout="crucible help")
        if "if [ -r" in command:
            return SSHResult(stdout="available=1\nbytes=1234\n")
        if "/root/.crucible/identity" in command:
            return SSHResult(stdout="identity=1")
        return SSHResult(stdout="ok")

    mock_ssh.run = run  # type: ignore[method-assign]

    result = await _verify_harness_install_one(
        "controller",
        "crucible",
        CRUCIBLE_PRIVATE_CONFIG["provisioning"],
    )

    # Unknown state fails verification closed, but is not called stale.
    assert result["verified"] is False
    assert result["containers"] == [
        {"id": "crucible-cdm", "name": "crucible-cdm", "state": "uninspectable"}
    ]
    assert "could not be inspected" in result["message"]
    assert "stale bind mount" not in result["message"]


@pytest.mark.asyncio
async def test_stopped_container_reported_without_failing_verification(
    mock_ssh, monkeypatch
):
    """N3: a stopped container cannot be exec-probed; it is reported as
    ``stopped`` instead of being silently absent from the inventory."""
    from agents.provisioning import server

    monkeypatch.setattr(server, "_ssh", mock_ssh)

    commands: list[str] = []

    async def run(host, command, timeout=300):
        commands.append(command)
        if "podman ps" in command:
            return SSHResult(stdout="crucible-cdm\texited\ncrucible-valkey\trunning\n")
        if "podman inspect" in command:
            return SSHResult(stdout=CRUCIBLE_MOUNTS_COVERING)
        if command.endswith(" true"):
            return SSHResult(exit_code=0, stdout="")
        if "podman exec" in command:
            return SSHResult(exit_code=0, stdout="")
        if "crucible help" in command:
            return SSHResult(stdout="crucible help")
        if "if [ -r" in command:
            return SSHResult(stdout="available=1\nbytes=1234\n")
        if "/root/.crucible/identity" in command:
            return SSHResult(stdout="identity=1")
        return SSHResult(stdout="ok")

    mock_ssh.run = run  # type: ignore[method-assign]

    result = await _verify_harness_install_one(
        "controller",
        "crucible",
        CRUCIBLE_PRIVATE_CONFIG["provisioning"],
    )

    states = {c["name"]: c["state"] for c in result["containers"]}
    assert states == {"crucible-cdm": "stopped", "crucible-valkey": "healthy"}
    assert result["verified"] is True
    # A stopped container is never probed or restarted from verification.
    assert not any("crucible-cdm" in command for command in commands)


@pytest.mark.asyncio
async def test_podman_inspection_template_survives_shell(
    mock_ssh, monkeypatch, tmp_path
):
    """The Go template must arrive at Podman with both pairs of braces."""
    from agents.provisioning import server

    fake_podman = tmp_path / "podman"
    fake_podman.write_text(
        "#!/bin/sh\n"
        '[ "$1" = inspect ] && [ "$2" = container-id ] && '
        '[ "$3" = --format ] && [ "$4" = \'{{json .Mounts}}\' ] || exit 2\n'
        "printf '[]'\n"
    )
    fake_podman.chmod(0o755)
    monkeypatch.setattr(server, "_ssh", mock_ssh)

    async def run(host, command, timeout=300):
        result = subprocess.run(
            command,
            shell=True,
            capture_output=True,
            text=True,
            env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        )
        return SSHResult(
            exit_code=result.returncode, stdout=result.stdout, stderr=result.stderr
        )

    mock_ssh.run = run
    result = await server._inspect_crucible_containers(
        "controller",
        "/opt/crucible",
        [{"id": "container-id", "name": "crucible-mcp-server", "ps_state": "running"}],
    )
    assert result[0]["state"] == "not_mounted"


@pytest.mark.asyncio
async def test_install_path_with_space_is_quoted_into_probe(mock_ssh, monkeypatch):
    """N2: the install path travels as ``$1`` of the probe script, so a
    path containing a space cannot break out of the quoted sh -c body."""
    from agents.provisioning import server

    monkeypatch.setattr(server, "_ssh", mock_ssh)

    commands: list[str] = []

    async def run(host, command, timeout=300):
        commands.append(command)
        if "podman ps" in command:
            return SSHResult(stdout="")
        if "podman inspect" in command:
            # The mount destination matches the spaced install path.
            return SSHResult(
                stdout='[{"Type": "bind", "Destination": "/opt/crucible with space"}]'
            )
        return SSHResult(stdout="ok")

    mock_ssh.run = run  # type: ignore[method-assign]

    containers = [{"name": "crucible-cdm", "ps_state": "running"}]
    await server._inspect_crucible_containers(
        "controller", "/opt/crucible with space", containers
    )

    probes = [command for command in commands if "podman exec" in command]
    assert len(probes) == 1
    probe = probes[0]
    # The path is passed as a positional argument after `--`, never
    # interpolated into the single-quoted script body.
    assert "' _ '/opt/crucible with space'" in probe
    assert 'test -d "$1"' in probe
    assert 'ls -A "$1"' in probe


@pytest.mark.asyncio
async def test_install_restarts_only_stale_containers(mock_ssh, monkeypatch):
    """N4: the post-install restart targets only containers whose probe
    reports a stale bind mount; a healthy container (e.g. an in-flight
    benchmark-run container that does not mount the install tree) is left
    running."""
    from agents.provisioning import server

    monkeypatch.setattr(server, "_ssh", mock_ssh)

    async def fake_install(
        host, harness_name, private_config, provisioning, constraints, branch=""
    ):
        return {
            "host": host,
            "harness": harness_name,
            "status": "success",
            "install_path": "/opt/crucible",
            "message": "installed",
        }

    async def fake_check(host, harness_name, provisioning, install_path=""):
        return {"host": host, "installed": False}

    monkeypatch.setattr(server, "_install_harness_one", fake_install)
    monkeypatch.setattr(server, "_check_existing_install_one", fake_check)

    restarts: list[str] = []

    async def run(host, command, timeout=300):
        if "podman restart" in command:
            restarts.append(command)
            return SSHResult(exit_code=0, stdout="")
        if "podman ps" in command:
            # Three fields: immutable ID, name, state.
            return SSHResult(
                stdout="id-cdm\tcrucible-cdm\trunning\n"
                "id-run\tcrucible-rickshaw-run\trunning\n"
            )
        if "podman inspect" in command:
            if "id-run" in command:
                # Does not bind-mount anything related to the install tree.
                return SSHResult(stdout=CRUCIBLE_MOUNTS_UNRELATED)
            return SSHResult(stdout=CRUCIBLE_MOUNTS_COVERING)
        if "podman exec" in command:
            if command.endswith(" true"):
                return SSHResult(exit_code=0, stdout="")
            return SSHResult(exit_code=1, stdout="", stderr="")
        if "crucible help" in command:
            return SSHResult(stdout="crucible help")
        if "if [ -r" in command:
            return SSHResult(stdout="available=1\nbytes=1234\n")
        if "/root/.crucible/identity" in command:
            return SSHResult(stdout="identity=1")
        return SSHResult(stdout="ok")

    mock_ssh.run = run  # type: ignore[method-assign]

    result = await server._ensure_harness_one(
        "controller",
        "crucible",
        CRUCIBLE_PRIVATE_CONFIG,
        CRUCIBLE_PRIVATE_CONFIG["provisioning"],
        CRUCIBLE_PRIVATE_CONFIG.get("constraints", {}),
    )

    assert result["restarted_containers"] == ["crucible-cdm"]
    # Restart targets the immutable ID, not the recyclable name.
    assert restarts == ["podman restart id-cdm"]


@pytest.mark.asyncio
async def test_container_image_install_skips_container_restart(mock_ssh, monkeypatch):
    """N4: container-image installs never replace a host install tree, so
    no container restart is attempted (the install-path probe does not
    apply to image-based containers at all)."""
    from agents.provisioning import server

    monkeypatch.setattr(server, "_ssh", mock_ssh)

    async def fake_install(
        host, harness_name, private_config, provisioning, constraints, branch=""
    ):
        return {
            "host": host,
            "harness": harness_name,
            "status": "success",
            "install_path": "(container-based, no install path)",
            "message": "installed",
        }

    async def fake_check(host, harness_name, provisioning, install_path=""):
        return {"host": host, "installed": False}

    monkeypatch.setattr(server, "_install_harness_one", fake_install)
    monkeypatch.setattr(server, "_check_existing_install_one", fake_check)

    commands: list[str] = []

    async def run(host, command, timeout=300):
        commands.append(command)
        if "crucible help" in command:
            return SSHResult(stdout="crucible help")
        if "if [ -r" in command:
            return SSHResult(stdout="available=1\nbytes=1234\n")
        if "/root/.crucible/identity" in command:
            return SSHResult(stdout="identity=1")
        return SSHResult(stdout="ok")

    mock_ssh.run = run  # type: ignore[method-assign]

    provisioning = dict(CRUCIBLE_PRIVATE_CONFIG["provisioning"])
    provisioning["install_method"] = "container_image"

    result = await server._ensure_harness_one(
        "controller",
        "crucible",
        {**CRUCIBLE_PRIVATE_CONFIG, "provisioning": provisioning},
        provisioning,
        CRUCIBLE_PRIVATE_CONFIG.get("constraints", {}),
    )

    assert result["status"] == "success"
    assert "restarted_containers" not in result
    assert not any("podman" in call["command"] for call in mock_ssh.calls)


@pytest.mark.asyncio
async def test_ensure_remediates_stale_containers_on_existing_install(
    mock_ssh, monkeypatch
):
    """B1: with on_existing_install=skip, a stale bind mount is a dead end
    unless the mutating ensure path restarts the stale containers and
    re-verifies — the documented remediation for the stale state."""
    from agents.provisioning import server

    monkeypatch.setattr(server, "_ssh", mock_ssh)

    async def fake_check(host, harness_name, provisioning, install_path=""):
        return {"host": host, "installed": True, "version": "1.2.3"}

    monkeypatch.setattr(server, "_check_existing_install_one", fake_check)

    # Stale until the restart, healthy after it.
    restarted = {"done": False}

    async def run(host, command, timeout=300):
        if "podman restart" in command:
            restarted["done"] = True
            return SSHResult(exit_code=0, stdout="")
        if "podman ps" in command:
            return SSHResult(stdout="crucible-cdm\trunning\n")
        if "podman inspect" in command:
            return SSHResult(stdout=CRUCIBLE_MOUNTS_COVERING)
        if command.endswith(" true"):
            return SSHResult(exit_code=0, stdout="")
        if "podman exec" in command:
            return SSHResult(
                exit_code=0 if restarted["done"] else 1, stdout="", stderr=""
            )
        if "crucible help" in command:
            return SSHResult(stdout="crucible help")
        if "if [ -r" in command:
            return SSHResult(stdout="available=1\nbytes=1234\n")
        if "/root/.crucible/identity" in command:
            return SSHResult(stdout="identity=1")
        return SSHResult(stdout="ok")

    mock_ssh.run = run  # type: ignore[method-assign]

    result = await server._ensure_harness_one(
        "controller",
        "crucible",
        CRUCIBLE_PRIVATE_CONFIG,
        CRUCIBLE_PRIVATE_CONFIG["provisioning"],
        CRUCIBLE_PRIVATE_CONFIG.get("constraints", {}),
    )

    assert restarted["done"] is True
    assert result["status"] == "already_installed"
    assert result["restarted_containers"] == ["crucible-cdm"]
    assert result["verified"] is True


@pytest.mark.asyncio
async def test_ensure_reports_restart_failure_on_existing_install(
    mock_ssh, monkeypatch
):
    """A container that cannot be restarted surfaces on the result instead
    of inflating the restarted count."""
    from agents.provisioning import server

    monkeypatch.setattr(server, "_ssh", mock_ssh)

    async def fake_check(host, harness_name, provisioning, install_path=""):
        return {"host": host, "installed": True, "version": "1.2.3"}

    monkeypatch.setattr(server, "_check_existing_install_one", fake_check)

    async def run(host, command, timeout=300):
        if "podman restart" in command:
            return SSHResult(
                exit_code=1, stdout="", stderr="cannot restart a stopped container"
            )
        if "podman ps" in command:
            return SSHResult(stdout="crucible-cdm\trunning\n")
        if "podman inspect" in command:
            return SSHResult(stdout=CRUCIBLE_MOUNTS_COVERING)
        if command.endswith(" true"):
            return SSHResult(exit_code=0, stdout="")
        if "podman exec" in command:
            return SSHResult(exit_code=1, stdout="", stderr="")
        if "crucible help" in command:
            return SSHResult(stdout="crucible help")
        if "if [ -r" in command:
            return SSHResult(stdout="available=1\nbytes=1234\n")
        if "/root/.crucible/identity" in command:
            return SSHResult(stdout="identity=1")
        return SSHResult(stdout="ok")

    mock_ssh.run = run  # type: ignore[method-assign]

    result = await server._ensure_harness_one(
        "controller",
        "crucible",
        CRUCIBLE_PRIVATE_CONFIG,
        CRUCIBLE_PRIVATE_CONFIG["provisioning"],
        CRUCIBLE_PRIVATE_CONFIG.get("constraints", {}),
    )

    # The stale container could not be restarted: verification still
    # fails, and the failure is named rather than counted as restarted.
    assert result["status"] == "installed_verify_failed"
    assert result.get("restarted_containers") is None
    assert result["restart_errors"] == {
        "crucible-cdm": "podman restart failed (exit 1): "
        "cannot restart a stopped container"
    }


@pytest.mark.asyncio
async def test_paused_container_fails_verification_closed(mock_ssh, monkeypatch):
    """A paused container keeps its mount namespace (and any stale bind
    mount) and will resume, so it is not waved through as stopped: exec
    is frozen, the probe is uninspectable, and verification fails
    closed."""
    from agents.provisioning import server

    monkeypatch.setattr(server, "_ssh", mock_ssh)

    async def run(host, command, timeout=300):
        if "podman ps" in command:
            return SSHResult(stdout="crucible-cdm\tpaused\n")
        if "podman inspect" in command:
            return SSHResult(stdout=CRUCIBLE_MOUNTS_COVERING)
        if "podman exec" in command:
            # Exec into a paused container is frozen: both the probe and
            # the sanity check fail.
            return SSHResult(exit_code=126, stdout="", stderr="paused")
        if "crucible help" in command:
            return SSHResult(stdout="crucible help")
        if "if [ -r" in command:
            return SSHResult(stdout="available=1\nbytes=1234\n")
        if "/root/.crucible/identity" in command:
            return SSHResult(stdout="identity=1")
        return SSHResult(stdout="ok")

    mock_ssh.run = run  # type: ignore[method-assign]

    result = await _verify_harness_install_one(
        "controller",
        "crucible",
        CRUCIBLE_PRIVATE_CONFIG["provisioning"],
    )

    assert result["verified"] is False
    assert result["containers"] == [
        {"id": "crucible-cdm", "name": "crucible-cdm", "state": "uninspectable"}
    ]
    assert "could not be inspected" in result["message"]


@pytest.mark.asyncio
async def test_unmounted_container_passes_verification_without_restart(
    mock_ssh, monkeypatch
):
    """A crucible-* container that does not bind-mount the install tree
    (e.g. an in-flight benchmark-run container) is reported as
    ``not_mounted``: it cannot hold a stale mount, so it neither fails
    verification nor gets restarted by the install path."""
    from agents.provisioning import server

    monkeypatch.setattr(server, "_ssh", mock_ssh)

    commands: list[str] = []

    async def run(host, command, timeout=300):
        commands.append(command)
        if "podman ps" in command:
            return SSHResult(stdout="crucible-rickshaw-run\trunning\n")
        if "podman inspect" in command:
            return SSHResult(stdout=CRUCIBLE_MOUNTS_UNRELATED)
        if "crucible help" in command:
            return SSHResult(stdout="crucible help")
        if "if [ -r" in command:
            return SSHResult(stdout="available=1\nbytes=1234\n")
        if "/root/.crucible/identity" in command:
            return SSHResult(stdout="identity=1")
        return SSHResult(stdout="ok")

    mock_ssh.run = run  # type: ignore[method-assign]

    result = await _verify_harness_install_one(
        "controller",
        "crucible",
        CRUCIBLE_PRIVATE_CONFIG["provisioning"],
    )

    assert result["verified"] is True
    assert result["containers"] == [
        {
            "id": "crucible-rickshaw-run",
            "name": "crucible-rickshaw-run",
            "state": "not_mounted",
        }
    ]
    # No exec probe was issued against the unmounted container.
    assert not any("podman exec" in command for command in commands)
