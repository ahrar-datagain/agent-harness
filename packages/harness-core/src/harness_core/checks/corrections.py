"""Record independently verified mistakes and settle each at its own source.

The recorder owns attribution. The receiver supplies the authority, never the
reporter. A grant must authenticate the complete named operation against the
current approved map, original action, source and evidence. The journal stores
references only. Neither a record nor a prevention proposal is a policy grant.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, fields
from typing import Literal

from harness_core import clock, leak
from harness_core import decisions as d
from harness_core.checks import calibration, intake, pinned, premise, scope
from harness_core.decisions.model import (
    Digest,
    EventID,
    Fact,
    Stamp,
    canonical,
    require,
)
from harness_core.errors import HarnessError


def _hash(value: object) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def _tag(name: str, *parts: object) -> str:
    return _hash([f"agent-harness/correction/{name}/1", *parts])


def _check[T: Fact](value: T, kind: type[T]) -> T:
    # Fact validates the immediate shape. Recheck every nested constructor,
    # including pins deserialized before crossing the trust boundary.
    require(type(value) is kind)
    # getattr alone silently substitutes the class default for a missing
    # optional field on a damaged frozen instance.
    require(vars(value).keys() == {field.name for field in fields(value)})
    value.__post_init__()
    for field in fields(value):
        item: object = getattr(value, field.name)
        if isinstance(item, Fact):
            _check(item, type(item))
    return value


def _safe(store: d.DecisionStore, value: Fact) -> None:
    require(type(store.rules) is leak.Ruleset, "decision_policy_missing")
    require(
        leak.scan_fields(store.rules, canonical(value.to_dict())).ok, "decision_private"
    )


@dataclass(frozen=True)
class ClassKey(Fact):
    tenant: Digest
    project: Digest
    reach: Digest
    action: d.Action
    rule: Digest

    @property
    def parts(self) -> tuple[str, ...]:
        return self.tenant, self.project, self.reach, self.action, self.rule

    def family(self, *, dispositions: bool = False) -> d.Family:
        label = "dispositions" if dispositions else "class"
        return d.Family(self.reach, self.action, "claim", _tag(label, self.parts))


@dataclass(frozen=True)
class Rule(Fact):
    identity: Digest
    version: Digest
    # Approved workflow or component identity, already namespaced by the map.
    reach: Digest | None = None


@dataclass(frozen=True, kw_only=True)
class Incident(Fact):
    decision: d.VersionRef
    rule: Rule
    event: EventID
    obligation: Digest
    target: Digest
    actor: Digest
    role: d.Role
    run: Digest
    origin: Literal["person", "recorder"]
    source: Digest
    evidence: Digest
    check: Digest
    producer: Digest | None = None
    owner: Digest | None = None

    @property
    def key(self) -> ClassKey:
        k = self.decision.ref.key
        return ClassKey(
            k.tenant,
            k.project,
            self.rule.reach or k.project,
            k.action,
            self.rule.identity,
        )

    @property
    def occurrence(self) -> str:
        return _tag("miss", self.key.parts, self.event, self.obligation, self.target)


@dataclass(frozen=True)
class Authority(Fact):
    """The verifier resolves this pin and its expiry against current authority."""

    scope: d.VersionRef
    lead: Digest
    actor: Digest
    role: Literal["lead", "deputy"]
    run: Digest
    expires: Stamp


@dataclass(frozen=True)
class Prior(Fact):
    event_id: EventID
    closed: bool


@dataclass(frozen=True)
class Filing(Fact):
    incident: Incident
    authority: Authority
    prior: Prior | None = None


@dataclass(frozen=True)
class Recorded(Fact):
    filing: Filing
    version: d.VersionRef


@dataclass(frozen=True)
class History:
    count: int | None
    version: d.VersionRef | None = None
    target: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class Result:
    verdict: Literal["allow", "report", "hold"]
    reason: str | None = None
    remedy: str | None = None
    recorded: Recorded | None = None
    receipt: d.Receipt | None = None
    count: int | None = None
    settled: int | None = None
    previous: str | None = None
    previous_closed: bool | None = None
    details: Literal["same", "different", "unknown"] | None = None
    plan: scope.Plan | None = None
    instruction_changed: bool = False
    summary: str = ""

    @property
    def repair_owner(self) -> str | None:
        if not self.recorded:
            return None
        filing = self.recorded.filing
        return filing.incident.owner or filing.authority.lead

    @property
    def proposal(self) -> str | None:
        if (
            self.recorded is None
            or self.reason == "settled"
            or self.verdict != "allow"
            or self.count is None
            or self.count < 2
        ):
            return None
        return _tag("prevention", self.recorded.filing.incident.key.parts)


def _error(exc: Exception) -> Result:
    return Result(
        "hold",
        exc.code if isinstance(exc, HarnessError) else "unavailable",
        "verify_inputs",
    )


def _live(store: d.DecisionStore, authority: Authority) -> None:
    pin = authority.scope.ref
    require(
        pin.kind == "scope"
        and (pin.key.tenant, pin.key.project) == (store.tenant, store.project),
        "decision_wrong_scope",
    )
    require(
        (authority.role == "lead") == (authority.actor == authority.lead),
        "decision_authority",
    )
    require(
        clock.read_ns(clock=store.clock) < clock.parse_utc_stamp(authority.expires),
        "correction_expired",
    )


def verification_target(purpose: str, packet: Fact) -> str:
    """GrantVerifier must resolve the exact packet independently, including
    current scope, exclusions, source, role, evidence, reach and rule version.
    File-origin authority is never admissible. A digest alone proves none of it.
    """
    return _tag(purpose, packet.to_dict())


def _authorize(
    store: d.DecisionStore,
    verifier: d.GrantVerifier | None,
    authority: Authority,
    purpose: str,
    packet: Fact,
) -> None:
    _safe(store, packet)
    _live(store, authority)
    require(
        verifier is not None
        and verifier.verify(
            authority.scope,
            actor=authority.actor,
            role=authority.role,
            action="verify",
            target=verification_target(purpose, packet),
            run=authority.run,
        )
        is True,
        "decision_authority",
    )
    _live(store, authority)


def _stream(store: d.DecisionStore, key: ClassKey) -> None:
    require(
        (key.tenant, key.project) == (store.tenant, store.project),
        "decision_wrong_scope",
    )


def _history(view: d.View, family: d.Family, *, dispositions: bool = False) -> History:
    require(type(view) is d.View and type(view.gaps) is tuple)
    view.__post_init__()
    if view.gaps:
        return History(None, reason=view.gaps[0])
    if view == d.View("missing"):
        return History(0)
    require(
        (view.status == "current" and view.invalidation is None)
        or (
            view.status == "invalidated"
            and view.invalidation in ("expired", "stale_dependency")
        ),
        "correction_history",
    )
    v, body, issuer = view.version, view.record, view.provenance
    require(
        v is not None and type(body) is d.Claim and issuer is not None,
        "correction_history",
    )
    assert v is not None and isinstance(body, d.Claim) and issuer is not None
    _check(v, d.VersionRef)
    _check(body, d.Claim)
    _check(issuer, d.Provenance)
    expected_fields = (
        "anchor",
        "generation",
        "digest",
        "source",
        "artifact",
        "revision",
        "anchor",
        "outcome",
        "digest",
    )
    for evidence in body.evidence:
        _check(evidence, d.Evidence)
    for parent in body.dependencies:
        _check(parent, d.VersionRef)
    require(
        v.ref.family == family
        and v.ref.key.scope_revision == 1
        and type(view.sequence) is int
        and view.sequence == v.revision
        and issuer.source == "recorder"
        and issuer.source_digest == v.ref.key.input_digest
        and body.assertion_kind == "finding"
        and body.status == "supported"
        and body.stage == "checked"
        and body.required_rungs == ("source",)
        and body.disposition == ("accepted" if dispositions else "open")
        and body.assertion[:32] == v.event_id
        and body.finding is None
        and len(body.dependencies) == 1
        and body.dependencies[0].ref.kind == "scope"
        and body.next_owner is not None
        and tuple(e.field for e in body.evidence)
        in (expected_fields, (*expected_fields, "artifact"))
        and issuer.source_id == body.evidence[3].id,
        "correction_history",
    )
    return History(v.revision, v, body.evidence[0].id)


def _read(
    store: d.DecisionStore, key: ClassKey, *, dispositions: bool = False
) -> History:
    _stream(store, key)
    f = key.family(dispositions=dispositions)
    view = store.read_family(f.unit, f.action, f.kind, f.record_id)
    result = _history(view, f, dispositions=dispositions)
    if result.version:
        require(
            (result.version.ref.key.tenant, result.version.ref.key.project)
            == (key.tenant, key.project)
            and isinstance(view.record, d.Claim)
            and view.record.evidence[2].id == key.rule,
            "correction_history",
        )
    return result


def _unknown(history: History) -> Result:
    return Result(
        "hold",
        history.reason,
        d.GAP_REMEDIES.get(history.reason or "", "verify_history"),
    )


def _claim(
    filing: Filing, sequence: int, *, resolution: Settlement | None = None
) -> d.Event:
    """Both counters are append-only. A disposition uses a different family
    and one stable event ID for the entire lifetime of the occurrence.
    """
    incident = filing.incident
    closing = resolution is not None
    key = incident.key
    family = key.family(dispositions=closing)
    auth = resolution.authority if resolution else filing.authority
    assertion = _tag("settle", incident.occurrence) if closing else incident.occurrence
    packet = resolution or filing
    detail = verification_target("disposition" if closing else "record", packet)
    command = d.DecisionKey(key.tenant, key.project, family.unit, key.action, 1, detail)
    owner = (
        resolution.owner if resolution else incident.owner
    ) or filing.authority.lead
    producer = resolution.producer if resolution else incident.producer
    body = d.Claim(
        assertion,
        "finding",
        "supported",
        "checked",
        ("source",),
        (
            d.Evidence(incident.target, "anchor"),
            d.Evidence(incident.rule.version, "generation"),
            d.Evidence(key.rule, "digest"),
            d.Evidence(incident.source, "source"),
            d.Evidence(incident.check, "artifact"),
            d.Evidence(_hash(incident.decision.to_dict()), "revision"),
            d.Evidence(incident.decision.ref.key.unit, "anchor"),
            d.Evidence(incident.evidence, "outcome"),
            d.Evidence(incident.obligation, "digest"),
            *((d.Evidence(producer, "artifact"),) if producer else ()),
        ),
        (auth.scope,),
        "accepted" if closing else "open",
        owner,
    )
    origin = d.Provenance(
        "recorder", incident.source, detail, incident.actor, incident.role, incident.run
    )
    return d.Event(
        d.RecordRef(command, "claim", family.record_id),
        assertion[:32],
        sequence,
        origin,
        body,
    )


def _validate_record(saved: Recorded) -> None:
    _check(saved, Recorded)
    original = _claim(saved.filing, saved.version.revision)
    require(
        saved.version.ref == original.ref
        and saved.version.event_id == original.event_id,
        "correction_receipt",
    )


def _confirm_reuse(
    store: d.DecisionStore, key: ClassKey, prior: History, *, dispositions: bool = False
) -> History | Result:
    # Event IDs span the stream. An empty family may have gained its first
    # entry since our read, or another kind may occupy the ID.
    if prior.count:
        return prior
    head = _read(store, key, dispositions=dispositions)
    if head.count is None:
        return _unknown(head)
    if not head.count:
        return Result("hold", "event_collision", "verify_history")
    return head


def _duplicate(
    head: History, event: d.Event, receipt: d.Receipt | None = None
) -> Result:
    details: Literal["same", "different", "unknown"] = "unknown"
    if receipt is not None:
        details = "same"
    elif head.version and head.version.event_id == event.event_id:
        details = (
            "same"
            if head.version.ref.key.input_digest == event.ref.key.input_digest
            else "different"
        )
    return Result(
        "report", "duplicate", receipt=receipt, count=head.count, details=details
    )


def record_miss(
    store: d.DecisionStore,
    filing: Filing,
    *,
    verifier: d.GrantVerifier | None,
    original: Recorded | None = None,
) -> Result:
    """Verify first, then admit one independent occurrence. No prior command is required."""
    try:
        _check(filing, Filing)
        incident, auth = filing.incident, filing.authority
        key = incident.key
        _stream(store, key)
        require(
            incident.decision.ref.kind == "scope"
            and auth.actor != incident.actor
            and auth.run != incident.run,
            "decision_authority",
        )
        _authorize(store, verifier, auth, "record", filing)
        if original is not None:
            _validate_record(original)
            require(original.filing == filing, "correction_receipt")
        head = _read(store, key)
        if head.count is None:
            return _unknown(head)
        previous = filing.prior
        if original is not None:
            require(original.version.revision <= head.count, "correction_receipt")
        if previous and (
            not head.version or head.version.event_id != previous.event_id
        ):
            previous = None
        sequence = original.version.revision if original else head.count + 1
        event = _claim(filing, sequence)
        _live(store, auth)
        try:
            receipt = store.append(
                event,
                expected_revision=sequence - 1,
                preconditions=((auth.scope.ref.family, auth.scope.revision),),
            )
        except HarnessError as exc:
            if exc.code != "decision_event_reused":
                raise
            confirmed = _confirm_reuse(store, key, head)
            if isinstance(confirmed, Result):
                return confirmed
            return _duplicate(confirmed, event)
        if receipt.replayed:
            return _duplicate(head, event, receipt)
        repeat = sequence > 1
        prior_closed = previous.closed if previous else None
        summary = "Count starts at the rule's current reach."
        if repeat:
            state = (
                "closed"
                if prior_closed
                else "open"
                if prior_closed is False
                else "closure unverified"
            )
            summary += (
                f" This rule was broken before at target {head.target} ({state})."
            )
        return Result(
            "allow",
            remedy="repair_producer" if repeat else "correct_and_test",
            recorded=Recorded(filing, receipt.version),
            receipt=receipt,
            count=sequence,
            previous=head.target,
            previous_closed=prior_closed,
            summary=summary,
        )
    except Exception as exc:
        return _error(exc)


@dataclass(frozen=True)
class ChangeRequest:
    origin: Literal[
        "agent", "continuation", "tool", "hook", "quote", "person", "relay", "recorder"
    ]
    source: d.VersionRef | None = None
    filing: Filing | None = None
    current: intake.IntakeResult | None = None
    previous: scope.Plan | None = None
    instruction: scope.Instruction | None = None
    use: bool = False
    run: str | None = None


def review_change(
    store: d.DecisionStore,
    request: ChangeRequest,
    *,
    resolve_original: intake.Resolver | None,
    verifier: d.GrantVerifier | None,
) -> Result:
    """A proposal is not permission. Recheck the approved action through 2C
    at use. Withdrawal is the scope issuer's own store.invalidate transition.
    """
    try:
        require(
            type(request) is ChangeRequest
            and type(request.use) is bool
            and type(request.origin) is str
            and request.origin
            in (
                "person",
                "relay",
                "agent",
                "continuation",
                "tool",
                "hook",
                "quote",
                "recorder",
            )
        )
        if request.filing is not None:
            filing = _check(request.filing, Filing)
            require(
                request.origin in ("person", "relay", "recorder")
                and (request.origin == "recorder")
                == (filing.incident.origin == "recorder")
                and request.instruction is None
                and not request.use
            )
            if request.source is not None:
                source = store.check_current(_check(request.source, d.VersionRef))
                require(
                    not source.gaps
                    and source.version == request.source
                    and source.provenance is not None
                    and source.provenance.source_id == filing.incident.source
                    and source.provenance.source == filing.incident.origin
                    and (
                        filing.incident.origin != "person"
                        or source.provenance.role == "person"
                    ),
                    "correction_source",
                )
            return record_miss(store, filing, verifier=verifier)
        if (
            request.origin
            in ("agent", "continuation", "quote", "hook", "tool", "recorder")
            or request.source is None
        ):
            require(not request.use and request.instruction is None)
            return Result("report", "no-instruction-change", "record_if_verified")
        require(request.origin in ("person", "relay"))
        pin = _check(request.source, d.VersionRef)
        view = store.check_current(pin)
        if view.gaps:
            return _unknown(History(None, reason=view.gaps[0]))
        if view.status == "invalidated":
            fate = pinned.bound_fate(pin, view)
            if fate is None:
                raise HarnessError("correction_source")
            if fate.interruption:
                reason = fate.interruption.cause
            elif pinned.scope_ended(pin, fate):
                if fate.first is None:
                    reason = "expired"
                else:
                    reason = "superseded-grant" if request.use else "already-replaced"
            else:
                reason = "stale"
            if request.use:
                return Result("hold", reason, "refresh_scope")
            return Result("report", reason)
        change = intake.identify_change(
            view,
            origin=request.origin,
            resolve_original=resolve_original,
            invariant=None,
        )
        if change.verdict == "hold":
            return Result("hold", change.reason)
        if change.change != pin:
            require(
                not request.use and request.instruction is None, "decision_authority"
            )
            return Result("report", "no-instruction-change", "record_if_verified")
        if request.use:
            # This result establishes only the freshness of the instruction.
            # It grants no operation, which always needs its own 2C check.
            require(
                view.version == pin
                and type(view.record) is d.Scope
                and verifier is not None,
                "decision_authority",
            )
            assert isinstance(view.record, d.Scope) and verifier is not None
            require(type(request.run) is str and len(request.run) == 64)
            assert request.run is not None
            require(
                verifier.verify(
                    pin,
                    actor=view.record.actor,
                    role=view.record.role,
                    action=pin.ref.key.action,
                    target=scope.target_set_id(tuple(view.record.effective)),
                    run=request.run,
                )
                is True,
                "decision_authority",
            )
            current = store.check_current(pin)
            require(
                current.status == "current"
                and current.version == pin
                and not current.gaps,
                "decision_conflict",
            )
            return Result("allow", "current-instruction")
        if request.instruction is None:
            return Result("report", "no-instruction-change", "record_if_verified")
        instruction = request.instruction
        require(
            type(instruction) is scope.Instruction
            and type(request.current) is intake.IntakeResult
            and request.current.change == pin
            and request.current.scope == pin
        )
        assert request.current is not None
        plan = scope.plan_scope(
            request.current, request.previous, interpret=lambda: instruction
        )
        if plan.verdict != "allow":
            return Result(plan.verdict, plan.reason, plan=plan)
        require(plan.origin == pin and plan != request.previous, "decision_conflict")
        current = store.check_current(pin)
        require(
            current.status == "current" and current.version == pin and not current.gaps,
            "decision_conflict",
        )
        return Result(
            "report",
            "instruction-planned",
            "verify_scope",
            plan=plan,
            instruction_changed=True,
        )
    except Exception as exc:
        return _error(exc)


@dataclass(frozen=True, kw_only=True)
class Replay(Fact):
    occurrence: EventID
    held: d.VersionRef
    producer: Digest
    check: Digest
    revision: Digest
    before: Digest
    before_run: Digest
    run: Digest
    failed: bool
    prevented: bool
    control: bool
    context: Digest
    witness: Digest
    venue: d.Venue
    mode: d.Mode
    batch: Digest | None = None

    @property
    def digest(self) -> str:
        return _tag("replay", self.to_dict())


@dataclass(frozen=True, kw_only=True)
class Settlement(Fact):
    record: Recorded
    head: d.VersionRef
    authority: Authority
    owner: Digest
    producer: Digest
    previous: d.VersionRef | None = None
    correction: Digest | None = None
    regression: Digest | None = None
    replay: Replay | None = None
    # A separately authorized adjudication, never a withdrawal of the miss.
    recorded_in_error: Digest | None = None


@dataclass(frozen=True)
class Operation:
    request: scope.ScopeRequest | scope.LeadScopeRequest
    destinations: tuple[scope.Destination, ...]
    binding: premise.Binding | None = None
    approval: premise.Approval | None = None
    receipt: d.Receipt | None = None


@dataclass(frozen=True)
class Suite:
    plan: calibration.CalibrationPlan
    receipts: calibration.CalibrationReceipts


def _replayed(
    store: d.DecisionStore,
    request: Settlement,
    op: Operation,
    verifier: d.GrantVerifier,
    suite: Suite | None,
    runner: calibration.CalibrationVerifier | None,
) -> Result | None:
    replay = request.replay
    incident = request.record.filing.incident
    if replay is None:
        return Result("hold", "repeat-after-note", "replay_at_producer")
    if (
        replay.before == replay.revision
        or replay.producer != request.producer
        or not (replay.failed and replay.prevented and replay.control)
    ):
        return Result("hold", "unfixed-producer", "replay_at_producer")
    approval, receipt, binding = op.approval, op.receipt, op.binding
    if (
        type(approval) is not premise.Approval
        or type(receipt) is not d.Receipt
        or type(binding) is not premise.Binding
    ):
        return Result("hold", "missing_clearance", "resolve_premise")
    require(
        "repeated" in binding.risk.signals
        and premise.classify_risk(binding.risk).material
        and replay.occurrence == request.record.version.event_id
        and replay.check == incident.check
        and replay.held == approval.held
        and replay.revision == binding.revision
        and (replay.venue, replay.mode) == (approval.venue, approval.mode)
        and replay.run not in (replay.before_run, incident.run, binding.run)
        and binding.evidence == replay.digest,
        "correction_replay",
    )
    if replay.batch is not None or suite is not None:
        require(type(suite) is Suite and replay.batch is not None, "correction_suite")
        assert suite is not None
        evaluated = calibration.check_calibration(
            suite.plan, suite.receipts, verifier=runner, clock=store.clock
        )
        if evaluated.verdict != "allow":
            return Result("hold", evaluated.reason, evaluated.next_step)
        matching = {
            pair.key
            for pair in suite.plan.comparisons
            if pair.after.producer == replay.producer
            and pair.after.binding.run == replay.run
            and pair.before.binding.run == replay.before_run
        }
        require(
            evaluated.proof is not None
            and evaluated.proof.batch == replay.batch
            and suite.plan.integrated == replay.revision
            and suite.plan.scope == binding.scope
            and any(
                row.comparison in matching
                and row.check == incident.check
                and row.requirement == incident.rule.identity
                for row in suite.plan.obligations
            ),
            "correction_suite",
        )
    decision = premise.check_current_premise(
        store,
        op.request,
        op.destinations,
        binding,
        version=receipt.version,
        approval=approval,
        verifier=verifier,
        covered=True,
        release_receipt=receipt,
    )
    if decision.verdict != "allow":
        return Result("hold", decision.reason, decision.remedy)
    return None


def check_closure(
    store: d.DecisionStore,
    request: Settlement,
    operation: Operation,
    *,
    verifier: d.GrantVerifier | None,
    suite: Suite | None = None,
    runner: calibration.CalibrationVerifier | None = None,
    settle: bool = False,
) -> Result:
    """Check the selected occurrence only. If requested, condition its disposition
    on both class counters, the fresh grant and the operation's evidence.
    An independently attested prior receipt is historical, not a current grant.
    """
    try:
        _check(request, Settlement)
        require(type(operation) is Operation and type(settle) is bool)
        saved, auth = request.record, request.authority
        _validate_record(saved)
        miss = saved.filing.incident
        key = miss.key
        _stream(store, key)
        require(
            auth.actor != miss.actor and auth.run != miss.run and verifier is not None,
            "decision_authority",
        )
        assert verifier is not None
        error = request.recorded_in_error is not None
        _authorize(store, verifier, auth, "adjudicate" if error else "close", request)
        counts = _read(store, key)
        closed = _read(store, key, dispositions=True)
        if counts.count is None:
            return _unknown(counts)
        if closed.count is None:
            return _unknown(closed)
        if (
            closed.version
            and closed.count <= counts.count
            and closed.version.event_id == _tag("settle", miss.occurrence)[:32]
        ):
            return Result(
                "report", "already-settled", count=counts.count, settled=closed.count
            )
        require(
            counts.version == request.head
            and closed.version == request.previous
            and 0 < saved.version.revision <= counts.count
            and saved.version.position <= request.head.position
            and (
                saved.version.revision != counts.count or saved.version == request.head
            )
            and closed.count < counts.count,
            "decision_conflict",
        )
        action = scope.check_current_scope(
            store, operation.request, operation.destinations, verifier=verifier
        )
        if action.verdict != "allow" or action.scope is None:
            return Result("hold", action.reason or "scope", action.remedy)
        require(
            any(
                dest.action == key.action and dest.target == miss.target
                for dest in operation.destinations
            ),
            "correction_target",
        )
        current = operation.request
        pins = [auth.scope, *current.intake.sources]
        if isinstance(current, scope.ScopeRequest):
            pins.append(current.assignment_version)
            route = current.assignment
        else:
            route = current
        leadership = route.routes.lookup(store.tenant, route.environment, store.project)
        require(leadership is not None, "decision_conflict")
        assert leadership is not None
        pins.append(leadership.leadership)
        if not error:
            if not request.correction or not request.regression:
                return Result("hold", "correct-and-test", "supply_regression")
            if saved.version.revision > 1:
                refused = _replayed(store, request, operation, verifier, suite, runner)
                if refused:
                    return refused
                assert operation.approval and operation.receipt and operation.binding
                pins.extend(
                    (
                        operation.approval.proof,
                        operation.receipt.version,
                        operation.binding.assignment_version,
                    )
                )
            else:
                require(request.replay is None and suite is None, "correction_replay")
        else:
            require(
                request.replay is None
                and suite is None
                and request.correction is None
                and request.regression is None,
                "correction_adjudication",
            )
        # No authority call or network operation while the store lock is held.
        pins = list(dict.fromkeys(pins))
        last = store.check_many((*pins, request.head))
        require(
            len(last) == len(pins) + 1
            and _history(last[-1], key.family()) == counts
            and all(
                type(v) is d.View
                and v.status == "current"
                and v.gaps == ()
                and v.version == pin
                and v.invalidation is None
                and v.provenance is not None
                and v.provenance.source != "file"
                and v.record is not None
                and v.record.kind == pin.ref.kind
                and type(v.sequence) is int
                for pin, v in zip(pins, last[:-1], strict=True)
            ),
            "decision_conflict",
        )
        _live(store, auth)
        if not settle:
            # With one disposition we know its identity. With more, the head
            # cannot say which earlier occurrences already have a disposition.
            if (
                closed.count > 1
                and closed.version
                and saved.version.position < closed.version.position
            ):
                return Result(
                    "report",
                    "class-only",
                    count=counts.count,
                    settled=closed.count,
                    summary="These totals describe the class. Only a settlement attempt can tell whether this earlier mistake is already settled.",
                )
            return Result("allow", "eligible", count=counts.count, settled=closed.count)
        event = _claim(saved.filing, closed.count + 1, resolution=request)
        try:
            receipt = store.append(
                event,
                expected_revision=closed.count,
                preconditions=(
                    *((pin.ref.family, pin.revision) for pin in pins),
                    # The count survives the grant that recorded the last miss.
                    (request.head.ref.family, request.head.revision, "unchanged"),
                ),
            )
        except HarnessError as exc:
            if exc.code != "decision_event_reused":
                raise
            confirmed = _confirm_reuse(store, key, closed, dispositions=True)
            if isinstance(confirmed, Result):
                return confirmed
            require(
                confirmed.count is not None and confirmed.count <= counts.count,
                "decision_conflict",
            )
            return Result(
                "report", "already-settled", count=counts.count, settled=confirmed.count
            )
        if receipt.replayed:
            return Result("report", "already-settled", receipt=receipt)
        return Result(
            "allow",
            "settled",
            recorded=saved,
            receipt=receipt,
            count=counts.count,
            settled=receipt.version.revision,
        )
    except Exception as exc:
        return _error(exc)


@dataclass(frozen=True)
class Entry:
    key: ClassKey
    count: int
    targets: frozenset[str]
    owner: str
    check: str
    proposal: str | None
    settled: int | None


@dataclass(frozen=True)
class Summary:
    verdict: Literal["report", "hold"]
    entries: tuple[Entry, ...] = ()
    reason: str | None = None


def correction_digest(changes: tuple[Result, ...]) -> Summary:
    """Fold a trusted recorder's changed page, never a scan of the journal.
    The recipient upserts by key and unions the target deltas across pages.
    This value-free projection grants no authority.
    """
    try:
        require(type(changes) is tuple)
        grouped: dict[ClassKey, Entry] = {}
        targets: dict[ClassKey, set[str]] = {}
        seen: dict[tuple[d.Family, int], d.VersionRef] = {}
        for change in changes:
            require(type(change) is Result)
            if change.verdict == "report" and change.reason in (
                "duplicate",
                "already-settled",
                "no-instruction-change",
            ):
                continue
            record = change.recorded
            require(
                change.verdict == "allow"
                and type(record) is Recorded
                and type(change.receipt) is d.Receipt
            )
            assert record is not None and change.receipt is not None
            _validate_record(record)
            pin = _check(change.receipt.version, d.VersionRef)
            require(change.receipt.replayed is False)
            incident = record.filing.incident
            key = incident.key
            resolved = change.reason == "settled"
            require(
                type(change.count) is int
                and change.count >= record.version.revision
                and pin.ref.family == key.family(dispositions=resolved)
                and (
                    resolved
                    or (
                        change.reason is None
                        and change.settled is None
                        and pin == record.version
                        and change.count == pin.revision
                    )
                )
                and (
                    not resolved
                    or type(change.settled) is int
                    and pin.event_id == _tag("settle", incident.occurrence)[:32]
                    and change.settled == pin.revision <= change.count
                )
            )
            assert change.count is not None
            require(
                seen.setdefault((pin.ref.family, pin.revision), pin) == pin,
                "decision_conflict",
            )
            prev = grouped.get(key)
            count = max(change.count, prev.count if prev else 0)
            targets.setdefault(key, set()).add(incident.target)
            use_previous = prev is not None and (
                prev.count > change.count or resolved and prev.count == change.count
            )
            owner = (
                prev.owner
                if prev and use_previous
                else incident.owner or record.filing.authority.lead
            )
            check = prev.check if prev and use_previous else incident.check
            closed = max(change.settled or 0, prev.settled or 0 if prev else 0)
            grouped[key] = Entry(
                key,
                count,
                frozenset(),
                owner,
                check,
                _tag("prevention", key.parts) if count > 1 else None,
                closed or None,
            )
        return Summary(
            "report",
            tuple(
                Entry(
                    entry.key,
                    entry.count,
                    frozenset(targets[key]),
                    entry.owner,
                    entry.check,
                    entry.proposal,
                    entry.settled,
                )
                for key, entry in grouped.items()
            ),
        )
    except Exception as exc:
        return Summary("hold", reason=_error(exc).reason)


def read_history(
    store: d.DecisionStore, key: ClassKey, *, dispositions: bool = False
) -> History:
    """Advisory counter only. Unknown history cannot clear an obligation."""
    try:
        _check(key, ClassKey)
        require(type(dispositions) is bool)
        return _read(store, key, dispositions=dispositions)
    except Exception as exc:
        return History(None, reason=_error(exc).reason)
