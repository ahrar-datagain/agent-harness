import json
import sqlite3
import time
from collections.abc import Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from typing import Any, Final

from harness_core import neighbours, paths
from harness_core.errors import HarnessError

ON_ITS_WAY: Final = ("sending", "sent", "leaving", "gone", "back", "card")
DELETED: Final = "it was deleted"
DAY_S: Final = 86400.0
WEEK_S: Final = 7 * DAY_S
LOOK_S: Final = 5.0
_FIRST_S: Final = 30.0
_LAST_S: Final = 600.0
LONGEST_S: Final = 600


def _since(one: Mapping[str, Any]) -> float:
    return float(one.get("gone_at") or one["at"])


def is_open(one: Mapping[str, Any], now: float) -> bool:
    age = now - _since(one)
    waits = one["stage"] == "done" and (one.get("words") or one.get("owes"))
    if waits or one["stage"] in ON_ITS_WAY:
        return age < WEEK_S
    untold = one.get("untold") not in (None, "", DELETED)
    return one["stage"] == "done" and untold and age < DAY_S


def unfinished(state: Path, now: float) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for file in (state / "moves").glob("*.json"):
        with suppress(OSError, ValueError, KeyError, TypeError):
            one = json.loads(file.read_text())
            if one["move"] and one["thread"] and is_open(one, now):
                found.append(one)
    return found


def begin(config: paths.HarnessPaths) -> None:
    now = time.time()
    with suppress(*neighbours.broken()):
        if unfinished(config.state, now) and neighbours.switched_on():
            if neighbours.wants(config.state, str(config.home), now):
                neighbours.begin()


class Rest:
    def __init__(self, config: paths.HarnessPaths) -> None:
        self.config = config
        self.pool = ThreadPoolExecutor(1)
        self.now: Future[None] | None = None
        self.over = False
        self.next = 0.0
        self.rest: list[dict[str, Any]] = []
        self.said: dict[str, int] = {}

    def goes(self) -> None:
        if time.monotonic() < self.next or self.busy():
            return
        self.next = time.monotonic() + LOOK_S
        self.rest = unfinished(self.config.state, time.time())
        if self.rest:
            self.now = self.pool.submit(self._goes, self.rest)

    def open(self) -> bool:
        return bool(self.rest) or self.busy()

    def busy(self) -> bool:
        return bool(self.now and not self.now.done())

    def ends(self) -> None:
        self.over = True
        self.pool.shutdown()

    def _goes(self, rest: Sequence[Mapping[str, Any]]) -> None:
        from harness_core import move, move_there

        with suppress(move_there.No, HarnessError, OSError, sqlite3.Error):
            if cards := self._cards([one for one in rest if one["stage"] == "card"]):
                move.bring_to_an_end(self.config, cards)
        others = [one for one in rest if one["stage"] != "card"]
        tried = self.config.state / "moves" / "rest.tried"
        if not others or not _again(tried, max(map(_since, others))):
            return
        for one in others:
            if self.over:
                return
            try:
                with suppress(move_there.No, HarnessError, OSError, sqlite3.Error):
                    move.bring_to_an_end(self.config, [one["thread"]])
            finally:
                tried.touch(mode=0o600)

    def _cards(self, waits: Sequence[Mapping[str, Any]]) -> list[str]:
        from harness_core import move

        found: list[str] = []
        for thread in (one["thread"] for one in waits):
            if move.decided(thread):
                found.append(thread)
            elif self.said.get(thread) != (now := move.said_in(thread)):
                self.said[thread] = now
                found.append(thread)
        return found


def _again(tried: Path, since: float) -> bool:
    now = time.time()
    with suppress(FileNotFoundError):
        gap = min(max((now - since) / 10, _FIRST_S), _LAST_S)
        return not 0 <= now - tried.stat().st_mtime < gap
    return True
