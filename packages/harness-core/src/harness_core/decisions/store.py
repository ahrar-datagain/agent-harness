"""Advisory decisions over a single transactional history per tenant and project.

Bounded reads verify selected facts (including their sealed class and decoding
requirement against the decoded record); rows that a bounded read does not
decode are taken as stored, and only verify() proves them.
"""

import os
import sqlite3
import time
from collections.abc import Sequence

from harness_core import clock, files, journal
from harness_core.errors import HarnessError

from . import audit, contract, database, history
from .contract import Receipt, View
from .contract import ViewStatus as ViewStatus
from .history import Proposal, Snapshot
from .model import (
    Event,
    Family,
    RecordRef,
    VersionRef,
    Withdrawal,
    canonical,
    decode,
    encode,
    require,
)
from .storage import Unchanged, sync

_FAILURES = (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError)


_gap = contract.gap


class DecisionStore(contract.Store):
    def _read(
        self,
        requests: Sequence[tuple[Family, RecordRef | VersionRef | None]],
        timeout_s: float,
    ) -> tuple[View, ...]:
        # Normal readers never enter writer admission. A last close or recovery
        # can briefly hold an exclusive SQLite lock. Respect zero as a poll.
        try:
            deadline = time.monotonic() + timeout_s
            if not database.ready(self):
                return (View("missing"),) * len(requests)
            with database.connection(
                self.root / "history",
                write=False,
                timeout_s=max(0.0, deadline - time.monotonic()),
            ) as db:
                snapshot = Snapshot.read(
                    db,
                    self,
                    (f for f, _ in requests),
                    (pin for _, pin in requests if isinstance(pin, VersionRef)),
                )
            try:
                now = clock.utc_stamp(clock.read_ns(clock=self.clock))
            except HarnessError, OSError, OverflowError, ValueError:
                # The snapshot is intact. Expiry cannot be evaluated.
                return (_gap("unreadable"),) * len(requests)
            return snapshot.views(requests, now)
        except sqlite3.Error as exc:
            code = getattr(exc, "sqlite_errorcode", 0) & 255
            gap = _gap(
                "busy"
                if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
                else "unreadable"
            )
        except HarnessError as exc:
            gap = _gap(database.failure(exc))
        except _FAILURES:
            gap = _gap("incomplete_history")
        return (gap,) * len(requests)

    def append(
        self,
        event: Event,
        *,
        expected_revision: int,
        preconditions: Sequence[contract.Precondition] = (),
    ) -> Receipt:
        database.supported()
        require(type(expected_revision) is int and expected_revision >= 0)
        raw = encode(event)
        event = decode(raw, stamp_codec=self.codec)
        size = self._validate(event)
        checks = contract.comparisons(preconditions)
        proposal = Proposal.make(event, expected_revision, checks, raw.encode())
        try:
            if not self.exists() or not (self.root / "initialized").exists():
                self._init()
                with files.exclusive_lock(self.root / "lock"):
                    database.initialize(self.root)
            database.check_files(self.root)
            with database.connection(self.root / "history", write=True) as db:
                version, replayed = self._write(db, proposal)
            return Receipt(
                version, replayed, size, size * 5 >= self.limits.premise_bytes * 4
            )
        except sqlite3.Error as exc:
            code = getattr(exc, "sqlite_errorcode", 0) & 255
            if code == sqlite3.SQLITE_TOOBIG:
                raise database.StorageError("decision_too_large") from None
            if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise HarnessError("state_lock_busy") from None
            raise HarnessError("decision_gap") from None
        except _FAILURES:
            raise HarnessError("decision_gap") from None

    def _write(
        self, db: sqlite3.Connection, proposal: Proposal
    ) -> tuple[VersionRef, bool]:
        event = proposal.event
        family = event.ref.family
        pid = os.getpid()
        families = {
            family,
            *(v.ref.family for v in event.parents),
            *(c.family for c in proposal.checks),
        }
        # Finish decoding, consulting any publication codec and scanning outside admission.
        snapshot = Snapshot.read(db, self, families)
        require(pid == os.getpid(), "decision_gap")
        with database.transaction(db, self.root):
            hi, tip = database.boundary(db, self.root.name)
            existing = proposal.delivery(db, self.root.name)
            if existing is not None:
                return existing, True
            snapshot.recheck(db, proposal)
            now = clock.utc_stamp(clock.read_ns(clock=self.clock))
            self._compare(snapshot, proposal, now)
            prior = snapshot.head(family)
            required = history.required_profile(
                event,
                (snapshot.facts[p.position].row for p in event.parents),
                self.codec,
            )
            row = proposal.row(
                self.root.name,
                hi + 1,
                tip,
                now,
                prior.event if prior else None,
                required,
            )
            if not hi:
                for directory in (
                    self.root,
                    self.root.parent,
                    self.paths.state,
                    self.paths.state.parent,
                ):
                    sync(directory, directory=True)
            db.execute(history.INSERT, row)
            if event.parents:
                db.execute(
                    history.EDGES,
                    (row.p, canonical([v.position for v in event.parents])),
                )
            db.execute("UPDATE meta SET hi=?,tip=? WHERE id=1", (row.p, row.seal))
            db.execute("COMMIT")
            return VersionRef(event.ref, row.rev, row.eid, row.p), False

    @staticmethod
    def _compare(snapshot: Snapshot, proposal: Proposal, now: str) -> None:
        event = proposal.event
        prior = snapshot.head(event.ref.family)
        contract.compare_revision(proposal.expected, prior.row.rev if prior else 0)
        for check in proposal.checks:
            head = snapshot.head(check.family)
            contract.compare_revision(check.revision, head.row.rev if head else 0)
            require(
                not head
                or (
                    head.event is not None
                    and (
                        head.issue in (None, history.INHERITED)
                        if isinstance(check, Unchanged)
                        else not (head.issue or head.invalid(now))
                    )
                ),
                "decision_conflict",
            )
        # A terminal operation needs the sealed envelope only. It also permits
        # a later generation even when this reader cannot decode the reason.
        if (
            prior
            and prior.issue
            and prior.row.op != "invalidate"
            and not isinstance(event.body, Withdrawal)
        ):
            raise HarnessError("decision_gap")
        parents: dict[VersionRef, Event] = {}
        for pin in event.parents:
            parent = snapshot.head(pin.ref.family)
            if (
                parent is None
                or parent.version != pin
                or parent.issue
                or parent.event is None
                or parent.invalid(now)
            ):
                raise HarnessError("decision_conflict")
            parents[pin] = parent.event
        contract.check_transition(
            event,
            prior.version if prior else None,
            int(prior.row.seq) if prior else 0,
            bool(prior and prior.row.op == "invalidate"),
            now,
            lambda _: None,
            parents.__getitem__,
        )

    def verify(self, *, page_bytes: int = journal.PAGE_BYTES) -> audit.Report:
        """Check committed history without writer admission or changing a verdict."""
        return audit.verify(self, page_bytes)
