"""Tests for scripts/scope-check.py, run against a scratch git repository."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "scope-check.py"

# A layout like the real repo: specific providers and harnesses, plus generic
# modules and skill directories that must not count as specific names.
LAYOUT = {
    "providers/resource/jumpstarter.py": "",
    "providers/resource/jumpstarter_lifecycle.py": "",
    "providers/resource/aws.py": "",
    "providers/resource/base.py": "",
    "providers/resource/registry.py": "",
    "providers/skills/crucible.py": "",
    "providers/skills/boot_time.py": "",
    "providers/skills/base.py": "",
    "skills/zathras/doc.md": "",
    "skills/fleet/doc.md": "",
    "skills/general/doc.md": "",
    "orchestrator/main.py": "x = 1\n",
}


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
        self.write(LAYOUT)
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


def _rules(result: subprocess.CompletedProcess[str]) -> list[str]:
    return [
        line.split("[")[1].split("]")[0]
        for line in result.stdout.splitlines()
        if line.startswith("  ") and "[" in line and ":" in line.split("[")[0]
    ]


def test_shared_code_naming_a_provider_is_reported(repo: Scratch) -> None:
    repo.stage(
        {"orchestrator/main.py": 'x = 1\nif provider == "jumpstarter":\n    pass\n'}
    )
    result = repo.check()
    assert result.returncode == 0  # a warning, not a failure
    assert _rules(result) == ["named-in-core"]
    assert "orchestrator/main.py:2" in result.stdout
    assert "'jumpstarter'" in result.stdout


@pytest.mark.parametrize(
    "path",
    [
        "providers/resource/aws.py",
        "providers/skills/crucible.py",
        "agents/benchmark/harnesses/boot_time.py",
        "agents/resource/prompts/aws.md",
        "skills/zathras/more.md",
        "tests/test_x.py",
        "docs/notes.md",
    ],
)
def test_specific_behavior_is_expected_in_its_own_home(
    repo: Scratch, path: str
) -> None:
    repo.stage({path: 'if provider == "aws" and "s32g" in board_target:\n    pass\n'})
    assert repo.check().stdout == ""


def test_hardware_specific_branches_are_never_a_scope_finding(repo: Scratch) -> None:
    # Board-specific behavior is legitimate in the harness that owns it, and a
    # string comparison on a variable's name is too weak a signal elsewhere.
    text = (
        '_is_s32g = "s32g" in _board_target or "s32g" in _board_selector\n'
        'if board == "unknown":\n    pass\n'
    )
    for path in (
        "agents/benchmark/harnesses/boot_time.py",
        "agents/benchmark/server.py",
    ):
        repo.stage({path: text})
    assert repo.check().stdout == ""


def test_core_importing_a_specific_module_is_reported(repo: Scratch) -> None:
    repo.stage(
        {
            "orchestrator/main.py": (
                "from providers.resource.jumpstarter_lifecycle import release\n"
                "from providers.resource.base import ResourceProvider\n"
                "from providers.resource.registry import get\n"
                "import providers.skills.crucible\n"
            )
        }
    )
    result = repo.check()
    assert _rules(result) == ["imports-specific", "imports-specific"]
    assert "jumpstarter_lifecycle" in result.stdout
    assert "crucible" in result.stdout


def test_generic_layout_names_are_not_treated_as_specific(repo: Scratch) -> None:
    text = "# the fleet and general resource base registry are core concepts\n"
    repo.stage({"orchestrator/main.py": text})
    assert repo.check().stdout == ""


def test_a_new_harness_is_covered_without_editing_the_script(repo: Scratch) -> None:
    repo.stage({"orchestrator/main.py": "# newthing handling\n"})
    assert repo.check().stdout == ""
    repo.stage({"providers/skills/newthing.py": ""})
    repo.git("commit", "-q", "-m", "add newthing")
    repo.stage({"orchestrator/main.py": "# newthing handling\n# more newthing\n"})
    assert _rules(repo.check()) == ["named-in-core"]


@pytest.mark.parametrize(
    ("line", "value"),
    [
        ("# observed in PERF-E47D0F45", "PERF-E47D0F45"),
        ('host = "10.6.61.186"', "10.6.61.186"),
        ('host = "192.168.1.20"', "192.168.1.20"),
        ('host = "172.20.4.4"', "172.20.4.4"),
        ('url = "https://x.apps.ocp4.intlab.redhat.com/api"', "intlab.redhat.com"),
    ],
)
def test_session_specific_literals_are_reported(
    repo: Scratch, line: str, value: str
) -> None:
    repo.stage({"agents/x/server.py": f"{line}\n"})
    result = repo.check()
    assert _rules(result) == ["session-literal"]
    assert value in result.stdout


@pytest.mark.parametrize(
    "line", ['ip = "8.8.8.8"', 'url = "https://example.com"', 'host = "10.x"']
)
def test_public_values_are_not_session_literals(repo: Scratch, line: str) -> None:
    repo.stage({"agents/x/server.py": f"{line}\n"})
    assert repo.check().stdout == ""


def test_only_added_lines_are_checked(repo: Scratch) -> None:
    repo.stage({"orchestrator/main.py": 'if provider == "aws":\n    pass\n'})
    repo.git("commit", "-q", "-m", "existing coupling")
    repo.stage({"orchestrator/main.py": 'if provider == "aws":\n    pass\ny = 2\n'})
    assert repo.check().stdout == ""


def test_scope_ok_with_a_reason_silences_a_line(repo: Scratch) -> None:
    line = 'if provider == "aws":  # scope-ok: registry default, see ADR\n'
    repo.stage({"orchestrator/main.py": line})
    assert repo.check().stdout == ""


def test_scope_ok_without_a_reason_does_not_silence(repo: Scratch) -> None:
    repo.stage({"orchestrator/main.py": 'if provider == "aws":  # scope-ok:\n'})
    result = repo.check()
    assert _rules(result) == ["named-in-core"]
    assert "scope-ok needs a reason" in result.stdout


def test_repeats_collapse_into_one_finding(repo: Scratch) -> None:
    text = "\n".join(f"# crucible step {i}" for i in range(4)) + "\n"
    repo.stage({"agents/review/prompts.py": text})
    result = repo.check()
    assert _rules(result) == ["named-in-core"]
    assert "also at lines 2, 3, 4" in result.stdout
    assert result.stdout.splitlines()[0].startswith("scope-check: 1 finding")


def test_max_limits_the_findings_printed(repo: Scratch) -> None:
    lines = "".join(f"# PERF-{i:08X}\n" for i in range(5))
    repo.stage({"agents/x/server.py": lines})
    result = repo.check("--max", "2")
    assert len(_rules(result)) == 2
    assert "... 3 more" in result.stdout


def test_findings_warn_by_default_and_fail_with_strict(repo: Scratch) -> None:
    repo.stage({"agents/x/server.py": "# PERF-E47D0F45\n"})
    assert repo.check().returncode == 0
    assert repo.check("--strict").returncode == 1


def test_clean_changes_are_quiet_and_strict_passes(repo: Scratch) -> None:
    repo.stage({"orchestrator/main.py": "x = 2\n"})
    quiet = repo.check("--strict")
    assert quiet.returncode == 0
    assert quiet.stdout == ""
    assert "no findings in 1 added lines" in repo.check("--verbose").stdout


def test_findings_end_with_the_generality_question(repo: Scratch) -> None:
    repo.stage({"agents/x/server.py": "# PERF-E47D0F45\n"})
    out = repo.check().stdout
    assert "who else needs this" in out
    assert "scope-ok: <reason>" in out


def test_default_mode_ignores_unstaged_changes(repo: Scratch) -> None:
    repo.write({"orchestrator/main.py": 'x = 1\nif provider == "aws":\n    pass\n'})
    assert repo.check().stdout == ""


def test_worktree_mode_sees_unstaged_and_untracked_files(repo: Scratch) -> None:
    repo.write({"orchestrator/main.py": 'x = 1\nif provider == "aws":\n    pass\n'})
    repo.write({"agents/new/server.py": "# PERF-E47D0F45\n"})
    result = repo.check("--worktree")
    assert sorted(_rules(result)) == ["named-in-core", "session-literal"]
    assert "agents/new/server.py" in result.stdout


def test_base_mode_checks_a_committed_range(repo: Scratch) -> None:
    base = repo.git("rev-parse", "HEAD").stdout.strip()
    repo.stage({"agents/x/server.py": "# PERF-E47D0F45\n"})
    repo.git("commit", "-q", "-m", "work")
    assert repo.check().stdout == ""  # nothing staged now
    assert _rules(repo.check("--base", base)) == ["session-literal"]


@pytest.mark.parametrize("args", [("--bogus",), ("--base",), ("--max", "x")])
def test_bad_usage_exits_two(repo: Scratch, args: tuple[str, ...]) -> None:
    result = repo.check(*args)
    assert result.returncode == 2
    assert "Usage:" in result.stderr


def test_the_commit_hook_runs_it_without_blocking(
    repo: Scratch,
) -> None:
    hooks = repo.root / ".githooks"
    hooks.mkdir()
    shutil.copy(REPO / ".githooks" / "pre-commit", hooks / "pre-commit")
    fake = repo.root / "scripts" / "scope-check.py"
    fake.parent.mkdir(exist_ok=True)
    fake.write_text('#!/usr/bin/env bash\necho "$*" >> "$HOME/scope-calls"\nexit 1\n')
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
    assert (repo.home / "scope-calls").read_text().strip() == "--staged"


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
@pytest.mark.parametrize("mode", ["--staged", "--worktree"])
def test_findings_survive_the_developers_git_config(
    repo: Scratch, config: dict[str, str], mode: str
) -> None:
    text = 'x = 1\nif provider == "jumpstarter":\n    pass\n# PERF-E47D0F45\n'
    if mode == "--staged":
        repo.stage({"orchestrator/main.py": text})
    else:
        repo.write({"orchestrator/main.py": text})
    env = {**_env(repo.home), **_config_env(config)}
    result = subprocess.run(
        [str(SCRIPT), mode],
        cwd=repo.root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert sorted(_rules(result)) == ["named-in-core", "session-literal"], result.stdout


def test_a_ticket_id_in_a_provider_directory_is_still_reported(repo: Scratch) -> None:
    repo.stage({"providers/resource/aws.py": "# observed in PERF-E47D0F45\n"})
    assert _rules(repo.check()) == ["session-literal"]


def test_a_private_address_in_a_prompt_fragment_is_reported(repo: Scratch) -> None:
    repo.stage({"agents/resource/prompts/aws.md": "Use the host at 10.6.61.186.\n"})
    assert _rules(repo.check()) == ["session-literal"]


def test_tests_docs_and_skill_documents_are_never_checked(repo: Scratch) -> None:
    for path in ("tests/test_x.py", "docs/n.md", "skills/zathras/more.md"):
        repo.stage({path: "# PERF-E47D0F45 at 10.6.61.186 on a.intlab.redhat.com\n"})
    assert repo.check().stdout == ""


def test_a_repository_without_provider_directories_still_works(tmp_path: Path) -> None:
    bare = tmp_path / "bare"
    bare.mkdir()
    for args in (
        ("init", "-q", "."),
        ("config", "user.email", "t@e"),
        ("config", "user.name", "T"),
    ):
        subprocess.run(
            ["git", *args],
            cwd=bare,
            env=_env(tmp_path),
            check=True,
            capture_output=True,
        )
    (bare / "orchestrator").mkdir()
    (bare / "orchestrator/main.py").write_text("# PERF-E47D0F45\n")
    subprocess.run(
        ["git", "add", "."],
        cwd=bare,
        env=_env(tmp_path),
        check=True,
        capture_output=True,
    )
    result = subprocess.run(
        [str(SCRIPT), "--staged"],
        cwd=bare,
        env=_env(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert _rules(result) == ["session-literal"]
