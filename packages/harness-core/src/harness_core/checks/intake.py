"""Read the evidence for one receiver-selected action.

A result describes one publication snapshot. Even a positive observation
cannot commit an effect. The consumer must recheck authority and generation
at the effect. The caller supplies the original action reference independently
of the handoff, and selects current run evidence after context loss.
"""

import hashlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from harness_core import decisions as d
from harness_core import skills
from harness_core.decisions.model import Count, Digest, Fact, Positive, canonical
from harness_core.errors import HarnessError

SUBJECTS = (
    "files_present",
    "skill_discovered",
    "entry_read",
    "behavior_exercised",
    "transport_enforced",
)
_FORMAL = {"handoff", "acceptance"}
_BRIEF = {"start", "resume", "changed"}
_INSTRUCTION = (
    "Read centaur before planning. Read it again after context loss or a change "
    "in evidence. Check the original source before editing, approving, reporting "
    "status, handing back or reviewing work, including work you receive."
)
type Verdict = Literal["allow", "hold", "report"]
type Resolver = Callable[[d.VersionRef, d.Provenance], d.VersionRef | None]


@dataclass(frozen=True)
class FormalHandoff(Fact):
    """Pins only. A missing sweep and a sweep with zero open items differ."""

    stage: d.Stage
    claim: d.VersionRef
    decisions: tuple[d.VersionRef, ...]
    sweep: d.VersionRef | None
    unresolved: tuple[d.VersionRef, ...]


@dataclass(frozen=True)
class IntakeRequest(Fact):
    """Receiver requirements are independent of any offered formal section.

    Start, resume and changed with no required subjects are informational.
    Any nonempty requirement requests a protected use. Formal acceptance
    defaults to all subjects when none were selected. The receiver can pick
    the ones its action needs. A grant and the formal proof remain mandatory.
    """

    boundary: Literal["start", "resume", "changed", "progress", "handoff", "acceptance"]
    scope: d.VersionRef
    actor: Digest
    role: d.Role
    target: Digest
    run: Digest
    policy_version: Positive
    workflow: Digest
    release_id: Digest
    runtime: Digest
    venue: d.Venue
    mode: d.Mode
    home: Count
    skill: Count
    required: tuple[str, ...]
    observations: tuple[d.VersionRef, ...]
    effect: d.VersionRef | None
    formal: FormalHandoff | None
    checkpoint_phase: d.Phase | None = None

    def validate(self) -> None:
        if self.scope.ref.kind != "scope" or not set(self.required).issubset(SUBJECTS):
            raise HarnessError("intake_invalid")

    @property
    def protected(self) -> bool:
        return self.boundary in _FORMAL or (
            self.boundary in _BRIEF and bool(self.required)
        )

    def versions(self) -> tuple[d.VersionRef, ...]:
        refs = [self.scope, *self.observations]
        if self.effect:
            refs.append(self.effect)
        form = self.formal
        if form:
            refs.extend((*form.decisions, form.claim, *form.unresolved))
            if form.sweep:
                refs.append(form.sweep)
        return tuple(dict.fromkeys(refs))


def intake_target(request: IntakeRequest) -> str:
    """Bind the entire receiver selection, including absent proofs and pin order."""
    payload = canonical(["agent-harness/intake/1", request.to_dict()])
    return hashlib.sha256(payload.encode()).hexdigest()


_CLAIM_SOURCES = {"person", "policy", "delegation", "recorder"}


def claim_supports(view: d.View) -> bool:
    """Callers must also bind the version, run, dependencies and evidence."""
    claim = view.record
    return (
        view.status == "current"
        and not view.gaps
        and isinstance(claim, d.Claim)
        and view.provenance is not None
        and view.provenance.source in _CLAIM_SOURCES
        and claim.status == "supported"
        and claim.disposition in {"pending", "accepted"}
        and (claim.finding is None or claim.finding.status in {"fixed", "declined"})
    )


@dataclass(frozen=True)
class CorrectionCandidate(Fact):
    source: d.VersionRef
    invariant: Digest


@dataclass(frozen=True)
class Change:
    change: d.VersionRef | None = None
    candidate: CorrectionCandidate | None = None
    verdict: Literal["report", "hold"] = "report"
    reason: str | None = None


def _reason(error: Exception) -> str:
    return error.code if isinstance(error, HarnessError) else "unavailable"


def identify_change(
    view: d.View,
    *,
    origin: str,
    resolve_original: Resolver | None,
    invariant: str | None,
) -> Change:
    """Only independent resolution of the original event can yield an identity.

    Pass the original current view for a relay. The original pinned reference,
    never a transport delivery ID, is the durable deduplication key for 4E.
    """
    try:
        if view.version is None:
            return Change()
        # Validate a supplied invariant through the same Fact codec as the wire.
        candidate = (
            CorrectionCandidate(view.version, invariant)
            if invariant is not None
            else None
        )
        if (
            origin not in {"person", "relay"}
            or resolve_original is None
            or view.status != "current"
            or view.gaps
            or not isinstance(view.record, d.Scope)
            or view.version.ref.kind != "scope"
            or view.provenance is None
            or view.provenance.source != "person"
            or view.provenance.role != "person"
            or resolve_original(view.version, view.provenance) != view.version
        ):
            return Change()
        return Change(view.version, candidate)
    except Exception as exc:
        return Change(verdict="hold", reason=_reason(exc))


@dataclass(frozen=True)
class IntakeResult:
    action: d.Action
    verdict: Verdict
    unmet: tuple[str, ...]
    sources: tuple[d.VersionRef, ...]
    corrective_step: str | None
    readiness: Mapping[str, d.ObservationStatus]
    files_state: str | None = None
    release_id: str | None = None
    scope: d.VersionRef | None = None
    lead: str | None = None
    instruction: str | None = None
    warnings: tuple[str, ...] = ()
    change: d.VersionRef | None = None
    candidate: CorrectionCandidate | None = None
    advisory: Literal[True] = True


@dataclass
class _Findings:
    problems: dict[str, str] = field(default_factory=dict[str, str])
    owned: set[d.VersionRef] = field(default_factory=set[d.VersionRef])
    readiness: dict[str, d.ObservationStatus] = field(
        default_factory=lambda: dict.fromkeys(SUBJECTS, d.ObservationStatus.UNMEASURED)
    )
    files_state: str | None = None
    release_id: str | None = None

    def hold(self, reason: str, remedy: str = "refresh_evidence") -> None:
        self.problems.setdefault(reason, remedy)


def _same_scope(request: IntakeRequest, refs: Sequence[d.VersionRef]) -> bool:
    scope = request.scope.ref.key
    for version in refs:
        key = version.ref.key
        if (
            key.tenant != scope.tenant
            or key.project != scope.project
            or key.unit != scope.unit
            or key.action != scope.action
            or key.scope_revision != scope.scope_revision
        ):
            return False
    return True


def _request_key(request: IntakeRequest) -> d.DecisionKey:
    # Only a typed request can select the progress shortcut or name an action.
    if type(request) is not IntakeRequest:
        raise HarnessError("unavailable")
    return request.scope.ref.key


def _failure(
    action: d.Action, reason: str, remedy: str = "refresh_evidence"
) -> IntakeResult:
    return IntakeResult(
        action,
        "hold",
        (reason,),
        (),
        remedy,
        _Findings().readiness,
    )


def _checked_records(
    request: IntakeRequest,
    refs: Sequence[d.VersionRef],
    views: Sequence[d.View],
    findings: _Findings,
) -> dict[d.VersionRef, d.Record]:
    """Neither an available body nor a matching position implies a usable view."""
    records: dict[d.VersionRef, d.Record] = {}
    if len(views) != len(refs):
        findings.hold("incomplete_batch")
    for ref, view in zip(refs, views):
        if view.gaps:
            for reason in view.gaps:
                findings.hold(reason, d.GAP_REMEDIES[reason])
            continue
        if view.status != "current":
            findings.hold(view.status)
            if view.status != "held" or not isinstance(view.record, d.Claim):
                continue
        if (
            view.version != ref
            or view.record is None
            or view.record.kind != ref.ref.kind
            or view.provenance is None
            or view.sequence is None
        ):
            findings.hold("unbound_record")
        elif view.provenance.run != request.run:
            findings.hold("wrong_run")
        elif isinstance(view.record, d.Claim):
            # A bound open item can name its owner even while it cannot support action.
            task = view.record
            if (
                view.provenance.source in _CLAIM_SOURCES
                and request.scope in task.dependencies
                and task.disposition in {"open", "pending", "disputed"}
                and task.next_owner
            ):
                findings.owned.add(ref)
            if claim_supports(view):
                records[ref] = task
            elif view.status == "current":
                findings.hold("unbound_claim")
        elif (
            isinstance(view.record, d.Scope)
            and view.provenance.source not in {"person", "policy", "delegation"}
            or isinstance(view.record, (d.Observation, d.PremiseCheckpoint))
            and view.provenance.source != "recorder"
        ):
            findings.hold("wrong_source")
        else:
            records[ref] = view.record
    return records


def _presence(
    request: IntakeRequest, report: skills.Report, findings: _Findings
) -> None:
    rows = [
        r for r in report.rows if (r.home, r.skill) == (request.home, request.skill)
    ]
    if report.issue or report.release_id != request.release_id or len(rows) != 1:
        findings.files_state = "unverifiable"
        findings.readiness["files_present"] = d.ObservationStatus.DEGRADED
        findings.hold("unverifiable_release", "verify_release")
        return
    row = rows[0]
    findings.files_state = row.state
    findings.release_id = report.release_id
    for subject in SUBJECTS:
        item = row.observations.get(subject)
        if item is None or item.release_id != request.release_id:
            findings.readiness[subject] = d.ObservationStatus.DEGRADED
            continue
        outcome = d.ObservationStatus(item.outcome)
        if outcome == d.ObservationStatus.OK and (
            item.gaps
            or item.coverage != {"expected": 1, "observed": 1}
            or subject == "files_present"
            and (row.state != "ok" or row.reason is not None)
        ):
            outcome = d.ObservationStatus.DEGRADED
        # A report row has no run, context or runtime binding for these receipts.
        if subject in SUBJECTS[2:] and outcome == d.ObservationStatus.OK:
            outcome = d.ObservationStatus.UNMEASURED
        findings.readiness[subject] = outcome


def _bound(request: IntakeRequest, record: d.Observation) -> bool:
    return (
        record.parent == request.scope
        and record.release_id == request.release_id
        and record.runtime == request.runtime
        and record.venue == request.venue
        and record.mode == request.mode
        and record.role == request.role
    )


def _measurements(
    request: IntakeRequest,
    records: Mapping[d.VersionRef, d.Record],
    findings: _Findings,
) -> None:
    seen: set[str] = set()
    for version in dict.fromkeys(request.observations):
        record = records.get(version)
        if record is None:
            continue
        if not isinstance(record, d.Observation) or record.subject not in SUBJECTS:
            findings.hold("wrong_subject")
            continue
        subject = record.subject
        status = record.outcome
        if not _bound(request, record):
            findings.hold(
                "old-release"
                if record.release_id != request.release_id
                else "wrong_binding"
            )
            status = d.ObservationStatus.DEGRADED
        if status == d.ObservationStatus.OK and (
            record.gaps
            or record.coverage.expected != record.coverage.observed
            or not record.coverage.expected
            or not record.coverage.result
        ):
            status = d.ObservationStatus.DEGRADED
        previous = findings.readiness[subject]
        if subject in seen:
            findings.hold("ambiguous_measurement")
            status = d.ObservationStatus.DEGRADED
        elif previous != d.ObservationStatus.UNMEASURED and previous != status:
            status = d.ObservationStatus.DEGRADED
        # The file check must be fresh. No persisted receipt can supply it.
        if subject != "files_present" or status != d.ObservationStatus.OK:
            findings.readiness[subject] = status
        seen.add(subject)


def _handoff(
    request: IntakeRequest,
    records: Mapping[d.VersionRef, d.Record],
    findings: _Findings,
) -> None:
    form, effect = request.formal, request.effect
    if form is None:
        findings.hold("missing_formal", "supply_formal_handoff")
        return
    if not form.sweep or not effect:
        findings.hold("missing_anchor", "supply_action_and_sweep")
        return
    for ref, subject in ((effect, "artifact"), (form.sweep, "ownership")):
        evidence = records.get(ref)
        if (
            not isinstance(evidence, d.Observation)
            or evidence.subject != subject
            or not _bound(request, evidence)
            or evidence.outcome != d.ObservationStatus.OK
            or not evidence.coverage.result
        ):
            findings.hold("missing_" + subject)
    decisions = form.decisions
    if len(set(decisions)) != 3 or len(decisions) != 3:
        findings.hold("missing_three", "supply_three_decisions")
    prior = request.scope.position
    for ref in decisions:
        checkpoint = records.get(ref)
        if ref.position <= prior:
            findings.hold("decision_order")
        if ref.position >= effect.position:
            findings.hold("late", "inspect_effects")
        if (
            not isinstance(checkpoint, d.PremiseCheckpoint)
            or checkpoint.parent != request.scope
            or request.checkpoint_phase is not None
            and checkpoint.phase != request.checkpoint_phase
            or checkpoint.next_action != request.scope.ref.key.action
            or checkpoint.release_id != request.release_id
            or checkpoint.verdict != "CONFIRMED"
            or checkpoint.action_taken != "proceed"
            or not checkpoint.source
            or not checkpoint.source_digest
        ):
            findings.hold("unanchored")
        prior = ref.position
    claim = records.get(form.claim)
    artifact = records.get(effect)
    dependencies = {request.scope, *decisions, effect, form.sweep, *form.unresolved}
    if (
        not isinstance(claim, d.Claim)
        or claim.stage != form.stage
        or not isinstance(artifact, d.Observation)
        or not any(
            e.id == artifact.coverage.result and e.field in {"outcome", "artifact"}
            for e in claim.evidence
        )
        or dependencies != set(claim.dependencies)
        or not effect.position < form.sweep.position < form.claim.position
    ):
        findings.hold("unbound_claim")
    if form.unresolved:
        if not findings.owned.issuperset(form.unresolved):
            findings.hold("missing_owner", "identify_next_owner")
        findings.hold("unresolved", "resolve_open_claims")


def evaluate_intake(
    request: IntakeRequest,
    views: Sequence[d.View],
    presence: skills.Report,
    *,
    verified: bool = False,
    change: Change = Change(),
) -> IntakeResult:
    """Pure projection of the ordered batch and the caller's independent grant check."""
    action: d.Action = "read"
    try:
        action = _request_key(request).action
        return _evaluate(request, views, presence, verified, change, action)
    except Exception as exc:
        return _failure(action, _reason(exc))


def _evaluate(
    request: IntakeRequest,
    views: Sequence[d.View],
    presence: skills.Report,
    verified: bool,
    change: Change,
    action: d.Action,
) -> IntakeResult:
    findings = _Findings()
    if request.boundary == "progress":
        return IntakeResult(action, "allow", (), (), None, findings.readiness)
    refs = request.versions()
    if not _same_scope(request, refs):
        return _failure(action, "wrong-scope", "select_scope")
    records = _checked_records(request, refs, views, findings)
    scope = records.get(request.scope)
    lead = None
    if (
        not isinstance(scope, d.Scope)
        or scope.actor != request.actor
        or scope.role != request.role
        or scope.workflow != request.workflow
        or scope.policy_version != request.policy_version
        or request.target not in scope.effective
        or action not in scope.allowed
    ):
        findings.hold("wrong-scope", "select_scope")
    else:
        lead = scope.lead

    if request.boundary == "changed" and change.verdict == "hold":
        return _failure(action, change.reason or "unavailable", "verify_original")
    if request.boundary != "changed" or not lead or change.change != request.scope:
        change = Change()
        if request.boundary == "changed" and request.protected:
            findings.hold("unverified_change", "verify_original")
    if request.boundary in _FORMAL:
        _handoff(request, records, findings)
    if request.protected and verified is not True:
        findings.hold("authority", "verify_grant")
    _presence(request, presence, findings)
    _measurements(request, records, findings)
    required = request.required or (SUBJECTS if request.boundary in _FORMAL else ())
    warnings: list[str] = []
    for subject, status in findings.readiness.items():
        if status != d.ObservationStatus.OK:
            if subject in required:
                findings.hold(
                    subject,
                    "read_approved_entry"
                    if subject == "entry_read"
                    else "measure_" + subject,
                )
            else:
                warnings.append(subject)
    if (
        "entry_read" in findings.problems
        and findings.readiness["skill_discovered"] == d.ObservationStatus.OK
        and findings.readiness["entry_read"] == d.ObservationStatus.UNMEASURED
    ):
        findings.hold("description-only")
    if any(subject in findings.problems for subject in required):
        findings.hold("gap")
    verdict: Verdict = (
        "hold" if findings.problems else "allow" if request.protected else "report"
    )
    return IntakeResult(
        action,
        verdict,
        tuple(findings.problems),
        refs,
        next(iter(findings.problems.values()), None),
        findings.readiness,
        files_state=findings.files_state,
        release_id=findings.release_id,
        scope=request.scope,
        lead=lead,
        instruction=_INSTRUCTION if request.boundary in _BRIEF else None,
        warnings=tuple(warnings),
        change=change.change,
        candidate=change.candidate,
    )


def read_intake(
    store: d.DecisionStore,
    request: IntakeRequest,
    presence: skills.Report,
    *,
    verifier: d.GrantVerifier | None = None,
    origin: str = "file",
    resolve_original: Resolver | None = None,
    invariant: str | None = None,
) -> IntakeResult:
    """One verifier call at most, outside any lock, then one nonempty snapshot."""
    action: d.Action = "read"
    try:
        key = _request_key(request)
        action = key.action
        if request.boundary == "progress":
            return _evaluate(request, (), presence, False, Change(), action)
        refs = request.versions()
        if (store.tenant, store.project) != (
            key.tenant,
            key.project,
        ) or not _same_scope(request, refs):
            return _failure(action, "wrong-scope", "select_scope")
        verified = False
        if request.protected and verifier is not None:
            verified = verifier.verify(
                request.scope,
                actor=request.actor,
                role=request.role,
                action=action,
                target=intake_target(request),
                run=request.run,
            )
        views = store.check_many(refs)
        change = Change()
        if (
            request.boundary == "changed"
            and views
            and views[0].version == request.scope
        ):
            change = identify_change(
                views[0],
                origin=origin,
                resolve_original=resolve_original,
                invariant=invariant,
            )
        return _evaluate(request, views, presence, verified, change, action)
    except Exception as exc:
        return _failure(action, _reason(exc))
