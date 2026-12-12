"""The fixed event envelope and the one-snapshot dependency walk."""

import hashlib
import json
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from importlib.resources import files
from typing import Any, NamedTuple

from harness_core import clock
from harness_core.errors import HarnessError

from . import contract, model
from .database import BOUNDARY, FORMAT, SIGNAL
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

COLUMNS = (
    "p,f,rev,eid,idem,fp,op,at,codec,meaning,build,ref,seq,checks,pins,h,prev,seal,body"
)
FIELDS = ",".join("x." + k for k in COLUMNS.split(","))
# For a walk, the next revision bounds the interval in which the pin was current.
# Count and order pins independently of the recursive walk (including repeated pins).
DETAILS = f"""{FIELDS},
 (SELECT p FROM ev WHERE f=x.f AND rev=x.rev+1),
 (SELECT json_group_array(json_array(ordinal,parent) ORDER BY ordinal) FROM edge WHERE child=x.p),
 (SELECT seal FROM ev WHERE p=x.p-1)"""
HEAD = "SELECT p FROM ev WHERE f=w.value ORDER BY rev DESC LIMIT 1"


def _last(cause: str) -> str:
    # This equality and the index declaration use the same expression.
    return f"""SELECT p FROM ev INDEXED BY pin_changes
     WHERE f=b.f AND ({SIGNAL})='{cause}' AND rev>b.r ORDER BY rev DESC LIMIT 1"""


# Only exact pins need interval evidence. Seek the first successor per pin
# and the last of each adverse class per family. Any later such change is
# in the pin's interval iff the last one is. Follow edges, never siblings.
SNAPSHOT = f"""WITH RECURSIVE
 boundary(stream,fmt,hi,tip,last,seal) AS MATERIALIZED ({BOUNDARY}),
 roots(f,p,revs) AS MATERIALIZED (
   SELECT w.key,(SELECT p FROM ev WHERE f=w.key ORDER BY rev DESC LIMIT 1),w.value
   FROM json_each(:families) w),
 pinned(p) AS MATERIALIZED (
   SELECT x.p FROM roots w CROSS JOIN json_each(w.revs) r
   CROSS JOIN ev x WHERE x.f=w.f AND x.rev=r.value
   UNION SELECT e.parent FROM pinned w CROSS JOIN edge e WHERE e.child=w.p AND e.parent<w.p),
 versions(f,r) AS MATERIALIZED (
   SELECT x.f,x.rev FROM pinned w CROSS JOIN ev x WHERE x.p=w.p),
 changed(f,r) AS MATERIALIZED (
   SELECT v.f,min(v.r) FROM versions v GROUP BY v.f
   HAVING min(v.r)<(SELECT rev FROM ev WHERE f=v.f ORDER BY rev DESC LIMIT 1)),
 witnesses(p) AS MATERIALIZED (
   SELECT p FROM roots WHERE p IS NOT NULL
   UNION ALL SELECT p FROM pinned
   UNION ALL SELECT x.p FROM versions v CROSS JOIN ev x WHERE x.f=v.f AND x.rev=v.r+1
   UNION ALL SELECT (SELECT p FROM ev WHERE f=b.f ORDER BY rev DESC LIMIT 1) FROM changed b
   UNION ALL SELECT ({_last("withdrawn")}) FROM changed b
   UNION ALL SELECT ({_last("failed")}) FROM changed b
   UNION ALL SELECT ({_last("unknown")}) FROM changed b),
 walk(p) AS (
   SELECT p FROM witnesses WHERE p IS NOT NULL
   UNION SELECT e.parent FROM walk w CROSS JOIN edge e WHERE e.child=w.p AND e.parent<w.p),
 need(asked,p) AS (SELECT f,p FROM roots UNION ALL SELECT '+',p FROM pinned
                   UNION ALL SELECT NULL,p FROM walk)
 SELECT n.asked,n.p,b.hi,{DETAILS}
 FROM boundary b CROSS JOIN need n LEFT JOIN ev x ON n.asked IS NULL AND x.p=n.p
 WHERE b.stream=:stream AND b.fmt={FORMAT} AND b.hi=b.last AND b.tip=b.seal"""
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

    def checksum(self, stream: str) -> str:
        return digest(
            [
                "decision.1",
                stream,
                *self[:11],
                self.ref.decode(),
                self.seq,
                self.checks.decode(),
                self.pins,
                self.h,
                self.prev,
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

    def row(self, stream: str, p: int, prev: str, at: str) -> Row:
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

    def invalid(self, now: str) -> str | None:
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
            row.codec == model.SCHEMA and row.meaning > 0,
            "decision_generation",
        )
        event = model.decode(row.body.decode(), stamp_codec=store.codec)
    except (HarnessError, UnicodeError) as exc:
        issue = exc.code if isinstance(exc, HarnessError) else "decision_payload"
        return Fact(
            row,
            row.envelope(store.root.name),
            issue=issue,
            retired=successor,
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
    except HarnessError as exc:
        fact.issue = exc.code
    except ValueError, TypeError, KeyError, OverflowError, RecursionError:
        fact.issue = "decision_payload"
    return fact


def _change(fact: Fact) -> contract.PinChange:
    assert fact.event is not None
    body = fact.event.body
    return contract.PinChange(
        fact.version,
        contract.signal(body),
        body.reason if isinstance(body, Withdrawal) else None,
    )


def _proofs(
    facts: dict[int, Fact], pinned: set[int], now: str
) -> dict[int, contract.PinFate]:
    """One fold of distinct original pins in parent-before-child order."""
    latest: dict[str, Fact] = {}
    unknown: dict[str, int] = {}
    adverse: dict[tuple[str, str], contract.PinChange] = {}
    for fact in facts.values():
        f = fact.row.f
        latest[f] = fact
        if fact.issue or fact.event is None:
            unknown[f] = fact.row.rev
        elif (change := _change(fact)).cause != "replaced":
            adverse[f, change.cause] = change

    result: dict[int, contract.PinFate] = {}
    for pos, fact in facts.items():
        if pos not in pinned or fact.issue or fact.event is None:
            continue
        row = fact.row
        event = fact.event
        family = row.f
        if unknown.get(family, 0) > row.rev or any(
            pin.position not in result for pin in event.parents
        ):
            continue
        parents = tuple(result[pin.position] for pin in event.parents)
        dependency = contract.strongest(
            change
            for parent in parents
            for change in (parent.interruption, parent.worst, parent.dependency)
        )
        first = worst = None
        if latest[family].row.rev > row.rev:
            successor = facts.get(fact.successor) if fact.successor else None
            if (
                successor is None
                or successor.issue
                or successor.event is None
                or successor.row.f != family
                or successor.row.rev != row.rev + 1
                or successor.row.p <= pos
            ):
                continue
            try:
                contract.check_order(
                    successor.event,
                    fact.version,
                    event.sequence,
                    row.op == "invalidate",
                )
            except HarnessError:
                continue
            first = _change(successor)
            worst = first
            for cause in ("withdrawn", "failed"):
                witness = adverse.get((family, cause))
                if witness and witness.version.revision > row.rev:
                    worst = witness
                    break
        interruption = contract.strongest(
            c
            for c in (_change(fact), worst, dependency)
            if c is not None and c.cause != "replaced"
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
        )
    return result


@dataclass
class Snapshot:
    heads: dict[str, int | None]
    facts: dict[int, Fact]
    pinned: set[int]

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
        heads: dict[str, int | None] = {}
        data: dict[int, tuple[Any, ...]] = {}
        params = {
            "zero": ZERO,
            "stream": store.root.name,
            "families": canonical(roots),
        }
        hi = 0
        for key, p, hi, *raw in db.execute(SNAPSHOT, params):
            if key == "+":
                pinned.add(p)
            elif key is not None:
                heads[key] = p
            elif raw[0] is not None:
                require(raw[0] == p and p <= hi, "decision_gap")
                data[p] = tuple(raw)
        require(heads.keys() == roots.keys(), "decision_gap")
        facts: dict[int, Fact] = {}
        for p in sorted(data):
            fact = resolve(store, data[p], facts)
            facts[p] = fact
            if fact.retired is None or fact.retired > hi:
                heads.setdefault(fact.row.f, p)
        return cls(heads, facts, pinned)

    def views(
        self, requests: Iterable[tuple[Family, RecordRef | VersionRef | None]], now: str
    ) -> tuple[contract.View, ...]:
        proofs = _proofs(self.facts, self.pinned, now) if self.pinned else {}
        views: list[contract.View] = []
        for family, requested in requests:
            head = self.head(family)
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

    def recheck(self, db: sqlite3.Connection) -> None:
        actual = dict(db.execute(RECHECK, (canonical(list(self.heads)),)))
        require(actual == self.heads, "decision_conflict")
