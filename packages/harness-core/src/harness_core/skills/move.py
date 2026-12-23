"""Give the place of a skill that comes from elsewhere to the installed release.

It is an ordinary installation (`placing`): one exchange, and what stood there is
kept and listed. Afterwards nothing is open, to be closed or to be gone on with.
The way back is in the list of kept objects, for as long as a person keeps it.

Only what a receipt names is moved. A copy's receipt proves the very folder. A
link's receipt holds its text, owner and inode number, which an equal link made
later can have too, so a link is moved only when the run says that such links
are the harness's own (``accept_links``). Everything else is reported and left.
A placement keeps its kind: a link stays a link and a copy stays a copy,
whatever kind the listed home asks for. The checkout's receipt stays as it is: it
names the kept object, and says so again if that comes back.

What no receipt names is somebody's own, and a person decides about it: with
``take``, for one named skill in one named home. It is the same exchange, and the
placement gets the kind its agent needs.

Where things are and where links lead is read from the listing alone
(`placements.inventory`): the move acts in the folders the listing proved, and
what a run did is what the listing after it shows.
"""

import os
from collections.abc import Callable, Collection, Generator, Sequence
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from harness_core import files
from harness_core.clock import SYSTEM, Clock
from harness_core.errors import HarnessError

from . import bundle, ownership, placements, placing, presence, swap, tree
from .ownership import Destination, Identity, identify
from .placements import EQUAL, Placement, standing
from .report import Home
from .snapshot import Visit

LOCK = "move.lock"
# How long a run waits for another move or repair before it gives up, having changed nothing.
LOCK_WAIT_S = 5.0

type Action = Literal["moved", "would_move", "refused", "failed"]


@dataclass(frozen=True)
class Step:
    """What happened to one placement. ``row`` is what the listing before the run saw there."""

    row: Placement
    action: Action
    reason: str | None = None
    # A person's word stood in for a receipt.
    taken: bool = False
    # Where what stood there is kept now.
    kept: Path | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "home": self.row.home,
            "skill": self.row.skill,
            "action": self.action,
            "reason": self.reason,
            "taken": self.taken,
            "bundle": self.row.match,
            "bundle_reason": self.row.reason,
        }


@dataclass(frozen=True)
class Outcome:
    steps: tuple[Step, ...]
    # The release that was installed when the run was alone.
    reference: bundle.Reference
    # Homes in which nothing could be looked at, with the reason. None for one that is not there.
    unread: tuple[tuple[int, str | None], ...] = ()

    @property
    def ok(self) -> bool:
        return not self.unread and not any(
            step.action in ("refused", "failed") for step in self.steps
        )


@contextmanager
def lock(release_state: Path) -> Generator[None]:
    """One move at a time, and no repair of release placements while one runs.

    A read takes nothing, and no hook does.
    """
    files.ensure_private_dir(release_state)
    with files.exclusive_lock(release_state / LOCK, timeout_s=LOCK_WAIT_S):
        yield


@contextmanager
def door(
    release_state: Path, installed: Callable[[], bundle.Reference], *, write: bool
) -> Generator[bundle.Reference]:
    """The one way in for whoever writes in an agent's folder on a machine with a release.

    First the lock, then which release is installed, then the records, which
    the caller reads inside, and only then a decision. A run that waited for
    the lock would else put back the release it had seen before. Who only
    reads takes no lock.
    """
    if not write:
        yield installed()
        return
    with lock(release_state):
        yield installed()


@contextmanager
def _held(old: Destination, new: Destination) -> Generator[None]:
    """Both destination locks. An older build repairs under the first, a current one under the second."""
    with ExitStack() as stack:
        with ownership.receipt_folder(old.private) as fd:
            recorded = fd is not None
        if recorded:
            stack.enter_context(files.exclusive_lock(old.private / "install.lock"))
        with ownership.receipt_folder(new.private):
            files.ensure_private_dir(new.private, base=new.state)
        stack.enter_context(files.exclusive_lock(new.private / "install.lock"))
        yield


class _Run:
    def __init__(
        self,
        state: Path,
        records: Path,
        store: bundle.Store,
        reference: bundle.Reference,
        discovery: set[Path],
        clock: Clock,
        *,
        accept_links: bool,
        take: str | None,
        write: bool,
    ) -> None:
        if reference.manifest is None or reference.release_id is None:
            raise HarnessError(reference.reason or "skill_source_invalid")
        self.state = state
        self.records = records
        self.spec = reference.manifest
        self.root = store.root(reference.release_id)
        self.discovery = discovery
        self.clock = clock
        self.accept_links = accept_links
        # The kind a taken placement gets: the one its agent needs. None where nothing is taken.
        self.take = take
        self.write = write
        self.visit = Visit(clock=clock)
        self.sealed = self.seal()

    def seal(self) -> tuple[int, ...]:
        """Which file the bundle's manifest is, looked at in a folder reached without a link."""
        with tree.directory(self.root / "skills", owned=True) as fd:
            return tree.key(os.stat("manifest.json", dir_fd=fd, follow_symlinks=False))

    def still(self) -> None:
        """Before an exchange: the proven manifest is still the very file it was.

        The bundle was proven in full before this run, and each transaction
        checks its own skill's files by digest against that proof. This adds
        only that the manifest was not replaced meanwhile: one look at the
        file, whatever the number of skills in the release.
        """
        try:
            same = self.seal() == self.sealed
        except OSError, HarnessError:
            same = False
        if not same:
            raise HarnessError("skill_source_changed")

    def refuses(
        self,
        path: Path,
        obj: Identity,
        writer: placements.Writer,
        record: placements.Record,
    ) -> str | None:
        """Why this placement stays as it is, or None."""
        if writer == "nobody":
            return "skill_receipt_invalid"
        if path.name not in self.spec.skills:
            # Said before anything about its record: no option could move it.
            return "skill_not_shipped"
        if writer == "move" and not (
            record == "current" or self.accept_links or self.take
        ):
            return "skill_move_link"
        if obj.mode not in ("link", "copy"):
            return "skill_take_type"
        if obj.owner_uid not in (0, os.geteuid()):
            return "skill_take_owner"
        if swap.closed(path):
            return "skill_folder_closed"
        return "skill_move_unproven" if writer == "person" and not self.take else None

    def one(self, row: Placement, path: Path) -> Step | None:
        """One placement, decided from what is there now, under its locks if it may be changed."""
        old = Destination(path, self.state, path, None, "link")
        new = Destination(path, self.records, path, None, "link")
        with _held(old, new) if self.write else nullcontext():
            held = new.read({})
            if held is not None and held.pending is not None:
                if not self.write:
                    return Step(row, "refused", "skill_pending")
                placing.settle(new, held, self.clock)
                held = new.read({})
            obj = identify(path)
            record = standing(old.read({}), None, obj)
            writer = placements.whose(
                obj is not None, record, standing(held, None, obj)
            )
            if obj is None or writer == "repair":
                return None
            taken = writer == "person"
            why = self.refuses(path, obj, writer, record)
            if why is not None:
                return Step(row, "refused", why)
            if not self.write:
                return Step(row, "would_move", taken=taken)
            mode = self.take if taken and self.take else obj.mode
            # A release receipt that is there names an object that is gone, and says nothing about this one.
            kept = placing.place(
                replace(new, mode=mode, source=self.root / "skills" / path.name),
                obj,
                None,
                self.spec,
                self.visit,
                self.clock,
                self.still,
                self.discovery,
                "take" if taken else "move",
            )
            return Step(row, "moved", taken=taken, kept=kept)


def _shows(row: Placement | None, pin: str) -> bool:
    """True if the listing after a run shows the release's skill in the place, and its record."""
    return (
        row is not None
        and row.match == "match"
        and row.release_record in EQUAL
        and row.release_receipt is not None
        and row.release_receipt.release_id == pin
    )


def run(
    homes: Sequence[Home],
    *,
    state_dir: Path,
    release_state_dir: Path,
    store: bundle.Store,
    installed: Callable[[], bundle.Reference],
    names: Collection[str] | None = None,
    accept_links: bool = False,
    take: bool = False,
    write: bool = True,
    agents: Collection[Path] = (),
    clock: Clock = SYSTEM,
) -> Outcome:
    """Move every selected placement in the given homes to the installed release.

    ``installed`` says which release is installed. It is asked once the run is
    alone, through the `door`. Each placement is one installation under its own
    locks, so a run that stops anywhere leaves every placement whole, and typing
    the same again does the rest. Without ``write`` nothing is locked, created or
    changed.

    ``take`` is for one named skill in one home, and for nothing wider.
    ``agents`` names every folder an agent reads skills from, chosen or not:
    nothing is staged or kept in one of them.
    """
    if take and (len(homes) != 1 or names is None or len(names) != 1):
        raise HarnessError("skill_take_unchosen")
    state, records = state_dir.absolute(), release_state_dir.absolute()
    presence.separate(homes, (store.releases, state, records), agents)
    for folder in (state, records):
        # Before anything is made there: the writers' rule, that no link leads to the records.
        try:
            linked = placements.records_linked(folder)
        except OSError:
            raise HarnessError("skill_io_error") from None
        if linked:
            raise HarnessError("skill_records_linked")

    steps: list[Step] = []
    with door(records, installed, write=write) as reference:
        if reference.manifest is not None and write:
            reference = bundle.closed(reference)

        def listed() -> placements.Inventory:
            return placements.inventory(
                homes,
                state_dir=state,
                release_state_dir=records,
                store=store,
                reference=reference,
            )

        seen = listed()
        if seen.records_reason or seen.release_records_reason:
            # Without every record nobody can say what is the harness's own.
            raise HarnessError("skill_records_unreadable")
        folders = {
            index: view.folder
            for index, view in enumerate(seen.homes)
            if view.folder is not None
        }
        unread = tuple(
            (index, view.reason)
            for index, view in enumerate(seen.homes)
            if view.folder is None
        )
        work = _Run(
            state,
            records,
            store,
            reference,
            {*folders.values(), *agents},
            clock,
            accept_links=accept_links,
            take=homes[0].mode if take else None,
            write=write,
        )
        for row in seen.placements:
            if names is not None and row.skill not in names:
                continue
            if row.release_reason is not None or row.writer == "nobody":
                # Whose it is cannot be told. Nothing is assumed.
                step = Step(row, "refused", row.release_reason or row.record_reason)
                steps.append(step)
                continue
            if row.writer == "repair" and row.release_record != "pending":
                continue
            try:
                step = work.one(row, folders[row.home] / row.skill)
            except (OSError, HarnessError) as failure:
                step = Step(
                    row,
                    "failed",
                    failure.code
                    if isinstance(failure, HarnessError)
                    else "skill_io_error",
                    kept=failure.kept
                    if isinstance(failure, placing.Unexpected)
                    else None,
                )
            if step is not None:
                steps.append(step)
        if any(step.action == "moved" for step in steps):
            after = {(row.home, row.skill): row for row in listed().placements}
            steps = [
                replace(step, action="failed", reason="skill_move_unverified")
                if step.action == "moved"
                and not _shows(
                    after.get((step.row.home, step.row.skill)), work.spec.release_id
                )
                else step
                for step in steps
            ]
    return Outcome(tuple(steps), reference, unread)
