"""Deterministic host-identity extraction and binding resolution.

Triage used to be the only stage that copied user-provided host identities out
of ticket prose into ``required_hosts[].host``. A single dropped DNS label in
that transcription travelled through every later handoff and wedged the ticket
permanently, because the stored string was re-validated verbatim on every step
transition (#1381, PERF-8807325A).

The structural fix is to stop asking the model to copy identities at all. Code
extracts candidates from human-authored ticket text and exposes them as short
references (``H1``, ``H2``, ...). Triage selects a reference; this provider is
the single place that resolves it back to the canonical string.

The legacy transcription helpers remain deliberately conservative:

- Extraction recognizes FQDN-shaped tokens, IP literals, and explicitly
  quoted SSH aliases in human-authored host-role declarations. It never
  invents hostnames.
- Recovery accepts only an exact case-insensitive match, or a unique
  candidate that differs from the submitted string by EXACTLY ONE omitted
  interior DNS label (the observed failure mode — a dropped middle label
  like ``rdu3.``). First and last labels must be identical. There is no
  edit-distance or multi-label matching.

Uniqueness is not proof that the submitted string was itself a typo: a
submitted real host A can still resemble a different real host B in the
ticket text. Triage therefore surfaces every recovery as an operator-facing
correction note rather than binding it silently.
"""

from __future__ import annotations

import difflib
import hashlib
import ipaddress
import json
import re
from typing import Any

from providers.comment_authors import is_machine_comment_author

# FQDN-shaped tokens: DNS labels separated by dots, at least two labels,
# each label 1-63 chars of letters/digits/hyphen not starting or ending
# with a hyphen. Must not be preceded/followed by more name characters.
_HOST_TOKEN = re.compile(
    r"(?<![A-Za-z0-9.-])"
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?![A-Za-z0-9-])"
)

# Single-label SSH aliases are authoritative only when explicitly quoted in a
# host-role declaration. Ordinary prose and agent-generated values must not
# become guessed host identities.
_DECLARED_SSH_ALIAS = re.compile(
    r"(?<![\w.-])(?:controller|client|server|sut|host|hostname|endpoint)"
    r"(?:[ \t]+(?:ssh(?:[ \t]+alias)?|alias|hostname)(?:[ \t]*[:=][ \t]*|[ \t]+)"
    r"|[ \t]*[:=][ \t]*"
    r"|[ \t]+(?=`[A-Za-z]*[0-9-]))"
    r"`(?P<alias>[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)`",
    re.IGNORECASE,
)

# IPv4 and IPv6 literals, surrounded by non-address characters.
_IPV4_TOKEN = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")
_IPV6_TOKEN = re.compile(
    r"(?<![A-Fa-f0-9:])[A-Fa-f0-9:]*:[A-Fa-f0-9:]+(?![A-Fa-f0-9:])"
)

_HOST_REF = re.compile(r"^[Hh][1-9][0-9]*$")
_HOST_REF_TOKEN = re.compile(r"\b([Hh][1-9][0-9]*)\b")
_HOST_REF_ARGUMENT = re.compile(r"^host_ref:([Hh][1-9][0-9]*)$", re.IGNORECASE)


def is_host_ref(value: object) -> bool:
    """Return whether *value* uses the app-owned H<n> handle syntax."""
    return isinstance(value, str) and _HOST_REF.fullmatch(value.strip()) is not None


def parse_host_ref_argument(value: object) -> str | None:
    """Parse the unambiguous reference syntax used by SSH tool arguments."""
    if not isinstance(value, str):
        return None
    match = _HOST_REF_ARGUMENT.fullmatch(value.strip())
    return match.group(1).upper() if match else None


def resolve_app_host_reference(
    value: object,
    bindings: object,
    *,
    role: str | None = None,
    allow_exact_hosts: set[str] | None = None,
    identity_field: str = "host",
    allow_unrecorded_role: bool = False,
) -> tuple[str | None, str | None]:
    """Resolve a host handle or exact bound identity at a trusted boundary.

    The caller supplies ticket-owned ``host_bindings``. Handles resolve only
    when exactly one binding exists. Literal identities are accepted only on
    an exact normalized match when a binding registry is present. This keeps
    abbreviations and unknown H<n> values from becoming SSH targets. A caller
    with independent allocation evidence can opt into accepting role-less bindings.
    """
    if not isinstance(value, str) or not value.strip():
        return None, "host identity must be a non-empty string"
    trusted_hosts = {
        _host_key(host): _canonical_host(host)
        for host in (allow_exact_hosts or set())
        if isinstance(host, str) and host.strip()
    }
    if not isinstance(bindings, dict):
        if is_host_ref(value):
            return None, f"unknown host_ref {value!r}; host bindings are unavailable"
        if role:
            return (
                None,
                f"exact host identity {value!r} has no authoritative role binding",
            )
        canonical = _canonical_host(value)
        if _host_key(canonical) not in trusted_hosts:
            return None, f"unbound host identity {value!r}; use a registered host_ref"
        return trusted_hosts.get(_host_key(canonical), canonical), None

    records: list[tuple[str, dict[str, Any]]] = []
    for ref, record in bindings.items():
        if not is_host_ref(ref) or not isinstance(record, dict):
            continue
        host = record.get(identity_field) or record.get("host")
        if isinstance(host, str) and host.strip():
            records.append((str(ref), record))

    submitted_ref = value.strip().casefold()
    if is_host_ref(value):
        matches = [record for ref, record in records if ref.casefold() == submitted_ref]
        if len(matches) != 1:
            reason = "ambiguous" if matches else "unknown"
            return None, f"{reason} host_ref {value!r}; valid references: " + (
                ", ".join(ref for ref, _ in records) or "none"
            )
        record = matches[0]
        canonical = _canonical_host(str(record.get(identity_field) or record["host"]))
        recorded_roles = _binding_roles(record)
        if role and recorded_roles and not _binding_has_role(record, role):
            return None, (
                f"host_ref {value!r} is not bound to role {role!r}; "
                f"recorded roles: {recorded_roles}"
            )
        if role and not recorded_roles and not allow_unrecorded_role:
            return None, f"host_ref {value!r} has no authoritative role binding"
        return canonical, None

    submitted = _canonical_host(value)
    normalized = _host_key(submitted)

    def binding_identities(record: dict[str, Any]) -> set[str]:
        values = [record.get("host"), record.get("ssh_host")]
        aliases = record.get("identity_aliases", [])
        if isinstance(aliases, list):
            values.extend(aliases)
        return {
            _host_key(value)
            for value in values
            if isinstance(value, str) and value.strip()
        }

    all_matches = [
        record for _ref, record in records if normalized in binding_identities(record)
    ]
    matches = [
        record
        for record in all_matches
        if role is None or _binding_has_role(record, role)
    ]
    if (
        role
        and allow_unrecorded_role
        and not any(_binding_roles(r) for r in all_matches)
    ):
        matches = all_matches
    if len(matches) == 1:
        return _canonical_host(
            str(matches[0].get(identity_field) or matches[0]["host"])
        ), None
    if len(matches) > 1:
        identities = {
            _host_key(str(record.get(identity_field) or record.get("host") or ""))
            for record in matches
        }
        if len(identities) == 1:
            return _canonical_host(
                str(matches[0].get(identity_field) or matches[0]["host"])
            ), None
        return None, f"ambiguous exact host identity {value!r} for role {role!r}"
    if all_matches and role:
        return None, f"exact host identity {value!r} is not bound to role {role!r}"
    if role:
        return None, f"exact host identity {value!r} has no authoritative role binding"
    if normalized in trusted_hosts:
        return trusted_hosts[normalized], None
    if records:
        closest = _closest_candidate(
            submitted,
            [{"host": record.get("host")} for _ref, record in records],
        )
        detail = f"unbound host identity {value!r}; use a registered host_ref"
        if closest:
            detail += f" (closest recorded identity: {closest!r})"
        return None, detail
    if trusted_hosts:
        return None, f"unbound host identity {value!r}; use a registered host_ref"
    return (
        None,
        f"unbound host identity {value!r}; no ticket-backed identity is available",
    )


def ticket_host_identity_addresses(ticket: object) -> set[str]:
    """Return exact host addresses already recorded on a ticket."""
    if not isinstance(ticket, dict):
        return set()
    fields = ticket.get("custom_fields")
    result: set[str] = set()
    if isinstance(fields, dict):
        bindings = fields.get("host_bindings")
        if isinstance(bindings, dict):
            for binding in bindings.values():
                if isinstance(binding, dict):
                    for field_name in ("host", "ssh_host"):
                        host = binding.get(field_name)
                        if isinstance(host, str) and host.strip():
                            result.add(_canonical_host(host))
                    aliases = binding.get("identity_aliases", [])
                    if isinstance(aliases, list):
                        result.update(
                            _canonical_host(host)
                            for host in aliases
                            if isinstance(host, str) and host.strip()
                        )
    text_parts = [ticket.get("summary", ""), ticket.get("description", "")]
    comments = ticket.get("comments")
    if isinstance(comments, list):
        text_parts.extend(
            comment.get("body", "")
            for comment in comments
            if is_human_authored_comment(comment)
        )
    for text in text_parts:
        if isinstance(text, str):
            result.update(
                _canonical_host(host) for host in extract_host_identities(text)
            )
    return result


def redact_host_identity_text(value: object, resolved_to_ref: dict[str, str]) -> object:
    """Replace an exact host value without rewriting arbitrary text or data."""
    if isinstance(value, str):
        target = _host_key(value)
        for host, ref in resolved_to_ref.items():
            if target == _host_key(host):
                return ref
        return value
    return value


_HOST_IDENTITY_OUTPUT_FIELDS = frozenset(
    {
        "host",
        "hostname",
        "fqdn",
        "ssh_host",
        "target_host",
        "server_ssh_host",
        "client_ssh_host",
        "controller",
        "controller_host",
        "source_host",
        "destination_host",
        "from",
        "to",
    }
)
_HOST_IDENTITY_LIST_FIELDS = frozenset(
    {"hosts", "hostnames", "reachable", "unreachable"}
)
_HOST_IDENTITY_MAP_FIELDS = frozenset(
    {"host_map", "hosts_by_name", "host_results", "per_host", "results"}
)


def redact_host_identity_payload(
    value: object, resolved_to_ref: dict[str, str]
) -> object:
    """Redact host identities only in known identity fields of structured data.

    Interface IPs, CIDRs, run-file text, and arbitrary stdout are data values,
    so they are preserved even when they contain a host identity as a prefix.
    """
    if not resolved_to_ref:
        return value
    normalized_refs = {
        _host_key(host): ref
        for host, ref in resolved_to_ref.items()
        if isinstance(host, str) and isinstance(ref, str)
    }

    def redact_host_value(item: object) -> object:
        if isinstance(item, str):
            return normalized_refs.get(_host_key(item), item)
        if isinstance(item, list):
            return [redact_host_value(part) for part in item]
        if isinstance(item, tuple):
            return tuple(redact_host_value(part) for part in item)
        return redact_nested(item)

    def redact_nested(item: object, parent_key: str = "") -> object:
        if isinstance(item, dict):
            result: dict[object, object] = {}
            for key, child in item.items():
                normalized_key = key.casefold() if isinstance(key, str) else ""
                if normalized_key in _HOST_IDENTITY_OUTPUT_FIELDS:
                    result[key] = redact_host_value(child)
                elif normalized_key in _HOST_IDENTITY_LIST_FIELDS:
                    result[key] = redact_host_value(child)
                elif normalized_key in _HOST_IDENTITY_MAP_FIELDS and isinstance(
                    child, dict
                ):
                    result[key] = {
                        normalized_refs.get(_host_key(str(host_key)), host_key): (
                            redact_nested(host_value)
                        )
                        for host_key, host_value in child.items()
                    }
                else:
                    result[key] = redact_nested(child, normalized_key)
            return result
        if isinstance(item, list):
            return [redact_nested(child, parent_key) for child in item]
        if isinstance(item, tuple):
            return tuple(redact_nested(child, parent_key) for child in item)
        return item

    return redact_nested(value)


def host_bindings_fingerprint(bindings: object) -> str:
    """Hash a ticket host registry for validation and launch fencing."""
    if not isinstance(bindings, dict):
        raise ValueError("ticket host_bindings must be an object")
    encoded = json.dumps(
        bindings,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def host_binding_ref(value: object, bindings: object) -> str | None:
    """Return the host_ref of the single binding *value* identifies with.

    A binding's identity set is its ``host``, ``ssh_host``, and
    ``identity_aliases`` entries. When *value* (an address — FQDN or IP)
    matches exactly one binding, that binding's ref is returned: a stable
    identity that survives representation corrections of the same host
    (FQDN rewritten to IP) and distinguishes different hosts. ``None`` is
    returned for no match, an ambiguous match, or a missing registry, so
    callers can fall back to comparing the address itself.
    """
    if (
        not isinstance(value, str)
        or not value.strip()
        or not isinstance(bindings, dict)
    ):
        return None
    normalized = _host_key(value)
    matches = set()
    for ref, record in bindings.items():
        if not is_host_ref(ref) or not isinstance(record, dict):
            continue
        identities = [record.get("host"), record.get("ssh_host")]
        aliases = record.get("identity_aliases", [])
        if isinstance(aliases, list):
            identities.extend(aliases)
        if any(
            isinstance(item, str) and item.strip() and _host_key(item) == normalized
            for item in identities
        ):
            matches.add(ref.strip().casefold())
    if len(matches) == 1:
        return matches.pop()
    return None


def controller_assignment_fingerprint(ticket: object) -> str:
    """Hash every ticket field that can select the Crucible controller.

    These fields do not establish host trust by themselves. The validation
    still binds the controller to an app-owned registry entry (or a legacy
    validation record). This digest detects changes to the selected
    allocation identity between validation and launch.
    """
    fields = ticket.get("custom_fields", {}) if isinstance(ticket, dict) else {}
    if not isinstance(fields, dict):
        fields = {}
    context = fields.get("crucible_controller_context")
    context = context if isinstance(context, dict) else {}
    ssh_ips = fields.get("ssh_hardware_ips")
    ssh_ips = ssh_ips if isinstance(ssh_ips, dict) else {}
    assigned_ips = fields.get("assigned_hardware_ips")
    assigned_ips = assigned_ips if isinstance(assigned_ips, dict) else {}

    def host_value(value: object) -> str | None:
        return value.strip() if isinstance(value, str) and value.strip() else None

    snapshot = {
        "crucible_controller_context": {
            key: host_value(context.get(key)) for key in ("host", "controller")
        },
        "ssh_hardware_ips_controller": host_value(ssh_ips.get("controller")),
        "assigned_hardware_ips_controller": host_value(assigned_ips.get("controller")),
    }
    encoded = json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _binding_roles(binding: dict[str, Any]) -> list[str]:
    roles = binding.get("roles")
    if not isinstance(roles, list):
        role = binding.get("role")
        roles = [role] if isinstance(role, str) else []
    return sorted({str(item).strip().casefold() for item in roles if str(item).strip()})


def _binding_has_role(binding: dict[str, Any], role: str) -> bool:
    return role.strip().casefold() in _binding_roles(binding)


def register_discovered_host_bindings(
    existing: object,
    endpoints: list[dict[str, Any]],
    *,
    provenance: dict[str, Any],
) -> tuple[dict[str, dict[str, Any]] | None, str | None]:
    """Add handles from a trusted, structured discovery result.

    Repeating the same source and digest is idempotent. Re-reading a source
    identity with a different digest fails closed so a stale run reference
    cannot silently change which host a handle denotes.
    """
    if not isinstance(existing, dict):
        return None, "ticket host_bindings are malformed"
    source_id = provenance.get("source_id")
    digest = provenance.get("digest")
    if (
        not isinstance(source_id, str)
        or not source_id
        or not isinstance(digest, str)
        or not digest
    ):
        return None, "discovery provenance requires source_id and digest"

    if not endpoints:
        return None, "authoritative discovery returned no endpoint identities"
    normalized_endpoints: dict[str, dict[str, Any]] = {}
    for endpoint in endpoints:
        host = endpoint.get("host") if isinstance(endpoint, dict) else None
        roles = endpoint.get("roles") if isinstance(endpoint, dict) else None
        if not isinstance(host, str) or not host.strip():
            return None, "discovered endpoint is missing its exact host identity"
        if (
            not isinstance(roles, list)
            or not roles
            or any(not isinstance(item, str) or not item.strip() for item in roles)
        ):
            return None, f"discovered endpoint {host!r} has ambiguous or missing roles"
        canonical = _canonical_host(host)
        if not (is_ip_literal(canonical) or _HOST_TOKEN.fullmatch(canonical)):
            return None, f"discovered endpoint identity {host!r} is not a host literal"
        role_set = {item.strip().casefold() for item in roles}
        key = _host_key(canonical)
        current = normalized_endpoints.get(key)
        if current is None:
            normalized_endpoints[key] = {"host": canonical, "roles": role_set}
        else:
            current["roles"].update(role_set)

    manifest = [
        {
            "host": endpoint["host"],
            "roles": sorted(endpoint["roles"]),
        }
        for _, endpoint in sorted(normalized_endpoints.items())
    ]
    source_record = {**provenance, "endpoint_manifest": manifest}

    result: dict[str, dict[str, Any]] = {}
    seen_refs: set[str] = set()
    max_ref = 0
    by_host: dict[str, set[str]] = {}
    same_source: list[tuple[str, dict[str, Any]]] = []
    conflicting_source: list[dict[str, Any]] = []
    for raw_ref, raw_binding in existing.items():
        if not is_host_ref(raw_ref) or not isinstance(raw_binding, dict):
            return None, f"ticket host_bindings contains an invalid entry {raw_ref!r}"
        ref = str(raw_ref).upper()
        if ref in seen_refs:
            return None, f"ticket host_bindings has ambiguous reference {ref}"
        seen_refs.add(ref)
        try:
            max_ref = max(max_ref, int(ref[1:]))
        except ValueError:
            return None, f"ticket host_bindings contains invalid reference {ref!r}"
        binding = dict(raw_binding)
        result[ref] = binding
        identities = [binding.get("host"), binding.get("ssh_host")]
        aliases = binding.get("identity_aliases", [])
        if isinstance(aliases, list):
            identities.extend(aliases)
        for identity in identities:
            if isinstance(identity, str) and identity.strip():
                by_host.setdefault(_host_key(identity), set()).add(ref)
        recorded_values = []
        recorded_provenance = binding.get("provenance")
        if isinstance(recorded_provenance, dict):
            recorded_values.append(recorded_provenance)
        discovery_provenance = binding.get("discovery_provenance", [])
        if isinstance(discovery_provenance, list):
            recorded_values.extend(
                item for item in discovery_provenance if isinstance(item, dict)
            )
        for recorded_provenance in recorded_values:
            same_controller_run = recorded_provenance.get(
                "controller"
            ) == provenance.get("controller") and recorded_provenance.get(
                "run_id"
            ) == provenance.get("run_id")
            if recorded_provenance.get("source_id") == source_id:
                same_source.append((ref, recorded_provenance))
            elif same_controller_run and recorded_provenance.get(
                "run_path"
            ) != provenance.get("run_path"):
                conflicting_source.append(recorded_provenance)

    if conflicting_source:
        return None, (
            "conflicting discovery provenance for the same controller/run: "
            "the authorized run path changed"
        )
    if any(len(refs) > 1 for refs in by_host.values()):
        return None, "ticket host_bindings contains duplicate host identities"

    if same_source:
        old_digests = {str(recorded.get("digest") or "") for _, recorded in same_source}
        if old_digests != {digest}:
            return None, (
                f"conflicting or stale discovery for {source_id!r}: "
                f"recorded digest(s) {sorted(old_digests)!r}, received {digest!r}"
            )
        old_paths = {str(recorded.get("run_path") or "") for _, recorded in same_source}
        if old_paths != {str(provenance.get("run_path") or "")}:
            return None, (
                f"conflicting discovery provenance for {source_id!r}: "
                "the authorized run path changed"
            )
        old_manifests = [
            recorded.get("endpoint_manifest")
            for _, recorded in same_source
            if "endpoint_manifest" in recorded
        ]
        if old_manifests and any(item != manifest for item in old_manifests):
            return None, (
                f"discovery source {source_id!r} no longer matches its recorded "
                "endpoint identities or roles"
            )
        recorded_refs = {ref for ref, _ in same_source}
        matched_refs: set[str] = set()
        for key, endpoint in normalized_endpoints.items():
            refs = by_host.get(key, set())
            if len(refs) != 1:
                return None, (
                    f"discovery source {source_id!r} no longer maps endpoint "
                    f"{endpoint['host']!r} to exactly one registered handle"
                )
            ref = next(iter(refs))
            if ref not in recorded_refs:
                return None, (
                    f"discovery source {source_id!r} maps endpoint "
                    f"{endpoint['host']!r} to a different registered handle"
                )
            if key not in {
                _host_key(str(result[ref].get(field) or ""))
                for field in ("host", "ssh_host")
            }:
                return None, (
                    f"discovery source {source_id!r} no longer matches the "
                    f"canonical identity for registered handle {ref}"
                )
            if not set(endpoint["roles"]).issubset(set(_binding_roles(result[ref]))):
                return None, (
                    f"discovery source {source_id!r} no longer matches roles "
                    f"for registered handle {ref}"
                )
            matched_refs.add(ref)
        if matched_refs != recorded_refs:
            return None, (
                f"discovery source {source_id!r} has missing or extra registered endpoints"
            )
        return result, None

    for refs in by_host.values():
        if len(refs) > 1:
            return None, "ticket host_bindings contains duplicate host identities"

    for key, endpoint in normalized_endpoints.items():
        refs = by_host.get(key, set())
        if refs:
            ref = next(iter(refs))
            binding = result[ref]
            primary_keys = {
                _host_key(str(binding.get(field) or ""))
                for field in ("host", "ssh_host")
            }
            if key not in primary_keys:
                previous_host = binding.get("host")
                if isinstance(previous_host, str) and previous_host.strip():
                    aliases = binding.get("identity_aliases", [])
                    if not isinstance(aliases, list):
                        return (
                            None,
                            f"host reference {ref} has malformed identity aliases",
                        )
                    if _host_key(previous_host) != key and all(
                        _host_key(item) != _host_key(previous_host)
                        for item in aliases
                        if isinstance(item, str)
                    ):
                        aliases = [*aliases, previous_host]
                    binding["identity_aliases"] = aliases
                binding["host"] = endpoint["host"]
            old_roles = set(_binding_roles(binding))
            new_roles = set(endpoint["roles"])
            if ("controller" in old_roles) != ("controller" in new_roles):
                return None, (
                    f"discovered roles conflict with existing controller binding {ref}"
                )
            binding["roles"] = sorted(old_roles | new_roles)
            history = binding.get("discovery_provenance", [])
            if not isinstance(history, list):
                return None, f"host reference {ref} has malformed discovery provenance"
            binding["discovery_provenance"] = [*history, source_record]
            continue

        max_ref += 1
        ref = f"H{max_ref}"
        result[ref] = {
            "ref": ref,
            "host": endpoint["host"],
            "source": "crucible_run_config",
            "roles": sorted(endpoint["roles"]),
            "provenance": source_record,
        }
    return result, None


def register_allocated_host_bindings(
    existing: object,
    endpoints: list[dict[str, Any]],
    *,
    provenance: dict[str, Any],
) -> tuple[dict[str, dict[str, Any]] | None, str | None]:
    """Merge provider-assigned host identities without changing stable handles."""
    if not isinstance(existing, dict):
        return None, "ticket host_bindings are malformed"
    source_id = provenance.get("source_id")
    digest = provenance.get("digest")
    if (
        not isinstance(source_id, str)
        or not source_id
        or not isinstance(digest, str)
        or not digest
    ):
        return None, "allocation provenance requires source_id and digest"

    result: dict[str, dict[str, Any]] = {}
    by_host: dict[str, set[str]] = {}
    seen_refs: set[str] = set()
    max_ref = 0
    source_seen: list[dict[str, Any]] = []
    for raw_ref, raw_binding in existing.items():
        if not is_host_ref(raw_ref) or not isinstance(raw_binding, dict):
            return None, f"ticket host_bindings contains an invalid entry {raw_ref!r}"
        ref = str(raw_ref).upper()
        if ref in seen_refs:
            return None, f"ticket host_bindings has ambiguous reference {ref}"
        seen_refs.add(ref)
        host = raw_binding.get("host")
        if not isinstance(host, str) or not host.strip():
            return None, f"ticket host_bindings entry {ref} has no host identity"
        identities = [raw_binding.get("host"), raw_binding.get("ssh_host")]
        aliases = raw_binding.get("identity_aliases", [])
        if isinstance(aliases, list):
            identities.extend(aliases)
        for identity in identities:
            if isinstance(identity, str) and identity.strip():
                by_host.setdefault(_host_key(identity), set()).add(ref)
        try:
            max_ref = max(max_ref, int(ref[1:]))
        except ValueError:
            return None, f"ticket host_bindings contains invalid reference {raw_ref!r}"
        binding = dict(raw_binding)
        allocation_provenance = binding.get("allocation_provenance", [])
        if not isinstance(allocation_provenance, list):
            return None, f"host reference {ref} has malformed allocation provenance"
        for recorded in allocation_provenance:
            if isinstance(recorded, dict) and recorded.get("source_id") == source_id:
                source_seen.append(recorded)
        result[ref] = binding

    normalized_endpoints: list[dict[str, Any]] = []
    endpoint_by_host: dict[str, dict[str, Any]] = {}
    for endpoint in endpoints:
        if not isinstance(endpoint, dict):
            return None, "allocation endpoint record is malformed"
        host = endpoint.get("host")
        ssh_host = endpoint.get("ssh_host")
        roles = endpoint.get("roles", [])
        if not isinstance(host, str) or not host.strip():
            return None, "allocated endpoint is missing its exact host identity"
        if ssh_host is not None and (
            not isinstance(ssh_host, str) or not ssh_host.strip()
        ):
            return None, "allocated endpoint has an invalid SSH identity"
        if not isinstance(roles, list) or any(
            not isinstance(role, str) or not role.strip() for role in roles
        ):
            return None, f"allocated endpoint {host!r} has malformed roles"
        canonical = _canonical_host(host)
        canonical_ssh = _canonical_host(ssh_host) if ssh_host else None
        key = _host_key(canonical)
        current = endpoint_by_host.get(key)
        normalized = {
            "host": canonical,
            "roles": sorted({role.strip().casefold() for role in roles}),
        }
        if canonical_ssh and _host_key(canonical_ssh) != key:
            normalized["ssh_host"] = canonical_ssh
        if current is None:
            endpoint_by_host[key] = normalized
            normalized_endpoints.append(normalized)
            continue
        if (
            current.get("ssh_host")
            and normalized.get("ssh_host")
            and _host_key(current["ssh_host"]) != _host_key(normalized["ssh_host"])
        ):
            return (
                None,
                f"allocated endpoint {canonical!r} has conflicting SSH identities",
            )
        current["roles"] = sorted(set(current["roles"]) | set(normalized["roles"]))
        if normalized.get("ssh_host"):
            current["ssh_host"] = normalized["ssh_host"]

    if source_seen:
        if any(record.get("digest") != digest for record in source_seen):
            return None, (
                f"conflicting allocation provenance for {source_id!r}; "
                "the same reservation now identifies different hosts"
            )
        recorded_manifest = {
            (
                _host_key(str(record.get("host") or "")),
                _host_key(str(record.get("ssh_host") or "")),
                tuple(sorted(record.get("roles", [])))
                if isinstance(record.get("roles"), list)
                else (),
            )
            for record in source_seen
        }
        current_manifest = {
            (
                _host_key(endpoint["host"]),
                _host_key(str(endpoint.get("ssh_host") or "")),
                tuple(endpoint["roles"]),
            )
            for endpoint in normalized_endpoints
        }
        if recorded_manifest != current_manifest:
            return None, f"incomplete retry for allocation source {source_id!r}"
        for endpoint in normalized_endpoints:
            refs = set()
            for identity in (endpoint["host"], endpoint.get("ssh_host")):
                if identity:
                    refs.update(by_host.get(_host_key(identity), set()))
            if len(refs) != 1:
                return None, (
                    f"allocation source {source_id!r} no longer maps every "
                    "endpoint to exactly one handle"
                )
            binding = result[next(iter(refs))]
            primary_keys = {
                _host_key(str(binding.get(field) or ""))
                for field in ("host", "ssh_host")
            }
            if _host_key(endpoint["host"]) not in primary_keys or (
                endpoint.get("ssh_host")
                and _host_key(endpoint["ssh_host"]) not in primary_keys
            ):
                return None, (
                    f"allocation source {source_id!r} no longer matches the "
                    "canonical endpoint identities"
                )
            if not set(endpoint["roles"]).issubset(set(_binding_roles(binding))):
                return None, (
                    f"allocation source {source_id!r} no longer matches the "
                    "registered endpoint roles"
                )
        return result, None

    for endpoint in normalized_endpoints:
        matched_refs: set[str] = set()
        for identity in (endpoint["host"], endpoint.get("ssh_host")):
            if identity:
                matched_refs.update(by_host.get(_host_key(identity), set()))
        if len(matched_refs) > 1:
            return None, "allocated endpoint identities map to multiple host references"
        ref = next(iter(matched_refs)) if matched_refs else None
        if ref is None:
            max_ref += 1
            ref = f"H{max_ref}"
            binding = dict(endpoint)
            binding["provenance"] = dict(provenance)
            binding["allocation_provenance"] = []
            result[ref] = binding
            by_host.setdefault(_host_key(endpoint["host"]), set()).add(ref)
            if endpoint.get("ssh_host"):
                by_host.setdefault(_host_key(endpoint["ssh_host"]), set()).add(ref)
        else:
            binding = result[ref]
            existing_ssh = binding.get("ssh_host")
            new_ssh = endpoint.get("ssh_host")
            if (
                isinstance(existing_ssh, str)
                and isinstance(new_ssh, str)
                and _host_key(existing_ssh) != _host_key(new_ssh)
            ):
                return None, (
                    f"host reference {ref} already has a different SSH identity"
                )
            if new_ssh:
                binding["ssh_host"] = new_ssh
            if _host_key(str(binding.get("host") or "")) != _host_key(endpoint["host"]):
                previous_host = binding.get("host")
                aliases = binding.get("identity_aliases", [])
                if not isinstance(aliases, list):
                    return None, f"host reference {ref} has malformed identity aliases"
                if (
                    isinstance(previous_host, str)
                    and previous_host.strip()
                    and all(
                        _host_key(item) != _host_key(previous_host)
                        for item in aliases
                        if isinstance(item, str)
                    )
                ):
                    aliases = [*aliases, previous_host]
                binding["host"] = endpoint["host"]
                binding["identity_aliases"] = aliases
            known_identities = {
                _host_key(value)
                for value in (binding.get("host"), binding.get("ssh_host"))
                if isinstance(value, str) and value.strip()
            }
            alias_values = binding.get("identity_aliases", [])
            if not isinstance(alias_values, list):
                return None, f"host reference {ref} has malformed identity aliases"
            alias_values = [
                value
                for value in alias_values
                if isinstance(value, str) and value.strip()
            ]
            for identity in (endpoint["host"], endpoint.get("ssh_host")):
                if (
                    identity
                    and _host_key(identity) not in known_identities
                    and _host_key(identity)
                    not in {_host_key(value) for value in alias_values}
                ):
                    alias_values.append(identity)
                    by_host.setdefault(_host_key(identity), set()).add(ref)
            if alias_values:
                binding["identity_aliases"] = alias_values
            binding["roles"] = sorted(
                set(_binding_roles(binding)) | set(endpoint["roles"])
            )
            allocation_provenance = binding.get("allocation_provenance", [])
            if not isinstance(allocation_provenance, list):
                return None, f"host reference {ref} has malformed allocation provenance"
            binding["allocation_provenance"] = list(allocation_provenance)
        result[ref].setdefault("allocation_provenance", []).append(
            {
                "source_id": source_id,
                "digest": digest,
                "host": endpoint["host"],
                "ssh_host": endpoint.get("ssh_host"),
                "roles": list(endpoint["roles"]),
            }
        )
    if not normalized_endpoints:
        return None, "provider allocation returned no authoritative endpoint identities"
    return result, None


def is_ip_literal(value: str) -> bool:
    """True when the value parses as an IPv4 or IPv6 address."""
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


def is_human_authored_comment(comment: object) -> bool:
    """Return whether a ticket comment is authoritative human input.

    Host identities may only be sourced from the description, summary, and
    human-authored comments. Agent diagnostics and retry notes routinely echo
    the bad string a previous run rejected, so treating their author as user
    evidence lets triage re-accept its own rejection output on rerun.

    Classification is delegated to the shared machine-author definition used
    by AgentBase. Add a first-class principal kind to ``AddCommentRequest``
    (human, agent, system) to replace name inference in both places at once.
    """
    if not isinstance(comment, dict):
        return False
    author = comment.get("author")
    if not isinstance(author, str):
        return False
    return not is_machine_comment_author(author)


def extract_host_identities(text: str) -> set[str]:
    """Extract FQDNs, IP literals, and explicitly declared SSH aliases from prose.

    The result is a case-preserved set; callers compare case-insensitively
    through ``resolve_submitted_host``. IP literals are included verbatim —
    they are unambiguous and immune to the label-dropping failure mode.
    """
    return set(extract_ordered_host_identities(text))


def extract_ordered_host_identities(text: str) -> list[str]:
    """Extract host-shaped tokens in the order they occur in *text*.

    Single-label aliases must be backtick-quoted after a host or role label
    on the same line. Use ``:``, ``=``, or a keyword (ssh, alias, ssh alias,
    hostname) to declare an alias such as "server ssh `worker`". With only
    whitespace after the role, the alias must contain a digit or hyphen,
    as in "client `web1`" or "controller `ci-control`".

    Reference assignment uses occurrence order so the prompt's H1..Hn table is
    stable across runs. The legacy set-returning API derives from this helper to
    keep the two extractors from drifting.
    """
    if not isinstance(text, str) or not text:
        return []

    matches: list[tuple[int, int, str]] = []
    for pattern in (_HOST_TOKEN, _IPV4_TOKEN, _IPV6_TOKEN):
        for match in pattern.finditer(text):
            token = match.group(0).rstrip(".")
            if token and (
                is_ip_literal(token)
                or (not is_ip_literal(token) and any(c.isalpha() for c in token))
            ):
                matches.append((match.start(), match.end(), token))

    for match in _DECLARED_SSH_ALIAS.finditer(text):
        alias = match.group("alias")
        if not is_host_ref(alias) and any(c.isalpha() for c in alias):
            matches.append((match.start("alias"), match.end("alias"), alias))

    found: list[str] = []
    seen: set[str] = set()
    for _start, _end, token in sorted(
        matches, key=lambda item: (item[0], -(item[1] - item[0]))
    ):
        key = _host_key(token)
        if key not in seen:
            seen.add(key)
            found.append(token)
    return found


def collect_host_candidates(ticket: object) -> list[dict[str, str]]:
    """Return deterministic host candidates from human-authored ticket text.

    Each candidate carries the exact source string plus the ``H<n>`` reference
    exposed to triage and a lightweight provenance record. The same host seen
    more than once keeps its first occurrence, so provenance names the source
    that introduced the identity rather than every later echo.
    """
    if not isinstance(ticket, dict):
        return []

    # Explicit allowlist: only human-authored ticket text can introduce an
    # identity. Never scan custom_fields as a class; fields such as
    # previous_messages and retry diagnostics contain machine-written echoes
    # of rejected hosts and must not become candidates on a rerun.
    sources: list[tuple[str, str, str]] = []
    description = ticket.get("description")
    if isinstance(description, str) and description:
        sources.append((description, "description", ""))
    summary = ticket.get("summary")
    if isinstance(summary, str) and summary:
        sources.append((summary, "summary", ""))
    for comment in ticket.get("comments") or []:
        if not is_human_authored_comment(comment):
            continue
        body = comment.get("body")
        if isinstance(body, str) and body.strip():
            sources.append((body, "comment", str(comment.get("author") or "")))

    candidates: list[dict[str, str]] = []
    seen: set[str] = set()
    for text, source, author in sources:
        for host in extract_ordered_host_identities(text):
            key = _host_key(host)
            if key in seen:
                continue
            seen.add(key)
            candidate = {
                "ref": f"H{len(candidates) + 1}",
                "host": host,
                "source": source,
            }
            if author:
                candidate["author"] = author
            candidates.append(candidate)

    custom_fields = ticket.get("custom_fields")
    existing_bindings = (
        custom_fields.get("host_bindings") if isinstance(custom_fields, dict) else None
    )
    if isinstance(existing_bindings, dict) and existing_bindings:
        existing_refs: dict[str, list[str]] = {}
        next_index = 1
        for ref, binding in existing_bindings.items():
            if not is_host_ref(ref) or not isinstance(binding, dict):
                continue
            normalized_ref = str(ref).upper()
            next_index = max(next_index, int(normalized_ref[1:]) + 1)
            identities = [binding.get("host"), binding.get("ssh_host")]
            aliases = binding.get("identity_aliases", [])
            if isinstance(aliases, list):
                identities.extend(aliases)
            for host in identities:
                if isinstance(host, str) and host.strip():
                    existing_refs.setdefault(_host_key(host), []).append(normalized_ref)
        for candidate in candidates:
            matches = existing_refs.get(_host_key(candidate["host"]), [])
            if matches:
                candidate["ref"] = sorted(matches, key=lambda ref: int(ref[1:]))[0]
            else:
                candidate["ref"] = f"H{next_index}"
                next_index += 1
    return candidates


def candidate_source_label(candidate: dict[str, Any]) -> str:
    """Render a candidate's provenance for the model-facing table."""
    source = str(candidate.get("source") or "unknown")
    author = str(candidate.get("author") or "")
    if source == "comment" and author:
        return f"comment by {author}"
    return source


def format_host_candidate_table(candidates: list[dict[str, Any]]) -> str:
    """Render the enumerated exact-string candidate table for triage."""
    if not candidates:
        return (
            "No host candidates were extracted from human-authored ticket text. "
            "Only in this case may you provide a free-text `host` value."
        )
    lines = [
        "| Ref | Source | Exact host identity |",
        "| --- | --- | --- |",
    ]
    for candidate in candidates:
        lines.append(
            f"| {candidate.get('ref', '')} | "
            f"{candidate_source_label(candidate)} | "
            f"{candidate.get('host', '')} |"
        )
    return "\n".join(lines)


def render_host_refs(text: str, candidates: list[dict[str, Any]]) -> str:
    """Render H<n> handles in prose to their canonical host strings."""
    if not isinstance(text, str) or not text or not candidates:
        return text
    lookup = {
        str(candidate.get("ref") or "").casefold(): str(candidate.get("host") or "")
        for candidate in candidates
    }

    def _replace(match: re.Match[str]) -> str:
        return lookup.get(match.group(1).casefold(), match.group(0))

    return _HOST_REF_TOKEN.sub(_replace, text)


def resolve_host_ref(
    ref: object, candidates: list[dict[str, Any]]
) -> tuple[str | None, str]:
    """Resolve a model-supplied ``host_ref`` to its exact candidate string."""
    if not isinstance(ref, str) or not _HOST_REF.fullmatch(ref.strip()):
        return None, f"host_ref must look like H1 (received {ref!r})"
    normalized = ref.strip().casefold()
    matches = [
        candidate
        for candidate in candidates
        if str(candidate.get("ref") or "").casefold() == normalized
    ]
    if len(matches) == 1:
        host = matches[0].get("host")
        if isinstance(host, str) and host:
            return host, "host_ref"
        return None, f"host_ref {ref!r} has no candidate identity"
    valid = ", ".join(str(candidate.get("ref") or "") for candidate in candidates)
    if not valid:
        valid = "none"
    if len(matches) > 1:
        return None, f"ambiguous host_ref {ref!r}; valid references: {valid}"
    return None, f"unknown host_ref {ref!r}; valid references: {valid}"


def _candidate_for_exact_host(
    submitted: str, candidates: list[dict[str, Any]]
) -> dict[str, Any] | None:
    key = _host_key(submitted)
    matches = [
        candidate
        for candidate in candidates
        if isinstance(candidate.get("host"), str)
        and _host_key(str(candidate["host"])) == key
    ]
    return matches[0] if len(matches) == 1 else None


def _candidate_for_canonical_host(
    canonical: str, candidates: list[dict[str, Any]]
) -> dict[str, Any] | None:
    key = _host_key(canonical)
    for candidate in candidates:
        host = candidate.get("host")
        if isinstance(host, str) and _host_key(host) == key:
            return candidate
    return None


def _candidate_expectation(candidates: list[dict[str, Any]]) -> str:
    if not candidates:
        return "no extracted candidates; omit host_ref or use an exact free-text host"
    return ", ".join(
        f"{candidate.get('ref')}={candidate.get('host')!r}" for candidate in candidates
    )


def _closest_candidate(submitted: str, candidates: list[dict[str, Any]]) -> str:
    hosts = [str(candidate.get("host") or "") for candidate in candidates]
    matches = difflib.get_close_matches(submitted, hosts, n=1, cutoff=0.5)
    return matches[0] if matches else ""


def _binding_issue(
    *,
    location: str,
    received: object,
    candidates: list[dict[str, Any]],
    reason: str,
    submitted: str = "",
) -> dict[str, str]:
    return {
        "location": location,
        "received": str(received),
        "expected": _candidate_expectation(candidates),
        "closest": _closest_candidate(submitted, candidates),
        "reason": reason,
    }


def resolve_host_binding(
    entry: dict[str, Any],
    candidates: list[dict[str, Any]],
    *,
    location: str,
    allow_recovery: bool = False,
) -> tuple[dict[str, str] | None, dict[str, str] | None]:
    """Resolve one ``required_hosts`` entry to a code-owned identity binding.

    Returns ``(binding, issue)``. Managed entries (neither ``host_ref`` nor
    ``host``) produce ``(None, None)``. A reference must resolve uniquely. Free
    text is accepted only as an exact candidate match (case/trailing-dot
    normalized) unless no candidates were extracted at all. ``allow_recovery``
    keeps the legacy one-omitted-label compatibility path available to callers
    that still need it, but the triage binding path leaves it disabled.
    """
    if not isinstance(entry, dict):
        return None, _binding_issue(
            location=location,
            received=entry,
            candidates=candidates,
            reason="host requirement entry is not an object",
        )

    has_ref = "host_ref" in entry and entry.get("host_ref") is not None
    ref = entry.get("host_ref")
    if has_ref:
        canonical, reason = resolve_host_ref(ref, candidates)
        if canonical is None:
            return None, _binding_issue(
                location=location,
                received=f"host_ref={ref!r}",
                candidates=candidates,
                reason=reason,
            )
        submitted = entry.get("host")
        if submitted is not None and (
            not isinstance(submitted, str)
            or _host_key(submitted) != _host_key(canonical)
        ):
            return None, _binding_issue(
                location=location,
                received=f"host={submitted!r} for host_ref={ref!r}",
                candidates=candidates,
                reason=f"free-text host conflicts with {ref!r} ({canonical!r})",
                submitted=str(submitted),
            )
        candidate = _candidate_for_canonical_host(canonical, candidates)
        if candidate is None:
            return None, _binding_issue(
                location=location,
                received=f"host_ref={ref!r}",
                candidates=candidates,
                reason=f"host_ref {ref!r} did not map back to its candidate",
            )
        return _binding_from_candidate(candidate, "host_ref"), None

    submitted_value = entry.get("host")
    if submitted_value is None:
        return None, None
    if not isinstance(submitted_value, str) or not submitted_value.strip():
        return None, _binding_issue(
            location=location,
            received=f"host={submitted_value!r}",
            candidates=candidates,
            reason="free-text host is empty or not a string",
        )

    submitted = _canonical_host(submitted_value)
    if not candidates:
        return {
            "host": submitted,
            "source": "free_text",
            "resolution": "no_candidates",
        }, None

    candidate = _candidate_for_exact_host(submitted, candidates)
    if candidate is not None:
        return _binding_from_candidate(candidate, "exact_free_text"), None

    if allow_recovery:
        recovered, _reason = resolve_submitted_host(
            submitted, [str(item.get("host") or "") for item in candidates]
        )
        if recovered is not None:
            candidate = _candidate_for_canonical_host(recovered, candidates)
            if candidate is not None:
                return _binding_from_candidate(candidate, "recovered_free_text"), None

    return None, _binding_issue(
        location=location,
        received=f"host={submitted_value!r}",
        candidates=candidates,
        reason="free-text host does not exactly match an extracted candidate",
        submitted=submitted,
    )


def _binding_from_candidate(
    candidate: dict[str, Any], resolution: str
) -> dict[str, str]:
    binding = {
        "ref": str(candidate.get("ref") or ""),
        "host": str(candidate.get("host") or ""),
        "source": str(candidate.get("source") or ""),
        "resolution": resolution,
    }
    for key in ("author", "field"):
        value = candidate.get(key)
        if value:
            binding[key] = str(value)
    return binding


def format_host_binding_issues(issues: list[dict[str, str]]) -> str:
    """Render a per-host expected/received/closest diff for retry or HITL."""
    lines = [
        "REJECTED: host identities must be selected from the Host Candidates "
        "table by `host_ref`, or match a candidate exactly. Do not retype or "
        "correct a hostname from memory."
    ]
    for issue in issues:
        detail = (
            f"  - {issue.get('location', 'required_hosts')}: "
            f"received={issue.get('received', '')!r}; "
            f"expected={issue.get('expected', '')}; "
            f"closest={issue.get('closest', '')!r}; "
            f"{issue.get('reason', '')}"
        )
        lines.append(detail)
    lines.append(
        "Choose the matching host_ref from the table and call "
        "submit_triage_result again."
    )
    return "\n".join(lines)


def replace_host_identities_with_candidates(
    text: str,
    candidates: list[dict[str, Any]],
    *,
    allow_recovery: bool = True,
) -> str:
    """Correct host tokens in prose to candidate spellings.

    Structured ``required_hosts`` entries are strict; prose fields such as
    ``scoped_context`` are rendered for downstream humans/agents and retain the
    existing in-sentence correction behavior (#1436).
    """
    if not isinstance(text, str) or not text or not candidates:
        return text
    corrections: dict[str, str] = {}
    hosts = [str(candidate.get("host") or "") for candidate in candidates]
    for token in extract_ordered_host_identities(text):
        if allow_recovery:
            canonical, _reason = resolve_submitted_host(token, hosts)
        else:
            candidate = _candidate_for_exact_host(token, candidates)
            canonical = str(candidate.get("host") or "") if candidate else None
        if canonical is not None and _host_key(canonical) != _host_key(token):
            corrections[token] = canonical
    return replace_host_identities(text, corrections)


def _labels(host: str) -> list[str]:
    return host.split(".")


def _canonical_host(value: str) -> str:
    """Trim whitespace and the optional DNS root label from a host string."""
    return str(value).strip().rstrip(".")


def _host_key(value: str) -> str:
    """Return a comparison key for a DNS identity or IP literal."""
    return _canonical_host(value).casefold()


def _single_interior_label_deletion(submitted: str, candidate: str) -> bool:
    """True when ``submitted`` equals ``candidate`` minus exactly one
    interior label (first and last labels identical)."""
    sub = _labels(submitted)
    cand = _labels(candidate)
    if len(cand) != len(sub) + 1:
        return False
    if not sub or sub[0] != cand[0] or sub[-1] != cand[-1]:
        return False
    # cand must equal sub with one extra label somewhere strictly inside.
    for skip in range(1, len(cand) - 1):
        if cand[:skip] + cand[skip + 1 :] == sub:
            return True
    return False


def resolve_submitted_host(
    submitted: str, candidates: set[str] | list[str] | tuple[str, ...]
) -> tuple[str | None, str]:
    """Resolve a submitted host identity against authoritative candidates.

    Returns ``(canonical, reason)``. ``canonical`` is the authoritative
    string when the submission matches exactly (case-insensitive) or is
    unambiguously recoverable by restoring exactly one omitted interior
    DNS label; otherwise ``None`` and ``reason`` explains the outcome for
    an operator-facing message.
    """
    submitted = _canonical_host(submitted)
    if not submitted:
        return None, "empty host identity"
    if is_ip_literal(submitted):
        # IP literals are exact-match only; there is no label structure to
        # recover, and never a reason to rewrite one.
        for candidate in candidates:
            canonical = _canonical_host(str(candidate))
            if canonical == submitted:
                return canonical, "exact"
        return None, "IP address not found verbatim"

    lowered = submitted.casefold()
    normalized_candidates: dict[str, str] = {}
    for candidate in candidates:
        canonical = _canonical_host(str(candidate))
        normalized_candidates.setdefault(canonical.casefold(), canonical)
    matches = [value for key, value in normalized_candidates.items() if key == lowered]
    if len(matches) == 1:
        return matches[0], "exact"

    deletions = [
        value
        for key, value in normalized_candidates.items()
        if _single_interior_label_deletion(lowered, key)
    ]
    if len(deletions) == 1:
        return deletions[0], "restored one omitted DNS label"
    if len(deletions) > 1:
        return None, "multiple candidates differ by one omitted label"
    return None, "no exact or single-label-deletion match"


def replace_host_identities(text: str, replacements: dict[str, str]) -> str:
    """Replace FQDN tokens inside prose using case-insensitive lookups."""
    if not isinstance(text, str) or not text or not replacements:
        return text
    lookup = {_host_key(source): target for source, target in replacements.items()}

    def _replace(match: re.Match[str]) -> str:
        return lookup.get(_host_key(match.group(0)), match.group(0))

    return _HOST_TOKEN.sub(_replace, text)
