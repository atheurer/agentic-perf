#!/usr/bin/env python3
"""Deterministic pull request state for the review and landing workflow.

See docs/pr-workflow.md. Needs an authenticated `gh`.

Usage:
  pr-cycle.py state PR [-R OWNER/REPO] [--expect SHA]
      Report the PR and every check that ran on its head commit. Exit 0 only
      when there is at least one check and all are green. A passing summary
      job does not hide a failed one, and a partial check list is INCOMPLETE,
      not green. --expect SHA also requires the PR head to match (a 4 to 40
      digit prefix, any case), for confirming checks belong to what you
      pushed.
  pr-cycle.py backlog [-R OWNER/REPO] [--limit N] [--checks]
      List open PRs smallest first: size, age, author, review and merge state,
      and with --checks the check verdict per PR (ok, FAIL, pend, part, none).
      --limit N caps how many PRs gh fetches (most recently updated first),
      so it is not the N smallest; the fetched list is then sorted smallest
      first.

Exit codes: 0 green or listed, 1 not green, 2 usage or gh failure.
"""

from __future__ import annotations

import calendar
import json
import os
import re
import subprocess
import sys
import time
from typing import Any, NoReturn

GREEN = {"success", "neutral", "skipped"}
SUMMARY = re.compile(r"summary|all checks|required", re.I)
PR_URL = re.compile(r"https?://[^/]+/([^/]+/[^/]+)/pull/")
PR_FIELDS = (
    "number,state,author,baseRefName,headRefOid,reviewDecision,mergeable,"
    "mergeStateStatus,isDraft,changedFiles,additions,deletions,url"
)
LIST_FIELDS = (
    "number,title,author,createdAt,updatedAt,headRefOid,changedFiles,additions,"
    "deletions,isDraft,reviewDecision,mergeStateStatus,url"
)

Row = tuple[str, str, str]  # kind, label, name


def usage() -> NoReturn:
    print((__doc__ or "").strip(), file=sys.stderr)
    sys.exit(2)


def die(message: str) -> NoReturn:
    print(f"pr-cycle: {message}", file=sys.stderr)
    sys.exit(2)


def gh_json(*args: str, failure: str) -> Any:
    """Run gh and parse its JSON output, or exit 2 with ``failure``."""
    try:
        result = subprocess.run(["gh", *args], capture_output=True, check=False)
        if result.returncode != 0:
            die(failure)
        return json.loads(result.stdout)
    except (OSError, ValueError):
        die(failure)


def slug_of(url: str) -> str:
    match = PR_URL.search(url)
    return match.group(1) if match else ""


def checks_for(slug: str, sha: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Check runs and commit statuses for one commit.

    The per-commit record is authoritative: a PR's status rollup does not say
    which commit a check ran on.
    """
    runs = gh_json(
        "api",
        f"repos/{slug}/commits/{sha}/check-runs?per_page=100",
        failure=f"could not read check runs for {sha}",
    )
    statuses = gh_json(
        "api",
        f"repos/{slug}/commits/{sha}/status",
        failure=f"could not read commit statuses for {sha}",
    )
    return runs, statuses


def classify(
    runs: dict[str, Any], statuses: dict[str, Any]
) -> tuple[list[Row], int, int, bool]:
    """Rows of (kind, state, name) for every run and status on one commit."""
    rows: list[Row] = []
    listed = runs.get("check_runs", [])
    for run in listed:
        conclusion = run.get("conclusion")
        if run.get("status") != "completed":
            rows.append(("pending", run.get("status") or "unknown", run["name"]))
        elif conclusion in GREEN:
            rows.append(("green", conclusion, run["name"]))
        elif conclusion == "cancelled":
            rows.append(("cancelled", "cancelled", run["name"]))
        else:
            rows.append(("failed", conclusion or "unknown", run["name"]))
    for item in statuses.get("statuses", []):
        state = item.get("state")
        kind = {"success": "green", "pending": "pending"}.get(state, "failed")
        rows.append((kind, state or "unknown", item.get("context", "status")))
    total = runs.get("total_count", 0)
    return rows, total, len(listed), total > len(listed)


def verdict(rows: list[Row]) -> tuple[str, bool, dict[str, int]]:
    counts = {
        kind: sum(1 for row in rows if row[0] == kind)
        for kind in ("green", "failed", "cancelled", "pending")
    }
    if not rows:
        return "NO CHECKS", False, counts
    if counts["failed"] or counts["cancelled"] or counts["pending"]:
        text = (
            f"NOT GREEN ({counts['failed']} failed, "
            f"{counts['cancelled']} cancelled, {counts['pending']} pending)"
        )
        return text, False, counts
    return f"GREEN ({counts['green']} checks on the head commit)", True, counts


def cmd_state(args: list[str]) -> int:
    pr, repo, expect = "", "", None
    while args:
        arg = args.pop(0)
        if arg == "-R" and args:
            repo = args.pop(0)
        elif arg == "--expect" and args:
            expect = args.pop(0)
        elif arg.startswith("-") or pr:
            usage()
        else:
            pr = arg
    if not pr.isdigit():
        usage()
    # An empty or malformed SHA would silently skip the check it asks for.
    if expect is not None and not re.fullmatch(r"[0-9a-fA-F]{4,40}", expect):
        die("--expect needs a commit SHA (4 to 40 hex digits)")
    repo_args = ["-R", repo] if repo else []
    data = gh_json(
        "pr",
        "view",
        pr,
        *repo_args,
        "--json",
        PR_FIELDS,
        failure=f"could not read PR {pr}",
    )
    slug = slug_of(data["url"])
    if not slug:
        die("could not determine the repository from the PR URL")
    head = data["headRefOid"]
    rows, total, fetched, truncated = classify(*checks_for(slug, head))
    state, ok, counts = verdict(rows)
    author = (data.get("author") or {}).get("login", "?")
    draft = "yes" if data.get("isDraft") else "no"
    print(
        f"PR #{data['number']} [{data['state']}] by {author}: "
        f"{data['baseRefName']} <- {head[:8]} "
        f"(+{data['additions']} -{data['deletions']}, {data['changedFiles']} files)"
    )
    print(
        f"review: {data.get('reviewDecision') or 'none'} | "
        f"mergeable: {data.get('mergeable')} | merge state: "
        f"{data.get('mergeStateStatus')} | draft: {draft}"
    )
    print(f"checks on head {head[:8]} ({len(rows)}):")
    for kind, label, name in sorted(rows, key=lambda r: (r[0] == "green", r[2])):
        print(f"  {label:<12} {name}")
    if truncated:
        remaining = total - fetched
        print(f"warning: only {fetched} of {total} check runs were fetched")
        print(f"verdict: INCOMPLETE ({remaining} more check run(s) not fetched)")
        return 1
    bad = counts["failed"] + counts["cancelled"] + counts["pending"]
    for kind, label, name in rows:
        if kind == "green" and SUMMARY.search(name) and bad:
            print(
                f"warning: '{name}' reports {label} but {bad} other "
                "check(s) are not green"
            )
    if data["state"] != "OPEN":
        print(f"note: the PR is {data['state']}, not open")
    if expect and not head.lower().startswith(expect.lower()):
        print(f"verdict: HEAD MISMATCH (PR head {head[:8]}, expected {expect[:8]})")
        return 1
    print(f"verdict: {state}")
    return 0 if ok else 1


def age_days(stamp: str, now: float) -> int:
    parsed = time.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")
    return int((now - calendar.timegm(parsed)) // 86400)


def check_label(slug: str, pr: dict[str, Any]) -> str:
    rows, _, _, partial = classify(*checks_for(slug, pr["headRefOid"]))
    _, ok, counts = verdict(rows)
    if partial:
        return "part"
    if not rows:
        return "none"
    if ok:
        return "ok"
    return "FAIL" if counts["failed"] or counts["cancelled"] else "pend"


def cmd_backlog(args: list[str]) -> int:
    repo, limit, with_checks = "", "30", False
    while args:
        arg = args.pop(0)
        if arg == "-R" and args:
            repo = args.pop(0)
        elif arg == "--limit" and args:
            limit = args.pop(0)
        elif arg == "--checks":
            with_checks = True
        else:
            usage()
    if not limit.isdigit():
        usage()
    repo_args = ["-R", repo] if repo else []
    listing = gh_json(
        "pr", "list", "--state", "open", "--limit", limit, *repo_args,
        "--json", LIST_FIELDS, failure="could not list pull requests",
    )  # fmt: skip
    now = float(os.environ.get("PR_CYCLE_NOW") or time.time())
    listing.sort(key=lambda p: (p["additions"] + p["deletions"], p["number"]))
    head = (
        f"{'#':>5} {'lines':>6} {'files':>5} {'age':>4} {'upd':>4}  "
        f"{'author':<14} {'review':<17} {'merge':<9}"
    )
    print(head + (f" {'checks':<7}" if with_checks else "") + " title")
    for pr in listing:
        label = f"{pr['number']}" + ("D" if pr.get("isDraft") else "")
        line = (
            f"{label:>5} {pr['additions'] + pr['deletions']:>6} "
            f"{pr['changedFiles']:>5} {age_days(pr['createdAt'], now):>4} "
            f"{age_days(pr['updatedAt'], now):>4}  "
            f"{(pr.get('author') or {}).get('login', '?'):<14} "
            f"{(pr.get('reviewDecision') or 'none'):<17} "
            f"{(pr.get('mergeStateStatus') or '?'):<9}"
        )
        if with_checks:
            line += f" {check_label(slug_of(pr['url']), pr):<7}"
        print(f"{line} {pr['title'][:60]}")
    return 0


def main(argv: list[str]) -> int:
    if not argv:
        usage()
    command, rest = argv[0], argv[1:]
    if command == "state":
        return cmd_state(rest)
    if command == "backlog":
        return cmd_backlog(rest)
    usage()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
