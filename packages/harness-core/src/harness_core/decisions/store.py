"""Per-project compare-and-swap and crash recovery over the private S7 journal."""

import fcntl
import json
import os
import stat
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import uuid4

from harness_core import clock as clocks
from harness_core import files, journal
from harness_core.errors import HarnessError

from . import contract
from .contract import GAP_REMEDIES as GAP_REMEDIES
from .contract import READ_BUDGET as READ_BUDGET
from .contract import GapReason as GapReason
from .contract import Limits as Limits
from .contract import Receipt as Receipt
from .contract import Store
from .contract import View as View
from .contract import ViewStatus as ViewStatus
from .model import (
    SCHEMA,
    Event,
    Family,
    RecordRef,
    Scope,
    VersionRef,
    Withdrawal,
    canonical,
    decode,
    encode,
    require,
)
from .storage import (
    Binding,
    Delivery,
    Head,
    Index,
    Line,
    Location,
    Marker,
    Unchanged,
    Validity,
    decision_text,
    digest,
    extent,
    safe_dir,
    sync,
)


@dataclass(frozen=True)
class ReplayReport:
    through: int
    cursor: journal.Cursor
    gaps: tuple[GapReason, ...]
    pages: int
    skipped: int


_gap = contract.gap


def _receipt_key(line: Line) -> str:
    return contract.receipt_key(line.event, line.expected_revision)


def _fingerprint(line: Line) -> str:
    return contract.fingerprint(line.event, _receipt_key(line), line.preconditions)


def _reason(exc: Exception) -> GapReason:
    if (
        isinstance(exc, HarnessError)
        and exc.code == "decision_gap"
        and exc.detail.get("reason") == "incomplete_history"
    ):
        return "incomplete_history"
    if isinstance(exc, HarnessError) and exc.code in (
        "missing_validity_entry",
        "state_lock_busy",
    ):
        return "busy" if exc.code == "state_lock_busy" else "missing_validity_entry"
    return "unreadable"


class DecisionStore(Store):
    def _marker(self) -> Marker | None:
        value = files.read_state(self.root / "commit.json", default=False)
        if value is False:
            return None
        mark = Marker.from_dict(value)
        require(mark.stream == self.root.name, "decision_gap")
        return mark

    def _view(
        self,
        index: Index,
        family: Family,
        now: str,
        requested: VersionRef | RecordRef | None,
    ) -> View:
        v = index.head(family)
        if v is None:
            return View("missing")
        line = index.revision(v)
        event = line.event
        self._scope(event.ref)

        reason = (
            None if isinstance(event.body, Withdrawal) else index.invalid((v,), now)
        )
        gaps: tuple[GapReason, ...] = (
            ("incomplete_history",) if index.marker.phase == "gap" else ()
        )
        return contract.as_view(event, v, requested, reason, gaps)

    def _probe(self, observed: Marker) -> GapReason | None:
        """Only on a preparing marker. Never queue, create a file or repair on read."""
        fd = os.open(self.root / "lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            require(
                stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid(),
                "decision_gap",
            )
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return "busy"
            return "dirty_preparing" if self._marker() == observed else None
        finally:
            os.close(fd)

    def _read(
        self,
        requests: Sequence[tuple[Family, RecordRef | VersionRef | None]],
        timeout_s: float,
    ) -> tuple[View, ...]:
        count = len(requests)
        try:
            if not self._exists():
                return (View("missing"),) * count
            deadline = time.monotonic() + timeout_s
            for attempt in range(2):
                marker = self._marker()
                if marker is None:
                    return (_gap("missing_marker"),) * count
                if marker.phase == "rebuilding":
                    return (_gap("incomplete_history"),) * count
                if marker.phase == "preparing":
                    if attempt:
                        return (_gap("busy"),) * count
                    reason = self._probe(marker)
                    if reason:
                        return (_gap(reason),) * count
                else:
                    try:
                        if (
                            marker.phase == "complete"
                            and marker.day
                            and extent(self.root, marker.day) != marker.end
                        ):
                            views = (_gap("extent"),) * count
                        else:
                            index = Index(self.root, marker, self.codec)
                            now = clocks.utc_stamp(clocks.read_ns(clock=self.clock))
                            views = tuple(
                                self._view(index, f, now, v) for f, v in requests
                            )
                            if marker.phase == "gap":
                                views = tuple(
                                    v if v.gaps else _gap("incomplete_history")
                                    for v in views
                                )
                    except (
                        HarnessError,
                        OSError,
                        ValueError,
                        TypeError,
                        OverflowError,
                        RecursionError,
                    ) as exc:
                        views = (_gap(_reason(exc)),) * count
                    if marker == self._marker():
                        return views
                if time.monotonic() >= deadline:
                    break
            return (_gap("busy"),) * count
        except (
            HarnessError,
            OSError,
            ValueError,
            TypeError,
            OverflowError,
            RecursionError,
        ) as exc:
            return (_gap(_reason(exc)),) * count

    def append(
        self,
        event: Event,
        *,
        expected_revision: int,
        preconditions: Sequence[contract.Precondition] = (),
    ) -> Receipt:
        require(type(expected_revision) is int and expected_revision >= 0)
        event = decode(encode(event), stamp_codec=self.codec)
        size = self._validate(event)
        checks = contract.comparisons(preconditions)
        try:
            self._init()
            with files.exclusive_lock(self.root / "lock"):
                mark = self._marker()
                if mark is None:
                    require(
                        all(
                            p.name in ("lock", "lock.turn") for p in self.root.iterdir()
                        ),
                        "decision_gap",
                    )
                    mark = Marker(self.root.name, uuid4().hex)
                    mark.publish(self.root)
                if mark.phase == "preparing":
                    mark = self._reconcile(mark)
                if mark.phase != "complete":
                    raise HarnessError("decision_gap")
                if mark.day is not None:
                    require(extent(self.root, mark.day) == mark.end, "decision_gap")
                index = Index(self.root, mark, self.codec)
                line = Line(
                    SCHEMA,
                    mark.position + 1,
                    mark.chain,
                    expected_revision,
                    checks,
                    event,
                )
                existing = self._delivery(index, line)
                if existing is not None:
                    return Receipt(
                        existing, True, size, size * 5 >= self.limits.premise_bytes * 4
                    )
                now = clocks.read_ns(clock=self.clock)
                at = clocks.utc_stamp(now)
                prior = self._check(index, line, at)
                day = clocks.local_date(now, self.tz).isoformat()
                offset = index.offset(day)
                require(extent(self.root, day) == offset, "decision_gap")
                intent = line.intent(day, offset, at)
                replace(mark, phase="preparing", pending=intent).publish(self.root)
                writer = journal.JournalWriter(
                    self.root.parent,
                    base=self.paths.state,
                    tz=self.tz,
                    clock=clocks.ManualClock(now),
                )
                outcome = writer.append(
                    session=self.root.name,
                    kind="system",
                    provider="harness",
                    source="decision",
                    text=canonical(line.to_dict()),
                )
                require(
                    outcome.day == day
                    and outcome.end_offset == offset + outcome.line_bytes,
                    "decision_gap",
                )
                self._finish(
                    index,
                    line,
                    prior,
                    Location(day, offset, outcome.end_offset, at),
                    outcome.spilled,
                )
                return Receipt(
                    line.version, False, size, size * 5 >= self.limits.premise_bytes * 4
                )
        except OSError, ValueError, TypeError, OverflowError, RecursionError:
            raise HarnessError("decision_gap") from None

    def _finish(
        self,
        index: Index,
        line: Line,
        prior: VersionRef | None,
        source: Location,
        spilled: bool,
    ) -> None:
        sync(self.root / f"{source.day}.jsonl", expected=source.end)
        if not source.offset or spilled:
            sync(self.root, directory=True)
        self._project(index, line, prior, source)
        index.flush()
        index.marker.publish(self.root)

    def _reconcile(self, mark: Marker) -> Marker:
        """Finish one proved intent under the existing lock. Never start a replay."""
        intent = mark.pending
        if intent is None:
            raise HarnessError("decision_gap")
        day, start = intent.target_day, intent.expected_prior_offset
        try:
            end = extent(self.root, day)
            if mark.day is not None and mark.day != day:
                require(extent(self.root, mark.day) == mark.end)
            entry = journal.read_extent(
                self.root.parent, self.root.name, day, start, end
            )
            line = self._line(entry)
            require(
                line.previous == mark.chain
                and line.intent(day, start, entry.at) == intent
            )
            index = Index(self.root, mark, self.codec, recovering=line.version)
            require(index.offset(day) == start)
            # Zero, some or all projections can already exist. Never accept a
            # receipt before restoring the complete publication boundary.
            key = _receipt_key(line)
            receipt = index.get(Delivery, "receipts", key)
            binding = index.get(Binding, "events", digest(intent.event_id))
            require(
                receipt is None or receipt == Delivery(line.version, _fingerprint(line))
            )
            require(binding is None or binding.key == key)
            prior = self._check(index, line, entry.at)
            self._finish(
                index,
                line,
                prior,
                Location(day, start, end, entry.at),
                entry.spill is not None,
            )
            return index.marker
        except (
            HarnessError,
            OSError,
            TypeError,
            ValueError,
            RecursionError,
            OverflowError,
        ):
            # Leave preparing intact, so no reader can use a partial projection.
            raise HarnessError("decision_gap") from None

    def _delivery(self, index: Index, line: Line) -> VersionRef | None:
        key = _receipt_key(line)
        binding = index.get(Binding, "events", digest(line.event.event_id))

        earlier = index.get(Delivery, "receipts", key)
        contract.check_delivery(
            binding.key if binding else None,
            key,
            earlier.fingerprint if earlier else None,
            _fingerprint(line) if earlier else "",
        )
        if earlier is None:
            return None
        require(
            index.revision(earlier.version).version == earlier.version, "decision_gap"
        )
        return earlier.version

    def _check(self, index: Index, line: Line, now: str) -> VersionRef | None:
        event = line.event
        prior = index.head(event.ref.family)
        contract.compare_revision(
            line.expected_revision, prior.revision if prior else 0
        )
        for condition in line.preconditions:
            head = index.head(condition.family)
            contract.compare_revision(condition.revision, head.revision if head else 0)
            require(
                head is None
                or isinstance(condition, Unchanged)
                or index.invalid((head,), now) is None,
                "decision_conflict",
            )

        older = index.revision(prior).event if prior else None
        contract.check_transition(
            event,
            prior,
            older.sequence if older else 0,
            older is not None and isinstance(older.body, Withdrawal),
            now,
            lambda parents: index.invalid(parents, now),
            lambda pin: index.revision(pin).event,
        )
        return prior

    def _project(
        self,
        index: Index,
        line: Line,
        prior: VersionRef | None,
        source: Location,
    ) -> None:
        event = line.event
        v = line.version
        family = digest(event.ref.family.to_dict())
        key = _receipt_key(line)
        if prior:
            index.put(
                "validity",
                digest(prior.to_dict()),
                replace(index.validity(prior), retired=v.position),
            )
        else:
            index.put("families", family, Binding(family))
        index.put("heads", family, Head(v, prior))
        index.put("revisions", digest(v.to_dict()), line)
        expires = event.body.expires if isinstance(event.body, Scope) else None
        retired = v.position if isinstance(event.body, Withdrawal) else 0
        index.put(
            "validity",
            digest(v.to_dict()),
            Validity(v, event.parents, expires, source, retired),
        )
        index.put("receipts", key, Delivery(v, _fingerprint(line)))
        index.put("events", digest(event.event_id), Binding(key))
        index.advance(line, source.day, source.end)

    def rebuild(self) -> ReplayReport:
        """Publish a new projection of the verified prefix. No gap can grant a decision."""
        try:
            if not self._exists():
                return ReplayReport(0, journal.Cursor(), (), 0, 0)
            with files.exclusive_lock(self.root / "lock"):
                try:
                    mark = self._marker()
                except ValueError, HarnessError, RecursionError:
                    mark = None
                if mark and mark.phase in ("complete", "preparing"):
                    # Keep high water and pending identity recoverable if replay dies.
                    replace(mark, phase="rebuilding").publish(self.root)
                return self._rebuild(mark)
        except (
            HarnessError,
            OSError,
            ValueError,
            TypeError,
            OverflowError,
            RecursionError,
        ) as exc:
            return ReplayReport(0, journal.Cursor(), (_reason(exc),), 0, 0)

    def _line(self, entry: journal.Entry) -> Line:
        text = decision_text(entry, self.root.name)
        data: dict[str, object] = json.loads(text)
        require(canonical(data) == text)
        line = Line.from_dict(data, stamp_codec=self.codec)
        self._validate(line.event)
        return line

    def _stage(self, entry: journal.Entry, temp: Path) -> int:
        require(
            entry.session == self.root.name
            and entry.kind == "system"
            and entry.provider == "harness"
            and entry.source == "decision"
        )
        if entry.spill:
            require(safe_dir(self.root / "spill"))
        full = journal.load_spill(self.root.parent, entry)
        line = self._line(full)
        data = line.to_dict()
        raw = journal.encode_line(
            at=entry.at,
            kind="system",
            provider="harness",
            source="decision",
            session=self.root.name,
            text=canonical(data),
        )
        size = len(journal.stub_for(raw)) if entry.spill else len(raw)
        with (temp / str(line.position)).open("xb") as file:
            file.write(
                canonical([entry.day, entry.offset, size, entry.at, data]).encode()
            )
        return line.position

    def _rebuild(self, old: Marker | None) -> ReplayReport:
        # Clock reversal can put consecutive positions in reverse day order. Stage
        # by position on disk so a rebuild never materializes the history in RAM.
        index = Index(self.root, Marker(self.root.name, uuid4().hex), self.codec)
        gaps: list[GapReason] = []
        if old is None:
            gaps.append("missing_marker")
        elif old.phase == "gap":
            gaps.append("incomplete_history")
        pages = skipped = 0
        cursor = journal.Cursor()
        good: dict[str, int] = {}
        largest = 0
        try:
            with tempfile.TemporaryDirectory(
                dir=self.root, prefix=".rebuild-"
            ) as directory:
                temp = Path(directory)
                while True:
                    batch = journal.read_since(self.root.parent, self.root.name, cursor)
                    pages += 1
                    skipped += batch.skipped.total
                    if batch.skipped.total:
                        gaps.append("incomplete_history")
                    for entry in batch.entries:
                        try:
                            largest = max(largest, self._stage(entry, temp))
                        except (
                            OSError,
                            HarnessError,
                            ValueError,
                            TypeError,
                            RecursionError,
                            OverflowError,
                        ):
                            gaps.append("incomplete_history")
                    if batch.cursor is None or batch.more and batch.cursor == cursor:
                        raise HarnessError("decision_gap")
                    cursor = batch.cursor
                    if not batch.more:
                        break
                for path in self.root.glob("*.jsonl"):
                    size = extent(self.root, path.stem)
                    if not size or cursor.offset(path.stem) != size:
                        gaps.append("extent")
                    sync(path, expected=size)
                if old and largest != old.position + int(old.pending is not None):
                    gaps.append("incomplete_history")
                for position in range(1, largest + 1):
                    day, offset, size, at, data = json.loads(
                        (temp / str(position)).read_bytes()
                    )
                    line = Line.from_dict(data, stamp_codec=self.codec)
                    require(
                        line.position == position
                        and line.previous == index.marker.chain
                        and offset == good.get(day, 0)
                    )
                    if old and position == old.position:
                        require(
                            old.chain == digest(line.to_dict())
                            and old.event_id == line.event.event_id
                            and old.day == day
                            and old.end == offset + size
                        )
                    if old and position > old.position:
                        require(old.pending == line.intent(day, offset, at))
                    # Page parsing alone cannot prove a private, canonical source.
                    source = Location(day, offset, offset + size, at)
                    source.verify(self.root, line)
                    require(self._delivery(index, line) is None)
                    prior = self._check(index, line, at)
                    self._project(index, line, prior, source)
                    good[day] = offset + size
                    if len(index.changed) >= 1024:
                        index.flush()
                if good != dict(cursor.days):
                    gaps.append("extent")
        except (
            OSError,
            HarnessError,
            ValueError,
            TypeError,
            RecursionError,
            OverflowError,
        ):
            gaps.append("incomplete_history")
        index.flush()
        result = replace(index.marker, phase="gap") if gaps else index.marker
        result.publish(self.root)
        return ReplayReport(
            result.position,
            journal.Cursor(tuple(sorted(good.items()))),
            tuple(dict.fromkeys(gaps)),
            pages,
            skipped,
        )
