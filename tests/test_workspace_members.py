"""Which repositories of a workspace are cleaned up and listed.

A submodule is a part of the repository that names it. A repository that only lies below
another one is its own.
"""

import os
import subprocess
from pathlib import Path

import pytest

from harness_cli import onboarding
from harness_core import (
    gc,
    parity,
    paths,
    radar,
    verify,
    work,
)

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")

LINE = "refs/remotes/origin/main"
ACTOR = radar.Actor("writer", "codex", True)


def git(repo: Path, *args: str, at: str = "") -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "protocol.file.allow=always", *args],
        env={**os.environ, "GIT_COMMITTER_DATE": at} if at else None,
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    ).stdout.strip()


def commit(repo: Path, path: str, value: str, at: str = "") -> str:
    (repo / path).write_text(value + "\n")
    git(repo, "add", "--", path)
    git(repo, "commit", "-qm", f"{path} {value}", at=at)
    return git(repo, "rev-parse", "HEAD")


def init(repo: Path) -> Path:
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "user@example.org")
    git(repo, "config", "user.name", "Writer")
    # Git's log says that the root was there before any branch was made.
    commit(repo, "a.py", "A = 1", at="2026-12-01T00:00:00+00:00")
    return repo


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> paths.HarnessPaths:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("T3CODE_THREAD_ID", "writer")
    return paths.resolve()


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return init(tmp_path / "root")


def below(root: Path, shape: str) -> Path:
    """Another repository below the root, in one of the shapes that people have."""
    comp = init(root.parent / "source")
    at = root / ("libs/comp" if shape == "deeper submodule" else "comp")
    if shape == "clone":
        git(root, "clone", "-q", str(comp), "comp")
        (root / ".git/info/exclude").write_text("/comp\n")
    else:
        if shape == "older submodule":
            git(root, "clone", "-q", str(comp), "comp")
        git(root, "submodule", "add", "-q", str(comp), str(at.relative_to(root)))
        git(root, "commit", "-qm", "component")
        assert (at / ".git").is_dir() == (shape == "older submodule")
    git(at, "config", "user.email", "user@example.org")
    git(at, "config", "user.name", "Writer")
    return at


def topic(repo: Path, name: str = "topic") -> Path:
    """A branch with one commit, in a checkout outside the workspace."""
    checkout = repo.parent / f"task-{repo.name}-{name}"
    if repo.parent.name in ("root", "group"):
        checkout = repo.parent.parent / checkout.name
    git(repo, "worktree", "add", "-qb", name, str(checkout))
    commit(checkout, f"{name}.py", "X = 1")
    return checkout


SHAPES = ["new submodule", "older submodule", "deeper submodule", "clone"]


@pytest.mark.parametrize("shape", ["new submodule", "older submodule", "clone"])
def test_only_a_repository_of_its_own_is_a_nested_one_and_cleaned_up(
    cfg: paths.HarnessPaths, root: Path, shape: str
) -> None:
    store = Path(git(below(root, shape), "rev-parse", "--absolute-git-dir"))
    lock = store / "index.t3-refresh-99999999-42.lock"
    lock.touch()
    os.utime(lock, (1, 1))
    checks = {c.code: c for c in onboarding.workspace_checks(root, cfg)}
    layout = checks["workspace.nested_git"]
    own = shape == "clone"
    assert (layout.state, "(comp)" in layout.message) == (
        ("you", True) if own else ("ok", False)
    ), layout
    assert ("one git repo with 1 submodule(s)" in layout.message) is not own
    assert gc.clean_dead_git_locks(root) == own and lock.exists() is not own
    if own:
        return
    # It says that it does not know, and calls nothing a trap.
    (root / ".git/index").write_text("damaged")
    (layout,) = (
        c
        for c in onboarding.workspace_checks(root, cfg)
        if c.code == "workspace.nested_git"
    )
    assert layout.state == "you" and "Git could not say" in layout.message


def test_a_submodule_is_looked_after_in_the_repository_that_names_it(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    comp = below(root, "new submodule")
    git(root, "remote", "add", "origin", str(root.parent / "offline"))
    git(root, "update-ref", LINE, "HEAD")
    (root / ".harness.toml").write_text('[parity.repos]\ncomp = "origin/main"\n')
    git(root, "add", ".harness.toml")
    git(root, "commit", "-qm", "settings")
    git(root, "update-ref", LINE, "HEAD")
    snap = parity.leftovers_snapshot(cfg, root)
    # A setting for a submodule stays a valid one.
    assert [r["path"] for r in snap["repos"]] == [str(root)] and snap["ready"], snap
    cleaned = gc.cleanup_worktrees_and_branches(root, config=cfg, apply=True)
    assert cleaned["issues"] == []
    # A path in it still belongs to it.
    assert radar.discover_repos(root) == [root, comp]
    (comp / "a.py").write_text("A = 2\n")
    checked = verify.verify_changed(cfg, root, ACTOR, ["comp/a.py"], run_tests=False)
    assert checked["ok"], checked


def group(folder: Path, *names: str) -> Path:
    folder.mkdir()
    for name in names:
        init(folder / name)
    return folder


def task_with_submodules(root: Path) -> Path:
    """A linked checkout keeps its own stores for the submodules in it."""
    task = root.parent / "task"
    git(root, "worktree", "add", "-qb", "topic", str(task))
    git(task, "submodule", "update", "-q", "--init", "--recursive")
    for at in (task / "comp", task / "comp/inner"):
        if at.exists():
            git(at, "config", "user.email", "user@example.org")
            git(at, "config", "user.name", "Writer")
    return task


def landed_with_a_submodule(
    cfg: paths.HarnessPaths, root: Path, files: list[str], *, handed_in: bool = True
) -> tuple[str, str]:
    """An item whose work is on the line. The root's checkout of the submodule still has the commit before it.

    Returns the item and the commit that the root names for the submodule.
    """
    comp = below(root, "new submodule")
    git(root, "remote", "add", "origin", str(root.parent / "never"))
    git(root, "update-ref", LINE, "HEAD")
    git(root, "branch", "-q", "--set-upstream-to=origin/main")
    task = task_with_submodules(root)
    git(task / "comp", "update-ref", LINE, "HEAD")
    wid = work.start_work(
        cfg, task, ACTOR, title="Below", offline=True, raw_files=files
    )["item"]["id"]
    new = commit(task / "comp", "a.py", "A = 2")
    if "a.py" in files:
        commit(task, "a.py", "A = 3")
    git(task, "commit", "-qm", "next", "comp")
    if handed_in:
        assert work.submit_work(cfg, task, ACTOR, work_id=wid)["ok"]
    git(comp, "fetch", "-q", str(task / "comp"), f"{new}:refs/kept/{new}")
    git(root, "merge", "-q", "--ff-only", "topic")
    git(root, "update-ref", LINE, "HEAD")
    assert git(comp, "rev-parse", "HEAD") != new
    return wid, new
