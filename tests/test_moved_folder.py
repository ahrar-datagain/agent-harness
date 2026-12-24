"""A thread that came from another machine stands in a folder with a small Git folder of T3's on top. For the harness it
works in the project all the same: what others there hold, it sees, and they see what it holds."""

import subprocess
from pathlib import Path

import pytest

from harness_core import locks, paths, radar
from harness_core.actor import Actor


def git(folder: Path, *args: str) -> None:
    own = ("-c", "user.name=t", "-c", "user.email=t@localhost")
    subprocess.run(["git", *own, "-C", str(folder), *args], check=True)


@pytest.fixture
def shop(tmp_path: Path, isolated_agent_environment: None) -> tuple[Path, Path]:
    """The project's own folder, and that of a thread that moved here."""
    project = tmp_path / "Documents/shop"
    takes_in = project.with_name("shop_moved")
    for folder in (project / "api", project / "web", takes_in):
        folder.mkdir(parents=True)
        git(folder, "init", "-qb", "main")
        git(folder, "commit", "-q", "--allow-empty", "-m", "first")
    (takes_in / ".git/info").mkdir(exist_ok=True)
    (takes_in / ".git/info/exclude").write_text("*\n")
    thread = tmp_path / ".t3/worktrees/shop_moved/fix"
    git(takes_in, "worktree", "add", "-qb", "fix", str(thread))
    for name in ("api", "web"):
        git(project / name, "worktree", "add", "-qb", "fix", str(thread / name))
    return project, thread


def test_a_moved_thread_and_its_neighbours_see_what_the_other_holds(
    shop: tuple[Path, Path],
) -> None:
    project, thread = shop
    config = paths.resolve()
    assert radar.canonical_workspace(thread) == project
    assert radar.canonical_workspace(project.with_name("shop_moved")) == project
    assert radar.checkout_label(thread) == "worktree:fix"
    one, two = Actor("one", "claude", True), Actor("two", "claude", True)
    locks.acquire_lock(config, thread, one, "qa-deploy")
    assert [row["name"] for row in locks.list_locks(config, project)] == ["qa-deploy"]
    radar.claim_paths(config, thread, one, ["api/a.py"])
    _, collisions = radar.claim_paths(config, project, two, ["api/a.py"])
    assert collisions


def test_what_an_agent_adds_to_the_ignored_files_changes_nothing(
    shop: tuple[Path, Path],
) -> None:
    project, thread = shop
    ignored = project.with_name("shop_moved") / ".git/info/exclude"
    ignored.write_text("*\n# an agent\n**/.agent/lock\n**/.agent/state/\n")
    assert radar.canonical_workspace(thread) == project
    # Without the line that ignores everything it is somebody's repository.
    ignored.write_text("*.log\n# *\n**/.agent/lock\n")
    assert radar.canonical_workspace(thread) == project.with_name("shop_moved")


def test_a_project_that_only_has_such_a_name_stays_what_it_is(
    shop: tuple[Path, Path],
) -> None:
    project, _ = shop
    for name in ("tools", "tools_moved", "alone_moved"):
        project.with_name(name).mkdir()
    for name in ("tools_moved", "alone_moved"):
        git(project.with_name(name), "init", "-q")
        assert radar.canonical_workspace(project.with_name(name)).name == name
    # A repository of its own beside it: then the folder takes in nobody's threads.
    git(project, "init", "-q")
    assert (
        radar.canonical_workspace(project.with_name("shop_moved")).name == "shop_moved"
    )
