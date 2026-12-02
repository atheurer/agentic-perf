#!/usr/bin/env python3
"""Soft check that agent guidance stays small enough to be useful.

AGENTS.md loads into every session and a skill loads on demand, so growth costs
context everywhere. When a change grows one past its budget, this says what
grew, what is largest, and what to do. It warns and never blocks unless
--strict is given.

Usage:
  scripts/context-check.py [--staged | --worktree | --base REF | --all]
                           [--strict] [--verbose]
    --staged     staged changes (default; what the commit hook runs)
    --worktree   staged, unstaged, and untracked changes, while developing
    --base REF   changes in REF...HEAD, before opening a PR
    --all        every budgeted file as it is now, whether or not it changed
    --strict     exit 1 when there are findings
    --verbose    also print each file's size against its budget

Budgets: AGENTS.md 130 lines and 7000 bytes; each .agents/skills/*/SKILL.md 60
lines. A change is reported only when it adds more than it removes (lines or
bytes) in a file that is over budget, so unrelated commits stay quiet.

Exit codes: 0 (findings are warnings), 1 findings with --strict, 2 usage.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import NamedTuple, NoReturn

import gitdiff

AGENTS = "AGENTS.md"
SKILLS_GLOB = ".agents/skills/*/SKILL.md"
ROUTING_TABLE = "## where to look"


class Budget(NamedTuple):
    lines: int
    size: int | None  # bytes; None means unchecked

    @property
    def label(self) -> str:
        kilobytes = f" / {self.size // 1000} KB" if self.size else ""
        return f"{self.lines} lines{kilobytes}"


def budget(name: str) -> Budget | None:
    if name == AGENTS:
        return Budget(130, 7000)
    if name.endswith("/SKILL.md"):
        return Budget(60, None)
    return None


def usage() -> NoReturn:
    print((__doc__ or "").strip(), file=sys.stderr)
    sys.exit(2)


def candidates(mode: str) -> list[str]:
    """The budgeted files as the chosen mode sees them: index, HEAD, or disk."""
    if mode == "staged":
        out = gitdiff.git("ls-files", "--cached", "--", AGENTS, SKILLS_GLOB)
    elif mode == "base":
        out = gitdiff.git(
            "ls-tree", "-r", "--name-only", "HEAD", "--", AGENTS, SKILLS_GLOB
        )
    else:
        names = [AGENTS] if Path(AGENTS).is_file() else []
        names += sorted(str(p) for p in Path(".").glob(SKILLS_GLOB))
        return names
    return sorted(out.splitlines())


def content(name: str, mode: str) -> str:
    if mode == "staged":
        return gitdiff.git("show", f":{name}")
    if mode == "base":
        return gitdiff.git("show", f"HEAD:{name}")
    return Path(name).read_text(errors="replace")


def sections(lines: list[str]) -> list[tuple[str, int, int]]:
    """(heading, first line, last line) for each `## ` section."""
    marks = [(i + 1, text) for i, text in enumerate(lines) if text.startswith("## ")]
    out = []
    for k, (start, title) in enumerate(marks):
        end = marks[k + 1][0] - 1 if k + 1 < len(marks) else len(lines)
        out.append((title, start, end))
    return out


def advice(name: str, mode: str, grew: dict[str, int], biggest: list[str]) -> list[str]:
    out = []
    if name == AGENTS:
        out.append(
            "  It loads into every session, so keep it to rules no tool can check "
            "plus the routing table."
        )
    else:
        out.append(
            "  A skill is a trigger, links into docs/, and one helper; guidance "
            "belongs in docs/."
        )
    if grew:
        ranked = sorted(grew.items(), key=lambda item: -item[1])
        out.append(
            "  This change grew: " + ", ".join(f'"{t}" (+{c})' for t, c in ranked)
        )
    if biggest:
        out.append("  Largest sections you could move: " + ", ".join(biggest))
    if name == AGENTS:
        out += [
            "  Next step: move reference material into the doc that owns the topic "
            "and leave a",
            "  routing row, or drop it if a tool already enforces it. See "
            "docs/agent-context.md,",
            '  "Where does a new rule go?". Prefer moving what you just added.',
        ]
    else:
        out.append(
            "  Next step: move the guidance into the doc that owns it and link to it "
            "from the skill."
        )
    return out


def parse_args(argv: list[str]) -> tuple[str, str, bool, bool]:
    mode, base, strict, verbose = "staged", "", False, False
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
        else:
            usage()
    return mode, base, strict, verbose


def main(argv: list[str]) -> int:
    mode, base, strict, verbose = parse_args(argv)
    try:
        os.chdir(gitdiff.toplevel())
        if mode == "base" and not gitdiff.has_commit(base):
            print(f"context-check: unknown base ref: {base}", file=sys.stderr)
            return 2
        changed = (
            {}
            if mode == "all"
            else gitdiff.changes(mode, base, pathspecs=(AGENTS, SKILLS_GLOB))
        )
        names = candidates(mode)
        texts = {name: content(name, mode) for name in names}
    except gitdiff.GitError as error:
        print(f"context-check: {error}", file=sys.stderr)
        return 2

    status: list[str] = []
    output: list[str] = []
    for name in names:
        limits = budget(name)
        if limits is None:
            continue
        text = texts[name]
        lines = text.splitlines()
        size = len(text.encode())
        over = len(lines) > limits.lines or bool(limits.size and size > limits.size)
        summary = (
            f"{name}: {len(lines)} lines, {size / 1000:.1f} KB (budget {limits.label})"
        )
        status.append(("OVER " if over else "ok   ") + summary)
        if not over:
            continue
        change = changed.get(name)
        if mode != "all" and (
            change is None or (change.net_lines <= 0 and change.net_bytes <= 0)
        ):
            continue  # not part of this change, or it shrank the file
        net = change.net_lines if change else 0
        spans = sections(lines)
        grew: dict[str, int] = {}
        for number, _ in change.added if change else []:
            owner = next((t for t, a, b in spans if a <= number <= b), None)
            if owner:
                grew[owner] = grew.get(owner, 0) + 1
        largest = sorted(
            ((b - a + 1, t) for t, a, b in spans if t.lower() != ROUTING_TABLE),
            reverse=True,
        )[:3]
        head = f"context-check: {name} is {len(lines)} lines, {size / 1000:.1f} KB "
        head += f"(budget {limits.label})"
        head += f"; this change adds {net}." if mode != "all" else "."
        output.append(head)
        output += advice(name, mode, grew, [f'"{t}" ({c} lines)' for c, t in largest])

    if not output:
        if verbose:
            print("\n".join(status) or "context-check: no budgeted files")
        return 0
    print("\n".join(output))
    return 1 if strict else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
