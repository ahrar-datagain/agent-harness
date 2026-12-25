"""Each way in which a name can be damaged, against each question whose answer decides something.

One row alone proves little: what is safe for a landing was not for a migration number, or for what counts as published.
So a new way goes into `HURTS`, and a new question into `answers`.
"""

import os
import shutil
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from harness_core import land, landings, own_changes, parity, proof_plan
from harness_core.errors import HarnessError

from .test_migration_map import World, ask

SHY = "refs/heads/sub/shy"
ROOT = "refs/heads/main"
FEATURE = "refs/remotes/origin/feature"
QA = "refs/remotes/origin/qa"
MAIN = "refs/remotes/origin/main"
NOTHING = "0" * 40


def store(world: World) -> Path:
    return world.repo / ".git"


def writes(ref: str, text: str) -> Callable[[World], object]:
    return lambda world: (store(world) / ref).write_text(text)


def shuts(name: str) -> Callable[[World], None]:
    return lambda world: (store(world) / name).chmod(0)


def packed(world: World) -> Path:
    world.git("pack-refs", "--all")
    return store(world) / "packed-refs"


def on_nothing(ref: str) -> Callable[[World], None]:
    def hurt(world: World) -> None:
        file, tip = packed(world), world.git("rev-parse", ref)
        text = file.read_text()
        assert f"{tip} {ref}\n" in text
        file.write_text(text.replace(f"{tip} {ref}\n", f"{NOTHING} {ref}\n"))

    return hurt


def older_below(world: World) -> None:
    """Git has packed it when it stood on the line, and no log says that it went on."""
    tip = world.git("rev-parse", SHY)
    world.git("update-ref", SHY, ROOT)
    packed(world)
    world.git("update-ref", SHY, tip)
    shutil.rmtree(store(world) / "logs/refs/heads/sub")
    (store(world) / SHY).write_text("")


def with_a_line_break(world: World) -> None:
    tip = world.git("rev-parse", SHY)
    (store(world) / "refs/heads/main\nbar").write_text(tip + "\n")


def checkout(head: str) -> Callable[[World], None]:
    """One on no branch. Only its own `HEAD` has the commit."""

    def hurt(world: World) -> None:
        at = world.base / "trees/loose"
        world.git("worktree", "add", "-q", "--detach", str(at), SHY)
        world.add(at, "1159_loose", "UPDATE a SET b = 2", parent="1158")
        (store(world) / "worktrees/loose/HEAD").write_text(head)

    return hurt


def table(which: str, text: str | None) -> Callable[[World], None]:
    """The other way in which Git can keep names. Without a text nobody may open the file."""

    def hurt(world: World) -> None:
        world.git("refs", "migrate", "--ref-format=reftable")
        (file,) = (store(world) / "reftable").glob(which)
        file.chmod(0o600)
        if text is None:
            file.chmod(0)
        else:
            file.write_text(text)

    return hurt


# What it hides: a branch of this repository, one of the server that is no line, a line, the root's own branch, or
# nobody knows what.
HURTS: dict[str, tuple[str, Callable[[World], object]]] = {
    "healthy": ("", lambda _: None),
    "branch, empty": ("branch", writes(SHY, "")),
    "branch, words": ("branch", writes(SHY, "hello\n")),
    "branch, zeros": ("branch", writes(SHY, NOTHING + "\n")),
    "branch, shut": ("branch", shuts(SHY)),
    "branch, an older one below it": ("branch", older_below),
    "branch, on nothing": ("branch", on_nothing(SHY)),
    "a checkout, empty": ("branch", checkout("")),
    "a checkout, zeros": ("branch", checkout(NOTHING + "\n")),
    "a name with a line break": ("branch", with_a_line_break),
    "a folder of branches, shut": ("all", shuts("refs/heads/sub")),
    "at the server, empty": ("server", writes(FEATURE, "")),
    "at the server, on nothing": ("server", on_nothing(FEATURE)),
    "line, empty": ("line", writes(QA, "")),
    "line, on nothing": ("line", on_nothing(QA)),
    "another line, on nothing": ("other line", on_nothing(MAIN)),
    "root, empty": ("root", writes(ROOT, "")),
    "root, on nothing": ("other line", on_nothing(ROOT)),
    "all branches, shut": ("all", shuts("refs/heads")),
    "the server, shut": ("all", shuts("refs/remotes/origin")),
    "packed, empty": ("all", lambda world: packed(world).write_text("")),
    "packed, words": ("all", lambda world: packed(world).write_text("hello\n")),
    "packed, shut": ("all", lambda world: packed(world).chmod(0)),
    "list of tables, empty": ("all", table("tables.list", "")),
    "list of tables, words": ("all", table("tables.list", "hello\n")),
    "table, words": ("all", table("*.ref", "hello")),
    "table, shut": ("all", table("*.ref", None)),
}


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    """`sub/shy` has a migration that is nowhere else, and the root follows the line `qa`."""
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    one = World(tmp_path)
    server = tmp_path / "server"
    one.git("clone", "-q", "--bare", str(one.repo), str(server))
    one.git("remote", "add", "origin", str(server))
    at = one.branch("sub/shy")
    one.add(at, "1158_shy", "UPDATE a SET b = 1")
    one.git("worktree", "remove", str(at))
    tip = one.git("commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "feature")
    one.git("update-ref", FEATURE, tip)
    one.git("branch", "-q", "--set-upstream-to=origin/qa", "main")
    yield one
    for top, folders, files in os.walk(one.repo / ".git"):
        for name in (*folders, *files):
            Path(top, name).chmod(0o700)


def answers(world: World, tip: str, line: str) -> dict[str, Any]:
    """What each of them says. One that raises refuses."""
    repo = world.repo
    row = landings.Landing("sub/shy", line, tip, ["sub/shy"], root_branch="main")

    def scan() -> list[str]:
        (found,) = parity.leftovers_snapshot(world.config, repo)["repos"]
        return [issue["code"] for issue in found["issues"]]

    asked: dict[str, Callable[[], Any]] = {
        "number": lambda: ask(world, repo, "me")["ok"],
        "pushed": lambda: land.pushed([repo], tip, {}),
        "approved": lambda: proof_plan.approved_settings(repo, [repo])[repo].issue,
        "published": lambda: own_changes.published(repo, [QA], ())[0],
        "scan": scan,
        "landed": lambda: len(landings.went(repo, [row])),
    }
    said: dict[str, Any] = {}
    for what, question in asked.items():
        try:
            said[what] = question()
        except HarnessError:
            said[what] = "refuses"
    return said


@pytest.mark.parametrize("how", HURTS)
def test_no_damage_is_taken_for_a_name_that_is_not_there(
    world: World, how: str
) -> None:
    hides, hurt = HURTS[how]
    tip, line = world.git("rev-parse", SHY), world.git("rev-parse", QA)
    lines = sorted([line, world.git("rev-parse", MAIN)])
    hurt(world)
    said = answers(world, tip, line)
    # What is hidden can have any number.
    assert said["number"] is (how == "healthy") or hides == "server"
    # Nobody has pushed it.
    assert said["pushed"] in (False, None)
    sure = hides not in ("line", "root", "all")
    assert said["approved"] == ("" if sure else "unknown")
    # Not one that is less, and not one that nobody has published.
    assert said["published"] in (lines, "refuses")
    assert said["published"] == lines or hides == "all"
    # Whoever looks at everything is told.
    told = {"parity_name_unreadable", "parity_names_unreadable", "parity_line_missing"}
    # Of a list of all names that is no such list Git gives none at all.
    told.add("parity_scan_failed")
    assert bool(told & {*said["scan"]}) is (how != "healthy")
    # The root has it. Where nobody can see that, nobody says no.
    assert said["landed"] in (1, "refuses")
