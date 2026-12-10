# Configuration Reference

All configuration lives in `~/.agentic-perf/config.json`. Every field is
optional — sensible defaults are used when a field is absent.

The config path can be changed by setting the `AGENTIC_PERF_HOME`
environment variable (defaults to `~/.agentic-perf`).

The state store validates configuration before initializing its persistence
lock, authentication, or writable backends. A malformed or unreadable existing
file prevents startup. JSON syntax errors report the config path, parse reason,
line, and column in the startup log without printing the file contents. The
health endpoint and dashboard are unavailable until startup succeeds; fix the
configuration and restart the service. An absent file uses secure defaults,
including required bearer authentication and disabled anonymous reads.

The config root and `auth` section must be JSON objects. `auth.multi_user` and
`auth.anonymous_read` must be JSON booleans, and `auth.token_ttl_days` must be a
non-negative integer.

`scripts/start-bg.sh restart` validates the complete application and runtime
configuration before stopping healthy services. A malformed file or invalid
state-store/orchestrator startup setting therefore leaves the running services
untouched.

### Live config updates

The orchestrator re-reads `config.json` at each agent dispatch.
Changes to the following fields take effect on the next dispatch
without a restart:

- `llm.*` (provider, model, backend, region, API-key secret reference,
  timeout, max_tokens, reasoning_effort)
- `agent_models.*` (per-agent LLM overrides)
- `agent_iterations.*` and `global_max_iterations`
- `agent_task_timeout`

Other service fields (poll_interval, legacy skills/repo-cache, secrets/vault,
telemetry, budget, max_concurrent_agents, introspection) require a restart.
Organization gateway workers read their binding when constructing a provider;
source content updates affect new tickets, while existing ticket pins persist.

If `config.json` is malformed or unreadable at dispatch time, the
orchestrator logs a warning and continues with the last successfully
loaded configuration.

## Content moderation

The `moderation` section controls the built-in, default-enabled deterministic
HAP filter. It must be a JSON object and `moderation.enabled` must be a JSON
boolean:

```json
{
  "moderation": {
    "enabled": true
  }
}
```

The application layer checks chat input, user-role LLM messages, model text,
and tool-call string payloads. It fails closed on moderator or audit errors.
Explicitly disabling it logs a startup warning and appears in redacted
diagnostics, but does not modify provider-native safety. See
[content moderation](content-moderation.md) for the audit schema, provider
differences, and limitations.

### Inspecting the running configuration

Use `python3 cli.py config show` to print a redacted, machine-readable JSON
snapshot. When the orchestrator is running, this reports its persisted startup
configuration rather than the caller's shell environment, including the
effective private-skills and secrets paths, allowlisted legacy harness policy
values, and configured organization sources. Gateway diagnostics show a local
repository path or the Git host/ref/auth method, discovery status, discovered
subject names/count when available, and explicit binding metadata without
loading documents or service configuration. Git discovery is offline in this
command and reports `not_checked` until a worker initializes the source.
Discovery does not describe a ticket's pinned revision. Unreadable sources
produce discovery errors, not a successfully empty subject list.
Organization documents and settings
are pinned for the ticket lifetime; new tickets load updated source content on
first use. Legacy private skill files remain cached until restart. Credentials,
tokens, organization settings, and private document contents are never included.

## Organization skill gateway

For an end-to-end package, source setup, and ticket verification example, follow
the [context gateway how-to](context-gateway-howto.md).

An administrator can configure one organization source or a named list of
sources maintained by different teams. Subjects are discovered by layout across
all repositories, so adding a package or service configuration does not require
a per-subject location entry. The first integrated harness subject is
`harness/crucible`. Use Git URLs for shared organization repositories; local
paths remain supported for development.

```json
{
  "skill_gateway": {
    "organization": {
      "sources": [
        {
          "id": "crucible",
          "kind": "git",
          "url": "ssh://git@git.example.com/performance/crucible-skills.git",
          "ref": "main"
        },
        {
          "id": "zathras",
          "kind": "git",
          "url": "ssh://git@git.example.com/performance/zathras-skills.git",
          "ref": "main"
        }
      ]
    }
  }
}
```

For HTTPS token authentication, add an `auth` object with `kind: "https-token"`,
an optional Git username, and a `secret_ref` managed by the existing secrets
provider. For example, use `auth: {"kind":"https-token","username":"oauth2",
"secret_ref":"organization/agentic-perf-skills-read-token"}`. The token itself
must not appear in the URL or config. SSH uses the service account's existing
OpenSSH identity/agent and known-hosts configuration with strict host-key
checking; an organization-managed SSH key can instead use
`auth: {"kind":"ssh-key-secret","secret_ref":"..."}`. HTTPS, `ssh://`,
and standard `user@host:path` SSH clone URLs are accepted. HTTPS URL credentials,
query strings, and fragments are rejected. A private-key secret must be usable
non-interactively; passphrase-protected keys can use the existing SSH agent.

For an anonymously readable token file stored in GitLab, `secret_ref` may use a
`git-secret+https://gitlab.example.com/group/repo.git?ref=branch&path=relative/file`
pointer. It reads one file through the GitLab API v4 at the host root, over
verified HTTPS, with no SSH, Git, or `.netrc` credentials. Non-GitLab hosts and
GitLab URL-prefix installations are unsupported. See
[HTTPS Git file references](secrets.md#https-git-file-references) for limits
and error handling.

The host of a `git-secret+https` reference must be permitted by this
installation: set `git_secret_hosts` in the configuration file or the
`AGENTIC_PERF_GIT_SECRET_HOSTS` environment variable (see
[secrets](secrets.md)), where the environment variable wins and an empty value
permits no hosts. No hosts are permitted by default.

Each named Git source refreshes its configured branch when a ticket first
requests a provider, before its agent starts. A service-only, ticket-specific
pin stores a digest of the organization source configuration and the resolved
Git commits. All later phases and MCP servers for that ticket reuse the same
immutable commit checkout, even while another ticket refreshes the shared
mirror. Git authentication is not needed again to use an already-pinned
checkout. A changed source configuration during an active ticket fails closed;
new tickets can load the updated configuration and branch revision.
`config show` reports each configured host, ref, and auth method, but
does not connect or expose the full URL or secret reference; discovery is marked
`not_checked` until a worker initializes the source. Git content is cached under
service storage, outside ticket workspaces, with restricted directory
permissions and independent of the mutable mirror. For path sources, the root
must be absolute and accessible to workers. The repository layout is:

```text
skills/<namespace>/<name>/SKILL.md
skills/<namespace>/<name>/skill.json
service-config/<namespace>/<name>.json
```

Discovery combines document-package descriptors and service-configuration file
names. Subjects can have documents only, configuration only, or both. A document
package needs a standard `SKILL.md` and an explicit `skill.json` Markdown export
manifest; its declared subject must match the directory layout. Metadata
discovery does not read those files; content validation happens before use.

Only manifest-listed package documents are served. The service-config tree is
physically outside those packages and is never exposed as skill files.
Configured organization settings
are canonical and are not overlaid with legacy private JSON or harness defaults.
Documents-only discovered subjects have no organization service settings;
current harness tools retain their existing defaults and legacy runtime settings
when no organization runtime configuration is bound. Configuration-only
subjects provide service settings without organization document entrypoints.
Approved model-facing configuration views require a registered projection
schema; this release supplies one for `harness/crucible`. Unconfigured subjects
retain the existing legacy behavior.

The optional `organization.subjects` map supports explicit exceptions through
`source`, `service_config`, `source_id`, `required`, and `legacy_config`. Omitted
fields inherit the discovered binding. For example, `{"required": false}`
changes only that subject's policy; the repository's `organization.required`
defaults to `true`. Explicit paths override the corresponding discovered paths.
When multiple sources contain a subject, a path or runtime-config override must
name the affected `source_id`. An explicit `source: null` or
`service_config: null` removes that counterpart; at least one must remain.

For a temporary documents-only migration, `legacy_config: true` removes the
discovered service configuration and selects legacy settings. Supplying both
a non-null explicit service configuration and `legacy_config: true` is invalid. Legacy
runtime settings are not pinned together with documents. There is no implicit
merge of settings values from different configuration sources.

A missing, unreadable, invalid, empty, or unauthenticated configured repository
is an explicit discovery error. A required unavailable subject prevents affected
actions.
Organization documents and configuration are copied into ticket-owned snapshots
under the service-only `skill-snapshots/` directory on first subject use. Git
content comes from the ticket's pinned commit. Local path sources are captured
on first subject use, so administrators should not edit those paths during an
active ticket. The orchestrator removes ticket-owned pins and content snapshots
after observing closure, including tickets closed while idle. Shared immutable
Git checkouts remain available for concurrent tickets and reuse. New tickets
see source updates.

### Multiple-source overlap and HITL

The gateway preserves all applicable documents from named sources and identifies
exact duplicates by content digest. If two sources publish the same document
path with different content, bootstrap returns both source ids, paths, and
digests as a potential conflict. It does not pick a winner by list order or
claim to detect every semantic conflict. Ticket guidance can help the agent
decide which material applies; verified software facts and mandatory org policy
remain authoritative for their scope. When a material conflict remains
unresolved, the agent asks for human guidance through HITL and names the sources
and documents in question. Different service configurations for the same
subject are a hard configuration conflict: they are not merged or exposed to the
model, and runtime consumers stop until an administrator selects one.
Removing a previously pinned subject's binding reports unavailable instead of
falling back to legacy settings. No refresh command is implemented.

Gateway workers read the administrator binding when they construct their
provider. This binding is instance configuration; it is not a ticket directive
or a user identity. User-scoped packages remain a future extension. See the
[package and retrieval design](design-skill-gateway.md).

## Minimal Example

```json
{
    "llm": {
        "provider": "claude",
        "model": "claude-sonnet-4-6"
    }
}
```

## Full Example

```json
{
    "llm": {
        "provider": "claude",
        "model": "claude-sonnet-4-6",
        "backend": "vertex",
        "project_id": "my-gcp-project",
        "region": "us-east5",
        "base_url": null,
        "api": "chat_completions",
        "gemini_api_key": null,
        "timeout": 120,
        "reasoning_effort": "medium",
        "max_tokens": 8000
    },
    "agent_models": {
        "review": {
            "reasoning_effort": "high"
        },
        "introspection": {
            "model": "claude-haiku-4-5"
        }
    },
    "state_store": {
        "url": "http://localhost:8090",
        "port": 8090
    },
    "orchestrator_lease": {
        "ttl_seconds": 30,
        "renew_interval": 10,
        "max_attempts": 12,
        "drain_timeout_seconds": 20,
        "recovery_delay_seconds": 5
    },
    "trace": {
        "ingestion": {
            "workers": 2,
            "queue_size": 8
        },
        "query": {
            "workers": 2,
            "queue_size": 8,
            "max_rss_mb": 4096
        }
    },
    "poll_interval": 3.0,
    "jumpstarter_lease_sweep_interval_seconds": 60,
    "ssh_key": "~/.ssh/id_ed25519",
    "crucible_home": "/opt/crucible",
    "zathras_home": "/opt/zathras",
    "harness_repos": {
        "my-harness": "https://github.com/org/my-harness.git"
    },
    "agent_task_timeout": 0,
    "stale_task_timeout": 3600,
    "max_concurrent_agents": 8,
    "global_max_iterations": 100,
    "skip_teardown": false,
    "instance_name": "my-agentic-perf",
    "tool_rate_limit": {
        "min_interval_sec": 0
    },
    "tool_spill_threshold": 4096,
    "llm_budget": {
        "session_cost_usd": 50.00,
        "default_ticket_budget": {
            "max_tokens": 200000,
            "max_cost_usd": 5.00,
            "warn_pct": 80
        }
    },
    "context_guard": {
        "enabled": true,
        "warn_pct": 60,
        "pause_pct": 80
    },
    "introspection": {
        "enabled": false
    },
    "telemetry": {
        "enabled": true,
        "otlp_endpoint": "http://localhost:4317"
    }
}
```

---

## Field Reference

### `llm` — Global LLM Provider

Configures the default LLM provider used by all agents unless
overridden by `agent_models`.

| Field | Type | Default | Env override | Description |
|---|---|---|---|---|
| `provider` | string | `"mock"` | `LLM_PROVIDER` | Provider name (see [Supported Providers](#supported-providers)) |
| `model` | string | `""` | `LLM_MODEL` | Model identifier. Set this for reproducible non-mock operation; an empty value causes the provider factory fallback to be used, and the orchestrator logs a warning. |
| `backend` | string | — | `LLM_BACKEND` | `"vertex"` for Vertex AI, `"direct"` for direct API |
| `project_id` | string | — | `ANTHROPIC_VERTEX_PROJECT_ID` | GCP project ID (Vertex AI backends) |
| `region` | string | — | `CLOUD_ML_REGION` | Cloud region (Vertex AI backends) |
| `base_url` | string | — | `OPENAI_BASE_URL` | Base URL for OpenAI-compatible endpoints |
| `api` | string | `"chat_completions"` | `OPENAI_API` | OpenAI API mode: `"chat_completions"` or `"responses"`. Applies only to the `openai` provider. |
| `gemini_api_key` | string | — | `GOOGLE_API_KEY` or `GEMINI_API_KEY` | API key for Gemini provider |
| `api_key_secret` | string | — | — | Secret path resolved through the configured secrets provider for agents using the global provider |
| `timeout` | float | `120` | `LLM_TIMEOUT` | Per-request timeout in seconds. `0` disables. |
| `model_timeouts` | object | `{}` | — | Overrides for built-in request-timeout defaults, keyed by exact model ID. `0` disables the timeout for that model. |
| `max_tokens` | int | `8000` | `LLM_MAX_TOKENS` | Maximum output-token budget per completion. Reasoning tokens share this budget where supported. |
| `reasoning_effort` | string | — | `LLM_REASONING_EFFORT` | Global reasoning effort level: `"low"`, `"medium"`, `"high"`. Provider-specific values also accepted (e.g. Claude's `"xhigh"`/`"max"`, Gemini's `"minimal"`). Startup validation probes each model with its configured effort; an incompatible combination (e.g. `reasoning_effort` on a model without extended thinking) logs an error naming the affected agents. |

#### Supported Providers

| Provider value | LLM service | Factory fallback when model is empty |
|---|---|---|
| `"claude"` or `"anthropic"` | Anthropic Claude (direct or Vertex AI) | `claude-haiku-4-5` |
| `"gemini"` or `"google"` | Google Gemini (direct or Vertex AI) | `gemini-2.5-flash` |
| `"openai"` | OpenAI-compatible API (OpenAI, Azure, vLLM, Ollama, etc.) | `gpt-4o` |
| `"mock"` | Canned responses for testing (no API key needed) | — |

#### Authentication

| Provider | How to authenticate |
|---|---|
| Claude (direct) | Set `ANTHROPIC_API_KEY` env var or configure `llm.api_key_secret` |
| Claude (Vertex) | Install the `vertex` extra, run `gcloud auth application-default login`, and set `project_id` and `region` |
| Gemini (direct) | Set `GOOGLE_API_KEY` or `GEMINI_API_KEY` env var, configure `llm.gemini_api_key`, or configure `llm.api_key_secret` |
| Gemini (Vertex) | Install the `vertex` extra, run `gcloud auth application-default login`, and set `project_id` and `region` (or `GOOGLE_CLOUD_PROJECT`/`GOOGLE_CLOUD_LOCATION`) |
| OpenAI | Set `OPENAI_API_KEY` env var or configure `llm.api_key_secret` |

`api_key_secret` names a secret path, not a credential value. The path is
resolved through the same secrets provider used by the agent (including the
local files, vault, and per-user cascade when configured). A global reference
applies only to agents using the global `llm.provider`. Set
`agent_models.<agent_type>.api_key_secret` when an agent uses a different
provider or needs its own credential. If an agent overrides the provider,
the global reference is not carried over automatically.

An explicitly configured secret reference takes precedence over the provider's
environment variable. If that reference cannot be resolved or is empty, the
agent fails with a clear error instead of falling back to an environment key.
Without a reference, existing environment-variable behavior remains in place.
For example, a mixed-provider configuration can use:

```json
{
    "llm": {
        "provider": "openai",
        "model": "gpt-4o-mini",
        "api_key_secret": "openai/api-key"
    },
    "agent_models": {
        "review": {
            "provider": "claude",
            "model": "claude-sonnet-4-5",
            "api_key_secret": "anthropic/api-key"
        }
    }
}
```

The OpenAI provider uses `max_completion_tokens` for GPT-5 and o-series
models, which reject the legacy `max_tokens` parameter. Older
OpenAI-compatible endpoints continue to receive `max_tokens`.

The audited GPT-6-and-newer model IDs, native context windows, and token rates
are listed in the [OpenAI GPT-6+ model inventory](openai-model-inventory.md).
Agentic-perf uses those native windows for context guardrails; do not rely on
the 128K unknown-model fallback for a documented GPT-6 model.

Install provider SDKs only when needed: `pip install -e ".[openai]"` for
OpenAI-compatible providers, `pip install -e ".[gemini]"` for Gemini, and
`pip install -e ".[vertex]"` for Vertex support. The base installation includes
the Anthropic SDK. Set `llm.api` or `OPENAI_API` to `responses` to select the
OpenAI Responses API; the default is `chat_completions`. Responses uses
`max_output_tokens` internally.

#### EnMaaS gateway

Red Hat Engineering's EnMaaS gateway exposes an OpenAI-compatible API for
supported hosted and commercial models. Use the existing `openai` provider and
install its SDK with `pip install -e ".[openai]"`. For example, merge this
section into `~/.agentic-perf/config.json`:

```json
{
    "llm": {
        "provider": "openai",
        "model": "rits/deepseek-ai/DeepSeek-V4.1-Flash-1017",
        "base_url": "https://api.enmaas.devshift.net/v1",
        "api": "chat_completions",
        "api_key_secret": "enmaas/api-key"
    }
}
```

Store the gateway key under the configured secrets provider at the referenced
path; `api_key_secret` contains a reference, not the key itself. Alternatively,
omit it and set `OPENAI_API_KEY` to the EnMaaS key. An explicit secret
reference takes precedence over `OPENAI_API_KEY`. `OPENAI_BASE_URL` and
`OPENAI_API`, if set, override `base_url` and `api`; `LLM_PROVIDER` and
`LLM_MODEL` override `provider` and `model`.

The example selects Chat Completions. Set `api` to `responses` for a gateway
model that supports the Responses API. Select an exact EnMaaS model ID, such as
`rits/zai-org/glm-5-3` or `rits/deepseek-ai/DeepSeek-V4.1-Flash-1017`; the
gateway model catalog may omit models that are available to your credential.
Supported APIs, tool capabilities, context windows, and output limits vary by
model. In particular, hosted vLLM models do not execute built-in hosted tools,
and Responses custom tools using a grammar format are rejected. Consult the
[EnMaaS guide](https://source.redhat.com/departments/products_and_global_engineering/workload_management/enmaas)
for current model availability and limits.

The bundled cost estimates use zero token prices for the hosted GLM 5.3 and
DeepSeek V4.1 Flash gateway IDs while they are available at no usage cost.
Administrators can supply their own `pricing.yaml` when rates change.

---

### `agent_models` — Per-Agent LLM Overrides

Override the LLM provider and model for specific agent types. This
lets you run different agents on different models — for example, a
cheaper model for introspection.

`llm.model` is the default for **all** agents. Use `agent_models`
only when you want a specific agent to use a different model.

```json
{
    "agent_models": {
        "introspection": {
            "model": "claude-haiku-4-5"
        },
        "review": {
            "reasoning_effort": "high"
        }
    }
}
```

**Resolution order:**
1. `agent_models.<agent_type>` — per-agent override
2. `llm.*` — global default

Each override object supports `provider`, `model`, `api`, `api_key_secret`,
`reasoning_effort`, `max_tokens`, and `timeout` keys. The `api` key is honored
both at startup validation and at runtime when the override selects the `openai`
provider. A per-agent
`reasoning_effort` is probed at startup alongside the model; if the model
does not support it, the log names the affected agent(s) and suggests
removing `reasoning_effort` or switching models.

Timeouts are resolved in order: ticket `llm_override.timeout`, agent
`agent_models.<type>.timeout`, configured `llm.model_timeouts` for the selected
model, the built-in model default, then global `llm.timeout`. The exact EnMaaS
model `rits/zai-org/glm-5-3` has a built-in 600-second default. An administrator
can override it in `config.json`:

```json
{
    "llm": {
        "timeout": 120,
        "model_timeouts": {
            "rits/zai-org/glm-5-3": 900
        }
    }
}
```

An agent may set its own `timeout` beside its model to override that model's
default. Values are per-request seconds; `0` disables the timeout. Invalid
model and agent timeouts are ignored with a warning. The startup model probe
retains its separate 10-second limit.

> **Breaking change:** `agent_models.default` and built-in per-agent
> model overrides have been removed. All agents now use `llm.model`
> unless explicitly overridden via `agent_models.<type>`.  If your
> config relied on `agent_models.default` or on built-in model
> assignments (e.g., triage defaulting to Sonnet), set `llm.model`
> to your desired default model.

#### Capability Defaults

Some agents have built-in output budget defaults that are always
applied (these do NOT override model or provider):

| Agent type | Capability | Value |
|---|---|---|
| `review` | `max_tokens` | `32000` |

#### Agent Type Names

These are the agent types that can be used as keys in `agent_models`:

| Agent type | Ticket status | Description |
|---|---|---|
| `triage` | `triage_pending` | Classifies and routes incoming requests |
| `resource_create` | `awaiting_hardware` | Acquires hardware resources |
| `provisioning` | `awaiting_provision` | Installs benchmark tooling |
| `benchmark` | `executing_benchmark` | Runs the benchmark |
| `review` | `awaiting_review` | Analyzes benchmark results |
| `resource_teardown` | `awaiting_teardown` | Releases hardware resources |
| `retrospective` | `retrospective_pending` | Post-mortem analysis |
| `introspection` | *(out-of-band)* | Continuous ticket observer |
| `gathering_context` | `gathering_context` | Collects investigation data |
| `planning_investigation` | `planning_investigation` | Plans investigation steps |
| `evaluating_convergence` | `evaluating_convergence` | Checks if investigation is complete |
| `synthesizing_results` | `synthesizing_results` | Produces final investigation report |

#### Per-Ticket Runtime Override

Individual tickets can override the LLM at runtime via
`custom_fields.llm_override`:

```json
{
    "llm_override": {
        "provider": "anthropic",
        "model": "claude-opus-4-8",
        "reasoning_effort": "high",
        "timeout": 300
    }
}
```

Supported fields:

| Field | Type | Description |
|---|---|---|
| `provider` | string | LLM provider name (e.g. `anthropic`, `openai`) |
| `model` | string | Model identifier |
| `api` | string | API base URL |
| `reasoning_effort` | string | Thinking level (`low`, `medium`, `high`) |
| `max_tokens` | int | Maximum output tokens |
| `timeout` | float | LLM call timeout in seconds (0 = no timeout) |

When `timeout` is omitted, the per-agent timeout, selected-model timeout, or
global `llm.timeout` applies in that order. When the entire `llm_override`
block is omitted, the per-agent model configuration applies normally.

This override is cleared after the agent completes.

---

### `agent_iterations` — Per-Agent Iteration Limits

Override the maximum LLM iterations for specific agent types. This
lets you tune iteration budgets without changing code — for example,
raising the review agent's budget for complex analyses or lowering
provisioning's budget for quick tasks.

```json
{
    "agent_iterations": {
        "review": 75,
        "benchmark": 40,
        "provisioning": 30
    }
}
```

**Resolution order** (first match wins):
1. `agent_iterations.<agent_type>` — explicit per-agent config
2. `agent_iterations.default` — explicit catch-all
3. Built-in agent defaults (see table below)
4. Agent constructor default (20)

A value of **0 means unlimited** — termination is then driven by
convergence gates, cost guardrails, or HITL intervention rather
than an arbitrary count. Use `is not None` semantics internally
so 0 is treated as a valid value, not as missing.

#### Built-in Agent Defaults

These apply when no `agent_iterations` configuration is present:

| Agent type | Default iterations | Rationale |
|---|---|---|
| `review` | 50 | Heavy analysis with multi-metric interpretation |
| `platform` | 10 | Deterministic SDK-driven provisioning |
| `evaluating_convergence` | 0 (unlimited) | Convergence gates handle termination |
| `analyze` | 0 (unlimited) | Investigation depth varies by ticket |
| *(all others)* | 20 | Base default from `AgentBase` |

#### `global_max_iterations` — Ticket-Wide Ceiling

A hard ceiling on total LLM iterations across all agents for a
single ticket. Prevents runaway tickets from consuming unbounded
resources.

| Field | Type | Default | Env override |
|---|---|---|---|
| `global_max_iterations` | int | `100` | `GLOBAL_MAX_ITERATIONS` |

Individual tickets can override this via
`custom_fields.global_max_iterations_override`, an absolute ticket ceiling.
Human guidance and fleet iterations do not reset the global usage counter.
An explicit iteration extension increases this ceiling by the same amount as
its target agent's allowance. A zero ceiling remains unlimited.

#### Per-Ticket Runtime Extensions

Grant additional iterations to the agent currently handling a ticket using
`agentic-perf reply PERF-123 "/extend-iterations 30"` or
`agentic-perf reply PERF-123 "Continue" --max-iterations 30`.
Each command atomically adds 30 to that agent's absolute ceiling and 30 to
the ticket's global ceiling. A normal guidance reply changes neither ceiling
nor usage counter. For a paused ticket the target is its previous status.

For example, with agent defaults of 20 and a global default of 100:

| Explicit grant | Agent A ceiling | Agent B ceiling | Global ceiling |
|---|---:|---:|---:|
| A +30 | 50 | 20 | 130 |
| A +20 | 70 | 20 | 150 |
| B +10 | 70 | 30 | 160 |

Previously consumed iterations stay counted. Dispatches, retries, and process
restarts never grant more work. An agent already waiting for an inline human
reply observes the new ceilings when that same invocation resumes. Configured
unlimited agent limits remain unlimited after positive grants; a finite global
limit still increases. `reply --max-iterations 0` makes only the current agent
unlimited without increasing or disabling the global limit. The CLI pins both
positive and unlimited operations to the agent from the fetched ticket, so an
intervening phase change cannot credit another agent. Iteration flags also
apply to valid model switches and single approval replies before resume.

API clients should use the additive operation with a unique request ID:

```bash
curl -X POST .../api/v1/tickets/PERF-123/iteration-extensions \
  -H 'Content-Type: application/json' \
  -d '{"additional_iterations": 30, "request_id": "operator-grant-001"}'
```

Retry the same request ID and amount after an ambiguous response. The stored
receipt prevents duplicate credit, including after the ticket changes agents.
An optional `agent_type` (for example, `benchmark` or `review`) targets another
agent explicitly. Reusing an ID with a different amount or explicit target is
rejected. The store owns `custom_fields.iteration_budget`, whose per-agent
absolute ceilings and request receipts cannot be replaced through field edits.
An API amount of zero only materializes a pending legacy allowance by default.
To make the selected agent unlimited explicitly, send an amount of zero with
`make_unlimited: true`; this never increases or disables the global cap. The
request receipt binds this mode too. An amount greater than zero cannot be
combined with `make_unlimited`.

For compatibility, `PATCH fields.max_iterations_override` remains accepted as
a **cumulative grant total**. Setting it from 30 to 50 grants only the additional
20 to the current agent and the global ceiling; retrying 50 adds nothing.
It tracks additions across all agents, and decreases are rejected. Setting
zero retains the legacy per-agent unlimited control while preserving the
cumulative marker. New additive API grants also increase this marker, so old
clients can read it and add the next extension. The marker survives successful
dispatch and human pauses. A pre-upgrade pending scalar is migrated once into
durable agent/global ceilings before the agent runs. A single legacy PATCH
cannot combine a non-null `max_iterations_override` with an absolute
`global_max_iterations_override`; use separate operations so the computed
extension cannot be silently overwritten.

New LLM request events carry the dispatch agent type, matching the identity
used by per-agent ceilings (including resource creation versus teardown).
Older events use their status trail when available; logs without phase
evidence conservatively retain the prior shared-agent-name accounting.

#### Migration Note

The `jumpstarter_images.provisioning_max_iterations` config key is
superseded by `agent_iterations.provisioning`. The built-in default
for provisioning (30) matches the previous jumpstarter default.

---

### `state_store` — State Store Connection

| Field | Type | Default | Env override | Description |
|---|---|---|---|---|
| `url` | string | `"http://localhost:8090"` | `STATE_STORE_URL` | State store base URL |
| `port` | int | `8090` | `STORE_PORT` | Port for the state store server |

---

### `trace` — Trace Capacity

Trace query and export work runs on a dedicated bounded executor. The state
store also reserves a separate ingestion executor plus a control executor for
health and orchestrator lease operations, so an exhausted query or ingestion
worker pool cannot consume the workers needed to keep the control plane alive.

| Field | Type | Default | Env override | Description |
|---|---|---|---|---|
| `query.workers` | int | `2` | — | Maximum concurrent trace query/export workers. These workers do not run health, ingestion-audit, or lease-renewal work. Values above 64 are rejected at startup. |
| `query.queue_size` | int | `8` | `TRACE_QUERY_MAX_QUEUE` | Maximum trace query/export requests waiting behind active workers. When the bounded worker-plus-queue capacity is full, new requests return an audited HTTP 503 instead of growing an unbounded executor queue. Values above 1024 are rejected at startup. |
| `query.max_rss_mb` | int | `4096` | `TRACE_QUERY_MAX_RSS_MB` | Resident-memory threshold for admitting new trace queries. At or above the limit, query/export requests return an audited HTTP 503 instead of increasing pressure on the store. |
| `ingestion.workers` | int | `2` | — | Maximum concurrent single-event and batch trace ingestion workers. These workers do not run query/export, health, audit, or lease work. Values above 64 are rejected at startup. |
| `ingestion.queue_size` | int | `8` | `TRACE_INGESTION_MAX_QUEUE` | Maximum trace ingestion requests or individual batch events waiting behind active workers. At capacity, single events return an audited HTTP 503 and batch events receive per-event HTTP 503 acknowledgements. Values above 1024 are rejected at startup. |

Single-event and batch trace ingestion requests are limited to 8 MiB and 1024
ASGI receive messages before FastAPI parses the body. The middleware aggregates
request chunks into one bounded replay message. Oversized bodies or chunk counts
receive HTTP 413 and increment the `ingestion_body_rejections` counter in the
health response's `trace` section.

The middleware authenticates trace ingestion before reading a request body and
admits at most eight concurrent body buffers. Additional concurrent requests
receive HTTP 503 before any body bytes are buffered, bounding aggregate
middleware memory to 64 MiB.

`STATE_STORE_CONTROL_WORKERS` controls the separate reserved executor and
defaults to `2`. It is an environment-only setting. Raise it only when the state
store can sustain additional concurrent control operations; lower it when
memory or database contention requires stricter admission. Control work has no
additional queue beyond these workers; a saturated control executor returns
HTTP 503 instead of building an unbounded backlog. Values above 64 are rejected
at startup.

`STATE_STORE_LEASE_WORKERS` controls an additional executor reserved for
orchestrator lease inspect/acquire/renew/release operations and defaults to `1`.
Health and ordinary control reads cannot consume these lease workers. Lease
work also has no additional queue beyond its workers, so a saturated lease
executor returns HTTP 503 rather than delaying lease renewal behind stale work.
Values above 64 are rejected at startup.

Terminal trace query/export audits use their own bounded executor so they cannot
consume query, health, or lease workers. Query and export responses reserve an
audit admission slot before delivery. If no slot is available, the state store
attempts one strict write on a separate one-worker executor with a zero-length
queue. A successful fallback is still followed by HTTP 503, because the response
was not admitted to the normal audit path; if that fallback is also full, the
request fails closed with HTTP 503. This backpressure increments
`audit_queue_fallbacks` in the health response's `trace` section. Audit write
failures for denied and cancelled requests are logged without replacing the
original 401, 422, or 429 response or the cancellation.
Query and export response delivery is additionally bounded to 5 seconds. A
timeout before response start returns HTTP 503; after response start, the
connection is closed and the failed response is audited because ASGI cannot
replace headers already sent to the client.

Query cancellation is checked while waiting for the trace-store lock, while
streaming rows from SQLite, and during response serialization. Disconnected
clients therefore stop occupying the query executor instead of leaving the
store to finish abandoned work.

Connected queries also have a bounded SQLite execution budget shared across
direct and causal scans. A query that would exceed that budget fails as too
broad instead of scanning indefinitely behind a connected client.

Export payload verification runs only when payloads are included. References
are deduplicated by ticket and digest, and each export is limited to 8 MiB of
aggregate verification reads so a large event page cannot trigger unbounded
payload I/O.

State-store shutdown stops accepting executor submissions, cancels queued work,
and waits up to five seconds for running workers. If a blocked worker remains,
the shared stores and process lock stay open for the service supervisor's forced
termination path instead of being closed underneath live code.

---

### `orchestrator_lease` — Leader Lease and Recovery

| Field | Type | Default | Env override | Description |
|---|---|---|---|---|
| `ttl_seconds` | float | `30` | `ORCHESTRATOR_LEASE_TTL_SECONDS` | Leader lease duration. |
| `renew_interval` | float | `ttl_seconds / 3` | `ORCHESTRATOR_LEASE_RENEW_INTERVAL` | Normal renewal cadence. Renewal runs on a dedicated thread so application-loop stalls cannot starve it. |
| `max_attempts` | int | `12` | `ORCHESTRATOR_LEASE_MAX_ATTEMPTS` | Initial and recovery acquisition attempts. |
| `drain_timeout_seconds` | float | `20` | `ORCHESTRATOR_LEASE_DRAIN_TIMEOUT_SECONDS` | Upper bound for active agents to finish their current work after lease loss before remaining tasks are cancelled. The effective interval is shortened to remain inside the last confirmed lease, reserving 250 ms for forced termination when cleanup cannot finish. |
| `recovery_delay_seconds` | float | `5` | `ORCHESTRATOR_LEASE_RECOVERY_DELAY_SECONDS` | Delay before the process drains the old dispatcher and attempts to re-acquire the leader lease. The launcher supervisor remains the fallback if recovery cannot complete. |

Initial acquisition retries transport failures, `408`, `425`, `429`, and HTTP
5xx responses with bounded backoff; authentication and other terminal client
errors remain fatal. Transient renewal failures are retried until the last
confirmed lease deadline. A rejected or superseded lease stops new dispatch
immediately and enters the drain/recovery path. Tickets with claims from the
prior leader are marked `interrupted`, moved to
`awaiting_customer_guidance`, and receive a
`deposed_claim_reconciliation` record before they can be dispatched again.
Closed tickets have their stale claims cleared without an invalid status
transition. Reconciliation pages scan at most 16 MiB of deferred ticket records;
when that budget is reached, the endpoint returns a resumable cursor and marks
the page for retry so the remaining records are not skipped.

---

### Background Service Supervision

`scripts/start-bg.sh start` launches a small orchestrator supervisor. The
supervisor restarts an exited orchestrator with bounded exponential backoff and
reports `crash_looping` in `start-bg.sh status` when repeated failures cross the
configured threshold. Logs are rotated at service starts and as the supervisor
log grows past its configured byte threshold, preserving a bounded history
instead of truncating the prior run.

| Variable | Default | Description |
|---|---|---|
| `START_BG_LOG_BACKUPS` | `5` | Number of rotated backups retained for state-store, orchestrator, and supervisor logs. Values above 100 are rejected at startup. |
| `START_BG_LOG_MAX_BYTES` | `1048576` | Size threshold at which the supervisor log rotates while the service runs. The current file can exceed the threshold by at most one log record. |
| `START_BG_RESTART_BACKOFF` | `2` | Initial orchestrator restart delay in seconds. |
| `START_BG_RESTART_BACKOFF_MAX` | `60` | Maximum restart delay in seconds. |
| `START_BG_RESTART_STABLE_SECONDS` | `60` | Runtime after which a restarted process is considered stable and the failure counter resets. |
| `START_BG_CRASH_LOOP_THRESHOLD` | `3` | Consecutive short-lived exits that mark the supervisor status as `crash_looping`. |
| `START_BG_ORCH_LEASE_TIMEOUT` | lease TTL + recovery delay + acquisition retry budget | Seconds the launcher allows an orchestrator to wait while acquiring the leader lease before treating startup as failed. The default includes `orchestrator_lease.ttl_seconds`, `orchestrator_lease.recovery_delay_seconds`, and the configured acquisition attempts, per-attempt request timeout, and exponential backoff. |

The supervisor state is in
`$AGENTIC_PERF_HOME/orchestrator-supervisor.status`; its log is
`$AGENTIC_PERF_HOME/logs/orchestrator-supervisor.log`. `stop` terminates the
supervisor before the orchestrator so the watchdog cannot restart a service
while an operator is stopping it.

---

### `llm_budget` — Cost Guardrails

| Field | Type | Default | Description |
|---|---|---|---|
| `session_cost_usd` | float | `0` (disabled) | Maximum USD spend per orchestrator session. When exceeded, no new agents are started (existing ones finish). |

Per-ticket budgets are set via `custom_fields.llm_budget` on
individual tickets — see [Architecture](architecture.md) for details.

#### Per-User / Per-Group Quotas (multi-user mode)

In multi-user mode, per-user and per-group quotas prevent one
user's workload from consuming the entire deployment budget.

```json
{
    "llm_budget": {
        "session_cost_usd": 50.00,
        "default_user_quota": {
            "max_cost_usd_24h": 10.00,
            "max_cost_usd_7d": 50.00,
            "max_tokens_24h": 0,
            "max_tokens_7d": 0,
            "enforce": false
        },
        "default_group_quota": {
            "max_cost_usd_24h": 50.00,
            "enforce": false
        }
    }
}
```

| Field | Type | Default | Description |
|---|---|---|---|
| `default_user_quota` | object | none | Default quota applied to users without an explicit per-user quota. |
| `default_group_quota` | object | none | Default quota applied to groups without an explicit per-group quota. |

**Quota fields** (all optional, zero = no limit):

| Field | Type | Default | Description |
|---|---|---|---|
| `max_cost_usd_24h` | float | `0` | Max LLM cost in a rolling 24-hour window. |
| `max_cost_usd_7d` | float | `0` | Max LLM cost in a rolling 7-day window. |
| `max_tokens_24h` | int | `0` | Max total tokens in a rolling 24-hour window. |
| `max_tokens_7d` | int | `0` | Max total tokens in a rolling 7-day window. |
| `enforce` | bool | `false` | When false, violations are logged and commented but never block dispatch (warn-only mode). Set true for hard enforcement. |

Per-user quotas can also be set via the API:

```bash
curl -X PUT .../api/v1/users/alice/quota \
  -d '{"max_cost_usd_24h": 10.0, "enforce": false}'
```

**Enforcement points:**

1. **Pre-dispatch** — over-quota tickets are skipped (not blocked).
   Other users' tickets continue processing.
2. **In-loop** — secondary check bounds overshoot between dispatch
   cycles.
3. **Creation-time advisory** — warns at ticket creation if the
   user is already over quota.

**Semantics:** user AND group quotas must both pass. Multi-group
uses AND semantics (all groups must be within limits). Service
accounts are exempt by default but an explicitly-set quota is
honored.

**Usage ledger:** quota accounting uses a separate daily JSONL
ledger (`~/.agentic-perf/logs/usage-ledger-YYYY-MM-DD.jsonl`),
not the per-ticket event logs. This survives ticket archival and
avoids the event scan truncation limit.

**Known limitation:** dispatch-time checks cannot stop running
agents. Overshoot is bounded by `max_concurrent_agents ×
per-ticket budget`. Introspection spend charges the ticket
creator.

**Legacy mode:** quotas are a no-op when `multi_user` is false
(`created_by` is always empty).

---

### `context_guard` — Context-Window Guardrails

Monitors per-call context token usage against the model's
context window and pauses the agent before it hits the
provider's hard limit. Without this, a context overflow
surfaces as an opaque API error, wasting the iteration.

```json
{
    "context_guard": {
        "enabled": true,
        "warn_pct": 60,
        "pause_pct": 80,
        "default_context_window": 200000
    }
}
```

| Field | Type | Default | Description |
|---|---|---|---|
| `enabled` | bool | `true` | Enable/disable the context guard globally. |
| `warn_pct` | float | `60` | Percentage of context window at which the agent receives a wrap-up warning. Set to `0` to disable. |
| `pause_pct` | float | `80` | Percentage of context window at which the agent is paused. Set to `0` to disable. |
| `default_context_window` | int | `0` | Fallback context window when the model is unknown. `0` uses the pricing.yaml fallback (128k). |

**Context window discovery:** window sizes are looked up from
`providers/cost/pricing.yaml` using the model name from the
LLM response usage. Users can also add `context_window` to
their custom `~/.agentic-perf/pricing.yaml`. If a user pricing
file lacks `context_window` for a model, the bundled default is
used (per-key fallback, not per-file).

**Per-ticket override:** individual tickets can override
`warn_pct`, `pause_pct`, and `enabled` via
`custom_fields.context_guard`:

```bash
curl -X PATCH .../api/v1/tickets/PERF-123 \
  -d '{"fields": {"context_guard": {"warn_pct": 70, "pause_pct": 90}}}'
```

**Behavior:**

- **Warn:** injects a `[SYSTEM] Context warning` message into
  the conversation (once per run). The agent can start wrapping
  up proactively.
- **Pause:** grants one grace iteration with a final-call
  message, then saves conversation state and transitions to
  `awaiting_customer_guidance`. The pause comment explicitly
  notes that raising `llm_budget` will not help — the
  conversation is too large for the model's input window.

**Check order:** context → budget → iteration. Only one grace
iteration is granted regardless of which guardrail fires first.

**Investigation agents (`max_iterations=0`):** the context
guard fires normally. This is the primary safety net for
unlimited-iteration agents that would otherwise hit the
provider's hard context limit.

---

### `chat` — Chat Assistant

The chat assistant provides a conversational interface in the
dashboard for searching tickets, creating tests, sending
interjections, and getting help.

```json
{
    "chat": {
        "enabled": true
    }
}
```

| Field | Type | Default | Description |
|---|---|---|---|
| `enabled` | bool | `false` | Enable the chat assistant in the dashboard |

The chat agent's model is configured via `agent_models.chat`,
using the same options available to all agents:

```json
{
    "agent_models": {
        "chat": {
            "model": "<model-name>",
            "max_tokens": 4096,
            "timeout": 60
        }
    }
}
```

If `agent_models.chat` is not specified, the chat agent uses
the global `llm.model` default.

**Recommendations:**

- Use a model with reliable tool-use and structured output.
  The chat agent constructs JSON tool calls, reads
  documentation, and must follow field format rules
  precisely. Smaller/cheaper models may produce malformed
  tool inputs or skip documentation lookups. A mid-tier
  model with low reasoning effort is recommended over a
  small model — the cost per chat message is minimal
  regardless.
- Set `max_tokens` to 4096 or lower. Chat responses should
  be concise.
- Set `timeout` to 60s. Chat should feel responsive.

Chat sessions are per-user and ephemeral (in-memory).
All chat tool calls use the authenticated user's bearer
token, so actions are scoped to the user's permissions.
High-impact actions (ticket creation, ticket stop, user
creation, token rotation) require explicit user confirmation
enforced in code.

---

### `circuit_breaker` — Repeated-Failure Circuit Breaker

Detects when a tool produces consecutive failures and injects a
`[SYSTEM]` message nudging the agent to try a different approach.
Without this, some models loop on the same failing tool call
indefinitely, wasting all iterations (see issue #292).

```json
{
    "circuit_breaker": {
        "enabled": true,
        "threshold": 3,
        "max_trips_per_tool": 2,
        "exempt_tools": []
    }
}
```

| Field | Type | Default | Description |
|---|---|---|---|
| `enabled` | bool | `true` | Enable/disable the circuit breaker globally. |
| `threshold` | int | `3` | Consecutive failures on the same tool before injecting a guidance message. |
| `max_trips_per_tool` | int | `2` | Maximum number of guidance messages per tool per agent run. After this cap, failures are still counted and logged but no more messages are injected. |
| `exempt_tools` | list | `[]` | Tool names that should never trigger the circuit breaker (e.g., polling tools that legitimately retry). |

**Failure classification:** a tool result is counted as a failure
when `is_error` is true, the content is empty/null, or the content
is JSON with explicit error indicators (`exit_code != 0`,
`success: false`, `status: "failed"/"error"/"no_files_found"`,
non-null `error` field, or empty `results`/`matches`/`files`
collections).

**Per-ticket override:** individual tickets can override any
circuit breaker field via `custom_fields.circuit_breaker`:

```bash
curl -X PATCH .../api/v1/tickets/PERF-123 \
  -d '{"fields": {"circuit_breaker": {"threshold": 5, "exempt_tools": ["poll_run_status"]}}}'
```

**Behavior:** the circuit breaker is advisory — it injects
guidance messages but does not block tool calls or force early
termination. The injected message includes an excerpt of the
last failing result (which often contains actionable information
like directory listings) and directs the agent to try a
fundamentally different approach.

**Events:** each trip emits a `circuit_breaker` event to the
ticket's JSONL log with the tool name, consecutive failure count,
trip count, and threshold.

**Design note:** the circuit breaker does not currently track
argument similarity — it fires on any consecutive failures of the
same tool, regardless of whether the arguments changed. Argument
fingerprinting is planned as a future enhancement. The circuit
breaker also does not persist state across agent restarts; each
`run()` invocation starts with a fresh failure counter.

---

### `introspection` — Introspection Agent

The introspection agent is a continuous passive observer that runs
alongside the pipeline agents, watching the event stream for anomalies
and writing observations to `custom_fields.introspection`.

```json
{
    "introspection": {
        "enabled": true
    }
}
```

| Field | Type | Default | Env override | Description |
|---|---|---|---|---|
| `enabled` | bool | `false` | `INTROSPECTION_ENABLED` | Enable introspection for all tickets globally |
| `llm` | bool | `true` | — | Use LLM for narrative and guidance suggestions. When `false`, introspection runs deterministic-only: anomaly detection, event counting, and guidance summary reason classification still work, but LLM-generated narratives and suggested responses are skipped. |

#### Per-Ticket Override

Individual tickets can enable or disable introspection regardless of
the global setting via `custom_fields.introspection_enabled`:

```json
{
    "custom_fields": {
        "introspection_enabled": true
    }
}
```

- `true` — enables introspection even when globally disabled
- `false` — disables introspection even when globally enabled
- absent — follows the global setting

The introspection agent is started by the orchestrator before the first
pipeline agent dispatches for a ticket, so no events are missed. It
stops automatically when the ticket reaches a terminal status. See
[Architecture](architecture.md) for details on what it detects.

---

### Timeouts

| Field | Type | Default | Env override | Description |
|---|---|---|---|---|
| `llm.timeout` | float | `120` | `LLM_TIMEOUT` | Per-request LLM API call timeout in seconds. `0` disables. |
| `agent_task_timeout` | float | `0` (disabled) | `AGENT_TASK_TIMEOUT` | Maximum wall-clock seconds for an entire agent task. Catches agents stuck in tool loops or waiting on unresponsive services. |
| `stale_task_timeout` | float | `3600` | `STALE_TASK_TIMEOUT` | Cancel active tasks with no events for this many seconds. `0` disables. |

---

### Top-Level Fields

| Field | Type | Default | Env override | Description |
|---|---|---|---|---|
| `poll_interval` | float | `3.0` | `POLL_INTERVAL` | Seconds between orchestrator dispatch cycles |
| `jumpstarter_lease_sweep_interval_seconds` | float | `60` | — | Seconds between Jumpstarter orphan lease sweeps; `0` disables the sweep |
| `ssh_key` | string | — | `SSH_KEY` | Path to SSH private key for remote host access |
| `ssh_key_vault_secret` | string | — | `SSH_KEY_VAULT_SECRET` | Vault secret name for SSH key fallback (see below) |
| `crucible_home` | string | `"/opt/crucible"` | `CRUCIBLE_HOME` | Path to crucible installation |
| `crucible_source_repo` | string | skill-cache checkout when present | `CRUCIBLE_SOURCE_REPO` | Core Crucible source checkout used by the orchestrator and agent subprocesses for catalog discovery; catalog-only discovery reads this checkout directly, while runtime context remains ticket-pinned |
| `crucible_source_repo_url` | string | `https://github.com/perftool-incubator/crucible.git` | `CRUCIBLE_SOURCE_REPO_URL` | Source URL used to refresh the triage catalog when no explicit checkout is configured |
| `zathras_home` | string | `""` | `ZATHRAS_HOME` | Path to zathras installation |
| `max_concurrent_agents` | int | `8` | `MAX_CONCURRENT_AGENTS` | Maximum agents running at once; excess tickets wait for a later poll cycle. |
| `global_max_iterations` | int | `100` | `GLOBAL_MAX_ITERATIONS` | Ticket-wide LLM iteration ceiling. |
| `skip_teardown` | bool | `false` | — | Default for resource teardown; an explicit ticket directive takes precedence. |
| `instance_name` | string | hostname | — | Instance identity used for ownership and resource tagging. |
| `tool_rate_limit.min_interval_sec` | float | `0` | — | Minimum delay between tool calls. |
| `tool_spill_threshold` | int | `4096` | — | Tool-result size in bytes above which results are spilled to workspace files. |

A configured `crucible_source_repo` must be a directory containing a valid
`config/repos.json`. Invalid or missing configured repositories fail provider
construction instead of silently falling back to the remote catalog.

### investigation_records — Investigation Record Backend

Investigation tools use the file backend by default. The registry currently
supports file storage; composite configuration can combine file providers
for multi-read setups. See the investigation provider section in
[Architecture](architecture.md) for the supported shapes and behavior.

When upgrading from a version that used the Horreum investigation-record
backend, remove or change `"backend": "horreum"` to a supported backend such
as `"file"`. A config that still selects `horreum` fails with an unknown
backend error. The file provider does not import existing records from
Horreum, so switching backends does not migrate records automatically.

    {
        "investigation_records": {
            "backend": "file",
            "persist_dir": "~/.agentic-perf/investigation-records"
        }
    }

---

### SSH Key Vault Fallback

When SSH keys are stored in Bitwarden Secrets Manager instead of
on the local filesystem, configure `ssh_key_vault_secret` to enable
automatic fallback:

```json
{
    "ssh_key_vault_secret": "ssh/id_ed25519"
}
```

**Resolution order:**

1. Ticket `custom_fields.ssh_key_path` — if the file exists on
   disk, it is used directly (no vault lookup).
2. Ticket `custom_fields.ssh_key_secret` — per-ticket vault secret
   name override (set by the resource agent).
3. `SSH_KEY_VAULT_SECRET` env var — deployment-level override.
4. `ssh_key_vault_secret` in config.json — global default.

The system materializes the vault secret to a temporary file (mode
0600) for the duration of the agent operation, then removes it.

If a vault secret name is configured but the secret is not found,
the operation fails with `SSHKeyResolutionError` — this fail-closed
design prevents SSH from falling back to default identity files.

See [Secrets Management](secrets.md) for vault configuration and
bootstrap token setup.

---

### `jumpstarter_images` — Jumpstarter Image Resolution

Configuration for the Jumpstarter image resolution system, which
pre-resolves OS image URLs from the build server before
provisioning.

```json
{
    "jumpstarter_images": {
        "server": "https://autosd.sig.centos.org/"
    }
}
```

| Field | Type | Default | Description |
|---|---|---|---|
| `server` | string | `"https://autosd.sig.centos.org/"` | Base URL of the OS image build server |
| `image_version` | string | — | Default OS image version (e.g., `AutoSD-10`). If not set, must be specified per-ticket via `directives.image_version`. |

> **Note:** `provisioning_max_iterations` was previously supported
> here. Use `agent_iterations.provisioning` instead (see
> [agent_iterations](#agent_iterations--per-agent-iteration-limits)).

Jumpstarter also requires:
- **Secrets:** `~/.agentic-perf/secrets/jumpstarter/config.json` with `{"client_name": "<name>"}` matching the jmp CLI client config.
- **CLI config:** `~/.config/jumpstarter/clients/<name>.yaml` with controller endpoint and token.

---

### `image_build` — Custom Image Building (CAIB)

Configuration for building custom OS images via the
[CAIB](https://gitlab.com/CentOS/automotive/infra/caib) pipeline.
When a ticket includes `image_build` directives, the image builder
agent uses these settings to build, push, and manage images.

```json
{
    "image_build": {
        "push_registry": "quay.io/redhat-performance/rhivos-agentic-perf-caib",
        "tag_expiration_days": 14
    }
}
```

| Field | Type | Default | Description |
|---|---|---|---|
| `push_registry` | string | — | Quay.io registry path for pushing built images. Required for CAIB builds. |
| `tag_expiration_days` | int | `14` | Days before Quay auto-deletes the image tag. Set via Quay API after push. |

#### Secrets

| Path | Description |
|---|---|
| `secrets/caib/token` | CAIB API authentication token |
| `secrets/caib/registry-auth.json` | Docker auth.json for pushing images to the registry (robot account) |
| `secrets/quay/api-token` | *(Optional)* Quay OAuth token with "Administer Repositories" scope |

**Tag expiration** uses the Quay REST API (Bearer auth). The token
is resolved in order:

1. **Robot account token** from `registry-auth.json` — preferred
   because it is already repo-scoped. The robot account must have
   admin access to the target repository.
2. **Dedicated OAuth token** from `secrets/quay/api-token` —
   fallback, requires "Administer Repositories" scope.

If neither is available, tag expiration is silently skipped.

#### Ticket Directives

Custom image builds are requested via `image_build` in the ticket's
`custom_fields`:

```json
{
    "custom_fields": {
        "image_build": {
            "provider": "caib",
            "target": "ebbr",
            "customizations": {
                "masked_services": ["podman-clean-transient.service"],
                "additional_rpms": ["strace", "perf"]
            }
        }
    }
}
```

| Field | Type | Default | Description |
|---|---|---|---|
| `provider` | string | `"caib"` | Image build provider name |
| `target` | string | auto-resolved | CAIB target (e.g., `ebbr` for S32G/R-Car S4). Auto-resolved from `board_selector` if omitted. |
| `customizations` | object | `{}` | Provider-specific customizations (masked services, RPMs, etc.) |
| `build_mode` | string | `build-dev` | CAIB command: `build-dev` for standalone disk images (supports `--mode package` or `--mode image`), `build` for bootc container images. Both work on all targets. Default `build-dev` produces mutable package-mode images. |
| `ttl` | string | `"168h"` | CAIB build record time-to-live |

#### OpenShift Deployment

For OCP, create the secrets and mount them:

```bash
# CAIB token
oc create secret generic agentic-perf-caib \
  --from-file=token=secrets/caib/token \
  --from-file=registry-auth.json=secrets/caib/registry-auth.json

# Quay API token (for tag expiration)
oc create secret generic agentic-perf-quay \
  --from-file=api-token=secrets/quay/api-token
```

Add volume mounts to the deployment:

```yaml
volumeMounts:
  - name: caib-secrets
    mountPath: /data/agentic-perf/secrets/caib/token
    subPath: token
    readOnly: true
  - name: caib-secrets
    mountPath: /data/agentic-perf/secrets/caib/registry-auth.json
    subPath: registry-auth.json
    readOnly: true
  - name: quay-secrets
    mountPath: /data/agentic-perf/secrets/quay/api-token
    subPath: api-token
    readOnly: true
volumes:
  - name: caib-secrets
    secret:
      secretName: agentic-perf-caib
  - name: quay-secrets
    secret:
      secretName: agentic-perf-quay
```

---

### Domain MCP metric resolution

When Horreum alerts trigger tickets, the alert variable name
(e.g., `BOOT KPI - Time to First Container with Network Timestamp ms`)
is stored in `anomaly_context.metric`.  Agents resolve this to a
canonical queryable metric ID at analysis time using the Domain MCP's
`resolve_metric` tool.

Enable `resolve_metric` for agents that query metric baselines:

```json
{
    "external_mcp_servers": [
        {
            "name": "domain-mcp",
            "url": "https://<domain-mcp-host>/mcp/http",
            "transport": "streamable_http",
            "agents": {
                "gathering_context": {
                    "enabled_tools": [
                        "get_run_info",
                        "find_similar_anomalies",
                        "resolve_metric"
                    ]
                },
                "analyze": {
                    "enabled_tools": [
                        "get_run_info",
                        "get_baseline_stats",
                        "get_distribution",
                        "compare_run_to_baseline",
                        "find_similar_anomalies",
                        "get_dataset_data",
                        "resolve_metric"
                    ]
                },
                "review": {
                    "enabled_tools": [
                        "get_baseline_stats",
                        "compare_run_to_baseline",
                        "get_dataset_data",
                        "resolve_metric"
                    ]
                },
                "evaluating_convergence": {
                    "enabled_tools": [
                        "get_baseline_stats",
                        "compare_run_to_baseline",
                        "find_similar_anomalies",
                        "get_distribution",
                        "resolve_metric"
                    ]
                }
            }
        }
    ]
}
```

When `resolve_metric` is available, agents can map Horreum label
names and other metric aliases to canonical IDs before querying
baseline statistics or comparing runs.

### `external_mcp_servers` — Remote MCP Servers

Connect agents to remote MCP servers via SSE or StreamableHTTP.
Each entry defines a named server with URL, transport, and
per-agent tool scoping.

```json
{
    "external_mcp_servers": [
        {
            "name": "domain-mcp",
            "url": "http://domain-mcp.lab:8080/mcp",
            "transport": "streamable_http",
            "agents": {
                "gathering_context": {
                    "enabled_tools": "all"
                },
                "review": {
                    "enabled_tools": [
                        "get_baseline_stats",
                        "compare_run_to_baseline"
                    ]
                },
                "evaluating_convergence": {
                    "enabled_tools": [
                        "get_baseline_stats",
                        "compare_run_to_baseline"
                    ]
                }
            },
            "secret": "domain-mcp/token"
        }
    ]
}
```

| Field | Type | Required | Description |
|---|---|---|---|
| `name` | string | yes | Display name for logging and tool routing |
| `url` | string | for sse/http | MCP server endpoint URL (not needed for stdio) |
| `command` | list | for stdio | Command and args to launch the MCP subprocess (e.g., `["arcaflow-mcp", "--transport", "stdio"]`) |
| `transport` | string | yes | `"stdio"`, `"sse"`, or `"streamable_http"` |
| `agents` | dict | yes | Maps agent type keys to their config. Only listed agents connect. |
| `secret` | string | no | Path within `~/.agentic-perf/secrets/` to a file containing the auth token |
| `trust` | bool | no | If `true`, disable SSL certificate verification (for self-signed certs) |

**Per-agent config:**

| Field | Type | Default | Description |
|---|---|---|---|
| `enabled_tools` | `"all"`, list, or harness map | `"all"` | Which tools the agent can discover. A harness map also declares ownership for external tools that lack server metadata. |

Use a harness map when one external server supplies harness-specific tools:

```json
"enabled_tools": {
    "example-harness": ["example_discover", "example_execute"]
}
```

Each tool must appear in one owner group. When a harness map is used, tools
from that server without an owner declaration are rejected by the MCP client.
The ticket's selected harness determines which owned tools are discoverable
and callable. A plain list retains its existing visibility-only behavior. For
first-party adapters, declare ownership beside the adapter in code rather
than duplicating its tool groups in user configuration.

The auth token (if configured) is sent as `Authorization: Bearer <token>`
in the HTTP headers.

#### Example: Arcaflow MCP

The Arcaflow MCP provides plugin discovery and workflow
input construction for Arcaflow-based benchmarks. When
configured, the arcaflow-plugins skill provider uses the
MCP for plugin metadata (descriptions, schemas,
architectures) instead of Quay.io scraping and local
schema discovery.

```json
{
    "external_mcp_servers": [
        {
            "name": "arcaflow",
            "command": ["arcaflow-mcp", "--enable-execution"],
            "transport": "stdio",
            "agents": {
                "triage": {
                    "enabled_tools": ["plugin_list"]
                },
                "benchmark": {
                    "enabled_tools": "all"
                },
                "review": {
                    "enabled_tools": [
                        "workflow_results_load",
                        "workflow_results_metrics_extract"
                    ]
                }
            }
        }
    ]
}
```

When the Arcaflow MCP is not configured, the arcaflow-plugins
harness uses Quay.io and cached schemas. Set
`AGENTIC_PERF_ARCAFLOW_LOCAL_SCHEMA_DISCOVERY=1` on the agent process to
query missing schemas using local Podman for ticket-scoped calls. Tickets
with `ssh_key_management: no_changes` skip local container discovery.
The benchmark agent's Arcaflow adapter registers tool ownership in code, so
this example does not need a second ownership list. It exposes discovery tools
only to their selected harness, keeps raw workflow execution and polling calls
hidden for local adapter use, and rejects unknown Arcaflow tools.

---

### `harness_repos` — Benchmark Harness Repositories

Override or extend the default set of harness Git repositories used
for skill documentation and remote skill resolution.

```json
{
    "harness_repos": {
        "my-harness": "https://github.com/org/my-harness.git"
    }
}
```

Entries are merged with the built-in defaults. To override a built-in
repo URL, use the same key name. Can also be set via the `HARNESS_REPOS`
environment variable as a JSON string.

Built-in repositories: `crucible`, `crucible-examples`, `zathras`,
`kube-burner`, `k8s-netperf`, `benchmark-runner`, `clusterbuster`,
`vstorm`, `ioscale`, `forge`, `boot-time-analysis-scripts`.

The Crucible provider uses the core `crucible` checkout as an ecosystem
catalog. Its `config/repos.json` identifies the separate benchmark and tool
repositories; detailed metadata is read from a cached checkout of the
individual repository when available. Set `CRUCIBLE_SOURCE_REPO` to an
explicit core checkout when the default skill-cache location is not suitable.
This source checkout is used during triage and does not imply that the
benchmark is installed on the eventual Crucible controller. After controller
assignment, benchmark and tool availability are read through controller MCP
contract v3.

---

### `telemetry` — OpenTelemetry Export

```json
{
    "telemetry": {
        "enabled": true,
        "otlp_endpoint": "http://localhost:4317"
    }
}
```

OpenTelemetry instrumentation is used for spans and optional OTLP export.
The only currently read settings are enabled (default true) and
otlp_endpoint (unset means no external export). otlp_exporter and headers are
not supported configuration keys. Token accounting is performed directly from
provider responses, so external OTLP export is not required for the dashboard
or budget guardrails. Install the telemetry extra for instrumentation and the
telemetry-export extra for the OTLP gRPC exporter.

---

### `secrets` — Vault-Backed Secrets

Connect the secrets cascade to a Bitwarden Secrets Manager project.
Vault layers are added behind local file layers — a file on disk
always overrides the vault within the same tier.

```json
{
    "secrets": {
        "bitwarden": {
            "organization_id": "<org-uuid>",
            "shared_project_id": "<project-uuid>",
            "group_project_ids": {
                "gpu-team": "<project-uuid>"
            },
            "server_url": "https://vault.example.com",
            "cache_ttl_seconds": 60
        }
    }
}
```

| Field | Type | Required | Description |
|---|---|---|---|
| `organization_id` | string | yes | Bitwarden organization UUID |
| `shared_project_id` | string | yes | SM project for deployment-shared secrets |
| `group_project_ids` | dict | no | Maps group names to SM project UUIDs for multi-user mode |
| `server_url` | string | no | Self-hosted server URL (omit for bitwarden.com cloud) |
| `cache_ttl_seconds` | int | no | In-memory cache TTL in seconds (default: `60`) |

Requires `pip install agentic-perf[bitwarden]` and a machine account
access token (env `AGENTIC_PERF_BWS_TOKEN` or file
`~/.agentic-perf/secrets/bitwarden/access-token`).

When this section is absent, vault layers are never constructed.
See [Secrets Management](secrets.md) for full details.

---

### `auth` — Multi-User Authentication

```json
{
    "auth": {
        "multi_user": false,
        "anonymous_read": false
    }
}
```

| Field | Type | Default | Description |
|---|---|---|---|
| `multi_user` | bool | `false` | Enable per-user authentication. When `true`, each API caller needs a personal bearer token (created via the admin API). The existing deployment token becomes the service principal used by the orchestrator and agents. When `false`, behavior is identical to a single-token deployment. |
| `token_ttl_days` | int | `0` | Maximum age (in days) for user tokens. `0` disables expiry. Applies only in multi-user mode. The deployment token is always exempt. When a token older than this value is presented, the server returns `401 Unauthorized`. Expired users must have their token rotated by an admin. |
| `anonymous_read` | bool | `false` | Allow unauthenticated read-only access to the dashboard and GET API endpoints. When `true`, GET, HEAD, and OPTIONS requests bypass bearer token authentication. All write operations (POST, PATCH, DELETE) still require a valid token. Useful for sharing dashboard links with stakeholders who need to observe but not interact. |

See [Multi-User Guide](multi-user.md) for bootstrap instructions and
the full feature walkthrough.

---

### `rate_limit` — API Rate Limiting

```json
{
    "rate_limit": {
        "enabled": true,
        "per_user_rpm": 600,
        "burst": 30,
        "exempt_service": true,
        "auth_failures_per_min": 30
    }
}
```

| Field | Type | Default | Description |
|---|---|---|---|
| `enabled` | bool | `true` | Enable rate limiting. When `false`, no request or auth-failure limiting is applied. |
| `per_user_rpm` | int | `600` | Maximum requests per minute per user principal. Only enforced in multi-user mode — in legacy (single-token) mode, all callers share the service principal, so per-principal limiting would throttle the entire system. |
| `burst` | int | `30` | Token bucket burst capacity. Allows short bursts above the sustained RPM rate (e.g., dashboard page loads that fire several requests simultaneously). |
| `exempt_service` | bool | `true` | Exempt the service principal (deployment token) from rate limiting. **Strongly recommended.** A 429 to an agent triggers error paths that skip budget guardrails, and agent crash leads to paid re-dispatch loops. |
| `auth_failures_per_min` | int | `30` | Maximum authentication failures per IP per minute before returning 429 instead of 401. Also enforces a global failure ceiling (4× per-IP rate) as a backstop against distributed brute-force from localhost. Active in both legacy and multi-user modes. |

**Algorithm:** Token bucket with refill. Each principal gets an
independent bucket that refills at `per_user_rpm / 60` tokens per
second, capped at `burst` tokens. When empty, the server returns
`429 Too Many Requests` with a `Retry-After` header (seconds until
a token is available). The dashboard, CLI, and TUI all honor this
header automatically.

**Bounded state:** Per-principal buckets are evicted LRU when the
table exceeds 4096 entries, preventing memory exhaustion from
token-spray attacks.

**Health endpoint:** `/api/v1/health` is never rate-limited (it has
no auth dependency).

---

### Data Retention

There are currently no supported compress_closed_after_days or
manual_purge_enabled configuration settings. Do not add them to config.json;
event-log archival and purge behavior is controlled by the available CLI and
operational procedures.

---

## Environment Variables Summary

All config fields can be set in the file. Some also accept environment
variable overrides, which take precedence over the file.

| Variable | Config equivalent |
|---|---|
| `AGENTIC_PERF_HOME` | Base directory (default `~/.agentic-perf`) |
| `AGENTIC_PERF_ARTIFACTS` | Benchmark artifact directory (default `$AGENTIC_PERF_HOME/artifacts`) |
| `AGENTIC_PERF_FENCE_RECONCILER_TOKEN` | State-store-only secret for operator fence release. Use a value distinct from the service API token. The background launcher uses the environment value first, otherwise reads `$AGENTIC_PERF_HOME/secrets/fence-reconciler-token`, generating a private 32-byte random secret on first start. For file-based configuration, the launcher creates the secrets directory with mode `0700`. Startup fails unless the directory has mode `0700` and any existing token is a regular file with mode `0600`. Both paths must be owned by the launcher user and neither may be a symlink. Direct uvicorn deployments must supply the setting. See `deploy/state-store.env.example`. |
| `AGENTIC_PERF_ARCAFLOW_LOCAL_SCHEMA_DISCOVERY` | Set to `1` on agents to enable ticket-scoped local Podman schema queries. Defaults off. |
| `LLM_PROVIDER` | `llm.provider` |
| `LLM_MODEL` | `llm.model` |
| `LLM_BACKEND` | `llm.backend` |
| `LLM_TIMEOUT` | `llm.timeout` |
| `LLM_REASONING_EFFORT` | `llm.reasoning_effort` |
| `ANTHROPIC_API_KEY` | API key for Claude provider |
| `ANTHROPIC_VERTEX_PROJECT_ID` | `llm.project_id` |
| `CLOUD_ML_REGION` | `llm.region` |
| `GOOGLE_API_KEY` / `GEMINI_API_KEY` | `llm.gemini_api_key` |
| `OPENAI_API_KEY` | API key for OpenAI provider |
| `OPENAI_BASE_URL` | `llm.base_url` |
| `STATE_STORE_URL` | `state_store.url` |
| `STORE_PORT` | `state_store.port` |
| `TRACE_QUERY_MAX_RSS_MB` | `trace.query.max_rss_mb` |
| `TRACE_QUERY_MAX_QUEUE` | `trace.query.queue_size` |
| `TRACE_INGESTION_MAX_QUEUE` | `trace.ingestion.queue_size` |
| `STATE_STORE_CONTROL_WORKERS` | Reserved state-store control-worker count (environment only) |
| `STATE_STORE_LEASE_WORKERS` | Reserved orchestrator-lease-worker count (environment only) |
| `ORCHESTRATOR_LEASE_TTL_SECONDS` | `orchestrator_lease.ttl_seconds` |
| `ORCHESTRATOR_LEASE_RENEW_INTERVAL` | `orchestrator_lease.renew_interval` |
| `ORCHESTRATOR_LEASE_MAX_ATTEMPTS` | `orchestrator_lease.max_attempts` |
| `ORCHESTRATOR_LEASE_DRAIN_TIMEOUT_SECONDS` | `orchestrator_lease.drain_timeout_seconds` |
| `ORCHESTRATOR_LEASE_RECOVERY_DELAY_SECONDS` | `orchestrator_lease.recovery_delay_seconds` |
| `START_BG_LOG_BACKUPS` | Rotated service-log backups (environment only) |
| `START_BG_LOG_MAX_BYTES` | Supervisor-log rotation threshold in bytes (environment only) |
| `START_BG_RESTART_BACKOFF` | Initial supervisor restart delay (environment only) |
| `START_BG_RESTART_BACKOFF_MAX` | Maximum supervisor restart delay (environment only) |
| `START_BG_RESTART_STABLE_SECONDS` | Stable-runtime reset threshold (environment only) |
| `START_BG_CRASH_LOOP_THRESHOLD` | Crash-loop status threshold (environment only) |
| `START_BG_ORCH_LEASE_TIMEOUT` | Leader-lease startup wait in seconds (environment only) |
| `POLL_INTERVAL` | `poll_interval` |
| `SSH_KEY` | `ssh_key` |
| `SSH_KEY_VAULT_SECRET` | `ssh_key_vault_secret` |
| `CRUCIBLE_HOME` | `crucible_home` |
| `CRUCIBLE_SOURCE_REPO` | `crucible_source_repo` |
| `CRUCIBLE_SOURCE_REPO_URL` | `crucible_source_repo_url` |
| `ZATHRAS_HOME` | `zathras_home` |
| `HARNESS_REPOS` | `harness_repos` (JSON string) |
| `AGENT_TASK_TIMEOUT` | `agent_task_timeout` |
| `STALE_TASK_TIMEOUT` | `stale_task_timeout` |
| `INTROSPECTION_ENABLED` | `introspection.enabled` |
| `AGENTIC_PERF_BWS_TOKEN` | Bitwarden SM access token (no config.json equivalent) |
| `SECRETS_BACKEND` | `"local"` (default; only supported value) |
| `SECRETS_PATH` | Override secrets directory path |
