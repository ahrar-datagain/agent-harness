"""What is left of a clash: the marks that Git puts into a file, and answers that it fills in although nobody asked for them.

Git can remember how a clash was solved and fill the answer in when it meets the same lines again. Where nobody has set
that, it does so all the same as soon as the folder `rr-cache` is there. It compares only the text between the marks, and
it leaves no marks behind, so whoever looks for marks takes the join for finished. docs/clashes.md has the day.
"""

import contextlib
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
    """A line where Git fills in earlier answers and nobody has said that it should. Nothing where somebody decided it. Only a
    linked worktree has a `commondir`."""
    from harness_core import radar

    store = radar.git_folder(repo) or repo / ".git"
    with contextlib.suppress(OSError):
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
