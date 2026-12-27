"""Local Git readiness and landing regressions. All state belongs to pytest."""

import os
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import harness_cli
from harness_cli import onboarding
from harness_cli import radar as radar_cli
from harness_core import (
    colophon_tickets,
    gc,
    locks,
    parity,
    paths,
    radar,
)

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
    git(ws / "a", "update-ref", LINE, "t3/topic")
    report = gc.cleanup_worktrees_and_branches(ws, config=cfg, apply=True)
    assert report["removed_folders"] == [str(task)], report
    assert not task.exists() and target.read_text() == "survives"
    assert not any(git(ws / key, "branch", "--list", "t3/topic") for key in ("a", "b"))


def test_a_plain_folder_belongs_to_the_marked_one_around_it(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    shop, alone = tmp_path / "work/shop", tmp_path / "work/alone/notes"
    task = cfg.home / ".t3/worktrees/shop/t3-price"
    for folder in (shop / "docs/plans", alone, task / "notes"):
        folder.mkdir(parents=True)
    (shop / "t3.json").write_text("{}")
    git(init(shop / "api"), "worktree", "add", "-qb", "t3/price", str(task / "api"))
    where = radar.resolve_workspace
    assert where(shop / "docs/plans") == where(shop / "api") == where(shop) == shop
    assert where(task / "notes") == task and radar.canonical_workspace(task) == shop
    assert where(alone) == alone
    # The nearest mark counts, whatever lies above it, and one in the home folder says nothing of what lies there.
    git(tmp_path / "work", "init", "-q")
    assert where(shop / "docs/plans") == shop
    assert where(alone) == tmp_path / "work"
    (shop / "api/app/src").mkdir(parents=True)
    (alone / "app/src").mkdir(parents=True)
    for app in (shop / "api/app", alone / "app"):
        (app / "t3.json").write_text("{}")
    assert where(shop / "api/app/src") == shop
    assert where(alone / "app/src") == tmp_path / "work"
    # Repositories that belong together have a workspace of their own on the way to the mark, and so has what lies beside them.
    (shop / "services/notes").mkdir(parents=True)
    init(shop / "services/web")
    assert where(shop / "services/notes") == shop
    init(shop / "services/mail")
    for inside in ("notes", "web", "."):
        assert where(shop / "services" / inside) == shop / "services"
    # A mark that says nothing hides none that lies further out.
    (shop / "docs/t3.json").write_text("{}")
    assert where(shop / "docs/plans") == shop
    # What everybody has is the workspace of nothing that lies in it, by whatever mark and on whatever way.
    documents = cfg.home / "Documents"
    (documents / "plans").mkdir(parents=True)
    tree = cfg.home / ".t3/worktrees/app/t3-text"
    git(init(documents / "app"), "worktree", "add", "-qb", "t3/t", str(tree / "app"))
    init(cfg.home / "tool")
    for marked in (False, True):
        if marked:
            git(cfg.home, "init", "-q")
            for folder in (cfg.home, documents):
                (folder / "t3.json").write_text("{}")
        assert where(documents / "plans") == documents / "plans"
        for repo in (documents / "app", cfg.home / "tool"):
            assert where(repo) == repo
        assert radar.canonical_workspace(tree) == tree
    assert not radar.is_workspace(documents) and not radar.is_workspace(cfg.home)


def test_a_typed_name_belongs_to_the_folder_where_it_is_typed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shop = tmp_path / "shop"
    for name in ("read.md", "docs/read.md", "docs/plan.md", "api/src/x.py"):
        (shop / name).parent.mkdir(parents=True, exist_ok=True)
        (shop / name).touch()
    for stands, typed, meant in (
        (".", "docs/plan.md", "docs/plan.md"),
        ("docs", "plan.md", "docs/plan.md"),
        ("docs", "read.md", "docs/read.md"),
        ("docs", "new.md", "docs/new.md"),
        ("api/src", "../new.py", "api/new.py"),
        ("api/src", "api/src/x.py", "api/src/x.py"),
        ("api/src", "api/src/new.py", "api/src/new.py"),
        ("api/src", str(shop / "read.md"), str(shop / "read.md")),
    ):
        monkeypatch.chdir(shop / stands)
        assert radar_cli.names_typed(shop, [typed]) == [meant]
    # Whoever names the workspace names the files from there.
    assert radar_cli.names_typed(shop, ["read.md"], shop) == ["read.md"]


def test_what_leads_out_of_a_link_is_where_the_file_system_says(
    cfg: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`current/..` is the folder that holds what the link leads to. A hook, a claim and a formatter mean the same file."""
    shop = tmp_path / "shop"
    for name in ("config.py", "api/config.py", "api/versions/config.py"):
        (shop / name).parent.mkdir(parents=True, exist_ok=True)
        (shop / name).touch()
    (shop / "api/versions/v2").mkdir()
    (shop / "api/current").symlink_to("versions/v2")
    (shop / "latest").symlink_to("api/versions")
    writer, other = (radar.Actor(f"thread-{n}", "codex", True) for n in (1, 2))
    config = "api/versions/config.py"
    for stands, typed, named, meant in (
        ("api", "current/../config.py", None, config),
        (".", "api/current/../config.py", None, config),
        ("api", "api/current/../config.py", shop, config),
        ("api", str(shop / "api/current/../config.py"), None, config),
        ("api", "current/../../config.py", None, "api/config.py"),
        ("api", "current/../new.py", None, "api/versions/new.py"),
        ("api", "nothing/../config.py", None, "api/config.py"),
        ("api", "current/..//config.py", None, config),
        ("api", "current/..", None, "api/versions"),
        # A link that nothing leads out of stays as it is typed: a review keeps it beside the file.
        ("api", "../latest/config.py", None, "latest/config.py"),
        ("api", "current/../../../latest/config.py", None, "latest/config.py"),
        # What lies outside stays outside.
        ("api", "current/../../../../else.py", None, "../else.py"),
    ):
        monkeypatch.chdir(shop / stands)
        assert radar_cli.names_typed(shop, [typed], named) == [meant], typed
        if named or meant.startswith("../"):
            continue
        # Whoever edits it and whoever claims it meet, whatever way each of them names it.
        call = {"tool_input": {"file_path": typed}, "cwd": str(shop / stands)}
        patch_ = {"command": f"*** Update File: {typed}\n"}
        for said in (
            {**call, "tool_name": "Edit"},
            {**call, "tool_name": "apply_patch", "tool_input": patch_},
        ):
            (edited,) = radar.edited_paths(said)
            assert edited == str(shop / meant)
            radar.claim_paths(cfg, shop, writer, [edited], source="auto")
            _, (held,) = radar.claim_paths(cfg, shop, other, [meant])
            assert held.path == (config if "latest" in meant else meant)
            for actor in (writer, other):
                radar.release_paths(cfg, shop, actor.thread_id)
    # Of a hook that names no folder, and of a name that no file can have, nobody asks the file system.
    for odd in ("a/../b.py", "/a/../b\0.py"):
        call = {"tool_name": "Edit", "tool_input": {"file_path": odd}}
        assert radar.edited_paths(call) == [odd]
    assert radar.led_out("/..") == "/"


def test_nobody_asks_each_of_very_many_folders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every hook asks which folder is the workspace. What lies beyond the limit is not known, and costs nothing."""
    asked: list[str] = []
    look = os.lstat

    def counted(path: Any, **more: Any) -> os.stat_result:
        asked.append(str(path)) if str(path).endswith("/.git") else None
        return look(path, **more)

    monkeypatch.setattr(radar, "_MOST_BESIDE", 20)
    many = tmp_path / "many"
    (many / "0/notes").mkdir(parents=True)
    for count in (1, 20, 21, 60):
        for name in range(count):
            (many / str(name)).mkdir(exist_ok=True)
        with patch.object(os, "lstat", counted):
            asked.clear()
            assert radar.resolve_workspace(many / "0/notes") == many / "0/notes"
        beside = [one for one in asked if Path(one).parent.parent == many]
        assert len(beside) == (count if count <= 20 else 0), count


def test_a_lock_from_before_an_update_still_counts_where_it_was_taken(
    cfg: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Until 27 December 2026 a plain folder had locks of its own. A deployment can be under way while the harness changes."""
    monkeypatch.delenv("T3CODE_THREAD_ID", raising=False)
    monkeypatch.setattr(paths, "resolve", lambda: cfg)
    shop = tmp_path / "work/shop"
    docs = shop / "docs"
    docs.mkdir(parents=True)
    (shop / "t3.json").write_text("{}")
    writer, other = (radar.Actor(f"thread-{n}", "codex", True) for n in (1, 2))

    def harness(actor: radar.Actor, *said: str) -> int:
        with patch.object(radar, "current_actor", lambda: actor):
            return harness_cli.main(["lock", *said])

    assert radar.workspace_before(docs) == docs != radar.resolve_workspace(docs)
    monkeypatch.chdir(docs)
    locks.acquire_lock(cfg, docs, writer, "qa-deploy")
    assert harness(other, "acquire", "qa-deploy") == 3
    assert harness(other, "release", "qa-deploy") == 3
    assert harness(writer, "acquire", "qa-deploy", "--ttl", "1h") == 0
    # It stays where it is, so a version from before sees it too, and there are never two of it.
    (held,) = locks.list_locks(cfg, docs)
    assert held["remaining_s"] > 3_000 and not locks.list_locks(cfg, shop)
    assert harness(writer, "release", "qa-deploy") == 0
    assert not locks.list_locks(cfg, docs)
    # A new one is for the whole project.
    assert harness(other, "acquire", "qa-deploy") == 0
    assert harness(writer, "acquire", "qa-deploy") == 3
    assert not locks.list_locks(cfg, docs)
    assert [one["owner_thread"] for one in locks.list_locks(cfg, shop)] == ["thread-2"]
    # Inside of a repository that one was the workspace of its plain folders.
    git(tmp_path / "work", "init", "-q")
    init(shop / "api")
    assert radar.resolve_workspace(docs) == shop
    assert radar.workspace_before(docs) == tmp_path / "work"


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


@pytest.mark.parametrize("operation", ["snapshot", "gc"])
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
    else:
        code = harness_cli.main(
            ["gc", "--workspace", str(repo), "--branches", "--worktrees", "--fix"]
        )
        assert git(repo, "branch", "--list", "merged")
        assert code != 0


@pytest.mark.parametrize(
    ("branch", "folder", "title"),
    [
        ("topic", "far", "own work"),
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
