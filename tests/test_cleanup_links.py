"""An alias must never turn a cleanup request into authority over a different path."""

import os
import sqlite3
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import harness_cli
from harness_core import gc, land, parity, paths, radar
from harness_core.leak.repository import git

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")


@pytest.fixture
def roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[paths.HarnessPaths, Path, Path]:
    monkeypatch.setenv("T3CODE_THREAD_ID", "worker")
    cfg = paths.resolve()
    ws = tmp_path / "root"
    task = cfg.home / ".t3/worktrees/project/t3-one"
    task.mkdir(parents=True)
    for name in ("api", "ui"):
        repo = ws / name
        repo.mkdir(parents=True)
        git(repo, "init", "-q", "-b", "main")
        git(repo, "config", "user.name", "Writer")
        git(repo, "config", "user.email", "writer@example.org")
        (repo / "sentinel").write_text("survives")
        git(repo, "add", "--", "sentinel")
        git(repo, "commit", "-qm", "root")
        git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        git(repo, "worktree", "add", "-qb", "t3/topic", str(task / name))
    return cfg, ws, task


def assert_refused(result: dict[str, Any], path: Path) -> None:
    rendered = str(result)
    assert str(path) in rendered and (
        "symlink" in rendered.lower() or "registration" in rendered.lower()
    ), rendered


@pytest.mark.parametrize(
    "kind", ["parent", "middle", "leaf", "dangling", "git_file", "slot", "backlink"]
)
def test_redirected_registration(
    roots: tuple[paths.HarnessPaths, Path, Path], kind: str, tmp_path: Path
) -> None:
    cfg, ws, task = roots
    child = task / "api"
    outside = tmp_path / "outside"
    repo = ws / "api"
    before = parity.leftovers_snapshot(cfg, ws)
    changed = {
        "parent": task,
        "middle": task.parent,
        "leaf": child,
        "dangling": child,
        "git_file": child / ".git",
    }.get(kind)
    if changed:
        changed.rename(outside)
        changed.symlink_to(tmp_path / "absent" if kind == "dangling" else outside)
        marker = (
            outside / child.relative_to(changed) / "sentinel"
            if changed != child / ".git"
            else child / "sentinel"
        )
    else:
        slot = Path(git(child, "rev-parse", "--absolute-git-dir").decode().strip())
        changed = slot if kind == "slot" else slot / "gitdir"
        changed.rename(outside)
        changed.symlink_to(outside)
        marker = child / "sentinel"
    current = parity.leftovers_snapshot(cfg, ws)
    report = gc.cleanup_worktrees_and_branches(
        ws,
        config=cfg,
        snapshot=before,
        apply=True,
        only_repo=repo,
        only_branch="t3/topic",
    )
    assert marker.read_text() == "survives"
    assert git(repo, "branch", "--list", "t3/topic").strip()
    assert not report["removed_worktrees"] and not report["deleted_branches"]
    assert not current["complete"]
    assert_refused(current, changed)
    assert_refused(report, changed)


def test_git_link_cannot_remove_external_lock(tmp_path: Path) -> None:
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    lock = outside / "index.t3-refresh-9999999-123.lock"
    lock.write_text("external")
    os.utime(lock, (1000, 1000))
    task = tmp_path / "task"
    task.mkdir()
    (task / ".git").symlink_to(outside)
    cfg = paths.resolve()
    assert gc.clean_dead_git_locks(task) == 0
    result = gc.run_gc(cfg, task, apply=True, shm_root=tmp_path / "shm")
    assert not result["ok"] and lock.read_text() == "external"
    assert_refused(result, task / ".git")


def test_ordinary_task_mirrors_are_not_owned(
    roots: tuple[paths.HarnessPaths, Path, Path],
) -> None:
    cfg, ws, task = roots
    for name in [".env", "archive.dump", ".harness.toml"]:
        (ws / name).write_text("# keep")
        (task / name).symlink_to(ws / name)
    (ws / "instruments").mkdir()
    (ws / "instruments" / "keep").write_text("survives")
    (task / "instruments").symlink_to(ws / "instruments")
    (task / "dangling").symlink_to(ws / "missing")
    radar.configure(cfg, ws, lease_minutes=30)
    counts: list[tuple[int, int]] = []
    for n in (1, 1000):
        for i in range(n):
            link = task / f"mirror-{i}"
            if not link.is_symlink():
                link.symlink_to(ws / "instruments")
        calls: list[str] = []
        connect = sqlite3.connect

        def trace(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            db = connect(*args, **kwargs)
            db.set_trace_callback(calls.append)
            return db

        with (
            patch("subprocess.Popen", wraps=subprocess.Popen) as proc,
            patch("sqlite3.connect", side_effect=trace),
        ):
            snap = parity.leftovers_snapshot(cfg, task)
        counts.append((proc.call_count, len(calls)))
        assert (
            snap["complete"]
            and len(snap["repos"]) == 2
            and all(not r["dirty"] for r in snap["repos"])
        )
    print("mirrored entries", counts)
    assert counts[0] == counts[1] and min(counts[0]) > 0
    result = gc.cleanup_worktrees_and_branches(ws, config=cfg, apply=True)
    assert len(result["removed_worktrees"]) == 2 and not task.exists()
    assert (ws / "instruments" / "keep").read_text() == "survives"
    assert all(
        (ws / name).read_text() == "# keep"
        for name in [".env", "archive.dump", ".harness.toml"]
    )


def test_foreign_registration_and_branch_store(
    roots: tuple[paths.HarnessPaths, Path, Path], tmp_path: Path
) -> None:
    cfg, ws, task = roots
    api = ws / "api"
    state = parity.leftovers_snapshot(cfg, ws)
    # A regular .git file can belong to a different registration.
    marker = task / "api" / ".git"
    original = marker.read_bytes()
    marker.write_bytes((task / "ui" / ".git").read_bytes())
    denied = gc.cleanup_worktrees_and_branches(
        ws, config=cfg, snapshot=state, apply=True
    )
    assert_refused(denied, marker)
    assert (task / "api" / "sentinel").is_file() and (
        task / "ui" / "sentinel"
    ).is_file()
    marker.write_bytes(original)
    # A valid snapshot cannot authorize deleting a ref under a replaced parent.
    git(api, "branch", "ref-test/owned")
    state = parity.leftovers_snapshot(cfg, ws)
    names = api / ".git/refs/heads/ref-test"
    elsewhere = tmp_path / "other-directory"
    names.rename(elsewhere)
    names.symlink_to(elsewhere)
    result = gc.cleanup_worktrees_and_branches(
        ws,
        config=cfg,
        snapshot=state,
        only_repo=api,
        only_branch="ref-test/owned",
        include_worktrees=False,
        apply=True,
    )
    assert_refused(result, names)
    assert (elsewhere / "owned").is_file()


def test_link_lock_and_real_lock(
    roots: tuple[paths.HarnessPaths, Path, Path], tmp_path: Path
) -> None:
    cfg, ws, _ = roots
    outside = tmp_path / "sentinel"
    outside.write_text("external")
    meta = ws / "api/.git"
    real = meta / "index.t3-refresh-9999999-1.lock"
    alias = meta / "index.t3-refresh-9999999-2.lock"
    real.write_text("stale")
    alias.symlink_to(outside)
    for lock in (alias, real):
        os.utime(lock, (1000, 1000), follow_symlinks=False)
    report = gc.run_gc(cfg, ws, apply=True, shm_root=tmp_path / "shm")
    assert not report["ok"] and not real.exists()
    assert alias.is_symlink() and outside.read_text() == "external"
    assert_refused(report, alias)


@pytest.mark.parametrize("kind", ["task", "child", "parent", "dangling"])
def test_land_rejects_source_alias(
    roots: tuple[paths.HarnessPaths, Path, Path], tmp_path: Path, kind: str
) -> None:
    cfg, ws, task = roots
    repo = ws / "api"
    moved = tmp_path / "external"
    git(repo, "worktree", "add", "-qb", "external", str(moved))
    (moved / "new").write_text("external")
    git(moved, "add", "--", "new")
    git(moved, "commit", "-qm", "external")
    git(repo, "worktree", "remove", str(task / "api"))
    if kind == "parent":
        target = moved.parent
        source = task / "mirror" / moved.name
        changed = task / "mirror"
    else:
        target = moved if kind != "dangling" else tmp_path / "absent"
        changed = task / "api"
        source = task if kind == "task" else changed
    changed.symlink_to(target)
    head = git(repo, "rev-parse", "HEAD")
    result = land.land_branch(
        cfg, ws, radar.current_actor(), str(source), repo_rel="api", apply=True
    )
    assert (moved / "new").read_text() == "external" and git(
        repo, "rev-parse", "HEAD"
    ) == head
    assert git(repo, "branch", "--list", "external")
    assert not result["ok"] and not result["applied"]
    assert_refused(result, changed)


def test_cli_keeps_workspace_spelling(
    roots: tuple[paths.HarnessPaths, Path, Path],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, ws, task = roots
    alias = tmp_path / "alias"
    alias.symlink_to(ws)
    assert (
        harness_cli.main(
            [
                "gc",
                "--workspace",
                str(alias),
                "--worktrees",
                "--branches",
                "--fix",
                "--json",
            ]
        )
        == 3
    )
    assert (task / "api/sentinel").is_file()
    assert str(alias) in capsys.readouterr().out


def test_doctor_refuses_redirected_workspace(
    roots: tuple[paths.HarnessPaths, Path, Path], tmp_path: Path
) -> None:
    from harness_cli import onboarding

    cfg, ws, task = roots
    alias = tmp_path / "alias"
    alias.symlink_to(ws)
    checks = onboarding.workspace_checks(alias, cfg)
    assert any(
        c.state != "ok" and str(alias) in c.message and "symlink" in c.message
        for c in checks
    )
    assert (task / "api/sentinel").is_file()


@pytest.mark.parametrize("what", ["source", "workspace", "repo", "ff"])
def test_land_cli_checks_before_resolution(
    roots: tuple[paths.HarnessPaths, Path, Path],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    what: str,
) -> None:
    _, ws, task = roots
    git(task / "api", "commit", "-qm", "next", "--allow-empty")
    alias = tmp_path / "alias"
    alias.symlink_to(
        task / "api" if what == "source" else ws / "api" if what == "repo" else ws
    )
    head = git(ws / "api", "rev-parse", "HEAD")
    command = [
        "land",
        "--workspace",
        str(alias if what in ("workspace", "ff") else ws),
        "--repo",
        str(alias) if what == "repo" else "api",
        "--apply",
        "--json",
    ]
    command.append(
        "--ff-only"
        if what == "ff"
        else str(alias if what == "source" else task / "api")
    )
    assert harness_cli.main(command) == 3
    assert str(alias) in capsys.readouterr().out
    assert (task / "api/sentinel").is_file() and git(
        ws / "api", "rev-parse", "HEAD"
    ) == head


@pytest.mark.parametrize("name", ["node_modules", ".venv", "generated"])
def test_ignored_file_in_tracked_directory_is_protected(
    roots: tuple[paths.HarnessPaths, Path, Path], name: str
) -> None:
    cfg, ws, task = roots
    repo = ws / "api"
    wt = task / "api"
    if name == "generated":
        (ws / ".harness.toml").write_text('[parity]\nregenerable_dirs=["generated"]\n')
    (wt / name).mkdir()
    (wt / name / "README.md").write_text("tracked")
    (wt / ".gitignore").write_text("*.env\n")
    git(wt, "add", "--", name + "/README.md", ".gitignore")
    git(wt, "commit", "-qm", "track a project directory")
    git(repo, "update-ref", "refs/remotes/origin/main", "t3/topic")
    local = wt / name / "local.env"
    local.write_text("synthetic sentinel")
    assert parity.dirty_entries(wt, ignored=True) == [(f"{name}/local.env", "!!")]
    generated, protected = parity.cleanup_contents(
        wt, parity.policy(ws)["regenerable_dirs"]
    )
    result = gc.cleanup_worktrees_and_branches(
        ws, config=cfg, only_repo=repo, apply=True
    )
    assert local.is_file() and local.read_text() == "synthetic sentinel"
    assert not generated and protected == [f"{name}/local.env"]
    assert not result["removed_worktrees"] and not result["deleted_branches"]
    assert f"{name}/local.env" in str(result["skipped_worktrees"])
