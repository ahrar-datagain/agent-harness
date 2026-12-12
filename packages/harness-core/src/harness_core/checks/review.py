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
    watch,
)
from harness_core.decisions.model import canonical
from harness_core.errors import HarnessError

type Form = tuple[str, str, str | None]
type Walk = tuple[
    journey.JourneyRequest, coverage.CoverageOutcome, journey.JourneyResult
]


@dataclass(frozen=True)
class Finding:
    unit: str
    origin: brief.Origin
    reviewer: str
    ratings: tuple[str, ...]
    status: str
    by: str | None = None
    evidence: str | None = None
    owner: str | None = None
    person: d.Provenance | None = None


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


@dataclass(frozen=True)
class Review:
    target: brief.Target
    units: tuple[str, ...]
    reviewer: str
    paths: tuple[Form, ...]
    flows: tuple[str, ...]
    packet: str
    answer: str
    findings: tuple[Finding, ...]
    counts: tuple[tuple[str, int], ...]


@dataclass(frozen=True)
class Comparison:
    revision: str
    contains: frozenset[str]
    changes: tuple[Form, ...]


@dataclass(frozen=True)
class Group:
    group: str
    units: tuple[str, ...]
    paths: tuple[Form, ...]
    flows: tuple[str, ...]
    reviews: tuple[Review, ...] = ()


@dataclass(frozen=True)
class Waiver:
    source: d.Provenance
    reason: str
    expires: str
    group: str | None = None
    paths: tuple[Form, ...] = ()
    withdrawn: bool = False


@dataclass(frozen=True)
class Fix:
    before: tuple[Form, ...]
    after: tuple[Form, ...]
    finding: brief.Origin
    authors: tuple[str, ...]
    signed: str
    evidence: str


@dataclass(frozen=True)
class Release:
    base: str
    ship: tuple[brief.Export, ...]
    comparisons: tuple[Comparison, ...]
    groups: tuple[Group, ...]
    gate: coverage.CoverageOutcome
    walks: tuple[tuple[tuple[str, ...], Walk], ...]
    required: tuple[str, ...] = ()
    findings: tuple[Finding, ...] = ()
    waivers: tuple[Waiver, ...] = ()
    fixes: tuple[Fix, ...] = ()
    tests: tuple[tuple[str, str], ...] = ()
    configuration: tuple[tuple[str, str], ...] = ()
    generated: tuple[tuple[Form, str], ...] = ()
    required_sweeps: tuple[tuple[str, d.VersionRef], ...] = ()
    sweeps: tuple[tuple[str, leftovers.Inventory, leftovers.LeftoversResult], ...] = ()
    dependencies: tuple[d.VersionRef, ...] = ()
    history: tuple[d.VersionRef, ...] = ()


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


class _Hold(Exception):
    pass


def _need(ok: object, reason: str) -> None:
    if not ok:
        raise _Hold(reason)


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


def revision(exports: tuple[brief.Export, ...]) -> str:
    trees = {e.repo: e.tree for e in exports}
    _need(trees and len(trees) == len(exports), "stale")
    return _digest(exports[0].tree if len(exports) == 1 else canonical(trees))


def _gate(gate: coverage.CoverageOutcome | None, tree: str) -> coverage.CoverageBinding:
    if (
        not gate
        or not gate.binding
        or gate.status != "complete"
        or gate.verdict != "allow"
    ):
        raise _Hold(gate.reason if gate and gate.reason else "gates")
    _need(gate.binding.revision == tree, "stale")
    return gate.binding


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
        (a.premise, a.identity.actor, a.context, a.identity.model)
        for a in p.authors
        if a.scope == x.scope
    }
    _need(
        actual == {(w.key, w.actor, w.context, w.model) for w in p.writers}
        and len(actual) == len(p.writers),
        "writers",
    )
    _need(all(w.model != x.identity.model for w in p.writers), "writer-alias")
    _need(set(p.units) == {w.unit for w in p.writers}, "missing-unit")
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
    history = [p.counts, [asdict(f) for f in p.prior]]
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


def _person(source: d.Provenance | None) -> bool:
    return source is not None and source.source == source.role == "person"


def _blocking(f: Finding) -> bool:
    _need(
        f.ratings and set(f.ratings) <= {"LOW", "MEDIUM", "HIGH", "CRITICAL"},
        "findings",
    )
    return bool({"CRITICAL", "HIGH"}.intersection(f.ratings))


def _closed(f: Finding, reviewer: str) -> bool:
    fixed = f.status == "fixed" and f.by == reviewer
    withdrawn = f.status == "declined" and f.by == f.reviewer
    return bool(f.evidence and (_person(f.person) or fixed or withdrawn))


def _retain(old: Finding | None, new: Finding) -> None:
    if old:
        _need(old.unit == new.unit and old.reviewer == new.reviewer, "findings")
        _need(set(old.ratings) <= set(new.ratings), "findings")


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
    if current != t.assignment:
        _need(
            current.ref.key.scope_revision > t.assignment.ref.key.scope_revision, "slot"
        )
    _need(
        follow.operation == "follow_up"
        and current.ref.family == t.assignment.ref.family,
        "slot",
    )
    _need(current.revision >= t.assignment.revision, "slot")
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
    _need("REFUTED" not in checked.statuses, "refuted")
    _need(checked.statuses == ("CONFIRMED",), "unproven")
    m = evidence.inventory.manifest
    _need(m.writers == p.writers, "writers")
    _need(not checked.unattributed, "unattributed")
    prior = {f.origin: f for f in p.prior}
    _need(len(prior) == len(p.prior) and len(prior) == len(m.findings), "findings")
    _need(all(f.unit in p.units for f in p.prior), "findings")
    _need(
        {i.origin: i.state for i in m.findings}
        == {k: f.status for k, f in prior.items()},
        "findings",
    )
    who = follow.destination
    found = [
        replace(prior[r.origin], status=r.state, by=who, evidence=checked.answer_digest)
        for r in answer.rechecks
    ]
    owners = dict(p.owners)
    _need(len(p.owners) == len(owners) == len(answer.findings), "findings")
    _need(
        owners.keys() == {f.key for f in answer.findings}
        and set(owners.values()) <= set(p.units),
        "findings",
    )
    for f in answer.findings:
        origin = brief.Origin(
            t.group, f.repo, f.round, f.key, checked.answer_digest, f.tree
        )
        found.append(Finding(owners[f.key], origin, who, (f.severity or "",), f.state))
    counts = {u: n + 1 for u, n in p.counts if type(n) is int and n >= 0}
    _need(counts.keys() == set(p.units) and len(counts) == len(p.counts), "round")
    remove = {
        f.unit
        for f in found
        if _blocking(f) and not _closed(f, who) and counts[f.unit] >= 3
    }
    slot = assignment.check_current_assignment(db, follow, current, verifier=grants)
    if slot.verdict != "allow":
        return Decision("hold", slot.reason, remedy=slot.remedy)
    paths = tuple(dict.fromkeys((c.repo, c.path, c.after) for c in m.paths))
    record = Review(
        t,
        p.units,
        who,
        paths,
        tuple(i.key for i in m.workflows),
        checked.packet_digest,
        checked.answer_digest,
        tuple(found),
        tuple(counts.items()),
    )
    if remove:
        return Decision(
            "hold", "third-high", review=record, remove=tuple(sorted(remove))
        )
    return Decision("allow", reviewers=1, review=record)


def _compare(r: Release, lead: str) -> None:
    ship = revision(r.ship)
    _gate(r.gate, ship)
    line = {c.revision: c for c in r.comparisons}
    _need(len(line) == len(r.comparisons) and ship in line and r.base in line, "stale")
    _need(not line[ship].changes and line.keys() <= line[ship].contains, "stale")
    waived = {w.group for w in r.waivers if w.group}
    _need(
        r.groups and len({g.group for g in r.groups}) == len(r.groups), "missing-group"
    )
    _need(waived == {g.group for g in r.groups if not g.reviews}, "missing-group")
    exempt = {p for w in r.waivers for p in w.paths}
    for w in r.waivers:
        _need(_person(w.source) and not w.withdrawn and w.reason.strip(), "waiver")
        _need(bool(w.group) != bool(w.paths), "waiver")
    for form, lane in r.generated:
        _need(lane in r.gate.required and form[2], "generated")
        exempt.add(form)
    # The release delta needs a judgment. Changes since each group's last
    # round need a judgment that also contained that round's tree.
    obligations = {r.base}
    judged: dict[Form, list[tuple[str, set[str]]]] = {}
    affected: dict[tuple[str, str], set[str]] = {}
    last: dict[str, set[str]] = {}
    known: dict[brief.Origin, Finding] = {}
    reviewed: dict[str, Review] = {}
    for g in r.groups:
        _need(g.units and len(set(g.units)) == len(g.units), "missing-unit")
        if not g.reviews:
            exempt.update(g.paths)
            for flow in g.flows:
                last.setdefault(flow, set()).add(ship)
            continue
        own_paths: set[Form] = set()
        own_flows: set[str] = set()
        for record in g.reviews:
            own_paths.update(record.paths)
            own_flows.update(record.flows)
            rev = revision(record.target.exports)
            _need(rev in line and record.target.group == g.group, "stale")
            _need(set(record.units) == set(g.units), "missing-unit")
            flows = set(record.flows)
            for path in record.paths:
                judged.setdefault(path, []).append((rev, flows))
                affected.setdefault(path[:2], set()).update(record.flows)
            for flow in record.flows:
                last.setdefault(flow, set()).add(rev)
            for item in record.findings:
                _retain(known.get(item.origin), item)
                known[item.origin] = item
        final = g.reviews[-1]
        _need(set(g.paths) <= own_paths and set(g.flows) <= own_flows, "coverage")
        reviewed.update(dict.fromkeys(g.units, final))
        obligations.add(revision(final.target.exports))
    findings = {f.origin: f for f in r.findings}
    _need(
        len(findings) == len(r.findings) and known.keys() <= findings.keys(), "findings"
    )
    fixed: set[brief.Origin] = set()
    tests = set(r.tests) - set(r.configuration)
    for fix in r.fixes:
        f = findings[fix.finding]
        _need(
            fix.signed == lead
            and fix.authors
            and lead not in fix.authors
            and fix.evidence,
            "signoff",
        )
        keys = {a[:2] for a in fix.before}
        _need(keys and keys == {a[:2] for a in fix.after}, "signoff")
        _need(
            not _blocking(f) and (set(f.ratings) == {"LOW"} or keys <= tests),
            "open-blocker",
        )
        for before, after in zip(fix.before, fix.after, strict=True):
            _need(before[:2] == after[:2] and before in judged, "stale")
            judged[after] = judged[before]
        fixed.add(f.origin)
    for origin, f in findings.items():
        old = known.get(origin)
        _retain(old, f)
        if (_person(f.person) and f.evidence) or origin in fixed:
            continue
        _need(old and f.unit in reviewed, "findings")
        current = reviewed[f.unit]
        if old and _closed(old, current.reviewer) and old == f:
            continue
        if _blocking(f):
            _need(dict(current.counts)[f.unit] < 3, "third-high")
            raise _Hold("open-blocker")
        _need(f.owner, "follow-up")
    for rev in obligations:
        for form in line[rev].changes:
            if form in exempt:
                continue
            _need(form[:2] in affected, "uncovered-path")
            later = [fs for n, fs in judged.get(form, ()) if rev in line[n].contains]
            _need(later, "stale")
            _need(any(affected[form[:2]] <= fs for fs in later), "shared-workflow")
    walked: dict[str, set[str]] = {}
    for names, (request, _, out) in r.walks:
        if out.verdict != "allow" or not out.proof:
            raise _Hold(out.reason or "walk-mismatch")
        cut = line.get(request.plan.suite.revision)
        if not cut:
            raise _Hold("walk-mismatch")
        for flow in names:
            walked[flow] = set(cut.contains)
    _need(set(r.required) == walked.keys(), "walk-mismatch")
    for flow in r.required:
        _need(flow in last and last[flow] <= walked[flow], "walk-mismatch")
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
            and u in reviewed
            and inventory.tree in {e.tree for e in reviewed[u].target.exports},
            "leftovers",
        )


type Verify = Callable[
    [Release, claims.ClaimRequest, claims.Submission, claims.EvidenceBatch], bool
]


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
        issued: list[object] = [(r.gate.binding, r.gate), *(w for _, w in r.walks)]
        reviews = self.reviews.copy()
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
                    elif reviews.pop(row.source.record, None) != key.revision:
                        return False
                elif key in keys and key.stage == "checked" and row.issued in issued:
                    issued.remove(row.issued)
        return not issued and not reviews and not sweeps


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
        if group.reviews:
            key = _digest(canonical([asdict(a) for a in group.reviews]))
            reviews[key] = revision(group.reviews[-1].target.exports)
        for record in group.reviews:
            t = record.target
            _need(scope == (t.tenant, t.project, t.release, t.policy), "context")
    _compare(r, request.actor)
    parents = {
        u.origin.scope
        for row in request.plan
        if row.key.stage == "reviewed"
        for u in row.uses
        if u.source.record in reviews
    }
    result = claims.check_claims(
        db,
        request,
        submission,
        rules=rules,
        verifier=_Authority(r, verify, reviews),
        resolver=resolver,
        grant_verifier=grants,
        dependencies=tuple(dict.fromkeys((*r.dependencies, *parents))),
        history=r.history,
    )
    if result.verdict != "allow" or not result.proof:
        return Decision("hold", result.reason or "claims", remedy=result.remedy)
    for view in result.dependencies:
        if view.version in parents:
            owner = view.record
            _need(
                isinstance(owner, d.Scope)
                and owner.role == "lead"
                and owner.actor == request.actor,
                "authority",
            )
    if r.waivers:
        now = clock.read_ns(clock=db.clock)
        _need(all(clock.parse_utc_stamp(w.expires) > now for w in r.waivers), "waiver")
    owners = {(u, a.item): a for u, _, s in r.sweeps for a in s.assignments}
    opened = ((u, i, owners[u, i.item]) for u, _, s in r.sweeps for i in s.outstanding)
    return Decision(
        "allow",
        reviewers=len(reviews),
        outstanding=tuple(opened),
        keeps=tuple((u, k) for u, _, s in r.sweeps for k in s.keeps),
        exceptions=frozenset((u, e) for u, _, s in r.sweeps for e in s.exceptions),
        waived=r.waivers,
        walk="clean" if r.required else "no walk required",
        proof=result,
    )
