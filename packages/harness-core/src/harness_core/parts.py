"""A set of tests in parts: found once, run side by side as the machine has room, and believed as one.

The set has passed only if every test that was found has exactly one result over all parts. Both ends are in this
file, like those of the trip that carries them (`harness_core.trip`). What a part has shown is sent as soon as it ends.
So a set that breaks off says which tests still have no result.
"""

import json
import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Final, Protocol

from harness_core import fs, pytest_parts, results
from harness_core.errors import HarnessError
from harness_core.run_service import ENDINGS, Outcome, elapsed

MOST: Final = 200
FIND: Final = "find"
# What the whole says if its parts end in different ways: the first of these that any part has.
_FIRST: Final = (
    "cancelled",
    "lost",
    "out_of_memory",
    "timed_out",
    "not_started",
    "no_room",
    "incomplete",
    "finished",
)
# With each of these ends a command may not have begun, and the next one would fare no better.
STOPS: Final = ("cancelled", "not_started", "no_room")
_SHOWN: Final = 200_000


class Place(Protocol):
    """One run in the room. `name` is that of its folder below `parts`."""

    def __call__(
        self,
        name: str,
        argv: list[str],
        *,
        env: dict[str, str],
        label: str,
        begun: Callable[[], None],
    ) -> Outcome: ...


def cut(names: Sequence[str], count: int) -> list[list[str]]:
    """A file stays together unless it has more tests than a part's share.

    Its loading and its set-up are paid once then, and not in every part. Within a part the tests keep their order.
    """
    size = Counter(name.partition("::")[0] for name in names)
    whole = {file for file, tests in size.items() if tests * count <= len(names)}
    at = {name: number for number, name in enumerate(names)}
    parts = pytest_parts.split([*names], whole, [], count)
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
) -> Outcome:
    """Find the tests, cut them, and run the parts. Only one part at a time waits in line.

    The next one joins when that one has started. Otherwise whoever comes a minute later waits for the whole set.
    What comes back is only how the search ended, and the time of all. How the set ended is for the caller to say.
    """
    start, shown = time.monotonic(), threading.Lock()

    def one(
        name: str, label: str, only: Sequence[str], begun: Callable[[], None]
    ) -> tuple[Outcome, str, list[Any]]:
        """One pytest with a home, a temporary folder and a log of its own. Then what it said, and what it changed."""
        part, short = own / "parts" / name, temp / name
        env = {
            "HOME": str(part / "home"),
            "TMPDIR": str(short),
            "HARNESS_RESULTS": str(part / "results"),
        }
        # A list of names goes there in a file, and what it prints into one.
        command = ["sh", "-c", 'exec "$@" >"$0" 2>&1', str(part / "log"), *argv]
        names = own / f"names-{name}"
        env |= {"HARNESS_ONLY": str(names)} if only else {"HARNESS_FIND": "1"}
        try:
            (part / "home").mkdir(parents=True, mode=0o700)
            short.mkdir(mode=0o700)
            names.write_text(json.dumps(only))
            done = place(name, command, env=env, label=label, begun=begun)
        except (HarnessError, OSError) as error:
            # Nothing leaves the room as an error once the command can have begun. So this one never has, but others may.
            why = error.code if isinstance(error, HarnessError) else type(error).__name__  # fmt: skip
            done = Outcome("not_started", reason=why)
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
                    area.remove_tree(folder.name, folder.stat(), stage=True)
        return done, text, changed

    found, text, _ = one(FIND, "finding the tests", (), lambda: None)
    names = all_found(found, text)
    chosen = cut(names, count) if names else []
    say({"parts": chosen, "found": text, "outcome": found.to_dict()})

    def part(number: int, begun: Callable[[], None]) -> Outcome:
        label = f"part {number} of {len(chosen)}"
        done, text, changed = one(str(number), label, chosen[number - 1], begun)
        row = {"part": number, "outcome": done.to_dict(), "rows": text}
        say({**row, "changed": changed})
        return done

    jobs: list[Future[Outcome]] = []
    with ThreadPoolExecutor(max(1, len(chosen))) as pool:
        for number in range(1, len(chosen) + 1):
            free = threading.Event()
            job = pool.submit(part, number, free.set)
            job.add_done_callback(lambda _, free=free: free.set())
            jobs.append(job)
            free.wait()
            # The parts that have not started would fare no better.
            if any(job.done() and job.result().outcome in STOPS for job in jobs):
                break
    for job in jobs:
        job.result()  # An error in one of them is an error of the whole.
    return replace(found, ran_s=max(0.0, round(elapsed(start) - found.waited_s, 3)))


def _show(log: Path, label: str) -> None:
    """What a part printed that did not pass. Its end says why, so a long one is cut at the front."""
    with suppress(OSError), log.open("rb") as stream:
        stream.seek(max(0, log.stat().st_size - _SHOWN))
        with open(1, "wb", closefd=False) as to:
            to.write(f"--- {label}\n".encode() + stream.read())


# --- where they were asked for ----------------------------------------------------------------------------------------


@dataclass
class Gathered:
    """What the parts have shown so far. What does not fit is a ValueError: then nobody knows what has run."""

    found: Outcome | None = None
    parts: list[list[str]] = field(default_factory=list[list[str]])
    rows: list[list[str]] = field(default_factory=list[list[str]])
    wrong: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    ends: dict[int, Outcome] = field(default_factory=dict[int, Outcome])
    changed: set[tuple[str, str]] = field(default_factory=set[tuple[str, str]])

    def take(self, said: Mapping[str, Any]) -> None:
        """What does not fit leaves nothing here. So what fitted before can still be told."""
        if "parts" in said:
            search, text = Outcome.read(said["outcome"]), said["found"]
            cut: list[list[str]] = said["parts"]
            given = sorted(name for part in cut for name in part)
            fits = given == sorted(all_found(search, text)) and all(cut)
            if self.found is not None or not fits:
                raise ValueError
            self.found, self.parts = search, cut
            self.rows = [row for row in results.read(text) if row[0] != "over"]
            return
        number: int = said["part"]
        if number not in range(1, len(self.parts) + 1) or number in self.ends:
            raise ValueError
        rows, end = results.read(said["rows"]), Outcome.read(said["outcome"])
        self.changed |= {(str(side), str(name)) for side, name in said["changed"]}
        self.ends[number] = end
        found = {name for what, name in rows if what == "found"}
        if found and found != {*self.parts[number - 1]}:
            self.wrong.append(("found other tests than it was given", f"part {number}"))
        if not results.whole(rows):
            self.wrong.append(("broke off", f"part {number}"))
        self.rows += [row for row in rows if row[0] not in ("found", "over")]
        if len(self.ends) == len(self.parts):
            self.rows.append(["over", ""])

    def end(self) -> Outcome:
        """How the search and its parts have ended together, from what was shown and from nothing else."""
        assert self.found is not None
        found, ends = self.found, [self.ends[number] for number in sorted(self.ends)]
        if not self.parts:
            none = replace(found, outcome="incomplete", reason="not_all_found")
            return none if found.outcome == "finished" else found
        missing = Outcome("incomplete", reason="part_missing")
        worst = min(ends, key=lambda end: _FIRST.index(end.outcome), default=missing)
        # After such an end no further part is started, so there may be fewer than planned.
        stopped = any(end.outcome in STOPS for end in ends)
        complete = stopped or len(ends) == len(self.parts)
        if not complete and worst.outcome == "finished":
            worst = missing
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
            waited_s=found.waited_s,
            ended=found.ended and complete and all(end.ended for end in ends),
            looked=complete and all(end.looked for end in ends),
        )

    def judge(self) -> dict[str, Any]:
        """All parts as one run. `rest` are the tests without a result."""
        seen = results.judge(self.rows)
        failed = {*seen["not_passed"]}
        told = ("outcome", "exit_code", "reason", "waited_s", "ran_s")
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
                }
                for number, end in sorted(self.ends.items())
            ],
        }
