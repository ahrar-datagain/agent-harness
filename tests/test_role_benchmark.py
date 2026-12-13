"""Calibrate the offline scorer, including missing work and correlated repeats."""

from __future__ import annotations

import hashlib
import json
import runpy
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1] / "benchmarks"
BENCH = runpy.run_path(str(ROOT / "roles.py"))
CODING = runpy.run_path(str(ROOT / "coding.py"))
CASES = BENCH["cases"]()


def experiment() -> dict[str, Any]:
    return BENCH["design"](CASES, ["A", "B"], 3, 7, "same conditions")


def graded() -> dict[str, Any]:
    sheet = experiment()
    for i, row in enumerate(sheet["trials"]):
        row.update(
            state="graded",
            checks=dict.fromkeys(row["checks"], True),
            seconds=3.0,
            cost=None,
            interventions=0,
            evidence=hashlib.sha256(str(i).encode()).hexdigest(),
        )
    return sheet


def test_repeated_pair_and_cost_accounting() -> None:
    sheet = graded()
    assert len(sheet["trials"]) == 120
    for row in sheet["trials"]:
        if row["candidate"] == "B" and row["case"] == "data-plan":
            row["checks"]["strict_tuple_cursor"] = False
        if (
            row["candidate"] == "A"
            and row["case"] == "data-snapshot"
            and row["repeat"] == 3
        ):
            row["interventions"] = 1
    result = BENCH["summarize"](CASES, sheet)["roles"]["database"]
    assert result["paired"]["B"] == {
        "against": "A",
        "paired_tasks": 4,
        "wins": 1,
        "losses": 1,
        "ties": 2,
        "state": "critical_failure",
        "two_sided_sign_p": 1.0,
    }
    assert result["candidates"]["A"]["first_try_passes"] == 4
    assert result["candidates"]["A"]["passed_every_repeat"] == 3
    assert result["candidates"]["A"]["cost_total"] is None
    assert result["candidates"]["B"]["critical_failures"] == 3
    assert result["candidates"]["B"]["unassisted_passes"] == 9


def test_missing_timeout_and_critical_are_different() -> None:
    sheet = experiment()
    results = BENCH["summarize"](CASES, sheet)["roles"]
    assert all(r["paired"]["B"]["state"] == "incomplete" for r in results.values())
    sheet = graded()
    for row in sheet["trials"]:
        if row["candidate"] == "B" and row["case"] == "code-page":
            row["checks"] = dict.fromkeys(row["checks"])
            row["state"] = "unavailable" if row["repeat"] == 1 else "timeout"
    result = BENCH["summarize"](CASES, sheet)["roles"]["coding"]
    b = result["candidates"]["B"]
    assert b["attempted"] == 11 and b["timeouts"] == 2 and b["unavailable"] == 1
    assert b["fully_tested_tasks"] == 3 and b["passed_every_repeat"] == 3
    assert result["paired"]["B"]["two_sided_sign_p"] is None


@pytest.mark.parametrize(
    "fault",
    [
        "duplicate",
        "missing",
        "repeats",
        "conditions",
        "rubric",
        "integer",
        "time",
        "digest",
        "opaque",
    ],
)
def test_invalid_experiments_cannot_be_scored(fault: str) -> None:
    sheet = graded()
    row = sheet["trials"][0]
    if fault == "duplicate":
        sheet["trials"].append(row)
    if fault == "missing":
        sheet["trials"].pop()
    if fault == "repeats":
        sheet["repeats"] = 2
    if fault == "conditions":
        sheet["conditions"] = "moved"
    if fault == "rubric":
        row["checks"].popitem()
    if fault == "integer":
        row["checks"][next(iter(row["checks"]))] = 1
    if fault == "time":
        row["seconds"] = float("nan")
    if fault == "digest":
        row["evidence"] = "unverified"
    if fault == "opaque":
        row["state"] = "unknown"
    with pytest.raises(ValueError):
        BENCH["summarize"](CASES, sheet)


def test_scoring_is_deterministic_and_does_not_count_repeats_as_tasks() -> None:
    assert experiment() == experiment()
    assert BENCH["probability"](0, 0) == 1
    assert BENCH["probability"](4, 0) == 0.125
    assert BENCH["probability"](0, 8) == 0.0078125
    with pytest.raises(ValueError):
        json.loads('{"a":1,"a":2}', object_pairs_hook=BENCH["unique"])


def test_coding_checks_reject_broken_implementations() -> None:
    def bad(*args: object) -> int:
        return 0

    assert set(CODING["CASES"]) == {
        k for k, v in CASES.items() if v["role"] == "coding"
    }
    for _, run in CODING["CASES"].values():
        with pytest.raises((AssertionError, TypeError)):
            run(bad)


def test_coding_checks_accept_working_controls() -> None:
    def result(
        status: int,
        required: set[str],
        approved: set[str],
        outcomes: dict[str, str],
        waived: set[str],
    ) -> int:
        if status:
            return status
        if not approved or not approved.union(required) <= outcomes.keys():
            return 3
        allow = waived.intersection(approved) - required
        return (
            0
            if all(
                value == "passed" or (value == "skipped" and key in allow)
                for key, value in outcomes.items()
            )
            else 3
        )

    def relative(source: Path, roots: list[Path], excluded: list[Path]) -> str | None:
        target = source.resolve()
        if any(target.is_relative_to(p.resolve()) for p in excluded):
            return None
        for p in sorted(roots, key=lambda x: len(x.parts), reverse=True):
            if target.is_relative_to(p.resolve()):
                return "/".join(target.relative_to(p.resolve()).parts)
        return None

    def pages(read: Any) -> Iterator[int]:
        cursor = None
        seen: set[str | None] = set()
        while cursor not in seen:
            seen.add(cursor)
            items, cursor = read(cursor)
            yield from items
            if cursor is None:
                return
        raise ValueError

    def reconcile(
        requested: list[int], replies: Iterator[tuple[int, int]]
    ) -> list[int]:
        answers: dict[int, int] = {}
        for key, value in replies:
            if key in answers:
                raise ValueError
            answers[key] = value
        if answers.keys() != set(requested):
            raise ValueError
        return [answers[key] for key in requested]

    controls = {
        "result": result,
        "relative": relative,
        "pages": pages,
        "reconcile": reconcile,
    }
    for name, run in CODING["CASES"].values():
        run(controls[name])
