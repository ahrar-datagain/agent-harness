"""Closed, versioned inputs. Local task text never appears in default reports."""

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from harness_core.decisions.model import Count, Digest, Fact, Positive, require
from harness_core.errors import HarnessError

Mode = Literal["scripted", "blind-agent", "human"]
Check = Literal[
    "before",
    "action",
    "visible",
    "reload",
    "persisted",
    "denied",
    "choice",
    "members",
    "keyboard",
    "focus",
    "recovery",
    "next_role",
    "scope",
    "retry",
    "cancellation",
    "partial",
    "amount",
    "responsive",
    "empty",
    "loading",
    "failure",
    "permission",
    "context",
    "screen_reader",
    "contrast",
    "no_duplicate",
    "zoom",
    "reduced_motion",
    "interruption",
    "tenant_switch",
    "data_refresh",
]
STEPS = ("before", "action", "visible", "reload", "persisted", "denied")
Metric = Literal[
    "clicks",
    "keystrokes",
    "navigations",
    "popups",
    "dialogs",
    "repeated_entries",
    "backtracks",
    "mistakes",
    "assists",
    "elapsed_ms",
    "waiting_ms",
    "active_ms",
]
Rating = Literal["pass", "change", "unseen"]


def text(value: str) -> None:
    require(bool(value.strip()) and value.isprintable())


def revision(value: str) -> None:
    require(re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", value) is not None)


@dataclass(frozen=True)
class Outcome(Fact):
    completed: Count
    held: Count


@dataclass(frozen=True)
class Limit(Fact):
    metric: Metric
    maximum: Count | None
    increase: Count | None

    def validate(self) -> None:
        require(self.maximum is not None or self.increase is not None)


@dataclass(frozen=True)
class Context(Fact):
    id: str
    role: str
    scope: str
    fixture: str
    width: Positive
    height: Positive
    mode: Mode
    items: Positive

    def validate(self) -> None:
        for v in (self.id, self.role, self.scope, self.fixture):
            text(v)


@dataclass(frozen=True)
class Case(Context):
    variant: str
    expected: Outcome
    checks: tuple[Check, ...]
    limits: tuple[Limit, ...]

    def validate(self) -> None:
        super().validate()
        text(self.variant)
        require(self.expected.completed + self.expected.held == self.items)
        if self.items > 1:
            require("members" in self.checks)
        require(
            len(self.checks) == len(set(self.checks))
            and not set(self.checks).intersection(STEPS)
        )
        require(len(self.limits) == len({v.metric for v in self.limits}))


@dataclass(frozen=True)
class Plan(Fact):
    schema: Literal["harness-ux/1"]
    workflow: str
    basis: Literal["observed", "owner-confirmed", "inferred", "unverified"]
    before: str
    task: str
    after: str
    baseline: bool
    cases: tuple[Case, ...]

    def validate(self) -> None:
        for v in (self.workflow, self.before, self.task, self.after):
            text(v)
        require(bool(self.cases) and len({c.id for c in self.cases}) == len(self.cases))
        if not self.baseline:
            require(all(lim.increase is None for c in self.cases for lim in c.limits))


@dataclass(frozen=True)
class Observation(Context):
    operator: Digest
    evidence: Digest
    elapsed_ms: Positive
    waiting_ms: Count
    clicks: Count
    keystrokes: Count
    navigations: Count
    popups: Count
    dialogs: Count
    repeated_entries: Count
    backtracks: Count
    mistakes: Count
    assists: Count
    belief: Literal["done", "unsure", "abandoned", "unknown"]
    visible: Outcome
    persisted: Outcome
    groups: Count
    ambiguous: Count
    unnamed: Count
    passed: tuple[Check, ...]
    failed: tuple[Check, ...]

    @property
    def active_ms(self) -> int:
        return self.elapsed_ms - self.waiting_ms

    def validate(self) -> None:
        super().validate()
        require(self.waiting_ms <= self.elapsed_ms)
        recorded = self.passed + self.failed
        require(len(recorded) == len(set(recorded)))
        require(self.groups > 0 or not (self.ambiguous or self.unnamed))


@dataclass(frozen=True)
class Run(Fact):
    schema: Literal["harness-ux-run/1"]
    revision: str
    plan: Digest
    writer: Digest
    venue: Literal["fixture", "private-qa"]
    runtime: str
    cases: tuple[Observation, ...]

    def validate(self) -> None:
        revision(self.revision)
        text(self.runtime)
        require(len({o.id for o in self.cases}) == len(self.cases))
        require(len({o.evidence for o in self.cases}) == len(self.cases))


@dataclass(frozen=True)
class Judgment(Fact):
    id: str
    evidence: Digest
    goal_only: bool
    hierarchy: Rating
    language: Rating
    consistency: Rating
    accessibility: Rating
    recovery: Rating
    understanding: Rating


@dataclass(frozen=True)
class Review(Fact):
    schema: Literal["harness-ux-review/1"]
    revision: str
    plan: Digest
    baseline: Digest | None
    run: Digest
    reviewer: Digest
    cases: tuple[Judgment, ...]

    def validate(self) -> None:
        revision(self.revision)
        require(len({r.id for r in self.cases}) == len(self.cases))
        require(len({r.evidence for r in self.cases}) == len(self.cases))


def _object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    require(len(pairs) == len(result))
    return result


def _invalid(_: str) -> None:
    raise ValueError


def read[T: Fact](path: Path, cls: type[T], pin: str | None = None) -> tuple[T, str]:
    """Read exactly the bytes used for each digest. No symlink or special-file inputs."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            require(stat.S_ISREG(os.fstat(fd).st_mode))
            data = stream.read()
        digest = hashlib.sha256(data).hexdigest()
        if pin is not None and digest != pin:
            raise HarnessError("ux_pin")
        obj: object = json.loads(
            data.decode("utf-8"), object_pairs_hook=_object, parse_constant=_invalid
        )
        return cls.from_dict(obj), digest
    except HarnessError as e:
        if e.code == "ux_pin":
            raise
        raise HarnessError("ux_invalid") from None
    except OSError, ValueError, TypeError, OverflowError, RecursionError:
        raise HarnessError("ux_invalid") from None
