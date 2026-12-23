"""What an exchange took out of an agent's folder: where it lies, what the list says, and what nobody listed."""

import json
import os
import shutil
import sys
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from harness_core import files, skills
from harness_core.clock import SYSTEM
from harness_core.skills import bundle, install, kept, move, ownership, placing, swap
from harness_core.skills.kept import Entry

from .test_followed_releases import KINDS, Folder, Mode
from .test_move import world
from .test_move_stops import read
from .test_placements import World, needs_copy, surface

__all__ = ["world"]


def about(folder: Folder, name: str = "example") -> tuple[list[Entry], list[Path]]:
    return kept.entries(folder.dest(name).private)


def look(folder: Folder) -> kept.Kept:
    """What the listing, restore and doctor ask. Asking changes nothing."""
    before = surface(folder.world.base)
    found = kept.look([folder.records], [folder.home.skills_dir])
    assert surface(folder.world.base) == before
    return found


def opened(folder: Folder) -> None:
    """Somebody gave these releases the write permission back, so a replaced link into one is kept."""
    for pin in folder.pins:
        (folder.world.store.root(pin) / "skills").chmod(0o755)


def example(report: skills.Report) -> skills.Row:
    (row,) = [row for row in report.rows if row.skill == 0]
    return row


def identity(path: Path) -> ownership.Identity:
    found = ownership.identify(path)
    assert found is not None
    return found


@pytest.mark.parametrize("kind", KINDS)
def test_what_a_repair_replaces_is_kept_and_listed(world: World, kind: Mode) -> None:
    folder = Folder(world, kind)
    opened(folder)
    folder.start()
    live = folder.home.skills_dir / "example"
    first = identity(live)
    assert about(folder) == ([], [])
    assert folder.install(2).ok and folder.holds("example", 2)
    ((entry,), damaged) = about(folder)
    assert not damaged and entry.why == "repair"
    assert entry.path == live and entry.object == first == identity(entry.place)
    # On Linux a folder and a link are each told from an equal one made later.
    assert bool(entry.proof) == (sys.platform == "linux")
    assert entry.names(entry.place, identity(entry.place))
    assert look(folder).clear and len(look(folder).entries) == 2
    # A repair that finds nothing to do writes nothing.
    before = surface(folder.records)
    assert folder.install(2).ok
    assert surface(folder.records) == before


@pytest.mark.skipif(sys.platform != "linux", reason="Only Linux gives a link a proof.")
def test_an_equal_link_made_later_is_not_the_kept_one(world: World) -> None:
    """The same text, owner, volume and inode number. Only the file handle differs."""
    folder = Folder(world, "link")
    opened(folder)
    folder.start()
    assert folder.install(2).ok
    ((entry,), _) = about(folder)
    text = os.readlink(entry.place)
    for _ in range(50):
        entry.place.unlink()
        entry.place.symlink_to(text)
        if identity(entry.place) == entry.object:
            break
    else:
        pytest.skip("This volume gave each new link another inode.")
    assert not entry.names(entry.place, identity(entry.place))
    assert look(folder).unresolved == [entry.place]


def test_a_volume_that_gives_no_proof_for_a_link_is_said_in_the_entry(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = Folder(world, "link")
    opened(folder)
    folder.start()
    real = ownership.stable_identity

    def links_unproven(scratch: Path, mode: str = "copy") -> bool | None:
        return False if mode == "link" else real(scratch, mode)

    monkeypatch.setattr(ownership, "stable_identity", links_unproven)
    assert folder.install(2).ok
    ((entry,), _) = about(folder)
    assert entry.proof is None and look(folder).clear


@pytest.mark.parametrize("stop", [False, True])
@pytest.mark.parametrize("kind", KINDS)
def test_somebody_else_in_the_place_before_the_exchange_is_kept_and_stays_unresolved(
    world: World, monkeypatch: pytest.MonkeyPatch, kind: Mode, stop: bool
) -> None:
    """The release's skill is in place then, and nothing is exchanged a second time."""
    folder = Folder(world, kind)
    folder.start()
    live, aside = folder.home.skills_dir / "example", world.base / "aside"
    first = identity(live)
    done: list[int] = []

    def late(stage: Path, path: Path, new: str, old: str | None) -> None:
        if path != live or done:
            swap.publish(stage, path, new, old)
            return
        live.rename(aside)
        live.mkdir()
        (live / "SKILL.md").write_text("Theirs.")
        done.append(live.stat().st_ino)
        swap.publish(stage, path, new, old)
        if stop:
            raise OSError(5, "stopped")

    with monkeypatch.context() as patch:
        patch.setattr(placing, "publish", late)
        report = folder.install(2)
    assert not report.ok and folder.holds("example", 2)
    if stop:
        assert example(report).reason == "skill_io_error"
        report = folder.install(2)
        assert not report.ok and folder.holds("example", 2)
    row = example(report)
    assert row.reason == "skill_kept_unexpected"
    (place,) = row.backups
    assert place.stat().st_ino == done[0]
    # The entry written for the one that was meant names nothing there.
    listed = about(folder)[0]
    assert [entry.why for entry in listed] == ["repair", "unexpected"]
    assert listed[0].object == first == identity(aside)
    assert not listed[0].names(place, identity(place))
    # The placement is in order again, and that object is still shown, by every later look.
    for number in (2, 3):
        assert folder.install(number).ok and folder.settled(number)
        assert look(folder).unresolved == [place]
    assert (place / "SKILL.md").read_text() == "Theirs."


@pytest.mark.parametrize("kind", KINDS)
def test_a_prepared_object_that_was_swapped_is_never_the_harness_own(
    world: World, monkeypatch: pytest.MonkeyPatch, kind: Mode
) -> None:
    """What was put in its private place just before the exchange stands in public now. No record names it."""
    folder = Folder(world, kind)
    folder.start()
    live = folder.home.skills_dir / "example"
    first = identity(live)

    def late(stage: Path, path: Path, new: str, old: str | None) -> None:
        if path == live:
            stage.rename(world.base / "aside")
            stage.mkdir()
            (stage / "SKILL.md").write_text("Theirs.")
        swap.publish(stage, path, new, old)

    with monkeypatch.context() as patch:
        patch.setattr(placing, "publish", late)
        report = folder.install(2)
    assert example(report).reason == "skill_identity_changed"
    ((entry,), _) = about(folder)
    assert identity(entry.place) == first and look(folder).clear
    # No repair touches it, for this release or the next.
    for number in (2, 3):
        assert example(folder.install(number)).state == "foreign"
        assert read(live) == {"SKILL.md": b"Theirs."}


@pytest.mark.parametrize("kind", KINDS)
def test_what_a_stopped_command_had_prepared_is_kept_and_never_placed(
    world: World, monkeypatch: pytest.MonkeyPatch, kind: Mode
) -> None:
    folder = Folder(world, kind)
    opened(folder)
    folder.start()
    live = folder.home.skills_dir / "example"
    first = identity(live)
    prepared: list[Path] = []

    class Killed(BaseException):
        pass

    def killed(stage: Path, path: Path, new: str, old: str | None) -> None:
        prepared.append(stage)
        raise Killed

    def nothing(*_: object) -> None:
        """A process that is gone takes nothing back."""

    with monkeypatch.context() as patch:
        patch.setattr(placing, "publish", killed)
        patch.setattr(placing, "_withdraw", nothing)
        with pytest.raises(Killed):
            folder.install(2)
    (stage,) = prepared
    held = identity(stage)
    # While its record names it, it is not something nobody knows about.
    assert identity(live) == first and look(folder).clear
    assert folder.install(3).ok and folder.settled(3)
    listed = {entry.why: entry for entry in about(folder)[0]}
    # The exchange it was for was never made, so nothing says that it was.
    assert listed.keys() == {"prepared", "repair"}
    assert listed["prepared"].place == stage and identity(stage) == held
    assert identity(listed["repair"].place) == first
    assert look(folder).clear


@pytest.mark.parametrize("kind", KINDS)
def test_a_run_that_fails_deletes_only_what_it_built_itself(
    world: World, monkeypatch: pytest.MonkeyPatch, kind: Mode
) -> None:
    folder = Folder(world, kind)
    folder.start()
    live = folder.home.skills_dir / "example"
    first, record = identity(live), folder.dest("example").read({})

    def refused(*_: object) -> None:
        raise OSError(28, "no space")

    with monkeypatch.context() as patch:
        patch.setattr(placing, "publish", refused)
        assert example(folder.install(2)).reason == "skill_io_error"
    assert identity(live) == first and folder.dest("example").read({}) == record
    assert about(folder) == ([], [])
    assert not list((folder.dest("example").private / "backups").iterdir())


@pytest.mark.parametrize("kind", KINDS)
def test_a_run_builds_only_in_what_it_has_just_made_itself(
    world: World, monkeypatch: pytest.MonkeyPatch, kind: Mode
) -> None:
    """Somebody's folder or link that is there instead is not taken for its own, not written in and not deleted."""
    folder = Folder(world, kind)
    folder.start()
    live = folder.home.skills_dir / "example"
    first, record = identity(live), folder.dest("example").read({})
    real: Any = getattr(placing, "_look")
    swapped: list[Path] = []

    def swapped_first(path: Path, *how: bool) -> ownership.Identity | None:
        if path.is_relative_to(folder.dest("example").private):
            path.rename(world.base / "built")
            if kind == "copy":
                path.mkdir()
                (path / "SKILL.md").write_text("precious")
                (path / "notes.txt").write_text("precious")
            else:
                path.symlink_to("somewhere/precious")
            swapped.append(path)
        return real(path, *how)

    with monkeypatch.context() as patch:
        patch.setattr(placing, "_look", swapped_first)
        assert example(folder.install(2)).reason == "skill_stage_occupied"
    (stage,) = swapped
    if kind == "copy":
        assert read(stage) == {"SKILL.md": b"precious", "notes.txt": b"precious"}
    else:
        assert os.readlink(stage) == "somewhere/precious"
    assert identity(live) == first and folder.dest("example").read({}) == record
    assert look(folder).unresolved == [stage]


@needs_copy
def test_a_run_that_fails_leaves_what_somebody_put_in_the_place_of_its_own(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Equal text or an equal name proves nothing. Only the very folder that was built may go."""
    folder = Folder(world, "copy")
    folder.start()
    private = folder.dest("example").private
    write, swapped = files.atomic_write, list[Path]()

    def fail(path: Path, data: bytes, **how: Any) -> bool:
        if "backups" not in Path(path).parts or not path.is_relative_to(private):
            return write(path, data, **how)
        (stage,) = (private / "backups").iterdir()
        stage.rename(world.base / "built")
        shutil.copytree(world.base / "built", stage)
        (stage / "mine.txt").write_text("precious")
        swapped.append(stage)
        raise OSError(28, "no space")

    with monkeypatch.context() as patch:
        patch.setattr(files, "atomic_write", fail)
        assert example(folder.install(2)).reason == "skill_io_error"
    (stage,) = swapped
    # The next run says that something is there which nobody meant to put there, and then goes on.
    row = example(folder.install(2))
    assert (row.reason, row.backups) == ("skill_kept_unexpected", (stage,))
    assert folder.install(2).ok and folder.settled(2)
    assert (stage / "mine.txt").read_text() == "precious"
    assert look(folder).unresolved == [stage]


@needs_copy
def test_a_damaged_entry_harms_only_itself(world: World) -> None:
    folder = Folder(world, "copy")
    folder.start()
    assert folder.install(2).ok and folder.install(3).ok
    ((older, newer), _) = about(folder)
    text = older.file.read_text()
    for damage in (
        "",
        "{",
        "[]",
        text.replace('"repair"', '"other"'),
        "9" * 5000,
        "[" * 9000,
    ):
        older.file.write_text(damage)
        assert about(folder) == ([newer], [older.file]), damage[:20]
        found = look(folder)
        assert (found.damaged, found.unresolved) == ([older.file], [older.place])
        # It gives nobody a permission and takes none away.
        assert folder.install(3).ok
    older.file.unlink()
    found = look(folder)
    assert not found.damaged and found.unresolved == [older.place]


@needs_copy
@pytest.mark.parametrize("field", ["path", "place"])
def test_an_entry_that_does_not_belong_to_its_placement_is_damaged(
    world: World, field: str
) -> None:
    """It would send a person with one skill's folder to the place of another, or call a live skill a kept one."""
    folder = Folder(world, "copy")
    folder.start()
    assert folder.install(2).ok
    ((entry,), _) = about(folder)
    data = json.loads(entry.file.read_text())
    live = folder.home.skills_dir / "second"
    data[field] = str(live)
    if field == "place":
        data["object"], data["proof"] = asdict(identity(live)), identity(live).copy_id
    entry.file.write_text(json.dumps(data))
    found = look(folder)
    assert (found.damaged, found.unresolved) == ([entry.file], [entry.place])
    assert [item.path.name for item in found.entries] == ["second"]


@pytest.mark.parametrize("kind", KINDS)
def test_only_what_is_there_is_listed_and_an_unfinished_installation_is_told_apart(
    world: World, monkeypatch: pytest.MonkeyPatch, kind: Mode
) -> None:
    folder = Folder(world, kind)
    opened(folder)
    folder.start()

    class Killed(BaseException):
        pass

    def killed(*_: object) -> None:
        raise Killed

    with monkeypatch.context() as patch:
        patch.setattr(placing, "settle", killed)
        with pytest.raises(Killed):
            folder.install(2)
    # Exchanged, and no run has ended it: whoever puts it back now has it replaced once more.
    ((entry,), _) = about(folder)
    found = look(folder)
    assert (found.entries, found.unfinished) == ([], [entry.place]) and found.clear
    assert folder.install(2).ok and folder.settled(2)
    found = look(folder)
    assert not found.unfinished
    assert sorted(item.path.name for item in found.entries) == ["example", "second"]
    entry.place.rename(world.base / "aside")
    assert [item.path.name for item in look(folder).entries] == ["second"]


def test_a_repair_reads_no_more_entries_the_longer_the_list_is(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = Folder(world, "link")
    opened(folder)
    folder.start()
    real, reads = files.read_state, list[Path]()

    def read_state(path: Path, **how: Any) -> Any:
        if path.parent.name == "kept":
            reads.append(path)
        return real(path, **how)

    monkeypatch.setattr(files, "read_state", read_state)
    counts: list[int] = []
    for number in (2, 3) * 4:
        reads.clear()
        assert folder.install(number).ok
        counts.append(len(reads))
    assert len(about(folder)[0]) == 8 and set(counts) == {counts[0]}


@needs_copy
def test_the_place_itself_is_asked_and_not_only_the_list(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On the harness's own volume and beside the agent's folder, for a release and for a checkout."""
    folder = Folder(world, "copy")
    folder.start()
    private = folder.dest("example").private
    beside = folder.home.skills_dir.parent / f".harness-{folder.dest('example').key}"
    other = folder.home.skills_dir.parent / ".harness-other"
    for place in (private / "backups/mine", beside / "mine", other / "mine"):
        place.mkdir(parents=True)
    assert look(folder).unresolved == [beside / "mine", private / "backups/mine"]
    shutil.rmtree(beside)
    shutil.rmtree(private / "backups/mine")

    def another(_: ownership.Destination) -> bool:
        return True

    monkeypatch.setattr(install, "cross_volume", another)
    assert folder.install(2).ok
    ((entry,), _) = about(folder)
    assert entry.place.parent == beside and look(folder).clear
    # Found also where the agent's folder is not one that was asked about.
    entry.file.write_text(entry.file.read_text().replace('"proof"', '"proved"'))
    assert look(folder).unresolved == [entry.place]
    assert kept.look([folder.records], []).damaged == [entry.file]


@needs_copy
def test_a_place_that_cannot_be_read_never_counts_as_empty(world: World) -> None:
    if not os.geteuid():
        pytest.skip("Root reads everything.")
    folder = Folder(world, "copy")
    folder.start()
    assert folder.install(2).ok
    private = folder.dest("example").private
    for name in ("backups", "kept"):
        (private / name).chmod(0)
        try:
            found = kept.look([folder.records], [folder.home.skills_dir])
            assert found.unread == [private / name] and not found.clear
        finally:
            (private / name).chmod(0o700)
    assert look(folder).clear


def test_an_entry_says_every_sign_of_a_path_and_of_a_links_text(tmp_path: Path) -> None:
    odd = os.fsdecode(b'caf\xe9\n"x"')
    path = tmp_path / odd
    path.symlink_to(odd)
    dest = ownership.Destination(path, tmp_path / "state", path, None, "link")
    files.ensure_private_dir(dest.private / "backups", base=dest.state)
    place = dest.private / "backups" / "one"
    made = kept.add(dest, place, path, identity(path), "take", SYSTEM)
    assert kept.entries(dest.private) == ([made], [])
    made.file.unlink()
    kept.strike(made)
    assert kept.entries(dest.private) == ([], [])


def closed(path: Path, data: bytes) -> None:
    """Another text in a file of a closed release, which is closed again after it."""
    path.chmod(0o644)
    path.write_bytes(data)
    path.chmod(0o444)


def spoil(root: Path, how: str) -> None:
    text = root / "skills/example/SKILL.md"
    if how == "an open folder":
        (root / "skills").chmod(0o755)
    elif how == "an open file":
        text.chmod(0o644)
    elif how == "another text":
        closed(text, text.read_bytes().replace(b"Release", b"release"))
    elif how == "another text in another skill":
        closed(root / "skills/second/SKILL.md", b"other")
    else:
        root.parent.chmod(0o755)
        root.rename(root.with_name("gone"))
        if how == "a link on the way":
            root.symlink_to(root.with_name("gone"))


SPOILT = [
    "an open folder",
    "an open file",
    "another text",
    "another text in another skill",
    "no folder",
]


@pytest.mark.parametrize("how", [None, *SPOILT])
def test_a_replaced_link_of_ours_goes_only_if_its_release_is_whole_and_closed(
    world: World, how: str | None
) -> None:
    folder = Folder(world, "link")
    folder.start()
    live = folder.home.skills_dir / "example"
    first = identity(live)
    if how:
        spoil(world.store.root(folder.pins[0]), how)
    assert folder.install(2).ok and folder.settled(2)
    listed, damaged = about(folder)
    places = list((folder.dest("example").private / "backups").iterdir())
    assert not damaged and look(folder).clear
    if how is None:
        assert (listed, places, look(folder).entries) == ([], [], [])
    else:
        assert [entry.place for entry in listed] == places
        assert listed[0].why == "repair" and identity(places[0]) == first


def test_only_the_very_name_of_a_skill_in_a_release_of_ours_holds_nothing(
    world: World,
) -> None:
    folder = Folder(world, "link")
    root = world.store.root(folder.pins[0])
    skill = root / "skills/example"

    def ours(text: object, name: str = "example") -> bool:
        return bundle.Releases(world.store).only_names(name, str(text))

    assert ours(skill)
    # Somebody else's tree, another place in ours, and another way to write the same place.
    copy = world.base / "copy" / folder.pins[0]
    shutil.copytree(root, copy)
    for text in (
        world.checkout / "skills/example",
        copy / "skills/example",
        skill / "references",
        root / "skills/second",
        root / "skills",
        f"{skill}/",
        f"{root}/skills/./example",
        f"{root}/skills/second/../example",
        f"//{str(skill).lstrip('/')}",
        os.path.relpath(skill, folder.home.skills_dir),
        "example",
        ".",
        "",
    ):
        assert not ours(text), text
    assert not ours(root / "skills/unknown", "unknown")
    spoil(root, "a link on the way")
    assert skill.is_dir() and not ours(skill)


@pytest.mark.parametrize("how", SPOILT)
def test_a_release_that_was_whole_is_asked_again_before_each_link(
    world: World, how: str
) -> None:
    """The release is proven in full once in a run. Its manifest, its skill and who may write are asked each time."""
    folder = Folder(world, "link")
    root = world.store.root(folder.pins[0])
    only_names = bundle.Releases(world.store).only_names
    assert only_names("second", str(root / "skills/second"))
    assert only_names("example", str(root / "skills/example"))
    spoil(root, how)
    # What was changed in another skill is found by the run that asks about that one.
    name = "second" if how == "another text in another skill" else "example"
    assert not only_names(name, str(root / "skills" / name))


def test_a_link_our_record_does_not_name_is_kept_whatever_it_leads_to(
    world: World,
) -> None:
    """Somebody made it, letter for letter like ours. A caller that approves the store has it replaced."""
    folder = Folder(world, "link")
    folder.start()
    live = folder.home.skills_dir / "example"
    text = os.readlink(live)
    live.rename(world.base / "aside")
    live.symlink_to(text)
    mine = identity(live)
    only_names = bundle.Releases(world.store).only_names
    assert only_names("example", text)
    pin = folder.pins[1]
    report = skills.check(
        world.store.root(pin),
        [folder.home],
        pin=pin,
        earlier=folder.pins[:1],
        state_dir=folder.records,
        releases_root=world.store.releases,
        repair=True,
        ours=only_names,
    )
    assert report.ok and folder.settled(2)
    ((entry,), _) = about(folder)
    assert identity(entry.place) == mine and look(folder).entries == [entry]


@needs_copy
def test_the_entry_of_a_folder_stays_while_its_place_cannot_be_found(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As on a volume that is not there for a while. Only the entry of a link of ours goes with its link."""
    folder = Folder(world, "copy")
    folder.start()

    class Killed(BaseException):
        pass

    def killed(*_: object) -> None:
        raise Killed

    with monkeypatch.context() as patch:
        patch.setattr(placing, "settle", killed)
        with pytest.raises(Killed):
            folder.install(2)
    ((entry,), _) = about(folder)
    entry.place.rename(world.base / "aside")
    assert folder.install(2).ok and folder.settled(2)
    assert about(folder) == ([entry], [])
    (world.base / "aside").rename(entry.place)
    assert entry in look(folder).entries and look(folder).clear


def unproven(system: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """No folder here has a proven identity, as on a Mac and on some volumes."""

    def no_handle(*_: object) -> None:
        return None

    monkeypatch.setattr(ownership, "_PROVEN", {})
    if system == "a Mac":
        monkeypatch.setattr(ownership, "sys", SimpleNamespace(platform="darwin"))
    else:
        monkeypatch.setattr(ownership, "copy_generation", no_handle)


SYSTEMS = pytest.mark.parametrize("system", ["a Mac", "a volume without handles"])


@SYSTEMS
@pytest.mark.parametrize("stop", ["before", "after", None])
def test_a_link_takes_a_folders_place_also_where_no_folder_can_be_proven(
    world: World, monkeypatch: pytest.MonkeyPatch, system: str, stop: str | None
) -> None:
    """The folder is kept whatever it is. Only the link is the harness's own, and only that could be deleted."""
    unproven(system, monkeypatch)
    folder = Folder(world, "link")
    live = folder.home.skills_dir / "example"
    live.mkdir(parents=True)
    (live / "mine.txt").write_text("precious")
    first = identity(live)
    assert first.copy_id is None

    class Killed(BaseException):
        pass

    def dying(stage: Path, path: Path, new: str, old: str | None) -> None:
        if stop == "after":
            swap.publish(stage, path, new, old)
        raise Killed

    def nothing(*_: object) -> None:
        """A process that is gone takes nothing back."""

    def take() -> move.Outcome:
        return move.run(
            [folder.home],
            state_dir=world.state,
            release_state_dir=folder.records,
            store=world.store,
            installed=lambda: world.reference,
            names={"example"},
            take=True,
        )

    if stop:
        with monkeypatch.context() as patch, pytest.raises(Killed):
            patch.setattr(placing, "publish", dying)
            patch.setattr(placing, "_withdraw", nothing)
            take()
        assert len(look(folder).unfinished) == 1
    if stop == "after":
        # A repair ends it. The next release finds nothing begun and nobody's folder.
        assert folder.install(2).rows[0].state == "ok"
    else:
        (step,) = take().steps
        assert (step.action, step.reason) == ("moved", None)
    assert live.is_symlink()
    found = look(folder)
    assert found.clear and not found.unfinished
    (entry,) = [entry for entry in found.entries if entry.why == "take"]
    assert identity(entry.place) == first and entry.proof is None
    assert (entry.place / "mine.txt").read_text() == "precious"
    # Put back by hand it is a person's own again, for this release and the next.
    live.rename(world.base / "aside")
    entry.place.rename(live)
    for number in (2, 3):
        assert example(folder.install(number)).state == "foreign"
    assert identity(live) == first


@SYSTEMS
def test_a_folder_that_came_in_between_is_said_also_where_none_can_be_proven(
    world: World, monkeypatch: pytest.MonkeyPatch, system: str
) -> None:
    unproven(system, monkeypatch)
    folder = Folder(world, "link")
    folder.start()
    live = folder.home.skills_dir / "example"

    def late(stage: Path, path: Path, new: str, old: str | None) -> None:
        if path == live:
            live.rename(world.base / "aside")
            live.mkdir()
            (live / "SKILL.md").write_text("Theirs.")
        swap.publish(stage, path, new, old)

    with monkeypatch.context() as patch:
        patch.setattr(placing, "publish", late)
        row = example(folder.install(2))
    assert row.reason == "skill_kept_unexpected" and folder.holds("example", 2)
    (place,) = row.backups
    assert (place / "SKILL.md").read_text() == "Theirs."
    assert folder.install(2).ok and look(folder).unresolved == [place]
