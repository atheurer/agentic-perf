"""Tests for AI attribution: the resolver script and the commit hooks.

The hooks and ``scripts/ai-attribution`` are shell, so these tests drive them
through real ``git commit`` calls in a scratch repository. Only the three
attribution hooks are installed there; the repository's ``pre-commit`` hook
assumes it runs inside this checkout.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "ai-attribution"
HOOKS = ("commit-msg", "post-commit")
TRAILER = "%(trailers:key=AI-assisted-by,valueonly)"


def _env(home: Path, **extra: str) -> dict[str, str]:
    """A minimal environment that cannot inherit harness or git settings."""
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    # macOS: /usr/bin/git is a shim that asks the developer directory for the
    # real binary. DEVELOPER_DIR is not a harness or git setting; dropping it
    # makes the shim consult the system default developer dir, which on some
    # machines is a broken Xcode.app whose xcodebuild aborts.
    if "DEVELOPER_DIR" in os.environ:
        env["DEVELOPER_DIR"] = os.environ["DEVELOPER_DIR"]
    env.update(extra)
    return env


class Scratch:
    """A scratch git repository with the attribution hooks installed."""

    def __init__(self, root: Path) -> None:
        self.root = root / "repo"
        self.home = root / "home"
        self.home.mkdir()
        hooks = root / "hooks"
        hooks.mkdir()
        for name in HOOKS:
            shutil.copy(REPO / ".githooks" / name, hooks / name)
        self.root.mkdir()
        scripts = self.root / "scripts"
        scripts.mkdir()
        shutil.copy2(SCRIPT, scripts / "ai-attribution")
        shutil.copytree(
            REPO / "scripts" / "ai-attribution.d", scripts / "ai-attribution.d"
        )
        self.git("init", "-q", ".")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "user.name", "Test")
        self.git("config", "core.hooksPath", str(hooks))

    def git(
        self, *args: str, cwd: Path | None = None, **env: str
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=cwd or self.root,
            env=_env(self.home, **env),
            capture_output=True,
            text=True,
            check=False,
        )

    def script(
        self,
        *args: str,
        cwd: Path | None = None,
        stdin: str | None = None,
        **env: str,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(SCRIPT), *args],
            cwd=cwd or self.root,
            env=_env(self.home, **env),
            input=stdin,
            capture_output=True,
            text=True,
            check=False,
        )

    def commit(self, message: str = "change", **env: str) -> None:
        result = self.git("commit", "-q", "--allow-empty", "-m", message, **env)
        assert result.returncode == 0, result.stderr

    def trailers(self, cwd: Path | None = None) -> list[str]:
        out = self.git("log", "-1", f"--format={TRAILER}", cwd=cwd).stdout
        return [line for line in out.splitlines() if line]

    def marker(self, cwd: Path | None = None) -> Path:
        out = self.git("rev-parse", "--absolute-git-dir", cwd=cwd).stdout.strip()
        return Path(out) / "ai-assisted"


@pytest.fixture
def scratch(tmp_path: Path) -> Scratch:
    repo = Scratch(tmp_path)
    repo.git("add", "scripts")  # tracked, as in the real repository
    repo.commit("initial")
    return repo


def _parse(stdout: str) -> dict[str, list[str]]:
    parsed: dict[str, list[str]] = {}
    for line in stdout.splitlines():
        key, _, value = line.partition("=")
        parsed.setdefault(key, []).append(value)
    return parsed


def test_human_commit_gets_no_trailer(scratch: Scratch) -> None:
    scratch.commit("human change")
    assert scratch.trailers() == []


def test_unmarked_agent_commit_is_attributed_for_one_commit(
    scratch: Scratch, tmp_path: Path
) -> None:
    """A resolver that reports a model is proof of a harness session.

    An agent that forgot `mark` must still be attributed (#1564); the
    borrowed models apply to exactly one commit and are never persisted.
    """
    session = tmp_path / "session.jsonl"
    _commit_at(scratch, int(time.time()) - 600)
    _write_session(session, [("assistant", "unmarked-model", int(time.time()) - 60)])
    scratch.commit("forgot to mark", PI_SESSION_FILE=str(session))
    assert scratch.trailers() == ["unmarked-model"]
    assert not scratch.marker().exists()
    # The borrowed models must not persist: the next commit made outside
    # the harness session is untouched, because no marker was written.
    scratch.commit("next change")
    assert scratch.trailers() == []


def test_recorded_state_does_not_auto_attribute_a_human_commit(
    scratch: Scratch,
) -> None:
    """Durable recorded state has no session lifecycle: it feeds an explicit
    `mark` but must never stamp a markerless commit hours after a session
    ended (review of #1564)."""
    recorded = scratch.root / ".git" / "ai-current-model"
    # Write through the real recording path so the format cannot drift.
    payload = json.dumps({"to_model": "recorded-model"})
    scratch.script("record-model", stdin=payload)
    assert recorded.exists()
    scratch.commit("human change after the session")
    assert scratch.trailers() == []
    # An explicit mark still accepts the recorded model.
    assert scratch.script("mark").returncode == 0
    scratch.commit("explicitly marked")
    assert scratch.trailers() == ["recorded-model"]


def test_human_commit_stays_unattributed_without_a_session(
    scratch: Scratch,
) -> None:
    """No adapter fires when the harness session file is absent, so a human
    committing outside any harness is untouched by the auto-attribution."""
    unresolved = scratch.script("show")
    assert unresolved.returncode != 0
    scratch.commit("human change 2")
    assert scratch.trailers() == []


def test_marker_adds_every_model_and_is_consumed(scratch: Scratch) -> None:
    # A comma list ends without a newline; the last model must not be dropped.
    marked = scratch.script("mark", AGENTIC_PERF_AI_MODEL="model-a, model-b")
    assert marked.returncode == 0, marked.stderr
    scratch.commit("ai change")
    assert scratch.trailers() == ["model-a", "model-b"]
    assert not scratch.marker().exists()
    scratch.commit("next change")
    assert scratch.trailers() == []


def test_stale_marker_is_ignored(scratch: Scratch) -> None:
    old = int(time.time()) - 7200
    scratch.marker().write_text(f"created={old}\nsource=env\nmodel=model-a\n")
    scratch.commit("late change")
    assert scratch.trailers() == []


def test_malformed_marker_is_ignored(scratch: Scratch) -> None:
    scratch.marker().write_text("model=model-a\n")
    scratch.commit("odd change")
    assert scratch.trailers() == []


@pytest.mark.parametrize("value", ["<model>", "Placeholder", "<your-model-identity>"])
def test_placeholder_model_is_rejected(scratch: Scratch, value: str) -> None:
    result = scratch.script("mark", AGENTIC_PERF_AI_MODEL=value)
    assert result.returncode != 0
    assert not scratch.marker().exists()


def test_unresolved_model_fails_with_guidance(scratch: Scratch) -> None:
    result = scratch.script("mark")
    assert result.returncode == 1
    assert "AGENTIC_PERF_AI_MODEL" in result.stderr
    assert "Do not guess" in result.stderr
    assert not scratch.marker().exists()


def test_unknown_subcommand_prints_usage(scratch: Scratch) -> None:
    result = scratch.script("bogus")
    assert result.returncode == 2
    assert "Usage:" in result.stderr


def _write_session(
    path: Path, rows: list[tuple[str, str, int] | tuple[str, str, int, dict]]
) -> None:
    lines = ["not json at all"]
    for role, model, timestamp_s, *extra in rows:
        message: dict[str, object] = {"role": role, "timestamp": timestamp_s * 1000}
        if model:
            message["model"] = model
        if extra:
            message.update(extra[0])
        lines.append(json.dumps({"type": "message", "message": message}))
    lines.append(json.dumps({"type": "model_change", "modelId": "ignored"}))
    path.write_text("\n".join(lines) + "\n")


def _commit_at(scratch: Scratch, when: int) -> None:
    stamp = f"{when} +0000"
    scratch.commit("anchor", GIT_COMMITTER_DATE=stamp, GIT_AUTHOR_DATE=stamp)


def test_pi_session_lists_models_since_previous_commit(
    scratch: Scratch, tmp_path: Path
) -> None:
    anchor = int(time.time()) - 600
    _commit_at(scratch, anchor)
    session = tmp_path / "session.jsonl"
    _write_session(
        session,
        [
            ("assistant", "before-model", anchor - 100),
            ("assistant", "model-one", anchor + 10),
            ("toolResult", "", anchor + 11),
            ("assistant", "model-two", anchor + 20),
            ("assistant", "model-one", anchor + 30),
        ],
    )
    result = scratch.script("show", PI_SESSION_FILE=str(session))
    assert result.returncode == 0, result.stderr
    parsed = _parse(result.stdout)
    assert parsed["source"] == ["pi-session"]
    assert parsed["model"] == ["model-one", "model-two"]


def test_pi_session_always_includes_the_latest_model(
    scratch: Scratch, tmp_path: Path
) -> None:
    anchor = int(time.time()) - 600
    _commit_at(scratch, anchor)
    session = tmp_path / "session.jsonl"
    _write_session(
        session,
        [
            ("assistant", "older-model", anchor - 200),
            ("assistant", "latest-model", anchor - 100),
        ],
    )
    result = scratch.script("show", PI_SESSION_FILE=str(session))
    assert _parse(result.stdout)["model"] == ["latest-model"]


def test_pi_session_feeds_the_commit_trailer(scratch: Scratch, tmp_path: Path) -> None:
    anchor = int(time.time()) - 600
    _commit_at(scratch, anchor)
    session = tmp_path / "session.jsonl"
    _write_session(session, [("assistant", "routed-model", anchor + 5)])
    assert scratch.script("mark", PI_SESSION_FILE=str(session)).returncode == 0
    scratch.commit("routed change")
    assert scratch.trailers() == ["routed-model"]


def test_explicit_model_overrides_the_session(scratch: Scratch, tmp_path: Path) -> None:
    session = tmp_path / "session.jsonl"
    _write_session(session, [("assistant", "from-session", int(time.time()))])
    result = scratch.script(
        "show", PI_SESSION_FILE=str(session), AGENTIC_PERF_AI_MODEL="from-developer"
    )
    parsed = _parse(result.stdout)
    assert parsed["source"] == ["env"]
    assert parsed["model"] == ["from-developer"]


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"hook_event_name": "SessionStart", "model": "model-start"}, "model-start"),
        (
            {"hook_event_name": "PostModelSwitch", "to_model": "model-switch"},
            "model-switch",
        ),
        ({"model": {"id": "model-status", "display_name": "Status"}}, "model-status"),
        ({"hook_event_name": "PreToolUse", "model": "model-codex"}, "model-codex"),
    ],
)
def test_record_model_reads_documented_hook_payloads(
    scratch: Scratch, payload: dict[str, object], expected: str
) -> None:
    recorded = scratch.script("record-model", stdin=json.dumps(payload))
    assert recorded.returncode == 0
    assert recorded.stdout == ""
    shown = _parse(scratch.script("show").stdout)
    assert shown["source"] == ["hook-recorded"]
    assert shown["model"] == [expected]


def test_record_model_follows_a_model_change(scratch: Scratch) -> None:
    scratch.script("record-model", stdin=json.dumps({"model": "first-model"}))
    scratch.script("record-model", stdin=json.dumps({"to_model": "second-model"}))
    assert _parse(scratch.script("show").stdout)["model"] == ["second-model"]


@pytest.mark.parametrize(
    "payload", ["{not json", "[]", '{"model": "<placeholder>"}', '{"other": 1}']
)
def test_record_model_never_fails_a_hook(scratch: Scratch, payload: str) -> None:
    result = scratch.script("record-model", stdin=payload)
    assert result.returncode == 0
    assert result.stdout == ""
    assert scratch.script("show").returncode == 1


def test_amend_does_not_duplicate_trailers(scratch: Scratch) -> None:
    scratch.script("mark", AGENTIC_PERF_AI_MODEL="model-a")
    scratch.commit("ai change")
    scratch.script("mark", AGENTIC_PERF_AI_MODEL="model-a")
    amended = scratch.git("commit", "-q", "--amend", "--no-edit", "--allow-empty")
    assert amended.returncode == 0, amended.stderr
    assert scratch.trailers() == ["model-a"]


def test_marker_is_per_worktree(scratch: Scratch, tmp_path: Path) -> None:
    other = tmp_path / "other"
    added = scratch.git("worktree", "add", "-q", "-b", "side", str(other))
    assert added.returncode == 0, added.stderr
    assert (
        scratch.script("mark", cwd=other, AGENTIC_PERF_AI_MODEL="side-model").returncode
        == 0
    )
    assert scratch.marker(other) != scratch.marker()
    scratch.commit("main change")
    assert scratch.trailers() == []
    result = scratch.git("commit", "-q", "--allow-empty", "-m", "side", cwd=other)
    assert result.returncode == 0, result.stderr
    assert scratch.trailers(cwd=other) == ["side-model"]


def test_commit_msg_rejects_placeholder_trailer(scratch: Scratch) -> None:
    bad = scratch.git(
        "commit", "-q", "--allow-empty", "-m", "x\n\nAI-assisted-by: <model name>"
    )
    assert bad.returncode != 0
    assert "placeholder" in bad.stderr

    good = scratch.git(
        "commit", "-q", "--allow-empty", "-m", "x\n\nAI-assisted-by: model-a"
    )
    assert good.returncode == 0, good.stderr


# --- adapter contract -------------------------------------------------------

SHIPPED_ADAPTERS = sorted((REPO / "scripts" / "ai-attribution.d").glob("*"))


def _adapter(directory: Path, name: str, body: str, *, executable: bool = True) -> Path:
    directory.mkdir(exist_ok=True)
    path = directory / name
    path.write_text(f"#!/usr/bin/env bash\n{body}\n")
    path.chmod(0o755 if executable else 0o644)
    return path


@pytest.mark.parametrize("adapter", SHIPPED_ADAPTERS, ids=lambda p: p.name)
def test_shipped_adapters_follow_the_contract(scratch: Scratch, adapter: Path) -> None:
    assert os.access(adapter, os.X_OK)
    # Outside its own harness an adapter must say "not applicable" (exit 3).
    result = subprocess.run(
        [str(adapter), "0"],
        cwd=scratch.root,
        env=_env(scratch.home),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 3, result.stderr
    assert result.stdout == ""


def test_adapter_directory_is_searched_before_the_repository(
    scratch: Scratch, tmp_path: Path
) -> None:
    ext = tmp_path / "ext"
    _adapter(ext, "05-custom", "echo custom-model")
    session = tmp_path / "session.jsonl"
    _write_session(session, [("assistant", "pi-model", int(time.time()))])
    result = scratch.script(
        "show", AGENTIC_PERF_AI_ADAPTERS=str(ext), PI_SESSION_FILE=str(session)
    )
    parsed = _parse(result.stdout)
    assert parsed["source"] == ["custom"]
    assert parsed["model"] == ["custom-model"]


def test_earlier_adapter_directories_win(scratch: Scratch, tmp_path: Path) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    _adapter(first, "99-late", "echo from-first")
    _adapter(second, "01-early", "echo from-second")
    result = scratch.script("show", AGENTIC_PERF_AI_ADAPTERS=f"{first}:{second}")
    assert _parse(result.stdout)["model"] == ["from-first"]


def test_not_applicable_adapter_falls_through(scratch: Scratch, tmp_path: Path) -> None:
    ext = tmp_path / "ext"
    _adapter(ext, "05-skip", "exit 3")
    session = tmp_path / "session.jsonl"
    _write_session(session, [("assistant", "pi-model", int(time.time()))])
    result = scratch.script(
        "show", AGENTIC_PERF_AI_ADAPTERS=str(ext), PI_SESSION_FILE=str(session)
    )
    assert _parse(result.stdout)["model"] == ["pi-model"]


def test_failing_adapter_fails_closed(scratch: Scratch, tmp_path: Path) -> None:
    # Falling through to a weaker source could record a stale model.
    ext = tmp_path / "ext"
    _adapter(ext, "05-broken", "exit 1")
    session = tmp_path / "session.jsonl"
    _write_session(session, [("assistant", "pi-model", int(time.time()))])
    result = scratch.script(
        "show", AGENTIC_PERF_AI_ADAPTERS=str(ext), PI_SESSION_FILE=str(session)
    )
    assert result.returncode == 1
    assert "05-broken failed (exit 1)" in result.stderr
    assert "pi-model" not in result.stdout


def test_adapter_reporting_no_model_fails(scratch: Scratch, tmp_path: Path) -> None:
    ext = tmp_path / "ext"
    _adapter(ext, "05-empty", "exit 0")
    result = scratch.script("show", AGENTIC_PERF_AI_ADAPTERS=str(ext))
    assert result.returncode == 1
    assert "reported no model" in result.stderr


def test_adapter_output_is_validated(scratch: Scratch, tmp_path: Path) -> None:
    ext = tmp_path / "ext"
    _adapter(ext, "05-bad", "echo '<model>'")
    result = scratch.script("mark", AGENTIC_PERF_AI_ADAPTERS=str(ext))
    assert result.returncode != 0
    assert "placeholder" in result.stderr
    assert not scratch.marker().exists()


def test_non_executable_and_readme_files_are_ignored(
    scratch: Scratch, tmp_path: Path
) -> None:
    ext = tmp_path / "ext"
    _adapter(ext, "05-notrun", "echo ignored-a", executable=False)
    _adapter(ext, "README.sh", "echo ignored-b")
    _adapter(ext, "10-backup~", "echo ignored-c")
    result = scratch.script("show", AGENTIC_PERF_AI_ADAPTERS=str(ext))
    assert result.returncode == 1
    assert "ignored" not in result.stdout


def test_adapter_cannot_consume_the_discovery_input(
    scratch: Scratch, tmp_path: Path
) -> None:
    ext = tmp_path / "ext"
    _adapter(ext, "05-greedy", "cat > /dev/null; exit 3")
    _adapter(ext, "06-after", "echo reached-model")
    result = scratch.script("show", AGENTIC_PERF_AI_ADAPTERS=str(ext))
    assert _parse(result.stdout)["model"] == ["reached-model"]


def test_adapters_receive_the_window_start(scratch: Scratch, tmp_path: Path) -> None:
    anchor = int(time.time()) - 600
    _commit_at(scratch, anchor)
    ext = tmp_path / "ext"
    _adapter(ext, "05-echo", 'echo "start-$1"')
    result = scratch.script("show", AGENTIC_PERF_AI_ADAPTERS=str(ext))
    assert _parse(result.stdout)["model"] == [f"start-{anchor}"]


def test_window_is_capped_by_the_configured_hours(
    scratch: Scratch, tmp_path: Path
) -> None:
    _commit_at(scratch, int(time.time()) - 7200)
    ext = tmp_path / "ext"
    _adapter(ext, "05-echo", 'echo "start-$1"')
    result = scratch.script(
        "show", AGENTIC_PERF_AI_ADAPTERS=str(ext), AGENTIC_PERF_AI_WINDOW_HOURS="1"
    )
    start = int(_parse(result.stdout)["model"][0].removeprefix("start-"))
    assert abs(start - (int(time.time()) - 3600)) < 30


def test_explicit_model_beats_every_adapter(scratch: Scratch, tmp_path: Path) -> None:
    ext = tmp_path / "ext"
    _adapter(ext, "05-custom", "echo custom-model")
    result = scratch.script(
        "show", AGENTIC_PERF_AI_ADAPTERS=str(ext), AGENTIC_PERF_AI_MODEL="chosen"
    )
    parsed = _parse(result.stdout)
    assert parsed["source"] == ["env"]
    assert parsed["model"] == ["chosen"]


def test_record_model_payload_fields_are_configurable(scratch: Scratch) -> None:
    payload = json.dumps({"info": {"llm": {"name": "nested-model"}}})
    scratch.script("record-model", stdin=payload)
    assert scratch.script("show").returncode == 1

    fields = "info.llm.name"
    recorded = scratch.script(
        "record-model", stdin=payload, AGENTIC_PERF_AI_PAYLOAD_FIELDS=fields
    )
    assert recorded.returncode == 0
    assert _parse(scratch.script("show").stdout)["model"] == ["nested-model"]


def test_pi_session_ignores_router_pseudo_records(
    scratch: Scratch, tmp_path: Path
) -> None:
    # Pi writes a synthetic assistant record when the router aborts a request.
    # Its model field is the router label, which is not a model identity.
    anchor = int(time.time()) - 600
    _commit_at(scratch, anchor)
    session = tmp_path / "session.jsonl"
    pseudo = {"provider": "router", "api": "pi-virtual", "stopReason": "aborted"}
    _write_session(
        session,
        [
            ("assistant", "real-model", anchor + 5),
            ("assistant", "anthropic", anchor + 10, pseudo),
        ],
    )
    result = scratch.script("show", PI_SESSION_FILE=str(session))
    assert _parse(result.stdout)["model"] == ["real-model"]


# --- shipped harness hook configuration ------------------------------------

HARNESS_HOOKS = [
    (
        ".claude/settings.json",
        "SessionStart",
        {"hook_event_name": "SessionStart", "model": "claude-start"},
        "claude-start",
    ),
    (
        ".claude/settings.json",
        "PostModelSwitch",
        {"hook_event_name": "PostModelSwitch", "to_model": "claude-switch"},
        "claude-switch",
    ),
    (
        ".codex/hooks.json",
        "PreModelRequest",
        {"hook_event_name": "PreModelRequest", "model": "codex-model"},
        "codex-model",
    ),
]


def _hook_commands(config_path: str, event: str) -> list[str]:
    config = json.loads((REPO / config_path).read_text())
    groups = config["hooks"][event]
    return [
        handler["command"]
        for group in groups
        for handler in group["hooks"]
        if handler["type"] == "command"
    ]


def test_shipped_hook_configs_only_use_documented_events() -> None:
    claude = json.loads((REPO / ".claude/settings.json").read_text())["hooks"]
    codex = json.loads((REPO / ".codex/hooks.json").read_text())["hooks"]
    assert set(claude) == {"SessionStart", "PostModelSwitch"}
    assert set(codex) == {"PreModelRequest"}


@pytest.mark.parametrize(
    ("config", "event", "payload", "expected"),
    HARNESS_HOOKS,
    ids=[f"{c}:{e}" for c, e, _, _ in HARNESS_HOOKS],
)
def test_shipped_hook_command_records_the_model(
    scratch: Scratch,
    config: str,
    event: str,
    payload: dict[str, str],
    expected: str,
) -> None:
    nested = scratch.root / "src" / "deep"
    nested.mkdir(parents=True)
    commands = _hook_commands(config, event)
    assert len(commands) == 1
    # Run from a subdirectory: the command must locate the repo root itself.
    ran = subprocess.run(
        ["bash", "-c", commands[0]],
        cwd=nested,
        env=_env(scratch.home),
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=False,
    )
    assert ran.returncode == 0, ran.stderr
    assert ran.stdout == ""
    shown = _parse(scratch.script("show").stdout)
    assert shown["source"] == ["hook-recorded"]
    assert shown["model"] == [expected]


@pytest.mark.parametrize(
    ("config", "event"),
    [(c, e) for c, e, _, _ in HARNESS_HOOKS],
)
def test_shipped_hook_command_never_fails_the_harness(
    tmp_path: Path, config: str, event: str
) -> None:
    outside = tmp_path / "not-a-repo"
    outside.mkdir()
    ran = subprocess.run(
        ["bash", "-c", _hook_commands(config, event)[0]],
        cwd=outside,
        env=_env(tmp_path),
        input=json.dumps({"model": "anything"}),
        capture_output=True,
        text=True,
        check=False,
    )
    assert ran.returncode == 0
    assert ran.stdout == ""


# --- PR attribution --------------------------------------------------------


def _commit_with_trailers(scratch: Scratch, *models: str) -> None:
    trailers = "".join(f"\nAI-assisted-by: {m}" for m in models)
    scratch.commit(f"change{trailers and chr(10)}{trailers}")


def test_pr_lists_distinct_values_oldest_first(scratch: Scratch) -> None:
    base = scratch.git("rev-parse", "HEAD").stdout.strip()
    _commit_with_trailers(scratch, "model-a", "model-b")
    _commit_with_trailers(scratch, "model-b")
    scratch.commit("a human change")
    _commit_with_trailers(scratch, "model-c")
    result = scratch.script("pr", base)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "AI-assisted-by: model-a",
        "AI-assisted-by: model-b",
        "AI-assisted-by: model-c",
    ]
    assert "3 of 4 commits" in result.stderr


def test_pr_without_attribution_prints_nothing(scratch: Scratch) -> None:
    base = scratch.git("rev-parse", "HEAD").stdout.strip()
    scratch.commit("human change")
    result = scratch.script("pr", base)
    assert result.returncode == 0
    assert result.stdout == ""
    assert "0 of 1 commits" in result.stderr


def test_pr_with_no_commits_reports_zero(scratch: Scratch) -> None:
    base = scratch.git("rev-parse", "HEAD").stdout.strip()
    result = scratch.script("pr", base)
    assert result.returncode == 0
    assert result.stdout == ""
    assert "0 of 0 commits" in result.stderr


def test_pr_rejects_an_unknown_base(scratch: Scratch) -> None:
    result = scratch.script("pr", "no-such-ref")
    assert result.returncode == 2
    assert "unknown base ref" in result.stderr


# --- regressions found in review -------------------------------------------


def _hook_message(scratch: Scratch, message: str) -> subprocess.CompletedProcess[str]:
    return scratch.git("commit", "-q", "--allow-empty", "-m", message)


def test_every_trailer_is_checked_not_only_the_first(scratch: Scratch) -> None:
    result = _hook_message(
        scratch, "x\n\nAI-assisted-by: real-model\nAI-assisted-by: <placeholder>"
    )
    assert result.returncode != 0
    assert "placeholder" in result.stderr


def test_prose_in_the_body_is_not_mistaken_for_a_trailer(scratch: Scratch) -> None:
    body = "subject\n\nThe hook rejects lines like\nAI-assisted-by: <model> in a body.\n\nMore."
    assert _hook_message(scratch, body).returncode == 0


@pytest.mark.parametrize(
    "value", ["", "   ", "a" * 257, "bad\x1b[31mvalue", "two\nlines", "tab\tvalue"]
)
def test_validate_rejects_unusable_values(scratch: Scratch, value: str) -> None:
    result = scratch.script("validate", value)
    assert result.returncode == 1
    assert "rejected AI-assisted-by value" in result.stderr
    assert "\x1b" not in result.stderr  # the value is shown escaped


def test_validate_accepts_real_identities_and_needs_an_argument(
    scratch: Scratch,
) -> None:
    ok = scratch.script("validate", "claude-sonnet-5-5", "rits/meta/Some-Model-8B")
    assert ok.returncode == 0
    assert scratch.script("validate").returncode == 2


def test_a_newline_in_a_hook_payload_cannot_inject_a_second_model(
    scratch: Scratch,
) -> None:
    payload = json.dumps({"model": "real\nmodel=injected"})
    scratch.script("record-model", stdin=payload)
    assert not (scratch.root / ".git" / "ai-current-model").exists()
    assert scratch.script("show").returncode == 1


def test_control_characters_in_the_environment_value_are_rejected(
    scratch: Scratch,
) -> None:
    result = scratch.script("mark", AGENTIC_PERF_AI_MODEL="ok\x1b[2Jmodel")
    assert result.returncode != 0
    assert not scratch.marker().exists()


def test_pi_adapter_skips_models_with_control_characters_and_odd_records(
    scratch: Scratch, tmp_path: Path
) -> None:
    anchor = int(time.time()) - 600
    _commit_at(scratch, anchor)
    session = tmp_path / "session.jsonl"
    lines = [
        "[]",
        "null",
        '"just a string"',
        json.dumps({"type": "message", "message": "not an object"}),
        json.dumps({"type": "message", "message": {"role": "assistant", "model": 7}}),
        json.dumps(
            {
                "type": "message",
                "message": {
                    "role": "assistant",
                    "model": "evil\x1b[31m",
                    "timestamp": (anchor + 5) * 1000,
                },
            }
        ),
        json.dumps(
            {
                "type": "message",
                "message": {
                    "role": "assistant",
                    "model": "good-model",
                    "timestamp": (anchor + 6) * 1000,
                },
            }
        ),
    ]
    session.write_text("\n".join(lines) + "\n")
    result = scratch.script("show", PI_SESSION_FILE=str(session))
    assert result.returncode == 0, result.stderr
    assert _parse(result.stdout)["model"] == ["good-model"]


def _recorded(scratch: Scratch, age: int, model: str = "old-model") -> None:
    stamp = int(time.time()) - age
    (scratch.root / ".git" / "ai-current-model").write_text(
        f"recorded={stamp}\nmodel={model}\n"
    )


def test_a_recorded_model_expires(scratch: Scratch) -> None:
    _recorded(scratch, age=3600)
    assert _parse(scratch.script("show").stdout)["model"] == ["old-model"]
    _recorded(scratch, age=50 * 3600)
    result = scratch.script("show")
    assert result.returncode == 1
    assert "Ask the developer" in result.stderr


def test_the_recorded_model_lifetime_is_configurable(scratch: Scratch) -> None:
    _recorded(scratch, age=600)
    assert scratch.script("show", AGENTIC_PERF_AI_RECORDED_TTL="60").returncode == 1
    assert scratch.script("show", AGENTIC_PERF_AI_RECORDED_TTL="nope").returncode == 0


def test_a_recorded_model_without_a_timestamp_is_ignored(scratch: Scratch) -> None:
    (scratch.root / ".git" / "ai-current-model").write_text("model=old-model\n")
    assert scratch.script("show").returncode == 1


def test_record_model_outside_a_repository_is_silent_and_succeeds(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "plain"
    outside.mkdir()
    result = subprocess.run(
        [str(SCRIPT), "record-model"],
        cwd=outside,
        env=_env(tmp_path),
        input='{"model": "x"}',
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert result.stdout == "" and result.stderr == ""


@pytest.mark.parametrize(
    "name", ["AGENTIC_PERF_AI_MARKER_TTL", "AGENTIC_PERF_AI_WINDOW_HOURS"]
)
def test_a_bad_number_in_the_environment_never_breaks_a_commit(
    scratch: Scratch, name: str
) -> None:
    assert scratch.script("mark", AGENTIC_PERF_AI_MODEL="model-a").returncode == 0
    result = scratch.git("commit", "-q", "--allow-empty", "-m", "x", **{name: "1h"})
    assert result.returncode == 0
    assert result.stderr == ""
    assert scratch.trailers() == ["model-a"]


def test_a_bad_window_falls_back_to_the_default(
    scratch: Scratch, tmp_path: Path
) -> None:
    _commit_at(scratch, int(time.time()) - 10 * 3600)  # older than the cap
    ext = tmp_path / "ext"
    _adapter(ext, "05-echo", 'echo "start-$1"')
    result = scratch.script(
        "show", AGENTIC_PERF_AI_ADAPTERS=str(ext), AGENTIC_PERF_AI_WINDOW_HOURS="1.5"
    )
    assert result.returncode == 0, result.stderr
    start = int(_parse(result.stdout)["model"][0].removeprefix("start-"))
    assert abs(start - (int(time.time()) - 6 * 3600)) < 30  # the 6 hour default


def test_a_clean_cherry_pick_is_never_stamped(scratch: Scratch) -> None:
    scratch.git("checkout", "-q", "-b", "side")
    (scratch.root / "other.txt").write_text("someone else's change\n")
    scratch.git("add", "other.txt")
    scratch.git("commit", "-q", "-m", "someone else's change")
    scratch.git("checkout", "-q", "-")
    scratch.script("mark", AGENTIC_PERF_AI_MODEL="stale-model")
    picked = scratch.git("cherry-pick", "side")
    assert picked.returncode == 0, picked.stderr
    assert scratch.trailers() == []


def test_a_conflicted_cherry_pick_finished_by_hand_is_not_stamped(
    scratch: Scratch,
) -> None:
    (scratch.root / "f").write_text("base\n")
    scratch.git("add", "f")
    scratch.commit("add f")
    scratch.git("checkout", "-q", "-b", "a")
    (scratch.root / "f").write_text("a\n")
    scratch.git("commit", "-q", "-am", "a")
    scratch.git("checkout", "-q", "-")
    (scratch.root / "f").write_text("main\n")
    scratch.git("commit", "-q", "-am", "main")
    scratch.script("mark", AGENTIC_PERF_AI_MODEL="stale-model")
    scratch.git("cherry-pick", "a")  # conflicts
    (scratch.root / "f").write_text("resolved\n")
    scratch.git("add", "f")
    result = scratch.git("commit", "-q", "--no-edit")
    assert result.returncode == 0, result.stderr
    assert scratch.trailers() == []


def test_an_abandoned_interactive_commit_still_aborts(scratch: Scratch) -> None:
    scratch.script("mark", AGENTIC_PERF_AI_MODEL="model-a")
    before = scratch.git("rev-parse", "HEAD").stdout
    result = scratch.git("commit", "--allow-empty", GIT_EDITOR="true")
    assert result.returncode != 0
    assert "empty commit message" in result.stderr
    assert scratch.git("rev-parse", "HEAD").stdout == before
    assert scratch.marker().exists()  # kept for the retry


def test_an_interactive_commit_with_a_real_message_is_attributed(
    scratch: Scratch, tmp_path: Path
) -> None:
    editor = tmp_path / "editor"
    editor.write_text('#!/usr/bin/env bash\nprintf "typed subject\\n" > "$1"\n')
    editor.chmod(0o755)
    scratch.script("mark", AGENTIC_PERF_AI_MODEL="model-a")
    result = scratch.git("commit", "--allow-empty", GIT_EDITOR=str(editor))
    assert result.returncode == 0, result.stderr
    assert scratch.git("log", "-1", "--format=%s").stdout.strip() == "typed subject"
    assert scratch.trailers() == ["model-a"]


def test_hook_commands_print_nothing_outside_a_repository(tmp_path: Path) -> None:
    outside = tmp_path / "plain"
    outside.mkdir()
    for config, event in (
        (".claude/settings.json", "SessionStart"),
        (".codex/hooks.json", "PreModelRequest"),
    ):
        command = json.loads((REPO / config).read_text())["hooks"][event][0]["hooks"][
            0
        ]["command"]
        result = subprocess.run(
            ["bash", "-c", command],
            cwd=outside,
            env=_env(tmp_path),
            input='{"model": "x"}',
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0
        assert result.stdout == "" and result.stderr == "", config
