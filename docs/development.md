# Development guide

Day-to-day reference for working on this repository: where code lives, how
to run services, testing conventions, and how hooks and validation fit
together.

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

## Scope check

`scripts/scope-check.py` warns when new code stops being modular: a specific
provider or harness named in shared code, core importing a specific provider
module, or a ticket ID, private IP, or internal hostname in code or prompts. Why,
and what to do instead: [design-rules.md](design-rules.md#scope-core-versus-modular).

| Command | Checks |
|---|---|
| `scripts/scope-check.py` | staged changes, which is what the commit hook runs |
| `scripts/scope-check.py --worktree` | staged, unstaged, and untracked changes, while developing |
| `scripts/scope-check.py --base REF` | commits in `REF...HEAD`, before opening a PR |

It looks only at added lines, so existing code is never reported, and it warns
without failing. `--strict` exits 1 on findings and `--max N` sets how many are
printed. Names of specific providers and harnesses come from the layout of
`providers/resource/`, `providers/skills/`, and `skills/`, so a new harness is
covered without editing the script. Provider, harness, skill, and
prompt-fragment directories are where specific behavior belongs, so the name and
import rules do not apply there; a ticket ID, private IP, or internal hostname is
flagged everywhere except tests, docs, and skill documents. Hardware-specific
logic is not judged: keep it in the harness that owns the hardware. Silence a
deliberate exception with `scope-ok: <reason>` on its line; the reason is
required.

## Test guard

`scripts/test-guard.py` warns when an existing test file (`tests/test_*.py`) loses lines in the change. Adding new tests or new cases (only additions) is always valid; modifying an existing test's expectations should mean the intended behavior intentionally changed. Treat the test as the signal first: when a code change breaks a test, assume the code is wrong.

| Command | Checks |
|---|---|
| `scripts/test-guard.py` | staged changes (what the commit hook runs) |
| `scripts/test-guard.py --worktree` | staged, unstaged, and untracked changes, while developing |
| `scripts/test-guard.py --base REF` | commits in `REF...HEAD`, before opening a PR |

It looks only at existing tracked test files that have removed lines; new test files or pure additions are not reported, and it warns without failing. `--strict` exits 1 on findings and `--max N` sets how many are printed. Mark a deliberate exception with `test-guard-ok: <reason>` in the commit message (one file-level entry covers the commit).

## Guidance check

`scripts/guidance-check.py` reminds when agent guidance changes to consider whether it could be code. If getting it wrong would waste resources or compromise security, prefer a schema, test, or guardrail over prose.

| Command | Checks |
|---|---|
| `scripts/guidance-check.py` | staged changes (what the commit hook runs) |
| `scripts/guidance-check.py --worktree` | staged, unstaged, and untracked changes, while developing |
| `scripts/guidance-check.py --base REF` | commits in `REF...HEAD`, before opening a PR |

It looks at agent context files (`AGENTS.md`, `CONTRIBUTING.md`, `docs/*.md`, `agents/*/prompts.py` and `prompts/*.md`, `skills/**/*.md`, `.agents/skills/**/*.md`, `providers/skills/*.py`) that gained lines. It warns without failing, and `--strict` / `--max` behave like the other checks. Mark a deliberate exception with `guidance-ok: <reason>` in the commit message.

## Context check

`scripts/context-check.py` warns when a change grows `AGENTS.md` or a skill past its
size budget; `scripts/context-check.py --all --verbose` shows the budgets and the
headroom. It names the sections the change grew, the largest sections you could move, and the step to take: move
reference material into the doc that owns it and leave a routing row
([agent-context.md](agent-context.md#where-does-a-new-rule-go)).

It reports only when the change adds more than it removes in an over-budget
file, so unrelated commits stay quiet, and it warns without failing. Modes:
`--staged` (the default, which the commit hook runs), `--worktree`, `--base REF`,
and `--all` (every budgeted file as it is now; add `--verbose` to see headroom).
`--strict` exits 1 on findings. The hygiene tests surface the same warnings in
the test run.

## AI attribution

AI-assisted commits carry one `AI-assisted-by:` trailer per model. The value
comes from the harness, never from the agent's memory or from an example: a
session can switch models between turns, so a remembered value can be wrong
by the next commit.

**Agents:** attribution is enforced at commit time: when the hooks can
resolve the active model from the harness, an unattributed commit is
stamped automatically, so a forgotten `mark` cannot slip through. Explicitly
run `scripts/ai-attribution mark` only when you want the marker pinned before
staging; if the script cannot determine the model, ask the developer
which model produced the change and run
`AGENTIC_PERF_AI_MODEL=<model-id> scripts/ai-attribution mark`. Do not guess,
reuse an earlier value, or copy an example.

**What happens:**

| Step | Mechanism |
|---|---|
| Resolve | `scripts/ai-attribution mark` writes a marker to the git directory (per worktree, untracked); the commit hook also resolves directly when no marker exists, so an agent that forgot `mark` is still attributed for that one commit |
| Add trailers | `.githooks/commit-msg` adds a fresh marker's models to the final message |
| Validate | `.githooks/commit-msg` checks every `AI-assisted-by` trailer and rejects values that are not a real identity |
| Consume | `.githooks/post-commit` removes the marker, so it applies to one commit |

The hooks only call `scripts/ai-attribution`, which holds the logic. Nothing is
added during a merge, cherry-pick, revert, or rebase, or to an abandoned
(comment-only) message, which still aborts as git normally does. A value must be
one line of at most 256 characters with no control characters, and not a
placeholder (`<...>`, "placeholder").

A commit without a marker is attributed only when a resolver can prove a live
harness session at commit time (`AGENTIC_PERF_AI_MODEL`, or a live-session
adapter; durable recorded state does not qualify), so human commits outside
any session need nothing. False attribution is still possible for a human who
commits from a shell that a harness session still occupies; that boundary is
unavoidable, and the commit stamping only records the session's models. The
tooling needs git 2.31 or newer and `python3`. It avoids bash
4-only features, but has not been run on macOS's bash 3.2. A marker older than
`AGENTIC_PERF_AI_MARKER_TTL` seconds (default 3600) is ignored. Values are
recorded verbatim, never normalized. A non-numeric value for any of the numeric
settings here falls back to its default.

**Where the model comes from, in order:**

1. `AGENTIC_PERF_AI_MODEL`: comma- or newline-separated, supplied by the
   developer when the harness cannot report it.
2. **Adapters.** Executables in the `AGENTIC_PERF_AI_ADAPTERS` directories
   (colon-separated, searched first), then `scripts/ai-attribution.d/`, tried in
   filename order. The first that reports a model wins. The repository ships two:
   - `10-pi-session` (Pi): `PI_SESSION_FILE` records the resolved model of
     every assistant message, including through a model router (`PI_MODEL`
     alone only names the router). It lists every distinct model since the
     previous commit, capped by `AGENTIC_PERF_AI_WINDOW_HOURS` (default 6),
     plus the latest. This can over-include a model that produced no part of
     the commit.
   - `90-hook-recorded` (Claude Code, Codex): the model last stored by
     `scripts/ai-attribution record-model`, which those harnesses' hooks call
     with a JSON payload on stdin. It reads `to_model`, `model`, or `model.id`,
     or the comma-separated dotted paths in `AGENTIC_PERF_AI_PAYLOAD_FIELDS`.
     It always exits 0 and prints nothing, and it declines when
     `AGENTIC_PERF_AI_AUTO_ONLY` is set: recorded state has no session
     lifecycle, so it is evidence for an explicit `mark` but never for the
     markerless auto-attribution. A recorded model older than
     `AGENTIC_PERF_AI_RECORDED_TTL` seconds (default 43200) is ignored, so a
     model from an earlier session is never attributed to today's work; the
     script then asks the developer.

**Adding a harness.** Add an executable to `scripts/ai-attribution.d/`, or to a
directory of your own listed in `AGENTIC_PERF_AI_ADAPTERS`; the core script does
not change. The contract:

- Argument 1 is the window start, in epoch seconds.
- Print one model ID per line.
- Exit 0 when you detect your harness and report at least one model.
- Exit 3 when your harness is not in use, so the next adapter is tried.
- Any other exit code, or exit 0 with no model, stops resolution. Falling
  through to a weaker source could record a stale model.

Output is validated like any other value. Files that are not executable, named
`README*`, or ending in `~` are ignored. Adapter directories are executed, so
treat `AGENTIC_PERF_AI_ADAPTERS` like `PATH`: set it only to directories you
trust. `tests/test_ai_attribution.py` checks
that every shipped adapter exits 3 outside its own harness.

**Claude Code.** The repository ships `.claude/settings.json`, which runs
`record-model` on `SessionStart` and `PostModelSwitch`. Claude Code's docs say
`SessionStart` hooks may receive `model` and `PostModelSwitch` hooks receive
`to_model`, which together follow the model as it changes. Hooks in a project's
settings run only after you accept Claude Code's workspace trust dialog for the
folder. The transcript file is not used: the docs say it is written
asynchronously and may lag the current turn. See the
[hooks documentation](https://code.claude.com/docs/en/hooks).

**Codex.** The repository ships `.codex/hooks.json`, which runs `record-model`
on `PreModelRequest`, before each model request. Codex's docs say every command
hook receives `model` ("Active model slug") on stdin, and that hooks must be
reviewed and trusted before they run, so approve this one when Codex asks. See
the [Codex hooks documentation](https://developers.openai.com/codex/hooks).

Both commands locate the script with `git rev-parse --show-toplevel`, so they
work from a subdirectory or a worktree, and stay silent and succeed when the
script is missing or the directory is not a repository, so they never disturb the
harness. Each harness runs these hooks in addition to
any you configure yourself. To avoid trusting project hooks, put the same entry
in your own user-level configuration instead.

The Claude Code and Codex configuration follows those documents. Tests execute
the shipped commands against the documented payload fields, but they have not
been run inside those harnesses. The Pi integration was checked against a live
session.

**Limits.** A hook cannot prove authorship: it attributes a commit from marker
or live-session evidence, so a human committing from inside an active harness
session is stamped with the session's models, and `--no-verify` skips every
hook. Pull requests need no marker:
`scripts/ai-attribution pr [BASE]` lists the distinct trailers in `BASE..HEAD`
(default `origin/main`) for the description.
