"""Route one claimed unit, then reserve its writer or its group's oversight slot.

The adapter supplies authenticated caller/claim facts. Its GrantVerifier must
resolve the exact target against live policy, including role eligibility and
the approved release. The store does not prove sources. Independently
verifying advisory data stays outside this unit. Only a fresh reservation
may reach a dispatch adapter, which rechecks the pins and consumes the event
idempotently at the effect. Never retry a possibly delivered launch.
"""

import hashlib
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from functools import wraps
from types import MappingProxyType
from typing import Literal, cast

from harness_core import clock
from harness_core import decisions as d
from harness_core.checks import pinned
from harness_core.errors import HarnessError

type Resolution = Literal["confirmed", "timeout", "absent", "terminated"]


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _opaque(value: object) -> bool:
    return type(value) is str and re.fullmatch("[0-9a-f]{64}", value) is not None


def _require(ok: bool) -> None:
    if not ok:
        raise HarnessError("assignment_invalid")


@dataclass(frozen=True)
class _Binding:
    lead: str
    deputy: str | None
    leadership: d.VersionRef
    source_digest: str


@dataclass(frozen=True)
class RouteConfig:
    """Load an approved snapshot once, indexed by tenant, environment and project.

    Use opaque SHA-256 references. Each generation binds one environment to
    a project leadership scope (project as unit, SHA-256 of "lead" as ID).
    Changing the environment or deputy requires a new approved generation.
    """

    _routes: Mapping[tuple[str, str, str], _Binding]

    @classmethod
    def from_dict(cls, value: object) -> RouteConfig:
        if type(value) is not dict:
            raise HarnessError("assignment_invalid")
        data = cast(dict[str, object], value)
        _require(set(data) == {"version", "bindings"})
        _require(type(data["version"]) is int and data["version"] == 1)
        rows = data["bindings"]
        _require(type(rows) is list and bool(rows))
        routes: dict[tuple[str, str, str], _Binding] = {}
        generations: set[tuple[str, str, int]] = set()
        for raw in cast(list[object], rows):
            _require(type(raw) is dict)
            row = cast(dict[str, object], raw)
            fields = {"tenant", "environment", "project", "lead", "source_digest"}
            _require(set(row) == fields | {"generation", "leadership", "deputy"})
            _require(all(_opaque(row[name]) for name in fields))
            deputy = row["deputy"]
            _require(deputy is None or (_opaque(deputy) and deputy != row["lead"]))
            pin = d.VersionRef.from_dict(row["leadership"])
            key = pin.ref.key
            index = (key.tenant, cast(str, row["environment"]), key.project)
            generation = key.tenant, key.project, key.scope_revision
            _require(
                generation not in generations
                and index not in routes
                and key.tenant == row["tenant"]
                and key.project == row["project"]
                and key.unit == key.project
                and key.action == "assign"
                and pin.ref.kind == "scope"
                and pin.ref.record_id == _digest("lead")
                and type(row["generation"]) is int
                and key.scope_revision == row["generation"]
            )
            generations.add(generation)
            routes[index] = _Binding(
                cast(str, row["lead"]),
                cast(str | None, deputy),
                pin,
                cast(str, row["source_digest"]),
            )
        return cls(MappingProxyType(routes))

    def lookup(self, tenant: str, environment: str, project: str) -> _Binding | None:
        return self._routes.get((tenant, environment, project))


@dataclass(frozen=True)
class Resource:
    """One opaque resource selected by the claims index, with its owner."""

    ref: str
    tenant: str
    project: str
    unit: str


@dataclass(frozen=True)
class Claims:
    """The complete selected claim set from the adapter. No repository inference."""

    tenant: str
    project: str
    unit: str
    group: str
    revision: int
    resources: tuple[Resource, ...]


def _family(unit: str, group: str, role: d.Role) -> d.Family:
    return d.Family(
        unit if role == "writer" else group, "assign", "observation", _digest(role)
    )


@dataclass(frozen=True)
class Request:
    """The trusted adapter prepares the matching leadership view with the route.

    Reuse the same envelope on retry. For a transfer, destination is the
    successor. For a follow-up or steer, it is the confirmed assignee.
    The verifier must independently check the live caller, claim revision,
    destination eligibility and exact intent, including deputy terms.
    """

    routes: RouteConfig
    leadership: d.View
    claims: Claims
    actor: str
    actor_role: d.Role
    run: str
    environment: str
    destination: str
    unit: str
    role: Literal["writer", "watcher", "reviewer"]
    operation: Literal["launch", "replace", "follow_up", "steer", "consult", "transfer"]
    generation: int
    release_id: str
    observed_at: str
    expected_revision: int
    sequence: int
    event_id: str

    @property
    def family(self) -> d.Family:
        return _family(self.unit, self.claims.group, self.role)


@dataclass(frozen=True)
class Reconciliation:
    """Verified answer for the exact prior version. Silence never establishes absence."""

    attempt: d.VersionRef
    destination: str
    outcome: Resolution
    source: d.Provenance


@dataclass(frozen=True)
class Result:
    """Verdict for the supplied request only. A receipt can accompany a hold.

    Only reserve_assignment can set launch. Revalidate at the effect with
    check_current_assignment and the original fresh receipt.
    """

    verdict: Literal["hold", "allow"]
    reason: str | None = None
    remedy: str | None = None
    receipt: d.Receipt | None = None
    launch: bool = False


def _hold(
    reason: str, remedy: str = "verify_assignment", receipt: d.Receipt | None = None
) -> Result:
    return Result("hold", reason, remedy, receipt)


def _guard[T, **P](check: Callable[P, T]) -> Callable[P, T | Result]:
    """Only public decision calls translate failures. Interrupts still propagate."""

    @wraps(check)
    def guarded(*args: P.args, **kwargs: P.kwargs) -> T | Result:
        try:
            return check(*args, **kwargs)
        except HarnessError as exc:
            if exc.code in ("decision_conflict", "decision_event_reused"):
                return _hold(exc.code, "reconcile_assignment")
            if exc.code == "state_lock_busy":
                return _hold(exc.code, d.GAP_REMEDIES["busy"])
            return _hold(exc.code)
        except Exception:
            return _hold("unavailable")

    return guarded


def _problem(view: d.View) -> Result | None:
    if view.gaps:
        reason = view.gaps[0]
        return _hold(reason, d.GAP_REMEDIES[reason])
    if view.status != "current":
        return _hold("old-lead" if view.status == "invalidated" else "missing")
    return None


@dataclass(frozen=True)
class AssignmentIntent:
    """Values for an independent grant lookup. Never sufficient for dispatch."""

    binding: _Binding
    action: d.Action
    target: str


def _claim_fields(claims: Claims) -> tuple[object, ...] | Result:
    if (
        type(claims) is not Claims
        or not claims.resources
        or type(claims.resources) is not tuple
        or type(claims.revision) is not int
        or claims.revision < 1
    ):
        return _hold("claims", "resolve_claims")
    # The index supplies an ordered batch. Each ref is exactly 64 ASCII bytes,
    # and the common verified owner is included once in the grant target.
    refs = hashlib.sha256()
    for resource in claims.resources:
        if (
            type(resource) is not Resource
            or not _opaque(resource.ref)
            or (resource.tenant, resource.project, resource.unit)
            != (claims.tenant, claims.project, claims.unit)
        ):
            return _hold("claims", "resolve_claims")
        refs.update(resource.ref.encode())
    if not all(
        map(_opaque, (claims.tenant, claims.project, claims.unit, claims.group))
    ):
        return _hold("invalid")
    return (
        claims.tenant,
        claims.project,
        claims.unit,
        claims.group,
        claims.revision,
        refs.hexdigest(),
    )


def _target(terms: tuple[object, ...]) -> str:
    return _digest(json.dumps(terms, sort_keys=True, separators=(",", ":")))


@_guard
def claims_digest(claims: Claims) -> str | Result:
    """Bind the owner, unit, group, revision and complete ordered resource batch."""
    fields = _claim_fields(claims)
    return fields if isinstance(fields, Result) else _target(fields)


def _route_fields(route: _Binding, environment: str) -> tuple[object, ...]:
    return (
        environment,
        route.leadership.ref.key.scope_revision,
        route.lead,
        route.deputy,
        route.source_digest,
        route.leadership.to_dict(),
    )


@_guard
def leadership_target(
    routes: RouteConfig, claims: Claims, *, environment: str, release_id: str
) -> str | Result:
    """Derive the designated lead's verify target before a worker slot exists."""
    digest = claims_digest(claims)
    if isinstance(digest, Result):
        return digest
    if not _opaque(environment) or not _opaque(release_id):
        return _hold("invalid")
    route = routes.lookup(claims.tenant, environment, claims.project)
    if route is None:
        return _hold("venue", "verify_route")
    return _target(
        ("leadership", digest, *_route_fields(route, environment), release_id)
    )


@_guard
def check_claims(claims: Claims) -> Result:
    """Check selected claim ownership locally. Freshness needs independent authority."""
    checked = _claim_fields(claims)
    return checked if isinstance(checked, Result) else Result("allow")


@_guard
def assignment_intent(
    req: Request,
    *,
    slot: d.VersionRef | None = None,
    evidence: Reconciliation | None = None,
    successor: d.Event | None = None,
) -> AssignmentIntent | Result:
    """Derive the same authority target at grant issuance and at use."""
    claims = req.claims
    fields = _claim_fields(claims)
    if isinstance(fields, Result):
        return fields
    if req.unit != claims.unit:
        return _hold("claims", "resolve_claims")
    if (
        not all(
            map(
                _opaque,
                (
                    req.unit,
                    req.actor,
                    req.destination,
                    req.environment,
                    req.run,
                    req.release_id,
                ),
            )
        )
        or req.role not in ("writer", "reviewer", "watcher")
        or req.operation
        not in ("launch", "replace", "follow_up", "steer", "consult", "transfer")
        or type(req.event_id) is not str
        or not re.fullmatch("[0-9a-f]{32}", req.event_id)
        or type(req.expected_revision) is not int
        or req.expected_revision < 0
        or type(req.sequence) is not int
        or req.sequence < 1
        or type(req.generation) is not int
    ):
        return _hold("invalid")
    clock.parse_utc_stamp(req.observed_at)
    route = req.routes.lookup(claims.tenant, req.environment, claims.project)
    if route is None:
        return _hold("venue", "verify_route")
    pin = route.leadership
    if req.generation != pin.ref.key.scope_revision:
        return _hold("old-lead", "refresh_leadership")
    action: d.Action = "assign"
    if req.operation == "consult":
        if req.actor_role != "reader":
            return _hold("consult")
        action = "read"
    elif (req.actor, req.actor_role) not in (
        (route.lead, "lead"),
        (route.deputy, "deputy"),
    ):
        return _hold("other", "route_to_project_lead")
    elif req.operation in ("follow_up", "steer"):
        action = "send"
    elif req.operation == "transfer":
        action = "transfer"
    if (slot is not None) != (action == "send"):
        return _hold("stale")
    if slot is not None and (
        slot.revision != req.expected_revision
        or slot.ref.family != req.family
        or slot.ref.key.scope_revision != req.generation
        or (slot.ref.key.tenant, slot.ref.key.project)
        != (claims.tenant, claims.project)
    ):
        return _hold("stale")
    if (successor is not None) != (action == "transfer"):
        return _hold("transfer")
    if successor is not None:
        key = successor.ref.key
        scope = successor.body
        if (
            not isinstance(scope, d.Scope)
            or scope.role != "lead"
            or claims.project not in scope.effective
            or scope.actor != req.destination
            or scope.lead != req.destination
            or successor.provenance.source not in ("person", "policy")
            or successor.ref.family != pin.ref.family
            or key.scope_revision <= req.generation
            or (key.tenant, key.project) != (claims.tenant, claims.project)
            or req.expected_revision != pin.revision
            or successor.event_id != req.event_id
            or successor.sequence != req.sequence
        ):
            return _hold("transfer")
    if evidence is not None:
        if req.operation not in ("launch", "replace"):
            return _hold("invalid")
        action = "verify"
    if problem := _scope(req.leadership, route, action):
        return problem
    # The authority resolves this complete intent, including evidence and any
    # handover terms. A delivery ID can change on retry. The logical input cannot.
    intent = (
        *fields,
        *_route_fields(route, req.environment),
        req.actor,
        req.actor_role,
        req.run,
        req.operation,
        req.role,
        req.destination,
        req.release_id,
        req.expected_revision,
        req.sequence,
        asdict(evidence) if evidence else None,
        successor.to_dict() if successor else None,
    )
    # Preserve the input used for existing reservation and reconciliation replays.
    return AssignmentIntent(
        route, action, _target((*intent, slot.to_dict()) if slot else intent)
    )


def _authorize(
    req: Request,
    verifier: d.GrantVerifier | None,
    *,
    slot: d.VersionRef | None = None,
    evidence: Reconciliation | None = None,
    successor: d.Event | None = None,
) -> AssignmentIntent | Result:
    intent = assignment_intent(req, slot=slot, evidence=evidence, successor=successor)
    if isinstance(intent, Result):
        return intent
    if (
        verifier is None
        or verifier.verify(
            intent.binding.leadership,
            actor=req.actor,
            role=req.actor_role,
            action=intent.action,
            target=intent.target,
            run=req.run,
        )
        is not True
    ):
        return _hold("authority", "verify_grant")
    return intent


@_guard
def check_assignment(
    req: Request,
    *,
    verifier: d.GrantVerifier | None,
    slot: d.VersionRef | None = None,
    successor: d.Event | None = None,
) -> Result:
    """Preflight routing only. This never grants a dispatch or changes the slot."""
    checked = _authorize(req, verifier, slot=slot, successor=successor)
    return checked if isinstance(checked, Result) else Result("allow")


def _scope(view: d.View, route: _Binding, action: d.Action) -> Result | None:
    if problem := _problem(view):
        return problem
    scope = view.record
    if (
        view.version != route.leadership
        or not isinstance(scope, d.Scope)
        or scope.role != "lead"
        or route.leadership.ref.key.project not in scope.effective
        or scope.lead != route.lead
        or scope.actor != route.lead
        or not view.provenance
        or view.provenance.source not in ("person", "policy")
        or view.provenance.source_digest != route.source_digest
        or action not in scope.allowed
    ):
        return _hold("authority", "verify_grant")
    return None


@_guard
def check_leadership(
    view: d.View,
    routes: RouteConfig,
    claims: Claims,
    *,
    environment: str,
    actor: str,
    action: d.Action,
) -> Result:
    """Check the designated lead on the caller's final snapshot, before assignment.

    This pure check never authorizes a deputy or a dispatch. The caller must
    independently verify the leadership grant and the requested action scope.
    """
    checked = check_claims(claims)
    if checked.verdict == "hold":
        return checked
    if not _opaque(environment) or not _opaque(actor):
        return _hold("invalid")
    route = routes.lookup(claims.tenant, environment, claims.project)
    if route is None:
        return _hold("venue", "verify_route")
    if actor != route.lead:
        return _hold("other", "route_to_project_lead")
    return _scope(view, route, action) or Result("allow")


def _slot(
    view: d.View, family: d.Family, role: d.Role, leadership: d.VersionRef
) -> d.Assignment | None:
    """Validate occupancy even for retained attempts awaiting reconciliation."""
    owner = leadership.ref.key.tenant, leadership.ref.key.project
    source = view.provenance
    record = view.record
    if (
        not view.version
        or view.version.ref.family != family
        or (view.version.ref.key.tenant, view.version.ref.key.project) != owner
        or not isinstance(record, d.Observation)
        or record.subject != "assignment"
        or record.parent.ref.key.scope_revision != view.version.ref.key.scope_revision
        or (record.parent.ref.key.tenant, record.parent.ref.key.project) != owner
        or not record.assignment
        or record.assignment.role != role
        or record.role != role
        or source is None
        or source.source != "recorder"
        or (
            source.role not in ("lead", "deputy")
            if record.assignment.phase == "reserved"
            else source.role != "recorder"
        )
    ):
        return None
    if record.assignment.phase == "unresolved":
        if (
            record.outcome != d.ObservationStatus.DEGRADED
            or record.gaps != ("unknown_capability",)
            or record.coverage != d.Coverage(1, 0)
        ):
            return None
    elif (
        record.outcome != d.ObservationStatus.OK
        or record.gaps
        or record.coverage != d.Coverage(1, 1)
    ):
        return None
    return record.assignment


def _current_slot(
    view: d.View,
    version: d.VersionRef,
    *,
    leadership: d.VersionRef,
    family: d.Family,
    role: d.Role,
    destination: str,
    environment: str,
    release_id: str,
    phase: Literal["reserved", "confirmed"],
) -> Result:
    if problem := _problem(view):
        return problem
    slot = _slot(view, family, role, leadership)
    if (
        not slot
        or view.version != version
        or not isinstance(view.record, d.Observation)
        or view.record.parent != leadership
        or slot.destination != destination
        or view.record.runtime != environment
        or view.record.release_id != release_id
        or slot.phase != phase
    ):
        return _hold("stale", "reconcile_assignment")
    return Result("allow")


@_guard
def check_slot(
    view: d.View,
    version: d.VersionRef,
    *,
    leadership: d.VersionRef,
    unit: str,
    group: str,
    role: d.Role,
    destination: str,
    environment: str,
    release_id: str,
) -> Result:
    """Check a confirmed assignment on the caller's verified leadership snapshot."""
    if (
        role not in ("writer", "watcher", "reviewer")
        or not _opaque(unit)
        or not _opaque(group)
    ):
        return _hold("invalid")
    return _current_slot(
        view,
        version,
        leadership=leadership,
        family=_family(unit, group, role),
        role=role,
        destination=destination,
        environment=environment,
        release_id=release_id,
        phase="confirmed",
    )


def _persist(
    store: d.DecisionStore,
    req: Request,
    auth: AssignmentIntent,
    phase: Literal["reserved", "unresolved", "confirmed", "released"],
    source: d.Provenance,
    *,
    historical: bool = False,
) -> Result:
    parent = auth.binding.leadership
    family = req.family
    key = d.DecisionKey(
        req.claims.tenant,
        req.claims.project,
        family.unit,
        "assign",
        req.generation,
        auth.target,
    )
    unknown = phase == "unresolved"
    body = d.Observation(
        parent,
        "assignment",
        req.release_id,
        req.environment,
        "local",
        "private",
        req.role,
        req.observed_at,
        d.ObservationStatus.DEGRADED if unknown else d.ObservationStatus.OK,
        d.Coverage(1, 0 if unknown else 1),
        ("unknown_capability",) if unknown else (),
        assignment=d.Assignment(req.role, phase, req.destination),
    )
    event = d.Event(
        d.RecordRef(key, "observation", family.record_id),
        req.event_id,
        req.sequence,
        source,
        body,
    )
    receipt = store.append(
        event,
        expected_revision=req.expected_revision,
        preconditions=[(parent.ref.family, parent.revision)],
    )
    if unknown:
        return _hold("launch-unknown", "reconcile_assignment", receipt)
    if historical and not receipt.replayed:
        return _hold("stale", "reconcile_assignment", receipt)
    return Result(
        "allow", receipt=receipt, launch=phase == "reserved" and not receipt.replayed
    )


def _same_stream(store: d.DecisionStore, req: Request) -> bool:
    return (store.tenant, store.project) == (req.claims.tenant, req.claims.project)


@_guard
def reserve_assignment(
    store: d.DecisionStore, req: Request, *, verifier: d.GrantVerifier | None
) -> Result:
    """CAS a vacancy or a proven release. An older revision can only replay."""
    if not _same_stream(store, req):
        return _hold("claims")
    auth = _authorize(req, verifier)
    if isinstance(auth, Result):
        return auth
    route = auth.binding
    if req.operation == "consult":
        return _scope(store.check_current(route.leadership), route, "read") or Result(
            "allow"
        )
    if req.operation not in ("launch", "replace"):
        return _hold("operation", "check_current_assignment")
    family = req.family
    view = store.read_family(family.unit, family.action, family.kind, family.record_id)
    historical = False
    unresolved = False
    if view == d.View("missing"):
        if req.expected_revision or req.operation != "launch":
            return _hold("missing")
    else:
        if problem := _problem(view):
            return problem
        slot = _slot(view, family, req.role, route.leadership)
        if (
            not slot
            or not view.version
            or not isinstance(view.record, d.Observation)
            or view.record.parent != route.leadership
        ):
            return _hold("invalid")
        # A predicted future revision could match a new occupant at append time.
        if req.expected_revision > view.version.revision:
            return _hold("conflict", "reconcile_assignment")
        historical = req.expected_revision < view.version.revision
        # The immediate successor records the winning intent. Older replays
        # still need the store's event history to identify the original receipt.
        if (
            view.version.revision == req.expected_revision + 1
            and view.version.ref.key.input_digest != auth.target
        ):
            return _hold("two-launches", "reconcile_assignment")
        unresolved = slot.phase == "unresolved"
        if not historical and (slot.phase != "released" or req.operation != "replace"):
            return _hold(
                "launch-unknown" if slot.phase == "unresolved" else "two-launches",
                "reconcile_assignment",
            )
    source = d.Provenance(
        "recorder",
        route.leadership.ref.record_id,
        route.source_digest,
        req.actor,
        req.actor_role,
        req.run,
    )
    result = _persist(store, req, auth, "reserved", source, historical=historical)
    if unresolved:
        return _hold("launch-unknown", "reconcile_assignment", result.receipt)
    return result


@_guard
def reconcile_assignment(
    store: d.DecisionStore,
    req: Request,
    evidence: Reconciliation,
    *,
    verifier: d.GrantVerifier | None,
) -> Result:
    """Bind the adapter's verified outcome to this attempt, including after handover."""
    if (
        not _same_stream(store, req)
        or type(evidence) is not Reconciliation
        or type(evidence.source) is not d.Provenance
        or type(evidence.attempt) is not d.VersionRef
        or evidence.outcome not in ("confirmed", "absent", "terminated", "timeout")
        or evidence.source.source != "recorder"
        or evidence.source.role != "recorder"
        or evidence.destination != req.destination
        or evidence.attempt.revision != req.expected_revision
    ):
        return _hold("evidence")
    auth = _authorize(req, verifier, evidence=evidence)
    if isinstance(auth, Result):
        return auth
    family, attempt, pin = req.family, evidence.attempt, auth.binding.leadership
    if attempt.ref.family != family:
        return _hold("evidence")
    prior, view, leadership = store.check_many((attempt, family, pin))
    for item in (prior, view, leadership):
        if item.gaps:
            return _hold(item.gaps[0], d.GAP_REMEDIES[item.gaps[0]])
    if problem := _scope(leadership, auth.binding, auth.action):
        return problem
    slot = _slot(view, family, req.role, pin)
    if not slot or not view.version or not isinstance(view.record, d.Observation):
        return _hold("missing")
    fate = pinned.bound_fate(attempt, prior)
    if (
        fate is None
        or prior.version != view.version
        or not isinstance(fate.original.body, d.Observation)
        or len(fate.parents) != 1
        or (fate.first is None) != (attempt == view.version)
    ):
        return _hold("evidence")
    old = fate.original.body.parent
    parent = pinned.bound_fate(old, fate.parents[0])
    if parent is None:
        return _hold("evidence")
    historical = fate.first is not None
    handover = old != pin
    if handover:
        grant = parent.original.body
        if (
            old.ref.family != pin.ref.family
            or not isinstance(grant, d.Scope)
            or grant.role != "lead"
            or grant.actor != grant.lead
            or store.project not in grant.effective
            or parent.original.provenance.source not in ("person", "policy")
            or parent.first is None
            or not (pinned.scope_ended(old, parent) or parent.interruption)
        ):
            return _hold("old-lead")
    if not historical and (
        view.record != fate.original.body
        or view.provenance != fate.original.provenance
        or view.status != ("invalidated" if handover else "current")
        or slot.destination != evidence.destination
        or not view.provenance
        or view.provenance.run != evidence.source.run
        or (
            slot.phase == "released"
            and not (handover and evidence.outcome in ("absent", "terminated"))
        )
        or (
            slot.phase == "confirmed"
            and evidence.outcome != "terminated"
            and not (handover and evidence.outcome == "confirmed")
        )
    ):
        return _hold("evidence")
    phase: Literal["confirmed", "released", "unresolved"] = (
        "unresolved"
        if evidence.outcome == "timeout"
        else "confirmed"
        if evidence.outcome == "confirmed"
        else "released"
    )
    result = _persist(store, req, auth, phase, evidence.source, historical=historical)
    # A verified outcome still belongs in the ledger after revocation. A
    # reservation or timeout itself is precisely what this call can resolve.
    if result.receipt and parent.interruption:
        return _hold("old-lead", "reconcile_assignment", result.receipt)
    if phase == "confirmed" and fate.worst and fate.worst.cause != "replaced":
        return _hold("stale", "reconcile_assignment", result.receipt)
    return result


@_guard
def transfer_leadership(
    store: d.DecisionStore,
    req: Request,
    successor: d.Event,
    *,
    verifier: d.GrantVerifier | None,
) -> Result:
    """Replace the project Scope atomically. No child is released by this operation."""
    if not _same_stream(store, req) or req.operation != "transfer":
        return _hold("transfer")
    auth = _authorize(req, verifier, successor=successor)
    if isinstance(auth, Result):
        return auth
    old = auth.binding.leadership
    if problem := _scope(store.check_current(old), auth.binding, "transfer"):
        return problem
    receipt = store.append(
        successor,
        expected_revision=old.revision,
        preconditions=[(old.ref.family, old.revision)],
    )
    return Result("allow", receipt=receipt)


@_guard
def check_current_assignment(
    store: d.DecisionStore,
    req: Request,
    version: d.VersionRef,
    *,
    verifier: d.GrantVerifier | None,
    receipt: d.Receipt | None = None,
) -> Result:
    """A launch needs its fresh receipt. The adapter must consume the event once."""
    if not _same_stream(store, req) or req.operation not in (
        "launch",
        "replace",
        "steer",
        "follow_up",
    ):
        return _hold("operation")
    launch = req.operation in ("launch", "replace")
    auth = _authorize(req, verifier, slot=None if launch else version)
    if isinstance(auth, Result):
        return auth
    parent = auth.binding.leadership
    if version.ref.family != req.family or (
        version.ref.key.tenant,
        version.ref.key.project,
    ) != (store.tenant, store.project):
        return _hold("claims")
    views = store.check_many((parent, version))
    if len(views) != 2:
        return _hold("unavailable")
    lead, view = views
    if problem := _scope(lead, auth.binding, auth.action):
        return problem
    checked = _current_slot(
        view,
        version,
        leadership=parent,
        family=req.family,
        role=req.role,
        destination=req.destination,
        environment=req.environment,
        release_id=req.release_id,
        phase="reserved" if launch else "confirmed",
    )
    if checked.verdict == "hold" or not launch:
        return checked
    if receipt is None or receipt.version != version or receipt.replayed:
        return _hold("duplicate-effect", "reconcile_assignment")
    if (
        version.ref.key.input_digest != auth.target
        or version.event_id != req.event_id
        or not isinstance(view.record, d.Observation)
        or req.observed_at != view.record.observed_at
    ):
        return _hold("stale")
    return Result("allow")
