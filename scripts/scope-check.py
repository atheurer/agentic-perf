#!/usr/bin/env python3
"""Soft check that new code stays modular.

Reports provider-, harness-, and session-specific content added to shared code,
so a mistake is caught while it is cheap to fix. It looks only at ADDED lines,
so existing code is never reported. It warns and never blocks unless --strict
is given.

Usage:
  scripts/scope-check.py [--staged | --worktree | --base REF] [--strict]
                         [--verbose] [--max N]
    --staged     staged changes (default; what the commit hook runs)
    --worktree   staged, unstaged, and untracked changes, for use while developing
    --base REF   changes in REF...HEAD, for a check before opening a PR
    --strict     exit 1 when there are findings
    --verbose    also say when nothing was found
    --max N      findings to print (default 30)

Rules (see docs/design-rules.md, "Scope: core versus modular"):
  named-in-core     shared code names a specific provider or harness. Names come
                    from the repository layout (providers/resource,
                    providers/skills, skills/), so a new harness is covered
                    without editing this script.
  imports-specific  core imports a specific provider or harness module.
  session-literal   a ticket ID, private IP, or internal hostname in code or
                    prompts.

Provider, harness, skill, and prompt-fragment directories are where specific
behavior belongs, so the rules about specific names and imports do not apply
there. A ticket ID, private IP, or internal hostname is wrong everywhere, so
session-literal applies in those directories too; tests, docs, and skill
documents are never checked. Limits: imports inside agents/*/agent.py are not
checked, since agents legitimately import providers.

Silence a deliberate exception on its line with `scope-ok: <reason>`; the reason
is required and stays visible to reviewers.

Exit codes: 0 (findings are warnings), 1 findings with --strict, 2 usage.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import NoReturn

import gitdiff

# Parts of the layout that are not a specific provider or harness.
GENERIC = {
    "__init__",
    "__pycache__",
    "base",
    "registry",
    "selection",
    "catalog",
    "composite",
    "multi",
    "private",
    "gateway",
    "local_context",
    "git_askpass",
    "git_source",
    "repo_cache",
    "runtime_config",
    "source_epoch",
    "fleet",
    "general",
    "introspection",
    "investigation",
    "resource",
}
CORE = re.compile(
    r"^(orchestrator/|state_store/|agents/base\.py$|agents/[^/]+/(agent|prompts)\.py$)"
)
CORE_IMPORT = re.compile(r"^(orchestrator/|state_store/|agents/base\.py$)")
# Where specific behavior belongs: the name and import rules do not apply.
HOME = re.compile(
    r"^(providers/(skills|resource|image_build|llm)/|agents/[^/]+/(harnesses|prompts)/)"
)
NEVER_CHECKED = re.compile(r"^(skills/|tests/|docs/)")
PROMPT_FRAGMENT = re.compile(r"^agents/[^/]+/prompts/.*\.md$")
IMPORT = re.compile(r"^\s*(?:from|import)\s+providers\.(?:resource|skills)\.(\w+)")
IMPORT_FROM = re.compile(
    r"^\s*from\s+providers\.(?:resource|skills)\s+import\s+([\w,\s]+)"
)
SCOPE_OK = re.compile(r"scope-ok:\s*(\S.*)$")
LITERALS = (
    ("ticket ID", re.compile(r"\bPERF-[0-9A-F]{8}\b")),
    (
        "private IP",
        re.compile(
            r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}"
            r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b"
        ),
    ),
    (
        "internal hostname",
        re.compile(
            r"\b[a-z0-9][a-z0-9.-]*\.(?:intlab|rdu\d*|lab)\.redhat\.com\b", re.I
        ),
    ),
)
FOOTER = (
    "Before keeping these: who else needs this, and could it be data (a skill "
    "provider,\na directive, config) or a private skill instead of code in shared "
    "paths?\nSee docs/design-rules.md, "
    '"Scope: core versus modular". A deliberate exception\n'
    "takes `scope-ok: <reason>` on its line."
)

Finding = tuple[str, int, str, str, str, str]  # path, line, rule, message, snippet, key


def usage() -> NoReturn:
    print((__doc__ or "").strip(), file=sys.stderr)
    sys.exit(2)


def layout_names() -> tuple[list[str], dict[str, re.Pattern[str]]]:
    """Specific provider and harness names, from the repository layout."""
    found = {
        p.stem
        for directory in ("providers/resource", "providers/skills")
        for p in Path(directory).glob("*.py")
    }
    found |= {p.name for p in Path("skills").glob("*") if p.is_dir()}
    raw = {n.replace("-", "_") for n in found if re.fullmatch(r"[a-z0-9_-]+", n)}
    raw -= GENERIC
    # jumpstarter_images and friends are parts of "jumpstarter", not new names.
    names = sorted(n for n in raw if not ("_" in n and n.split("_")[0] in raw))
    patterns = {
        n: re.compile(
            r"\b" + r"[-_ .]?".join(map(re.escape, n.split("_"))) + r"\b", re.I
        )
        for n in names
    }
    return sorted(raw), patterns


def check_line(
    path: str,
    number: int,
    text: str,
    raw_names: list[str],
    patterns: dict[str, re.Pattern[str]],
) -> list[Finding]:
    """The findings for one added line of one file."""
    if SCOPE_OK.search(text):
        return []
    # A marker without a reason does not silence anything.
    suffix = " (scope-ok needs a reason)" if "scope-ok:" in text else ""
    snippet = text.strip()[:100]
    in_home = bool(HOME.match(path))
    is_py = path.endswith(".py")
    out: list[Finding] = []

    def add(rule: str, message: str, key: str) -> None:
        out.append((path, number, rule, message + suffix, snippet, key))

    imported = IMPORT.match(text)
    if is_py and not in_home and CORE_IMPORT.match(path) and imported:
        module = imported.group(1)
        if module in raw_names or any(module.startswith(n + "_") for n in raw_names):
            add(
                "imports-specific",
                f"core imports the specific module {module}; reach it through "
                "the registry or a registered hook",
                module,
            )
    # `from providers.resource import name` imports a specific module without
    # naming it in a dotted path, so IMPORT misses it.
    from_import = IMPORT_FROM.match(text)
    if is_py and not in_home and CORE_IMPORT.match(path) and from_import:
        for name in re.split(r"[,\s]+", from_import.group(1).strip()):
            if not name or name == "(":
                continue
            name = name.rstrip("()")
            if name in raw_names or any(name.startswith(n + "_") for n in raw_names):
                add(
                    "imports-specific",
                    f"core imports the specific module {name}; reach it through "
                    "the registry or a registered hook",
                    name,
                )
                break
    if is_py and not in_home and CORE.match(path) and not imported:
        for name, pattern in patterns.items():
            if pattern.search(text):
                add(
                    "named-in-core",
                    f"shared code names '{name.replace('_', '-')}'; keep its "
                    "behavior in its provider or skill and reach it through "
                    "the registry",
                    name,
                )
                break
    for kind, pattern in LITERALS:
        match = pattern.search(text)
        if match:
            add(
                "session-literal",
                f"{kind} '{match.group(0)}' is specific to one environment; use a "
                "directive, config, or private skill, or describe the behavior "
                "without it",
                match.group(0),
            )
            break
    return out


def report(findings: list[Finding], examined: int, limit: int) -> None:
    groups: dict[tuple[str, str, str], list[Finding]] = {}
    for finding in sorted(findings):
        path, _, rule, _, _, key = finding
        groups.setdefault((path, rule, key), []).append(finding)
    print(f"scope-check: {len(groups)} finding(s) in {examined} added lines (warnings)")
    for hits in list(groups.values())[:limit]:
        path, number, rule, message, snippet, _ = hits[0]
        print(f"  {path}:{number} [{rule}] {message}\n      {snippet}")
        if len(hits) > 1:
            more = ", ".join(str(h[1]) for h in hits[1:6])
            extra = f" (+{len(hits) - 6} more)" if len(hits) > 6 else ""
            print(f"      also at lines {more}{extra}")
    if len(groups) > limit:
        print(f"  ... {len(groups) - limit} more")
    print(FOOTER)


def parse_args(argv: list[str]) -> tuple[str, str, bool, bool, int]:
    mode, base, strict, verbose, limit = "staged", "", False, False, 30
    args = list(argv)
    while args:
        arg = args.pop(0)
        if arg in ("--staged", "--worktree"):
            mode = arg[2:]
        elif arg == "--base" and args:
            mode, base = "base", args.pop(0)
        elif arg == "--strict":
            strict = True
        elif arg == "--verbose":
            verbose = True
        elif arg == "--max" and args and args[0].isdigit():
            limit = int(args.pop(0))
        else:
            usage()
    return mode, base, strict, verbose, limit


def main(argv: list[str]) -> int:
    mode, base, strict, verbose, limit = parse_args(argv)
    try:
        os.chdir(gitdiff.toplevel())
        if mode == "base" and not gitdiff.has_commit(base):
            print(f"scope-check: unknown base ref: {base}", file=sys.stderr)
            return 2
        files = gitdiff.changes(mode, base)
    except gitdiff.GitError as error:
        print(f"scope-check: {error}", file=sys.stderr)
        return 2
    raw_names, patterns = layout_names()
    findings: list[Finding] = []
    examined = 0
    for path, change in files.items():
        if NEVER_CHECKED.match(path):
            continue
        if not (path.endswith(".py") or PROMPT_FRAGMENT.match(path)):
            continue
        for number, text in change.added:
            if not text.strip():
                continue
            examined += 1
            findings += check_line(path, number, text, raw_names, patterns)
    if not findings:
        if verbose:
            print(f"scope-check: no findings in {examined} added lines")
        return 0
    report(findings, examined, limit)
    return 1 if strict else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
