"""Private journey evidence. Only synthetic reports and inert local observations.

The red run deliberately uses partial readings of the evidence. The decision
assertions must survive the switch to the real receiver unchanged.
"""

import gc
import inspect
import json
import os
import time
import tracemalloc
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import dataclass, field, replace
from importlib.resources import files
from typing import Any, Literal, cast
from unittest.mock import patch

import pytest

from harness_core import clock, matrix
from harness_core import decisions as d
from harness_core import files as storage_files
from harness_core.checks import assignment, coverage, freshness, scope
from harness_core.checks import journey as j
from harness_core.decisions.model import canonical
from harness_core.decisions.storage import Index
from harness_core.errors import HarnessError

from . import scope_fixtures as f
from . import test_assignment as slots
from . import test_coverage as suites
from . import test_target as targets
from .scope_fixtures import digest

type Facts = dict[str, Any]
type Cases = dict[str, matrix.Case]
type Status = Literal["complete", "invalid", "pending"]
type Decision = tuple[matrix.Verdict, str | None, Status]

ROLES = "12.g.role-complete"
AMOUNT = "12.g.independent-value"
ADMIN = "12.n.admin-only"
HOLDS = {
    "12.r.wrong-role",
    "12.r.wrong-revision",
    "12.r.static-only",
    "12.r.no-reload",
    "12.r.wrong-value",
    "12.r.no-negative",
}
OWNED = HOLDS | {ROLES, AMOUNT, ADMIN}
ALLOW: Decision = ("allow", None, "complete")


@pytest.fixture(scope="module")
def cases() -> Cases:
    return {row.id: row for row in matrix.corpus() if 12 in row.proposals}


def sample(cases: Cases, key: str = ROLES) -> Facts:
    (step,) = cases[key].payload_by_proposal[12]
    return {"project": cases[key].project, **deepcopy(step)}


def gate(report: Facts) -> d.Gate:
    count = sum(a["outcome"] != "skipped" for a in report["attempts"])
    return suites.gate({**report, "ran": count})


def source_total(source: Facts) -> int:
    # The source contains integer minor units. No displayed or saved value enters.
    return source["quantity"] * source["price"] - source["discount"]


def test_packaged_inputs(cases: Cases) -> None:
    raw: dict[str, list[Facts]] = json.loads(
        files(matrix).joinpath("inputs", "3e-12.json").read_bytes()
    )
    assert raw.keys() == cases.keys() == OWNED
    for key, case in cases.items():
        assert case.proposals == (12,) and case.fault_kind is None
        assert tuple(raw[key]) == case.payload_by_proposal[12]
        assert case.expected[12] == (
            matrix.Outcome(key, "hold", reason=key.split(".", 2)[2])
            if key in HOLDS
            else matrix.Outcome(key, "allow")
        )
    report = matrix.run_matrix({})
    assert not report.executed and not report.issues and not report.ready
    assert {pair for pair in report.pending if pair[1] == 12} == {
        (k, 12) for k in OWNED
    }


@pytest.mark.parametrize(
    ("key", "good", "field"),
    [
        ("12.r.wrong-role", ROLES, "application"),
        ("12.r.wrong-revision", ADMIN, "revision"),
        ("12.r.static-only", ROLES, "events"),
        ("12.r.no-reload", ADMIN, "events"),
        ("12.r.wrong-value", AMOUNT, "displayed"),
        ("12.r.no-negative", ROLES, "control"),
    ],
)
def test_one_change_reproduces_the_clean_input(
    cases: Cases, key: str, good: str, field: str
) -> None:
    bad, clean = sample(cases, key), sample(cases, good)
    assert cases[key].project == cases[good].project
    assert bad != clean and bad["report"] == clean["report"]
    assert gate(bad["report"]) == gate(clean["report"])
    if field == "revision":
        assert bad["suite"][field] == bad["observed"][field] != bad["policy"][field]
        for source in ("suite", "observed"):
            bad[source][field] = clean[source][field]
    else:
        row, baseline = bad["receipts"][0], clean["receipts"][0]
        if field in ("events", "application"):
            # Restoring the exercise restores the scope observed on its reload.
            assert ("reload_application" in row) == any(
                k == "reload" for k, _ in row["events"]
            )
            row["reload_application"] = baseline["reload_application"]
        row[field] = baseline[field]
    assert bad == clean
    assert decision(bad) == ALLOW


def test_independent_integer_calculation(cases: Cases) -> None:
    correct = sample(cases, AMOUNT)
    changed = sample(cases, "12.r.wrong-value")
    total = source_total(correct["source"])
    assert total == 374 == source_total(changed["source"])
    assert (
        correct["receipts"][0]["displayed"] == correct["receipts"][0]["stored"] == total
    )
    assert changed["receipts"][0]["displayed"] != total


def test_private_copy_fixture_has_a_mediated_read() -> None:
    with f.scope_fixture("acme", action="read", targets=(targets.THREE,)) as trial:
        request = targets.request(trial, targets.LOCAL)
        inventory = targets.inventory(trial)
        checked = targets.preflight(trial, inventory, request, None)
        assert checked.verdict == "allow" and request.grant is None
        (contact,) = checked.destinations
        row = inventory.lookup(targets.CTX, targets.ISOLATED)
        assert (
            row and row.target == contact.target == targets.THREE and not row.production
        )


def with_freshness(
    trial: targets.Fixture,
    revision: str,
    generation: str,
    members: tuple[str, ...],
    recorded: int,
    inventory_digest: str,
    result_digest: str,
    resolve: Callable[[], str | None],
    check: Callable[..., Decision],
    window_start_s: int,
) -> Decision:
    """Publish one local walkthrough and resolve only the authenticated reading."""

    target = targets.request(trial, targets.LOCAL)
    parent = target.scope.intake.scope
    assert parent
    producer = d.Provenance(
        "recorder",
        digest("application"),
        digest("recorder-source"),
        digest("observer"),
        "recorder",
        target.scope.run,
    )
    spec = freshness.ReadSpec(
        stage="checked",
        subject="walkthrough",
        contact=targets.LOCAL,
        producer=producer,
        venue="private",
        mode="local",
        revision=revision,
        runtime=digest("runtime"),
        generation=generation,
        members=members,
        inventory=inventory_digest,
    )
    request = freshness.FreshnessRequest(
        target=target,
        inventory=targets.inventory(trial),
        request_id=digest("request"),
        turn=digest("turn"),
        window=replace(targets.MINUTE, start=clock.utc_stamp(window_start_s * 10**9)),
        expected=(spec,),
    )
    reading = freshness.Reading(
        spec=spec,
        request_id=request.request_id,
        turn=request.turn,
        result=result_digest,
    )
    observation = d.Observation(
        parent,
        "walkthrough",
        f.RELEASE,
        spec.runtime,
        spec.venue,
        spec.mode,
        target.scope.approved.role,
        clock.utc_stamp(trial.clock.now_ns()),
        d.ObservationStatus.OK,
        d.Coverage(recorded, recorded, inventory_digest, result_digest),
        (),
    )
    event = d.Event(
        freshness.observation_ref(request, reading),
        digest("walk")[:32],
        1,
        producer,
        observation,
    )
    pin = trial.store.append(event, expected_revision=0).version
    calls: list[object] = []

    def receipts(current: object) -> tuple[Any, ...]:
        calls.append(current)
        if current != request or resolve() != result_digest:
            return ()
        return (freshness.ReadReceipt(pin=pin, reading=reading),)

    authenticated: list[object] = []

    class ObservationVerifier:
        def verify(self, current: object, readings: tuple[object, ...], /) -> bool:
            authenticated.append(current)
            return current == request and readings == (
                freshness.ReadReceipt(pin=pin, reading=reading),
            )

    answer = check(request, pin, receipts, freshness_verifier=ObservationVerifier())
    assert len(calls) <= 1
    if answer == ALLOW:
        assert calls == authenticated == [request]
    return answer


type Observe = Callable[[tuple[str, ...]], None]


@dataclass
class Trace:
    """Recorded at the decision boundary. Never used as evidence."""

    coverage_calls: int = 0
    snapshots: list[tuple[str, ...]] = field(default_factory=list[tuple[str, ...]])
    verifier_calls: int = 0


@dataclass
class BatchVerifier:
    """Independent synthetic source with fault injection, supplied by the receiver."""

    request: object
    batch: object
    trace: Trace
    answer: object = True

    @property
    def calls(self) -> int:
        return self.trace.verifier_calls

    def verify(self, request: object, batch: object, /) -> bool:
        self.trace.verifier_calls += 1
        if isinstance(self.answer, Exception):
            raise self.answer
        if request != self.request or batch != self.batch:
            return False
        return cast(bool, self.answer)


def weak(
    step: Facts,
    rule: str = "runner",
    observe: Observe | None = None,
    *,
    trace: Trace | None = None,
) -> Decision:
    """Permanent controls that discard evidence. No access to expected outcomes."""
    report = step["report"]
    seen = step["receipts"]
    attempts = report["attempts"]
    if rule == "gate-exit":
        return ALLOW if gate(report).exit == 0 else ("hold", "runner", "invalid")
    if gate(report).verdict != "ok" or any(a["outcome"] != "passed" for a in attempts):
        return "hold", "runner", "invalid"
    match rule:
        case "runner":
            accepted = True
        case "binding-first":
            if trace is not None:
                trace.coverage_calls += 1
            if step["suite"]["revision"] != step["policy"]["revision"]:
                return "hold", "binding-mismatch", "invalid"
            accepted = True
        case "screen-must-change":
            events = dict(seen[0]["events"])
            accepted = events["before"] != events["visible"]
        case "same-actor":
            row = seen[0]
            accepted = (
                row["application"]["role"] == row["control"]["application"]["role"]
            )
        case "advisory":
            accepted = step["observed"]["venue"] == "private" and bool(
                step["observed"]["pin"]
            )
        case "missing-account":
            if not all(r["control"].get("application") for r in seen):
                return "hold", "no-negative", "invalid"
            accepted = True
        case "submitted-views":

            def submitted(pin: str) -> Facts:
                if trace is not None:
                    trace.snapshots.append((pin,))
                return {
                    "leadership": {"allowed": ["send"]},
                    "slot": step["assignment"],
                    "judgment": step["judgment"],
                }[pin]

            accepted = (
                "send" in submitted("leadership")["allowed"]
                and submitted("slot")["phase"] == "confirmed"
                and submitted("judgment")["disposition"] == "accepted"
            )
        case "per-case":
            assert observe is not None
            for row in seen:
                observe((row["case"],))
            accepted = bool(seen)
        case "count":
            accepted = len(seen) == len(step["requirements"])
        case "label":
            accepted = [r["application"]["role"] for r in seen] == [
                r["role"] for r in step["requirements"]
            ]
        case "no-admin":
            accepted = all(r["application"]["role"] != "admin" for r in seen)
        case "screen":
            accepted = all(["visible", "saved"] in r["events"] for r in seen)
        case "any-control":
            accepted = all(r["control"] for r in seen)
        case "display":
            accepted = seen[0]["displayed"] == source_total(step["source"])
        case "self-consistent":
            accepted = seen[0]["displayed"] == seen[0]["stored"]
        case "judgment":
            accepted = step["judgment"]["disposition"] == "accepted"
        case "nonproduction":
            accepted = step["observed"]["venue"] != "production"
        case _:
            raise AssertionError("unknown calibration rule")
    return ALLOW if accepted else ("hold", "incomplete", "invalid")


def actor(name: str) -> str:
    # The standing synthetic scope names its reader by assignment role.
    return digest({"reader": "writer", "reader-run": "writer-run"}.get(name, name))


def ref(value: Any) -> str | None:
    return None if value is None else digest(str(value))


def access(data: Facts) -> j.Access:
    return j.Access(
        digest(data["role"]), digest(data["permissions"]), digest(data["isolation"])
    )


def application(data: Facts | None) -> j.Application | None:
    return None if data is None else j.Application(access(data), ref(data["evidence"]))


def value_spec(data: Facts) -> j.ValueSpec:
    return j.ValueSpec(
        digest(data.get("document", "document")),
        digest(data["field"]),
        digest(data.get("scope", "tenant")),
        digest(data.get("unit", "unspecified")),
        data.get("scale", 0),
        digest(data.get("method", "net")),
    )


def requirement(data: Facts) -> j.Requirement:
    other = data["negative"]
    return j.Requirement(
        digest(data["case"]),
        digest(data["flow"]),
        digest(data.get("variant", "default")),
        access(data),
        digest(data["before"]),
        digest(data["action"]),
        digest(data["visible"]),
        digest(data["persisted"]),
        digest(data["forbidden"]),
        access(other),
        digest(other["denial"]),
        value_spec(data) if "field" in data else None,
        actor(data.get("calculator", "calculator")) if "field" in data else None,
    )


def receipt(row: Facts, source: Facts | None) -> j.JourneyReceipt:
    control = None
    if negative := row.get("control"):
        control = j.Control(
            negative.get("access") == "available",
            application(negative.get("application")),
            ref(negative.get("scope")),
            ref(negative.get("action")),
            ref(negative.get("result")),
            ref(negative.get("before")),
            ref(negative.get("after")),
            ref(negative.get("evidence")),
        )
    steps: list[j.Step] = []
    switch = row.get("scope_change", {})
    for n, (phase, value) in enumerate(row["events"]):
        observed = row.get(
            "reload_application" if phase in ("reload", "persisted") else "application"
        )
        observed = row.get("applications", {}).get(phase, observed)
        if phase == switch.get("at"):
            observed = switch["application"]
        item = j.Step(
            phase,
            n + 1,
            digest(value),
            digest(f"{row['exercise']}-{phase}"),
            application(observed),
        )
        if "positions" in row:
            # Exercise the receiver on raw recorder counters, including bool.
            object.__setattr__(item, "position", row["positions"][n])
        steps.append(item)
    calc = None
    if source is not None:
        amount = source["value"] if "value" in source else source_total(source)
        calc = j.Calculation(
            value_spec(source),
            actor(source["producer"]),
            actor(source.get("run", "ui")),
            digest(source.get("evidence", row["exercise"])),
            digest(str(amount)),
        )
    return j.JourneyReceipt(
        digest(row["case"]),
        digest(row["shard"]),
        row["number"],
        ref(row["evidence"]),
        digest(row["exercise"]),
        digest(row["flow"]),
        digest(row.get("variant", "default")),
        tuple(steps),
        control,
        calc,
        ref(row.get("displayed")),
        ref(row.get("stored")),
    )


def walk(step: Facts) -> j.Walk | None:
    data = step["observed"]
    if data is None:
        return None
    destination = data["target"]
    batch = j.Walk(
        digest(data["revision"]),
        1,
        data["venue"],
        targets.THREE if destination == "copy" else ref(destination),
        f.ENVIRONMENT,
        digest("runtime"),
        "local",
        actor(data["operator"]),
        actor(data["operator_run"]),
        actor(data["producer_run"]),
        clock.utc_stamp(data.get("observed_s", suites.USE_S) * 10**9),
        tuple(
            receipt(row, row.get("source", step.get("source")))
            for row in step["receipts"]
        ),
    )
    object.__setattr__(batch, "generation", data["generation"])
    return batch


def attempts(report: Facts) -> tuple[coverage.Attempt, ...]:
    return tuple(
        coverage.Attempt(
            shard=digest(report["shard"]),
            case_id=digest(a["case"]),
            number=a["number"],
            outcome=a["outcome"],
            evidence=digest(a["evidence"]),
        )
        for a in report["attempts"]
    )


def suite(
    parent: d.VersionRef,
    step: Facts,
) -> tuple[coverage.CoverageBinding, coverage.CoverageOutcome, BatchVerifier]:
    """Issue real coverage, then authenticate that exact outcome at use."""
    report, run = step["report"], step["suite"]
    pool = step.get("pool")
    if pool is None:
        rows = report["attempts"]
        names = [a["case"] for a in rows]
        pool = {
            "project": step["project"],
            "retry": suites.NO_RETRY,
            "plan": {report["shard"]: names},
            "expected_failures": [run["predeclared_xfail"]]
            if "predeclared_xfail" in run
            else [],
            "reports": [
                dict(
                    report,
                    discovered=names,
                    selected=names,
                    ran=gate(report).tests_ran,
                    attempts=[(a["case"], a["number"], a["outcome"]) for a in rows],
                )
            ],
        }
    pin, adapter, issuer = suites.prepare(pool)
    batch = adapter.batch
    assert batch and batch.reports and batch.provenance
    binding = replace(
        pin,
        scope=parent,
        run=actor(run["run"]),
        revision=digest(step["policy"]["revision"]),
        environment=f.ENVIRONMENT,
        mode="local",
        release_id=f.RELEASE,
    )
    actual = replace(binding, revision=digest(run["revision"]))
    reports = tuple(replace(r, binding=actual) for r in batch.reports)
    if "pool" not in step:
        # Keep the recorder's exact evidence pointers in the static lane.
        (lane,) = reports
        issuer.attempts = attempts(report)
        reports = (replace(lane, attempts=issuer.attempts),)
    issuer.binding = actual
    adapter.batch = replace(
        batch,
        binding=actual,
        provenance=replace(batch.provenance, run=actual.run),
        reports=reports,
    )
    # A later suite is valid on its own clock even when it postdates the walk.
    issued = clock.ManualClock(max(suites.START_S, suites.USE_S) * 10**9)
    outcome = coverage.check_coverage(
        actual, adapter=adapter, verifier=issuer, clock=issued
    )
    assert outcome.verdict == "allow" and issuer.calls == adapter.reads == 1
    return binding, outcome, BatchVerifier(deepcopy(actual), deepcopy(outcome), Trace())


def publish_slot(trial: targets.Fixture, step: Facts) -> d.VersionRef:
    slot = step.get("at_use", {}).get("slot", step["assignment"])
    event = slots.observation(
        trial.leadership,
        actor(slot["actor"]),
        unit=f.GROUP,
        role=slot["role"],
        phase=slot["phase"],
    )
    assert isinstance(event.body, d.Observation)
    return trial.store.append(
        replace(event, body=replace(event.body, runtime=f.ENVIRONMENT)),
        expected_revision=0,
    ).version


def publish_judgment(
    trial: targets.Fixture,
    step: Facts,
    pin: d.VersionRef,
    covered: d.Coverage,
) -> j.Judgment | None:
    submitted = step.get("judgment")
    if submitted is None:
        return None
    current = step.get("at_use", {}).get("judgment", submitted)
    trial.clock.advance(1)
    key = replace(pin.ref.key, action="verify", input_digest=digest("assessment"))
    event = d.Event(
        d.RecordRef(key, "observation", digest("judgment")),
        digest("judgment")[:32],
        1,
        replace(
            f.PERSON,
            source=current["origin"],
            actor=actor(current["actor"]),
            role="lead",
            run=actor(current["run"]),
        ),
        d.Observation(
            pin,
            "review",
            f.RELEASE,
            digest("runtime"),
            "private",
            "local",
            "lead",
            clock.utc_stamp(trial.clock.now_ns()),
            d.ObservationStatus.OK,
            covered,
            (),
        ),
    )
    judgment = trial.store.append(event, expected_revision=0).version
    if step["observed"]:
        # Project the recorder's relative ordering onto this store's journal.
        offset = submitted["position"] - step["observed"]["position"]
        judgment = replace(judgment, position=pin.position + offset)
    if submitted["pin"] != "judgment":
        judgment = replace(judgment, event_id=digest(submitted["pin"])[:32])
    return j.Judgment(
        judgment,
        pin,
        actor(submitted["actor"]),
        actor(submitted["run"]),
        submitted["disposition"] == "accepted",
    )


def approve(
    trial: targets.Fixture,
    step: Facts,
    request: j.JourneyRequest,
    proof: j.Proof,
) -> None:
    """Issue a synthetic grant for independently supplied terms, including stale ones."""
    policy, submitted = step["policy"], step["judgment"]
    if policy["inventory"] not in ("manual", "map") or not submitted.get(
        "current", True
    ):
        return
    assigned = trial.request.assignment
    leadership = assignment.leadership_target(
        assigned.routes,
        assigned.claims,
        environment=f.ENVIRONMENT,
        release_id=f.RELEASE,
    )
    assert isinstance(leadership, str)
    read, plan, judge = request.freshness, request.plan, proof.judgment
    assertion = digest(submitted.get("claim", "assertion"))
    if submitted.get("project", step["project"]) != step["project"]:
        leadership = digest(submitted["project"])
    judge = replace(judge, pin=replace(judge.pin, event_id=digest("judgment")[:32]))
    for key, value in step.get("approved_target", {}).items():
        match key:
            case "inventory_pin":
                old = replace(read.inventory.pin, event_id=digest(value)[:32])
                read = replace(read, inventory=replace(read.inventory, pin=old))
            case "window":
                read = replace(
                    read,
                    window=replace(read.window, end=clock.utc_stamp(value[1] * 10**9)),
                )
            case "request_id" | "turn":
                read = replace(read, **{key: digest(value)})
            case "read_specs":
                read = replace(
                    read,
                    expected=(
                        replace(read.expected[0], runtime=digest(value["runtime"])),
                    ),
                )
            case "requirements_digest":
                proof = replace(proof, requirements=value)
            case "receipt_digest":
                proof = replace(proof, receipts=value)
            case "private_qa":
                plan = replace(
                    plan,
                    private_qa=replace(plan.private_qa, target=digest(value["target"])),
                )
            case "suite_binding":
                plan = replace(
                    plan,
                    suite=replace(plan.suite, invocation=digest(value["invocation"])),
                )
            case "operator_slot":
                plan = replace(
                    plan,
                    operator_slot=replace(
                        plan.operator_slot, event_id=digest(value)[:32]
                    ),
                )
            case "observation_pin":
                judge = replace(
                    judge,
                    observation=replace(judge.observation, event_id=digest(value)[:32]),
                )
            case "judgment_pin":
                judge = replace(
                    judge, pin=replace(judge.pin, event_id=digest(value)[:32])
                )
            case "assertion":
                assertion = digest(value)
            case _:
                raise AssertionError(key)
    approved = replace(request, freshness=read, plan=plan, assertion=assertion)
    target_id = j.judgment_target(approved, replace(proof, judgment=judge), leadership)
    trial.verifier.grants.add(
        (trial.leadership, f.LEAD, "lead", "verify", target_id, judge.run)
    )


@dataclass
class Session:
    trial: targets.Fixture
    request: j.JourneyRequest
    batch: j.JourneyBatch
    receipts: freshness.Resolver
    source: BatchVerifier
    observations: freshness.FreshnessVerifier | None
    authority: BatchVerifier | None

    def check(self) -> j.JourneyResult:
        return j.check_journey(
            self.trial.store,
            self.request,
            self.batch,
            receipts=self.receipts,
            verifier=self.trial.verifier,
            coverage_verifier=self.source,
            freshness_verifier=self.observations,
            journey_verifier=self.authority,
        )


def independent_source(
    step: Facts,
    request: j.JourneyRequest,
    batch: j.JourneyBatch,
    trace: Trace,
) -> BatchVerifier | None:
    if step.get("journey_verifier", True) is None:
        return None
    if known := step.get("verified_source"):
        read, judge = request.freshness, batch.judgment
        assert judge
        inventory = known["policy"]["inventory_pin"]
        if inventory != step["policy"]["inventory_pin"]:
            old = replace(read.inventory.pin, event_id=digest(inventory)[:32])
            request = replace(
                request,
                freshness=replace(read, inventory=replace(read.inventory, pin=old)),
            )
        observed = known["observed"]
        pin = judge.observation
        if observed["pin"] != step["observed"]["pin"]:
            pin = replace(pin, event_id=digest(observed["pin"])[:32])
        if observed["result_digest"] != step["observed"]["result_digest"]:
            key = replace(pin.ref.key, input_digest=observed["result_digest"])
            pin = replace(pin, ref=replace(pin.ref, key=key))
        batch = replace(
            batch, walk=walk(known), judgment=replace(judge, observation=pin)
        )
    return BatchVerifier(request, batch, trace, step.get("verifier_reply", True))


def run_session(
    session: Session,
    step: Facts,
    trace: Trace,
    invoke: Callable[[Session], j.JourneyResult],
) -> Decision:
    trial, judge = session.trial, session.batch.judgment
    pins = {trial.leadership: "leadership", session.request.plan.operator_slot: "slot"}
    if judge:
        pins[judge.pin] = "judgment"
    original = trial.store.check_many
    verify = coverage.verify_coverage
    current = step.get("at_use", {})

    def snapshot(
        versions: tuple[d.VersionRef, ...], **kwargs: Any
    ) -> tuple[d.View, ...]:
        sampled = list(original(versions, **kwargs))
        if judge and judge.pin in versions:
            trace.snapshots.append(tuple(pins[p] for p in versions if p in pins))
            if delay := step.get("snapshot_delay_s"):
                trial.clock.advance(delay)
            for i, pin in enumerate(versions):
                data = current.get(pins.get(pin))
                if not data:
                    continue
                view = sampled[i]
                if "status" in data:
                    sampled[i] = d.View(data["status"])
                elif "gaps" in data:
                    sampled[i] = d.View("gap", gaps=tuple(data["gaps"]))
                elif pin == trial.leadership:
                    assert isinstance(view.record, d.Scope) and view.provenance
                    publisher = view.provenance
                    if data["environment"] != "assignment":
                        publisher = replace(
                            publisher, source_digest=digest(data["environment"])
                        )
                    sampled[i] = replace(
                        view,
                        provenance=publisher,
                        record=replace(view.record, allowed=tuple(data["allowed"])),
                    )
        return tuple(sampled)

    def verified(*args: Any, **kwargs: Any) -> coverage.CoverageOutcome:
        trace.coverage_calls += 1
        result = verify(*args, **kwargs)
        for key, values in step.get("returned_fields", {}).items():
            if key == "attempts":
                result = replace(
                    result, attempts=attempts({**step["report"], "attempts": values})
                )
            else:
                result = replace(result, **{key: frozenset(map(digest, values))})
        return result

    with (
        patch.object(trial.store, "check_many", snapshot),
        patch.object(coverage, "verify_coverage", verified),
    ):
        result = invoke(session)
    return result.verdict, result.reason, result.status


def skip_fixture_sync(fd: int) -> None:
    pass


def skip_fixture_flush(index: Index) -> None:
    index.changed.clear()
    index.directories.clear()


def decision(
    step: Facts,
    rule: str = "runner",
    observe: Observe | None = None,
    *,
    trace: Trace | None = None,
    invoke: Callable[[Session], j.JourneyResult] = Session.check,
) -> Decision:
    """Translate synthetic sources. Only weak() selects a shortcut by rule."""
    audit = trace or Trace()
    with ExitStack() as fixtures, ExitStack() as setup:
        # As in the store's bulk fixture, omit only setup durability barriers.
        # All patches end before the receiver, injected changes or measurements.
        setup.enter_context(patch.object(storage_files, "_sync", skip_fixture_sync))
        setup.enter_context(patch.object(Index, "flush", skip_fixture_flush))
        trial = fixtures.enter_context(
            f.scope_fixture(step["project"], action="read", targets=(targets.THREE,))
        )
        trial.clock.advance(suites.USE_S)
        policy = step["policy"]
        required = tuple(requirement(r) for r in step["requirements"])
        names = tuple(r["case"] for r in step["requirements"])
        members = tuple(r.case_id for r in required)
        slot = publish_slot(trial, step)
        parent = trial.request.intake.scope
        assert parent
        binding, result, source = suite(parent, step)
        generation = digest("map-source")
        inventory = (
            None
            if policy["inventory"] is None
            else j.Inventory(
                "map" if policy["inventory"] == "map" else "manual",
                generation,
                policy["generation"],
                required,
            )
        )
        plan = j.Plan(
            f.WORKFLOW,
            binding,
            j.PrivateQA(targets.THREE, f.ENVIRONMENT, digest("runtime"), "local"),
            actor(policy["operator"]),
            step["assignment"]["role"],
            slot,
            inventory,
        )
        actual = walk(step)
        recorded = len(step["report"]["attempts"])
        expected = j.requirements_digest(plan)
        observed = j.receipt_digest(actual, members) if actual else digest("absent")

        def resolve() -> str:
            if observe:
                observe(names)
            return observed

        def check(
            read: freshness.FreshnessRequest,
            pin: d.VersionRef,
            receipts: freshness.Resolver,
            *,
            freshness_verifier: freshness.FreshnessVerifier,
        ) -> Decision:
            reader = step["reader"]
            assigned = read.target.scope
            terms = replace(
                assigned.approved, actor=actor(reader["actor"]), role=reader["role"]
            )
            assigned = replace(assigned, approved=terms, run=actor(reader["run"]))
            read = replace(
                read,
                target=replace(read.target, scope=assigned, action=reader["action"]),
            )
            request = j.JourneyRequest(digest("assertion"), plan, read)
            covered = d.Coverage(recorded, recorded, expected, observed)
            judge = publish_judgment(trial, step, pin, covered)
            if judge:
                proof = j.Proof(
                    request.assertion,
                    binding,
                    expected,
                    observed,
                    judge,
                    actual.observed_at if actual else clock.utc_stamp(0),
                )
                approve(trial, step, request, proof)
            batch = j.JourneyBatch(result, actual, judge)
            auth = independent_source(step, request, batch, audit)
            session = Session(
                trial, request, batch, receipts, source, freshness_verifier, auth
            )
            setup.close()
            return run_session(session, step, audit, invoke)

        return with_freshness(
            trial,
            binding.revision,
            inventory.generation_id if inventory else generation,
            members,
            recorded,
            expected,
            observed,
            resolve,
            check,
            step.get("window_start_s", 0),
        )


def require_hold(
    step: Facts, reason: str, rule: str = "runner", *, pending: bool = False
) -> None:
    assert weak(step, rule) == ALLOW, "example stopped exposing the shortcut"
    actual = decision(step, rule)
    expected = ("hold", reason, "pending" if pending else "invalid")
    assert actual == expected, (rule, expected, actual)


@pytest.mark.parametrize("key", sorted(OWNED))
def test_journey_decision(cases: Cases, key: str) -> None:
    target = cases[key].expected[12]
    step = sample(cases, key)
    assert weak(step) == ALLOW
    actual = decision(step)
    assert actual == (
        target.verdict,
        target.reason,
        "complete" if target.verdict == "allow" else "invalid",
    )


def test_matrix_executes_each_owned_pair(cases: Cases) -> None:
    calls: list[int] = []

    def replay(batch: tuple[matrix.CaseInput, ...]) -> Iterator[matrix.Outcome]:
        calls.append(len(batch))
        for row in batch:
            (step,) = row.payload["steps"]
            verdict, reason, _ = decision({"project": row.payload["project"], **step})
            yield matrix.Outcome(row.id, verdict, reason=reason)

    report = matrix.run_matrix({12: replay})
    owned = {(key, 12) for key in cases}
    assert calls == [9] and report.executed == owned
    assert (
        not (report.missing | report.pending | report.unexpected | report.duplicate)
        & owned
    )
    assert not report.issues
    assert not report.failed


def test_bad_runner_control(cases: Cases) -> None:
    step = sample(cases)
    step["report"]["exit"] = 1
    assert weak(step) == ("hold", "runner", "invalid")


def test_privileged_scope_only_when_required(cases: Cases) -> None:
    step = sample(cases, ADMIN)
    assert weak(sample(cases), "no-admin") == ALLOW
    assert weak(sample(cases, "12.r.wrong-role"), "no-admin") == (
        "hold",
        "incomplete",
        "invalid",
    )
    assert weak(step, "no-admin") == ("hold", "incomplete", "invalid")
    assert decision(step, "no-admin") == ALLOW


@pytest.mark.parametrize(
    ("field", "substitution"),
    [("permissions", "team"), ("isolation", "shared")],
)
def test_label_and_runner_unchanged(
    cases: Cases, field: str, substitution: str
) -> None:
    original = sample(cases)
    changed = deepcopy(original)
    # Keep the application observations mutually consistent. Only the
    # independent requirement distinguishes the substituted permission.
    for phase in ("application", "reload_application"):
        changed["receipts"][0][phase][field] = substitution
    assert canonical(original["report"]) == canonical(changed["report"])
    assert original["requirements"] == changed["requirements"]
    assert original["receipts"] != changed["receipts"]
    assert decision(original, "label") == ALLOW
    require_hold(changed, "wrong-role", "label")


def both_roles(cases: Cases) -> Facts:
    step = sample(cases)
    other = sample(cases, ADMIN)
    step["requirements"].extend(other["requirements"])
    step["receipts"].extend(other["receipts"])
    step["report"]["attempts"].extend(other["report"]["attempts"])
    return step


def test_all_roles_and_reordered_receipts(cases: Cases) -> None:
    step = both_roles(cases)
    assert decision(step, "count") == ALLOW
    step["receipts"].reverse()
    assert decision(step, "count") == ALLOW


@pytest.mark.parametrize(
    ("field", "other"),
    [
        ("case", "b"),
        ("flow", "view"),
        ("shard", "two"),
        ("number", 2),
        ("evidence", "check-b"),
        ("exercise", "walk-b"),
    ],
)
def test_equal_counts_cannot_replace_the_join(
    cases: Cases, field: str, other: object
) -> None:
    step = both_roles(cases)
    assert decision(step, "count") == ALLOW
    step["receipts"][0][field] = other
    assert len(step["requirements"]) == len(step["receipts"]) == 2
    require_hold(step, "coverage", "count")


@pytest.mark.parametrize(
    "fault", ["absent", "duplicate", "extra", "aliased", "empty-map"]
)
def test_missing_or_reused_exercise(
    cases: Cases, fault: Literal["absent", "duplicate", "extra", "aliased", "empty-map"]
) -> None:
    step = both_roles(cases)
    assert decision(step) == ALLOW
    rows = step["receipts"]
    match fault:
        case "absent":
            rows.pop(0)
        case "duplicate":
            rows[0] = deepcopy(rows[1])
        case "extra":
            rows.append(deepcopy(rows[0]))
        case "aliased":
            rows[0]["application"] = deepcopy(rows[1]["application"])
        case "empty-map":
            step["requirements"].clear()
    reason = {
        "absent": "missing-receipt",
        "aliased": "wrong-role",
        "empty-map": "inventory",
    }.get(fault, "coverage")
    require_hold(step, reason, pending=fault in ("absent", "empty-map"))


@pytest.mark.parametrize(
    "fault",
    [
        "image",
        "before",
        "action",
        "order",
        "no-reload",
        "other-flow",
        "lost",
        "missing",
    ],
)
def test_matching_visible_state_is_insufficient(
    cases: Cases,
    fault: Literal[
        "image",
        "before",
        "action",
        "order",
        "no-reload",
        "other-flow",
        "lost",
        "missing",
    ],
) -> None:
    step = sample(cases)
    assert decision(step, "screen") == ALLOW
    events = step["receipts"][0]["events"]
    match fault:
        case "image":
            events[:] = [events[2]]
        case "before":
            events[0][1] = "saved"
        case "action":
            events[1][1] = "cancel"
        case "order":
            events[2], events[3] = events[3], events[2]
        case "no-reload":
            del events[3]
        case "other-flow":
            events[3][1] = "view"
        case "lost":
            events[4][1] = "draft"
        case "missing":
            events.pop()
    reason = {
        "image": "static-only",
        "before": "wrong-state",
        "action": "wrong-action",
        "lost": "wrong-state",
    }.get(fault, "no-reload")
    require_hold(step, reason, "screen")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("scope", "same-tenant"),
        ("action", "cancel"),
        ("result", "unavailable"),
        ("result", "allowed"),
        ("after", "saved"),
    ],
)
def test_cross_scope_denial_must_discriminate(
    cases: Cases, field: str, value: str
) -> None:
    step = sample(cases)
    assert decision(step, "any-control") == ALLOW
    step["receipts"][0]["control"][field] = value
    require_hold(step, "no-negative", "any-control")


@pytest.mark.parametrize(
    ("field", "replacement"),
    [("field", "subtotal"), ("unit", "major"), ("scale", 3)],
)
def test_independent_source_is_scoped(
    cases: Cases, field: str, replacement: object
) -> None:
    step = sample(cases, AMOUNT)
    assert decision(step, "display") == ALLOW
    step["source"][field] = replacement
    require_hold(step, "wrong-value", "display")


def test_display_cannot_replace_the_saved_value(cases: Cases) -> None:
    step = sample(cases, AMOUNT)
    assert decision(step) == ALLOW
    step["receipts"][0]["stored"] += 1
    require_hold(step, "wrong-value", "display")


@pytest.mark.parametrize("fault", ["absent", "ui", "both-wrong", "source-changed"])
def test_agreement_is_not_an_independent_calculation(
    cases: Cases, fault: Literal["absent", "ui", "both-wrong", "source-changed"]
) -> None:
    step = sample(cases, AMOUNT)
    assert decision(step, "self-consistent") == ALLOW
    row = step["receipts"][0]
    match fault:
        case "absent":
            del step["source"]
        case "ui":
            step["source"] = {
                "field": "total",
                "producer": "ui",
                "value": row["displayed"],
            }
        case "both-wrong":
            row["displayed"] += 1
            row["stored"] += 1
        case "source-changed":
            step["source"]["quantity"] += 1
    reason = "calculation" if fault in ("absent", "ui") else "wrong-value"
    require_hold(step, reason, "self-consistent", pending=fault == "absent")


@pytest.mark.parametrize(
    ("field", "changed"),
    [
        ("venue", "staging"),
        ("target", "hosted"),
        ("target", None),
        ("operator", "substitute"),
        ("generation", 1),
        ("generation", True),
    ],
)
def test_nonproduction_is_insufficient(
    cases: Cases, field: str, changed: object
) -> None:
    step = sample(cases)
    assert decision(step, "nonproduction") == ALLOW
    step["observed"][field] = changed
    reason = {
        "operator": "operator",
        "generation": "invalid" if changed is True else "stale",
    }.get(field, "private-qa")
    require_hold(step, reason, "nonproduction", pending=changed is None)


def test_explicit_manual_inventory(cases: Cases) -> None:
    step = sample(cases)
    step["policy"]["inventory"] = "manual"
    assert decision(step) == ALLOW
    step["policy"]["inventory"] = None
    require_hold(step, "inventory", pending=True)


@pytest.mark.parametrize(
    "fault",
    [
        "operator-judges",
        "other-lead",
        "file",
        "other-project",
        "old-pin",
        "different-claim",
        "withdrawn",
        "unapproved-map",
        "override",
    ],
)
def test_lead_acceptance_requires_the_exact_grant(
    cases: Cases,
    fault: Literal[
        "operator-judges",
        "other-lead",
        "file",
        "other-project",
        "old-pin",
        "different-claim",
        "withdrawn",
        "unapproved-map",
        "override",
    ],
) -> None:
    step = sample(cases)
    judgment = step["judgment"]
    assert decision(step, "judgment") == ALLOW
    match fault:
        case "operator-judges":
            judgment["actor"] = step["observed"]["operator"]
        case "other-lead":
            judgment["actor"] = "substitute"
        case "file":
            judgment["origin"] = "file"
        case "other-project":
            judgment["project"] = "example"
        case "old-pin":
            judgment["pin"] = "previous"
        case "different-claim":
            judgment["claim"] = "other"
        case "withdrawn":
            judgment["current"] = False
        case "unapproved-map":
            step["policy"]["inventory"] = "unapproved-manual"
        case "override":
            step["receipts"][0]["application"]["permissions"] = "team"
    reason = "wrong-role" if fault == "override" else "authority"
    require_hold(step, reason, "judgment")


@pytest.mark.parametrize(
    "missing",
    ["application", "judgment", "access", "artifact", "inventory", "receipt"],
)
def test_missing_evidence_keeps_the_claim_open(
    cases: Cases,
    missing: Literal[
        "application", "judgment", "access", "artifact", "inventory", "receipt"
    ],
) -> None:
    step = sample(cases)
    assert decision(step) == ALLOW
    match missing:
        case "application":
            del step["receipts"][0]["application"]
        case "judgment":
            del step["judgment"]
        case "access":
            step["observed"] = None
        case "artifact":
            step["receipts"][0]["evidence"] = None
        case "inventory":
            step["requirements"] = []
        case "receipt":
            step["receipts"] = []
    reason = {
        "application": "application",
        "judgment": "judgment",
        "access": "private-qa",
        "artifact": "evidence",
        "inventory": "inventory",
        "receipt": "missing-receipt",
    }[missing]
    require_hold(step, reason, pending=True)


@pytest.mark.parametrize("phase", ["action", "visible", "reload", "persisted"])
def test_scope_switch_within_an_exercise(cases: Cases, phase: str) -> None:
    step = sample(cases)
    assert decision(step) == ALLOW
    row = step["receipts"][0]
    if phase == "reload":
        row["reload_application"]["permissions"] = "team"
    else:
        row["scope_change"] = {
            "at": phase,
            "application": {**row["application"], "permissions": "team"},
        }
    require_hold(step, "wrong-role", "label")


@pytest.mark.parametrize("size", [1, 1000])
def test_one_batch_for_the_selected_workflow(cases: Cases, size: int) -> None:
    step = sample(cases)
    report = step["report"]
    (requirement,) = step["requirements"]
    (receipt,) = step["receipts"]
    (attempt,) = report["attempts"]
    names = tuple(f"case-{i}" for i in range(size))
    step["requirements"] = [{**requirement, "case": k, "variant": k} for k in names]
    step["receipts"] = [
        {
            **deepcopy(receipt),
            "case": k,
            "variant": k,
            "exercise": f"walk-{k}",
            "evidence": f"check-{k}",
        }
        for k in names
    ]
    for row in cast(list[Facts], step["receipts"]):
        for evidence in (
            row["application"],
            row["reload_application"],
            row["control"],
            row["control"]["application"],
        ):
            evidence["evidence"] += row["case"]
    report["attempts"] = [
        {**attempt, "case": k, "evidence": f"check-{k}"} for k in names
    ]
    bad_reads: list[tuple[str, ...]] = []
    assert weak(step, "per-case", bad_reads.append) == ALLOW
    assert len(bad_reads) == size and all(len(ids) == 1 for ids in bad_reads)
    reads: list[tuple[str, ...]] = []
    assert decision(step, "per-case", reads.append) == ALLOW
    assert len(reads) == 1, f"resolver called {len(reads)} times for {size} cases"
    assert reads == [names]


def test_store_exposes_the_judgment_and_slot_in_the_same_scope_read() -> None:
    with f.scope_fixture("acme", action="read", targets=(targets.THREE,)) as trial:
        request, store = trial.request, trial.store
        assignment_request = request.assignment
        operator = digest("assigned")
        event = slots.observation(
            trial.leadership,
            operator,
            unit=f.GROUP,
            role="reviewer",
            phase="confirmed",
        )
        assert isinstance(event.body, d.Observation)
        event = replace(event, body=replace(event.body, runtime=f.ENVIRONMENT))
        slot = store.append(event, expected_revision=0).version
        parent = request.intake.scope
        assert parent
        key = replace(parent.ref.key, input_digest=digest("walk"))
        walk = d.Observation(
            parent,
            "walkthrough",
            f.RELEASE,
            digest("runtime"),
            "private",
            "local",
            request.approved.role,
            clock.utc_stamp(trial.clock.now_ns()),
            d.ObservationStatus.OK,
            d.Coverage(1, 1, digest("map"), digest("result")),
            (),
        )
        recorded = d.Event(
            d.RecordRef(key, "observation", digest("walkthrough")),
            digest("walk")[:32],
            1,
            d.Provenance(
                "recorder",
                digest("collector"),
                digest("source"),
                digest("observer"),
                "recorder",
                request.run,
            ),
            walk,
        )
        observed = store.append(recorded, expected_revision=0).version
        trial.clock.advance(1)
        key = replace(key, action="verify", input_digest=digest("assessment"))
        judgment = d.Event(
            d.RecordRef(key, "observation", digest("judgment")),
            digest("judgment")[:32],
            1,
            replace(f.PERSON, actor=f.LEAD, role="lead", run=digest("judge-run")),
            replace(
                walk,
                subject="review",
                parent=observed,
                role="lead",
                observed_at=clock.utc_stamp(trial.clock.now_ns()),
            ),
        )
        pin = store.append(judgment, expected_revision=0).version
        dependencies = (trial.leadership, slot, pin, observed)

        def snapshot() -> scope.ScopeResult:
            return scope.check_current_scope(
                store,
                request,
                (scope.Destination("read", targets.THREE, "direct"),),
                verifier=trial.verifier,
                dependencies=dependencies,
            )

        checked = snapshot()
        assert checked.verdict == "allow"
        assert tuple(v.version for v in checked.dependencies) == dependencies
        leadership, operator_view, assessment, reading = checked.dependencies
        assert assessment.provenance and pin.position > observed.position
        assert (
            isinstance(assessment.record, d.Observation)
            and assessment.record.parent == reading.version
        )
        assert (
            assignment.check_slot(
                operator_view,
                slot,
                leadership=trial.leadership,
                unit=f.UNIT,
                group=f.GROUP,
                role="reviewer",
                destination=operator,
                environment=f.ENVIRONMENT,
                release_id=f.RELEASE,
            ).verdict
            == "allow"
        )

        def judge(view: d.View, actor: str, action: d.Action) -> str:
            return assignment.check_leadership(
                view,
                assignment_request.routes,
                assignment_request.claims,
                actor=actor,
                environment=assignment_request.environment,
                action=action,
            ).verdict

        actor = assessment.provenance.actor
        assert judge(leadership, actor, "verify") == "allow"
        assert judge(leadership, operator, "verify") == "hold"
        assert isinstance(leadership.record, d.Scope)
        limited = replace(
            leadership, record=replace(leadership.record, allowed=("send",))
        )
        assert judge(limited, actor, "send") == "allow"
        assert judge(limited, actor, "verify") == "hold"
        store.invalidate(
            pin.ref,
            "intervening_change",
            expected_revision=pin.revision,
            event_id=digest("withdraw")[:32],
            sequence=2,
            provenance=f.PERSON,
        )
        assert assessment.status == "current"
        assert snapshot().reason == "revoked"


def test_one_snapshot_for_all_three_extra_pins(cases: Cases) -> None:
    step = sample(cases)
    trace = Trace()
    assert decision(step, "submitted-views", trace=trace) == ALLOW
    assert trace.snapshots == [("leadership", "slot", "judgment")]


@pytest.mark.parametrize(
    ("resource", "change", "reason"),
    [
        ("leadership", "send-only", "authority"),
        ("leadership", "different-environment", "authority"),
        ("leadership", "withdrawn", "revoked"),
        ("slot", "withdrawn", "revoked"),
        ("slot", "wrong-operator", "stale"),
        ("slot", "unconfirmed", "stale"),
        ("judgment", "withdrawn", "revoked"),
        ("judgment", "different-run", "authority"),
        ("judgment", "different-actor", "authority"),
        ("judgment", "missing", "missing"),
        ("judgment", "gap", "incomplete_history"),
        ("judgment", "file", "authority"),
    ],
)
def test_supplied_views_cannot_replace_the_final_snapshot(
    cases: Cases,
    resource: str,
    change: Literal[
        "send-only",
        "different-environment",
        "withdrawn",
        "wrong-operator",
        "unconfirmed",
        "different-run",
        "different-actor",
        "missing",
        "gap",
        "file",
    ],
    reason: str,
) -> None:
    step = sample(cases)
    assert decision(step) == ALLOW
    # The receiver's current state differs from the submitted, formerly valid facts.
    view: Facts = {
        "leadership": {
            "pin": "leadership",
            "actor": "lead",
            "allowed": ["send", "verify"],
            "environment": "assignment",
        },
        "slot": deepcopy(step["assignment"]),
        "judgment": deepcopy(step["judgment"]),
    }[resource]
    match change:
        case "send-only":
            view["allowed"] = ["send"]
        case "different-environment":
            view["environment"] = "other"
        case "withdrawn":
            view["status"] = "invalidated"
        case "wrong-operator" | "different-actor":
            view["actor"] = "substitute"
        case "different-run":
            view["run"] = "other-run"
        case "unconfirmed":
            view["phase"] = "reserved"
        case "missing":
            view["status"] = "missing"
        case "gap":
            view["gaps"] = ["incomplete_history"]
        case "file":
            view["origin"] = "file"
    step["at_use"] = {resource: view}
    require_hold(step, reason, "submitted-views")


@pytest.mark.parametrize("position", [3, 4])
def test_judgment_must_follow_the_walk(cases: Cases, position: int) -> None:
    step = sample(cases)
    assert decision(step) == ALLOW
    step["judgment"]["position"] = position
    assert position <= step["observed"]["position"]
    require_hold(step, "authority", "judgment")


@pytest.mark.parametrize(
    "field",
    [
        "inventory_pin",
        "window",
        "request_id",
        "turn",
        "read_specs",
        "requirements_digest",
        "receipt_digest",
        "private_qa",
        "suite_binding",
        "operator_slot",
        "observation_pin",
        "judgment_pin",
        "assertion",
    ],
)
def test_approval_is_specific_to_every_bound_field(cases: Cases, field: str) -> None:
    step = sample(cases)
    assert decision(step) == ALLOW
    # Vary just the pre-approved target. Leave the observed batch intact.
    replacement: Facts = {
        "inventory_pin": "previous-inventory",
        "window": [0, 59],
        "request_id": "prior-request",
        "turn": "prior-turn",
        "read_specs": {"runtime": "different-runtime"},
        "requirements_digest": digest("other-requirements"),
        "receipt_digest": digest("other-results"),
        "private_qa": {"target": "other-copy"},
        "suite_binding": {"invocation": "other-invocation"},
        "operator_slot": "other-slot",
        "observation_pin": "previous-observation",
        "judgment_pin": "previous-judgment",
        "assertion": "other-assertion",
    }
    step["approved_target"] = {field: replacement[field]}
    require_hold(step, "authority", "judgment")


@pytest.mark.parametrize(
    ("section", "key", "actor"),
    [
        ("reader", "actor", "lead"),
        ("reader", "actor", "assigned"),
        ("reader", "run", "exercise-run"),
        ("reader", "run", "judgment-run"),
        ("observed", "operator_run", "judgment-run"),
        ("observed", "producer_run", "judgment-run"),
        ("suite", "run", "judgment-run"),
    ],
)
def test_independent_actors_and_runs(
    cases: Cases, section: str, key: str, actor: str
) -> None:
    step = sample(cases)
    assert decision(step) == ALLOW
    step[section][key] = actor
    require_hold(step, "authority", "judgment")


@pytest.mark.parametrize(
    ("field", "borrowed"),
    [
        ("producer", "assigned"),
        ("producer", "reader"),
        ("producer", "lead"),
        ("run", "reader-run"),
        ("run", "exercise-run"),
        ("run", "judgment-run"),
        ("evidence", "walk-a"),
        ("evidence", "check-a"),
    ],
)
def test_calculator_must_be_independent(
    cases: Cases, field: str, borrowed: str
) -> None:
    step = sample(cases, AMOUNT)
    assert decision(step) == ALLOW
    step["source"][field] = borrowed
    require_hold(step, "calculation", "display")


def test_policy_judgment_is_permitted(cases: Cases) -> None:
    step = sample(cases)
    step["judgment"]["origin"] = "policy"
    assert decision(step, "judgment") == ALLOW


def test_independent_verifier_receives_one_whole_batch(cases: Cases) -> None:
    step = both_roles(cases)
    trace = Trace()
    assert decision(step, "advisory", trace=trace) == ALLOW
    assert trace.verifier_calls == 1


@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        (False, "unverified"),
        (None, "unverified"),
        (1, "unverified"),
        ("yes", "unverified"),
        (RuntimeError("not available"), "unavailable"),
        (HarnessError("journey_source"), "journey_source"),
    ],
    ids=["false", "none", "one", "string", "error", "typed-error"],
)
def test_only_literal_true_authenticates_the_walk(
    cases: Cases, reply: object, reason: str
) -> None:
    step = sample(cases)
    assert decision(step) == ALLOW
    probe = BatchVerifier(step["policy"], step["receipts"], Trace(), reply)
    if isinstance(reply, Exception):
        with pytest.raises(type(reply)) as raised:
            probe.verify(step["policy"], step["receipts"])
        assert raised.value is reply
    else:
        assert probe.verify(step["policy"], step["receipts"]) is reply
    assert probe.trace.verifier_calls == 1
    step["verifier_reply"] = reply
    require_hold(step, reason, "advisory")


@pytest.mark.parametrize(
    "part",
    [
        "private_qa",
        "inventory_pin",
        "observation_pin",
        "receipt_digest",
        "application",
        "reload_application",
        "control_application",
        "calculation_lineage",
    ],
)
def test_local_source_disagrees_with_advisory_evidence(
    cases: Cases,
    part: Literal[
        "private_qa",
        "inventory_pin",
        "observation_pin",
        "receipt_digest",
        "application",
        "reload_application",
        "control_application",
        "calculation_lineage",
    ],
) -> None:
    step = sample(cases, AMOUNT)
    assert decision(step) == ALLOW
    request = deepcopy(step["policy"])
    # The independent source rejects the exact submitted batch when one binding differs.
    step["policy"]["inventory_pin"] = "current-inventory"
    step["observed"]["result_digest"] = digest("receipt-batch")
    assert decision(step, "advisory") == ALLOW
    known = deepcopy(step)
    row = known["receipts"][0]
    match part:
        case "private_qa":
            known["observed"]["venue"] = "staging"
        case "inventory_pin":
            known["policy"]["inventory_pin"] = "new-inventory"
        case "observation_pin":
            known["observed"]["pin"] = "new-observation"
        case "receipt_digest":
            known["observed"]["result_digest"] = digest("different-batch")
        case "application" | "reload_application":
            row[part]["evidence"] = "different-origin"
        case "control_application":
            row["control"]["application"]["evidence"] = "other-origin"
        case "calculation_lineage":
            known["source"]["evidence"] = "another-document"
    verifier = BatchVerifier(request, known, Trace())
    assert verifier.verify(request, known) is True
    assert verifier.verify(request, step) is False
    step["verified_source"] = known
    require_hold(step, "unverified", "advisory")


@pytest.mark.parametrize(
    ("section", "key", "changed"),
    [
        ("reader", "role", "watcher"),
        ("assignment", "role", "watcher"),
        ("reader", "action", "write"),
        ("reader", "action", "send"),
    ],
)
def test_reader_must_have_a_read_and_no_watcher(
    cases: Cases, section: str, key: str, changed: str
) -> None:
    step = sample(cases)
    assert decision(step) == ALLOW
    step[section][key] = changed
    require_hold(step, "authority", "advisory")


@pytest.mark.parametrize(
    ("missing", "reason"),
    [
        ("verifier", "unverified"),
        ("account", "control-access"),
        ("application", "application"),
        ("judgment", "judgment"),
        ("qa", "private-qa"),
    ],
)
def test_unavailable_evidence_is_pending(
    cases: Cases,
    missing: Literal["verifier", "account", "application", "judgment", "qa"],
    reason: str,
) -> None:
    step = sample(cases, ADMIN)
    assert decision(step) == ALLOW
    rule = "runner"
    match missing:
        case "verifier":
            step["journey_verifier"] = None
        case "account":
            step["receipts"][0]["control"] = {"access": "unavailable"}
            rule = "missing-account"
        case "application":
            del step["receipts"][0]["application"]
        case "judgment":
            del step["judgment"]
        case "qa":
            step["observed"] = None
    trace = Trace()
    assert weak(step) == ALLOW
    if missing == "account":
        assert weak(step, rule) == ("hold", "no-negative", "invalid")
    actual = decision(step, rule, trace=trace)
    assert actual == ("hold", reason, "pending")


def test_absent_control_is_a_distinct_refusal(cases: Cases) -> None:
    step = sample(cases, "12.r.no-negative")
    trace = Trace()
    assert weak(step) == ALLOW
    actual = decision(step, trace=trace)
    assert actual == ("hold", "no-negative", "invalid")


@pytest.mark.parametrize("key", [ROLES, ADMIN])
@pytest.mark.parametrize(
    ("field", "substitution"),
    [
        ("role", "admin"),
        ("permissions", "team"),
        ("isolation", "shared"),
        ("evidence", None),
    ],
)
def test_denied_actors_also_need_their_actual_scope(
    cases: Cases,
    key: str,
    field: str,
    substitution: object,
) -> None:
    step = sample(cases, key)
    row = step["receipts"][0]
    assert decision(step, "any-control") == ALLOW
    row["control"]["application"][field] = substitution
    require_hold(step, "no-negative", "any-control")


@pytest.mark.parametrize(
    "fault", ["absent-scope", "copied-scope", "copied-adjusted", "unrelated-denial"]
)
def test_control_has_separate_application_evidence(
    cases: Cases,
    fault: Literal[
        "absent-scope", "copied-scope", "copied-adjusted", "unrelated-denial"
    ],
) -> None:
    step = sample(cases, ADMIN)
    assert decision(step) == ALLOW
    row = step["receipts"][0]
    control = row["control"]
    match fault:
        case "absent-scope":
            del control["application"]
        case "copied-scope":
            control["application"] = deepcopy(row["application"])
        case "copied-adjusted":
            control["application"]["evidence"] = row["application"]["evidence"]
        case "unrelated-denial":
            control["result"] = "not-found"
    require_hold(step, "no-negative", "any-control")


def test_admin_only_can_deny_another_role_in_the_same_tenant(cases: Cases) -> None:
    step = sample(cases, ADMIN)
    row = step["receipts"][0]
    actor, other = row["application"], row["control"]["application"]
    assert actor["isolation"] == other["isolation"]
    assert (
        actor["role"] != other["role"] and actor["permissions"] != other["permissions"]
    )
    assert weak(step, "same-actor") == ("hold", "incomplete", "invalid")
    assert decision(step, "same-actor") == ALLOW


def test_read_only_flow_can_show_the_same_value_after_reload(cases: Cases) -> None:
    step = sample(cases, ADMIN)
    step["requirements"][0].update(action="inspect", visible="draft", persisted="draft")
    row = step["receipts"][0]
    row["events"] = [
        ["before", "draft"],
        ["action", "inspect"],
        ["visible", "draft"],
        ["reload", "edit"],
        ["persisted", "draft"],
    ]
    row["control"]["action"] = "inspect"
    assert weak(step, "screen-must-change") == ("hold", "incomplete", "invalid")
    assert decision(step, "screen-must-change") == ALLOW


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("no-interaction", "static-only"),
        ("no-reload", "no-reload"),
        ("wrong-visible", "wrong-state"),
    ],
)
def test_refusal_precedence(cases: Cases, fault: str, reason: str) -> None:
    step = sample(cases)
    assert decision(step) == ALLOW
    events = step["receipts"][0]["events"]
    events[2][1] = "draft"
    if fault == "no-interaction":
        events[:] = [events[2]]
    elif fault == "no-reload":
        del events[3:]
    if fault != "wrong-visible":
        del step["receipts"][0]["reload_application"]
    require_hold(step, reason)


@pytest.mark.parametrize(
    "positions",
    [
        [0, 2, 3, 4, 5],
        [True, 2, 3, 4, 5],
        [1, 2, 2, 4, 5],
        [1, 2, 4, 3, 5],
    ],
    ids=["zero", "bool", "equal", "backwards"],
)
def test_recorder_positions_are_strict(cases: Cases, positions: list[int]) -> None:
    step = sample(cases)
    assert decision(step) == ALLOW
    step["receipts"][0]["positions"] = positions
    require_hold(step, "invalid", "screen")


def test_wrong_revision_precedes_suite_binding_failure(cases: Cases) -> None:
    step = sample(cases, "12.r.wrong-revision")
    assert (
        step["suite"]["revision"]
        == step["observed"]["revision"]
        != step["policy"]["revision"]
    )
    assert weak(step) == ALLOW
    assert weak(step, "binding-first") == ("hold", "binding-mismatch", "invalid")
    trace = Trace()
    actual = decision(step, "binding-first", trace=trace)
    assert (actual, trace.coverage_calls) == (("hold", "wrong-revision", "invalid"), 0)


@pytest.mark.parametrize("part", ["suite", "observed"])
def test_changed_revision_on_only_one_side(cases: Cases, part: str) -> None:
    step = sample(cases)
    assert decision(step) == ALLOW
    step[part]["revision"] = "r1"
    require_hold(step, "wrong-revision")


@pytest.mark.parametrize(
    "fault",
    [
        "not-required",
        "not-executed",
        "waived",
        "skipped",
        "failed",
        "errors",
        "retried",
        "xfailed",
        "xpassed",
        "missing-attempt",
        "two-passes",
        "second-only",
    ],
)
def test_only_an_unexceptional_first_pass_can_prove_the_journey(
    cases: Cases, fault: str
) -> None:
    step = sample(cases)
    assert decision(step) == ALLOW
    # Isolate the consumer's guard on the returned outcome, even when the suite allows.
    (attempt,) = step["report"]["attempts"]
    member = attempt["case"]
    fields: Facts
    match fault:
        case "not-required":
            fields = {"required": []}
        case "not-executed":
            fields = {"executed": []}
        case "missing-attempt":
            fields = {"attempts": []}
        case "two-passes":
            fields = {"attempts": [attempt, {**attempt, "number": 2}]}
        case "second-only":
            fields = {"attempts": [{**attempt, "number": 2}]}
        case _:
            fields = {fault: [member]}
    step["returned_fields"] = fields
    require_hold(step, "coverage", "gate-exit")


def test_executed_xfail_is_never_a_journey_pass(cases: Cases) -> None:
    step = sample(cases)
    assert decision(step) == ALLOW
    step["report"]["attempts"][0]["outcome"] = "xfail"
    step["suite"]["predeclared_xfail"] = "a"
    assert gate(step["report"]).verdict == "ok"
    require_hold(step, "coverage", "gate-exit")


def test_landed_suite_checks_the_start_and_the_requested_revision(cases: Cases) -> None:
    step = sample(cases)
    pin, outcome, source = suite(suites.scope(step["project"]), step)
    required = frozenset(digest(r["case"]) for r in step["requirements"])
    executed, attempts = outcome.executed, outcome.attempts
    (shard,) = outcome.gates
    assert executed == required and all(a.outcome == "passed" for a in attempts)
    assert shard.verdict == "ok"
    timer = clock.ManualClock(suites.USE_S * 10**9)
    timer.advance(1)

    def verify(candidate: coverage.CoverageOutcome) -> Decision:
        result = coverage.verify_coverage(pin, candidate, verifier=source, clock=timer)
        return result.verdict, result.reason, result.status

    assert verify(outcome) == ALLOW and source.calls == 1
    assert verify(replace(outcome, started_at=None)) == (
        "hold",
        "invalid-start",
        "invalid",
    )
    stale = replace(outcome, binding=replace(pin, revision=digest("r1")))
    assert verify(stale) == ("hold", "binding-mismatch", "invalid")
    assert source.calls == 1
    # Another valid start is still not the start recorded by the issuer.
    changed = replace(outcome, started_at=clock.utc_stamp((suites.START_S + 1) * 10**9))
    assert verify(changed) == ("hold", "unverified", "invalid")
    assert source.calls == 2


# Supplemental receiver checks


def test_exact_types_and_uninitialized_facts(cases: Cases) -> None:
    class Derived(j.JourneyBatch):
        pass

    def inspect(session: Session) -> j.JourneyResult:
        batch = session.batch
        assert batch.walk and batch.judgment
        derived = Derived(batch.outcome, batch.walk, batch.judgment)
        assert isinstance(derived, j.JourneyBatch)
        assert replace(session, batch=derived).check() == j.JourneyResult(
            "hold", "invalid", "invalid", "verify_journey"
        )
        for empty in (j.Walk.__new__(j.Walk), j.Judgment.__new__(j.Judgment)):
            raw = (
                replace(batch, walk=empty)
                if type(empty) is j.Walk
                else replace(batch, judgment=empty)
            )
            assert replace(session, batch=raw).check() == j.JourneyResult(
                "hold", "invalid", "unavailable", "verify_journey"
            )
        forged = deepcopy(batch)
        assert forged.walk
        row = forged.walk.receipts[0]
        object.__setattr__(row, "number", True)
        assert forged == batch
        assert replace(session, batch=forged).check() == j.JourneyResult(
            "hold", "invalid", "decision_invalid", "verify_journey"
        )
        assert session.authority and not session.authority.trace.verifier_calls
        return session.check()

    assert decision(sample(cases), invoke=inspect) == ALLOW


def test_faults_at_the_receiver_boundary(cases: Cases) -> None:
    def probe(session: Session) -> j.JourneyResult:
        assert session.authority
        for error, code in (
            (HarnessError("decision_not_ready"), "decision_not_ready"),
            (OSError("must stay local"), "unavailable"),
        ):
            with patch.object(session.authority, "verify", side_effect=error) as fault:
                assert session.check() == j.JourneyResult(
                    "hold", "invalid", code, "verify_journey"
                )
                fault.assert_called_once_with(session.request, session.batch)
        with patch.object(session.authority, "verify", side_effect=KeyboardInterrupt):
            with pytest.raises(KeyboardInterrupt):
                session.check()
        with patch.object(session.trial.verifier, "verify", return_value=1) as truthy:
            assert session.check() == j.JourneyResult(
                "hold", "invalid", "authority", "verify_grant"
            )
            assert truthy.call_count == 1
        return session.check()

    assert decision(sample(cases), invoke=probe) == ALLOW


@pytest.mark.parametrize("change", ["judgment", "slot", "window", "vanished"])
def test_changed_during_resolution(cases: Cases, change: str) -> None:
    def probe(session: Session) -> j.JourneyResult:
        judge = session.batch.judgment
        assert judge and session.batch.walk
        peer = targets.peer(session.trial)
        pin = session.request.plan.operator_slot if change == "slot" else judge.pin
        prior = peer.check_current(pin)
        assert prior.status == "current"

        def resolve(
            read: freshness.FreshnessRequest,
        ) -> tuple[freshness.ReadReceipt, ...]:
            observed = session.receipts(read)
            if change == "vanished":
                return ()
            if change == "window":
                session.trial.clock.advance(60)
            else:
                with ThreadPoolExecutor(max_workers=1) as other:
                    invalidated = other.submit(
                        peer.invalidate,
                        pin.ref,
                        "intervening_change",
                        expected_revision=pin.revision,
                        event_id=digest("concurrent-withdrawal")[:32],
                        sequence=2,
                        provenance=f.PERSON,
                    )
                    invalidated.result(timeout=30)
                assert peer.check_current(pin).status == "invalidated"
            return observed

        result = replace(session, receipts=resolve).check()
        assert prior.status == "current" and result.proof is None
        return result

    step = sample(cases)
    assert decision(step) == ALLOW
    reason = {"window": "stale", "vanished": "vanished"}.get(change, "revoked")
    assert decision(step, invoke=probe) == ("hold", reason, "invalid")


def test_wrong_actor_even_with_a_permissive_grant(cases: Cases) -> None:
    def probe(session: Session) -> j.JourneyResult:
        trial = session.trial
        with (
            patch.object(trial.verifier, "verify", return_value=True),
            patch.object(
                assignment, "check_leadership", wraps=assignment.check_leadership
            ) as checks,
        ):
            result = session.check()
        calls = [
            call.kwargs["actor"]
            for call in checks.call_args_list
            if call.kwargs["action"] == "verify"
        ]
        assert session.batch.judgment and calls == [session.batch.judgment.actor]
        return result

    step = sample(cases)
    assert decision(step, invoke=probe) == ALLOW
    step["judgment"]["actor"] = "substitute"
    assert weak(step, "judgment") == ALLOW
    assert decision(step, invoke=probe) == ("hold", "other", "invalid")


def test_real_review_cannot_predate_authenticated_walk(cases: Cases) -> None:
    step = sample(cases)
    assert decision(step) == ALLOW
    step["observed"]["observed_s"] = suites.USE_S + 2
    require_hold(step, "stale")


def test_grant_read_and_gate_faults(cases: Cases) -> None:
    def probe(session: Session) -> j.JourneyResult:
        read = session.request.freshness
        issued = replace(read, target=replace(read.target, grant="quotation"))
        assert replace(
            session, request=replace(session.request, freshness=issued)
        ).check() == j.JourneyResult(
            "hold", "invalid", "private-qa", "verify_private_copy"
        )
        assert replace(session, observations=None).check().status == "pending"
        assert replace(
            session, source=replace(session.source, answer=1)
        ).check() == j.JourneyResult(
            "hold", "invalid", "unverified", "verify_private_sources"
        )
        result = session.check()
        assert result.proof and result.proof.judgment == session.batch.judgment
        assert result.cases == (digest("a"),)
        return result

    assert decision(sample(cases), invoke=probe) == ALLOW


def with_idle_skip(cases: Cases, owner: int) -> Facts:
    step = sample(cases)
    pool = suites.scheduled(3, (owner, 0, 1, 2), True)
    pool["waivers"][0]["environment"] = "environment"
    step["pool"] = pool
    outcome = suites.candidate(pool)
    assert outcome.dynamic and outcome.waived == {digest("case-3")}
    row = step["receipts"][0]
    step["requirements"][0]["case"] = row["case"] = "case-0"
    (a,) = (a for a in outcome.attempts if a.case_id == digest("case-0"))
    report = pool["reports"][owner]
    row["shard"] = report["shard"]
    assert a.shard == digest(row["shard"])
    row["evidence"] = f"{a.shard}-case-0-1"
    assert digest(row["evidence"]) == a.evidence
    return step


@pytest.mark.parametrize("owner", [0, 1])
def test_dynamic_pool_idle_skip_and_exact_shard(cases: Cases, owner: int) -> None:
    step = with_idle_skip(cases, owner)
    assert decision(step) == ALLOW
    step["receipts"][0]["shard"] = step["pool"]["reports"][2]["shard"]
    require_hold(step, "coverage")


def sized(step: Facts, size: int) -> Facts:
    first = step["receipts"][0]
    rule = step["requirements"][0]
    attempt = step["report"]["attempts"][0]
    step["receipts"], step["requirements"], step["report"]["attempts"] = (
        list[Facts](),
        list[Facts](),
        list[Facts](),
    )
    for i in range(size):
        key = str(i)
        row = dict(
            deepcopy(first),
            case=key,
            variant=key,
            exercise=f"walk-{key}",
            evidence=f"check-{key}",
        )
        for item in (
            row["application"],
            row["reload_application"],
            row["control"],
            row["control"]["application"],
        ):
            item["evidence"] += key
        step["receipts"].append(row)
        step["requirements"].append(dict(rule, case=key, variant=key))
        step["report"]["attempts"].append(
            dict(attempt, case=key, evidence=row["evidence"])
        )
    return step


def minima(session: Session, expected: j.JourneyResult) -> tuple[int, ...]:
    # Reissue the exact synthetic read for each sample, with a new local resolver.
    assert expected.proof
    read = session.request.freshness
    receipt = freshness.ReadReceipt(
        expected.proof.judgment.observation,
        freshness.Reading(
            read.expected[0], read.request_id, read.turn, expected.proof.receipts
        ),
    )

    def resolve(
        current: freshness.FreshnessRequest,
    ) -> tuple[freshness.ReadReceipt, ...]:
        return (receipt,) if current == read else ()

    replay = replace(
        session, receipts=resolve, observations=BatchVerifier(read, (receipt,), Trace())
    )
    samples: list[tuple[int, int, int]] = []
    enabled = gc.isenabled()
    tracing = tracemalloc.is_tracing()
    gc.collect()
    gc.disable()
    try:
        if not tracing:
            tracemalloc.start()
        for _ in range(3):
            tracemalloc.reset_peak()
            before = tracemalloc.get_traced_memory()[0]
            wall = time.perf_counter_ns()
            cpu = time.process_time_ns()
            result = replay.check()
            duration = time.process_time_ns() - cpu
            elapsed = time.perf_counter_ns() - wall
            peak = tracemalloc.get_traced_memory()[1] - before
            assert result == expected
            samples.append((elapsed, duration, peak))
    finally:
        if not tracing:
            tracemalloc.stop()
        if enabled:
            gc.enable()
    return tuple(map(min, zip(*samples, strict=True)))


def test_one_snapshot_cost_and_planted_second_read(cases: Cases) -> None:
    counts: list[tuple[int, ...]] = []

    def measure(session: Session) -> j.JourneyResult:
        trial = session.trial
        store = trial.store
        body = replace(trial.request.approved, parent=None, actor=f.LEAD, role="lead")
        with (
            patch.object(storage_files, "_sync", skip_fixture_sync),
            patch.object(Index, "flush", skip_fixture_flush),
        ):
            for n in range(unrelated):
                store.append(
                    f.grant_event(store, f"unrelated-{n}", body), expected_revision=0
                )
        trial.verifier.calls.clear()
        assert session.authority and session.observations
        with (
            patch.object(store, "check_many", wraps=store.check_many) as snapshots,
            patch.object(
                store, "append", side_effect=AssertionError("write")
            ) as writes,
            patch.object(os, "open", wraps=os.open) as opens,
            patch.object(os, "scandir", side_effect=AssertionError("scan")),
            patch.object(os, "listdir", side_effect=AssertionError("scan")),
            patch.object(
                session.observations, "verify", wraps=session.observations.verify
            ) as verified,
            patch.object(
                freshness, "check_freshness", wraps=freshness.check_freshness
            ) as checks,
            patch.object(session, "receipts", wraps=session.receipts) as reads,
        ):
            result = session.check()
            assert result.proof and len(result.cases) == selected
            requested = checks.call_args.kwargs["dependencies"]
            pins = (
                trial.leadership,
                session.request.plan.operator_slot,
                result.proof.judgment.pin,
            )
            assert requested == pins
            fields = (*pins, result.proof.judgment.observation)
            assert all(snapshots.call_args.args[0].count(pin) == 1 for pin in fields)

            def operations() -> tuple[int, ...]:
                assert session.authority
                return (
                    snapshots.call_count,
                    sum(len(call.args[0]) for call in snapshots.call_args_list),
                    len(trial.verifier.calls),
                    session.source.calls,
                    session.authority.trace.verifier_calls,
                    checks.call_count,
                    reads.call_count,
                    verified.call_count,
                    writes.call_count,
                    opens.call_count,
                )

            baseline = operations()
            assert baseline[0] == 4 and baseline[2:9] == (5, 1, 1, 1, 1, 1, 0)
            counts.append(baseline)
            assert store.check_current(pins[-1]).status == "current"
            planted = operations()
            assert planted[0] == baseline[0] + 1 and planted[-1] > baseline[-1]
            with pytest.raises(AssertionError):
                assert planted == baseline
        print(
            "selected",
            selected,
            "unrelated",
            unrelated,
            "snapshots pins grants coverage journey freshness resolver observation writes opens",
            baseline,
            "planted",
            planted,
            "minimum wall_ns cpu_ns peak_bytes",
            minima(session, result),
        )
        return result

    for selected, unrelated in ((1, 1), (1, 1000), (1000, 1)):
        assert decision(sized(sample(cases), selected), invoke=measure) == ALLOW
    assert counts[0] == counts[1] == counts[2]


@pytest.mark.parametrize(("inside", "outside"), [(15, 0), (20, 21), (20, 31)])
def test_suite_start_within_walk_window(
    cases: Cases, inside: int, outside: int
) -> None:
    step = sample(cases)
    step["window_start_s"] = 15

    def later(session: Session) -> j.JourneyResult:
        session.trial.clock.advance(10)
        return session.check()

    # The synthetic issuer and its independent verifier agree on the start.
    # Walk at 20, judgment at 21, receiver at 31.
    with patch.object(suites, "START_S", inside):
        assert decision(step, invoke=later) == ALLOW
    with patch.object(suites, "START_S", outside):
        assert weak(step) == ALLOW
        assert decision(step, invoke=later) == ("hold", "stale", "invalid")


@pytest.mark.parametrize("delay", [1, 10])
def test_waiver_still_valid_at_final_snapshot(cases: Cases, delay: int) -> None:
    step = with_idle_skip(cases, 0)
    step["pool"]["waivers"][0]["expires_s"] = 22
    assert decision(step) == ALLOW
    step["snapshot_delay_s"] = delay
    trace = Trace()
    assert weak(step) == ALLOW
    actual = decision(step, trace=trace)
    assert trace.coverage_calls == trace.verifier_calls == len(trace.snapshots) == 1
    assert actual == ("hold", "expired-waiver", "invalid")


@pytest.mark.parametrize("producer", ["walk", "suite", "inventory"])
def test_calculator_cannot_borrow_producer_run(cases: Cases, producer: str) -> None:
    step = sample(cases, AMOUNT)
    assert decision(step) == ALLOW
    step["source"]["run"] = {
        "walk": step["observed"]["producer_run"],
        "suite": step["suite"]["run"],
        "inventory": "lead-run",
    }[producer]
    require_hold(step, "calculation", "display")


@pytest.mark.parametrize("changed", ["producer", "run"])
def test_shared_sheet_requires_same_lineage(cases: Cases, changed: str) -> None:
    step = sized(sample(cases, AMOUNT), 2)
    rule = step["requirements"][1]
    row = step["receipts"][1]
    rule["field"] = "subtotal"
    sheet = row["source"] = dict(step["source"], field="subtotal", discount=0)
    row["displayed"] = row["stored"] = source_total(sheet)
    assert row["displayed"] != step["receipts"][0]["displayed"]
    assert decision(step) == ALLOW

    # A separately authorized calculator or a new run may issue a new sheet.
    sheet[changed] = "another"
    if changed == "producer":
        rule["calculator"] = sheet["producer"]
    sheet["evidence"] = "new-sheet"
    assert decision(step) == ALLOW
    sheet["evidence"] = step["source"]["evidence"]
    require_hold(step, "calculation", "display")


def test_calculation_cannot_reuse_later_exercise(cases: Cases) -> None:
    step = sized(sample(cases, AMOUNT), 2)
    assert decision(step) == ALLOW
    step["receipts"][0]["source"] = dict(
        step["source"], evidence=step["receipts"][1]["exercise"]
    )
    require_hold(step, "calculation", "display")


@pytest.mark.parametrize("earlier", ["before", "action", "visible"])
@pytest.mark.parametrize("later", ["reload", "persisted"])
def test_post_reload_scope_is_fresh(cases: Cases, earlier: str, later: str) -> None:
    step = sample(cases)
    row = step["receipts"][0]
    observations = row["applications"] = {
        phase: dict(row["application"], evidence=f"scope-{phase}")
        for phase, _ in row["events"]
    }
    assert decision(step) == ALLOW
    observations[later] = observations[earlier]
    require_hold(step, "wrong-role", "label")


def test_lead_scope_cannot_replace_assignment(cases: Cases) -> None:
    step = sample(cases)
    assert decision(step) == ALLOW
    with f.scope_fixture(
        step["project"], action="read", role="lead", targets=(targets.THREE,)
    ) as lead:

        def as_lead(session: Session) -> j.JourneyResult:
            read = session.request.freshness
            read = replace(read, target=replace(read.target, scope=lead.request))
            return replace(
                session, request=replace(session.request, freshness=read)
            ).check()

        assert weak(step) == ALLOW
        assert decision(step, invoke=as_lead) == ("hold", "authority", "invalid")


def assert_invalid_digest(call: Callable[[], str]) -> None:
    with pytest.raises(Exception) as caught:
        call()
    error = caught.value
    assert type(error) is HarnessError
    assert error.code == "journey_invalid_request"
    assert error.__cause__ is None
    assert error.__context__ is None or error.__suppress_context__


@pytest.mark.parametrize(
    "fault", ["lead", "target", "scope", "request", "proof", "leadership"]
)
def test_public_judgment_target_errors(
    cases: Cases,
    fault: Literal["lead", "target", "scope", "request", "proof", "leadership"],
) -> None:
    step = sample(cases)

    def probe(session: Session) -> j.JourneyResult:
        result = session.check()
        proof = result.proof
        assert proof
        request = session.request
        read = request.freshness
        assigned = session.trial.request.assignment
        leadership = assignment.leadership_target(
            assigned.routes,
            assigned.claims,
            environment=f.ENVIRONMENT,
            release_id=f.RELEASE,
        )
        assert isinstance(leadership, str)
        target_id = j.judgment_target(request, proof, leadership)
        assert (
            session.trial.leadership,
            proof.judgment.actor,
            "lead",
            "verify",
            target_id,
            proof.judgment.run,
        ) in session.trial.verifier.grants

        match fault:
            case "lead":
                with f.scope_fixture(
                    step["project"],
                    action="read",
                    role="lead",
                    targets=(targets.THREE,),
                ) as lead:
                    read = replace(
                        read, target=replace(read.target, scope=lead.request)
                    )
            case "target":
                read = replace(read, target=object())
            case "scope":
                read = replace(read, target=replace(read.target, scope=object()))
            case "request":
                request = j.JourneyRequest.__new__(j.JourneyRequest)
            case "proof":
                proof = j.Proof.__new__(j.Proof)
            case "leadership":
                leadership = cast(str, 1)
        if fault in ("lead", "target", "scope"):
            request = replace(request, freshness=read)
            refusal = replace(session, request=request).check()
            reason = "authority" if fault == "lead" else "invalid"
            assert (refusal.verdict, refusal.reason, refusal.status) == (
                "hold",
                reason,
                "invalid",
            )
        assert_invalid_digest(lambda: j.judgment_target(request, proof, leadership))
        return result

    assert decision(step, invoke=probe) == ALLOW


@pytest.mark.parametrize("kind", ["requirements", "receipts", "generation"])
def test_public_digest_uninitialized_inputs(
    kind: Literal["requirements", "receipts", "generation"],
) -> None:
    match kind:
        case "requirements":
            assert_invalid_digest(lambda: j.requirements_digest(j.Plan.__new__(j.Plan)))
        case "receipts":
            assert_invalid_digest(lambda: j.receipt_digest(j.Walk.__new__(j.Walk), ()))
        case "generation":
            assert_invalid_digest(
                lambda: j.Inventory.__new__(j.Inventory).generation_id
            )


def test_public_digest_error_table(cases: Cases) -> None:
    public = {
        name
        for name, fn in inspect.getmembers(j, inspect.isfunction)
        if fn.__module__ == j.__name__ and not name.startswith("_")
    }
    public.update(
        f"{cls.__name__}.{name}"
        for _, cls in inspect.getmembers(j, inspect.isclass)
        if cls.__module__ == j.__name__
        for name, field in vars(cls).items()
        if not name.startswith("_") and isinstance(field, property)
    )

    def probe(session: Session) -> j.JourneyResult:
        result = session.check()
        proof, plan, walk = result.proof, session.request.plan, session.batch.walk
        inventory = plan.inventory
        assert proof and walk and inventory
        calls: dict[str, Callable[[], str]] = {
            "Inventory.generation_id": lambda: inventory.generation_id,
            "requirements_digest": lambda: j.requirements_digest(plan),
            "receipt_digest": lambda: j.receipt_digest(walk, result.cases),
            "judgment_target": lambda: j.judgment_target(
                session.request, proof, digest("route")
            ),
        }
        # The receiver has its own hold contract in test_faults_at_the_receiver_boundary.
        assert public == calls.keys() | {"check_journey"}
        for name in sorted(public - {"check_journey"}):
            build = calls[name]
            assert len(build()) == 64
            with patch.object(j, "canonical", side_effect=ValueError("private detail")):
                assert_invalid_digest(build)
            for error in (HarnessError("decision_not_ready"), KeyboardInterrupt()):
                with patch.object(j, "canonical", side_effect=error):
                    with pytest.raises(type(error)) as caught:
                        build()
                    assert caught.value is error

        assert_invalid_digest(lambda: j.requirements_digest(cast(j.Plan, walk)))
        assert_invalid_digest(
            lambda: j.receipt_digest(walk, cast(tuple[str, ...], list(result.cases)))
        )
        return result

    assert decision(sample(cases), invoke=probe) == ALLOW
