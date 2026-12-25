"""Acceptance checks use private workspace state, synthetic actors and a deterministic clock."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from itertools import count
from pathlib import Path
from typing import Any

import pytest

from harness_core import clock, paths
from harness_core.coordination import commands, delivery, engine, updates
from harness_core.coordination.store import (
    Doc,
    Store,
    actor_for_thread,
    session,
)
from harness_core.coordination.view import View
from harness_core.errors import HarnessError

LEAD = actor_for_thread("alpha")
AUTHOR = actor_for_thread("beta")
JUDGE = actor_for_thread("gamma")
NEXT = actor_for_thread("delta")
OWNER = actor_for_thread("operator")
START = 1_800_000_000_000_000_000


class Project:
    def __init__(
        self, home: Path, *, tenant: str | None = None, project_key: str | None = None
    ):
        self.home = home
        self.root = home / "scope"
        self.root.mkdir()
        self.timer = clock.ManualClock(START)
        self.store = Store(
            paths.resolve({"HOME": str(home)}), self.root, timer=self.timer
        )
        commands.initialize(
            self.store,
            LEAD,
            name="example",
            host_project="project",
            tenant=tenant,
            project_key=project_key,
        )
        self.ids = count()

    def send(
        self, op: str, name: str | None = None, who: str = LEAD, **fields: Any
    ) -> Doc:
        d: Doc = {
            "op": op,
            "generation": 1,
            "request": f"op-{next(self.ids)}",
            **fields,
        }
        if name is not None:
            d["id"] = name
        return engine.execute(self.store, who, d, operator=who == OWNER)

    def task(self, name: str, who: str = LEAD) -> Doc:
        with self.store.open() as db:
            return View(self.store, db, who).one(name)

    def board(self, who: str = LEAD, **kw: Any) -> Doc:
        with self.store.open() as db:
            return View(self.store, db, who).board(**kw)

    def work(self, name: str, **fields: Any) -> int:
        opts = {
            "objective": "Check the release",
            "done_when": "The real outcome matches",
            "owner": AUTHOR,
            "reviewer": JUDGE,
        }
        return self.send("work", name, **{**opts, **fields})["version"]

    def apply(self, name: str, writer: str = AUTHOR) -> int:
        version = engine.refresh(self.store, writer, name)["task"]["version"]
        self.send(
            "apply", name, writer, note="Checked the actual scope", version=version
        )
        return version

    def submit(self, name: str, version: int, writer: str = AUTHOR) -> int:
        return self.send(
            "submit",
            name,
            writer,
            version=version,
            result="Author conclusion",
            evidence="run-19",
            counts={"total": 8, "passed": 8, "failed": 0, "errors": 0, "skipped": 0},
        )["position"]

    def verify(self, name: str, writer: str = AUTHOR) -> None:
        v = self.apply(name, writer)
        oid = self.submit(name, v, writer)
        self.send(
            "assess",
            name,
            JUDGE,
            version=v,
            submission=oid,
            note="Reproduced",
            counterexample="A delayed update",
            reconsider="Wrong revision",
        )
        self.send(
            "review",
            name,
            JUDGE,
            version=v,
            submission=oid,
            reason="Verified",
            verdict="pass",
        )

    def denied(
        self,
        expected: str,
        op: str,
        name: str | None = None,
        who: str = LEAD,
        **kw: Any,
    ) -> None:
        with pytest.raises(HarnessError) as err:
            self.send(op, name, who, **kw)
        assert err.value.code == "team_" + expected


@pytest.fixture
def project(tmp_path: Path) -> Project:
    return Project(tmp_path)


def test_scope_and_claim_ids(project: Project) -> None:
    p = project
    p.work("cap", claims=["api.records"])
    p.denied(
        "claim_conflict",
        "work",
        "collision",
        objective="Read",
        done_when="Done",
        claims=["api.records"],
    )
    p.work("unrelated", parent="cap", claims=["api.deadlines"], owner=NEXT)
    p.work("downstream", after=["cap"])
    p.denied(
        "cycle", "correct", "cap", version=2, reason="Reverse", after=["downstream"]
    )
    assert p.task("cap")["after"] == []
    with pytest.raises(HarnessError):
        p.task("unrelated", AUTHOR)
    assert [i["id"] for i in p.board(NEXT)["tasks"]] == ["unrelated"]
    p.denied("self_review", "assign", "cap", version=2, owner=NEXT, reviewer=AUTHOR)
    p.denied("self_review", "assign", "cap", version=2, owner=NEXT, reviewer=NEXT)
    p.send("cancel", "cap", version=2, reason="Retired")
    p.work("replacement", claims=["api.records"])
    assert p.task("unrelated")["status"] == "refresh"
    assert p.task("downstream")["status"] == "waiting"


def test_invalidates_only_consumers_with_direct_and_transitive_edges(
    project: Project,
) -> None:
    p = project
    s = p.send(
        "topic",
        "map",
        note="One group",
        source="record-1",
        version=0,
        origin="interface",
        editor=AUTHOR,
    )["version"]
    p.work("schedule", needs=["map"])
    p.work("recover", needs=["map"])
    p.work("joint", after=["schedule", "recover"])
    p.work("deploy", after=["joint"])
    p.work("elsewhere", parent="schedule")
    for item in ("schedule", "recover", "joint", "deploy", "elsewhere"):
        p.verify(item)
    assert all(t["status"] == "verified" for t in p.board()["tasks"])
    old = p.task("schedule")["version"]
    before = p.task("elsewhere")
    latest = p.send(
        "topic",
        "map",
        AUTHOR,
        note="Three groups",
        source="record-2",
        version=s,
        origin="interface",
    )["version"]
    assert p.task("elsewhere") == before
    assert [
        p.task(x)["status"] for x in ("schedule", "recover", "joint", "deploy")
    ] == ["refresh", "refresh", "waiting", "waiting"]
    assert p.task("deploy")["version"] == latest
    p.denied(
        "stale",
        "submit",
        "schedule",
        AUTHOR,
        evidence="run-19",
        result="ok",
        version=old,
    )
    assert p.task("schedule")["current_proof"] is False
    assert engine.refresh(p.store, AUTHOR, "schedule")["task"]["status"] == "read"
    p.denied("read", "progress", "schedule", AUTHOR, version=latest, note="ignored")
    p.send("dispute", "schedule", AUTHOR, version=latest, note="Unresolved")
    assert p.task("schedule")["status"] == "disputed"
    p.verify("schedule")
    assert p.task("joint")["waiting"] == ["recover"]
    p.verify("recover")
    assert p.task("joint")["status"] == "refresh"
    p.verify("joint")
    assert p.task("deploy")["status"] == "refresh"


def test_exactly_one_reservation_and_handoff_winner(project: Project) -> None:
    p = project
    v = p.work("api", owner=None)
    p.denied("manual", "dispatch", "api", version=v)
    p.send(
        "settings",
        who=OWNER,
        position=2,
        routing="linked",
        budget=1,
        model="example",
        provider="provider-id",
        model_options={"thought_level": "high"},
        successor=NEXT,
    )

    def launch(n: int) -> Doc:
        try:
            return p.send("dispatch", "api", request=f"launch-{n}", version=v)
        except HarnessError as err:
            return {"code": err.code}

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.map(launch, [1, 2])
    success = [r for r in (a, b) if "effect" in r]
    assert len(success) == 1
    win = success[0]
    assert "delegate_task" not in p.send(
        "dispatch", "api", request=win["request"], version=v
    )
    assert win["delegate_task"]["clientRequestId"] == win["effect"]
    assert win["delegate_task"]["target"] == {
        "model": "example",
        "providerInstanceId": "provider-id",
        "options": {"thought_level": "high"},
    }
    p.send(
        "bind",
        "api",
        version=v,
        owner=AUTHOR,
        effect=win["effect"],
        receipt="confirmed-worker",
    )
    assert p.task("api", AUTHOR)["owner"] == AUTHOR
    p.send("handover", position=p.board()["position"], successor=NEXT)
    hand = engine.handover(p.store, NEXT)

    def accept(n: int) -> bool:
        try:
            return bool(
                p.send(
                    "accept", who=NEXT, position=hand["position"], request=f"take-{n}"
                )
            )
        except HarnessError:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(accept, [1, 2])) == 1
    assert p.board(NEXT)["generation"] == 2


def test_empty_event_pages_and_no_cross_project_or_revoked_reads(
    project: Project, tmp_path: Path
) -> None:
    p = project
    p.work("hidden", owner=NEXT, objective="Unrelated approval")
    p.work("active")
    page = updates.inbox_page(p.store, AUTHOR, limit=2, consume=True)
    assert page["events"] == [] and page["more"] and page["position"] == 2
    assert (
        updates.inbox_page(p.store, AUTHOR, consume=True)["events"][0]["subject"]
        == "active"
    )
    assert not updates.inbox_page(p.store, AUTHOR)["events"]
    with p.store.open() as db:
        with pytest.raises(HarnessError):
            updates.changes(View(p.store, db, AUTHOR), 0, 100, 99999)
    p.send("assign", "active", owner=NEXT, version=3)
    with pytest.raises(HarnessError):
        updates.inbox_page(p.store, AUTHOR)
    assert "Unrelated approval" not in json.dumps(p.task("active", NEXT))
    other = tmp_path / "neighbor"
    other.mkdir()
    second = Store(p.store.config, other, timer=p.timer)
    commands.initialize(second, LEAD, name="other")
    with second.open() as db:
        assert not View(second, db, LEAD).board()["tasks"]


def single_receiver(fn: delivery.Transport) -> delivery.Transport:
    def process(packet: Doc) -> Doc:
        assert len(packet["notices"]) == 1
        data = {**packet, **packet["notices"][0]}
        return {"items": [{"threadId": data["threadId"], **fn(data)}]}

    return process


def test_delivery_lost_reply_is_not_sent_twice(project: Project) -> None:
    p = project
    p.work("one")
    p.send("settings", who=OWNER, position=p.board()["position"], delivery=True)
    updates.connect(p.store, AUTHOR, "beta")
    with pytest.raises(HarnessError):
        updates.connect(p.store, AUTHOR, "alpha")
    attempts: list[Doc] = []

    def transport(body: Doc) -> Doc:
        if body.get("inspect"):
            return {"verified": True, "status": "running"}
        attempts.append(body)
        if len(attempts) == 1:
            raise TimeoutError
        return {
            "threadId": "beta",
            "delivery": "steered",
            "runId": "live",
            "messageId": "m1",
        }

    first = delivery.relay(p.store, LEAD, transport=single_receiver(transport))
    assert first["uncertain"] == 1
    assert (
        delivery.relay(p.store, LEAD, transport=single_receiver(transport))["steered"]
        == 0
        and len(attempts) == 1
    )
    assert "Check the release" not in json.dumps(attempts[0])
    assert updates.inbox_page(p.store, AUTHOR, consume=True)["events"]
    p.send("correct", "one", version=2, reason="Change", objective="Amended")
    assert (
        delivery.relay(p.store, LEAD, transport=single_receiver(transport))["steered"]
        == 1
    )
    assert len(attempts) == 2 and attempts[0]["batch"] != attempts[1]["batch"]
    assert not delivery.relay(p.store, LEAD, transport=single_receiver(transport))[
        "steered"
    ]
    assert p.task("one")["status"] == "refresh"


def test_relay_coalesces_and_retains_disconnected_and_queued(project: Project) -> None:
    p = project
    p.send("topic", "limit", note="Original", source="experiment", version=0)
    p.work("one", needs=["limit"])
    p.work("two", needs=["limit"])
    p.send("settings", who=OWNER, position=p.board()["position"], delivery=True)
    updates.connect(p.store, AUTHOR, "beta")
    updates.inbox_page(p.store, AUTHOR, consume=True)
    v = 2
    for i in range(3):
        v = p.send(
            "topic", "limit", note=f"Update {i}", source="experiment", version=v
        )["version"]
    calls: list[Doc] = []

    def queued(body: Doc) -> Doc:
        if body.get("inspect"):
            return {"verified": True, "status": "running"}
        calls.append(body)
        return {
            "threadId": "beta",
            "delivery": "queued",
            "runId": "queued1",
            "messageId": "id",
        }

    assert (
        delivery.relay(
            p.store, LEAD, transport=single_receiver(lambda _: {"status": "idle"})
        )["deferred"]
        == 1
    )
    assert (
        delivery.relay(p.store, LEAD, transport=single_receiver(queued))["queued"] == 1
    )
    assert len(calls) == 1
    assert (
        delivery.relay(p.store, LEAD, transport=single_receiver(queued))["queued"] == 0
    )
    assert len(calls) == 1
    assert len(updates.inbox_page(p.store, AUTHOR)["events"]) == 6


def test_session_and_storage_isolation(project: Project, tmp_path: Path) -> None:
    t = {"T3CODE_THREAD_ID": "same", "CODEX_THREAD_ID": "other"}
    assert session(t) == session(
        {"T3CODE_THREAD_ID": "same", "CLAUDE_CODE_SESSION_ID": "new"}
    )
    assert session(t) != session({**t, "CODEX_SUBAGENT_ID": "child"})
    with pytest.raises(HarnessError):
        session(t, child="child")
    with pytest.raises(HarnessError):
        session({})
    p = project
    assert (p.store.file.stat().st_mode & 0o777) == 0o600
    root = p.store.file.parent
    assert (root.stat().st_mode & 0o777) == 0o700
    with pytest.raises(HarnessError):
        commands.initialize(p.store, AUTHOR, name="overwritten")
    os.link(p.store.file, tmp_path / "other")
    with pytest.raises(HarnessError):
        p.board()
    (tmp_path / "other").unlink()
    p.store.file.rename(tmp_path / "moved")
    p.store.file.symlink_to(tmp_path / "moved")
    with pytest.raises(HarnessError):
        p.board()
    p.store.file.unlink()
    with pytest.raises(HarnessError):
        commands.initialize(p.store, AUTHOR, name="recovered")


def test_typed_input_and_atomic_rejection(project: Project) -> None:
    p = project
    for raw in ('{"op":"work","op":"pause"}', '{"id":"a","nested":{"b":1,"b":2}}'):
        with pytest.raises(HarnessError):
            commands.decode(raw)
    p.denied("fields", "work", "private", objective="safe", done_when="ok", secret="No")
    p.denied("number", "topic", "topic", version=False, note="x", source="y")
    p.denied(
        "private",
        "topic",
        "bad",
        version=0,
        note="https://example.test/x?sig=private",
        source="y",
    )
    p.denied(
        "dependency",
        "work",
        "one",
        objective="safe",
        done_when="ok",
        needs=["missing"],
        claims=["unit"],
    )
    assert p.board()["position"] == 1
    p.work("one", claims=["unit"], due="2026-03-01T04:30:00+05:30")
    assert (
        p.task("one")["overdue"] and p.task("one")["due"] == "2026-02-28T23:00:00+00:00"
    )
    with p.store.open() as db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_released_claim_cannot_be_reused_after_invalidation(project: Project) -> None:
    p = project
    p.send("topic", "map", version=0, note="Original", source="record-1")
    p.work("one", needs=["map"], claims=["shared"])
    p.verify("one")
    p.send("release", "one", version=3)
    p.work("two", claims=["shared"])
    p.send("topic", "map", version=2, note="Updated", source="record-2")
    assert p.task("one")["status"] == "reclaim"
    p.denied(
        "claim_conflict",
        "correct",
        "one",
        version=p.task("one")["version"],
        reason="Retry",
        claims=["shared"],
    )
    assert p.task("two")["claims"] == ["shared"]


def test_offline_delivery_and_rollback_failures_stay_explicit(project: Project) -> None:
    p = project
    p.work("one")
    p.send("settings", who=OWNER, position=2, delivery=True)
    updates.connect(p.store, AUTHOR, "beta")
    with pytest.raises(HarnessError):
        delivery.relay(p.store, LEAD)
    with p.store.open() as db:
        assert db.execute("SELECT status FROM outbox").fetchone()[0] == "ready"
    p.send("assign", "one", version=2, owner=NEXT)
    observed: list[Doc] = []

    def transport(body: Doc) -> Doc:
        if not body.get("inspect"):
            observed.append(body)
        return {"verified": True, "status": "running"}

    delivery.relay(p.store, LEAD, transport=single_receiver(transport))
    assert not observed


def test_successor_reconciles_old_launch_without_another_dispatch(
    project: Project,
) -> None:
    p = project
    p.work("new", owner=None)
    p.send("settings", who=OWNER, position=2, routing="linked", successor=NEXT)
    start = p.send("dispatch", "new", version=2)
    p.send("handover", position=4, successor=NEXT)
    assert (
        engine.handover(p.store, NEXT)["tasks"][0]["pending"][0]["id"]
        == start["effect"]
    )
    p.send("accept", who=NEXT, position=5)
    with pytest.raises(HarnessError):
        engine.admit_launch(p.store, LEAD, start["delegate_task"])
    p.denied("assigned", "dispatch", "new", NEXT, version=2, generation=2)
    p.send(
        "bind",
        "new",
        NEXT,
        version=2,
        generation=2,
        owner=AUTHOR,
        effect=start["effect"],
        receipt="same-job",
    )
    assert p.task("new", NEXT)["status"] == "refresh"


def test_refresh_honors_cancel_and_lead_expiry(project: Project) -> None:
    p = project
    p.work("cancelled", ticket="EX-1")
    p.send("cancel", "cancelled", version=2, reason="scope removed")
    p.work("expired", owner=LEAD, ticket="EX-2")
    engine.refresh(p.store, LEAD, "expired", expected_ticket="EX-2", ticket_receipt="A")
    p.send("settings", who=OWNER, position=4, successor=NEXT)
    p.timer.set(START + 86400 * 10**9)
    p.send("handover", position=p.board()["position"], successor=NEXT)
    first = engine.handover(p.store, NEXT)
    for name, who, ticket, reason in [
        ("cancelled", AUTHOR, "EX-1", "cancelled"),
        ("expired", LEAD, "EX-2", "handover"),
    ]:
        with pytest.raises(HarnessError, match="team_" + reason):
            engine.refresh(
                p.store, who, name, expected_ticket=ticket, ticket_receipt="B"
            )
    p.send("accept", who=NEXT, position=first["position"])
    with pytest.raises(HarnessError, match="team_retired"):
        engine.refresh(
            p.store, LEAD, "expired", expected_ticket="EX-2", ticket_receipt="C"
        )
    assert p.board(NEXT)["position"] == first["position"] + 1


def test_scoped_proposal_and_decision_visibility(project: Project) -> None:
    p = project
    p.send(
        "topic",
        "rule",
        origin="decision",
        version=0,
        editor=AUTHOR,
        source="meeting",
        note="Keep",
    )
    p.denied(
        "lead_only", "topic", "rule", AUTHOR, version=2, source="late", note="Replace"
    )
    p.send(
        "topic",
        "idea",
        origin="proposal",
        version=0,
        editor=AUTHOR,
        source="review",
        note="A theory",
    )
    p.denied(
        "topic_origin",
        "topic",
        "idea",
        AUTHOR,
        version=3,
        origin="interface",
        source="meeting",
        note="A fact",
    )
    p.send(
        "topic", "idea", AUTHOR, version=3, source="correction", note="Updated theory"
    )
    p.work("record", reviewer=LEAD, needs=["idea"])
    p.work("related", reviewer=NEXT, needs=["idea"])
    assert "Updated theory" not in json.dumps(p.board())
    with p.store.open() as db:
        with pytest.raises(HarnessError, match="assess_first"):
            updates.topic(View(p.store, db, LEAD), "idea")
    stamp = p.apply("record")
    sub = p.submit("record", stamp)
    p.send(
        "assess",
        "record",
        LEAD,
        version=stamp,
        submission=sub,
        note="Checked",
        counterexample="Counter",
        reconsider="Condition",
    )
    with p.store.open() as db:
        assert (
            updates.topic(View(p.store, db, LEAD), "idea")["note"] == "Updated theory"
        )


def test_upgrade_keeps_earlier_assignments_and_rolls_back_on_invalid_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    from harness_core.coordination import store as state

    with monkeypatch.context() as legacy:

        def old(db: sqlite3.Connection) -> None:
            db.execute("PRAGMA user_version=1")

        legacy.setattr(state, "_upgrade", old)
        p = Project(tmp_path)
        p.work("one")
    assert p.task("one")["owner"] == AUTHOR
    p.denied("stale", "pause", "one", version=99, reason="Stale")
    with p.store.open() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
    p.send(
        "settings",
        who=OWNER,
        position=2,
        provider="example",
        model_options={"option": True},
    )
    with p.store.open() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == state.SCHEMA
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    assert p.board()["model_options"] == {"option": True}
    assert p.task("one")["version"] == 2
