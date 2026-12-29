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

NOT_NEEDED: Final = "not_needed"
OTHER_TESTS: Final = "other_tests"
NOT_CLEARED: Final = "clean_up_not_heard"
_ALONE_S: Final = trip.SILENCE_S + 15.0
_LEAVE_S: Final = 10.0


@dataclass
class _Trip:
    stop: Stop
    share: parts.Share
    ended: Arrival | None = None
    ran: list[int] = field(default_factory=list[int])


@dataclass(frozen=True)
class Spread:
    arrival: Arrival
    ends: Mapping[str, Outcome]
    ran: Mapping[str, list[int]]
    broke: Mapping[str, list[int]]


def travel(
    machines: Mapping[str, Machine],
    go: Callable[..., Arrival],
    *,
    may: Callable[[str], Machine],
    stop: Stop,
    tell: Callable[[str, str], None],
) -> Spread:
    start, queue = time.monotonic(), parts.Queue()
    trips = {name: _Trip(Stop(), parts.Share(queue, name)) for name in machines}

    def over(one: _Trip) -> None:
        if not one.share.planned:
            one.stop.set()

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
        until = time.monotonic() + _ALONE_S * (not ended.outcome.ended)
        while queue.open(name) and time.monotonic() < until and not stop.wait(0.1):
            if all(other is one or other.ended for other in trips.values()):
                break
        why = ended.outcome.reason
        one.ended = ended
        queue.gone(name, Outcome("cancelled") if stop.is_set() else Outcome("lost", reason=why))  # fmt: skip

    threads = dict[str, threading.Thread]()
    for name, one in trips.items():
        stop.then(one.stop.set)
        queue.all_in.then(partial(over, one))
        threads[name] = threading.Thread(target=run, args=(name, one), daemon=True)
        threads[name].start()
    while not queue.all_in.is_set() and any(t.is_alive() for t in threads.values()):
        time.sleep(0.1)
    until = time.monotonic() + _LEAVE_S
    with queue.lock:
        had = {*queue.given.values()}
    for name in had:
        threads[name].join(max(0.0, until - time.monotonic()))
    return _together(trips, queue, stop, elapsed(start))


def _together(
    trips: Mapping[str, _Trip], queue: parts.Queue, stop: Stop, ran_s: float
) -> Spread:
    with queue.lock:
        shown, given = queue.shown, dict(queue.given)
        ran = {name: sorted(n for n, to in given.items() if to == name) for name in trips}  # fmt: skip
        broke = {name: sorted(n for n, at, _ in queue.broke if at == name) for name in trips}  # fmt: skip
        ends = {name: _end(name, one, queue, stop) for name, one in trips.items()}
        if shown.found is None:
            return Spread(_nobody(trips, ends), ends, ran, broke)
        lost = {number: end for number, _, end in queue.broke}
        for number in range(1, len(shown.parts) + 1):
            if number not in given and number not in shown.ends:
                shown.give_up(number, lost.get(number) or _untried(ends, stop))
        shown.rows[:0] = [["found", name] for name in sorted(queue.missed)]
        had = [name for name in trips if ran[name] or broke[name]] or [*queue.plans]
        known = [one.ended for name in had if (one := trips[name]).ended]
        changed = {row for one in known for row in one.changed} | shown.changed
        seen = shown.judge()
        for row in seen["parts"]:
            row["on"] = given.get(row["part"], "")
        removed = len(known) == len(had) and all(one.outcome.removed for one in known)
        outcome = replace(shown.end(), ran_s=round(ran_s, 3), removed=removed)
        whole = [one for one in known if one.outcome.outcome != "lost"]
        arrival = replace(
            whole[0] if whole else Arrival(outcome),
            outcome=trip.worth(outcome, changed, seen),
            changed=tuple(sorted(changed)),
            tests=seen,
        )
        return Spread(arrival, ends, ran, broke)


def _nobody(trips: Mapping[str, _Trip], ends: Mapping[str, Outcome]) -> Arrival:
    ended = [one.ended for one in trips.values() if one.ended]
    told = [one for one in ended if one.outcome.reason != trip.NOT_SHARED] or ended
    first = told[0] if told else Arrival(next(iter(ends.values())))
    if first.outcome.outcome == "finished":
        wrong = replace(first.outcome, outcome="incomplete", reason="not_all_found")
        return replace(first, outcome=wrong)
    return first


def _end(name: str, one: _Trip, queue: parts.Queue, stop: Stop) -> Outcome:
    mine = queue.plans.get(name)
    if mine and not mine.parts:
        return mine.end()
    if name in queue.others:
        return Outcome("incomplete", reason=OTHER_TESTS)
    if not one.ended and name in queue.given.values():
        return Outcome("finished", 0, reason=NOT_CLEARED)
    ended = one.ended.outcome if one.ended else nothing("cancelled")
    if ended.outcome == "cancelled" and not stop.is_set():
        return nothing("cancelled", NOT_NEEDED)
    return ended


def _untried(ends: Mapping[str, Outcome], stop: Stop) -> Outcome:
    if stop.is_set():
        return nothing("cancelled", "before_the_command")
    full = [end for end in ends.values() if end.outcome == "no_room"]
    return nothing("no_room", full[0].reason) if full else nothing("not_started", parts.NOT_TRIED)  # fmt: skip
