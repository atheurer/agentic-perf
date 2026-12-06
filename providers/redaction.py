from __future__ import annotations

import base64
import json
import logging
import os
import re
import threading
from collections.abc import Iterable
from urllib.parse import quote as url_quote

logger = logging.getLogger(__name__)

_MIN_VALUE_LEN = 8

_DENYLIST = frozenset(
    {
        "root",
        "admin",
        "password",
        "changeme",
        "true",
        "false",
        "localhost",
        "default",
    }
)

_MAX_DEPTH = 20
_MAX_NODES = 10_000

# Only bootstrap values whose names clearly identify credentials.  This keeps
# process startup from treating arbitrary application configuration as secret.
_SENSITIVE_ENV_NAME = re.compile(
    r"(?:^AGENTIC_PERF_API_TOKEN$|(?:TOKEN|PASSWORD|SECRET|API_KEY|"
    r"CREDENTIALS?|PRIVATE_KEY|ACCESS_KEY)$)"
)

_SENSITIVE_JSON_KEYS = frozenset(
    {
        "password",
        "secret",
        "token",
        "key",
        "credential",
        "api_key",
        "private_key",
        "access_key",
        "secret_key",
    }
)


def _is_sensitive_json_key(value: str) -> bool:
    """Recognize credential key names with common prefixes and suffixes."""
    normalized = re.sub(r"[^a-z0-9]", "", value.casefold())
    sensitive_names = {re.sub(r"[^a-z0-9]", "", key) for key in _SENSITIVE_JSON_KEYS}

    # Config serializers append these descriptors to credential-shaped names
    # (for example ``token_values`` or ``password_string``). Strip only one
    # recognized suffix, then verify the remaining name identifies a secret.
    for suffix in ("values", "value", "vals", "val", "strings", "string"):
        if normalized.endswith(suffix):
            candidate = normalized[: -len(suffix)]
            if candidate in sensitive_names or candidate.endswith(
                (
                    "password",
                    "passwd",
                    "secret",
                    "token",
                    "apikey",
                    "privatekey",
                    "accesskey",
                    "secretkey",
                    "credential",
                    "credentials",
                    "authorization",
                )
            ):
                return True
    if normalized in sensitive_names:
        return True
    return normalized.endswith(
        (
            "password",
            "passwd",
            "secret",
            "token",
            "apikey",
            "privatekey",
            "accesskey",
            "secretkey",
            "credential",
            "credentials",
            "authorization",
        )
    )


DEFAULT_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "bearer_token",
        re.compile(r"(Bearer\s+)\S+"),
    ),
    (
        "authorization_header",
        re.compile(r"(Authorization:\s*)\S+"),
    ),
    (
        "aws_access_key",
        re.compile(r"AKIA[A-Z0-9]{16}"),
    ),
    (
        "aws_secret_key",
        re.compile(r"(?<=AWS_SECRET_ACCESS_KEY[=:])\s*\S+"),
    ),
    (
        "credential_assignment",
        re.compile(
            r"((?:^|[\s,{;[(])[\"']?"
            r"[a-z0-9_.-]*(?:password|passwd|secret|token|"
            r"api[_-]?key|access[_-]?key|private[_-]?key|secret[_-]?key|"
            r"credentials?|authorizations?)(?:[_-]?(?:value|values|val|vals|string|strings))?"
            r"[\"']?\s*[=:]\s*)"
            r"(?:\"(?:\\.|[^\"\\\r\n])*\"|"
            r"'(?:\\.|[^'\\\r\n])*'|[^\s,;})\]]+)",
            re.IGNORECASE,
        ),
    ),
    (
        "password_cli_flag",
        re.compile(r"--password[= ]\S+"),
    ),
    (
        "env_sensitive_key",
        re.compile(
            r"(-e\s+"
            r"(?:KUBEADMIN_PASSWORD|[A-Z_]*(?:SECRET|TOKEN|API_KEY))"
            r"[= ])\S+",
        ),
    ),
    (
        "ssh_public_key",
        re.compile(
            r"\b(?:ssh-[\w@.-]+|ecdsa-sha2-[\w@.-]+|sk-[\w@.-]+)[ \t]+AAAA[A-Za-z0-9+/=]+"
        ),
    ),
    (
        "pem_block",
        re.compile(r"-----BEGIN [A-Z ]+-----[\s\S]+?-----END [A-Z ]+-----"),
    ),
    (
        "inline_url_creds",
        re.compile(r"(://)[^@\s]+@"),
    ),
    (
        "pexpect_sendline",
        re.compile(r"(child\.sendline\()(['\"])[^'\"]+(\2\))"),
    ),
]


def _make_pattern_replacer(
    name: str,
    pattern: re.Pattern[str],
) -> callable:
    """Build a replacer that preserves captured group prefixes/suffixes."""
    n_groups = pattern.groups
    if n_groups == 0:
        marker = f"[REDACTED:pattern#{name}]"
        return lambda m: marker

    def _replacer(m: re.Match[str]) -> str:
        parts = []
        for i in range(1, n_groups + 1):
            g = m.group(i)
            if g is not None:
                parts.append(g)
        if parts:
            return parts[0] + f"[REDACTED:pattern#{name}]"
        return f"[REDACTED:pattern#{name}]"

    return _replacer


class _TicketRegistry:
    """Per-ticket container for registered secret values."""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self._compiled: re.Pattern[str] | None = None

    def add(self, path: str, value: str) -> None:
        self.values[path] = value
        self._rebuild()

    def _rebuild(self) -> None:
        if not self.values:
            self._compiled = None
            return
        # Longest-first so longer values match before substrings
        escaped = [
            re.escape(value)
            for value in sorted(
                set(self.values.values()), key=lambda value: (-len(value), value)
            )
        ]
        self._compiled = re.compile("|".join(escaped))

    @property
    def compiled(self) -> re.Pattern[str] | None:
        return self._compiled


class Redactor:
    """Per-ticket secret value and pattern redaction engine.

    Standalone — does not wire into EventBus or SecretsProvider.

    Registration and redaction take a small registry lock so producers can
    safely register a value while another producer is emitting a trace.
    """

    def __init__(self) -> None:
        self._registries: dict[str, _TicketRegistry] = {}
        self._patterns: list[tuple[str, re.Pattern[str]]] = list(DEFAULT_PATTERNS)
        self._lock = threading.RLock()

    def register(
        self,
        ticket_id: str,
        path: str,
        value: str,
    ) -> None:
        """Register a secret value for redaction on a ticket.

        Also registers base64 and URL-encoded variants. Rejects
        values shorter than _MIN_VALUE_LEN or in _DENYLIST.
        If the value parses as JSON with sensitive keys, the
        individual field values are registered separately.
        """
        if len(value) < _MIN_VALUE_LEN:
            logger.debug(
                "Redactor: skipping short value for %s (len=%d)",
                path,
                len(value),
            )
            return

        if value.lower() in _DENYLIST:
            logger.debug(
                "Redactor: skipping denylisted value for %s",
                path,
            )
            return

        with self._lock:
            registry = self._registries.setdefault(ticket_id, _TicketRegistry())
            registry.add(path, value)

            b64_val = base64.b64encode(value.encode()).decode()
            if b64_val != value:
                registry.add(f"{path}#base64", b64_val)

            url_val = url_quote(value, safe="")
            if url_val != value:
                registry.add(f"{path}#urlenc", url_val)
            self._try_json_decompose(ticket_id, path, value)

    def _try_json_decompose(
        self,
        ticket_id: str,
        path: str,
        value: str,
    ) -> None:
        """Extract sensitive fields from JSON blobs for independent redaction.

        Only inspects top-level keys — nested JSON structures are not
        recursed into (by design: vault credential blobs are flat).
        """
        try:
            parsed = json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return

        if not isinstance(parsed, dict):
            return

        for key, inner in parsed.items():
            if (
                key.lower() in _SENSITIVE_JSON_KEYS
                and isinstance(inner, str)
                and len(inner) >= _MIN_VALUE_LEN
                and inner.lower() not in _DENYLIST
            ):
                inner_path = f"{path}.{key}"
                with self._lock:
                    registry = self._registries.setdefault(ticket_id, _TicketRegistry())
                    registry.add(inner_path, inner)
                    b64_val = base64.b64encode(inner.encode()).decode()
                    if b64_val != inner:
                        registry.add(f"{inner_path}#base64", b64_val)
                    url_val = url_quote(inner, safe="")
                    if url_val != inner:
                        registry.add(f"{inner_path}#urlenc", url_val)

    def deregister_ticket(self, ticket_id: str) -> None:
        """Remove all registered values for a ticket."""
        with self._lock:
            self._registries.pop(ticket_id, None)

    def redact(self, ticket_id: str, data: dict) -> dict:
        """Recursively redact registered values and pattern matches.

        Fail-closed: on any exception, returns a safe error dict
        rather than leaking raw data.
        """
        try:
            return self._redact_recursive(ticket_id, data, depth=0, counter=[0])
        except Exception as exc:
            logger.error("Redaction failed for %s: %s", ticket_id, exc)
            return {
                "redaction_error": type(exc).__name__,
                "original_keys": (list(data.keys()) if isinstance(data, dict) else []),
            }

    def redact_string(self, ticket_id: str, text: str) -> str:
        """Apply value regex + pattern regexes to a single string.

        Fail-closed: returns a redaction-error placeholder on any
        exception rather than propagating the raw text.
        """
        try:
            return self.redact_string_scopes([ticket_id], text)
        except Exception as exc:
            logger.error(
                "redact_string failed for %s: %s", ticket_id, type(exc).__name__
            )
            return "[REDACTED:redaction_error]"

    def redact_string_scopes(self, ticket_ids: Iterable[str], text: str) -> str:
        """Apply value and pattern redaction from multiple ticket scopes.

        Every registered value from every scope is matched against the original
        text, and overlapping spans are merged before replacement. This keeps
        a shorter credential from exposing the prefix/suffix of a longer one
        and preserves distinct values registered under the same path.
        """
        try:
            scopes = list(dict.fromkeys(t for t in ticket_ids if t))
            if not scopes:
                return self.redact_string("unknown", text)
            with self._lock:
                pairs: list[tuple[str, str]] = []
                for scope in scopes:
                    registry = self._registries.get(scope)
                    if registry:
                        pairs.extend(registry.values.items())
                spans: list[tuple[int, int, str]] = []
                for path, value in pairs:
                    if not value:
                        continue
                    start = 0
                    while True:
                        index = text.find(value, start)
                        if index < 0:
                            break
                        spans.append((index, index + len(value), path))
                        start = index + 1
                if spans:
                    spans.sort(key=lambda span: (span[0], -span[1], span[2]))
                    merged: list[tuple[int, int, str]] = []
                    for start, end, path in spans:
                        if merged and start < merged[-1][1]:
                            prev_start, prev_end, prev_path = merged[-1]
                            merged[-1] = (prev_start, max(prev_end, end), prev_path)
                        else:
                            merged.append((start, end, path))
                    chunks: list[str] = []
                    cursor = 0
                    for start, end, path in merged:
                        chunks.append(text[cursor:start])
                        chunks.append(f"[REDACTED:{path}]")
                        cursor = end
                    chunks.append(text[cursor:])
                    text = "".join(chunks)
                for name, pattern in self._patterns:
                    text = pattern.sub(_make_pattern_replacer(name, pattern), text)
            return text
        except Exception as exc:
            logger.error("redact_string_scopes failed: %s", type(exc).__name__)
            return "[REDACTED:redaction_error]"

    @staticmethod
    def _cap_redact(data: object, reason: str) -> object:
        """Return a safe placeholder when depth/node caps are exceeded."""
        if isinstance(data, str):
            return f"[REDACTED:{reason}]"
        if isinstance(data, dict):
            return {f"[REDACTED:{reason}]": True}
        if isinstance(data, list):
            return [f"[REDACTED:{reason}]"]
        return data

    def _redact_recursive(
        self,
        ticket_id: str,
        data: object,
        depth: int,
        counter: list[int],
    ) -> object:
        counter[0] += 1
        if counter[0] > _MAX_NODES:
            return self._cap_redact(data, "node_limit_exceeded")
        if depth > _MAX_DEPTH:
            return self._cap_redact(data, "depth_limit_exceeded")

        if isinstance(data, dict):
            sensitive_argument = any(
                isinstance(data.get(descriptor_key), str)
                and _is_sensitive_json_key(data[descriptor_key])
                for descriptor_key in ("arg", "name", "parameter", "option")
            )
            return {
                (self.redact_string(ticket_id, k) if isinstance(k, str) else k): (
                    "[REDACTED:sensitive_key]"
                    if isinstance(k, str)
                    and (
                        _is_sensitive_json_key(k)
                        or (
                            sensitive_argument
                            and re.sub(r"[^a-z0-9]", "", k.casefold())
                            in {
                                "val",
                                "vals",
                                "value",
                                "values",
                                "default",
                                "defaultval",
                                "defaultvals",
                                "defaultvalue",
                                "defaultvalues",
                            }
                        )
                    )
                    else self._redact_recursive(ticket_id, v, depth + 1, counter)
                )
                for k, v in data.items()
            }

        if isinstance(data, list):
            return [
                self._redact_recursive(ticket_id, item, depth + 1, counter)
                for item in data
            ]

        if isinstance(data, str):
            return self.redact_string(ticket_id, data)

        return data


# Long-lived process registry shared by secret providers, progress reporting,
# and ticket-local MCP payload capture.
_shared_redactor = Redactor()


def get_shared_redactor() -> Redactor:
    return _shared_redactor


def bootstrap_shared_redactor_from_environment(ticket_id: str | None = None) -> None:
    """Register credential-shaped environment values in this process.

    Stdio MCP children intentionally do not receive secrets through trace
    metadata.  They inherit only the environment already required to run and
    use this narrow name allowlist to make those values available to the same
    redactor used by providers, progress, payloads, and errors.
    """
    scope = ticket_id or os.environ.get("TICKET_ID")
    if not scope:
        return
    redactor = get_shared_redactor()
    for name, value in os.environ.items():
        if value and _SENSITIVE_ENV_NAME.search(name):
            redactor.register(scope, f"env/{name}", value)
