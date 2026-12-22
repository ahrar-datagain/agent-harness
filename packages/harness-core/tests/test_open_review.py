"""Review regressions for shared and legacy task readers."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from harness_core import handoff, locks, radar, tasks
from harness_core.coordination import board, delivery, focus, updates
from harness_core.coordination.store import Doc
from harness_core.coordination.view import GraphError, View
from harness_guardd import team_gate

from .test_coordination import (
    AUTHOR,
    JUDGE,
    LEAD,
    NEXT,
    OWNER,
    Project,
    single_receiver,
)


def test_team_budget_keeps_other_warnings_and_ready_work(tmp_path: Path) -> None:
    p = Project(tmp_path)
    cfg, root = p.store.config, p.root
    p.work("large")
    with p.store.open(write=True) as db:
        db.execute("UPDATE project SET name=?", ("x" * 5000,))
    with tasks.open_db(cfg, root, write=True) as db:
        db.execute(
            "INSERT INTO tasks(id,title,created_at,updated_at) VALUES('next','read',1,1)"
        )
    one = radar.Actor("peer-one", "codex", True)
    two = radar.Actor("peer-two", "codex", True)
    radar.claim_paths(cfg, root, one, ["same.py"])
    radar.claim_paths(cfg, root, two, ["same.py"])
    locks.acquire_lock(cfg, root, one, "integration")
    radar.configure(cfg, root, session_step_budget=2000)
    text, data = radar.build_brief(
        cfg, root, advisory=True, quiet_if_clean=True, shm_root=root
    )
    assert "File collision" in text and "Active locks" in text and "integration" in text
    assert "peer-one" in text and "peer-two" in text and "Active peer threads" in text
    assert (
        "Team board: open count not computed" in text
        and "harness radar config --session-step-budget" in text
    )
    assert "1 ready" in text and data["team"] is None and not data.get("team_error")
    assert radar.snapshot(cfg, root)["team"]["open_tasks"] == 1


@pytest.mark.parametrize("version", [3, 9])
def test_unreadable_team_layout_never_reports_a_count(
    tmp_path: Path, version: int
) -> None:
    p = Project(tmp_path)
    p.work("one")
    with closing(sqlite3.connect(p.store.file)) as db:
        db.execute(f"PRAGMA user_version={version}")
    for auto in (False, True):
        text, data = radar.build_brief(
            p.store.config, p.root, advisory=auto, quiet_if_clean=True, shm_root=p.root
        )
        assert data["team"] is None and data["team_error"] == "open_count_unavailable"
        assert "Team board open count unavailable." in text and "1 open" not in text


@pytest.mark.parametrize("status", ["blocked", "future", "in_progress"])
def test_open_legacy_is_shared_by_list_handoff_and_brief(
    tmp_path: Path, status: str
) -> None:
    p = Project(tmp_path)
    cfg, root = p.store.config, p.root
    with tasks.open_db(cfg, root, write=True) as db:
        db.execute(
            """INSERT INTO tasks(id,title,status,created_at,updated_at) VALUES
        ('only','First',?,1,1),('past','Past','done',2,2)""",
            (status,),
        )
    assert [t["id"] for t in tasks.list_tasks(cfg, root)] == ["only"]
    state = handoff.collect_state(cfg, root, radar.current_actor(), full=False)
    assert [t["id"] for t in state["tasks"]] == ["task:only"]
    for auto in (False, True):
        text, data = radar.build_brief(cfg, root, advisory=auto, shm_root=root)
        assert data["tasks"]["open"] == 1 and "1 open, 0 ready" in text


def test_missing_event_is_not_a_silently_truncated_board(tmp_path: Path) -> None:
    p = Project(tmp_path)
    p.work("lost")
    with closing(sqlite3.connect(p.store.file)) as db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("DELETE FROM events WHERE target='lost'")
        db.commit()
    with pytest.raises(GraphError) as wide:
        p.board(active=True)
    assert wide.value.task_ids == ["lost"]
    with pytest.raises(GraphError) as narrow:
        p.board(AUTHOR, active=True)
    assert narrow.value.task_ids == []


def reopened(tmp_path: Path) -> Project:
    p = Project(tmp_path)
    p.send("settings", who=OWNER, position=1, delivery=True)
    p.send("topic", "shape", version=0, source="record", note="first")
    p.work("base", needs=["shape"], claims=["path:src/app.py"])
    p.work("consumer", owner=NEXT, after=["base"])
    p.work("elsewhere")
    p.verify("base")
    p.verify("consumer", NEXT)
    p.verify("elsewhere")
    updates.connect(p.store, AUTHOR, "beta")
    updates.connect(p.store, JUDGE, "gamma")
    updates.connect(p.store, NEXT, "delta")
    updates.inbox_page(p.store, AUTHOR, consume=True)
    updates.inbox_page(p.store, JUDGE, consume=True)
    updates.inbox_page(p.store, NEXT, consume=True)
    with p.store.open(write=True) as db:
        updates.prepare_outbox(View(p.store, db, LEAD), 50)
    p.send("topic", "shape", version=3, source="record", note="second")
    return p


def test_reopened_claim_survives_verification(tmp_path: Path) -> None:
    p = reopened(tmp_path)
    message = team_gate.conflict_check(p.store, LEAD, ["src/app.py"], child="reader")
    assert message and "base" in message
    p.verify("base")
    assert not team_gate.conflict_check(p.store, LEAD, ["src/app.py"], child="reader")


@pytest.mark.parametrize("past", [False, True])
def test_reopen_delivers_to_each_role_once_even_at_head(
    tmp_path: Path, past: bool
) -> None:
    p = reopened(tmp_path)
    head = p.board()["position"]
    if past:
        with p.store.open(write=True) as db:
            db.execute("UPDATE relay SET cursor=?", (head,))
    with p.store.open(write=True) as db:
        v = View(p.store, db, LEAD)
        assert updates.prepare_outbox(v, 50) == head
        assert updates.prepare_outbox(v, 50) == head
        rows = [
            tuple(r) for r in db.execute("SELECT actor,upto FROM outbox ORDER BY actor")
        ]
        assert rows == sorted((actor, head) for actor in (AUTHOR, JUDGE, NEXT))
        assert {r["actor"] for r in updates.status(v)["recipients"]} == {
            AUTHOR,
            JUDGE,
            NEXT,
        }
    assert [x["subject"] for x in updates.inbox_page(p.store, NEXT)["events"]] == [
        "consumer"
    ]


def test_deleted_attempt_is_repaired_with_same_identity(tmp_path: Path) -> None:
    p = reopened(tmp_path)
    head = p.board()["position"]
    updates.inbox_page(p.store, NEXT, consume=True)
    updates.inbox_page(p.store, JUDGE, consume=True)
    sent: list[tuple[str, str]] = []

    def old_overlap(body: Doc) -> Doc:
        if body["inspect"]:
            return dict(verified=True, status="running")
        sent.append((body["batch"], body["text"]))
        if len(sent) == 1:
            with p.store.open(write=True) as db:
                assert (
                    db.execute(
                        "DELETE FROM outbox WHERE actor=? AND status='uncertain'",
                        (AUTHOR,),
                    ).rowcount
                    == 1
                )
        return dict(delivery="steered", runId="run", messageId="message")

    transport = single_receiver(old_overlap)
    delivery.relay(p.store, LEAD, transport=transport)
    delivery.relay(p.store, LEAD, transport=transport)
    delivery.relay(p.store, LEAD, transport=transport)
    assert len(sent) == 2 and sent[0] == sent[1]
    assert f"base v{head}" in sent[0][1]
    updates.inbox_page(p.store, AUTHOR, consume=True)
    assert delivery.relay(p.store, LEAD, transport=transport)["steered"] == 0


def test_recovery_tracks_second_version_without_replaying_deferred_or_uncertain(
    tmp_path: Path,
) -> None:
    p = reopened(tmp_path)
    first = p.board()["position"]
    body: Doc = dict(version=first, source="record", note="third", request="repeat")
    latest = p.send("topic", "shape", **body)["version"]
    assert p.send("topic", "shape", **body)["replayed"]
    with p.store.open(write=True) as db:
        db.execute("UPDATE relay SET cursor=?", (latest,))
        focus.reconcile(db)
        assert not db.execute("SELECT 1 FROM invalidated").fetchone()
        v = View(p.store, db, LEAD)
        updates.prepare_outbox(v, 50)
        assert sorted(
            tuple(r) for r in db.execute("SELECT actor,upto FROM outbox")
        ) == sorted((actor, latest) for actor in [AUTHOR, NEXT, JUDGE])
        db.execute("UPDATE outbox SET status='deferred',retry=3,next_retry_at=42")
        db.execute(
            "UPDATE outbox SET status='uncertain',through=upto,batch='original' WHERE actor=?",
            (NEXT,),
        )
        before = list(db.execute("SELECT * FROM outbox ORDER BY actor"))
        updates.prepare_outbox(v, 50)
        assert before == list(db.execute("SELECT * FROM outbox ORDER BY actor"))
        db.execute("DELETE FROM outbox")
    p.verify("base")
    p.verify("consumer", NEXT)
    with p.store.open(write=True) as db:
        db.execute("UPDATE relay SET cursor=(SELECT updated FROM project)")
        updates.prepare_outbox(View(p.store, db, LEAD), 50)
        assert not db.execute("SELECT 1 FROM outbox").fetchone()


def test_recovery_does_not_expose_a_lost_assignment_during_inspection(
    tmp_path: Path,
) -> None:
    p = reopened(tmp_path)
    p.work("other")
    updates.inbox_page(p.store, JUDGE, consume=True)
    updates.inbox_page(p.store, NEXT, consume=True)
    sent: list[str] = []

    def revoke(body: Doc) -> Doc:
        if body["inspect"]:
            p.send("assign", "base", version=p.task("base")["version"], owner=NEXT)
            return dict(verified=True, status="running")
        sent.append(body["text"])
        return dict(delivery="steered", runId="run", messageId="message")

    delivery.relay(p.store, LEAD, transport=single_receiver(revoke))
    assert sent == [delivery.NOTICE]


def test_offline_owner_count_includes_scheduled_review(tmp_path: Path) -> None:
    import json

    p = Project(tmp_path)
    p.work("live")
    p.work("duty")
    state = p.board()
    state["tasks"][1]["status"] = "scheduled"
    page = board.html(state)
    data = json.loads(page.split('id="payload">')[1].split("</script>")[0])
    assert not set(data["closed"]).intersection({"scheduled", "reported", "paused"})
    assert {
        t["id"] for t in data["state"]["tasks"] if t["status"] not in data["closed"]
    } == {"live", "duty"}
    assert "t.owner && !closed.includes(t.status)" in page


def test_recovery_statement_count_is_independent_of_fanout(tmp_path: Path) -> None:
    from harness_core.coordination.store import actor_for_thread, canonical

    from .test_coordination_cost import seed

    def observe(size: int) -> tuple[int, int]:
        base = tmp_path / str(size)
        base.mkdir()
        p = Project(base)
        p.send("topic", "shared", source="record", note="first", version=0)
        seed(p.store, size, AUTHOR)
        recipients = [(actor_for_thread(str(i)), str(i)) for i in range(size)]
        with p.store.open(write=True) as db:
            db.execute(
                "INSERT INTO routes SELECT value->>0,value->>1 FROM json_each(?)",
                (canonical(recipients),),
            )
            db.execute(
                "UPDATE tasks SET owner=j.value->>0 FROM json_each(?) j WHERE tasks.id='n'||(j.key+3)",
                (canonical(recipients),),
            )
            db.execute(
                """INSERT INTO proofs(task,version,submitted,author,evidence,result,verdict,judge,reviewed)
                SELECT id,seq,seq,owner,'record','passed','pass',?,seq FROM tasks""",
                (JUDGE,),
            )
            focus.reconcile(db)
        changed = p.send("topic", "shared", source="record", note="second", version=2)[
            "position"
        ]
        with p.store.open(write=True) as db:
            db.execute("UPDATE relay SET cursor=?", (changed,))
            v = View(p.store, db, LEAD)
            sql: list[str] = []
            db.set_trace_callback(sql.append)
            try:
                assert updates.prepare_outbox(v, 50) == changed
                first = len(sql)
                sql.clear()
                assert updates.prepare_outbox(v, 50) == changed
                second = len(sql)
            finally:
                db.set_trace_callback(None)
            assert (
                db.execute(
                    "SELECT COUNT(*) FROM outbox WHERE upto=?", (changed,)
                ).fetchone()[0]
                == size
            )
            return first, second

    assert observe(1) == observe(1000)
