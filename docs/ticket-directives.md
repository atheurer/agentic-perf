# Ticket Directives Reference

Directives are operational instructions in a ticket's
`custom_fields.directives` that control how the system runs
the investigation. They tell agents what infrastructure to
use, what image to flash, and how to execute the benchmark.

Directives you provide are stored under `custom_fields.directives` and take
precedence over triage's inferred values. Omitted directives use defaults or
are inferred from the description. An explicit JSON `null` means "no
directives" everywhere: create and update accept it, triage treats it as
absent, and reads never interpret it as a restriction. Persisted directives
are either absent or a JSON object; any other non-null value (a list, string,
or number) is rejected with a 4xx instead of being stored. The CLI has no
`--directive` option; use the API example below (or describe the requirement
in the ticket text).

### Field placement and precedence

| Location | Purpose | Type/ownership |
|---|---|---|
| `custom_fields.directives` | User-controlled harness, image, hardware, and HITL settings | Object; user input wins over triage inference |
| `custom_fields.resource_provider` | Pipeline resource-provider selection | String; `jumpstarter`, `quads`, `aws`, or `user_provided` |
| `custom_fields.fleet_investigation` | Pipeline fleet state and enablement | Object; `enabled` is boolean, progress is agent-owned |
| `custom_fields.image_build` | Pipeline custom-image build request and result | Object; user values merge with triage values |
| `custom_fields.system_config` | Post-flash configuration operations | Array; deterministic provisioning input |
| `custom_fields.anomaly_context` | Observed/baseline investigation data | Object; caller-provided |
| `custom_fields.scoped_context` | Supplemental per-agent context | Object; keys are `shared`, `resource`, `provision`, `benchmark`, `review` |

Pipeline fields must not be put inside `directives`. Triage writes derived
`parsed_specs`, `hypothesis`, `benchmark_suite`, `required_hosts`,
`directives`, and (when present) `scoped_context`. User directives override
same-named inferred directives; `image_version` and `serial_capture` may
also be promoted from top-level custom fields for compatibility.

### Package and harness installation

Set `custom_fields.directives.package_mutation` to a role map, for example
`{"controller": "allow", "target": "read_only"}`. Omitted roles use those
defaults for prerequisite, package, service and harness installation. The
target role covers all allocated SUTs, including clients and servers.
A host allocated only as the controller keeps controller permissions when its
binding omits roles or lists both controller and client. A host in both allocation
slots, or in neither slot, requires operator guidance.

To authorize target installation, supply `{"target": "allow"}` at ticket creation.
Triage can infer restrictions from prose, and generic ticket-field updates can
narrow permissions. To relax a restriction, including one inferred in error or
caused by a malformed policy, create a new ticket with the intended permissions.
Once narrowed, the documented default cannot be restored in-place. An operator
can also supply a missing prerequisite independently.

Plan steps and tool arguments cannot grant target installation. Unknown roles
and malformed policies require operator guidance even when all prerequisites
are present. An explicit `{"target": "read_only"}` also blocks kernel changes
that would otherwise require their own plan and approval. Before applying
`system_config`, provisioning refreshes the ticket to check the current
configuration, allocation and permissions. If that refresh fails, provisioning
requests operator guidance.

### Structured host identities

Triage extracts exact host strings from human-authored ticket text
(description, summary, and human comments) before the model call and exposes
them to the model as an enumerated `H1`..`Hn` candidate table. Custom fields
are never candidate evidence, including pipeline snapshots such as
`previous_messages`. Each `required_hosts` entry for a user-provided machine
should carry `host_ref` (the `H<n>` handle), not a copied hostname. Code
resolves the reference to the canonical FQDN/IP, writes that string to `host`
for backward compatibility, and records provenance in `host_provenance` on the
entry plus a ticket-level `host_bindings` map. `H<n>` handles in `parsed_specs`
and `scoped_context` prose are rendered to the canonical string before
downstream agents read them.

A free-text `host` is accepted only when it exactly matches a candidate after
case and optional trailing-root-dot normalization, or when no candidates were
extracted at all. Near-miss free text and unknown or ambiguous `host_ref`
values are validation errors, not fuzzy matches. Validation covers both the
top-level `required_hosts` list and every `execution_plan[*].params.required_hosts`
list. Triage automatically retries once with a per-host expected/received/closest
diff; only a second failure pauses the ticket for customer guidance.

Handoff validation compares the resolved binding identity from `host_bindings`
against `assigned_hardware_ips`; the `host` field is a rendering copy for
downstream agents and humans. Entries without either `host_ref` or `host` are
provider-allocated and unconstrained.

The shared agent context exposes ticket-scoped handles without exposing their
host values. Benchmark, review, infrastructure, provisioning, and resource
tools resolve `host_ref:H<n>` at their trusted tool boundary against the current
ticket registry. Historical Crucible details are available through the shared
`get_run_summary` tool's optional `requested_details=["runfile"]` selector;
`update_registry_from_run_id` separately registers endpoint identities and
roles extracted by application code. A runfile's configured identities describe
historical intent and do not establish present-day reachability.

Provisioning records the latest validated submission in the service-owned
ticket field `provisioning_host_snapshot`. The tool-call ID and current plan
step (null outside a plan) identify the ordered pairs of submitted host and
resolved allocation identity. Completion reads this record even after restart,
resolves every handle and direct hostname or IP again, and checks each identity
against the current allocation. A rejected submission clears the record.

A missing or mismatched snapshot, revoked allocation, or changed binding
pauses completion for customer guidance. The summary keeps the recorded hosts
and SSH endpoints. The ticket comment and transition name the affected hosts
and explain what to re-verify before resubmission.

Operators can correct a single-user registry with the deployment credential
using [`agentic-perf correct-hosts`](cli-reference.md#correct-hosts).
The host-bindings endpoint records `authorized_operator_correction`, the
authenticated actor (`deployment`), and a UTC timestamp on new or changed
entries. Entries copied unchanged retain their provenance. The
`host_bindings_updated` audit record identifies the actor, source, and
reference sets before and after replacement. In multi-user deployments,
corrections require a user token with ticket write access and the source
`authorized_user_correction`. Agent tools expose only the application-defined
registration workflows and cannot select either correction source.

Before a validated Crucible start, and for every non-Crucible harness launch,
state store atomically fences the exact registry fingerprint together with a
fingerprint of the ticket's SSH key policy. Authorized corrections wait until
the start request resolves. While any launch owns the fence, a PATCH that
narrows `ssh_key_management` — including clearing `directives` to drop the
restriction — is refused with `409 Conflict`/`ValueError`, so the policy cannot
change under a running launch. Per-side-effect rechecks are additional defense
in depth, not the primary guarantee. If the benchmark process exits while the
outcome is ambiguous, the fence remains and corrections stay blocked. A trusted
service reconciles the
external operation, then calls
`POST /api/v1/tickets/{ticket_id}/host-bindings/launch-fence/{launch_id}/reconcile-release`
with `resolution` set to `launch_confirmed` or `launch_not_started` and a
reconciliation record reference. The state store records that resolution in
its audit trail before allowing corrections again.

### Reconciling a retained launch fence

Use the service API for this procedure. There is no CLI release command.

1. Authenticate to the state store with the service bearer token and GET
   `/api/v1/tickets/{ticket_id}`. Read
   `custom_fields.host_bindings_launch_fence.launch_id`. An active-fence
   conflict also returns that ID in `detail.active_launch_id`.
2. Check the controller or workflow engine using the idempotency key, job ID,
   workflow ID, or remote PID and run directory in the operation evidence.
   For SSH, match the PID start time and capture directory contents (including
   the exit-status file) to the launch time and command digest in the trace.
   A live PID alone can belong to a different process. Record the verified outcome. Keep the fence held while the outcome is unknown.
3. POST to the reconcile-release URL above with the service bearer token and
   the separate `X-Fence-Reconciler-Token` capability. Before starting the state store, configure its value
   through `AGENTIC_PERF_FENCE_RECONCILER_TOKEN` on the state-store process
   and supply it only to trusted reconcilers. Supply a JSON `resolution` and
   `resolution_reference` pointing to the verification record. Choose
   `launch_not_started` only after verifying no launch occurred.
4. Fetch the ticket again to confirm removal. Ordinary DELETE uses the
   original attempt's `X-Launch-Claim-Token`. Fences from before claim
   digests were introduced require reconciliation.

## Submitting Directives

### Via API

```json
{
  "summary": "Boot time baseline on R-Car S4",
  "description": "Measure boot time with AutoSD-10.",
  "custom_fields": {
    "directives": {
      "harness": "boot-time",
      "image_version": "AutoSD-10",
      "board_selector": "board-type=renesas-rcar-s4"
    }
  }
}
```

There is no supported CLI syntax for structured directives. Submit this JSON
to `POST /api/v1/tickets` (see the [E2E guide](e2e-testing.md) for the API
workflow), or use `python3 cli.py submit` with the directive values in the
natural-language description.

## Available Directives

### Platform OS Reinstall

`platform_reinstall` requests an explicit post-allocation reinstall using a
platform provider, independently of the initial reservation OS. For example:

```json
{
  "platform_reinstall": {
    "provider": "foreman",
    "os": "RHEL 10.0",
    "reserve_without_os": true
  }
}
```

Set `reserve_without_os` only when the initial QUADS reservation must omit an
OS choice. It does not disable QUADS' normal wipe behavior. Optional `roles`
limits the reinstall to the named host roles; omit it when the request applies
to all allocated hosts. Actual installability is checked against the selected
Foreman deployment and target host.

For a no-prep initial QUADS reservation, combine `reserve_without_os` with an
explicit `quads_selection.wipe` value of `false`:

```json
{
  "custom_fields": {
    "directives": {
      "platform_reinstall": {
        "provider": "foreman",
        "os": "RHEL 10.0",
        "reserve_without_os": true
      }
    },
    "quads_selection": {"wipe": false}
  }
}
```

This asks QUADS to move the selected hosts into the assignment cloud without
reprovisioning them or powering them on for an install. QUADS still performs its
normal switch-cloud move and IPMI credential bookkeeping. Do not infer
provisioning intent from the returned `ostype` or `boot_order`: when those
fields are omitted, QUADS normalizes them to its configured Foreman defaults
even though `wipe:false` makes them inert. Verify the returned `wipe` value.
Also treat `last_build` as move bookkeeping rather than proof of an OS rebuild;
QUADS can update it during a no-wipe cloud move.

### Formal QUADS Assignment Identity

When the user supplies existing hosts from a council-allocated QUADS
assignment, record the assignment identity as a `quads` directive:

```json
{
  "quads": {"cloud": "cloud14", "ticket": "5113"}
}
```

Both values must be copied verbatim from the allocation. The directive is
honored only for `resource_provider: quads` and `resource_provider:
user_provided` tickets, only for hosts named in `required_hosts`, and only as
part of a `platform_reinstall` request. It is read solely from QUADS-specific
dictionaries; unrelated top-level `ticket` or `cloud` fields are ignored. The
directive overrides stale reservation metadata so the derived Foreman account
and ownership checks use the formal assignment's cloud and ticket. Before any
destructive step, QUADS must report a matching active, validated assignment for
that cloud and ticket, and every target host must still report that cloud.
Managed QUADS tickets retain their assignment ID, so a directive cannot bypass
the active-assignment check.

### Benchmark

| Directive | Description | Examples |
|---|---|---|
| `harness` | Benchmark harness to use | `boot-time`, `arcaflow-plugins`, `crucible` |
| `endpoint_type` | Endpoint type for the harness | `remotehosts`, `kube` |

### Image Selection (Jumpstarter)

| Directive | Description | Examples |
|---|---|---|
| `image_version` | OS image stream | `AutoSD-10`, `RHIVOS-2` |
| `image_name` | Build variant | `ps`, `qa`, `fusa-minimal` |
| `image_type` | Image format | `regular`, `ostree` |
| `release` | Build release | `nightly`, `monthly` (resolves to latest) |
| `image_server` | Override image server URL | `https://autosd.sig.centos.org/` |

**Common image combinations:**

| Description | image_name | image_type |
|---|---|---|
| Bootc / OCI container image | `ps` | `ostree` |
| Package-based / traditional RPM | `qa` | `regular` |
| Functional safety minimal | `fusa-minimal` | `ostree` |

If you describe the image mode in your ticket summary or
description (e.g., "bootc image", "ostree", "package-based"),
the triage agent reads the image selection skill
(`skills/jumpstarter/image-selection.md`) and infers the
correct directive values automatically.

### Hardware Selection (Jumpstarter)

| Directive | Description | Examples |
|---|---|---|
| `board_selector` | Jumpstarter label selector for board pool | `board-type=renesas-rcar-s4` |

**Board selector values:**

| Board | Selector |
|---|---|
| Renesas R-Car S4 | `board-type=renesas-rcar-s4` |
| NXP S32G VNP RDB3 | `board-type=nxp-s32g-vnp-rdb3` |
| Qualcomm SA8775P (Ride4) | `board-type=qc8775` |
| Qualcomm SA8650P | `board-type=qc8650` |

To target a specific board instance:

```json
{
  "custom_fields": {
    "directives": {
      "board_selector": "device=nxp-s32g-vnp-rdb3-01"
    }
  }
}
```

### Resource Provider

| Directive | Description | Examples |
|---|---|---|
| `resource_provider` | Which provider to use; prefer top-level `custom_fields.resource_provider` | `jumpstarter`, `quads`, `aws`, `user_provided` |

### Harness Behavior

| Directive | Description | Examples |
|---|---|---|
| `on_existing_install` | How to handle existing harness | `reinstall`, `update`, `skip`, `ask_user` (default is provider/agent choice) |
| `user_pre_run_approval` | Require approval before benchmark | `true`, `false` |
| `ssh_key_management` | User and harness SSH credential changes during benchmark launches | `no_changes`, `allow` (default) |
| `ssh_host_key_policy` | Non-Crucible handling of changed controller-to-endpoint host keys | `ask` (default), `replace` |
| `host_cleanup` | Host cleanup policy | `required` (default), `skip` |
| `firewall_policy` | Firewall handling | `flush` |
| `skip_teardown` | Keep hosts after run | `true` |

Triage extracts `ssh_key_management: no_changes` from prohibitions on generating,
replacing, copying, or authorizing SSH keys. Unknown values enforce the restriction.
Plan steps and ticket updates must retain this restriction. Relaxing it requires
a new ticket with the intended policy. While a launch owns the launch fence the
state store refuses a narrowing PATCH, so the policy cannot change under a
running launch. As defense in depth, launch and key-copy paths also re-read the
ticket immediately before each final key or privileged side effect; a
`no_changes` update observed after an earlier preflight still stops execution.
With this directive, execution requires the selected harness to prove there is
no runfile-derived shell interpolation: no ticket- or runfile-controlled text is
placed into a controller shell command. For Crucible, the live `crucible_info`
response must advertise `"ssh_key_management_modes": ["no_changes"]`; that opts
the controller into enforcing `ssh_key_management: "no_changes"` on `start_run`
before making any key changes, including on failure. Stock controllers that
generate run keys cannot pass this check. An endpoint SSH profile does not
establish this capability.

Only a harness whose remote launch command is fixed — no runfile-derived text
reaches the controller shell — is permitted under `no_changes`. Today that is
`boot-time` alone: its only directly-issued SSH probe is a fixed `echo ALIVE`,
and its helper scripts receive an argv list, so a hostile runfile cannot inject
text into that command. The guarantee is exactly that: no runfile-derived shell
interpolation. Boot-time helper scripts are trusted external repository content
and are not key-mutation-audited by this repository; this allowlist does not
claim they are proven key-free.
Every other harness interpolates runfile-controlled values into a
remote shell command: `benchmark-runner` (container image, kubeconfig and
artifacts paths), `clusterbuster` (kubeconfig), `forge` (presets and
`cli_args`), `k8s-netperf` and `kube-burner` (config/templates), `vstorm`
(`cli_args`), and `zathras` (`host_config_name`). A no_changes ticket therefore
rejects all of them with `ssh_key_management_restricted`, because a crafted
value could smuggle `;`, `$(...)`, or backticks into the SSH command. The same
applies to harnesses that create keys directly: `ioscale` runs `ssh-keygen`
for a VM key, Arcaflow owns its key handling, and `setup_passwordless_ssh`
copies authorizations. If the controller's capability probe cannot be reached,
the launch fails closed with `ssh_key_capability_unverified`; retry after the
controller service recovers rather than relaxing the directive. The directive
is launch-scoped: it governs key changes made by agents and harnesses during
benchmark launch. Provisioning-time key setup (for example provisioning's
`ssh-keygen` and the QUADS provider's access setup) is outside its scope.

For a Crucible launch the ticket comment and execution result report observed
run key files and the run-specific controller authorization entry. Cleanup is
confirmed when an observed entry disappears. If the comment fails, the execution
result includes `key_evidence_comment: failed` alongside the observations. Log
markers describe attempts. Missing run identity, inaccessible evidence, or a
change to Crucible's log-marker format degrades the outcome to `unknown` rather
than reporting a false clean result.
Agentic-perf leaves retained run files and recovery decisions to the operator.

`ssh_host_key_policy` applies only to non-Crucible harnesses.
`ssh_host_key_policy: replace` authorizes the benchmark agent to replace a
changed host key for an assigned endpoint without a separate confirmation.
The tool trusts the key presented through the network path to that hostname;
the ticket owner is responsible for trusting the supplied host identity. It
records the fingerprint and targets the affected host's record on the
controller. With `ask`, the user confirms the presented fingerprint for each
replacement. Crucible owns controller-to-endpoint identity and trust, so this
policy does not let an agent replace or edit Crucible trust. This policy does
not update the orchestrator's host records.

### Kernel A/B Comparison

Set `kernel_comparison` when the ticket should run the same benchmark on two
kernels and compare. The triage plan builder (deterministic code) reshapes the
execution plan into: resource → harness provision → kernel-A → benchmark →
kernel-B → benchmark → review → teardown. Each kernel step installs the
release if needed, selects it as the default boot entry, and serially reboots
the benchmark hosts with post-reboot kernel verification; each step pauses for
human approval before touching the hosts.

| Field | Required | Description |
|---|---|---|
| `baseline` | yes | Exact `uname -r` release of kernel A (e.g. `5.14.0-427.13.1.el9_4.x86_64`) |
| `candidate` | yes | Exact `uname -r` release of kernel B (e.g. `5.14.0-742.el9.x86_64`) |
| `order` | no | `AB` (default), `ABBA`, or `BAAB` — run order across the plan |
| `package` | no | RPM package providing the kernel (default `kernel`) |
| `repo_url` | no | http(s) URL of a dnf repository serving the packages; the install step verifies the URL against the organization's `approved_repositories` configuration, deploys the entry's GPG key and TLS CA bundle to the hosts, and writes the repository with `gpgcheck=1` before `dnf install`. Without a matching approved entry — or without this directive, if the releases are not already installed — the kernel step stops with guidance. |

Example description text for a ticket:

```
directives: kernel_comparison={"baseline": "5.14.0-427.13.1.el9_4.x86_64",
"candidate": "5.14.0-742.el9.x86_64", "repo_url":
"https://download.eng.rdu.redhat.com/rhel-9/composes/RHEL-9/RHEL-9.10.0-20260907.1/compose/BaseOS/x86_64/os/"}
```

The baseline release must match the hosts' currently running kernel for the
first (parity) reboot; the candidate release is booted for the second run.
Results land in two benchmark runs tagged with their `kernel_role`, which the
review agent compares. Comparison steps require Crucible's ticket-bound
validation and durable execution receipt. Generic harness adapters, Arcaflow
workflow/plugin tools, and boot-time analysis are rejected for comparison
steps until they can provide equivalent durable run identity.

### Fleet Investigation

| Field | Description | Values |
|---|---|---|
| `fleet_investigation` | Test across all boards of a type | `{"enabled": true}` |

Fleet investigation iterates across every available device matching
the `board_selector`, running the benchmark on each board individually
and comparing results. The system automatically:

- Excludes already-tested boards when acquiring hardware
- Records failures as data points (doesn't stop on one bad board)
- Converges when all available devices have been tested
  (hard exhaustion) or remaining devices are unavailable
  (soft exhaustion)

Set in `custom_fields` (not `directives`) since it controls
pipeline behavior, not harness configuration:

```json
{
  "custom_fields": {
    "fleet_investigation": {"enabled": true},
    "directives": {
      "harness": "boot-time",
      "board_selector": "board-type=nxp-s32g-vnp-rdb3"
    },
    "samples": 10
  }
}
```

### Custom Image Build

| Field | Description | Values |
|---|---|---|
| `image_build` | Build a custom OS image before provisioning | See below |

When `image_build` is set in `custom_fields`, the pipeline builds
a custom AutoSD image before acquiring hardware. The build runs
and the resulting image
replaces the default nightly for flashing.

Set in `custom_fields` (not `directives`):

```json
{
  "custom_fields": {
    "directives": {
      "harness": "boot-time",
      "board_selector": "board-type=nxp-s32g-vnp-rdb3"
    },
    "samples": 10,
    "image_build": {
      "target": "ebbr",
      "customizations": {
        "rpms": ["custom-package"],
        "repos": [{"name": "copr", "baseurl": "https://..."}],
        "masked_services": ["unwanted.service"],
        "enabled_services": ["custom.service"]
      }
    }
  }
}
```

Or describe it naturally — the triage agent will detect fleet
requests like "test boot time across all S32G boards" and set
the flag automatically.

Progress is tracked in `custom_fields.fleet_investigation`:

```json
{
  "fleet_investigation": {
    "enabled": true,
    "tested_hosts": [
      {"host_id": "board-01", "status": "completed", "kpis": {"boot_ms": 1200}},
      {"host_id": "board-02", "status": "partial", "failure_reason": "..."}
    ],
    "fleet_exhausted": {"hard": true}
  }
}
```
Or describe it naturally — the triage agent will detect custom
build requirements and set the directives.

### Arcaflow Workflow

| Directive | Description | Examples |
|---|---|---|
| `workflow_source` | Git repo URL or raw workflow file URL for Arcaflow workflow execution. When set, the benchmark agent uses the Arcaflow MCP to load, configure, and run the workflow. | `https://gitlab.com/org/arcaflow-workflow-auto-perf.git`, `https://example.com/workflow.yaml` |
| `workflow_name` | Name or path of the workflow within the source repo. Only needed when the source contains multiple workflows. | `workflow-fio`, `workflow-stressng` |

When `workflow_source` is set, triage automatically sets `harness: "arcaflow-plugins"`. The benchmark agent handles workflow loading, input construction, and execution via the Arcaflow MCP.

### Diagnostics (Jumpstarter)

| Directive | Description | Examples |
|---|---|---|
| `serial_capture` | Capture serial output during provisioning and benchmark. Provisioning capture is opt-in; when enabled, output is saved to `platform-provision/serial-capture.log` in the ticket's artifact directory, and the last 2000 characters are included in provisioning-failure diagnostics. During boot-time benchmarks on Jumpstarter boards, passive capture alongside SSH-based reboots defaults on; set this to `false` to disable it. | `true`, `false` |

### Boot-Time Specific

| Directive | Description | Examples |
|---|---|---|
| `configure_bootdelay` | Set U-Boot `bootdelay=0` before measurement. Enabled automatically for S32G boards; use `false` to opt out, or `true` to force configuration on non-S32G boards. Accepts booleans or the quoted strings `true`, `false`, `1`, `0`, `yes`, `no`, `on`, or `off`; numeric `1` and `0` are rejected. | `true`, `false`, `"true"`, `"false"` |
| `jumpstarter_serial` | Enable *active* serial capture during boot-time measurement (replaces SSH-based reboot with serial-based). Active capture suppresses passive `serial_capture` during the benchmark. | `true`, `false` |
| `ssh_password` | Override default SSH password | `password` |
| `system_config` | Post-flash system configuration operations | See below |

### System Configuration

The `system_config` directive applies structured configuration
changes to provisioned hosts before the benchmark starts. This
runs deterministically in code — no LLM is involved.

Supported actions:

| Action | Fields | Description |
|---|---|---|
| `write_file` | `path`, `content` | Write content to a file (creates parent dirs) |
| `run_command` | `command`, `timeout` (optional, default 30s) | Execute a shell command |

Example — delay a systemd service:

```json
{
  "custom_fields": {
    "system_config": [
    {
      "action": "write_file",
      "path": "/etc/systemd/system/podman-clean-transient.service.d/delay.conf",
      "content": "[Service]\nExecStartPre=/usr/bin/sleep 60"
    },
    {
      "action": "run_command",
      "command": "systemctl daemon-reload"
    }
    ]
  }
}
```

The provisioning agent applies these operations via SSH after
the platform agent has flashed and verified the board, but
before the benchmark starts. Results are recorded in
`system_config_applied` and `system_config_errors` on the ticket.

### Scoped context and convergence

`scoped_context` is supplemental text, not a replacement for directives or
parsed specifications. Valid keys are `shared`, `resource`, `provision`,
`benchmark`, and `review`; each agent receives `shared` plus its own section.
User-authored fenced blocks in the description (`agent:benchmark`, for
example) are preserved verbatim and take precedence over supplemental
context.

```json
{
  "custom_fields": {
    "scoped_context": {
      "shared": "Use the lab's 25 GbE network.",
      "resource": "Reserve one controller and one client.",
      "benchmark": "Run exactly ten samples.",
      "review": "Compare p99 latency to the supplied baseline."
    },
    "convergence_criteria": {
      "metric": "throughput_gbps",
      "direction": "higher_is_better",
      "threshold": 0.05
    }
  }
}
```

`convergence_criteria` is pipeline-owned evaluation input; it belongs at the
top level of `custom_fields`, not in `directives`. Agent-generated progress
and results are written back to custom fields and should not be supplied as
initial directives.

### HITL Control

| Directive | Description | Examples |
|---|---|---|
| `disable_hitl_timeout` | Don't timeout waiting for user input | `true` |
| `review_mode` | Review agent behavior | `interactive` (waits for user) |

## Anomaly Context

For investigation tickets, `custom_fields.anomaly_context`
provides the anomaly details:

```json
{
  "custom_fields": {
    "anomaly_context": {
      "metric": "boot.phase.initrd_ms",
      "observed": 2792,
      "baseline": 100,
      "board_type": "nxp_s32g",
      "os_version": "AutoSD-10"
    },
    "directives": {
      "harness": "boot-time",
      "image_version": "AutoSD-10",
      "board_selector": "board-type=nxp-s32g-vnp-rdb3"
    }
  }
}
```

## Examples

### Basic boot-time test

```json
{
  "summary": "Measure boot time on R-Car S4",
  "description": "Collect 50 boot time samples.",
  "custom_fields": {
    "directives": {
      "harness": "boot-time",
      "image_version": "AutoSD-10",
      "board_selector": "board-type=renesas-rcar-s4"
    }
  }
}
```

### Bootc image on a specific board

```json
{
  "summary": "Boot time with bootc image on NXP S32G board 01",
  "description": "Test boot time with the bootc/ostree image variant.",
  "custom_fields": {
    "directives": {
      "harness": "boot-time",
      "image_version": "AutoSD-10",
      "image_name": "ps",
      "image_type": "ostree",
      "board_selector": "device=nxp-s32g-vnp-rdb3-01"
    }
  }
}
```

### Regression investigation

```json
{
  "summary": "Investigate boot time regression on SA8775P",
  "description": "Boot time increased from 26s to 42s.",
  "custom_fields": {
    "anomaly_context": {
      "metric": "boot.phase.total_ms",
      "observed": 42000,
      "baseline": 26000,
      "board_type": "qc8775",
      "os_version": "RHIVOS-2"
    },
    "directives": {
      "harness": "boot-time",
      "image_version": "RHIVOS-2",
      "board_selector": "board-type=qc8775"
    }
  }
}
```

### Fleet investigation across all boards

```json
{
  "summary": "Fleet boot time comparison across all S32G boards",
  "description": "Run 10 boot time samples on every available S32G board and compare results.",
  "custom_fields": {
    "fleet_investigation": {"enabled": true},
    "directives": {
      "harness": "boot-time",
      "board_selector": "board-type=nxp-s32g-vnp-rdb3"
    },
    "samples": 10
  }
}
```

### Let the system decide

```json
{
  "summary": "CPU performance baseline on R-Car S4",
  "description": "Run appropriate CPU benchmarks on an R-Car S4 board with AutoSD-10."
}
```

When directives are omitted, the triage agent infers what it
can from the description. The system will ask for clarification
if the request is ambiguous.
