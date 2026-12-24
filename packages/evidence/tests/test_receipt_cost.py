"""Trace complete SQL templates and private reads on the selected store."""

import sqlite3
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from harness_core import files
from harness_core.project import regular
from harness_evidence import artifacts, run

from .test_receipts import ARGV, SNAP, approve, execution, recorder, report

type Trace = tuple[tuple[str, ...], tuple[str, ...]]


def measure(root: Path, *, cases: int, history: int) -> Trace:
    b = recorder(root)
    approve(b, cases)
    observation = execution(report(*(["passed"] * cases)))
    program = run.runtime(ARGV)
    with (
        # The runs of before are real ones. Only the program is hashed once for all of them, and none of them has to
        # survive a power cut. What is measured below does all of it.
        patch.object(run, "runtime", return_value=program),
        patch.object(files, "_sync"),
    ):
        for _ in range(history):
            assert b.finish(b.begin(SNAP), observation).approved_pass

    connect = sqlite3.connect
    calls: list[str] = []
    executed: list[str] = []
    opened: list[str] = []

    class Recording(sqlite3.Connection):
        def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
            calls.append(sql)
            return super().execute(sql, parameters)

    def traced(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        connection = connect(*args, factory=Recording, **kwargs)
        connection.set_trace_callback(lambda sql: executed.append(sql.split()[0]))
        return connection

    def counted(path: Path, *, private: bool = False) -> Any:
        opened.append(path.name)
        return regular(path, private=private)

    def record(label: str, start: float, expected: int, reads: int) -> tuple[str, ...]:
        # Compare actual execution too. An unexpected cursor, trigger or
        # implicit transaction must not disappear from the template count.
        assert [s.split()[0] for s in calls] == executed
        data = len(calls) - executed.count("PRAGMA")
        assert (data, len(opened)) == (expected, reads)
        print(
            "cases",
            cases,
            "history",
            history,
            label,
            "statements",
            len(calls),
            "data",
            data,
            "private reads",
            len(opened),
            "ms",
            round((time.monotonic() - start) * 1000, 2),
        )
        return tuple(calls)

    with pytest.MonkeyPatch.context() as measured:
        measured.setattr(sqlite3, "connect", traced)
        measured.setattr(artifacts, "regular", counted)
        start = time.monotonic()
        fresh = recorder(root)
        admission = fresh.begin(SNAP)
        fresh.current(admission)
        done = fresh.finish(admission, observation)
        assert done.approved_pass
        check = record("check", start, 20, 4)
        calls.clear()
        executed.clear()
        opened.clear()
        start = time.monotonic()
        assert recorder(root).latest() == done
        status = record("status", start, 2, 3)
    return check, status


@pytest.mark.parametrize("scale", ["cases", "history"])
def test_statement_count(tmp_path: Path, scale: str) -> None:
    def sample(size: int) -> Trace:
        return measure(
            tmp_path / str(size),
            cases=size if scale == "cases" else 1,
            history=size if scale == "history" else 0,
        )

    # Fixed connection checks belong to the store. Retain every one in the
    # ordered comparison here, without freezing that store's setup protocol.
    assert sample(1) == sample(1000)
