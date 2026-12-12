"""Exercise real ordered events. Use independent sender and receiver scopes."""

from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, NamedTuple
from unittest.mock import Mock, patch

import pytest

from harness_core import clock, files, journal, markdown, matrix, publication, skills
from harness_core import decisions as d
from harness_core.checks import challenges, intake, premise
from harness_core.checks.challenges import Evidence, Link, Reread
from harness_core.decisions.storage import Index
from harness_core.errors import HarnessError

from . import test_claims as claims_fixture
from . import test_intake as primary
from . import test_premise as prior
from .scope_fixtures import Authority, scope_fixture, withdraw
from .test_intake import digest
from .test_journey import skip_fixture_flush, skip_fixture_sync


class Decision(NamedTuple):
    verdict: matrix.Verdict
    reason: str | None = None
    remedy: str | None = None


@dataclass(frozen=True)
class Exchange:
    call: claims_fixture.Call
    trail: primary.History
    request: intake.IntakeRequest
    selected: tuple[d.VersionRef, ...]
    sources: tuple[Evidence, ...]
    riskiest: d.VersionRef
    retest: Reread | None
    previous: d.VersionRef | None = None
    original: d.PremiseCheckpoint | None = None
    carried: tuple[Link, ...] = ()


@patch.object(files, "_sync", skip_fixture_sync)
@patch.object(Index, "flush", skip_fixture_flush)
def exchange(
    root: Path,
    *,
    project: str = "acme",
    before_edit: int = 3,
    submitted: tuple[int, ...] = (0, 1, 2),
    sources: tuple[int, ...] = (0, 1, 2),
    retest: int = 1,
    revise: bool = False,
    gap: bool = False,
    boundary: str = "acceptance",
    carry: str = "",
    carry_after: tuple[int, ...] = (7,),
    same_family: bool = False,
    fail: str = "",
    revise_last: bool = False,
    late_probe: str = "",
    exemption: dict[str, str] | None = None,
) -> Exchange:
    """One project stream, separate observers. Save the original before supersession."""
    tenant_project = digest(project)
    db = primary.store(root, tenant_project)

    generation = 1
    run = digest("prior-run") if carry == "run" else primary.RUN

    def put(
        name: str, record: d.Record, previous_pin: d.VersionRef | None = None
    ) -> d.VersionRef:
        event = primary.event(
            name, record, project=tenant_project, generation=generation
        )
        if previous_pin:
            event = replace(
                event,
                ref=replace(event.ref, record_id=previous_pin.ref.record_id),
                sequence=previous_pin.revision + 1,
            )
        return db.append(
            replace(event, provenance=replace(event.provenance, run=run)),
            expected_revision=previous_pin.revision if previous_pin else 0,
        ).version

    expiry = 10**9
    parent = put(
        "scope",
        replace(primary.SCOPE, expires=clock.utc_stamp(expiry))
        if carry == "run"
        else primary.SCOPE,
    )
    prior_runs: dict[d.VersionRef, str] = {}
    carried: list[Link] = []
    decisions: list[d.VersionRef] = []
    observed: list[Evidence] = []
    previous = original = effect = None

    def copy(name: str, pin: d.VersionRef) -> d.VersionRef:
        old = db.check_current(pin).record
        assert isinstance(old, d.PremiseCheckpoint | d.Observation)
        current = put(name, replace(old, parent=parent), pin if same_family else None)
        carried.append(Link(current, pin, old, prior_runs[old.parent]))
        return current

    def change_assignment(count: int) -> bool:
        """Switch after count original events. Replay the prefix only at final use."""
        nonlocal parent, generation, run
        if not carry or count not in carry_after:
            return False
        prior_runs[parent] = run
        run = primary.RUN
        if carry == "scope":
            generation += 1
            parent = put("scope", primary.SCOPE, parent)
        else:
            if carry == "run":
                assert isinstance(db.clock, clock.ManualClock)
                db.clock.set(expiry)
            parent = put("renewed", primary.SCOPE)
        if count != carry_after[-1]:
            return False
        for index, row in enumerate(observed):
            new_probe = copy(f"carried-probe-{index}", row.probe)
            decisions[index] = copy(f"carried-answer-{index}", row.decision)
            old_body = carried[-1].body
            assert isinstance(old_body, d.PremiseCheckpoint)
            observed[index] = replace(
                row,
                probe=new_probe,
                decision=decisions[index],
                checkpoint=premise.checkpoint_digest(replace(old_body, parent=parent)),
            )
        return True

    sentences = (
        "The caller holds the lock through the write.",
        "The destination belongs to the selected scope.",
        "The operation changes no deployed target."
        if exemption is not None
        else "The reader verifies the whole artifact.",
    )
    for i in (0, 1, 2, 0) if revise_last else (0, 1, 2):
        premise_text = sentences[i]
        if i == before_edit and effect is None:
            effect = put("effect", primary.observation(parent, "artifact"))
        name = f"decision-{i}"
        question = digest(f"counterexample-{i}")
        body = d.PremiseCheckpoint(
            parent,
            "approval",
            "edit",
            premise_text,
            question,
            digest(f"expected-{i}"),
            digest(f"source-{i}"),
            digest(f"bytes-{i}"),
            digest(f"observed-{i}"),
            "CONFIRMED",
            "proceed",
            primary.PIN,
        )
        if revise and i == 0 and not previous:
            original = replace(
                body,
                premise="A separate helper protects the write.",
                actual=digest("unprotected"),
                verdict="REFUTED",
                action_taken="withdraw",
            )
            previous = put(name, original)
            if revise_last:
                continue
        probe = put(
            f"evidence-{i}",
            replace(
                primary.observation(parent, "evidence"),
                coverage=d.Coverage(1, 1, body.expected, body.actual),
            ),
        )
        if change_assignment(2 * len(observed) + 1):
            probe = copy(f"split-probe-{i}", probe)
            body = replace(body, parent=parent)
        if revise and i == 0:
            assert previous
            next_event = primary.event("revised", body, project=tenant_project)
            decision = db.append(
                replace(
                    next_event,
                    provenance=replace(
                        next_event.provenance,
                        run=primary.RUN if fail == "other-run" else run,
                    ),
                    ref=replace(next_event.ref, record_id=previous.ref.record_id),
                    sequence=2,
                ),
                expected_revision=1,
            ).version
        else:
            decision = put(name, body)
        if i == 0 and late_probe == "answer":
            probe = put(
                "second-probe",
                replace(
                    primary.observation(parent, "evidence"),
                    coverage=d.Coverage(1, 1, body.expected, body.actual),
                ),
            )
        if i == 1:
            peer = primary.store(root, tenant_project)
            peer.append(
                primary.event(
                    "interleaved",
                    primary.observation(parent, "read"),
                    project=tenant_project,
                ),
                expected_revision=0,
            )
        decisions.append(decision)
        observed.append(
            Evidence(
                decision,
                probe,
                body.source,
                body.source_digest,
                body.actual,
                digest("r42"),
                question,
                premise.checkpoint_digest(body),
            )
        )

        change_assignment(2 * len(observed))
    if effect is None:
        effect = put("effect", primary.observation(parent, "artifact"))
    if late_probe == "effect":
        first = observed[0]
        record = db.check_current(first.probe).record
        assert isinstance(record, d.Observation)
        observed[0] = replace(first, probe=put("last-probe", record))
    if change_assignment(7):
        effect = copy("carried-effect", effect)
    measurements = tuple(
        put(subject, primary.observation(parent, subject))
        for subject in primary.SUBJECTS[2:]
    )
    sweep = put("sweep", primary.observation(parent, "ownership"))
    selected = tuple(decisions)
    offered = tuple(selected[i] for i in submitted)
    unresolved: tuple[d.VersionRef, ...] = ()
    if gap:
        pending = d.Claim(
            digest("pending"),
            "status",
            "gap",
            "written",
            ("read",),
            (),
            (parent,),
            "open",
            primary.LEAD,
        )
        unresolved = (put("open", pending),)
    claim = put(
        "claim",
        d.Claim(
            digest("proposed"),
            "status",
            "supported",
            "checked",
            ("read",),
            (d.Evidence(digest("artifact"), "outcome"),),
            (parent, *selected, effect, sweep, *unresolved),
            "pending",
            None,
        ),
    )
    trail = primary.History(
        db, parent, offered, effect, sweep, measurements, claim, unresolved
    )
    step, owner = claims_fixture.checked_handoff(trail)
    step["boundary"] = boundary
    if gap:
        step["rows"].append(
            {
                "target": "reports",
                "stage": "written",
                "intent": "gap",
                "pin": trail.unresolved[0],
            }
        )
    with claims_fixture.prepared(step, owner) as call:
        req = call.request
        assert req.intake and req.scope and req.intake.boundary == "handoff"
        check = None
        if boundary == "acceptance":
            tested = observed[retest]
            expected = db.check_current(tested.decision).record
            assert isinstance(expected, d.PremiseCheckpoint)
            test = replace(
                primary.observation(req.scope, "evidence"),
                role=req.role,
                runtime=req.intake.runtime,
                outcome=d.ObservationStatus.FAILED
                if fail == "failed"
                else d.ObservationStatus.UNMEASURED
                if fail == "empty"
                else d.ObservationStatus.OK,
                gaps=("failed",)
                if fail == "failed"
                else ("unmeasured",)
                if fail == "empty"
                else (),
                coverage=d.Coverage(0, 0, expected.expected, tested.actual)
                if fail == "empty"
                else d.Coverage(
                    1,
                    1,
                    digest("wrong") if fail == "inventory" else expected.expected,
                    digest("different") if fail == "contradicts" else tested.actual,
                ),
            )
            event = primary.event("reopened", test, project=tenant_project)
            reader = replace(
                event.provenance,
                run=req.run,
                source="file" if fail == "file" else "recorder",
            )
            probe = db.append(
                replace(
                    event,
                    ref=replace(event.ref, key=req.scope.ref.key),
                    provenance=reader,
                ),
                expected_revision=0,
            ).version
            check = Reread(tested, req.actor, req.run, probe)
            if fail == "withdrawn":
                withdraw(db, req.scope)
        return Exchange(
            call,
            trail,
            req.intake,
            selected,
            tuple(observed[i] for i in sources),
            selected[1],
            check,
            previous,
            original,
            tuple(carried),
        )


def intake_only(item: Exchange) -> Decision:
    result = primary.read(item.trail, item.request)
    reason = result.unmet[0] if result.unmet else None
    return Decision(result.verdict, reason, result.corrective_step)


def trusted(*args: object) -> bool:
    return True


def decide(
    item: Exchange, *, verify: Callable[..., object] | None = trusted
) -> Decision:
    call = item.call
    links = item.carried
    if item.previous and item.original:
        if prior_answer := next(
            (link for link in links if link.original.revision > 1), None
        ):
            revised, run = prior_answer.original, prior_answer.run
        else:
            revised = next(p for p in item.selected if p.revision > 1)
            run = item.request.run
        links += (Link(revised, item.previous, item.original, run),)
    request = (
        call.request
        if call.request.intake == item.request
        else replace(call.request, intake=item.request)
    )
    call = replace(call, request=request)
    step = challenges.Exchange(
        request=request,
        submission=call.submission,
        selected=item.selected,
        sources=item.sources,
        riskiest=item.riskiest,
        retest=item.retest,
        links=links,
    )
    result = challenges.check_challenges(
        call.db,
        step,
        grant_verifier=call.grants,
        rules=call.receiver.rules,
        resolver=call.resolve,
        verifier=call,
        presence=primary.presence(),
        verify=verify,
    )
    return Decision(result.verdict, result.reason, result.remedy)


def routine(kind: str) -> Decision:
    result = challenges.check_challenges(
        Mock(spec=d.DecisionStore), challenges.Routine(kind)
    )
    return Decision(result.verdict, result.reason, result.remedy)


@pytest.fixture(scope="module")
def sent(tmp_path_factory: pytest.TempPathFactory) -> Exchange:
    return exchange(tmp_path_factory.mktemp("sent"))


@pytest.fixture(scope="module")
def revised(tmp_path_factory: pytest.TempPathFactory) -> Exchange:
    return exchange(tmp_path_factory.mktemp("revised"), revise=True)


@pytest.mark.parametrize("kind", ["update", "question", "progress", "commit"])
def test_routine_requires_no_form_no_record_and_no_lookups(kind: str) -> None:
    with (
        patch.object(d.DecisionStore, "check_many") as read,
        patch.object(d.DecisionStore, "read_family") as family,
        patch.object(d.DecisionStore, "append") as write,
        patch.object(intake, "evaluate_intake", wraps=intake.evaluate_intake) as parse,
        patch.object(clock, "read_ns") as sample,
        patch.object(markdown, "spans") as spans,
        patch.object(publication, "check_author_time") as detector,
        patch.object(skills, "check") as lookup,
    ):
        result = routine(kind)
    assert not (sample.called or spans.called or detector.called or lookup.called)
    assert (
        result.verdict,
        read.call_count,
        family.call_count,
        write.call_count,
        parse.call_count,
    ) == ("allow", 0, 0, 0, 0)


def test_sender_can_submit_before_independent_acceptance(tmp_path: Path) -> None:
    item = exchange(tmp_path, boundary="handoff")
    assert item.retest is None and item.request.boundary == "handoff"
    assert decide(item) == Decision("allow")


def test_late_answers_cannot_be_repaired_by_a_later_report(tmp_path: Path) -> None:
    item = exchange(tmp_path, before_edit=0)
    assert all(v.position > item.trail.effect.position for v in item.selected)
    assert decide(item) == Decision("hold", "late", "inspect_effects")


@pytest.mark.parametrize("boundary", ["handoff", "acceptance"])
def test_missing_three_precedes_the_changed_claim_dependency(
    tmp_path: Path, boundary: str
) -> None:
    item = exchange(tmp_path, submitted=(0, 1), boundary=boundary)
    result = primary.read(item.trail, item.request)
    assert result.unmet[:2] == ("missing_three", "unbound_claim")
    assert item.call.check().reason == "missing_three"
    assert decide(item).reason == "missing-three"


@pytest.mark.parametrize(
    "which",
    ["source", "content", "actual", "revision", "question", "decision", "probe"],
)
def test_a_current_checkpoint_cannot_substitute_for_its_source(
    sent: Exchange, which: str
) -> None:
    a, b, c = sent.sources
    changed = replace(
        c, **{which: getattr(a, which) if which != "revision" else digest("other")}
    )
    assert changed != c
    item = replace(sent, sources=(a, b, changed))
    assert intake_only(item).verdict == "allow"
    assert decide(item).verdict == "hold", which


@pytest.mark.parametrize(
    "change",
    [
        "absent",
        "copied",
        "unselected",
        "different-order",
        "wrong-project",
        "same-position",
    ],
)
def test_prior_challenges_must_be_the_actual_selection(
    sent: Exchange, change: str
) -> None:
    a, b, c = sent.sources
    item = sent
    match change:
        case "absent":
            item = replace(sent, sources=(a, c))
        case "copied":
            item = replace(sent, sources=(a, a, a))
        case "unselected":
            item = replace(sent, selected=(a.decision, b.decision, sent.trail.claim))
        case "different-order":
            item = replace(sent, selected=tuple(reversed(sent.selected)))
        case "wrong-project":
            key = replace(c.probe.ref.key, project=primary.EXAMPLE)
            item = replace(
                sent,
                sources=(
                    a,
                    b,
                    replace(
                        c, probe=replace(c.probe, ref=replace(c.probe.ref, key=key))
                    ),
                ),
            )
        case "same-position":
            item = replace(
                sent,
                sources=(
                    a,
                    b,
                    replace(c, probe=replace(c.probe, position=c.decision.position)),
                ),
            )
        case _:
            raise AssertionError(change)
    assert intake_only(item).verdict == "allow"
    assert decide(item).verdict == "hold", change


@pytest.mark.parametrize(
    "change",
    [
        "absent",
        "same-actor",
        "same-run",
        "other-risk",
        "wrong-source",
        "sender-probe",
        "before-handoff",
    ],
)
def test_receiver_performs_its_own_riskiest_check(sent: Exchange, change: str) -> None:
    observed = sent.retest
    assert observed
    earlier, risky, _ = sent.sources
    assert observed.evidence == risky and risky.decision == sent.riskiest
    match change:
        case "absent":
            observed = None
        case "same-actor":
            observed = replace(observed, actor=sent.request.actor)
        case "same-run":
            observed = replace(observed, run=sent.request.run)
        case "other-risk":
            observed = replace(observed, evidence=earlier)
        case "wrong-source":
            observed = replace(
                observed, evidence=replace(risky, content=earlier.content)
            )
        case "sender-probe":
            observed = replace(observed, observation=risky.probe)
        case "before-handoff":
            observed = replace(
                observed,
                observation=replace(
                    observed.observation, position=sent.trail.sweep.position
                ),
            )
        case _:
            raise AssertionError(change)
    item = replace(sent, retest=observed)
    assert intake_only(item).verdict == "allow"
    assert decide(item).verdict == "hold", change


def test_recheck_may_observe_identical_bytes_in_another_run(sent: Exchange) -> None:
    assert sent.retest
    probe = sent.retest.observation
    original, new = sent.trail.db.check_many((sent.sources[1].probe, probe))
    assert isinstance(original.record, d.Observation) and isinstance(
        new.record, d.Observation
    )
    assert original.record.coverage == new.record.coverage
    assert (
        new.provenance
        and original.provenance
        and new.provenance.run != original.provenance.run
    )
    assert sent.trail.claim.position < probe.position
    assert decide(sent) == Decision("allow")


def test_authenticated_original_survives_a_superseded_head(revised: Exchange) -> None:
    assert revised.previous and revised.original
    first = revised.sources[0]
    old, proof, current = revised.trail.db.check_many(
        (revised.previous, first.probe, first.decision)
    )
    assert revised.previous.position < first.probe.position < first.decision.position
    assert (
        old.status == "invalidated" and old.version == current.version == first.decision
    )
    assert (
        old.record == current.record != revised.original and proof.status == "current"
    )
    assert (
        revised.original.verdict == "REFUTED"
        and revised.original.action_taken == "withdraw"
    )
    assert decide(revised) == Decision("allow")


@pytest.mark.parametrize(
    "fault",
    ["absent", "newer-body", "no-withdrawal", "unrelated", "stale-proof", "overlap"],
)
def test_supersession_is_never_an_authenticated_original(
    revised: Exchange, fault: str
) -> None:
    assert revised.previous and revised.original
    first, second, third = revised.sources
    item = revised
    match fault:
        case "absent":
            item = replace(item, original=None)
        case "newer-body":
            body = revised.trail.db.check_current(first.decision).record
            assert isinstance(body, d.PremiseCheckpoint)
            item = replace(item, original=body)
        case "no-withdrawal":
            item = replace(
                item, original=replace(revised.original, action_taken="investigate")
            )
        case "unrelated":
            item = replace(
                item, previous=replace(revised.previous, ref=second.decision.ref)
            )
        case "stale-proof":
            item = replace(
                item,
                sources=(
                    replace(first, probe=revised.trail.measurements[0]),
                    second,
                    third,
                ),
            )
        case "overlap":
            item = replace(item, previous=first.decision)
        case _:
            raise AssertionError(fault)
    assert intake_only(item).verdict == "allow"
    assert decide(item).verdict == "hold", fault


def test_narrower_claim_still_needs_its_source(tmp_path: Path) -> None:
    item = exchange(
        tmp_path,
        exemption={"applies_to": "deploy", "selected": "edit", "source": "workflow"},
    )
    assert decide(item).verdict == "allow"
    assert decide(replace(item, sources=item.sources[:2])).verdict == "hold"


@pytest.mark.parametrize("answer", [None, False, 1, "yes", "error", "unexpected"])
def test_untrusted_or_unavailable_verifier_is_never_proof(
    sent: Exchange, answer: object
) -> None:
    verify = Mock(return_value=answer)
    if answer == "error":
        verify.side_effect = HarnessError("decision_conflict")
    if answer == "unexpected":
        verify.side_effect = RuntimeError("unpublished marker")
    result = decide(sent, verify=verify if answer is not None else None)
    if answer == "error":
        assert result.reason == "decision_conflict"
    elif answer == "unexpected":
        assert result.reason == "unavailable" and "unpublished marker" not in repr(
            result
        )
    else:
        assert result.verdict == "hold"


def test_invalidated_dependency_during_verification(tmp_path: Path) -> None:
    item = exchange(tmp_path)
    probe = item.sources[-1].probe
    other = primary.store(tmp_path)

    def revoke(*args: object, **kwargs: object) -> bool:
        other.invalidate(
            probe.ref,
            expected_revision=probe.revision,
            event_id=digest("withdraw")[:32],
            sequence=2,
            provenance=primary.RECORDER,
            reason="intervening_change",
        )
        return True

    with patch.object(item.call.receiver, "verify", side_effect=revoke):
        result = decide(item)
    assert item.trail.db.check_current(probe).status == "invalidated"
    assert result.verdict == "hold"


@pytest.fixture(scope="module")
def released() -> Iterator[tuple[prior.Proposal, d.Receipt]]:
    with scope_fixture("acme", action="edit", targets=(prior.X,)) as trial:
        plan = prior.prepared(prior.dispute(trial))
        yield plan, plan.release()


def check(
    case: prior.Dispute,
    plan: prior.Proposal | None = None,
    receipt: d.Receipt | None = None,
    *,
    effect: d.VersionRef | None = None,
    covered: bool = True,
) -> premise.PremiseResult:
    step = challenges.Decision(
        request=case.request,
        destinations=case.destinations,
        binding=plan.binding if plan else case.binding,
        version=receipt.version if receipt else None,
        approval=plan.approval if plan else None,
        release_receipt=receipt,
        effect=effect,
        covered=covered,
    )
    return challenges.check_challenges(
        case.store, step, grant_verifier=plan.authority if plan else case.authority
    )


def preflight(plan: prior.Proposal, receipt: d.Receipt) -> Decision:
    result = check(plan.case, plan, receipt)
    return Decision(result.verdict, result.reason, result.remedy)


@patch.object(files, "_sync", skip_fixture_sync)
@patch.object(Index, "flush", skip_fixture_flush)
def single(
    *,
    phase: d.Phase = "edit",
    revise: bool = False,
    narrow: bool = False,
    step: dict[str, Any] | None = None,
    when: str = "pending",
) -> Decision:
    with scope_fixture("acme", action="edit", targets=(prior.X,)) as trial:
        case = prior.dispute(trial)
        binding = replace(
            case.binding, risk=replace(case.binding.risk, mapping="manual", phase=phase)
        )
        question = prior.checkpoint(
            binding.scope, phase=phase, disposition="withdraw" if revise else "hold"
        )
        if revise:
            question = replace(question, premise="A second owner protects the write")
        if narrow:
            question = replace(
                question,
                premise="No deployment occurs because this action only edits the selected file",
            )
        case = replace(
            case,
            binding=binding,
            objection=replace(
                case.objection, ref=premise.checkpoint_ref(binding), body=question
            ),
        )
        held = case.hold()
        assert check(case, receipt=held).verdict == "hold"
        coverage = None
        if step is not None:
            required, readings, reason = prior.packet(step, phase)
            try:
                coverage = premise.assess_proof(
                    required, readings, revision=digest(phase)
                )
            except HarnessError as failure:
                assert failure.code == "premise_invalid"
                refused = check(case, receipt=held)
                return Decision(
                    refused.verdict, reason if refused.verdict == "hold" else None
                )
        reading = prior.observation(case)
        if coverage:
            reading = replace(reading, coverage=coverage)

        def record_effect() -> d.VersionRef:
            return prior.observe(
                case, replace(reading, subject="artifact"), name="effect"
            )

        effect = record_effect() if when == "early" else None
        proof = prior.observe(case, reading)
        plan = prior.proposal(case, held.version, proof, coverage=coverage)
        if narrow:
            assert isinstance(plan.proposed.body, d.PremiseCheckpoint)
            body = replace(plan.proposed.body, premise=question.premise)
            plan = replace(
                plan,
                proposed=replace(plan.proposed, body=body),
                approval=replace(
                    plan.approval, proceed_digest=premise.checkpoint_digest(body)
                ),
            )
        plan = prior.authorize(plan)
        released = plan.release()
        assert held.version.position < proof.position < released.version.position
        if when == "after":
            effect = record_effect()
        checked = check(case, plan, released, effect=effect)
        return Decision(checked.verdict, checked.reason, checked.remedy)


@pytest.mark.parametrize("when", ["early", "pending", "after"])
@pytest.mark.parametrize("scenario", ["confirmed", "narrow", "revised"])
def test_one_actual_decision_is_checked_before_effect(scenario: str, when: str) -> None:
    actual = single(
        revise=scenario == "revised", narrow=scenario == "narrow", when=when
    )
    assert actual == (
        Decision("hold", "late", "inspect_effects")
        if when == "early"
        else Decision("allow")
    )


def test_uncovered_material_operation_is_still_refused(
    released: tuple[prior.Proposal, d.Receipt],
) -> None:
    plan, receipt = released
    assert check(plan.case, plan, receipt, covered=False) == premise.PremiseResult(
        "hold", "uncovered", "withhold_capability", True
    )


def test_nonmaterial_uses_the_ordinary_premise_path() -> None:
    with scope_fixture("example", action="edit", targets=(prior.X,)) as trial:
        case = prior.dispute(trial)
        risk = replace(
            case.binding.risk,
            mapping="manual",
            flows=("routine",),
            evidence="CONFIRMED",
        )
        assert not premise.classify_risk(risk).material
        ordinary = replace(case, binding=replace(case.binding, risk=risk))
        with patch.object(
            case.store, "read_family", wraps=case.store.read_family
        ) as read:
            assert check(ordinary).verdict == "allow"
        assert read.call_count == 1
        unknown = replace(
            case, binding=replace(case.binding, risk=replace(risk, mapping="unknown"))
        )
        assert check(unknown).verdict == "hold"


def test_a_second_objection_retires_the_first_release() -> None:
    with scope_fixture("example", action="edit", targets=(prior.X,)) as trial:
        case = prior.dispute(trial)
        plan = prior.prepared(case)
        receipt = plan.release()
        assert preflight(plan, receipt).verdict == "allow"
        changed = replace(
            case.objection,
            sequence=3,
            event_id=digest("new-evidence")[:32],
            body=prior.checkpoint(plan.binding.scope, disposition="withdraw"),
        )
        renewed = replace(case, objection=changed).hold(expected=receipt.version)
        assert renewed.version.position > receipt.version.position
        assert preflight(plan, receipt).verdict == "hold"


def add_prior(
    store: d.DecisionStore, parent: d.VersionRef, start: int, end: int
) -> None:
    # Same bulk-setup exception as the store tests. Restore barriers before measurement.
    with (
        patch.object(files, "_sync", skip_fixture_sync),
        patch.object(Index, "flush", skip_fixture_flush),
    ):
        for i in range(start, end):
            ref = prior.raw_ref(parent, digest(f"earlier-{i}"))
            store.append(
                prior.event(ref, prior.checkpoint(parent)), expected_revision=0
            )


def measure(
    label: str,
    earlier: int,
    store: d.DecisionStore,
    run: Callable[[], Decision],
    authority: Authority,
) -> tuple[int, ...]:
    with (
        patch.object(store, "check_many", wraps=store.check_many) as batch,
        patch.object(store, "read_family", wraps=store.read_family) as family,
        patch.object(authority, "verify", wraps=authority.verify) as grants,
        patch.object(clock, "read_ns", wraps=clock.read_ns) as clocks,
        patch.object(markdown, "spans", wraps=markdown.spans) as parses,
        patch.object(files, "read_state", wraps=files.read_state) as read,
        patch.object(journal, "read_since", wraps=journal.read_since) as scan,
        patch.object(store, "append", wraps=store.append) as write,
    ):
        result = run()
    observed = (
        batch.call_count,
        sum(len(call.args[0]) for call in batch.call_args_list),
        read.call_count,
        family.call_count,
        grants.call_count,
        clocks.call_count,
        parses.call_count,
    )
    print(
        label,
        "unrelated",
        earlier,
        "batches/pins/state/family/grants/clocks/parses",
        observed,
        "journal scans",
        scan.call_count,
        "writes",
        write.call_count,
    )
    assert result.verdict == "allow" and not scan.called and not write.called
    return observed


def test_fixed_selection_cost_with_unrelated_prior_decisions(tmp_path: Path) -> None:
    item = exchange(tmp_path)
    with scope_fixture("acme", action="edit", targets=(prior.X,)) as trial:
        plan = prior.prepared(prior.dispute(trial))
        receipt = plan.release()
        samples: list[tuple[tuple[int, ...], ...]] = []
        start = 0
        for n in (1, 1000):
            source_verifier = Mock(return_value=True)
            add_prior(trial.store, plan.binding.scope, start, n)
            add_prior(item.trail.db, item.trail.scope, start, n)
            with (
                patch.object(
                    item.call.receiver, "verify", wraps=item.call.receiver.verify
                ) as claim_verifier,
                patch.object(
                    item.call.receiver, "resolve", wraps=item.call.receiver.resolve
                ) as resolver,
            ):
                samples.append(
                    (
                        measure(
                            "2E",
                            n,
                            trial.store,
                            lambda: Decision(plan.check(receipt).verdict),
                            plan.authority,
                        ),
                        measure(
                            "decision",
                            n,
                            trial.store,
                            lambda: preflight(plan, receipt),
                            plan.authority,
                        ),
                        measure(
                            "4A",
                            n,
                            item.trail.db,
                            lambda: Decision(item.call.check().verdict),
                            item.call.grants,
                        ),
                        measure(
                            "formal",
                            n,
                            item.trail.db,
                            lambda: decide(item, verify=source_verifier),
                            item.call.grants,
                        ),
                    )
                )
            print(
                "4A plus formal combined resolver/claim/source verification",
                n,
                resolver.call_count,
                claim_verifier.call_count,
                source_verifier.call_count,
            )
            assert resolver.call_count == claim_verifier.call_count == 2
            source_verifier.assert_called_once()
            start = n
        assert samples[0] == samples[1]
        upstream, decision, claims, formal = samples[0]
        assert decision == upstream
        assert formal[0] == claims[0] and formal[3:] == claims[3:]
        assert formal[1] == claims[1] + 4


def test_a_progress_label_cannot_erase_the_formal_effect(sent: Exchange) -> None:
    mixed = replace(sent, request=replace(sent.request, boundary="progress"))
    assert mixed.request.effect and mixed.request.formal
    assert decide(mixed).verdict == "hold"


def test_an_owned_gap_reports_without_permitting_acceptance(tmp_path: Path) -> None:
    item = exchange(tmp_path, gap=True)
    handoff = exchange(tmp_path / "sender", gap=True, boundary="handoff")
    upstream = primary.read(item.trail, handoff.request)
    assert set(upstream.unmet) == {"held", "unresolved"}
    assert decide(handoff).verdict == "report"
    assert decide(item).verdict != "allow"


def test_independent_inputs_share_the_final_projection(revised: Exchange) -> None:
    assert revised.previous and revised.retest
    probes = {r.probe for r in revised.sources}
    expected = (
        set(revised.request.versions())
        | probes
        | {revised.previous, revised.retest.observation}
    )
    db = revised.trail.db
    with patch.object(db, "check_many", wraps=db.check_many) as snapshot:
        assert decide(revised).verdict == "allow"
    final = snapshot.call_args.args[0]
    assert len(final) == len(set(final))
    assert expected <= set(final), (
        "original, sources and independent retest must all be checked at use"
    )


@pytest.mark.parametrize(
    "fault",
    [
        "reordered",
        "truncated",
        "missing",
        "gap",
        "held",
        "foreign-origin",
        "same-key-new-event",
    ],
)
def test_a_bad_final_source_projection_never_advances(
    sent: Exchange, fault: str
) -> None:
    db = sent.trail.db
    real = db.check_many
    selected = sent.sources[-1].probe

    def change(pins: tuple[d.VersionRef, ...], **kwargs: Any) -> tuple[d.View, ...]:
        views = list(real(pins, **kwargs))
        if selected in pins:
            i = pins.index(selected)
            current = views[i]
            assert current.version == selected and current.provenance
            match fault:
                case "reordered":
                    views[i], views[i - 1] = views[i - 1], views[i]
                case "truncated":
                    views.pop(i)
                case "missing":
                    views[i] = d.View("missing")
                case "gap":
                    views[i] = replace(current, status="gap", gaps=("extent",))
                case "held":
                    views[i] = replace(current, status="held")
                case "foreign-origin":
                    views[i] = replace(
                        current, provenance=replace(current.provenance, source="file")
                    )
                case "same-key-new-event":
                    views[i] = replace(
                        current,
                        version=replace(selected, event_id=digest("retry")[:32]),
                    )
                case _:
                    raise AssertionError(fault)
        return tuple(views)

    with patch.object(db, "check_many", side_effect=change):
        result = decide(sent)
    if fault == "gap":
        assert result == Decision("hold", "extent", d.GAP_REMEDIES["extent"])
    else:
        assert result.verdict == "hold", fault


def test_copied_answers_require_inspection_even_when_their_count_is_right(
    sent: Exchange,
) -> None:
    repeated = replace(sent, sources=(sent.sources[0],) * 3)
    assert decide(repeated) == Decision("hold", "checklist-only", "inspect_effects")


def test_a_missing_original_does_not_authorize_an_old_action(revised: Exchange) -> None:
    failed = replace(revised, previous=None, original=None)
    assert failed.selected[0].revision > 1
    assert decide(failed).verdict == "hold"


def test_a_broken_retest_is_value_free(sent: Exchange) -> None:
    malformed = Reread.__new__(Reread)
    assert decide(replace(sent, retest=malformed)).verdict == "hold"


@pytest.mark.parametrize(
    "fault", ["failed", "contradicts", "file", "withdrawn", "inventory", "empty"]
)
def test_acceptance_needs_the_receivers_own_successful_test(
    tmp_path: Path, fault: str
) -> None:
    sent = exchange(tmp_path, fail=fault)
    result = decide(sent)
    assert (result.verdict, result.remedy) == ("hold", "inspect_effects")


@pytest.mark.parametrize("when", ["answer", "effect"])
def test_fresh_probe_too_late_for_the_recorded_answer(
    tmp_path: Path, when: str
) -> None:
    item = exchange(tmp_path, late_probe=when)
    assert item.sources[0].probe.position > item.selected[0].position
    assert decide(item) == Decision("hold", "late", "inspect_effects")


def test_revision_moves_the_first_question_to_last(tmp_path: Path) -> None:
    item = exchange(tmp_path, revise=True, revise_last=True)
    assert (
        item.previous
        and item.previous.position
        < item.selected[0].position
        < item.selected[-1].position
    )
    assert item.selected[-1].revision == 2
    assert decide(item) == Decision("allow")


@pytest.mark.parametrize("carry", ["scope", "run"])
@pytest.mark.parametrize("fault", ["honest", "late", "changed", "missing", "reordered"])
def test_recorded_order_survives_renewal(
    tmp_path: Path, carry: str, fault: str
) -> None:
    item = exchange(tmp_path, carry=carry, before_edit=0 if fault == "late" else 3)
    assert item.call.check().verdict == "allow"
    probe, first, *others = item.carried
    assert isinstance(first.body, d.PremiseCheckpoint)
    if fault == "changed":
        changed = replace(
            first, body=replace(first.body, source_digest=digest("changed"))
        )
        item = replace(item, carried=(probe, changed, *others))
    if fault == "missing":
        # The receiver knows the effect was carried. An unlinked fresh effect
        # and a stripped link are otherwise indistinguishable in the new scope.
        inventory = item.carried
        omitted = replace(item, carried=inventory[:-1])

        def complete(step: challenges.Exchange) -> bool:
            return step.links == inventory

        assert decide(item, verify=complete).verdict == "allow"
        assert decide(omitted, verify=complete).reason == "authority"
        return
    if fault == "reordered":
        item = replace(
            item, carried=(replace(probe, original=others[0].original), first, *others)
        )
    result = decide(item)
    assert result.verdict == ("allow" if fault == "honest" else "hold")
    if fault == "late":
        assert (result.reason, result.remedy) == ("late", "inspect_effects")


def test_partial_report_cannot_excuse_a_copied_test(tmp_path: Path) -> None:
    item = exchange(tmp_path, gap=True)
    assert item.call.check().verdict == "report"
    assert item.retest
    copied = replace(item.retest, observation=item.sources[1].probe)
    assert decide(replace(item, retest=copied)).verdict == "hold"


def test_interleaving_and_exact_effect_retry(sent: Exchange) -> None:
    event = primary.event("effect", primary.observation(sent.trail.scope, "artifact"))
    replay = sent.trail.db.append(event, expected_revision=0)
    assert replay.version == sent.trail.effect
    assert decide(sent).verdict == "allow"
    assert isinstance(event.body, d.Observation)
    fresh = sent.trail.db.append(
        primary.event("next-operation", event.body), expected_revision=0
    )
    assert fresh.version.position > sent.trail.claim.position
    assert (
        decide(
            replace(sent, request=replace(sent.request, effect=fresh.version))
        ).verdict
        == "hold"
    )


@pytest.mark.parametrize("jump", [-1, 10**16])
def test_clock_moves_during_final_authority_snapshot(tmp_path: Path, jump: int) -> None:
    sent = exchange(tmp_path)
    db = sent.trail.db
    assert isinstance(db.clock, clock.ManualClock)
    timer = db.clock
    read = db.check_many

    def move(pins: tuple[d.VersionRef, ...], **kwargs: Any) -> tuple[d.View, ...]:
        values = read(pins, **kwargs)
        if sent.trail.claim in pins:
            timer.set(jump)
        return values

    with patch.object(db, "check_many", side_effect=move):
        result = decide(sent)
    assert result.verdict == "hold"
    timer.set(0)
    assert decide(sent).verdict == "allow"


@pytest.mark.parametrize("carry", ["scope", "run"])
def test_a_revised_trail_also_survives_renewal(tmp_path: Path, carry: str) -> None:
    item = exchange(tmp_path, carry=carry, revise=True, revise_last=True)
    assert decide(item) == Decision("allow")
    assert decide(replace(item, previous=None, original=None)).verdict == "hold"


@pytest.mark.parametrize("kind", ["send", "acceptance", "immediate_read", ""])
def test_unrecognized_routine_boundaries_stay_closed(kind: str) -> None:
    assert routine(kind).verdict == "hold"


def test_lookalikes_and_incomplete_objects_never_advance() -> None:
    class Imitation(challenges.Routine):
        pass

    db = Mock(spec=d.DecisionStore)
    for step in (
        Imitation("progress"),
        challenges.Decision.__new__(challenges.Decision),
        challenges.Exchange.__new__(challenges.Exchange),
        challenges.Routine.__new__(challenges.Routine),
    ):
        assert challenges.check_challenges(db, step).verdict == "hold"
    assert not db.mock_calls


def test_source_verifier_is_bound_to_the_actual_request_and_selection(
    sent: Exchange,
) -> None:
    def authenticate(step: challenges.Exchange) -> bool:
        return (
            step.request == sent.call.request
            and step.submission == sent.call.submission
            and step.selected == sent.selected
            and step.sources == sent.sources
            and step.retest == sent.retest
            and step.riskiest == sent.riskiest
            and not step.links
        )

    assert decide(sent, verify=authenticate).verdict == "allow"
    assert (
        decide(replace(sent, riskiest=sent.selected[-1]), verify=authenticate).reason
        == "authority"
    )
    with pytest.raises(KeyboardInterrupt):
        decide(sent, verify=Mock(side_effect=KeyboardInterrupt))


def test_effect_pin_must_belong_to_the_pending_stream(
    released: tuple[prior.Proposal, d.Receipt],
) -> None:
    plan, receipt = released
    foreign = replace(
        plan.approval.proof,
        position=receipt.version.position + 1,
        ref=replace(
            plan.approval.proof.ref,
            key=replace(plan.approval.proof.ref.key, project=primary.EXAMPLE),
        ),
    )
    assert check(plan.case, plan, receipt, effect=foreign).verdict == "hold"


def test_a_carried_answer_from_a_different_run_is_refused(tmp_path: Path) -> None:
    item = exchange(
        tmp_path, carry="run", revise=True, revise_last=True, fail="other-run"
    )
    assert item.call.check().verdict == "allow"
    assert decide(item) == Decision("hold", "unanchored", "inspect_effects")


@pytest.mark.parametrize(
    "attack",
    [
        "probe",
        "answer",
        "effect",
        "scope",
        "failed",
        "changed",
        "success",
        "new-answer",
        "renewal-withdrawn",
        "revised-overwritten",
    ],
)
def test_a_carried_record_cannot_outlive_a_withdrawal_or_unrelated_head(
    tmp_path: Path, attack: str
) -> None:
    item = exchange(tmp_path, carry="run", revise=attack == "revised-overwritten")
    db = item.trail.db
    probe, answer, *_, effect = item.carried
    scope = probe.body.parent
    assert db.check_current(scope).invalidation == "expired"
    assert decide(item) == Decision("allow")
    if attack in ("probe", "answer", "effect"):
        pin = {"probe": probe, "answer": answer, "effect": effect}[attack].original
        db.invalidate(
            pin.ref,
            "changed_input" if attack == "answer" else "intervening_change",
            expected_revision=pin.revision,
            event_id=digest("withdraw-original")[:32],
            sequence=pin.revision + 1,
            provenance=primary.RECORDER,
        )
        assert db.check_current(pin).record is None
    elif attack in ("scope", "renewal-withdrawn"):
        target = scope
        if attack == "renewal-withdrawn":
            target = db.append(
                primary.event("scope", primary.SCOPE, generation=2), expected_revision=1
            ).version
            assert db.check_current(scope).version == target
        withdraw(db, target)
        assert db.check_current(scope).invalidation == "revoked"
    else:
        source = answer if attack in ("new-answer", "revised-overwritten") else probe
        record = replace(source.body, parent=item.trail.scope)
        if attack in ("failed", "changed"):
            assert isinstance(record, d.Observation)
            if attack == "failed":
                record = replace(
                    record, outcome=d.ObservationStatus.FAILED, gaps=("failed",)
                )
            else:
                record = replace(
                    record,
                    coverage=replace(record.coverage, result=digest("changed result")),
                )
        version = source.original
        change = primary.event("other-result", record)
        later = db.append(
            replace(
                change,
                sequence=version.revision + 1,
                ref=replace(change.ref, record_id=version.ref.record_id),
            ),
            expected_revision=version.revision,
        ).version
        assert db.check_current(version).version == later != source.current
    assert item.call.check().verdict == "allow"
    result = decide(item)
    assert (result.verdict, result.remedy) == ("hold", "inspect_effects")
    if attack == "failed":
        assert result.reason == "failed"
    elif attack in ("scope", "renewal-withdrawn", "probe", "answer", "effect"):
        assert result.reason == "revoked"


def test_active_scope_does_not_explain_a_carried_read(tmp_path: Path) -> None:
    item = exchange(tmp_path, carry="active")
    assert item.trail.db.check_current(item.carried[0].body.parent).status == "current"
    assert decide(item).verdict == "hold"


@pytest.mark.parametrize(
    "carry,after",
    [("scope", (2,)), ("run", (2,)), ("scope", (2, 4)), ("scope", (1,)), ("run", (6,))],
)
def test_an_exchange_can_start_on_prior_assignments(
    tmp_path: Path, carry: str, after: tuple[int, ...]
) -> None:
    item = exchange(tmp_path, carry=carry, carry_after=after)
    db = item.trail.db
    scopes = {link.body.parent for link in item.carried}
    assert len(scopes) == len(after)
    assert len(item.carried) == after[-1] and item.trail.effect not in {
        link.current for link in item.carried
    }
    assert all(
        v.invalidation == ("expired" if carry == "run" else "superseded")
        for v in db.check_many(tuple(scopes))
    )
    assert item.call.check().verdict == "allow"
    with patch.object(db, "check_many", wraps=db.check_many) as snapshot:
        result = decide(item)
    assert result == Decision("allow")
    assert snapshot.call_count == 2
    pins = snapshot.call_args.args[0]
    assert scopes | {link.original for link in item.carried} <= set(pins)
    assert len(pins) == len(set(pins))


@pytest.mark.parametrize("revise", [False, True])
def test_same_family_carry_uses_only_the_named_newest_version(
    tmp_path: Path, revise: bool
) -> None:
    item = exchange(tmp_path, carry="scope", same_family=True, revise=revise)
    db = item.trail.db
    views = db.check_many(tuple(link.original for link in item.carried))
    assert tuple(v.version for v in views) == tuple(
        link.current for link in item.carried
    )
    if item.previous:
        assert db.check_current(item.previous).version == item.selected[0]
    assert decide(item) == Decision("allow")


def test_gap_in_the_original_scope_survives_the_last_snapshot(tmp_path: Path) -> None:
    item = exchange(tmp_path, carry="run")
    scope = item.carried[0].body.parent
    db = item.trail.db
    read = db.check_many

    def incomplete(pins: tuple[d.VersionRef, ...], **kwargs: Any) -> tuple[d.View, ...]:
        values = list(read(pins, **kwargs))
        if scope in pins:
            values[pins.index(scope)] = d.View("gap", gaps=("extent",))
        return tuple(values)

    with patch.object(db, "check_many", side_effect=incomplete):
        result = decide(item)
    assert result == Decision("hold", "extent", d.GAP_REMEDIES["extent"])


def test_revision_history_must_project_the_named_answer(revised: Exchange) -> None:
    assert revised.previous
    db = revised.trail.db
    read = db.check_many

    def newer(pins: tuple[d.VersionRef, ...], **kwargs: Any) -> tuple[d.View, ...]:
        values = list(read(pins, **kwargs))
        if revised.previous in pins:
            i = pins.index(revised.previous)
            head = values[i].version
            assert head and head == revised.selected[0]
            values[i] = replace(
                values[i], version=replace(head, event_id=digest("unrelated")[:32])
            )
        return tuple(values)

    with patch.object(db, "check_many", side_effect=newer):
        result = decide(revised)
    assert result.verdict == "hold" and result.remedy == "inspect_effects"


def test_original_probe_order_survives_re_recording(tmp_path: Path) -> None:
    item = exchange(tmp_path, carry="scope", late_probe="answer")
    probe, answer, *_ = item.carried
    assert (
        probe.original.position > answer.original.position
        and probe.current.position < answer.current.position
    )
    assert decide(item) == Decision("hold", "late", "inspect_effects")


def test_a_current_record_has_at_most_one_origin(tmp_path: Path) -> None:
    item = exchange(tmp_path, carry="scope", carry_after=(2,))
    assert decide(item) == Decision("allow")
    assert (
        decide(replace(item, carried=(*item.carried, item.carried[0]))).verdict
        == "hold"
    )


def test_an_observation_cannot_pose_as_an_ended_assignment(tmp_path: Path) -> None:
    item = exchange(tmp_path, carry="scope", same_family=True)
    assert decide(item) == Decision("allow")
    probe, answer, *others = item.carried
    changed = replace(answer, body=replace(answer.body, parent=probe.original))
    assert decide(replace(item, carried=(probe, changed, *others))).verdict == "hold"
