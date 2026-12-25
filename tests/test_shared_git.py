"""How commits go from one machine to another one, with the real Git. `one` hands out, and `two` takes in."""

import os
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from harness_core import paths, shared_git
from harness_core.errors import HarnessError
from harness_core.shared import Later

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")

NAME = "refs/shared/big/heads/x"
# As the harness did it until 25 December 2026.
OLD = ("-c", "uploadpack.allowAnySHA1InWant=true", "-c", "uploadpack.hideRefs=refs/")


def git(at: Path, *args: str, ok: bool = True) -> str:
    who = ("-c", "user.name=a", "-c", "user.email=a@example.org")
    calm = ("-c", "maintenance.auto=false", "-c", "gc.auto=0")
    ran = subprocess.run(
        ["git", *who, *calm, *args], cwd=at, capture_output=True, text=True
    )
    assert not ok or not ran.returncode, ran.stderr
    return ran.stdout.strip()


def commit(at: Path, text: str, file: str = "file") -> str:
    (at / file).write_text(text)
    git(at, "add", file)
    git(at, "commit", "-qm", text)
    return git(at, "rev-parse", "HEAD")


class Two:
    def __init__(self, base: Path) -> None:
        self.base, self.one, self.two = base, base / "one", base / "two"
        self.config = paths.resolve()
        (base / "home").mkdir(exist_ok=True)
        git(base, "init", "-q", "-b", "main", str(self.one))
        self.first = commit(self.one, "first")
        git(base, "clone", "-q", str(self.one), str(self.two))
        self.between = commit(self.one, "between")
        self.next = commit(self.one, "next")

    def goes(
        self,
        offered: list[str],
        asked: dict[str, str],
        *,
        take: Callable[[int, int], None] | None = None,
        store: Path | None = None,
        anew: bool = False,
    ) -> None:
        """One end serves, the other one fetches, and between them are two pipes, as with ssh."""
        up, asks = os.pipe()
        gets, down = os.pipe()
        store = store or self.one / ".git"
        with shared_git.offer(self.config, store, offered, up, down) as process:
            os.close(up)
            os.close(down)
            try:
                if take:
                    take(gets, asks)
                else:
                    shared_git.fetch(self.two, gets, asks, asked, 30, anew=anew)
            finally:
                os.close(gets)
                os.close(asks)
            process.wait(10)

    def has(self, oid: str) -> bool:
        return git(self.two, "cat-file", "-t", oid, ok=False) == "commit"


@pytest.fixture
def two(tmp_path: Path) -> Two:
    return Two(tmp_path)


def greedy(two: Two, want: str, version: int, serve: list[str]) -> str:
    """Somebody else at the other end, who asks for whatever it likes. Returns the first file of what it got."""

    def take(source: int, sink: int) -> None:
        how = ("-c", f"protocol.version={version}", "-c", "protocol.fd.allow=always")
        subprocess.run(
            ["git", *how, "fetch", "-q", f"fd::{source},{sink}", f"+{want}:{NAME}"],
            cwd=two.two,
            pass_fds=(source, sink),
            stderr=subprocess.DEVNULL,
            timeout=30,
        )

    if serve:
        up, asks = os.pipe()
        gets, down = os.pipe()
        process = subprocess.Popen(
            ["git", *serve, "upload-pack", str(two.one)], stdin=up, stdout=down
        )
        os.close(up)
        os.close(down)
        take(gets, asks)
        os.close(gets)
        os.close(asks)
        process.wait(10)
    else:
        two.goes([two.next], {}, take=take)
    return git(two.two, "ls-tree", "--name-only", NAME, ok=False)


# --- what is handed out -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("version", [0, 1, 2])
def test_nobody_gets_a_number_that_was_not_offered(two: Two, version: int) -> None:
    """T3 keeps snapshots under names of its own, with files that nobody has looked at. Their numbers are no secret."""
    one = two.one
    hidden = commit(one, "key", "secret")
    git(one, "update-ref", "refs/t3/checkpoints/x", hidden)
    git(one, "reset", "-q", "--hard", "HEAD~1")
    # The old way gave it to everybody who asked.
    assert "secret" in greedy(two, hidden, version, [*OLD])
    git(two.two, "update-ref", "-d", NAME)
    git(two.two, "reflog", "expire", "--expire=now", "--all")
    git(two.two, "gc", "-q", "--prune=now")
    # Neither may the settings of the repository, nor those of the person, open it again.
    for scope in ("--local", "--global"):
        for word in ("AnySHA1InWant", "ReachableSHA1InWant", "TipSHA1InWant"):
            git(one, "config", scope, f"uploadpack.allow{word}", "true")
        git(one, "config", scope, "protocol.version", "2")
    os.environ["GIT_PROTOCOL"] = "version=2"
    try:
        # Not even one that lies below what is offered, because nobody has offered its number.
        for want in (hidden, two.between, "refs/t3/checkpoints/x", "refs/heads/main"):
            assert not greedy(two, want, version, []), want
    finally:
        del os.environ["GIT_PROTOCOL"]
    assert not two.has(hidden)
    assert greedy(two, two.next, version, []) == "file"


def test_what_is_offered_arrives_with_all_before_it(two: Two) -> None:
    middle = commit(two.one, "middle")
    last = commit(two.one, "last")
    git(two.one, "branch", "other", middle)
    two.goes([last, middle], {NAME: last, f"{NAME}y": middle})
    assert git(two.two, "rev-parse", NAME, f"{NAME}y").split() == [last, middle]
    assert git(two.two, "rev-list", "--count", "--objects", NAME)
    assert git(two.two, "fsck", "--connectivity-only", "--no-dangling") == ""
    assert not [*(two.config.state / "shared/served").iterdir()]


def test_what_a_killed_one_has_left_goes_later(two: Two) -> None:
    area = two.config.state / "shared/served"
    two.goes([two.next], {NAME: two.next})
    for name, age in (("old", 2 * 86_400), ("new", 60)):
        (area / name / "refs").mkdir(parents=True)
        then = time.time() - age
        os.utime(area / name, (then, then))
    two.goes([two.next], {NAME: two.next})
    assert [one.name for one in area.iterdir()] == ["new"]


def test_whatever_is_no_number_is_not_offered(two: Two) -> None:
    for wrong in ("refs/heads/main", "HEAD", "1234", f"{two.next}\n{two.first}"):
        with pytest.raises(HarnessError, match="commits_not_named"):
            two.goes([wrong], {NAME: two.next})


def test_a_worktree_and_a_repository_that_borrows_itself(two: Two) -> None:
    tree, borrows = two.base / "tree", two.base / "borrows"
    git(two.one, "worktree", "add", "-q", "-b", "tree", str(tree))
    oid = commit(tree, "in the tree")
    two.goes([oid], {NAME: oid}, store=tree)
    git(two.base, "clone", "-q", "--shared", str(two.one), str(borrows))
    other = commit(borrows, "borrowed")
    two.goes([other], {NAME: other}, store=borrows / ".git")
    assert git(two.two, "rev-parse", NAME) == other


def test_long_numbers(tmp_path: Path) -> None:
    os.environ["GIT_DEFAULT_HASH"] = "sha256"
    try:
        two = Two(tmp_path)
    finally:
        del os.environ["GIT_DEFAULT_HASH"]
    assert len(two.next) == 64
    two.goes([two.next], {NAME: two.next})
    assert two.has(two.next)


def test_a_clone_that_lacks_a_file_says_so_and_nothing_half_arrives(two: Two) -> None:
    """In a partial clone an older file is only at the server. Nobody is asked for it on the way."""
    part, empty = two.base / "part", two.base / "empty"
    git(two.one, "config", "uploadpack.allowFilter", "true")
    git(two.base, "clone", "-q", "--filter=blob:none", f"file://{two.one}", str(part))
    oid = commit(part, "mine")
    git(two.base, "init", "-q", str(empty))
    two.two = empty
    with pytest.raises(Later, match="Git could not fetch it"):
        two.goes([oid], {NAME: oid}, store=part / ".git")
    assert not git(empty, "for-each-ref")


# --- what is taken in ---------------------------------------------------------------------------------------------------


def set_up(two: Two) -> Path:
    """All that somebody can have set up for the work in a repository, and a file into which every hook writes."""
    log = two.base / "ran"
    hook = two.two / ".git/hooks/reference-transaction"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\necho folder >>{log}\n")
    hook.chmod(0o755)
    for scope, name in (("--local", "spy"), ("--local", "a.b=c d"), ("--global", "x")):
        for event in ("reference-transaction", "post-index-change"):
            git(two.two, "config", scope, "--add", f"hook.{name}.event", event)
        git(
            two.two,
            "config",
            scope,
            f"hook.{name}.command",
            f"echo '{name}' >>{log}; true",
        )
    for key, value in {
        **{"fetch.writeCommitGraph": "true", "fetch.prune": "true"},
        **{"fetch.pruneTags": "true", "core.logAllRefUpdates": "always"},
        **{"gc.auto": "1", "maintenance.auto": "true", "fetch.unpackLimit": "1"},
        **{"fetch.recurseSubmodules": "true", "fetch.output": "full"},
    }.items():
        git(two.two, "config", key, value)
    return log


def test_nothing_that_is_set_up_there_runs(two: Two) -> None:
    log, store = set_up(two), two.two / ".git"
    log.unlink(missing_ok=True)
    git(two.two, "-c", "core.hooksPath=/dev/null", "update-ref", "refs/x/y", two.first)
    # That is all that the harness had said until now. The hooks in the settings run in spite of it.
    assert {*log.read_text().split("\n")} == {"spy", "a.b=c d", "x", ""}
    log.unlink()

    def files() -> set[str]:
        """Without the objects themselves, and what stands in the names."""
        found = {str(one.relative_to(store)) for one in store.rglob("*")}
        return {one for one in found if len(one.split("/")[1:2] or "xxx") != 2}

    kept = "refs/shared/big/heads/stays"
    shared_git.update(two.two, [f"create {kept} {two.first}"])
    settings, index = (store / "config").read_bytes(), (store / "index").read_bytes()
    before = files()
    two.goes([two.next], {NAME: two.next})
    new = {one for one in files() - before if not one.startswith("objects/")}
    assert new == {NAME}
    assert not (store / "objects/info/commit-graph").exists()
    assert not (store / "objects/info/commit-graphs").exists()
    assert not [*(store / "objects/pack").glob("*")] or two.has(two.first)
    shared_git.update(two.two, [f"delete {NAME} {two.next}"])
    assert git(two.two, "rev-parse", kept) == two.first
    assert not log.exists()
    assert settings == (store / "config").read_bytes()
    assert index == (store / "index").read_bytes()


def test_a_name_that_cannot_be_written_keeps_the_others(two: Two) -> None:
    git(two.two, "update-ref", "refs/shared/big/heads/deep", two.first)
    wrong = "refs/shared/big/heads/deep/er"
    with pytest.raises(Later, match="Git could not fetch it"):
        two.goes([two.next], {wrong: two.next, NAME: two.next})
    assert git(two.two, "rev-parse", NAME) == two.next


def loses(two: Two) -> str:
    """A commit of a branch is gone, and Git's graph still knows it. So Git says to the other end that it has it."""
    git(two.one, "switch", "-qc", "side", two.first)
    side = commit(two.one, "side")
    two.goes([side], {"refs/heads/there": side})
    git(two.two, "commit-graph", "write", "--reachable")
    (two.two / ".git/objects" / side[:2] / side[2:]).unlink()
    return side


def test_a_commit_that_was_lost_comes_back_with_the_next_one(two: Two) -> None:
    lost, newer = loses(two), commit(two.one, "newer")
    two.goes([newer], {NAME: newer})
    assert two.has(lost) and two.has(newer)
    # If it is on another branch, Git refuses, and the repository stays as it is.
    lost = git(two.two, "rev-parse", "refs/heads/there")
    (two.two / ".git/objects" / lost[:2] / lost[2:]).unlink()
    with pytest.raises(Later, match="Git could not fetch it"):
        two.goes([two.next], {f"{NAME}y": two.next})


def test_git_ends_and_its_helper_keeps_the_line(
    two: Two, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whoever waits for the end of what the helper could still say waits until the limit."""
    monkeypatch.delitem(shared_git._TRANSFER, "core.commitGraph")  # pyright: ignore[reportPrivateUsage]
    loses(two)
    newer, began = commit(two.one, "newer"), time.monotonic()
    with pytest.raises(Later, match="Git could not fetch it"):
        two.goes([newer], {NAME: newer})
    assert time.monotonic() - began < 5


def test_all_of_it_comes_anew_where_something_is_missing(two: Two) -> None:
    lost = git(two.two, "rev-parse", f"{two.first}:file")
    (two.two / ".git/objects" / lost[:2] / lost[2:]).unlink(missing_ok=True)
    for pack in (two.two / ".git/objects/pack").glob("*"):
        pack.unlink()
    two.goes([two.first], {NAME: two.first}, anew=True)
    assert git(two.two, "cat-file", "-p", lost) == "first"


def test_many_objects_make_a_pack(two: Two, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(shared_git._TRANSFER, "fetch.unpackLimit", "2")  # pyright: ignore[reportPrivateUsage]
    two.goes([two.next], {NAME: two.next})
    assert two.has(two.next)
    assert not [*(two.two / ".git/objects/pack").glob("*.keep")]


def test_whoever_says_nothing_is_not_waited_for(two: Two) -> None:
    gets, down = os.pipe()
    up, asks = os.pipe()
    began = time.monotonic()
    with pytest.raises(Later, match="longer than"):
        shared_git.fetch(two.two, gets, asks, {NAME: two.next}, 0.5)
    assert time.monotonic() - began < 10
    for one in (gets, down, up, asks):
        os.close(one)
