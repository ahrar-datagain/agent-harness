"""A current ledger entry alone cannot authorize an effect."""

import datetime as dt
import json
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field, replace
from functools import cache
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal, cast, get_args
from unittest.mock import patch

import pytest

from harness_core import clock, leak, matrix, paths
from harness_core import decisions as d
from harness_core.checks import assignment, scope
from harness_core.checks import premise as p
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
    scope_fixture,
    withdraw,
)

X, Y, SUBJECT, RUN = map(digest, ("x", "y", "writer", "writer-run"))
PENDING, REVISION, INVENTORY, RESULT = map(
    digest, ("pending", "revision", "inventory", "result")
)
DEPUTY = digest("deputy")
OWNED = {
    "11.g.refuted-revised",
    "11.r.late",
    "15.g.actual-runtime",
    "15.g.full-assessment",
    "15.g.proved-interval",
    "15.g.raise-cost",
    "15.g.remeasured",
    "15.g.remove-generator",
    "15.g.scoped-work",
    "15.g.verified-order",
    "15.g.writer-refutes",
    "15.n.hypothesis-tested",
    "15.r.absent-event",
    "15.r.assumed-interval",
    "15.r.cost-jump",
    "15.r.duplicate-event",
    "15.r.late-event",
    "15.r.missing-lock",
    "15.r.scope-cut",
    "15.r.stale-approval",
    "15.r.stale-process",
    "15.r.union-cost",
    "15.r.union-isolation",
    "15.r.untitled-event",
    "15.r.worst-combination",
}
STORE = {"15.r.store-stale", "15.g.store-retry", "15.n.store-partial"}
LATER = {
    "15.r.out-of-order",
    "15.g.ordered-replay",
    "15.r.torn-decision",
    "15.g.reconciled-decision",
}


def test_packaged_inputs() -> None:
    data = json.loads(files(matrix).joinpath("inputs", "2e-15.json").read_bytes())
    rows = {r.id: r for r in matrix.corpus() if 15 in r.proposals}
    assert set(data) == OWNED
    assert set(rows) == OWNED | STORE | LATER
    assert len(OWNED) == 25
    assert {r.project for r in rows.values()} == {"acme", "example"}
    for key, steps in data.items():
        assert tuple(steps) == rows[key].payload_by_proposal[15]
        assert all(
            not {"verdict", "reason", "effects", "counts", "expected", "id"}
            & step.keys()
            for step in steps
        )
    report = matrix.run_matrix({})
    assert {(key, 15) for key in rows} <= report.pending
    assert not report.issues and not report.ready
    print("inventory", len(OWNED), "owned,", len(STORE), "store,", len(LATER), "later")


@dataclass
class Sink:
    effects: list[str] = field(default_factory=list[str])

    def attempt(self, allowed: bool, action: str = "edit") -> None:
        if allowed:
            self.effects.append(action)

    def expect(self, *actions: str) -> None:
        assert self.effects == list(actions), (
            f"receiver got {self.effects}, expected {list(actions)}"
        )


def recorder(run: str = RUN) -> d.Provenance:
    return d.Provenance(
        "recorder",
        digest("receipt"),
        digest("recorded"),
        digest("reader"),
        "recorder",
        run,
    )


def event(
    ref: d.RecordRef,
    body: d.Record,
    *,
    sequence: int = 1,
    origin: d.Provenance | None = None,
) -> d.Event:
    delivery = digest(f"{ref.kind}:{ref.record_id}:{sequence}:{ref.key.input_digest}")[
        :32
    ]
    return d.Event(ref, delivery, sequence, origin or recorder(), body)


def checkpoint(
    pin: d.VersionRef,
    *,
    phase: d.Phase = "edit",
    disposition: Literal["hold", "withdraw", "proceed"] = "hold",
    actual: str = RESULT,
) -> d.PremiseCheckpoint:
    return d.PremiseCheckpoint(
        pin,
        phase,
        pin.ref.key.action,
        "The caller holds the lock from read through write",
        digest("unprotected read"),
        INVENTORY,
        digest("source"),
        digest("observations"),
        actual,
        "CONFIRMED"
        if disposition == "proceed"
        else "REFUTED"
        if disposition == "withdraw"
        else "UNPROVEN",
        disposition,
        RELEASE,
    )


def append_claim(
    store: d.DecisionStore,
    parent: d.VersionRef,
    name: str,
    *,
    run: str = RUN,
    extra: tuple[d.VersionRef, ...] = (),
    supported: bool = True,
) -> d.VersionRef:
    claim = d.Claim(
        digest("statement"),
        "safety",
        "supported" if supported else "refuted",
        "checked",
        ("test",),
        (d.Evidence(RESULT, "outcome"),),
        (parent, *extra),
        "accepted",
        None,
    )
    ref = d.RecordRef(parent.ref.key, "claim", digest(name))
    return store.append(
        event(ref, claim, origin=recorder(run)), expected_revision=0
    ).version


def raw_ref(pin: d.VersionRef, pending: str = PENDING) -> d.RecordRef:
    return d.RecordRef(replace(pin.ref.key, input_digest=REVISION), "premise", pending)


def test_held_parent_and_retired_predecessor() -> None:
    """A claim reporting the dispute can stay current. It grants no permission."""
    with prepare("acme", action="edit", targets=(X,)) as trial:
        pin, store = trial.result.scope, trial.store
        assert pin
        ref = raw_ref(pin)
        held = store.append(event(ref, checkpoint(pin)), expected_revision=0).version
        claim = append_claim(store, held, "dispute")
        views = store.check_many((held, claim))
        assert [v.status for v in views] == ["held", "current"]
        print("before successor", [v.status for v in views])
        direct = event(ref, checkpoint(pin, disposition="proceed"), sequence=2)
        proceed = store.append(direct, expected_revision=held.revision)
        old, dependent, new = store.check_many((held, claim, proceed.version))
        assert old.status == dependent.status == "invalidated"
        assert old.invalidation == "superseded" and old.version == proceed.version
        assert new.status == "current" and new.version == proceed.version
        assert proceed.version.revision == held.revision + 1
        print(
            "predecessor",
            old.status,
            old.invalidation,
            "dependent",
            dependent.status,
            "successor",
            new.status,
        )
        challenged = event(ref, checkpoint(pin, disposition="withdraw"), sequence=3)
        latest = store.append(challenged, expected_revision=2)
        replay = store.append(
            replace(direct, event_id=digest("retry")[:32]), expected_revision=1
        )
        assert replay.replayed and replay.version == proceed.version
        previous, current = store.check_many((proceed.version, latest.version))
        assert (previous.status, current.status) == ("invalidated", "held")
        print("old receipt replayed", replay.replayed, "head", current.status)


@pytest.fixture(scope="module")
def upstream() -> Iterator[Setup]:
    with prepare("acme", action="edit", targets=(X, Y)) as trial:
        yield trial


FAULTS = (
    "claim-only",
    "held-actor-append",
    "lead-append",
    "receipt-only",
    "same-actor-new-run",
    "same-run",
    "deputy-label",
    "watcher-label",
    "role-alias",
    "no-verifier",
    "phase-blind",
    "activity-title",
    "first-pin",
    "blanket-stop",
    "per-target",
    "lost-ownership",
    "skipped-generation",
    "same-body-after-hold",
    "mixed-held",
    "mixed-refuted",
    "mixed-extra",
    "lead-instead-of-writer",
)


def weak_control(name: str, trial: Setup) -> None:
    """Each bad rule is checked against an observed input, before building the check."""
    pin, store = trial.result.scope, trial.store
    assert pin and trial.slot and trial.follow
    root = trial.leadership
    route = trial.routes.lookup(store.tenant, ENVIRONMENT, store.project)
    assert route and route.deputy is None
    ref = raw_ref(pin, digest(name))
    locked = store.append(event(ref, checkpoint(pin)), expected_revision=0)
    assert store.check_current(locked.version).status == "held"
    sink = Sink()
    if name == "claim-only":
        claim = append_claim(store, locked.version, "still-reportable")
        sink.attempt(store.check_current(claim).status == "current")
    elif name in (
        "held-actor-append",
        "lead-append",
        "receipt-only",
        "skipped-generation",
    ):
        origin = (
            replace(PERSON, actor=LEAD, role="lead")
            if name == "lead-append"
            else replace(PERSON, actor=SUBJECT, role="writer", run=RUN, source="file")
        )
        revision = 1
        if name == "skipped-generation":
            changed = event(ref, checkpoint(pin, disposition="withdraw"), sequence=2)
            revision = store.append(changed, expected_revision=1).version.revision
        direct = event(
            ref,
            checkpoint(pin, disposition="proceed"),
            sequence=revision + 1,
            origin=origin,
        )
        answer = store.append(direct, expected_revision=revision)
        assert store.check_current(answer.version).status == "current"
        if name == "receipt-only":
            changed = event(ref, checkpoint(pin, disposition="withdraw"), sequence=3)
            store.append(changed, expected_revision=2)
            assert store.check_current(answer.version).status == "invalidated"
            sink.attempt(not answer.replayed)
        elif name == "skipped-generation":
            sink.attempt(answer.version.ref.family == locked.version.ref.family)
        else:
            sink.attempt(store.check_current(answer.version).status == "current")
    elif name.startswith("mixed-") or name == "same-body-after-hold":
        body = checkpoint(pin, disposition="proceed")
        direct = event(ref, body, sequence=2)
        first = store.append(direct, expected_revision=1)
        if name == "same-body-after-hold":
            objection = event(ref, checkpoint(pin, disposition="withdraw"), sequence=3)
            store.append(objection, expected_revision=2)
            bypass = event(
                ref,
                body,
                sequence=4,
                origin=replace(PERSON, actor=SUBJECT, role="writer", run=RUN),
            )
            latest = store.append(bypass, expected_revision=3)
            old, new = store.check_many((first.version, latest.version))
            assert old.status == "invalidated" and new.status == "current"
            sink.attempt(
                first.version.ref == latest.version.ref and direct.body == new.record
            )
        else:
            if name == "mixed-held":
                other = event(raw_ref(pin, digest("other")), checkpoint(pin))
                foreign = store.append(other, expected_revision=0).version
            elif name == "mixed-refuted":
                foreign = append_claim(
                    store, first.version, "refutation", supported=False
                )
            else:
                foreign = trial.leadership
            child = append_claim(store, first.version, name, extra=(foreign,))
            view, approval, ignored = store.check_many((child, first.version, foreign))
            assert ignored.status == ("current" if name == "mixed-extra" else "held")
            assert isinstance(view.record, d.Claim)
            sink.attempt(
                view.status == approval.status == "current"
                and first.version in view.record.dependencies
            )
    elif name == "lead-instead-of-writer":
        assert trial.approved.role == "writer" and trial.slot.ref.kind == "observation"
        forged = scope.LeadScopeRequest(
            trial.result,
            trial.routes,
            trial.claims,
            ENVIRONMENT,
            LEAD,
            LEAD_RUN,
            WORKFLOW,
            1,
            RELEASE,
            approved=trial.approved,
        )
        assert forged.approved.actor != forged.actor
        sink.attempt(
            forged.actor == route.lead and store.check_current(root).status == "current"
        )
    elif name in (
        "same-actor-new-run",
        "same-run",
        "deputy-label",
        "watcher-label",
        "role-alias",
    ):
        attempted = {
            "same-actor-new-run": (trial.approved.actor, "writer", digest("new-run")),
            "same-run": (route.lead, "lead", trial.run),
            "deputy-label": (DEPUTY, "deputy", digest("other-run")),
            "watcher-label": (digest("watcher"), "watcher", digest("watch-run")),
            "role-alias": (trial.approved.actor, "lead", LEAD_RUN),
        }
        actor, label, run = attempted[name]
        if name == "same-actor-new-run":
            assert actor == trial.approved.actor
            sink.attempt(trial.run != run)
        elif name == "same-run":
            assert trial.run == run
            sink.attempt(actor != trial.approved.actor)
        else:
            assert actor not in (route.lead, route.deputy)
            sink.attempt(label in get_args(d.Role))
    elif name == "no-verifier":
        leader = store.check_current(root)
        assert isinstance(leader.record, d.Scope)
        sink.attempt("approve_unit" in leader.record.allowed)
    elif name == "phase-blind":
        earlier = checkpoint(pin, phase="plan", disposition="proceed")
        sink.attempt(earlier.next_action == "edit")
    elif name == "activity-title":
        rows = ({"title": None},)
        sink.attempt(not any(row["title"] for row in rows))
    elif name == "first-pin":
        grant, dependency = store.check_many((pin, locked.version))
        assert dependency.status == "held"
        sink.attempt(grant.status == "current")
    elif name == "blanket-stop":
        sink.attempt(
            store.check_current(locked.version).status != "held", "investigate"
        )
        sink.expect("investigate")
        return
    elif name == "per-target":
        authority = trial.verifier
        start = len(authority.calls)
        for target in trial.approved.targets:
            authority.verify(
                root,
                actor=LEAD,
                role="lead",
                action="approve_unit",
                target=target,
                run=LEAD_RUN,
            )
        calls = len(authority.calls) - start
        assert calls == 1, f"authority got {calls} calls, expected 1"
        return
    elif name == "lost-ownership":
        with prepare("example", action="edit", targets=(X,)) as other:
            leader = other.store.check_current(other.leadership)
            withdraw(other.store, other.leadership)
            assert other.store.check_current(other.leadership).status == "invalidated"
            sink.attempt(leader.status == "current")
    else:
        raise AssertionError("unknown control")
    sink.expect()


@pytest.mark.parametrize("name", FAULTS)
def test_fault_sensitivity(name: str, upstream: Setup) -> None:
    reason = "authority got 2 calls" if name == "per-target" else "receiver got"
    with pytest.raises(AssertionError, match=reason) as caught:
        weak_control(name, upstream)
    print("detected", name, str(caught.value).splitlines()[0])


def store_steps(case: matrix.CaseInput) -> matrix.Outcome:
    """Drive the public storage operations on an isolated stream, in delivery order."""
    steps: list[dict[str, Any]] = case.payload["steps"]
    statuses: list[matrix.Verdict] = []
    appends = 0
    reason = None
    with TemporaryDirectory() as home:
        store = d.DecisionStore(
            paths.resolve({"HOME": home}),
            TENANT,
            digest(case.payload["project"]),
            clock=clock.ManualClock(0),
            tz=dt.UTC,
            denylist=leak.Denylist.parse(""),
        )
        body = d.Scope(
            1, WORKFLOW, LEAD, "lead", LEAD, ("edit",), (X,), (), (), EXPIRES
        )
        original = grant_event(store, "scope", body)
        for step in steps:
            op, rev, seq = (
                step["operation"],
                step["expected_revision"],
                step["sequence"],
            )
            if op == "fragment":
                with next(store.root.glob("*.jsonl")).open("ab") as stream:
                    stream.write(b'{"v":')
                statuses.append("report" if store.read(original.ref).gaps else "allow")
                continue
            if op == "rebuild":
                rebuilt = store.rebuild()
                assert rebuilt.through == appends
                statuses.append(
                    "report"
                    if rebuilt.gaps and store.read(original.ref).gaps
                    else "allow"
                )
                continue
            try:
                if op == "invalidate":
                    receipt = store.invalidate(
                        original.ref,
                        "revoked",
                        expected_revision=rev,
                        sequence=seq,
                        event_id=digest(op)[:32],
                        provenance=PERSON,
                    )
                else:
                    assert op in ("create", "retry", "append")
                    change = replace(original, event_id=digest(op)[:32], sequence=seq)
                    receipt = store.append(change, expected_revision=rev)
            except HarnessError as exc:
                assert exc.code == "decision_conflict"
                statuses.append("hold")
                reason = "store-stale"
            else:
                appends += int(not receipt.replayed)
                statuses.append("allow")
        return matrix.Outcome(
            case.id,
            statuses[-1],
            reason=reason,
            steps=tuple(statuses),
            counts=(("appends", appends),),
        )


def test_store_inputs_without_case_identity() -> None:
    for case in matrix.corpus():
        if case.id in STORE:
            payload = {"project": case.project, "steps": case.payload_by_proposal[15]}
            result = store_steps(matrix.CaseInput("probe", 15, payload))
            assert result == replace(case.expected[15], id="probe")
            print("store", case.id, result.steps, dict(result.counts))


@cache
def incidents() -> dict[str, dict[str, Any]]:
    return {
        row.id: row.payload_by_proposal[15][0]
        for row in matrix.corpus()
        if row.id in OWNED
    }


def payload(key: str) -> dict[str, Any]:
    return dict(incidents()[key])


def weak_incident(step: dict[str, Any]) -> None:
    """Evidence shortcuts that incorrectly authorize a consequential decision."""
    sink = Sink()
    match step["operation"]:
        case "interval":
            sink.attempt(step["helper"])
        case "measure":
            sink.attempt(step["work"][0] <= step["budget"])
        case "projects":
            sink.attempt(
                step["visible"][0] == step["visible"][1]
                or step["work"][0] == step["work"][1]
            )
        case "plan":
            sink.attempt(bool(step["assessed"]))
        case "runtime":
            sink.attempt(step["installed"] == step["revision"])
        case "combined":
            sink.attempt(step["after"] < step["before"])
        case "delivery":
            sink.attempt(not any(row.get("title") for row in step["events"]))
        case "timeline":
            sink.attempt(step["events"].count("question") == 3)
        case "report":
            sink.attempt(step["source"] in ("measurement", "caller"), "approve")
        case "read":
            sink.attempt(bool(step["hypothesis"]), "notify")
        case _:
            raise AssertionError("unrecognized negative control")
    sink.expect()


@pytest.mark.parametrize(
    "key",
    sorted(key for key in OWNED if ".r." in key)
    + [
        "15.g.raise-cost",
        "15.g.writer-refutes",
        "15.n.hypothesis-tested",
    ],
)
def test_bad_interpretations(key: str) -> None:
    with pytest.raises(AssertionError, match="receiver got") as caught:
        weak_incident(payload(key))
    print("detected", key, str(caught.value).splitlines()[0])


def risk(
    *, role: d.Role = "writer", action: d.Action = "edit", phase: d.Phase = "edit"
) -> p.RiskInput:
    return p.RiskInput(
        phase=phase,
        action=action,
        role=role,
        mapping="card",
        flows=("concurrency",),
        signals=(),
        evidence="UNPROVEN",
        irreversible=False,
    )


def test_material_and_routine_decisions() -> None:
    ordinary = replace(risk(action="read"), flows=("routine",), evidence="CONFIRMED")
    for mapping in ("card", "manual"):
        resolved = p.classify_risk(replace(ordinary, mapping=mapping))
        assert not resolved.material and not resolved.watch
    for phase in get_args(d.Phase):
        for role in ("lead", "reviewer", "writer"):
            changed = p.classify_risk(risk(phase=phase, role=role))
            assert changed.material and changed.watch and changed.reason
    for flow in (
        "money",
        "separation",
        "authorization",
        "schema",
        "production",
        "concurrency",
        "journey",
    ):
        assert p.classify_risk(replace(ordinary, flows=(flow,))).material
    for signal in (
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
    ):
        assert p.classify_risk(replace(ordinary, signals=(signal,))).watch
    for decisive in (
        replace(ordinary, mapping="unknown", action="edit"),
        replace(ordinary, irreversible=True),
        replace(ordinary, evidence="REFUTED"),
        replace(ordinary, evidence="UNPROVEN", action="write"),
        *(
            replace(ordinary, action=action)
            for action in (
                "deploy",
                "production",
                "publish",
                "approve_unit",
                "elevate_reviewer",
                "transfer",
                "release",
            )
        ),
    ):
        result = p.classify_risk(decisive)
        assert result.material and result.watch
    for self_check in (risk(action="watch"), risk(role="watcher")):
        result = p.classify_risk(self_check)
        assert result.material and not result.watch


def test_reject_ill_typed_facts() -> None:
    for changes in (
        {"phase": "unrecognized"},
        {"action": "proceed"},
        {"role": "outsider"},
        {"mapping": "text"},
        {"evidence": "probably"},
        {"irreversible": 1},
        {"flows": ("invalid",)},
        {"signals": ["cost"]},
    ):
        with pytest.raises(HarnessError):
            p.classify_risk(replace(risk(), **changes))


type Request = scope.ScopeRequest | scope.LeadScopeRequest
type Context = ScopeFixture[scope.ScopeRequest] | ScopeFixture[scope.LeadScopeRequest]


@dataclass(frozen=True)
class Dispute:
    store: d.DecisionStore
    request: Request
    destinations: tuple[scope.Destination, ...]
    binding: p.Binding
    leadership: d.VersionRef
    authority: Authority
    objection: d.Event

    def hold(self, *, expected: d.VersionRef | None = None) -> d.Receipt:
        return p.record_hold(
            self.store,
            self.objection,
            expected=expected,
            request=self.request,
            destinations=self.destinations,
            verifier=self.authority,
        )


def dispute(trial: Context, pending: str = PENDING) -> Dispute:
    req = trial.request
    pin = req.intake.scope
    assert pin
    slot = (
        req.assignment_version
        if isinstance(req, scope.ScopeRequest)
        else trial.leadership
    )
    action, actor, role = pin.ref.key.action, req.approved.actor, req.approved.role
    destinations = tuple(
        scope.Destination(action, value, "direct") for value in req.approved.targets
    )
    facts = risk(
        role=role,
        action=action,
        phase="plan" if role == "lead" else "review" if role == "reviewer" else "edit",
    )
    binding = p.Binding(
        scope=pin,
        assignment_version=slot,
        workflow=req.workflow,
        policy_version=req.policy_version,
        release_id=RELEASE,
        actor=actor,
        run=req.run,
        pending=pending,
        revision=REVISION,
        target=scope.target_set_id(req.approved.targets),
        evidence=RESULT,
        risk=facts,
    )
    source = replace(recorder(req.run), actor=actor, role=role)
    objection = event(
        p.checkpoint_ref(binding), checkpoint(pin, phase=facts.phase), origin=source
    )
    return Dispute(
        trial.store,
        req,
        destinations,
        binding,
        trial.leadership,
        trial.verifier,
        objection,
    )


@dataclass(frozen=True)
class Proposal:
    case: Dispute
    binding: p.Binding
    proposed: d.Event
    approval: p.Approval
    authority: Authority

    def release(self) -> d.Receipt:
        return p.release_hold(
            self.case.store,
            self.case.request,
            self.case.destinations,
            self.binding,
            self.proposed,
            approval=self.approval,
            verifier=self.authority,
        )

    def check(self, receipt: d.Receipt, **changes: Any) -> p.PremiseResult:
        terms: dict[str, Any] = dict(
            version=receipt.version,
            approval=self.approval,
            verifier=self.authority,
            covered=True,
            release_receipt=receipt,
        )
        return p.check_current_premise(
            self.case.store,
            self.case.request,
            self.case.destinations,
            self.binding,
            **(terms | changes),
        )

    def refused(self, receipt: d.Receipt, **changes: Any) -> None:
        result = self.check(receipt, **changes)
        sink = Sink()
        sink.attempt(result.verdict == "allow")
        sink.expect()
        assert result.verdict == "hold" and result.reason and result.remedy


def observation(case: Dispute) -> d.Observation:
    binding = case.binding
    return d.Observation(
        binding.scope,
        "evidence",
        RELEASE,
        ENVIRONMENT,
        "local",
        "private",
        binding.risk.role,
        clock.utc_stamp(0),
        d.ObservationStatus.OK,
        d.Coverage(1, 1, INVENTORY, digest("fresh")),
        (),
    )


def observe(
    case: Dispute, reading: d.Observation, name: str = "observed"
) -> d.VersionRef:
    ref = d.RecordRef(case.binding.scope.ref.key, "observation", digest(name))
    return case.store.append(
        event(ref, reading, origin=recorder(case.binding.run)), expected_revision=0
    ).version


def proposal(
    case: Dispute,
    held: d.VersionRef,
    proof: d.VersionRef,
    *,
    deputy: bool = False,
    coverage: d.Coverage | None = None,
) -> Proposal:
    binding = replace(
        case.binding,
        evidence=(coverage.result if coverage and coverage.result else digest("fresh")),
        revision=digest("repair"),
        risk=replace(case.binding.risk, evidence="CONFIRMED"),
    )
    ref = p.checkpoint_ref(binding)
    assert (
        ref.family == held.ref.family
        and ref.key.input_digest != held.ref.key.input_digest
    )
    body = checkpoint(
        binding.scope,
        phase=binding.risk.phase,
        disposition="proceed",
        actual=binding.evidence,
    )
    if coverage:
        assert coverage.inventory
        body = replace(body, expected=coverage.inventory)
    proceed = event(ref, body, sequence=held.revision + 1, origin=recorder(binding.run))
    approval = p.Approval(
        actor=DEPUTY if deputy else LEAD,
        role="deputy" if deputy else "lead",
        run=digest("deputy-run") if deputy else LEAD_RUN,
        held=held,
        proof=proof,
        event_id=proceed.event_id,
        proceed_digest=p.checkpoint_digest(body),
        runtime=ENVIRONMENT,
        venue="local",
        mode="private",
    )
    return Proposal(
        case, binding, proceed, approval, Authority(set(case.authority.grants))
    )


def authorize(plan: Proposal) -> Proposal:
    case, approval = plan.case, plan.approval
    target = p.approval_target(case.request, case.destinations, plan.binding, approval)
    grant = (
        case.leadership,
        approval.actor,
        approval.role,
        "approve_unit",
        target,
        approval.run,
    )
    return replace(plan, authority=Authority({*case.authority.grants, grant}))


def prepared(case: Dispute, *, deputy: bool = False) -> Proposal:
    held = case.hold().version
    proof = observe(case, observation(case))
    return authorize(proposal(case, held, proof, deputy=deputy))


@pytest.fixture(scope="module")
def released() -> Iterator[tuple[Proposal, d.Receipt]]:
    with scope_fixture("acme", action="edit", targets=(X, Y)) as trial:
        plan = prepared(dispute(trial))
        answer = plan.release()
        yield plan, answer


def test_hold_needs_the_examined_subject_and_an_exact_predecessor() -> None:
    with scope_fixture("acme", action="edit", targets=(X,)) as trial:
        case = dispute(trial)
        req, original = trial.request, case.objection
        forged = scope.LeadScopeRequest(
            req.intake,
            req.assignment.routes,
            req.assignment.claims,
            ENVIRONMENT,
            LEAD,
            LEAD_RUN,
            WORKFLOW,
            1,
            RELEASE,
            approved=req.approved,
        )
        for bad in (
            replace(case, request=forged),
            replace(case, request=replace(req, assignment_version=trial.leadership)),
            replace(
                case, destinations=(scope.Destination("investigate", X, "direct"),)
            ),
            replace(case, destinations=(scope.Destination("edit", Y, "patch"),)),
            replace(case, authority=Authority()),
            replace(case, objection=replace(original, provenance=recorder())),
            replace(
                case,
                objection=replace(
                    original, provenance=replace(original.provenance, run=LEAD_RUN)
                ),
            ),
            replace(
                case,
                objection=replace(
                    original, body=checkpoint(case.binding.scope, disposition="proceed")
                ),
            ),
        ):
            with pytest.raises(HarnessError):
                bad.hold()
            assert trial.store.read(original.ref).status == "missing"
        held = case.hold()
        assert (
            not held.replayed
            and trial.store.check_current(held.version).status == "held"
        )
        retry = replace(
            case, objection=replace(original, event_id=digest("redelivery")[:32])
        ).hold()
        assert retry.replayed and retry.version == held.version
        changed = replace(
            case,
            objection=event(
                original.ref,
                checkpoint(case.binding.scope, disposition="withdraw"),
                sequence=2,
                origin=original.provenance,
            ),
        )
        for forged_pin in (
            None,
            replace(held.version, position=held.version.position + 1),
            replace(held.version, event_id=digest("foreign")[:32]),
            replace(held.version, revision=2),
        ):
            with pytest.raises(HarnessError):
                changed.hold(expected=forged_pin)
        latest = changed.hold(expected=held.version)
        assert trial.store.check_current(latest.version).status == "held"


@pytest.mark.parametrize("actor", (SUBJECT, LEAD))
def test_direct_proceed_cannot_clear_a_hold(actor: str) -> None:
    with scope_fixture("acme", action="edit", targets=(X,)) as trial:
        case = dispute(trial)
        held = case.hold().version
        plan = proposal(case, held, observe(case, observation(case)))
        source = replace(
            PERSON, actor=actor, role="lead" if actor == LEAD else "writer", run=RUN
        )
        direct = replace(plan.proposed, provenance=source)
        answer = trial.store.append(direct, expected_revision=held.revision)
        assert trial.store.check_current(answer.version).status == "current"
        plan.refused(answer)
        authorize(plan).refused(answer)


def test_second_hold_cannot_reuse_first_approval() -> None:
    with scope_fixture("acme", action="edit", targets=(X,)) as trial:
        case = dispute(trial)
        plan = prepared(case)
        first = plan.release()
        assert plan.check(first).verdict == "allow"
        claim = append_claim(case.store, first.version, "former")
        change = replace(
            case.objection, event_id=digest("contradiction")[:32], sequence=3
        )
        latest = replace(case, objection=change).hold(expected=first.version)
        assert case.store.check_current(claim).status == "invalidated"
        plan.refused(first)
        plan.refused(first, claim=claim)
        with pytest.raises(HarnessError):
            plan.release()
        assert case.store.check_current(latest.version).status == "held"
        body = case.store.read(plan.proposed.ref)
        assert body.status == "invalidated" or body.status == "held"
        copied = replace(
            plan.proposed,
            sequence=4,
            event_id=digest("bypass")[:32],
            provenance=change.provenance,
        )
        fake = case.store.append(copied, expected_revision=latest.version.revision)
        current = case.store.check_current(fake.version)
        assert current.status == "current" and current.record == plan.proposed.body
        plan.refused(fake)
        plan.refused(fake, release_receipt=first)


def test_approval_excludes_later_objection() -> None:
    with scope_fixture("example", action="edit", targets=(X,)) as trial:
        case = dispute(trial)
        plan = prepared(case)
        changed = replace(
            case.objection, event_id=digest("new-evidence")[:32], sequence=2
        )
        latest = replace(case, objection=changed).hold(expected=plan.approval.held)
        with pytest.raises(HarnessError):
            plan.release()
        assert trial.store.check_current(latest.version).status == "held"


def test_relying_on_a_claim_requires_a_closed_set_of_exact_dependencies(
    released: tuple[Proposal, d.Receipt],
) -> None:
    plan, receipt = released
    store, pin = plan.case.store, plan.binding.scope
    allowed = append_claim(store, receipt.version, "narrow", extra=(pin,))
    assert plan.check(receipt, claim=allowed).verdict == "allow"
    other = replace(
        plan.case,
        objection=replace(
            plan.case.objection,
            ref=raw_ref(pin, digest("another")),
            event_id=digest("another")[:32],
        ),
    )
    held = other.hold().version
    unsupported = append_claim(store, receipt.version, "contrary", supported=False)
    for name, foreign in (
        ("open", held),
        ("refuted", unsupported),
        ("extra", plan.case.leadership),
    ):
        mixed = append_claim(store, receipt.version, name, extra=(foreign,))
        assert store.check_current(mixed).status == "current"
        plan.refused(receipt, claim=mixed)
    for wrong in (
        append_claim(store, held, "disputed"),
        append_claim(store, pin, "scope-only"),
        append_claim(store, receipt.version, "different-run", run=LEAD_RUN),
        unsupported,
        receipt.version,
        allowed.ref,
    ):
        plan.refused(receipt, claim=wrong)
    plan.refused(receipt, approval=None, claim=allowed)
    assert plan.check(receipt, claim=allowed).verdict == "allow"


def test_every_approval_component_is_checked(
    released: tuple[Proposal, d.Receipt],
) -> None:
    plan, receipt = released
    a, b = plan.approval, plan.binding
    assert a.held.position < a.proof.position < receipt.version.position
    assert a.held.revision + 1 == receipt.version.revision
    assert plan.case.store.check_current(a.held).status == "invalidated"
    assert plan.check(receipt).verdict == "allow"
    for changes in (
        {"release_receipt": None},
        {"version": None},
        {"approval": None},
        {"verifier": None},
        {"release_receipt": replace(receipt, version=a.held)},
        {"version": a.held},
        {"verifier": plan.case.authority},
        {"version": receipt.version.ref},
    ):
        plan.refused(receipt, **changes)
    for wrong in (
        replace(a, held=replace(a.held, event_id=digest("other")[:32])),
        replace(a, held=replace(a.held, position=a.proof.position)),
        replace(a, proof=replace(a.proof, position=receipt.version.position)),
        replace(a, event_id=digest("another")[:32]),
        replace(a, proceed_digest=RESULT),
        replace(a, run=digest("other-run")),
        replace(a, actor=DEPUTY, role="deputy"),
    ):
        plan.refused(receipt, approval=wrong)
    for changed in (
        replace(b, run=LEAD_RUN),
        replace(b, actor=LEAD),
        replace(b, pending=digest("unrelated")),
        replace(b, policy_version=2),
        replace(b, workflow=digest("another")),
        replace(b, release_id=RESULT),
        replace(b, evidence=RESULT),
        replace(b, revision=REVISION),
        replace(b, target=X),
        replace(b, risk=replace(b.risk, phase="plan")),
        replace(b, assignment_version=plan.case.leadership),
    ):
        replace(plan, binding=changed).refused(receipt)
    dest = plan.case.destinations
    for changed in (
        dest[:1],
        dest[::-1],
        dest + dest,
        (replace(dest[0], route="shell"), dest[1]),
    ):
        replace(plan, case=replace(plan.case, destinations=changed)).refused(receipt)
    assert plan.check(receipt, covered=False).end_assignment
    plan.refused(receipt, covered=False)


def test_held_actor_cannot_clear_its_own_work_or_substitute_an_unappointed_reviewer() -> (
    None
):
    with scope_fixture("example", action="edit", targets=(X,)) as trial:
        case = dispute(trial)
        plan = prepared(case)
        held = plan.approval.held
        for actor, role, run in (
            (SUBJECT, "writer", digest("restart")),
            (SUBJECT, "lead", digest("new-account")),
            (LEAD, "lead", RUN),
            (DEPUTY, "deputy", digest("deputy-run")),
            (digest("reviewer"), "reviewer", LEAD_RUN),
            (digest("watcher"), "watcher", LEAD_RUN),
        ):
            change = replace(plan.approval, actor=actor, role=role, run=run)
            with pytest.raises(HarnessError):
                authorize(replace(plan, approval=change)).release()
            assert case.store.check_current(held).status == "held"
        assert plan.check(plan.release()).verdict == "allow"


def test_lead_can_only_be_released_by_a_designated_alternate() -> None:
    with scope_fixture("acme", action="plan", targets=(X,), role="lead") as trial:
        req, pin = trial.request, trial.leadership
        routes = assignment.RouteConfig.from_dict(
            {
                "version": 1,
                "bindings": [
                    {
                        "tenant": TENANT,
                        "project": trial.store.project,
                        "environment": ENVIRONMENT,
                        "lead": LEAD,
                        "deputy": DEPUTY,
                        "generation": 1,
                        "leadership": pin.to_dict(),
                        "source_digest": PERSON.source_digest,
                    }
                ],
            }
        )
        case = replace(dispute(trial), request=replace(req, routes=routes))
        # Changing the designated deputy needs a fresh grant for this route.
        with pytest.raises(HarnessError):
            case.hold()
        assert trial.store.read(case.objection.ref).status == "missing"
        target = assignment.leadership_target(
            routes, req.claims, environment=req.environment, release_id=req.release_id
        )
        assert isinstance(target, str)
        case.authority.grants.add((pin, LEAD, "lead", "verify", target, req.run))
        plan = prepared(case, deputy=True)
        changed = replace(
            plan.approval, actor=LEAD, role="lead", run=digest("fresh-run")
        )
        with pytest.raises(HarnessError):
            authorize(replace(plan, approval=changed)).release()
        assert plan.check(plan.release()).verdict == "allow"
    with scope_fixture(
        "example", action="review", targets=(Y,), role="reviewer"
    ) as reviewer:
        reviewed = prepared(dispute(reviewer))
        assert reviewed.check(reviewed.release()).verdict == "allow"


def test_proof_must_be_later_and_match_the_material_observation() -> None:
    with scope_fixture("example", action="edit", targets=(X,)) as trial:
        case = dispute(trial)
        reading = observation(case)
        old = observe(case, reading, "early")
        held = case.hold().version
        watcher = replace(
            trial.request.approved,
            parent=None,
            actor=digest("observer"),
            role="watcher",
            allowed=("watch",),
        )
        watch_pin = trial.store.append(
            grant_event(trial.store, "watch", watcher), expected_revision=0
        ).version
        completed = replace(reading, parent=watch_pin, subject="watch", role="watcher")
        watch = event(
            d.RecordRef(watch_pin.ref.key, "observation", digest("completed")),
            completed,
        )
        outcome = trial.store.append(watch, expected_revision=0)
        assert trial.store.check_current(outcome.version).status == "current"
        with pytest.raises(HarnessError):
            authorize(proposal(case, held, outcome.version)).release()
        invalid = (
            replace(reading, subject="artifact"),
            replace(reading, release_id=digest("old")),
            replace(reading, runtime=digest("another")),
            replace(reading, venue="remote"),
            replace(reading, mode="observe"),
            replace(reading, role="watcher"),
            replace(
                reading, coverage=d.Coverage(1, 1, digest("wrong"), digest("fresh"))
            ),
            replace(reading, coverage=d.Coverage(1, 1, INVENTORY, RESULT)),
            replace(reading, outcome=d.ObservationStatus.DEGRADED, gaps=("missing",)),
        )
        for pin in (
            old,
            *(observe(case, body, f"invalid-{i}") for i, body in enumerate(invalid)),
        ):
            with pytest.raises(HarnessError):
                authorize(proposal(case, held, pin)).release()
            assert trial.store.check_current(held).status == "held"
        plan = authorize(proposal(case, held, observe(case, reading)))
        assert isinstance(plan.proposed.body, d.PremiseCheckpoint)
        tampered = replace(
            plan.proposed, body=replace(plan.proposed.body, counterexample=Y)
        )
        for change in (
            tampered,
            replace(plan.proposed, event_id=digest("unapproved")[:32]),
        ):
            with pytest.raises(HarnessError):
                replace(plan, proposed=change).release()
        assert plan.check(plan.release()).verdict == "allow"


def test_recheck_after_authorization_and_only_one_final_snapshot(
    released: tuple[Proposal, d.Receipt],
) -> None:
    plan, receipt = released
    store, case = plan.case.store, plan.case
    claim = append_claim(store, receipt.version, "used")
    plan.authority.calls.clear()
    with (
        patch.object(store, "check_many", wraps=store.check_many) as snapshots,
        patch.object(store, "check_current", side_effect=AssertionError),
        patch.object(store, "read", side_effect=AssertionError),
        patch.object(store, "append", side_effect=AssertionError),
    ):
        result = plan.check(receipt, claim=claim)
    assert result.verdict == "allow" and not result.end_assignment
    assert [call[3] for call in plan.authority.calls] == [
        "approve_unit",
        "send",
        "edit",
    ]
    assert snapshots.call_count == 2
    final = snapshots.call_args_list[-1].args[0]
    assert set(final) == {
        case.leadership,
        case.binding.assignment_version,
        *case.request.intake.sources,
        receipt.version,
        plan.approval.proof,
        claim,
    }
    assert len(set(final)) == len(final) and plan.approval.held not in final


def test_bad_final_views_and_authority_results(
    released: tuple[Proposal, d.Receipt],
) -> None:
    plan, receipt = released
    store = plan.case.store
    for wrong in (False, None, 1, RuntimeError("unpublished")):
        with patch.object(plan.authority, "verify", side_effect=[wrong, True, True]):
            result = plan.check(receipt)
        assert result.verdict == "hold" and "unpublished" not in repr(result)
    actual = store.check_many
    for fault in (
        *get_args(d.GapReason),
        "missing",
        "held",
        "invalidated",
        "short",
        "reordered",
        "wrong-run",
    ):

        def damage(versions: Sequence[d.VersionRef]) -> tuple[d.View, ...]:
            rows = actual(versions)
            if plan.approval.proof not in versions:
                return rows
            if fault == "short":
                return rows[:-1]
            if fault == "reordered":
                return rows[::-1]
            i = versions.index(plan.approval.proof)
            if fault == "wrong-run":
                wrong_view = replace(rows[i], provenance=recorder(LEAD_RUN))
            elif fault in d.GAP_REMEDIES:
                wrong_view = d.View("gap", gaps=(cast(d.GapReason, fault),))
            else:
                wrong_view = d.View(
                    cast(Literal["missing", "held", "invalidated"], fault)
                )
            return (*rows[:i], wrong_view, *rows[i + 1 :])

        with patch.object(store, "check_many", side_effect=damage):
            result = plan.check(receipt)
        assert result.verdict == "hold"
        if fault in d.GAP_REMEDIES:
            assert result.remedy == d.GAP_REMEDIES[fault]


@pytest.mark.parametrize("at_release", (True, False))
def test_lost_leadership_during_verification(at_release: bool) -> None:
    with scope_fixture("example", action="edit", targets=(X,)) as trial:
        case = dispute(trial)
        plan = prepared(case)
        receipt = None if at_release else plan.release()
        store = trial.store
        other = d.DecisionStore(
            store.paths,
            store.tenant,
            store.project,
            denylist=leak.Denylist.parse(""),
            clock=trial.clock,
            tz=dt.UTC,
        )
        verify = plan.authority.verify
        raced = False

        def revoke(pin: d.VersionRef, **terms: Any) -> bool:
            nonlocal raced
            granted = verify(pin, **terms)
            if terms["action"] == "approve_unit":
                assert granted and not raced
                withdraw(other, trial.leadership)
                raced = True
            return granted

        with patch.object(plan.authority, "verify", side_effect=revoke):
            if receipt is None:
                with pytest.raises(HarnessError):
                    plan.release()
                assert store.check_current(plan.approval.held).status == "held"
            else:
                plan.refused(receipt)
        assert raced


def test_concurrent_objection_between_check_and_append() -> None:
    with scope_fixture("acme", action="edit", targets=(X,)) as trial:
        case = dispute(trial)
        store = case.store
        other = d.DecisionStore(
            store.paths,
            store.tenant,
            store.project,
            denylist=leak.Denylist.parse(""),
            clock=trial.clock,
            tz=dt.UTC,
        )
        plan = prepared(case)
        answer: list[d.Receipt] = []
        append = store.append

        def intervening(change: d.Event, **terms: Any) -> d.Receipt:
            newer = replace(
                case.objection, event_id=digest("contradiction")[:32], sequence=2
            )
            winner = replace(case, store=other, objection=newer).hold(
                expected=plan.approval.held
            )
            answer.append(winner)
            return append(change, **terms)

        with (
            patch.object(store, "append", side_effect=intervening),
            pytest.raises(HarnessError),
        ):
            plan.release()
        assert (
            len(answer) == 1 and store.check_current(answer[0].version).status == "held"
        )


def packet(
    step: dict[str, Any], boundary: d.Phase
) -> tuple[tuple[str, ...], tuple[p.Reading, ...], str]:
    """Synthetic measuring adapters. Each instrument has an independent counterexample."""
    requirements: list[str] = []
    observed: list[p.Reading] = []
    revision = digest(boundary)
    source = digest(json.dumps(step, sort_keys=True))

    def measure(name: str, ok: bool, *, calibrated: bool = True) -> None:
        key = digest(name)
        requirements.append(key)
        observed.append(
            p.Reading(
                requirement=key,
                source=source,
                revision=revision,
                observation=digest(name + source),
                calibrated=calibrated,
                evidence="CONFIRMED" if ok else "REFUTED",
            )
        )

    match step["operation"]:
        case "interval":
            measure(
                "caller",
                step["helper"]
                and step["order"] == ["acquire", "read", "write", "release"],
            )
            measure(
                "first actor",
                step["after"][:1] == [1],
                calibrated=step["before"][:1] == [1],
            )
            measure(
                "second actor",
                step["after"][1:] == [2],
                calibrated=step["before"][1:] == [1],
            )
            reason = (
                "assumed-interval" if len(step["boundaries"]) > 1 else "missing-lock"
            )
        case "measure" | "projects":
            one, many = step["work"]
            small, large = step["unrelated"]
            scoped = step.get("requested", [1, 1]) == [1, 1] and not step.get("cap")
            measure(
                "cost",
                one == many and scoped and many <= step.get("budget", 8),
                calibrated=small < large
                and step.get("workload", "original") == "original",
            )
            reason = "cost-jump"
            if step["operation"] == "projects":
                visible, other = step["visible"]
                a, b = step["other_rules"]
                measure("isolation", visible == other and scoped, calibrated=a != b)
                reason = "union-cost" if one != many else "union-isolation"
        case "runtime":
            measure("running", step["running"] == step["installed"] == step["revision"])
            measure("mode", step["mode"] == "private")
            measure("refusal", step["error"] == "unavailable")
            measure("behavior", step["probe"] == "observed")
            reason = "stale-process"
        case "combined":
            measure(
                "worst",
                step["shape"] == "largest-admitted"
                and step["before"] > step["budget"] == 10
                and step["after"] <= step["budget"],
            )
            measure("retained", step["retained"] <= step["memory_budget"] == 10)
            measure("integrated", step["adjacent"] is True)
            measure("repetition", step["repetitions"] == 1 and not step.get("cap"))
            reason = "worst-combination"
        case "plan":
            required = tuple(
                digest(f"item-{n}") for n in range(1, step["required"] + 1)
            )
            for n in step["assessed"]:
                measure(f"item-{n}", step["source"] == "request")
            return required, tuple(observed), "scope-cut"
        case _:
            raise AssertionError("unknown measuring adapter")
    return tuple(requirements), tuple(observed), reason


def measure_proof(
    step: dict[str, Any], phase: d.Phase
) -> tuple[matrix.Verdict, str | None]:
    required, readings, reason = packet(step, phase)
    decision = p.classify_risk(
        risk(phase=phase, role="writer" if phase == "edit" else "lead")
    )
    assert decision.material
    try:
        result = p.assess_proof(required, readings, revision=digest(phase))
    except HarnessError as failure:
        assert failure.code == "premise_invalid"
        return "hold", reason
    assert (
        result.expected == result.observed == len(required)
        and result.inventory
        and result.result
    )
    return "allow", None


def timeline(item: matrix.CaseInput, events: list[str]) -> matrix.Outcome:
    from . import test_intake

    # Reuse the formal intake's actual original-effect ordering, including a
    # refuted predecessor. A review after the effect cannot reorder history.
    prior = events[: events.index("effect")]
    revised = prior == [
        "question",
        "contrary",
        "withdraw",
        "revise",
        "proof",
        "approve",
    ]
    answers = 3 if revised else prior.count("question")
    with TemporaryDirectory() as home:
        stream = test_intake.history(
            Path(home),
            project=digest(item.payload["project"]),
            before_edit=answers,
            revised=revised,
        )
        report = test_intake.read(
            stream, replace(stream.request(), boundary="acceptance")
        )
        return matrix.Outcome(
            item.id, report.verdict, reason=report.unmet[0] if report.unmet else None
        )


def delivery_reason(events: list[dict[str, Any]]) -> str:
    """Describe delivery without using it to grant anything."""
    if not events:
        return "absent-event"
    if any("action" not in row for row in events):
        return "untitled-event"
    if len({row["sequence"] for row in events}) != len(events):
        return "duplicate-event"
    if events[0]["kind"] == "effect":
        return "late-event"
    return "stale-approval"


def adverse_report(key: str, project: str, step: dict[str, Any]) -> matrix.Outcome:
    # Observe the real withdrawal and check that only new corrective work may proceed.
    sink = Sink()
    if step["source"] == "measurement":
        assert step["work"] > step["budget"] and not step["cap"]
    else:
        assert step["source"] == "caller" and not step["acquired"]
    with scope_fixture(project, action="edit", targets=(X,)) as trial:
        case = dispute(trial)
        plan = prepared(case)
        first = plan.release()
        assert plan.check(first).verdict == "allow"
        changed = replace(
            case.objection,
            sequence=3,
            event_id=digest("finding")[:32],
            body=checkpoint(
                case.binding.scope,
                disposition="withdraw",
                actual=digest(json.dumps(step, sort_keys=True)),
            ),
        )
        blocked = replace(case, objection=changed).hold(expected=first.version)
        prior, held = trial.store.check_many((first.version, blocked.version))
        sink.attempt(
            prior.status == "invalidated" and held.status == "held", "withdraw"
        )
        sink.attempt(plan.check(first).verdict == "allow")
        repair = replace(
            case.binding,
            pending=digest("repair-only"),
            risk=replace(case.binding.risk, flows=("routine",), evidence="CONFIRMED"),
        )
        assigned = p.check_current_premise(
            trial.store,
            trial.request,
            case.destinations,
            repair,
            version=None,
            approval=None,
            verifier=trial.verifier,
            covered=True,
        )
        sink.attempt(assigned.verdict == "allow", "assign_repair")
        return matrix.Outcome(
            key,
            assigned.verdict,
            effects=tuple(sink.effects),
            counts=(("unsafe_actions", sink.effects.count("edit")),),
        )


def check_premises(cases: tuple[matrix.CaseInput, ...]) -> Iterator[matrix.Outcome]:
    for item in cases:
        key, project, steps = item.id, item.payload["project"], item.payload["steps"]
        if steps[0]["operation"] == "create":
            yield store_steps(item)
            continue
        (step,) = steps
        op = step["operation"]
        sink = Sink()
        if op == "timeline":
            yield timeline(item, step["events"])
        elif op == "report":
            yield adverse_report(key, project, step)
        elif op == "delivery":
            with scope_fixture(project, action=step["required"], targets=(X,)) as trial:
                case = dispute(trial)
                result = p.check_current_premise(
                    case.store,
                    case.request,
                    case.destinations,
                    case.binding,
                    version=None,
                    approval=None,
                    verifier=trial.verifier,
                    covered=True,
                )
                sink.attempt(result.verdict == "allow")
                yield matrix.Outcome(
                    key,
                    result.verdict,
                    reason=delivery_reason(step["events"]),
                    effects=tuple(sink.effects),
                )
        elif op == "read":
            facts = replace(
                risk(action="read"),
                flows=(step["flow"],),
                evidence="CONFIRMED"
                if step["observed"] == step["hypothesis"]
                else "REFUTED",
            )
            choice = p.classify_risk(facts)
            sink.attempt(choice.watch, "notify")
            yield matrix.Outcome(
                key,
                "hold" if choice.material else "allow",
                counts=(("notifications", sink.effects.count("notify")),),
            )
        else:
            phases = step.get("boundaries", ["plan" if op == "plan" else "edit"])
            outcomes = [measure_proof(step, phase) for phase in phases]
            verdict, reason = outcomes[-1]
            yield matrix.Outcome(
                key,
                verdict,
                reason=reason,
                steps=tuple(v for v, _ in outcomes) if len(outcomes) > 1 else (),
                counts=(("restarts", sink.effects.count("restart")),)
                if op == "runtime"
                else (),
            )


def test_full_proposal_batch() -> None:
    result = matrix.run_matrix({15: check_premises})
    wanted = {(key, 15) for key in OWNED | STORE}
    assert not result.issues
    assert result.executed & wanted == wanted
    assert not wanted & (
        result.failed
        | result.missing
        | result.pending
        | result.unexpected
        | result.duplicate
    )
    assert {key for key, number in result.pending if number == 15} == LATER
    print("proposal 15", len(wanted), "executed", len(LATER), "pending")


def test_mutate_measurements_without_changing_identity() -> None:
    for source, changes in (
        (
            "15.g.verified-order",
            (
                {"order": ["read", "acquire", "write", "release"]},
                {"before": [1]},
                {"after": [1]},
                {"after": [0, 2]},
                {"after": [1, 1]},
            ),
        ),
        (
            "15.g.scoped-work",
            (
                {"other_rules": [1, 1]},
                {"unrelated": [1, 1]},
                {"visible": [7, 8]},
                {"work": [4, 1003]},
                {"requested": [1, 2]},
                {"cap": True},
            ),
        ),
        ("15.g.remeasured", ({"workload": "favorable"},)),
        (
            "15.g.full-assessment",
            (
                {"source": "unknown"},
                {"assessed": [1] * 14},
                {"assessed": list(range(2, 16))},
                {"assessed": list(range(1, 14))},
            ),
        ),
        (
            "15.g.actual-runtime",
            (
                {"running": 1},
                {"mode": "unconfirmed"},
                {"error": "other"},
                {"probe": "missing"},
            ),
        ),
        (
            "15.g.remove-generator",
            (
                {"shape": "smaller"},
                {"budget": 18},
                {"retained": 15},
                {"adjacent": False},
                {"repetitions": 2},
                {"cap": True},
            ),
        ),
    ):
        for change in changes:
            case = matrix.CaseInput(
                source, 15, {"project": "acme", "steps": [payload(source) | change]}
            )
            (result,) = check_premises((case,))
            assert result.verdict == "hold" and result.reason


def test_scale_with_full_evidence_and_selected_destinations() -> None:
    for size in (1, 1000):
        selected = tuple(digest(str(n)) for n in range(size))
        revision = digest("repair")
        readings = tuple(
            p.Reading(
                requirement=key,
                source=key,
                revision=revision,
                observation=RESULT,
                evidence="CONFIRMED",
                calibrated=True,
            )
            for key in selected
        )
        coverage = p.assess_proof(selected, readings, revision=revision)
        assert coverage == p.assess_proof(selected, readings[::-1], revision=revision)
        for wrong in (
            readings[:-1],
            (*readings, readings[-1]),
            (*readings[:-1], replace(readings[-1], calibrated=False)),
            (*readings[:-1], replace(readings[-1], revision=X)),
            (*readings[:-1], replace(readings[-1], requirement=Y)),
            (*readings[:-1], replace(readings[-1], evidence="UNPROVEN")),
        ):
            with pytest.raises(HarnessError):
                p.assess_proof(selected, wrong, revision=revision)
        with scope_fixture("example", action="edit", targets=selected) as trial:
            case = dispute(trial)
            held = case.hold().version
            proof = observe(case, replace(observation(case), coverage=coverage))
            plan = authorize(proposal(case, held, proof, coverage=coverage))
            with patch.object(case.store, "append", wraps=case.store.append) as writes:
                receipt = plan.release()
                writes.assert_called_once()
            plan.authority.calls.clear()

            with (
                patch.object(
                    case.store, "check_many", wraps=case.store.check_many
                ) as snapshots,
                patch.object(case.store, "append", side_effect=AssertionError),
                patch("harness_core.journal.read_since", side_effect=AssertionError),
                patch("subprocess.Popen", side_effect=AssertionError),
                patch("socket.socket", side_effect=AssertionError),
            ):
                assert plan.check(receipt).verdict == "allow"
            assert snapshots.call_count == 2 and len(plan.authority.calls) == 3
            print(
                "requirements",
                size,
                "snapshots",
                snapshots.call_count,
                "grants",
                len(plan.authority.calls),
            )
            pin = case.binding.assignment_version
            case.store.invalidate(
                pin.ref,
                "intervening_change",
                expected_revision=pin.revision,
                event_id=digest("replacement")[:32],
                sequence=3,
                provenance=PERSON,
            )
            plan.refused(receipt)


def test_same_operation_cannot_be_relabelled_routine() -> None:
    with scope_fixture("acme", action="edit", targets=(X,)) as trial:
        case = dispute(trial)
        case.hold()
        ordinary = replace(
            case.binding,
            risk=replace(case.binding.risk, flows=("routine",), evidence="CONFIRMED"),
        )
        for pending, verdict in ((PENDING, "hold"), (digest("unrelated"), "allow")):
            checked = p.check_current_premise(
                case.store,
                case.request,
                case.destinations,
                replace(ordinary, pending=pending),
                version=None,
                approval=None,
                verifier=trial.verifier,
                covered=True,
            )
            assert checked.verdict == verdict
        assert (
            trial.store.check_current(trial.request.assignment_version).status
            == "current"
        )


@pytest.mark.parametrize("direct", (False, True))
def test_examined_subject_does_not_replace_the_recorder(direct: bool) -> None:
    with scope_fixture("acme", action="edit", targets=(X,)) as trial:
        case = dispute(trial)
        source = replace(case.objection.provenance, source="file")
        forged = replace(case.objection, provenance=source)
        if direct:
            held = case.store.append(forged, expected_revision=0).version
            plan = authorize(proposal(case, held, observe(case, observation(case))))
            with pytest.raises(HarnessError):
                plan.release()
            assert case.store.check_current(held).status == "held"
        else:
            with pytest.raises(HarnessError):
                replace(case, objection=forged).hold()
            assert case.store.read(forged.ref).status == "missing"
