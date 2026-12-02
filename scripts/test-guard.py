#!/usr/bin/env python3
"""Warn when an existing test is changed rather than only expanded.

An agent that changes code and then updates a test to make the change pass may
be adapting the test to buggy code instead of using the test as the signal that
the code is wrong. Adding new tests or new cases is always valid; modifying an
existing test's expectations should mean the intended behavior intentionally
changed, with a reason.

Usage:
  scripts/test-guard.py [--staged | --worktree | --base REF | --all]
                        [--strict] [--verbose] [--max N]
    --staged     staged changes (default; what the commit hook runs)
    --worktree   staged, unstaged, and untracked changes, while developing
    --base REF   changes in REF...HEAD, before opening a PR
    --all        every test file as it is now (shows nothing; for symmetry)
    --strict     exit 1 when there are findings
    --verbose    also say when nothing was found
    --max N      findings to print (default 30)

It looks only at existing test files (tracked `tests/test_*.py` that have
removed lines in the diff). A file that only gains lines — a new file or new
cases appended to an existing file — is not reported. A file with removed lines
is reported with counts and a short excerpt. Mark a deliberate exception with
`test-guard-ok: <reason>` in the commit message (not per line; one file-level
reason covers the commit).

Exit codes: 0 (findings are warnings), 1 findings with --strict, 2 usage.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import gitdiff

GUARD_OK = re.compile(r"^\s*test-guard-ok:\s*(\S.*)$", re.I | re.M)


def usage() -> None:
    print((__doc__ or "").strip(), file=sys.stderr)
    sys.exit(2)


def parse_args(argv: list[str]) -> tuple[str, str, bool, bool, int, str]:
    mode, base, strict, verbose, limit, message_file = (
        "staged",
        "",
        False,
        False,
        30,
        "",
    )
    args = list(argv)
    while args:
        arg = args.pop(0)
        if arg in ("--staged", "--worktree"):
            mode = arg[2:]
        elif arg == "--all":
            mode = "all"
        elif arg == "--base" and args:
            mode, base = "base", args.pop(0)
        elif arg == "--strict":
            strict = True
        elif arg == "--verbose":
            verbose = True
        elif arg == "--message-file" and args:
            message_file = args.pop(0)
        elif arg == "--max" and args and args[0].isdigit():
            limit = int(args.pop(0))
        else:
            usage()
    return mode, base, strict, verbose, limit, message_file


def suppression_reason(message_file: str) -> str | None:
    """The `GUARD_OK` reason, given on its own line in the message being committed.

    Only an explicit message file is trusted. Reading HEAD would consult a commit
    that is not the one being made, so a previous commit's prose could silence
    this one, and before `git commit` the message does not exist yet.
    """
    if not message_file:
        return None
    try:
        text = Path(message_file).read_text(errors="replace")
    except OSError:
        return None
    match = GUARD_OK.search(text)
    return match.group(1).strip() if match else None


def main(argv: list[str]) -> int:
    mode, base, strict, verbose, limit, message_file = parse_args(argv)
    try:
        os.chdir(gitdiff.toplevel())
        if mode == "base" and not gitdiff.has_commit(base):
            print(f"test-guard: unknown base ref: {base}", file=sys.stderr)
            return 2
        if mode == "all":
            if verbose:
                print("test-guard: --all shows no existing test changes to review")
            return 0
        files = gitdiff.changes(mode, base, pathspecs=("tests/test_*.py",))
    except gitdiff.GitError as error:
        print(f"test-guard: {error}", file=sys.stderr)
        return 2

    # Only existing tracked test files that lost lines in this change.
    candidates = {p: f for p, f in files.items() if f.removed}
    # New test files have no prior content; they appear only as untracked with
    # only added lines. They are not in `changes` as tracked, so not here.

    reason = suppression_reason(message_file)

    if not candidates:
        if verbose:
            examined = sum(len(f.added) for f in files.values())
            print(f"test-guard: no existing tests changed ({examined} added lines)")
        return 0

    if reason:
        if verbose:
            print(f'test-guard: suppressed by test-guard-ok: "{reason}"')
        return 0

    findings = sorted(candidates.items())
    shown = findings[:limit]
    print(f"test-guard: {len(candidates)} existing test file(s) changed (warnings)")
    for path, diff in shown:
        removed = len(diff.removed)
        added = len(diff.added)
        # Show a short excerpt of removed lines (what the expected behavior was).
        excerpts = [t.strip()[:80] for t in diff.removed[:3]]
        joined = "; ".join(f'"{e}"' for e in excerpts)
        print(f"  {path}: -{removed} +{added}  e.g. {joined}")
        if len(diff.removed) > 3:
            print(f"      ... {len(diff.removed) - 3} more removed lines")
    if len(findings) > limit:
        print(f"  ... {len(findings) - limit} more files")
    print("Treat the test as the signal first: when a code change breaks a test,")
    print("assume the code is wrong. Only update existing tests when the intended")
    print("behavior intentionally changed; say why in the commit message with")
    print("`test-guard-ok: <reason>` or add new tests instead.")
    if reason is None and candidates:
        print(
            "To silence for this commit: add `test-guard-ok: <reason>` to the message."
        )

    return 1 if strict else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
