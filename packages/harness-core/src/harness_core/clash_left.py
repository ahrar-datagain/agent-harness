"""What is left of a clash: the marks that Git puts into a file, and answers that it fills in although nobody asked for them.

Git can remember how a clash was solved and fill the answer in when it meets the same lines again. Where nobody has set
that, it does so all the same as soon as the folder `rr-cache` is there. It compares only the text between the marks, and
it leaves no marks behind, so whoever looks for marks takes the join for finished. docs/clashes.md has the day.
"""

import contextlib
import os
import shlex
from collections.abc import Sequence
from pathlib import Path
from typing import Final

from harness_core.errors import HarnessError
from harness_core.leak.repository import git

SETTING: Final = "rerere.enabled"
PAGE: Final = "docs/clashes.md says what it compares and what it misses."
_ORDER: Final = (b"<" * 7, b"=" * 7, b">" * 7)
# Git itself takes a file for binary by the same sign, in as many bytes.
_LOOKS_AT: Final = 8000


def memory(repo: Path) -> str:
    """A line where Git fills in earlier answers and nobody has said that it should. Nothing where somebody decided it."""
    asked = ("rev-parse", "--path-format=absolute", "--git-path", "rr-cache")
    folder = Path(os.fsdecode(git(repo, *asked)).removesuffix("\n"))
    if not folder.is_dir() or git(repo, "config", "--get", SETTING, missing=True):
        return ""
    off = shlex.join(("git", "-C", str(repo), "config", SETTING, "false"))
    return (
        f"{repo.name}: Git fills in earlier answers to clashes by itself, and nobody has set that."
        f" `{off}` ends it for all its worktrees, and `true` instead of `false` keeps it."
    )


def memories(repos: Sequence[Path]) -> list[str]:
    """One line for each repository. One that can't be read is somebody else's to tell."""
    found: list[str] = []
    for repo in repos:
        with contextlib.suppress(HarnessError):
            # harness: allow-loop-io one question for each repository
            if said := memory(repo):
                found.append(said)
    return found


def marks(content: bytes) -> list[int]:
    """The line where each clash begins that is still marked. One kind of mark alone is none: `=======` also underlines."""
    if _ORDER[0] not in content or b"\0" in content[:_LOOKS_AT]:
        return []
    found: list[int] = []
    began = awaited = 0
    for number, line in enumerate(content.split(b"\n"), 1):
        head, rest = line[:7], line[7:8]
        if head not in _ORDER or rest not in (b"", b" ", b"\r"):
            continue
        if head == _ORDER[0]:
            began, awaited = number, 1
        elif awaited and head == _ORDER[awaited]:
            awaited += 1
            if awaited == len(_ORDER):
                found.append(began)
                awaited = 0
    return found


def brought(repo: Path, before: str, after: str) -> list[tuple[str, int]]:
    """The files that have more marked clashes in `after` than in `before`, and the lines. Both are commits or trees.

    Git looks for the opening mark in what was added, in one question however many files there are.
    """
    asked = ("diff-tree", "-r", "-z", "--raw", "--no-abbrev", "--no-renames")
    only = ("--no-ext-diff", "--no-textconv", "--diff-filter=AMT", "-G^<{7}([ \r]|$)")
    said = git(repo, *asked, *only, before, after).split(b"\0")
    rows = [
        (os.fsdecode(path), *meta.split()[2:4])
        for meta, path in zip(said[::2], said[1::2], strict=False)
        if meta.split()[1].startswith(b"100")
    ]
    if not rows:
        return []
    oids = [oid for _, old, new in rows for oid in (old, new) if oid.strip(b"0")]
    out = git(repo, "cat-file", "--batch", data=b"\n".join(oids) + b"\n")
    held: dict[bytes, list[int]] = {}
    at = 0
    for oid in oids:
        end = out.index(b"\n", at)
        size = int(out[at:end].split()[2])
        held[oid] = marks(out[end + 1 : end + 1 + size])
        at = end + size + 2
    return [
        (path, line)
        for path, old, new in rows
        for line in held[new][len(held.get(old, ())) :]
    ]
