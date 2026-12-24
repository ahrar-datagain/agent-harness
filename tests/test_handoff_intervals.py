"""Public handoff contract, recovery, and event cost in isolated state roots."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from harness_cli import main
from harness_core import (
    compact,
    context_pack,
    gc,
    handoff,
    handoff_interval,
    leak,
    locks,
    paths,
    radar,
    receipts,
    telemetry,
    work,
)
from harness_core.errors import HarnessError

type Row = dict[str, Any]


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("T3CODE_THREAD_ID", "outgoing")
    ws = tmp_path / "project"
    ws.mkdir()
    monkeypatch.chdir(ws)
    return ws


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Dev",
            "-c",
            "user.email=dev@example.com",
            *args,
        ],
        capture_output=True,
        check=True,
        text=True,
        timeout=5,
    ).stdout.strip()


def init(repo: Path) -> None:
    git(repo, "init", "-q", "-b", "main")
    git(repo, "remote", "add", "origin", str(repo.parent / "offline"))
    git(repo, "commit", "-q", "--allow-empty", "-m", "base")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")


@pytest.fixture
def run(capsys: pytest.CaptureFixture[str]) -> Callable[..., Row]:
    def invoke(*args: str, expected: int = 0) -> Row:
        status = main(["work", "handoff", *args, "--json"])
        result = capsys.readouterr()
        assert status == expected, result
        return json.loads(result.out)

    return invoke


def test_check_reads_only(workspace: Path, run: Callable[..., Row]) -> None:
    init(workspace)
    config = paths.resolve()
    initial = run("--check")
    assert initial["safe"] and not initial["reasons"] and initial["scope"] == "local"
    assert initial["remote"] == [
        dict(repo="project", verified=False, last_fetch_age_s=None)
    ]
    locks.acquire_lock(config, workspace, radar.current_actor(), "deploy")
    assert run("--check", expected=3) == {
        **initial,
        "safe": False,
        "reasons": [{"code": "lock_held", "subject": "deploy"}],
    }
    for name in ("handoffs", "telemetry.sqlite3", "context-cache", "radar/watchdog"):
        assert not (config.state / name).exists()


def test_handoff_uses_workspace_ancestry(
    workspace: Path, run: Callable[..., Row]
) -> None:
    from harness_core import parity

    init(workspace)
    git(
        workspace,
        "branch",
        "topic",
        git(workspace, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "other"),
    )
    with patch.object(
        parity, "patch_matches", side_effect=AssertionError("unexpected patch walk")
    ):
        result = run("--check", expected=3)
        assert [r["code"] for r in result["reasons"]] == ["unowned_leftover"]
        state = handoff.collect_state(
            paths.resolve(), workspace, radar.current_actor(), full=True
        )
    assert state["parity"]["topic_comparison"] == "ancestry"
    assert handoff.safe_point(state)["reasons"] == result["reasons"]


def test_handoff_parity_reason_is_actionable(
    workspace: Path, run: Callable[..., Row]
) -> None:
    init(workspace)
    git(workspace, "switch", "--detach")
    git(workspace, "update-ref", "-d", "refs/remotes/origin/main")
    verdict = run("--check", expected=3)
    reason = next(r for r in verdict["reasons"] if r["code"] == "parity_not_ready")
    assert reason["cause"] == "parity_line_missing"
    assert "remote -v" in reason["next_command"]
    text = handoff.describe_verdict(verdict)
    assert "parity_line_missing" in text and "remote -v" in text


def test_all_reasons_and_explicit_carry() -> None:
    repo: Row = dict(
        repo="app",
        head_oid="a",
        line_oid="b",
        branch="main",
        line="origin/main",
        ahead=1,
        behind=2,
        stash_count=1,
        dirty=[dict(path="src", owners=["outgoing", "peer", "other"])],
    )
    state: Row = dict(
        thread_id="outgoing",
        unavailable=[],
        threads=[dict(thread_id="peer"), dict(thread_id="other")],
        locks=[dict(owner_thread="outgoing", name="publish")],
        migrations=[dict(owner_thread="outgoing", repo="app", revision="002")],
        work=[
            dict(thread_id="outgoing", id="W1", between=True),
            dict(thread_id="peer", id="W2", between=True),
        ],
        parity=dict(complete=True, ready=True, issues=[], repos=[repo]),
    )
    result = handoff.safe_point(state, in_flight=["peer"])
    assert {r["code"] for r in result["reasons"]} == {
        "work_between_verify_and_done",
        "self_dirty",
        "peer_not_listed",
        "lock_held",
        "migration_reserved",
        "ahead",
        "behind",
        "unowned_leftover",
    }
    repo.update(
        ahead=0,
        behind=0,
        stash_count=0,
        line_oid="a",
        dirty=[dict(path="src", owners=["peer"])],
    )
    state.update(locks=[], migrations=[], threads=[dict(thread_id="peer")])
    assert handoff.safe_point(state, in_flight=["peer"], carry=["W1"])["safe"]
    for invalid in (["W2"], ["W1", "W1"], ["unknown"]):
        with pytest.raises(HarnessError):
            handoff.safe_point(state, carry=invalid)
    repo.update(line_oid=None, behind=None)
    assert not handoff.safe_point(state, in_flight=["peer"], carry=["W1"])["safe"]
    state["parity"].update(
        ready=False,
        complete=False,
        issues=[{"code": "parity_no_repositories"}],
        repos=[],
    )
    assert handoff.safe_point(state, in_flight=["peer"], carry=["W1"])["safe"]


def test_strict_missing_table(workspace: Path) -> None:
    cfg = paths.resolve()
    with locks.open_db(cfg, workspace, write=True) as db:
        db.execute("DROP TABLE resource_locks")
        db.execute("DROP TABLE migration_slots")
    for reader in (locks.list_locks, locks.list_migrations):
        assert reader(cfg, workspace) == []
        with pytest.raises(sqlite3.Error):
            reader(cfg, workspace, strict=True)


def test_atomic_rotation_and_unsafe_destination(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = paths.resolve()

    def save(n: int) -> Path:
        return handoff.save_packet(
            cfg,
            workspace,
            {"ok": True, "leak_hits": [], "draft": n % 2 == 0, "markdown": str(n)},
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        written = list(pool.map(save, range(10)))
    latest = handoff.latest_packet(cfg, workspace)
    assert latest and latest in written
    assert latest.stat().st_mode & 0o777 == 0o600
    assert latest.parent.stat().st_mode & 0o777 == 0o700
    assert len(set(written)) == 10
    assert sum(p.exists() for p in written) == 8
    assert latest.read_text() == str(written.index(latest))
    assert handoff.latest_packet(cfg, workspace.parent / "different") is None
    latest.unlink()
    with pytest.raises(HarnessError):
        handoff.latest_packet(cfg, workspace)
    init(workspace)
    monkeypatch.setenv("XDG_STATE_HOME", str(workspace / "hidden"))
    with pytest.raises(HarnessError):
        handoff.save_packet(
            paths.resolve(),
            workspace,
            {"ok": True, "leak_hits": [], "draft": False, "markdown": "private"},
        )
    assert not (workspace / "hidden").exists()


def seed_work(ws: Path, n: int) -> None:
    with work.open_db(paths.resolve(), ws, write=True) as db:
        db.execute(
            """INSERT INTO work_items(id,title,thread_id,active_contract_gen,last_receipt_id,created_at,updated_at)
                   SELECT value,'Example','outgoing',2,'old',1,2 FROM json_each(?)""",
            (json.dumps([f"W{i}" for i in range(n)]),),
        )
        db.execute(
            "INSERT INTO work_contracts(work_id,generation,created_at) SELECT id,2,1 FROM work_items"
        )
        db.execute(
            "INSERT INTO work_criteria(work_id,generation,code,text,created_at) SELECT id,2,'A','Check',1 FROM work_items"
        )
        db.execute("""INSERT INTO proof_attempts(attempt_id,work_id,generation,criterion_code,evidence_kind,ok,created_at)
                   SELECT id,id,2,'A','manual',1,3 FROM work_items""")
        db.execute("""INSERT INTO proof_attempts(attempt_id,work_id,generation,criterion_code,evidence_kind,ok,created_at)
                   SELECT 'retry'||id,id,2,'A','manual',0,3 FROM work_items""")
        db.execute(
            "INSERT INTO work_events(work_id,kind,created_at) SELECT id,'verify',2 FROM work_items"
        )


@pytest.mark.parametrize(
    ("items", "criteria", "analyzed"),
    [(1, 1, False), (1, 1000, False), (1000, 1000, False), (1, 1, True)],
)
def test_latest_live_waiver_uses_criterion_index(
    workspace: Path, items: int, criteria: int, analyzed: bool
) -> None:
    cfg = paths.resolve()
    seed_work(workspace, items)
    with work.open_db(cfg, workspace, write=True) as db:
        db.execute(
            """INSERT INTO work_criteria(work_id,generation,code,text,created_at)
               SELECT 'W0',2,'A'||value,'Evidence',1 FROM json_each(?)""",
            (json.dumps(list(range(criteria - items))),),
        )
        # Two live ties, then a later revoked waiver and an expired one.
        db.execute("""INSERT INTO proof_waivers(waiver_id,work_id,generation,criterion_code,
                         approved_by,reason,expires_at,revoked_at,created_at)
                      SELECT c.work_id||':'||c.code||':'||j.value,c.work_id,c.generation,
                         c.code,'peer','reason',CASE WHEN j.value=3 THEN 10 ELSE 42+j.value END,
                         j.value=2,max(1,j.value)
                      FROM work_criteria c CROSS JOIN json_each('[0,1,2,3]') j""")
        if analyzed:
            db.execute(
                """INSERT INTO proof_waivers(waiver_id,work_id,generation,criterion_code,
                         approved_by,reason,expires_at,created_at)
                   SELECT 'old'||value,'W0',2,'A','peer','why',100,0 FROM json_each(?)
                   UNION ALL
                   SELECT 'other'||value,'W0',9,'B','peer','why',100,0 FROM json_each(?)""",
                (json.dumps(list(range(1000))),) * 2,
            )
            db.execute("ANALYZE")
    statements: list[str] = []
    connect = sqlite3.connect

    def trace(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        db = connect(*args, **kwargs)
        db.set_trace_callback(statements.append)
        return db

    with patch("sqlite3.connect", side_effect=trace):
        rows = handoff._open_work(cfg, workspace, 10, True)  # pyright: ignore[reportPrivateUsage]
    evidence = [c for row in rows for c in row["criteria"]]
    assert len(rows) == items and len(evidence) == criteria
    assert all(c["proof"] == "waived" and c["waived_until"] == 43 for c in evidence)
    assert len(statements) == 6  # Includes connection setup and the read transaction.
    query = next(q for q in statements if "AS contract_status" in q)
    with work.open_db(cfg, workspace) as db:
        plan = [(r[1], r[3]) for r in db.execute("EXPLAIN QUERY PLAN " + query)]
    print(items, criteria, analyzed, len(statements), plan)
    # A single outer sort of the returned rows is independent of waiver history.
    assert not any(parent and "TEMP B-TREE" in detail for parent, detail in plan)
    assert any(
        "proof_waivers_lookup" in detail and "criterion_code=?" in detail
        for _, detail in plan
    )


def test_missing_waiver_index_is_unavailable_work(
    workspace: Path, run: Callable[..., Row]
) -> None:
    seed_work(workspace, 1)
    with work.open_db(paths.resolve(), workspace, write=True) as db:
        db.execute("DROP INDEX proof_waivers_lookup")
    packet = run("--lead", expected=3)
    assert {"code": "state_unavailable", "subject": "work"} in packet["safe_point"][
        "reasons"
    ]
    assert not packet["ok"] and "saved_path" not in packet


def test_lifecycle_and_fixed_query_count(tmp_path: Path, workspace: Path) -> None:
    counts: list[int] = []
    cfg = paths.resolve()
    for n in (1, 1000):
        ws = tmp_path / f"ws{n}"
        ws.mkdir()
        seed_work(ws, n)
        with receipts.open_db(cfg, ws, write=True) as db:
            db.execute("""INSERT INTO walkthrough_receipts(walkthrough_id,work_id,contract_gen,repo,tree_sha,
                       targets_hash,policy_hash,review_verdict,created_at,updated_at)
                       VALUES('a','W0',2,'repo','abc','x','y','rejected',1,1),
                             ('b','W0',1,'repo','abc','x','y','approved',2,2)""")
        statements: list[str] = []
        connect = sqlite3.connect

        def trace(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            db = connect(*args, **kwargs)
            db.set_trace_callback(statements.append)
            return db

        with patch("sqlite3.connect", side_effect=trace):
            items = handoff._open_work(cfg, ws, 4, True)  # pyright: ignore[reportPrivateUsage]
            handoff._evidence(cfg, ws, [], items, 4)  # pyright: ignore[reportPrivateUsage]
        counts.append(len(statements))
        assert len(items) == n and all(
            r["between"] and r["criteria"][0]["proof"] == "failed" for r in items
        )
        assert (
            next(r for r in items if r["id"] == "W0")["evaluation"]["review_verdict"]
            == "rejected"
        )
    assert counts[0] == counts[1] > 0
    print("Handoff SQL counts", counts)
    seed_work(workspace, 1)
    with work.open_db(cfg, workspace, write=True) as db:
        db.execute(
            "INSERT INTO work_events(work_id,kind,created_at) VALUES('W0','land',3),('W0','start',3)"
        )
    item = handoff._open_work(cfg, workspace, 4, False)[0]  # pyright: ignore[reportPrivateUsage]
    assert not item["between"] and not item["last_receipt_id"]


def test_committed_tree_latest_failed_attempt(workspace: Path) -> None:
    cfg = paths.resolve()
    init(workspace)
    head = git(workspace, "rev-parse", "HEAD")
    tree = git(workspace, "rev-parse", "HEAD^{tree}")
    fp = receipts.TreeFingerprint(
        workspace.name, tree, "targets", "digest", "policy", {workspace.name: tree}
    )
    for passed in (True, False):
        receipts.save_receipt(
            cfg,
            workspace,
            radar.current_actor(),
            fingerprint=fp,
            targets=["x"],
            sensor_findings=[],
            steps=[],
            ok=passed,
            duration_ms=3,
            now=3,
        )
    result = handoff._evidence(  # pyright: ignore[reportPrivateUsage]
        cfg, workspace, [dict(path=str(workspace), head_oid=head)], [], 5000
    )
    assert (
        result[0]["tree_sha"] == tree
        and result[0]["receipt"]["ok"] == 0
        and result[0]["receipt"]["expired"]
    )


def test_packet_without_repositories_and_carry(workspace: Path) -> None:
    cfg = paths.resolve()
    actor = radar.current_actor()
    seed_work(workspace, 1)
    packet = context_pack.build_work_handoff(cfg, workspace, actor, mode="lead")
    assert not packet["ok"] and not packet["leak_hits"]
    assert packet["context"]["no_repositories"]
    assert packet["safe_point"] == {
        "safe": False,
        "reasons": [{"code": "work_between_verify_and_done", "subject": "W0"}],
        "scope": "local",
        "remote": [],
    }
    assert packet["draft"]
    prepared = context_pack.build_work_handoff(
        cfg,
        workspace,
        actor,
        mode="lead",
        carry=["W0"],
        notes={k: "none" for k in handoff.NOTES},
    )
    assert prepared["safe_point"]["safe"] and not prepared["draft"]
    assert prepared["context"]["work"][0]["carried"]
    assert prepared["markdown"].count("## ") == 12
    assert context_pack.build_work_handoff(
        cfg, workspace, actor, mode="check", carry=["W0"]
    )["safe"]
    assert not (cfg.state / "handoffs").exists()


def test_peer_aliases_and_drift(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    init(workspace)
    cfg = paths.resolve()
    actor = radar.current_actor()
    (workspace / "one.txt").write_text("held")
    check = context_pack.build_work_handoff(cfg, workspace, actor, mode="check")
    assert "unowned_leftover" in {r["code"] for r in check["reasons"]}
    radar.claim_paths(cfg, workspace, radar.Actor("peer", "agent", False), ["one.txt"])
    check = context_pack.build_work_handoff(cfg, workspace, actor, mode="check")
    assert check["reasons"] == [{"code": "peer_not_listed", "subject": "peer"}]
    ok = context_pack.build_work_handoff(
        cfg, workspace, actor, mode="lead", in_flight=["peer"]
    )
    assert ok["safe_point"]["safe"] and ok["context"]["threads"][0]["in_flight"]
    assert str(workspace) not in ok["markdown"]
    monkeypatch.setenv("CODEX_THREAD_ID", "peer")
    assert context_pack.build_work_handoff(cfg, workspace, actor, mode="check")[
        "reasons"
    ] == [{"code": "self_dirty", "subject": "one.txt"}]
    before = git(workspace, "rev-parse", "HEAD")
    git(workspace, "commit", "--allow-empty", "-qm", "local")
    remote = git(workspace, "commit-tree", "HEAD^{tree}", "-p", before, "-m", "other")
    git(workspace, "update-ref", "refs/remotes/origin/main", remote)
    check = context_pack.build_work_handoff(cfg, workspace, actor, mode="check")
    assert {"ahead", "behind"} <= {r["code"] for r in check["reasons"]}
    git(workspace, "update-ref", "-d", "refs/remotes/origin/main")
    check = context_pack.build_work_handoff(cfg, workspace, actor, mode="check")
    assert "ahead" in {r["code"] for r in check["reasons"]}
    (workspace / "one.txt").unlink()
    git(workspace, "remote", "remove", "origin")
    assert context_pack.build_work_handoff(cfg, workspace, actor, mode="check")["safe"]


def test_leak_blocks_every_representation(workspace: Path) -> None:
    cfg = paths.resolve()
    actor = radar.current_actor()
    term = 'Private"Project'
    target = workspace.parent / "terms"
    target.write_text(term + "\n")
    rules = leak.Ruleset.local(leak.Denylist.load(target))
    notes = dict.fromkeys(handoff.NOTES, "none")
    for key in notes:
        result = context_pack.build_work_handoff(
            cfg,
            workspace,
            actor,
            mode="lead",
            ruleset=rules,
            notes={**notes, key: term},
        )
        assert not result["ok"] and not result["markdown"] and result["context"] is None
        assert term not in str(result) and "safe_point" not in result
    locks.acquire_lock(cfg, workspace, actor, "qa", note=term)
    result = context_pack.build_work_handoff(
        cfg, workspace, actor, mode="lead", ruleset=rules
    )
    assert not result["ok"] and term not in str(result)
    assert not (cfg.state / "handoffs").exists()


def test_pure_thresholds_and_cooldown() -> None:
    for bad in (
        {"age_minutes": True},
        {"observed_events": 0},
        {"interval_minutes": 1.5},
        {"unknown": 4},
    ):
        with pytest.raises(HarnessError):
            handoff_interval.validate_handoff(bad)
    policy = handoff_interval.validate_handoff(
        {"observed_events": 2, "interval_minutes": 1}
    )
    data: Row = {}

    def observe(kind: str, ts: int, boundary: str = "") -> str:
        return handoff_interval.observe(
            data, kind=kind, ts=ts, workspace_id="ws", boundary=boundary, policy=policy
        )

    assert not observe("edit", 1)
    assert not observe("edit", 2)
    assert not observe("command", 3)
    assert observe("command", 4, "verify") == handoff_interval.ADVICE
    assert not observe("compaction", 5)
    assert observe("edit", 6) == handoff_interval.ADVICE
    assert not observe("edit", 7)
    assert not observe("command", 63, "verify")
    assert observe("commit", 64, "commit") == handoff_interval.ADVICE
    assert (
        data["handoff"]["observed_events"] == 8
        and data["handoff"]["compactions_seen"] == 1
    )


def test_native_session_binding_and_concurrent_interval(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import files

    cfg = paths.resolve()
    monkeypatch.setenv("CODEX_THREAD_ID", "native-1")
    actor = radar.current_actor()
    native = radar.Actor("native-1", "agent", False)
    policy = handoff_interval.HandoffPolicy(observed_events=2)

    def event(owner: radar.Actor, kind: str) -> str:
        with handoff_interval.locked_slot(cfg, owner, 1) as (slot, cur):
            line = handoff_interval.observe(
                cur,
                kind=kind,
                ts=1,
                workspace_id="workspace",
                boundary="verify" if kind == "command" else "",
                policy=policy,
            )
            files.atomic_write(slot, json.dumps(cur).encode(), durable=False)
            return line

    assert not event(native, "edit")
    with ThreadPoolExecutor(max_workers=2) as pool:
        lines = list(pool.map(event, [actor, actor], ["command", "command"]))
    assert lines.count(handoff_interval.ADVICE) == 1
    assert event(native, "edit") == handoff_interval.ADVICE
    assert not event(native, "edit")
    monkeypatch.delenv("CODEX_THREAD_ID")
    monkeypatch.delenv("CODEX_SESSION_ID", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "native-2")
    assert not event(radar.current_actor(), "compaction")
    status = handoff_interval.status(cfg, actor.thread_id)
    assert status["observed_events"] == 5 and status["compactions_seen"] == 1
    assert not handoff_interval.status(cfg, "child")["available"]


def test_runtime_launcher_vs_source(workspace: Path) -> None:
    from harness_core import files

    init(workspace)
    config = paths.resolve()
    rev = git(workspace, "rev-parse", "HEAD")
    bootstrap = "1" * 40
    binary = config.data / "runtime" / bootstrap / "bin/harness"
    binary.parent.mkdir(parents=True)
    binary.touch()
    binary.chmod(0o700)
    launcher = config.home / ".local/bin/harness"
    launcher.parent.mkdir(parents=True)
    launcher.symlink_to(binary)
    manifest = binary.parents[1] / "release.json"
    files.atomic_write(
        manifest,
        json.dumps(
            {"bootstrap_revision": bootstrap, "installed_revision": rev}
        ).encode(),
    )
    assert handoff.runtime_revision(config, workspace)["installed"] == rev
    assert handoff.runtime_revision(config, workspace)["match"]
    git(workspace, "commit", "--allow-empty", "-qm", "next")
    assert handoff.runtime_revision(config, workspace)["match"] is False
    for bad in (
        b"{",
        b"[]",
        b"{}",
        b'{"installed_revision": 42}',
        b'{"installed_revision":"short"}',
    ):
        files.atomic_write(manifest, bad)
        unknown = handoff.runtime_revision(config, workspace)
        assert unknown["installed"] == "unknown" and unknown["match"] is None
    manifest.unlink()
    assert handoff.runtime_revision(config, workspace)["installed"] == "unknown"
    manifest.symlink_to(binary)
    assert handoff.runtime_revision(config, workspace)["installed"] == "unknown"
    launcher.unlink()
    assert handoff.runtime_revision(config, workspace)["match"] is None


def test_no_hidden_or_unreadable_inputs(workspace: Path) -> None:
    for bad in ('{"a":1,"a":2}', "[]", "{", '{"decisions":12}'):
        with pytest.raises(HarnessError):
            handoff.parse_notes(bad)
    cfg = paths.resolve()
    with locks.open_db(cfg, workspace, write=True) as db:
        db.execute("DROP TABLE migration_slots")
    report = context_pack.build_work_handoff(
        cfg, workspace, radar.current_actor(), mode="check"
    )
    assert report == {
        "safe": False,
        "reasons": [{"code": "state_unavailable", "subject": "migrations"}],
        "scope": "local",
        "remote": [],
    }


def test_cli_screened_save_and_discovery(
    workspace: Path,
    run: Callable[..., Row],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = paths.resolve()
    draft = run("--lead")
    assert draft["draft"] and draft["safe_point"]["safe"]
    notes = {k: "none" for k in handoff.NOTES}
    notes.update(
        decisions="21 December 2026 — Keep the shared checkout.",
        next_action="Recheck the deployed revision.",
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(notes)))
    ready = run("--lead", "--notes", "-")
    target = config.state / ready["saved_path"]
    assert (
        ready["ok"] and not ready["draft"] and target.read_text() == ready["markdown"]
    )
    assert notes["decisions"] in ready["markdown"]
    monkeypatch.setenv("T3CODE_THREAD_ID", "fresh")
    assert main(["brief", "--quiet-if-clean", "--json"]) == 0
    assert ready["saved_path"] in json.loads(capsys.readouterr().out)["brief"]
    assert main(["work", "handoff", "--check"]) == 0
    assert "Local checks passed." in capsys.readouterr().out
    config.leak_denylist.parent.mkdir(exist_ok=True, parents=True)
    config.leak_denylist.write_text("ForbiddenExample\n")
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(json.dumps({**notes, "next_action": "ForbiddenExample"})),
    )
    denied = run("--lead", "--notes", "-", expected=3)
    assert (
        not denied["ok"]
        and denied["context"] is None
        and "ForbiddenExample" not in str(denied)
    )
    assert handoff.latest_packet(config, workspace) == target
    assert (
        telemetry.summarize(config, workspace=workspace)["handoff"]["packets_written"]
        == 2
    )
    for args in (
        ["--lead", "--check"],
        ["--check", "--files", "a"],
        ["--lead", "W1"],
        ["--check", "--carry", "missing"],
        ["--notes", "-"],
        ["--lead", "--in-flight", "outgoing"],
    ):
        assert main(["work", "handoff", *args]) == 2


def test_outer_verify_and_hook_echo(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    init(workspace)
    config = paths.resolve()
    (workspace / ".harness.toml").write_text("[handoff]\nobserved_events=2\n")
    (workspace / "job.py").write_text("try:\n    run()\nexcept Exception:\n    pass\n")
    assert main(["verify", "job.py", "--json"]) == 3
    failed = json.loads(capsys.readouterr().out)
    assert (
        not failed["ok"]
        and failed["sensor_findings"][0]["rule"] == "arch.silent_except"
    )
    assert main(["verify-changed", ".harness.toml", "--json"]) == 0
    result = capsys.readouterr()
    assert (
        json.loads(result.out)["ok"] and result.err.strip() == handoff_interval.ADVICE
    )
    assert main(["verify", ".harness.toml", "--json"]) == 0
    cached = capsys.readouterr()
    assert json.loads(cached.out)["cached"] and not cached.err
    state = config.state / "radar"
    event = {
        "hook_event_name": "PostToolUse",
        "tool_name": "Edit",
        "tool_input": {"file_path": str(workspace / "readme.md")},
        "cwd": str(workspace),
    }
    assert handoff_interval.ADVICE in radar.context(
        "PostToolUse", event, state, config=config
    )
    assert handoff_interval.ADVICE not in radar.context(
        "PostToolUse", event, state, config=config
    )
    for _ in range(2):
        text, _ = radar.build_brief(
            config, workspace, self_thread="outgoing", quiet_if_clean=True
        )
        assert handoff_interval.ADVICE in text
    stats = telemetry.summarize(config, workspace=workspace)
    assert (
        stats["handoff"]["advice_fired"] == 1
        and stats["handoff"]["packets_written"] == 0
    )
    counts = handoff_interval.status(config, "outgoing")
    assert (
        counts["observed_events"] == 5
        and counts["observed_commands"] == 3
        and counts["boundary_events"] == 2
    )
    assert "observed events" in telemetry.format_stats_text(stats).lower()


def test_compaction_tracks_commit_without_transcript(workspace: Path) -> None:
    config = paths.resolve()
    (workspace / ".harness.toml").write_text("[handoff]\nboundary_events=1\n")

    def fire(event: str, **extra: Any) -> Any:
        return compact.handle(
            event,
            dict(
                hook_event_name=event,
                session_id="27e24f93-b288-429b-8530-0744d980fcbd",
                cwd=str(workspace),
                **extra,
            ),
            config.state / "compact",
            10000,
            10000,
            [],
        )

    commit = dict(
        tool_name="Bash",
        tool_input={"command": "git commit -m x"},
        tool_response={"stdout": "[main abc1234] x", "interrupted": False},
    )
    assert (
        fire(
            "PostToolUse",
            **{**commit, "tool_input": {"command": "git commit --dry-run"}},
        )
        is None
    )
    reply = fire("PostToolUse", **commit)
    assert reply["hookSpecificOutput"]["additionalContext"] == handoff_interval.ADVICE
    fire("PostCompact")
    fire("SessionStart", source="compact")
    fire("PostCompact", agent_id="child")
    status = handoff_interval.status(config, "outgoing")
    assert status["commits"] == 1 and status["compactions_seen"] == 1
    assert fire("PostToolUse", **commit) is None
    radar.context(
        "SessionEnd",
        {"hook_event_name": "SessionEnd", "cwd": str(workspace)},
        config.state / "radar",
        config=config,
    )
    assert handoff_interval.status(config, "outgoing")["boundary_events"] == 2


def test_slot_cleanup_only_on_fix(workspace: Path) -> None:
    config = paths.resolve()
    root = config.ensure_state_dir(config.state / "radar/watchdog")
    stale = root / ("a" * 64 + ".json")
    current = root / ("b" * 64 + ".json")
    outside = root / "unknown.json"
    for item in (stale, current, outside):
        item.write_text("{}")
    os.utime(stale, (1, 1))
    os.utime(outside, (1, 1))
    report = gc.run_gc(config, workspace, now=time.time())
    assert report["expired_watchdog_slots"] == 1 and stale.exists()
    assert gc.run_gc(config, workspace, apply=True)["expired_watchdog_slots"] == 1
    assert current.exists() and outside.exists() and not stale.exists()


def test_registered_acp_deferred_once_and_legacy_state(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import hashlib

    from harness_core import files

    for var in (
        "T3CODE_THREAD_ID",
        "CODEX_THREAD_ID",
        "CODEX_SESSION_ID",
        "CLAUDE_CODE_SESSION_ID",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "conversation")
    config = paths.resolve()
    init(workspace)
    (workspace / ".harness.toml").write_text("[handoff]\nboundary_events=1\n")
    root = config.ensure_state_dir(config.state / "radar/watchdog")
    slot = root / (hashlib.sha256(b"conversation").hexdigest() + ".json")
    files.atomic_write(
        slot, b'{"edit_streak":2,"last_edit_target":"a.md","unknown_key":7}'
    )
    assert main(["verify", ".harness.toml", "--json"]) == 0
    assert handoff_interval.ADVICE in capsys.readouterr().err
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID")
    state = config.state / "radar"
    event = {
        "hookEventName": "PostToolUse",
        "conversationId": "conversation",
        "cwd": str(workspace.parent),
        "toolCall": {"name": "edit_file", "args": {"Path": str(workspace / "a.md")}},
    }
    assert not radar.acp_context("PostToolUse", event, state, config=config)
    pre = {"hookEventName": "PreInvocation", "conversationId": "conversation"}
    assert (
        radar.acp_context("PreInvocation", pre, state, config=config)
        == handoff_interval.ADVICE
    )
    assert not radar.acp_context("PreInvocation", pre, state, config=config)
    saved = json.loads(slot.read_text())
    assert saved["unknown_key"] == 7 and saved["edit_streak"] == 3
    assert saved["handoff"]["observed_events"] == 2


def test_read_cost_independent_of_watchdog_slots(workspace: Path) -> None:
    import hashlib

    from harness_core import files, watchdog

    cfg = paths.resolve()
    actor = radar.Actor("leader", "codex", True)
    root = cfg.ensure_state_dir(cfg.state / "radar/watchdog")

    def observe() -> None:
        watchdog.record_tool_event(
            cfg, workspace, actor, tool_name="Edit", target="note", failed=False
        )
        radar.build_brief(cfg, workspace, self_thread=actor.thread_id)

    observe()
    calls: list[tuple[int, int, int]] = []
    for n in (1, 1000):
        for i in range(1, n):
            (root / (hashlib.sha256(str(i).encode()).hexdigest() + ".json")).write_text(
                "{}"
            )
        statements: list[str] = []
        connect = sqlite3.connect

        def trace(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            db = connect(*args, **kwargs)
            db.set_trace_callback(statements.append)
            return db

        with (
            patch.object(files, "read_state", wraps=files.read_state) as reads,
            patch.object(
                watchdog,
                "write_slot",
                wraps=watchdog.write_slot,  # pyright: ignore[reportPrivateUsage]
            ) as writes,
            patch("sqlite3.connect", side_effect=trace),
            patch("os.scandir", wraps=os.scandir) as scans,
        ):
            observe()
            assert root not in [
                call.args[0] for call in scans.call_args_list if call.args
            ]
        calls.append((reads.call_count, writes.call_count, len(statements)))
    print(
        "Watchdog + brief state reads, slot writes and SQL at 1 and 1000 slots", calls
    )
    assert calls[0] == calls[1] and calls[0][1] == 1


def test_typed_actor_alias_roundtrip_and_contact(
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    run: Callable[..., Row],
    capsys: pytest.CaptureFixture[str],
) -> None:
    init(workspace)
    config = paths.resolve()
    peer = ":".join(("thread", "delegated-task", "peer"))
    actor = radar.Actor(peer, "agent", True)
    (workspace / "held").write_text("live")
    radar.claim_paths(config, workspace, actor, ["held"])
    alias = radar.actor_ref(peer)
    assert run("--check", expected=3)["reasons"] == [
        {"code": "peer_not_listed", "subject": alias}
    ]
    packet = run("--lead", "--in-flight", alias)
    assert peer not in json.dumps(packet) and packet["safe_point"]["safe"]
    assert run("--check", "--in-flight", peer)["safe"]
    monkeypatch.setenv("CODEX_THREAD_ID", "native-claim")
    radar.claim_paths(
        config, workspace, radar.Actor("native-claim", "agent", False), ["more"]
    )
    assert main(["verify", "held", "--json"]) == 0
    capsys.readouterr()
    snapshot = radar.snapshot(config, workspace)
    assert any(
        t["thread_id"] == "native-claim" and t["message_thread_id"] == "outgoing"
        for t in snapshot["threads"]
    )
    assert "message outgoing" in radar.format_radar_text(snapshot)


def test_config_reloads_and_is_advisory(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_core import watchdog

    cfg = paths.resolve()
    init(workspace)
    policy = workspace / ".harness.toml"
    actor = radar.current_actor()

    def boundary(ts: int) -> str:
        return watchdog.record_observation(
            cfg, workspace, actor, kind="command", boundary="work submit", now=ts
        )

    policy.write_text("[handoff]\nobserved_events=0\n")
    assert not boundary(1)
    assert "workspace_policy_invalid" in capsys.readouterr().err
    policy.write_text("[handoff]\nage_minutes=2\n")
    assert not boundary(2)
    assert not boundary(121)
    assert boundary(122) == handoff_interval.ADVICE
    sibling = workspace.parent / "another"
    sibling.mkdir()
    assert watchdog.handoff_policy(sibling).age_minutes == 240
    monkeypatch.setenv("HARNESS_RADAR", "0")
    assert not boundary(8000)
    assert handoff_interval.status(cfg, actor.thread_id)["boundary_events"] == 3


def test_only_final_outer_results_count(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_core import land

    cfg = paths.resolve()
    init(workspace)
    (workspace / ".harness.toml").write_text("[handoff]\nboundary_events=4\n")
    for action, func in (
        ("verify", "verify_work"),
        ("submit", "submit_work"),
        ("land", "land_work"),
        ("done", "done_work"),
    ):
        for ok in (False, True):
            with patch.object(work, func, return_value={"ok": ok}):
                assert main(["work", action, "--json"]) == (0 if ok else 3)
                streams = capsys.readouterr()
                assert json.loads(streams.out)["ok"] == ok
                assert (handoff_interval.ADVICE in streams.err) == (
                    action == "done" and ok
                )
    for args, ok, applied in (
        ([], True, False),
        (["--apply"], False, False),
        (["--apply"], True, False),
        (["--apply"], True, True),
    ):
        with patch.object(
            land, "land_branch", return_value={"ok": ok, "applied": applied}
        ):
            assert main(["land", "feature", "--json", *args]) == (0 if ok else 3)
            assert not capsys.readouterr().err
    counts = handoff_interval.status(cfg, "outgoing")
    assert counts["observed_commands"] == 11 and counts["boundary_events"] == 5


def test_all_open_owners_and_peer_resources(
    workspace: Path, run: Callable[..., Row]
) -> None:
    from harness_core import tasks

    config = paths.resolve()
    me = radar.current_actor()
    peer = radar.Actor("peer", "codex", False)
    item = work.start_work(config, workspace, me, title="Open issue", offline=True)[
        "item"
    ]
    tasks.add_task(config, workspace, me, title="Keep task", task_id="t")
    tasks.claim_task(config, workspace, me, "t", claim_radar=False)
    work.start_work(config, workspace, peer, title="Peer issue", offline=True)
    radar.claim_paths(
        config, workspace, radar.Actor("clean", "codex", False), ["clean.md"]
    )
    locks.acquire_lock(
        config, workspace, radar.Actor("lock-peer", "agent", False), "deploy"
    )
    with locks.open_db(config, workspace, write=True) as db:
        db.execute("""INSERT INTO migration_slots(repo,revision,parent_revision,owner_thread,provider,created_at,updated_at)
                   VALUES ('app','001','base','slot-peer','agent',1,1)""")
    check = run("--check", expected=3)
    reasons = {(r["code"], r["subject"]) for r in check["reasons"]}
    assert {
        ("work_open", item["id"]),
        ("work_open", "task:t"),
        ("peer_not_listed", "peer"),
        ("peer_not_listed", "clean"),
        ("lock_held", "deploy"),
        ("migration_reserved", "app:001"),
    } <= reasons
    args = (
        "--carry",
        item["id"],
        "--carry",
        "task:t",
        "--in-flight",
        "peer",
        "--in-flight",
        "clean",
    )
    waiting = run(
        "--check",
        *args,
        "--in-flight",
        "lock-peer",
        "--in-flight",
        "slot-peer",
        expected=3,
    )
    assert {r["code"] for r in waiting["reasons"]} == {
        "lock_held",
        "migration_reserved",
    }
    locks.release_lock(config, workspace, me, "deploy", force=True)
    locks.close_migration_slot(config, workspace, me, "001", force=True)
    assert run("--check", *args)["safe"]


def test_team_carry_and_peer(workspace: Path, run: Callable[..., Row]) -> None:
    from harness_core.coordination import commands, engine
    from harness_core.coordination.store import Store, actor_for_thread

    store = Store(paths.resolve(), workspace)
    lead = actor_for_thread("outgoing")
    commands.initialize(store, lead, name="Demo")
    for tid, owner in (("unit", lead), ("another", actor_for_thread("assistant"))):
        engine.execute(
            store,
            lead,
            {
                "op": "work",
                "id": tid,
                "generation": 1,
                "request": "start-" + tid,
                "objective": "Review",
                "done_when": "Complete",
                "owner": owner,
            },
        )
    check = run("--check", expected=3)
    assert {"team:unit", "actor-" + actor_for_thread("assistant")} <= {
        r["subject"] for r in check["reasons"]
    }
    assert run(
        "--check",
        "--carry",
        "team:unit",
        "--in-flight",
        "actor-" + actor_for_thread("assistant"),
    )["safe"]


def test_clean_unmerged_checkout_requires_owner(
    workspace: Path, run: Callable[..., Row]
) -> None:
    init(workspace)
    linked = workspace.parent / "other" / "linked"
    git(workspace, "worktree", "add", "-qb", "topic", str(linked))
    try:
        (linked / "new.md").write_text("candidate")
        git(linked, "add", "--", "new.md")
        git(linked, "commit", "-qm", "change")
        cfg = paths.resolve()
        own = radar.current_actor()
        radar.claim_paths(cfg, linked, own, ["new.md"])
        assert "self_worktree" in {
            r["code"] for r in run("--check", expected=3)["reasons"]
        }
        radar.release_paths(cfg, linked, own.thread_id)
        radar.claim_paths(
            cfg, linked, radar.Actor("worker", "agent", False), ["new.md"]
        )
        assert "peer_not_listed" in {
            r["code"] for r in run("--check", expected=3)["reasons"]
        }
        assert run("--check", "--in-flight", "worker")["safe"]
    finally:
        git(workspace, "worktree", "remove", str(linked))


T3_STORE = """
CREATE TABLE orchestration_v2_projection_runs(
 run_id TEXT PRIMARY KEY, thread_id TEXT, ordinal INTEGER, status TEXT,
 requested_at TEXT, completed_at TEXT, payload_json TEXT);
CREATE UNIQUE INDEX orchestration_v2_projection_runs_thread_ordinal_idx
 ON orchestration_v2_projection_runs(thread_id,ordinal);
CREATE TABLE orchestration_v2_projection_provider_turns(
 thread_id TEXT, run_attempt_id TEXT, ordinal INTEGER, payload_json TEXT);
CREATE INDEX orchestration_v2_projection_provider_turns_attempt_idx
 ON orchestration_v2_projection_provider_turns(run_attempt_id);
CREATE TABLE orchestration_v2_projection_threads(
 thread_id TEXT PRIMARY KEY, project_id TEXT, payload_json TEXT);
"""


class _Areas:
    """A project, one linked checkout of it with a file nobody claimed, and a T3 store."""

    def __init__(self, ws: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.ws, self.cfg = ws, paths.resolve()
        self.area = ws.parent / "areas" / "one"
        git(ws, "worktree", "add", "-qb", "topic", str(self.area))
        (self.area / "new.md").write_text("nobody claimed this")
        monkeypatch.setenv("T3CODE_HOME", str(ws.parent / "t3"))
        self.store = ws.parent / "t3" / "userdata" / "statev2.sqlite"
        self.store.parent.mkdir(parents=True)
        with closing(sqlite3.connect(self.store)) as db:
            db.executescript(T3_STORE)

    def records(self, thread: str, folder: Path | None, **more: str) -> None:
        payload = {"worktreePath": folder and str(folder), "archivedAt": None, **more}
        with closing(sqlite3.connect(self.store)) as db:
            db.execute(
                "INSERT OR REPLACE INTO orchestration_v2_projection_threads VALUES(?,'p',?)",
                (thread, json.dumps(payload)),
            )
            db.commit()

    def claim(self, thread: str, path: str, *, at: Path | None = None) -> None:
        worker = radar.Actor(thread, "agent", False)
        radar.claim_paths(self.cfg, at or self.area, worker, [path])

    def reasons(self, *named: str, at: Path | None = None) -> set[tuple[str, str]]:
        verdict = context_pack.build_work_handoff(
            self.cfg,
            at or self.ws,
            radar.current_actor(),
            mode="check",
            in_flight=named,
        )
        assert verdict["safe"] == (not verdict["reasons"])
        return {(r["code"], r["subject"]) for r in verdict["reasons"]}


@pytest.fixture
def areas(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> _Areas:
    init(workspace)
    return _Areas(workspace, monkeypatch)


# What is said of a file, a checkout and a branch that nobody accounts for.
LEFT = ("unowned_leftover", "project@topic")


def test_a_file_is_accounted_for_by_a_named_thread_with_a_live_claim_beside_it(
    areas: _Areas,
) -> None:
    assert areas.reasons() == {LEFT}
    areas.claim("worker", "another.md")
    # Unnamed, the thread and the file it left are both said, with the checkout.
    assert areas.reasons() == {LEFT, ("peer_not_listed", "worker")}
    assert areas.reasons("worker") == set()


def test_a_file_is_accounted_for_by_the_thread_t3_records_in_that_folder(
    areas: _Areas,
) -> None:
    # Its claims have run out, as they do for a thread that was stopped.
    areas.records("stopped", areas.area)
    areas.records("stopped-too", areas.ws.parent / "areas" / "two")
    assert areas.reasons() == {LEFT}
    assert areas.reasons("stopped") == set()
    # A name that looks alike, a thread T3 records elsewhere and one it does not know.
    for other in ("stoppe", "stopped-too", "nobody"):
        with pytest.raises(HarnessError, match="handoff_invalid_selection"):
            areas.reasons(other)
    # An archived thread works nowhere, and an unreadable host shows nothing.
    areas.records("stopped", areas.area, archivedAt="2026-01-01T00:00:00Z")
    with pytest.raises(HarnessError, match="handoff_invalid_selection"):
        areas.reasons("stopped")
    areas.records("stopped", areas.area)
    assert areas.reasons("stopped") == set()
    areas.store.write_bytes(b"not a store")
    with pytest.raises(HarnessError, match="handoff_invalid_selection"):
        areas.reasons("stopped")
    assert areas.reasons() == {LEFT}


def test_the_last_owner_of_a_file_does_not_account_for_it(areas: _Areas) -> None:
    areas.claim("before", "new.md")
    assert areas.reasons("before") == set()
    # The claim runs out. The inventory still says whose the file was.
    with radar.open_db(areas.cfg, areas.ws, write=True) as db:
        db.execute("UPDATE claims SET updated_at=1, claimed_at=1")
    state = handoff.collect_state(
        areas.cfg, areas.ws, radar.current_actor(), full=False
    )
    (entry,) = state["parity"]["repos"][0]["dirty"]
    assert entry["last_owner"] == "before" and entry["owners"] == []
    assert areas.reasons() == {LEFT}
    with pytest.raises(HarnessError, match="handoff_invalid_selection"):
        areas.reasons("before")


def test_naming_somebody_accounts_for_nothing_in_the_callers_own_checkout(
    areas: _Areas,
) -> None:
    areas.claim("worker", "another.md")
    areas.records("worker", areas.area)
    # In the root, where several threads work: a claim on one file is not one on all.
    (areas.ws / "mine.md").write_text("left in the root")
    areas.claim("worker", "elsewhere.md", at=areas.ws)
    assert areas.reasons("worker") == {("unowned_leftover", "project")}
    (areas.ws / "mine.md").unlink()
    assert areas.reasons("worker") == set()
    # The same check from inside the linked checkout: the file is the caller's to settle.
    assert areas.reasons("worker", at=areas.area) == {LEFT}


def test_a_packet_names_the_checkout_by_its_branch_and_the_thread_by_its_alias(
    areas: _Areas, run: Callable[..., Row], monkeypatch: pytest.MonkeyPatch
) -> None:
    # A host's own form of an ID, put together here so that no such text stands in this file.
    thread = ":".join(("thread", "delegated-task", "one"))
    areas.records(thread, areas.area)
    alias = radar.actor_ref(thread)
    refused = run("--lead", "--draft")
    assert refused["safe_point"]["reasons"] == [{"code": LEFT[0], "subject": LEFT[1]}]
    # By its ID: T3 is asked about that ID. The packet has the alias, and no folder.
    monkeypatch.setattr(
        sys, "stdin", io.StringIO(json.dumps(dict.fromkeys(handoff.NOTES, "none")))
    )
    packet = run("--lead", "--in-flight", thread, "--notes", "-")
    assert packet["safe_point"]["safe"] and not packet["draft"]
    (checkout,) = packet["context"]["parity"]["repos"][0]["worktrees"]
    assert checkout["holders"] == [alias]
    assert thread not in json.dumps(packet)
    assert str(areas.area.parent) not in json.dumps(packet)


def test_repositories_side_by_side_are_held_by_the_thread_of_their_task_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("T3CODE_THREAD_ID", "outgoing")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    box, task = tmp_path / "box", tmp_path / "areas" / "task"
    for name in ("api", "web"):
        (box / name).mkdir(parents=True)
        init(box / name)
        git(box / name, "worktree", "add", "-qb", "topic", str(task / name))
    areas = _Areas.__new__(_Areas)
    areas.ws, areas.area, areas.cfg = box, task, paths.resolve()
    areas.store = tmp_path / "t3" / "userdata" / "statev2.sqlite"
    areas.store.parent.mkdir(parents=True)
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path / "t3"))
    with closing(sqlite3.connect(areas.store)) as db:
        db.executescript(T3_STORE)
    (task / "web" / "new.md").write_text("nobody claimed this")
    areas.records("stopped", task)
    assert areas.reasons() == {
        ("unowned_leftover", "api@topic"),
        ("unowned_leftover", "web@topic"),
    }
    assert areas.reasons("stopped") == set()
    # Asked from inside it, the folder is the caller's own and nobody can be named for it.
    with pytest.raises(HarnessError, match="handoff_invalid_selection"):
        areas.reasons("stopped", at=task)


@pytest.mark.parametrize("held", ["api", "web"])
def test_checkouts_of_one_name_in_two_repositories_are_held_each_by_its_own_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: str
) -> None:
    monkeypatch.setenv("T3CODE_THREAD_ID", "outgoing")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    box = tmp_path / "box"
    folder = {name: tmp_path / "areas" / name / "task" for name in ("api", "web")}
    for name, linked in folder.items():
        (box / name).mkdir(parents=True)
        init(box / name)
        git(box / name, "worktree", "add", "-qb", "topic", str(linked))
        (linked / "new.md").write_text("nobody claimed this")
    areas = _Areas.__new__(_Areas)
    areas.ws, areas.area, areas.cfg = box, folder[held], paths.resolve()
    areas.store = tmp_path / "t3" / "userdata" / "statev2.sqlite"
    areas.store.parent.mkdir(parents=True)
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path / "t3"))
    with closing(sqlite3.connect(areas.store)) as db:
        db.executescript(T3_STORE)
    areas.records("stopped", folder[held])
    (other,) = folder.keys() - {held}
    left = {("unowned_leftover", f"{other}@topic")}
    assert areas.reasons("stopped") == left
    # The packet names both checkouts alike. It is judged as the check is.
    packet = context_pack.build_work_handoff(
        areas.cfg,
        box,
        radar.current_actor(),
        mode="lead",
        in_flight=["stopped"],
        notes=dict.fromkeys(handoff.NOTES, "none"),
    )
    named = {
        checkout["path"]
        for repo in packet["context"]["parity"]["repos"]
        for checkout in repo["worktrees"]
    }
    assert named == {"worktree:1:task"}
    verdict = packet["safe_point"]
    assert {(r["code"], r["subject"]) for r in verdict["reasons"]} == left
    assert not verdict["safe"] and packet["draft"] and not packet["ok"]


def test_t3_is_asked_once_however_many_threads_there_are(
    areas: _Areas, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import t3_runs

    connect = sqlite3.connect

    def asked(count: int) -> tuple[int, int]:
        for n in range(count):
            if n < 3:
                areas.records(f"worker-{n}", areas.area)
        opened: list[int] = []
        statements: list[str] = []

        def trace(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            opened.append(1)
            db = connect(*args, **kwargs)
            db.set_trace_callback(statements.append)
            return db

        with monkeypatch.context() as patched:
            patched.setattr(sqlite3, "connect", trace)
            found = t3_runs.folders([f"worker-{n}" for n in range(count)])
        assert len(found) == min(count, 3)
        return len(opened), len(statements)

    assert asked(1) == asked(1000)


def test_unsafe_notes_no_publish_or_cadence_reset(
    workspace: Path, run: Callable[..., Row], monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import watchdog

    cfg = paths.resolve()
    me = radar.current_actor()
    watchdog.record_observation(
        cfg, workspace, me, kind="command", boundary="verify", now=100
    )
    notes = json.dumps(dict.fromkeys(handoff.NOTES, "none"))
    monkeypatch.setattr(sys, "stdin", io.StringIO(notes))
    prepared = run("--lead", "--notes", "-")
    target = cfg.state / prepared["saved_path"]
    before = watchdog.thread_slot(cfg, me.thread_id).read_bytes()
    locks.acquire_lock(cfg, workspace, me, "deploy")
    monkeypatch.setattr(sys, "stdin", io.StringIO(notes))
    denied = run("--lead", "--notes", "-", expected=3)
    assert (
        not denied["ok"]
        and not denied["safe_point"]["safe"]
        and "saved_path" not in denied
    )
    assert (
        handoff.latest_packet(cfg, workspace) == target
        and len(list(target.parent.glob("*.md"))) == 1
    )
    assert watchdog.thread_slot(cfg, me.thread_id).read_bytes() == before
    assert (
        telemetry.summarize(cfg, workspace=workspace)["handoff"]["packets_written"] == 1
    )
    assert not run("--lead", expected=3)["ok"]
    for _ in range(9):
        draft = run("--lead", "--draft")
        assert draft["draft"] and draft["ok"]
    assert (
        handoff.latest_packet(cfg, workspace) == target
        and len(list(target.parent.glob("*.md"))) == 8
    )


def test_policy_and_remote_disclosure(
    workspace: Path, run: Callable[..., Row], capsys: pytest.CaptureFixture[str]
) -> None:
    (workspace / ".harness.toml").write_text("[handoff]\nunknown=2\n")
    assert main(["work", "handoff", "--check", "--json"]) == 1
    result_error = capsys.readouterr()
    assert not result_error.out
    assert (
        "workspace_policy_invalid file=.harness.toml key=handoff.unknown"
        in result_error.err
    )
    (workspace / ".harness.toml").unlink()
    init(workspace)
    fetched = workspace / ".git/FETCH_HEAD"
    fetched.write_text("test")
    t = time.time() - 30
    os.utime(fetched, (t, t))
    result = run("--check")
    assert result["safe"] and result["scope"] == "local"
    assert result["remote"][0]["verified"] is False
    assert result["remote"][0]["last_fetch_age_s"] >= 29


def test_latest_work_event_uses_index(workspace: Path) -> None:
    cfg = paths.resolve()
    seed_work(workspace, 1)
    with work.open_db(cfg, workspace, write=True) as db:
        db.execute(
            """INSERT INTO work_events(work_id,kind,created_at)
                      SELECT 'W0','note',3 FROM json_each(?)""",
            (json.dumps(list(range(1000))),),
        )
    traced: list[str] = []
    connect = sqlite3.connect

    def track(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        db = connect(*args, **kwargs)
        db.set_trace_callback(traced.append)
        return db

    with patch("sqlite3.connect", side_effect=track):
        row = handoff._open_work(cfg, workspace, 4, False)[0]  # pyright: ignore[reportPrivateUsage]
    assert row["between"]
    query = next(q for q in traced if "AS lifecycle" in q)
    with work.open_db(cfg, workspace) as db:
        plan = [r[3] for r in db.execute("EXPLAIN QUERY PLAN " + query)]
    print(plan)
    assert not any("TEMP B-TREE" in detail for detail in plan)
    assert any("work_events_lifecycle" in detail for detail in plan)


@pytest.mark.parametrize(
    ("verdict", "stored", "expected"),
    [
        ("pending", "", "none"),
        ("approved", "self_declared", "self_declared"),
        ("rejected", "", "legacy_unknown"),
        ("approved", None, "legacy_unknown"),
    ],
)
def test_walkthrough_identity_source_in_handoff(
    workspace: Path, verdict: str, stored: str | None, expected: str
) -> None:
    cfg = paths.resolve()
    with receipts.open_db(cfg, workspace, write=True) as db:
        db.execute(
            """INSERT INTO walkthrough_receipts(walkthrough_id,work_id,contract_gen,repo,tree_sha,
                   targets_hash,policy_hash,review_verdict,created_at,updated_at,evaluator_identity_source)
                   VALUES('a','W0',2,'repo','abc','x','y',?,1,1,?)""",
            (verdict, stored or ""),
        )
        if stored is None:
            db.execute(
                "ALTER TABLE walkthrough_receipts DROP COLUMN evaluator_identity_source"
            )
    items: list[dict[str, Any]] = [{"id": "W0", "generation": 2}]
    handoff._evidence(cfg, workspace, [], items, 4)  # pyright: ignore[reportPrivateUsage]
    assert items[0]["evaluation"]["evaluator_identity_source"] == expected
    if stored is None:
        with receipts.open_db(cfg, workspace) as db:
            assert "evaluator_identity_source" not in {
                r["name"] for r in db.execute("PRAGMA table_info(walkthrough_receipts)")
            }


def test_handoff_api_screens_against_the_workspace_list(workspace: Path) -> None:
    init(workspace)
    config = paths.resolve()
    marker = "reserved-example-name"
    deny = config.leak_denylist
    deny.parent.mkdir(parents=True, exist_ok=True)
    deny.write_text(marker + "\n")
    notes = dict.fromkeys(handoff.NOTES, "nothing pending")
    notes["decisions"] = marker
    actor = radar.current_actor()
    report = context_pack.build_work_handoff(
        config, workspace, actor, mode="lead", notes=notes
    )
    assert not report["ok"] and not report["markdown"] and report["context"] is None
    assert {hit["pattern"] for hit in report["leak_hits"]} == {"denylist:L1"}
    assert marker not in json.dumps(report)
    notes["decisions"] = "clean decision"
    allowed = context_pack.build_work_handoff(
        config, workspace, actor, mode="lead", notes=notes
    )
    assert allowed["ok"] and allowed["markdown"]
