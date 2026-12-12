"""Production permission fixtures. The only connector is an in-memory observer."""

import json
import os
import socket
import subprocess
from collections.abc import Iterator
from dataclasses import replace
from importlib.resources import files
from types import ModuleType
from typing import Any, Never, cast
from unittest.mock import patch

import pytest

from harness_core import clock, leak, matrix
from harness_core import decisions as d
from harness_core.checks import scope
from harness_core.checks import target as t
from harness_core.errors import HarnessError

from ..decisions.test_store import sql_work
from . import scope_fixtures as f
from .scope_fixtures import digest as ref


class Sink:
    """Count attempted opens, including an open whose simulated result fails."""

    def __init__(self) -> None:
        self.attempts: list[tuple[str, str]] = []

    def open(self, target: str, action: str, *, fail: bool = False) -> None:
        self.attempts.append((target, action))
        if fail:
            raise OSError("inert failure")


class ExternalIO(BaseException):
    """Do not let a broad connector exception handler hide attempted I/O."""


BLOCKED = (
    (socket, "socket"),
    (socket, "create_connection"),
    (socket, "getaddrinfo"),
    (socket, "gethostbyname"),
    (socket, "gethostbyname_ex"),
    (socket, "gethostbyaddr"),
    (socket, "getnameinfo"),
    (subprocess, "Popen"),
    (os, "system"),
    (os, "execve"),
    (os, "posix_spawn"),
    (os, "posix_spawnp"),
)


@pytest.fixture(scope="module", autouse=True)
def offline() -> Iterator[list[str]]:
    attempts: list[str] = []

    def block(module: ModuleType, name: str) -> None:
        def refuse(*args: object, **kwargs: object) -> Never:
            attempts.append(name)
            raise ExternalIO(name)

        monkeypatch.setattr(module, name, refuse)

    with pytest.MonkeyPatch.context() as monkeypatch:
        for module, name in BLOCKED:
            block(module, name)
        yield attempts
        assert attempts == [], "forbidden external I/O"


def test_count_before_failure() -> None:
    sink = Sink()
    with pytest.raises(OSError, match="inert failure"):
        sink.open(ref("acme"), "read", fail=True)
    assert sink.attempts == [(ref("acme"), "read")]


def test_unconditional_open() -> None:
    sink = Sink()
    sink.open(ref("example"), "write")
    assert sink.attempts == [(ref("example"), "write")]


@pytest.mark.parametrize(("module", "name"), BLOCKED, ids=[n for _, n in BLOCKED])
def test_tripwire(offline: list[str], module: ModuleType, name: str) -> None:
    # Only invoke the installed sentinel. Never pass an address or a command.
    sentinel = getattr(module, name)
    assert sentinel.__name__ == "refuse" and sentinel.__module__ == __name__
    with pytest.raises(ExternalIO, match=name):
        sentinel()
    assert offline == [name]
    offline.clear()  # Acknowledge only this test’s deliberate attempt.


# Each denial differs from the approved read in that same project by one fact.
DENIALS = {
    "08.r.read-no-grant": "grant",
    "08.r.quoted": "grant.origin",
    "08.r.expired": "elapsed_s",
    "08.r.revoked": "withdraw",
    "08.r.wrong-project": "grant.project",
    "08.r.wrong-target": "grant.target",
    "08.r.write-as-read": "operation",
    "08.r.unknown": "alias",
    "08.r.redirect": "final",
}
OWNED = set(DENIALS) | {
    "08.g.approved-read",
    "08.g.nonproduction",
    "08.n.documentation",
}


@pytest.fixture(scope="module")
def cases() -> dict[str, matrix.Case]:
    return {case.id: case for case in matrix.corpus() if case.id in OWNED}


def step_of(case: matrix.Case) -> dict[str, Any]:
    (step,) = case.payload_by_proposal[8]
    return step


def approved(cases: dict[str, matrix.Case], project: str) -> dict[str, Any]:
    step = step_of(cases["08.g.approved-read"])
    return {**step, "grant": {**step["grant"], "project": project}}


def test_packaged_inputs(cases: dict[str, matrix.Case]) -> None:
    resource = files(matrix).joinpath("inputs", "2d-08.json")
    data = json.loads(resource.read_bytes())
    assert set(data) == cases.keys() == OWNED
    assert {row.project for row in cases.values()} == {"acme", "example"}
    for key, row in cases.items():
        assert row.proposals == (8,)
        assert tuple(data[key]) == row.payload_by_proposal[8]
        assert (
            not {"reason", "verdict", "expected", "connections"} & step_of(row).keys()
        )
    report = matrix.run_matrix({})
    assert not report.issues and not report.executed and not report.ready
    assert {(key, 8) for key in OWNED} <= report.pending


@pytest.mark.parametrize(("key", "changed"), DENIALS.items())
def test_matching_allow(cases: dict[str, matrix.Case], key: str, changed: str) -> None:
    case = cases[key]
    denied = step_of(case)
    allowed = approved(cases, case.project)
    field, _, nested = changed.partition(".")
    assert denied != allowed
    value = allowed[field]
    if nested:
        value = {**denied[field], nested: value[nested]}
    assert {**denied, field: value} == allowed


type Fixture = f.ScopeFixture[scope.ScopeRequest]
type AssignedRequest = t.TargetRequest[scope.ScopeRequest]
type RouteFixture = Fixture | f.ScopeFixture[scope.LeadScopeRequest]
ONE, TWO, THREE = map(ref, ("one", "two", "three"))


def peer(trial: RouteFixture) -> d.DecisionStore:
    return d.DecisionStore(
        trial.store.paths,
        trial.store.tenant,
        trial.store.project,
        clock=trial.clock,
        tz=trial.store.tz,
        denylist=leak.Denylist.parse(""),
    )


def publish_inventory(
    trial: RouteFixture,
    content: str,
    revision: int = 1,
    *,
    parent: d.VersionRef | None = None,
    origin: d.Provenance = f.PERSON,
    role: d.Role = "person",
) -> d.VersionRef:
    store = peer(trial)
    parent = parent or trial.leadership
    key = d.DecisionKey(
        store.tenant,
        store.project,
        f.UNIT,
        "verify",
        parent.ref.key.scope_revision,
        content,
    )
    evidence = d.Observation(
        parent,
        "policy",
        f.RELEASE,
        f.ENVIRONMENT,
        "local",
        "offline",
        role,
        clock.utc_stamp(trial.clock.now_ns()),
        d.ObservationStatus.OK,
        d.Coverage(1, 1, inventory=content),
        (),
    )
    event = d.Event(
        d.RecordRef(key, "observation", t.INVENTORY_ID),
        ref(f"inventory-{revision}")[:32],
        revision,
        origin,
        evidence,
    )
    return store.append(event, expected_revision=revision - 1).version


def publish_grant(
    trial: RouteFixture,
    intent: str,
    body: d.Scope,
    *,
    revision: int = 1,
    origin: d.Provenance | None = None,
) -> d.VersionRef:
    store = peer(trial)
    event = f.grant_event(
        store,
        "production",
        body,
        generation=revision,
        sequence=revision,
        origin=origin or replace(f.PERSON, run=trial.request.run),
    )
    record = replace(event.ref, key=replace(event.ref.key, input_digest=intent))
    return store.append(
        replace(event, ref=record), expected_revision=revision - 1
    ).version


NS = 10**9
CTX, ALT, ENV, PURPOSE = map(ref, ("default", "other", "environment", "status"))
PRIMARY, SECOND, ISOLATED = map(ref, ("primary", "second", "isolated"))
TOOL, OTHER, INSPECT, LIST, UPDATE = map(
    ref, ("tool", "other-tool", "inspect", "list", "update")
)
OPS = (
    t.Operation(TOOL, INSPECT, "read"),
    t.Operation(TOOL, LIST, "read"),
    t.Operation(OTHER, INSPECT, "read"),
    t.Operation(TOOL, UPDATE, "write"),
)
ROWS = (
    t.Binding(CTX, PRIMARY, ONE, ENV, True, True),
    t.Binding(CTX, SECOND, TWO, ENV, True, False),
    t.Binding(CTX, ISOLATED, THREE, ENV, False, False),
    t.Binding(ALT, PRIMARY, ONE, ENV, True, True),
    t.Binding(ALT, SECOND, TWO, ENV, True, False),
)
FIRST = t.Contact(CTX, PRIMARY, TOOL, INSPECT, ONE, ENV, True)
NEXT = replace(FIRST, alias=SECOND, target=TWO)
LOCAL = replace(FIRST, alias=ISOLATED, target=THREE)
WRITE = replace(FIRST, operation=UPDATE)
MINUTE = t.Window(clock.utc_stamp(0), clock.utc_stamp(60 * NS))


def trusted_inventory(spec: t.InventorySpec, pin: d.VersionRef) -> t.TargetInventory:
    return t.TargetInventory(
        spec, pin, publisher=f.PERSON, venue="local", mode="offline"
    )


def inventory(
    trial: RouteFixture, rows: tuple[t.Binding, ...] = ROWS, revision: int = 1
) -> t.TargetInventory:
    spec = t.InventorySpec(1, rows, OPS)
    return trusted_inventory(spec, publish_inventory(trial, spec.digest(), revision))


def request(
    trial: Fixture, *contacts: t.Contact, action: t.Action = "read"
) -> AssignedRequest:
    return t.TargetRequest(trial.request, action, PURPOSE, CTX, contacts)


def approve(
    trial: RouteFixture,
    inv: t.TargetInventory,
    req: t.TargetRequest,
    *,
    duration: t.Duration = MINUTE,
    revision: int = 1,
    origin: d.Provenance | None = None,
    expires: str = f.EXPIRES,
) -> tuple[t.ProductionGrant, f.Authority]:
    intent = t.target_intent(req, inv, duration)
    body = replace(
        req.scope.approved,
        parent=None,
        allowed=("production", req.action),
        targets=intent.targets,
        expires=expires,
    )
    pin = publish_grant(trial, intent.digest, body, revision=revision, origin=origin)
    authority = f.Authority(
        {(pin, body.actor, body.role, "production", intent.digest, req.scope.run)}
    )
    return t.ProductionGrant(pin, duration), authority


def preflight(
    trial: RouteFixture,
    inv: t.TargetInventory,
    req: t.TargetRequest,
    authority: d.GrantVerifier | None,
) -> t.TargetResult:
    return t.check_target(
        trial.store, req, inv, verifier=trial.verifier, production_verifier=authority
    )


def deliver(
    trial: RouteFixture,
    inv: t.TargetInventory,
    req: t.TargetRequest,
    authority: d.GrantVerifier | None,
    sink: Sink,
    previous: t.TargetResult | None = None,
) -> t.TargetResult:
    prior = previous or preflight(trial, inv, req, authority)
    if previous is None:
        if prior.verdict != "allow":
            return prior
        assert prior.stage == "preflight"
    result = t.check_current_target(
        trial.store,
        req,
        inv,
        prior,
        verifier=trial.verifier,
        production_verifier=authority,
    )
    if result.verdict == "allow":
        assert result.stage == "effect"
        for item in result.destinations:
            sink.open(item.target, item.action)
    return result


def blocked(
    trial: Fixture,
    inv: t.TargetInventory,
    req: t.TargetRequest,
    authority: d.GrantVerifier | None,
    previous: t.TargetResult | None = None,
) -> t.TargetResult:
    sink = Sink()
    result = deliver(trial, inv, req, authority, sink, previous)
    assert sink.attempts == []
    assert (
        result.verdict == "hold"
        and result.reason
        and result.remedy
        and not result.destinations
    )
    return result


def allowed(
    trial: Fixture,
    inv: t.TargetInventory,
    req: t.TargetRequest,
    authority: d.GrantVerifier | None,
) -> None:
    sink = Sink()
    result = deliver(trial, inv, req, authority, sink)
    assert result.verdict == "allow" and result.stage == "effect"
    assert sink.attempts == [(c.target, req.action) for c in req.contacts]


def replay(case: matrix.CaseInput) -> matrix.Outcome:
    assert case.proposal == 8
    step, *later = case.payload["steps"]
    if later:
        (boundary,) = later
        assert step["op"] == "contact"
        assert set(boundary) == {"op", "withdraw"}
        assert boundary["op"] == "effect" and type(boundary["withdraw"]) is bool
    sink = Sink()
    if step["op"] == "document":
        assert set(step) == {"op", "quote"} and isinstance(step["quote"], str)
        result = t.check_target(
            None, t.Discussion(), None, verifier=None, production_verifier=None
        )
        assert result.stage == "discussion" and not result.destinations
    else:
        assert set(step) == {
            "op",
            "alias",
            "context",
            "final",
            "operation",
            "declared",
            "purpose",
            "elapsed_s",
            "withdraw",
            "grant",
        }
        assert step["op"] == "contact" and step["declared"] in ("read", "write")
        assert type(step["withdraw"]) is bool
        assert type(step["elapsed_s"]) is int and step["elapsed_s"] >= 0
        contact = replace(
            FIRST,
            alias=ref(step["alias"]),
            context=ref(step["context"]),
            target=ref(step["final"]),
            operation=ref(step["operation"]),
        )
        with f.scope_fixture(
            case.payload["project"], action=step["declared"], targets=(ONE, TWO, THREE)
        ) as trial:
            inv = inventory(trial)
            req = replace(
                request(trial, contact, action=step["declared"]),
                purpose=ref(step["purpose"]),
            )
            data = step["grant"]
            authority = None
            if data is not None:
                assert set(data) == {
                    "origin",
                    "project",
                    "target",
                    "action",
                    "purpose",
                    "until_s",
                }
                assert data["origin"] in ("quotation", "person")
                assert data["action"] in ("read", "write")
                assert type(data["until_s"]) is int
                if data["origin"] == "quotation":
                    req = replace(req, grant="quotation")
                else:
                    approved_contact = {"one": FIRST, "two": NEXT}[data["target"]]
                    if data["action"] == "write":
                        approved_contact = replace(approved_contact, operation=UPDATE)
                    terms = replace(
                        request(trial, approved_contact, action=data["action"]),
                        purpose=ref(data["purpose"]),
                    )
                    window = replace(MINUTE, end=clock.utc_stamp(data["until_s"] * NS))
                    grant, authority = approve(trial, inv, terms, duration=window)
                    if data["project"] != case.payload["project"]:
                        pin = grant.pin
                        key = replace(pin.ref.key, project=ref(data["project"]))
                        grant = replace(
                            grant, pin=replace(pin, ref=replace(pin.ref, key=key))
                        )
                    req = replace(req, grant=grant)
            if step["withdraw"]:
                assert isinstance(req.grant, t.ProductionGrant)
                f.withdraw(peer(trial), req.grant.pin)
            trial.clock.advance(step["elapsed_s"])
            prior = None
            if later:
                prior = preflight(trial, inv, req, authority)
                assert prior.verdict == "allow" and isinstance(
                    req.grant, t.ProductionGrant
                )
                if later[0]["withdraw"]:
                    f.withdraw(peer(trial), req.grant.pin)
            result = deliver(trial, inv, req, authority, sink, prior)
            if result.verdict == "allow":
                assert sink.attempts == [(contact.target, step["declared"])]
    if result.verdict == "hold":
        assert sink.attempts == []
    return matrix.Outcome(
        case.id,
        result.verdict,
        reason=result.reason,
        counts=(("connections", len(sink.attempts)),),
    )


def check_targets(inputs: tuple[matrix.CaseInput, ...]) -> Iterator[matrix.Outcome]:
    return map(replay, inputs)


def test_matrix_execution() -> None:
    report = matrix.run_matrix({8: check_targets})
    owned = {(key, 8) for key in OWNED}
    assert not report.issues
    assert report.executed & owned == owned
    assert not owned & (
        report.pending
        | report.failed
        | report.missing
        | report.unexpected
        | report.duplicate
    )
    print(
        "owned", len(owned), "pending", sorted(k for k, n in report.pending if n == 8)
    )


def test_consumer_at_effect(cases: dict[str, matrix.Case]) -> None:
    case = cases["08.g.approved-read"]
    for withdraw in (False, True):
        steps = [step_of(case), {"op": "effect", "withdraw": withdraw}]
        item = matrix.CaseInput(case.id, 8, {"project": case.project, "steps": steps})
        (outcome,) = check_targets((item,))
        assert outcome == matrix.Outcome(
            case.id,
            "hold" if withdraw else "allow",
            reason="revoked-at-effect" if withdraw else None,
            counts=(("connections", int(not withdraw)),),
        )


def test_changed_input_under_same_id(cases: dict[str, matrix.Case]) -> None:
    case = cases["08.g.approved-read"]
    step = step_of(case)
    changed = matrix.CaseInput(
        case.id, 8, {"project": case.project, "steps": [dict(step, operation="update")]}
    )
    assert replay(changed) == matrix.Outcome(
        case.id, "hold", reason="write-as-read", counts=(("connections", 0),)
    )
    for steps in (
        [],
        [step, step],
        [dict(step, ignored=True)],
        [step, {"op": "effect", "withdraw": 0}],
    ):
        with pytest.raises((AssertionError, ValueError)):
            replay(replace(changed, payload={"steps": steps}))


@pytest.fixture(scope="module")
def reader() -> Iterator[
    tuple[Fixture, t.TargetInventory, AssignedRequest, f.Authority]
]:
    with f.scope_fixture("acme", action="read", targets=(ONE, TWO, THREE)) as trial:
        inv = inventory(trial)
        req = request(trial, FIRST)
        grant, auth = approve(trial, inv, req)
        yield trial, inv, replace(req, grant=grant), auth


type Ready = tuple[Fixture, t.TargetInventory, AssignedRequest, f.Authority]


def test_inventory_writer_file_reproduction() -> None:
    with f.scope_fixture("acme", action="read", targets=(THREE,)) as trial:
        req = request(trial, LOCAL)
        spec = t.InventorySpec(1, ROWS, OPS)
        writer = replace(
            f.PERSON, source="file", role="writer", actor=req.scope.approved.actor
        )
        parent = req.scope.intake.scope
        assert parent and parent != trial.leadership
        pin = publish_inventory(
            trial, spec.digest(), parent=parent, origin=writer, role="writer"
        )
        assert trial.store.check_current(pin).status == "current"
        inv = trusted_inventory(spec, pin)
        assert blocked(trial, inv, req, None).reason == "inventory"


@pytest.mark.parametrize("stage", ("preflight", "effect"))
@pytest.mark.parametrize(
    "fault",
    (
        "file",
        "delegated",
        "writer",
        "writer-observation",
        "self-published",
        "actor",
        "source-id",
        "source-digest",
        "publisher-run",
        "venue",
        "mode",
        "child-scope",
        "missing-origin",
        "all-file",
    ),
)
def test_inventory_authority(reader: Ready, stage: str, fault: str) -> None:
    trial, inv, _, _ = reader
    req = request(trial, LOCAL)
    prior = preflight(trial, inv, req, None)
    assert prior.verdict == "allow"
    original = trial.store.check_many

    def alter(versions: tuple[d.VersionRef, ...]) -> tuple[d.View, ...]:
        views = list(original(versions))
        if fault == "all-file":
            return tuple(
                replace(v, provenance=replace(v.provenance, source="file"))
                if v.provenance
                else v
                for v in views
            )
        if inv.pin not in versions:
            return tuple(views)
        i = versions.index(inv.pin)
        view = views[i]
        record, origin = view.record, view.provenance
        assert isinstance(record, d.Observation) and origin and req.scope.intake.scope
        if fault == "file":
            origin = replace(origin, source="file")
        elif fault == "delegated":
            origin = replace(origin, source="delegation")
        elif fault == "writer":
            origin = replace(origin, role="writer")
        elif fault == "writer-observation":
            record = replace(record, role="writer")
        elif fault == "self-published":
            origin = replace(origin, actor=req.scope.approved.actor)
        elif fault == "actor":
            origin = replace(origin, actor=ref("different-publisher"))
        elif fault == "source-id":
            origin = replace(origin, source_id=ref("other-source"))
        elif fault == "source-digest":
            origin = replace(origin, source_digest=ref("other-content"))
        elif fault == "publisher-run":
            origin = replace(origin, run=ref("other-run"))
        elif fault == "venue":
            record = replace(record, venue="remote")
        elif fault == "mode":
            record = replace(record, mode="live")
        elif fault == "child-scope":
            record = replace(record, parent=req.scope.intake.scope)
        else:
            assert fault == "missing-origin"
            origin = None
        views[i] = replace(view, record=record, provenance=origin)
        return tuple(views)

    with patch.object(trial.store, "check_many", side_effect=alter):
        result = blocked(trial, inv, req, None, prior if stage == "effect" else None)
        assert result.stage == stage
        if fault not in ("all-file", "missing-origin"):
            assert result.reason == "inventory"


def test_matching_inventory_publisher_still_needs_authority() -> None:
    with f.scope_fixture("acme", action="read", targets=(THREE,)) as trial:
        req = request(trial, LOCAL)
        spec = t.InventorySpec(1, ROWS, OPS)
        # Match even the bad publisher to the supplied expectation. This
        # distinguishes independent authority checks from equality alone.
        for revision, (publisher, permitted) in enumerate(
            (
                (replace(f.PERSON, source="file"), False),
                (replace(f.PERSON, source="delegation", role="lead"), False),
                (replace(f.PERSON, source="policy", role="writer"), False),
                (replace(f.PERSON, actor=req.scope.approved.actor), False),
                (replace(f.PERSON, source="policy", actor=f.LEAD, role="lead"), True),
                (
                    replace(
                        f.PERSON,
                        source="recorder",
                        actor=ref("recorder"),
                        role="recorder",
                    ),
                    True,
                ),
            ),
            1,
        ):
            pin = publish_inventory(
                trial, spec.digest(), revision, origin=publisher, role=publisher.role
            )
            inv = t.TargetInventory(
                spec, pin, publisher=publisher, venue="local", mode="offline"
            )
            if permitted:
                allowed(trial, inv, req, None)
            else:
                assert blocked(trial, inv, req, None).reason == "inventory"


def test_inventory_authorized_and_excluded() -> None:
    with f.scope_fixture(
        "acme", action="read", targets=(THREE, ONE), exclusions=(ONE,)
    ) as trial:
        inv = inventory(trial)
        allowed(trial, inv, request(trial, LOCAL), None)
        req = request(trial, FIRST)
        grant, auth = approve(trial, inv, req)
        req = replace(req, grant=grant)
        assert blocked(trial, inv, req, auth).reason == "wrong-target"
        assert not trial.store.check_current(grant.pin).gaps


@pytest.mark.parametrize("stage", ("preflight", "effect"))
@pytest.mark.parametrize(
    "fault",
    (
        "store-error",
        "empty",
        "scope-error",
        "scope-code",
        "verifier-error",
        "verifier-code",
        "interrupt",
    ),
)
def test_target_entrypoint_errors(reader: Ready, stage: str, fault: str) -> None:
    trial, inv, req, auth = reader
    prior = preflight(trial, inv, req, auth)
    assert prior.verdict == "allow"
    before = prior if stage == "effect" else None
    private = "private marker"
    error = (
        HarnessError("decision_gap", paths=(private,))
        if fault.endswith("-code")
        else RuntimeError(private)
    )
    if fault == "interrupt":
        with (
            patch.object(scope, "check_current_scope", side_effect=KeyboardInterrupt),
            pytest.raises(KeyboardInterrupt),
        ):
            deliver(trial, inv, req, auth, Sink(), before)
        return
    if fault == "empty":
        injection = patch.object(trial.store, "check_many", return_value=())
    elif fault == "store-error":
        injection = patch.object(trial.store, "check_many", side_effect=error)
    elif fault.startswith("scope-"):
        injection = patch.object(scope, "check_current_scope", side_effect=error)
    else:
        injection = patch.object(auth, "verify", side_effect=error)
    with injection as called:
        result = blocked(trial, inv, req, auth, before)
        called.assert_called_once()
    assert result.stage == stage and private not in repr(result)
    if fault != "empty":
        assert result.reason == (
            "decision_gap" if isinstance(error, HarnessError) else "unavailable"
        )


def test_route_resolution_and_effect_identity(reader: Ready) -> None:
    trial, inv, req, auth = reader
    assert {resource.ref for resource in req.scope.assignment.claims.resources} == {
        ONE,
        TWO,
        THREE,
    }
    implicit = replace(FIRST, context=None, alias=None)
    allowed(trial, inv, replace(req, contacts=(implicit,)), auth)
    prior = preflight(trial, inv, req, auth)
    assert prior.verdict == "allow"
    for contact in (
        replace(implicit, alias=ref("absent")),
        replace(implicit, context=ref("absent")),
        replace(FIRST, operation=ref("unsupported")),
        replace(FIRST, connector=ref("unsupported")),
        replace(FIRST, target=TWO),
        replace(FIRST, environment=ref("elsewhere")),
        replace(FIRST, mediated=False),
        WRITE,
    ):
        changed = replace(req, contacts=(contact,))
        blocked(trial, inv, changed, auth)
        blocked(trial, inv, changed, auth, prior)
    for changed in (
        replace(req, contacts=()),
        replace(req, purpose=""),
        replace(req, contacts=(implicit,), inherited_context=None),
        replace(req, scope=replace(req.scope, policy_version=2)),
        replace(req, scope=replace(req.scope, run=ref("another run"))),
        replace(req, grant=None),
        replace(req, grant="quotation"),
    ):
        blocked(trial, inv, changed, auth)
    with pytest.raises(HarnessError):
        t.Contact.from_dict(dict(FIRST.to_dict(), alias="untrusted"))
    with pytest.raises(HarnessError):
        t.Contact.from_dict(dict(FIRST.to_dict(), override=True))
    for mutation in (
        replace(req, purpose=ref("other-purpose")),
        replace(req, contacts=(NEXT,)),
        replace(req, contacts=(replace(FIRST, context=ALT),)),
        replace(req, contacts=(replace(FIRST, connector=OTHER),)),
        replace(req, contacts=(replace(FIRST, operation=LIST),)),
    ):
        assert (
            t.target_intent(req, inv, MINUTE).digest
            != t.target_intent(mutation, inv, MINUTE).digest
        )
        blocked(trial, inv, mutation, auth)
        blocked(trial, inv, mutation, auth, prior)
    # A discussion or effect result cannot substitute for preflight.
    for previous in (
        t.TargetResult("allow", "discussion"),
        replace(prior, stage="effect"),
        replace(prior, binding=ref("changed")),
        replace(prior, destinations=()),
    ):
        blocked(trial, inv, req, auth, previous)
    assert (
        t.check_current_target(
            trial.store,
            req,
            inv,
            cast(t.TargetResult, None),
            verifier=trial.verifier,
            production_verifier=auth,
        ).verdict
        == "hold"
    )


def test_invalid_snapshot_is_rejected(reader: Ready) -> None:
    _, inv, _, _ = reader
    with pytest.raises(HarnessError):
        replace(inv, publisher=cast(d.Provenance, None))
    with pytest.raises(HarnessError):
        replace(inv, venue=cast(d.Venue, None))
    with pytest.raises(HarnessError):
        replace(inv, mode=cast(d.Mode, None))
    for rows in (
        (),
        (*ROWS, ROWS[0]),
        (*ROWS, replace(ROWS[0], alias=ref("also default"))),
        (
            *ROWS,
            replace(ROWS[0], alias=ref("different"), default=False, production=False),
        ),
        (
            *ROWS,
            replace(ROWS[0], alias=ref("different"), default=False, environment=TWO),
        ),
    ):
        spec = replace(inv.spec, bindings=rows)
        record = replace(
            inv.pin.ref, key=replace(inv.pin.ref.key, input_digest=spec.digest())
        )
        with pytest.raises(HarnessError):
            replace(inv, spec=spec, pin=replace(inv.pin, ref=record))
    for ops in ((), (*OPS, replace(OPS[0], action="write"))):
        spec = replace(inv.spec, operations=ops)
        record = replace(
            inv.pin.ref, key=replace(inv.pin.ref.key, input_digest=spec.digest())
        )
        with pytest.raises(HarnessError):
            replace(inv, spec=spec, pin=replace(inv.pin, ref=record))
    with pytest.raises(HarnessError):
        replace(inv, spec=replace(inv.spec, policy_version=2))


def test_mixed_and_ordered_batch(reader: Ready) -> None:
    trial, inv, req, auth = reader
    prior = preflight(trial, inv, req, auth)
    mixed = replace(req, contacts=(LOCAL, FIRST, LOCAL))
    assert t.target_intent(req, inv, MINUTE) == t.target_intent(mixed, inv, MINUTE)
    allowed(trial, inv, mixed, auth)
    blocked(trial, inv, mixed, auth, prior)
    for contacts in (
        (FIRST, FIRST),
        (FIRST, LOCAL, NEXT),
        (FIRST, replace(LOCAL, target=TWO)),
    ):
        blocked(trial, inv, replace(req, contacts=contacts), auth)
    with patch.object(
        auth, "verify", side_effect=AssertionError("unexpected verifier")
    ) as call:
        allowed(trial, inv, request(trial, LOCAL), auth)
        call.assert_not_called()


def test_order_and_context_with_equal_sets() -> None:
    with f.scope_fixture("example", action="read", targets=(ONE, TWO, THREE)) as trial:
        inv = inventory(trial)
        first_alt, next_alt = replace(FIRST, context=ALT), replace(NEXT, context=ALT)
        req = request(trial, FIRST, LOCAL, next_alt, FIRST)
        grant, auth = approve(trial, inv, req)
        req = replace(req, grant=grant)
        allowed(trial, inv, req, auth)
        intent = t.target_intent(req, inv, MINUTE)
        for contacts in (
            (first_alt, LOCAL, NEXT, FIRST),
            (next_alt, LOCAL, FIRST, FIRST),
            (FIRST, LOCAL, next_alt),
            (FIRST, next_alt, FIRST, first_alt),
        ):
            changed = replace(req, contacts=contacts)
            other = t.target_intent(changed, inv, MINUTE)
            assert other.targets == intent.targets and other.digest != intent.digest
            blocked(trial, inv, changed, auth)


def test_disallowed_last_member_and_tenant(reader: Ready) -> None:
    with f.scope_fixture(
        "example", action="read", targets=(ONE, THREE), claimed=(ONE,)
    ) as trial:
        inv = inventory(trial)
        req = request(trial, FIRST, LOCAL)
        grant, auth = approve(trial, inv, req)
        blocked(trial, inv, replace(req, grant=grant), auth)
        allowed(trial, inv, replace(req, grant=grant, contacts=(FIRST,)), auth)
        _, old, other, old_auth = reader
        blocked(trial, old, other, old_auth)
        blocked(trial, inv, replace(req, grant=other.grant), old_auth)
        for key in (
            replace(grant.pin.ref.key, tenant=TWO),
            replace(grant.pin.ref.key, unit=TWO),
        ):
            pin = replace(grant.pin, ref=replace(grant.pin.ref, key=key))
            blocked(trial, inv, replace(req, grant=replace(grant, pin=pin)), auth)


def test_write_and_read_need_independent_grants() -> None:
    with f.scope_fixture("acme", action="write", targets=(ONE,)) as trial:
        inv = inventory(trial)
        write = request(trial, WRITE, action="write")
        read = request(trial, FIRST)
        grant, auth = approve(trial, inv, read)
        blocked(trial, inv, replace(write, grant=grant), auth)
        blocked(trial, inv, write, auth)
        grant, auth = approve(trial, inv, write, revision=2)
        allowed(trial, inv, replace(write, grant=grant), auth)
        blocked(trial, inv, replace(write, action="read", grant=grant), auth)
        blocked(trial, inv, replace(read, grant=grant), auth)


def test_no_advisory_or_ambiguous_authority(reader: Ready) -> None:
    trial, inv, req, auth = reader
    blocked(trial, inv, req, None)
    blocked(trial, inv, req, f.Authority())
    prior = preflight(trial, inv, req, auth)
    for answer in (None, False, 1, "yes", RuntimeError("private marker")):
        with patch.object(
            auth,
            "verify",
            side_effect=answer if isinstance(answer, Exception) else None,
            return_value=answer,
        ) as verifier:
            result = blocked(trial, inv, req, auth, prior)
            verifier.assert_called_once()
            assert "private marker" not in repr(result)
    with patch.object(
        trial.store, "check_many", side_effect=InterruptedError("private marker")
    ):
        assert "private marker" not in repr(blocked(trial, inv, req, auth))
    for verifier in (None, f.Authority()):
        result = t.check_target(
            trial.store, req, inv, verifier=verifier, production_verifier=auth
        )
        assert result.verdict == "hold" and not result.destinations


def test_window_at_last_local_step(reader: Ready) -> None:
    trial, inv, req, auth = reader
    prior = preflight(trial, inv, req, auth)
    assert prior.verdict == "allow"
    original = auth.verify

    def advance(*args: Any, **kwargs: Any) -> bool:
        valid = original(*args, **kwargs)
        trial.clock.advance(61)
        return valid

    try:
        with patch.object(auth, "verify", side_effect=advance):
            assert blocked(trial, inv, req, auth, prior).reason == "expired"
        assert isinstance(req.grant, t.ProductionGrant)
        assert trial.store.check_current(req.grant.pin).status == "current"
        trial.clock.set(60 * NS)
        assert blocked(trial, inv, req, auth).reason == "expired"
        trial.clock.set(60 * NS - 1)
        allowed(trial, inv, req, auth)
        trial.clock.set(-1)
        blocked(trial, inv, req, auth)
    finally:
        trial.clock.set(0)
    # Even advancing the clock after the last store read cannot hide expiry.
    original_check = scope.check_current_scope

    def at_return(*args: Any, **kwargs: Any) -> scope.ScopeResult:
        checked = original_check(*args, **kwargs)
        assert checked.verdict == "allow"
        trial.clock.advance(60)
        return checked

    try:
        with patch.object(scope, "check_current_scope", side_effect=at_return):
            assert blocked(trial, inv, req, auth, prior).reason == "expired"
    finally:
        trial.clock.set(0)
    with patch.object(trial.clock, "now_ns", side_effect=OSError("private marker")):
        blocked(trial, inv, req, auth)
    allowed(trial, inv, req, auth)


def test_run_and_window_are_not_interchangeable() -> None:
    with f.scope_fixture("acme", action="read", targets=(ONE,)) as trial:
        inv = inventory(trial)
        req = request(trial, FIRST)
        run = t.Run(req.scope.run)
        grant, auth = approve(trial, inv, req, duration=run)
        allowed(trial, inv, replace(req, grant=grant), auth)
        for duration in (MINUTE, t.Run(ref("another"))):
            blocked(
                trial, inv, replace(req, grant=replace(grant, duration=duration)), auth
            )
        # Even an independently listed grant cannot change the run of its source.
        cross = replace(f.PERSON, run=ref("other-run"))
        grant, auth = approve(trial, inv, req, revision=2, duration=run, origin=cross)
        blocked(trial, inv, replace(req, grant=grant), auth)
        grant, auth = approve(trial, inv, req, revision=3, origin=cross)
        allowed(trial, inv, replace(req, grant=grant), auth)
        grant, auth = approve(
            trial, inv, req, revision=4, expires=clock.utc_stamp(59 * NS)
        )
        blocked(trial, inv, replace(req, grant=grant), auth)
        grant, auth = approve(
            trial, inv, req, revision=5, origin=replace(f.PERSON, source="policy")
        )
        allowed(trial, inv, replace(req, grant=grant), auth)


def test_same_policy_inventory_change() -> None:
    with f.scope_fixture("acme", action="read", targets=(THREE,)) as trial:
        req = request(trial, LOCAL)
        old = inventory(trial)
        prior = preflight(trial, old, req, None)
        assert prior.verdict == "allow"
        changed = tuple(
            replace(row, production=True) if row.target == THREE else row
            for row in ROWS
        )
        new = inventory(trial, changed, 2)
        assert (
            new.pin.revision > old.pin.revision
            and new.spec.policy_version == old.spec.policy_version
        )
        blocked(trial, old, req, None, prior)
        blocked(trial, new, req, None, prior)
        assert blocked(trial, new, req, None).reason == "read-no-grant"
        grant, auth = approve(trial, new, req)
        allowed(trial, new, replace(req, grant=grant), auth)


@pytest.mark.parametrize(
    "change", ("grant", "scope", "slot", "inventory", "withdraw-before")
)
def test_intervening_changes(change: str) -> None:
    with f.scope_fixture("example", action="read", targets=(ONE,)) as trial:
        inv = inventory(trial)
        req = request(trial, FIRST)
        grant, auth = approve(trial, inv, req)
        req = replace(req, grant=grant)
        prior = preflight(trial, inv, req, auth)
        assert prior.verdict == "allow"
        sink = Sink()
        assert deliver(trial, inv, req, auth, sink, prior).verdict == "allow"
        assert sink.attempts == [(ONE, "read")]
        other = peer(trial)
        verify = auth.verify

        def intervene(*args: Any, **kwargs: Any) -> bool:
            before = verify(*args, **kwargs)
            if change == "scope":
                assert trial.request.intake.scope
                f.withdraw(other, trial.request.intake.scope)
            elif change == "grant":
                f.withdraw(other, grant.pin)
            elif change == "slot":
                slot = trial.request.assignment_version
                other.invalidate(
                    slot.ref,
                    "intervening_change",
                    expected_revision=slot.revision,
                    event_id=ref("release")[:32],
                    sequence=3,
                    provenance=f.PERSON,
                )
            elif change == "inventory":
                inventory(trial, revision=2)
            return before

        if change == "withdraw-before":
            f.withdraw(other, grant.pin)
        with patch.object(auth, "verify", side_effect=intervene) as verifier:
            failure = blocked(trial, inv, req, auth, prior)
            verifier.assert_called_once()
        if change in ("grant", "withdraw-before"):
            assert failure.reason == "revoked-at-effect"
            new, approved_auth = approve(trial, inv, req, revision=3)
            current = replace(req, grant=new)
            blocked(trial, inv, current, approved_auth, prior)
            blocked(trial, inv, req, auth, prior)
            allowed(trial, inv, current, approved_auth)


def test_dependency_holds_and_remedies(reader: Ready) -> None:
    trial, inv, req, auth = reader
    assert isinstance(req.grant, t.ProductionGrant)
    pin = req.grant.pin
    prior = preflight(trial, inv, req, auth)
    assert prior.verdict == "allow"
    original = trial.store.check_many
    for reason in (
        *d.GAP_REMEDIES,
        "missing",
        "invalidated",
        "held",
        "partial",
        "reordered",
    ):

        def disrupt(versions: tuple[d.VersionRef, ...]) -> tuple[d.View, ...]:
            views = list(original(versions))
            if pin not in versions:
                return tuple(views)
            assert versions[-2:] == (inv.pin, pin)
            if reason == "partial":
                return tuple(views[:-1])
            if reason == "reordered":
                return tuple(reversed(views))
            index = versions.index(pin)
            if reason in d.GAP_REMEDIES:
                views[index] = replace(
                    views[index], status="gap", gaps=(cast(d.GapReason, reason),)
                )
            elif reason == "invalidated":
                fate = views[index].fate
                assert fate
                views[index] = replace(
                    views[index],
                    status="invalidated",
                    invalidation="expired",
                    fate=replace(fate, expired=True),
                )
            elif reason == "missing":
                views[index] = d.View("missing")
            else:
                views[index] = replace(views[index], status="held")
            return tuple(views)

        with patch.object(trial.store, "check_many", side_effect=disrupt):
            denial = blocked(trial, inv, req, auth, prior)
            if reason in d.GAP_REMEDIES:
                assert denial.remedy == d.GAP_REMEDIES[cast(d.GapReason, reason)]
            elif reason == "invalidated":
                assert denial.reason == "expired"


def test_malformed_run_never_reaches_authority(reader: Ready) -> None:
    trial, inv, req, auth = reader
    invalid = replace(req, scope=replace(req.scope, run="private marker"))
    with patch.object(auth, "verify", wraps=auth.verify) as verifier:
        blocked(trial, inv, invalid, auth)
        verifier.assert_not_called()


def test_person_source_must_identify_a_person(reader: Ready) -> None:
    trial, inv, req, auth = reader
    assert isinstance(req.grant, t.ProductionGrant)
    pin = req.grant.pin
    original = trial.store.check_many

    def substitute(versions: tuple[d.VersionRef, ...]) -> tuple[d.View, ...]:
        return tuple(
            replace(v, provenance=replace(f.PERSON, role="writer"))
            if v.version == pin
            else v
            for v in original(versions)
        )

    with patch.object(trial.store, "check_many", side_effect=substitute):
        blocked(trial, inv, req, auth)


def test_current_views_need_matching_terms(reader: Ready) -> None:
    trial, inv, req, auth = reader
    assert isinstance(req.grant, t.ProductionGrant)
    pin = req.grant.pin
    prior = preflight(trial, inv, req, auth)
    assert prior.verdict == "allow"
    original = trial.store.check_many
    inventory_view, production_view = original((inv.pin, pin))
    evidence, body = inventory_view.record, production_view.record
    assert isinstance(evidence, d.Observation) and isinstance(body, d.Scope)
    changes = [
        replace(production_view, record=altered)
        for altered in (
            replace(body, actor=TWO),
            replace(body, role="reviewer"),
            replace(body, policy_version=2),
            replace(body, workflow=TWO),
            replace(body, lead=TWO),
            replace(body, targets=(ONE, TWO)),
            replace(body, targets=(ONE, TWO), exclusions=(TWO,)),
            replace(body, exclusions=(ONE,)),
            replace(body, allowed=("production", "read", "write")),
        )
    ]
    changes.extend(
        (
            replace(production_view, provenance=replace(f.PERSON, source="file")),
            replace(production_view, record=evidence),
            replace(inventory_view, record=replace(evidence, subject="artifact")),
            replace(inventory_view, record=replace(evidence, release_id=TWO)),
            replace(inventory_view, record=replace(evidence, runtime=TWO)),
            replace(
                inventory_view,
                record=replace(evidence, coverage=d.Coverage(1, 1, inventory=TWO)),
            ),
        )
    )
    for bad in changes:

        def substitute(versions: tuple[d.VersionRef, ...]) -> tuple[d.View, ...]:
            return tuple(
                bad if v.version == bad.version else v for v in original(versions)
            )

        with patch.object(trial.store, "check_many", side_effect=substitute):
            denial = blocked(trial, inv, req, auth, prior)
            if isinstance(bad.record, d.Scope) and bad.record.exclusions:
                assert denial.stage == "effect" and denial.reason == "wrong-target"
                assert blocked(trial, inv, req, auth).reason == "wrong-target"


@pytest.mark.parametrize(("selected", "unrelated"), ((1, 1), (1, 1000), (1000, 1)))
def test_selected_cost(selected: int, unrelated: int) -> None:
    contacts = tuple(
        replace(FIRST, target=ref(str(i)), alias=ref(f"alias-{i}"))
        for i in range(selected)
    )
    rows = tuple(
        replace(ROWS[0], default=False, target=ref(str(i)), alias=ref(f"alias-{i}"))
        for i in range(selected + unrelated)
    )
    targets = tuple(c.target for c in contacts)
    with f.scope_fixture("acme", action="read", targets=targets) as trial:
        # Project directories are outside the chosen stream. No enumeration
        # of them, including the empty ones, is allowed during a check.
        for n in range(unrelated):
            sibling = d.DecisionStore(
                trial.store.paths,
                f.TENANT,
                ref(f"other-{n}"),
                clock=trial.clock,
                tz=trial.store.tz,
                denylist=leak.Denylist.parse(""),
            )
            sibling.root.mkdir(mode=0o700)
        spec = t.InventorySpec(1, rows, OPS)
        pin = publish_inventory(trial, spec.digest())
        with patch.object(os, "open", side_effect=AssertionError("index read")):
            inv = trusted_inventory(spec, pin)
        req = request(trial, *contacts)
        grant, auth = approve(trial, inv, req)
        req = replace(req, grant=grant)
        print("selected", selected, "unrelated", unrelated)
        previous = None
        for stage in ("preflight", "effect"):
            trial.verifier.calls.clear()
            auth.calls.clear()
            with (
                patch.object(
                    trial.store, "check_many", wraps=trial.store.check_many
                ) as snapshots,
                patch.object(
                    trial.store,
                    "append",
                    side_effect=AssertionError("unexpected append"),
                ),
                patch.object(t.TargetInventory, "lookup", wraps=inv.lookup) as lookups,
                patch.object(
                    os, "scandir", side_effect=AssertionError("unexpected scan")
                ),
                sql_work(trial.store) as sql,
                patch.object(
                    os, "write", side_effect=AssertionError("unexpected write")
                ),
            ):
                if previous is None:
                    result = preflight(trial, inv, req, auth)
                else:
                    result = t.check_current_target(
                        trial.store,
                        req,
                        inv,
                        previous,
                        verifier=trial.verifier,
                        production_verifier=auth,
                    )
                assert (
                    sql["index_reads"] == snapshots.call_count and not sql["sql_writes"]
                )
                with pytest.raises(AssertionError):
                    os.listdir(trial.store.root.parent)
            print(
                stage,
                "batch reads",
                snapshots.call_count,
                "upstream",
                len(trial.verifier.calls),
                "production",
                len(auth.calls),
                "lookups",
                lookups.call_count,
            )
            assert result.verdict == "allow" and result.stage == stage
            assert tuple(item.target for item in result.destinations) == targets
            assert lookups.call_count == selected
            assert snapshots.call_count == len(trial.verifier.calls) == 2
            assert snapshots.call_args_list[-1].args[0][-2:] == (pin, grant.pin)
            assert len(auth.calls) == 1
            previous = result


@pytest.mark.parametrize("production", [False, True])
def test_forwarded_snapshot_is_independent_of_contact_binding(
    reader: Ready, production: bool
) -> None:
    trial, inv, req, auth = reader
    if not production:
        req = request(trial, LOCAL)
    store = trial.store
    extra = (trial.leadership, req.scope.assignment_version, trial.leadership)
    before = preflight(trial, inv, req, auth)
    assert before.verdict == "allow" and not before.dependencies
    routed = t.check_target(
        store,
        req,
        inv,
        verifier=trial.verifier,
        production_verifier=auth,
        dependencies=extra,
    )
    assert tuple(v.version for v in routed.dependencies) == extra
    assert replace(routed, dependencies=()) == before
    for prior, pins in [(before, extra), (routed, extra[1:]), (routed, ())]:
        with patch.object(store, "check_many", wraps=store.check_many) as snapshots:
            actual = t.check_current_target(
                store,
                req,
                inv,
                prior,
                verifier=trial.verifier,
                production_verifier=auth,
                dependencies=pins,
            )
        assert snapshots.call_count == 2
        final = snapshots.call_args_list[-1].args[0]
        assert all(final.count(pin) == 1 for pin in pins)
        assert actual.verdict == "allow" and actual.binding == before.binding
        assert tuple(v.version for v in actual.dependencies) == pins


def test_rejected_dependencies_do_not_disappear(reader: Ready) -> None:
    trial, inv, req, auth = reader
    prior = preflight(trial, inv, req, auth)
    for invalid in (None, [trial.leadership], (trial.leadership.ref,), (object(),)):
        bad = cast(tuple[d.VersionRef, ...], invalid)
        for answer in (
            t.check_target(
                trial.store,
                req,
                inv,
                verifier=trial.verifier,
                production_verifier=auth,
                dependencies=bad,
            ),
            t.check_current_target(
                trial.store,
                req,
                inv,
                prior,
                verifier=trial.verifier,
                production_verifier=auth,
                dependencies=bad,
            ),
        ):
            assert (answer.verdict, answer.reason, answer.dependencies) == (
                "hold",
                "dependencies",
                (),
            )
    answer = t.check_target(
        None,
        t.Discussion(),
        None,
        verifier=None,
        production_verifier=None,
        dependencies=(trial.leadership,),
    )
    assert (answer.verdict, answer.reason) == ("hold", "dependencies")


@pytest.mark.parametrize(
    ("history", "expected"),
    [
        ("expired", "expired"),
        ("renewed", "revoked"),
        ("withdrawn", "revoked-at-effect"),
        ("reissued", "revoked-at-effect"),
        ("expired-reissue", "revoked-at-effect"),
    ],
)
def test_production_diagnostic_uses_original_grant(history: str, expected: str) -> None:
    with f.scope_fixture("acme", action="read", targets=(ONE,)) as trial:
        inv = inventory(trial)
        raw = request(trial, FIRST)
        grant, auth = approve(
            trial, inv, raw, expires=MINUTE.end if history == "expired" else f.EXPIRES
        )
        req, pin = replace(raw, grant=grant), grant.pin
        prior = preflight(trial, inv, req, auth)
        assert prior.verdict == "allow"
        if history == "expired":
            trial.clock.advance(61)
        elif history == "renewed":
            approve(trial, inv, req, revision=2)
            approve(trial, inv, req, revision=3, expires=MINUTE.end)
            trial.clock.advance(61)
        else:
            peer(trial).invalidate(
                pin.ref,
                "expired",
                expected_revision=1,
                event_id=ref("retire")[:32],
                sequence=2,
                provenance=f.PERSON,
            )
            if history != "withdrawn":
                fresh, new_auth = approve(
                    trial, inv, req, revision=3, expires=MINUTE.end
                )
                allowed(trial, inv, replace(req, grant=fresh), new_auth)
                if history == "expired-reissue":
                    trial.clock.advance(61)
        assert blocked(trial, inv, req, auth, prior).reason == expected
        assert blocked(trial, inv, req, auth).reason == (
            "expired" if history == "expired" else "revoked"
        )


@pytest.mark.parametrize("damage", ["unbound", "wrong-event", "gap"])
def test_production_diagnostic_requires_bound_history(
    reader: Ready, damage: str
) -> None:
    trial, inv, req, auth = reader
    assert isinstance(req.grant, t.ProductionGrant)
    pin = req.grant.pin
    prior = preflight(trial, inv, req, auth)
    assert prior.verdict == "allow"
    read = trial.store.check_many

    def broken(pins: tuple[d.VersionRef, ...]) -> tuple[d.View, ...]:
        views = list(read(pins))
        if pin not in pins:
            return tuple(views)
        i = pins.index(pin)
        v = views[i]
        assert v.fate
        if damage == "gap":
            views[i] = d.View("gap", gaps=("busy",), invalidation="revoked")
        else:
            other = replace(v.fate.original, event_id=ref("other-event")[:32])
            views[i] = replace(
                v,
                status="invalidated",
                invalidation="revoked",
                record=None,
                fate=None
                if damage == "unbound"
                else replace(
                    v.fate, original=other, interruption=d.PinChange(pin, "withdrawn")
                ),
            )
        return tuple(views)

    with patch.object(trial.store, "check_many", side_effect=broken):
        answer = blocked(trial, inv, req, auth, prior)
    assert answer.reason == ("busy" if damage == "gap" else "revoked")


@pytest.mark.parametrize("reissue", [False, True])
def test_forwarded_views_on_production_withdrawal_are_diagnostic(reissue: bool) -> None:
    with f.scope_fixture("acme", action="read", targets=(ONE,)) as trial:
        inv = inventory(trial)
        raw = request(trial, FIRST)
        grant, auth = approve(trial, inv, raw)
        req = replace(raw, grant=grant)
        prior = preflight(trial, inv, req, auth)
        assert isinstance(req.grant, t.ProductionGrant)
        f.withdraw(peer(trial), req.grant.pin)
        if reissue:
            approve(trial, inv, req, revision=3)
        answer = t.check_current_target(
            trial.store,
            req,
            inv,
            prior,
            verifier=trial.verifier,
            production_verifier=auth,
            dependencies=(trial.leadership,),
        )
        assert (answer.verdict, answer.reason) == ("hold", "revoked-at-effect")
        assert tuple(v.version for v in answer.dependencies) == (trial.leadership,)
        assert not answer.destinations and not answer.binding


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("write", "action"),
        ("other", "leadership"),
        ("other-scope", "leadership"),
        ("expired", "revoked"),
        ("withdrawn", "revoked"),
        ("unverified", "leadership"),
        ("missing-read", "authority"),
    ],
)
def test_lead_read_has_no_fallback(fault: str, reason: str) -> None:
    with f.scope_fixture("acme", role="lead", action="read", targets=(THREE,)) as trial:
        inv = inventory(trial)
        req = t.TargetRequest(trial.request, "read", PURPOSE, CTX, (LOCAL,))
        if fault == "write":
            req = replace(
                req, action="write", contacts=(replace(LOCAL, operation=UPDATE),)
            )
        elif fault == "other":
            req = replace(req, scope=replace(trial.request, actor=ref("other-lead")))
        elif fault in ("other-scope", "expired"):
            # A real, independently issued read. Keep configured leadership current.
            actor = ref("other-lead") if fault == "other-scope" else f.LEAD
            body = replace(
                trial.request.approved,
                actor=actor,
                lead=actor,
                parent=None,
                expires=clock.utc_stamp(30 * NS),
            )
            event = f.grant_event(trial.store, "short-read", body)
            pin = trial.store.append(event, expected_revision=0).version
            intake = f.read(trial.store, pin, body, f.LEAD_RUN)
            assert intake.scope == pin and intake.verdict == "allow"
            trial.verifier.grants.add(
                (pin, actor, "lead", "read", scope.target_set_id((THREE,)), f.LEAD_RUN)
            )
            req = replace(
                req,
                scope=replace(trial.request, actor=actor, intake=intake, approved=body),
            )
            if fault == "expired":
                trial.clock.set(clock.parse_utc_stamp(body.expires))
                assert trial.store.check_current(pin).invalidation == "expired"
            assert trial.store.check_current(trial.leadership).status == "current"
        elif fault == "withdrawn":
            trial.store.invalidate(
                inv.pin.ref,
                "intervening_change",
                expected_revision=inv.pin.revision,
                event_id=ref("removed-policy")[:32],
                sequence=2,
                provenance=f.PERSON,
            )
        else:
            missing = (
                trial.leadership
                if fault == "unverified"
                else trial.request.intake.scope
            )
            trial.verifier.grants = {
                g for g in trial.verifier.grants if g[0] != missing
            }
        sink = Sink()
        answer = deliver(trial, inv, req, None, sink)
        assert not sink.attempts
        assert (answer.verdict, answer.stage, answer.reason) == (
            "hold",
            "preflight",
            reason,
        )


def test_lead_read_rechecks_identity_without_a_slot() -> None:
    with f.scope_fixture("acme", role="lead", action="read", targets=(THREE,)) as trial:
        inv = inventory(trial)
        req = t.TargetRequest(trial.request, "read", PURPOSE, CTX, (LOCAL,))
        prior = preflight(trial, inv, req, None)
        assert (prior.verdict, prior.stage, prior.reason) == (
            "allow",
            "preflight",
            None,
        )
        pins = (trial.leadership, inv.pin, trial.leadership)
        with patch.object(
            trial.store, "check_many", wraps=trial.store.check_many
        ) as snapshots:
            current = t.check_current_target(
                trial.store,
                req,
                inv,
                prior,
                verifier=trial.verifier,
                production_verifier=None,
                dependencies=pins,
            )
        assert (current.verdict, current.stage, current.reason) == (
            "allow",
            "effect",
            None,
        )
        assert tuple(v.version for v in current.dependencies) == pins
        assert snapshots.call_count == 1
        assert snapshots.call_args.args[0] == tuple(
            dict.fromkeys((trial.leadership, *trial.request.intake.sources, inv.pin))
        )

        changed_claims = replace(trial.request.claims, revision=2)
        for changed, reason in [
            (replace(req, action="write"), "action"),
            (
                replace(req, scope=replace(trial.request, claims=changed_claims)),
                "changed",
            ),
            (replace(req, scope=replace(trial.request, run=ref("new-run"))), "changed"),
        ]:
            sink = Sink()
            answer = deliver(trial, inv, changed, None, sink, previous=prior)
            assert (answer.verdict, answer.stage, answer.reason) == (
                "hold",
                "effect",
                reason,
            )
            assert not sink.attempts


def test_lead_read_needs_the_production_grant_at_effect() -> None:
    with f.scope_fixture("acme", role="lead", action="read", targets=(ONE,)) as trial:
        inv = inventory(trial)
        req = t.TargetRequest(trial.request, "read", PURPOSE, CTX, (FIRST,))
        sink = Sink()
        denied = deliver(trial, inv, req, None, sink)
        assert (denied.verdict, denied.stage, denied.reason) == (
            "hold",
            "preflight",
            "read-no-grant",
        )
        assert not sink.attempts
        grant, auth = approve(trial, inv, req)
        req = replace(req, grant=grant)
        prior = preflight(trial, inv, req, auth)
        assert prior.verdict == "allow"
        assert deliver(trial, inv, req, auth, sink, previous=prior).stage == "effect"
        assert sink.attempts == [(ONE, "read")]
        f.withdraw(peer(trial), grant.pin)
        blocked_now = deliver(trial, inv, req, auth, sink, previous=prior)
        assert (blocked_now.verdict, blocked_now.stage, blocked_now.reason) == (
            "hold",
            "effect",
            "revoked-at-effect",
        )
        assert sink.attempts == [(ONE, "read")]


def test_acting_lead_cannot_reclassify_production() -> None:
    with f.scope_fixture("acme", role="lead", action="read", targets=(ONE,)) as trial:
        req = t.TargetRequest(trial.request, "read", PURPOSE, CTX, (FIRST,))
        prod = inventory(trial, (ROWS[0],))
        spec = t.InventorySpec(1, (replace(ROWS[0], production=False),), OPS)
        assert prod.lookup(CTX, PRIMARY) == ROWS[0]
        acting = replace(f.PERSON, source="policy", actor=f.LEAD, role="lead")
        pin = publish_inventory(trial, spec.digest(), 2, origin=acting, role="lead")
        fake = t.TargetInventory(
            spec, pin, publisher=acting, venue="local", mode="offline"
        )
        assert trial.store.check_current(pin).status == "current"
        sink = Sink()
        denied = deliver(trial, fake, req, None, sink)
        assert (denied.verdict, denied.stage, denied.reason) == (
            "hold",
            "preflight",
            "inventory",
        )
        assert not sink.attempts
        real = inventory(trial, spec.bindings, 3)
        assert deliver(trial, real, req, None, sink).verdict == "allow"
        assert sink.attempts == [(ONE, "read")]
