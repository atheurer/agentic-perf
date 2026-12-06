from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agents.skill_gateway import skill_context_gateway
from providers.skills.gateway import OrganizationSkillResolver
from providers.skills.local_context import LocalContextSource
from providers.skills.source_epoch import SourceEpoch


def test_local_context_identity_tracks_locations_not_file_contents(
    tmp_path: Path,
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    manifest = root / "manifest.json"
    manifest.write_text('{"entries": []}')
    source = LocalContextSource(manifest, root=root)

    identity = source.binding_identity
    assert len(identity) == 64
    assert str(root) not in identity
    assert (
        LocalContextSource(root / "." / "manifest.json", root=root).binding_identity
        == identity
    )

    manifest.write_text('{"entries": [], "version": 2}')
    assert source.binding_identity == identity
    assert (
        LocalContextSource(root / "other.json", root=root).binding_identity != identity
    )
    assert LocalContextSource(manifest, root=tmp_path).binding_identity != identity


@pytest.mark.parametrize(
    ("phase", "subject", "harness"),
    [
        ("triage", "harness/crucible", "crucible"),
        ("benchmark", "harness/crucible", "crucible"),
        ("benchmark", "platform/kernel", "general"),
    ],
)
@pytest.mark.asyncio
async def test_gateway_pins_real_project_context_for_ticket(
    tmp_path: Path,
    phase: str,
    subject: str,
    harness: str,
) -> None:
    project = tmp_path / "project"
    (project / "docs").mkdir(parents=True)
    guide = project / "docs" / "guide.md"
    guide.write_text("Original Crucible guidance.\n")
    manifest = project / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "id": "guide",
                        "path": "docs/guide.md",
                        "harness": harness,
                        "phase": phase,
                        "agent": f"{phase}-agent",
                        "entrypoint": True,
                    }
                ]
            }
        )
    )
    ticket_id = "PERF-PROJECT-CONTEXT"
    events = []
    provider = SimpleNamespace(
        get_all_private_config=AsyncMock(return_value={}),
        organization_resolver=OrganizationSkillResolver.from_instance_config({}),
        source_epoch=SourceEpoch(
            tmp_path / "epochs", ticket_id=ticket_id, audit_emit=events.append
        ),
        project_context_source=LocalContextSource(manifest, root=project),
    )

    async def invoke(**kwargs: Any) -> dict:
        return json.loads(
            await skill_context_gateway(
                provider,
                ticket_id=kwargs.pop("ticket_id", ticket_id),
                agent_name=f"{phase}-agent",
                phase=kwargs.pop("phase", phase),
                **kwargs,
            )
        )

    first = await invoke(subject=subject)
    project_doc = next(
        item for item in first["documents"] if item["scope"] == "project"
    )
    assert first["found"] is True
    assert project_doc["source_path"] == "docs/guide.md"
    assert project_doc["ref"] in first["entrypoints"]
    action = project_doc["read_action"]
    assert action["tool"] == "get_skill_context"
    assert action["arguments"] == {
        "subject": subject,
        "operation": "read",
        "ref": project_doc["ref"],
    }
    assert "workspace_read_action" not in project_doc
    args = action["arguments"]
    original = (await invoke(**args, max_bytes=16))["document"]
    assert original["source"] == "agentic-perf"
    assert original["revision"] == project_doc["revision"]
    continued = (
        await invoke(**args, offset_bytes=original["next_offset_bytes"], max_bytes=16)
    )["document"]
    assert original["content"] + continued["content"] == guide.read_text()
    assert continued["next_offset_bytes"] is None
    denied = await invoke(**args, phase="review")
    assert denied["reason"] == "invalid_ref"
    rebound_ticket = await invoke(**args, ticket_id="PERF-OTHER")
    assert rebound_ticket["reason"] == "source_binding_changed"
    search = await invoke(subject=subject, operation="search", query="Original")
    project_results = next(
        item for item in search["sources"] if item["scope"] == "project"
    )
    assert project_results["found"] is True
    assert project_results["results"][0]["ref"] == project_doc["ref"]

    guide.write_text("Changed Crucible guidance.\n")
    manifest.write_text('{"entries": []}')
    repeated = await invoke(subject=subject)
    assert repeated["documents"] == first["documents"]
    pinned = await invoke(**args)
    assert pinned["document"]["content"] == "Original Crucible guidance.\n"

    # Changing the configured source must not replace a ticket's existing pin.
    other_root = tmp_path / "other"
    other_root.mkdir()
    provider.project_context_source = LocalContextSource(other_root / "missing.json")
    rebound = await invoke(subject=subject)
    assert rebound["documents"] == first["documents"]
    assert events
