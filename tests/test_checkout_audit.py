"""Read local Git evidence against a disposable repository with cached refs only."""

import itertools
import json
import os
import runpy
from pathlib import Path
from typing import Any

import pytest

from harness_core.leak.repository import git

SCRIPT = Path(__file__).resolve().parents[1] / "skills/checkout-audit/scripts/audit.py"
audit = runpy.run_path(str(SCRIPT))["inspect_checkout"]
TARGET = "refs/remotes/example/release"


def command(*args: str, data: bytes = b"") -> str:
    return git(Path.cwd(), *args, data=data).decode("ascii").strip()


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in os.environ.copy():
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    root = tmp_path / "space here"
    root.mkdir()
    monkeypatch.chdir(root)
    command("init", "-q", "-b", "trunk")
    command("config", "user.name", "Example")
    command("config", "user.email", "example@localhost")
    command("config", "remote.example.fetch", "+refs/heads/*:refs/remotes/example/*")
    command("config", "branch.trunk.remote", "example")
    command("config", "branch.trunk.merge", "refs/heads/release")
    return root


def commit(text: str) -> str:
    Path("tracked.txt").write_text(text)
    command("add", "--", "tracked.txt")
    command("commit", "-qm", "fixture")
    return command("rev-parse", "HEAD")


def state() -> tuple[bytes, int, str, str]:
    idx = Path(".git/index")
    return (
        idx.read_bytes(),
        idx.stat().st_mtime_ns,
        command("show-ref"),
        command("rev-parse", "HEAD"),
    )


def test_equal_tips_do_not_hide_local_work(checkout: Path) -> None:
    tip = commit("first")
    command("update-ref", TARGET, tip)
    Path("tracked.txt").write_text("staged")
    command("add", "--", "tracked.txt")
    Path("tracked.txt").write_text("unstaged with unrelated private text")
    Path("one\ntwo").write_text("user work")
    Path(".git/info/exclude").write_text("ignore.me\n")
    Path("ignore.me").write_text("excluded work")
    before = state()
    data = audit()
    assert data["comparison"]["ahead"] == data["comparison"]["behind"] == 0
    assert data["entries"] == {"staged": 1, "unstaged": 1, "untracked": 1, "ignored": 1}
    assert data["remote_freshness"] == data["active_owners"] == "unverified"
    assert "paths" not in data and "tracked.txt" not in json.dumps(data)
    detail = audit(paths=True)
    assert detail["paths"]["untracked"] == ["one\ntwo"]
    assert detail["paths"]["ignored"] == ["ignore.me"]
    assert "private text" not in json.dumps(detail)
    assert state() == before


def test_compare_commits_and_equivalent_patches(checkout: Path) -> None:
    base = commit("first")
    local = commit("feature")
    peer = command("commit-tree", "HEAD^{tree}", "-p", base, "-m", "renumbered")
    assert peer != local
    command("update-ref", TARGET, peer)
    extra = commit("feature\nlocal-only")
    side = command("commit-tree", "HEAD^{tree}", "-p", base, "-m", "separate")
    command("update-ref", "refs/heads/another", side)
    result = audit()
    assert result["cached_remotes"][result["upstreams"]["refs/heads/trunk"]] == peer
    assert result["comparison"] == {
        "ahead": 2,
        "behind": 1,
        "possible_equivalents": [local],
        "without_patch_match": [extra],
        "local_merges": [],
    }
    assert set(result["absent_from_cached_remotes"]) == {extra, side, local}
    assert result["branches"]["refs/heads/another"] == side
    assert not result["gaps"]
    missing = audit("refs/remotes/example/missing")
    assert missing["comparison"] is None and missing["gaps"] == [
        "missing_tracking_target"
    ]
    assert audit("--all")["comparison"] is None

    # Reachable on a different remote branch still means absent on the target.
    command("update-ref", "refs/remotes/example/other", extra)
    split = audit()
    assert split["absent_from_cached_remotes"] == [side]
    assert split["comparison"] == result["comparison"]


@pytest.mark.parametrize("behind", [0, 9_999], ids=["right clock", "clock behind"])
def test_a_fix_that_was_taken_back_and_made_again_matches_nothing(
    checkout: Path, monkeypatch: pytest.MonkeyPatch, behind: int
) -> None:
    """It was on the target before this branch began, and a merge has brought that commit along once more."""
    times = itertools.count(1_900_000_000, 60)

    def clock(seconds: int = 0) -> None:
        monkeypatch.setenv("GIT_COMMITTER_DATE", f"@{next(times) - seconds} +0000")

    clock()
    commit("first")
    clock()
    fix = commit("with the fix")
    clock()
    line = commit("first")
    for step in range(9):
        clock(behind)
        said = ("-p", line, "-m", f"step {step}")
        line = command("commit-tree", "HEAD^{tree}", *said)
    clock()
    side = command("commit-tree", fix + "^{tree}", "-p", fix, "-m", "aside")
    ends = ("-p", line, "-p", side)
    command(
        "update-ref",
        TARGET,
        command("commit-tree", "HEAD^{tree}", *ends, "-m", "both"),
    )
    command("update-ref", "HEAD", line)
    clock()
    again = commit("with the fix")
    result = audit()
    assert result["comparison"] == {
        "ahead": 1,
        "behind": 2,
        "possible_equivalents": [],
        "without_patch_match": [again],
        "local_merges": [],
    }
    assert result["absent_from_cached_remotes"] == [again]


def test_unborn_detached_and_missing_history(checkout: Path) -> None:
    assert "unborn_head" in audit()["gaps"]
    root = commit("base")
    command("update-ref", TARGET, root)
    detached = command("commit-tree", "HEAD^{tree}", "-p", root, "-m", "detached")
    command("update-ref", "--no-deref", "HEAD", detached)
    data = audit()
    assert data["head"] == detached and data["target"] is None
    assert data["absent_from_cached_remotes"] == [detached]
    assert audit(TARGET)["comparison"]["ahead"] == 1
    Path(".git/shallow").write_text(detached + "\n")
    shallow = audit(TARGET)
    assert "shallow_or_unknown_history" in shallow["gaps"]
    assert (
        shallow["comparison"] is None and shallow["absent_from_cached_remotes"] is None
    )


def test_merges_and_hidden_work_stay_visible(checkout: Path) -> None:
    base = commit("a")
    command("update-ref", TARGET, base)
    other = command("commit-tree", "HEAD^{tree}", "-p", base, "-m", "side")
    tip = commit("b")
    merge = command(
        "commit-tree", "HEAD^{tree}", "-p", tip, "-p", other, "-m", "merged"
    )
    command("update-ref", "HEAD", merge)
    command("update-index", "--assume-unchanged", "tracked.txt")
    Path("tracked.txt").write_text("hidden change")
    result = audit(paths=True)
    assert result["paths"]["hidden_index"] == ["tracked.txt"]
    assert "hidden_index_paths" in result["gaps"]
    assert result["comparison"]["local_merges"] == [merge]


@pytest.mark.parametrize("how", ["empty", "a folder that nobody may open"])
def test_a_branch_that_git_leaves_out_is_a_gap(checkout: Path, how: str) -> None:
    """Whoever cleans up afterwards was told that nothing lies only here."""
    base = commit("a")
    command("update-ref", TARGET, base)
    command("switch", "-qc", "sub/shy")
    only = commit("only here")
    command("switch", "-q", "trunk")
    result = audit()
    assert result["absent_from_cached_remotes"] == [only]
    assert not result["gaps"] and not result["unreadable"]
    folder = Path(".git/refs/heads/sub")
    if how == "empty":
        (folder / "shy").write_text("")
        says = ["sub/shy"]
    else:
        folder.chmod(0)
        says = ["?"]
    result = audit()
    folder.chmod(0o700)
    assert result["gaps"] == ["unreadable_names"] and result["unreadable"] == says


def test_nul_delimited_conflict(checkout: Path) -> None:
    base = commit("a")
    command("update-ref", TARGET, base)
    blob = command("rev-parse", "HEAD:tracked.txt")
    other = command("hash-object", "-w", "--stdin", data=b"other")
    command(
        "update-index",
        "--index-info",
        data=(
            f"100644 {blob} 1\tresolve me\n100644 {blob} 2\tresolve me\n"
            f"100644 {other} 3\tresolve me\n"
        ).encode(),
    )
    Path(".git/MERGE_HEAD").write_text(base + "\n")
    result = audit(paths=True)
    assert result["paths"]["conflicted"] == ["resolve me"]
    assert "operation_in_progress" in result["gaps"]


def test_a_moving_checkout_is_not_a_snapshot(
    checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = commit("a")
    command("update-ref", TARGET, base)
    snap = audit.__globals__["snapshot"]

    def moved(repo: object) -> Any:
        capture = snap(repo)
        Path("another edit").write_text("concurrent")
        return capture

    monkeypatch.setitem(audit.__globals__, "snapshot", moved)
    with pytest.raises(ValueError, match="changed"):
        audit()
    monkeypatch.setenv("GIT_INDEX_FILE", "alternate")
    with pytest.raises(ValueError, match="ambiguous"):
        audit()


def test_git_invocations_are_batched(
    checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = commit("one")
    command("update-ref", TARGET, base)
    original = audit.__globals__["local_git"]
    calls: list[str] = []

    def observed(repo: object, cmd: str, *args: str, **kwargs: Any) -> bytes:
        calls.append(cmd)
        return original(repo, cmd, *args, **kwargs)

    monkeypatch.setitem(audit.__globals__, "local_git", observed)
    Path("file0").touch()
    assert audit()["entries"]["untracked"] == 1
    single = calls.copy()
    calls.clear()
    for i in range(1, 1000):
        Path(f"file{i}").touch()
    assert audit()["entries"]["untracked"] == 1000
    assert calls == single and calls.count("status") == 2
