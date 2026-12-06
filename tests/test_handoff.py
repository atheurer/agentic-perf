"""Tests for orchestrator handoff validation."""

from __future__ import annotations

import pytest

from orchestrator.handoff import check_handoff
from tests.fake_rhel import tuning_contract_fields


class TestResourceToProvisioning:
    """Validate awaiting_provision handoff (resource → provisioning)."""

    def test_sufficient_hosts(self):
        ticket = {
            "custom_fields": {
                "required_hosts": [
                    {"roles": ["controller"]},
                    {"roles": ["client"]},
                    {"roles": ["server"]},
                ],
                "assigned_hardware_ips": {
                    "controller": "10.0.0.1",
                    "targets": ["10.0.0.2", "10.0.0.3"],
                },
            }
        }
        ok, reason = check_handoff("awaiting_provision", ticket)
        assert ok

    def test_insufficient_hosts(self):
        ticket = {
            "custom_fields": {
                "required_hosts": [
                    {"roles": ["controller"]},
                    {"roles": ["client"]},
                    {"roles": ["server"]},
                ],
                "assigned_hardware_ips": {
                    "controller": "10.0.0.1",
                    "targets": ["10.0.0.1"],
                },
            }
        }
        ok, reason = check_handoff("awaiting_provision", ticket)
        assert not ok
        assert "Insufficient hosts" in reason

    def test_no_hosts_at_all(self):
        ticket = {
            "custom_fields": {
                "required_hosts": [
                    {"roles": ["controller"]},
                    {"roles": ["client"]},
                    {"roles": ["server"]},
                ],
                "assigned_hardware_ips": {},
            }
        }
        ok, reason = check_handoff("awaiting_provision", ticket)
        assert not ok
        assert "empty" in reason.lower()

    def test_single_host_single_role(self):
        ticket = {
            "custom_fields": {
                "required_hosts": [
                    {"roles": ["controller", "client"]},
                ],
                "assigned_hardware_ips": {
                    "controller": "10.0.0.1",
                    "targets": ["10.0.0.1"],
                },
            }
        }
        ok, reason = check_handoff("awaiting_provision", ticket)
        assert ok

    def test_controller_overlaps_target(self):
        """Controller IP same as only target — only 1 unique host for 2 roles."""
        ticket = {
            "custom_fields": {
                "required_hosts": [
                    {"roles": ["controller"]},
                    {"roles": ["client"]},
                    {"roles": ["server"]},
                ],
                "assigned_hardware_ips": {
                    "controller": "10.0.0.1",
                    "targets": ["10.0.0.1"],
                },
            }
        }
        ok, reason = check_handoff("awaiting_provision", ticket)
        assert not ok

    def test_no_targets_multi_role(self):
        """Controller exists but no separate targets for multi-role benchmark."""
        ticket = {
            "custom_fields": {
                "required_hosts": [
                    {"roles": ["controller"]},
                    {"roles": ["client"]},
                    {"roles": ["server"]},
                ],
                "assigned_hardware_ips": {
                    "controller": "10.0.0.1",
                    "targets": [],
                },
            }
        }
        ok, reason = check_handoff("awaiting_provision", ticket)
        assert not ok

    def test_public_private_ip_same_host(self):
        """Controller public IP and target private IP are the same machine."""
        ticket = {
            "custom_fields": {
                "required_hosts": [
                    {"roles": ["controller"]},
                    {"roles": ["client"]},
                    {"roles": ["server"]},
                ],
                "assigned_hardware_ips": {
                    "controller": "18.191.189.21",
                    "targets": ["172.31.6.108"],
                },
                "resource_provider_metadata": {
                    "ip_mapping": {"18.191.189.21": "172.31.6.108"},
                },
            }
        }
        ok, reason = check_handoff("awaiting_provision", ticket)
        assert not ok
        assert "Insufficient hosts" in reason or "same host" in reason

    def test_public_private_ip_different_hosts(self):
        """Controller and target have different private IPs — actually 2 hosts."""
        ticket = {
            "custom_fields": {
                "required_hosts": [
                    {"roles": ["controller"]},
                    {"roles": ["client"]},
                    {"roles": ["server"]},
                ],
                "assigned_hardware_ips": {
                    "controller": "3.1.1.1",
                    "targets": ["3.2.2.2", "3.3.3.3"],
                },
                "resource_provider_metadata": {
                    "ip_mapping": {
                        "3.1.1.1": "172.31.1.1",
                        "3.2.2.2": "172.31.2.2",
                        "3.3.3.3": "172.31.3.3",
                    },
                },
            }
        }
        ok, reason = check_handoff("awaiting_provision", ticket)
        assert ok

    def test_nested_provider_metadata_ip_mapping(self):
        """IP mapping nested under controller/endpoints sub-dicts."""
        ticket = {
            "custom_fields": {
                "required_hosts": [
                    {"roles": ["controller"]},
                    {"roles": ["client"]},
                    {"roles": ["server"]},
                ],
                "assigned_hardware_ips": {
                    "controller": "52.15.1.1",
                    "targets": ["172.31.6.108"],
                },
                "resource_provider_metadata": {
                    "controller": {
                        "ip_mapping": {"52.15.1.1": "172.31.6.108"},
                    },
                },
            }
        }
        ok, reason = check_handoff("awaiting_provision", ticket)
        assert not ok

    def test_missing_custom_fields(self):
        """Ticket with no custom_fields — should still pass with defaults."""
        ticket = {"custom_fields": {}}
        ok, reason = check_handoff("awaiting_provision", ticket)
        assert not ok
        assert "empty" in reason.lower()


class TestProvisioningToBenchmark:
    """Validate executing_benchmark handoff (provisioning → benchmark)."""

    def test_provisioning_complete(self):
        ticket = {
            "custom_fields": {
                "provisioning_complete": True,
                "hosts_provisioned": ["10.0.0.1"],
                "assigned_hardware_ips": {
                    "controller": "10.0.0.1",
                    "targets": [],
                },
                "harness_name": "crucible",
                "provisioning_verification": {
                    "status": "verified",
                    "details": "Harness verification passed.",
                },
            }
        }
        ok, reason = check_handoff("executing_benchmark", ticket)
        assert ok

    def test_provisioning_without_verification_is_rejected(self):
        ticket = {
            "custom_fields": {
                "provisioning_complete": True,
                "hosts_provisioned": ["10.0.0.1"],
                "assigned_hardware_ips": {
                    "controller": "10.0.0.1",
                    "targets": [],
                },
            }
        }
        ok, reason = check_handoff("executing_benchmark", ticket)
        assert not ok
        assert "verification" in reason.lower()

    def test_provisioning_with_blank_host_is_rejected(self):
        ticket = {
            "custom_fields": {
                "provisioning_complete": True,
                "hosts_provisioned": [""],
                "assigned_hardware_ips": {
                    "controller": "10.0.0.1",
                    "targets": [],
                },
                "provisioning_verification": {
                    "status": "verified",
                    "details": "Harness verification passed.",
                },
            }
        }
        ok, _reason = check_handoff("executing_benchmark", ticket)
        assert not ok

    def test_provisioning_host_must_be_assigned(self):
        ticket = {
            "custom_fields": {
                "provisioning_complete": True,
                "hosts_provisioned": ["192.0.2.25"],
                "assigned_hardware_ips": {
                    "controller": "10.0.0.1",
                    "targets": [],
                },
                "provisioning_verification": {
                    "status": "verified",
                    "details": "Harness verification passed.",
                },
            }
        }
        ok, reason = check_handoff("executing_benchmark", ticket)
        assert not ok
        assert "do not match assigned_hardware_ips" in reason

    def test_provisioning_not_complete(self):
        ticket = {
            "custom_fields": {
                "provisioning_complete": False,
                "hosts_provisioned": [],
                "harness_name": "crucible",
            }
        }
        ok, reason = check_handoff("executing_benchmark", ticket)
        assert not ok
        assert "not marked complete" in reason.lower()

    def test_provisioning_field_missing(self):
        ticket = {"custom_fields": {}}
        ok, reason = check_handoff("executing_benchmark", ticket)
        assert not ok


class TestBenchmarkToReview:
    """Validate awaiting_review handoff (benchmark → review)."""

    def test_benchmark_completed_with_run_id(self):
        ticket = {
            "custom_fields": {
                "run_id": "abc-123",
                "benchmark_status": "completed",
            }
        }
        ok, reason = check_handoff("awaiting_review", ticket)
        assert ok

    def test_no_run_id_not_completed(self):
        ticket = {
            "custom_fields": {
                "benchmark_status": "failed",
            }
        }
        ok, reason = check_handoff("awaiting_review", ticket)
        assert not ok

    def test_run_id_present_even_if_status_missing(self):
        ticket = {
            "custom_fields": {
                "run_id": "abc-123",
            }
        }
        ok, reason = check_handoff("awaiting_review", ticket)
        assert ok


class TestPreparingPlatform:
    """Validate preparing_platform handoff (resource → platform setup)."""

    def test_user_provided_no_metadata(self):
        """user_provided resources have no external metadata — must pass."""
        ticket = {
            "custom_fields": {
                "resource_provider": "user_provided",
                "resource_provider_metadata": {},
            }
        }
        ok, reason = check_handoff("preparing_platform", ticket)
        assert ok, reason

    def test_cloud_provider_with_metadata(self):
        """Cloud providers must supply non-empty metadata."""
        ticket = {
            "custom_fields": {
                "resource_provider": "aws",
                "resource_provider_metadata": {"instance_ids": ["i-abc123"]},
            }
        }
        ok, reason = check_handoff("preparing_platform", ticket)
        assert ok, reason

    def test_cloud_provider_missing_metadata(self):
        """Cloud provider with empty metadata must be rejected."""
        ticket = {
            "custom_fields": {
                "resource_provider": "aws",
                "resource_provider_metadata": {},
            }
        }
        ok, reason = check_handoff("preparing_platform", ticket)
        assert not ok
        assert "metadata" in reason.lower()

    def test_no_resource_provider(self):
        """Missing resource_provider must be rejected."""
        ticket = {"custom_fields": {}}
        ok, reason = check_handoff("preparing_platform", ticket)
        assert not ok
        assert "provider" in reason.lower()


class TestNoCheckStatuses:
    """Statuses without handoff checks should always pass."""

    def test_triage_pending(self):
        ok, _ = check_handoff("triage_pending", {})
        assert ok

    def test_awaiting_hardware(self):
        ok, _ = check_handoff("awaiting_hardware", {})
        assert ok

    def test_awaiting_teardown(self):
        ok, _ = check_handoff("awaiting_teardown", {})
        assert ok


class TestEnrichedRequiredHosts:
    """required_hosts with hardware specs must still pass validation."""

    def test_enriched_hosts_pass_handoff(self):
        ticket = {
            "custom_fields": {
                "required_hosts": [
                    {"roles": ["controller"], "min_memory_gb": 16},
                    {"roles": ["client"], "nic_speed": 25, "os": "RHEL9"},
                    {"roles": ["server"], "nic_speed": 25, "os": "RHEL9"},
                ],
                "assigned_hardware_ips": {
                    "controller": "10.0.0.1",
                    "targets": ["10.0.0.2", "10.0.0.3"],
                },
            }
        }
        ok, reason = check_handoff("awaiting_provision", ticket)
        assert ok, reason

    def test_direct_execution_uses_single_target_without_controller(self):
        ticket = {
            "custom_fields": {
                "execution_model": "direct",
                "required_hosts": [{"roles": ["client"], "host": "sut.example.com"}],
                "assigned_hardware_ips": {
                    "controller": "",
                    "targets": ["sut.example.com"],
                },
            }
        }
        ok, reason = check_handoff("awaiting_provision", ticket)
        assert ok, reason

    def test_kubernetes_workload_pods_do_not_need_separate_host_allocations(self):
        ticket = {
            "custom_fields": {
                "directives": {"endpoint_type": "kube"},
                "required_hosts": [
                    {"roles": ["client"], "host": "bastion.example.com"}
                ],
                "assigned_hardware_ips": {
                    "controller": "bastion.example.com",
                    "targets": [],
                },
            }
        }
        ok, reason = check_handoff("awaiting_provision", ticket)
        assert ok, reason


class TestHostIdentityEnforcement:
    """When required_hosts carry 'host', identities must match allocation."""

    def test_exact_identity_passes(self):
        ticket = {
            "custom_fields": {
                "required_hosts": [
                    {"roles": ["controller"], "host": "ctrl-01.lab.example.com"},
                    {"roles": ["server"], "host": "node-42.lab.example.com"},
                ],
                "assigned_hardware_ips": {
                    "controller": "ctrl-01.lab.example.com",
                    "targets": ["node-42.lab.example.com"],
                },
            }
        }
        ok, reason = check_handoff("awaiting_provision", ticket)
        assert ok, reason

    def test_missing_identity_fails(self):
        ticket = {
            "custom_fields": {
                "required_hosts": [
                    {"roles": ["controller"], "host": "ctrl-01.lab.example.com"},
                    {"roles": ["server"], "host": "node-42.lab.example.com"},
                ],
                "assigned_hardware_ips": {
                    "controller": "ctrl-01.lab.example.com",
                    "targets": ["10.0.0.5"],
                },
            }
        }
        ok, reason = check_handoff("awaiting_provision", ticket)
        assert not ok
        assert "node-42.lab.example.com" in reason

    def test_case_mangled_identity_passes(self):
        """DNS identities are case-insensitive at every handoff."""
        ticket = {
            "custom_fields": {
                "required_hosts": [
                    {"roles": ["controller"], "host": "Ctrl-01.Lab.Example.COM"},
                    {"roles": ["server"], "host": "node-42.lab.example.com"},
                ],
                "assigned_hardware_ips": {
                    "controller": "ctrl-01.lab.example.com",
                    "targets": ["node-42.lab.example.com"],
                },
            }
        }
        ok, reason = check_handoff("awaiting_provision", ticket)
        assert ok, reason

    def test_trailing_dot_identity_passes(self):
        ticket = {
            "custom_fields": {
                "required_hosts": [
                    {"roles": ["controller"], "host": "ctrl-01.lab.example.com."},
                ],
                "assigned_hardware_ips": {
                    "controller": "ctrl-01.lab.example.com",
                    "targets": [],
                },
            }
        }
        ok, reason = check_handoff("awaiting_provision", ticket)
        assert ok, reason

    def test_truncated_identity_fails(self):
        ticket = {
            "custom_fields": {
                "required_hosts": [
                    {"roles": ["controller"], "host": "ctrl-01.lab.example.com"},
                ],
                "assigned_hardware_ips": {
                    "controller": "ctrl-01.lab",
                    "targets": [],
                },
            }
        }
        ok, reason = check_handoff("awaiting_provision", ticket)
        assert not ok
        assert "ctrl-01.lab.example.com" in reason

    @pytest.mark.parametrize(
        "status",
        [
            "preparing_platform",
            "executing_benchmark",
            "awaiting_review",
            "evaluating_convergence",
        ],
    )
    def test_bad_identity_blocks_downstream_handoffs(self, status):
        ticket = {
            "custom_fields": {
                "resource_provider": "user_provided",
                "required_hosts": [
                    {"roles": ["server"], "host": "bad.example.com"},
                ],
                "assigned_hardware_ips": {
                    "controller": "good.example.com",
                    "targets": [],
                },
            }
        }
        ok, reason = check_handoff(status, ticket)
        assert not ok
        assert "triage stage" in reason

    def test_managed_provider_unaffected(self):
        """No host fields → identity check is skipped entirely."""
        ticket = {
            "custom_fields": {
                "required_hosts": [
                    {"roles": ["controller"], "min_memory_gb": 16},
                    {"roles": ["server"]},
                ],
                "assigned_hardware_ips": {
                    "controller": "10.0.0.1",
                    "targets": ["10.0.0.2"],
                },
            }
        }
        ok, reason = check_handoff("awaiting_provision", ticket)
        assert ok, reason

    def test_mixed_named_and_allocated(self):
        """Some entries have host, others don't — only named ones enforced."""
        ticket = {
            "custom_fields": {
                "required_hosts": [
                    {"roles": ["controller"], "host": "ctrl-01.lab.example.com"},
                    {"roles": ["client"]},
                    {"roles": ["server"], "host": "node-42.lab.example.com"},
                ],
                "assigned_hardware_ips": {
                    "controller": "ctrl-01.lab.example.com",
                    "targets": ["10.0.0.5", "node-42.lab.example.com"],
                },
            }
        }
        ok, reason = check_handoff("awaiting_provision", ticket)
        assert ok, reason

    def test_identity_in_controller_passes(self):
        """A named host assigned as controller is found."""
        ticket = {
            "custom_fields": {
                "required_hosts": [
                    {"roles": ["controller"], "host": "ctrl-01.lab.example.com"},
                ],
                "assigned_hardware_ips": {
                    "controller": "ctrl-01.lab.example.com",
                    "targets": [],
                },
            }
        }
        ok, reason = check_handoff("awaiting_provision", ticket)
        assert ok, reason


class TestKernelTransitionHandoff:
    """Benchmark handoff must verify kernel transition state."""

    @pytest.mark.parametrize("missing_host", [None, "10.0.0.2"])
    def test_verified_transition_requires_every_host(self, missing_host):
        ticket = {
            "custom_fields": {
                "provisioning_complete": True,
                # Upstream #1169 requires actionable, allocated hosts and a
                # verification record before any benchmark handoff.
                "hosts_provisioned": ["10.0.0.1", "10.0.0.2"],
                "assigned_hardware_ips": {
                    "controller": "10.0.0.100",
                    "targets": ["10.0.0.1", "10.0.0.2"],
                },
                "provisioning_verification": {
                    "status": "verified",
                    "details": "harness verified on all hosts",
                },
                "execution_plan": {
                    "current_step": 3,
                    "steps": [
                        {
                            "id": 2,
                            "agent_type": "provision",
                            "params": {
                                "kernel": {
                                    "release": "5.14.0-503.14.1.el9_5.x86_64",
                                },
                            },
                        },
                        {"id": 3, "agent_type": "benchmark", "params": {}},
                    ],
                },
                "kernel_transitions": {
                    "2": {
                        "state": "verified",
                        "kernel": "5.14.0-503.14.1.el9_5.x86_64",
                        "kernel_spec": {
                            "release": "5.14.0-503.14.1.el9_5.x86_64",
                            "package": "kernel",
                        },
                        "requested_hosts": ["10.0.0.1", "10.0.0.2"],
                        "reboot_policy": "always",
                        "addresses": {host: host for host in ["10.0.0.1", "10.0.0.2"]},
                        "hosts": {
                            host: {
                                "state": "verified",
                                "post_boot_id": "boot",
                                "pre_boot_id": "previous-boot",
                                "reboot_issued": True,
                                "reboot_pending": False,
                                "observed_kernel": "5.14.0-503.14.1.el9_5.x86_64",
                            }
                            for host in ["10.0.0.1", "10.0.0.2"]
                        },
                    },
                },
            }
        }
        if missing_host:
            ticket["custom_fields"]["kernel_transitions"]["2"]["hosts"].pop(
                missing_host
            )
        ok, reason = check_handoff("executing_benchmark", ticket)
        assert ok is (missing_host is None), reason

    def test_partial_failure_blocks(self):
        ticket = {
            "custom_fields": {
                "provisioning_complete": True,
                # Upstream #1169 requires actionable, allocated hosts and a
                # verification record before any benchmark handoff.
                "hosts_provisioned": ["10.0.0.1", "10.0.0.2"],
                "assigned_hardware_ips": {
                    "controller": "10.0.0.100",
                    "targets": ["10.0.0.1", "10.0.0.2"],
                },
                "provisioning_verification": {
                    "status": "verified",
                    "details": "harness verified on all hosts",
                },
                "execution_plan": {
                    "current_step": 3,
                    "steps": [
                        {
                            "id": 2,
                            "agent_type": "provision",
                            "params": {
                                "kernel": {
                                    "release": "5.14.0-503.14.1.el9_5.x86_64",
                                },
                            },
                        },
                        {"id": 3, "agent_type": "benchmark", "params": {}},
                    ],
                },
                "kernel_transitions": {
                    "2": {"state": "partial_failure"},
                },
            }
        }
        ok, reason = check_handoff("executing_benchmark", ticket)
        assert not ok
        assert "partial_failure" in reason

    def test_no_kernel_step_unaffected(self):
        ticket = {
            "custom_fields": {
                "provisioning_complete": True,
                # Upstream #1169 requires actionable, allocated hosts and a
                # verification record before any benchmark handoff.
                "hosts_provisioned": ["10.0.0.1", "10.0.0.2"],
                "assigned_hardware_ips": {
                    "controller": "10.0.0.100",
                    "targets": ["10.0.0.1", "10.0.0.2"],
                },
                "provisioning_verification": {
                    "status": "verified",
                    "details": "harness verified on all hosts",
                },
                "execution_plan": {
                    "current_step": 2,
                    "steps": [
                        {
                            "id": 1,
                            "agent_type": "provision",
                            "params": {"label": "harness"},
                        },
                        {"id": 2, "agent_type": "benchmark", "params": {}},
                    ],
                },
            }
        }
        ok, reason = check_handoff("executing_benchmark", ticket)
        assert ok, reason


class TestNamedHostIdentity:
    """Host-identity handoff failures must blame triage, not the resource agent."""

    def test_mismatched_named_host_names_triage_and_closest_assigned(self):
        """PERF-51EC4BDA: one dropped DNS label on a sibling FQDN."""
        full_client = "u37-h12-000-r7725.rdu3.labs.example.com"
        full_server = "u37-h14-000-r7725.rdu3.labs.example.com"
        dropped = "u37-h14-000-r7725.labs.example.com"
        ticket = {
            "custom_fields": {
                "assigned_hardware_ips": {
                    "controller": "10.0.0.1",
                    "targets": [full_client, full_server],
                },
                "required_hosts": [
                    {"roles": ["client"], "host": full_client},
                    {"roles": ["server"], "host": dropped},
                ],
            }
        }
        ok, reason = check_handoff("awaiting_provision", ticket)
        assert not ok
        # The message must identify triage as the source of the identity...
        assert "Triage" in reason
        # ...name the offending value...
        assert dropped in reason
        # ...and suggest the closest assigned host for the one-label slip.
        assert full_server in reason
        assert "closest assigned host" in reason

    def test_matching_named_hosts_pass(self):
        ticket = {
            "custom_fields": {
                "assigned_hardware_ips": {
                    "controller": "10.0.0.1",
                    "targets": ["h1.example.com", "h2.example.com"],
                },
                "required_hosts": [
                    {"roles": ["client"], "host": "h1.example.com"},
                ],
            }
        }
        ok, _ = check_handoff("awaiting_provision", ticket)
        assert ok


class TestTuningGateHandoff:
    """The benchmark handoff must refuse unverified post-reboot tuning."""

    @staticmethod
    def _ticket(*, verification: dict | None, declared: bool = True) -> dict:
        hosts = ["10.0.0.1", "10.0.0.2"]
        cf = {
            "provisioning_complete": True,
            "hosts_provisioned": hosts,
            "assigned_hardware_ips": {"controller": "10.0.0.100", "targets": hosts},
            "provisioning_verification": {
                "status": "verified",
                "details": "harness verified on all hosts",
            },
            "execution_plan": {
                "current_step": 3,
                "steps": [
                    {
                        "id": 2,
                        "agent_type": "provision",
                        "params": {"kernel": {"release": "5.14.0-1.el9.x86_64"}},
                    },
                    {"id": 3, "agent_type": "benchmark", "params": {}},
                ],
            },
            "kernel_transitions": {
                "2": {
                    "state": "verified",
                    "kernel": "5.14.0-1.el9.x86_64",
                    "kernel_spec": {
                        "release": "5.14.0-1.el9.x86_64",
                        "package": "kernel",
                    },
                    "requested_hosts": hosts,
                    "reboot_policy": "always",
                    "addresses": {host: host for host in hosts},
                    "hosts": {
                        host: {
                            "state": "verified",
                            "post_boot_id": "22222222-2222-2222-2222-222222222222",
                            "pre_boot_id": "previous-boot",
                            "reboot_issued": True,
                            "reboot_pending": False,
                            "observed_kernel": "5.14.0-1.el9.x86_64",
                        }
                        for host in hosts
                    },
                    "reboot_intents": [
                        {
                            "id": f"{host}:2026-01-01T00:00:00Z",
                            "host": host,
                            "at": "2026-01-01T00:00:00Z",
                            "reason": "kernel transition",
                            "preserve_tuning": False,
                        }
                        for host in hosts
                    ],
                    "tuning_verifications": [verification] if verification else [],
                }
            },
        }
        if declared:
            cf.update(tuning_contract_fields(hosts))
            cf["configuration_applied"] = {"qdisc": "pfifo_fast"}
        return {"custom_fields": cf}

    def test_missing_post_reboot_verification_blocks_handoff(self):
        ok, reason = check_handoff(
            "executing_benchmark", self._ticket(verification=None)
        )
        assert not ok
        assert "tuning" in reason
        assert "10.0.0.1" in reason

    def test_verified_tuning_allows_handoff(self):
        ok, reason = check_handoff(
            "executing_benchmark",
            self._ticket(
                verification={
                    "host": "10.0.0.1",
                    "at": "2026-01-01T00:10:00Z",
                    "interface": "eth0",
                    "verified_elements": ["qdisc"],
                    "element_values": {"qdisc": "pfifo_fast"},
                    "ok": True,
                    "failed": [],
                    "boot_id": "22222222-2222-2222-2222-222222222222",
                    "contract_hash": "abc123",
                }
            ),
        )
        # Host 2 has no verification, so the gate still blocks.
        assert not ok
        assert "10.0.0.2" in reason
