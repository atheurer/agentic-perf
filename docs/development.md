# Development guide

Day-to-day reference for working on this repository: where code lives, how
to run services, testing conventions, and how hooks and validation fit
together. [`AGENTS.md`](../AGENTS.md) routes here on demand.

## Key file paths

| Path | Purpose |
|---|---|
| `agents/base.py` | `AgentBase` — LLM loop, tool dispatch, state store client |
| `agents/{name}/agent.py` | Agent implementation (extends AgentBase) |
| `agents/{name}/prompts.py` | System prompt for the agent |
| `agents/{name}/server.py` | FastMCP tool server (runtime MCP subprocess) |
| `agents/introspection/agent.py` | Continuous passive observer (not AgentBase) |
| `agents/fleet/agent.py` | Fleet coordinator — deterministic iteration lifecycle (not AgentBase) |
| `agents/image_builder/agent.py` | Custom image builds via pluggable providers (not AgentBase) |
| `agents/mcp_client.py` | MCP client for multi-server tool routing |
| `orchestrator/dispatcher.py` | Status → agent mapping, dispatch logic |
| `orchestrator/main.py` | Poll loop, provider initialization |
| `state_store/models.py` | Ticket model, state machine, valid transitions |
| `state_store/store.py` | In-memory ticket store with transition enforcement |
| `providers/llm/` | LLM providers (Claude, OpenAI-compat, mock) |
| `providers/skills/` | Benchmark harness skill providers |
| `providers/resource/` | Hardware resource providers (QUADS, AWS, PSAP) |
| `providers/events.py` | EventBus — audit trail (JSONL per ticket) |
| `providers/ssh.py` | Async SSH executor |
| `skills/` | Per-harness docs read by agents at runtime |
| `tests/conftest.py` | Test fixtures: MockSkillProvider, MockSSHExecutor |

## Running services

### Interactive (foreground)

```bash
./start.sh      # state store (background) + orchestrator (foreground)
                # Ctrl+C stops both
```

### Background (for AI agents and scripted testing)

```bash
./scripts/start-bg.sh           # start both services
./scripts/start-bg.sh status    # check if running
./scripts/start-bg.sh stop      # stop both services
```

**Why a separate script?** Background processes started from AI agent
tool calls or compound shell commands inherit the parent's
stdout/stderr. When the parent exits, writes to those file descriptors
fail with SIGPIPE, which can kill the orchestrator even though it
ignores SIGPIPE. `start-bg.sh` uses `nohup` with explicit log file
redirection to fully isolate the processes.

**Do NOT** start services with bare `&` in compound commands:
```bash
# BAD — orchestrator will die when the bash command completes
python3 -m orchestrator.main 2>&1 &
sleep 30 && curl http://localhost:8090/...

# GOOD — use the helper script
./scripts/start-bg.sh
```

Logs are written to `~/.agentic-perf/logs/orchestrator.log` and
`~/.agentic-perf/logs/state-store.log`.

## Testing

- **Framework:** pytest + pytest-asyncio (asyncio_mode = auto)
- **Coverage:** pytest-cov; the threshold is `fail_under` in `pyproject.toml`
- **Mock LLM:** `providers/llm/mock.py` — no API keys needed
- **Scripts:** `./scripts/test.sh`, `./scripts/test-parallel.sh`,
  `./scripts/lint.sh`, and `./scripts/validate.sh` (full serial validation
  for manual checks and debugging)

**Test file naming convention:** Test files are auto-discovered
by the pre-commit hook using source file/directory name matching.
When naming test files, include the source module or directory
name so the hook can find them:

- `agents/platform/*.py` → `tests/test_platform*.py`
- `providers/budget.py` → `tests/test_budget*.py`
- `orchestrator/handoff.py` → `tests/test_handoff*.py`

Generic source names (`agent.py`, `server.py`, `prompts.py`)
fall back to matching on the parent directory name.

**Test isolation:** Tests run against a temporary
`AGENTIC_PERF_HOME` directory created by `tests/conftest.py`.
Never construct `TicketStore`, `AuditLog`, or `EventBus` without
an explicit `persist_dir`/`log_dir` (or `tmp_path`), except in
tests that deliberately verify the sandboxed defaults (see
`test_path_isolation.py`). Never assert on global ticket
counts — other tests in the same session share the sandbox.

## Hooks and validation

The pre-commit hook runs **scoped validation** — lint and tests cover staged
files and their auto-discovered tests, with the full suite as the fallback when
no matching tests are discovered. The full test suite runs in CI with
`scripts/test-parallel.sh`; the CI workflow also runs `scripts/lint.sh` and
security checks. Use `scripts/validate.sh` for a full serial local validation
when needed.

**Setup:** `./scripts/dev-setup.sh` (one-time after clone)

The scripts exist for CI and manual debugging, not for routine
pre-commit use.
