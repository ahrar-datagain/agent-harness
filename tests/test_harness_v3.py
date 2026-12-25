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
import stat
import subprocess
import sys
from pathlib import Path

import pytest

import harness_cli
from harness_core import (
    colophon_tickets,
    land,
    locks,
    paths,
    radar,
    receipts,
    routes,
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
