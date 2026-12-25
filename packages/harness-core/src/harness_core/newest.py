"""A newer check of the same thread ends its older one: whoever asks the same again no longer reads the first answer.

Each run says in a file of its name which process it is. The next one with this name reads that, takes its place there and asks
the older one to stop. Nothing is ended that is not the very process that wrote it down."""

import hashlib
import json
import os
import signal
from collections.abc import Generator, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Final

from harness_core import files, paths
from harness_core.errors import HarnessError

_PROC: Final = Path("/proc")


def name_of(thread: str, *parts: str | Sequence[str]) -> str:
    """The same for the same thread that asks the same. Nobody can read the command out of it."""
    said = json.dumps([thread, *(one if isinstance(one, str) else [*one] for one in parts)])  # fmt: skip
    return hashlib.sha256(said.encode()).hexdigest()[:32]


def _began(pid: int) -> str:
    """When a process began, by the clock of the machine. With its number that names it for good. Empty if it is gone."""
    with suppress(OSError):
        row = (_PROC / str(pid) / "stat").read_text().rpartition(")")[2].split()
        return "" if row[0] in "ZX" else row[19]
    return ""


def _read(at: Path) -> tuple[int, str, str]:
    with suppress(OSError, ValueError, TypeError):
        pid, began, about = json.loads(at.read_text())
        if type(pid) is int and isinstance(began, str) and isinstance(about, str):
            return pid, began, about
    return 0, "", ""


class Mine:
    """The place of this run. `older` says whether another one had to go for it."""

    def __init__(self, at: Path | None, older: bool = False) -> None:
        self.at, self.older = at, older

    def taken(self) -> bool:
        """Whether a newer run has it now."""
        return self.at is not None and _read(self.at)[0] not in (0, os.getpid())


@contextmanager
def only(config: paths.HarnessPaths, name: str, about: str = "") -> Generator[Mine]:
    """Take the place of an older run with this name. Without a name, or if nothing can be written, it is a run like any other.

    With `about` it goes only if it was about something else. Who asks the same of the same commit wants both answers."""
    mine = Mine(None)
    with suppress(HarnessError, OSError):
        if name and (began := _began(os.getpid())):
            folder = files.ensure_private_dir(config.state / "room" / "newest", base=config.state)  # fmt: skip
            at = folder / name
            with files.exclusive_lock(folder / "lock"):
                pid, was, before = _read(at)
                files.atomic_write(at, json.dumps([os.getpid(), began, about]).encode(), durable=False)  # fmt: skip
                older = pid not in (0, os.getpid()) and bool(was) and _began(pid) == was
                older = older and (not about or about != before)
                if older:
                    os.kill(pid, signal.SIGTERM)
            mine = Mine(at, older)
    try:
        yield mine
    finally:
        with suppress(HarnessError, OSError):
            if mine.at and not mine.taken():
                mine.at.unlink(missing_ok=True)
