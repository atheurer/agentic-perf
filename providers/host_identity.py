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

- Extraction recognizes FQDN-shaped tokens and IP literals. It never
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
import ipaddress
import re
from typing import Any

# FQDN-shaped tokens: DNS labels separated by dots, at least two labels,
# each label 1-63 chars of letters/digits/hyphen not starting or ending
# with a hyphen. Must not be preceded/followed by more name characters.
_HOST_TOKEN = re.compile(
    r"(?<![A-Za-z0-9.-])"
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?![A-Za-z0-9-])"
)

# IPv4 and IPv6 literals, surrounded by non-address characters.
_IPV4_TOKEN = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")
_IPV6_TOKEN = re.compile(
    r"(?<![A-Fa-f0-9:])[A-Fa-f0-9:]*:[A-Fa-f0-9:]+(?![A-Fa-f0-9:])"
)

_HOST_REF = re.compile(r"^[Hh][1-9][0-9]*$")
_HOST_REF_TOKEN = re.compile(r"\b([Hh][1-9][0-9]*)\b")

# Pipeline-written custom fields are not human evidence. Include the remaining
# custom fields for compatibility with tickets that carry user-supplied host
# details outside the description/comments.
AGENT_WRITTEN_HOST_CUSTOM_FIELDS = frozenset(
    {
        "required_hosts",
        "parsed_specs",
        "scoped_context",
        "directives",
        "host_bindings",
    }
)


def is_ip_literal(value: str) -> bool:
    """True when the value parses as an IPv4 or IPv6 address."""
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


_SYSTEM_OR_AGENT_COMMENT_AUTHORS = frozenset(
    {"system", "orchestrator", "chat-agent", "benchmark"}
)


def is_human_authored_comment(comment: object) -> bool:
    """Return whether a ticket comment is authoritative human input.

    Host identities may only be sourced from the description, summary, and
    human-authored comments. Agent diagnostics and retry notes routinely echo
    the bad string a previous run rejected, so treating their author as user
    evidence lets triage re-accept its own rejection output on rerun.

    This is name-based for now because ``Comment`` has no author-kind field.
    Add a first-class principal kind to ``AddCommentRequest`` (human, agent,
    system) and use that here instead of inferring it from author names.
    """
    if not isinstance(comment, dict):
        return False
    author = comment.get("author")
    if not isinstance(author, str):
        return False
    normalized = author.strip().casefold()
    if not normalized or normalized in _SYSTEM_OR_AGENT_COMMENT_AUTHORS:
        return False
    if normalized.endswith("-agent"):
        return False
    if normalized.endswith("/execute_benchmark"):
        return False
    return True


def extract_host_identities(text: str) -> set[str]:
    """Extract host-shaped tokens (FQDNs and IPs) from prose.

    The result is a case-preserved set; callers compare case-insensitively
    through ``resolve_submitted_host``. IP literals are included verbatim —
    they are unambiguous and immune to the label-dropping failure mode.
    """
    return set(extract_ordered_host_identities(text))


def extract_ordered_host_identities(text: str) -> list[str]:
    """Extract host-shaped tokens in the order they occur in *text*.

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


def _flatten_text(value: Any) -> str:
    """Flatten a ticket field into text for host-candidate extraction."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return " ".join(_flatten_text(item) for item in value.values())
    if isinstance(value, list):
        return " ".join(_flatten_text(item) for item in value)
    return ""


def collect_host_candidates(ticket: object) -> list[dict[str, str]]:
    """Return deterministic host candidates from human-authored ticket text.

    Each candidate carries the exact source string plus the ``H<n>`` reference
    exposed to triage and a lightweight provenance record. The same host seen
    more than once keeps its first occurrence, so provenance names the source
    that introduced the identity rather than every later echo.
    """
    if not isinstance(ticket, dict):
        return []

    sources: list[tuple[str, str, str, str]] = []
    description = ticket.get("description")
    if isinstance(description, str) and description:
        sources.append((description, "description", "", ""))
    summary = ticket.get("summary")
    if isinstance(summary, str) and summary:
        sources.append((summary, "summary", "", ""))
    for comment in ticket.get("comments") or []:
        if not is_human_authored_comment(comment):
            continue
        body = comment.get("body")
        if isinstance(body, str) and body.strip():
            sources.append((body, "comment", str(comment.get("author") or ""), ""))
    custom_fields = ticket.get("custom_fields")
    if isinstance(custom_fields, dict):
        for key, value in custom_fields.items():
            if key in AGENT_WRITTEN_HOST_CUSTOM_FIELDS:
                continue
            text = _flatten_text(value)
            if text.strip():
                sources.append((text, "custom_field", "", str(key)))

    candidates: list[dict[str, str]] = []
    seen: set[str] = set()
    for text, source, author, field in sources:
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
            if field:
                candidate["field"] = field
            candidates.append(candidate)
    return candidates


def candidate_source_label(candidate: dict[str, Any]) -> str:
    """Render a candidate's provenance for the model-facing table."""
    source = str(candidate.get("source") or "unknown")
    author = str(candidate.get("author") or "")
    field = str(candidate.get("field") or "")
    if source == "comment" and author:
        return f"comment by {author}"
    if source == "custom_field" and field:
        return f"custom field {field}"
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
