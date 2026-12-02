"""Tests for scripts/guidance-check.py."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "guidance-check.py"


def _env(home: Path) -> dict[str, str]:
    return {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
    }


class Scratch:
    def __init__(self, root: Path) -> None:
        self.root = root / "repo"
        self.home = root / "home"
        self.home.mkdir()
        self.root.mkdir()
        self.git("init", "-q", ".")
        self.git("config", "user.email", "t@example.com")
        self.git("config", "user.name", "T")
        self.write({"AGENTS.md": "original\n"})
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
        for rel, text in files.items():
            p = self.root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)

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


def test_no_guidance_changed_is_quiet(repo: Scratch) -> None:
    repo.stage({"AGENTS.md": "original\nmodified\n"})
    # staged is now a guidance file changed, should warn
    result = repo.check()
    assert "AGENTS.md" in result.stdout
    # But pure code change should be quiet
    repo.git("reset", "--hard", "HEAD")
    repo.stage({"README.md": "hello\n"})
    assert repo.check().stdout == ""


def test_guidance_file_with_additions_warned(repo: Scratch) -> None:
    repo.write({"AGENTS.md": "original\n# You must always validate the input\n"})
    repo.git("add", "AGENTS.md")
    result = repo.check()
    assert result.returncode == 0
    assert "AGENTS.md" in result.stdout
    assert "could be code" in result.stdout


def test_pure_deletion_not_reported(repo: Scratch) -> None:
    repo.write({"AGENTS.md": ""})
    repo.git("add", "AGENTS.md")
    result = repo.check()
    # Pure deletion has no added lines, so not reported (it is not a new imperative)
    assert result.returncode == 0
    # May be quiet or not, depending on implementation: we check it doesn't crash
    assert "could be code" not in result.stdout or result.stdout == ""


def test_non_guidance_file_not_reported(repo: Scratch) -> None:
    repo.write({"README.md": "You must always validate\n"})
    repo.git("add", "README.md")
    assert repo.check().stdout == ""


def test_docs_file_reported(repo: Scratch) -> None:
    repo.write({"docs/development.md": "# Title\nYou must validate\n"})
    repo.git("add", "docs/development.md")
    result = repo.check()
    assert "docs/development.md" in result.stdout


def test_provider_skill_file_reported(repo: Scratch) -> None:
    repo.write({"providers/skills/example.py": "x = 1\n# must do\n"})
    repo.git("add", "providers/skills/example.py")
    result = repo.check()
    assert "example.py" in result.stdout


def test_guard_ok_suppresses(repo: Scratch, tmp_path: Path) -> None:
    repo.write({"AGENTS.md": "original\nYou must do X\n"})
    repo.git("add", "AGENTS.md")
    message = tmp_path / "msg.txt"
    message.write_text("intentional change\n\nguidance-ok: prose update\n")
    result = repo.check("--message-file", str(message))
    assert result.returncode == 0
    assert result.stdout == "" or "suppressed" in result.stdout


def test_a_previous_commit_message_cannot_silence_this_one(repo: Scratch) -> None:
    repo.write({"AGENTS.md": "original\nYou must do X\n"})
    repo.git("add", "AGENTS.md")
    repo.git("commit", "-q", "-m", "prior\n\nguidance-ok: leftover from earlier")
    repo.write({"AGENTS.md": "original\nYou must do Y\n"})
    repo.git("add", "AGENTS.md")
    result = repo.check()
    assert result.returncode == 0
    assert "guidance file" in result.stdout  # not suppressed


def test_prose_containing_the_token_does_not_silence(
    repo: Scratch, tmp_path: Path
) -> None:
    repo.write({"AGENTS.md": "original\nYou must do X\n"})
    repo.git("add", "AGENTS.md")
    message = tmp_path / "msg.txt"
    message.write_text("subject\n\nThe docs say to use guidance-ok: in the message.\n")
    result = repo.check("--message-file", str(message))
    assert result.returncode == 0
    assert "guidance file" in result.stdout  # not suppressed


def test_worktree_mode_sees_unstaged(repo: Scratch) -> None:
    repo.write({"AGENTS.md": "original\nYou must do Y\n"})
    assert repo.check().stdout == ""
    assert "AGENTS.md" in repo.check("--worktree").stdout


def test_base_mode(repo: Scratch) -> None:
    base = repo.git("rev-parse", "HEAD").stdout.strip()
    repo.write({"AGENTS.md": "original\nYou must do Z\n"})
    repo.git("add", "AGENTS.md")
    repo.git("commit", "-q", "-m", "modify guidance")
    assert repo.check().stdout == ""
    assert "AGENTS.md" in repo.check("--base", base).stdout


def test_verbose_shows_nothing_found(repo: Scratch) -> None:
    result = repo.check("--verbose")
    assert "no agent guidance changes" in result.stdout


def test_strict_fails(repo: Scratch) -> None:
    repo.write({"AGENTS.md": "original\nYou must do A\n"})
    repo.git("add", "AGENTS.md")
    assert repo.check("--strict").returncode == 1


@pytest.mark.parametrize("args", [("--bogus",), ("--base",)])
def test_bad_usage_exits_two(repo: Scratch, args: tuple[str, ...]) -> None:
    assert repo.check(*args).returncode == 2
