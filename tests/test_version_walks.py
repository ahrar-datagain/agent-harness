"""Random histories, and what is right in each worked out here a second time.

Lists, runs, hours, wrong clocks and people come at random, for two lines at once. The real
look, the real words and the real SQL of both stores work on them, in memory. What is right
comes from all that ever happened, with a clock of its own: `yes`, `no`, or `open` where a run
that is gone or a clock that was wrong leaves it open.

`HARNESS_WALKS=5000` tries many of them, and `HARNESS_WALKS_SEED` other ones."""

# pyright: reportPrivateUsage=false

import json
import os
import random
import re
import sqlite3
from collections.abc import Callable, Generator
from contextlib import closing, contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import cache
from typing import Any

import pytest

from harness_core import (
    catalog,
    line_versions,
    selection,
    t3_runs,
    version_news,
    version_trials,
)
from harness_core.errors import HarnessError
from harness_core.line_versions import Record

from .test_version_upgrade import REFUSED

type Names = dict[str, str]  # a version, and "yes" or "old"

HOUR, DAY = 3600, 86400
START = datetime(2026, 12, 1, tzinfo=UTC).timestamp()
LINES = {"sky-astra": "sky-{}-astra{}", "sun-sol": "sun-{}-sol{}"}
# From the oldest to the newest one. Two have the same number and a date, and the one
# without a date goes along with the last of them.
VERSIONS = ["1.1", "1.2", "1.3", "1.4 20261201", "1.4 20261202", "1.4"]


def full(line: str, version: str) -> str:
    number, _, date = version.partition(" ")
    return LINES[line].format(number, f"-{date}" if date else "")


def newer(a: str, b: str) -> bool:
    """Whether a is known to be newer than b."""
    (one, _, date), (two, _, other) = a.partition(" "), b.partition(" ")
    return one > two or (one == two and "" not in (date, other) and date > other)


@dataclass
class Run:
    id: str
    line: str
    version: str
    shows: str  # ended, clean, broke, dead or none
    at: float
    event: int
    off: bool  # by a clock that was wrong
    gone: bool = False
    hidden: bool = False  # T3 shows it otherwise for a moment
    corrected: bool = False


@dataclass
class Known:
    """One version, as this test remembers it."""

    begun: int  # the event of its first sight, or since a person took it back in
    clock: float
    forgiven: int = -1
    passed: str = "no"
    failed: str = "no"
    shaky: bool = False  # a wrong clock had a part in it


@dataclass
class Truth:
    """One line, as this test remembers it."""

    listed: Names | None = field(default_factory=dict[str, str])
    last: Names = field(default_factory=dict[str, str])
    known: dict[str, Known] = field(default_factory=dict[str, Known])
    queue: list[str] = field(default_factory=list[str])
    sure: bool = True  # that the queue is in the right order
    left: dict[str, str] = field(default_factory=dict[str, str])
    choice: tuple[str, str, str] | None = None  # the version, the word and by whom

    def right(self, listed: Names | None) -> tuple[str | None, str, list[str]] | None:
        """What has to answer, why, and what has to be on trial. None where it is open."""
        names = self.last if listed is None else listed
        pool = [m for m in names if m not in self.left]
        what = {m: self.known.get(m, Known(0, 0)) for m in names}
        if "open" in {x for m in pool for x in (what[m].passed, what[m].failed)}:
            return None

        def rank(m: str) -> tuple[Any, ...]:
            if what[m].failed == "yes":
                return 2, -VERSIONS.index(m)
            if what[m].passed == "yes":
                return 0, -VERSIONS.index(m)
            place = self.queue.index(m) if m in self.queue else 99
            return 1, names[m] == "old", place, -VERSIONS.index(m)

        chosen = self.choice if self.choice and self.choice[0] in names else None
        if chosen:
            answer, why = chosen[0], "chosen"
        elif pool:
            answer = min(pool, key=rank)
            why = {0: "passed", 1: "untried", 2: "failed"}[int(rank(answer)[0])]
        else:
            return None, "left", []
        if why == "untried" and not self.sure:
            return None
        if listed is None or (chosen and chosen[1] == "pin"):
            return answer, why, []
        trial = {
            m.partition(" ")[0]: m  # the last one of each number
            for m in VERSIONS
            if m in pool and m in self.known and names[m] == "yes"
            if rank(m)[0] == 1 and newer(m, answer)
        }
        return answer, why, list(trial.values())[::-1]


@cache
def _model(slug: str, old: bool) -> Any:
    return catalog._model({"slug": slug, "isLegacy": old})


class World:
    """T3, our runs and the record. It is also the snapshot of T3's lists."""

    def __init__(self, chance: random.Random, clocks: bool):
        self.chance, self.clocks = chance, clocks
        self.real, self.off, self.event_ = START, 0.0, 0
        self.synced, self.dry = True, False
        self.runs: list[Run] = []
        self.truth = {line: Truth() for line in LINES}
        self.told: list[object] = []
        self.compared = self.open = self.commands = 0
        self.record = Record(began=1)
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.db.executescript(line_versions._SCHEMA)
        self.db.execute("INSERT INTO began VALUES(1)")
        self.ledger = sqlite3.connect(":memory:", isolation_level=None)
        self.ledger.row_factory = sqlite3.Row
        self.ledger.executescript(selection._SCHEMA)
        selection._add_columns(self.ledger)
        for name, columns, where in selection.INDEXES:
            self.ledger.execute(f"CREATE INDEX {name} ON runs({columns}){where}")
        self.ledger.execute(REFUSED)
        self.ledger.execute(
            """INSERT INTO state(id,salt,host,floor,pending,synced,stop_rules)
              VALUES(1,x'00','h',0,0,0,'')"""
        )

    @property
    def now(self) -> float:
        return self.real + self.off

    # --- what the code under test asks for

    def listed(self, _: str, line: str) -> catalog.Listed | None:
        names = self.truth[line].listed
        return None if names is None else self.as_list(line, names)

    def as_list(self, line: str, names: Names) -> catalog.Listed:
        rows = (_model(full(line, m), old == "old") for m, old in names.items())
        return catalog.Listed(tuple(rows))

    def line_of(self, _: str, asked: str) -> str:
        return asked if asked in LINES else catalog.model_line(asked)

    def again(self) -> World:
        return self

    def models(self) -> list[tuple[str, str, str]]:
        return []

    @contextmanager
    def store(self, **_: object) -> Generator[sqlite3.Connection]:
        yield self.ledger

    def write(self, change: Callable[[Record], Record], **_: object) -> Record:
        then = change(self.record)
        if self.dry:
            assert then != self.record, "a command that was shown changes nothing"
            return then
        line_versions._put(self.db, self.record, then)
        self.record = line_versions._read(self.db)
        assert not self.record.broken and self.record.lines == then.lines
        return self.record

    # --- what is right

    def learn(self, line: str) -> None:
        """What a look at this line has to find out."""
        t = self.truth[line]
        if t.listed is not None:
            t.last = dict(t.listed)
        fresh = [m for m in t.listed or () if m not in t.known]
        for m in fresh:
            t.known[m] = Known(self.event_, self.now)

        def of(m: str, kinds: str, since: int) -> list[Run]:
            mine = (r for r in self.runs if (r.line, r.version) == (line, m))
            return [r for r in mine if r.shows in kinds.split() and r.event > since]

        def seen(runs: list[Run]) -> list[Run]:
            return [r for r in runs if not (r.gone or r.hidden) and r.at <= self.now]

        def silent(dead: list[Run], answered: list[Run]) -> bool:
            """Twice since it last answered. Another version always worked in between."""
            last = max((r.at for r in answered), default=0)
            return sum(r.at > last for r in dead) > 1

        asked = {m: v for m, v in t.known.items() if m not in t.left}
        for m, v in asked.items():
            v.clock = min(v.clock, self.now)
            mine = of(m, "ended clean broke dead none", -1)
            v.shaky = v.shaky or self.off != 0 or any(r.off for r in mine)
            broke, dead, answered = (
                of(m, kinds, v.forgiven)
                for kinds in ("broke", "dead", "ended clean broke")
            )
            corrected = any(r.corrected for r in mine if r.event > v.forgiven)
            if len(seen(broke)) > 1 or silent(seen(dead), answered):
                v.failed = "yes"
            elif v.failed == "no":
                maybe = len(broke) > 1 or silent(dead, seen(answered))
                v.failed = "open" if maybe else "no"
            elif len(broke) < 2 and len(dead) < 2:
                v.failed = "no"
            elif corrected:
                v.failed = "open"
            if any(r.corrected and r.gone for r in mine):
                # What it was taken for stands until somebody can ask it.
                v.passed = v.failed = "open"
            elif not of(m, "ended clean", v.forgiven):
                v.passed = "no"
            elif v.passed == "yes" and corrected:
                v.passed = "open"
        every = {v.passed for v in t.known.values()}
        had = next(x for x in ("yes", "open", "no") if x in {*every, "no"})
        for m, v in asked.items():
            worked = seen(of(m, "ended clean", v.forgiven))
            day = self.now - v.clock >= DAY
            if v.passed != "yes":
                if (seen(of(m, "clean", v.begun)) and day) or (worked and had == "no"):
                    v.passed = "yes"
                elif worked and had == "open":
                    v.passed = "open"
            if v.shaky:
                mine = of(m, "ended clean broke dead none", -1)
                if any(r.shows in ("ended", "clean") or r.corrected for r in mine):
                    v.passed = "open"
                if sum(r.shows in ("broke", "dead") for r in mine) > 1:
                    v.failed = "open"
        best = [m for m in VERSIONS if m in t.known and t.known[m].passed == "yes"]
        if len(fresh) > 1 and "open" in {v.passed for v in t.known.values()}:
            t.sure = False
        fresh.sort(
            key=lambda m: (bool(best) and newer(m, best[-1]), -VERSIONS.index(m))
        )
        t.queue += fresh

    def refusal(self, line: str, word: str, m: str, by: str) -> str:
        """Why this has to be refused, or "" if it has to work."""
        t = self.truth[line]
        names = t.last if t.listed is None else t.listed
        failed = t.known[m].failed if m in t.known else "no"
        if t.choice == (m, word, by) and failed != "yes":
            return "" if failed == "no" else "open"
        if by == "lead" and word != "release" and t.left.get(m) == "owner":
            return "owner"
        if by == "lead" and t.choice and t.choice[2] == "owner":
            if word in ("use", "pin", "release") or t.choice[0] == m:
                return "owner"
        if word == "release":
            return "" if t.choice else "not_held"
        if word == "allow":
            held = "yes" if m in t.left else failed
            return {"yes": "", "open": "open", "no": "not_sent_back"}[held]
        if word in ("use", "pin"):
            why = "no_list" if t.listed is None else "not_listed"
            return "" if m in names else why
        if t.left.get(m) in (by, "owner") or m not in {*t.known, *names}:
            return "never_here"
        others = [x for x in names if x != m and x not in t.left]
        held = t.choice and t.choice[0] != m and t.choice[0] in names
        return "" if others or held else "nothing_left"

    def check(self) -> None:
        for line, t in self.truth.items():
            known = self.record.line(("north", line))
            when = {run.id: run.event for run in self.runs}
            for m, v in t.known.items():
                # Whatever the clock did: what was forgiven never counts again.
                row = known.versions.get(full(line, m))
                runs = row.failed.runs if row and row.failed else ()
                named = [when[run] for run, shows in runs if shows != "other"]
                assert all(event > v.forgiven for event in named), (
                    "forgiven, and it counts"
                )
            some = [
                {
                    m: "old" if self.chance.random() < 0.15 else "yes"
                    for m in VERSIONS
                    if self.chance.random() < 0.6
                }
                for _ in range(4)
            ]
            for listed in (None, t.listed, *some):
                now = None if listed is None else self.as_list(line, listed)
                (model, why), trial = known.answer(now), known.tried(now)
                right = t.right(listed)
                if right is None:
                    self.open += 1
                    continue
                self.compared += 1
                answer, reason, tried = right
                expected = answer and full(line, answer), reason
                got = (model, why), trial
                wanted = expected, [full(line, m) for m in tried]
                assert got == wanted, f"{line} {listed}: {got}, but right is {wanted}"

    # --- what happens

    def tell(self, *what: object) -> None:
        self.told.append(what)

    def settle(self) -> None:
        """The state of the last sync."""
        self.ledger.execute(
            "UPDATE state SET synced=?,pending=?,stop_rules=?",
            (
                self.now,
                not self.synced,
                f"{t3_runs.run_rules_version()}:{self.now!r}",
            ),
        )

    def look(self) -> None:
        self.tell("look")
        self.real += 1
        self.settle()
        snapshot: Any = self
        look = version_trials.advance(snapshot)
        if self.synced:
            for line in LINES:
                self.learn(line)
        again = version_trials.view(snapshot)
        assert again.then == again.record, "a second look finds more"
        if self.chance.random() < 0.3:
            self.run_what_is_shown(look)

    def run_what_is_shown(self, look: version_trials.Look) -> None:
        """Every command that somebody is told works right now, and changes something."""
        said = " ".join([*version_news.lines(look), *version_trials.waiting(look)])
        snapshot: Any = self
        self.dry = True
        for word, target, by in set(
            re.findall(r"harness roster (\w+) (\S+) --by (\w+) --reason WHY", said)
        ):
            version_trials.say(snapshot, word, target, by=by, reason="WHY")
            self.commands += 1
        for mark in re.findall(r"harness roster noted (\w+)", said):
            assert version_news.note(version_trials.view(snapshot), [mark]) == [mark]
            self.commands += 1
        self.dry = False

    def person(self, line: str, word: str, m: str, by: str) -> None:
        self.tell(word, line, m, by)
        self.real += 1
        self.settle()
        before = deepcopy(self.truth[line])
        # A person's word looks at its line first, also while nothing is judged.
        self.learn(line)
        right = self.refusal(line, word, m, by)
        if not before.known and not before.listed:
            right = "unknown_line"
        if right == "not_sent_back" and m in before.known:
            # It had failed, and this very look takes that back. So nothing is left to do.
            right = {"no": right, "yes": "", "open": "open"}[before.known[m].failed]
        target = f"north/{line if word == 'release' else full(line, m)}"
        snapshot: Any = self
        try:
            said = version_trials.say(snapshot, word, target, by=by, reason="x")
        except HarnessError as exc:
            code = exc.code.removeprefix("line_versions_")
            assert right in (code, "open"), f"refused as {code}, and right is {right}"
            self.truth[line] = before
            return
        assert right in ("", "open"), f"it worked, and right is {right}"
        if said.already:
            return
        t = self.truth[line]
        if word in ("use", "pin", "allow"):
            v = t.known.get(m)
            row = said.line.versions[full(line, m)]
            # Where it is open whether it had failed, the row says it.
            anew = row.forgiven > 0 and row.begun == self.now
            out = m in t.left or (
                v and (anew if v.failed == "open" else v.failed == "yes")
            )
            t.left.pop(m, None)
            if out or not v:
                forgiven = self.event_ if out else -1
                shaky = self.off != 0 or bool(v and v.shaky)
                t.known[m] = Known(self.event_, self.now, forgiven, shaky=shaky)
                t.queue = [x for x in t.queue if x != m] + [m]
        if word in ("use", "pin"):
            t.choice = m, word, by
        if word == "back":
            t.left[m] = by
        if word == "release" or (word == "back" and t.choice and t.choice[0] == m):
            t.choice = None

    def add(self, line: str, m: str, shows: str) -> None:
        if shows == "dead":
            # Another model works meanwhile, so it is not the provider.
            self.real += 1
            self.keep(Run(f"o{len(self.runs)}", line, "", "ended", self.now, 0, False))
        self.real += 1
        self.runs.append(
            Run(
                f"r{len(self.runs)}",
                line,
                m,
                shows,
                self.now,
                self.event_,
                self.off != 0,
            )
        )
        self.keep(self.runs[-1])

    def keep(self, run: Run) -> None:
        """As a sync and a judgment leave it."""
        model = full(run.line, run.version) if run.version else "other-1-star"
        dead, none = run.shows == "dead", run.shows == "none"
        names = [] if dead else ["other-1-star"] if none else [model]
        status = {"dead": "failed", "broke": "interrupted"}.get(run.shows, "completed")
        clean, broke = run.shows == "clean", run.shows == "broke"
        self.ledger.execute(
            """INSERT OR REPLACE INTO runs(run_id,thread_id,ordinal,instance,configured_model,
              line,requested_at,started_at,completed_at,status,stop_class,source,kind,clean,
              handback_at,verdict,cause,broke,answered,version,attempt)
              VALUES(?1,?1,1,'north',?2,?3,?4-0.5,?4-0.5,?4,?5,'ok','sync',?6,?7,?8,?9,?10,?11,
              ?12,?13,'a')""",
            (
                run.id,
                model,
                run.line,
                run.at,
                status,
                "writer" if clean else None,
                1 if clean else None,
                run.at if clean else None,
                "letdown" if broke else None,
                "model" if broke else None,
                "pushed_unasked" if broke else None,
                json.dumps(names, separators=(",", ":")),
                None if none else model,
            ),
        )
        self.ledger.execute(
            f"UPDATE runs SET clean_of={selection.CLEAN_OF},broke_of={selection.BROKE_OF} WHERE run_id=?",
            (run.id,),
        )

    def event(self) -> None:
        chance = self.chance
        what, line = chance.random(), chance.choice([*LINES])
        m, t = chance.choice(VERSIONS), self.truth[line]
        if self.clocks and chance.random() < 0.12:
            what = 0.63  # a clock that is wrong is wrong often
        self.real += 1
        self.event_ += 1
        if what < 0.16:
            t.listed = {
                x: "old" if chance.random() < 0.12 else "yes"
                for x in VERSIONS
                if chance.random() < 0.65
            }
            if chance.random() < 0.15:
                t.listed = None
            self.tell("T3 lists", line, t.listed)
        elif what < 0.20:
            self.synced = chance.random() < 0.7
            self.tell("sync", self.synced)
        elif what < 0.50:
            if t.choice and chance.random() < 0.4:
                m = t.choice[0]
            shows = chance.choice("ended clean clean broke dead".split())
            for _ in range(chance.choice((1, 1, 2))):
                self.add(line, m, shows)
            self.tell("run", line, m, shows, self.runs[-1].id)
        elif what < 0.62:
            if self.runs:
                self.change(chance.choice(self.runs), what)
        elif what < 0.64:
            if self.clocks:
                wrong = chance.choice((0, HOUR, -HOUR, 30 * DAY, -30 * DAY))
                self.off = 0 if self.off and chance.random() < 0.5 else wrong
                self.tell("the clock is off by hours", self.off / HOUR)
        elif what < 0.77:
            hours = chance.choice((1, 6, 25, 25))
            self.real += hours * HOUR
            self.tell("hours", hours)
        else:
            self.somebody(line, m)

    def change(self, run: Run, what: float) -> None:
        """Something about one run is seen otherwise from now on."""
        if what < 0.56:
            if not run.gone:
                run.shows = self.chance.choice(("ended", "clean", "none"))
                run.corrected = True
                self.keep(run)
                self.tell("corrected", run.id, run.shows)
        elif what < 0.60:
            run.gone = True
            self.ledger.execute("DELETE FROM runs WHERE run_id=?", (run.id,))
            self.tell("gone", run.id)
        else:
            run.hidden = not run.hidden
            self.ledger.execute(
                "INSERT INTO refused VALUES(?,'t',9,'place',1)"
                if run.hidden
                else "DELETE FROM refused WHERE run_id=?",
                (run.id,),
            )
            self.tell("T3 shows it otherwise" if run.hidden else "and again", run.id)

    def somebody(self, line: str, m: str) -> None:
        """A person says something, rather often about what is in trouble."""
        chance, t = self.chance, self.truth[line]
        word = chance.choice("use pin back back back release allow allow".split())
        by = chance.choice(("lead", "lead", "owner"))
        out = [
            x
            for x in VERSIONS
            if x in t.left or t.known.get(x, Known(0, 0)).failed != "no"
        ]
        if t.choice and chance.random() < 0.25:
            word = "release"
        if word == "back" and chance.random() < 0.6 and (right := t.right(t.listed)):
            m = right[0] or m
        if word == "allow" and out and chance.random() < 0.8:
            m = chance.choice(out)
        if out and chance.random() < 0.2:
            word, m, by = "allow", chance.choice(out), "owner"
        ill = t.choice and t.known[t.choice[0]].failed == "yes"
        if ill and chance.random() < 0.5:
            word, by = "release", "owner"
        self.person(line, word, m, by)

    def all_is_well(self) -> None:
        """From here on the clock is right, T3 lists everything and every sync works. A day
        later the newest one that works is what everybody gets."""
        self.tell("from here on all is well")
        self.off, self.synced = 0, True
        self.event_ += 1
        for line, t in self.truth.items():
            t.listed = dict.fromkeys(VERSIONS, "yes")
            if t.choice:
                self.person(line, "release", t.choice[0], "owner")
        self.look()
        self.event_ += 1
        works: dict[str, str] = {}
        for line, t in self.truth.items():
            rows = self.record.line(("north", line)).versions
            bad = ("broke", "dead")
            ill = {r.version for r in self.runs if r.line == line and r.shows in bad}
            fine = [m for m in VERSIONS if m not in {*ill, *t.left}]
            fine = [m for m in fine if not rows[full(line, m)].failed]
            if fine:
                works[line] = fine[-1]
                self.add(line, fine[-1], "clean")
        self.real += DAY + 5
        self.look()
        for line, m in works.items():
            listed = self.as_list(line, dict.fromkeys(VERSIONS, "yes"))
            model, why = self.record.line(("north", line)).answer(listed)
            better = {full(line, x) for x in VERSIONS[VERSIONS.index(m) :]}
            assert why == "passed" and model in better, f"{m} works and does not get in"


def walk(chance: random.Random, clocks: bool) -> World:
    world = World(chance, clocks)

    def drained(*_: int) -> dict[str, Any]:
        return {"pages": 1, "error": None}

    def plan(_: object) -> version_trials.Plan:
        return version_trials.Plan({("north", line) for line in LINES}, 24)

    with (
        pytest.MonkeyPatch.context() as patch,
        closing(world.db),
        closing(world.ledger),
    ):
        patch.setattr(
            line_versions, "now", lambda: datetime.fromtimestamp(world.now, UTC)
        )
        patch.setattr(line_versions, "switched_on", lambda: True)
        patch.setattr(line_versions, "may_write", lambda: True)
        patch.setattr(line_versions, "load", lambda wait=2: world.record)
        patch.setattr(line_versions, "write", world.write)
        patch.setattr(selection, "now_seconds", lambda: world.now)
        patch.setattr(selection, "store", world.store)
        patch.setattr(selection, "drain", drained)
        patch.setattr(version_trials, "_plan", plan)
        try:
            for _ in range(chance.choice((6, 12, 25, 40))):
                world.event()
                world.check()
                if chance.random() < 0.5:
                    world.look()
                    world.check()
            world.all_is_well()
        except Exception as exc:
            exc.add_note("\n".join(map(str, world.told)))
            raise
    return world


def test_whatever_happens_the_right_version_is_used() -> None:
    chance = random.Random(int(os.environ.get("HARNESS_WALKS_SEED", "1")))
    count = int(os.environ.get("HARNESS_WALKS", "40"))
    # One of three has a clock that is wrong for a while.
    worlds = [walk(chance, clocks=n % 3 == 0) for n in range(count)]
    compared, left_open = sum(w.compared for w in worlds), sum(w.open for w in worlds)
    print(f"{count} walks, {compared} compared, {left_open} open")
    # And it does compare something.
    assert compared > 100 * count and left_open < compared / 3
    assert sum(w.commands for w in worlds) > count
