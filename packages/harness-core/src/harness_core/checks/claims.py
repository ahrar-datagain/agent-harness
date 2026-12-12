"""Decide each assertion against the receiver's plan in one final snapshot.

Only the original submission crosses the author boundary. In particular the
resolver and verifier are independent, receiver-owned services. A result is
a reading at the time of this call and never a durable capability.
"""

from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, fields, replace
from typing import Literal, Protocol, cast

from harness_core import clock, leak, markdown, publication, skills
from harness_core import decisions as d
from harness_core.checks import (
    assignment,
    calibration,
    coverage,
    freshness,
    journey,
    leftovers,
    stages,
    target,
)
from harness_core.checks import (
    intake as intake_checks,
)
from harness_core.checks import (
    scope as scopes,
)
from harness_core.decisions import contract
from harness_core.decisions.model import Count, Digest, Fact, Positive, Stamp
from harness_core.errors import HarnessError

type Pins = tuple[d.VersionRef, ...]
type Verdict = Literal["allow", "report", "hold"]
type Status = Literal["complete", "invalid", "pending"]
type Issued = (
    tuple[
        freshness.FreshnessRequest,
        freshness.FreshnessResult | freshness.FreshnessReport,
    ]
    | tuple[coverage.CoverageBinding, coverage.CoverageOutcome]
    | tuple[calibration.CalibrationPlan, calibration.CalibrationResult]
    | tuple[leftovers.Inventory, leftovers.LeftoversResult]
    | tuple[journey.JourneyRequest, coverage.CoverageOutcome, journey.JourneyResult]
)


@dataclass(frozen=True, kw_only=True)
class ClaimKey(Fact):
    scope: d.VersionRef
    assertion: Digest
    subject: Digest
    target: Digest
    stage: d.Stage
    revision: Digest


@dataclass(frozen=True, kw_only=True)
class Origin(Fact):
    scope: d.VersionRef
    actor: Digest
    role: d.Role
    run: Digest


@dataclass(frozen=True, kw_only=True)
class SourceRef(Fact):
    producer: Digest
    version: Digest
    record: Digest
    pin: d.VersionRef


@dataclass(frozen=True, kw_only=True)
class Use(Fact):
    source: SourceRef
    origin: Origin
    rung: str
    evidence: d.Evidence
    context: Digest
    measurement: Digest | None = None
    unit: Digest | None = None
    scale: Count | None = None
    value: str | None = None
    suite: Digest | None = None
    case: Digest | None = None
    obligation: Digest | None = None
    role: Digest | None = None
    environment: Digest | None = None


@dataclass(frozen=True, kw_only=True)
class Requirement(Fact):
    key: ClaimKey
    origin: Origin
    kind: str
    rungs: tuple[str, ...]
    uses: tuple[Use, ...]
    owner: Digest


@dataclass(frozen=True, kw_only=True)
class Assertion(Fact):
    key: ClaimKey
    pin: d.VersionRef | None
    evidence: tuple[d.Evidence, ...]
    dependencies: tuple[d.VersionRef, ...]
    intent: Literal["assert", "gap"]


@dataclass(frozen=True, kw_only=True)
class Submission(Fact):
    rows: tuple[Assertion, ...]
    text: str
    statement: str | None = None


@dataclass(frozen=True, kw_only=True)
class PublicationRequest(Fact):
    zone: str | None = None
    event_id: str | None = None


@dataclass(frozen=True, kw_only=True)
class ClaimRequest(Fact):
    boundary: Literal["progress", "draft", "status", "handoff", "acceptance", "release"]
    scope: d.VersionRef | None
    actor: Digest
    role: d.Role
    run: Digest
    workflow: Digest
    policy_version: Positive
    release_id: Digest
    plan: tuple[Requirement, ...]
    required: tuple[ClaimKey, ...]
    promote: tuple[ClaimKey, ...]
    names: stages.DisplayNames
    context: scopes.ScopeRequest | scopes.LeadScopeRequest | None = None
    destinations: tuple[scopes.Destination, ...] = ()
    intake: intake_checks.IntakeRequest | None = None
    publication: PublicationRequest | None = None


DisplayNames = stages.DisplayNames


@dataclass(frozen=True, kw_only=True)
class Execution(Fact):
    run: Digest
    revision: Digest
    tree: Digest
    environment: Digest
    runtime: Digest


@dataclass(frozen=True, kw_only=True)
class Recording(Fact):
    original_scope: d.VersionRef
    original: Execution
    current: Execution
    pin: d.VersionRef
    reread: bool
    standing: bool


@dataclass(frozen=True, kw_only=True)
class Lineage(Fact):
    """The verifier authenticates the complete closure, including old grants.

    The counts are for verified source fields. Issued suites supply their
    own counts. An explicit issuer prevents loss of a required envelope.
    """

    issuer: Literal[
        "field", "freshness", "coverage", "calibration", "leftovers", "journey"
    ]
    ancestors: tuple[d.VersionRef, ...]
    complete: bool
    expires_ns: Count | None = None
    serving: Digest | None = None
    previous: d.VersionRef | None = None
    recording: Recording | None = None
    tests: stages.Tests | None = None
    reviewed: bool = False


@dataclass(frozen=True, kw_only=True)
class EvidenceRecord:
    source: SourceRef
    uses: tuple[tuple[ClaimKey, Use], ...]
    pins: Pins
    issued: Issued | None
    observed_at: Stamp
    lineage: Lineage


@dataclass(frozen=True, kw_only=True)
class EvidenceBatch:
    records: tuple[EvidenceRecord, ...]
    missing: tuple[SourceRef, ...]
    authority: Pins


type Resolver = Callable[[ClaimRequest, tuple[SourceRef, ...]], EvidenceBatch]


class ClaimVerifier(Protocol):
    def verify(
        self, request: ClaimRequest, submission: Submission, batch: EvidenceBatch, /
    ) -> bool | None: ...


@dataclass(frozen=True, kw_only=True)
class ClaimProof:
    key: ClaimKey
    pin: d.VersionRef
    evidence: tuple[d.Evidence, ...]
    dependencies: Pins


@dataclass(frozen=True, kw_only=True)
class BatchProof:
    scope: d.VersionRef
    run: Digest
    workflow: Digest
    release_id: Digest
    required: tuple[ClaimKey, ...]
    claims: tuple[ClaimProof, ...]
    pins: Pins


@dataclass(frozen=True, kw_only=True)
class ClaimDecision:
    key: ClaimKey
    pin: d.VersionRef | None
    verdict: Verdict
    status: Status
    reason: str | None
    remedy: str | None
    owner: Digest
    proof: ClaimProof | None


@dataclass(frozen=True, kw_only=True)
class ClaimResult:
    verdict: Verdict
    status: Status
    reason: str | None = None
    remedy: str | None = None
    decisions: tuple[ClaimDecision, ...] = ()
    missing: tuple[ClaimKey, ...] = ()
    statement: str | None = None
    proof: BatchProof | None = None
    dependencies: tuple[d.View, ...] = ()
    history: tuple[d.View, ...] = ()


class _Hold(Exception):
    status: Status

    def __init__(
        self,
        reason: str = "wrong-proof",
        status: Status = "invalid",
        remedy: str | None = None,
    ):
        self.reason, self.status, self.remedy = (
            reason,
            status,
            remedy or "verify_evidence",
        )


class _IssuedHold(_Hold):
    """An authenticated refusal, even if its reason also names a local gap."""


def _require(ok: bool, reason: str = "wrong-proof", status: Status = "invalid") -> None:
    if not ok:
        raise _Hold(reason, status)


def _validate(fact: Fact, seen: set[int]) -> None:
    # Validate direct fields with OM-R, then each distinct immutable child.
    if id(fact) in seen:
        return
    seen.add(id(fact))
    fact.__post_init__()
    for member in fields(fact):
        value = getattr(fact, member.name)
        if isinstance(value, Fact):
            _validate(value, seen)
        elif type(value) is tuple:
            for child in cast(tuple[object, ...], value):
                if isinstance(child, Fact):
                    _validate(child, seen)


def _unique(items: Iterable[d.VersionRef]) -> Pins:
    return tuple(dict.fromkeys(items))


def _leadership(context: scopes.ScopeRequest | scopes.LeadScopeRequest) -> d.VersionRef:
    owner = context.assignment if isinstance(context, scopes.ScopeRequest) else context
    route = owner.routes.lookup(
        owner.claims.tenant, owner.environment, owner.claims.project
    )
    if route is None or context.intake.scope is None:
        raise _Hold("leadership")
    return route.leadership


def _authority(context: scopes.ScopeRequest | scopes.LeadScopeRequest) -> Pins:
    if context.intake.scope is None:
        raise _Hold("authority")
    extra = (
        (context.assignment_version,) if type(context) is scopes.ScopeRequest else ()
    )
    parents = (context.approved.parent,) if context.approved.parent else ()
    return _unique(
        (
            context.intake.scope,
            *context.intake.sources,
            _leadership(context),
            *extra,
            *parents,
        )
    )


def _read_pins(req: freshness.FreshnessRequest) -> Pins:
    extra = (
        (req.target.grant.pin,)
        if type(req.target.grant) is target.ProductionGrant
        else ()
    )
    return (*_authority(req.target.scope), req.inventory.pin, *extra)


def _issued_pins(pair: Issued) -> Iterable[d.VersionRef]:
    """Common dependencies. The observation for each use is its own source pin."""
    if len(pair) == 3:
        req, _, result = pair
        yield from _read_pins(req.freshness)
        yield req.plan.operator_slot
        if result.proof:
            yield result.proof.judgment.pin
            yield result.proof.judgment.observation
    elif isinstance(pair[0], freshness.FreshnessRequest):
        if isinstance(pair[1], freshness.FreshnessReport):
            yield from _authority(pair[0].target.scope)
            yield pair[0].inventory.pin
        if isinstance(pair[1], freshness.FreshnessResult):
            yield from _read_pins(pair[0])
            yield from (v.version for v in pair[1].dependencies if v.version)
    elif isinstance(pair[0], leftovers.Inventory):
        inventory = pair[0]
        request = inventory.request
        yield from (
            request.scope,
            request.slot,
            request.leadership,
            inventory.baseline.scope,
            inventory.baseline.slot,
            *inventory.observations,
        )
        if inventory.approved.parent:
            yield inventory.approved.parent
        for decision in inventory.decisions:
            yield decision.pin
            yield from decision.dependencies
    else:
        yield pair[0].scope


def _window(req: freshness.FreshnessRequest, now: int) -> None:
    _require(
        clock.parse_utc_stamp(req.window.start)
        <= now
        < clock.parse_utc_stamp(req.window.end),
        "expired",
    )
    grant = req.target.grant
    if type(grant) is target.ProductionGrant and type(grant.duration) is target.Window:
        _require(
            clock.parse_utc_stamp(grant.duration.start)
            <= now
            < clock.parse_utc_stamp(grant.duration.end),
            "expired",
        )


def _suite_time(outcome: coverage.CoverageOutcome, now: int) -> None:
    _require(
        type(outcome) is coverage.CoverageOutcome
        and outcome.started_at is not None
        and clock.parse_utc_stamp(outcome.started_at) <= now,
        "expired",
    )
    for waiver in outcome.waivers:
        _require(
            type(waiver) is coverage.OptionalSkip
            and now < clock.parse_utc_stamp(waiver.expires),
            "expired",
        )


def _suite(
    outcome: coverage.CoverageOutcome,
    binding: coverage.CoverageBinding,
    now: int,
) -> Callable[[str | None], stages.Tests]:
    _require(
        type(binding) is coverage.CoverageBinding
        and type(outcome) is coverage.CoverageOutcome
        and outcome.binding == binding
    )
    if outcome.verdict != "allow":
        raise _IssuedHold(
            outcome.reason or "coverage",
            "pending" if outcome.status == "pending" else "invalid",
            "supply_coverage" if outcome.status == "pending" else "check_test_evidence",
        )
    _require(
        outcome.status == "complete" and outcome.reason is None and not outcome.issues
    )
    _suite_time(outcome, now)
    _require(
        not (
            outcome.failed
            or outcome.errors
            or outcome.retried
            or outcome.xpassed
            or outcome.missing != outcome.waived
            or outcome.deselected
        )
    )
    _require(
        outcome.skipped == outcome.waived
        and bool(outcome.executed)
        and outcome.required <= outcome.executed
        and outcome.expected == outcome.executed | outcome.waived
        and frozenset(w.case_id for w in outcome.waivers) == outcome.waived
    )
    attempts = Counter(a.case_id for a in outcome.attempts)
    passed = {
        a.case_id
        for a in outcome.attempts
        if attempts[a.case_id] == 1
        and a.number == 1
        and a.outcome == "passed"
        and a.case_id in outcome.executed
        and a.case_id not in outcome.xfailed
        and a.case_id not in outcome.waived
    }
    n = len(outcome.executed)
    total = stages.Tests(
        required=n,
        executed=n,
        passed=n - len(outcome.xfailed),
        skipped=len(outcome.waived),
        expected_failures=len(outcome.xfailed),
    )

    def cases(case: str | None) -> stages.Tests:
        if case is None:
            return total
        _require(case in passed)
        return stages.Tests(required=1, executed=1, passed=1)

    return cases


def _accepted_items(result: leftovers.LeftoversResult) -> set[str]:
    """Only accepted work on this release can remain open."""
    if not result.release_cleared:
        return set()
    owners = {a.item: a.owner for a in result.assignments}
    return {
        o.item
        for o in result.outstanding
        if not o.blocker
        and owners.get(o.item)
        and (o.owner is None or o.owner == owners[o.item])
    }


def _check_leftover_suites(
    inventory: leftovers.Inventory, result: leftovers.LeftoversResult, now: int
) -> None:
    # A release may carry an accepted optional failure. It proves neither
    # a pass nor a clean inventory. A waiver still relied on must stay valid.
    _require(len(inventory.suites) == len(result.coverage_results))
    accepted = _accepted_items(result)
    for suite, (binding, answer) in zip(
        inventory.suites, result.coverage_results, strict=True
    ):
        _require(
            type(answer) is coverage.CoverageOutcome
            and binding == suite.binding == answer.binding
        )
        if suite.required_gate or not accepted or answer.verdict == "allow":
            _suite(answer, binding, now)
        else:
            failures = answer.failed | answer.errors | answer.xpassed
            _require(
                answer.status == "complete"
                and answer.reason in ("failed", "error", "xpass")
                # 3B reports retried failures and errors as retry-hidden.
                # A retried xpass remains assigned work, never a pass.
                and answer.retried <= answer.xpassed
                and bool(failures)
                and failures <= accepted
            )
            _suite_time(answer, now)


type Snapshot = dict[d.VersionRef, d.View]


def _check_release(receiver: ClaimRequest, pair: Issued, views: Snapshot) -> None:
    """Bind the issued answer to the operation, independently of its artifact."""
    if receiver.boundary == "draft":
        return
    request = pair[0]
    if isinstance(request, leftovers.Inventory):
        release, policy = request.request.release_id, request.approved.policy_version
    elif isinstance(request, calibration.CalibrationPlan):
        release, policy = request.release_id, request.policy_version
    elif isinstance(request, coverage.CoverageBinding):
        release = request.release_id
        # Coverage has no policy field. Use the actual pinned grant, never
        # the policy of a replacement grant (which only supports history).
        scope = views[request.scope]
        if scope.version != request.scope:
            _require(release == receiver.release_id)
            return
        if not isinstance(scope.record, d.Scope):
            raise _Hold("stale")
        policy = scope.record.policy_version
    else:
        if isinstance(request, journey.JourneyRequest):
            _require(request.plan.suite.release_id == receiver.release_id)
            request = request.freshness
        release, policy = (
            request.target.context.release_id,
            request.target.scope.policy_version,
        )
    _require((release, policy) == (receiver.release_id, receiver.policy_version))


type _Answer = tuple[stages.Tests | stages.Sweep | None, bool]
type _Lookup = Callable[[EvidenceRecord, ClaimKey, Use], _Answer]
type _PairId = tuple[int, ...]


def _identity(pair: Issued) -> _PairId:
    # Batch records retain the objects through the whole check. Hashing the
    # pair by value would itself traverse all receipts for every use.
    return tuple(map(id, pair))


def _index_pair(
    pair: Issued, receiver: ClaimRequest, views: Snapshot, now: int
) -> _Lookup:
    """Check common facts once. The returned lookup still binds each use."""
    _check_release(receiver, pair, views)
    if len(pair) == 3:
        req, suite, answer = pair
        _require(
            type(req) is journey.JourneyRequest
            and type(answer) is journey.JourneyResult
        )
        if answer.verdict != "allow":
            raise _IssuedHold(
                answer.reason or "journey",
                answer.status,
                answer.remedy or "verify_journey",
            )
        _require(answer.status == "complete" and answer.reason is None)
        proof, plan = answer.proof, req.plan
        if type(proof) is not journey.Proof or type(plan) is not journey.Plan:
            raise _Hold()
        _require(
            proof.assertion == req.assertion
            and plan.suite == suite.binding == proof.binding
            and proof.requirements == journey.requirements_digest(plan)
        )
        assigned = req.freshness.target.scope
        if type(assigned) is not scopes.ScopeRequest:
            raise _Hold()
        slot = assignment.check_slot(
            views[plan.operator_slot],
            plan.operator_slot,
            leadership=_leadership(assigned),
            unit=assigned.assignment.unit,
            group=assigned.assignment.claims.group,
            role=plan.operator_role,
            destination=plan.operator,
            environment=assigned.assignment.environment,
            release_id=assigned.assignment.release_id,
        )
        if slot.verdict != "allow":
            raise _IssuedHold(
                slot.reason or "assignment",
                "pending"
                if slot.reason in d.GAP_REMEDIES or slot.reason == "missing"
                else "invalid",
                slot.remedy,
            )
        _require(proof.judgment.accepted)
        judgment = views[proof.judgment.pin].record
        _require(
            type(judgment) is d.Observation
            and judgment.parent == proof.judgment.observation
            and judgment.coverage.result == proof.receipts
            and judgment.coverage.inventory == proof.requirements
            and suite.started_at is not None
            and req.freshness.window.start
            <= suite.started_at
            <= proof.observed_at
            <= judgment.observed_at
            and clock.parse_utc_stamp(judgment.observed_at) <= now
        )
        _window(req.freshness, now)
        journey_cases = _suite(suite, plan.suite, now)

        def walkthrough(item: EvidenceRecord, key: ClaimKey, use: Use) -> _Answer:
            _require(
                proof.assertion == key.assertion
                and plan.suite.revision == key.revision
                and plan.private_qa.target == key.target
                and plan.private_qa.environment == use.environment
                and proof.judgment.observation == item.source.pin
                and proof.observed_at == item.observed_at
            )
            return journey_cases(use.case), False

        return walkthrough
    request, result = pair
    if type(request) is freshness.FreshnessRequest:
        if type(result) is freshness.FreshnessReport:
            if result.verdict != "report":
                raise _IssuedHold(
                    result.reason or "unproven",
                    "pending" if result.status == "pending" else "invalid",
                    result.remedy or "verify_reading",
                )
            _require(result.status == "historical" and result.reason is None)
            expected = {spec.key for spec in request.expected}
            dated = Counter(
                (
                    entry.spec.contact.target,
                    entry.spec.stage,
                    entry.spec.revision,
                    entry.spec.contact.environment,
                    entry.result,
                    entry.observed_at,
                )
                for entry in result.entries
                if entry.spec.key in expected and not entry.missing and not entry.empty
            )

            def history(item: EvidenceRecord, key: ClaimKey, use: Use) -> _Answer:
                if use.environment is None:
                    raise _Hold("unproven", "pending")
                locator = (
                    key.target,
                    key.stage,
                    key.revision,
                    use.environment,
                    item.source.record,
                    item.observed_at,
                )
                _require(dated.get(locator) == 1, "unproven", "pending")
                return item.lineage.tests, True

            return history
        if type(result) is not freshness.FreshnessResult:
            raise _Hold()
        if result.verdict != "allow":
            raise _IssuedHold(
                result.reason or "unproven",
                result.status,
                result.remedy or "verify_reading",
            )
        _require(
            result.status == "complete"
            and result.reason is None
            and len(result.receipts) == len(request.expected)
            and {r.reading.spec for r in result.receipts} == set(request.expected)
        )
        live = {r.pin: r.reading for r in result.receipts}
        _require(len(live) == len(result.receipts))
        _window(request, now)

        def current(item: EvidenceRecord, key: ClaimKey, use: Use) -> _Answer:
            reading = live.get(item.source.pin)
            if reading is None:
                raise _Hold()
            spec = reading.spec
            _require(
                not reading.empty
                and spec.stage == key.stage
                and spec.contact.target == key.target
                and spec.contact.environment == use.environment
                and spec.revision == key.revision
                and reading.turn == request.turn
                and reading.request_id == request.request_id
            )
            view = views[item.source.pin]
            record = view.record
            _require(
                view.provenance == spec.producer
                and item.source.pin.ref == freshness.observation_ref(request, reading)
                and type(record) is d.Observation
                and record.parent == request.target.scope.intake.scope
                and record.subject == spec.subject
                and record.runtime == spec.runtime
                and record.release_id == request.target.context.release_id
                and record.mode == spec.mode
                and record.venue == spec.venue
                and record.coverage.result == reading.result
                and record.coverage.inventory == spec.inventory
                and record.observed_at >= request.window.start
            )
            return item.lineage.tests, False

        return current
    if (
        type(request) is coverage.CoverageBinding
        and type(result) is coverage.CoverageOutcome
    ):
        suite_cases = _suite(result, request, now)

        def tests(item: EvidenceRecord, key: ClaimKey, use: Use) -> _Answer:
            _require(
                item.lineage.issuer == "coverage"
                and key.stage == "checked"
                and request.revision == key.revision
                and request.suite == use.suite
                and request.environment == use.environment
            )
            return suite_cases(use.case), False

        return tests
    if (
        type(request) is calibration.CalibrationPlan
        and type(result) is calibration.CalibrationResult
    ):
        if result.verdict != "allow":
            raise _IssuedHold(
                result.reason or "calibration",
                "pending" if result.pending else "invalid",
                result.next_step,
            )
        if type(result.proof) is not calibration.CalibrationProof:
            raise _Hold()
        _require(
            not result.pending and result.proof.plan == request and bool(result.suites)
        )
        batch = result.proof.batch
        obligations = {
            (o.change, o.case_id)
            for o in request.obligations
            if o.body and o.failure_class
        }
        for nested in result.suites:
            _suite_time(nested, now)

        def calibrated(item: EvidenceRecord, key: ClaimKey, use: Use) -> _Answer:
            _require(
                item.lineage.issuer == "calibration"
                and key.stage == "checked"
                and batch == item.source.record
                and request.integrated == key.revision
                and (use.obligation, use.case) in obligations
            )
            return stages.Tests(required=1, executed=1, passed=1), False

        return calibrated
    if (
        type(request) is leftovers.Inventory
        and type(result) is leftovers.LeftoversResult
    ):
        if result.verdict != "allow":
            # Partial accounts are useful, but cannot clear a transition.
            # Only 3D can say whether a hold describes trusted open work.
            if result.verdict == "report" and result.hold_kind is None:
                status, action = "pending", "run_full_leftovers_check"
            elif result.verdict == "hold" and result.hold_kind == "work":
                status, action = "pending", "resolve_open_items"
            else:
                status, action = "invalid", "verify_leftovers_evidence"
            raise _IssuedHold(
                result.reason or "leftovers", status, result.remedy or action
            )
        _require(
            result.hold_kind is None
            and result.reason is None
            and result.request == request.request
            and result.generation == request.generation
            and (
                result.release_cleared
                if request.request.purpose == "release"
                else result.clean
            )
        )
        _require(now < clock.parse_utc_stamp(request.expires), "expired")
        for bound in (*result.keeps, *result.assignments):
            _require(
                bound.expires is not None
                and now < clock.parse_utc_stamp(bound.expires),
                "expired",
            )
        _check_leftover_suites(request, result, now)
        # Multiple diagnostics can belong to one open item. Only its
        # accepted assignment supplies a deadline for the sentence.
        items = _accepted_items(result)
        _require(
            all(o.item in items and not o.blocker for o in result.outstanding)
            and result.clean == (not result.outstanding and not result.keeps)
        )
        sweep = stages.Sweep(
            items=tuple(a.expires for a in result.assignments if a.item in items),
            processes=tuple(k.expires for k in result.keeps if k.expires is not None),
        )

        def swept(item: EvidenceRecord, key: ClaimKey, use: Use) -> _Answer:
            _require(
                item.lineage.issuer == "leftovers"
                and key.stage == "reviewed"
                and request.request.artifact == key.revision
                and request.observed_at == item.observed_at
            )
            return sweep, False

        return swept
    raise _Hold()


def _parents(record: d.Record) -> Pins:
    if isinstance(record, d.Claim):
        return record.dependencies
    return (record.parent,) if record.parent else ()


def _watch(pin: d.VersionRef, view: d.View) -> bool:
    record = view.record
    return (
        pin.ref.key.action == "watch"
        or (view.provenance is not None and view.provenance.role == "watcher")
        or (isinstance(record, d.Scope | d.Observation) and record.role == "watcher")
        or (type(record) is d.Observation and record.subject == "watch")
    )


def _current(pin: d.VersionRef, view: d.View, now: int) -> None:
    if view.gaps:
        raise _Hold(view.gaps[0], "pending", d.GAP_REMEDIES[view.gaps[0]])
    _require(view.status != "missing", "missing", "pending")
    _require(
        view.version == pin
        and view.status == "current"
        and view.invalidation is None
        and view.record is not None
        and view.record.kind == pin.ref.kind
        and view.sequence is not None
        and view.provenance is not None
        and view.provenance.source != "file",
        "revoked",
    )
    if type(view.record) is d.Scope:
        _require(clock.parse_utc_stamp(view.record.expires) > now, "revoked")


def _bound_fate(pin: d.VersionRef, view: d.View | d.PinFate) -> d.PinFate | None:
    if isinstance(view, d.View):
        if view.gaps or view.status == "missing":
            return None
        fate = view.fate
    else:
        fate = view
    if fate is None or fate.pin != pin:
        return None
    original = fate.original
    if (
        original.ref != pin.ref
        or original.event_id != pin.event_id
        or original.parents != tuple(parent.pin for parent in fate.parents)
    ):
        return None
    return fate


def scope_ended(pin: d.VersionRef, view: d.View | d.PinFate) -> bool:
    """Accept an exact view or a parent proof from a gap-free, bound snapshot."""
    fate = _bound_fate(pin, view)
    return (
        fate is not None
        and pin.ref.kind == "scope"
        and fate.original.provenance.source in ("person", "policy", "delegation")
        and fate.interruption is None
        and fate.scope_ended
    )


type _Interruptions = dict[d.VersionRef, d.PinChange | None]


def _exempt(change: d.PinChange, held: frozenset[d.VersionRef]) -> bool:
    return (
        change.cause == "failed"
        and change.version.ref.kind == "claim"
        and change.version in held
    )


def _remaining_interruption(
    fate: d.PinFate, held: frozenset[d.VersionRef], checked: _Interruptions
) -> d.PinChange | None:
    """Fold original parents before children, once per snapshot and held set.

    A summary names just one witness. Exempt only a named claim's own
    failed status. Its parents and later changes still count.
    """
    stack = [(fate, False)]
    while stack:
        node, ready = stack.pop()
        if node.pin in checked:
            continue
        if not ready:
            stack.append((node, True))
            stack.extend((parent, False) for parent in node.parents)
            continue
        changes = [checked[parent.pin] for parent in node.parents]
        if node.worst and node.worst.cause != "replaced":
            changes.append(node.worst)
        cause = contract.signal(node.original.body)
        if cause != "replaced":
            original = d.PinChange(node.pin, cause)
            if not _exempt(original, held):
                changes.append(original)
        checked[node.pin] = contract.strongest(changes)
    return checked[fate.pin]


def _history(
    pin: d.VersionRef,
    view: d.View,
    held: frozenset[d.VersionRef] = frozenset(),
    checked: _Interruptions | None = None,
) -> d.PinFate:
    """Check the original and the store's complete interval, including parents."""
    if view.gaps:
        raise _Hold(view.gaps[0], "pending", d.GAP_REMEDIES[view.gaps[0]])
    fate = _bound_fate(pin, view)
    if fate is None:
        raise _Hold()
    change = fate.interruption
    if change and _exempt(change, held):
        change = _remaining_interruption(
            fate, held, checked if checked is not None else {}
        )
    if change:
        if change.version == pin and type(fate.original.body) is d.Claim:
            raise _Hold()
        if change.cause == "failed":
            raise _Hold("failed")
        if change.version.ref.kind == "scope":
            raise _Hold("revoked")
        raise _Hold("stale")
    if view.version != pin and not scope_ended(pin, fate):
        raise _Hold("stale")
    return fate


def _ended(
    pins: Pins,
    views: Snapshot,
    now: int,
    gaps: frozenset[d.VersionRef],
    open_work: frozenset[d.VersionRef] = frozenset(),
    checked: _Interruptions | None = None,
) -> bool:
    """Follow actual parents. A stale dependency alone proves no history."""
    ended: set[d.VersionRef] = set()
    held = gaps | open_work if open_work else gaps
    # Accepted work is local to this row. Only the formal gaps are common.
    if open_work or checked is None:
        checked = {}
    # An ancestor can also be named by a neighbour. Walk it here even
    # when only the other row supplied that pin to the common snapshot.
    closure = set(pins)
    stack = list(closure)
    while stack:
        root = stack.pop()
        body = views[root].record
        if body is not None and views[root].version == root:
            for parent in _parents(body):
                if parent not in closure and parent in views:
                    stack.append(parent)
                    closure.add(parent)
    for pin in sorted(closure, key=lambda p: p.position):
        view = views[pin]
        body = view.record
        if _watch(pin, view):
            raise _Hold("watch")
        if view.status == "missing":
            raise _Hold("missing", "pending")
        fate = _history(pin, view, held, checked)
        if scope_ended(pin, fate):
            ended.add(pin)
            continue
        if (
            body is None
            or view.version != pin
            or body != fate.original.body
            or view.provenance != fate.original.provenance
            or view.provenance is None
            or view.provenance.source == "file"
        ):
            raise _Hold("stale")
        if pin in gaps and view.status == "held":
            continue
        if type(body) is d.Observation:
            _require(body.outcome is d.ObservationStatus.OK and not body.gaps, "failed")
            _require(clock.parse_utc_stamp(body.observed_at) <= now, "expired")
        if pin in open_work:
            # The exact decision is evidence of an accepted open obligation,
            # never affirmative support for another assertion.
            _require(
                type(body) is d.Claim
                and view.status in ("current", "held")
                and view.invalidation is None,
                "stale",
            )
        elif type(body) is d.Claim:
            # Reuse 2A's positive predicate on the intact body. The separate
            # parent walk below determines whether it is usable or only dated.
            _require(intake_checks.claim_supports(replace(view, status="current")))
        if type(body) is d.PremiseCheckpoint:
            _require(body.verdict == "CONFIRMED" and body.action_taken == "proceed")
        parents = _parents(body)
        _require(
            all(p in views and p.position < pin.position for p in parents),
            "unproven",
            "pending",
        )
        if (
            type(body) is d.Scope and now >= clock.parse_utc_stamp(body.expires)
        ) or ended.intersection(parents):
            ended.add(pin)
        if view.status != "current" and pin not in open_work:
            _require(
                pin in ended
                and view.status == "invalidated"
                and view.invalidation in ("expired", "stale_dependency"),
                "stale",
            )
    return bool(ended)


@dataclass
class _Resolved:
    request: ClaimRequest
    records: dict[SourceRef, EvidenceRecord]
    actual: set[tuple[SourceRef, ClaimKey, Use]]
    revisions: set[tuple[d.VersionRef, str, str, str, d.Stage, Use]]
    pins: dict[SourceRef, Pins]
    receipts: set[d.VersionRef] = field(default_factory=set[d.VersionRef])
    gap_history: _Interruptions = field(
        default_factory=dict[d.VersionRef, d.PinChange | None]
    )
    lookups: dict[_PairId, _Lookup | _Hold] = field(
        default_factory=dict[_PairId, _Lookup | _Hold]
    )
    accepted: dict[_PairId, frozenset[d.VersionRef]] = field(
        default_factory=dict[_PairId, frozenset[d.VersionRef]]
    )


def _upstream(
    item: EvidenceRecord,
    key: ClaimKey,
    use: Use,
    views: Snapshot,
    now: int,
    idx: _Resolved,
) -> _Answer:
    pair = item.issued
    if pair is None:
        _require(item.lineage.issuer == "field", "empty", "pending")
        return item.lineage.tests, False
    _require(type(pair) is tuple)
    if isinstance(pair[0], freshness.FreshnessRequest):
        _require(item.lineage.issuer == "freshness")
    elif isinstance(pair[0], journey.JourneyRequest):
        _require(item.lineage.issuer == "journey" and key.stage == "checked")
    identity = _identity(pair)
    lookup = idx.lookups.get(identity)
    if lookup is None:
        try:
            lookup = _index_pair(pair, idx.request, views, now)
        except _Hold as exc:
            # Cache producer refusals too, without retaining traceback frames.
            lookup = type(exc)(exc.reason, exc.status, exc.remedy)
        idx.lookups[identity] = lookup
    if isinstance(lookup, _Hold):
        raise type(lookup)(lookup.reason, lookup.status, lookup.remedy)
    return lookup(item, key, use)


def _resolve(
    request: ClaimRequest, refs: tuple[SourceRef, ...], batch: EvidenceBatch
) -> _Resolved:
    _require(
        type(batch) is EvidenceBatch
        and type(batch.records) is tuple
        and type(batch.missing) is tuple
        and type(batch.authority) is tuple,
        "authority",
    )
    index = _Resolved(request, {}, set(), set(), {})
    shared: dict[_PairId, Pins] = {}
    seen: set[int] = set()
    for item in batch.records:
        _require(
            type(item) is EvidenceRecord
            and type(item.source) is SourceRef
            and type(item.lineage) is Lineage
            and type(item.uses) is tuple
            and type(item.pins) is tuple
            and item.source not in index.records,
            "authority",
        )
        _validate(item.source, seen)
        _validate(item.lineage, seen)
        _require(
            type(item.observed_at) is str
            and clock.utc_stamp(clock.parse_utc_stamp(item.observed_at))
            == item.observed_at,
            "authority",
        )
        index.records[item.source] = item
        common: Pins = ()
        if item.issued is not None:
            identity = _identity(item.issued)
            if identity not in shared:
                shared[identity] = _unique(_issued_pins(item.issued))
                if isinstance(item.issued[1], freshness.FreshnessResult):
                    index.receipts.update(r.pin for r in item.issued[1].receipts)
            common = shared[identity]
        index.pins[item.source] = _unique(
            (item.source.pin, *item.pins, *item.lineage.ancestors, *common)
        )
        for pair in item.uses:
            _require(
                type(pair) is tuple
                and len(pair) == 2
                and type(pair[0]) is ClaimKey
                and type(pair[1]) is Use,
                "authority",
            )
            key, use = pair
            _validate(key, seen)
            _validate(use, seen)
            lookup = (item.source, key, use)
            _require(
                lookup not in index.actual and use.source == item.source, "authority"
            )
            index.actual.add(lookup)
            index.revisions.add(
                (key.scope, key.assertion, key.subject, key.target, key.stage, use)
            )
    _require(
        len(index.records) + len(batch.missing) == len(refs)
        and set(index.records).union(batch.missing) == set(refs),
        "authority",
    )
    return index


_SUBJECTS = {
    "written": {"artifact", "source"},
    "checked": {"test", "gate", "walkthrough", "coverage"},
    "reviewed": {"review"},
    "live": {"deployment"},
}


def _reading(
    req: Requirement, use: Use, idx: _Resolved, views: Snapshot, now: int
) -> stages.Reading:
    key = req.key
    item = idx.records.get(use.source)
    if item is None:
        raise _Hold("empty", "pending")
    lineage = item.lineage
    _require(lineage.complete is True, "unproven", "pending")
    if (use.source, key, use) not in idx.actual:
        if (
            key.stage == "live"
            and (use.source, replace(key, stage="reviewed"), use) in idx.actual
        ):
            raise _Hold("review-as-live")
        if (
            key.scope,
            key.assertion,
            key.subject,
            key.target,
            key.stage,
            use,
        ) in idx.revisions:
            raise _Hold("stale")
        raise _Hold()
    _require(
        lineage.serving is None or lineage.serving == key.revision, "rollback-stale"
    )
    _require(lineage.expires_ns is None or now < lineage.expires_ns, "expired")
    _require(clock.parse_utc_stamp(item.observed_at) <= now, "expired")
    _require(lineage.previous != item.source.pin, "stale")
    grant = _history(use.origin.scope, views[use.origin.scope]).original.body
    _require(type(grant) is d.Scope and grant.expires > item.observed_at)
    if recording := lineage.recording:
        # Re-authenticate the original observation separately. Only its
        # assignment may have ended. It cannot provide today's authority.
        reading_fate = _history(recording.pin, views[recording.pin])
        grant_fate = _history(recording.original_scope, views[recording.original_scope])
        observation = reading_fate.original.body
        origin = reading_fate.original.provenance
        scope = grant_fate.original.body
        _require(
            type(observation) is d.Observation
            and type(scope) is d.Scope
            and scope.expires > item.observed_at
            and observation.parent == recording.original_scope
            and reading_fate.parents == (grant_fate,)
            and observation.subject in _SUBJECTS[key.stage]
            and observation.runtime == recording.original.runtime
            and observation.observed_at == item.observed_at
            and observation.coverage.result == item.source.record
            and origin.run == recording.original.run
            and origin.source == "recorder"
            and recording.pin.position < item.source.pin.position
        )
        _require(
            key.stage != "live"
            and lineage.issuer not in ("freshness", "leftovers")
            and recording.reread is True
            and recording.standing is True
            and replace(recording.original, run=recording.current.run)
            == recording.current
            and recording.current.run == use.origin.run
            and recording.original.revision == key.revision
            and recording.original.environment == use.environment
            and recording.pin != item.source.pin
        )
        _ended((recording.pin, recording.original_scope), views, now, frozenset())
    view = views[item.source.pin]
    body, origin = view.record, view.provenance
    if view.version != item.source.pin or body is None:
        if key.stage == "live":
            raise _Hold("rollback-stale")
        raise _Hold("stale")
    _require(
        type(body) is d.Observation
        and body.subject in _SUBJECTS[key.stage]
        and body.parent == use.origin.scope
        and (recording is None or body.runtime == recording.current.runtime)
        and body.observed_at == item.observed_at
        and body.coverage.result == item.source.record
        and type(origin) is d.Provenance
        and origin.source_id == item.source.producer
        and origin.source != "file"
        and (origin.actor, origin.role, origin.run)
        == (use.origin.actor, use.origin.role, use.origin.run)
    )
    outcome, history = _upstream(item, key, use, views, now, idx)
    tests = outcome if isinstance(outcome, stages.Tests) else None
    sweep = outcome if isinstance(outcome, stages.Sweep) else None
    authority = None
    if item.issued and isinstance(item.issued[1], freshness.FreshnessReport):
        authority = item.issued[1].authority
    if key.stage == "reviewed" and sweep is None:
        _require(lineage.reviewed is True)
    if key.stage == "checked" and type(tests) is not stages.Tests:
        raise _Hold("empty", "pending")
    if key.stage == "live":
        _require(use.environment is not None and lineage.serving == key.revision)
    return stages.Reading(
        target=key.target,
        revision=key.revision,
        stage=key.stage,
        state="historical"
        if history
        else "partial"
        if tests and tests.executed < tests.required
        else "current",
        stamp=item.observed_at,
        authority=authority,
        tests=tests,
        sweep=sweep,
        environment=use.environment,
    )


def _accepted_decisions(
    req: Requirement, idx: _Resolved, row: Assertion
) -> frozenset[d.VersionRef]:
    """Only the release inventory can describe a finding as accepted work."""
    accepted: set[d.VersionRef] = set()
    for use in req.uses:
        pair = idx.records[use.source].issued
        if pair is None or len(pair) != 2:
            continue
        inventory, result = pair
        if (
            type(inventory) is leftovers.Inventory
            and type(result) is leftovers.LeftoversResult
            and inventory.request.purpose == "release"
            and result.release_cleared
        ):
            identity = _identity(pair)
            if identity not in idx.accepted:
                items = _accepted_items(result)
                idx.accepted[identity] = frozenset(
                    decision.pin
                    for decision in inventory.decisions
                    if decision.pin.ref.record_id in items
                )
            accepted.update(idx.accepted[identity])
    return frozenset(accepted.difference(row.dependencies))


# Only an absence of present proof can become an unproven status.
# Producer refusals and store integrity gaps never enter this category.
_MISSING_PROOF = frozenset({"empty", "missing", "unproven"})


def _row(
    req: Requirement,
    row: Assertion,
    idx: _Resolved,
    views: Snapshot,
    now: int,
    gaps: frozenset[d.VersionRef],
) -> tuple[ClaimDecision, stages.Reading]:
    key, pin = req.key, row.pin
    base = stages.Reading(
        target=key.target, revision=key.revision, stage=key.stage, state="unproven"
    )

    def decision(
        verdict: Verdict,
        status: Status,
        reason: str | None = None,
        remedy: str | None = None,
        proof: ClaimProof | None = None,
    ) -> ClaimDecision:
        return ClaimDecision(
            key=key,
            pin=pin,
            owner=req.owner,
            verdict=verdict,
            status=status,
            reason=reason,
            remedy=remedy,
            proof=proof,
        )

    if pin is None:
        if row.intent == "gap" and not row.evidence and not row.dependencies:
            return decision(
                "report", "pending", "held", "resolve_open_claims"
            ), replace(base, state="gap", owner=req.owner)
        return decision("hold", "pending", "empty", "supply_claim"), base
    pins = _unique(
        (
            pin,
            key.scope,
            *(
                p
                for u in req.uses
                for p in (u.origin.scope, *idx.pins.get(u.source, ()))
            ),
        )
    )
    view = views[pin]
    issuers = {
        evidence.lineage.issuer
        for use in req.uses
        if (evidence := idx.records.get(use.source)) is not None
    }
    try:
        for p in pins:
            if views[p].gaps:
                _current(p, views[p], now)
            _require(not _watch(p, views[p]), "watch")
        record, origin = view.record, view.provenance
        scope_body = _history(key.scope, views[key.scope]).original.body
        if type(scope_body) is d.Scope and req.origin.role != "recorder":
            _require(
                (scope_body.actor, scope_body.role)
                == (req.origin.actor, req.origin.role)
            )
        if view.status == "missing":
            _current(pin, view, now)
        if (
            type(record) is not d.Claim
            or type(origin) is not d.Provenance
            or view.version != pin
        ):
            raise _Hold("stale")
        _require(
            origin.source != "file"
            and (origin.actor, origin.role, origin.run)
            == (req.origin.actor, req.origin.role, req.origin.run)
            and req.origin.scope == key.scope
            and key.scope.ref.kind == "scope"
            and (pin.ref.key.unit, pin.ref.key.action, pin.ref.key.scope_revision)
            == (
                key.scope.ref.key.unit,
                key.scope.ref.key.action,
                key.scope.ref.key.scope_revision,
            )
            and key.scope in record.dependencies
        )
        _require(
            record.assertion == key.assertion
            and record.stage == key.stage
            and record.assertion_kind == req.kind
            and record.required_rungs == req.rungs
            and row.evidence == record.evidence
            and row.dependencies == record.dependencies
        )
        # Only the stored, matched dependencies may explain an old result.
        pins = _unique((*pins, *record.dependencies))
        for dependency in record.dependencies:
            if views[dependency].gaps:
                _current(dependency, views[dependency], now)
            _require(not _watch(dependency, views[dependency]), "watch")
        if row.intent == "gap":
            _require(
                view.status == "held"
                and record.status in ("gap", "unproven")
                and record.next_owner == req.owner
                and record.disposition == "open"
            )
            return decision(
                "report", "pending", "held", "resolve_open_claims"
            ), replace(base, state="gap", owner=req.owner)
        _require(
            bool(req.uses)
            and {u.rung for u in req.uses} == set(req.rungs)
            and set(record.evidence) == {u.evidence for u in req.uses},
            "empty",
            "pending",
        )
        if "leftovers" in issuers and len(issuers) > 1:
            return decision(
                "hold", "invalid", "split-review-and-sweep", "split_claims"
            ), base
        readings = tuple(_reading(req, u, idx, views, now) for u in req.uses)
        measured = readings[0]
        _require(all(r == measured for r in readings))
        if _ended(
            pins, views, now, gaps, _accepted_decisions(req, idx, row), idx.gap_history
        ):
            return decision(
                "report", "pending", "historical", "reread_source"
            ), replace(measured, state="ended")
        _require(intake_checks.claim_supports(view))
        if measured.state != "current":
            return decision(
                "report", "pending", measured.state, "reread_source"
            ), measured
        proof = ClaimProof(
            key=key,
            pin=pin,
            evidence=row.evidence,
            dependencies=_unique(
                (
                    *[p for p in pins if p != pin],
                    *(
                        recording.pin
                        for use in req.uses
                        if (recording := idx.records[use.source].lineage.recording)
                    ),
                )
            ),
        )
        return decision("allow", "complete", proof=proof), measured
    except _IssuedHold as exc:
        return decision("hold", exc.status, exc.reason, exc.remedy), base
    except _Hold as exc:
        if exc.reason == "expired" and "leftovers" in issuers:
            return decision(
                "hold", exc.status, exc.reason, "run_full_leftovers_check"
            ), base
        if exc.reason in _MISSING_PROOF and (
            exc.reason == "unproven" or any(scope_ended(p, views[p]) for p in pins)
        ):
            # Missing information can short-circuit _reading before it has
            # considered another use or the original behind a recording.
            try:
                for p in pins:
                    if views[p].status != "missing":
                        _history(p, views[p], gaps, idx.gap_history)
                for use in req.uses:
                    item = idx.records.get(use.source)
                    if item and (rec := item.lineage.recording):
                        _history(rec.pin, views[rec.pin])
                        _history(rec.original_scope, views[rec.original_scope])
            except _Hold as broken:
                return decision(
                    "hold", broken.status, broken.reason, broken.remedy
                ), base
            return decision("report", "pending", "unproven", "reread_source"), base
        return decision("hold", exc.status, exc.reason, exc.remedy), base


def _operation(request: ClaimRequest) -> Pins:
    context = request.context
    if request.boundary == "draft":
        _require(context is None and not request.destinations, "action")
        return ()
    if (
        context is None
        or type(context) not in (scopes.LeadScopeRequest, scopes.ScopeRequest)
        or not request.destinations
    ):
        raise _Hold("authority", "pending")
    _require(
        request.scope == context.intake.scope
        and request.run == context.run
        and request.actor == context.approved.actor
        and request.role == context.approved.role
        and request.workflow == context.workflow
        and type(request.policy_version) is int
        and request.policy_version == context.policy_version
        and request.release_id == context.intake.release_id,
        "context",
    )
    action = request.destinations[0].action
    if request.boundary == "release":
        _require(
            action in ("publish", "release", "deploy") and bool(request.required),
            "action",
        )
    elif request.boundary == "acceptance":
        _require(
            type(context) is scopes.LeadScopeRequest and action == "approve_unit",
            "action",
        )
    else:
        _require(
            action == "report"
            and (
                request.boundary == "status"
                or (
                    request.boundary == "handoff"
                    and type(context) is scopes.ScopeRequest
                )
            ),
            "action",
        )
    _require(
        {r.key.target for r in request.plan}
        <= {dest.target for dest in request.destinations},
        "wrong-target",
    )
    return _authority(context)


def _grant(
    req: intake_checks.IntakeRequest | None, verifier: d.GrantVerifier | None
) -> bool:
    return (
        type(req) is intake_checks.IntakeRequest
        and verifier is not None
        and verifier.verify(
            req.scope,
            actor=req.actor,
            role=req.role,
            action=req.scope.ref.key.action,
            target=intake_checks.intake_target(req),
            run=req.run,
        )
        is True
    )


def _snapshot(
    store: d.DecisionStore,
    request: ClaimRequest,
    versions: Pins,
    extras: Pins,
    grant_verifier: d.GrantVerifier | None,
) -> tuple[Snapshot, int]:
    for pin in versions:
        _require(
            type(pin) is d.VersionRef
            and (pin.ref.key.tenant, pin.ref.key.project)
            == (store.tenant, store.project),
            "context",
        )
    if request.context is not None:
        checked = scopes.check_current_scope(
            store,
            request.context,
            request.destinations,
            verifier=grant_verifier,
            dependencies=extras,
        )
        if type(checked) is not scopes.ScopeResult or checked.verdict != "allow":
            if checked.reason == "unreadable":
                clock.read_ns(clock=store.clock)
            raise _Hold(
                checked.reason or "authority",
                "pending" if checked.reason in d.GAP_REMEDIES else "invalid",
                checked.remedy,
            )
    before = clock.read_ns(clock=store.clock)
    views = store.check_many(versions)
    now = clock.read_ns(clock=store.clock)
    _require(before <= now, "clock_unavailable", "pending")
    if request.publication and request.publication.event_id is not None:
        stamp = publication.publication_stamp(
            zone=request.publication.zone or "UTC",
            event_id=request.publication.event_id,
            clock=store.clock,
        )
        if (
            type(stamp) is not publication.PublicationStamp
            or stamp.clock_status != "ok"
            or stamp.published_at is None
        ):
            raise _Hold("clock_unavailable", "pending")
        now = max(now, clock.parse_utc_stamp(stamp.published_at.utc))
    _require(
        type(views) is tuple and len(views) == len(versions), "incomplete", "pending"
    )
    result = dict(zip(versions, views, strict=True))
    for pin, view in result.items():
        _require(
            type(view) is d.View
            and (view.version is None or view.version.ref.family == pin.ref.family),
            "unbound",
        )
    return result, now


def _formal(
    request: ClaimRequest,
    rows: dict[ClaimKey, Assertion],
    views: Snapshot,
    verified: bool,
    presence: skills.Report | None,
) -> frozenset[d.VersionRef]:
    req = request.intake
    if req is None:
        _require(
            request.boundary not in ("handoff", "acceptance"),
            "missing_formal",
            "pending",
        )
        return frozenset()
    if type(presence) is not skills.Report or req.boundary not in (
        "handoff",
        "acceptance",
    ):
        raise _Hold("missing_formal", "pending")
    result = intake_checks.evaluate_intake(
        req, tuple(views[p] for p in req.versions()), presence, verified=verified
    )
    if result.verdict != "allow":
        if not result.unmet or not set(result.unmet) <= {"held", "unresolved"}:
            reason = (
                "missing_three"
                if "missing_three" in result.unmet
                else next(iter(result.unmet), "authority")
            )
            raise _Hold(
                reason,
                "pending" if reason == "missing_three" else "invalid",
                result.corrective_step,
            )
    form = req.formal
    if form is None:
        raise _Hold("missing_formal", "pending")
    primary = [r for r in rows.values() if r.pin == form.claim]
    _require(
        len(primary) == 1
        and primary[0].key.scope == req.scope
        and primary[0].key.stage == form.stage
        and primary[0].intent == "assert",
        "unbound_claim",
    )
    unresolved = frozenset(form.unresolved)
    _require(
        unresolved <= {r.pin for r in rows.values() if r.intent == "gap"},
        "missing_owner",
    )
    return unresolved


def _scan(
    rules: leak.Ruleset, submission: Submission, names: DisplayNames, statement: str
) -> None:
    # A display label may itself be a private filename. Prose may mention a
    # filename without publishing its contents.
    fields = [submission.text, submission.statement or "", statement]
    for group in (names.targets, names.revisions, names.environments, names.owners):
        for _, name in group:
            _require(not rules.path_hits(name), "disclosure")
            fields.append(name)
    _require(all("\x00" not in value for value in fields), "disclosure")
    _require(leak.scan_fields(rules, fields).ok is True, "disclosure")


def _check(
    store: d.DecisionStore,
    request: ClaimRequest,
    submission: Submission,
    rules: leak.Ruleset | None,
    resolver: Resolver | None,
    verifier: ClaimVerifier | None,
    grant_verifier: d.GrantVerifier | None,
    presence: skills.Report | None,
    dependencies: Pins,
    history: Pins,
) -> ClaimResult:
    _require(
        type(request) is ClaimRequest
        and type(submission) is Submission
        and type(request.names) is DisplayNames
        and type(request.boundary) is str,
        "request",
    )
    _require(
        all(
            type(group) is tuple
            for group in (
                request.plan,
                request.required,
                request.promote,
                request.destinations,
                dependencies,
                history,
            )
        ),
        "request",
    )
    seen: set[int] = set()
    _validate(request, seen)
    _validate(submission, seen)
    empty = not (
        submission.rows
        or request.plan
        or request.required
        or request.promote
        or request.destinations
        or request.intake is not None
        or submission.statement is not None
        or dependencies
        or history
        or request.publication is not None
        or request.context is not None
    )
    if request.boundary == "progress":
        _require(empty, "implied-promotion")
        return ClaimResult(verdict="allow", status="complete")
    if type(rules) is not leak.Ruleset or not rules.has_denylist:
        raise _Hold("rules", "pending")
    _require(leak.PRODUCT <= rules.classes, "rules")
    spans = markdown.spans(submission.text)
    visible = markdown.mask(
        submission.text,
        spans,
        frozenset[markdown.Kind]((*markdown.CODE, "comment", "link")),
    )
    if empty and request.boundary == "draft":
        _scan(rules, submission, request.names, "")
        return ClaimResult(
            verdict="allow",
            status="complete",
            remedy="check_wording" if visible.strip() else None,
        )
    if type(store) is not d.DecisionStore or resolver is None or verifier is None:
        raise _Hold("authority", "pending")
    _require(
        type(request.publication) in (PublicationRequest, type(None))
        and type(request.intake) in (intake_checks.IntakeRequest, type(None)),
        "request",
    )
    _require(
        all(type(r) is Requirement for r in request.plan)
        and all(type(k) is ClaimKey for k in (*request.required, *request.promote)),
        "request",
    )
    plan = {r.key: r for r in request.plan}
    rows = {r.key: r for r in submission.rows}
    _require(
        len(request.plan) == len(plan)
        and len(rows) == len(submission.rows)
        and rows.keys() <= plan.keys(),
        "unbound_claim",
    )
    for selection in (request.required, request.promote):
        _require(
            len(selection) == len(set(selection)) and set(selection) <= plan.keys(),
            "unbound_claim",
        )
    _require(bool(plan) and bool(request.required), "empty", "pending")
    refs = tuple(
        dict.fromkeys(u.source for k, r in plan.items() if k in rows for u in r.uses)
    )
    batch = resolver(request, refs)
    if type(batch) is not EvidenceBatch:
        raise _Hold("authority", "pending")
    verified = verifier.verify(request, submission, batch)
    if verified is not True:
        raise _Hold("authority", "pending" if verified is None else "invalid")
    index = _resolve(request, refs, batch)
    formal_grant = _grant(request.intake, grant_verifier)
    authority = _unique((*_operation(request), *batch.authority))
    formal = request.intake.versions() if request.intake else ()
    required_pins = _unique(
        (
            *authority,
            *formal,
            *dependencies,
            *(k.scope for k in plan),
            *(row.pin for row in submission.rows if row.pin),
            *(p for row in submission.rows for p in row.dependencies),
            *(u.origin.scope for r in request.plan for u in r.uses),
            *(u.source.pin for r in request.plan for u in r.uses),
            *(p for group in index.pins.values() for p in group),
            *(
                pin
                for r in batch.records
                if (recording := r.lineage.recording)
                for pin in (recording.pin, recording.original_scope)
            ),
        )
    )
    # Read the full receipt inventory once, even for a subset of a batch.
    # Only each row's own selected receipts may support that row.
    audit = set(history)
    _require(
        audit.isdisjoint(required_pins) and audit.isdisjoint(index.receipts),
        "history-overlap",
    )
    versions = _unique((*required_pins, *index.receipts, *history))
    all_views, now = _snapshot(
        store, request, versions, batch.authority, grant_verifier
    )
    views = {p: all_views[p] for p in required_pins}
    for p in (*authority, *dependencies):
        _current(p, views[p], now)
        _require(not _watch(p, views[p]), "watch")
    for pin in history:
        view = all_views[pin]
        if view.gaps:
            raise _Hold(view.gaps[0], "pending", d.GAP_REMEDIES[view.gaps[0]])
        _require(
            view.status != "missing" and view.version is not None, "missing", "pending"
        )
    gaps = _formal(request, rows, views, formal_grant, presence)
    results = {
        k: _row(r, rows[k], index, views, now, gaps)
        for k, r in plan.items()
        if k in rows
    }
    decisions = tuple(pair[0] for pair in results.values())
    passed = {r.key for r in decisions if r.proof}
    missing = tuple(k for k in request.required if k not in passed)
    order = dict.fromkeys((*request.required, *results))
    readings = tuple(
        results[k][1]
        if k in results
        else stages.Reading(
            target=k.target, revision=k.revision, stage=k.stage, state="absent"
        )
        for k in order
    )
    zone = clock.zone(
        request.publication.zone
        if request.publication and request.publication.zone is not None
        else "UTC"
    )
    statement = stages.render(request.names, readings, zone)
    _scan(rules, submission, request.names, statement)

    def hold(
        reason: str, status: Status = "invalid", remedy: str | None = None
    ) -> ClaimResult:
        return ClaimResult(
            verdict="hold",
            status=status,
            reason=reason,
            remedy=remedy or "supply_evidence",
            decisions=decisions,
            missing=missing,
        )

    failures = [r for r in decisions if r.verdict == "hold"]
    if failures:
        # A wait for other work must never hide an integrity failure.
        first = next((r for r in failures if r.status == "invalid"), failures[0])
        if all(
            r.reason == "empty"
            and r.status == "pending"
            and r.remedy in ("supply_claim", "verify_evidence")
            for r in failures
        ):
            if len(decisions) > 1:
                if len({r.key.target for r in decisions}) > 1 and all(
                    r.key.stage == "live" for r in decisions
                ):
                    return hold("one-of-two", "pending")
                return hold("bundled", "pending")
            if (
                len([line for line in visible.splitlines() if line.strip()]) > 1
                or ". " in visible
                or any(
                    s.kind in ("inline_code", "link", "fence", "blockquote")
                    for s in spans
                )
            ):
                return hold("mixed-assertion", "pending")
        return hold(first.reason or "wrong-proof", first.status, first.remedy)
    if (
        request.boundary in ("handoff", "acceptance")
        and visible.strip().casefold().rstrip(".!") == "done"
        and submission.statement is None
    ):
        return hold("bare-done")
    if submission.statement is not None and submission.statement != statement:
        return hold(
            "bare-done"
            if submission.statement.strip().casefold() == "done."
            else "implied-promotion"
        )
    if not set(request.promote) <= passed or (
        request.boundary == "release" and (missing or len(passed) != len(decisions))
    ):
        return hold("implied-promotion")
    partial = bool(missing or gaps or len(passed) != len(decisions))
    proof = None
    if not partial and request.boundary != "draft" and request.scope is not None:
        proof = BatchProof(
            scope=request.scope,
            run=request.run,
            workflow=request.workflow,
            release_id=request.release_id,
            required=request.required,
            claims=tuple(r.proof for r in decisions if r.proof),
            pins=required_pins,
        )
    return ClaimResult(
        verdict="report" if partial else "allow",
        status="pending" if partial else "complete",
        decisions=decisions,
        missing=missing,
        statement=statement,
        proof=proof,
        dependencies=tuple(views[p] for p in dependencies),
        history=tuple(all_views[p] for p in history),
    )


def check_claims(
    store: d.DecisionStore,
    request: ClaimRequest,
    submission: Submission,
    *,
    rules: leak.Ruleset | None = None,
    resolver: Resolver | None = None,
    verifier: ClaimVerifier | None = None,
    grant_verifier: d.GrantVerifier | None = None,
    presence: skills.Report | None = None,
    dependencies: Pins = (),
    history: Pins = (),
) -> ClaimResult:
    """Check at the operation boundary. Never reopen bad inputs in a handler."""
    try:
        return _check(
            store,
            request,
            submission,
            rules,
            resolver,
            verifier,
            grant_verifier,
            presence,
            dependencies,
            history,
        )
    except _Hold as exc:
        return ClaimResult(
            verdict="hold", status=exc.status, reason=exc.reason, remedy=exc.remedy
        )
    except stages.InvalidName:
        return ClaimResult(
            verdict="hold",
            status="invalid",
            reason="display-name",
            remedy="supply_names",
        )
    except HarnessError as exc:
        return ClaimResult(
            verdict="hold", status="pending", reason=exc.code, remedy="verify_inputs"
        )
    except Exception:
        return ClaimResult(
            verdict="hold",
            status="pending",
            reason="unavailable",
            remedy="verify_inputs",
        )
