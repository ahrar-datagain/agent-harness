"""An old completed subscription must not monopolize delivery to working actors."""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest

from harness_core.coordination import delivery, engine, focus, updates
from harness_core.coordination.store import Doc, actor_for_thread, canonical
from harness_core.coordination.view import View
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


def test_lead_without_a_task_hears_a_submission_on_page_one(tmp_path: Path) -> None:
    p = populated(tmp_path, 300)
    updates.connect(p.store, LEAD, "alpha")
    with p.store.open(write=True) as db:
        lead = View(p.store, db, LEAD)
        updates.acknowledgements(lead, lead.meta["updated"])
    p.submit("live", p.apply("live"))
    sent: list[Doc] = []

    def transport(body: Doc) -> Doc:
        if body["inspect"]:
            return {
                "items": [
                    dict(
                        threadId=n["threadId"],
                        verified=True,
                        status="running" if n["threadId"] == "alpha" else "idle",
                    )
                    for n in body["notices"]
                ]
            }
        sent.extend(body["notices"])
        return {
            "items": [
                dict(
                    threadId="alpha",
                    delivery="steered",
                    runId="run",
                    messageId="message",
                )
            ]
        }

    delivery.relay(p.store, LEAD, transport=transport, respect_backoff=True)
    assert [n["threadId"] for n in sent] == ["alpha"]
    assert "submit on live" in sent[0]["text"]


def test_idle_standing_roles_keep_notices_only_while_current(tmp_path: Path) -> None:
    p = Project(tmp_path)
    p.send("settings", who=OWNER, position=1, delivery=True, successor=NEXT)
    version = p.send(
        "topic", "inputs", source="record", note="first", version=0, editor=JUDGE
    )["version"]
    updates.connect(p.store, LEAD, "alpha")
    updates.connect(p.store, NEXT, "delta")
    updates.connect(p.store, JUDGE, "gamma")
    with p.store.open(write=True) as db:
        updates.prepare_outbox(View(p.store, db, LEAD), 50)
        assert {tuple(row) for row in db.execute("SELECT actor,retry FROM outbox")} == {
            (LEAD, 0),
            (NEXT, 0),
            (JUDGE, 1),
        }

    def idle(body: Doc) -> Doc:
        assert body["inspect"]
        return {
            "items": [
                dict(threadId=n["threadId"], status="idle") for n in body["notices"]
            ]
        }

    result = delivery.relay(p.store, LEAD, transport=idle)
    assert result["pending"] and result["deferred"] == 2
    with p.store.open() as db:
        assert {row[0] for row in db.execute("SELECT actor FROM outbox")} == {
            LEAD,
            NEXT,
        }
        assert {
            r["actor"] for r in updates.status(View(p.store, db, LEAD))["recipients"]
        } == {LEAD, NEXT, JUDGE}
    change = p.send(
        "topic",
        "inputs",
        source="record",
        note="second",
        version=version,
        editor=AUTHOR,
    )
    p.send("handover", position=change["position"], successor=NEXT)
    p.send("accept", who=NEXT, position=engine.handover(p.store, NEXT)["position"])
    with p.store.open(write=True) as db:
        current = View(p.store, db, NEXT)
        updates.prepare_outbox(current, 50)
        assert {r["actor"] for r in updates.status(current)["recipients"]} == {NEXT}
        assert [row[0] for row in db.execute("SELECT actor FROM outbox")] == [NEXT]
        assert {
            tuple(row)
            for row in db.execute(
                f"SELECT r.actor,{updates.reminder_only('r.actor')} FROM routes r"
            )
        } == {(LEAD, 1), (JUDGE, 1), (NEXT, 0)}


@pytest.mark.parametrize("unrelated", [0, 8])
def test_dropped_editor_notice_survives_in_local_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unrelated: int
) -> None:
    p = Project(tmp_path)
    p.send("settings", who=OWNER, position=1, delivery=True)
    version = p.send(
        "topic", "assigned", version=0, source="record", note="first", editor=JUDGE
    )["version"]
    updates.connect(p.store, JUDGE, "gamma")
    with p.store.open(write=True) as db:
        instance = db.execute("SELECT instance FROM project").fetchone()[0]
        db.execute("UPDATE relay SET cursor=?", (version,))
        db.execute(
            "INSERT INTO sessions(actor,announced,hinted) VALUES(?,?,?)",
            (JUDGE, version, version),
        )
    for i in range(unrelated):
        p.send("topic", f"other{i}", version=0, source="record", note="unrelated")
    p.send("topic", "assigned", version=version, source="record", note="second")
    reply = delivery.relay(
        p.store, LEAD, transport=single_receiver(lambda _: dict(status="idle"))
    )
    assert reply["superseded"] == 1 and not reply["pending"]
    monkeypatch.setenv("T3CODE_THREAD_ID", "gamma")
    policy: Doc = dict(
        roots=[str(p.root)], mode="notify", context="signals", instance=instance
    )
    data: Doc = dict(hook_event_name="SessionStart", cwd=str(p.root))
    text = team_gate.handle(p.store, data, policy, "claude", "SessionStart")[
        "hookSpecificOutput"
    ]["additionalContext"]
    assert "other0" not in text
    if unrelated:
        assert "harness team inbox --ack" in text
    else:
        assert "input_changed on assigned" in text
    with p.store.open() as db:
        announced, hinted, head = db.execute(
            "SELECT announced,hinted,updated FROM sessions CROSS JOIN project WHERE actor=?",
            (JUDGE,),
        ).fetchone()
        assert announced == version and hinted == head
    page = updates.inbox_page(p.store, JUDGE)
    assert [(e["event"], e["subject"]) for e in page["events"]] == [
        ("input_changed", "assigned")
    ]


@pytest.mark.parametrize("size", [1, 300])
def test_idle_editors_two_hours(tmp_path: Path, size: int) -> None:
    p = Project(tmp_path)
    p.send("settings", who=OWNER, position=1, delivery=True)
    # All topics were already published. Each receives one edit before
    # the live submission. No further edits occur in either hour.
    people = canonical([(actor_for_thread(str(i)), str(i)) for i in range(size)])
    with p.store.open(write=True) as db:
        db.execute(
            "INSERT INTO routes SELECT value->>0,value->>1 FROM json_each(?)", (people,)
        )
        db.execute(
            """WITH revisions(rev) AS (VALUES(0),(1))
            INSERT INTO events SELECT 3+j.key+rev*:size,1800000000,:lead,1,
                'topic','subject'||j.key,'edit'||rev||'.'||j.key,'digest','{}'
            FROM json_each(:people) j CROSS JOIN revisions""",
            dict(size=size, lead=LEAD, people=people),
        )
        db.execute(
            """INSERT INTO topics SELECT 'subject'||key,3+key+?, 'observation',
            ?,value->>0,'changed','record' FROM json_each(?)""",
            (size, LEAD, people),
        )
        db.execute("UPDATE project SET updated=?", (2 + size * 2,))
        db.execute("UPDATE relay SET cursor=?", (2 + size,))
        db.execute(
            "INSERT INTO sessions(actor,announced,hinted) SELECT actor,cursor,cursor FROM routes CROSS JOIN relay"
        )
        # Queue the older events first so that the later hand-in competes
        # with all of these reminders for a single page of 50 recipients.
        updates.prepare_outbox(View(p.store, db, LEAD), size)
    live = p.work("live")
    updates.connect(p.store, JUDGE, "gamma")
    with p.store.open(write=True) as db:
        updates.acknowledgements(View(p.store, db, JUDGE), live)
    p.submit("live", p.apply("live"))
    asked: Counter[str] = Counter()
    sent: list[str] = []

    def transport(body: Doc) -> Doc:
        names = [n["threadId"] for n in body["notices"]]
        if body["inspect"]:
            asked.update(n for n in names if n != "gamma")
            return {
                "items": [
                    dict(
                        threadId=n,
                        verified=True,
                        status="running" if n == "gamma" else "idle",
                    )
                    for n in names
                ]
            }
        assert names == ["gamma"]
        sent.append(body["notices"][0]["text"])
        return {
            "items": [
                dict(
                    threadId="gamma",
                    delivery="steered",
                    runId="run",
                    messageId="message",
                )
            ]
        }

    hourly: list[int] = []
    for hour in range(2):
        before = asked.total()
        for minute in range(60):
            delivery.relay(p.store, LEAD, transport=transport, respect_backoff=True)
            if hour == minute == 0:
                assert sent and "submit on live" in sent[0]
            p.timer.advance(60)
        hourly.append(asked.total() - before)
    print(f"editors={size} hours={hourly} sends={len(sent)}")
    assert hourly == [size, 0] and len(asked) == size and len(sent) == 1
    with p.store.open() as db:
        assert [
            tuple(row) for row in db.execute("SELECT actor,status FROM outbox")
        ] == [(JUDGE, "steered")]
