"""Direct traversal, shared evidence and graph cost checks."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from harness_core import clock, decisions, leak, paths
from harness_core.coordination import commands, engine
from harness_core.coordination.store import Store, canonical, digest
from harness_core.coordination.view import View

LEAD, OWNER, REVIEWER, OTHER = map(digest, ("lead", "owner", "reviewer", "other"))
START = 1_800_000_000_000_000_000


def graph(
    home: Path, size: int, shape: str, *, pins: bool = False
) -> tuple[Store, Callable[[], None]]:
    root = home / "work"
    root.mkdir(parents=True)
    timer = clock.ManualClock(START)
    store = Store(paths.resolve({"HOME": str(home)}), root, timer=timer)
    key = decisions.DecisionKey(
        digest("tenant"), digest("project"), digest("unit"), "edit", 1, digest("id")
    )
    commands.initialize(
        store, LEAD, name="sample", tenant=key.tenant, project_key=key.project
    )
    facts = decisions.DecisionStore(
        store.config,
        key.tenant,
        key.project,
        clock=timer,
        denylist=leak.Denylist.empty(),
    )
    record = decisions.RecordRef(key, "scope", digest("scope"))
    source = decisions.Provenance(
        "person", digest("request"), digest("source"), LEAD, "person", digest("run")
    )
    values = "[]"
    if pins:
        body = decisions.Scope(
            1,
            digest("workflow"),
            OWNER,
            "writer",
            LEAD,
            ("edit",),
            (digest("dest"),),
            (),
            (),
            clock.utc_stamp(START + 10**13),
        )
        pin = facts.append(
            decisions.Event(record, digest("event")[:32], 1, source, body),
            expected_revision=0,
        ).version
        values = canonical([pin.to_dict()])

    def revoke() -> None:
        facts.invalidate(
            record,
            "revoked",
            expected_revision=1,
            event_id=digest("withdraw")[:32],
            sequence=2,
            provenance=source,
        )

    engine.execute(
        store,
        LEAD,
        dict(
            op="topic",
            id="input",
            generation=1,
            request="topic",
            note="proposal text",
            origin="proposal",
            source="record",
            version=0,
        ),
    )
    with store.open(write=True) as db:
        db.execute(
            """WITH RECURSIVE items(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM items WHERE i<?),
            kinds(step,kind,actor) AS (VALUES(0,'work',?),(1,'submit',?),(2,'assess',?),(3,'review',?))
            INSERT INTO events SELECT 4*i-1+step,1800000000,actor,1,kind,'n'||i,kind||i,'d','{}'
            FROM items CROSS JOIN kinds""",
            (size, LEAD, OWNER, REVIEWER, REVIEWER),
        )
        db.execute(
            """INSERT INTO tasks(id,created,seq,owner,reviewer,objective,done_when,cancelled,input_pins)
            SELECT target,seq,seq,CASE WHEN seq=3 THEN ? ELSE ? END,
                   CASE WHEN seq=3 THEN NULL ELSE ? END,'inspect','checked',0,
                   CASE WHEN seq=3 THEN ? ELSE '[]' END FROM events WHERE kind='work'""",
            (OTHER, OWNER, REVIEWER, values),
        )
        db.execute(
            "INSERT INTO needs SELECT id,'input' FROM tasks WHERE id IN ('n1','n2','n3')"
        )
        edges: list[tuple[int, int]]
        if shape == "diamond":
            edges = [(2, 1), (3, 1), (4, 2), (4, 3)]
        elif shape == "fan-in":
            edges = [(size, i) for i in range(1, size)]
        else:
            edges = [(i, i - 1 if shape == "chain" else 1) for i in range(2, size + 1)]
        db.execute(
            """INSERT INTO requires SELECT 'n'||(value->>0),'n'||(value->>1)
             FROM json_each(?)""",
            (canonical(edges),),
        )
        db.execute(
            """INSERT INTO proofs(task,version,submitted,author,evidence,result,verdict,judge,reviewed)
           SELECT id,seq,seq+1,owner,'record','private result','pass',?,seq+3 FROM tasks""",
            (REVIEWER,),
        )
        db.execute("UPDATE project SET updated=?", (size * 4 + 2,))
    return store, revoke


def test_off_page_review_and_visible_result_share_one_pin_snapshot(
    tmp_path: Path,
) -> None:
    from unittest.mock import patch

    store, _ = graph(tmp_path, 4, "diamond", pins=True)
    with store.open(write=True) as db:
        db.execute("""UPDATE tasks SET input_pins=(SELECT input_pins FROM tasks WHERE id='n1')
                      WHERE id='n2'""")
    with (
        store.open() as db,
        patch.object(
            decisions.DecisionStore,
            "check_many",
            autospec=True,
            side_effect=decisions.DecisionStore.check_many,
        ) as check,
    ):
        # n1 is hidden. n2 and the off-page n3 share the proposal and
        # inherit the pin. n2 also pins the same version directly.
        row = View(store, db, REVIEWER).one("n2")
        assert row["needs"][0]["origin"] == "withheld"
        assert not row["stale_evidence"]
        check.assert_called_once()
        assert len(check.call_args.args[1]) == 1


def test_chain_does_not_repeat_the_ancestor_walk(tmp_path: Path) -> None:
    def work(n: int) -> tuple[int, int]:
        store, _ = graph(tmp_path / str(n), n, "chain")
        sql: list[str] = []
        steps = 0

        def count() -> int:
            nonlocal steps
            steps += 1000
            return 0

        with store.open() as db:
            v = View(store, db, LEAD)
            db.set_trace_callback(sql.append)
            db.set_progress_handler(count, 1000)
            try:
                rows = v.board(complete=True)["tasks"]
            finally:
                db.set_trace_callback(None)
                db.set_progress_handler(None, 0)
        assert len(rows) == n and all(r["status"] == "verified" for r in rows)
        return len(sql), steps

    small, large = work(50), work(500)
    assert large[0] == small[0]
    assert large[1] < 20 * small[1], (small, large)
