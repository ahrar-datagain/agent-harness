"""Classify once per physical destination and expose evidence per requested scope."""

from collections.abc import Callable, Collection, Sequence
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from typing import NamedTuple

from harness_core import files
from harness_core.clock import SYSTEM, Clock
from harness_core.errors import HarnessError

from . import install, manifest, ownership, placing, tree
from .ownership import (
    Destination,
    Identity,
    Receipt,
    identify,
)
from .ownership import retired as retired_links
from .report import Home, Report, Row, State
from .snapshot import Snapshot, Visit


class Status(NamedTuple):
    state: State
    reason: str | None = None


class Change(NamedTuple):
    final: Status
    action: str = "none"
    backups: tuple[Path, ...] = ()
    """Each folder that was taken out of the place and is kept."""


def separate(
    homes: Sequence[Home], protected: Sequence[Path], agents: Collection[Path] = ()
) -> dict[Path, str]:
    """Each home's folder with its kind.

    No home may be, hold or lie inside another home or a protected folder. Nor
    may a protected folder and one of ``agents``, where a skill that is kept
    would be one that an agent reads.
    """
    for folder in (folder.resolve() for folder in protected):
        if any(folder.is_relative_to(a) or a.is_relative_to(folder) for a in agents):
            raise HarnessError("skill_state_exposed")
    modes: dict[Path, str] = {}
    for home in homes:
        folder = home.skills_dir.resolve()
        if (
            home.mode not in ("copy", "link")
            or not home.provider
            or modes.setdefault(folder, home.mode) != home.mode
        ):
            raise HarnessError("skill_locations_invalid")
    locations = {*protected, *modes}
    if len(locations) != len(modes) + len(protected) or any(
        parent in locations for path in locations for parent in path.parents
    ):
        raise HarnessError("skill_locations_invalid")
    return modes


def sources(root: Path, spec: manifest.Manifest, visit: Visit) -> dict[str, str | None]:
    issues = {
        name: visit.compare(root / "skills" / name, spec.release_id, rows)
        for name, rows in spec.skills.items()
    }
    try:
        if (
            manifest.folders(root, checkout=visit.checkout) != tuple(spec.skills)
            or manifest.load(root, spec.release_id) != spec
        ):
            raise HarnessError("skill_source_changed")
    except OSError, HarnessError:
        return dict.fromkeys(spec.skills, "skill_source_changed")
    return issues


def _needs_copy(dest: Destination, obj: Identity) -> bool:
    return dest.mode == "copy" and obj.mode == "link"


def _classify(
    dest: Destination,
    obj: Identity | None,
    record: Receipt | None,
    spec: manifest.Manifest,
    issue: str | None,
    visit: Visit,
) -> Status:
    if obj is None:
        return Status("missing", "skill_missing")
    if not dest.managed(obj, record):
        return Status("foreign", "skill_path_occupied")
    if obj.target is not None:
        if obj.target != str(dest.source):
            try:
                with tree.directory(Path(obj.target), owned=True):
                    return Status("stale_link", "skill_prior_release")
            except FileNotFoundError:
                return Status("broken_link", "skill_target_missing")
        if issue:
            try:
                dest.source.lstat()
            except FileNotFoundError:
                return Status("broken_link", "skill_target_missing")
            return Status("incomplete", issue)
        if _needs_copy(dest, obj):
            return Status("layout_mismatch", "skill_copy_required")
        return Status("ok")
    mismatch = visit.compare(dest.path, spec.release_id, spec.skills[dest.path.name])
    return Status("drifted", mismatch) if mismatch else Status("ok")


def _checkout_link(
    dest: Destination,
    spec: manifest.Manifest,
    record: Receipt | None,
    old: Identity | None,
    visit: Visit,
    discovery: set[Path],
    verify: Callable[[], None],
    write: bool,
) -> Change:
    """A link that works is enough for use, and only one with its own receipt is ever changed. A skill that this checkout doesn't have can be of another branch, so its link goes only if nothing is there."""
    retired = dest.path.name not in spec.skills
    recovering = bool(record and record.pending)
    if record and record.identity.mode != "link":
        raise HarnessError("skill_existing_copy")
    if record and record.pending:
        if write:
            verify()
        record = install.settle_link(dest, record, old, write=write)
    if old and (not record or record.identity != old):
        if not retired and not record and old.target == str(dest.source):
            return Change(Status("ok"))
        raise HarnessError("skill_path_occupied")
    if retired:
        if record and record.identity.target != str(dest.source):
            if not record.checkout or not record.identity.target:
                raise HarnessError("skill_path_occupied")
            try:
                Path(record.identity.target).stat()
            except FileNotFoundError:
                pass
            else:
                return Change(Status("ok"), "kept")
        if not write:
            return Change(Status("stale_link", "skill_retired"), "would_remove")
        verify()
        if record:
            install.retire(dest, record, old, discovery)
        return Change(Status("ok"), "removed")

    switch = bool(record and record.identity.target != str(dest.source))
    before = (
        Status("missing", "skill_missing")
        if old is None
        else Status("stale_link", "skill_prior_release")
        if switch
        else Status("ok")
    )
    if not write:
        if switch:
            return Change(before, "would_relink")
        if recovering:
            return Change(Status("unverifiable", "skill_pending"), "would_recover")
        return Change(before)
    if before.state == "ok":
        if record and (record.release_id != spec.release_id or not record.checkout):
            verify()
            dest.save(
                replace(
                    record,
                    release_id=spec.release_id,
                    generation=record.generation + 1,
                    checkout=True,
                )
            )
    else:
        verify()
        install.install(dest, old, record, spec, visit, verify, discovery)
    action = (
        "relinked"
        if switch
        else "recovered"
        if recovering
        else "restored"
        if old is None
        else "none"
    )
    return Change(Status("ok"), action)


# On a volume without handles a copy of ours can't be told from another folder, so it waits.
def _uncertain(old: Identity | None, record: Receipt | None) -> bool:
    nameless = old is not None and old.mode == "copy" and old.copy_id is None
    return nameless and record is not None and record.identity.mode == "copy"


def _process(
    dest: Destination,
    spec: manifest.Manifest,
    issues: dict[str, str | None],
    visit: Visit,
    previous_pin: str | None,
    earlier: Collection[str],
    clock: Clock,
    discovery: set[Path],
    repair: bool,
    checkout: bool,
    seal: manifest.Seal | None,
) -> Change:
    backups: list[Path] = []
    try:
        writable = repair and not any(issues.values())
        if writable:
            with ownership.receipt_folder(dest.private):
                files.ensure_private_dir(dest.private, base=dest.state)
        lock = (
            files.exclusive_lock(dest.private / "install.lock")
            if writable
            else nullcontext()
        )
        with lock:
            record = dest.read()
            old = identify(dest.path)
            issue = issues.get(dest.path.name)

            def verify_source() -> None:
                if seal is not None:
                    seal.still()
                elif any(sources(dest.source.parents[1], spec, visit).values()):
                    raise HarnessError("skill_source_changed")

            if checkout:
                if any(issues.values()):
                    raise HarnessError("skill_source_changed")
                return _checkout_link(
                    dest,
                    spec,
                    record,
                    old,
                    visit,
                    discovery,
                    verify_source,
                    writable,
                )
            if _uncertain(old, record):
                raise HarnessError(ownership.identity_unavailable())
            recovered = writable and record is not None and record.pending is not None
            if recovered and record and record.pending and record.pending.phase == "retiring":  # fmt: skip
                if left := install.settle_link(dest, record, old, write=True):
                    dest.save(replace(left, checkout=False))
                record, old = dest.read(), identify(dest.path)
            elif recovered and record is not None:
                ended = placing.settle(dest, record, clock)
                if ended.kept is not None and not ended.kept.is_symlink():
                    backups.append(ended.kept)
                record = dest.read()
                old = identify(dest.path)
            pending = record is not None and record.pending is not None
            before = _classify(dest, old, record, spec, issue, visit)
            if (
                record
                and record.pending
                and old not in (record.identity, record.pending.old)
            ):
                return Change(Status("foreign", "skill_path_occupied"))
            if not writable:
                if pending or identify(dest.path) != old or dest.read() != record:
                    raise HarnessError(
                        "skill_pending" if pending else "skill_identity_changed"
                    )
                return Change(before)
            if before.state == "foreign":
                return Change(before, backups=tuple(backups))
            if (
                record
                and record.release_id != spec.release_id
                and record.release_id != previous_pin
                and record.release_id not in earlier
            ):
                raise HarnessError("skill_generation_conflict")

            if before.state == "ok":
                if (
                    record
                    and old == record.identity
                    and record.release_id != spec.release_id
                ):
                    verify_source()
                    dest.save(
                        replace(
                            record,
                            release_id=spec.release_id,
                            generation=record.generation + 1,
                        )
                    )
                action = "recovered" if recovered else "none"
                return Change(before, action, tuple(backups))
            verify_source()
            place = placing.place(
                dest,
                old,
                record,
                spec,
                visit,
                clock,
                verify_source,
                discovery,
            )
            backup = place if old is not None and old.mode == "copy" else None
            backups += [backup] if backup else []
            action = (
                "recovered"
                if recovered
                else "backed_up_and_restored"
                if backup
                else "restored"
            )
            return Change(Status("ok"), action, tuple(backups))
    except (OSError, HarnessError) as failure:
        code = failure.code if isinstance(failure, HarnessError) else "skill_io_error"
        state: State = "foreign" if code == "skill_path_occupied" else "unverifiable"
        if isinstance(failure, placing.Unexpected):
            backups.append(failure.kept)
        return Change(Status(state, code), "failed", tuple(backups))


def check(
    release_root: Path,
    homes: Sequence[Home],
    *,
    pin: str,
    state_dir: Path,
    previous_pin: str | None = None,
    earlier: Collection[str] = (),
    snapshot: Snapshot | None = None,
    repair: bool = False,
    checkout: bool = False,
    agents: Collection[Path] = (),
    places: Collection[Path] | None = None,
    clock: Clock = SYSTEM,
) -> Report:
    if (
        not homes
        or checkout
        and (previous_pin is not None or any(home.mode != "link" for home in homes))
    ):
        raise HarnessError("skill_locations_invalid")
    root = release_root.absolute()
    state = state_dir.absolute()
    if state != state_dir.resolve():
        raise HarnessError("skill_locations_invalid")
    modes = separate(homes, (root, state), agents)
    try:
        spec = manifest.load(root, pin)
        seal = manifest.Seal(root) if repair and not checkout else None
    except OSError, HarnessError:
        return Report((), "unverifiable")
    visit = Visit(None if repair else snapshot, clock, checkout=checkout)
    issues = sources(root, spec, visit)
    rows: list[Row] = []
    changes: dict[Path, Change] = {}
    discovery = {*modes, *agents}
    retired: dict[Path, set[str]] = (
        retired_links(state, root, set(modes), spec.skills) if checkout else {}
    )
    names = (
        *spec.skills,
        *sorted({name for group in retired.values() for name in group}),
    )
    for i, home in enumerate(homes):
        folder = home.skills_dir.resolve()
        for j, name in enumerate(names):
            if name not in spec.skills and name not in retired.get(folder, ()):
                continue
            dest = Destination(
                folder / name,
                state,
                root / "skills" / name,
                None,
                modes[folder],
                checkout,
            )
            if dest.path not in changes:
                changes[dest.path] = _process(
                    dest,
                    spec,
                    issues,
                    visit,
                    previous_pin,
                    earlier,
                    clock,
                    discovery,
                    repair and (places is None or dest.path in places),
                    checkout,
                    seal,
                )
            change = changes[dest.path]
            rows.append(
                Row(
                    i,
                    j,
                    change.final.state,
                    change.action,
                    change.final.reason,
                    change.backups,
                    dest.key
                    if change.final.reason
                    in ("skill_receipt_invalid", "skill_receipt_folder_invalid")
                    else None,
                )
            )
    issue = "skill_source_invalid" if any(issues.values()) else None
    return Report(tuple(rows), issue, names)
