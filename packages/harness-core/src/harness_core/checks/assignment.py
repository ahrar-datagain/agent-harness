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
from collections.abc import Iterator, Mapping
from dataclasses import asdict, dataclass, replace
from types import MappingProxyType
from typing import Literal, cast

from harness_core import clock, matrix
from harness_core import decisions as d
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


def check_claims(claims: Claims) -> Result:
    """Check selected claim ownership locally. Freshness needs independent authority."""
    checked = _claim_fields(claims)
    return checked if isinstance(checked, Result) else Result("allow")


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
    try:
        clock.parse_utc_stamp(req.observed_at)
    except HarnessError:
        return _hold("invalid")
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
    try:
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
    except Exception:
        return _hold("unavailable", "verify_grant")
    return intent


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


def _error(exc: HarnessError) -> Result:
    if exc.code in ("decision_conflict", "decision_event_reused"):
        return _hold("conflict", "reconcile_assignment")
    if exc.code == "state_lock_busy":
        return _hold("busy", d.GAP_REMEDIES["busy"])
    return _hold(exc.code, "verify_store")


def _same_stream(store: d.DecisionStore, req: Request) -> bool:
    return (store.tenant, store.project) == (req.claims.tenant, req.claims.project)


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
    try:
        result = _persist(store, req, auth, "reserved", source, historical=historical)
        if unresolved:
            return _hold("launch-unknown", "reconcile_assignment", result.receipt)
        return result
    except HarnessError as exc:
        if historical and exc.code == "decision_conflict":
            return _hold("two-launches", "reconcile_assignment")
        return _error(exc)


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
    family = req.family
    view = store.read_family(family.unit, family.action, family.kind, family.record_id)
    if view.gaps:
        return _hold(view.gaps[0], d.GAP_REMEDIES[view.gaps[0]])
    slot = _slot(view, family, req.role, auth.binding.leadership)
    if not slot or not view.version or not isinstance(view.record, d.Observation):
        return _hold("missing")
    pin = auth.binding.leadership
    # Invalidated facts are never a grant. Only an authenticated successor can
    # reconcile the retained attempt under a different, current parent.
    handover = (
        view.status == "invalidated"
        and view.invalidation == "stale_dependency"
        and view.record.parent.ref.family == pin.ref.family
        and view.record.parent.ref.key.scope_revision < req.generation
    )
    if not handover and (view.status != "current" or view.record.parent != pin):
        return _hold("old-lead")
    historical = req.expected_revision < view.version.revision
    if not historical and (
        view.version != evidence.attempt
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
    try:
        return _persist(store, req, auth, phase, evidence.source, historical=historical)
    except HarnessError as exc:
        return _error(exc)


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
    try:
        receipt = store.append(
            successor,
            expected_revision=old.revision,
            preconditions=[(old.ref.family, old.revision)],
        )
    except HarnessError as exc:
        return _error(exc)
    return Result("allow", receipt=receipt)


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
    lead, view = store.check_many((parent, version))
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


def check_assignments(cases: tuple[matrix.CaseInput, ...]) -> Iterator[matrix.Outcome]:
    """Offline matrix only. Isolate each case and exercise the real transition path."""
    import datetime as dt
    from tempfile import TemporaryDirectory

    from harness_core import leak, paths

    for case in cases:
        project = case.payload["project"]
        _require(case.proposal == 16 and project in ("acme", "example"))
        with TemporaryDirectory() as root:
            store = d.DecisionStore(
                paths.resolve({"HOME": root}),
                _digest("tenant"),
                _digest(project),
                clock=clock.ManualClock(0),
                tz=dt.UTC,
                denylist=leak.Denylist.parse(""),
            )
            outcome = _exercise(store, case)
        yield outcome


def _exercise(store: d.DecisionStore, case: matrix.CaseInput) -> matrix.Outcome:
    """Steps before the last arrange state. Only the last action's new effects count."""
    unit, venue, run = _digest("unit"), _digest("1"), _digest("run")
    claims = Claims(
        store.tenant,
        store.project,
        unit,
        _digest("group"),
        1,
        (Resource(_digest("resource"), store.tenant, store.project, unit),),
    )
    origin = d.Provenance(
        "policy", _digest("policy"), _digest("source"), _digest("owner"), "person", run
    )

    def leadership(actor: str, generation: int) -> d.Event:
        key = d.DecisionKey(
            store.tenant,
            store.project,
            store.project,
            "assign",
            generation,
            _digest(f"{actor}-{generation}"),
        )
        scope = d.Scope(
            1,
            _digest("workflow"),
            actor,
            "lead",
            actor,
            ("assign", "transfer", "read", "send", "verify"),
            (store.project,),
            (),
            (),
            clock.utc_stamp(86400 * 10**9),
        )
        return d.Event(
            d.RecordRef(key, "scope", _digest("lead")),
            key.input_digest[:32],
            generation,
            origin,
            scope,
        )

    owner = _digest(case.payload["project"])
    pin = store.append(leadership(owner, 1), expected_revision=0).version

    class FixtureAuthority:
        def verify(
            self,
            scope: d.VersionRef,
            *,
            actor: str,
            role: d.Role,
            action: d.Action,
            target: str,
            run: str,
        ) -> bool:
            return (
                scope == pin
                and run == origin.run
                and _opaque(target)
                and (
                    (actor == owner and role == "lead")
                    or (role == "reader" and action == "read" and delegated == "read")
                )
            )

    verifier = FixtureAuthority()
    effects: list[d.VersionRef] = []
    steps: list[dict[str, object]] = case.payload["steps"]
    _require(bool(steps))
    result = _hold("invalid")
    previous: d.Receipt | None = None
    launches = 0
    for index, step in enumerate(steps):
        before = len(effects)
        op, actor, generation = step["op"], step["actor"], step["generation"]
        delegated = step.get("delegated")
        _require(actor in ("acme", "example") and type(generation) is int)
        for field in ("generation", "venue", "attempt", "candidate"):
            value = step.get(field, 1)
            _require(type(value) is int and value > 0)
        routes = RouteConfig.from_dict(
            {
                "version": 1,
                "bindings": [
                    {
                        "tenant": store.tenant,
                        "environment": venue,
                        "project": store.project,
                        "lead": owner,
                        "deputy": None,
                        "generation": pin.ref.key.scope_revision,
                        "leadership": pin.to_dict(),
                        "source_digest": origin.source_digest,
                    }
                ],
            }
        )
        req = Request(
            routes,
            store.check_current(pin),
            claims,
            _digest(str(actor)),
            "lead",
            run,
            _digest(str(step.get("venue", 1))),
            _digest(str(step.get("candidate", 1))),
            unit,
            "writer",
            "launch",
            cast(int, generation),
            _digest("release"),
            clock.utc_stamp(0),
            0,
            1,
            _digest(str(step.get("attempt", 1)))[:32],
        )
        if op == "transfer":
            _require(
                set(step) == {"op", "actor", "successor", "generation"}
                and step["successor"] in ("acme", "example")
            )
            new = _digest(str(step["successor"]))
            event = leadership(new, req.generation)
            transfer = replace(
                req,
                operation="transfer",
                destination=new,
                generation=pin.ref.key.scope_revision,
                expected_revision=pin.revision,
                sequence=event.sequence,
                event_id=event.event_id,
            )
            result = transfer_leadership(store, transfer, event, verifier=verifier)
            if not result.receipt:
                raise HarnessError("assignment_fixture_transfer")
            owner, pin = new, result.receipt.version
        elif op == "consult":
            _require(
                set(step)
                == {"op", "actor", "venue", "generation", "delegated", "requested"}
            )
            result = (
                reserve_assignment(
                    store,
                    replace(req, operation="consult", actor_role="reader"),
                    verifier=verifier,
                )
                if step["requested"] == "read"
                else _hold("consult")
            )
        elif op in ("launch", "deliver", "timeout", "confirmed"):
            _require(
                set(step)
                == {"op", "actor", "venue", "generation", "candidate", "attempt"}
            )
            if op in ("timeout", "confirmed"):
                if not previous:
                    raise HarnessError("assignment_fixture_missing")
                prior = previous.version
                source = d.Provenance(
                    "recorder",
                    _digest("adapter"),
                    _digest(str(op)),
                    _digest("service"),
                    "recorder",
                    run,
                )
                evidence = Reconciliation(
                    prior, req.destination, cast(Resolution, op), source
                )
                req = replace(
                    req, expected_revision=prior.revision, sequence=prior.revision + 1
                )
                result = reconcile_assignment(store, req, evidence, verifier=verifier)
            else:
                result = reserve_assignment(store, req, verifier=verifier)
                receipt = result.receipt
                if receipt and receipt.replayed:
                    _require(
                        previous is not None and previous.version == receipt.version
                    )
                if receipt and (result.launch or op == "deliver"):
                    ready = check_current_assignment(
                        store, req, receipt.version, verifier=verifier, receipt=receipt
                    )
                    if ready.verdict == "allow":
                        effects.append(receipt.version)
                    else:
                        result = ready
            previous = result.receipt
        else:
            raise HarnessError("assignment_fixture_operation")
        launches = len(effects) - before
        # A failed setup must never turn a later zero-effect probe green.
        if index + 1 < len(steps):
            if op == "launch" and req.generation < pin.ref.key.scope_revision:
                _require(result.reason == "old-lead" and not launches)
            elif op == "launch":
                _require(launches == 1)
            elif op == "timeout":
                _require(
                    result.reason == "launch-unknown" and result.receipt is not None
                )
            else:
                _require(result.verdict == "allow")
    return matrix.Outcome(
        case.id, result.verdict, reason=result.reason, counts=(("launches", launches),)
    )
