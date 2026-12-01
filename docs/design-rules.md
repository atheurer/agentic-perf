# Design rules

Guidance for building features that fit the architecture: where knowledge
belongs, how directives are normalized, how to keep agent context small,
and which guardrails exist. The principles are summarized in
[`AGENTS.md`](../AGENTS.md); the rationale is in
[design-philosophy.md](design-philosophy.md).

## Knowledge layering

When adding something new, use this test to decide where it goes:

| Question | Home |
|---|---|
| Would a different org using the same harness need this? | **Public skill** (`skills/` or `providers/skills/`) |
| Is it specific to how our org deploys this harness? | **Private skill** (`~/.agentic-perf/private-skills/`) |
| Is it about how an agent reasons through its task? | **Agent prompt** (`agents/{name}/prompts.py`) |
| Can getting it wrong waste resources or compromise security? | **Deterministic code** |

If ambiguous, prefer code over prompts, and skills over hardcoded
values in either. Never put harness-specific knowledge in agent
prompts — that is always a skill provider's job.

## Directive normalization

Users submit ticket directives using variable key names. The
normalization framework (`providers/directives.py`) maps variant
names to canonical forms before any agent processes them.

Harness-specific directive keys and aliases belong with the
harness, not in the normalization framework:

- **Provider-backed harnesses**: implement `get_directive_schema()`
  on the `SkillProvider` subclass
- **Standalone harnesses**: create a module under `providers/skills/`
  and call `register_directives()` at module load
- **Core directives**: only orchestrator-level keys
  (board_selector, harness, fleet, etc.) live in the framework

See `docs/adding-a-harness.md` for details.

## Token efficiency

Tool results accumulate in conversation history and are re-sent
with every LLM call. Trim aggressively:

- **Strip unused fields** from tool responses.
- **Summarize large outputs** on success; keep full output on failure.
- **Use on-demand tools** instead of returning everything upfront.
- **Handle predictable errors in code** (e.g., stale SSH keys)
  so the LLM never wastes iterations on them.
- **Scope prompts** to the current harness/board type.

## Guardrails checklist

Every place where LLM output touches real infrastructure must have
a guardrail. Existing examples to follow:

- Run-file schema validation before benchmark execution
- Hostname-to-IP resolution (FQDNs cause container timeouts)
- SSH key comment conventions (harness key cleaners)
- Run-file tamper detection between generate and execute
- Platform contract checks before install attempts
- PID lock files against duplicate orchestrators
- `submit_*` structured tool calls as the mandatory agent output
  format (never parse free-text for structured results)
- Jumpstarter board selector passthrough (code overrides LLM
  selector substitution with directive's `board_selector`)
- Jumpstarter IP validation (platform agent rejects non-IP
  results from `tcp.address()`)
- Jumpstarter deterministic provisioning (platform agent runs
  flash/boot/verify via Python SDK — no LLM reasoning on the
  provisioning steps themselves, only on what to provision)
- Field ownership enforcement (`assigned_hardware_ips` is written
  by the resource agent and platform agent only — provisioning
  reads it but never writes it)
- Host identity enforcement (when `required_hosts` entries carry
  `host`, handoff validation requires each identity to appear
  verbatim in `assigned_hardware_ips` — protects against
  resource-agent substitution or normalization)
