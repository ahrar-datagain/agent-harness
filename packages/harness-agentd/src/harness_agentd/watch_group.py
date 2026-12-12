"""Event-driven read-only premise challenges. No live reader or transport.

The trusted receiver resolves identities, grants, an approved neutral packet
and the attributed workspace changes. A watch receipt describes coverage
only. A dependent operation must independently pass the premise check.
Before a claim, each submission reports any required lead replan through
Result.needs_lead_replan and Result.reason without changing WATCH_STATE.md.

The store reserves the first 32 hex digits of SHA-256 over canonical
["watch", ordinal, tenant, project, unit, action, pending, evidence, revision].
An advisory claim and an initial blocking hold compete for ordinal 0. Only
an eligible abort permits ordinal 1. Each hold's recorder source_id pins the
owning group. That group's conditional head write claims exact members once.
A fenced replacement spends the second opportunity instead of a retry.
A replay never authorizes a send. Transport adapters signal a passed deadline
without a delivery receipt with HarnessError("timeout").

Stores written by unreleased builds of the watch group are unsupported, so start from an empty store.
"""

import hashlib
import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from itertools import pairwise
from pathlib import Path
from typing import Literal, Protocol

from harness_core import clock, files, leak
from harness_core import decisions as d
from harness_core.checks import assignment, pinned, premise, scope, watch
from harness_core.decisions.model import (
    Count,
    Digest,
    Fact,
    Positive,
    canonical,
)
from harness_core.errors import HarnessError


def _digest(value: object) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


class _Hold(HarnessError):
    """A local decision has a domain reason distinct from its write error code."""

    def __init__(self, reason: str, *, upstream: bool = False):
        self.reason = reason
        code = reason.replace("-", "_")
        super().__init__(code if upstream else "watch_" + code)


def _require(ok: bool, reason: str) -> None:
    if not ok:
        raise _Hold(reason)


def _fault(exc: Exception) -> str:
    return exc.code if isinstance(exc, HarnessError) else "unavailable"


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
    scope: d.VersionRef | None = None

    @property
    def unresolved(self) -> tuple[int, ...]:
        return tuple(p.position for p in self.pending)


@dataclass(frozen=True)
class ActivityResult:
    cursor: Cursor | None
    facts: tuple[tuple[str, str], ...]
    pages: int
    tool_bytes: int
    gaps: frozenset[str]
    capped: bool
    continuation: Window | None
    fault: str | None = None


def read_activity(
    source: Activity | None,
    window: Window,
    budget: WatchBudget,
    *,
    prior: Cursor | None = None,
    used: int = 0,
) -> ActivityResult:
    """Read only the outstanding interval. Never turn a truncated page into coverage."""
    pages = tool_bytes = 0
    try:
        if (
            type(window) is not Window
            or type(budget) is not WatchBudget
            or (prior is not None and type(prior) is not Cursor)
            or type(used) is not int
            or used < 0
        ):
            return ActivityResult(
                prior if type(prior) is Cursor else None,
                (),
                0,
                0,
                frozenset({"unavailable"}),
                False,
                window if type(window) is Window else None,
                "unavailable",
            )
        current = window
        pending = {item.position: item for item in prior.pending} if prior else {}
        observed: dict[tuple[str, int], Item] = {}
        updates: dict[str, Item] = {}
        gaps: set[str] = set()

        def finish(
            problem: str | None = None, *, fault: str | None = None
        ) -> ActivityResult:
            if problem:
                gaps.add(problem)
            if fault:
                gaps.add(fault)
            if fault or "conflict" in gaps:
                # Even earlier pages are speculative until this entire read agrees.
                start = prior or Cursor(
                    window.writer, window.environment, window.run, window.after, ()
                )
                return ActivityResult(
                    start, (), pages, tool_bytes, frozenset(gaps), False, window, fault
                )
            if pending:
                gaps.add("pending")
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
                frozenset(gaps),
                "ceiling" in gaps,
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
            return finish()
        try:
            if source is None or source.consuming is not False:
                return finish("unavailable")
        except Exception as exc:
            return finish(fault=_fault(exc))
        while current.after < current.through:
            if used + pages >= budget.pages:
                return finish("ceiling")
            for _ in range(min(budget.slice_pages, budget.pages - used - pages)):
                pages += 1
                try:
                    page = source.read(current, limit=budget.page_size)
                except Exception as exc:
                    return finish(fault=_fault(exc))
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
                    if (
                        observed.setdefault((item.identity, item.revision), item)
                        != item
                    ):
                        return finish("conflict")
                    previous = updates.get(item.identity)
                    if previous and item.revision <= previous.revision:
                        continue
                    waiting = pending.get(item.position)
                    if item.position <= current.after and (
                        not waiting
                        or waiting.identity != item.identity
                        or item.revision <= waiting.revision
                    ):
                        gaps.add("late")
                        continue
                    if not item.completed:
                        pending[item.position] = Pending(
                            item.position, item.identity, item.revision
                        )
                    else:
                        pending.pop(item.position, None)
                        if item.relevant and not item.summary:
                            gaps.add("unavailable")
                    updates[item.identity] = item
                current = replace(current, after=page.next_position)
                if not page.has_more:
                    return finish()
        return finish()
    except Exception as exc:
        # A partially initialized fact cannot supply a safe cursor or window.
        code = _fault(exc)
        return ActivityResult(
            None, (), pages, tool_bytes, frozenset({code}), False, None, code
        )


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
            raise _Hold("unattributed")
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
    # A trusted adapter supplies the selected refs for a proper subset.
    targets: tuple[str, ...] | None = None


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
    """Raise HarnessError("timeout") only for a deadline without a delivery receipt."""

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
    completed: Digest | None = None
    retry: bool = False


AbortReason = Literal[
    "bad_reply",
    "workspace_changed",
    "pin_changed",
    "slot_revoked",
    "scope_retired",
    "timeout",
    "transport_error",
    "pre_send_abort",
]


@dataclass(frozen=True)
class Failure(Fact):
    cause: AbortReason
    evidence: Digest
    affected: tuple[Digest, ...]


@dataclass(frozen=True)
class _Member(Fact):
    premise: Digest
    checkpoint: d.VersionRef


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
    last: Literal["claimed", "confirmed", "refuted", "unproven", "aborted"]
    follow_up: Literal["reconcile", "lead", "observe"]
    packet: Digest
    gaps: tuple[str, ...]
    warnings: tuple[str, ...]
    # Only a completed turn acknowledges cursors. A claim keeps the exact
    # pre-image for recorder-authorized replay, including pending late rows.
    before: tuple[Cursor, ...] | None = None
    windows: tuple[Window, ...] = ()
    members: tuple[_Member, ...] = ()
    replacement: bool = False
    failure: Failure | None = None
    rebind: bool = False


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
    def needs_lead_replan(self) -> bool:
        return self.reason in (
            "action-scope-renewed",
            "action-scope-retired",
            "replan",
            "decision_event_reused",
        )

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
    if not (
        store.rules.has_denylist
        and store.rules.classes == leak.STRICT
        and leak.scan_fields(store.rules, json.loads(text)).ok
        and leak.scan_text(store.rules, text).ok
    ):
        raise HarnessError("watch_private")
    return text.encode()


_HEAD = _digest("watch")


@dataclass(frozen=True)
class _Head:
    pin: d.VersionRef
    record: d.Observation
    origin: d.Provenance
    sequence: int
    state: State
    retired: bool = False


def _load(store: d.DecisionStore, group: str) -> _Head | None:
    view = store.read_family(group, "watch", "observation", _HEAD)
    if view == d.View("missing"):
        return None
    retired = view.status == "invalidated" and view.invalidation in (
        "expired",
        "stale_dependency",
    )
    if (
        (view.status != "current" and not retired)
        or view.gaps
        or not view.version
        or not view.sequence
        or not view.provenance
        or view.provenance.source != "recorder"
        or view.provenance.role != "recorder"
        or not isinstance(view.record, d.Observation)
        or view.record.subject != "watch"
    ):
        raise _Hold(view.gaps[0] if view.gaps else "state")
    ref = view.provenance.source_digest
    raw = files.read_state(watch_directory(store, group) / ref)
    if not isinstance(raw, dict) or _digest(raw) != ref:
        raise _Hold("state")
    state = State.from_dict(raw)
    record = view.record
    status = d.ObservationStatus
    expected = (
        status.FAILED
        if state.last == "aborted"
        else status.UNMEASURED
        if state.last == "claimed"
        else status.OK
    )
    run = state.selection.chosen
    members = {(m.premise, m.checkpoint) for m in state.members}
    _require(
        state.group == group
        and state.turn == view.version.ref.key.input_digest == record.coverage.inventory
        and state.release == record.release_id
        and record.outcome == expected
        and (state.failure is not None) == (expected == status.FAILED)
        and len({m.premise for m in state.members})
        == len(state.members)
        == (0 if expected == status.OK else record.coverage.expected)
        and members <= {(a.premise, a.checkpoint) for a in state.active}
        and run is not None
        and (run.runtime, run.venue, run.mode)
        == (record.runtime, record.venue, record.mode),
        "state",
    )
    return _Head(view.version, record, view.provenance, view.sequence, state, retired)


def _snapshot_views(
    store: d.DecisionStore, pins: tuple[d.VersionRef, ...], head: _Head | None
) -> dict[d.VersionRef, d.View]:
    """The historical group head must still be exact. Its dead parent need not be."""
    refs = list(pins)
    if head:
        refs.append(head.pin)
        if head.retired:
            refs.append(head.record.parent)
    keys = tuple(dict.fromkeys(refs))
    views = dict(zip(keys, store.check_many(keys), strict=True))
    for view in views.values():
        if view.gaps:
            raise _Hold(view.gaps[0])
    if not head:
        return views
    v = views[head.pin]
    _require(
        v.version == head.pin
        and v.record == head.record
        and v.provenance == head.origin
        and v.sequence == head.sequence,
        "stale",
    )
    if not head.retired:
        _require(v.status == "current" and v.invalidation is None, "stale")
        return views
    _require(
        v.status == "invalidated" and v.invalidation in ("expired", "stale_dependency"),
        "stale",
    )
    parent = head.record.parent
    old = views[parent]
    fate = pinned.bound_fate(parent, old)
    # The receipt still accounts for this turn even if a new grant followed
    # a withdrawal. The next send needs its own live scope and replacement slot.
    _require(
        old.status == "invalidated"
        and old.version is not None
        and old.version.ref.family == parent.ref.family
        and fate is not None
        and isinstance(fate.original.body, d.Scope)
        and (old.version == parent) == (fate.first is None)
        and (
            pinned.scope_ended(parent, fate)
            or fate.interruption is not None
            or fate.dependency is not None
        ),
        "state",
    )
    return views


def rebuild_watch_state(store: d.DecisionStore, group: str) -> State:
    """A missing projection is harmless. A missing referenced receipt is a gap."""
    folder = watch_directory(store, group)
    with files.exclusive_lock(folder / "projection.lock"):
        head = _load(store, group)
        if head is None:
            raise _Hold("missing")
        text = canonical(
            {
                "version": head.pin.to_dict(),
                "state": head.state.to_dict(),
                "retired": head.retired,
                "outcome": head.record.outcome.value,
                "usable": not head.retired
                and head.record.outcome == d.ObservationStatus.OK,
                "sequence": head.sequence,
                "scope_revision": head.pin.ref.key.scope_revision,
            }
        )
        wire = _checked(store, text)
        view = b"# Watch state\n\n" + wire + b"\n"
        if not leak.scan_text(store.rules, view).ok:
            raise HarnessError("watch_private")
        _snapshot_views(store, (), head)
        files.atomic_write(folder / "WATCH_STATE.md", view)
    return head.state


def _attempt_id(
    store: d.DecisionStore,
    b: premise.Binding | Active,
    ordinal: Literal[0, 1],
) -> str:
    if isinstance(b, premise.Binding):
        key, pending = b.scope.ref.key, b.pending
    else:
        key, pending = b.checkpoint.ref.key, b.premise
    return _digest(
        [
            "watch",
            ordinal,
            store.tenant,
            store.project,
            key.unit,
            key.action,
            pending,
            b.evidence,
            b.revision,
        ]
    )[:32]


def _publish(
    store: d.DecisionStore,
    batch: Batch,
    state: State,
    prior: _Head | None,
    pins: tuple[d.VersionRef, ...],
    result: str | None,
    *,
    abort: Reconciliation | None = None,
) -> _Head:
    """Stage private immutable content, then perform one conditional head write."""
    request = batch.request
    run = state.selection.chosen
    if not run:
        raise _Hold("identity")
    encoded = canonical(state.to_dict())
    raw = _checked(store, encoded)
    ref = hashlib.sha256(raw).hexdigest()
    folder = watch_directory(store, state.group)
    if not files.atomic_write(folder / ref, raw, replace=False):
        _require(_digest(files.read_state(folder / ref)) == ref, "state")
    revision_number = prior.pin.revision if prior else 0
    sequence = max(revision_number, prior.sequence if prior else 0) + 1
    event_id = _digest(
        [store.tenant, store.project, state.group, state.turn, revision_number, ref]
    )[:32]
    if abort:
        if not prior or prior.pin != abort.claim or prior.state.last != "claimed":
            raise _Hold("stale")
        parent = pins[0]
        record = replace(
            prior.record,
            parent=parent,
            observed_at=clock.utc_stamp(clock.read_ns(clock=store.clock)),
            outcome=d.ObservationStatus.FAILED,
            gaps=("failed",),
        )
        origin = replace(abort.recorder, source_digest=ref)
    else:
        parent = request.intake.scope
        if not parent:
            raise _Hold("identity")
        count = len(batch.subjects)
        record = d.Observation(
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
        if batch.advisory and not result and not state.replacement:
            event_id = _attempt_id(store, batch.subjects[0].binding, 0)
    floor = prior.pin.ref.key.scope_revision if prior else 0
    key = replace(
        parent.ref.key,
        action="watch",
        unit=state.group,
        input_digest=state.turn,
        scope_revision=max(floor, parent.ref.key.scope_revision),
    )
    event = d.Event(
        d.RecordRef(key, "observation", _HEAD), event_id, sequence, origin, record
    )
    receipt = store.append(
        event,
        expected_revision=revision_number,
        preconditions=tuple((v.ref.family, v.revision) for v in dict.fromkeys(pins)),
    )
    _require(not receipt.replayed, "reconcile")
    return _Head(receipt.version, record, origin, sequence, state)


def reserve_watcher(
    store: d.DecisionStore,
    request: assignment.Request,
    selected: watch.Selection,
    *,
    verifier: d.GrantVerifier | None,
) -> assignment.Result:
    """Reserve only the empty context. A confirmed follow-up is required for evidence."""
    receipt = None
    try:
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
        receipt = reservation.receipt
        if not receipt or not reservation.launch:
            return reservation
        ready = assignment.check_current_assignment(
            store,
            request,
            receipt.version,
            verifier=verifier,
            receipt=receipt,
        )
        return (
            reservation
            if ready.verdict == "allow"
            else replace(ready, receipt=receipt, launch=False)
        )
    except Exception as exc:
        return assignment.Result("hold", _fault(exc), receipt=receipt)


@dataclass(frozen=True)
class Action:
    request: premise.Request
    destinations: premise.Destinations

    @property
    def group(self) -> str:
        request = self.request
        if isinstance(request, scope.ScopeRequest):
            return request.assignment.claims.group
        return request.claims.group


def hold_for_watch(
    store: d.DecisionStore,
    subject: Subject,
    action: Action,
    *,
    expected: d.VersionRef | None,
    verifier: d.GrantVerifier | None,
) -> d.Receipt:
    """Issue a recorder event in the examined actor's run through the premise owner.

    decision_event_reused means the input's opportunity is spent. The caller
    must hand the work to the lead.
    """
    b = subject.binding
    request = action.request
    actor = subject.question.actor
    if isinstance(request, scope.ScopeRequest):
        assignment_version = request.assignment_version
    else:
        route = request.routes.lookup(store.tenant, request.environment, store.project)
        if not route:
            raise _Hold("actor")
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
        "recorder", action.group, b.evidence, b.actor, b.risk.role, b.run
    )
    sequence = 1 if expected is None else expected.revision + 1
    ref = premise.checkpoint_ref(b)
    event_id = _attempt_id(store, b, 0)
    if expected and expected.event_id == _attempt_id(store, b, 1):
        raise _Hold("replan")
    if expected and expected.event_id == event_id:
        history = _load(store, action.group)
        _require(
            bool(
                history
                and any(
                    item.checkpoint == expected
                    and item.retry
                    and item.premise == b.pending
                    and item.evidence == b.evidence
                    and item.revision == b.revision
                    for item in history.state.active
                )
            ),
            "replan",
        )
        event_id = _attempt_id(store, b, 1)
    event = d.Event(ref, event_id, sequence, origin, body)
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
    head: _Head | None,
    *,
    history: bool = False,
) -> tuple[tuple[d.VersionRef, ...], dict[d.VersionRef, d.View]]:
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
        raise _Hold(watch_scope.reason or "authority", upstream=True)
    route = req.routes.lookup(store.tenant, req.environment, store.project)
    if not route or not request.approved.parent:
        raise _Hold("authority")
    refs = [
        watch_scope.scope,
        request.assignment_version,
        *request.intake.sources,
        request.approved.parent,
        route.leadership,
    ]
    if head and not head.retired:
        refs.append(head.pin)
    for s in batch.subjects:
        refs.extend((s.binding.scope, s.binding.assignment_version))
        if s.checkpoint:
            refs.append(s.checkpoint)
    pins = tuple(dict.fromkeys(refs))
    if history and head:
        refs.extend(a.checkpoint for a in head.state.active)
        refs.extend(c.scope for c in head.state.cursors if c.scope)
    views = _snapshot_views(store, tuple(refs), head)
    held = {
        s.checkpoint for s in batch.subjects if s.checkpoint and s.question.blocking
    }
    for subject in batch.subjects:
        if subject.checkpoint:
            action_scope = views[subject.binding.scope]
            if action_scope.status == "invalidated":
                renewed = (
                    pinned.scope_ended(subject.binding.scope, action_scope)
                    and action_scope.fate is not None
                    and action_scope.fate.first is not None
                )
                raise _Hold(
                    "action-scope-renewed" if renewed else "action-scope-retired"
                )
    for ref in pins:
        view = views[ref]
        _require(
            view.version == ref
            and view.status == ("held" if ref in held else "current")
            and view.sequence is not None
            and view.invalidation is None
            and view.provenance is not None
            and view.provenance.source != "file",
            "stale",
        )
    for s in batch.subjects:
        b = s.binding
        actor = s.question.actor
        body = views[b.scope].record
        source = views[b.scope].provenance
        if not isinstance(body, d.Scope):
            raise _Hold("binding")
        effective = body.effective
        selected = tuple(effective) if s.targets is None else s.targets
        _require(
            bool(selected)
            and effective.issuperset(selected)
            and b.target == scope.target_set_id(selected)
            and b.risk.action in body.allowed
            and source is not None
            and source.source in ("person", "policy", "delegation")
            and source.run == b.run
            and b.actor == body.actor == actor.identity.actor
            and body.lead == route.lead
            and b.pending == actor.premise
            and (b.scope.ref.key.tenant, b.scope.ref.key.project)
            == (store.tenant, store.project)
            and b.risk.role == body.role == actor.role
            and body.workflow == b.workflow
            and body.policy_version == b.policy_version
            and b.release_id == req.release_id
            and b.scope.ref.key.action == b.risk.action
            and b.evidence == s.facts.digest
            and b.revision == s.question.revision,
            "binding",
        )
        slot = views[b.assignment_version]
        if actor.role == "lead":
            checked = assignment.check_leadership(
                slot,
                req.routes,
                req.claims,
                environment=req.environment,
                actor=b.actor,
                action="assign",
            )
        else:
            checked = assignment.check_slot(
                slot,
                b.assignment_version,
                leadership=route.leadership,
                unit=b.scope.ref.key.unit,
                group=batch.group,
                role=actor.role,
                destination=b.actor,
                environment=req.environment,
                release_id=b.release_id,
            )
        if checked.verdict != "allow":
            raise _Hold(checked.reason or "actor", upstream=True)
        if s.checkpoint is None:
            _require(batch.advisory and not s.question.blocking, "missing")
            continue
        _require(
            s.checkpoint.event_id
            in (_attempt_id(store, b, 0), _attempt_id(store, b, 1)),
            "replan",
        )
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
            and origin.source_id == batch.group
            and (origin.actor, origin.role, origin.run)
            == (b.actor, b.risk.role, b.run),
            "checkpoint",
        )
    return pins, views


def _capture(
    batch: Batch, run: watch.Execution, capture: Callable[[], Snapshot | None]
) -> tuple[Delta, ...]:
    snapshot = capture()
    if not snapshot or snapshot.complete is not True:
        raise _Hold("packet")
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
    outcome: Literal["confirmed", "absent", "aborted"]
    recorder: d.Provenance
    response: Reply | None
    fence_proof: str | None = None
    cause: AbortReason | None = None
    evidence: str | None = None
    affected: tuple[str, ...] = ()


def reconciliation_target(
    proof: Reconciliation, batch: Batch, claimed_slot: d.VersionRef
) -> str:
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
    request = batch.request
    req = request.assignment
    claims = req.claims
    binding = assignment.leadership_target(
        req.routes, claims, environment=req.environment, release_id=req.release_id
    )
    if not isinstance(binding, str):
        raise _Hold(binding.reason or "reconcile", upstream=True)
    return _digest(
        [
            binding,
            claims.tenant,
            claims.project,
            batch.group,
            claimed_slot.to_dict(),
            request.assignment_version.to_dict(),
            request.intake.scope.to_dict() if request.intake.scope else None,
            proof.claim.to_dict(),
            proof.outcome,
            proof.recorder.to_dict(),
            result,
            proof.fence_proof,
            proof.cause,
            proof.evidence,
            proof.affected,
        ]
    )


def _reconciled(
    batch: Batch,
    head: d.VersionRef,
    claimed_slot: d.VersionRef,
    proof: Reconciliation | None,
    verifier: d.GrantVerifier | None,
) -> Reply | None:
    if (
        not proof
        or proof.claim != head
        or proof.recorder.source != "recorder"
        or proof.recorder.role != "recorder"
        or (proof.outcome == "confirmed") != (proof.response is not None)
        or proof.outcome not in ("confirmed", "absent", "aborted")
        or (
            proof.outcome != "aborted"
            and (
                proof.cause is not None or proof.evidence is not None or proof.affected
            )
        )
        or (
            proof.outcome == "absent"
            and (
                type(proof.fence_proof) is not str
                or not re.fullmatch("[0-9a-f]{64}", proof.fence_proof)
            )
        )
        or (proof.outcome != "absent" and proof.fence_proof is not None)
        or not verifier
    ):
        raise _Hold("reconcile")
    req = batch.request.assignment
    route = req.routes.lookup(req.claims.tenant, req.environment, req.claims.project)
    if route is None:
        raise _Hold("reconcile")
    target = reconciliation_target(proof, batch, claimed_slot)
    _require(
        verifier.verify(
            route.leadership,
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


def _abort(
    store: d.DecisionStore,
    batch: Batch,
    head: _Head | None,
    proof: Reconciliation,
    verifier: d.GrantVerifier | None,
) -> _Head:
    if (
        not head
        or head.state.last != "claimed"
        or not proof.cause
        or not proof.evidence
    ):
        raise _Hold("reconcile")
    prior = head.state
    failure = Failure(proof.cause, proof.evidence, proof.affected)
    affected = set(failure.affected)
    members = {m.premise: m.checkpoint for m in prior.members}
    _require(
        len(affected) == len(failure.affected)
        and affected <= members.keys()
        and bool(affected) == (failure.cause in ("workspace_changed", "pin_changed")),
        "reconcile",
    )
    req = batch.request.assignment
    route = req.routes.lookup(store.tenant, req.environment, store.project)
    if not route or (req.claims.tenant, req.claims.project) != (
        store.tenant,
        store.project,
    ):
        raise _Hold("authority")
    _reconciled(batch, head.pin, prior.slot, proof, verifier)
    pins = (route.leadership,)
    views = _snapshot_views(store, pins, head)
    leadership = assignment.check_leadership(
        views[route.leadership],
        req.routes,
        req.claims,
        environment=req.environment,
        actor=route.lead,
        action="verify",
    )
    if leadership.verdict != "allow":
        raise _Hold(leadership.reason or "authority", upstream=True)
    # Keep the executed slot and selection together, even across a replacement.
    active = tuple(
        replace(
            a,
            retry=(
                not prior.replacement
                and a.premise not in affected
                and a.checkpoint.ref.kind == "premise"
                and a.checkpoint.event_id == _attempt_id(store, a, 0)
            ),
        )
        if members.get(a.premise) == a.checkpoint
        else a
        for a in prior.active
    )
    closed = replace(
        prior,
        last="aborted",
        follow_up="lead",
        failure=failure,
        active=active,
        cursors=prior.before or (),
        before=None,
        windows=(),
        rebind=head.retired or failure.cause == "scope_retired",
        gaps=prior.gaps if prior.before is not None else (*prior.gaps, "rebaseline"),
    )
    return _publish(store, batch, closed, head, pins, None, abort=proof)


def _active(
    views: dict[d.VersionRef, d.View],
    prior: State | None,
    batch: Batch,
    *,
    recovering: bool,
) -> tuple[Active, ...]:
    """Only completed findings count towards the single targeted recheck."""
    if recovering and prior:
        return prior.active

    def family(pin: d.VersionRef, pending: str) -> tuple[str, str, str, str]:
        return pin.ref.key.unit, pin.ref.key.action, pending, pin.ref.kind

    previous = (
        {family(a.checkpoint, a.premise): a for a in prior.active} if prior else {}
    )
    live: dict[tuple[str, str, str, str], Active] = {}
    for key, item in previous.items():
        view = views[item.checkpoint]
        _require(view.status != "missing", "state")
        if view.version == item.checkpoint and view.status in ("held", "current"):
            live[key] = item
    for subject in batch.subjects:
        b = subject.binding
        pin = subject.checkpoint or b.scope
        key = family(pin, b.pending)
        old = previous.get(key)
        if old:
            _require(
                old.checkpoint != pin
                or old.evidence != b.evidence
                or old.revision != b.revision,
                "duplicate",
            )
            if old.completed:
                _require(not old.rechecked and old.completed != b.evidence, "replan")
        live[key] = Active(
            pin,
            b.pending,
            b.actor,
            b.evidence,
            b.revision,
            old.rechecked if old else False,
            None,
            old.completed if old else None,
        )
    return tuple(live.values())


def _cursors(
    store: d.DecisionStore,
    prior: State | None,
    views: dict[d.VersionRef, d.View],
    gaps: set[str],
) -> tuple[Cursor, ...]:
    if not prior:
        return ()
    # A moved pin projects the head without proving that the head is usable.
    # Recheck both ends together for every candidate in one batch.
    renewals: dict[d.VersionRef, d.VersionRef] = {}
    for cursor in prior.cursors:
        pin = cursor.scope
        if pin is None:
            continue
        view = views[pin]
        fate = pinned.bound_fate(pin, view)
        if (
            view.version is None
            or view.version.ref.family != pin.ref.family
            or fate is None
            or not isinstance(fate.original.body, d.Scope)
            or (fate.original.body.actor, fate.original.provenance.run)
            != (cursor.writer, cursor.run)
            or (view.version == pin) != (fate.first is None)
        ):
            raise _Hold("cursor")
        # Skip a second read if the projected head is itself expired or stale.
        if (
            fate.first is not None
            and pinned.scope_ended(pin, fate)
            and view.invalidation == "superseded"
        ):
            renewals[pin] = view.version
    refs = tuple(dict.fromkeys((*renewals, *renewals.values())))
    current = _snapshot_views(store, refs, None) if refs else {}
    retained: list[Cursor] = []
    for cursor in prior.cursors:
        if not cursor.scope:
            gaps.add("rebaseline")
            continue
        pin = cursor.scope
        owner = views[pin]
        if pin in renewals:
            successor = renewals[pin]
            old = current[pin]
            _require(
                old.status == "invalidated"
                and old.version == successor
                and old.fate is not None
                and old.fate.first is not None
                and pinned.scope_ended(pin, old),
                "stale",
            )
            pin = successor
            owner = current[pin]
            _require(owner.version == pin, "stale")
        elif owner.status == "invalidated":
            gaps.add("rebaseline")
            continue
        if (
            owner.status != "current"
            or owner.invalidation is not None
            or owner.version != pin
            or not isinstance(owner.record, d.Scope)
            or not owner.provenance
            or owner.provenance.source not in ("person", "policy", "delegation")
        ):
            raise _Hold("cursor")
        if (owner.record.actor, owner.provenance.run) != (cursor.writer, cursor.run):
            _require(pin != cursor.scope, "cursor")
            gaps.add("rebaseline")
            continue
        retained.append(replace(cursor, scope=pin))
    return tuple(retained)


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


def _required(
    batch: Batch, advisory_action: Action | None
) -> tuple[Literal["allow", "report", "hold"], str] | None:
    _require(bool(batch.subjects), "missing")
    risks = tuple(premise.classify_risk(s.binding.risk) for s in batch.subjects)
    if any(
        s.binding.risk.role == "watcher" or s.binding.risk.action == "watch"
        for s in batch.subjects
    ):
        return ("report", "recursive")
    if not any(r.watch for r in risks) and not batch.advisory:
        return ("allow", "routine")
    if batch.advisory:
        _require(
            len(batch.subjects) == 1
            and advisory_action is not None
            and advisory_action.group == batch.group
            and batch.subjects[0].checkpoint is None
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
        return ("hold", "incomplete")
    return None


def _check_rebind(
    batch: Batch, run: watch.Execution, prior: State | None, retired: bool
) -> None:
    if prior and prior.selection.chosen:
        last = prior.selection.chosen
        _require(
            (
                not retired
                and not prior.rebind
                and last == run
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
    gaps: set[str] = set()
    continuations: list[Window] = []
    head = None
    inspect_effect = False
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
            tuple(sorted(gaps)),
            tuple(continuations),
            head,
            inspect_effect,
        )

    try:
        if reconciliation and reconciliation.outcome == "aborted":
            previous = _load(store, batch.group)
            head = previous.pin if previous else None
            closed = _abort(store, batch, previous, reconciliation, verifier)
            head = closed.pin
            rebuild_watch_state(store, batch.group)
            return finish("hold", "aborted")
        skipped = _required(batch, advisory_action)
        if skipped:
            return finish(*skipped)
        actors = tuple(s.question.actor for s in batch.subjects)
        selected = watch.select_watcher(actors, batch.candidates, current=batch.current)
        run = selected.chosen
        if not run:
            return finish("hold", selected.reason)
        if selected.rebind or batch.current != run:
            return finish("hold", "rebind")
        previous = _load(store, batch.group)
        head = previous.pin if previous else None
        prior = previous.state if previous else None
        retired = bool(previous and previous.retired)
        if retired and prior and prior.last == "claimed":
            return finish("hold", "reconcile")
        pins, views = _pins(store, batch, run, verifier, previous, history=True)
        _check_rebind(batch, run, prior, retired)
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
            if prior.last == "aborted" or retired:
                return finish("hold", "aborted" if prior.last == "aborted" else "stale")
            _require(prior.selection.chosen == run, "rebind")
            _capture(batch, run, capture)
            _pins(store, batch, run, verifier, previous)
            gaps.update(prior.gaps)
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
            if head is None or prior is None:
                raise _Hold("reconcile")
            response = _reconciled(batch, head, prior.slot, reconciliation, verifier)
        elif reconciliation:
            return finish("hold", "stale")
        active = _active(views, prior, batch, recovering=recovering)
        members = {
            s.binding.pending: s.checkpoint or s.binding.scope for s in batch.subjects
        }
        _require(len(members) == len(batch.subjects), "inventory")
        delta = _capture(batch, run, capture)
        replay = recovering and response is None
        if replay and (
            not prior or prior.before is None or prior.windows != batch.windows
        ):
            raise _Hold("reconcile")
        if replay and prior:
            # Absence consumes the second call for the whole packet. Neither
            # an H1 nor a replacement claim has another call to spend.
            _require(
                not prior.replacement
                and all(
                    s.checkpoint is None
                    or s.checkpoint.event_id == _attempt_id(store, s.binding, 0)
                    for s in batch.subjects
                ),
                "reconcile",
            )
        if recovering and prior:
            saved = (
                prior.before if replay and prior.before is not None else prior.cursors
            )
            if "rebaseline" in prior.gaps:
                gaps.add("rebaseline")
        else:
            saved = _cursors(store, prior, views, gaps)
        cursors = {(c.writer, c.environment, c.run): c for c in saved}
        summaries: list[tuple[str, str, str, str]] = []
        if response is None:
            if transport is None:
                return finish("hold", "transport")
            writers = {
                (s.binding.actor, s.binding.run): s.binding.scope
                for s in batch.subjects
            }
            before = tuple(cursors.values())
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
                gaps.update(seen.gaps)
                if seen.fault or seen.cursor is None:
                    return finish("hold", seen.fault or "unavailable")
                if seen.gaps.intersection(("cursor", "window", "page", "conflict")):
                    return finish("hold", "activity")
                cursors[key] = replace(seen.cursor, scope=writers[w.writer, w.run])
                if seen.continuation:
                    continuations.append(seen.continuation)
                summaries.extend(
                    (w.writer, w.run, source, summary) for source, summary in seen.facts
                )
            if batch.decisive_activity and not batch.windows:
                gaps.add("unavailable")
            # Retiring an old owner says nothing about today's decisive data.
            if cost.capped or batch.decisive_activity and gaps - {"rebaseline"}:
                return finish("hold", "activity")
            try:
                wire = _packet(batch, delta, summaries, sorted(gaps))
                raw = _checked(store, wire)
                cost = replace(cost, input_estimate=measure(wire))
            except Exception:
                gaps.add("packet")
                raise
            if "input" in cost.overruns(batch.budget):
                gaps.update(("packet", hashlib.sha256(raw).hexdigest()))
                return finish("report" if batch.advisory else "hold", "targeted-read")
            packet = hashlib.sha256(raw).hexdigest()
            _require(
                not recovering
                or bool(
                    prior
                    and prior.packet == packet
                    and prior.cursors == tuple(cursors.values())
                ),
                "reconcile",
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
                tuple(sorted(gaps)),
                cost.warnings(batch.budget),
                before,
                batch.windows,
                tuple(_Member(k, v) for k, v in members.items()),
                replacement=replay,
            )
            previous = _publish(store, batch, state, previous, pins, None)
            head = previous.pin
            rebuild_watch_state(store, batch.group)
            _require(_capture(batch, run, capture) == delta, "changed")
            _pins(store, batch, run, verifier, previous)
            cap = batch.budget.reply if transport.supports_cap else None
            cost = replace(cost, sent=1, wire_bytes=len(raw))
            response = transport.send(raw, key=_digest(head.to_dict()), output_cap=cap)
        else:
            if not prior:
                raise _Hold("reconcile")
            packet = prior.packet
            gaps.update(prior.gaps)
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
            gaps.add("overrun")
        _require(_capture(batch, run, capture) == delta, "changed")
        pins, _ = _pins(store, batch, run, verifier, previous)
        answers = {a.premise: a for a in decision.answers}
        updated = tuple(
            replace(
                item,
                finding=_digest(answers[item.premise].to_dict()),
                rechecked=item.completed is not None,
                completed=item.evidence,
                retry=False,
            )
            if members.get(item.premise) == item.checkpoint
            else item
            for item in active
        )
        if decision.contradictions and batch.advisory and advisory_action:
            held = _escalate(
                store, batch.subjects[0], decision.answers[0], advisory_action, verifier
            )
            updated = tuple(
                replace(a, checkpoint=held)
                if members.get(a.premise) == a.checkpoint
                else a
                for a in updated
            )
            pins = (*pins, held)
        inspect_effect = batch.after_effect and bool(decision.contradictions)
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
            tuple(sorted(gaps)),
            cost.warnings(batch.budget),
        )
        completed = _publish(
            store,
            batch,
            state,
            previous,
            pins,
            hashlib.sha256(reply.encode()).hexdigest(),
        )
        head = completed.pin
        rebuild_watch_state(store, batch.group)
        if refuted or unknown:
            return finish(
                "hold" if state.follow_up == "lead" else "report",
                state.last,
                decision.answers,
            )
        return finish("report" if gaps else "allow", None, decision.answers)
    except _Hold as decision:
        return finish("hold", decision.reason)
    except Exception as exc:
        # Adapter failures cannot grant a retry or disclose their exception text.
        return finish("hold", _fault(exc))
