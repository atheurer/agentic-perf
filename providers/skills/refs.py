"""Skill reference helpers shared by gateway and workspace readers."""

import re
from typing import Any

SUBJECT_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*/[a-z0-9]+(?:-[a-z0-9]+)*$")


def gateway_read_action(subject: str, ref: str) -> dict[str, Any]:
    return {
        "tool": "get_skill_context",
        "arguments": {"subject": subject, "operation": "read", "ref": ref},
    }


def workspace_gateway_redirect(ref: str) -> dict[str, Any] | None:
    """Guide a misplaced gateway read without looking outside the workspace."""
    if not ref.startswith("skill://"):
        return None
    kind, _, location = ref.removeprefix("skill://").partition("/")
    if kind not in {
        "project",
        "software",
        "local",
        "upstream",
        "organization",
        "configuration",
    }:
        return None
    result: dict[str, Any] = {
        "status": "error",
        "error": "gateway_read_required",
        "ref": ref,
        "message": "Use the document's read_action from get_skill_context bootstrap for the originating subject.",
    }
    if kind == "software" and not location.startswith("controller/"):
        return None
    # Project refs omit the subject. Legacy software refs used the same
    # controller prefix for every harness.
    if kind in {"project", "software"}:
        result["message"] = (
            "Re-run get_skill_context(operation='bootstrap') with the ticket's subject "
            "and use the returned read_action for this ref."
        )
        return result
    if kind in {"configuration", "organization"}:
        _, _, location = location.partition("/")
    parts = location.split("/", 2)
    if len(parts) == 3 and parts[2]:
        subject = "/".join(parts[:2])
        if SUBJECT_PATTERN.fullmatch(subject):
            result["read_action"] = gateway_read_action(subject, ref)
    return result
