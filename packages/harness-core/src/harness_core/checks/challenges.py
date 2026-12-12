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


def _originals(
    links: tuple[Link, ...], history: tuple[d.View, ...]
) -> dict[d.VersionRef, Link]:
    _require(len(links) == len(history))
    origins: dict[d.VersionRef, Link] = {}
    for link, view in zip(links, history, strict=True):
        pin = link.original
        head = view.version
        _require(
            type(link.body) in (d.PremiseCheckpoint, d.Observation)
            and link.body.kind == pin.ref.kind == link.current.ref.kind
            and link.current not in origins
            and pin.position < link.current.position
            and _belongs(pin, link.current, renewed=True)
            and _belongs(pin, link.body.parent)
            and link.body.parent.position < pin.position
        )
        _require(
            type(view) is d.View
            and not view.gaps
            and head is not None
            and view.status in ("current", "invalidated", "held")
        )
        if head == pin:
            _require(
                view.record == link.body
                and view.provenance is not None
                and view.provenance.source == "recorder"
                and view.provenance.run == link.run
            )
        else:
            # OM-R may project a later family head. Only the authenticated link
            # establishes the old content, never the projected successor body.
            _require(
                head is not None
                and view.status == "invalidated"
                and head.ref.family == pin.ref.family
                and _belongs(head, pin, renewed=True)
                and head.position > pin.position
                and head.revision > pin.revision
            )
        origins[link.current] = link
    return origins


def _order(
    sources: tuple[Evidence, ...],
    effect: d.VersionRef,
    views: dict[d.VersionRef, d.View],
    sender: intake.IntakeRequest,
    origins: dict[d.VersionRef, Link],
) -> None:
    # A carried trail has one linked original for every probe, answer and effect.
    # A prior question in the same scope/run instead belongs to a revised answer.
    pins = tuple(p for s in sources for p in (s.probe, s.decision)) + (effect,)
    ordered = sorted(pins, key=lambda pin: pin.position)
    _require(len({p.position for p in pins}) == len(pins), "checklist-only")
    current = {pin: pin for pin in pins}
    scope, run = sender.scope, sender.run
    if any(link.run != run or link.body.parent != scope for link in origins.values()):
        original_scope = origins.get(effect)
        if original_scope is None:
            raise _Refusal("unanchored")
        original_run = original_scope.run
        parent = original_scope.body.parent
        for pin in pins:
            if pin not in origins:
                raise _Refusal("unanchored")
            link = origins.pop(pin)
            _require(
                link.body.parent == parent
                and link.run == original_run
                and replace(link.body, parent=scope) == views[pin].record
            )
            current[pin] = link.original
        scope, run = parent, original_run

    for source in sources:
        probe, answer = current[source.probe], current[source.decision]
        _require(
            source.probe.position < source.decision.position < effect.position
            and probe.position < answer.position < current[effect].position,
            "late",
        )
        if answer.revision == 1:
            continue
        if answer not in origins:
            raise _Refusal("unanchored")
        previous = origins.pop(answer)
        old = previous.body
        new = views[source.decision].record
        _require(
            type(old) is d.PremiseCheckpoint
            and type(new) is d.PremiseCheckpoint
            and previous.run == run
            and old.parent == scope
            and previous.original.ref.family == answer.ref.family
            and previous.original.revision + 1 == answer.revision
            and previous.original.position < probe.position
            and old.next_action == new.next_action
            and old.phase == new.phase
            and old.release_id == new.release_id
            and (
                (
                    old.verdict == "REFUTED"
                    and old.action_taken in ("withdraw", "revise")
                    and (old.premise, old.source, old.source_digest)
                    != (new.premise, new.source, new.source_digest)
                )
                or (
                    old.verdict == "UNPROVEN"
                    and old.action_taken == "hold"
                    and old.counterexample == new.counterexample
                )
            )
        )
    _require(not origins)
    positions = [current[p].position for p in ordered]
    _require(all(a < b for a, b in zip(positions, positions[1:])), "decision_order")


def _evaluate(
    item: Exchange,
    sender: intake.IntakeRequest,
    effect: d.VersionRef,
    pins: claims.Pins,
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
    _order(item.sources, effect, views, sender, _originals(item.links, result.history))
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
            and all(type(link) is Link for link in step.links)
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
            history=tuple(link.original for link in step.links),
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
            return PremiseResult("hold", result.reason, remedy)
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
        _evaluate(step, sender, sender.effect, pins, result)
        return PremiseResult(result.verdict, result.reason, result.remedy)
    except _Refusal as exc:
        return PremiseResult("hold", exc.reason, "inspect_effects")
    except HarnessError as exc:
        return PremiseResult("hold", exc.code, "inspect_effects")
    except Exception:
        return PremiseResult("hold", "unavailable", "inspect_effects")
