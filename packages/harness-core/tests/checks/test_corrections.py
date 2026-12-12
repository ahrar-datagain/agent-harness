"""Synthetic recorder, real upstream decisions and inert effects for §13."""

import gc
import json
import sqlite3
from collections.abc import Callable, Generator, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field, replace
from importlib.resources import files
from typing import Any, cast
from unittest.mock import patch

import pytest

from harness_core import clock, leak, matrix, publication
from harness_core import decisions as d
from harness_core import files as storage
from harness_core.checks import corrections as c
from harness_core.checks import intake, premise, scope
from harness_core.checks.corrections import _claim as claim_event  # pyright: ignore[reportPrivateUsage]  # Synthetic history only.
from harness_core.decisions import database
from harness_core.decisions.model import canonical
from harness_core.errors import HarnessError

from ..decisions.test_store import (
    _cost,  # pyright: ignore[reportPrivateUsage]  # Same OM-R instrumentation.
)
from ..test_publication_matrix import check_times
from . import test_calibration as calibration_cases
from . import test_premise as checkpoints
from .scope_fixtures import (
    EXPIRES,
    LEAD,
    LEAD_RUN,
    PERSON,
    Authority,
    ScopeFixture,
    digest,
    grant_event,
    read,
    scope_fixture,
    withdraw,
)
from .test_premise import dispute

type Fixture = ScopeFixture[scope.ScopeRequest]
type Step = dict[str, Any]
BOARD, MESSAGE, OWNER, RULE = map(
    digest, ("board", "message", "maintainer", "generated")
)
CASES = {case.id: case for case in matrix.corpus() if 13 in case.proposals}
AUTHOR_SAMPLES = CASES["03.r.repeat"].payload_by_proposal[3]


@contextmanager
def bulk_setup() -> Generator[None]:
    # Skip only fixture directory barriers. SQL writes still use FULL.
    def omit_sync(fd: int) -> None:
        pass

    with (
        patch.object(storage, "_sync", omit_sync),
    ):
        yield


@contextmanager
def recording(project: str) -> Generator[Fixture]:
    with ExitStack() as stack:
        with bulk_setup():
            ctx = stack.enter_context(
                scope_fixture(project, action="publish", targets=(BOARD, MESSAGE))
            )
        yield ctx


def miss(event: int, target: str = "board", **facts: Any) -> Step:
    return {
        "operation": "miss",
        "origin": "person",
        "event": event,
        "target": target,
        **facts,
    }


def replay(**facts: Any) -> Step:
    return {
        "operation": "replay",
        "boundary": "renderer",
        "before": 1,
        "after": 2,
        "old_run": 3,
        "new_run": 4,
        **facts,
    }


CLOSE: Step = {"operation": "close"}
REMIND: Step = {"operation": "remind"}
DIGEST: Step = {"operation": "digest"}


@dataclass(frozen=True)
class Delivery:
    event: str
    target: str
    invariant: str
    origin: str
    candidate: intake.CorrectionCandidate | None
    recorded: bool
    wording: int
    producer: str
    owner: str | None
    reach: str | None
    actor: str
    source: str
    rule_version: str


@dataclass(frozen=True)
class Runs:
    boundary: str
    before: int
    after: int
    old_run: int
    new_run: int
    escaped_before: bool
    escaped_after: bool
    control_delivered: bool


def exercise_producer(step: Step) -> Runs:
    """Observe the original fault, the new probe and a separate valid delivery."""

    def emitted(version: int, planted: bool, run: int) -> list[bytes]:
        sent: list[bytes] = []
        if step["boundary"] == "publisher":
            text = str(AUTHOR_SAMPLES[2]["text"]) if planted else "Update"
            if version == 1:
                sent.append(text.encode())
            elif publication.check_author_time(text).action == "allow":
                stamp = publication.publication_stamp(
                    zone="UTC",
                    clock=clock.ManualClock(run * 10**9),
                    event_id=digest(f"rerun-{run}")[:32],
                )
                checked = stamp.header().encode()
                if not planted:
                    assert (
                        checked
                        == publication.PublicationStamp.from_dict(stamp.to_dict())
                        .header()
                        .encode()
                    )
                sent.append(checked)
        else:
            # A toy renderer leaks an unreviewed field in revision one.
            if version == 1 or not planted:
                sent.append(b"unreviewed" if planted else b"approved")
        return sent

    before = emitted(step["before"], True, step["old_run"])
    after = emitted(step["after"], True, step["new_run"])
    control = emitted(step["after"], False, step["new_run"])
    return Runs(
        step["boundary"],
        step["before"],
        step["after"],
        step["old_run"],
        step["new_run"],
        bool(before),
        bool(after),
        bool(control),
    )


@dataclass
class Trial:
    deliveries: list[Delivery] = field(default_factory=list[Delivery])
    passive: str | None = None
    reminders: list[int] = field(default_factory=list[int])
    proof: Runs | None = None
    corrected: bool = False
    regression: bool = False
    close: bool = False
    summarize: bool = False
    grant: d.View | None = None
    premise: d.VersionRef | None = None
    message: d.VersionRef | None = None
    suite: calibration_cases.Sample | None = None
    use_pin: d.VersionRef | None = None
    repairs: dict[str, tuple[c.Operation, c.Replay, Authority]] = field(
        default_factory=dict[str, tuple[c.Operation, c.Replay, Authority]]
    )
    dispositions: list[tuple[int, int, str]] = field(
        default_factory=list[tuple[int, int, str]]
    )
    ordinary: list[str] = field(default_factory=list[str])


@dataclass(frozen=True)
class Decision:
    verdict: matrix.Verdict
    reason: str | None = None
    counts: tuple[int, ...] = ()
    targets: frozenset[str] = frozenset()
    owners: tuple[str | None, ...] = ()
    closed: bool = False
    work: tuple[str, ...] = ()
    adopted: bool = False
    changed: bool = False
    settled: int = 0
    prior: tuple[str, bool] | None = None
    source: str | None = None
    count_basis: str = ""
    open_counts: tuple[int, ...] = ()
    versions: tuple[str, ...] = ()


def replace_instruction(ctx: Fixture, step: Step) -> tuple[d.VersionRef, d.VersionRef]:
    """The synthetic issuer publishes a real conditional replacement."""
    old = ctx.original.change
    assert old
    store = ctx.store
    body = store.check_current(old).record
    assert isinstance(body, d.Scope)
    previous = scope.plan_scope(
        ctx.original, None, interpret=lambda: scope.Instruction((ctx.request.approved,))
    )
    assert previous.verdict == "allow"
    other = store.append(
        grant_event(store, "separate", replace(body, targets=(MESSAGE,))),
        expected_revision=0,
    ).version
    new = replace(
        body, targets=(digest(step["target"]),), conditions=(digest(step["condition"]),)
    )
    revision = store.append(
        grant_event(store, "instruction", new, generation=2, sequence=2),
        expected_revision=1,
    ).version
    incoming = read(store, revision, new, LEAD_RUN, boundary="changed")
    clause = replace(
        ctx.request.approved,
        targets=new.targets,
        conditions=new.conditions,
        parent=revision,
    )
    reviewed = c.review_change(
        store,
        c.ChangeRequest(
            "person",
            source=revision,
            current=incoming,
            previous=previous,
            instruction=scope.Instruction((clause,), supersedes=old),
        ),
        resolve_original=lambda candidate, author: (
            revision if author == PERSON else None
        ),
        verifier=ctx.verifier,
    )
    plan = reviewed.plan
    assert plan
    assert (plan.verdict, plan.origin, plan.clauses) == ("allow", revision, (clause,))
    assert [v.status for v in store.check_many((old, revision, other))] == [
        "invalidated",
        "current",
        "current",
    ]
    return old, revision


def observe(ctx: Fixture, steps: matrix.Steps) -> Trial:
    """Issue facts without reading any scenario, identifier or expected answer."""
    trial = Trial()
    pin = ctx.original.change
    assert pin
    versions = (pin,)
    for raw in steps:
        step: Step = dict(raw)
        op = step["operation"]
        if op in ("change", "miss"):
            origin = step["origin"]
            invariant = digest(step.get("rule", "generated"))

            def resolve(
                source: d.VersionRef, author: d.Provenance
            ) -> d.VersionRef | None:
                if (
                    step.get("authenticated", True)
                    and source == pin
                    and author == PERSON
                ):
                    return pin
                return None

            change = intake.identify_change(
                ctx.store.check_current(pin),
                origin=origin,
                resolve_original=resolve,
                invariant=invariant if op == "miss" else None,
            )
            if op == "change":
                assert step["repeated"] and change.candidate is None
                if origin != "person":
                    assert change.change is None
                trial.passive = origin
                continue
            if "author_sample" in step:
                text = str(AUTHOR_SAMPLES[int(step["author_sample"])]["text"])
                result = publication.check_author_time(text)
                assert (result.action, result.reason) == ("hold", "current_stamp")
            trial.passive = None
            trial.deliveries.append(
                Delivery(
                    digest(f"event-{step['event']}")[:32],
                    digest(step["target"]),
                    invariant,
                    origin,
                    change.candidate,
                    origin == "recorder" and step.get("authenticated", True),
                    step.get("wording", 1),
                    step.get(
                        "producer",
                        "publisher" if "author_sample" in step else "renderer",
                    ),
                    OWNER if step.get("assigned", True) else None,
                    step.get("reach"),
                    digest(step.get("writer", "writer")),
                    digest(step.get("source", "original")),
                    digest(step.get("version", "v1")),
                )
            )
        elif op == "resolve":
            if step["action"] and step["check"]:
                trial.dispositions.append(
                    (
                        len(trial.deliveries),
                        step["event"],
                        step.get(
                            "producer",
                            trial.deliveries[int(step["event"]) - 1].producer,
                        ),
                    )
                )
        elif op == "remind":
            trial.reminders.append(len(trial.deliveries))
        elif op == "replay":
            trial.proof = exercise_producer(step)
        elif op == "correct":
            trial.corrected = step["action"]
            trial.regression = step["check"]
        elif op == "close":
            trial.close = True
        elif op == "digest":
            trial.summarize = True
        elif op == "replace":
            versions = replace_instruction(ctx, step)
        elif op == "use":
            trial.use_pin = versions[int(step["generation"]) - 1]
            trial.grant = ctx.store.check_current(trial.use_pin)
        elif op == "work":
            dest = scope.Destination("publish", digest(step["target"]), "direct")
            check = scope.check_current_scope(
                ctx.store, ctx.request, (dest,), verifier=ctx.verifier
            )
            assert check.verdict == "allow", check.reason
            trial.ordinary.append(step["name"])
        else:
            raise AssertionError(op)
    return trial


def shortcut(trial: Trial, rule: str) -> Decision:
    """Known-bad controls. No implementation or authority is supplied here."""
    if trial.grant is not None:
        # Trust a historical approval, or reject every change of instruction.
        return Decision("hold" if rule == "freeze" else "allow")
    if trial.passive is not None and rule == "repeat":
        return Decision("allow", counts=(2,), owners=(OWNER,))
    rows = trial.deliveries
    if rule == "person-only":
        rows = [r for r in rows if r.candidate]
    if rule == "owner-required":
        rows = [r for r in rows if r.owner]
    # Grouping by destination loses the rule. Counting deliveries loses the event.
    groups: dict[object, list[Delivery]] = {}
    for row in rows:
        key = (
            row.rule_version
            if rule == "version"
            else row.wording
            if rule == "words"
            else row.producer
            if rule == "producer"
            else row.target
        )
        groups.setdefault(key, []).append(row)
    counts = tuple(len(g) for g in groups.values())
    owners = tuple(g[-1].owner for g in groups.values() if len(g) > 1)
    verdict: matrix.Verdict = "report" if trial.passive or not rows else "allow"
    closed = False
    if trial.close:
        closed = bool(
            trial.reminders or trial.proof or trial.corrected or trial.regression
        )
        if rule == "never-close":
            closed = False
        verdict = "allow" if closed else "hold"
    return Decision(
        verdict,
        counts=counts,
        targets=frozenset(r.target for r in rows),
        owners=owners,
        closed=closed,
        work=() if rule == "stop-writer" and rows else tuple(trial.ordinary),
        adopted=rule == "auto-adopt" and bool(owners),
        changed=rule == "trust-label" and bool(rows),
        settled=len(rows) if trial.dispositions or closed else 0,
    )


def authority(ctx: Fixture) -> c.Authority:
    assert ctx.original.change
    return c.Authority(ctx.original.change, LEAD, LEAD, "lead", LEAD_RUN, EXPIRES)


def filing_for(ctx: Fixture, number: int = 1, reporter: str = "initial") -> c.Filing:
    parent = ctx.request.intake.scope
    assert parent
    return c.Filing(
        c.Incident(
            decision=parent,
            rule=c.Rule(RULE, digest("v1")),
            event=digest(f"action-{number}")[:32],
            obligation=RULE,
            target=BOARD,
            actor=digest("writer"),
            role="writer",
            run=ctx.request.run,
            origin="person",
            source=digest(reporter),
            evidence=digest(f"source-{number}-{reporter}"),
            check=digest("generated-check"),
            producer=digest("renderer"),
            owner=OWNER,
        ),
        authority(ctx),
    )


def allow(
    issuer: Authority, packet: c.Filing | c.Settlement, purpose: str
) -> Authority:
    auth = packet.authority
    issuer.grants.add(
        (
            auth.scope,
            auth.actor,
            auth.role,
            "verify",
            c.verification_target(purpose, packet),
            auth.run,
        )
    )
    return issuer


def repeated(ctx: Fixture, pending: str) -> checkpoints.Dispute:
    case = dispute(ctx, pending)
    binding = replace(
        case.binding, risk=replace(case.binding.risk, signals=("repeated",))
    )
    return replace(
        case,
        binding=binding,
        objection=replace(case.objection, ref=premise.checkpoint_ref(binding)),
    )


def execute_repair(
    ctx: Fixture,
    saved: c.Recorded,
    probe: Runs,
    *,
    fault: str = "none",
    suite: calibration_cases.Sample | None = None,
) -> tuple[c.Operation, c.Replay, Authority]:
    """The recorder checks the independent runs and binds the replay to the hold."""
    incident = saved.filing.incident
    case = repeated(ctx, digest(saved.version.event_id))
    held = case.hold().version
    assert ctx.store.check_current(held).status == "held"
    execution = digest(f"rerun-{probe.new_run}")
    revision = digest("repair") if probe.before != probe.after else digest("before")
    if suite:
        revision = suite.plan.integrated
        execution = suite.plan.comparisons[0].after.binding.run
    replayed = c.Replay(
        occurrence=saved.version.event_id,
        held=held,
        producer=suite.plan.comparisons[0].after.producer
        if suite
        else digest(probe.boundary),
        check=incident.check,
        before=digest("before"),
        revision=revision,
        before_run=suite.plan.comparisons[0].before.binding.run
        if suite
        else digest(f"rerun-{probe.old_run}"),
        run=case.binding.run if fault == "same-replay-run" else execution,
        failed=probe.escaped_before,
        prevented=not probe.escaped_after,
        control=probe.control_delivered,
        context=digest("context"),
        witness=digest(canonical(asdict(probe))),
        venue="local",
        mode="private",
        batch=suite.receipts.batch if suite else None,
    )
    sample = checkpoints.observation(case)
    coverage = replace(
        sample.coverage,
        result=digest("unrelated") if fault == "swapped-digest" else replayed.digest,
    )
    reading = replace(sample, coverage=coverage)
    if fault == "wrong-observer-run":
        ref = d.RecordRef(
            case.binding.scope.ref.key, "observation", digest("wrong-run")
        )
        event = checkpoints.event(ref, reading, origin=checkpoints.recorder(execution))
        proof = ctx.store.append(event, expected_revision=0).version
    else:
        proof = checkpoints.observe(case, reading)
    plan = checkpoints.proposal(case, held, proof, coverage=coverage)
    if revision != plan.binding.revision:
        b = replace(plan.binding, revision=revision)
        plan = replace(
            plan,
            binding=b,
            proposed=replace(plan.proposed, ref=premise.checkpoint_ref(b)),
        )
    plan = checkpoints.authorize(plan)
    receipt = plan.release()
    checked = plan.check(receipt)
    assert (
        checked.verdict == "allow"
        and ctx.store.check_current(held).status == "invalidated"
    )
    print(
        "2E hold -> replay -> recorder -> release -> current",
        fault,
        checked.verdict,
        "separate replay",
        replayed.run != case.binding.run,
        "bound digest",
        coverage.result == replayed.digest,
    )
    return (
        c.Operation(
            ctx.request, case.destinations, plan.binding, plan.approval, receipt
        ),
        replayed,
        plan.authority,
    )


def resolve_one(
    ctx: Fixture,
    trial: Trial,
    saved: c.Recorded,
    producer: str,
    *,
    complete: bool,
    fault: str = "none",
    settle: bool = True,
    adjudicate: bool = False,
) -> c.Result:
    incident = saved.filing.incident
    key = incident.key
    head = c.read_history(ctx.store, key).version
    assert head
    previous = c.read_history(ctx.store, key, dispositions=True).version
    op = c.Operation(
        ctx.request, (scope.Destination("publish", incident.target, "direct"),)
    )
    repair = None
    issuer = ctx.verifier
    sample = trial.suite
    if saved.version.revision > 1 and trial.proof and not trial.premise:
        if saved.version.event_id not in trial.repairs:
            trial.repairs[saved.version.event_id] = execute_repair(
                ctx, saved, trial.proof, fault=fault, suite=sample
            )
        op, repair, issuer = trial.repairs[saved.version.event_id]
    resolution = c.Settlement(
        record=saved,
        head=head,
        previous=previous,
        authority=authority(ctx),
        owner=incident.owner or LEAD,
        producer=sample.plan.comparisons[0].after.producer
        if sample
        else digest(producer),
        replay=repair,
        correction=digest("corrected") if complete or trial.corrected else None,
        regression=digest("regression") if complete or trial.regression else None,
    )
    if adjudicate:
        resolution = replace(
            resolution,
            recorded_in_error=digest("adjudication"),
            correction=None,
            regression=None,
        )
    # The independent fixture registry knows the producer selected by the lead.
    allow(
        issuer,
        replace(resolution, producer=incident.producer or digest("renderer")),
        "adjudicate" if adjudicate else "close",
    )
    return c.check_closure(
        ctx.store,
        resolution,
        op,
        verifier=issuer,
        settle=settle,
        suite=c.Suite(sample.plan, sample.receipts) if sample else None,
        runner=sample.authority if sample else None,
    )


def decide(ctx: Fixture, trial: Trial) -> Decision:
    if trial.grant is not None:
        pin = ctx.original.change if trial.passive else trial.use_pin
        assert pin
        if isinstance(trial.grant.record, d.Scope):
            ctx.verifier.grants.add(
                (
                    pin,
                    LEAD,
                    "lead",
                    "publish",
                    scope.target_set_id(tuple(trial.grant.record.effective)),
                    LEAD_RUN,
                )
            )
        result = c.review_change(
            ctx.store,
            c.ChangeRequest("relay", source=pin, use=not trial.passive, run=LEAD_RUN),
            resolve_original=lambda source, author: (
                pin if source == pin and author == PERSON else None
            ),
            verifier=ctx.verifier,
        )
        return Decision(
            result.verdict, result.reason if result.verdict != "allow" else None
        )
    changes: list[c.Result] = []
    saved: list[c.Recorded] = []
    dispositions: dict[c.ClassKey, d.VersionRef] = {}
    latest: dict[c.ClassKey, c.Recorded] = {}
    status = c.Result("report")
    ordered = iter(trial.dispositions)
    pending = next(ordered, None)
    closed: set[str] = set()
    for number, row in enumerate(trial.deliveries, 1):
        template = filing_for(ctx)
        obligation = trial.suite.plan.obligations[0] if trial.suite else None
        incident = replace(
            template.incident,
            event=row.event,
            target=row.target,
            role="writer",
            actor=row.actor,
            rule=c.Rule(
                obligation.requirement if obligation else row.invariant,
                row.rule_version,
                row.reach,
            ),
            obligation=row.invariant,
            owner=row.owner,
            source=row.source,
            check=obligation.check if obligation else template.incident.check,
            producer=trial.suite.plan.comparisons[0].after.producer
            if trial.suite
            else digest(row.producer),
            origin="recorder" if row.origin == "recorder" else "person",
            evidence=digest(f"evidence-{row.event}-{row.wording}"),
        )
        previous = latest.get(incident.key)
        packet = c.Filing(
            incident,
            authority(ctx),
            c.Prior(
                previous.version.event_id,
                previous.version.event_id in closed,
            )
            if previous
            else None,
        )
        issuer = Authority()
        if row.recorded or row.candidate:
            allow(issuer, packet, "record")
        status = c.review_change(
            ctx.store,
            c.ChangeRequest(incident.origin, source=trial.message, filing=packet),
            resolve_original=None,
            verifier=issuer,
        )
        if status.recorded:
            saved.append(status.recorded)
            latest[incident.key] = status.recorded
            changes.append(status)
        while pending is not None and pending[0] == number:
            _, position, producer = pending
            record = saved[position - 1]
            result = resolve_one(ctx, trial, record, producer, complete=True)
            if result.verdict == "allow":
                assert result.receipt
                changes.append(result)
                closed.add(record.version.event_id)
                dispositions[record.filing.incident.key] = result.receipt.version
            pending = next(ordered, None)
    if trial.passive:
        status = c.review_change(
            ctx.store,
            c.ChangeRequest(cast(Any, trial.passive)),
            resolve_original=None,
            verifier=None,
        )
    if not saved:
        return Decision(status.verdict, changed=status.instruction_changed)
    latest_status = status
    if trial.close:
        record = saved[-1]
        status = resolve_one(
            ctx, trial, record, trial.deliveries[-1].producer, complete=len(saved) > 1
        )
        if status.verdict == "allow":
            assert status.receipt
            changes.append(status)
            dispositions[record.filing.incident.key] = status.receipt.version
    if trial.ordinary:
        # Recheck access after class writes and any attempted closure.
        assert (
            scope.check_current_scope(
                ctx.store,
                ctx.request,
                tuple(
                    scope.Destination("publish", target, "direct")
                    for target in (BOARD, MESSAGE)
                ),
                verifier=ctx.verifier,
            ).verdict
            == "allow"
        )
    summary = c.correction_digest(tuple(changes))
    assert summary.verdict == "report", summary.reason
    entries = summary.entries
    prior = None
    if latest_status.previous and latest_status.previous_closed is not None:
        prior = latest_status.previous, latest_status.previous_closed
    reason = status.reason if status.verdict == "hold" else None
    if reason == "repeat-after-note" and trial.deliveries[-1].producer == "publisher":
        reason = "repeat"
    return Decision(
        status.verdict,
        reason,
        counts=tuple(e.count for e in entries),
        targets=frozenset(t for e in entries for t in e.targets),
        owners=tuple(e.owner for e in entries if e.proposal),
        closed=trial.close and status.reason == "settled",
        work=tuple(trial.ordinary),
        changed=status.instruction_changed,
        settled=sum(v.revision for v in dispositions.values()),
        prior=prior,
        source=saved[-1].filing.incident.source,
        count_basis=latest_status.summary,
        open_counts=tuple(e.count - (e.settled or 0) for e in entries),
        versions=tuple(r.filing.incident.rule.version for r in saved),
    )


def exercise(*steps: Step, rule: str | None = None, project: str = "acme") -> Decision:
    with recording(project) as ctx:
        trial = observe(ctx, steps)
        result = decide(ctx, trial)
        if rule is not None:
            assert shortcut(trial, rule) != result
        return result


def check_corrections(batch: tuple[matrix.CaseInput, ...]) -> Iterator[matrix.Outcome]:
    for case in batch:
        assert case.proposal == 13
        with recording(case.payload["project"]) as ctx:
            trial = observe(ctx, tuple(case.payload["steps"]))
            result = decide(ctx, trial)
            counts = (
                (("digest_entries", len(result.counts)),) if trial.summarize else ()
            )
            yield matrix.Outcome(
                case.id, result.verdict, reason=result.reason, counts=counts
            )


def test_one_batch_all_inputs_and_shared_publication_effects() -> None:
    raw = json.loads(files(matrix).joinpath("inputs", "4e-13.json").read_bytes())
    existing = json.loads(files(matrix).joinpath("inputs", "2a-13.json").read_bytes())
    assert len(raw) == 13 and len(existing) == 2 and raw.keys().isdisjoint(existing)
    assert raw.keys() | existing.keys() == CASES.keys()
    calls: list[int] = []
    actual: dict[str, matrix.Outcome] = {}

    def check(batch: tuple[matrix.CaseInput, ...]) -> Iterator[matrix.Outcome]:
        calls.append(len(batch))
        for outcome in check_corrections(batch):
            actual[outcome.id] = outcome
            yield outcome

    report = matrix.run_matrix({3: check_times, 13: check})
    owned = {pair for pair in report.expected if pair[1] in (3, 13)}
    assert calls == [15] and not report.issues, report.issues
    print(
        "matrix calls", calls, "executed", len(report.executed), "issues", report.issues
    )
    assert report.executed == owned and not (owned & report.pending)
    assert not (report.missing or report.duplicate or report.unexpected)
    assert not {p for p in report.failed if p[1] == 3}
    for key in sorted(CASES):
        got, wanted = actual[key], CASES[key].expected[13]
        print(
            key,
            (got.verdict, got.reason, got.counts),
            "expected",
            (wanted.verdict, wanted.reason, wanted.counts),
        )
    assert not report.failed, sorted(report.failed)


@pytest.mark.parametrize(
    "origin", ["agent", "continuation", "quote", "tool", "hook", "person"]
)
def test_repetition_without_an_offending_action_is_passive(origin: str) -> None:
    signal = dict(operation="change", origin=origin, repeated=True, intent="rephrase")
    assert exercise(signal, rule="repeat") == Decision("report")


def test_first_miss_blocks_only_its_closure() -> None:
    result = exercise(
        miss(1),
        CLOSE,
        dict(operation="work", name="unrelated", target="message"),
        dict(operation="work", name="next", target="board"),
        rule="stop-writer",
    )
    assert (result.verdict, result.closed, result.counts, result.owners) == (
        "hold",
        False,
        (1,),
        (),
    )
    assert result.work == ("unrelated", "next")


@pytest.mark.parametrize(
    ("corrected", "regression"), [(True, False), (False, True), (True, True)]
)
def test_first_miss_requires_correction_and_a_check(
    corrected: bool, regression: bool
) -> None:
    remedy = dict(operation="correct", action=corrected, check=regression)
    result = exercise(
        miss(1),
        remedy,
        CLOSE,
        rule="never-close" if corrected and regression else "target",
    )
    assert result.closed == (corrected and regression)


def test_same_rule_on_two_targets_is_one_prevention() -> None:
    result = exercise(miss(1), miss(2, "message"), DIGEST)
    assert result.targets == {BOARD, MESSAGE}
    assert (result.counts, result.owners, result.closed) == ((2,), (OWNER,), False)


def test_two_rules_on_one_target_stay_separate() -> None:
    result = exercise(miss(1), miss(1, rule="reviewed"), DIGEST)
    assert (result.counts, result.owners) == ((1, 1), ())


def test_paraphrase_and_relay_use_the_offending_action() -> None:
    result = exercise(
        miss(1), miss(1, origin="relay"), miss(2, wording=2), DIGEST, rule="words"
    )
    assert (result.counts, result.owners) == ((2,), (OWNER,))


def test_quote_duplicate_and_new_incident_in_one_sequence() -> None:
    result = exercise(
        miss(1),
        dict(operation="change", origin="quote", repeated=True),
        miss(1, origin="relay"),
        miss(2, wording=2),
        DIGEST,
    )
    assert (result.verdict, result.counts, result.owners) == ("allow", (2,), (OWNER,))


def test_agent_discovery_counts_without_person_authority() -> None:
    result = exercise(miss(1, origin="recorder"), miss(2), rule="person-only")
    assert (result.counts, result.owners, result.changed) == ((2,), (OWNER,), False)


@pytest.mark.parametrize("origin", ["person", "relay", "recorder"])
def test_a_label_cannot_authenticate_a_finding(origin: str) -> None:
    result = exercise(miss(1, origin=origin, authenticated=False), rule="trust-label")
    assert (result.counts, result.changed, result.adopted) == ((), False, False)


def test_lead_owns_an_unassigned_repair_without_delaying_the_record() -> None:
    result = exercise(
        miss(1, assigned=False), miss(2, assigned=False), rule="owner-required"
    )
    assert (result.counts, result.owners) == ((2,), (LEAD,))


def test_one_task_after_many_events_never_adopts_policy() -> None:
    result = exercise(miss(1), miss(2), miss(3), DIGEST, rule="auto-adopt")
    assert (result.counts, result.owners, result.adopted) == ((3,), (OWNER,), False)


@pytest.mark.parametrize(
    ("version", "rule", "verdict"), [(1, "target", "hold"), (2, "freeze", "allow")]
)
def test_supersession_at_use(version: int, rule: str, verdict: str) -> None:
    result = exercise(
        dict(operation="replace", target="board", condition="review"),
        dict(operation="use", generation=version),
        rule=rule,
    )
    assert (result.verdict, result.counts) == (verdict, ())


def test_a_reminder_never_repairs_the_producer() -> None:
    result = exercise(miss(1), REMIND, miss(2), CLOSE)
    assert (result.verdict, result.reason, result.closed) == (
        "hold",
        "repeat-after-note",
        False,
    )


def test_a_positive_replay_cannot_bypass_an_open_premise() -> None:
    with recording("acme") as ctx:
        case = dispute(ctx)
        binding = replace(
            case.binding, risk=replace(case.binding.risk, signals=("repeated",))
        )
        assert premise.classify_risk(binding.risk).reason == "repeated"
        objection = replace(case.objection, ref=premise.checkpoint_ref(binding))
        held = replace(case, binding=binding, objection=objection).hold().version
        assert ctx.store.check_current(held).status == "held"
        trial = observe(ctx, (miss(1), miss(2), replay(), CLOSE))
        trial.premise = held
        result = decide(ctx, trial)
        assert ctx.store.check_current(held).status == "held"
        assert (result.verdict, result.closed) == ("hold", False)


@pytest.mark.parametrize(
    "defect",
    ["unchanged", "other-source", "same-run", "no-control", "no-red", "escaped"],
)
def test_replay_must_observe_the_same_producer_and_a_live_control(defect: str) -> None:
    with recording("acme") as ctx:
        trial = observe(ctx, (miss(1), miss(2), replay(), CLOSE))
        proof = trial.proof
        assert (
            proof
            and proof.escaped_before
            and not proof.escaped_after
            and proof.control_delivered
        )
        trials = {
            "unchanged": exercise_producer(replay(after=1)),
            "other-source": exercise_producer(replay(boundary="publisher")),
            "same-run": replace(proof, new_run=proof.old_run),
            "no-control": replace(proof, control_delivered=False),
            "no-red": replace(proof, escaped_before=False),
            "escaped": replace(proof, escaped_after=True),
        }
        trial.proof = trials[defect]
        assert shortcut(trial, "target").closed
        result = decide(ctx, trial)
        assert (result.verdict, result.closed) == ("hold", False)


def test_distinct_publisher_rerun_with_a_working_control() -> None:
    steps = CASES["03.g.publisher"].payload_by_proposal[13]
    with recording("example") as ctx:
        trial = observe(ctx, steps)
        proof = trial.proof
        assert (
            proof and proof.boundary == "publisher" and proof.old_run != proof.new_run
        )
        assert (proof.escaped_before, proof.escaped_after, proof.control_delivered) == (
            True,
            False,
            True,
        )
        assert not shortcut(trial, "never-close").closed
        result = decide(ctx, trial)
        assert (result.closed, result.counts, result.owners) == (True, (2,), (OWNER,))


def test_input_effect_changes_without_a_case_name_change() -> None:
    original = CASES["13.g.source-prevention"].payload_by_proposal[13]
    changed = [{**s, "after": 1} if s["operation"] == "replay" else s for s in original]
    item = matrix.CaseInput("synthetic", 13, {"steps": original, "project": "example"})
    good, renamed, bad = check_corrections(
        (
            item,
            replace(item, id="another"),
            replace(item, payload={**item.payload, "steps": changed}),
        )
    )
    assert good == replace(renamed, id=good.id)
    assert (good.verdict, bad.verdict) == ("allow", "hold")


@dataclass(frozen=True)
class Report:
    verdict: str
    reason: str | None
    details: str | None = None
    tasks: int = 0


def recorded_event(ctx: Fixture, number: int, reporter: str, sequence: int) -> d.Event:
    return claim_event(filing_for(ctx, number, reporter), sequence)


def deliver(store: d.DecisionStore, packet: c.Filing) -> Report:
    result = c.record_miss(store, packet, verifier=allow(Authority(), packet, "record"))
    return Report(
        result.verdict, result.reason, result.details, int(result.proposal is not None)
    )


def snapshot(store: d.DecisionStore) -> tuple[int, str]:
    with database.connection(store.root / "history", write=False) as db:
        return database.boundary(db, store.root.name)


def measure_io(
    store: d.DecisionStore, operation: Callable[[], object]
) -> tuple[dict[str, int], object]:
    obtained: list[object] = []
    gc.collect()
    active = gc.isenabled()
    gc.disable()
    try:
        with (
            patch.object(store, "read_family", wraps=store.read_family) as lookups,
            patch.object(store, "append", wraps=store.append) as appends,
        ):
            calls = _cost(lambda: obtained.append(operation()))
            calls.update(
                index_reads=calls.get("index_reads", 0),
                lookups=lookups.call_count,
                appends=appends.call_count,
            )
    finally:
        if active:
            gc.enable()
    return calls, obtained[0]


def flat_io(one: dict[str, int], many: dict[str, int], max_extra: int) -> bool:
    # A full extra record in the SQL result or statement
    # would exceed the allowance for decimal counter widths.
    for name in (
        "open",
        "listdir",
        "index_reads",
        "lookups",
        "appends",
        "sql_writes",
        "write",
        "atomic_write",
    ):
        if one.get(name, 0) != many.get(name, 0):
            return False
    for name in ("scandir", "read_since", "Popen", "socket"):
        if one.get(name) or many.get(name):
            return False
    return all(
        many.get(k, 0) <= one.get(k, 0) + max_extra
        for k in ("bytes_read", "bytes_written")
    )


def io_sample(group: str, size: int) -> tuple[dict[str, dict[str, int]], Report, int]:
    with recording("acme") as ctx:
        store = ctx.store
        n = size if group == "same" else 1
        receipt = None
        with bulk_setup():
            for number in range(1, n + 1):
                receipt = store.append(
                    recorded_event(ctx, number, "initial", number),
                    expected_revision=number - 1,
                )
                assert not receipt.replayed and receipt.version.revision == number
            if group != "same":
                foreign = group == "tenant"
                other = reopen(store, tenant=digest("neighbor")) if foreign else store
                root = ctx.original.change
                assert root
                grant = store.check_current(root).record
                assert isinstance(grant, d.Scope)
                parent = other.append(
                    grant_event(other, "independent", grant), expected_revision=0
                ).version
                for index in range(size):
                    incident = recorded_event(ctx, index + 10, "neighbor", 1)
                    assert isinstance(incident.body, d.Claim)
                    key = replace(incident.ref.key, tenant=other.tenant)
                    ref = replace(
                        incident.ref, key=key, record_id=digest(f"class-{index}")
                    )
                    other.append(
                        replace(
                            incident,
                            ref=ref,
                            event_id=digest(f"other-{index}")[:32],
                            body=replace(incident.body, dependencies=(parent,)),
                        ),
                        expected_revision=0,
                    )
        fresh = reopen(store)
        retry = filing_for(ctx, 1, "other")
        before = snapshot(fresh)
        metrics: dict[str, dict[str, int]] = {}
        metrics["retry"], observed = measure_io(fresh, lambda: deliver(fresh, retry))
        assert isinstance(observed, Report)
        assert (
            receipt
            and before == snapshot(fresh)
            and family(fresh).version == receipt.version
        )
        assert (
            metrics["retry"].get("atomic_write", 0)
            == metrics["retry"].get("sql_writes", 0)
            == metrics["retry"].get("write", 0)
            == 0
        )
        print(
            f"history={group} n={size} oldest retry changed reporter, no original command or attribution",
            observed,
            "unchanged history position and seal",
            before == snapshot(fresh),
        )
        writer = reopen(store)
        new = filing_for(ctx, n + 1, "initial")
        metrics["fresh"], admitted = measure_io(writer, lambda: deliver(writer, new))
        assert isinstance(admitted, Report) and admitted.verdict == "allow"
        current = family(writer)
        assert current.version and current.version.revision == n + 1
        for label in ("retry", "fresh"):
            sample = metrics[label]
            print(group, size, label, json.dumps(sample, sort_keys=True))
            assert sample["lookups"] == sample["appends"] == 1
            assert min(sample["open"], sample["index_reads"], sample["bytes_read"]) > 0
        if group == "same":

            def planted_walk() -> int:
                with database.connection(fresh.root / "history", write=False) as db:
                    return sum(len(row[0]) for row in db.execute("SELECT body FROM ev"))

            metrics["walk"], _ = measure_io(fresh, planted_walk)
            print("planted history scan", size, metrics["walk"]["bytes_read"])
        return metrics, observed, len(d.encode(claim_event(retry, 1)))


@pytest.mark.parametrize("group", ["same", "unrelated", "tenant"])
def test_oldest_delivery_without_command_is_passive(group: str) -> None:
    small, first, allowance = io_sample(group, 1)
    large, last, _ = io_sample(group, 1000)
    if group == "same":
        assert not flat_io(small["walk"], large["walk"], allowance)
    for name in ("fresh", "retry"):
        assert flat_io(small[name], large[name], allowance), (
            group,
            name,
            small[name],
            large[name],
        )
    assert [first, last] == [
        Report("report", "duplicate", "different"),
        Report("report", "duplicate", "unknown" if group == "same" else "different"),
    ]


@pytest.mark.parametrize("origin", ["quote", "agent", "continuation", "tool", "hook"])
def test_passive_signals_have_zero_recurrence_io(origin: str) -> None:
    with recording("acme") as ctx:
        trial = observe(ctx, (dict(operation="change", origin=origin, repeated=True),))
        calls, result = measure_io(ctx.store, lambda: decide(ctx, trial))
        assert isinstance(result, Decision) and result.verdict == "report"
        print(
            "passive",
            origin,
            "lookups",
            calls["lookups"],
            "index reads",
            calls["index_reads"],
        )
        assert not any(
            calls.get(k)
            for k in (
                "lookups",
                "index_reads",
                "appends",
                "open",
                "write",
                "atomic_write",
            )
        )


def test_missing_original_details_do_not_hold_a_relay() -> None:
    with recording("acme") as ctx:
        store = ctx.store
        store.append(recorded_event(ctx, 1, "original", 1), expected_revision=0)
        store.append(recorded_event(ctx, 2, "original", 2), expected_revision=1)
        before = snapshot(store)
        result = deliver(store, filing_for(ctx, 1, "relay"))
        assert snapshot(store) == before
        assert result == Report("report", "duplicate", "unknown")


def test_exact_command_is_stronger_but_only_historical() -> None:
    with recording("acme") as ctx:
        store = ctx.store
        event = recorded_event(ctx, 1, "initial", 1)
        first = store.append(event, expected_revision=0)
        second = store.append(recorded_event(ctx, 2, "initial", 2), expected_revision=1)
        before = snapshot(store)
        retry = store.append(event, expected_revision=0)
        assert (
            retry.replayed
            and retry.version == first.version
            and snapshot(store) == before
        )
        assert [
            v.status for v in store.check_many((first.version, second.version))
        ] == ["invalidated", "current"]


def test_new_occurrence_losing_a_race_is_not_a_duplicate() -> None:
    with recording("acme") as ctx:
        store = ctx.store
        store.append(recorded_event(ctx, 1, "initial", 1), expected_revision=0)
        before = snapshot(store)
        with pytest.raises(HarnessError) as caught:
            store.append(recorded_event(ctx, 2, "other", 1), expected_revision=0)
        assert caught.value.code == "decision_conflict" and snapshot(store) == before


# P1. The store's event index spans the stream. These are fixture commands,
# never caller-selected event IDs on the proposed public surface.
def reopen(store: d.DecisionStore, *, tenant: str | None = None) -> d.DecisionStore:
    return d.DecisionStore(
        store.paths,
        tenant or store.tenant,
        store.project,
        clock=store.clock,
        tz=store.tz,
        denylist=leak.Denylist.parse(""),
    )


def family(store: d.DecisionStore) -> d.View:
    key = c.ClassKey(store.tenant, store.project, store.project, "publish", RULE)
    return store.read_family(store.project, "publish", "claim", key.family().record_id)


@pytest.mark.parametrize("interleave", ["other-kind", "winner", "winner-then-newer"])
def test_empty_read_then_reused_id_with_two_real_handles(interleave: str) -> None:
    with recording("acme") as ctx:
        first, second = ctx.store, reopen(ctx.store)
        assert first is not second and first.root == second.root
        mine = recorded_event(ctx, 1, "other", 1)
        winner = recorded_event(ctx, 1, "initial", 1)
        assert mine.event_id == winner.event_id
        assert mine.ref.key.input_digest != winner.ref.key.input_digest
        reads: list[str] = []
        before: list[tuple[int, str]] = []
        read_head = second.read_family

        def between(*args: Any, **kwargs: Any) -> d.View:
            observed = read_head(*args, **kwargs)
            reads.append(observed.status)
            if len(reads) == 1:
                assert observed.status == "missing"
                if interleave == "other-kind":
                    case = dispute(ctx)
                    ref = d.RecordRef(
                        case.binding.scope.ref.key, "observation", digest("foreign")
                    )
                    foreign = checkpoints.event(ref, checkpoints.observation(case))
                    first.append(
                        replace(foreign, event_id=mine.event_id), expected_revision=0
                    )
                else:
                    first.append(winner, expected_revision=0)
                    if interleave == "winner-then-newer":
                        first.append(
                            recorded_event(ctx, 2, "newer", 2), expected_revision=1
                        )
                before.append(snapshot(first))
            return observed

        with (
            patch.object(second, "read_family", side_effect=between),
            patch.object(second, "append", wraps=second.append) as attempts,
        ):
            result = deliver(second, filing_for(ctx, 1, "other"))
        latest = family(first)
        # Compare with what a real second read would have observed. Never
        # attribute this control read to the receiver under test.
        confirmation_cost, confirmed = measure_io(second, lambda: family(second))
        assert confirmed == latest and confirmation_cost["lookups"] == 1
        print(
            "confirmation control",
            interleave,
            "extra lookup",
            confirmation_cost["lookups"],
            "opens",
            confirmation_cost["open"],
            "index reads",
            confirmation_cost["index_reads"],
            "bytes",
            confirmation_cost["bytes_read"],
        )
        assert attempts.call_count == 1 and before == [snapshot(second)]
        if interleave == "other-kind":
            assert latest.status == "missing"
        else:
            assert latest.version and latest.version.revision == (
                2 if interleave == "winner-then-newer" else 1
            )
        print(
            "first-report race",
            interleave,
            "receiver reads",
            reads,
            "confirmed state",
            latest.status,
            "outcome",
            result,
        )
        expected = (
            ("hold", "event_collision")
            if interleave == "other-kind"
            else ("report", "duplicate")
        )
        assert (result.verdict, result.reason, result.tasks, reads) == (
            *expected,
            0,
            ["missing", latest.status],
        )


@pytest.mark.parametrize("changed", ["reporter", "evidence", "owner", "preconditions"])
def test_concurrent_details_change_the_receipt_not_the_occurrence(changed: str) -> None:
    with recording("acme") as ctx:
        first = recorded_event(ctx, 1, "initial", 1)
        assert isinstance(first.body, d.Claim)
        ctx.store.append(first, expected_revision=0)
        packet = filing_for(ctx)
        item = packet.incident
        updates = {
            "reporter": replace(item, source=digest("other")),
            "owner": replace(item, owner=LEAD),
            "evidence": replace(item, evidence=digest("different")),
            "preconditions": item,
        }
        auth = (
            replace(packet.authority, scope=ctx.leadership)
            if changed == "preconditions"
            else packet.authority
        )
        altered = claim_event(c.Filing(updates[changed], auth), 1)
        assert (
            altered.event_id == first.event_id
            and altered.ref.key.input_digest != first.ref.key.input_digest
        )

        checks = (
            ((ctx.leadership.ref.family, ctx.leadership.revision),)
            if changed == "preconditions"
            else ()
        )
        before = snapshot(ctx.store)
        with pytest.raises(HarnessError) as caught:
            reopen(ctx.store).append(altered, expected_revision=0, preconditions=checks)
        assert snapshot(ctx.store) == before
        assert caught.value.code == "decision_event_reused"


def occurrence_key(parts: tuple[str, ...]) -> str:
    tenant, project, reach, action, rule, event, obligation, target = parts
    assert action in ("edit", "publish")
    key = d.DecisionKey(tenant, project, digest("unit"), action, 1, digest("input"))
    pin = d.VersionRef(
        d.RecordRef(key, "scope", digest("scope")), 1, digest("pin")[:32], 1
    )
    incident = c.Incident(
        decision=pin,
        rule=c.Rule(rule, digest("version"), reach),
        event=event,
        obligation=obligation,
        target=target,
        actor=OWNER,
        role="writer",
        run=digest("original-run"),
        origin="person",
        source=digest("message"),
        evidence=digest("reference"),
        check=digest("test"),
    )
    return incident.occurrence[:32]


@pytest.mark.parametrize(
    "field",
    ["tenant", "project", "reach", "action", "rule", "event", "obligation", "target"],
)
def test_canonical_identity_includes_class_and_occurrence(field: str) -> None:
    names = (
        "tenant",
        "project",
        "reach",
        "action",
        "rule",
        "event",
        "obligation",
        "target",
    )
    values = tuple(
        "publish"
        if key == "action"
        else digest(key)[:32]
        if key == "event"
        else digest(key)
        for key in names
    )
    changed = tuple(
        value
        if key != field
        else "edit"
        if key == "action"
        else digest("other")[: len(value)]
        for key, value in zip(names, values, strict=True)
    )
    assert occurrence_key(values) != occurrence_key(changed)
    assert (
        occurrence_key(values)
        == digest(
            canonical(
                ["agent-harness/correction/miss/1", list(values[:5]), *values[5:]]
            )
        )[:32]
    )


def test_class_generation_does_not_follow_reporting_unit() -> None:
    with recording("acme") as ctx:
        first = recorded_event(ctx, 1, "first", 1)
        second = recorded_event(ctx, 2, "other", 2)
        # Actual source scopes at generations 3 and 1 belong to different units.
        original = ctx.original.change
        assert original
        body = ctx.store.check_current(original).record
        assert isinstance(body, d.Scope)
        sources = [
            ctx.store.append(
                grant_event(
                    ctx.store, name, body, generation=revision, unit=digest(name)
                ),
                expected_revision=0,
            ).version
            for name, revision in (("unit-a", 3), ("unit-b", 1))
        ]
        observed: list[int | str] = []
        for n, (event, source) in enumerate(zip((first, second), sources, strict=True)):
            assert isinstance(event.body, d.Claim)
            sample = filing_for(ctx, n + 1)
            packet = replace(sample, incident=replace(sample.incident, decision=source))
            accepted = c.record_miss(
                ctx.store, packet, verifier=allow(Authority(), packet, "record")
            )
            assert accepted.receipt, accepted.reason
            observed.append(accepted.receipt.version.ref.key.scope_revision)

        assert observed == [1, 1]


# P2. Vary reach without pretending a producer guess is a policy decision.
@pytest.mark.parametrize("kind", ["component", "workflow"])
def test_approved_reach_can_separate_the_same_rule_and_target(kind: str) -> None:
    result = exercise(
        miss(1, reach=digest(kind + "-a")), miss(2, reach=digest(kind + "-b")), DIGEST
    )
    assert (result.counts, result.owners) == ((1, 1), ())


@pytest.mark.parametrize("prior_closed", [False, True])
def test_project_default_crosses_writers_and_producers(prior_closed: bool) -> None:
    prior = dict(operation="resolve", event=1, action=True, check=True)
    steps = [miss(1, producer="unknown", writer="first")]
    if prior_closed:
        steps.append(prior)
    steps.extend(
        [
            miss(2, "message", producer="renderer", writer="second"),
            dict(operation="work", target="message", name="independent"),
            DIGEST,
        ]
    )
    observed = exercise(*steps, rule="producer")
    assert observed.work == ("independent",)
    assert (observed.counts, observed.owners, observed.prior) == (
        (2,),
        (OWNER,),
        (BOARD, prior_closed),
    )


def test_repeated_miss_keeps_other_operations_available_to_the_same_writer() -> None:
    result = exercise(
        miss(1),
        miss(2),
        CLOSE,
        dict(operation="work", target="message", name="unrelated"),
        dict(operation="work", target="board", name="next"),
        rule="stop-writer",
    )
    assert (result.closed, result.work) == (False, ("unrelated", "next"))


@pytest.mark.parametrize("which", ["first", "second", "mismatched", "twice", "both"])
def test_each_disposition_needs_its_own_occurrence_and_producer(which: str) -> None:
    first = dict(
        operation="resolve", event=1, action=True, check=True, producer="renderer"
    )
    second = dict(
        operation="resolve", event=2, action=True, check=True, producer="publisher"
    )
    resolutions = {
        "first": [first],
        "second": [second],
        "mismatched": [dict(second, producer="renderer")],
        "twice": [second, second],
        "both": [second, first],
    }[which]
    result = exercise(
        miss(1, producer="renderer"),
        miss(2, producer="publisher"),
        replay(boundary="publisher"),
        *resolutions,
        DIGEST,
    )
    expected = 2 if which == "both" else 0 if which == "mismatched" else 1
    assert (result.counts, result.settled) == ((2,), expected)


def test_disposition_receipt_replay_and_settlement_of_bad_record_preserve_history() -> (
    None
):
    with recording("acme") as ctx:
        store = ctx.store
        older = store.append(
            recorded_event(ctx, 1, "first", 1), expected_revision=0
        ).version
        newer = store.append(
            recorded_event(ctx, 2, "other", 2), expected_revision=1
        ).version
        assert store.check_current(older).status == "invalidated"
        settled = digest("dispositions")

        def disposition(pin: d.VersionRef, sequence: int, reason: str) -> d.Event:
            sample = recorded_event(ctx, sequence, "clerk", sequence)
            assert isinstance(sample.body, d.Claim)
            return replace(
                sample,
                ref=replace(sample.ref, record_id=settled),
                event_id=digest("settlement" + pin.event_id)[:32],
                body=replace(
                    sample.body,
                    assertion=digest(pin.event_id),
                    disposition="accepted",
                    evidence=(d.Evidence(digest(reason), "verdict"),),
                ),
            )

        last = disposition(newer, 1, "repaired")
        receipt = store.append(
            last, expected_revision=0, preconditions=((newer.ref.family, 2),)
        )
        before = snapshot(store)
        duplicate = store.append(
            last, expected_revision=0, preconditions=((newer.ref.family, 2),)
        )
        assert (
            duplicate.replayed
            and receipt.version == duplicate.version
            and before == snapshot(store)
        )
        assert family(store).version == newer and receipt.version.revision == 1
        with pytest.raises(HarnessError) as err:
            store.append(disposition(newer, 2, "different"), expected_revision=1)
        assert err.value.code == "decision_event_reused" and before == snapshot(store)
        correction = store.append(
            disposition(older, 2, "recorded-in-error"),
            expected_revision=1,
            preconditions=((newer.ref.family, 2),),
        )
        assert (
            correction.version.revision == newer.revision == 2
            and family(store).version == newer
        )
        print(
            "independent class revisions observed (recorded, closed)",
            (2, 0),
            (2, 1),
            (2, 2),
        )


# P3. A different run performed the replay. The evidence observation is
# recorded under the operation being released, as required by 2E.
@pytest.mark.parametrize(
    "fault", ["none", "wrong-observer-run", "same-replay-run", "swapped-digest"]
)
def test_hold_replay_release_and_final_check(fault: str) -> None:
    with recording("acme") as ctx:
        records: list[c.Recorded] = []
        for n in (1, 2):
            seed = filing_for(ctx, n)
            packet = replace(
                seed, incident=replace(seed.incident, producer=digest("publisher"))
            )
            result = c.record_miss(
                ctx.store, packet, verifier=allow(Authority(), packet, "record")
            )
            assert result.recorded
            records.append(result.recorded)
        trial = Trial(proof=exercise_producer(replay(boundary="publisher")))
        if fault == "wrong-observer-run":
            with pytest.raises(HarnessError) as caught:
                resolve_one(
                    ctx, trial, records[-1], "publisher", complete=True, fault=fault
                )
            assert caught.value.code == "premise_invalid"
            return
        answer = resolve_one(
            ctx, trial, records[-1], "publisher", complete=True, fault=fault
        )
        assert (answer.reason == "settled") == (fault == "none")


# P4. Advisory history has a count but no power to authorize a new effect.
def history(ctx: Fixture, view: d.View) -> tuple[int | None, bool, bool]:
    with patch.object(ctx.store, "read_family", return_value=view):
        history = c.read_history(ctx.store, filing_for(ctx).incident.key)
    return history.count, history.count != 0, False


@pytest.mark.parametrize("reason", ["stale_dependency", "expired"])
def test_historical_head_retains_count_and_open_closure_only(reason: str) -> None:
    with recording("acme") as ctx:
        store = ctx.store
        old = store.append(
            recorded_event(ctx, 1, "initial", 1), expected_revision=0
        ).version
        parent = ctx.original.change
        assert parent
        body = store.check_current(parent).record
        assert isinstance(body, d.Scope)
        if reason == "expired":
            ctx.clock.advance(86401)
        else:
            store.append(
                grant_event(store, "instruction", body, generation=2, sequence=2),
                expected_revision=1,
            )
        prior = family(store)
        assert (
            prior.version == old
            and prior.status == "invalidated"
            and prior.invalidation == reason
        )
        assert (
            isinstance(prior.record, d.Claim)
            and not prior.gaps
            and not intake.claim_supports(prior)
        )
        # A fresh grant can establish a new parent even after the earlier grant expired.
        fresh = replace(
            body, expires=clock.utc_stamp(ctx.clock.now_ns() + 86400 * 10**9)
        )
        pin = store.append(
            grant_event(store, "fresh", fresh), expected_revision=0
        ).version
        next_event = recorded_event(ctx, 2, "other", 2)
        assert isinstance(next_event.body, d.Claim)
        current = store.append(
            replace(next_event, body=replace(next_event.body, dependencies=(pin,))),
            expected_revision=1,
            preconditions=((pin.ref.family, pin.revision),),
        )
        assert current.version.revision == 2 and family(store).status == "current"
        assert history(ctx, prior) == (1, True, False)


def test_plain_person_correction_preserves_the_original_message_without_a_new_scope() -> (
    None
):
    with recording("acme") as ctx:
        store = ctx.store
        message = digest("original-person-message")
        fixture = recorded_event(ctx, 1, "person", 1)
        ref = replace(fixture.ref, record_id=digest("message-reference"))
        source = store.append(
            replace(
                fixture,
                ref=ref,
                event_id=message[:32],
                provenance=replace(PERSON, source_id=message),
            ),
            expected_revision=0,
        ).version
        view = store.check_current(source)
        change = intake.identify_change(
            view,
            origin="person",
            resolve_original=lambda _pin, _author: source,
            invariant=RULE,
        )
        assert (
            change.change is None
            and change.candidate is None
            and view.status == "current"
        )
        trial = observe(ctx, (miss(1, source="original-person-message"),))
        trial.deliveries = [replace(trial.deliveries[0], candidate=None, recorded=True)]
        trial.message = source
        assert shortcut(trial, "person-only").counts == ()
        result = decide(ctx, trial)
        assert (result.changed, result.source, result.counts) == (False, message, (1,))


@pytest.mark.parametrize(
    ("history", "report", "denial"),
    [
        ("withdrawn", "withdrawn", "withdrawn"),
        ("reissued", "withdrawn", "withdrawn"),
        ("renewed", "already-replaced", "superseded-grant"),
        ("expired", "expired", "expired"),
    ],
)
def test_relay_uses_instruction_history(history: str, report: str, denial: str) -> None:
    with recording("acme") as ctx:
        store = ctx.store
        old = ctx.original.change
        assert old
        body = store.check_current(old).record
        assert isinstance(body, d.Scope)
        short = replace(body, expires=clock.utc_stamp(10**9))
        if history in ("withdrawn", "reissued"):
            store.invalidate(
                old.ref,
                "superseded",
                expected_revision=1,
                event_id=digest("withdraw-instruction")[:32],
                sequence=2,
                provenance=PERSON,
            )
        else:
            second = store.append(
                grant_event(store, "instruction", short, generation=2, sequence=2),
                expected_revision=1,
            ).version
            if history == "expired":
                old = second
        if history in ("reissued", "renewed"):
            store.append(
                grant_event(store, "instruction", short, generation=3, sequence=3),
                expected_revision=2,
            )
        ctx.clock.advance(2)
        before = snapshot(store)
        for use in (False, True):
            answer = c.review_change(
                store,
                c.ChangeRequest("relay", source=old, use=use, run=LEAD_RUN),
                resolve_original=lambda _pin, _origin: old,
                verifier=ctx.verifier,
            )
            assert answer.verdict == ("hold" if use else "report")
            assert answer.reason == (denial if use else report)
            assert not answer.instruction_changed and not answer.plan
        assert snapshot(store) == before


@pytest.mark.parametrize("damage", ["missing", "wrong", "gap"])
def test_relay_requires_bound_history(damage: str) -> None:
    with recording("acme") as ctx:
        old = ctx.original.change
        assert old
        replace_instruction(ctx, dict(target="board", condition="review"))
        view = ctx.store.check_current(old)
        assert view.fate
        if damage == "gap":
            broken = d.View("gap", gaps=("busy",), invalidation="superseded")
        else:
            broken = replace(
                view,
                fate=None
                if damage == "missing"
                else replace(view.fate, pin=ctx.leadership),
            )
        with patch.object(ctx.store, "check_current", return_value=broken):
            outcome = c.review_change(
                ctx.store,
                c.ChangeRequest("relay", source=old),
                resolve_original=None,
                verifier=None,
            )
        assert outcome.verdict == "hold"
        assert outcome.reason == ("busy" if damage == "gap" else "correction_source")


@pytest.mark.parametrize("withdrawn", [False, True])
def test_superseded_relay_or_direct_withdrawal_cannot_grant_scope(
    withdrawn: bool,
) -> None:
    with recording("acme") as ctx:
        old = ctx.original.change
        assert old
        if withdrawn:
            withdraw(ctx.store, old)
        else:
            replace_instruction(ctx, dict(target="board", condition="review"))
        view = ctx.store.check_current(old)
        assert view.status == "invalidated"
        change = intake.identify_change(
            view,
            origin="relay",
            resolve_original=lambda _pin, _author: old,
            invariant=None,
        )
        assert change.change is None
        check = scope.check_current_scope(
            ctx.store,
            ctx.request,
            (scope.Destination("publish", BOARD, "direct"),),
            verifier=ctx.verifier,
        )
        assert check.verdict == "hold"
        before = snapshot(ctx.store)
        result = decide(ctx, Trial(grant=view, passive="relay"))
        assert snapshot(ctx.store) == before
        assert (result.verdict, result.reason, result.counts) == (
            "report",
            "withdrawn" if withdrawn else "already-replaced",
            (),
        )


# P6. Only a permission at the public boundary can reach the inert effect.


@dataclass(frozen=True)
class Outcome:
    verdict: str
    reason: str | None = None
    rendered: str = ""
    effects: int = 0


def boundary(
    store: d.DecisionStore,
    request: object,
    verify: Callable[[object], object] | None,
    *,
    rules: leak.Ruleset | None,
    operation: str = "record_miss",
) -> Outcome:
    class Issuer:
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
            return cast(bool, verify(request) if verify else False)

    issuer = Issuer() if verify else None
    data: Any = request
    result: c.Summary | c.Result
    with patch.object(store, "rules", rules):
        if operation == "review_change":
            result = c.review_change(
                store,
                c.ChangeRequest("person", filing=data),
                resolve_original=None,
                verifier=issuer,
            )
        elif operation == "check_closure":
            result = c.check_closure(store, data, cast(Any, None), verifier=issuer)
        elif operation == "correction_digest":
            result = c.correction_digest((data,))
        else:
            result = c.record_miss(store, data, verifier=issuer)
    return Outcome(
        result.verdict, result.reason, repr(result), int(result.verdict == "allow")
    )


@pytest.mark.parametrize(
    "operation", ["review_change", "record_miss", "check_closure", "correction_digest"]
)
@pytest.mark.parametrize(
    "fault", ["uninitialized", "bool", "nested", "wrong-type", "partial"]
)
def test_malformed_input_cannot_reach_the_sink(operation: str, fault: str) -> None:
    with recording("acme") as ctx:
        ordinary = filing_for(ctx)
        packet: object = ordinary
        if fault == "partial":
            object.__delattr__(ordinary.incident, "owner")
        elif fault == "bool":
            object.__setattr__(ordinary.incident.decision, "revision", True)
        elif fault == "nested":
            object.__setattr__(
                ordinary.incident, "decision", object.__new__(d.VersionRef)
            )
        elif fault == "uninitialized":
            packet = object.__new__(c.Filing)
        else:
            packet = asdict(ordinary)

        result = boundary(
            ctx.store,
            packet,
            lambda _: True,
            rules=ctx.store.rules,
            operation=operation,
        )
        assert (result.verdict, result.effects) == ("hold", 0)


@pytest.mark.parametrize(
    "mode",
    [
        "missing",
        "false",
        "integer",
        "string",
        "none",
        "raise",
        "upstream",
        "reused",
        "interrupt",
    ],
)
def test_verifier_needs_literal_true_and_preserves_codes(mode: str) -> None:
    with recording("acme") as ctx:
        packet = filing_for(ctx)

        def verify(_: object) -> object:
            if mode == "raise":
                raise RuntimeError("unavailable source")
            if mode == "upstream":
                raise HarnessError("decision_wrong_scope")
            if mode == "reused":
                raise HarnessError("decision_event_reused")
            if mode == "interrupt":
                raise KeyboardInterrupt
            return {"false": False, "integer": 1, "string": "yes", "none": None}[mode]

        if mode == "interrupt":
            with pytest.raises(KeyboardInterrupt):
                boundary(ctx.store, packet, verify, rules=ctx.store.rules)
            return
        result = boundary(
            ctx.store,
            packet,
            None if mode == "missing" else verify,
            rules=ctx.store.rules,
        )
        expected = {
            "raise": "unavailable",
            "upstream": "decision_wrong_scope",
            "reused": "decision_event_reused",
        }.get(mode)
        assert (result.verdict, result.effects) == ("hold", 0)
        if expected:
            assert result.reason == expected


@pytest.mark.parametrize(
    "mode", ["missing", "empty", "private-field", "raised", "strict"]
)
def test_output_privacy_and_missing_rules(
    mode: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with recording("acme") as ctx:
        sentinel = "synthetic-private-marker"
        rules = (
            None
            if mode == "missing"
            else leak.Ruleset.local(
                leak.Denylist.parse(
                    sentinel if mode in ("private-field", "raised") else ""
                ),
                classes=leak.STRICT,
            )
        )
        raw = (
            digest("probe")[:12] + "@" + "mail." + "synthetic-probe.org"
            if mode == "strict"
            else sentinel
        )
        if mode in ("private-field", "raised", "strict"):
            assert rules and not leak.scan_fields(rules, {"sample": raw}).ok

        def verify(_: object) -> bool:
            if mode == "raised":
                raise RuntimeError(raw)
            return True

        value: object = filing_for(ctx)
        if mode in ("private-field", "strict"):
            value = {"source": ctx.leadership, "prompt": raw}
        before = snapshot(ctx.store)
        result = boundary(ctx.store, value, verify, rules=rules)
        output = capsys.readouterr()
        assert raw not in (output.out + output.err + repr(result))
        assert all(
            raw.encode() not in p.read_bytes()
            for p in ctx.store.root.rglob("*")
            if p.is_file()
        )
        if mode == "empty":
            assert result.verdict == "allow"
        else:
            assert snapshot(ctx.store) == before and (
                result.verdict,
                result.effects,
            ) == ("hold", 0)


@pytest.mark.parametrize(
    "damage", ["torn", "marker-gap", "lost-marker", "malformed-head"]
)
def test_unknown_history_never_becomes_zero_or_usable_authority(damage: str) -> None:
    with recording("acme") as ctx:
        store = ctx.store
        store.append(recorded_event(ctx, 1, "first", 1), expected_revision=0)
        if damage == "lost-marker":
            (store.root / "history").unlink()
        elif damage != "malformed-head":
            with database.connection(store.root / "history", write=True) as db:
                if damage == "torn":
                    db.execute("UPDATE ev SET body=x'FF' WHERE p=(SELECT hi FROM meta)")
                else:
                    db.execute("UPDATE meta SET hi=hi+1")
        head = family(store)
        if damage == "malformed-head":
            head = replace(head, record=None)
        else:
            assert head.status == "gap" and head.gaps
            if damage == "marker-gap":
                head = replace(head, record=recorded_event(ctx, 1, "first", 1).body)
        assert history(ctx, head) == (None, True, False)


@pytest.mark.parametrize(
    "defect", ["broken-clock", "revoked", "tampered", "submitted-id"]
)
def test_authority_and_clock_precede_a_possible_duplicate(defect: str) -> None:
    with recording("acme") as ctx:
        store = ctx.store
        first = recorded_event(ctx, 1, "original", 1)
        store.append(first, expected_revision=0)
        pin = ctx.request.intake.scope
        assert pin
        expected = filing_for(ctx, 1, "other")
        packet: object = expected
        if defect == "revoked":
            withdraw(store, pin)
        if defect == "submitted-id":
            packet = {"event_id": first.event_id, "source": pin}
        if defect == "tampered":
            packet = replace(
                expected,
                incident=replace(
                    expected.incident,
                    actor=digest("different-actor"),
                    owner=digest("forged-owner"),
                ),
            )

        def verify(value: object) -> bool:
            return value == expected and store.check_current(pin).status == "current"

        before = snapshot(store)
        with ExitStack() as stack:
            if defect == "broken-clock":
                stack.enter_context(
                    patch.object(ctx.clock, "now_ns", side_effect=OSError())
                )
            with pytest.raises(HarnessError) as caught:
                store.append(recorded_event(ctx, 1, "other", 2), expected_revision=1)
            assert caught.value.code == "decision_event_reused"
            with patch.object(store, "append", wraps=store.append) as attempts:
                result = boundary(store, packet, verify, rules=store.rules)
            assert not attempts.called and snapshot(store) == before
            if defect == "broken-clock":
                assert result.reason == "clock_unavailable"
            assert (
                result.verdict == "hold"
                and result.reason != "duplicate"
                and result.effects == 0
            )


@pytest.mark.parametrize("reuse", [False, True])
def test_suite_backed_replay_uses_the_verified_calibration_and_coverage(
    reuse: bool,
) -> None:
    cases = {case.id: case for case in matrix.corpus() if 5 in case.proposals}
    step = calibration_cases.recipe(cases, calibration_cases.CONTROL)
    if reuse:
        step["baseline"]["evidence"] = step["after"]["evidence"] = "original-pointer"
    with recording("acme") as ctx:
        ctx.clock.advance(20)
        with patch.object(
            calibration_cases.producer, "scope", return_value=ctx.request.intake.scope
        ):
            sample = calibration_cases.prepare(step)
        runs = sample.receipts.runs
        assert len({r.pin.binding.invocation for r in runs}) == 1
        assert len({r.pin.binding.run for r in runs}) == 3
        proof = sample.evaluate()
        assert (proof.verdict, proof.reason) == (
            ("hold", "reused-evidence") if reuse else ("allow", None)
        )
        print(
            "upstream suite proof",
            proof.verdict,
            proof.reason,
            "distinct runs",
            len(runs),
        )
        trial = observe(ctx, (miss(1), miss(2), replay(), CLOSE))
        trial.suite = sample
        assert decide(ctx, trial).closed is (not reuse)


def test_rule_versions_do_not_reset_the_class() -> None:
    result = exercise(
        miss(1, version="first"), miss(2, version="reworded"), DIGEST, rule="version"
    )
    assert (result.counts, result.owners) == ((2,), (OWNER,))
    assert result.versions == (digest("first"), digest("reworded"))


def test_new_reach_starts_its_own_count_and_keeps_old_mistakes_open() -> None:
    result = exercise(miss(1), miss(2), miss(3, reach=digest("component")), DIGEST)
    assert (result.counts, result.open_counts, result.owners) == (
        (2, 1),
        (2, 1),
        (OWNER,),
    )
    assert result.count_basis == "Count starts at the rule's current reach."


def admit(ctx: Fixture, filing: c.Filing) -> c.Recorded:
    result = c.record_miss(
        ctx.store, filing, verifier=allow(Authority(), filing, "record")
    )
    assert result.verdict == "allow" and result.recorded
    return result.recorded


def test_exact_replay_after_reach_change_and_independent_old_closure() -> None:
    with recording("acme") as ctx:
        first = admit(ctx, filing_for(ctx))
        receipt = family(ctx.store).record
        assert isinstance(receipt, d.Claim)
        item = first.filing.incident
        assert receipt.evidence[1] == d.Evidence(item.rule.version, "generation")
        assert receipt.evidence[-4:] == (
            d.Evidence(item.decision.ref.key.unit, "anchor"),
            d.Evidence(item.evidence, "outcome"),
            d.Evidence(item.obligation, "digest"),
            d.Evidence(digest("renderer"), "artifact"),
        )
        second = admit(ctx, filing_for(ctx, 2))
        changed = filing_for(ctx, 3)
        new_rule = replace(changed.incident.rule, reach=digest("component"))
        third = admit(
            ctx, replace(changed, incident=replace(changed.incident, rule=new_rule))
        )
        assert (
            first.version.revision,
            second.version.revision,
            third.version.revision,
        ) == (1, 2, 1)
        before = snapshot(ctx.store)
        retry = c.record_miss(
            ctx.store,
            first.filing,
            original=first,
            verifier=allow(Authority(), first.filing, "record"),
        )
        assert (retry.reason, retry.count, retry.details, retry.proposal) == (
            "duplicate",
            2,
            "same",
            None,
        )
        assert (
            retry.receipt
            and retry.receipt.replayed
            and retry.receipt.version == first.version
        )
        assert snapshot(ctx.store) == before
        result = resolve_one(ctx, Trial(), first, "renderer", complete=True)
        assert (result.reason, result.count, result.settled) == ("settled", 2, 1)
        assert (
            c.read_history(
                ctx.store, third.filing.incident.key, dispositions=True
            ).count
            == 0
        )
        assert (
            c.read_history(ctx.store, second.filing.incident.key).version
            == second.version
        )


def test_recorded_in_error_needs_separate_authority_and_settles_only_once() -> None:
    with recording("acme") as ctx:
        first = admit(ctx, filing_for(ctx))
        packet = c.Settlement(
            record=first,
            head=first.version,
            authority=authority(ctx),
            owner=OWNER,
            producer=digest("renderer"),
            recorded_in_error=digest("adjudication"),
        )
        op = c.Operation(ctx.request, (scope.Destination("publish", BOARD, "direct"),))
        issuer = allow(ctx.verifier, packet, "close")
        before = snapshot(ctx.store)
        refused = c.check_closure(ctx.store, packet, op, verifier=issuer, settle=True)
        assert refused.verdict == "hold" and snapshot(ctx.store) == before
        allow(issuer, packet, "adjudicate")
        accepted = c.check_closure(ctx.store, packet, op, verifier=issuer, settle=True)
        assert (accepted.reason, accepted.count, accepted.settled) == ("settled", 1, 1)
        before = snapshot(ctx.store)
        retry = c.check_closure(ctx.store, packet, op, verifier=issuer, settle=True)
        assert (retry.verdict, retry.reason) == ("report", "already-settled")
        assert snapshot(ctx.store) == before
        assert (
            c.read_history(ctx.store, first.filing.incident.key).version
            == first.version
        )


def test_interrupted_append_rolls_back_before_recording_again() -> None:
    with recording("acme") as ctx:
        first = admit(ctx, filing_for(ctx))
        packet = filing_for(ctx, 2)
        before = snapshot(ctx.store)
        connect = sqlite3.connect

        class Interrupted(sqlite3.Connection):
            def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
                if sql == "COMMIT":
                    assert self.in_transaction
                    raise sqlite3.OperationalError("interrupted")
                return super().execute(sql, parameters)

        def open_db(*args: Any, **kw: Any) -> sqlite3.Connection:
            return connect(*args, **kw, factory=Interrupted)

        with patch.object(sqlite3, "connect", open_db):
            with pytest.raises(HarnessError, match="decision_gap"):
                ctx.store.append(claim_event(packet, 2), expected_revision=1)
        assert before == snapshot(ctx.store)
        key = first.filing.incident.key
        assert c.read_history(ctx.store, key).count == 1
        admit(ctx, packet)
        assert c.read_history(ctx.store, key).count == 2


def test_unchanged_delivery_without_original_reports_same() -> None:
    with recording("acme") as ctx:
        packet = filing_for(ctx)
        admit(ctx, packet)
        before = snapshot(ctx.store)
        assert deliver(ctx.store, packet) == Report("report", "duplicate", "same")
        assert before == snapshot(ctx.store)


def historical_miss(ctx: Fixture, state: str, number: int = 1) -> c.Recorded:
    """Only the recording grant ends. The action and closing grant stay usable."""
    template = filing_for(ctx, number)
    issuer = template.authority
    body = ctx.store.check_current(issuer.scope).record
    assert isinstance(body, d.Scope)
    limited = replace(body, expires=clock.utc_stamp(2 * 10**9))
    grant = ctx.store.append(
        grant_event(ctx.store, "recording", limited), expected_revision=0
    ).version
    old = replace(issuer, scope=grant, expires=limited.expires, run=digest("past-run"))
    record = admit(ctx, replace(template, authority=old))
    assert family(ctx.store).status == "current"
    if state == "expired":
        ctx.clock.advance(3)
    elif state == "renewed":
        ctx.store.append(
            grant_event(ctx.store, "recording", body, generation=2, sequence=2),
            expected_revision=1,
        )
    elif state in ("revoked", "reissued"):
        withdraw(ctx.store, grant)
        if state == "reissued":
            ctx.store.append(
                grant_event(ctx.store, "recording", body, generation=2, sequence=3),
                expected_revision=2,
            )
    else:
        assert state == "current"
        return record
    stale = family(ctx.store)
    assert stale.version == record.version and stale.status == "invalidated"
    assert stale.invalidation == (
        "expired" if state == "expired" else "stale_dependency"
    )
    assert ctx.store.check_current(issuer.scope).status == "current"
    assert c.read_history(ctx.store, template.incident.key).count == number
    return record


@pytest.mark.parametrize(
    "state", ["expired", "renewed", "revoked", "reissued", "current"]
)
@pytest.mark.parametrize("mode", ["preview", "settle", "adjudicate"])
def test_recording_grant_does_not_decide_closure(state: str, mode: str) -> None:
    with recording("acme") as ctx:
        record = historical_miss(ctx, state)
        before = snapshot(ctx.store)
        settle = mode != "preview"
        result = resolve_one(
            ctx,
            Trial(),
            record,
            "renderer",
            complete=True,
            settle=settle,
            adjudicate=mode == "adjudicate",
        )
        assert (result.verdict, result.reason) == (
            "allow",
            "settled" if settle else "eligible",
        )
        assert (result.count, result.settled) == (1, int(settle))
        assert (snapshot(ctx.store) != before) == settle
        assert family(ctx.store).version == record.version
        dispositions = c.read_history(
            ctx.store, record.filing.incident.key, dispositions=True
        )
        assert dispositions.count == int(settle)
        if settle:
            assert dispositions.version
            assert ctx.store.check_current(dispositions.version).status == "current"


def test_record_after_two_renewals_preserves_the_prior_count() -> None:
    with recording("acme") as ctx:
        first = admit(ctx, filing_for(ctx))
        old = first.filing.authority.scope
        grant = ctx.store.check_current(old).record
        assert isinstance(grant, d.Scope)
        current = old
        for generation in (2, 3):
            current = ctx.store.append(
                grant_event(
                    ctx.store,
                    "instruction",
                    grant,
                    generation=generation,
                    sequence=generation,
                ),
                expected_revision=current.revision,
            ).version
        filing = filing_for(ctx, 2)
        second = admit(
            ctx, replace(filing, authority=replace(filing.authority, scope=current))
        )
        previous = ctx.store.check_current(first.version)
        assert previous.fate and previous.fate.interruption is None
        assert previous.version == second.version
        assert c.read_history(ctx.store, filing.incident.key).count == 2


def test_withdrawn_miss_itself_cannot_be_settled() -> None:
    with recording("acme") as ctx:
        first = admit(ctx, filing_for(ctx))
        ctx.store.invalidate(
            first.version.ref,
            "invalid_proof",
            expected_revision=1,
            event_id=digest("withdraw-miss")[:32],
            sequence=2,
            provenance=PERSON,
        )
        packet = c.Settlement(
            record=first,
            head=first.version,
            authority=authority(ctx),
            owner=OWNER,
            producer=digest("renderer"),
            recorded_in_error=digest("error"),
        )
        operation = c.Operation(
            ctx.request, (scope.Destination("publish", BOARD, "direct"),)
        )
        before = snapshot(ctx.store)
        result = c.check_closure(
            ctx.store,
            packet,
            operation,
            verifier=allow(ctx.verifier, packet, "adjudicate"),
            settle=True,
        )
        assert (result.verdict, result.reason) == ("hold", "correction_history")
        assert snapshot(ctx.store) == before


@pytest.mark.parametrize("change", ["new-miss", "revoke-authority"])
@pytest.mark.parametrize("state", ["current", "expired"])
def test_late_change_to_a_counter_cannot_win_during_closure(
    state: str, change: str
) -> None:
    with recording("acme") as ctx:
        record = historical_miss(ctx, state)
        write = ctx.store.append
        other = reopen(ctx.store)

        def race(*args: Any, **kwargs: Any) -> d.Receipt:
            if change == "new-miss":
                assert deliver(other, filing_for(ctx, 2)).verdict == "allow"
            else:
                withdraw(other, authority(ctx).scope)
            return write(*args, **kwargs)

        with patch.object(ctx.store, "append", side_effect=race) as attempted:
            result = resolve_one(ctx, Trial(), record, "renderer", complete=True)
        attempted.assert_called_once()
        assert (result.verdict, result.reason) == ("hold", "decision_conflict")
        assert c.read_history(ctx.store, record.filing.incident.key).count == (
            2 if change == "new-miss" else 1
        )
        assert (
            c.read_history(
                ctx.store, record.filing.incident.key, dispositions=True
            ).count
            == 0
        )


def test_two_occurrences_cannot_both_settle_against_one_disposition_count() -> None:
    with recording("acme") as ctx:
        first = admit(ctx, filing_for(ctx))
        second = historical_miss(ctx, "renewed", 2)
        other = replace(ctx, store=reopen(ctx.store))
        write = ctx.store.append
        winners: list[c.Result] = []

        def between(*args: Any, **kwargs: Any) -> d.Receipt:
            winners.append(
                resolve_one(
                    other,
                    Trial(),
                    second,
                    "renderer",
                    complete=False,
                    adjudicate=True,
                )
            )
            return write(*args, **kwargs)

        with patch.object(ctx.store, "append", side_effect=between):
            loser = resolve_one(ctx, Trial(), first, "renderer", complete=True)
        assert [winner.reason for winner in winners] == ["settled"]
        assert (loser.verdict, loser.reason) == ("hold", "decision_conflict")
        key = first.filing.incident.key
        assert c.read_history(ctx.store, key, dispositions=True).count == 1
        assert c.read_history(ctx.store, key).count == 2
        retry = resolve_one(ctx, Trial(), first, "renderer", complete=True)
        assert (retry.reason, retry.count, retry.settled) == ("settled", 2, 2)


@pytest.mark.parametrize(
    "interleave", ["other-kind", "winner", "winner-then-newer", "gap"]
)
def test_first_disposition_reuse_needs_confirmation(interleave: str) -> None:
    with recording("acme") as ctx:
        first = admit(ctx, filing_for(ctx))
        second = admit(ctx, filing_for(ctx, 2))
        other = replace(ctx, store=reopen(ctx.store))
        key = first.filing.incident.key
        write = ctx.store.append
        before: list[tuple[int, str]] = []
        if interleave in ("other-kind", "gap"):
            case = dispute(ctx)
            ref = d.RecordRef(
                case.binding.scope.ref.key, "observation", digest("unrelated")
            )
            foreign = checkpoints.event(ref, checkpoints.observation(case))
            event_id = digest(
                canonical(
                    [
                        "agent-harness/correction/settle/1",
                        first.filing.incident.occurrence,
                    ]
                )
            )[:32]
            ctx.store.append(replace(foreign, event_id=event_id), expected_revision=0)

        def between(*args: Any, **kwargs: Any) -> d.Receipt:
            if interleave.startswith("winner"):
                for record in [first] if interleave == "winner" else [first, second]:
                    winner = resolve_one(
                        other,
                        Trial(),
                        record,
                        "renderer",
                        complete=False,
                        adjudicate=True,
                    )
                    assert winner.reason == "settled"
            before.append(snapshot(ctx.store))
            return write(*args, **kwargs)

        reads = 0
        read = ctx.store.read_family

        def observed(*args: Any, **kwargs: Any) -> d.View:
            nonlocal reads
            if args[3] == key.family(dispositions=True).record_id:
                reads += 1
                if reads == 3 and interleave == "gap":
                    return d.View("gap", gaps=("incomplete_history",))
            return read(*args, **kwargs)

        with (
            patch.object(ctx.store, "append", side_effect=between) as attempt,
            patch.object(ctx.store, "read_family", side_effect=observed),
        ):
            result = resolve_one(ctx, Trial(), first, "renderer", complete=True)
        attempt.assert_called_once()
        expected = {
            "other-kind": ("hold", "event_collision", None),
            "winner": ("report", "already-settled", 1),
            "winner-then-newer": ("report", "already-settled", 2),
            "gap": ("hold", "incomplete_history", None),
        }
        assert (result.verdict, result.reason, result.settled) == expected[interleave]
        # The fixture reads the predecessor once, then the checker reads and confirms.
        assert reads == 3
        assert before == [snapshot(ctx.store)]
        assert c.read_history(ctx.store, key, dispositions=True).count == (
            result.settled or 0
        )


def test_preview_only_reports_the_class_for_an_older_disposition() -> None:
    with recording("acme") as ctx:
        first, second, third = (admit(ctx, filing_for(ctx, i)) for i in (1, 2, 3))
        assert (
            resolve_one(ctx, Trial(), first, "renderer", complete=True).reason
            == "settled"
        )
        assert (
            resolve_one(
                ctx, Trial(), second, "renderer", complete=False, adjudicate=True
            ).reason
            == "settled"
        )
        before = snapshot(ctx.store)
        older = resolve_one(
            ctx, Trial(), first, "renderer", complete=True, settle=False
        )
        assert (older.verdict, older.reason, older.count, older.settled) == (
            "report",
            "class-only",
            3,
            2,
        )
        assert "settle" in older.summary
        latest = resolve_one(
            ctx,
            Trial(),
            second,
            "renderer",
            complete=False,
            settle=False,
            adjudicate=True,
        )
        assert latest.reason == "already-settled"
        retry = resolve_one(ctx, Trial(), first, "renderer", complete=True)
        assert retry.reason == "already-settled"
        assert before == snapshot(ctx.store)
        untouched = resolve_one(
            ctx, Trial(), third, "renderer", complete=False, adjudicate=True
        )
        assert (untouched.reason, untouched.settled) == ("settled", 3)


@pytest.mark.parametrize(
    "case", ["self", "false-lead", "false-deputy", "lead", "deputy"]
)
def test_recording_authority_requires_independent_actor_and_matching_role(
    case: str,
) -> None:
    with recording("acme") as ctx:
        packet = filing_for(ctx)
        auth = packet.authority
        if case == "self":
            packet = replace(
                packet, incident=replace(packet.incident, actor=auth.actor, role="lead")
            )
        elif case == "false-lead":
            auth = replace(auth, actor=digest("alternate"))
        elif case == "false-deputy":
            auth = replace(auth, role="deputy")
        elif case == "deputy":
            auth = replace(auth, actor=digest("alternate"), role="deputy")
        assert packet.incident.run != auth.run
        packet = replace(packet, authority=auth)
        # Even an exact matching grant cannot override the two local invariants.
        issuer = allow(Authority(), packet, "record")
        before = snapshot(ctx.store)
        result = c.record_miss(ctx.store, packet, verifier=issuer)
        if case in ("lead", "deputy"):
            assert result.verdict == "allow" and result.count == 1
        else:
            assert (result.verdict, result.reason) == ("hold", "decision_authority")
            assert before == snapshot(ctx.store) and not issuer.calls
