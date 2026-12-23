"""A move stopped at every system call it makes, and an agent reading meanwhile."""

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
from harness_core.skills import kept, move, swap

from .test_move import (
    aside,
    from_checkout,
    pair,
    records,
    repaired,
    run,
    stands,
    world,
)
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
        if any(name == "one" for _, _, name in lines):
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
    """One placement from a checkout whose text differs from the release's, and the way back to its start."""

    def __init__(self, world: World, kind: Mode) -> None:
        self.world = world
        self.home = world.home("mine", kind)
        for path in ("SKILL.md", "references/note.md"):
            text = world.checkout / "skills/example" / path
            text.write_text(text.read_text() + "\nEdited in the checkout.\n")
        self.link = self.home.skills_dir / "example"
        self.old = read(world.checkout / "skills/example")
        self.new = read(world.root / "skills/example")
        assert self.old.keys() == self.new.keys() and self.old != self.new

    def start(self) -> int:
        """Placed from the checkout, with nothing left of any run before. Returns which object that is."""
        for folder in (self.home.skills_dir, self.world.state, records(self.world)):
            shutil.rmtree(folder, ignore_errors=True)
        from_checkout(self.world, self.home)
        assert read(self.link) == self.old
        return self.link.lstat().st_ino

    def go(self) -> move.Outcome:
        return run(self.world, self.home, names={"example"})

    def whole(self) -> bool:
        """An agent finds the skill, and every file of it is of one version."""
        return read(self.link) in (self.old, self.new)

    def named(self, first: int, *, ended: bool) -> bool:
        """The object that stood there first still does, or an entry of the list says where it is.

        Until a run has ended the move, that entry is written and its place is told as unfinished.
        """
        if self.link.lstat().st_ino == first:
            return True
        found = aside(self.world, self.home)
        assert not (ended and found.unfinished)
        if any(entry.object.ino == first for entry in found.entries):
            return True
        listed = kept.entries(pair(self.world, self.home, "example")[1].private)[0]
        entries = [
            kept.fitting(listed, begun.place)
            for begun in found.unfinished
            if begun.place
        ]
        return any(entry and entry.object.ino == first for entry in entries)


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
    how: How,
    points: list[Call],
    then: Literal["move", "repair"],
) -> None:
    """Stop one move at each of these calls in turn. Each time the skill is whole and the first object is there."""
    for at in points:
        first = trial.start()
        link = trial.link
        calls = Calls(at, how)
        with readers(link) as enter:
            enter()
            with watching(monkeypatch, calls):
                try:
                    trial.go()
                except Died:
                    assert how == "dies"
                except HarnessError, OSError:
                    # The command says in one line that no placement was reached. Then that is so.
                    assert how == "fails" and link.lstat().st_ino == first
            assert calls.seen[at[0]] >= at[1], at
            assert trial.whole() and trial.named(first, ended=False), at
            enter()
            stopped = link.lstat().st_ino
            if then == "move":
                assert trial.go().ok, at
                assert read(link) == trial.new, at
            else:
                # It ends what was begun and makes no exchange of its own for it.
                repaired(trial.world, trial.home, trial.world.reference)
                assert link.lstat().st_ino == stopped, at
            enter()
        assert trial.named(first, ended=True), at
        held = pair(trial.world, trial.home, "example")[1].read({})
        assert held is None or held.pending is None, at


def unwaited(fd: int) -> None:
    """What reaches the disk when is not asked in the sweep, and waiting for it is most of a run."""


KINDS = ["link", pytest.param("copy", marks=needs_copy)]


@pytest.mark.parametrize("then", ["move", "repair"])
@pytest.mark.parametrize("how", ["fails", "dies"])
@pytest.mark.parametrize("kind", KINDS)
def test_a_move_stopped_at_any_call_loses_nothing_and_the_next_run_ends_it(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    kind: Mode,
    how: How,
    then: Literal["move", "repair"],
) -> None:
    """Each call that changes something is one that fails, and one the process dies at.

    A death at a call that only looks leaves what one at the next change
    leaves. Such a call fails once for each place of the transaction that
    makes it. The listings before and after it are swept in their own test.
    """
    monkeypatch.setattr(os, "fsync", unwaited)
    trial = Trial(world, kind)
    # How a volume tells its objects apart is asked once per process, in as many tries as it
    # takes. So before the calls are counted, or the same call had another number next time.
    trial.start()
    assert trial.go().ok
    trial.start()
    calls = Calls()
    with watching(monkeypatch, calls):
        assert trial.go().ok
    points = [
        (name, number)
        for name in (*CHANGES, "create", "exchange")
        for number in range(1, calls.seen[name] + 1)
    ]
    # Every record written is among them, and the one call that changes what an agent finds.
    assert calls.seen["replace"] and calls.seen["exchange"]
    if how == "fails" and then == "move":
        points += [at for at in calls.places.values() if at not in points]
    sweep(trial, monkeypatch, how, points, then)
    # Its neighbour was in none of these runs.
    assert stands(world, trial.home, "second")[1] == "none"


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
    trial.start()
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
                (step,) = trial.go().steps
                assert step.kept is not None
                # The other way is an exchange as well here. By hand there is a moment between two moves.
                swap.publish(step.kept, trial.link, kind, kind)
            assert trial.go().ok
        finally:
            stop.touch()
        out, err = agent.communicate(timeout=30)
    assert (agent.returncode, err) == (0, "")
    reads, _, versions = out.partition(" ")
    # It read both versions, many times, and each time there was one.
    assert int(reads) > 100 and versions == "[False, True]\n"
