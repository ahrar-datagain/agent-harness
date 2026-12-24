"""Random histories, and what is right in each worked out here a second time.

Lists, runs, hours, wrong clocks and people come at random, for two lines at once. The real
look, the real words and the real SQL of both stores work on them, in memory. What is right
comes from the sentences of docs/roster.md and from all that ever happened, in the order in
which it did: `yes`, `no`, or `open` where a run that is gone or a clock that was wrong leaves
it open. The order of the versions is the one below, and not what the code makes of the names.

Beside them, every short order of what can happen to one line is gone through, each one.

`HARNESS_WALKS=5000` tries many of them, and `HARNESS_WALKS_SEED` other ones.
`HARNESS_ORDERS=5` goes through the orders of five steps, which takes a while."""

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
from math import inf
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
    # Whether it has to be said that it fails, if it is what a person chose.
    alarm: str = "no"
    late: bool = False  # it failed before the word already, and was found only after it
    shown: dict[str, str] = field(
        default_factory=dict[str, str]
    )  # what each run showed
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

    def in_use_then(
        self, listed: Names | None
    ) -> tuple[str | None, str, list[str]] | None:
        """What the line would give without the word of a person who chose a version, or
        that version if everything else was left."""
        kept, self.choice = self.choice, None
        found = self.right(listed)
        self.choice = kept
        return found if found is None or found[0] else self.right(listed)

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
        self.others: list[Run] = []  # of another model of the same provider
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
        until_now = t.in_use_then(t.listed)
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

        def silent(m: str, dead: list[Run], answered: list[Run]) -> bool:
            """Twice since it last answered, and something else worked in between."""
            last = max((r.at for r in answered), default=0)
            late = [r.at for r in dead if r.at > last]
            others = [r for r in self.runs if (r.line, r.version) != (line, m)]
            fine = [r for r in [*self.others, *others] if r.shows in ("ended", "clean")]
            return len(late) > 1 and any(
                min(late) < r.at < max(late) for r in seen(fine)
            )

        def fails(m: str, since: int, until: float = inf) -> bool:
            """Whether these runs alone show that it fails."""
            broke, dead, answered = (
                [r for r in of(m, kinds, since) if r.event <= until]
                for kinds in ("broke", "dead", "ended clean broke")
            )
            return len(seen(broke)) > 1 or silent(m, seen(dead), answered)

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
            # A failure to start rests on a run of another version between two of them too.
            ends = [r.at for r in dead]
            beside = [r for r in self.runs if ends and min(ends) < r.at < max(ends)]
            every, had = [*mine, *self.others, *beside], v.failed
            corrected = any(r.corrected for r in every if r.event > v.forgiven)
            if fails(m, v.forgiven):
                v.failed = "yes"
            elif v.failed == "no":
                maybe = len(broke) > 1 or silent(m, dead, seen(answered))
                v.failed = "open" if maybe else "no"
            elif len(broke) < 2 and len(dead) < 2:
                v.failed = "no"
            elif corrected:
                v.failed = "open"
            changed = any(v.shown.get(r.id, r.shows) != r.shows for r in every)
            v.shown = {r.id: r.shows for r in every}
            if m != chosen:
                continue
            # A person who chose it knew of a failure exactly if the runs up to their word
            # already fail by themselves.
            knew = fails(m, v.forgiven, t.chosen)
            since = fails(m, max(t.chosen, v.forgiven))
            together = fails(m, v.forgiven)
            if v.failed == "no":
                v.alarm, v.late = "no", False
            elif v.failed == "open" or any(r.gone or r.hidden for r in every):
                v.alarm = "open"
            elif v.alarm == "open":
                pass
            elif since or (together and not knew):
                v.alarm = "yes"  # it takes a run from after the word
            elif had == "no":
                v.alarm, v.late = "yes", True  # from before it, and found only now
            elif changed and v.alarm == "yes":
                # What came after the word was corrected. Where two did not start, or where
                # it was found late, nobody can tell here on which runs it rests.
                open_ = v.late or not together or len(of(m, "dead", t.chosen)) > 1
                v.alarm = "open" if open_ else "no"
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
        if all(m in t.left and m != chosen for m in listed):
            return  # nothing of it is in use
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
        there = there or [m for m in t.listed if t.choice and m == t.choice[0]]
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
            if v.shaky or v.alarm == "open":
                return "open"
            if v.alarm == "no":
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

    def check(self, *lists: Names) -> None:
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
                if row and not v.shaky:
                    for what, right in (("passed", v.passed), ("failed", v.failed)):
                        got = "yes" if getattr(row, what) else "no"
                        assert right in (got, "open"), f"{m} {what}: {got}, not {right}"
            rows = {m: known.versions.get(full(line, m)) for m in t.known}
            placed = {m: row.place for m, row in rows.items() if row and row.place}
            assert bool(placed) == t.looked, "whether there was a first look"
            if t.sure and not any(v.shaky for v in t.known.values()):
                got = sorted(placed, key=lambda m: placed[m])
                assert got == t.queue, f"the places are {got}, and right is {t.queue}"
            some = [
                {
                    m: "old" if self.chance.random() < 0.15 else "yes"
                    for m in VERSIONS
                    if self.chance.random() < 0.6
                }
                for _ in range(0 if lists else 4)
            ]
            for listed in (None, t.listed, *lists, *some):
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
            due = v and (v.alarm if right and right[1] == "chosen" else v.failed)
            if not right or not v or due == "open":
                continue
            told = f"{full(line, right[0] or '')} is used, although" in said
            assert told == (due == "yes"), f"{right[0]}: alarm {told}, not {due}"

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
        new = word in ("use", "pin") and m not in t.known
        if t.listed is not None and (new or word == "allow"):
            # What is written of this version is what T3 lists now. That is the last list
            # that could be read, also if no look could judge since then.
            t.last.pop(m, None)
            t.last |= {x: old for x, old in t.listed.items() if x == m}
        if word in ("use", "pin"):
            # It chooses, and changes nothing else.
            t.known.setdefault(m, Known(self.event_, self.now))
            t.choice, t.chosen = (m, word, by), self.event_
            v = t.known[m]
            v.alarm, v.late = "open" if v.failed == "open" else "no", False
            v.shown = {r.id: r.shows for r in [*self.runs, *self.others]}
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
            name = f"o{len(self.runs)}"
            other = Run(name, line, "", "ended", self.now, self.event_, False)
            self.others.append(other)
            self.keep(other)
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


@contextmanager
def in_place_of_both_stores(world: World) -> Generator[None]:
    """The code under test works on this world, and what went wrong names the way there."""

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
            yield
        except Exception as exc:
            exc.add_note("\n".join(map(str, world.told)))
            raise


def walk(chance: random.Random, clocks: bool) -> World:
    world = World(chance, clocks)
    # Now and then a person is faster than the first sync.
    world.synced = chance.random() < 0.7
    with in_place_of_both_stores(world):
        for _ in range(chance.choice((6, 12, 25, 40))):
            world.event()
            world.check()
            if chance.random() < 0.5:
                world.look()
                world.check()
        world.all_is_well()
    return world


# --- every short order ----------------------------------------------------------------

LINE, OLD, NEW, LATER = "sky-astra", "1.1", "1.2", "1.3"
EVERY_LIST = [
    dict.fromkeys(some, "yes")
    for some in ((OLD,), (NEW,), (LATER,), (OLD, NEW), (OLD, LATER), (NEW, LATER))
]


class Orders:
    """All orders of the steps that can happen to one line with two versions, until each has
    so many steps. A step that changes nothing ends its order, because a shorter one is the
    same. `bad` is how a run fails. If `looks`, every step is looked at. Otherwise all steps
    of an order are seen in one look at its end."""

    def __init__(self, bad: str, synced: bool, looks: bool):
        self.bad, self.looks, self.count = bad, looks, 0
        self.world = World(random.Random(1), clocks=False)
        self.world.synced = synced
        self.world.truth[LINE].listed = {OLD: "yes", NEW: "yes"}

    def steps(self) -> list[tuple[Callable[..., None], tuple[Any, ...]]]:
        """What can happen now, and may change something."""
        w, t = self.world, self.world.truth[LINE]
        found: list[tuple[Callable[..., None], tuple[Any, ...]]] = []
        for m in t.listed or ():
            for word in ("use", "back", "allow"):
                found.append((w.person, (LINE, word, m, "owner")))
            for shows in (self.bad, "clean"):
                found.append((w.add, (LINE, m, shows)))
        if t.choice:
            found.append((w.person, (LINE, "release", t.choice[0], "owner")))
        for run in [*w.runs, *w.others]:
            if not run.corrected:
                found.append((self.correct, (run.id,)))
        if not w.synced:
            found.append((self.sync, ()))
        if LATER not in (t.listed or ()):
            found.append((self.lists, ()))
        return [*found, (self.a_day, ())]

    def correct(self, name: str) -> None:
        run = next(r for r in [*self.world.runs, *self.world.others] if r.id == name)
        # Clean code turns out to need a correction. Any other run is of another model.
        run.shows, run.corrected = "ended" if run.shows == "clean" else "none", True
        self.world.keep(run)

    def sync(self) -> None:
        self.world.synced = True

    def lists(self) -> None:
        self.world.truth[LINE].listed = {OLD: "yes", NEW: "yes", LATER: "yes"}

    def a_day(self) -> None:
        self.world.real += 25 * HOUR

    @contextmanager
    def undone(self) -> Generator[None]:
        """Whatever happens in here has not happened."""
        w = self.world
        kept = deepcopy((w.truth, w.runs, w.others)), w.real, w.event_, w.synced
        record, told = w.record, len(w.told)
        for db in (w.db, w.ledger):
            db.execute("SAVEPOINT here")
        yield
        for db in (w.db, w.ledger):
            db.execute("ROLLBACK TO here")
            db.execute("RELEASE here")
        (w.truth, w.runs, w.others), w.real, w.event_, w.synced = kept
        w.record = record
        del w.told[told:]

    def judge(self) -> None:
        self.world.look()
        self.world.check(*EVERY_LIST)

    def go(self, steps: int) -> None:
        w = self.world
        for step, given in self.steps() if steps else ():
            with self.undone():
                words = len(w.record.line(("north", LINE)).words)
                w.real += 1
                w.event_ += 1
                if step != w.person:
                    w.tell(getattr(step, "__name__", ""), *given)
                step(*given)
                same = len(w.record.line(("north", LINE)).words) == words
                if step == w.person and same:
                    continue
                self.count += 1
                if self.looks:
                    self.judge()
                    self.go(steps - 1)
                else:
                    self.go(steps - 1)
                    self.judge()


@pytest.mark.parametrize("looks", [True, False])
@pytest.mark.parametrize("synced", [True, False])
@pytest.mark.parametrize("bad", ["broke", "dead"])
def test_every_short_order_gives_what_is_right(
    bad: str, synced: bool, looks: bool
) -> None:
    orders = Orders(bad, synced, looks)
    with in_place_of_both_stores(orders.world):
        orders.go(int(os.environ.get("HARNESS_ORDERS", "2")))
    print(f"{orders.count} orders, {orders.world.compared} compared")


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
