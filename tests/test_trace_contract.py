"""Tests for the trace-contract helper, run against a scratch git repository."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = (
    REPO
    / ".agents"
    / "skills"
    / "agentic-perf-orchestration"
    / "scripts"
    / "trace-contract"
)
NAME = "ticket_field"

FILES = {
    "agents/a/server.py": f'x = ticket["{NAME}"]\n',
    "orchestrator/main.py": f"y = {NAME}\n",
    "providers/ssh.py": f"z = {NAME}\n",
    "agents/a/prompts.py": f"Set {NAME} first.\n",
    "agents/b/prompts/aws.md": f"Use {NAME} here.\n",
    "skills/s/doc.md": f"The {NAME} key.\n",
    "providers/skills/p.py": f"k = '{NAME}'\n",
    "tests/test_a.py": f"assert {NAME}\n",
    "docs/d.md": f"`{NAME}` is documented.\n",
    "README.md": f"{NAME} in the readme.\n",
    "agents/a/extra.py": f"{NAME}_extra = 1\n",
}


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", ".")
    for relative, text in FILES.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(root, "add", ".")
    (root / "untracked.py").write_text(f"{NAME} = 1\n")
    return root


def _trace(
    repo: Path, *args: str, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(SCRIPT), *args],
        cwd=cwd or repo,
        env={"PATH": os.environ["PATH"], "HOME": str(repo)},
        capture_output=True,
        text=True,
        check=False,
    )


def _groups(stdout: str) -> dict[str, list[str]]:
    groups: dict[str, list[str]] = {}
    current = ""
    for line in stdout.splitlines():
        if line.startswith("== "):
            current = line.split()[1].rstrip(":")
            groups[current] = []
        elif line.startswith("  ") and current and not line.strip().startswith("..."):
            groups[current].append(line.strip().split(":")[0])
    return groups


def test_mentions_are_grouped_by_role(repo: Path) -> None:
    result = _trace(repo, NAME)
    assert result.returncode == 0, result.stderr
    groups = _groups(result.stdout)
    assert sorted(groups["code"]) == [
        "agents/a/server.py",
        "orchestrator/main.py",
        "providers/ssh.py",
    ]
    assert sorted(groups["prompts"]) == [
        "agents/a/prompts.py",
        "agents/b/prompts/aws.md",
    ]
    assert sorted(groups["skills"]) == ["providers/skills/p.py", "skills/s/doc.md"]
    assert groups["tests"] == ["tests/test_a.py"]
    assert sorted(groups["docs"]) == ["README.md", "docs/d.md"]


def test_prompt_fragments_are_not_counted_as_docs(repo: Path) -> None:
    groups = _groups(_trace(repo, NAME).stdout)
    assert "agents/b/prompts/aws.md" not in groups["docs"]


def test_untracked_files_and_longer_identifiers_are_not_matched(repo: Path) -> None:
    out = _trace(repo, NAME).stdout
    assert "untracked.py" not in out
    assert "agents/a/extra.py" not in out


def test_substring_mode_finds_longer_identifiers(repo: Path) -> None:
    groups = _groups(_trace(repo, NAME, "--substring").stdout)
    assert "agents/a/extra.py" in groups["code"]


def test_empty_groups_are_reported_as_none(repo: Path) -> None:
    _git(repo, "rm", "-q", "-f", "tests/test_a.py")
    result = _trace(repo, NAME)
    assert "== tests: none ==" in result.stdout
    assert result.returncode == 0


def test_max_truncates_each_group_and_says_so(repo: Path) -> None:
    result = _trace(repo, NAME, "--max", "1")
    assert "  ... 2 more" in result.stdout  # code has three matches
    assert len(_groups(result.stdout)["code"]) == 1


def test_no_mentions_exits_one(repo: Path) -> None:
    result = _trace(repo, "nothing_here")
    assert result.returncode == 1
    assert "no tracked file mentions 'nothing_here'" in result.stderr


def test_runs_from_a_subdirectory(repo: Path) -> None:
    result = _trace(repo, NAME, cwd=repo / "agents" / "a")
    assert result.returncode == 0, result.stderr
    assert "orchestrator/main.py" in result.stdout


@pytest.mark.parametrize("args", [(), ("--max", "x", NAME), ("a", "b"), ("--bogus",)])
def test_bad_usage_exits_two(repo: Path, args: tuple[str, ...]) -> None:
    result = _trace(repo, *args)
    assert result.returncode == 2
    assert "Usage:" in result.stderr


# --- unusual user git configuration -----------------------------------------
# A developer's own git config changes diff and grep output. The scratch repos
# above isolate it, which hid bugs that only appear with real configuration.

USER_GIT_CONFIGS = [
    {"diff.noprefix": "true"},
    {"diff.mnemonicPrefix": "true"},
    {"color.ui": "always"},
    {"color.diff": "always", "color.grep": "always"},
    {"diff.external": "false", "core.quotePath": "true"},
]


def _config_env(config: dict[str, str]) -> dict[str, str]:
    env = {"GIT_CONFIG_COUNT": str(len(config))}
    for i, (key, value) in enumerate(config.items()):
        env[f"GIT_CONFIG_KEY_{i}"] = key
        env[f"GIT_CONFIG_VALUE_{i}"] = value
    return env


@pytest.mark.parametrize("config", USER_GIT_CONFIGS, ids=lambda c: next(iter(c)))
def test_grouping_survives_the_developers_git_config(
    repo: Path, config: dict[str, str]
) -> None:
    result = subprocess.run(
        [str(SCRIPT), NAME],
        cwd=repo,
        env={"PATH": os.environ["PATH"], "HOME": str(repo), **_config_env(config)},
        capture_output=True,
        text=True,
        check=False,
    )
    groups = _groups(result.stdout)
    assert "\x1b" not in result.stdout
    assert groups["code"], result.stdout
    assert groups["tests"] == ["tests/test_a.py"]


def test_a_name_with_a_trailing_backslash_does_not_break_the_search(repo: Path) -> None:
    result = _trace(repo, "name\\")
    assert result.returncode == 1
    assert "awk" not in result.stderr
