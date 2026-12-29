"""Put a skill from a release into its place with one exchange, and keep what stood there.

An installation is five steps. It is prepared where what it replaces will be
kept, and its record names it from the start. The list says what will lie there.
Then comes the one exchange, and then the record is settled.

A stop can only lie between two of them. `settle` ends it by what is at the two
places now and needs no word from anybody. It makes no exchange, so nobody's
unfinished order is ever carried out by somebody else. Only what a run has just
built itself, and nobody saw in public, is deleted, and by that very run. What a
command that is gone had prepared is kept and listed like everything else.
"""

import os
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import NamedTuple

from harness_core import clock, files, fs
from harness_core.errors import HarnessError

from . import install, kept, ownership, swap, tree
from .kept import Entry, Why
from .manifest import Manifest, load
from .ownership import Destination, Identity, Pending, Receipt, identify
from .snapshot import Visit
from .swap import publish


class Ended(NamedTuple):
    """How an exchange came out."""

    placed: bool
    """The recorded object stands in its place."""
    kept: Path | None
    """What it replaced, or what never got there."""


class Unexpected(HarnessError):
    """Something nobody had listed was in the way for a moment. It lies in ``kept`` now."""

    def __init__(self, place: Path) -> None:
        super().__init__("skill_kept_unexpected")
        self.kept = place


def _look(path: Path, proof: bool = True) -> Identity | None:
    """What is there. With ``proof`` a folder that this volume cannot tell from another one is no answer."""
    found = identify(path)
    if proof and found is not None and found.mode == "copy" and found.copy_id is None:
        raise HarnessError(ownership.identity_unavailable())
    return found


def settle(dest: Destination, record: Receipt, timer: clock.Clock) -> Ended:
    """End an exchange that was begun, by what is at both places now. The destination lock is held.

    A place that cannot be read raises, and then everything stays as it is.
    Only a folder that was recorded with a proof is asked for one.
    """
    plan = record.pending
    if plan is None:
        raise HarnessError("skill_pending_conflict")
    place = kept.area(dest, cross=plan.cross) / plan.stage
    proof = bool(record.identity.copy_id or (plan.old and plan.old.copy_id))
    here, there = _look(dest.path, proof), _look(place, proof)
    placed = here == record.identity
    listed = kept.entries(dest.private, plan.stage)[0]
    entry = None
    if there is not None:
        entry = kept.fitting(listed, place) or kept.add(
            dest,
            place,
            place,
            there,
            "prepared" if there == record.identity else "unexpected",
            timer,
        )
    if not placed and (there == record.identity or here == plan.old):
        for undone in listed:
            if undone.place == place and undone.object == plan.old:
                kept.strike(undone)
    if here is not None:
        kept.sync(dest.path.parent)
    dest.save(
        replace(record, pending=None) if placed else install.prior_receipt(record, plan)
    )
    if entry is not None and entry.why == "unexpected":
        raise Unexpected(place)
    return Ended(placed, place if entry else None)


def _withdraw(
    dest: Destination,
    stage: Path,
    made: Identity,
    entry: Entry | None,
    previous: Receipt | None,
) -> None:
    """Delete what this very run has built, as long as it never stood in public. Else its record stays, and says so."""
    if identify(stage) != made or identify(dest.path) == made:
        return
    with tree.directory(stage.parent, owned=True) as fd:
        info = os.stat(stage.name, dir_fd=fd, follow_symlinks=False)
        if (info.st_dev, info.st_ino) != (made.dev, made.ino):
            raise HarnessError("skill_identity_changed")
        folder = fs.SafeDir(stage.parent, fd)
        if made.mode == "link":
            folder.remove_link(stage.name, info)
        else:
            folder.remove_tree(stage.name, info)
        os.fsync(fd)
    if entry is not None:
        kept.strike(entry)
    dest.save(previous)


def place(
    dest: Destination,
    old: Identity | None,
    previous: Receipt | None,
    manifest: Manifest,
    visit: Visit,
    timer: clock.Clock,
    verify_source: Callable[[], None],
    discovery: set[Path],
    why: Why,
) -> Path | None:
    """The five steps. Returns where what stood in the place is kept. The destination lock is held.

    ``old`` is what the caller found there and decided about. If something else
    is there by now, nothing is changed.
    Only a copy of ours has to be told from an equal one made later. So a link can take a folder's place on every system.
    """
    if swap.closed(dest.path):
        raise HarnessError("skill_folder_closed")
    dest.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with tree.directory(dest.path.parent):
        pass
    cross = install.cross_volume(dest)
    work = install.workspace(dest, kept.area(dest, cross=cross), discovery)
    if dest.mode == "copy":
        proven = ownership.stable_identity(work)
        if proven is None:
            raise HarnessError(ownership.identity_unavailable())
        if not proven:
            raise HarnessError("skill_identity_unproven")
    swap.require_supported(work, dest.mode, old.mode if old else None)
    stage = work / clock.filename_stamp(clock=timer)
    try:
        if dest.mode == "link":
            stage.symlink_to(dest.source)
        else:
            stage.mkdir(mode=0o700)
    except FileExistsError:
        raise HarnessError("skill_stage_occupied") from None
    made = _look(stage)
    if (
        made is None
        or made.mode != dest.mode
        or (
            os.listdir(stage)
            if made.mode == "copy"
            else made.target != str(dest.source)
        )
    ):
        raise HarnessError("skill_stage_occupied")
    record = Receipt(
        dest.key,
        dest.path.name,
        made,
        manifest.release_id,
        1 if previous is None else previous.generation + 1,
        Pending(
            old,
            stage.name,
            cross,
            previous.release_id if previous else None,
            previous.identity if previous and previous.identity != old else None,
        ),
    )
    entry = None
    try:
        kept.sync(work)
        dest.save(record)
        if made.mode == "copy":
            install.copy_tree(dest.source, stage, writable=True)
        if old is not None:
            entry = kept.add(dest, stage, dest.path, old, why, timer)
        install.verify(dest, stage, record, manifest, visit)
        verify_source()
        if identify(dest.path) != old or identify(stage) != made:
            raise HarnessError("skill_identity_changed")
        try:
            publish(stage, dest.path, made.mode, old.mode if old else None)
        except FileExistsError:
            raise HarnessError("skill_identity_changed") from None
    except BaseException:
        _withdraw(dest, stage, made, entry, previous)
        raise
    ended = settle(dest, record, timer)
    if not ended.placed:
        raise HarnessError("skill_identity_changed")
    return ended.kept


def is_ours(dest: Destination) -> bool:
    """Whether a recorded copy still is, byte for byte, what its own release has."""
    record, here = dest.read({}), identify(dest.path)
    if (
        dest.releases_root is None
        or record is None
        or record.pending
        or record.identity.mode != "copy"
        or here != record.identity
    ):
        return False
    pin = record.release_id
    its = load(dest.releases_root / pin, pin).skills.get(dest.path.name)
    return its is not None and Visit(None).compare(dest.path, pin, its, bounded=True) is None  # fmt: skip


def was_moved(dest: Destination) -> bool:
    """Whether `put_aside` was stopped after its move, with the receipt still here. A copy that somebody else took away wasn't."""
    record = dest.read({})
    if record is None or record.pending or identify(dest.path) is not None:
        return False
    listed = kept.entries(dest.private)[0]
    return any(one.object == record.identity == identify(one.place) for one in listed)


def forget_moved(dest: Destination) -> bool:
    with files.exclusive_lock(dest.private / "install.lock"):
        if gone := was_moved(dest):
            dest.forget()
    return gone


def put_aside(dest: Destination, timer: clock.Clock, discovery: set[Path]) -> bool:
    """Keep a copy of ours elsewhere whose skill the installed release no longer has. False if it isn't ours to the last byte.

    The list names it before it moves. A stop in between leaves an entry without its object, and the next run strikes that.
    """
    with files.exclusive_lock(dest.private / "install.lock"):
        if not is_ours(dest) or (old := identify(dest.path)) is None:
            return False
        if swap.closed(dest.path):
            raise HarnessError("skill_folder_closed")
        area = kept.area(dest, cross=install.cross_volume(dest))
        work = install.workspace(dest, area, discovery)
        swap.require_supported(work, "copy", None)
        for undone in kept.entries(dest.private)[0]:
            if undone.object == old:
                kept.strike(undone)
        place = work / clock.filename_stamp(clock=timer)
        entry = kept.add(dest, place, dest.path, old, "repair", timer)
        with (
            tree.directory(dest.path.parent) as src,
            tree.directory(work, owned=True) as dst,
        ):
            try:
                swap.move_at(src, dest.path.name, dst, place.name)
            except OSError:
                if identify(dest.path) == old:
                    kept.strike(entry)
                raise
            if ownership.identify(place, dir_fd=dst) != old:
                swap.move_at(dst, place.name, src, dest.path.name)
                kept.strike(entry)
                raise HarnessError("skill_path_occupied")
        dest.forget()
    return True
