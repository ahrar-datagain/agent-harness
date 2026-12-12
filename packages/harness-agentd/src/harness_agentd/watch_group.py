"""Event-driven read-only premise challenges. No live reader or transport.

The trusted receiver resolves identities, grants, an approved neutral packet
and the attributed workspace changes. A watch receipt describes coverage
only. A dependent operation must independently pass the premise check.
"""

import hashlib
import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from itertools import pairwise
from pathlib import Path
from typing import Literal, Protocol

from harness_core import clock, files, leak
from harness_core import decisions as d
from harness_core.checks import assignment, premise, scope, watch
from harness_core.decisions.model import Count, Digest, Fact, Positive, canonical
from harness_core.errors import HarnessError


def _digest(value: object) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def _require(ok: bool, reason: str) -> None:
    if not ok:
        raise HarnessError("watch_" + reason)


@dataclass(frozen=True, kw_only=True)
class WatchBudget(Fact):
    """Trusted per-group profile. The page ceiling bounds local replay work."""

    # Longest pilot span 155 × 2 headroom, rounded up to 16 pages of 20.
    # A two-page slice is resumable inside the same authorized interval.
    page_size: Positive = 20
    slice_pages: Positive = 2
    pages: Positive = 16
    # 29,836 UTF-16 units / 41 items / 4 ≈ 182 planning tokens each.
    # 20 × 182 + 456 framing for the packet, 4 × 182 + 40 for its reply.
    packet: Positive = 4096
    reply: Positive = 768

    def validate(self) -> None:
        _require(self.slice_pages <= 2 and self.page_size <= 20, "budget")


def measure(text: str) -> int:
    """Local planning units, distinct from provider token usage."""
    return (len(text.encode("utf-16-le")) + 7) // 8


@dataclass(frozen=True)
class Window(Fact):
    writer: Digest
    environment: Digest
    run: Digest
    after: Count
    through: Count
    tenant: Digest
    project: Digest
    group: Digest

    def validate(self) -> None:
        _require(self.after <= self.through, "window")


@dataclass(frozen=True)
class Item(Fact):
    position: Count
    identity: Digest
    revision: Positive
    source: Digest
    completed: bool
    local: bool
    visible: bool
    permitted: bool
    synthetic: bool
    relevant: bool
    kind: Literal["progress", "file", "outcome", "other"]
    summary: str = field(repr=False)


@dataclass(frozen=True)
class Page(Fact):
    window: Window
    items: tuple[Item, ...]
    next_position: Count
    has_more: bool
    tool_bytes: Count


class Activity(Protocol):
    @property
    def consuming(self) -> bool: ...
    def read(self, window: Window, *, limit: int) -> Page | None: ...


@dataclass(frozen=True)
class Pending(Fact):
    position: Count
    identity: Digest
    revision: Positive


@dataclass(frozen=True)
class Cursor(Fact):
    writer: Digest
    environment: Digest
    run: Digest
    position: Count
    pending: tuple[Pending, ...]

    @property
    def unresolved(self) -> tuple[int, ...]:
        return tuple(p.position for p in self.pending)


@dataclass(frozen=True)
class ActivityResult:
    cursor: Cursor
    facts: tuple[tuple[str, str], ...]
    pages: int
    tool_bytes: int
    gap: str | None
    capped: bool
    continuation: Window | None


def read_activity(
    source: Activity | None,
    window: Window,
    budget: WatchBudget,
    *,
    prior: Cursor | None = None,
    used: int = 0,
) -> ActivityResult:
    """Read only the outstanding interval. Never turn a truncated page into coverage."""
    current = window
    pages = tool_bytes = 0
    pending = {item.position: item for item in prior.pending} if prior else {}
    updates: dict[str, Item] = {}
    gap = None

    def finish(problem: str | None) -> ActivityResult:
        cursor = Cursor(
            window.writer,
            window.environment,
            window.run,
            current.after,
            tuple(pending[k] for k in sorted(pending)),
        )
        facts = tuple(
            (item.source, item.summary)
            for item in updates.values()
            if item.completed and item.relevant and item.summary
        )
        return ActivityResult(
            cursor,
            facts,
            pages,
            tool_bytes,
            problem,
            problem == "ceiling",
            current if current.after < current.through else None,
        )

    if prior and (prior.writer, prior.environment, prior.run, prior.position) != (
        window.writer,
        window.environment,
        window.run,
        window.after,
    ):
        return finish("cursor")
    if window.after == window.through:
        return finish("pending" if pending else None)
    if source is None or source.consuming is not False:
        return finish("unavailable")
    while current.after < current.through:
        if used + pages >= budget.pages:
            return finish("ceiling")
        for _ in range(min(budget.slice_pages, budget.pages - used - pages)):
            pages += 1
            try:
                page = source.read(current, limit=budget.page_size)
            except Exception:
                return finish("read")
            if page is None:
                return finish("missing")
            if type(page) is not Page or page.window != current:
                return finish("window")
            tool_bytes += page.tool_bytes
            if (
                len(page.items) > budget.page_size
                or not current.after < page.next_position <= current.through
                or page.has_more != (page.next_position < current.through)
                or any(item.position > page.next_position for item in page.items)
                or any(
                    left.position > right.position
                    or (
                        left.position == right.position
                        and left.identity != right.identity
                    )
                    for left, right in pairwise(page.items)
                )
            ):
                return finish("page")
            for item in page.items:
                if (
                    not item.local
                    or item.synthetic
                    or not item.visible
                    or not item.permitted
                    or item.kind == "other"
                ):
                    continue
                previous = updates.get(item.identity)
                if previous and item.revision <= previous.revision:
                    if item.revision == previous.revision and item != previous:
                        gap = "conflict"
                    continue
                waiting = pending.get(item.position)
                if item.position <= current.after and (
                    not waiting
                    or waiting.identity != item.identity
                    or item.revision <= waiting.revision
                ):
                    gap = "late"
                    continue
                if not item.completed:
                    pending[item.position] = Pending(
                        item.position, item.identity, item.revision
                    )
                else:
                    pending.pop(item.position, None)
                    if item.relevant and not item.summary:
                        gap = "unavailable"
                updates[item.identity] = item
            current = replace(current, after=page.next_position)
            if not page.has_more:
                return finish(gap or ("pending" if pending else None))
    return finish(gap)


@dataclass(frozen=True)
class FileChange:
    """Only paths reported changed by the receiver's complete scoped inventory.

    Before/after bytes are the attributed content or cleared owned hunks.
    None on one side represents a new or removed path.
    """

    path: str
    owner: str | None
    before: bytes | None = field(repr=False)
    after: bytes | None = field(repr=False)
    tracked: bool = True
    generated: bool = False


@dataclass(frozen=True)
class Delta(Fact):
    path: str
    owner: Digest
    before: Digest | None
    after: Digest | None
    tracked: bool
    generated: bool


def attributed_delta(
    owners: frozenset[str], changes: tuple[FileChange, ...]
) -> tuple[Delta, ...]:
    """Filter before hashing, including same-size, untracked and removed changes."""
    output: list[Delta] = []
    seen: set[tuple[str, str]] = set()
    for change in changes:
        if change.owner is None:
            raise HarnessError("watch_unattributed")
        if change.owner not in owners:
            continue
        watch.validate_path(change.path)
        key = change.path, change.owner
        _require(
            key not in seen and not (change.before is None and change.after is None),
            "unattributed",
        )
        seen.add(key)
        if change.before == change.after:
            continue
        output.append(
            Delta(
                change.path,
                change.owner,
                hashlib.sha256(change.before).hexdigest()
                if change.before is not None
                else None,
                hashlib.sha256(change.after).hexdigest()
                if change.after is not None
                else None,
                change.tracked,
                change.generated,
            )
        )
    return tuple(sorted(output, key=lambda item: (item.path, item.owner)))


def revision(baseline: str, delta: tuple[Delta, ...]) -> str:
    return _digest([baseline, [item.to_dict() for item in delta]])


@dataclass(frozen=True)
class Facts(Fact):
    """Neutral facts cleared for this boundary, including contrary observations."""

    proposition: str = field(repr=False)
    contrary: str = field(repr=False)
    observations: tuple[str, ...] = field(repr=False)
    gaps: tuple[str, ...] = field(repr=False)

    def validate(self) -> None:
        _require(
            all(
                s.strip() and s.isprintable()
                for s in (
                    self.proposition,
                    self.contrary,
                    *self.observations,
                    *self.gaps,
                )
            ),
            "facts",
        )

    @property
    def digest(self) -> str:
        return _digest(self.to_dict())


@dataclass(frozen=True)
class Subject:
    binding: premise.Binding
    question: watch.Challenge
    facts: Facts
    checkpoint: d.VersionRef | None


@dataclass(frozen=True)
class Snapshot:
    """One trusted, complete view from the receiver, including executed identity."""

    subjects: tuple[Subject, ...]
    baseline: Digest
    changes: tuple[FileChange, ...]
    execution: watch.Execution
    complete: bool
    initial: bool = False


@dataclass(frozen=True, kw_only=True)
class Batch:
    request: scope.ScopeRequest
    destinations: premise.Destinations
    subjects: tuple[Subject, ...]
    candidates: tuple[watch.Candidate, ...]
    current: watch.Execution | None
    windows: tuple[Window, ...] = ()
    decisive_activity: bool = False
    after_effect: bool = False
    advisory: bool = False
    budget: WatchBudget = WatchBudget()

    @property
    def group(self) -> str:
        return self.request.assignment.claims.group


@dataclass(frozen=True)
class Usage(Fact):
    cached: Count | None = None
    uncached: Count | None = None
    output: Count | None = None
    resets: Count | None = None
    reentries: Count | None = None
    waits_ns: Count | None = None
    retries: Count | None = None


@dataclass(frozen=True)
class Cost(Fact):
    pages: Count = 0
    capped: Count = 0
    tool_bytes: Count = 0
    sent: Count = 0
    wire_bytes: Count = 0
    input_estimate: Count = 0
    reply_estimate: Count = 0
    elapsed_ns: Count = 0
    usage: Usage = Usage()

    def warnings(self, budget: WatchBudget) -> tuple[str, ...]:
        return self._levels(budget, near=True)

    def overruns(self, budget: WatchBudget) -> tuple[str, ...]:
        return self._levels(budget, near=False)

    def _levels(self, budget: WatchBudget, *, near: bool) -> tuple[str, ...]:
        return tuple(
            key
            for key, n, limit in (
                ("pages", self.pages, budget.pages),
                ("input", self.input_estimate, budget.packet),
                (
                    "reply",
                    max(self.reply_estimate, self.usage.output or 0),
                    budget.reply,
                ),
            )
            if (n * 5 >= limit * 4 if near else n > limit)
        )


@dataclass(frozen=True)
class Reply:
    executed: watch.Execution
    answers: tuple[watch.Verdict, ...]
    usage: Usage = Usage()


class Transport(Protocol):
    @property
    def supports_cap(self) -> bool: ...
    def send(self, packet: bytes, *, key: str, output_cap: int | None) -> Reply: ...


@dataclass(frozen=True)
class Active(Fact):
    checkpoint: d.VersionRef
    premise: Digest
    writer: Digest
    evidence: Digest
    revision: Digest
    rechecked: bool
    finding: Digest | None


@dataclass(frozen=True)
class State(Fact):
    group: Digest
    slot: d.VersionRef
    release: Digest
    owner: Digest
    turn: Digest
    delta: Digest
    selection: watch.Selection
    active: tuple[Active, ...]
    cursors: tuple[Cursor, ...]
    cost: Cost
    last: Literal["claimed", "confirmed", "refuted", "unproven"]
    follow_up: Literal["reconcile", "lead", "observe"]
    packet: Digest
    gaps: tuple[str, ...]
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class Result:
    """Only the lead may consume the findings. No result grants an effect."""

    verdict: Literal["hold", "report", "allow"]
    reason: str | None = None
    selection: watch.Selection | None = None
    findings: tuple[watch.Verdict, ...] = ()
    cost: Cost = Cost()
    gaps: tuple[str, ...] = ()
    continuations: tuple[Window, ...] = ()
    head: d.VersionRef | None = None
    inspect_effect: bool = False

    @property
    def remedy(self) -> str | None:
        return next((v for k, v in d.GAP_REMEDIES.items() if k == self.reason), None)


def watch_directory(store: d.DecisionStore, group: str) -> Path:
    return store.paths.ensure_state_dir(
        store.paths.checkpoint_dir(
            _digest(["watch", store.tenant, store.project, group])
        )
    )


def _checked(store: d.DecisionStore, text: str) -> bytes:
    _require(
        store.rules.has_denylist
        and store.rules.classes == leak.STRICT
        and leak.scan_fields(store.rules, json.loads(text)).ok
        and leak.scan_text(store.rules, text).ok,
        "private",
    )
    return text.encode()


_HEAD = _digest("watch")


def _load(
    store: d.DecisionStore, group: str
) -> tuple[d.VersionRef | None, State | None]:
    head = store.read_family(group, "watch", "observation", _HEAD)
    if head.status == "missing" and not head.gaps:
        return None, None
    if (
        head.status != "current"
        or head.gaps
        or not head.version
        or not head.provenance
        or not isinstance(head.record, d.Observation)
        or head.record.subject != "watch"
    ):
        raise HarnessError("watch_" + (head.gaps[0] if head.gaps else "state"))
    ref = head.provenance.source_digest
    state = State.from_dict(files.read_state(watch_directory(store, group) / ref))
    _require(
        state.group == group
        and state.turn == head.version.ref.key.input_digest
        and state.release == head.record.release_id
        and (state.last == "claimed")
        == (head.record.outcome == d.ObservationStatus.UNMEASURED)
        and _digest(state.to_dict()) == ref,
        "state",
    )
    return head.version, state


def rebuild_watch_state(store: d.DecisionStore, group: str) -> State:
    """A missing projection is harmless. A missing referenced receipt is a gap."""
    folder = watch_directory(store, group)
    with files.exclusive_lock(folder / "projection.lock"):
        pin, state = _load(store, group)
        if pin is None or state is None:
            raise HarnessError("watch_missing")
        text = canonical({"version": pin.to_dict(), "state": state.to_dict()})
        wire = _checked(store, text)
        view = b"# Watch state\n\n" + wire + b"\n"
        _require(leak.scan_text(store.rules, view).ok, "private")
        _require(store.check_current(pin).status == "current", "stale")
        files.atomic_write(folder / "WATCH_STATE.md", view)
    return state


def _publish(
    store: d.DecisionStore,
    batch: Batch,
    state: State,
    prior: d.VersionRef | None,
    pins: tuple[d.VersionRef, ...],
    result: str | None,
) -> d.VersionRef:
    """Stage private immutable content, then perform one conditional head write."""
    request = batch.request
    run = state.selection.chosen
    parent = request.intake.scope
    if not run or not parent:
        raise HarnessError("watch_identity")
    encoded = canonical(state.to_dict())
    raw = _checked(store, encoded)
    ref = hashlib.sha256(raw).hexdigest()
    folder = watch_directory(store, state.group)
    if not files.atomic_write(folder / ref, raw, replace=False):
        _require(_digest(files.read_state(folder / ref)) == ref, "state")
    count = len(batch.subjects)
    revision_number = prior.revision if prior else 0
    key = replace(parent.ref.key, unit=state.group, input_digest=state.turn)
    obs = d.Observation(
        parent,
        "watch",
        state.release,
        run.runtime,
        run.venue,
        run.mode,
        "watcher",
        clock.utc_stamp(clock.read_ns(clock=store.clock)),
        d.ObservationStatus.OK if result else d.ObservationStatus.UNMEASURED,
        d.Coverage(count, count if result else 0, state.turn, result),
        () if result else ("unmeasured",),
    )
    origin = d.Provenance(
        "recorder", run.context, ref, run.identity.actor, "recorder", request.run
    )
    event = d.Event(
        d.RecordRef(key, "observation", _HEAD),
        _digest(
            [store.tenant, store.project, state.group, state.turn, revision_number, ref]
        )[:32],
        revision_number + 1,
        origin,
        obs,
    )
    receipt = store.append(
        event,
        expected_revision=revision_number,
        preconditions=tuple((v.ref.family, v.revision) for v in dict.fromkeys(pins)),
    )
    _require(not receipt.replayed, "reconcile")
    rebuild_watch_state(store, state.group)
    return receipt.version


def reserve_watcher(
    store: d.DecisionStore,
    request: assignment.Request,
    selected: watch.Selection,
    *,
    verifier: d.GrantVerifier | None,
) -> assignment.Result:
    """Reserve only the empty context. A confirmed follow-up is required for evidence."""
    choice = selected.chosen
    if (
        choice is None
        or request.role != "watcher"
        or request.operation not in ("launch", "replace")
        or request.destination != choice.identity.actor
        or not choice.identity.known
    ):
        return assignment.Result("hold", "identity")
    reservation = assignment.reserve_assignment(store, request, verifier=verifier)
    if not reservation.receipt or not reservation.launch:
        return reservation
    ready = assignment.check_current_assignment(
        store,
        request,
        reservation.receipt.version,
        verifier=verifier,
        receipt=reservation.receipt,
    )
    return reservation if ready.verdict == "allow" else ready


@dataclass(frozen=True)
class Action:
    request: premise.Request
    destinations: premise.Destinations


def hold_for_watch(
    store: d.DecisionStore,
    subject: Subject,
    action: Action,
    *,
    expected: d.VersionRef | None,
    verifier: d.GrantVerifier | None,
) -> d.Receipt:
    """Issue a recorder event in the examined actor's run through the premise owner."""
    b = subject.binding
    request = action.request
    actor = subject.question.actor
    if isinstance(request, scope.ScopeRequest):
        assignment_version = request.assignment_version
    else:
        route = request.routes.lookup(store.tenant, request.environment, store.project)
        if not route:
            raise HarnessError("watch_actor")
        assignment_version = route.leadership
    _require(
        premise.classify_risk(b.risk).watch
        and b.actor == actor.identity.actor
        and b.pending == actor.premise
        and subject.question.generation == (expected.revision + 1 if expected else 1)
        and b.risk.role == actor.role
        and b.assignment_version == assignment_version
        and b.workflow == request.workflow
        and b.policy_version == request.policy_version
        and b.evidence == subject.facts.digest
        and b.revision == subject.question.revision
        and b.target
        == scope.target_set_id(tuple(t.target for t in action.destinations)),
        "binding",
    )
    anchor = subject.question.anchors[0]
    body = d.PremiseCheckpoint(
        b.scope,
        b.risk.phase,
        b.risk.action,
        subject.facts.proposition,
        _digest(subject.facts.contrary),
        actor.premise,
        _digest([anchor.file, anchor.line]),
        anchor.digest,
        b.evidence,
        "REFUTED" if b.risk.evidence == "REFUTED" else "UNPROVEN",
        "hold",
        b.release_id,
    )
    origin = d.Provenance(
        "recorder", b.pending, b.evidence, b.actor, b.risk.role, b.run
    )
    sequence = 1 if expected is None else expected.revision + 1
    ref = premise.checkpoint_ref(b)
    event = d.Event(
        ref, _digest([ref.to_dict(), sequence])[:32], sequence, origin, body
    )
    receipt = premise.record_hold(
        store,
        event,
        expected=expected,
        request=request,
        destinations=action.destinations,
        verifier=verifier,
    )
    _require(not receipt.replayed, "reconcile")
    return receipt


def _pins(
    store: d.DecisionStore,
    batch: Batch,
    run: watch.Execution,
    verifier: d.GrantVerifier | None,
    head: d.VersionRef | None,
) -> tuple[d.VersionRef, ...]:
    request = batch.request
    req = request.assignment
    targets = tuple(t.target for t in batch.destinations)
    _require(
        req.role == "watcher"
        and req.destination == run.identity.actor
        and all(t.action == "watch" for t in batch.destinations)
        and scope.target_set_id(targets) == run.scope,
        "access",
    )
    watch_scope = scope.check_current_scope(
        store, request, batch.destinations, verifier=verifier
    )
    if watch_scope.verdict != "allow" or watch_scope.scope is None:
        raise HarnessError(
            "watch_" + (watch_scope.reason or "authority").replace("-", "_")
        )
    route = req.routes.lookup(store.tenant, req.environment, store.project)
    if not route or not request.approved.parent:
        raise HarnessError("watch_authority")
    refs = [
        watch_scope.scope,
        request.assignment_version,
        *request.intake.sources,
        request.approved.parent,
        route.leadership,
    ]
    if head:
        refs.append(head)
    for s in batch.subjects:
        refs.extend((s.binding.scope, s.binding.assignment_version))
        if s.checkpoint:
            refs.append(s.checkpoint)
    pins = tuple(dict.fromkeys(refs))
    views = dict(zip(pins, store.check_many(pins), strict=True))
    held = {
        s.checkpoint for s in batch.subjects if s.checkpoint and s.question.blocking
    }
    for ref, view in views.items():
        if view.gaps:
            raise HarnessError("watch_" + view.gaps[0])
        _require(
            view.version == ref
            and view.status == ("held" if ref in held else "current"),
            "stale",
        )
    for s in batch.subjects:
        b = s.binding
        actor = s.question.actor
        body = views[b.scope].record
        slot = views[b.assignment_version].record
        _require(
            isinstance(body, d.Scope)
            and b.actor == body.actor == actor.identity.actor
            and body.lead == route.lead
            and b.pending == actor.premise
            and (b.scope.ref.key.tenant, b.scope.ref.key.project)
            == (store.tenant, store.project)
            and views[b.scope].provenance is not None
            and b.risk.role == body.role == actor.role
            and body.workflow == b.workflow
            and body.policy_version == b.policy_version
            and b.release_id == req.release_id
            and b.scope.ref.key.action == b.risk.action
            and b.evidence == s.facts.digest
            and b.revision == s.question.revision,
            "binding",
        )
        if actor.role == "lead":
            _require(
                isinstance(slot, d.Scope)
                and slot.actor == b.actor
                and slot.role == "lead"
                and b.assignment_version.ref.key.action == "assign"
                and b.assignment_version.ref.key.unit == store.project,
                "actor",
            )
        else:
            _require(
                isinstance(slot, d.Observation)
                and slot.subject == "assignment"
                and slot.parent == route.leadership
                and slot.assignment is not None
                and slot.assignment.role == actor.role
                and slot.assignment.phase == "confirmed"
                and slot.assignment.destination == b.actor
                and slot.release_id == b.release_id
                and b.assignment_version.ref.key.unit
                == (batch.group if actor.role == "reviewer" else b.scope.ref.key.unit),
                "actor",
            )
        if s.checkpoint is None:
            _require(batch.advisory and not s.question.blocking, "missing")
            continue
        checkpoint = views[s.checkpoint]
        dispute = checkpoint.record
        origin = checkpoint.provenance
        _require(
            s.checkpoint.ref == premise.checkpoint_ref(b)
            and s.checkpoint.revision == s.question.generation
            and isinstance(dispute, d.PremiseCheckpoint)
            and dispute.parent == b.scope
            and dispute.phase == b.risk.phase
            and dispute.next_action == b.risk.action
            and dispute.release_id == b.release_id
            and dispute.actual == b.evidence
            and dispute.premise == s.facts.proposition
            and dispute.expected == actor.premise
            and dispute.counterexample == _digest(s.facts.contrary)
            and dispute.source
            == _digest([s.question.anchors[0].file, s.question.anchors[0].line])
            and dispute.source_digest == s.question.anchors[0].digest
            and dispute.action_taken in ("hold", "withdraw")
            and origin is not None
            and origin.source == "recorder"
            and (origin.actor, origin.role, origin.run)
            == (b.actor, b.risk.role, b.run),
            "checkpoint",
        )
    return pins


def _capture(
    batch: Batch, run: watch.Execution, capture: Callable[[], Snapshot | None]
) -> tuple[Delta, ...]:
    snapshot = capture()
    if not snapshot or snapshot.complete is not True:
        raise HarnessError("watch_packet")
    _require(
        snapshot.subjects == batch.subjects and snapshot.execution == run, "changed"
    )
    delta = attributed_delta(
        frozenset(s.binding.actor for s in batch.subjects), snapshot.changes
    )
    planning = all(s.binding.risk.phase in ("plan", "impact") for s in batch.subjects)
    _require(
        snapshot.initial is (planning and not delta),
        "baseline",
    )
    actual = revision(snapshot.baseline, delta)
    _require(
        bool(snapshot.baseline)
        and all(s.binding.revision == actual for s in batch.subjects),
        "revision",
    )
    return delta


def _packet(
    batch: Batch,
    delta: tuple[Delta, ...],
    facts: list[tuple[str, str, str, str]],
    gaps: list[str],
) -> str:
    return canonical(
        {
            "group": batch.group,
            "subjects": [
                {
                    "question": s.question.to_dict(),
                    "binding": s.binding.to_dict(),
                    "checkpoint": s.checkpoint.to_dict() if s.checkpoint else None,
                    "facts": s.facts.to_dict(),
                }
                for s in batch.subjects
            ],
            "delta": [item.to_dict() for item in delta],
            "activity": facts,
            "gaps": gaps,
        }
    )


@dataclass(frozen=True)
class Reconciliation:
    claim: d.VersionRef
    outcome: Literal["confirmed", "absent"]
    recorder: d.Provenance
    response: Reply | None


def reconciliation_target(proof: Reconciliation) -> str:
    """Bind the independent recorder grant to the exact response, including usage."""
    response = proof.response
    result = (
        None
        if response is None
        else [
            response.executed.to_dict(),
            [a.to_dict() for a in response.answers],
            response.usage.to_dict(),
        ]
    )
    return _digest(
        [proof.claim.to_dict(), proof.outcome, proof.recorder.to_dict(), result]
    )


def _reconciled(
    batch: Batch,
    head: d.VersionRef,
    proof: Reconciliation | None,
    verifier: d.GrantVerifier | None,
) -> Reply | None:
    if (
        not proof
        or proof.claim != head
        or proof.recorder.source != "recorder"
        or proof.recorder.role != "recorder"
        or (proof.outcome == "confirmed") != (proof.response is not None)
        or proof.outcome not in ("confirmed", "absent")
        or not verifier
    ):
        raise HarnessError("watch_reconcile")
    target = reconciliation_target(proof)
    _require(
        verifier.verify(
            batch.request.assignment_version,
            actor=proof.recorder.actor,
            role="recorder",
            run=proof.recorder.run,
            action="verify",
            target=target,
        )
        is True,
        "reconcile",
    )
    return proof.response


def _active(
    store: d.DecisionStore, prior: State | None, batch: Batch, *, recovering: bool
) -> tuple[Active, ...]:
    """Discard resolved history using exact checkpoint heads, never a journal walk."""
    previous = prior.active if prior else ()
    views = (
        store.check_many(tuple(item.checkpoint for item in previous))
        if previous
        else ()
    )
    prior_keys = {(a.checkpoint.ref.family, a.premise): a for a in previous}
    live: dict[str, Active] = {}
    for item, view in zip(previous, views, strict=True):
        _require(not view.gaps and view.status != "missing", "state")
        if view.version == item.checkpoint and view.status == "held":
            live[item.premise] = item
    for s in batch.subjects:
        b = s.binding
        pin = s.checkpoint or b.scope
        key = s.question.actor.premise
        old = prior_keys.get((pin.ref.family, key))
        if old and not recovering:
            _require(
                old.checkpoint != pin
                or old.evidence != b.evidence
                or old.revision != b.revision,
                "duplicate",
            )
            _require(not old.rechecked and old.evidence != b.evidence, "replan")
        live[key] = Active(
            pin,
            key,
            b.actor,
            b.evidence,
            b.revision,
            old.rechecked if recovering and old else bool(old),
            None,
        )
    return tuple(live.values())


def _escalate(
    store: d.DecisionStore,
    subject: Subject,
    answer: watch.Verdict,
    action: Action,
    verifier: d.GrantVerifier | None,
) -> d.VersionRef:
    facts = replace(
        subject.facts,
        contrary=answer.counterexample,
        observations=(*subject.facts.observations, answer.impact),
    )
    risk = replace(subject.binding.risk, evidence="REFUTED", signals=("contradiction",))
    binding = replace(subject.binding, risk=risk, evidence=facts.digest)
    changed = replace(subject, binding=binding, facts=facts)
    return hold_for_watch(
        store, changed, action, expected=subject.checkpoint, verifier=verifier
    ).version


def consume_watch(
    store: d.DecisionStore,
    batch: Batch,
    *,
    verifier: d.GrantVerifier | None,
    capture: Callable[[], Snapshot | None],
    activity: Activity | None,
    transport: Transport | None,
    reconciliation: Reconciliation | None = None,
    advisory_action: Action | None = None,
) -> Result:
    """Consume one approved checkpoint batch. The operation verdict is for this watch only.

    The caller must take findings to the responsible lead. Neither a routine
    no-op nor a confirmed result supersedes a pending premise or approves work.
    """
    cost = Cost()
    selected = None
    gaps: list[str] = []
    continuations: list[Window] = []
    head = None
    started = time.monotonic_ns()

    def finish(
        verdict: Literal["hold", "report", "allow"],
        reason: str | None = None,
        findings: tuple[watch.Verdict, ...] = (),
    ) -> Result:
        elapsed = cost.elapsed_ns or time.monotonic_ns() - started
        return Result(
            verdict,
            reason,
            selected,
            findings,
            replace(cost, elapsed_ns=elapsed),
            tuple(gaps),
            tuple(continuations),
            head,
            batch.after_effect and verdict == "hold",
        )

    try:
        _require(bool(batch.subjects), "missing")
        risks = tuple(premise.classify_risk(s.binding.risk) for s in batch.subjects)
        if any(
            s.binding.risk.role == "watcher" or s.binding.risk.action == "watch"
            for s in batch.subjects
        ):
            return finish("report", "recursive")
        if not any(r.watch for r in risks) and not batch.advisory:
            return finish("allow", "routine")
        if batch.advisory:
            _require(
                len(batch.subjects) == 1
                and advisory_action is not None
                and not risks[0].material
                and not batch.subjects[0].question.blocking,
                "advisory",
            )
        else:
            _require(
                all(
                    r.watch
                    and r.reason != "missing_map"
                    and s.question.blocking
                    and s.checkpoint
                    for r, s in zip(risks, batch.subjects, strict=True)
                ),
                "missing",
            )
        if any(s.facts.gaps for s in batch.subjects):
            return finish("hold", "incomplete")
        actors = tuple(s.question.actor for s in batch.subjects)
        selected = watch.select_watcher(actors, batch.candidates, current=batch.current)
        run = selected.chosen
        if not run:
            return finish("hold", selected.reason)
        if selected.rebind or batch.current != run:
            return finish("hold", "rebind")
        head, prior = _load(store, batch.group)
        pins = _pins(store, batch, run, verifier, head)
        if prior and prior.selection.chosen:
            last = prior.selection.chosen
            _require(
                (
                    last == run
                    and prior.slot == batch.request.assignment_version
                    and prior.release == batch.request.assignment.release_id
                )
                or (
                    last.context != run.context
                    and run.generation > last.generation
                    and prior.slot != batch.request.assignment_version
                ),
                "rebind",
            )
        turn = _digest(
            sorted(
                _digest(
                    [
                        s.binding.to_dict(),
                        s.question.to_dict(),
                        s.checkpoint.to_dict() if s.checkpoint else None,
                    ]
                )
                for s in batch.subjects
            )
        )
        recovering = bool(prior and prior.last == "claimed")
        if prior and prior.last != "claimed" and prior.turn == turn:
            _require(prior.selection.chosen == run, "rebind")
            _capture(batch, run, capture)
            _pins(store, batch, run, verifier, head)
            gaps.extend(prior.gaps)
            if prior.last != "confirmed":
                return finish(
                    "hold" if prior.follow_up == "lead" else "report", prior.last
                )
            return finish("report" if gaps else "allow", "duplicate")
        response = None
        if recovering:
            _require(
                prior is not None
                and prior.turn == turn
                and prior.slot == batch.request.assignment_version
                and prior.selection.chosen == run,
                "reconcile",
            )
            if head is None:
                raise HarnessError("watch_reconcile")
            response = _reconciled(batch, head, reconciliation, verifier)
        elif reconciliation:
            return finish("hold", "stale")
        active = _active(store, prior, batch, recovering=recovering)
        delta = _capture(batch, run, capture)
        live_writers = {item.writer for item in active}
        cursors = (
            {
                (c.writer, c.environment, c.run): c
                for c in prior.cursors
                if c.pending or c.writer in live_writers
            }
            if prior
            else {}
        )
        summaries: list[tuple[str, str, str, str]] = []
        if response is None:
            if transport is None:
                return finish("hold", "transport")
            writers = {(s.binding.actor, s.binding.run) for s in batch.subjects}
            if recovering:
                # The recorder proved absence. Re-read the original window and
                # permit a replacement only for the same cleared packet.
                for w in batch.windows:
                    cursors.pop((w.writer, w.environment, w.run), None)
            for w in batch.windows:
                _require(
                    (w.tenant, w.project, w.group, w.environment)
                    == (
                        store.tenant,
                        store.project,
                        batch.group,
                        batch.request.assignment.environment,
                    )
                    and (w.writer, w.run) in writers,
                    "window",
                )
                key = w.writer, w.environment, w.run
                seen = read_activity(
                    activity, w, batch.budget, prior=cursors.get(key), used=cost.pages
                )
                cost = replace(
                    cost,
                    pages=cost.pages + seen.pages,
                    tool_bytes=cost.tool_bytes + seen.tool_bytes,
                    capped=cost.capped + int(seen.capped),
                )
                if seen.gap in ("cursor", "window", "page", "conflict"):
                    gaps.append(seen.gap)
                    return finish("hold", "activity")
                cursors[key] = seen.cursor
                if seen.continuation:
                    continuations.append(seen.continuation)
                if seen.gap:
                    gaps.append(seen.gap)
                summaries.extend(
                    (w.writer, w.run, source, summary) for source, summary in seen.facts
                )
            if batch.decisive_activity and not batch.windows:
                gaps.append("unavailable")
            if cost.capped or batch.decisive_activity and gaps:
                return finish("hold", "activity")
            try:
                wire = _packet(batch, delta, summaries, gaps)
                raw = _checked(store, wire)
                cost = replace(cost, input_estimate=measure(wire))
            except Exception:
                gaps.append("packet")
                return finish("hold", "unavailable")
            if "input" in cost.overruns(batch.budget):
                gaps.extend(("packet", hashlib.sha256(raw).hexdigest()))
                return finish("report" if batch.advisory else "hold", "targeted-read")
            packet = hashlib.sha256(raw).hexdigest()
            _require(
                not recovering or bool(prior and prior.packet == packet), "reconcile"
            )
            state = State(
                batch.group,
                batch.request.assignment_version,
                batch.request.assignment.release_id,
                batch.request.approved.lead,
                turn,
                _digest([item.to_dict() for item in delta]),
                selected,
                active,
                tuple(cursors.values()),
                cost,
                "claimed",
                "reconcile",
                packet,
                tuple(gaps),
                cost.warnings(batch.budget),
            )
            head = _publish(store, batch, state, head, pins, None)
            _require(_capture(batch, run, capture) == delta, "changed")
            _pins(store, batch, run, verifier, head)
            cap = batch.budget.reply if transport.supports_cap else None
            cost = replace(cost, sent=1, wire_bytes=len(raw))
            try:
                response = transport.send(
                    raw, key=_digest(head.to_dict()), output_cap=cap
                )
            except TimeoutError:
                return finish("hold", "timeout")
        else:
            if not prior:
                raise HarnessError("watch_reconcile")
            packet = prior.packet
            gaps.extend(prior.gaps)
            cost = replace(prior.cost, sent=0)
        if type(response) is not Reply or type(response.usage) is not Usage:
            return finish("hold", "reply")
        decision = watch.validate_verdicts(
            tuple(s.question for s in batch.subjects),
            response.answers,
            selected=run,
            executed=response.executed,
        )
        if not decision.complete:
            return finish("hold", decision.reason)
        reply = canonical([a.to_dict() for a in decision.answers])
        _checked(store, reply)
        cost = replace(
            cost,
            reply_estimate=measure(reply),
            usage=response.usage,
            elapsed_ns=time.monotonic_ns() - started,
        )
        if "reply" in cost.overruns(batch.budget):
            gaps.append("overrun")
        _require(_capture(batch, run, capture) == delta, "changed")
        pins = _pins(store, batch, run, verifier, head)
        answers = {a.premise: a for a in decision.answers}
        updated = tuple(
            replace(item, finding=_digest(answers[item.premise].to_dict()))
            if item.premise in answers
            else item
            for item in active
        )
        if decision.contradictions and batch.advisory and advisory_action:
            held = _escalate(
                store, batch.subjects[0], decision.answers[0], advisory_action, verifier
            )
            updated = tuple(
                replace(a, checkpoint=held) if a.premise in answers else a
                for a in updated
            )
            pins = (*pins, held)
        refuted = any(a.status == "REFUTED" for a in decision.answers)
        unknown = any(a.status == "UNPROVEN" for a in decision.answers)
        state = State(
            batch.group,
            batch.request.assignment_version,
            batch.request.assignment.release_id,
            batch.request.approved.lead,
            turn,
            _digest([item.to_dict() for item in delta]),
            selected,
            updated,
            tuple(cursors.values()),
            cost,
            "refuted" if refuted else "unproven" if unknown else "confirmed",
            "lead" if not batch.advisory or decision.contradictions else "observe",
            packet,
            tuple(gaps),
            cost.warnings(batch.budget),
        )
        head = _publish(
            store, batch, state, head, pins, hashlib.sha256(reply.encode()).hexdigest()
        )
        if refuted or unknown:
            return finish(
                "hold" if state.follow_up == "lead" else "report",
                state.last,
                decision.answers,
            )
        return finish("report" if gaps else "allow", None, decision.answers)
    except HarnessError as exc:
        reason = exc.code.removeprefix("watch_")
        return finish("hold", reason)
    except Exception:
        # Adapter failures cannot grant a retry or disclose their exception text.
        return finish("hold", "unavailable")
