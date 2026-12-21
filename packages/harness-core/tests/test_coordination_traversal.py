"""Parity with the pre-traversal reader, including off-page and hidden inputs."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from harness_core import clock, decisions, leak, paths
from harness_core.coordination import commands, engine, updates
from harness_core.coordination.store import Doc, Store, canonical, digest
from harness_core.coordination.view import View
from harness_core.errors import HarnessError

BASE = "c985cc89de117cda4787874242158bc60cda5284"
PIN = "eaac47cdbbcc06fb141c91535cf56a472769eb24406b3a4b6237bd2bfb176249"
LEAD, OWNER, REVIEWER, OTHER, OUTSIDER = map(
    digest, ("lead", "owner", "reviewer", "other", "outsider")
)
START = 1_800_000_000_000_000_000


@pytest.fixture(scope="module")
def original() -> type[View]:
    """Git is authoritative. Shallow checkouts and archives get the identical bytes."""
    root = Path(__file__).resolve().parents[3]
    source = (Path(__file__).parent / "fixtures/view-c985cc8.txt").read_bytes()
    assert hashlib.sha256(source).hexdigest() == PIN
    if (root / ".git").exists():

        def git(*args: str) -> subprocess.CompletedProcess[bytes]:
            return subprocess.run(
                ["git", *args],
                cwd=root,
                env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
                capture_output=True,
                timeout=10,
            )

        if git("cat-file", "-e", BASE).returncode == 0:
            prefix = BASE + ":packages/harness-core/src/harness_core/coordination/"
            view = git("show", prefix + "view.py").stdout
            focus = git("show", prefix + "focus.py").stdout
            from_git = view + b"\n\n" + focus[focus.index(b"def active(") :]
            assert from_git == source
            source = from_git
    ns: Doc = {"__package__": "harness_core.coordination", "__name__": "baseline"}
    exec(compile(source, "view-c985cc8.txt", "exec"), ns)
    ns["focus"] = SimpleNamespace(active=ns["active"])
    return cast(type[View], ns["View"])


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


def capture(v: View, last: str) -> Doc:
    def read(operation: Callable[[], Any]) -> Any:
        try:
            return operation()
        except HarnessError as exc:
            return exc.code

    return {
        "all": read(lambda: v.board(complete=True)),
        "active": read(lambda: v.board(complete=True, active=True)),
        "page": read(lambda: v.board(after=3, limit=1)),
        "first": read(lambda: v.one("n1")),
        "last": read(lambda: v.one(last)),
        "selected": read(lambda: v.selected(["n1", "n2", last])),
        "topic": read(lambda: updates.topic(v, "input")),
        "write": read(lambda: v.authorize("free", v.one("free")["version"])),
        "stale": read(lambda: v.authorize("free", 1)),
    }


@pytest.mark.parametrize(
    ("shape", "size", "pins"),
    [
        ("star", 12, False),
        ("chain", 20, False),
        ("diamond", 4, False),
        ("fan-in", 64, False),
        ("chain", 110, True),
    ],
)
def test_full_view_matches_git_reader(
    tmp_path: Path, original: type[View], shape: str, size: int, pins: bool
) -> None:
    store, revoke = graph(tmp_path, size, shape, pins=pins)
    free = engine.execute(
        store,
        LEAD,
        dict(
            op="work",
            id="free",
            generation=1,
            owner=OWNER,
            reviewer=REVIEWER,
            objective="read",
            done_when="checked",
            request="free",
        ),
    )
    engine.refresh(store, OWNER, "free")
    engine.execute(
        store,
        OWNER,
        dict(
            op="apply",
            id="free",
            generation=1,
            version=free["version"],
            request="apply",
            note="checked",
        ),
    )

    def compare() -> None:
        with store.open() as db:
            for actor, operator in (
                (LEAD, False),
                (OWNER, False),
                (REVIEWER, False),
                (OTHER, False),
                (OUTSIDER, False),
                (OUTSIDER, True),
            ):
                expected = capture(
                    original(store, db, actor, operator=operator), f"n{size}"
                )
                actual = capture(View(store, db, actor, operator=operator), f"n{size}")
                assert actual == expected
                if actor == OUTSIDER and not operator:
                    assert actual["all"] == "team_not_assigned"
                    continue
                if actor == OWNER:
                    assert actual["write"]["status"] == "working"
                    assert actual["first"] == "team_not_assigned"
                if actor == REVIEWER:
                    assert "private result" not in json.dumps(actual)
                if actor == LEAD:
                    # Positive control for the comparator, including a nested field.
                    actual["all"]["tasks"][0]["version"] += 1
                    with pytest.raises(AssertionError):
                        assert actual == expected

    compare()
    if pins:
        revoke()
        compare()
        with store.open() as db:
            assert View(store, db, OWNER).one(f"n{size}")["stale_evidence"]
    engine.execute(
        store,
        LEAD,
        dict(
            op="topic",
            id="input",
            generation=1,
            version=2,
            note="amended",
            source="next",
            request="edit",
        ),
    )
    with store.open(write=True) as db:
        db.execute("UPDATE tasks SET hold='pending' WHERE id='n2'")
        db.execute("UPDATE tasks SET cancelled=1 WHERE id='n3'")
        db.execute(
            "UPDATE proofs SET reviewed=NULL,verdict=NULL,judge=NULL WHERE task='n2'"
        )
        db.execute("INSERT INTO retired VALUES(?,1)", (OTHER,))
    compare()


def test_late_submission_and_review_advance_only_consumers(
    tmp_path: Path, original: type[View]
) -> None:
    store, _ = graph(tmp_path, 4, "diamond")
    with store.open(write=True) as db:
        old = original(store, db, LEAD)
        current = View(store, db, LEAD)
        db.execute(
            """INSERT INTO events VALUES(19,1,?,1,'submit','n2','again','d','{}'),
                                          (20,1,?,1,'review','n2','pass','d','{}')""",
            (OWNER, REVIEWER),
        )
        db.execute("UPDATE project SET updated=20")
        db.execute("""UPDATE proofs SET submitted=19,reviewed=NULL,verdict=NULL,
                   judge=NULL WHERE task='n2'""")
        assert current.rows(all_tasks=True) == old.rows(all_tasks=True)
        assert current.one("n4")["waiting"] == ["n2"]
        assert current.one("n4")["version"] == 19
        db.execute(
            "UPDATE proofs SET reviewed=20,verdict='pass',judge=? WHERE task='n2'",
            (REVIEWER,),
        )
        # A writer can read again on the same connection and View.
        rows = current.rows(all_tasks=True)
        assert rows == old.rows(all_tasks=True)
        assert [r["version"] for r in rows] == [3, 7, 11, 20]
        assert rows[-1]["waiting"] == []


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
