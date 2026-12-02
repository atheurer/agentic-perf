# Design rules

Guidance for building features that fit the architecture: where knowledge
belongs, how directives are normalized, how to keep agent context small,
and which guardrails exist. The principles are summarized in
[`AGENTS.md`](../AGENTS.md); the rationale is in
[design-philosophy.md](design-philosophy.md).

## Scope: core versus modular

Core gets only what every deployment needs. Behavior that belongs to one
harness, provider, board, or organization lives in the module that owns it, so a
second user with different hardware, a different provider, or a different lab
needs a new entry, not an edit to shared code.

**Ask before adding behavior:**

1. Who else needs this? If the honest answer is "only the case in front of me",
   it is data, configuration, or a private skill, not shared code.
2. Can it be a table, a directive, or a skill document instead of a branch?
3. What is the smallest hook core needs so the owner of the behavior can supply
   it?
4. Would a harness or provider I have not seen need to change this file? If so,
   the knowledge is in the wrong layer.

**Hardware- or domain-specific behavior is legitimate in the module that owns
that domain.** A boot-time harness may know boards. The test is placement and
shape: keep it in the owning harness or provider, and when a second variant
appears make it a table or data entry rather than another branch in shared code.

**Modular does not mean speculative.** Build the seam a second user would need
and stop there; do not add a framework for cases nobody has.

| Adding | Home | Guide |
|---|---|---|
| A benchmark harness | `providers/skills/<name>.py` and `skills/<name>/` | [adding-a-harness.md](adding-a-harness.md) |
| Directive keys for a harness | `register_directives()` in the harness module | [adding-a-harness.md](adding-a-harness.md#directive-schema) |
| A resource provider | `providers/resource/<name>.py`, a `ResourceProvider` known to `ResourceProviderRegistry` | |
| Text only one provider needs | `agents/<agent>/prompts/<provider>.md` | |
| An image build backend | `providers/image_build/`, an `ImageBuildProvider` | |
| An LLM backend | `providers/llm/`, an `LLMProvider` created by `create_llm_provider` | |
| An alert or webhook source | `state_store/webhooks/<source>.py` translator | [webhook-ingestion.md](webhook-ingestion.md#adding-a-new-translator) |
| Organization-specific skills or settings | `~/.agentic-perf/private-skills/` | Knowledge layering, below |

**Catch it early** with [`scripts/scope-check.py`](development.md#scope-check). A
finding is a question, not a verdict: if the coupling is deliberate, record why
with `scope-ok: <reason>`.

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
- Host identity enforcement (triage selects `host_ref` from a code-built
  candidate table; code resolves it to `host` and records `host_bindings`,
  and handoff validation compares the resolved identity against
  `assigned_hardware_ips` — protects against retyping, substitution, or
  normalization)
