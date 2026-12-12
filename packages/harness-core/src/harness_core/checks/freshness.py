"""Join authenticated observations to the read that a receiver intends to use.

The receiver supplies the scope, read requirements, roster and authenticators
independently. The store is advisory. Only read_status can contact a source.
A local decision is not a transferable capability for a subsequent effect.
"""

import hashlib
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, fields
from typing import Literal, Protocol, cast

from harness_core import clock
from harness_core import decisions as d
from harness_core.checks import scope
from harness_core.checks import target as t
from harness_core.decisions.model import Digest, Fact, Stamp, canonical
from harness_core.errors import HarnessError

_DIAGNOSTICS = frozenset(("runtime", "capability"))
_SUBJECTS: dict[d.Stage | None, frozenset[str]] = {
    None: _DIAGNOSTICS | {"read"},
    "written": frozenset(("artifact",)),
    "checked": frozenset(("test", "gate", "walkthrough")),
    "reviewed": frozenset(("review",)),
    "live": frozenset(("deployment",)),
}


@dataclass(frozen=True)
class ReadSpec(Fact):
    """One homogeneous read. The inventory digest identifies the scoped requirements."""

    stage: d.Stage | None
    subject: str
    contact: t.Contact
    producer: d.Provenance
    venue: d.Venue
    mode: d.Mode
    revision: Digest
    runtime: Digest
    generation: Digest
    members: tuple[Digest, ...]
    inventory: Digest
    selector: Digest | None = None
    signal: Digest | None = None
    expected_error: Digest | None = None

    @property
    def key(self) -> tuple[t.Contact, Digest, str, Digest | None]:
        return self.contact, self.producer.source_id, self.subject, self.selector


@dataclass(frozen=True)
class FreshnessRequest:
    target: t.TargetRequest
    inventory: t.TargetInventory
    request_id: Digest
    turn: Digest
    window: t.Window
    expected: tuple[ReadSpec, ...]


@dataclass(frozen=True)
class Control(Fact):
    spec: ReadSpec
    request_id: Digest
    turn: Digest
    window: t.Window
    measured: Stamp
    success: bool
    found: tuple[Digest, ...]


@dataclass(frozen=True)
class Process(Fact):
    member: Digest
    running: Digest
    loaded: Digest


@dataclass(frozen=True)
class Reading(Fact):
    spec: ReadSpec
    request_id: Digest
    turn: Digest
    result: Digest
    empty: bool = False
    control: Control | None = None
    processes: tuple[Process, ...] = ()
    probe: Literal["observed", "unmeasured"] | None = None
    error: Digest | None = None
    collection: Digest | None = None


@dataclass(frozen=True)
class ReadReceipt(Fact):
    pin: d.VersionRef
    reading: Reading


type Resolver = Callable[[FreshnessRequest], tuple[ReadReceipt, ...]]


class FreshnessVerifier(Protocol):
    """Authenticate actual pins and source artifacts independently of the store.

    Bind the original read, request, turn, window, scope, complete inventory,
    generation, revision, effective runtime, measured result, empty marker and
    control. Verify original context for history and current inventory at use.
    """

    def verify(
        self, request: FreshnessRequest, receipts: tuple[ReadReceipt, ...], /
    ) -> bool | None: ...


@dataclass(frozen=True)
class FreshnessResult:
    verdict: Literal["allow", "hold"]
    status: Literal["complete", "pending", "invalid"]
    reason: str | None = None
    remedy: str | None = None
    receipts: tuple[ReadReceipt, ...] = ()
    dependencies: tuple[d.View, ...] = ()


@dataclass(frozen=True)
class DatedRead:
    spec: ReadSpec
    observed_at: Stamp
    request_id: Digest
    turn: Digest
    role: d.Role
    missing: tuple[Digest, ...]
    result: Digest
    empty: bool


@dataclass(frozen=True)
class FreshnessReport:
    verdict: Literal["report", "hold"]
    status: Literal["historical", "pending", "invalid"]
    reason: str | None = None
    remedy: str | None = None
    entries: tuple[DatedRead, ...] = ()
    absent: tuple[ReadSpec, ...] = ()
    authority: str | None = None


@dataclass(frozen=True)
class ReadBatch(Fact):
    """All selections at one source and environment, in request order."""

    request_id: Digest
    turn: Digest
    specs: tuple[ReadSpec, ...]


@dataclass(frozen=True)
class Member(Fact):
    selection: int
    member: Digest


@dataclass(frozen=True)
class Page(Fact):
    batch: ReadBatch
    index: int
    members: tuple[Member, ...]
    next_cursor: Digest | None
    result: Digest
    success: bool


type PageReader = Callable[[ReadBatch, Digest | None], Page | None]
type Recorder = Callable[[FreshnessRequest, tuple[Page, ...]], tuple[ReadReceipt, ...]]


class _Refusal(Exception):
    def __init__(
        self, reason: str, remedy: str | None = None, *, pending: bool = False
    ):
        self.reason = reason
        self.remedy = remedy
        self.pending = pending


def _check(test: bool, reason: str) -> None:
    if not test:
        raise _Refusal(reason)


def _problem(exc: Exception) -> _Refusal:
    if isinstance(exc, _Refusal):
        return exc
    return _Refusal(exc.code if isinstance(exc, HarnessError) else "unavailable")


def _hold(exc: Exception) -> FreshnessResult:
    issue = _problem(exc)
    return FreshnessResult(
        "hold", "pending" if issue.pending else "invalid", issue.reason, issue.remedy
    )


def _fact(value: Fact) -> None:
    """Check nested facts too, even if a constructor was bypassed."""
    value.__post_init__()
    for field in fields(value):
        item = getattr(value, field.name)
        if isinstance(item, Fact):
            _fact(item)
        elif type(item) is tuple and item and isinstance(item[0], Fact):
            for part in cast(tuple[Fact, ...], item):
                _fact(part)


def _digest(data: object) -> str:
    return hashlib.sha256(canonical(data).encode()).hexdigest()


def observation_ref(request: FreshnessRequest, reading: Reading) -> d.RecordRef:
    """Address for the recorder. The key authenticates no fact on its own.

    Keep the family stable across rereads. Bind the actual original request,
    turn and full measurement (including empty and control) on each version.
    """
    return _observation_ref(request, reading, None)


def _observation_ref(
    request: FreshnessRequest, reading: Reading, binding: t.AuthorityBinding | None
) -> d.RecordRef:
    try:
        if type(request) is not FreshnessRequest or type(reading) is not Reading:
            raise HarnessError("freshness_invalid")
        spec = reading.spec
        target = request.target
        assigned = target.scope
        parent = assigned.intake.scope
        if type(parent) is not d.VersionRef:
            raise HarnessError("freshness_invalid")
        key = parent.ref.key
        family = _digest(
            (
                "read/1",
                assigned.approved.actor,
                assigned.approved.role,
                spec.contact.to_dict(),
                spec.producer.source_id,
                spec.stage,
                spec.subject,
                spec.selector,
            )
        )
        content = _digest(
            (
                "observation/1",
                parent.to_dict(),
                binding if binding is not None else target.authority_binding(),
                assigned.run,
                target.context.release_id,
                request.inventory.pin.to_dict(),
                target.purpose,
                target.action,
                target.inherited_context,
                reading.to_dict(),
            )
        )
        return d.RecordRef(
            d.DecisionKey(
                key.tenant, key.project, key.unit, "read", key.scope_revision, content
            ),
            "observation",
            family,
        )
    except HarnessError:
        raise
    except Exception:
        raise HarnessError("freshness_invalid") from None


def _validate(
    request: FreshnessRequest, dependencies: tuple[d.VersionRef, ...]
) -> None:
    _check(type(request) is FreshnessRequest, "request")
    target = request.target
    _check(
        type(target) is t.TargetRequest
        and type(target.action) is str
        and target.action == "read"
        and type(target.scope) in (scope.ScopeRequest, scope.LeadScopeRequest)
        and type(target.scope.approved) is d.Scope
        and target.scope.approved.role != "watcher"
        and type(target.purpose) is str
        and type(request.inventory) is t.TargetInventory
        and type(request.window) is t.Window
        and type(request.expected) is tuple
        and bool(request.expected)
        and type(target.contacts) is tuple,
        "request",
    )
    _check(
        type(dependencies) is tuple
        and all(type(v) is d.VersionRef for v in dependencies),
        "dependencies",
    )
    for pin in dependencies:
        _fact(pin)
    _fact(target.scope.approved)
    _fact(request.inventory.pin)
    _fact(request.window)
    _check(request.window.start < request.window.end, "window")
    # Use the shared decoder for exact, opaque request and turn identifiers.
    ReadBatch(request.request_id, request.turn, request.expected)
    selected: set[tuple[t.Contact, Digest, str, Digest | None]] = set()
    for spec in request.expected:
        _fact(spec)
        key = spec.key
        _check(spec.subject in _SUBJECTS[spec.stage], "unrelated")
        _check(
            key not in selected
            and (spec.expected_error is None or spec.subject in _DIAGNOSTICS)
            and spec.contact.mediated
            and spec.producer.source == "recorder"
            and spec.producer.role == "recorder"
            and spec.producer.run == target.scope.run,
            "request",
        )
        selected.add(key)
        _check(
            bool(spec.members) and len(set(spec.members)) == len(spec.members),
            "inventory",
        )
    _check(
        all(type(c) is t.Contact for c in target.contacts)
        and tuple(dict.fromkeys(s.contact for s in request.expected))
        == target.contacts,
        "request",
    )


def _now(
    store: d.DecisionStore, request: FreshnessRequest, history: bool = False
) -> int:
    now = clock.read_ns(clock=store.clock)
    if not history:
        _check(
            clock.parse_utc_stamp(request.window.start)
            <= now
            < clock.parse_utc_stamp(request.window.end),
            "stale",
        )
    return now


def _authenticate(
    request: FreshnessRequest,
    receipts: tuple[ReadReceipt, ...],
    auth: FreshnessVerifier | None,
    *,
    history: bool = False,
) -> None:
    _check(
        type(receipts) is tuple and all(type(r) is ReadReceipt for r in receipts),
        "receipts",
    )
    for item in receipts:
        _fact(item)
    if not receipts and not history:
        raise _Refusal("vanished")
    verified = None if auth is None else auth.verify(request, receipts)
    if verified is None:
        raise _Refusal("unproven", pending=True)
    _check(verified is True, "unverified")


def _source_check(
    request: FreshnessRequest,
    spec: ReadSpec,
    receipt: ReadReceipt,
    view: d.View,
    now: int,
    history: bool,
) -> DatedRead:
    reading = receipt.reading
    seen = reading.spec
    body = view.record
    origin = view.provenance
    target = request.target.scope
    _check(
        type(view) is d.View
        and view.status == "current"
        and not view.gaps
        and view.version == receipt.pin
        and type(view.sequence) is int
        and view.sequence > 0
        and view.invalidation is None,
        "unbound",
    )
    if type(body) is not d.Observation or type(origin) is not d.Provenance:
        raise _Refusal("unrelated")
    _fact(body)
    _fact(origin)
    _check(
        body.parent == target.intake.scope
        and body.role == target.approved.role
        and origin == seen.producer == spec.producer
        and body.subject == seen.subject == spec.subject
        and seen.contact == spec.contact
        and seen.stage == spec.stage
        and seen.selector == spec.selector
        and body.venue == seen.venue == spec.venue,
        "unrelated",
    )
    _check(body.outcome is d.ObservationStatus.OK and not body.gaps, "failed")
    _check(body.release_id == request.target.context.release_id, "clock-only")
    measured = clock.parse_utc_stamp(body.observed_at)
    _check(measured <= now, "stale")
    if not history:
        _check(reading.request_id == request.request_id, "unrelated")
        _check(seen.generation == spec.generation, "inventory-change")
        _check(
            reading.turn == request.turn
            and seen.revision == spec.revision
            and measured >= clock.parse_utc_stamp(request.window.start),
            "stale",
        )
    observed = frozenset(seen.members)
    required = frozenset(spec.members)
    _check(
        bool(observed)
        and len(observed) == len(seen.members)
        and (observed <= required if history else observed == required),
        "missing-replica",
    )
    _check(body.mode == seen.mode and body.runtime == seen.runtime, "unrelated")
    diagnostic = seen.subject in _DIAGNOSTICS
    # A dated entry must prove the same outcome as a current read. Only a
    # diagnostic can ask for a particular refusal, and it needs a measured probe.
    _check(
        seen.expected_error == spec.expected_error == reading.error
        and reading.probe != "unmeasured",
        "stale-process" if diagnostic else "failed",
    )
    if diagnostic:
        _check(
            seen.mode == spec.mode and reading.probe == "observed",
            "stale-process",
        )
    if not history:
        _check(
            seen.runtime == spec.runtime,
            "stale-process" if diagnostic else "old-runtime",
        )
        _check(seen.mode == spec.mode, "unrelated")
        _check(spec.inventory == seen.inventory, "inventory-change")
    # Earlier deployments may legitimately differ from today's requirements.
    # Any recorded process evidence must support its own dated observation.
    if (diagnostic or seen.subject == "deployment") and (
        not history or reading.processes
    ):
        _check(
            scope.assessed(
                seen.members,
                tuple((item.member, item.running) for item in reading.processes),
            )
            and all(
                item.running == seen.revision and item.loaded == seen.runtime
                for item in reading.processes
            ),
            "stale-process" if history or diagnostic else "old-runtime",
        )
    _check(
        body.coverage
        == d.Coverage(len(observed), len(observed), seen.inventory, reading.result),
        "coverage",
    )
    if reading.empty:
        control = reading.control
        _check(
            control is not None
            and control.spec == seen
            and control.success
            and seen.signal == spec.signal
            and seen.signal is not None
            and control.found == (seen.signal,)
            and seen.selector is not None
            and control.request_id == reading.request_id
            and control.turn == reading.turn
            and (history or control.window == request.window)
            and control.window.start <= control.measured < control.window.end
            and clock.parse_utc_stamp(control.measured) <= now,
            "empty-insensitive",
        )
    else:
        _check(reading.control is None and seen.signal == spec.signal, "unrelated")
    return DatedRead(
        seen,
        body.observed_at,
        reading.request_id,
        reading.turn,
        body.role,
        tuple(m for m in spec.members if m not in observed),
        reading.result,
        reading.empty,
    )


def _join(
    request: FreshnessRequest,
    items: tuple[ReadReceipt, ...],
    views: tuple[d.View, ...],
    now: int,
    *,
    history: bool = False,
) -> tuple[tuple[DatedRead, ...], tuple[ReadSpec, ...]]:
    _check(
        len(items) == len(views) and len(set(i.pin for i in items)) == len(items),
        "unbound",
    )
    required = {s.key: s for s in request.expected}
    entries: list[DatedRead] = []
    # Hash the complete claims roster once for the join, never per receipt.
    binding = request.target.authority_binding()
    for item, view in zip(items, views, strict=True):
        seen = item.reading.spec
        expected = required.pop(seen.key, None)
        if expected is None:
            raise _Refusal("unrelated")
        _check(
            item.pin.ref == _observation_ref(request, item.reading, binding), "unbound"
        )
        entries.append(_source_check(request, expected, item, view, now, history))
    _check(history or not required, "missing-replica")
    return tuple(entries), tuple(required.values())


def _target(
    result: t.TargetResult, request: FreshnessRequest, stage: str, count: int = 0
) -> tuple[d.View, ...]:
    _check(type(result) is t.TargetResult, "unbound")
    if result.verdict != "allow":
        raise _Refusal(result.reason or "scope", result.remedy)
    _check(
        result.stage == stage
        and result.binding is not None
        and result.destinations
        == tuple(
            scope.Destination("read", item.target, "remote")
            for item in request.target.contacts
        )
        and type(result.dependencies) is tuple
        and len(result.dependencies) == count,
        "unbound",
    )
    return result.dependencies


def _current(
    store: d.DecisionStore,
    request: FreshnessRequest,
    resolve: Resolver,
    verifier: d.GrantVerifier | None,
    production_verifier: d.GrantVerifier | None,
    auth: FreshnessVerifier | None,
    dependencies: tuple[d.VersionRef, ...],
    collect: tuple[PageReader, Recorder] | None = None,
) -> FreshnessResult:
    _validate(request, dependencies)
    _now(store, request)
    prior = t.check_target(
        store,
        request.target,
        request.inventory,
        verifier=verifier,
        production_verifier=production_verifier,
    )
    _target(prior, request, "preflight")

    def effect(pins: tuple[d.VersionRef, ...] = ()) -> tuple[d.View, ...]:
        _now(store, request)
        current = t.check_current_target(
            store,
            request.target,
            request.inventory,
            prior,
            verifier=verifier,
            production_verifier=production_verifier,
            dependencies=pins,
        )
        return _target(current, request, "effect", len(pins))

    if auth is None:
        raise _Refusal("unproven", pending=True)
    if collect is not None:
        reader, recorder = collect
        _check(callable(reader) and callable(recorder) and callable(resolve), "request")
        pages = _collect(request, reader, effect)
        effect()
        collection = collection_digest(pages)
        recorded = recorder(request, pages)
        items = resolve(request)
        _check(
            type(recorded) is tuple
            and all(type(r) is ReadReceipt for r in recorded)
            and items == recorded,
            "unbound",
        )
        _check(all(r.reading.collection == collection for r in recorded), "unbound")
    else:
        items = resolve(request)
    _authenticate(request, items, auth)
    pins = tuple(r.pin for r in items)
    views = effect(pins + dependencies)
    now = _now(store, request)
    _join(request, items, views[: len(items)], now)
    extra = views[len(items) :]
    _check(
        all(
            type(v) is d.View
            and v.status == "current"
            and not v.gaps
            and v.version == pin
            for v, pin in zip(extra, dependencies, strict=True)
        ),
        "unbound",
    )
    return FreshnessResult("allow", "complete", receipts=items, dependencies=extra)


def check_freshness(
    store: d.DecisionStore,
    request: FreshnessRequest,
    receipts: Resolver,
    *,
    verifier: d.GrantVerifier | None,
    production_verifier: d.GrantVerifier | None = None,
    freshness_verifier: FreshnessVerifier | None = None,
    dependencies: tuple[d.VersionRef, ...] = (),
) -> FreshnessResult:
    """Resolve local artifacts once. Only the effect snapshot supplies caller views."""
    try:
        return _current(
            store,
            request,
            receipts,
            verifier,
            production_verifier,
            freshness_verifier,
            dependencies,
        )
    except Exception as exc:
        return _hold(exc)


def report_freshness(
    store: d.DecisionStore,
    request: FreshnessRequest,
    receipts: Resolver,
    *,
    verifier: d.GrantVerifier | None,
    freshness_verifier: FreshnessVerifier | None = None,
) -> FreshnessReport:
    """Date a verified subset under local read authority. No remote permission is exercised."""
    try:
        _validate(request, ())
        _now(store, request, True)
        target = request.target
        destinations = tuple(
            scope.Destination("read", c.target, "direct") for c in target.contacts
        )

        def local(pins: tuple[d.VersionRef, ...]) -> tuple[d.View, ...]:
            result = scope.check_current_scope(
                store,
                target.scope,
                destinations,
                verifier=verifier,
                dependencies=(request.inventory.pin, *pins),
            )
            _check(type(result) is scope.ScopeResult, "unbound")
            if result.verdict != "allow":
                raise _Refusal(result.reason or "scope", result.remedy)
            _check(
                result.scope == target.scope.intake.scope
                and result.destinations == destinations
                and len(result.dependencies) == 1 + len(pins),
                "unbound",
            )
            _check(
                t.inventory_current(result.dependencies[0], target, request.inventory),
                "inventory",
            )
            return result.dependencies[1:]

        local(())
        batch = t.resolve_contacts(target, request.inventory)
        if isinstance(batch, str):
            raise _Refusal(batch)
        if problem := batch.grant_use_error(target):
            raise _Refusal(problem)
        grant = target.grant
        if type(grant) is t.ProductionGrant:
            _fact(grant)
            problem = t.grant_pin_error(grant, request.inventory)
            if problem:
                raise _Refusal(problem)
            if type(grant.duration) is t.Window:
                _check(grant.duration.start < grant.duration.end, "authority")
        elif grant is not None:
            _check(type(grant) is str and grant == "quotation", "authority")
        items = receipts(request)
        _authenticate(request, items, freshness_verifier, history=True)
        views = local(tuple(r.pin for r in items))
        entries, absent = _join(
            request, items, views, _now(store, request, True), history=True
        )
        authority = None
        if batch.production:
            # Local history never verifies the production grant, even if supplied.
            authority = (
                "read-grant-unverified"
                if type(target.grant) is t.ProductionGrant
                else "read-no-grant"
            )
        return FreshnessReport(
            "report",
            "historical",
            entries=entries,
            absent=absent,
            authority=authority,
        )
    except Exception as exc:
        issue = _problem(exc)
        return FreshnessReport(
            "hold",
            "pending" if issue.pending else "invalid",
            issue.reason,
            issue.remedy,
        )


def collection_digest(pages: tuple[Page, ...]) -> Digest:
    """Bind the ordered page results, membership and cursors to every receipt.

    Hash the full batch header once per source. Repeated pages have already
    been matched against that exact header before the recorder is invoked.
    """
    try:
        if (
            type(pages) is not tuple
            or not pages
            or any(type(p) is not Page for p in pages)
        ):
            raise HarnessError("freshness_invalid")
        return _digest(
            (
                "collection/1",
                [
                    (
                        p.batch.to_dict() if p.index == 0 else None,
                        p.index,
                        [m.to_dict() for m in p.members],
                        p.next_cursor,
                        p.result,
                        p.success,
                    )
                    for p in pages
                ],
            )
        )
    except HarnessError:
        raise
    except Exception:
        raise HarnessError("freshness_invalid") from None


def _collect(
    request: FreshnessRequest,
    reader: PageReader,
    authorize: Callable[[], tuple[d.View, ...]],
) -> tuple[Page, ...]:
    grouped: dict[tuple[Digest, Digest], list[ReadSpec]] = defaultdict(list)
    for spec in request.expected:
        grouped[spec.producer.source_id, spec.contact.environment].append(spec)
    pages: list[Page] = []
    for group in grouped.values():
        batch = ReadBatch(request.request_id, request.turn, tuple(group))
        missing = {Member(i, m) for i, spec in enumerate(group) for m in spec.members}
        cursors: set[str] = set()
        cursor = None
        index = 0
        while True:
            authorize()
            page = reader(batch, cursor)
            if type(page) is not Page:
                raise _Refusal("incomplete")
            page.__post_init__()
            _check(page.success, "failed")
            if page.batch is not batch:
                _fact(page.batch)
            if page.batch != batch:
                if tuple(s.generation for s in page.batch.specs) != tuple(
                    s.generation for s in group
                ):
                    raise _Refusal("inventory-change")
                raise _Refusal("unrelated")
            _check(
                page.index == index and bool(page.members or page.next_cursor is None),
                "incomplete",
            )
            for member in page.members:
                _fact(member)
                _check(member in missing, "incomplete")
                missing.remove(member)
            pages.append(page)
            cursor = page.next_cursor
            if cursor is None:
                _check(not missing, "incomplete")
                break
            _check(cursor not in cursors, "incomplete")
            cursors.add(cursor)
            index += 1
    return tuple(pages)


def read_status(
    store: d.DecisionStore,
    request: FreshnessRequest,
    receipts: Resolver,
    *,
    reader: PageReader,
    recorder: Recorder,
    verifier: d.GrantVerifier | None,
    production_verifier: d.GrantVerifier | None = None,
    freshness_verifier: FreshnessVerifier | None = None,
    dependencies: tuple[d.VersionRef, ...] = (),
) -> FreshnessResult:
    """Collect only on explicit status requests.

    The trusted reader stops redirects and honors the bound cursor and destination.
    The recorder includes collection_digest(pages) in Reading.collection,
    verifies the page results, rechecks authority at external commit,
    atomically persists the complete batch once, and returns its exact receipts.
    The local resolver must independently recover those same receipts at use.
    """
    try:
        return _current(
            store,
            request,
            receipts,
            verifier,
            production_verifier,
            freshness_verifier,
            dependencies,
            (reader, recorder),
        )
    except Exception as exc:
        return _hold(exc)
