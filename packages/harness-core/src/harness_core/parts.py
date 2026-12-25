"""A set of tests in parts: found once, run side by side as the machine has room, and believed as one.

The set has passed only if every test that was found has exactly one result over all parts. Both ends are in this
file, like those of the trip that carries them (`harness_core.trip`). What a part has shown is sent as soon as it ends.
So a set that breaks off says which tests still have no result.
"""

import json
import os
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field, replace
from functools import partial
from heapq import heapreplace
from itertools import count as count_from
from pathlib import Path
from statistics import median
from types import MappingProxyType
from typing import Any, Final, Protocol

from harness_core import fs, results
from harness_core.errors import HarnessError
from harness_core.run_service import (
    ENDINGS,
    OUTCOME,
    USAGE,
    Outcome,
    Stop,
    elapsed,
    exactly,
    never_made,
    nothing,
)

MOST: Final = 200
# No test is free, also if its time says so.
_LEAST_S: Final = 0.001
# A test that takes no longer is a quick one. Those are five out of six here, and take a fifth of the time.
_QUICK_S: Final = 0.5
# So much longer the longest part may get for having the quick tests in front.
_UNEVEN: Final = 1.2
FIND: Final = "find"
# The reason of a part for which no start was ever sent off.
NOT_TRIED: Final = "not_tried"
# The reason of a place that was given back, because nobody said in time which part it was for.
LATE: Final = "names_timed_out"
# What the whole says if its parts end in different ways: the first of these that any part has.
_FIRST: Final = (
    "cancelled",
    "lost",
    "out_of_memory",
    "timed_out",
    "not_started",
    "no_room",
    NOT_TRIED,
    "incomplete",
    "finished",
)
# With each of these ends a command may not have begun, and the next one would fare no better.
STOPS: Final = ("cancelled", "not_started", "no_room")
# The form of what is said of a set: which tests are in which part, and how one part has ended.
_PLAN: Final = {"parts": [[""]], "found": "", "outcome": OUTCOME}
_PART: Final = {"part": 0, "outcome": OUTCOME, "rows": "", "changed": [["", ""]]}
_SHOWN: Final = 200_000


class Place(Protocol):
    """One run in the room. `name` is that of its folder below `parts`. With `names` it waits for that file before the
    command begins, and does not begin if the file has none. `mine` ends this one alone."""

    def __call__(
        self,
        name: str,
        argv: list[str],
        *,
        env: dict[str, str],
        label: str,
        begun: Callable[[], None],
        names: Path | None = None,
        mine: Stop | None = None,
    ) -> Outcome: ...


class Turn:
    """A set that several machines share. Whoever holds a place here asks for which part it is, and not before.

    So no part belongs to a machine that has no room for it, and a slow one simply asks less often. If there is none
    now, one may still come back from a machine that goes away. So nobody leaves before the set is `over`.
    """

    def __init__(self, ask: Callable[[int], None]) -> None:
        self.ask, self.lock = ask, threading.Lock()
        self.answers: dict[int, Future[int]] = {}
        self.some, self.over = threading.Event(), Stop()
        self.some.set()
        self.over.then(self.some.set)

    def next(self, slot: int) -> int:
        """The number of the part for this place, or 0 if there is none for it."""
        with self.lock:
            answer = self.answers[slot] = Future[int]()
            if self.over.is_set():
                return 0
        self.ask(slot)
        return answer.result()

    def hear(self, kind: bytes, body: bytes) -> None:
        """What the caller says, in the order in which it was said."""
        if kind == b"o":
            self.over.set()
        elif kind == b"m":
            self.some.set()
        else:
            slot, number = json.loads(body)
            if not number and not self.over.is_set():
                self.some.clear()
            self.answers[slot].set_result(number)

    def end(self) -> None:
        """Nobody answers any more."""
        self.over.set()
        with self.lock:
            for answer in self.answers.values():
                if not answer.done():
                    answer.set_result(0)


def cut(
    names: Sequence[str],
    count: int,
    seconds: Mapping[str, float] = MappingProxyType({}),
) -> list[list[str]]:
    """Parts that take about as long as each other: first those with the quick tests, then the others, the longest first.

    So an error is most often seen early, and nobody waits for a long part that began last. Of the nine red runs of
    December 2026 six had one in a quick test. Which tests are near a change says less: for a release nearly all are.
    A test without a time is new, or has never passed. So it goes with the quick ones.

    `seconds` says how long a test took before. One without a time counts like the middle one, and without any time all
    count the same. A wrong time makes a part longer and loses no test.

    A file stays together unless it takes longer than a part's share. Then it is cut into pieces of that length, so its
    loading and its set-up are paid once for each piece. Within a part the tests keep their order.
    """
    known = [seconds[name] for name in names if name in seconds]
    usual = median(known) if known else 1.0
    cost = {name: max(seconds.get(name, usual), _LEAST_S) for name in names}
    # Asked once for each test, so that no time, whatever it is, can leave one out.
    quick, others = list[str](), list[str]()
    for name in names:
        (others if seconds.get(name, 0.0) > _QUICK_S else quick).append(name)
    whole = _even(names, count, cost)
    if known and quick and others and count > 1:
        early, late = (sum(cost[name] for name in some) for some in (quick, others))
        first = min(range(1, count), key=lambda n: max(early / n, late / (count - n)))
        split = _even(quick, first, cost) + _even(others, count - first, cost)

        def longest(cut: list[list[str]]) -> float:
            return max(sum(cost[name] for name in part) for part in cut)

        if longest(split) <= _UNEVEN * longest(whole):
            return split
    return whole


def _even(
    names: Sequence[str], count: int, cost: Mapping[str, float]
) -> list[list[str]]:
    share = sum(cost[name] for name in names) / count
    files: dict[str, list[str]] = {}
    for name in names:
        files.setdefault(name.partition("::")[0], []).append(name)
    pieces: list[tuple[float, list[str]]] = []
    for tests in files.values():
        took, piece = 0.0, list[str]()
        for name in tests:
            if piece and took + cost[name] > share:
                pieces.append((took, piece))
                took, piece = 0.0, []
            took += cost[name]
            piece.append(name)
        pieces.append((took, piece))
    pieces.sort(key=lambda one: -one[0])
    parts = [list[str]() for _ in range(min(count, len(pieces)))]
    shortest = [(0.0, number) for number in range(len(parts))]
    for took, piece in pieces:
        before, number = shortest[0]
        parts[number] += piece
        heapreplace(shortest, (before + took, number))
    at = {name: number for number, name in enumerate(names)}
    parts.sort(key=lambda part: -sum(cost[name] for name in part))
    return [sorted(part, key=at.__getitem__) for part in parts]


def all_found(found: Outcome, text: str) -> list[str]:
    """The tests, if really all are found: each of them once, nothing else, and nobody of the search is still there."""
    rows = results.read(text)
    names = [name for said, name in rows if said == "found"]
    good = found.exit_code == 0 and found.outcome == "finished" and found.ended
    good = good and results.whole(rows) and len({*names}) == len(rows) - 1
    return names if good else []


# --- where they run ---------------------------------------------------------------------------------------------------


def run(
    argv: Sequence[str],
    count: int,
    *,
    own: Path,
    temp: Path,
    place: Place,
    say: Callable[[Mapping[str, Any]], None],
    seconds: Mapping[str, float] = MappingProxyType({}),
    turn: Turn | None = None,
) -> Outcome:
    """Find the tests, cut them, and run the parts. Only one part at a time waits in line.

    The next one joins when that one has started. Otherwise whoever comes a minute later waits for the whole set.
    With a `turn` other machines run parts of the same set. Then a place waits in line, and gets its part when it has room.
    `seconds` has the time of a test under what `results.timed` makes of its name.

    What comes back is only how the search ended, and the time of all. How the set ended is for the caller to say. So
    he hears of every part, also of one that was never tried. Of one that he does not hear of, nobody knows anything.
    """
    start, shown = time.monotonic(), threading.Lock()

    def one(
        name: str,
        label: str,
        only: Sequence[str] | None,
        begun: Callable[[], None],
        **more: Any,
    ) -> tuple[Outcome, str, list[Any]]:
        """One pytest with a home, a temporary folder and a log of its own. Then what it said, and what it changed.

        Which tests it is for is in a file. Without `only` somebody writes that later.
        """
        part, short = own / "parts" / name, temp / name
        env = {
            "HOME": str(part / "home"),
            "TMPDIR": str(short),
            "HARNESS_RESULTS": str(part / "results"),
        }
        # A list of names goes there in a file, and what it prints into one.
        command = ["sh", "-c", 'exec "$@" >"$0" 2>&1', str(part / "log"), *argv]
        names = own / f"names-{name}"
        env |= {"HARNESS_FIND": "1"} if name == FIND else {"HARNESS_ONLY": str(names)}
        try:
            (part / "home").mkdir(parents=True, mode=0o700)
            short.mkdir(mode=0o700)
            if only is not None:
                names.write_text(json.dumps(only))
            done = place(name, command, env=env, label=label, begun=begun, **more)
        except (HarnessError, OSError) as error:
            # Nothing leaves the room as an error once the command can have begun. So this one never has, but others may.
            done = never_made(error)
        text, changed = "", list[Any]()
        try:
            if (part / "results").exists():
                text = (part / "results").read_text()
            if (part / "look").exists():
                changed = json.loads((part / "look").read_text())
        except OSError, ValueError:
            done = replace(done, looked=False)
        if done.exit_code != 0 or done.outcome != "finished":
            with shown:
                _show(part / "log", label)
        for folder in (part / "home", short) if done.ended else ():
            # What stays goes with the trip.
            with suppress(HarnessError, OSError):
                with fs.SafeDir.open(folder.parent, root=folder.parent) as area:
                    area.remove_tree(folder.name, folder.stat(), stage=True, shut=True)
        return done, text, changed

    found, text, _ = one(FIND, "finding the tests", (), lambda: None)
    if found.outcome in STOPS:
        return found  # There is no plan, and this says why.
    names = all_found(found, text)
    both = ((name, seconds.get(results.timed(name))) for name in names)
    chosen = cut(names, count, {name: s for name, s in both if s is not None})
    say({"parts": chosen, "found": text, "outcome": found.to_dict()})

    def part(begun: Callable[[], None], number: int) -> Outcome:
        label = f"part {number} of {len(chosen)}"
        done, text, changed = one(str(number), label, chosen[number - 1], begun)
        tell(number, done, text, changed)
        return done

    def shared(turn: Turn, begun: Callable[[], None], slot: int) -> Outcome:
        """The same for a place whose part is not known before it has room. What it returns is only for the loop below."""
        names, given = own / f"names-{slot}", Future[int]()
        mine, held, lock = Stop(), threading.Event(), threading.Lock()

        def over() -> None:
            with lock:
                if not held.is_set():
                    mine.set()

        def has_room() -> None:
            with lock:
                held.set()
            # Beside this, because whoever has begun a run has to look after it.
            threading.Thread(target=ask, daemon=True).start()

        def ask() -> None:
            number = 0
            try:
                number = turn.next(slot)
                late = names.with_name(f"{names.name}.late")
                late.write_text(json.dumps(chosen[number - 1] if number else []))
                os.rename(late, names)
            finally:
                given.set_result(number)
                begun()

        turn.over.then(over)
        label = f"one of {len(chosen)} parts"
        more = {"names": names, "mine": mine}
        done, text, changed = one(str(slot), label, None, has_room, **more)
        if not held.is_set() and not turn.over.is_set():
            return done  # It got no room, or was stopped.
        number = given.result() if held.is_set() else 0
        if number:
            tell(number, done, text, changed)
        # There was no part for it, or the answer came too late. Neither says anything about the next one.
        return done if number and done.reason != LATE else Outcome("incomplete")

    def tell(number: int, done: Outcome, text: str, changed: list[Any]) -> None:
        row = {"part": number, "outcome": done.to_dict(), "rows": text}
        say({**row, "changed": changed})

    jobs: list[Future[Outcome]] = []
    begin = partial(shared, turn) if turn else part
    with ThreadPoolExecutor(len(chosen) + 1) as pool:
        for number in count_from(1) if turn else range(1, len(chosen) + 1):
            if turn:
                turn.some.wait()
                if turn.over.is_set() or not chosen:
                    break
            free = threading.Event()
            job = pool.submit(partial(begin, free.set, number))
            job.add_done_callback(lambda _, free=free: free.set())
            jobs.append(job)
            free.wait()
            # The parts that have not started would fare no better.
            if any(job.done() and job.result().outcome in STOPS for job in jobs):
                break
    ends = [job.result() for job in jobs]  # An error in one of them is an error of all.
    if turn:
        # Why this machine did not go on, if it did not. What it has run was told.
        return next((end for end in ends if end.outcome in STOPS), found)
    for number in range(len(jobs) + 1, len(chosen) + 1):
        tell(number, nothing("not_started", NOT_TRIED), "", [])
    return replace(found, ran_s=max(0.0, round(elapsed(start) - found.waited_s, 3)))


def _show(log: Path, label: str) -> None:
    """What a part printed that did not pass. Its end says why, so a long one is cut at the front."""
    with suppress(OSError), log.open("rb") as stream:
        stream.seek(max(0, log.stat().st_size - _SHOWN))
        with open(1, "wb", closefd=False) as to:
            to.write(f"--- {label}\n".encode() + stream.read())


# --- where they were asked for ----------------------------------------------------------------------------------------


def _rank(end: Outcome) -> int:
    """Where this end stands in `_FIRST`. One that was never tried says less than any that was."""
    untried = end.outcome == "not_started" and end.reason == NOT_TRIED
    return _FIRST.index(NOT_TRIED if untried else end.outcome)


@dataclass
class Gathered:
    """What the parts have shown so far. What does not fit is a ValueError: then nobody knows what has run."""

    found: Outcome | None = None
    parts: list[list[str]] = field(default_factory=list[list[str]])
    rows: list[list[str]] = field(default_factory=list[list[str]])
    wrong: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    ends: dict[int, Outcome] = field(default_factory=dict[int, Outcome])
    changed: set[tuple[str, str]] = field(default_factory=set[tuple[str, str]])
    # The parts that something in `wrong` is said of.
    doubted: set[int] = field(default_factory=set[int])

    def take(self, said: Any) -> None:
        """What does not fit leaves nothing here. So what fitted before can still be told."""
        if self.found is None and exactly(said, _PLAN):
            found, text = Outcome.read(said["outcome"]), said["found"]
            plan: list[list[str]] = said["parts"]
            given = sorted(name for part in plan for name in part)
            fits = given == sorted(all_found(found, text)) and all(plan)
            # A search that ends like this sends no plan. And what never began has not found anything.
            if not fits or found.outcome in STOPS:
                raise ValueError
            self.found, self.parts = found, plan
            self.rows = [row for row in results.read(text) if row[0] != "over"]
            return
        if not exactly(said, _PART) or said["part"] in self.ends:
            raise ValueError
        number, end = said["part"], Outcome.read(said["outcome"])
        rows, changed = results.read(said["rows"]), {(a, b) for a, b in said["changed"]}
        # What never began has no results.
        if not 1 <= number <= len(self.parts) or (end.never_began and rows):
            raise ValueError
        self.ends[number] = end
        self.changed |= changed
        if any(side != "only in the folder" for side, _ in changed):
            self.doubted.add(number)
        self.rows += [row for row in rows if row[0] not in ("found", "over")]
        if len(self.ends) == len(self.parts):
            self.rows.append(["over", ""])
        if not end.never_began:
            # The same rule as for one run, asked with what this part was given. A test without a result is named below.
            here, found = (
                f"part {number}",
                {name for what, name in rows if what == "found"},
            )
            for what, name in results.judge(rows)["wrong"]:
                if what != "no result":
                    self.wrong.append((what, f"{name} in {here}" if name else here))
                    self.doubted.add(number)
            if found and found != {*self.parts[number - 1]}:
                self.wrong.append(("found other tests than it was given", here))
                self.doubted.add(number)

    def give_up(self, number: int, end: Outcome) -> None:
        """Nobody will run this part any more. `end` says how far somebody came with it, if anybody did."""
        self.ends[number] = end
        if len(self.ends) == len(self.parts):
            self.rows.append(["over", ""])

    def end(self) -> Outcome:
        """How the search and its parts have ended together, from what was shown and from nothing else."""
        assert self.found is not None
        found, ends = self.found, [self.ends[number] for number in sorted(self.ends)]
        if not self.parts:
            none = replace(found, outcome="incomplete", reason="not_all_found")
            return none if found.outcome == "finished" else found
        if len(ends) < len(self.parts):
            # The others may be running. So of what was heard only an end that is worse than that still counts.
            ends = [end for end in ends if end.outcome in _FIRST[:4]]
            ends.append(Outcome("incomplete", reason="part_missing"))
        worst = min(ends, key=_rank)
        if worst.never_began and not all(end.never_began for end in ends):
            # It would say that nothing of the whole has run.
            how = "cancelled" if worst.outcome == "cancelled" else "incomplete"
            worst = replace(worst, outcome=how, reason=f"part_{worst.outcome}")
        codes = [end.exit_code for end in ends if end.exit_code]
        if ENDINGS[worst.outcome][0] is False:
            codes = []  # Beside such an end a code would be read as one.
        return replace(
            worst,
            exit_code=codes[0] if codes else worst.exit_code,
            run=found.run,
            cpu_us=None,
            peak_bytes=None,
            waited_s=found.waited_s,
            ended=found.ended and all(end.ended for end in ends),
            looked=all(end.looked for end in ends),
        )

    def judge(self) -> dict[str, Any]:
        """All parts as one run. `rest` are the tests without a result."""
        seen = results.judge(self.rows)
        failed = {*seen["not_passed"]}
        told = ("outcome", "exit_code", "reason", "waited_s", "ran_s", *USAGE)

        good = {
            name for what, name in self.rows if what in ("passed", "skipped")
        } - failed

        def again(number: int, end: Outcome) -> dict[str, list[str]]:
            """The next run is cut in another way. So whoever wants a part once more has to know what was in it."""
            given = self.parts[number - 1]
            ended = end.outcome == "finished" and end.exit_code == 0 and end.looked
            passed = ended and number not in self.doubted and good.issuperset(given)
            return {} if passed else {"given": given}

        return {
            **seen,
            "wrong": sorted([*seen["wrong"], *self.wrong]),
            "rest": [name for what, name in seen["wrong"] if what == "no result"],
            "of": len(self.parts),
            "parts": [
                {
                    "part": number,
                    "tests": len(self.parts[number - 1]),
                    "failed": len(failed.intersection(self.parts[number - 1])),
                    **{key: getattr(end, key) for key in told},
                    **again(number, end),
                }
                for number, end in sorted(self.ends.items())
            ],
        }


class Queue:
    """The parts of one set for several machines, the longest first. Each belongs to one that has room for it."""

    def __init__(self) -> None:
        self.lock, self.shown = threading.Lock(), Gathered()
        self.left, self.given = list[int](), dict[int, str]()
        # What each machine has found, and which part was at work on one that went away, with how that ended.
        self.plans, self.broke = dict[str, Gathered](), list[tuple[int, str, Outcome]]()
        self.all_in = Stop()
        self.more: list[Callable[[], None]] = []

    @property
    def others(self) -> set[str]:
        """Who has found other tests than those that are shared out."""
        first = self.shown.parts
        return {name for name, plan in self.plans.items() if first and plan.parts != first}  # fmt: skip

    @property
    def missed(self) -> set[str]:
        """The tests that somebody has found and that are in no part."""
        plans = [self.shown, *self.plans.values()]
        shared, *found = [{n for part in plan.parts for n in part} for plan in plans]
        return set[str]().union(*found) - shared

    def back(self, *numbers: int) -> None:
        """These have not run, or nobody will ever hear how. Whoever has room next gets them. Asked with the lock held."""
        self.left = sorted({*self.left, *numbers})
        for number in numbers:
            del self.given[number]

    def again(self) -> None:
        """Wake those who were told that there is none now."""
        for tell in self.more:
            tell()

    def open(self, name: str) -> set[int]:
        """The parts that this machine was given and has not told the end of."""
        return {n for n, to in [*self.given.items()] if to == name} - {*self.shown.ends}

    def gone(self, name: str, end: Outcome) -> None:
        """This machine tells nothing more. What it has not told, it gives back. That may have run in part.

        Each part is given again only once. If the next machine goes away with it too, it may be the part that does it.
        """
        with self.lock:
            left, before = self.open(name), {number for number, *_ in self.broke}
            self.broke += [(number, name, end) for number in sorted(left)]
            self.back(*left)
            for number in left & before:
                self.left.remove(number)
                self.shown.give_up(number, end)
            over = len(self.shown.ends) == len(self.shown.parts)
        if left - before:
            self.again()
        if over and left:
            self.all_in.set()


class Share:
    """What one of these machines says and gets. What does not fit is a ValueError."""

    def __init__(self, queue: Queue, name: str) -> None:
        self.queue, self.name = queue, name

    @property
    def planned(self) -> bool:
        return self.name in self.queue.plans

    @property
    def over(self) -> bool:
        """There will never be a part for it, because it has found other tests."""
        with self.queue.lock:
            return self.name in self.queue.others

    @property
    def so_far(self) -> Gathered:
        """What all machines have told until now, for whoever reads it while they go on telling."""
        with self.queue.lock:
            shown = self.queue.shown
            return replace(shown, rows=[*shown.rows], ends={**shown.ends})

    def take(self, said: Any) -> None:
        """Its plan, or how one of its parts has ended."""
        queue = self.queue
        with queue.lock:
            if exactly(said, _PLAN):
                self._plan(said)
                return
            # Only whoever was given a part can say how it went, and only once.
            if not exactly(said, _PART) or said["part"] not in queue.open(self.name):
                raise ValueError
            never = Outcome.read(said["outcome"]).never_began
            if never and results.read(said["rows"]):
                raise ValueError
            if never:
                queue.back(said["part"])
            else:
                queue.shown.take(said)
            over = len(queue.shown.ends) == len(queue.shown.parts)
        if never:
            queue.again()
        if over:
            queue.all_in.set()

    def _plan(self, said: Any) -> None:
        if self.planned:
            raise ValueError
        queue, mine = self.queue, Gathered()
        mine.take(said)
        queue.plans[self.name] = mine
        # The first plan is shared out. One without tests only counts if nobody finds any, and then it says why.
        if queue.shown.found is None or (mine.parts and not queue.shown.parts):
            queue.shown = mine
            queue.left = [*range(1, len(mine.parts) + 1)]

    def next(self) -> int:
        """The next part, which is this machine's from now on, or 0 if there is none for it now."""
        queue = self.queue
        with queue.lock:
            if not self.planned or self.name in queue.others or not queue.left:
                return 0
            number = queue.left.pop(0)
            queue.given[number] = self.name
            return number
