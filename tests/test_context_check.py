"""Tests for scripts/context-check.py, run against a scratch git repository."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "context-check.py"
SKILL = ".agents/skills/demo/SKILL.md"


def _env(home: Path) -> dict[str, str]:
    return {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
    }


def agents(**sections: int) -> str:
    """An AGENTS.md with one section per keyword, each with n short lines."""
    out = ["# Title", ""]
    for name, count in sections.items():
        out += [f"## {name.replace('_', ' ')}", ""]
        out += [f"- {name} item {i}" for i in range(count)]
        out.append("")
    return "\n".join(out) + "\n"


def skill(lines: int) -> str:
    return "---\nname: demo\ndescription: demo\n---\n" + "".join(
        f"line {i}\n" for i in range(lines)
    )


class Scratch:
    def __init__(self, root: Path) -> None:
        self.root = root / "repo"
        self.home = root / "home"
        self.home.mkdir()
        self.root.mkdir()
        self.git("init", "-q", ".")
        self.git("config", "user.email", "t@example.com")
        self.git("config", "user.name", "T")
        self.write({"AGENTS.md": agents(Always=10), SKILL: skill(10)})
        self.git("add", ".")
        self.git("commit", "-q", "-m", "initial")

    def git(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=self.root,
            env=_env(self.home),
            capture_output=True,
            text=True,
            check=True,
        )

    def write(self, files: dict[str, str]) -> None:
        for relative, text in files.items():
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

    def stage(self, files: dict[str, str]) -> None:
        self.write(files)
        self.git("add", *files)

    def check(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(SCRIPT), *args],
            cwd=self.root,
            env=_env(self.home),
            capture_output=True,
            text=True,
            check=False,
        )


@pytest.fixture
def repo(tmp_path: Path) -> Scratch:
    return Scratch(tmp_path)


def test_within_budget_is_quiet_and_verbose_shows_headroom(repo: Scratch) -> None:
    repo.stage({"AGENTS.md": agents(Always=20)})
    assert repo.check().stdout == ""
    verbose = repo.check("--verbose").stdout
    assert "AGENTS.md:" in verbose
    assert "(budget 130 lines / 7 KB)" in verbose
    assert "OVER" not in verbose


def test_growth_past_the_line_budget_says_what_grew_and_what_to_do(
    repo: Scratch,
) -> None:
    repo.stage({"AGENTS.md": agents(Where_to_look=20, Always=10, Never=5, Extra=100)})
    result = repo.check()
    out = result.stdout
    assert result.returncode == 0  # a warning
    assert "AGENTS.md is " in out and "(budget 130 lines / 7 KB)" in out
    assert "this change adds" in out
    assert 'This change grew: "## Extra" (+' in out
    assert "Largest sections you could move" in out
    assert '"## Extra" (' in out
    assert "docs/agent-context.md" in out and "Prefer moving what you just added" in out


def test_the_routing_table_is_never_suggested_for_moving(repo: Scratch) -> None:
    repo.stage({"AGENTS.md": agents(Where_to_look=200, Extra=5)})
    suggestion = [
        ln for ln in repo.check().stdout.splitlines() if ln.startswith("  Largest")
    ][0]
    assert "Where to look" not in suggestion
    assert "Extra" in suggestion


def test_the_byte_budget_applies_even_under_the_line_budget(repo: Scratch) -> None:
    long_lines = "".join(f"- {'x' * 180} {i}\n" for i in range(45))
    repo.stage({"AGENTS.md": "# T\n\n## Always\n\n" + long_lines})
    out = repo.check().stdout
    assert "AGENTS.md is " in out
    assert "KB" in out


def test_an_over_budget_file_the_change_does_not_touch_stays_quiet(
    repo: Scratch,
) -> None:
    repo.stage({"AGENTS.md": agents(Always=200)})
    repo.git("commit", "-q", "-m", "already large")
    repo.stage({"other.txt": "unrelated\n"})
    assert repo.check().stdout == ""
    assert "AGENTS.md is " in repo.check("--all").stdout


def test_shrinking_an_over_budget_file_is_not_reported(repo: Scratch) -> None:
    repo.stage({"AGENTS.md": agents(Always=200)})
    repo.git("commit", "-q", "-m", "large")
    repo.stage({"AGENTS.md": agents(Always=180)})
    assert repo.check().stdout == ""


def test_all_mode_reports_the_current_state_without_a_change_summary(
    repo: Scratch,
) -> None:
    repo.stage({"AGENTS.md": agents(Always=200)})
    repo.git("commit", "-q", "-m", "large")
    out = repo.check("--all").stdout
    assert "AGENTS.md is " in out
    assert "this change" not in out.lower()
    assert "Largest sections you could move" in out


def test_a_skill_over_its_budget_gets_skill_advice(repo: Scratch) -> None:
    repo.stage({SKILL: skill(80)})
    out = repo.check().stdout
    assert ".agents/skills/demo/SKILL.md is " in out
    assert "(budget 60 lines)" in out
    assert "A skill is a trigger, links into docs/, and one helper" in out
    assert "link to it from the skill" in out
    assert "routing" not in out


def test_staged_mode_reads_the_index_not_the_working_tree(repo: Scratch) -> None:
    repo.stage({"AGENTS.md": agents(Always=20)})
    repo.write({"AGENTS.md": agents(Always=300)})  # unstaged
    assert repo.check().stdout == ""
    assert "AGENTS.md is " in repo.check("--worktree").stdout


def test_worktree_mode_sees_an_untracked_skill(repo: Scratch) -> None:
    repo.write({".agents/skills/new/SKILL.md": skill(90)})
    out = repo.check("--worktree").stdout
    assert ".agents/skills/new/SKILL.md is " in out


def test_base_mode_checks_a_committed_range(repo: Scratch) -> None:
    base = repo.git("rev-parse", "HEAD").stdout.strip()
    repo.stage({"AGENTS.md": agents(Always=200)})
    repo.git("commit", "-q", "-m", "grow")
    assert repo.check().stdout == ""
    assert "this change adds" in repo.check("--base", base).stdout


def test_warns_by_default_and_fails_only_with_strict(repo: Scratch) -> None:
    repo.stage({"AGENTS.md": agents(Always=200)})
    assert repo.check().returncode == 0
    assert repo.check("--strict").returncode == 1
    repo.git("reset", "-q", "--hard")
    assert repo.check("--strict").returncode == 0


@pytest.mark.parametrize("args", [("--bogus",), ("--base",)])
def test_bad_usage_exits_two(repo: Scratch, args: tuple[str, ...]) -> None:
    result = repo.check(*args)
    assert result.returncode == 2
    assert "Usage:" in result.stderr


def test_the_commit_hook_runs_both_soft_checks_without_blocking(
    repo: Scratch,
) -> None:
    hooks = repo.root / ".githooks"
    hooks.mkdir()
    shutil.copy(REPO / ".githooks" / "pre-commit", hooks / "pre-commit")
    scripts = repo.root / "scripts"
    scripts.mkdir()
    for name in ("scope-check.py", "context-check.py"):
        fake = scripts / name
        fake.write_text(
            f'#!/usr/bin/env bash\necho "{name} $*" >> "$HOME/calls"\nexit 1\n'
        )
        fake.chmod(0o755)
    repo.git("config", "core.hooksPath", ".githooks")
    repo.stage({"NOTES.md": "hello\n"})
    result = subprocess.run(
        ["git", "commit", "-q", "-m", "notes"],
        cwd=repo.root,
        env=_env(repo.home),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    calls = (repo.home / "calls").read_text().splitlines()
    assert calls == ["scope-check.py --staged", "context-check.py --staged"]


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
def test_warnings_survive_the_developers_git_config(
    repo: Scratch, config: dict[str, str]
) -> None:
    repo.stage({"AGENTS.md": agents(Always=200)})
    result = subprocess.run(
        [str(SCRIPT), "--staged"],
        cwd=repo.root,
        env={**_env(repo.home), **_config_env(config)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert "AGENTS.md is " in result.stdout, result.stdout


def test_an_unknown_base_is_a_usage_error(repo: Scratch) -> None:
    result = repo.check("--base", "no-such-ref")
    assert result.returncode == 2
    assert "unknown base ref" in result.stderr


def test_staged_mode_sees_a_file_deleted_from_the_working_tree(repo: Scratch) -> None:
    repo.stage({SKILL: skill(90)})
    (repo.root / SKILL).unlink()
    assert ".agents/skills/demo/SKILL.md is " in repo.check().stdout


def test_growth_in_bytes_counts_even_when_the_line_count_is_unchanged(
    repo: Scratch,
) -> None:
    repo.stage(
        {"AGENTS.md": "# T\n\n## Always\n\n" + "".join(f"- {i}\n" for i in range(100))}
    )
    repo.git("commit", "-q", "-m", "short lines")
    repo.stage(
        {
            "AGENTS.md": "# T\n\n## Always\n\n"
            + "".join(f"- {'x' * 80} {i}\n" for i in range(100))
        }
    )
    assert "AGENTS.md is " in repo.check().stdout
