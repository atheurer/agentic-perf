#!/usr/bin/env python3
"""Remind when agent guidance changes to consider whether it could be code.

When prose tells an agent what to do, it is worth asking whether a schema,
test, or guardrail could enforce it instead. This is a soft nudge — it warns
and never blocks — so a trivial edit gets the same cheap reminder and the
author decides.

Usage:
  scripts/guidance-check.py [--staged | --worktree | --base REF | --all]
                            [--strict] [--verbose] [--max N]
    --staged     staged changes (default; what the commit hook runs)
    --worktree   staged, unstaged, and untracked changes, while developing
    --base REF   changes in REF...HEAD, before opening a PR
    --all        every guidance file as it is now (shows nothing; for symmetry)
    --strict     exit 1 when there are findings
    --verbose    also say when nothing was found
    --max N      files to list (default 10)

It looks at agent context files — AGENTS.md, CONTRIBUTING.md, docs/*.md,
agents/*/prompts.py and prompts/*.md, skills/**/*.md, .agents/skills/**/*.md,
and providers/skills/*.py — that gained lines in the change. A file that only
lost lines, or a new file outside those paths, is not reported. Mark a
deliberate exception with `guidance-ok: <reason>` in the commit message.

Exit codes: 0 (findings are warnings), 1 findings with --strict, 2 usage.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import gitdiff

GUIDANCE_OK = re.compile(r"^\s*guidance-ok:\s*(\S.*)$", re.I | re.M)
CANDIDATES = (
    "AGENTS.md",
    "CONTRIBUTING.md",
    "docs/*.md",
    "agents/*/prompts.py",
    "agents/*/prompts/*.md",
    "skills/**/*.md",
    ".agents/skills/**/*.md",
    "providers/skills/*.py",
)


def usage() -> None:
    print((__doc__ or "").strip(), file=sys.stderr)
    sys.exit(2)


def parse_args(argv: list[str]) -> tuple[str, str, bool, bool, int, str]:
    mode, base, strict, verbose, limit, message_file = (
        "staged",
        "",
        False,
        False,
        10,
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
    """The `GUIDANCE_OK` reason, given on its own line in the message being committed.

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
    match = GUIDANCE_OK.search(text)
    return match.group(1).strip() if match else None


def main(argv: list[str]) -> int:
    mode, base, strict, verbose, limit, message_file = parse_args(argv)
    try:
        os.chdir(gitdiff.toplevel())
        if mode == "base" and not gitdiff.has_commit(base):
            print(f"guidance-check: unknown base ref: {base}", file=sys.stderr)
            return 2
        if mode == "all":
            if verbose:
                print("guidance-check: --all shows no guidance changes to review")
            return 0
        files = gitdiff.changes(mode, base, pathspecs=CANDIDATES)
    except gitdiff.GitError as error:
        print(f"guidance-check: {error}", file=sys.stderr)
        return 2

    # Only files that gained lines — a file that only lost lines or was
    # deleted is not a new instruction to review.
    changed = {p: f for p, f in files.items() if f.added}
    # Also consider added lines that are not yet tracked as removed (already filtered).

    if not changed:
        if verbose:
            print("guidance-check: no agent guidance changes")
        return 0

    reason = suppression_reason(message_file)
    if reason:
        if verbose:
            print(f'guidance-check: suppressed by guidance-ok: "{reason}"')
        return 0

    sorted_files = sorted(changed.items())
    shown = sorted_files[:limit]
    print(f"guidance-check: {len(changed)} guidance file(s) changed (reminder)")
    for path, diff in shown:
        added = len(diff.added)
        print(f"  {path}: +{added} line(s) added")
    if len(changed) > limit:
        print(f"  ... {len(changed) - limit} more files")
    print("Is any part an imperative that could be code instead?")
    print("If getting it wrong would waste resources or compromise security,")
    print("prefer a schema, test, or guardrail over prose.")
    print(
        'See docs/agent-context.md "Where does a new rule go?" and '
        'docs/design-rules.md "Scope: core versus modular". '
        "To silence for this commit: add `guidance-ok: <reason>` to the message."
    )
    return 1 if strict else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
