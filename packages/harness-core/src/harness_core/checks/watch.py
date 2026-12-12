"""Choose a read-only challenger and verify its replies against frozen facts.

Identity, policy and the approved source lines come from trusted adapters. An
execution is compared in full at both ends of transport. Even a complete set
of answers has no authority to release work or count as a final review.
"""

from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Literal

from harness_core import decisions as d
from harness_core.decisions.model import Digest, Fact, Positive
from harness_core.errors import HarnessError


@dataclass(frozen=True)
class Identity(Fact):
    """The canonical actor, provider and underlying model behind any alias."""

    actor: Digest
    provider: Digest | None
    model: Digest | None
    verified: bool

    @property
    def known(self) -> bool:
        return self.verified and self.provider is not None and self.model is not None


@dataclass(frozen=True)
class Actor(Fact):
    premise: Digest
    role: d.Role
    identity: Identity
    context: Digest
    scope: Digest


@dataclass(frozen=True)
class Execution(Fact):
    identity: Identity
    context: Digest
    generation: Positive
    scope: Digest
    effort: Digest
    isolated: bool
    runtime: Digest
    venue: d.Venue
    mode: d.Mode


@dataclass(frozen=True, kw_only=True)
class Candidate(Fact):
    execution: Execution
    role: d.Role
    approved: bool
    available: bool
    within_budget: bool
    visible: bool
    controlled: bool
    fresh: bool


@dataclass(frozen=True)
class Exclusion(Fact):
    context: Digest
    reason: str


@dataclass(frozen=True)
class Tier(Fact):
    premise: Digest
    other_provider: bool
    label: Literal[
        "cross-provider", "cross-model within provider", "same model, not independent"
    ]


@dataclass(frozen=True)
class Selection(Fact):
    chosen: Execution | None
    tiers: tuple[Tier, ...]
    excluded: tuple[Exclusion, ...]
    rebind: bool
    reason: str | None


class _Group:
    """Index the subjects once for the candidate list and again on return."""

    def __init__(self, actors: tuple[Actor, ...]):
        self.people = {a.identity.actor for a in actors}
        self.contexts = {a.context for a in actors}
        self.providers = {a.identity.provider for a in actors}
        self.models = {a.identity.model for a in actors}
        self.scopes = {a.scope for a in actors}
        self.valid = len({a.premise for a in actors}) == len(actors) and all(
            a.role in ("writer", "reviewer", "lead") and a.identity.known
            for a in actors
        )

    def conflict(self, run: Execution) -> str | None:
        who = run.identity
        if not self.valid:
            return "actor"
        if not who.known:
            return "unverified-model"
        if self.scopes != {run.scope}:
            return "access-widen"
        if who.actor in self.people or run.context in self.contexts:
            return "self"
        if (who.provider in self.providers and len(self.providers) > 1) or (
            who.model in self.models and len(self.models) > 1
        ):
            return "split-batch"
        if who.model in self.models and not run.isolated:
            return "isolation"
        return None


def select_watcher(
    actors: tuple[Actor, ...],
    candidates: tuple[Candidate, ...],
    *,
    current: Execution | None = None,
) -> Selection:
    """Rank compatible candidates in one pass, preferring continuity on ties.

    A mixed provider or model relationship requires separate batches. The
    context can persist only under the same verified assignment and scope.
    """
    if (
        type(actors) is not tuple
        or not actors
        or any(type(a) is not Actor for a in actors)
        or type(candidates) is not tuple
        or any(type(c) is not Candidate for c in candidates)
        or (current is not None and type(current) is not Execution)
    ):
        return Selection(None, (), (), False, "invalid")
    group = _Group(actors)
    if not group.valid:
        return Selection(None, (), (), False, "actor")
    if len(group.scopes) != 1:
        return Selection(None, (), (), False, "access-widen")
    if len({c.execution.context for c in candidates}) != len(candidates):
        return Selection(None, (), (), False, "ambiguous-context")

    excluded: list[Exclusion] = []
    eligible: list[tuple[bool, bool, bool, Execution]] = []

    for c in candidates:
        run = c.execution
        who = run.identity
        if conflict := group.conflict(run):
            reason = conflict
        elif c.role != "watcher" or not c.approved:
            reason = "policy"
        elif not c.available:
            reason = "unavailable"
        elif not c.within_budget:
            reason = "budget"
        elif not c.visible or not c.controlled:
            reason = "control"
        elif current and current.context == run.context and (current != run or c.fresh):
            reason = "changed-context"
        elif run != current and (
            not c.fresh or (current and run.generation <= current.generation)
        ):
            reason = "generation"
        else:
            # Another provider with a shared model still ranks before the
            # same provider. Independence is reported separately below.
            eligible.append(
                (
                    who.provider in group.providers,
                    who.model in group.models,
                    run != current,
                    run,
                )
            )
            continue
        excluded.append(Exclusion(run.context, reason))

    if not eligible:
        return Selection(None, (), tuple(excluded), False, "no-eligible")
    same_provider, shared_model, _, chosen = min(eligible, key=lambda item: item[:3])
    excluded.extend(
        Exclusion(run.context, "preference")
        for _, _, _, run in eligible
        if run != chosen
    )
    tiers = tuple(
        Tier(
            a.premise,
            not same_provider,
            "same model, not independent"
            if shared_model
            else "cross-provider"
            if not same_provider
            else "cross-model within provider",
        )
        for a in actors
    )
    return Selection(
        chosen, tiers, tuple(excluded), current is not None and current != chosen, None
    )


def _line(value: str) -> bool:
    return bool(value and value.strip() == value and value.isprintable())


@dataclass(frozen=True)
class Anchor(Fact):
    """An approved source, value-free runtime receipt or checkpoint line."""

    kind: Literal["source", "receipt", "checkpoint"]
    file: str = field(repr=False)
    line: Positive
    digest: Digest

    def validate(self) -> None:
        validate_path(self.file)


def validate_path(value: str) -> None:
    """One exact relative name for a source line or an attributed diff."""
    path = PurePosixPath(value)
    if (
        not _line(value)
        or not path.parts
        or path.is_absolute()
        or str(path) != value
        or ".." in path.parts
        or "\\" in value
        or ":" in value
    ):
        raise HarnessError("watch_anchor")


@dataclass(frozen=True)
class Challenge(Fact):
    actor: Actor
    generation: Positive
    revision: Digest
    blocking: bool
    anchors: tuple[Anchor, ...]

    def validate(self) -> None:
        if not self.anchors or len(set(self.anchors)) != len(self.anchors):
            raise HarnessError("watch_anchor")


@dataclass(frozen=True)
class Verdict(Fact):
    premise: Digest
    generation: Positive
    revision: Digest
    status: Literal["CONFIRMED", "REFUTED", "UNPROVEN"]
    severity: Literal["CRITICAL", "HIGH", "MEDIUM", "LOW"]
    impact: str = field(repr=False)
    anchor: Anchor
    counterexample: str = field(repr=False)
    next_check: str = field(repr=False)
    missing: str | None = field(repr=False)

    def validate(self) -> None:
        if (
            not all(map(_line, (self.impact, self.counterexample, self.next_check)))
            or (self.status == "UNPROVEN") != (self.missing is not None)
            or (self.missing is not None and not _line(self.missing))
        ):
            raise HarnessError("watch_verdict")


@dataclass(frozen=True)
class WatchDecision:
    """Complete indicates coverage. Every existing hold remains in force."""

    complete: bool
    reason: str | None
    answers: tuple[Verdict, ...] = ()
    contradictions: tuple[str, ...] = ()
    problems: tuple[tuple[str, str], ...] = ()


def validate_verdicts(
    challenges: tuple[Challenge, ...],
    replies: tuple[Verdict, ...],
    *,
    selected: Execution,
    executed: Execution | None,
) -> WatchDecision:
    """Match the whole inventory before returning even one usable finding."""
    if (
        type(selected) is not Execution
        or type(executed) is not Execution
        or not executed.identity.known
    ):
        return WatchDecision(False, "unverified-model")
    if selected != executed:
        return WatchDecision(False, "execution-changed")
    if (
        type(challenges) is not tuple
        or any(type(c) is not Challenge for c in challenges)
        or type(replies) is not tuple
        or any(type(r) is not Verdict for r in replies)
    ):
        return WatchDecision(False, "incomplete")
    group = _Group(tuple(c.actor for c in challenges))
    # Keep the original refusal precedence for 2F, including the last reply
    # for a repeated premise. Never let a short batch hide the other defects.
    reason: str | None = None
    if not challenges or len(replies) != len(challenges):
        reason = "incomplete"
    elif conflict := group.conflict(executed):
        return WatchDecision(False, conflict)
    expected = {c.actor.premise for c in challenges}
    by_id: dict[str, list[Verdict]] = {}
    surplus: list[tuple[str, str]] = []
    for reply in replies:
        if reply.premise in by_id:
            surplus.append((reply.premise, "duplicate"))
        elif reply.premise not in expected:
            surplus.append((reply.premise, "extra"))
        by_id.setdefault(reply.premise, []).append(reply)
    problems: list[tuple[str, str]] = []
    answers: list[Verdict] = []
    contradictions: list[str] = []
    for c in challenges:
        received = by_id.pop(c.actor.premise, None)
        if not received:
            reason = reason or "inventory"
            problems.append((c.actor.premise, "missing"))
            continue
        # Disjoint buckets. Each received reply is inspected once, even
        # when a later duplicate would hide a defect in the first one.
        anchors = c.anchors if len(received) == 1 else set(c.anchors)
        for reply in received:
            if reply.generation != c.generation or reply.revision != c.revision:
                if reply is received[-1]:
                    reason = reason or "stale-verdict"
                problems.append((reply.premise, "stale-verdict"))
            if reply.anchor not in anchors or (reply.anchor.kind == "checkpoint") != (
                reply.status == "UNPROVEN"
            ):
                if reply is received[-1]:
                    reason = reason or "unanchored"
                problems.append((reply.premise, "unanchored"))
        answer = received[-1]
        if answer.status == "REFUTED" and (
            c.blocking or answer.severity in ("CRITICAL", "HIGH")
        ):
            contradictions.append(answer.premise)
        answers.append(answer)
    if reason or surplus:
        return WatchDecision(
            False, reason or "inventory", problems=tuple(problems + surplus)
        )
    return WatchDecision(True, None, tuple(answers), tuple(contradictions))


def distinct_reviewer(
    actors: tuple[Actor, ...], watcher: Execution, reviewer: Execution
) -> bool:
    """Disqualify the watcher and author contexts before independent reviewer routing.

    A distinct candidate must still pass the separate final assignment check.
    """
    group = _Group(actors)
    return bool(
        actors
        and group.valid
        and reviewer.identity.known
        and watcher.identity.known
        and reviewer.identity.actor != watcher.identity.actor
        and reviewer.context != watcher.context
        and reviewer.identity.actor not in group.people
        and reviewer.context not in group.contexts
    )
