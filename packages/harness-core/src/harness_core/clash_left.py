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
_LOOKS_AT: Final = 8000


def memory(repo: Path) -> str:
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
    found: list[str] = []
    for repo in repos:
        with contextlib.suppress(HarnessError):
            if said := memory(repo):
                found.append(said)
    return found


def clashes(content: bytes) -> list[tuple[int, bytes]]:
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
