"""Tests for the pr-cycle helper, using a fake ``gh`` that serves canned JSON."""

from __future__ import annotations

import calendar
import json
import os
import subprocess
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = (
    REPO / ".agents" / "skills" / "agentic-perf-pr-cycle" / "scripts" / "pr-cycle.py"
)
HEAD = "abcdef0123456789abcdef0123456789abcdef01"
SLUG = "acme/widgets"

FAKE_GH = """#!/usr/bin/env bash
dir="${FAKE_GH_DIR:?}"
echo "$*" >> "$dir/calls.log"
case "$1 $2" in
    "pr view") cat "$dir/pr-$3.json" || exit 1 ;;
    "pr list") cat "$dir/list.json" || exit 1 ;;
    "api repos/"*)
        sha="$(echo "$2" | sed -E 's|.*/commits/([^/]+)/.*|\\1|')"
        case "$2" in
            */check-runs*) cat "$dir/runs-$sha.json" || exit 1 ;;
            */status) cat "$dir/status-$sha.json" || exit 1 ;;
            *) exit 1 ;;
        esac ;;
    *) exit 1 ;;
esac
"""


class Fake:
    """A directory of canned gh responses plus a PATH that serves them."""

    def __init__(self, root: Path) -> None:
        self.dir = root / "fake"
        self.dir.mkdir()
        gh = root / "bin" / "gh"
        gh.parent.mkdir()
        gh.write_text(FAKE_GH)
        gh.chmod(0o755)
        self.env = {
            "PATH": f"{gh.parent}:{os.environ['PATH']}",
            "FAKE_GH_DIR": str(self.dir),
            "HOME": str(root),
        }

    def put(self, name: str, data: object) -> None:
        (self.dir / name).write_text(json.dumps(data))

    def pr(self, number: int = 7, head: str = HEAD, **extra: object) -> None:
        body = {
            "number": number,
            "state": "OPEN",
            "author": {"login": "dev"},
            "baseRefName": "main",
            "headRefOid": head,
            "reviewDecision": "REVIEW_REQUIRED",
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "BLOCKED",
            "isDraft": False,
            "changedFiles": 3,
            "additions": 10,
            "deletions": 2,
            "url": f"https://github.com/{SLUG}/pull/{number}",
        }
        body.update(extra)
        self.put(f"pr-{number}.json", body)

    def checks(
        self,
        runs: list[tuple[str, str, str | None]],
        *,
        sha: str = HEAD,
        statuses: list[tuple[str, str]] | None = None,
        total: int | None = None,
    ) -> None:
        check_runs = [{"name": n, "status": s, "conclusion": c} for n, s, c in runs]
        self.put(
            f"runs-{sha}.json",
            {"total_count": total or len(check_runs), "check_runs": check_runs},
        )
        self.put(
            f"status-{sha}.json",
            {"statuses": [{"context": c, "state": s} for c, s in (statuses or [])]},
        )

    def calls(self) -> list[str]:
        path = self.dir / "calls.log"
        return path.read_text().splitlines() if path.exists() else []

    def run(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(SCRIPT), *args],
            env={**self.env, **env},
            capture_output=True,
            text=True,
            check=False,
        )


@pytest.fixture
def fake(tmp_path: Path) -> Fake:
    return Fake(tmp_path)


def test_all_green_exits_zero_and_queries_the_head_commit(fake: Fake) -> None:
    fake.pr()
    fake.checks([("lint", "completed", "success"), ("test", "completed", "success")])
    result = fake.run("state", "7")
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""  # no stray errors, e.g. from the cleanup trap
    assert "verdict: GREEN (2 checks on the head commit)" in result.stdout
    assert any(f"commits/{HEAD}/check-runs" in c for c in fake.calls())


def test_failed_cancelled_and_a_passing_summary_is_not_green(fake: Fake) -> None:
    fake.pr()
    fake.checks(
        [
            ("CI Summary", "completed", "success"),
            ("test (3.12)", "completed", "cancelled"),
            ("test (3.13)", "completed", "failure"),
            ("lint", "completed", "success"),
        ]
    )
    result = fake.run("state", "7")
    assert result.returncode == 1
    assert "verdict: NOT GREEN (1 failed, 1 cancelled, 0 pending)" in result.stdout
    assert "'CI Summary' reports success but 2 other check(s)" in result.stdout
    # Problems are listed before the passing checks.
    states = [ln.split()[0] for ln in result.stdout.splitlines() if ln.startswith("  ")]
    assert states == ["cancelled", "failure", "success", "success"]


def test_pending_check_is_not_green(fake: Fake) -> None:
    fake.pr()
    fake.checks([("lint", "completed", "success"), ("test", "in_progress", None)])
    result = fake.run("state", "7")
    assert result.returncode == 1
    assert "NOT GREEN (0 failed, 0 cancelled, 1 pending)" in result.stdout


@pytest.mark.parametrize("conclusion", ["neutral", "skipped"])
def test_neutral_and_skipped_count_as_green(fake: Fake, conclusion: str) -> None:
    fake.pr()
    fake.checks([("lint", "completed", "success"), ("opt", "completed", conclusion)])
    assert fake.run("state", "7").returncode == 0


def test_no_checks_is_not_green(fake: Fake) -> None:
    fake.pr()
    fake.checks([])
    result = fake.run("state", "7")
    assert result.returncode == 1
    assert "verdict: NO CHECKS" in result.stdout


def test_failing_commit_status_is_not_green(fake: Fake) -> None:
    fake.pr()
    fake.checks(
        [("lint", "completed", "success")], statuses=[("ci/external", "failure")]
    )
    result = fake.run("state", "7")
    assert result.returncode == 1
    assert "ci/external" in result.stdout


def test_expected_head_must_match(fake: Fake) -> None:
    fake.pr()
    fake.checks([("lint", "completed", "success")])
    assert fake.run("state", "7", "--expect", HEAD[:8]).returncode == 0
    stale = fake.run("state", "7", "--expect", "deadbeef")
    assert stale.returncode == 1
    assert "HEAD MISMATCH" in stale.stdout
    assert "verdict: GREEN" not in stale.stdout


def test_checks_are_read_from_the_pr_head_not_another_commit(fake: Fake) -> None:
    other = "0" * 40
    fake.pr()
    fake.checks([("lint", "completed", "failure")])
    fake.checks([("lint", "completed", "success")], sha=other)
    assert fake.run("state", "7").returncode == 1


def test_a_partial_check_list_is_incomplete_not_green(fake: Fake) -> None:
    fake.pr()
    fake.checks([("lint", "completed", "success")], total=250)
    result = fake.run("state", "7")
    assert result.returncode == 1
    assert "only 1 of 250 check runs were fetched" in result.stdout
    assert "verdict: INCOMPLETE" in result.stdout
    assert "GREEN" not in result.stdout


def test_backlog_marks_a_partial_check_list(fake: Fake) -> None:
    _listing(fake)
    fake.checks([("lint", "completed", "success")], sha=f"{1:040d}", total=250)
    fake.checks([("lint", "completed", "success")], sha=f"{2:040d}")
    fake.checks([("lint", "completed", "success")], sha=f"{3:040d}")
    result = fake.run("backlog", "--checks")
    verdicts = {r.split()[0]: r.split()[8] for r in result.stdout.splitlines()[1:]}
    assert verdicts["1"] == "part"


def test_closed_pr_is_noted(fake: Fake) -> None:
    fake.pr(state="MERGED")
    fake.checks([("lint", "completed", "success")])
    assert "note: the PR is MERGED, not open" in fake.run("state", "7").stdout


def test_repository_flag_is_passed_to_gh(fake: Fake) -> None:
    fake.pr()
    fake.checks([("lint", "completed", "success")])
    fake.run("state", "7", "-R", SLUG)
    assert any(c.startswith("pr view 7") and f"-R {SLUG}" in c for c in fake.calls())


@pytest.mark.parametrize("args", [(), ("state",), ("state", "abc"), ("bogus",)])
def test_bad_usage_exits_two(fake: Fake, args: tuple[str, ...]) -> None:
    result = fake.run(*args)
    assert result.returncode == 2
    assert "Usage:" in result.stderr


def test_gh_failure_exits_two(fake: Fake) -> None:
    result = fake.run("state", "99")
    assert result.returncode == 2
    assert "could not read PR 99" in result.stderr


def _listing(fake: Fake) -> None:
    def entry(number: int, lines: int, **extra: object) -> dict[str, object]:
        base: dict[str, object] = {
            "number": number,
            "title": f"PR {number}",
            "author": {"login": f"user{number}"},
            "createdAt": "2026-11-01T00:00:00Z",
            "updatedAt": "2026-11-09T00:00:00Z",
            "headRefOid": f"{number:040d}",
            "changedFiles": 2,
            "additions": lines,
            "deletions": 0,
            "isDraft": False,
            "reviewDecision": "REVIEW_REQUIRED",
            "mergeStateStatus": "BLOCKED",
            "url": f"https://github.com/{SLUG}/pull/{number}",
        }
        base.update(extra)
        return base

    fake.put("list.json", [entry(3, 900), entry(1, 10), entry(2, 50, isDraft=True)])


def test_backlog_lists_smallest_first_with_ages(fake: Fake) -> None:
    _listing(fake)
    now = str(calendar.timegm(time.strptime("2026-11-11", "%Y-%m-%d")))
    result = fake.run("backlog", PR_CYCLE_NOW=now)
    assert result.returncode == 0, result.stderr
    rows = result.stdout.splitlines()[1:]
    assert [row.split()[0] for row in rows] == ["1", "2D", "3"]
    assert rows[0].split()[3:5] == ["10", "2"]  # age and days since update
    assert "checks" not in result.stdout.splitlines()[0]


def test_backlog_checks_column_uses_each_prs_head(fake: Fake) -> None:
    _listing(fake)
    fake.checks([("lint", "completed", "success")], sha=f"{1:040d}")
    fake.checks([("lint", "completed", "failure")], sha=f"{2:040d}")
    fake.checks([], sha=f"{3:040d}")
    result = fake.run("backlog", "--checks", PR_CYCLE_NOW="1793000000")
    assert result.returncode == 0, result.stderr
    verdicts = {r.split()[0]: r.split()[8] for r in result.stdout.splitlines()[1:]}
    assert verdicts == {"1": "ok", "2D": "FAIL", "3": "none"}


def test_backlog_passes_limit_and_repository(fake: Fake) -> None:
    _listing(fake)
    fake.run("backlog", "--limit", "5", "-R", SLUG)
    assert any(
        c.startswith("pr list") and "--limit 5" in c and f"-R {SLUG}" in c
        for c in fake.calls()
    )


def test_backlog_rejects_a_bad_limit(fake: Fake) -> None:
    assert fake.run("backlog", "--limit", "many").returncode == 2


@pytest.mark.parametrize(
    "args",
    [
        ("state", "7", "8"),
        ("state", "7", "--expect", ""),
        ("state", "7", "--expect", "not-hex"),
        ("state", "7", "--expect"),
        ("state", "7", "-R"),
        ("backlog", "--limit"),
        ("backlog", "-R"),
    ],
)
def test_ambiguous_or_incomplete_arguments_are_rejected(
    fake: Fake, args: tuple[str, ...]
) -> None:
    # Both PRs exist and are green, so accepting a second number would succeed.
    fake.pr()
    fake.pr(number=8)
    fake.checks([("lint", "completed", "success")])
    result = fake.run(*args)
    assert result.returncode == 2, result.stdout
    assert result.stdout == ""


def test_the_expected_sha_is_matched_ignoring_case(fake: Fake) -> None:
    fake.pr()
    fake.checks([("lint", "completed", "success")])
    assert fake.run("state", "7", "--expect", HEAD[:8].upper()).returncode == 0


def test_a_repository_name_with_odd_characters_is_passed_intact(fake: Fake) -> None:
    fake.pr()
    fake.checks([("lint", "completed", "success")])
    fake.run("state", "7", "-R", "acme/we ird*repo")
    assert any("-R acme/we ird*repo" in call for call in fake.calls())


def test_other_github_hosts_work(fake: Fake) -> None:
    fake.pr(url="https://ghe.example.com/acme/widgets/pull/7")
    fake.checks([("lint", "completed", "success")])
    result = fake.run("state", "7")
    assert result.returncode == 0, result.stderr
    assert any("repos/acme/widgets/commits/" in call for call in fake.calls())
