"""Tests for PostToolUse AST whispers, telemetry scoreboard, failure-to-eval loop, and lightweight task graph."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

import harness_cli
from harness_core import evals_api, paths, radar, tasks, telemetry
from harness_core.errors import HarnessError


def _init_git(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "dev@example.com"], check=True
    )
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Dev"], check=True)


def test_post_tool_use_ast_whispers_silent_on_clean_and_self_heal_tracked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("T3CODE_THREAD_ID", "thread-whisper-1")
    cfg = paths.resolve({"HOME": str(home)})
    state = cfg.state / "radar"

    ws = tmp_path / "app"
    _init_git(ws)
    (ws / "src").mkdir()
    target = ws / "src" / "billing.py"

    # 1. Clean edit -> 0 bytes whisper output (silent on clean!).
    target.write_text("def total(xs: list[int]) -> int:\n    return sum(xs)\n")
    clean_msg = radar.context(
        "PostToolUse",
        {
            "hook_event_name": "PostToolUse",
            "cwd": str(ws),
            "tool_name": "Edit",
            "tool_input": {"file_path": str(target)},
        },
        state,
        config=cfg,
    )
    assert clean_msg == ""

    # 2. Bad edit (N+1 loop) -> immediate non-blocking whisper with rule, line, and fix.
    target.write_text(
        "def load(db, ids):\n"
        "    out = []\n"
        "    for i in ids:\n"
        "        out.append(db.execute('SELECT 1', (i,)))\n"
        "    return out\n"
    )
    hit_msg = radar.context(
        "PostToolUse",
        {
            "hook_event_name": "PostToolUse",
            "cwd": str(ws),
            "tool_name": "Edit",
            "tool_input": {"file_path": str(target)},
        },
        state,
        config=cfg,
    )
    assert "Harness sensor whisper (advisory, non-blocking):" in hit_msg
    assert "arch.n_plus_one_loop" in hit_msg
    assert "src/billing.py:4" in hit_msg
    assert "Fix:" in hit_msg

    # 3. Agent fixes the file on the next edit -> silent output AND telemetry records 100% self-heal!
    target.write_text(
        "def load(db, ids):\n"
        "    return list(db.execute('SELECT 1 WHERE id = ANY(:ids)', {'ids': ids}))\n"
    )
    healed_msg = radar.context(
        "PostToolUse",
        {
            "hook_event_name": "PostToolUse",
            "cwd": str(ws),
            "tool_name": "Edit",
            "tool_input": {"file_path": str(target)},
        },
        state,
        config=cfg,
    )
    assert healed_msg == ""

    stats = telemetry.summarize(cfg, workspace=ws, days=7)
    w = stats["whispers"]
    assert w["edits_scanned"] == 3
    assert w["edits_with_hits"] == 1
    assert w["hit_targets"] == 1
    assert w["self_healed"] == 1
    assert w["self_heal_rate_pct"] == 100.0
    assert w["top_rules"][0]["rule"] == "arch.n_plus_one_loop"

    # 4. Antigravity ACP deferred flow: bad edit queues whisper, clean re-edit before PreInvocation clears it!
    bad2 = ws / "src" / "worker.py"
    bad2.write_text(
        "def run():\n    try:\n        return 1\n    except Exception:\n        pass\n"
    )
    assert (
        radar.acp_context(
            "PostToolUse",
            {
                "hookEventName": "PostToolUse",
                "conversationId": "agy-conv-1",
                "cwd": str(ws),
                "toolCall": {"name": "write_file", "args": {"Path": str(bad2)}},
            },
            state,
            config=cfg,
        )
        == ""
    )
    pre_msg = radar.acp_context(
        "PreInvocation",
        {
            "hookEventName": "PreInvocation",
            "conversationId": "agy-conv-1",
            "cwd": str(ws),
        },
        state,
        config=cfg,
    )
    assert "arch.silent_except" in pre_msg
    # Drained after delivery
    assert (
        radar.acp_context(
            "PreInvocation",
            {
                "hookEventName": "PreInvocation",
                "conversationId": "agy-conv-1",
                "cwd": str(ws),
            },
            state,
            config=cfg,
        )
        == ""
    )

    # Queue bad edit, then immediately fix it before PreInvocation -> pending whisper is cleared.
    radar.acp_context(
        "PostToolUse",
        {
            "hookEventName": "PostToolUse",
            "conversationId": "agy-conv-1",
            "cwd": str(ws),
            "toolCall": {"name": "edit_file", "args": {"Path": str(bad2)}},
        },
        state,
        config=cfg,
    )
    bad2.write_text("def run():\n    return 1\n")
    radar.acp_context(
        "PostToolUse",
        {
            "hookEventName": "PostToolUse",
            "conversationId": "agy-conv-1",
            "cwd": str(ws),
            "toolCall": {"name": "edit_file", "args": {"Path": str(bad2)}},
        },
        state,
        config=cfg,
    )
    assert (
        radar.acp_context(
            "PreInvocation",
            {
                "hookEventName": "PreInvocation",
                "conversationId": "agy-conv-1",
                "cwd": str(ws),
            },
            state,
            config=cfg,
        )
        == ""
    )

    # 5. Per-workspace --whispers-off disables whispers while keeping Radar claims active.
    radar.configure(cfg, ws, whispers=False)
    bad2.write_text(
        "def run():\n    try:\n        return 1\n    except Exception:\n        pass\n"
    )
    assert (
        radar.context(
            "PostToolUse",
            {
                "hook_event_name": "PostToolUse",
                "cwd": str(ws),
                "tool_name": "Edit",
                "tool_input": {"file_path": str(bad2)},
            },
            state,
            config=cfg,
        )
        == ""
    )


def test_failure_to_eval_loop_captures_real_git_fix_and_rejects_uncalibrated(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    ws = tmp_path / "service"
    _init_git(ws)
    (ws / "app").mkdir()
    mod = ws / "app" / "invoices.py"
    # Commit buggy code to HEAD.
    mod.write_text(
        "def fetch_all(db, ids):\n"
        "    rows = []\n"
        "    for i in ids:\n"
        "        rows.append(db.execute('SELECT * FROM inv WHERE id=%s', (i,)))\n"
        "    return rows\n"
    )
    subprocess.run(["git", "-C", str(ws), "add", "--", "app/invoices.py"], check=True)
    subprocess.run(["git", "-C", str(ws), "commit", "-q", "-m", "buggy"], check=True)

    # Fix it in working tree.
    mod.write_text(
        "def fetch_all(db, ids):\n"
        "    return list(db.execute('SELECT * FROM inv WHERE id = ANY(:ids)', {'ids': ids}))\n"
    )

    cases_file = ws / ".harness-evals" / "cases.json"
    # 1. Wrong rule -> rejected loud without creating cases.json!
    assert (
        harness_cli.main(
            [
                "eval",
                "--workspace",
                str(ws),
                "--file",
                str(cases_file),
                "add-case",
                "--id",
                "wrong-rule",
                "--rule",
                "arch.silent_except",
                "--from-git-fix",
                "app/invoices.py",
            ]
        )
        == 3
    )
    assert "REJECTED" in capsys.readouterr().out
    assert not cases_file.exists()

    # 2. Correct rule -> calibrated RED+GREEN and saved!
    assert (
        harness_cli.main(
            [
                "eval",
                "--workspace",
                str(ws),
                "--file",
                str(cases_file),
                "add-case",
                "--id",
                "invoice-batch-n1",
                "--rule",
                "arch.n_plus_one_loop",
                "--from-git-fix",
                "app/invoices.py",
                "--prompt",
                "Captured from invoice QA fix.",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "SAVED invoice-batch-n1" in out
    assert cases_file.is_file()

    # 3. `harness eval run` discovers workspace/.harness-evals/cases.json and passes!
    assert harness_cli.main(["eval", "--workspace", str(ws), "run", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True and report["checked"] == 1
    assert report["results"][0]["id"] == "invoice-batch-n1"


def test_task_graph_lifecycle_cycles_brief_stats_and_batched_import(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("T3CODE_THREAD_ID", "worker-a")
    cfg = paths.resolve({"HOME": str(home)})

    ws = tmp_path / "proj"
    _init_git(ws)
    (ws / "src").mkdir()
    mod = ws / "src" / "math_util.py"
    mod.write_text("def double(x: int) -> int:\n    return x * 2\n")
    subprocess.run(["git", "-C", str(ws), "add", "--", "src/math_util.py"], check=True)
    subprocess.run(["git", "-C", str(ws), "commit", "-q", "-m", "init"], check=True)

    # 1. Create two dependent tasks (t2 depends on t1).
    assert (
        harness_cli.main(
            [
                "task",
                "--workspace",
                str(ws),
                "add",
                "Implement double helper",
                "--id",
                "t1",
                "--priority",
                "1",
                "--files",
                "src/math_util.py",
                "--verify",
                f"{sys.executable} -c 'import sys; sys.exit(0)'",
                "--acceptance",
                "double(2) == 4",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert (
        harness_cli.main(
            [
                "task",
                "--workspace",
                str(ws),
                "add",
                "Wire API endpoint",
                "--id",
                "t2",
                "--priority",
                "1",
                "--depends",
                "t1",
            ]
        )
        == 0
    )
    capsys.readouterr()

    # Cycle detection fails loud.
    with pytest.raises(HarnessError) as exc_info:
        tasks.add_task(
            cfg,
            ws,
            radar.current_actor(),
            title="Self cycle",
            task_id="t3",
            depends_on=["t3"],
        )
    assert exc_info.value.code == "task_dependency_cycle"

    # 2. Only t1 is in `ready`; t2 is blocked on t1; `harness brief` surfaces Tasks summary!
    ready = tasks.ready_tasks(cfg, ws, self_thread="worker-a")
    assert [r["id"] for r in ready] == ["t1"]
    brief_text, _ = radar.build_brief(
        cfg, ws, self_thread="worker-a", quiet_if_clean=True
    )
    assert "Tasks: 0 in_progress, 1 ready (next: t1 [P1]" in brief_text

    # 3. Cannot claim blocked t2; claiming t1 succeeds and claims src/math_util.py in Radar!
    with pytest.raises(HarnessError) as exc_blk:
        tasks.claim_task(cfg, ws, radar.current_actor(), "t2")
    assert exc_blk.value.code == "task_blocked_by_dependencies"

    assert harness_cli.main(["task", "--workspace", str(ws), "claim", "t1"]) == 0
    capsys.readouterr()
    claims, _ = radar.active_claims(cfg, ws)
    assert any(
        c.path == "src/math_util.py" and c.thread_id == "worker-a" for c in claims
    )

    # Second worker cannot double-claim t1.
    with pytest.raises(HarnessError) as exc_dup:
        tasks.claim_task(cfg, ws, radar.Actor("worker-b", "codex", True), "t1")
    assert exc_dup.value.code == "task_not_open"
    assert exc_dup.value.detail.get("status") == "in_progress"

    # 4. Verify t1 -> passes verify-changed + verify_cmd; done t1 -> releases Radar & unblocks t2!
    assert (
        harness_cli.main(["task", "--workspace", str(ws), "verify", "t1", "--no-tests"])
        == 0
    )
    assert "OK" in capsys.readouterr().out
    assert (
        harness_cli.main(
            ["task", "--workspace", str(ws), "done", "t1", "--note", "shipped"]
        )
        == 0
    )
    done_out = capsys.readouterr().out
    assert "Newly unblocked:" in done_out and "t2" in done_out
    claims_after, _ = radar.active_claims(cfg, ws)
    assert claims_after == []

    # 5. Reopen t1 increments rounds and logs rework in `harness stats`!
    assert (
        harness_cli.main(
            ["task", "--workspace", str(ws), "reopen", "t1", "--reason", "edge case"]
        )
        == 0
    )
    capsys.readouterr()
    reopened = tasks.get_task(cfg, ws, "t1")
    assert (
        reopened is not None
        and reopened["rounds"] == 1
        and reopened["status"] == "open"
    )

    assert harness_cli.main(["stats", "--workspace", str(ws)]) == 0
    stats_txt = capsys.readouterr().out
    assert "Harness Scoreboard" in stats_txt
    assert "verify-changed:" in stats_txt
    assert "tasks:" in stats_txt and "reopened=1" in stats_txt

    # 6. Export + batched import JSONL round-trip (proving O(1) batched insert for 100 tasks).
    jsonl = ws / ".harness-tasks.jsonl"
    batch_lines = [
        json.dumps(
            {
                "id": f"bulk-{i}",
                "title": f"Bulk task {i}",
                "status": "open",
                "priority": 2,
                "depends_on": [f"bulk-{i - 1}"] if i > 0 else [],
            }
        )
        for i in range(100)
    ]
    jsonl.write_text("\n".join(batch_lines) + "\n", encoding="utf-8")
    imported = tasks.import_jsonl(cfg, ws, jsonl)
    assert imported == 100
    assert tasks.export_jsonl(cfg, ws, ws / "out.jsonl") >= 102

    # Built-in repo evals calibrate via evals_api AND pinned checkout.json ("path") from an outside dir.
    repo_root = Path(__file__).resolve().parents[3]
    (cfg.state / "checkout.json").write_text(
        json.dumps({"path": str(repo_root)}) + "\n", encoding="utf-8"
    )
    outside = tmp_path / "empty-dir"
    outside.mkdir()
    resolved = evals_api.resolve_cases_path(outside, config=cfg)
    assert resolved == repo_root / "evals" / "cases.json"
    cal = evals_api.calibrate_sensors(evals_api.load_cases(resolved))
    assert cal["ok"] is True and cal["checked"] >= 5
