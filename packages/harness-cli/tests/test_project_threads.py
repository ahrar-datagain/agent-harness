"""Exercise an active lead, concurrent starts, independent workers and lost receipts."""

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from harness_cli import main, team_hooks
from harness_core import files, paths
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
    h = host
    for _ in range(2):
        notification = str(h.hook("UserPromptSubmit", prompt="a private question"))
        assert "team split" in notification and "already own" in notification
        assert "a private question" not in notification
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
    with pytest.raises(HarnessError, match="team_changed"):
        threads.roster(h.store, LEAD, 0, 10, None)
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
