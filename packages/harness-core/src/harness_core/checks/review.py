"""One reviewer slot per batch, one accepted record per round.

Receiver-selected verifiers authenticate complete inventories, original run
links, Git comparisons and issuer pairs. Only 2B may publish a reservation.
The adapter rechecks the digest at dispatch and consumes the effect once.
"""

from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from functools import wraps
from hashlib import sha256
from typing import Literal

from harness_core import clock, leak
from harness_core import decisions as d
from harness_core.checks import (
    assignment,
    brief,
    claims,
    coverage,
    journey,
    leftovers,
    premise,
    review_findings,
    review_forms,
    watch,
)
from harness_core.checks.review_findings import Finding as Finding
from harness_core.checks.review_findings import Hold as _Hold
from harness_core.checks.review_findings import need as _need
from harness_core.checks.review_forms import Comparison as Comparison
from harness_core.checks.review_forms import Fix as Fix
from harness_core.checks.review_forms import Form as Form
from harness_core.checks.review_forms import Group as Group
from harness_core.checks.review_forms import Release as Release
from harness_core.checks.review_forms import Review as Review
from harness_core.checks.review_forms import Waiver as Waiver
from harness_core.checks.review_forms import Walk as Walk
from harness_core.checks.review_forms import gate_binding as _gate
from harness_core.checks.review_forms import revision as revision
from harness_core.decisions.model import canonical
from harness_core.errors import HarnessError


@dataclass(frozen=True)
class Panel:
    exports: tuple[brief.Export, ...]
    group: str
    round: int
    units: tuple[str, ...]
    writers: tuple[brief.Contributor, ...]
    authors: tuple[watch.Actor, ...]
    watcher: watch.Execution
    candidate: watch.Candidate | None
    gate: coverage.CoverageOutcome | None
    risk: premise.RiskInput
    prior: tuple[Finding, ...] = ()
    counts: tuple[tuple[str, int], ...] = ()
    owners: tuple[tuple[str, str], ...] = ()
    impact_maps: tuple[tuple[str, str], ...] = ()
    departed_findings: tuple[Finding, ...] = ()


@dataclass(frozen=True)
class Decision:
    verdict: Literal["allow", "hold"]
    reason: str | None = None
    reviewers: int = 0
    review: Review | None = None
    waived: tuple[Waiver, ...] = ()
    walk: str | None = None
    binding: str | None = None
    assignment: assignment.Result | None = None
    remove: tuple[str, ...] = ()
    remedy: str | None = None
    proof: claims.ClaimResult | None = None
    outstanding: tuple[tuple[str, leftovers.OpenItem, leftovers.Assignment], ...] = ()
    keeps: tuple[tuple[str, leftovers.Keep], ...] = ()
    exceptions: frozenset[tuple[str, str]] = frozenset()


def _guard[**P](fn: Callable[P, Decision]) -> Callable[P, Decision]:
    @wraps(fn)
    def run(*args: P.args, **kwargs: P.kwargs) -> Decision:
        try:
            return fn(*args, **kwargs)
        except _Hold as e:
            reason = str(e)
            remedy = (
                "another approved model, regroup or request a person's waiver"
                if reason == "no-reviewer"
                else None
            )
            return Decision("hold", reason, remedy=remedy)
        except HarnessError as e:
            return Decision("hold", e.code)
        except Exception:
            return Decision("hold", "unavailable")

    return run


def _digest(text: str) -> str:
    return sha256(text.encode()).hexdigest()


def _eligible(p: Panel, req: assignment.Request) -> str:
    c = p.candidate
    if (
        not c
        or c.role != "reviewer"
        or not all((c.approved, c.available, c.visible, c.controlled, c.within_budget))
    ):
        raise _Hold("no-reviewer")
    x = c.execution
    _need(
        x.identity.actor != p.watcher.identity.actor and x.context != p.watcher.context,
        "watcher-reused",
    )
    _need(watch.distinct_reviewer(p.authors, p.watcher, x), "self")
    actual = {
        (a.premise, a.identity.actor, a.context, a.identity.model) for a in p.authors
    }
    _need(
        p.writers
        and actual == {(w.key, w.actor, w.context, w.model) for w in p.writers}
        and len(actual) == len(p.writers),
        "writers",
    )
    _need(all(w.model != x.identity.model for w in p.writers), "writer-alias")
    _need(p.units and set(p.units) == {w.unit for w in p.writers}, "missing-unit")
    _need(len(p.units) == len(set(p.units)), "missing-unit")
    _need(req.role == "reviewer" and req.destination == x.identity.actor, "slot")
    _need(req.claims.group == p.group and p.round > 0, "slot")
    gate = _gate(p.gate, revision(p.exports))
    risk = premise.classify_risk(p.risk)
    key = gate.scope.ref.key
    _need(
        (key.tenant, key.project) == (req.claims.tenant, req.claims.project), "context"
    )
    _need(req.release_id == gate.release_id, "context")
    target = [p.group, p.round, req.environment, [e.to_dict() for e in p.exports]]
    roster = [w.to_dict() for w in p.writers]
    facts = [target, p.units, roster, c.to_dict(), p.watcher.to_dict(), gate.to_dict()]
    history = [
        p.counts,
        p.impact_maps,
        [asdict(f) for f in p.prior],
        [asdict(f) for f in p.departed_findings],
    ]
    return _digest(canonical([*facts, p.risk.to_dict(), asdict(risk), history]))


def _current(db: d.DecisionStore, req: assignment.Request) -> d.View:
    f = req.family
    return db.read_family(f.unit, f.action, f.kind, f.record_id)


@_guard
def reserve(
    db: d.DecisionStore,
    p: Panel,
    req: assignment.Request,
    *,
    verify: Callable[[Panel, assignment.Request], bool],
    grants: d.GrantVerifier,
    expected: str | None = None,
) -> Decision:
    """Pass the fresh digest on dispatch. A retained launch never becomes an effect."""
    _need(verify(p, req) is True, "authority")
    _need((req.claims.tenant, req.claims.project) == (db.tenant, db.project), "context")
    key = _eligible(p, req)
    _need(expected is None or expected == key, "stale")
    view = _current(db, req)
    pin = view.version
    if view != d.View("missing"):
        if (
            view.status != "current"
            or not pin
            or not isinstance(view.record, d.Observation)
            or not view.record.assignment
        ):
            raise _Hold("stale")
        slot = view.record.assignment
        if slot.phase == "unresolved":
            raise _Hold("launch-unknown")
        if slot.phase == "released":
            _need(
                req.operation == "replace" and req.expected_revision == pin.revision,
                "released",
            )
        else:
            _need(slot.destination == req.destination, "simultaneous")
            if req.operation == "follow_up":
                answer = assignment.check_current_assignment(
                    db, req, pin, verifier=grants
                )
            else:
                _need(
                    req.operation in ("launch", "replace")
                    and req.leadership.version == view.record.parent,
                    "slot",
                )
                answer = assignment.check_assignment(req, verifier=grants)
            return Decision(
                answer.verdict,
                answer.reason,
                binding=key,
                assignment=answer,
                remedy="follow_up"
                if slot.phase == "confirmed"
                else "reconcile_assignment",
            )
    _need(expected is None, "stale")
    result = assignment.reserve_assignment(db, req, verifier=grants)
    if result.reason in ("decision_conflict", "two-launches"):
        rival = _current(db, req)
        if (
            rival.status == "current"
            and isinstance(rival.record, d.Observation)
            and rival.record.assignment
            and rival.record.assignment.destination != req.destination
        ):
            raise _Hold("simultaneous")
    return Decision(
        result.verdict,
        result.reason,
        int(result.launch),
        binding=key,
        assignment=result,
        remedy=result.remedy,
    )


def _dispatch_grant(
    fate: d.PinFate,
    target: brief.Target,
    reviewer: str,
    tenant: str,
    project: str,
) -> tuple[d.VersionRef, d.PinFate]:
    """Verify the original confirmed dispatch slot and return its parent grant proof."""
    slot_pin = fate.pin
    ev = fate.original
    body = ev.body
    _need(
        ev.ref == slot_pin.ref
        and ev.event_id == slot_pin.event_id
        and ev.parents == tuple(p.pin for p in fate.parents)
        and (slot_pin.ref.key.tenant, slot_pin.ref.key.project) == (tenant, project)
        and slot_pin.ref.family
        == d.Family(target.group, "assign", "observation", _digest("reviewer"))
        and isinstance(body, d.Observation)
        and body.subject == "assignment"
        and body.assignment is not None
        and body.assignment.role == "reviewer"
        and body.role == "reviewer"
        and body.assignment.phase == "confirmed"
        and body.assignment.destination == reviewer
        and body.runtime == target.environment
        and body.release_id == target.release
        and body.outcome is d.ObservationStatus.OK
        and not body.gaps
        and body.coverage == d.Coverage(1, 1)
        and ev.provenance.source == "recorder"
        and ev.provenance.role == "recorder"
        and body.parent.ref.key.scope_revision == slot_pin.ref.key.scope_revision
        and len(fate.parents) == 1
        and fate.parents[0].pin == body.parent,
        "slot",
    )
    assert isinstance(body, d.Observation)
    orig_lead = body.parent
    orig_lead_fate = fate.parents[0]
    lead_ev = orig_lead_fate.original
    lead_body = lead_ev.body
    _need(
        lead_ev.ref == orig_lead.ref
        and lead_ev.event_id == orig_lead.event_id
        and lead_ev.parents == tuple(p.pin for p in orig_lead_fate.parents)
        and (orig_lead.ref.key.tenant, orig_lead.ref.key.project) == (tenant, project)
        and orig_lead.ref.family
        == d.Family(project, "assign", "scope", _digest("lead"))
        and isinstance(lead_body, d.Scope)
        and lead_body.role == "lead"
        and lead_body.actor == lead_body.lead
        and project in lead_body.effective
        and lead_ev.provenance.source in ("person", "policy"),
        "authority",
    )
    return orig_lead, orig_lead_fate


def _check_slot_and_grant(
    db: d.DecisionStore,
    follow: assignment.Request,
    current: d.VersionRef,
    t: brief.Target,
    grants: d.GrantVerifier,
) -> Decision | None:
    """Verify today's grant/slot and any renewal link in one store snapshot."""
    _need(
        (follow.claims.tenant, follow.claims.project) == (db.tenant, db.project),
        "claims",
    )
    intent = assignment.assignment_intent(follow, slot=current)
    if isinstance(intent, assignment.Result):
        return Decision("hold", intent.reason, remedy=intent.remedy)
    preflight = assignment.check_assignment(follow, verifier=grants, slot=current)
    if preflight.verdict != "allow":
        return Decision("hold", preflight.reason, remedy=preflight.remedy)
    lead_pin = intent.binding.leadership
    pins = (
        (lead_pin, current)
        if current == t.assignment
        else (lead_pin, current, t.assignment)
    )
    views = db.check_many(pins)
    _need(len(views) == len(pins), "unavailable")
    lead_view, current_view = views[0], views[1]
    lead_check = assignment.check_leadership(
        lead_view,
        follow.routes,
        follow.claims,
        environment=follow.environment,
        actor=intent.binding.lead,
        action=intent.action,
    )
    if lead_check.verdict != "allow":
        return Decision("hold", lead_check.reason, remedy=lead_check.remedy)
    slot_check = assignment.check_slot(
        current_view,
        current,
        leadership=lead_pin,
        unit=follow.unit,
        group=follow.claims.group,
        role=follow.role,
        destination=follow.destination,
        environment=follow.environment,
        release_id=follow.release_id,
    )
    if slot_check.verdict != "allow":
        return Decision("hold", slot_check.reason, remedy=slot_check.remedy)
    _need(
        lead_view.fate is not None
        and lead_view.fate.pin == lead_pin
        and lead_view.fate.interruption is None,
        "revoked",
    )
    _need(
        current_view.fate is not None
        and current_view.fate.pin == current
        and current_view.fate.interruption is None,
        "slot",
    )
    if current != t.assignment:
        dispatch_view = views[2]
        if dispatch_view.gaps:
            reason = dispatch_view.gaps[0]
            return Decision("hold", reason, remedy=d.GAP_REMEDIES[reason])
        fate = dispatch_view.fate
        _need(
            fate is not None
            and fate.pin == t.assignment
            and dispatch_view.version == current
            and fate.first is not None,
            "slot",
        )
        assert fate is not None
        orig_lead, orig_lead_fate = _dispatch_grant(
            fate, t, follow.destination, db.tenant, db.project
        )
        _need(
            orig_lead.ref.family == lead_pin.ref.family and orig_lead != lead_pin,
            "slot",
        )
        _need(claims.scope_ended(orig_lead, orig_lead_fate), "revoked")
        _need(fate.interruption is None, "slot")
    return None


@_guard
def accept(
    db: d.DecisionStore,
    p: Panel,
    follow: assignment.Request,
    current: d.VersionRef,
    request: brief.Request,
    packet: brief.Packet,
    evidence: brief.Evidence,
    answer: brief.Answer | None,
    *,
    verify: Callable[[Panel, assignment.Request, d.VersionRef, brief.Target], bool],
    grants: d.GrantVerifier,
    verifier: brief.BriefVerifier | None,
    rules: leak.Ruleset | None,
) -> Decision:
    """Verify the original dispatch and the live holder, including any renewal link."""
    t = request.target
    _need(verify(p, follow, current, t) is True, "authority")
    _eligible(p, follow)
    _need((t.exports, t.group, t.round) == (p.exports, p.group, p.round), "stale")
    _need((t.tenant, t.project) == (db.tenant, db.project), "context")
    _need(
        t.environment == follow.environment and t.release == follow.release_id, "slot"
    )
    _need(
        follow.operation == "follow_up"
        and current.ref.family == t.assignment.ref.family,
        "slot",
    )
    _need(request.operation == "return" and t.mode == "review", "stale")
    _need(p.candidate and request.selected == p.candidate.execution, "stale")
    checked = brief.check_brief(
        request, packet, evidence, verifier=verifier, rules=rules, answer=answer
    )
    if (
        checked.verdict != "allow"
        or not checked.answer_digest
        or not checked.packet_digest
        or not answer
    ):
        raise _Hold(checked.reason or "missing-answer")
    (verdict,) = checked.statuses
    m = evidence.inventory.manifest
    _need(m.writers == p.writers, "writers")
    _need(not checked.unattributed, "unattributed")
    who = follow.destination
    found, shown_context = review_findings.reconcile_round(
        p.prior,
        m.findings,
        p.units,
        answer,
        p.owners,
        verdict,
        who,
        checked.answer_digest,
        t.group,
        departed_findings=p.departed_findings,
    )
    counts, remove = review_findings.advance_counts(
        p.counts,
        p.units,
        found,
        prior=p.prior,
        group=t.group,
        impact_maps=p.impact_maps,
    )
    if held := _check_slot_and_grant(db, follow, current, t, grants):
        return held
    writers = {w.key: w.unit for w in m.writers}
    contributions: dict[Form, set[str]] = {}
    for c in m.paths:
        if c.contributor is None:
            raise _Hold("unattributed")
        form = (c.repo, c.path, c.after)
        contributions.setdefault(form, set()).add(writers[c.contributor])
    record = Review(
        t,
        p.units,
        who,
        tuple((form, tuple(sorted(units))) for form, units in contributions.items()),
        tuple(i.key for i in m.workflows),
        checked.packet_digest,
        checked.answer_digest,
        found,
        tuple(counts.items()),
        verdict,
        shown_context,
    )
    if remove:
        return Decision(
            "hold", "third-high", review=record, remove=tuple(sorted(remove))
        )
    return Decision("allow", reviewers=1, review=record)


def _verify_sweeps(
    r: Release,
    shipping: set[str],
    waived_units: set[str],
    reviewed: dict[str, Review],
) -> None:
    tasks = dict(r.required_sweeps)
    _need(len(r.required_sweeps) == len(tasks) == len(r.sweeps), "leftovers")
    for u, inventory, result in r.sweeps:
        _need(
            result.release_cleared and result.request == inventory.request,
            result.reason or "leftovers",
        )
        _need(
            tasks.pop(u, None) == inventory.request.slot
            and inventory.request.scope.ref.key.unit == u
            and u in shipping
            and inventory.tree
            in {
                e.tree
                for e in (r.ship if u in waived_units else reviewed[u].target.exports)
            },
            "leftovers",
        )


def _compare(r: Release, lead: str) -> None:
    forms = review_forms.collect_forms(r)
    finding_state = review_findings.collect_findings(
        r.groups, r.findings, forms.shipping
    )
    knowledge = review_findings.departure_knowledge(r.groups)
    fixed = review_findings.validate_fixes(
        finding_state.findings, r.fixes, forms.tests, forms.shipping, lead
    )
    steps = review_forms.build_fix_steps(
        r.fixes, forms.judged, forms.affected, forms.tests
    )
    review_findings.verify_findings(
        finding_state, fixed, forms.reviewed, forms.waived_units
    )
    review_forms.verify_coverage_and_walks(r, forms, steps, knowledge)
    _verify_sweeps(r, forms.shipping, forms.waived_units, forms.reviewed)


type Verify = Callable[
    [Release, claims.ClaimRequest, claims.Submission, claims.EvidenceBatch], bool
]


def _checked_key(item: object) -> tuple[str, ...]:
    match item:
        case (coverage.CoverageBinding() as b, object()):
            return ("gate", b.run, b.suite, b.revision, b.gate_digest)
        case (
            journey.JourneyRequest() as req,
            object(),
            journey.JourneyResult() as out,
        ):
            return ("walk", req.assertion, req.plan.suite.revision, *out.cases)
        case _:
            return ()


@dataclass(frozen=True)
class _Authority:
    data: Release
    authenticate: Verify
    reviews: dict[str, str]

    def verify(
        self,
        request: claims.ClaimRequest,
        submission: claims.Submission,
        batch: claims.EvidenceBatch,
        /,
    ) -> bool:
        r = self.data
        if self.authenticate(r, request, submission, batch) is not True:
            return False
        keys = set(request.required) & set(request.promote)
        issued: dict[tuple[str, ...], list[tuple[object, int]]] = {}
        pending = 0
        for item in ((r.gate.binding, r.gate), *(w for _, w in r.walks)):
            bucket = issued.setdefault(_checked_key(item), [])
            pending += 1
            for i, (existing, count) in enumerate(bucket):
                if existing == item:
                    bucket[i] = (existing, count + 1)
                    break
            else:
                bucket.append((item, 1))
        unused = set(self.reviews)
        sweeps = {inv.request.slot: (inv, out) for _, inv, out in r.sweeps}
        if len(sweeps) != len(r.sweeps):
            return False
        for row in batch.records:
            for key, _ in row.uses:
                if key.stage == "reviewed":
                    if key not in keys:
                        return False
                    pair = row.issued
                    if pair and isinstance(pair[0], leftovers.Inventory):
                        if sweeps.pop(pair[0].request.slot, None) != pair:
                            return False
                    elif self.reviews.get(row.source.record) != key.revision:
                        return False
                    else:
                        unused.discard(row.source.record)
                elif key in keys and key.stage == "checked":
                    bucket = issued.get(_checked_key(row.issued))
                    if bucket:
                        for i, (existing, count) in enumerate(bucket):
                            if count and existing == row.issued:
                                bucket[i] = (existing, count - 1)
                                pending -= 1
                                break
        return pending == 0 and not unused and not sweeps


@_guard
def release(
    db: d.DecisionStore,
    r: Release,
    request: claims.ClaimRequest,
    submission: claims.Submission,
    *,
    verify: Verify,
    resolver: claims.Resolver,
    grants: d.GrantVerifier,
    rules: leak.Ruleset | None,
) -> Decision:
    """One verifier authenticates the complete release inside 4A's final read."""
    _need(request.boundary == "release" and request.role == "lead", "authority")
    scope = (db.tenant, db.project, request.release_id, request.policy_version)
    reviews: dict[str, str] = {}
    for group in r.groups:
        for record in group.reviews:
            review_forms.check_review_shape(record)
            t = record.target
            _need(scope == (t.tenant, t.project, t.release, t.policy), "context")
        if group.reviews:
            key = _digest(canonical([asdict(a) for a in group.reviews]))
            reviews[key] = revision(group.reviews[-1].target.exports)
    _compare(r, request.actor)
    parents = {
        u.origin.scope
        for row in request.plan
        if row.key.stage == "reviewed"
        for u in row.uses
        if u.source.record in reviews
    }
    deps = tuple(dict.fromkeys((*r.dependencies, *parents)))
    dep_set = set(deps)
    hist_set = set(r.history)
    round_slots = tuple(
        dict.fromkeys(
            record.target.assignment for group in r.groups for record in group.reviews
        )
    )
    extra_slots = tuple(
        slot for slot in round_slots if slot not in dep_set and slot not in hist_set
    )
    result = claims.check_claims(
        db,
        request,
        submission,
        rules=rules,
        verifier=_Authority(r, verify, reviews),
        resolver=resolver,
        grant_verifier=grants,
        dependencies=deps,
        history=(*r.history, *extra_slots),
    )
    if result.verdict != "allow" or not result.proof:
        return Decision("hold", result.reason or "claims", remedy=result.remedy)
    dep_views = dict(zip(deps, result.dependencies, strict=True))
    slot_views = {
        **dep_views,
        **dict(zip(r.history, result.history[: len(r.history)], strict=True)),
        **dict(zip(extra_slots, result.history[len(r.history) :], strict=True)),
    }
    for pin in parents:
        owner = dep_views[pin].record
        _need(
            isinstance(owner, d.Scope)
            and owner.role == "lead"
            and owner.actor == request.actor,
            "authority",
        )
    for group in r.groups:
        for record in group.reviews:
            view = slot_views[record.target.assignment]
            if view.gaps:
                reason = view.gaps[0]
                return Decision("hold", reason, remedy=d.GAP_REMEDIES[reason])
            fate = view.fate
            _need(fate is not None and fate.pin == record.target.assignment, "slot")
            assert fate is not None
            orig_lead, orig_lead_fate = _dispatch_grant(
                fate, record.target, record.reviewer, db.tenant, db.project
            )
            _need(
                (
                    orig_lead_fate.first is None
                    and not orig_lead_fate.expired
                    and orig_lead_fate.interruption is None
                )
                or claims.scope_ended(orig_lead, orig_lead_fate),
                "revoked",
            )
    if r.waivers:
        now = clock.read_ns(clock=db.clock)
        _need(all(clock.parse_utc_stamp(w.expires) > now for w in r.waivers), "waiver")
    waived_groups = {w.group for w in r.waivers if w.group}
    shipping_reviewers = sum(
        1 for g in r.groups if g.units and g.reviews and g.group not in waived_groups
    )
    owners = {(u, a.item): a for u, _, s in r.sweeps for a in s.assignments}
    opened = ((u, i, owners[u, i.item]) for u, _, s in r.sweeps for i in s.outstanding)
    proof = (
        replace(result, history=result.history[: len(r.history)])
        if extra_slots
        else result
    )
    return Decision(
        "allow",
        reviewers=shipping_reviewers,
        outstanding=tuple(opened),
        keeps=tuple((u, k) for u, _, s in r.sweeps for k in s.keeps),
        exceptions=frozenset((u, e) for u, _, s in r.sweeps for e in s.exceptions),
        waived=r.waivers,
        walk="clean" if r.required else "no walk required",
        proof=proof,
    )
