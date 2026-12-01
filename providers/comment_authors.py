"""Canonical classification of machine-authored ticket comments."""

from __future__ import annotations

from typing import Any

_MACHINE_COMMENT_AUTHORS = frozenset(
    {
        "orchestrator",
        "system",
        "fleet-coordinator",
        "image-builder",
        "benchmark",
    }
)


def is_machine_comment_author(author: Any) -> bool:
    """True for pipeline-generated comments, never for a human's.

    Agents post with ``author=<agent_name>``; some deterministic pipeline
    components use names that do not end in ``-agent``. Multi-user deployments
    store human comments under real usernames, so this classifier must be the
    one shared definition used anywhere comment authority is decided.
    """
    if not isinstance(author, str) or not author:
        return True
    name = author.strip()
    if name in _MACHINE_COMMENT_AUTHORS:
        return True
    # tool_progress and system components post name-scoped comments such as
    # "resource-agent/setup_ssh" and "system/install_harness"; those are
    # pipeline noise even though they do not end in "-agent".
    return name.endswith("-agent") or "-agent/" in name or name.startswith("system/")
