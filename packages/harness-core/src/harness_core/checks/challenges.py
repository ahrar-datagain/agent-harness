"""Check the evidence selected by the receiver before the protected operation.

Only the operation adapter chooses the boundary and supplies the original effect
of the same pending action. The receiver authenticates the complete selection,
including original bodies, execution identities, ranking and any carry across
runs. Only Submission comes from the author. A verdict grants no authority.
"""

from collections.abc import Callable
from dataclasses import dataclass, replace

from harness_core import decisions as d
from harness_core import leak, skills
from harness_core.checks import claims, intake, premise
from harness_core.checks.premise import PremiseResult
from harness_core.decisions.model import Digest, Fact
from harness_core.errors import HarnessError


@dataclass(frozen=True, slots=True)
class Routine:
    kind: str


@dataclass(frozen=True, kw_only=True)
class Decision:
    request: premise.Request
    destinations: premise.Destinations
    binding: premise.Binding
    version: d.VersionRef | None
    approval: premise.Approval | None
    covered: bool
    release_receipt: d.Receipt | None = None
    claim: d.VersionRef | None = None
    effect: d.VersionRef | None = None


@dataclass(frozen=True)
class Evidence(Fact):
    """Actual is the normalized result digest, independent of the run's raw log."""

    decision: d.VersionRef
    probe: d.VersionRef
    source: Digest
    content: Digest
    actual: Digest
    revision: Digest
    question: Digest
    checkpoint: Digest


@dataclass(frozen=True)
class Reread(Fact):
    evidence: Evidence
    actor: Digest
    run: Digest
    observation: d.VersionRef


@dataclass(frozen=True)
class Link:
    """One authenticated predecessor per carried record or revised answer."""

    current: d.VersionRef
    original: d.VersionRef
    body: d.PremiseCheckpoint | d.Observation
    run: str


@dataclass(frozen=True, kw_only=True)
class Exchange:
    request: claims.ClaimRequest
    submission: claims.Submission
    selected: claims.Pins
    sources: tuple[Evidence, ...]
    riskiest: d.VersionRef
    retest: Reread | None
    links: tuple[Link, ...] = ()


class _Refusal(Exception):
    def __init__(self, reason: str):
        self.reason = reason


def _require(condition: bool, reason: str = "unanchored") -> None:
    if not condition:
        raise _Refusal(reason)


def _belongs(pin: d.VersionRef, parent: d.VersionRef, *, renewed: bool = False) -> bool:
    key, scope = pin.ref.key, parent.ref.key
    return (key.tenant, key.project, key.unit, key.action) == (
        scope.tenant,
        scope.project,
        scope.unit,
        scope.action,
    ) and (renewed or key.scope_revision == scope.scope_revision)


def _decision(
    store: d.DecisionStore, step: Decision, verifier: d.GrantVerifier | None
) -> PremiseResult:
    # 2E already proves question < proof < approval, including all scope checks.
    result = premise.check_current_premise(
        store,
        step.request,
        step.destinations,
        step.binding,
        version=step.version,
        approval=step.approval,
        verifier=verifier,
        covered=step.covered,
        release_receipt=step.release_receipt,
        claim=step.claim,
    )
    _require(type(result) is PremiseResult, "unavailable")
    if result.verdict == "allow" and step.effect is not None:
        effect = step.effect
        _require(
            type(effect) is d.VersionRef
            and effect.ref.kind == "observation"
            and _belongs(effect, step.binding.scope),
            "binding",
        )
        if step.version is not None:
            _require(step.version.position < effect.position, "late")
    return result


def _observation(
    view: d.View,
    parent: d.VersionRef,
    run: str,
    role: d.Role,
    release: str,
    body: d.PremiseCheckpoint,
) -> None:
    record = view.record
    _require(
        type(record) is d.Observation
        and record.parent == parent
        and record.subject == "evidence"
        and record.role == role
        and record.release_id == release
        and view.provenance is not None
        and view.provenance.source == "recorder"
        and view.provenance.run == run
        and record.outcome is d.ObservationStatus.OK
        and not record.gaps
        and record.coverage.expected == record.coverage.observed > 0
        and record.coverage.inventory == body.expected
        and record.coverage.result == body.actual
    )


def _adverse(*changes: d.PinChange | None) -> str | None:
    causes = {c.cause for c in changes if c is not None and c.cause != "replaced"}
    if "withdrawn" in causes:
        return "revoked"
    if "failed" in causes:
        return "failed"
    return None


def _origin(link: Link, view: d.View) -> d.PinFate:
    """Authenticate the exact historical event named by the link."""
    fate = view.fate
    if fate is None or fate.pin != link.original:
        raise _Refusal("unanchored")
    original = fate.original
    _require(
        original.ref == link.original.ref
        and original.event_id == link.original.event_id
        and original.body == link.body
        and original.provenance.source == "recorder"
        and original.provenance.run == link.run
        and len(fate.parents) == 1
        and fate.parents[0].pin == link.body.parent
    )
    return fate


def _ended_scope(scope: d.VersionRef, grant: d.View) -> None:
    """Require ordinary expiry or uninterrupted renewal through 4A's shared rule."""
    _require(not grant.gaps and grant.unproved is None)
    if claims.scope_ended(scope, grant):
        return
    fate = grant.fate
    if scope.ref.kind == "scope" and (
        grant.record is None
        or (
            fate is not None
            and fate.pin == scope
            and isinstance(fate.original.body, d.Scope)
            and _adverse(fate.interruption) == "revoked"
        )
    ):
        raise _Refusal("revoked")
    raise _Refusal("unanchored")


def _carried(
    link: Link, fate: d.PinFate, record: d.Record | None, observed: d.View
) -> None:
    """Require clean history from the authenticated original to the named target record."""
    pin, body = link.original, link.body
    if not isinstance(record, d.Observation | d.PremiseCheckpoint):
        raise _Refusal("unanchored")
    _require(replace(body, parent=record.parent) == record)
    if reason := _adverse(fate.interruption):
        raise _Refusal(reason)
    _require(observed.record is not None, "revoked")
    if pin.ref.family == link.current.ref.family:
        _require(
            observed.version == link.current
            and observed.record == record
            and fate.first is not None
            and fate.worst is not None
            and fate.worst.cause == "replaced"
            and fate.witness("repeat") is not None
            and all(kind == "repeat" for kind, _ in fate.witnesses)
        )
    else:
        _require(
            link.current.revision == 1
            and body.parent != record.parent
            and observed.version == pin
            and observed.record == body
            and fate.first is None
            and fate.worst is None
            and not fate.witnesses
        )


def _revised(
    previous: Link,
    fate: d.PinFate,
    observed: d.View,
    answer: d.VersionRef,
    head: d.View,
    probe: d.VersionRef,
    body: d.PremiseCheckpoint,
) -> None:
    """Require this answer as the first clean successor of the authenticated earlier disposition."""
    old = previous.body
    if reason := _adverse(fate.worst, fate.dependency):
        raise _Refusal(reason)
    _require(
        type(old) is d.PremiseCheckpoint
        and previous.original.ref.family == answer.ref.family
        and previous.original.position < probe.position
        and observed.version == head.version
        and fate.first is not None
        and fate.first.version == answer
        and fate.first.cause == "replaced"
        and fate.worst is not None
        and fate.worst.cause == "replaced"
        and old.next_action == body.next_action
        and old.phase == body.phase
        and old.release_id == body.release_id
        and old.actual != body.actual
        and (
            (
                old.verdict == "REFUTED"
                and old.action_taken in ("withdraw", "hold", "revise")
                and (old.premise, old.source, old.source_digest)
                != (body.premise, body.source, body.source_digest)
            )
            or (
                old.verdict == "UNPROVEN"
                and old.action_taken in ("hold", "withdraw")
                and (
                    old.counterexample == body.counterexample
                    or (old.premise, old.source, old.source_digest)
                    != (body.premise, body.source, body.source_digest)
                )
            )
        )
    )


def _order(
    item: Exchange,
    effect: d.VersionRef,
    views: claims.Snapshot,
    sender: intake.IntakeRequest,
    history: claims.Snapshot,
) -> None:
    # Each pin has its own origin. Carrying a probe says nothing about when
    # the corresponding answer or any other part of the trail was recorded.
    pins = tuple(p for s in item.sources for p in (s.probe, s.decision)) + (effect,)
    originals = {p: p for p in pins}
    _require(len({p.position for p in pins}) == len(pins), "checklist-only")
    revisions: dict[d.VersionRef, tuple[Link, d.PinFate, d.View]] = {}
    carries: dict[d.VersionRef, tuple[Link, d.PinFate, d.View]] = {}
    for link in item.links:
        pin, body = link.original, link.body
        view = history[pin]
        _require(
            body.kind == pin.ref.kind == link.current.ref.kind
            and body.parent.position < pin.position < link.current.position
            and _belongs(pin, link.current, renewed=True)
            and _belongs(pin, body.parent)
            and view.status == "invalidated"
            and not view.gaps
            and view.unproved is None
        )
        fate = _origin(link, view)
        if body.parent != sender.scope:
            _ended_scope(body.parent, history[body.parent])
        if type(body) is d.PremiseCheckpoint and body.action_taken != "proceed":
            _require(link.current not in revisions)
            revisions[link.current] = (link, fate, view)
        else:
            _require(body.parent != sender.scope and link.current not in carries)
            carries[link.current] = (link, fate, view)

    for p in pins:
        cur = p
        cur_body = views[p].record
        while cur in carries:
            link, fate, view = carries.pop(cur)
            _carried(link, fate, cur_body, view)
            cur = link.original
            cur_body = link.body
        originals[p] = cur
    _require(not carries)

    _require(
        len({p.position for p in originals.values()}) == len(pins), "checklist-only"
    )
    last = 0
    for source in item.sources:
        probe, answer = originals[source.probe], originals[source.decision]
        _require(probe.position < answer.position < originals[effect].position, "late")
        _require(last < answer.position, "decision_order")
        last = answer.position
        if answer.revision == 1:
            continue
        if answer not in revisions:
            raise _Refusal("unanchored")
        previous, prior_fate, prior_view = revisions.pop(answer)
        head = views[answer] if answer == source.decision else history[answer]
        body = views[source.decision].record
        if type(body) is not d.PremiseCheckpoint:
            raise _Refusal("unanchored")
        _revised(previous, prior_fate, prior_view, answer, head, probe, body)
    _require(not revisions)


def _evaluate(
    item: Exchange,
    sender: intake.IntakeRequest,
    effect: d.VersionRef,
    pins: claims.Pins,
    audit: claims.Pins,
    result: claims.ClaimResult,
) -> None:
    request = item.request
    form = sender.formal
    if form is None:
        raise _Refusal("missing_formal")
    _require(len(result.dependencies) == len(pins))
    views = dict(zip(pins, result.dependencies, strict=True))
    for pin, view in zip(pins, result.dependencies, strict=True):
        _require(
            type(view) is d.View
            and view.version == pin
            and view.status == "current"
            and not view.gaps
            and view.unproved is None
            and view.invalidation is None
            and view.provenance is not None
        )
    _require(
        item.selected == form.decisions
        and len(set(item.selected)) == 3
        and item.riskiest in item.selected
    )
    _require(len(item.sources) == 3)
    _require(
        len({s.probe for s in item.sources}) == 3,
        "checklist-only",
    )
    _require(tuple(s.decision for s in item.sources) == item.selected)
    primary = next(row for row in item.submission.rows if row.pin == form.claim)
    answers: set[d.PremiseCheckpoint] = set()
    for source in item.sources:
        body = views[source.decision].record
        if type(body) is not d.PremiseCheckpoint:
            raise _Refusal("unanchored")
        _require(body not in answers, "checklist-only")
        answers.add(body)
        probe = views[source.probe]
        obs = probe.record
        _require(
            source.checkpoint == premise.checkpoint_digest(body)
            and source.revision == primary.key.revision
            and source.question == body.counterexample
            and source.source == body.source
            and source.content == body.source_digest
            and source.actual == body.actual
            and _belongs(source.probe, sender.scope)
            and sender.scope.position < source.probe.position
            and type(obs) is d.Observation
            and (obs.runtime, obs.venue, obs.mode)
            == (sender.runtime, sender.venue, sender.mode)
        )
        _observation(
            probe, sender.scope, sender.run, sender.role, sender.release_id, body
        )
    _require(len(audit) == len(result.history))
    history = dict(zip(audit, result.history, strict=True))
    _order(item, effect, views, sender, history)
    if request.boundary == "acceptance":
        own = item.retest
        if own is None or request.scope is None:
            raise _Refusal("retest")
        risky = item.sources[item.selected.index(item.riskiest)]
        _require(
            own.evidence == risky
            and own.actor == request.actor != sender.actor
            and own.run == request.run != sender.run
            and _belongs(own.observation, request.scope)
            and max(form.claim.position, request.scope.position)
            < own.observation.position,
            "retest",
        )
        answer = views[risky.decision].record
        if type(answer) is not d.PremiseCheckpoint:
            raise _Refusal("retest")
        _observation(
            views[own.observation],
            request.scope,
            request.run,
            request.role,
            request.release_id,
            answer,
        )


def check_challenges(
    store: d.DecisionStore,
    step: Routine | Decision | Exchange,
    *,
    grant_verifier: d.GrantVerifier | None = None,
    verify: Callable[[Exchange], object] | None = None,
    rules: leak.Ruleset | None = None,
    resolver: claims.Resolver | None = None,
    verifier: claims.ClaimVerifier | None = None,
    presence: skills.Report | None = None,
) -> PremiseResult:
    """Verify the actual pending operation once. Do not retain a reusable grant."""
    try:
        if type(step) is Routine:
            _require(
                type(step.kind) is str
                and step.kind in ("update", "question", "progress", "commit"),
                "boundary",
            )
            return PremiseResult("allow")
        if type(step) is Decision:
            return _decision(store, step, grant_verifier)
        if type(step) is not Exchange:
            raise _Refusal("boundary")
        request = step.request
        if type(request) is not claims.ClaimRequest or request.boundary not in (
            "handoff",
            "acceptance",
        ):
            raise _Refusal("boundary")
        sender = request.intake
        if (
            type(sender) is not intake.IntakeRequest
            or sender.boundary != "handoff"
            or sender.effect is None
            or sender.formal is None
        ):
            raise _Refusal("missing_formal")
        _require(
            type(step.sources) is tuple
            and all(type(s) is Evidence for s in step.sources)
            and type(step.links) is tuple
            and all(
                type(link) is Link
                and type(link.current) is d.VersionRef
                and type(link.original) is d.VersionRef
                and link.original != link.current
                and type(link.body) in (d.PremiseCheckpoint, d.Observation)
                and type(link.run) is str
                for link in step.links
            )
            and type(step.selected) is tuple
            and all(type(pin) is d.VersionRef for pin in step.selected)
            and type(step.riskiest) is d.VersionRef
            and (step.retest is None or type(step.retest) is Reread)
        )
        if request.boundary == "handoff":
            _require(step.retest is None, "boundary")
        _require(verify is not None and verify(step) is True, "authority")
        pins = (
            *sender.formal.decisions,
            sender.effect,
            *(s.probe for s in step.sources),
        )
        if step.retest is not None:
            pins += (step.retest.observation,)
        # Old assignments are history, never dependencies of a live claim.
        scopes = dict.fromkeys(
            link.body.parent for link in step.links if link.body.parent != sender.scope
        )
        audit = (*(link.original for link in step.links), *scopes)
        result = claims.check_claims(
            store,
            request,
            step.submission,
            rules=rules,
            resolver=resolver,
            verifier=verifier,
            grant_verifier=grant_verifier,
            presence=presence,
            dependencies=pins,
            history=audit,
        )
        if type(result) is not claims.ClaimResult:
            raise _Refusal("unavailable")
        if result.verdict == "hold":
            remedy = result.remedy
            if request.boundary == "acceptance" and result.reason in (
                "revoked",
                "missing",
                "wrong_source",
                "watch",
                "late",
            ):
                remedy = "inspect_effects"
            reason = (
                "missing-three" if result.reason == "missing_three" else result.reason
            )
            return PremiseResult("hold", reason, remedy)
        _require(
            result.verdict == "report"
            or result.verdict == "allow"
            and result.status == "complete"
            and result.proof is not None
            and result.proof.scope == request.scope
            and result.proof.run == request.run
            and result.proof.workflow == request.workflow
            and result.proof.release_id == request.release_id
            and result.proof.required == request.required
            and not result.missing
            and set(pins) <= set(result.proof.pins)
        )
        _evaluate(step, sender, sender.effect, pins, audit, result)
        return PremiseResult(result.verdict, result.reason, result.remedy)
    except _Refusal as exc:
        return PremiseResult("hold", exc.reason, "inspect_effects")
    except HarnessError as exc:
        return PremiseResult("hold", exc.code, "inspect_effects")
    except Exception:
        return PremiseResult("hold", "unavailable", "inspect_effects")
