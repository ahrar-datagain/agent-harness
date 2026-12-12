"""Project typed instructions once, then check every resolved effect as a batch.

Only the trusted planner supplies clauses and approved terms. A Plan is a
proposal to record with the decision store's normal revision checks. Neither
a proposal nor a past check is a transferable grant. A hold by the owner
withdraws the relevant parent through DecisionStore.invalidate. The caller
must check at the effect, with the complete destinations from its adapter,
and apply any additional guards (such as production contact or dispatch).
"""

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Literal

from harness_core import decisions as d
from harness_core.checks import assignment as a
from harness_core.checks.intake import IntakeResult
from harness_core.decisions.model import Digest, Fact
from harness_core.errors import HarnessError


def _digest(value: object) -> bool:
    return type(value) is str and re.fullmatch("[0-9a-f]{64}", value) is not None


def target_set_id(targets: tuple[str, ...]) -> str:
    """Hash sorted unique fixed-width ASCII identifiers, even for one element."""
    if type(targets) is not tuple or not targets or not all(map(_digest, targets)):
        raise HarnessError("scope_invalid_targets")
    return hashlib.sha256("".join(sorted(set(targets))).encode("ascii")).hexdigest()


def assessed(required: tuple[str, ...], sources: tuple[tuple[str, str], ...]) -> bool:
    """Check exact coverage before sequencing. The planner verifies each source."""
    try:
        if type(required) is not tuple or type(sources) is not tuple:
            return False
        identities = set(required)
        return (
            bool(identities)
            and len(identities) == len(required) == len(sources)
            and all(map(_digest, required))
            and all(type(row) is tuple and len(row) == 2 for row in sources)
            and identities == {item for item, _ in sources}
            and all(_digest(source) for _, source in sources)
        )
    except Exception:
        return False


@dataclass(frozen=True)
class Instruction:
    """One interpretation, split by action and by distinct conditions.

    For assent the planner resolves the selected proposal to its exact
    clauses. Delegation requires an explicit parent limit for each action.
    """

    clauses: tuple[d.Scope, ...]
    supersedes: d.VersionRef | None = None
    withdraw: bool = False
    assent: bool = False
    pending: tuple[str, ...] = ()
    selected: str | None = None
    delegated: bool = False


@dataclass(frozen=True)
class Plan:
    origin: d.VersionRef | None
    clauses: tuple[d.Scope, ...]
    verdict: Literal["allow", "hold", "report"]
    reason: str | None = None


def _intersect(clause: d.Scope, limit: d.Scope) -> d.Scope | None:
    if (clause.actor, clause.role) != (limit.actor, limit.role):
        return None
    exclusions = tuple(dict.fromkeys((*clause.exclusions, *limit.exclusions)))
    eligible = clause.effective & limit.effective
    targets = tuple(target for target in clause.targets if target in eligible)
    if not targets:
        return None
    narrowed = replace(
        clause,
        targets=targets,
        exclusions=exclusions,
        conditions=tuple(dict.fromkeys((*clause.conditions, *limit.conditions))),
        expires=min(clause.expires, limit.expires),
    )
    return narrowed if narrowed.narrows(limit) else None


def _plan(
    current: IntakeResult,
    previous: Plan | None,
    *,
    interpret: Callable[[], Instruction],
    limits: tuple[d.Scope, ...] = (),
) -> Plan:
    if (
        type(current) is not IntakeResult
        or (previous is not None and type(previous) is not Plan)
        or type(limits) is not tuple
        or any(type(item) is not d.Scope for item in limits)
    ):
        return Plan(None, (), "hold", "unavailable")
    origin = current.change
    if origin is None:
        return previous or Plan(None, (), "report")
    if (
        current.verdict != "allow"
        or current.unmet
        or origin != current.scope
        or not current.sources
        or current.sources[0] != origin
        or origin.ref.kind != "scope"
    ):
        return Plan(None, (), "hold", "unverified")
    old = previous.origin if previous else None
    if previous and old:
        key, prior = origin.ref.key, old.ref.key
        if (key.tenant, key.project, key.unit) != (
            prior.tenant,
            prior.project,
            prior.unit,
        ):
            return Plan(None, (), "hold", "context")
        if origin == old or origin.position < old.position:
            return previous
        if origin.position == old.position:
            return Plan(None, (), "hold", "conflict")
    instruction = interpret()
    if (
        type(instruction) is not Instruction
        or type(instruction.clauses) is not tuple
        or any(type(clause) is not d.Scope for clause in instruction.clauses)
    ):
        return Plan(None, (), "hold", "unavailable")
    if instruction.supersedes != old:
        return Plan(origin, (), "hold", "supersession")
    if instruction.withdraw or not instruction.clauses:
        return Plan(origin, (), "hold", "withdrawn")
    if instruction.assent:
        choices = instruction.pending
        if (
            not choices
            or type(choices) is not tuple
            or len(set(choices)) != len(choices)
            or not all(map(_digest, choices))
            or (
                len(choices) != 1
                if instruction.selected is None
                else instruction.selected not in choices
            )
        ):
            return Plan(origin, (), "hold", "assent")
    result: list[d.Scope] = []
    for clause in instruction.clauses:
        if (
            len(clause.allowed) != 1
            or clause.parent != origin
            or clause.lead != current.lead
        ):
            return Plan(origin, (), "hold", "unbound")
        if not clause.effective:
            return Plan(origin, (), "hold", "excluded")
        if instruction.delegated:
            if not limits or not all(clause.narrows(parent) for parent in limits):
                return Plan(origin, (), "hold", "child-widen")
        else:
            for limit in limits:
                narrowed = _intersect(clause, limit)
                if narrowed is None:
                    return Plan(origin, (), "hold", "outside-plan")
                clause = narrowed
        result.append(clause)
    return Plan(origin, tuple(result), "allow")


def plan_scope(
    current: IntakeResult,
    previous: Plan | None,
    *,
    interpret: Callable[[], Instruction],
    limits: tuple[d.Scope, ...] = (),
) -> Plan:
    """Reuse the recorded original through relays, resumes and passive inputs.

    Limits are cumulative constraints for the same actor. Separate independent
    effects before applying distinct constraints. Only a new verified change
    can supersede an earlier plan, including a withdrawal.
    """
    try:
        return _plan(current, previous, interpret=interpret, limits=limits)
    except HarnessError as exc:
        return Plan(None, (), "hold", exc.code)
    except Exception:
        return Plan(None, (), "hold", "unavailable")


@dataclass(frozen=True)
class Destination(Fact):
    """Actual action and opaque resource resolved by the trusted route."""

    action: d.Action
    target: Digest
    route: Literal["direct", "patch", "shell", "remote", "delegate", "report"]


@dataclass(frozen=True)
class ScopeRequest:
    intake: IntakeResult
    assignment: a.Request
    assignment_version: d.VersionRef
    run: str
    workflow: str
    policy_version: int
    approved: d.Scope = field(kw_only=True)


@dataclass(frozen=True)
class LeadScopeRequest:
    intake: IntakeResult
    routes: a.RouteConfig
    claims: a.Claims
    environment: str
    actor: str
    run: str
    workflow: str
    policy_version: int
    release_id: str
    approved: d.Scope = field(kw_only=True)


@dataclass(frozen=True)
class ScopeResult:
    verdict: Literal["allow", "hold", "report"]
    reason: str | None = None
    remedy: str | None = None
    scope: d.VersionRef | None = None
    destinations: tuple[Destination, ...] = ()
    dependencies: tuple[d.View, ...] = ()


def _hold(reason: str, remedy: str = "refresh_scope") -> ScopeResult:
    return ScopeResult("hold", reason, remedy)


def _verified(
    verifier: d.GrantVerifier | None,
    pin: d.VersionRef,
    actor: str,
    role: d.Role,
    action: d.Action,
    target: str,
    run: str,
) -> bool:
    if verifier is None:
        return False
    return (
        verifier.verify(
            pin, actor=actor, role=role, action=action, target=target, run=run
        )
        is True
    )


_DIRECT_LEAD_ACTIONS: tuple[d.Action, ...] = ("publish", "deploy", "release")


def _role_permits(role: d.Role, action: d.Action) -> bool:
    if action in ("read", "investigate", "report", "verify"):
        return True
    if role == "reviewer":
        return action == "review"
    if role == "watcher":
        return action == "watch"
    if role == "lead":
        return action in (
            "plan",
            "send",
            "review",
            "approve",
            "approve_unit",
            *_DIRECT_LEAD_ACTIONS,
        )
    return role == "writer" and action in (
        "edit",
        "write",
        "test",
        "build",
        "plan",
        "publish",
        "deploy",
        "release",
        "delegate",
    )


def _absence(views: tuple[d.View, ...], expected: int) -> ScopeResult | None:
    if len(views) != expected:
        return _hold("incomplete")
    for view in views:
        if view.gaps:
            return _hold(view.gaps[0], d.GAP_REMEDIES[view.gaps[0]])
        if view != d.View("missing"):
            return _hold("existing_decision", "review_premise")
    return None


def _snapshot(
    store: d.DecisionStore,
    request: ScopeRequest | LeadScopeRequest,
    pin: d.VersionRef,
    leadership: d.VersionRef,
    dependencies: tuple[d.VersionRef, ...],
    absent_families: tuple[d.Family, ...],
    destinations: tuple[Destination, ...],
) -> ScopeResult:
    slot = (request.assignment_version,) if isinstance(request, ScopeRequest) else ()
    sources = request.intake.sources
    versions = tuple(dict.fromkeys((leadership, *slot, *sources, *dependencies)))
    batch = store.check_many((*versions, *absent_families))
    views = batch[: len(versions)]
    if len(views) != len(versions):
        return _hold("incomplete")
    by_pin = dict(zip(versions, views, strict=True))
    extra = tuple(by_pin[version] for version in dependencies)

    def refuse(reason: str, remedy: str = "refresh_scope") -> ScopeResult:
        return ScopeResult("hold", reason, remedy, dependencies=extra)

    for version, view in by_pin.items():
        if view.gaps:
            gap = view.gaps[0]
            return refuse(gap, d.GAP_REMEDIES[gap])
        if view.status != "current":
            return refuse("revoked" if view.status == "invalidated" else view.status)
        if (
            view.version != version
            or view.record is None
            or view.record.kind != version.ref.kind
            or view.provenance is None
            or view.sequence is None
            or view.invalidation is not None
        ):
            return refuse("unbound")
    # Extra dependencies can intentionally cross runs. Their owner checks
    # their meaning, actor and window against the returned ordered views.
    for source in sources:
        provenance = by_pin[source].provenance
        if not provenance or provenance.run != request.run:
            return refuse("run")
        if provenance.source == "file":
            return refuse("scope")
    grant = by_pin[pin]
    if (
        type(grant.record) is not d.Scope
        or grant.record != request.approved
        or not grant.provenance
        or grant.provenance.source not in ("person", "policy", "delegation")
    ):
        return refuse("scope")
    if isinstance(request, LeadScopeRequest):
        if destinations[0].action in _DIRECT_LEAD_ACTIONS and (
            grant.provenance.source not in ("person", "policy")
            or grant.record.parent is not None
        ):
            return refuse("direct-grant")
        lead = a.check_leadership(
            by_pin[leadership],
            request.routes,
            request.claims,
            actor=request.actor,
            environment=request.environment,
            action="verify",
        )
        if lead.verdict != "allow":
            return refuse(
                lead.reason or "leadership", lead.remedy or "refresh_leadership"
            )
    else:
        req = request.assignment
        lead = a.check_leadership(
            by_pin[leadership],
            req.routes,
            req.claims,
            actor=request.approved.lead,
            environment=req.environment,
            action="send",
        )
        if lead.verdict != "allow":
            return refuse(
                lead.reason or "leadership", lead.remedy or "refresh_leadership"
            )
        checked_slot = a.check_slot(
            by_pin[request.assignment_version],
            request.assignment_version,
            leadership=leadership,
            unit=req.unit,
            group=req.claims.group,
            role=req.role,
            destination=req.destination,
            environment=req.environment,
            release_id=req.release_id,
        )
        if checked_slot.verdict != "allow":
            return refuse(
                checked_slot.reason or "assignment",
                checked_slot.remedy or "verify_assignment",
            )
    blocked = _absence(batch[len(versions) :], len(absent_families))
    if blocked:
        return blocked
    return ScopeResult(
        "allow", scope=pin, destinations=destinations, dependencies=extra
    )


def _check(
    store: d.DecisionStore,
    request: ScopeRequest | LeadScopeRequest,
    destinations: tuple[Destination, ...],
    verifier: d.GrantVerifier | None,
    dependencies: tuple[d.VersionRef, ...],
    absent_families: tuple[d.Family, ...],
) -> ScopeResult:
    if (
        type(destinations) is not tuple
        or not destinations
        or any(type(item) is not Destination for item in destinations)
    ):
        return _hold("destinations")
    if all(
        item.action == "investigate" and item.route == "direct" for item in destinations
    ):
        # Advisory only. Existing local read access is still required.
        if absent_families:
            blocked = _absence(store.check_many(absent_families), len(absent_families))
            if blocked:
                return blocked
        return ScopeResult("report")
    action = destinations[0].action
    if action == "investigate" or any(
        item.action != action or (item.route == "report" and action != "report")
        for item in destinations
    ):
        return _hold("action")
    if type(request) not in (ScopeRequest, LeadScopeRequest):
        return _hold("request")
    data, body = request.intake, request.approved
    pin = data.scope
    if (
        type(data) is not IntakeResult
        or data.verdict != "allow"
        or data.unmet
        or type(pin) is not d.VersionRef
        or pin.ref.kind != "scope"
        or not data.sources
        or type(data.sources) is not tuple
        or data.sources[0] != pin
        or type(body) is not d.Scope
        or data.lead != body.lead
        or type(request.policy_version) is not int
        or request.policy_version != body.policy_version
        or request.workflow != body.workflow
        or not _digest(request.run)
    ):
        return _hold("intake", "refresh_intake")
    key = pin.ref.key
    if (
        data.action != action
        or key.action != action
        or body.allowed != (action,)
        or not _role_permits(body.role, action)
    ):
        return _hold("action")
    if isinstance(request, ScopeRequest):
        req = request.assignment
        claims, routes, environment = req.claims, req.routes, req.environment
        if (
            req.operation != "follow_up"
            or req.destination != body.actor
            or req.role != body.role
            or req.release_id != data.release_id
            or req.unit != claims.unit
            or request.assignment_version.ref.family != req.family
            or request.assignment_version.revision != req.expected_revision
            or body.parent is None
        ):
            return _hold("assignment", "verify_assignment")
        slots = (request.assignment_version,)
    else:
        claims, routes, environment = (
            request.claims,
            request.routes,
            request.environment,
        )
        if (
            body.role != "lead"
            or request.actor != body.actor
            or request.actor != body.lead
            or request.release_id != data.release_id
            or not _digest(request.release_id)
        ):
            return _hold("leadership")
        slots = ()
    if (
        a.check_claims(claims).verdict != "allow"
        or claims.unit != key.unit
        or (claims.tenant, claims.project) != (store.tenant, store.project)
    ):
        return _hold("claims", "resolve_claims")
    route = routes.lookup(claims.tenant, environment, claims.project)
    if not route or route.lead != body.lead:
        return _hold("leadership")
    if type(dependencies) is not tuple:
        return _hold("dependencies")
    parents = (body.parent,) if body.parent else ()
    for version in (*slots, *data.sources, *parents, *dependencies):
        if type(version) is not d.VersionRef or (
            version.ref.key.tenant,
            version.ref.key.project,
        ) != (store.tenant, store.project):
            return _hold("context")
    for source in data.sources:
        src = source.ref.key
        if (src.action, src.unit, src.scope_revision) != (
            action,
            key.unit,
            key.scope_revision,
        ):
            return _hold("context")
    effective = body.effective
    claimed = frozenset(resource.ref for resource in claims.resources)
    if not effective or any(
        item.target not in effective or item.target not in claimed
        for item in destinations
    ):
        return _hold("wrong-target", "resolve_destinations")
    if isinstance(request, ScopeRequest):
        assigned = a.check_current_assignment(
            store,
            request.assignment,
            request.assignment_version,
            verifier=verifier,
        )
        if assigned.verdict != "allow":
            return _hold(
                assigned.reason or "assignment", assigned.remedy or "verify_assignment"
            )
    else:
        if action in _DIRECT_LEAD_ACTIONS and body.parent is not None:
            return _hold("direct-grant")
        lead_target = a.leadership_target(
            routes,
            claims,
            environment=environment,
            release_id=request.release_id,
        )
        if isinstance(lead_target, a.Result):
            return _hold(
                lead_target.reason or "leadership",
                lead_target.remedy or "verify_grant",
            )
        if not _verified(
            verifier,
            route.leadership,
            route.lead,
            "lead",
            "verify",
            lead_target,
            request.run,
        ):
            return _hold("leadership", "verify_grant")
    if not _verified(
        verifier,
        pin,
        body.actor,
        body.role,
        action,
        target_set_id(tuple(effective)),
        request.run,
    ):
        return _hold("authority", "verify_grant")
    return _snapshot(
        store,
        request,
        pin,
        route.leadership,
        dependencies,
        absent_families,
        destinations,
    )


def check_current_scope(
    store: d.DecisionStore,
    request: ScopeRequest | LeadScopeRequest,
    destinations: tuple[Destination, ...],
    *,
    verifier: d.GrantVerifier | None,
    dependencies: tuple[d.VersionRef, ...] = (),
    absent_families: tuple[d.Family, ...] = (),
) -> ScopeResult:
    """Check one actual action over the whole batch before any effect.

    The authority must independently resolve the pin, actor, run, conditions,
    policy, claims and approvals. For ScopeRequest, assignment authority uses
    assignment_intent; for LeadScopeRequest, leadership verification uses
    assignment.leadership_target (binding claims, environment, release and
    approved route). Lead publish, release and deploy actions require a direct
    person or policy grant (never a delegated scope). The action scope target is
    target_set_id of Scope.effective (approved targets minus exclusions),
    including for a singleton. An empty effective set never reaches the verifier.
    Local membership restricts each use to that set. A changed destination
    requires another complete check.

    Requested absent families must still be missing in the final snapshot.
    Only allow applies to the returned tuple. Dependency views on a hold are
    diagnostic only. External commits need their own final authorization.
    """
    try:
        if type(absent_families) is not tuple or any(
            type(f) is not d.Family for f in absent_families
        ):
            return _hold("dependencies")
        return _check(
            store, request, destinations, verifier, dependencies, absent_families
        )
    except HarnessError as exc:
        return _hold(exc.code)
    except Exception:
        return _hold("unavailable")
