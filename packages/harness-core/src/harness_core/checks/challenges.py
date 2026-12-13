"""Check the evidence selected by the receiver before the protected operation.

Only the operation adapter chooses the boundary and supplies the original effect
of the same pending action. The receiver authenticates the complete selection,
including original bodies, execution identities, ranking and any carry across
runs. Only Submission comes from the author. A verdict grants no authority.
"""

from collections.abc import Callable
from dataclasses import dataclass

from harness_core import decisions as d
from harness_core import leak, skills
from harness_core.checks import claims, intake, premise
from harness_core.checks.premise import PremiseResult
from harness_core.decisions import contract as _store_contract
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
    def __init__(self, reason: str, remedy: str = "inspect_effects"):
        self.reason = reason
        self.remedy = remedy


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


def _observation_ok(
    view: d.View,
    parent: d.VersionRef,
    run: str,
    role: d.Role,
    release: str,
    body: d.PremiseCheckpoint,
) -> bool:
    record = view.record
    return (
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


_PRIORITY: dict[str, int] = {
    "revoked": 40,
    "failed": 30,
    "unanchored": 20,
    "checklist-only": 15,
    "late": 10,
    "decision_order": 5,
    "retest": 1,
}


def _pin_order(
    pin: d.VersionRef,
) -> tuple[int, str, str, str, str, int, str, str, str, int, str]:
    k = pin.ref.key
    return (
        pin.position,
        k.tenant,
        k.project,
        k.unit,
        k.action,
        k.scope_revision,
        k.input_digest,
        pin.ref.kind,
        pin.ref.record_id,
        pin.revision,
        pin.event_id,
    )


def _repeat(prior: d.Event, body: d.Record, origin: d.Provenance) -> bool:
    """One shared step rule: only the recorder's run and single parent may differ.

    Switch to the store's public classifier name once exposed by OM-R2.
    """
    return _store_contract.classify(body, origin, prior) == "repeat"


def _adverse(*changes: d.PinChange | None) -> str | None:
    causes = {c.cause for c in changes if c is not None and c.cause != "replaced"}
    if "withdrawn" in causes:
        return "revoked"
    if "failed" in causes:
        return "failed"
    return None


def _link_origin(link: Link, view: d.View) -> tuple[d.PinFate | None, bool]:
    """Authenticate the exact historical event named by the link without losing fate."""
    fate = view.fate
    if fate is None or fate.pin != link.original:
        return None, False
    original = fate.original
    ok = (
        original.ref == link.original.ref
        and original.event_id == link.original.event_id
        and original.body == link.body
        and original.provenance.source == "recorder"
        and original.provenance.run == link.run
        and len(fate.parents) == 1
        and fate.parents[0].pin == link.body.parent
    )
    return fate, ok


def _scope_fault(scope: d.VersionRef, grant: d.View) -> str | None:
    """Classify an ended grant through 4A's shared rule without masking earlier faults."""
    unproved = grant.unproved is not None
    if not unproved and not grant.gaps and claims.scope_ended(scope, grant):
        return None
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
        return "revoked"
    if (
        scope.ref.kind == "scope"
        and fate is not None
        and fate.pin == scope
        and isinstance(fate.original.body, d.Scope)
        and _adverse(fate.interruption) == "failed"
    ):
        return "failed"
    return "unanchored"


def _carried(
    link: Link,
    fate: d.PinFate | None,
    observed: d.View,
    target_view: d.View | None,
    target_body: d.Record | None,
    target_prov: d.Provenance | None,
    faults: set[str],
) -> None:
    """Verify one carry step (r -> r+1 in same family, or -> rev 1 across families)."""
    pin = link.original
    if observed.gaps or observed.unproved is not None:
        faults.add("unanchored")
    if fate is None:
        faults.add("unanchored")
        return
    if reason := _adverse(fate.interruption):
        faults.add(reason)
    if observed.record is None:
        faults.add("revoked")
    if (
        not isinstance(target_body, d.Observation | d.PremiseCheckpoint)
        or target_prov is None
        or not _repeat(fate.original, target_body, target_prov)
    ):
        faults.add("unanchored")
    if pin.ref.family == link.current.ref.family:
        if not (
            link.current.revision == pin.revision + 1
            and target_view is not None
            and observed.version == target_view.version
            and fate.first is not None
            and fate.first.version == link.current
            and fate.first.cause == "replaced"
            and fate.worst is not None
            and fate.worst.cause == "replaced"
            and fate.witness("repeat") is not None
            and all(kind == "repeat" for kind, _ in fate.witnesses)
        ):
            faults.add("unanchored")
    elif not (
        link.current.revision == 1
        and observed.version == pin
        and observed.record == fate.original.body
        and fate.first is None
        and fate.worst is None
        and not fate.witnesses
    ):
        faults.add("unanchored")


def _revised(
    previous: Link,
    fate: d.PinFate,
    observed: d.View,
    answer: d.VersionRef,
    head: d.View,
    probe: d.VersionRef,
    body: d.PremiseCheckpoint,
    faults: set[str],
) -> None:
    """Require this answer as the first clean successor of the authenticated earlier disposition."""
    old = previous.body
    if reason := _adverse(fate.worst, fate.dependency):
        faults.add(reason)
    if not (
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
    ):
        faults.add("unanchored")


type _LinkEntry = tuple[int, Link, d.PinFate | None, d.View | None, bool]


def _is_correction(
    link: Link,
    dest: d.VersionRef,
    dest_body: d.Record | None,
    from_answer: bool,
    incoming: dict[d.VersionRef, list[_LinkEntry]],
) -> bool:
    """Identify a terminal D-13 correction link by relation to its approved successor."""
    return (
        from_answer
        and link.original != dest
        and type(dest_body) is d.PremiseCheckpoint
        and dest_body.action_taken == "proceed"
        and type(link.body) is d.PremiseCheckpoint
        and link.body.action_taken != "proceed"
        and link.original not in incoming
        and link.original.ref.family == dest.ref.family
        and link.original.revision < dest.revision
    )


def _order(
    item: Exchange,
    effect: d.VersionRef,
    views: claims.Snapshot,
    sender: intake.IntakeRequest,
    history: claims.Snapshot,
    faults: set[str],
) -> None:
    # MAP_CARRY.md Revision 2b: one-step links in one unified incoming table,
    # iterative once-per-edge traversal over all candidate paths connected to
    # P_live, original-revision anchoring, and global fault collection.
    live_pins = tuple(p for s in item.sources for p in (s.probe, s.decision)) + (
        effect,
    )
    live_answers = {s.decision for s in item.sources}
    if len({p.position for p in live_pins}) != len(live_pins):
        faults.add("checklist-only")

    def node_info(
        pin: d.VersionRef,
    ) -> tuple[d.View | None, d.Record | None, d.Provenance | None]:
        if pin in views:
            v = views[pin]
            return v, v.record, v.provenance
        if pin in history:
            v = history[pin]
            if v.fate is not None and v.fate.pin == pin:
                raw = v.fate.original.body
                body: d.Record | None = (
                    raw
                    if isinstance(raw, d.Observation | d.PremiseCheckpoint)
                    else None
                )
                return v, body, v.fate.original.provenance
            return v, None, None
        return None, None, None

    incoming: dict[d.VersionRef, list[_LinkEntry]] = {}
    for idx, link in enumerate(item.links):
        pin, body = link.original, link.body
        view = history.get(pin) or views.get(pin)
        if view is None:
            fate, auth_ok = None, False
        else:
            fate, auth_ok = _link_origin(link, view)
        shape_ok = (
            view is not None
            and pin != link.current
            and body.kind == pin.ref.kind == link.current.ref.kind
            and body.parent.position < pin.position < link.current.position
            and _belongs(pin, link.current, renewed=True)
            and _belongs(pin, body.parent)
            and view.status == "invalidated"
            and not view.gaps
            and view.unproved is None
        )
        ok = auth_ok and shape_ok
        incoming.setdefault(link.current, []).append((idx, link, fate, view, ok))

    if any(len(entries) > 1 for entries in incoming.values()):
        faults.add("unanchored")

    # Phase 2: iterative connected-subgraph walk over ALL candidate incoming edges (O(L)).
    used_indices: set[int] = set()
    checked_carry: set[Link] = set()
    checked_rev: set[Link] = set()
    visited: set[tuple[d.VersionRef, bool]] = set()

    for p in live_pins:
        from_answer = p in live_answers
        work: list[d.VersionRef] = [p]
        while work:
            cur = work.pop()
            if (cur, from_answer) in visited:
                continue
            visited.add((cur, from_answer))
            cur_view, cur_body, cur_prov = node_info(cur)
            entries = incoming.get(cur, ())
            if len(entries) > 1:
                faults.add("unanchored")
            for idx, link, fate, view, link_ok in entries:
                used_indices.add(idx)
                if _is_correction(link, cur, cur_body, from_answer, incoming):
                    if link not in checked_rev:
                        checked_rev.add(link)
                        if not link_ok:
                            faults.add("unanchored")
                        if view is not None and view.unproved is not None:
                            faults.add("unanchored")
                        if link.body.parent != sender.scope:
                            if grant_view := history.get(link.body.parent):
                                if sc_fault := _scope_fault(
                                    link.body.parent, grant_view
                                ):
                                    faults.add(sc_fault)
                            else:
                                faults.add("unanchored")
                        if fate is not None:
                            if reason := _adverse(fate.worst, fate.dependency):
                                faults.add(reason)
                    continue

                if link not in checked_carry:
                    checked_carry.add(link)
                    if not link_ok:
                        faults.add("unanchored")
                    if link.body.parent == sender.scope:
                        faults.add("unanchored")
                    elif grant_view := history.get(link.body.parent):
                        if sc_fault := _scope_fault(link.body.parent, grant_view):
                            faults.add(sc_fault)
                    else:
                        faults.add("unanchored")
                    if view is not None:
                        _carried(link, fate, view, cur_view, cur_body, cur_prov, faults)
                    else:
                        faults.add("unanchored")

                if link.original.position < cur.position:
                    work.append(link.original)
                else:
                    faults.add("unanchored")

    # Disconnected / unreachable links yield structural Tier 4 unanchored only.
    if len(used_indices) != len(item.links):
        faults.add("unanchored")

    # Phase 3: memoized unique-path root resolution, original-revision anchoring, order, D-13.
    root_of: dict[tuple[d.VersionRef, bool], d.VersionRef] = {}
    originals: dict[d.VersionRef, d.VersionRef] = {}
    all_unique = True

    for p in live_pins:
        from_answer = p in live_answers
        cur = p
        trail: list[d.VersionRef] = []
        resolved = True
        while True:
            key = (cur, from_answer)
            if key in root_of:
                cur = root_of[key]
                break
            entries = incoming.get(cur, ())
            if not entries:
                break
            if len(entries) > 1:
                resolved = False
                break
            _, link, _, _, _ = entries[0]
            _, cur_body, _ = node_info(cur)
            if _is_correction(link, cur, cur_body, from_answer, incoming):
                break
            if link.original.position >= cur.position:
                resolved = False
                break
            trail.append(cur)
            cur = link.original
        if not resolved:
            all_unique = False
            faults.add("unanchored")
            continue
        root_of[(cur, from_answer)] = cur
        for node_pin in trail:
            root_of[(node_pin, from_answer)] = cur
        originals[p] = cur

    if not all_unique:
        return

    if len({originals[p].position for p in live_pins}) != len(live_pins):
        faults.add("checklist-only")
    eff_orig = originals[effect]
    if eff_orig.revision != 1:
        faults.add("unanchored")

    last = 0
    for source in item.sources:
        probe, answer = originals[source.probe], originals[source.decision]
        if probe.revision != 1:
            faults.add("unanchored")
        if not (probe.position < answer.position < eff_orig.position):
            faults.add("late")
        if not (last < answer.position):
            faults.add("decision_order")
        last = answer.position
        if answer.revision == 1:
            continue
        entries = incoming.get(answer, ())
        _, ans_body, _ = node_info(answer)
        if len(entries) != 1 or not _is_correction(
            entries[0][1], answer, ans_body, True, incoming
        ):
            faults.add("unanchored")
            continue
        _, previous, prior_fate, prior_view, rev_ok = entries[0]
        if not rev_ok:
            faults.add("unanchored")
        head = views.get(answer) if answer == source.decision else history.get(answer)
        live_dec = views.get(source.decision)
        body = live_dec.record if live_dec is not None else None
        if (
            prior_fate is None
            or prior_view is None
            or head is None
            or type(body) is not d.PremiseCheckpoint
        ):
            faults.add("unanchored")
        else:
            _revised(
                previous, prior_fate, prior_view, answer, head, probe, body, faults
            )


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
    _require(len(result.history) == len(audit))
    views = dict(zip(pins, result.dependencies, strict=True))
    history = dict(zip(audit, result.history, strict=True))
    for view in (*result.dependencies, *result.history):
        _require(type(view) is d.View)
        if view.gaps:
            raise _Refusal(view.gaps[0], d.GAP_REMEDIES[view.gaps[0]])

    faults: set[str] = set()
    for pin, view in zip(pins, result.dependencies, strict=True):
        if not (
            view.version == pin
            and view.status == "current"
            and view.unproved is None
            and view.invalidation is None
            and view.provenance is not None
        ):
            faults.add("unanchored")
    if not (
        item.selected == form.decisions
        and len(set(item.selected)) == 3
        and item.riskiest in item.selected
    ):
        faults.add("unanchored")
    if len(item.sources) != 3:
        faults.add("unanchored")
    if (
        len({s.probe for s in item.sources}) != 3
        or len({s.decision for s in item.sources}) != 3
    ):
        faults.add("checklist-only")
    elif tuple(s.decision for s in item.sources) != item.selected:
        faults.add("unanchored")
    primary = next((row for row in item.submission.rows if row.pin == form.claim), None)
    if primary is None:
        faults.add("unanchored")
    answers: set[d.PremiseCheckpoint] = set()
    for source in item.sources:
        dec_view = views.get(source.decision)
        body = dec_view.record if dec_view is not None else None
        if type(body) is not d.PremiseCheckpoint:
            faults.add("unanchored")
            continue
        if body in answers:
            faults.add("checklist-only")
        answers.add(body)
        probe = views.get(source.probe)
        obs = probe.record if probe is not None else None
        if not (
            primary is not None
            and source.checkpoint == premise.checkpoint_digest(body)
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
            and probe is not None
            and _observation_ok(
                probe, sender.scope, sender.run, sender.role, sender.release_id, body
            )
        ):
            faults.add("unanchored")

    _order(item, effect, views, sender, history, faults)

    if request.boundary == "acceptance":
        own = item.retest
        if own is None or request.scope is None or item.riskiest not in item.selected:
            faults.add("retest")
        else:
            risky_idx = item.selected.index(item.riskiest)
            if risky_idx >= len(item.sources):
                faults.add("retest")
            else:
                risky = item.sources[risky_idx]
                if not (
                    own.evidence == risky
                    and own.actor == request.actor != sender.actor
                    and own.run == request.run != sender.run
                    and _belongs(own.observation, request.scope)
                    and max(form.claim.position, request.scope.position)
                    < own.observation.position
                ):
                    faults.add("retest")
                else:
                    dec_view = views.get(risky.decision)
                    answer = dec_view.record if dec_view is not None else None
                    retest_view = views.get(own.observation)
                    if type(answer) is not d.PremiseCheckpoint:
                        faults.add("retest")
                    elif retest_view is None or not _observation_ok(
                        retest_view,
                        request.scope,
                        request.run,
                        request.role,
                        request.release_id,
                        answer,
                    ):
                        faults.add("unanchored")

    if faults:
        raise _Refusal(max(faults, key=lambda r: _PRIORITY[r]))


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
        # Exclude known live pins from history so well-typed self-links never trip
        # history-overlap before the store snapshot is read, and sort canonically.
        live_known: set[d.VersionRef] = set(pins) | set(sender.versions())
        if request.scope is not None:
            live_known.add(request.scope)
        audit = tuple(
            sorted(
                {
                    pin
                    for link in step.links
                    for pin in (link.original, link.body.parent)
                    if pin not in live_known
                },
                key=_pin_order,
            )
        )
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
        return PremiseResult("hold", exc.reason, exc.remedy)
    except HarnessError as exc:
        return PremiseResult("hold", exc.code, "inspect_effects")
    except Exception:
        return PremiseResult("hold", "unavailable", "inspect_effects")
