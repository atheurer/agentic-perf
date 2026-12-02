"""Read changes from git for the soft guidance checks.

Shared by ``scope-check.py`` and ``context-check.py`` so that both see the same
thing whatever the developer's git configuration says. Output is pinned: no
color, no external diff, ``a/`` and ``b/`` prefixes regardless of
``diff.noprefix`` or ``diff.mnemonicPrefix``, and unquoted paths. A tool that
silently reads nothing is worse than one that fails, so a missing or bad
revision is reported and the callers exit with a usage error.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

MODES = ("staged", "worktree", "base")
_DIFF_FLAGS = [
    "-U0",
    "--no-color",
    "--no-ext-diff",
    "--src-prefix=a/",
    "--dst-prefix=b/",
    "--diff-filter=ACMR",
]
_HUNK = re.compile(r"\+(\d+)")


class GitError(RuntimeError):
    """A git command the caller cannot continue without failed."""


def git(*args: str, check: bool = True) -> str:
    """Run git and return stdout, decoding leniently."""
    result = subprocess.run(
        ["git", "-c", "core.quotePath=false", *args],
        capture_output=True,
        check=False,
    )
    if check and result.returncode != 0:
        message = result.stderr.decode(errors="replace").strip()
        raise GitError(message or f"git {' '.join(args)} failed")
    return result.stdout.decode(errors="replace")


def toplevel() -> Path:
    """The root of the working tree the command is run in."""
    return Path(git("rev-parse", "--show-toplevel").strip())


def has_commit(ref: str) -> bool:
    """Whether ``ref`` names a commit."""
    result = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
        capture_output=True,
        check=False,
    )
    return result.returncode == 0


@dataclass
class FileDiff:
    """What a change did to one file."""

    path: str
    added: list[tuple[int, str]] = field(default_factory=list)  # (line, text)
    removed: list[str] = field(default_factory=list)

    @property
    def net_lines(self) -> int:
        return len(self.added) - len(self.removed)

    @property
    def net_bytes(self) -> int:
        """Bytes added minus bytes removed, counting each line's newline."""
        gained = sum(len(text.encode()) + 1 for _, text in self.added)
        lost = sum(len(text.encode()) + 1 for text in self.removed)
        return gained - lost


def diff_text(mode: str, base: str = "", pathspecs: tuple[str, ...] = ()) -> str:
    """Tracked changes for ``mode``: the index, the working tree, or ``base``."""
    tail = ["--", *pathspecs] if pathspecs else []
    if mode == "staged":
        return git("diff", "--cached", *_DIFF_FLAGS, *tail)
    if mode == "worktree":
        # Before the first commit there is no HEAD to compare with.
        try:
            return git("diff", "HEAD", *_DIFF_FLAGS, *tail)
        except GitError:
            return git("diff", *_DIFF_FLAGS, *tail)
    if mode == "base":
        return git("diff", f"{base}...HEAD", *_DIFF_FLAGS, *tail)
    raise ValueError(f"unknown mode: {mode}")


def parse(text: str) -> dict[str, FileDiff]:
    """Group a unified diff's added and removed lines by file."""
    files: dict[str, FileDiff] = {}
    current: FileDiff | None = None
    line = 0
    in_hunk = False
    for raw in text.splitlines():
        if raw.startswith("diff --git "):
            in_hunk = False
            current = None
            continue
        if not in_hunk:
            if raw.startswith("+++ b/"):
                path = raw[6:]
                current = files.setdefault(path, FileDiff(path))
                continue
            if raw.startswith("--- a/"):
                continue
            if raw.startswith("@@"):
                match = _HUNK.search(raw)
                line = int(match.group(1)) if match else 0
                in_hunk = True
                continue
            continue
        # Inside a hunk: every + / - line is content, even "+++ foo" or "---".
        if raw.startswith("@@"):
            match = _HUNK.search(raw)
            line = int(match.group(1)) if match else 0
            continue
        if current is None:
            continue
        if raw.startswith("+"):
            current.added.append((line, raw[1:]))
            line += 1
        elif raw.startswith("-"):
            current.removed.append(raw[1:])
    return files


def untracked(pathspecs: tuple[str, ...] = ()) -> dict[str, FileDiff]:
    """New files not yet added, each treated as entirely added lines."""
    tail = ["--", *pathspecs] if pathspecs else []
    names = git("ls-files", "--others", "--exclude-standard", *tail, check=False)
    files: dict[str, FileDiff] = {}
    for name in names.splitlines():
        try:
            lines = Path(name).read_text(errors="replace").splitlines()
        except (OSError, UnicodeError):
            continue
        files[name] = FileDiff(name, [(n, t) for n, t in enumerate(lines, start=1)])
    return files


def changes(
    mode: str, base: str = "", pathspecs: tuple[str, ...] = ()
) -> dict[str, FileDiff]:
    """Every file changed in ``mode``, including untracked ones for a worktree."""
    files = parse(diff_text(mode, base, pathspecs))
    if mode == "worktree":
        for path, new in untracked(pathspecs).items():
            files.setdefault(path, new)
    return files
