"""Whether the old entry in T3 of a thread that has moved can be deleted.

After this sentence somebody deletes something that nobody can bring back. So it is never drawn from what was written down: it is
the result of a comparison that is made at that moment, between the entry here and the thread where it is now, message by
message. Whatever could not be compared is said as not known.

No step of a move asks this or waits for it (`tests/test_move_order.py`). It is the one question that is asked about a thread
here after it has gone, and it is about the entry itself."""

import sqlite3
import time
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import Any, Final

from harness_core import move, move_there, paths
from harness_core.errors import HarnessError
from harness_core.move_there import No

_SECONDS: Final = 20.0
"""So long each side may read, for all of them together: a very long conversation is not known, and holds up nobody. On a busy
machine 1,700 messages took 6 seconds."""
type _Pair = tuple[Mapping[str, Any], dict[str, Any]]
_FAILS: Final = (No, HarnessError, OSError, sqlite3.Error)


def about(
    config: paths.HarnessPaths, moved: Sequence[Mapping[str, Any]]
) -> dict[str, str]:
    """What to tell a person about the old entry of each of these moves. Nothing of one that is deleted already."""
    said: dict[str, str] = {}
    until = time.monotonic() + _SECONDS
    asks: dict[str, list[_Pair]] = defaultdict(list)
    for one in moved:
        waits = move.still_out(one)
        read = partial(move_there.spoken, one["thread"], until)
        try:
            # harness: allow-loop-io the one entry of each thread that a person is shown
            here = move.read_back(one["thread"], read)
            if here is None:
                # It is deleted, or T3 can't say so.
                if read()["gone"] != "deleted":
                    raise No("T3 here can't be read")
                continue
        except _FAILS as error:
            said[one["move"]] = waits or _unknown(move.reason(error))
            continue
        if waits:
            said[one["move"]] = waits
        elif not one.get("arrived"):
            said[one["move"]] = _unknown(
                "the thread did not go to the machine that was made ready, so the harness has brought nothing there. Its "
                f"work and its notes still lie here in {one['folder']}"
            )
        else:
            asks[one["machine"]].append((one, here))
    if asks:
        with ThreadPoolExecutor(len(asks)) as pool:
            for more in pool.map(partial(_over_there, config), asks, asks.values()):
                said |= more
    return said


def _over_there(
    config: paths.HarnessPaths, name: str, those: Sequence[_Pair]
) -> dict[str, str]:
    """The answers of one machine, for all threads that have gone there."""
    job = {"do": "spoken", "seconds": _SECONDS}
    job |= {"threads": [one["there"] for one, _ in those]}
    try:
        machine, _ = move.target(config, name)
        there = move.ask(name, machine, job, seconds=2 * _SECONDS)["threads"]
    except _FAILS as error:
        why = move.reason(error)
        there = {one["there"]: {"why": why} for one, _ in those}
    return {
        one["move"]: _compared(name, here, there[one["there"]]) for one, here in those
    }


def _unknown(why: str) -> str:
    return (
        f"Nobody knows whether the old entry in T3 can be deleted: {why.removesuffix('.')}. Keep it for now, `harness move` "
        "compares again."
    )


def _compared(name: str, here: Mapping[str, Any], there: Mapping[str, Any]) -> str:
    if why := there.get("why"):
        return _unknown(why)
    if there["gone"]:
        gone = "was deleted on" if there["gone"] == "deleted" else "has gone on from"
        return _unknown(f"the thread {gone} {name} in the meantime")
    ours: Counter[str] = Counter(here["said"])
    if not (total := ours.total()):
        return _unknown("T3 shows no message of it here")
    only = [
        f"{many:,} of {total:,} messages"
        for many in [(ours - Counter(there["said"])).total()]
        if many
    ]
    if here["pictures"]:
        only.append(f"{here['pictures']:,} picture(s) or other files")
    if only:
        return (
            f"Keep the old entry in T3 as long as anybody needs what lies only there: {' and '.join(only)}. T3 takes the text "
            "of the newest 2,000 messages along, cuts a very long one, and takes no pictures."
        )
    more = "what it did in between, such as its commands and their output"
    if here["notices"]:
        more += f", and {here['notices']:,} notice(s) that T3 wrote itself"
    return (
        f"The old entry in T3 can be deleted: all {total:,} messages in it were compared just now, and {name} has each of "
        f"them. Only {more}, goes with it. T3 never takes that along."
    )


__all__ = ["about"]
