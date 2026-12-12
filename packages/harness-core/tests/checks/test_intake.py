"""The receiver selects the scope, event boundary and required evidence."""

import datetime as dt
import hashlib
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Literal, cast, get_args, get_type_hints
from unittest.mock import Mock, PropertyMock, patch

import pytest

from harness_core import clock, leak, matrix, paths, skills
from harness_core import decisions as d
from harness_core.decisions import database
from harness_core.errors import HarnessError

if TYPE_CHECKING:
    from harness_core.checks import intake


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


TENANT, ACME, EXAMPLE, UNIT = map(digest, ("tenant", "acme", "example", "unit"))
ACTOR, LEAD, TARGET, RUN = map(digest, ("actor", "lead", "target", "run"))
PIN, RUNTIME = map(digest, ("release", "runtime"))
ORIGIN = d.Provenance(
    "person", digest("decision"), digest("source"), LEAD, "person", RUN
)
RECORDER = d.Provenance(
    "recorder", digest("log"), digest("capture"), digest("reader"), "recorder", RUN
)
SCOPE = d.Scope(
    1,
    digest("workflow"),
    ACTOR,
    "writer",
    LEAD,
    ("edit",),
    (TARGET,),
    (),
    (),
    clock.utc_stamp(10**15),
)
SUBJECTS = (
    "files_present",
    "skill_discovered",
    "entry_read",
    "behavior_exercised",
    "transport_enforced",
)
GAPS = set(get_args(d.GapReason))


def store(root: Path, project: str = ACME) -> d.DecisionStore:
    return d.DecisionStore(
        paths.resolve({"HOME": str(root)}),
        TENANT,
        project,
        denylist=leak.Denylist.empty(),
        clock=clock.ManualClock(0),
        tz=dt.UTC,
    )


def event(
    name: str, record: d.Record = SCOPE, *, project: str = ACME, generation: int = 1
) -> d.Event:
    key = d.DecisionKey(
        TENANT, project, UNIT, "edit", generation, digest(f"{name}/{generation}")
    )
    ref = d.RecordRef(key, record.kind, digest(name))
    return d.Event(
        ref,
        key.input_digest[:32],
        generation,
        ORIGIN if isinstance(record, d.Scope) else RECORDER,
        record,
    )


def observation(parent: d.VersionRef, subject: str) -> d.Observation:
    base = d.Observation(
        parent,
        "read",
        PIN,
        RUNTIME,
        "local",
        "private",
        "writer",
        clock.utc_stamp(0),
        d.ObservationStatus.OK,
        d.Coverage(1, 1, result=digest(subject)),
        (),
    )
    return d.Observation.from_dict({**base.to_dict(), "subject": subject})


def presence() -> skills.Report:
    observations = {
        name: skills.Observation(PIN, "ok" if name in SUBJECTS[:2] else "unmeasured")
        for name in SUBJECTS
    }
    return skills.Report(
        PIN, (skills.Row(0, 0, "ok", None, "ok", "none", None, observations),), 1
    )


@dataclass(frozen=True)
class History:
    db: d.DecisionStore
    scope: d.VersionRef
    decisions: tuple[d.VersionRef, ...]
    effect: d.VersionRef
    sweep: d.VersionRef
    measurements: tuple[d.VersionRef, ...]
    claim: d.VersionRef
    unresolved: tuple[d.VersionRef, ...] = ()

    def request(self) -> intake.IntakeRequest:
        from harness_core.checks import intake

        return intake.IntakeRequest(
            boundary="handoff",
            checkpoint_phase="approval",
            scope=self.scope,
            actor=ACTOR,
            role="writer",
            run=RUN,
            workflow=SCOPE.workflow,
            target=TARGET,
            policy_version=1,
            release_id=PIN,
            runtime=RUNTIME,
            venue="local",
            mode="private",
            home=0,
            skill=0,
            required=SUBJECTS,
            observations=self.measurements,
            effect=self.effect,
            formal=intake.FormalHandoff(
                stage="checked",
                claim=self.claim,
                decisions=self.decisions,
                sweep=self.sweep,
                unresolved=self.unresolved,
            ),
        )


def history(
    root: Path,
    *,
    before_edit: int = 3,
    revised: bool = False,
    project: str = ACME,
    entry: str = "current",
    file_sourced: bool = False,
    unresolved: Literal["gap", "unproven"] | None = None,
) -> History:
    """All producers start their own sequences at one. Only the stream orders them."""
    db = store(root, project)

    def add(name: str, body: d.Record) -> d.VersionRef:
        item = event(name, body, project=project)
        if file_sourced:
            item = replace(item, provenance=replace(item.provenance, source="file"))
        if name == "entry_read" and entry == "other_unit":
            item = replace(
                item,
                ref=replace(
                    item.ref, key=replace(item.ref.key, unit=digest("sibling"))
                ),
            )
        return db.append(item, expected_revision=0).version

    scope = add("scope", SCOPE)
    measured = tuple(
        add(
            name,
            replace(observation(scope, name), release_id=digest("old"))
            if name == "entry_read" and entry == "previous"
            else observation(scope, name),
        )
        for name in SUBJECTS[2:]
    )
    challenges: list[d.VersionRef] = []
    effect = None
    for i, premise in enumerate(
        (
            "The lock covers the write.",
            "The reader verifies the complete release.",
            "The query selects a single project.",
        )
    ):
        if i == before_edit:
            effect = add("edit", observation(scope, "artifact"))
        question = d.PremiseCheckpoint(
            scope,
            "approval",
            "edit",
            premise,
            digest(f"counter{i}"),
            digest(f"expected{i}"),
            digest(f"source{i}"),
            digest(f"bytes{i}"),
            digest(f"actual{i}"),
            "CONFIRMED",
            "proceed",
            PIN,
        )
        if revised and i == 0:
            add(
                "refutation",
                replace(question, verdict="REFUTED", action_taken="withdraw"),
            )
            question = replace(
                question,
                premise="The revised lock covers the write.",
                source=digest("revision"),
                source_digest=digest("new bytes"),
                actual=digest("recheck"),
            )
        challenges.append(add(f"decision{i}", question))
    if effect is None:
        effect = add("edit", observation(scope, "artifact"))
    sweep = add("sweep", observation(scope, "ownership"))
    tasks: tuple[d.VersionRef, ...] = ()
    if unresolved:
        task = d.Claim(
            digest("pending work"),
            "status",
            unresolved,
            "written",
            ("read",),
            (),
            (scope,),
            "open",
            LEAD,
        )
        tasks = (add("pending", task),)
    claim = add(
        "claim",
        d.Claim(
            digest("proposed"),
            "status",
            "supported",
            "checked",
            ("read",),
            (d.Evidence(digest("artifact"), "outcome"),),
            (scope, *challenges, effect, sweep, *tasks),
            "pending",
            None,
        ),
    )
    return History(db, scope, tuple(challenges), effect, sweep, measured, claim, tasks)


@pytest.fixture(scope="module")
def sample(tmp_path_factory: pytest.TempPathFactory) -> History:
    return history(tmp_path_factory.mktemp("evidence"))


def verifier() -> Mock:
    authority = Mock(spec=d.GrantVerifier)
    authority.verify.return_value = True
    return authority


def read(
    h: History, request: intake.IntakeRequest, report: skills.Report | None = None
) -> intake.IntakeResult:
    from harness_core.checks import intake

    return intake.read_intake(h.db, request, report or presence(), verifier=verifier())


def held(result: intake.IntakeResult) -> None:
    assert result.verdict == "hold"
    assert result.action == "edit" and result.unmet and result.corrective_step
    assert result.advisory


def test_gap_table_covers_observed_store_vocabulary() -> None:
    assert GAPS == set(d.GAP_REMEDIES) and "busy" in GAPS
    assert all(d.GAP_REMEDIES.values())


@pytest.mark.parametrize("reason", sorted(GAPS))
def test_store_gap_with_retained_body(sample: History, reason: d.GapReason) -> None:
    request = sample.request()
    body = sample.db.check_current(sample.scope)
    assert body.record == SCOPE
    gap = replace(body, status="gap", gaps=(reason,))
    with (
        patch.object(sample.db, "check_many", return_value=(gap,)) as batch,
        patch.object(sample.db, "verify") as repair,
        patch.object(sample.db, "append") as write,
    ):
        result = read(
            sample,
            replace(
                request,
                boundary="resume",
                formal=None,
                effect=None,
                observations=(),
                required=SUBJECTS[:2],
            ),
        )
    held(result)
    assert reason in result.unmet and result.corrective_step == d.GAP_REMEDIES[reason]
    batch.assert_called_once()
    repair.assert_not_called()
    write.assert_not_called()


@pytest.mark.parametrize("before", [0, 2, 3])
def test_order_before_effect(tmp_path: Path, before: int) -> None:
    h = history(tmp_path, before_edit=before)
    views = h.db.check_many((*h.decisions, h.effect))
    assert all(v.status == "current" and v.sequence == 1 for v in views)
    assert sum(v.position < h.effect.position for v in h.decisions) == before
    result = read(h, h.request())
    accepted: list[d.VersionRef] = []
    if result.verdict == "allow":
        accepted.append(h.effect)
    if before < 3:
        held(result)
        assert "late" in result.unmet and not accepted
        assert h.decisions[-1] in result.sources
    else:
        assert accepted == [h.effect] and not result.unmet


def test_revised_decision_after_refutation(tmp_path: Path) -> None:
    h = history(tmp_path, revised=True)
    refutation = h.db.read_family(UNIT, "edit", "premise", digest("refutation"))
    assert refutation.status == "held" and refutation.version
    request = h.request()
    assert read(h, request).verdict == "allow"
    assert request.formal
    original = replace(request.formal, decisions=(refutation.version, *h.decisions[1:]))
    held(read(h, replace(request, formal=original)))


def test_progress_is_not_an_acceptance(sample: History) -> None:
    request = replace(sample.request(), formal=None)
    for boundary in ("handoff", "acceptance"):
        result = read(sample, replace(request, boundary=boundary))
        held(result)
        assert "missing_formal" in result.unmet
    progress = replace(
        request, boundary="progress", effect=None, required=(), observations=()
    )
    result = read(sample, progress)
    assert result.verdict == "allow" and not result.instruction and not result.change


def test_incomplete_or_substituted_formal_section(sample: History) -> None:
    request = sample.request()
    form = request.formal
    assert form
    first = sample.decisions[0]
    for changed in (
        replace(form, decisions=sample.decisions[:2]),
        replace(form, decisions=(first, first, first)),
        replace(form, decisions=sample.decisions[::-1]),
        replace(form, decisions=(sample.effect, *sample.decisions[1:])),
        replace(form, claim=sample.sweep),
        replace(form, stage="live"),
        replace(form, sweep=None),
        replace(form, sweep=sample.effect),
        replace(form, unresolved=(sample.sweep,)),
    ):
        held(read(sample, replace(request, formal=changed)))
    for effect in (
        None,
        first,
        sample.sweep,
        replace(sample.effect, position=first.position),
    ):
        held(read(sample, replace(request, effect=effect)))


@pytest.mark.parametrize("answer", [None, False, "error", True])
def test_protected_use_requires_independent_authority(
    sample: History, answer: bool | str | None
) -> None:
    from harness_core.checks import intake

    authority = verifier() if answer is not None else None
    if authority is not None:
        if answer == "error":
            authority.verify.side_effect = OSError("private detail")
        else:
            authority.verify.return_value = answer
    assert sample.db.check_current(sample.scope).trust == "advisory"
    result = intake.read_intake(
        sample.db, sample.request(), presence(), verifier=authority
    )
    if authority is not None:
        authority.verify.assert_called_once_with(
            sample.scope,
            actor=ACTOR,
            role="writer",
            action="edit",
            target=intake.intake_target(sample.request()),
            run=RUN,
        )
    if answer is True:
        assert result.verdict == "allow" and result.advisory
    else:
        held(result)
        reason = "unavailable" if answer == "error" else "authority"
        assert result.unmet == (reason,) and "private detail" not in repr(result)


def test_one_batch_and_no_partial_success(sample: History) -> None:
    db = sample.db
    request = sample.request()
    with patch.object(db, "check_many", wraps=db.check_many) as batch:
        assert read(sample, request).verdict == "allow"
    batch.assert_called_once()
    refs = batch.call_args.args[0]
    assert set(refs) == {
        sample.scope,
        *sample.measurements,
        *sample.decisions,
        sample.effect,
        sample.sweep,
        sample.claim,
    }
    assert len(set(refs)) == len(refs)
    views = db.check_many(refs)
    for partial in (views[:-1], views[::-1], (*views[:-1], views[0])):
        with patch.object(db, "check_many", return_value=partial):
            held(read(sample, request))


def test_same_event_id_in_two_projects(sample: History, tmp_path: Path) -> None:
    other = store(tmp_path, EXAMPLE)
    version = other.append(event("scope", project=EXAMPLE), expected_revision=0).version
    assert version.event_id == sample.scope.event_id
    assert other.check_current(version).status == "current"
    with patch.object(sample.db, "check_many") as lookup:
        result = read(sample, replace(sample.request(), observations=(version,)))
    held(result)
    lookup.assert_not_called()
    assert EXAMPLE not in repr(result)


@pytest.mark.parametrize(
    "change", ["unit", "action", "generation", "digest", "revision", "event"]
)
def test_substitution_in_same_project(sample: History, change: str) -> None:
    request = sample.request()
    form = request.formal
    assert form
    original = form.decisions[0]
    key = original.ref.key
    alternative = {
        "unit": replace(key, unit=digest("sibling")),
        "action": replace(key, action="review"),
        "generation": replace(key, scope_revision=2),
        "digest": replace(key, input_digest=digest("other input")),
    }
    bad = replace(
        original,
        ref=replace(original.ref, key=alternative.get(change, key)),
        revision=2 if change == "revision" else original.revision,
        event_id=digest("other")[:32] if change == "event" else original.event_id,
    )
    changed = replace(form, decisions=(bad, *form.decisions[1:]))
    held(read(sample, replace(request, formal=changed)))


def test_revocation_and_retry_cannot_reopen(tmp_path: Path) -> None:
    h = history(tmp_path)
    request = h.request()
    assert read(h, request).verdict == "allow"
    h.db.invalidate(
        h.scope.ref,
        "revoked",
        expected_revision=1,
        event_id=digest("withdraw")[:32],
        sequence=2,
        provenance=ORIGIN,
    )
    replay = h.db.append(
        replace(event("scope"), event_id=digest("retry")[:32]), expected_revision=0
    )
    assert replay.replayed and replay.version == h.scope
    held(read(h, request))
    new = h.db.append(
        replace(event("scope", generation=2), sequence=3), expected_revision=2
    ).version
    assert h.db.check_current(new).status == "current"
    held(read(h, request))
    held(read(h, replace(request, scope=new)))


@pytest.mark.parametrize("subject", SUBJECTS)
def test_independent_readiness(sample: History, subject: str) -> None:
    request = sample.request()
    report = presence()
    if subject in SUBJECTS[:2]:
        row = report.rows[0]
        observations = dict(row.observations)
        observations[subject] = skills.Observation(PIN, "failed")
        row = replace(row, observations=observations)
        if subject == "files_present":
            row = replace(row, state="incomplete", reason="skill_file_missing")
        report = replace(report, rows=(row,))
    else:
        index = SUBJECTS[2:].index(subject)
        request = replace(
            request,
            observations=tuple(
                v for v in sample.measurements if v != sample.measurements[index]
            ),
        )
    result = read(sample, request, report)
    held(result)
    assert subject in result.unmet
    assert set(result.readiness) == set(SUBJECTS)
    assert all(type(v) is d.ObservationStatus for v in result.readiness.values())
    assert {
        key
        for key, value in result.readiness.items()
        if value != d.ObservationStatus.OK
    } == {subject}


def test_missing_shadowed_or_ambiguous_release(sample: History) -> None:
    request = sample.request()
    report = presence()
    row = report.rows[0]
    stale = skills.Observation(digest("obsolete"), "ok")
    changed = {**row.observations, "files_present": stale}
    other = replace(row, home=1, state="foreign", reason="skill_path_occupied")
    for bad in (
        skills.Report(None, (), 0, "unverifiable"),
        replace(report, issue="skill_source_invalid"),
        replace(report, release_id=digest("old")),
        replace(report, rows=()),
        replace(report, rows=(row, row)),
        replace(report, rows=(replace(row, skill=1),)),
        replace(report, rows=(replace(row, observations=changed),)),
        replace(report, rows=(other,)),
    ):
        held(read(sample, request, bad))
    assert read(sample, request, replace(report, rows=(other, row))).verdict == "allow"


@pytest.mark.parametrize(
    "fault",
    [
        "failed",
        "degraded",
        "old",
        "role",
        "runtime",
        "venue",
        "mode",
        "parent",
        "run",
        "provenance",
    ],
)
def test_current_does_not_imply_usable(sample: History, fault: str) -> None:
    measured = sample.measurements[0]
    view = sample.db.check_current(measured)
    assert view.status == "current" and isinstance(view.record, d.Observation)
    record = view.record
    broken = {
        "failed": replace(record, outcome=d.ObservationStatus.FAILED, gaps=("failed",)),
        "degraded": replace(
            record,
            outcome=d.ObservationStatus.DEGRADED,
            gaps=("partial",),
            coverage=d.Coverage(1, 0),
        ),
        "old": replace(record, release_id=digest("old")),
        "role": replace(record, role="lead"),
        "runtime": replace(record, runtime=digest("other profile")),
        "venue": replace(record, venue="remote"),
        "mode": replace(record, mode="offline"),
        "parent": replace(record, parent=sample.effect),
    }
    origin = replace(RECORDER, run=digest("prior")) if fault == "run" else RECORDER
    changed = replace(
        view,
        record=broken.get(fault, record),
        provenance=None if fault == "provenance" else origin,
    )
    check = sample.db.check_many

    def snapshot(refs: tuple[d.VersionRef, ...], **kwargs: float) -> tuple[d.View, ...]:
        return tuple(
            changed if v.version == measured else v for v in check(refs, **kwargs)
        )

    with patch.object(sample.db, "check_many", side_effect=snapshot):
        held(read(sample, sample.request()))


def test_resume_remeasures_lost_context(sample: History) -> None:
    base = replace(sample.request(), formal=None, effect=None)
    for boundary in ("start", "resume"):
        request = replace(base, boundary=boundary)
        result = read(sample, request)
        assert result.verdict == "allow" and result.instruction
        assert "centaur" in result.instruction and "plan" in result.instruction
        assert result.scope == sample.scope and result.lead == LEAD
        held(read(sample, replace(request, run=digest("new context"))))
        held(read(sample, replace(request, policy_version=2)))
        held(read(sample, replace(request, workflow=digest("other"))))
        held(read(sample, replace(request, target=digest("other target"))))
        held(read(sample, replace(request, observations=())))
        held(read(sample, replace(request, release_id=digest("rollback"))))


@pytest.mark.parametrize(
    "origin", ["agent", "continuation", "quote", "tool", "hook", "file"]
)
def test_untrusted_event_cannot_be_a_correction(sample: History, origin: str) -> None:
    from harness_core.checks import intake

    view = sample.db.check_current(sample.scope)
    assert view.provenance == ORIGIN and ORIGIN.source == "person"
    authority = Mock(return_value=sample.scope)
    result = intake.identify_change(
        view, origin=origin, resolve_original=authority, invariant=digest("rule")
    )
    assert (
        result.verdict == "report"
        and result.candidate is None
        and result.change is None
    )
    authority.assert_not_called()


def test_only_verified_original_event_counts(tmp_path: Path) -> None:
    from harness_core.checks import intake

    db = store(tmp_path)
    initial = event("scope")
    first = db.append(initial, expected_revision=0)
    replay = db.append(
        replace(initial, event_id=digest("relay")[:32]), expected_revision=0
    )
    assert replay.replayed
    invariant = digest("rule")
    lookup = Mock(return_value=first.version)
    candidates: list[intake.CorrectionCandidate] = []
    for receipt in (first, replay):
        view = db.check_current(receipt.version)
        result = intake.identify_change(
            view, origin="person", resolve_original=lookup, invariant=invariant
        )
        lookup.assert_called_with(first.version, ORIGIN)
        assert result.change == first.version and result.candidate is not None
        candidates.append(result.candidate)
    assert candidates[0] == candidates[1]
    assert candidates[0].invariant == invariant
    assert candidates[0].source == first.version
    current = db.check_current(first.version)
    for resolver in (
        None,
        Mock(return_value=None),
        Mock(side_effect=OSError("private detail")),
        Mock(return_value=replace(first.version, event_id=digest("conflict")[:32])),
    ):
        denied = intake.identify_change(
            current, origin="person", resolve_original=resolver, invariant=invariant
        )
        assert denied.candidate is None and denied.change is None
    fresh = db.append(event("scope", generation=2), expected_revision=1)
    old = intake.identify_change(
        db.check_current(first.version),
        origin="person",
        resolve_original=lookup,
        invariant=invariant,
    )
    assert old.candidate is None and old.change is None
    new = intake.identify_change(
        db.check_current(fresh.version),
        origin="person",
        resolve_original=Mock(return_value=fresh.version),
        invariant=None,
    )
    assert new.change == fresh.version and new.candidate is None


def test_partial_history_with_retained_body(tmp_path: Path) -> None:
    h = history(tmp_path)
    request = h.request()
    previous = h.db.check_current(h.scope)
    assert previous.record == SCOPE
    with database.connection(h.db.root / "history", write=True) as db:
        db.execute("UPDATE meta SET hi=hi+1")
    assert h.db.verify().problems[0].reason == "incomplete_history"
    with patch.object(h.db, "verify") as repair:
        result = read(h, request)
        held(result)
        assert "incomplete_history" in result.unmet
        # A caller retaining the previously good body must still honor its gap.
        retained = replace(previous, status="gap", gaps=("incomplete_history",))
        with patch.object(h.db, "check_many", return_value=(retained,)):
            held(read(h, request))
        repair.assert_not_called()


def test_invalidation_before_batch(tmp_path: Path) -> None:
    h = history(tmp_path)
    request = h.request()
    authority = verifier()

    def withdraw(*args: object, **kwargs: object) -> bool:
        h.db.invalidate(
            h.scope.ref,
            "revoked",
            expected_revision=1,
            event_id=digest("withdraw")[:32],
            sequence=2,
            provenance=ORIGIN,
        )
        return True

    authority.verify.side_effect = withdraw
    from harness_core.checks import intake

    held(intake.read_intake(h.db, request, presence(), verifier=authority))
    authority.verify.assert_called_once()


def test_conflicting_measurement_and_missing_view(sample: History) -> None:
    current = presence()
    row = current.rows[0]
    opposite = {
        **row.observations,
        "behavior_exercised": skills.Observation(PIN, "failed"),
    }
    held(
        read(
            sample,
            sample.request(),
            replace(current, rows=(replace(row, observations=opposite),)),
        )
    )
    with patch.object(sample.db, "check_many", return_value=(d.View("missing"),)):
        held(
            read(
                sample,
                replace(
                    sample.request(),
                    boundary="start",
                    formal=None,
                    effect=None,
                    observations=(),
                    required=SUBJECTS[:2],
                ),
            )
        )


def test_one_batch_for_distinct_inputs(sample: History) -> None:
    from harness_core.checks import intake

    base = replace(
        sample.request(),
        boundary="resume",
        formal=None,
        effect=None,
        required=SUBJECTS[:2],
    )
    for count in (1, 1000):
        refs = tuple(
            replace(
                sample.effect, ref=replace(sample.effect.ref, record_id=digest(str(i)))
            )
            for i in range(count)
        )
        authority = verifier()
        with patch.object(
            sample.db, "check_many", return_value=(d.View("missing"),) * (count + 1)
        ) as batch:
            held(
                intake.read_intake(
                    sample.db,
                    replace(base, observations=refs),
                    presence(),
                    verifier=authority,
                )
            )
        batch.assert_called_once()
        assert len(batch.call_args.args[0]) == count + 1
        assert authority.verify.call_count <= 1


CASES = [
    matrix.CaseInput(
        case.id,
        number,
        {"project": case.project, "scenario": case.scenario, "steps": list(steps)},
    )
    for case in matrix.corpus()
    for number, steps in case.payload_by_proposal.items()
    if number in (11, 13)
    and steps[0].get("operation") in ("start", "resume", "handoff", "change")
    and case.id
    in {
        "11.r.description-only",
        "11.r.gap",
        "11.r.old-release",
        "11.r.wrong-scope",
        "11.g.entry-exercised",
        "11.g.resume-current",
        "13.n.agent-prompt",
        "13.n.continuation",
    }
]


@pytest.mark.parametrize("case", CASES, ids=[c.id for c in CASES])
def test_intake_inputs(tmp_path: Path, case: matrix.CaseInput) -> None:
    (step,) = case.payload["steps"]
    operation = step["operation"]
    h = history(
        tmp_path,
        project=digest(case.payload["project"]),
        entry=step.get("entry", "current"),
    )
    expected = next(c for c in matrix.corpus() if c.id == case.id).expected[
        case.proposal
    ]
    if operation == "change":
        from harness_core.checks import intake

        original = Mock(return_value=h.scope)
        for _ in range(2 if step["repeated"] else 1):
            change = intake.identify_change(
                h.db.check_current(h.scope),
                origin=step["origin"],
                resolve_original=original,
                invariant=digest("rule"),
            )
            assert change.candidate is change.change is None
            assert matrix.Outcome(case.id, change.verdict) == expected
        original.assert_not_called()
        return
    assert step["listed"]
    request = h.request()
    if operation != "handoff":
        request = replace(request, boundary=operation, formal=None, effect=None)
    entry, behavior, route = h.measurements
    selected = [route]
    if step["entry"] != "description":
        selected.append(entry)
    if step["exercise"]:
        selected.append(behavior)
    result = read(h, replace(request, observations=tuple(selected)))
    assert result.verdict == expected.verdict
    if expected.reason:
        assert expected.reason in result.unmet
    if operation == "handoff":
        assert read(h, request).verdict == "allow"


def test_changed_instruction_needs_its_own_origin(sample: History) -> None:
    from harness_core.checks import intake

    request = replace(sample.request(), boundary="changed", formal=None, effect=None)
    unverified = read(sample, request)
    assert unverified.change is unverified.candidate is None
    held(unverified)
    resolver = Mock(return_value=sample.scope)
    for origin in ("person", "relay"):
        result = intake.read_intake(
            sample.db,
            request,
            presence(),
            verifier=verifier(),
            origin=origin,
            resolve_original=resolver,
            invariant=digest("rule"),
        )
        assert result.instruction and result.change == sample.scope and result.candidate
        assert (
            result.candidate.source == sample.scope
            and result.candidate.invariant == digest("rule")
        )
        assert result.verdict == "allow"
    assert resolver.call_count == 2


@pytest.mark.parametrize(
    "fault",
    ["absent_result", "unscoped", "forged_evidence", "unlisted_dependency", "phase"],
)
def test_handoff_cannot_substitute_proof(sample: History, fault: str) -> None:
    request = sample.request()
    report = presence()
    if fault == "unscoped":
        row = report.rows[0]
        upgraded = {name: skills.Observation(PIN, "ok") for name in SUBJECTS}
        report = replace(report, rows=(replace(row, observations=upgraded),))
        held(read(sample, replace(request, observations=()), report))
        return
    check = sample.db.check_many

    def snapshot(refs: tuple[d.VersionRef, ...]) -> tuple[d.View, ...]:
        rows = list(check(refs))
        for index, view in enumerate(rows):
            body = view.record
            if (
                fault == "absent_result"
                and isinstance(body, d.Observation)
                and body.subject == "entry_read"
            ):
                body = replace(body, coverage=d.Coverage(1, 1))
            if fault == "forged_evidence" and isinstance(body, d.Claim):
                body = replace(
                    body, evidence=(d.Evidence(digest("different"), "outcome"),)
                )
            if fault == "unlisted_dependency" and isinstance(body, d.Claim):
                body = replace(
                    body, dependencies=(*body.dependencies, sample.measurements[0])
                )
            if fault == "phase" and isinstance(body, d.PremiseCheckpoint):
                body = replace(body, phase="handoff")
            rows[index] = replace(view, record=body)
        return tuple(rows)

    with patch.object(sample.db, "check_many", side_effect=snapshot):
        held(read(sample, request, report))


def test_receiver_selects_required_subjects(sample: History) -> None:
    base = replace(sample.request(), observations=sample.measurements[:2])
    held(read(sample, base))
    held(read(sample, replace(base, required=())))
    request = replace(base, required=SUBJECTS[:4])
    result = read(sample, request)
    assert result.verdict == "allow" and result.warnings == ("transport_enforced",)
    held(read(sample, replace(request, formal=None)))


def test_file_history_cannot_support_acceptance(tmp_path: Path) -> None:
    with pytest.raises(HarnessError, match="decision_authority"):
        history(tmp_path / "file-scope", file_sourced=True)
    h = history(tmp_path / "valid")
    request = replace(h.request(), boundary="acceptance")
    views = tuple(
        replace(v, provenance=replace(v.provenance, source="file"))
        if v.provenance and not isinstance(v.record, d.Scope)
        else v
        for v in h.db.check_many(request.versions())
    )
    assert any(v.provenance and v.provenance.source == "file" for v in views)
    with patch.object(h.db, "check_many", return_value=views):
        held(read(h, request))


def test_each_pin_requires_its_own_source(sample: History) -> None:
    from harness_core.checks import intake

    request = sample.request()
    views = sample.db.check_many(request.versions())
    for i, view in enumerate(views):
        assert view.provenance
        invalid = [replace(view.provenance, source="file")]
        if isinstance(view.record, d.Scope):
            invalid.append(RECORDER)
        elif not isinstance(view.record, d.Claim):
            invalid.append(ORIGIN)
        for source in invalid:
            changed = (*views[:i], replace(view, provenance=source), *views[i + 1 :])
            held(intake.evaluate_intake(request, changed, presence(), verified=True))


def test_excluded_target_holds_even_with_a_grant(sample: History) -> None:
    from harness_core.checks import intake

    request = sample.request()
    scope, *rest = sample.db.check_many(request.versions())
    views = (replace(scope, record=replace(SCOPE, exclusions=(TARGET,))), *rest)
    with patch.object(sample.db, "check_many", return_value=views):
        result = read(sample, request)
    held(result)
    assert "wrong-scope" in result.unmet
    held(intake.evaluate_intake(request, views, presence(), verified=True))


def test_claim_support_requires_current_attributed_evidence(sample: History) -> None:
    from harness_core.checks import intake

    view = sample.db.check_current(sample.claim)
    claim = view.record
    assert isinstance(claim, d.Claim)
    for source in ("person", "policy", "delegation", "recorder"):
        assert intake.claim_supports(
            replace(view, provenance=replace(RECORDER, source=source))
        )
    for invalid in (
        replace(view, status="held"),
        replace(view, status="invalidated"),
        replace(view, status="gap", gaps=("busy",)),
        d.View("missing"),
        replace(view, provenance=None),
        replace(view, provenance=replace(RECORDER, source="file")),
        replace(view, record=SCOPE),
    ):
        assert not intake.claim_supports(invalid)
    for status in ("gap", "refuted", "withdrawn", "unproven"):
        assert not intake.claim_supports(
            replace(view, record=replace(claim, status=status, next_owner=LEAD))
        )
    for disposition in (
        "open",
        "accepted",
        "rejected",
        "disputed",
        "pending",
        "waived",
    ):
        current = replace(view, record=replace(claim, disposition=disposition))
        assert intake.claim_supports(current) == (
            disposition in {"accepted", "pending"}
        )


@pytest.mark.parametrize("state", ["open", "disputed", "fixed", "declined"])
def test_claim_finding_at_handoff(sample: History, state: str) -> None:
    from harness_core.checks import intake

    request = sample.request()
    views = list(sample.db.check_many(request.versions()))
    index = request.versions().index(sample.claim)
    claim = views[index].record
    assert isinstance(claim, d.Claim)
    finding = d.Finding(
        "F-1",
        "HIGH",
        "open",
        1,
        "defect",
        digest("anchor"),
        1,
        "checks",
        (ACTOR,),
        "anchored",
        digest("export")[:40],
    )
    updated = d.Finding.from_dict({**finding.to_dict(), "status": state})
    views[index] = replace(views[index], record=replace(claim, finding=updated))
    result = intake.evaluate_intake(request, views, presence(), verified=True)
    supports = state in {"fixed", "declined"}
    assert result.verdict == ("allow" if supports else "hold")
    assert intake.claim_supports(views[index]) == supports


def test_start_grant_cannot_authorize_acceptance(sample: History) -> None:
    from harness_core.checks import intake

    start = replace(sample.request(), boundary="start")
    authority = verifier()
    assert (
        intake.read_intake(sample.db, start, presence(), verifier=authority).verdict
        == "allow"
    )
    grant = authority.verify.call_args

    def verify(scope: d.VersionRef, **fields: str) -> bool:
        return (
            scope.ref.kind == "scope"
            and (scope,) == grant.args
            and fields == grant.kwargs
        )

    authority.verify.side_effect = verify
    accepted = replace(start, boundary="acceptance")
    result = intake.read_intake(sample.db, accepted, presence(), verifier=authority)
    held(result)
    assert result.unmet == ("authority",)
    assert (
        intake.read_intake(sample.db, start, presence(), verifier=authority).verdict
        == "allow"
    )


def test_intake_target_binds_every_request_field(sample: History) -> None:
    from harness_core.checks import intake

    request = sample.request()
    form = request.formal
    assert form
    other = digest("different")
    variants = [
        replace(request, boundary="acceptance"),
        replace(request, scope=replace(sample.scope, event_id=other[:32])),
        replace(request, actor=other),
        replace(request, role="reviewer"),
        replace(request, target=other),
        replace(request, run=other),
        replace(request, policy_version=2),
        replace(request, workflow=other),
        replace(request, release_id=other),
        replace(request, runtime=other),
        replace(request, venue="remote"),
        replace(request, mode="offline"),
        replace(request, home=1),
        replace(request, skill=1),
        replace(request, required=SUBJECTS[:2]),
        replace(request, observations=sample.measurements[::-1]),
        replace(request, effect=None),
        replace(request, formal=None),
        replace(request, checkpoint_phase=None),
    ]
    for changed in (
        replace(form, stage="live"),
        replace(form, claim=replace(sample.claim, event_id=other[:32])),
        replace(form, decisions=form.decisions[::-1]),
        replace(form, sweep=None),
        replace(form, unresolved=(sample.claim,)),
    ):
        variants.append(replace(request, formal=changed))
    target = intake.intake_target(request)
    assert target != TARGET and len(bytes.fromhex(target)) == 32
    assert target == intake.intake_target(
        intake.IntakeRequest.from_dict(request.to_dict())
    )
    assert len({target, *map(intake.intake_target, variants)}) == len(variants) + 1


@pytest.mark.parametrize("status", ["gap", "unproven"])
def test_held_owner_is_diagnostic_only(
    tmp_path: Path, status: Literal["gap", "unproven"]
) -> None:
    from harness_core.checks import intake

    h = history(tmp_path, unresolved=status)
    request = h.request()
    views = list(h.db.check_many(request.versions()))
    index = request.versions().index(h.unresolved[0])
    task = views[index]
    claim = task.record
    assert (
        task.status == "held"
        and isinstance(claim, d.Claim)
        and claim.next_owner == LEAD
    )
    result = read(h, request)
    held(result)
    assert set(result.unmet) == {"held", "unresolved"}
    for invalid in (
        replace(task, status="gap", gaps=("busy",)),
        replace(task, version=h.claim),
        replace(task, provenance=replace(RECORDER, run=digest("prior"))),
        replace(task, provenance=replace(RECORDER, source="file")),
        replace(task, record=replace(claim, dependencies=(h.effect,))),
        replace(task, record=replace(claim, status="withdrawn", next_owner=None)),
    ):
        views[index] = invalid
        result = intake.evaluate_intake(request, views, presence(), verified=True)
        held(result)
        assert {"unresolved", "missing_owner"} <= set(result.unmet)


def test_binding_types_use_store_contract(sample: History) -> None:
    from harness_core.checks import intake

    wire = sample.request().to_dict()
    hints = get_type_hints(intake.IntakeRequest)
    for name, binding in (
        ("venue", d.Venue),
        ("mode", d.Mode),
        ("checkpoint_phase", d.Phase | None),
    ):
        with pytest.raises(HarnessError):
            intake.IntakeRequest.from_dict({**wire, name: "invalid"})
        assert hints[name] == binding


@pytest.mark.parametrize("entry", ["read", "evaluate"])
@pytest.mark.parametrize("shape", ["none", "incomplete", "lookalike"])
def test_malformed_request_holds(sample: History, entry: str, shape: str) -> None:
    from harness_core.checks import intake

    malformed: object = None
    if shape == "incomplete":
        malformed = object.__new__(intake.IntakeRequest)
    elif shape == "lookalike":
        malformed = SimpleNamespace(boundary="progress", scope=sample.scope)
    request = cast(intake.IntakeRequest, malformed)
    with patch.object(sample.db, "check_many") as batch:
        if entry == "read":
            result = intake.read_intake(sample.db, request, presence())
        else:
            result = intake.evaluate_intake(request, (), presence())
        batch.assert_not_called()
    assert result.verdict == "hold" and result.action == "read"
    assert result.unmet == ("unavailable",) and result.corrective_step
    assert (
        not result.sources and result.scope is result.change is result.candidate is None
    )


@pytest.mark.parametrize("entry", ["read", "evaluate"])
def test_scope_lookup_error_is_never_retried(sample: History, entry: str) -> None:
    from harness_core.checks import intake

    request = sample.request()
    with patch.object(
        intake.IntakeRequest,
        "scope",
        create=True,
        new_callable=PropertyMock,
        side_effect=HarnessError("decision_conflict"),
    ) as scope:
        if entry == "read":
            result = intake.read_intake(sample.db, request, presence())
        else:
            result = intake.evaluate_intake(request, (), presence())
        scope.assert_called_once()
    assert result.verdict == "hold" and result.action == "read"
    assert result.unmet == ("decision_conflict",)


@pytest.mark.parametrize("where", ["store", "projection", "verifier"])
@pytest.mark.parametrize("reason", ["decision_conflict", "unavailable"])
def test_check_errors_hold_without_details(
    sample: History, where: str, reason: str
) -> None:
    from harness_core.checks import intake

    error = (
        RuntimeError("private detail")
        if reason == "unavailable"
        else HarnessError(reason)
    )
    request = sample.request()
    if where == "store":
        with patch.object(sample.db, "check_many", side_effect=error):
            result = read(sample, request)
    elif where == "verifier":
        authority = verifier()
        authority.verify.side_effect = error
        result = intake.read_intake(sample.db, request, presence(), verifier=authority)
    else:
        views = sample.db.check_many(request.versions())
        report = Mock(spec=skills.Report)
        type(report).rows = PropertyMock(side_effect=error)
        result = intake.evaluate_intake(request, views, report, verified=True)
    held(result)
    assert result.unmet == (reason,)
    assert result.change is result.candidate is None
    assert "private detail" not in repr(result)


def test_empty_batch_and_interrupt(sample: History) -> None:
    with patch.object(sample.db, "check_many", return_value=()) as batch:
        result = read(sample, sample.request())
        held(result)
        assert "incomplete_batch" in result.unmet
        batch.assert_called_once()
    with (
        patch.object(sample.db, "check_many", side_effect=KeyboardInterrupt),
        pytest.raises(KeyboardInterrupt),
    ):
        read(sample, sample.request())


@pytest.mark.parametrize(
    "reason", ["decision_invalid", "decision_conflict", "unavailable"]
)
def test_change_error_cannot_release_an_identity(sample: History, reason: str) -> None:
    from harness_core.checks import intake

    view = sample.db.check_current(sample.scope)
    invariant = digest("rule")
    lookup = Mock(return_value=sample.scope)
    if reason == "decision_invalid":
        invariant = "private detail"
    elif reason == "decision_conflict":
        lookup.side_effect = HarnessError(reason)
    else:
        lookup.side_effect = RuntimeError("private detail")
    change = intake.identify_change(
        view, origin="person", resolve_original=lookup, invariant=invariant
    )
    assert change.verdict == "hold" and change.reason == reason
    assert change.change is change.candidate is None
    request = replace(
        sample.request(), boundary="changed", required=(), formal=None, effect=None
    )
    result = intake.read_intake(
        sample.db,
        request,
        presence(),
        origin="person",
        resolve_original=lookup,
        invariant=invariant,
    )
    held(result)
    assert reason in result.unmet and "private detail" not in repr(result)
    assert result.change is result.candidate is None
    if reason == "decision_invalid":
        lookup.assert_not_called()
