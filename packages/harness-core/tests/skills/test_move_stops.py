"""A move, an undo and a close stopped at every system call they make, and an agent reading meanwhile."""

import errno
import inspect
import os
import shutil
import subprocess
import sys
import traceback
from collections import Counter
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal

import pytest

from harness_core.errors import HarnessError
from harness_core.skills import move, placements, swap

from .test_move import copies_from_checkout, listed, pair, run, stands, world
from .test_placements import World, needs_copy

__all__ = ["world"]

# What only looks, and what changes something on disk. Opening a file to write it is one of the second.
LOOKS = ("open", "stat", "lstat", "fstat", "readlink", "scandir", "listdir", "read")
CHANGES = (
    "mkdir",
    "rmdir",
    "unlink",
    "symlink",
    "link",
    "rename",
    "replace",
    "fsync",
    "fchmod",
    "write",
)

type Mode = Literal["link", "copy"]
type Call = tuple[str, int]
type How = Literal["fails", "dies"]


class Died(BaseException):
    """The process is gone. Nothing it still tries reaches the system."""


class Calls:
    """Every system call of a run, counted by name, with one of them stopped."""

    def __init__(self, at: Call | None = None, how: How = "fails") -> None:
        self.at = at
        self.how = how
        self.dead = False
        self.seen: Counter[str] = Counter()
        # The first call from each place of a transaction, told apart by the line and the line that led there.
        self.places: dict[tuple[object, ...], Call] = {}

    def made(self, name: str) -> None:
        if self.dead:
            raise Died
        self.seen[name] += 1
        this = name, self.seen[name]
        if self.at is None:
            self.place(this)
        elif this == self.at:
            if self.how == "dies":
                self.dead = True
                raise Died
            raise OSError(errno.EIO, "the system did not do it")

    def place(self, this: Call) -> None:
        lines = [
            (code.co_filename, line, code.co_name)
            for code, line in (
                (frame.f_code, line)
                for frame, line in traceback.walk_stack(inspect.currentframe())
            )
            if "/harness_core/" in code.co_filename
        ]
        if any(name == "act" for _, _, name in lines):
            self.places.setdefault((this[0], *lines[:2]), this)


@contextmanager
def watching(monkeypatch: pytest.MonkeyPatch, calls: Calls) -> Generator[None]:
    def wrap(name: str, real: Callable[..., Any]) -> Callable[..., Any]:
        def call(*args: Any, **kwargs: Any) -> Any:
            making = name == "open" and args[1] & os.O_CREAT
            calls.made("create" if making else name)
            return real(*args, **kwargs)

        return call

    with monkeypatch.context() as patch:
        # What a filesystem can do is asked once per process. Every run of the command is a new one.
        patch.setattr(swap, "_CAPABILITIES", {})
        for name in (*LOOKS, *CHANGES):
            patch.setattr(os, name, wrap(name, getattr(os, name)))
        patch.setattr(swap, "_rename", wrap("exchange", getattr(swap, "_rename")))
        yield


def read(link: Path) -> dict[str, bytes]:
    """What an agent reads through the skill's name: every file."""
    return {
        str(path.relative_to(link)): path.read_bytes()
        for path in sorted(link.rglob("*"))
        if path.is_file()
    }


class Trial:
    """One placement from a checkout whose text differs from the release's, and the way to each start of a run."""

    def __init__(self, world: World, kind: Mode) -> None:
        self.world = world
        self.home = world.home("mine", kind)
        for path in ("SKILL.md", "references/note.md"):
            text = world.checkout / "skills/example" / path
            text.write_text(text.read_text() + "\nEdited in the checkout.\n")
        self.place()
        self.link = self.home.skills_dir / "example"
        self.old = read(world.checkout / "skills/example")
        self.new = read(world.root / "skills/example")
        assert self.old.keys() == self.new.keys() and self.old != self.new

    def place(self) -> None:
        if self.home.mode == "link":
            self.world.from_checkout(self.home)
        else:
            copies_from_checkout(self.world, self.home)

    def go(self, direction: move.Direction) -> move.Outcome:
        return run(self.world, self.home, direction=direction, names={"example"})

    def phase(self) -> placements.Phase:
        """Where the placement stands, as the listing says."""
        (row,) = [
            row
            for row in listed(self.world, self.home).placements
            if row.skill == "example"
        ]
        return row.move

    def whole(self) -> bool:
        """An agent finds the skill, and every file of it is of one version."""
        return read(self.link) in (self.old, self.new)

    def start(self, direction: move.Direction) -> None:
        """Bring the placement to where this direction starts, with nothing left of any run before."""
        old, new = pair(self.world, self.home, "example")
        if self.phase() == "open":
            assert self.go("undo").ok
        elif old.read({}) is None:
            # Closed. Placed again from the checkout, as if nothing had been moved.
            if self.link.is_symlink():
                self.link.unlink()
            else:
                shutil.rmtree(self.link)
            self.place()
        shutil.rmtree(new.state, ignore_errors=True)
        if direction != "move":
            assert self.go("move").ok
        assert self.phase() == ("none" if direction == "move" else "open")


ENDS: dict[move.Direction, tuple[str, str]] = {
    "move": ("open", "new"),
    "undo": ("none", "old"),
    "close": ("none", "new"),
}


@contextmanager
def readers(link: Path) -> Generator[Callable[[], None]]:
    """Somebody opens the folder that stands there each time this is called. At the end none of them is empty."""
    folders: list[int] = []
    try:

        def enter() -> None:
            if link.is_dir() and not link.is_symlink():
                folders.append(os.open(link, os.O_RDONLY | os.O_DIRECTORY))

        yield enter
        for folder in folders:
            assert {"SKILL.md", "references"} <= set(os.listdir(folder))
    finally:
        for folder in folders:
            os.close(folder)


def sweep(
    trial: Trial,
    monkeypatch: pytest.MonkeyPatch,
    direction: move.Direction,
    how: How,
    points: list[Call],
    then: move.Direction,
) -> None:
    """Stop one run at each of these calls in turn. Each time the skill is whole and the next run ends the matter."""
    for at in points:
        trial.start(direction)
        link = trial.link
        before = link.lstat().st_ino
        started = trial.phase()
        unreached = False
        calls = Calls(at, how)
        with readers(link) as enter:
            enter()
            with watching(monkeypatch, calls):
                try:
                    trial.go(direction)
                except Died:
                    assert how == "dies"
                except HarnessError, OSError:
                    # The command says in one line that no placement was reached. Then that is so.
                    assert how == "fails"
                    unreached = True
            assert calls.seen[at[0]] >= at[1], at
            assert trial.whole(), at
            assert not unreached or trial.phase() == started, at
            enter()
            ended = trial.go(then)
        assert ended.ok, (at, ended.steps)
        phase, text = ENDS[then]
        assert trial.phase() == phase, at
        assert read(link) == getattr(trial, text), at
        if direction == "move" and then == "undo":
            # The very object that was there.
            assert link.lstat().st_ino == before, at


def unwaited(fd: int) -> None:
    """What reaches the disk when is not asked in the sweep, and waiting for it is most of a run."""


KINDS = ["link", pytest.param("copy", marks=needs_copy)]
RUNS: list[tuple[move.Direction, move.Direction]] = [
    ("move", "move"),
    ("move", "undo"),
    ("undo", "undo"),
    ("close", "close"),
]


@pytest.mark.parametrize("how", ["fails", "dies"])
@pytest.mark.parametrize(("direction", "then"), RUNS)
@pytest.mark.parametrize("kind", KINDS)
def test_a_run_stopped_at_any_call_leaves_a_whole_skill_and_the_next_run_ends_it(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    kind: Mode,
    direction: move.Direction,
    then: move.Direction,
    how: How,
) -> None:
    """Each call that changes something is one that fails, and one the process dies at.

    A death at a call that only looks leaves what one at the next change
    leaves. Such a call fails once for each place of the transaction that
    makes it. The listings before and after it are swept in their own test.
    """
    monkeypatch.setattr(os, "fsync", unwaited)
    trial = Trial(world, kind)
    trial.start(direction)
    calls = Calls()
    with watching(monkeypatch, calls):
        assert trial.go(direction).ok
    points = [
        (name, number)
        for name in (*CHANGES, "create", "exchange")
        for number in range(1, calls.seen[name] + 1)
    ]
    # Every record written is among them, and the one call that changes what an agent finds.
    assert calls.seen["replace"] and (calls.seen["exchange"] or direction == "close")
    if how == "fails" and then == direction:
        points += [at for at in calls.places.values() if at not in points]
    sweep(trial, monkeypatch, direction, how, points, then)
    # Its neighbour was in none of these runs.
    assert stands(world, trial.home, "second")[0] == "none"


READER = """
import sys, time
from pathlib import Path
skill, stop = Path(sys.argv[1]), Path(sys.argv[2])
seen, reads = set(), 0
print("reading", flush=True)
while not stop.exists():
    for _ in range(50):
        seen.add((skill / "SKILL.md").read_text().endswith("Edited in the checkout.\\n"))
        (skill / "references/note.md").read_bytes()
        reads += 1
print(reads, sorted(seen))
"""


@pytest.mark.parametrize("kind", KINDS)
def test_an_agent_that_reads_all_the_time_never_finds_the_skill_missing(
    world: World, tmp_path: Path, kind: Mode
) -> None:
    trial = Trial(world, kind)
    stop = tmp_path / "stop"
    with subprocess.Popen(
        [sys.executable, "-I", "-c", READER, str(trial.link), str(stop)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as agent:
        try:
            assert agent.stdout is not None
            assert agent.stdout.readline() == "reading\n"
            for _ in range(12):
                assert trial.go("move").ok
                assert trial.go("undo").ok
            assert trial.go("move").ok
            assert trial.go("close").ok
        finally:
            stop.touch()
        out, err = agent.communicate(timeout=30)
    assert (agent.returncode, err) == (0, "")
    reads, _, versions = out.partition(" ")
    # It read both versions, many times, and each time there was one.
    assert int(reads) > 100 and versions == "[False, True]\n"
