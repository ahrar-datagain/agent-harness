"""Move a placement from a checkout to the installed release, with an exact way back until it is closed.

The move runs the ordinary placement transaction up to its one exchange and
stops there. The object it displaced stays parked where the transaction put it,
so going back is the same exchange in the other direction and closing is the
transaction's own ending. There is no journal of its own: the receipt in the
release folder and the untouched receipt in the checkout folder say where every
placement stands (`placements.phase`).

Only what a receipt names is moved. A copy's receipt proves the very folder. A
link's receipt holds its text, owner and inode number, which an equal link made
later can have too, so a link is moved only when the run says that such links
are the harness's own (``accept_links``). Everything else is reported and left.
A placement keeps its kind: a link stays a link and a copy stays a copy,
whatever kind the listed home asks for. The move changes where it comes from and
nothing else.

Where things are and where links lead is read from the listing alone
(`placements.inventory`): the move acts in the folders the listing proved, and
what a run did is what the listing after it shows.
"""

import os
from collections.abc import Callable, Collection, Generator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from harness_core import files
from harness_core.clock import SYSTEM, Clock
from harness_core.errors import HarnessError

from . import bundle, install, manifest, ownership, placements, presence, tree
from .ownership import Destination, Identity, Receipt, identify
from .placements import EQUAL, Match, Phase, Placement, Record, standing
from .report import Home
from .snapshot import Visit

LOCK = "move.lock"
# How long a run waits for another move or repair before it gives up, having changed nothing.
LOCK_WAIT_S = 5.0

type Direction = Literal["move", "undo", "close"]
type Action = Literal[
    "moved",
    "recorded",
    "undone",
    # A move whose placement was replaced: its record and what it held in private go, what is there stays.
    "given_up",
    "closed",
    "none",
    "refused",
    "failed",
    "would_move",
    "would_record",
    "would_undo",
    "would_give_up",
    "would_close",
]


@dataclass(frozen=True)
class Step:
    """What happened to one placement. ``before`` is where it stood when the run reached it."""

    home: int
    skill: str
    before: Phase
    action: Action
    reason: str | None = None
    receipt_key: str | None = None
    # How what stood there compared with the installed release, as the listing before the run saw it.
    match: Match | None = None
    match_reason: str | None = None
    # True where ``reason`` is about the receipt of the checkout placement.
    of_checkout: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "home": self.home,
            "skill": self.skill,
            "before": self.before,
            "action": self.action,
            "reason": self.reason,
            "bundle": self.match,
            "bundle_reason": self.match_reason,
        }


@dataclass(frozen=True)
class Outcome:
    direction: Direction
    steps: tuple[Step, ...]
    # The homes as they are after the run, for the count of placements still open.
    after: placements.Inventory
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

    The move holds it for its whole run. A repair takes it around its read and
    its check. A read takes nothing, and no hook does.
    """
    files.ensure_private_dir(release_state)
    with files.exclusive_lock(release_state / LOCK, timeout_s=LOCK_WAIT_S):
        yield


# How the move of a placement that was replaced meanwhile can end. "back": the
# place is empty and what the move displaced returns to it. "drop": it displaced
# nothing yet, or keeps nothing, so its record goes and what is there stays.
# "blocked": what it displaced is kept, and something else stands where that
# belongs. "ending": its close had begun, so only the close can go on.
type Out = Literal["back", "drop", "blocked", "ending"]


@dataclass(frozen=True)
class _Facts:
    """What decides about one placement, read from the listing and again under its locks."""

    now: Phase
    present: bool
    # What the checkout receipt and the release receipt say about the object in the home.
    record: Record
    release_record: Record
    # A stopped move belongs to the release installed now.
    current: bool
    out: Out | None

    @classmethod
    def of(
        cls,
        dest: Destination,
        obj: Identity | None,
        old: Receipt | None,
        new: Receipt | None,
        pin: str | None,
    ) -> _Facts:
        now = placements.phase(obj, old, new)
        return cls(
            now,
            obj is not None,
            standing(old, None, obj),
            standing(new, None, obj),
            new is not None and new.release_id == pin,
            _way_out(dest, obj is not None, new) if now == "conflict" else None,
        )

    @classmethod
    def listed(cls, dest: Destination, row: Placement, pin: str | None) -> _Facts:
        new = row.release_receipt
        present = row.kind != "missing"
        return cls(
            row.move,
            present,
            row.record,
            row.release_record,
            new is not None and new.release_id == pin,
            _way_out(dest, present, new) if row.move == "conflict" else None,
        )


def _way_out(dest: Destination, present: bool, new: Receipt | None) -> Out:
    if new is None or new.pending is None:
        # Only a record was written.
        return "drop"
    if new.pending.quarantine is not None:
        return "ending"
    if install.kept(dest, new) != "displaced":
        return "drop"
    return "blocked" if present else "back"


def _decide(
    direction: Direction, facts: _Facts, *, accept_links: bool
) -> tuple[bool, str | None] | None:
    """Whether to act on a placement, or why not. None: it is no business of this run."""
    now = facts.now
    if direction == "move":
        if now in ("open", "closing", "leftover"):
            return False, None
        if now == "stopped":
            return (
                (True, None) if facts.current else (False, "skill_generation_conflict")
            )
        if now != "none":
            return False, f"skill_move_{now}"
        if not facts.present or facts.release_record in EQUAL:
            return None
        if facts.release_record == "pending":
            # An ordinary placement from the release was interrupted. A repair finishes it.
            return False, "skill_pending"
        if facts.record == "current":
            return True, None
        if facts.record == "equal_unproven":
            return (True, None) if accept_links else (False, "skill_move_link")
        return False, "skill_move_unproven"
    if now == "none":
        return None
    if direction == "undo":
        if now in ("stopped", "open", "undoing") or facts.out in ("back", "drop"):
            return True, None
        return (
            False,
            "skill_move_blocked" if facts.out == "blocked" else "skill_move_closed",
        )
    if now in ("open", "closing", "leftover") or facts.out == "ending":
        return True, None
    return False, f"skill_move_{now}"


class _Run:
    def __init__(
        self,
        folders: Collection[Path],
        state: Path,
        records: Path,
        store: bundle.Store,
        reference: bundle.Reference,
        clock: Clock,
        accept_links: bool,
    ) -> None:
        self.state = state
        self.records = records
        self.store = store
        self.reference = reference
        self.clock = clock
        self.accept_links = accept_links
        self.pin = reference.release_id if reference.manifest else None
        self.discovery = set(folders)
        self.visit = Visit(clock=clock)
        self.specs: dict[str, manifest.Manifest] = {}
        self.proven: dict[str, tuple[int, ...]] = {}
        if reference.manifest is not None:
            self.specs[reference.manifest.release_id] = reference.manifest
            self.still(reference.manifest.release_id)

    def spec(self, release_id: str) -> manifest.Manifest:
        """The bundle a receipt names, proven once per run."""
        if release_id not in self.specs:
            self.specs[release_id] = bundle.verified(
                self.store.root(release_id), release_id
            )
        return self.specs[release_id]

    def placed(
        self, dest: Destination, mode: str, release_id: str, name: str
    ) -> Destination:
        """The destination as a transaction needs it: its kind, and the bundle it comes from."""
        source = self.store.root(release_id) / "skills" / name
        return replace(dest, mode=mode, source=source)

    @contextmanager
    def held(self, old: Destination, new: Destination) -> Generator[None]:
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

    def seal(self, release_id: str) -> tuple[int, ...]:
        """Which file the bundle's manifest is, looked at in a folder reached without a link."""
        with tree.directory(self.store.root(release_id) / "skills", owned=True) as fd:
            return tree.key(os.stat("manifest.json", dir_fd=fd, follow_symlinks=False))

    def still(self, release_id: str) -> Callable[[], None]:
        """Before an exchange: the proven manifest is still the very file it was.

        The bundle was proven in full when this run first used it, and each
        transaction checks its own skill's files by digest against that proof.
        This adds only that the manifest was not replaced meanwhile: one look
        at the file, whatever the number of skills in the release.
        """
        self.spec(release_id)
        if release_id not in self.proven:
            self.proven[release_id] = self.seal(release_id)
        seen = self.proven[release_id]

        def verify() -> None:
            try:
                same = self.seal(release_id) == seen
            except OSError, HarnessError:
                same = False
            if not same:
                raise HarnessError("skill_source_changed")

        return verify

    def act(self, direction: Direction, row: Placement, folder: Path) -> Step | None:
        """One placement, under its locks, decided again from what is there now."""
        name, path = row.skill, folder / row.skill
        old_dest = Destination(path, self.state, path, None, "link")
        new_dest = Destination(path, self.records, path, None, "link")
        with self.held(old_dest, new_dest):
            old, new = old_dest.read({}), new_dest.read({})
            obj = identify(path)
            facts = _Facts.of(new_dest, obj, old, new, self.pin)
            decision = _decide(direction, facts, accept_links=self.accept_links)
            if decision is None:
                return None
            go, reason = decision
            if not go:
                return _step(row, "refused" if reason else "none", reason, facts.now)
            if direction == "move":
                return _step(
                    row, self.forward(new_dest, obj, new, name), None, facts.now
                )
            if direction == "undo":
                self.backward(new_dest, new, facts)
            else:
                self.finish(old_dest, new_dest, obj, old, new, name)
            return _step(row, _ends(direction, facts), None, facts.now)

    def holds(
        self, path: Path, obj: Identity, pin: str, rows: tuple[manifest.Entry, ...]
    ) -> bool:
        """True if the folder ``obj`` names holds exactly these files, all read through one handle.

        What is recorded afterwards is that object. So the folder compared has
        to be it, and it has to be the one in its place still.
        """
        with tree.directory(path, owned=True) as at:
            found = os.fstat(at)
            if (found.st_dev, found.st_ino) != (obj.dev, obj.ino):
                raise HarnessError("skill_identity_changed")
            same = self.visit.compare(path, pin, rows, bounded=True, at=at) is None
        if identify(path) != obj:
            raise HarnessError("skill_identity_changed")
        return same

    def forward(
        self, dest: Destination, obj: Identity | None, new: Receipt | None, name: str
    ) -> Action:
        spec = self.reference.manifest
        if spec is None or obj is None:
            raise HarnessError("skill_source_invalid")
        if name not in spec.skills:
            raise HarnessError("skill_not_shipped")
        pin = spec.release_id
        verify = self.still(pin)
        # A settled release receipt here names an object that is gone. It says
        # nothing about this one, and a way back must not restore it.
        prepared = new if new is not None and new.pending is not None else None
        if (
            prepared is None
            and obj.mode == "copy"
            and self.holds(dest.path, obj, pin, spec.skills[name])
        ):
            # The folder an agent reads already holds the release's exact files.
            # Nothing is exchanged: the release receipt names the same object.
            if obj.copy_id is None:
                raise HarnessError(ownership.identity_unavailable())
            verify()
            dest.save(Receipt(dest.key, name, obj, pin, 1, None))
            return "recorded"
        # The kind the placement has, or the kind its prepared receipt already names.
        mode = prepared.identity.mode if prepared is not None else obj.mode
        install.install(
            self.placed(dest, mode, pin, name),
            obj,
            prepared,
            spec,
            self.visit,
            self.clock,
            verify,
            self.discovery,
            settle=False,
        )
        return "moved"

    def backward(self, dest: Destination, new: Receipt | None, facts: _Facts) -> None:
        if new is None:
            raise HarnessError("skill_pending_conflict")
        if new.pending is None:
            dest.forget()
        elif facts.now == "open" or facts.out == "back":
            install.revert(dest, new)
        else:
            # Nothing was exchanged yet, or the exchange is already back, or
            # nothing is kept. What stands in the place stays there.
            install.abort(dest, new)

    def finish(
        self,
        old_dest: Destination,
        dest: Destination,
        obj: Identity | None,
        old: Receipt | None,
        new: Receipt | None,
        name: str,
    ) -> None:
        if new is None:
            raise HarnessError("skill_pending_conflict")
        if new.pending is not None and obj != new.identity:
            # Its place was taken after the close had begun. What is there stays.
            install.give_up(dest, new)
        elif new.pending is not None:
            # By the bundle the receipt names, which a newer release leaves on disk.
            spec = self.spec(new.release_id)
            install.install(
                self.placed(dest, new.identity.mode, new.release_id, name),
                obj,
                new,
                spec,
                self.visit,
                self.clock,
                self.still(new.release_id),
                self.discovery,
            )
        if old is not None:
            # The way back ends here. The folder, its lock and any backup stay.
            old_dest.forget()


def _ends(direction: Direction, facts: _Facts) -> Action:
    """What an undo or a close comes to for this placement."""
    if facts.out in ("drop", "ending"):
        return "given_up"
    return "undone" if direction == "undo" else "closed"


_WOULD: dict[Action, Action] = {
    "undone": "would_undo",
    "given_up": "would_give_up",
    "closed": "would_close",
}


def _step(
    row: Placement,
    action: Action,
    reason: str | None = None,
    before: Phase | None = None,
) -> Step:
    return Step(
        row.home,
        row.skill,
        before or row.move,
        action,
        reason,
        row.key,
        row.match,
        row.reason,
    )


def _code(failure: OSError | HarnessError) -> str:
    return failure.code if isinstance(failure, HarnessError) else "skill_io_error"


def _shows(step: Step, row: Placement | None, pin: str | None) -> bool:
    """True if the listing after a run shows what the step says it did."""
    if row is None:
        return False
    if step.action == "given_up":
        # What stands in the place is somebody else's matter, or nothing at all.
        return row.move == "none"
    if row.kind == "missing":
        return False
    if step.action in ("moved", "recorded"):
        named = row.release_receipt.release_id if row.release_receipt else None
        return row.move == "open" and row.match == "match" and named == pin
    if step.action == "closed":
        return row.move == "none" and row.release_record in EQUAL
    if step.action == "undone":
        return row.move == "none"
    return True


def run(
    homes: Sequence[Home],
    *,
    state_dir: Path,
    release_state_dir: Path,
    store: bundle.Store,
    reference: bundle.Reference,
    direction: Direction,
    names: Collection[str] | None = None,
    accept_links: bool = False,
    write: bool = True,
    clock: Clock = SYSTEM,
) -> Outcome:
    """Move, undo or close every selected placement in the given homes.

    Each placement is one transaction under its own locks, so a run that stops
    anywhere leaves every placement in a state the next run continues from.
    Without ``write`` nothing is locked, created or changed.
    """
    state, records = state_dir.absolute(), release_state_dir.absolute()
    if direction == "move" and reference.manifest is None:
        raise HarnessError(reference.reason or "skill_source_invalid")
    presence.separate(homes, (store.releases, state, records))
    for folder in (state, records):
        # Before anything is made there: the writers' rule, that no link leads to the records.
        try:
            linked = placements.records_linked(folder)
        except OSError:
            raise HarnessError("skill_io_error") from None
        if linked:
            raise HarnessError("skill_records_linked")

    def listed() -> placements.Inventory:
        return placements.inventory(
            homes,
            state_dir=state,
            release_state_dir=records,
            store=store,
            reference=reference,
        )

    steps: list[Step] = []
    with ExitStack() as stack:
        if write:
            stack.enter_context(lock(records))
        seen = listed()
        for reason in (seen.records_reason, seen.release_records_reason):
            if reason is not None:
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
            folders.values(), state, records, store, reference, clock, accept_links
        )
        for row in seen.placements:
            if names is not None and row.skill not in names:
                continue
            # Whether it is in a move, or whose it is, cannot be told. Nothing is assumed.
            if row.release_reason is not None:
                steps.append(_step(row, "refused", row.release_reason))
                continue
            if (
                direction == "move"
                and row.record_reason is not None
                and row.release_record == "none"
            ):
                # A checkout receipt decides only about a placement that is not in a move yet.
                step = _step(row, "refused", row.record_reason)
                steps.append(replace(step, of_checkout=True))
                continue
            path = folders[row.home] / row.skill
            dest = Destination(path, records, path, None, "link")
            try:
                facts = _Facts.listed(dest, row, work.pin)
            except (OSError, HarnessError) as failure:
                steps.append(_step(row, "failed", _code(failure)))
                continue
            decision = _decide(direction, facts, accept_links=accept_links)
            if decision is None:
                continue
            go, reason = decision
            if not go:
                steps.append(_step(row, "refused" if reason else "none", reason))
            elif direction == "move" and row.match == "not_shipped":
                steps.append(_step(row, "refused", "skill_not_shipped"))
            elif not write:
                same = row.text is None and row.match == "match"
                would: Action = (
                    ("would_record" if same and row.move == "none" else "would_move")
                    if direction == "move"
                    else _WOULD[_ends(direction, facts)]
                )
                steps.append(_step(row, would))
            else:
                try:
                    step = work.act(direction, row, folders[row.home])
                except (OSError, HarnessError) as failure:
                    step = _step(row, "failed", _code(failure))
                if step is not None:
                    steps.append(step)
        done = ("moved", "recorded", "undone", "given_up", "closed", "failed")
        if any(step.action in done for step in steps):
            after = listed()
            shown = {(row.home, row.skill): row for row in after.placements}
            steps = [
                step
                if _shows(step, shown.get((step.home, step.skill)), work.pin)
                else replace(step, action="failed", reason="skill_move_unverified")
                for step in steps
            ]
        else:
            after = seen
    return Outcome(direction, tuple(steps), after, unread)
