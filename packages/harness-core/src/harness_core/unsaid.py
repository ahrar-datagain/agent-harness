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
GONE_S: Final = 86_400
_EVERY_S: Final = 60
_T3: Final = "t3_"
_PASSES: Final = re.compile(r"(?i)busy|locked|timeout|timed_out|interrupted")
_OPENERS: Final = ("files.py", "migration_view.py")
_QUOTED: Final = re.compile(r"(['\"`]).*\1", re.DOTALL)


class Unsaid(NamedTuple):
    part: str
    since: float
    why: str
    at: str


class noted:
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
    ours = [
        (Path(one.f_code.co_filename).name, one.f_code.co_qualname, line)
        for one, line in traceback.walk_tb(exc.__traceback__)
        if "harness_" in one.f_code.co_filename
    ]
    last = [one for one in ours if one[0] not in _OPENERS] or ours or [("", "", 0)]
    file, name, line = last[-1]
    return f"{file}:{name.partition('.<locals>')[0]}", line


def _cause(exc: Exception) -> Exception:
    one: BaseException | None = exc
    while isinstance(one, HarnessError):
        one = one.__cause__ or one.__context__
    return one if isinstance(one, sqlite3.Error) else exc


def _reason(exc: Exception) -> str:
    if isinstance(exc, sqlite3.Error):
        return f", {_QUOTED.sub('…', str(exc))}"
    return f", {os.strerror(exc.errno)}" if isinstance(exc, OSError) and exc.errno else ""  # fmt: skip


def note(part: str, exc: Exception) -> None:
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
    known = cast(dict[str, Row], files.read_state(_file(state)))
    for why, one in sorted(known.items(), key=lambda both: both[1]["since"]):
        if one["last"] - one["since"] >= LASTS_S and now - one["last"] < GONE_S:
            yield Unsaid(one["part"], one["since"], why, one["at"])
