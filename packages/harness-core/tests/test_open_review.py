"""Review regressions for shared and legacy task readers."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from harness_core import handoff, locks, radar, tasks
from harness_core.coordination import board, delivery, engine, updates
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


@pytest.mark.parametrize("old_path", ["src", "src/app.py"], ids=["parent", "same"])
def test_reopened_claim_waits_for_its_owner(
    tmp_path: Path,
    old_path: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import json

    from harness_cli import team

    p = Project(tmp_path)
    topic = p.send("topic", "shape", version=0, source="record", note="first")
    p.work("finished", needs=["shape"], claims=["path:" + old_path])
    p.verify("finished")
    # A later writer can hold a narrower claim. An exact historic key
    # exercises the recheck inside the auto-claim writer transaction.
    p.work("live", owner=NEXT, claims=["path:src/app.py"] if old_path == "src" else [])
    p.apply("live", NEXT)
    with p.store.open() as db:
        instance = db.execute("SELECT instance FROM project").fetchone()[0]

    def conflict() -> str | None:
        return team_gate.conflict_check(
            p.store, NEXT, ["src/app.py"], instance=instance
        )

    assert conflict() is None
    version = p.send(
        "topic", "shape", version=topic["version"], source="record", note="second"
    )["version"]
    assert p.task("finished")["status"] == "refresh"
    assert conflict() is None
    engine.refresh(p.store, JUDGE, "finished")
    assert conflict() is None
    engine.refresh(p.store, AUTHOR, "finished")
    message = conflict()
    assert message and "finished" in message and "harness team correct" in message
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("T3CODE_THREAD_ID", "alpha")
    args = ["finished", "--generation", "1", "--version", str(version)]
    workspace = ["--workspace", str(p.root)]
    assert team.run([*workspace, "release", *args]) == 3
    error = json.loads(capsys.readouterr().err)
    assert error["code"] == "team_incomplete" and "--claims" in error["hint"]
    assert (
        team.run(
            [*workspace, "correct", *args, "--reason", "Move ownership", "--claims"]
        )
        == 0
    )
    assert not p.task("finished")["claims"] and conflict() is None


def test_reopen_delivers_to_each_role_once(tmp_path: Path) -> None:
    p = reopened(tmp_path)
    head = p.board()["position"]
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


def test_older_relay_miss_stays_visible_to_recipient_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = reopened(tmp_path)
    head = p.board()["position"]
    with p.store.open(write=True) as db:
        db.execute("UPDATE relay SET cursor=?", (head,))
        db.execute("UPDATE sessions SET hinted=? WHERE actor=?", (head - 1, AUTHOR))
        instance = db.execute("SELECT instance FROM project").fetchone()[0]
        assert updates.prepare_outbox(View(p.store, db, LEAD), 50) == head
        assert not db.execute("SELECT 1 FROM outbox").fetchone()
    monkeypatch.setenv("T3CODE_THREAD_ID", "beta")
    policy: Doc = dict(
        roots=[str(p.root)], mode="notify", context="signals", instance=instance
    )
    event: Doc = dict(hook_event_name="UserPromptSubmit", cwd=str(p.root))
    notice = team_gate.handle(p.store, event, policy, "claude", "UserPromptSubmit")
    assert "input_changed on base" in str(notice)
    assert updates.inbox_page(p.store, AUTHOR)["events"]


@pytest.mark.parametrize("lose_role", [False, True])
def test_delta_uses_current_assignment_after_inspection(
    tmp_path: Path, lose_role: bool
) -> None:
    p = reopened(tmp_path)
    p.work("other")
    updates.inbox_page(p.store, JUDGE, consume=True)
    updates.inbox_page(p.store, NEXT, consume=True)
    sent: list[str] = []

    def change(body: Doc) -> Doc:
        if body["inspect"]:
            if lose_role:
                p.send("assign", "base", version=p.task("base")["version"], owner=NEXT)
            else:
                p.send("label", member=JUDGE, label="Reviewer")
            return dict(verified=True, status="running")
        sent.append(body["text"])
        return dict(delivery="steered", runId="run", messageId="message")

    delivery.relay(p.store, LEAD, transport=single_receiver(change))
    assert len(sent) == 1
    assert "work on other" in sent[0]
    assert ("input_changed on base" in sent[0]) is not lose_role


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
