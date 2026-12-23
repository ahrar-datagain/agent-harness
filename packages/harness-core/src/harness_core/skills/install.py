"""Recoverable single-rename publication under the destination's U5 lock."""

import os
import secrets
import stat
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Literal

from harness_core import clock, files, fs
from harness_core.errors import HarnessError

from . import ownership, swap, tree
from .manifest import Manifest
from .ownership import Destination, Identity, Pending, Receipt, identify
from .snapshot import Visit
from .swap import publish


def _sync(path: Path) -> None:
    with tree.directory(path) as fd:
        os.fsync(fd)


class PutBack(HarnessError):
    """An exchange met something else than was planned, so that was put back.

    ``kept`` is where the folder is that had stood in the place for that moment.
    """

    def __init__(self, kept: Path | None) -> None:
        super().__init__("skill_path_occupied")
        self.kept = kept


def copy_tree(source: Path, destination: Path, *, writable: bool = False) -> None:
    """Populate an exclusively created root. Only the owner may retire the root.

    ``writable`` keeps everything open to its owner, whatever the source's
    permissions are. A placed copy is its owner's to change, and a folder that
    is not open can neither be exchanged nor removed again.
    """
    for path in source.iterdir():
        target = destination / path.name
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode):
            target.mkdir(mode=0o700)
            copy_tree(path, target, writable=writable)
        elif stat.S_ISREG(info.st_mode):
            mode = info.st_mode & 0o777 | (stat.S_IWUSR if writable else 0)
            files.atomic_write(target, tree.read(path, info), mode=mode)
        else:
            raise HarnessError("skill_tree_type")
    with tree.directory(destination) as fd:
        kept = source.lstat().st_mode & 0o777
        os.fchmod(fd, kept | files.DIR_MODE if writable else kept)
        os.fsync(fd)
    _sync(destination.parent)


def cross_volume(dest: Destination) -> bool:
    return dest.private.stat().st_dev != dest.path.parent.stat().st_dev


def _work(dest: Destination, pending: Pending) -> Path:
    if pending.cross:
        return dest.path.parent.parent / (".harness-" + dest.key)
    if pending.old and pending.old.mode == "copy":
        return dest.private / "backups"
    return dest.private / "staging"


def _quarantine(dest: Destination, plan: Pending, mode: str) -> Path:
    """Prove exclusive moves for abort and for retiring the previous entry."""
    work = _work(dest, plan)
    if not swap.supported(work, mode, None) or (
        plan.old
        and plan.old.mode != mode
        and not swap.supported(work, plan.old.mode, None)
    ):
        raise HarnessError("skill_quarantine_unsupported")
    root = files.ensure_private_dir(
        (work if plan.cross else dest.private) / "quarantine"
    )
    if root.stat().st_dev != work.stat().st_dev:
        raise HarnessError("skill_stage_unavailable")
    _sync(root.parent)
    return root


def _workspace(dest: Destination, pending: Pending, discovery: set[Path]) -> Path:
    work = _work(dest, pending)
    if pending.cross:
        if any(
            work.is_relative_to(folder) or folder.is_relative_to(work)
            for folder in discovery
        ):
            raise HarnessError("skill_stage_exposed")
        if work.parent.stat().st_dev != dest.path.parent.stat().st_dev:
            raise HarnessError("skill_stage_unavailable")
        work.mkdir(mode=0o700, exist_ok=True)
        with tree.directory(work, owned=True) as fd:
            if os.fstat(fd).st_mode & 0o077:
                raise HarnessError("skill_stage_unavailable")
    else:
        files.ensure_private_dir(work)
    return work


def closed(path: Path) -> bool:
    """True for a folder without write permission. The system moves such a folder into no other one.

    Its permissions are its owner's to change. A step that changed them for a
    moment could stop before it had put them back.
    """
    return not path.is_symlink() and path.is_dir() and not os.access(path, os.W_OK)


def _prepare(
    dest: Destination,
    old: Identity | None,
    pin: str,
    previous: Receipt | None,
    timer: clock.Clock,
    discovery: set[Path],
) -> Receipt:
    if closed(dest.path):
        raise HarnessError("skill_folder_closed")
    dest.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with tree.directory(dest.path.parent):
        pass
    # A folder may have to be kept later, under this very name.
    folders = dest.mode == "copy" or (old is not None and old.mode == "copy")
    name = clock.filename_stamp(clock=timer) if folders else secrets.token_hex(16)
    generation = 1 if previous is None else previous.generation + 1
    pending = Pending(
        old,
        name,
        cross_volume(dest),
        previous.release_id if previous else None,
        previous.identity if previous and previous.identity != old else None,
    )
    work = _workspace(dest, pending, discovery)
    if folders:
        proven = ownership.stable_identity(work)
        if proven is None:
            raise HarnessError(ownership.identity_unavailable())
        if not proven:
            raise HarnessError("skill_identity_unproven")
        swap.require_supported(work, "copy", "copy")
    swap.require_supported(work, dest.mode, old.mode if old else None)
    if old is not None:
        _quarantine(dest, pending, dest.mode)
    stage = work / name
    if dest.checkout:
        # Journal the private random name before creation. The provisional
        # identity can only authorize recovery inside this stage, never the home.
        if identify(stage) is not None:
            raise HarnessError("skill_stage_occupied")
        provisional = Identity(
            "link", os.geteuid(), work.stat().st_dev, 0, str(dest.source), None
        )
        dest.save(
            Receipt(
                dest.key,
                dest.path.name,
                provisional,
                pin,
                generation,
                replace(pending, phase="creating"),
                True,
            )
        )
    try:
        if dest.mode == "link":
            stage.symlink_to(dest.source)
        else:
            stage.mkdir(mode=0o700)
    except FileExistsError:
        if dest.checkout:
            dest.save(previous)
        raise HarnessError("skill_stage_occupied") from None
    identity = identify(stage)
    if identity is None:
        raise HarnessError("skill_stage_missing")
    if identity.mode != dest.mode or (
        identity.mode == "link" and identity.target != str(dest.source)
    ):
        raise HarnessError("skill_identity_changed")
    if identity.mode == "copy" and identity.copy_id is None:
        raise HarnessError("skill_identity_unsupported")
    record = Receipt(
        dest.key, dest.path.name, identity, pin, generation, pending, dest.checkout
    )
    try:
        if identity.mode == "copy":
            copy_tree(dest.source, stage, writable=True)
        _sync(work)
    except BaseException:
        abort(dest, record)
        raise
    dest.save(record)
    return record


def _verify(
    dest: Destination, path: Path, record: Receipt, manifest: Manifest, visit: Visit
) -> None:
    if identify(path) != record.identity:
        raise HarnessError("skill_identity_changed")
    if record.identity.mode == "link":
        if record.identity.target != str(dest.source):
            raise HarnessError("skill_source_changed")
        path = dest.source
    issue = visit.compare(path, manifest.release_id, manifest.skills[dest.path.name])
    if issue:
        raise HarnessError(issue)


def _discard(
    dest: Destination, record: Receipt, plan: Pending, expected: Identity
) -> None:
    """Capture exclusively before cleanup. Never delete using the shared stage name.

    Only for a link, and for a folder that was never in an agent's folder.
    """
    work = _work(dest, plan)
    stage = work / plan.stage
    root = _quarantine(dest, plan, record.identity.mode)
    name = plan.quarantine
    if name is None:
        name = secrets.token_hex(16)
        # A retry must find a captured object even if the rename completed
        # before either directory sync or before the receipt could be cleared.
        dest.save(replace(record, pending=replace(plan, quarantine=name)))
    held = root / name
    with (
        tree.directory(work, owned=True) as src,
        tree.directory(root, owned=True) as dst,
    ):
        if os.fstat(dst).st_mode & 0o077:
            raise HarnessError("skill_stage_unavailable")
        staged = identify(stage)
        try:
            if staged is not None:
                if staged != expected:
                    raise HarnessError("skill_identity_changed")
                swap.move_at(src, stage.name, dst, name)
            captured = ownership.identify(held, dir_fd=dst)
            if captured is None:
                if staged is not None:
                    raise HarnessError("skill_identity_changed")
                # Restart after removal and before the committed receipt.
            elif captured != expected:
                swap.move_at(dst, name, src, stage.name)
                raise HarnessError("skill_identity_changed")
            else:
                info = os.stat(name, dir_fd=dst, follow_symlinks=False)
                if (info.st_dev, info.st_ino) != (captured.dev, captured.ino):
                    raise HarnessError("skill_identity_changed")
                area = fs.SafeDir(root, dst)
                if expected.mode == "copy":
                    area.remove_tree(name, info)
                else:
                    area.remove_link(name, info)
        except FileExistsError:
            # A collision on capture or return must preserve both entries.
            raise HarnessError("skill_stage_occupied") from None
        os.fsync(dst)
        os.fsync(src)
        if identify(stage) is not None:
            raise HarnessError("skill_stage_occupied")


def _parked(dest: Destination, plan: Pending) -> Path:
    """Where the object is that a transaction holds in private, or would be."""
    work = _work(dest, plan)
    stage = work / plan.stage
    if plan.quarantine:
        root = (work if plan.cross else dest.private) / "quarantine"
        if identify(root / plan.quarantine) is not None:
            if identify(stage) is not None:
                raise HarnessError("skill_stage_occupied")
            return root / plan.quarantine
    return stage


def _keep(dest: Destination, plan: Pending) -> Path | None:
    """Where the parked folder is kept from now on, whole. None where nothing is parked.

    A folder that ever stood in an agent's folder is never deleted: somebody
    may have written in it, or have it open. It stays on its own volume, so it
    stays the very same folder.
    """
    parked = _parked(dest, plan)
    backups = dest.private / "backups"
    if identify(parked) is None:
        # A run can have stopped between the rename below and its record.
        kept = backups / plan.stage
        return kept if not plan.cross and identify(kept) is not None else None
    if plan.cross or parked.parent == backups:
        return parked
    files.ensure_private_dir(backups)
    _sync(dest.private)
    with (
        tree.directory(parked.parent, owned=True) as src,
        tree.directory(backups, owned=True) as dst,
    ):
        swap.move_at(src, parked.name, dst, plan.stage)
    return backups / plan.stage


def _retain(dest: Destination, record: Receipt, plan: Pending) -> Path | None:
    """What an exchange displaced: a folder is kept, a link is only its text and goes."""
    held = _held(dest, plan)
    if held is None:
        return None
    if held != plan.old:
        raise HarnessError("skill_identity_changed")
    if held.mode == "copy":
        return _keep(dest, plan)
    _discard(dest, record, plan, held)
    return None


def _prior(record: Receipt, plan: Pending) -> Receipt | None:
    restore = None
    if plan.previous_pin is not None:
        prior = plan.previous_identity or plan.old
        if prior is None or record.generation < 2:
            raise HarnessError("skill_pending_conflict")
        restore = replace(
            record,
            identity=prior,
            pending=None,
            release_id=plan.previous_pin,
            generation=record.generation - 1,
        )
    return restore


def abort(dest: Destination, record: Receipt) -> Receipt | None:
    """Undo an unpublished intent under the destination lock. Never remove the occupant."""
    plan = record.pending
    if (
        plan is None
        or plan.phase == "returning"
        or identify(dest.path) == record.identity
        or (plan.quarantine is not None and not plan.aborting)
    ):
        raise HarnessError("skill_pending_conflict")
    restore = _prior(record, plan)
    _discard(dest, record, replace(plan, aborting=True), record.identity)
    dest.save(restore)
    return restore


def _own_displaced(
    dest: Destination, record: Receipt, plan: Pending, stage: Path
) -> None:
    """Refuse an exchange that displaced something else than was planned, and put that back.

    A non-cooperating writer can replace the occupant just before exchange.
    Check before reading or cleaning the displaced tree, also during recovery.
    """
    if plan.old is None or plan.quarantine is not None:
        return
    if identify(stage) not in (None, plan.old):
        raise PutBack(revert(dest, record))


def _commit(
    dest: Destination, record: Receipt, plan: Pending, stage: Path
) -> Path | None:
    """The ending of every transaction: what it displaced goes or is kept, then the record is settled."""
    kept = _retain(dest, record, plan)
    _sync(stage.parent)
    _sync(dest.path.parent)
    dest.save(replace(record, pending=None))
    return kept


def finish(dest: Destination, record: Receipt) -> Path | None:
    """End a transaction whose exchange was made and whose object still stands.

    It needs no bundle: what the object holds is judged afterwards, like that
    of any settled placement.
    """
    plan = record.pending
    if plan is None or plan.aborting or identify(dest.path) != record.identity:
        raise HarnessError("skill_pending_conflict")
    stage = _work(dest, plan) / plan.stage
    _own_displaced(dest, record, plan, stage)
    return _commit(dest, record, plan, stage)


def install(
    dest: Destination,
    old: Identity | None,
    previous: Receipt | None,
    manifest: Manifest,
    visit: Visit,
    timer: clock.Clock,
    verify_source: Callable[[], None],
    discovery: set[Path],
    *,
    settle: bool = True,
) -> Path | None:
    """Resume a prepared transaction by identity, including death after the exchange.

    Without ``settle`` it stops once the exchange is made and checked. The
    displaced object stays parked and the receipt stays pending, so `revert` can
    still put it back. A later call with that receipt settles it.
    """
    if previous and previous.pending:
        record = previous
    else:
        record = _prepare(dest, old, manifest.release_id, previous, timer, discovery)
    plan = record.pending
    if plan is None or record.release_id != manifest.release_id:
        raise HarnessError("skill_pending_conflict")
    stage = _work(dest, plan) / plan.stage
    if identify(dest.path) != record.identity:
        if plan.quarantine is not None:
            raise HarnessError("skill_pending_conflict")
        if previous and previous.pending and plan.old is not None:
            _quarantine(dest, plan, record.identity.mode)
        _verify(dest, stage, record, manifest, visit)
        verify_source()
        if identify(dest.path) != plan.old:
            abort(dest, record)
            raise HarnessError("skill_identity_changed")
        if identify(stage) != record.identity:
            raise HarnessError("skill_identity_changed")
        publish(
            stage, dest.path, record.identity.mode, plan.old.mode if plan.old else None
        )
    _own_displaced(dest, record, plan, stage)
    _verify(dest, dest.path, record, manifest, visit)
    return _commit(dest, record, plan, stage) if settle else None


def revert(dest: Destination, record: Receipt) -> Path | None:
    """Take a transaction back from wherever it stopped. Returns where a folder it had placed is kept.

    After the exchange it is the same exchange in the other direction. Nothing
    is made again: the object that returns is the one that was there, so a
    receipt that named it names it again. Where the place is empty the object
    goes back alone, and never over anything.

    What was prepared and never stood in the place is deleted. A folder that
    did is kept, and the record says so before it leaves the place: afterwards
    the two could not be told apart.
    """
    plan = record.pending
    if plan is None or (plan.quarantine is not None and not plan.aborting):
        raise HarnessError("skill_pending_conflict")
    stage = _work(dest, plan) / plan.stage
    occupant, held = identify(dest.path), identify(stage)
    displaced = held if _displaced(record, plan, held) else None
    if not plan.aborting and (displaced or occupant == record.identity):
        if displaced is None or occupant not in (record.identity, None):
            raise HarnessError("skill_identity_changed")
        if record.identity.mode == "copy" and plan.phase != "returning":
            plan = replace(plan, phase="returning")
            record = replace(record, pending=plan)
            dest.save(record)
        if occupant is None:
            try:
                publish(stage, dest.path, displaced.mode, None)
            except FileExistsError:
                raise HarnessError("skill_path_occupied") from None
        else:
            swap.exchange_back(stage, dest.path)
        if identify(dest.path) != displaced or identify(stage) != occupant:
            raise HarnessError("skill_identity_changed")
    if plan.phase != "returning":
        abort(dest, record)
        return None
    kept = _keep(dest, plan)
    dest.save(_prior(record, plan))
    return kept


def kept(dest: Destination, record: Receipt) -> Literal["staged", "displaced", "none"]:
    """What an unfinished transaction holds in private: the object it prepared, what it displaced, or neither."""
    plan = record.pending
    held = _held(dest, plan) if plan is not None else None
    if plan is None or held is None:
        return "none"
    if held == record.identity:
        return "staged"
    return "displaced" if _displaced(record, plan, held) else "none"


def _displaced(record: Receipt, plan: Pending, held: Identity | None) -> bool:
    """True for what an exchange took out of the place, the planned object or another one it met there.

    A transaction that found the place empty displaces nothing. What lies in
    its private folder then never stood in the agent's, and is not touched.
    """
    return plan.old is not None and held is not None and held != record.identity


def give_up(dest: Destination, record: Receipt) -> Path | None:
    """End a transaction whose exchange was made, after something else took its place.

    What is in the place now stays. A displaced folder is kept, and so is
    anything else that the exchange met there.
    """
    plan = record.pending
    if plan is None or plan.aborting or identify(dest.path) == record.identity:
        raise HarnessError("skill_pending_conflict")
    backup = None
    held = _held(dest, plan)
    if held is not None and held == plan.old:
        backup = _retain(dest, record, plan)
    elif _displaced(record, plan, held):
        backup = _keep(dest, plan)
    dest.save(None)
    return backup


def _held(dest: Destination, plan: Pending) -> Identity | None:
    return identify(_parked(dest, plan))


def settle_link(
    dest: Destination, record: Receipt, old: Identity | None, *, write: bool
) -> Receipt | None:
    """Finish a published link or undo its private stage before planning for today's tree."""
    plan = record.pending
    if not plan:
        return record
    if record.identity.mode != "link" or (plan.old and plan.old.mode != "link"):
        raise HarnessError("skill_existing_copy")
    staged = _held(dest, plan)
    if plan.phase == "retiring":
        if staged and staged != record.identity:
            raise HarnessError("skill_identity_changed")
        if staged or plan.quarantine:
            if write:
                _discard(dest, record, plan, record.identity)
                dest.forget()
            return None
        # The interruption preceded capture. The caller rechecks the occupant.
        prior = replace(record, pending=None)
        if write:
            dest.save(prior)
        return prior
    if plan.phase == "creating":
        if staged is None:
            previous = _prior(record, plan)
            if write:
                dest.save(previous)
            return previous
        if replace(staged, ino=0) != record.identity:
            raise HarnessError("skill_identity_changed")
        plan = replace(plan, phase="")
        record = replace(record, identity=staged, pending=plan)
        if write:
            dest.save(record)
    # The displaced link is proof of publication even if the new link was
    # itself moved or deleted before recovery. Never exchange a new occupant.
    published = (staged is not None and staged == plan.old) or (
        plan.quarantine is not None and not plan.aborting
    )
    if old == record.identity or published:
        if plan.aborting:
            raise HarnessError("skill_pending_conflict")
        if staged is not None and staged != plan.old:
            if old != record.identity or not plan.old or plan.quarantine:
                raise HarnessError("skill_identity_changed")
            if write:
                stage = _work(dest, plan) / plan.stage
                swap.exchange_back(stage, dest.path)
                if identify(dest.path) != staged or identify(stage) != record.identity:
                    raise HarnessError("skill_identity_changed")
                abort(dest, record)
            raise HarnessError("skill_path_occupied")
        committed = replace(record, pending=None)
        if write:
            _retain(dest, record, plan)
            if old is not None:
                _sync(dest.path.parent)
            dest.save(committed)
        return committed
    if staged is not None and staged != record.identity:
        raise HarnessError("skill_identity_changed")
    if plan.quarantine and not plan.aborting:
        raise HarnessError("skill_pending_conflict")
    return abort(dest, record) if write else _prior(record, plan)


def retire(
    dest: Destination, record: Receipt, old: Identity | None, discovery: set[Path]
) -> None:
    """Take a recorded link out of discovery before verifying and discarding it."""
    if old is not None:
        if old != record.identity or old.mode != "link":
            raise HarnessError("skill_path_occupied")
        plan = Pending(
            old, secrets.token_hex(16), cross_volume(dest), None, phase="retiring"
        )
        work = _workspace(dest, plan, discovery)
        _quarantine(dest, plan, "link")
        pending = replace(record, checkout=True, pending=plan)
        dest.save(pending)
        with (
            tree.directory(dest.path.parent) as src,
            tree.directory(work, owned=True) as dst,
        ):
            swap.move_at(src, dest.path.name, dst, plan.stage)
            if ownership.identify(work / plan.stage, dir_fd=dst) != old:
                swap.move_at(dst, plan.stage, src, dest.path.name)
                dest.save(record)
                raise HarnessError("skill_path_occupied")
        _discard(dest, pending, plan, old)
    dest.forget()
