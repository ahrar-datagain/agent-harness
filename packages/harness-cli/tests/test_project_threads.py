"""Exercise an active lead, concurrent starts, independent workers and lost receipts."""

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from harness_cli import main, team_hooks
from harness_core import catalog, files, paths
from harness_core.coordination import (
    commands,
    delivery,
    engine,
    intake,
    threads,
    updates,
)
from harness_core.coordination.store import Doc, Store, actor_for_thread, digest
from harness_core.coordination.view import View
from harness_core.errors import HarnessError
from harness_guardd import team_gate

from .test_team import folder as folder

LEAD = actor_for_thread("alpha")
OTHER = actor_for_thread("other")


class Host:
    def __init__(self, path: Path):
        self.store = Store(paths.resolve(), path)
        commands.initialize(self.store, LEAD, name="Inventory", host_project="active")
        self.protocol = team_hooks.plan(self.store.config, path, [], "guard", "summary")
        self.instance = self.protocol["instance"]
        self.origins: dict[str, Doc] = {}
        self.observed: dict[str, str] = {LEAD: "running"}
        self.calls: list[Doc] = []
        self._counter = 0
        self.enable()
        self.plan("release", parent=None, owner="self")

    def enable(self) -> None:
        path = delivery.team_binding(self.store)
        self.store.config.ensure_config_dir(path.parent)
        files.update_state(
            path,
            lambda _: {
                "projectThreads": self.instance,
                "projectId": "active",
                "workspace": str(self.store.root),
                "protocol": "team-v1",
            },
        )

    def inspect(self, data: Doc) -> Doc:
        assert data["inspect"] is True and data["projectId"] == "active"
        self.calls.append(data)
        if data["purpose"] == "roster":
            return {
                "states": {
                    x: self.observed[x] for x in data["actors"] if x in self.observed
                }
            }
        identity = actor_for_thread(data["threadId"])
        return {
            "projectId": "active",
            "actor": identity,
            "run": digest(["running", identity]),
            "provider": "native",
            "model": "standard",
            **self.origins.get(data["threadId"], {}),
        }

    def send(self, op: str, *, operator: bool = False, **fields: Any) -> Doc:
        self._counter += 1
        doc = {
            "generation": 1,
            "request": f"command-{self._counter}",
            "op": op,
            **fields,
        }
        return engine.execute(
            self.store, OTHER if operator else LEAD, doc, operator=operator
        )

    def plan(self, name: str, **fields: Any) -> tuple[str, int]:
        doc: Doc = {
            "parent": "release",
            "source": "owner-1",
            "objective": "Investigate original complaint",
            "done_when": "Observed from the user screen",
            "workflow": "diagnosis",
            **fields,
        }
        if doc["parent"] is None:
            del doc["parent"]
        return name, self.send("plan", id=name, **doc)["version"]

    def setup_pair(self) -> list[tuple[str, int]]:
        return [
            self.plan("source"),
            self.plan("tests", workflow="change", claims=["gate.tests"]),
        ]

    def admit(self, packet: Doc, **kw: Any) -> None:
        threads.admit(
            self.store,
            LEAD,
            packet["tool"],
            {**packet["arguments"], **kw},
            self.instance,
        )

    def start(self, packet: Doc, slot: int = 0) -> str:
        args = packet["arguments"]
        if packet["tool"] == threads.BATCH:
            name = f"thread:mcp:namespace:{args['clientRequestId']}:{slot}"
            prompt = args["threads"][slot]["prompt"]
        else:
            name = "mcp:launch:" + args["clientRequestId"]
            prompt = args["message"]
        self.origins[name] = {
            "sender": LEAD,
            "prompt": digest(prompt),
            "provider": "native",
            "model": "standard",
        }
        self.observed[actor_for_thread(name)] = "running"
        return name

    def snapshot(self) -> Doc:
        with self.store.open() as db:
            return View(self.store, db, LEAD).board()

    def hook(self, event: str, **fields: Any) -> Doc:
        data = {"hook_event_name": event, "cwd": str(self.store.root), **fields}
        return team_gate.handle(self.store, data, self.protocol, "codex", event)


@pytest.fixture
def host(folder: Path, monkeypatch: pytest.MonkeyPatch) -> Host:
    h = Host(folder)

    def client(store: Store, project: str) -> delivery.Transport:
        assert store.root == folder and project == "active"
        return h.inspect

    monkeypatch.setattr(delivery, "client", client)
    return h


def test_two_fires_and_stale_assignment(
    host: Host, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def cli(*args: str, exit: int = 0) -> Doc:
        assert main(["team", *args]) == exit
        out = capsys.readouterr()
        return json.loads(out.err if exit else out.out)

    h = host
    tasks = h.setup_pair()
    args = [
        "split",
        "--generation",
        "1",
        "--request",
        "ask-41",
        *[f"{a}@{b}" for a, b in tasks],
    ]
    pkt = cli(*args)
    assert pkt["tool"] == "create_threads" and len(pkt["arguments"]["threads"]) == 2
    assert "Investigate original complaint" not in str(pkt)
    assert pkt["position"] == h.snapshot()["position"]
    assert cli(*args)["position"] == pkt["position"] and "arguments" not in cli(*args)
    assert cli(*args[:-1], exit=3)["code"] == "team_request_reused"
    assert cli("roster")["tasks"][1]["next"] == "reconcile_launch"
    bad = {"threadId": "not-ours", **pkt["arguments"]}
    for tool, parameters in [
        ("mcp__other__create_threads", pkt["arguments"]),
        ("create_threads", bad),
        ("t3_thread_launch", pkt["arguments"]),
        (
            "create_threads",
            {
                **pkt["arguments"],
                "threads": list(reversed(pkt["arguments"]["threads"])),
            },
        ),
    ]:
        assert "deny" in str(
            h.hook("PreToolUse", tool_name=tool, tool_input=parameters)
        )
    good = {"name": "mcp__t3_code__create_threads", "arguments": pkt["arguments"]}
    assert h.hook("PreToolUse", tool_name="call_mcp_tool", tool_input=good) == {}
    assert "deny" in str(
        h.hook("PreToolUse", tool_name="create_threads", tool_input=pkt["arguments"])
    )
    for index, name in enumerate(("source", "tests")):
        thread = h.start(pkt, index)
        monkeypatch.setenv("T3CODE_THREAD_ID", thread)
        assert cli("join", pkt["effects"][1 - index], exit=3)["code"] in (
            "team_launch",
            "team_thread_origin",
        )
        joined = cli("join", pkt["effects"][index])
        row = joined["assignment"]["task"]
        assert row["id"] == name and row["owner"] == actor_for_thread(thread)
        assert row["status"] == "investigate" and row["read_only"] == (index == 0)
        assert cli("join", pkt["effects"][index])["replayed"]
        assert cli("roster", exit=3)["code"] == "team_lead_only"
        assert "deny" in str(
            h.hook("PreToolUse", tool_name="Edit", tool_input={"file_path": "file"})
        )
        with pytest.raises(HarnessError):
            threads.split(h.store, row["owner"], 1, "other", tasks)
        monkeypatch.setenv("T3CODE_THREAD_ID", "alpha")
    roster = cli("roster")
    assert [t["host"] for t in roster["tasks"]] == ["running"] * 3
    assert roster["lead_owned"] == ["release"]
    h.observed.pop(roster["tasks"][1]["owner"])
    assert cli("roster")["tasks"][1]["next"] == "check_handback"
    assert h.snapshot()["position"] == roster["position"]
    assert all(c["inspect"] for c in h.calls)


def test_single_intent_auto_route_and_lead_pressure(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import patch

    h = host
    with patch.object(threads, "busy", wraps=threads.busy) as workload:
        for _ in range(2):
            notification = str(h.hook("UserPromptSubmit", prompt="a private question"))
            assert "team split" in notification and "already own" not in notification
            assert "a private question" not in notification
        workload.assert_not_called()
    with h.store.open() as db:
        assert db.execute(
            "SELECT hinted=updated FROM sessions CROSS JOIN project WHERE actor=?",
            (LEAD,),
        ).fetchone()[0]
    assert intake.route(h.store, LEAD, {"intent": "question"})["unchanged"]
    assert not h.calls
    with pytest.raises(HarnessError, match="team_split_first"):
        h.plan("take-over", owner="self")
    _, version = h.plan(
        "narrow", owner="self", retain_reason="Exclusive integration step"
    )
    with h.store.open() as db, pytest.raises(HarnessError, match="team_assess_first"):
        updates.history(View(h.store, db, LEAD), "narrow")
    engine.refresh(h.store, LEAD, "narrow")
    h.send(
        "investigate",
        id="narrow",
        version=version,
        note="A handoff could change the current job",
        exposure="informed",
        trace={
            "producer": "Runner",
            "consumer": "Operator",
            "test": "Recover one existing job",
        },
        evidence="Observed original run",
        counterexample="A second worker could hold the same claim",
        reconsider="Claim is released",
    )
    with h.store.open() as db:
        history = updates.history(View(h.store, db, LEAD), "narrow")
        assert "Exclusive integration step" in str(history)
    _, free = h.plan("waiting")
    with pytest.raises(HarnessError, match="team_split_first"):
        h.send("assign", id="waiting", owner="self", version=free)
    intent = {
        "intent": "new",
        "id": "search",
        "generation": 1,
        "parent": "release",
        "request": "turn-101",
        "workflow": "diagnosis",
        "objective": "Observe the cold not the warm run",
        "done_when": "Show evidence",
    }
    reply = intake.route(h.store, LEAD, intent)
    pkt = reply["launch"]
    assert pkt["tool"] == "t3_thread_launch" and pkt["arguments"]["notifyOnCompletion"]
    assert "launch" not in intake.route(h.store, LEAD, intent)
    assert "reconciliation" in str(h.hook("UserPromptSubmit"))
    assert "deny" in str(
        h.hook(
            "PreToolUse",
            tool_name=pkt["tool"],
            tool_input={**pkt["arguments"], "projectId": "another"},
        )
    )
    assert (
        h.hook("PreToolUse", tool_name=pkt["tool"], tool_input=pkt["arguments"]) == {}
    )
    name = h.start(pkt)
    monkeypatch.setenv("T3CODE_THREAD_ID", name)
    assert (
        threads.join(h.store, actor_for_thread(name), pkt["effects"][0])["id"]
        == "search"
    )


@pytest.mark.parametrize(
    "change",
    [
        "unapproved",
        "stale",
        "over_budget",
        "wrong_host",
        "unclaimed",
        "reassigned",
        "manual",
        "after",
        "expired",
        "retargeted",
        "copied",
        "forged",
        "ambiguous",
        "role",
    ],
)
def test_split_refusals_never_grant_a_writer(
    host: Host, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    h = host
    task = h.plan("first")
    extra: Doc = (
        {"workflow": "change", "claims": ["renderer"]}
        if change != "unclaimed"
        else {"workflow": "change"}
    )
    if change == "after":
        extra["after"] = ["first"]
    pair = [task, h.plan("another", **extra)]
    if change in ("manual", "over_budget"):
        h.send(
            "settings",
            operator=True,
            position=h.snapshot()["position"],
            **({"routing": "manual"} if change == "manual" else {"budget": 1}),
        )
    if change == "unapproved":
        delivery.team_binding(h.store).unlink()
    if change == "wrong_host":
        h.origins["alpha"] = {"projectId": "another"}
    expected = h.snapshot()["position"]
    if change in (
        "unapproved",
        "over_budget",
        "wrong_host",
        "manual",
        "unclaimed",
        "after",
    ):
        with pytest.raises(HarnessError):
            threads.split(h.store, LEAD, 1, "split-it", pair)
        assert expected == h.snapshot()["position"]
        return
    pkt = threads.split(h.store, LEAD, 1, "split-it", pair)
    if change == "stale":
        h.send("pause", id="another", version=pair[1][1], reason="Work changed")
    if change == "expired":
        h.send(
            "extend",
            operator=True,
            position=h.snapshot()["position"],
            reason="Role changed",
        )
    if change == "retargeted":
        h.send(
            "settings",
            operator=True,
            position=h.snapshot()["position"],
            model="new-model",
        )
    if change in ("expired", "stale", "retargeted"):
        with pytest.raises(HarnessError):
            h.admit(pkt)
        with h.store.open() as db:
            assert db.execute("SELECT sum(consumed) FROM launches").fetchone()[0] == 0
        return
    h.admit(pkt)
    eid = pkt["effects"][0]
    if change == "reassigned":
        with pytest.raises(HarnessError, match="team_thread_origin"):
            h.send(
                "bind",
                id="first",
                version=task[1],
                effect=eid,
                owner=OTHER,
                receipt="manual",
            )
        return
    name = h.start(pkt)
    if change == "copied":
        h.origins[name]["prompt"] = digest("different")
    if change == "forged":
        h.origins[name]["sender"] = OTHER
    if change == "ambiguous":
        h.send(
            "finish",
            id="first",
            effect=eid,
            outcome="absent",
            receipt="Confirmed not started",
        )
    if change == "role":
        name = "thread:mcp:another:request:1"
    monkeypatch.setenv("T3CODE_THREAD_ID", name)
    with pytest.raises(HarnessError):
        threads.join(h.store, actor_for_thread(name), eid)
    assert h.snapshot()["tasks"][1]["owner"] is None


def test_single_reservation_race_and_changed_while_inspecting(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = host
    pair = h.setup_pair()

    def reserve(_: int) -> Doc:
        return threads.split(h.store, LEAD, 1, "same-pair", pair)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(reserve, range(4)))
    assert sum(1 for r in results if "arguments" in r) == 1
    assert len({r["position"] for r in results}) == 1
    packet = next(r for r in results if not r["replayed"])

    def observed(d: Doc) -> Doc:
        assert d["purpose"] == "roster"
        h.send(
            "topic", id="fact", version=0, note="Changed during check", source="sample"
        )
        return h.inspect(d)

    def client(store: Store, project: str) -> delivery.Transport:
        return observed

    monkeypatch.setattr(delivery, "client", client)
    sample = threads.roster(h.store, LEAD, 0, 10, None)
    assert (
        sample["changed_during_probe"]
        and sample["position"] == sample["observed_from"] + 1
    )
    with pytest.raises(HarnessError, match="team_changed"):
        threads.roster(h.store, LEAD, 0, 10, sample["observed_from"])
    assert set(packet["effects"]) == {
        a for x in h.snapshot()["tasks"] for a in x["job_ids"]
    }


def test_host_batch_boundary_and_set_based_writes(host: Host) -> None:
    h = host
    all_tasks = [h.plan(f"task-{i}") for i in range(threads.HOST_PAGE + 1)]
    with pytest.raises(HarnessError, match="team_thread_page"):
        threads.split(h.store, LEAD, 1, "oversized", all_tasks)
    calls: list[int] = []
    for batch in (all_tasks[:1], all_tasks[1:]):
        with h.store.open(write=True) as db:
            v = View(h.store, db, LEAD)
            sql: list[str] = []
            db.set_trace_callback(sql.append)
            r = threads.reserve(v, "batch-" + str(len(batch)), batch, 1)
            db.set_trace_callback(None)
            assert len(r["effects"]) == len(batch)
            calls.append(len(sql))
        h.admit(r)
    assert calls[0] == calls[1]
    assert len([r for r in h.snapshot()["tasks"] if r["job_ids"]]) == len(all_tasks)


def test_find_new_scope_while_an_older_task_is_selected(
    host: Host, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    h = host
    h.plan("old", owner=OTHER)
    monkeypatch.setenv("T3CODE_THREAD_ID", "other")
    engine.refresh(h.store, OTHER, "old")
    h.hook("SessionStart")
    h.plan("private", owner=actor_for_thread("different"))
    name, version = h.plan("image-continuity", owner=OTHER)
    prompt = str(h.hook("UserPromptSubmit"))
    assert f"{name} v{version} (owner, refresh)" in prompt and "private" not in prompt
    assert h.hook("UserPromptSubmit") == {}
    assert main(["team", "refresh"]) == 0
    found = json.loads(capsys.readouterr().out)
    assert found["current"] == "old"
    assert [t["id"] for t in found["assignments"]] == [name, "old"]
    new = h.send(
        "correct",
        id=name,
        version=version,
        reason="New dependent readers",
        due="2027-01-03",
    )
    assert f"{name} v{new['version']}" in str(h.hook("UserPromptSubmit"))
    with h.store.open() as db:
        assert (
            db.execute("SELECT count(*) FROM seen WHERE task=?", (name,)).fetchone()[0]
            == 0
        )
    h.send(
        "assign", id=name, version=new["version"], owner=actor_for_thread("replacement")
    )
    assert name not in str(h.hook("UserPromptSubmit"))
    assert main(["team", "refresh"]) == 0
    assert name not in capsys.readouterr().out


def test_late_join_rechecks_inputs_without_restricting_unrelated_sibling(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = host
    h.send("topic", id="shape", version=0, note="service", source="contract-1")
    pair = [h.plan("left", needs=["shape"]), h.plan("right")]
    pkt = threads.split(h.store, LEAD, 1, "same-pair", pair)
    h.admit(pkt)
    name = h.start(pkt)
    monkeypatch.setenv("T3CODE_THREAD_ID", name)

    def change(data: Doc) -> Doc:
        h.send("topic", id="shape", version=3, note="new-service", source="contract-2")
        return h.inspect(data)

    def client(store: Store, project: str) -> delivery.Transport:
        return change

    with monkeypatch.context() as mask:
        mask.setattr(delivery, "client", client)
        with pytest.raises(HarnessError, match="team_stale"):
            threads.join(h.store, actor_for_thread(name), pkt["effects"][0])
    name = h.start(pkt, 1)
    monkeypatch.setenv("T3CODE_THREAD_ID", name)
    assert (
        threads.join(h.store, actor_for_thread(name), pkt["effects"][1])["id"]
        == "right"
    )
    rows = h.snapshot()["tasks"]
    assert rows[1]["job_ids"] == pkt["effects"][:1] and not rows[2]["job_ids"]
    assert rows[1]["owner"] is None and rows[2]["owner"] == actor_for_thread(name)


def test_a_reviewer_can_join_while_the_investigator_works_then_prove_the_exact_submission(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = host
    name, version = h.plan("new", owner=OTHER)
    pkt = threads.split(
        h.store, LEAD, 1, "observer", [(name, version)], roles={name: "reviewer"}
    )
    assert (
        "independent reviewer" in pkt["arguments"]["message"]
        and "Read-only" in pkt["arguments"]["message"]
    )
    h.admit(pkt)
    engine.refresh(h.store, OTHER, name)

    def act(op: str, who: str = OTHER, **kw: Any) -> Doc:
        return engine.execute(
            h.store,
            who,
            dict(
                op=op,
                request="test-" + op,
                id=name,
                generation=1,
                version=version,
                **kw,
            ),
        )

    act(
        "investigate",
        exposure="fresh",
        evidence="measured",
        note="own explanation",
        counterexample="other case",
        reconsider="contrary result",
        trace={
            "producer": "controller",
            "consumer": "worker",
            "test": "compare receipts",
        },
    )
    act("apply", note="traced", stance="retain", evidence="observed")
    act("progress", note="observing next reader")
    submission = act(
        "submit",
        evidence="receipt",
        result="user outcome",
        outcome_proof={
            "revision": "r1",
            "reproduction": "read from screen",
            "cause": "late correction",
            "contrary_test": "clean input",
            "next_action": "retest",
        },
    )["position"]
    assert h.snapshot()["tasks"][1]["status"] == "awaiting_reviewer"
    reviewer = h.start(pkt)
    judge = actor_for_thread(reviewer)
    monkeypatch.setenv("T3CODE_THREAD_ID", reviewer)
    assert threads.join(h.store, judge, pkt["effects"][0])["role"] == "reviewer"
    row = engine.refresh(h.store, judge, name)["task"]
    assert (
        row["blind"]
        and row["owner"] == OTHER
        and row["version"] == version
        and row["reviewer"] == judge
    )
    assert row["submitted"] == submission and row["status"] == "review"
    assert (
        threads.roster(h.store, LEAD, 0, 50, None)["tasks"][1]["next"] == "check_review"
    )
    act(
        "assess",
        judge,
        submission=submission,
        exposure="fresh",
        note="own reproduction",
        counterexample="drift",
        reconsider="input",
        evidence="checked",
    )
    act(
        "review",
        judge,
        submission=submission,
        verdict="pass",
        reason="Checked user outcome",
        stance="retain",
        evidence="independent reproduction",
    )
    assert h.snapshot()["tasks"][1]["status"] == "verified"


def test_replacement_needs_a_real_handback_and_sole_claim(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = host
    name, version = h.plan("held", owner=OTHER, workflow="change", claims=["primary"])
    role = {name: "replace"}
    with pytest.raises(HarnessError, match="team_thread_role"):
        threads.split(h.store, LEAD, 1, "replace", [(name, version)], roles=role)
    version = h.send(
        "return",
        id=name,
        version=version,
        reason="Owner handed back",
        evidence="old run done",
        next_action="Verify the current input",
    )["version"]
    assert threads.roster(h.store, LEAD, 0, 10, None)["tasks"][1]["next"] == "returned"
    pkt = threads.split(h.store, LEAD, 1, "replace", [(name, version)], roles=role)
    h.admit(pkt)
    thread = h.start(pkt)
    monkeypatch.setenv("T3CODE_THREAD_ID", thread)
    actor = actor_for_thread(thread)
    threads.join(h.store, actor, pkt["effects"][0])
    with h.store.open() as db:
        with pytest.raises(HarnessError):
            View(h.store, db, OTHER).one(name)
        task = View(h.store, db, actor).one(name)
        assert (
            task["owner"] == actor
            and task["version"] > version
            and task["claims"] == ["primary"]
        )
        assert task["status"] == "refresh"
    with pytest.raises(HarnessError):
        engine.refresh(h.store, OTHER, name)


def test_native_tool_forms_and_receipt_recovery(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = host
    pair = h.setup_pair()
    pkt = threads.split(h.store, LEAD, 1, "pair", pair)

    def denied(name: str, fields: Doc) -> bool:
        return "deny" in str(h.hook("PreToolUse", tool_name=name, tool_input=fields))

    for prefix in ("t3-code.", "mcp__t3_code__", "mcp__t3-code-direct__", ""):
        assert not denied(prefix + "t3_thread_list", {})
        assert not denied(prefix + "t3_thread_wait", {"threadId": "beta"})
        assert not denied(prefix + "t3_thread_configure", {"threadId": "beta"})
    wrapper = {"ToolName": threads.BATCH, "Arguments": pkt["arguments"]}
    for outer, extra in [
        ("mcp__unrelated__tool_call", {}),
        ("call_mcp_tool", {"ServerName": "foreign"}),
        ("mcp__t3_code.tool_call", {"server_name": "foreign"}),
    ]:
        assert denied(outer, {**wrapper, **extra})
    assert not denied("t3-code.tool_call", {**wrapper, "ServerName": "t3-code"})
    assert denied("mcp__t3_code.tool_call", wrapper)
    name = h.start(pkt)
    monkeypatch.setenv("T3CODE_THREAD_ID", name)
    who = actor_for_thread(name)
    threads.join(h.store, who, pkt["effects"][0])
    engine.refresh(h.store, who, "source")
    assert not denied(
        "mcp__t3-code__t3_thread_send", {"mode": "steer", "threadId": "alpha"}
    )
    for action in ("list", "promote_to_steer"):
        assert not denied("t3-code.t3_queue", {"action": action, "threadId": "alpha"})
        assert denied("t3-code.t3_queue", {"action": action, "threadId": "unrelated"})
    assert denied("t3-code.t3_queue", {"action": "cancel", "threadId": "alpha"})
    assert denied(
        "t3-code.t3_thread_configure",
        {"threadId": "alpha", "modelSelection": {"model": "something"}},
    )
    monkeypatch.setenv("T3CODE_THREAD_ID", "alpha")
    first = h.hook("PostToolUse", tool_name="Read")
    assert "Check team roster before another start" not in str(first)
    assert h.hook("PostToolUse", tool_name="Read") == {}
    assert "team split" in str(h.hook("UserPromptSubmit"))
    roster = threads.roster(h.store, LEAD, 0, 10, None)
    assert roster["tasks"][1]["owner_thread"] == name
    assert roster["tasks"][2]["pending_host"] == "unconfirmed"
    assert roster["tasks"][2]["next"] == "reconcile_launch"


@pytest.mark.parametrize("written", [None, "chosen-1"])
def test_a_launch_takes_the_version_in_use_only_for_a_copied_model(
    host: Host, monkeypatch: pytest.MonkeyPatch, written: str | None
) -> None:
    asked: list[tuple[str, str]] = []

    def current(_self: catalog.Catalog, instance: str, model: str) -> str:
        asked.append((instance, model))
        return "standard-2"

    monkeypatch.setattr(catalog.Catalog, "current", current)
    host.send(
        "settings",
        operator=True,
        position=host.snapshot()["position"],
        model_options={"effort": "high"},
        **({"model": written} if written else {}),
    )
    response = intake.route(
        host.store,
        LEAD,
        dict(
            intent="new",
            id="one",
            generation=1,
            request="request-one",
            workflow="diagnosis",
            parent="release",
            objective="Review bill",
            done_when="Proof provided",
        ),
    )
    model = response["launch"]["arguments"]["modelSelection"]["model"]
    assert model == (written or "standard-2")
    assert asked == ([] if written else [("native", "standard")])


def test_a_launch_never_copies_a_model_that_the_record_refuses(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    def current(_self: catalog.Catalog, _instance: str, _model: str) -> str:
        raise HarnessError("line_versions_sent_back")

    monkeypatch.setattr(catalog.Catalog, "current", current)
    host.send(
        "settings",
        operator=True,
        position=host.snapshot()["position"],
        model_options={"effort": "high"},
    )
    response = intake.route(
        host.store,
        LEAD,
        dict(
            intent="new",
            id="one",
            generation=1,
            request="request-one",
            workflow="diagnosis",
            parent="release",
            objective="Review bill",
            done_when="Proof provided",
        ),
    )
    assert response["pending"] == "model_refused" and "launch" not in response


def test_durable_goal_budget_unavailable_and_resolved_target(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = host
    h.send(
        "settings",
        operator=True,
        position=h.snapshot()["position"],
        model_options={"effort": "high"},
        budget=1,
    )

    def route(name: str) -> Doc:
        return intake.route(
            h.store,
            LEAD,
            dict(
                intent="new",
                id=name,
                generation=1,
                request="request-" + name,
                workflow="diagnosis",
                parent="release",
                objective="Review bill",
                done_when="Proof provided",
            ),
        )

    response = route("one")
    assert response["launch"]["arguments"]["modelSelection"] == {
        "instanceId": "native",
        "model": "standard",
        "options": {"effort": "high"},
    }
    n = len(h.calls)
    assert "launch" not in route("one") and len(h.calls) == n
    assert route("two")["pending"] == "budget" and len(h.calls) == n
    h.send(
        "finish",
        id="one",
        effect=response["launch"]["effects"][0],
        outcome="absent",
        receipt="Confirmed never submitted",
    )

    def unavailable(store: Store, project: str) -> delivery.Transport:
        raise HarnessError("team_transport")

    monkeypatch.setattr(delivery, "client", unavailable)
    assert route("three")["pending"] == "transport"
    assert [t["id"] for t in h.snapshot()["tasks"]] == [
        "release",
        "one",
        "two",
        "three",
    ]


def test_join_acknowledges_only_its_own_start_and_never_steers_itself(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = host
    h.send("settings", operator=True, position=h.snapshot()["position"], delivery=True)
    pkt = threads.split(h.store, LEAD, 1, "pair", h.setup_pair())
    with h.store.open(write=True) as db:
        updates.prepare_outbox(View(h.store, db, LEAD), 100)
    thread = h.start(pkt)
    monkeypatch.setenv("T3CODE_THREAD_ID", thread)
    who = actor_for_thread(thread)
    joined = threads.join(h.store, who, pkt["effects"][0])
    with h.store.open(write=True) as db:
        updates.prepare_outbox(View(h.store, db, LEAD), 100)
        assert db.execute("SELECT actor FROM outbox").fetchall()[0][0] == LEAD
        assert (
            db.execute("SELECT actor FROM outbox WHERE actor=?", (who,)).fetchone()
            is None
        )
        assert (
            db.execute(
                "SELECT announced FROM sessions WHERE actor=?", (who,)
            ).fetchone()[0]
            == joined["position"]
        )
        assert db.execute("SELECT count(*) FROM routes").fetchone()[0] == 2
        assert not db.execute(
            "SELECT count(*) FROM seen WHERE actor=?", (who,)
        ).fetchone()[0]
    h.send(
        "extend", operator=True, position=h.snapshot()["position"], reason="new term"
    )
    assert threads.join(h.store, who, pkt["effects"][0])["replayed"]


def test_owner_started_design_needs_no_lead_assignment(
    host: Host, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    h = host
    monkeypatch.setenv("T3CODE_THREAD_ID", "personal")
    who = actor_for_thread("personal")
    h.origins["personal"] = {"direct": digest("person-message")}

    def cli(*args: str, exit: int = 0) -> Doc:
        assert main(["team", *args]) == exit
        capture = capsys.readouterr()
        return json.loads(capture.err if exit else capture.out)

    def denied(name: str, fields: Doc) -> bool:
        return "deny" in str(h.hook("PreToolUse", tool_name=name, tool_input=fields))

    for tool in (
        "ask_question",
        "Run ask_question",
        "Run html_preview",
        "Run html_render",
        "t3-code.html_preview",
        "mcp__t3_code__html_render",
    ):
        assert not denied(tool, {})
    assert not denied(
        "call_mcp_tool",
        {"ServerName": "t3-code", "ToolName": "ask_question", "Arguments": "{}"},
    )
    assert denied("Edit", {"file_path": "private.ts"})
    assert "team take" in str(h.hook("SessionStart"))
    args = [
        "take",
        "--workflow",
        "journey",
        "--claims",
        "independent.draft",
        "--objective",
        "Design a private UI",
        "--done-when",
        "Verify the document on a fresh read",
    ]
    before = h.snapshot()["position"]
    result = cli(*args)
    assert result["generation"] == 1 and result["position"] == before + 1
    task = result["id"]
    row = result["assignment"]["task"]
    assert (
        row["owner"] == who
        and row["change_origin"] == "direct"
        and row["status"] == "working"
    )
    assert row["claims"] == ["independent.draft"] and result["replayed"] is False
    assert (
        cli(*args)["replayed"]
        and cli("brief", "release", exit=3)["code"] == "team_not_assigned"
    )
    assert {t["id"] for t in cli("board", "--json")["tasks"]} == {task}
    assert (
        cli(*args[:-1], "Changed requirement", exit=3)["code"] == "team_request_reused"
    )
    h.origins["personal"]["direct"] = digest("different-request")
    assert cli(*args, exit=3)["code"] == "team_claim_conflict"

    def change(op: str, **fields: Any) -> Doc:
        return engine.execute(
            h.store,
            who,
            dict(
                op=op,
                id=task,
                generation=1,
                request=op,
                version=row["version"],
                **fields,
            ),
        )

    change(
        "investigate",
        note="Observed missing interactions",
        exposure="fresh",
        evidence="Visible flow",
        counterexample="Existing form",
        reconsider="Clickable output",
        trace={"producer": "saved design", "consumer": "reviewer", "test": "reload"},
    )
    change(
        "apply",
        note="Check a private version",
        evidence="user request",
        stance="retain",
    )
    assert not denied("write_file", {"file_path": "draft.html"})
    assert not denied("run_command", {"CommandLine": "colophon site publish --help"})
    assert denied("create_threads", {"threads": []})
    perf = dict(active_ms=1, wait_ms=2, actions=3, reentries=0, backtracks=0)
    change(
        "submit",
        evidence="checked",
        result="Reviewed preview",
        outcome_proof={
            "revision": "draft-1",
            "persona": "design reviewer",
            "task": "find a file",
            "visible": "shown",
            "persisted": "reloaded",
            "next_reader": "another reviewer",
            "failure": "offline",
            "retry": "reconnected",
            "denial": "private only",
            "before": perf,
            "after": perf,
        },
    )
    completed = cli("brief", task)["task"]
    assert (
        completed["status"] == "awaiting_reviewer"
        and not completed["proved"]
        and not completed["verdict"]
    )
    assert denied("write_file", {"file_path": "second.html"})
    assert (
        cli(
            "assign",
            task,
            "--version",
            str(row["version"]),
            "--owner",
            "self",
            "--generation",
            "1",
            exit=3,
        )["code"]
        == "team_lead_only"
    )
    assert h.snapshot()["tasks"][0]["owner"] == LEAD


def test_a_delegation_or_conflicting_resource_cannot_become_personal_work(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = host
    h.plan("active", workflow="change", claims=["shared.code"], owner=OTHER)
    monkeypatch.setenv("T3CODE_THREAD_ID", "another")
    actor = actor_for_thread("another")

    def take(name: str) -> Doc:
        return threads.take(
            h.store, actor, "Project work", "Verified", [name], "change"
        )

    with pytest.raises(HarnessError):
        take("own")
    h.origins["another"] = {"sender": LEAD}
    with pytest.raises(HarnessError):
        take("own")
    h.origins["another"] = {"direct": digest("user")}
    with pytest.raises(HarnessError, match="team_claim_conflict"):
        take("shared.code")
    assert h.snapshot()["position"] == 3
    assert take("own")["position"] == 4
    with pytest.raises(HarnessError):
        engine.execute(
            h.store,
            actor,
            dict(
                op="plan",
                direct=True,
                id="untrusted",
                generation=1,
                request="bypass",
                workflow="change",
                objective="Claim",
                owner="self",
                source="user",
                done_when="Proof",
            ),
        )


def test_a_completed_legacy_assignment_can_report_before_reviewer_selection(
    host: Host,
) -> None:
    """A user-approved document can arrive before the reviewer does."""
    h = host
    version = h.send(
        "work",
        id="design",
        parent="release",
        owner=OTHER,
        objective="Prototype",
        done_when="Document delivered",
        claims=["design.registry"],
    )["version"]
    h.plan("later", after=["design"])
    engine.refresh(h.store, OTHER, "design")
    engine.execute(
        h.store,
        OTHER,
        dict(
            op="apply",
            id="design",
            version=version,
            generation=1,
            request="scope",
            note="Current",
        ),
    )
    doc: Doc = dict(
        op="submit",
        id="design",
        version=version,
        generation=1,
        request="receipt",
        result="Private UI",
        evidence="Version 1",
    )
    result = engine.execute(h.store, OTHER, doc)
    assert result["status"] == "awaiting_reviewer"
    assert engine.execute(h.store, OTHER, doc)["position"] == result["position"]
    row = h.snapshot()["tasks"][1]
    assert (
        row["submitted"] == result["position"]
        and row["result"] == "Private UI"
        and row["version"] == version
    )
    assert (
        row["reviewed"] is None
        and not row["verdict"]
        and not row["proved"]
        and not row["judge"]
    )
    assert h.snapshot()["tasks"][2]["waiting"] == ["design"]
    with pytest.raises(HarnessError, match="team_incomplete"):
        h.send("release", id="design", version=version)
    with pytest.raises(HarnessError, match="team_self_review"):
        h.send("assign", id="design", version=version, owner=OTHER, reviewer=OTHER)
    reviewer = actor_for_thread("observer")
    h.send("assign", id="design", owner=OTHER, version=version, reviewer=reviewer)
    with h.store.open() as db:
        item = View(h.store, db, reviewer).one("design")
        assert item["status"] == "review" and item["submitted"] == result["position"]
        # A reviewer needs the source receipt to check it independently.
        # The author's conclusion remains hidden until the first assessment.
        assert item["blind"] and not item["result"] and item["evidence"] == "Version 1"
    assert h.snapshot()["tasks"][2]["waiting"] == ["design"]


def test_same_incumbent_at_unattended_review(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core.coordination import continuity

    h = host
    before = h.snapshot()
    assert not continuity.check_in(h.store, LEAD)["changed"]
    now = h.store.now()
    monkeypatch.setattr(h.store, "now", lambda: now + 86400)
    assert h.snapshot()["state"] == "transfer_due"
    monkeypatch.setenv("T3CODE_THREAD_ID", "other")
    with pytest.raises(HarnessError, match="team_lead_only"):
        continuity.check_in(h.store, OTHER)
    monkeypatch.setenv("T3CODE_THREAD_ID", "alpha")

    def check(_: int) -> Doc:
        return continuity.check_in(h.store, LEAD)

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(check, range(3)))
    assert sum(r["changed"] for r in results) == 1
    after = h.snapshot()
    assert after["state"] == "active" and after["generation"] == before["generation"]
    assert after["position"] == before["position"] + 1
    assert [(t["id"], t["version"], t["owner"]) for t in after["tasks"]] == [
        (t["id"], t["version"], t["owner"]) for t in before["tasks"]
    ]
    h.send("settings", operator=True, position=after["position"], successor=OTHER)
    monkeypatch.setattr(h.store, "now", lambda: now + 172801)
    kept = check(0)
    assert kept["changed"] is True and kept["generation"] == before["generation"]
    assert h.snapshot()["successor"] == OTHER
    h.send("handover", position=h.snapshot()["position"], successor=OTHER)
    monkeypatch.setattr(h.store, "now", lambda: now + 260000)
    with pytest.raises(HarnessError, match="team_handover"):
        check(0)
    assert h.snapshot()["successor"] == OTHER
