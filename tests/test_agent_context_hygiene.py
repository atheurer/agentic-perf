"""Hygiene checks for agent guidance: AGENTS.md, skills, hooks, and their docs.

These keep the layering described in docs/agent-context.md from decaying: links
and routing stay valid, helpers document themselves, and no fact is copied
between files. Failure messages say how to fix the problem. Size budgets are
warnings, not failures: scripts/context-check.py owns them and tells the agent what
to move.
"""

from __future__ import annotations

import os
import re
import subprocess
import warnings
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

SKILLS = sorted(ROOT.glob(".agents/skills/*/SKILL.md"))
OWNED_DOCS = [
    "docs/agent-context.md",
    "docs/development.md",
    "docs/design-rules.md",
    "docs/security-model.md",
    "docs/pr-workflow.md",
]
OWNED = ["AGENTS.md", "CONTRIBUTING.md", *OWNED_DOCS] + [
    str(p.relative_to(ROOT)) for p in SKILLS
]
HELPERS = sorted(
    [
        *ROOT.glob(".agents/skills/*/scripts/*"),
        ROOT / "scripts" / "ai-attribution",
        ROOT / "scripts" / "scope-check.py",
        ROOT / "scripts" / "context-check.py",
        ROOT / "scripts" / "test-guard.py",
        ROOT / "scripts" / "guidance-check.py",
    ]
)

DUPLICATE_MIN_WORDS = 25


def _read(relative: str) -> str:
    return (ROOT / relative).read_text()


def _heading_lines(relative: str) -> list[str]:
    """Markdown headings, ignoring '#' comments inside fenced code blocks."""
    out, fenced = [], False
    for line in _read(relative).splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
        elif not fenced and line.startswith("#"):
            out.append(line)
    return out


def _anchors(relative: str) -> set[str]:
    return {
        re.sub(r"[^a-z0-9 -]", "", h.lstrip("# ").strip().lower()).replace(" ", "-")
        for h in _heading_lines(relative)
    }


def _headings(relative: str) -> set[str]:
    return {h.lstrip("# ").strip().lower() for h in _heading_lines(relative)}


def _routed_docs() -> list[str]:
    """Docs the owned files send readers to, other than the owned files."""
    linked = {
        path
        for name in OWNED
        for path in re.findall(r"docs/[a-z0-9-]+\.md", _read(name))
    }
    return sorted(linked - set(OWNED))


@pytest.mark.parametrize("name", OWNED)
def test_links_and_anchors_resolve(name: str) -> None:
    base = (ROOT / name).parent
    broken = []
    for target, fragment in re.findall(r"\]\(([^)#]*)(?:#([^)]*))?\)", _read(name)):
        if target.startswith(("http://", "https://", "mailto:")):
            continue
        dest = (base / target).resolve() if target else ROOT / name
        if not dest.exists():
            broken.append(target)
        elif fragment and dest.suffix == ".md":
            if fragment not in _anchors(str(dest.relative_to(ROOT))):
                broken.append(f"{target}#{fragment}")
    assert not broken, f"{name} has broken links: {broken}. Fix the target or anchor."


@pytest.mark.parametrize("name", OWNED)
def test_repo_paths_in_backticks_exist(name: str) -> None:
    missing = []
    # The first token of a backticked command or path, so `scripts/x --flag`
    # is checked too. Globs and placeholders are skipped.
    for token in re.findall(
        r"`((?:docs|scripts|\.agents|\.githooks|providers|agents|tests)/[^`\s]*)[^`]*`",
        _read(name),
    ):
        token = token.rstrip(".,:;)")
        if re.search(r"[*<>{}\[\]]", token):
            continue
        if not (ROOT / token).exists():
            missing.append(token)
    assert not missing, (
        f"{name} names paths that do not exist: {missing}. If this is a command, "
        "give its full path from the repository root."
    )


def test_routing_references_name_real_headings() -> None:
    problems = []
    for line in _read("AGENTS.md").splitlines():
        if not line.startswith("|"):
            continue
        current = None
        for doc, section in re.findall(r"`(docs/[^`]+\.md)`|§\s*([^,|`]+)", line):
            if doc:
                current = doc
            elif current and section.strip().lower() not in _headings(current):
                problems.append(f"{current} § {section.strip()}")
    assert not problems, (
        f"AGENTS.md routes to headings that do not exist: {problems}. "
        "Rename the reference or restore the heading."
    )


@pytest.mark.parametrize("doc", OWNED_DOCS)
def test_every_owned_doc_is_reachable_from_agents_md(doc: str) -> None:
    assert doc in _read("AGENTS.md"), (
        f"{doc} is not linked from AGENTS.md. Add a routing row so agents can find it."
    )


def test_guidance_size_budgets_warn_with_what_to_move() -> None:
    result = subprocess.run(
        [str(ROOT / "scripts" / "context-check.py"), "--all"],
        cwd=ROOT,
        env={"PATH": os.environ["PATH"], "HOME": str(ROOT)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    if result.stdout:
        try:
            warnings.warn(result.stdout, UserWarning, stacklevel=1)
        except UserWarning:
            pass  # -W error must not turn an advisory into a failure


@pytest.mark.parametrize("skill", SKILLS, ids=lambda p: p.parent.name)
def test_skills_are_well_formed(skill: Path) -> None:
    text = skill.read_text()
    front = re.match(r"---\nname: (\S+)\ndescription: (.+)\n---\n", text)
    assert front, f"{skill} needs name and description frontmatter."
    assert front.group(1) == skill.parent.name, "skill name must match its directory"
    assert len(front.group(2)) >= 40, "write a description that says when to use it"


@pytest.mark.parametrize(
    "helper",
    [h for h in HELPERS if ".agents/skills" in str(h)],
    ids=lambda p: p.name,
)
def test_skill_helpers_are_documented_by_their_skill(helper: Path) -> None:
    skill = helper.parent.parent / "SKILL.md"
    assert helper.name in skill.read_text(), (
        f"{helper.name} is not mentioned in {skill.relative_to(ROOT)}. Document "
        "when to run it."
    )


@pytest.mark.parametrize("helper", HELPERS, ids=lambda p: p.name)
def test_helpers_are_executable_and_document_usage(helper: Path) -> None:
    assert os.access(helper, os.X_OK), f"{helper.name} must be executable."
    head = "\n".join(helper.read_text().splitlines()[:25])
    assert "Usage:" in head, f"{helper.name} needs a Usage: header comment."


@pytest.mark.parametrize("helper", HELPERS, ids=lambda p: p.name)
def test_helpers_reject_unknown_arguments(helper: Path) -> None:
    result = subprocess.run(
        [str(helper), "--bogus-arg"],
        cwd=ROOT,
        env={"PATH": os.environ["PATH"], "HOME": str(ROOT)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2, f"{helper.name} must exit 2 on bad arguments."
    assert "Usage:" in result.stderr, f"{helper.name} must print its usage."


def test_hooks_are_executable() -> None:
    hooks = [p for p in (ROOT / ".githooks").iterdir() if p.is_file()]
    assert hooks
    not_executable = [p.name for p in hooks if not os.access(p, os.X_OK)]
    assert not not_executable, f"Hooks must be executable: {not_executable}."


def test_no_paragraph_is_copied_between_guidance_files() -> None:
    seen: dict[str, set[str]] = {}
    for name in [*OWNED, *_routed_docs()]:
        for para in re.split(r"\n\s*\n", _read(name)):
            para = re.sub(r"\s+", " ", para).strip()
            if len(para.split()) >= DUPLICATE_MIN_WORDS and not para.startswith(
                ("|", "```", "---")
            ):
                seen.setdefault(para, set()).add(name)
    duplicated = {p: sorted(f) for p, f in seen.items() if len(f) > 1}
    assert not duplicated, (
        "These paragraphs appear in more than one file. Keep one home and link "
        "to it:\n"
        + "\n".join(f"  {files}: {para[:80]}..." for para, files in duplicated.items())
    )


@pytest.mark.parametrize("name", OWNED)
def test_guidance_carries_no_environment_specific_values(name: str) -> None:
    text = _read(name)
    patterns = {
        "ticket ID": r"\bPERF-[0-9A-F]{8}\b",
        "private IP": r"\b(?:10\.\d+\.\d+\.\d+|192\.168\.\d+\.\d+|172\.(?:1[6-9]|2\d|3[01])\.\d+\.\d+)\b",
        "internal hostname": r"\.(?:intlab|rdu\d*|lab)\.redhat\.com\b",
    }
    found = {kind: re.findall(rx, text) for kind, rx in patterns.items()}
    found = {kind: hits for kind, hits in found.items() if hits}
    assert not found, (
        f"{name} contains values that exist in one environment only: {found}. "
        "Describe the behavior without them."
    )
