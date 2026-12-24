"""Comprehensive unit & integration tests for Agent Harness V3 maturity deliverables:
1. Unified Colophon ticket integration & `harness work` lifecycle (online, offline, sync, leak-gating).
2. Deterministic Tree-SHA Verification Receipts, cache reuse/invalidation, flake history, and hard landing gates.
3. Normalized CLI surface (`verify`, `land check`, `lock list`, `migration list`), `doctor` copy/shared-rules
   convergence, and `--workspace` readiness audit (`--fix`).
4. Watchdog loop/churn/bloat visibility and upgraded `harness stats` KPIs.
5. Strengthened `harness eval` (`list`, `--commit` historical fix capture, all 6 AST rules calibrated).
6. Zero-boot pure AST route & prefix resolver (`harness routes` for FastAPI, Next.js, Express/Hono, `--ref`).
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path

import pytest

import harness_cli
from harness_core import (
    colophon_tickets,
    consult,
    evals_api,
    gc,
    land,
    leak,
    locks,
    paths,
    radar,
    receipts,
    routes,
    sensors,
    skills,
    telemetry,
    verify,
    watchdog,
    work,
)
from harness_core.errors import HarnessError


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(repo: Path, branch: str = "main") -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", branch)
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")


def _cfg(tmp_path: Path) -> paths.HarnessPaths:
    return paths.resolve(
        {
            "HOME": str(tmp_path / "home"),
            "XDG_STATE_HOME": str(tmp_path / "state"),
            "XDG_CONFIG_HOME": str(tmp_path / "config"),
            "XDG_DATA_HOME": str(tmp_path / "data"),
            "XDG_CACHE_HOME": str(tmp_path / "cache"),
        }
    )


def _make_fake_colophon(tmp_path: Path, *, online: bool = True) -> tuple[Path, Path]:
    """Create an executable mock `colophon` CLI backed by a JSON state file."""
    state_file = tmp_path / "colophon_state.json"
    state_file.write_text(
        json.dumps(
            {
                "online": online,
                "next_num": 1,
                "projects": [{"key": "ACME", "role": "admin", "name": "Acme App"}],
                "issues": {},
                "comments": [],
                "moves": [],
            }
        ),
        encoding="utf-8",
    )
    script = tmp_path / "fake-colophon"
    script.write_text(
        f"""#!{sys.executable}
import json, sys
from pathlib import Path

STATE = Path({str(state_file)!r})
db = json.loads(STATE.read_text(encoding="utf-8"))
args = sys.argv[1:]

if not db.get("online", True):
    sys.stderr.write("not signed in\\n")
    sys.exit(1)

if args[:2] == ["whoami", "--json"]:
    print(json.dumps({{
        "workspace": {{"id": "ws-uuid-1", "subdomain": "example-cloud"}},
        "person": {{"id": "p-1", "name": "Test Owner", "role": "owner"}},
        "scopes": ["publish", "tickets", "projects"],
        "tickets": {{"contract": "1"}},
    }}))
    sys.exit(0)

if args[:2] == ["project", "list"]:
    for p in db["projects"]:
        print(f"{{p['key']:<10}} {{p['role']:<9}} {{p['name']}}")
    sys.exit(0)

if args[:2] == ["issue", "list"]:
    proj = ""
    if "--project" in args:
        proj = args[args.index("--project") + 1]
    out = [v for v in db["issues"].values() if not proj or v["project"] == proj]
    print(json.dumps(out))
    sys.exit(0)

if args[:2] == ["issue", "view"]:
    key = args[2]
    iss = db["issues"].get(key)
    if not iss:
        sys.exit(1)
    print(json.dumps(iss))
    sys.exit(0)

if args[:2] == ["issue", "create"]:
    proj = args[args.index("--project") + 1]
    summary = args[args.index("--summary") + 1]
    num = db["next_num"]
    db["next_num"] = num + 1
    key = f"{{proj}}-{{num}}"
    db["issues"][key] = {{
        "key": key,
        "project": proj,
        "summary": summary,
        "status": "in_progress",
        "status_category": "in_progress",
        "priority": "medium",
        "version": 1,
        "transitions": [
            {{"id": "done", "name": "Done", "to": "done", "to_category": "done"}},
            {{"id": "hand_back", "name": "Hand back", "to": "handed_back", "to_category": "in_progress"}},
        ],
    }}
    STATE.write_text(json.dumps(db), encoding="utf-8")
    print(json.dumps(db["issues"][key]))
    sys.exit(0)

if args[:2] == ["issue", "comment"]:
    key = args[2]
    body = sys.stdin.read().strip()
    db["comments"].append({{"key": key, "body": body}})
    STATE.write_text(json.dumps(db), encoding="utf-8")
    print(json.dumps({{"ok": True, "key": key}}))
    sys.exit(0)

if args[:2] == ["issue", "move"]:
    key = args[2]
    tr = args[3]
    comment = args[args.index("--comment") + 1] if "--comment" in args else ""
    if key in db["issues"]:
        db["issues"][key]["status"] = tr
        db["issues"][key]["version"] += 1
    db["moves"].append({{"key": key, "transition": tr, "comment": comment}})
    STATE.write_text(json.dumps(db), encoding="utf-8")
    print(json.dumps({{"ok": True, "key": key, "status": tr}}))
    sys.exit(0)

sys.stderr.write(f"unsupported args: {{args}}\\n")
sys.exit(2)
""",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script, state_file


def test_work_lifecycle_colophon_online_offline_sync_and_leak_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _cfg(tmp_path)
    fake_bin, state_file = _make_fake_colophon(tmp_path, online=True)
    monkeypatch.setenv("HARNESS_COLOPHON_BIN", str(fake_bin))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("T3CODE_THREAD_ID", "thread-work-1")

    ws = tmp_path / "acme_workspace"
    _init_repo(ws, "main")
    (ws / "alembic/versions").mkdir(parents=True)
    (ws / "alembic/versions/0001_init.py").write_text(
        'revision = "0001"\ndown_revision = None\n', encoding="utf-8"
    )
    (ws / "app.py").write_text(
        "def double(x: int) -> int:\n    return x * 2\n", encoding="utf-8"
    )
    _git(ws, "add", ".")
    _git(ws, "commit", "-q", "-m", "init")

    # 1. Auto-discovery matches workspace name "acme_workspace" -> project ACME; unrelated dir does not.
    projs = colophon_tickets.list_projects(binary=str(fake_bin))
    assert colophon_tickets.discover_project(ws, projects=projs) == (
        "ACME",
        "auto_matched",
    )
    other = tmp_path / "totally_different"
    other.mkdir()
    assert colophon_tickets.discover_project(other, projects=projs) == (
        "",
        "unconfigured",
    )

    # 2. Leak gating blocks outbound ticket creation containing a secret before hitting Colophon!
    actor = radar.current_actor()
    fake_aws = "".join(["AK", "IA", "98765432", "10ABCDEF"])
    with pytest.raises(HarnessError) as exc_info:
        work.start_work(
            cfg, ws, actor, title=f"Rotate key {fake_aws}", colophon_bin=str(fake_bin)
        )
    assert exc_info.value.code == "work_leak_detected"
    assert json.loads(state_file.read_text(encoding="utf-8"))["issues"] == {}

    # 3. Start creates ACME-1, claims Radar files; re-starting same ticket is idempotent!
    started = work.start_work(
        cfg,
        ws,
        actor,
        title="Add billing batch helper",
        raw_files=["app.py"],
        colophon_bin=str(fake_bin),
    )
    assert started["item"]["id"] == "ACME-1"
    assert started["item"]["synced"] is True
    assert radar.active_claims(cfg, ws)[0][0].path == "app.py"

    rebound = work.start_work(
        cfg, ws, actor, ticket_key="ACME-1", colophon_bin=str(fake_bin)
    )
    assert rebound["item"]["id"] == "ACME-1"
    assert len(json.loads(state_file.read_text(encoding="utf-8"))["issues"]) == 1

    # 4. Verify emits Tree-SHA receipt; submit reuses it and posts receipt + review ref to Colophon!
    v_res = work.verify_work(cfg, ws, actor, work_id="ACME-1", run_tests=False)
    assert v_res["ok"] is True
    assert v_res["verify"]["receipt_id"].startswith("rcpt-")

    s_res = work.submit_work(
        cfg,
        ws,
        actor,
        work_id="ACME-1",
        review_ref="cold-review#1",
        note="Ready for merge",
        colophon_bin=str(fake_bin),
    )
    assert s_res["ok"] is True
    assert s_res["comment_posted"] is True
    assert s_res["land_check"]["receipt"]["cached"] is True
    db_after_submit = json.loads(state_file.read_text(encoding="utf-8"))
    assert len(db_after_submit["comments"]) == 1
    assert "rcpt-" in db_after_submit["comments"][0]["body"]
    assert "cold-review#1" in db_after_submit["comments"][0]["body"]

    # 5. Acquire a lock & migration slot, then `work land` transitions ACME-1 -> done & releases all resources!
    locks.acquire_lock(cfg, ws, actor, "qa-deploy")
    locks.allocate_migration(cfg, ws, actor, slug="billing_batch")
    landed = work.land_work(
        cfg,
        ws,
        actor,
        work_id="ACME-1",
        landed_sha=_git(ws, "rev-parse", "HEAD"),
        transition="done",
        colophon_bin=str(fake_bin),
    )
    assert landed["ok"] is True
    assert landed["transitioned_to"] == "done"
    assert landed["released"] == {"radar_claims": 1, "locks": 1, "migrations": 1}
    assert radar.active_claims(cfg, ws)[0] == []
    assert locks.list_locks(cfg, ws) == []
    assert locks.list_migrations(cfg, ws) == []

    # 6. Offline fallback + `work sync` reconciles queued ticket + comment once back online!
    db_cur = json.loads(state_file.read_text(encoding="utf-8"))
    db_cur["online"] = False
    state_file.write_text(json.dumps(db_cur), encoding="utf-8")

    off = work.start_work(
        cfg,
        ws,
        actor,
        title="Offline queue test",
        project_key="ACME",
        raw_files=["app.py"],
        colophon_bin=str(fake_bin),
    )
    assert off["item"]["id"].startswith("LOCAL-")
    assert off["item"]["synced"] is False

    # Bring Colophon back online and run `harness work sync` via CLI (also checking flag order!).
    db_cur["online"] = True
    state_file.write_text(json.dumps(db_cur), encoding="utf-8")
    assert harness_cli.main(["work", "--workspace", str(ws), "sync", "--json"]) == 0
    sync_out = json.loads(capsys.readouterr().out)
    assert sync_out["ok"] is True and sync_out["synced_items"] == 1
    assert "ACME-2" in json.loads(state_file.read_text(encoding="utf-8"))["issues"]

    # CLI `work status` works with flags before OR after subcommand.
    assert harness_cli.main(["work", "status", "--workspace", str(ws), "--json"]) == 0
    st_out = json.loads(capsys.readouterr().out)
    assert st_out["project_key"] == "ACME"


def test_tree_sha_receipts_cache_invalidation_flakes_and_branch_ast_gate(
    tmp_path: Path,
) -> None:
    cfg = _cfg(tmp_path)
    repo = tmp_path / "svc"
    _init_repo(repo, "main")
    mod = repo / "calc.py"
    mod.write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8"
    )
    (repo / "tests").mkdir()
    (repo / "tests" / "test_calc.py").write_text(
        "import sys\nfrom pathlib import Path\n\n"
        "sys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n"
        "from calc import add\n\n\ndef test_add() -> None:\n    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )
    _git(repo, "add", "calc.py", "tests/test_calc.py")
    _git(repo, "commit", "-q", "-m", "init")

    (repo / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    (repo / "pytest.ini").touch()
    actor = radar.Actor("t-rcpt", "antigravity", True)

    # 1. First verify misses cache and saves a Tree-SHA receipt; second hits cache immediately!
    r1 = verify.verify_changed(cfg, repo, actor, ["calc.py"], run_tests=True)
    assert r1["ok"] is True and r1["cached"] is False
    assert r1["receipt_id"] and r1["tree_sha"]

    r2 = verify.verify_changed(cfg, repo, actor, ["calc.py"], run_tests=True)
    assert r2["ok"] is True and r2["cached"] is True
    assert r2["receipt_id"] == r1["receipt_id"]

    # 2. Mutating the file invalidates the receipt (different tree_sha & files_digest)!
    mod.write_text(
        "def add(a: int, b: int) -> int:\n    return a + b + 0\n", encoding="utf-8"
    )
    r3 = verify.verify_changed(cfg, repo, actor, ["calc.py"], run_tests=False)
    assert r3["ok"] is True and r3["cached"] is False
    assert r3["tree_sha"] != r1["tree_sha"]

    # 3. `--no-tests` receipt does NOT satisfy `run_tests=True`, and policy change invalidates too!
    r4 = verify.verify_changed(cfg, repo, actor, ["calc.py"], run_tests=True)
    assert r4["cached"] is False
    (repo / ".harness-sensors.json").write_text(
        json.dumps({"disabled_rules": ["arch.broad_git_stage"]}), encoding="utf-8"
    )
    r5 = verify.verify_changed(cfg, repo, actor, ["calc.py"], run_tests=True)
    assert r5["cached"] is False

    # 4. Flake detection: same tree_sha with both pass and fail in step_history!
    fp = receipts.compute_tree_fingerprint(repo, ["calc.py"])
    receipts.save_receipt(
        cfg,
        repo,
        actor,
        fingerprint=fp,
        targets=["calc.py"],
        sensor_findings=[],
        steps=[
            {
                "name": "pytest-mapped",
                "repo": repo.name,
                "ok": False,
                "duration_ms": 12.0,
            }
        ],
        ok=False,
        duration_ms=12.0,
    )
    receipts.save_receipt(
        cfg,
        repo,
        actor,
        fingerprint=fp,
        targets=["calc.py"],
        sensor_findings=[],
        steps=[
            {
                "name": "pytest-mapped",
                "repo": repo.name,
                "ok": True,
                "duration_ms": 11.0,
            }
        ],
        ok=True,
        duration_ms=11.0,
    )
    flaky = receipts.flaky_summary(cfg, repo, days=7)
    assert any(f["step"] == "pytest-mapped" for f in flaky["flaky_steps"])

    # 5. `land_branch` scans AST sensors on a committed branch ref (NOT just worktree dirs!).
    _git(repo, "checkout", "-q", "-b", "feat/bad-loop")
    (repo / "loop.py").write_text(
        "def fetch(db, ids):\n"
        "    out = []\n"
        "    for i in ids:\n"
        "        out.append(db.execute('SELECT 1', (i,)))\n"
        "    return out\n",
        encoding="utf-8",
    )
    _git(repo, "add", "loop.py")
    _git(repo, "commit", "-q", "-m", "add n+1 loop")
    _git(repo, "checkout", "-q", "main")

    blocked = land.land_branch(cfg, repo, actor, "feat/bad-loop", into_ref="main")
    assert blocked["ok"] is False
    assert blocked["verdict"] == "BLOCKED"
    assert any(f["rule"] == "arch.n_plus_one_loop" for f in blocked["sensor_findings"])
    assert any(
        a["category"] == "sensor" and a["fix"] for a in blocked["actionable_failures"]
    )

    # Stats reflects p50/p95, cache hit rate, land pass rate, and flaky steps!
    stats = telemetry.summarize(cfg, workspace=repo, days=7)
    assert stats["verify_changed"]["cache_hits"] >= 1
    assert stats["verify_changed"]["p50_ms"] is not None
    assert stats["verify_changed"]["p95_ms"] is not None
    assert stats["land"]["runs"] >= 1


def test_cli_normalization_doctor_synced_copy_and_workspace_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path / "home"
    bin_dir = home / "bin"
    bin_dir.mkdir(parents=True)
    for key in list(os.environ):
        if key.startswith(("XDG_", "GIT_")) or key in (
            "CODEX_HOME",
            "CLAUDE_CONFIG_DIR",
            "T3CODE_HOME",
        ):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(home))

    # Minimal checkout with 1 validated skill
    root = tmp_path / "checkout"
    (root / "packages/harness-cli").mkdir(parents=True)
    (root / "packages/harness-core").mkdir()
    (root / "pyproject.toml").touch()
    (root / "skills/centaur").mkdir(parents=True)
    (root / "skills/centaur/SKILL.md").write_text(
        "---\nname: centaur\ndescription: Check assumptions.\n---\n# Centaur\n",
        encoding="utf-8",
    )
    (root / "skills/manifest.json").write_bytes(
        skills.build_manifest(root, harness_version=version("harness-core"))
    )

    # Physical matching copy in Claude + symlink-to-copy in Codex (shared-rules sync layout)
    claude_copy = home / ".claude/skills/centaur"
    shutil.copytree(root / "skills/centaur", claude_copy)
    (home / ".agents/skills").mkdir(parents=True)
    (home / ".agents/skills/centaur").symlink_to(claude_copy)

    # Create a workspace with nested .git trap + bloated AGENTS.md + merged stale worktree
    ws = tmp_path / "bad_ws"
    _init_repo(ws, "main")
    child = ws / "Backend"
    _init_repo(child, "main")
    (child / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(child, "add", "app.py")
    _git(child, "commit", "-q", "-m", "init")
    (ws / "AGENTS.md").write_text("# Bloat\n" * 280, encoding="utf-8")
    _git(child, "update-ref", "refs/remotes/origin/main", "HEAD")
    wt = tmp_path / "wt-merged"
    _git(child, "worktree", "add", "-b", "feat/already-merged", str(wt))

    monkeypatch.chdir(root)
    assert harness_cli.main(
        ["doctor", "--checkout", str(root), "--workspace", str(ws), "--json"]
    ) in (0, 3)
    doc = json.loads(capsys.readouterr().out)
    checks_by_code = {c["code"]: c for c in doc["checks"]}
    # Both Claude physical copy and Codex symlink-to-copy are recognized as OK!
    skill_checks = [c for c in doc["checks"] if c["code"] == "skills.link"]
    assert len(skill_checks) >= 2
    assert all(
        c["state"] == "ok" and "synced copy" in c["message"] for c in skill_checks
    )
    # Workspace audit detects nested .git trap, bloated AGENTS.md, and merged worktree!
    assert checks_by_code["workspace.nested_git"]["state"] == "you"
    assert checks_by_code["workspace.rules_bloat"]["state"] == "you"
    assert checks_by_code["workspace.stale_worktrees"]["state"] == "you"

    # CLI normalization: `lock list`, `migration list`, `verify`, `land check`, flags before & after!
    assert harness_cli.main(["lock", "--workspace", str(child), "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["locks"] == []
    assert harness_cli.main(["lock", "list", "--workspace", str(child), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["locks"] == []
    assert (
        harness_cli.main(["migration", "--workspace", str(child), "list", "--json"])
        == 0
    )
    assert json.loads(capsys.readouterr().out)["migrations"] == []
    assert (
        harness_cli.main(["verify", "--workspace", str(child), "app.py", "--no-tests"])
        == 0
    )
    assert "verify: OK" in capsys.readouterr().out
    assert harness_cli.main(["land", "check", "--workspace", str(child), "app.py"]) == 0
    assert "land-check: OK" in capsys.readouterr().out


def test_evals_historical_commit_capture_and_full_builtin_calibration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    repo = tmp_path / "svc"
    _init_repo(repo, "main")
    f = repo / "worker.py"
    f.write_text(
        "def run():\n    try:\n        return 1\n    except Exception:\n        pass\n",
        encoding="utf-8",
    )
    _git(repo, "add", "worker.py")
    _git(repo, "commit", "-q", "-m", "buggy")
    f.write_text(
        "def run():\n    try:\n        return 1\n    except ValueError:\n        raise\n",
        encoding="utf-8",
    )
    _git(repo, "add", "worker.py")
    _git(repo, "commit", "-q", "-m", "fix silent except")
    fix_sha = _git(repo, "rev-parse", "HEAD")

    cases_file = repo / ".harness-evals" / "cases.json"
    assert (
        harness_cli.main(
            [
                "eval",
                "add-case",
                "--workspace",
                str(repo),
                "--file",
                str(cases_file),
                "--id",
                "hist-silent-fix",
                "--rule",
                "arch.silent_except",
                "--from-git-fix",
                "worker.py",
                "--commit",
                fix_sha,
            ]
        )
        == 0
    )
    assert "SAVED hist-silent-fix" in capsys.readouterr().out
    assert harness_cli.main(["eval", "list", "--file", str(cases_file)]) == 0
    assert "hist-silent-fix" in capsys.readouterr().out

    # Built-in repo evals calibrate ALL 6 AST rules in sensors.ALL_RULES at 100%!
    repo_root = Path(__file__).resolve().parents[1]
    cal = evals_api.calibrate_sensors(
        evals_api.load_cases(repo_root / "evals" / "cases.json")
    )
    assert cal["ok"] is True and cal["pass_rate_pct"] == 100.0
    covered_rules = {r["rule"] for r in cal["results"]}
    assert covered_rules == set(sensors.ALL_RULES)


def test_ast_routes_fastapi_nested_prefixes_ref_mode_nextjs_and_express(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    ws = tmp_path / "mono"
    be = ws / "backend"
    fe = ws / "frontend"
    _init_repo(be, "main")
    _init_repo(fe, "main")

    # 1. FastAPI nested routers + constant prefix + Settings attribute + relative include_router!
    (be / "app/api/v1/routes").mkdir(parents=True)
    (be / "app/__init__.py").write_text("", encoding="utf-8")
    (be / "app/api/__init__.py").write_text("", encoding="utf-8")
    (be / "app/api/v1/__init__.py").write_text("", encoding="utf-8")
    (be / "app/api/v1/routes/__init__.py").write_text("", encoding="utf-8")
    (be / "app/config.py").write_text(
        'class Settings:\n    API_V1_STR: str = "/api/v1"\nsettings = Settings()\n',
        encoding="utf-8",
    )
    (be / "app/api/v1/routes/leaf.py").write_text(
        "from fastapi import APIRouter, Depends\n"
        'router = APIRouter(prefix="/items")\n'
        '@router.get("/{item_id}")\n'
        "async def get_item(item_id: str, include_archived: bool = False, db=Depends(get_db)):\n"
        "    return item_id\n",
        encoding="utf-8",
    )
    (be / "app/api/v1/routes/group.py").write_text(
        "from fastapi import APIRouter\n"
        "from . import leaf\n"
        'router = APIRouter(prefix="/catalog")\n'
        'router.include_router(leaf.router, prefix="/v2")\n'
        '@router.post("/sync")\n'
        "def sync_catalog(tenant_id: str):\n"
        "    return True\n",
        encoding="utf-8",
    )
    (be / "app/main.py").write_text(
        "from fastapi import FastAPI\n"
        "from app.api.v1.routes import group\n"
        "from app.config import settings\n"
        "app = FastAPI()\n"
        "API = settings.API_V1_STR\n"
        "app.include_router(group.router, prefix=API)\n",
        encoding="utf-8",
    )
    _git(be, "add", ".")
    _git(be, "commit", "-q", "-m", "v1 routes")
    v1_sha = _git(be, "rev-parse", "HEAD")

    # Add a second route in working tree only (not in v1_sha!)
    (be / "app/api/v1/routes/leaf.py").write_text(
        "from fastapi import APIRouter, Depends\n"
        'router = APIRouter(prefix="/items")\n'
        '@router.get("/{item_id}")\n'
        "async def get_item(item_id: str, include_archived: bool = False, db=Depends(get_db)):\n"
        "    return item_id\n"
        '@router.delete("/{item_id}")\n'
        "async def delete_item(item_id: str):\n"
        "    return None\n",
        encoding="utf-8",
    )

    # 2. Next.js App Router + Express routes in frontend repo
    (fe / "src/app/(dashboard)/api/reports/[id]").mkdir(parents=True)
    (fe / "src/app/(dashboard)/api/reports/[id]/route.ts").write_text(
        "export async function GET() { return new Response('ok'); }\n"
        "export const POST = async () => new Response('created');\n",
        encoding="utf-8",
    )
    (fe / "src/app/(marketing)/pricing").mkdir(parents=True)
    (fe / "src/app/(marketing)/pricing/page.tsx").write_text(
        "export default function PricingPage() { return null; }\n",
        encoding="utf-8",
    )
    (fe / "src/server.ts").write_text(
        "import express from 'express';\n"
        "const sub = express.Router();\n"
        "sub.get('/health', () => {});\n"
        "app.use('/internal', sub);\n",
        encoding="utf-8",
    )
    _git(fe, "add", ".")
    _git(fe, "commit", "-q", "-m", "fe routes")

    # Verify working-tree FastAPI nested prefix resolution + Depends() filtering!
    wt_rep = routes.scan_routes(ws, repo_rel="backend")
    by_key = {(r["method"], r["path"]): r for r in wt_rep["routes"]}
    assert ("GET", "/api/v1/catalog/v2/items/{item_id}") in by_key
    assert ("DELETE", "/api/v1/catalog/v2/items/{item_id}") in by_key
    assert ("POST", "/api/v1/catalog/sync") in by_key
    get_r = by_key[("GET", "/api/v1/catalog/v2/items/{item_id}")]
    assert get_r["handler"] == "get_item"
    assert list(get_r["params"]) == [
        "item_id",
        "include_archived",
    ]  # db=Depends(...) excluded!

    # Verify `--ref` mode extracts exact routes at historical commit v1_sha (no DELETE yet)!
    ref_rep = routes.scan_routes(ws, repo_rel="backend", ref=v1_sha)
    ref_keys = {(r["method"], r["path"]) for r in ref_rep["routes"]}
    assert ("GET", "/api/v1/catalog/v2/items/{item_id}") in ref_keys
    assert ("DELETE", "/api/v1/catalog/v2/items/{item_id}") not in ref_keys

    # Verify Next.js App Router (route groups stripped!) + Express mount prefix!
    fe_rep = routes.scan_routes(ws, repo_rel="frontend")
    fe_keys = {(r["method"], r["path"]) for r in fe_rep["routes"]}
    assert ("GET", "/api/reports/[id]") in fe_keys
    assert ("POST", "/api/reports/[id]") in fe_keys
    assert ("PAGE", "/pricing") in fe_keys
    assert ("GET", "/internal/health") in fe_keys

    # Verify CLI `harness routes` output & filtering
    assert (
        harness_cli.main(
            [
                "routes",
                "--workspace",
                str(ws),
                "--repo",
                "backend",
                "--filter",
                "catalog/v2",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "GET    /api/v1/catalog/v2/items/{item_id}" in out
    assert "sync_catalog" not in out


def test_watchdog_stale_worktrees_and_brief_bloat(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    repo = tmp_path / "app"
    _init_repo(repo, "main")
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "a.py")
    _git(repo, "commit", "-q", "-m", "init")

    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    wt = tmp_path / "wt-done"
    _git(repo, "worktree", "add", "-b", "feat/done", str(wt))
    stale = watchdog.stale_worktrees(repo)
    assert len(stale) == 1 and stale[0]["branch"] == "feat/done"

    brief_txt, _ = radar.build_brief(cfg, repo, quiet_if_clean=True)
    assert "Worktree bloat: 1 stale/merged worktree(s)" in brief_txt
    assert len(brief_txt.splitlines()) <= 10


@pytest.mark.usefixtures("isolated_agent_environment", "review_catalog")
def test_cross_provider_consult_allowlist_high_risk_and_same_provider_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _cfg(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("T3CODE_THREAD_ID", "thread-consult-1")

    ws = tmp_path / "app"
    _init_repo(ws, "main")
    (ws / "auth").mkdir()
    auth_file = ws / "auth" / "rls_policy.py"
    auth_file.write_text(
        "def check_tenant(tid: str) -> bool:\n    return bool(tid)\n", encoding="utf-8"
    )
    _git(ws, "add", ".")
    _git(ws, "commit", "-q", "-m", "init")

    # 1. Opposite-provider selection across all 3 author providers with default pool!
    for author_env, expected_author in (
        (
            # The two-vendor host proves a family only with a recognised model.
            {
                "ANTIGRAVITY_CONVERSATION_ID": "c1",
                "HARNESS_AUTHOR_MODEL": "gemini-test-1",
            },
            "antigravity",
        ),
        ({"CODEX_THREAD_ID": "t1"}, "codex"),
        ({"CLAUDE_CODE_SESSION_ID": "s1"}, "claudeAgent"),
    ):
        pick = consult.pick_reviewer_target(ws, env=author_env)
        assert pick["author_provider"] == expected_author
        assert pick["reviewer_provider"] != expected_author
        assert pick["cross_provider"] is True
        assert pick["target"]["providerInstanceId"] == pick["reviewer_provider"]
        assert pick["target"]["model"]

    # 2. Per-workspace `.harness.toml` allowlist enforcement!
    (ws / ".harness.toml").write_text(
        "[review]\n"
        "cross_provider_review = true\n"
        'high_risk_paths = ["auth", "payments/"]\n\n'
        "[[review.allowed_models]]\n"
        'provider = "codex"\n'
        'providerInstanceId = "codex-custom"\n'
        'model = "gpt-5.4-mini"\n'
        'options = { reasoningEffort = "xhigh" }\n\n'
        "[[review.allowed_models]]\n"
        'provider = "antigravity"\n'
        'providerInstanceId = "agy-custom"\n'
        'model = "gemini-3.1-pro"\n',
        encoding="utf-8",
    )
    pick_custom = consult.pick_reviewer_target(
        ws, env={"ANTIGRAVITY_CONVERSATION_ID": "c2"}
    )
    assert pick_custom["policy_source"] == ".harness.toml"
    assert pick_custom["reviewer_provider"] == "codex"
    assert pick_custom["target"] == {
        "providerInstanceId": "codex-custom",
        "model": "gpt-5.4-mini",
        "options": {"reasoningEffort": "xhigh"},
    }

    # 3. High-risk path escalation in `land_check` + recommended target in `--review-packet`!
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "c2")
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    actor = radar.current_actor()
    lc = radar.land_check(cfg, ws, actor, ["auth/rls_policy.py"])
    assert lc["high_risk_paths"] == ["auth/rls_policy.py"]
    assert "harness consult" in lc["consult_suggestion"]
    packet_md = radar.build_review_packet(ws, lc)
    assert "Recommended Opposite-Provider Reviewer" in packet_md
    assert "gpt-5.4-mini" in packet_md

    # 4. Recording a SAME-provider review triggers a clear warning in `land_check` & `land_branch`!
    assert (
        harness_cli.main(
            [
                "consult",
                "--workspace",
                str(ws),
                "--record-verdict",
                "pass",
                "--author-provider",
                "antigravity",
                "--reviewer-provider",
                "antigravity",
                "--reviewer-model",
                "gemini-3.1-pro",
                "auth/rls_policy.py",
            ]
        )
        == 0
    )
    assert "SAME-PROVIDER" in capsys.readouterr().out
    lc_same = radar.land_check(cfg, ws, actor, ["auth/rls_policy.py"])
    assert "same provider" in lc_same["same_provider_review_warning"].lower()

    # 5. Recording an authenticated OPPOSITE-provider review (via consult dispatch from the reviewer thread)
    # clears the warning and improves `harness stats` coverage!
    assert (
        harness_cli.main(
            [
                "consult",
                "--workspace",
                str(ws),
                "--mode",
                "review",
                # The author's host serves two vendors: it names the model it ran.
                "--author-model",
                "gemini-test-1",
                "--json",
                "auth/rls_policy.py",
            ]
        )
        == 0
    )
    rev_pkt = json.loads(capsys.readouterr().out)
    rev_disp_id = str(rev_pkt["dispatch_id"])
    assert rev_disp_id.startswith("disp-")
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    monkeypatch.setenv("CODEX_THREAD_ID", "thread-codex-reviewer")
    monkeypatch.setenv("T3CODE_THREAD_ID", "thread-codex-reviewer")
    assert (
        harness_cli.main(
            [
                "consult",
                "--workspace",
                str(ws),
                "--record-verdict",
                "pass",
                "--dispatch",
                rev_disp_id,
                "--reviewer-run-id",
                "run-rls-review",
                "--reviewer-provider",
                "codex",
                "--reviewer-model",
                "gpt-5.4-mini",
                "auth/rls_policy.py",
            ]
        )
        == 0
    )
    assert "cross-provider" in capsys.readouterr().out
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "c2")
    monkeypatch.setenv("T3CODE_THREAD_ID", "thread-consult-1")
    lc_cross = radar.land_check(cfg, ws, actor, ["auth/rls_policy.py"])
    assert lc_cross["same_provider_review_warning"] == ""

    # 6. `harness consult --json` emits full opposite-provider `delegate_task` payload & tracks telemetry!
    assert (
        harness_cli.main(
            [
                "consult",
                "--workspace",
                str(ws),
                "--mode",
                "second-opinion",
                "--topic",
                "Verify RLS tenant scoping",
                "--json",
                "auth/rls_policy.py",
            ]
        )
        == 0
    )
    c_out = json.loads(capsys.readouterr().out)
    assert c_out["ok"] is True
    assert c_out["selection"]["reviewer_provider"] == "codex"
    assert c_out["delegate_task"]["target"]["model"] == "gpt-5.4-mini"

    stats = telemetry.summarize(cfg, workspace=ws, days=7)
    assert stats["reviews"]["consults_routed"] >= 1
    assert stats["reviews"]["recorded"] == 2
    assert stats["reviews"]["cross_provider"] == 1
    assert stats["reviews"]["cross_provider_rate_pct"] == 50.0

    # 7. Watchdog loop nudge explicitly recommends `harness consult`!
    for _ in range(2):
        assert (
            watchdog.record_tool_event(
                cfg, ws, actor, tool_name="Bash", target="pytest", failed=True
            )
            == ""
        )
    loop_nudge = watchdog.record_tool_event(
        cfg, ws, actor, tool_name="Bash", target="pytest", failed=True
    )
    assert "harness consult" in loop_nudge
    assert "delegate_task" in loop_nudge


def test_routes_schema_resolution_and_cycle_guard(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "svc"
    _init_repo(repo, "main")
    (repo / "app" / "schemas").mkdir(parents=True)
    (repo / "app" / "api" / "v1").mkdir(parents=True)
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "schemas" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "api" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "api" / "v1" / "__init__.py").write_text("", encoding="utf-8")

    (repo / "app" / "schemas" / "items.py").write_text(
        "from __future__ import annotations\n"
        "from dataclasses import dataclass, field\n"
        "from pydantic import BaseModel, Field\n\n"
        "class BaseAudited(BaseModel):\n"
        "    tenant_id: str\n\n"
        "class TagIn(BaseModel):\n"
        "    key: str\n"
        "    value: str = 'default'\n\n"
        "class CreateItemIn(BaseAudited):\n"
        "    title: str = Field(..., min_length=1)\n"
        "    qty: int = Field(default=1)\n"
        "    tags: list[TagIn] = Field(default_factory=list)\n\n"
        "class NodeOut(BaseModel):\n"
        "    id: str\n"
        "    children: list[NodeOut] = []\n\n"
        "@dataclass\n"
        "class HealthOut:\n"
        "    ok: bool\n"
        "    notes: list[str] = field(default_factory=list)\n",
        encoding="utf-8",
    )
    (repo / "app" / "api" / "v1" / "items.py").write_text(
        "from fastapi import APIRouter\n"
        "from app.schemas.items import CreateItemIn, HealthOut, NodeOut\n\n"
        "router = APIRouter(prefix='/items')\n\n"
        "@router.post('', response_model=NodeOut)\n"
        "async def create_item(\n"
        "    payload: CreateItemIn,\n"
        "    db: AsyncSessionDep,\n"
        "    user: CurrentUserDep,\n"
        ") -> NodeOut:\n"
        "    return NodeOut(id='1')\n\n"
        "@router.get('/health')\n"
        "def get_health() -> HealthOut:\n"
        "    return HealthOut(ok=True)\n",
        encoding="utf-8",
    )
    (repo / "app" / "main.py").write_text(
        "from fastapi import FastAPI\n"
        "from app.api.v1 import items\n\n"
        "app = FastAPI()\n"
        "app.include_router(items.router, prefix='/api/v1')\n",
        encoding="utf-8",
    )
    (repo / "web" / "types.ts").parent.mkdir(parents=True)
    (repo / "web" / "types.ts").write_text(
        "export interface ItemPayload {\n  title: string;\n  qty?: number;\n}\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "v1 schemas")
    v1_sha = _git(repo, "rev-parse", "HEAD")

    # Mutate working tree so we verify BOTH working-tree and `--ref v1_sha` resolve accurately!
    (repo / "app" / "schemas" / "items.py").write_text(
        (repo / "app" / "schemas" / "items.py")
        .read_text(encoding="utf-8")
        .replace("qty: int = Field(default=1)", "quantity: int = Field(default=2)"),
        encoding="utf-8",
    )

    wt_rep = routes.scan_routes(repo, filter_text="items", include_schema=True)
    by_path = {(r["method"], r["path"]): r for r in wt_rep["routes"]}
    post_item = by_path[("POST", "/api/v1/items")]
    assert post_item["request_model"] == "CreateItemIn"
    assert post_item["response_model"] == "NodeOut"
    req_fields = {f["name"]: f for f in post_item["request_schema"]["fields"]}
    assert set(req_fields) == {"tenant_id", "title", "quantity", "tags"}
    assert req_fields["tenant_id"]["required"] is True
    assert req_fields["title"]["required"] is True
    assert req_fields["quantity"]["required"] is False
    assert req_fields["quantity"]["default"] == "2"
    assert "TagIn" in req_fields["tags"]["nested"]
    assert {f["name"] for f in req_fields["tags"]["nested"]["TagIn"]["fields"]} == {
        "key",
        "value",
    }
    # Self-referential cycle guard on NodeOut.children!
    resp_fields = {f["name"]: f for f in post_item["response_schema"]["fields"]}
    assert resp_fields["children"]["nested"]["NodeOut"] == {"cycle": True}

    # Dataclass return annotation resolves too!
    health_r = by_path[("GET", "/api/v1/items/health")]
    assert health_r["response_model"] == "HealthOut"
    assert {f["name"] for f in health_r["response_schema"]["fields"]} == {"ok", "notes"}

    # Historical `--ref v1_sha` via batched git cat-file resolves old `qty` field name!
    ref_rep = routes.scan_routes(
        repo, ref=v1_sha, filter_text="items", include_schema=True
    )
    ref_post = next(r for r in ref_rep["routes"] if r["method"] == "POST")
    ref_fields = {f["name"] for f in ref_post["request_schema"]["fields"]}
    assert "qty" in ref_fields and "quantity" not in ref_fields

    # TypeScript interface schema parser sanity check
    ts_schemas = routes.extract_ts_schemas(
        "web/types.ts", (repo / "web" / "types.ts").read_text(encoding="utf-8")
    )
    assert "ItemPayload" in ts_schemas
    assert [f.name for f in ts_schemas["ItemPayload"].fields] == ["title", "qty"]
    assert ts_schemas["ItemPayload"].fields[0].required is True
    assert ts_schemas["ItemPayload"].fields[1].required is False

    # CLI `harness routes --schema` text output includes payload tables
    assert (
        harness_cli.main(
            ["routes", "--workspace", str(repo), "--schema", "--filter", "items"]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "request  CreateItemIn" in out
    assert "tenant_id: str [required]" in out
    assert "-> NodeOut (cycle)" in out


def test_routes_check_callers_and_land_caller_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("T3CODE_THREAD_ID", "thread-drift-1")

    ws = tmp_path / "multi"
    be = ws / "backend"
    fe = ws / "frontend"
    _init_repo(be, "main")
    _init_repo(fe, "main")

    (be / "app").mkdir()
    (be / "app" / "main.py").write_text(
        "from fastapi import FastAPI, APIRouter\n"
        "app = FastAPI()\n"
        "r = APIRouter(prefix='/api/v1/orders')\n"
        "@r.get('/{order_id}')\n"
        "def get_order(order_id: str): return {}\n"
        "@r.delete('/legacy/{order_id}')\n"
        "def drop_legacy(order_id: str): return {}\n"
        "app.include_router(r)\n",
        encoding="utf-8",
    )
    _git(be, "add", ".")
    _git(be, "commit", "-q", "-m", "be v1")
    base_sha = _git(be, "rev-parse", "HEAD")

    # Frontend calls valid route (with template literal), own Next.js BFF route, AND a route that will be removed.
    (fe / "app" / "api" / "health").mkdir(parents=True)
    (fe / "app" / "api" / "health" / "route.ts").write_text(
        "export async function GET() { return new Response('ok'); }\n",
        encoding="utf-8",
    )
    (fe / "src").mkdir(parents=True)
    (fe / "src" / "orders.ts").write_text(
        "export async function load(id: string) {\n"
        "  await fetch(`/api/v1/orders/${id}`);\n"
        "  await fetch('/api/health');\n"
        "  await apiFetch(`/api/v1/orders/legacy/${id}`);\n"
        "  await apiFetch('/api/v1/orders/typo-missing/extra');\n"
        "}\n",
        encoding="utf-8",
    )
    _git(fe, "add", ".")
    _git(fe, "commit", "-q", "-m", "fe v1")

    # Now create a backend branch removing `/api/v1/orders/legacy/{order_id}`!
    (be / "app" / "main.py").write_text(
        "from fastapi import FastAPI, APIRouter\n"
        "app = FastAPI()\n"
        "r = APIRouter(prefix='/api/v1/orders')\n"
        "@r.get('/{order_id}')\n"
        "def get_order(order_id: str): return {}\n"
        "app.include_router(r)\n",
        encoding="utf-8",
    )
    _git(be, "checkout", "-q", "-b", "feat/drop-legacy")
    _git(be, "add", ".")
    _git(be, "commit", "-q", "-m", "drop legacy")

    rc = harness_cli.main(
        [
            "routes",
            "--workspace",
            str(ws),
            "--check-callers",
            "--base-ref",
            base_sha,
            "--json",
        ]
    )
    assert rc == 3
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is False
    assert report["checked_callers"] == 4
    broken_by_path = {b["call_path"]: b for b in report["broken_callers"]}
    # Valid template route & Next.js BFF route must NOT be flagged!
    assert "/api/v1/orders/{param}" not in broken_by_path
    assert "/api/health" not in broken_by_path
    # Both broken routes caught, and parameterized removed route flagged `removed_in_diff=True`!
    assert broken_by_path["/api/v1/orders/legacy/{param}"]["removed_in_diff"] is True
    assert (
        broken_by_path["/api/v1/orders/typo-missing/extra"]["removed_in_diff"] is False
    )

    # `harness land --check-callers` surfaces caller drift warning clearly!
    _git(be, "checkout", "-q", "main")
    cfg = _cfg(tmp_path)
    actor = radar.current_actor()
    land_rep = land.land_branch(
        cfg,
        ws,
        actor,
        "feat/drop-legacy",
        into_ref="main",
        repo_rel="backend",
        check_callers=True,
    )
    assert land_rep["caller_drift"] is not None
    assert land_rep["caller_drift"]["ok"] is False
    assert any("caller drift" in w.lower() for w in land_rep["warnings"])


def test_gc_worktrees_branches_and_land_post_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("T3CODE_THREAD_ID", "thread-gc-1")

    repo = tmp_path / "repo"
    _init_repo(repo, "main")
    (repo / "base.txt").write_text("v1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    # Create protected branches that must NEVER be deleted even when fully merged at main!
    _git(repo, "branch", "qa")
    _git(repo, "branch", "shared-line")
    # Create a merged disposable local branch + an unmerged branch.
    _git(repo, "branch", "feat/already-merged")
    _git(repo, "checkout", "-q", "-b", "feat/unmerged-wip")
    (repo / "wip.txt").write_text("wip\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "wip")
    _git(repo, "checkout", "-q", "main")

    # Linked worktrees: 1 clean merged, 1 dirty merged, 1 unmerged!
    wt_clean = tmp_path / "wt-clean-merged"
    wt_dirty = tmp_path / "wt-dirty-merged"
    wt_unmerged = tmp_path / "wt-unmerged"
    _git(repo, "worktree", "add", "-b", "feat/wt-clean", str(wt_clean), "main")
    _git(repo, "worktree", "add", "-b", "feat/wt-dirty", str(wt_dirty), "main")
    (wt_dirty / "uncommitted.txt").write_text("do not delete me\n", encoding="utf-8")
    _git(repo, "worktree", "add", str(wt_unmerged), "feat/unmerged-wip")

    # 1. Dry-run `harness gc --worktrees --branches` reports candidates without deleting anything!
    rc_dry = harness_cli.main(
        ["gc", "--workspace", str(repo), "--worktrees", "--branches", "--json"]
    )
    assert rc_dry == 0
    dry = json.loads(capsys.readouterr().out)
    wb_dry = dry["worktrees_and_branches"]
    assert wb_dry["applied"] is False
    assert wt_clean.exists() and wt_dirty.exists() and wt_unmerged.exists()
    assert any(b["branch"] == "feat/already-merged" for b in wb_dry["merged_branches"])
    # Protected branches MUST NOT even appear as deletion candidates!
    merged_names = {b["branch"] for b in wb_dry["merged_branches"]}
    assert not merged_names.intersection({"main", "qa", "shared-line"})

    # 2. Apply `harness gc --worktrees --branches --fix` removes ONLY clean merged worktree & merged non-protected branches!
    harness_cli.main(
        [
            "gc",
            "--workspace",
            str(repo),
            "--worktrees",
            "--branches",
            "--fix",
            "--json",
        ]
    )
    fixed = json.loads(capsys.readouterr().out)
    wb_fix = fixed["worktrees_and_branches"]
    assert len(wb_fix["removed_worktrees"]) == 1
    assert len(wb_fix["deleted_branches"]) == 2
    assert not wt_clean.exists()
    assert wt_dirty.exists()  # Dirty worktree strictly preserved!
    assert wt_unmerged.exists()  # Unmerged worktree strictly preserved!
    remaining_branches = set(
        _git(
            repo, "for-each-ref", "--format=%(refname:short)", "refs/heads"
        ).splitlines()
    )
    assert "feat/already-merged" not in remaining_branches
    assert "feat/wt-clean" not in remaining_branches
    assert {"main", "qa", "shared-line", "feat/unmerged-wip", "feat/wt-dirty"}.issubset(
        remaining_branches
    )

    # 3. `harness land <worktree> --apply --cleanup` lands commit AND cleans up the merged worktree + branch!
    wt_land = tmp_path / "wt-to-land"
    _git(repo, "worktree", "add", "-b", "feat/land-me", str(wt_land), "main")
    (wt_land / "feature.py").write_text("VALUE = 42\n", encoding="utf-8")
    _git(wt_land, "add", "feature.py")
    _git(wt_land, "commit", "-q", "-m", "add feature")

    rc_land = harness_cli.main(
        [
            "land",
            str(wt_land),
            "--workspace",
            str(repo),
            "--into",
            "main",
            "--apply",
            "--cleanup",
            "--json",
        ]
    )
    assert rc_land == 0
    land_out = json.loads(capsys.readouterr().out)
    assert land_out["applied"] is True
    assert (repo / "feature.py").is_file()
    assert not wt_land.exists()
    assert len(land_out["cleanup"]["removed_worktrees"]) == 1
    assert len(land_out["cleanup"]["deleted_branches"]) == 1
    post_branches = set(
        _git(
            repo, "for-each-ref", "--format=%(refname:short)", "refs/heads"
        ).splitlines()
    )
    assert "feat/land-me" not in post_branches


def test_flaky_test_detection_quarantine_retry_and_stats_flaky(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _cfg(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("T3CODE_THREAD_ID", "thread-flaky-1")

    ws = tmp_path / "app"
    _init_repo(ws, "main")
    (ws / "tests").mkdir()
    counter_file = tmp_path / "counter.txt"
    counter_file.write_text("0", encoding="utf-8")
    # Real pytest file controlled by counter_file: fails on odd attempts, passes on even attempts
    # unless mode_file == "always_fail" (simulating a genuine regression).
    mode_file = tmp_path / "mode.txt"
    mode_file.write_text("flaky", encoding="utf-8")
    test_file = ws / "tests" / "test_demo.py"
    test_file.write_text(
        "from pathlib import Path\n\n"
        "def test_behavior() -> None:\n"
        f"    mode = Path({str(mode_file)!r}).read_text().strip()\n"
        "    if mode == 'always_fail':\n"
        "        assert False, 'genuine regression'\n"
        f"    cf = Path({str(counter_file)!r})\n"
        "    n = int(cf.read_text().strip()) + 1\n"
        "    cf.write_text(str(n))\n"
        "    assert n % 2 == 0, f'transient flake on attempt {n}'\n",
        encoding="utf-8",
    )
    _git(ws, "add", ".")
    _git(ws, "commit", "-q", "-m", "init")

    # 1. Seed alternating consecutive runs (P -> F -> P) for THIS exact test target selection!
    target_hash = receipts.compute_tree_fingerprint(
        ws, ["tests/test_demo.py"]
    ).targets_hash
    for idx, ok in enumerate((True, False, True)):
        receipts.record_step_attempt(
            cfg,
            ws,
            repo=ws.name,
            step_name="pytest-mapped",
            targets_hash=target_hash,
            tree_sha=f"tree-{idx}",
            ok=ok,
            duration_ms=25.0,
        )
    fl = receipts.flaky_summary(cfg, ws, days=14)
    assert len(fl["flaky_steps"]) == 1
    assert fl["flaky_steps"][0]["step"] == "pytest-mapped"
    assert fl["flaky_steps"][0]["reason"] == "alternating"
    assert (ws.name, "pytest-mapped", target_hash) in receipts.known_flaky_steps(
        cfg, ws
    )

    # 2. First attempt fails (n=1), quarantine retries ONCE (n=2 -> passes!) and emits loud warning!
    actor = radar.current_actor()
    (ws / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    (ws / "pytest.ini").touch()

    def _no_linter(_repo: Path, _name: str) -> None:
        return None

    monkeypatch.setattr(verify, "_find_tool", _no_linter)
    rep_recovered = verify.verify_changed(
        cfg, ws, actor, ["tests/test_demo.py"], run_tests=True, use_cache=False
    )
    assert rep_recovered["ok"] is True
    assert len(rep_recovered["flaky_warnings"]) == 1
    assert "FLAKY TEST RECOVERED ON RETRY" in rep_recovered["flaky_warnings"][0]

    # Cached receipt hit STILL propagates `flaky_warnings` loudly!
    rep_cached = verify.verify_changed(
        cfg, ws, actor, ["tests/test_demo.py"], run_tests=True, use_cache=True
    )
    assert rep_cached["ok"] is True
    assert rep_cached["cached"] is True
    assert len(rep_cached["flaky_warnings"]) == 1
    assert "FLAKY TEST RECOVERED ON RETRY" in rep_cached["flaky_warnings"][0]

    # 3. Genuine regression STILL fails even with 1x quarantine retry (never masks real bugs)!
    mode_file.write_text("always_fail", encoding="utf-8")
    rep_fail = verify.verify_changed(
        cfg, ws, actor, ["tests/test_demo.py"], run_tests=True, use_cache=False
    )
    assert rep_fail["ok"] is False
    assert rep_fail["flaky_warnings"] == []

    # 4. `harness stats --flaky` reports both flaky offenders and quarantine retry outcomes!
    assert harness_cli.main(["stats", "--workspace", str(ws), "--flaky"]) == 0
    out = capsys.readouterr().out
    assert "Flaky-Test Quarantine Report" in out
    assert f"{ws.name}/pytest-mapped" in out
    assert "2 attempt(s), 1 recovered, 1 genuine fail(s)" in out

    assert harness_cli.main(["stats", "--workspace", str(ws), "--flaky", "--json"]) == 0
    j = json.loads(capsys.readouterr().out)
    assert j["flaky_retries"] == {"attempts": 2, "recovered": 1, "still_failing": 1}
    assert len(j["flaky_steps"]) == 1


@pytest.mark.usefixtures("review_catalog")
def test_consult_architecture_context_callers_work_and_docs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _cfg(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("T3CODE_THREAD_ID", "thread-ctx-1")
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "agy-ctx-1")
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)

    ws = tmp_path / "arch_app"
    _init_repo(ws, "main")
    (ws / "AGENTS.md").write_text(
        "# Architecture Map\n\nAll ledger writes must include tenant_id and stay O(1).\n",
        encoding="utf-8",
    )
    (ws / "docs").mkdir()
    (ws / "docs" / "architecture.md").write_text(
        "# Deep Architecture\nLedger invariants.\n", encoding="utf-8"
    )
    (ws / "src").mkdir()
    (ws / "tests").mkdir()
    (ws / "src" / "ledger_writer.py").write_text(
        "def write_entry(tenant_id: str, amount: int) -> dict[str, object]:\n"
        "    return {'tenant_id': tenant_id, 'amount': amount}\n",
        encoding="utf-8",
    )
    (ws / "src" / "checkout_service.py").write_text(
        "from src.ledger_writer import write_entry\n\n"
        "def finalize(tid: str) -> dict[str, object]:\n"
        "    return write_entry(tid, 100)\n",
        encoding="utf-8",
    )
    (ws / "tests" / "test_ledger_writer.py").write_text(
        "def test_ok() -> None:\n    assert True\n", encoding="utf-8"
    )
    _git(ws, "add", ".")
    _git(ws, "commit", "-q", "-m", "initial architecture")

    # Start a local offline work item so consult attaches active requirement context!
    actor = radar.current_actor()
    work.start_work(
        cfg,
        ws,
        actor,
        title="Enforce idempotent ledger writes",
        raw_files=["src/ledger_writer.py"],
        offline=True,
    )

    spec_file = tmp_path / "goal_spec.md"
    spec_file.write_text(
        "Must guarantee idempotent writes per tenant_id under concurrent retries.",
        encoding="utf-8",
    )

    rc = harness_cli.main(
        [
            "consult",
            "--workspace",
            str(ws),
            "--topic",
            "Check concurrency and architecture fit",
            "--context",
            "Related ADR: ledger writes are append-only.",
            "--context-file",
            str(spec_file),
            "--json",
            "src/ledger_writer.py",
        ]
    )
    assert rc == 0
    pkt = json.loads(capsys.readouterr().out)
    assert pkt["ok"] is True
    ctx = pkt["context"]
    assert ctx["workspace_root"] == str(ws.resolve())
    assert "AGENTS.md" in ctx["architecture_docs"]
    assert "docs/architecture.md" in ctx["architecture_docs"]
    assert "src/checkout_service.py" in ctx["callers"]
    assert "tests/test_ledger_writer.py" in ctx["mapped_tests"]
    assert ctx["active_work"]["title"] == "Enforce idempotent ledger writes"

    brief = pkt["brief"]
    assert "Cross-Provider Architecture-Aware Review Brief" in brief
    assert "do NOT evaluate the diff in isolation" in brief
    assert str(ws.resolve()) in brief
    assert "All ledger writes must include tenant_id" in brief
    assert "docs/architecture.md" in brief
    assert "src/checkout_service.py" in brief
    assert "tests/test_ledger_writer.py" in brief
    assert "Enforce idempotent ledger writes" in brief
    assert "Related ADR: ledger writes are append-only." in brief
    assert "idempotent writes per tenant_id" in brief


@pytest.mark.usefixtures("review_catalog")
def test_codex_review_regressions_p0_p1_safety_and_invariants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression suite covering every P0/P1 finding from cross-provider Codex review."""
    cfg = _cfg(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("T3CODE_THREAD_ID", "thread-reg-1")
    actor = radar.current_actor()

    # 1. P0: Eval fixture path traversal rejected in filename, extra_files, and git_committed_files!
    for bad_case in (
        {
            "id": "bad1",
            "sensor_rule": "arch.silent_except",
            "filename": "../escape.py",
            "bad_code": "x=1\n",
            "good_code": "x=1\n",
        },
        {
            "id": "bad2",
            "sensor_rule": "arch.silent_except",
            "filename": "ok.py",
            "bad_code": "x=1\n",
            "good_code": "x=1\n",
            "extra_files": {"/tmp/abs.py": "x=1\n"},
        },
        {
            "id": "bad3",
            "sensor_rule": "arch.silent_except",
            "filename": "ok.py",
            "bad_code": "x=1\n",
            "good_code": "x=1\n",
            "git_committed_files": {".git/hooks/evil": "x\n"},
        },
    ):
        with pytest.raises(ValueError):
            evals_api.calibrate_case(bad_case)

    # 2. P0: Merge-commit branch with unique resolution is NEVER classified cherry-picked or deleted by `gc --fix`!
    repo = tmp_path / "merge_safety"
    _init_repo(repo, "main")
    (repo / "f.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "checkout", "-q", "-b", "feat/with-merge")
    (repo / "f.txt").write_text("from-feat\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "feat change")
    _git(repo, "checkout", "-q", "main")
    (repo / "other.txt").write_text("main-side\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "main side")
    # Merge main into feat/with-merge and put a unique change in the merge commit itself!
    _git(repo, "checkout", "-q", "feat/with-merge")
    _git(repo, "merge", "--no-commit", "--no-ff", "main")
    (repo / "merge_only.txt").write_text("unique merge resolution\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "merge with unique resolution")
    # Cherry-pick only the non-merge commit onto main so `git cherry` alone would see `-`!
    _git(repo, "checkout", "-q", "main")
    _git(repo, "cherry-pick", "feat/with-merge~1")
    assert watchdog.is_branch_cherry_picked(repo, "feat/with-merge", "main") is False
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    gc_res = gc.cleanup_worktrees_and_branches(
        repo, include_worktrees=True, include_branches=True, apply=True
    )
    assert all(b["branch"] != "feat/with-merge" for b in gc_res["deleted_branches"])
    # Also linear cherry-picked branch without `landed_branch_oid` stays advisory & is NOT deleted by `gc --fix`!
    _git(repo, "checkout", "-q", "-b", "feat/linear-cp", "HEAD~1")
    (repo / "cp.txt").write_text("cp\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "linear cp")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "cherry-pick", "feat/linear-cp")
    assert watchdog.is_branch_cherry_picked(repo, "feat/linear-cp", "main") is True
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    gc_cp = gc.cleanup_worktrees_and_branches(
        repo, include_worktrees=False, include_branches=True, apply=True
    )
    assert gc_cp["deleted_branches"] == []
    assert any(
        s["branch"] == "feat/linear-cp"
        and s["skip_reason"] == "advisory_patch_equivalent_requires_ancestry"
        for s in gc_cp["skipped_branches"]
    )

    # 3. P1: Newer failing receipt invalidates earlier pass for identical fingerprint!
    ws_r = tmp_path / "rcpt_ws"
    _init_repo(ws_r, "main")
    (ws_r / "m.py").write_text("x = 1\n", encoding="utf-8")
    _git(ws_r, "add", ".")
    _git(ws_r, "commit", "-q", "-m", "init")
    fp = receipts.compute_tree_fingerprint(ws_r, ["m.py"])
    receipts.save_receipt(
        cfg,
        ws_r,
        actor,
        fingerprint=fp,
        targets=["m.py"],
        sensor_findings=[],
        steps=[{"repo": ws_r.name, "name": "pytest", "ok": True, "duration_ms": 5.0}],
        ok=True,
        duration_ms=5.0,
        run_tests=True,
        now=1000,
    )
    assert (
        receipts.lookup_fresh_receipt(cfg, ws_r, fingerprint=fp, now=1005) is not None
    )
    receipts.save_receipt(
        cfg,
        ws_r,
        actor,
        fingerprint=fp,
        targets=["m.py"],
        sensor_findings=[],
        steps=[{"repo": ws_r.name, "name": "pytest", "ok": False, "duration_ms": 5.0}],
        ok=False,
        duration_ms=5.0,
        run_tests=True,
        now=1005,
    )
    assert receipts.lookup_fresh_receipt(cfg, ws_r, fingerprint=fp, now=1010) is None

    # 4. P1: Different `targets_hash` on same tree does NOT cause false flaky classification!
    receipts.record_step_attempt(
        cfg,
        ws_r,
        repo=ws_r.name,
        step_name="pytest-mapped",
        targets_hash="sel-A",
        tree_sha="same-tree",
        ok=True,
        duration_ms=5.0,
        now=1000,
    )
    receipts.record_step_attempt(
        cfg,
        ws_r,
        repo=ws_r.name,
        step_name="pytest-mapped",
        targets_hash="sel-B",
        tree_sha="same-tree",
        ok=False,
        duration_ms=5.0,
        now=1001,
    )
    assert all(
        f["step"] != "pytest-mapped"
        for f in receipts.flaky_summary(cfg, ws_r, now=1010)["flaky_steps"]
    )

    # 5. P1: Branch deleting a `.py` file + introducing AST violation in another `.py` file STILL blocks!
    ws_l = tmp_path / "land_del"
    _init_repo(ws_l, "main")
    (ws_l / "old.py").write_text("OLD = 1\n", encoding="utf-8")
    (ws_l / "svc.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
    _git(ws_l, "add", ".")
    _git(ws_l, "commit", "-q", "-m", "base")
    _git(ws_l, "checkout", "-q", "-b", "feat/del-and-bug")
    (ws_l / "old.py").unlink()
    (ws_l / "svc.py").write_text(
        "def bad():\n    try:\n        return 1\n    except Exception:\n        pass\n",
        encoding="utf-8",
    )
    _git(ws_l, "add", "-A")
    _git(ws_l, "commit", "-q", "-m", "del old + silent except")
    _git(ws_l, "checkout", "-q", "main")
    lrep = land.land_branch(cfg, ws_l, actor, "feat/del-and-bug", into_ref="main")
    assert lrep["ok"] is False
    assert lrep["verdict"] == "BLOCKED"
    assert any(sf["rule"] == "arch.silent_except" for sf in lrep["sensor_findings"])
    # `--run-tests` on a branch ref without a worktree or fresh test receipt rejects loudly!
    _git(ws_l, "checkout", "-q", "-b", "feat/clean-branch")
    (ws_l / "svc.py").write_text("def ok():\n    return 2\n", encoding="utf-8")
    _git(ws_l, "add", "svc.py")
    _git(ws_l, "commit", "-q", "-m", "clean change")
    _git(ws_l, "checkout", "-q", "main")
    lrep_notest = land.land_branch(
        cfg, ws_l, actor, "feat/clean-branch", into_ref="main", run_tests=True
    )
    assert lrep_notest["ok"] is False
    assert any("--run-tests requires" in r for r in lrep_notest["reasons"])

    # 6. P1: Failed migration rewrite NEVER reports `LANDED` or closes migration slots!
    ws_m = tmp_path / "land_mig"
    _init_repo(ws_m, "main")
    (ws_m / "alembic" / "versions").mkdir(parents=True)
    (ws_m / "alembic" / "versions" / "0001_init.py").write_text(
        "revision = '0001'\ndown_revision = None\n", encoding="utf-8"
    )
    _git(ws_m, "add", ".")
    _git(ws_m, "commit", "-q", "-m", "0001")
    _git(ws_m, "checkout", "-q", "-b", "feat/mig2")
    (ws_m / "alembic" / "versions" / "0002_feat.py").write_text(
        "revision = '0002'\ndown_revision = '0001'\n", encoding="utf-8"
    )
    _git(ws_m, "add", ".")
    _git(ws_m, "commit", "-q", "-m", "0002")
    _git(ws_m, "checkout", "-q", "main")
    (ws_m / "alembic" / "versions" / "0003_main.py").write_text(
        "revision = '0003'\ndown_revision = '0001'\n", encoding="utf-8"
    )
    _git(ws_m, "add", ".")
    _git(ws_m, "commit", "-q", "-m", "0003")

    def _fail_rewrite(_path: Path, _old: str, _new: str, *, root: Path) -> bool:
        return False

    monkeypatch.setattr(land, "_rewrite_down_revision", _fail_rewrite)
    _git(ws_m, "update-ref", "refs/remotes/origin/main", "HEAD")
    lm_rep = land.land_branch(
        cfg,
        ws_m,
        actor,
        "feat/mig2",
        into_ref="main",
        rechain_migrations=True,
        apply=True,
        cleanup=True,
    )
    assert lm_rep["ok"] is False
    assert lm_rep["applied"] is False
    assert lm_rep["verdict"] == "BLOCKED"
    assert lm_rep["cleanup"] is None

    # 7. P1: Consult screens ENTIRE outbound payload (canary in `--topic` suppresses task & title)!
    dl_file = tmp_path / "canary_denylist.txt"
    dl_file.write_text("CANARY_SECRET_TOKEN\n", encoding="utf-8")
    canary_rs = leak.Ruleset.local(leak.Denylist.load(dl_file))
    cpkt = consult.build_consult_packet(
        cfg,
        ws_r,
        actor,
        author_provider="codex",
        topic="Investigate CANARY_SECRET_TOKEN failure",
        raw_paths=["m.py"],
        mode="second-opinion",
        ruleset=canary_rs,
    )
    assert cpkt["ok"] is False
    assert cpkt["leak_hits"]
    assert "CANARY_SECRET_TOKEN" not in cpkt["delegate_task"]["title"]
    assert cpkt["delegate_task"]["task"] == ""

    # 8. P1: Offline `start -> submit -> land -> sync` preserves ALL ops + cross-thread isolation + concurrent sync!
    ws_w = tmp_path / "work_offline"
    _init_repo(ws_w, "main")
    (ws_w / "a.py").write_text("X = 1\n", encoding="utf-8")
    _git(ws_w, "add", ".")
    _git(ws_w, "commit", "-q", "-m", "init")
    st_off = work.start_work(
        cfg,
        ws_w,
        actor,
        title="Offline lifecycle",
        project_key="DEMO",
        raw_files=["a.py"],
        offline=True,
    )
    local_id = st_off["item"]["id"]
    # Another thread CANNOT silently hijack thread-reg-1's work item when work_id is omitted!
    other_actor = radar.Actor(
        thread_id="thread-other", provider="codex", steerable=True
    )
    with pytest.raises(HarnessError) as exc_info:
        work.land_work(cfg, ws_w, other_actor)
    assert exc_info.value.code == "work_item_not_found"

    sub_off = work.submit_work(cfg, ws_w, actor, work_id=local_id, raw_paths=["a.py"])
    assert sub_off["ok"] is True and sub_off["queued_sync"] is True
    land_off = work.land_work(
        cfg,
        ws_w,
        actor,
        work_id=local_id,
        landed_sha=_git(ws_w, "rev-parse", "HEAD"),
        transition="Done",
    )
    assert land_off["ok"] is True and land_off["queued_sync"] is True

    calls: list[str] = []

    def _fake_whoami(*, binary: str | None = None) -> colophon_tickets.ColophonStatus:
        return colophon_tickets.ColophonStatus(
            available=True,
            authenticated=True,
            tickets_enabled=True,
            scopes=("tickets", "projects"),
            workspace_subdomain="demo",
        )

    def _fake_projects(*, binary: str | None = None) -> list[dict[str, str]]:
        return [{"key": "DEMO", "name": "Demo", "role": "owner"}]

    def _fake_create(*args: object, **kwargs: object) -> dict[str, str]:
        calls.append("create")
        return {"key": "DEMO-99"}

    def _fake_comment(*args: object, **kwargs: object) -> None:
        calls.append("comment")

    def _fake_view(*args: object, **kwargs: object) -> dict[str, object]:
        calls.append("view")
        return {
            "key": "DEMO-99",
            "status": "in_progress",
            "version": 1,
            "transitions": [{"id": "t_done", "name": "Done", "to": "done"}],
        }

    def _fake_move(*args: object, **kwargs: object) -> None:
        calls.append("move")

    def _fake_list(*args: object, **kwargs: object) -> list[dict[str, object]]:
        calls.append("list")
        return []

    monkeypatch.setattr(colophon_tickets, "whoami", _fake_whoami)
    monkeypatch.setattr(colophon_tickets, "list_projects", _fake_projects)
    monkeypatch.setattr(colophon_tickets, "create_issue", _fake_create)
    monkeypatch.setattr(colophon_tickets, "comment_issue", _fake_comment)
    monkeypatch.setattr(colophon_tickets, "view_issue", _fake_view)
    monkeypatch.setattr(colophon_tickets, "move_issue", _fake_move)
    monkeypatch.setattr(colophon_tickets, "list_issues", _fake_list)

    syn = work.sync_work(cfg, ws_w, actor)
    assert syn["ok"] is True
    assert syn["synced_items"] == 1
    assert calls == ["create", "comment", "view", "move"]

    # 9. P1/P2: `routes.check_route_callers` checks `backend_ref`, query strings, unmounted routers, HTTP methods, and deep inheritance!
    ws_rt = tmp_path / "rt_check"
    be_r = ws_rt / "be"
    fe_r = ws_rt / "fe"
    _init_repo(be_r, "main")
    _init_repo(fe_r, "main")
    (be_r / "app").mkdir()
    (be_r / "app" / "main.py").write_text(
        "from fastapi import FastAPI, APIRouter\n"
        "app = FastAPI()\n"
        "mounted = APIRouter(prefix='/api/v1')\n"
        "unmounted = APIRouter(prefix='/api/v1')\n"
        "@mounted.get('/ping')\n"
        "def ping(): return {}\n"
        "@mounted.get('/removed-later')\n"
        "def rem(): return {}\n"
        "@unmounted.get('/ghost')\n"
        "def ghost(): return {}\n"
        "app.include_router(mounted)\n",
        encoding="utf-8",
    )
    _git(be_r, "add", ".")
    _git(be_r, "commit", "-q", "-m", "v1")
    _git(be_r, "checkout", "-q", "-b", "feat/rm-route")
    (be_r / "app" / "main.py").write_text(
        "from fastapi import FastAPI, APIRouter\n"
        "app = FastAPI()\n"
        "mounted = APIRouter(prefix='/api/v1')\n"
        "unmounted = APIRouter(prefix='/api/v1')\n"
        "@mounted.get('/ping')\n"
        "def ping(): return {}\n"
        "@unmounted.get('/ghost')\n"
        "def ghost(): return {}\n"
        "app.include_router(mounted)\n",
        encoding="utf-8",
    )
    _git(be_r, "add", ".")
    _git(be_r, "commit", "-q", "-m", "remove endpoint")
    cand_sha = _git(be_r, "rev-parse", "HEAD")
    _git(
        be_r, "checkout", "-q", "main"
    )  # Integration checkout STILL has `/removed-later`!

    (fe_r / "src").mkdir()
    (fe_r / "src" / "client.ts").write_text(
        "export async function go() {\n"
        "  await axios.get('/api/v1/removed-later');\n"
        "  await axios.get('/api/v1/ghost');\n"
        "  await axios.delete('/api/v1/ping');\n"
        "  await fetch('/api/v1/missing-qs?q=1');\n"
        "}\n",
        encoding="utf-8",
    )
    _git(fe_r, "add", ".")
    _git(fe_r, "commit", "-q", "-m", "fe")

    # Checking candidate `backend_ref=cand_sha` catches removed endpoint EVEN WHILE main still has it,
    # PLUS rejects unmounted `/ghost`, DELETE against GET-only `/ping`, and query-string `/missing-qs?q=1`!
    drift = routes.check_route_callers(
        ws_rt, backend_repo="be", backend_ref=cand_sha, base_ref="main"
    )
    assert drift["ok"] is False
    by_p = {b["call_path"]: b for b in drift["broken_callers"]}
    assert by_p["/api/v1/removed-later"]["removed_in_diff"] is True
    assert by_p["/api/v1/ghost"]["reason"] == "missing_route"
    assert by_p["/api/v1/ping"]["reason"] == "method_mismatch"
    assert by_p["/api/v1/missing-qs"]["reason"] == "missing_route"

    # Deep inheritance bound (never RecursionError on 200+ chain via public scan_routes)
    ws_deep = tmp_path / "deep_inherit"
    ws_deep.mkdir()
    deep_src = "\n".join(
        [
            "from fastapi import FastAPI",
            "from pydantic import BaseModel",
            "app = FastAPI()",
            "class C0(BaseModel):\n    x: int",
        ]
        + [f"class C{i}(C{i - 1}):\n    pass" for i in range(1, 200)]
        + ["@app.post('/deep')\ndef post_deep(body: C199):\n    return {}"]
    )
    (ws_deep / "main.py").write_text(deep_src, encoding="utf-8")
    deep_rep = routes.scan_routes(ws_deep, include_schema=True)
    assert deep_rep["matched_routes"] == 1
    assert deep_rep["routes"][0]["request_schema"]["name"] == "C199"

    # 10. P2: Telemetry `executemany` pruning actually deletes expired rows on stride!
    cfg_t = _cfg(tmp_path / "tel_cfg")
    ws_t = tmp_path / "tel_prune"
    ws_t.mkdir()
    old_ts = 1_000_000
    now_ts = old_ts + (telemetry.RETENTION_DAYS + 5) * 86_400
    telemetry.record_many(
        cfg_t,
        ws_t,
        actor,
        [{"kind": "whisper_clean", "path": f"f{i}.py"} for i in range(249)],
        now=old_ts,
    )
    telemetry.record(cfg_t, ws_t, actor, "whisper_clean", path="fresh.py", now=now_ts)
    with telemetry.open_db(cfg_t, write=False) as conn:
        assert conn is not None
        cnt = int(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])
    assert cnt == 1


def test_codex_round2_regressions_atomic_workspace_receipts_and_js_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression suite covering every P0/P1/P2 finding from Codex Round 2 re-review."""
    cfg = _cfg(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("T3CODE_THREAD_ID", "thread-r2-1")
    actor = radar.current_actor()

    # 1. P2: Case-insensitive `.GIT/config` rejected in eval fixtures!
    with pytest.raises(ValueError):
        evals_api.calibrate_case(
            {
                "id": "bad-ci-git",
                "sensor_rule": "arch.silent_except",
                "filename": "ok.py",
                "bad_code": "x=1\n",
                "good_code": "x=1\n",
                "extra_files": {".GIT/config": "evil\n"},
            }
        )

    # 2. P0 + P1: Atomic expected-OID branch deletion + sibling repo isolation in cleanup!
    multi_ws = tmp_path / "multi_clean"
    r1 = multi_ws / "repo_a"
    r2 = multi_ws / "repo_b"
    for r in (r1, r2):
        _init_repo(r, "main")
        (r / "base.txt").write_text("base\n", encoding="utf-8")
        _git(r, "add", ".")
        _git(r, "commit", "-q", "-m", "base")
        _git(r, "update-ref", "refs/remotes/origin/main", "HEAD")
    # Put same merged branch name `feat/shared-name` in BOTH sibling repos!
    _git(r1, "branch", "feat/shared-name")
    _git(r2, "branch", "feat/shared-name")
    cln_scoped = gc.cleanup_worktrees_and_branches(
        multi_ws,
        include_worktrees=False,
        include_branches=True,
        apply=True,
        only_repo=r1,
        only_branch="feat/shared-name",
    )
    assert len(cln_scoped["deleted_branches"]) == 1
    assert cln_scoped["deleted_branches"][0]["repo"] == "repo_a"
    # Sibling repo_b's branch MUST still exist!
    assert (
        "feat/shared-name"
        in _git(
            r2, "for-each-ref", "--format=%(refname:short)", "refs/heads"
        ).splitlines()
    )

    # Atomic CAS test: cherry-picked branch advances after `landed_branch_oid` was captured -> MUST NOT delete!
    _git(r1, "checkout", "-q", "-b", "feat/advancing")
    (r1 / "a.txt").write_text("v1\n", encoding="utf-8")
    _git(r1, "add", ".")
    _git(r1, "commit", "-q", "-m", "v1")
    old_oid = _git(r1, "rev-parse", "HEAD")
    _git(r1, "checkout", "-q", "main")
    _git(r1, "cherry-pick", "feat/advancing")
    # Simulate writer advancing feat/advancing by 1 commit after land captured old_oid!
    _git(r1, "checkout", "-q", "feat/advancing")
    (r1 / "a.txt").write_text("v2\n", encoding="utf-8")
    _git(r1, "add", ".")
    _git(r1, "commit", "-q", "-m", "v2 unlanded")
    _git(r1, "checkout", "-q", "main")
    cln_cas = gc.cleanup_worktrees_and_branches(
        multi_ws,
        include_worktrees=False,
        include_branches=True,
        apply=True,
        only_repo=r1,
        only_branch="feat/advancing",
        landed_branch_oid=old_oid,
    )
    assert cln_cas["deleted_branches"] == []
    assert (
        "feat/advancing"
        in _git(
            r1, "for-each-ref", "--format=%(refname:short)", "refs/heads"
        ).splitlines()
    )

    # 3. P1: Zero-step receipt rejected for `require_tests=True` + newer `--no-tests` failure invalidates earlier tested pass!
    ws_rc = tmp_path / "rc_modes"
    _init_repo(ws_rc, "main")
    (ws_rc / "a.py").write_text("A = 1\n", encoding="utf-8")
    _git(ws_rc, "add", ".")
    _git(ws_rc, "commit", "-q", "-m", "init")
    fp = receipts.compute_tree_fingerprint(ws_rc, ["a.py"])
    # Zero-step receipt with run_tests=True MUST NOT satisfy require_tests=True!
    receipts.save_receipt(
        cfg,
        ws_rc,
        actor,
        fingerprint=fp,
        targets=["a.py"],
        sensor_findings=[],
        steps=[],
        ok=True,
        duration_ms=1.0,
        run_tests=True,
        now=2000,
    )
    assert (
        receipts.lookup_fresh_receipt(
            cfg, ws_rc, fingerprint=fp, require_tests=True, now=2001
        )
        is None
    )
    assert (
        receipts.lookup_latest_receipt_by_tree(
            cfg,
            ws_rc,
            repo=fp.repo,
            tree_sha=fp.tree_sha,
            targets_hash=fp.targets_hash,
            require_tests=True,
            now=2001,
        )
        is None
    )
    # Save genuine tested pass, then a newer failing `--no-tests` receipt -> BOTH lookups MUST return None!
    (ws_rc / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    (ws_rc / "pytest.ini").touch()
    (ws_rc / "test_a.py").write_text("def test_a():\n    pass\n")
    with monkeypatch.context() as frozen:
        frozen.setattr("time.time", lambda: 2005)
        verified = verify.verify_changed(
            cfg, ws_rc, actor, ["a.py"], use_cache=False, whole_tree=True
        )
        assert verified["status"] == "passed", verified
    assert (
        receipts.lookup_fresh_receipt(
            cfg, ws_rc, fingerprint=fp, require_tests=True, now=2006
        )
        is not None
    )
    receipts.save_receipt(
        cfg,
        ws_rc,
        actor,
        fingerprint=fp,
        targets=["a.py"],
        sensor_findings=[],
        steps=[
            {"repo": ws_rc.name, "name": "ruff-check", "ok": False, "duration_ms": 2.0}
        ],
        ok=False,
        duration_ms=2.0,
        run_tests=False,
        now=2007,
    )
    assert (
        receipts.lookup_fresh_receipt(
            cfg, ws_rc, fingerprint=fp, require_tests=True, now=2008
        )
        is None
    )
    assert (
        receipts.lookup_latest_receipt_by_tree(
            cfg,
            ws_rc,
            repo=fp.repo,
            tree_sha=fp.tree_sha,
            targets_hash=fp.targets_hash,
            require_tests=True,
            now=2008,
        )
        is None
    )

    # 4. P0 + P1: Colophon workspace mismatch + same-second offline ID collision + empty-queue non-starvation + failed transition!
    ws_wk = tmp_path / "work_r2"
    _init_repo(ws_wk, "main")
    (ws_wk / "x.py").write_text("X = 1\n", encoding="utf-8")
    _git(ws_wk, "add", ".")
    _git(ws_wk, "commit", "-q", "-m", "init")

    # Seed 55 offline-bound items (empty pending queue) -> MUST NOT starve real queued item!
    for i in range(55):
        work.start_work(
            cfg,
            ws_wk,
            actor,
            ticket_key=f"DEMO-{100 + i}",
            offline=True,
            now=3000 + i,
        )
    # Two threads starting identically titled offline work in the EXACT same second get distinct IDs!
    actor_b = radar.Actor(thread_id="thread-r2-2", provider="codex", steerable=True)
    w1 = work.start_work(
        cfg,
        ws_wk,
        actor,
        title="Same title",
        project_key="DEMO",
        offline=True,
        now=4000,
    )
    w2 = work.start_work(
        cfg,
        ws_wk,
        actor_b,
        title="Same title",
        project_key="DEMO",
        offline=True,
        now=4000,
    )
    assert w1["item"]["id"] != w2["item"]["id"]
    # Bind workspace ID `ws-alpha` on item w1, queue a land with unknown transition, and switch authenticated workspace to `ws-beta`!
    with work.open_db(cfg, ws_wk, write=True) as conn:
        assert conn is not None
        conn.execute(
            "UPDATE work_items SET colophon_workspace_id='ws-alpha' WHERE id=?",
            (w1["item"]["id"],),
        )
    work.land_work(
        cfg,
        ws_wk,
        actor,
        work_id=w1["item"]["id"],
        transition="NonExistentState",
        now=4005,
    )

    ws_state = {"ws_id": "ws-beta"}

    def _ws_whoami(*, binary: str | None = None) -> colophon_tickets.ColophonStatus:
        return colophon_tickets.ColophonStatus(
            available=True,
            authenticated=True,
            tickets_enabled=True,
            workspace_id=ws_state["ws_id"],
            workspace_subdomain=ws_state["ws_id"],
            scopes=("tickets", "projects"),
        )

    def _ws_projects(*, binary: str | None = None) -> list[dict[str, str]]:
        return [{"key": "DEMO", "name": "Demo", "role": "owner"}]

    created_titles: list[str] = []

    def _ws_create(*args: object, **kwargs: object) -> dict[str, str]:
        created_titles.append(str(args[1]))
        return {"key": f"DEMO-{500 + len(created_titles)}"}

    def _ws_view(*args: object, **kwargs: object) -> dict[str, object]:
        return {
            "key": str(args[0]),
            "status": "in_progress",
            "version": 1,
            "transitions": [],
        }

    def _ws_list(*args: object, **kwargs: object) -> list[dict[str, object]]:
        return []

    monkeypatch.setattr(colophon_tickets, "whoami", _ws_whoami)
    monkeypatch.setattr(colophon_tickets, "list_projects", _ws_projects)
    monkeypatch.setattr(colophon_tickets, "create_issue", _ws_create)
    monkeypatch.setattr(colophon_tickets, "view_issue", _ws_view)
    monkeypatch.setattr(colophon_tickets, "list_issues", _ws_list)

    # Under ws-beta, w1 (bound to ws-alpha) is REJECTED with colophon_workspace_mismatch, while w2 (unbound) syncs cleanly (zero starvation by 55 bound rows)!
    syn_beta = work.sync_work(cfg, ws_wk, actor, now=4010)
    assert any("colophon_workspace_mismatch" in e for e in syn_beta["errors"])
    assert syn_beta["synced_items"] == 1  # w2 delivered cleanly!

    # Switch back to ws-alpha: w1 creates ticket, then FAILS on NonExistentState transition -> stays synced=0 (NOT silently acked)!
    ws_state["ws_id"] = "ws-alpha"
    syn_alpha = work.sync_work(cfg, ws_wk, actor, now=4020)
    assert any(
        "transition_not_found:NonExistentState" in e for e in syn_alpha["errors"]
    )
    with work.open_db(cfg, ws_wk, write=False) as conn:
        assert conn is not None
        row_w1 = conn.execute(
            "SELECT synced, pending_sync_json FROM work_items WHERE id=?",
            (w1["item"]["id"],),
        ).fetchone()
        assert row_w1 is not None
        assert int(row_w1["synced"]) == 0
        assert "NonExistentState" in str(row_w1["pending_sync_json"])
        # Confirm BOTH pending queue & active refresh use partial-index row-value seeks (O(1) VM steps)!
        plan_active = " ".join(
            str(r["detail"])
            for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM work_items "
                "WHERE status NOT IN ('done', 'landed', 'closed_unverified') AND colophon_key != '' "
                "AND (updated_at, id) > (0, '') ORDER BY updated_at ASC, id ASC LIMIT 50"
            ).fetchall()
        )
        assert "SEARCH work_items USING INDEX work_items_active_refresh" in plan_active
        plan_pending = " ".join(
            str(r["detail"])
            for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM work_items "
                "WHERE synced = 0 AND pending_sync_json != '[]' "
                "AND (updated_at, id) > (0, '') ORDER BY updated_at ASC, id ASC LIMIT 50"
            ).fetchall()
        )
        assert "SEARCH work_items USING INDEX work_items_pending_queue" in plan_pending

    # Conflicting rebind across Colophon workspaces is REJECTED + missing live workspace_id fails closed!
    with work.open_db(cfg, ws_wk, write=True) as conn:
        assert conn is not None
        conn.execute(
            "UPDATE work_items SET colophon_workspace_id='ws-alpha' WHERE colophon_key='DEMO-100'"
        )
    ws_state["ws_id"] = "ws-beta"
    with pytest.raises(HarnessError) as rebind_exc:
        work.start_work(cfg, ws_wk, actor, ticket_key="DEMO-100", now=4025)
    assert rebind_exc.value.code == "colophon_workspace_mismatch"
    ws_state["ws_id"] = ""  # Empty/unverified workspace_id fails closed!
    syn_unver = work.sync_work(cfg, ws_wk, actor, now=4026)
    assert any("colophon_workspace_mismatch" in e for e in syn_unver["errors"])

    # Fair retry pagination: with limit=1, a failing item (w1) advances cursor so a valid item queued after it STILL delivers!
    ws_state["ws_id"] = "ws-alpha"
    w3 = work.start_work(
        cfg,
        ws_wk,
        actor,
        title="Fair retry behind failing",
        project_key="DEMO",
        offline=True,
        now=4030,
    )
    syn_p1 = work.sync_work(cfg, ws_wk, actor, limit=1, now=4031)
    syn_p2 = work.sync_work(cfg, ws_wk, actor, limit=1, now=4032)
    assert (syn_p1["synced_items"] + syn_p2["synced_items"]) >= 1
    with work.open_db(cfg, ws_wk, write=False) as conn:
        assert conn is not None
        r3 = conn.execute(
            "SELECT synced FROM work_items WHERE id=?", (w3["item"]["id"],)
        ).fetchone()
        assert r3 is not None and int(r3["synced"]) == 1

    # 5. P1: Candidate JS/TS Next.js route removal (even deleting the FINAL JS file!) caught against `backend_ref`!
    ws_js = tmp_path / "next_app"
    _init_repo(ws_js, "main")
    (ws_js / "app" / "api" / "ping").mkdir(parents=True)
    (ws_js / "app" / "api" / "ping" / "route.ts").write_text(
        "export async function GET() { return new Response('ok'); }\n",
        encoding="utf-8",
    )
    _git(ws_js, "add", ".")
    _git(ws_js, "commit", "-q", "-m", "init next api")
    _git(ws_js, "checkout", "-q", "-b", "feat/rm-final-js")
    (ws_js / "app" / "api" / "ping" / "route.ts").unlink()
    _git(ws_js, "add", "-A")
    _git(ws_js, "commit", "-q", "-m", "remove final js file")
    js_cand = _git(ws_js, "rev-parse", "HEAD")
    _git(
        ws_js, "checkout", "-q", "main"
    )  # Working tree STILL has `app/api/ping/route.ts`!
    (ws_js / "src").mkdir(parents=True)
    (ws_js / "src" / "page.ts").write_text(
        "export async function check() { await fetch('/api/ping'); }\n",
        encoding="utf-8",
    )

    js_drift = routes.check_route_callers(ws_js, backend_ref=js_cand, base_ref="main")
    assert js_drift["ok"] is False
    assert any(
        b["call_path"] == "/api/ping" and b["removed_in_diff"] is True
        for b in js_drift["broken_callers"]
    )

    # 6. P1: Legacy zero-step receipt (`run_tests=True, steps=[]`) MUST NOT pass worktree `land_branch --run-tests`!
    ws_wt_base = tmp_path / "wt_zero_step"
    _init_repo(ws_wt_base, "main")
    (ws_wt_base / "notes.txt").write_text("v1\n", encoding="utf-8")
    _git(ws_wt_base, "add", ".")
    _git(ws_wt_base, "commit", "-q", "-m", "init")
    wt_z = tmp_path / "wt_zero_feat"
    _git(ws_wt_base, "worktree", "add", "-b", "feat/zero-step", str(wt_z), "main")
    (wt_z / "notes.txt").write_text("v2\n", encoding="utf-8")
    _git(wt_z, "add", "notes.txt")
    _git(wt_z, "commit", "-q", "-m", "update notes")
    fp_z = receipts.compute_tree_fingerprint(wt_z, ["notes.txt"])
    receipts.save_receipt(
        cfg,
        wt_z,
        actor,
        fingerprint=fp_z,
        targets=["notes.txt"],
        sensor_findings=[],
        steps=[],
        ok=True,
        duration_ms=1.0,
        run_tests=True,
    )
    lz_rep = land.land_branch(
        cfg, ws_wt_base, actor, str(wt_z), into_ref="main", run_tests=True
    )
    assert lz_rep["ok"] is False
    assert lz_rep["verdict"] == "BLOCKED"
    assert any("zero test steps" in r for r in lz_rep["reasons"])
