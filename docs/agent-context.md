# How agent context is organized

Guidance for AI agents and the humans who maintain it. Every harness reads
`AGENTS.md`, so it stays small; everything else loads on demand. The goals, in
order: enforce in code where that is reasonable, keep one home for each fact,
keep each session's context small, and keep this easy to maintain.

## The layers

| Layer | What goes there | Cost to every session |
|---|---|---|
| Code enforcement | What a tool can check: hooks, tests, `scripts/` helpers | none |
| `AGENTS.md` | Rules needed in every session that no tool can check, and a routing table | always loaded |
| `docs/` | Procedures and reference, reached through the routing table | only when needed |
| `.agents/skills/` | A trigger description, links into `docs/`, and a helper script | the description only |

Enforcement is graded by false-positive risk. A hook that blocks is for rules a
tool can decide exactly, such as an `AI-assisted-by` placeholder. A check that
warns is for judgment calls, such as `scripts/scope-check.py`: it tells an agent
early, while the fix is cheap, and leaves the decision to the agent and the
reviewer.

Size limits are warnings for the same reason. `scripts/context-check.py` names the
sections a change grew and the largest ones to move, so the agent puts material
where it belongs instead of trimming to hit a number.

## Where does a new rule go?

1. **Can a tool check it?** Put it in a test, hook, or `scripts/` helper, and
   prefer a warning at the point of work over a failure at the end. Do not also
   write it into prose.
2. **Is it needed in every session, and no tool can check it?** Put it in
   `AGENTS.md`, within its budget.
3. **Otherwise** put it in the doc that owns the topic and add a routing row.
   Search `docs/` first; extend a doc before adding one.
4. **Would a helper make following it cheaper or more reliable?** Add it as a
   skill script. The doc must still say what to do, because not every harness
   loads skills.

## Rules for maintainers

- **One home per fact.** Link to it, never restate it. Paraphrases drift, and
  the same hook-and-CI fact once had to be corrected in five files.
- **Every doc agents need is reachable from the routing table** in `AGENTS.md`.
- **A skill is a pointer plus a helper.** Its description is the on-demand
  trigger. Guidance lives in `docs/`.
- **A helper documents itself and fails predictably:** a `Usage:` header, exit
  code 2 for bad arguments, and tests.
- **Policy goes through normal review.** A workflow rule belongs in
  `CONTRIBUTING.md` or `docs/`, not in a skill that only some harnesses load.
- **Specific behavior stays out of core.** Where it belongs:
  [design-rules.md](design-rules.md#scope-core-versus-modular).
- **Values that exist only in one environment** (ticket IDs, private addresses,
  internal hostnames) do not belong in guidance or code.

## What enforces this

| Mechanism | Checks | Strength |
|---|---|---|
| `.githooks/commit-msg`, `post-commit`, `scripts/ai-attribution` | adds the attribution trailer from the harness; rejects values that are not a real identity | helps; blocks only a bad value |
| `.githooks/pre-commit`, `scripts/scope-check.py` | provider-, harness-, and session-specific content added to shared code | warns |
| `.githooks/pre-commit`, `scripts/context-check.py` | `AGENTS.md` or a skill growing past its size budget, with what grew and what to move | warns |
| `.githooks/pre-commit`, `scripts/test-guard.py` | existing test file modified (treat test as signal; use `test-guard-ok:` if intentional) | warns |
| `.githooks/pre-commit`, `scripts/test-guard.py` | an existing test that lost lines in this change (treat the test as the signal; only update tests when intended behavior intentionally changed) | warns |
| `tests/test_agent_context_hygiene.py` | links, routing, helper contract, duplicated paragraphs | blocks in CI |

Details: [development.md](development.md#ai-attribution) and
[development.md](development.md#scope-check).

## Known gaps

- Prose rules are not machine-checked, and near-duplicate wording is not
  detected; only verbatim duplicate paragraphs are.
- The hygiene test covers the files this guidance owns. Docs it routes to may
  have their own broken links.
- Attribution works unattended on Pi. Claude Code and Codex need their hook
  configuration approved once, and neither has been run inside the real harness.
- `scripts/scope-check.py` sees names, imports, and literals. It cannot tell whether
  an abstraction is the right one.
- `scripts/test-guard.py` sees removed lines, not intent. It cannot tell an intentional behavior change from an improper weakening.
