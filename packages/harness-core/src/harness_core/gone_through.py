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
_PLACE: Final = "/agent-harness/runtime/"
"""The installed release. A checkout, a build under test and what travels to another machine are not recorded."""
_MOST: Final = 8192
"""One byte for each line of a file. The longest has 3,600."""
_ID: Final = 4


def _lines(path: str) -> mmap:
    """Zeros only ever go to the end. So whoever comes at the same time takes nothing away, and a full disk refuses here and ends
    no program later."""
    kept = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        if (there := os.fstat(kept).st_size) < _MOST:
            os.write(kept, bytes(_MOST - there))
        return mmap(kept, _MOST, trackfd=False)
    finally:
        os.close(kept)


def _record() -> None:
    """The size tells one version of a file from the next, so what two releases have in common is counted once. It is asked when
    a file is loaded: a new release writes over it while older processes still run."""
    base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    folder = f"{base}/agent-harness/gone-through"
    os.makedirs(folder, 0o700, exist_ok=True)
    see = sys.monitoring
    files: dict[str, mmap | None] = {}
    before = (getattr(m, "__file__", None) or "" for m in [*sys.modules.values()])
    sizes = {f: os.stat(f).st_size for f in before if "/harness_c" in f}

    def begins(code: CodeType, _at: int) -> object:
        """Only our own functions are looked at line by line. What a module does when it loads says nothing."""
        file = code.co_filename
        if "/harness_c" not in file or time.time() >= _UNTIL:
            return see.DISABLE
        try:
            if code.co_name == "<module>":
                sizes[file] = os.stat(file).st_size
                return see.DISABLE
            if file not in files:
                name = file.rpartition("/site-packages/")[2].replace("/", ".")
                files[file] = _lines(f"{folder}/{name}-{sizes[file]}")
            if files[file] is not None:
                see.set_local_events(_ID, code, see.events.LINE)
        except Exception as exc:
            files.setdefault(file, None)
            with suppress(OSError):
                open(f"{folder}/broken.{type(exc).__name__}", "ab").close()
        return see.DISABLE

    def runs(code: CodeType, line: int) -> object:
        """A process that goes on for weeks, such as the listener, stops here on the day."""
        lines = files.get(code.co_filename)
        if lines is not None and line < _MOST and time.time() < _UNTIL:
            lines[line] = 1
        return see.DISABLE

    see.use_tool_id(_ID, "harness")
    see.register_callback(_ID, see.events.PY_START, begins)
    see.register_callback(_ID, see.events.LINE, runs)
    see.set_events(_ID, see.events.PY_START)


def begin() -> None:
    """Keeps only that a line has run: no argument, no text and no time. No program ends or says anything because of it."""
    if time.time() < _UNTIL and _PLACE in __file__:
        with suppress(Exception):
            _record()
