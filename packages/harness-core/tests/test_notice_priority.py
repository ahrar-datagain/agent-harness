"""An old completed subscription must not monopolize delivery to working actors."""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest

from harness_core.coordination import delivery, focus, updates
from harness_core.coordination.store import Doc, actor_for_thread, canonical
from harness_core.coordination.view import View

from .test_coordination import AUTHOR, JUDGE, LEAD, OWNER, Project, single_receiver
from .test_coordination_cost import seed


def populated(tmp_path: Path, size: int) -> Project:
    p = Project(tmp_path)
    p.send("topic", "shared", source="record", note="first", version=0)
    if size:
        seed(p.store, size, AUTHOR)
        recipients = canonical(
            [(actor_for_thread(str(i)), str(i)) for i in range(size)]
        )
        with p.store.open(write=True) as db:
            db.execute(
                "INSERT INTO routes SELECT value->>0,value->>1 FROM json_each(?)",
                (recipients,),
            )
            db.execute(
                "UPDATE tasks SET owner=j.value->>0 FROM json_each(?) j WHERE tasks.id='n'||(j.key+3)",
                (recipients,),
            )
            db.execute(
                """INSERT INTO proofs(task,version,submitted,author,evidence,result,verdict,judge,reviewed)
                SELECT id,seq,seq,owner,'record','passed','pass',?,seq FROM tasks""",
                (JUDGE,),
            )
            focus.reconcile(db)
            assert db.execute("SELECT sum(settled) FROM tasks").fetchone()[0] == size
    live = p.work("live")
    p.send("settings", who=OWNER, position=live, delivery=True)
    updates.connect(p.store, AUTHOR, "beta")
    with p.store.open(write=True) as db:
        db.execute("UPDATE relay SET cursor=(SELECT updated FROM project)")
        db.execute("""INSERT INTO sessions(actor,announced,hinted)
                       SELECT actor,cursor,cursor FROM routes CROSS JOIN relay""")
    p.send("topic", "shared", source="record", note="second", version=2)
    p.send(
        "correct",
        "live",
        version=live,
        objective="Inspect the new scope",
        reason="Updated",
    )
    return p


@pytest.mark.parametrize("size", [0, 1, 300, 1000])
def test_one_hour_after_topic_edit(tmp_path: Path, size: int) -> None:
    p = populated(tmp_path, size)
    asked: Counter[str] = Counter()
    sent: list[str] = []

    def transport(body: Doc) -> Doc:
        names = [i["threadId"] for i in body["notices"]]
        if body["inspect"]:
            asked.update(names)
            return {
                "items": [
                    dict(threadId=n, verified=True, status="running")
                    if n == "beta"
                    else dict(threadId=n, delivery="deferred")
                    for n in names
                ]
            }
        sent.extend(names)
        return {
            "items": [
                dict(threadId=n, delivery="steered", runId="run", messageId="message")
                for n in names
            ]
        }

    with p.store.open(write=True) as db:
        v = View(p.store, db, LEAD)
        sql: list[str] = []
        db.set_trace_callback(sql.append)
        try:
            updates.prepare_outbox(v, 50)
        finally:
            db.set_trace_callback(None)
        waiting = [
            tuple(r)
            for r in db.execute(
                "SELECT retry,count(*) FROM outbox GROUP BY retry ORDER BY retry"
            )
        ]
    for minute in range(60):
        stats = delivery.relay(p.store, LEAD, transport=transport, respect_backoff=True)
        if minute == 0:
            assert sent == ["beta"]
        assert not stats["pending"]
        p.timer.advance(60)
    print(
        f"finished={size} prepare={len(sql)} inspections={asked.total()} sends={len(sent)}"
    )
    assert len(sql) == 5
    assert waiting == ([(0, 1), (1, size)] if size else [(0, 1)])
    assert asked == Counter(["beta", *(str(i) for i in range(size))])
    assert sent == ["beta"]
    with p.store.open() as db:
        assert [tuple(r) for r in db.execute("SELECT actor,status FROM outbox")] == [
            (AUTHOR, "steered")
        ]


@pytest.mark.parametrize("outcome", ["steered", "deferred", "uncertain"])
def test_running_reopened_owner_receives_the_delta(
    tmp_path: Path, outcome: str
) -> None:
    p = populated(tmp_path, 1)
    updates.inbox_page(p.store, AUTHOR, consume=True)
    sent: list[str] = []

    def running(body: Doc) -> Doc:
        if body["inspect"]:
            return dict(verified=True, status="running")
        sent.append(body["text"])
        return dict(delivery=outcome, runId="run", messageId="sent")

    result = delivery.relay(p.store, LEAD, transport=single_receiver(running))
    assert result["superseded" if outcome == "deferred" else outcome] == 1
    assert result["pending"] == (outcome == "uncertain")
    delivery.relay(p.store, LEAD, transport=single_receiver(running))
    assert len(sent) == 1
    assert "input_changed on n3" in sent[0]


def test_new_assignment_during_inspection_keeps_the_retry(tmp_path: Path) -> None:
    p = populated(tmp_path, 1)
    actor = actor_for_thread("0")
    updates.inbox_page(p.store, AUTHOR, consume=True)

    def became_active(body: Doc) -> Doc:
        assert body["inspect"]
        p.work("another", owner=actor)
        return dict(status="idle")

    assert (
        delivery.relay(p.store, LEAD, transport=single_receiver(became_active))[
            "deferred"
        ]
        == 1
    )
    with p.store.open(write=True) as db:
        assert (
            db.execute("SELECT status FROM outbox WHERE actor=?", (actor,)).fetchone()[
                0
            ]
            == "deferred"
        )
        updates.prepare_outbox(View(p.store, db, LEAD), 50)
        assert tuple(
            db.execute(
                "SELECT status,retry FROM outbox WHERE actor=?", (actor,)
            ).fetchone()
        ) == ("ready", 0)
