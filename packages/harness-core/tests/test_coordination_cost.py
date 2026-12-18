"""Keep a fixed graph page bounded as unrelated tasks and event history grow."""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from harness_core import paths
from harness_core.coordination import commands, engine, updates
from harness_core.coordination.store import Doc, Store, digest
from harness_core.coordination.view import View

LEAD = digest("lead")
WRITER = digest("member")
OTHER = digest("neighbor")


def seed(store: Store, amount: int, who: str) -> None:
    with store.open(write=True) as db:
        start = db.execute("SELECT updated+1 FROM project").fetchone()[0]
        stop = start + amount - 1
        db.execute(
            """WITH RECURSIVE n(i) AS (SELECT ? UNION ALL SELECT i+1 FROM n WHERE i<?)
          INSERT INTO events SELECT i,1,?,1,'work','n'||i,'op'||i,'fp','{}' FROM n""",
            (start, stop, LEAD),
        )
        db.execute(
            """INSERT INTO tasks SELECT target,seq,seq,NULL,?,NULL,'Inspect','Check',NULL,NULL,NULL,0,'[]'
                 FROM events WHERE seq>=?""",
            (who, start),
        )
        db.execute(
            "INSERT INTO resources SELECT id,id FROM tasks WHERE created>=?", (start,)
        )
        db.execute(
            "INSERT INTO needs SELECT id,'shared' FROM tasks WHERE created>=?", (start,)
        )
        db.execute(
            "INSERT INTO requires SELECT id,'n3' FROM tasks WHERE created>=? AND id!='n3'",
            (start,),
        )
        db.execute("UPDATE project SET updated=?", (stop,))
        if who == OTHER:
            db.execute(
                """INSERT INTO effects
               SELECT id,id,seq,1,owner,'publish',id,'pending',seq,NULL
               FROM tasks WHERE created>=?""",
                (start,),
            )


def measure(
    db: sqlite3.Connection, store: Store, limit: int, after: int
) -> tuple[int, int, Doc, list[str]]:
    statements: list[str] = []
    steps = 0

    def progress() -> int:
        nonlocal steps
        steps += 100
        return 0

    v = View(store, db, WRITER)
    db.set_trace_callback(statements.append)
    db.set_progress_handler(progress, 100)
    try:
        out = v.board(limit=limit, after=after)
    finally:
        db.set_progress_handler(None, 0)
        db.set_trace_callback(None)
    plans = [
        str(x[3]) for sql in statements for x in db.execute("EXPLAIN QUERY PLAN " + sql)
    ]
    return len(statements), steps, out, plans


def test_keyset_graph_plan_and_skew(tmp_path: Path) -> None:
    root = tmp_path / "work"
    root.mkdir()
    store = Store(paths.resolve({"HOME": str(tmp_path)}), root)
    commands.initialize(store, LEAD, name="example")
    engine.execute(
        store,
        LEAD,
        {
            "op": "topic",
            "generation": 1,
            "id": "shared",
            "version": 0,
            "request": "first",
            "source": "source",
            "note": "one",
        },
    )
    seed(store, 1000, WRITER)
    with store.open() as db:
        one = measure(db, store, 1, 0)
        page = measure(db, store, 20, 902)
        many = measure(db, store, 1000, 0)
    assert len(one[2]["tasks"]) == 1 and len(many[2]["tasks"]) == 1000
    assert one[0] == page[0] == many[0]
    assert page[2]["tasks"][0]["id"] == "n903" and page[2]["next"] == 922
    assert all(
        t["waiting"] == ["n3"] and t["needs"][0]["seq"] == 2 for t in page[2]["tasks"]
    )
    # The old correlated scan visited every waiting task for each output row.
    # Require roughly linear growth from a 20-row page to 1,000, with 2x slack.
    assert many[1] < page[1] * 100
    seed(store, 10000, OTHER)

    def read(_: int) -> int:
        with store.open() as db:
            calls, cost, result, plans = measure(db, store, 20, 902)
            assert result["tasks"] == page[2]["tasks"] and calls == page[0]
            assert not any("CORRELATED SCALAR SUBQUERY" in p for p in plans)
            assert any("by_owner" in p for p in plans)
            return cost

    with ThreadPoolExecutor(max_workers=4) as readers:
        assert max(readers.map(read, range(8))) < page[1] * 2
    latest = engine.execute(
        store,
        LEAD,
        {
            "op": "topic",
            "generation": 1,
            "id": "shared",
            "version": 2,
            "request": "next",
            "source": "source",
            "note": "two",
        },
    )
    with store.open() as db:
        v = View(store, db, WRITER)
        assert v.one("n999")["version"] == latest["position"]
        assert v.board(after=1002)["tasks"] == []
        replay = updates.changes(v, latest["position"] - 1)
        assert {e["subject"] for e in replay["events"]} == {
            f"n{i}" for i in range(3, 1003)
        }
        assert len(replay["events"]) == 1000
