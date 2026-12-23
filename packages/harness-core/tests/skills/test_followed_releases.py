"""A repair that is stopped anywhere, and what the next release makes of it.

What a release placed follows by its own record, whatever the records beside
it name. A placement that was interrupted is ended by what is there first.
"""

import os
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Literal

import pytest

from harness_core import skills
from harness_core.skills import bundle, ownership

from .test_move import world
from .test_move_stops import Calls, Died, read, unwaited, watching
from .test_placements import World, copied, needs_copy, seal

__all__ = ["world"]

type Mode = Literal["link", "copy"]
KINDS = ["link", pytest.param("copy", marks=needs_copy)]
NAMES = ("example", "second")


class Folder:
    """One agent's folder, and three releases that each change both skills."""

    def __init__(self, world: World, kind: Mode) -> None:
        self.world = world
        self.home = world.home("mine", kind)
        self.records = world.base / "state-release"
        self.pins: list[str] = []
        for number in (1, 2, 3):
            tree = world.base / f"tree-{number}"
            copied(world.root / "skills", tree / "skills")
            for name in NAMES:
                text = tree / "skills" / name / "SKILL.md"
                text.write_text(f"{text.read_text()}\nRelease {number}.\n")
            pin = seal(tree)
            bundle.emit(tree, world.store, revision=str(number) * 40, pin=pin)
            self.pins.append(pin)

    def dest(self, name: str) -> ownership.Destination:
        path = self.home.skills_dir / name
        return ownership.Destination(path, self.records, path, None, "link")

    def install(self, number: int, *, repair: bool = True) -> skills.Report:
        """What `doctor --fix` does under this release, told every release the records name."""
        named: set[str] = set()
        for record in ownership.records(self.records).values():
            named.add(record.release_id)
            if record.pending and record.pending.previous_pin:
                named.add(record.pending.previous_pin)
        pin = self.pins[number - 1]
        return skills.check(
            self.world.store.root(pin),
            [self.home],
            pin=pin,
            earlier=named - {pin},
            state_dir=self.records,
            repair=repair,
        )

    def start(self) -> None:
        """Both skills placed by the first release, and nothing left of any run before."""
        shutil.rmtree(self.home.skills_dir, ignore_errors=True)
        shutil.rmtree(self.records, ignore_errors=True)
        assert self.install(1).ok

    def holds(self, name: str, number: int) -> bool:
        root = self.world.store.root(self.pins[number - 1]) / "skills" / name
        return read(self.home.skills_dir / name) == read(root)

    def settled(self, number: int) -> bool:
        """Both skills are this release's, their records say so, and nothing of a run before is kept but backups."""
        found = [self.dest(name).read({}) for name in NAMES]
        return (
            all(self.holds(name, number) for name in NAMES)
            and all(
                record is not None
                and record.pending is None
                and record.release_id == self.pins[number - 1]
                for record in found
            )
            and self.install(number, repair=False).ok
        )

    def stop(self, monkeypatch: pytest.MonkeyPatch, at: tuple[str, int]) -> None:
        """The first release placed both, and the repair to the second died at this call."""
        self.start()
        calls = Calls(at, "dies")
        with watching(monkeypatch, calls), pytest.raises(Died):
            self.install(2)
        for name in NAMES:
            assert self.holds(name, 1) or self.holds(name, 2), (at, name)


def stops(folder: Folder, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int]]:
    """Each call of a repair to the second release that changes what an ending goes by.

    That is a record written, a name exchanged or moved, and an object removed.
    What lies between two of them leaves the same state as a stop at the later one.
    """
    # Once before: what is asked once per process is not counted.
    folder.start()
    assert folder.install(2).ok
    folder.start()
    calls = Calls()
    with watching(monkeypatch, calls):
        assert folder.install(2).ok
    return [
        (name, number)
        for name in ("replace", "exchange", "unlink", "rmdir")
        for number in range(1, calls.seen[name] + 1)
    ]


@pytest.mark.parametrize("kind", KINDS)
def test_a_repair_stopped_at_any_call_is_ended_by_the_next_releases_repair(
    world: World, monkeypatch: pytest.MonkeyPatch, kind: Mode
) -> None:
    monkeypatch.setattr(os, "fsync", unwaited)
    folder = Folder(world, kind)
    mixed = 0
    for at in stops(folder, monkeypatch):
        folder.stop(monkeypatch, at)
        named = {
            record.release_id for record in ownership.records(folder.records).values()
        }
        mixed += named == set(folder.pins[:2])
        assert folder.install(3).ok, at
        assert folder.settled(3), at
    # The state this is about: records of two earlier releases in the one folder.
    assert mixed >= 3


def replaced(path: Path) -> None:
    removed(path)
    path.mkdir()
    (path / "SKILL.md").write_text("my own\n")


def removed(path: Path) -> None:
    if path.is_symlink():
        path.unlink()
    else:
        shutil.rmtree(path)


@pytest.mark.parametrize("then", [2, 3])
@pytest.mark.parametrize("did", [removed, replaced])
@pytest.mark.parametrize("kind", KINDS)
def test_what_a_person_did_to_an_interrupted_placement_stays_and_blocks_nothing(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    kind: Mode,
    did: Callable[[Path], None],
    then: int,
) -> None:
    monkeypatch.setattr(os, "fsync", unwaited)
    folder = Folder(world, kind)
    mine = folder.home.skills_dir / "example"
    for at in stops(folder, monkeypatch):
        folder.stop(monkeypatch, at)
        did(mine)
        report = folder.install(then)
        if did is replaced:
            assert [(row.state, row.reason) for row in report.rows] == [
                ("foreign", "skill_path_occupied"),
                ("ok", None),
            ], at
            assert read(mine) == {"SKILL.md": b"my own\n"}
            # Nothing is unfinished any more, so a person can give the place back in one step.
            record = folder.dest("example").read({})
            assert record is None or record.pending is None, at
            removed(mine)
            report = folder.install(then)
        assert report.ok and folder.settled(then), at


@needs_copy
@pytest.mark.parametrize("then", [2, 3])
def test_a_text_edited_in_an_interrupted_copy_is_kept_as_a_backup(
    world: World, monkeypatch: pytest.MonkeyPatch, then: int
) -> None:
    monkeypatch.setattr(os, "fsync", unwaited)
    folder = Folder(world, "copy")
    for at in stops(folder, monkeypatch):
        folder.stop(monkeypatch, at)
        text = folder.home.skills_dir / "example/SKILL.md"
        text.write_text(text.read_text() + "my edit\n")
        assert folder.install(then).ok and folder.settled(then), at
        kept = folder.dest("example").private.glob("backups/*/SKILL.md")
        assert any(path.read_text().endswith("my edit\n") for path in kept), at
