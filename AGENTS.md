# agentic-perf — AI Agent Guidelines

Multi-agent system for autonomous performance testing. Engineers submit
natural-language requests; specialized AI agents triage, acquire hardware,
install tooling, execute benchmarks, and deliver structured analysis.

**Stack:** Python 3.12+, FastAPI, asyncio, MCP, Pydantic, httpx.
**License:** Apache 2.0.

**First session in a fresh clone:** run `./scripts/dev-setup.sh` once. Without
it no commit checks run — no lint, no tests, no attribution.

This file is the always-loaded core. Load other docs on demand using the
table below. Anything a tool enforces (lint, format, hooks, CI) is not
repeated here; `./scripts/lint.sh` and the git hooks are the authority.

## Where to look

| When you are... | Read |
|---|---|
| Running or restarting services | `docs/development.md` § Running services |
| Writing or naming tests (naming, isolation rules) | `docs/development.md` § Testing |
| Committing, validating, or opening a PR | `CONTRIBUTING.md`, `docs/development.md` § Hooks and validation, § AI attribution |
| Reviewing or landing a PR | `docs/pr-workflow.md`, `docs/reviewing.md`; skill `.agents/skills/agentic-perf-pr-cycle` |
| Changing agent context, prompts, handoffs, or dispatch | `docs/reviewing.md`; skill `.agents/skills/agentic-perf-orchestration` |
| Creating a worktree or isolated instance | `docs/multi-instance.md` |
| Finding where code lives | `docs/development.md` § Key file paths |
| Changing `AGENTS.md`, skills, hooks, or other agent guidance | `docs/agent-context.md` |
| Deciding where new behavior belongs | `docs/design-rules.md` § Scope: core versus modular |
| Adding a harness, directive, tool, or guardrail | `docs/adding-a-harness.md`, `docs/design-rules.md` |
| Touching filesystem, subprocess, or HTTP side effects | `docs/filesystem-audit-inventory.md`, `docs/subprocess-inventory.md`, `docs/http-audit-inventory.md` |
| Changing statuses or the state machine | `docs/status-lifecycle.md` |
| Adding or changing ticket directives | `docs/ticket-directives.md` |
| Touching auth, secrets, or remote execution (controls are defense-in-depth, not a sandbox) | `docs/security-model.md`, `docs/secrets.md` |
| Running a live validation | `docs/live-ticket-gate.md` |

## Always

- Add tests and docs in the same commit as the code. Treat tests as the specification: when a code change breaks a test, assume the code is wrong; only update existing tests when the intended behavior intentionally changed.
- Handle errors explicitly; never silently swallow exceptions.
- Comments explain why, not what.
- Prefer async. Use `asyncio.to_thread` for blocking I/O inside async code.
- Annotate new and modified function signatures (not machine-checked).
- Commit and let the hooks validate. Fix failures; do not work around them.
- Run `scripts/scope-check.py --worktree` while developing: core gets only what
  every deployment needs (`docs/design-rules.md` § Scope: core versus modular).
- Run services in the background only with `./scripts/start-bg.sh`; a bare
  `&` in a compound command kills them when the tool call exits.

## Never

1. **Commit secrets.** They live in `~/.agentic-perf/secrets/`.
2. **Bypass hooks without justification** recorded in the commit message.
   If a tool is missing, install it rather than skipping the check.
3. **Put harness-specific knowledge in agent prompts.** It belongs in skill
   providers (`providers/skills/`).
4. **Put state in agents.** State lives on the ticket `custom_fields`.
5. **Mutate the filesystem outside `AuditedFilesystem`**
   (`providers/execution/filesystem.py`). `tests/test_filesystem_inventory.py`
   enforces it. See `docs/filesystem-audit-inventory.md` for the facades.

## Commits and PRs

Conventional commits with thorough descriptions. AI agents: run
`scripts/ai-attribution mark` before every commit, because the model can change
between turns; see `docs/development.md` § AI attribution. If it cannot determine
the model, ask the developer; never guess or copy an example.

When opening a PR, run `scripts/ai-attribution pr <base>` (for example
`upstream/main`) and put the `AI-assisted-by:` values it lists in the PR
description. They come from the commits and may name several agents. Do not
invent, normalize, or substitute values.

## Architecture principles

Rationale for each is in `docs/design-philosophy.md`.

1. LLM decides intent; code enforces invariants.
2. Multiple focused agents over one omniscient agent.
3. Skills for capabilities, prompts for reasoning, code for correctness.
4. The ticket is the single source of truth; agents are stateless.
5. Contracts over hardcoded procedures.
6. Guardrails at every LLM/infrastructure boundary; use structured tool calls.
7. Agents should be boring: one job each.
8. Human on the loop, not in the loop.
9. The new-harness test: adding a harness must not change prompts, the
   orchestrator, or the state machine.
