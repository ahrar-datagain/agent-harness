"""Actual SQL and immutable artifact reads are bounded independently of case count."""

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from .test_receipts import SNAP, approve, execution, recorder, report


@pytest.mark.parametrize("cases", [1, 1000])
def test_statement_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cases: int
) -> None:
    b = recorder(tmp_path)
    approve(b, cases)
    connect = sqlite3.connect
    calls: list[str] = []

    def traced(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        connection = connect(*args, **kwargs)
        connection.set_trace_callback(lambda sql: calls.append(sql.split(" ", 1)[0]))
        return connection

    monkeypatch.setattr(sqlite3, "connect", traced)
    started = b.begin(SNAP)
    b.current(started)
    done = b.finish(started, execution(report(*(["passed"] * cases))))
    assert done.approved_pass
    assert (len(calls), calls.count("PRAGMA")) == (52, 32)
    calls.clear()
    assert b.latest() == done
    assert (len(calls), calls.count("PRAGMA")) == (18, 16)


@pytest.mark.parametrize("runs", [1, 1000])
def test_one_history_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runs: int
) -> None:
    import time

    from harness_evidence import artifacts

    b = recorder(tmp_path)
    approve(b)
    e = execution(report("passed", "passed"))
    for _ in range(runs):
        assert b.finish(b.begin(SNAP), e).approved_pass
    connect = sqlite3.connect
    calls: list[str] = []
    opened: list[str] = []

    def traced(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        connection = connect(*args, **kwargs)
        connection.set_trace_callback(lambda sql: calls.append(sql.split(" ", 1)[0]))
        return connection

    from harness_core.project import regular as original

    def counted(path: Path, *, private: bool = False) -> Any:
        opened.append(path.name)
        return original(path, private=private)

    monkeypatch.setattr(sqlite3, "connect", traced)
    monkeypatch.setattr(artifacts, "regular", counted)
    start = time.monotonic()
    fresh = recorder(tmp_path)
    admission = fresh.begin(SNAP)
    fresh.current(admission)
    assert fresh.finish(admission, e).approved_pass
    assert (len(calls), calls.count("PRAGMA")) == (52, 32)
    print(
        "history",
        runs,
        "check statements",
        len(calls),
        "private reads",
        len(opened),
        "ms",
        round((time.monotonic() - start) * 1000, 2),
    )
    calls.clear()
    opened.clear()
    start = time.monotonic()
    assert recorder(tmp_path).latest().approved_pass
    assert (len(calls), calls.count("PRAGMA"), len(opened)) == (18, 16, 3)
    print(
        "history",
        runs,
        "status statements",
        len(calls),
        "private reads",
        len(opened),
        "ms",
        round((time.monotonic() - start) * 1000, 2),
    )
