"""What holds after any sequence of events, whatever its order.

Lists, runs, hours and people come at random. Each look goes through the real decisions, and
each step through the check of its form. Only the disk and the reading of our runs are left
out: a version has finished, handed in, failed to start or broken a rule because it says so."""

# pyright: reportPrivateUsage=false

import json
import random
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from harness_core import (
    catalog,
    line_versions,
    selection,
    version_evidence,
    version_news,
    version_trials,
)
from harness_core.errors import HarnessError
from harness_core.line_versions import SAY, Record, State, Step
from harness_core.version_evidence import Evidence, Target

KEY = ("north", "sky-astra")
# Two of them have the same number, so T3's list cannot tell which one is newer.
NAMES = [
    *(f"sky-1.{n}-astra" for n in (1, 2, 3, 4)),
    "sky-1.4-astra-20261201",
    "sky-1.4-astra-20261202",
]


@dataclass
class World:
    """T3's list, our runs and the record, all in memory. Also the snapshot of the lists."""

    chance: random.Random
    now: datetime = datetime(2026, 12, 1, tzinfo=UTC)
    models: list[Any] = field(default_factory=list[Any])
    unreadable: bool = False
    synced: bool = True
    runs: list[tuple[str, str, str, float]] = field(
        default_factory=list[tuple[str, str, str, float]]
    )
    record: Record = field(default_factory=Record)
    told: list[object] = field(default_factory=list[object])

    # --- what the catalog answers

    def listed(self, *_: str) -> catalog.Listed | None:
        return None if self.unreadable else catalog.Listed(tuple(self.models), "now")

    def list_trouble(self, *_: str) -> dict[str, Any] | None:
        bad = self.unreadable or not self.models
        return {"code": "no_list", "text": "T3 lists nothing."} if bad else None

    def line_of(self, *_: str) -> str:
        return KEY[1]

    # --- what our runs say

    def evidence(self, of: Target) -> Evidence:
        def runs(kinds: str, since: float) -> list[str]:
            every = [r for r in self.runs if r[1] == of.model and r[3] >= since]
            return [run for run, _, kind, _ in every if kind in kinds.split()]

        def last(kinds: str, since: float) -> str | None:
            return next(reversed(runs(kinds, since)), None)

        found = Evidence(
            finished=last("ended clean", of.since),
            clean=last("clean", of.since),
            worked=last("ended clean", of.allowed),
        )
        if len(broke := runs("broke", of.allowed)) > 1:
            found.broke = ("pushed_unasked", broke)
        if len(dead := runs("dead", of.allowed)) > 1:
            found.silent = (dead[0], dead[1], "another")
        return found

    def read(self, _: object, of: Iterable[Target]) -> dict[Any, Evidence]:
        return {(t.instance, t.model): self.evidence(t) for t in of}

    def bad(self, model: str | None) -> bool:
        allowed = self.state.allowed.get(model or "", 0)
        return bool(self.evidence(Target(KEY[0], model or "", 0, allowed, 0)).bad)

    # --- the line

    @property
    def state(self) -> State:
        return self.record.lines.get(KEY) or State()

    @property
    def served(self) -> str | None:
        return self.state.served(self.listed())

    def look(self) -> version_trials.Look:
        plan = version_trials.Plan({KEY}, 24)
        snapshot: Any = self
        runs: Any = self
        return version_trials._look(self.record, snapshot, plan, None, 0, runs)

    def write(self, then: Record) -> list[Step]:
        """As it comes back from a disk."""
        new = json.loads(json.dumps(then.steps[len(self.record.steps) :]))
        lines = dict(self.record.lines)
        for step in new:
            lines[KEY] = line_versions._state(step)
        assert lines == then.lines
        self.record = Record(lines, [*self.record.steps, *new], then.last)
        return new

    # --- what happens

    def event(self) -> None:
        what = self.chance.random()
        model = self.chance.choice(NAMES)
        self.now += timedelta(seconds=1)
        if what < 0.18:
            self.models = [
                catalog._model({"slug": name, "isLegacy": self.chance.random() < 0.12})
                for name in NAMES
                if self.chance.random() < 0.7
            ]
            self.unreadable = self.chance.random() < 0.15
            shown = [(m.slug, m.legacy) for m in self.models]
            self.synced = self.chance.random() > 0.15
            self.told.append(("list", shown, self.unreadable, self.synced))
        elif what < 0.55:
            kind = self.chance.choice("ended clean clean broke dead".split())
            # Twice, because once is not enough to say that it plainly does not work.
            for n in (1, 2):
                run = (f"r{len(self.told)}.{n}", model, kind, self.now.timestamp())
                self.runs.append(run)
            self.told.append((model, kind))
        elif what < 0.60 and self.runs:
            self.told.append(
                ("gone", self.runs.pop(self.chance.randrange(len(self.runs))))
            )
        elif what < 0.80:
            hours = self.chance.choice((1, 6, 25, 25))
            self.now += timedelta(hours=hours)
            self.told.append(("hours", hours))
        else:
            step = self.chance.choice("use pin back back back release allow".split())
            if step == "back" and self.chance.random() < 0.6:
                model = self.served or model
            self.person(step, model, self.chance.choice(("lead", "lead", "owner")))

    def person(self, step: str, model: str, by: str) -> None:
        self.told.append((step, model, by))
        self.look()  # It says what has failed here.
        snapshot: Any = self
        was, before, target = self.state, self.served, f"{KEY[0]}/{model}"
        shown = line_versions.works(self.record, snapshot, step, target, by)
        try:
            due = line_versions.decided(
                self.record, snapshot, step, target, by=by, reason="asked for"
            )
            then = self.record.plus(due)
        except HarnessError:
            assert not shown, "a command is shown and refused"
            return
        assert shown == bool(due), "a command is shown only if it does something"
        self.write(then)
        if was.held and SAY[was.by] > SAY[by]:
            assert self.state.chosen == was.chosen, "the lead moved the owner's choice"
        for name, who in was.sent_back.items():
            if SAY[who] > SAY[by]:
                assert self.state.sent_back[name] == who, "the lead undid the owner"
        if step in ("use", "pin"):
            assert self.served == model
        if step == "back":
            assert self.served == (due[0]["model"] or None) != model
            assert self.served == before or not self.bad(self.served), (
                "a person who leaves a version lands on one that failed"
            )

    def judge(self) -> None:
        """One look that writes, and then those that follow until nothing is due."""
        self.told.append("look")
        turns: list[tuple[str, str, str]] = []
        for _ in range(5):
            if not (due := self.once()):
                return
            turns += [
                (s["step"], s["before"], s["model"])
                for s in due
                if s["step"] in ("use", "back")
            ]
            assert len(set(turns)) == len(turns), "it goes in circles"
            if not turns:
                break
        assert not self.look().due, "it finds no end"

    def once(self) -> list[Step]:
        was, before, listed = self.state, self.served, self.listed()
        found = self.look()
        _ = version_trials.waiting(found), version_news.lines(found)
        due = self.write(found.record)
        now, served = self.state, self.served
        after = self.look()
        texts = version_trials.waiting(after), version_news.lines(after)
        for step in [s for s in due if s["step"] in ("start", "use", "back")][-1:]:
            assert served == (step["model"] or None), "a step names another target"
        assert sum(s["step"] == "use" for s in due) <= 1
        if listed is None or not listed.models or not self.synced:
            assert not due, "nothing is decided without T3's list and a good sync"
            return due
        if was.held:
            assert now.chosen == was.chosen, "the rule moved what a person chose"
        assert was.sent_back.items() <= now.sent_back.items()
        left = [s for s in due if s["step"] == "back" and s["before"] == was.in_use]
        if left and not any(s["step"] == "use" for s in due):
            assert left[0]["model"] in now.worked, "it goes back to one nobody tried"
        for model in now.known(listed) - {served, now.in_use}:
            assert not self.bad(model) or model in now.sent_back, "it could stand in"
        if self.bad(served) and (served != before or not was.in_use):
            untried = [m for m in listed.models if m.key not in now.sent_back]
            assert not was.in_use, "the rule lands on one that failed"
            assert all(self.bad(m.key) for m in untried), "it begins with a failed one"
        if self.bad(served) and not (now.held and served == now.in_use):
            older = now.older(listed, [m for m in now.worked if not self.bad(m)])
            assert older is None, "it stays, and an older one is known to work"
            assert texts[0] or not now.in_use, "nobody hears that it fails"
        return due


@pytest.fixture
def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> World:
    world = World(random.Random(request.param))

    def counts(_: object, of: Iterable[Target]) -> dict[Any, dict[str, int]]:
        names = ("finished_count", "clean_count", "returned_count")
        return {(t.instance, t.model): dict.fromkeys(names, 1) for t in of}

    def kept(_: object, runs: Iterable[str]) -> set[str]:
        return set(runs) & {run for run, *_ in world.runs}

    def nothing(*_: object) -> None:
        return None

    def synced(_: object) -> float:
        return world.now.timestamp()

    def recent(_: object) -> set[Any]:
        return set()

    def stopped(_: object) -> dict[str, Any] | None:
        return None if world.synced else {"code": "sync_old", "age_seconds": 99999}

    monkeypatch.setattr(version_evidence, "read", world.read)
    monkeypatch.setattr(version_evidence, "counts", counts)
    monkeypatch.setattr(version_evidence, "kept", kept)
    monkeypatch.setattr(version_evidence, "unmarked", nothing)
    monkeypatch.setattr(selection, "synced_at", synced)
    monkeypatch.setattr(selection, "recent_lines", recent)
    monkeypatch.setattr(selection, "stopped", stopped)
    monkeypatch.setattr(line_versions, "now", lambda: world.now)
    monkeypatch.setattr(line_versions, "may_write", lambda: True)
    return world


@pytest.mark.parametrize("world", range(8), indirect=True)
def test_what_holds_after_any_sequence_of_events(world: World) -> None:
    chance = world.chance
    for _ in range(60):
        world.__init__(chance)
        for _ in range(chance.choice((4, 8, 16, 30))):
            try:
                world.event()
                if chance.random() < 0.6:
                    world.judge()
            except AssertionError as exc:
                raise AssertionError(f"{exc}\n{world.told}") from exc
