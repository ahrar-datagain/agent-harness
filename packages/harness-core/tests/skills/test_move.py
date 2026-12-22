"""The move from a checkout to a release: every stop, the way back from each, and what stays untouched.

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
from harness_core.skills import bundle, install, move, ownership, placements, swap
from harness_core.skills.ownership import Destination

from .test_placements import World, needs_copy, seal, watched

OTHER = "b" * 40


@pytest.fixture
def world(release: Path, tmp_path: Path) -> World:
    return World(release, tmp_path)


def records(world: World) -> Path:
    """The folder for receipts of placements made from a release, apart from the checkout's."""
    return world.base / "state-release"


def run(
    world: World,
    *homes: skills.Home,
    direction: move.Direction = "move",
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
        reference=reference or world.reference,
        direction=direction,
        names=names,
        accept_links=accept_links,
        take=take,
        write=write,
    )


def done(result: move.Outcome) -> list[tuple[str, str, str, str | None]]:
    return [(s.skill, s.before, s.action, s.reason) for s in result.steps]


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


def stands(world: World, home: skills.Home, name: str) -> tuple[str, str, str]:
    """The phase of a placement and the state of its two receipts, as the inventory reads them."""
    (row,) = [r for r in listed(world, home).placements if r.skill == name]
    return row.move, row.record, row.release_record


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


def parked(dest: Destination) -> list[Path]:
    """Whatever a transaction still holds beside its receipt."""
    return sorted(
        path
        for folder in ("staging", "backups", "quarantine")
        for path in (dest.private / folder).glob("*")
    )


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


def failing(
    monkeypatch: pytest.MonkeyPatch, target: object, name: str, at: int = 1
) -> Callable[[], int]:
    """Make the ``at``-th call of a function fail the way a full disk or a kill would leave things."""
    real = getattr(target, name)
    calls = 0

    def stopped(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == at:
            raise OSError(5, f"stopped at {name}")
        return real(*args, **kwargs)

    monkeypatch.setattr(target, name, stopped)
    return lambda: calls


def test_a_link_is_moved_in_one_exchange_and_the_original_stays_parked(
    world: World,
) -> None:
    home = world.home("linked")
    world.from_checkout(home)
    link = home.skills_dir / "example"
    original, target = link.lstat().st_ino, os.readlink(link)
    old, new = pair(world, home, "example")
    recorded = shape(old.private)

    result = run(world, home)
    assert done(result) == [
        ("example", "none", "moved", None),
        ("second", "none", "moved", None),
    ]
    assert result.ok
    assert os.readlink(link) == str(world.root / "skills/example")
    assert (link / "SKILL.md").is_file()
    # The checkout's receipt is untouched. It now names an object the home no longer shows.
    assert shape(old.private) == recorded
    assert stands(world, home, "example") == ("open", "identity_changed", "pending")
    held = new.read({})
    assert held is not None and held.pending is not None
    assert held.release_id == world.pin and held.pending.quarantine is None
    # The very link that was there is kept, not a description of it.
    (stage,) = parked(new)
    assert stage == new.private / "staging" / held.pending.stage
    assert (stage.lstat().st_ino, os.readlink(stage)) == (original, target)
    assert result.after.open_moves[0] == 2

    # Again: nothing is done twice.
    again = run(world, home)
    assert done(again) == [
        ("example", "open", "none", None),
        ("second", "open", "none", None),
    ]
    assert parked(new) == [stage]


def test_the_way_back_returns_the_same_link_and_leaves_no_release_receipt(
    world: World,
) -> None:
    home = world.home("linked")
    world.from_checkout(home)
    old, new = pair(world, home, "example")
    before = shape(home.skills_dir, old.private)

    run(world, home)
    back = run(world, home, direction="undo")
    assert done(back) == [
        ("example", "open", "undone", None),
        ("second", "open", "undone", None),
    ]
    # The same objects, inode for inode, and the checkout's receipt names them again.
    assert shape(home.skills_dir, old.private) == before
    assert stands(world, home, "example") == ("none", "equal_unproven", "none")
    assert new.read({}) is None and parked(new) == []
    assert back.after.open_moves == (0, None)
    # A checkout-mode check, as an older build runs it, finds its own link in order.
    again = skills.check(
        world.checkout,
        [home],
        pin=world.checkout_pin,
        state_dir=world.state,
        checkout=True,
    )
    assert again.ok and {row.action for row in again.rows} == {"none"}
    assert run(world, home, direction="undo").steps == ()
    # And the move can be made again afterwards.
    assert {step.action for step in run(world, home).steps} == {"moved"}


def test_closing_ends_the_way_back_and_removes_only_the_checkout_receipt(
    world: World,
) -> None:
    home = world.home("linked")
    world.from_checkout(home)
    link = home.skills_dir / "example"
    old, new = pair(world, home, "example")
    run(world, home)
    placed = ownership.identify(link)

    closed = run(world, home, direction="close")
    assert done(closed) == [
        ("example", "open", "closed", None),
        ("second", "open", "closed", None),
    ]
    assert os.readlink(link) == str(world.root / "skills/example")
    held = new.read({})
    assert held is not None and held.pending is None
    assert (held.identity, held.release_id) == (placed, world.pin)
    assert parked(new) == []
    # Only the receipt went. The folder and its lock stay.
    assert old.read({}) is None and not old.receipt.exists()
    assert (old.private / "install.lock").is_file()
    assert stands(world, home, "example") == ("none", "none", "equal_unproven")
    assert closed.after.open_moves == (0, None)
    for direction in ("undo", "close", "move"):
        assert run(world, home, direction=direction).steps == ()
    # An ordinary check against the release finds its own placement.
    check = skills.check(
        world.root,
        [home],
        pin=world.pin,
        state_dir=records(world),
    )
    assert check.ok


STOPS = {
    # stop: (what fails, the nth call, during which run)
    "staged_unrecorded": (Destination, "save", 1, "move"),
    "before_exchange": (install, "publish", 1, "move"),
    "close_before_capture": (swap, "move_at", 1, "close"),
    "close_before_final_record": (Destination, "save", 2, "close"),
    "close_before_forget": (Destination, "forget", 1, "close"),
}


@pytest.mark.parametrize(
    ("stop", "expected", "way_back"),
    [
        ("staged_unrecorded", ("none", "equal_unproven", "none"), None),
        ("before_exchange", ("stopped", "equal_unproven", "pending"), "undone"),
        ("close_before_capture", ("closing", "identity_changed", "pending"), "refused"),
        (
            "close_before_final_record",
            ("closing", "identity_changed", "pending"),
            "refused",
        ),
        (
            "close_before_forget",
            ("leftover", "identity_changed", "equal_unproven"),
            "refused",
        ),
    ],
)
def test_a_stop_at_every_step_leaves_a_state_the_next_run_continues_from(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    stop: str,
    expected: tuple[str, str, str],
    way_back: str | None,
) -> None:
    home = world.home("linked")
    world.from_checkout(home)
    link = home.skills_dir / "example"
    original, target = link.lstat().st_ino, os.readlink(link)
    old, new = pair(world, home, "example")
    before = shape(home.skills_dir, old.private)
    only = {"example"}
    where, name, at, during = STOPS[stop]

    if during == "close":
        assert done(run(world, home, names=only)) == [
            ("example", "none", "moved", None)
        ]
    with monkeypatch.context() as patch:
        calls = failing(patch, where, name, at)
        failed = run(world, home, direction=cast(move.Direction, during), names=only)
    assert calls() >= at
    assert [(s.action, s.reason) for s in failed.steps] == [
        ("failed", "skill_io_error")
    ]
    assert stands(world, home, "example") == expected
    # The other placement in the same home was not part of the run.
    assert stands(world, home, "second") == ("none", "equal_unproven", "none")
    moved = during == "close"
    assert os.readlink(link) == (
        str(world.root / "skills/example") if moved else target
    )
    if not moved:
        assert link.lstat().st_ino == original

    back = run(world, home, direction="undo", names=only)
    if way_back is None:
        assert back.steps == ()
    elif way_back == "undone":
        assert done(back) == [("example", expected[0], "undone", None)]
        assert shape(home.skills_dir, old.private) == before
        assert new.read({}) is None
    else:
        # Closing had begun, so the parked link may be gone: there is no way back any more.
        assert done(back) == [("example", expected[0], "refused", "skill_move_closed")]
        assert stands(world, home, "example") == expected

    # Going on from the stop ends closed, whatever the stop was.
    if not moved:
        assert done(run(world, home, names=only)) == [
            ("example", "none" if way_back else expected[0], "moved", None)
        ]
        assert stands(world, home, "example") == (
            "open",
            "identity_changed",
            "pending",
        )
    assert done(run(world, home, direction="close", names=only)) == [
        ("example", "open" if not moved else expected[0], "closed", None)
    ]
    assert stands(world, home, "example") == ("none", "none", "equal_unproven")
    assert os.readlink(link) == str(world.root / "skills/example")
    assert [path for path in parked(new) if path.parent.name != "staging"] == []
    assert new.read({}) is not None and old.read({}) is None


def test_a_way_back_that_stops_half_way_is_finished_by_running_it_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = world.home("linked")
    world.from_checkout(home)
    old, new = pair(world, home, "example")
    before = shape(home.skills_dir, old.private)
    only = {"example"}
    run(world, home, names=only)

    with monkeypatch.context() as patch:
        # The first move is the exchange back. The second would take the staged link away.
        failing(patch, swap, "move_at", 2)
        failed = run(world, home, direction="undo", names=only)
    assert [(s.action, s.reason) for s in failed.steps] == [
        ("failed", "skill_io_error")
    ]
    # The original is back in the home already. Only the tidying is left.
    assert shape(home.skills_dir, old.private) == before
    assert stands(world, home, "example") == ("undoing", "equal_unproven", "pending")
    assert done(run(world, home, names=only)) == [
        ("example", "undoing", "refused", "skill_move_undoing")
    ]
    assert done(run(world, home, direction="close", names=only)) == [
        ("example", "undoing", "refused", "skill_move_undoing")
    ]
    assert done(run(world, home, direction="undo", names=only)) == [
        ("example", "undoing", "undone", None)
    ]
    assert shape(home.skills_dir, old.private) == before
    assert new.read({}) is None and parked(new) == []


@needs_copy
def test_a_copy_that_already_matches_is_recorded_and_never_touched(
    world: World,
) -> None:
    home = world.home("copies", "copy")
    copies_from_checkout(world, home)
    old, new = pair(world, home, "example")
    folder = shape(home.skills_dir)
    recorded = shape(old.private)

    result = run(world, home)
    assert done(result) == [
        ("example", "none", "recorded", None),
        ("second", "none", "recorded", None),
    ]
    # Not one object in the home changed, and nothing was staged.
    assert shape(home.skills_dir) == folder and shape(old.private) == recorded
    assert parked(new) == []
    assert stands(world, home, "example") == ("open", "current", "current")
    held, earlier = new.read({}), old.read({})
    assert held is not None and earlier is not None
    assert held.identity == earlier.identity and held.release_id == world.pin
    assert result.after.open_moves[0] == 2

    back = run(world, home, direction="undo", names={"example"})
    assert done(back) == [("example", "open", "undone", None)]
    assert new.read({}) is None and shape(old.private) == recorded
    assert stands(world, home, "example") == ("none", "current", "none")

    closed = run(world, home, direction="close")
    assert done(closed) == [("second", "open", "closed", None)]
    assert shape(home.skills_dir) == folder
    assert stands(world, home, "second") == ("none", "none", "current")
    check = skills.check(
        world.root,
        [home],
        pin=world.pin,
        state_dir=records(world),
    )
    assert [row.state for row in check.rows] == ["foreign", "ok"]


@needs_copy
def test_a_copy_that_differs_is_exchanged_and_the_original_folder_comes_back_whole(
    world: World,
) -> None:
    home = world.home("copies", "copy")
    edited = "Text of the checkout, edited after the release.\n"
    (world.checkout / "skills/example/references/note.md").write_text(edited)
    copies_from_checkout(world, home)
    folder = home.skills_dir / "example"
    (folder / "kept-by-the-user.md").write_text("a note of my own\n")
    old, new = pair(world, home, "example")
    before = shape(home.skills_dir, old.private)
    original = folder.lstat().st_ino

    result = run(world, home)
    assert done(result) == [
        ("example", "none", "moved", None),
        ("second", "none", "recorded", None),
    ]
    assert folder.lstat().st_ino != original
    assert (folder / "references/note.md").read_bytes() == (
        world.root / "skills/example/references/note.md"
    ).read_bytes()
    assert not (folder / "kept-by-the-user.md").exists()
    (stage,) = parked(new)
    assert stage.parent.name == "backups" and stage.lstat().st_ino == original
    assert (stage / "kept-by-the-user.md").read_text() == "a note of my own\n"
    assert stands(world, home, "example") == ("open", "identity_changed", "pending")

    placed = folder.lstat().st_ino
    back = run(world, home, direction="undo", names={"example"})
    assert done(back) == [("example", "open", "undone", None)]
    assert shape(home.skills_dir, old.private) == before
    # What stood there in between is kept too: somebody may have written in it.
    (between,) = parked(new)
    assert new.read({}) is None and back.steps[0].backup == between
    assert between.parent.name == "backups" and between.lstat().st_ino == placed

    run(world, home, names={"example"})
    closed = run(world, home, direction="close", names={"example"})
    assert done(closed) == [("example", "open", "closed", None)]
    # A replaced folder is never deleted: closing keeps it as the backup.
    (backup,) = [path for path in parked(new) if path != between]
    assert closed.steps[0].backup == backup
    assert backup.parent.name == "backups" and backup.lstat().st_ino == original
    assert (backup / "references/note.md").read_text() == edited
    assert stands(world, home, "example") == ("none", "none", "current")


@pytest.mark.parametrize("kind", ["link", pytest.param("copy", marks=needs_copy)])
def test_a_home_on_another_volume_is_moved_through_a_folder_beside_it(
    world: World, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    def elsewhere(dest: Destination) -> bool:
        return True

    monkeypatch.setattr(install, "cross_volume", elsewhere)
    edited = "Text of the checkout, edited after the release.\n"
    if kind == "link":
        home = world.home("away")
        world.from_checkout(home)
    else:
        home = world.home("away", "copy")
        (world.checkout / "skills/example/references/note.md").write_text(edited)
        copies_from_checkout(world, home)
    placed = home.skills_dir / "example"
    old, new = pair(world, home, "example")
    before = shape(home.skills_dir, old.private)
    original = placed.lstat().st_ino
    only = {"example"}

    assert done(run(world, home, names=only)) == [("example", "none", "moved", None)]
    held = new.read({})
    assert held is not None and held.pending is not None and held.pending.cross
    # What was there is kept on the home's own volume, beside the skills folder.
    beside = home.skills_dir.resolve().parent / f".harness-{new.key}"
    assert (beside / held.pending.stage).lstat().st_ino == original
    assert stands(world, home, "example") == ("open", "identity_changed", "pending")

    moved = placed.lstat().st_ino
    back = run(world, home, direction="undo", names=only)
    assert done(back) == [("example", "open", "undone", None)]
    assert shape(home.skills_dir, old.private) == before
    assert new.read({}) is None
    # A link holds only its text and goes. A folder stays beside the skills folder.
    left = [path for path in beside.iterdir() if path.name != "quarantine"]
    assert [path.lstat().st_ino for path in left] == ([moved] if kind == "copy" else [])
    assert back.steps[0].backup == (left[0] if left else None)
    assert not list(beside.glob("quarantine/*"))

    assert done(run(world, home, names=only)) == [("example", "none", "moved", None)]
    closed = run(world, home, direction="close", names=only)
    assert done(closed) == [("example", "open", "closed", None)]
    settled = "current" if kind == "copy" else "equal_unproven"
    assert stands(world, home, "example") == ("none", "none", settled)
    if kind == "copy":
        # The very folder that was there, on its own volume, and no second copy of it.
        kept = closed.steps[0].backup
        assert kept is not None and kept.parent == beside
        assert kept.lstat().st_ino == original
        assert (kept / "references/note.md").read_text() == edited
        assert not (new.private / "backups").exists()
    else:
        assert os.readlink(placed) == str(world.root / "skills/example")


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
    shutil.copytree(world.root / "skills/second", bare.skills_dir / "second")
    before = shape(home.skills_dir, bare.skills_dir, world.state)

    result = run(world, home, bare)
    assert [
        (s.home, *row) for s, row in zip(result.steps, done(result), strict=True)
    ] == [
        (0, "example", "none", "moved", None),
        (0, "fourth", "none", "refused", "skill_not_shipped"),
        (0, "second", "none", "refused", "skill_move_unproven"),
        # In the checkout and recorded, but the installed release does not ship it.
        (0, "third", "none", "refused", "skill_not_shipped"),
        (1, "example", "none", "refused", "skill_move_unproven"),
        (1, "second", "none", "refused", "skill_move_unproven"),
    ]
    assert not result.ok
    after = shape(home.skills_dir, bare.skills_dir, world.state)
    changed = {path for path in before if before[path] != after.get(path)}
    assert changed == {str(home.skills_dir / "example")}
    # No folder was made in the release records for a placement that was refused.
    made = sorted(path.name for path in records(world).iterdir() if path.is_dir())
    assert made == [pair(world, home, "example")[1].key]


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
    before = shape(world.base)
    for write in (False, True):
        result = run(world, home, accept_links=False, write=write)
        assert not result.ok
        reasons = {step.skill: step.reason for step in result.steps}
        assert reasons["second"] == "skill_move_link"
        # By its inode number it equals its receipt or it does not. It is left either way.
        assert reasons["example"] in ("skill_move_link", "skill_move_unproven")
        assert {step.action for step in result.steps} == {"refused"}
        assert shape(home.skills_dir, world.state) == {
            path: seen
            for path, seen in before.items()
            if path.startswith((str(home.skills_dir) + "/", str(world.state) + "/"))
        }
    assert done(run(world, home, names={"second"})) == [
        ("second", "none", "moved", None)
    ]


def test_the_option_for_links_moves_nothing_that_no_receipt_names(
    world: World,
) -> None:
    home = world.home("bare")
    home.skills_dir.mkdir(parents=True)
    (home.skills_dir / "example").symlink_to(world.checkout / "skills/example")
    result = run(world, home, accept_links=True)
    assert done(result) == [("example", "none", "refused", "skill_move_unproven")]


def test_a_home_that_cannot_be_looked_at_is_never_a_run_with_nothing_to_do(
    world: World,
) -> None:
    good, shut, absent = world.home("good"), world.home("shut"), world.home("absent")
    world.from_checkout(good)
    world.from_checkout(shut)
    shut.skills_dir.chmod(0o000)
    # The home that could be read is served all the same.
    legs: list[tuple[move.Direction, list[str]]] = [
        ("move", ["moved"]),
        ("undo", ["undone"]),
        ("close", []),
        ("move", ["moved"]),
        ("close", ["closed"]),
    ]
    try:
        for direction, served in legs:
            result = run(
                world, good, shut, absent, direction=direction, names={"example"}
            )
            assert result.unread == ((1, "skill_tree_unreadable"), (2, None))
            assert not result.ok
            assert [step.action for step in result.steps if step.home == 0] == served
        assert stands(world, good, "example") == ("none", "none", "equal_unproven")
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
    for direction in ("move", "undo", "close"):
        with pytest.raises(HarnessError, match="skill_records_linked"):
            run(world, home, direction=direction)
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
        patch.setattr(install, "install", nothing)
        result = run(world, home, names={"example"})
    assert done(result) == [("example", "none", "failed", "skill_move_unverified")]
    assert not result.ok


@needs_copy
def test_a_matching_copy_that_is_replaced_while_it_is_read_is_not_recorded(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = world.home("copies", "copy")
    copies_from_checkout(world, home)
    folder = home.skills_dir / "example"
    real = ownership.identify
    looks = 0

    def identify(path: Path, *, dir_fd: int | None = None) -> ownership.Identity | None:
        nonlocal looks
        looks += 1
        if looks == 2:
            # The files were compared a moment ago. Somebody puts another folder there.
            folder.rename(world.base / "aside")
            folder.mkdir()
            (folder / "SKILL.md").write_text("somebody else's\n")
        return real(path, dir_fd=dir_fd)

    monkeypatch.setattr(move, "identify", identify)
    result = run(world, home, names={"example"})
    assert looks == 2
    assert done(result) == [("example", "none", "failed", "skill_identity_changed")]
    assert pair(world, home, "example")[1].read({}) is None
    assert (folder / "SKILL.md").read_text() == "somebody else's\n"


def test_a_release_receipt_that_cannot_be_read_stops_every_direction_for_its_placement(
    world: World,
) -> None:
    home = world.home("linked")
    world.from_checkout(home)
    run(world, home, names={"example"})
    _, new = pair(world, home, "example")
    new.receipt.write_text("{")
    before = shape(home.skills_dir, world.state, records(world))
    # Whether it is in a move cannot be told, so nothing is assumed either way.
    for direction in ("move", "undo", "close"):
        result = run(world, home, direction=direction, names={"example"})
        assert done(result) == [("example", "none", "refused", "skill_receipt_invalid")]
        assert result.steps[0].receipt_key == new.key
    assert shape(home.skills_dir, world.state, records(world)) == before
    # Its neighbour is moved as usual.
    assert done(run(world, home)) == [
        ("example", "none", "refused", "skill_receipt_invalid"),
        ("second", "none", "moved", None),
    ]


def test_one_placement_can_be_moved_and_looked_at_before_any_other(
    world: World,
) -> None:
    first, second = world.home("first"), world.home("second")
    world.from_checkout(first)
    world.from_checkout(second)
    result = run(world, first, names={"example"})
    assert done(result) == [("example", "none", "moved", None)]
    assert [row.move for row in listed(world, first, second).placements] == [
        "open",
        "none",
        "none",
        "none",
    ]
    assert result.after.open_moves[0] == 1
    assert done(run(world, first, direction="close")) == [
        ("example", "open", "closed", None)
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
        ("example", "none", "would_move", None),
        ("second", "none", "would_move", None),
    ]
    assert shape(world.base) == before and not records(world).exists()

    run(world, home, names={"example"})
    before = shape(world.base)
    with watched() as attempts:
        assert done(run(world, home, direction="undo", write=False)) == [
            ("example", "open", "would_undo", None)
        ]
        assert done(run(world, home, direction="close", write=False)) == [
            ("example", "open", "would_close", None)
        ]
    assert attempts == [] and shape(world.base) == before


def replaced(link: Path, by: Path) -> None:
    """Somebody else's link in the place, whatever stood there."""
    if os.path.lexists(link):
        link.unlink()
    link.symlink_to(by)


def test_something_else_in_the_place_of_a_moved_link_is_never_replaced(
    world: World,
) -> None:
    home = world.home("linked")
    world.from_checkout(home)
    link = home.skills_dir / "example"
    old, new = pair(world, home, "example")
    original = shape(home.skills_dir, old.private)[str(link)]
    run(world, home, names={"example"})
    replaced(link, world.base)
    before = shape(home.skills_dir, world.state, records(world))

    assert stands(world, home, "example")[0] == "conflict"
    refusals: tuple[tuple[move.Direction, str], ...] = (
        ("move", "skill_move_conflict"),
        ("close", "skill_move_conflict"),
        # What the move displaced is kept, and somebody's own link is in its place.
        ("undo", "skill_move_blocked"),
    )
    for direction, reason in refusals:
        for write in (False, True):
            result = run(
                world, home, direction=direction, names={"example"}, write=write
            )
            assert done(result) == [("example", "conflict", "refused", reason)]
    assert shape(home.skills_dir, world.state, records(world)) == before

    # Moved out of the way, the kept link returns to the empty place: the very one.
    link.rename(world.base / "aside")
    assert stands(world, home, "example")[0] == "conflict"
    only = {"example"}
    assert done(run(world, home, direction="undo", names=only, write=False)) == [
        ("example", "conflict", "would_undo", None)
    ]
    assert done(run(world, home, direction="undo", names=only)) == [
        ("example", "conflict", "undone", None)
    ]
    assert shape(home.skills_dir)[str(link)] == original
    assert stands(world, home, "example") == ("none", "equal_unproven", "none")
    assert new.read({}) is None and parked(new) == []
    assert os.readlink(world.base / "aside") == str(world.base)


@pytest.mark.parametrize("kind", ["link", pytest.param("copy", marks=needs_copy)])
@pytest.mark.parametrize("cross", [False, True])
def test_what_a_move_displaced_returns_where_the_moved_object_was_deleted(
    world: World, monkeypatch: pytest.MonkeyPatch, kind: str, cross: bool
) -> None:
    if cross:

        def elsewhere(dest: Destination) -> bool:
            return True

        monkeypatch.setattr(install, "cross_volume", elsewhere)
    home = world.home("deleted", "copy" if kind == "copy" else "link")
    if kind == "copy":
        note = world.checkout / "skills/example/references/note.md"
        note.write_text("edited after the release\n")
        copies_from_checkout(world, home)
    else:
        world.from_checkout(home)
    placed = home.skills_dir / "example"
    old, new = pair(world, home, "example")
    before = shape(home.skills_dir, old.private)
    run(world, home, names={"example"})
    placed.rename(world.base / "aside")
    back = run(world, home, direction="undo", names={"example"})
    assert done(back) == [("example", "conflict", "undone", None)]
    # Inode for inode what was there before the move.
    assert shape(home.skills_dir, old.private) == before
    assert new.read({}) is None


def test_a_move_whose_placement_was_replaced_before_the_exchange_is_given_up(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An older build repairs the link from another checkout while a move is stopped."""
    home = world.home("linked")
    world.from_checkout(home)
    link, only = home.skills_dir / "example", {"example"}
    _, new = pair(world, home, "example")
    with monkeypatch.context() as patch:
        failing(patch, install, "publish", 1)
        run(world, home, names=only)
    replaced(link, world.base)
    theirs = shape(home.skills_dir, world.state)
    assert stands(world, home, "example")[0] == "conflict"
    assert done(run(world, home, direction="undo", names=only, write=False)) == [
        ("example", "conflict", "would_give_up", None)
    ]
    assert done(run(world, home, direction="undo", names=only)) == [
        ("example", "conflict", "given_up", None)
    ]
    assert shape(home.skills_dir, world.state) == theirs
    assert new.read({}) is None and parked(new) == []
    assert stands(world, home, "example")[0] == "none"


@pytest.mark.parametrize("left", ["replaced", "empty"])
def test_a_close_that_had_begun_ends_also_where_the_placement_was_replaced(
    world: World, monkeypatch: pytest.MonkeyPatch, left: str
) -> None:
    home = world.home("linked")
    world.from_checkout(home)
    link, only = home.skills_dir / "example", {"example"}
    old, new = pair(world, home, "example")
    run(world, home, names=only)
    with monkeypatch.context() as patch:
        failing(patch, swap, "move_at", 1)
        run(world, home, direction="close", names=only)
    if left == "replaced":
        replaced(link, world.base)
    else:
        link.unlink()
    theirs = shape(home.skills_dir)
    assert stands(world, home, "example")[0] == "conflict"
    # The way back had ended when the close began.
    assert done(run(world, home, direction="undo", names=only)) == [
        ("example", "conflict", "refused", "skill_move_closed")
    ]
    assert done(run(world, home, direction="close", names=only)) == [
        ("example", "conflict", "given_up", None)
    ]
    assert shape(home.skills_dir) == theirs
    assert new.read({}) is None and old.read({}) is None and parked(new) == []
    assert stands(world, home, "example")[0] == "none"


@needs_copy
def test_a_recorded_copy_that_was_replaced_is_given_up_and_left(world: World) -> None:
    """Agents copy an edited skill in by hand. That must not hold up the whole folder."""
    home = world.home("copies", "copy")
    copies_from_checkout(world, home)
    folder, only = home.skills_dir / "example", {"example"}
    _, new = pair(world, home, "example")
    run(world, home, names=only)
    folder.rename(world.base / "aside")
    folder.mkdir()
    (folder / "SKILL.md").write_text("edited and copied in by hand\n")
    theirs = shape(home.skills_dir)
    assert stands(world, home, "example")[0] == "conflict"
    assert done(run(world, home, direction="undo", names=only)) == [
        ("example", "conflict", "given_up", None)
    ]
    assert shape(home.skills_dir) == theirs and new.read({}) is None


# --- what no receipt names, given to the release by a person ------------------------------------------------------


@needs_copy
@needs_copy
def test_a_copy_from_a_bundle_with_read_only_folders_can_be_moved_taken_back_and_closed(
    world: World,
) -> None:
    """A folder its owner cannot write to can neither be exchanged nor removed. The copy never is one."""
    home = world.home("copies", "copy")
    text = world.checkout / "skills/example/SKILL.md"
    text.write_text(text.read_text() + "\nEdited in the checkout.\n")
    copies_from_checkout(world, home)
    shipped = world.root / "skills/example"
    folders = [shipped, shipped / "references"]
    for folder in folders:
        folder.chmod(0o555)
    try:
        for direction, action in (
            ("move", "moved"),
            ("undo", "undone"),
            ("move", "moved"),
            ("close", "closed"),
        ):
            result = run(
                world,
                home,
                direction=cast(move.Direction, direction),
                names={"example"},
            )
            assert [step.action for step in result.steps] == [action]
        placed = home.skills_dir / "example/references"
        assert stat.S_IMODE(placed.stat().st_mode) == 0o755
        assert stands(world, home, "example") == ("none", "none", "current")
    finally:
        for folder in folders:
            folder.chmod(0o755)


@pytest.mark.parametrize("kind", ["link", pytest.param("copy", marks=needs_copy)])
def test_a_folder_its_owner_cannot_write_to_is_not_taken_and_the_move_can_be_undone(
    world: World, kind: Literal["link", "copy"]
) -> None:
    """The system refuses to exchange it. It stays whole in its place, and nothing is left to settle."""
    home = world.home("mine", kind)
    mine = home.skills_dir / "example"
    mine.mkdir(parents=True)
    (mine / "SKILL.md").write_text("my own\n")
    mine.chmod(0o555)
    before = shape(home.skills_dir)
    try:
        (step,) = run(world, home, names={"example"}, take=True).steps
        assert (step.action, step.reason) == ("failed", "skill_io_error")
        assert shape(home.skills_dir) == before
        assert stands(world, home, "example")[0] == "stopped"
        (step,) = run(world, home, names={"example"}, direction="undo").steps
        assert step.action == "undone" and shape(home.skills_dir) == before
        assert stands(world, home, "example")[0] == "none"
        assert parked(pair(world, home, "example")[1]) == []
    finally:
        mine.chmod(0o755)


@pytest.mark.parametrize("same", [True, False])
def test_a_folder_in_a_link_home_is_taken_kept_whole_and_can_come_back(
    world: World, same: bool
) -> None:
    home = world.home("linked")
    world.from_checkout(home)
    placed, only = home.skills_dir / "example", {"example"}
    old, new = pair(world, home, "example")
    placed.unlink()
    old.forget()
    shutil.copytree(world.root / "skills/example", placed)
    if not same:
        (placed / "references/note.md").write_text("edited and copied in by hand\n")
        (placed / "mine.md").write_text("a note of my own\n")
        (placed / "SKILL.md").unlink()
    before = shape(home.skills_dir, old.private)
    original = placed.lstat().st_ino

    # Nothing but the person's word does it, and that word is given for this one skill.
    assert done(run(world, home, names=only)) == [
        ("example", "none", "refused", "skill_move_unproven")
    ]
    with watched() as attempts:
        planned = run(world, home, names=only, take=True, write=False)
    assert attempts == [] and done(planned) == [("example", "none", "would_move", None)]
    found = planned.steps[0].found
    assert found is not None and (found.kind, found.same) == ("folder", same)
    if not same:
        assert found.changed == ("references/note.md",)
        assert found.extra == ("mine.md",) and found.missing == ("SKILL.md",)
    assert shape(home.skills_dir, old.private) == before

    taken = run(world, home, names=only, take=True)
    assert done(taken) == [("example", "none", "moved", None)]
    assert taken.steps[0].found == found
    # The kind this agent needs: a link, whatever stood there.
    assert os.readlink(placed) == str(world.root / "skills/example")
    assert stands(world, home, "example")[0] == "open"
    back = run(world, home, direction="undo", names=only)
    assert done(back) == [("example", "open", "undone", None)]
    assert shape(home.skills_dir, old.private) == before

    run(world, home, names=only, take=True)
    closed = run(world, home, direction="close", names=only)
    assert done(closed) == [("example", "open", "closed", None)]
    # The folder is not deleted, and the run says where it is.
    backup = closed.steps[0].backup
    assert backup is not None and backup.lstat().st_ino == original
    assert parked(new) == [backup]


@needs_copy
def test_a_folder_that_holds_the_releases_files_is_taken_without_an_exchange(
    world: World,
) -> None:
    home = world.home("copies", "copy")
    copies_from_checkout(world, home)
    folder, only = home.skills_dir / "example", {"example"}
    old, new = pair(world, home, "example")
    # Copied in by hand again: the same files, another folder than the receipt's.
    shutil.copytree(folder, world.base / "again")
    folder.rename(world.base / "aside")
    (world.base / "again").rename(folder)
    assert stands(world, home, "example")[1] == "identity_changed"
    before = shape(home.skills_dir)

    planned = run(world, home, names=only, take=True, write=False)
    assert done(planned) == [("example", "none", "would_adopt", None)]
    taken = run(world, home, names=only, take=True)
    assert done(taken) == [("example", "none", "adopted", None)]
    assert shape(home.skills_dir) == before
    # It is settled at once: the receipt of the folder that is gone went with it.
    assert old.read({}) is None and new.read({}) is not None
    assert stands(world, home, "example") == ("none", "none", "current")
    assert run(world, home, direction="undo", names=only).steps == ()


def test_a_link_that_leads_somewhere_unknown_is_taken_without_being_opened(
    world: World,
) -> None:
    home = world.home("linked")
    home.skills_dir.mkdir(parents=True)
    private = world.base / "private"
    private.mkdir()
    (private / "SKILL.md").write_text("nobody asked to read this\n")
    link, only = home.skills_dir / "example", {"example"}
    link.symlink_to(private)
    before = shape(home.skills_dir, private)
    opened: list[str] = []
    real = os.open

    def watching(path: Any, *args: Any, **kwargs: Any) -> int:
        opened.append(str(path))
        return real(path, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(os, "open", watching)
        planned = run(world, home, names=only, take=True, write=False)
        assert "private" not in opened
        taken = run(world, home, names=only, take=True)
    found = planned.steps[0].found
    assert found is not None and (found.kind, found.leads, found.reason) == (
        "link",
        None,
        "skill_target_foreign",
    )
    assert done(taken) == [("example", "none", "moved", None)]
    assert done(run(world, home, direction="undo", names=only))[0][2] == "undone"
    assert shape(home.skills_dir, private) == before


def test_a_take_is_for_one_named_skill_in_one_home_and_never_implied(
    world: World,
) -> None:
    first, second = world.home("first"), world.home("second")
    for home in (first, second):
        home.skills_dir.mkdir(parents=True)
        for name in ("example", "second"):
            (home.skills_dir / name).symlink_to(world.checkout / "skills" / name)
    before = shape(world.base)
    for homes, names, direction in (
        ((first, second), {"example"}, "move"),
        ((first,), None, "move"),
        ((first,), {"example", "second"}, "move"),
        ((first,), {"example"}, "undo"),
        ((first,), {"example"}, "close"),
    ):
        with pytest.raises(HarnessError, match="skill_take_unchosen"):
            run(
                world,
                *homes,
                names=names,
                direction=cast(move.Direction, direction),
                take=True,
            )
    assert shape(world.base) == before
    # The word for links is no word for what no receipt names.
    assert {step.reason for step in run(world, first, accept_links=True).steps} == {
        "skill_move_unproven"
    }
    run(world, first, names={"example"}, take=True)
    assert [row.move for row in listed(world, first, second).placements] == [
        "open",
        "none",
        "none",
        "none",
    ]


def test_what_could_not_be_kept_is_not_taken(world: World) -> None:
    home = world.home("linked")
    home.skills_dir.mkdir(parents=True)
    (home.skills_dir / "example").write_text("a file under a skill's name\n")
    before = shape(home.skills_dir)
    for write in (False, True):
        result = run(world, home, names={"example"}, take=True, write=write)
        assert done(result) == [("example", "none", "refused", "skill_take_type")]
    assert shape(home.skills_dir) == before


@needs_copy
def test_a_huge_folder_is_named_as_such_and_not_read_whole(world: World) -> None:
    home = world.home("linked")
    folder = home.skills_dir / "example"
    folder.mkdir(parents=True)
    for number in range(move.EXTRA_NAMED + 50):
        (folder / f"{number:04d}.md").write_text("mine\n")
    planned = run(world, home, names={"example"}, take=True, write=False)
    found = planned.steps[0].found
    assert found is not None and found.reason == "skill_tree_entries" and not found.same


def next_release(world: World, tmp_path: Path) -> bundle.Reference:
    """A second bundle whose example differs, as the reference a later run is given."""
    export = tmp_path / "next"
    shutil.copytree(world.root / "skills", export / "skills")
    (export / "skills/manifest.json").unlink()
    (export / "skills/example/references/note.md").write_text(
        "Text of the next release.\n"
    )
    pin = seal(export)
    bundle.emit(export, world.store, revision=OTHER, pin=pin)
    return bundle.candidate(world.store.root(pin), pin)


def test_a_newer_release_installed_while_a_move_is_open(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = world.home("linked")
    world.from_checkout(home)
    old, _ = pair(world, home, "example")
    before = shape(home.skills_dir, old.private)
    with monkeypatch.context() as patch:
        failing(patch, install, "publish", 1)
        run(world, home, names={"example"})
    run(world, home, names={"second"})
    newer = next_release(world, tmp_path)

    # A stopped move belongs to the release it began with: it is not carried over.
    stale = run(world, home, reference=newer, names={"example"})
    assert done(stale) == [
        ("example", "stopped", "refused", "skill_generation_conflict")
    ]
    back = run(world, home, direction="undo", reference=newer, names={"example"})
    assert done(back) == [("example", "stopped", "undone", None)]
    assert (
        shape(home.skills_dir, old.private)["%s" % (home.skills_dir / "example")]
        == (before[str(home.skills_dir / "example")])
    )
    assert done(run(world, home, reference=newer, names={"example"})) == [
        ("example", "none", "moved", None)
    ]
    assert os.readlink(home.skills_dir / "example") == str(
        newer.root / "skills/example"  # type: ignore[operator]
    )

    # An open one is closed by the bundle its receipt names, which is still there.
    closed = run(world, home, direction="close", reference=newer)
    assert {step.action for step in closed.steps} == {"closed"}
    assert os.readlink(home.skills_dir / "second") == str(world.root / "skills/second")
    # From here it is an ordinary release placement, and repair takes it to the newer bundle.
    assert newer.root is not None and newer.release_id is not None
    repaired = skills.repair(
        newer.root,
        [home],
        pin=newer.release_id,
        previous_pin=world.pin,
        state_dir=records(world),
    )
    assert repaired.ok
    assert os.readlink(home.skills_dir / "second") == str(newer.root / "skills/second")


def test_a_bundle_named_by_an_unfinished_receipt_counts_as_in_use(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What a later pruning step must read before it takes any bundle away."""
    home, away = world.home("linked"), world.home("not-listed")
    world.from_checkout(home)
    world.from_checkout(away)

    def uses(*homes: skills.Home) -> dict[str, tuple[bool, int, int, int, bool]]:
        result = placements.inventory(
            homes,
            state_dir=world.state,
            release_state_dir=records(world),
            store=world.store,
            reference=world.reference,
            installed=world.pin,
        )
        assert result.bundles_reason is None and result.bundles_certain
        return {
            use.release_id: (
                use.installed,
                use.links,
                use.receipts,
                use.pending,
                use.in_use,
            )
            for use in result.bundles or ()
        }

    assert uses(home) == {world.pin: (True, 0, 0, 0, True)}
    newer = next_release(world, tmp_path)
    assert newer.release_id is not None
    assert uses(home)[newer.release_id] == (False, 0, 0, 0, False)

    # Stopped before the exchange: no link leads into the bundle yet. Only the receipt names it.
    with monkeypatch.context() as patch:
        failing(patch, install, "publish", 1)
        run(world, home, reference=newer, names={"example"})
    assert uses(home)[newer.release_id] == (False, 0, 0, 1, True)
    # The receipts are read from their one folder, whichever homes are listed.
    assert uses(away)[newer.release_id] == (False, 0, 0, 1, True)
    run(world, home, direction="undo", names={"example"})
    assert uses(home)[newer.release_id] == (False, 0, 0, 0, False)

    # Open: the link and the unfinished receipt both need it.
    run(world, home, reference=newer, names={"example"})
    assert uses(home)[newer.release_id] == (False, 1, 0, 1, True)
    assert uses(away)[newer.release_id] == (False, 0, 0, 1, True)
    run(world, home, direction="close", names={"example"})
    assert uses(home)[newer.release_id] == (False, 1, 1, 0, True)

    # A receipt that cannot be read may name any bundle: the listing says it is not certain.
    pair(world, home, "example")[1].receipt.write_text("{")
    unsure = placements.inventory(
        [home],
        state_dir=world.state,
        release_state_dir=records(world),
        store=world.store,
        reference=world.reference,
    )
    assert not unsure.bundles_certain
    assert unsure.to_dict(str, str)["bundles"]["certain"] is False  # type: ignore[index]


def test_open_moves_are_counted_with_the_time_of_the_oldest(world: World) -> None:
    home = world.home("linked")
    world.from_checkout(home)
    assert listed(world, home).open_moves == (0, None)
    run(world, home)
    first = pair(world, home, "example")[1].receipt
    second = pair(world, home, "second")[1].receipt
    os.utime(first, (1_800_000_000, 1_800_000_000))
    os.utime(second, (1_800_000_600, 1_800_000_600))
    result = listed(world, home)
    assert result.open_moves == (2, 1_800_000_000.0)
    document = result.to_dict(str, str)
    assert document["open_moves"] == {"count": 2, "oldest": "2027-01-15T08:00:00Z"}
    row = document["placements"][0]  # type: ignore[index]
    assert row["move"] == {"phase": "open", "since": "2027-01-15T08:00:00Z"}

    run(world, home, direction="close", names={"example"})
    assert listed(world, home).open_moves == (1, 1_800_000_600.0)
    closed = listed(world, home).to_dict(str, str)["placements"][0]  # type: ignore[index]
    assert closed["move"] == {"phase": "none", "since": None}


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
    assert actions == {"moved": 8, "none": 8}
    assert {row.move for row in listed(world, *homes).placements} == {"open"}


def measured(
    base: Path, monkeypatch: pytest.MonkeyPatch, count: int
) -> dict[str, dict[str, int]]:
    """Move ``count`` recorded checkout links, take them back, move and close them, counting the work of each run."""
    release = base / "release"
    names = [f"skill-{number:04d}" for number in range(count)]
    for name in names:
        skill = release / "skills" / name
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(f"---\nname: {name}\n---\n")
    pin = seal(release)
    store = bundle.Store(base / "data/skill-releases", base / "data/skill-revisions")
    bundle.emit(release, store, revision="a" * 40, pin=pin)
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

    found: dict[str, dict[str, int]] = {}
    for direction, action in (
        ("move", "moved"),
        ("undo", "undone"),
        ("move", "moved"),
        ("close", "closed"),
    ):
        work.clear()
        listings.clear()
        with monkeypatch.context() as patch:
            patch.setattr(placements.tree, "read", read)
            patch.setattr(files, "read_state", read_state)
            patch.setattr(os, "fsync", fsync)
            patch.setattr(os, "listdir", listdir)
            patch.setattr(os, "scandir", scandir)
            patch.setattr(os, "open", opened)
            result = move.run(
                [home],
                state_dir=state,
                release_state_dir=release_state,
                store=store,
                reference=reference,
                direction=cast(move.Direction, direction),
                accept_links=True,
            )
        assert Counter(step.action for step in result.steps) == {action: count}
        assert result.after.open_moves[0] == (count if direction == "move" else 0)
        found[direction] = {
            **work,
            "home_listings": listings[identity(home.skills_dir)],
            "checkout_record_listings": listings[identity(state)],
            "release_record_listings": listings[identity(release_state)],
        }
    return found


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
    for direction in ("move", "undo", "close"):
        first, second, thousand = one[direction], two[direction], many[direction]
        for what in (
            "home_listings",
            "checkout_record_listings",
            "release_record_listings",
        ):
            # Each folder is listed once before the writes and once after them,
            # whatever the number of placements.
            assert first[what] == second[what] == thousand[what] <= 2, (direction, what)
        for what in ("files_hashed", "receipt_reads", "forced_to_disk", "opens"):
            # What a second placement adds is what each of a thousand adds.
            each = second[what] - first[what]
            fixed = first[what] - each
            assert (each > 0 or what == "files_hashed") and fixed >= 0, (
                direction,
                what,
                first,
                second,
            )
            assert thousand[what] == fixed + 1000 * each, (direction, what, thousand)
    # The numbers themselves, so a change in the transaction's cost is seen here.
    assert (one["move"]["files_hashed"], one["close"]["files_hashed"]) == (4, 3)
