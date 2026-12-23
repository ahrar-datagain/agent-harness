"""The move from a checkout to a release: one exchange, what stays untouched, and the way back from the list.

Every home here is a scratch folder under the test's own directory.
"""

import os
import shutil
import stat
import threading
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, cast

import pytest

from harness_core import files, skills
from harness_core.errors import HarnessError
from harness_core.skills import (
    bundle,
    install,
    kept,
    move,
    ownership,
    placements,
    placing,
    swap,
)
from harness_core.skills.ownership import Destination

from .test_placements import World, copied, needs_copy, seal, watched

OTHER = "b" * 40
ONLY = {"example"}
KINDS = ["link", pytest.param("copy", marks=needs_copy)]
type Mode = Literal["link", "copy"]


@pytest.fixture
def world(release: Path, tmp_path: Path) -> World:
    return World(release, tmp_path)


def records(world: World) -> Path:
    """The folder for receipts of placements made from a release, apart from the checkout's."""
    return world.base / "state-release"


def run(
    world: World,
    *homes: skills.Home,
    names: set[str] | None = None,
    write: bool = True,
    reference: bundle.Reference | None = None,
    accept_links: bool = True,
    take: bool = False,
) -> move.Outcome:
    return move.run(
        homes,
        state_dir=world.state,
        release_state_dir=records(world),
        store=world.store,
        installed=lambda: reference or world.reference,
        names=names,
        accept_links=accept_links,
        take=take,
        write=write,
    )


def done(result: move.Outcome) -> list[tuple[str, str, str | None]]:
    return [(step.row.skill, step.action, step.reason) for step in result.steps]


def pair(world: World, home: skills.Home, name: str) -> tuple[Destination, Destination]:
    path = home.skills_dir.resolve() / name
    return (
        Destination(path, world.state, path, None, home.mode),
        Destination(path, records(world), path, None, home.mode),
    )


def listed(world: World, *homes: skills.Home) -> placements.Inventory:
    return placements.inventory(
        homes,
        state_dir=world.state,
        release_state_dir=records(world),
        store=world.store,
        reference=world.reference,
    )


def stands(world: World, home: skills.Home, name: str) -> tuple[str, str]:
    """What the two receipts of a placement say about it, the checkout's first, as the inventory reads them."""
    (row,) = [r for r in listed(world, home).placements if r.skill == name]
    return row.record, row.release_record


def shape(*roots: Path) -> dict[str, object]:
    """Every object under the roots with its identity: what a way back must restore exactly."""
    found: dict[str, object] = {}
    for root in roots:
        for path in sorted(root.rglob("*")) if root.exists() else []:
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                found[str(path)] = ("link", os.readlink(path), info.st_ino)
            elif stat.S_ISREG(info.st_mode):
                found[str(path)] = ("file", path.read_bytes(), info.st_ino)
            else:
                found[str(path)] = ("folder", info.st_ino)
    return found


def aside(world: World, home: skills.Home) -> kept.Kept:
    return kept.look(records(world), [home.skills_dir], [world.state])


def back(step: move.Step, home: skills.Home) -> None:
    """What the printed commands do, for a step that moved something."""
    assert step.kept is not None
    place = home.skills_dir / step.row.skill
    place.rename(step.kept.with_name(f"{step.kept.name}-replaced"))
    step.kept.rename(place)


def copies_from_checkout(world: World, home: skills.Home) -> None:
    world.checkout_pin = seal(world.checkout)
    placed = skills.check(
        world.checkout,
        [home],
        pin=world.checkout_pin,
        state_dir=world.state,
        repair=True,
    )
    assert placed.ok, placed.to_dict()


def from_checkout(world: World, home: skills.Home) -> None:
    if home.mode == "link":
        world.from_checkout(home)
    else:
        copies_from_checkout(world, home)


def repaired(world: World, home: skills.Home, by: bundle.Reference) -> skills.Report:
    """What `doctor --fix` does under this release."""
    assert by.root is not None and by.release_id is not None
    return skills.check(
        by.root,
        [home],
        pin=by.release_id,
        earlier={world.pin} - {by.release_id},
        state_dir=records(world),
        repair=True,
    )


class Killed(BaseException):
    """The process is gone. Nothing it would still have done is done."""


def killed(monkeypatch: pytest.MonkeyPatch, *, after: bool = False) -> None:
    """The next exchange is the last thing its process reaches, or the first it does not."""

    def last(stage: Path, path: Path, new: str, old: str | None) -> None:
        if after:
            swap.publish(stage, path, new, old)
        raise Killed

    def nothing(*_: object) -> None:
        return None

    monkeypatch.setattr(placing, "publish", last)
    monkeypatch.setattr(placing, "_withdraw", nothing)


@pytest.mark.parametrize("edited", [False, True], ids=["same_text", "other_text"])
@pytest.mark.parametrize("kind", KINDS)
def test_a_placement_is_moved_in_one_exchange_and_what_stood_there_is_kept_and_listed(
    world: World, kind: Mode, edited: bool
) -> None:
    """Also where the files are the same: else both records would name the one folder."""
    home = world.home("mine", kind)
    if edited:
        note = world.checkout / "skills/example/references/note.md"
        note.write_text("Text of the checkout, edited after the release.\n")
    from_checkout(world, home)
    live = home.skills_dir / "example"
    if edited and kind == "copy":
        (live / "mine.md").write_text("a note of my own\n")
    old, new = pair(world, home, "example")
    before, recorded = shape(home.skills_dir), shape(old.private)
    first = live.lstat().st_ino

    result = run(world, home)
    assert result.ok
    assert done(result) == [("example", "moved", None), ("second", "moved", None)]
    assert (live / "references/note.md").read_bytes() == (
        world.root / "skills/example/references/note.md"
    ).read_bytes()
    assert live.is_symlink() == (kind == "link")
    # Nothing is open. The release's record names what stands there, the checkout's what is kept.
    settled = "current" if kind == "copy" else "equal_unproven"
    assert stands(world, home, "example") == ("identity_changed", settled)
    assert shape(old.private) == recorded
    ((entry,), damaged) = kept.entries(new.private)
    assert not damaged and (entry.why, entry.path) == ("move", live)
    assert entry.place == result.steps[0].kept and entry.place.lstat().st_ino == first
    assert aside(world, home).clear
    assert repaired(world, home, world.reference).ok
    # Again: there is nothing left to do.
    assert run(world, home).steps == ()

    for step in result.steps:
        back(step, home)
    # The same objects, inode for inode, and the checkout's record names them again.
    assert shape(home.skills_dir) == before
    was = "current" if kind == "copy" else "equal_unproven"
    assert stands(world, home, "example") == (was, "identity_changed")
    # No repair takes them, and the move can be made again.
    assert {r.state for r in repaired(world, home, world.reference).rows} == {"foreign"}
    assert shape(home.skills_dir) == before
    assert {step.action for step in run(world, home).steps} == {"moved"}


@pytest.mark.parametrize("newer", [False, True], ids=["same_release", "newer_release"])
@pytest.mark.parametrize("kind", KINDS)
def test_no_repair_makes_the_exchange_that_a_stopped_move_had_begun(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: Mode,
    newer: bool,
) -> None:
    home = world.home("mine", kind)
    from_checkout(world, home)
    before = shape(home.skills_dir)
    _, new = pair(world, home, "example")
    with monkeypatch.context() as patch:
        killed(patch)
        with pytest.raises(Killed):
            run(world, home, names=ONLY)
    assert shape(home.skills_dir) == before
    # A preview changes nothing and says what comes first.
    planned = run(world, home, names=ONLY, write=False)
    assert done(planned) == [("example", "refused", "skill_pending")]
    by = next_release(world, tmp_path) if newer else world.reference
    rows = repaired(world, home, by).rows
    assert {row.state for row in rows} == {"foreign"}
    assert shape(home.skills_dir) == before and new.read({}) is None
    # Nothing says that something had been replaced. What had been prepared is kept.
    assert [entry.why for entry in kept.entries(new.private)[0]] == ["prepared"]
    assert aside(world, home).clear
    assert done(run(world, home, names=ONLY, reference=by)) == [
        ("example", "moved", None)
    ]


@pytest.mark.parametrize("by", ["move", "repair"])
@pytest.mark.parametrize("kind", KINDS)
def test_a_move_stopped_after_its_exchange_is_settled_by_whoever_comes_next(
    world: World, monkeypatch: pytest.MonkeyPatch, kind: Mode, by: str
) -> None:
    home = world.home("mine", kind)
    from_checkout(world, home)
    first = (home.skills_dir / "example").lstat().st_ino
    _, new = pair(world, home, "example")
    with monkeypatch.context() as patch:
        killed(patch, after=True)
        with pytest.raises(Killed):
            run(world, home, names=ONLY)
    placed = (home.skills_dir / "example").lstat().st_ino
    assert placed != first
    said = None
    if by == "move":
        (step,) = run(world, home, names=ONLY).steps
        assert (step.action, step.reason) == ("ended", None)
        said = step.kept
    else:
        assert repaired(world, home, world.reference).rows[0].action == "recovered"
    # The one exchange was made, and no second one.
    assert (home.skills_dir / "example").lstat().st_ino == placed
    ((entry,), _) = kept.entries(new.private)
    assert (entry.why, entry.place.lstat().st_ino) == ("move", first)
    assert said in (None, entry.place) and (said is None) is (by == "repair")
    held = new.read({})
    assert held is not None and held.pending is None and aside(world, home).clear


@pytest.mark.parametrize("kind", KINDS)
def test_somebody_else_in_the_place_for_a_moment_is_kept_and_named(
    world: World, monkeypatch: pytest.MonkeyPatch, kind: Mode
) -> None:
    home = world.home("mine", kind)
    from_checkout(world, home)
    live = home.skills_dir / "example"

    def late(stage: Path, path: Path, new: str, old: str | None) -> None:
        live.rename(world.base / "aside")
        live.mkdir()
        (live / "SKILL.md").write_text("Theirs.")
        swap.publish(stage, path, new, old)

    with monkeypatch.context() as patch:
        patch.setattr(placing, "publish", late)
        result = run(world, home, names=ONLY)
    assert done(result) == [("example", "failed", "skill_kept_unexpected")]
    place = result.steps[0].kept
    assert place is not None and (place / "SKILL.md").read_text() == "Theirs."
    assert aside(world, home).unresolved == [place]
    assert repaired(world, home, world.reference).rows[0].state == "ok"


@pytest.mark.parametrize("kind", KINDS)
def test_on_another_volume_it_is_kept_beside_the_agents_folder(
    world: World, monkeypatch: pytest.MonkeyPatch, kind: Mode
) -> None:
    def elsewhere(dest: Destination) -> bool:
        return True

    monkeypatch.setattr(install, "cross_volume", elsewhere)
    home = world.home("away", kind)
    from_checkout(world, home)
    before = shape(home.skills_dir)
    _, new = pair(world, home, "example")
    (step,) = run(world, home, names=ONLY).steps
    beside = home.skills_dir.resolve().parent / f".harness-{new.key}"
    assert step.action == "moved" and step.kept is not None
    assert step.kept.parent == beside and not (new.private / "backups").exists()
    assert aside(world, home).clear
    back(step, home)
    assert shape(home.skills_dir) == before


def test_only_what_a_receipt_proves_is_moved(world: World) -> None:
    home, bare = world.home("linked"), world.home("bare")
    for name in ("third", "fourth"):
        shutil.copytree(
            world.checkout / "skills/example", world.checkout / "skills" / name
        )
    world.from_checkout(home)
    # Replaced as well, and no option could give its place to a release without it.
    (home.skills_dir / "fourth").unlink()
    (home.skills_dir / "fourth").symlink_to(world.base / "nowhere")
    # A recorded link that something replaced, and a link nothing ever recorded.
    # (A new link to the same target can get the same inode and is then the same link.)
    (home.skills_dir / "second").unlink()
    (home.skills_dir / "second").symlink_to(world.checkout / "skills/example")
    bare.skills_dir.mkdir(parents=True)
    (bare.skills_dir / "example").symlink_to(world.checkout / "skills/example")
    copied(world.root / "skills/second", bare.skills_dir / "second")
    before = shape(home.skills_dir, bare.skills_dir, world.state)

    result = run(world, home, bare)
    assert [
        (step.row.home, *row)
        for step, row in zip(result.steps, done(result), strict=True)
    ] == [
        (0, "example", "moved", None),
        (0, "fourth", "refused", "skill_not_shipped"),
        (0, "second", "refused", "skill_move_unproven"),
        # In the checkout and recorded, but the installed release does not ship it.
        (0, "third", "refused", "skill_not_shipped"),
        (1, "example", "refused", "skill_move_unproven"),
        (1, "second", "refused", "skill_move_unproven"),
    ]
    assert not result.ok
    after = shape(home.skills_dir, bare.skills_dir, world.state)
    changed = {path for path in before if before[path] != after.get(path)}
    assert changed == {str(home.skills_dir / "example")}


def test_a_link_is_moved_only_when_the_run_says_it_is_the_harness_own(
    world: World,
) -> None:
    """A link's receipt holds nothing that an equal link made later could not have too."""
    home = world.home("linked")
    world.from_checkout(home)
    link = home.skills_dir / "example"
    # Made again by hand with the same text. Often it gets the same inode number.
    target = os.readlink(link)
    link.unlink()
    link.symlink_to(target)
    before = shape(home.skills_dir, world.state)
    for write in (False, True):
        result = run(world, home, accept_links=False, write=write)
        assert not result.ok
        reasons = {step.row.skill: step.reason for step in result.steps}
        assert reasons["second"] == "skill_move_link"
        # By its inode number it equals its receipt or it does not. It is left either way.
        assert reasons["example"] in ("skill_move_link", "skill_move_unproven")
        assert {step.action for step in result.steps} == {"refused"}
        assert shape(home.skills_dir, world.state) == before
    assert done(run(world, home, names={"second"})) == [("second", "moved", None)]


def test_a_home_that_cannot_be_looked_at_is_never_a_run_with_nothing_to_do(
    world: World,
) -> None:
    good, shut, absent = world.home("good"), world.home("shut"), world.home("absent")
    world.from_checkout(good)
    world.from_checkout(shut)
    shut.skills_dir.chmod(0o000)
    # The home that could be read is served all the same.
    try:
        for served in (["moved"], []):
            result = run(world, good, shut, absent, names=ONLY)
            assert result.unread == ((1, "skill_tree_unreadable"), (2, None))
            assert not result.ok
            assert [step.action for step in result.steps] == served
    finally:
        shut.skills_dir.chmod(0o755)


@pytest.mark.parametrize("which", ["checkout", "release"])
def test_records_reached_through_a_link_stop_a_run_before_anything_is_made(
    world: World, which: str
) -> None:
    home = world.home("linked")
    world.from_checkout(home)
    elsewhere = world.base / "elsewhere"
    if which == "checkout":
        world.state.rename(elsewhere)
        world.state.symlink_to(elsewhere)
    else:
        elsewhere.mkdir(mode=0o700)
        records(world).symlink_to(elsewhere)
    before = shape(world.base)
    with pytest.raises(HarnessError, match="skill_records_linked"):
        run(world, home)
    assert shape(world.base) == before


def test_a_run_reports_what_the_listing_after_it_shows(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = world.home("linked")
    world.from_checkout(home)

    def nothing(*args: object, **kwargs: object) -> None:
        return None

    # A step that raises nothing and does nothing must not be reported as done.
    with monkeypatch.context() as patch:
        patch.setattr(placing, "place", nothing)
        result = run(world, home, names=ONLY)
    assert done(result) == [("example", "failed", "skill_move_unverified")]
    assert not result.ok


@pytest.mark.parametrize("which", ["checkout", "release"])
def test_a_receipt_that_cannot_be_read_gives_no_permission(
    world: World, which: str
) -> None:
    home = world.home("linked")
    world.from_checkout(home)
    old, new = pair(world, home, "example")
    if which == "release":
        run(world, home, names=ONLY)
    (old if which == "checkout" else new).receipt.write_text("{")
    before = shape(home.skills_dir, world.state)
    # Whose it is cannot be told, so nothing is assumed, also with a person's word.
    for take in (False, True):
        result = run(world, home, names=ONLY, take=take)
        assert done(result) == [("example", "refused", "skill_receipt_invalid")]
    assert shape(home.skills_dir, world.state) == before
    # Its neighbour is moved as usual.
    assert done(run(world, home)) == [
        ("example", "refused", "skill_receipt_invalid"),
        ("second", "moved", None),
    ]


def test_a_run_that_may_not_write_changes_nothing_and_takes_no_lock(
    world: World,
) -> None:
    home = world.home("linked")
    world.from_checkout(home)
    before = shape(world.base)
    with watched() as attempts:
        planned = run(world, home, write=False)
    assert attempts == []
    assert done(planned) == [
        ("example", "would_move", None),
        ("second", "would_move", None),
    ]
    assert shape(world.base) == before and not records(world).exists()


@needs_copy
def test_a_copy_from_a_bundle_with_read_only_folders_can_be_replaced_again(
    world: World, tmp_path: Path
) -> None:
    """A placed copy is its owner's to change, whatever the bundle's permissions are."""
    home = world.home("copies", "copy")
    copies_from_checkout(world, home)
    assert run(world, home).ok
    placed = home.skills_dir / "example/references"
    assert stat.S_IMODE((world.root / "skills/example").stat().st_mode) == 0o555
    assert stat.S_IMODE(placed.stat().st_mode) == 0o755
    assert repaired(world, home, next_release(world, tmp_path)).ok
    assert (placed / "note.md").read_text() == "Text of the next release.\n"


# --- what no receipt names, given to the release by a person ------------------------------------------------------


@pytest.mark.parametrize("kind", KINDS)
def test_a_folder_without_write_permission_is_left_until_its_owner_gives_it(
    world: World, monkeypatch: pytest.MonkeyPatch, kind: Mode
) -> None:
    """The system moves no such folder. Nobody changes its permissions for its owner, not for a moment."""
    home = world.home("mine", kind)
    mine = home.skills_dir / "example"
    mine.mkdir(parents=True)
    (mine / "SKILL.md").write_text("my own\n")
    mine.chmod(0o555)
    before, original = shape(home.skills_dir), mine.lstat()
    changed: list[int] = []
    real = os.fchmod

    def watching(fd: int, mode: int) -> None:
        changed.append(os.fstat(fd).st_ino)
        real(fd, mode)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fchmod", watching)
        for write in (False, True):
            result = run(world, home, names=ONLY, take=True, write=write)
            assert done(result) == [("example", "refused", "skill_folder_closed")]
    # Nothing was prepared for it either.
    assert aside(world, home) == kept.Kept()
    assert original.st_ino not in changed and shape(home.skills_dir) == before
    assert mine.lstat().st_mode == original.st_mode
    mine.chmod(0o755)
    (step,) = run(world, home, names=ONLY, take=True).steps
    assert step.kept is not None and step.kept.lstat().st_ino == original.st_ino


@pytest.mark.parametrize("same", [True, False])
@pytest.mark.parametrize("kind", KINDS)
def test_somebodys_own_folder_is_taken_kept_whole_and_can_come_back(
    world: World, tmp_path: Path, kind: Mode, same: bool
) -> None:
    home = world.home("mine", kind)
    placed = home.skills_dir / "example"
    copied(world.root / "skills/example", placed)
    if not same:
        (placed / "references/note.md").write_text("edited and copied in by hand\n")
        (placed / "mine.md").write_text("a note of my own\n")
    before = shape(home.skills_dir)

    # Nothing but the person's word does it, and that word is given for this one skill.
    assert done(run(world, home, names=ONLY)) == [
        ("example", "refused", "skill_move_unproven")
    ]
    with watched() as attempts:
        planned = run(world, home, names=ONLY, take=True, write=False)
    assert attempts == [] and done(planned) == [("example", "would_move", None)]
    assert planned.steps[0].taken
    assert planned.steps[0].row.match == ("match" if same else "differs")
    assert shape(home.skills_dir) == before

    (step,) = run(world, home, names=ONLY, take=True).steps
    assert (step.action, step.taken) == ("moved", True)
    # The kind this agent needs, whatever stood there.
    assert placed.is_symlink() == (kind == "link")
    ((entry,), _) = kept.entries(pair(world, home, "example")[1].private)
    assert entry.why == "take" and aside(world, home).clear
    back(step, home)
    assert shape(home.skills_dir) == before
    # It is somebody's own again. No repair and no later release takes its place.
    for by in (world.reference, next_release(world, tmp_path)):
        assert repaired(world, home, by).rows[0].state == "foreign"
    assert shape(home.skills_dir)[str(placed)] == before[str(placed)]


def test_a_link_that_leads_somewhere_unknown_is_taken_without_being_opened(
    world: World,
) -> None:
    home = world.home("linked")
    home.skills_dir.mkdir(parents=True)
    # On a Mac the system's own temporary folder lies in one called private.
    unasked = world.base / "nobody-asked"
    unasked.mkdir()
    (unasked / "SKILL.md").write_text("nobody asked to read this\n")
    link = home.skills_dir / "example"
    link.symlink_to(unasked)
    before = shape(home.skills_dir, unasked)
    opened: list[str] = []
    real = os.open

    def watching(path: Any, *args: Any, **kwargs: Any) -> int:
        opened.append(str(path))
        return real(path, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(os, "open", watching)
        planned = run(world, home, names=ONLY, take=True, write=False)
        (step,) = run(world, home, names=ONLY, take=True).steps
        assert unasked.name not in opened
    assert planned.steps[0].row.reason == "skill_target_foreign"
    assert step.action == "moved"
    back(step, home)
    assert shape(home.skills_dir, unasked) == before


def test_a_take_is_for_one_named_skill_in_one_home_and_never_implied(
    world: World,
) -> None:
    first, second = world.home("first"), world.home("second")
    for home in (first, second):
        home.skills_dir.mkdir(parents=True)
        for name in ("example", "second"):
            (home.skills_dir / name).symlink_to(world.checkout / "skills" / name)
    before = shape(world.base)
    for homes, names in (
        ((first, second), ONLY),
        ((first,), None),
        ((first,), {"example", "second"}),
    ):
        with pytest.raises(HarnessError, match="skill_take_unchosen"):
            run(world, *homes, names=names, take=True)
    assert shape(world.base) == before
    # The word for links is no word for what no receipt names.
    assert {step.reason for step in run(world, first, accept_links=True).steps} == {
        "skill_move_unproven"
    }
    run(world, first, names=ONLY, take=True)
    assert [row.writer for row in listed(world, first, second).placements] == [
        "repair",
        "person",
        "person",
        "person",
    ]


def test_what_could_not_be_kept_is_not_taken(world: World) -> None:
    home = world.home("linked")
    home.skills_dir.mkdir(parents=True)
    (home.skills_dir / "example").write_text("a file under a skill's name\n")
    before = shape(home.skills_dir)
    for take in (False, True):
        for write in (False, True):
            result = run(world, home, names=ONLY, take=take, write=write)
            assert done(result) == [("example", "refused", "skill_take_type")]
    assert shape(home.skills_dir) == before


def next_release(world: World, tmp_path: Path) -> bundle.Reference:
    """A second bundle whose example differs, as the reference a later run is given."""
    export = tmp_path / "next"
    copied(world.root / "skills", export / "skills")
    (export / "skills/manifest.json").unlink()
    (export / "skills/example/references/note.md").write_text(
        "Text of the next release.\n"
    )
    pin = seal(export)
    bundle.emit(export, world.store, revision=OTHER, pin=pin)
    return bundle.candidate(world.store.root(pin), pin)


def test_one_move_at_a_time_and_a_read_never_waits(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = world.home("linked")
    world.from_checkout(home)
    monkeypatch.setattr(move, "LOCK_WAIT_S", 0.2)
    entered, leave = threading.Event(), threading.Event()

    def holder() -> None:
        with move.lock(records(world)):
            entered.set()
            leave.wait(30)

    thread = threading.Thread(target=holder)
    thread.start()
    try:
        assert entered.wait(30)
        watched_roots = [home.skills_dir, *sorted(world.state.iterdir())]
        before = shape(*watched_roots)
        with pytest.raises(HarnessError, match="state_lock_busy"):
            run(world, home)
        # The home and every checkout receipt are as they were.
        assert shape(*watched_roots) == before
        # A run that may not write, and the inventory, do not ask for the lock.
        assert {step.action for step in run(world, home, write=False).steps} == {
            "would_move"
        }
        assert len(listed(world, home).placements) == 2
    finally:
        leave.set()
        thread.join(30)
    assert {step.action for step in run(world, home).steps} == {"moved"}


def test_two_moves_started_together_move_each_placement_once(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The second waits for the first however busy the machine is: the subject
    # here is that nothing is moved twice, not how long a run waits.
    monkeypatch.setattr(move, "LOCK_WAIT_S", 120.0)
    homes = [world.home(f"home-{number}") for number in range(4)]
    for home in homes:
        world.from_checkout(home)
    results: list[move.Outcome | BaseException] = []
    start = threading.Barrier(2)

    def worker() -> None:
        try:
            start.wait(30)
            results.append(run(world, *homes))
        except BaseException as failure:  # noqa: BLE001 - reported by the assertion below
            results.append(failure)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(120)
    outcomes = [r for r in results if isinstance(r, move.Outcome)]
    assert len(outcomes) == 2, results
    actions = Counter(step.action for result in outcomes for step in result.steps)
    assert actions == {"moved": 8}
    assert sum(len(aside(world, home).entries) for home in homes[:1]) == 8


def measured(
    base: Path, monkeypatch: pytest.MonkeyPatch, count: int
) -> dict[str, dict[str, int]]:
    """Move ``count`` recorded checkout links, ask what is kept, and follow to the next release, counting each run."""
    names = [f"skill-{number:04d}" for number in range(count)]
    store = bundle.Store(base / "data/skill-releases", base / "data/skill-revisions")

    def released(letter: str) -> str:
        for name in names:
            skill = base / f"release-{letter}/skills" / name
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text(f"---\nname: {name}\n---\n{letter}\n")
        digest = seal(base / f"release-{letter}")
        bundle.emit(base / f"release-{letter}", store, revision=letter * 40, pin=digest)
        return digest

    pin, following = released("a"), released("b")
    release = base / "release-a"
    reference = bundle.candidate(store.root(pin), pin)
    checkout = base / "checkout"
    shutil.copytree(release / "skills", checkout / "skills")
    (checkout / ".git").mkdir()
    (checkout / "packages/harness-core").mkdir(parents=True)
    state, release_state = base / "state", base / "state-release"
    home = skills.Home("linked", base / "homes/linked")
    home.skills_dir.mkdir(parents=True)
    state.mkdir(mode=0o700)
    # A recorded checkout link for every skill, written directly: the subject here is the move.
    for name in names:
        link = home.skills_dir / name
        link.symlink_to(checkout / "skills" / name)
        dest = Destination(link, state, link, None, "link")
        made = ownership.identify(link)
        assert made is not None
        files.ensure_private_dir(dest.private, base=state)
        dest.save(ownership.Receipt(dest.key, name, made, pin, 1, None, True))

    # Whether the volume gives an inode number again is asked once per process as well.
    # How many tries that takes is up to whoever else makes files there: never counted.
    ownership.stable_identity(state, "link")

    work: Counter[str] = Counter()
    listings: Counter[tuple[int, int]] = Counter()
    real_read, real_state = placements.tree.read, files.read_state
    real_listdir, real_scandir, real_open = os.listdir, os.scandir, os.open

    def opened(path: Any, flags: int, mode: int = 0o777, **kwargs: Any) -> int:
        work["opens"] += 1
        return real_open(path, flags, mode, **kwargs)

    def read(path: Path, *args: Any, **kwargs: Any) -> Any:
        work["files_hashed"] += bool(kwargs.get("digest"))
        return real_read(path, *args, **kwargs)

    def read_state(path: Any, **kwargs: Any) -> Any:
        work["receipt_reads"] += str(path).endswith("receipt.json")
        return real_state(path, **kwargs)

    def fsync(fd: int) -> None:
        work["forced_to_disk"] += 1

    def identity(target: Any) -> tuple[int, int]:
        info = os.fstat(target) if isinstance(target, int) else os.stat(target)
        return info.st_dev, info.st_ino

    def listdir(target: Any = ".") -> list[Any]:
        listings[identity(target)] += 1
        return cast("list[Any]", real_listdir(target))

    def scandir(target: Any = ".") -> Any:
        listings[identity(target)] += 1
        return real_scandir(target)

    def counting(what: str, call: Callable[[], object]) -> None:
        work.clear()
        listings.clear()
        with monkeypatch.context() as patch:
            # What a volume can do is asked once per process. Each count stands for a new one.
            patch.setattr(swap, "_CAPABILITIES", {})
            patch.setattr(placements.tree, "read", read)
            patch.setattr(files, "read_state", read_state)
            patch.setattr(os, "fsync", fsync)
            patch.setattr(os, "listdir", listdir)
            patch.setattr(os, "scandir", scandir)
            patch.setattr(os, "open", opened)
            call()
        found[what] = {
            **{name: work[name] for name in WORK},
            "home_listings": listings[identity(home.skills_dir)],
            "checkout_record_listings": listings[identity(state)],
            "release_record_listings": listings[identity(release_state)],
        }

    def moving() -> None:
        result = move.run(
            [home],
            state_dir=state,
            release_state_dir=release_state,
            store=store,
            installed=lambda: reference,
            accept_links=True,
        )
        assert Counter(step.action for step in result.steps) == {"moved": count}

    def looking() -> None:
        asked = kept.look(release_state, [home.skills_dir], [state])
        assert asked.clear and len(asked.entries) == count

    def repairing() -> None:
        report = skills.check(
            store.root(following),
            [home],
            pin=following,
            earlier=[pin],
            state_dir=release_state,
            repair=True,
        )
        assert report.ok and {row.action for row in report.rows} == {"restored"}

    found: dict[str, dict[str, int]] = {}
    counting("move", moving)
    counting("look", looking)
    counting("repair", repairing)
    return found


WORK = ("files_hashed", "receipt_reads", "forced_to_disk", "opens")


def test_the_work_per_placement_is_the_same_at_one_two_and_a_thousand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Forcing to disk is counted and not done, also while the scratch folders are
    # built: a thousand exchanges forced one by one take minutes on a busy machine.
    def not_forced(fd: int) -> None:
        return None

    monkeypatch.setattr(os, "fsync", not_forced)
    one, two, many = (
        measured(tmp_path / str(count), monkeypatch, count) for count in (1, 2, 1000)
    )
    for run_of in ("move", "look", "repair"):
        first, second, thousand = one[run_of], two[run_of], many[run_of]
        for what in (
            "home_listings",
            "checkout_record_listings",
            "release_record_listings",
        ):
            # Each folder is listed once before the writes and once after them,
            # whatever the number of placements.
            assert first[what] == second[what] == thousand[what] <= 2, (run_of, what)
        for what in WORK:
            # What a second placement adds is what each of a thousand adds.
            each = second[what] - first[what]
            fixed = first[what] - each
            assert each >= 0 and fixed >= 0, (run_of, what, first, second)
            assert thousand[what] == fixed + 1000 * each, (run_of, what, thousand)
    # The number itself, so a change in the transaction's cost is seen here.
    assert one["move"]["files_hashed"] == 3 and one["look"]["files_hashed"] == 0
    assert one["repair"]["files_hashed"] == 2
