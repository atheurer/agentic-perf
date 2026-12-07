from __future__ import annotations

import asyncio
import atexit
import copy
import fcntl
import hashlib
import json
import logging
import math
import os
import signal
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import AsyncExitStack
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NoReturn

import httpx

from agents.base import AgentAbortedError, HITLDriftError
from agents.server_utils import build_skill_provider_async
from paths import AGENTIC_PERF_HOME, LOCK_FILE, TRACE_SPOOL_DIR, resolve_state_store
from providers.benchmark_identity import (
    MalformedApprovalEnvelopeError,
    attempt_record,
    benchmark_intent_identity,
    comparison_fingerprint,
    comparison_step_requested,
    validation_approvals,
)
from providers.directives import restricts_ssh_keys, ticket_directives
from providers.events import EventBus
from providers.execution import (
    AmbiguousHTTPReplayError,
    AuditedAsyncHTTPClient,
    AuditedSubprocessRunner,
)
from providers.kill_reason import format_kill_reason
from providers.llm.factory import create_llm_provider, provider_safety_profile
from providers.moderation import MODERATION_CATEGORIES
from providers.secrets.local import LocalSecretsProvider
from providers.skills.repo_cache import RepoCache
from providers.tracing import (
    TraceContext,
    TraceDeliveryError,
    bind_trace_context,
    current_trace_context,
    new_trace_context,
    reset_trace_context,
    trace_headers,
)
from state_store.status import (
    clear_orchestrator_status,
    record_orchestrator_status,
)

from .config import OrchestratorConfig, _provider_family
from .dispatcher import STATUS_AGENT_MAP, Dispatcher, _await_cleanup
from .handoff import check_handoff
from .poller import fetch_all_tickets, fetch_ticket_claim_reconciliation_page
from .retry_guard import (
    DISPATCH_RETRY_BASE_SECONDS,
    DISPATCH_RETRY_LIMIT,
    DISPATCH_RETRY_MAX_SECONDS,
    HANDOFF_RETRY_BASE_SECONDS,
    HANDOFF_RETRY_LIMIT,
    HANDOFF_RETRY_MAX_SECONDS,
    RETRY_STATE_FIELD,
    clear_retry_entry,
    prune_stale_retry_entries,
    record_retry_failure,
    retry_is_suppressed,
)

logger = logging.getLogger(__name__)

# Reasoning models may spend part of this budget on hidden reasoning tokens,
# and the Responses API requires max_output_tokens to be at least 16.
MODEL_CHECK_MAX_TOKENS = 1024
_NORMALIZATION_FEEDBACK_MAX_ATTEMPTS = 3


def _directive_mappings_equal(left: dict[str, Any], right: dict[str, Any]) -> bool:
    """Compare JSON directive mappings without Python's bool/number coercion."""
    return json.dumps(left, sort_keys=True, default=str) == json.dumps(
        right, sort_keys=True, default=str
    )


def _explicit_null_directives(cf: dict[str, Any]) -> bool:
    """Treat a persisted ``directives: null`` as "no directives".

    The webhook create path can persist an explicit JSON null without running
    API normalization. Passing that through ``normalize_directives`` raises,
    and the poll loop would otherwise retry triage forever.
    """
    return "directives" in cf and cf["directives"] is None


def _directives_for_triage(
    directives: dict[str, Any], unrecognized: list[str]
) -> dict[str, Any]:
    """Keep invalid sample counts out of triage and benchmark inputs."""
    result = dict(directives)
    if any(
        note.startswith("Invalid value for '")
        and "expected an integer greater than zero for 'sample_count'" in note
        for note in unrecognized
    ):
        result.pop("sample_count", None)
    return result


async def _redirect_malformed_directives(
    store_url: str,
    ticket_id: str,
    error: ValueError,
    event_bus: Any,
    delivery_states: dict[str, dict[str, Any]],
) -> None:
    """Stop retrying a ticket whose persisted directives cannot be normalized.

    The store rejects malformed directives on writes, so this covers legacy or
    externally seeded rows. Parking the ticket in guidance with an explicit
    fix instruction is better than polling and logging the same failure
    forever.
    """
    delivery_states.pop(ticket_id, None)
    await _transition_to_guidance(
        store_url,
        ticket_id,
        "Ticket directives could not be normalized: "
        f"{error}. Set custom_fields.directives to a JSON object (or null) "
        "using recognized directive names, then resume the ticket.",
        event_bus,
    )


async def _normalize_ticket_directives(
    store_url: str,
    ticket_id: str,
    raw_directives: dict[str, Any],
    events: Any,
    delivery_states: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any], bool]:
    """Persist normalized directives before feedback or triage can use them."""
    from providers.directives import format_normalization_report, normalize_directives

    normalized, applied, unrecognized = normalize_directives(raw_directives)
    fingerprint_payload = json.dumps(
        {
            "source_directives": raw_directives,
            "directives": normalized,
            "unrecognized": unrecognized,
        },
        sort_keys=True,
        default=str,
    )
    fingerprint = hashlib.sha256(fingerprint_payload.encode()).hexdigest()
    delivery = delivery_states.get(ticket_id)
    has_feedback = bool(applied or unrecognized)

    if delivery is not None and _directive_mappings_equal(
        raw_directives, delivery["normalized"]
    ):
        # An earlier PATCH may have committed even if its response was lost.
        # Keep the original report while a later poll confirms persisted state.
        delivery["patch_confirmed"] = True
        normalized = delivery["normalized"]
        applied = delivery["event_payload"]["applied"]
        unrecognized = delivery["event_payload"]["unrecognized"]
        has_feedback = bool(applied or unrecognized)
    elif delivery is not None and delivery["fingerprint"] != fingerprint:
        if has_feedback or not _directive_mappings_equal(normalized, raw_directives):
            delivery = None
        else:
            delivery_states.pop(ticket_id, None)
            delivery = None

    if delivery is None and (
        has_feedback or not _directive_mappings_equal(normalized, raw_directives)
    ):
        comment_body = format_normalization_report(applied, unrecognized)
        delivery = {
            "fingerprint": fingerprint,
            "normalized": normalized,
            "patch_confirmed": _directive_mappings_equal(normalized, raw_directives),
            "event_attempts": 0,
            "event_delivered": not has_feedback,
            "event_payload": {"applied": applied, "unrecognized": unrecognized},
            "comment_attempts": 0,
            "comment_delivered": comment_body is None,
            "comment_terminal": comment_body is None,
            "comment_body": comment_body,
        }
        delivery_states[ticket_id] = delivery
        for hint in unrecognized:
            logger.warning("[directives] %s", hint)

    if delivery is None:
        return _directives_for_triage(normalized, unrecognized), True

    if (
        not _directive_mappings_equal(normalized, raw_directives)
        and not delivery["patch_confirmed"]
    ):
        context_token = bind_trace_context(
            new_trace_context(ticket_id=ticket_id, agent_id="orchestrator")
        )
        try:
            async with AuditedAsyncHTTPClient(
                timeout=10.0,
                headers=_mutation_headers(None),
            ) as client:
                response = await client.patch(
                    f"{store_url}/api/v1/tickets/{ticket_id}/fields",
                    json={"fields": {"directives": normalized}},
                )
        except Exception:
            # Keep the delivery state so an ambiguous response can be
            # reconciled against the next fetched ticket snapshot.
            logger.warning(
                "Directive normalization PATCH failed for %s",
                ticket_id,
                exc_info=True,
            )
            return {}, False
        finally:
            reset_trace_context(context_token)

        if not 200 <= response.status_code < 300:
            logger.warning(
                "Directive normalization PATCH failed for %s: HTTP %d",
                ticket_id,
                response.status_code,
            )
            return {}, False
        delivery["patch_confirmed"] = True

    if not delivery["patch_confirmed"]:
        return {}, False

    event_needed = (
        events is not None
        and not delivery["event_delivered"]
        and delivery["event_attempts"] < _NORMALIZATION_FEEDBACK_MAX_ATTEMPTS
    )
    if event_needed:
        delivery["event_attempts"] += 1
        try:
            events.emit(
                ticket_id,
                "orchestrator",
                "directive_normalization",
                delivery["event_payload"],
            )
        except Exception:
            logger.warning(
                "Failed to emit directive normalization event for %s",
                ticket_id,
                exc_info=True,
            )
        else:
            delivery["event_delivered"] = True

    comment_needed = (
        delivery["comment_body"] is not None
        and not delivery["comment_delivered"]
        and not delivery["comment_terminal"]
        and delivery["comment_attempts"] < _NORMALIZATION_FEEDBACK_MAX_ATTEMPTS
    )
    if comment_needed:
        delivery["comment_attempts"] += 1
        context_token = bind_trace_context(
            new_trace_context(ticket_id=ticket_id, agent_id="orchestrator")
        )
        try:
            async with AuditedAsyncHTTPClient(
                timeout=10.0,
                headers=_mutation_headers(None),
            ) as client:
                response = await client.post(
                    f"{store_url}/api/v1/tickets/{ticket_id}/comments",
                    json={
                        "author": "orchestrator",
                        "body": delivery["comment_body"],
                    },
                )
        except AmbiguousHTTPReplayError:
            delivery["comment_terminal"] = True
            logger.warning(
                "Directive normalization comment outcome is ambiguous for %s",
                ticket_id,
                exc_info=True,
            )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            logger.warning(
                "Directive normalization comment failed before send for %s",
                ticket_id,
                exc_info=True,
            )
        except Exception:
            delivery["comment_terminal"] = True
            logger.warning(
                "Directive normalization comment failed after an unknown outcome "
                "for %s",
                ticket_id,
                exc_info=True,
            )
        else:
            delivery["comment_terminal"] = True
            if 200 <= response.status_code < 300:
                delivery["comment_delivered"] = True
            else:
                logger.warning(
                    "Directive normalization comment failed for %s: HTTP %d",
                    ticket_id,
                    response.status_code,
                )
        finally:
            reset_trace_context(context_token)

    return _directives_for_triage(normalized, unrecognized), True


def _ensure_state_store_environment(config: OrchestratorConfig) -> None:
    """Expose the resolved store URL to audited execution providers.

    The audited HTTP and subprocess clients use this environment variable to
    initialize their central trace recorder.  The orchestrator also supports
    resolving the store URL from config.json, so relying on the caller to set
    the environment would leave mutating agent operations without tracing.
    Preserve an explicit environment override for operators and test
    instances.
    """
    os.environ.setdefault("STATE_STORE_URL", config.state_store_url)


def _make_llm_provider(
    config: OrchestratorConfig,
    provider: str = "",
    model: str = "",
    api: str = "",
    api_key: str | None = None,
):
    provider_name = provider or config.llm_provider
    if api_key is None:
        if provider_name in ("claude", "anthropic"):
            api_key = config.anthropic_api_key
        elif provider_name == "openai":
            api_key = config._openai_api_key
        elif provider_name in ("gemini", "google"):
            api_key = config._gemini_api_key
    return create_llm_provider(
        provider=provider_name,
        model=model or config.llm_model,
        api_key=api_key,
        backend=config.llm_backend,
        project_id=config.llm_project_id,
        region=config.llm_region,
        base_url=config._openai_base_url,
        api=api or getattr(config, "llm_api", "chat_completions"),
        gemini_api_key=config._gemini_api_key,
        moderation={"enabled": config.moderation_enabled},
    )


def _make_llm_factory(
    config: OrchestratorConfig,
    api_keys: dict[str, str] | None = None,
):
    def factory(agent_type: str):
        agent_cfg = config.get_agent_llm_config(agent_type)
        provider = _make_llm_provider(
            config,
            provider=agent_cfg.get("provider", ""),
            model=agent_cfg.get("model", ""),
            api=agent_cfg.get("api", ""),
            api_key=(api_keys or {}).get(agent_type),
        )
        provider.default_timeout = config.get_agent_llm_timeout(agent_type)
        effort = agent_cfg.get("reasoning_effort") or config.llm_reasoning_effort
        if effort:
            provider.reasoning_effort = effort
        max_tokens = agent_cfg.get("max_tokens")
        provider.max_tokens = int(max_tokens) if max_tokens else config.llm_max_tokens
        return provider

    return factory


# ---------------------------------------------------------------------------
# Per-dispatch config snapshot
# ---------------------------------------------------------------------------
_last_good_config: OrchestratorConfig | None = None
_last_good_digest: str = ""


def _fresh_config(fallback: OrchestratorConfig) -> OrchestratorConfig:
    """Re-read config.json and return a fresh OrchestratorConfig.

    Reads and parses the file exactly once to avoid TOCTOU races
    (e.g. an editor atomically replacing the file between a validate
    read and the constructor read).  Falls back to the last
    successfully loaded config on parse/OS errors.
    """
    global _last_good_config, _last_good_digest
    from paths import CONFIG_PATH

    raw: dict | None = None
    if CONFIG_PATH.exists():
        try:
            text = CONFIG_PATH.read_text(encoding="utf-8")
            raw = json.loads(text)
        except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
            if _last_good_config is not None:
                logger.warning(
                    "Config reload failed (%s); using last good config",
                    exc,
                )
                return _last_good_config
            logger.warning(
                "Config reload failed (%s); using startup config",
                exc,
            )
            return fallback
    elif _last_good_config is not None:
        return _last_good_config

    try:
        config = OrchestratorConfig(raw_config=raw if raw is not None else {})
    except Exception as exc:
        if _last_good_config is not None:
            logger.warning(
                "Config construction failed (%s); using last good config",
                exc,
            )
            return _last_good_config
        logger.warning(
            "Config construction failed (%s); using startup config",
            exc,
        )
        return fallback

    digest = hashlib.sha256(
        json.dumps(config.raw, sort_keys=True).encode()
    ).hexdigest()[:12]
    if _last_good_digest and digest != _last_good_digest:
        logger.info(
            "Config snapshot changed (digest %s → %s)",
            _last_good_digest,
            digest,
        )
    _last_good_config = config
    _last_good_digest = digest
    return config


class SecretReferenceError(RuntimeError):
    """A configured LLM secret path could not be resolved safely."""


async def _resolve_api_key_secret(
    config: OrchestratorConfig,
    agent_type: str,
    secrets_provider: Any,
) -> str | None:
    """Resolve an explicitly configured API key secret for one agent."""
    agent_cfg = config.get_agent_llm_config(agent_type)
    secret_path = agent_cfg.get("api_key_secret")
    if secret_path is None:
        return None
    if not isinstance(secret_path, str) or not secret_path.strip():
        raise SecretReferenceError(
            f"llm API-key secret for agent {agent_type or 'default'} "
            "must be a non-empty secret path"
        )
    if secrets_provider is None:
        raise SecretReferenceError(
            f"LLM API-key secret '{secret_path}' is configured for "
            f"agent {agent_type or 'default'}, but no secrets provider is available"
        )
    from providers.secrets.git_reference import GitSecretReferenceError

    try:
        value = await secrets_provider.get_secret(secret_path)
    except GitSecretReferenceError as exc:
        raise SecretReferenceError(str(exc)) from None
    except Exception:
        # Provider exception messages may contain backend details. Keep logs
        # and ticket failure comments free of any returned credential data.
        raise SecretReferenceError(
            f"Unable to resolve configured LLM API-key secret '{secret_path}' "
            f"for agent {agent_type or 'default'}"
        ) from None
    if value is None or not value.strip():
        raise SecretReferenceError(
            f"Configured LLM API-key secret '{secret_path}' was not found "
            f"for agent {agent_type or 'default'}"
        )
    return value.strip()


async def _validate_models(
    config: OrchestratorConfig,
    secrets_provider: Any = None,
) -> None:
    """Make a minimal test call for each distinct LLM configuration at startup.

    Catches model/region mismatches before any tickets are processed.
    When reasoning_effort is configured, the probe includes it so
    incompatible model/effort combinations are detected early.
    Logs errors but never blocks startup.
    """
    # Collect all agent types to check, including the default (empty string).
    agent_types: list[str] = [""] + list(config.raw.get("agent_models", {}).keys())

    # Two-pass: first collect all configs and group agent types per
    # dedup key, then probe each unique configuration once.
    key_to_agents: dict[tuple[str, str, str, str, str, str], list[str]] = {}
    key_to_cfg: dict[tuple[str, str, str, str, str, str], dict] = {}

    for agent_type in agent_types:
        if agent_type:
            cfg = config.get_agent_llm_config(agent_type)
        else:
            cfg = config.get_agent_llm_config("")

        provider_name = cfg.get("provider", config.llm_provider) or ""
        model_name = cfg.get("model", config.llm_model) or ""
        region = config.llm_region or ""
        default_api = getattr(config, "llm_api", "chat_completions")
        api_name = cfg.get("api", default_api) or default_api
        effort = cfg.get("reasoning_effort") or config.llm_reasoning_effort
        if effort and not isinstance(effort, str):
            logger.warning(
                "reasoning_effort must be a string, got %s for %s — ignoring",
                type(effort).__name__,
                agent_type or "default",
            )
            fallback = config.llm_reasoning_effort
            effort = fallback if isinstance(fallback, str) else None
        effort_str = effort or ""
        secret_ref = cfg.get("api_key_secret")
        secret_ref_key = (
            secret_ref
            if isinstance(secret_ref, str)
            else f"<invalid:{type(secret_ref).__name__}>"
        )
        key = (
            provider_name,
            model_name,
            region,
            api_name,
            effort_str,
            secret_ref_key,
        )

        agent_label = agent_type or "default"
        key_to_agents.setdefault(key, []).append(agent_label)
        if key not in key_to_cfg:
            key_to_cfg[key] = cfg

    for key, agents in key_to_agents.items():
        provider_name, model_name, region, api_name, effort_str, _ = key
        effort = effort_str or None
        cfg = key_to_cfg[key]
        secret_ref = cfg.get("api_key_secret")

        label = f"{provider_name}/{model_name}" + (f" [{region}]" if region else "")
        if effort:
            label += f" effort={effort}"
        agents_str = ", ".join(agents)

        try:
            api_key = None
            if secret_ref is not None:
                api_key = await _resolve_api_key_secret(
                    config,
                    agents[0] if agents[0] != "default" else "",
                    secrets_provider,
                )
            provider = _make_llm_provider(
                config,
                provider=cfg.get("provider", ""),
                model=cfg.get("model", ""),
                api=api_name,
                api_key=api_key,
            )
            if effort:
                provider.reasoning_effort = effort
            await asyncio.wait_for(
                provider.complete(
                    system_prompt="",
                    messages=[{"role": "user", "content": "ping"}],
                    tools=[],
                    max_tokens=MODEL_CHECK_MAX_TOKENS,
                ),
                timeout=10.0,
            )
            logger.info("Model check OK: %s (agents: %s)", label, agents_str)
            try:
                from providers.cost import get_context_window

                window = get_context_window(model_name)
                if window == 128000 and not model_name.startswith("gpt-4"):
                    logger.warning(
                        "Model %s has no context_window in pricing.yaml"
                        " — context guard will use fallback (128k)",
                        model_name,
                    )
            except Exception:
                pass
        except asyncio.TimeoutError:
            msg = (
                f"Model check TIMED OUT (10s): {label}"
                f" (agents: {agents_str})"
                f" — verify region/endpoint"
            )
            if effort:
                msg += (
                    f"; reasoning_effort={effort} is configured"
                    f" — reasoning calls can be slower"
                )
            logger.error(msg)
        except SecretReferenceError as exc:
            logger.warning(
                "Skipping startup model check for %s (agents: %s): %s. "
                "Startup validation uses shared secrets; ticket dispatch "
                "resolves each user's cascade.",
                label,
                agents_str,
                exc,
            )
        except Exception as exc:
            probe_error = (
                f"configured API-key secret '{secret_ref}' was resolved, "
                "but the model probe failed"
                if secret_ref
                else str(exc)
            )
            msg = f"Model check FAILED: {label} (agents: {agents_str}) — {probe_error}"
            if effort:
                msg += (
                    f"\n  → reasoning_effort={effort} is configured for"
                    f" [{agents_str}]; if the error indicates unsupported"
                    f" reasoning, remove reasoning_effort for these"
                    f" agents or switch to a supported model"
                )
            logger.error(msg)


def _effective_llm_safety_profiles(
    config: OrchestratorConfig,
) -> list[dict[str, Any]]:
    agent_types: list[str] = [""] + list(config.raw.get("agent_models", {}).keys())
    key_to_agents: dict[tuple[str, str, str, str, str, str], list[str]] = {}

    for agent_type in agent_types:
        agent_cfg = config.get_agent_llm_config(agent_type)
        provider_name = agent_cfg.get("provider", config.llm_provider) or ""
        model_name = agent_cfg.get("model", config.llm_model) or ""
        region = config.llm_region or ""
        default_api = getattr(config, "llm_api", "chat_completions")
        api_name = agent_cfg.get("api", default_api) or default_api
        effort = agent_cfg.get("reasoning_effort") or config.llm_reasoning_effort
        if effort and not isinstance(effort, str):
            fallback = config.llm_reasoning_effort
            effort = fallback if isinstance(fallback, str) else None
        effort_str = effort if isinstance(effort, str) else ""
        secret_ref = agent_cfg.get("api_key_secret")
        secret_ref_key = (
            secret_ref
            if isinstance(secret_ref, str)
            else f"<invalid:{type(secret_ref).__name__}>"
        )
        key = (
            provider_name,
            model_name,
            region,
            api_name,
            effort_str,
            secret_ref_key,
        )
        key_to_agents.setdefault(key, []).append(agent_type or "default")

    profiles: list[dict[str, Any]] = []
    for key, agents in key_to_agents.items():
        provider_name, model_name, region, _, effort, _ = key
        label = f"{provider_name}/{model_name}" + (f" [{region}]" if region else "")
        if effort:
            label += f" effort={effort}"
        profile = provider_safety_profile(key[0])
        if config.moderation_enabled:
            profile["application_layer"] = {
                "control": "deterministic-hap-moderation",
                "fail_closed": True,
                "categories": list(MODERATION_CATEGORIES),
            }
        profiles.append({"label": label, "agents": agents, "profile": profile})
    return profiles


PLAN_AGENT_STATUS = {
    "teardown": "awaiting_teardown",
    "resource": "awaiting_hardware",
    "provision": "awaiting_provision",
    "benchmark": "executing_benchmark",
    "review": "awaiting_review",
    "analyze": "analyzing",
    "synthesis": "synthesizing_results",
    "build_image": "building_image",
    "gathering_context": "gathering_context",
    "evaluate": "evaluating_convergence",
}
# Gathering-context and evaluation choose their own next status, so the plan
# cursor must follow that choice instead of transitioning to the next step.
AGENT_ROUTED_PLAN_STATUSES = frozenset({"gathering_context", "evaluating_convergence"})
# Triage advances the ticket itself instead of using the execution-plan loop,
# but it needs the same no-progress retry protection as plan-managed stages.
DISPATCH_RETRY_STATUSES = frozenset({*PLAN_AGENT_STATUS.values(), "triage_pending"})


def _comparison_operation_identity(
    ticket_id: str, step: dict, cf: dict
) -> tuple[str, str, dict] | None:
    """Build the operation identity for this exact validated plan step."""
    validation_id = cf.get("benchmark_execution_validation_id")
    validations = cf.get("benchmark_validations") or {}
    records = validations.get("records") if isinstance(validations, dict) else {}
    record = records.get(validation_id) if isinstance(records, dict) else None
    superseded = isinstance(records, dict) and any(
        isinstance(candidate, dict)
        and candidate.get("record_type") == "supersession"
        and candidate.get("supersedes_validation_id") == validation_id
        for candidate in records.values()
    )
    if (
        not isinstance(record, dict)
        or not validation_id
        or superseded
        or record.get("validation_id") != validation_id
        or record.get("execution_plan_step_id") != str(step.get("id"))
        or record.get("harness") != "crucible"
        or not isinstance(record.get("controller"), str)
        or not record.get("controller")
        or not isinstance(record.get("run_file"), dict)
    ):
        return None
    digest = hashlib.sha256(
        json.dumps(record["run_file"], sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    params_digest = hashlib.sha256(
        json.dumps(
            step.get("params") or {}, sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()
    if digest != record.get("runfile_fingerprint") or params_digest != record.get(
        "execution_plan_fingerprint"
    ):
        return None
    return _validated_operation_identity(ticket_id, record)


def _validated_operation_identity(
    ticket_id: str, record: dict
) -> tuple[str, str, dict]:
    return benchmark_intent_identity(
        ticket_id,
        record["validation_id"],
        record,
        record["controller"],
        record["harness"],
        record.get("run_command") or "crucible run",
    )[:2] + (record,)


def _comparison_attempts(
    ticket_id: str, fields: dict, legacy_identity: tuple[str, str, dict]
) -> Iterator[tuple[str, str, dict]]:
    """Check consumed approvals newest first, including pre-upgrade executions."""
    _, _, record = legacy_identity
    approvals = validation_approvals(fields, record["validation_id"]).values()
    seen = set()
    for approval in sorted(
        (item for item in approvals if item.get("consumed_at")),
        key=lambda item: item.get("attempt_no") or 0,
        reverse=True,
    ):
        execution = attempt_record(record, approval)
        identity = _validated_operation_identity(ticket_id, execution)
        if identity[0] not in seen:
            seen.add(identity[0])
            yield identity
    if legacy_identity[0] not in seen:
        yield legacy_identity


def _comparison_receipt(
    validation: dict, cf: dict, expected_key: str, expected_hash: str, operation: dict
) -> dict | None:
    """Accept only a matching successful durable operation and external run ID."""
    descriptor = operation.get("result_descriptor") or {}
    result = (
        descriptor.get("benchmark_result") if isinstance(descriptor, dict) else None
    )
    external_ids = operation.get("external_ids") or {}
    run_id = cf.get("run_id")
    if (
        operation.get("operation_key") != expected_key
        or operation.get("state") != "terminal"
        or operation.get("terminal_outcome") != "success"
        or operation.get("request_hash") != expected_hash
        or not isinstance(result, dict)
        or result.get("status") != "completed"
        or cf.get("benchmark_status") != "completed"
        or result.get("validation_id") != validation.get("validation_id")
        or not run_id
        or result.get("run_id") != run_id
        or not isinstance(external_ids, dict)
        or external_ids.get("run_id") != run_id
    ):
        return None
    return {
        **(
            {"execution_intent_id": validation["execution_intent_id"]}
            if validation.get("execution_intent_id")
            else {}
        ),
        "runfile_fingerprint": comparison_fingerprint(validation),
        "runfile": validation["run_file"],
        "validation_id": validation["validation_id"],
    }


def _capture_step_results(
    agent_type: str, cf: dict, comparison_receipt: dict | None = None
) -> dict:
    """Snapshot agent-type-specific fields from custom_fields.

    Called when a plan step completes so per-iteration state
    (IPs, run_ids, provisioning info) survives teardown.
    """
    if agent_type == "benchmark":
        # Comparison steps store the identity from their verified operation.
        validations = cf.get("benchmark_validations") or {}
        records = (
            validations.get("records", {}) if isinstance(validations, dict) else {}
        )
        executed = cf.get("benchmark_execution_validation_id")
        validation_id = executed or validations.get("active_validation_id")
        record = (
            records.get(validation_id)
            if validation_id and isinstance(records, dict)
            else None
        )
        return {
            **(
                {"execution_intent_id": comparison_receipt["execution_intent_id"]}
                if comparison_receipt and comparison_receipt.get("execution_intent_id")
                else {}
            ),
            "run_id": cf.get("run_id", ""),
            "benchmark_status": cf.get("benchmark_status", ""),
            "benchmark_duration": cf.get("benchmark_duration"),
            "run_file_used": cf.get("run_file_used", {}),
            "runfile_fingerprint": (
                comparison_receipt.get("runfile_fingerprint", "")
                if comparison_receipt is not None
                else (record or {}).get("runfile_fingerprint", "")
                if isinstance(record, dict)
                else ""
            ),
            "runfile": (
                (comparison_receipt or {}).get("runfile")
                if comparison_receipt is not None
                else (record or {}).get("run_file")
                if isinstance(record, dict)
                else None
            ),
        }
    elif agent_type == "resource":
        return {
            "assigned_hardware_ips": cf.get("assigned_hardware_ips", {}),
            "ssh_hardware_ips": cf.get("ssh_hardware_ips", {}),
            "ssh_user": cf.get("ssh_user", ""),
            "ssh_key_path": cf.get("ssh_key_path", ""),
            "resource_provider": cf.get("resource_provider", ""),
            "resource_reservation_id": cf.get(
                "resource_reservation_id",
                "",
            ),
            "resource_provider_metadata": cf.get(
                "resource_provider_metadata",
                {},
            ),
        }
    elif agent_type == "provision":
        result = {
            "provisioning_complete": cf.get("provisioning_complete", False),
            "hosts_provisioned": cf.get("hosts_provisioned", []),
            "harness_name": cf.get("harness_name", ""),
            "harness_version": cf.get("harness_version", ""),
            "configuration_applied": cf.get("configuration_applied", {}),
            "ssh_hardware_ips": cf.get("ssh_hardware_ips", {}),
            "assigned_hardware_ips": cf.get("assigned_hardware_ips", {}),
        }
        plan = cf.get("execution_plan", {})
        current = plan.get("current_step")
        if current is not None:
            step_id = str(current)
            transitions = cf.get("kernel_transitions", {})
            if step_id in transitions:
                t = transitions[step_id]
                result["kernel_transition"] = {
                    "kernel": t.get("kernel", ""),
                    "state": t.get("state", ""),
                    "hosts": {
                        h: {"observed_kernel": info.get("observed_kernel", "")}
                        for h, info in t.get("hosts", {}).items()
                    },
                }
        return result
    elif agent_type == "teardown":
        return {"teardown_complete": True}
    elif agent_type == "review":
        return {
            "verdict": cf.get("verdict", ""),
            "review_summary": cf.get("review_summary", ""),
        }
    return {}


# parsed_specs keys that imply host-level NIC/kernel tuning is required.
# If any of these are present, the provisioning agent must have applied
# and verified the tuning (see agents/provisioning/prompts.py) — the
# benchmark agent has no tools to do this itself.
# One definition, shared with the provisioning tuning gate: the two must not
# disagree about what counts as "this ticket declares host tuning".
from agents.provisioning.host_state import (  # noqa: E402
    requested_tuning_keys,
)


def _missing_host_tuning(cf: dict) -> str:
    """Return a comma-separated list of requested tuning fields if the
    ticket's parsed_specs requires host tuning but configuration_applied
    is empty. Empty string if tuning wasn't requested or was recorded.
    """
    requested = requested_tuning_keys(cf)
    if requested and not cf.get("configuration_applied"):
        return ", ".join(requested)
    return ""


def _prepare_step_overrides(next_step: dict, cf: dict) -> dict:
    """Apply step-level param overrides in memory and return ticket fields.

    Resource steps can carry per-step required_hosts, directives,
    and scoped_context. Provision steps can carry per-step directive
    merges. Resource steps also clear stale provisioning state so the
    provisioning agent re-runs, and replace scoped_context for the
    agent's section so stale multi-iteration text doesn't mislead.
    """
    agent_type = next_step.get("agent_type", "")
    step_params = next_step.get("params", {})
    override_fields: dict = {}

    if agent_type == "teardown":
        if step_params.get("preserve_roles"):
            override_fields["teardown_preserve_roles"] = step_params["preserve_roles"]

    if agent_type == "resource":
        if step_params.get("required_hosts"):
            override_fields["required_hosts"] = step_params["required_hosts"]
        override_fields["provisioning_complete"] = False
        override_fields["hosts_provisioned"] = []

    if agent_type == "provision" and step_params.get("kernel"):
        override_fields["provisioning_complete"] = False
        override_fields["hosts_provisioned"] = []

    if agent_type in ("resource", "provision"):
        if step_params.get("directives"):
            existing = dict(ticket_directives(cf))
            overrides = dict(step_params["directives"])
            if "package_mutation" in overrides:
                requested = overrides.pop("package_mutation")
                current = existing.get("package_mutation", {})
                if isinstance(current, dict) and isinstance(requested, dict):
                    restrictions = dict(requested)
                    for role in ("controller", "target"):
                        if restrictions.get(role) == "allow":
                            del restrictions[role]
                    existing["package_mutation"] = {**current, **restrictions}
                elif isinstance(current, dict):
                    # Carry malformed restrictions into the fail-closed tool boundary.
                    existing["package_mutation"] = requested
            existing.update(overrides)
            if restricts_ssh_keys(cf):
                existing["ssh_key_management"] = "no_changes"
            override_fields["directives"] = existing

    # When a benchmark step follows an inconclusive analysis,
    # merge the analysis agent's suggested params into the step.
    if agent_type == "benchmark":
        analysis = cf.get("analysis_result", {})
        if not analysis.get("conclusive") and analysis.get("benchmark_needed"):
            suggested = analysis["benchmark_needed"].get("suggested_params", {})
            if suggested:
                existing_params = dict(step_params)
                # Suggested params fill gaps but don't override
                # explicit plan params set by triage.
                for k, v in suggested.items():
                    if k not in existing_params:
                        existing_params[k] = v
                next_step["params"] = existing_params

    # Apply per-step scoped_context if provided, or clear the
    # agent's section so it falls back to structured data
    # (required_hosts) instead of stale ticket-level text.
    scoped = dict(cf.get("scoped_context", {}))
    # The LLM sometimes emits scoped_context as a plain string (e.g.
    # "provision, benchmark, review") instead of the expected dict; a
    # non-dict value cannot be merged and would crash _advance_plan,
    # leaving the plan stuck and skipping kernel-step dispatch.
    if isinstance(step_params.get("scoped_context"), dict):
        scoped.update(step_params["scoped_context"])
        override_fields["scoped_context"] = scoped
    elif agent_type in ("resource", "provision", "benchmark", "review"):
        # Keys must match what agents pass to _get_scoped_context.
        # See #573 for consolidating these into a shared source.
        agent_key = {
            "resource": "resource",
            "provision": "provision",
            "benchmark": "benchmark",
            "review": "review",
        }.get(agent_type)
        if agent_key and agent_key in scoped:
            del scoped[agent_key]
            override_fields["scoped_context"] = scoped

    return override_fields


async def _apply_step_overrides(
    store_url: str,
    client: object,
    ticket_id: str,
    next_step: dict,
    cf: dict,
) -> None:
    """Write step-level param overrides to ticket custom_fields."""
    override_fields = _prepare_step_overrides(next_step, cf)
    if override_fields:
        response = await client.patch(
            f"{store_url}/api/v1/tickets/{ticket_id}/fields",
            json={"fields": override_fields},
        )
        response.raise_for_status()


async def _probe_benchmark_boot(ssh: Any, address: str) -> str | None:
    from agents.provisioning.host_state import valid_boot_id

    for attempt in range(3):
        try:
            result = await ssh.run(
                address,
                "cat /proc/sys/kernel/random/boot_id",
                timeout=5,
                mutating=False,
            )
            boot = result.stdout.strip().lower()
            if result.exit_code == 0 and valid_boot_id(boot):
                return boot
        except Exception:
            logger.warning("Boot identity probe failed for %s", address, exc_info=True)
        if attempt < 2:
            await asyncio.sleep(2 ** (attempt + 1))
    return None


async def _confirm_benchmark_boots(
    ticket: dict[str, Any], store_url: str
) -> tuple[bool, str]:
    """Probe pinned SSH destinations at dispatch using the ticket's own executor."""
    from agents.provisioning.host_state import (
        blocking,
        gate_for_ticket,
        gate_summary,
    )
    from agents.server_utils import build_ssh_from_ticket
    from providers.kernel_plan import preceding_kernel_step

    cf = ticket.get("custom_fields") or {}
    plan = cf.get("execution_plan") or {}
    current = plan.get("current_step")
    if current is None:
        return True, ""
    step = preceding_kernel_step(plan, current)
    if not step:
        return True, ""
    decisions = gate_for_ticket(cf, step["id"])
    transition = (cf.get("kernel_transitions") or {}).get(str(step["id"]), {})
    if transition.get("state") != "verified" and not decisions:
        return True, ""
    if blocking(decisions):
        return False, gate_summary(decisions)
    from agents.provisioning.kernel import write_transition

    hosts = transition["requested_hosts"]
    addresses = transition["addresses"]
    changed = {}
    failures = []

    for attempt in range(3):
        async with AsyncExitStack() as stack:
            try:
                ssh, _ = await build_ssh_from_ticket(
                    ticket["id"], store_url, ticket=ticket, resource_stack=stack
                )
            except Exception:
                logger.warning(
                    "Could not build benchmark boot probe executor", exc_info=True
                )
            else:
                boots = await asyncio.gather(
                    *(_probe_benchmark_boot(ssh, addresses[host]) for host in hosts)
                )
                break
        if attempt < 2:
            await asyncio.sleep(2 ** (attempt + 1))
    else:
        boots = [None] * len(hosts)

    for host, boot in zip(hosts, boots):
        checkpoint = transition["hosts"][host]
        if boot is None:
            changed[host] = None
            failures.append(
                f"{host}: could not confirm boot identity before benchmarking after 3 attempts"
            )
        elif boot != checkpoint.get("dispatch_boot_id", checkpoint.get("post_boot_id")):
            changed[host] = boot
            failures.append(f"{host}: boot identity changed since kernel verification")
    if changed:
        async with AuditedAsyncHTTPClient(
            timeout=10, headers=_mutation_headers(None)
        ) as client:
            await write_transition(
                ticket["id"],
                step["id"],
                transition,
                dispatch_boots=changed,
                dispatch_client=client,
                store_url=store_url,
            )
    if failures:
        return False, "; ".join(failures)
    return True, ""


async def _advance_plan(
    store_url: str,
    ticket_id: str,
    completed_status: str,
    event_bus: EventBus | None = None,
    claim_id: str | None = None,
) -> None:
    """Advance the execution plan after an agent completes a step.

    Snapshots step results, applies per-step param overrides for the
    next step, and transitions the ticket to the next step's status.
    Only advances if the completed agent matches the current step's
    agent_type. Gathering-context and evaluation routes remain agent-owned;
    their plan cursor follows the chosen route without another transition.
    """
    context = current_trace_context() or new_trace_context(
        ticket_id=ticket_id, agent_id="orchestrator"
    )
    headers = _auth_headers() | trace_headers(context)
    if claim_id:
        headers["X-Agentic-Perf-Claim-Id"] = claim_id
    async with AuditedAsyncHTTPClient(timeout=10.0, headers=headers) as client:
        r = await client.get(f"{store_url}/api/v1/tickets/{ticket_id}")
        if r.status_code != 200:
            return
        ticket = r.json()
        cf = ticket.get("custom_fields", {})
        plan = cf.get("execution_plan")
        if not plan:
            return
        expected_execution_plan = copy.deepcopy(plan)

        steps = plan.get("steps", [])
        current = plan.get("current_step", 0)

        if current >= len(steps):
            logger.debug(
                f"[advance-plan] {ticket_id}: step index {current} past end of plan"
            )
            return

        step = steps[current]
        if step.get("status") != "in_progress":
            logger.debug(
                f"[advance-plan] {ticket_id}: step {current} "
                f"status is {step.get('status')!r}, not in_progress"
            )
            return

        expected_status = PLAN_AGENT_STATUS.get(step.get("agent_type", ""))
        if expected_status != completed_status:
            logger.debug(
                f"[advance-plan] {ticket_id}: completed "
                f"{completed_status} but step expects "
                f"{expected_status}"
            )
            return

        ticket_status = ticket.get("status", "")
        agent_routed = completed_status in AGENT_ROUTED_PLAN_STATUSES
        if agent_routed and ticket_status == completed_status:
            return
        if ticket_status == "awaiting_customer_guidance":
            logger.debug(
                f"[advance-plan] {ticket_id}: ticket is at guidance, deferring"
            )
            return
        if cf.get("abort_requested"):
            return

        if step.get("agent_type") == "provision":
            if not cf.get("provisioning_complete", False):
                hosts = cf.get("hosts_provisioned", [])
                response = await client.post(
                    f"{store_url}/api/v1/tickets/{ticket_id}/transition",
                    json={
                        "status": "awaiting_customer_guidance",
                        "comment": (
                            "Provisioning did not report completion, so the "
                            "execution plan cannot advance to benchmarking. "
                            f"Hosts reported: {hosts}. Review the provisioning "
                            "result and resume the ticket after resolving it."
                        ),
                    },
                )
                response.raise_for_status()
                return

            # Kernel steps verify the declared contract against the target boot below.
            missing = (
                "" if step.get("params", {}).get("kernel") else _missing_host_tuning(cf)
            )
            if missing:
                logger.warning(
                    f"[advance-plan] {ticket_id}: parsed_specs requests host "
                    f"tuning ({missing}) but configuration_applied is empty "
                    f"— blocking advance to benchmark"
                )
                response = await client.post(
                    f"{store_url}/api/v1/tickets/{ticket_id}/transition",
                    json={
                        "status": "awaiting_customer_guidance",
                        "comment": (
                            "Provisioning reported complete, but the ticket "
                            f"requests host tuning ({missing}) and no "
                            "configuration_applied was recorded. The "
                            "provisioning agent may have deferred this work "
                            "incorrectly — the benchmark agent has no tools "
                            "to apply NIC/IRQ tuning. Reply to have "
                            "provisioning re-run tuning, or override if this "
                            "was intentional."
                        ),
                    },
                )
                response.raise_for_status()
                return

        if step.get("agent_type") == "provision" and step.get("params", {}).get(
            "kernel"
        ):
            step_id = str(step.get("id", current))
            transitions = cf.get("kernel_transitions", {})
            transition = transitions.get(step_id, {})
            t_state = transition.get("state", "")
            from agents.provisioning.kernel import verification_from_transition

            verified, _ = verification_from_transition({"custom_fields": cf}, step_id)
            if not verified:
                kernel_rel = step["params"]["kernel"].get("release", "?")
                logger.warning(
                    f"[advance-plan] {ticket_id}: kernel transition"
                    f" for step {step_id} is {t_state!r}, blocking advance"
                )
                response = await client.post(
                    f"{store_url}/api/v1/tickets/{ticket_id}/transition",
                    json={
                        "status": "awaiting_customer_guidance",
                        "comment": (
                            f"Kernel transition for step {step_id}"
                            f" ({kernel_rel}) is {t_state!r}, not"
                            f" 'verified'. The benchmark cannot proceed"
                            f" until the kernel is verified on all hosts."
                        ),
                    },
                )
                response.raise_for_status()
                return

            from agents.provisioning.host_state import gate_for_ticket, gate_summary

            decisions = gate_for_ticket(cf, step_id)
            blocked_tuning = {
                host: decision
                for host, decision in decisions.items()
                if decision.get("action") != "ok"
            }
            if blocked_tuning:
                logger.warning(
                    f"[advance-plan] {ticket_id}: kernel step {step_id} is "
                    f"verified but host tuning is not ({gate_summary(decisions)})"
                )
                response = await client.post(
                    f"{store_url}/api/v1/tickets/{ticket_id}/transition",
                    json={
                        "status": "awaiting_customer_guidance",
                        "comment": (
                            "The kernel transition is verified on every host, "
                            "but current-boot tuning verification is incomplete. "
                            f"{gate_summary(decisions)}. Confirm each interface's "
                            "contract against the ticket and run verify_host_tuning. "
                            "Use declare_tuning_contract for a new complete host declaration."
                        ),
                    },
                )
                response.raise_for_status()
                return

        comparison_receipt = None
        workload_group = (step.get("params") or {}).get("workload_group")
        if step.get("agent_type") == "benchmark" and (
            workload_group or comparison_step_requested(ticket, step)
        ):
            identity = (
                _comparison_operation_identity(ticket_id, step, cf)
                if workload_group
                else None
            )
            blocker = "No matching successful durable execution receipt for this step and run."
            if identity is not None:
                try:
                    for key, request_hash, validation in _comparison_attempts(
                        ticket_id, cf, identity
                    ):
                        op_response = await client.get(
                            f"{store_url}/api/v1/traces/operations",
                            params={"operation_key": key},
                        )
                        if op_response.status_code == 404:
                            continue
                        if op_response.status_code != 200:
                            blocker = f"Lookup of {key} returned HTTP {op_response.status_code}."
                            break
                        payload = op_response.json()
                        operation = (
                            payload.get("operation")
                            if isinstance(payload, dict)
                            else None
                        )
                        if isinstance(operation, dict):
                            comparison_receipt = _comparison_receipt(
                                validation, cf, key, request_hash, operation
                            )
                        blocker = (
                            f"Operation {key} has no matching successful completion."
                        )
                        break
                except httpx.HTTPError as exc:
                    blocker = (
                        f"Benchmark operation lookup failed ({type(exc).__name__})."
                    )
                except MalformedApprovalEnvelopeError:
                    blocker = "Invalid benchmark attempt evidence (malformed_approval)."
                except (json.JSONDecodeError, UnicodeDecodeError):
                    blocker = "Invalid benchmark operation response."
            if comparison_receipt is None:
                response = await client.post(
                    f"{store_url}/api/v1/tickets/{ticket_id}/transition",
                    json={
                        "status": "awaiting_customer_guidance",
                        "comment": (
                            f"{blocker} "
                            "Reconcile the run before resuming the comparison."
                        ),
                    },
                )
                response.raise_for_status()
                return

        async def persist_plan_fields(fields: dict) -> bool:
            body: dict = {"fields": fields}
            if comparison_receipt is not None:
                body["require_unsuperseded_validation_id"] = comparison_receipt[
                    "validation_id"
                ]
                body["expected_execution_plan"] = expected_execution_plan
                body["expected_comparison_evidence"] = {
                    name: cf.get(name)
                    for name in (
                        "benchmark_execution_validation_id",
                        "run_id",
                        "benchmark_status",
                    )
                }
            response = await client.patch(
                f"{store_url}/api/v1/tickets/{ticket_id}/fields",
                json=body,
            )
            if response.status_code == 409 and comparison_receipt is not None:
                try:
                    detail = response.json().get("detail")
                except (AttributeError, TypeError, ValueError):
                    detail = None
                if isinstance(detail, str) and "validation was superseded" in detail:
                    pause = await client.post(
                        f"{store_url}/api/v1/tickets/{ticket_id}/transition",
                        json={
                            "status": "awaiting_customer_guidance",
                            "comment": (
                                "The executed benchmark validation was superseded "
                                "before the comparison step could be committed. "
                                "Reconcile the run and validation before resuming."
                            ),
                        },
                    )
                    pause.raise_for_status()
                    return False
                if isinstance(detail, str) and "execution plan changed" in detail:
                    pause = await client.post(
                        f"{store_url}/api/v1/tickets/{ticket_id}/transition",
                        json={
                            "status": "awaiting_customer_guidance",
                            "comment": (
                                "The execution plan changed after the benchmark "
                                "receipt was read, so this comparison step was not "
                                "committed. Reconcile the run and current plan "
                                "before resuming."
                            ),
                        },
                    )
                    pause.raise_for_status()
                    return False
                if (
                    isinstance(detail, str)
                    and "comparison execution evidence changed" in detail
                ):
                    pause = await client.post(
                        f"{store_url}/api/v1/tickets/{ticket_id}/transition",
                        json={
                            "status": "awaiting_customer_guidance",
                            "comment": (
                                "Benchmark run or validation evidence changed after "
                                "the durable receipt was read, so this comparison "
                                "step was not committed. Reconcile the run and "
                                "ticket evidence before resuming."
                            ),
                        },
                    )
                    pause.raise_for_status()
                    return False
            response.raise_for_status()
            return True

        step["status"] = "completed"
        step["results"] = _capture_step_results(
            step.get("agent_type", ""),
            cf,
            comparison_receipt,
        )

        run_ids = plan.get("run_ids", [])
        if cf.get("run_id") and cf["run_id"] not in run_ids:
            run_ids.append(cf["run_id"])
        plan["run_ids"] = run_ids

        # Debug halt: close the ticket instead of advancing to the
        # next step when stop_after_step matches the completed step.
        # Uses force-close to bypass state-machine constraints
        # (the ticket may be in any status at this point).
        stop_after = cf.get("stop_after_step")
        if stop_after and step.get("agent_type") == stop_after:
            if not await persist_plan_fields({"execution_plan": plan}):
                return
            response = await client.post(
                f"{store_url}/api/v1/tickets/{ticket_id}/comments",
                json={
                    "author": "orchestrator",
                    "body": (
                        f"**Debug halt:** `stop_after_step={stop_after}` — "
                        f"closing after {stop_after} step as requested."
                    ),
                },
            )
            response.raise_for_status()
            response = await client.post(
                f"{store_url}/api/v1/tickets/{ticket_id}/force-close",
            )
            response.raise_for_status()
            return

        next_idx = current + 1

        if agent_routed:
            decision = (
                cf.get("evaluation_result", {}).get("decision", "")
                if completed_status == "evaluating_convergence"
                else ""
            )
            route_status = ticket_status
            if decision == "loop_plan" and ticket_status == "planning_investigation":
                route_status = "executing_benchmark"
            candidates = [
                index
                for index in range(next_idx, len(steps))
                if PLAN_AGENT_STATUS.get(steps[index].get("agent_type")) == route_status
                and steps[index].get("status") in {"pending", "in_progress"}
            ]
            if candidates:
                next_idx = (
                    candidates[-1]
                    if decision in {"loop_analyze", "loop_plan"}
                    else candidates[0]
                )
            else:
                next_idx = len(steps)
            for skipped_step in steps[current + 1 : next_idx]:
                if skipped_step.get("status") in {"pending", "in_progress"}:
                    skipped_step["status"] = "skipped"

        # Inject provision step when the resource agent
        # completed but the LLM-generated plan omitted
        # the provision step.  Provisioning is part of
        # the standard lifecycle for any hardware-backed
        # ticket (board flashing, OS kickstart, etc.).
        if (
            step.get("agent_type") == "resource"
            and next_idx < len(steps)
            and steps[next_idx]["agent_type"] != "provision"
        ):
            steps.insert(
                next_idx,
                {
                    "id": next_idx,
                    "agent_type": "provision",
                    "status": "pending",
                    "params": {},
                    "results": {},
                },
            )
            # Re-index subsequent steps
            for i in range(next_idx + 1, len(steps)):
                steps[i]["id"] = i

        # Conclusive analysis: skip hardware/benchmark steps.
        # Triggers after analyze completes (skip to review) and
        # after synthesis completes (skip remaining hardware
        # steps to teardown, since the analysis path is done).
        analysis_conclusive = cf.get("analysis_result", {}).get(
            "conclusive",
        )
        if step.get("agent_type") == "analyze" and analysis_conclusive:
            for skip_idx in range(next_idx, len(steps)):
                skip_step = steps[skip_idx]
                if skip_step["agent_type"] == "review":
                    next_idx = skip_idx
                    break
                skip_step["status"] = "skipped"
        elif step.get("agent_type") == "synthesis" and analysis_conclusive:
            # After synthesis on a conclusive analysis, skip
            # any remaining hardware steps to teardown.
            for skip_idx in range(next_idx, len(steps)):
                skip_step = steps[skip_idx]
                if skip_step["agent_type"] == "teardown":
                    next_idx = skip_idx
                    break
                skip_step["status"] = "skipped"

        plan["current_step"] = next_idx

        if next_idx < len(steps):
            next_step = steps[next_idx]
            next_status = PLAN_AGENT_STATUS.get(next_step["agent_type"])
            # Insert preparing_platform before provision
            # so the platform agent can run system
            # provisioning (flash, kickstart) before
            # harness installation.
            if (
                next_status == "awaiting_provision"
                and completed_status == "awaiting_hardware"
            ):
                next_status = "preparing_platform"
            if next_status:
                next_step["status"] = "in_progress"

                # Comparison completion must atomically fence its plan write
                # against validation supersession. Include step overrides in
                # that same write so no next-step state is applied if the
                # validation was retired after the receipt check.
                fields = {"execution_plan": plan, "review_submitted": None}
                if comparison_receipt is not None:
                    fields.update(_prepare_step_overrides(next_step, cf))
                else:
                    await _apply_step_overrides(
                        store_url, client, ticket_id, next_step, cf
                    )
                if not await persist_plan_fields(fields):
                    return

                label = next_step.get("params", {}).get(
                    "label",
                    next_step["agent_type"],
                )
                response = await client.post(
                    f"{store_url}/api/v1/tickets/{ticket_id}/comments",
                    json={
                        "author": "orchestrator",
                        "body": (
                            f"**Plan step {current} complete** — "
                            f"advancing to step {next_idx} "
                            f"({next_step['agent_type']}: {label})"
                        ),
                    },
                )
                response.raise_for_status()

                if agent_routed:
                    return

                comment = (
                    f"Plan advancing to step {next_idx}: {next_step['agent_type']}"
                )
                response = await client.post(
                    f"{store_url}/api/v1/tickets/{ticket_id}/transition",
                    json={"status": next_status, "comment": comment},
                )
                response.raise_for_status()
                return

        if not await persist_plan_fields(
            {"execution_plan": plan, "review_submitted": None}
        ):
            return


def _cancellation_reason(dispatcher: Dispatcher, ticket_id: str) -> str:
    """Describe why a running agent received task cancellation."""
    if dispatcher.was_stopped_by_user(ticket_id) is True:
        return "Agent stopped by user request"
    if (
        dispatcher.has_lost_claim() is True
        or dispatcher.has_lost_ticket_claim(ticket_id) is True
    ):
        return "Agent stopped: orchestrator claim lost"
    return "Agent stopped: task cancelled"


def _resource_reconciliation_required_before_resume(status: str, ticket: dict) -> bool:
    """Whether a downstream resume must pass through resource allocation first."""
    if status not in {
        "preparing_platform",
        "awaiting_provision",
        "executing_benchmark",
    }:
        return False

    from agents.resource.agent import _provider_selection_changed
    from providers.resource.registry import PROVIDER_REGISTRY

    fields = ticket.get("custom_fields", {})
    if not isinstance(fields, dict):
        return True
    directives = fields.get("directives", {})
    directives = directives if isinstance(directives, dict) else {}
    provider = fields.get("resource_provider")
    if not provider and fields.get("quads_assignment_id"):
        provider = "quads"
    requested_provider = directives.get("resource_provider")
    metadata = fields.get("resource_provider_metadata") or {}
    metadata = metadata if isinstance(metadata, dict) else {}
    has_allocation_identity = bool(
        fields.get("resource_reservation_id")
        or fields.get("quads_assignment_id")
        or any(
            metadata.get(key)
            for key in (
                "reservation_id",
                "lease_id",
                "assignment_id",
                "instance_ids",
            )
        )
    )

    if not provider:
        return bool(requested_provider or has_allocation_identity)
    if not isinstance(provider, str) or provider not in {
        *PROVIDER_REGISTRY,
        "user_provided",
    }:
        return True
    if requested_provider and requested_provider != provider:
        return True
    if provider == "user_provided":
        return False
    try:
        return _provider_selection_changed(provider, fields, directives)
    except Exception:
        # Unparseable requirements are not safe evidence that the old lease
        # still satisfies the request. Route to the resource agent to fail closed.
        return True


async def _cleanup_closed_ticket_skill_context(
    dispatcher: Dispatcher, ticket_id: str
) -> None:
    """Drop ticket-owned gateway snapshots only after the ticket is closed."""
    resolver = _organization_snapshot_resolver(dispatcher)
    try:
        async with AuditedAsyncHTTPClient(
            timeout=10.0, headers=_auth_headers()
        ) as client:
            response = await client.get(
                f"{dispatcher.store_url}/api/v1/tickets/{ticket_id}"
            )
            if response.status_code != 200:
                return
            if response.json().get("status") != "closed":
                return
        removed = await asyncio.to_thread(resolver.cleanup_ticket, ticket_id)
        if removed:
            logger.info(
                "Removed %s ticket-owned organization skill snapshots for %s",
                removed,
                ticket_id,
            )
        from paths import SKILL_SOURCE_EPOCH_DIR
        from providers.skills.source_epoch import SourceEpoch

        removed = await asyncio.to_thread(
            SourceEpoch(
                SKILL_SOURCE_EPOCH_DIR,
                ticket_id=ticket_id,
            ).cleanup_ticket
        )
        if removed:
            logger.info(
                "Removed %s ticket-owned source snapshots for %s",
                removed,
                ticket_id,
            )
    except Exception:
        logger.exception(
            "Could not clean ticket-owned skill gateway snapshots for %s", ticket_id
        )


def _organization_snapshot_resolver(dispatcher: Dispatcher):
    resolver = getattr(dispatcher.skills, "organization_resolver", None)
    if resolver is not None:
        return resolver
    from providers.skills.gateway import OrganizationSkillResolver

    return OrganizationSkillResolver(
        {}, snapshot_root=AGENTIC_PERF_HOME / "skill-snapshots"
    )


async def _cleanup_skill_context_for_closed_tickets(
    dispatcher: Dispatcher, open_ticket_ids: set[str]
) -> list[tuple[str, int]]:
    """Clean pinned tickets only after a direct status lookup confirms closure."""
    candidate_ids = set()
    organization_resolver = _organization_snapshot_resolver(dispatcher)
    candidate_ids.update(organization_resolver.ticket_ids_with_source_pins())
    from paths import SKILL_SOURCE_EPOCH_DIR
    from providers.skills.source_epoch import SourceEpoch

    candidate_ids.update(SourceEpoch.ticket_ids_with_pins(SKILL_SOURCE_EPOCH_DIR))
    removed = []
    async with AuditedAsyncHTTPClient(timeout=10.0, headers=_auth_headers()) as client:
        for ticket_id in candidate_ids - open_ticket_ids:
            try:
                response = await client.get(
                    f"{dispatcher.store_url}/api/v1/tickets/{ticket_id}"
                )
                if response.status_code != 200:
                    logger.warning(
                        "Skipping context cleanup for %s: ticket lookup returned HTTP %s",
                        ticket_id,
                        response.status_code,
                    )
                    continue
                ticket = response.json()
                if not isinstance(ticket, dict):
                    logger.warning(
                        "Skipping context cleanup for %s: ticket lookup returned an incomplete record",
                        ticket_id,
                    )
                    continue
                status = ticket.get("status")
                if status != "closed":
                    logger.info(
                        "Skipping context cleanup for %s: closure was not confirmed (status=%r)",
                        ticket_id,
                        status,
                    )
                    continue
            except Exception:
                logger.warning(
                    "Skipping context cleanup for %s: ticket closure could not be verified",
                    ticket_id,
                    exc_info=True,
                )
                continue

            count = await asyncio.to_thread(
                _cleanup_ticket_skill_snapshots,
                organization_resolver,
                ticket_id,
                SKILL_SOURCE_EPOCH_DIR,
            )
            if count:
                removed.append((ticket_id, count))
    return removed


def _cleanup_ticket_skill_snapshots(
    organization_resolver: Any, ticket_id: str, source_epoch_dir: str | Path
) -> int:
    from providers.skills.source_epoch import SourceEpoch

    removed = organization_resolver.cleanup_ticket(ticket_id)
    removed += SourceEpoch(
        source_epoch_dir,
        ticket_id=ticket_id,
    ).cleanup_ticket()
    return removed


async def _finish_agent_dispatch(
    dispatcher: Dispatcher, ticket_id: str, agent: Any
) -> None:
    """Complete ticket cleanup even if closing an agent or snapshot fails."""
    try:
        dispatcher.clear_agent(ticket_id)
        if agent is not None:
            try:
                await agent.close()
            except Exception:
                logger.exception("Failed to close agent for %s", ticket_id)
    finally:
        try:
            await _cleanup_closed_ticket_skill_context(dispatcher, ticket_id)
        finally:
            tasks = getattr(dispatcher, "_tasks", {})
            dispatch = tasks.get(ticket_id) if isinstance(tasks, dict) else None
            if getattr(dispatch, "_agentic_perf_cleanup_complete", False) is not True:
                await dispatcher.mark_done(ticket_id)
                logger.info("mark_done completed for %s", ticket_id)


async def _await_agent_dispatch_cleanup(
    dispatcher: Dispatcher, ticket_id: str, agent: Any
) -> None:
    """Keep the dispatch active until cleanup completes, despite cancellation."""
    counts = getattr(dispatcher, "_cleanup_counts", None)
    if not isinstance(counts, dict):
        counts = dispatcher._cleanup_counts = {}
    counts[ticket_id] = counts.get(ticket_id, 0) + 1
    try:
        contexts = getattr(dispatcher, "_trace_contexts", {})
        context = contexts.get(ticket_id) if isinstance(contexts, dict) else None
        token = bind_trace_context(context) if context is not None else None
        try:
            cleanup = asyncio.create_task(
                _finish_agent_dispatch(dispatcher, ticket_id, agent)
            )
        finally:
            if token is not None:
                reset_trace_context(token)
        await _await_cleanup(cleanup)
    finally:
        counts[ticket_id] -= 1
        if not counts[ticket_id]:
            counts.pop(ticket_id)
            tasks = getattr(dispatcher, "_cleanup_tasks", None)
            if isinstance(tasks, dict):
                completed = tasks.get(ticket_id)
                if completed is not None and completed.done():
                    tasks.pop(ticket_id)


async def run_agent_task(
    dispatcher: Dispatcher,
    status: str,
    ticket_id: str,
    config: OrchestratorConfig | None = None,
    agent_task_timeout: float = 0,
    ticket_data: dict | None = None,
):
    agent = None
    success = False
    trace_delivery_failed = False
    custom_fields_snapshot: dict[str, Any] | None = None
    raw_claim_id = dispatcher._claim_ids.get(ticket_id)
    claim_id = raw_claim_id if isinstance(raw_claim_id, str) and raw_claim_id else None
    mutation_headers = _mutation_headers(claim_id)

    try:
        if dispatcher.is_deposed():
            logger.info("Skipping agent task for %s after lease loss", ticket_id)
            return
        if status in (
            "preparing_platform",
            "awaiting_provision",
            "executing_benchmark",
        ):
            async with AuditedAsyncHTTPClient(
                timeout=10.0, headers=mutation_headers
            ) as client:
                response = await client.get(
                    f"{dispatcher.store_url}/api/v1/tickets/{ticket_id}"
                )
                response.raise_for_status()
                current_ticket = response.json()
                if current_ticket.get("status") != status:
                    return
                if _resource_reconciliation_required_before_resume(
                    status, current_ticket
                ):
                    transition = await client.post(
                        f"{dispatcher.store_url}/api/v1/tickets/{ticket_id}/transition",
                        json={
                            "status": "awaiting_hardware",
                            "comment": (
                                "The active allocation requires reconciliation "
                                f"before resuming {status}; returning to resource "
                                "allocation."
                            ),
                        },
                    )
                    transition.raise_for_status()
                    return

        ticket_secrets = dispatcher._get_secrets_for_ticket(ticket_data)
        agent_type = STATUS_AGENT_MAP.get(status, "")
        ticket_skill_provider = await dispatcher.get_skill_provider_for_ticket(
            ticket_id, agent_type
        )
        api_key = (
            await _resolve_api_key_secret(config, agent_type, ticket_secrets)
            if config
            else None
        )
        snapshot_factory = (
            _make_llm_factory(
                config,
                api_keys={agent_type: api_key} if api_key is not None else {},
            )
            if config
            else None
        )
        snapshot_iterations = config.get_agent_max_iterations if config else None
        agent = dispatcher.create_agent(
            status,
            ticket_data=ticket_data,
            llm_factory=snapshot_factory,
            iterations_factory=snapshot_iterations,
            secrets_provider=ticket_secrets,
            skill_provider=ticket_skill_provider,
        )
        if agent is None:
            return

        if hasattr(agent, "set_fence_context"):
            agent.set_fence_context(
                dispatcher._session_id,
                dispatcher._fencing_epoch,
                claim_id,
            )

        if getattr(agent, "trace_context", None) is None:
            agent.trace_context = dispatcher._trace_contexts.get(ticket_id)
        if hasattr(agent, "_trace"):
            agent._trace.client = dispatcher._trace.client

        dispatcher.set_agent(ticket_id, agent)

        agent._iteration_agent_type = STATUS_AGENT_MAP.get(status, "")

        if config and hasattr(agent, "DEFAULT_GLOBAL_MAX_ITERATIONS"):
            agent.DEFAULT_GLOBAL_MAX_ITERATIONS = config.global_max_iterations

        legacy_budget_pending = False
        # Investigation tickets get unlimited iterations for
        # all agents — convergence gates and budget guardrails
        # handle termination, not arbitrary iteration caps.
        # Without this, agents like the benchmark agent exhaust
        # their default max_iterations re-reading skills and
        # host state on each investigation loop-back.
        try:
            async with AuditedAsyncHTTPClient(
                timeout=10.0, headers=_auth_headers()
            ) as client:
                r = await client.get(
                    f"{dispatcher.store_url}/api/v1/tickets/{ticket_id}"
                )
                if r.status_code == 200:
                    cf = r.json().get("custom_fields")
                    if isinstance(cf, dict):
                        # Agents can commit results or external-operation IDs
                        # without changing status or advancing the plan.
                        custom_fields_snapshot = copy.deepcopy(
                            _agent_progress_fields(cf)
                        )
                    else:
                        cf = {}
                    if cf.get("investigation_ledger") or cf.get("anomaly_context"):
                        agent.max_iterations = 0
                    if (
                        cf.get("max_iterations_override") is not None
                        and "iteration_budget" not in cf
                    ):
                        legacy_budget_pending = True
                        migration = await client.post(
                            f"{dispatcher.store_url}/api/v1/tickets/{ticket_id}/iteration-extensions",
                            json={
                                "additional_iterations": 0,
                                "request_id": "migrate-legacy-iterations",
                            },
                            headers=mutation_headers,
                        )
                        migration.raise_for_status()
                        cf = migration.json().get("custom_fields", {})
                        legacy_budget_pending = False
                    llm_override = cf.get("llm_override")
                    if llm_override and config:
                        agent_type = STATUS_AGENT_MAP.get(status, "")
                        agent_cfg = config.get_agent_llm_config(agent_type)
                        agent_provider = (
                            agent_cfg.get("provider") or config.llm_provider
                        )
                        override_provider = (
                            llm_override.get("provider") or agent_provider
                        )
                        override_api_key = (
                            api_key
                            if _provider_family(override_provider)
                            == _provider_family(agent_provider)
                            else None
                        )
                        override_llm = _make_llm_provider(
                            config,
                            provider=override_provider,
                            model=llm_override.get("model", ""),
                            api=llm_override.get("api", ""),
                            api_key=override_api_key,
                        )
                        override_llm.default_timeout = config.get_agent_llm_timeout(
                            agent_type,
                            model=llm_override.get("model") or config.llm_model,
                        )
                        override_effort = llm_override.get("reasoning_effort")
                        if override_effort:
                            override_llm.reasoning_effort = override_effort
                        override_max_tokens = llm_override.get("max_tokens")
                        if override_max_tokens:
                            override_llm.max_tokens = int(override_max_tokens)
                        override_timeout = llm_override.get("timeout")
                        if override_timeout is not None:
                            try:
                                if isinstance(override_timeout, bool):
                                    raise TypeError("timeout must not be boolean")
                                t = float(override_timeout)
                                if math.isnan(t) or math.isinf(t) or t < 0:
                                    raise ValueError(
                                        f"timeout must be finite and"
                                        f" non-negative, got {t}"
                                    )
                                override_llm.default_timeout = t
                                logger.info(
                                    f"Timeout override for {ticket_id}:"
                                    f" {override_llm.default_timeout}s"
                                )
                            except (ValueError, TypeError, OverflowError):
                                logger.warning(
                                    f"Invalid timeout override for"
                                    f" {ticket_id}: {override_timeout!r}"
                                )
                        agent.llm = override_llm
                        logger.info(
                            f"LLM override for {ticket_id}:"
                            f" provider={llm_override.get('provider', '')}"
                            f" model={llm_override.get('model', '')}"
                        )

        except Exception:
            if legacy_budget_pending:
                logger.exception("Cannot materialize iteration grant for %s", ticket_id)
                return
            # Model overrides remain optional when the config read fails.

        # Retire pending plan steps when entering synthesis.
        # When an investigation concludes early (e.g., review
        # refutes hypothesis before all steps run), remaining
        # steps stay "pending" which misleads the synthesis
        # agent into thinking the investigation is incomplete.
        if status == "synthesizing_results":
            try:
                async with AuditedAsyncHTTPClient(
                    timeout=10.0, headers=_auth_headers()
                ) as client:
                    r = await client.get(
                        f"{dispatcher.store_url}/api/v1/tickets/{ticket_id}"
                    )
                    if r.status_code == 200:
                        cf = r.json().get("custom_fields", {})
                        plan = cf.get("execution_plan") or {}
                        steps = plan.get("steps") or []
                        changed = False
                        for s in steps:
                            if s.get("status") == "pending":
                                s["status"] = "skipped"
                                changed = True
                        if changed:
                            await client.patch(
                                f"{dispatcher.store_url}/api/v1/tickets/{ticket_id}/fields",
                                json={"fields": {"execution_plan": plan}},
                            )
            except Exception:
                logger.warning(
                    "Failed to retire pending plan steps for %s",
                    ticket_id,
                    exc_info=True,
                )

        # Jumpstarter: resolve image URLs before platform
        # setup. This is a deterministic HTTP lookup — no
        # LLM needed. Runs for both preparing_platform
        # (new path) and awaiting_provision (legacy/direct).
        if status in ("preparing_platform", "awaiting_provision"):
            from orchestrator.config import _load_config_file

            # Lifecycle writes must carry the complete claim fence.
            # Session/epoch without the ticket claim ID are rejected,
            # while omitting all fencing headers would permit a
            # deposed worker to update the ticket.
            _lifecycle_headers = dispatcher._auth_headers()
            _claim_id = dispatcher._claim_ids.get(ticket_id)
            if _claim_id:
                _lifecycle_headers["X-Agentic-Perf-Claim-Id"] = _claim_id
            await _resolve_jumpstarter_images(
                dispatcher.store_url,
                ticket_id,
                auth_headers=_lifecycle_headers,
                image_config=_load_config_file().get("jumpstarter_images", {}),
            )

        if dispatcher.is_deposed():
            logger.info("Not starting agent for %s after lease loss", ticket_id)
            return
        context_token = (
            bind_trace_context(agent.trace_context)
            if getattr(agent, "trace_context", None) is not None
            else None
        )
        try:
            if agent_task_timeout > 0:
                try:
                    await asyncio.wait_for(
                        agent.run(ticket_id), timeout=agent_task_timeout
                    )
                    success = True
                except asyncio.TimeoutError:
                    logger.error(
                        f"Agent task timed out for {ticket_id} after {agent_task_timeout}s"
                    )
                    # The timeout is an observed orchestration outcome even if the
                    # follow-up state transition cannot reach the state store.
                    # Record it first so the audit trail does not depend on that
                    # separate network operation succeeding.
                    if dispatcher.events:
                        dispatcher.events.emit(
                            ticket_id,
                            "orchestrator",
                            "agent_error",
                            {
                                "reason": "agent_task_timeout",
                                "timeout_seconds": agent_task_timeout,
                            },
                        )
                    await _transition_to_guidance(
                        dispatcher.store_url,
                        ticket_id,
                        f"Agent task timed out after {agent_task_timeout}s",
                        event_bus=dispatcher.events,
                        claim_id=claim_id,
                    )
            else:
                await agent.run(ticket_id)
                success = True
        finally:
            if context_token is not None:
                reset_trace_context(context_token)

        if config:
            try:
                async with AuditedAsyncHTTPClient(
                    timeout=10.0, headers=mutation_headers
                ) as client:
                    # Iteration grants are durable ticket allowances. Only the
                    # one-dispatch model override is retired here.
                    clear_fields: dict[str, Any] = {"llm_override": None}

                    await client.patch(
                        f"{dispatcher.store_url}/api/v1/tickets/{ticket_id}/fields",
                        json={"fields": clear_fields},
                    )
            except Exception:
                pass
    except asyncio.CancelledError:
        cancel_reason = _cancellation_reason(dispatcher, ticket_id)
        logger.warning(
            "Agent cancelled on ticket %s (status=%s): %s",
            ticket_id,
            status,
            cancel_reason,
        )
        cancellation_reason = _cancellation_guidance_reason(cancel_reason)
        cancellation_context = _cancellation_trace_context(
            dispatcher, agent, ticket_id, status
        )
        cancellation_context_token = bind_trace_context(cancellation_context)
        # The lost claim ID cannot authorize recovery. Leader-only fencing
        # permits this write only if this process remains the active leader
        # and no live claim now owns the ticket.
        cancellation_headers = (
            _mutation_headers(None)
            if cancellation_reason == "claim_lost"
            else mutation_headers
        ) | trace_headers(cancellation_context)
        try:
            async with AuditedAsyncHTTPClient(
                timeout=10.0, headers=cancellation_headers
            ) as client:
                # Check if ticket was already force-closed before
                # trying to transition — avoids reopening a closed
                # ticket.
                r = await client.get(
                    f"{dispatcher.store_url}/api/v1/tickets/{ticket_id}",
                )
                if r.status_code == 200:
                    current = r.json().get("status", "")
                    if current == "closed":
                        logger.info(
                            f"Ticket {ticket_id} already closed,"
                            " skipping post-cancel transition"
                        )
                    else:
                        fields = {
                            "interrupted": True,
                            "guidance_summary": _build_cancellation_guidance_summary(
                                r.json(),
                                status,
                                cancellation_reason,
                                agent_identity=getattr(agent, "agent_name", None),
                            ),
                        }
                        response = await client.patch(
                            f"{dispatcher.store_url}/api/v1/tickets/{ticket_id}/fields",
                            json={"fields": fields},
                        )
                        response.raise_for_status()
                        response = await client.post(
                            f"{dispatcher.store_url}/api/v1/tickets/{ticket_id}/transition",
                            json={
                                "status": "awaiting_customer_guidance",
                                "comment": cancel_reason,
                            },
                        )
                        response.raise_for_status()
        except (asyncio.CancelledError, httpx.HTTPStatusError) as exc:
            # 409 (claim lost) and CancelledError are expected during
            # shutdown — the agent was interrupted because the claim
            # expired or the orchestrator lease was lost.
            if (
                isinstance(exc, httpx.HTTPStatusError)
                and exc.response.status_code != 409
            ):
                logger.exception(
                    "Failed to record cancellation guidance for ticket %s",
                    ticket_id,
                )
            else:
                logger.info(
                    "Cancellation guidance skipped for %s (claim lost)",
                    ticket_id,
                )
        except Exception:
            logger.exception(
                "Failed to record cancellation guidance for ticket %s", ticket_id
            )
        finally:
            reset_trace_context(cancellation_context_token)
        if dispatcher.events:
            dispatcher.events.emit(
                ticket_id,
                f"{status}-agent",
                "agent_stopped",
                {"mode": "hard"},
            )
    except (HITLDriftError, AgentAbortedError):
        logger.info(
            f"Agent cleanly unwound after ticket drift on "
            f"{ticket_id} (status={status}) — no transition needed"
        )
    except TraceDeliveryError as exc:
        success = False
        trace_delivery_failed = True
        logger.warning(
            "Trace delivery failed for %s (status=%s); checking committed progress "
            "before retry: %s",
            ticket_id,
            status,
            exc,
        )
    except Exception as e:
        logger.exception(f"Agent failed on ticket {ticket_id} (status={status})")
        err_msg = str(e).lower()
        if (
            "resource_exhausted" in err_msg
            or "rate limit" in err_msg
            or "429" in err_msg
        ):
            reason = "Agent encountered sustained API rate limits (RESOURCE_EXHAUSTED). Pausing ticket for guidance."
        else:
            reason = f"Agent failed with an unhandled exception: {e}"
        try:
            await _transition_to_guidance(
                dispatcher.store_url,
                ticket_id,
                reason,
                event_bus=dispatcher.events,
                claim_id=claim_id,
            )
        except Exception:
            logger.exception(
                f"Failed to transition failed ticket {ticket_id} to guidance"
            )
    finally:
        try:
            logger.info(f"run_agent_task finally block for {ticket_id}")

            deposed = dispatcher.is_deposed()
            plan_managed = status in PLAN_AGENT_STATUS.values()
            logger.info(
                "Completion gate for %s: success=%s deposed=%s plan_managed=%s status=%s",
                ticket_id,
                success,
                deposed,
                plan_managed,
                status,
            )
            if success and not deposed and plan_managed:
                try:
                    await _advance_plan(
                        dispatcher.store_url,
                        ticket_id,
                        status,
                        event_bus=dispatcher.events,
                        claim_id=dispatcher._claim_ids.get(ticket_id),
                    )
                except Exception as plan_exc:
                    if isinstance(plan_exc, TraceDeliveryError):
                        trace_delivery_failed = True
                    logger.exception(f"_advance_plan failed for {ticket_id}")

            # Debug halt for triage: triage_pending is not in
            # PLAN_AGENT_STATUS, so _advance_plan never runs for it.
            # The triage agent transitions the ticket to awaiting_hardware
            # itself; we force-close here if stop_after_step == "triage".
            if success and not deposed and status == "triage_pending":
                try:
                    async with AuditedAsyncHTTPClient(
                        timeout=10.0, headers=mutation_headers
                    ) as _stop_client:
                        r = await _stop_client.get(
                            f"{dispatcher.store_url}/api/v1/tickets/{ticket_id}"
                        )
                        if r.status_code == 200:
                            stop_after = (
                                r.json().get("custom_fields", {}).get("stop_after_step")
                            )
                            if stop_after == "triage":
                                await _stop_client.post(
                                    f"{dispatcher.store_url}"
                                    f"/api/v1/tickets/{ticket_id}/comments",
                                    json={
                                        "author": "orchestrator",
                                        "body": (
                                            "**Debug halt:** `stop_after_step=triage` — "
                                            "closing after triage step as requested."
                                        ),
                                    },
                                )
                                await _stop_client.post(
                                    f"{dispatcher.store_url}"
                                    f"/api/v1/tickets/{ticket_id}/force-close",
                                )
                                logger.info(
                                    f"stop_after_step=triage: closed {ticket_id}"
                                )
                except Exception:
                    logger.exception(
                        f"stop_after_step triage check failed for {ticket_id}"
                    )

            try:
                await _record_dispatch_retry_outcome(
                    dispatcher,
                    ticket_id,
                    status,
                    claim_id=claim_id,
                    trace_delivery_failed=trace_delivery_failed,
                    custom_fields_snapshot=custom_fields_snapshot,
                )
            except Exception:
                logger.exception(
                    "Could not update dispatch retry state for %s at %s",
                    ticket_id,
                    status,
                )

        finally:
            await _await_agent_dispatch_cleanup(dispatcher, ticket_id, agent)


def _cancellation_guidance_reason(cancel_reason: str) -> str:
    """Map the cancellation cause to the stable guidance reason."""
    if cancel_reason == "Agent stopped by user request":
        return "hard_stop"
    if cancel_reason == "Agent stopped: orchestrator claim lost":
        return "claim_lost"
    return "task_cancelled"


def _cancellation_trace_context(
    dispatcher: Dispatcher,
    agent: Any,
    ticket_id: str,
    status: str,
) -> TraceContext:
    """Restore the ticket context after the agent's context token is reset."""
    context = getattr(agent, "trace_context", None)
    if not isinstance(context, TraceContext):
        contexts = getattr(dispatcher, "_trace_contexts", None)
        context = contexts.get(ticket_id) if isinstance(contexts, dict) else None
    if not isinstance(context, TraceContext):
        agent_id = getattr(agent, "agent_name", None)
        if not isinstance(agent_id, str) or not agent_id:
            agent_id = STATUS_AGENT_MAP.get(status, status) or "orchestrator"
        context = new_trace_context(ticket_id=ticket_id, agent_id=agent_id)
    elif context.ticket_id != ticket_id:
        context = context.model_copy(update={"ticket_id": ticket_id})
    return context


def _build_cancellation_guidance_summary(
    ticket: dict[str, Any],
    status: str,
    reason: str,
    *,
    agent_identity: str | None = None,
) -> dict[str, Any]:
    """Build a guidance summary for a cancelled running agent.

    Only comments authored by the running agent are included. If its identity
    is unavailable, omit comment context rather than risk attributing a
    multi-user comment to the agent.

    A recorded ``last_subprocess_kill_reason`` is surfaced here because a
    stale-task cancellation ends the agent before it can report the reason
    itself.
    """
    agent = STATUS_AGENT_MAP.get(status, "unknown")

    comments = ticket.get("comments", [])
    last_agent_message = ""
    if isinstance(agent_identity, str) and agent_identity:
        for comment in reversed(comments):
            author = comment.get("author", "")
            body = comment.get("body", "")
            is_agent_comment = author == agent_identity or (
                isinstance(author, str) and author.startswith(f"{agent_identity}/")
            )
            if is_agent_comment and isinstance(body, str) and body:
                last_agent_message = body[:2000]
                break

    custom_fields = ticket.get("custom_fields", {})
    benchmark_results = custom_fields.get("benchmark_results")
    partial_context = ""
    if benchmark_results:
        partial_context = " Partial benchmark results are available in the ticket."

    kill_context = ""
    if isinstance(custom_fields, dict):
        kill_reason = custom_fields.get("last_subprocess_kill_reason")
        formatted = format_kill_reason(kill_reason)
        if formatted:
            kill_context = f" {formatted}"

    details = f"The {agent} agent was interrupted before it could complete."
    if last_agent_message:
        # Truncate to keep the summary concise
        snippet = last_agent_message[:500]
        details += f" Last agent activity: {snippet}"
    details += kill_context
    if partial_context:
        details += partial_context

    return {
        "agent": agent,
        "reason": reason,
        "details": details,
        "suggested_actions": [
            "Retry — re-dispatch the ticket to resume from the current stage",
            "Review partial results if any benchmark data was collected",
            "Abort if the investigation is no longer needed",
        ],
    }


async def _transition_to_guidance(
    store_url: str,
    ticket_id: str,
    comment: str,
    event_bus: EventBus | None = None,
    claim_id: str | None = None,
) -> None:
    """Transition a ticket to awaiting_customer_guidance.

    Used by orchestrator-level error handlers (stale watchdog,
    task timeout) that operate outside an agent context.
    """

    trace_context = current_trace_context() or new_trace_context(
        ticket_id=ticket_id, agent_id="orchestrator"
    )
    context_token = bind_trace_context(trace_context)
    try:
        async with AuditedAsyncHTTPClient(
            timeout=10.0, headers=_mutation_headers(claim_id)
        ) as client:
            await client.post(
                f"{store_url}/api/v1/tickets/{ticket_id}/transition",
                json={
                    "status": "awaiting_customer_guidance",
                    "comment": comment,
                },
            )
    except Exception:
        logger.exception(
            f"Failed to transition {ticket_id} to awaiting_customer_guidance"
        )
    finally:
        reset_trace_context(context_token)


async def _check_stale_tasks(
    dispatcher: Dispatcher,
    event_bus: EventBus,
    stale_timeout: float,
    store_url: str,
) -> None:
    """Cancel agent tasks with no events for too long.

    Detects agents stuck on unresponsive LLM calls, hung SSH
    connections, or infinite loops that don't emit events.

    Uses the trace store latest event time as the staleness
    signal.  The trace store is a shared SQLite DB that sees
    events from both the orchestrator and MCP child processes
    (heartbeats, tool calls, tool results).  Store-side ``state``
    events are ignored: claim renewal writes one every lease
    interval and would otherwise mask a stuck agent.  When a
    dispatch has no such events yet, the dispatch start time is
    used so a task that never reports is still evaluated.

    Always skips tickets in awaiting_customer_guidance — the
    agent is waiting for user input which can take arbitrarily
    long.

    Cleans up leaked active_tasks entries for closed tickets
    (e.g. after force_close while an agent was running).
    """

    now = time.time()
    # Claim renewal is a timer-driven store mutation, not agent
    # activity; counting it as activity would mask a stuck agent.
    # llm_request is intent-to-call, emitted immediately before the
    # await that can freeze on a stalled LLM connection — counting it
    # would reset the staleness clock with the very event that
    # precedes the freeze (#1341). llm_response and tool events remain
    # the confirmed-progress signals; every LLM call is bounded by the
    # provider timeout, and config validation ensures the stale
    # threshold exceeds it, so a healthy in-flight call is not
    # falsely expired.
    excluded_state_targets = ("renew_claim", "claim_fence")
    # #1364: this watchdog polls every active ticket on every cycle; its
    # read-only GETs are observations of state the orchestrator already
    # holds, and one trace event per poll dominated the spool backlog
    # (74% of a 24-hour run's 51,720 undelivered events). Suppress the
    # read events; any mutating request on this client still traces.
    excluded_event_phases = ("llm_request",)
    async with AuditedAsyncHTTPClient(
        timeout=5.0,
        headers=_auth_headers(),
        trace_api_events=False,
    ) as client:
        for tid, task in list(dispatcher.active_tasks().items()):
            # Trace store: shared SQLite DB sees events from
            # both parent and child processes.
            try:
                trace_ts = await asyncio.to_thread(
                    event_bus.latest_trace_event_time,
                    tid,
                    exclude_state_targets=excluded_state_targets,
                    exclude_event_phases=excluded_event_phases,
                )
            except Exception:
                trace_ts = None
            if trace_ts is None:
                trace_ts = dispatcher.task_started_at(tid)
            if not isinstance(trace_ts, (int, float)):
                continue

            last_activity = trace_ts
            ticket_status = None
            try:
                r = await client.get(f"{store_url}/api/v1/tickets/{tid}")
                if r.status_code == 200:
                    ticket_data = r.json()
                    ticket_status = ticket_data.get("status", "")
                    if ticket_status == "closed":
                        logger.info(
                            f"Cleaning up active_tasks entry for closed ticket {tid}"
                        )
                        if task.done():
                            if not getattr(
                                task, "_agentic_perf_cleanup_complete", False
                            ):
                                await dispatcher.mark_done(tid)
                        else:
                            # The dispatch owns its claim until cancellation has
                            # stopped the agent and its finalizer has completed.
                            task.cancel()
                        continue
            except Exception:
                pass

            idle_seconds = now - last_activity
            if idle_seconds > stale_timeout:
                if ticket_status == "awaiting_customer_guidance":
                    logger.debug(
                        f"Skipping stale check for {tid}: ticket is awaiting user input"
                    )
                    continue

                logger.warning(
                    f"Stale task detected for {tid}:"
                    f" no events for {idle_seconds:.0f}s"
                    f" (threshold: {stale_timeout:.0f}s)"
                    f" — recording kill reason and cancelling task"
                )

                # Record kill reason to custom_fields before cancelling the
                # task.  We deliberately await this PATCH so the state store
                # commits the reason before t.cancel() is called — the agent
                # reads custom_fields after the subprocess exits, so there is
                # no race as long as the write precedes the signal.
                claim_id = dispatcher._claim_ids.get(tid)
                try:
                    async with AuditedAsyncHTTPClient(
                        timeout=2.0, headers=_mutation_headers(claim_id)
                    ) as kill_client:
                        resp = await kill_client.patch(
                            f"{store_url}/api/v1/tickets/{tid}/fields",
                            json={
                                "fields": {
                                    "last_subprocess_kill_reason": {
                                        "code": "stale_task_timeout",
                                        "timestamp": round(now),
                                        "idle_seconds": round(idle_seconds),
                                        "threshold_seconds": round(stale_timeout),
                                        "mechanism": "orchestrator_stale_task_detector",
                                    }
                                }
                            },
                        )
                        resp.raise_for_status()
                except Exception:
                    logger.warning(
                        f"Failed to record kill reason for {tid} "
                        f"(proceeding with cancellation)",
                        exc_info=True,
                    )

                event_bus.emit(
                    tid,
                    "orchestrator",
                    "agent_error",
                    {
                        "reason": "stale_task_cancelled",
                        "idle_seconds": round(idle_seconds),
                        "threshold_seconds": round(stale_timeout),
                    },
                )
                await _transition_to_guidance(
                    store_url,
                    tid,
                    f"Agent task cancelled: no activity for"
                    f" {round(idle_seconds)}s (threshold:"
                    f" {round(stale_timeout)}s)",
                    event_bus=event_bus,
                    claim_id=dispatcher._claim_ids.get(tid),
                )
                task.cancel()


async def _block_absent_suite(
    store_url: str,
    ticket_id: str,
    event_bus: EventBus | None = None,
) -> bool:
    """Transition an absent-suite ticket to awaiting_customer_guidance.

    Returns True if the transition succeeded, False otherwise.
    """
    try:
        # Use auth-only headers — no orchestrator fencing.
        # This is an internal orchestrator action, not a dispatched
        # agent write.  Sending session+epoch without a claim ID
        # triggers a 409 "invalid mutation fence" from the fencing
        # middleware.
        token = os.environ.get("AGENTIC_PERF_API_TOKEN", "")
        auth_only = {"Authorization": f"Bearer {token}"} if token else {}
        async with AuditedAsyncHTTPClient(timeout=10.0, headers=auth_only) as client:
            suite = ""
            try:
                r = await client.get(f"{store_url}/api/v1/tickets/{ticket_id}")
                suite = (
                    r.json().get("custom_fields", {}).get("benchmark_suite", "unknown")
                )
            except Exception:
                pass
            comment_r = await client.post(
                f"{store_url}/api/v1/tickets/{ticket_id}/comments",
                json={
                    "author": "orchestrator",
                    "body": (
                        f"**Blocked:** No automation harness supports the "
                        f"'{suite}' benchmark. The ticket cannot proceed "
                        f"to hardware allocation.\n\n"
                        f"Please specify a supported benchmark or harness, "
                        f"or configure the harness that provides this "
                        f"benchmark."
                    ),
                },
            )
            if comment_r.status_code >= 300:
                logger.warning(
                    "Failed to post absent-suite comment on %s: %s",
                    ticket_id,
                    comment_r.status_code,
                )
            transition_r = await client.post(
                f"{store_url}/api/v1/tickets/{ticket_id}/transition",
                json={
                    "status": "awaiting_customer_guidance",
                    "comment": (
                        "Absent benchmark suite \u2014 no harness can run this"
                    ),
                },
            )
            if transition_r.status_code >= 300:
                logger.error(
                    "Failed to transition absent-suite ticket %s: %s %s",
                    ticket_id,
                    transition_r.status_code,
                    transition_r.text[:200],
                )
                return False
            return True
    except Exception:
        logger.exception("_block_absent_suite failed for %s", ticket_id)
        return False


# Tickets already transitioned for absent_suite.  Prevents the
# orchestrator from retrying the transition every poll cycle when
# the ticket has already been blocked (or the transition succeeded
# but the ticket hasn't been re-fetched yet).
_absent_suite_blocked: set[str] = set()

# Jumpstarter lifecycle functions extracted to
# providers/resource/jumpstarter_lifecycle.py
from providers.resource.jumpstarter_lifecycle import (
    release_lease_for_ticket as _release_jumpstarter_lease,
)
from providers.resource.jumpstarter_lifecycle import (
    resolve_images as _resolve_jumpstarter_images,
)
from providers.resource.jumpstarter_lifecycle import (
    sweep_orphaned_leases as _sweep_orphaned_leases,
)


async def _redirect_to_investigation(
    store_url: str,
    ticket_id: str,
    event_bus: EventBus | None = None,
) -> None:
    """Redirect a ticket from awaiting_hardware to gathering_context.

    Code-enforced invariant: tickets with anomaly_context belong
    on the investigation path. If triage routed to the ad-hoc
    path, the orchestrator corrects it here.
    """

    async with AuditedAsyncHTTPClient(
        timeout=10.0, headers=_mutation_headers(None)
    ) as client:
        await client.post(
            f"{store_url}/api/v1/tickets/{ticket_id}/comments",
            json={
                "author": "orchestrator",
                "body": (
                    "**Investigation redirect:** Ticket has "
                    "anomaly_context but was routed to the "
                    "ad-hoc path. Redirecting to the "
                    "investigation path (gathering_context) "
                    "for proper convergence tracking."
                ),
            },
        )
        await client.post(
            f"{store_url}/api/v1/tickets/{ticket_id}/transition",
            json={
                "status": "gathering_context",
                "comment": (
                    "Code-enforced redirect: anomaly_context → investigation path"
                ),
            },
        )
        if event_bus:
            event_bus.emit(
                ticket_id,
                "orchestrator",
                "investigation_redirect",
                {
                    "from": "awaiting_hardware",
                    "to": "gathering_context",
                    "reason": "anomaly_context present",
                },
            )
    logger.info(f"[investigation-redirect] {ticket_id} redirected to gathering_context")


HANDOFF_RETRY_STATUS = {
    "awaiting_provision": "awaiting_hardware",
    "executing_benchmark": "awaiting_provision",
    "awaiting_review": "executing_benchmark",
    "evaluating_convergence": "executing_benchmark",
}


async def _block_handoff_failed(
    store_url: str,
    ticket_id: str,
    reason: str,
    current_status: str = "",
    event_bus: EventBus | None = None,
) -> bool:
    """Attempt to recover a handoff-blocked ticket to HITL.

    Returns True if the ticket was successfully transitioned to
    awaiting_customer_guidance, False if the transition failed.
    """
    retry_status = HANDOFF_RETRY_STATUS.get(current_status)

    async with AuditedAsyncHTTPClient(
        timeout=10.0, headers=_mutation_headers(None)
    ) as client:
        if retry_status:
            rewind_comment = (
                f"Rewinding to {retry_status} so the agent"
                f" can retry after user guidance"
            )
            resp = await client.post(
                f"{store_url}/api/v1/tickets/{ticket_id}/transition",
                json={"status": retry_status, "comment": rewind_comment},
            )
            if resp.status_code >= 400:
                logger.warning(
                    "Rewind %s → %s failed (HTTP %d) for %s; "
                    "will transition directly to awaiting_customer_guidance",
                    current_status,
                    retry_status,
                    resp.status_code,
                    ticket_id,
                )
        # This lookup only improves the failure log; a store read error must
        # not prevent the HITL recovery attempt or stop the poll loop.
        actual_status = current_status
        try:
            ticket_resp = await client.get(
                f"{store_url}/api/v1/tickets/{ticket_id}",
            )
            if ticket_resp.status_code == 200:
                actual_status = ticket_resp.json().get("status", current_status)
        except Exception:
            logger.warning(
                "Could not re-fetch %s after handoff rewind; using known status %s",
                ticket_id,
                current_status,
                exc_info=True,
            )
        await client.post(
            f"{store_url}/api/v1/tickets/{ticket_id}/comments",
            json={
                "author": "orchestrator",
                "body": (
                    f"**Handoff blocked:** {reason}\n\n"
                    f"The previous agent's results do not meet the "
                    f"preconditions for the next stage. The ticket is "
                    f"paused for guidance."
                ),
            },
        )
        block_comment = f"Handoff validation failed: {reason}"
        hitl_resp = await client.post(
            f"{store_url}/api/v1/tickets/{ticket_id}/transition",
            json={
                "status": "awaiting_customer_guidance",
                "comment": block_comment,
            },
        )
        if hitl_resp.status_code >= 400:
            logger.error(
                "HITL transition to awaiting_customer_guidance failed "
                "(HTTP %d) for %s from status %s — will retry",
                hitl_resp.status_code,
                ticket_id,
                actual_status,
            )
            return False
    return True


async def _process_stop_requests(
    dispatcher: Dispatcher,
    store_url: str,
    dispatched_tickets: list[dict[str, Any]] | None = None,
) -> None:
    try:
        async with AuditedAsyncHTTPClient(
            timeout=10.0, headers=_auth_headers()
        ) as client:
            if dispatched_tickets is not None:
                tickets = dispatched_tickets
            else:
                r = await client.get(f"{store_url}/api/v1/tickets")
                if r.status_code != 200:
                    return
                tickets = r.json()
            for ticket in tickets:
                stop_req = ticket.get("custom_fields", {}).get(
                    "stop_requested",
                )
                if not stop_req:
                    continue
                tid = ticket["id"]
                # Stop requests are ticket-scoped mutations even when no
                # agent task is active, so establish a fresh causal root.
                getattr(client, "_client", client).headers.update(
                    trace_headers(
                        new_trace_context(ticket_id=tid, agent_id="orchestrator")
                    )
                )
                mode = stop_req.get("mode", "graceful")
                if mode == "hard":
                    # Hard stop: cancel the agent task (if any) AND
                    # force-close the ticket. Both steps are needed
                    # because force_close only changes ticket status
                    # — it doesn't notify the dispatcher to kill the
                    # running asyncio task.
                    if dispatcher.is_active(tid):
                        # run_agent_task owns cleanup after its cancellation
                        # handler reads the user-stop reason and exits.
                        dispatcher.stop_agent(tid, "hard")
                        logger.info(f"Cancelled agent task for {tid}")
                    resp = await client.post(
                        f"{store_url}/api/v1/tickets/{tid}/force-close",
                    )
                    if resp.status_code == 200:
                        logger.info(f"Force-closed ticket {tid}")
                    elif resp.status_code == 404:
                        logger.warning(f"Ticket {tid} not found during force-close")
                    else:
                        resp.raise_for_status()
                elif dispatcher.is_active(tid):
                    dispatcher.stop_agent(tid, "graceful")
                    logger.info(f"Graceful stop requested for {tid}")
                else:
                    resp = await client.post(
                        f"{store_url}/api/v1/tickets/{tid}/transition",
                        json={
                            "status": "awaiting_customer_guidance",
                            "comment": "Graceful stop requested — ticket paused",
                        },
                    )
                    if resp.status_code in (400, 409):
                        resp = await client.post(
                            f"{store_url}/api/v1/tickets/{tid}/force-close",
                        )
                        resp.raise_for_status()
                        logger.info(
                            f"Force-closed non-active ticket {tid}"
                            " (transition not allowed)"
                        )
                    else:
                        resp.raise_for_status()
                        logger.info(f"Paused non-active ticket {tid}")
                await client.patch(
                    f"{store_url}/api/v1/tickets/{tid}/fields",
                    json={"fields": {"stop_requested": None}},
                )
    except Exception:
        logger.exception("Failed to process stop requests")


def _maybe_start_introspection(
    dispatcher: Dispatcher,
    config: OrchestratorConfig,
    ticket: dict[str, Any],
    ticket_id: str,
) -> None:
    """Start introspection for a ticket if enabled and not already running.

    Introspection is enabled when either:
    1. Global config: introspection.enabled = true (or env var), OR
    2. Per-ticket: custom_fields.introspection_enabled = true

    Per-ticket custom_fields.introspection_enabled = false explicitly
    disables introspection even when globally enabled.
    """
    if dispatcher.is_deposed():
        return
    if dispatcher.is_introspection_active(ticket_id):
        return
    if ticket_id in dispatcher._introspection_starting:
        return

    cf = ticket.get("custom_fields", {})
    per_ticket = cf.get("introspection_enabled")

    # Per-ticket override takes precedence.
    if per_ticket is False:
        return
    if per_ticket is not True and not config.introspection_enabled:
        return

    if dispatcher._introspection_llm:
        intro_cfg = config.get_agent_llm_config("introspection")
        if intro_cfg.get("api_key_secret") is not None:
            dispatcher._introspection_starting.add(ticket_id)
            task = asyncio.create_task(
                _start_introspection_with_secret(
                    dispatcher,
                    config,
                    ticket,
                    ticket_id,
                ),
                name=f"introspection-llm-setup-{ticket_id}",
            )
            dispatcher.track_introspection_setup(ticket_id, task)
            return

    if dispatcher._introspection_llm:
        # Use the same current config snapshot as the ticket's other agents.
        started = dispatcher.start_introspection(
            ticket_id, llm_factory=_make_llm_factory(config)
        )
    else:
        started = dispatcher.start_introspection(ticket_id)
    if started:
        logger.info(f"Introspection started for {ticket_id}")


async def _start_introspection_with_secret(
    dispatcher: Dispatcher,
    config: OrchestratorConfig,
    ticket: dict[str, Any],
    ticket_id: str,
) -> None:
    """Resolve an introspection credential before creating its LLM client."""
    api_key = None
    try:
        secrets_provider = dispatcher._get_secrets_for_ticket(ticket)
        api_key = await _resolve_api_key_secret(
            config,
            "introspection",
            secrets_provider,
        )
        factory = _make_llm_factory(
            config,
            api_keys={"introspection": api_key} if api_key is not None else {},
        )
        if dispatcher.start_introspection(ticket_id, llm_factory=factory):
            logger.info("Introspection started for %s", ticket_id)
    except Exception as exc:
        failure = (
            f"provider setup failed ({type(exc).__name__})"
            if api_key is not None
            else str(exc)
        )
        logger.error(
            "Could not start introspection for %s: %s",
            ticket_id,
            failure,
        )
    finally:
        dispatcher._introspection_starting.discard(ticket_id)


async def _add_comment(
    store_url: str,
    ticket_id: str,
    body: str,
) -> None:
    """Post a comment on a ticket (fire-and-forget)."""

    try:
        async with AuditedAsyncHTTPClient(
            timeout=10.0,
            headers=_mutation_headers(None),
        ) as client:
            await client.post(
                f"{store_url}/api/v1/tickets/{ticket_id}/comments",
                json={"author": "orchestrator", "body": body},
            )
    except Exception:
        logger.exception("Failed to add comment on %s", ticket_id)


# Pending writes preserve safety limits during a state-store outage. Durable
# ticket metadata remains authoritative once the write succeeds; this buffer
# exists only to avoid immediately retrying a failed operation in this process.
_pending_retry_writes: dict[str, tuple[dict[str, Any], float]] = {}
_retry_write_locks: dict[str, asyncio.Lock] = {}


def _overlay_pending_retry_state(ticket: dict[str, Any]) -> None:
    ticket_id = ticket.get("id", "")
    pending = _pending_retry_writes.get(ticket_id)
    if pending is None:
        return
    state, next_write_at = pending
    state = prune_stale_retry_entries(
        {RETRY_STATE_FIELD: state}, ticket.get("status", "")
    )
    if state is None:
        _pending_retry_writes.pop(ticket_id, None)
        return
    _pending_retry_writes[ticket_id] = (state, next_write_at)
    ticket.setdefault("custom_fields", {})[RETRY_STATE_FIELD] = state


async def _reconcile_pending_retry_state(
    store_url: str, ticket: dict[str, Any]
) -> None:
    """Apply unsaved limits and retry their durable write without hot looping."""
    _overlay_pending_retry_state(ticket)
    ticket_id = ticket.get("id", "")
    pending = _pending_retry_writes.get(ticket_id)
    if pending is not None and time.time() >= pending[1]:
        await _persist_retry_state(
            store_url, ticket_id, pending[0], expected_pending=pending
        )


async def _persist_retry_state(
    store_url: str,
    ticket_id: str,
    state: dict[str, Any] | None,
    *,
    claim_id: str | None = None,
    trace_context: Any | None = None,
    comment: str = "",
    expected_pending: tuple[dict[str, Any], float] | None = None,
) -> bool:
    """Persist retry metadata without letting one ticket stop the poll loop.

    A failed comment must not undo a stored retry limit. Cancellation still
    propagates so shutdown and leader loss can stop in-flight recovery.
    """
    # A poller flush and an agent completion may overlap. Serialize their
    # requests so an older PATCH cannot commit after a newer attempt count.
    lock = _retry_write_locks.setdefault(ticket_id, asyncio.Lock())
    async with lock:
        if (
            expected_pending is not None
            and _pending_retry_writes.get(ticket_id) is not expected_pending
        ):
            return False
        headers = _mutation_headers(claim_id)
        if trace_context is not None:
            headers.update(trace_headers(trace_context))
        persisted = False
        try:
            async with AuditedAsyncHTTPClient(timeout=10.0, headers=headers) as client:
                response = await client.patch(
                    f"{store_url}/api/v1/tickets/{ticket_id}/fields",
                    json={"fields": {RETRY_STATE_FIELD: state}},
                )
                response.raise_for_status()
                persisted = True
                if comment:
                    response = await client.post(
                        f"{store_url}/api/v1/tickets/{ticket_id}/comments",
                        json={"author": "orchestrator", "body": comment},
                    )
                    response.raise_for_status()
        except Exception:
            if not persisted and state is not None:
                _pending_retry_writes[ticket_id] = (
                    state,
                    time.time() + HANDOFF_RETRY_BASE_SECONDS,
                )
            logger.exception(
                "Could not %s for %s",
                "post retry exhaustion comment" if persisted else "persist retry state",
                ticket_id,
            )
        if persisted:
            _pending_retry_writes.pop(ticket_id, None)
        return persisted


async def _prune_stale_retry_state(
    store_url: str,
    ticket: dict[str, Any],
) -> None:
    """Reset retry limits when a ticket moves away from the failed status."""
    ticket_id = ticket.get("id", "")
    custom_fields = ticket.get("custom_fields", {})
    if not ticket_id or not isinstance(custom_fields, dict):
        return

    stored_state = custom_fields.get(RETRY_STATE_FIELD)
    retry_state = prune_stale_retry_entries(custom_fields, ticket.get("status", ""))
    if retry_state == stored_state:
        return

    try:
        if await _persist_retry_state(store_url, ticket_id, retry_state):
            custom_fields[RETRY_STATE_FIELD] = retry_state
    except Exception:
        logger.exception("Could not clear stale retry state for %s", ticket_id)


DEPOSED_CLAIM_RECONCILIATION_FIELD = "deposed_claim_reconciliation"


def _closed_claim_page_state(
    page: dict[str, Any],
    failed: set[str],
    *,
    cycle_failed: bool,
) -> tuple[bool, str | None, bool]:
    """Advance pages past individual claim failures and retry failed sweeps."""
    cycle_failed = cycle_failed or bool(failed) or page.get("read_errors") is True
    next_cursor = page["next_cursor"]
    if next_cursor is not None:
        return False, next_cursor, cycle_failed
    if cycle_failed:
        return False, None, False
    return True, None, False


def _warn_claim_reconciliation_read_errors(
    page: dict[str, Any], cursor: str | None
) -> None:
    if page.get("read_errors") is True:
        logger.warning(
            "Closed-ticket claim reconciliation page contains unreadable records; "
            "restarting from cursor %r",
            cursor,
        )


def _claim_reconciliation_marker(
    claim: Any, *, session_id: str, epoch: int
) -> dict[str, Any]:
    if not isinstance(claim, dict):
        claim = {}
    return {
        "claim_id": claim.get("claim_id"),
        "owner": claim.get("owner"),
        "session_id": claim.get("session_id"),
        "epoch": claim.get("epoch"),
        "reason": "orchestrator lease taken over",
        "reconciled_by_session_id": session_id,
        "reconciled_by_epoch": epoch,
        "reconciled_at": datetime.now(timezone.utc).isoformat(),
    }


def _claim_is_deposed(claim: Any, *, session_id: str, epoch: int) -> bool:
    if not isinstance(claim, dict):
        return True
    claim_session = claim.get("session_id")
    claim_epoch = claim.get("epoch")
    if any(key in claim for key in ("session_id", "epoch", "claim_id")):
        if (
            not isinstance(claim_session, str)
            or not claim_session
            or not isinstance(claim_epoch, int)
            or isinstance(claim_epoch, bool)
            or claim_epoch <= 0
            or not isinstance(claim.get("claim_id"), str)
            or not claim["claim_id"]
        ):
            return True
    if isinstance(claim_session, str) and claim_session != session_id:
        return True
    if isinstance(claim_epoch, int) and not isinstance(claim_epoch, bool):
        if claim_epoch != epoch:
            return True
    try:
        expires = datetime.fromisoformat(claim["expires"])
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        return expires <= datetime.now(timezone.utc)
    except (KeyError, TypeError, ValueError):
        return True


async def _reconcile_deposed_claims(
    store_url: str,
    tickets: list[dict[str, Any]],
    *,
    cancelled: Callable[[], bool] | None = None,
) -> tuple[set[str], set[str]]:
    """Block stale claims and make prior-leader interruption explicit."""
    session_id = os.environ.get("AGENTIC_PERF_ORCHESTRATOR_SESSION_ID", "")
    raw_epoch = os.environ.get("AGENTIC_PERF_ORCHESTRATOR_EPOCH", "")
    try:
        epoch = int(raw_epoch)
    except ValueError:
        return set(), set()
    if not session_id or epoch <= 0:
        return set(), set()

    blocked: set[str] = set()
    failed: set[str] = set()
    headers = _mutation_headers(None)

    async def request(
        make_request: Callable[[], Awaitable[httpx.Response]],
    ) -> httpx.Response:
        if cancelled is None:
            return await make_request()
        if cancelled():
            raise LeaderLeaseLost("orchestrator leader lease lost")

        async def checked_response() -> httpx.Response:
            if cancelled():
                raise LeaderLeaseLost("orchestrator leader lease lost")
            return await make_request()

        task = asyncio.create_task(checked_response())
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=0.1)
                if task in done:
                    result = task.result()
                    if cancelled():
                        raise LeaderLeaseLost("orchestrator leader lease lost")
                    return result
                if cancelled():
                    raise LeaderLeaseLost("orchestrator leader lease lost")
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    for ticket in tickets:
        if cancelled is not None and cancelled():
            raise LeaderLeaseLost("orchestrator leader lease lost")
        ticket_id = ticket.get("id")
        status = ticket.get("status", "")
        custom_fields = ticket.get("custom_fields", {})
        claim = custom_fields.get("claim") if isinstance(custom_fields, dict) else None
        if not isinstance(ticket_id, str) or claim is None:
            continue
        if not _claim_is_deposed(claim, session_id=session_id, epoch=epoch):
            continue

        marker = _claim_reconciliation_marker(claim, session_id=session_id, epoch=epoch)
        existing = custom_fields.get(DEPOSED_CLAIM_RECONCILIATION_FIELD)
        marker_matches = (
            isinstance(existing, dict)
            and existing.get("claim_id") == marker["claim_id"]
        )
        blocked.add(ticket_id)
        logger.warning(
            "Reconciling deposed claim %s on %s at %s",
            marker.get("claim_id") or "unknown",
            ticket_id,
            status,
        )

        try:
            async with AuditedAsyncHTTPClient(timeout=10.0, headers=headers) as client:
                if status in {"closed", "retrospective_pending"}:
                    if status == "retrospective_pending":
                        response = await request(
                            lambda: client.post(
                                f"{store_url}/api/v1/tickets/{ticket_id}/transition",
                                json={
                                    "status": "closed",
                                    "comment": (
                                        "The orchestrator lease changed while retrospective "
                                        "analysis was in progress. Retrospective tickets "
                                        "cannot pause for guidance, so the ticket was closed."
                                    ),
                                },
                            )
                        )
                        if response.status_code != 200:
                            logger.warning(
                                "Could not close deposed retrospective ticket %s: "
                                "HTTP %d: %s",
                                ticket_id,
                                response.status_code,
                                response.text[:200],
                            )
                            failed.add(ticket_id)
                            continue
                    response = await request(
                        lambda: client.patch(
                            f"{store_url}/api/v1/tickets/{ticket_id}/fields",
                            json={
                                "fields": {
                                    "claim": None,
                                    DEPOSED_CLAIM_RECONCILIATION_FIELD: {
                                        **marker,
                                        "status": "reconciled",
                                    },
                                },
                            },
                        )
                    )
                    if response.status_code != 200:
                        logger.warning(
                            "Could not clear deposed claim on terminal ticket %s: "
                            "HTTP %d: %s",
                            ticket_id,
                            response.status_code,
                            response.text[:200],
                        )
                        failed.add(ticket_id)
                    continue

                if not marker_matches:
                    pending = {**marker, "status": "pending"}
                    response = await request(
                        lambda: client.patch(
                            f"{store_url}/api/v1/tickets/{ticket_id}/fields",
                            json={
                                "fields": {
                                    DEPOSED_CLAIM_RECONCILIATION_FIELD: pending,
                                    "interrupted": True,
                                    "guidance_summary": (
                                        _build_cancellation_guidance_summary(
                                            ticket, status, "claim_lost"
                                        )
                                    ),
                                }
                            },
                        )
                    )
                    if response.status_code != 200:
                        logger.warning(
                            "Could not mark deposed claim on %s: HTTP %d: %s",
                            ticket_id,
                            response.status_code,
                            response.text[:200],
                        )
                        failed.add(ticket_id)
                        continue

                if status != "awaiting_customer_guidance":
                    response = await request(
                        lambda: client.post(
                            f"{store_url}/api/v1/tickets/{ticket_id}/transition",
                            json={
                                "status": "awaiting_customer_guidance",
                                "comment": (
                                    "The orchestrator lease changed while this ticket "
                                    "was in progress. The previous claim was deposed; "
                                    "committed work must be reviewed before resuming."
                                ),
                            },
                        )
                    )
                    if response.status_code != 200:
                        logger.warning(
                            "Could not transition deposed ticket %s to guidance: "
                            "HTTP %d: %s",
                            ticket_id,
                            response.status_code,
                            response.text[:200],
                        )
                        failed.add(ticket_id)
                        continue

                response = await request(
                    lambda: client.patch(
                        f"{store_url}/api/v1/tickets/{ticket_id}/fields",
                        json={
                            "fields": {
                                "claim": None,
                                DEPOSED_CLAIM_RECONCILIATION_FIELD: {
                                    **marker,
                                    "status": "reconciled",
                                },
                            },
                        },
                    )
                )
                if response.status_code != 200:
                    logger.warning(
                        "Could not clear deposed claim on %s: HTTP %d: %s",
                        ticket_id,
                        response.status_code,
                        response.text[:200],
                    )
                    failed.add(ticket_id)
        except LeaderLeaseLost:
            raise
        except Exception:
            failed.add(ticket_id)
            logger.exception("Failed to reconcile deposed ticket %s", ticket_id)
    return blocked, failed


# Ticket custom fields that the orchestrator or state store rewrite on their own
# during a dispatch: claim renewal, pre-run image resolution, iteration grants,
# retry bookkeeping, and the introspection observer.  They must not be mistaken
# for agent progress when the pre-dispatch snapshot is compared after a
# trace-delivery failure.
_ORCHESTRATOR_MANAGED_FIELDS = frozenset(
    {
        "claim",
        "jumpstarter_flash",
        "iteration_budget",
        RETRY_STATE_FIELD,
        "introspection",
        DEPOSED_CLAIM_RECONCILIATION_FIELD,
    }
)


def _agent_progress_fields(custom_fields: Any) -> dict[str, Any]:
    """Return only the ticket fields an agent may change during its dispatch."""
    if not isinstance(custom_fields, dict):
        return {}
    return {
        key: value
        for key, value in custom_fields.items()
        if key not in _ORCHESTRATOR_MANAGED_FIELDS
    }


async def _record_dispatch_retry_outcome(
    dispatcher: Dispatcher,
    ticket_id: str,
    dispatched_status: str,
    *,
    claim_id: str | None,
    trace_delivery_failed: bool = False,
    custom_fields_snapshot: dict[str, Any] | None = None,
) -> None:
    """Back off no-progress attempts and block ambiguous progress after trace loss."""
    if (
        dispatcher.is_deposed()
        or not claim_id
        or (
            dispatched_status not in DISPATCH_RETRY_STATUSES
            and not trace_delivery_failed
        )
    ):
        return

    context = dispatcher._trace_contexts.get(ticket_id)
    headers = _mutation_headers(claim_id)
    if context is not None:
        headers.update(trace_headers(context))

    async with AuditedAsyncHTTPClient(timeout=10.0, headers=headers) as client:
        response = await client.get(
            f"{dispatcher.store_url}/api/v1/tickets/{ticket_id}"
        )
        if response.status_code != 200:
            return
        ticket = response.json()
        ticket.setdefault("id", ticket_id)
        # Compare against the fields as stored, before a locally pending retry
        # write is overlaid, so retry bookkeeping is not mistaken for agent
        # progress.
        observed_fields = copy.deepcopy(ticket.get("custom_fields", {}))
        _overlay_pending_retry_state(ticket)
        custom_fields = ticket.get("custom_fields", {})
        current_status = ticket.get("status", "")

        if trace_delivery_failed and (
            current_status != dispatched_status
            or custom_fields_snapshot is None
            or _agent_progress_fields(observed_fields) != custom_fields_snapshot
        ):
            # The stage may have committed work before delivery failed.  Stop
            # dispatching it (and whatever status it moved to) instead of
            # replaying an unaudited mutation, then ask for guidance.  The
            # guard is written first so a rejected guidance transition cannot
            # let the stage be dispatched again.
            if current_status in {"closed", "awaiting_customer_guidance"}:
                return
            retry_state, _, _ = record_retry_failure(
                custom_fields,
                "dispatch",
                current_status,
                now=time.time(),
                retry_limit=1,
                base_seconds=DISPATCH_RETRY_BASE_SECONDS,
                max_seconds=DISPATCH_RETRY_MAX_SECONDS,
            )
            await _persist_retry_state(
                dispatcher.store_url,
                ticket_id,
                retry_state,
                claim_id=claim_id,
                trace_context=context,
            )
            await _transition_to_guidance(
                dispatcher.store_url,
                ticket_id,
                "Trace delivery failed and unchanged ticket status and custom "
                "fields could not be confirmed. Automatic dispatch is blocked "
                "because stage completion cannot be confirmed. Review the committed "
                "changes and reconcile the execution plan before resuming.",
                event_bus=dispatcher.events,
                claim_id=claim_id,
            )
            return

        if current_status != dispatched_status:
            retry_state = clear_retry_entry(custom_fields, "dispatch")
            if retry_state != custom_fields.get(RETRY_STATE_FIELD):
                await _persist_retry_state(
                    dispatcher.store_url,
                    ticket_id,
                    retry_state,
                    claim_id=claim_id,
                    trace_context=context,
                )
            return

        retry_state, exhausted, attempts = record_retry_failure(
            custom_fields,
            "dispatch",
            dispatched_status,
            now=time.time(),
            retry_limit=DISPATCH_RETRY_LIMIT,
            base_seconds=DISPATCH_RETRY_BASE_SECONDS,
            max_seconds=DISPATCH_RETRY_MAX_SECONDS,
        )
        comment = ""
        if exhausted:
            comment = (
                f"**Automatic dispatch paused:** {DISPATCH_RETRY_LIMIT} "
                f"consecutive attempts did not advance the ticket from "
                f"{dispatched_status}. The orchestrator stopped retrying this "
                "stage to protect system resources. Review the agent result, "
                "then clear orchestrator_retry_state or move the ticket to "
                "another status before resuming."
            )
        await _persist_retry_state(
            dispatcher.store_url,
            ticket_id,
            retry_state,
            claim_id=claim_id,
            trace_context=context,
            comment=comment,
        )
        if exhausted:
            logger.error(
                "Stopped dispatching %s at %s after %d no-progress attempts",
                ticket_id,
                dispatched_status,
                attempts,
            )


class LeaderLeaseLost(RuntimeError):
    """The orchestrator can no longer prove ownership of the leader lease."""


class LeaderLeaseUnrecoverable(LeaderLeaseLost):
    """Lease loss left work alive that cannot safely share a replacement leader."""

    def __init__(self, ticket_ids: tuple[str, ...]) -> None:
        self.ticket_ids = ticket_ids
        tickets = ", ".join(ticket_ids)
        super().__init__(
            f"orchestrator leader lease lost with surviving agent tasks: {tickets}"
        )


_LEASE_FORCED_EXIT_MARGIN_SECONDS = 0.25


def _lease_loss_drain_timeout(config: OrchestratorConfig, lease: Any) -> float:
    """Keep draining and forced termination inside the confirmed lease window."""
    configured = max(0.0, config.leader_lease_drain_timeout_seconds)
    deadline = getattr(lease, "confirmed_deadline", None)
    if deadline is None:
        return configured
    remaining = deadline - asyncio.get_running_loop().time()
    return max(
        0.0,
        min(configured, remaining - _LEASE_FORCED_EXIT_MARGIN_SECONDS),
    )


def _terminate_process_after_lease_loss(ticket_ids: tuple[str, ...]) -> NoReturn:
    """Force replacement when cancelled agent work outlives lease-loss cleanup."""
    logger.critical(
        "Terminating orchestrator after lease loss because %d agent task(s) "
        "survived cancellation for tickets %s",
        len(ticket_ids),
        list(ticket_ids),
    )
    os._exit(os.EX_TEMPFAIL)


async def _renew_leader_lease(
    lease: Any,
    interval: float,
    on_lost: Any | None = None,
    started: asyncio.Event | None = None,
) -> None:
    """Keep the control-plane lease fenced while the poll loop is active.

    Retry transient transport and server errors with bounded backoff, but
    stop before the last confirmed lease expiration if renewal cannot succeed.
    The caller releases the lease only after dispatcher work has drained.
    """

    if started is not None:
        started.set()

    consecutive_failures = 0
    loss_notified = False
    loop = asyncio.get_running_loop()
    ttl_seconds = float(getattr(lease, "ttl_seconds", interval * 3))
    safety_margin = min(1.0, max(0.01, ttl_seconds * 0.05))

    def mark_lost() -> None:
        nonlocal loss_notified
        if not loss_notified:
            loss_notified = True
            if on_lost is not None:
                on_lost()

    def fail_lost(exc: Exception) -> None:
        mark_lost()
        raise LeaderLeaseLost("orchestrator leader lease lost") from exc

    def retryable(exc: Exception) -> bool:
        if isinstance(exc, (TimeoutError, httpx.TransportError)):
            return True
        return isinstance(exc, httpx.HTTPStatusError) and (
            exc.response.status_code in {408, 425, 429}
            or 500 <= exc.response.status_code < 600
        )

    def safe_remaining() -> float:
        deadline = getattr(lease, "confirmed_deadline", None)
        if deadline is None:
            return 0.0
        return deadline - loop.time() - safety_margin

    next_delay = interval

    while True:
        remaining = safe_remaining()
        if remaining <= 0:
            fail_lost(RuntimeError("no confirmed lease time remains"))
        if next_delay >= remaining:
            # Preserve time for a renewal attempt when the usual cadence
            # would consume the remaining confirmed lease window.
            next_delay = remaining / 2
        await asyncio.sleep(next_delay)
        remaining = safe_remaining()
        if remaining <= 0:
            fail_lost(RuntimeError("confirmed lease deadline reached"))

        try:
            attempt_timeout = min(2.0, max(0.01, remaining - 0.05))
            await asyncio.wait_for(lease.renew(), timeout=attempt_timeout)
            if consecutive_failures > 0:
                logger.info(
                    "Orchestrator lease renewal recovered "
                    "after %d transient failure(s)",
                    consecutive_failures,
                )
            consecutive_failures = 0
            next_delay = interval
        except Exception as exc:
            if not retryable(exc):
                logger.critical(
                    "Orchestrator leader lease renewal rejected (%s, "
                    "remaining=%.2fs): %r",
                    type(exc).__name__,
                    remaining,
                    exc,
                )
                fail_lost(exc)

            consecutive_failures += 1
            logger.warning(
                "Orchestrator lease renewal transient failure %d (remaining=%.2fs): %r",
                consecutive_failures,
                remaining,
                exc,
            )
            remaining = safe_remaining()
            if remaining <= 0:
                fail_lost(exc)
            retry_delay = min(
                2.0 ** min(consecutive_failures - 1, 3),
                max(0.1, interval / 2),
            )
            next_delay = min(retry_delay, remaining)


class _LeaderLeaseRenewer:
    """Run lease renewal on a dedicated loop so application I/O cannot starve it."""

    def __init__(self, lease: Any, interval: float, on_lost: Any) -> None:
        self.lease = lease
        self.interval = interval
        self.on_lost = on_lost
        self.started = threading.Event()
        self._stopping = threading.Event()
        self.failure: Exception | None = None
        self._main_loop: asyncio.AbstractEventLoop | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task | None = None
        self._task_ready = threading.Event()
        self._task_lock = threading.Lock()
        self._thread = threading.Thread(
            target=self._thread_main,
            name="orchestrator-lease-renewal",
            daemon=True,
        )

    def start(self, main_loop: asyncio.AbstractEventLoop) -> None:
        self._main_loop = main_loop
        self._thread.start()

    def _notify_loss(self) -> None:
        if self._main_loop is not None:
            try:
                self._main_loop.call_soon_threadsafe(self.on_lost)
            except RuntimeError:
                # The application loop is already closing; the failed renewer
                # still surfaces the loss through ``raise_if_failed``.
                pass

    def _thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        try:
            asyncio.set_event_loop(loop)
            task = loop.create_task(
                _renew_leader_lease(
                    self.lease,
                    self.interval,
                    self._notify_loss,
                    self.started,
                )
            )
            with self._task_lock:
                self._loop = loop
                self._task = task
                self._task_ready.set()
            loop.run_until_complete(task)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            self.failure = exc
        finally:
            with self._task_lock:
                self._task = None
                self._loop = None
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.close()

    def raise_if_failed(self) -> None:
        if self._stopping.is_set():
            return
        if self.failure is not None:
            raise self.failure
        if self.started.is_set() and not self._thread.is_alive():
            raise LeaderLeaseLost(
                "orchestrator leader lease renewal stopped unexpectedly"
            )

    def is_alive(self) -> bool:
        return self._thread.is_alive()

    def stop(self, *, timeout: float = 10.0) -> None:
        self._stopping.set()
        deadline = time.monotonic() + timeout
        while (
            not self._task_ready.is_set()
            and self._thread.is_alive()
            and time.monotonic() < deadline
        ):
            self._task_ready.wait(min(0.01, max(0.0, deadline - time.monotonic())))
        with self._task_lock:
            loop = self._loop
            task = self._task
        if loop is not None and task is not None:
            try:
                loop.call_soon_threadsafe(task.cancel)
            except RuntimeError:
                pass
        self._thread.join(timeout=max(0.0, deadline - time.monotonic()))
        if self._thread.is_alive():
            logger.warning(
                "Leader lease renewal thread did not stop within %.1fs", timeout
            )


async def _stop_lease_renewer(renewer: _LeaderLeaseRenewer | None) -> None:
    if renewer is None:
        return
    if renewer.is_alive():
        await asyncio.to_thread(renewer.stop)
    else:
        renewer.stop()


async def _cancel_and_await(task: asyncio.Task | None) -> None:
    """Stop a background task and observe its result during shutdown."""
    if task is None:
        return
    if not task.done():
        task.cancel()
    try:
        await task
    except (asyncio.CancelledError, RuntimeError):
        # CancelledError is normal during shutdown; RuntimeError
        # covers "orchestrator leader lease lost" which is the
        # expected trigger for the shutdown sequence.
        pass
    except Exception:
        logger.exception("Background task failed during shutdown")


class _LeaseLossGate:
    """Bind lease loss to a dispatcher without an initialization-time race."""

    def __init__(self) -> None:
        self.dispatcher: Any | None = None
        self.drain_task: asyncio.Task[Any] | None = None
        self._drain_starter: Callable[[], asyncio.Task[Any]] | None = None
        self._lost_event = asyncio.Event()
        self.lost = False

    def mark_deposed(self) -> None:
        if self.lost:
            return
        self.lost = True
        if self.dispatcher is not None:
            self.dispatcher.mark_deposed()
        self.start_drain()
        self._lost_event.set()

    def bind_drain_starter(self, starter: Callable[[], asyncio.Task[Any]]) -> None:
        self._drain_starter = starter
        if self.lost:
            self.start_drain()

    def start_drain(self) -> asyncio.Task[Any] | None:
        if self.drain_task is None and self._drain_starter is not None:
            self.drain_task = self._drain_starter()
        return self.drain_task

    def raise_if_lost(self) -> None:
        if self.lost:
            raise LeaderLeaseLost("orchestrator leader lease lost")

    def bind(self, dispatcher: Any) -> None:
        self.dispatcher = dispatcher
        if self.lost:
            dispatcher.mark_deposed()

    async def wait_until_lost(self) -> None:
        await self._lost_event.wait()


async def _sleep_or_lease_loss(interval: float, gate: _LeaseLossGate) -> None:
    """Sleep until the poll interval elapses or the leader lease is lost."""
    if gate.lost:
        return
    try:
        await asyncio.wait_for(gate.wait_until_lost(), timeout=interval)
    except TimeoutError:
        pass


def _raise_if_lease_renewal_failed(
    renewer: _LeaderLeaseRenewer | None, gate: _LeaseLossGate
) -> None:
    """Preserve lease-loss draining when the poll loop observes failure first."""
    if renewer is None:
        return
    try:
        renewer.raise_if_failed()
    except LeaderLeaseLost:
        gate.mark_deposed()
        raise


def _check_dispatch_quota(
    ticket: dict[str, Any],
    user_store: Any,
    usage_ledger: Any,
    config: OrchestratorConfig,
) -> Any:
    """Check per-user/group quota for a ticket at dispatch time.

    Returns a QuotaStatus or None if quota checking does not
    apply (no created_by, service account exempt, legacy mode).
    """
    created_by = ticket.get("created_by", "")
    if not created_by:
        return None

    try:
        from providers.quota import (
            check_user_quota,
            resolve_quota_inputs,
        )

        user_quota, group_quotas, is_svc = resolve_quota_inputs(
            created_by,
            user_store,
            config.raw,
        )

        return check_user_quota(
            created_by,
            user_quota,
            group_quotas,
            usage_ledger,
            is_service_account=is_svc,
        )
    except Exception:
        logger.exception("Quota check failed for %s", created_by)
        return None


async def _refresh_harness_repos(
    repo_cache: RepoCache, harness_repos: dict[str, str], trace_context: Any
) -> None:
    """Refresh non-Crucible repos under the claimed ticket's trace context."""
    cache_token = bind_trace_context(trace_context)
    try:
        for name, url in harness_repos.items():
            # Crucible is never cloned or refreshed by agentic-perf; its source
            # is controller-owned.
            if name == "crucible":
                continue
            try:
                await repo_cache.ensure_repo(name, url)
            except Exception:
                logger.warning(
                    "Failed to cache repo %s from %s", name, url, exc_info=True
                )
    finally:
        reset_trace_context(cache_token)


async def poll_loop(config: OrchestratorConfig) -> None:
    from .config import write_effective_config

    global _last_good_config, _last_good_digest
    _last_good_config = config
    _last_good_digest = hashlib.sha256(
        json.dumps(config.raw, sort_keys=True).encode()
    ).hexdigest()[:12]
    write_effective_config(config)
    _ensure_state_store_environment(config)

    from .leader_lease import LeaderLeaseClient, LeaderLeaseUnavailable

    # Lease acquisition is itself a mutating, audited control-plane request.
    # Bind a durable control trace before using the audited HTTP client; ticket
    # traces are created later by the dispatcher for individual work items.
    bind_trace_context(new_trace_context(ticket_id="control", agent_id="orchestrator"))
    while True:
        # Each acquisition attempt gets a fresh session, dispatcher, and gate.
        # A fresh session fences claims retained by a stopped dispatcher even
        # when the previous lease release failed and the state store still has
        # the old session's lease. Lease acquisition is deferred until
        # initialization completes so startup I/O cannot consume the new TTL
        # before the process is ready.
        leader_lease = LeaderLeaseClient(
            config.state_store_url,
            instance_name=config.instance_name,
            ttl_seconds=config.leader_lease_ttl_seconds,
        )
        lease_state: dict[str, Any] = {
            "renewer": None,
            "started": threading.Event(),
        }
        lease_loss_gate = _LeaseLossGate()
        lease_unrecoverable = False
        try:
            await _poll_loop_after_lease(
                config,
                leader_lease,
                lease_loss_gate,
                lease_state,
            )
            return
        except LeaderLeaseUnrecoverable as exc:
            # Surviving tasks may still be mutating ticket state. Do not release
            # the old lease or run cleanup that could hand leadership to a
            # replacement while those tasks remain alive.
            lease_unrecoverable = True
            _terminate_process_after_lease_loss(exc.ticket_ids)
            raise
        except (LeaderLeaseLost, LeaderLeaseUnavailable) as exc:
            logger.warning(
                "Leader lease unavailable; reacquiring in %.1fs: %s",
                config.leader_lease_recovery_delay_seconds,
                exc,
            )
            await asyncio.sleep(config.leader_lease_recovery_delay_seconds)
        finally:
            if not lease_unrecoverable:

                async def finish_leader_lease() -> None:
                    renewer = lease_state["renewer"]
                    await _stop_lease_renewer(renewer)
                    await leader_lease.release()

                await _await_cleanup(asyncio.create_task(finish_leader_lease()))


async def _poll_loop_after_lease(
    config: OrchestratorConfig,
    leader_lease: Any,
    lease_loss_gate: _LeaseLossGate,
    lease_state: dict[str, Any],
) -> None:
    """Initialize the orchestrator and run the poll loop.

    Lease acquisition is deferred to after initialization completes
    so the TTL doesn't expire during slow startup I/O.
    """
    dispatcher: Dispatcher | None = None
    trace_sweep_task: asyncio.Task | None = None
    jumpstarter_sweep_task: asyncio.Task | None = None
    lease_renewer: _LeaderLeaseRenewer | None = None
    repo_cache = RepoCache()

    # Create an MCP client for arcaflow plugin discovery
    # when the Arcaflow MCP is configured.
    arcaflow_mcp = None
    for srv in config.raw.get("external_mcp_servers", []):
        if srv.get("name") == "arcaflow" and srv.get("transport") == "stdio":
            try:
                from agents.mcp_client import AgentMCPClient

                arcaflow_mcp = AgentMCPClient()
                command = srv.get("command", [])
                if command:
                    await arcaflow_mcp.connect_command(
                        command=command[0],
                        args=(command[1:] if len(command) > 1 else []),
                        name="arcaflow",
                        env=srv.get("env"),
                    )
                    logger.info(
                        "[orchestrator] Arcaflow MCP connected for plugin discovery"
                    )
                else:
                    arcaflow_mcp = None
            except Exception:
                logger.warning(
                    "[orchestrator] Failed to connect Arcaflow MCP "
                    "for plugin discovery \u2014 using Quay fallback",
                    exc_info=True,
                )
                arcaflow_mcp = None
            break

    local_secrets = LocalSecretsProvider()
    vault_config = config.raw.get("secrets")

    # Build shared secrets provider — local + vault (when configured).
    # Vault providers are constructed once here and reused in all
    # per-ticket cascades via vault_config passthrough.
    bw_shared = (
        (vault_config or {})
        .get("bitwarden", {})
        .get(
            "shared_project_id",
        )
    )
    if bw_shared and (vault_config or {}).get("bitwarden", {}).get(
        "organization_id",
    ):
        try:
            from providers.secrets.cascade import (
                CascadingSecretsProvider,
                _create_vault_layer,
            )

            vault_layer = _create_vault_layer(
                vault_config["bitwarden"],
                bw_shared,
            )
            if vault_layer is not None:
                secrets = CascadingSecretsProvider(
                    [
                        ("shared", local_secrets),
                        ("vault:shared", vault_layer),
                    ]
                )
                logger.info("Vault-aware shared secrets provider enabled")
            else:
                secrets = local_secrets
        except ImportError:
            logger.info(
                "bitwarden-sdk not installed; using local secrets only",
            )
            secrets = local_secrets
    else:
        secrets = local_secrets

    from providers.secrets.git_reference import wrap_git_secret_references

    secrets = wrap_git_secret_references(secrets)

    async def make_skill_provider(ticket_id: str = "", phase: str = ""):
        provider = await build_skill_provider_async(
            crucible_home=config.crucible_home,
            repo_cache=repo_cache,
            source_repo=config.raw.get("crucible_source_repo"),
            source_url=config.harness_repos.get("crucible"),
            zathras_home=config.zathras_home,
            resolve_source=False,
            catalog_only=True,
            arcaflow_mcp_client=arcaflow_mcp,
            secrets_provider=secrets,
            ticket_id=ticket_id or None,
        )
        if ticket_id and hasattr(provider, "bind_attempt"):
            provider.bind_attempt(ticket_id, "initial", phase or "orchestrator")
        return provider

    skills = await make_skill_provider()

    # Collect harness-contributed directive schemas so the
    # normalization framework knows about harness-specific keys.
    # Provider-backed harnesses register via get_directive_schema().
    # Standalone harnesses register at module import.
    import providers.skills.boot_time  # noqa: F401
    from providers.directives import collect_from_providers

    collect_from_providers(skills)

    async def refresh_ticket_skill_provider(ticket_id: str, phase: str):
        return await make_skill_provider(ticket_id, phase)

    # Ticket source captures also cover project-local and upstream context, so
    # the provider lifecycle must exist even when no organization package is
    # configured.
    skill_provider_factory = refresh_ticket_skill_provider

    try:
        jumpstarter_configured = bool(
            await secrets.get_secret("jumpstarter/config.json")
        )
    except Exception:
        logger.warning(
            "Could not check Jumpstarter configuration; lease sweep is disabled",
            exc_info=True,
        )
        jumpstarter_configured = False
    if jumpstarter_configured:
        if config.jumpstarter_lease_sweep_interval_seconds > 0:
            logger.info(
                "Jumpstarter orphan lease sweep enabled (interval=%ss)",
                config.jumpstarter_lease_sweep_interval_seconds,
            )
        else:
            logger.info("Jumpstarter orphan lease sweep disabled by configuration")

    has_api_key_secret_refs = config.llm_api_key_secret is not None or any(
        isinstance(agent_cfg, dict) and "api_key_secret" in agent_cfg
        for agent_cfg in config._agent_models.values()
    )
    # The dispatcher needs a fallback provider object, but real dispatches
    # construct their client from the effective per-agent config. Avoid
    # eagerly constructing an unauthenticated vendor client when credentials
    # are ticket-scoped or configured only for individual agents.
    llm = (
        create_llm_provider(provider="mock")
        if has_api_key_secret_refs
        else _make_llm_provider(config)
    )
    llm.default_timeout = config.llm_timeout
    if config.llm_reasoning_effort:
        llm.reasoning_effort = config.llm_reasoning_effort
    llm.max_tokens = config.llm_max_tokens
    llm_factory = _make_llm_factory(config)
    if not config.moderation_enabled:
        logger.warning("Content moderation explicitly disabled by configuration")
    else:
        logger.info("Content moderation enabled and fail-closed")
    for effective_profile in _effective_llm_safety_profiles(config):
        logger.info(
            "Resolved LLM safety profile for %s (agents: %s): %s",
            effective_profile["label"],
            ", ".join(effective_profile["agents"]),
            effective_profile["profile"],
        )

    record_orchestrator_status("validating_models")
    await _validate_models(config, secrets)
    record_orchestrator_status("initializing_providers")

    from providers.redaction import get_shared_redactor

    # Secret providers, progress reporting, and MCP payload capture must share
    # the live registry so values registered during a ticket cannot leak via a
    # later large-result replay.
    # (The registry is the process-wide equivalent of the old Redactor().)
    redactor = get_shared_redactor()

    usage_ledger = None
    if config.raw.get("auth", {}).get("multi_user", False):
        from providers.quota import UsageLedger

        usage_ledger = UsageLedger()

    events = EventBus(redactor=redactor, usage_ledger=usage_ledger)

    try:
        # Initialize OpenTelemetry LLM instrumentation.
        # Spans from the Anthropic/OpenAI SDKs are captured
        # and fed into the EventBus for per-ticket token
        # accumulation.
        try:
            from providers.telemetry import setup_telemetry

            telemetry_config = config.raw.get("telemetry", {})
            setup_telemetry(
                event_bus=events,
                otlp_endpoint=telemetry_config.get("otlp_endpoint"),
                enabled=telemetry_config.get("enabled", True),
            )
        except ImportError:
            logger.info("OpenTelemetry not installed — LLM token tracking disabled")

        multi_user = config.raw.get("auth", {}).get("multi_user", False)
        user_store = None
        secrets_root = None
        if multi_user:
            from state_store.identity import UserStore

            user_store = UserStore()
            from paths import SECRETS_DIR

            secrets_root = SECRETS_DIR

        dispatcher = Dispatcher(
            config.state_store_url,
            llm,
            skills,
            secrets,
            events,
            repo_cache=repo_cache,
            llm_factory=llm_factory,
            iterations_factory=config.get_agent_max_iterations,
            instance_name=config.instance_name,
            user_store=user_store,
            secrets_root=secrets_root,
            vault_config=vault_config,
            redactor=redactor,
            introspection_llm=config.introspection_llm,
            session_id=str(leader_lease.session_id),
            fencing_epoch=leader_lease.epoch,
            skill_provider_factory=skill_provider_factory,
        )
        lease_loss_gate.bind(dispatcher)

        # System-wide budget check (per orchestrator session)
        system_budget = None
        if config.budget_session_cost_usd > 0:
            from providers.budget import SystemBudget

            system_budget = SystemBudget(
                session_cost_usd=config.budget_session_cost_usd,
            )
            logger.info(f"System session budget: ${config.budget_session_cost_usd:.2f}")

        # Acquire the leader lease now that initialization is
        # complete.  The TTL clock starts here, not during the
        # 30+ seconds of model checks and MCP connections.
        record_orchestrator_status("acquiring_lease")
        await leader_lease.acquire(max_attempts=config.leader_lease_max_attempts)
        if leader_lease.epoch is None:
            raise RuntimeError("state store returned no leader fencing epoch")
        os.environ["AGENTIC_PERF_ORCHESTRATOR_SESSION_ID"] = str(
            leader_lease.session_id
        )
        os.environ["AGENTIC_PERF_ORCHESTRATOR_EPOCH"] = str(leader_lease.epoch)
        record_orchestrator_status("lease_acquired")
        # Update the dispatcher with the real lease credentials.
        # It was constructed before acquire() with placeholder values.
        dispatcher._session_id = str(leader_lease.session_id)
        dispatcher._fencing_epoch = leader_lease.epoch
        lease_renewer = _LeaderLeaseRenewer(
            leader_lease,
            config.leader_lease_renew_interval,
            lease_loss_gate.mark_deposed,
        )
        lease_renewer.start(asyncio.get_running_loop())
        lease_state["renewer"] = lease_renewer
        lease_loss_gate.bind_drain_starter(
            lambda: asyncio.create_task(
                dispatcher.drain_for_lease_loss(
                    _lease_loss_drain_timeout(config, leader_lease)
                ),
                name="lease-loss-drain",
            )
        )
        logger.info(
            "Orchestrator started (store=%s, poll=%ss, llm=%s, max_agents=%s)",
            config.state_store_url,
            config.poll_interval,
            config.llm_provider,
            config.max_concurrent_agents,
        )
        record_orchestrator_status("running")

        status_names = list(STATUS_AGENT_MAP)
        status_offset = 0
        was_at_capacity = False
        last_trace_sweep = 0.0
        last_jumpstarter_sweep = 0.0
        last_skill_snapshot_sweep = 0.0
        repos_refreshed = False
        closed_claims_reconciled = False
        closed_claims_cursor: str | None = None
        closed_claims_cycle_failed = False
        normalization_delivery_states: dict[str, dict[str, Any]] = {}

        while True:
            lease_loss_gate.raise_if_lost()
            _raise_if_lease_renewal_failed(lease_renewer, lease_loss_gate)
            if time.monotonic() - last_trace_sweep >= 60.0 and (
                trace_sweep_task is None or trace_sweep_task.done()
            ):
                if trace_sweep_task is not None:
                    try:
                        trace_sweep_task.result()
                    except Exception:
                        _maybe_log_sweep_failure()
                # Network delivery may wait through an outage; never block ticket
                # dispatch on orphan recovery.
                trace_sweep_task = asyncio.create_task(
                    asyncio.to_thread(_sweep_trace_spools)
                )
                last_trace_sweep = time.monotonic()
            if jumpstarter_sweep_task is not None and jumpstarter_sweep_task.done():
                try:
                    jumpstarter_sweep_task.result()
                except Exception:
                    logger.exception("Jumpstarter orphan lease sweep failed")
                jumpstarter_sweep_task = None
            if not closed_claims_reconciled:
                try:
                    closed_page = await fetch_ticket_claim_reconciliation_page(
                        config.state_store_url,
                        after=closed_claims_cursor,
                    )
                    _warn_claim_reconciliation_read_errors(
                        closed_page, closed_claims_cursor
                    )
                    closed_tickets = closed_page["tickets"]
                    _, failed_closed_claims = await _reconcile_deposed_claims(
                        config.state_store_url,
                        closed_tickets,
                        cancelled=lambda: lease_loss_gate.lost,
                    )
                    lease_loss_gate.raise_if_lost()
                    (
                        closed_claims_reconciled,
                        closed_claims_cursor,
                        closed_claims_cycle_failed,
                    ) = _closed_claim_page_state(
                        closed_page,
                        failed_closed_claims,
                        cycle_failed=closed_claims_cycle_failed,
                    )
                except LeaderLeaseLost:
                    raise
                except Exception:
                    logger.warning(
                        "Closed-ticket claim reconciliation failed; retrying",
                        exc_info=True,
                    )
            now = time.monotonic()
            if (
                jumpstarter_configured
                and config.jumpstarter_lease_sweep_interval_seconds > 0
                and now - last_jumpstarter_sweep
                >= config.jumpstarter_lease_sweep_interval_seconds
                and jumpstarter_sweep_task is None
            ):
                # Sweep independently of ticket dispatch, but don't let a slow
                # Jumpstarter control plane hold up polling or agent starts.
                jumpstarter_sweep_task = asyncio.create_task(
                    _sweep_orphaned_leases(
                        config.state_store_url,
                        auth_headers=_mutation_headers(None),
                    ),
                    name="jumpstarter-lease-sweep",
                )
                last_jumpstarter_sweep = now
            # Check system-wide budget before dispatching
            if system_budget is not None and events is not None:
                from providers.budget import (
                    BudgetAction,
                    check_system_budget,
                )
                from providers.cost import estimate_cumulative_cost

                global_usage = events.get_global_usage()
                global_cost = estimate_cumulative_cost(global_usage)
                sys_status = check_system_budget(
                    system_budget,
                    global_usage,
                    global_cost,
                )
                if sys_status.action == BudgetAction.PAUSE:
                    logger.warning(
                        f"System budget exceeded: {sys_status.reason}"
                        f" — skipping dispatch cycle"
                    )
                    await _sleep_or_lease_loss(config.poll_interval, lease_loss_gate)
                    continue

            try:
                all_fetched = await fetch_all_tickets(config.state_store_url)
            except (httpx.ReadTimeout, httpx.ConnectError, ConnectionError) as exc:
                # Transient during startup while the state store is
                # still loading tickets.  No traceback needed.
                logger.warning("Failed to fetch tickets: %s", exc)
                await _sleep_or_lease_loss(config.poll_interval, lease_loss_gate)
                continue
            except Exception:
                logger.exception("Failed to fetch tickets")
                await _sleep_or_lease_loss(config.poll_interval, lease_loss_gate)
                continue

            if time.monotonic() - last_skill_snapshot_sweep >= 60.0:
                try:
                    open_ticket_ids = {
                        ticket["id"]
                        for ticket in all_fetched
                        if isinstance(ticket.get("id"), str)
                        and ticket.get("status") != "closed"
                    }
                    removed_snapshots = await _cleanup_skill_context_for_closed_tickets(
                        dispatcher, open_ticket_ids
                    )
                    for ticket_id, count in removed_snapshots:
                        logger.info(
                            "Removed %s ticket-owned skill gateway snapshots for %s",
                            count,
                            ticket_id,
                        )
                except Exception:
                    logger.exception("Skill gateway snapshot sweep failed")
                last_skill_snapshot_sweep = time.monotonic()

            (
                reconciled_claim_tickets,
                failed_claim_tickets,
            ) = await _reconcile_deposed_claims(
                config.state_store_url,
                all_fetched,
                cancelled=lambda: lease_loss_gate.lost,
            )
            lease_loss_gate.raise_if_lost()
            if failed_claim_tickets:
                # A terminal ticket can fall out of the ordinary open-ticket poll
                # after its transition succeeds but its claim clear fails.
                closed_claims_reconciled = False
                closed_claims_cursor = None
                closed_claims_cycle_failed = False

            # Clear retry limits as soon as any ticket leaves the status
            # where its failures occurred. Guidance and terminal statuses
            # are not dispatched below, so this must happen before filtering
            # tickets by the dispatchable status list.
            for ticket in all_fetched:
                await _reconcile_pending_retry_state(config.state_store_url, ticket)
                await _prune_stale_retry_state(config.state_store_url, ticket)

            # Reconcile against every fetched ticket before status filtering.
            # In particular, awaiting_customer_guidance is not dispatched, but
            # observing it must clear a block left at the previous source status.
            dispatcher.reconcile_handoff_blocked(
                {
                    ticket["id"]: ticket.get("status", "")
                    for ticket in all_fetched
                    if ticket.get("id")
                }
            )

            tickets_by_status: dict[str, list[dict[str, Any]]] = {}
            for t in all_fetched:
                tickets_by_status.setdefault(t.get("status", ""), []).append(t)

            at_capacity = False
            rotated = status_names[status_offset:] + status_names[:status_offset]
            status_offset = (status_offset + 1) % len(status_names)

            for status in rotated:
                if at_capacity:
                    break

                tickets = tickets_by_status.get(status, [])
                for ticket in tickets:
                    lease_loss_gate.raise_if_lost()
                    active_count = len(dispatcher.active_tasks())
                    if active_count >= config.max_concurrent_agents:
                        if not was_at_capacity:
                            logger.info(
                                f"At capacity ({active_count}/"
                                f"{config.max_concurrent_agents})"
                                f" — deferring remaining tickets"
                            )
                        at_capacity = True
                        break

                    if status == "awaiting_teardown":
                        active_teardowns = dispatcher.active_tasks_for_status(
                            "awaiting_teardown"
                        )
                        if active_teardowns >= config.max_concurrent_teardowns:
                            logger.info(
                                f"Teardowns at capacity ({active_teardowns}/"
                                f"{config.max_concurrent_teardowns})"
                                f" — deferring remaining teardown tickets"
                            )
                            break

                    tid = ticket["id"]
                    if dispatcher.is_active(tid):
                        logger.info(f"Skipping {tid} at {status}: is_active")
                        continue

                    if tid in reconciled_claim_tickets:
                        logger.warning(
                            "Skipping %s at %s until its deposed claim is reconciled",
                            tid,
                            status,
                        )
                        continue

                    cf = ticket.get("custom_fields", {})
                    if status == "awaiting_review" and cf.get("review_submitted"):
                        logger.info(f"Skipping {tid}: review already submitted")
                        continue

                    # Normalize directive keys before any agent sees the ticket.
                    # A failed PATCH keeps raw persisted values out of triage.
                    if status == "triage_pending":
                        cf = ticket.get("custom_fields", {})
                        raw_directives = cf.get("directives", {})
                        if _explicit_null_directives(cf):
                            normalization_delivery_states.pop(tid, None)
                        elif "directives" in cf or tid in normalization_delivery_states:
                            try:
                                (
                                    triage_directives,
                                    normalization_ready,
                                ) = await _normalize_ticket_directives(
                                    config.state_store_url,
                                    tid,
                                    raw_directives,
                                    events,
                                    normalization_delivery_states,
                                )
                            except ValueError as exc:
                                # A malformed persisted container can never
                                # normalize. Park it for the customer instead
                                # of retrying triage on every poll.
                                logger.warning(
                                    "Directive normalization rejected for %s: %s",
                                    tid,
                                    exc,
                                )
                                await _redirect_malformed_directives(
                                    config.state_store_url,
                                    tid,
                                    exc,
                                    dispatcher.events,
                                    normalization_delivery_states,
                                )
                                continue
                            except Exception:
                                logger.warning(
                                    "Directive normalization failed for %s",
                                    tid,
                                    exc_info=True,
                                )
                                continue
                            if not normalization_ready:
                                continue
                            cf["directives"] = triage_directives

                        # Deterministic enrichment for webhook tickets.
                        # Resolve directives from run metadata before
                        # any agent sees the ticket. Best-effort —
                        # agents handle gaps if enrichment fails.
                        cf = ticket.get("custom_fields", {})
                        if cf.get("trigger_source"):
                            try:
                                from providers.webhook_enrichment import (
                                    enrich_webhook_ticket,
                                )

                                await enrich_webhook_ticket(
                                    config.state_store_url,
                                    tid,
                                    ticket,
                                )
                            except Exception:
                                logger.warning(
                                    f"Webhook enrichment failed for {tid}",
                                    exc_info=True,
                                )

                    if status == "awaiting_hardware" and ticket.get(
                        "custom_fields", {}
                    ).get("absent_suite"):
                        if tid not in _absent_suite_blocked:
                            logger.warning(
                                "Ticket %s has absent_suite=True, "
                                "pausing for human input",
                                tid,
                            )
                            ok = await _block_absent_suite(
                                config.state_store_url,
                                tid,
                                event_bus=dispatcher.events,
                            )
                            if ok:
                                _absent_suite_blocked.add(tid)
                            else:
                                logger.error(
                                    "Could not block absent-suite "
                                    "ticket %s — will retry next "
                                    "cycle",
                                    tid,
                                )
                        continue

                    # Code-enforce investigation routing.
                    # If triage routed to awaiting_hardware but
                    # the ticket has anomaly_context, redirect
                    # to gathering_context (investigation path).
                    # LLM decides intent; code enforces invariants.
                    # Skip if gathering_context already ran ---
                    # prevents loop when planning_investigation
                    # stub transitions back to awaiting_hardware.
                    if status == "awaiting_hardware":
                        cf = ticket.get("custom_fields", {})
                        if cf.get("anomaly_context") and not cf.get("dedup_result"):
                            logger.info(
                                f"Redirecting {tid} to "
                                f"gathering_context "
                                f"(anomaly_context present)"
                            )
                            try:
                                await _redirect_to_investigation(
                                    config.state_store_url,
                                    tid,
                                    event_bus=dispatcher.events,
                                )
                            except Exception:
                                logger.exception(f"Failed to redirect {tid}")
                            await dispatcher.mark_done(tid)
                            continue

                    # Jumpstarter: release any existing lease
                    # before acquiring a new board. This
                    # handles the case where a user sends a
                    # ticket back to awaiting_hardware after
                    # a provisioning failure.
                    if status == "awaiting_hardware":
                        await _release_jumpstarter_lease(
                            ticket,
                        )

                    if status == "executing_benchmark" and cf.get("kernel_transitions"):
                        # The poll projection omits per-host tuning evidence.
                        try:
                            async with AuditedAsyncHTTPClient(
                                timeout=10.0, headers=_auth_headers()
                            ) as client:
                                response = await client.get(
                                    f"{config.state_store_url}/api/v1/tickets/{tid}"
                                )
                                response.raise_for_status()
                                ticket = response.json()
                        except Exception:
                            logger.exception(
                                "Could not load kernel handoff evidence for %s", tid
                            )
                            continue
                        if ticket.get("status") != status:
                            continue
                        cf = ticket.get("custom_fields", {})
                    ok, reason = check_handoff(status, ticket)
                    if ok and status == "executing_benchmark":
                        try:
                            ok, reason = await _confirm_benchmark_boots(
                                ticket, config.state_store_url
                            )
                        except Exception:
                            logger.exception(
                                "Could not checkpoint dispatch boots for %s; retrying probe",
                                tid,
                            )
                            continue
                    if not ok:
                        if retry_is_suppressed(cf, "handoff", status, now=time.time()):
                            continue
                        if not dispatcher.is_handoff_blocked(tid, status):
                            logger.warning(
                                f"Handoff blocked for {tid} at {status}: {reason}"
                            )
                            try:
                                recovered = await _block_handoff_failed(
                                    config.state_store_url,
                                    tid,
                                    reason,
                                    status,
                                    event_bus=dispatcher.events,
                                )
                            except Exception:
                                logger.exception("Handoff recovery failed for %s", tid)
                                recovered = False
                            if recovered:
                                dispatcher.mark_handoff_blocked(tid, status)
                                retry_state = clear_retry_entry(cf, "handoff")
                                if retry_state != cf.get(RETRY_STATE_FIELD):
                                    await _persist_retry_state(
                                        config.state_store_url,
                                        tid,
                                        retry_state,
                                    )
                            else:
                                retry_state, exhausted, attempts = record_retry_failure(
                                    cf,
                                    "handoff",
                                    status,
                                    now=time.time(),
                                    retry_limit=HANDOFF_RETRY_LIMIT,
                                    base_seconds=HANDOFF_RETRY_BASE_SECONDS,
                                    max_seconds=HANDOFF_RETRY_MAX_SECONDS,
                                )
                                comment = ""
                                if exhausted:
                                    comment = (
                                        "**Handoff recovery paused:** "
                                        f"{HANDOFF_RETRY_LIMIT} recovery attempts "
                                        f"failed at {status}. The ticket remains "
                                        "at its current status for human review; "
                                        "the orchestrator will not keep retrying "
                                        "the same failed transitions. Move the "
                                        "ticket to another status to clear this "
                                        "retry limit before resuming."
                                    )
                                await _persist_retry_state(
                                    config.state_store_url,
                                    tid,
                                    retry_state,
                                    comment=comment,
                                )
                                if exhausted:
                                    logger.error(
                                        "Stopped handoff recovery for %s at %s "
                                        "after %d failed attempts",
                                        tid,
                                        status,
                                        attempts,
                                    )
                        continue

                    # Per-user/group quota check (multi-user only).
                    # Skip over-quota tickets without blocking or
                    # transitioning — they auto-resume when the
                    # rolling window advances.
                    if (
                        multi_user
                        and usage_ledger is not None
                        and user_store is not None
                    ):
                        quota_status = _check_dispatch_quota(
                            ticket,
                            user_store,
                            usage_ledger,
                            config,
                        )
                        if quota_status is not None and quota_status.exceeded:
                            if quota_status.warn_only:
                                if not dispatcher.is_quota_warned(tid):
                                    reason_text = "; ".join(quota_status.reasons)
                                    logger.info(
                                        f"Quota warning for {tid}: {reason_text}"
                                    )
                                    await _add_comment(
                                        config.state_store_url,
                                        tid,
                                        f"**Quota warning:** {reason_text}\n\n"
                                        f"Dispatch continues (warn-only mode).",
                                    )
                                    dispatcher.mark_quota_warned(tid)
                            else:
                                if not dispatcher.is_quota_blocked(tid):
                                    reason_text = "; ".join(quota_status.reasons)
                                    logger.warning(
                                        f"Quota exceeded for {tid}: {reason_text}"
                                    )
                                    await _add_comment(
                                        config.state_store_url,
                                        tid,
                                        f"**Quota exceeded:** {reason_text}\n\n"
                                        f"Ticket paused until the rolling "
                                        f"window resets.",
                                    )
                                    dispatcher.mark_quota_blocked(tid)
                                continue
                        else:
                            dispatcher.clear_quota_blocked(tid)

                    if retry_is_suppressed(cf, "dispatch", status, now=time.time()):
                        continue

                    if not await dispatcher.try_claim(tid, status):
                        logger.info(f"Skipping {tid} at {status}: claim held")
                        continue
                    dispatcher.start_renewal(tid)

                    # Refreshing the shared repository cache mutates local state.
                    # Defer it until a ticket claim supplies its durable trace
                    # context, rather than doing unauditable work during process
                    # startup before any ticket exists.
                    cache_context = dispatcher._trace_contexts.get(tid)
                    if not repos_refreshed and cache_context is not None:
                        await _refresh_harness_repos(
                            repo_cache, config.harness_repos, cache_context
                        )
                        repos_refreshed = True

                    # Register ticket owner for ledger attribution
                    # before any agent runs.
                    if multi_user and events is not None:
                        created_by = ticket.get("created_by", "")
                        if created_by and user_store is not None:
                            try:
                                u = user_store.get_user(created_by)
                                events.register_ticket_owner(
                                    tid,
                                    created_by,
                                    u.groups,
                                )
                            except Exception:
                                events.register_ticket_owner(
                                    tid,
                                    created_by,
                                    [],
                                )

                    snapshot = _fresh_config(config)

                    # Start introspection BEFORE the pipeline agent
                    # so no events are missed in a startup race. Use
                    # the same per-ticket config snapshot as dispatch.
                    _maybe_start_introspection(
                        dispatcher,
                        snapshot,
                        ticket,
                        tid,
                    )

                    _raise_if_lease_renewal_failed(lease_renewer, lease_loss_gate)
                    lease_loss_gate.raise_if_lost()
                    logger.info(f"Dispatching {status} agent for ticket {tid}")
                    task = asyncio.create_task(
                        run_agent_task(
                            dispatcher,
                            status,
                            tid,
                            config=snapshot,
                            agent_task_timeout=snapshot.agent_task_timeout,
                            ticket_data=ticket,
                        )
                    )
                    dispatcher.set_task(tid, task, status=status)

            await _process_stop_requests(
                dispatcher,
                config.state_store_url,
                dispatched_tickets=all_fetched,
            )

            # Stale-task watchdog: cancel tasks with no events
            # for longer than the configured threshold.
            if config.stale_task_timeout > 0 and events is not None:
                await _check_stale_tasks(
                    dispatcher,
                    events,
                    config.stale_task_timeout,
                    store_url=config.state_store_url,
                )

            if was_at_capacity and not at_capacity:
                logger.info("Below capacity — resuming normal dispatch")
            was_at_capacity = at_capacity

            await _sleep_or_lease_loss(config.poll_interval, lease_loss_gate)
    except asyncio.CancelledError:
        if lease_loss_gate.lost:
            current_task = asyncio.current_task()
            if current_task is not None:
                current_task.uncancel()
            raise LeaderLeaseLost("orchestrator leader lease lost") from None
        raise
    finally:

        async def finish_poll_loop() -> None:
            await _cancel_and_await(trace_sweep_task)
            await _cancel_and_await(jumpstarter_sweep_task)
            if dispatcher is not None:
                if dispatcher.is_deposed():
                    drain_task = lease_loss_gate.start_drain()
                    if drain_task is None:
                        survivors = await dispatcher.drain_for_lease_loss(
                            _lease_loss_drain_timeout(config, leader_lease)
                        )
                    else:
                        survivors = await drain_task
                    if survivors:
                        raise LeaderLeaseUnrecoverable(survivors)
                await dispatcher.shutdown()
            if lease_renewer is not None:
                await _stop_lease_renewer(lease_renewer)
            if arcaflow_mcp is not None:
                try:
                    await arcaflow_mcp.disconnect()
                except Exception:
                    logger.warning(
                        "[orchestrator] Failed to disconnect Arcaflow MCP",
                        exc_info=True,
                    )
            events.close()

        await _await_cleanup(
            asyncio.create_task(finish_poll_loop()),
            preserve_exceptions=(LeaderLeaseUnrecoverable,),
        )


_lock_fd: int | None = None
_lock_file_identity: tuple[int, int] | None = None
_lock_filesystem = None


def _acquire_lock() -> None:
    global _lock_fd, _lock_file_identity, _lock_filesystem
    from providers.execution import AuditedFilesystem

    filesystem = AuditedFilesystem.system(LOCK_FILE.parent)
    filesystem.mkdir(".", mode=0o777)
    _lock_filesystem = filesystem
    fd = filesystem.open_descriptor(
        LOCK_FILE.name, os.O_WRONLY | os.O_CREAT, mode=0o644
    )
    try:
        filesystem.lock_descriptor(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        filesystem.forget_descriptor(fd)
        os.close(fd)
        try:
            old_pid = LOCK_FILE.read_text().strip()
        except OSError:
            old_pid = "unknown"
        print(
            f"ERROR: Orchestrator already running (PID {old_pid}). "
            f"Kill it first or remove {LOCK_FILE}",
            file=sys.stderr,
        )
        sys.exit(1)
    filesystem.write_descriptor(
        fd,
        str(os.getpid()).encode(),
        truncate=True,
        seek_start=True,
    )
    _lock_fd = fd
    lock_stat = os.fstat(fd)
    _lock_file_identity = (lock_stat.st_dev, lock_stat.st_ino)
    atexit.register(_release_lock)


def _release_lock() -> None:
    global _lock_fd, _lock_file_identity, _lock_filesystem
    if _lock_fd is not None:
        # Remove only the pathname that this process actually opened, and do
        # so while still holding the flock.  A replacement orchestrator cannot
        # acquire the lock or race the pathname check until after this point.
        try:
            from providers.execution import AuditedFilesystem

            filesystem = AuditedFilesystem.system(LOCK_FILE.parent)
            lock_stat = os.stat(LOCK_FILE)
            current_pid = LOCK_FILE.read_text().strip()
            if _lock_file_identity == (
                lock_stat.st_dev,
                lock_stat.st_ino,
            ) and current_pid == str(os.getpid()):
                filesystem.unlink(LOCK_FILE.name, missing_ok=True)
        except OSError:
            pass
        try:
            if _lock_filesystem is not None:
                _lock_filesystem.lock_descriptor(_lock_fd, fcntl.LOCK_UN)
                _lock_filesystem.forget_descriptor(_lock_fd)
            os.close(_lock_fd)
        except OSError:
            pass
        _lock_fd = None
        _lock_file_identity = None
        _lock_filesystem = None


def _setup_api_token() -> None:
    """Read the state store API token and set it in the environment.

    All httpx clients and child processes (agent MCP servers)
    inherit the env var so they can authenticate automatically.
    """
    from state_store.auth import read_token_from_file

    token = read_token_from_file()
    if token:
        os.environ["AGENTIC_PERF_API_TOKEN"] = token


def _auth_headers() -> dict[str, str]:
    token = os.environ.get("AGENTIC_PERF_API_TOKEN", "")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    session_id = os.environ.get("AGENTIC_PERF_ORCHESTRATOR_SESSION_ID", "")
    epoch = os.environ.get("AGENTIC_PERF_ORCHESTRATOR_EPOCH", "")
    if session_id and epoch:
        headers.update(
            {
                "X-Agentic-Perf-Orchestrator-Session": session_id,
                "X-Agentic-Perf-Orchestrator-Epoch": epoch,
            }
        )
    return headers


def _mutation_headers(claim_id: str | None) -> dict[str, str]:
    """Fence agent writes by claim and unclaimed recovery by the leader lease."""
    headers = _auth_headers()
    if (
        "X-Agentic-Perf-Orchestrator-Session" in headers
        and "X-Agentic-Perf-Orchestrator-Epoch" in headers
    ):
        if claim_id:
            headers["X-Agentic-Perf-Claim-Id"] = claim_id
        else:
            headers["X-Agentic-Perf-Mutation-Scope"] = "leader"
    return headers


_SWEEP_WARN_INTERVAL = 300.0  # log sweep failures at most once per 5 min
# Wall-clock budget for one orphan-spool sweep; partial progress at the
# deadline is normal and the next sweep continues (#1364).
_TRACE_SWEEP_BUDGET_SECONDS = 60.0
_last_sweep_warning: float = -_SWEEP_WARN_INTERVAL


def _maybe_log_sweep_failure() -> None:
    """Log a sweep failure at most once per *_SWEEP_WARN_INTERVAL*."""
    global _last_sweep_warning
    now = time.monotonic()
    if now - _last_sweep_warning >= _SWEEP_WARN_INTERVAL:
        logger.exception("Trace spool sweep failed")
        _last_sweep_warning = now


def _sweep_trace_spools() -> None:
    """Best-effort restart recovery for orphaned MCP producer spools."""
    global _last_sweep_warning
    from providers.tracing import TraceClient, TraceDeliveryError
    from providers.tracing.spool import prune_spool_directory

    token = os.environ.get("AGENTIC_PERF_API_TOKEN", "")
    if not token:
        # No token means we can't deliver to the state store,
        # but we should still prune old/oversized spool files.
        prune_spool_directory(TRACE_SPOOL_DIR)
        return
    url, _ = resolve_state_store()
    client = TraceClient(url, token, spool_dir=TRACE_SPOOL_DIR)
    try:
        # #1364: bound the sweep's wall clock so a large backlog (or a slow
        # store) yields partial progress instead of pinning the sweep task;
        # the next sweep continues from the acknowledged offsets.
        count = client.sweep_abandoned(
            deadline=time.monotonic() + _TRACE_SWEEP_BUDGET_SECONDS
        )
        if count:
            logger.info("Drained %d abandoned trace spool event(s)", count)
    except TraceDeliveryError:
        now = time.monotonic()
        if now - _last_sweep_warning >= _SWEEP_WARN_INTERVAL:
            logger.warning("Trace spool sweep deferred: state store unavailable")
            _last_sweep_warning = now
        prune_spool_directory(TRACE_SPOOL_DIR)
    finally:
        try:
            client.close()
        except TraceDeliveryError:
            pass
    # Always prune expired / oversized spool files, even on success.
    prune_spool_directory(TRACE_SPOOL_DIR)


def _handle_shutdown_signal(_signum: int, _frame: Any) -> None:
    """Route SIGTERM through asyncio's normal cancellation cleanup."""
    raise KeyboardInterrupt


def main():
    # Ignore SIGPIPE so broken stderr (e.g., parent shell exited)
    # doesn't kill the orchestrator. Python's logging handles the
    # resulting BrokenPipeError internally.
    signal.signal(signal.SIGPIPE, signal.SIG_IGN)
    # asyncio.run() cancels outstanding tasks when KeyboardInterrupt escapes;
    # that runs the leader lease renewal task's finally block and releases
    # the lease immediately on a clean stop.  The lease TTL remains the
    # fallback for crashes, SIGKILL, and host failures.
    signal.signal(signal.SIGTERM, _handle_shutdown_signal)

    import faulthandler

    faulthandler.enable()
    faulthandler.register(signal.SIGUSR1)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    from state_store.status import record_orchestrator_status

    clear_orchestrator_status()
    record_orchestrator_status("acquiring_lock")
    _acquire_lock()
    _setup_api_token()
    record_orchestrator_status("initializing_configuration")
    config = OrchestratorConfig()
    try:
        asyncio.run(poll_loop(config))
    except KeyboardInterrupt:
        logger.info("Orchestrator stopped")
    except RuntimeError as exc:
        if "lease lost" in str(exc):
            logger.info("Orchestrator stopped: leader lease lost")
        else:
            raise
    finally:
        clear_orchestrator_status()
        try:
            AuditedSubprocessRunner.reset_default_recorder()
        except Exception:
            logger.warning(
                "Failed to close the default subprocess trace recorder",
                exc_info=True,
            )


if __name__ == "__main__":
    main()
