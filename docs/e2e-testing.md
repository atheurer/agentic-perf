# End-to-End Testing Guide

How to run an E2E test of the agentic-perf pipeline with Claude acting as both the orchestrating LLM agents and the test operator.

## Prerequisites

1. **Crucible catalog access** for triage and controller-side Crucible MCP contract v3 for runtime validation and execution
2. **Endpoint and provisioning access** as required by the selected harness; the Crucible controller must expose its configured MCP endpoint and secret
3. **Config file** at `~/.agentic-perf/config.json` with LLM backend settings (see below)
4. **gcloud auth** active if using Vertex backend (`gcloud auth application-default login`)
5. **Secrets deployed** at `~/.agentic-perf/secrets/` (crucible registry tokens — needed by the provisioning agent to install crucible on the controller)

From a clean clone, install the CLI and the provider extras in an isolated
environment:

```bash
git clone https://github.com/atheurer/agentic-perf.git
cd agentic-perf
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install --extra-index-url https://pkg.jumpstarter.dev/simple \
  -e '.[vertex,jumpstarter]'
python3 cli.py --help
```

The Jumpstarter packages are published on `pkg.jumpstarter.dev`, so include
that package index when installing the `jumpstarter` extra.

This repository has no installed console entry point, so all commands below
use `python3 cli.py`. Use `.[openai]` or `.[gemini]` for those LLM providers;
add `.[telemetry,telemetry-export]` for OTLP telemetry and `.[bitwarden]` for
Bitwarden secrets. After starting the service, `python3 cli.py health` is a
basic startup check. See the [CLI reference](cli-reference.md) and
[ticket directives](ticket-directives.md) for command and field details.

Crucible does NOT need to be pre-installed on the controller host. The provisioning agent installs it automatically during the `awaiting_provision` stage using its configured service-side install contract (organization source, or the legacy private JSON when no organization source is configured). If you skip provisioning (see "Skipping Early Stages" below), then crucible must already be on the controller.

### Config file (`~/.agentic-perf/config.json`)

```json
{
    "llm": {
        "provider": "claude",
        "backend": "vertex",
        "project_id": "your-gcp-project-id",
        "region": "global",
        "model": "claude-haiku-4-5"
    },
    "crucible_home": "/opt/crucible",
    "state_store": {
        "url": "http://localhost:8090",
        "port": 8090
    },
    "poll_interval": 3.0,
    "ssh_key": "~/.ssh/id_ed25519"
}
```

## Quick Start

### 1. Start the system

```bash
cd path/to/agentic-perf
./start.sh
```

This launches the state store (background, port 8090) and orchestrator (foreground). Ctrl+C stops both.

### 2. Submit a test ticket (from another terminal)

For a fast E2E test, use a narrow fio request — it runs quickly and validates the full pipeline:

```bash
cd path/to/agentic-perf

python3 cli.py submit \
  "I need to know the performance of ioengine=sync on 4k block size on endpoint-1" \
  -d "Controller: controller.example.com (198.51.100.1). Endpoint: endpoint-1.example.com (198.51.100.2). SSH key: ~/.ssh/id_ed25519. Use crucible."
```

This creates a ticket in `triage_pending` and goes through the full pipeline: triage → resource → provisioning → benchmark → review.

### 3. Watch progress

```bash
python3 cli.py watch <TICKET_ID> -f -v
```

- `-f` keeps watching after HITL pauses
- `-v` shows agent events (tool calls, LLM interactions)

### 4. Respond to HITL prompts

When the benchmark agent presents a run-file for approval:

```bash
python3 cli.py reply <TICKET_ID> "Approved"
```

## Skipping Early Stages

To test just the benchmark agent (skip triage/resource/provisioning), create a ticket with pre-populated fields and walk it to `executing_benchmark`:

```python
import httpx

client = httpx.Client(base_url='http://localhost:8090', timeout=10.0)

# Create ticket
r = client.post('/api/v1/tickets', json={
    'summary': 'Run fio sync 4k on endpoint-1',
    'description': 'Test fio with ioengine=sync, bs=4k on endpoint-1 (198.51.100.2). Controller: controller (198.51.100.1).',
})
tid = r.json()['id']

# Set fields that earlier agents would have populated
client.patch(f'/api/v1/tickets/{tid}/fields', json={
    'fields': {
        'parsed_specs': {
            'controller': '198.51.100.1',
            'sut': '198.51.100.2',
            'harness': 'crucible',
            'benchmark': 'fio',
        },
        'benchmark_suite': 'fio',
        'assigned_hardware_ips': {
            'controller': '198.51.100.1',
            'targets': ['198.51.100.2'],
        },
        'ssh_user': 'root',
        'ssh_key_path': '~/.ssh/id_ed25519',
        'directives': {
            'harness': 'crucible',
            'user_pre_run_approval': True,  # benchmark execution approval
            'review_mode': 'interactive',   # optional: enables HITL review
        },
    },
})

# Walk through required state transitions
for status in ['triage_pending', 'awaiting_hardware', 'awaiting_provision', 'executing_benchmark']:
    client.post(f'/api/v1/tickets/{tid}/transition', json={
        'status': status,
        'comment': f'Fast-forward for E2E test',
    })

print(f'Ticket {tid} ready in executing_benchmark')
```

## What to Look For

### Success indicators

1. **LLM-driven run-file construction** — orchestrator log shows:
   ```
   Using LLM-constructed run-file (no generate_run_file stash)
   ```
   This confirms the agent used `get_benchmark_params` + `get_example_runfile` to build the run-file directly, not the `generate_run_file` fallback.

2. **Schema validation passed** — no "rejected" status from `execute_benchmark`

3. **Crucible accepted the run-file** — log shows the exact validated document accepted by MCP `start_run`

4. **Run-file matches the request** — check the run-file in the ticket comments. For a "4k sync" request, `mv-params` should have `"bs": ["4K"]` and `"ioengine": ["sync"]`, not the full matrix from the example.

5. **Ticket reaches `awaiting_review`** — benchmark completed successfully

### Common failures

- **Controller-to-endpoint SSH** — Crucible owns controller-to-endpoint identity and trust. Do not install or replace keys with legacy passwordless-SSH setup; use supported Crucible operations and request operator assistance if its owned access path is unavailable. For a non-Crucible harness, the legacy tool only verifies existing access or appends an existing source public key; it never generates or replaces an identity.
- **Blockbreaker rejection** — invalid run-file structure. Check the error message for which key or value is wrong.
- **HITL re-dispatch** — after user approves and ticket returns to `executing_benchmark`, the orchestrator won't re-pick it up (the `was_dispatched` guard remembers). Restart the orchestrator to clear this state.
- **Vertex auth** — if LLM calls fail, run `gcloud auth application-default login` to refresh credentials

## Cancelling a Running Test

Currently manual:

```bash
ssh -i ~/.ssh/id_ed25519 root@<controller> "crucible stop all"
```

Then stop the orchestrator (Ctrl+C or kill the process).

## Unit Tests

Run the unit test suite (no SSH or LLM required):

```bash
cd path/to/agentic-perf
python3 -m pytest tests/ -v
```
