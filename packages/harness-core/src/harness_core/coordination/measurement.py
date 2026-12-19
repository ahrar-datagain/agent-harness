"""Compare a declared delivery goal to source events on one wall clock.

Spans can overlap. Their union explains a portion of the observed duration,
never how much time a future optimization is guaranteed to save.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import cast

from .store import Doc, clean, require

UNITS = {
    "microseconds": 1,
    "milliseconds": 1_000,
    "seconds": 1_000_000,
    "minutes": 60_000_000,
    "hours": 3_600_000_000,
}
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def temporal(t: Doc) -> bool:
    return bool(
        t["workflow"] == "delivery" and t.get("metric") and t["metric"]["unit"] in UNITS
    )


def meets(goal: Doc, amount: int, scale: int = 1) -> bool:
    target = goal["target"] * scale
    return {
        "below": amount < target,
        "at_most": amount <= target,
        "at_least": amount >= target,
        "exact": amount == target,
    }[goal["rule"]]


def instant(raw: object) -> int:
    # Do not let a rounded duration turn a boundary miss into a pass.
    text = clean(raw)
    require(
        re.fullmatch(
            r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)", text
        ),
        "timestamp",
    )
    value = datetime.fromisoformat(text)
    delta = value - EPOCH
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def boundary(raw: object, expected: str) -> int:
    require(type(raw) is dict, "timestamp")
    item = cast(Doc, raw)
    require(
        item.keys() == {"event", "at", "source"} and item["event"] == expected,
        "metric_boundary",
    )
    clean(item["source"])
    return instant(item["at"])


def observed(goal: Doc, doc: Doc) -> Doc:
    clock: Doc = doc["timing"]
    require(
        type(clock) is dict
        and {"from", "to"} <= clock.keys() <= {"from", "to", "spans"},
        "timestamp",
    )
    start = boundary(clock["from"], goal["from"])
    end = boundary(clock["to"], goal["to"])
    require(start <= end, "timestamp")
    through = start
    covered = 0
    intervals: list[tuple[int, int]] = []
    spans: list[Doc] = clock.get("spans", [])
    require(type(spans) is list, "timestamp")
    for item in spans:
        require(
            type(item) is dict and item.keys() == {"name", "from", "to", "source"},
            "timestamp",
        )
        clean(item["name"])
        clean(item["source"])
        a, b = instant(item["from"]), instant(item["to"])
        require(start <= a <= b <= end, "timestamp")
        intervals.append((a, b))
    for a, b in sorted(intervals):
        covered += max(0, b - max(a, through))
        through = max(through, b)
    elapsed = end - start
    return {
        "version": doc["version"],
        "revision": doc["revision"],
        "environment": doc["environment"],
        "evidence": doc["evidence"],
        "from": clock["from"],
        "to": clock["to"],
        "spans": len(spans),
        "covered_us": covered,
        "unexplained_us": elapsed - covered,
        "elapsed_us": elapsed,
        "met": meets(goal, elapsed, UNITS[goal["unit"]]),
    }


def confirm(t: Doc, d: Doc, proof: Doc) -> None:
    sample = t["sample"]
    require(
        sample
        and sample["version"] == t["version"]
        and d.get("measurement") == t["measurement"],
        "measure_first",
    )
    require(
        (sample["revision"], sample["environment"])
        == (proof["revision"], proof["environment"]),
        "measurement_changed",
    )
    require(sample["met"], "missed_target")
