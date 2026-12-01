---
name: agentic-perf-orchestration
description: Develop, debug, and review agentic-perf agent context, prompts, handoffs, dispatch, ticket state, and iterative benchmark workflows. Use when a change affects what agents receive, how work is handed off, or how tickets move between states.
---

# Agentic-perf orchestration development

This skill adds two helpers and does not restate the project's guidance:

- What to check, and the edge cases to test:
  [docs/reviewing.md](../../../docs/reviewing.md), including
  "Evaluate prompt and orchestration changes".
- Where knowledge belongs, and the guardrails that exist:
  [docs/design-rules.md](../../../docs/design-rules.md).
- Ticket states and transitions:
  [docs/status-lifecycle.md](../../../docs/status-lifecycle.md).
- Isolated runtime instances and live validation:
  [docs/multi-instance.md](../../../docs/multi-instance.md) and
  [docs/live-ticket-gate.md](../../../docs/live-ticket-gate.md).
- Review and landing of the resulting PR:
  [docs/pr-workflow.md](../../../docs/pr-workflow.md).

## Helpers

Before changing a ticket field, directive key, tool name, or message key, list
everywhere it appears:

```bash
.agents/skills/agentic-perf-orchestration/scripts/trace-contract NAME [--max N] [--substring]
```

It groups tracked mentions as code, prompts, skills, tests, and docs, and
reports a group with no mention as `none`. A name that no test mentions has no
regression coverage that refers to it. It shows where a name appears, not
whether a line reads or writes it, so read the matches.

While developing, run `scripts/scope-check.py --worktree` to check that new code
stays modular ([docs/development.md](../../../docs/development.md#scope-check)).
