"""One set of tests on several machines at once, with one verdict.

Each machine gets the content and finds the tests itself. All cut them in the same way, so all have the same parts. A part
is given to whoever has room for it, and to nobody else (`harness_core.parts.Queue`). The set has passed only if every test
that anybody has found has exactly one result over all parts, wherever they ran.
"""

import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Final

from harness_core import parts, trip
from harness_core.errors import HarnessError
from harness_core.run_service import Outcome, Stop, elapsed, never_made, nothing
from harness_core.trip import Arrival, Machine

# Why a machine has run nothing, though nothing went wrong there.
NOT_NEEDED: Final = "not_needed"
OTHER_TESTS: Final = "other_tests"
# After its line broke, the other end ends its run by itself. So long until nobody can be at work there any more.
_ALONE_S: Final = trip.SILENCE_S + 15.0
# For the word that its folder was removed. The verdict stands by then.
_LEAVE_S: Final = 10.0


@dataclass
class _Trip:
    """How it went on one machine. `ended` is None as long as nobody knows."""

    stop: Stop
    share: parts.Share
    ended: Arrival | None = None
    ran: list[int] = field(default_factory=list[int])


@dataclass(frozen=True)
class Spread:
    """`arrival` is the whole set, `ends` how it went on each machine, and `ran` which parts it had."""

    arrival: Arrival
    ends: Mapping[str, Outcome]
    ran: Mapping[str, list[int]]


def travel(
    machines: Mapping[str, Machine],
    go: Callable[..., Arrival],
    *,
    may: Callable[[str], Machine],
    stop: Stop,
    tell: Callable[[str, str], None],
) -> Spread:
    """`go` is a trip with everything but the machine. Whoever has no room is not waited for once all parts have ended."""
    start, queue = time.monotonic(), parts.Queue()
    trips = {name: _Trip(Stop(), parts.Share(queue, name)) for name in machines}

    def over(one: _Trip) -> None:
        if not one.share.planned:
            one.stop.set()  # It still waits, or looks for the tests, and there is nothing left to do.

    def run(name: str, one: _Trip) -> None:
        try:
            ended = go(
                machines[name],
                may=partial(may, name),
                shared=one.share,
                stop=one.stop,
                tell=partial(tell, name),
            )
        except (HarnessError, OSError) as error:
            ended = Arrival(never_made(error))
        if not ended.outcome.ended and queue.open(name):
            stop.wait(_ALONE_S)
        queue.gone(name)
        one.ended = ended

    threads = dict[str, threading.Thread]()
    for name, one in trips.items():
        stop.then(one.stop.set)
        queue.all_in.then(partial(over, one))
        threads[name] = threading.Thread(target=run, args=(name, one), daemon=True)
        threads[name].start()
    while not queue.all_in.is_set() and any(t.is_alive() for t in threads.values()):
        time.sleep(0.1)
    until = time.monotonic() + _LEAVE_S
    for name, thread in threads.items():
        if name in queue.given.values():
            thread.join(max(0.0, until - time.monotonic()))
    return _together(trips, queue, stop, elapsed(start))


def _together(
    trips: Mapping[str, _Trip], queue: parts.Queue, stop: Stop, ran_s: float
) -> Spread:
    """One end for all, by the rule of a set on one machine."""
    with queue.lock:
        shown, given = queue.shown, dict(queue.given)
        ran = {name: sorted(n for n, to in given.items() if to == name) for name in trips}  # fmt: skip
        ends = {name: _end(name, one, queue, stop) for name, one in trips.items()}
        first = next((one.ended for one in trips.values() if one.ended), None)
        if shown.found is None:
            # Nobody has found any test. The first machine says why.
            return Spread(first or Arrival(next(iter(ends.values()))), ends, ran)
        for number in range(1, len(shown.parts) + 1):
            if number not in given:
                shown.give_up(number, _untried(ends, stop))
        shown.rows[:0] = [["found", name] for name in sorted(queue.missed)]
        helped = [one.ended for name, one in trips.items() if ran[name]]
        known = [one for one in helped if one is not None]
        changed = {row for one in known for row in one.changed} | shown.changed
        seen = shown.judge()
        for row in seen["parts"]:
            row["on"] = given.get(row["part"], "")
        outcome = replace(
            shown.end(),
            ran_s=round(ran_s, 3),
            removed=len(known) == len(helped) and all(one.outcome.removed for one in known),
        )  # fmt: skip
        arrival = replace(
            known[0] if known else Arrival(outcome),
            outcome=trip.worth(outcome, changed, seen),
            changed=tuple(sorted(changed)),
            tests=seen,
        )
        return Spread(arrival, ends, ran)


def _end(name: str, one: _Trip, queue: parts.Queue, stop: Stop) -> Outcome:
    """How it went there, for a person. One that was not needed has done nothing wrong."""
    if name in queue.others:
        return Outcome("incomplete", reason=OTHER_TESTS)
    ended = one.ended.outcome if one.ended else nothing("cancelled")
    if ended.outcome == "cancelled" and not stop.is_set():
        return nothing("cancelled", NOT_NEEDED)
    return ended


def _untried(ends: Mapping[str, Outcome], stop: Stop) -> Outcome:
    """Why nobody has run a part: somebody wanted to stop, or no machine had room for it any more."""
    if stop.is_set():
        return nothing("cancelled", "before_the_command")
    full = [end for end in ends.values() if end.outcome == "no_room"]
    return nothing("no_room", full[0].reason) if full else nothing("not_started", parts.NOT_TRIED)  # fmt: skip
