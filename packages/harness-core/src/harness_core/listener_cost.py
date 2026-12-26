"""What our own checks cost: one row for each hour, written by the listener and read by whoever wants to know.

It stands alone, because it goes to other machines with the few files that a run there needs."""

import json
import time
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, cast

from harness_core import files
from harness_core.errors import HarnessError

type Row = dict[str, Any]

HOURS: Final = 48
HOUR_S: Final = 3600
"""So long after the last hourly look the next one is due."""


def folder(state: Path) -> Path:
    return state / "listener"


@dataclass
class Costs:
    """For each hour: how many steps, the processor and the waiting of all of it in milliseconds, and each part alone."""

    file: Path
    hours: dict[str, Row] = field(default_factory=dict[str, Row])
    changed: bool = False
    own: float = field(default_factory=time.process_time)

    def load(self) -> None:
        with suppress(OSError, HarnessError):
            said = files.read_state(self.file, default={})
            if isinstance(said, dict) and isinstance(rows := said.get("hours"), dict):
                self.hours = cast(dict[str, Row], rows)

    def hour(self) -> Row:
        self.changed = True
        new: Row = {"steps": 0, "ms": 0.0, "waited": 0.0, "late": 0, "parts": {}}
        return self.hours.setdefault(time.strftime("%Y-%m-%dT%H"), new)

    def part(self, name: str, ms: float, late: bool) -> None:
        row = self.hour()["parts"].setdefault(name, [0, 0.0, 0])
        row[0] += 1
        row[1] = round(row[1] + ms, 2)
        row[2] += late

    def save(self) -> None:
        now = time.process_time()
        if not self.changed:
            return
        self.hour()["ms"] += (now - self.own) * 1000
        self.own = now
        self.hours = dict(sorted(self.hours.items())[-HOURS:])
        self.changed = False
        files.atomic_write(self.file, json.dumps({"hours": self.hours}).encode())


def cost(state: Path) -> dict[str, Row]:
    """What was written down of each hour."""
    costs = Costs(folder(state) / "costs.json")
    costs.load()
    return costs.hours


def per_step(rows: list[Row]) -> tuple[float, float, int]:
    """Processor and waiting for one step, in milliseconds, and how many steps there were."""
    steps = sum(row["steps"] for row in rows)
    each = max(steps, 1)
    return sum(row["ms"] for row in rows) / each, sum(row["waited"] for row in rows) / each, steps  # fmt: skip


def said(state: Path, last: int = 24) -> str:
    """The one number: what our own checks cost for each step of an agent. Empty if nothing was asked yet."""
    ms, waited, steps = per_step([*cost(state).values()][-last:])
    if not steps:
        return ""
    return f"Our own checks: {ms:.1f} ms of processor and {waited:.1f} ms of waiting for each step of an agent ({steps:,} steps)"  # fmt: skip
