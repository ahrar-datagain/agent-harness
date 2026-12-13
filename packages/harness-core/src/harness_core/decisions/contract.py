"""Rules shared by decision stores. Backend code supplies facts from one snapshot."""

import datetime as dt
import json
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Literal, cast, get_args

from harness_core import clock as clocks
from harness_core import files, leak, paths
from harness_core.errors import HarnessError

from .model import (
    Action,
    Claim,
    Event,
    Family,
    Kind,
    Observation,
    ObservationStatus,
    PremiseCheckpoint,
    Provenance,
    PublicationCodec,
    Record,
    RecordRef,
    Scope,
    VersionRef,
    Withdrawal,
    encode,
    require,
)
from .storage import (
    Compare,
    Unchanged,
    digest,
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
    "missing_history_index",
    "decision_format",
    "decision_sqlite_version",
    "extent",
    "incomplete_history",
    "unreadable",
]


ViewStatus = Literal["missing", "gap", "current", "held", "invalidated"]


PinCause = Literal["replaced", "failed", "withdrawn"]


Invalidation = Literal[
    "revoked",
    "superseded",
    "wrong_owner",
    "missing_identity",
    "failed_condition",
    "wider_scope",
    "expired",
    "changed_input",
    "contrary_observation",
    "new_constraint",
    "reader_rejection",
    "wrong_scope",
    "missing_artifact",
    "unknown_capability",
    "failed_producer",
    "intervening_change",
    "stale_observation",
    "stale_dependency",
    "wrong_revision",
    "open_blocker",
    "skipped_case",
    "invalid_proof",
    "withdrawn",
    "failed",
]

PinClass = Literal[
    "repeat",
    "same",
    "changed",
    "released",
    "release_failed",
    "reserved",
    "unresolved",
    "withdrawal",
    "retracted",
    "failed",
]

# "released" is the ordinary end of an assignment. Its legacy PinCause
# projection ("withdrawn") is the cautious side so readers that inspect only
# the three legacy causes stop rather than pass; a reader that should accept
# an ordinary end asks PinFate.witness / PinFate.witnesses.
CAUSE: MappingProxyType[PinClass, PinCause] = MappingProxyType(
    {
        "repeat": "replaced",
        "same": "replaced",
        "changed": "replaced",
        "released": "withdrawn",
        "release_failed": "withdrawn",
        "reserved": "failed",
        "unresolved": "failed",
        "withdrawal": "withdrawn",
        "retracted": "withdrawn",
        "failed": "failed",
    }
)


@dataclass(frozen=True, slots=True)
class PinChange:
    version: VersionRef
    cause: PinCause
    reason: str | None = None

    def __post_init__(self) -> None:
        require(self.cause in get_args(PinCause))


def classify(
    body: Record | Withdrawal,
    origin: Provenance | None = None,
    prior: Event | None = None,
) -> PinClass:
    """One admission rule.

    A "repeat" is a record carried word for word under a new parent: only the
    recorder's run and that single parent may differ. An observation measured
    again with a later observed_at, a publication observation (whose event_id
    must change), or a Claim with a different parent is "changed", never
    "repeat" or "same".
    """
    if isinstance(body, Withdrawal):
        return "withdrawal"
    if isinstance(body, Observation):
        if body.assignment:
            phase = body.assignment.phase
            if phase == "released":
                return (
                    "released"
                    if body.outcome == ObservationStatus.OK
                    else "release_failed"
                )
            if phase in ("reserved", "unresolved"):
                return phase
        if body.outcome != ObservationStatus.OK:
            return "failed"
    elif isinstance(body, Claim) and body.status != "supported":
        return "retracted" if body.status == "withdrawn" else "failed"
    elif isinstance(body, PremiseCheckpoint) and body.action_taken != "proceed":
        return "retracted" if body.action_taken == "withdraw" else "failed"
    if (
        prior is None
        or origin is None
        or type(prior.body) is not type(body)
        or replace(prior.provenance, run=origin.run) != origin
    ):
        return "changed"
    # Wire equality also covers all nested fields of the publication protocol.
    before, after = prior.body.to_dict(), body.to_dict()
    if before == after:
        return "same"
    if isinstance(body, (Observation, PremiseCheckpoint, Scope)):
        before["parent"] = after["parent"]
        if before == after:
            return "repeat"
    return "changed"


def signal(body: Record | Withdrawal) -> PinCause:
    """The original record has no predecessor in its own open interval."""
    return CAUSE[classify(body)]


def strongest(changes: Iterable[PinChange | None]) -> PinChange | None:
    """Use the latest witness for equally severe events on different paths."""
    return max(
        (c for c in changes if c is not None),
        key=lambda c: (c.cause == "withdrawn", c.cause == "failed", c.version.position),
        default=None,
    )


@dataclass(frozen=True, slots=True)
class PinFate:
    """Proof for an exact historical pin, never authority for a new effect.

    First and worst describe later revisions only. Parents follow the original
    event in pin order and share subgraphs. Expiry is the original scope's own.
    "released" is the ordinary end of an assignment; its legacy PinCause
    ("withdrawn") is the cautious side, and a reader that should accept an
    ordinary end asks witness() / witnesses. Bounded reads check the sealed
    class and decoding requirement on every row they decode; rows that a
    bounded read does not decode (including an interior row shadowed in the
    index by a later row of the same sealed profile and class) are taken as
    stored, and only verify() proves them. A named zone's publication stamp is
    certified as it was validated when admitted; later changes of zone data
    show up when that row is decoded or verified.
    """

    pin: VersionRef
    original: Event = field(repr=False)
    first: PinChange | None
    worst: PinChange | None
    expired: bool
    parents: tuple[PinFate, ...] = field(repr=False, compare=False)
    dependency: PinChange | None
    interruption: PinChange | None
    witnesses: tuple[tuple[PinClass, PinChange], ...] = ()

    def witness(self, kind: PinClass) -> PinChange | None:
        """Latest event of this class strictly after the pin through the read tip."""
        require(kind in CAUSE)
        return next((change for tag, change in self.witnesses if tag == kind), None)

    @property
    def scope_ended(self) -> bool:
        """Only an ordinary expiry or uninterrupted renewal of this scope."""
        return (
            isinstance(self.original.body, Scope)
            and self.interruption is None
            and (self.expired or self.first is not None)
        )


@dataclass(frozen=True)
class View:
    """A head projection with optional history for an exact pin.

    Missing, current and held normally have no invalidation. A withdrawn
    head has no body and uses its recorded kind-specific reason (which can
    itself be expired or superseded), or withdrawn if only the envelope is
    readable. Otherwise stale_dependency means a parent changed, ahead of
    expired for a clock expiry. A mismatched reference can be superseded.
    For an exact older pin, failed or withdrawn records the adverse interval
    even after reissue. Use the bound fate for its witnesses. A gap always
    holds, even if a withdrawal reason survived. Unproved identifies the
    blocking version only when its identity is trustworthy.
    """

    status: ViewStatus
    record: Record | None = None
    version: VersionRef | None = None
    sequence: int | None = None
    provenance: Provenance | None = None
    invalidation: Invalidation | None = None
    gaps: tuple[GapReason, ...] = ()
    trust: Literal["advisory"] = "advisory"
    # Equality compares the head projection, as for a family-only request.
    # Consumers of historical evidence must check the bound pin separately.
    fate: PinFate | None = field(default=None, repr=False, compare=False)
    unproved: VersionRef | None = None

    def __post_init__(self) -> None:
        require(
            self.invalidation is None
            or (
                type(self.invalidation) is str
                and self.invalidation in get_args(Invalidation)
            )
        )
        require(type(self.status) is str and self.status in get_args(ViewStatus))
        require(
            all(type(reason) is str and reason in GAP_REMEDIES for reason in self.gaps)
        )
        require((self.status == "gap") == bool(self.gaps) and self.trust == "advisory")


type Precondition = tuple[Family, int] | tuple[Family, int, Literal["unchanged"]]


def with_fate(head: View, fate: PinFate) -> View:
    """Preserve the head projection, but do not describe an adverse interval as renewal."""
    reason = head.invalidation
    if head.version != fate.pin and head.record is not None and not head.gaps:
        if fate.worst and fate.worst.cause != "replaced":
            reason = fate.worst.cause
        elif fate.dependency and fate.dependency.cause != "replaced":
            reason = "stale_dependency"
    return replace(head, fate=fate, invalidation=reason)


def comparisons(conditions: Sequence[Precondition]) -> tuple[Compare | Unchanged, ...]:
    """Two fields require a usable head. A third field can request revision only."""
    return tuple(
        Compare(*item) if len(item) == 2 else Unchanged(*item) for item in conditions
    )


def compare_revision(expected: int, current: int) -> None:
    require(expected == current, "decision_conflict")


def receipt_key(event: Event, expected: int) -> str:
    return digest([event.ref.to_dict(), event.operation, expected, event.sequence])


def fingerprint(event: Event, key: str, checks: tuple[Compare, ...]) -> str:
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
            key,
            body,
            event.provenance.to_dict(),
            [c.to_dict() for c in checks],
        ]
    )


GAP_REMEDIES = MappingProxyType(
    {
        "busy": "retry_later",
        "dirty_preparing": "rebuild",
        "missing_validity_entry": "rebuild",
        "missing_marker": "reconcile_history",
        "missing_history_index": "reconcile_history",
        "decision_format": "use_compatible_store",
        "decision_sqlite_version": "use_sqlite_3_51_3_or_later",
        "extent": "reconcile_history",
        "incomplete_history": "reconcile_history",
        "unreadable": "investigate",
    }
)


def gap(reason: GapReason) -> View:
    require(reason in GAP_REMEDIES)
    return View("gap", gaps=(reason,))


def check_delivery(
    binding: str | None, key: str, stored: str | None, submitted: str
) -> None:
    require(binding is None or binding == key, "decision_event_reused")
    if stored is None:
        require(binding is None, "decision_gap")
    else:
        require(stored == submitted, "decision_conflict")


def check_transition(
    event: Event,
    prior: VersionRef | None,
    previous_sequence: int,
    withdrawn: bool,
    now: str,
    invalid: Callable[[tuple[VersionRef, ...]], str | None],
    lookup: Callable[[VersionRef], Event],
) -> None:
    check_order(event, prior, previous_sequence, withdrawn)
    if not isinstance(event.body, Withdrawal):
        require(invalid(event.parents) is None, "decision_conflict")
        check_authority(event, now, (lookup(pin) for pin in event.parents))


def check_order(
    event: Event, prior: VersionRef | None, previous_sequence: int, withdrawn: bool
) -> None:
    if prior is not None:
        require(
            event.sequence > previous_sequence
            and event.ref.key.scope_revision >= prior.ref.key.scope_revision,
            "decision_conflict",
        )
        if withdrawn or isinstance(event.body, Scope):
            require(
                event.ref.key.scope_revision > prior.ref.key.scope_revision
                and not isinstance(event.body, Withdrawal),
                "decision_conflict",
            )
    if isinstance(event.body, Withdrawal):
        require(prior is not None and prior.ref == event.ref, "decision_conflict")


def check_authority(event: Event, now: str, parents: Iterable[Event]) -> None:
    """Check all readable parents. Only history inspection has blocked pins."""
    body = event.body
    if isinstance(body, Claim) and event.ref.key.action in (
        "approve",
        "approve_unit",
        "release",
    ):
        for dependency in parents:
            require(
                not isinstance(dependency.body, Observation)
                or dependency.body.subject != "watch",
                "decision_authority",
            )
    if isinstance(body, Scope):
        require(body.expires > now, "decision_conflict")
        for parent in parents:
            require(
                parent.provenance.source in ("person", "policy", "delegation")
                and isinstance(parent.body, Scope)
                and (event.provenance.actor, event.provenance.role)
                == (parent.body.actor, parent.body.role)
                and body.narrows(parent.body),
                "decision_authority",
            )


def invalidation(
    retired: int | None, expires: str | None, now: str
) -> Invalidation | None:
    """A changed dependency takes precedence over expiry, in any traversal order."""
    if retired is not None:
        return "stale_dependency"
    if expires is not None and expires <= now:
        return "expired"
    return None


def as_view(
    event: Event,
    v: VersionRef,
    requested: RecordRef | VersionRef | None,
    reason: Invalidation | None,
    gaps: tuple[GapReason, ...] = (),
) -> View:
    body = event.body
    if isinstance(body, Withdrawal):
        reason = cast(Invalidation, body.reason)
        current: Record | None = None
    else:
        current = body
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
    return View(
        "gap" if gaps else "invalidated" if reason else "held" if held else "current",
        current,
        v,
        event.sequence,
        event.provenance,
        reason,
        gaps,
    )


# Prior shared read lock trial, 200 durable writes with one reader, p99 893867386 ns.
# Twice that is now only the caller-overridable deadline for rechecking a raced
# snapshot or waiting out SQLite recovery. Readers never enter writer admission.
READ_BUDGET = 2 * 893867386 / 1e9


class Store(ABC):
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

    def exists(self) -> bool:
        return all(
            safe_dir(path)
            for path in (self.paths.state, self.paths.decisions_dir, self.root)
        )

    def _init(self) -> None:
        existed = self.exists()
        files.ensure_private_dir(self.root, base=self.paths.state)
        if not existed:
            for path in (self.root.parent, self.paths.state, self.paths.state.parent):
                sync(path, directory=True)

    @abstractmethod
    def _read(
        self,
        requests: Sequence[tuple[Family, RecordRef | VersionRef | None]],
        timeout_s: float,
    ) -> tuple[View, ...]: ...

    @abstractmethod
    def append(
        self,
        event: Event,
        *,
        expected_revision: int,
        preconditions: Sequence[Precondition] = (),
    ) -> Receipt: ...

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
        self, versions: Sequence[VersionRef | Family], *, timeout_s: float = READ_BUDGET
    ) -> tuple[View, ...]:
        """A Family asks for the actual head, including absence, in this same snapshot."""
        requests: list[tuple[Family, VersionRef | None]] = []
        for item in versions:
            if isinstance(item, Family):
                requests.append((item, None))
            else:
                self._scope(item.ref)
                requests.append((item.ref.family, item))
        require(bool(requests), "decision_empty_batch")
        return self._read(requests, timeout_s)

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
