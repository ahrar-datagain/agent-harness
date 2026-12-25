"""What is left of a clash: the marks that Git puts into a file, and answers that it fills in although nobody asked for them.

Git can remember how a clash was solved and fill the answer in when it meets the same lines again. Where nobody has set
that, it does so all the same as soon as the folder `rr-cache` is there. It compares only the text between the marks, and
it leaves no marks behind, so whoever looks for marks takes the join for finished. docs/clashes.md has the day.
"""

import contextlib
import os
import shlex
from collections import Counter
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
    from harness_core import radar

    store = radar.git_folder(repo) or repo / ".git"
    with contextlib.suppress(OSError):  # Only a linked worktree has it.
        store /= (store / "commondir").read_text().strip()
    if not (store / "rr-cache").is_dir():
        return ""
    if git(repo, "config", "--get", SETTING, missing=True):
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


def clashes(content: bytes) -> list[tuple[int, bytes]]:
    """Each clash that is still marked: the line where it begins, and all of it.

    One kind of mark alone is none. `=======` also underlines a heading.
    """
    if _ORDER[0] not in content or b"\0" in content[:_LOOKS_AT]:
        return []
    found: list[tuple[int, bytes]] = []
    lines = content.split(b"\n")
    began = awaited = 0
    for number, line in enumerate(lines):
        head, rest = line[:7], line[7:8]
        if head not in _ORDER or rest not in (b"", b" ", b"\r"):
            continue
        if head == _ORDER[0]:
            began, awaited = number, 1
        elif awaited and head == _ORDER[awaited]:
            awaited += 1
            if awaited == len(_ORDER):
                found.append((began + 1, b"\n".join(lines[began : number + 1])))
                awaited = 0
    return found


def brought(repo: Path, before: str, after: str) -> list[tuple[str, int]]:
    """The clashes that are in `after` and were nowhere in `before`: the file and the line. Both are commits or trees.

    One that only moved, in its file or with it, is not new. Git looks for the marks in what was added or taken away, in
    one question however many files there are.
    """
    asked = ("diff-tree", "-r", "-z", "--raw", "--no-abbrev", "--no-renames")
    only = ("--no-ext-diff", "--no-textconv", "-G^(<{7}|>{7})([ \r]|$)")
    said = git(repo, *asked, *only, before, after).split(b"\0")
    old: list[bytes] = []
    new: list[tuple[str, bytes]] = []
    for meta, path in zip(said[::2], said[1::2], strict=False):
        was, now, was_oid, now_oid, _ = meta.removeprefix(b":").split()
        if was.startswith(b"100"):
            old.append(was_oid)
        if now.startswith(b"100"):
            new.append((os.fsdecode(path), now_oid))
    if not new:
        return []
    held = _read(repo, {*old, *(oid for _, oid in new)})
    there = Counter(text for oid in old for _, text in held[oid])
    found: list[tuple[str, int]] = []
    for path, oid in new:
        for line, text in held[oid]:
            if there[text]:
                there[text] -= 1
            else:
                found.append((path, line))
    return found


def _read(repo: Path, oids: set[bytes]) -> dict[bytes, list[tuple[int, bytes]]]:
    asked = sorted(oids)
    out = git(repo, "cat-file", "--batch", data=b"\n".join(asked) + b"\n")
    held: dict[bytes, list[tuple[int, bytes]]] = {}
    at = 0
    for oid in asked:
        end = out.index(b"\n", at)
        header = out[at:end].split()
        if len(header) != 3:
            raise HarnessError("leak_git_failed")
        size = int(header[2])
        held[oid] = clashes(out[end + 1 : end + 1 + size])
        at = end + size + 2
    return held
