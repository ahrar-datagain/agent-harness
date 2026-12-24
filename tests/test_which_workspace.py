"""Which folder is the workspace: a repository, or the folder around it. A folder that merely holds projects beside each
other is none."""

import os
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from harness_cli import onboarding
from harness_core import inbox, paths, radar, unit_board, workspace_policy
from harness_core.actor import Actor

ONE, TWO = Actor("one", "claude", True), Actor("two", "claude", True)


@pytest.fixture
def home(isolated_agent_environment: None) -> Path:
    return Path.home().resolve()


def repository(folder: Path) -> Path:
    (folder / ".git").mkdir(parents=True)
    return folder


def linked(folder: Path, main: Path) -> Path:
    folder.mkdir(parents=True)
    (folder / ".git").write_text(f"gitdir: {main}/.git/worktrees/{folder.name}\n")
    return folder


def group(folder: Path) -> Path:
    """A project of several repositories, without a mark."""
    repository(folder / "api")
    repository(folder / "web")
    return folder


def enrol(folder: Path) -> None:
    store = paths.resolve().teams_dir / inbox.identity(folder) / "work.sqlite3"
    store.parent.mkdir(parents=True)
    store.touch()


@pytest.mark.parametrize("where", ["Documents", "Desktop", "Downloads", "."])
def test_nothing_belongs_together_in_a_folder_that_everybody_has(
    home: Path, where: str
) -> None:
    here = repository(home / where / "tool")
    assert radar.resolve_workspace(here) == here
    repository(home / where / "game")
    assert radar.resolve_workspace(here) == here
    assert radar.resolve_workspace(here / "src") == here
    # Only there. In a folder with the same name anywhere else they can belong together.
    deeper = group(home / "work/Documents")
    assert radar.resolve_workspace(deeper / "api") == deeper


def a_group(beside: Path) -> None:
    group(beside / "shop")


def a_group_in_a_repository(beside: Path) -> None:
    repository(group(beside / "shop"))


def a_project_of_t3(beside: Path) -> None:
    repository(beside / "shop/api")
    (beside / "shop/t3.json").write_text("{}")


def a_team(beside: Path) -> None:
    enrol(repository(beside / "shop"))


@pytest.mark.parametrize(
    "workspace", [a_group, a_group_in_a_repository, a_project_of_t3, a_team]
)
def test_a_folder_with_a_workspace_in_it_is_none(
    home: Path, workspace: Callable[[Path], None]
) -> None:
    code = home / "code"
    tool, game = repository(code / "tool"), repository(code / "game")
    # Single ones cannot be told apart from a project of several repositories.
    assert radar.resolve_workspace(tool) == code
    workspace(code)
    assert radar.resolve_workspace(tool) == tool
    assert radar.resolve_workspace(game) == game
    assert radar.workspace_id(tool) != radar.workspace_id(game)
    # The workspace in it stays one.
    inside = next(p for p in (code / "shop/api", code / "shop") if p.exists())
    assert radar.resolve_workspace(inside) == code / "shop"


@pytest.mark.parametrize("mark", [".git", "t3.json", ".harness.toml", "team"])
def test_a_folder_that_says_so_is_one_whatever_is_in_it(home: Path, mark: str) -> None:
    holds = home / "Documents"
    group(holds / "shop")
    tool = repository(holds / "tool")
    repository(holds / "game")
    assert radar.resolve_workspace(tool) == tool
    if mark == "team":
        enrol(holds)
    elif mark == ".git":
        repository(holds)
    else:
        (holds / mark).write_text("{}" if mark == "t3.json" else "")
    assert not radar.merely_holds(holds)
    assert radar.resolve_workspace(tool) == holds
    assert workspace_policy.location(tool).path == (
        holds / mark if mark == ".harness.toml" else None
    )


def test_what_lies_in_a_project_does_not_take_it_apart(home: Path) -> None:
    shop = group(home / "Documents/shop")
    api, web = shop / "api", shop / "web"
    for name in ("fix", "next"):
        linked(shop / "worktrees" / name / "api", api)
    linked(shop / "worktrees/api", api)
    linked(shop / "worktrees/web", web)
    group(shop / "node_modules")
    group(shop / ".cache")
    repository(shop / "reference/other")
    (api / "t3.json").write_text("{}")
    (shop / "notes.txt").touch()
    for member in (api, web):
        assert radar.resolve_workspace(member) == shop


def test_the_folder_of_a_thread_is_its_workspace(home: Path) -> None:
    shop, tool = (
        group(home / "Documents/shop"),
        repository(home / "Documents/tool"),
    )
    threads = home / ".t3/worktrees"
    several = threads / "shop/fix"
    for name in ("api", "web"):
        linked(several / name, shop / name)
    one = linked(threads / "tool/fix", tool)
    linked(threads / "tool/next", tool)
    assert radar.resolve_workspace(several / "api") == several
    assert radar.canonical_workspace(several) == shop
    assert radar.resolve_workspace(one) == one
    assert radar.canonical_workspace(one) == tool
    assert radar.repo_key(one, one) == "tool"
    assert radar.repo_key(several / "api", several) == "api"
    # Of a project with several repositories a thread can also have one.
    linked(threads / "shop/small/api", shop / "api")
    assert radar.canonical_workspace(threads / "shop/small") == shop


def test_the_folder_of_a_thread_goes_the_way_of_its_project(home: Path) -> None:
    """It has none of the marks, and what lies in it can look like a workspace of its own."""
    marked = group(home / "Documents/shop")
    (marked / ".harness.toml").touch()
    mine = home / ".t3/worktrees/shop/fix"
    for name in ("api", "web"):
        linked(mine / name, marked / name)
    # Two folders with a repository in it, as in a checkout with parts that are repositories.
    for name in ("one", "two"):
        repository(mine / "api" / name)
        repository(marked / "api" / name)
    assert radar.resolve_workspace(marked / "api") == marked
    assert radar.resolve_workspace(mine / "api") == mine
    assert radar.workspace_id(mine) == radar.workspace_id(marked)
    # Without the mark each repository is one of its own, in the thread as well.
    (marked / ".harness.toml").unlink()
    for name in ("api", "web"):
        assert radar.resolve_workspace(marked / name) == marked / name
        there = radar.resolve_workspace(mine / name)
        assert radar.canonical_workspace(there) == marked / name


def test_a_folder_with_a_checkout_of_a_single_project_is_not_the_folder_of_all(
    home: Path,
) -> None:
    tool, game = (repository(home / "Documents" / name) for name in ("tool", "game"))
    mine = linked(home / "trial/tool", tool).parent
    assert radar.canonical_workspace(mine) == mine
    assert radar.canonical_workspace(mine / "tool") == tool
    # Several of them: here somebody works in the folder of all projects as if it was one.
    linked(mine / "game", game)
    assert radar.canonical_workspace(mine) == home / "Documents"


def test_a_claim_from_the_folder_around_stays_one(home: Path) -> None:
    config, holds = paths.resolve(), home / "Documents"
    tool = repository(holds / "tool")
    repository(holds / "game")
    thread = linked(home / ".t3/worktrees/tool/fix", tool)
    now = int(time.time())
    # As it is stored where the folder of all projects has counted as the workspace.
    radar.claim_paths(config, holds, ONE, ["tool/a.py", "game/a.py", "tool.py"])
    radar.claim_paths(config, holds, TWO, ["tool/b.py"])
    seen = {
        here: radar.active_claims(config, here, now=now)[0] for here in (tool, thread)
    }
    for here, claims in seen.items():
        assert {(c.path, c.thread_id, c.checkout) for c in claims} == {
            ("a.py", "one", str(tool)),
            ("b.py", "two", str(tool)),
        }
        three = Actor(here.name, "claude", True)
        _, collisions = radar.claim_paths(config, here, three, ["a.py", "c.py"])
        assert "one" in {c.thread_id for c in collisions}
    # It is said once if the same thread has claimed the file here as well.
    radar.claim_paths(config, tool, TWO, ["b.py"])
    held = [(c.path, c.thread_id) for c in radar.active_claims(config, tool)[0]]
    assert held.count(("b.py", "two")) == held.count(("a.py", "one")) == 1
    # A claim ends in the folder around when it ends there, and here too.
    late = now + radar.DEFAULT_LEASE_MINUTES * 60 + 60
    assert not radar.claims_from_around(config, tool, now=late)


def test_whoever_claimed_from_the_folder_around_can_release_in_the_repository(
    home: Path,
) -> None:
    config, holds = paths.resolve(), home / "Documents"
    tool = repository(holds / "tool")

    def left() -> set[tuple[str, str]]:
        return {(c.path, c.thread_id) for c in radar.active_claims(config, holds)[0]}

    radar.claim_paths(config, holds, ONE, ["tool/a.py", "tool/b.py", "game/a.py"])
    radar.claim_paths(config, holds, TWO, ["tool/a.py"])
    assert radar.release_paths(config, tool, "one", ["a.py"]) == 1
    assert left() == {("tool/b.py", "one"), ("game/a.py", "one"), ("tool/a.py", "two")}
    # All of one's own in this repository, wherever it was claimed, and nothing in another one.
    radar.claim_paths(config, tool, ONE, ["c.py"])
    assert radar.release_paths(config, tool, "one") == 2
    assert left() == {("game/a.py", "one"), ("tool/a.py", "two")}
    # The end of a session releases it wherever it was claimed.
    radar.release_thread_everywhere(config, TWO, extra_workspace=tool)
    assert left() == {("game/a.py", "one")}


@pytest.mark.parametrize("beside", [1, 1000])
def test_how_much_is_looked_at_does_not_grow_with_the_projects(
    home: Path, beside: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    here = repository(home / "Documents/tool")
    many = group(home / "code/shop").parent
    there = repository(many / "tool")
    for number in range(beside):
        repository(home / f"Documents/p{number:04}")
        repository(many / f"p{number:04}")
    looked: list[str] = []
    scan = os.scandir

    def counted(path: Any = ".") -> Any:
        looked.append(str(path))
        return scan(path)

    monkeypatch.setattr(os, "scandir", counted)
    assert radar.resolve_workspace(here) == here
    assert looked == [str(home / "Documents")]
    # Anywhere else it ends at the first workspace, and at the latest when there is too much for a single project.
    looked.clear()
    monkeypatch.setattr(radar, "_MOST_INSIDE", 20)
    assert radar.resolve_workspace(there) == there
    assert len(looked) <= 25


def test_folders_beside_each_other_are_counted_and_looked_at_once(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code = group(home / "code")
    for number in range(30):
        (code / f"empty{number}").mkdir()
    looked: list[str] = []
    scan = os.scandir

    def counted(path: Any = ".") -> Any:
        looked.append(str(path))
        return scan(path)

    monkeypatch.setattr(os, "scandir", counted)
    # A team anywhere has every folder above asked for its workspace as well.
    enrol(repository(home / "team/one"))
    assert radar.resolve_workspace(code / "api") == code
    assert len(looked) == len(set(looked))
    looked.clear()
    monkeypatch.setattr(radar, "_MOST_BESIDE", 20)
    assert radar.resolve_workspace(code / "api") == code / "api"
    assert len(looked) < 10


def test_a_repository_that_leads_nowhere_is_no_plain_folder(home: Path) -> None:
    code = group(home / "code")
    broken = code / "broken"
    broken.mkdir()
    (broken / "t3.json").write_text("{}")
    assert radar.resolve_workspace(code / "api") == code / "api"
    (broken / ".git").symlink_to(home / "gone")
    assert radar.resolve_workspace(code / "api") == code


def test_a_home_folder_that_nobody_can_name_stops_no_hook(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code = group(home / "code")

    def nobody() -> Path:
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(Path, "home", nobody)
    assert radar.resolve_workspace(code / "api") == code


def test_a_folder_with_too_much_in_it_is_no_single_project(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code = group(home / "code")
    for number in range(5):
        (code / f"api/{number}").touch()
    assert radar.resolve_workspace(code / "api") == code
    monkeypatch.setattr(radar, "_MOST_INSIDE", 5)
    assert radar.resolve_workspace(code / "api") == code / "api"
    (code / "t3.json").write_text("{}")
    assert radar.resolve_workspace(code / "api") == code


def test_a_folder_that_nobody_can_read_says_nothing(home: Path) -> None:
    code = group(home / "code")
    closed = code / "closed"
    closed.mkdir(mode=0)
    try:
        assert radar.resolve_workspace(code / "api") == code
    finally:
        closed.chmod(0o700)


@pytest.fixture
def projects(home: Path) -> Path:
    """Two repositories of Git beside each other."""
    for name in ("tool", "game"):
        folder = home / "Documents" / name
        subprocess.run(["git", "init", "-qb", "main", str(folder)], check=True)
        own = ("-c", "user.name=t", "-c", "user.email=t@localhost")
        first = ("commit", "-q", "--allow-empty", "-m", "first")
        subprocess.run(["git", *own, "-C", str(folder), *first], check=True)
        (folder / f"{name}.txt").touch()
    return home / "Documents"


def test_the_units_show_a_claim_from_the_folder_around(projects: Path) -> None:
    config, tool = paths.resolve(), projects / "tool"
    radar.claim_paths(config, projects, ONE, ["tool/a.py", "tool/b.py", "game/a.py"])

    def claimed() -> list[int]:
        units = unit_board.observe(config, tool)["units"]
        return [unit["claimed_paths"] for unit in units if unit["kind"] == "claim"]

    assert claimed() == [2]
    radar.claim_paths(config, tool, ONE, ["b.py", "c.py"])
    assert claimed() == [3]


def test_doctor_asks_for_no_mark_where_projects_only_lie_beside_each_other(
    projects: Path,
) -> None:
    def said(folder: Path) -> tuple[str, str]:
        checks = onboarding.workspace_checks(folder, paths.resolve())
        found = next(c for c in checks if c.code == "workspace.t3_config")
        return found.state, found.message

    state, message = said(projects)
    assert state == "ok"
    assert "Each of them is a workspace of its own" in message
    shop = projects.rename(projects.with_name("shop"))
    state, message = said(shop)
    assert state == "you"
    assert "no t3.json" in message


def test_the_brief_of_a_session_is_about_its_project(projects: Path) -> None:
    workspace = radar.resolve_workspace(projects / "tool")
    said, _ = radar.build_brief(paths.resolve(), workspace, self_thread="one")
    assert "(tool)" in said
    assert "game" not in said
