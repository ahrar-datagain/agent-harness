"""Shared synthetic decisions. No actor, input or grant is taken from the host."""

import datetime as dt
import hashlib
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Literal, overload

from harness_core import clock, leak, paths, skills
from harness_core import decisions as d
from harness_core.checks import assignment as a
from harness_core.checks import intake

if TYPE_CHECKING:
    from harness_core.checks import scope


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("ascii")).hexdigest()


type AssignedRole = Literal["writer", "reviewer", "watcher"]
type Grant = tuple[d.VersionRef, str, d.Role, d.Action, str, str]
TENANT, UNIT, GROUP, WORKFLOW = map(digest, ("tenant", "unit", "group", "workflow"))
LEAD, ENVIRONMENT, RELEASE = map(digest, ("lead", "environment", "release"))
LEAD_RUN = digest("lead-run")
EXPIRES = clock.utc_stamp(86400 * 10**9)
PERSON = d.Provenance(
    "person", digest("decision"), digest("source"), digest("owner"), "person", LEAD_RUN
)


@dataclass
class Authority:
    """An independent list of exact grants, with an audit of attempted uses."""

    grants: set[Grant] = field(default_factory=set[Grant])
    calls: list[Grant] = field(default_factory=list[Grant])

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
        terms = scope, actor, role, action, target, run
        self.calls.append(terms)
        return scope.ref.kind == "scope" and terms in self.grants

    def permit_assignment(
        self,
        req: a.Request,
        evidence: a.Reconciliation | None = None,
        *,
        slot: d.VersionRef | None = None,
    ) -> None:
        intent = a.assignment_intent(req, slot=slot, evidence=evidence)
        assert isinstance(intent, a.AssignmentIntent)
        self.grants.add(
            (
                intent.binding.leadership,
                req.actor,
                req.actor_role,
                intent.action,
                intent.target,
                req.run,
            )
        )


def grant_event(
    store: d.DecisionStore,
    name: str,
    body: d.Scope,
    *,
    generation: int = 1,
    sequence: int = 1,
    unit: str = UNIT,
    origin: d.Provenance = PERSON,
) -> d.Event:
    key = d.DecisionKey(
        store.tenant,
        store.project,
        unit,
        body.allowed[0],
        generation,
        digest(f"{name}-{generation}"),
    )
    return d.Event(
        d.RecordRef(key, "scope", digest(name)),
        key.input_digest[:32],
        sequence,
        origin,
        body,
    )


def withdraw(store: d.DecisionStore, pin: d.VersionRef) -> None:
    store.invalidate(
        pin.ref,
        "revoked",
        expected_revision=pin.revision,
        event_id=digest(f"stop-{pin.position}")[:32],
        sequence=pin.revision + 1,
        provenance=PERSON,
    )


def read(
    store: d.DecisionStore,
    pin: d.VersionRef,
    body: d.Scope,
    run: str,
    *,
    boundary: Literal["changed", "start", "resume"] = "start",
    origin: str = "person",
) -> intake.IntakeResult:
    request = intake.IntakeRequest(
        boundary,
        pin,
        body.actor,
        body.role,
        body.targets[0],
        run,
        body.policy_version,
        body.workflow,
        RELEASE,
        ENVIRONMENT,
        "local",
        "private",
        0,
        0,
        ("files_present",),
        (),
        None,
        None,
        None,
    )
    facts = {
        name: skills.Observation(
            RELEASE, "ok" if name == "files_present" else "unmeasured"
        )
        for name in intake.SUBJECTS
    }
    presence = skills.Report(
        RELEASE, (skills.Row(0, 0, "ok", None, "ok", "none", None, facts),), 1
    )
    intake_grant = Authority(
        {
            (
                pin,
                body.actor,
                body.role,
                request.scope.ref.key.action,
                intake.intake_target(request),
                run,
            )
        }
    )
    return intake.read_intake(
        store,
        request,
        presence,
        verifier=intake_grant,
        origin=origin,
        resolve_original=lambda candidate, provenance: (
            pin if candidate == pin and provenance == PERSON else None
        ),
    )


@dataclass(frozen=True)
class Setup:
    store: d.DecisionStore
    clock: clock.ManualClock
    verifier: Authority
    original: intake.IntakeResult
    approved: d.Scope
    result: intake.IntakeResult
    run: str
    routes: a.RouteConfig
    claims: a.Claims
    leadership: d.VersionRef
    follow: a.Request | None
    slot: d.VersionRef | None


@contextmanager
def prepare(
    project: str,
    *,
    action: d.Action,
    targets: tuple[str, ...],
    role: AssignedRole | Literal["lead"] = "writer",
    conditions: tuple[str, ...] = (),
    exclusions: tuple[str, ...] = (),
    claimed: tuple[str, ...] | None = None,
) -> Generator[Setup]:
    """Build the same upstream state even before the scope checker exists."""
    assert project in ("acme", "example")
    with TemporaryDirectory() as home:
        timer = clock.ManualClock(0)
        store = d.DecisionStore(
            paths.resolve({"HOME": home}),
            TENANT,
            digest(project),
            clock=timer,
            tz=dt.UTC,
            denylist=leak.Denylist.parse(""),
        )
        lead = d.Scope(
            1,
            WORKFLOW,
            LEAD,
            "lead",
            LEAD,
            ("assign", "send", "verify", "approve_unit"),
            (store.project,),
            (),
            (),
            EXPIRES,
        )
        leadership = store.append(
            grant_event(store, "lead", lead, unit=store.project), expected_revision=0
        ).version
        routes = a.RouteConfig.from_dict(
            {
                "version": 1,
                "bindings": [
                    {
                        "tenant": TENANT,
                        "environment": ENVIRONMENT,
                        "project": store.project,
                        "lead": LEAD,
                        "deputy": None,
                        "generation": 1,
                        "leadership": leadership.to_dict(),
                        "source_digest": PERSON.source_digest,
                    }
                ],
            }
        )
        resources = targets if claimed is None else claimed
        claims = a.Claims(
            TENANT,
            store.project,
            UNIT,
            GROUP,
            1,
            tuple(a.Resource(t, TENANT, store.project, UNIT) for t in resources),
        )
        actor = digest(role)
        run = LEAD_RUN if role == "lead" else digest(f"{role}-run")
        authority = Authority()
        assigned = None
        slot = None
        if role != "lead":
            launch = a.Request(
                routes,
                store.check_current(leadership),
                claims,
                LEAD,
                "lead",
                LEAD_RUN,
                ENVIRONMENT,
                actor,
                UNIT,
                role,
                "launch",
                1,
                RELEASE,
                clock.utc_stamp(0),
                0,
                1,
                digest("launch")[:32],
            )
            authority.permit_assignment(launch)
            reservation = a.reserve_assignment(store, launch, verifier=authority)
            assert reservation.launch and reservation.receipt
            evidence = a.Reconciliation(
                reservation.receipt.version,
                actor,
                "confirmed",
                d.Provenance(
                    "recorder",
                    digest("service"),
                    digest("seen"),
                    digest("observer"),
                    "recorder",
                    LEAD_RUN,
                ),
            )
            confirm = replace(
                launch, expected_revision=1, sequence=2, event_id=digest("confirm")[:32]
            )
            authority.permit_assignment(confirm, evidence)
            confirmed = a.reconcile_assignment(
                store, confirm, evidence, verifier=authority
            )
            assert confirmed.verdict == "allow" and confirmed.receipt
            slot = confirmed.receipt.version
            assigned = replace(
                launch,
                operation="follow_up",
                expected_revision=slot.revision,
                sequence=3,
                event_id=digest("follow")[:32],
            )
            authority.permit_assignment(assigned, slot=slot)
            assert (
                a.check_current_assignment(
                    store, assigned, slot, verifier=authority
                ).verdict
                == "allow"
            )

        root = replace(
            lead,
            allowed=(action,),
            targets=targets,
            conditions=conditions,
            exclusions=exclusions,
        )
        parent = store.append(
            grant_event(store, "instruction", root), expected_revision=0
        ).version
        original = read(store, parent, root, LEAD_RUN, boundary="changed")
        assert original.verdict == "allow" and original.change == parent
        approved = replace(root, actor=actor, role=role, parent=parent)
        event = grant_event(
            store,
            "effective",
            approved,
            origin=replace(
                PERSON, source="delegation", actor=LEAD, role="lead", run=run
            ),
        )
        pin = store.append(event, expected_revision=0).version
        result = read(store, pin, approved, run)
        assert result.verdict == "allow" and result.scope == pin
        authority.calls.clear()
        yield Setup(
            store,
            timer,
            authority,
            original,
            approved,
            result,
            run,
            routes,
            claims,
            leadership,
            assigned,
            slot,
        )


@dataclass(frozen=True)
class ScopeFixture[RequestT]:
    store: d.DecisionStore
    request: RequestT
    verifier: Authority
    clock: clock.ManualClock
    original: intake.IntakeResult
    leadership: d.VersionRef


@overload
@contextmanager
def scope_fixture(
    project: str,
    *,
    action: d.Action,
    targets: tuple[str, ...],
    role: AssignedRole = "writer",
    conditions: tuple[str, ...] = (),
    exclusions: tuple[str, ...] = (),
    claimed: tuple[str, ...] | None = None,
) -> Generator[ScopeFixture[scope.ScopeRequest]]: ...


@overload
@contextmanager
def scope_fixture(
    project: str,
    *,
    action: d.Action,
    targets: tuple[str, ...],
    role: Literal["lead"],
    conditions: tuple[str, ...] = (),
    exclusions: tuple[str, ...] = (),
    claimed: tuple[str, ...] | None = None,
) -> Generator[ScopeFixture[scope.LeadScopeRequest]]: ...


@contextmanager
def scope_fixture(
    project: str,
    *,
    action: d.Action,
    targets: tuple[str, ...],
    role: AssignedRole | Literal["lead"] = "writer",
    conditions: tuple[str, ...] = (),
    exclusions: tuple[str, ...] = (),
    claimed: tuple[str, ...] | None = None,
) -> Generator[ScopeFixture[scope.ScopeRequest | scope.LeadScopeRequest]]:
    from harness_core.checks import scope

    with prepare(
        project,
        action=action,
        targets=targets,
        role=role,
        conditions=conditions,
        exclusions=exclusions,
        claimed=claimed,
    ) as setup:
        pin = setup.result.scope
        assert pin
        effective = tuple(setup.approved.effective)
        setup.verifier.grants.add(
            (
                pin,
                setup.approved.actor,
                role,
                action,
                scope.target_set_id(effective),
                setup.run,
            )
        )
        if role == "lead":
            lead_target = a.leadership_target(
                setup.routes,
                setup.claims,
                environment=ENVIRONMENT,
                release_id=RELEASE,
            )
            assert isinstance(lead_target, str)
            setup.verifier.grants.add(
                (
                    setup.leadership,
                    LEAD,
                    "lead",
                    "verify",
                    lead_target,
                    setup.run,
                )
            )
            request = scope.LeadScopeRequest(
                setup.result,
                setup.routes,
                setup.claims,
                ENVIRONMENT,
                LEAD,
                setup.run,
                WORKFLOW,
                1,
                RELEASE,
                approved=setup.approved,
            )
        else:
            assert setup.follow and setup.slot
            request = scope.ScopeRequest(
                setup.result,
                setup.follow,
                setup.slot,
                setup.run,
                WORKFLOW,
                1,
                approved=setup.approved,
            )
        yield ScopeFixture(
            setup.store,
            request,
            setup.verifier,
            setup.clock,
            setup.original,
            setup.leadership,
        )
