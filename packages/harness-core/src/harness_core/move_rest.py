"""What is still open of a move, and who goes on with it when nobody asks.

A thread has gone as soon as T3 says so. The rest can take longer: its folder over there, the list of what the owner has said,
the news for its lead. The other machine can be away, or a person clicks in T3 days after everything was made ready. The look
of `neighbours` goes on with that. It is the one process of the harness that runs on each machine where an agent works, one at
a time, and it stays as long as a move is open.

Small on purpose: that look asks here again and again, and `move` takes long to load."""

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
"""The one reason not to try again to tell a lead."""
DAY_S: Final = 86400.0
WEEK_S: Final = 7 * DAY_S
"""After that long only `harness move` goes on, as nobody waits for it any more."""
LOOK_S: Final = 5.0
_FIRST_S: Final = 30.0
_LAST_S: Final = 600.0
LONGEST_S: Final = 600
"""Longer than everything that is asked for one move together may take."""


def _since(one: Mapping[str, Any]) -> float:
    return float(one.get("gone_at") or one["at"])


def is_open(one: Mapping[str, Any], now: float) -> bool:
    """Whether something has to happen yet that needs no person. A card is open too: somebody can click at any time."""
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
            # harness: allow-loop-io one small file for each move
            one = json.loads(file.read_text())
            if one["move"] and one["thread"] and is_open(one, now):
                found.append(one)
    return found


def begin(config: paths.HarnessPaths) -> None:
    """Have the look go on with what is open, if there is anything. Nobody waits for it, and nothing depends on it: without it
    the next `harness move` does the same."""
    now = time.time()
    with suppress(*neighbours.broken()):
        if unfinished(config.state, now) and neighbours.switched_on():
            if neighbours.wants(config.state, str(config.home), now):
                neighbours.begin()


class Rest:
    """Goes on with moves beside the looks, so that none of them waits for a machine that is away."""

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
        """Whether the look has to stay for this."""
        return bool(self.rest) or self.busy()

    def busy(self) -> bool:
        return bool(self.now and not self.now.done())

    def ends(self) -> None:
        """Begin nothing more, and wait for what is under way. Whoever calls this must hold nothing that others wait for."""
        self.over = True
        self.pool.shutdown()

    def _goes(self, rest: Sequence[Mapping[str, Any]]) -> None:
        """It is marked as tried only at the end: a machine that is away can take minutes to say nothing."""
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
                    # harness: allow-loop-io each move is a step of its own, and there are few
                    move.bring_to_an_end(self.config, [one["thread"]])
            finally:
                tried.touch(mode=0o600)

    def _cards(self, waits: Sequence[Mapping[str, Any]]) -> list[str]:
        """Those that a person has clicked on or deleted, and those in which somebody has said something more: what the owner
        says there is set aside before the thread goes. This only looks into T3's store here."""
        from harness_core import move

        found: list[str] = []
        for thread in (one["thread"] for one in waits):
            # harness: allow-loop-io two short questions for each move that waits, of which there are few
            if move.decided(thread):
                found.append(thread)
            elif self.said.get(thread) != (now := move.said_in(thread)):
                self.said[thread] = now
                found.append(thread)
        return found


def _again(tried: Path, since: float) -> bool:
    """A machine that is away is asked less and less often."""
    now = time.time()
    with suppress(FileNotFoundError):
        gap = min(max((now - since) / 10, _FIRST_S), _LAST_S)
        return not 0 <= now - tried.stat().st_mtime < gap
    return True
