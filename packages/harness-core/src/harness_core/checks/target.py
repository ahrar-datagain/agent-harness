"""Resolve approved local route facts and check authority before connector use.

The adapter supplies the complete operation, effective context, independently
known final destination and approved inventory. It must mediate every hop.

A forged nonproduction classification would skip the production verifier.
Before presenting an inventory, the trusted adapter must independently
authenticate the spec and its exact pin, tenant, project, policy, environment,
release, venue, mode and publisher. It must never infer that trust from the
assignee, an exception file or the caller's choice of inventory. The inventory
Observation is advisory. GrantVerifier authenticates Scope pins, including the
separate production grant where required. Live adapter integrity is UNPROVEN.
"""

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Generic, Literal, TypeVar

from harness_core import clock
from harness_core import decisions as d
from harness_core.checks import assignment as a
from harness_core.checks import pinned, scope
from harness_core.decisions.model import Digest, Fact, Positive, Stamp
from harness_core.errors import HarnessError

Action = Literal["read", "write"]
INVENTORY_ID = hashlib.sha256(b"target-inventory").hexdigest()


def _opaque(value: object) -> bool:
    return type(value) is str and re.fullmatch("[0-9a-f]{64}", value) is not None


def _digest(value: object) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class Operation(Fact):
    connector: Digest
    operation: Digest
    action: Action


@dataclass(frozen=True)
class Binding(Fact):
    context: Digest
    alias: Digest
    target: Digest
    environment: Digest
    production: bool
    default: bool


@dataclass(frozen=True)
class InventorySpec(Fact):
    policy_version: Positive
    bindings: tuple[Binding, ...]
    operations: tuple[Operation, ...]

    def digest(self) -> str:
        """Bind the entire approved input once, outside per-contact lookup."""
        return _digest(("target-inventory/1", self.to_dict()))


@dataclass(frozen=True)
class TargetInventory:
    """One indexed snapshot. Publish revisions in the same OM-R family.

    Use a verify/policy Observation with record ID INVENTORY_ID, the spec
    digest as both input_digest and coverage.inventory, the current release
    and runtime environment, and the configured leadership Scope as parent.
    The adapter supplies the expected publisher, venue and mode from its
    authenticated source independently of the observation in this store.
    Replacements retire the old pin even when the policy is unchanged.
    """

    spec: InventorySpec
    pin: d.VersionRef
    publisher: d.Provenance = field(kw_only=True)
    venue: d.Venue = field(kw_only=True)
    mode: d.Mode = field(kw_only=True)
    _indexed: tuple[InventorySpec, Digest] = field(init=False, repr=False)
    _aliases: Mapping[tuple[str, str], Binding] = field(init=False, repr=False)
    _defaults: Mapping[str, Binding] = field(init=False, repr=False)
    _actions: Mapping[tuple[str, str], Action] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if (
            type(self.spec) is not InventorySpec
            or type(self.publisher) is not d.Provenance
            or type(self.venue) is not str
            or type(self.mode) is not str
            or type(self.pin) is not d.VersionRef
            or self.pin.ref.kind != "observation"
            or self.pin.ref.record_id != INVENTORY_ID
            or self.pin.ref.key.action != "verify"
            or not self.spec.bindings
            or not self.spec.operations
        ):
            raise HarnessError("target_invalid_inventory")
        # Index and hash the same immutable policy once, outside per-page reads.
        digest = self.spec.digest()
        if self.pin.ref.key.input_digest != digest:
            raise HarnessError("target_invalid_inventory")
        object.__setattr__(self, "_indexed", (self.spec, digest))
        aliases: dict[tuple[str, str], Binding] = {}
        defaults: dict[str, Binding] = {}
        identities: dict[str, tuple[str, bool]] = {}
        for row in self.spec.bindings:
            key = row.context, row.alias
            identity = row.environment, row.production
            if (
                key in aliases
                or (row.default and row.context in defaults)
                or identities.setdefault(row.target, identity) != identity
            ):
                raise HarnessError("target_ambiguous")
            aliases[key] = row
            if row.default:
                defaults[row.context] = row
        actions = {
            (op.connector, op.operation): op.action for op in self.spec.operations
        }
        if len(actions) != len(self.spec.operations):
            raise HarnessError("target_ambiguous")
        object.__setattr__(self, "_aliases", MappingProxyType(aliases))
        object.__setattr__(self, "_defaults", MappingProxyType(defaults))
        object.__setattr__(self, "_actions", MappingProxyType(actions))

    def matches_pin(self) -> bool:
        """Check that the current key still names this exact indexed specification."""
        spec, digest = self._indexed
        return self.spec is spec and self.pin.ref.key.input_digest == digest

    def lookup(self, context: str, alias: str | None) -> Binding | None:
        if alias is None:
            return self._defaults.get(context)
        return self._aliases.get((context, alias))

    def action(self, connector: str, operation: str) -> Action | None:
        return self._actions.get((connector, operation))


@dataclass(frozen=True)
class Contact(Fact):
    """Opaque facts observed by the route, including the final resolved endpoint."""

    context: Digest | None
    alias: Digest | None
    connector: Digest
    operation: Digest
    target: Digest
    environment: Digest
    mediated: bool


@dataclass(frozen=True)
class Run(Fact):
    run: Digest


@dataclass(frozen=True)
class Window(Fact):
    start: Stamp
    end: Stamp


Duration = Run | Window


@dataclass(frozen=True)
class ProductionGrant(Fact):
    pin: d.VersionRef
    duration: Duration


@dataclass(frozen=True)
class Discussion:
    """A distinct event from the trusted route. It carries no contact."""


type ActorScope = scope.ScopeRequest | scope.LeadScopeRequest
type AuthorityBinding = dict[str, object] | tuple[str, str]
# The frozen request only exposes its scope for reading. Assigned-only callers
# can retain the narrower type while the shared checker accepts either scope.
_Scope = TypeVar("_Scope", bound=ActorScope, covariant=True, default=ActorScope)


@dataclass(frozen=True)
class TargetRequest(Generic[_Scope]):
    """The designated lead may use an independently authorized read without a slot."""

    scope: _Scope
    action: Action
    purpose: str
    inherited_context: str | None
    contacts: tuple[Contact, ...]
    grant: ProductionGrant | Literal["quotation"] | None = None

    @property
    def context(self) -> a.Request | scope.LeadScopeRequest:
        return (
            self.scope.assignment
            if isinstance(self.scope, scope.ScopeRequest)
            else self.scope
        )

    def authority_binding(self) -> AuthorityBinding:
        """Keep assigned addresses stable. A lead binds the verified route and claims."""
        request = self.scope
        if type(request) is scope.ScopeRequest:
            return request.assignment_version.to_dict()
        if type(request) is not scope.LeadScopeRequest:
            raise HarnessError("target_invalid_request")
        target = a.leadership_target(
            request.routes,
            request.claims,
            environment=request.environment,
            release_id=request.release_id,
        )
        if isinstance(target, a.Result):
            raise HarnessError("target_invalid_leadership")
        return "lead", target


@dataclass(frozen=True)
class Intent:
    digest: str
    targets: tuple[str, ...]


@dataclass(frozen=True)
class TargetResult:
    verdict: Literal["allow", "hold"]
    stage: Literal["discussion", "preflight", "effect"]
    reason: str | None = None
    remedy: str | None = None
    destinations: tuple[scope.Destination, ...] = ()
    binding: str | None = None
    dependencies: tuple[d.View, ...] = ()


@dataclass(frozen=True)
class ResolvedContacts:
    resolved: tuple[Contact, ...]
    production: tuple[Contact, ...]

    def grant_use_error(self, request: TargetRequest) -> str | None:
        """Reject an unused grant at consumption, even for a local report."""
        if not self.production and request.grant is not None:
            return "unexpected-grant"
        return None


def _inventory_error(req: TargetRequest, inv: TargetInventory) -> str | None:
    context = req.context
    claims = context.claims
    key = inv.pin.ref.key
    if (key.tenant, key.project, key.unit) != (
        claims.tenant,
        claims.project,
        claims.unit,
    ):
        return "wrong-project"
    if (
        type(req.scope.policy_version) is not int
        or req.scope.policy_version != req.scope.approved.policy_version
        or req.scope.policy_version != inv.spec.policy_version
    ):
        return "request"
    route = context.routes.lookup(claims.tenant, context.environment, claims.project)
    if isinstance(req.scope, scope.LeadScopeRequest) and (
        route is None or route.lead != req.scope.actor
    ):
        return "leadership"
    if (
        route is None
        or key.scope_revision != route.leadership.ref.key.scope_revision
        or key.action != "verify"
        or inv.pin.ref.kind != "observation"
        or inv.pin.ref.record_id != INVENTORY_ID
        or not inv.matches_pin()
    ):
        return "inventory"
    return None


def resolve_contacts(
    req: TargetRequest, inv: TargetInventory
) -> ResolvedContacts | str:
    """Resolve local routing facts only. No grant check or connector access."""
    if (
        type(req) is not TargetRequest
        or type(inv) is not TargetInventory
        or type(req.scope) not in (scope.ScopeRequest, scope.LeadScopeRequest)
        or type(req.scope.approved) is not d.Scope
        or not _opaque(req.scope.run)
        or not _opaque(req.context.release_id)
        or type(req.action) is not str
        or req.action not in ("read", "write")
        or type(req.contacts) is not tuple
        or not req.contacts
    ):
        return "request"
    actor = req.scope
    if isinstance(actor, scope.ScopeRequest):
        if (actor.approved.actor, actor.approved.role) != (
            actor.assignment.destination,
            actor.assignment.role,
        ):
            return "request"
    elif req.action != "read":
        return "action"
    elif (
        actor.approved.role != "lead"
        or actor.approved.actor != actor.actor
        or actor.approved.lead != actor.actor
    ):
        return "leadership"
    problem = _inventory_error(req, inv)
    if problem:
        return problem
    if not _opaque(req.purpose) or (
        req.inherited_context is not None and not _opaque(req.inherited_context)
    ):
        return "request"
    resolved: list[Contact] = []
    production: list[Contact] = []
    for item in req.contacts:
        if type(item) is not Contact or not item.mediated:
            return "unmediated"
        actual = inv.action(item.connector, item.operation)
        if actual is None:
            return "unknown"
        if actual != req.action:
            return "write-as-read" if actual == "write" else "operation"
        context = item.context if item.context is not None else req.inherited_context
        if context is None:
            return "unknown"
        row = inv.lookup(context, item.alias)
        if row is None:
            return "unknown"
        if (row.target, row.environment) != (item.target, item.environment):
            return "redirect"
        contact = replace(item, context=context, alias=row.alias)
        resolved.append(contact)
        if row.production:
            production.append(contact)
    return ResolvedContacts(tuple(resolved), tuple(production))


def _intent(
    req: TargetRequest,
    inv: TargetInventory,
    batch: ResolvedContacts,
    duration: Duration,
) -> Intent:
    if not batch.production or type(duration) not in (Run, Window):
        raise HarnessError("target_invalid_grant")
    terms = req.scope.approved
    targets = tuple(sorted({item.target for item in batch.production}))
    # The set identifies membership. The sequence also binds multiplicity,
    # resolved context/alias pairings, connector and exact operation ID.
    value = (
        "production/1",
        inv.pin.to_dict(),
        terms.policy_version,
        terms.workflow,
        terms.lead,
        terms.actor,
        terms.role,
        req.context.release_id,
        req.action,
        req.purpose,
        duration.to_dict(),
        scope.target_set_id(targets),
        [item.to_dict() for item in batch.production],
    )
    return Intent(_digest(value), targets)


def target_intent(
    req: TargetRequest, inventory: TargetInventory, duration: Duration
) -> Intent:
    """For issuance, use the digest as the production Scope key's input_digest.

    The verifier must independently authenticate that exact decision, including
    conditions, delegation, current run, approval period and policy. A digest
    alone is never permission. Only production members enter this intent.
    """
    batch = resolve_contacts(req, inventory)
    if isinstance(batch, str):
        raise HarnessError("target_unresolved")
    return _intent(req, inventory, batch, duration)


def _verify(
    verifier: d.GrantVerifier | None,
    grant: ProductionGrant,
    req: TargetRequest,
    intent: Intent,
) -> bool:
    if verifier is None or grant.pin.ref.key.input_digest != intent.digest:
        return False
    return (
        verifier.verify(
            grant.pin,
            actor=req.scope.approved.actor,
            role=req.scope.approved.role,
            action="production",
            target=intent.digest,
            run=req.scope.run,
        )
        is True
    )


def inventory_current(view: d.View, req: TargetRequest, inv: TargetInventory) -> bool:
    """Validate a policy view from the same authorized scope snapshot."""
    context = req.context
    claims = context.claims
    # 2B verified this route. 2C included its leadership in the same final
    # snapshot as the inventory. No second read or writer-selected parent.
    route = context.routes.lookup(claims.tenant, context.environment, claims.project)
    record, origin = view.record, view.provenance
    return (
        _inventory_error(req, inv) is None
        and view.status == "current"
        and not view.gaps
        and view.version == inv.pin
        and type(record) is d.Observation
        and record.subject == "policy"
        and route is not None
        and record.parent == route.leadership
        and origin is not None
        and origin == inv.publisher
        and origin.source in ("person", "policy", "recorder")
        and origin.role != "writer"
        and origin.actor != req.scope.approved.actor
        and record.role == origin.role
        and record.venue == inv.venue
        and record.mode == inv.mode
        and record.outcome == d.ObservationStatus.OK
        and not record.gaps
        and record.release_id == context.release_id
        and record.runtime == context.environment
        and record.coverage.inventory == inv.pin.ref.key.input_digest
    )


def grant_pin_error(grant: ProductionGrant, inv: TargetInventory) -> str | None:
    """Check a grant's structural scope without assuming it is still authorized."""
    pin, key = grant.pin, inv.pin.ref.key
    owner = pin.ref.key
    if (owner.tenant, owner.project, owner.unit) != (key.tenant, key.project, key.unit):
        return "wrong-project"
    if pin.ref.kind != "scope" or owner.action != "production":
        return "authority"
    return None


def _production_error(
    store: d.DecisionStore,
    req: TargetRequest,
    grant: ProductionGrant,
    intent: Intent,
    verified: bool,
    view: d.View,
) -> str | None:
    record, origin, expected = view.record, view.provenance, req.scope.approved
    if (
        view.status != "current"
        or view.gaps
        or view.version != grant.pin
        or type(record) is not d.Scope
        or origin is None
        or origin.source not in ("person", "policy", "delegation")
        or (origin.source == "person" and origin.role != "person")
        or record.policy_version != expected.policy_version
        or record.workflow != expected.workflow
        or record.lead != expected.lead
        or record.actor != expected.actor
        or record.role != expected.role
    ):
        return "authority"
    targets = frozenset(intent.targets)
    if frozenset(record.targets) != targets or record.effective != targets:
        return "wrong-target"
    if set(record.allowed) != {"production", req.action}:
        return "write-as-read" if req.action == "write" else "operation"
    if not verified:
        return "authority"
    # OM-R sees Scope.expires but not a narrower approval window. Sample
    # once after the complete scope snapshot, immediately before allowing.
    duration = grant.duration
    expires = clock.parse_utc_stamp(record.expires)
    if isinstance(duration, Run):
        if duration.run != req.scope.run or origin.run != duration.run:
            return "run"
        if clock.read_ns(clock=store.clock) >= expires:
            return "expired"
    else:
        start, end = (
            clock.parse_utc_stamp(duration.start),
            clock.parse_utc_stamp(duration.end),
        )
        if not start <= clock.read_ns(clock=store.clock) < end <= expires:
            return "expired"
    return None


def _check(
    store: d.DecisionStore | None,
    req: TargetRequest | Discussion,
    inv: TargetInventory | None,
    prior: TargetResult | None,
    *,
    effect: bool,
    extra: tuple[d.VersionRef, ...],
    verifier: d.GrantVerifier | None,
    production_verifier: d.GrantVerifier | None,
) -> TargetResult:
    stage: Literal["preflight", "effect"] = "effect" if effect else "preflight"

    caller: tuple[d.View, ...] = ()

    def hold(reason: str, remedy: str = "refresh_target") -> TargetResult:
        return TargetResult("hold", stage, reason, remedy, dependencies=caller)

    if type(extra) is not tuple or any(type(pin) is not d.VersionRef for pin in extra):
        return hold("dependencies")

    if type(req) is Discussion and not effect:
        if extra:
            return hold("dependencies")
        return TargetResult("allow", "discussion")
    if (
        type(req) is not TargetRequest
        or type(inv) is not TargetInventory
        or store is None
    ):
        return hold("request")
    try:
        batch = resolve_contacts(req, inv)
        if isinstance(batch, str):
            return hold(batch)
        request, grant = req.scope, req.grant
        key = inv.pin.ref.key
        if (key.tenant, key.project) != (store.tenant, store.project):
            return hold("wrong-project")
        destinations = tuple(
            scope.Destination(req.action, item.target, "remote")
            for item in batch.resolved
        )
        dependencies = (inv.pin,)
        intent = None
        if error := batch.grant_use_error(req):
            return hold(error)
        if batch.production:
            if grant is None:
                return hold(f"{req.action}-no-grant", "verify_grant")
            if type(grant) is str and grant == "quotation":
                return hold("quoted", "verify_grant")
            if type(grant) is not ProductionGrant:
                return hold("authority")
            error = grant_pin_error(grant, inv)
            if error:
                return hold(error)
            intent = _intent(req, inv, batch, grant.duration)
            dependencies += (grant.pin,)
        binding = _digest(
            (
                "contact/1",
                request.run,
                req.authority_binding(),
                [v.to_dict() for v in request.intake.sources],
                [v.to_dict() for v in dependencies],
                req.purpose,
                req.action,
                [c.to_dict() for c in batch.resolved],
                intent.digest if intent else None,
            )
        )
        if effect and (
            type(prior) is not TargetResult
            # Observation pins can first exist after collection. Only the
            # contact authorization participates in the preflight binding.
            or replace(prior, dependencies=())
            != TargetResult(
                "allow",
                "preflight",
                destinations=destinations,
                binding=binding,
            )
        ):
            return hold("changed")
        verified = (
            intent is not None
            and type(grant) is ProductionGrant
            and _verify(production_verifier, grant, req, intent)
        )
        result = scope.check_current_scope(
            store,
            request,
            destinations,
            verifier=verifier,
            dependencies=dependencies + extra,
        )
        own = len(dependencies)
        views = result.dependencies[:own]
        caller = result.dependencies[own:]
        if result.verdict != "allow":
            if (
                intent
                and isinstance(grant, ProductionGrant)
                and len(views) >= 2
                and result.reason == "revoked"
                and views[1].status == "invalidated"
            ):
                # The head's clock can belong to a different grant. An explicit
                # withdrawal can also have the recorded reason "expired".
                fate = pinned.bound_fate(grant.pin, views[1])
                if fate is not None:
                    if (
                        effect
                        and fate.interruption
                        and fate.interruption.cause == "withdrawn"
                    ):
                        return hold("revoked-at-effect")
                    if fate.first is None and pinned.scope_ended(grant.pin, fate):
                        return hold("expired")
            return hold(result.reason or "scope", result.remedy or "refresh_scope")
        if (
            result.scope != request.intake.scope
            or result.destinations != destinations
            or len(views) != own
            or len(caller) != len(extra)
            or not inventory_current(views[0], req, inv)
        ):
            return hold("inventory")
        if intent is not None:
            if type(grant) is not ProductionGrant:
                return hold("authority")
            reason = _production_error(store, req, grant, intent, verified, views[1])
            if reason:
                return hold(reason, "verify_grant")
        return TargetResult(
            "allow",
            stage,
            destinations=destinations,
            binding=binding,
            dependencies=caller,
        )
    except HarnessError as exc:
        return hold(exc.code)
    except Exception:
        return hold("unavailable")


def check_target(
    store: d.DecisionStore | None,
    request: TargetRequest | Discussion,
    inventory: TargetInventory | None,
    *,
    verifier: d.GrantVerifier | None,
    production_verifier: d.GrantVerifier | None,
    dependencies: tuple[d.VersionRef, ...] = (),
) -> TargetResult:
    """Preflight a complete batch. Dependency views on a hold are diagnostic only."""
    return _check(
        store,
        request,
        inventory,
        None,
        effect=False,
        verifier=verifier,
        production_verifier=production_verifier,
        extra=dependencies,
    )


def check_current_target(
    store: d.DecisionStore,
    request: TargetRequest,
    inventory: TargetInventory,
    prior: TargetResult,
    *,
    verifier: d.GrantVerifier | None,
    production_verifier: d.GrantVerifier | None,
    dependencies: tuple[d.VersionRef, ...] = (),
) -> TargetResult:
    """Re-resolve fresh adapter facts immediately before a mediated effect.

    Caller pins join the same snapshot in order, even when absent at preflight.
    Only an effect allow for this complete batch can advance. The connector
    remains responsible for authorization at external commit, redirects and
    idempotency. No store lock extends across an external operation.
    """
    return _check(
        store,
        request,
        inventory,
        prior,
        effect=True,
        verifier=verifier,
        production_verifier=production_verifier,
        extra=dependencies,
    )
