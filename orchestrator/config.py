from __future__ import annotations

import json
import logging
import math
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TextIO

from paths import CONFIG_PATH, get_instance_name, resolve_state_store
from providers.llm.factory import provider_safety_profile
from providers.moderation import MODERATION_CATEGORIES

logger = logging.getLogger(__name__)


def _provider_family(provider: str) -> str:
    """Normalize provider aliases when deciding credential inheritance."""
    if not isinstance(provider, str):
        return str(provider)
    provider = provider.lower()
    return {
        "claude": "anthropic",
        "anthropic": "anthropic",
        "gemini": "google",
        "google": "google",
    }.get(provider, provider)


class ConfigFileError(ValueError):
    """A config cannot be safely loaded; its message never includes contents."""


def _load_config_file(*, strict: bool = False, stream: TextIO | None = None) -> dict:
    """Read config, refusing invalid present files when auth depends on them."""
    try:
        cfg = (
            json.load(stream)
            if stream is not None
            else json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        )
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError as exc:
        if strict:
            raise ConfigFileError(
                f"Invalid JSON in {CONFIG_PATH}: {exc.msg} "
                f"(line {exc.lineno}, column {exc.colno})"
            ) from None
        return {}
    except UnicodeDecodeError:
        if strict:
            raise ConfigFileError(
                f"Cannot read {CONFIG_PATH}: expected UTF-8"
            ) from None
        return {}
    except OSError as exc:
        if strict:
            raise ConfigFileError(
                f"Cannot read {CONFIG_PATH}: {exc.strerror or 'I/O error'}"
            ) from None
        return {}
    if strict and not isinstance(cfg, dict):
        raise ConfigFileError(
            f"Invalid config in {CONFIG_PATH}: expected a JSON object"
        )
    return cfg


class OrchestratorConfig:
    # Exact gateway model IDs: slow reasoning models can need more time per call.
    _BUILTIN_MODEL_TIMEOUTS: dict[str, float] = {
        "rits/zai-org/glm-5-3": 600.0,
    }

    _BUILTIN_AGENT_ITERATIONS: dict[str, int] = {
        "review": 50,
        "platform": 10,
        "evaluating_convergence": 0,
        "analyze": 0,
    }

    # Per-agent capability defaults. These set output budget
    # requirements, NOT model preferences. The user's
    # llm.model is the default for all agents — override
    # per-agent via agent_models.<type> in config.
    _BUILTIN_AGENT_CAPABILITIES: dict[str, dict[str, str]] = {
        # Review generates long markdown reports with tables,
        # charts, and detailed analysis. With reasoning_effort
        # set, thinking tokens share the max_tokens budget.
        "review": {"max_tokens": "32000"},
    }

    def __init__(
        self,
        state_store_url: str | None = None,
        poll_interval: float | None = None,
        llm_provider: str | None = None,
        llm_model: str | None = None,
        anthropic_api_key: str | None = None,
        crucible_home: str | None = None,
        zathras_home: str | None = None,
        raw_config: dict | None = None,
    ) -> None:
        cfg = raw_config if raw_config is not None else _load_config_file()
        self.raw = cfg  # Full config for subsystem access
        llm_cfg = cfg.get("llm", {})
        moderation_cfg = cfg.get("moderation", {})
        if not isinstance(moderation_cfg, dict):
            raise ValueError("moderation must be an object")
        moderation_enabled = moderation_cfg.get("enabled", True)
        if not isinstance(moderation_enabled, bool):
            raise ValueError("moderation.enabled must be a boolean")
        self.moderation_enabled = moderation_enabled

        resolved_store_url, resolved_store_port = resolve_state_store(cfg)
        self.state_store_url = state_store_url or resolved_store_url
        self.state_store_port = resolved_store_port
        self.poll_interval = (
            poll_interval
            or _env_float("POLL_INTERVAL")
            or cfg.get("poll_interval")
            or 3.0
        )
        self.jumpstarter_lease_sweep_interval_seconds: float = float(
            cfg.get("jumpstarter_lease_sweep_interval_seconds", 60.0)
        )
        lease_cfg = cfg.get("orchestrator_lease", {})
        self.leader_lease_ttl_seconds = float(
            os.environ.get(
                "ORCHESTRATOR_LEASE_TTL_SECONDS", lease_cfg.get("ttl_seconds", 30.0)
            )
        )
        self.leader_lease_renew_interval = float(
            os.environ.get(
                "ORCHESTRATOR_LEASE_RENEW_INTERVAL",
                lease_cfg.get(
                    "renew_interval", max(1.0, self.leader_lease_ttl_seconds / 3)
                ),
            )
        )
        self.leader_lease_max_attempts = int(
            os.environ.get(
                "ORCHESTRATOR_LEASE_MAX_ATTEMPTS",
                lease_cfg.get("max_attempts", 12),
            )
        )
        self.leader_lease_drain_timeout_seconds = float(
            os.environ.get(
                "ORCHESTRATOR_LEASE_DRAIN_TIMEOUT_SECONDS",
                lease_cfg.get("drain_timeout_seconds", 20.0),
            )
        )
        self.leader_lease_recovery_delay_seconds = float(
            os.environ.get(
                "ORCHESTRATOR_LEASE_RECOVERY_DELAY_SECONDS",
                lease_cfg.get("recovery_delay_seconds", 5.0),
            )
        )
        if (
            not math.isfinite(self.leader_lease_ttl_seconds)
            or self.leader_lease_ttl_seconds <= 0
            or self.leader_lease_ttl_seconds > 3600
        ):
            raise ValueError(
                "leader_lease_ttl_seconds must be finite, > 0, and <= 3600"
            )
        if (
            not math.isfinite(self.leader_lease_renew_interval)
            or self.leader_lease_renew_interval <= 0
        ):
            raise ValueError("leader_lease_renew_interval must be finite and > 0")
        if (
            not isinstance(self.leader_lease_max_attempts, int)
            or self.leader_lease_max_attempts < 1
        ):
            raise ValueError(
                f"leader_lease_max_attempts must be an integer >= 1, "
                f"got {self.leader_lease_max_attempts!r}"
            )
        if (
            not math.isfinite(self.leader_lease_drain_timeout_seconds)
            or self.leader_lease_drain_timeout_seconds < 0
        ):
            raise ValueError(
                "leader_lease_drain_timeout_seconds must be finite and >= 0"
            )
        if (
            not math.isfinite(self.leader_lease_recovery_delay_seconds)
            or self.leader_lease_recovery_delay_seconds < 0
        ):
            raise ValueError(
                "leader_lease_recovery_delay_seconds must be finite and >= 0"
            )
        self.llm_provider = (
            llm_provider
            or os.environ.get("LLM_PROVIDER")
            or llm_cfg.get("provider", "mock")
        )
        self.llm_api_key_secret = llm_cfg.get("api_key_secret")
        self.llm_model = (
            llm_model or os.environ.get("LLM_MODEL") or llm_cfg.get("model", "")
        )
        if self.llm_provider != "mock" and not self.llm_model:
            logger.warning(
                "No LLM model configured. Set llm.model in "
                "config.json or LLM_MODEL env var."
            )
        self.llm_backend = os.environ.get("LLM_BACKEND") or llm_cfg.get("backend")
        self.llm_project_id = os.environ.get(
            "ANTHROPIC_VERTEX_PROJECT_ID"
        ) or llm_cfg.get("project_id")
        self.llm_region = os.environ.get("CLOUD_ML_REGION") or llm_cfg.get("region")
        self.anthropic_api_key = anthropic_api_key or os.environ.get(
            "ANTHROPIC_API_KEY"
        )
        self._gemini_api_key = (
            os.environ.get("GOOGLE_API_KEY")
            or os.environ.get("GEMINI_API_KEY")
            or llm_cfg.get("gemini_api_key")
        )
        self.crucible_home = (
            crucible_home
            or os.environ.get("CRUCIBLE_HOME")
            or cfg.get("crucible_home", "/opt/crucible")
        )
        self.zathras_home = (
            zathras_home
            or os.environ.get("ZATHRAS_HOME")
            or cfg.get("zathras_home", "")
        )
        default_repos = {
            "crucible": (
                os.environ.get("CRUCIBLE_SOURCE_REPO_URL")
                or cfg.get("crucible_source_repo_url")
                or "https://github.com/perftool-incubator/crucible.git"
            ),
            "crucible-examples": "https://github.com/perftool-incubator/crucible-examples.git",
            "zathras": "https://github.com/redhat-performance/zathras.git",
            "kube-burner": "https://github.com/kube-burner/kube-burner.git",
            "k8s-netperf": "https://github.com/cloud-bulldozer/k8s-netperf.git",
            "benchmark-runner": "https://github.com/redhat-performance/benchmark-runner.git",
            "clusterbuster": "https://github.com/redhat-performance/clusterbuster.git",
            "vstorm": "https://github.com/gqlo/vstorm.git",
            "ioscale": "https://github.com/ekuric/ioscale.git",
            "forge": "https://github.com/openshift-psap/forge.git",
            "boot-time-analysis-scripts": "https://gitlab.com/redhat/edge/tests/perfscale/boot-time-analysis-scripts.git",
        }
        env_repos = os.environ.get("HARNESS_REPOS")
        if env_repos:
            try:
                default_repos.update(json.loads(env_repos))
            except json.JSONDecodeError as exc:
                raise ConfigFileError(
                    "Invalid HARNESS_REPOS environment variable"
                ) from exc
        default_repos.update(cfg.get("harness_repos", {}))
        self.harness_repos: dict[str, str] = default_repos
        self.instance_name: str = get_instance_name(cfg)
        self.ssh_key = (
            os.environ.get("SSH_KEY") or cfg.get("ssh_key_path") or cfg.get("ssh_key")
        )
        self.ssh_key_vault_secret = os.environ.get("SSH_KEY_VAULT_SECRET") or cfg.get(
            "ssh_key_vault_secret"
        )
        self._agent_models: dict[str, dict[str, Any]] = cfg.get("agent_models", {})
        if "default" in self._agent_models:
            logger.warning(
                "agent_models.default is deprecated and "
                "ignored. Set llm.model for the global "
                "default. Use agent_models.<type> for "
                "per-agent overrides."
            )
        self._agent_iterations: dict[str, int] = cfg.get("agent_iterations", {})

        # Bridge legacy jumpstarter_images.provisioning_max_iterations
        if "provisioning" not in self._agent_iterations:
            legacy_val = cfg.get("jumpstarter_images", {}).get(
                "provisioning_max_iterations",
            )
            if legacy_val is not None:
                self._agent_iterations["provisioning"] = int(legacy_val)
                logger.warning(
                    "jumpstarter_images.provisioning_max_iterations is"
                    " deprecated; use agent_iterations.provisioning instead"
                )

        self.global_max_iterations: int = int(
            _env_or_cfg(
                "GLOBAL_MAX_ITERATIONS",
                cfg,
                "global_max_iterations",
                100,
            )
        )
        self._openai_api_key = os.environ.get("OPENAI_API_KEY")
        self._openai_base_url = os.environ.get("OPENAI_BASE_URL") or llm_cfg.get(
            "base_url"
        )
        self.llm_api = os.environ.get("OPENAI_API") or llm_cfg.get(
            "api", "chat_completions"
        )

        # LLM budget guardrails (per orchestrator session)
        budget_cfg = cfg.get("llm_budget", {})
        self.budget_session_cost_usd: float = budget_cfg.get("session_cost_usd", 0.0)

        # LLM reasoning effort. Controls how much "thinking"
        # models do. None uses the model's default behavior.
        self.llm_reasoning_effort: str | None = os.environ.get(
            "LLM_REASONING_EFFORT"
        ) or llm_cfg.get("reasoning_effort")

        # LLM request timeout (seconds). Applied to each
        # individual LLM API call. 0 disables the timeout.
        self.llm_timeout: float = _env_or_cfg(
            "LLM_TIMEOUT",
            llm_cfg,
            "timeout",
            120.0,
        )
        self._model_timeouts = llm_cfg.get("model_timeouts", {})
        if not isinstance(self._model_timeouts, dict):
            logger.warning("llm.model_timeouts must be an object; ignoring it")
            self._model_timeouts = {}

        # Max output tokens for a single LLM completion. Applies
        # to agents without a more specific override (see
        # _BUILTIN_AGENT_CAPABILITIES and agent_models.<type>.max_tokens
        # in config.json).
        self.llm_max_tokens: int = int(
            _env_or_cfg(
                "LLM_MAX_TOKENS",
                llm_cfg,
                "max_tokens",
                8000,
            )
        )

        # Maximum wall-clock time (seconds) for an entire
        # agent task. 0 disables. Catches agents stuck in
        # tool loops or waiting on unresponsive services.
        self.agent_task_timeout: float = _env_or_cfg(
            "AGENT_TASK_TIMEOUT",
            cfg,
            "agent_task_timeout",
            0,
        )

        # Stale-task watchdog: cancel active tasks with no
        # events for this many seconds. 0 disables.
        # Default 3600s (1 hour) to accommodate long benchmark
        # runs with post-processing (e.g., procstat on 768-CPU
        # systems can take 40+ minutes).
        self.stale_task_timeout: float = _env_or_cfg(
            "STALE_TASK_TIMEOUT",
            cfg,
            "stale_task_timeout",
            3600.0,
        )
        # The watchdog excludes llm_request events from the staleness clock
        # (#1341), so a healthy in-flight LLM call — which can legitimately
        # run as long as llm_timeout — must not be falsely expired: the
        # stale threshold must exceed the LLM timeout with grace for the
        # response event to land.
        if (
            self.stale_task_timeout > 0
            and self.llm_timeout > 0
            and self.stale_task_timeout <= self.llm_timeout
        ):
            clamped = self.llm_timeout + 300.0
            logger.warning(
                "STALE_TASK_TIMEOUT (%ss) must exceed LLM_TIMEOUT (%ss); "
                "raising it to %ss so healthy in-flight LLM calls are not "
                "falsely expired",
                self.stale_task_timeout,
                self.llm_timeout,
                clamped,
            )
            self.stale_task_timeout = clamped

        # Per-user teardown default. When a ticket does not
        # explicitly set directives.skip_teardown, this value
        # is used. Protects run data on user-provided hardware
        # where hosts are shared across experiments.
        self.skip_teardown: bool = cfg.get("skip_teardown", False)

        # Maximum number of concurrent agent tasks. Prevents
        # resource exhaustion when the state store contains a
        # large backlog of pending tickets. Excess tickets are
        # skipped and picked up on subsequent poll cycles.
        _max_agents_raw = _env_or_cfg(
            "MAX_CONCURRENT_AGENTS",
            cfg,
            "max_concurrent_agents",
            8,
        )
        self.max_concurrent_agents: int = max(1, int(_max_agents_raw))

        # Maximum number of concurrent teardown tasks. Teardowns
        # (especially aborted runs) are resource intensive and
        # can exhaust memory if executed in parallel. Defaults to 1
        # for safe sequential execution.
        _max_teardowns_raw = _env_or_cfg(
            "MAX_CONCURRENT_TEARDOWNS",
            cfg,
            "max_concurrent_teardowns",
            1,
        )
        self.max_concurrent_teardowns: int = max(1, int(_max_teardowns_raw))

        # Introspection agent: continuous passive observer.
        # Enable globally via config or env var. Can also be
        # enabled per-ticket via custom_fields.introspection_enabled.
        introspection_cfg = cfg.get("introspection", {})
        self.introspection_enabled: bool = (
            os.environ.get("INTROSPECTION_ENABLED", "").lower() in ("1", "true", "yes")
        ) or introspection_cfg.get("enabled", False)

        # Whether introspection uses LLM for narrative and
        # guidance suggestions. When False, introspection runs
        # deterministic-only (anomaly detection, event counting,
        # guidance summary classification) without LLM calls.
        self.introspection_llm: bool = introspection_cfg.get("llm", True)

    def get_agent_llm_config(self, agent_type: str) -> dict[str, Any]:
        """Get LLM provider/model config for an agent type.

        Layers (later wins per-key):
        1. ``llm.*``                       — global default
        2. ``_BUILTIN_AGENT_CAPABILITIES`` — per-agent output
           budget (e.g. max_tokens). Never touches model.
        3. ``agent_models.<type>``         — per-agent override

        ``llm.model`` is the default for ALL agents. Use
        ``agent_models.<type>`` only when a specific agent
        needs a different model (e.g. a cheaper model for
        introspection).
        """
        base = {"provider": self.llm_provider, "model": self.llm_model}
        if self.llm_api_key_secret is not None:
            base["api_key_secret"] = self.llm_api_key_secret
        if self.llm_provider == "openai":
            base["api"] = self.llm_api

        # Capability defaults (max_tokens etc) — always applied.
        capabilities = self._BUILTIN_AGENT_CAPABILITIES.get(agent_type)
        if capabilities:
            base.update(capabilities)

        # Explicit per-agent overrides from config.
        if agent_type in self._agent_models:
            agent_cfg = self._agent_models[agent_type]
            configured_provider = agent_cfg.get("provider", self.llm_provider)
            if (
                _provider_family(configured_provider)
                != _provider_family(self.llm_provider)
                and "api_key_secret" not in agent_cfg
            ):
                # A credential reference belongs to the provider it was
                # configured alongside; do not pass it to another vendor.
                base.pop("api_key_secret", None)
            base.update(agent_cfg)
        if base.get("provider") == "openai" and "api" not in base:
            base["api"] = self.llm_api
        return base

    @staticmethod
    def _configured_timeout(value: Any, source: str) -> float | None:
        """Parse a timeout without logging potentially sensitive values."""
        if value is None:
            return None
        try:
            if isinstance(value, bool):
                raise TypeError("timeout must not be boolean")
            timeout = float(value)
            if not math.isfinite(timeout) or timeout < 0:
                raise ValueError("timeout must be finite and non-negative")
        except (TypeError, ValueError, OverflowError):
            logger.warning("Invalid %s; using the next timeout default", source)
            return None
        return timeout

    def get_agent_llm_timeout(
        self, agent_type: str, *, model: str | None = None
    ) -> float:
        """Resolve timeout by agent, selected model, then global default."""
        agent_cfg = self._agent_models.get(agent_type, {})
        timeout = self._configured_timeout(
            agent_cfg.get("timeout"), f"agent_models.{agent_type}.timeout"
        )
        if timeout is not None:
            return timeout
        if model is None:
            model = self.get_agent_llm_config(agent_type).get("model") or self.llm_model
        timeout = self._configured_timeout(
            self._model_timeouts.get(model), f"llm.model_timeouts[{model!r}]"
        )
        if timeout is not None:
            return timeout
        return self._BUILTIN_MODEL_TIMEOUTS.get(model, self.llm_timeout)

    def get_agent_max_iterations(self, agent_type: str) -> int | None:
        """Get max_iterations for an agent type.

        Layers (first match wins):
        1. agent_iterations.<agent_type>  — explicit per-agent config
        2. agent_iterations.default       — explicit catch-all
        3. _BUILTIN_AGENT_ITERATIONS      — built-in defaults
        4. None                           — agent constructor default

        Uses ``is not None`` checks so 0 (unlimited) is a valid value.
        """
        val = self._agent_iterations.get(agent_type)
        if val is not None:
            return int(val)
        default_val = self._agent_iterations.get("default")
        if default_val is not None:
            return int(default_val)
        builtin = self._BUILTIN_AGENT_ITERATIONS.get(agent_type)
        if builtin is not None:
            return builtin
        return None


def _sanitize_url(url: str) -> str:
    """Strip credentials from a URL (userinfo, query, fragment)."""
    from urllib.parse import urlparse, urlunparse

    try:
        parsed = urlparse(url)
        hostname = parsed.hostname or ""
        # ``hostname`` drops userinfo, but preserve the useful non-secret port.
        # Bracket IPv6 literals when rebuilding the authority component.
        if ":" in hostname and not hostname.startswith("["):
            hostname = f"[{hostname}]"
        port = f":{parsed.port}" if parsed.port is not None else ""
        return urlunparse((parsed.scheme, hostname + port, parsed.path, "", "", ""))
    except (TypeError, ValueError):
        return "(invalid URL)"


_POLICY_KEYS = frozenset(
    {
        "on_existing_install",
        "install_method",
        "install_script",
        "install_target_path",
        "verify_command",
        "update_command",
        "run_install_as_root",
    }
)


def _redacted_private_skills(skills_dir: Path) -> dict:
    """Describe private skill files without exposing their private contents."""
    files: dict[str, dict] = {}
    if not skills_dir.is_dir():
        return {"path": str(skills_dir), "directory_exists": False, "files": files}

    for path in sorted(skills_dir.glob("*.json")):
        if not path.is_file():
            continue
        entry: dict = {"keys": [], "loaded": False, "policies": {}}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            files[path.stem] = entry
            continue
        if not isinstance(raw, dict):
            files[path.stem] = entry
            continue

        entry["loaded"] = True
        entry["keys"] = sorted(str(key) for key in raw)
        for section_name, section in raw.items():
            if not isinstance(section, dict):
                continue
            policies = {
                key: section[key]
                for key in sorted(_POLICY_KEYS.intersection(section))
                if isinstance(section[key], (bool, int, float, str))
            }
            if policies:
                entry["policies"][str(section_name)] = policies
        files[path.stem] = entry

    return {"path": str(skills_dir), "directory_exists": True, "files": files}


def _redacted_skill_gateway(raw_config: dict) -> dict:
    """Describe bindings and discovery without opening private content files."""
    gateway = raw_config.get("skill_gateway", {})
    if not isinstance(gateway, dict):
        return {"configured": True, "valid_structure": False}
    organization = gateway.get("organization", {})
    if not isinstance(organization, dict):
        return {"configured": True, "valid_structure": False}
    subjects = organization.get("subjects", {})
    if not isinstance(subjects, dict):
        return {"configured": True, "valid_structure": False}

    bindings: dict[str, dict] = {}
    for subject, binding in subjects.items():
        if not isinstance(subject, str) or not isinstance(binding, dict):
            continue
        safe_binding: dict = {}
        # Missing override fields inherit discovery; do not report invented
        # defaults that would imply a different effective binding.
        if binding.get("source") is not None:
            safe_binding["source"] = _redacted_skill_source(binding["source"])
        if binding.get("service_config") is not None:
            service_config = binding["service_config"]
            safe_service_config: dict = {"configured": service_config is not None}
            if isinstance(service_config, dict):
                service_path = service_config.get("path")
                if isinstance(service_path, str) and Path(service_path).is_absolute():
                    safe_service_config["path"] = service_path
            safe_binding["service_config"] = safe_service_config
        for key in ("required", "legacy_config"):
            if key in binding:
                value = binding[key]
                safe_binding[key] = value if isinstance(value, bool) else None
        if isinstance(binding.get("source_id"), str):
            safe_binding["source_id"] = binding["source_id"]
        bindings[subject] = safe_binding

    required = organization.get("required", True)
    try:
        from providers.skills.gateway import organization_source_descriptors

        descriptors = organization_source_descriptors(organization)
    except (TypeError, ValueError):
        descriptors = []
        source_config_invalid = "source" in organization or "sources" in organization
    else:
        source_config_invalid = False
    safe_organization: dict = {
        "required": required if isinstance(required, bool) else None,
        "subjects": bindings,
    }
    if descriptors:
        source_reports = []
        discovered_subjects: dict[str, dict[str, Any]] = {}
        for descriptor in descriptors:
            source_id = descriptor["id"]
            raw_source = descriptor["source"]
            discovery = _redacted_skill_discovery(
                raw_source, required, source_id=source_id
            )
            source_reports.append(
                {
                    "id": source_id,
                    "source": _redacted_skill_source(raw_source),
                    "discovery": discovery,
                }
            )
            for subject, detail in discovery.get("subjects", {}).items():
                item = discovered_subjects.setdefault(
                    subject,
                    {
                        "sources": [],
                        "document_package_discovered": False,
                        "service_config_discovered": False,
                    },
                )
                item["sources"].append(source_id)
                for key in ("document_package_discovered", "service_config_discovered"):
                    item[key] = item[key] or detail.get(key, False)
        safe_organization["sources"] = source_reports
        safe_organization["discovery"] = {
            "status": "discovered"
            if all(
                item["discovery"].get("status") == "discovered"
                for item in source_reports
            )
            else "partially_checked"
            if any(
                item["discovery"].get("status") == "discovered"
                for item in source_reports
            )
            else "not_checked"
            if all(
                item["discovery"].get("status") == "not_checked"
                for item in source_reports
            )
            else "error",
            "source_count": len(source_reports),
            "subject_count": len(discovered_subjects),
            "subjects": discovered_subjects,
        }
        # Preserve the old short form in diagnostics for existing one-source
        # configurations while exposing every source for multi-repo setups.
        if len(source_reports) == 1 and "source" in organization:
            safe_organization["source"] = source_reports[0]["source"]
    elif source_config_invalid:
        safe_organization["discovery"] = {
            "status": "error",
            "error": {
                "code": "invalid_config",
                "message": "Invalid organization source list",
            },
        }
    else:
        safe_organization["discovery"] = {"status": "not_configured"}
    return {
        "configured": bool(descriptors) or bool(bindings) or source_config_invalid,
        "organization": safe_organization,
    }


def _redacted_skill_source(source: object) -> dict:
    """Allowlist supported repository descriptor fields for diagnostics."""
    if not isinstance(source, dict):
        return {"kind": "(invalid)"}
    if source.get("kind") == "path":
        safe_source: dict = {"kind": "path"}
        source_path = source.get("path")
        if isinstance(source_path, str) and Path(source_path).is_absolute():
            safe_source["path"] = source_path
        return safe_source
    if source.get("kind") == "git":
        from providers.skills.git_source import GitSourceError, parse_git_source

        try:
            git_source = parse_git_source(source)
            from urllib.parse import urlsplit

            parsed = urlsplit(git_source.url)
            auth = source.get("auth", {})
            auth_kind = auth.get("kind", "default")
            return {
                "kind": "git",
                "host": parsed.hostname,
                "ref": source.get("ref", "main"),
                "auth_method": auth_kind,
                "authentication_configured": auth_kind != "default",
            }
        except (GitSourceError, KeyError, TypeError):
            return {"kind": "(invalid)"}
    return {"kind": "(unsupported)"}


def _redacted_skill_discovery(
    source: dict, required: object, *, source_id: str = "default"
) -> dict:
    """Inspect subject descriptors only; report failed catalogs explicitly."""
    from providers.skills.gateway import (
        SkillGatewayError,
        discover_organization_bindings,
    )

    failure: dict = {
        "status": "error",
        "subject_count": None,
        "subjects": {},
        "error": {
            "code": "invalid_config",
            "message": "Invalid organization repository binding",
        },
    }
    if isinstance(source, dict) and source.get("kind") == "git":
        from providers.skills.git_source import GitSourceError, parse_git_source

        if not isinstance(required, bool):
            return failure
        try:
            parse_git_source(source)
        except (GitSourceError, KeyError, TypeError):
            return failure
        return {
            "status": "not_checked",
            "subject_count": None,
            "subjects": {},
        }
    if (
        not isinstance(source, dict)
        or source.get("kind") != "path"
        or "path" not in source
    ):
        return failure
    if not isinstance(required, bool):
        return failure
    try:
        discovered = discover_organization_bindings(
            source["path"], required=required, source_id=source_id
        )
    except SkillGatewayError as exc:
        failure["error"] = {
            "code": exc.code,
            "message": "Organization repository discovery failed",
        }
        return failure

    return {
        "status": "discovered",
        "subject_count": len(discovered),
        "subjects": {
            subject: {
                "document_package_discovered": binding.root is not None,
                "service_config_discovered": binding.service_config is not None,
                "required": binding.required,
            }
            for subject, binding in sorted(discovered.items())
        },
    }


def build_redacted_config(
    config: OrchestratorConfig, *, source: str = "in-process"
) -> dict:
    """Build a diagnostic snapshot of the effective config.

    Uses an allowlist — only known-safe fields are included.
    Secret values (API keys, tokens, vault credentials) are
    never present in the output, by construction. Values in
    user-controlled fields are sanitized or type-validated.
    """
    import paths

    # Import paths at call time so diagnostics describe the service's path
    # environment, including tests and multi-instance deployments.
    agentic_perf_home = paths.AGENTIC_PERF_HOME
    artifact_dir = paths.ARTIFACT_DIR
    config_path = paths.CONFIG_PATH
    private_skills_dir = paths.PRIVATE_SKILLS_DIR
    secrets_dir = paths.SECRETS_DIR

    safe_iterations: dict[str, int] = {}
    for k, v in config._agent_iterations.items():
        try:
            safe_iterations[str(k)] = int(v)
        except (ValueError, TypeError):
            continue

    safe_agent_models: dict[str, dict[str, Any]] = {}
    for k, v in config._agent_models.items():
        if not isinstance(v, dict):
            continue
        safe_agent_models[str(k)] = {
            "provider": str(v.get("provider", "")),
            "model": str(v.get("model", "")),
            "api_key_secret_configured": v.get("api_key_secret") is not None,
        }
        if "timeout" in v:
            safe_agent_models[str(k)]["timeout"] = config.get_agent_llm_timeout(k)

    safe_model_timeouts: dict[str, float] = dict(config._BUILTIN_MODEL_TIMEOUTS)
    for model, value in config._model_timeouts.items():
        if not isinstance(model, str):
            continue
        timeout = config._configured_timeout(value, f"llm.model_timeouts[{model!r}]")
        if timeout is not None:
            safe_model_timeouts[model] = timeout

    effective_providers = {config.llm_provider}
    for agent_config in config._agent_models.values():
        if isinstance(agent_config, dict):
            provider = agent_config.get("provider", config.llm_provider)
            if isinstance(provider, str):
                effective_providers.add(provider)
    provider_safety_profiles: dict[str, dict[str, Any]] = {}
    for provider in sorted(
        provider_name
        for provider_name in effective_providers
        if isinstance(provider_name, str)
    ):
        profile = provider_safety_profile(provider)
        if config.moderation_enabled:
            profile["application_layer"] = {
                "control": "deterministic-hap-moderation",
                "fail_closed": True,
                "categories": list(MODERATION_CATEGORIES),
            }
        provider_safety_profiles[provider] = profile

    snapshot: dict = {
        "instance_name": config.instance_name,
        "agentic_perf_home": str(agentic_perf_home),
        "config_path": str(config_path),
        "config_file_exists": config_path.exists(),
        "runtime": {
            "source": source,
            "pid": os.getpid(),
            "config_reload": "per-dispatch",
            "private_skills_cache": "until-restart",
            "restart_required_after_private_skill_change": True,
            "organization_skill_cache": "ticket-lifetime",
            "organization_skill_source_refresh": "new-ticket-first-use",
        },
        "paths": {
            "private_skills_dir": str(private_skills_dir),
            "secrets_dir": str(secrets_dir),
            "artifact_dir": str(artifact_dir),
        },
        "private_skills": _redacted_private_skills(private_skills_dir),
        "skill_gateway": _redacted_skill_gateway(config.raw),
        "state_store": {
            "url": _sanitize_url(config.state_store_url),
            "port": config.state_store_port,
        },
        "llm": {
            "provider": config.llm_provider,
            "model": config.llm_model,
            "backend": config.llm_backend,
            "region": config.llm_region,
            "api": config.llm_api,
            "api_key_secret_configured": config.llm_api_key_secret is not None,
            "timeout": config.llm_timeout,
            "model_timeouts": safe_model_timeouts,
            "max_tokens": config.llm_max_tokens,
            "reasoning_effort": config.llm_reasoning_effort,
            "provider_safety_profiles": provider_safety_profiles,
        },
        "moderation": {
            "enabled": config.moderation_enabled,
            "fail_closed": True,
            "categories": list(MODERATION_CATEGORIES),
        },
        "orchestrator": {
            "poll_interval": config.poll_interval,
            "jumpstarter_lease_sweep_interval_seconds": (
                config.jumpstarter_lease_sweep_interval_seconds
            ),
            "global_max_iterations": config.global_max_iterations,
            "agent_task_timeout": config.agent_task_timeout,
            "stale_task_timeout": config.stale_task_timeout,
            "max_concurrent_agents": config.max_concurrent_agents,
            "max_concurrent_teardowns": config.max_concurrent_teardowns,
            "skip_teardown": config.skip_teardown,
            "leader_lease_ttl_seconds": config.leader_lease_ttl_seconds,
            "leader_lease_renew_interval": config.leader_lease_renew_interval,
            "leader_lease_max_attempts": config.leader_lease_max_attempts,
            "leader_lease_drain_timeout_seconds": (
                config.leader_lease_drain_timeout_seconds
            ),
            "leader_lease_recovery_delay_seconds": (
                config.leader_lease_recovery_delay_seconds
            ),
        },
        "harness": {
            "crucible_home": config.crucible_home,
            "zathras_home": config.zathras_home,
        },
        "introspection": {
            "enabled": config.introspection_enabled,
            "llm": config.introspection_llm,
        },
        "budget": {
            "session_cost_usd": config.budget_session_cost_usd,
        },
        "ssh": {
            "key_configured": config.ssh_key is not None,
            "vault_secret_configured": config.ssh_key_vault_secret is not None,
        },
        "agent_iterations": safe_iterations,
        "agent_models": safe_agent_models,
    }
    return snapshot


def _effective_config_path() -> Path:
    import paths

    return paths.AGENTIC_PERF_HOME / "effective-config.json"


def write_effective_config(config: OrchestratorConfig) -> dict:
    """Persist the service's redacted config for authenticated diagnostics.

    The file contains an allowlisted snapshot only and is atomically replaced.
    It is intentionally not treated as input configuration.
    """
    snapshot = build_redacted_config(config, source="orchestrator")
    destination = _effective_config_path()
    snapshot["runtime"]["written_at"] = datetime.now(timezone.utc).isoformat()
    from providers.execution import AuditedFilesystem

    filesystem = AuditedFilesystem.system(destination.parent)
    filesystem.mkdir(".", mode=0o777)
    filesystem.write(
        destination.name,
        json.dumps(snapshot, indent=2) + "\n",
        mode=0o600,
    )
    return snapshot


def read_effective_config() -> dict | None:
    """Read a live service snapshot, ignoring stale or malformed files."""
    path = _effective_config_path()
    try:
        snapshot = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(snapshot, dict):
        return None
    runtime = snapshot.get("runtime")
    if not isinstance(runtime, dict) or runtime.get("source") != "orchestrator":
        return None
    pid = runtime.get("pid")
    if not isinstance(pid, int) or pid <= 0:
        return None
    try:
        os.kill(pid, 0)
    except OSError:
        return None
    return snapshot


def _env_or_cfg(
    env_key: str,
    cfg: dict,
    cfg_key: str,
    default: float,
) -> float:
    """Resolve a float config value from env var or config dict.

    Uses explicit None checks instead of ``or`` so that
    legitimate zero values are not treated as missing.
    """
    env_val = os.environ.get(env_key)
    if env_val is not None:
        return float(env_val)
    cfg_val = cfg.get(cfg_key)
    if cfg_val is not None:
        return float(cfg_val)
    return float(default)


def _env_float(key: str) -> float | None:
    val = os.environ.get(key)
    if val is not None:
        try:
            return float(val)
        except ValueError:
            pass
    return None
