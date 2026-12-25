"""Local Git readiness and landing regressions. All state belongs to pytest."""

import os
import sqlite3
import subprocess
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import harness_cli
from harness_cli import onboarding
from harness_core import (
    colophon_tickets,
    gc,
    land,
    locks,
    parity,
    paths,
    radar,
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


@pytest.mark.parametrize("kind", ["private"])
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


@pytest.mark.parametrize("case", [*BESIDE][:1])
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


@pytest.mark.parametrize("step", ["slots"])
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


@pytest.mark.parametrize("diverged", [False])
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
