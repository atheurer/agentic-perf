---
name: agentic-perf-pr-cycle
description: Review, update, validate, and land agentic-perf pull requests, including confirming that CI ran on the final pushed SHA and choosing the next PR from the backlog. Use when reviewing, fixing, or landing an existing PR.
---

# Agentic-perf PR cycle

The workflow is [docs/pr-workflow.md](../../../docs/pr-workflow.md); read it
first. This skill adds helpers and does not restate it. Lint and test commands
are in [docs/development.md](../../../docs/development.md#hooks-and-validation).

## Helpers

Run from the repository root. `pr-cycle` needs an authenticated `gh` and
`python3`; add `-R OWNER/REPO` when the checkout's default remote is not the
PR's repository. Run it with no arguments for its usage and exit codes.

| When | Command |
|---|---|
| Choosing the next PR | `.agents/skills/agentic-perf-pr-cycle/scripts/pr-cycle.py backlog [--limit N] [--checks]` |
| Inspecting a PR, and after every push | `.agents/skills/agentic-perf-pr-cycle/scripts/pr-cycle.py state PR [--expect SHA]` |
| Writing the PR description | `scripts/ai-attribution pr BASE` |

After a push, pass `--expect` with the SHA you pushed so a stale head is caught.
