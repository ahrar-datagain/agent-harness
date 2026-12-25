"""Local Git readiness and landing regressions. All state belongs to pytest."""

import copy
import json
import os
import shlex
import sqlite3
import subprocess
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest

import harness_cli
from harness_cli import onboarding
from harness_core import (
    colophon_tickets,
    gc,
    land,
    landings,
    locks,
    parity,
    paths,
    radar,
    work,
)
from harness_core.leak.model import LeakError

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")

LINE = "refs/remotes/origin/main"
ACTOR = radar.Actor("writer", "codex", True)


def git(repo: Path, *args: str, data: str = "", at: str = "") -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        env={**os.environ, "GIT_COMMITTER_DATE": at} if at else None,
        input=data,
        capture_output=True,
        text=True,
        timeout=60 if args[0] == "fast-import" else 8,
        check=True,
    ).stdout.strip()


def init(repo: Path) -> Path:
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "user@example.org")
    git(repo, "config", "user.name", "Writer")
    git(repo, "remote", "add", "origin", str(repo.parent / "offline"))
    commit(repo, "a", "initial")
    # Git's log says that the line was there before any branch was made.
    git(repo, "update-ref", LINE, "HEAD", at="2026-12-01T00:00:00+00:00")
    return repo


def commit(repo: Path, path: str, value: str) -> str:
    (repo / path).write_text(value + "\n")
    git(repo, "add", "--", path)
    git(repo, "commit", "-qm", value)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> paths.HarnessPaths:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("T3CODE_THREAD_ID", "writer")
    return paths.resolve()


def test_drift_is_required(
    cfg: paths.HarnessPaths, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = init(tmp_path / "repo")
    old = git(repo, "rev-parse", "HEAD")
    new = git(repo, "commit-tree", "HEAD^{tree}", "-p", old, "-m", "next")
    git(repo, "update-ref", LINE, new)
    (repo / "a").write_text("dirty\n")
    os.utime(repo / "a", (1700000000, 1700000000))
    code = harness_cli.main(["radar", "--check", "--json", "--workspace", str(repo)])
    report = json.loads(capsys.readouterr().out)
    assert code == 3
    summary = report["leftovers"]["repos"][0]
    assert summary["behind"] == 1 and summary["oldest_unowned_age_s"] > 100
    with patch.object(colophon_tickets, "whoami") as who:
        who.return_value.authenticated = False
        checks = onboarding.workspace_checks(repo, cfg)
    assert onboarding.Inspection(checks=checks).status() == 3
    assert any(
        c.code == "workspace.leftovers" and not c.note and "behind" in c.message
        for c in checks
    )


def test_branch_cleanup_default(cfg: paths.HarnessPaths, tmp_path: Path) -> None:
    repo = init(tmp_path / "repo")
    wt = tmp_path / "linked"
    git(repo, "worktree", "add", "-qb", "topic", str(wt))
    commit(wt, "b", "feature")
    report = land.land_branch(cfg, repo, ACTOR, "topic", apply=True)
    assert report["verdict"] == "APPLIED_PUSH_REQUIRED" and report["ok"], report
    assert (
        land.land_branch(cfg, repo, ACTOR, "topic", apply=True)["verdict"]
        == "ALREADY_APPLIED"
    )
    assert report["root_ahead"] == 1 and "push origin" in report["push_command"]
    assert not wt.exists() and not git(repo, "branch", "--list", "topic")
    assert git(repo, "rev-list", "--count", LINE + "..HEAD") == "1"


def test_bulk_inventory(cfg: paths.HarnessPaths, tmp_path: Path) -> None:
    repo = init(tmp_path / "repo")
    tip = git(repo, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "topic")
    gc.run_gc(cfg, repo)
    counts: list[tuple[int, int]] = []
    for n, branches in [(1, 1), (1000, 1), (1000, 250)]:
        for i in range(n):
            (repo / f"f{i}").write_text("test")
        git(
            repo,
            "update-ref",
            "--stdin",
            data="".join(
                f"update refs/heads/topic-{i} {tip}\n" for i in range(branches)
            ),
        )
        radar.claim_paths(cfg, repo, ACTOR, ["a"])
        calls: list[str] = []
        connect = sqlite3.connect

        def trace(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            db = connect(*args, **kwargs)
            db.set_trace_callback(calls.append)
            return db

        start = time.monotonic()
        with (
            patch("subprocess.Popen", wraps=subprocess.Popen) as proc,
            patch("sqlite3.connect", side_effect=trace),
        ):
            report = gc.run_gc(cfg, repo, include_branches=True, include_worktrees=True)
        counts.append((proc.call_count, len(calls)))
        print(n, branches, counts[-1], time.monotonic() - start)
        assert report["unclaimed_dirty_count"] == n
        assert "leftovers" in report
        if "leftovers" in report:
            assert (
                report["leftovers"]["repos"][0]["local_branches_absent_remote"]
                == branches
            )
    assert len(set(counts)) == 1 and counts[0][0] > 0 and counts[0][1] > 0


def snapshot(cfg: paths.HarnessPaths, root: Path) -> dict[str, Any]:
    return parity.leftovers_snapshot(cfg, root)


def test_claim_checkout_and_legacy_sql(cfg: paths.HarnessPaths, tmp_path: Path) -> None:
    root = init(tmp_path / "repo")
    wt = tmp_path / "linked"
    git(root, "worktree", "add", "-qb", "topic", str(wt))
    for repo in (root, wt):
        (repo / "a").write_text("dirty\n")
    # The version-one schema and named-column upsert used by the installed hook.
    with radar.open_db(cfg, root, write=True) as db:
        db.execute("ALTER TABLE claims DROP COLUMN checkout")
        db.execute("PRAGMA user_version=1")
    with radar.open_db(cfg, root) as db:
        assert "checkout" not in {r[1] for r in db.execute("PRAGMA table_info(claims)")}
    radar.claim_paths(cfg, wt, ACTOR, ["a"], now=50)
    with radar.open_db(cfg, root, write=True) as db:
        db.execute(
            "INSERT INTO threads(thread_id,provider,goal,updated_at) VALUES(?,?,?,?)",
            ("old", "codex", "", 50),
        )
        db.execute(
            """INSERT INTO claims(path, thread_id, claimed_at, updated_at, source)
               SELECT j.value, ?, ?, ?, ? FROM json_each(?) j WHERE true
               ON CONFLICT(path, thread_id) DO UPDATE SET
                 updated_at=excluded.updated_at,
                 source=CASE WHEN claims.source='manual' THEN 'manual' ELSE excluded.source END""",
            ("old", 50, 50, "auto", '["a"]'),
        )
    state = parity.leftovers_snapshot(cfg, root, now=51)["repos"][0]
    assert {d["checkout"]: d["owners"] for d in state["dirty"]} == {
        str(root): [],
        str(wt): ["writer"],
    }
    after = parity.leftovers_snapshot(cfg, root, now=20000)["repos"][0]
    assert all(not d["owners"] and d["last_owner"] for d in after["dirty"])


def test_lines_stashes_and_status(cfg: paths.HarnessPaths, tmp_path: Path) -> None:
    ws = tmp_path / "group"
    a, b = init(ws / "a"), init(ws / "b")
    qa = "refs/remotes/origin/qa"
    git(a, "update-ref", qa, "HEAD")
    git(a, "branch", "--set-upstream-to", "origin/main")
    assert snapshot(cfg, ws)["repos"][0]["line"] == LINE
    conf = ws / ".harness.toml"
    conf.write_text(
        '[parity]\nenforce=false\nline="origin/main"\n[parity.repos]\na="origin/qa"\n'
    )
    assert [r["line"] for r in snapshot(cfg, ws)["repos"]] == [qa, LINE]
    for key, text in [
        ("parity.bad", "bad=true"),
        ("parity.line", 'line="origin/gone"'),
        ("parity.enforce", 'enforce="false"'),
        ("parity.repos.missing", 'repos.missing="origin/main"'),
    ]:
        conf.write_text("[parity]\n" + text + "\n")
        report = snapshot(cfg, ws)
        assert not report["complete"] and key in str(report["issues"])
    conf.unlink()
    git(a, "mv", "a", "new name")
    (a / "nested").mkdir()
    (a / "nested" / "one").write_text("a")
    (a / ".git" / "info" / "exclude").write_text("ignore\n")
    (a / "ignore").write_text("b")
    git(b, "update-ref", "--create-reflog", "refs/stash", "HEAD")
    state = snapshot(cfg, ws)
    assert {d["path"] for d in state["repos"][0]["dirty"]} == {
        "a/a",
        "a/new name",
        "a/nested/one",
    }
    assert state["repos"][1]["stash_count"] == 1
    assert "stash list" in str(state["issues"])
    git(b, "switch", "--detach", "-q")
    assert snapshot(cfg, ws)["repos"][1]["branch"] is None
    git(b, "remote", "remove", "origin")
    assert snapshot(cfg, ws)["repos"][1]["line_source"] == "no_remote"


def test_task_folder_and_worktree_evidence(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    ws = tmp_path / "group"
    task = cfg.home / ".t3" / "worktrees" / "project" / "t3-session"
    task.mkdir(parents=True)
    (ws / "a").parent.mkdir()
    target = ws / "keep"
    target.write_text("survives")
    (task / "keep").symlink_to(target)
    for name in ("a", "b"):
        repo = init(ws / name)
        git(repo, "worktree", "add", "-qb", "t3/topic", str(task / name))
    radar.claim_paths(cfg, task, ACTOR, ["a/a"])
    with patch.object(colophon_tickets, "whoami") as who:
        who.return_value.authenticated = False
        assert any(
            c.code == "workspace.worktree_support" and c.state == "ok"
            for c in onboarding.workspace_checks(ws, cfg)
        )
        (ws / "t3.json").write_text(
            '{"scripts":[{"name":"init","command":"./absent","runOnWorktreeCreate":true}]}'
        )
        assert any(
            c.code == "workspace.worktree_support" and c.state == "you"
            for c in onboarding.workspace_checks(ws, cfg)
        )
    radar.release_paths(cfg, task, ACTOR.thread_id)
    commit(task / "a", "feature", "ready")
    report = land.land_branch(cfg, ws, ACTOR, str(task), apply=True, repo_rel="a")
    assert report["ok"], report
    assert not task.exists() and target.read_text() == "survives"
    assert not any(git(ws / key, "branch", "--list", "t3/topic") for key in ("a", "b"))


def test_ff_keep_and_replay(cfg: paths.HarnessPaths, tmp_path: Path) -> None:
    repo = init(tmp_path / "repo")
    wt = tmp_path / "linked"
    git(repo, "worktree", "add", "-qb", "topic", str(wt))
    commit(wt, "b", "feature")
    new = git(repo, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "next")
    git(repo, "update-ref", LINE, new)
    (repo / "dirty").write_text("x")
    assert (
        harness_cli.main(["land", "--ff-only", "--workspace", str(repo), "--apply"])
        == 0
    )
    assert git(repo, "rev-parse", "HEAD") == new
    assert (repo / "dirty").read_text() == "x"
    assert (
        harness_cli.main(
            ["land", "topic", "--workspace", str(repo), "--keep", "--apply"]
        )
        == 0
    )
    assert wt.exists()
    assert (
        land.land_branch(cfg, repo, ACTOR, "topic", apply=True, cleanup=False)[
            "verdict"
        ]
        == "ALREADY_APPLIED"
    )
    assert not land.fast_forward(cfg, repo)["ok"]


def test_advisory_patch_and_dirty_protection(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    repo = init(tmp_path / "repo")
    wt = tmp_path / "topic"
    git(repo, "worktree", "add", "-qb", "topic", str(wt))
    commit(wt, "c", "topic")
    commit(repo, "d", "other")
    git(repo, "cherry-pick", "topic")
    git(repo, "update-ref", LINE, "HEAD")
    state = snapshot(cfg, repo)
    assert (
        state["repos"][0]["worktrees"][0]["merge_kind"] == "advisory_patch_equivalent"
    )
    clean = tmp_path / "clean"
    git(repo, "worktree", "add", "-qb", "other", str(clean))
    (repo / ".git" / "info" / "exclude").write_text("ignore\n")
    (clean / "ignore").write_text("do not remove")
    gc.cleanup_worktrees_and_branches(repo, config=cfg, apply=True)
    assert wt.exists() and (clean / "ignore").is_file()


@pytest.mark.parametrize("with_remote", [False, True])
def test_local_apply_without_published_line(
    cfg: paths.HarnessPaths, tmp_path: Path, with_remote: bool
) -> None:
    repo = init(tmp_path / "local")
    git(repo, "remote", "remove", "origin")
    if with_remote:
        git(repo, "remote", "add", "origin", str(tmp_path / "offline"))
    source = "line_unpublished" if with_remote else "no_remote"
    assert snapshot(cfg, repo)["ready"] is not with_remote
    assert land.fast_forward(cfg, repo)["verdict"] == (
        "LINE_UNPUBLISHED" if with_remote else "NO_REMOTE_LINE"
    )
    wt = tmp_path / "linked"
    git(repo, "worktree", "add", "-qb", "patch", str(wt))
    commit(wt, "b", "feature")
    res = land.land_branch(cfg, repo, ACTOR, "patch", apply=True)
    assert (
        res["ok"]
        and res["verdict"]
        == ("APPLIED_PUSH_REQUIRED" if with_remote else "APPLIED_LOCALLY")
        and res["line_source"] == source
    ), res
    assert not wt.exists() and bool(res["push_command"]) == with_remote


def test_mixed_checkout_apply(cfg: paths.HarnessPaths, tmp_path: Path) -> None:
    repo = init(tmp_path / "repo")
    wt = tmp_path / "linked"
    git(repo, "worktree", "add", "-qb", "topic", str(wt))
    commit(wt, "b", "feature")
    commit(repo, "local", "unpublished")
    (repo / "a").write_text("live")
    (repo / "draft").write_text("unknown")
    radar.claim_paths(cfg, repo, ACTOR, ["a"])
    report = land.land_branch(cfg, repo, ACTOR, "topic", apply=True)
    assert report["ok"] and report["root_ahead"] == 2, report
    assert report["verdict"] == "APPLIED_PUSH_REQUIRED" and "draft" in str(
        report["warnings"]
    )
    assert (repo / "a").read_text() == "live" and (
        repo / "draft"
    ).read_text() == "unknown"
    assert (repo / "b").read_text() == "feature\n"
    assert not wt.exists()
    assert (
        land.land_branch(cfg, repo, ACTOR, "topic", apply=True)["verdict"]
        == "ALREADY_APPLIED"
    )


def test_dirty_source_keep_and_staged_root(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    repo = init(tmp_path / "repo")
    wt = tmp_path / "linked"
    git(repo, "worktree", "add", "-qb", "topic", str(wt))
    commit(wt, "b", "feature")
    (wt / "b").write_text("next change")
    (repo / "a").write_text("not yours")
    git(repo, "add", "--", "a")
    blocked = land.land_branch(cfg, repo, ACTOR, str(wt), cleanup=False, apply=True)
    assert not blocked["ok"] and "staged" in str(blocked["reasons"]).lower()
    git(repo, "commit", "-qm", "root edit")
    report = land.land_branch(cfg, repo, ACTOR, str(wt), cleanup=False, apply=True)
    assert report["ok"] and (wt / "b").read_text() == "next change"
    assert (repo / "b").read_text() == "feature\n"


def test_overlap_never_touches_other_work(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    repo = init(tmp_path / "repo")
    wt = tmp_path / "linked"
    git(repo, "worktree", "add", "-qb", "topic", str(wt))
    commit(wt, "a", "will be undone")
    commit(wt, "a", "initial")
    commit(wt, "b", "new")
    (repo / "a").write_text("do not change")
    radar.claim_paths(cfg, repo, ACTOR, ["a"])
    report = land.land_branch(cfg, repo, ACTOR, "topic", apply=True)
    assert not report["ok"] and "writer" in str(report["reasons"]), report
    assert (repo / "a").read_text() == "do not change" and not (repo / "b").exists()


def test_process_count_per_physical_checkout(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    repo = init(tmp_path / "repo")
    counts: list[int] = []
    for i in range(4):
        git(repo, "worktree", "add", "-qb", f"topic-{i}", str(tmp_path / f"linked-{i}"))
        if i not in (0, 3):
            continue
        with patch("subprocess.Popen", wraps=subprocess.Popen) as proc:
            inventory = snapshot(cfg, repo)
        assert len(inventory["repos"][0]["worktrees"]) == i + 1
        counts.append(proc.call_count)
    print("worktrees 1 vs 4", counts)
    assert counts[1] - counts[0] == 3


@pytest.mark.parametrize("kind", ["default", "custom", "private"])
def test_regenerable_ignored_content(
    cfg: paths.HarnessPaths, tmp_path: Path, kind: str
) -> None:
    repo = init(tmp_path / "repo")
    wt = tmp_path / "linked"
    if kind == "custom":
        commit(repo, ".harness.toml", '[parity]\nregenerable_dirs=["generated"]')
        git(repo, "update-ref", LINE, "HEAD")
    git(repo, "worktree", "add", "-qb", "patch", str(wt))
    commit(wt, "b", "feature")
    directory = {"default": ".venv", "custom": "generated", "private": "personal"}[kind]
    (repo / ".git/info/exclude").write_text(directory + "/\n")
    (wt / directory).mkdir()
    file = wt / directory / "one"
    file.write_text("test")
    before = git(repo, "rev-parse", "HEAD")
    result = land.land_branch(cfg, repo, ACTOR, str(wt), apply=True)
    assert result["applied"] == result["ok"] == (kind != "private"), result
    if kind == "private":
        assert git(repo, "rev-parse", "HEAD") == before
        assert file.read_text() == "test" and "personal" in str(result["reasons"])
        assert "--keep" in str(result["reasons"])
        kept = land.land_branch(cfg, repo, ACTOR, str(wt), cleanup=False, apply=True)
        assert kept["ok"] and file.is_file()
    else:
        assert not wt.exists() and directory in str(
            result["cleanup"]["removed_worktrees"]
        )


def test_cli_inspection_and_check_are_distinct(
    cfg: paths.HarnessPaths, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = init(tmp_path / "repo")
    commit(repo, "local", "not published")
    for cmd in ("radar", "gc"):
        common = [cmd, "--workspace", str(repo), "--json"]
        assert harness_cli.main(common) == 0
        assert not json.loads(capsys.readouterr().out)["leftovers"]["ready"]
        assert harness_cli.main([*common, "--check"]) == 3
        assert not json.loads(capsys.readouterr().out)["leftovers"]["ready"]


def test_directory_sampling_and_hook_cost(
    cfg: paths.HarnessPaths, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = init(tmp_path / "repo")
    commit(repo, ".harness.toml", "[parity]\ndisplay_limit=3")
    git(repo, "update-ref", LINE, "HEAD")
    (repo / "scratch").mkdir()
    for count in (1, 1000):
        for i in range(count):
            (repo / "scratch" / str(i)).write_text("extra")
        assert harness_cli.main(["radar", "--json", "--workspace", str(repo)]) == 0
        inventory = json.loads(capsys.readouterr().out)["leftovers"]
        r = inventory["repos"][0]
        assert r["dirty_count"] == count and len(r["dirty"]) == min(count, 3)
        assert r["omitted_dirty"] == max(0, count - 3)
        issue = next(
            i for i in inventory["issues"] if i["code"] == "parity_unowned_dirty"
        )
        assert issue["count"] == count and len(issue["paths"]) == min(3, count)
        assert len(snapshot(cfg, repo)["repos"][0]["dirty"]) == count
        hook = radar.snapshot(cfg, repo, advisory=True, include_scratch=False)
        assert (
            hook["dirty_total"] == 1
            and hook["leftovers"]["compact_directories"] is True
        )


def _linked(tmp_path: Path, nested: bool) -> tuple[Path, Path, str]:
    """A workspace, a linked checkout of it on `topic`, and how its files are prefixed."""
    if not nested:
        root = init(tmp_path / "repo")
        git(root, "worktree", "add", "-qb", "topic", str(tmp_path / "area"))
        return root, tmp_path / "area", ""
    root = tmp_path / "box"
    for name in ("api", "web"):
        git(
            init(root / name),
            *("worktree", "add", "-qb", "topic", str(tmp_path / "area" / name)),
        )
    return root, tmp_path / "area", "api/"


def _leave(folder: Path, count: int) -> None:
    for n in range(count):
        (folder / f"new{n}").write_text("left")


@pytest.mark.parametrize("nested", [False, True], ids=["repository", "folder"])
@pytest.mark.parametrize(
    "root_files, area_files", [(0, 25), (30, 0), (30, 25)], ids=str
)
@pytest.mark.parametrize("asked_in", ["root", "area"])
def test_a_number_about_a_checkout_counts_that_checkout(
    cfg: paths.HarnessPaths,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    nested: bool,
    root_files: int,
    area_files: int,
    asked_in: str,
) -> None:
    root, area, prefix = _linked(tmp_path, nested)
    _leave(root / prefix, root_files)
    _leave(area / prefix, area_files)
    peer = radar.Actor("peer", "claude", True)
    if area_files:
        # One of the files in the area is claimed there. The root's twin of it is not.
        radar.claim_paths(cfg, area, peer, [prefix + "new0"])
    here, branch, mine, other = (
        (root, "main", root_files, area_files)
        if asked_in == "root"
        else (area, "topic", area_files, root_files)
    )
    free = mine - (asked_in == "area" and area_files > 0)
    name = "api" if nested else "repo"
    tag = " [wt]" if asked_in == "area" else ""
    chip = f"{name}@{branch}{tag} ({mine} dirty"

    # At session start, by hand, and as data.
    for advisory in (True, False):
        text, data = radar.build_brief(
            cfg, here, advisory=advisory, shm_root=tmp_path / "none"
        )
        assert chip in text.splitlines()[0], text
        assert (f"Shared checkout has {free} unclaimed" in text) == (
            asked_in == "root" and free >= 20
        )
        assert (f"{name} unowned_dirty={free}" in text) == (free > 0)
        assert text.count("unowned_dirty") == (free > 0)
        assert (data["dirty_total"], data["unclaimed_dirty_count"]) == (mine, free)
        assert data["repos"][0]["dirty_count"] == mine
    shown = radar.format_radar_text(data)
    assert f"; {free} unclaimed dirty file(s)" in shown and chip in shown
    # What lies elsewhere has a line of its own, and only there.
    unclaimed = other - (asked_in == "root" and area_files > 0)
    line = f"Other checkouts: {other} uncommitted file(s) in 1, {unclaimed} unclaimed"
    assert (line in shown) == (other > 0) and "Other checkouts" not in text

    # A cleanup that has nothing to clean here is not failed by files elsewhere.
    report = gc.run_gc(cfg, here)
    assert report["unclaimed_dirty_count"] == free and report["ok"] == (free < 20)
    # The whole workspace is still not ready, and each command shows what it is about.
    issues = {
        i["checkout"]: i
        for i in report["leftovers"]["issues"]
        if i["code"] == "parity_unowned_dirty"
    }
    folders = {str(root / name) if nested else str(root): root_files}
    folders[str(area / name) if nested else str(area)] = max(area_files - 1, 0)
    assert {at: i["count"] for at, i in issues.items()} == {
        at: count for at, count in folders.items() if count
    }
    for issue in issues.values():
        listed = subprocess.run(
            shlex.split(issue["next_command"]),
            capture_output=True,
            text=True,
            timeout=8,
            check=True,
        ).stdout.splitlines()
        assert {prefix + row[3:] for row in listed} >= set(issue["paths"])
    assert not report["leftovers"]["ready"]
    capsys.readouterr()


def test_a_linked_checkout_is_told_how_far_its_own_branch_is_behind(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    root, area, _ = _linked(tmp_path, False)
    # The line moves on by two commits, and only the root takes them.
    for value in ("second", "third"):
        commit(root, "a", value)
    git(root, "update-ref", LINE, "HEAD")

    def headline(where: Path) -> str:
        text, _ = radar.build_brief(
            cfg, where, advisory=True, shm_root=tmp_path / "none"
        )
        return text.splitlines()[0]

    assert "repo@main (0 dirty)" in headline(root)
    assert "repo@topic [wt] (0 dirty, behind origin/main by 2)" in headline(area)
    git(area, "checkout", "-q", "--detach")
    assert "repo@HEAD [wt] (0 dirty, behind origin/main by 2)" in headline(area)


def test_brief_names_root_drift_when_the_linked_checkout_is_current(
    cfg: paths.HarnessPaths, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root, area, _ = _linked(tmp_path, True)
    tip = commit(area / "api", "a", "published")
    git(root / "api", "update-ref", LINE, tip)
    text, data = radar.build_brief(cfg, area, advisory=True, shm_root=tmp_path / "none")
    assert "api@topic [wt] (0 dirty)" in text.splitlines()[0]
    assert "api root behind=1" in text
    assert {r["name"]: r["upstream_behind"] for r in data["repos"]} == {
        "api": 0,
        "web": 0,
    }
    assert harness_cli.main(["brief", "--workspace", str(area), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert "api root behind=1" in report["brief"]
    assert {
        r["repo"]: r["behind"] for r in report["snapshot"]["leftovers"]["repos"]
    } == {"api": 1, "web": 0}


@pytest.mark.parametrize("linked", [False, True])
def test_brief_keeps_an_unborn_comparison_unknown(
    cfg: paths.HarnessPaths, tmp_path: Path, linked: bool
) -> None:
    root, area, _ = _linked(tmp_path, False)
    here = area if linked else root
    git(here, "switch", "--orphan", "empty")
    for advisory in (True, False):
        text, data = radar.build_brief(
            cfg, here, advisory=advisory, shm_root=tmp_path / "none"
        )
        assert data["repos"][0]["upstream_behind"] is None
        assert data["leftovers"]["repos"][0]["here"]["behind"] is None
        assert "behind unknown" in text.splitlines()[0]
        assert "behind unknown" in radar.format_radar_text(data)


def test_brief_omits_drift_without_a_remote(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = init(tmp_path / "repo")
    git(root, "remote", "remove", "origin")
    text, data = radar.build_brief(cfg, root, shm_root=tmp_path / "none")
    assert data["repos"][0]["upstream_ref"] == ""
    assert data["repos"][0]["upstream_behind"] is None
    assert "repo@main (0 dirty)" in text.splitlines()[0]
    assert "behind unknown" not in radar.format_radar_text(data)


def test_a_folder_that_holds_a_part_of_the_workspace_speaks_of_that_part(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    root, area, _ = _linked(tmp_path, True)
    git(root / "web", "worktree", "remove", str(area / "web"))
    _leave(root / "web", 3)
    text, data = radar.build_brief(cfg, area, shm_root=tmp_path / "none")
    assert "api@topic [wt] (0 dirty)." in text.splitlines()[0]
    assert "web@" not in text and data["dirty_total"] == 0
    assert data["other_checkouts"] == {"count": 1, "dirty": 3, "unclaimed": 3}


def test_migration_heads_are_warned_of_where_they_were_touched(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = init(tmp_path / "repo")
    versions = Path("alembic/versions")
    (root / versions).mkdir(parents=True)
    for name, down in (("a1", None), ("b1", "a1"), ("b2", "a1")):
        commit(
            root,
            f"{versions}/{name}.py",
            f"revision = {name!r}\ndown_revision = {down!r}",
        )
    area = tmp_path / "area"
    git(root, "worktree", "add", "-qb", "topic", str(area))
    (area / versions / "b1.py").write_text(
        "revision = 'b1'\ndown_revision = 'a1'\n# edited\n"
    )

    def warned(where: Path) -> bool:
        found = radar.snapshot(cfg, where, include_scratch=False)
        return bool(found["alembic_warnings"])

    assert warned(area) and not warned(root)


def test_the_counts_ask_git_the_same_however_many_files_lie_there(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    root, area, _ = _linked(tmp_path, False)
    calls: dict[tuple[str, bool], set[int]] = {}
    for count in (1, 1000):
        for folder in (root, area):
            _leave(folder, count)
        for where in (root, area):
            for advisory in (True, False):
                with patch("subprocess.Popen", wraps=subprocess.Popen) as started:
                    radar.snapshot(cfg, where, advisory=advisory, include_scratch=False)
                calls.setdefault((where.name, advisory), set()).add(started.call_count)
    print("Git calls by checkout and session start, at 1 and at 1,000 files:", calls)
    assert all(len(seen) == 1 for seen in calls.values()), calls
    # From a linked checkout: one more, for how far its branch is behind.
    for advisory in (True, False):
        (at_root,), (in_area,) = calls["repo", advisory], calls["area", advisory]
        assert in_area - at_root <= 1


def add_topics(repo: Path, start: str, first: int, end: int) -> None:
    stamp = int(git(repo, "log", "-1", "--format=%ct", start)) + 1
    records = "".join(
        f"commit refs/heads/topic-{i}\ncommitter Writer <writer@example.org> {stamp} +0000\ndata 4\ntest\nfrom {start}\nM 100644 inline file-{i}\ndata 7\nchange\n\n"
        for i in range(first, end)
    )
    git(repo, "fast-import", "--quiet", data=records)


def test_reached_distinguishes_missing_from_unpublished_in_as_many_reads_for_all(
    tmp_path: Path,
) -> None:
    from harness_core.errors import HarnessError

    repo = init(tmp_path / "repo")
    old = git(repo, "rev-parse", "HEAD")
    head = commit(repo, "a", "published")
    add_topics(repo, old, 0, 998)
    topics = git(
        repo, "for-each-ref", "--format=%(objectname)", "refs/heads/topic-*"
    ).splitlines()
    missing = "f" * len(head)
    counts: dict[int, int] = {}
    for commits in ([old], [old, missing, topics[0]], [old, missing, *topics]):
        trees: dict[str, str] = {}
        with patch("subprocess.Popen", wraps=subprocess.Popen) as runs:
            assert parity.reached(repo, head, commits, trees=trees) == {old}
        counts[len(commits)] = runs.call_count
        assert set(trees) == {head, *commits} - {missing}
        assert trees[old] == git(repo, "rev-parse", old + "^{tree}")
    # One more where something is not published: whether Git has overlooked that it is.
    assert counts == {1: 2, 3: 3, 1000: 3}
    print("Git calls by candidate count", counts)
    with pytest.raises(HarnessError, match="parity_scan_failed"):
        parity.reached(repo, missing, [old])
    with patch.object(parity, "read", return_value=b"malformed"):
        with pytest.raises(HarnessError, match="parity_scan_failed"):
            parity.reached(repo, head, [old])


def test_orientation_avoids_topic_history(
    cfg: paths.HarnessPaths, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    counts: dict[str, set[int]] = {"brief": set(), "radar": set(), "hook": set()}
    sizes: dict[int, set[int]] = {1: set(), 1000: set()}
    for tips in sizes:
        repo = init(tmp_path / f"repo-{tips}")
        fork = git(repo, "rev-parse", "HEAD")
        stamp = int(git(repo, "log", "-1", "--format=%ct")) + 1
        add_topics(repo, fork, 0, tips)
        for previous, age in [(0, 100), (100, 10000)]:
            parent = git(repo, "rev-parse", "HEAD")
            records = "".join(
                f"commit refs/heads/main\ncommitter Writer <writer@example.org> {stamp} +0000\ndata 4\nline\n"
                + (f"from {parent}\n" if i == previous else "")
                + f"M 100644 inline a\ndata 5\n{i:04d}\n\n"
                for i in range(previous, age)
            )
            git(repo, "fast-import", "--quiet", data=records)
            git(repo, "read-tree", "HEAD")
            (repo / "a").write_text(f"{age - 1:04d}\n")
            git(repo, "update-ref", LINE, "HEAD")
            with patch.object(
                parity, "_patch_ids", wraps=getattr(parity, "_patch_ids")
            ) as ids:
                for command in counts:
                    with patch("subprocess.Popen", wraps=subprocess.Popen) as proc:
                        if command == "hook":
                            radar.build_brief(cfg, repo, advisory=True)
                        else:
                            assert (
                                harness_cli.main([command, "--workspace", str(repo)])
                                == 0
                            )
                            output = capsys.readouterr().out
                            if command == "brief":
                                assert output.strip()
                                sizes[tips].add(len(output.encode()))
                    argv = [call.args[0] for call in proc.call_args_list]
                    counts[command].add(len(argv))
                    assert not any(
                        arg in ("patch-id", "diff-tree", "merge-base", "--boundary")
                        or arg.startswith("--merged=")
                        for cmd in argv
                        for arg in cmd
                    ), argv
                ids.assert_not_called()
                assert (
                    harness_cli.main(
                        ["radar", "--check", "--json", "--workspace", str(repo)]
                    )
                    == 3
                )
                full = json.loads(capsys.readouterr().out)["leftovers"]
                assert full["complete"] and full["topic_comparison"] == "requested"
                assert len(full["repos"][0]["branches"]) == tips + 1
                ids.assert_called_once()
                assert len(ids.call_args.args[1]) == tips + age
    print("orientation Git calls", counts, "brief byte counts", sizes)
    assert all(len(values) == 1 and min(values) > 0 for values in counts.values())
    assert all(len(values) == 1 for values in sizes.values())


def test_orientation_retains_evidence_without_authorizing_cleanup(
    cfg: paths.HarnessPaths, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = init(tmp_path / "repo")
    args = ["radar", "--workspace", str(repo)]
    assert harness_cli.main(args) == 0
    assert "harness radar --check" not in capsys.readouterr().out
    wt = tmp_path / "linked"
    git(repo, "worktree", "add", "-qb", "topic", str(wt))
    git(repo, "branch", "unused")
    head = git(repo, "rev-parse", "HEAD")
    (wt / "a").write_text("held\n")
    radar.claim_paths(cfg, wt, ACTOR, ["a"])
    assert harness_cli.main(args) == 0
    assert capsys.readouterr().out.count("harness radar --check") == 1
    assert harness_cli.main([*args, "--check"]) == 3
    assert "history not compared" not in capsys.readouterr().out
    for command in ("brief", "radar"):
        assert harness_cli.main([command, "--workspace", str(repo), "--json"]) == 0
        data = json.loads(capsys.readouterr().out)
        inventory = data.get("snapshot", data)["leftovers"]
        assert inventory["complete"] and not inventory["compact_directories"]
        state = inventory["repos"][0]
        assert state["dirty"][0]["owners"] == ["writer"]
        assert state["worktrees"][0]["owners"] == ["writer"]
        assert all(
            row["merge_kind"] == "unknown" and not row["safe_to_remove"]
            for row in state["branches"] + state["worktrees"]
        )
        assert inventory["topic_comparison"] == "not_requested"
    (wt / "a").write_text("initial\n")
    radar.release_paths(cfg, wt, ACTOR.thread_id, ["a"])
    _, view = radar.build_brief(cfg, repo)
    ordinary = gc.cleanup_worktrees_and_branches(
        repo, config=cfg, snapshot=view["leftovers"], apply=True
    )
    assert ordinary["skipped_worktrees"] and ordinary["skipped_branches"]
    assert not ordinary["removed_worktrees"] and not ordinary["deleted_branches"]
    for branch in ("topic", "unused"):
        report = gc.cleanup_worktrees_and_branches(
            repo,
            config=cfg,
            snapshot=view["leftovers"],
            apply=True,
            only_repo=repo,
            only_branch=branch,
            landed_branch_oid=head,
            landed_head_oid=head,
        )
        assert not report["removed_worktrees"] and not report["deleted_branches"]
        assert report["skipped_branches"]
    assert wt.exists() and git(repo, "branch", "--list", "unused")


def test_orientation_cannot_approve_handoff(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    from harness_core import handoff

    clean = init(tmp_path / "clean")
    _, view = radar.build_brief(cfg, clean)
    state: dict[str, Any] = dict(
        thread_id="writer",
        unavailable=[],
        threads=[],
        locks=[],
        migrations=[],
        work=[],
        parity=view["leftovers"],
    )
    assert view["leftovers"]["complete"] and view["leftovers"]["ready"]
    with patch.object(radar, "snapshot", return_value=view):
        assert not gc.run_gc(cfg, clean, check_parity=True)["ok"]
    assert not handoff.safe_point(state)["safe"]
    state["parity"] = snapshot(cfg, clean)
    assert handoff.safe_point(state)["safe"]


@pytest.mark.parametrize("cause", ["parity_patch_failed", "parity_patch_timeout"])
def test_patch_failure_preserves_facts_and_limits_cleanup(
    cfg: paths.HarnessPaths, tmp_path: Path, cause: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import work_scope

    repo = init(tmp_path / "repo")
    topic = tmp_path / "topic"
    git(repo, "worktree", "add", "-qb", "topic", str(topic))
    tip = commit(topic, "change", "topic")
    git(repo, "branch", "alias", tip)
    git(repo, "branch", "integrated")
    commit(repo, "line", "upstream")
    git(repo, "cherry-pick", "topic")
    head = git(repo, "rev-parse", "HEAD")
    git(repo, "update-ref", LINE, head)
    (repo / "unrelated").write_text("held")
    radar.claim_paths(cfg, repo, ACTOR, ["unrelated"])
    popen = subprocess.Popen

    def launch(argv: list[str], *args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
        if argv[:2] != ["git", "patch-id"]:
            return popen(argv, *args, **kwargs)
        if cause == "parity_patch_failed":
            return popen([*argv, "--invalid-mode"], *args, **kwargs)
        child = popen(argv, *args, **kwargs)
        monkeypatch.setattr(
            child, "communicate", Mock(side_effect=subprocess.TimeoutExpired(argv, 120))
        )
        return child

    with patch("subprocess.Popen", side_effect=launch):
        snap = snapshot(cfg, repo)
        state = snap["repos"][0]
        assert snap["complete"] and not snap["ready"], snap["issues"]
        assert [(d["path"], d["owners"]) for d in state["dirty"]] == [
            ("unrelated", ["writer"])
        ]
        assert state["worktrees"][0]["merge_kind"] == "unknown"
        assert not state["worktrees"][0]["safe_to_remove"]
        branches = {b["name"]: b["merge_kind"] for b in state["branches"]}
        assert branches["integrated"] == "merged"
        assert branches["topic"] == branches["alias"] == "unknown"
        diagnostics = [
            i for i in snap["issues"] if i["code"] == "parity_patch_unavailable"
        ]
        assert len(diagnostics) == 1
        warning = diagnostics[0]
        assert warning["paths"] == ["alias", "topic"] and warning["count"] == 2
        assert warning["message"].startswith(cause + ".")
        assert warning["next_command"] == shlex.join(
            ["harness", "radar", "--check", "--workspace", str(repo)]
        )
        with patch.object(parity, "leftovers_snapshot", return_value=snap):
            close = work_scope.close_projection(cfg, repo, {"files": ["a"]})
        assert close["ok"] and warning in close["warnings"]
        cleanup = gc.cleanup_worktrees_and_branches(repo, config=cfg, apply=True)
        assert [b["name"] for b in cleanup["deleted_branches"]] == ["integrated"]
        assert not cleanup["removed_worktrees"]
        assert {b["skip_reason"] for b in cleanup["skipped_branches"]} == {
            "patch_unavailable"
        }
        assert topic.is_dir() and git(
            repo, "rev-parse", "alias", "topic"
        ).splitlines() == [tip, tip]

        def retire(name: str, expected: str) -> dict[str, Any]:
            return gc.cleanup_worktrees_and_branches(
                repo,
                config=cfg,
                snapshot=snapshot(cfg, repo),
                apply=True,
                only_repo=repo,
                only_branch=name,
                landed_branch_oid=expected,
                landed_head_oid=head,
                things={
                    str(repo): gc.Thing(
                        *(name, tip, parity.branch_log(repo, name)),
                        *((str(topic), parity.registration(topic))),
                    )
                },
            )

        stale = retire("alias", head)
        assert not stale["deleted_branches"]
        assert [b["name"] for b in retire("alias", tip)["deleted_branches"]] == [
            "alias"
        ]
        assert topic.is_dir()
        report = retire("topic", tip)
        assert [w["path"] for w in report["removed_worktrees"]] == [str(topic)]
        assert [b["name"] for b in report["deleted_branches"]] == ["topic"]
        assert stale["skipped_branches"][0]["skip_reason"] == "source_advanced"
    assert not topic.exists() and not git(repo, "branch", "--list", "alias", "topic")
    assert (repo / "change").read_text() == "topic\n"
    assert (repo / "unrelated").read_text() == "held"


def test_missing_historical_blob_explains_local_prerequisite(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    repo = init(tmp_path / "repo")
    old = git(repo, "rev-parse", "HEAD:a")
    topic = tmp_path / "linked"
    git(repo, "worktree", "add", "-qb", "topic", str(topic))
    commit(topic, "a", "topic")
    commit(repo, "a", "upstream")
    git(repo, "update-ref", LINE, "HEAD")
    git(repo, "config", "remote.origin.promisor", "true")
    git(repo, "config", "remote.origin.partialclonefilter", "blob:none")
    # Keep both checked-out trees intact, with only historical contents absent.
    (repo / ".git/objects" / old[:2] / old[2:]).rename(tmp_path / "withheld")
    state = snapshot(cfg, repo)
    issue = next(i for i in state["issues"] if i["code"] == "parity_patch_unavailable")
    assert (
        "historical blobs" in issue["message"]
        and "complete checkout" in issue["message"]
    )
    assert state["complete"] and topic.exists()


def test_patch_warning_does_not_hide_changed_refs(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    repo = init(tmp_path / "repo")
    git(
        repo,
        "branch",
        "topic",
        git(repo, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "topic"),
    )

    git(repo, "branch", "integrated")

    def change(*args: Any) -> None:
        git(repo, "branch", "new")
        raise OSError("comparison interrupted")

    with patch.object(parity, "patch_matches", side_effect=change):
        result = snapshot(cfg, repo)
    assert not result["complete"]
    assert {"parity_changed_during_scan", "parity_patch_unavailable"} <= {
        i["code"] for i in result["issues"]
    }
    cleanup = gc.cleanup_worktrees_and_branches(
        repo, config=cfg, snapshot=result, apply=True
    )
    assert not cleanup["deleted_branches"]
    assert {row["skip_reason"] for row in cleanup["skipped_branches"]} == {
        "inventory_incomplete"
    }


@pytest.mark.parametrize("supply_summary", [True, False])
def test_exact_decisions_never_walk_patch_history(
    cfg: paths.HarnessPaths, tmp_path: Path, supply_summary: bool
) -> None:
    from harness_core import work_scope
    from harness_core.errors import HarnessError

    repo = init(tmp_path / "repo")
    topic = tmp_path / "linked"
    git(repo, "worktree", "add", "-qb", "topic", str(topic))
    commit(topic, "new", "feature")
    git(repo, "branch", "old", "topic")
    old = git(repo, "rev-parse", "HEAD")
    new = git(repo, "commit-tree", "HEAD^{tree}", "-p", old, "-m", "advance")
    git(repo, "update-ref", LINE, new)
    if supply_summary:
        _, view = radar.build_brief(cfg, repo)
        with patch.object(parity, "leftovers_snapshot", return_value=view["leftovers"]):
            with pytest.raises(HarnessError, match="parity_topic_evidence_required"):
                land.fast_forward(cfg, repo)
            with pytest.raises(HarnessError, match="parity_topic_evidence_required"):
                land.land_branch(cfg, repo, ACTOR, "topic", apply=True)
            with pytest.raises(HarnessError, match="parity_topic_evidence_required"):
                work_scope.close_projection(cfg, repo, {"files": ["a"]})
        assert git(repo, "rev-parse", "HEAD") == old and topic.exists()
        return
    with patch.object(
        parity, "patch_matches", side_effect=AssertionError("unexpected patch walk")
    ):
        assert land.fast_forward(cfg, repo)["ok"]
        assert git(repo, "rev-parse", "HEAD") == new
        assert work_scope.close_projection(cfg, repo, {"files": ["a"]})["ok"]
        report = land.land_branch(cfg, repo, ACTOR, "topic", apply=True)
        assert report["ok"], report
    assert not topic.exists() and git(repo, "branch", "--list", "old")


def test_ancestry_preserves_retirement_facts(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    from harness_core import handoff

    ws = tmp_path / "group"
    task = cfg.home / ".t3/worktrees/project/t3-session"
    task.mkdir(parents=True)
    for name in ("api", "web"):
        repo = init(ws / name)
        git(repo, "worktree", "add", "-qb", "t3/topic", str(task / name))
        commit(task / name, "feature", name)
    api = ws / "api"
    git(api, "branch", "integrated")
    missing = tmp_path / "missing"
    git(api, "worktree", "add", "-qb", "prunable", str(missing))
    missing.rename(tmp_path / "parked")
    commit(api, "line", "advance")
    git(api, "cherry-pick", "t3/topic")
    head = git(api, "rev-parse", "HEAD")
    git(api, "update-ref", LINE, head)
    full = parity.leftovers_snapshot(cfg, ws, now=100)
    with patch.object(
        parity, "patch_matches", side_effect=AssertionError("unexpected patch walk")
    ):
        exact = parity.leftovers_snapshot(cfg, ws, now=100, topics="ancestry")
    assert exact["complete"] and exact["topic_comparison"] == "ancestry"
    assert full["complete"] and full["topic_comparison"] == "requested"
    # Normalize only the advisory labels. Compare all remaining evidence.
    expected = copy.deepcopy(full)
    expected["topic_comparison"] = "ancestry"
    api_state = next(r for r in expected["repos"] if r["repo"] == "api")
    assert any(
        b["name"] == "integrated" and b["safe_to_remove"] for b in api_state["branches"]
    )
    assert any(w["merge_kind"] == "prunable" for w in api_state["worktrees"])
    for collection in ("branches", "worktrees"):
        picked = next(b for b in api_state[collection] if b["branch"] == "t3/topic")
        assert picked["merge_kind"] == "advisory_patch_equivalent"
        picked["merge_kind"] = "unmerged"
        if collection == "worktrees":
            picked["reason"] = "unmerged"
    assert exact == expected

    general = gc.cleanup_worktrees_and_branches(
        ws, config=cfg, snapshot=exact, apply=True
    )
    assert not general["removed_worktrees"] and not general["deleted_branches"]
    assert general["skipped_branches"] and general["skipped_worktrees"]
    state = dict(
        thread_id="writer",
        unavailable=[],
        threads=[],
        locks=[],
        migrations=[],
        work=[],
        parity=exact,
    )
    assert "parity_unknown" not in {
        r["code"] for r in handoff.safe_point(state)["reasons"]
    }
    for evidence in (full, exact):
        plan = gc.cleanup_worktrees_and_branches(
            ws,
            config=cfg,
            snapshot=evidence,
            only_repo=api,
            only_worktree=task / "api",
            only_branch="t3/topic",
            landed_branch_oid=git(api, "rev-parse", "t3/topic"),
            landed_head_oid=head,
        )
        assert [r["repo"] for r in plan["pending_siblings"]] == ["web"]


def moving_ref(repo: Path, name: str, tip: str, *, every: bool = False) -> Any:
    """Change one input after the first bulk read, before the second."""
    original = getattr(parity, "_refs")
    reads = 0

    def change(root: Path, *more: Any) -> bytes:
        nonlocal reads
        data = original(root, *more)
        if root == repo:
            reads += 1
            if reads == 1 or (every and reads % 2):
                suffix = str(reads) if every else ""
                git(repo, "update-ref", name + suffix, tip)
        return data

    return patch.object(parity, "_refs", change)


@pytest.mark.parametrize(
    ("source", "into"),
    [
        ("heads/topic", ""),
        ("remotes/origin/topic", ""),
        ("v1", ""),
        ("origin", ""),
        ("topic", "heads/target"),
    ],
)
def test_git_shorthand_keeps_the_complete_recheck(
    cfg: paths.HarnessPaths, tmp_path: Path, source: str, into: str
) -> None:
    repo = init(tmp_path / "repo")
    git(repo, "branch", "topic")
    git(repo, "branch", "target")
    git(repo, "update-ref", "refs/remotes/origin/topic", "HEAD")
    git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/topic")
    git(repo, "tag", "v1")
    assert git(repo, "rev-parse", "--verify", (into or source) + "^{commit}") == git(
        repo, "rev-parse", "HEAD"
    )
    with moving_ref(repo, "refs/heads/peer", "HEAD"):
        result = parity.unit_snapshot(
            cfg, repo, unit=parity.UnitRefs(source=source, into=into)
        )
    assert "ref_scope" not in result["repos"][0]
    assert not result["complete"]


def test_cleanup_scan_names_moved_registration_once(
    cfg: paths.HarnessPaths, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = init(tmp_path / "repo")
    wt = tmp_path / "linked"
    git(repo, "worktree", "add", "-qb", "topic", str(wt))
    tip = commit(wt, "file", "feature")
    cleanup = gc.cleanup_worktrees_and_branches
    registrations = parity.worktrees

    def retire(*args: Any, **kwargs: Any) -> Any:
        def lock(path: Path) -> list[dict[str, str]]:
            current = registrations(path)
            if not any("locked" in t for t in current):
                git(path, "worktree", "lock", str(wt))
            return current

        with patch.object(parity, "worktrees", lock):
            return cleanup(*args, **kwargs)

    with patch.object(gc, "cleanup_worktrees_and_branches", retire):
        assert (
            harness_cli.main(["land", "topic", "--workspace", str(repo), "--apply"])
            == 3
        )
    output = capsys.readouterr().out
    assert git(repo, "rev-parse", "HEAD") == tip and wt.exists()
    assert output.count("refs/heads/topic") == 1 and str(wt) in output
    assert output.count("harness radar --check --workspace") == 1
    assert output.count("Retained") <= 1
    # Somebody is at work in there right now, so it is not the time to remove it.
    assert "worktree remove" not in output
    git(repo, "worktree", "unlock", str(wt))
    assert harness_cli.main(["land", "topic", "--workspace", str(repo), "--apply"]) == 0
    output = capsys.readouterr().out
    assert wt.exists() and f"worktree remove {wt} && " in output


def test_preview_refuses_stale_inputs_without_duplicate_name(
    cfg: paths.HarnessPaths, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = init(tmp_path / "preview")
    git(repo, "branch", "topic")
    other = git(repo, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "another")
    with moving_ref(repo, "refs/heads/topic", other):
        assert harness_cli.main(["land", "topic", "--workspace", str(repo)]) == 3
    output = capsys.readouterr().out
    assert output.startswith("preview BLOCKED parity_changed_during_scan")
    assert "refs/heads/topic" in output and "harness radar --check" in output


@pytest.mark.parametrize("by_path", [False, True])
def test_final_scan_keeps_the_retired_source_binding(
    cfg: paths.HarnessPaths,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    by_path: bool,
) -> None:
    repo = init(tmp_path / "repo")
    old = git(repo, "rev-parse", "HEAD")
    wt = tmp_path / "linked"
    git(repo, "worktree", "add", "-qb", "topic", str(wt))
    tip = commit(wt, "file", "feature")
    with moving_ref(repo, "refs/heads/peer", old, every=True):
        status = harness_cli.main(
            [
                "land",
                str(wt) if by_path else "topic",
                "--apply",
                "--workspace",
                str(repo),
            ]
        )
    out = capsys.readouterr().out
    assert git(repo, "rev-parse", "HEAD") == tip
    assert not wt.exists() and not git(repo, "branch", "--list", "topic")
    assert status == 0 and "APPLIED_PUSH_REQUIRED" in out and "BLOCKED" not in out, out


def test_unit_decisions_ignore_busy_peer_refs(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    from harness_core import work_scope

    repo = init(tmp_path / "repo")
    old = git(repo, "rev-parse", "HEAD")
    new = git(repo, "commit-tree", "HEAD^{tree}", "-p", old, "-m", "advance")
    git(repo, "update-ref", LINE, new)
    wt = tmp_path / "topic"
    git(repo, "worktree", "add", "-qb", "topic", str(wt))
    commit(wt, "topic", "feature")
    with moving_ref(repo, "refs/heads/peer", old, every=True):
        assert land.fast_forward(cfg, repo)["ok"]
        assert work_scope.close_projection(cfg, repo, {"files": ["a"]})["ok"]
        assert not snapshot(cfg, repo)["complete"]
        result = land.land_branch(cfg, repo, ACTOR, str(wt), apply=True)
        assert result["ok"] and not wt.exists(), result
    assert (repo / "topic").read_text() == "feature\n"
    with moving_ref(repo, "refs/heads/peer1", new):
        assert parity.unit_snapshot(cfg, repo)["complete"]


@pytest.mark.parametrize(
    "event",
    ["source", "removed", "occupied", "root", "line", "preferred", "into", "ambiguous"],
)
def test_unit_recheck_reports_affected_names(
    cfg: paths.HarnessPaths, tmp_path: Path, event: str
) -> None:
    repo = init(tmp_path / "repo")
    root = git(repo, "rev-parse", "HEAD")
    tip = git(repo, "commit-tree", "HEAD^{tree}", "-p", root, "-m", "topic")
    git(repo, "branch", "topic", tip)
    ref = {
        "source": "refs/heads/topic",
        "removed": "refs/heads/topic",
        "occupied": "refs/heads/topic",
        "root": "refs/heads/main",
        "line": LINE,
        "preferred": "refs/remotes/origin/qa",
        "into": "refs/heads/target",
        "ambiguous": "refs/heads/unused",
    }[event]
    # Move after both initial reads so an arriving checkout is genuinely new.
    original = parity.worktrees
    first = True

    def move(path: Path) -> list[dict[str, str]]:
        nonlocal first
        data = original(path)
        if first:
            first = False
            if event == "occupied":
                git(repo, "worktree", "add", "-q", str(tmp_path / "new"), "topic")
            elif event == "removed":
                git(repo, "update-ref", "-d", ref, tip)
            else:
                git(repo, "update-ref", ref, root if event == "source" else tip)
        return data

    with patch.object(parity, "worktrees", move):
        result = land.land_branch(
            cfg,
            repo,
            ACTOR,
            "topic~0" if event == "ambiguous" else "topic",
            into_ref="target" if event == "into" else "",
            apply=True,
        )
    assert not result["ok"] and not result["applied"]
    assert ref in str(result["reasons"]) and "harness radar --check" in str(
        result["reasons"]
    ), result


def test_close_rechecks_absent_refs_and_every_member(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    from harness_core import work_scope

    ws = tmp_path / "group"
    api, web = (init(ws / name) for name in ("api", "web"))
    for repo in (api, web):
        for name in ("feature", "other"):
            item = {
                "files": ["api/a", "web/a"],
                "scope": {
                    key: [
                        {
                            "checkout": str(tmp_path / "task" / key),
                            "branch": branch,
                            "commit": "",
                        }
                        for branch in ("feature", "other")
                    ]
                    for key in ("api", "web")
                },
            }
            ref = "refs/heads/" + name
            with moving_ref(repo, ref, "HEAD"):
                status = work_scope.close_projection(cfg, ws, item)
            assert any(
                i["code"] == "parity_changed_during_scan" and ref in i["paths"]
                for i in status["issues"]
            ), status
            git(repo, "update-ref", "-d", ref)
    for ref in ("refs/heads/legacy", "refs/stash"):
        with moving_ref(api, ref, "HEAD"):
            status = work_scope.close_projection(
                cfg, api, {"files": ["a"], "checkout": "linked", "branch": "legacy"}
            )
        assert any(
            i["code"] == "parity_changed_during_scan" and ref in i["paths"]
            for i in status["issues"]
        ), status


def test_scoped_recheck_cannot_authorize_workspace(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    from harness_core import handoff
    from harness_core.errors import HarnessError

    repo = init(tmp_path / "repo")
    inventory = parity.unit_snapshot(cfg, repo)
    assert inventory["ready"] and inventory["complete"]
    for apply in (False, True):
        with pytest.raises(HarnessError, match="parity_workspace_evidence_required"):
            gc.cleanup_worktrees_and_branches(
                repo, config=cfg, snapshot=inventory, apply=apply
            )
    with patch.object(parity, "leftovers_snapshot", return_value=inventory):
        with pytest.raises(HarnessError, match="parity_workspace_evidence_required"):
            onboarding.workspace_checks(repo, cfg)
        with pytest.raises(HarnessError, match="parity_workspace_evidence_required"):
            gc.run_gc(cfg, repo, check_parity=True)
        assert harness_cli.main(["radar", "--check", "--workspace", str(repo)]) != 0
    state = dict(
        thread_id="writer",
        unavailable=[],
        threads=[],
        locks=[],
        migrations=[],
        work=[],
        parity=inventory,
    )
    with pytest.raises(HarnessError, match="parity_workspace_evidence_required"):
        handoff.safe_point(state)


def test_recheck_cost_depends_on_reads_not_refs(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    repo = init(tmp_path / "repo")
    radar.configure(cfg, repo, enabled=True)
    tip = git(repo, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "other")
    counts: list[tuple[int, int]] = []
    calls: list[str] = []
    connect = sqlite3.connect

    def trace(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        db = connect(*args, **kwargs)
        db.set_trace_callback(calls.append)
        return db

    for n in (1, 1000):
        git(
            repo,
            "update-ref",
            "--stdin",
            data="".join(f"update refs/heads/more-{i} HEAD\n" for i in range(n)),
        )
        calls.clear()
        with (
            patch("sqlite3.connect", side_effect=trace),
            patch("subprocess.Popen", wraps=subprocess.Popen) as proc,
            moving_ref(repo, "refs/heads/more-0", tip),
        ):
            scan = parity.unit_snapshot(cfg, repo)
        counts.append((proc.call_count - 1, len(calls)))
        assert scan["complete"] and LINE in scan["repos"][0]["ref_scope"]["refs"]
    print("unit recheck at 1 and 1000 refs (Git, SQL)", counts)
    assert min(counts[0]) > 0
    assert counts[0] == counts[1]


def test_distinct_patch_comparisons_are_batched(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    repo = init(tmp_path / "repo")
    start = git(repo, "rev-parse", "HEAD")
    commit(repo, "file-0", "change")
    git(repo, "update-ref", LINE, "HEAD")
    counts: list[int] = []
    for first, end in [(0, 1), (1, 250)]:
        add_topics(repo, start, first, end)
        with patch("subprocess.Popen", wraps=subprocess.Popen) as proc:
            inventory = snapshot(cfg, repo)
        counts.append(proc.call_count)
        assert inventory["complete"]
        topics = {
            b["branch"]: b["merge_kind"]
            for b in inventory["repos"][0]["branches"]
            if b["branch"].startswith("topic-")
        }
        assert len(topics) == end
        assert topics["topic-0"] == "advisory_patch_equivalent"
        assert sum(kind == "unmerged" for kind in topics.values()) == end - 1
    print("patches at 1 vs 250 distinct tips", counts)
    assert counts[0] == counts[1]


def test_cleanup_directory_policy_is_literal(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    repo = init(tmp_path / "repo")
    (repo / ".git/info/exclude").write_text(".venv\nother\nnode_modules\n")
    (repo / ".venv").mkdir()
    (repo / ".venv/test").write_text("rebuild")
    (repo / "other").write_text("keep")
    (repo / "node_modules").symlink_to(tmp_path)
    generated, held = parity.cleanup_contents(repo, parity.DEFAULT_REGENERABLE_DIRS)
    assert generated == [".venv"] and set(held) == {"node_modules", "other"}
    path = repo / ".harness.toml"
    for entry in (
        "regenerable_dirs=['..']",
        "regenerable_dirs=['*']",
        "regenerable_dirs=['build/temp']",
        "display_limit=false",
        "display_limit=-1",
    ):
        path.write_text("[parity]\n" + entry)
        assert not snapshot(cfg, repo)["complete"]


@pytest.mark.parametrize("overlap", [True, False])
def test_fast_forward_respects_claimed_edits(
    cfg: paths.HarnessPaths, tmp_path: Path, overlap: bool
) -> None:
    repo = init(tmp_path / "repo")
    old = git(repo, "rev-parse", "HEAD")
    source = tmp_path / "upstream"
    git(repo, "worktree", "add", "-qb", "next", str(source))
    new = commit(source, "a" if overlap else "b", "published")
    git(repo, "update-ref", LINE, new)
    (repo / "a").write_text("active draft")
    radar.claim_paths(cfg, repo, ACTOR, ["a"])
    report = land.fast_forward(cfg, repo)
    assert report["ok"] is not overlap, report
    assert (repo / "a").read_text() == "active draft"
    if overlap:
        assert (
            "writer" in report["apply_error"] and git(repo, "rev-parse", "HEAD") == old
        )
    else:
        assert (
            git(repo, "rev-parse", "HEAD") == new
            and (repo / "b").read_text() == "published\n"
        )


@pytest.mark.parametrize("operation", ["snapshot", "gc", "land"])
def test_broken_policy_blocks_mutation(
    cfg: paths.HarnessPaths, tmp_path: Path, operation: str
) -> None:
    repo = init(tmp_path / "repo")
    old = commit(repo, ".harness.toml", "[broken")
    git(repo, "update-ref", LINE, old)
    git(repo, "branch", "merged")
    git(repo, "switch", "-qc", "feature")
    commit(repo, "change", "next")
    git(repo, "switch", "-q", "main")
    if operation == "snapshot":
        result = snapshot(cfg, repo)
        assert not result["complete"] and not result["ready"]
        assert any(i["code"] == "workspace_policy_parse" for i in result["issues"])
    elif operation == "gc":
        code = harness_cli.main(
            ["gc", "--workspace", str(repo), "--branches", "--worktrees", "--fix"]
        )
        assert git(repo, "branch", "--list", "merged")
        assert code != 0
    else:
        result = land.land_branch(cfg, repo, ACTOR, "feature", apply=True)
        assert result["verdict"] == "BLOCKED" and not result["applied"]
        assert "workspace_policy_parse" in str(result)
        assert git(repo, "rev-parse", "HEAD") == old


def test_overlap_refuses_before_catching_up(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    repo = init(tmp_path / "repo")
    old = git(repo, "rev-parse", "HEAD")
    upstream = tmp_path / "upstream"
    git(repo, "worktree", "add", "-qb", "upstream", str(upstream))
    remote = commit(upstream, "new", "upstream")
    git(repo, "update-ref", LINE, remote)
    topic = tmp_path / "feature"
    git(repo, "worktree", "add", "-qb", "feature", str(topic))
    commit(topic, "a", "candidate")
    (repo / "a").write_text("peer edit")
    result = land.land_branch(cfg, repo, ACTOR, "feature", apply=True)
    assert not result["ok"] and "overlap" in result["apply_error"]
    assert git(repo, "rev-parse", "HEAD") == old
    assert (repo / "a").read_text() == "peer edit"
    assert not (repo / "new").exists()


@pytest.mark.parametrize("ff", [False, True])
def test_untracked_becoming_ignored_keeps_peer_bytes(
    cfg: paths.HarnessPaths, tmp_path: Path, ff: bool
) -> None:
    repo = init(tmp_path / "repo")
    topic = tmp_path / "feature"
    git(repo, "worktree", "add", "-qb", "topic", str(topic))
    head = commit(topic, ".gitignore", "notes.txt")
    (repo / "notes.txt").write_text("peer note")
    if ff:
        git(repo, "update-ref", LINE, head)
        report = land.fast_forward(cfg, repo)
    else:
        report = land.land_branch(cfg, repo, ACTOR, "topic", apply=True)
    assert report["ok"], report
    assert (repo / "notes.txt").read_text() == "peer note"
    assert git(repo, "status", "--short", "--ignored") == "!! notes.txt"


def test_same_status_peer_change_is_reported(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    repo = init(tmp_path / "repo")
    topic = tmp_path / "feature"
    git(repo, "worktree", "add", "-qb", "topic", str(topic))
    head = commit(topic, "b", "feature")
    git(repo, "update-ref", LINE, head)
    (repo / "a").write_text("first")
    run = land._run_git  # pyright: ignore[reportPrivateUsage]

    def mutate(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        response = run(*args, **kwargs)
        if args[1][0] == "merge":
            (repo / "a").write_text("other")
        return response

    with patch.object(land, "_run_git", side_effect=mutate):
        result = land.fast_forward(cfg, repo)
    assert not result["ok"] and "changed" in str(result["reasons"])
    assert (repo / "a").read_text() == "other"


def _component(repo: Path) -> str:
    """Give the root a submodule at `libs/comp`. Returns the submodule's next commit."""
    comp = init(repo.parent / "comp")
    git(
        repo,
        *("-c", "protocol.file.allow=always", "submodule", "--quiet", "add"),
        *(str(comp), "libs/comp"),
    )
    git(repo, "commit", "-qm", "component")
    following = commit(comp, "a", "next version")
    git(repo / "libs/comp", "fetch", "-q", str(comp), "main:refs/remotes/origin/main")
    return following


def _move_component(checkout: Path, to: str) -> None:
    git(checkout, "update-index", "--cacheinfo", f"160000,{to},libs/comp")
    git(checkout, "commit", "-qm", "component")


def _hook(repo: Path, does: str) -> None:
    hook = repo / ".git/hooks/post-merge"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\n" + does + "\n")
    hook.chmod(0o755)


@contextmanager
def _once_moved(happens: Callable[[], object], *, seconds: int = 60) -> Generator[None]:
    """Something else happens in the root as soon as Git has moved it."""
    run = land._run_git  # pyright: ignore[reportPrivateUsage]

    def merged(
        repo: Path, args: list[str], *, timeout: int = 15
    ) -> subprocess.CompletedProcess[str]:
        if args[0] != "merge":
            return run(repo, args, timeout=timeout)
        assert timeout == 60
        done = run(repo, args, timeout=seconds)
        happens()
        return done

    with patch.object(land, "_run_git", merged):
        yield


def _again(cfg: paths.HarnessPaths, repo: Path) -> None:
    """A second try applies nothing, and finishes what the first one left."""
    head = git(repo, "rev-parse", "HEAD")
    if (repo / ".gitmodules").exists() and git(
        repo, "diff-files", "--raw", "--ignore-submodules=dirty"
    ):
        waits = land.land_branch(cfg, repo, ACTOR, "topic", apply=True)
        assert not waits["ok"] and "submodule update" in waits["apply_error"], waits
        git(repo, "submodule", "update", "-q", "--recursive")
    again = land.land_branch(cfg, repo, ACTOR, "topic", apply=True)
    assert again["verdict"] == "ALREADY_APPLIED" and again["ok"], again
    assert not again["applied"] and git(repo, "rev-parse", "HEAD") == head
    # It removes nothing, and says what is still there.
    assert git(repo, "branch", "--list", "topic")
    assert [x for x in again["warnings"] if x.startswith("Still here: the checkout")]


# What else can be different in the root once its commit is there, and what is said of it.
BESIDE = {
    "a submodule moves": "The commit names another version of the submodule"
    " 'libs/comp', and a landing leaves its files as they are."
    " Run `git -C {repo} submodule update --no-fetch --recursive -- libs/comp`.",
    "a submodule goes": "The commit removes the submodule 'libs/comp', and Git keeps"
    " its folder. Delete the folder when nothing in it is needed.",
    "a submodule is edited": "A Git hook or somebody else changed 'libs/comp' in the"
    " root meanwhile. Inspect with checkout-audit.",
    "a hook writes": "A Git hook or somebody else changed 'built' in the root"
    " meanwhile. Inspect with checkout-audit.",
    "a hook commits": "The root has moved on to {head}, which holds it.",
    "a hook does not end": "Git was stopped after 60 seconds. A Git hook may still be"
    " running.",
    "the line moves": LINE + " moved during the fast-forward.",
    "Git fails": "The root could not be checked afterwards (leak_git_failed). Inspect"
    " with checkout-audit.",
}


@pytest.mark.parametrize("case", BESIDE)
def test_a_landing_that_moved_the_root_is_applied_whatever_else_changed(
    cfg: paths.HarnessPaths, tmp_path: Path, case: str
) -> None:
    repo = init(tmp_path / "repo")
    following = _component(repo) if "submodule" in case else ""
    folder = "alembic/versions"
    (repo / folder).mkdir(parents=True)
    commit(repo, f"{folder}/0001.py", "revision='0001'\ndown_revision=None")
    git(repo, "update-ref", LINE, "HEAD")
    slot = locks.allocate_migration(cfg, repo, ACTOR)["revision"]
    topic = tmp_path / "feature"
    git(repo, "worktree", "add", "-qb", "topic", str(topic))
    commit(topic, f"{folder}/{slot}.py", f"revision='{slot}'\ndown_revision='0001'")
    if case == "a submodule moves":
        _move_component(topic, following)
    elif case == "a submodule goes":
        git(topic, "rm", "-q", "--cached", "libs/comp", ".gitmodules")
        git(topic, "commit", "-qm", "no component")
        (topic / ".gitmodules").unlink()
    # The root went on by itself, so the landing makes commits of its own.
    before = commit(repo, "other", "local")
    failing = [False]
    idle = parity.checkout_idle

    def checked(root: Path) -> bool:
        if failing[0]:
            failing[0] = False
            raise LeakError("leak_git_failed", rule="G.2")
        return idle(root)

    happens: dict[str, Callable[[], object]] = {
        "a submodule is edited": lambda: (repo / "libs/comp/a").write_text("draft"),
        "the line moves": lambda: git(repo, "update-ref", LINE, "HEAD~1"),
        "Git fails": lambda: failing.__setitem__(0, True),
    }
    if case.startswith("a hook"):
        _hook(
            repo,
            {
                "a hook writes": "echo built > built",
                "a hook commits": "git commit -q --allow-empty -m 'by a hook'",
                "a hook does not end": "exec sleep 3",
            }[case],
        )
    with (
        patch.object(parity, "checkout_idle", checked),
        _once_moved(
            happens.get(case, lambda: None),
            seconds=1 if case == "a hook does not end" else 60,
        ),
    ):
        result = land.land_branch(cfg, repo, ACTOR, "topic", apply=True)
    landed, head = result["landed_sha"], git(repo, "rev-parse", "HEAD")
    assert result["applied"] and not result["ok"], result
    assert landed != before and git(repo, "merge-base", landed, head) == landed
    assert result["apply_error"] == (
        f"Applied locally. {BESIDE[case].format(repo=repo, head=head[:12])}"
        " The source was not removed. Then run the same landing again."
    )
    assert result["verdict"] == "APPLIED_INCOMPLETE"
    assert topic.is_dir() and git(repo, "branch", "--list", "topic")
    # The migration is on the root, so its number is taken.
    assert not locks.list_migrations(cfg, repo)
    _again(cfg, repo)


def test_a_landing_that_cannot_be_recorded_leaves_the_root_alone(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    repo = init(tmp_path / "repo")
    before = git(repo, "rev-parse", "HEAD")
    git(repo, "worktree", "add", "-qb", "topic", str(tmp_path / "feature"))
    commit(tmp_path / "feature", "b", "feature")
    locked = sqlite3.OperationalError("locked")
    with patch.object(landings, "remember", side_effect=locked):
        report = land.land_branch(cfg, repo, ACTOR, "topic", apply=True)
    assert (report["verdict"], report["applied"]) == ("BLOCKED", False)
    assert "OperationalError" in report["apply_error"]
    assert git(repo, "rev-parse", "HEAD") == before
    assert land.land_branch(cfg, repo, ACTOR, "topic", apply=True)["ok"]


@pytest.mark.parametrize("step", ["slots", "first look", "cleanup"])
def test_a_step_that_fails_after_the_commit_does_not_hide_it(
    cfg: paths.HarnessPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    step: str,
) -> None:
    repo = init(tmp_path / "repo")
    git(repo, "worktree", "add", "-qb", "topic", str(tmp_path / "feature"))
    tip = commit(tmp_path / "feature", "b", "feature")
    owner, name = {
        "slots": (locks, "close_migration_slots"),
        "first look": (land, "_state"),
        "cleanup": (gc, "cleanup_worktrees_and_branches"),
    }[step]
    real = getattr(owner, name)

    def fails(*args: Any, **kwargs: Any) -> Any:
        if git(repo, "rev-parse", "HEAD") != tip:
            return real(*args, **kwargs)
        raise sqlite3.OperationalError("locked by another-agents-draft")

    monkeypatch.chdir(repo)
    typed = ["land", "topic", "--apply", "--workspace", str(repo)]
    with patch.object(owner, name, fails):
        assert harness_cli.main(typed) == 3
    said = capsys.readouterr()
    assert said.out.splitlines()[0] == (
        f"APPLIED, do not re-apply: commit {tip} is on the root checkout of repo."
    )
    assert (
        "[apply-error] Applied locally. The landing stopped after that"
        " (OperationalError). Inspect with checkout-audit."
    ) in said.out
    assert "another-agents-draft" not in said.out + said.err
    assert git(repo, "rev-parse", "HEAD") == tip
    _again(cfg, repo)


def test_a_landing_that_moved_a_submodule_prints_the_commands_that_finish_it(
    cfg: paths.HarnessPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = init(tmp_path / "repo")
    following = _component(repo)
    git(repo, "update-ref", LINE, "HEAD")
    git(repo, "worktree", "add", "-qb", "topic", str(tmp_path / "feature"))
    _move_component(tmp_path / "feature", following)
    item = work.start_work(
        cfg, repo, ACTOR, title="Move", offline=True, raw_files=["libs/comp"]
    )["item"]["id"]
    monkeypatch.chdir(repo)
    where = ["--workspace", str(repo)]
    capsys.readouterr()
    assert (
        harness_cli.main(["land", "topic", "--apply", "--keep", "--work", item, *where])
        == 3
    )
    head = git(repo, "rev-parse", "HEAD")
    first, second, close, *_ = capsys.readouterr().out.splitlines()
    assert first == (
        f"APPLIED, do not re-apply: commit {head} is on the root checkout of repo."
    )
    assert second.startswith(
        f"Work {item} is still open: the landing is not finished. Applied locally."
    )
    # Both commands, run as printed. The line moves as a push would move it.
    update = shlex.split(second.split("`")[1])
    subprocess.run(update, check=True, capture_output=True, timeout=8)
    assert git(repo / "libs/comp", "rev-parse", "HEAD") == following
    assert not git(repo, "status", "--porcelain")
    git(repo, "update-ref", LINE, "HEAD")
    assert harness_cli.main(shlex.split(close.split("`")[1])[1:]) == 0
    status = work.get_contract_spec(cfg, repo, ACTOR, work_id=item)["item"]["status"]
    assert status == "landed"


@pytest.mark.parametrize("how", ["source", "ff-only", "source on the line"])
@pytest.mark.parametrize("moved", [True, False], ids=["moved", "refused"])
def test_a_landing_that_cannot_see_the_root_says_that_it_does_not_know(
    cfg: paths.HarnessPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    how: str,
    moved: bool,
) -> None:
    repo = init(tmp_path / "repo")
    folder = "alembic/versions"
    (repo / folder).mkdir(parents=True)
    commit(repo, f"{folder}/0001.py", "revision='0001'\ndown_revision=None")
    git(repo, "update-ref", LINE, "HEAD")
    slot = locks.allocate_migration(cfg, repo, ACTOR)["revision"]
    topic = tmp_path / "feature"
    git(repo, "worktree", "add", "-qb", "topic", str(topic))
    tip = commit(
        topic, f"{folder}/{slot}.py", f"revision='{slot}'\ndown_revision='0001'"
    )
    if how != "source":
        git(repo, "update-ref", LINE, tip)
    # HEAD names a branch without a commit, whatever became of the root's own branch.
    away = "git symbolic-ref HEAD refs/heads/fresh"
    hooks = repo / ".git/hooks"
    hooks.mkdir(exist_ok=True)
    run = land._run_git  # pyright: ignore[reportPrivateUsage]

    def refused(
        where: Path, args: list[str], *, timeout: int = 15
    ) -> subprocess.CompletedProcess[str]:
        if args[0] == "merge":
            subprocess.run(["sh", "-c", away], cwd=repo, check=True, timeout=8)
            return subprocess.CompletedProcess(args, 1, "", "")
        return run(where, args, timeout=timeout)

    if moved:
        _hook(repo, away)
    monkeypatch.chdir(repo)
    typed = ["land", "--ff-only"] if how == "ff-only" else ["land", "topic"]
    typed += ["--apply", "--workspace", str(repo)]
    asked = ["--work", "LOCAL-mine"] if how == "source" else []
    if asked:
        work.start_work(cfg, repo, ACTOR, title="Mine", offline=True, raw_files=["a"])
        with work.open_db(cfg, repo, write=True) as db:
            db.execute("UPDATE work_items SET id='LOCAL-mine'")
    capsys.readouterr()
    with patch.object(land, "_run_git", run if moved else refused):
        assert harness_cli.main([*typed, *asked]) == 3
    said = capsys.readouterr().out
    look = f"git -C {repo} branch --contains {tip}"
    told = (
        f"The root may have moved to commit {tip}, and Git could not say. `{look}` shows"
        " whether main holds it: if it is listed, do not apply it again. HEAD of the root"
        " can stand somewhere else, and then has to be put back first:"
        f" `git -C {repo} status` shows where."
    )
    if how == "source":
        told += (
            " The source and its migration numbers are as they were. No work item was"
            " closed."
        )
    assert said == f"repo APPLY_UNKNOWN {told}\n"
    # The first command is about main alone, and answers while HEAD names nothing. The
    # second says that HEAD is not on main any more.
    assert "On branch fresh" in git(repo, "status")
    listed = (
        git(repo, *shlex.split(look)[3:]).replace("+", " ").replace("*", " ").split()
    )
    assert ("main" in listed) == moved
    # Nothing that rests on the answer was done.
    assert topic.is_dir() and git(repo, "branch", "--list", "topic")
    assert [m["revision"] for m in locks.list_migrations(cfg, repo)] == [slot]
    if how == "source":
        # With the root in place again, the same landing knows.
        git(repo, "symbolic-ref", "HEAD", "refs/heads/main")
        again = land.land_branch(cfg, repo, ACTOR, "topic", apply=True, cleanup=False)
        assert (again["verdict"] == "ALREADY_APPLIED") == moved, again
        assert again["applied"] is not moved and git(repo, "rev-parse", "HEAD") == tip


@pytest.mark.parametrize("fails", ["the read", "the ancestry"])
def test_git_is_asked_twice_before_a_landing_says_it_does_not_know(
    cfg: paths.HarnessPaths, tmp_path: Path, fails: str
) -> None:
    repo = init(tmp_path / "repo")
    git(repo, "worktree", "add", "-qb", "topic", str(tmp_path / "feature"))
    tip = commit(tmp_path / "feature", "b", "feature")
    run, read = land._run_git, parity.read  # pyright: ignore[reportPrivateUsage]
    merged: list[bool] = []

    def merge(
        where: Path, args: list[str], *, timeout: int = 15
    ) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["merge-base", "--is-ancestor"] and fails == "the ancestry":
            if merged and merged.pop():
                return subprocess.CompletedProcess(args, 128, "", "")
        done = run(where, args, timeout=timeout)
        if args[0] == "merge":
            if fails == "the ancestry":
                git(repo, "commit", "-q", "--allow-empty", "-m", "somebody's")
            merged.append(True)
            raise subprocess.TimeoutExpired("git", timeout)
        return done

    def once(where: Path, *args: str, **more: Any) -> bytes:
        if args[0] == "rev-parse" and fails == "the read" and merged:
            merged.pop()
            raise LeakError("leak_git_failed", rule="G.2")
        return read(where, *args, **more)

    with patch.object(land, "_run_git", merge), patch.object(parity, "read", once):
        report = land.land_branch(cfg, repo, ACTOR, "topic", apply=True)
    assert not merged and report["applied"] is True, report
    assert report["landed_sha"] == tip
    assert "Git was stopped after 60 seconds." in report["apply_error"]
    assert git(repo, "merge-base", tip, "HEAD") == tip


@pytest.mark.parametrize("how", ["ff-only", "source on the line"])
def test_a_root_that_caught_up_says_so_whatever_else_changed(
    cfg: paths.HarnessPaths, tmp_path: Path, how: str
) -> None:
    repo = init(tmp_path / "repo")
    git(repo, "worktree", "add", "-qb", "topic", str(tmp_path / "feature"))
    tip = commit(tmp_path / "feature", "b", "published")
    git(repo, "update-ref", LINE, tip)
    _hook(repo, "echo built > built")
    remark = (
        "A Git hook or somebody else changed 'built' in the root meanwhile. Inspect"
        " with checkout-audit."
    )
    if how == "ff-only":
        report = land.fast_forward(cfg, repo)
        assert (report["verdict"], report["apply_error"]) == ("FAST_FORWARDED", remark)
    else:
        report = land.land_branch(cfg, repo, ACTOR, "topic", apply=True)
        assert report["apply_error"] == (
            f"The root caught up with its cached line. {remark}"
        )
        assert report["verdict"] == "BLOCKED"
    assert not report["ok"] and not report["applied"], report
    assert git(repo, "rev-parse", "HEAD") == tip
    # What the hook wrote is an edit like any other the next time.
    assert land.fast_forward(cfg, repo)["verdict"] == "UP_TO_DATE"


def test_a_root_ahead_of_its_line_is_not_said_to_have_changed(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    repo = init(tmp_path / "repo")
    head = commit(repo, "b", "local")
    git(repo, "branch", "topic")
    report = land.land_branch(cfg, repo, ACTOR, "topic", apply=True)
    assert (report["verdict"], report["apply_error"]) == ("UP_TO_DATE", ""), report
    assert report["ok"] and git(repo, "rev-parse", "HEAD") == head


def test_a_fast_forward_that_was_undone_is_not_applied(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    repo = init(tmp_path / "repo")
    before = git(repo, "rev-parse", "HEAD")
    git(repo, "worktree", "add", "-qb", "topic", str(tmp_path / "feature"))
    commit(tmp_path / "feature", "b", "feature")
    with _once_moved(lambda: git(repo, "reset", "-q", "--hard", before)):
        report = land.land_branch(cfg, repo, ACTOR, "topic", apply=True)
    assert (report["verdict"], report["applied"]) == ("BLOCKED", False)
    assert report["apply_error"] == (
        f"Somebody else moved the root to {before[:12]} meanwhile, which does not hold"
        " the commit. Inspect with checkout-audit."
    )
    assert git(repo, "rev-parse", "HEAD") == before


def test_what_else_changed_is_read_at_once_however_much_it_is(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    counts: list[int] = []
    for many, more in ((1, ""), (200, " and 195 more")):
        repo = init(tmp_path / f"group-{many}/repo")
        following = _component(repo)
        git(repo, "update-ref", LINE, "HEAD")
        topic = tmp_path / f"feature-{many}"
        git(repo, "worktree", "add", "-qb", "topic", str(topic))
        _move_component(topic, following)
        _hook(repo, f"for n in $(seq {many}); do echo x > built-$n; done")
        with patch("subprocess.Popen", wraps=subprocess.Popen) as started:
            report = land.land_branch(
                cfg, repo, ACTOR, "topic", apply=True, cleanup=False
            )
        counts.append(started.call_count)
        assert report["applied"], report
        assert f"{more} in the root meanwhile." in report["apply_error"]
        assert "'built-1'" in report["apply_error"]
    print("processes of a landing beside 1 and 200 files a hook wrote", counts)
    assert counts[0] == counts[1]


def test_pending_sibling_lands_separately_and_replays(
    cfg: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "group"
    task = cfg.home / ".t3/worktrees/project/t3-session"
    task.mkdir(parents=True)
    for name in ("api", "web"):
        repo = init(ws / name)
        git(repo, "worktree", "add", "-qb", "t3/topic", str(task / name))
        commit(task / name, "feature", name)
    monkeypatch.chdir(task.parent)
    for name in ("api", "web"):
        result = land.land_branch(
            cfg, ws, ACTOR, "./t3-session", repo_rel=name, apply=True
        )
        assert result["ok"], result
        assert (ws / name / "feature").read_text() == name + "\n"
        assert not (task / name).exists()
        for source in (str(task), str(task / name), "t3/topic", "refs/heads/t3/topic"):
            replay = land.land_branch(cfg, ws, ACTOR, source, repo_rel=name, apply=True)
            assert replay["verdict"] == "ALREADY_APPLIED", replay
        if name == "api":
            assert (task / "web/feature").read_text() == "web\n"
            assert not (ws / "web/feature").exists()
    assert not task.exists()


def test_non_linear_rechain_refuses_before_root_change(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    repo = init(tmp_path / "repo")
    directory = "alembic/versions"
    (repo / directory).mkdir(parents=True)
    commit(repo, f"{directory}/base.py", "revision='base'\ndown_revision=None")
    topic = tmp_path / "feature"
    git(repo, "worktree", "add", "-qb", "topic", str(topic))
    for revision in ("left", "right"):
        commit(
            topic,
            f"{directory}/{revision}.py",
            f"revision='{revision}'\ndown_revision='base'",
        )
    before = commit(
        repo, f"{directory}/other.py", "revision='other'\ndown_revision='base'"
    )
    git(repo, "update-ref", LINE, before)
    result = land.land_branch(
        cfg, repo, ACTOR, "topic", apply=True, rechain_migrations=True
    )
    assert not result["ok"], result
    assert git(repo, "rev-parse", "HEAD") == before
    assert not git(repo, "status", "--porcelain")
    assert topic.is_dir()


def test_failed_rechain_cannot_move_root_or_stage_a_file(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    repo = init(tmp_path / "repo")
    folder = "alembic/versions"
    (repo / folder).mkdir(parents=True)
    commit(repo, f"{folder}/base.py", "revision='base'\ndown_revision=None")
    topic = tmp_path / "feature"
    git(repo, "worktree", "add", "-qb", "topic", str(topic))
    commit(topic, f"{folder}/new.py", "revision='new'\ndown_revision=(\n    'base'\n)")
    before = commit(
        repo, f"{folder}/other.py", "revision='other'\ndown_revision='base'"
    )
    git(repo, "update-ref", LINE, before)
    with patch.object(land, "_rewrite_down_revision", return_value=False) as rewrite:
        result = land.land_branch(
            cfg, repo, ACTOR, "topic", apply=True, rechain_migrations=True
        )
    rewrite.assert_called_once()
    assert not result["ok"] and not result["applied"], result
    assert git(repo, "rev-parse", "HEAD") == before
    assert not git(repo, "status", "--porcelain")
    assert topic.is_dir()
    retry = land.land_branch(
        cfg, repo, ACTOR, "topic", apply=True, rechain_migrations=True
    )
    assert retry["ok"] and retry["applied"], retry
    assert "    'other'" in (repo / folder / "new.py").read_text()


@pytest.mark.parametrize("diverged", [False, True])
def test_prepared_integration_keeps_authors_order_and_messages(
    cfg: paths.HarnessPaths, tmp_path: Path, diverged: bool
) -> None:
    repo = init(tmp_path / "repo")
    folder = tmp_path / "feature"
    git(repo, "worktree", "add", "-qb", "topic", str(folder))
    for label in ("one", "two"):
        (folder / label).write_text("feature\n")
        git(folder, "add", "--", label)
        git(
            folder,
            "commit",
            "-q",
            "--author",
            f"{label} <{label}@example.org>",
            "-m",
            label,
            "-m",
            "body\ncontinued",
        )
    source = git(folder, "rev-parse", "HEAD")
    expected = git(
        folder, "log", "--reverse", "--format=%an %ae %aI %B", "HEAD~2..HEAD"
    )
    if diverged:
        commit(repo, "other", "sibling")
    applied = land.land_branch(cfg, repo, ACTOR, "topic", apply=True)
    assert applied["ok"], applied
    assert (
        git(repo, "log", "--reverse", "--format=%an %ae %aI %B", "HEAD~2..HEAD")
        == expected
    )
    assert (git(repo, "rev-parse", "HEAD") != source) is diverged
    assert not folder.exists()


@pytest.mark.parametrize(
    ("branch", "folder", "title"),
    [
        ("topic", "far", "own work"),
        # A step of a rebase is written like this.
        ("(edit)", "far", "Fix the (edit): of a (merge) or (pick): path"),
        ("feat(pick)", "a (pick) b", "commit: x"),
        ("topic", "far: Merge made by him", "x: Merge made by the 'ort' strategy."),
        (
            "(continue)",
            "far: Merge made by him.",
            "Merge made by hand (start): checkout",
        ),
    ],
)
def test_gits_log_says_which_move_has_made_a_commit(
    tmp_path: Path, branch: str, folder: str, title: str
) -> None:
    """Whatever a branch, a folder and a commit are called. Made is what was in no repository before."""
    repo, far = init(tmp_path / "repo"), tmp_path / folder
    git(repo, "switch", "-qc", branch)
    commit(repo, "b", title)
    git(tmp_path, "clone", "-q", str(repo), str(far))
    git(repo, "switch", "-q", "main")
    after = 1_790_000_000
    own = commit(repo, "c", title)

    def moves(start: str, *command: str) -> list[tuple[str, bool, bool]]:
        """What the log says after it, whether that is so, and whether what it made is a copy."""
        nonlocal after
        git(repo, "reset", "-q", "--hard", start)
        log = parity.ref_log(repo, "HEAD")
        known = len(parity.moves_in(log))
        every = ("cat-file", "--batch-all-objects", "--batch-check")
        there = {row.split()[0] for row in git(repo, *every).splitlines()}
        # Git makes the same commit once more within a second.
        after += 1
        git(repo, *command, at=f"@{after} +0000")
        while (parity.store(repo) / "rebase-merge").exists():
            git(repo, "rebase", "--continue")
        found = [(o, n, w) for o, n, _, w in parity.moves_in(log)[known:]]
        for old, new, why in found:
            assert parity.makes(why) is (new not in there) or old == new, why
        return [(w, parity.makes(w), parity.copies(w)) for o, n, w in found if o != n]

    at = (str(far), branch)
    for forward in (
        ("merge", "--ff-only", branch),
        ("cherry-pick", "--ff", branch),
        ("pull", "--ff-only", *at),
        ("pull", "--rebase", *at),
        ("pull", "--no-rebase", *at),
    ):
        ((why, made, _),) = moves(LINE, *forward)
        assert not made, why
    for new in (
        ("merge", "--no-edit", branch),
        ("merge", "--no-edit", "-s", "resolve", branch),
        ("pull", "--no-rebase", "--no-edit", *at),
        ("cherry-pick", branch),
        ("revert", "--no-edit", "HEAD"),
        ("commit", "--allow-empty", "-m", title),
        ("commit", "--amend", "--allow-empty", "-m", title),
    ):
        ((why, made, copy_),) = moves(own, *new)
        # A merge is nobody's change, so nobody asks whether it is a copy.
        assert made and (not copy_ or new[0] == "pull"), why
    for step in ("pick", "edit"):
        editor = f"sed -i -e 1s/pick/{step}/"
        with patch.dict(os.environ, GIT_SEQUENCE_EDITOR=editor):
            for again in (
                ("rebase", "-i", branch),
                ("pull", "--rebase=interactive", *at),
            ):
                found = [copy_ for _, made, copy_ in moves(own, *again) if made]
                assert found == [step == "pick"], (again, step)
    for again in (
        ("rebase", "--apply", branch),
        ("pull", "--rebase", *at),
        ("pull", "--rebase=merges", *at),
    ):
        assert [copy_ for _, made, copy_ in moves(own, *again) if made] == [True], again
