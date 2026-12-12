"""Per-project compare-and-swap and crash recovery over the private S7 journal."""

import datetime as dt
import fcntl
import json
import os
import stat
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import Literal, cast, get_args
from uuid import uuid4

from harness_core import clock as clocks
from harness_core import files, journal, leak, paths
from harness_core.errors import HarnessError

from .model import (
    SCHEMA,
    Action,
    Claim,
    Event,
    Family,
    Kind,
    Observation,
    PremiseCheckpoint,
    Provenance,
    PublicationCodec,
    Record,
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
    Compare,
    Delivery,
    Head,
    Index,
    Line,
    Location,
    Marker,
    Validity,
    decision_text,
    digest,
    extent,
    safe_dir,
    sync,
)


@dataclass(frozen=True)
class Limits:
    # Pasted prompts and transcripts do not belong in a premise. Seven single-sentence
    # incident fixtures measured 58, 50, 36, 42, 80, 55, 35 UTF-8 bytes. 4x accommodates
    # multibyte prose. S7 spills a large envelope. Cite longer material by digest.
    premise_bytes: int = 80 * 4

    def __post_init__(self) -> None:
        require(type(self.premise_bytes) is int and self.premise_bytes > 0)


@dataclass(frozen=True)
class Receipt:
    """Historical result only. Revalidate the generation at the effect boundary."""

    version: VersionRef
    replayed: bool
    premise_bytes: int
    near_limit: bool


GapReason = Literal[
    "busy",
    "dirty_preparing",
    "missing_validity_entry",
    "missing_marker",
    "extent",
    "incomplete_history",
    "unreadable",
]


ViewStatus = Literal["missing", "gap", "current", "held", "invalidated"]


@dataclass(frozen=True)
class View:
    status: ViewStatus
    record: Record | None = None
    version: VersionRef | None = None
    sequence: int | None = None
    provenance: Provenance | None = None
    invalidation: str | None = None
    gaps: tuple[GapReason, ...] = ()
    trust: Literal["advisory"] = "advisory"

    def __post_init__(self) -> None:
        require(type(self.status) is str and self.status in get_args(ViewStatus))
        require(
            all(type(reason) is str and reason in GAP_REMEDIES for reason in self.gaps)
        )
        require((self.status == "gap") == bool(self.gaps) and self.trust == "advisory")


@dataclass(frozen=True)
class ReplayReport:
    through: int
    cursor: journal.Cursor
    gaps: tuple[GapReason, ...]
    pages: int
    skipped: int


def compare_revision(expected: int, current: int) -> None:
    require(expected == current, "decision_conflict")


def _receipt_key(line: Line) -> str:
    event = line.event
    return digest(
        [event.ref.to_dict(), event.operation, line.expected_revision, event.sequence]
    )


def _fingerprint(line: Line) -> str:
    event = line.event
    body = event.body.to_dict()
    if isinstance(event.body, Observation) and event.body.publication is not None:
        historical = event.body.publication.to_dict()["historical_at"]
        body["publication"] = {
            "source": None
            if historical is None
            else cast(dict[str, object], historical)["source"]
        }
    return digest(
        [
            _receipt_key(line),
            body,
            event.provenance.to_dict(),
            [c.to_dict() for c in line.preconditions],
        ]
    )


GAP_REMEDIES = MappingProxyType(
    {
        "busy": "retry_later",
        "dirty_preparing": "rebuild",
        "missing_validity_entry": "rebuild",
        "missing_marker": "reconcile_history",
        "extent": "reconcile_history",
        "incomplete_history": "reconcile_history",
        "unreadable": "investigate",
    }
)


def _gap(reason: GapReason) -> View:
    require(reason in GAP_REMEDIES)
    return View("gap", gaps=(reason,))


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


# Prior shared read lock trial, 200 durable writes with one reader, p99 893867386 ns.
# Twice that is now only the caller-overridable deadline for rechecking a raced
# snapshot. Readers never sleep or enter the writer's queue.
READ_BUDGET = 2 * 893867386 / 1e9


class DecisionStore:
    """A stream is scoped to one tenant and project. Only a separate authority can grant access."""

    def __init__(
        self,
        paths: paths.HarnessPaths,
        tenant: str,
        project: str,
        *,
        denylist: leak.Denylist,
        clock: clocks.Clock = clocks.SYSTEM,
        tz: dt.tzinfo | None = None,
        stamp_codec: PublicationCodec | None = None,
        limits: Limits = Limits(),
    ) -> None:
        import re

        require(
            all(
                type(s) is str and re.fullmatch("[0-9a-f]{64}", s)
                for s in (tenant, project)
            )
        )
        require(type(denylist) is leak.Denylist, "decision_policy_missing")
        self.paths = paths
        self.tenant = tenant
        self.project = project
        self.root = paths.decisions_dir / digest([tenant, project])
        self.clock = clock
        self.tz = tz if tz is not None else clocks.system_zone()
        self.codec = stamp_codec
        self.rules = leak.Ruleset.local(denylist, classes=leak.STRICT)
        self.limits = limits

    def _scope(self, ref: RecordRef) -> None:
        require(
            (ref.key.tenant, ref.key.project) == (self.tenant, self.project),
            "decision_wrong_scope",
        )

    def _validate(self, event: Event) -> int:
        self._scope(event.ref)
        body = event.body
        size = len(body.premise.encode()) if isinstance(body, PremiseCheckpoint) else 0
        if size > self.limits.premise_bytes:
            raise HarnessError(
                "decision_premise_too_long",
                detail={
                    "bytes": size,
                    "limit": self.limits.premise_bytes,
                    "guidance": "use_source_pointer",
                },
            )
        try:
            ok = leak.scan_fields(self.rules, json.loads(encode(event))).ok
        except Exception:
            raise HarnessError("decision_private") from None
        require(ok, "decision_private")
        return size

    def _exists(self) -> bool:
        return all(
            safe_dir(path)
            for path in (self.paths.state, self.paths.decisions_dir, self.root)
        )

    def _init(self) -> None:
        existed = self._exists()
        files.ensure_private_dir(self.root, base=self.paths.state)
        if not existed:
            for path in (self.root.parent, self.paths.state, self.paths.state.parent):
                sync(path, directory=True)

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
        body = event.body
        reason = None
        if isinstance(body, Withdrawal):
            reason = body.reason
            current: Record | None = None
        else:
            current = body
            reason = index.invalid((v,), now)
        if (
            isinstance(requested, VersionRef)
            and requested != v
            or isinstance(requested, RecordRef)
            and requested != v.ref
        ):
            reason = reason or "superseded"
        held = (
            isinstance(body, PremiseCheckpoint)
            and body.action_taken != "proceed"
            or isinstance(body, Claim)
            and body.status != "supported"
        )
        gaps: tuple[GapReason, ...] = (
            ("incomplete_history",) if index.marker.phase == "gap" else ()
        )
        return View(
            "gap"
            if gaps
            else "invalidated"
            if reason
            else "held"
            if held
            else "current",
            current,
            v,
            event.sequence,
            event.provenance,
            reason,
            gaps,
        )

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

    def read(self, ref: RecordRef, *, timeout_s: float = READ_BUDGET) -> View:
        self._scope(ref)
        return self._read(((ref.family, ref),), timeout_s)[0]

    def read_family(
        self,
        unit: str,
        action: Action,
        kind: Kind,
        record_id: str,
        *,
        timeout_s: float = READ_BUDGET,
    ) -> View:
        return self._read(((Family(unit, action, kind, record_id), None),), timeout_s)[
            0
        ]

    def check_current(
        self, version: VersionRef, *, timeout_s: float = READ_BUDGET
    ) -> View:
        return self.check_many((version,), timeout_s=timeout_s)[0]

    def check_many(
        self, versions: Sequence[VersionRef], *, timeout_s: float = READ_BUDGET
    ) -> tuple[View, ...]:
        versions = tuple(versions)
        require(bool(versions), "decision_empty_batch")
        for version in versions:
            self._scope(version.ref)
        return self._read(tuple((v.ref.family, v) for v in versions), timeout_s)

    def invalidate(
        self,
        ref: RecordRef,
        reason: str,
        *,
        expected_revision: int,
        event_id: str,
        sequence: int,
        provenance: Provenance,
    ) -> Receipt:
        return self.append(
            Event(ref, event_id, sequence, provenance, Withdrawal(reason)),
            expected_revision=expected_revision,
        )

    def append(
        self,
        event: Event,
        *,
        expected_revision: int,
        preconditions: Sequence[tuple[Family, int]] = (),
    ) -> Receipt:
        require(type(expected_revision) is int and expected_revision >= 0)
        event = decode(encode(event), stamp_codec=self.codec)
        size = self._validate(event)
        checks = tuple(Compare(family, revision) for family, revision in preconditions)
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
        require(binding is None or binding.key == key, "decision_event_reused")
        earlier = index.get(Delivery, "receipts", key)
        if earlier is None:
            require(binding is None, "decision_gap")
            return None
        require(earlier.fingerprint == _fingerprint(line), "decision_conflict")
        require(
            index.revision(earlier.version).version == earlier.version, "decision_gap"
        )
        return earlier.version

    def _check(self, index: Index, line: Line, now: str) -> VersionRef | None:
        event = line.event
        prior = index.head(event.ref.family)
        compare_revision(line.expected_revision, prior.revision if prior else 0)
        for condition in line.preconditions:
            head = index.head(condition.family)
            compare_revision(condition.revision, head.revision if head else 0)
            require(
                head is None or index.invalid((head,), now) is None, "decision_conflict"
            )
        if prior is not None:
            older = index.revision(prior).event
            require(
                event.sequence > older.sequence
                and event.ref.key.scope_revision >= older.ref.key.scope_revision,
                "decision_conflict",
            )
            if isinstance(older.body, Withdrawal) or isinstance(event.body, Scope):
                require(
                    event.ref.key.scope_revision > older.ref.key.scope_revision
                    and not isinstance(event.body, Withdrawal),
                    "decision_conflict",
                )
        body = event.body
        if isinstance(body, Withdrawal):
            require(prior is not None and prior.ref == event.ref, "decision_conflict")
        else:
            require(index.invalid(event.parents, now) is None, "decision_conflict")
            if isinstance(body, Claim) and event.ref.key.action in (
                "approve",
                "approve_unit",
                "release",
            ):
                # The verified dependencies are already in this snapshot's cache.
                for ref in body.dependencies:
                    dependency = index.revision(ref).event.body
                    require(
                        not isinstance(dependency, Observation)
                        or dependency.subject != "watch",
                        "decision_authority",
                    )
            if isinstance(body, Scope):
                require(body.expires > now, "decision_conflict")
                if body.parent:
                    # Every delegation edge is checked here, including on rebuild.
                    parent = index.revision(body.parent).event
                    require(
                        parent.provenance.source in ("person", "policy", "delegation")
                        and isinstance(parent.body, Scope)
                        and (event.provenance.actor, event.provenance.role)
                        == (parent.body.actor, parent.body.role)
                        and body.narrows(parent.body),
                        "decision_authority",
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
