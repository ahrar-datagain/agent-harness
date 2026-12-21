"""Tests for Agent Harness V2 primitives:
1. Cross-worktree canonical repo identity (single-repo worktrees + multi-repo Task Folders).
2. AST-accurate Alembic parser (`arch.alembic_multi_head` + `arch.alembic_untracked_parent`).
3. Atomic singleton resource locks (`harness lock`) and monotonic migration allocator (`harness migration`).
4. Deterministic Lead landing pipeline (`harness land`) with conflict check & Alembic re-chaining.
5. Shell-write auto-claims, upstream drift detection, CLI flag order, and SessionEnd dead-lock hygiene.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

from harness_cli import main as cli_main
from harness_core import land, locks, paths, radar, sensors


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
    _git(repo, "init", "-b", branch)
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")


def _cfg(tmp_path: Path) -> paths.HarnessPaths:
    return paths.resolve(
        {
            "HOME": str(tmp_path),
            "XDG_STATE_HOME": str(tmp_path / "state"),
            "XDG_CONFIG_HOME": str(tmp_path / "config"),
            "XDG_DATA_HOME": str(tmp_path / "data"),
            "XDG_CACHE_HOME": str(tmp_path / "cache"),
        }
    )


def test_cross_worktree_canonical_identity_and_shared_radar(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    # Multi-repo plain container (no .git at container root!) with Backend + Frontend
    ws = tmp_path / "Smartpay"
    be = ws / "Backend"
    fe = ws / "Frontend"
    _init_repo(be, "qa")
    _init_repo(fe, "qa")
    (be / "a.py").write_text("x = 1\n", encoding="utf-8")
    (fe / "b.ts").write_text("export const y = 1;\n", encoding="utf-8")
    _git(be, "add", "a.py")
    _git(be, "commit", "-m", "init be")
    _git(fe, "add", "b.ts")
    _git(fe, "commit", "-m", "init fe")

    # Simulate a T3 Task Folder holding linked worktrees for both repos
    wt_root = tmp_path / "worktrees" / "wt-bill"
    wt_root.mkdir(parents=True)
    _git(be, "worktree", "add", "-b", "feat/bill", str(wt_root / "Backend"))
    _git(fe, "worktree", "add", "-b", "feat/bill", str(wt_root / "Frontend"))

    # resolve_workspace inside Backend worktree unifies to wt_root,
    # and canonical_workspace maps wt_root back to Smartpay!
    assert radar.resolve_workspace(wt_root / "Backend", config=cfg) == wt_root.resolve()
    assert radar.canonical_workspace(wt_root) == ws.resolve()
    assert radar.workspace_id(wt_root) == radar.workspace_id(ws)
    assert radar.checkout_label(wt_root) == "worktree:wt-bill"
    assert radar.checkout_label(ws) == "root"

    # Claim made from worktree is visible from canonical root (and triggers collision!)
    actor_a = radar.Actor(thread_id="thread-wt", provider="antigravity", steerable=True)
    actor_b = radar.Actor(thread_id="thread-root", provider="codex", steerable=True)
    claimed, cols = radar.claim_paths(
        cfg, wt_root, actor_a, ["Backend/a.py"], goal="Bill API"
    )
    assert claimed == ["Backend/a.py"]
    assert cols == []

    _, cols_b = radar.claim_paths(cfg, ws, actor_b, ["Backend/a.py"])
    assert len(cols_b) == 1
    assert cols_b[0].thread_id == "thread-wt"


def test_ast_alembic_parser_handles_multiline_typed_headers_and_untracked_parent(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo, "qa")
    vdir = repo / "alembic" / "versions"
    vdir.mkdir(parents=True)
    (vdir / "0001_base.py").write_text(
        'from typing import Sequence\n\nrevision: str = "0001"\ndown_revision: str | None = None\n',
        encoding="utf-8",
    )
    (vdir / "0002_merge.py").write_text(
        '"""' + ("x" * 4500) + '"""\n'
        'revision: str = "0002"\n'
        'down_revision: tuple[str, ...] = (\n    "0001",\n)\n',
        encoding="utf-8",
    )
    _git(repo, "add", "alembic/versions/0001_base.py", "alembic/versions/0002_merge.py")
    _git(repo, "commit", "-m", "init migrations")

    # AST parser finds exact single head even past byte 4096 with annotated multiline tuple!
    graph = sensors.parse_alembic_dir(vdir)
    assert graph.heads == ("0002",)
    assert sensors.scan_paths(repo, ["alembic/versions/0002_merge.py"]) == []

    # Untracked migration 0003 + another untracked migration 0004 chaining onto 0003
    (vdir / "0003_other_track.py").write_text(
        'revision = "0003"\ndown_revision = "0002"\n', encoding="utf-8"
    )
    (vdir / "0004_my_slice.py").write_text(
        'revision = "0004"\ndown_revision = "0003"\n', encoding="utf-8"
    )
    # Scanning ONLY 0004 flags arch.alembic_untracked_parent
    hits = sensors.scan_paths(repo, ["alembic/versions/0004_my_slice.py"])
    assert any(h.rule == "arch.alembic_untracked_parent" for h in hits)
    # Scanning BOTH 0003 and 0004 together (same slice) is clean!
    both = sensors.scan_paths(
        repo,
        ["alembic/versions/0003_other_track.py", "alembic/versions/0004_my_slice.py"],
    )
    assert not any(h.rule == "arch.alembic_untracked_parent" for h in both)


def test_atomic_locks_and_monotonic_migration_allocator(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    repo = tmp_path / "app"
    _init_repo(repo, "qa")
    vdir = repo / "alembic" / "versions"
    vdir.mkdir(parents=True)
    (vdir / "1093_head.py").write_text(
        'revision = "1093"\ndown_revision = None\n', encoding="utf-8"
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "head 1093")

    a1 = radar.Actor(thread_id="lead-1", provider="antigravity", steerable=True)
    a2 = radar.Actor(thread_id="writer-2", provider="codex", steerable=True)

    # Atomic resource lock CAS
    r1 = locks.acquire_lock(
        cfg, repo, a1, "qa-deploy", ttl_seconds=600, note="Deploying QA", now=1000
    )
    assert r1["ok"] is True and r1["renewed"] is False
    r2 = locks.acquire_lock(cfg, repo, a2, "qa-deploy", ttl_seconds=600, now=1100)
    assert r2["ok"] is False and r2["holder"]["owner_thread"] == "lead-1"
    # Renewal by same owner succeeds
    r1_renew = locks.acquire_lock(cfg, repo, a1, "qa-deploy", ttl_seconds=900, now=1200)
    assert r1_renew["ok"] is True and r1_renew["renewed"] is True
    # Release by non-owner refused without force
    assert locks.release_lock(cfg, repo, a2, "qa-deploy", now=1250)["ok"] is False
    assert locks.release_lock(cfg, repo, a1, "qa-deploy", now=1250)["released"] is True

    # Monotonic migration allocator reserves 1094 then 1095 without collisions
    m1 = locks.allocate_migration(cfg, repo, a1, slug="bill_hub", now=1000)
    assert m1["revision"] == "1094"
    assert m1["down_revision"] == "1093"
    m2 = locks.allocate_migration(cfg, repo, a2, slug="registry_ux", now=1001)
    assert m2["revision"] == "1095"
    assert m2["down_revision"] == "1093"
    assert len(m2["other_active_reservations"]) == 1
    assert len(locks.list_migrations(cfg, repo)) == 2


def test_land_pipeline_detects_rechain_and_applies_cleanly(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    repo = tmp_path / "backend"
    _init_repo(repo, "qa")
    vdir = repo / "alembic" / "versions"
    vdir.mkdir(parents=True)
    (vdir / "0100_init.py").write_text(
        'revision = "0100"\ndown_revision = None\n', encoding="utf-8"
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "0100")

    # Create feature worktree branched from 0100
    wt = tmp_path / "wt-feature"
    _git(repo, "worktree", "add", "-b", "feat/new-table", str(wt))
    (wt / "alembic" / "versions" / "0102_feat.py").write_text(
        'revision = "0102"\ndown_revision = "0100"\n', encoding="utf-8"
    )
    _git(wt, "add", "alembic/versions/0102_feat.py")
    _git(wt, "commit", "-m", "add 0102")

    # Meanwhile qa advances to 0101!
    (vdir / "0101_other.py").write_text(
        'revision = "0101"\ndown_revision = "0100"\n', encoding="utf-8"
    )
    _git(repo, "add", "alembic/versions/0101_other.py")
    _git(repo, "commit", "-m", "0101 landed on qa")

    actor = radar.Actor(thread_id="lead-1", provider="antigravity", steerable=True)
    # Dry-run detects NEEDS_RECHAIN (0100 -> 0101) with 0 conflicts
    dry = land.land_branch(cfg, repo, actor, str(wt), into_ref="qa", apply=False)
    assert dry["verdict"] == "NEEDS_RECHAIN"
    assert dry["conflicts"] == []
    assert dry["migrations"]["rechain_needed"] == [
        {
            "path": "alembic/versions/0102_feat.py",
            "revision": "0102",
            "current_down": "0100",
            "target_down": "0101",
        }
    ]

    _git(repo, "update-ref", "refs/remotes/origin/qa", "HEAD")
    # Apply with --rechain-migrations lands cleanly and fixes down_revision to single head 0102!
    applied = land.land_branch(
        cfg, repo, actor, str(wt), into_ref="qa", rechain_migrations=True, apply=True
    )
    assert applied["ok"] is True
    assert applied["verdict"] == "APPLIED_PUSH_REQUIRED"
    assert applied["applied"] is True
    graph = sensors.parse_alembic_dir(vdir)
    assert graph.heads == ("0102",)
    assert graph.revisions["0102"].down_revisions == ("0101",)


def test_shell_write_autoclaim_session_end_hygiene_and_radar_cli(
    tmp_path: Path, monkeypatch: object, capsys: object
) -> None:
    cfg = _cfg(tmp_path)
    repo = tmp_path / "proj"
    _init_repo(repo, "main")
    (repo / "keep.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "keep.py")
    _git(repo, "commit", "-m", "init")

    # Simulate a mutating shell command creating a new file
    (repo / "gen.py").write_text("val = 42\n", encoding="utf-8")
    state_dir = tmp_path / "hook-state"
    radar.context(
        "PostToolUse",
        {
            "hook_event_name": "PostToolUse",
            "session_id": "thread-shell",
            "cwd": str(repo),
            "tool_name": "run_command",
            "tool_input": {"CommandLine": "python3 generate.py > gen.py"},
        },
        state_dir,
        config=cfg,
    )
    claims, _ = radar.active_claims(cfg, repo)
    assert [c.path for c in claims] == ["gen.py"]

    # Dead >1h t3-refresh lock file is removed automatically on SessionEnd
    stale_lock = repo / ".git" / "index.t3-refresh-99999999-12345.lock"
    stale_lock.write_text("", encoding="utf-8")
    old = time.time() - 7200
    os.utime(stale_lock, (old, old))
    radar.context(
        "SessionEnd",
        {
            "hook_event_name": "SessionEnd",
            "session_id": "thread-shell",
            "cwd": str(repo),
        },
        state_dir,
        config=cfg,
    )
    assert not stale_lock.exists()

    # CLI ergonomics: --workspace & --json work AFTER subcommand, and `who` accepts multiple paths
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))  # type: ignore[attr-defined]
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))  # type: ignore[attr-defined]
    monkeypatch.setenv("HOME", str(tmp_path))  # type: ignore[attr-defined]
    assert cli_main(["radar", "status", "--workspace", str(repo), "--json"]) == 0
    out = json.loads(capsys.readouterr().out)  # type: ignore[attr-defined]
    assert out["workspace"] == str(repo.resolve())
    assert (
        cli_main(
            ["radar", "who", "keep.py", "gen.py", "--workspace", str(repo), "--json"]
        )
        == 0
    )
    who_out = json.loads(capsys.readouterr().out)  # type: ignore[attr-defined]
    assert len(who_out["paths"]) == 2
