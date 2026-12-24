"""Acceptance checks use private workspace state, synthetic actors and a deterministic clock."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from itertools import count
from pathlib import Path
from typing import Any

import pytest

from harness_core import clock, paths
from harness_core.coordination import board, commands, delivery, engine, updates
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


def test_blind_assessment_and_scope_provenance(project: Project) -> None:
    p = project
    p.denied(
        "operator",
        "topic",
        "scope",
        note="Made up",
        origin="direction",
        source="writer",
        version=0,
    )
    p.send(
        "topic",
        "suggestion",
        origin="proposal",
        note="Keep the old process",
        source="lead",
        version=0,
    )
    p.work("edit", needs=["suggestion"])
    v = p.apply("edit")
    p.send(
        "investigate",
        "edit",
        AUTHOR,
        note="An early theory",
        evidence="artifact-1",
        counterexample="conflict",
        reconsider="new build",
        version=v,
    )
    p.denied(
        "counts",
        "submit",
        "edit",
        AUTHOR,
        version=v,
        result="passes",
        evidence="test",
        counts={"total": 193, "passed": 192, "failed": 0, "skipped": 4, "errors": 0},
    )
    p.denied(
        "incomplete_checks",
        "submit",
        "edit",
        AUTHOR,
        version=v,
        result="passes",
        evidence="test",
        counts={"total": 193, "passed": 192, "failed": 0, "skipped": 1, "errors": 0},
    )
    oid = p.submit("edit", v)
    pending = p.task("edit", JUDGE)
    assert pending["evidence"] == "run-19" and pending["blind"]
    assert "An early theory" not in json.dumps(pending)
    assert "Author conclusion" not in board.html(p.board(JUDGE))
    assert "Keep the old process" not in board.html(p.board(JUDGE))
    with p.store.open() as db:
        with pytest.raises(HarnessError):
            updates.history(View(p.store, db, JUDGE), "edit")
    p.denied(
        "assess_first",
        "review",
        "edit",
        JUDGE,
        version=v,
        submission=oid,
        reason="Approved",
        verdict="pass",
    )
    p.send(
        "assess",
        "edit",
        JUDGE,
        note="Initial view",
        counterexample="Timing",
        reconsider="Pending proof",
        submission=oid,
        version=v,
    )
    assert p.task("edit", JUDGE)["result"] == "Author conclusion"
    p.denied(
        "submission",
        "review",
        "edit",
        JUDGE,
        version=v,
        submission=oid + 1,
        reason="Approved",
        verdict="pass",
    )
    p.send(
        "review",
        "edit",
        JUDGE,
        version=v,
        submission=oid,
        reason="Failure reproduced",
        verdict="fail",
    )
    assert p.task("edit")["status"] == "refresh"
    rejected = p.task("edit", AUTHOR)
    assert rejected["assessment"] == "Initial view"
    assert (
        rejected["review_counter"] == "Timing"
        and rejected["review_reconsider"] == "Pending proof"
    )
    assert rejected["active_failure"] and not rejected["current_proof"]
    p.apply("edit")
    assert p.task("edit")["status"] == "changes_requested"
    p.verify("edit")
    assert not p.task("edit")["active_failure"]
    assert p.task("edit")["status"] == "verified"


def test_transfer_clock_late_evidence_and_live_job_identity(project: Project) -> None:
    p = project
    p.work("a")
    stamp = p.apply("a")
    ref = p.send(
        "prepare", "a", AUTHOR, version=stamp, action="deliver", target="target-1"
    )["effect"]
    p.denied("lead_only", "approve", "a", AUTHOR, version=stamp, effect=ref)
    p.send("approve", "a", OWNER, version=stamp, effect=ref)
    attempt = p.send("begin", "a", AUTHOR, version=stamp, effect=ref, request="send")
    assert attempt["target"] == "target-1"
    assert p.send("begin", "a", AUTHOR, version=stamp, effect=ref, request="send") == {
        "replayed": True,
        "position": attempt["position"],
        "request": "send",
    }
    p.denied(
        "request_reused",
        "begin",
        "a",
        AUTHOR,
        version=stamp + 1,
        effect=ref,
        request="send",
    )
    p.denied("reconcile", "assign", "a", owner=NEXT, version=stamp)
    p.send("settings", who=OWNER, position=p.board()["position"], successor=NEXT)
    p.timer.set(START + 86400 * 10**9)
    assert p.board()["state"] == "transfer_due"
    p.send("handover", position=p.board()["position"], successor=NEXT)
    p.denied("handover", "work", "late", objective="a", done_when="a")
    p.denied("inspect_first", "accept", who=NEXT, position=p.board()["position"])
    report = engine.handover(p.store, NEXT)
    assert report["tasks"][0]["pending"][0]["id"] == ref
    p.send("finish", "a", AUTHOR, effect=ref, receipt="receipt-31", outcome="complete")
    p.denied("changed", "accept", who=NEXT, position=report["position"])
    after = engine.handover(p.store, NEXT)
    assert not after["tasks"][0]["pending"]
    p.send("accept", who=NEXT, position=after["position"])
    assert p.board(NEXT)["generation"] == 2
    with pytest.raises(HarnessError):
        p.board()
    p.send("work", "new", NEXT, generation=2, objective="read latest", done_when="done")
    assert p.task("a", NEXT)["status"] == "working"
    p.denied(
        "generation", "progress", "a", AUTHOR, note="Old generation", version=stamp
    )
    p.timer.set(START)
    board_after_jump = p.board(NEXT)
    assert board_after_jump["state"] == "active"
    assert board_after_jump["clock_drift"] is True
    p.send(
        "work",
        "another",
        NEXT,
        generation=2,
        objective="monotonic",
        done_when="kept",
    )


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


def test_typed_intake_launch_checks_and_resume(project: Project) -> None:
    from harness_core.coordination import intake

    p = project
    p.work("root")
    p.send("settings", who=OWNER, position=2, routing="linked", budget=1)
    new: Doc = {
        "intent": "new",
        "id": "child",
        "parent": "root",
        "objective": "Investigate a separate outcome",
        "done_when": "Independent evidence",
        "request": "turn-a",
        "generation": 1,
    }
    with pytest.raises(HarnessError):
        intake.route(
            p.store, LEAD, {"intent": "question", "id": "root", "op": "dispatch"}
        )
    assert intake.route(p.store, LEAD, {"intent": "question", "id": "root"})[
        "unchanged"
    ]
    assert intake.route(p.store, LEAD, {"intent": "continue"})["position"] == 3
    r = intake.route(p.store, LEAD, new)
    assert r["position"] == 5
    assert "launch" not in intake.route(p.store, LEAD, new)
    packet = r["launch"]["delegate_task"]
    with pytest.raises(HarnessError):
        engine.admit_launch(p.store, AUTHOR, packet)
    with pytest.raises(HarnessError):
        engine.admit_launch(p.store, LEAD, {**packet, "task": "Changed"})
    engine.admit_launch(p.store, LEAD, packet)
    with pytest.raises(HarnessError):
        engine.admit_launch(p.store, LEAD, packet)
    with pytest.raises(HarnessError):
        intake.route(p.store, LEAD, {**new, "request": "turn-b", "id": "another"})
    assert [t["id"] for t in p.board()["tasks"]] == ["root", "child"]
    p.send(
        "bind",
        "child",
        version=4,
        effect=r["launch"]["effect"],
        owner=AUTHOR,
        receipt="run-1",
    )
    assert p.task("child")["parent"] == "root"
    assert p.task("root")["version"] == 2
    intake.route(
        p.store,
        LEAD,
        {
            "intent": "correction",
            "id": "child",
            "generation": 1,
            "version": 6,
            "request": "update",
            "objective": "Corrected",
            "reason": "New direction",
        },
    )
    assert p.task("child")["change_origin"] == "lead"
    assert p.task("child")["change_reason"] == "New direction"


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


def test_ticket_replacement_revokes_dependent_approval(project: Project) -> None:
    p = project
    p.work("case", ticket="EX-1")
    with pytest.raises(HarnessError):
        engine.refresh(p.store, AUTHOR, "case")
    for idx in [1, 2]:
        selected = engine.refresh(
            p.store,
            AUTHOR,
            "case",
            expected_ticket="EX-1",
            ticket_receipt=f"version{idx}",
        )
        assert selected["task"]["status"] == "read"
        if idx == 1:
            assert selected["task"]["version"] == 2
            p.send("apply", "case", AUTHOR, version=2, note="Reviewed")
            assert (
                engine.refresh(
                    p.store,
                    AUTHOR,
                    "case",
                    expected_ticket="EX-1",
                    ticket_receipt="version1",
                )["task"]["status"]
                == "working"
            )
        else:
            assert selected["task"]["version"] > 2
            p.denied("stale", "progress", "case", AUTHOR, version=2, note="stale")


def test_outstanding_approvals_and_changed_scope(project: Project) -> None:
    p = project
    p.work("a")
    v = p.apply("a")
    prepare = {"version": v, "action": "publish", "target": "report-1"}
    ref = p.send("prepare", "a", AUTHOR, **prepare)["effect"]
    assert p.task("a")["proposals"][0]["id"] == ref
    p.denied("reconcile", "prepare", "a", AUTHOR, **prepare)
    p.send("approve", "a", OWNER, version=v, effect=ref)
    p.send("pause", "a", version=v, reason="New instructions")
    p.denied("stale", "begin", "a", AUTHOR, version=p.task("a")["version"], effect=ref)
    assert not p.task("a")["proposals"]
    assert p.task("a")["status"] == "paused"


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


def test_sealed_input_is_rechecked_after_assignment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import decisions as d
    from harness_core import handoff, leak, radar
    from harness_core.coordination import attention
    from harness_core.coordination.store import digest

    k = d.DecisionKey(
        digest("tenant"), digest("proj"), digest("unit"), "edit", 1, digest("identity")
    )
    p = Project(tmp_path, tenant=k.tenant, project_key=k.project)
    t = p.store
    monkeypatch.setattr(clock, "SYSTEM", p.timer)
    monkeypatch.setenv("T3CODE_THREAD_ID", "alpha")
    facts = d.DecisionStore(
        t.config, k.tenant, k.project, clock=p.timer, denylist=leak.Denylist.empty()
    )
    record = d.RecordRef(k, "scope", digest("scope"))
    source = d.Provenance(
        "person", digest("request"), digest("source"), LEAD, "person", digest("run")
    )
    body = d.Scope(
        1,
        digest("workflow"),
        AUTHOR,
        "writer",
        LEAD,
        ("edit",),
        (digest("dest"),),
        (),
        (),
        clock.utc_stamp(START + 10**13),
    )
    pin = facts.append(
        d.Event(record, digest("event")[:32], 1, source, body), expected_revision=0
    ).version
    engine.execute(
        t,
        LEAD,
        {
            "op": "work",
            "id": "a",
            "generation": 1,
            "request": "start",
            "objective": "Check A",
            "done_when": "Read",
            "owner": AUTHOR,
            "pins": [pin.to_dict()],
        },
    )
    engine.refresh(t, AUTHOR, "a")
    engine.execute(
        t,
        AUTHOR,
        {
            "op": "apply",
            "id": "a",
            "version": 2,
            "generation": 1,
            "request": "applied",
            "note": "Reviewed",
        },
    )
    with t.open() as db:
        assert View(t, db, AUTHOR).authorize("a", 2)["status"] == "working"
    p.work("pinned", pins=[pin.to_dict()])
    p.verify("pinned")
    p.work("dependent", after=["pinned"])
    p.verify("dependent")

    def check_pins(expected: set[str]) -> None:
        with t.open() as db:
            assert db.execute("SELECT sum(settled) FROM tasks").fetchone()[0] == 0
            v = View(t, db, AUTHOR)
            assert {r["id"] for r in v.board(active=True)["tasks"]} == expected
            assert {
                r["id"] for r in attention.assignments(v)["assignments"]
            } == expected
        assert radar.snapshot(t.config, p.root)["team"]["open_tasks"] == len(expected)
        state = handoff.collect_state(
            t.config, p.root, radar.current_actor(), full=False
        )
        assert {r["id"] for r in state["tasks"]} == {
            "team:" + name for name in expected
        }

    check_pins({"a"})
    facts.invalidate(
        record,
        "revoked",
        expected_revision=1,
        event_id=digest("withdraw")[:32],
        sequence=2,
        provenance=source,
    )
    with t.open() as db:
        v = View(t, db, AUTHOR)
        assert v.one("a")["status"] == "evidence_changed"
        with pytest.raises(HarnessError):
            v.authorize("a", 2)
    check_pins({"a", "pinned", "dependent"})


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


def test_reviewer_visibility_and_relay_positions(project: Project) -> None:
    p = project
    p.work("one")
    p.send("settings", who=OWNER, position=2, delivery=True)
    p.send("label", member=AUTHOR, label="Investigator")
    updates.connect(p.store, AUTHOR, "beta")
    assert p.task("one")["owner_label"] == "Investigator"
    with p.store.open() as db:
        with pytest.raises(HarnessError):
            updates.status(View(p.store, db, AUTHOR))
        assert (
            updates.status(View(p.store, db, LEAD))["recipients"][0]["delivery"]
            == "quiet"
        )
    updates.inbox_page(p.store, AUTHOR, consume=True)
    with p.store.open() as db:
        assert (
            updates.status(View(p.store, db, LEAD))["recipients"][0][
                "acknowledged_through"
            ]
            == 4
        )
    assert p.task("one")["status"] == "refresh"


def test_one_batch_per_phase_with_mixed_delivery_and_revalidation(
    project: Project,
) -> None:
    p = project
    p.work("one")
    p.work("two", owner=NEXT)
    p.send("settings", who=OWNER, position=3, delivery=True)
    updates.connect(p.store, AUTHOR, "beta")
    updates.connect(p.store, NEXT, "delta")
    sent: list[Doc] = []

    def transport(body: Doc) -> Doc:
        sent.append(body)
        if body["inspect"]:
            assert len(body["notices"]) == 2 and "text" not in body
            # A different transaction can revoke this recipient during inspection.
            p.send("assign", "two", owner=AUTHOR, version=3)
            return {
                "items": [
                    {**i, "verified": True, "status": "running"}
                    for i in body["notices"]
                ]
            }
        assert [x["threadId"] for x in body["notices"]] == ["beta"]
        return {
            "items": [
                {
                    "threadId": "beta",
                    "delivery": "steered",
                    "runId": "r",
                    "messageId": "m",
                }
            ]
        }

    counts = delivery.relay(p.store, LEAD, transport=transport)
    assert counts["steered"] == 1 and counts["superseded"] == 1 and len(sent) == 2
    assert counts["deferred"] == 0


def test_bad_delivery_page_never_gets_delivery_credit(project: Project) -> None:
    p = project
    p.work("one")
    p.send("settings", who=OWNER, position=2, delivery=True)
    updates.connect(p.store, AUTHOR, "beta")
    with pytest.raises(HarnessError):
        delivery.relay(p.store, LEAD, transport=lambda _: {"items": []})

    def wrong(body: Doc) -> Doc:
        if body["inspect"]:
            return {
                "items": [{"threadId": "beta", "verified": True, "status": "running"}]
            }
        return {
            "items": [
                {
                    "threadId": "wrong",
                    "delivery": "steered",
                    "runId": "r",
                    "messageId": "m",
                }
            ]
        }

    assert delivery.relay(p.store, LEAD, transport=wrong)["uncertain"] == 1
    assert delivery.relay(p.store, LEAD, transport=wrong)["steered"] == 0


def test_batched_fanout_does_not_open_a_transport_per_task(project: Project) -> None:
    from .test_coordination_cost import seed

    p = project
    p.send("topic", "shared", source="experiment", note="initial", version=0)
    seed(p.store, 1000, AUTHOR)
    p.send("settings", who=OWNER, position=1002, delivery=True)
    updates.connect(p.store, AUTHOR, "beta")
    updates.inbox_page(p.store, AUTHOR, limit=1100, consume=True)
    p.send("topic", "shared", source="new-record", note="revised", version=2)
    attempts: list[bool] = []

    def transport(body: Doc) -> Doc:
        attempts.append(body["inspect"])
        assert len(body["notices"]) == 1
        if body["inspect"]:
            return {
                "items": [{"threadId": "beta", "verified": True, "status": "running"}]
            }
        return {
            "items": [
                {
                    "threadId": "beta",
                    "delivery": "steered",
                    "runId": "x",
                    "messageId": "m",
                }
            ]
        }

    assert (
        delivery.relay(p.store, LEAD, limit=1100, transport=transport)["steered"] == 1
    )
    assert attempts == [True, False]
    with p.store.open() as db:
        assert (
            updates.status(View(p.store, db, LEAD))["recipients"][0]["delivery"]
            == "steered"
        )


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


def test_masked_effect_still_protects_recovery(project: Project) -> None:
    p = project
    p.work("deliver", reviewer=LEAD)
    stamp = p.apply("deliver")
    ref = p.send(
        "prepare", "deliver", AUTHOR, version=stamp, action="post", target="target-1"
    )["effect"]
    p.send("approve", "deliver", OWNER, version=stamp, effect=ref)
    p.send("begin", "deliver", AUTHOR, version=stamp, effect=ref)
    assert p.task("deliver")["pending"] == []
    p.denied("reconcile", "assign", "deliver", owner=NEXT, version=stamp)
    p.denied(
        "reconcile",
        "correct",
        "deliver",
        version=stamp,
        reason="change",
        claims=["other"],
    )
    p.denied("reconcile", "cancel", "deliver", version=stamp, reason="remove")
    p.send("finish", "deliver", AUTHOR, effect=ref, receipt="absent", outcome="absent")
    p.send("assign", "deliver", owner=NEXT, version=stamp)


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


def test_notice_only_progress_during_handover(project: Project) -> None:
    p = project
    p.work("live")
    stamp = p.apply("live")
    pos = p.board()["position"]
    p.send("progress", "live", AUTHOR, note="First", version=stamp)
    p.send("settings", who=OWNER, position=pos, successor=NEXT)
    p.send("handover", position=p.board()["position"], successor=NEXT)
    preview = engine.handover(p.store, NEXT)
    p.send("progress", "live", AUTHOR, note="Second", version=stamp)
    transfer = p.send("accept", who=NEXT, position=preview["position"])
    assert transfer["generation"] == 2
    assert transfer["progress_since"] == preview["position"]
    assert p.task("live", NEXT)["note"] == "Second"


def test_dispatch_withdrawal_prevents_late_host_launch(project: Project) -> None:
    p = project
    p.work("child", owner=None)
    p.send("settings", who=OWNER, position=2, routing="linked", budget=2)
    original = p.send("dispatch", "child", version=2)
    p.send("settings", who=OWNER, position=4, routing="manual", budget=0)
    with pytest.raises(HarnessError, match="team_launch"):
        engine.admit_launch(p.store, LEAD, original["delegate_task"])
    assert p.task("child")["status"] == "reconcile"
    p.send(
        "finish", "child", effect=original["effect"], receipt="absent", outcome="absent"
    )
    assert p.task("child")["status"] == "unassigned"


def test_relay_delivers_newer_change_even_before_ack_or_during_send(
    project: Project,
) -> None:
    p = project
    p.work("one")
    p.send("settings", who=OWNER, position=2, delivery=True)
    updates.connect(p.store, AUTHOR, "beta")
    sent: list[str] = []

    def transport(body: Doc) -> Doc:
        if body.get("inspect"):
            return {"verified": True, "status": "running"}
        sent.append(body["batch"])
        if len(sent) == 2:
            p.send("pause", "one", version=4, reason="Stop here")
            # An unrelated relay can observe the newer event before our earlier receipt.
            assert delivery.relay(p.store, LEAD, transport=send)["steered"] == 0
        return {"delivery": "steered", "runId": "r", "messageId": f"m{len(sent)}"}

    send = single_receiver(transport)
    assert delivery.relay(p.store, LEAD, transport=send)["steered"] == 1
    assert updates.inbox_page(p.store, AUTHOR)["events"]
    p.send("correct", "one", version=2, objective="Review again", reason="change")
    assert delivery.relay(p.store, LEAD, transport=send)["steered"] == 1
    assert delivery.relay(p.store, LEAD, transport=send)["steered"] == 1
    assert delivery.relay(p.store, LEAD, transport=send)["steered"] == 0
    assert len(set(sent)) == 3
    assert "--ack" in delivery.NOTICE
    assert (
        updates.inbox_page(p.store, AUTHOR, consume=True)["events"][-1]["event"]
        == "pause"
    )


def test_relay_round_robin_and_wording_for_backlog(project: Project) -> None:
    p = project
    p.work("one")
    p.work("two", owner=NEXT)
    p.send("settings", who=OWNER, position=3, delivery=True)
    updates.connect(p.store, AUTHOR, "beta")
    updates.connect(p.store, NEXT, "delta")
    inspected: list[str] = []

    def inactive(body: Doc) -> Doc:
        assert body["inspect"]
        inspected.append(body["threadId"])
        return {"verified": False, "status": "idle"}

    send = single_receiver(inactive)
    first = delivery.relay(p.store, LEAD, limit=1, transport=send)
    assert first["more"] and first["through"] == 1 and first["position"] == 4
    for _ in range(6):
        result = delivery.relay(p.store, LEAD, limit=1, transport=send)
        assert result["deferred"] == 1
    assert sorted(inspected[-2:]) == ["beta", "delta"]


def test_relay_pre_send_refusal_and_withdrawn_member(project: Project) -> None:
    p = project
    p.work("private")
    p.send("settings", who=OWNER, position=2, delivery=True)
    updates.connect(p.store, AUTHOR, "beta")

    def inactive(body: Doc) -> Doc:
        if body["inspect"]:
            return {"verified": True, "status": "running"}
        return {"delivery": "deferred"}

    result = delivery.relay(p.store, LEAD, transport=single_receiver(inactive))
    assert result["uncertain"] == 0 and result["deferred"] == 1
    p.send("assign", "private", owner=NEXT, version=2)
    with p.store.open() as db:
        assert updates.status(View(p.store, db, LEAD))["recipients"] == []
    assert not delivery.relay(p.store, LEAD, transport=single_receiver(inactive))[
        "deferred"
    ]


def test_reassignment_and_new_lead_are_visible_without_former_work(
    project: Project,
) -> None:
    p = project
    p.work("private")
    p.work("remain")
    updates.inbox_page(p.store, AUTHOR, consume=True)
    p.send("assign", "private", owner=NEXT, version=2)
    reassigned = updates.inbox_page(p.store, AUTHOR, consume=True)
    assert [r["event"] for r in reassigned["events"]] == ["assignment_changed"]
    assert "private" not in json.dumps(reassigned)
    p.send("settings", who=OWNER, position=4, successor=NEXT)
    p.send("handover", position=5, successor=NEXT)
    p.send("accept", who=NEXT, position=engine.handover(p.store, NEXT)["position"])
    assert "accept" in [
        r["event"] for r in updates.inbox_page(p.store, AUTHOR, consume=True)["events"]
    ]
    p.send("extend", who=OWNER, generation=2, position=7, reason="Operator extended")
    assert "extend" in [
        r["event"] for r in updates.inbox_page(p.store, AUTHOR)["events"]
    ]


def test_partial_transport_keeps_only_complete_matching_receipts() -> None:
    import sys

    notices = [{"threadId": "first"}, {"threadId": "second"}]
    item = {"threadId": "second", "delivery": "steered", "runId": "r", "messageId": "m"}
    confirmed = json.dumps({"index": 1, "item": item}) + "\n"
    command = [
        sys.executable,
        "-I",
        "-c",
        "import sys,time; sys.stdout.write("
        + repr(confirmed + '{"index":0')
        + ");sys.stdout.flush();time.sleep(20)",
    ]
    output = delivery.invoke_client(command, stream=True, timeout=2)
    assert delivery.receipts(output, notices)["items"] == [
        {"threadId": "first", "delivery": "uncertain"},
        item,
    ]
    for bad in (
        confirmed + confirmed,
        confirmed.replace("second", "wrong"),
        confirmed.replace('"index": 1', '"index": -1'),
    ):
        with pytest.raises(HarnessError, match="team_receipt"):
            delivery.receipts(bad.encode(), notices)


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


def test_team_client_is_distinct_from_existing_inbox(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    from harness_core import files

    p = project
    cfg = p.store.config
    path = delivery.team_binding(p.store)
    original = cfg.config / "delivery" / path.name
    cfg.ensure_config_dir(original.parent)
    files.atomic_write(original, b'{"legacy":"single"}')
    calls: list[str] = []

    def probe(argv: list[str], payload: bytes = b"", *, stream: bool = False) -> bytes:
        calls.append(argv[0])
        if argv == ["t3", "--version"]:
            return b"t3 v1.2.3"
        assert not stream
        assert json.loads(payload)["inspect"] is True
        return b'{"items":[]}'

    running = [True, False]
    monkeypatch.setattr(delivery, "invoke_client", probe)
    monkeypatch.setattr(delivery, "t3_runs", lambda: running.pop(0))
    with pytest.raises(HarnessError, match="team_binding"):
        delivery.client(p.store, "project")
    assert not calls
    digest = hashlib.sha256(b"example").hexdigest()
    directory = files.ensure_private_dir(cfg.data / "t3-client" / digest, base=cfg.data)
    files.atomic_write(directory / "deliver.mjs", b"example")
    cfg.ensure_config_dir(path.parent)
    binding = {
        "workspace": str(p.root),
        "version": "1.2.3",
        "digest": digest,
        "projectId": "project",
        "protocol": "team-v1",
    }
    files.atomic_write(path, json.dumps(binding).encode())
    with pytest.raises(HarnessError, match="team_binding"):
        delivery.client(p.store, "other")
    assert not calls
    assert delivery.client(p.store, "project")({"inspect": True}) == {"items": []}
    assert calls == ["t3", "node"]
    # While T3 is stopped, a client would bring T3's store to its own version.
    with pytest.raises(HarnessError, match="team_transport"):
        delivery.client(p.store, "project")({"inspect": True})
    assert calls == ["t3", "node", "t3"]
    files.atomic_write(directory / "deliver.mjs", b"changed")
    with pytest.raises(HarnessError, match="team_bundle"):
        delivery.client(p.store, "project")
    assert calls == ["t3", "node", "t3"]
    assert original.read_bytes() == b'{"legacy":"single"}'


def test_review_role_can_move_without_discarding_work(project: Project) -> None:
    p = project
    p.work("review")
    stamp = p.apply("review")
    p.send(
        "assign",
        "review",
        version=stamp,
        owner=AUTHOR,
        reviewer=NEXT,
        previous_reviewer=JUDGE,
    )
    assert p.task("review")["status"] == "working"
    p.denied(
        "reviewer_changed",
        "assign",
        "review",
        version=stamp,
        owner=AUTHOR,
        reviewer=LEAD,
        previous_reviewer=JUDGE,
    )
    sub = p.submit("review", stamp)
    p.send(
        "assign",
        "review",
        version=stamp,
        owner=AUTHOR,
        reviewer=JUDGE,
        previous_reviewer=NEXT,
    )
    assert p.task("review")["submitted"] == sub
    assert p.task("review")["status"] == "review" and p.task("review", JUDGE)["blind"]
    with pytest.raises(HarnessError):
        p.task("review", NEXT)
    p.send(
        "assess",
        "review",
        JUDGE,
        version=stamp,
        submission=sub,
        note="Prior evidence",
        counterexample="One missed case",
        reconsider="Stronger proof",
    )
    p.send(
        "review",
        "review",
        JUDGE,
        version=stamp,
        submission=sub,
        reason="Missing case",
        verdict="fail",
    )
    v = p.task("review")["version"]
    p.send(
        "correct",
        "review",
        version=v,
        objective="Change the scope",
        reason="Still required",
    )
    p.send(
        "assign",
        "review",
        version=p.task("review")["version"],
        owner=NEXT,
        reviewer=LEAD,
    )
    current = engine.refresh(p.store, NEXT, "review")["task"]
    assert current["active_failure"] and current["review_counter"] == "One missed case"
    assert p.task("review", LEAD)["assessment"] is None
    p.send("apply", "review", NEXT, version=current["version"], note="Fix missed case")
    assert p.task("review", NEXT)["status"] == "changes_requested"


def test_reviewer_retirement_preserves_active_worker_and_pending_submit(
    project: Project,
) -> None:
    p = project
    p.work("owned", owner=LEAD, reviewer=JUDGE)
    old = engine.refresh(p.store, LEAD, "owned")["task"]["version"]
    p.send("apply", "owned", version=old, note="Ready")
    proof = p.send("submit", "owned", version=old, result="One", evidence="r1")[
        "position"
    ]
    p.work("work", reviewer=LEAD)
    v = p.apply("work")
    p.send("handover", who=OWNER, position=p.board()["position"], successor=NEXT)
    p.send("accept", who=NEXT, position=engine.handover(p.store, NEXT)["position"])
    assert p.task("work", AUTHOR)["status"] == "working"
    assert p.task("owned", JUDGE)["status"] == "review"
    p.send(
        "assess",
        "owned",
        JUDGE,
        version=old,
        submission=proof,
        generation=2,
        note="Read",
        counterexample="One",
        reconsider="Two",
    )
    p.send(
        "review",
        "owned",
        JUDGE,
        version=old,
        submission=proof,
        generation=2,
        reason="Checked",
        verdict="pass",
    )
    assert p.task("owned", NEXT)["status"] == "verified"
    p.send(
        "submit", "work", AUTHOR, version=v, generation=2, result="Two", evidence="r2"
    )
    assert p.task("work", NEXT)["status"] == "reassign"
    p.send(
        "assign",
        "work",
        NEXT,
        version=v,
        generation=2,
        owner=AUTHOR,
        reviewer=JUDGE,
        previous_reviewer=LEAD,
    )
    assert p.task("work", JUDGE)["status"] == "review"


def test_explicit_empty_claims_and_reviewer_reads(project: Project) -> None:
    p = project
    p.send("topic", "info", note="Shared observation", source="signal", version=0)
    p.work("task", needs=["info"], claims=["shared"])
    with p.store.open() as db:
        assert (
            updates.topic(View(p.store, db, JUDGE), "info")["note"]
            == "Shared observation"
        )
    p.verify("task")
    p.send("release", "task", version=3)
    p.send("correct", "task", version=3, claims=[], reason="Review only")
    assert not p.task("task")["claims_released"]
    p.apply("task")
    assert p.task("task")["status"] == "working"


def test_relay_connect_after_an_earlier_scan(project: Project) -> None:
    p = project
    p.work("late")
    p.send("settings", who=OWNER, position=2, delivery=True)
    assert delivery.relay(p.store, LEAD)["through"] == 3
    updates.connect(p.store, AUTHOR, "beta")
    with p.store.open() as db:
        c = updates.coverage(View(p.store, db, LEAD))
        assert c["recipients"][0]["delivery"] == "ready"
        assert any(person["actor"] == JUDGE for person in c["unconnected"])
    assert updates.inbox_page(p.store, AUTHOR, consume=True)["events"]
    updates.connect(p.store, AUTHOR, "beta")
    assert not delivery.relay(p.store, LEAD)["pending"]


def plan_outcome(p: Project, kind: str = "change", **fields: Any) -> int:
    return p.send(
        "plan",
        "release",
        workflow=kind,
        source="origin-2",
        objective="Serve a tested revision",
        done_when="Second reader sees the new revision",
        owner=AUTHOR,
        reviewer=JUDGE,
        **fields,
    )["version"]


def independent(
    p: Project, version: int, name: str = "release", *, exposure: str = "fresh"
) -> None:
    engine.refresh(p.store, AUTHOR, name)
    p.send(
        "investigate",
        name,
        AUTHOR,
        version=version,
        exposure=exposure,
        note="The transfer dominates",
        evidence="sample-1",
        counterexample="A long idle phase",
        reconsider="Timing at the source",
        trace={
            "producer": "client",
            "consumer": "worker",
            "test": "time short and long requests",
        },
    )


def compare_sources(p: Project, version: int, name: str = "release") -> None:
    independent(p, version, name)
    p.send(
        "apply",
        name,
        AUTHOR,
        version=version,
        stance="revise",
        evidence="trace-2",
        note="The worker CPU is saturated",
    )


def verdict(
    p: Project,
    version: int,
    submission: int,
    reviewer: str = JUDGE,
    exposure: str = "fresh",
) -> None:
    p.send(
        "assess",
        "release",
        reviewer,
        version=version,
        submission=submission,
        exposure=exposure,
        evidence="trace-02",
        note="Independent check",
        counterexample="A retained worker",
        reconsider="Check the active revision",
    )
    p.send(
        "review",
        "release",
        reviewer,
        version=version,
        submission=submission,
        stance="retain",
        evidence="record-2",
        reason="Checked the next reader",
        verdict="pass",
    )


def test_protected_goal_survives_lead_redirection_and_progress(
    project: Project,
) -> None:
    from harness_core.coordination import intake

    p = project
    p.send(
        "topic",
        "size",
        version=0,
        note="Make it small",
        source="lead-idea",
        origin="proposal",
    )
    version = plan_outcome(p, needs=["size"])
    row = engine.refresh(p.store, AUTHOR, "release")["task"]
    assert row["status"] == "investigate" and "Make it small" not in str(row)
    p.denied(
        "protected",
        "correct",
        "release",
        version=version,
        reason="Easier",
        done_when="Unit test passes",
    )
    p.denied(
        "protected", "correct", "release", version=version, reason="Remove", needs=[]
    )
    p.denied("protected", "cancel", "release", version=version, reason="Old")
    p.denied(
        "investigate",
        "apply",
        "release",
        AUTHOR,
        version=version,
        note="Just following advice",
    )
    with p.store.open() as db, pytest.raises(HarnessError, match="team_assess_first"):
        updates.topic(View(p.store, db, AUTHOR), "size")
    independent(p, version)
    assert "Make it small" in str(p.task("release", AUTHOR))
    p.denied(
        "already_assessed",
        "investigate",
        "release",
        AUTHOR,
        version=version,
        note="Replacement",
        evidence="scan",
        counterexample="case",
        reconsider="time",
    )
    p.denied(
        "evidence_diff", "apply", "release", AUTHOR, version=version, note="Agreed"
    )
    p.send(
        "apply",
        "release",
        AUTHOR,
        version=version,
        note="CPU saturated",
        evidence="measured",
        stance="revise",
    )
    p.send("progress", "release", AUTHOR, version=version, note="Working")
    t = p.task("release")
    assert (
        t["application"]["stance"] == "revise"
        and t["first_assessment"]["evidence"] == "sample-1"
    )
    assert "sample-1" not in str(p.task("release", JUDGE))
    r = intake.route(
        p.store,
        LEAD,
        {
            "intent": "correction",
            "id": "release",
            "version": version,
            "generation": 1,
            "request": "reframe",
            "reason": "Narrow",
            "done_when": "Build succeeds",
        },
    )
    assert r["scope_change"] == "proposed"
    active = p.task("release")
    assert (
        active["status"] == "challenged"
        and active["done_when"] == active["original_done_when"]
    )
    assert "Build succeeds" in str(active["questions"])
    assert "Build succeeds" not in str(p.task("release", AUTHOR))
    ref = r["version"]
    independent(p, ref, exposure="informed")
    reply = p.send(
        "answer",
        "release",
        AUTHOR,
        version=ref,
        challenge=ref,
        note="The goal is live",
        evidence="signed-source",
    )["position"]
    p.denied(
        "challenger",
        "resolve",
        "release",
        AUTHOR,
        version=ref,
        challenge=ref,
        reply=reply,
        reason="Close",
        evidence="same",
    )
    p.denied(
        "reply_changed",
        "resolve",
        "release",
        version=ref,
        challenge=ref,
        reply=ref,
        reason="Close",
        evidence="same",
    )
    p.send(
        "resolve",
        "release",
        version=ref,
        challenge=ref,
        reply=reply,
        reason="Keep original",
        evidence="source",
    )
    assert p.task("release")["status"] == "refresh"
    with p.store.open() as db:
        events = updates.history(View(p.store, db, LEAD), "release")["events"]
        assert [x["event"] for x in events][-3:] == ["investigate", "answer", "resolve"]


def test_protected_outcome_needs_exact_clock_and_fresh_second_view(
    project: Project,
) -> None:
    p = project
    version = plan_outcome(
        p,
        "delivery",
        metric={
            "name": "Serving",
            "unit": "seconds",
            "from": "dispatch",
            "to": "serving",
            "rule": "below",
            "target": 600,
        },
    )
    compare_sources(p, version)
    proposal: Doc = {
        "revision": "hash-1",
        "environment": "QA",
        "receipt": "release-23",
        "observed": "Serving",
        "next_reader": "browser-2",
    }
    clock_range: Doc = {
        "from": {
            "event": "dispatch",
            "at": "2026-01-03T08:00:00Z",
            "source": "run started",
        },
        "to": {
            "event": "serving",
            "at": "2026-01-03T09:10:00+01:00",
            "source": "last workload",
        },
        "spans": [
            {
                "name": "build",
                "from": "2026-01-03T08:00:00Z",
                "to": "2026-01-03T08:03:00Z",
                "source": "run",
            },
            {
                "name": "analysis",
                "from": "2026-01-03T08:01:00Z",
                "to": "2026-01-03T08:04:00Z",
                "source": "run",
            },
        ],
    }
    measure: Doc = {
        "version": version,
        "revision": "hash-1",
        "environment": "QA",
        "evidence": "run",
    }
    p.denied(
        "metric_boundary",
        "measure",
        "release",
        AUTHOR,
        **measure,
        timing=clock_range | {"from": clock_range["from"] | {"event": "build"}},
    )
    sample = p.send("measure", "release", AUTHOR, **measure, timing=clock_range)
    assert (
        sample["sample"]["covered_us"] == 240_000_000
        and sample["sample"]["unexplained_us"] == 360_000_000
    )
    assert not sample["sample"]["met"]
    p.denied(
        "missed_target",
        "submit",
        "release",
        AUTHOR,
        version=version,
        evidence="candidate",
        result="ok",
        measurement=sample["position"],
        outcome_proof=proposal,
    )
    p.denied(
        "proof_fields",
        "submit",
        "release",
        AUTHOR,
        version=version,
        evidence="unit-tests",
        result="offline",
    )
    clock_range["to"]["at"] = "2026-01-03T08:09:59.999999Z"
    latest = p.send("measure", "release", AUTHOR, **measure, timing=clock_range)
    assert latest["sample"]["met"]
    p.denied(
        "measure_first",
        "submit",
        "release",
        AUTHOR,
        version=version,
        evidence="review",
        result="ok",
        outcome_proof=proposal,
        measurement=sample["position"],
    )
    p.denied(
        "measurement_changed",
        "submit",
        "release",
        AUTHOR,
        version=version,
        evidence="review",
        result="ok",
        outcome_proof=proposal | {"environment": "other"},
        measurement=latest["position"],
    )
    submit = p.send(
        "submit",
        "release",
        AUTHOR,
        version=version,
        evidence="trace-3",
        result="Serving",
        measurement=latest["position"],
        outcome_proof=proposal,
    )["position"]
    with pytest.raises(HarnessError, match="team_informed"):
        verdict(p, version, submit, exposure="informed")
    p.send(
        "assign",
        "release",
        version=version,
        owner=AUTHOR,
        reviewer=NEXT,
        previous_reviewer=JUDGE,
    )
    verdict(p, version, submit, NEXT)
    assert p.task("release")["status"] == "verified"
    p.work("using", after=["release"])
    p.verify("using")
    question = p.send(
        "challenge",
        "release",
        AUTHOR,
        version=version,
        reason="Wrong environment",
        evidence="trace-4",
        reconsider="live check",
    )
    assert p.task("release")["status"] == "challenged"
    assert p.task("using")["status"] == "waiting"
    assert p.task("using")["version"] == question["version"]


def test_recurring_review_has_no_cleanup_effect_or_implicit_renewal(
    project: Project,
) -> None:
    p = project
    sentinel = p.root / "working"
    sentinel.write_bytes(b"untouched")
    p.denied(
        "cleanup_owner",
        "plan",
        "invalid",
        workflow="cleanup",
        owner=AUTHOR,
        source="manual",
        objective="Review",
        done_when="Checked",
    )
    version = plan_outcome(p, "cleanup", cadence_hours=2, due="2027-01-15T08:30:00Z")
    p.denied(
        "recurring_dependency",
        "work",
        "block",
        objective="Dependency",
        done_when="Review",
        after=["release"],
    )
    p.denied(
        "read_only",
        "correct",
        "release",
        version=version,
        reason="claims",
        claims=["edit"],
    )
    compare_sources(p, version)
    p.denied(
        "read_only",
        "prepare",
        "release",
        AUTHOR,
        version=version,
        action="remove",
        target="working",
    )
    with p.store.open() as db, pytest.raises(HarnessError, match="team_read_only"):
        View(p.store, db, AUTHOR).authorize("release", version)
    proof: Doc = {
        "revision": "tree",
        "producer": "old launcher",
        "inventory": "list-1",
        "callers": "inspect active and operator",
        "retention": "keep working trees",
        "next_action": "review parked copies",
        "total": 10,
        "keep": 4,
        "uncertain": 5,
        "candidates": 2,
    }
    p.denied(
        "inventory",
        "submit",
        "release",
        AUTHOR,
        version=version,
        evidence="list",
        result="Counted",
        outcome_proof=proof,
    )
    proof["total"] = 11
    submit = p.send(
        "submit",
        "release",
        AUTHOR,
        version=version,
        evidence="list-1",
        result="Counted",
        outcome_proof=proof,
    )["position"]
    verdict(p, version, submit)
    row = p.task("release")
    assert row["status"] == "scheduled" and row["due"] == "2027-01-15T10:30:00+00:00"
    last = row["last_pass"]
    p.denied("cycle", "renew", "release", version=version, last_pass=last)
    p.timer.set(START + 3 * 3600 * 10**9)
    assert p.task("release")["status"] == "cleanup_due" and p.task("release")["overdue"]
    assert p.board()["position"] == last
    op = p.send("renew", "release", version=version, last_pass=last, request="cycle-2")
    assert p.send(
        "renew", "release", version=version, last_pass=last, request="cycle-2"
    )["replayed"]
    assert op["version"] != version and p.task("release")["last_inventory"] == proof
    assert p.task("release")["status"] == "refresh"
    assert (
        list(p.root.iterdir()) == [sentinel] and sentinel.read_bytes() == b"untouched"
    )


def test_return_keeps_next_action_and_cannot_pass_as_verified(project: Project) -> None:
    p = project
    version = plan_outcome(p, "diagnosis")
    compare_sources(p, version)
    new = p.send(
        "return",
        "release",
        AUTHOR,
        version=version,
        evidence="trace",
        reason="Source only",
        next_action="Measure the full run",
    )["version"]
    assert (
        p.task("release")["status"] == "returned"
        and p.task("release")["next_action"] == "Measure the full run"
    )
    p.denied("incomplete", "release", "release", version=new)
    p.send("resume", "release", version=new, reason="Ready to measure")
    assert p.task("release")["status"] == "refresh"


def test_matching_interface_fields_and_joint_receipt(project: Project) -> None:
    p = project
    contract = {
        "configuration": "immutable revision",
        "owner": "active service",
        "workload": "deployment",
        "state": "observed",
    }
    pos = p.send(
        "topic",
        "shared",
        source="protocol-1",
        note="Shared protocol",
        version=0,
        origin="interface",
        contract=contract,
    )["position"]
    p.work("scheduler", needs=["shared"])
    p.work("recovery", needs=["shared"])
    p.work("unrelated")
    p.work("integration", after=["scheduler", "recovery"])
    for name in ("scheduler", "recovery"):
        version = engine.refresh(p.store, AUTHOR, name)["task"]["version"]
        p.denied(
            "interface_mismatch", "apply", name, AUTHOR, note="Agreed", version=version
        )
        for k in contract:
            p.denied(
                "interface_mismatch",
                "apply",
                name,
                AUTHOR,
                note="Agreed",
                version=version,
                interfaces={"shared": {**contract, k: "guessed"}},
            )
        p.send(
            "apply",
            name,
            AUTHOR,
            note="Checked producer",
            version=version,
            interfaces={"shared": contract},
        )
        p.denied(
            "integration",
            "submit",
            name,
            AUTHOR,
            version=version,
            result="agreed",
            evidence="talk",
        )
        p.denied(
            "integration",
            "submit",
            name,
            AUTHOR,
            version=version,
            result="agreed",
            evidence="talk",
            integration={"shared": {"version": pos + 1, "receipt": "test"}},
        )
        submission = p.send(
            "submit",
            name,
            AUTHOR,
            version=version,
            result="Live check",
            evidence="e-1",
            integration={"shared": {"version": pos, "receipt": "pair-1"}},
        )["position"]
        p.send(
            "assess",
            name,
            JUDGE,
            version=version,
            submission=submission,
            note="Tested",
            counterexample="Old worker",
            reconsider="Version changed",
        )
        p.send(
            "review",
            name,
            JUDGE,
            version=version,
            submission=submission,
            verdict="pass",
            reason="Checked",
        )
    p.verify("integration")
    p.verify("unrelated")
    p.denied(
        "protected",
        "topic",
        "shared",
        version=pos,
        note="Remove contract",
        source="proposal",
    )
    p.send(
        "topic",
        "shared",
        version=pos,
        note="Change",
        contract={**contract, "owner": "worker"},
        source="protocol-2",
    )
    assert [
        p.task(t)["status"]
        for t in ("scheduler", "recovery", "integration", "unrelated")
    ] == ["refresh", "refresh", "waiting", "verified"]
    p.denied(
        "constraint",
        "topic",
        "constraint",
        origin="constraint",
        note="Do a small patch",
        source="lead",
        version=0,
    )


def test_successor_accounts_for_live_work_and_dispute(project: Project) -> None:
    p = project
    version = plan_outcome(p, "delivery")
    compare_sources(p, version)
    effect = p.send(
        "prepare",
        "release",
        AUTHOR,
        version=version,
        action="deploy",
        target="approved",
    )["effect"]
    p.send("approve", "release", OWNER, version=version, effect=effect)
    p.send("begin", "release", AUTHOR, version=version, effect=effect)
    ask = p.send(
        "challenge",
        "release",
        AUTHOR,
        version=version,
        reason="Wrong consumer",
        evidence="read-1",
        reconsider="Read again",
    )["position"]
    p.send("settings", who=OWNER, position=ask, successor=NEXT)
    p.timer.set(START + 86400 * 10**9)
    view = engine.handover(p.store, NEXT)
    assert view["state"] == "transfer_due"
    assert view["transfer"]["account_for"][0]["jobs"] == [effect]
    assert view["transfer"]["account_for"][0]["questions"] == [ask]
    p.denied("account_first", "accept", who=NEXT, position=view["position"])
    review: Doc = {
        "position": view["position"],
        "note": "Observe the same job",
        "counterexample": "Check the consumer",
    }
    p.denied("changed", "accept", who=NEXT, cut="0" * 64, **review)
    assert (
        p.send("accept", who=NEXT, cut=view["transfer"]["cut"], **review)["generation"]
        == 2
    )
    assert p.task("release", NEXT)["job_ids"] == [effect]
    p.send(
        "finish",
        "release",
        NEXT,
        generation=2,
        effect=effect,
        outcome="complete",
        receipt="job-1",
    )
    assert p.task("release", NEXT)["status"] == "challenged"
    # This former lead held no other assignment, so membership expires first.
    p.denied(
        "not_assigned",
        "work",
        "late",
        generation=2,
        objective="Repeat",
        done_when="Complete",
    )


def test_linked_outcome_and_contributor_receive_different_context(
    project: Project,
) -> None:
    from harness_core.coordination import attention, intake

    p = project
    metric = {
        "name": "Wall time",
        "unit": "seconds",
        "rule": "below",
        "from": "push",
        "to": "serving",
        "target": 600,
    }
    version = plan_outcome(p, "delivery", metric=metric)
    compare_sources(p, version)
    p.send(
        "progress",
        "release",
        AUTHOR,
        version=version,
        note="Do a small patch",
        stage="tested",
        revision="r1",
        evidence="unit proof",
    )
    body: Doc = {
        "parent": "release",
        "objective": "Find the critical path",
        "done_when": "Baseline checked",
        "owner": NEXT,
        "workflow": "diagnosis",
        "reviewer": JUDGE,
        "generation": 1,
    }
    separate = intake.route(
        p.store,
        LEAD,
        body | {"intent": "new", "id": "independent", "request": "separate"},
    )
    assert (
        p.task("release")["version"] == version and not p.task("independent")["needs"]
    )
    picked = intake.route(
        p.store,
        LEAD,
        body | {"intent": "slice", "id": "inspect", "request": "timeline"},
    )
    assert p.task("release")["waiting"] == ["inspect"]
    slice_record = p.task("inspect", NEXT)
    assert slice_record["needs"][0]["goal"]["metric"] == metric
    assert "small patch" not in str(slice_record)
    p.denied(
        "topic_reserved",
        "topic",
        "goal.release",
        version=version,
        note="New goal",
        source="lead",
    )
    with p.store.open() as db:
        v = View(p.store, db, NEXT)
        before = attention.impact(v, "goal.release", "", 25)
        assert [row["id"] for row in before["consumers"]] == ["inspect"]
        assert not before["consumers"][0]["applied"]
        with pytest.raises(HarnessError):
            v.one("release")
    p.send(
        "correct",
        "release",
        OWNER,
        version=picked["version"],
        done_when="Include the worker too",
        reason="Owner correction",
    )
    b = p.task("inspect", NEXT)
    assert (
        b["version"] != slice_record["version"]
        and b["needs"][0]["goal"]["done_when"] == "Include the worker too"
    )
    assert p.task("independent")["version"] == separate["version"]
    held = p.send(
        "pause", "release", version=b["version"], reason="Requires confirmation"
    )
    assert p.task("inspect")["status"] == "goal_held"
    p.send("resume", "release", version=held["version"], reason="Continue")
    assert p.task("inspect")["status"] == "refresh"
    with p.store.open() as db:
        affected = updates.changes(View(p.store, db, NEXT), picked["position"])[
            "events"
        ]
        assert {e["subject"] for e in affected} == {"inspect"}
        assert all(e["event"] == "dependency_changed" for e in affected)
    p.denied(
        "cycle",
        "plan",
        "own",
        parent="release",
        after=["release"],
        contributes=True,
        owner=AUTHOR,
        objective="Cycle",
        done_when="Illegal",
        workflow="change",
        source="request-3",
    )


def test_clock_changed_without_ticket_event_and_scoped_pagination(
    project: Project,
) -> None:
    from harness_core.coordination import attention

    p = project
    stamp = "2027-01-15T10:00:00Z"
    p.work("all-done", due=stamp)
    p.verify("all-done")
    p.work("next", due=stamp)
    p.work("other", owner=NEXT, due=stamp)
    p.work("undated")
    now = p.board()["position"]
    p.timer.set(START + 3600 * 10**9)
    with p.store.open() as db:
        v = View(p.store, db, AUTHOR)
        assert attention.crossings(v, START // 10**9) == (False, True)
        page = attention.deadlines(v, "", 1, now)
        assert page["alerts"] and not page["next"] and page["examined"] == 1
        late = page
        assert [a["id"] for a in late["alerts"]] == ["next"] and not late["next"]
        assert "due_soon" in late["alerts"][0]["attention"]
        assert "other" not in str(attention.catch_up(v, 0, 50)["work"])
        assert [
            a["id"]
            for a in attention.deadlines(View(p.store, db, NEXT), "", 10)["alerts"]
        ] == ["other"]
    p.timer.set(START + 7201 * 10**9)
    with p.store.open() as db:
        v = View(p.store, db, LEAD)
        assert attention.crossings(v, START // 10**9 + 3600) == (True, False)
        alerts = attention.deadlines(v, "", 25, now)["alerts"]
        assert len(alerts) == 2 and all(r["escalate_to"] == LEAD for r in alerts)
    p.send("pause", "next", version=p.task("next")["version"], reason="Investigate")
    with p.store.open() as db, pytest.raises(HarnessError, match="team_changed"):
        attention.catch_up(View(p.store, db, LEAD), 0, 1, now)


def test_journey_requires_denial_and_persisted_next_reader_evidence(
    project: Project,
) -> None:
    from harness_core.coordination import workflows

    p = project
    version = plan_outcome(p, "journey")
    compare_sources(p, version)
    proof: Doc = dict.fromkeys(workflows.PROOFS["journey"], "record")
    profile: Doc = dict.fromkeys(workflows.JOURNEY_SCORES, 0)
    proof.update(before=profile, after=profile | {"actions": 3})
    for key in (
        "persona",
        "persisted",
        "denial",
        "failure",
        "next_reader",
        "retry",
        "after",
    ):
        p.denied(
            "proof_fields",
            "submit",
            "release",
            AUTHOR,
            version=version,
            evidence="demo",
            result="Preview",
            outcome_proof={k: v for k, v in proof.items() if k != key},
        )
    p.send(
        "submit",
        "release",
        AUTHOR,
        version=version,
        evidence="receipt",
        result="Checked",
        outcome_proof=proof,
    )
    assert p.task("release")["status"] == "review"
    assert p.task("release", JUDGE)["outcome_proof"] is None


def test_role_duty_survives_transfer_and_requires_a_new_assessment(
    project: Project,
) -> None:
    p = project
    version = p.send(
        "plan",
        "inventory",
        owner="lead",
        reviewer=NEXT,
        source="owner-1",
        workflow="cleanup",
        cadence_hours=24,
        due="2027-01-16",
        objective="Review old copies",
        done_when="Every item classified",
    )["version"]
    engine.refresh(p.store, LEAD, "inventory")
    p.send(
        "investigate",
        "inventory",
        LEAD,
        version=version,
        exposure="informed",
        note="Checking old copies",
        evidence="run-1",
        counterexample="Operator use",
        reconsider="Find a caller",
        trace={"producer": "temporary kit", "consumer": "operator", "test": "lookup"},
    )
    p.send("settings", who=OWNER, position=p.board()["position"], successor=NEXT)
    p.timer.set(START + 86400 * 10**9)
    before = engine.handover(p.store, NEXT)
    p.send(
        "accept",
        who=NEXT,
        position=before["position"],
        cut=before["transfer"]["cut"],
        note="Inspect copies",
        counterexample="Current process",
    )
    duty = p.task("inventory", NEXT)
    assert (
        duty["owner"] == NEXT
        and not duty["reviewer"]
        and duty["lead_duty"]
        and duty["read_only"]
    )
    assert engine.refresh(p.store, NEXT, "inventory")["task"]["status"] == "investigate"
    assert p.board(NEXT)["health"]["cleanup_responsibilities"] == 1


def test_v2_read_no_upgrade_and_atomic_v3_adoption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core.coordination import store as state

    with monkeypatch.context() as legacy:
        legacy.setattr(state, "_upgrade", getattr(state, "_upgrade_v2"))
        p = Project(tmp_path)
    assert p.board()["tasks"] == []
    with p.store.open() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
    p.denied(
        "cleanup_owner",
        "plan",
        "invalid",
        workflow="cleanup",
        source="test",
        owner="lead",
        objective="Review",
        done_when="All classified",
    )
    with p.store.open() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        assert not db.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='mandates'"
        ).fetchall()
    plan_outcome(p)
    with p.store.open() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == state.SCHEMA
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def test_resolution_is_evidence_bound_across_peer_and_lead_change(
    project: Project,
) -> None:
    from harness_core.coordination import intake

    p = project
    version = plan_outcome(p)
    with pytest.raises(HarnessError, match="team_lead_only"):
        intake.route(
            p.store,
            AUTHOR,
            dict(
                intent="correction",
                generation=1,
                request="correction",
                id="release",
                version=version,
                reason="shortcut",
                done_when="skip",
            ),
        )
    first = p.send(
        "challenge",
        "release",
        version=version,
        reason="Missing reader",
        evidence="probe-1",
        reconsider="Both readers",
    )
    second = p.send(
        "challenge",
        "release",
        AUTHOR,
        version=first["version"],
        reason="Earlier failure",
        evidence="probe-2",
        reconsider="retry check",
    )
    assert second["version"] == first["version"]
    assert p.task("release", AUTHOR)["questions"][1]["evidence"] == "probe-2"
    assert "probe-1" not in str(p.task("release", JUDGE))
    v = second["version"]
    p.send(
        "examine",
        "release",
        JUDGE,
        version=v,
        exposure="fresh",
        note="Timing is inconsistent",
        evidence="trace-1",
        counterexample="Wrong environment",
        reconsider="New timestamps",
    )
    assert "probe-1" in str(p.task("release", JUDGE))
    answer = p.send(
        "answer",
        "release",
        JUDGE,
        version=v,
        challenge=v,
        note="Reader agrees",
        evidence="run-1",
    )["position"]
    other = p.send(
        "answer",
        "release",
        JUDGE,
        version=v,
        challenge=second["position"],
        note="Replay clean",
        evidence="run-2",
    )["position"]
    p.send(
        "resolve",
        "release",
        AUTHOR,
        version=v,
        challenge=second["position"],
        reply=other,
        reason="Validated",
        evidence="run-2",
    )
    assert len(p.task("release")["questions"]) == 1
    p.send("settings", who=OWNER, position=p.board()["position"], successor=NEXT)
    p.timer.set(START + 86400 * 10**9)
    before = engine.handover(p.store, NEXT)
    p.send(
        "accept",
        who=NEXT,
        position=before["position"],
        cut=before["transfer"]["cut"],
        note="Check trace",
        counterexample="Old deployment",
    )
    assert p.task("release", NEXT)["questions"][0]["former"]
    p.send(
        "resolve",
        "release",
        NEXT,
        generation=2,
        version=v,
        challenge=v,
        reply=answer,
        reason="Evidence accepted",
        evidence="run-1",
    )
    assert not p.task("release", NEXT)["questions"]


def test_progress_does_not_invalidate_protected_transfer(project: Project) -> None:
    p = project
    version = plan_outcome(p)
    compare_sources(p, version)
    p.send("settings", who=OWNER, position=p.board()["position"], successor=NEXT)
    p.timer.set(START + 86400 * 10**9)
    view = engine.handover(p.store, NEXT)
    p.send(
        "progress",
        "release",
        AUTHOR,
        version=version,
        note="Checking the last workload",
    )
    accepted = p.send(
        "accept",
        who=NEXT,
        position=view["position"],
        cut=view["transfer"]["cut"],
        note="Follow the job",
        counterexample="Postponed check",
    )
    assert (
        accepted["progress_since"] == view["position"] and accepted["generation"] == 2
    )
    assert p.task("release", NEXT)["note"] == "Checking the last workload"


def passed_chain(p: Project) -> int:
    version = p.send("topic", "shape", version=0, note="first", source="report")[
        "version"
    ]
    p.work("base", needs=["shape"], due="2027-01-15T08:30:00Z")
    p.work("next", after=["base"], owner=NEXT, due="2027-01-15T08:30:00Z")
    p.work("other")
    p.verify("base")
    p.verify("next", NEXT)
    p.verify("other")
    return version


def test_reopened_work_agrees_across_readers(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import handoff, radar
    from harness_core.coordination import attention, focus

    p = project
    monkeypatch.setenv("T3CODE_THREAD_ID", "alpha")
    actor = radar.current_actor()

    def check(expected: dict[str, str]) -> None:
        ids = list(expected)
        board = p.board(complete=True, active=True)
        assert {r["id"]: r["status"] for r in board["tasks"]} == expected
        assert p.board()["health"]["open"] == len(ids)
        report = engine.handover(p.store, LEAD)
        assert [x["task"] for x in report["transfer"]["account_for"]] == ids
        with p.store.open() as db:
            reviewer = View(p.store, db, JUDGE)
            assert {
                r["id"] for r in attention.assignments(reviewer)["assignments"]
            } == set(ids)
            assert [
                r["id"] for r in attention.deadlines(reviewer, "", 10)["alerts"]
            ] == ids
        text, snapshot = radar.build_brief(p.store.config, p.root)
        state = handoff.collect_state(p.store.config, p.root, actor, full=False)
        assert "team" not in state["unavailable"]
        assert (snapshot["team"]["open_tasks"], [r["id"] for r in state["tasks"]]) == (
            len(ids),
            ["team:" + name for name in ids],
        )
        assert f"({len(ids)} open," in text

    version = passed_chain(p)
    check({})
    edit: Doc = dict(version=version, note="second", source="report", request="revise")
    changed = p.send("topic", "shape", **edit)["position"]
    reopened = {"base": "refresh", "next": "waiting"}
    check(reopened)
    assert p.send("topic", "shape", **edit)["replayed"]
    p.store = Store(p.store.config, p.root, timer=p.timer)
    assert [r["id"] for r in p.board(AUTHOR, active=True)["tasks"]] == ["base"]
    assert [r["id"] for r in p.board(NEXT, active=True)["tasks"]] == ["next"]
    assert {r["version"] for r in p.board(active=True)["tasks"]} == {changed}
    p.send("topic", "unrelated", version=0, note="extra", source="report")
    p.send("topic", "shape", version=changed, note="third", source="report")
    check(reopened)
    with p.store.open(write=True) as db:
        assert db.execute("SELECT sum(settled) FROM tasks").fetchone()[0] == 3
        focus.reconcile(db)
    check(reopened)
    p.verify("base")
    check({"next": "refresh"})
    p.verify("next", NEXT)
    check({})
    p.send("pause", "next", version=p.task("next")["version"], reason="Hold")
    check({"next": "paused"})
    p.send("cancel", "next", version=p.task("next")["version"], reason="Done")
    check({})


@pytest.mark.parametrize(
    ("stage", "expected"),
    [
        ("empty", False),
        ("unreported", True),
        ("reported", False),
        ("stale_report", True),
        ("review", True),
        ("verified", False),
        ("stale_pass", True),
        ("paused", False),
        ("recurring", False),
    ],
)
def test_lead_workload_and_retention(
    project: Project, stage: str, expected: bool
) -> None:
    from unittest.mock import patch

    from harness_core.coordination import threads

    p = project
    if stage == "recurring":
        p.send(
            "plan",
            "duty",
            workflow="cleanup",
            owner="lead",
            reviewer=JUDGE,
            cadence_hours=2,
            due="2027-01-15T08:30:00Z",
            source="manual",
            objective="Review",
            done_when="Checked",
        )
    elif stage != "empty":
        own_report = stage in ("reported", "stale_report")
        if own_report:
            p.send("settings", who=OWNER, position=1, review=False)
        version = p.send("topic", "shape", version=0, note="first", source="report")[
            "version"
        ]
        if own_report:
            # A self-report doesn't subscribe. A separate independent result
            # watches this edition, which the same edit will retire.
            p.work("watch", needs=["shape"])
            p.verify("watch")
        p.work(
            "base", needs=["shape"], owner=LEAD, reviewer=None if own_report else JUDGE
        )
        if own_report or stage == "review":
            p.submit("base", p.apply("base", LEAD), LEAD)
            assert p.task("base")["status"] == ("reported" if own_report else "review")
            assert [r["id"] for r in p.board(active=True)["tasks"]] == ["base"]
        if stage in ("verified", "stale_pass"):
            p.verify("base", LEAD)
        if stage in ("stale_report", "stale_pass"):
            p.send("topic", "shape", version=version, note="second", source="report")
            assert p.task("base")["status"] == "refresh"
        if stage == "paused":
            p.send("pause", "base", version=p.task("base")["version"], reason="Hold")
    with p.store.open() as db, patch.object(threads, "enabled", return_value=True):
        lead = engine.Change(p.store, db, LEAD)
        assert threads.busy(lead) is expected
        if expected:
            with pytest.raises(HarnessError, match="team_split_first"):
                lead.retention({}, LEAD)
        else:
            lead.retention({}, LEAD)


def test_reopen_only_the_affected_verified_results(project: Project) -> None:
    from harness_core.coordination import attention

    p = project
    p.send("topic", "fact", version=0, note="first", source="report")
    for title, needs, after in [
        ("upstream", ["fact"], []),
        ("dependent", [], ["upstream"]),
        ("next", [], ["dependent"]),
        ("unrelated", [], []),
    ]:
        p.work(title, needs=needs, after=after, due="2027-01-15T08:30:00Z")
        p.verify(title)

    def queue() -> set[str]:
        with p.store.open() as db:
            v = View(p.store, db, LEAD)
            ids = {r["id"] for r in attention.catch_up(v, 0, 20)["work"]}
            assert ids == {r["id"] for r in attention.deadlines(v, "", 20)["alerts"]}
            assert ids == {
                r["id"] for r in v.board(complete=True, active=True)["tasks"]
            }
            return ids

    assert not queue()
    with p.store.open() as db:
        assert not any(
            attention.crossings(View(p.store, db, LEAD), START // 10**9 - 3600)
        )
    p.send("topic", "fact", version=2, note="correction", source="run-4")
    assert queue() == {"upstream", "dependent", "next"}
    p.verify("upstream")
    assert queue() == {"dependent", "next"}
    p.verify("dependent")
    assert queue() == {"next"}
    p.verify("next")
    assert not queue()
    with p.store.open() as db:
        assert not db.execute("SELECT 1 FROM invalidated").fetchall()
    assert len(p.board()["tasks"]) == 4
    p.send("pause", "upstream", version=p.task("upstream")["version"], reason="Hold")
    assert queue() == {"upstream", "dependent", "next"}


def test_read_only_cleanup_cadence_keeps_one_current_deadline(project: Project) -> None:
    p = project
    version = plan_outcome(p, "cleanup", cadence_hours=2, due="2027-01-15T08:30:00Z")
    compare_sources(p, version)
    record: Doc = {
        "revision": "tree",
        "producer": "script",
        "inventory": "list",
        "callers": "none",
        "retention": "hold",
        "next_action": "review",
        "total": 1,
        "keep": 1,
        "uncertain": 0,
        "candidates": 0,
    }
    submit = p.send(
        "submit",
        "release",
        AUTHOR,
        version=version,
        evidence="list",
        result="Counted",
        outcome_proof=record,
    )["position"]
    verdict(p, version, submit)
    assigned = p.send("assign", "release", version=version, owner=NEXT, reviewer=JUDGE)
    assert p.task("release")["status"] == "scheduled"
    corrected = p.send(
        "correct",
        "release",
        OWNER,
        version=assigned["version"],
        reason="next window",
        due="2027-01-15T09:30:00Z",
    )
    assert p.task("release")["due"] == "2027-01-15T09:30:00+00:00"
    p.timer.set(START + 7200 * 10**9)
    assert p.task("release")["status"] == "cleanup_due"
    p.send(
        "renew",
        "release",
        NEXT,
        version=corrected["version"],
        last_pass=p.task("release")["last_pass"],
    )
    assert all(
        p.task("release")[k] is None
        for k in (
            "assessment_evidence",
            "review_stance",
            "review_evidence",
            "review_exposure",
        )
    )


def test_self_report_cannot_satisfy_an_independent_prerequisite(
    project: Project,
) -> None:
    p = project
    p.send("settings", who=OWNER, position=1, review=False)
    p.work("check", reviewer=None)
    p.work("outcome", after=["check"])
    version = p.apply("check")
    report = p.submit("check", version)
    assert (
        p.task("check")["status"] == "reported"
        and p.task("outcome")["status"] == "waiting"
    )
    p.send("assign", "check", version=version, owner=AUTHOR, reviewer=JUDGE)
    assert (
        p.task("check")["status"] == "review" and p.task("check")["submitted"] == report
    )
    p.send(
        "assess",
        "check",
        JUDGE,
        version=version,
        submission=report,
        note="Checked",
        counterexample="Other build",
        reconsider="Source",
    )
    p.send(
        "review",
        "check",
        JUDGE,
        version=version,
        submission=report,
        verdict="pass",
        reason="Checked",
    )
    assert p.task("outcome")["status"] == "refresh"


def transfer_to(p: Project, incoming: str) -> int:
    p.send("settings", who=OWNER, position=p.board()["position"], successor=incoming)
    p.timer.set(START + 86400 * 10**9)
    view = engine.handover(p.store, incoming)
    return p.send(
        "accept",
        who=incoming,
        position=view["position"],
        cut=view["transfer"]["cut"],
        note="Check live workload",
        counterexample="Old worker",
    )["position"]


def test_transferred_inventory_never_accepts_a_prior_attempt(project: Project) -> None:
    p = project
    v = p.send(
        "plan",
        "inventory",
        owner="lead",
        reviewer=JUDGE,
        source="r1",
        workflow="cleanup",
        cadence_hours=24,
        due="2027-01-16",
        objective="Review historical kits",
        done_when="Account for all copies",
    )["version"]
    engine.refresh(p.store, LEAD, "inventory")
    p.send(
        "investigate",
        "inventory",
        LEAD,
        version=v,
        exposure="informed",
        note="Shared path",
        evidence="r1",
        counterexample="Local work",
        reconsider="Process check",
        trace={"producer": "builder", "consumer": "test", "test": "scan"},
    )
    p.send(
        "apply",
        "inventory",
        LEAD,
        version=v,
        stance="retain",
        evidence="r1",
        note="Verified",
    )
    receipt: Doc = {
        "revision": "kit-1",
        "producer": "script",
        "inventory": "list",
        "callers": "none",
        "retention": "hold",
        "next_action": "review",
        "total": 1,
        "keep": 1,
        "uncertain": 0,
        "candidates": 0,
    }
    proposal = p.send(
        "submit",
        "inventory",
        LEAD,
        version=v,
        evidence="r1",
        result="Counted",
        outcome_proof=receipt,
    )["position"]
    seq = transfer_to(p, NEXT)
    inherited = p.task("inventory", NEXT)
    assert (
        inherited["version"] == seq
        and inherited["status"] == "refresh"
        and not inherited["current_proof"]
    )
    p.denied(
        "stale",
        "assess",
        "inventory",
        JUDGE,
        generation=2,
        version=v,
        submission=proposal,
        exposure="fresh",
        evidence="r1",
        note="Approved",
        counterexample="unconfirmed",
        reconsider="old",
    )
    with p.store.open() as db:
        events = updates.history(View(p.store, db, OWNER, operator=True), "inventory")[
            "events"
        ]
        assert [e["event"] for e in events] == [
            "plan",
            "investigate",
            "apply",
            "submit",
        ]


def test_former_lead_challenge_cannot_be_inherited_by_its_subject(
    project: Project,
) -> None:
    p = project
    v = plan_outcome(p)
    q = p.send(
        "challenge",
        "release",
        version=v,
        reason="Missing proof",
        evidence="r1",
        reconsider="r2",
    )["position"]
    p.send(
        "examine",
        "release",
        JUDGE,
        version=q,
        note="Assessment",
        exposure="fresh",
        evidence="r2",
        reconsider="r3",
        counterexample="Old",
    )
    a = p.send(
        "answer", "release", JUDGE, version=q, challenge=q, note="Checks", evidence="r3"
    )["position"]
    transfer_to(p, AUTHOR)
    p.denied(
        "challenger",
        "resolve",
        "release",
        AUTHOR,
        generation=2,
        version=q,
        challenge=q,
        reply=a,
        reason="Accept",
        evidence="r3",
    )
    p.send(
        "resolve",
        "release",
        OWNER,
        generation=2,
        version=q,
        challenge=q,
        reply=a,
        reason="Checked",
        evidence="r4",
    )


def test_second_objection_needs_its_own_first_read(project: Project) -> None:
    p = project
    v = plan_outcome(p)
    q = p.send(
        "challenge",
        "release",
        version=v,
        reason="First",
        evidence="r1",
        reconsider="r2",
    )["position"]
    independent(p, q)
    p.send(
        "examine",
        "release",
        JUDGE,
        version=q,
        note="First",
        exposure="fresh",
        evidence="r2",
        reconsider="r3",
        counterexample="Old",
    )
    q2 = p.send(
        "challenge",
        "release",
        version=q,
        reason="Second",
        evidence="r3",
        reconsider="r4",
    )["position"]
    assert not p.task("release", JUDGE)["examined"]
    assert not p.task("release", AUTHOR)["investigated"]
    p.denied(
        "assess_first",
        "answer",
        "release",
        JUDGE,
        version=q,
        challenge=q2,
        note="Too early",
        evidence="r3",
    )
    p.send(
        "examine",
        "release",
        JUDGE,
        version=q,
        note="Another check",
        exposure="informed",
        evidence="r3",
        reconsider="r4",
        counterexample="Old",
    )
    p.send(
        "answer",
        "release",
        JUDGE,
        version=q,
        challenge=q2,
        note="Second",
        evidence="r3",
    )


@pytest.mark.parametrize("route", ["challenger", "nominee", "examined"])
def test_known_prior_input_cannot_be_declared_fresh(
    project: Project, route: str
) -> None:
    p = project
    v = plan_outcome(p)
    if route == "nominee":
        p.send("settings", who=OWNER, position=p.board()["position"], successor=JUDGE)
        p.send("settings", who=OWNER, position=p.board()["position"], successor=None)
    else:
        q = p.send(
            "challenge",
            "release",
            JUDGE,
            version=v,
            reason="Mismatch",
            evidence="r1",
            reconsider="check",
        )["position"]
        if route == "examined":
            p.send(
                "examine",
                "release",
                AUTHOR,
                version=q,
                exposure="fresh",
                note="First",
                evidence="r2",
                counterexample="wrong",
                reconsider="r3",
            )
            with pytest.raises(HarnessError, match="team_informed"):
                independent(p, q)
            return
        a = p.send(
            "answer",
            "release",
            LEAD,
            version=q,
            challenge=q,
            note="Checked",
            evidence="visible",
        )["position"]
        assert "visible" in str(p.task("release", JUDGE))
        v = p.send(
            "resolve",
            "release",
            JUDGE,
            version=q,
            challenge=q,
            reply=a,
            reason="Accept",
            evidence="r3",
        )["version"]
    compare_sources(p, v)
    submitted = p.send(
        "submit",
        "release",
        AUTHOR,
        version=v,
        result="Observed",
        evidence="record",
        outcome_proof={
            "revision": "r1",
            "regression": "checked",
            "observed": "ok",
            "next_reader": "other",
        },
    )["position"]
    p.denied(
        "informed",
        "assess",
        "release",
        JUDGE,
        version=v,
        submission=submitted,
        note="claim",
        exposure="fresh",
        evidence="r1",
        counterexample="delay",
        reconsider="retry",
    )


def test_contributor_cannot_remove_an_open_challenger_or_vote_after_nomination(
    project: Project,
) -> None:
    p = project
    v = plan_outcome(p)
    q = p.send(
        "challenge",
        "release",
        JUDGE,
        version=v,
        reason="Mismatch",
        evidence="probe",
        reconsider="Measure",
    )["position"]
    p.denied(
        "unresolved",
        "assign",
        "release",
        version=q,
        owner=AUTHOR,
        previous_reviewer=JUDGE,
        reviewer=NEXT,
    )
    assert p.task("release")["reviewer"] == JUDGE
    answer = p.send(
        "answer",
        "release",
        version=q,
        challenge=q,
        note="Reader verified",
        evidence="probe-2",
    )["position"]
    new = p.send(
        "resolve",
        "release",
        JUDGE,
        version=q,
        challenge=q,
        reply=answer,
        reason="Reproduced",
        evidence="probe-3",
    )["version"]
    p.send(
        "assign",
        "release",
        version=new,
        owner=AUTHOR,
        previous_reviewer=JUDGE,
        reviewer=NEXT,
    )
    compare_sources(p, new)
    submitted = p.send(
        "submit",
        "release",
        AUTHOR,
        version=new,
        result="Observed",
        evidence="record",
        outcome_proof={
            "revision": "r1",
            "regression": "checked",
            "observed": "ok",
            "next_reader": "other",
        },
    )["position"]
    p.send(
        "assess",
        "release",
        NEXT,
        version=new,
        submission=submitted,
        note="Verified",
        exposure="fresh",
        evidence="r1",
        counterexample="delay",
        reconsider="retry",
    )
    p.send("settings", who=OWNER, position=p.board()["position"], successor=NEXT)
    p.denied(
        "informed",
        "review",
        "release",
        NEXT,
        version=new,
        submission=submitted,
        stance="retain",
        evidence="record",
        reason="Checked",
        verdict="pass",
    )


def test_scheduled_duty_keeps_cadence_but_replaces_conflicted_reviewer(
    project: Project,
) -> None:
    p = project
    p.send(
        "topic",
        "idea",
        version=0,
        origin="proposal",
        source="lead",
        note="consider retiring",
    )
    v = p.send(
        "plan",
        "release",
        owner="lead",
        reviewer=NEXT,
        source="r1",
        workflow="cleanup",
        cadence_hours=24,
        due="2027-01-16",
        objective="Review historical kits",
        done_when="Account for all copies",
        needs=["idea"],
    )["version"]
    engine.refresh(p.store, LEAD, "release")
    p.send(
        "investigate",
        "release",
        LEAD,
        version=v,
        exposure="informed",
        note="Shared path",
        evidence="r1",
        counterexample="Local work",
        reconsider="Process check",
        trace={"producer": "builder", "consumer": "test", "test": "scan"},
    )
    p.send(
        "apply",
        "release",
        LEAD,
        version=v,
        stance="retain",
        evidence="r1",
        note="Verified",
    )
    receipt: Doc = {
        "revision": "kit-1",
        "producer": "script",
        "inventory": "list",
        "callers": "none",
        "retention": "hold",
        "next_action": "review",
        "total": 1,
        "keep": 1,
        "uncertain": 0,
        "candidates": 0,
    }
    proposal = p.send(
        "submit",
        "release",
        LEAD,
        version=v,
        evidence="r1",
        result="Counted",
        outcome_proof=receipt,
    )["position"]
    verdict(p, v, proposal, NEXT)
    previous_due = p.task("release")["due"]
    seq = transfer_to(p, NEXT)
    t = p.task("release", NEXT)
    assert (
        t["version"] == seq and t["status"] == "reassign" and t["next_due"] is not None
    )
    assert (
        t["due"] == previous_due
        and t["last_inventory"] == receipt
        and not t["current_proof"]
    )
    with p.store.open() as db:
        assert (
            updates.topic(View(p.store, db, NEXT), "idea")["note"]
            == "consider retiring"
        )
    p.send(
        "assign", "release", NEXT, generation=2, version=seq, owner=NEXT, reviewer=JUDGE
    )
    assert p.task("release", NEXT)["status"] == "scheduled"


def test_reviewer_change_updates_reopened_page_visibility(project: Project) -> None:
    from harness_core.coordination import attention

    p = project
    p.send("topic", "shared", source="a", note="one", version=0)
    stamp = p.work("one", needs=["shared"])
    p.verify("one")
    p.send(
        "assign",
        "one",
        version=stamp,
        owner=AUTHOR,
        previous_reviewer=JUDGE,
        reviewer=NEXT,
    )
    p.send("topic", "shared", version=2, source="b", note="two")
    with p.store.open() as db:
        assert [
            x["id"] for x in attention.catch_up(View(p.store, db, NEXT), 0, 20)["work"]
        ] == ["one"]
        assert not db.execute(
            "SELECT 1 FROM watched WHERE reviewer=?", (JUDGE,)
        ).fetchall()


def test_return_author_can_resume_without_disclosing_a_review_draft(
    project: Project,
) -> None:
    from harness_core.coordination import attention

    p = project
    version = plan_outcome(p, "journey")
    p.send(
        "return",
        "release",
        AUTHOR,
        version=version,
        reason="Preview only",
        evidence="saved-1",
        next_action="Verify on reload",
    )
    author = p.task("release", AUTHOR)
    assert (author["hold"], author["next_action"], author["returned_evidence"]) == (
        "Preview only",
        "Verify on reload",
        "saved-1",
    )
    with p.store.open() as db:
        item = attention.catch_up(View(p.store, db, AUTHOR), 0, 1)["work"][0]
        assert item["next"] == "Verify on reload" and item["evidence"] == "saved-1"
    for hidden in ("Preview only", "saved-1", "Verify on reload"):
        assert hidden not in str(p.task("release", JUDGE))
    assert p.task("release", LEAD)["next_action"] == "Verify on reload"
