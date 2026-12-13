"""Exercise real ordered events. Use independent sender and receiver scopes."""

from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal, NamedTuple
from unittest.mock import Mock, patch

import pytest

from harness_core import clock, files, journal, markdown, matrix, publication, skills
from harness_core import decisions as d
from harness_core.checks import challenges, intake, premise
from harness_core.checks.challenges import Evidence, Link, Reread
from harness_core.decisions import database
from harness_core.errors import HarnessError

from ..decisions.test_store import sql_work
from . import test_claims as claims_fixture
from . import test_intake as primary
from . import test_premise as prior
from .scope_fixtures import Authority, scope_fixture, withdraw
from .test_intake import digest
from .test_journey import skip_fixture_sync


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
    previous_run: str | None = None
    revised: d.VersionRef | None = None


@patch.object(files, "_sync", skip_fixture_sync)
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
    carry_order: tuple[int, ...] = (0, 1, 2),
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
    previous = original = effect = revised = None
    previous_run: str | None = None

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
        order = (
            carry_order
            if len(observed) == len(carry_order)
            else tuple(range(len(observed)))
        )
        reordered_decisions: list[d.VersionRef] = []
        reordered_observed: list[Evidence] = []
        for index in order:
            row = observed[index]
            new_probe = copy(f"carried-probe-{index}", row.probe)
            new_decision = copy(f"carried-answer-{index}", row.decision)
            old_body = carried[-1].body
            assert isinstance(old_body, d.PremiseCheckpoint)
            reordered_decisions.append(new_decision)
            reordered_observed.append(
                replace(
                    row,
                    probe=new_probe,
                    decision=new_decision,
                    checkpoint=premise.checkpoint_digest(
                        replace(old_body, parent=parent)
                    ),
                )
            )
        decisions[:] = reordered_decisions
        observed[:] = reordered_observed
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
            previous_run = run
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
            revised = decision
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
            previous_run=previous_run,
            revised=revised,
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
        revised = item.revised
        if revised is None:
            if prior_answer := next(
                (
                    link
                    for link in links
                    if link.original.ref.family == item.previous.ref.family
                    and link.original.revision == item.previous.revision + 1
                ),
                None,
            ):
                revised = prior_answer.original
            else:
                revised = next(
                    (
                        p
                        for p in item.selected
                        if p.ref.family == item.previous.ref.family
                        and p.revision > item.previous.revision
                    ),
                    None,
                )
        if revised is not None:
            run = (
                item.previous_run if item.previous_run is not None else item.request.run
            )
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
        sql_work() as sql,
        patch.object(journal, "read_since", wraps=journal.read_since) as scan,
        patch.object(store, "append", wraps=store.append) as write,
    ):
        result = run()
    observed = (
        batch.call_count,
        sum(len(call.args[0]) for call in batch.call_args_list),
        sql["index_reads"],
        family.call_count,
        grants.call_count,
        clocks.call_count,
        parses.call_count,
    )
    print(
        label,
        "unrelated",
        earlier,
        "batches/pins/queries/family/grants/clocks/parses",
        observed,
        "journal scans",
        scan.call_count,
        "writes",
        write.call_count,
    )
    assert sql["index_reads"] and not sql["sql_writes"]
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


def _intervene_body(
    record: d.Observation | d.PremiseCheckpoint,
    parent: d.VersionRef,
    fault: str,
) -> d.Observation | d.PremiseCheckpoint:
    if isinstance(record, d.Observation):
        return replace(
            record,
            parent=parent,
            outcome=d.ObservationStatus.FAILED,
            gaps=("failed",),
        )
    if fault == "checkpoint-withdraw":
        return replace(
            record,
            parent=parent,
            verdict="REFUTED",
            action_taken="withdraw",
        )
    return replace(
        record,
        parent=parent,
        verdict="REFUTED",
        action_taken="revise",
    )


def _carried_target_exchange(
    root: Path,
    *,
    which: str,
    same_family: bool,
    grant_fault: str = "",
    record_faults: tuple[str, ...] = (),
    extra_renewals: int = 0,
    one_step: bool = True,
    revise: bool = False,
    delegated: bool = False,
    cross_clean_head: bool = False,
    wrong_original_run: bool = False,
    wrong_original_body: bool = False,
) -> tuple[Exchange, d.VersionRef, d.VersionRef]:
    """Build a real carried exchange isolating the target record or grant history."""
    tenant_project = digest("acme")
    db = primary.store(root, tenant_project)
    generation = 1
    run = primary.RUN
    expiry = 10**9
    owner_origin = replace(primary.ORIGIN, actor=digest("owner"))
    lead_scope = replace(primary.SCOPE, actor=primary.LEAD, role="lead")
    delegation = replace(
        primary.ORIGIN, source="delegation", actor=primary.LEAD, role="lead"
    )

    def put_event(
        name: str,
        record: d.Record,
        *,
        previous_pin: d.VersionRef | None = None,
        origin: d.Provenance | None = None,
        run_id: str | None = None,
        gen: int | None = None,
        seq: int | None = None,
    ) -> d.VersionRef:
        g = generation if gen is None else gen
        key = d.DecisionKey(
            primary.TENANT,
            tenant_project,
            primary.UNIT,
            "edit",
            g,
            digest(f"{name}/{g}"),
        )
        record_id = previous_pin.ref.record_id if previous_pin else digest(name)
        ref = d.RecordRef(key, record.kind, record_id)
        sequence = (
            seq
            if seq is not None
            else (previous_pin.revision + 1 if previous_pin is not None else g)
        )
        default_prov = (
            primary.ORIGIN if isinstance(record, d.Scope) else primary.RECORDER
        )
        prov = origin if origin is not None else default_prov
        if run_id is not None:
            prov = replace(prov, run=run_id)
        elif origin is None:
            prov = replace(prov, run=run)
        ev = d.Event(ref, key.input_digest[:32], sequence, prov, record)
        return db.append(
            ev,
            expected_revision=previous_pin.revision if previous_pin else 0,
        ).version

    def new_scope(
        name: str,
        *,
        previous_pin: d.VersionRef | None = None,
        expires: str | None = None,
        parent_pin: d.VersionRef | None = None,
    ) -> d.VersionRef:
        body = replace(
            primary.SCOPE,
            expires=expires or primary.SCOPE.expires,
            parent=parent_pin,
        )
        return put_event(
            name,
            body,
            previous_pin=previous_pin,
            origin=delegation if parent_pin is not None else None,
        )

    root_grant: d.VersionRef | None = None
    if delegated:
        root_grant = put_event("root-lead", lead_scope, origin=owner_origin)
        parent = new_scope(
            "scope", expires=clock.utc_stamp(expiry), parent_pin=root_grant
        )
    else:
        parent = new_scope(
            "scope",
            expires=clock.utc_stamp(expiry) if which in ("answer", "effect") else None,
        )

    def revoke_and_reissue(
        scope_pin: d.VersionRef,
        *,
        label: str,
        reason: str = "revoked",
        is_root: bool = False,
        parent_pin: d.VersionRef | None = None,
    ) -> d.VersionRef:
        nonlocal generation
        db.invalidate(
            scope_pin.ref,
            reason,
            expected_revision=scope_pin.revision,
            event_id=digest(f"inv-{label}-{scope_pin.position}")[:32],
            sequence=scope_pin.revision + 1,
            provenance=owner_origin if is_root else primary.ORIGIN,
        )
        generation += 1
        if is_root:
            return put_event(
                label,
                lead_scope,
                previous_pin=replace(scope_pin, revision=scope_pin.revision + 1),
                origin=owner_origin,
                seq=scope_pin.revision + 2,
            )
        return new_scope(
            label,
            previous_pin=replace(scope_pin, revision=scope_pin.revision + 1),
            parent_pin=parent_pin,
        )

    def renew_scope(
        scope_pin: d.VersionRef, *, label: str, fault: str = ""
    ) -> d.VersionRef:
        nonlocal generation, root_grant
        if fault == "delegated-parent-reissued":
            assert root_grant is not None
            root_grant = revoke_and_reissue(root_grant, label="root-lead", is_root=True)
            assert isinstance(db.clock, clock.ManualClock)
            db.clock.set(expiry)
            return new_scope("post-delegated")
        if delegated and not fault:
            assert isinstance(db.clock, clock.ManualClock)
            db.clock.set(expiry)
            return new_scope("post-delegated")
        if fault in ("reissued", "explicit-expired", "explicit-superseded"):
            reason = (
                "revoked" if fault == "reissued" else fault.removeprefix("explicit-")
            )
            return revoke_and_reissue(
                scope_pin, label=label, reason=reason, parent_pin=root_grant
            )
        if fault == "renewal-reissued":
            generation += 1
            mid = new_scope(label, previous_pin=scope_pin, parent_pin=root_grant)
            return revoke_and_reissue(mid, label=label, parent_pin=root_grant)
        generation += 1
        if root_grant is not None:
            root_grant = put_event(
                "root-lead",
                lead_scope,
                previous_pin=root_grant,
                origin=owner_origin,
            )
        return new_scope(label, previous_pin=scope_pin, parent_pin=root_grant)

    def advance_to_isolated_scope(name: str) -> d.VersionRef:
        assert isinstance(db.clock, clock.ManualClock)
        db.clock.set(expiry)
        return new_scope(name)

    sentences = (
        "The caller holds the lock through the write.",
        "The destination belongs to the selected scope.",
        "The reader verifies the whole artifact.",
    )
    prior_runs: dict[d.VersionRef, str] = {}
    carried: list[Link] = []
    decisions: list[d.VersionRef] = []
    observed: list[Evidence] = []
    previous = original = effect = revised = None
    target_scope = parent
    target_original: d.VersionRef | None = None
    latest_pin: dict[d.VersionRef, d.VersionRef] = {}

    def record_carry(
        name: str,
        orig_pin: d.VersionRef,
        *,
        to_scope: d.VersionRef,
        faults: tuple[str, ...] = (),
        claimed_body: d.Observation | d.PremiseCheckpoint | None = None,
        claimed_run: str | None = None,
    ) -> d.VersionRef:
        nonlocal generation, parent
        old = db.check_current(orig_pin).record
        assert isinstance(old, d.PremiseCheckpoint | d.Observation)
        carry_body = claimed_body if claimed_body is not None else old
        head = latest_pin.get(orig_pin, orig_pin)
        if same_family:
            active_scope = to_scope
            for step_idx, fault in enumerate(faults):
                if fault == "withdrawn":
                    reason = (
                        "changed_input"
                        if isinstance(old, d.PremiseCheckpoint)
                        else "intervening_change"
                    )
                    head = db.invalidate(
                        head.ref,
                        reason,
                        expected_revision=head.revision,
                        event_id=digest(f"wd-{name}-{step_idx}")[:32],
                        sequence=head.revision + 1,
                        provenance=primary.RECORDER,
                    ).version
                    if head.ref.key.scope_revision >= generation:
                        active_scope = renew_scope(
                            active_scope, label=f"post-wd-{name}-{step_idx}"
                        )
                        parent = active_scope
                else:
                    bad = _intervene_body(old, active_scope, fault)
                    head = put_event(f"bad-{name}-{step_idx}", bad, previous_pin=head)
            current = put_event(
                name, replace(carry_body, parent=active_scope), previous_pin=head
            )
        else:
            current = put_event(name, replace(carry_body, parent=to_scope))
            for step_idx, fault in enumerate(faults):
                if fault == "withdrawn":
                    reason = (
                        "changed_input"
                        if isinstance(old, d.PremiseCheckpoint)
                        else "intervening_change"
                    )
                    head = db.invalidate(
                        head.ref,
                        reason,
                        expected_revision=head.revision,
                        event_id=digest(f"wd-{name}-{step_idx}")[:32],
                        sequence=head.revision + 1,
                        provenance=primary.RECORDER,
                    ).version
                else:
                    bad = _intervene_body(old, to_scope, fault)
                    head = put_event(
                        f"bad-{name}-{step_idx}",
                        bad,
                        previous_pin=head,
                        gen=generation,
                    )
            if faults and cross_clean_head:
                head = put_event(
                    f"clean-{name}",
                    replace(carry_body, parent=to_scope),
                    previous_pin=head,
                    gen=generation + 1,
                )
        latest_pin[orig_pin] = current if same_family else head
        carried.append(
            Link(
                current,
                orig_pin,
                carry_body,
                claimed_run if claimed_run is not None else prior_runs[old.parent],
            )
        )
        return current

    for i in range(3):
        question = digest(f"counterexample-{i}")
        body = d.PremiseCheckpoint(
            parent,
            "approval",
            "edit",
            sentences[i],
            question,
            digest(f"expected-{i}"),
            digest(f"source-{i}"),
            digest(f"bytes-{i}"),
            digest(f"observed-{i}"),
            "CONFIRMED",
            "proceed",
            primary.PIN,
        )
        if revise and i == 0:
            original = replace(
                body,
                premise="A separate helper protects the write.",
                actual=digest("unprotected"),
                verdict="REFUTED",
                action_taken="withdraw",
            )
            previous = put_event(f"decision-{i}", original)
        probe_body = replace(
            primary.observation(parent, "evidence"),
            coverage=d.Coverage(1, 1, body.expected, body.actual),
        )
        stored_probe = (
            replace(
                probe_body,
                coverage=replace(probe_body.coverage, result=digest("tampered-orig")),
            )
            if i == 0 and which == "probe" and wrong_original_body
            else probe_body
        )
        probe = put_event(
            f"evidence-{i}",
            stored_probe,
            run_id=digest("other-run")
            if i == 0 and which == "probe" and wrong_original_run
            else run,
        )
        if i == 0 and which == "probe":
            target_scope = parent
            target_original = probe
            prior_runs[parent] = run
            parent = renew_scope(parent, label="scope", fault=grant_fault)
            probe = record_carry(
                "carried-probe-0",
                probe,
                to_scope=parent,
                faults=record_faults,
                claimed_body=probe_body if wrong_original_body else None,
                claimed_run=run if wrong_original_run else None,
            )
            for r in range(extra_renewals):
                prior_runs[parent] = run
                parent = renew_scope(parent, label="scope")
                if same_family:
                    prev_head = probe
                    prev_body = db.check_current(prev_head).record
                    assert isinstance(prev_body, d.Observation | d.PremiseCheckpoint)
                    probe = put_event(
                        f"renew-probe-{r}",
                        replace(probe_body, parent=parent),
                        previous_pin=prev_head,
                    )
                    if one_step:
                        carried.append(Link(probe, prev_head, prev_body, run))
                    else:
                        carried[-1] = replace(carried[-1], current=probe)
            body = replace(body, parent=parent)
        elif i == 0 and which == "answer":
            prior_runs[parent] = run
            parent = advance_to_isolated_scope("answer-scope")
            target_scope = parent
            body = replace(body, parent=parent)
        if revise and i == 0:
            assert previous is not None
            decision = put_event("revised", body, previous_pin=previous, seq=2)
            revised = decision
        else:
            decision = put_event(f"decision-{i}", body)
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
        if i == 0 and which == "answer":
            target_original = decision
            prior_runs[parent] = run
            parent = renew_scope(parent, label="answer-scope", fault=grant_fault)
            new_probe = record_carry("carried-probe-0", probe, to_scope=parent)
            new_decision = record_carry(
                "carried-answer-0",
                decision,
                to_scope=parent,
                faults=record_faults,
            )
            for r in range(extra_renewals):
                prior_runs[parent] = run
                parent = renew_scope(parent, label="answer-scope")
                if same_family:
                    prev_probe, prev_decision = new_probe, new_decision
                    prev_probe_body = db.check_current(prev_probe).record
                    prev_dec_body = db.check_current(prev_decision).record
                    assert isinstance(prev_probe_body, d.Observation)
                    assert isinstance(prev_dec_body, d.PremiseCheckpoint)
                    new_probe = put_event(
                        f"renew-probe-{r}",
                        replace(probe_body, parent=parent),
                        previous_pin=prev_probe,
                    )
                    new_decision = put_event(
                        f"renew-answer-{r}",
                        replace(body, parent=parent),
                        previous_pin=prev_decision,
                    )
                    if one_step:
                        carried.append(
                            Link(new_probe, prev_probe, prev_probe_body, run)
                        )
                        carried.append(
                            Link(new_decision, prev_decision, prev_dec_body, run)
                        )
                    else:
                        carried[-2] = replace(carried[-2], current=new_probe)
                        carried[-1] = replace(carried[-1], current=new_decision)
            decisions[0] = new_decision
            observed[0] = replace(
                observed[0],
                probe=new_probe,
                decision=new_decision,
                checkpoint=premise.checkpoint_digest(replace(body, parent=parent)),
            )

    if which == "effect":
        prior_runs[parent] = run
        parent = advance_to_isolated_scope("effect-scope")
        target_scope = parent
        effect_body = primary.observation(parent, "artifact")
        effect = put_event("effect", effect_body)
        target_original = effect
        prior_runs[parent] = run
        parent = renew_scope(parent, label="effect-scope", fault=grant_fault)
        if not same_family:
            for _ in range(extra_renewals):
                parent = renew_scope(parent, label="effect-scope")
        for index, row in enumerate(observed):
            new_probe = record_carry(
                f"carried-probe-{index}", row.probe, to_scope=parent
            )
            new_decision = record_carry(
                f"carried-answer-{index}", row.decision, to_scope=parent
            )
            old_body = carried[-1].body
            assert isinstance(old_body, d.PremiseCheckpoint)
            decisions[index] = new_decision
            observed[index] = replace(
                row,
                probe=new_probe,
                decision=new_decision,
                checkpoint=premise.checkpoint_digest(replace(old_body, parent=parent)),
            )
        effect = record_carry(
            "carried-effect",
            effect,
            to_scope=parent,
            faults=record_faults,
        )
        if same_family:
            live_seven = [
                pin for row in observed for pin in (row.probe, row.decision)
            ] + [effect]
            for r in range(extra_renewals):
                prior_runs[parent] = run
                parent = renew_scope(parent, label="effect-scope")
                for link_idx, prev_pin in enumerate(live_seven):
                    prev_body = db.check_current(prev_pin).record
                    assert isinstance(prev_body, d.Observation | d.PremiseCheckpoint)
                    new_pin = put_event(
                        f"renew-all-{r}-{link_idx}",
                        replace(prev_body, parent=parent),
                        previous_pin=prev_pin,
                    )
                    live_seven[link_idx] = new_pin
                    if one_step:
                        carried.append(Link(new_pin, prev_pin, prev_body, run))
                    else:
                        carried[link_idx] = replace(carried[link_idx], current=new_pin)
                for idx in range(3):
                    p_pin = live_seven[2 * idx]
                    a_pin = live_seven[2 * idx + 1]
                    old_b = db.check_current(a_pin).record
                    assert isinstance(old_b, d.PremiseCheckpoint)
                    decisions[idx] = a_pin
                    observed[idx] = replace(
                        observed[idx],
                        probe=p_pin,
                        decision=a_pin,
                        checkpoint=premise.checkpoint_digest(old_b),
                    )
                effect = live_seven[-1]
    else:
        effect = put_event("effect", primary.observation(parent, "artifact"))

    measurements = tuple(
        put_event(subject, primary.observation(parent, subject))
        for subject in primary.SUBJECTS[2:]
    )
    sweep = put_event("sweep", primary.observation(parent, "ownership"))
    selected = tuple(decisions)
    claim = put_event(
        "claim",
        d.Claim(
            digest("proposed"),
            "status",
            "supported",
            "checked",
            ("read",),
            (d.Evidence(digest("artifact"), "outcome"),),
            (parent, *selected, effect, sweep),
            "pending",
            None,
        ),
    )
    trail = primary.History(
        db, parent, selected, effect, sweep, measurements, claim, ()
    )
    step, owner = claims_fixture.checked_handoff(trail)
    step["boundary"] = "acceptance"
    with claims_fixture.prepared(step, owner) as call:
        req = call.request
        assert req.intake and req.scope and req.intake.boundary == "handoff"
        tested = observed[1]
        expected = db.check_current(tested.decision).record
        assert isinstance(expected, d.PremiseCheckpoint)
        test = replace(
            primary.observation(req.scope, "evidence"),
            role=req.role,
            runtime=req.intake.runtime,
            outcome=d.ObservationStatus.OK,
            gaps=(),
            coverage=d.Coverage(1, 1, expected.expected, tested.actual),
        )
        reopen = primary.event("reopened", test, project=tenant_project)
        retest_pin = db.append(
            replace(
                reopen,
                ref=replace(reopen.ref, key=req.scope.ref.key),
                provenance=replace(reopen.provenance, run=req.run, source="recorder"),
            ),
            expected_revision=0,
        ).version
        check = Reread(tested, req.actor, req.run, retest_pin)
        assert target_original is not None
        return (
            Exchange(
                call,
                trail,
                req.intake,
                selected,
                tuple(observed),
                selected[1],
                check,
                previous,
                original,
                tuple(carried),
                revised=revised,
            ),
            target_scope,
            target_original,
        )


@pytest.mark.parametrize("same_family", [False, True])
@pytest.mark.parametrize("which", ["probe", "answer", "effect"])
def test_reissued_grant_after_withdrawal_holds_as_revoked(
    tmp_path: Path, same_family: bool, which: str
) -> None:
    control, clean_scope, _ = _carried_target_exchange(
        tmp_path / "control", which=which, same_family=same_family
    )
    assert control.trail.db.check_current(clean_scope).fate
    assert decide(control) == Decision("allow")

    item, bad_scope, _ = _carried_target_exchange(
        tmp_path / "revoked",
        which=which,
        same_family=same_family,
        grant_fault="reissued",
    )
    view = item.trail.db.check_current(bad_scope)
    assert type(view.record) is d.Scope and view.version != bad_scope
    assert view.fate and view.fate.worst and view.fate.worst.cause == "withdrawn"
    assert item.call.check().verdict == "allow"
    assert decide(item) == Decision("hold", "revoked", "inspect_effects")


@pytest.mark.parametrize(
    "grant_fault",
    [
        "renewal-reissued",
        "explicit-expired",
        "explicit-superseded",
        "delegated-parent-reissued",
    ],
)
def test_grant_withdrawal_variants_hold_as_revoked(
    tmp_path: Path, grant_fault: str
) -> None:
    delegated = grant_fault == "delegated-parent-reissued"
    if delegated:
        control, _, _ = _carried_target_exchange(
            tmp_path / "control", which="probe", same_family=False, delegated=True
        )
        assert decide(control) == Decision("allow")

    item, bad_scope, _ = _carried_target_exchange(
        tmp_path / "attack",
        which="probe",
        same_family=not delegated,
        grant_fault=grant_fault,
        delegated=delegated,
    )
    view = item.trail.db.check_current(bad_scope)
    assert type(view.record) is d.Scope
    assert view.fate and view.fate.interruption
    assert view.fate.interruption.cause == "withdrawn"
    assert item.call.check().verdict == "allow"
    assert decide(item) == Decision("hold", "revoked", "inspect_effects")


@pytest.mark.parametrize("same_family", [False, True])
@pytest.mark.parametrize("which", ["probe", "answer", "effect"])
@pytest.mark.parametrize("fault", ["withdrawn", "failed"])
def test_intervening_withdrawal_or_failure_holds_for_its_own_reason(
    tmp_path: Path, same_family: bool, which: str, fault: str
) -> None:
    item, _, orig = _carried_target_exchange(
        tmp_path,
        which=which,
        same_family=same_family,
        record_faults=(fault,),
        cross_clean_head=not same_family,
    )
    view = item.trail.db.check_current(orig)
    assert view.record is not None and view.fate and view.fate.worst
    assert view.fate.worst.cause == fault
    assert item.call.check().verdict == "allow"
    expected_reason = "revoked" if fault == "withdrawn" else "failed"
    assert decide(item) == Decision("hold", expected_reason, "inspect_effects")


@pytest.mark.parametrize("which", ["answer", "effect"])
def test_cross_family_trailing_failure_holds_as_failed(
    tmp_path: Path, which: str
) -> None:
    item, _, orig = _carried_target_exchange(
        tmp_path,
        which=which,
        same_family=False,
        record_faults=("failed",),
        cross_clean_head=False,
    )
    view = item.trail.db.check_current(orig)
    assert view.fate and view.fate.worst and view.fate.worst.cause == "failed"
    assert decide(item) == Decision("hold", "failed", "inspect_effects")


@pytest.mark.parametrize(
    ("faults", "expected_reason"),
    [
        (("failed", "withdrawn"), "revoked"),
        (("withdrawn", "failed"), "revoked"),
        (("checkpoint-withdraw",), "revoked"),
    ],
)
def test_withdrawal_takes_precedence_over_failure_in_carried_history(
    tmp_path: Path, faults: tuple[str, ...], expected_reason: str
) -> None:
    which = "answer" if faults == ("checkpoint-withdraw",) else "probe"
    item, _, orig = _carried_target_exchange(
        tmp_path, which=which, same_family=True, record_faults=faults
    )
    view = item.trail.db.check_current(orig)
    assert view.fate and view.fate.worst and view.fate.worst.cause == "withdrawn"
    assert decide(item) == Decision("hold", expected_reason, "inspect_effects")


@pytest.mark.parametrize("fault", ["wrong-run", "wrong-body"])
def test_same_family_carry_authenticates_original_event(
    tmp_path: Path, fault: str
) -> None:
    item, _, _ = _carried_target_exchange(
        tmp_path,
        which="probe",
        same_family=True,
        wrong_original_run=fault == "wrong-run",
        wrong_original_body=fault == "wrong-body",
    )
    assert item.call.check().verdict == "allow"
    assert decide(item) == Decision("hold", "unanchored", "inspect_effects")


@pytest.mark.parametrize("same_family", [False, True])
@pytest.mark.parametrize("revise", [False, True])
def test_multiple_clean_renewals_in_a_row_keep_passing(
    tmp_path: Path, same_family: bool, revise: bool
) -> None:
    item, _, _ = _carried_target_exchange(
        tmp_path / "clean",
        which="effect",
        same_family=same_family,
        extra_renewals=2,
        one_step=True,
        revise=revise,
    )
    if same_family:
        assert len(item.carried) == 21
        assert all(
            link.current.revision == link.original.revision + 1 for link in item.carried
        )
    assert decide(item) == Decision("allow")

    if same_family and not revise:
        compact, _, _ = _carried_target_exchange(
            tmp_path / "compact",
            which="effect",
            same_family=True,
            extra_renewals=2,
            one_step=False,
        )
        assert all(
            link.current.revision - link.original.revision == 3
            for link in compact.carried
        )
        assert decide(compact) == Decision("hold", "unanchored", "inspect_effects")

        bad, _, orig = _carried_target_exchange(
            tmp_path / "buried-fail",
            which="probe",
            same_family=True,
            record_faults=("failed",),
            extra_renewals=2,
            one_step=False,
        )
        view = bad.trail.db.check_current(orig)
        assert view.fate and view.fate.worst and view.fate.worst.cause == "failed"
        assert decide(bad) == Decision("hold", "failed", "inspect_effects")


@pytest.mark.parametrize(
    ("fault", "expected_reason"),
    [
        ("withdrawn", "revoked"),
        ("failed", "failed"),
        ("skipped-clean", "unanchored"),
        ("tampered-body", "unanchored"),
    ],
)
def test_revised_answer_uses_first_successor_and_authenticated_original(
    tmp_path: Path, fault: str, expected_reason: str
) -> None:
    tenant_project = digest("acme")
    db = primary.store(tmp_path, tenant_project)
    generation = 1
    parent = db.append(
        primary.event("scope", primary.SCOPE, project=tenant_project),
        expected_revision=0,
    ).version

    def put_rec(
        name: str,
        record: d.Record,
        previous_pin: d.VersionRef | None = None,
        seq: int | None = None,
    ) -> d.VersionRef:
        ev = primary.event(name, record, project=tenant_project, generation=generation)
        if previous_pin is not None:
            ev = replace(
                ev,
                ref=replace(ev.ref, record_id=previous_pin.ref.record_id),
                sequence=previous_pin.revision + 1 if seq is None else seq,
            )
        return db.append(
            ev, expected_revision=previous_pin.revision if previous_pin else 0
        ).version

    sentences = (
        "The caller holds the lock through the write.",
        "The destination belongs to the selected scope.",
        "The reader verifies the whole artifact.",
    )
    decisions: list[d.VersionRef] = []
    observed: list[Evidence] = []
    previous: d.VersionRef | None = None
    claimed_original: d.PremiseCheckpoint | None = None
    for i in range(3):
        question = digest(f"counterexample-{i}")
        body = d.PremiseCheckpoint(
            parent,
            "approval",
            "edit",
            sentences[i],
            question,
            digest(f"expected-{i}"),
            digest(f"source-{i}"),
            digest(f"bytes-{i}"),
            digest(f"observed-{i}"),
            "CONFIRMED",
            "proceed",
            primary.PIN,
        )
        if i == 0:
            claimed_original = replace(
                body,
                premise="A separate helper protects the write.",
                actual=digest("unprotected"),
                verdict="REFUTED",
                action_taken="withdraw",
            )
            stored_original = (
                replace(claimed_original, action_taken="investigate")
                if fault == "tampered-body"
                else claimed_original
            )
            previous = put_rec("decision-0", stored_original)
            head = previous
            if fault == "withdrawn":
                head = db.invalidate(
                    previous.ref,
                    "changed_input",
                    expected_revision=1,
                    event_id=digest("wd-revised")[:32],
                    sequence=2,
                    provenance=primary.RECORDER,
                ).version
                generation += 1
                parent = put_rec("scope", primary.SCOPE, previous_pin=parent)
                body = replace(body, parent=parent)
            elif fault == "failed":
                head = put_rec(
                    "mid-hold",
                    replace(
                        claimed_original,
                        verdict="UNPROVEN",
                        action_taken="hold",
                    ),
                    previous_pin=previous,
                )
            elif fault == "skipped-clean":
                head = put_rec(
                    "mid-clean",
                    replace(body, premise="An intermediate confirmed premise."),
                    previous_pin=previous,
                )
            probe = put_rec(
                "evidence-0",
                replace(
                    primary.observation(parent, "evidence"),
                    coverage=d.Coverage(1, 1, body.expected, body.actual),
                ),
            )
            decision = put_rec("revised", body, previous_pin=head)
        else:
            probe = put_rec(
                f"evidence-{i}",
                replace(
                    primary.observation(parent, "evidence"),
                    coverage=d.Coverage(1, 1, body.expected, body.actual),
                ),
            )
            decision = put_rec(f"decision-{i}", body)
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
    effect = put_rec("effect", primary.observation(parent, "artifact"))
    measurements = tuple(
        put_rec(subject, primary.observation(parent, subject))
        for subject in primary.SUBJECTS[2:]
    )
    sweep = put_rec("sweep", primary.observation(parent, "ownership"))
    selected = tuple(decisions)
    claim = put_rec(
        "claim",
        d.Claim(
            digest("proposed"),
            "status",
            "supported",
            "checked",
            ("read",),
            (d.Evidence(digest("artifact"), "outcome"),),
            (parent, *selected, effect, sweep),
            "pending",
            None,
        ),
    )
    trail = primary.History(
        db, parent, selected, effect, sweep, measurements, claim, ()
    )
    step, owner = claims_fixture.checked_handoff(trail)
    step["boundary"] = "handoff"
    with claims_fixture.prepared(step, owner) as call:
        assert call.request.intake and previous and claimed_original
        item = Exchange(
            call,
            trail,
            call.request.intake,
            selected,
            tuple(observed),
            selected[1],
            None,
            previous,
            claimed_original,
            (),
        )
        assert item.call.check().verdict == "allow"
        assert decide(item) == Decision("hold", expected_reason, "inspect_effects")


@pytest.mark.parametrize("order", [(0, 1, 2), (1, 0, 2), (0, 2, 1)])
def test_carried_answers_must_keep_original_decision_order(
    tmp_path: Path, order: tuple[int, ...]
) -> None:
    item = exchange(
        tmp_path,
        carry="scope",
        carry_after=(2, 4, 6),
        carry_order=order,
    )
    by_current = {link.current: link.original for link in item.carried}
    orig_answers = [by_current[s.decision].position for s in item.sources]
    cur_answers = [s.decision.position for s in item.sources]
    assert cur_answers == sorted(cur_answers)
    assert all(
        by_current[s.probe].position
        < by_current[s.decision].position
        < item.trail.effect.position
        for s in item.sources
    )
    assert item.call.check().verdict == "allow"
    if order == (0, 1, 2):
        assert orig_answers == sorted(orig_answers)
        assert decide(item) == Decision("allow")
    else:
        assert orig_answers != sorted(orig_answers)
        assert decide(item) == Decision("hold", "decision_order", "inspect_effects")


type _Verdict = Literal["CONFIRMED", "REFUTED", "UNPROVEN"]
type _ActionTaken = Literal["proceed", "withdraw", "hold", "investigate", "revise"]


def _revised_disposition_exchange(
    root: Path,
    *,
    verdict: _Verdict,
    action_taken: _ActionTaken,
    change: str,
    carry: str = "",
) -> Exchange:
    """Build a three-question exchange whose first answer has the given earlier disposition."""
    tenant_project = digest("acme")
    db = primary.store(root, tenant_project)
    generation = 1
    run = digest("prior-run") if carry == "run" else primary.RUN
    expiry = 10**9

    def put_rec(
        name: str,
        record: d.Record,
        previous_pin: d.VersionRef | None = None,
        seq: int | None = None,
    ) -> d.VersionRef:
        ev = primary.event(name, record, project=tenant_project, generation=generation)
        if previous_pin is not None:
            ev = replace(
                ev,
                ref=replace(ev.ref, record_id=previous_pin.ref.record_id),
                sequence=previous_pin.revision + 1 if seq is None else seq,
            )
        return db.append(
            replace(ev, provenance=replace(ev.provenance, run=run)),
            expected_revision=previous_pin.revision if previous_pin else 0,
        ).version

    parent = put_rec(
        "scope",
        replace(primary.SCOPE, expires=clock.utc_stamp(expiry))
        if carry == "run"
        else primary.SCOPE,
    )
    sentences = (
        "The caller holds the lock through the write.",
        "The destination belongs to the selected scope.",
        "The reader verifies the whole artifact.",
    )
    decisions: list[d.VersionRef] = []
    observed: list[Evidence] = []
    previous: d.VersionRef | None = None
    original: d.PremiseCheckpoint | None = None
    previous_run: str | None = None
    revised: d.VersionRef | None = None

    for i in range(3):
        question = digest(f"counterexample-{i}")
        body = d.PremiseCheckpoint(
            parent,
            "approval",
            "edit",
            sentences[i],
            question,
            digest(f"expected-{i}"),
            digest(f"source-{i}"),
            digest(f"bytes-{i}"),
            digest(f"observed-{i}"),
            "CONFIRMED",
            "proceed",
            primary.PIN,
        )
        if i == 0:
            prior_premise = (
                "A separate helper protects the write."
                if change == "changed-premise"
                else body.premise
            )
            prior_digest = (
                digest("prior-bytes")
                if change == "changed-source-digest"
                else body.source_digest
            )
            prior_counterexample = (
                digest("other-counterexample")
                if change in ("swapped-counterexample", "changed-premise")
                else body.counterexample
            )
            prior_actual = (
                body.actual if change == "same-actual" else digest("unprotected")
            )
            original = replace(
                body,
                premise=prior_premise,
                source_digest=prior_digest,
                counterexample=prior_counterexample,
                actual=prior_actual,
                verdict=verdict,
                action_taken=action_taken,
            )
            previous_run = run
            previous = put_rec("decision-0", original)
            head = previous
            if change == "intervening-withdrawal":
                head = db.invalidate(
                    previous.ref,
                    "changed_input",
                    expected_revision=1,
                    event_id=digest("wd-d13")[:32],
                    sequence=2,
                    provenance=primary.RECORDER,
                ).version
                generation += 1
                parent = put_rec("scope", primary.SCOPE, previous_pin=parent)
                body = replace(body, parent=parent)
            probe = put_rec(
                "evidence-0",
                replace(
                    primary.observation(parent, "evidence"),
                    coverage=d.Coverage(1, 1, body.expected, body.actual),
                ),
            )
            decision = put_rec("revised", body, previous_pin=head)
            revised = decision
        else:
            probe = put_rec(
                f"evidence-{i}",
                replace(
                    primary.observation(parent, "evidence"),
                    coverage=d.Coverage(1, 1, body.expected, body.actual),
                ),
            )
            decision = put_rec(f"decision-{i}", body)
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

    effect = put_rec("effect", primary.observation(parent, "artifact"))
    carried: list[Link] = []
    if carry:
        prior_run = run
        run = primary.RUN
        if carry == "scope":
            generation += 1
            parent = put_rec("scope", primary.SCOPE, previous_pin=parent)
        else:
            assert isinstance(db.clock, clock.ManualClock)
            db.clock.set(expiry)
            parent = put_rec("renewed", primary.SCOPE)
        same_family = carry == "scope"

        def copy_rec(name: str, pin: d.VersionRef) -> d.VersionRef:
            old_rec = db.check_current(pin).record
            assert isinstance(old_rec, d.PremiseCheckpoint | d.Observation)
            new_pin = put_rec(
                name,
                replace(old_rec, parent=parent),
                previous_pin=pin if same_family else None,
            )
            carried.append(Link(new_pin, pin, old_rec, prior_run))
            return new_pin

        for index, row in enumerate(observed):
            new_probe = copy_rec(f"carried-probe-{index}", row.probe)
            decisions[index] = copy_rec(f"carried-answer-{index}", row.decision)
            old_b = carried[-1].body
            assert isinstance(old_b, d.PremiseCheckpoint)
            observed[index] = replace(
                row,
                probe=new_probe,
                decision=decisions[index],
                checkpoint=premise.checkpoint_digest(replace(old_b, parent=parent)),
            )
        effect = copy_rec("carried-effect", effect)

    measurements = tuple(
        put_rec(subject, primary.observation(parent, subject))
        for subject in primary.SUBJECTS[2:]
    )
    sweep = put_rec("sweep", primary.observation(parent, "ownership"))
    selected = tuple(decisions)
    claim = put_rec(
        "claim",
        d.Claim(
            digest("proposed"),
            "status",
            "supported",
            "checked",
            ("read",),
            (d.Evidence(digest("artifact"), "outcome"),),
            (parent, *selected, effect, sweep),
            "pending",
            None,
        ),
    )
    trail = primary.History(
        db, parent, selected, effect, sweep, measurements, claim, ()
    )
    step, owner = claims_fixture.checked_handoff(trail)
    step["boundary"] = "acceptance"
    with claims_fixture.prepared(step, owner) as call:
        req = call.request
        assert req.intake and req.scope and previous and original
        tested = observed[1]
        expected = db.check_current(tested.decision).record
        assert isinstance(expected, d.PremiseCheckpoint)
        test = replace(
            primary.observation(req.scope, "evidence"),
            role=req.role,
            runtime=req.intake.runtime,
            outcome=d.ObservationStatus.OK,
            gaps=(),
            coverage=d.Coverage(1, 1, expected.expected, tested.actual),
        )
        reopen = primary.event("reopened", test, project=tenant_project)
        retest_pin = db.append(
            replace(
                reopen,
                ref=replace(reopen.ref, key=req.scope.ref.key),
                provenance=replace(reopen.provenance, run=req.run, source="recorder"),
            ),
            expected_revision=0,
        ).version
        return Exchange(
            call,
            trail,
            req.intake,
            selected,
            tuple(observed),
            selected[1],
            Reread(tested, req.actor, req.run, retest_pin),
            previous,
            original,
            tuple(carried),
            previous_run=previous_run,
            revised=revised,
        )


@pytest.mark.parametrize(
    ("verdict", "action_taken", "change"),
    [
        ("REFUTED", "withdraw", "changed-premise"),
        ("REFUTED", "hold", "changed-premise"),
        ("REFUTED", "hold", "changed-source-digest"),
        ("UNPROVEN", "hold", "same-question"),
        ("UNPROVEN", "hold", "changed-premise"),
        ("UNPROVEN", "withdraw", "same-question"),
        ("UNPROVEN", "withdraw", "changed-premise"),
    ],
)
def test_revised_answer_accepts_every_2e_published_and_approved_disposition(
    tmp_path: Path,
    verdict: _Verdict,
    action_taken: _ActionTaken,
    change: str,
) -> None:
    with scope_fixture("acme", action="edit", targets=(prior.X,)) as trial:
        case = prior.dispute(trial)
        assert isinstance(case.objection.body, d.PremiseCheckpoint)
        dispute_body = replace(
            case.objection.body,
            premise="A separate helper protects the write."
            if change == "changed-premise"
            else case.objection.body.premise,
            source_digest=digest("prior-bytes")
            if change == "changed-source-digest"
            else case.objection.body.source_digest,
            verdict=verdict,
            action_taken=action_taken,
        )
        case = replace(case, objection=replace(case.objection, body=dispute_body))
        plan = prior.prepared(case)
        receipt = plan.release()
        assert (
            plan.approval.held.position
            < plan.approval.proof.position
            < receipt.version.position
        )
        assert plan.check(receipt).verdict == "allow"

    for carry in ("", "scope", "run"):
        item = _revised_disposition_exchange(
            tmp_path / (carry or "current"),
            verdict=verdict,
            action_taken=action_taken,
            change=change,
            carry=carry,
        )
        assert item.previous and item.original
        view = item.trail.db.check_current(item.previous)
        assert view.fate and view.fate.original.body == item.original
        assert (item.original.verdict, item.original.action_taken) == (
            verdict,
            action_taken,
        )
        assert item.call.check().verdict == "allow"
        assert decide(item) == Decision("allow"), (verdict, action_taken, change, carry)


@pytest.mark.parametrize(
    ("verdict", "action_taken", "change", "expected"),
    [
        ("REFUTED", "revise", "changed-premise", Decision("allow")),
        (
            "REFUTED",
            "hold",
            "unchanged-premise-and-source",
            Decision("hold", "unanchored", "inspect_effects"),
        ),
        (
            "REFUTED",
            "withdraw",
            "unchanged-premise-and-source",
            Decision("hold", "unanchored", "inspect_effects"),
        ),
        (
            "UNPROVEN",
            "hold",
            "swapped-counterexample",
            Decision("hold", "unanchored", "inspect_effects"),
        ),
        (
            "UNPROVEN",
            "withdraw",
            "swapped-counterexample",
            Decision("hold", "unanchored", "inspect_effects"),
        ),
        (
            "UNPROVEN",
            "hold",
            "same-actual",
            Decision("hold", "unanchored", "inspect_effects"),
        ),
        (
            "UNPROVEN",
            "withdraw",
            "same-actual",
            Decision("hold", "unanchored", "inspect_effects"),
        ),
        (
            "CONFIRMED",
            "hold",
            "changed-premise",
            Decision("hold", "unanchored", "inspect_effects"),
        ),
        (
            "CONFIRMED",
            "withdraw",
            "changed-premise",
            Decision("hold", "unanchored", "inspect_effects"),
        ),
        (
            "REFUTED",
            "investigate",
            "changed-premise",
            Decision("hold", "unanchored", "inspect_effects"),
        ),
        (
            "UNPROVEN",
            "investigate",
            "same-question",
            Decision("hold", "unanchored", "inspect_effects"),
        ),
        (
            "REFUTED",
            "hold",
            "intervening-withdrawal",
            Decision("hold", "revoked", "inspect_effects"),
        ),
    ],
)
def test_revised_answer_keeps_change_and_disposition_guards(
    tmp_path: Path,
    verdict: _Verdict,
    action_taken: _ActionTaken,
    change: str,
    expected: Decision,
) -> None:
    if verdict == "CONFIRMED" or action_taken == "investigate":
        with scope_fixture("acme", action="edit", targets=(prior.X,)) as trial:
            case = prior.dispute(trial)
            assert isinstance(case.objection.body, d.PremiseCheckpoint)
            bad_body = replace(
                case.objection.body, verdict=verdict, action_taken=action_taken
            )
            with pytest.raises(HarnessError, match="premise_invalid"):
                replace(case, objection=replace(case.objection, body=bad_body)).hold()

    item = _revised_disposition_exchange(
        tmp_path,
        verdict=verdict,
        action_taken=action_taken,
        change=change,
    )
    assert item.call.check().verdict == "allow"
    assert decide(item) == expected


def _r3_changed_body(
    record: d.Observation | d.PremiseCheckpoint,
    parent: d.VersionRef,
    label: str,
) -> d.Observation | d.PremiseCheckpoint:
    if isinstance(record, d.PremiseCheckpoint):
        return replace(
            record,
            parent=parent,
            premise=f"Contradicting premise recorded at {label}.",
            actual=digest(f"contradicting-answer-{label}"),
        )
    if record.subject == "evidence":
        return replace(
            record,
            parent=parent,
            coverage=replace(
                record.coverage, result=digest(f"contradicting-probe-{label}")
            ),
        )
    return replace(
        record,
        parent=parent,
        coverage=replace(
            record.coverage, result=digest(f"contradicting-effect-{label}")
        ),
    )


def _r3_slot_body(
    record: d.Observation,
    parent: d.VersionRef,
    phase: Literal["unresolved", "reserved", "unmeasured"],
) -> d.Observation:
    if phase == "unmeasured":
        return replace(
            record,
            parent=parent,
            outcome=d.ObservationStatus.UNMEASURED,
            coverage=d.Coverage(1, 0, record.coverage.inventory, None),
            gaps=("unmeasured",),
        )
    if phase == "unresolved":
        return replace(
            record,
            parent=parent,
            subject="assignment",
            assignment=d.Assignment("writer", "unresolved", digest("destination")),
            outcome=d.ObservationStatus.FAILED,
            coverage=d.Coverage(1, 0),
            gaps=("failed",),
        )
    return replace(
        record,
        parent=parent,
        subject="assignment",
        assignment=d.Assignment("writer", "reserved", digest("destination")),
        outcome=d.ObservationStatus.OK,
        coverage=d.Coverage(1, 1, record.coverage.inventory, record.coverage.result),
        gaps=(),
    )


@patch.object(files, "_sync", skip_fixture_sync)
def _r3_chain_exchange(
    root: Path,
    *,
    which: Literal["probe", "answer", "effect", "revised-answer"] = "probe",
    hops: tuple[str, ...] = ("repeat",),
    omit_mid_link: bool = False,
    reverse_links: bool = False,
    change_run: bool = False,
    unrelated_records: int = 0,
    action: d.Action = "edit",
) -> tuple[Exchange, d.VersionRef, d.VersionRef, list[d.VersionRef]]:
    """Build a real SQLite exchange with explicit per-hop carry histories."""
    tenant_project = digest("acme")
    db = primary.store(root, tenant_project)
    generation = 1
    scope_idx = 0
    step_clock = 0
    run = digest("r3-run-0") if change_run else primary.RUN
    base_scope = replace(primary.SCOPE, allowed=(action,))
    sequences: dict[d.Family, int] = {}

    def put_rec(
        name: str,
        record: d.Record,
        *,
        previous_pin: d.VersionRef | None = None,
        provenance: d.Provenance | None = None,
        run_id: str | None = None,
        gen: int | None = None,
        seq: int | None = None,
    ) -> d.VersionRef:
        g = generation if gen is None else gen
        key = d.DecisionKey(
            primary.TENANT,
            tenant_project,
            primary.UNIT,
            action,
            g,
            digest(f"{name}/{g}/{seq if seq is not None else 0}"),
        )
        record_id = previous_pin.ref.record_id if previous_pin else digest(name)
        ref = d.RecordRef(key, record.kind, record_id)
        proposed = (
            seq
            if seq is not None
            else (previous_pin.revision + 1 if previous_pin is not None else 1)
        )
        sequence = max(proposed, sequences.get(ref.family, 0) + 1)
        sequences[ref.family] = sequence
        base_prov = primary.ORIGIN if isinstance(record, d.Scope) else primary.RECORDER
        prov = provenance if provenance is not None else base_prov
        if run_id is not None:
            prov = replace(prov, run=run_id)
        elif provenance is None:
            prov = replace(prov, run=run)
        ev = d.Event(ref, key.input_digest[:32], sequence, prov, record)
        return db.append(
            ev, expected_revision=previous_pin.revision if previous_pin else 0
        ).version

    def make_scope(
        *, previous_pin: d.VersionRef | None = None, expire_after: bool = False
    ) -> tuple[d.VersionRef, int | None]:
        nonlocal generation, scope_idx, step_clock
        scope_idx += 1
        if previous_pin is not None:
            generation += 1
        expiry = step_clock + 10**9 if expire_after else None
        body = (
            replace(base_scope, expires=clock.utc_stamp(expiry))
            if expiry is not None
            else base_scope
        )
        pin = put_rec(f"r3-scope-{scope_idx}", body, previous_pin=previous_pin)
        return pin, expiry

    def next_scope(
        current_scope: d.VersionRef,
        current_expiry: int | None,
        *,
        fresh_family: bool,
        expire_next: bool = False,
        next_run: str | None = None,
    ) -> tuple[d.VersionRef, int | None]:
        nonlocal run, step_clock
        if next_run is not None:
            run = next_run
        if fresh_family:
            assert current_expiry is not None
            assert isinstance(db.clock, clock.ManualClock)
            step_clock = current_expiry
            db.clock.set(step_clock)
            return make_scope(previous_pin=None, expire_after=expire_next)
        return make_scope(previous_pin=current_scope, expire_after=expire_next)

    parent, parent_expiry = make_scope(expire_after=True)
    for idx in range(unrelated_records):
        put_rec(f"unrelated-{idx}", primary.observation(parent, "read"))

    sentences = (
        "The caller holds the lock through the write.",
        "The destination belongs to the selected scope.",
        "The reader verifies the whole artifact.",
    )
    carried: list[Link] = []
    decisions: list[d.VersionRef] = []
    observed: list[Evidence] = []
    previous = original = effect = revised = None
    previous_run: str | None = None
    target_original: d.VersionRef | None = None
    target_scope = parent
    interior_pins: list[d.VersionRef] = []

    def apply_hops(
        tag: str,
        start_pins: list[d.VersionRef],
        target_index: int,
    ) -> list[d.VersionRef]:
        nonlocal parent, parent_expiry, run
        pins_now = list(start_pins)
        orig_bodies: list[d.Observation | d.PremiseCheckpoint] = []
        for p in pins_now:
            rec = db.check_current(p).record
            assert isinstance(rec, d.Observation | d.PremiseCheckpoint)
            orig_bodies.append(rec)
        # Track active carry-hop anchor per pin (starts at start_pins, moves on cross-family).
        hop_start = list(pins_now)
        hop_body = list(orig_bodies)
        hop_run = [run for _ in pins_now]
        deferred_touches: list[
            tuple[d.VersionRef, d.Observation | d.PremiseCheckpoint, str]
        ] = []
        # When omit_mid_link is True, leave non-target pins untouched until final scope
        # so they emit a single clean cross-family link and isolate target_index.
        active_indices = [target_index] if omit_mid_link else list(range(len(pins_now)))

        for h_idx, hop in enumerate(hops):
            is_last_hop = h_idx == len(hops) - 1
            step_run = (
                primary.RUN
                if change_run and is_last_hop
                else digest(f"r3-run-{h_idx + 1}")
                if change_run
                else None
            )
            if hop in ("cross", "cross-then-touch", "cross-then-withdraw"):
                prev_pins = list(pins_now)
                prev_bodies = [replace(b, parent=parent) for b in orig_bodies]
                prev_run = run
                if parent_expiry is None:
                    parent, parent_expiry = next_scope(
                        parent,
                        parent_expiry,
                        fresh_family=False,
                        expire_next=True,
                    )
                parent, parent_expiry = next_scope(
                    parent,
                    parent_expiry,
                    fresh_family=True,
                    expire_next=True,
                    next_run=step_run,
                )
                for idx in active_indices:
                    old_pin = prev_pins[idx]
                    if hop_start[idx] != old_pin:
                        carried.append(
                            Link(old_pin, hop_start[idx], hop_body[idx], hop_run[idx])
                        )
                    new_body = replace(orig_bodies[idx], parent=parent)
                    new_pin = put_rec(f"{tag}-h{h_idx}-p{idx}", new_body)
                    pins_now[idx] = new_pin
                    if idx == target_index and omit_mid_link and not is_last_hop:
                        continue
                    carried.append(Link(new_pin, old_pin, prev_bodies[idx], prev_run))
                    hop_start[idx] = new_pin
                    hop_body[idx] = new_body
                    hop_run[idx] = run
                if hop in ("cross-then-touch", "cross-then-withdraw"):
                    deferred_touches.append(
                        (
                            prev_pins[target_index],
                            orig_bodies[target_index],
                            "withdraw" if hop == "cross-then-withdraw" else "repeat",
                        )
                    )
            elif hop == "same-parent":
                for idx in active_indices:
                    if idx != target_index:
                        continue
                    cur_pin = pins_now[idx]
                    same_body = replace(orig_bodies[idx], parent=parent)
                    mid = put_rec(
                        f"{tag}-h{h_idx}-same",
                        same_body,
                        previous_pin=cur_pin,
                        gen=cur_pin.ref.key.scope_revision,
                    )
                    interior_pins.append(mid)
                    pins_now[idx] = mid
                parent, parent_expiry = next_scope(
                    parent,
                    parent_expiry,
                    fresh_family=False,
                    expire_next=True,
                    next_run=step_run,
                )
                for idx in active_indices:
                    new_body = replace(orig_bodies[idx], parent=parent)
                    pins_now[idx] = put_rec(
                        f"{tag}-h{h_idx}-after-same-{idx}",
                        new_body,
                        previous_pin=pins_now[idx],
                    )
            elif hop in (
                "aba",
                "aba-then-repeat",
                "different-recorder",
                "unresolved",
                "reserved",
                "unmeasured",
            ):
                mid_run = digest(f"r3-run-{h_idx + 1}-mid") if change_run else None
                parent, parent_expiry = next_scope(
                    parent,
                    parent_expiry,
                    fresh_family=False,
                    expire_next=True,
                    next_run=mid_run,
                )
                for idx in active_indices:
                    cur_pin = pins_now[idx]
                    if idx == target_index:
                        if hop in ("aba", "aba-then-repeat"):
                            mid_body = _r3_changed_body(
                                orig_bodies[idx], parent, f"h{h_idx}"
                            )
                            mid_prov = None
                        elif hop == "different-recorder":
                            mid_body = replace(orig_bodies[idx], parent=parent)
                            mid_prov = replace(
                                primary.RECORDER,
                                source_id=digest(f"other-recorder-{h_idx}"),
                                run=run,
                            )
                        else:
                            orig_rec = orig_bodies[idx]
                            assert isinstance(orig_rec, d.Observation)
                            slot_phase: Literal[
                                "unresolved", "reserved", "unmeasured"
                            ] = (
                                "unresolved"
                                if hop == "unresolved"
                                else "reserved"
                                if hop == "reserved"
                                else "unmeasured"
                            )
                            mid_body = _r3_slot_body(orig_rec, parent, slot_phase)
                            mid_prov = None
                        mid = put_rec(
                            f"{tag}-h{h_idx}-mid-{idx}",
                            mid_body,
                            previous_pin=cur_pin,
                            provenance=mid_prov,
                        )
                        interior_pins.append(mid)
                        pins_now[idx] = mid
                    else:
                        pins_now[idx] = put_rec(
                            f"{tag}-h{h_idx}-clean1-{idx}",
                            replace(orig_bodies[idx], parent=parent),
                            previous_pin=cur_pin,
                        )
                restore_run = (
                    step_run
                    if hop != "aba-then-repeat"
                    else (digest(f"r3-run-{h_idx + 1}-rest") if change_run else None)
                )
                parent, parent_expiry = next_scope(
                    parent,
                    parent_expiry,
                    fresh_family=False,
                    expire_next=True,
                    next_run=restore_run,
                )
                if omit_mid_link and is_last_hop and hop != "aba-then-repeat":
                    for idx in range(len(pins_now)):
                        if idx == target_index:
                            continue
                        new_body = replace(orig_bodies[idx], parent=parent)
                        new_pin = put_rec(f"{tag}-final-other-{idx}", new_body)
                        carried.append(
                            Link(new_pin, hop_start[idx], hop_body[idx], hop_run[idx])
                        )
                        pins_now[idx] = new_pin
                        hop_start[idx] = new_pin
                for idx in active_indices:
                    pins_now[idx] = put_rec(
                        f"{tag}-h{h_idx}-restore-{idx}",
                        replace(orig_bodies[idx], parent=parent),
                        previous_pin=pins_now[idx],
                    )
                if hop == "aba-then-repeat":
                    parent, parent_expiry = next_scope(
                        parent,
                        parent_expiry,
                        fresh_family=False,
                        expire_next=True,
                        next_run=step_run,
                    )
                    for idx in active_indices:
                        pins_now[idx] = put_rec(
                            f"{tag}-h{h_idx}-trail-{idx}",
                            replace(orig_bodies[idx], parent=parent),
                            previous_pin=pins_now[idx],
                        )
            elif hop == "repeat":
                prev_pins = list(pins_now)
                prev_bodies = [replace(b, parent=parent) for b in orig_bodies]
                prev_run = run
                parent, parent_expiry = next_scope(
                    parent,
                    parent_expiry,
                    fresh_family=False,
                    expire_next=True,
                    next_run=step_run,
                )
                for idx in active_indices:
                    old_pin = prev_pins[idx]
                    if hop_start[idx] != old_pin:
                        carried.append(
                            Link(old_pin, hop_start[idx], hop_body[idx], hop_run[idx])
                        )
                    new_body = replace(orig_bodies[idx], parent=parent)
                    mid = put_rec(
                        f"{tag}-h{h_idx}-rep-{idx}",
                        new_body,
                        previous_pin=old_pin,
                    )
                    if idx == target_index and not is_last_hop:
                        interior_pins.append(mid)
                    pins_now[idx] = mid
                    carried.append(Link(mid, old_pin, prev_bodies[idx], prev_run))
                    hop_start[idx] = mid
                    hop_body[idx] = new_body
                    hop_run[idx] = run
            else:
                raise AssertionError(f"unknown hop: {hop}")

        for idx, final_pin in enumerate(pins_now):
            if hop_start[idx] != final_pin:
                carried.append(
                    Link(final_pin, hop_start[idx], hop_body[idx], hop_run[idx])
                )
        for old_pin, old_body, touch_kind in deferred_touches:
            if touch_kind == "withdraw":
                reason = (
                    "changed_input"
                    if isinstance(old_body, d.PremiseCheckpoint)
                    else "intervening_change"
                )
                inv_seq = max(
                    old_pin.revision + 1, sequences.get(old_pin.ref.family, 0) + 1
                )
                sequences[old_pin.ref.family] = inv_seq
                db.invalidate(
                    old_pin.ref,
                    reason,
                    expected_revision=old_pin.revision,
                    event_id=digest(f"late-wd-{old_pin.position}")[:32],
                    sequence=inv_seq,
                    provenance=primary.RECORDER,
                )
            else:
                put_rec(
                    f"late-touch-{old_pin.position}",
                    replace(old_body, parent=parent),
                    previous_pin=old_pin,
                )
        return pins_now

    for i in range(3):
        question = digest(f"counterexample-{i}")
        body = d.PremiseCheckpoint(
            parent,
            "approval",
            action,
            sentences[i],
            question,
            digest(f"expected-{i}"),
            digest(f"source-{i}"),
            digest(f"bytes-{i}"),
            digest(f"observed-{i}"),
            "CONFIRMED",
            "proceed",
            primary.PIN,
        )
        if which == "revised-answer" and i == 0:
            original = replace(
                body,
                premise="A separate helper protects the write.",
                actual=digest("unprotected"),
                verdict="REFUTED",
                action_taken="hold",
            )
            previous_run = run
            previous = put_rec("decision-0", original)
        probe_body = replace(
            primary.observation(parent, "evidence"),
            coverage=d.Coverage(1, 1, body.expected, body.actual),
        )
        probe = put_rec(f"evidence-{i}", probe_body)
        if i == 0 and which == "probe":
            target_scope = parent
            target_original = probe
            (probe,) = apply_hops("probe", [probe], 0)
            body = replace(body, parent=parent)
        if which == "revised-answer" and i == 0:
            assert previous is not None
            decision = put_rec("revised", body, previous_pin=previous, seq=2)
            revised = decision
        else:
            decision = put_rec(f"decision-{i}", body)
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
        if i == 0 and which in ("answer", "revised-answer"):
            target_scope = parent
            target_original = decision
            new_probe, new_decision = apply_hops("answer", [probe, decision], 1)
            decisions[0] = new_decision
            observed[0] = replace(
                observed[0],
                probe=new_probe,
                decision=new_decision,
                checkpoint=premise.checkpoint_digest(replace(body, parent=parent)),
            )

    effect = put_rec("effect", primary.observation(parent, "artifact"))
    if which == "effect":
        target_scope = parent
        target_original = effect
        flat: list[d.VersionRef] = []
        for row in observed:
            flat.extend((row.probe, row.decision))
        flat.append(effect)
        updated = apply_hops("effect", flat, len(flat) - 1)
        for idx, row in enumerate(observed):
            new_p, new_d = updated[2 * idx], updated[2 * idx + 1]
            cur_body = db.check_current(new_d).record
            assert isinstance(cur_body, d.PremiseCheckpoint)
            decisions[idx] = new_d
            observed[idx] = replace(
                row,
                probe=new_p,
                decision=new_d,
                checkpoint=premise.checkpoint_digest(cur_body),
            )
        effect = updated[-1]

    measurements = tuple(
        put_rec(subject, primary.observation(parent, subject))
        for subject in primary.SUBJECTS[2:]
    )
    sweep = put_rec("sweep", primary.observation(parent, "ownership"))
    selected = tuple(decisions)
    claim = put_rec(
        "claim",
        d.Claim(
            digest("proposed"),
            "status",
            "supported",
            "checked",
            ("read",),
            (d.Evidence(digest("artifact"), "outcome"),),
            (parent, *selected, effect, sweep),
            "pending",
            None,
        ),
    )
    trail = primary.History(
        db, parent, selected, effect, sweep, measurements, claim, ()
    )
    step, owner = claims_fixture.checked_handoff(trail)
    step["boundary"] = "acceptance"
    with claims_fixture.prepared(step, owner) as call:
        req = call.request
        assert req.intake and req.scope and req.intake.boundary == "handoff"
        tested = observed[1]
        expected = db.check_current(tested.decision).record
        assert isinstance(expected, d.PremiseCheckpoint)
        test = replace(
            primary.observation(req.scope, "evidence"),
            role=req.role,
            runtime=req.intake.runtime,
            outcome=d.ObservationStatus.OK,
            gaps=(),
            coverage=d.Coverage(1, 1, expected.expected, tested.actual),
        )
        reopen = primary.event("reopened", test, project=tenant_project)
        retest_pin = db.append(
            replace(
                reopen,
                ref=replace(reopen.ref, key=req.scope.ref.key),
                provenance=replace(reopen.provenance, run=req.run, source="recorder"),
            ),
            expected_revision=0,
        ).version
        links = tuple(reversed(carried)) if reverse_links else tuple(carried)
        assert target_original is not None
        return (
            Exchange(
                call,
                trail,
                req.intake,
                selected,
                tuple(observed),
                selected[1],
                Reread(tested, req.actor, req.run, retest_pin),
                previous,
                original,
                links,
                previous_run,
                revised,
            ),
            target_scope,
            target_original,
            interior_pins,
        )


@pytest.mark.parametrize("which", ["probe", "answer", "effect"])
@pytest.mark.parametrize("trailing_repeat", [False, True])
def test_same_family_carry_rejects_intervening_content_change_restored(
    tmp_path: Path,
    which: Literal["probe", "answer", "effect"],
    trailing_repeat: bool,
) -> None:
    hop = "aba-then-repeat" if trailing_repeat else "aba"
    item, _, orig, _ = _r3_chain_exchange(tmp_path, which=which, hops=(hop,))
    view = item.trail.db.check_current(orig)
    assert view.fate is not None
    assert view.fate.interruption is None
    assert view.fate.worst is not None and view.fate.worst.cause == "replaced"
    assert view.fate.witness("changed") is not None
    assert (view.fate.witness("repeat") is not None) == trailing_repeat
    assert item.call.check().verdict == "allow"
    assert decide(item) == Decision("hold", "unanchored", "inspect_effects")


@pytest.mark.parametrize("fault", ["same-parent", "different-recorder"])
def test_same_family_carry_rejects_same_parent_rewrite_and_provenance_change(
    tmp_path: Path, fault: str
) -> None:
    item, _, orig, _ = _r3_chain_exchange(tmp_path, which="probe", hops=(fault,))
    view = item.trail.db.check_current(orig)
    assert view.fate is not None and view.fate.interruption is None
    if fault == "same-parent":
        assert view.fate.witness("same") is not None
        assert view.fate.witness("repeat") is not None
    else:
        assert view.fate.witness("changed") is not None
    assert item.call.check().verdict == "allow"
    assert decide(item) == Decision("hold", "unanchored", "inspect_effects")


def test_same_family_carry_after_d13_correction_rejects_intervening_change(
    tmp_path: Path,
) -> None:
    control, _, orig_ok, _ = _r3_chain_exchange(
        tmp_path / "control",
        which="revised-answer",
        hops=("repeat",),
        change_run=True,
    )
    ok_view = control.trail.db.check_current(orig_ok)
    assert ok_view.fate is not None
    assert ok_view.fate.witness("repeat") is not None
    assert all(kind == "repeat" for kind, _ in ok_view.fate.witnesses)
    assert decide(control) == Decision("allow")

    bad, _, orig_bad, _ = _r3_chain_exchange(
        tmp_path / "attack", which="revised-answer", hops=("aba",)
    )
    bad_view = bad.trail.db.check_current(orig_bad)
    assert bad_view.fate is not None
    assert bad_view.fate.witness("changed") is not None
    assert bad.call.check().verdict == "allow"
    assert decide(bad) == Decision("hold", "unanchored", "inspect_effects")


def test_ordinary_restart_under_renewed_grant_carries_as_repeat(
    tmp_path: Path,
) -> None:
    item, _, _, _ = _r3_chain_exchange(
        tmp_path, which="effect", hops=("repeat", "repeat"), change_run=True
    )
    db = item.trail.db
    for link in item.carried:
        fate = db.check_current(link.original).fate
        assert fate is not None
        assert fate.witness("repeat") is not None
        assert all(kind == "repeat" for kind, _ in fate.witnesses)
        assert fate.original.provenance.run != item.request.run
    with patch.object(db, "check_many", wraps=db.check_many) as snapshot:
        assert decide(item) == Decision("allow")
    assert snapshot.call_count == 2


@pytest.mark.parametrize("phase", ["unresolved", "reserved", "unmeasured"])
def test_unresolved_or_reserved_record_in_between_holds_as_failed(
    tmp_path: Path, phase: Literal["unresolved", "reserved", "unmeasured"]
) -> None:
    item, _, orig, _ = _r3_chain_exchange(
        tmp_path,
        which="probe",
        hops=(phase,),
        action="assign" if phase in ("unresolved", "reserved") else "edit",
    )
    view = item.trail.db.check_current(orig)
    assert view.fate is not None
    expected_class: d.PinClass = "failed" if phase == "unmeasured" else phase
    assert view.fate.witness(expected_class) is not None
    assert view.fate.interruption is not None
    assert view.fate.interruption.cause == "failed"
    assert item.call.check().verdict == "allow"
    assert decide(item) == Decision("hold", "failed", "inspect_effects")


def test_view_unproved_holds_in_real_store(tmp_path: Path) -> None:
    item, _, orig, interior = _r3_chain_exchange(
        tmp_path, which="probe", hops=("repeat", "repeat")
    )
    assert len(interior) == 1
    mid = interior[0]
    db = item.trail.db
    with database.connection(db.root / "history", write=True) as conn:
        conn.execute("UPDATE ev SET body=x'FF' WHERE p=?", (mid.position,))
    broken = db.check_current(orig)
    assert broken.status == "gap"
    assert broken.gaps == ("incomplete_history",)
    assert broken.unproved == mid
    assert db.check_current(item.sources[0].probe).status == "current"
    assert decide(item) == Decision("hold", "incomplete_history", "reconcile_history")


@pytest.mark.parametrize("target", ["live", "history", "scope"])
def test_synthetic_view_unproved_without_gaps_holds(
    tmp_path: Path, target: Literal["live", "history", "scope"]
) -> None:
    item, old_scope, orig, _ = _r3_chain_exchange(
        tmp_path, which="probe", hops=("repeat",)
    )
    assert decide(item) == Decision("allow")
    pin = (
        item.sources[0].probe
        if target == "live"
        else orig
        if target == "history"
        else old_scope
    )
    db = item.trail.db
    read = db.check_many

    def with_unproved(
        pins: tuple[d.VersionRef, ...], **kwargs: Any
    ) -> tuple[d.View, ...]:
        values = list(read(pins, **kwargs))
        if pin in pins:
            idx = pins.index(pin)
            values[idx] = replace(values[idx], unproved=pin)
        return tuple(values)

    with patch.object(db, "check_many", side_effect=with_unproved):
        assert decide(item) == Decision("hold", "unanchored", "inspect_effects")


@pytest.mark.parametrize("which", ["probe", "answer", "effect"])
def test_cross_family_carry_rejects_intervening_change_inside_new_family(
    tmp_path: Path, which: Literal["probe", "answer", "effect"]
) -> None:
    item, _, orig, _ = _r3_chain_exchange(
        tmp_path, which=which, hops=("cross", "aba"), omit_mid_link=True
    )
    view = item.trail.db.check_current(orig)
    assert view.fate is not None and not view.fate.witnesses
    assert view.version == orig
    assert item.call.check().verdict == "allow"
    assert decide(item) == Decision("hold", "unanchored", "inspect_effects")


@pytest.mark.parametrize("which", ["probe", "answer", "effect", "revised-answer"])
@pytest.mark.parametrize("reverse_links", [False, True])
def test_carried_chain_cross_then_same_family_allows(
    tmp_path: Path,
    which: Literal["probe", "answer", "effect", "revised-answer"],
    reverse_links: bool,
) -> None:
    item, _, orig, _ = _r3_chain_exchange(
        tmp_path,
        which=which,
        hops=("cross", "repeat"),
        reverse_links=reverse_links,
        change_run=True,
    )
    orig_view = item.trail.db.check_current(orig)
    assert orig_view.fate is not None and not orig_view.fate.witnesses
    assert decide(item) == Decision("allow")


@pytest.mark.parametrize(
    ("hops", "expected"),
    [
        (("repeat", "cross"), Decision("allow")),
        (("aba", "cross"), Decision("hold", "unanchored", "inspect_effects")),
        (("same-parent", "cross"), Decision("hold", "unanchored", "inspect_effects")),
        (
            ("repeat", "cross-then-touch"),
            Decision("hold", "unanchored", "inspect_effects"),
        ),
        (
            ("repeat", "cross-then-withdraw"),
            Decision("hold", "revoked", "inspect_effects"),
        ),
        (("cross", "aba"), Decision("hold", "unanchored", "inspect_effects")),
    ],
)
def test_carried_chain_proves_every_hop_on_its_own_interval(
    tmp_path: Path, hops: tuple[str, ...], expected: Decision
) -> None:
    item, _, _, _ = _r3_chain_exchange(tmp_path, which="probe", hops=hops)
    assert item.call.check().verdict == "allow"
    assert decide(item) == expected


@pytest.mark.parametrize(
    "fault",
    [
        "dangling",
        "duplicate-live-current",
        "duplicate-intermediate-current",
        "self-link-live",
        "self-link-historical",
    ],
)
def test_malformed_carry_links_are_refused_with_actionable_reason(
    tmp_path: Path, fault: str
) -> None:
    base_hops = (
        ("cross", "repeat")
        if fault == "duplicate-intermediate-current"
        else ("repeat",)
    )
    item, _, orig, _ = _r3_chain_exchange(tmp_path, which="probe", hops=base_hops)
    db = item.trail.db
    live_probe = item.sources[0].probe
    live_body = db.check_current(live_probe).record
    orig_body = db.check_current(orig).record
    assert isinstance(live_body, d.Observation) and isinstance(orig_body, d.Observation)
    if fault == "dangling":
        assert isinstance(db.clock, clock.ManualClock)
        now = db.clock.now_ns()
        extra_scope = db.append(
            primary.event(
                "dangling-scope",
                replace(primary.SCOPE, expires=clock.utc_stamp(now + 10**8)),
                project=digest("acme"),
            ),
            expected_revision=0,
        ).version
        extra_orig_body = replace(
            primary.observation(extra_scope, "evidence"),
            coverage=live_body.coverage,
        )
        extra_orig = db.append(
            primary.event("dangling-orig", extra_orig_body, project=digest("acme")),
            expected_revision=0,
        ).version
        db.clock.set(now + 10**8)
        extra_cur = db.append(
            primary.event(
                "dangling-cur",
                replace(extra_orig_body, parent=item.trail.scope),
                project=digest("acme"),
            ),
            expected_revision=0,
        ).version
        links = (
            *item.carried,
            Link(extra_cur, extra_orig, extra_orig_body, primary.RUN),
        )
    elif fault == "duplicate-live-current":
        assert isinstance(db.clock, clock.ManualClock)
        now = db.clock.now_ns()
        extra_scope = db.append(
            primary.event(
                "dup-scope",
                replace(primary.SCOPE, expires=clock.utc_stamp(now + 10**8)),
                project=digest("acme"),
            ),
            expected_revision=0,
        ).version
        extra_orig_body = replace(
            primary.observation(extra_scope, "evidence"),
            coverage=live_body.coverage,
        )
        extra_orig = db.append(
            primary.event("dup-orig", extra_orig_body, project=digest("acme")),
            expected_revision=0,
        ).version
        db.clock.set(now + 10**8)
        links = (
            *item.carried,
            Link(live_probe, extra_orig, extra_orig_body, primary.RUN),
        )
    elif fault == "duplicate-intermediate-current":
        mid_link = next(link for link in item.carried if link.original == orig)
        links = (*item.carried, mid_link)
    elif fault == "self-link-live":
        links = (*item.carried, Link(live_probe, live_probe, live_body, primary.RUN))
    else:
        links = (*item.carried, Link(orig, orig, orig_body, primary.RUN))
    assert decide(replace(item, carried=links)) == Decision(
        "hold", "unanchored", "inspect_effects"
    )


def test_carry_chain_cost_stays_at_fixed_batches_across_1_2_and_20_hops(
    tmp_path: Path,
) -> None:
    measurements: dict[tuple[int, int], tuple[int, int, int, int]] = {}
    for hop_count, unrelated in ((1, 0), (2, 0), (20, 0), (20, 200)):
        hops = ("cross",) * max(hop_count - 1, 0) + (
            ("repeat",) if hop_count > 1 else ("cross",)
        )
        item, _, _, _ = _r3_chain_exchange(
            tmp_path / f"h{hop_count}-u{unrelated}",
            which="probe",
            hops=hops,
            unrelated_records=unrelated,
        )
        assert len(item.carried) == hop_count
        db = item.trail.db
        with (
            patch.object(db, "check_many", wraps=db.check_many) as batch,
            patch.object(
                challenges, "_carried", wraps=getattr(challenges, "_carried")
            ) as carried_calls,
            sql_work() as sql,
        ):
            assert decide(item) == Decision("allow")
        measurements[(hop_count, unrelated)] = (
            batch.call_count,
            sql["index_reads"],
            carried_calls.call_count,
            sum(len(call.args[0]) for call in batch.call_args_list),
        )
    # Fixed store batches and SQL query count across 1, 2, and 20 hops and unrelated history.
    batches = {v[0] for v in measurements.values()}
    queries = {v[1] for v in measurements.values()}
    assert batches == {2}
    assert len(queries) == 1
    # Work in challenges.py grows strictly with link count, not unrelated history.
    assert measurements[(1, 0)][2] == 1
    assert measurements[(2, 0)][2] == 2
    assert measurements[(20, 0)][2] == 20
    assert measurements[(20, 200)][2] == 20
    assert measurements[(20, 0)][3] == measurements[(20, 200)][3]


@pytest.mark.parametrize(
    ("which", "hops", "change_run"),
    [
        ("probe", ("repeat", "cross", "repeat"), False),
        ("probe", ("cross", "repeat", "cross", "repeat"), False),
        ("revised-answer", ("repeat", "cross"), True),
    ],
)
def test_chain_builder_and_decide_handle_late_switches_and_revised_answers(
    tmp_path: Path,
    which: Literal["probe", "revised-answer"],
    hops: tuple[str, ...],
    change_run: bool,
) -> None:
    item, _, _, _ = _r3_chain_exchange(
        tmp_path, which=which, hops=hops, change_run=change_run
    )
    assert decide(item) == Decision("allow")


def test_revised_answer_helper_passes_incomplete_carry_links_without_guessing(
    tmp_path: Path,
) -> None:
    item, _, _, _ = _r3_chain_exchange(
        tmp_path, which="revised-answer", hops=("cross",), change_run=True
    )
    assert item.previous is not None and item.revised is not None
    assert decide(item) == Decision("allow")
    incomplete = tuple(
        link
        for link in item.carried
        if link.original.ref.family != item.previous.ref.family
    )
    assert decide(replace(item, carried=incomplete)) == Decision(
        "hold", "unanchored", "inspect_effects"
    )
