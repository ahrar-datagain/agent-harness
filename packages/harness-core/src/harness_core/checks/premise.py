"""Bind a decision to the next dependent action, using the existing decision store.

A trusted receiver supplies the resolved card or manual map, stable pending
operation, actual destinations, evidence requirements and independent grants.
A watch or activity summary cannot supply any of them. These checks do no
dispatch. The last snapshot includes absent families. The receiver must serialize
first creation with the effect, revalidate at commit and atomically consume
the effect key. A release receipt alone cannot guarantee at-most-once use.
"""

import hashlib
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Literal

from harness_core import decisions as d
from harness_core.checks import assignment, intake, scope
from harness_core.decisions.model import Digest, EventID, Fact, Positive, canonical
from harness_core.errors import HarnessError

Flow = Literal[
    "money",
    "separation",
    "authorization",
    "schema",
    "production",
    "concurrency",
    "journey",
    "routine",
]
Signal = Literal[
    "actor",
    "scope",
    "cost",
    "repeated",
    "cap",
    "capability",
    "shortcut",
    "runtime",
    "requirement",
    "contradiction",
    "path",
    "trust",
    "disputed",
    "consequential",
]
Evidence = Literal["CONFIRMED", "REFUTED", "UNPROVEN"]
type Request = scope.ScopeRequest | scope.LeadScopeRequest
type Destinations = tuple[scope.Destination, ...]


@dataclass(frozen=True, kw_only=True)
class RiskInput(Fact):
    phase: d.Phase
    action: d.Action
    role: d.Role
    mapping: Literal["card", "manual", "unknown"]
    flows: tuple[Flow, ...]
    signals: tuple[Signal, ...]
    evidence: Evidence
    irreversible: bool


@dataclass(frozen=True)
class RiskDecision:
    material: bool
    watch: bool
    reason: str | None


def classify_risk(facts: RiskInput) -> RiskDecision:
    """One classification at planning, first use, changed input and acceptance.

    Materiality survives proof. The caller reuses the already approved decision
    for an identical input, without appointing another watcher.
    """
    if type(facts) is not RiskInput:
        raise HarnessError("premise_invalid")
    if facts.irreversible:
        reason = "irreversible"
    elif facts.mapping == "unknown" or not facts.flows:
        reason = "missing_map"
    elif facts.evidence == "REFUTED":
        reason = "contradiction"
    elif facts.signals:
        reason = facts.signals[0]
    elif any(flow != "routine" for flow in facts.flows):
        reason = "sensitive"
    elif facts.action in (
        "approve",
        "approve_unit",
        "assign",
        "delegate",
        "dispatch",
        "transfer",
        "publish",
        "production",
        "release",
        "deploy",
        "elevate_reviewer",
        "send",
    ):
        reason = "consequential"
    elif facts.evidence != "CONFIRMED" and facts.action not in (
        "read",
        "investigate",
        "report",
        "test",
    ):
        reason = "unproven"
    else:
        return RiskDecision(False, False, None)
    return RiskDecision(
        True, facts.role != "watcher" and facts.action != "watch", reason
    )


@dataclass(frozen=True, kw_only=True)
class Binding(Fact):
    scope: d.VersionRef
    assignment_version: d.VersionRef
    workflow: Digest
    policy_version: Positive
    release_id: Digest
    actor: Digest
    run: Digest
    pending: Digest
    revision: Digest
    target: Digest
    evidence: Digest
    risk: RiskInput


@dataclass(frozen=True, kw_only=True)
class Approval(Fact):
    actor: Digest
    role: d.Role
    run: Digest
    held: d.VersionRef
    proof: d.VersionRef
    event_id: EventID
    proceed_digest: Digest
    runtime: Digest
    venue: d.Venue
    mode: d.Mode


@dataclass(frozen=True)
class PremiseResult:
    verdict: Literal["allow", "hold", "report"]
    reason: str | None = None
    remedy: str | None = None
    end_assignment: bool = False


def _require(ok: bool) -> None:
    if not ok:
        raise HarnessError("premise_invalid")


def _digest(value: object) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


@dataclass(frozen=True, kw_only=True)
class Reading(Fact):
    """One observed requirement, with a source and a calibrated counterexample."""

    requirement: Digest
    source: Digest
    revision: Digest
    observation: Digest
    evidence: Evidence
    calibrated: bool


def assess_proof(
    required: tuple[str, ...], readings: tuple[Reading, ...], *, revision: str
) -> d.Coverage:
    """Issue a coverage receipt only for the exact trusted inventory.

    The caller derives identities and the expected revision independently of
    the submitted results. The authority must resolve the sources and compare
    both hashes before approving. Counts or an OK observation alone cannot.
    """
    _require(type(readings) is tuple and all(type(r) is Reading for r in readings))
    _require(type(required) is tuple and all(type(item) is str for item in required))
    _require(
        scope.assessed(required, tuple((r.requirement, r.source) for r in readings))
    )
    _require(
        all(
            r.revision == revision and r.calibrated and r.evidence == "CONFIRMED"
            for r in readings
        )
    )
    by_id = {r.requirement: r.to_dict() for r in readings}
    return d.Coverage(
        len(required),
        len(readings),
        _digest([revision, required]),
        _digest([by_id[key] for key in required]),
    )


def checkpoint_ref(binding: Binding) -> d.RecordRef:
    """Compete on one stable family, even when the evidence or actor changes."""
    _require(type(binding) is Binding and binding.scope.ref.kind == "scope")
    key = replace(binding.scope.ref.key, input_digest=_digest(binding.to_dict()))
    return d.RecordRef(key, "premise", binding.pending)


def checkpoint_digest(body: d.PremiseCheckpoint) -> str:
    _require(type(body) is d.PremiseCheckpoint)
    return _digest(body.to_dict())


@dataclass(frozen=True)
class _Actors:
    lead: str
    deputy: str | None
    leadership: d.VersionRef
    slot: d.VersionRef
    subject: str
    role: d.Role
    environment: str


def _actors(request: Request) -> _Actors:
    _require(type(request) in (scope.ScopeRequest, scope.LeadScopeRequest))
    assigned = isinstance(request, scope.ScopeRequest)
    terms = request.assignment if assigned else request
    route = terms.routes.lookup(
        terms.claims.tenant, terms.environment, terms.claims.project
    )
    if route is None:
        raise HarnessError("premise_route")
    if isinstance(request, scope.ScopeRequest):
        subject, role, slot = (
            request.assignment.destination,
            request.assignment.role,
            request.assignment_version,
        )
    else:
        subject, role, slot = request.actor, "lead", route.leadership
    _require(subject == request.approved.actor and role == request.approved.role)
    return _Actors(
        route.lead,
        route.deputy,
        route.leadership,
        slot,
        subject,
        role,
        terms.environment,
    )


def _conditions(
    actors: _Actors, request: Request, *extra: d.VersionRef
) -> tuple[tuple[d.Family, int], ...]:
    pins = dict.fromkeys(
        (actors.leadership, actors.slot, *request.intake.sources, *extra)
    )
    return tuple((v.ref.family, v.revision) for v in pins)


def _recorded(subject: d.Provenance | None, actors: _Actors, run: str) -> bool:
    return (
        subject is not None
        and subject.source == "recorder"
        and (subject.actor, subject.role, subject.run)
        == (actors.subject, actors.role, run)
    )


@contextmanager
def _write_errors() -> Generator[None]:
    try:
        yield
    except HarnessError:
        raise
    except Exception:
        raise HarnessError("unavailable") from None


def _require_scope(
    checked: scope.ScopeResult, parent: d.VersionRef, destinations: Destinations
) -> None:
    if checked.verdict != "allow":
        reason = checked.reason or "premise_invalid"
        # HarnessError codes forbid hyphens. Keep the original scope token too.
        raise HarnessError(
            reason.replace("-", "_"),
            detail={"reason": reason} if "-" in reason else None,
        )
    _require(checked.scope == parent and checked.destinations == destinations)


def record_hold(
    store: d.DecisionStore,
    event: d.Event,
    *,
    expected: d.VersionRef | None,
    request: Request,
    destinations: Destinations,
    verifier: d.GrantVerifier | None,
) -> d.Receipt:
    """Require an assigned subject or the configured lead before persisting a dispute."""
    with _write_errors():
        _require(type(event) is d.Event)
        actors = _actors(request)
        body = event.body
        if not isinstance(body, d.PremiseCheckpoint):
            raise HarnessError("premise_invalid")
        _require(
            event.ref.kind == "premise"
            and body.parent == request.intake.scope
            and replace(event.ref.key, input_digest=body.parent.ref.key.input_digest)
            == body.parent.ref.key
            and body.next_action == event.ref.key.action
            and body.release_id == request.intake.release_id
            and body.action_taken in ("hold", "withdraw")
            and body.verdict != "CONFIRMED"
            and _recorded(event.provenance, actors, request.run)
        )
        if expected is not None:
            _require(
                type(expected) is d.VersionRef
                and expected.ref.family == event.ref.family
            )
            prior = store.check_current(expected)
            _require(
                not prior.gaps
                and prior.status in ("current", "held")
                and prior.version == expected
            )
        checked = scope.check_current_scope(
            store, request, destinations, verifier=verifier
        )
        _require_scope(checked, body.parent, destinations)
        return store.append(
            event,
            expected_revision=expected.revision if expected else 0,
            preconditions=_conditions(actors, request),
        )


def approval_target(
    request: Request, destinations: Destinations, binding: Binding, approval: Approval
) -> str:
    """Canonical intent for the independent approve_unit grant, including the successor."""
    actors = _actors(request)
    return _digest(
        [
            binding.to_dict(),
            [item.to_dict() for item in destinations],
            actors.environment,
            actors.lead,
            actors.deputy,
            actors.leadership.to_dict(),
            approval.to_dict(),
            checkpoint_ref(binding).to_dict(),
            approval.held.revision + 1,
        ]
    )


def _matches(
    request: Request, destinations: Destinations, b: Binding, actors: _Actors
) -> bool:
    return (
        b.scope == request.intake.scope
        and b.assignment_version == actors.slot
        and b.workflow == request.workflow
        and b.policy_version == request.policy_version
        and b.release_id == request.intake.release_id
        and b.actor == actors.subject
        and b.run == request.run
        and b.risk.role == actors.role
        and b.risk.action == b.scope.ref.key.action
        and all(item.action == b.risk.action for item in destinations)
        and b.target == scope.target_set_id(tuple(item.target for item in destinations))
    )


def _verified(
    request: Request,
    destinations: Destinations,
    b: Binding,
    a: Approval,
    actors: _Actors,
    verifier: d.GrantVerifier | None,
) -> str | None:
    if (
        verifier is None
        or b.risk.mapping == "unknown"
        or not b.risk.flows
        or b.risk.evidence != "CONFIRMED"
        or a.actor == actors.subject
        or a.run == b.run
        or (a.actor, a.role) not in ((actors.lead, "lead"), (actors.deputy, "deputy"))
        or a.held.ref.family != checkpoint_ref(b).family
        or a.proof.ref.kind != "observation"
        # A replacement slot or a leadership change after this hold
        # requires a new checkpoint, even if the actor has the same name.
        or not max(b.scope.position, actors.slot.position, actors.leadership.position)
        < a.held.position
        < a.proof.position
        or replace(a.proof.ref.key, input_digest=b.scope.ref.key.input_digest)
        != b.scope.ref.key
        or any(
            (pin.ref.key.tenant, pin.ref.key.project)
            != (b.scope.ref.key.tenant, b.scope.ref.key.project)
            for pin in (a.held, a.proof)
        )
    ):
        return None
    target = approval_target(request, destinations, b, a)
    ok = verifier.verify(
        actors.leadership,
        actor=a.actor,
        role=a.role,
        action="approve_unit",
        target=target,
        run=a.run,
    )
    return target if ok is True else None


def _provenance(binding: Binding, approval: Approval, target: str) -> d.Provenance:
    # Preserve the subject run for the common intake checker. The independent
    # grant contains the different approver run as well as that subject run.
    return d.Provenance(
        "recorder",
        target,
        approval.proceed_digest,
        approval.actor,
        approval.role,
        binding.run,
    )


def _clearance(
    request: Request,
    actors: _Actors,
    binding: Binding,
    approval: Approval,
    lead: d.View,
    proof: d.View,
    body: object,
) -> bool:
    route = request.assignment if isinstance(request, scope.ScopeRequest) else request
    if (
        assignment.check_leadership(
            lead,
            route.routes,
            route.claims,
            environment=actors.environment,
            actor=actors.lead,
            action="approve_unit",
        ).verdict
        != "allow"
    ):
        return False
    record = proof.record
    return (
        isinstance(body, d.PremiseCheckpoint)
        and body.parent == binding.scope
        and body.phase == binding.risk.phase
        and body.next_action == binding.risk.action
        and body.verdict == "CONFIRMED"
        and body.action_taken == "proceed"
        and body.release_id == binding.release_id
        and body.actual == binding.evidence
        and checkpoint_digest(body) == approval.proceed_digest
        and isinstance(record, d.Observation)
        and record.parent == binding.scope
        and record.release_id == binding.release_id
        and record.subject == "evidence"
        and record.runtime == approval.runtime
        and record.venue == approval.venue
        and record.mode == approval.mode
        and record.role == binding.risk.role
        and record.outcome == d.ObservationStatus.OK
        and not record.gaps
        and record.coverage.expected == record.coverage.observed > 0
        and record.coverage.inventory == body.expected
        and record.coverage.result == body.actual
        and proof.provenance is not None
        and proof.provenance.run == binding.run
        and proof.provenance.source == "recorder"
    )


def _successor(version: d.VersionRef, ref: d.RecordRef, approval: Approval) -> bool:
    return (
        version.ref == ref
        and version.event_id == approval.event_id
        and version.revision == approval.held.revision + 1
        and version.position > approval.proof.position
    )


def release_hold(
    store: d.DecisionStore,
    request: Request,
    destinations: Destinations,
    binding: Binding,
    event: d.Event,
    *,
    approval: Approval,
    verifier: d.GrantVerifier | None,
) -> d.Receipt:
    """Compare the held predecessor, then conditionally publish just one successor."""
    with _write_errors():
        _require(type(event) is d.Event and type(binding) is Binding)
        actors = _actors(request)
        _require(
            type(approval) is Approval
            and _matches(request, destinations, binding, actors)
        )
        _require(
            event.ref == checkpoint_ref(binding)
            and event.event_id == approval.event_id
            and isinstance(event.body, d.PremiseCheckpoint)
            and checkpoint_digest(event.body) == approval.proceed_digest
        )
        held = store.check_current(approval.held)
        _require(not held.gaps)
        recovery: tuple[d.VersionRef, ...] = ()
        if held.status == "held":
            _require(held.version == approval.held)
            prior, origin = held.record, held.provenance
        else:
            # Recover a lost acknowledgement only while the original hold's
            # first successor is still the head. A later proceed can look identical.
            fate = held.fate
            if fate is None or fate.pin != approval.held or fate.first is None:
                raise HarnessError("premise_invalid")
            first = fate.first
            _require(
                held.status == "invalidated"
                and held.invalidation == "superseded"
                and fate.original.ref == approval.held.ref
                and fate.original.event_id == approval.held.event_id
                and first.cause == "replaced"
                and fate.worst == first
                and held.version == first.version
                and _successor(first.version, event.ref, approval)
                and held.sequence == event.sequence
                and held.record == event.body
            )
            prior, origin = fate.original.body, fate.original.provenance
            recovery = (first.version,)
        _require(
            isinstance(prior, d.PremiseCheckpoint)
            and prior.action_taken in ("hold", "withdraw")
            and prior.parent == binding.scope
            and prior.next_action == binding.risk.action
            and prior.phase == binding.risk.phase
            and prior.release_id == binding.release_id
            and prior.actual != binding.evidence
            and _recorded(origin, actors, binding.run)
        )
        target = _verified(request, destinations, binding, approval, actors, verifier)
        if target is None:
            raise HarnessError("premise_approval")
        change = replace(event, provenance=_provenance(binding, approval, target))
        if recovery:
            _require(held.provenance == change.provenance)
        pins = (actors.leadership, approval.proof, *recovery)
        checked = scope.check_current_scope(
            store, request, destinations, verifier=verifier, dependencies=pins
        )
        _require_scope(checked, binding.scope, destinations)
        _require(len(checked.dependencies) == len(pins))
        lead, proof, *current = checked.dependencies
        _require(
            _clearance(request, actors, binding, approval, lead, proof, event.body)
        )
        if current:
            _require(
                current[0].provenance == change.provenance
                and current[0].record == change.body
                and current[0].sequence == change.sequence
            )
        return store.append(
            change,
            expected_revision=approval.held.revision,
            preconditions=_conditions(actors, request, approval.proof),
        )


def _hold(reason: str, remedy: str = "review_premise") -> PremiseResult:
    return PremiseResult("hold", reason, remedy)


def _dependent(claim: d.View, version: d.VersionRef, binding: Binding) -> bool:
    # The store intentionally keeps honest reports on held records readable.
    # A supported report cannot make an extra dependency safe to rely on.
    record = claim.record
    return (
        intake.claim_supports(claim)
        and isinstance(record, d.Claim)
        and claim.provenance is not None
        and claim.provenance.run == binding.run
        and version in record.dependencies
        and set(record.dependencies) <= {version, binding.scope}
    )


def check_current_premise(
    store: d.DecisionStore,
    request: Request,
    destinations: Destinations,
    binding: Binding,
    *,
    version: d.VersionRef | None,
    approval: Approval | None,
    verifier: d.GrantVerifier | None,
    covered: bool,
    claim: d.VersionRef | None = None,
    release_receipt: d.Receipt | None = None,
) -> PremiseResult:
    """Check the exact next action, even if an activity hint never arrived.

    Pass the actual release receipt and exact version from the trusted map.
    A relied-on claim is additional evidence, never the source of the required
    decision. The superseded hold belongs in the grant, not the current batch.
    """
    try:
        decision = classify_risk(binding.risk)
        ref = checkpoint_ref(binding)
        actors = _actors(request)
        if not _matches(request, destinations, binding, actors):
            return _hold("binding")
        if type(covered) is not bool or not covered and decision.material:
            return PremiseResult("hold", "uncovered", "withhold_capability", True)
        if not decision.material and all(
            item is None for item in (version, claim, approval, release_receipt)
        ):
            # An unrelated operation may proceed. Relabelling an existing
            # dispute as routine must never make that same family disappear.
            state = store.read_family(
                ref.key.unit, ref.key.action, ref.kind, ref.record_id
            )
            if state.gaps:
                return _hold(state.gaps[0], d.GAP_REMEDIES[state.gaps[0]])
            ordinary = scope.check_current_scope(
                store,
                request,
                destinations,
                verifier=verifier,
                dependencies=(state.version,) if state.version is not None else (),
                absent_families=(ref.family,) if state == d.View("missing") else (),
            )
            # Direct investigations can report without inspecting dependencies.
            if ordinary.verdict != "hold" and state != d.View("missing"):
                return _hold("existing_decision")
            return PremiseResult(ordinary.verdict, ordinary.reason, ordinary.remedy)
        if (
            type(approval) is not Approval
            or type(version) is not d.VersionRef
            or type(release_receipt) is not d.Receipt
            or release_receipt.version != version
            or not _successor(version, ref, approval)
            or claim is not None
            and (type(claim) is not d.VersionRef or claim.ref.kind != "claim")
        ):
            return _hold("missing_clearance")
        target = _verified(request, destinations, binding, approval, actors, verifier)
        if target is None:
            return _hold("approval", "verify_grant")
        pins = (actors.leadership, approval.proof, version) + (
            (claim,) if claim else ()
        )
        checked = scope.check_current_scope(
            store, request, destinations, verifier=verifier, dependencies=pins
        )
        if checked.verdict != "allow":
            return _hold(checked.reason or "scope", checked.remedy or "refresh_scope")
        if (
            checked.scope != binding.scope
            or checked.destinations != destinations
            or len(checked.dependencies) != len(pins)
        ):
            return _hold("incomplete")
        leader, proof, proceed, *extra = checked.dependencies
        if (
            proceed.provenance != _provenance(binding, approval, target)
            or not _clearance(
                request, actors, binding, approval, leader, proof, proceed.record
            )
            or extra
            and not _dependent(extra[0], version, binding)
        ):
            return _hold("unbound_decision")
        return PremiseResult("allow")
    except HarnessError as exc:
        return _hold(exc.code)
    except Exception:
        return _hold("unavailable")
