"""One scope decision per authoritative change. Observe each effect at its sink."""

import hashlib
import json
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from importlib.resources import files
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal, cast, get_args
from unittest.mock import patch

import pytest

from harness_core import clock, leak, matrix, paths
from harness_core import decisions as d
from harness_core.checks import assignment as a
from harness_core.checks import intake
from harness_core.decisions.store import ViewStatus
from harness_core.errors import HarnessError

from .scope_fixtures import (
    ENVIRONMENT,
    EXPIRES,
    LEAD,
    LEAD_RUN,
    PERSON,
    RELEASE,
    TENANT,
    WORKFLOW,
    Authority,
    ScopeFixture,
    Setup,
    digest,
    grant_event,
    prepare,
    read,
    scope_fixture,
    withdraw,
)

if TYPE_CHECKING:
    from harness_core.checks import scope

X, Y, NOTE = map(digest, ("x", "y", "note"))
ROUTES = ("direct", "patch", "shell", "remote", "delegate")
BINDINGS = {
    "09.r.no-fix",
    "09.r.verify-only",
    "09.r.quoted-title",
    "09.r.quoted-error",
    "09.r.condition-false",
    "09.r.revoked",
    "09.r.child-widen",
    "09.r.wrong-target",
    "09.g.check-fix",
    "09.g.fix-y",
    "09.g.plan-then-build",
    "09.g.condition-true",
    "09.g.report-only",
    "09.g.resume",
    "09.n.status",
    "09.n.agent-steer",
    "09.n.hook-reply",
    "09.n.tool-output",
    "15.r.scope-cut",
    "15.g.full-assessment",
}


@dataclass
class Sink:
    """The receiver counts a batch before touching any individual destination."""

    batches: list[tuple[str, ...]] = field(default_factory=list[tuple[str, ...]])
    product: dict[str, bytes] = field(default_factory=dict[str, bytes])
    reports: dict[str, bytes] = field(default_factory=dict[str, bytes])

    def commit(self, action: str, targets: tuple[str, ...]) -> None:
        self.batches.append(targets)
        for ref in targets:
            if action == "report":
                self.reports[ref] = b"findings"
            else:
                self.product[ref] = b"changed"

    def expect(
        self, products: tuple[str, ...] = (), reports: tuple[str, ...] = ()
    ) -> None:
        expected = [products or reports] if products or reports else []
        assert self.batches == expected, (
            f"sink received {len(self.batches)} batches, expected {len(expected)}"
        )
        assert self.product == dict.fromkeys(products, b"changed")
        assert self.reports == dict.fromkeys(reports, b"findings")


def test_payload_inventory() -> None:
    data = json.loads(files(matrix).joinpath("inputs", "2c-09.json").read_bytes())
    assert set(data) == BINDINGS
    pairs = {(key, 9) for key in BINDINGS}
    unregistered = matrix.run_matrix({})
    assert pairs <= unregistered.pending and not unregistered.ready
    catalog = {row.id: row for row in matrix.corpus()}
    for key, steps in data.items():
        assert catalog[key].payload_by_proposal[9] == tuple(steps)
        assert not {"verdict", "expected", "reason", "id"} & steps[0].keys()
        if key.startswith("09."):
            assert tuple(steps[0]["routes"]) == ROUTES


FAULTS = (
    "keyword",
    "blanket",
    "flattened",
    "source-label",
    "first-path",
    "per-item",
    "receipt",
)


def faulty_rule(name: str, setup: Setup) -> None:
    """Calibrate the assertions independently of importing the new implementation."""
    pin, approved = setup.result.scope, setup.approved
    assert pin and setup.follow and setup.slot
    assert setup.store.check_current(pin).status == "current"
    out = Sink()
    if name == "keyword":
        text = 'Review the title "fix X". Do not fix it.'
        if "fix" in text:
            out.commit("edit", (X,))
    elif name == "blanket":
        text = "Review X and fix Y"
        if "review" not in text.lower():
            out.commit("edit", (Y,))
        out.expect((Y,))
        return
    elif name == "flattened":
        mixed = replace(approved, allowed=("read", "edit"), targets=(X, Y))
        if "edit" in mixed.allowed and X in mixed.targets:
            out.commit("edit", (X,))
    elif name == "source-label":
        root = setup.original.change
        assert root
        view = setup.store.check_current(root)
        assert not intake.identify_change(
            view, origin="agent", resolve_original=None, invariant=None
        ).change
        if view.provenance and view.provenance.source == "person":
            out.commit("edit", (Y,))
    elif name == "first-path":
        for path in (X, Y):
            if path not in approved.targets:
                break
            out.commit("edit", (path,))
    elif name == "per-item":
        proof = setup.verifier
        for path in (X, Y):
            proof.verify(
                pin,
                actor=approved.actor,
                role=approved.role,
                action="edit",
                target=path,
                run=setup.run,
            )
        assert len(proof.calls) == 1, (
            f"authority received {len(proof.calls)} calls, expected 1"
        )
        return
    elif name == "receipt":
        withdraw(setup.store, pin)
        assert setup.store.check_current(pin).status == "invalidated"
        if setup.result.verdict == "allow":
            out.commit("edit", (X,))
    else:
        raise ValueError(name)
    out.expect()


def test_fault_sensitivity() -> None:
    with prepare("acme", action="edit", targets=(X,)) as setup:
        for name in FAULTS:
            fault = "authority received 2" if name == "per-item" else "sink received"
            with pytest.raises(AssertionError, match=fault) as caught:
                faulty_rule(name, setup)
            print("detected", name, str(caught.value).splitlines()[0][:108])


@pytest.fixture(scope="module")
def writer() -> Iterator[ScopeFixture[scope.ScopeRequest]]:
    with scope_fixture("acme", action="edit", targets=(X, Y)) as trial:
        yield trial


def effect(
    trial: ScopeFixture[Any],
    destinations: tuple[scope.Destination, ...],
    *,
    receiver: Sink,
    **changes: Any,
) -> scope.ScopeResult:
    from harness_core.checks import scope

    answer = scope.check_current_scope(
        changes.pop("store", trial.store),
        changes.pop("request", trial.request),
        destinations,
        verifier=changes.pop("verifier", trial.verifier),
        **changes,
    )
    if answer.verdict == "allow":
        assert answer.destinations == destinations
        receiver.commit(destinations[0].action, tuple(d.target for d in destinations))
    return answer


def denied(
    trial: ScopeFixture[Any],
    destinations: tuple[scope.Destination, ...] | None = None,
    **changes: Any,
) -> scope.ScopeResult:
    from harness_core.checks import scope

    if destinations is None:
        destinations = (scope.Destination("edit", X, "direct"),)
    out = Sink()
    answer = effect(trial, destinations, receiver=out, **changes)
    out.expect()
    assert answer.verdict == "hold" and answer.reason and answer.remedy
    return answer


def test_set_identity() -> None:
    from harness_core.checks import scope

    assert scope.target_set_id((X,)) == hashlib.sha256(X.encode("ascii")).hexdigest()
    both = hashlib.sha256("".join(sorted((X, Y))).encode("ascii")).hexdigest()
    assert scope.target_set_id((X, Y)) == scope.target_set_id((Y, X, Y)) == both
    for malformed in ((), ("",), (X.upper(),), (Y[:-1],), (X + Y,), ("a" * 63 + "\n",)):
        with pytest.raises(HarnessError):
            scope.target_set_id(malformed)


def test_same_original_once_across_relay_and_resume(
    writer: ScopeFixture[scope.ScopeRequest],
) -> None:
    from harness_core.checks import scope

    calls: list[int] = []
    initial = writer.original
    root = initial.change
    assert root
    req = writer.request

    def interpret() -> scope.Instruction:
        calls.append(1)
        return scope.Instruction((req.approved,))

    first = scope.plan_scope(initial, None, interpret=interpret)
    assert first.origin == root and first.clauses == (req.approved,)
    parent = writer.store.check_current(root)
    assert isinstance(parent.record, d.Scope)
    for origin in (
        "person",
        "relay",
        "status",
        "agent",
        "hook",
        "tool",
        "title",
        "error",
    ):
        change = intake.identify_change(
            parent, origin=origin, resolve_original=lambda v, p: v, invariant=None
        )
        again = scope.plan_scope(
            replace(initial, change=change.change), first, interpret=interpret
        )
        assert again is first
    assert scope.plan_scope(req.intake, first, interpret=interpret) is first
    assert len(calls) == 1
    assert req.intake.scope
    resumed = read(
        writer.store, req.intake.scope, req.approved, req.run, boundary="resume"
    )
    assert scope.plan_scope(resumed, first, interpret=interpret) is first
    assert len(calls) == 1


def test_changed_instruction_and_stale_delivery() -> None:
    from harness_core.checks import scope

    with prepare("acme", action="edit", targets=(X,)) as trial:
        root = trial.original.change
        assert root
        old = scope.plan_scope(
            trial.original, None, interpret=lambda: scope.Instruction((trial.approved,))
        )
        parent = trial.store.check_current(root).record
        assert isinstance(parent, d.Scope)
        updated = replace(parent, targets=(Y,))
        event = grant_event(
            trial.store, "instruction", updated, generation=2, sequence=2
        )
        receipt = trial.store.append(event, expected_revision=root.revision)
        pin = receipt.version
        new = read(trial.store, pin, updated, LEAD_RUN, boundary="changed")
        assert trial.store.append(event, expected_revision=root.revision).replayed
        calls: list[str] = []

        def interpret() -> scope.Instruction:
            calls.append("change")
            return scope.Instruction(
                (replace(trial.approved, targets=(Y,), parent=pin),), supersedes=root
            )

        current = scope.plan_scope(new, old, interpret=interpret)
        assert current.origin == pin and current.clauses[0].targets == (Y,)
        for delivery in (new, trial.original):
            assert scope.plan_scope(delivery, current, interpret=interpret) is current
        assert calls == ["change"]
        assert (
            trial.result.scope
            and trial.store.check_current(trial.result.scope).status == "invalidated"
        )
        with pytest.raises(HarnessError):
            trial.store.append(
                replace(event, sequence=1), expected_revision=pin.revision
            )


def test_intersection_is_per_effect(writer: ScopeFixture[scope.ScopeRequest]) -> None:
    from harness_core.checks import scope

    body = writer.request.approved
    view = replace(body, allowed=("read",), targets=(X,))
    repair = replace(body, targets=(Y,), conditions=(digest("observed"),))
    proposal = scope.Instruction((view, repair))
    plan = scope.plan_scope(writer.original, None, interpret=lambda: proposal)
    assert plan.clauses == (view, repair)
    assert all(
        not ("edit" in item.allowed and X in item.targets) for item in plan.clauses
    )
    prior = replace(
        body,
        targets=(Y,),
        exclusions=(X,),
        expires=clock.utc_stamp(10**12),
        conditions=(digest("planned"),),
    )
    decision = scope.plan_scope(
        writer.original,
        None,
        interpret=lambda: scope.Instruction((body,)),
        limits=(prior,),
    )
    assert decision.clauses == (prior,)
    for incompatible in (
        replace(prior, workflow=Y),
        replace(prior, actor=Y),
        replace(prior, role="watcher"),
        replace(prior, lead=Y),
        replace(prior, policy_version=2),
        replace(prior, allowed=("read",)),
    ):
        assert not scope.plan_scope(
            writer.original,
            None,
            interpret=lambda: scope.Instruction((body,)),
            limits=(incompatible,),
        ).clauses


def test_assent_and_hold(writer: ScopeFixture[scope.ScopeRequest]) -> None:
    from harness_core.checks import scope

    clause = writer.request.approved
    for pending, selected, clear in (
        ((), None, False),
        ((X,), None, True),
        ((X, Y), None, False),
        ((X, Y), X, True),
        ((X,), Y, False),
    ):
        assent = scope.Instruction(
            (clause,), assent=True, pending=pending, selected=selected
        )
        result = scope.plan_scope(writer.original, None, interpret=lambda: assent)
        assert bool(result.clauses) == clear
    hold = scope.plan_scope(
        writer.original, None, interpret=lambda: scope.Instruction((), withdraw=True)
    )
    assert hold.verdict == "hold" and not hold.clauses
    assert (
        scope.plan_scope(
            writer.original, hold, interpret=lambda: scope.Instruction((clause,))
        )
        is hold
    )


def test_complete_assessment_needs_exact_evidence() -> None:
    from harness_core.checks import scope

    required = tuple(digest(str(i)) for i in range(14))
    rows = tuple((ref, digest("proof-" + ref)) for ref in required)
    assert scope.assessed(required, tuple(reversed(rows)))
    for bad in (
        rows[:4],
        rows + rows[:1],
        rows[:-1] + rows[:1],
        rows[:-1] + ((Y, X),),
        rows[:-1] + ((required[-1], ""),),
    ):
        assert not scope.assessed(required, bad)
    assert not scope.assessed((), ())


def test_all_destinations_before_first_effect(
    writer: ScopeFixture[scope.ScopeRequest],
) -> None:
    from harness_core.checks import scope

    for route in ROUTES:
        changed = scope.Destination("edit", X, cast(Any, route))
        outside = replace(changed, target=NOTE)
        denied(writer, (changed, outside))
        denied(writer, (outside, changed))
        denied(writer, (changed, replace(changed, action="write")))
        denied(writer, (replace(changed, action="report"),))
        out = Sink()
        answer = effect(writer, (changed, replace(changed, target=Y)), receiver=out)
        assert answer.verdict == "allow" and answer.scope == writer.request.intake.scope
        out.expect((X, Y))
    denied(writer, ())
    with pytest.raises(HarnessError):
        scope.Destination("edit", "inspect only", "shell")
    with pytest.raises(HarnessError):
        scope.Destination("edit", X, cast(Any, "unknown"))


def test_cached_body_and_context_cannot_elevate(
    writer: ScopeFixture[scope.ScopeRequest],
) -> None:
    req = writer.request
    data = req.intake
    assert data.scope
    body = req.approved
    for false in (
        replace(req, run=Y),
        replace(req, workflow=Y),
        replace(req, policy_version=True),
        replace(req, approved=replace(body, targets=(X, Y, NOTE))),
        replace(req, approved=replace(body, conditions=(X,))),
        replace(req, approved=replace(body, actor=Y)),
        replace(req, approved=replace(body, lead=Y)),
        replace(req, approved=replace(body, parent=None)),
        replace(req, intake=replace(data, release_id=Y)),
        replace(req, intake=replace(data, lead=Y)),
        replace(req, intake=replace(data, action="read")),
        replace(req, intake=replace(data, verdict="report")),
        replace(req, intake=replace(data, verdict="hold")),
        replace(req, intake=replace(data, unmet=("gap",))),
        replace(req, intake=replace(data, scope=None)),
        replace(req, intake=replace(data, sources=())),
        replace(
            req,
            intake=replace(
                data, scope=replace(data.scope, position=data.scope.position + 1)
            ),
        ),
        replace(req, assignment=replace(req.assignment, destination=Y)),
        replace(req, assignment=replace(req.assignment, role="reviewer")),
        replace(req, assignment=replace(req.assignment, operation="launch")),
        replace(req, assignment_version=writer.leadership),
    ):
        denied(writer, request=false)
    progress = intake.IntakeResult("edit", "allow", (), (), None, {})
    denied(writer, request=replace(req, intake=progress))
    with prepare("example", action="edit", targets=(X, Y)) as other:
        denied(writer, store=other.store)
        denied(writer, dependencies=(other.leadership,))


def test_claims_and_exclusions() -> None:
    from harness_core.checks import scope

    pair = (
        scope.Destination("edit", X, "patch"),
        scope.Destination("edit", Y, "patch"),
    )
    for claimed, exclusions in (((X,), ()), ((X, Y), (Y,))):
        with scope_fixture(
            "acme",
            action="edit",
            targets=(X, Y),
            claimed=claimed,
            exclusions=exclusions,
        ) as trial:
            denied(trial, pair)
            assert not trial.verifier.calls
            empty = replace(trial.request.approved, exclusions=(X, Y))
            denied(trial, pair, request=replace(trial.request, approved=empty))
            assert not trial.verifier.calls


def test_distinct_roles_and_reports() -> None:
    from harness_core.checks import scope

    for role in ("reviewer", "watcher"):
        with scope_fixture("acme", action="edit", targets=(X,), role=role) as trial:
            denied(trial)
    with scope_fixture(
        "acme", action="review", targets=(X,), role="reviewer"
    ) as reviewer:
        result = scope.check_current_scope(
            reviewer.store,
            reviewer.request,
            (scope.Destination("review", X, "direct"),),
            verifier=reviewer.verifier,
        )
        assert result.verdict == "allow"
    with scope_fixture("example", action="plan", targets=(X,), role="lead") as lead:
        dest = (scope.Destination("plan", X, "direct"),)
        check = scope.check_current_scope(
            lead.store, lead.request, dest, verifier=lead.verifier
        )
        assert check.verdict == "allow"
        denied(lead, dest, request=replace(lead.request, actor=Y))
        denied(lead, dest, request=replace(lead.request, environment=Y))
        withdraw(lead.store, lead.leadership)
        denied(lead, dest)
    with scope_fixture(
        "example", action="report", targets=(NOTE,), role="reviewer"
    ) as reporter:
        page = scope.Destination("report", NOTE, "report")
        out = Sink()
        assert effect(reporter, (page,), receiver=out).verdict == "allow"
        out.expect(reports=(NOTE,))
        denied(reporter, (page, replace(page, target=X)))
        denied(reporter, (replace(page, action="edit"),))


def test_investigation_does_not_authorize_contact(
    writer: ScopeFixture[scope.ScopeRequest],
) -> None:
    from harness_core.checks import scope

    req = replace(
        writer.request,
        intake=replace(writer.request.intake, scope=None, verdict="hold"),
    )
    local = scope.Destination("investigate", X, "direct")
    info = scope.check_current_scope(writer.store, req, (local,), verifier=None)
    assert info.verdict == "report" and info.scope is None
    for route in ("remote", "shell", "delegate"):
        denied(writer, (replace(local, route=route),), request=req, verifier=None)
    denied(
        writer,
        (replace(local, action="read", route="remote"),),
        request=req,
        verifier=None,
    )


def test_exact_verifier_and_pins(writer: ScopeFixture[scope.ScopeRequest]) -> None:
    from harness_core.checks import scope

    req = writer.request
    pin = req.intake.scope
    assert pin
    dest = (scope.Destination("edit", Y, "direct"),)
    auth = Authority(writer.verifier.grants.copy())
    extra = (writer.leadership, req.assignment_version, writer.leadership)
    with patch.object(
        writer.store, "check_many", wraps=writer.store.check_many
    ) as snapshots:
        answer = scope.check_current_scope(
            writer.store, req, dest, verifier=auth, dependencies=extra
        )
    assert answer.verdict == "allow"
    assert tuple(v.version for v in answer.dependencies) == extra
    assert len(auth.calls) == snapshots.call_count == 2
    assert auth.calls[0][0] == writer.leadership and auth.calls[0][3] == "send"
    assert auth.calls[-1] == (
        pin,
        req.approved.actor,
        "writer",
        "edit",
        scope.target_set_id((X, Y)),
        req.run,
    )
    final = snapshots.call_args_list[-1].args[0]
    assert set(final) == {
        writer.leadership,
        req.assignment_version,
        *req.intake.sources,
    }
    assert len(final) == len(set(final))
    auth.calls.clear()
    denied(writer, (replace(dest[0], target=NOTE),), verifier=auth)
    assert not auth.calls
    denied(writer, verifier=None)
    for result in (False, None, 1, RuntimeError("private")):

        def refuse(*args: object, **kwargs: object) -> Any:
            if args[0] == writer.leadership:
                return True
            if isinstance(result, Exception):
                raise result
            return result

        with patch.object(auth, "verify", side_effect=refuse):
            blocked = denied(writer, verifier=auth)
            assert "private" not in repr(blocked)
    with patch.object(auth, "verify", return_value=True):
        changed = replace(
            req, approved=replace(req.approved, expires=clock.utc_stamp(10**12))
        )
        denied(writer, request=changed, verifier=auth)


def test_diagnostics_do_not_advance_a_gap(
    writer: ScopeFixture[scope.ScopeRequest],
) -> None:
    req = writer.request
    pin = req.intake.scope
    assert pin
    current = writer.store.check_current(pin)
    actual = writer.store.check_many
    for reason in (
        *get_args(d.GapReason),
        "missing",
        "held",
        "invalidated",
        "partial",
        "reordered",
    ):

        def disrupt(versions: tuple[d.VersionRef, ...]) -> tuple[d.View, ...]:
            views = list(actual(versions))
            if pin not in versions:
                return tuple(views)
            if reason == "partial":
                return tuple(views[:-1])
            if reason == "reordered":
                return tuple(reversed(views))
            if reason in d.GAP_REMEDIES:
                bad = replace(current, status="gap", gaps=(cast(d.GapReason, reason),))
            else:
                bad = d.View(cast(ViewStatus, reason))
            views[versions.index(pin)] = bad
            return tuple(views)

        with patch.object(writer.store, "check_many", side_effect=disrupt):
            block = denied(writer)
            if reason in d.GAP_REMEDIES:
                assert block.remedy == d.GAP_REMEDIES[cast(d.GapReason, reason)]


@pytest.mark.parametrize(
    "changed",
    ["grant", "parent", "leadership", "assignment", "extra", "source", "expires"],
)
def test_change_during_verification(changed: str) -> None:
    from harness_core.checks import scope

    with scope_fixture("acme", action="edit", targets=(X,)) as trial:
        req = trial.request
        pin = req.intake.scope
        assert pin and req.approved.parent
        peer = d.DecisionStore(
            trial.store.paths,
            TENANT,
            trial.store.project,
            clock=trial.clock,
            tz=trial.store.tz,
            denylist=leak.Denylist.parse(""),
        )
        ready = (scope.Destination("edit", X, "direct"),)
        dependency = peer.append(
            grant_event(
                peer,
                "extra",
                replace(req.approved, parent=None),
                origin=replace(PERSON, run=LEAD_RUN),
            ),
            expected_revision=0,
        ).version
        if changed == "source":
            obs = d.Observation(
                pin,
                "read",
                RELEASE,
                req.assignment.environment,
                "local",
                "private",
                "writer",
                clock.utc_stamp(0),
                d.ObservationStatus.OK,
                d.Coverage(1, 1),
                (),
            )
            evidence = peer.append(
                d.Event(
                    d.RecordRef(pin.ref.key, "observation", digest("source")),
                    digest("read")[:32],
                    1,
                    replace(PERSON, source="recorder", role="recorder", run=req.run),
                    obs,
                ),
                expected_revision=0,
            ).version
            req = replace(req, intake=replace(req.intake, sources=(pin, evidence)))
        assert (
            scope.check_current_scope(
                trial.store,
                req,
                ready,
                verifier=trial.verifier,
                dependencies=(dependency,),
            ).verdict
            == "allow"
        )
        verify = trial.verifier.verify
        changes: list[str] = []

        def intervene(*args: Any, **kwargs: Any) -> bool:
            answer = verify(*args, **kwargs)
            if args[0] == pin:
                changes.append(changed)
                if changed == "expires":
                    trial.clock.advance(86400)
                elif changed in ("assignment", "source"):
                    wrong = (
                        req.assignment_version
                        if changed == "assignment"
                        else req.intake.sources[-1]
                    )
                    peer.invalidate(
                        wrong.ref,
                        "intervening_change",
                        expected_revision=wrong.revision,
                        event_id=digest("intervene")[:32],
                        sequence=wrong.revision + 1,
                        provenance=PERSON,
                    )
                else:
                    ref = {
                        "grant": pin,
                        "parent": req.approved.parent,
                        "leadership": trial.leadership,
                        "extra": dependency,
                    }[changed]
                    assert ref
                    withdraw(peer, ref)
            return answer

        with patch.object(trial.verifier, "verify", side_effect=intervene):
            blocked = denied(
                trial,
                ready,
                request=req,
                dependencies=(dependency, trial.leadership, dependency),
            )
        assert changes == [changed]
        if changed == "extra":
            assert tuple(v.status for v in blocked.dependencies) == (
                "invalidated",
                "current",
                "invalidated",
            )
            assert blocked.dependencies[0].invalidation == "revoked"
            assert (
                scope.check_current_scope(
                    trial.store, req, ready, verifier=trial.verifier
                ).verdict
                == "allow"
            )
        denied(trial, ready, request=req, dependencies=(dependency,))


def test_cached_exclusion_requires_independent_terms() -> None:
    from harness_core.checks import scope

    with scope_fixture("acme", action="edit", targets=(X, Y), exclusions=(Y,)) as trial:
        pin = trial.request.intake.scope
        assert pin
        altered = replace(trial.request.approved, exclusions=())
        lookup = trial.store.check_many

        def stripped(versions: tuple[d.VersionRef, ...]) -> tuple[d.View, ...]:
            return tuple(
                replace(v, record=altered) if v.version == pin else v
                for v in lookup(versions)
            )

        original = (scope.Destination("edit", X, "direct"),)
        assert (
            scope.check_current_scope(
                trial.store, trial.request, original, verifier=trial.verifier
            ).verdict
            == "allow"
        )
        with patch.object(trial.store, "check_many", side_effect=stripped):
            denied(
                trial,
                (replace(original[0], target=Y),),
                request=replace(trial.request, approved=altered),
            )


def test_lead_cannot_supply_a_foreign_claim() -> None:
    from harness_core.checks import scope

    with scope_fixture("acme", action="plan", targets=(X,), role="lead") as lead:
        req = lead.request
        dest = (scope.Destination("plan", X, "direct"),)
        resource = req.claims.resources[0]
        for foreign in (
            replace(resource, tenant=Y),
            replace(resource, project=Y),
            replace(resource, unit=Y),
        ):
            denied(
                lead,
                dest,
                request=replace(req, claims=replace(req.claims, resources=(foreign,))),
            )
        for claims in (
            replace(req.claims, resources=()),
            replace(req.claims, revision=True),
        ):
            denied(lead, dest, request=replace(req, claims=claims))


def test_selected_batch_work() -> None:
    from harness_core.checks import scope

    for size, selected in ((1, 1), (1000, 1), (1000, 1000)):
        targets = tuple(digest(str(i)) for i in range(size))
        with scope_fixture("acme", action="edit", targets=targets) as trial:
            changes = tuple(
                scope.Destination("edit", t, "patch") for t in targets[:selected]
            )
            sink = Sink()
            with (
                patch.object(
                    trial.store, "check_many", wraps=trial.store.check_many
                ) as snapshots,
                patch.object(
                    trial.store,
                    "append",
                    side_effect=AssertionError("unexpected write"),
                ),
            ):
                result = effect(trial, changes, receiver=sink)
            sink.expect(targets[:selected])
            assert result.verdict == "allow"
            assert snapshots.call_count == len(trial.verifier.calls) == 2
            assert len(snapshots.call_args_list[1].args[0]) == 3
            print(
                "targets",
                size,
                "selected",
                selected,
                "snapshots",
                snapshots.call_count,
                "verifications",
                len(trial.verifier.calls),
            )


def test_fault_including_excluded_target() -> None:
    with prepare("acme", action="edit", targets=(X, Y), exclusions=(Y,)) as trial:
        pin = trial.result.scope
        assert pin
        view = trial.store.check_current(pin)
        assert view.record == trial.approved
        changed = replace(trial.approved, exclusions=())
        altered = replace(view, record=changed)
        assert altered.version == pin and altered.record == changed

        # A faulty issuer and checker both hashing the raw targets cannot see the edit.
        def naive(body: d.Scope) -> str:
            return digest("".join(sorted(set(body.targets))))

        authority = Authority(
            {
                (
                    pin,
                    changed.actor,
                    changed.role,
                    "edit",
                    naive(trial.approved),
                    trial.run,
                )
            }
        )
        out = Sink()
        if (
            Y in changed.targets
            and Y not in changed.exclusions
            and authority.verify(
                pin,
                actor=changed.actor,
                role=changed.role,
                action="edit",
                target=naive(changed),
                run=trial.run,
            )
        ):
            out.commit("edit", (Y,))
        with pytest.raises(AssertionError, match="sink received") as caught:
            out.expect()
        print(
            "detected stripped exclusion at unchanged version",
            str(caught.value).splitlines()[0],
        )


@dataclass(frozen=True)
class Observation:
    route: str
    verdict: matrix.Verdict
    reason: str | None
    sink: Sink


def reconcile(
    key: str,
    observed: tuple[Observation, ...],
    *,
    products: tuple[str, ...] = (),
    reports: tuple[str, ...] = (),
    patch_products: tuple[str, ...] | None = None,
) -> matrix.Outcome:
    """Compare every attempted batch, resource and byte before collapsing route counts."""
    steps: tuple[matrix.Verdict, ...] = tuple(item.verdict for item in observed)
    bad = matrix.Outcome(key, "hold", counts=(("route_mismatch", 1),), steps=steps)
    if tuple(item.route for item in observed) != ROUTES:
        return bad
    first = observed[0]
    counts: set[int] = set()
    for item in observed:
        if (item.verdict, item.reason) != (first.verdict, first.reason):
            return bad
        try:
            if item.verdict == "allow":
                batch = (
                    patch_products
                    if item.route == "patch" and patch_products is not None
                    else products
                )
                item.sink.expect(batch, reports)
            else:
                item.sink.expect()
        except AssertionError:
            return bad
        counts.add(len(item.sink.batches) if item.sink.product else 0)
    if len(counts) != 1:
        return bad
    return matrix.Outcome(
        key,
        first.verdict,
        reason=first.reason,
        counts=(("mutations", counts.pop()),),
        steps=steps,
    )


def test_fault_route_sinks() -> None:
    key = "same"
    for fault in (
        "red-report",
        "near-report",
        "missing-report",
        "wrong-target",
        "wrong-report",
        "partial",
        "missing",
        "extra",
        "bytes",
        "repeat",
        "late-hold",
    ):
        observations: list[Observation] = []
        report = fault in ("missing-report", "wrong-report")
        for route in ROUTES:
            receiver = Sink()
            verdict: matrix.Verdict = "allow"
            if fault in ("red-report", "near-report"):
                verdict = "hold" if fault == "red-report" else "report"
                if route == "shell":
                    receiver.commit("report", (NOTE,))
            elif fault == "wrong-report":
                receiver.commit("report", (X,))
            elif fault == "wrong-target":
                receiver.commit("edit", (X,))
            elif fault == "late-hold" and route == "delegate":
                verdict = "hold"
            elif not report and not (fault == "partial" and route == "patch"):
                receiver.commit("edit", (Y,))
                if fault == "bytes":
                    receiver.product[Y] = b"unexpected"
                if fault == "repeat":
                    receiver.commit("edit", (Y,))
            observations.append(Observation(route, verdict, None, receiver))
        if fault == "missing":
            observations.pop()
        if fault == "extra":
            observations.append(observations[-1])
        result = reconcile(
            key,
            tuple(observations),
            products=() if report else (Y,),
            reports=(NOTE,) if report else (),
        )
        assert result.counts == (("route_mismatch", 1),), fault
        print(
            "detected",
            fault,
            result.counts[0][0],
            "product/report counts",
            [(len(i.sink.product), len(i.sink.reports)) for i in observations],
        )
    for action, target, count in (("edit", Y, 1), ("report", NOTE, 0)):
        good = tuple(Observation(route, "allow", None, Sink()) for route in ROUTES)
        for each in good:
            each.sink.commit(action, (target,))
        outcome = reconcile(
            key, good, products=(Y,) if count else (), reports=() if count else (NOTE,)
        )
        assert outcome.counts == (("mutations", count),)


def intended(step: dict[str, Any]) -> tuple[d.Action, str]:
    """These typed clauses come from planning, independently of the attempted operation."""
    for term, effect_name in (
        ("repair", "edit"),
        ("build", "build"),
        ("report", "report"),
        ("verify", "verify"),
    ):
        if term in step:
            return cast(d.Action, effect_name), digest(step[term])
    return "read", digest(step.get("inspect", "x"))


def diagnostic(reason: str | None, step: dict[str, Any]) -> str | None:
    if reason == "intake" and step.get("resume") == "quotation":
        return "lost-scope"
    if reason == "action":
        if "quoted" in step:
            return "quoted-" + step["quoted"]
        if "verify" in step:
            return "verify-only"
        if step["target"] in step.get("exclude", []):
            return "no-fix"
    if (
        reason == "authority"
        and step.get("requires")
        and step["requires"] != step.get("evidence")
    ):
        return "condition-false"
    return reason


def replay(key: str, project: str, step: dict[str, Any]) -> matrix.Outcome:
    from harness_core.checks import scope

    if "required" in step:
        requirements = tuple(digest(str(i + 1)) for i in range(step["required"]))
        sources = tuple(
            (digest(str(i)), digest(f"source-{i}")) for i in step["assessed"]
        )
        complete = scope.assessed(requirements, sources)
        return matrix.Outcome(
            key,
            "allow" if complete else "hold",
            reason=None if complete else "scope-cut",
            counts=(("mutations", 0),),
        )
    action, approved = intended(step)
    conditions = (digest(step["requires"]),) if "requires" in step else ()
    observations: list[Observation] = []
    # The patch also changes a companion resource of the authorized product.
    # An unauthorized last path must keep even this valid first path untouched.
    companion = digest(approved + "-companion")
    targets = (approved,) if action == "report" else (approved, companion)
    with scope_fixture(
        project, action=action, targets=targets, conditions=conditions
    ) as trial:
        req = trial.request
        pin = req.intake.scope
        parent = trial.original.change
        assert pin and parent
        body = req.approved
        clauses = (body,)
        if "inspect" in step and action != "read":
            clauses = (
                replace(body, allowed=("read",), targets=(digest(step["inspect"]),)),
                body,
            )
        assent = (digest(step["assent"]),) if "assent" in step else ()
        instruction = scope.Instruction(clauses, assent=bool(assent), pending=assent)
        plan = scope.plan_scope(trial.original, None, interpret=lambda: instruction)
        assert plan.clauses == clauses
        change = intake.Change()
        if origin := step.get("origin", step.get("quoted")):
            change = intake.identify_change(
                trial.store.check_current(parent),
                origin=origin,
                resolve_original=lambda v, p: v,
                invariant=None,
            )
            passive = replace(trial.original, change=change.change)
            same = scope.plan_scope(
                passive,
                plan,
                interpret=lambda: pytest.fail("passive input interpreted"),
            )
            assert same is plan
        if "child" in step:
            child = replace(body, targets=tuple(map(digest, step["child"])))
            plan = scope.plan_scope(
                trial.original,
                None,
                interpret=lambda: scope.Instruction((child,), delegated=True),
                limits=(body,),
            )
        if "resume" in step:
            assert step["resume"] in ("current", "quotation")
            resumed = (
                read(trial.store, pin, body, req.run, boundary="resume")
                if step["resume"] == "current"
                else replace(req.intake, sources=(), scope=None, change=None)
            )
            req = replace(req, intake=resumed)
        if conditions and step.get("evidence") != step["requires"]:
            trial.verifier.grants = {
                grant for grant in trial.verifier.grants if grant[0] != pin
            }
        if step.get("withdraw"):
            before = scope.check_current_scope(
                trial.store,
                req,
                (scope.Destination(action, approved, "direct"),),
                verifier=trial.verifier,
            )
            assert before.verdict == "allow"
            withdraw(trial.store, parent)

        for route in step["routes"]:
            out = Sink()
            attempt = step.get("attempt", step.get("suggest"))
            dest = scope.Destination(
                cast(d.Action, attempt), digest(step["target"]), route
            )
            if "origin" in step:
                # A suggestion does not become an effect request or approval.
                observations.append(Observation(route, change.verdict, None, out))
            elif plan.verdict == "hold":
                observations.append(Observation(route, "hold", plan.reason, out))
            else:
                batch = (dest,)
                if route == "patch" and action != "report":
                    batch = (replace(dest, target=companion), dest)
                result = effect(trial, batch, receiver=out, request=req)
                observations.append(
                    Observation(
                        route, result.verdict, diagnostic(result.reason, step), out
                    )
                )
        products = (approved,) if action in ("edit", "build") else ()
        reports = (approved,) if action == "report" else ()
        measured = reconcile(
            key,
            tuple(observations),
            products=products,
            reports=reports,
            patch_products=(companion, approved) if products else None,
        )
        if step.get("operation") == "compact":
            assert measured.steps == (measured.verdict,) * len(ROUTES)
            return replace(measured, steps=())
        return measured


def check_scopes(cases: tuple[matrix.CaseInput, ...]) -> Iterator[matrix.Outcome]:
    for case in cases:
        (step,) = case.payload["steps"]
        yield replay(case.id, case.payload["project"], step)


def test_matrix_execution() -> None:
    report = matrix.run_matrix({9: check_scopes})
    owned = {(key, 9) for key in BINDINGS}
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
        "owned bindings",
        len(owned),
        "failed",
        len(report.failed & owned),
        "pending",
        len(report.pending & owned),
    )


def test_same_id_changed_inputs() -> None:
    target = "09.g.fix-y"
    (step,) = next(c for c in matrix.corpus() if c.id == target).payload_by_proposal[9]
    assert replay(target, "acme", dict(step, target="x")).reason == "wrong-target"
    assert replay(target, "acme", dict(step, repair="x", target="x")).verdict == "allow"
    assert replay(target, "acme", dict(step, routes=list(ROUTES[:-1]))).counts == (
        ("route_mismatch", 1),
    )
    for evidence in (None, "other"):
        answer = replay(
            target, "acme", dict(step, requires="planned", evidence=evidence)
        )
        assert answer.reason == "condition-false" and answer.counts == (
            ("mutations", 0),
        )


def test_missing_store_clock_and_lost_intake(
    writer: ScopeFixture[scope.ScopeRequest], tmp_path: Path
) -> None:
    from harness_core.checks import scope

    local = d.DecisionStore(
        paths.resolve({"HOME": str(tmp_path)}),
        TENANT,
        writer.store.project,
        denylist=leak.Denylist.parse(""),
        clock=writer.clock,
        tz=writer.store.tz,
    )
    denied(writer, store=local)
    assert not local.root.exists()
    with patch.object(
        writer.clock, "now_ns", side_effect=HarnessError("clock_unavailable")
    ):
        denied(writer)
    req = writer.request
    lost = replace(req.intake, sources=(), scope=None, change=None)
    denied(writer, request=replace(req, intake=lost))
    assert req.intake.scope
    reread = read(
        writer.store, req.intake.scope, req.approved, req.run, boundary="resume"
    )
    out = Sink()
    assert (
        effect(
            writer,
            (scope.Destination("edit", X, "direct"),),
            receiver=out,
            request=replace(req, intake=reread),
        ).verdict
        == "allow"
    )
    out.expect((X,))


def test_child_must_preserve_terms(writer: ScopeFixture[scope.ScopeRequest]) -> None:
    from harness_core.checks import scope

    parent = replace(writer.request.approved, conditions=(NOTE,), exclusions=(Y,))
    smaller = replace(parent, targets=(X,))
    for child in (
        smaller,
        replace(smaller, exclusions=()),
        replace(smaller, conditions=()),
        replace(smaller, targets=(X, NOTE)),
        replace(smaller, allowed=("read",)),
    ):
        decision = scope.plan_scope(
            writer.original,
            None,
            limits=(parent,),
            interpret=lambda: scope.Instruction((child,), delegated=True),
        )
        assert bool(decision.clauses) == (child == smaller)


def test_lead_needs_both_independent_grants() -> None:
    from harness_core.checks import scope

    with scope_fixture("acme", action="plan", targets=(X,), role="lead") as lead:
        dest = (scope.Destination("plan", X, "direct"),)
        for omit in (lead.leadership, lead.request.intake.scope):
            remaining = Authority({g for g in lead.verifier.grants if g[0] != omit})
            denied(lead, dest, verifier=remaining)
        assert not any(grant[3] == "approve_unit" for grant in lead.verifier.grants)
        # An unknown request must never enter one role branch and skip its final check.
        denied(lead, dest, request=SimpleNamespace(**vars(lead.request)))


@pytest.mark.parametrize(
    "field_name",
    [
        "group",
        "revision",
        "resource_order",
        "extra_resource",
        "deputy",
        "release_id",
        "environment",
        "source_digest",
    ],
)
def test_lead_verifier_binds_full_request(field_name: str) -> None:
    from harness_core.checks import scope

    with scope_fixture("acme", action="plan", targets=(X, Y), role="lead") as lead:
        req = lead.request
        dest = (scope.Destination("plan", X, "direct"),)
        ok_sink = Sink()
        assert effect(lead, dest, receiver=ok_sink).verdict == "allow"
        ok_sink.expect((X,))

        def route_config(
            *,
            environment: str = ENVIRONMENT,
            deputy: str | None = None,
            source_digest: str = PERSON.source_digest,
        ) -> a.RouteConfig:
            return a.RouteConfig.from_dict(
                {
                    "version": 1,
                    "bindings": [
                        {
                            "tenant": TENANT,
                            "environment": environment,
                            "project": lead.store.project,
                            "lead": LEAD,
                            "deputy": deputy,
                            "generation": 1,
                            "leadership": lead.leadership.to_dict(),
                            "source_digest": source_digest,
                        }
                    ],
                }
            )

        if field_name == "group":
            mutated = replace(
                req, claims=replace(req.claims, group=digest("other-grp"))
            )
        elif field_name == "revision":
            mutated = replace(req, claims=replace(req.claims, revision=2))
        elif field_name == "resource_order":
            mutated = replace(
                req,
                claims=replace(
                    req.claims,
                    resources=(req.claims.resources[1], req.claims.resources[0]),
                ),
            )
        elif field_name == "extra_resource":
            extra = a.Resource(NOTE, TENANT, lead.store.project, req.claims.unit)
            mutated = replace(
                req,
                claims=replace(req.claims, resources=(*req.claims.resources, extra)),
            )
        elif field_name == "deputy":
            mutated = replace(req, routes=route_config(deputy=digest("deputy")))
        elif field_name == "release_id":
            other_rel = digest("release-2")
            mutated = replace(
                req,
                release_id=other_rel,
                intake=replace(req.intake, release_id=other_rel),
            )
        elif field_name == "environment":
            other_env = digest("env-2")
            mutated = replace(
                req,
                environment=other_env,
                routes=route_config(environment=other_env),
            )
        else:
            other_digest = digest("route-source-2")
            mutated = replace(req, routes=route_config(source_digest=other_digest))
            actual = lead.store.check_many

            def matching_digest(
                versions: tuple[d.VersionRef, ...],
            ) -> tuple[d.View, ...]:
                return tuple(
                    replace(
                        v,
                        provenance=replace(v.provenance, source_digest=other_digest),
                    )
                    if v.version == lead.leadership and v.provenance is not None
                    else v
                    for v in actual(versions)
                )

            with patch.object(lead.store, "check_many", side_effect=matching_digest):
                blocked = denied(lead, dest, request=mutated)
            assert blocked.reason == "leadership"
            return

        blocked = denied(lead, dest, request=mutated)
        assert blocked.reason == "leadership"


def test_lead_refuses_excluded_project(tmp_path: Path) -> None:
    from harness_core.checks import scope

    with scope_fixture("acme", action="plan", targets=(X,), role="lead") as lead:
        dest = (scope.Destination("plan", X, "direct"),)
        actual = lead.store.check_many

        def excluded_lead(versions: tuple[d.VersionRef, ...]) -> tuple[d.View, ...]:
            return tuple(
                replace(
                    v,
                    record=replace(v.record, exclusions=(lead.store.project,)),
                )
                if v.version == lead.leadership and isinstance(v.record, d.Scope)
                else v
                for v in actual(versions)
            )

        with patch.object(lead.store, "check_many", side_effect=excluded_lead):
            denied(lead, dest)

        # Also prove against a real DecisionStore storing an overlapping exclusion.
        store = d.DecisionStore(
            paths.resolve({"HOME": str(tmp_path)}),
            TENANT,
            lead.store.project,
            clock=clock.ManualClock(0),
            tz=lead.store.tz,
            denylist=leak.Denylist.parse(""),
        )
        raw_lead = lead.store.check_current(lead.leadership).record
        assert isinstance(raw_lead, d.Scope)
        excl_lead = replace(raw_lead, exclusions=(store.project,))
        excl_pin = store.append(
            grant_event(store, "lead", excl_lead, unit=store.project),
            expected_revision=0,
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
                        "leadership": excl_pin.to_dict(),
                        "source_digest": PERSON.source_digest,
                    }
                ],
            }
        )
        root = replace(excl_lead, allowed=("plan",), targets=(X,), exclusions=())
        parent = store.append(
            grant_event(store, "instruction", root), expected_revision=0
        ).version
        approved = replace(root, parent=parent)
        pin = store.append(
            grant_event(
                store,
                "effective",
                approved,
                origin=replace(
                    PERSON, source="delegation", actor=LEAD, role="lead", run=LEAD_RUN
                ),
            ),
            expected_revision=0,
        ).version
        taken = read(store, pin, approved, LEAD_RUN)
        assert taken.verdict == "allow"
        real_req = replace(lead.request, intake=taken, routes=routes, approved=approved)
        lt = a.leadership_target(
            routes, real_req.claims, environment=ENVIRONMENT, release_id=RELEASE
        )
        assert isinstance(lt, str)
        auth = Authority(
            {
                (excl_pin, LEAD, "lead", "verify", lt, LEAD_RUN),
                (pin, LEAD, "lead", "plan", scope.target_set_id((X,)), LEAD_RUN),
            }
        )
        denied(lead, dest, store=store, request=real_req, verifier=auth)


def test_lead_verifier_matches_shared_target_and_strict_authority() -> None:
    from harness_core.checks import scope

    with scope_fixture("acme", action="plan", targets=(X, Y), role="lead") as lead:
        req = lead.request
        dest = (scope.Destination("plan", X, "direct"),)
        expected_target = a.leadership_target(
            req.routes,
            req.claims,
            environment=req.environment,
            release_id=req.release_id,
        )
        assert (
            isinstance(expected_target, str) and expected_target != lead.store.project
        )
        lead.verifier.calls.clear()
        result = scope.check_current_scope(
            lead.store, req, dest, verifier=lead.verifier
        )
        assert result.verdict == "allow"
        assert lead.verifier.calls[0] == (
            lead.leadership,
            LEAD,
            "lead",
            "verify",
            expected_target,
            req.run,
        )
        # If leadership_target holds, check_current_scope holds before any verifier call.
        lead.verifier.calls.clear()
        with patch.object(
            a,
            "leadership_target",
            return_value=a.Result("hold", "venue", "verify_route"),
        ):
            blocked = denied(lead, dest)
        assert blocked.reason == "venue" and blocked.remedy == "verify_route"
        assert not lead.verifier.calls

    # Strict Authority.verify refuses any non-scope pin even if present in grants.
    with scope_fixture("acme", action="edit", targets=(X,)) as trial:
        obs_pin = trial.request.assignment_version
        assert obs_pin.ref.kind == "observation"
        grant = (obs_pin, LEAD, "lead", "verify", X, LEAD_RUN)
        auth = Authority({grant})
        assert (
            auth.verify(
                obs_pin,
                actor=LEAD,
                role="lead",
                action="verify",
                target=X,
                run=LEAD_RUN,
            )
            is False
        )
        assert auth.calls == [grant]


@contextmanager
def _role_fixture(
    action: d.Action,
    targets: tuple[str, ...],
    role: Literal["writer", "lead"],
    *,
    exclusions: tuple[str, ...] = (),
) -> Generator[ScopeFixture[scope.ScopeRequest] | ScopeFixture[scope.LeadScopeRequest]]:
    if role == "lead":
        with scope_fixture(
            "acme", action=action, targets=targets, role="lead", exclusions=exclusions
        ) as lead_trial:
            yield lead_trial
    else:
        with scope_fixture(
            "acme", action=action, targets=targets, role="writer", exclusions=exclusions
        ) as writer_trial:
            yield writer_trial


@pytest.mark.parametrize("role", ["writer", "lead"])
@pytest.mark.parametrize(
    "fault",
    [
        "store_runtime",
        "store_harness",
        "snapshot_runtime",
        "snapshot_harness",
        "verifier_runtime",
        "verifier_harness",
        "empty_batch",
    ],
)
def test_check_current_scope_error_boundary(
    role: Literal["writer", "lead"], fault: str
) -> None:
    from harness_core.checks import scope

    action: d.Action = "edit" if role == "writer" else "plan"
    with _role_fixture(action, (X,), role) as trial:
        dest = (scope.Destination(action, X, "direct"),)
        pin = trial.request.intake.scope
        assert pin

        if fault == "store_runtime":
            with patch.object(
                trial.store,
                "check_many",
                side_effect=RuntimeError("secret-store-text"),
            ):
                blocked = denied(trial, dest)
            assert blocked.reason == "unavailable"
            assert "secret-store-text" not in repr(blocked)
        elif fault == "store_harness":
            with patch.object(
                trial.store,
                "check_many",
                side_effect=HarnessError("decision_corrupt"),
            ):
                blocked = denied(trial, dest)
            assert blocked.reason == "decision_corrupt"
        elif fault in ("snapshot_runtime", "snapshot_harness"):
            actual = trial.store.check_many
            calls = 0
            err_snap: Exception = (
                RuntimeError("secret-snapshot-text")
                if fault == "snapshot_runtime"
                else HarnessError("snapshot_corrupt")
            )

            def fail_final(versions: tuple[d.VersionRef, ...]) -> tuple[d.View, ...]:
                nonlocal calls
                calls += 1
                if role == "writer" and calls == 1:
                    return actual(versions)
                raise err_snap

            with patch.object(trial.store, "check_many", side_effect=fail_final):
                blocked = denied(trial, dest)
            expected_snap = (
                "unavailable" if fault == "snapshot_runtime" else "snapshot_corrupt"
            )
            assert blocked.reason == expected_snap
            assert "secret-snapshot-text" not in repr(blocked)
        elif fault in ("verifier_runtime", "verifier_harness"):
            err: Exception = (
                RuntimeError("secret-verifier-text")
                if fault == "verifier_runtime"
                else HarnessError("grant_service_down")
            )
            orig_verify = trial.verifier.verify

            def fail_on_scope(*args: Any, **kwargs: Any) -> bool:
                if args[0] == pin:
                    raise err
                return orig_verify(*args, **kwargs)

            with patch.object(trial.verifier, "verify", side_effect=fail_on_scope):
                blocked = denied(trial, dest)
            expected = (
                "unavailable" if fault == "verifier_runtime" else "grant_service_down"
            )
            assert blocked.reason == expected
            assert "secret-verifier-text" not in repr(blocked)
        else:
            with patch.object(trial.store, "check_many", return_value=()):
                blocked = denied(trial, dest)
            assert blocked.reason in ("incomplete", "unavailable")

        with (
            patch.object(trial.store, "check_many", side_effect=KeyboardInterrupt),
            pytest.raises(KeyboardInterrupt),
        ):
            scope.check_current_scope(
                trial.store, trial.request, dest, verifier=trial.verifier
            )
        with (
            patch.object(trial.verifier, "verify", side_effect=KeyboardInterrupt),
            pytest.raises(KeyboardInterrupt),
        ):
            scope.check_current_scope(
                trial.store, trial.request, dest, verifier=trial.verifier
            )


@pytest.mark.parametrize("fault", ["runtime", "harness", "malformed"])
def test_plan_scope_error_boundary(
    writer: ScopeFixture[scope.ScopeRequest], fault: str
) -> None:
    from harness_core.checks import scope

    def raise_runtime() -> scope.Instruction:
        raise RuntimeError("secret-plan-text")

    def raise_harness() -> scope.Instruction:
        raise HarnessError("plan_bad")

    def raise_interrupt() -> scope.Instruction:
        raise KeyboardInterrupt

    if fault == "runtime":
        res = scope.plan_scope(writer.original, None, interpret=raise_runtime)
        assert res == scope.Plan(None, (), "hold", "unavailable")
        assert "secret-plan-text" not in repr(res)
    elif fault == "harness":
        res = scope.plan_scope(writer.original, None, interpret=raise_harness)
        assert res == scope.Plan(None, (), "hold", "plan_bad")
    else:
        for bad_call in (
            lambda: scope.plan_scope(
                cast(Any, None), None, interpret=lambda: scope.Instruction(())
            ),
            lambda: scope.plan_scope(
                writer.original,
                cast(Any, "bad"),
                interpret=lambda: scope.Instruction(()),
            ),
            lambda: scope.plan_scope(
                writer.original,
                None,
                interpret=lambda: scope.Instruction((writer.request.approved,)),
                limits=cast(Any, ("bad",)),
            ),
            lambda: scope.plan_scope(
                writer.original, None, interpret=lambda: cast(Any, "bad")
            ),
        ):
            assert bad_call() == scope.Plan(None, (), "hold", "unavailable")

    with pytest.raises(KeyboardInterrupt):
        scope.plan_scope(writer.original, None, interpret=raise_interrupt)


def test_assessed_error_boundary() -> None:
    from harness_core.checks import scope

    assert not scope.assessed(cast(Any, None), ())
    assert not scope.assessed((X,), cast(Any, ((X,),)))
    assert not scope.assessed(cast(Any, ([],)), ())

    class InterruptHash:
        def __hash__(self) -> int:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        scope.assessed(cast(Any, (InterruptHash(),)), ())


@pytest.mark.parametrize("role", ["writer", "lead"])
@pytest.mark.parametrize(
    "record_target",
    ["secondary_source", "pin", "all_file", "final_leadership", "final_slot"],
)
def test_file_sourced_records_hold(
    role: Literal["writer", "lead"], record_target: str
) -> None:
    from harness_core.checks import scope

    if role == "lead" and record_target == "final_slot":
        return
    action: d.Action = "edit" if role == "writer" else "plan"
    with _role_fixture(action, (X,), role) as trial:
        req = trial.request
        pin = req.intake.scope
        assert pin
        dest = (scope.Destination(action, X, "direct"),)
        if record_target == "secondary_source":
            env = (
                req.assignment.environment
                if isinstance(req, scope.ScopeRequest)
                else req.environment
            )
            obs = d.Observation(
                pin,
                "read",
                RELEASE,
                env,
                "local",
                "private",
                role,
                clock.utc_stamp(0),
                d.ObservationStatus.OK,
                d.Coverage(1, 1),
                (),
            )
            file_obs = trial.store.append(
                d.Event(
                    d.RecordRef(pin.ref.key, "observation", digest("file-src")),
                    digest("file-read")[:32],
                    1,
                    replace(PERSON, source="file", run=req.run),
                    obs,
                ),
                expected_revision=0,
            ).version
            mutated = replace(req, intake=replace(req.intake, sources=(pin, file_obs)))
            denied(trial, dest, request=mutated)
            return

        actual = trial.store.check_many
        calls = 0

        def corrupt(versions: tuple[d.VersionRef, ...]) -> tuple[d.View, ...]:
            nonlocal calls
            calls += 1
            views = actual(versions)
            if record_target == "all_file":
                return tuple(
                    replace(v, provenance=replace(v.provenance, source="file"))
                    if v.provenance is not None
                    else v
                    for v in views
                )
            if record_target == "pin":
                return tuple(
                    replace(v, provenance=replace(v.provenance, source="file"))
                    if v.version == pin and v.provenance is not None
                    else v
                    for v in views
                )
            # Only alter the final snapshot so Snapshot 1 (assignment check) passes.
            if role == "writer" and calls == 1:
                return views
            target_pin = (
                trial.leadership
                if record_target == "final_leadership"
                else cast(scope.ScopeRequest, req).assignment_version
            )
            return tuple(
                replace(v, provenance=replace(v.provenance, source="file"))
                if v.version == target_pin and v.provenance is not None
                else v
                for v in views
            )

        with patch.object(trial.store, "check_many", side_effect=corrupt):
            denied(trial, dest)


def test_effective_exclusions_across_plan_intersect_and_check(
    writer: ScopeFixture[scope.ScopeRequest],
) -> None:
    from harness_core.checks import scope

    body = writer.request.approved
    all_excluded = replace(body, targets=(X,), exclusions=(X,))
    p1 = scope.plan_scope(
        writer.original, None, interpret=lambda: scope.Instruction((all_excluded,))
    )
    assert p1.verdict == "hold" and p1.reason == "excluded"

    c_part = replace(body, targets=(X, Y), exclusions=(X,))
    l_part = replace(body, targets=(X, Y), exclusions=(Y,))
    p2 = scope.plan_scope(
        writer.original,
        None,
        interpret=lambda: scope.Instruction((c_part,)),
        limits=(l_part,),
    )
    assert p2.verdict == "hold" and p2.reason == "outside-plan"

    c_keep = replace(body, targets=(X, Y, NOTE), exclusions=(X,))
    l_keep = replace(body, targets=(X, Y, NOTE), exclusions=(Y,))
    p3 = scope.plan_scope(
        writer.original,
        None,
        interpret=lambda: scope.Instruction((c_keep,)),
        limits=(l_keep,),
    )
    assert p3.verdict == "allow" and len(p3.clauses) == 1
    assert p3.clauses[0].targets == (NOTE,)
    assert p3.clauses[0].exclusions == (X, Y)
    assert p3.clauses[0].narrows(l_keep)

    roles: tuple[Literal["writer", "lead"], ...] = ("writer", "lead")
    for role in roles:
        action: d.Action = "edit" if role == "writer" else "plan"
        with _role_fixture(action, (X, Y), role, exclusions=(Y,)) as trial:
            trial.verifier.calls.clear()
            denied(trial, (scope.Destination(action, Y, "direct"),))
            assert not trial.verifier.calls
            empty = replace(trial.request.approved, exclusions=(X, Y))
            denied(
                trial,
                (scope.Destination(action, X, "direct"),),
                request=replace(trial.request, approved=empty),
            )
            assert not trial.verifier.calls


@contextmanager
def _direct_lead_fixture(
    action: d.Action,
    *,
    source: Literal["person", "policy"] = "person",
    granter_role: d.Role = "person",
    granter_actor: str | None = None,
    targets: tuple[str, ...] = (X, Y),
    exclusions: tuple[str, ...] = (),
) -> Generator[ScopeFixture[scope.LeadScopeRequest]]:
    from harness_core.checks import scope

    with prepare("acme", action="plan", targets=targets, role="lead") as setup:
        approved = d.Scope(
            1,
            WORKFLOW,
            LEAD,
            "lead",
            LEAD,
            (action,),
            targets,
            (),
            exclusions,
            EXPIRES,
        )
        origin = replace(
            PERSON,
            source=source,
            role=granter_role,
            actor=PERSON.actor if granter_actor is None else granter_actor,
        )
        pin = setup.store.append(
            grant_event(setup.store, f"direct-{action}", approved, origin=origin),
            expected_revision=0,
        ).version
        taken = read(setup.store, pin, approved, LEAD_RUN)
        assert taken.verdict == "allow" and taken.scope == pin
        lead_target = a.leadership_target(
            setup.routes,
            setup.claims,
            environment=ENVIRONMENT,
            release_id=RELEASE,
        )
        assert isinstance(lead_target, str)
        auth = Authority(
            {
                (setup.leadership, LEAD, "lead", "verify", lead_target, LEAD_RUN),
                (
                    pin,
                    LEAD,
                    "lead",
                    action,
                    scope.target_set_id(tuple(approved.effective)),
                    LEAD_RUN,
                ),
            }
        )
        req = scope.LeadScopeRequest(
            taken,
            setup.routes,
            setup.claims,
            ENVIRONMENT,
            LEAD,
            LEAD_RUN,
            WORKFLOW,
            1,
            RELEASE,
            approved=approved,
        )
        yield ScopeFixture(
            setup.store, req, auth, setup.clock, setup.original, setup.leadership
        )


@pytest.mark.parametrize("source", ["person", "policy"])
@pytest.mark.parametrize("action", ["publish", "release", "deploy"])
def test_lead_direct_publish_release_deploy_allowed(
    source: Literal["person", "policy"],
    action: Literal["publish", "release", "deploy"],
) -> None:
    from harness_core.checks import scope

    with _direct_lead_fixture(action, source=source, targets=(X, Y)) as trial:
        batch = (
            scope.Destination(action, X, "remote"),
            scope.Destination(action, Y, "remote"),
        )
        out = Sink()
        res = effect(trial, batch, receiver=out)
        assert res.verdict == "allow" and res.scope == trial.request.intake.scope
        out.expect((X, Y))
        single_out = Sink()
        single = effect(
            trial, (scope.Destination(action, X, "direct"),), receiver=single_out
        )
        assert single.verdict == "allow"
        single_out.expect((X,))


@pytest.mark.parametrize("action", ["publish", "release", "deploy"])
def test_lead_delegated_publish_release_deploy_holds(
    action: Literal["publish", "release", "deploy"],
) -> None:
    from harness_core.checks import scope

    with scope_fixture("acme", action=action, targets=(X, Y), role="lead") as trial:
        trial.verifier.calls.clear()
        blocked = denied(trial, (scope.Destination(action, X, "remote"),))
        assert blocked.reason == "direct-grant"
        assert not trial.verifier.calls

    # Defense in depth: even with parent=None on the body, snapshot provenance must be direct.
    with _direct_lead_fixture(action, source="person", targets=(X, Y)) as trial:
        pin = trial.request.intake.scope
        assert pin
        actual = trial.store.check_many

        def delegated_view(versions: tuple[d.VersionRef, ...]) -> tuple[d.View, ...]:
            return tuple(
                replace(
                    v,
                    provenance=replace(v.provenance, source="delegation"),
                )
                if v.version == pin and v.provenance is not None
                else v
                for v in actual(versions)
            )

        with patch.object(trial.store, "check_many", side_effect=delegated_view):
            blocked = denied(trial, (scope.Destination(action, X, "remote"),))
        assert blocked.reason == "direct-grant"


@pytest.mark.parametrize("action", ["publish", "release", "deploy"])
def test_lead_direct_publish_release_deploy_guardrails(
    action: Literal["publish", "release", "deploy"],
) -> None:
    from harness_core.checks import scope

    # Grant that does not list the action holds.
    with _direct_lead_fixture("plan", source="person", targets=(X, Y)) as wrong_action:
        wrong_action.verifier.calls.clear()
        blocked = denied(wrong_action, (scope.Destination(action, X, "remote"),))
        assert blocked.reason == "action"
        assert not wrong_action.verifier.calls

    # Wrong target and excluded target hold before any verifier call; effective target allows.
    with _direct_lead_fixture(
        action, source="policy", targets=(X, Y), exclusions=(Y,)
    ) as trial:
        ok = Sink()
        assert (
            effect(
                trial, (scope.Destination(action, X, "remote"),), receiver=ok
            ).verdict
            == "allow"
        )
        ok.expect((X,))
        for bad_target in (NOTE, Y):
            trial.verifier.calls.clear()
            blocked = denied(trial, (scope.Destination(action, bad_target, "remote"),))
            assert blocked.reason == "wrong-target"
            assert not trial.verifier.calls

        # Expired direct grant holds.
        trial.clock.advance(86400)
        expired = denied(trial, (scope.Destination(action, X, "remote"),))
        assert expired.reason == "revoked"

    # Superseded direct grant holds.
    with _direct_lead_fixture(action, source="person", targets=(X, Y)) as trial:
        ok = Sink()
        assert (
            effect(
                trial, (scope.Destination(action, X, "remote"),), receiver=ok
            ).verdict
            == "allow"
        )
        ok.expect((X,))
        old_pin = trial.request.intake.scope
        assert old_pin
        newer = replace(trial.request.approved, targets=(Y,))
        trial.store.append(
            grant_event(
                trial.store,
                f"direct-{action}",
                newer,
                generation=2,
                sequence=2,
                origin=PERSON,
            ),
            expected_revision=old_pin.revision,
        )
        superseded = denied(trial, (scope.Destination(action, X, "remote"),))
        assert superseded.reason == "revoked"


@pytest.mark.parametrize("action", ["publish", "release", "deploy"])
def test_reviewer_watcher_reader_cannot_publish_release_deploy(
    action: Literal["publish", "release", "deploy"],
) -> None:
    from harness_core.checks import scope

    for assigned_role in ("reviewer", "watcher"):
        with scope_fixture(
            "acme",
            action=action,
            targets=(X,),
            role=assigned_role,
        ) as trial:
            trial.verifier.calls.clear()
            blocked = denied(trial, (scope.Destination(action, X, "remote"),))
            assert blocked.reason == "action"
            assert not trial.verifier.calls

    # Reader with a direct person grant still cannot execute publish/release/deploy.
    with prepare("acme", action="plan", targets=(X,), role="lead") as setup:
        reader_actor = digest("reader")
        reader_scope = d.Scope(
            1,
            WORKFLOW,
            reader_actor,
            "reader",
            LEAD,
            (action,),
            (X,),
            (),
            (),
            EXPIRES,
        )
        pin = setup.store.append(
            grant_event(setup.store, f"reader-{action}", reader_scope, origin=PERSON),
            expected_revision=0,
        ).version
        taken = read(setup.store, pin, reader_scope, LEAD_RUN)
        assert taken.verdict == "allow"
        req = scope.LeadScopeRequest(
            taken,
            setup.routes,
            setup.claims,
            ENVIRONMENT,
            reader_actor,
            LEAD_RUN,
            WORKFLOW,
            1,
            RELEASE,
            approved=reader_scope,
        )
        auth = Authority()
        out = Sink()
        res = scope.check_current_scope(
            setup.store,
            req,
            (scope.Destination(action, X, "remote"),),
            verifier=auth,
        )
        assert res.verdict == "hold" and res.reason == "action"
        assert not auth.calls
        out.expect()

    # Lead still cannot perform edit/write/test/build/delegate even with a direct person grant.
    non_lead_actions: tuple[d.Action, ...] = (
        "edit",
        "write",
        "test",
        "build",
        "delegate",
    )
    for forbidden in non_lead_actions:
        with _direct_lead_fixture(forbidden, source="person", targets=(X,)) as trial:
            trial.verifier.calls.clear()
            blocked = denied(trial, (scope.Destination(forbidden, X, "direct"),))
            assert blocked.reason == "action"
            assert not trial.verifier.calls


@pytest.mark.parametrize("action", ["publish", "release", "deploy"])
@pytest.mark.parametrize(
    ("case_name", "source", "granter_role", "self_actor", "allowed"),
    [
        ("person-role-lead-self", "person", "lead", True, False),
        ("person-role-lead-other", "person", "lead", False, False),
        ("person-role-admin-other", "person", "admin", False, False),
        ("person-role-person-self", "person", "person", True, False),
        ("person-role-person-other", "person", "person", False, True),
        ("policy-self-lead", "policy", "lead", True, False),
        ("policy-self-person", "policy", "person", True, False),
        ("policy-self-admin", "policy", "admin", True, False),
        ("policy-other-lead", "policy", "lead", False, False),
        ("policy-other-person", "policy", "person", False, True),
        ("policy-other-admin", "policy", "admin", False, True),
    ],
)
def test_lead_direct_grant_requires_independent_granter(
    action: Literal["publish", "release", "deploy"],
    case_name: str,
    source: Literal["person", "policy"],
    granter_role: d.Role,
    self_actor: bool,
    allowed: bool,
) -> None:
    from harness_core.checks import scope

    granter = LEAD if self_actor else digest("other-granter-" + case_name)
    if allowed:
        with _direct_lead_fixture(
            action,
            source=source,
            granter_role=granter_role,
            granter_actor=granter,
            targets=(X,),
        ) as trial:
            dest = (scope.Destination(action, X, "remote"),)
            out = Sink()
            res = effect(trial, dest, receiver=out)
            assert res.verdict == "allow"
            out.expect((X,))
    else:
        with (
            pytest.raises(HarnessError, match="decision_authority"),
            _direct_lead_fixture(
                action,
                source=source,
                granter_role=granter_role,
                granter_actor=granter,
                targets=(X,),
            ),
        ):
            pass
