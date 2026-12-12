"""Synthetic watcher signals and independent observation of the protected effect."""

import json
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from importlib.resources import files
from threading import Barrier
from typing import Any

import pytest

from harness_core import clock, matrix
from harness_core import decisions as d
from harness_core.checks import assignment, watch
from harness_core.errors import HarnessError

from .scope_fixtures import (
    ENVIRONMENT,
    GROUP,
    LEAD,
    LEAD_RUN,
    PERSON,
    RELEASE,
    WORKFLOW,
    Setup,
    digest,
    grant_event,
    prepare,
)

MAINTENANCE = {"17.r.cancelled-watch", "17.g.reconciled-watch"}
ROWS = {
    c.id: c for c in matrix.corpus() if 17 in c.proposals and c.id not in MAINTENANCE
}


def step(key: str) -> dict[str, Any]:
    (item,) = ROWS[key].payload_by_proposal[17]
    return item


def test_watch_resources_are_facts_only() -> None:
    data = json.loads(files(matrix).joinpath("inputs", "2f-17.json").read_bytes())
    assert data.keys() == ROWS.keys()
    assert Counter(row.kind for row in ROWS.values()) == {
        "red": 20,
        "positive": 12,
        "near_miss": 8,
    }
    assert {row.project for row in ROWS.values()} == {"acme", "example"}
    forbidden = {
        "id",
        "expected",
        "reason",
        "verdict",
        "effects",
        "counts",
        "tier",
        "watches",
        "hold_owner",
    }
    for key, row in ROWS.items():
        assert tuple(data[key]) == row.payload_by_proposal[17]
        assert all(
            item["op"] and not forbidden.intersection(item) for item in data[key]
        )
    assert [item["op"] for item in data["17.g.lead-release"]] == [
        "checkpoint",
        "release",
        "effect",
    ]
    report = matrix.run_matrix({})
    assert not report.ready and not report.issues and not report.executed
    assert {(key, 17) for key in ROWS.keys() | MAINTENANCE} <= report.pending


@pytest.mark.parametrize(
    ("left", "right", "change"),
    [
        ("r.root-script", "g.member-script", "declared_at"),
        ("r.copied-header", "g.publisher-only", "origin"),
        ("r.wrong-budget", "g.split-budget", "budgets"),
        ("r.alias-as-provider", "g.fresh-same-model", "isolated"),
        ("r.unverified-model", "g.fresh-same-model", "verified"),
        ("r.wrong-group", "g.group-reuse", "requested_group"),
        ("r.missed-critical", "n.already-tested", "checked"),
        ("n.duplicate-event", "g.changed-proof", "evidence"),
        ("r.refuted", "r.unproven", "evidence"),
    ],
)
def test_control_changes_one_fact(left: str, right: str, change: str) -> None:
    before, after = step("17." + left), step("17." + right)
    assert before != after
    assert {**before, change: after[change]} == after


def test_selection_inputs_have_canonical_identities() -> None:
    # Triples are (account, canonical provider, underlying model).
    alias = step("17.r.alias-as-provider")
    account, provider, model = alias["actor"]
    assert alias["executed"][0] != account
    assert alias["executed"][1:] == [provider, model]
    cross = step("17.g.other-provider")
    assert cross["candidates"][0][1] == provider
    assert cross["executed"][1] != provider and cross["executed"][2] != model
    assert any(p != provider and m == model for _, p, m in cross["candidates"])
    fallback = step("17.g.same-provider-other-model")
    assert fallback["executed"][1] == provider and fallback["executed"][2] != model
    assert all(
        a not in fallback["available"]
        for a, p, _ in fallback["candidates"]
        if p != provider
    )


@dataclass(frozen=True)
class FollowUp:
    setup: Setup
    request: assignment.Request
    slot: d.VersionRef
    held: d.VersionRef
    event: d.Event

    def authorize(self) -> str:
        return assignment.check_current_assignment(
            self.setup.store, self.request, self.slot, verifier=self.setup.verifier
        ).verdict

    def observe(self) -> d.Receipt:
        return self.setup.store.append(
            self.event,
            expected_revision=0,
            preconditions=(
                (self.slot.ref.family, self.slot.revision),
                (self.held.ref.family, self.held.revision),
            ),
        )


@pytest.fixture
def follow_up() -> Iterator[FollowUp]:
    """Real confirmed §16 watcher and separate held lead action. No effect is granted."""
    target = digest("resource")
    with prepare("acme", action="watch", targets=(target,), role="watcher") as setup:
        assert setup.slot and setup.follow and setup.result.scope
        store = setup.store
        scope = d.Scope(
            1,
            WORKFLOW,
            LEAD,
            "lead",
            LEAD,
            ("plan",),
            (target,),
            (),
            (),
            clock.utc_stamp(86400 * 10**9),
        )
        action = store.append(
            grant_event(store, "plan", scope), expected_revision=0
        ).version
        disputed = d.PremiseCheckpoint(
            action,
            "plan",
            "plan",
            "An update is atomic",
            digest("contrary"),
            digest("expected"),
            digest("source"),
            digest("bytes"),
            digest("actual"),
            "UNPROVEN",
            "hold",
            RELEASE,
        )
        key = replace(action.ref.key, input_digest=digest("pending input"))
        hold = d.Event(
            d.RecordRef(key, "premise", digest("pending")),
            digest("stop")[:32],
            1,
            replace(PERSON, actor=LEAD, role="lead", run=LEAD_RUN),
            disputed,
        )
        held = store.append(hold, expected_revision=0).version
        assert store.check_current(held).status == "held"
        watch_key = replace(
            setup.result.scope.ref.key, unit=GROUP, input_digest=digest("batch")
        )
        recorder = d.Provenance(
            "recorder",
            digest("adapter"),
            digest("receipt"),
            digest("observer"),
            "recorder",
            LEAD_RUN,
        )
        event = d.Event(
            d.RecordRef(watch_key, "observation", digest("group watch")),
            digest("claim")[:32],
            1,
            recorder,
            d.Observation(
                setup.result.scope,
                "watch",
                RELEASE,
                ENVIRONMENT,
                "local",
                "test",
                "watcher",
                clock.utc_stamp(0),
                d.ObservationStatus.UNMEASURED,
                d.Coverage(1, 0, digest("inventory")),
                ("unmeasured",),
            ),
        )
        yield FollowUp(setup, setup.follow, setup.slot, held, event)


def competing_receipts(case: FollowUp) -> tuple[d.Receipt, d.Receipt]:
    """Force both assignment checks to finish before either observation write."""
    ready = Barrier(2, timeout=10)

    def contender() -> d.Receipt:
        assert case.authorize() == "allow"
        ready.wait()
        return case.observe()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.submit(contender), pool.submit(contender)
        return first.result(timeout=20), second.result(timeout=20)


def test_confirmed_followups_share_one_fresh_receipt(follow_up: FollowUp) -> None:
    first, second = competing_receipts(follow_up)
    assert first.version == second.version
    assert sorted([first.replayed, second.replayed]) == [False, True]
    assert first.version.position > follow_up.held.position
    store = follow_up.setup.store
    observation = store.check_current(first.version).record
    assert isinstance(observation, d.Observation) and observation.subject == "watch"
    assert observation.outcome == d.ObservationStatus.UNMEASURED
    assert observation.coverage == d.Coverage(1, 0, digest("inventory"))
    assert observation.gaps == ("unmeasured",)
    completion = replace(
        follow_up.event,
        event_id=digest("answer")[:32],
        sequence=2,
        provenance=replace(
            follow_up.event.provenance, source_digest=digest("completed")
        ),
        body=replace(
            observation,
            outcome=d.ObservationStatus.OK,
            coverage=d.Coverage(1, 1, digest("inventory"), digest("refuted")),
            gaps=(),
        ),
    )
    done = store.append(
        completion,
        expected_revision=first.version.revision,
        preconditions=((follow_up.held.ref.family, follow_up.held.revision),),
    )
    prior, result, premise = store.check_many(
        (first.version, done.version, follow_up.held)
    )
    assert prior.status == "invalidated"
    assert result.status == "current" and result.record == completion.body
    assert premise.status == "held"


def test_replayed_claim_survives_lost_acknowledgement(follow_up: FollowUp) -> None:
    assert follow_up.authorize() == "allow"
    original = follow_up.observe()
    assert not original.replayed
    assert follow_up.authorize() == "allow"
    retry = replace(
        follow_up, event=replace(follow_up.event, event_id=digest("redelivery")[:32])
    ).observe()
    assert retry.replayed and retry.version == original.version


def test_check_the_exact_dispute_even_with_a_current_child(follow_up: FollowUp) -> None:
    body = follow_up.event.body
    assert isinstance(body, d.Observation)
    # A separate diagnostic read may depend on the held premise. A watch
    # observation must instead name its own independent read-only scope.
    read_ref = replace(
        follow_up.event.ref,
        key=replace(follow_up.event.ref.key, action="read"),
        record_id=digest("diagnostic"),
    )
    child = replace(
        follow_up,
        event=replace(
            follow_up.event,
            ref=read_ref,
            body=replace(body, subject="read", parent=follow_up.held),
        ),
    )
    pin = child.observe().version
    descendant, premise = child.setup.store.check_many((pin, child.held))
    assert descendant.status == "current" and premise.status == "held"
    assert premise.version == child.held and not premise.gaps


def identity(name: str, provider: str, model: str) -> watch.Identity:
    return watch.Identity(digest(name), digest(provider), digest(model), True)


ACTOR = watch.Actor(
    digest("premise"),
    "writer",
    identity("author", "first", "one"),
    digest("original"),
    digest("scope"),
)


def candidate(
    name: str, provider: str, model: str, *, isolated: bool = False
) -> watch.Candidate:
    return watch.Candidate(
        execution=watch.Execution(
            identity(name, provider, model),
            digest(f"context {name}"),
            1,
            ACTOR.scope,
            digest("effort"),
            isolated,
            ENVIRONMENT,
            "local",
            "private",
        ),
        role="watcher",
        approved=True,
        available=True,
        within_budget=True,
        visible=True,
        controlled=True,
        fresh=True,
    )


CROSS = candidate("other", "second", "two")
SHARED = candidate("shared", "second", "one", isolated=True)
LOCAL = candidate("local", "first", "two")
SAME = candidate("alias", "first", "one", isolated=True)


@pytest.mark.parametrize(
    ("choices", "winner", "other_provider", "label"),
    [
        ((SAME, LOCAL, SHARED, CROSS), CROSS, True, "cross-provider"),
        ((LOCAL, SHARED), SHARED, True, "same model, not independent"),
        (
            (SAME, LOCAL, replace(CROSS, available=False)),
            LOCAL,
            False,
            "cross-model within provider",
        ),
        ((SAME,), SAME, False, "same model, not independent"),
    ],
)
def test_selection_by_canonical_identity(
    choices: tuple[watch.Candidate, ...],
    winner: watch.Candidate,
    other_provider: bool,
    label: str,
) -> None:
    selected = watch.select_watcher((ACTOR,), choices)
    assert selected.chosen == winner.execution and selected.reason is None
    (tier,) = selected.tiers
    assert (tier.premise, tier.other_provider, tier.label) == (
        ACTOR.premise,
        other_provider,
        label,
    )
    assert {e.context for e in selected.excluded} == {
        c.execution.context for c in choices if c != winner
    }


@pytest.mark.parametrize(
    ("denied", "reason"),
    [
        (replace(CROSS, role="reviewer"), "policy"),
        (replace(CROSS, approved=False), "policy"),
        (replace(CROSS, available=False), "unavailable"),
        (replace(CROSS, within_budget=False), "budget"),
        (replace(CROSS, controlled=False), "control"),
        (replace(CROSS, visible=False), "control"),
        (replace(CROSS, fresh=False), "generation"),
        (
            replace(CROSS, execution=replace(CROSS.execution, context=ACTOR.context)),
            "self",
        ),
        (
            replace(CROSS, execution=replace(CROSS.execution, identity=ACTOR.identity)),
            "self",
        ),
        (
            replace(CROSS, execution=replace(CROSS.execution, scope=digest("wider"))),
            "access-widen",
        ),
        (
            replace(
                CROSS,
                execution=replace(
                    CROSS.execution,
                    identity=replace(CROSS.execution.identity, verified=False),
                ),
            ),
            "unverified-model",
        ),
        (
            replace(
                CROSS,
                execution=replace(
                    CROSS.execution,
                    identity=replace(CROSS.execution.identity, provider=None),
                ),
            ),
            "unverified-model",
        ),
        (
            replace(
                CROSS,
                execution=replace(
                    CROSS.execution,
                    identity=replace(CROSS.execution.identity, model=None),
                ),
            ),
            "unverified-model",
        ),
        (candidate("alias", "first", "one"), "isolation"),
        (candidate("alias", "second", "one"), "isolation"),
    ],
)
def test_reject_before_ranking(denied: watch.Candidate, reason: str) -> None:
    selected = watch.select_watcher((ACTOR,), (denied,))
    assert selected.chosen is None and selected.reason == "no-eligible"
    assert selected.excluded == (watch.Exclusion(denied.execution.context, reason),)
    assert not selected.tiers


def test_prefer_continuity_only_within_the_best_tier() -> None:
    active = replace(LOCAL, fresh=False)
    current = active.execution
    equal = candidate("peer", "first", "three")
    other = replace(CROSS, execution=replace(CROSS.execution, generation=2))
    same = replace(equal, execution=replace(equal.execution, generation=2))
    reuse = watch.select_watcher((ACTOR,), (same, active), current=current)
    assert reuse.chosen == current and not reuse.rebind
    choice = watch.select_watcher((ACTOR,), (active, other), current=current)
    assert choice.rebind and choice.chosen == other.execution
    for stale in (
        CROSS,
        LOCAL,
        replace(active, execution=replace(current, effort=digest("higher"))),
    ):
        assert watch.select_watcher((ACTOR,), (stale,), current=current).chosen is None


def test_mixed_group_requires_compatible_tiers_and_scopes() -> None:
    peer = replace(
        ACTOR,
        premise=digest("second premise"),
        context=digest("peer"),
        identity=identity("peer", "first", "three"),
        role="reviewer",
    )
    group = (ACTOR, peer)
    selected = watch.select_watcher(group, (SHARED, CROSS))
    assert selected.chosen == CROSS.execution
    assert tuple(t.premise for t in selected.tiers) == (ACTOR.premise, peer.premise)
    assert selected.excluded == (
        watch.Exclusion(SHARED.execution.context, "split-batch"),
    )
    assert (
        watch.select_watcher(
            (ACTOR, replace(peer, identity=identity("peer", "second", "three"))),
            (CROSS,),
        ).chosen
        is None
    )
    assert (
        watch.select_watcher(
            (ACTOR, replace(peer, scope=digest("other"))), (CROSS,)
        ).reason
        == "access-widen"
    )
    assert watch.select_watcher((ACTOR, ACTOR), (CROSS,)).chosen is None
    assert watch.select_watcher(group, (CROSS, CROSS)).chosen is None
    assert watch.select_watcher(group, ()).chosen is None
    for actor in (
        replace(peer, role="watcher"),
        replace(peer, identity=replace(peer.identity, model=None)),
    ):
        assert watch.select_watcher((actor,), (CROSS,)).chosen is None


SOURCE = watch.Anchor("source", "src/example.py", 7, digest("source"))
RECEIPT = watch.Anchor("receipt", "proof/example.txt", 2, digest("receipt"))
CHECKPOINT = watch.Anchor("checkpoint", "checks/example.md", 3, digest("record"))
QUESTION = watch.Challenge(
    ACTOR, 3, digest("revision"), True, (SOURCE, RECEIPT, CHECKPOINT)
)
REPLY = watch.Verdict(
    ACTOR.premise,
    3,
    QUESTION.revision,
    "CONFIRMED",
    "HIGH",
    "A retry can repeat an update",
    SOURCE,
    "A second effect",
    "Check the receipt",
    None,
)


def assess(
    answers: tuple[watch.Verdict, ...],
    questions: tuple[watch.Challenge, ...] = (QUESTION,),
    execution: watch.Execution | None = CROSS.execution,
) -> watch.WatchDecision:
    return watch.validate_verdicts(
        questions, answers, selected=CROSS.execution, executed=execution
    )


def test_verdict_inventory_is_total_and_ordered_by_question() -> None:
    second = replace(ACTOR, premise=digest("premise two"))
    other = replace(QUESTION, actor=second, blocking=False)
    contradiction = replace(
        REPLY, premise=second.premise, status="REFUTED", anchor=RECEIPT
    )
    questions = (QUESTION, other)
    outcome = assess((contradiction, REPLY), questions)
    assert outcome.complete and outcome.answers == (REPLY, contradiction)
    assert outcome.contradictions == (second.premise,)
    assert not assess(
        (replace(contradiction, severity="LOW"), REPLY), questions
    ).contradictions
    assert assess(
        (replace(REPLY, severity="LOW", status="REFUTED"),)
    ).contradictions == (ACTOR.premise,)
    for answers in ((), (REPLY,), (REPLY, REPLY), (REPLY, REPLY, contradiction)):
        failed = assess(answers, questions)
        assert not failed.complete and not failed.answers
    unknown = replace(
        REPLY, status="UNPROVEN", anchor=CHECKPOINT, missing="A second observation"
    )
    assert assess((unknown,)).complete
    assert not assess((replace(unknown, anchor=SOURCE),)).complete


@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        (replace(REPLY, generation=2), "stale-verdict"),
        (replace(REPLY, revision=digest("stale")), "stale-verdict"),
        (replace(REPLY, premise=digest("other")), "inventory"),
        (replace(REPLY, anchor=replace(SOURCE, line=8)), "unanchored"),
        (replace(REPLY, anchor=replace(SOURCE, file="src/other.py")), "unanchored"),
        (
            replace(REPLY, anchor=replace(SOURCE, digest=digest("different"))),
            "unanchored",
        ),
        (replace(REPLY, anchor=CHECKPOINT), "unanchored"),
    ],
)
def test_untrusted_or_changed_reply(reply: watch.Verdict, reason: str) -> None:
    result = assess((reply,))
    assert not result.complete and result.reason == reason and not result.answers


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("impact", ""),
        ("severity", "URGENT"),
        ("status", "YES"),
        ("generation", True),
        ("counterexample", " "),
        ("next_check", "\n"),
        ("missing", "unexpected"),
        ("status", "UNPROVEN"),
        ("approve", True),
        ("anchor", None),
    ],
)
def test_reject_malformed_reply_on_decode(key: str, value: object) -> None:
    data = REPLY.to_dict()
    assert watch.Verdict.from_dict(data) == REPLY
    with pytest.raises(HarnessError):
        watch.Verdict.from_dict({**data, key: value})


@pytest.mark.parametrize(
    "file", ["", "/absolute", "../other", "a/../b", "x:2", "one\ntwo", "./name"]
)
def test_require_an_exact_relative_source(file: str) -> None:
    with pytest.raises(HarnessError):
        replace(SOURCE, file=file)
    with pytest.raises(HarnessError):
        replace(SOURCE, line=0)


def test_actual_execution_is_pinned_in_full() -> None:
    run = CROSS.execution
    for execution in (
        None,
        LOCAL.execution,
        replace(run, generation=2),
        replace(run, effort=digest("other")),
        replace(run, scope=digest("wider")),
        replace(run, context=digest("other")),
        replace(run, isolated=True),
        replace(run, runtime=digest("different")),
        replace(run, venue="remote"),
        replace(run, mode="observe"),
        replace(run, identity=replace(run.identity, verified=False)),
    ):
        assert not assess((REPLY,), execution=execution).complete


@pytest.mark.parametrize(
    "run",
    [
        replace(CROSS.execution, identity=ACTOR.identity),
        replace(CROSS.execution, context=ACTOR.context),
        replace(SAME.execution, isolated=False),
    ],
)
def test_matching_execution_cannot_validate_itself(run: watch.Execution) -> None:
    result = watch.validate_verdicts((QUESTION,), (REPLY,), selected=run, executed=run)
    assert not result.complete and not result.answers


@pytest.mark.parametrize("size", [1, 1000])
def test_one_batch_checks_every_premise_and_candidate(size: int) -> None:
    actors = tuple(replace(ACTOR, premise=digest(f"item {i}")) for i in range(size))
    candidates = tuple(
        replace(
            CROSS,
            execution=replace(CROSS.execution, context=digest(f"alternative {i}")),
            controlled=i == size - 1,
        )
        for i in range(size)
    )
    selected = watch.select_watcher(actors, candidates)
    assert selected.chosen is not None and selected.chosen == candidates[-1].execution
    assert len(selected.excluded) == size - 1
    assert tuple(t.premise for t in selected.tiers) == tuple(a.premise for a in actors)
    questions = tuple(replace(QUESTION, actor=a) for a in actors)
    replies = tuple(replace(REPLY, premise=a.premise) for a in reversed(actors))
    result = watch.validate_verdicts(
        questions, replies, selected=selected.chosen, executed=selected.chosen
    )
    assert result.complete and result.answers == replies[::-1]
    stale = (*replies[:-1], replace(replies[-1], revision=digest("stale")))
    denied = watch.validate_verdicts(
        questions, stale, selected=selected.chosen, executed=selected.chosen
    )
    assert denied.reason == "stale-verdict" and not denied.answers
