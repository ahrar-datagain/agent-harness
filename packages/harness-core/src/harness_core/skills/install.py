"""Recoverable single-rename publication under the destination's U5 lock."""

import os
import secrets
import shutil
import stat
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from harness_core import clock, files
from harness_core.errors import HarnessError

from . import ownership, swap, tree
from .manifest import Manifest
from .ownership import Destination, Identity, Pending, Receipt, identify
from .snapshot import Visit
from .swap import publish


def _sync(path: Path) -> None:
    with tree.directory(path) as fd:
        os.fsync(fd)


def _copy(source: Path, destination: Path, *, preserve_links: bool = False) -> None:
    """Exclusive root creation. Flush children before restoring the directory mode."""
    destination.mkdir(mode=0o700)
    try:
        for path in source.iterdir():
            target = destination / path.name
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                _copy(path, target, preserve_links=preserve_links)
            elif stat.S_ISREG(info.st_mode):
                files.atomic_write(
                    target, tree.read(path, info), mode=info.st_mode & 0o777
                )
            elif preserve_links and stat.S_ISLNK(info.st_mode):
                target.symlink_to(os.readlink(path))
            else:
                raise HarnessError("skill_tree_type")
        with tree.directory(destination) as fd:
            os.fchmod(fd, source.lstat().st_mode & 0o777)
            os.fsync(fd)
        _sync(destination.parent)
    except BaseException:
        shutil.rmtree(destination)
        raise


def _same_backup(left: Path, right: Path) -> bool:
    """Compare modes, all names, link text and file contents without following links."""
    a, b = left.lstat(), right.lstat()
    if a.st_mode != b.st_mode:
        return False
    if stat.S_ISDIR(a.st_mode):
        names = set(os.listdir(left))
        return names == set(os.listdir(right)) and all(
            _same_backup(left / n, right / n) for n in names
        )
    if stat.S_ISLNK(a.st_mode):
        return os.readlink(left) == os.readlink(right)
    return stat.S_ISREG(a.st_mode) and tree.read(left, a, digest=True) == tree.read(
        right, b, digest=True
    )


def cross_volume(dest: Destination) -> bool:
    return dest.private.stat().st_dev != dest.path.parent.stat().st_dev


def _work(dest: Destination, pending: Pending) -> Path:
    if pending.cross:
        return dest.path.parent.parent / (".harness-" + dest.key)
    if pending.old and pending.old.mode == "copy":
        return dest.private / "backups"
    return dest.private / "staging"


def _prepare(
    dest: Destination,
    old: Identity | None,
    pin: str,
    previous: Receipt | None,
    timer: clock.Clock,
    discovery: set[Path],
) -> Receipt:
    dest.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with tree.directory(dest.path.parent):
        pass
    backup = old is not None and old.mode == "copy"
    name = clock.filename_stamp(clock=timer) if backup else secrets.token_hex(16)
    generation = 1 if previous is None else previous.generation + 1
    pending = Pending(
        old,
        name,
        cross_volume(dest),
        previous.release_id if previous else None,
        previous.identity if previous and previous.identity != old else None,
    )
    work = _work(dest, pending)
    if pending.cross:
        if any(
            work.is_relative_to(folder) or folder.is_relative_to(work)
            for folder in discovery
        ):
            raise HarnessError("skill_stage_unavailable")
        if work.parent.stat().st_dev != dest.path.parent.stat().st_dev:
            raise HarnessError("skill_stage_unavailable")
        work.mkdir(mode=0o700, exist_ok=True)
        with tree.directory(work, owned=True) as fd:
            if os.fstat(fd).st_mode & 0o077:
                raise HarnessError("skill_stage_unavailable")
    else:
        files.ensure_private_dir(work)
    if backup or dest.mode == "copy":
        proven = ownership.stable_identity(work)
        if proven is None:
            raise HarnessError(ownership.identity_unavailable())
        if not proven:
            raise HarnessError("skill_identity_unproven")
        swap.require_supported(work, "copy", "copy")
    swap.require_supported(work, dest.mode, old.mode if old else None)
    stage = work / name
    try:
        if backup and pending.cross:
            target = files.ensure_private_dir(dest.private / "backups") / name
            _copy(dest.path, target, preserve_links=True)
            if not _same_backup(dest.path, target):
                raise HarnessError("skill_backup_conflict")
        if dest.mode == "link":
            stage.symlink_to(dest.source)
        else:
            _copy(dest.source, stage)
    except FileExistsError:
        raise HarnessError("skill_stage_occupied") from None
    _sync(work)
    identity = identify(stage)
    if identity is None:
        raise HarnessError("skill_stage_missing")
    if identity.mode == "copy" and identity.copy_id is None:
        shutil.rmtree(stage)
        raise HarnessError("skill_identity_unsupported")
    record = Receipt(dest.key, dest.path.name, identity, pin, generation, pending)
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


def _retain(dest: Destination, pending: Pending, stage: Path) -> Path | None:
    """On a separate volume the old tree must still equal the durable backup."""
    old = pending.old
    displaced = identify(stage)
    if old and old.mode == "copy":
        backup = dest.private / "backups" / pending.stage
        if not pending.cross:
            if displaced != old:
                raise HarnessError("skill_backup_conflict")
        elif displaced is not None:
            if displaced != old or not _same_backup(stage, backup):
                raise HarnessError("skill_backup_conflict")
            shutil.rmtree(stage)
        elif not backup.is_dir():
            raise HarnessError("skill_backup_conflict")
        return backup
    if displaced is not None:
        if displaced != old or displaced.mode != "link":
            raise HarnessError("skill_identity_changed")
        stage.unlink()
    return None


def abort(dest: Destination, record: Receipt) -> Receipt | None:
    """Undo an unpublished intent under the destination lock. Never remove the occupant."""
    plan = record.pending
    if plan is None or identify(dest.path) == record.identity:
        raise HarnessError("skill_pending_conflict")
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
    stage = _work(dest, plan) / plan.stage
    if not plan.aborting:
        if identify(stage) != record.identity:
            raise HarnessError("skill_identity_changed")
        # A crash after stage removal must resume cleanup, never publication.
        dest.save(replace(record, pending=replace(plan, aborting=True)))
    staged = identify(stage)
    if staged is not None:
        if staged != record.identity:
            raise HarnessError("skill_identity_changed")
        if staged.mode == "copy":
            shutil.rmtree(stage)
        else:
            stage.unlink()
    _sync(stage.parent)
    dest.save(restore)
    return restore


def install(
    dest: Destination,
    old: Identity | None,
    previous: Receipt | None,
    manifest: Manifest,
    visit: Visit,
    timer: clock.Clock,
    verify_source: Callable[[], None],
    discovery: set[Path],
) -> Path | None:
    """Resume a prepared transaction by identity, including death after the exchange."""
    if previous and previous.pending:
        record = previous
    else:
        record = _prepare(dest, old, manifest.release_id, previous, timer, discovery)
    plan = record.pending
    if plan is None or record.release_id != manifest.release_id:
        raise HarnessError("skill_pending_conflict")
    stage = _work(dest, plan) / plan.stage
    if identify(dest.path) != record.identity:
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
    # A non-cooperating writer can replace the occupant just before exchange.
    # Check before reading or cleaning the displaced tree, also during recovery.
    if plan.old is not None:
        displaced = identify(stage)
        if displaced is not None and displaced != plan.old:
            if identify(dest.path) != record.identity:
                raise HarnessError("skill_identity_changed")
            swap.exchange_back(stage, dest.path)
            if identify(dest.path) != displaced or identify(stage) != record.identity:
                raise HarnessError("skill_identity_changed")
            abort(dest, record)
            raise HarnessError("skill_path_occupied")
    _verify(dest, dest.path, record, manifest, visit)
    backup = _retain(dest, plan, stage)
    _sync(stage.parent)
    _sync(dest.path.parent)
    dest.save(replace(record, pending=None))
    return backup
