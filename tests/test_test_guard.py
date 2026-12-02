"""Tests for scripts/test-guard.py."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "test-guard.py"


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
        # Existing tracked test file with some content
        self.write({"tests/test_example.py": "def test_one():\n    assert 1 == 1\n"})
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


def test_no_existing_test_changed_is_quiet(repo: Scratch) -> None:
    repo.stage(
        {"tests/test_example.py": "def test_one():\n    assert 1 == 1\n# new comment\n"}
    )
    result = repo.check()
    assert result.returncode == 0
    assert result.stdout == ""


def test_pure_addition_to_existing_test_not_reported(repo: Scratch) -> None:
    # Only additions to existing file - should not warn
    repo.write(
        {
            "tests/test_example.py": "def test_one():\n    assert 1 == 1\n\ndef test_two():\n    assert 2 == 2\n"
        }
    )
    repo.git("add", "tests/test_example.py")
    result = repo.check()
    assert result.returncode == 0
    assert result.stdout == ""


def test_new_test_file_not_reported(repo: Scratch) -> None:
    repo.write({"tests/test_new_feature.py": "def test_new():\n    assert True\n"})
    repo.git("add", "tests/test_new_feature.py")
    result = repo.check()
    assert result.returncode == 0
    assert result.stdout == ""


def test_modifying_existing_test_warned(repo: Scratch) -> None:
    repo.write({"tests/test_example.py": "def test_one():\n    assert 1 == 2\n"})
    repo.git("add", "tests/test_example.py")
    result = repo.check()
    assert result.returncode == 0  # warning, not failure
    assert "test_example.py" in result.stdout
    assert "-1 +1" in result.stdout or "1 existing test file" in result.stdout
    assert "Treat the test as the signal" in result.stdout
    assert "test-guard-ok:" in result.stdout


def test_removing_lines_warned(repo: Scratch) -> None:
    repo.write({"tests/test_example.py": ""})
    repo.git("add", "tests/test_example.py")
    result = repo.check()
    assert result.returncode == 0
    assert "test_example.py" in result.stdout


def test_guard_ok_suppresses_warning(repo: Scratch, tmp_path: Path) -> None:
    repo.write({"tests/test_example.py": "def test_one():\n    assert 1 == 2\n"})
    repo.git("add", "tests/test_example.py")
    message = tmp_path / "msg.txt"
    message.write_text(
        "intentional change\n\ntest-guard-ok: behavior changed for new API\n"
    )
    result = repo.check("--message-file", str(message))
    assert result.returncode == 0
    assert result.stdout == "" or "suppressed" in result.stdout


def test_a_previous_commit_message_cannot_silence_this_one(repo: Scratch) -> None:
    repo.write({"tests/test_example.py": "def test_one():\n    assert 1 == 2\n"})
    repo.git("add", "tests/test_example.py")
    repo.git("commit", "-q", "-m", "prior\n\ntest-guard-ok: leftover from earlier")
    repo.write({"tests/test_example.py": "def test_one():\n    assert 1 == 3\n"})
    repo.git("add", "tests/test_example.py")
    result = repo.check()
    assert result.returncode == 0
    assert "existing test file" in result.stdout  # not suppressed


def test_prose_containing_the_token_does_not_silence(
    repo: Scratch, tmp_path: Path
) -> None:
    repo.write({"tests/test_example.py": "def test_one():\n    assert 1 == 2\n"})
    repo.git("add", "tests/test_example.py")
    message = tmp_path / "msg.txt"
    message.write_text(
        "subject\n\nThe docs say to use test-guard-ok: in the message.\n"
    )
    result = repo.check("--message-file", str(message))
    assert result.returncode == 0
    assert "existing test file" in result.stdout  # not suppressed


def test_strict_fails_on_modification(repo: Scratch) -> None:
    repo.write({"tests/test_example.py": "def test_one():\n    assert 1 == 2\n"})
    repo.git("add", "tests/test_example.py")
    assert repo.check("--strict").returncode == 1


def test_worktree_mode_sees_unstaged_changes(repo: Scratch) -> None:
    repo.write({"tests/test_example.py": "def test_one():\n    assert 1 == 2\n"})
    # Not staged
    assert repo.check().stdout == ""
    assert repo.check("--worktree").returncode == 0
    assert "test_example.py" in repo.check("--worktree").stdout


def test_base_mode_checks_committed_range(repo: Scratch) -> None:
    base = repo.git("rev-parse", "HEAD").stdout.strip()
    repo.write({"tests/test_example.py": "def test_one():\n    assert 1 == 2\n"})
    repo.git("add", "tests/test_example.py")
    repo.git("commit", "-q", "-m", "modify test")
    assert repo.check().stdout == ""  # nothing staged now
    result = repo.check("--base", base)
    assert "test_example.py" in result.stdout


def test_verbose_shows_nothing_found(repo: Scratch) -> None:
    result = repo.check("--verbose")
    assert "no existing tests changed" in result.stdout


@pytest.mark.parametrize("args", [("--bogus",), ("--base",)])
def test_bad_usage_exits_two(repo: Scratch, args: tuple[str, ...]) -> None:
    assert repo.check(*args).returncode == 2


def test_guard_warns_but_does_not_block(repo: Scratch) -> None:
    repo.write({"tests/test_example.py": "def test_one():\n    assert 1 == 2\n"})
    repo.git("add", "tests/test_example.py")
    result = repo.check()
    assert result.returncode == 0
    assert "existing test file" in result.stdout
    assert repo.check("--strict").returncode == 1
