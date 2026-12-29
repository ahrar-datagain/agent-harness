"""What a part of a hook could not say or write, and why. Its agent goes on without it and can't miss it, so it is kept here. `harness doctor`
shows it (`late`), and the hourly look tells whoever leads the harness, once."""

import os
import re
import sqlite3
import sys
import time
import traceback
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import files, listener_cost, paths
from harness_core.errors import HarnessError

type Row = dict[str, Any]

LASTS_S: Final = 600
"""What came only within a shorter time than this, such as while a release was put in place, is over by itself."""
GONE_S: Final = 86_400
"""So long after the last time it counts as repaired. Some parts of a hook only run a few times a day."""
_EVERY_S: Final = 60
_T3: Final = "t3_"
_PASSES: Final = re.compile(r"(?i)busy|locked|timeout|timed_out|interrupted")
_OPENERS: Final = ("files.py", "migration_view.py")
"""Every store is opened there, so these two don't say where something went wrong."""
_QUOTED: Final = re.compile(r"(['\"`]).*\1", re.DOTALL)


class Unsaid(NamedTuple):
    part: str
    since: float
    why: str
    at: str
    """The place in the code, as `harness where --show` takes it."""


class noted:
    """What goes wrong in here costs only this part of a hook. The rest goes on, and it is kept why."""

    def __init__(self, part: str) -> None:
        self.part = part

    def __enter__(self) -> None:
        pass

    def __exit__(self, _: object, exc: BaseException | None, __: object) -> bool:
        if not isinstance(exc, Exception):
            return False
        note(self.part, exc)
        return True


def _file(state: Path) -> Path:
    return listener_cost.folder(state) / "unsaid.json"


def _place(exc: Exception) -> tuple[str, int]:
    """The last place of ours before it went wrong."""
    ours = [
        (Path(one.f_code.co_filename).name, one.f_code.co_qualname, line)
        for one, line in traceback.walk_tb(exc.__traceback__)
        if "harness_" in one.f_code.co_filename
    ]
    last = [one for one in ours if one[0] not in _OPENERS] or ours or [("", "", 0)]
    file, name, line = last[-1]
    return f"{file}:{name.partition('.<locals>')[0]}", line


def _cause(exc: Exception) -> Exception:
    """What SQLite itself has said, if only errors of our own stand around it."""
    one: BaseException | None = exc
    while isinstance(one, HarnessError):
        one = one.__cause__ or one.__context__
    return one if isinstance(one, sqlite3.Error) else exc


def _reason(exc: Exception) -> str:
    """SQLite's own words name the table and the reason, and the system has its own for a file. What SQLite quotes, and the words of any
    other error, can be somebody's text and stay out."""
    if isinstance(exc, sqlite3.Error):
        return f", {_QUOTED.sub('…', str(exc))}"
    return f", {os.strerror(exc.errno)}" if isinstance(exc, OSError) and exc.errno else ""  # fmt: skip


def note(part: str, exc: Exception) -> None:
    """For a place that has something else to do as well when it goes wrong. T3's own store is named by the radar, and a store in which
    somebody else is just writing is free again by itself."""
    if isinstance(exc, HarnessError) and exc.code.startswith(_T3):
        return
    exc = _cause(exc)
    kind = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
    said, (at, line) = _reason(exc), _place(exc)
    print(f"{part} not said ({kind} in {at}, line {line}{said}).", file=sys.stderr)
    if _PASSES.search(kind + said):
        return
    why, now = f"{kind} in {at}{said}", time.time()

    def add(known: Any) -> Any:
        still = {key: one for key, one in known.items() if now - one["last"] < GONE_S}
        one = still.get(why, {"part": part, "at": at, "since": now, "last": 0})
        if now - one["last"] < _EVERY_S:
            return known
        return {**still, why: {**one, "last": now}}

    with suppress(OSError, HarnessError, LookupError, TypeError, AttributeError):
        config = paths.resolve()
        file = _file(config.state)
        config.ensure_state_dir(file.parent)
        files.update_state(file, add, timeout_s=0.1)


def found(state: Path, now: float) -> Iterator[Unsaid]:
    """What doesn't go away by itself, the oldest first."""
    known = cast(dict[str, Row], files.read_state(_file(state)))
    for why, one in sorted(known.items(), key=lambda both: both[1]["since"]):
        if one["last"] - one["since"] >= LASTS_S and now - one["last"] < GONE_S:
            yield Unsaid(one["part"], one["since"], why, one["at"])
