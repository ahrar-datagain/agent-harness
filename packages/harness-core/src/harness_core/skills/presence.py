"""Classify once per physical destination and expose evidence per requested scope."""

from collections.abc import Callable, Collection, Sequence
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType
from typing import NamedTuple

from harness_core import files
from harness_core.clock import SYSTEM, Clock
from harness_core.errors import HarnessError

from . import install, manifest, ownership, tree
from .ownership import (
    Destination,
    Identity,
    Receipt,
    external,
    identify,
)
from .ownership import retired as retired_links
from .report import Discovery, Home, Observation, Outcome, Report, Row, State
from .snapshot import Snapshot, Visit


class Status(NamedTuple):
    state: State
    reason: str | None = None


class Change(NamedTuple):
    before: Status
    final: Status
    action: str = "none"
    # Every folder that was taken out of the place and is kept.
    backups: tuple[Path, ...] = ()


def _locations(
    root: Path,
    homes: Sequence[Home],
    state: Path,
    releases: Path | None,
    agents: Collection[Path],
) -> dict[Path, str]:
    if not homes or (releases is not None and root.parent != releases):
        raise HarnessError("skill_locations_invalid")
    if releases is not None:
        try:
            with tree.directory(releases, owned=True):
                pass
        except FileNotFoundError:
            pass  # The manifest loader will report an unavailable installation.
        except OSError, HarnessError:
            raise HarnessError("skill_locations_invalid") from None
    return separate(homes, (releases or root, state), agents)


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
    clock: Clock,
    discovery: set[Path],
    verify: Callable[[], None],
    write: bool,
) -> Change:
    retired = dest.path.name not in spec.skills
    recovering = bool(record and record.pending)
    if record and record.identity.mode != "link":
        raise HarnessError("skill_existing_copy")
    if record and record.pending:
        if write:
            verify()
        record = install.settle_link(dest, record, old, write=write)
    # A working link is sufficient for use. A matching receipt is required
    # for any change, including later moves and retirement.
    if old and (not record or record.identity != old):
        if not retired and not record and old.target == str(dest.source):
            good = Status("ok")
            return Change(good, good)
        raise HarnessError("skill_path_occupied")
    if retired:
        if record and record.identity.target != str(dest.source):
            if not record.checkout or not record.identity.target:
                raise HarnessError("skill_path_occupied")
            # A different branch can have skills this checkout never shipped.
            # Only definite absence permits us to retire its recorded link.
            try:
                Path(record.identity.target).stat()
            except FileNotFoundError:
                pass
            else:
                good = Status("ok")
                return Change(good, good, "kept")
        before = Status("stale_link", "skill_retired")
        if not write:
            return Change(before, before, "would_remove")
        verify()
        if record:
            install.retire(dest, record, old, discovery)
        return Change(before, Status("ok"), "removed")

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
            return Change(before, before, "would_relink")
        if recovering:
            return Change(
                before, Status("unverifiable", "skill_pending"), "would_recover"
            )
        return Change(before, before)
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
        install.install(dest, old, record, spec, visit, clock, verify, discovery)
    action = (
        "relinked"
        if switch
        else "recovered"
        if recovering
        else "restored"
        if old is None
        else "none"
    )
    return Change(before, Status("ok"), action)


def _ended(dest: Destination, record: Receipt, old: Identity | None) -> Path | None:
    """End an interrupted placement by what is there. Returns where a folder it moved is kept.

    Before its exchange it is taken back, and after it, it is finished. Where
    something else took the place since, or nothing is there, it is given up:
    what is there stays, and no record of this placement says otherwise. One
    that was on its way back goes back.
    """
    plan = record.pending
    if plan is not None and not plan.aborting:
        if old == record.identity and plan.phase != "returning":
            return install.finish(dest, record)
        if old not in (record.identity, plan.old) and (
            plan.quarantine is not None or install.kept(dest, record) == "displaced"
        ):
            return install.give_up(dest, record)
    return install.revert(dest, record)


def _process(
    dest: Destination,
    spec: manifest.Manifest,
    issues: dict[str, str | None],
    visit: Visit,
    evidence: dict[str, Receipt],
    previous_pin: str | None,
    earlier: Collection[str],
    clock: Clock,
    discovery: set[Path],
    repair: bool,
    checkout: bool,
) -> Change:
    before = Status("unverifiable")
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
            record = dest.read(evidence)
            old = identify(dest.path)
            issue = issues.get(dest.path.name)

            def verify_source() -> None:
                if any(sources(dest.source.parents[1], spec, visit).values()):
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
                    clock,
                    discovery,
                    verify_source,
                    writable,
                )
            # A directory without a copy receipt is foreign even on a volume
            # without handles. Keep unresolved installs on hold until verified.
            if (
                old
                and old.mode == "copy"
                and old.copy_id is None
                and record
                and (
                    record.identity.mode == "copy"
                    or (
                        record.pending
                        and record.pending.old
                        and record.pending.old.mode == "copy"
                    )
                )
            ):
                raise HarnessError(ownership.identity_unavailable())
            if (
                writable
                and record
                and record.pending
                and (
                    record.release_id in earlier
                    or record.release_id == spec.release_id
                    and (
                        record.pending.aborting
                        or record.pending.phase == "returning"
                        or old not in (record.identity, record.pending.old)
                        or (
                            old != record.identity
                            and _needs_copy(dest, record.identity)
                        )
                        or (
                            old == record.identity
                            and _classify(dest, old, record, spec, issue, visit).state
                            == "drifted"
                        )
                    )
                )
            ):
                # The previous process stopped, and its placement cannot go on
                # as it was begun: for another release, taken back half-way, or
                # with something else or edited files in its place.
                ended = _ended(dest, record, old)
                backups += [ended] if ended else []
                record = dest.read({})
                old = identify(dest.path)
            pending = record is not None and record.pending is not None
            before = _classify(dest, old, record, spec, issue, visit)
            if (
                record
                and record.pending
                and old not in (record.identity, record.pending.old)
            ):
                return Change(before, Status("foreign", "skill_path_occupied"))
            if not writable:
                if (
                    pending
                    or identify(dest.path) != old
                    or dest.read(evidence) != record
                ):
                    raise HarnessError(
                        "skill_pending" if pending else "skill_identity_changed"
                    )
                return Change(before, before)
            if not pending and before.state == "foreign":
                return Change(before, before, backups=tuple(backups))
            if (
                record
                and record.release_id != spec.release_id
                and (
                    pending
                    or (
                        record.release_id != previous_pin
                        and record.release_id not in earlier
                    )
                )
            ):
                raise HarnessError("skill_generation_conflict")

            if before.state == "ok" and not pending:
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
                return Change(before, before, backups=tuple(backups))
            verify_source()
            backup = install.install(
                dest, old, record, spec, visit, clock, verify_source, discovery
            )
            backups += [backup] if backup else []
            if record and record.pending and _needs_copy(dest, record.identity):
                # The prior process already published its link. Finish its
                # exchange checks before converting that exact link under this lock.
                verify_source()
                install.install(
                    dest,
                    record.identity,
                    replace(record, pending=None),
                    spec,
                    visit,
                    clock,
                    verify_source,
                    discovery,
                )
            action = (
                "recovered"
                if pending
                else "backed_up_and_restored"
                if backup
                else "restored"
            )
            return Change(before, Status("ok"), action, tuple(backups))
    except (OSError, HarnessError) as failure:
        code = failure.code if isinstance(failure, HarnessError) else "skill_io_error"
        state: State = "foreign" if code == "skill_path_occupied" else "unverifiable"
        if isinstance(failure, install.PutBack) and failure.kept is not None:
            backups.append(failure.kept)
        return Change(before, Status(state, code), "failed", tuple(backups))


def _observations(
    pin: str, final: Status, listing: Outcome
) -> MappingProxyType[str, Observation]:
    present: Outcome = (
        "ok"
        if final.state == "ok"
        else "degraded"
        if final.state == "unverifiable"
        else "failed"
    )
    return MappingProxyType(
        {
            "files_present": Observation(pin, present),
            "skill_discovered": Observation(pin, listing),
            "entry_read": Observation(pin, "unmeasured"),
            "behavior_exercised": Observation(pin, "unmeasured"),
            "transport_enforced": Observation(pin, "unmeasured"),
        }
    )


def check(
    release_root: Path,
    homes: Sequence[Home],
    *,
    pin: str,
    state_dir: Path,
    releases_root: Path | None = None,
    ownership: Path | None = None,
    previous_pin: str | None = None,
    earlier: Collection[str] = (),
    discoveries: Sequence[Discovery] = (),
    snapshot: Snapshot | None = None,
    repair: bool = False,
    checkout: bool = False,
    agents: Collection[Path] = (),
    places: Collection[Path] | None = None,
    clock: Clock = SYSTEM,
) -> Report:
    """Check all shipped names, using only the supplied release and caller's pin.

    ``earlier`` names the releases a record may be of. What such a record
    proves follows to this release, whatever the records beside it name, and a
    placement that was interrupted for one of them is ended first.
    ``previous_pin`` names one such release and ends nothing.

    Homes are actual discovery directories. ``agents`` names the others: every
    folder an agent reads skills from, whether this run looks there or not.
    Nothing is staged or kept in one of them. ``places`` names the only places
    that a repair may write in, and None means all. Discovery inputs belong to this
    caller's current run. An omitted or uncalibrated snapshot costs a cold read.
    Repair always verifies the entire source with fresh hashes.
    """
    if checkout and (
        releases_root is not None
        or ownership is not None
        or previous_pin is not None
        or any(home.mode != "link" for home in homes)
    ):
        raise HarnessError("skill_locations_invalid")
    root = release_root.absolute()
    state = state_dir.absolute()
    if state != state_dir.resolve():
        raise HarnessError("skill_locations_invalid")
    releases = releases_root.absolute() if releases_root is not None else None
    modes = _locations(root, homes, state, releases, agents)
    try:
        spec = manifest.load(root, pin)
    except HarnessError:
        return Report(None, (), 0, "unverifiable")
    evidence = external(ownership)
    visit = Visit(None if repair else snapshot, clock, checkout=checkout)
    issues = sources(root, spec, visit)
    listing: dict[tuple[Home, str], Outcome] = {}
    for probe in discoveries:
        if probe.release_id == pin:
            key = probe.home, probe.skill
            outcome: Outcome = (
                "ok"
                if probe.listed is True
                else "failed"
                if probe.listed is False
                else "degraded"
            )
            listing[key] = (
                outcome if listing.get(key, outcome) == outcome else "degraded"
            )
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
                releases,
                modes[folder],
                checkout,
            )
            if dest.path not in changes:
                changes[dest.path] = _process(
                    dest,
                    spec,
                    issues,
                    visit,
                    evidence,
                    previous_pin,
                    earlier,
                    clock,
                    discovery,
                    repair and (places is None or dest.path in places),
                    checkout,
                )
            change = changes[dest.path]
            # A successful retirement confirms absence, not readiness.
            observed = (
                Status("missing")
                if change.action == "removed"
                else Status("unverifiable")
                if change.action == "kept"
                else change.final
            )
            observations = _observations(
                pin, observed, listing.get((home, name), "unmeasured")
            )
            rows.append(
                Row(
                    i,
                    j,
                    change.before.state,
                    change.before.reason,
                    change.final.state,
                    change.action,
                    change.final.reason,
                    observations,
                    change.backups,
                    dest.key
                    if change.final.reason
                    in ("skill_receipt_invalid", "skill_receipt_folder_invalid")
                    else None,
                )
            )
    issue = "skill_source_invalid" if any(issues.values()) else None
    return Report(pin, tuple(rows), visit.hashed_files, issue, names)


def repair(
    release_root: Path,
    homes: Sequence[Home],
    *,
    pin: str,
    state_dir: Path,
    releases_root: Path | None = None,
    ownership: Path | None = None,
    previous_pin: str | None = None,
    discoveries: Sequence[Discovery] = (),
    clock: Clock = SYSTEM,
) -> Report:
    return check(
        release_root,
        homes,
        pin=pin,
        state_dir=state_dir,
        releases_root=releases_root,
        ownership=ownership,
        previous_pin=previous_pin,
        discoveries=discoveries,
        repair=True,
        clock=clock,
    )
