"""Put a skill from a release into its place with one exchange, and keep what stood there.

An installation is five steps. It is prepared where what it replaces will be
kept, and its record names it from the start. The list says what will lie there.
Then comes the one exchange, and then the record is settled.

A stop can only lie between two of them. `settle` ends it by what is at the two
places now and needs no word from anybody. It makes no exchange, so nobody's
unfinished order is ever carried out by somebody else. What a command that is gone
had prepared is kept and listed like everything else.

Two things are deleted, and nothing else is. A run takes back what it has just
built itself and nobody saw in public. And a link that our own record says we had
put there goes, if all it does is name a skill in a release of ours that is whole
and closed at that moment. A folder, and every other link, is kept.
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
from .manifest import Manifest
from .ownership import Destination, Identity, Pending, Receipt, identify
from .snapshot import Visit
from .swap import publish

# Whether a link of this name with this text is only a name in one of our own releases.
type Ours = Callable[[str, str], bool]


class Ended(NamedTuple):
    """How an exchange came out."""

    # The recorded object stands in its place.
    placed: bool
    # Where what it replaced, or what never got there, is kept.
    kept: Path | None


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


def _remove(place: Path, obj: Identity) -> None:
    """Delete this very object, in a folder that only the harness writes in."""
    with tree.directory(place.parent, owned=True) as fd:
        if identify(place, dir_fd=fd) != obj:
            raise HarnessError("skill_identity_changed")
        info = os.stat(place.name, dir_fd=fd, follow_symlinks=False)
        folder = fs.SafeDir(place.parent, fd)
        if obj.mode == "link":
            folder.remove_link(place.name, info)
        else:
            folder.remove_tree(place.name, info)
        os.fsync(fd)


def _our_link(plan: Pending) -> str | None:
    """The text of the link that stood there, if the release's record named that very object."""
    named = plan.previous_pin is not None and plan.previous_identity is None
    return plan.old.target if named and plan.old is not None else None


def settle(
    dest: Destination, record: Receipt, timer: clock.Clock, ours: Ours | None = None
) -> Ended:
    """End an exchange that was begun, by what is at both places now. The destination lock is held.

    A place that cannot be read raises, and then everything stays as it is.
    ``ours`` tells of a link that we had put there whether it holds anything. If
    not, it goes. Then its entry goes, so a stop between the two is ended the same way.
    """
    plan = record.pending
    if plan is None:
        raise HarnessError("skill_pending_conflict")
    place = kept.area(dest, cross=plan.cross) / plan.stage
    # Asked for only where one of the two was a folder with a proof. A link needs none,
    # and a folder that was recorded without one is told by its number, as it was then.
    proof = bool(record.identity.copy_id or (plan.old and plan.old.copy_id))
    here, there = _look(dest.path, proof), _look(place, proof)
    placed = here == record.identity
    listed = kept.entries(dest.private, plan.stage)[0]
    entry = None
    text = _our_link(plan) if placed else None
    if (
        text is not None
        and there is not None
        and there == plan.old
        and ours is not None
        and ours(dest.path.name, text)
    ):
        _remove(place, there)
        there = None
    if there is not None:
        entry = kept.fitting(listed, place) or kept.add(
            dest,
            place,
            place,
            there,
            "prepared" if there == record.identity else "unexpected",
            timer,
        )
    if (text is not None and there is None) or (
        not placed and (there == record.identity or here == plan.old)
    ):
        # Our own link is gone, or the exchange was never made: so nothing of it was kept.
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


def end(dest: Destination, timer: clock.Clock, ours: Ours) -> None:
    """End what was begun in a place that the installed release has no skill for. It puts nothing there."""
    with files.exclusive_lock(dest.private / "install.lock"):
        record = dest.read({})
        if record is not None and record.pending is not None:
            settle(dest, record, timer, ours)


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
    _remove(stage, made)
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
    ours: Ours | None = None,
) -> Path | None:
    """The five steps. Returns where what stood in the place is kept, if it is. The destination lock is held.

    ``old`` is what the caller found there and decided about. If something else
    is there by now, nothing is changed.
    """
    if swap.closed(dest.path):
        raise HarnessError("skill_folder_closed")
    dest.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with tree.directory(dest.path.parent):
        pass
    cross = install.cross_volume(dest)
    work = install.workspace(dest, kept.area(dest, cross=cross), discovery)
    # Only a copy of the harness's own has to be told from an equal one later. What stood
    # there is kept whatever it is, so a link can take a folder's place on every system.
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
    # It has to be what was just made: an empty folder, or a link with this text.
    # Anything else is somebody's, and nothing is written there or taken away.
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
    ended = settle(dest, record, timer, ours)
    if not ended.placed:
        raise HarnessError("skill_identity_changed")
    return ended.kept
