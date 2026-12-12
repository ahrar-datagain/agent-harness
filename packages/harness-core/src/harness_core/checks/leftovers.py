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
# Assignments can carry quality issues through release. Unfinished changes
# may only be handed over. A live worker needs an exit or an approved keep.
ReleaseWork = Literal[
    "open-low",
    "open-medium",
    "open-high",
    "open-critical",
    "outstanding-check",
    "missing-pass",
    "dead-reference",
    Failure,
]
HandoffWork = Literal[
    ReleaseWork,
    "unresolved",
    "owned-change",
    "generated",
    "unpushed",
    "second-unpushed",
]
WorkReason = Literal[HandoffWork, "owned-process"]
_ASSIGNABLE = {
    "disposition": frozenset(get_args(HandoffWork)),
    "release": frozenset(get_args(ReleaseWork)),
}
OpenReason = Literal[
    WorkReason,
    "stale-finding",
    "unanchored",
    "pending-finding",
    "disputed",
    "decline-authority",
    "unknown-owner",
    "unknown-baseline",
    "unknown-commit",
    "unknown-upstream",
    "unknown-process",
    "unknown-paths",
    "missing-repository",
    "ownership-conflict",
    "invalid-keep",
    "expired-keep",
    "skip",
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
    pid: Positive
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
    hold_kind: Literal["integrity", "work"] | None = None


class _Refusal(Exception):
    def __init__(
        self,
        reason: str,
        remedy: str | None = None,
        *,
        escalated: frozenset[str] = frozenset(),
    ) -> None:
        self.escalated = escalated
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
    integrity_failure: OpenItem | None = None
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
            self.integrity_failure = issue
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


def _required_checks(inv: Inventory, data: Capture) -> None:
    present = _unique(tuple(row.item for row in data.checks), "outstanding-check")
    missing = _unique(inv.required_checks, "outstanding-check") - present
    if missing:
        raise _Refusal("outstanding-check", escalated=frozenset(missing))


def _scope_baseline(inv: Inventory, data: Capture) -> None:
    req = inv.request
    _require(data.generation == inv.generation, "stale-inventory")
    _require(
        data.baseline == inv.baseline
        and (inv.baseline.scope, inv.baseline.slot, inv.baseline.run)
        == (req.scope, req.slot, req.run),
        "unknown-baseline",
    )
    _require(data.routes_complete, "unknown-scope")


def _repositories(inv: Inventory, data: Capture, claims: assignment.Claims) -> None:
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


def _decision_inventory(inv: Inventory, data: Capture) -> None:
    decisions = _unique(tuple(row.pin for row in inv.decisions), "unbound")
    reviews = {row.pin for row in inv.decisions if row.round is not None}
    _require(_unique(data.decisions, "unbound") == decisions, "unbound")
    _require(
        data.findings_complete
        and _unique(tuple(r.pin for r in data.findings), "unknown-findings") == reviews,
        "unknown-findings",
    )


def _inventory(inv: Inventory, data: Capture, claims: assignment.Claims) -> None:
    _scope_baseline(inv, data)
    _repositories(inv, data, claims)
    _decision_inventory(inv, data)
    _required_checks(inv, data)
    # Positive proof is mandatory even for a count of zero. The authenticated
    # member evidence prevents replacement of one entry by a different one.
    counts = {
        "repositories": len(data.repositories),
        "paths": len(data.paths),
        "generated": len(data.generated),
        "references": len(data.dead_references),
        "commits": sum(len(r.commits) for r in data.repositories),
        "processes": len(data.processes),
        "keeps": len(data.keeps),
        "decisions": len(data.decisions),
        "findings": len(data.findings),
        "checks": len(data.checks) + len(inv.suites),
    }
    _proofs(inv.proofs, data.proofs, counts)


def _proofs(
    expected: tuple[Proof, ...], actual: tuple[Proof, ...], counts: dict[str, int]
) -> None:
    categories = set(get_args(Category))
    for batch in (expected, actual):
        _require(
            _unique(tuple(p.category for p in batch), "unproven-category") == categories
            and all(counts[p.category] == p.count for p in batch),
            "unproven-category",
        )
    _require(set(actual) == set(expected), "unproven-category")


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


def _baseline(report: _Report, repo: Repository, policy: RepositoryPolicy) -> None:
    if repo.baseline != policy.baseline:
        report.add(repo.repository, "unknown-baseline")


def _path_inventory(report: _Report, repo: Repository) -> None:
    if not repo.paths_complete or not repo.ignored_complete:
        report.add(repo.repository, "unknown-paths")


def _head(
    report: _Report,
    repo: Repository,
    policy: RepositoryPolicy,
    commits: dict[str, Commit],
) -> None:
    if repo.head is None or (repo.head != policy.baseline and repo.head not in commits):
        report.add(repo.repository, "unknown-commit")


def _tracking(report: _Report, repo: Repository) -> None:
    if not repo.tracking_current:
        report.issues.add("stale-tracking")


def _upstream(
    report: _Report, repo: Repository, policy: RepositoryPolicy, release: bool
) -> set[str] | None:
    public = _unique(repo.contains or (), "unknown-upstream")
    known = (
        policy.remote_ref is not None
        and repo.remote_current
        and repo.verified_ref == policy.remote_ref
        and repo.contains is not None
    )
    if (
        release
        and policy.publication == "required"
        and (not known or policy.baseline not in public)
    ):
        report.add(repo.repository, "unknown-upstream", blocker=True)
    return public if known else None


def _publication_policy(
    report: _Report, policy: RepositoryPolicy, release: bool
) -> None:
    if release and policy.publication is None:
        report.add(policy.repository, "unknown-upstream", blocker=True)


def _publication(
    report: _Report,
    policy: RepositoryPolicy,
    c: Commit,
    public: set[str] | None,
    release: bool,
    ancestors: list[str],
) -> None:
    owned = report.owned(c.item, c.owner)
    if owned:
        report.eligible[c.item] += 1
    relevant = owned or (release and c.owner.relation == "prior")
    if relevant and policy.publication != "local-only":
        if public is None or policy.publication is None:
            report.add(
                c.item, "unknown-upstream", blocker=policy.publication == "required"
            )
        elif c.oid not in public:
            reason = "unpushed" if policy.source == "assignment" else "second-unpushed"
            report.add(c.item, reason, blocker=True)
            ancestors.extend(c.parents)


def _ancestry(
    report: _Report,
    repo: Repository,
    commits: dict[str, Commit],
    public: set[str],
    ancestors: list[str],
) -> None:
    # A shared parent and a back edge are different. Walk only unpublished
    # ancestry and retain a separate set for the active path.
    pending = [(oid, False) for oid in ancestors]
    done: set[str] = set()
    active: set[str] = set()
    while pending:
        oid, leaving = pending.pop()
        if leaving:
            active.remove(oid)
            done.add(oid)
        elif oid not in public and oid not in done:
            parent = commits.get(oid)
            if parent is None or oid in active:
                report.add(repo.repository, "unknown-commit")
            else:
                if parent.item in report.preserved:
                    report.issues.add("unpublished-ancestor")
                active.add(oid)
                pending.append((oid, True))
                pending.extend((key, False) for key in parent.parents)


def _repository(
    report: _Report, repo: Repository, policy: RepositoryPolicy
) -> tuple[dict[str, Commit], set[str] | None]:
    commits = {c.oid: c for c in repo.commits}
    _require(len(commits) == len(repo.commits), "unknown-commit")
    release = report.inventory.request.purpose == "release"
    _baseline(report, repo, policy)
    _path_inventory(report, repo)
    _head(report, repo, policy, commits)
    _tracking(report, repo)
    public = _upstream(report, repo, policy, release)
    _publication_policy(report, policy, release)
    return commits, public


def _commits(
    report: _Report,
    repo: Repository,
    policy: RepositoryPolicy,
    commits: dict[str, Commit],
    public: set[str] | None,
) -> None:
    release = report.inventory.request.purpose == "release"
    ancestors: list[str] = []
    for c in repo.commits:
        _publication(report, policy, c, public, release, ancestors)
    _ancestry(report, repo, commits, public or set(), ancestors)


def _path_states(path: Change) -> bool:
    return path.baseline is not None and path.current is not None


def _partner(path: Change) -> bool:
    if path.renamed:
        return path.other_side is not None and path.other_side != path.item
    return path.other_side is None


def _prior_path(report: _Report, path: Change, proved: bool, changed: bool) -> None:
    if path.owner.relation == "prior":
        if changed:
            report.add(path.item, "ownership-conflict")
        if proved and not changed:
            report.preserved.add(path.item)


def _writer_path(report: _Report, path: Change, owned: bool, changed: bool) -> None:
    if owned:
        report.eligible[path.item] += 1
        if changed:
            report.add(path.item, "generated" if path.generated else "owned-change")


def _path(report: _Report, path: Change, listed: bool) -> None:
    # Prior attribution cannot establish preservation until identity and
    # both states are proved. A named parallel edit needs no such comparison.
    prior = path.owner.relation == "prior"
    owned = not prior and report.owned(path.item, path.owner)
    in_scope = owned or prior
    known = _path_states(path)
    paired = _partner(path)
    if in_scope and not listed:
        report.add(path.item, "missing-repository")
    if in_scope and ((listed and not known) or not paired):
        report.add(path.item, "unknown-paths")
    changed = path.renamed or (listed and known and path.baseline != path.current)
    _prior_path(report, path, listed and known and paired, changed)
    _writer_path(report, path, owned, changed)


def _generated(report: _Report, items: tuple[str, ...]) -> None:
    _unique(items, "generated")
    for item in items:
        report.eligible[item] += 1
        report.add(item, "generated")


def _references(report: _Report, items: tuple[str, ...]) -> None:
    _unique(items, "dead-reference")
    for item in items:
        report.eligible[item] += 1
        report.add(item, "dead-reference")


def _check(report: _Report, check: Check, required: set[str]) -> None:
    report.eligible[check.item] += 1
    if check.state != "passed":
        report.add(check.item, "outstanding-check", blocker=check.item in required)


def _work(report: _Report, data: Capture) -> None:
    policies = {r.repository: r for r in report.inventory.repositories}
    _unique(
        tuple(c.item for r in data.repositories for c in r.commits), "unknown-commit"
    )
    # A repository gap takes precedence over a commit in any repository.
    readings = [
        _repository(report, repo, policies[repo.repository])
        for repo in data.repositories
    ]
    for repo, (commits, public) in zip(data.repositories, readings, strict=True):
        _commits(report, repo, policies[repo.repository], commits, public)
    _unique(tuple(p.item for p in data.paths), "unknown-paths")
    for path in data.paths:
        _path(report, path, path.repository in policies)
    _generated(report, data.generated)
    _references(report, data.dead_references)
    required = set(report.inventory.required_checks)
    for check in data.checks:
        _check(report, check, required)


type _Live = dict[tuple[str | None, int | None], set[Instance]]


def _instances(
    report: _Report, data: Capture
) -> tuple[list[Process], set[Instance], set[Instance]]:
    _require(data.lifecycle_complete, "unknown-process")
    _require(data.keeps_valid, "invalid-keep")
    _unique(tuple(p.item for p in data.processes), "unknown-process")
    owned: list[Process] = []
    preserved: set[Instance] = set()
    for process in data.processes:
        if report.owned(process.item, process.owner):
            owned.append(process)
        elif process.item in report.preserved:
            preserved.add(process.instance)
    instances = _unique(tuple(p.instance for p in owned), "unknown-process")
    _require(instances.isdisjoint(preserved), "ownership-conflict")
    return owned, instances, preserved


def _keep_index(
    writer: str,
    rows: tuple[Keep, ...],
    instances: set[Instance],
    preserved: set[Instance],
) -> tuple[dict[Instance, Keep], list[Keep]]:
    keeps: dict[Instance, Keep] = {}
    orphaned: list[Keep] = []
    for keep in rows:
        if keep.instance in instances:
            _require(keep.instance not in keeps, "invalid-keep")
            keeps[keep.instance] = keep
        elif keep.instance not in preserved and keep.owner in (None, writer):
            orphaned.append(keep)
    return keeps, orphaned


def _live_index(
    rows: tuple[LiveCapture, ...], preserved: set[Instance]
) -> tuple[_Live, set[Instance]]:
    captures: _Live = {}
    observed: set[Instance] = set()
    for capture in rows:
        key = capture.namespace, capture.boot
        _require(
            capture.complete and None not in key and key not in captures,
            "unknown-process",
        )
        relevant = tuple(i for i in capture.live if i not in preserved)
        captures[key] = _unique(relevant, "unknown-process")
        _require(
            all(
                (i.namespace, i.boot) == key and i.start_ticks is not None
                for i in relevant
            ),
            "unknown-process",
        )
        observed.update(relevant)
    return captures, observed


def _identity(report: _Report, p: Process) -> bool:
    ident = p.instance
    missing = None in (ident.namespace, ident.boot, ident.start_ticks)
    if missing:
        report.add(p.item, "unknown-process")
    return not missing


def _attribution(report: _Report, p: Process) -> bool:
    if p.scope_conflict:
        report.add(p.item, "ownership-conflict")
    if not (p.session or p.call):
        report.add(p.item, "unknown-owner")
    return not p.scope_conflict and bool(p.session or p.call)


def _consistent(p: Process, seen: bool | None) -> bool:
    return (seen is None or seen == p.live) and not (p.live and p.terminal is not None)


def _finished(p: Process, seen: bool | None) -> bool:
    terminal = p.terminal == p.instance
    natural = p.terminal is None and p.event is None and seen is False
    return p.live or terminal or natural


def _running(report: _Report, p: Process, keep: Keep | None) -> None:
    if p.live and keep is None:
        report.add(p.item, "invalid-keep" if p.event == "kept" else "owned-process")


def _authorized_keep(p: Process, keep: Keep) -> bool:
    return (
        p.live
        and p.terminal is None
        and p.event not in ("refused", "error")
        and keep.approval == "policy"
        and keep.owner == p.owner.actor
        and keep.reason is not None
        and keep.durable_location is not None
        and keep.expires is not None
    )


def _expired(keep: Keep, now: Stamp) -> bool:
    return keep.expires is not None and keep.expires <= now


def _keep(report: _Report, p: Process, keep: Keep, now: Stamp, verified: bool) -> None:
    valid = _authorized_keep(p, keep)
    expired = _expired(keep, now)
    if not valid:
        report.add(p.item if p.live else keep.selector, "invalid-keep")
    if expired:
        report.add(p.item, "expired-keep")
    if valid and not expired and verified:
        report.kept.append(keep)
        report.exceptions.add("keep")


def _worker(report: _Report, p: Process, seen: bool | None, keep: Keep | None) -> bool:
    known = _identity(report, p)
    attributed = _attribution(report, p)
    consistent = _consistent(p, seen)
    finished = _finished(p, seen)
    if not consistent or not finished:
        report.add(p.item, "unknown-process")
    if known and attributed:
        report.eligible[p.item] += 1
    _running(report, p, keep)
    return known and attributed and consistent and finished


def _keeps(
    report: _Report,
    orphaned: list[Keep],
    matched: list[tuple[Process, Keep, bool]],
    now: Stamp,
) -> None:
    for keep in orphaned:
        report.add(keep.selector, "invalid-keep")
        if _expired(keep, now):
            report.add(keep.selector, "expired-keep")
    for p, keep, verified in matched:
        _keep(report, p, keep, now, verified)


def _processes(report: _Report, data: Capture, now: Stamp) -> None:
    owned, instances, preserved = _instances(report, data)
    keeps, orphaned = _keep_index(
        report.inventory.approved.actor, data.keeps, instances, preserved
    )
    matched: list[tuple[Process, Keep, bool]] = []
    captures, observed = _live_index(data.live, preserved)
    for p in owned:
        ident = p.instance
        live = captures.get((ident.namespace, ident.boot))
        seen = ident in live if live is not None else None
        observed.discard(ident)
        keep = keeps.get(ident)
        verified = _worker(report, p, seen, keep)
        if keep is not None:
            matched.append((p, keep, verified))
    _keeps(report, orphaned, matched, now)
    if observed:
        report.add(data.generation, "unknown-owner")


def _claim(inv: Inventory, expected: Decision, view: d.View) -> d.Claim:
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
    return claim


def _review_scope(
    inv: Inventory, expected: Decision, claim: d.Claim, finding: d.Finding
) -> None:
    _require(
        claim.assertion_kind == "finding"
        and expected.round == finding.round
        and expected.reviewers == finding.reviewers
        and d.Evidence(finding.anchor, "anchor") in claim.evidence
        and inv.approved.actor not in finding.reviewers,
        "stale-finding",
    )


def _anchor(report: _Report, finding: d.Finding) -> bool:
    if finding.verified == "waived" and finding.waiver is not None:
        report.exceptions.add(finding.waiver)
    return finding.verified != "UNANCHORED"


def _open_finding(claim: d.Claim, finding: d.Finding, supported: bool) -> bool:
    # A pending or disputed decision alone is uncertainty. An independently
    # open finding still needs its own owner even when the evidence is stale.
    return finding.status == "open" or (
        finding.status != "disputed"
        and claim.disposition not in ("pending", "disputed")
        and (not supported or claim.disposition != "accepted")
    )


def _finding_status(claim: d.Claim, finding: d.Finding) -> tuple[bool, bool]:
    return (
        claim.disposition == "pending",
        finding.status == "disputed" or claim.disposition == "disputed",
    )


def _decline_authorized(finding: d.Finding, review: Review, lead: str) -> bool:
    return finding.status != "declined" or review.declined_by == lead


def _finding(
    report: _Report,
    item: str,
    claim: d.Claim,
    finding: d.Finding,
    review: Review,
    supported: bool,
) -> None:
    inv = report.inventory
    blocker = finding.severity in inv.blocking_severities

    def add(reason: OpenReason) -> None:
        report.add(
            item,
            reason,
            blocker=blocker,
            owner=claim.next_owner,
            marker="release-blocker" if blocker else None,
        )

    if finding.export_tree != inv.tree:
        add("stale-finding")
    if not _anchor(report, finding):
        add("unanchored")
    pending, disputed = _finding_status(claim, finding)
    if pending:
        add("pending-finding")
    if disputed:
        add("disputed")
    if not _decline_authorized(finding, review, inv.request.lead):
        add("decline-authority")
    if _open_finding(claim, finding, supported):
        add(cast(OpenReason, "open-" + finding.severity.lower()))


def _decisions(
    report: _Report, data: Capture, views: dict[d.VersionRef, d.View]
) -> None:
    inv = report.inventory
    reviews = {r.pin: r for r in data.findings}
    for expected in inv.decisions:
        pin = expected.pin
        view = views[pin]
        claim = _claim(inv, expected, view)
        item = pin.ref.record_id
        report.eligible[item] += 1
        supported = intake.claim_supports(view)
        if claim.finding is None:
            _require(
                expected.round is None and claim.assertion_kind != "finding",
                "unknown-findings",
            )
            if not supported or claim.disposition != "accepted":
                report.add(item, "unresolved", owner=claim.next_owner)
        else:
            _review_scope(inv, expected, claim, claim.finding)
            _finding(report, item, claim, claim.finding, reviews[pin], supported)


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


def _attempts(
    report: _Report, outcome: coverage.CoverageOutcome
) -> tuple[set[str], set[tuple[str, Failure]], set[str]]:
    report.issues.update(outcome.issues)
    passed: set[str] = set()
    failed: set[tuple[str, Failure]] = set()
    skipped: set[str] = set()
    for attempt in outcome.attempts:
        if attempt.outcome in ("failed", "error", "xpass"):
            failed.add((attempt.case_id, attempt.outcome))
            report.issues.add(attempt.outcome)
        if attempt.outcome == "skipped":
            skipped.add(attempt.case_id)
        if attempt.outcome == "passed":
            passed.add(attempt.case_id)
        if attempt.number > 1:
            report.issues.add("retried")
    return passed, failed, skipped


def _suite_refusal(
    report: _Report,
    suite: Suite,
    outcome: coverage.CoverageOutcome,
    failed: set[tuple[str, Failure]],
    skipped: set[str],
) -> None:
    if outcome.status != "complete":
        reason = outcome.reason or "unproven"
        # Skipped cases account for mixed-skip. Other failures still need
        # their own names, without granting proof from an incomplete suite.
        if reason == "mixed-skip" and skipped:
            report.issues.add(reason)
            for case, failure in sorted(failed):
                report.refusal(case, failure, blocker=suite.required_gate)
        else:
            report.refusal(
                suite.binding.invocation, reason, blocker=suite.required_gate
            )
            for case in sorted({case for case, _ in failed}):
                report.refusal(case, reason, blocker=suite.required_gate)


def _suite_history(
    report: _Report, suite: Suite, outcome: coverage.CoverageOutcome, now: Stamp
) -> None:
    if outcome.status == "complete":
        if outcome.started_at is None or outcome.started_at > now:
            report.add(
                suite.binding.invocation, "invalid-start", blocker=suite.required_gate
            )
        if outcome.reason == "retry-hidden":
            report.refusal(
                suite.binding.invocation, "retry-hidden", blocker=suite.required_gate
            )


def _case_failures(
    report: _Report,
    suite: Suite,
    outcome: coverage.CoverageOutcome,
    failed: set[tuple[str, Failure]],
) -> None:
    if outcome.status == "complete":
        for case, failure in sorted(failed):
            report.add(case, failure, blocker=suite.required_gate)


def _skips(
    report: _Report,
    suite: Suite,
    outcome: coverage.CoverageOutcome,
    skipped: set[str],
    expired: set[str],
) -> None:
    unexcused = skipped
    if outcome.status == "complete":
        for case in sorted(expired):
            report.refusal(case, "expired-waiver", blocker=suite.required_gate)
        unexcused = (skipped - outcome.waived) | expired
    for case in sorted(unexcused):
        report.add(case, "skip", blocker=suite.required_gate)


def _exceptions(
    report: _Report, outcome: coverage.CoverageOutcome, expired: set[str]
) -> None:
    if outcome.status == "complete":
        report.exceptions.update(outcome.xfailed | (outcome.waived - expired))


def _required_passes(
    report: _Report, suite: Suite, outcome: coverage.CoverageOutcome, passed: set[str]
) -> None:
    required = set(suite.required_pass)
    if len(required) != len(suite.required_pass):
        # A duplicate in the policy concerns the invocation. No assignment
        # of an individual case can authenticate that policy.
        report.refusal(
            suite.binding.invocation, "missing-pass", blocker=suite.required_gate
        )
    if outcome.status == "complete":
        for case in sorted(required - passed):
            report.add(case, "missing-pass", blocker=suite.required_gate)


def _suite(
    report: _Report, suite: Suite, outcome: coverage.CoverageOutcome, now: Stamp
) -> None:
    passed, failed, skipped = _attempts(report, outcome)
    expired = {w.case_id for w in outcome.waivers if w.expires <= now}
    if outcome.status == "complete":
        report.eligible.update(outcome.expected)
    _suite_refusal(report, suite, outcome, failed, skipped)
    _suite_history(report, suite, outcome, now)
    _case_failures(report, suite, outcome, failed)
    _skips(report, suite, outcome, skipped, expired)
    _exceptions(report, outcome, expired)
    _required_passes(report, suite, outcome, passed)


def _checks(report: _Report, now: Stamp) -> None:
    for suite, (_, outcome) in zip(
        report.inventory.suites, report.coverage_results, strict=True
    ):
        _suite(report, suite, outcome, now)


def _unambiguous(report: _Report, row: Assignment, counts: Counter[str]) -> bool:
    return (
        report.eligible[row.item] == 1
        and row.item not in report.preserved
        and counts[row.item] == 1
    )


def _authorized(inv: Inventory, row: Assignment, now: Stamp) -> bool:
    return (
        row.owner is not None
        and row.owner != inv.approved.actor
        and row.approval == "policy"
        and row.accepted
        and bool(row.action)
        and row.release_id == inv.request.release_id
        and row.expires > now
    )


def _assignments(report: _Report, data: Capture, now: Stamp) -> dict[str, Assignment]:
    accepted: dict[str, Assignment] = {}
    counts = Counter(row.item for row in data.assignments)
    for row in data.assignments:
        distinct = _unambiguous(report, row, counts)
        authorized = _authorized(report.inventory, row, now)
        if distinct and authorized:
            accepted[row.item] = row
    for issue in report.open:
        if (
            issue.owner
            and issue.item in accepted
            and accepted[issue.item].owner != issue.owner
        ):
            del accepted[issue.item]
    for item in counts:
        if item not in accepted:
            report.add(item, "invalid-assignment")
    return accepted


def _finish(report: _Report, data: Capture, now: Stamp) -> LeftoversResult:
    inv = report.inventory
    req = inv.request
    accepted = _assignments(report, data, now)
    escalated = frozenset(issue.item for issue in report.open if issue.blocker)
    clean = not report.open and not report.kept
    # All obligations have been collected. Select a primary explanation
    # without removing secondary reasons, assignments or escalation.
    hold = report.integrity_failure
    if hold is None:
        hold = next(
            (
                issue
                for issue in report.open
                if issue.item not in accepted
                and (req.purpose != "disposition" or not issue.blocker)
            ),
            None,
        )
    if hold is None and req.purpose in _ASSIGNABLE:
        permitted = _ASSIGNABLE[req.purpose]
        hold = next(
            (
                issue
                for issue in report.open
                if (issue.blocker and req.purpose == "release")
                or (not issue.blocker and issue.reason not in permitted)
            ),
            None,
        )
    if hold is None and req.purpose == "clean" and report.open:
        hold = report.open[0]
    verdict: Literal["allow", "hold", "report"] = "allow"
    kind: Literal["work", "integrity"] | None = None
    reason = None
    if req.purpose == "partial":
        verdict = "report"
    elif hold or (req.purpose == "clean" and report.kept):
        verdict = "hold"
        kind = "integrity" if report.integrity_failure else "work"
        reason = "owned-process" if hold is None else hold.reason
        if hold and hold.marker and req.purpose != "disposition":
            reason = hold.marker
    elif req.purpose == "disposition" and escalated:
        verdict = "report"
    return LeftoversResult(
        verdict,
        reason,
        clean,
        req.purpose == "release" and verdict == "allow",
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
        hold_kind=kind,
    )


def _lifetime(inv: Inventory, views: dict[d.VersionRef, d.View], now: Stamp) -> None:
    _require(inv.observed_at <= now < inv.expires, "stale-inventory")
    _require(
        all(
            v.record.expires > now
            for v in views.values()
            if isinstance(v.record, d.Scope)
        ),
        "revoked",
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
        try:
            _inventory(inv, data, claims)
        except _Refusal as exc:
            # Even an authenticated omission can name a sensitive item.
            if (
                exc.escalated
                and not leak.scan_text(store.rules, repr(exc.escalated)).ok
            ):
                raise _Refusal("decision_unsafe") from None
            raise
        report = _Report(inv)
        _suites(report, snapshot, coverage_verifier, store.clock)
        views = _views(store, inv, routes, claims)
        now = clock.utc_stamp(clock.read_ns(clock=store.clock))
        _lifetime(inv, views, now)
        _work(report, data)
        _processes(report, data, now)
        _decisions(report, data, views)
        _checks(report, now)
        result = _finish(report, data, now)
        if not leak.scan_text(store.rules, repr(result)).ok:
            raise _Refusal("decision_unsafe")
        return result
    except _Refusal as exc:
        return LeftoversResult(
            "hold",
            exc.reason,
            False,
            False,
            remedy=exc.remedy,
            escalated=exc.escalated,
            hold_kind="integrity",
        )
    except HarnessError as exc:
        return LeftoversResult("hold", exc.code, False, False, hold_kind="integrity")
    except Exception:
        return LeftoversResult(
            "hold", "unavailable", False, False, hold_kind="integrity"
        )
