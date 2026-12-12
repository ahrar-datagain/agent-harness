"""Focused tests for judged forms, two-stage departure clearing, waivers, walks and DAG comparisons."""

import random
import time
from dataclasses import replace
from typing import Any

import pytest

from harness_core.checks import brief, review
from harness_core.checks.review import (
    Comparison,
    Form,
    Group,
    Release,
    Waiver,
)
from harness_core.checks.review_findings import Hold

from . import scope_fixtures as grants
from . import test_review as tr
from .scope_fixtures import digest


@pytest.fixture(scope="module")
def graph() -> Any:
    with tr.history() as data:
        yield data


def _add_after_remaining_commit(graph: tr.Graph) -> tuple[tr.Graph, str, Form]:
    """Extend an in-memory Graph copy with one commit re-adding leaving.py after remaining."""
    name = "after-remaining"
    state = {
        **graph.states["remaining"],
        "leaving.py": "100644 blob " + digest("new-leaving")[:40],
    }
    head = digest("head-after-remaining")[:40]
    tree = digest("tree-after-remaining")[:40]
    heads = {**graph.heads, name: head}
    trees = {**graph.trees, name: tree}
    states = {**graph.states, name: state}
    parents = {**graph.parents, name: graph.parents["remaining"] | {name}}
    ext = tr.Graph(
        heads, trees, states, parents, {**graph.direct_parents, name: ("remaining",)}
    )
    return ext, name, ext.form(name, "leaving.py")


def test_r2_03_unrelated_group_cannot_clear_departed_unit_lines(
    graph: tr.Graph,
) -> None:
    with tr.day(graph, "pair-3") as t:
        g1 = tr.departure(t, shared=False, recheck=False)
        assert tr.decide(t, tr.release_of(t, g1)).reason == "stale"
        # Unrelated g2 touches leaving.py keeping u2's unfixed line without seeing u2's HIGH.
        g2_rec = tr.reviewed(
            tr.visit(
                t,
                "pair-3",
                "unrelated",
                ("leaving.py",),
                actor="other",
                unit="three",
                writers=1,
                base="pair-2",
                flows=g1.flows,
            )
        )
        assert tr.decide(t, tr.release_of(t, g1, tr.group_of(g2_rec))).reason == "stale"
        # Control: a group carrying u2 and its finding history clears leaving.py.
        pin = tr.confirm(t.db, "carrier", "moved")
        carry_rec = tr.reviewed(
            tr.visit(
                t,
                "pair-3",
                "moved",
                ("leaving.py",),
                pin=pin,
                actor="carrier",
                unit="one-2",
                writers=1,
                base="pair-2",
                prior=g1.reviews[-2].findings,
                state="fixed",
                count=3,
                flows=g1.flows,
            )
        )
        assert (
            tr.decide(t, tr.release_of(t, g1, tr.group_of(carry_rec))).verdict
            == "allow"
        )


def test_e12_x_e14_two_stage_clearing_allows_later_unrelated_group_edit(
    graph: tr.Graph,
) -> None:
    ext, later_name, _ = _add_after_remaining_commit(graph)
    with tr.day(ext, later_name) as t:
        # g1 removes u2's code and rechecks leaving.py at remaining (Stage 1 clears).
        v = tr.visit(
            t,
            "pair",
            paths=("retry.py", "retry.py", "leaving.py"),
            writers=3,
            finding="HIGH",
            finding_unit=1,
        )
        g1 = tr.after_departure(v, handover=False, remaining="remaining", recheck=True)
        # Later unrelated g2 adds new content to leaving.py on top of remaining (Stage 2).
        g2_rec = tr.reviewed(
            tr.visit(
                t,
                later_name,
                "later-unrelated",
                ("leaving.py",),
                actor="other",
                unit="three",
                writers=1,
                base="remaining",
                flows=g1.flows,
            )
        )
        assert (
            tr.decide(t, tr.release_of(t, g1, tr.group_of(g2_rec))).verdict == "allow"
        )
        # Control 2: if g2 omits g1's workflow on shared leaving.py, holds shared-workflow.
        g2_missing_flow = tr.reviewed(
            tr.visit(
                t,
                later_name,
                "later-badflow",
                ("leaving.py",),
                actor="third",
                unit="four",
                writers=1,
                base="remaining",
                flows=("export",),
            )
        )
        assert (
            tr.decide(t, tr.release_of(t, g1, tr.group_of(g2_missing_flow))).reason
            == "shared-workflow"
        )
    # Control 1: if g1 never rechecked leaving.py at remaining, g2 cannot clear it.
    with tr.day(ext, later_name) as t2:
        g1_no_recheck = replace(
            tr.after_departure(
                tr.visit(
                    t2,
                    "pair",
                    paths=("retry.py", "retry.py", "leaving.py"),
                    writers=3,
                    finding="HIGH",
                    finding_unit=1,
                ),
                handover=False,
                remaining="remaining",
                recheck=False,
            ),
            paths=ext.forms("remaining", ("retry.py",)),
        )
        g2_rec2 = tr.reviewed(
            tr.visit(
                t2,
                later_name,
                "later-unrelated",
                ("leaving.py",),
                actor="other",
                unit="three",
                writers=1,
                base="remaining",
                flows=g1_no_recheck.flows,
            )
        )
        assert (
            tr.decide(t2, tr.release_of(t2, g1_no_recheck, tr.group_of(g2_rec2))).reason
            == "stale"
        )


def test_decision2_dissolved_group_keeps_closures_and_departures_visible(
    graph: tr.Graph,
) -> None:
    # (a) Dissolved group stays in r.groups with units=(), keeps its closure visible, 0 shipping reviewers.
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
        dissolved = Group(r1.target.group, (), (), (), (r1, r2))
        moved = tr.reviewed(
            tr.visit(
                t,
                group="gnew",
                actor="other",
                writers=1,
                count=2,
                prior=r2.findings,
                state="fixed",
            )
        )
        g_new = tr.group_of(moved)
        plan = tr.release_of(t, dissolved, g_new)
        out = tr.decide(t, plan)
        assert out.verdict == "allow" and out.reviewers == 1
        # Order-independent with dissolved group listed second.
        out_rev = tr.decide(t, tr.release_of(t, g_new, dissolved))
        assert out_rev.verdict == "allow" and out_rev.reviewers == 1
        # Control: release with ONLY a dissolved group (0 shipping units) holds missing-unit.
        assert tr.decide(t, tr.release_of(t, dissolved)).reason == "missing-unit"
        # Control: empty phantom group (units=(), reviews=()) holds missing-unit.
        phantom = Group(digest("phantom"), (), (), (), ())
        assert tr.decide(t, tr.release_of(t, g_new, phantom)).reason == "missing-unit"

    # (b) Dissolved group with unremoved broken code: unrelated g2 cannot clear it; carrier can.
    with tr.day(graph, "pair-3") as t:
        v = tr.visit(
            t,
            "pair-2",
            paths=("leaving.py",),
            writers=1,
            unit="one-2",
            finding="HIGH",
            base="pair",
        )
        d1 = tr.reviewed(v)
        dissolved = Group(d1.target.group, (), (), (), (d1,))
        g_other = tr.group_of(
            tr.reviewed(
                tr.visit(
                    t,
                    "pair-3",
                    "unrelated",
                    ("retry.py", "leaving.py"),
                    actor="other",
                    unit="u1",
                    writers=1,
                    base="base",
                    flows=d1.flows,
                )
            )
        )
        assert tr.decide(t, tr.release_of(t, dissolved, g_other)).reason == "stale"
        # Carrier taking over one-2 clears leaving.py and ships.
        g_ship = tr.group_of(
            tr.reviewed(
                tr.visit(
                    t,
                    "pair-3",
                    "base-work",
                    ("retry.py",),
                    actor="third",
                    unit="u1",
                    writers=1,
                    base="base",
                    flows=d1.flows,
                )
            )
        )
        g_carry = tr.group_of(
            tr.reviewed(
                tr.visit(
                    t,
                    "pair-3",
                    "carrier",
                    ("leaving.py",),
                    actor="fourth",
                    unit="one-2",
                    writers=1,
                    count=1,
                    prior=d1.findings,
                    state="fixed",
                    base="pair-2",
                    flows=d1.flows,
                )
            )
        )
        out = tr.decide(t, tr.release_of(t, dissolved, g_ship, g_carry))
        assert out.verdict == "allow" and out.reviewers == 2

    # (c) Dissolved group whose file was completely removed back to base ships with another group.
    with tr.day(graph, "remaining") as t:
        d1 = tr.reviewed(
            tr.visit(
                t,
                "pair-2",
                paths=("leaving.py",),
                writers=1,
                unit="one-2",
                finding="HIGH",
                base="pair",
            )
        )
        dissolved = Group(d1.target.group, (), (), (), (d1,))
        g_ship = tr.group_of(
            tr.reviewed(
                tr.visit(
                    t,
                    "remaining",
                    "survivor",
                    ("retry.py",),
                    actor="other",
                    unit="u1",
                    writers=1,
                    base="base",
                    flows=d1.flows,
                )
            )
        )
        out = tr.decide(t, tr.release_of(t, dissolved, g_ship))
        assert out.verdict == "allow" and out.reviewers == 1

    # (d) Dissolved group had open HIGH, unit moves to g_new and fixes it:
    #     must ship in BOTH (dissolved, g_new) and (g_new, dissolved) orders!
    with tr.day(graph) as t:
        d_open = tr.reviewed(tr.visit(t, finding="HIGH", writers=1))
        dissolved = Group(d_open.target.group, (), (), (), (d_open,))
        g_new = tr.group_of(
            tr.reviewed(
                tr.visit(
                    t,
                    group="gnew-fix",
                    actor="other",
                    writers=1,
                    count=1,
                    prior=d_open.findings,
                    state="fixed",
                )
            )
        )
        assert tr.decide(t, tr.release_of(t, dissolved, g_new)).verdict == "allow"
        assert tr.decide(t, tr.release_of(t, g_new, dissolved)).verdict == "allow"


def test_m06_unproven_last_round_ships_under_group_waiver_with_rounds_kept(
    graph: tr.Graph,
) -> None:
    with tr.day(graph) as t:
        rec = tr.reviewed(tr.visit(t, assessment="UNPROVEN", writers=1))
        g = tr.group_of(rec)
        plan = tr.release_of(t, g)
        assert tr.decide(t, plan).reason == "unproven"
        # Group waiver keeping g.reviews allows release with reviewers == 0.
        w_grp = Waiver(grants.PERSON, "Accept unproven", grants.EXPIRES, g.group)
        out = tr.decide(t, replace(plan, waivers=(w_grp,)))
        assert out.verdict == "allow" and out.reviewers == 0 and out.waived == (w_grp,)
        # Path waiver alone does NOT waive an UNPROVEN last round.
        w_path = Waiver(grants.PERSON, "Waive path only", grants.EXPIRES, paths=g.paths)
        assert tr.decide(t, replace(plan, waivers=(w_path,))).reason == "unproven"
        # Control: if the UNPROVEN round also opened a HIGH finding, group waiver STILL holds open-blocker!
        rec_hi = tr.reviewed(
            tr.visit(
                t, group="unp-hi", assessment="UNPROVEN", finding="HIGH", writers=1
            )
        )
        g_hi = tr.group_of(rec_hi)
        w_hi = Waiver(grants.PERSON, "Accept unproven", grants.EXPIRES, g_hi.group)
        assert (
            tr.decide(t, replace(tr.release_of(t, g_hi), waivers=(w_hi,))).reason
            == "open-blocker"
        )


def test_m07_unrelated_waived_group_cannot_exempt_departed_or_unreviewed_shared_path(
    graph: tr.Graph,
) -> None:
    # (a) Departed unit on paper in g1 + unrelated waived g2 listing leaving.py -> hold stale.
    with tr.day(graph, "pair-3") as t:
        g1 = tr.departure(t, shared=False, recheck=False)
        g2_waived = Group(
            digest("waived-g2"),
            (digest("three"),),
            graph.forms("pair-3", ("leaving.py",)),
            g1.flows,
            (),
        )
        w2 = Waiver(grants.PERSON, "Skip g2", grants.EXPIRES, g2_waived.group)
        assert (
            tr.decide(t, replace(tr.release_of(t, g1, g2_waived), waivers=(w2,))).reason
            == "stale"
        )
        # Control: explicit path waiver on exact shipped form DOES allow.
        w_path = Waiver(
            grants.PERSON,
            "Explicitly waive leaving.py",
            grants.EXPIRES,
            paths=graph.forms("pair-3", ("leaving.py",)),
        )
        assert (
            tr.decide(t, replace(tr.release_of(t, g1), waivers=(w_path,))).verdict
            == "allow"
        )

    # (b) Unwaived g1 reviewed retry.py at a, unreviewed edit changed retry.py to mode;
    #     unrelated waived g2 listing retry.py@mode must NOT exempt g1's stale obligation!
    with tr.day(graph, "mode") as t:
        g1 = tr.group_of(
            tr.reviewed(tr.visit(t, "a", "first", ("retry.py",), writers=1))
        )
        g2_waived = Group(
            digest("waived-mode"),
            (digest("three"),),
            graph.forms("mode", ("retry.py",)),
            g1.flows,
            (),
        )
        w2 = Waiver(grants.PERSON, "Skip g2", grants.EXPIRES, g2_waived.group)
        assert (
            tr.decide(t, replace(tr.release_of(t, g1, g2_waived), waivers=(w2,))).reason
            == "stale"
        )

    # (c) Legitimate waived group owning a disjoint path AFTER an unwaived group's commit ships.
    with tr.day(graph, "c") as t:
        g1 = tr.group_of(
            tr.reviewed(tr.visit(t, "a", "first", ("retry.py",), writers=1))
        )
        g2 = tr.group_of(
            tr.reviewed(
                tr.visit(
                    t,
                    "b",
                    "second",
                    ("retry.py", "shared.py"),
                    base="a",
                    unit="two",
                    writers=1,
                )
            )
        )
        g3_waived = Group(
            digest("waived-after"),
            (digest("three"),),
            graph.forms("c", ("cli.py",)),
            g1.flows,
            (),
        )
        w3 = Waiver(
            grants.PERSON, "Skip cli-only group", grants.EXPIRES, g3_waived.group
        )
        out = tr.decide(t, replace(tr.release_of(t, g1, g2, g3_waived), waivers=(w3,)))
        assert out.verdict == "allow" and out.reviewers == 2


def test_m09_walks_order_independence_and_no_parallel_branch_union(
    graph: tr.Graph,
) -> None:
    with tr.day(graph, "b") as t:
        g1 = tr.group_of(tr.reviewed(tr.visit(t, "a", "first", ("retry.py",))))
        g2 = tr.group_of(
            tr.reviewed(
                tr.visit(
                    t, "b", "second", ("retry.py", "shared.py"), base="a", unit="two"
                )
            )
        )
        plan = tr.release_of(t, g1, g2)
        walk_b = t.walk
        assert walk_b is not None
        with tr.day(graph, "a") as ta:
            walk_a = ta.walk
            assert walk_a is not None
        # Both orders of (walk_a, walk_b) succeed in _compare.
        review._compare(  # pyright: ignore[reportPrivateUsage]
            replace(plan, walks=((("submit",), walk_a), (("submit",), walk_b))),
            grants.LEAD,
        )
        review._compare(  # pyright: ignore[reportPrivateUsage]
            replace(plan, walks=((("submit",), walk_b), (("submit",), walk_a))),
            grants.LEAD,
        )

    # Control: merged parallel branches a and side cannot pass with walk_a + walk_side alone!
    with tr.day(graph, "merged") as t:
        g1 = tr.group_of(tr.reviewed(tr.visit(t, "a", "first", ("retry.py",))))
        g2 = tr.group_of(
            tr.reviewed(
                tr.visit(t, "side", "second", ("cli.py",), unit="two", base="base")
            )
        )
        comb = tr.group_of(
            tr.reviewed(
                tr.visit(
                    t,
                    "merged",
                    "comb",
                    ("retry.py", "cli.py"),
                    unit="three",
                    base="base",
                )
            )
        )
        plan = tr.release_of(t, g1, g2, comb)
        with tr.day(graph, "a") as ta:
            walk_a = ta.walk
            assert walk_a is not None
        with tr.day(graph, "side") as ts:
            walk_side = ts.walk
            assert walk_side is not None
        for order in (
            ((("submit",), walk_a), (("submit",), walk_side)),
            ((("submit",), walk_side), (("submit",), walk_a)),
        ):
            with pytest.raises(Hold, match="walk-mismatch"):
                review._compare(replace(plan, walks=order), grants.LEAD)  # pyright: ignore[reportPrivateUsage]


def test_m13_new_reviewer_after_departure_requires_departed_context_in_brief(
    graph: tr.Graph,
) -> None:
    with tr.day(graph, "pair-3") as t:
        v = tr.visit(
            t,
            "pair",
            paths=("retry.py", "retry.py", "leaving.py"),
            writers=3,
            finding="HIGH",
            finding_unit=1,
        )
        first = tr.reviewed(v)
        second = tr.reviewed(
            tr.visit(
                t,
                "pair-2",
                paths=("retry.py", "retry.py", "leaving.py"),
                writers=3,
                count=1,
                prior=first.findings,
                state="disputed",
                pin=v.current,
                base="pair",
                flows=first.flows,
            )
        )
        third_out = tr.visit(
            t,
            "pair-3",
            paths=("leaving.py",),
            writers=3,
            count=2,
            prior=second.findings,
            state="open",
            pin=v.current,
            base="pair-2",
            flows=first.flows,
        ).choice()
        assert third_out.reason == "third-high" and third_out.review
        ended = tr.change(t, tr.proposal(t.db, "observer"), v.current, "terminated")
        r2_pin = tr.confirm(t.db, "brandnew", released=ended)

        # (1) Blind replacement R2 (no departed_context): accept succeeds, release MUST hold stale!
        blind = tr.reviewed(
            tr.visit(
                t,
                "pair-3",
                paths=("leaving.py",),
                writers=2,
                count=3,
                prior=(),
                pin=r2_pin,
                actor="brandnew",
                base="pair-2",
                flows=first.flows,
            )
        )
        blind_group = replace(
            tr.group_of(first, second, third_out.review, blind),
            paths=graph.forms("pair-3", ("retry.py", "leaving.py")),
        )
        assert tr.decide(t, tr.release_of(t, blind_group)).reason == "stale"

        # (2) Replacement R2 WITH departed_context shown in brief:
        #     - brief allows without recheck on u2's finding
        #     - brief refuses if R2 tries to answer/recheck u2's departed_context finding
        #     - accept does not charge a round to u2 and records shown context
        #     - release allows!
        dep_finding = third_out.review.findings[0]
        base_v = tr.visit(
            t,
            "pair-3",
            paths=("leaving.py",),
            writers=2,
            count=3,
            prior=(),
            pin=r2_pin,
            actor="brandnew",
            base="pair-2",
            flows=first.flows,
        )
        ctx_item = brief.Item(
            dep_finding.origin.key,
            dep_finding.origin.source,
            "Departed unit open HIGH context.",
            None,
            dep_finding.origin,
            dep_finding.status,
            "departed_context",
            None,
        )
        inv = base_v.wire.evidence.inventory
        inv_with = replace(
            inv,
            manifest=replace(inv.manifest, findings=(*inv.manifest.findings, ctx_item)),
        )
        pkt_with = replace(
            base_v.wire.packet,
            manifest=replace(
                base_v.wire.packet.manifest,
                findings=(*base_v.wire.packet.manifest.findings, ctx_item),
            ),
        )
        wire_pkt = brief.render(pkt_with, base_v.wire.request.form)
        from hashlib import sha256

        req_with = replace(base_v.wire.request, dispatch=sha256(wire_pkt).hexdigest())
        ev_with = replace(base_v.wire.evidence, inventory=inv_with, packet=wire_pkt)
        wire_with = replace(
            base_v.wire, request=req_with, packet=pkt_with, evidence=ev_with
        )
        # Verify brief refuses if sender omits departed_context from packet!
        wire_omitted = replace(
            wire_with,
            packet=base_v.wire.packet,
            request=replace(
                req_with, dispatch=sha256(base_v.wire.evidence.packet).hexdigest()
            ),
            evidence=replace(ev_with, packet=base_v.wire.evidence.packet),
        )
        assert wire_omitted.check().reason == "missing-finding"
        # Verify brief refuses if R2 tries to submit a Recheck answering departed_context!
        assert wire_with.answer is not None
        bad_recheck = brief.Recheck(
            dep_finding.origin,
            graph.trees["pair-3"],
            "fixed",
            wire_with.answer.anchors[0].key,
        )
        bad_ans = replace(wire_with.answer, rechecks=(bad_recheck,))
        bad_ans_wire = brief.render(bad_ans, req_with.form)
        wire_answered = replace(
            wire_with,
            answer=bad_ans,
            evidence=replace(ev_with, answer=bad_ans_wire),
        )
        assert wire_answered.check().reason == "inventory"
        # Valid check with departed_context shown and unanswered:
        assert wire_with.check().verdict == "allow"
        informed_v = replace(
            base_v,
            wire=wire_with,
            panel=replace(base_v.panel, departed_findings=(dep_finding,)),
        )
        informed = tr.reviewed(informed_v)
        assert dep_finding.unit not in informed.units
        assert dep_finding.unit not in dict(informed.counts)
        assert informed.findings == ()
        assert informed.context == (dep_finding.origin,)
        ok_group = replace(
            tr.group_of(first, second, third_out.review, informed),
            paths=graph.forms("pair-3", ("retry.py", "leaving.py")),
        )
        assert tr.decide(t, tr.release_of(t, ok_group)).verdict == "allow"


def test_m14_signed_fix_chain_is_order_independent_and_rejects_cycles(
    graph: tr.Graph,
) -> None:
    with tr.day(graph, "signed-twice", "c") as t:
        first = tr.group_of(tr.reviewed(tr.visit(t)))
        second = tr.reviewed(
            tr.visit(
                t,
                "b",
                "second",
                ("retry.py", "shared.py"),
                base="a",
                unit="two",
                finding="LOW",
            )
        )
        third = tr.group_of(
            tr.reviewed(tr.visit(t, "c", "third", ("cli.py",), base="b", unit="three"))
        )
        plan = tr.release_of(t, first, tr.group_of(second), third)
        fix1 = tr.sign(graph, second, "b", "signed", "shared.py")
        fix2 = tr.sign(graph, second, "signed", "signed-twice", "shared.py")
        assert tr.decide(t, replace(plan, fixes=(fix1, fix2))).verdict == "allow"
        assert tr.decide(t, replace(plan, fixes=(fix2, fix1))).verdict == "allow"
        # Full shuffle across groups, fixes, findings!
        base_ok = replace(plan, fixes=(fix1, fix2))
        rng = random.Random(7)
        for _ in range(8):
            gs = list(base_ok.groups)
            fxs = list(base_ok.fixes)
            fnds = list(base_ok.findings)
            rng.shuffle(gs)
            rng.shuffle(fxs)
            rng.shuffle(fnds)
            assert (
                tr.decide(
                    t,
                    replace(
                        base_ok,
                        groups=tuple(gs),
                        fixes=tuple(fxs),
                        findings=tuple(fnds),
                    ),
                ).verdict
                == "allow"
            )
        # Control: cyclic unanchored fixes hold stale even alongside valid fixes.
        fa: Form = ("main", "shared.py", digest("cycle-a"))
        fb: Form = ("main", "shared.py", digest("cycle-b"))
        cyc1 = replace(fix1, before=(fa,), after=(fb,))
        cyc2 = replace(fix1, before=(fb,), after=(fa,))
        assert tr.decide(t, replace(plan, fixes=(cyc1, cyc2))).reason == "stale"
        assert (
            tr.decide(t, replace(plan, fixes=(fix1, fix2, cyc1, cyc2))).reason
            == "stale"
        )


@pytest.mark.parametrize("n_groups", [1, 50, 1000])
def test_decision7_linear_comparison_cost_at_1_50_1000_groups(
    graph: tr.Graph, n_groups: int
) -> None:
    with tr.day(graph) as t:
        base_rec = tr.reviewed(tr.visit(t, writers=1))
        revs = [digest(f"lin-tree-{i}") for i in range(n_groups + 1)]
        forms = [("main", f"p-{i}.py", digest(f"v-{i}")) for i in range(n_groups)]
        absents = [("main", f"p-{i}.py", None) for i in range(n_groups)]
        # Linear parent-edge comparisons: G+1 nodes, G parent edges, G change pairs total.
        comps = [Comparison(revs[0], ())]
        for i in range(n_groups):
            comps.append(
                Comparison(revs[i + 1], ((revs[i], ((absents[i], forms[i]),)),))
            )
        total_edges = sum(len(c.parents) for c in comps)
        total_changes = sum(len(ch) for c in comps for _, ch in c.parents)
        assert len(comps) == n_groups + 1
        assert total_edges == n_groups
        assert total_changes == n_groups
        groups: list[Group] = []
        for i in range(n_groups):
            gid = digest(f"lg-{i}")
            uid = digest(f"lu-{i}")
            exp = brief.Export(
                "main",
                digest("head-0")[:40],
                digest(f"head-{i + 1}")[:40],
                f"lin-tree-{i + 1}",
            )
            rec = replace(
                base_rec,
                target=replace(base_rec.target, group=gid, exports=(exp,)),
                units=(uid,),
                contributions=((forms[i], (uid,)),),
                counts=((uid, 1),),
            )
            groups.append(Group(gid, (uid,), (forms[i],), base_rec.flows, (rec,)))
        ship_exp = brief.Export(
            "main",
            digest("head-0")[:40],
            digest(f"head-{n_groups}")[:40],
            f"lin-tree-{n_groups}",
        )
        gate = tr.issue_gate(t.project, f"lin-tree-{n_groups}", t.context.leadership)
        assert t.walk is not None
        w_req, w_gate, w_out = t.walk
        w_req_n = replace(
            w_req,
            plan=replace(
                w_req.plan, suite=replace(w_req.plan.suite, revision=revs[-1])
            ),
        )
        rel = Release(
            revs[0],
            (ship_exp,),
            tuple(comps),
            tuple(groups),
            gate,
            ((base_rec.flows, (w_req_n, w_gate, w_out)),),
            base_rec.flows,
            (),
        )
        t0 = time.perf_counter()
        review._compare(rel, grants.LEAD)  # pyright: ignore[reportPrivateUsage]
        elapsed_ms = (time.perf_counter() - t0) * 1000
        print(
            f"linear_chain G={n_groups}: nodes={len(comps)} edges={total_edges} "
            f"changes={total_changes} compare_ms={elapsed_ms:.1f}"
        )
        assert elapsed_ms < 5000


def test_decision8_authority_verify_counts_checked_proofs(graph: tr.Graph) -> None:
    """Decision 8: _Authority.verify uses a Counter so duplicate checked items match by multiplicity."""
    with tr.day(graph) as t:
        rec = tr.reviewed(tr.visit(t, writers=1))
        g = tr.group_of(rec)
        plan = tr.release_of(t, g)
        assert t.walk is not None
        dup_plan = replace(plan, walks=(*plan.walks, (("export",), t.walk)))
        call = t.offer(plan)
        walk_rows = [row for row in call.batch.records if row.issued == t.walk]
        assert len(walk_rows) == 1
        rev_key = next(
            row.source.record
            for row in call.batch.records
            for k, _ in row.uses
            if k.stage == "reviewed"
        )
        auth = review._Authority(  # pyright: ignore[reportPrivateUsage]
            dup_plan,
            lambda _r, _q, _s, _b: True,
            {rev_key: review.revision(rec.target.exports)},
        )
        # Missing the second identical walk proof must fail.
        assert auth.verify(call.request, call.submission, call.batch) is False
        # Providing both walk proofs succeeds regardless of record order.
        both = replace(call.batch, records=(*call.batch.records, walk_rows[0]))
        assert auth.verify(call.request, call.submission, both) is True
        rev_both = replace(call.batch, records=tuple(reversed(both.records)))
        assert auth.verify(call.request, call.submission, rev_both) is True
