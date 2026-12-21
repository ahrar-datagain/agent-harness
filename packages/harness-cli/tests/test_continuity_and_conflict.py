"""Comprehensive regressions for continuity, standby, conflict gate, immutable hooks, WAL, and delivery."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import sqlite3
import stat
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from harness_cli import main, team_hooks
from harness_core import clock, inbox, paths
from harness_core.coordination import (
    commands,
    continuity,
    delivery,
    engine,
    threads,
    updates,
)
from harness_core.coordination.store import Doc, Store, actor_for_thread, digest
from harness_core.coordination.view import View
from harness_core.errors import HarnessError
from harness_core.guard import codex
from harness_guardd import team_gate

LEAD = actor_for_thread("lead-thread")
STANDBY = actor_for_thread("standby-thread")
WORKER_A = actor_for_thread("worker-a")
WORKER_B = actor_for_thread("worker-b")
REVIEWER = actor_for_thread("reviewer-thread")


def _setup_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> paths.HarnessPaths:
    for var in list(os.environ):
        if var.startswith(
            ("CODEX_", "CLAUDE", "T3CODE", "ANTIGRAVITY", "HARNESS_", "XDG_")
        ):
            monkeypatch.delenv(var, raising=False)
    config = tmp_path / "config"
    state = tmp_path / "state"
    home = tmp_path / "home"
    for d in (
        home / ".claude",
        home / ".codex",
        home / ".t3" / "userdata" / "providers" / "antigravity" / "example" / "config",
    ):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("T3CODE_THREAD_ID", "lead-thread")
    monkeypatch.setenv("T3CODE_PROJECT_ID", "proj-1")
    return paths.resolve()


def _init_project(
    conf: paths.HarnessPaths,
    root: Path,
    *,
    timer: clock.Clock | None = None,
    host_project: str | None = "proj-1",
) -> Store:
    root.mkdir(parents=True, exist_ok=True)
    store = Store(conf, root, timer=timer)
    commands.initialize(
        store,
        LEAD,
        name="acme",
        term_hours=24,
        host_project=host_project,
    )
    return store


def test_unattended_deadline_verified_standby_and_concurrent_transfer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conf = _setup_env(tmp_path, monkeypatch)
    t0 = 1_800_000_000
    timer = clock.ManualClock(t0 * 10**9)
    repo = tmp_path / "repo"
    store = _init_project(conf, repo, timer=timer)

    # Mock pinned T3 transport for lead check-in and standby read-only verification.
    calls: list[Doc] = []

    def fake_client(payload: Doc) -> Doc:
        calls.append(payload)
        if payload.get("purpose") == "standby":
            assert payload["inspect"] is True
            return {
                "actor": actor_for_thread(str(payload["threadId"])),
                "projectId": "proj-1",
                "provider": "codex",
                "model": "example-lead",
                "status": "idle",
            }
        if payload.get("purpose") == "lead":
            return {
                "actor": LEAD,
                "projectId": "proj-1",
                "run": digest("live-run"),
            }
        raise AssertionError(f"Unexpected transport call: {payload}")

    def client_factory(_store: Store, _pid: str) -> delivery.Transport:
        return fake_client

    def always_enabled(_v: View) -> bool:
        return True

    monkeypatch.setattr(delivery, "client", client_factory)
    monkeypatch.setattr(threads, "enabled", always_enabled)

    # Create active work owned by WORKER_A with an active job/claim.
    created = engine.execute(
        store,
        LEAD,
        {
            "generation": 1,
            "op": "work",
            "id": "feature",
            "request": "w1",
            "owner": WORKER_A,
            "reviewer": REVIEWER,
            "claims": ["path:src/api.py"],
            "objective": "Implement endpoint",
            "done_when": "Tests pass",
        },
    )
    ver = created["version"]
    engine.refresh(store, WORKER_A, "feature")
    engine.execute(
        store,
        WORKER_A,
        {
            "generation": 1,
            "op": "apply",
            "id": "feature",
            "version": ver,
            "request": "a1",
            "note": "Applied",
            "evidence": "checked",
            "stance": "retain",
        },
    )

    # Register verified standby without waking it or transferring authority.
    reg = continuity.standby(store, LEAD, thread="standby-thread")
    assert reg["successor"] == STANDBY
    assert reg["standby"]["verified"] is True
    assert reg["release_authority_transferred"] is False
    assert len(calls) == 1 and calls[0]["purpose"] == "standby"

    # Standby has ZERO lead/execution write authority before accepting handover.
    with pytest.raises(HarnessError, match="team_lead_only"):
        engine.execute(
            store,
            STANDBY,
            {
                "generation": 1,
                "op": "work",
                "id": "unauthorized",
                "request": "unauth",
                "owner": WORKER_A,
                "objective": "Nope",
                "done_when": "Nope",
            },
        )

    # 30 hours pass unattended: board shows transfer_due, does NOT freeze incumbent writes!
    timer.set((t0 + 30 * 3600) * 10**9)
    with store.open() as db:
        ov = View(store, db, LEAD).overview()
    assert ov["state"] == "transfer_due"
    assert ov["generation"] == 1
    assert ov["standby"]["verified"] is True

    # Incumbent can still create work AND check-in at same generation while keeping standby!
    engine.execute(
        store,
        LEAD,
        {
            "generation": 1,
            "op": "work",
            "id": "unattended-ok",
            "request": "w2",
            "owner": WORKER_B,
            "objective": "Keep moving",
            "done_when": "Done",
        },
    )
    checked = continuity.check_in(store, LEAD)
    assert checked["changed"] is True
    assert checked["generation"] == 1
    assert checked["successor"] == STANDBY
    assert checked["standby"]["verified"] is True

    # Orderly transfer: standby inspects, worker concurrently records progress & submits,
    # and accept STILL succeeds cleanly without bricking on concurrent worker activity!
    report = engine.handover(store, STANDBY)
    cut_pos = report["position"]

    # Concurrent worker progress + submit AFTER inspect.
    engine.execute(
        store,
        WORKER_A,
        {
            "generation": 1,
            "op": "progress",
            "id": "feature",
            "version": ver,
            "request": "p1",
            "note": "Running tests",
        },
    )
    engine.execute(
        store,
        WORKER_A,
        {
            "generation": 1,
            "op": "submit",
            "id": "feature",
            "version": ver,
            "request": "s1",
            "result": "Passed",
            "evidence": "pytest green",
        },
    )

    accepted = engine.execute(
        store,
        STANDBY,
        {
            "generation": 1,
            "op": "accept",
            "position": cut_pos,
            "request": "acc1",
        },
    )
    assert accepted["generation"] == 2
    assert accepted["progress_since"] == cut_pos

    # Ownership, claims, and submitted status survive transfer intact; old lead is retired.
    with store.open() as db:
        v2 = View(store, db, STANDBY)
        assert v2.meta["generation"] == 2
        feat = v2.one("feature")
        assert feat["owner"] == WORKER_A
        assert feat["reviewer"] == REVIEWER
        assert feat["claims"] == ["path:src/api.py"]
        assert feat["status"] == "review"
    with pytest.raises(HarnessError, match="team_(not_assigned|retired)"):
        engine.execute(
            store,
            LEAD,
            {
                "generation": 2,
                "op": "work",
                "id": "old-lead",
                "request": "ol",
                "owner": WORKER_A,
                "objective": "No",
                "done_when": "No",
            },
        )
    with store.open() as db:
        assert db.execute("SELECT 1 FROM retired WHERE actor=?", (LEAD,)).fetchone()


def test_independent_user_work_while_earlier_task_awaits_reviewer_and_ticket_clear(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conf = _setup_env(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    store = _init_project(conf, repo)

    # Lead creates a protected task with an erroneous free-text ticket string, then clears it
    # WITHOUT requiring --operator!
    created = engine.execute(
        store,
        LEAD,
        {
            "generation": 1,
            "op": "plan",
            "id": "bill-fix",
            "request": "p1",
            "workflow": "change",
            "source": "owner request",
            "owner": WORKER_A,
            "ticket": "not-a-real-ticket",
            "claims": ["path:billing/invoice.py"],
            "objective": "Fix invoice rounding",
            "done_when": "Verified",
        },
    )
    cleared = engine.execute(
        store,
        LEAD,
        {
            "generation": 1,
            "op": "correct",
            "id": "bill-fix",
            "version": created["version"],
            "request": "c1",
            "ticket": "",
            "reason": "Remove erroneous free-text ticket",
        },
    )
    with store.open() as db:
        assert View(store, db, LEAD).one("bill-fix")["ticket"] is None

    # WORKER_A investigates, applies, and submits bill-fix -> awaiting_reviewer.
    engine.refresh(store, WORKER_A, "bill-fix")
    engine.execute(
        store,
        WORKER_A,
        {
            "generation": 1,
            "op": "investigate",
            "id": "bill-fix",
            "version": cleared["version"],
            "request": "inv1",
            "note": "Checked rounding",
            "exposure": "fresh",
            "evidence": "test log",
            "counterexample": "zero bill",
            "reconsider": "currency scale",
            "trace": {"producer": "invoice", "consumer": "ledger", "test": "round"},
        },
    )
    engine.execute(
        store,
        WORKER_A,
        {
            "generation": 1,
            "op": "apply",
            "id": "bill-fix",
            "version": cleared["version"],
            "request": "app1",
            "note": "Applied",
            "evidence": "diff",
            "stance": "retain",
        },
    )
    engine.execute(
        store,
        WORKER_A,
        {
            "generation": 1,
            "op": "submit",
            "id": "bill-fix",
            "version": cleared["version"],
            "request": "sub1",
            "result": "Fixed",
            "evidence": "green",
            "outcome_proof": {
                "revision": "rev1",
                "regression": "test_round",
                "observed": "pass",
                "next_reader": "reviewer",
            },
        },
    )
    with store.open() as db:
        assert (
            View(store, db, WORKER_A).one("bill-fix")["status"] == "awaiting_reviewer"
        )

    # Now user asks WORKER_A directly for independent work while bill-fix awaits a reviewer!
    def enabled_true(_v: View) -> bool:
        return True

    def direct_transport(_req: Doc) -> Doc:
        return {
            "actor": WORKER_A,
            "projectId": "proj-1",
            "run": digest("live-run-2"),
            "direct": digest("user-turn-2"),
        }

    def direct_factory(_store: Store, _pid: str) -> delivery.Transport:
        return direct_transport

    monkeypatch.setenv("T3CODE_THREAD_ID", "worker-a")
    monkeypatch.setattr(threads, "enabled", enabled_true)
    monkeypatch.setattr(delivery, "client", direct_factory)
    taken = threads.take(
        store,
        WORKER_A,
        "Add CSV export helper",
        "Export test passes",
        ["path:reports/csv.py"],
        "change",
    )
    assert taken["replayed"] is False
    with store.open() as db:
        v = View(store, db, WORKER_A)
        assert v.one(taken["id"])["status"] == "working"
        assert v.one("bill-fix")["status"] == "awaiting_reviewer"


def test_auto_claim_statement_count_is_independent_of_path_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _setup_env(tmp_path, monkeypatch)
    connect = sqlite3.connect
    queries: list[str] = []

    def trace(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        db = connect(*args, **kwargs)
        db.set_trace_callback(queries.append)
        return db

    monkeypatch.setattr(sqlite3, "connect", trace)

    def claim(size: int) -> int:
        store = _init_project(config, tmp_path / str(size), host_project=None)
        with store.open() as db:
            instance = db.execute("SELECT instance FROM project").fetchone()[0]
        paths = [f"file-{index}.py" for index in range(size)]
        queries.clear()
        assert (
            team_gate.conflict_check(store, WORKER_A, paths, instance=instance) is None
        )
        count = len(queries)
        with store.open() as db:
            assert db.execute("SELECT COUNT(*) FROM resources").fetchone()[0] == size
        return count

    assert claim(1) == claim(1000)


def test_conflict_mode_matrix_and_cross_folder_acp_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conf = _setup_env(tmp_path, monkeypatch)
    repo = tmp_path / "enrolled-repo"
    outside = tmp_path / "t3-workspace-root"
    outside.mkdir(parents=True, exist_ok=True)
    store = _init_project(conf, repo)
    policy = team_hooks.plan(conf, repo, [], "conflict", "summary")

    # 1) Cross-folder Antigravity ACP top-level session (cwd outside repo,
    # ANTIGRAVITY_ROOT_CONVERSATION_ID unset in hook env, conversationId == rootConversationId).
    # _auto_claim automatically registers worker-a's T3 route too!
    monkeypatch.setenv("T3CODE_THREAD_ID", "worker-a")
    top_event: Doc = {
        "cwd": str(outside),
        "hookEventName": "PreToolUse",
        "conversationId": "conv-top-1",
        "rootConversationId": "conv-top-1",
        "toolCall": {
            "name": "write_file",
            "args": {"Path": str(repo / "src" / "app.py")},
        },
    }
    res = team_gate.handle(store, top_event, policy, "antigravity", "PreToolUse")
    assert res == {}

    # Auto-claim must now hold path:src/app.py under WORKER_A!
    with store.open() as db:
        rows = db.execute("SELECT task, name FROM resources").fetchall()
        assert len(rows) == 1
        assert rows[0]["name"] == "path:src/app.py"
        owner = db.execute(
            "SELECT owner FROM tasks WHERE id=?", (rows[0]["task"],)
        ).fetchone()[0]
        assert owner == WORKER_A

    # 2) Native Antigravity child (conversationId != rootConversationId) is isolated and DENIED!
    child_event: Doc = {
        "cwd": str(outside),
        "hookEventName": "PreToolUse",
        "conversationId": "conv-child-9",
        "rootConversationId": "conv-top-1",
        "toolCall": {
            "name": "write_file",
            "args": {"Path": str(repo / "src" / "app.py")},
        },
    }
    child_res = team_gate.handle(
        store, child_event, policy, "antigravity", "PreToolUse"
    )
    assert "deny" in json.dumps(child_res)

    # 3) Second peer thread editing SAME file is DENIED with holding owner & thread to steer.
    monkeypatch.setenv("T3CODE_THREAD_ID", "worker-b")
    peer_conflict: Doc = {
        "cwd": str(repo),
        "hook_event_name": "PreToolUse",
        "tool_name": "Edit",
        "tool_input": {"file_path": "src/app.py"},
    }
    deny = team_gate.handle(store, peer_conflict, policy, "codex", "PreToolUse")
    deny_text = json.dumps(deny)
    assert "deny" in deny_text and "worker-a" in deny_text and "src/app.py" in deny_text

    # 4) Second peer editing a DIFFERENT file PASSES and auto-claims its own file.
    peer_other: Doc = {
        "cwd": str(repo),
        "hook_event_name": "PreToolUse",
        "tool_name": "Edit",
        "tool_input": {"file_path": "src/other.py"},
    }
    assert team_gate.handle(store, peer_other, policy, "codex", "PreToolUse") == {}

    # 5) Outside-repo scratch writes, questions, previews, web search, browser/device tools ALL pass.
    allowed_tools: list[tuple[str, Doc]] = [
        ("write_file", {"Path": str(outside / "scratch.md")}),
        ("search_web", {"query": "python wal"}),
        ("ask_question", {}),
        ("update_steps", {"steps": []}),
        ("manage_task", {"Action": "list"}),
        ("preview_status", {}),
        ("device_list", {}),
        ("request_secret", {}),
        ("run_command", {"CommandLine": "harness creds status"}),
        ("run_command", {"CommandLine": "harness hooks team status"}),
    ]
    for tname, targs in allowed_tools:
        ev: Doc = {
            "cwd": str(repo),
            "hook_event_name": "PreToolUse",
            "tool_name": tname,
            "tool_input": targs,
        }
        assert team_gate.handle(store, ev, policy, "codex", "PreToolUse") == {}, tname


def test_immutable_global_hooks_and_codex_trust_hash_stability(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    conf = _setup_env(tmp_path, monkeypatch)
    repo_a = tmp_path / "repo-a"
    repo_b = tmp_path / "repo-b"
    _init_project(conf, repo_a)
    _init_project(conf, repo_b)

    def apply_hooks(args: list[str]) -> None:
        assert main(["hooks", "team", *args]) == 0
        out = capsys.readouterr().out
        match = re.search(r"--apply-sha256 ([a-f0-9]{64})", out)
        assert match is not None, out
        # Exit 3 is expected when Codex reports pending native trust on a fresh CODEX_HOME.
        assert main(["hooks", "team", *args, "--apply-sha256", match.group(1)]) in (
            0,
            3,
        )
        capsys.readouterr()

    # Seed an unrelated inbox hook in Codex hooks.json to prove it is never touched.
    codex_hooks = conf.home / ".codex" / "hooks.json"
    codex_hooks.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CODEX_HOME", str(conf.home / ".codex"))
    unrelated_hook = {
        "matcher": ".*",
        "hooks": [{"type": "command", "command": "/usr/bin/true # keep-unrelated"}],
    }
    codex_hooks.write_text(
        json.dumps({"hooks": {"PreToolUse": [unrelated_hook]}}, indent=2)
    )

    apply_hooks(["add", "--workspace", str(repo_a), "--mode", "conflict"])
    first_codex = json.loads(codex_hooks.read_text())
    # Must contain unrelated hook + exactly ONE global team dispatcher per event.
    assert first_codex["hooks"]["PreToolUse"][0] == unrelated_hook
    team_cmds_1 = [
        h["hooks"][0]["command"]
        for ev in inbox.EVENTS
        for h in first_codex["hooks"][ev]
        if team_hooks.GLOBAL_MARKER in h["hooks"][0]["command"]
    ]
    assert len(team_cmds_1) == len(inbox.EVENTS)
    assert all(str(repo_a) not in c and "conflict" not in c for c in team_cmds_1)

    # Check live Codex app-server hooks/list hashes if codex CLI is installed.
    def codex_hashes() -> dict[str, str] | None:
        if not shutil.which("codex"):
            return None
        rows = codex.listings(conf.home / ".codex", [repo_a])
        hashes: dict[str, str] = {}
        for row in rows:
            for item in row["hooks"]:
                if team_hooks.GLOBAL_MARKER in item.get("command", ""):
                    hashes[str(item["key"])] = str(item["currentHash"])
        return hashes

    hashes_before = codex_hashes()

    # Enroll repo_b in guard mode, switch repo_a to notify, then back to conflict, then remove repo_b.
    apply_hooks(["add", "--workspace", str(repo_b), "--mode", "guard"])
    apply_hooks(["add", "--workspace", str(repo_a), "--mode", "notify"])
    apply_hooks(["add", "--workspace", str(repo_a), "--mode", "conflict"])
    assert main(["hooks", "team", "remove", "--workspace", str(repo_b), "--apply"]) == 0
    capsys.readouterr()

    second_codex = json.loads(codex_hooks.read_text())
    assert second_codex == first_codex  # Byte-for-byte identical hooks.json!
    if hashes_before is not None:
        assert len(hashes_before) == len(inbox.EVENTS)
        assert codex_hashes() == hashes_before


def test_wal_concurrency_0600_sidecars_and_v4_to_v5_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conf = _setup_env(tmp_path, monkeypatch)
    repo = tmp_path / "wal-repo"
    store = _init_project(conf, repo)

    # Simulate an older v4 database by downgrading user_version and dropping v5 columns.
    with contextlib.closing(sqlite3.connect(store.file)) as raw:
        raw.execute("PRAGMA user_version=4")
        raw.execute("ALTER TABLE project DROP COLUMN standby_meta")
        raw.execute("ALTER TABLE project DROP COLUMN role_policy")
        raw.execute("ALTER TABLE outbox DROP COLUMN next_retry_at")
        raw.execute("ALTER TABLE tasks DROP COLUMN auto_claimed")
        raw.commit()

    # Opening with write=True migrates cleanly back to schema 5 with WAL enabled.
    with store.open(write=True) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 5
        assert db.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"

    # Stress-test 10 parallel threads issuing 100 concurrent hook + write operations.
    policy = team_hooks.plan(conf, repo, [], "conflict", "summary")

    def worker(idx: int) -> bool:
        ev: Doc = {
            "cwd": str(repo),
            "hook_event_name": "PreToolUse",
            "tool_name": "Edit",
            "tool_input": {"file_path": f"src/file_{idx % 10}.py"},
        }
        team_gate.handle(store, ev, policy, "codex", "PreToolUse")
        return True

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(worker, range(100)))
    assert all(results)

    # Verify DB and any WAL/SHM sidecars are strictly 0600.
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(store.file) + suffix)
        if os.path.lexists(p):
            assert stat.S_IMODE(p.lstat().st_mode) == 0o600


def test_auto_register_delta_delivery_backoff_version_and_role_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conf = _setup_env(tmp_path, monkeypatch)
    t0 = 1_800_000_000
    timer = clock.ManualClock(t0 * 10**9)
    repo = tmp_path / "delivery-repo"
    store = _init_project(conf, repo, timer=timer)

    assert delivery.compatible_version(b"t3 v0.1.16\n", "0.1.16") is True
    assert delivery.compatible_version(b"t3 v0.1.19\n", "0.1.16") is True
    assert delivery.compatible_version(b"t3 v0.2.0\n", "0.1.16") is False

    # Enable delivery + cross-provider role policy as active lead (no --operator needed!).
    rp: Doc = {
        "cross_provider_review": True,
        "allowed_models": [
            {"provider": "codex", "model": "model-a", "efforts": ["high"]},
            {"provider": "antigravity", "model": "model-b", "efforts": ["high"]},
        ],
        "role_models": {
            "writer": {
                "provider": "codex",
                "model": "model-a",
                "options": {"effort": "high"},
            },
            "reviewer": {
                "provider": "antigravity",
                "model": "model-b",
                "options": {"effort": "high"},
            },
        },
    }
    engine.execute(
        store,
        LEAD,
        {
            "generation": 1,
            "op": "settings",
            "position": 1,
            "request": "s1",
            "delivery": True,
            "routing": "linked",
            "model": "model-a",
            "provider": "codex",
            "role_policy": rp,
        },
    )

    # Historical work BEFORE worker auto-registers should NOT be resent as historical noise!
    hist = engine.execute(
        store,
        LEAD,
        {
            "generation": 1,
            "op": "work",
            "id": "historical",
            "request": "h1",
            "owner": WORKER_A,
            "reviewer": REVIEWER,
            "objective": "SECRET_RAW_OBJECTIVE_DO_NOT_LEAK",
            "done_when": "Done",
        },
    )
    with store.open(write=True) as db:
        assert updates.auto_register(View(store, db, WORKER_A), "worker-a") is True
        assert (
            updates.auto_register(View(store, db, REVIEWER), "reviewer-thread") is True
        )

    # Nothing queued for historical events prior to auto_register!
    sent_payloads: list[Doc] = []

    def transport(req: Doc) -> Doc:
        sent_payloads.append(req)
        return {
            "items": [
                {
                    "threadId": n["threadId"],
                    "outcome": "deferred",
                    "state": "waiting",
                }
                for n in req["notices"]
            ]
        }

    empty_relay = delivery.relay(store, LEAD, transport=transport)
    assert (
        sum(empty_relay[k] for k in ("steered", "queued", "deferred", "uncertain")) == 0
    )

    # New submission triggers concise, leak-free, role-aware delta to REVIEWER (and withholds objective/result).
    engine.refresh(store, WORKER_A, "historical")
    engine.execute(
        store,
        WORKER_A,
        {
            "generation": 1,
            "op": "apply",
            "id": "historical",
            "version": hist["version"],
            "request": "ap1",
            "note": "Applied",
            "evidence": "ok",
            "stance": "retain",
        },
    )
    engine.execute(
        store,
        WORKER_A,
        {
            "generation": 1,
            "op": "submit",
            "id": "historical",
            "version": hist["version"],
            "request": "sb1",
            "result": "AUTHOR_CONCLUSION_SECRET",
            "evidence": "ok",
        },
    )
    first_try = delivery.relay(store, LEAD, transport=transport, respect_backoff=True)
    assert first_try["deferred"] == 1
    assert len(sent_payloads) == 1 and sent_payloads[0]["inspect"] is True

    # Immediately retrying with respect_backoff=True respects next_retry_at (0 attempts).
    second_try = delivery.relay(store, LEAD, transport=transport, respect_backoff=True)
    assert (
        sum(second_try[k] for k in ("steered", "queued", "deferred", "uncertain")) == 0
    )

    # Advancing clock past backoff window allows live delivery with concise, leak-free, role-aware delta!
    timer.set((t0 + 60) * 10**9)
    delivered_payloads: list[Doc] = []

    def live_transport(req: Doc) -> Doc:
        delivered_payloads.append(req)
        if req["inspect"]:
            return {
                "items": [
                    {"threadId": n["threadId"], "verified": True, "status": "running"}
                    for n in req["notices"]
                ]
            }
        return {
            "items": [
                {
                    "threadId": n["threadId"],
                    "delivery": "steered",
                    "runId": "r1",
                    "messageId": "m1",
                }
                for n in req["notices"]
            ]
        }

    third_try = delivery.relay(
        store, LEAD, transport=live_transport, respect_backoff=True
    )
    assert third_try["steered"] == 1
    send_req = [p for p in delivered_payloads if not p["inspect"]][0]
    body_text = send_req["notices"][0]["text"]
    assert "SECRET_RAW_OBJECTIVE_DO_NOT_LEAK" not in body_text
    assert "AUTHOR_CONCLUSION_SECRET" not in body_text
    assert "historical" in body_text

    # Verify cross-provider review dispatch selects distinct reviewer provider/model!
    t_row = engine.execute(
        store,
        LEAD,
        {
            "generation": 1,
            "op": "work",
            "id": "pair-task",
            "request": "pt1",
            "owner": WORKER_A,
            "objective": "Needs cross-provider review",
            "done_when": "Reviewed",
        },
    )
    with store.open() as db:
        v = View(store, db, LEAD)
        writer_target = threads.role_target(v.meta, "writer")
        reviewer_target = threads.role_target(
            v.meta,
            "reviewer",
            writer_target=(
                str(writer_target["providerInstanceId"]),
                str(writer_target["model"]),
            ),
        )
        assert writer_target["providerInstanceId"] == "codex"
        assert reviewer_target["providerInstanceId"] == "antigravity"
        assert (
            writer_target["providerInstanceId"] != reviewer_target["providerInstanceId"]
        )
        assert t_row["version"] > 0


def test_audit_regressions_dispatch_fail_open_lease_join_uv_colophon_and_wording(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import io
    import sys

    from harness_cli import team as team_cli
    from harness_guardd import team_tools

    conf = _setup_env(tmp_path, monkeypatch)
    t0 = 1_800_000_000
    timer = clock.ManualClock(t0 * 10**9)

    # 1) _dispatch_main never denies unrelated workspaces or notify-mode workspaces,
    #    and fails open with a stderr diagnostic in conflict mode on unexpected errors.
    unrelated = tmp_path / "unrelated-project"
    unrelated.mkdir(parents=True, exist_ok=True)
    notify_repo = tmp_path / "notify-repo"
    conflict_repo = tmp_path / "conflict-repo"
    guard_repo = tmp_path / "guard-repo"
    _init_project(conf, notify_repo, timer=timer)
    conflict_store = _init_project(conf, conflict_repo, timer=timer)
    _init_project(conf, guard_repo, timer=timer)

    notify_policy = team_hooks.plan(conf, notify_repo, [], "notify", "signals")
    conflict_policy = team_hooks.plan(conf, conflict_repo, [], "conflict", "summary")
    guard_policy = team_hooks.plan(conf, guard_repo, [], "guard", "summary")
    from harness_cli import hooks as hooks_cli
    from harness_core import files as core_files

    conf.ensure_config_dir(conf.config / team_gate.FEATURE)
    for repo_dir, pol in (
        (notify_repo, notify_policy),
        (conflict_repo, conflict_policy),
        (guard_repo, guard_policy),
    ):
        core_files.atomic_write(
            team_gate.policy_file(conf, repo_dir),
            hooks_cli.encode(
                {"policy": pol, "sha256": hooks_cli.sha(hooks_cli.encode(pol))}
            ),
        )

    def run_dispatch(payload: bytes) -> tuple[str, str]:
        fake_stdin = io.TextIOWrapper(io.BytesIO(payload))
        monkeypatch.setattr(sys, "stdin", fake_stdin)
        monkeypatch.setattr(
            sys, "argv", ["team_gate", "--dispatch", "codex", "PreToolUse"]
        )
        team_gate.main()
        cap = capsys.readouterr()
        return cap.out.strip(), cap.err.strip()

    # Malformed stdin / unrelated workspace must NEVER deny.
    out_bad, _ = run_dispatch(b"{not-json")
    assert out_bad == "{}"
    out_unrel, _ = run_dispatch(
        json.dumps(
            {
                "cwd": str(unrelated),
                "hook_event_name": "PreToolUse",
                "tool_name": "Edit",
                "tool_input": {"file_path": "foo.py"},
            }
        ).encode()
    )
    assert out_unrel == "{}"

    # Force internal exception inside handle(): conflict fails OPEN, guard fails CLOSED.
    def boom(*_args: object, **_kwargs: object) -> Doc:
        raise RuntimeError("simulated internal failure")

    real_handle = team_gate.handle
    monkeypatch.setattr(team_gate, "handle", boom)

    out_notify, _ = run_dispatch(
        json.dumps(
            {
                "cwd": str(notify_repo),
                "hook_event_name": "PreToolUse",
                "tool_name": "Edit",
                "tool_input": {"file_path": "x.py"},
            }
        ).encode()
    )
    assert out_notify == "{}"

    out_conflict, err_conflict = run_dispatch(
        json.dumps(
            {
                "cwd": str(conflict_repo),
                "hook_event_name": "PreToolUse",
                "tool_name": "Edit",
                "tool_input": {"file_path": "x.py"},
            }
        ).encode()
    )
    assert out_conflict == "{}"
    assert "failing open" in err_conflict

    out_guard, _ = run_dispatch(
        json.dumps(
            {
                "cwd": str(guard_repo),
                "hook_event_name": "PreToolUse",
                "tool_name": "Edit",
                "tool_input": {"file_path": "x.py"},
            }
        ).encode()
    )
    assert "deny" in out_guard
    monkeypatch.setattr(team_gate, "handle", real_handle)

    # 2) Auto-claim 30-minute inactivity lease expires cleanly for finished threads,
    #    stays fresh on re-edit, and NEVER expires explicit lead/planned claims.
    monkeypatch.setenv("T3CODE_THREAD_ID", "worker-a")
    ev_a: Doc = {
        "cwd": str(conflict_repo),
        "hook_event_name": "PreToolUse",
        "tool_name": "Edit",
        "tool_input": {"file_path": "src/lease.py"},
    }
    assert (
        team_gate.handle(conflict_store, ev_a, conflict_policy, "codex", "PreToolUse")
        == {}
    )

    # 10 min later: worker-b is blocked.
    timer.set((t0 + 600) * 10**9)
    monkeypatch.setenv("T3CODE_THREAD_ID", "worker-b")
    deny_b = team_gate.handle(
        conflict_store, ev_a, conflict_policy, "codex", "PreToolUse"
    )
    assert "deny" in json.dumps(deny_b)

    # 15 min after start: worker-a edits again -> refreshes lease to t0 + 900.
    timer.set((t0 + 900) * 10**9)
    monkeypatch.setenv("T3CODE_THREAD_ID", "worker-a")
    assert (
        team_gate.handle(conflict_store, ev_a, conflict_policy, "codex", "PreToolUse")
        == {}
    )

    # 35 min after start (20 min since touch): worker-b is STILL blocked.
    timer.set((t0 + 2100) * 10**9)
    monkeypatch.setenv("T3CODE_THREAD_ID", "worker-b")
    assert "deny" in json.dumps(
        team_gate.handle(conflict_store, ev_a, conflict_policy, "codex", "PreToolUse")
    )

    # 50 min after start (35 min since touch >= 30 min lease): worker-b succeeds and reclaims!
    timer.set((t0 + 3000) * 10**9)
    assert (
        team_gate.handle(conflict_store, ev_a, conflict_policy, "codex", "PreToolUse")
        == {}
    )

    # Explicit lead claim NEVER expires even after 48 hours.
    engine.execute(
        conflict_store,
        LEAD,
        {
            "generation": 1,
            "op": "work",
            "id": "durable-claim",
            "request": "dc1",
            "owner": WORKER_A,
            "claims": ["path:src/durable.py"],
            "objective": "Durable task",
            "done_when": "Verified",
        },
    )
    timer.set((t0 + 48 * 3600) * 10**9)
    ev_durable: Doc = {
        "cwd": str(conflict_repo),
        "hook_event_name": "PreToolUse",
        "tool_name": "Edit",
        "tool_input": {"file_path": "src/durable.py"},
    }
    assert "deny" in json.dumps(
        team_gate.handle(
            conflict_store, ev_durable, conflict_policy, "codex", "PreToolUse"
        )
    )

    # 3) uv run --no-sync --directory / -C / --project allowed in team_tools.control()
    #    and Colophon tools are never blocked by an unrelated paused selected task.
    for cmd_line in (
        "uv run --no-sync --directory /tmp/example harness team status",
        "uv run -C /tmp/example --no-sync harness team refresh",
        "uv run --project=/tmp/example --no-sync harness hooks team status",
    ):
        assert team_tools.control("run_command", {"CommandLine": cmd_line}) is True

    # Pause durable-claim and select it under worker-a; Colophon tools must STILL pass in conflict mode!
    engine.refresh(conflict_store, WORKER_A, "durable-claim")
    with conflict_store.open() as db:
        dv = View(conflict_store, db, LEAD).one("durable-claim")["version"]
    engine.execute(
        conflict_store,
        LEAD,
        {
            "generation": 1,
            "op": "pause",
            "id": "durable-claim",
            "version": dv,
            "request": "ps1",
            "reason": "Hold local code",
        },
    )
    monkeypatch.setenv("T3CODE_THREAD_ID", "worker-a")
    for cname, cargs in (
        ("publish_site", {"site": "example"}),
        ("create_site", {"slug": "example"}),
        ("upload_asset", {"file": "a.png"}),
        ("run_command", {"CommandLine": "colophon site publish example"}),
    ):
        cev: Doc = {
            "cwd": str(conflict_repo),
            "hook_event_name": "PreToolUse",
            "tool_name": cname,
            "tool_input": cargs,
        }
        assert (
            team_gate.handle(
                conflict_store, cev, conflict_policy, "codex", "PreToolUse"
            )
            == {}
        ), cname

    # 4) Cross-provider split() -> join() roundtrip persists expected_provider/expected_model
    #    and validates reviewer cleanly without team_thread_origin mismatch!
    rp: Doc = {
        "cross_provider_review": True,
        "allowed_models": [
            {"provider": "codex", "model": "model-a"},
            {"provider": "antigravity", "model": "model-b"},
        ],
    }
    with conflict_store.open() as db:
        cur_pos = View(conflict_store, db, LEAD).meta["updated"]
    engine.execute(
        conflict_store,
        LEAD,
        {
            "generation": 1,
            "op": "settings",
            "position": cur_pos,
            "request": "rp-join",
            "routing": "linked",
            "provider": "codex",
            "model": "model-a",
            "role_policy": rp,
        },
    )
    w_task = engine.execute(
        conflict_store,
        LEAD,
        {
            "generation": 1,
            "op": "work",
            "id": "cross-rev",
            "request": "cr1",
            "owner": WORKER_A,
            "objective": "Needs cross-provider review",
            "done_when": "Reviewed",
        },
    )

    def enabled_true(_v: View) -> bool:
        return True

    prompt_box: list[str] = []

    def split_and_join_client(payload: Doc) -> Doc:
        if payload.get("purpose") == "lead":
            return {
                "actor": LEAD,
                "projectId": "proj-1",
                "run": digest("lead-run"),
                "provider": "codex",
                "model": "model-a",
            }
        if payload.get("purpose") == "join":
            return {
                "actor": actor_for_thread(str(payload["threadId"])),
                "projectId": "proj-1",
                "run": digest("rev-run"),
                "sender": LEAD,
                "provider": "antigravity",
                "model": "model-b",
                "prompt": digest(prompt_box[0]),
            }
        raise AssertionError(f"Unexpected transport payload: {payload}")

    def client_factory(_s: Store, _pid: str) -> delivery.Transport:
        return split_and_join_client

    monkeypatch.setattr(threads, "enabled", enabled_true)
    monkeypatch.setattr(delivery, "client", client_factory)
    monkeypatch.setenv("T3CODE_THREAD_ID", "lead-thread")
    pkt = threads.split(
        conflict_store,
        LEAD,
        1,
        "rev-launch",
        [("cross-rev", w_task["version"])],
        roles={"cross-rev": "reviewer"},
    )
    effect_id = str(pkt["effects"][0])
    prompt_box.append(str(pkt["arguments"]["message"]))
    assert pkt["arguments"]["modelSelection"]["instanceId"] == "antigravity"
    assert pkt["arguments"]["modelSelection"]["model"] == "model-b"

    # Reviewer joins with antigravity/model-b -> SUCCEEDS (no team_thread_origin mismatch!).
    rev_thread = f"mcp:launch:{effect_id[:12]}"
    monkeypatch.setenv("T3CODE_THREAD_ID", rev_thread)
    joined = threads.join(conflict_store, actor_for_thread(rev_thread), effect_id)
    assert joined["id"] == "cross-rev" and joined["role"] == "reviewer"

    # 5) Wording check: transfer_due never freezes and never asks user for --operator extend.
    assert "NOT frozen" in team_gate.CHECK_IN
    assert "Never ask the user to run --operator extend" in team_gate.CHECK_IN
    assert "does not freeze work" in team_cli.SUGGESTIONS["handover"]
    assert (
        "Never ask the user to run --operator extend"
        in team_cli.SUGGESTIONS["handover"]
    )


def test_notify_mode_registers_zero_pre_tool_use_and_vacates_on_downgrade(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import io
    import sys

    conf = _setup_env(tmp_path, monkeypatch)
    repo_a = tmp_path / "advisory-a"
    repo_b = tmp_path / "conflict-b"
    _init_project(conf, repo_a)
    _init_project(conf, repo_b)

    def apply_hooks(args: list[str]) -> None:
        assert main(["hooks", "team", *args]) == 0
        out = capsys.readouterr().out
        match = re.search(r"--apply-sha256 ([a-f0-9]{64})", out)
        assert match is not None, out
        assert main(["hooks", "team", *args, "--apply-sha256", match.group(1)]) in (
            0,
            3,
        )
        capsys.readouterr()

    claude_path = conf.home / ".claude" / "settings.json"
    codex_path = conf.home / ".codex" / "hooks.json"
    acp_path = (
        conf.home
        / ".t3"
        / "userdata"
        / "providers"
        / "antigravity"
        / "example"
        / "config"
        / "hooks.json"
    )
    unrelated = {
        "matcher": ".*",
        "hooks": [{"type": "command", "command": "/usr/bin/true # keep-me"}],
    }
    codex_path.write_text(json.dumps({"hooks": {"PreToolUse": [unrelated]}}, indent=2))

    # 1) Advisory-only notify mode registers ZERO PreToolUse hooks across ALL 3 providers.
    apply_hooks(["add", "--workspace", str(repo_a), "--mode", "notify"])
    claude_doc = json.loads(claude_path.read_text())
    codex_doc = json.loads(codex_path.read_text())
    acp_doc = json.loads(acp_path.read_text())

    assert "PreToolUse" not in claude_doc["hooks"]
    assert set(claude_doc["hooks"]) == {
        "SessionStart",
        "UserPromptSubmit",
        "PostToolUse",
    }
    assert codex_doc["hooks"]["PreToolUse"] == [unrelated]
    assert {"SessionStart", "UserPromptSubmit", "PostToolUse"} <= set(
        codex_doc["hooks"]
    )
    assert not any("PreToolUse" in k for k in acp_doc)
    assert set(acp_doc) == {
        f"{team_hooks.GLOBAL_MARKER}-SessionStart",
        f"{team_hooks.GLOBAL_MARKER}-PreInvocation",
    }

    # Live context/delta hints STILL work on SessionStart in advisory-only notify mode!
    monkeypatch.setenv("T3CODE_THREAD_ID", "lead-thread")
    fake_stdin = io.TextIOWrapper(
        io.BytesIO(
            json.dumps({"cwd": str(repo_a), "hook_event_name": "SessionStart"}).encode()
        )
    )
    monkeypatch.setattr(sys, "stdin", fake_stdin)
    monkeypatch.setattr(
        sys, "argv", ["team_gate", "--dispatch", "claude", "SessionStart"]
    )
    team_gate.main()
    ctx_out = capsys.readouterr().out
    assert "Harness lead generation 1" in ctx_out

    # 2) Enrolling repo_b in conflict mode adds global PreToolUse; removing repo_b vacates it again!
    apply_hooks(["add", "--workspace", str(repo_b), "--mode", "conflict"])
    assert team_hooks.GLOBAL_MARKER in json.dumps(
        json.loads(claude_path.read_text())["hooks"]["PreToolUse"]
    )
    assert f"{team_hooks.GLOBAL_MARKER}-PreToolUse" in json.loads(acp_path.read_text())

    assert main(["hooks", "team", "remove", "--workspace", str(repo_b), "--apply"]) == 0
    capsys.readouterr()
    assert "PreToolUse" not in json.loads(claude_path.read_text())["hooks"]
    assert team_hooks.GLOBAL_MARKER not in json.dumps(
        json.loads(codex_path.read_text())["hooks"]["PreToolUse"]
    )
    assert json.loads(codex_path.read_text())["hooks"]["PreToolUse"][0] == unrelated
    assert f"{team_hooks.GLOBAL_MARKER}-PreToolUse" not in json.loads(
        acp_path.read_text()
    )
    assert "SessionStart" in json.loads(claude_path.read_text())["hooks"]
