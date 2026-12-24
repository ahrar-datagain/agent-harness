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
            """INSERT INTO tasks(id,created,seq,parent,owner,reviewer,objective,done_when,ticket,due,hold,cancelled,input_pins)
                 SELECT target,seq,seq,NULL,?,NULL,'Inspect','Check',NULL,NULL,NULL,0,'[]'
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


def test_scoped_recovery_and_fanout_are_batched(tmp_path: Path) -> None:
    from harness_core import clock
    from harness_core.coordination import attention

    root = tmp_path / "work"
    root.mkdir()
    store = Store(
        paths.resolve({"HOME": str(tmp_path)}),
        root,
        timer=clock.ManualClock(1_800_000_000_000_000_000),
    )
    commands.initialize(store, LEAD, name="example")
    engine.execute(
        store,
        LEAD,
        dict(
            op="topic",
            id="shared",
            generation=1,
            request="test",
            note="test",
            version=0,
            source="example",
        ),
    )
    seed(store, 1000, WRITER)

    def watch(
        which: str, limit: int, who: str = WRITER
    ) -> tuple[int, int, list[str], list[Doc]]:
        steps = 0

        def step() -> int:
            nonlocal steps
            steps += 100
            return 0

        sql: list[str] = []
        with store.open() as db:
            v = View(store, db, who)
            db.set_trace_callback(sql.append)
            db.set_progress_handler(step, 100)
            try:
                if which == "deadline":
                    result = attention.deadlines(v, "", limit)["alerts"]
                elif which == "impact":
                    result = attention.impact(v, "shared", "", limit)["consumers"]
                else:
                    result = attention.catch_up(v, 0, limit)["work"]
            finally:
                db.set_trace_callback(None)
                db.set_progress_handler(None, 0)
            plans = [e[3] for q in sql for e in db.execute("EXPLAIN QUERY PLAN " + q)]
        return len(sql), steps, plans, result

    with store.open(write=True) as db:
        db.execute("UPDATE tasks SET due=1")
    cases = ("deadline", "impact", "catch")
    base = {case: watch(case, 20) for case in cases}
    for key in cases:
        one = watch(key, 1)
        many = watch(key, 1000)
        assert (
            one[0] == many[0] == base[key][0]
            and len(one[3]) == 1
            and len(many[3]) == 1000
        )
        assert many[1] < base[key][1] * 100
    assert any("owner_due" in s for s in base["deadline"][2])
    assert any("owner_task_key" in s for s in base["impact"][2])
    seed(store, 10000, OTHER)
    with store.open(write=True) as db:
        db.execute("UPDATE tasks SET due=1 WHERE owner=?", (OTHER,))
    for key in cases:
        changed = watch(key, 20)
        assert (
            changed[0] == base[key][0]
            and changed[1] < base[key][1] * 2
            and changed[3] == base[key][3]
        )
        assert all(r["owner"] == OTHER for r in watch(key, 20, OTHER)[3])
        assert len(watch(key, 20, LEAD)[3]) == 20


def test_closed_history_does_not_hide_the_first_overdue_work(tmp_path: Path) -> None:
    from harness_core import clock
    from harness_core.coordination import attention, focus

    root = tmp_path / "work"
    root.mkdir()
    store = Store(
        paths.resolve({"HOME": str(tmp_path)}),
        root,
        timer=clock.ManualClock(1_800_000_000_000_000_000),
    )
    commands.initialize(store, LEAD, name="example")
    engine.execute(
        store,
        LEAD,
        dict(
            op="topic",
            id="shared",
            generation=1,
            request="test",
            note="test",
            version=0,
            source="example",
        ),
    )
    seed(store, 1000, WRITER)
    with store.open(write=True) as db:
        db.execute("UPDATE tasks SET due=1")
        db.execute(
            """INSERT INTO proofs(task,version,submitted,author,evidence,result,verdict,judge,reviewed)
           SELECT id,seq,seq,owner,'record','passed','pass',?,seq FROM tasks""",
            (LEAD,),
        )
        focus.reconcile(db)
    with store.open() as db:
        v = View(store, db, WRITER)
        assert not any(attention.crossings(v, 0))
        assert not attention.catch_up(v, 0, 1)["next"]
        assert not attention.deadlines(v, "", 1)["next"]
    engine.execute(
        store,
        LEAD,
        dict(
            op="work",
            id="follow-up",
            generation=1,
            request="live",
            objective="Review",
            done_when="Proof",
            due="2026-01-02",
            owner=WRITER,
            reviewer=OTHER,
        ),
    )

    def cold() -> tuple[int, int]:
        with store.open() as db:
            v = View(store, db, WRITER)
            statements: list[str] = []
            steps = 0

            def count() -> int:
                nonlocal steps
                steps += 100
                return 0

            db.set_trace_callback(statements.append)
            db.set_progress_handler(count, 100)
            try:
                work = attention.catch_up(v, 0, 1)
                due = attention.deadlines(v, "", 1)
                assert [item["id"] for item in work["work"]] == [
                    "follow-up"
                ] and not work["next"]
                assert [item["id"] for item in due["alerts"]] == [
                    "follow-up"
                ] and not due["next"]
            finally:
                db.set_trace_callback(None)
                db.set_progress_handler(None, 0)
            plans = [
                e[3] for q in statements for e in db.execute("EXPLAIN QUERY PLAN " + q)
            ]
            assert any("active_owned" in s for s in plans)
            assert any("owner_due" in s for s in plans)
            return len(statements), steps

    baseline = cold()
    seed(store, 10000, WRITER)
    with store.open(write=True) as db:
        db.execute("UPDATE tasks SET due=1 WHERE id!='follow-up'")
        db.execute(
            """INSERT OR IGNORE INTO proofs(task,version,submitted,author,evidence,result,verdict,judge,reviewed)
           SELECT id,seq,seq,owner,'record','passed','pass',?,seq FROM tasks WHERE id!='follow-up'""",
            (LEAD,),
        )
        focus.reconcile(db)
    later = cold()
    assert baseline[0] == later[0] and later[1] < 2 * baseline[1]
    result = engine.execute(
        store,
        LEAD,
        dict(
            op="topic",
            id="shared",
            generation=1,
            request="change",
            note="Updated",
            version=2,
            source="new",
        ),
    )
    with store.open() as db:
        assert db.execute("SELECT COUNT(*) FROM invalidated").fetchone()[0] == 1
        assert (
            db.execute("SELECT COUNT(*) FROM tasks WHERE settled=1").fetchone()[0]
            == 11000
        )
        assert all(
            t["version"] == result["position"]
            for t in attention.catch_up(View(store, db, WRITER), 0, 10)["work"]
        )

    # A single change reopens eleven thousand consumers. Bound the page
    # after invalidation too, across owners, the lead and an unrelated actor.
    for person in (WRITER, LEAD, OTHER):
        with store.open() as db:
            v = View(store, db, person)
            costs: list[int] = []
            statements: list[str] = []

            def sample() -> int:
                costs.append(1)
                return 0

            db.set_trace_callback(statements.append)
            db.set_progress_handler(sample, 100)
            try:
                work = attention.catch_up(v, 0, 20)["work"]
                due = attention.deadlines(v, "", 20)["alerts"]
                attention.crossings(v, 1)
            finally:
                db.set_trace_callback(None)
                db.set_progress_handler(None, 0)
            assert len(work) == len(due) == (1 if person == OTHER else 20)
            # Even one full scan would exceed 110,000 operations on this
            # fixture. Include both projections with slack for planner changes.
            assert len(costs) * 100 < 100_000
            plans = [
                e[3] for q in statements for e in db.execute("EXPLAIN QUERY PLAN " + q)
            ]
            assert any("awake_" in t for t in plans)
            assert not any("SCAN watched" in t for t in plans)
            assert len({item["id"] for item in due}) == len(due)


def test_recent_assignment_does_not_bypass_the_active_index(tmp_path: Path) -> None:
    from harness_core.coordination import attention

    root = tmp_path / "work"
    root.mkdir()
    store = Store(paths.resolve({"HOME": str(tmp_path)}), root)
    commands.initialize(store, LEAD, name="example")
    engine.execute(
        store,
        LEAD,
        dict(
            op="work",
            id="recent",
            generation=1,
            request="new",
            owner=WRITER,
            objective="Inspect",
            done_when="Checked",
        ),
    )
    with store.open(write=True) as db:
        # Older settled-only row with no watch and no retained proof.
        db.execute("UPDATE tasks SET settled=1 WHERE id='recent'")
        v = View(store, db, WRITER)
        assert not v.board(active=True)["tasks"]
        assert not attention.assignments(v)["assignments"]


def test_assignment_hydration_merges_one_page_and_recent_keys(tmp_path: Path) -> None:
    from unittest.mock import patch

    from harness_core.coordination import attention, focus

    root = tmp_path / "work"
    root.mkdir()
    store = Store(paths.resolve({"HOME": str(tmp_path)}), root)
    commands.initialize(store, LEAD, name="example")
    topic: Doc = dict(op="topic", id="shared", generation=1, source="input")
    engine.execute(store, LEAD, dict(topic, version=0, request="first", note="one"))
    seed(store, 1000, WRITER)
    with store.open(write=True) as db:
        # Both roles have hundreds of open and independently passed items.
        db.execute(
            """UPDATE tasks SET owner=CASE WHEN created%2 THEN ? ELSE ? END,
               reviewer=CASE WHEN created%2 THEN ? ELSE ? END""",
            (WRITER, OTHER, OTHER, WRITER),
        )
        db.execute(
            """INSERT INTO proofs(task,version,submitted,author,evidence,result,verdict,judge,reviewed)
               SELECT id,seq,seq,owner,'record','passed','pass',reviewer,seq
               FROM tasks WHERE created<=502"""
        )
        focus.reconcile(db)
    engine.execute(store, LEAD, dict(topic, version=2, request="second", note="two"))
    with store.open(write=True) as db:
        # The 50 most recent events concern distinct older, reopened tasks,
        # disjoint from both limits' pages of newly created assignments.
        db.execute(
            """INSERT INTO events SELECT 1001+created,1,?,1,'assign',id,'a'||id,'fp','{}'
               FROM tasks WHERE created BETWEEN 3 AND 52""",
            (LEAD,),
        )
        db.execute("UPDATE project SET updated=(SELECT max(seq) FROM events)")
    with store.open() as db:
        v = View(store, db, WRITER)
        for limit in (1, 50):
            with patch.object(v, "selected", wraps=v.selected) as hydrate:
                page = attention.assignments(v, limit=limit)
            hydrate.assert_called_once()
            keys: list[str] = hydrate.call_args.args[0]
            assert len(keys) == len(set(keys)) == limit + 1 + 50
            assert [r["id"] for r in page["assignments"]] == [
                f"n{i}" for i in range(52, 52 - limit, -1)
            ]
            assert page["more"]


def test_reopened_readers_batch_the_whole_fanout(tmp_path: Path) -> None:
    from typing import Any
    from unittest.mock import patch

    from harness_core import handoff, radar
    from harness_core.coordination import attention, focus, threads
    from harness_core.coordination.store import actor_for_thread

    lead = actor_for_thread("synthetic")
    connect = sqlite3.connect

    def measure_readers(size: int) -> list[int]:
        root = tmp_path / str(size)
        root.mkdir()
        store = Store(paths.resolve({"HOME": str(tmp_path)}), root)
        commands.initialize(store, lead, name="example")
        topic: Doc = dict(op="topic", id="shared", generation=1, source="input")
        engine.execute(store, lead, dict(topic, version=0, request="first", note="one"))
        seed(store, size, lead)
        with store.open(write=True) as db:
            db.execute("UPDATE tasks SET due=1")
            db.execute(
                """INSERT INTO proofs(task,version,submitted,author,evidence,result,verdict,judge,reviewed)
                   SELECT id,seq,seq,owner,'record','passed','pass',?,seq FROM tasks""",
                (OTHER,),
            )
            focus.reconcile(db)
            assert db.execute("SELECT sum(settled) FROM tasks").fetchone()[0] == size
        engine.execute(
            store, lead, dict(topic, version=2, request="second", note="two")
        )
        calls: list[int] = []
        sql: list[str] = []

        def trace(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            db = connect(*args, **kwargs)
            if str(args[0]).startswith(store.file.as_uri()):
                db.set_trace_callback(sql.append)
            return db

        def record() -> None:
            calls.append(len(sql))
            sql.clear()

        with (
            patch("sqlite3.connect", side_effect=trace),
            patch.dict("os.environ", T3CODE_THREAD_ID="synthetic"),
        ):
            assert radar.snapshot(store.config, root)["team"]["open_tasks"] == size
            record()
            state = handoff.collect_state(
                store.config, root, radar.current_actor(), full=False
            )
            assert len(state["tasks"]) == size
            record()
            with store.open() as db:
                v = View(store, db, lead)
                sql.clear()
                assert threads.busy(v)
                record()
                assert len(attention.assignments(v, limit=size)["assignments"]) == size
                record()
                assert len(attention.deadlines(v, "", size)["alerts"]) == size
                record()
                report = v.board(complete=True, active=True)
                assert report["health"]["open"] == size
                record()
        return calls

    small = measure_readers(1)
    assert small == measure_readers(1000)
    assert all(small)


def test_format_deltas_batched_constant_sql_and_outside_write_txn(
    tmp_path: Path,
) -> None:
    from contextlib import contextmanager

    from harness_core.coordination import delivery
    from harness_core.coordination.store import actor_for_thread

    root = tmp_path / "work"
    root.mkdir()
    store = Store(paths.resolve({"HOME": str(tmp_path)}), root)
    lead_thread = "t3-lead"
    lead_actor = actor_for_thread(lead_thread)
    writer_thread = "t3-writer"
    writer_actor = actor_for_thread(writer_thread)
    reviewer_thread = "t3-reviewer"
    reviewer = actor_for_thread(reviewer_thread)
    commands.initialize(store, lead_actor, name="example", host_project="proj-1")
    engine.execute(
        store,
        lead_actor,
        {
            "op": "settings",
            "generation": 1,
            "position": 1,
            "request": "enable-delivery",
            "delivery": True,
        },
    )
    # Create one submitted task with an unassessed blind reviewer and one regular task.
    engine.execute(
        store,
        lead_actor,
        {
            "op": "work",
            "id": "blind-task",
            "generation": 1,
            "request": "w-blind",
            "objective": "SECRET_OBJECTIVE_DO_NOT_LEAK",
            "done_when": "Tests pass",
            "owner": writer_actor,
            "reviewer": reviewer,
        },
    )
    with store.open(write=True) as db:
        head = db.execute("SELECT updated FROM project").fetchone()[0]
        db.execute(
            """INSERT INTO proofs(task,version,submitted,author,evidence,result,verdict,judge,reviewed)
               VALUES('blind-task',?,?,?,'ev','SECRET_AUTHOR_CONCLUSION',NULL,NULL,NULL)""",
            (head, head, writer_actor),
        )
        # Seed 1,000 distinct routed recipients with their own tasks and events.
        start = head + 1
        recipients: list[tuple[str, str, int, int]] = [
            (lead_actor, lead_thread, 0, head),
            (writer_actor, writer_thread, 0, head),
            (reviewer, reviewer_thread, 0, head),
        ]
        for idx in range(997):
            thread_id = f"t3-worker-{idx}"
            actor = actor_for_thread(thread_id)
            seq = start + idx
            recipients.append((actor, thread_id, seq - 1, seq))
            tid = f"bulk-{idx}"
            db.execute(
                "INSERT INTO events VALUES(?,1,?,1,'work',?,?,?,?)",
                (seq, lead_actor, tid, f"req-bulk-{idx}", "fp", "{}"),
            )
            db.execute(
                """INSERT INTO tasks(id,created,seq,parent,owner,reviewer,objective,done_when,ticket,due,hold,cancelled,input_pins)
                   VALUES(?,?,?,NULL,?,NULL,'Task','Done',NULL,NULL,NULL,0,'[]')""",
                (tid, seq, seq, actor),
            )
        final_head = start + 997 - 1
        db.execute("UPDATE project SET updated=?", (final_head,))
        db.execute("UPDATE relay SET cursor=?", (final_head,))
        for actor, thread_id, since, _through in recipients[:60]:
            db.execute(
                "INSERT OR IGNORE INTO routes(actor,thread) VALUES(?,?)",
                (actor, thread_id),
            )
            db.execute(
                "INSERT OR REPLACE INTO sessions(actor,announced,generation,hinted) VALUES(?,?,1,?)",
                (actor, since, since),
            )

    def measure_batch(reqs: list[tuple[str, int, int]]) -> tuple[int, dict[str, str]]:
        sql: list[str] = []
        with store.open() as db:
            v = View(store, db, lead_actor)
            db.set_trace_callback(sql.append)
            try:
                out = updates.format_deltas(v, reqs)
            finally:
                db.set_trace_callback(None)
        return len(sql), out

    one_sql, one_out = measure_batch([(writer_actor, 0, final_head)])
    two_sql, two_out = measure_batch(
        [(writer_actor, 0, final_head), (reviewer, 0, final_head)]
    )
    skew_sql, skew_out = measure_batch(
        [(actor, 0, final_head) for actor, _, _, _ in recipients]
        + [(digest("outsider"), 0, final_head)]
    )
    distinct_sql, distinct_out = measure_batch(
        [(actor, since, through) for actor, _, since, through in recipients]
        + [(digest("outsider"), 0, final_head)]
    )
    assert one_sql == two_sql == skew_sql == distinct_sql == 2
    assert len(distinct_out) == 1000
    assert digest("outsider") not in distinct_out
    assert one_out[writer_actor] == two_out[writer_actor] == skew_out[writer_actor]
    assert "Assess independently before opening author notes" in distinct_out[reviewer]
    assert "SECRET_OBJECTIVE_DO_NOT_LEAK" not in distinct_out[reviewer]
    assert "SECRET_AUTHOR_CONCLUSION" not in distinct_out[reviewer]
    assert "(+more)" in skew_out[lead_actor]

    with store.open() as db:
        v = View(store, db, lead_actor)
        for actor, _, since, through in recipients[:5]:
            assert updates.format_delta(v, actor, since, through) == distinct_out[actor]

    # Verify public delivery.relay runs zero delta SQL inside any write transaction and
    # constant SQL across 1 recipient vs 50 recipients.
    orig_open = store.open

    def measure_relay(limit: int) -> tuple[int, int, list[Doc]]:
        with store.open(write=True) as db:
            db.execute("DELETE FROM outbox")
            for actor, _, _, through in recipients[:60]:
                db.execute(
                    "INSERT INTO outbox(actor,upto,status,retry,next_retry_at) VALUES(?,?,'ready',0,0)",
                    (actor, through),
                )
        write_sql: list[str] = []
        read_sql: list[str] = []
        delivered_notices: list[Doc] = []

        @contextmanager
        def tracked(*, write: bool = False):
            with orig_open(write=write) as db:
                sink = write_sql if write else read_sql
                db.set_trace_callback(sink.append)
                try:
                    yield db
                finally:
                    db.set_trace_callback(None)

        def fake_transport(payload: Doc) -> Doc:
            if payload.get("inspect"):
                return {
                    "items": [
                        {
                            "threadId": n["threadId"],
                            "verified": True,
                            "status": "running",
                        }
                        for n in payload["notices"]
                    ]
                }
            delivered_notices.extend(payload["notices"])
            return {
                "items": [
                    {
                        "threadId": n["threadId"],
                        "delivery": "steered",
                        "runId": "run-1",
                        "messageId": f"msg-{i}",
                    }
                    for i, n in enumerate(payload["notices"])
                ]
            }

        store.open = tracked  # type: ignore[method-assign]
        try:
            summary = delivery.relay(
                store, lead_actor, limit=limit, transport=fake_transport
            )
        finally:
            store.open = orig_open  # type: ignore[method-assign]
        assert summary["steered"] == limit
        return len(write_sql), len(read_sql), delivered_notices

    w1, r1, notices1 = measure_relay(1)
    w50, r50, notices50 = measure_relay(50)
    assert len(notices1) == 1 and len(notices50) == 50
    assert r1 == r50  # constant read-only SQL (1 View + 2 format_deltas + 1 backlog)
    assert w50 == w1  # constant write-txn SQL regardless of recipient count
    assert all(
        str(n.get("text", "")).startswith("Harness delta (g1,") for n in notices50
    )
