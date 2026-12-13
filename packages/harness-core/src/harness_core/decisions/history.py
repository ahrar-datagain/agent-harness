"""The fixed event envelope and the one-snapshot dependency walk."""

import hashlib
import json
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from importlib.resources import files
from typing import Any, NamedTuple

from harness_core import clock, publication
from harness_core.errors import HarnessError

from . import contract, database, model
from .database import BOUNDARY, FORMAT, PROFILE
from .model import (
    Event,
    Family,
    RecordRef,
    Scope,
    VersionRef,
    Withdrawal,
    canonical,
    require,
)
from .storage import ZERO, Compare, Unchanged, digest

# The package version is shared by development builds. Identify the actual decision
# implementation loaded by this process, independently of the payload generation.
BUILD = digest(
    [
        hashlib.sha256(
            files(__package__).joinpath(name + ".py").read_bytes()
        ).hexdigest()
        for name in (
            "model",
            "storage",
            "contract",
            "database",
            "history",
            "store",
            "audit",
        )
    ]
)

COLUMNS = "p,f,rev,eid,idem,fp,op,at,codec,meaning,build,ref,seq,checks,pins,h,prev,seal,body,tag,requirement"
FIELDS = ",".join("x." + k for k in COLUMNS.split(","))
# For a walk, the next revision bounds the interval in which the pin was current.
# Count and order pins independently of the recursive walk (including repeated pins).
DETAILS = f"""{FIELDS},
 (SELECT p FROM ev WHERE f=x.f AND rev=x.rev+1),
 (SELECT json_group_array(json_array(ordinal,parent) ORDER BY ordinal) FROM edge WHERE child=x.p),
 (SELECT seal FROM ev WHERE p=x.p-1)"""
HEAD = "SELECT p FROM ev WHERE f=w.value ORDER BY rev DESC LIMIT 1"


# Direct boundaries are always decoded. Each profile/class needs only its
# latest occurrence strictly between the earliest first change and the head.
# The same witnesses serve every later pin in the family after filtering.
_CLASSES = ",".join(f"('{tag}')" for tag in contract.CAUSE)
SNAPSHOT = f"""WITH RECURSIVE
 boundary(stream,fmt,hi,tip,last,seal,layout,edges_ok) AS MATERIALIZED ({BOUNDARY}),
 roots(f,p,revs) AS MATERIALIZED (
   SELECT w.key,(SELECT p FROM ev WHERE f=w.key ORDER BY rev DESC LIMIT 1),w.value
   FROM json_each(:families) w),
 pinned(p) AS MATERIALIZED (
   SELECT x.p FROM roots w CROSS JOIN json_each(w.revs) r
   CROSS JOIN ev x WHERE x.f=w.f AND x.rev=r.value
   UNION SELECT e.parent FROM pinned w CROSS JOIN edge e WHERE e.child=w.p AND e.parent<w.p),
 versions(f,r) AS MATERIALIZED (
   SELECT x.f,x.rev FROM pinned w CROSS JOIN ev x WHERE x.p=w.p),
 changed(f,r,h) AS MATERIALIZED (
   SELECT v.f,min(v.r),(SELECT rev FROM ev WHERE f=v.f ORDER BY rev DESC LIMIT 1) AS h
   FROM versions v GROUP BY v.f HAVING min(v.r)<h),
 classes(tag) AS (VALUES {_CLASSES}),
 profiles(id) AS (VALUES (0),(1),(2)),
 present(f,r,h,id) AS MATERIALIZED (
   SELECT b.f,b.r,b.h,pr.id FROM changed b CROSS JOIN profiles pr
   WHERE b.h>b.r+2 AND EXISTS (
       SELECT 1 FROM ev INDEXED BY pin_changes WHERE f=b.f AND ({PROFILE})=pr.id)),
 markers(f,p) AS MATERIALIZED (
   SELECT b.f,x.p FROM changed b CROSS JOIN ev x WHERE x.f=b.f AND x.rev=b.h
   UNION ALL SELECT b.f,(
      SELECT p FROM ev INDEXED BY pin_changes WHERE f=b.f AND ({PROFILE})=b.id
       AND tag=c.tag AND rev>b.r+1 AND rev<b.h ORDER BY rev DESC LIMIT 1)
   FROM present b CROSS JOIN classes c),
 witnesses(p) AS (
   SELECT p FROM roots WHERE p IS NOT NULL
   UNION ALL SELECT p FROM pinned
   UNION ALL SELECT x.p FROM versions v CROSS JOIN ev x WHERE x.f=v.f AND x.rev=v.r+1
   UNION ALL SELECT p FROM markers WHERE p IS NOT NULL),
 walk(p) AS (
   SELECT p FROM witnesses WHERE p IS NOT NULL
   UNION SELECT e.parent FROM walk w CROSS JOIN edge e WHERE e.child=w.p AND e.parent<w.p),
 need(asked,p) AS (SELECT f,p FROM roots UNION ALL SELECT '+',p FROM pinned
                   UNION ALL SELECT '!'||f,p FROM markers WHERE p IS NOT NULL
                   UNION ALL SELECT NULL,p FROM walk)
 SELECT n.asked,n.p,b.hi,{DETAILS}
 FROM boundary b CROSS JOIN need n LEFT JOIN ev x ON n.asked IS NULL AND x.p=n.p
 WHERE b.stream=:stream AND b.fmt={FORMAT} AND b.hi=b.last AND b.tip=b.seal AND b.layout AND b.edges_ok"""
RECHECK = f"""SELECT w.value,({HEAD}) FROM json_each(?) w"""
INSERT = (
    f"INSERT INTO ev({COLUMNS}) VALUES({','.join('?' for _ in COLUMNS.split(','))})"
)
DELIVERY = f"SELECT {FIELDS} FROM ev x WHERE eid=? OR idem=?"
EDGES = "INSERT INTO edge(child,ordinal,parent) SELECT ?,key,value FROM json_each(?)"


def family_key(family: Family) -> str:
    return digest(family.to_dict())


class Row(NamedTuple):
    p: int
    f: str
    rev: int
    eid: str
    idem: str
    fp: str
    op: str
    at: str
    codec: str
    meaning: int
    build: str
    ref: bytes
    seq: str
    checks: bytes
    pins: str
    h: str
    prev: str
    seal: str
    body: bytes
    tag: contract.PinClass
    requirement: int

    def checksum(self, stream: str) -> str:
        return digest(
            [
                "decision.2",
                stream,
                *self[:11],
                self.ref.decode(),
                self.seq,
                self.checks.decode(),
                self.pins,
                self.h,
                self.prev,
                self.tag,
                self.requirement,
            ]
        )

    def envelope(self, stream: str, ref: RecordRef | None = None) -> VersionRef:
        require(
            self.checksum(stream) == self.seal
            and self.op in ("append", "invalidate")
            and str(int(self.seq)) == self.seq
            and int(self.seq) > 0,
            "decision_gap",
        )
        # A known body already validated this exact reference. Unknown or
        # damaged payloads must still be independently addressable.
        if ref is None or canonical(ref.to_dict()).encode() != self.ref:
            ref = RecordRef.from_dict(json.loads(self.ref))
        require(
            family_key(ref.family) == self.f
            and digest([ref.key.tenant, ref.key.project]) == stream,
            "decision_gap",
        )
        return VersionRef(ref, self.rev, self.eid, self.p)

    def conditions(self) -> tuple[Compare, ...]:
        if self.checks == b"[]":
            return ()
        return tuple(
            (Unchanged if "mode" in v else Compare).from_dict(v)
            for v in json.loads(self.checks)
        )

    def intact(self) -> bool:
        return hashlib.sha256(self.body).hexdigest() == self.h


@dataclass(frozen=True)
class Proposal:
    event: Event
    expected: int
    checks: tuple[Compare, ...]
    key: str
    fp: str
    raw: bytes

    @classmethod
    def make(
        cls, event: Event, expected: int, checks: tuple[Compare, ...], raw: bytes
    ) -> Proposal:
        key = contract.receipt_key(event, expected)
        return cls(
            event, expected, checks, key, contract.fingerprint(event, key, checks), raw
        )

    def row(
        self,
        stream: str,
        p: int,
        prev: str,
        at: str,
        prior: Event | None = None,
        required: int = database.PLAIN,
    ) -> Row:
        event = self.event
        r = Row(
            p,
            family_key(event.ref.family),
            self.expected + 1,
            event.event_id,
            self.key,
            self.fp,
            event.operation,
            at,
            model.SCHEMA,
            model.MEANING,
            BUILD,
            canonical(event.ref.to_dict()).encode(),
            str(event.sequence),
            canonical([c.to_dict() for c in self.checks]).encode(),
            digest([v.to_dict() for v in event.parents]),
            hashlib.sha256(self.raw).hexdigest(),
            prev,
            "",
            self.raw,
            contract.classify(event.body, event.provenance, prior),
            required,
        )
        return r._replace(seal=r.checksum(stream))

    def delivery(self, db: sqlite3.Connection, stream: str) -> VersionRef | None:
        binding = stored = None
        for data in db.execute(DELIVERY, (self.event.event_id, self.key)):
            row = Row(*data)
            if row.eid == self.event.event_id:
                binding = row.idem
            if row.idem == self.key:
                stored = row
        contract.check_delivery(
            binding, self.key, stored.fp if stored else None, self.fp
        )
        if stored is None:
            return None
        version = stored.envelope(stream)
        require(
            stored.intact()
            and version.ref == self.event.ref
            and version.revision == self.expected + 1,
            "decision_gap",
        )
        return version


# Still a gap for every consumer. Only verify distinguishes its cause.
INHERITED = "decision_ancestor"


@dataclass(slots=True)
class Fact:
    row: Row
    version: VersionRef
    event: Event | None = None
    issue: str | None = None
    expires: str | None = None
    # Earliest retirement anywhere in this graph. Wall time never orders revisions.
    retired: int | None = None
    successor: int | None = None

    def invalid(self, now: str) -> contract.Invalidation | None:
        return contract.invalidation(self.retired, self.expires, now)

    def view(self, requested: RecordRef | VersionRef | None, now: str) -> contract.View:
        if self.event is None or self.issue:
            if self.row.op == "invalidate":
                return contract.View(
                    "invalidated",
                    version=self.version,
                    sequence=int(self.row.seq),
                    invalidation="withdrawn",
                )
            return contract.View(
                "gap",
                version=self.version,
                sequence=int(self.row.seq),
                gaps=("incomplete_history",),
            )
        return contract.as_view(self.event, self.version, requested, self.invalid(now))


def earlier[T: (str, int)](a: T | None, b: T | None) -> T | None:
    if a is None:
        return b
    if b is None:
        return a
    return min(a, b)


def resolve(
    store: contract.Store,
    data: tuple[Any, ...],
    known: dict[int, Fact],
    checks: tuple[Compare, ...] | None = None,
) -> Fact:
    """Fold a position after its parents. Envelope failure cannot be attributed safely."""
    row = Row(*data[:-3])
    successor, edges, previous = data[-3:]
    require(row.prev == (ZERO if row.p == 1 else previous), "decision_gap")
    try:
        require(row.intact(), "decision_payload")
        require(
            row.codec == model.SCHEMA and 0 < row.meaning <= model.MEANING,
            "decision_generation",
        )
        event = model.decode(row.body.decode(), stamp_codec=store.codec)
    except (HarnessError, UnicodeError) as exc:
        issue = exc.code if isinstance(exc, HarnessError) else "decision_payload"
        return Fact(
            row,
            row.envelope(store.root.name),
            issue=issue,
            retired=row.p if row.op == "invalidate" else successor,
            successor=successor,
        )
    version = row.envelope(store.root.name, event.ref)
    fact = Fact(row, version, retired=successor, successor=successor)
    try:
        require(
            event.ref == version.ref
            and event.event_id == row.eid
            and str(event.sequence) == row.seq
            and row.op == event.operation,
            "decision_envelope",
        )
        # A readable body can expose independent faults in a child even when
        # this parent fails its own checks. An issue always blocks use.
        fact.event = event
        require(clock.utc_stamp(clock.parse_utc_stamp(row.at)) == row.at)
        key = contract.receipt_key(event, row.rev - 1)
        require(
            row.idem == key
            and row.fp
            == contract.fingerprint(
                event, key, checks if checks is not None else row.conditions()
            ),
            "decision_identity",
        )
        pins = event.parents
        require(
            digest([v.to_dict() for v in pins]) == row.pins
            and json.loads(edges) == [[i, v.position] for i, v in enumerate(pins)],
            "decision_pins",
        )
        if isinstance(event.body, Withdrawal):
            fact.retired = row.p
        else:
            if isinstance(event.body, Scope):
                fact.expires = event.body.expires
            parents: list[Event] = []
            for pin in pins:
                parent = known.get(pin.position)
                if parent is None or parent.version != pin:
                    raise HarnessError("decision_parent")
                require(
                    pin.position < row.p
                    and (not parent.retired or parent.retired > row.p)
                    and (not parent.expires or parent.expires > row.at),
                    "decision_parent",
                )
                if parent.issue:
                    fact.issue = INHERITED
                if parent.event is not None:
                    parents.append(parent.event)
                else:
                    require(bool(parent.issue), "decision_parent")
                fact.retired = earlier(fact.retired, parent.retired)
                fact.expires = earlier(fact.expires, parent.expires)
            # Reapply today's parent and issuer rules at the original publication time.
            contract.check_authority(event, row.at, parents)
        minimum = required_profile(
            event,
            (known[pin.position].row for pin in pins),
            store.codec,
        )
        require(row.requirement >= minimum, "decision_classification")
        base = contract.classify(event.body)
        require(
            row.tag in contract.CAUSE
            and contract.signal(event.body) == contract.CAUSE[row.tag]
            and (
                row.tag == base
                if base != "changed" or row.rev == 1
                else row.tag
                in (
                    ("same", "changed")
                    if isinstance(event.body, model.Claim)
                    else ("repeat", "same", "changed")
                )
            ),
            "decision_classification",
        )
    except HarnessError as exc:
        fact.issue = exc.code
    except ValueError, TypeError, KeyError, OverflowError, RecursionError:
        fact.issue = "decision_payload"
    return fact


def profile(row: Row) -> int:
    if (row.codec, row.meaning) != (
        database.VALIDATED_CODEC,
        database.VALIDATED_MEANING,
    ):
        return database.UNPROVED
    return row.requirement


def required_profile(
    event: Event, parents: Iterable[Row], codec: model.PublicationCodec | None
) -> int:
    """Certify standard PublicationStamp records at admission; opaque codecs stay unproved."""
    need = max((profile(r) for r in parents), default=database.PLAIN)
    if isinstance(event.body, model.Observation) and event.body.publication is not None:
        stamp = event.body.publication
        if (
            codec is not publication.PublicationStamp
            or type(stamp) is not publication.PublicationStamp
        ):
            return database.UNPROVED
        need = max(need, database.STAMP)
    return need


def _change(fact: Fact) -> contract.PinChange:
    assert fact.event is not None
    body = fact.event.body
    return contract.PinChange(
        fact.version,
        contract.CAUSE[fact.row.tag],
        body.reason if isinstance(body, Withdrawal) else None,
    )


def _interval(
    fact: Fact,
    positions: list[int],
    facts: dict[int, Fact],
    allowed: int,
    witnesses: dict[contract.PinClass, contract.PinChange],
) -> VersionRef | None:
    """Select only this pin's evidence. No unrequested neighbor can change it."""
    row = fact.row
    if not positions:
        return None
    head = max(positions)
    if head <= row.p:
        return None
    first = facts.get(fact.successor) if fact.successor else None
    if (
        first is None
        or first.row.f != row.f
        or first.row.rev != row.rev + 1
        or first.row.p <= row.p
        or first.row.p > head
    ):
        raise HarnessError("decision_gap")
    if first.issue or first.event is None or fact.event is None:
        return first.version
    try:
        contract.check_order(
            first.event, fact.version, int(row.seq), row.op == "invalidate"
        )
        require(
            contract.classify(first.event.body, first.event.provenance, fact.event)
            == first.row.tag,
            "decision_classification",
        )
    except HarnessError:
        return first.version
    for p in (first.row.p, *positions):
        if p < first.row.p:
            continue
        selected = facts.get(p)
        if selected is None or selected.row.f != row.f:
            raise HarnessError("decision_gap")
        if selected.issue or selected.event is None:
            return selected.version
        if p != first.row.p and p != head and profile(selected.row) > allowed:
            return selected.version
        tag = selected.row.tag
        if tag not in witnesses or witnesses[tag].version.position < p:
            witnesses[tag] = _change(selected)
    return None


def _proofs(
    facts: dict[int, Fact],
    pinned: set[int],
    markers: dict[str, list[int]],
    now: str,
    allowed: int,
) -> tuple[dict[int, contract.PinFate], dict[int, VersionRef]]:
    """One fold of distinct original pins in parent-before-child order."""
    result: dict[int, contract.PinFate] = {}
    unknown: dict[int, VersionRef] = {}
    for pos, fact in facts.items():
        if pos not in pinned:
            continue
        event = fact.event
        if event is None or (fact.issue and fact.issue != INHERITED):
            unknown[pos] = fact.version
            continue
        missing = next((v for v in event.parents if v.position not in result), None)
        if missing:
            if missing.position in unknown:
                unknown[pos] = unknown[missing.position]
            continue
        if fact.issue:
            unknown[pos] = fact.version
            continue
        parents = tuple(result[pin.position] for pin in event.parents)
        dependency = contract.strongest(
            change
            for parent in parents
            for change in (parent.interruption, parent.worst, parent.dependency)
        )
        witnesses: dict[contract.PinClass, contract.PinChange] = {}
        try:
            blocked = _interval(
                fact, markers.get(fact.row.f, []), facts, allowed, witnesses
            )
        except HarnessError:
            continue
        if blocked:
            unknown[pos] = blocked
            continue
        first = worst = None
        if witnesses:
            assert fact.successor is not None
            first = _change(facts[fact.successor])
            worst = (
                contract.strongest(
                    c for c in witnesses.values() if c.cause != "replaced"
                )
                or first
            )
        interruption = contract.strongest(
            c for c in (_change(fact), worst, dependency) if c and c.cause != "replaced"
        )
        result[pos] = contract.PinFate(
            fact.version,
            event,
            first,
            worst,
            isinstance(event.body, Scope) and event.body.expires <= now,
            parents,
            dependency,
            interruption,
            tuple(sorted(witnesses.items())),
        )
    return result, unknown


@dataclass
class Snapshot:
    heads: dict[str, int | None]
    facts: dict[int, Fact]
    pinned: set[int]
    markers: dict[str, list[int]]
    allowed: int

    @classmethod
    def read(
        cls,
        db: sqlite3.Connection,
        store: contract.Store,
        families: Iterable[Family],
        pins: Iterable[VersionRef] = (),
    ) -> Snapshot:
        roots: dict[str, list[int]] = {family_key(f): [] for f in set(families)}
        for pin in set(pins):
            roots[family_key(pin.ref.family)].append(pin.revision)
        pinned: set[int] = set()
        markers: dict[str, list[int]] = {}
        heads: dict[str, int | None] = {}
        data: dict[int, tuple[Any, ...]] = {}
        params = {
            "zero": ZERO,
            "stream": store.root.name,
            "families": canonical(roots),
        }
        hi = 0
        try:
            rows = db.execute(SNAPSHOT, params)
        except sqlite3.OperationalError:
            meta = db.execute("SELECT fmt FROM meta WHERE id=1").fetchone()
            if meta is not None and meta[0] != FORMAT:
                raise database.StorageError("decision_format") from None
            raise
        for key, p, hi, *raw in rows:
            if key == "+":
                pinned.add(p)
            elif key is not None and key.startswith("!"):
                markers.setdefault(key[1:], []).append(p)
            elif key is not None:
                heads[key] = p
            elif raw[0] is not None:
                require(raw[0] == p and p <= hi, "decision_gap")
                data[p] = tuple(raw)
        if heads.keys() != roots.keys():
            database.boundary(db, store.root.name)
            raise HarnessError("decision_gap")
        facts: dict[int, Fact] = {}
        for p in sorted(data):
            try:
                facts[p] = resolve(store, data[p], facts)
            except (
                HarnessError,
                ValueError,
                TypeError,
                KeyError,
                OverflowError,
                RecursionError,
            ):
                # No trusted version. Hold only lookups whose proof needs p.
                continue
        allowed = database.PLAIN
        if (model.MEANING, model.SCHEMA) != (
            database.VALIDATED_MEANING,
            database.VALIDATED_CODEC,
        ):
            allowed = -1
        elif markers and store.codec is publication.PublicationStamp:
            # Standard publication stamps require zone data at admission; later
            # zone-data drift appears when a row is decoded or verified.
            try:
                clock.zone("UTC")
            except HarnessError:
                allowed = database.PLAIN
            else:
                allowed = database.STAMP
        return cls(heads, facts, pinned, markers, allowed)

    def views(
        self, requests: Iterable[tuple[Family, RecordRef | VersionRef | None]], now: str
    ) -> tuple[contract.View, ...]:
        proofs, unknown = _proofs(
            self.facts, self.pinned, self.markers, now, self.allowed
        )
        views: list[contract.View] = []
        for family, requested in requests:
            try:
                head = self.head(family)
            except HarnessError:
                views.append(contract.gap("incomplete_history"))
                continue
            if head is None:
                views.append(contract.View("missing"))
                continue
            view = head.view(requested, now)
            if isinstance(requested, VersionRef):
                fate = proofs.get(requested.position)
                if fate is None or fate.pin != requested:
                    # Even a damaged original cannot erase a published withdrawal.
                    view = contract.View(
                        "gap",
                        version=head.version,
                        sequence=int(head.row.seq),
                        invalidation=view.invalidation
                        if head.row.op == "invalidate"
                        else None,
                        gaps=("incomplete_history",),
                        unproved=unknown.get(requested.position)
                        if (original := self.facts.get(requested.position))
                        and original.version == requested
                        else None,
                    )
                else:
                    view = contract.with_fate(view, fate)
            views.append(view)
        return tuple(views)

    def head(self, family: Family) -> Fact | None:
        p = self.heads[family_key(family)]
        if p is None:
            return None
        fact = self.facts.get(p)
        if fact is None or fact.version.ref.family != family:
            raise HarnessError("decision_gap")
        return fact

    def recheck(self, db: sqlite3.Connection, proposal: Proposal) -> None:
        # All named heads participate in CAS. Only required-live pins depend
        # on the old ancestry still being current.
        wanted = self.heads.copy()
        live = [p.ref.family for p in proposal.event.parents]
        live.extend(c.family for c in proposal.checks if not isinstance(c, Unchanged))
        stack = [fact for f in live if (fact := self.head(f)) is not None]
        seen: set[int] = set()
        while stack:
            fact = stack.pop()
            if fact.row.p in seen:
                continue
            seen.add(fact.row.p)
            require(
                not fact.issue and not fact.retired and fact.event is not None,
                "decision_conflict",
            )
            assert fact.event
            wanted[fact.row.f] = fact.row.p
            stack.extend(self.facts[pin.position] for pin in fact.event.parents)
        actual = dict(db.execute(RECHECK, (canonical(list(wanted)),)))
        require(actual == wanted, "decision_conflict")
