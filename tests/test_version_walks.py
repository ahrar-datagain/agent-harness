"""Random histories, and what is right in each worked out here a second time.

Lists, runs, hours, wrong clocks and people come at random, for two lines at once. The real
look, the real words and the real SQL of both stores work on them, in memory. What is right
comes from the sentences of docs/roster.md and from all that ever happened, in the order in
which it did: `yes`, `no`, or `open` where a run that is gone or a clock that was wrong leaves
it open. The order of the versions is the one below, and not what the code makes of the names.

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
# From the oldest to the newest one. The one without a date goes along with the last of those
# that have one.
VERSIONS = ["1.1", "1.2", "1.3", "1.4 20261201", "1.4 20261202", "1.4"]


def full(line: str, version: str) -> str:
    number, _, date = version.partition(" ")
    return LINES[line].format(number, f"-{date}" if date else "")


def newer(a: str, b: str) -> bool:
    return VERSIONS.index(a) > VERSIONS.index(b)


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
    # The runs by which it was at work here before the first look at its line.
    before: list[str] = field(default_factory=list[str])
    trial: str = "no"  # whether it passed its own trial
    passed: str = "no"
    failed: str = "no"
    seen: int = 0  # the event at which its last failure was seen
    knew: bool = False  # it had failed when a person chose it, and that still stands
    unsure: bool = False  # whether what is left of its failure is from before the word
    lost: bool = (
        False  # it was at work here before, and nobody could see that for a while
    )
    shaky: bool = False  # a wrong clock had a part in it


@dataclass
class Truth:
    """One line, as this test remembers it."""

    listed: Names | None = field(default_factory=dict[str, str])
    last: Names = field(default_factory=dict[str, str])
    known: dict[str, Known] = field(default_factory=dict[str, Known])
    looked: bool = False  # whether it was ever judged with T3's list at hand
    queue: list[str] = field(default_factory=list[str])
    sure: bool = True  # that the queue is in the right order
    left: dict[str, str] = field(default_factory=dict[str, str])
    choice: tuple[str, str, str] | None = None  # the version, the word and by whom
    chosen: int = -1  # the event of that word
    said: bool = False  # whether a person ever said a word about it

    def unchosen(
        self, listed: Names | None
    ) -> tuple[str | None, str, list[str]] | None:
        """What would be right if nobody had chosen a version."""
        kept, self.choice = self.choice, None
        try:
            return self.right(listed)
        finally:
            self.choice = kept

    def right(self, listed: Names | None) -> tuple[str | None, str, list[str]] | None:
        """What has to answer, why, and what has to be on trial. None where it is open."""
        names = self.last if listed is None else listed
        pool = [m for m in names if m not in self.left]
        what = {m: self.known.get(m, Known(0, 0)) for m in names}
        if "open" in {x for m in pool for x in (what[m].passed, what[m].failed)}:
            return None
        sound = [m for m in pool if what[m].failed == "no"]
        passed = [m for m in sound if what[m].passed == "yes"]
        waits = [m for m in self.queue if m in sound] or [
            # No look has seen these yet. T3 gives the newest that it does not call old.
            *sorted((m for m in sound if names[m] == "yes"), key=VERSIONS.index)[::-1],
            *sorted((m for m in sound if names[m] == "old"), key=VERSIONS.index)[::-1],
        ]
        if self.choice and self.choice[0] in names:
            answer, why = self.choice[0], "chosen"
        elif passed:
            answer, why = max(passed, key=VERSIONS.index), "passed"
        elif waits:
            if not self.sure:
                return None
            answer, why = waits[0], "untried"
        elif pool:
            answer, why = max(pool, key=VERSIONS.index), "failed"
        else:
            return None, "left", []
        if why == "chosen" and self.choice and self.choice[1] == "pin":
            return answer, why, []
        trial = {
            m.partition(" ")[0]: m  # the last one of each number
            for m in VERSIONS
            if m in sound and m not in passed and m in self.known
            if names[m] == "yes" and newer(m, answer)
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

    def list_trouble(self, _: str, line: str) -> dict[str, str] | None:
        text = {"code": "unreadable", "text": "T3's list cannot be read."}
        return text if self.truth[line].listed is None else None

    def resolve(self, _: str, line: str, *__: object, **___: object) -> dict[str, Any]:
        """The writing goes to the newest one on trial."""
        tried = self.record.line(("north", line)).tried(self.listed("", line))
        given = {"model": tried[0]} if tried else None
        return {"ok": bool(tried), "matched_via": "trial", "target": given}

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
        until_now = t.unchosen(t.listed)
        failed = [v for v in t.known.values() if v.failed == "yes"]
        if t.listed is not None:
            t.last = dict(t.listed)
        for m in t.listed or ():
            t.known.setdefault(m, Known(self.event_, self.now))

        def of(m: str, kinds: str, since: int) -> list[Run]:
            mine = (r for r in self.runs if (r.line, r.version) == (line, m))
            return [r for r in mine if r.shows in kinds.split() and r.event > since]

        def seen(runs: list[Run]) -> list[Run]:
            return [r for r in runs if not (r.gone or r.hidden) and r.at <= self.now]

        def silent(dead: list[Run], answered: list[Run]) -> bool:
            """Twice since it last answered. Another version always worked in between."""
            last = max((r.at for r in answered), default=0)
            return sum(r.at > last for r in dead) > 1

        def fails(m: str, since: int) -> bool:
            broke, dead = seen(of(m, "broke", since)), seen(of(m, "dead", since))
            return len(broke) > 1 or silent(dead, of(m, "ended clean broke", since))

        chosen = t.choice[0] if t.choice else ""
        asked = {m: v for m, v in t.known.items() if m not in t.left or m == chosen}
        for m, v in asked.items():
            v.clock = min(v.clock, self.now)
            mine = of(m, "ended clean broke dead none", -1)
            v.shaky = v.shaky or self.off != 0 or any(r.off for r in mine)
            broke, dead, answered = (
                of(m, kinds, v.forgiven)
                for kinds in ("broke", "dead", "ended clean broke")
            )
            corrected = any(r.corrected for r in mine if r.event > v.forgiven)
            if fails(m, v.forgiven):
                if v.failed != "yes" or (m == chosen and fails(m, t.chosen)):
                    v.seen = max(v.seen, self.event_) if v.seen <= t.chosen else v.seen
                v.failed = "yes"
            elif v.failed == "no":
                maybe = len(broke) > 1 or silent(dead, seen(answered))
                v.failed = "open" if maybe else "no"
            elif len(broke) < 2 and len(dead) < 2:
                v.failed = "no"
            elif corrected:
                v.failed = "open"
            v.knew = v.knew and v.failed != "no"
            if v.knew and corrected and v.seen > t.chosen and not fails(m, t.chosen):
                # What is left is from before the word. But two that did not start stay a
                # failure although it answered since, until one of them is corrected.
                late = of(m, "dead", t.chosen)
                v.seen, v.unsure = (v.seen, True) if len(late) > 1 else (0, v.unsure)
        self.first_look(t, asked, lambda m, v: seen(of(m, "ended clean", v.forgiven)))
        # Then this very look changes which one is in use.
        fell = any(v.failed != "yes" for v in failed)
        for m, v in asked.items():
            mine = of(m, "ended clean broke dead none", -1)
            was = v.passed
            # Its own trial: written code that needed no correction, and a day.
            clean = of(m, "clean", v.begun)
            if seen(clean) and self.now - v.clock >= DAY:
                v.trial = "yes"
            elif v.trial != "no" and any(
                r.corrected for r in mine if r.event > v.begun
            ):
                v.trial = "open" if clean else "no"
            # Or it was at work here before the first look at its line, and one of those runs
            # still shows it.
            there = [r for r in mine if r.id in v.before]
            still = [r for r in there if r.shows in ("ended", "clean")]
            worked = "yes" if still else "no"
            if len(still) < len(there) and not seen(still):
                worked = "open" if still or any(r.gone for r in there) else "no"
            if worked == "no":
                v.before = []  # that is settled for good
            v.lost = v.lost or worked == "open"
            if v.lost and worked == "yes":
                worked = "open"
            v.passed = next(
                x for x in ("yes", "open", "no") if x in (v.trial, worked, "no")
            )
            if any(r.corrected and r.gone for r in mine):
                # What it was taken for stands until somebody can ask it.
                v.passed = v.failed = "open"
            if v.shaky:
                if any(r.shows in ("ended", "clean") or r.corrected for r in mine):
                    v.passed = "open"
                if sum(r.shows in ("broke", "dead") for r in mine) > 1:
                    v.failed = "open"
            fell = fell or (was != "no" and v.passed != "yes")
        listed = t.listed or {}
        if all(m in t.left for m in listed):
            return  # there is nothing to judge
        # Those that are new here come behind all others: first what is older than the one in
        # use, then what nobody has tried anywhere, of each the newest first, and last what
        # T3 calls old.
        fresh = [m for m in t.known if m not in t.queue]
        passed = [m for m in VERSIONS if m in t.known and t.known[m].passed == "yes"]
        in_use = (
            passed[-1] if passed else until_now[0] if until_now and t.looked else None
        )
        unsure = fell or "open" in {v.passed for v in t.known.values()}
        if len(fresh) > 1 and (unsure or (until_now is None and not passed)):
            t.sure = False
        older = [m for m in fresh if in_use is None or not newer(m, in_use)]
        for some in (older, [m for m in fresh if m not in older]):
            some.sort(key=VERSIONS.index, reverse=True)
            t.queue += [m for m in some if listed.get(m) != "old"]
            t.queue += [m for m in some if listed.get(m) == "old"]
        t.looked = True

    def first_look(
        self,
        t: Truth,
        asked: dict[str, Known],
        worked: Callable[[str, Known], list[Run]],
    ) -> None:
        """Whatever was at work here before the record of the line began has passed, if it is
        not newer than the version that was in use then. Nobody is asked that again."""
        if t.looked or not t.listed:
            return
        there = [m for m in VERSIONS if m in t.listed and m not in t.left]
        sound = [m for m in there if t.listed[m] == "yes"] or there
        for m, v in asked.items():
            if sound and not newer(m, sound[-1]):
                v.before = [r.id for r in worked(m, v)]

    def refusal(self, line: str, word: str, m: str, by: str) -> str:
        """Why this has to be refused, or "" if it has to work."""
        t = self.truth[line]
        names = t.last if t.listed is None else t.listed
        failed = t.known[m].failed if m in t.known else "no"
        if t.choice == (m, word, by):
            # It is so already. But if it failed since, the person says it anew.
            v = t.known[m]
            if v.shaky or v.failed == "open":
                return "open"
            if v.failed == "no" or v.seen <= t.chosen:
                return ""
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
        gone = t.left.get(m) in (by, "owner") and not (t.choice and t.choice[0] == m)
        if gone or m not in {*t.known, *names}:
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
        if self.synced and not self.clocks:
            self.alarms(look)
        if self.chance.random() < 0.3:
            self.run_what_is_shown(look)

    def alarms(self, look: version_trials.Look) -> None:
        """It is said that a version is used although it failed, but not what the person knew
        who chose it."""
        said = " ".join(version_trials.waiting(look))
        for line, t in self.truth.items():
            right = t.right(t.listed)
            v = t.known.get(right[0]) if right and right[0] else None
            mine = [
                r
                for r in self.runs
                if (r.line, r.version) == (line, right and right[0])
            ]
            if not right or not v or v.failed == "open":
                continue
            if v.unsure or any(r.gone or r.hidden for r in mine):
                continue
            if any(r.corrected for r in mine) and right[1] == "chosen" and not v.knew:
                continue  # whether what is left was seen before the word is open
            due = v.failed == "yes" and (right[1] == "failed" or v.seen > t.chosen)
            told = f"{full(line, right[0] or '')} is used, although" in said
            assert told == due, f"{right[0]}: alarm {told}, and right is {due}"

    def run_what_is_shown(self, look: version_trials.Look) -> None:
        """Every command that somebody is told works right now, and changes something."""
        waits = version_trials.waiting(look)
        said = " ".join([*version_news.lines(look), *waits])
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
        # A person's word looks at its line first. While nothing is judged it finds nothing.
        if self.synced:
            self.learn(line)
        right = self.refusal(line, word, m, by)
        if not (before.known or before.said or before.listed):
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
        t.said = True
        if (
            word in ("use", "pin", "allow")
            and m not in t.known
            and m in (t.listed or ())
        ):
            t.last[m] = (t.listed or {})[m]  # that list could be read just now
        if word in ("use", "pin"):
            # It chooses, and changes nothing else.
            t.known.setdefault(m, Known(self.event_, self.now))
            t.choice, t.chosen = (m, word, by), self.event_
            t.known[m].knew = t.known[m].failed == "yes"
            t.known[m].unsure = False
        if word == "allow":
            shaky = self.off != 0 or (m in t.known and t.known[m].shaky)
            t.left.pop(m, None)
            t.known[m] = Known(self.event_, self.now, self.event_, shaky=shaky)
            t.queue = [x for x in t.queue if x != m] + [m] * bool(t.queue)
        if word == "back":
            t.left[m] = by
        if word == "release" or (word == "back" and t.choice and t.choice[0] == m):
            t.choice = None
        self.event_ += 1  # what a look sees from now on is news to that person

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
            shows = chance.choice("ended clean clean broke broke dead".split())
            if t.choice and t.known[m := t.choice[0]].failed == "yes":
                # What it does after the word is news again.
                shows = chance.choice(("broke", "broke", "dead", shows))
            for _ in range(chance.choice((1, 1, 2, 3))):
                self.add(line, m, shows)
            self.tell("run", line, m, shows, self.runs[-1].id)
        elif what < 0.62:
            if self.runs:
                known = [v for t in self.truth.values() for v in t.known.values()]
                before = {run for v in known for run in v.before}
                some = [
                    r for r in self.runs if r.id in before and chance.random() < 0.5
                ]
                self.change(chance.choice(some or self.runs), what)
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
                run.shows = self.chance.choice("ended clean none none".split())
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
        word = chance.choice(
            "use use use pin back back back release allow allow".split()
        )
        by = chance.choice(("lead", "owner"))
        out = [
            x
            for x in VERSIONS
            if x in t.left or t.known.get(x, Known(0, 0)).failed != "no"
        ]
        if t.choice and chance.random() < 0.25:
            word = "release"
        if word == "back" and chance.random() < 0.6 and (right := t.right(t.listed)):
            m = right[0] or m
        if t.choice and chance.random() < 0.5:
            by = "owner"  # nobody refuses that
        if word in ("allow", "use", "pin") and out and chance.random() < 0.6:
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
    # Now and then a person is faster than the first sync.
    world.synced = chance.random() < 0.7

    def drained(*_: int) -> dict[str, Any]:
        return {"pages": 1, "error": None}

    def plan(_: object) -> version_trials.Plan:
        lines = {("north", line) for line in LINES}
        return version_trials.Plan(lines, 24, {("north", "sky-astra"): "high"})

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
