"""Read one authenticated handoff. No discovery, publication or cleanup.

The receiver preloads the complete inventory, routes, claims and coverage
authorities independently of the submitted request. An allow applies only to
the requested use at this cut. Recheck at use across independent systems.
"""

from collections import Counter
from dataclasses import dataclass, field, fields
from typing import Annotated, Literal, Protocol, cast, get_args

from harness_core import clock, leak
from harness_core import decisions as d
from harness_core.checks import assignment, coverage, intake
from harness_core.decisions.model import Count, Digest, Fact, Positive, Stamp
from harness_core.errors import HarnessError

Purpose = Literal["clean", "partial", "disposition", "release"]
Category = Literal[
    "repositories",
    "paths",
    "generated",
    "references",
    "commits",
    "processes",
    "keeps",
    "decisions",
    "findings",
    "checks",
]
Publication = Literal["local-only", "required"]
PathState = Digest | Literal["absent"] | None
Failure = Literal["failed", "error", "xpass"]
WorkReason = Literal[
    "open-low",
    "open-medium",
    "open-high",
    "open-critical",
    "unresolved",
    "owned-change",
    "generated",
    "owned-process",
    "outstanding-check",
    "unpushed",
    "second-unpushed",
    "missing-pass",
    Failure,
]
OpenReason = Literal[
    WorkReason,
    "stale-finding",
    "unanchored",
    "pending-finding",
    "disputed",
    "decline-authority",
    "skip",
    "unknown-owner",
    "unknown-baseline",
    "unknown-commit",
    "unknown-upstream",
    "unknown-process",
    "unknown-paths",
    "missing-repository",
    "ownership-conflict",
    "dead-reference",
    "invalid-keep",
    "expired-keep",
    "invalid-process",
    "invalid-start",
    "invalid-assignment",
]
_WORK = frozenset(get_args(WorkReason))


@dataclass(frozen=True)
class Request(Fact):
    purpose: Purpose
    scope: d.VersionRef
    slot: d.VersionRef
    leadership: d.VersionRef
    run: Digest
    lead: Digest
    verifying_run: Digest
    environment: Digest
    release_id: Digest
    artifact: Digest


@dataclass(frozen=True)
class Baseline(Fact):
    scope: d.VersionRef
    slot: d.VersionRef
    run: Digest
    evidence: Digest


@dataclass(frozen=True)
class Proof(Fact):
    """The evidence binds this category's exact members, including an empty set."""

    category: Category
    evidence: Digest
    count: Count


@dataclass(frozen=True)
class RepositoryPolicy(Fact):
    repository: Digest
    source: Literal["assignment", "gate", "tool"]
    baseline: Digest
    publication: Publication | None
    remote_ref: Digest | None


@dataclass(frozen=True)
class Suite(Fact):
    binding: coverage.CoverageBinding
    required_pass: tuple[Digest, ...]
    required_gate: bool


@dataclass(frozen=True)
class Decision(Fact):
    pin: d.VersionRef
    dependencies: tuple[d.VersionRef, ...]
    evidence: tuple[d.Evidence, ...]
    recorder: Digest
    round: Positive | None
    reviewers: tuple[Digest, ...]


@dataclass(frozen=True)
class Inventory(Fact):
    """Receiver's current assignment, policy, evidence cut and expected work."""

    request: Request
    approved: d.Scope
    baseline: Baseline
    generation: Digest
    observed_at: Stamp
    expires: Stamp
    tree: Annotated[str, "tree"]
    proofs: tuple[Proof, ...]
    repositories: tuple[RepositoryPolicy, ...]
    decisions: tuple[Decision, ...]
    suites: tuple[Suite, ...]
    blocking_severities: tuple[Literal["CRITICAL", "HIGH", "MEDIUM", "LOW"], ...]
    required_checks: tuple[Digest, ...]
    # Current recorder pins, when the authority uses the decision store.
    observations: tuple[d.VersionRef, ...] = ()


@dataclass(frozen=True)
class Owner(Fact):
    relation: Literal["writer", "prior", "parallel", "mixed", "unknown"]
    actor: Digest | None


@dataclass(frozen=True)
class Commit(Fact):
    item: Digest
    oid: Digest
    owner: Owner
    parents: tuple[Digest, ...]


@dataclass(frozen=True)
class Repository(Fact):
    """For required publication, query the baseline and every listed commit.

    contains is the subset verified upstream at the exact ref, including the
    baseline even when the range above it is empty. None means no reading.
    """

    repository: Digest
    baseline: Digest | None
    head: Digest | None
    paths_complete: bool
    ignored_complete: bool
    tracking_current: bool
    remote_current: bool
    verified_ref: Digest | None
    contains: tuple[Digest, ...] | None
    commits: tuple[Commit, ...]


@dataclass(frozen=True)
class Change(Fact):
    """Each observation is a digest, verified absence ("absent"), or unknown (None)."""

    repository: Digest
    item: Digest
    baseline: PathState
    current: PathState
    owner: Owner
    generated: bool
    renamed: bool
    other_side: Digest | None


@dataclass(frozen=True)
class Instance(Fact):
    namespace: Digest | None
    boot: Positive | None
    # Retain malformed boolean numbers for an explicit invalid-process result.
    pid: int | bool | None
    start_ticks: Count | None


@dataclass(frozen=True)
class Process(Fact):
    item: Digest
    instance: Instance
    owner: Owner
    session: Digest | None
    call: Digest | None
    scope_conflict: bool
    live: bool
    event: (
        Literal["stop", "kept", "refused", "sweep", "run-start", "run-stop", "error"]
        | None
    )
    terminal: Instance | None


@dataclass(frozen=True)
class LiveCapture(Fact):
    namespace: Digest | None
    boot: Positive | None
    complete: bool
    live: tuple[Instance, ...]


@dataclass(frozen=True)
class Keep(Fact):
    kind: Literal["port", "command", "path"]
    selector: Digest
    instance: Instance
    owner: Digest | None
    reason: Digest | None
    durable_location: Digest | None
    expires: Stamp | None
    approval: Literal["policy", "file"] | None


@dataclass(frozen=True)
class Assignment(Fact):
    item: Digest
    owner: Digest | None
    action: Digest | None
    approval: Literal["policy", "file"] | None
    accepted: bool
    release_id: Digest
    expires: Stamp


@dataclass(frozen=True)
class Review(Fact):
    pin: d.VersionRef
    declined_by: Digest | None


@dataclass(frozen=True)
class Check(Fact):
    item: Digest
    state: Literal["passed", "pending", "running", "failed", "error", "skipped"]


@dataclass(frozen=True)
class Capture(Fact):
    generation: Digest
    proofs: tuple[Proof, ...]
    baseline: Baseline | None
    routes_complete: bool
    repositories: tuple[Repository, ...]
    paths: tuple[Change, ...]
    generated: tuple[Digest, ...]
    dead_references: tuple[Digest, ...]
    processes: tuple[Process, ...]
    lifecycle_complete: bool
    live: tuple[LiveCapture, ...]
    keeps: tuple[Keep, ...]
    keeps_valid: bool
    decisions: tuple[d.VersionRef, ...]
    findings: tuple[Review, ...]
    findings_complete: bool
    checks: tuple[Check, ...]
    assignments: tuple[Assignment, ...]


@dataclass(frozen=True)
class Snapshot:
    capture: Capture
    # The envelope identifies even an unavailable outcome without a binding.
    suites: tuple[tuple[coverage.CoverageBinding, coverage.CoverageOutcome], ...]


class Verifier(Protocol):
    """Receiver-owned, preloaded, immutable for this call.

    Authenticate the entire cut, including source versions, category membership
    and absence, untracked routes, ownership, lifecycle, policy, approvals and
    owner acceptance. Invalidate on any change through expiry. A digest or a
    local record alone cannot prove these, including absence of a new family.
    """

    inventory: Inventory
    routes: assignment.RouteConfig
    claims: assignment.Claims
    grants: d.GrantVerifier

    def verify_snapshot(
        self, request: Request, snapshot: Snapshot, inventory: Inventory, /
    ) -> bool: ...


@dataclass(frozen=True)
class OpenItem:
    item: str
    reason: str
    blocker: bool = False
    owner: str | None = None
    marker: Literal["release-blocker"] | None = None


@dataclass(frozen=True)
class LeftoversResult:
    verdict: Literal["allow", "hold", "report"]
    reason: str | None
    clean: bool
    release_cleared: bool
    request: Request | None = None
    generation: str | None = None
    outstanding: tuple[OpenItem, ...] = ()
    issues: frozenset[str] = frozenset()
    escalated: frozenset[str] = frozenset()
    assignments: tuple[Assignment, ...] = ()
    preserved: frozenset[str] = frozenset()
    exceptions: frozenset[str] = frozenset()
    keeps: tuple[Keep, ...] = ()
    coverage_results: tuple[
        tuple[coverage.CoverageBinding, coverage.CoverageOutcome], ...
    ] = ()
    remedy: str | None = None


class _Refusal(Exception):
    def __init__(self, reason: str, remedy: str | None = None) -> None:
        self.reason = reason
        self.remedy = remedy


def _require(ok: bool, reason: str) -> None:
    if not ok:
        raise _Refusal(reason)


def _validate(fact: Fact) -> None:
    """Recheck exact field types even if a nested constructor was bypassed."""
    fact.__post_init__()
    for f in fields(fact):
        value = getattr(fact, f.name)
        if isinstance(value, Fact):
            _validate(value)
        elif type(value) is tuple:
            for child in cast(tuple[object, ...], value):
                if isinstance(child, Fact):
                    _validate(child)


def _unique[T](items: tuple[T, ...], reason: str) -> set[T]:
    result = set(items)
    _require(len(result) == len(items), reason)
    return result


@dataclass
class _Report:
    inventory: Inventory
    open: list[OpenItem] = field(default_factory=list[OpenItem])
    integrity_failure: str | None = None
    issues: set[str] = field(default_factory=set[str])
    preserved: set[str] = field(default_factory=set[str])
    exceptions: set[str] = field(default_factory=set[str])
    kept: list[Keep] = field(default_factory=list[Keep])
    # Assignments carry only an item ID, not a category or invocation.
    eligible: Counter[str] = field(default_factory=Counter[str])
    coverage_results: list[
        tuple[coverage.CoverageBinding, coverage.CoverageOutcome]
    ] = field(
        default_factory=list[tuple[coverage.CoverageBinding, coverage.CoverageOutcome]]
    )

    def _record(self, issue: OpenItem, *, work: bool) -> None:
        self.issues.add(issue.reason)
        if issue.marker:
            self.issues.add(issue.marker)
        if not work and self.integrity_failure is None:
            self.integrity_failure = issue.reason
        self.open.append(issue)

    def add(
        self,
        item: str,
        reason: OpenReason,
        *,
        blocker: bool = False,
        owner: str | None = None,
        marker: Literal["release-blocker"] | None = None,
    ) -> None:
        self._record(
            OpenItem(item, reason, blocker, owner, marker), work=reason in _WORK
        )

    def refusal(self, item: str, reason: str, *, blocker: bool) -> None:
        # Even "failed", "error" or "xpass" can be the primary reason on
        # an incomplete receipt. Such a diagnostic never proves execution.
        self._record(OpenItem(item, reason, blocker), work=False)

    def owned(self, item: str, owner: Owner) -> bool:
        # The baseline, not the actor, identifies work from a previous unit.
        if owner.relation == "prior":
            self.preserved.add(item)
        elif owner.relation == "mixed":
            self.add(item, "ownership-conflict")
        elif owner.relation == "unknown" or owner.actor is None:
            self.add(item, "unknown-owner")
        elif (owner.relation == "writer") != (
            owner.actor == self.inventory.approved.actor
        ):
            self.add(item, "ownership-conflict")
        elif owner.relation == "writer":
            return True
        else:
            self.preserved.add(item)
        return False


def _authenticate(
    store: d.DecisionStore, request: Request, snapshot: Snapshot, verifier: Verifier
) -> tuple[Inventory, assignment.RouteConfig, assignment.Claims]:
    inv, routes, claims = verifier.inventory, verifier.routes, verifier.claims
    _require(
        type(request) is Request
        and type(snapshot) is Snapshot
        and type(snapshot.capture) is Capture
        and type(inv) is Inventory,
        "unbound",
    )
    _validate(request)
    _validate(inv)
    _validate(snapshot.capture)
    key = request.scope.ref.key
    _require(
        type(routes) is assignment.RouteConfig
        and type(claims) is assignment.Claims
        and inv.request == request
        and (key.tenant, key.project, key.unit)
        == (claims.tenant, claims.project, claims.unit)
        and (key.tenant, key.project) == (store.tenant, store.project)
        and request.lead == inv.approved.lead
        and request.lead != inv.approved.actor
        and request.verifying_run != request.run
        and request.scope.ref.kind == "scope"
        and key.action in inv.approved.allowed
        and request.slot.ref.kind == "observation"
        and inv.approved.role in ("writer", "reviewer", "watcher"),
        "authority",
    )
    route = routes.lookup(key.tenant, request.environment, key.project)
    _require(
        route is not None
        and route.leadership == request.leadership
        and route.lead == request.lead,
        "authority",
    )
    target = assignment.leadership_target(
        routes, claims, environment=request.environment, release_id=request.release_id
    )
    if isinstance(target, assignment.Result):
        raise _Refusal(target.reason or "authority", target.remedy)
    _require(
        verifier.verify_snapshot(request, snapshot, inv) is True
        and verifier.grants.verify(
            request.leadership,
            actor=request.lead,
            role="lead",
            action="verify",
            target=target,
            run=request.verifying_run,
        )
        is True,
        "authority",
    )
    return inv, routes, claims


def _inventory(inv: Inventory, data: Capture, claims: assignment.Claims) -> None:
    req = inv.request
    _require(data.generation == inv.generation, "stale-inventory")
    _require(
        data.baseline == inv.baseline
        and (inv.baseline.scope, inv.baseline.slot, inv.baseline.run)
        == (req.scope, req.slot, req.run),
        "unknown-baseline",
    )
    _require(data.routes_complete, "unknown-scope")
    expected = _unique(
        tuple(r.repository for r in inv.repositories), "duplicate-repository"
    )
    actual = _unique(
        tuple(r.repository for r in data.repositories), "duplicate-repository"
    )
    _require(
        bool(expected)
        and any(r.source == "assignment" for r in inv.repositories)
        and expected == actual,
        "missing-repository",
    )
    resources = _unique(tuple(r.ref for r in claims.resources), "ownership-conflict")
    _require(expected <= inv.approved.effective & resources, "unknown-scope")
    decisions = _unique(tuple(row.pin for row in inv.decisions), "unbound")
    reviews = {row.pin for row in inv.decisions if row.round is not None}
    _require(_unique(data.decisions, "unbound") == decisions, "unbound")
    _require(
        data.findings_complete
        and _unique(tuple(r.pin for r in data.findings), "unknown-findings") == reviews,
        "unknown-findings",
    )
    _require(
        _unique(tuple(row.item for row in data.checks), "outstanding-check")
        >= _unique(inv.required_checks, "outstanding-check"),
        "outstanding-check",
    )
    # Positive proof is mandatory even for a count of zero. The authenticated
    # member evidence prevents replacement of one entry by a different one.
    counts = {
        "repositories": len(actual),
        "paths": len(data.paths),
        "generated": len(data.generated),
        "references": len(data.dead_references),
        "commits": sum(len(r.commits) for r in data.repositories),
        "processes": len(data.processes),
        "keeps": len(data.keeps),
        "decisions": len(decisions),
        "findings": len(reviews),
        "checks": len(data.checks) + len(inv.suites),
    }
    categories = set(get_args(Category))
    for batch in (inv.proofs, data.proofs):
        _require(
            _unique(tuple(p.category for p in batch), "unproven-category") == categories
            and all(counts[p.category] == p.count for p in batch),
            "unproven-category",
        )
    _require(set(data.proofs) == set(inv.proofs), "unproven-category")


def _views(
    store: d.DecisionStore,
    inv: Inventory,
    routes: assignment.RouteConfig,
    claims: assignment.Claims,
) -> dict[d.VersionRef, d.View]:
    req = inv.request
    decisions = {row.pin for row in inv.decisions}
    pins = (
        req.leadership,
        req.slot,
        req.scope,
        *inv.observations,
        *(row.pin for row in inv.decisions),
    )
    if inv.approved.parent:
        pins += (inv.approved.parent,)
    pins = tuple(dict.fromkeys(pins))
    key = req.scope.ref.key
    named = set(pins)
    observations = _unique(inv.observations, "unbound")
    _require(
        all(pin.ref.kind == "observation" and pin != req.slot for pin in observations),
        "unbound",
    )
    for pin in pins:
        k = pin.ref.key
        _require((k.tenant, k.project) == (key.tenant, key.project), "unbound")
        if pin in decisions or pin in observations:
            _require(
                (k.unit, k.action, k.scope_revision)
                == (key.unit, key.action, key.scope_revision),
                "unbound",
            )
    for row in inv.decisions:
        _require(
            row.pin.ref.kind == "claim"
            and req.scope in row.dependencies
            and _unique(row.dependencies, "unbound") <= named
            and all(dep.position < row.pin.position for dep in row.dependencies),
            "unbound",
        )
    batch = store.check_many(pins)
    _require(type(batch) is tuple and len(batch) == len(pins), "incomplete")
    by_pin = dict(zip(pins, batch, strict=True))
    for pin, view in by_pin.items():
        _require(type(view) is d.View and type(view.gaps) is tuple, "unbound")
        view.__post_init__()
        if view.gaps:
            gap = view.gaps[0]
            raise _Refusal(gap, d.GAP_REMEDIES[gap])
        # OM-R holds a claim for its own unsupported status. The next owner
        # and the unresolved issue still belong in an honest partial account.
        held = (
            pin in decisions
            and type(view.record) is d.Claim
            and view.record.status != "supported"
        )
        if view.status != ("held" if held else "current"):
            raise _Refusal("revoked" if view.status == "invalidated" else view.status)
        if (
            type(view.version) is not d.VersionRef
            or view.version != pin
            or type(view.sequence) is not int
            or view.sequence < 1
            or view.invalidation is not None
            or type(view.provenance) is not d.Provenance
            or view.record is None
            or type(view.record) not in (d.Scope, d.Observation, d.Claim)
            or view.record.kind != pin.ref.kind
        ):
            raise _Refusal("unbound")
        _validate(view.version)
        _validate(view.provenance)
        _validate(view.record)
        _require(view.provenance.source != "file", "wrong-source")
        if pin == req.scope:
            _require(
                view.record == inv.approved
                and view.provenance.run == req.run
                and view.provenance.source in ("person", "policy", "delegation"),
                "unbound",
            )
        elif pin == inv.approved.parent:
            _require(
                type(view.record) is d.Scope
                and inv.approved.narrows(view.record)
                and view.provenance.source in ("person", "policy", "delegation"),
                "unbound",
            )
        elif pin in observations:
            _require(
                type(view.record) is d.Observation
                and view.record.parent == req.scope
                and view.record.release_id == req.release_id
                and view.record.runtime == req.environment
                and view.record.outcome == d.ObservationStatus.OK
                and view.record.observed_at <= inv.observed_at
                and view.provenance.source == "recorder"
                and view.provenance.role == "recorder"
                and view.provenance.run == req.run,
                "unbound",
            )
    lead = assignment.check_leadership(
        by_pin[req.leadership],
        routes,
        claims,
        environment=req.environment,
        actor=req.lead,
        action="verify",
    )
    if lead.verdict != "allow":
        raise _Refusal(lead.reason or "authority", lead.remedy)
    slot = assignment.check_slot(
        by_pin[req.slot],
        req.slot,
        leadership=req.leadership,
        unit=key.unit,
        group=claims.group,
        role=inv.approved.role,
        destination=inv.approved.actor,
        environment=req.environment,
        release_id=req.release_id,
    )
    if slot.verdict != "allow":
        raise _Refusal(slot.reason or "unbound", slot.remedy)
    return by_pin


def _repository(report: _Report, repo: Repository, policy: RepositoryPolicy) -> None:
    key = repo.repository
    if repo.baseline != policy.baseline:
        report.add(key, "unknown-baseline")
    if not repo.paths_complete or not repo.ignored_complete:
        report.add(key, "unknown-paths")
    if not repo.tracking_current:
        report.issues.add("stale-tracking")
    commits = {c.oid: c for c in repo.commits}
    _require(len(commits) == len(repo.commits), "unknown-commit")
    if repo.head is None or (repo.head != policy.baseline and repo.head not in commits):
        report.add(key, "unknown-commit")
    public = _unique(repo.contains or (), "unknown-upstream")
    known = (
        policy.publication == "required"
        and policy.remote_ref is not None
        and repo.remote_current
        and repo.verified_ref == policy.remote_ref
        and repo.contains is not None
    )
    release = report.inventory.request.purpose == "release"
    if (
        release
        and policy.publication != "local-only"
        and (not known or policy.baseline not in public)
    ):
        # The commit range above the baseline need not include its starting point.
        report.add(key, "unknown-upstream", blocker=True)
    ancestors: list[str] = []
    for c in repo.commits:
        owned = report.owned(c.item, c.owner)
        if owned:
            report.eligible[c.item] += 1
        elif not (release and c.owner.relation == "prior"):
            continue
        if policy.publication == "local-only":
            continue
        if not known:
            report.add(
                c.item, "unknown-upstream", blocker=policy.publication == "required"
            )
        elif c.oid not in public:
            reason = "unpushed" if policy.source == "assignment" else "second-unpushed"
            report.add(c.item, reason, blocker=True)
            ancestors.extend(c.parents)
    # Traverse the required unpublished ancestry once, even for shared parents.
    seen: set[str] = set()
    while ancestors:
        oid = ancestors.pop()
        if oid in seen or oid in public:
            continue
        seen.add(oid)
        parent = commits.get(oid)
        if parent is None:
            report.add(key, "unknown-commit")
        else:
            if parent.item in report.preserved:
                report.issues.add("unpublished-ancestor")
            ancestors.extend(parent.parents)


def _work(report: _Report, data: Capture) -> None:
    policies = {r.repository: r for r in report.inventory.repositories}
    _unique(
        tuple(c.item for r in data.repositories for c in r.commits), "unknown-commit"
    )
    for repo in data.repositories:
        _repository(report, repo, policies[repo.repository])
    _unique(tuple(p.item for p in data.paths), "unknown-paths")
    for path in data.paths:
        # A named neighbour is independent of our path observations. Prior
        # attribution, however, only protects a proven unchanged path.
        prior = path.owner.relation == "prior"
        if not prior and not report.owned(path.item, path.owner):
            continue
        if path.repository not in policies:
            report.add(path.item, "missing-repository")
        elif path.baseline is None or path.current is None:
            report.add(path.item, "unknown-paths")
        elif prior:
            if path.current != path.baseline:
                report.add(path.item, "ownership-conflict")
            else:
                report.preserved.add(path.item)
        elif path.renamed and path.other_side is None:
            report.add(path.item, "unknown-paths")
        else:
            report.eligible[path.item] += 1
            if path.current != path.baseline:
                report.add(path.item, "generated" if path.generated else "owned-change")
    for item in _unique(data.generated, "generated"):
        report.eligible[item] += 1
        report.add(item, "generated")
    for item in _unique(data.dead_references, "dead-reference"):
        report.add(item, "dead-reference")
    required = set(report.inventory.required_checks)
    for check in data.checks:
        report.eligible[check.item] += 1
        if check.state != "passed":
            report.add(check.item, "outstanding-check", blocker=check.item in required)


def _processes(report: _Report, data: Capture, now: Stamp) -> None:
    _require(data.lifecycle_complete, "unknown-process")
    _require(data.keeps_valid, "invalid-keep")
    _unique(tuple(p.item for p in data.processes), "unknown-process")
    owned: list[Process] = []
    preserved: set[Instance] = set()
    for process in data.processes:
        if report.owned(process.item, process.owner):
            owned.append(process)
        elif (
            process.item in report.preserved and type(process.instance.pid) is not bool
        ):
            # A boolean pid must never consume the live observation of pid 1.
            preserved.add(process.instance)
    instances = _unique(tuple(p.instance for p in owned), "unknown-process")
    _require(instances.isdisjoint(preserved), "ownership-conflict")
    keeps: dict[Instance, Keep] = {}
    for keep in data.keeps:
        if type(keep.instance.pid) is not bool and keep.instance in preserved:
            continue
        if keep.instance not in instances:
            if keep.owner is None or keep.owner == report.inventory.approved.actor:
                report.add(keep.selector, "invalid-keep")
            continue
        _require(keep.instance not in keeps, "invalid-keep")
        keeps[keep.instance] = keep
    captures: dict[tuple[str | None, int | None], set[Instance]] = {}
    observed: set[Instance] = set()
    for capture in data.live:
        key = capture.namespace, capture.boot
        _require(
            capture.complete and None not in key and key not in captures,
            "unknown-process",
        )
        relevant = tuple(
            i for i in capture.live if type(i.pid) is bool or i not in preserved
        )
        captures[key] = _unique(relevant, "unknown-process")
        _require(
            all(
                (i.namespace, i.boot) == key
                and type(i.pid) is int
                and i.pid > 0
                and i.start_ticks is not None
                for i in relevant
            ),
            "unknown-process",
        )
        observed.update(relevant)
    for p in owned:
        ident = p.instance
        item = p.item
        if ident.pid is not None and (type(ident.pid) is not int or ident.pid <= 0):
            report.add(item, "invalid-process")
            continue
        if None in (ident.pid, ident.namespace, ident.boot, ident.start_ticks):
            report.add(item, "unknown-process")
            continue
        if p.scope_conflict:
            report.add(item, "ownership-conflict")
            continue
        if not (p.session or p.call):
            report.add(item, "unknown-owner")
            continue
        live = captures.get((ident.namespace, ident.boot))
        if live is not None and (ident in live) != p.live:
            report.add(item, "unknown-process")
        observed.discard(ident)
        report.eligible[item] += 1
        if not p.live:
            # Positive terminal evidence, or natural exit in a complete
            # same-namespace, same-boot capture. Never infer from a stop log.
            natural = p.event is None and live is not None and ident not in live
            terminal = (
                p.terminal is not None
                and type(p.terminal.pid) is int
                and p.terminal == ident
            )
            if not (terminal or (p.terminal is None and natural)):
                report.add(item, "unknown-process")
            continue
        keep = keeps.pop(ident, None)
        if keep is None:
            report.add(item, "invalid-keep" if p.event == "kept" else "owned-process")
        elif (
            keep.approval != "policy"
            or keep.owner != p.owner.actor
            or type(keep.instance.pid) is not int
            or keep.reason is None
            or keep.durable_location is None
            or keep.expires is None
            or p.terminal is not None
            or p.event in ("refused", "error")
        ):
            report.add(item, "invalid-keep")
        elif keep.expires <= now:
            report.add(item, "expired-keep")
        else:
            report.kept.append(keep)
            report.exceptions.add("keep")
    for keep in keeps.values():
        report.add(keep.selector, "invalid-keep")
    if observed:
        report.add(data.generation, "unknown-owner")


def _decisions(
    report: _Report, data: Capture, views: dict[d.VersionRef, d.View]
) -> None:
    inv = report.inventory
    reviews = {r.pin: r for r in data.findings}
    for expected in inv.decisions:
        pin = expected.pin
        view = views[pin]
        claim, source = view.record, view.provenance
        if type(claim) is not d.Claim or source is None:
            raise _Refusal("unbound")
        _require(
            source.source == "recorder"
            and source.role == "recorder"
            and source.actor == expected.recorder
            and source.actor != inv.approved.actor
            and source.run == inv.request.run,
            "wrong-source",
        )
        _require(
            claim.dependencies == expected.dependencies
            and claim.evidence == expected.evidence,
            "unbound",
        )
        item = pin.ref.record_id
        report.eligible[item] += 1
        finding = claim.finding
        supported = intake.claim_supports(view)
        # Shared support alone allows pending, unanchored and declined
        # findings. Handoff needs the last checked tree and a final decision.
        reason: OpenReason | None = None
        blocker = False
        if finding is None:
            _require(
                expected.round is None and claim.assertion_kind != "finding",
                "unknown-findings",
            )
            if not supported or claim.disposition != "accepted":
                reason = "unresolved"
        else:
            _require(
                claim.assertion_kind == "finding"
                and expected.round == finding.round
                and expected.reviewers == finding.reviewers
                and d.Evidence(finding.anchor, "anchor") in claim.evidence
                and inv.approved.actor not in finding.reviewers,
                "stale-finding",
            )
            if finding.verified == "waived" and finding.waiver is not None:
                report.exceptions.add(finding.waiver)
            if finding.export_tree != inv.tree:
                reason = "stale-finding"
            elif finding.verified == "UNANCHORED":
                reason = "unanchored"
            elif claim.disposition == "pending":
                reason = "pending-finding"
            elif finding.status == "disputed" or claim.disposition == "disputed":
                reason = "disputed"
            elif (
                finding.status == "declined"
                and reviews[pin].declined_by != inv.request.lead
            ):
                reason = "decline-authority"
            elif not supported or claim.disposition != "accepted":
                reason = cast(OpenReason, "open-" + finding.severity.lower())
            blocker = finding.severity in inv.blocking_severities
        if reason:
            report.add(
                item,
                reason,
                blocker=blocker,
                owner=claim.next_owner,
                marker="release-blocker" if blocker else None,
            )


def _suites(
    report: _Report,
    snapshot: Snapshot,
    verifier: coverage.CoverageVerifier | None,
    timer: clock.Clock,
) -> None:
    req = report.inventory.request
    _require(type(snapshot.suites) is tuple, "unproven")
    received: dict[coverage.CoverageBinding, coverage.CoverageOutcome] = {}
    for row in snapshot.suites:
        _require(
            type(row) is tuple
            and len(row) == 2
            and type(row[0]) is coverage.CoverageBinding
            and type(row[1]) is coverage.CoverageOutcome,
            "unproven",
        )
        binding, outcome = row
        _validate(binding)
        _require(binding not in received, "binding-mismatch")
        received[binding] = outcome
    for suite in report.inventory.suites:
        binding = suite.binding
        _require(
            (binding.scope, binding.run, binding.environment, binding.release_id)
            == (req.scope, req.run, req.environment, req.release_id),
            "binding-mismatch",
        )
        if binding not in received:
            raise _Refusal("unproven")
        checked = coverage.verify_coverage(
            binding, received.pop(binding), verifier=verifier, clock=timer
        )
        report.coverage_results.append((binding, checked))
    _require(not received, "binding-mismatch")


def _checks(report: _Report, now: Stamp) -> None:
    # An unqualified case ID cannot receive one assignment on behalf of
    # multiple invocations. Retain all attempts under their full bindings.
    for suite, (binding, outcome) in zip(
        report.inventory.suites, report.coverage_results, strict=True
    ):
        report.issues.update(outcome.issues)
        passed: set[str] = set()
        failed: dict[str, Failure] = {}
        skipped: set[str] = set()
        for attempt in outcome.attempts:
            case = attempt.case_id
            if attempt.outcome in ("failed", "error", "xpass"):
                failed[case] = attempt.outcome
                report.issues.add(attempt.outcome)
            elif attempt.outcome == "skipped":
                skipped.add(case)
            elif attempt.outcome == "passed":
                passed.add(case)
            if attempt.number > 1:
                report.issues.add("retried")
        complete = outcome.status == "complete"
        expired = (
            {w.case_id for w in outcome.waivers if w.expires <= now}
            if complete
            else set[str]()
        )
        if expired:
            report.issues.add("expired-waiver")
        unexcused = (skipped - outcome.waived if complete else skipped) | expired
        if unexcused:
            for case in sorted(unexcused):
                report.add(case, "skip", blocker=suite.required_gate)
        if complete:
            report.eligible.update(outcome.expected)
        if complete and (outcome.started_at is None or outcome.started_at > now):
            report.add(binding.invocation, "invalid-start", blocker=suite.required_gate)
        if not complete or outcome.verdict != "allow":
            if complete and failed and outcome.reason in ("failed", "error", "xpass"):
                for case, failure in sorted(failed.items()):
                    report.add(case, failure, blocker=suite.required_gate)
            else:
                refusal = outcome.reason or "unproven"
                report.refusal(binding.invocation, refusal, blocker=suite.required_gate)
                for case in sorted(failed):
                    report.refusal(case, refusal, blocker=suite.required_gate)
            continue
        report.exceptions.update(outcome.xfailed | (outcome.waived - expired))
        for case in sorted(_unique(suite.required_pass, "missing-pass") - passed):
            report.add(case, "missing-pass", blocker=suite.required_gate)


def _finish(report: _Report, data: Capture, now: Stamp) -> LeftoversResult:
    inv = report.inventory
    req = inv.request
    accepted: dict[str, Assignment] = {}
    invalid = False
    for row in data.assignments:
        if (
            report.eligible[row.item] != 1
            or row.item in report.preserved
            or row.item in accepted
            or row.owner is None
            or row.owner == inv.approved.actor
            or row.approval != "policy"
            or not row.accepted
            or not row.action
            or row.release_id != req.release_id
            or row.expires <= now
        ):
            invalid = True
            continue
        accepted[row.item] = row
    for issue in report.open:
        if (
            issue.owner
            and issue.item in accepted
            and accepted[issue.item].owner != issue.owner
        ):
            invalid = True
    if invalid:
        accepted.clear()
        report.add(data.generation, "invalid-assignment")
    escalated = frozenset(issue.item for issue in report.open if issue.blocker)
    clean = not report.open and not report.kept
    release_cleared = req.purpose == "release" and clean
    verdict: Literal["allow", "hold", "report"] = "allow"
    reason = None
    if req.purpose == "partial":
        # The authenticated report lists every open item without clearing it.
        verdict = "report"
    elif invalid:
        verdict, reason = "hold", "invalid-assignment"
    elif req.purpose == "disposition":
        # Escalation adds a release obligation. It cannot repair evidence.
        if report.integrity_failure:
            verdict, reason = "hold", report.integrity_failure
        else:
            if escalated:
                verdict = "report"
            for issue in report.open:
                if not issue.blocker and issue.item not in accepted:
                    verdict, reason = "hold", issue.reason
                    break
    elif not clean:
        verdict = "hold"
        if report.open:
            first = report.open[0]
            reason = first.marker or first.reason
        else:
            reason = "owned-process"
    return LeftoversResult(
        verdict,
        reason,
        clean,
        release_cleared,
        req,
        inv.generation,
        tuple(report.open),
        frozenset(report.issues),
        escalated,
        tuple(accepted.values()),
        frozenset(report.preserved),
        frozenset(report.exceptions),
        tuple(report.kept),
        tuple(report.coverage_results),
    )


def check_leftovers(
    store: d.DecisionStore,
    request: Request,
    snapshot: Snapshot,
    *,
    verifier: Verifier | None,
    coverage_verifier: coverage.CoverageVerifier | None,
) -> LeftoversResult:
    """Verify once, read distinct pins once, then reconcile in memory."""
    try:
        if type(store) is not d.DecisionStore:
            raise _Refusal("unbound")
        if verifier is None:
            raise _Refusal("authority")
        if (
            type(store.rules) is not leak.Ruleset
            or not store.rules.has_denylist
            or store.rules.classes != leak.STRICT
        ):
            raise _Refusal("decision_policy_missing")
        inv, routes, claims = _authenticate(store, request, snapshot, verifier)
        data = snapshot.capture
        _inventory(inv, data, claims)
        report = _Report(inv)
        _suites(report, snapshot, coverage_verifier, store.clock)
        views = _views(store, inv, routes, claims)
        now = clock.utc_stamp(clock.read_ns(clock=store.clock))
        _require(inv.observed_at <= now < inv.expires, "stale-inventory")
        _require(
            all(
                v.record.expires > now
                for v in views.values()
                if isinstance(v.record, d.Scope)
            ),
            "revoked",
        )
        _work(report, data)
        _processes(report, data, now)
        _decisions(report, data, views)
        _checks(report, now)
        result = _finish(report, data, now)
        if not leak.scan_text(store.rules, repr(result)).ok:
            raise _Refusal("decision_unsafe")
        return result
    except _Refusal as exc:
        return LeftoversResult("hold", exc.reason, False, False, remedy=exc.remedy)
    except HarnessError as exc:
        return LeftoversResult("hold", exc.code, False, False)
    except Exception:
        return LeftoversResult("hold", "unavailable", False, False)
