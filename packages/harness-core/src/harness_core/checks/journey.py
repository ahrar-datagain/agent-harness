"""Reconcile one private workflow using opaque, independently verified receipts.

This receiver never contacts an application. The operator, private bindings,
source documents and media stay with the private producer. References to low
entropy values must be opaque even to a reader guessing possible values.
"""

import hashlib
from collections.abc import Callable
from dataclasses import dataclass, fields, replace
from functools import wraps
from typing import Literal, Protocol, cast

from harness_core import clock
from harness_core import decisions as d
from harness_core.checks import assignment, coverage, freshness, scope, target
from harness_core.decisions.model import Count, Digest, Fact, Positive, Stamp, canonical
from harness_core.errors import HarnessError


def _public_digest[**P](build: Callable[P, Digest]) -> Callable[P, Digest]:
    """Issuers receive a value-free error. Only the receiver handles private holds."""

    @wraps(build)
    def guarded(*args: P.args, **kwargs: P.kwargs) -> Digest:
        try:
            return build(*args, **kwargs)
        except HarnessError:
            raise
        except Exception:
            raise HarnessError("journey_invalid_request") from None

    return guarded


@dataclass(frozen=True)
class Access(Fact):
    role: Digest
    permissions: Digest
    isolation: Digest


@dataclass(frozen=True)
class ValueSpec(Fact):
    source: Digest
    field: Digest
    scope: Digest
    unit: Digest
    scale: Count
    method: Digest


@dataclass(frozen=True)
class Requirement(Fact):
    case_id: Digest
    flow: Digest
    variant: Digest
    access: Access
    before: Digest
    action: Digest
    visible: Digest
    persisted: Digest
    forbidden: Digest
    refused: Access
    denial: Digest
    value: ValueSpec | None = None
    calculator: Digest | None = None


@dataclass(frozen=True)
class Inventory(Fact):
    source: Literal["map", "manual"]
    reference: Digest
    generation: Positive
    requirements: tuple[Requirement, ...]

    @property
    @_public_digest
    def generation_id(self) -> Digest:
        return _digest("journey-generation/1", (self.reference, self.generation))


@dataclass(frozen=True)
class PrivateQA(Fact):
    target: Digest
    environment: Digest
    runtime: Digest
    mode: d.Mode


@dataclass(frozen=True)
class Plan(Fact):
    """The approved selection. Shards come from the authenticated suite."""

    workflow: Digest
    suite: coverage.CoverageBinding
    private_qa: PrivateQA
    operator: Digest
    operator_role: d.Role
    operator_slot: d.VersionRef
    inventory: Inventory | None


@dataclass(frozen=True)
class JourneyRequest:
    assertion: Digest
    plan: Plan
    freshness: freshness.FreshnessRequest


@dataclass(frozen=True)
class Application(Fact):
    access: Access
    evidence: Digest | None


@dataclass(frozen=True)
class Step(Fact):
    phase: Literal["before", "action", "visible", "reload", "persisted"]
    position: Positive
    value: Digest
    evidence: Digest
    application: Application | None


@dataclass(frozen=True)
class Control(Fact):
    available: bool
    application: Application | None
    scope: Digest | None
    action: Digest | None
    result: Digest | None
    before: Digest | None
    after: Digest | None
    evidence: Digest | None


@dataclass(frozen=True)
class Calculation(Fact):
    """Derive independently of the UI. Compare opaque tokens keyed per batch."""

    spec: ValueSpec
    producer: Digest
    run: Digest
    evidence: Digest
    expected: Digest


@dataclass(frozen=True)
class JourneyReceipt(Fact):
    case_id: Digest
    shard: Digest
    number: Positive
    evidence: Digest | None
    exercise: Digest
    flow: Digest
    variant: Digest
    steps: tuple[Step, ...]
    control: Control | None
    calculation: Calculation | None = None
    displayed: Digest | None = None
    stored: Digest | None = None


@dataclass(frozen=True)
class Walk(Fact):
    """One homogeneous exercise batch. Each row inherits this exact context."""

    revision: Digest
    generation: Positive
    venue: d.Venue
    target: Digest | None
    environment: Digest
    runtime: Digest
    mode: d.Mode
    operator: Digest
    operator_run: Digest
    producer_run: Digest
    observed_at: Stamp
    receipts: tuple[JourneyReceipt, ...]


@dataclass(frozen=True)
class Judgment(Fact):
    pin: d.VersionRef
    observation: d.VersionRef
    actor: Digest
    run: Digest
    accepted: bool


@dataclass(frozen=True)
class JourneyBatch:
    outcome: coverage.CoverageOutcome | None
    walk: Walk | None
    judgment: Judgment | None


class JourneyVerifier(Protocol):
    """Authenticate the whole batch against independent private sources.

    Verify private QA classification and actual destination, approved inventory
    and generation, operator, the exact observation pin, time and digest, every
    exercise and artifact, application-derived effective permissions (including
    overrides) for each step and refused account, and the independent source,
    calculation method, authorship and value lineage. No file is authority.
    """

    def verify(self, request: JourneyRequest, batch: JourneyBatch, /) -> bool: ...


@dataclass(frozen=True)
class Proof(Fact):
    assertion: Digest
    binding: coverage.CoverageBinding
    requirements: Digest
    receipts: Digest
    judgment: Judgment
    observed_at: Stamp


@dataclass(frozen=True)
class JourneyResult:
    verdict: Literal["allow", "hold"]
    status: Literal["complete", "pending", "invalid"]
    reason: str | None = None
    remedy: str | None = None
    cases: tuple[Digest, ...] = ()
    proof: Proof | None = None


class _Hold(Exception):
    def __init__(
        self,
        reason: str,
        *,
        pending: bool = False,
        remedy: str | None = None,
        cases: tuple[Digest, ...] = (),
    ):
        if remedy is None:
            remedy = {
                "private-qa": "verify_private_copy",
                "inventory": "approve_map_or_manual_inventory",
                "control-access": "obtain_refused_account",
                "application": "observe_effective_permissions",
                "wrong-role": "observe_effective_permissions",
                "calculation": "calculate_from_source",
                "wrong-value": "reconcile_with_source",
                "judgment": "obtain_lead_judgment",
                "authority": "verify_grant",
                "unverified": "verify_private_sources",
            }.get(reason, "verify_journey")
        self.result = JourneyResult(
            "hold",
            "pending" if pending else "invalid",
            reason,
            remedy,
            cases,
        )


def _require(ok: bool, reason: str = "invalid") -> None:
    if not ok:
        raise _Hold(reason)


def _known[T](value: T | None, reason: str) -> T:
    if value is None:
        raise _Hold(reason, pending=True)
    return value


def _validate(value: Fact) -> None:
    """Revalidate exact nested types even after bypassed constructors."""
    value.__post_init__()
    for field in fields(value):
        item = getattr(value, field.name)
        if isinstance(item, Fact):
            _validate(item)
        elif type(item) is tuple:
            for part in cast(tuple[object, ...], item):
                if isinstance(part, Fact):
                    _validate(part)


def _digest(tag: str, data: object) -> Digest:
    return hashlib.sha256(canonical((tag, data)).encode()).hexdigest()


@_public_digest
def requirements_digest(plan: Plan) -> Digest:
    _require(type(plan) is Plan)
    return _digest("journey-plan/1", plan.to_dict())


@_public_digest
def receipt_digest(walk: Walk, members: tuple[Digest, ...]) -> Digest:
    """Use approved case order. The receiver separately requires a bijection."""
    _require(type(walk) is Walk and type(members) is tuple)
    data = walk.to_dict()
    rows = dict(
        zip(
            (r.case_id for r in walk.receipts),
            cast(list[object], data["receipts"]),
            strict=True,
        )
    )
    if len(rows) == len(walk.receipts) == len(members) and rows.keys() == set(members):
        data["receipts"] = [rows[k] for k in members]
    return _digest("journey-walk/1", data)


def _assigned(request: JourneyRequest) -> scope.ScopeRequest:
    route = request.freshness.target
    _require(type(route) is target.TargetRequest)
    if type(route.scope) is scope.ScopeRequest:
        return route.scope
    # A lead may read directly, but a journey needs an assigned reader.
    raise _Hold(
        "authority" if type(route.scope) is scope.LeadScopeRequest else "invalid"
    )


@_public_digest
def judgment_target(
    request: JourneyRequest, proof: Proof, leadership: Digest
) -> Digest:
    """Exact grant terms for issuance and verification on the leadership scope."""
    _require(
        type(request) is JourneyRequest
        and type(request.freshness) is freshness.FreshnessRequest
        and type(request.plan) is Plan
        and type(proof) is Proof
        and type(leadership) is str
    )
    read = request.freshness
    assigned = _assigned(request)
    plan = request.plan
    return _digest(
        "journey-judgment/1",
        (
            leadership,
            request.assertion,
            plan.workflow,
            assigned.policy_version,
            assigned.run,
            assigned.assignment_version.to_dict(),
            plan.operator,
            plan.operator_role,
            plan.operator_slot.to_dict(),
            read.inventory.pin.to_dict(),
            read.window.to_dict(),
            read.request_id,
            read.turn,
            read.target.purpose,
            read.target.action,
            read.target.inherited_context,
            [spec.to_dict() for spec in read.expected],
            plan.private_qa.to_dict(),
            plan.suite.to_dict(),
            proof.requirements,
            proof.receipts,
            proof.judgment.to_dict(),
            proof.observed_at,
        ),
    )


def _suite(
    store: d.DecisionStore,
    plan: Plan,
    walk: Walk,
    outcome: coverage.CoverageOutcome | None,
    verifier: coverage.CoverageVerifier | None,
) -> coverage.CoverageOutcome:
    actual = _known(outcome, "coverage")
    _require(type(actual) is coverage.CoverageOutcome)
    binding = actual.binding
    _require(binding is None or type(binding) is coverage.CoverageBinding)
    _require(
        walk.revision == plan.suite.revision
        and (binding is None or binding.revision == plan.suite.revision),
        "wrong-revision",
    )
    result = coverage.verify_coverage(
        plan.suite, actual, verifier=verifier, clock=store.clock
    )
    _require(type(result) is coverage.CoverageOutcome)
    if result.verdict != "allow":
        raise _Hold(result.reason or "coverage", pending=result.status == "pending")
    _require(
        result.status == "complete"
        and result.reason is None
        and not result.issues
        and result.binding == plan.suite,
        "coverage",
    )
    return result


def _join(
    requirements: tuple[Requirement, ...],
    rows: tuple[JourneyReceipt, ...],
    result: coverage.CoverageOutcome,
) -> dict[Digest, JourneyReceipt]:
    required = tuple(r.case_id for r in requirements)
    ids = set(required)
    _require(
        len(ids)
        == len(requirements)
        == len({(r.flow, r.variant, r.access) for r in requirements}),
        "inventory",
    )
    by_id = {r.case_id: r for r in rows}
    _require(
        len(by_id) == len(rows) == len({r.exercise for r in rows})
        and by_id.keys() <= ids,
        "coverage",
    )
    if absent := tuple(k for k in required if k not in by_id):
        raise _Hold("missing-receipt", pending=True, cases=absent)
    if missing := tuple(r.case_id for r in rows if r.evidence is None):
        raise _Hold("evidence", pending=True, cases=missing)
    _require(
        scope.assessed(required, tuple((r.case_id, r.exercise) for r in rows)),
        "coverage",
    )
    _require(
        ids <= result.required
        and ids <= result.executed
        and all(
            ids.isdisjoint(group)
            for group in (
                result.waived,
                result.skipped,
                result.failed,
                result.errors,
                result.retried,
                result.xfailed,
                result.xpassed,
            )
        ),
        "coverage",
    )
    lanes = {gate.lane for gate in result.gates if gate.verdict == "ok"}
    seen: set[Digest] = set()
    for attempt in result.attempts:
        row = by_id.get(attempt.case_id)
        if row is None:
            continue
        _require(
            row.case_id not in seen
            and attempt.outcome == "passed"
            and attempt.shard == row.shard
            and row.shard in lanes
            and attempt.number == row.number == 1
            and attempt.evidence == row.evidence,
            "coverage",
        )
        seen.add(row.case_id)
    _require(seen == ids, "coverage")
    return by_id


def _exercise(rule: Requirement, row: JourneyReceipt, used: set[Digest]) -> None:
    _require((rule.flow, rule.variant) == (row.flow, row.variant), "coverage")
    phases = tuple(s.phase for s in row.steps)
    _require(phases[:2] == ("before", "action"), "static-only")
    _require(phases[2:] == ("visible", "reload", "persisted"), "no-reload")
    before, action, visible, reload, persisted = row.steps
    _require(reload.value == rule.flow, "no-reload")
    _require(action.value == rule.action, "wrong-action")
    _require(
        (before.value, visible.value, persisted.value)
        == (rule.before, rule.visible, rule.persisted),
        "wrong-state",
    )
    pre_reload: set[Digest] = set()
    post_reload: set[Digest] = set()
    for step in row.steps:
        application = _known(step.application, "application")
        observations = (
            post_reload if step.phase in ("reload", "persisted") else pre_reload
        )
        observations.add(_known(application.evidence, "application"))
        _require(application.access == rule.access, "wrong-role")
    _require(pre_reload.isdisjoint(post_reload), "wrong-role")
    scopes = pre_reload | post_reload
    evidence = {row.exercise, _known(row.evidence, "evidence")}
    evidence.update(step.evidence for step in row.steps)
    _require(len(evidence) == 2 + len(row.steps), "coverage")
    _require(evidence.isdisjoint(scopes), "application")
    evidence.update(scopes)
    _require(used.isdisjoint(evidence), "coverage")
    used.update(evidence)

    control = row.control
    if control is None:
        raise _Hold("no-negative")
    if not control.available:
        raise _Hold("control-access", pending=True)
    other = control.application
    if (
        other is None
        or other.access != rule.refused
        or other.evidence is None
        or (
            other.access.isolation == rule.access.isolation
            and other.access.permissions == rule.access.permissions
        )
        or control.scope != rule.forbidden
        or control.action != rule.action
        or control.result != rule.denial
        or control.before is None
        or control.before != control.after
        or control.evidence is None
        or control.evidence == other.evidence
        or control.evidence in used
        or other.evidence in used
    ):
        raise _Hold("no-negative")
    used.update((control.evidence, other.evidence))


def _amount(
    rule: Requirement,
    row: JourneyReceipt,
    actors: set[Digest],
    runs: set[Digest],
    used: set[Digest],
    sheets: dict[Digest, tuple[Digest, Digest]],
) -> None:
    if rule.value is None:
        _require(
            rule.calculator is None
            and row.calculation is None
            and row.displayed is None
            and row.stored is None,
            "calculation",
        )
        return
    calc = _known(row.calculation, "calculation")
    _require(
        calc.producer == _known(rule.calculator, "calculation")
        and calc.producer not in actors
        and calc.run not in runs
        and calc.evidence not in used,
        "calculation",
    )
    # One sheet may substantiate multiple amounts, but has one origin.
    origin = (calc.producer, calc.run)
    _require(sheets.setdefault(calc.evidence, origin) == origin, "calculation")
    _require(
        calc.spec == rule.value and calc.expected == row.displayed == row.stored,
        "wrong-value",
    )


def _selection(
    request: JourneyRequest,
    walk: Walk,
    inventory: Inventory,
    proof: Proof,
    members: tuple[Digest, ...],
) -> freshness.ReadSpec:
    plan, read = request.plan, request.freshness
    qa, suite = plan.private_qa, plan.suite
    route = read.target
    assigned = _assigned(request)
    _require(
        type(assigned.approved) is d.Scope
        and type(assigned.assignment) is assignment.Request
        and type(read.inventory) is target.TargetInventory
        and type(read.window) is target.Window
    )
    _require(
        route.action == "read"
        and assigned.approved.role != "watcher"
        and plan.operator_role in ("writer", "reviewer")
        and assigned.workflow == plan.workflow
        and suite.scope == assigned.intake.scope
        and suite.release_id == assigned.assignment.release_id,
        "authority",
    )
    _require(type(read.expected) is tuple and len(read.expected) == 1, "coverage")
    spec = read.expected[0]
    _require(type(spec) is freshness.ReadSpec)
    _validate(spec)
    _known(walk.target, "private-qa")
    _require(
        route.grant is None
        and route.contacts == (spec.contact,)
        and spec.contact.mediated
        and walk.venue == spec.venue == suite.venue == "private"
        and walk.mode == qa.mode == spec.mode == suite.mode
        and walk.target == qa.target == spec.contact.target
        and walk.environment
        == qa.environment
        == spec.contact.environment
        == suite.environment
        and walk.runtime == qa.runtime == spec.runtime,
        "private-qa",
    )
    _require(walk.operator == plan.operator, "operator")
    _require(spec.revision == suite.revision, "wrong-revision")
    _require(walk.generation == inventory.generation, "stale")
    _require(
        spec.subject == "walkthrough"
        and spec.stage == "checked"
        and spec.members == members
        and spec.inventory == proof.requirements
        and spec.generation == inventory.generation_id,
        "inventory",
    )
    return spec


def _leadership(request: JourneyRequest) -> d.VersionRef:
    assigned = _assigned(request).assignment
    claims = assigned.claims
    _require(
        type(assigned.routes) is assignment.RouteConfig
        and type(claims) is assignment.Claims
    )
    route = assigned.routes.lookup(claims.tenant, assigned.environment, claims.project)
    if route is None:
        raise _Hold("authority")
    return route.leadership


def _authorize(
    request: JourneyRequest,
    proof: Proof,
    leadership: d.VersionRef,
    verifier: d.GrantVerifier | None,
) -> None:
    assigned = _assigned(request).assignment
    judge = proof.judgment
    target_id = assignment.leadership_target(
        assigned.routes,
        assigned.claims,
        environment=assigned.environment,
        release_id=assigned.release_id,
    )
    if isinstance(target_id, assignment.Result):
        raise _Hold(target_id.reason or "authority", remedy=target_id.remedy)
    _require(
        judge.accepted
        and judge.pin.position
        > judge.observation.position
        > request.plan.operator_slot.position
        and judge.pin.ref.key.action == "verify"
        and judge.pin.ref.kind == "observation"
        and judge.pin.ref.key.unit == assigned.unit
        and judge.pin.ref.key.scope_revision
        == proof.binding.scope.ref.key.scope_revision,
        "authority",
    )
    _require(
        _known(verifier, "authority").verify(
            leadership,
            actor=judge.actor,
            role="lead",
            action="verify",
            target=judgment_target(request, proof, target_id),
            run=judge.run,
        )
        is True,
        "authority",
    )


def _views(
    store: d.DecisionStore,
    request: JourneyRequest,
    proof: Proof,
    pins: tuple[d.VersionRef, ...],
    result: freshness.FreshnessResult,
    suite: coverage.CoverageOutcome,
) -> None:
    _require(type(result) is freshness.FreshnessResult)
    if result.verdict != "allow":
        raise _Hold(
            result.reason or "unverified",
            pending=result.status == "pending",
            remedy=result.remedy,
        )
    _require(
        result.status == "complete"
        and result.reason is None
        and type(result.receipts) is tuple
        and len(result.receipts) == 1
        and type(result.dependencies) is tuple
        and len(result.dependencies) == 3
    )
    plan, read, judge = request.plan, request.freshness, proof.judgment
    item = result.receipts[0]
    _require(
        type(item) is freshness.ReadReceipt
        and item.pin == judge.observation
        and item.reading
        == freshness.Reading(
            read.expected[0], read.request_id, read.turn, proof.receipts
        ),
        "unbound",
    )
    for pin, view in zip(pins, result.dependencies, strict=True):
        _require(
            type(view) is d.View
            and type(view.version) is d.VersionRef
            and view.version == pin
            and type(view.sequence) is int
            and view.sequence > 0
            and view.status == "current"
            and not view.gaps
            and view.invalidation is None
            and type(view.provenance) is d.Provenance
            and view.provenance.source != "file",
            "authority",
        )
    leadership, operator, assessment = result.dependencies
    assigned = _assigned(request).assignment
    _require(
        type(leadership.record) is d.Scope and type(operator.record) is d.Observation
    )
    _validate(_known(leadership.record, "authority"))
    _validate(_known(operator.record, "operator"))
    _require(_known(operator.provenance, "operator").run != judge.run, "authority")
    slot = assignment.check_slot(
        operator,
        plan.operator_slot,
        leadership=pins[0],
        unit=assigned.unit,
        group=assigned.claims.group,
        role=plan.operator_role,
        destination=plan.operator,
        environment=assigned.environment,
        release_id=assigned.release_id,
    )
    if slot.verdict != "allow":
        raise _Hold(slot.reason or "operator", remedy=slot.remedy)
    origin, record = assessment.provenance, assessment.record
    if type(origin) is not d.Provenance or type(record) is not d.Observation:
        raise _Hold("authority")
    _validate(origin)
    _validate(record)
    _require(
        origin.source in ("person", "policy")
        and origin.role == "lead"
        and origin.actor == judge.actor
        and origin.run == judge.run
        and record.parent == item.pin
        and record.subject == "review"
        and record.role == "lead"
        and record.outcome is d.ObservationStatus.OK
        and not record.gaps
        and record.release_id == assigned.release_id
        and record.venue == "private"
        and record.mode == plan.private_qa.mode
        and record.runtime == plan.private_qa.runtime
        and record.coverage
        == d.Coverage(
            len(item.reading.spec.members),
            len(item.reading.spec.members),
            proof.requirements,
            proof.receipts,
        ),
        "authority",
    )
    lead = assignment.check_leadership(
        leadership,
        assigned.routes,
        assigned.claims,
        actor=judge.actor,
        action="verify",
        environment=assigned.environment,
    )
    if lead.verdict != "allow":
        raise _Hold(lead.reason or "authority", remedy=lead.remedy)
    now = clock.read_ns(clock=store.clock)
    _require(
        suite.started_at is not None
        and clock.parse_utc_stamp(read.window.start)
        <= clock.parse_utc_stamp(suite.started_at)
        <= clock.parse_utc_stamp(proof.observed_at)
        <= clock.parse_utc_stamp(record.observed_at)
        <= now
        < clock.parse_utc_stamp(read.window.end),
        "stale",
    )
    _require(
        all(clock.parse_utc_stamp(w.expires) > now for w in suite.waivers),
        "expired-waiver",
    )


def check_journey(
    store: d.DecisionStore,
    request: JourneyRequest,
    batch: JourneyBatch,
    *,
    receipts: freshness.Resolver,
    verifier: d.GrantVerifier | None,
    coverage_verifier: coverage.CoverageVerifier | None,
    freshness_verifier: freshness.FreshnessVerifier | None = None,
    journey_verifier: JourneyVerifier | None = None,
) -> JourneyResult:
    """Verify one workflow locally. Only the final effect snapshot supplies views."""
    try:
        _require(type(request) is JourneyRequest and type(batch) is JourneyBatch)
        plan, read = request.plan, request.freshness
        _require(type(plan) is Plan and type(read) is freshness.FreshnessRequest)
        _validate(plan)
        inventory = _known(plan.inventory, "inventory")
        if not inventory.requirements:
            raise _Hold("inventory", pending=True)
        walk = _known(batch.walk, "private-qa")
        judge = _known(batch.judgment, "judgment")
        _require(type(walk) is Walk and type(judge) is Judgment)
        _require(type(walk.generation) is int)
        for row in walk.receipts:
            _require(type(row) is JourneyReceipt)
            last = 0
            for step in row.steps:
                _require(
                    type(step) is Step
                    and type(step.position) is int
                    and step.position > last
                )
                last = step.position
        _validate(walk)
        _validate(judge)
        members = tuple(r.case_id for r in inventory.requirements)
        proof = Proof(
            request.assertion,
            plan.suite,
            requirements_digest(plan),
            receipt_digest(walk, members),
            judge,
            walk.observed_at,
        )
        spec = _selection(request, walk, inventory, proof, members)
        result = _suite(store, plan, walk, batch.outcome, coverage_verifier)
        by_id = _join(inventory.requirements, walk.receipts, result)
        assigned = _assigned(request)
        actors = {judge.actor, plan.operator, assigned.approved.actor}
        runs = {judge.run, walk.operator_run, assigned.run}
        producer_runs = {
            walk.producer_run,
            spec.producer.run,
            plan.suite.run,
            read.inventory.publisher.run,
        }
        _require(
            len(actors) == len(runs) == 3 and judge.run not in producer_runs,
            "authority",
        )
        runs.update(producer_runs)
        used: set[Digest] = set()
        for rule in inventory.requirements:
            try:
                _exercise(rule, by_id[rule.case_id], used)
            except _Hold as refusal:
                return replace(refusal.result, cases=(rule.case_id,))
        # Check calculator lineage against evidence from the whole exercise batch.
        sheets: dict[Digest, tuple[Digest, Digest]] = {}
        for rule in inventory.requirements:
            try:
                _amount(rule, by_id[rule.case_id], actors, runs, used, sheets)
            except _Hold as refusal:
                return replace(refusal.result, cases=(rule.case_id,))
        auth = _known(journey_verifier, "unverified")
        _require(auth.verify(request, batch) is True, "unverified")
        leadership = _leadership(request)
        _authorize(request, proof, leadership, verifier)
        pins = (leadership, plan.operator_slot, judge.pin)
        current = freshness.check_freshness(
            store,
            read,
            receipts,
            verifier=verifier,
            freshness_verifier=freshness_verifier,
            dependencies=pins,
        )
        _views(store, request, proof, pins, current, result)
        return JourneyResult("allow", "complete", cases=members, proof=proof)
    except _Hold as hold:
        return hold.result
    except HarnessError as exc:
        return JourneyResult("hold", "invalid", exc.code, "verify_journey")
    except Exception:
        return JourneyResult("hold", "invalid", "unavailable", "verify_journey")
