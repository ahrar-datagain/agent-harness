"""Links from a checkout: placed, replaced and retired under the destination's lock, and recovered after a stop.

What comes from a release, and every copy, goes through `placing` instead, where
what it replaces is kept. A link from a checkout is only its text, and one that
is replaced goes. The steps the two share are here, and so is the end of a link
whose skill no release has any more.
"""

import os
import secrets
import stat
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from harness_core import files, fs
from harness_core.errors import HarnessError

from . import kept, ownership, swap, tree
from .manifest import Manifest
from .ownership import Destination, Identity, Pending, Receipt, identify
from .snapshot import Visit
from .swap import publish


def _sync(path: Path) -> None:
    with tree.directory(path) as fd:
        os.fsync(fd)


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
    return kept.area(dest, cross=True) if pending.cross else dest.private / "staging"


def _quarantine(dest: Destination, plan: Pending) -> Path:
    """Prove exclusive moves for abort and for retiring the previous entry."""
    work = _work(dest, plan)
    if not swap.supported(work, "link", None):
        raise HarnessError("skill_quarantine_unsupported")
    root = files.ensure_private_dir(
        (work if plan.cross else dest.private) / "quarantine"
    )
    if root.stat().st_dev != work.stat().st_dev:
        raise HarnessError("skill_stage_unavailable")
    _sync(root.parent)
    return root


def workspace(dest: Destination, work: Path, discovery: set[Path]) -> Path:
    """The private folder an exchange works in, on the placement's own volume and where no agent reads."""
    if work.is_relative_to(dest.private):
        return files.ensure_private_dir(work)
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
    return work


def _prepare(
    dest: Destination,
    old: Identity | None,
    pin: str,
    previous: Receipt | None,
    discovery: set[Path],
) -> Receipt:
    dest.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with tree.directory(dest.path.parent):
        pass
    generation = 1 if previous is None else previous.generation + 1
    pending = Pending(
        old,
        secrets.token_hex(16),
        cross_volume(dest),
        previous.release_id if previous else None,
        previous.identity if previous and previous.identity != old else None,
    )
    work = workspace(dest, _work(dest, pending), discovery)
    swap.require_supported(work, "link", "link" if old else None)
    if old is not None:
        _quarantine(dest, pending)
    stage = work / pending.stage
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
        stage.symlink_to(dest.source)
    except FileExistsError:
        dest.save(previous)
        raise HarnessError("skill_stage_occupied") from None
    identity = identify(stage)
    if identity is None:
        raise HarnessError("skill_stage_missing")
    if identity.mode != "link" or identity.target != str(dest.source):
        raise HarnessError("skill_identity_changed")
    record = Receipt(dest.key, dest.path.name, identity, pin, generation, pending, True)
    try:
        _sync(work)
    except BaseException:
        abort(dest, record)
        raise
    dest.save(record)
    return record


def verify(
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
    """Capture exclusively before cleanup. Never delete using the shared stage name."""
    work = _work(dest, plan)
    stage = work / plan.stage
    root = _quarantine(dest, plan)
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
                fs.SafeDir(root, dst).remove_link(name, info)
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


def _retain(dest: Destination, record: Receipt, plan: Pending) -> None:
    """Discard the link that an exchange displaced. It is only its text."""
    held = _held(dest, plan)
    if held is not None:
        if held != plan.old:
            raise HarnessError("skill_identity_changed")
        _discard(dest, record, plan, held)


def prior_receipt(record: Receipt, plan: Pending) -> Receipt | None:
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
        or identify(dest.path) == record.identity
        or (plan.quarantine is not None and not plan.aborting)
    ):
        raise HarnessError("skill_pending_conflict")
    restore = prior_receipt(record, plan)
    _discard(dest, record, replace(plan, aborting=True), record.identity)
    dest.save(restore)
    return restore


def _own_displaced(
    dest: Destination, record: Receipt, plan: Pending, stage: Path
) -> None:
    """Refuse an exchange that displaced something else than was planned, and put that back.

    A non-cooperating writer can replace the occupant just before exchange.
    Check before cleaning up what was displaced, also during recovery.
    """
    held = identify(stage)
    if plan.old is None or plan.quarantine is not None or held in (None, plan.old):
        return
    swap.exchange_back(stage, dest.path)
    if identify(dest.path) != held or identify(stage) != record.identity:
        raise HarnessError("skill_identity_changed")
    abort(dest, record)
    raise HarnessError("skill_path_occupied")


def install(
    dest: Destination,
    old: Identity | None,
    previous: Receipt | None,
    manifest: Manifest,
    visit: Visit,
    verify_source: Callable[[], None],
    discovery: set[Path],
) -> None:
    """Place a link into the checkout, in the place of the recorded link ``old`` or where nothing stands."""
    record = _prepare(dest, old, manifest.release_id, previous, discovery)
    plan = record.pending
    if plan is None:
        raise HarnessError("skill_pending_conflict")
    stage = _work(dest, plan) / plan.stage
    verify(dest, stage, record, manifest, visit)
    verify_source()
    if identify(dest.path) != plan.old:
        abort(dest, record)
        raise HarnessError("skill_identity_changed")
    if identify(stage) != record.identity:
        raise HarnessError("skill_identity_changed")
    publish(stage, dest.path, "link", "link" if plan.old else None)
    _own_displaced(dest, record, plan, stage)
    verify(dest, dest.path, record, manifest, visit)
    _retain(dest, record, plan)
    _sync(stage.parent)
    _sync(dest.path.parent)
    dest.save(replace(record, pending=None))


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
            previous = prior_receipt(record, plan)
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
                _own_displaced(dest, record, plan, _work(dest, plan) / plan.stage)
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
    return abort(dest, record) if write else prior_receipt(record, plan)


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
        work = workspace(dest, _work(dest, plan), discovery)
        _quarantine(dest, plan)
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


def withdraw(dest: Destination, discovery: set[Path]) -> bool:
    """Take away a link into one of our own releases whose skill the installed one no longer has. False if by now something else
    stands there, or a copy: that stays."""
    with files.exclusive_lock(dest.private / "install.lock"):
        record, old = dest.read({}), identify(dest.path)
        if record and record.pending and record.pending.phase == "retiring":
            record = settle_link(dest, record, old, write=True)
        if record is None or old is None:
            return old is None
        if record.pending or old != record.identity:
            return False
        if not (old.target and dest.approved_link(old.target)):
            return False
        retire(dest, record, old, discovery)
    return True
