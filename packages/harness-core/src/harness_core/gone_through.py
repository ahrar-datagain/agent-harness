"""For seven days: which lines of the installed harness run at all, on each machine. What none of them has gone through can go."""

import os
import sys
import time
from contextlib import suppress
from mmap import mmap
from types import CodeType
from typing import Final

_UNTIL: Final = 1_799_130_600
"""5 January 2027, 12:00 in India. From then on nothing is recorded, and this module leaves with the next version."""
_PLACES: Final = ("/agent-harness/runtime/", "/code/harness_core/")
"""The installed release, and what it takes along to another machine. A checkout or a build under test is no use of it."""
_MOST: Final = 8192
"""One byte for each line of a file. The longest has 3,600."""
_ID: Final = 4


def _empty(path: str) -> None:
    """All of it is on the disk before anybody writes into it, so a full disk refuses here and ends no program later."""
    first = f"{path}.{os.getpid()}"
    try:
        with open(first, "xb") as file:
            file.write(bytes(_MOST))
        with suppress(FileExistsError):
            os.link(first, path)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(first)


def _lines(folder: str, file: str) -> mmap | None:
    """The size tells one version of a file from the next, so what two releases have in common is counted once."""
    name = file.rpartition("/site-packages/")[2].rpartition("/code/")[2]
    if not name.startswith(("harness_core/", "harness_cli/")):
        return None
    path = f"{folder}/{name.replace('/', '.')}-{os.stat(file).st_size}"
    if not os.path.exists(path):
        _empty(path)
    with open(path, "r+b") as kept:
        return mmap(kept.fileno(), _MOST, trackfd=False)


def _record() -> None:
    base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    folder = f"{base}/agent-harness/gone-through"
    os.makedirs(folder, 0o700, exist_ok=True)
    see = sys.monitoring
    files: dict[str, mmap | None] = {}

    def begins(code: CodeType, _at: int) -> object:
        """Only our own functions are looked at line by line. What a module does when it loads says nothing."""
        file = code.co_filename
        if code.co_name == "<module>" or "/harness_c" not in file:
            return see.DISABLE
        try:
            if file not in files:
                files[file] = _lines(folder, file)
            if files[file] is not None:
                see.set_local_events(_ID, code, see.events.LINE)
        except Exception as exc:
            files[file] = None
            with suppress(OSError):
                open(f"{folder}/broken.{type(exc).__name__}", "ab").close()
        return see.DISABLE

    def runs(code: CodeType, line: int) -> object:
        if (lines := files.get(code.co_filename)) is not None and line < _MOST:
            lines[line] = 1
        return see.DISABLE

    see.use_tool_id(_ID, "harness")
    see.register_callback(_ID, see.events.PY_START, begins)
    see.register_callback(_ID, see.events.LINE, runs)
    see.set_events(_ID, see.events.PY_START)


def begin() -> None:
    """Keeps only that a line has run: no argument, no text and no time. No program ends or says anything because of it."""
    if time.time() < _UNTIL and any(place in __file__ for place in _PLACES):
        with suppress(Exception):
            _record()
