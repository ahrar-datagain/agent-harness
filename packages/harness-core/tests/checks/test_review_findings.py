"""Focused tests for finding lifecycle, settlements, closures and round counters."""

import random
from dataclasses import asdict, fields, replace
from typing import Any, cast

import pytest

from harness_core.checks.review import (
    Finding,
    Fix,
    Group,
    Release,
    Review,
    Waiver,
)
from harness_core.decisions.model import canonical

from . import scope_fixtures as grants
from . import test_review as tr
from .scope_fixtures import digest


@pytest.fixture(scope="module")
def graph() -> Any:
    with tr.history() as data:
        yield data


@pytest.mark.parametrize("state", ["fixed", "declined"])
@pytest.mark.parametrize("count", [1, 3])
def test_r2_04_closure_in_dissolved_or_earlier_group_ships_when_reconfirmed(
    graph: tr.Graph, state: str, count: int
) -> None:
    with tr.day(graph) as t:
        old1 = tr.reviewed(tr.visit(t, finding="HIGH", writers=1))
        old2 = tr.reviewed(
            tr.visit(
                t,
                pin=old1.target.assignment,
                writers=1,
                count=1,
                prior=old1.findings,
                state=state,
            )
        )
        # Original closing group is absent (dissolved or earlier release).
        reconfirmed = tr.reviewed(
            tr.visit(
                t,
                group="gnew",
                actor="other",
                writers=1,
                count=count,
                prior=old2.findings,
                state=state,
            )
        )
        assert reconfirmed.findings[0].by == old2.reviewer
        assert reconfirmed.findings[0].evidence == old2.answer
        out = tr.decide(t, tr.release_of(t, tr.group_of(reconfirmed)))
        assert out.verdict == "allow", out.reason
        # Control: borrowing an unrelated group's answer in r.groups still holds.
        foreign = tr.reviewed(
            tr.visit(t, group="foreign", actor="third", unit="two", writers=1)
        )
        forged = replace(
            old1.findings[0],
            status=state,
            by=foreign.reviewer,
            evidence=foreign.answer,
        )
        borrowed = tr.reviewed(
            tr.visit(
                t,
                group="gborrow",
                actor="fourth",
                writers=1,
                count=count,
                prior=(forged,),
                state=state,
            )
        )
        assert (
            tr.decide(
                t, tr.release_of(t, tr.group_of(borrowed), tr.group_of(foreign))
            ).reason
            == "open-blocker"
            if count < 3
            else tr.decide(
                t, tr.release_of(t, tr.group_of(borrowed), tr.group_of(foreign))
            ).reason
            == "third-high"
        )


def test_reopened_finding_cannot_resurrect_earlier_closure(graph: tr.Graph) -> None:
    with tr.day(graph) as t:
        old1 = tr.reviewed(tr.visit(t, finding="HIGH", writers=1))
        old2 = tr.reviewed(
            tr.visit(
                t,
                pin=old1.target.assignment,
                writers=1,
                count=1,
                prior=old1.findings,
                state="fixed",
            )
        )
        # Unit moves to g_new; R2 confirms F-1 first (control), then reopens in round 2.
        confirmed = tr.reviewed(
            tr.visit(
                t,
                group="gnew",
                actor="other",
                writers=1,
                count=1,
                prior=old2.findings,
                state="fixed",
            )
        )
        assert tr.decide(t, tr.release_of(t, tr.group_of(confirmed))).verdict == "allow"
        reopen_out = tr.visit(
            t,
            group="gnew",
            actor="other",
            pin=confirmed.target.assignment,
            writers=1,
            count=2,
            prior=confirmed.findings,
            state="open",
        ).choice()
        assert reopen_out.reason == "third-high" and reopen_out.review
        reopened = reopen_out.review
        # Tampered round 3 replays old2's closed finding as prior after reopening.
        resurrected = tr.reviewed(
            tr.visit(
                t,
                group="gnew",
                actor="other",
                pin=confirmed.target.assignment,
                writers=1,
                count=3,
                prior=old2.findings,
                state="fixed",
            )
        )
        bad = tr.decide(
            t, tr.release_of(t, tr.group_of(confirmed, reopened, resurrected))
        )
        assert bad.verdict == "hold" and bad.reason in ("third-high", "open-blocker")
        # Control: R2 legitimately closes the reopened finding itself.
        closed = tr.reviewed(
            tr.visit(
                t,
                group="gnew",
                actor="other",
                pin=confirmed.target.assignment,
                writers=1,
                count=3,
                prior=reopened.findings,
                state="fixed",
            )
        )
        assert (
            tr.decide(
                t, tr.release_of(t, tr.group_of(confirmed, reopened, closed))
            ).verdict
            == "allow"
        )


def test_r2_05_escalated_finding_is_order_independent(graph: tr.Graph) -> None:
    with tr.day(graph, "remaining") as t:
        v = tr.visit(
            t,
            "pair",
            paths=("retry.py", "retry.py", "leaving.py"),
            writers=3,
            finding="LOW",
            finding_unit=1,
        )
        r1 = tr.reviewed(v)
        r2 = tr.reviewed(
            tr.visit(
                t,
                "remaining",
                paths=("leaving.py",),
                writers=2,
                pin=v.current,
                count=1,
                base="pair",
                flows=r1.flows,
            )
        )
        g1 = replace(
            tr.group_of(r1, r2),
            paths=graph.forms("remaining", ("retry.py", "leaving.py")),
        )
        escalated = replace(r1.findings[0], ratings=("LOW", "HIGH"))
        g2_rec = tr.reviewed(
            tr.visit(
                t,
                "remaining",
                "moved",
                paths=("retry.py",),
                actor="other",
                unit="one-2",
                writers=1,
                count=1,
                prior=(escalated,),
                state="fixed",
                base="pair",
                flows=r1.flows,
            )
        )
        g2 = tr.group_of(g2_rec)
        assert tr.decide(t, tr.release_of(t, g1, g2)).verdict == "allow"
        assert tr.decide(t, tr.release_of(t, g2, g1)).verdict == "allow"
        # Control: downgrading HIGH -> LOW holds in both orders.
        vh = tr.visit(
            t,
            "pair",
            "first",
            paths=("retry.py", "retry.py", "leaving.py"),
            writers=3,
            finding="HIGH",
            finding_unit=1,
            pin=v.current,
        )
        rh1 = tr.reviewed(vh)
        rh2 = tr.reviewed(
            tr.visit(
                t,
                "remaining",
                "first",
                paths=("leaving.py",),
                writers=2,
                pin=v.current,
                count=1,
                base="pair",
                flows=rh1.flows,
            )
        )
        gh1 = replace(
            tr.group_of(rh1, rh2),
            paths=graph.forms("remaining", ("retry.py", "leaving.py")),
        )
        downgraded = replace(rh1.findings[0], ratings=("LOW",))
        gh2 = tr.group_of(
            tr.reviewed(
                tr.visit(
                    t,
                    "remaining",
                    "moved-down",
                    paths=("retry.py",),
                    actor="other",
                    unit="one-2",
                    writers=1,
                    count=1,
                    prior=(downgraded,),
                    state="fixed",
                    base="pair",
                    flows=rh1.flows,
                )
            )
        )
        assert tr.decide(t, tr.release_of(t, gh1, gh2)).reason == "findings"
        assert tr.decide(t, tr.release_of(t, gh2, gh1)).reason == "findings"


def test_m08_waived_group_carries_findings_without_closing_blockers(
    graph: tr.Graph,
) -> None:
    # Owned MEDIUM from g1 moves into waived g2 -> allow; unowned -> hold follow-up.
    with tr.day(graph, "remaining") as t:
        v = tr.visit(
            t,
            "pair",
            paths=("retry.py", "retry.py", "leaving.py"),
            writers=3,
            finding="MEDIUM",
            finding_unit=1,
        )
        r1 = tr.reviewed(v)
        _, u2 = r1.units
        med_owned = replace(r1.findings[0], owner=grants.LEAD)
        r2 = tr.reviewed(
            tr.visit(
                t,
                "remaining",
                paths=("leaving.py",),
                writers=2,
                pin=v.current,
                count=1,
                base="pair",
                flows=r1.flows,
            )
        )
        g1 = replace(
            tr.group_of(r1, r2),
            paths=graph.forms("remaining", ("retry.py", "leaving.py")),
        )
        g2 = Group(digest("waived-u2"), (u2,), (), (), ())
        w = Waiver(grants.PERSON, "Waive u2 group", grants.EXPIRES, g2.group)
        plan = replace(tr.release_of(t, g1, g2), findings=(med_owned,), waivers=(w,))
        assert tr.decide(t, plan).verdict == "allow"
        assert tr.decide(t, replace(plan, findings=r1.findings)).reason == "follow-up"

    # Closed HIGH from g1 moves into waived g2 -> allow; open HIGH -> hold open-blocker.
    with tr.day(graph, "remaining") as t:
        v2 = tr.visit(
            t,
            "pair",
            paths=("retry.py", "retry.py", "leaving.py"),
            writers=3,
            finding="HIGH",
            finding_unit=1,
        )
        h1 = tr.reviewed(v2)
        h2 = tr.reviewed(
            tr.visit(
                t,
                "pair-2",
                paths=("leaving.py",),
                writers=3,
                pin=v2.current,
                count=1,
                prior=h1.findings,
                state="fixed",
                base="pair",
                flows=h1.flows,
            )
        )
        h3 = tr.reviewed(
            tr.visit(
                t,
                "remaining",
                paths=("leaving.py",),
                writers=2,
                pin=v2.current,
                count=2,
                base="pair-2",
                flows=h1.flows,
            )
        )
        g1b = replace(
            tr.group_of(h1, h2, h3),
            paths=graph.forms("remaining", ("retry.py", "leaving.py")),
        )
        g2b = Group(digest("waived-u2b"), (h1.units[1],), (), (), ())
        wb = Waiver(grants.PERSON, "Waive u2b", grants.EXPIRES, g2b.group)
        planb = replace(tr.release_of(t, g1b, g2b), findings=h2.findings, waivers=(wb,))
        assert tr.decide(t, planb).verdict == "allow"
        # Earlier-release findings directly on a waived group (no reviewed rounds at all):
        g_only = Group(
            digest("waived-solo"),
            (h1.units[1],),
            graph.forms("remaining", ("retry.py",)),
            h1.flows,
            (),
        )
        w_only = Waiver(grants.PERSON, "Waive solo", grants.EXPIRES, g_only.group)
        solo_base = replace(tr.release_of(t, g_only), waivers=(w_only,))
        assert tr.decide(t, replace(solo_base, findings=h2.findings)).verdict == "allow"
        assert (
            tr.decide(t, replace(solo_base, findings=h1.findings)).reason
            == "open-blocker"
        )


def test_m10_out_of_order_rounds_in_group_are_rejected(graph: tr.Graph) -> None:
    with tr.day(graph) as t:
        r1 = tr.reviewed(tr.visit(t, finding="HIGH", writers=1))
        r2 = tr.reviewed(
            tr.visit(
                t,
                pin=r1.target.assignment,
                writers=1,
                count=1,
                prior=r1.findings,
                state="fixed",
            )
        )
        out3 = tr.visit(
            t,
            pin=r1.target.assignment,
            writers=1,
            count=2,
            prior=r2.findings,
            state="open",
        ).choice()
        assert out3.reason == "third-high" and out3.review
        # Control: valid ordered (r1, r2) ships.
        assert tr.decide(t, tr.release_of(t, tr.group_of(r1, r2))).verdict == "allow"
        # Reordered (r1, r3_open, r2_fixed) must hold.
        assert (
            tr.decide(t, tr.release_of(t, tr.group_of(r1, out3.review, r2))).reason
            == "round"
        )
        # Reordered UNPROVEN (u2_unproven, u1_confirmed) must hold.
        u1 = tr.reviewed(tr.visit(t, group="unp", writers=1, assessment="CONFIRMED"))
        u2 = tr.reviewed(
            tr.visit(
                t,
                group="unp",
                pin=u1.target.assignment,
                writers=1,
                count=1,
                assessment="UNPROVEN",
            )
        )
        assert tr.decide(t, tr.release_of(t, tr.group_of(u2, u1))).reason == "round"


def test_m11_unit_cannot_ship_in_two_groups(graph: tr.Graph) -> None:
    with tr.day(graph, "b") as t:
        g1_rec = tr.reviewed(
            tr.visit(t, "a", "first", ("retry.py",), writers=1, finding="HIGH")
        )
        g2_rec = tr.reviewed(
            tr.visit(
                t,
                "b",
                "g2",
                ("retry.py", "shared.py"),
                actor="other",
                base="a",
                writers=1,
                count=1,
                prior=g1_rec.findings,
                state="fixed",
            )
        )
        g1, g2 = tr.group_of(g1_rec), tr.group_of(g2_rec)
        p12 = replace(tr.release_of(t, g1, g2), findings=g2_rec.findings)
        p21 = replace(tr.release_of(t, g2, g1), findings=g2_rec.findings)
        assert tr.decide(t, p12).reason == "missing-unit"
        assert tr.decide(t, p21).reason == "missing-unit"


def test_m12_and_decision1_round_counts_carry_in_release_and_reset_with_map(
    graph: tr.Graph,
) -> None:
    # Later release returning unit: count=0 requires verified impact_maps and a different group.
    with tr.day(graph) as t:
        old1 = tr.reviewed(tr.visit(t, finding="HIGH", writers=1))
        # Returning with count=0 WITHOUT impact map -> hold round.
        no_map = tr.visit(
            t,
            group="next-release",
            actor="other",
            writers=1,
            count=0,
            prior=old1.findings,
            state="open",
        )
        assert no_map.choice().reason == "round"
        # Returning with count=0 WITH impact map in a new group -> allow (count=1, keeps open HIGH).
        with_map = replace(
            no_map,
            panel=replace(
                no_map.panel, impact_maps=((old1.units[0], digest("new-impact-map")),)
            ),
        )
        res = with_map.choice()
        assert res.verdict == "allow" and res.review
        assert dict(res.review.counts)[old1.units[0]] == 1
        assert res.review.findings[0].status == "open"
        # Cannot reset count=0 inside the SAME group even with an impact map.
        same_group = tr.visit(
            t,
            pin=old1.target.assignment,
            writers=1,
            count=0,
            prior=old1.findings,
            state="open",
        )
        same_group_map = replace(
            same_group,
            panel=replace(
                same_group.panel,
                impact_maps=((old1.units[0], digest("new-impact-map")),),
            ),
        )
        assert same_group_map.choice().reason == "round"

    # Inside ONE release, resetting count to 0 on move holds round even with an impact map.
    with tr.day(graph, "remaining") as t:
        g1 = tr.departure(t, shared=False, recheck=True)
        third = g1.reviews[-2]
        u2 = third.units[1]
        v_reset = tr.visit(
            t,
            "remaining",
            "moved",
            ("retry.py",),
            actor="other",
            unit="one-2",
            writers=1,
            count=0,
            prior=third.findings,
            state="fixed",
            base="pair-3",
        )
        v_reset = replace(
            v_reset,
            panel=replace(
                v_reset.panel, impact_maps=((u2, digest("same-release-map")),)
            ),
        )
        reset_rec = tr.reviewed(v_reset)
        assert (
            tr.decide(t, tr.release_of(t, g1, tr.group_of(reset_rec))).reason == "round"
        )
        assert (
            tr.decide(t, tr.release_of(t, tr.group_of(reset_rec), g1)).reason == "round"
        )
        # Control: carrying count=3 -> 4 and fixing ships in both orders.
        carried_rec = tr.reviewed(
            tr.visit(
                t,
                "remaining",
                "moved-ok",
                ("retry.py",),
                actor="other",
                unit="one-2",
                writers=1,
                count=3,
                prior=third.findings,
                state="fixed",
                base="pair-3",
            )
        )
        assert (
            tr.decide(t, tr.release_of(t, g1, tr.group_of(carried_rec))).verdict
            == "allow"
        )
        assert (
            tr.decide(t, tr.release_of(t, tr.group_of(carried_rec), g1)).verdict
            == "allow"
        )


def test_decision5_separate_settlement_and_second_settlement_after_withdrawal(
    graph: tr.Graph,
) -> None:
    with tr.day(graph) as t:
        first = tr.reviewed(tr.visit(t, finding="HIGH", writers=1))
        # Old overloaded shape (person set, decision=None, evidence set) is refused.
        old_shape = replace(
            first.findings[0], person=grants.PERSON, evidence=digest("legacy-dec")
        )
        assert (
            tr.decide(
                t, replace(tr.release_of(t, tr.group_of(first)), findings=(old_shape,))
            ).reason
            == "findings"
        )
        # Separate settlement: settle -> withdraw -> replay old decision holds -> new decision allows!
        dec1 = digest("decision-1")
        settled1 = replace(first.findings[0], person=grants.PERSON, decision=dec1)
        r2 = tr.reviewed(
            tr.visit(
                t,
                pin=first.target.assignment,
                writers=1,
                count=1,
                prior=(settled1,),
                state="disputed",
            )
        )
        assert r2.findings == (settled1,)
        wd = replace(grants.PERSON, source_digest=digest("withdraw-1"))
        withdrawn_prior = replace(settled1, withdrawn_by=wd)
        r3_out = tr.visit(
            t,
            pin=first.target.assignment,
            writers=1,
            count=2,
            prior=(withdrawn_prior,),
            state="open",
        ).choice()
        assert r3_out.reason == "third-high" and r3_out.review
        assert r3_out.review.findings[0].person is None
        assert r3_out.review.findings[0].decision is None
        assert r3_out.review.findings[0].withdrawn_by == wd
        plan = tr.release_of(t, tr.group_of(first, r2, r3_out.review))
        # Replaying the already-withdrawn decision1 must hold!
        assert tr.decide(t, replace(plan, findings=(settled1,))).reason == "findings"
        # A brand-new second settlement after withdrawal ships!
        p2 = replace(grants.PERSON, source_digest=digest("person-2"))
        settled2 = replace(
            r3_out.review.findings[0],
            person=p2,
            decision=digest("decision-2"),
            withdrawn_by=None,
        )
        assert tr.decide(t, replace(plan, findings=(settled2,))).verdict == "allow"
    # Reviewer closure evidence stays distinct from settlement decision even if settled then withdrawn.
    with tr.day(graph) as t:
        closed = tr.reviewed(tr.visit(t, writers=1, finding="HIGH"))
        fixed = tr.reviewed(
            tr.visit(
                t,
                pin=closed.target.assignment,
                writers=1,
                count=1,
                prior=closed.findings,
                state="fixed",
            )
        )
        both = replace(fixed.findings[0], person=grants.PERSON, decision=dec1)
        assert both.evidence == fixed.answer and both.decision == dec1
        undone = replace(both, withdrawn_by=wd)
        assert undone.evidence == fixed.answer


def test_decision4_old_record_shape_refused_and_hash_fields_pinned(
    graph: tr.Graph,
) -> None:
    assert [f.name for f in fields(Finding)] == [
        "unit",
        "origin",
        "reviewer",
        "ratings",
        "status",
        "by",
        "evidence",
        "owner",
        "person",
        "decision",
        "withdrawn_by",
    ]
    assert [f.name for f in fields(Review)] == [
        "target",
        "units",
        "reviewer",
        "contributions",
        "flows",
        "packet",
        "answer",
        "findings",
        "counts",
        "verdict",
        "context",
    ]
    with tr.day(graph) as t:
        rec = tr.reviewed(tr.visit(t, writers=1))
        # Exact serialized keys of what release() hashes are pinned.
        hashed_dict = asdict(rec)
        assert list(hashed_dict) == [f.name for f in fields(Review)]
        assert canonical([hashed_dict])
        # Old-shape record (empty contributors on a form, or non-Review object) -> hold record-format.
        empty_contrib = replace(rec, contributions=((rec.contributions[0][0], ()),))
        bad_group = replace(tr.group_of(rec), reviews=(empty_contrib,))
        assert tr.decide(t, tr.release_of(t, bad_group)).reason == "record-format"
        legacy_obj = cast(Review, {"paths": rec.paths})
        legacy_group = replace(tr.group_of(rec), reviews=(legacy_obj,))
        assert (
            tr.decide(
                t,
                replace(tr.release_of(t, tr.group_of(rec)), groups=(legacy_group,)),
                t.offer(tr.release_of(t, tr.group_of(rec))),
            ).reason
            == "record-format"
        )


def test_decision9_fix_missing_finding_or_non_shipping_unit_rejected(
    graph: tr.Graph,
) -> None:
    with tr.day(graph, "mode", "a") as t:
        rec = tr.reviewed(tr.visit(t, finding="LOW", writers=1))
        plan = tr.release_of(t, tr.group_of(rec))
        good_fix = Fix(
            rec.paths,
            graph.forms("mode", ("retry.py",)),
            rec.findings[0].origin,
            (digest("successor"),),
            grants.LEAD,
            digest("checked"),
        )
        assert tr.decide(t, replace(plan, fixes=(good_fix,))).verdict == "allow"
        # Missing origin -> hold findings (not unavailable!).
        missing_origin = replace(rec.findings[0].origin, key="F-99")
        bad_missing = replace(good_fix, finding=missing_origin)
        assert tr.decide(t, replace(plan, fixes=(bad_missing,))).reason == "findings"
        # Finding tied to a non-shipping unit -> hold findings.
        departed_finding = replace(
            rec.findings[0], unit=digest("not-shipping"), origin=missing_origin
        )
        assert (
            tr.decide(
                t,
                replace(
                    plan,
                    findings=(*plan.findings, departed_finding),
                    fixes=(bad_missing,),
                ),
            ).reason
            == "findings"
        )


def test_release_decision_is_invariant_under_list_shuffles(graph: tr.Graph) -> None:
    with tr.day(graph, "remaining") as t:
        v = tr.visit(
            t,
            "pair",
            paths=("retry.py", "retry.py", "leaving.py"),
            writers=3,
            finding="LOW",
            finding_unit=1,
        )
        r1 = tr.reviewed(v)
        r2 = tr.reviewed(
            tr.visit(
                t,
                "remaining",
                paths=("leaving.py",),
                writers=2,
                pin=v.current,
                count=1,
                base="pair",
                flows=r1.flows,
            )
        )
        g1 = replace(
            tr.group_of(r1, r2),
            paths=graph.forms("remaining", ("retry.py", "leaving.py")),
        )
        escalated = replace(r1.findings[0], ratings=("LOW", "HIGH"))
        g2 = tr.group_of(
            tr.reviewed(
                tr.visit(
                    t,
                    "remaining",
                    "moved",
                    paths=("retry.py",),
                    actor="other",
                    unit="one-2",
                    writers=1,
                    count=1,
                    prior=(escalated,),
                    state="fixed",
                    base="pair",
                    flows=r1.flows,
                )
            )
        )
        g3_rec = tr.reviewed(
            tr.visit(
                t,
                "remaining",
                "third",
                paths=("retry.py",),
                actor="third",
                unit="three",
                writers=1,
                finding="MEDIUM",
                base="pair",
                flows=r1.flows,
            )
        )
        med_owned = replace(g3_rec.findings[0], owner=grants.LEAD)
        g3 = tr.group_of(g3_rec)
        g4 = Group(digest("waived-g4"), (digest("four"),), (), (), ())
        w4 = Waiver(grants.PERSON, "Waive g4", grants.EXPIRES, g4.group)
        base_plan = replace(
            tr.release_of(t, g1, g2, g3, g4),
            findings=(*g2.reviews[-1].findings, med_owned),
            waivers=(w4,),
        )
        baseline = tr.decide(t, base_plan)
        assert baseline.verdict == "allow" and baseline.reviewers == 3
        rng = random.Random(42)
        for _ in range(12):
            groups = list(base_plan.groups)
            fnds = list(base_plan.findings)
            waivs = list(base_plan.waivers)
            rng.shuffle(groups)
            rng.shuffle(fnds)
            rng.shuffle(waivs)
            shuffled: Release = replace(
                base_plan,
                groups=tuple(groups),
                findings=tuple(fnds),
                waivers=tuple(waivs),
            )
            out = tr.decide(t, shuffled)
            assert (out.verdict, out.reason, out.reviewers) == (
                baseline.verdict,
                baseline.reason,
                baseline.reviewers,
            )
