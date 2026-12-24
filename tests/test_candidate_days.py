"""What is said of a commit X that a printed command takes out, one day for each state of X.

Unit a gets the answer, and every other unit comes after it. "nobody brings X" and "b undid X"
are the two ways to name it. No rebase is printed then.
"""

import json
import os
import re
import shlex
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import harness_cli

pytestmark = pytest.mark.usefixtures("isolated_agent_environment", "candidate_enabled")
LINE = "refs/remotes/origin/main"
TEN = [f"line{n}" for n in range(10)]


class Repo:
    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(parents=True)
        self.git("init", "-qb", "main")
        self.git("config", "user.name", "Writer")
        self.git("config", "user.email", "writer@example.test")
        self.git("remote", "add", "origin", str(root))
        self.make("main", "s", "\n".join(TEN))
        self.git("update-ref", LINE, "main")

    def git(self, *args: str, ok: bool = True) -> str:
        # Another date, so that a copy never gets the ID of its original.
        self.clock = getattr(self, "clock", 1_800_000_000) + 60
        done = subprocess.run(
            ["git", "-C", str(self.root), "-c", "core.editor=true", *args],
            env={**os.environ, "GIT_COMMITTER_DATE": f"{self.clock} +0000"},
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert not (ok and done.returncode), done.stderr
        return done.stdout.strip()

    def make(
        self, branch: str, path: str, text: str, on: str = "", say: str = ""
    ) -> str:
        """One commit on a branch, which starts anew if `on` says where."""
        if on:
            self.git("switch", "-qC", branch, on)
        elif branch != "main":
            self.git("switch", "-q", branch)
        (self.root / path).parent.mkdir(parents=True, exist_ok=True)
        (self.root / path).write_text(text)
        self.git("add", "--", path)
        self.git("commit", "-qm", say or text)
        return self.git("rev-parse", "HEAD")

    def on(self, branch: str, *args: str) -> None:
        self.git("switch", "-q", branch)
        self.git(*args)

    def amend(self, branch: str, path: str, text: str) -> None:
        self.git("switch", "-q", branch)
        (self.root / path).write_text(text)
        self.git("commit", "-qa", "--amend", "--no-edit")


class Day(Repo):
    """One repository and its candidate. With `sides`, several repositories in a workspace."""

    def __init__(
        self, root: Path, cap: pytest.CaptureFixture[str], *sides: str
    ) -> None:
        self.cap, self.workspace, self.units = cap, root, set[str]()
        self.sides = {side: Repo(root / side) for side in sides}
        if not sides:
            super().__init__(root)

    def ask(self, *args: str, ok: bool = True) -> dict[str, Any]:
        where = ["--workspace", str(self.workspace), "--json"]
        for repo in self.sides.values() or [self]:
            repo.git("switch", "-q", "main")
        code = harness_cli.main(["candidate", *args, *where])
        answer: dict[str, Any] = json.loads(self.cap.readouterr().out)
        assert code == (0 if ok else 3), answer
        return answer

    def hand_in(self, unit: str, *more: str, ok: bool = True) -> str:
        """Accept the branch of this name, again if the unit is listed."""
        again = ["--again"] if unit in self.units else []
        sources = [f"--source={side}={unit}" for side in more if side in self.sides]
        options = [option for option in more if option not in self.sides]
        said = self.ask(
            *("accept", unit, "--owner", f"writer-{unit}"),
            *(sources or ["--source", unit]),
            *(again if "once" not in more else []),
            *(option for option in options if option != "once"),
            ok=ok,
        )
        self.units.add(unit)
        return said.get("message", "")

    def publish(self, tip: str) -> None:
        self.on("main", "merge", "-q", "--ff-only", tip)
        self.git("update-ref", LINE, "main")
        self.ask("refresh")

    @property
    def line(self) -> str:
        return self.ask("status")["testing"]["repo"]


def ten(**lines: str) -> str:
    """The ten lines, `_4` in place of the fourth."""
    return "\n".join(lines.get(f"_{n}", line) for n, line in enumerate(TEN))


def commands(message: str, start: str) -> list[list[str]]:
    said = message.split("`")[1::2]
    return [shlex.split(one)[1:] for one in said if one.startswith(start)]


def named(message: str) -> str:
    """What a message says of the commits that go, without their IDs."""
    title = re.compile(r"'[0-9a-f]{7,} (.*?)(?:\\n.*?)?'")
    nobody = re.findall(r"Nobody else brings (.+?) to the line", message)
    undone = re.findall(r"no longer has (.+?), ([^,]+?) undid it", message)
    said = [f"nobody brings {names}" for names in nobody]
    said += [f"{by} undid {names}" for names, by in undone]
    return title.sub(r"\1", ", ".join(said))


type Play = Callable[[Day], object]
REBASE: dict[str, tuple[Play, str]] = {}
REPLACE: dict[str, tuple[Play, str]] = {}
PARENT: dict[str, tuple[Play, str]] = {}


def day(table: dict[str, tuple[Play, str]], name: str, answer: str = ""):
    def add(play: Play) -> Play:
        table[name] = (play, answer)
        return play

    return add


# The fix of a is built on a later unit, and with it comes X.


def start(day: Day, order: str = "b", path: str = "x", text: str = "X") -> list[str]:
    first = day.make("a", "a", "first", "main")
    day.hand_in("a")
    x = day.make("a", path, text, first, say="X")
    child = day.make("b", "b", "child", x)
    day.make("c", "c", "beside it", x)
    for unit in order:
        day.hand_in(unit)
    day.make("a", "a2", "fix", child)
    return [first, x]


def undo(day: Day, unit: str, commit: str) -> None:
    day.on(unit, "revert", "--no-edit", commit)
    day.hand_in(unit)


def drop(day: Day, order: str = "b") -> list[str]:
    first, x = start(day, order)
    day.git("rebase", "--onto", first, x, "b")
    day.hand_in("b")
    return [first, x]


@day(REBASE, "nobody else has it", "nobody brings X")
def _(day: Day) -> None:
    drop(day)


@day(REBASE, "b has it")
def _(day: Day) -> None:
    start(day)


def copied(day: Day, **file: str) -> str:
    first, _ = start(day, **file)
    day.git("rebase", "--force-rebase", first, "b")
    return day.git("rev-parse", "b^")


@day(REBASE, "b has a copy")
def _(day: Day) -> None:
    copied(day)
    day.hand_in("b")


@day(REBASE, "k54, b undid its copy", "b undid X")
def _(day: Day) -> None:
    undo(day, "b", copied(day))


@day(REBASE, "k58, b undid it", "b undid X")
def _(day: Day) -> None:
    undo(day, "b", start(day)[1])


@day(REBASE, "k60a, c shares it and b undid it", "b undid X")
def _(day: Day) -> None:
    undo(day, "b", start(day, "bc")[1])


@day(REBASE, "c brought it and b undid it", "b undid X")
def _(day: Day) -> None:
    undo(day, "b", start(day, "cb")[1])


@day(REBASE, "a third unit undid it", "d undid X")
def _(day: Day) -> None:
    _, x = start(day)
    day.git("branch", "d", day.line)
    undo(day, "d", x)


@day(REBASE, "b overwrote it")
def _(day: Day) -> None:
    start(day)
    day.make("b", "x", "of b")
    day.hand_in("b")


@day(REBASE, "b overwrote its copy")
def _(day: Day) -> None:
    copied(day)
    day.make("b", "x", "of b")
    day.hand_in("b")


@day(REBASE, "k60f, c shares it and b overwrote it")
def _(day: Day) -> None:
    start(day, "bc")
    day.make("b", "x", "of b")
    day.hand_in("b")


@day(REBASE, "k60b, only c has it and is set aside", "nobody brings X")
def _(day: Day) -> None:
    drop(day, "bc")
    day.publish(day.make("p", "c", "published", "main"))


@day(REBASE, "only c has it and is on hold")
def _(day: Day) -> None:
    drop(day, "bc")
    day.ask("hold", "c", "--reason", "review")


@day(REBASE, "a copy is published")
def _(day: Day) -> None:
    _, x = drop(day)
    day.on("main", "cherry-pick", x)
    day.publish("main")


@day(REBASE, "a copy was published and undone", "the published line undid X")
def _(day: Day) -> None:
    _, x = drop(day)
    day.on("main", "cherry-pick", x)
    day.git("revert", "--no-edit", "HEAD")
    day.publish("main")


@day(REBASE, "it is published in one commit with the one after it")
def _(day: Day) -> None:
    a_first(day)
    day.make("a", "s", ten(_4="X"))
    more = day.make("a", "s", ten(_4="X, and more"))
    child = day.make("b", "b", "child", more)
    day.hand_in("b")
    day.make("a", "a2", "fix", child)
    day.git("rebase", "--onto", f"{more}~2", more, "b")
    day.hand_in("b")
    day.publish(day.make("p", "s", ten(_4="X, and more"), "main", say="squashed"))


@day(REBASE, "b undid it, brought it back and then changed it")
def _(day: Day) -> None:
    _, x = start(day)
    day.on("b", "revert", "--no-edit", x)
    day.git("revert", "--no-edit", "HEAD")
    day.make("b", "x", "of b")
    day.hand_in("b")


@day(REBASE, "a later unit went on from it")
def _(day: Day) -> None:
    start(day)
    day.make("y", "x", "X, and more", day.line)
    day.hand_in("y")


@day(REBASE, "b amended it")
def _(day: Day) -> None:
    _, x = start(day)
    child = day.git("rev-parse", "b")
    day.git("switch", "-qC", "b", x)
    day.amend("b", "x", "X, amended")
    day.git("cherry-pick", child)
    day.hand_in("b")


@day(REBASE, "a handed it in and is set aside", "nobody brings X")
def _(day: Day) -> None:
    x = day.make("a", "x", "X", "main")
    day.hand_in("a")
    child = day.make("b", "b", "child", x)
    day.hand_in("b")
    day.publish(day.make("p", "x", "published", "main"))
    day.make("a", "a2", "fix", child)


@day(REBASE, "b overwrote one part and removed the other", "b undid X")
def _(day: Day) -> None:
    copied(day, path="s", text=ten(_2="X", _7="X too"))
    day.make("b", "s", ten(_2="of b"))
    day.hand_in("b")


@day(REBASE, "b undid it and then changed the line beside it", "b undid X")
def _(day: Day) -> None:
    day.on("b", "revert", "--no-edit", copied(day, path="s", text=ten(_4="line4\nX")))
    day.make("b", "s", ten(_4="of b"))
    day.hand_in("b")


@day(REBASE, "b undid it and y changed the line beside it", "b undid X")
def _(day: Day) -> None:
    undo(day, "b", copied(day, path="s", text=ten(_4="line4\nX")))
    day.make("y", "s", ten(_4="of y"), "main")
    day.hand_in("y")


def renamed(day: Day) -> None:
    start(day, path="s", text=ten(_4="line4\nX"))
    day.on("b", "mv", "s", "t")
    day.git("commit", "-qm", "moved")
    day.make("b", "t", ten(), say="without it")


@day(REBASE, "b renamed the file and then undid it", "b undid X")
def _(day: Day) -> None:
    renamed(day)
    day.hand_in("b")


@day(REBASE, "b renamed the file, undid it, then changed beside it", "b undid X")
def _(day: Day) -> None:
    renamed(day)
    day.make("b", "t", ten(_4="of b"))
    day.hand_in("b")


@day(REBASE, "KNOWN LIMIT, b undid it and changed the line beside it in one commit")
def _(day: Day) -> None:
    """The line lacks X, and nothing says so. It cannot be told from "b overwrote it"."""
    copied(day, path="s", text=ten(_4="line4\nX"))
    day.make("b", "s", ten(_4="of b"))
    day.hand_in("b")


@day(REBASE, "nobody else has it, and y changed the line beside it", "nobody brings X")
def _(day: Day) -> None:
    first, x = start(day, path="s", text=ten(_4="line4\nX"))
    day.git("rebase", "--onto", first, x, "b")
    day.hand_in("b")
    day.make("y", "s", ten(_4="of y"), "main")
    day.hand_in("y")


# The same on ordinary days: what lies below the fix of a is the work of others alone.


def beside(day: Day, *units: str, **options: str) -> None:
    """The fix of a stands on the line with these units."""
    for unit in units:
        day.hand_in(unit, *options.values())
    day.make("a", "a2", "fix", day.line)


def a_first(day: Day) -> None:
    day.make("a", "a", "first", "main")
    day.hand_in("a")


@day(REBASE, "O1, b changed its own line again")
def _(day: Day) -> None:
    a_first(day)
    day.make("b", "s", ten(_4="b1"), "main")
    beside(day, "b")
    day.make("b", "s", ten(_4="b2"))
    day.hand_in("b")


@day(REBASE, "O1b, six of ten units have a review fix")
def _(day: Day) -> None:
    a_first(day)
    units = [f"u{n}" for n in range(10)]
    for unit in units:
        day.make(unit, unit, f"{unit}, v1", "main")
    beside(day, *units)
    for unit in units[:6]:
        day.make(unit, unit, f"{unit}, v2")
        day.hand_in(unit)


def migrations(day: Day, last: str) -> None:
    for n, down in ((1, "None"), (2, '"001"')):
        text = f'revision = "00{n}"\ndown_revision = {down}\n'
        day.make("main" if n == 1 else "m2", f"alembic/versions/m{n}.py", text, "main")
    day.git("update-ref", LINE, "main")
    a_first(day)
    day.make("m3", "alembic/versions/m3.py", f'revision = "003"\n{last}', "main")
    beside(day, "m2", "m3", chain="--rechain-migrations")


@day(REBASE, "O4, a re-chained migration without a newline at its end")
def _(day: Day) -> None:
    migrations(day, 'down_revision = "001"')


@day(REBASE, "O4b, a re-chained migration on several lines")
def _(day: Day) -> None:
    migrations(day, 'down_revision: str | None = (\n    "001"\n)\n')


@day(
    REBASE,
    "the first of two migrations was withdrawn",
    'nobody brings revision = "002" down_revision = "001",'
    " Re-chain Alembic revisions onto the integration head",
)
def _(day: Day) -> None:
    migrations(day, 'down_revision = "001"\n')
    day.ask("withdraw", "m2")


@day(REBASE, "b amended its own commit")
def _(day: Day) -> None:
    a_first(day)
    day.make("b", "b", "as handed in", "main")
    beside(day, "b")
    day.amend("b", "b", "after the review")
    day.hand_in("b")


@day(REBASE, "b took back a part of its own and changed the rest")
def _(day: Day) -> None:
    a_first(day)
    day.make("b", "s", ten(_2="b1", _7="b1"), "main")
    day.make("b", "s", ten(_2="b2"))
    beside(day, "b")
    day.make("b", "s", ten(_2="b3"))
    day.hand_in("b")


@day(REBASE, "b removed its own helper again", "b undid helper")
def _(day: Day) -> None:
    a_first(day)
    day.make("b", "helper", "helper", "main")
    beside(day, "b")
    undo(day, "b", "b")


@day(REBASE, "the line was made anew, with neighbours in one file")
def _(day: Day) -> None:
    a_first(day)
    day.make("b", "s", ten(_2="b"), "main")
    day.make("c", "s", ten(_4="c1"), "main")
    day.make("c", "s", ten(_4="c2"))
    beside(day, "b", "c")
    day.make("b", "b", "more")
    day.hand_in("b")


@pytest.fixture
def one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Day:
    monkeypatch.setenv("T3CODE_THREAD_ID", "lead")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    return Day(tmp_path / "repo", capsys)


@pytest.mark.parametrize("name", REBASE)
def test_a_fix_on_a_later_unit(one: Day, name: str) -> None:
    play, expected = REBASE[name]
    play(one)
    message = one.hand_in("a", ok=False)
    assert named(message) == expected and " which comes after it" in message
    # What only looks is always there, and shows what the message names.
    [look] = commands(message, "git log")
    assert expected.split(" ")[-1] in one.git(*look)
    rebase = commands(message, "git rebase")
    assert bool(rebase) == (not expected)
    if rebase:
        # Followed as printed, it changes nothing on the line but the fix of a.
        before = one.line
        one.on("a", *rebase[0])
        one.hand_in("a")
        assert one.git("diff", "--name-only", before, one.line) == "a2"


# A replacement: b leaves out what it had handed in.


def replaced(day: Day, order: str = "b") -> list[str]:
    first = day.make("z", "z", "z", "main")
    x = day.make("b", "x", "X", first)
    day.make("b", "b", "b1")
    day.make("c", "c", "beside it", x)
    for unit in ("z", *order):
        day.hand_in(unit)
    return [first, x]


@day(REPLACE, "O2, on a new base and with a second fix")
def _(day: Day) -> None:
    day.make("b", "s", ten(_4="b1"), "main")
    day.hand_in("b")
    day.git("rebase", "--force-rebase", "main", "b")
    day.make("b", "s", ten(_4="b2"))


@day(REPLACE, "k60c, c shares X and b had undone it", 'nobody brings Revert "X"')
def _(day: Day) -> None:
    first, x = replaced(day, "bc")
    undo(day, "b", x)
    day.make("b", "b", "b1", first)


@day(REPLACE, "c shares X and brings it from now on")
def _(day: Day) -> None:
    first, _ = replaced(day, "bc")
    day.make("b", "b", "b1", first)


@day(REPLACE, "c shares X and is set aside", "nobody brings X")
def _(day: Day) -> None:
    first, _ = replaced(day, "bc")
    day.publish(day.make("p", "c", "published", "main"))
    day.make("b", "b", "b1", first)


@day(REPLACE, "nobody else has X", "nobody brings X")
def _(day: Day) -> None:
    day.make("b", "b", "b1", replaced(day)[0])


@day(REPLACE, "X was amended")
def _(day: Day) -> None:
    day.make("b", "x", "X", "main")
    day.hand_in("b")
    day.amend("b", "x", "X, amended")


@day(REPLACE, "a fix was added")
def _(day: Day) -> None:
    replaced(day)
    day.make("b", "x", "X, and a fix")


@pytest.mark.parametrize("name", REPLACE)
def test_a_replacement(one: Day, name: str) -> None:
    play, expected = REPLACE[name]
    play(one)
    objects = one.git("count-objects", "-v")
    before = one.ask("status")
    message = one.hand_in("b", "once", ok=False)
    assert named(message) == expected
    assert len(commands(message, "git log")) == ("fix was added" not in name)
    # It was only tried out.
    assert one.ask("status") == before and one.git("count-objects", "-v") == objects
    command = message.split("To replace it run ")[1].removesuffix(".")
    one.ask(*shlex.split(command)[2:])


def test_a_replacement_that_clashes_says_that_nothing_was_checked(one: Day) -> None:
    replaced(one)
    one.make("y", "s", ten(_4="of y"), "main")
    one.hand_in("y")
    one.publish(one.make("p", "p", "published", "main"))
    one.make("b", "p", "clash", "main~1")
    message = one.hand_in("b", "once", ok=False)
    assert "What goes could not be checked: " in message and "'p'" in message
    assert "To replace it run harness candidate accept b " in message


# The parent a was corrected, and b, which stands on it, clashes with that.


@day(PARENT, "a added its correction")
def _(day: Day) -> None:
    old = day.make("a", "k", "first", "main")
    corrected(day, old, old)


@day(PARENT, "a dropped X", "nobody brings X")
def _(day: Day) -> None:
    first = day.make("a", "k", "first", "main")
    corrected(day, day.make("a", "x", "X"), first)


@day(PARENT, "a amended X")
def _(day: Day) -> None:
    x = day.make("a", "k", "X", "main")
    corrected(day, x, x)
    day.git("switch", "-qC", "a", x)
    day.amend("a", "k", "X, amended")


def corrected(day: Day, old: str, start: str) -> None:
    day.hand_in("a")
    day.make("b", "k", "second", old)
    day.hand_in("b")
    day.make("a", "k", "corrected", start)


@day(PARENT, "k60d2, a undid its own X and c shares it")
def _(day: Day) -> None:
    x = day.make("a", "x", "X", "main")
    keep = day.make("a", "f", "keep")
    day.make("c", "c", "beside it", x)
    day.hand_in("a")
    day.make("b", "k", "second", keep)
    day.hand_in("b")
    day.hand_in("c")
    day.git("switch", "-qC", "a", x)
    day.git("revert", "--no-edit", x)
    day.git("cherry-pick", keep)
    day.make("a", "k", "corrected")


@day(PARENT, "the same, and b stands on the copy of X in the line", "a undid X")
def _(day: Day) -> None:
    day.make("z", "z", "z", "main")
    day.hand_in("z")
    first = day.make("a", "k", "first", "main")
    day.hand_in("a")
    x = day.make("a", "x", "X")
    day.make("c", "c", "beside it", x)
    day.hand_in("c")
    day.hand_in("a")
    copy = day.git("log", "-1", "--format=%H", "--grep=^X$", day.line)
    assert copy != x and first
    day.make("b", "k", "second", copy)
    day.hand_in("b")
    day.on("a", "revert", "--no-edit", x)
    day.make("a", "k", "corrected")


@pytest.mark.parametrize("name", PARENT)
def test_a_corrected_parent(one: Day, name: str) -> None:
    play, expected = PARENT[name]
    play(one)
    before = one.ask("status")
    message = one.hand_in("a", ok=False)
    assert "a was not changed. b stands on it. It clashes" in message
    assert named(message) == expected and one.ask("status") == before
    assert len(commands(message, "git rebase")) == (not expected)
    # Where a only added to it, the rebase leaves nothing out.
    [look] = commands(message, "git log")
    assert bool(one.git(*look)) == ("added" not in name)


# Several repositories.


@pytest.fixture
def two(one: Day, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Day:
    return Day(tmp_path / "group", capsys, "api", "web")


def test_k60_3d_a_unit_that_clashes_in_the_other_repository_brings_nothing(
    two: Day,
) -> None:
    api, web = two.sides.values()
    first = api.make("a", "a", "first", "main")
    two.hand_in("a", "api")
    x = api.make("a", "x", "X", first)
    child = api.make("b", "b", "child", x)
    two.hand_in("b", "api")
    api.make("c", "c", "beside it", x)
    web.make("c", "c", "in web", "main")
    two.hand_in("c", "api", "web")
    api.make("a", "a2", "fix", child)
    web.git("switch", "-q", "main")
    web.make("main", "c", "published")
    web.git("update-ref", LINE, "main")
    two.ask("refresh")
    api.git("rebase", "--onto", first, x, "b")
    two.hand_in("b", "api")
    message = two.hand_in("a", "api", ok=False)
    assert named(message) == "nobody brings X" and "to the line in api" in message


def test_k60_3b_a_corrected_parent_names_the_clash_in_each_repository(
    two: Day,
) -> None:
    for repo in two.sides.values():
        old = repo.make("a", "k", "first", "main")
        repo.make("b", "k", "second", old)
    for unit in ("a", "b"):
        two.hand_in(unit, "api", "web")
    fixes = [repo.make("a", "k", "corrected") for repo in two.sides.values()]
    message = two.hand_in("a", "api", "web", ok=False)
    rebases = commands(message, "git rebase")
    assert [rebase[2] for rebase in rebases] == fixes
    assert "correction in api ('k')" in message and "in web ('k')" in message
    # The command for both is there, and with it the correction goes through.
    for repo, rebase in zip(two.sides.values(), rebases, strict=True):
        repo.git("switch", "-q", "b")
        repo.git(*rebase, ok=False)
        (repo.root / "k").write_text("both")
        repo.git("add", "k")
        repo.git("rebase", "--continue")
    [together] = commands(message, "harness candidate")
    two.ask(*[word.replace("BRANCH", "b") for word in together[1:]])
    assert two.hand_in("a", "api", "web") == ""


# A plain rebase onto a commit of the line.


def test_a_rebase_of_a_merge_says_what_it_leaves_out(one: Day) -> None:
    one.make("side", "side", "side", "main")
    one.make("a", "a", "first", "main")
    one.git("merge", "-q", "--no-commit", "--no-ff", "side")
    (one.root / "x").write_text("made in the merge")
    one.git("add", "x")
    one.git("commit", "-qm", "merge")
    merge = one.git("rev-parse", "a")
    message = one.hand_in("a", ok=False)
    assert f"leaves out what was made in the merge commit {merge[:12]}" in message
    [look] = commands(message, "git log")
    assert "made in the merge" in one.git(*look)


def test_a_rebase_keeps_what_was_published_and_undone(one: Day) -> None:
    x = one.make("a", "x", "X", "main")
    one.make("a", "k", "of a")
    one.hand_in("a")
    one.on("main", "cherry-pick", x)
    one.git("revert", "--no-edit", "HEAD")
    one.publish(one.make("main", "k", "published"))
    where = ["candidate", "status", "--workspace", str(one.root)]
    assert harness_cli.main(where) == 0
    [rebase] = commands(one.cap.readouterr().out, "git rebase")
    one.git("switch", "-q", "a")
    one.git(*rebase, ok=False)
    (one.root / "k").write_text("both")
    one.git("add", "k")
    one.git("rebase", "--continue")
    one.hand_in("a")
    assert one.git("show", one.line + ":x") == "X"


def test_retiring_a_unit_does_not_say_yet_that_another_undid_its_change(
    one: Day,
) -> None:
    """Not covered: c goes from the list, and its X is not on the published line."""
    _, x = replaced(one, "bc")
    undo(one, "b", x)
    one.on("main", "merge", "-q", "--ff-only", one.line)
    one.git("update-ref", LINE, "main")
    answer = one.ask("refresh")
    assert answer["members"] == [] and x not in json.dumps(answer)
    assert "x" not in one.git("ls-tree", "--name-only", "main").split()
