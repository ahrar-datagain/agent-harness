"""Independent plain-event reference oracle for 4B carry verification.

Built solely from build/4b/MAP_CARRY.md. Imports nothing from checks/challenges.py
and never inspects PinFate or View.fate; reads only plain stored Event objects
and calls decisions.contract.classify as the shared single-step repeat rule.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from harness_core import clock
from harness_core.decisions import contract
from harness_core.decisions import model as d


@dataclass(frozen=True, slots=True)
class StoredEvent:
    pin: d.VersionRef
    event: d.Event


@dataclass(frozen=True, slots=True)
class CarryLink:
    current: d.VersionRef
    original: d.VersionRef
    body: d.PremiseCheckpoint | d.Observation
    run: str


@dataclass(frozen=True, slots=True)
class ReferenceVerdict:
    verdict: Literal["allow", "hold"]
    reason: str | None = None
    remedy: str | None = None


_TIER: dict[str, int] = {
    "unproved": 50,
    "revoked": 40,
    "failed": 30,
    "unanchored": 20,
    "checklist-only": 15,
    "late": 10,
    "decision_order": 5,
}


def _belongs(pin: d.VersionRef, parent: d.VersionRef, *, renewed: bool = False) -> bool:
    key, scope = pin.ref.key, parent.ref.key
    return (key.tenant, key.project, key.unit, key.action) == (
        scope.tenant,
        scope.project,
        scope.unit,
        scope.action,
    ) and (renewed or key.scope_revision == scope.scope_revision)


def _worst(reasons: set[str]) -> ReferenceVerdict:
    if not reasons:
        return ReferenceVerdict("allow")
    top = max(reasons, key=lambda r: _TIER[r])
    reason = "unanchored" if top == "unproved" else top
    return ReferenceVerdict("hold", reason, "inspect_effects")


def reference_carry(
    events: Sequence[StoredEvent],
    sources: Sequence[tuple[d.VersionRef, d.VersionRef]],
    effect: d.VersionRef,
    links: Sequence[CarryLink],
    live_scope: d.VersionRef,
    now_ns: int,
    *,
    gaps: Mapping[d.VersionRef, contract.GapReason] | None = None,
    unproved: set[d.VersionRef] | frozenset[d.VersionRef] = frozenset(),
) -> ReferenceVerdict:
    """Evaluate carry chains, sharing, ordering, and revisions from plain events."""
    gap_map = dict(gaps) if gaps else {}
    live_pins = tuple(p for pair in sources for p in pair) + (effect,)

    # Pre-store self-link check (MAP_CARRY §2 row 12 / §5).
    for link in links:
        if link.original == link.current:
            return ReferenceVerdict("hold", "unanchored", "inspect_effects")

    # Tier 1: real store gaps on live dependencies, live scope, or history pins.
    history_pins: list[d.VersionRef] = [link.original for link in links]
    for link in links:
        if link.body.parent != live_scope:
            history_pins.append(link.body.parent)
    for pin in (live_scope, *live_pins, *history_pins):
        if pin in gap_map:
            gap = gap_map[pin]
            return ReferenceVerdict("hold", gap, contract.GAP_REMEDIES[gap])

    by_pin: dict[d.VersionRef, d.Event] = {se.pin: se.event for se in events}
    by_family: dict[d.Family, list[StoredEvent]] = {}
    for se in events:
        by_family.setdefault(se.pin.ref.family, []).append(se)
    for rows in by_family.values():
        rows.sort(key=lambda se: se.pin.revision)

    faults: set[str] = set()
    if len({p.position for p in live_pins}) != len(live_pins):
        faults.add("checklist-only")

    for pin in (live_scope, *live_pins):
        if pin in unproved:
            faults.add("unproved")
        ev = by_pin.get(pin)
        if ev is None:
            faults.add("unanchored")
            continue
        rows = by_family[pin.ref.family]
        if rows[-1].pin != pin or isinstance(ev.body, d.Withdrawal):
            faults.add("revoked")

    def grant_faults(scope_pin: d.VersionRef) -> set[str]:
        """Classify an ended grant directly from plain stored Scope/Withdrawal events."""
        local: set[str] = set()
        if scope_pin in unproved:
            local.add("unproved")
            return local
        if scope_pin.ref.kind != "scope":
            local.add("unanchored")
            return local
        ev = by_pin.get(scope_pin)
        if ev is None or not isinstance(ev.body, d.Scope):
            local.add("revoked")
            return local
        if ev.provenance.source not in ("person", "policy", "delegation"):
            local.add("unanchored")
            return local
        # Check this grant family and any delegated ancestor grant families.
        cur_pin: d.VersionRef | None = scope_pin
        seen_scopes: set[d.VersionRef] = set()
        while cur_pin is not None and cur_pin not in seen_scopes:
            seen_scopes.add(cur_pin)
            cur_ev = by_pin.get(cur_pin)
            if cur_ev is None or not isinstance(cur_ev.body, d.Scope):
                local.add("revoked")
                break
            rows = by_family.get(cur_pin.ref.family, [])
            for idx, row in enumerate(rows):
                if row.pin.revision <= cur_pin.revision:
                    continue
                prior_ev = rows[idx - 1].event if idx > 0 else None
                cls = contract.classify(row.event.body, row.event.provenance, prior_ev)
                cause = contract.CAUSE[cls]
                if cause == "withdrawn":
                    local.add("revoked")
                elif cause == "failed":
                    local.add("failed")
            if rows and isinstance(rows[-1].event.body, d.Withdrawal):
                local.add("revoked")
            cur_pin = cur_ev.body.parent
        if "revoked" in local or "failed" in local:
            return local
        rows = by_family.get(scope_pin.ref.family, [])
        expired = clock.parse_utc_stamp(ev.body.expires) <= now_ns
        renewed = any(row.pin.revision > scope_pin.revision for row in rows)
        if not (expired or renewed):
            local.add("unanchored")
        return local

    def family_tail_info(
        pin: d.VersionRef, *, include_self: bool = True
    ) -> tuple[d.VersionRef | None, set[str], set[contract.PinClass]]:
        """Scan every raw event strictly after pin in its own family."""
        rows = by_family.get(pin.ref.family, [])
        if not rows:
            return None, {"revoked"}, set()
        head_row = rows[-1]
        tail_faults: set[str] = set()
        classes: set[contract.PinClass] = set()
        if include_self and (self_ev := by_pin.get(pin)) is not None:
            own_cause = contract.CAUSE[contract.classify(self_ev.body)]
            if own_cause == "withdrawn":
                tail_faults.add("revoked")
            elif own_cause == "failed":
                tail_faults.add("failed")
        if isinstance(head_row.event.body, d.Withdrawal):
            tail_faults.add("revoked")
        for idx, row in enumerate(rows):
            if row.pin.revision <= pin.revision:
                continue
            prior_ev = rows[idx - 1].event if idx > 0 else None
            cls = contract.classify(row.event.body, row.event.provenance, prior_ev)
            classes.add(cls)
            cause = contract.CAUSE[cls]
            if cause == "withdrawn":
                tail_faults.add("revoked")
            elif cause == "failed":
                tail_faults.add("failed")
        return head_row.pin, tail_faults, classes

    # Phase 1: authenticate links and split into revisions vs carries.
    carries: dict[d.VersionRef, CarryLink] = {}
    revisions: dict[d.VersionRef, CarryLink] = {}
    link_auth_ok: dict[d.VersionRef, bool] = {}

    for link in links:
        pin, body = link.original, link.body
        if pin in unproved:
            faults.add("unproved")
        ev = by_pin.get(pin)
        is_revision = (
            isinstance(body, d.PremiseCheckpoint) and body.action_taken != "proceed"
        )
        ok = (
            ev is not None
            and body.kind == pin.ref.kind == link.current.ref.kind
            and body.parent.position < pin.position < link.current.position
            and _belongs(pin, link.current, renewed=True)
            and _belongs(pin, body.parent)
            and ev.ref == pin.ref
            and ev.event_id == pin.event_id
            and ev.body == body
            and ev.provenance.source == "recorder"
            and ev.provenance.run == link.run
            and ev.parents == (body.parent,)
        )
        # Historical original must be invalidated (not live/current).
        if ok:
            rows = by_family.get(pin.ref.family, [])
            superseded = bool(rows) and rows[-1].pin != pin
            parent_ended = body.parent != live_scope and not grant_faults(body.parent)
            parent_adverse = body.parent != live_scope and bool(
                grant_faults(body.parent) & {"revoked", "failed"}
            )
            if not (superseded or parent_ended or parent_adverse):
                ok = False
        if not ok:
            faults.add("unanchored")
        if is_revision:
            if link.current in revisions:
                faults.add("unanchored")
            else:
                revisions[link.current] = link
        else:
            if body.parent == live_scope:
                faults.add("unanchored")
            if link.current in carries:
                faults.add("unanchored")
            else:
                carries[link.current] = link
                link_auth_ok[link.current] = ok

    # Phase 2: non-destructive iterative walk from every live pin.
    used_currents: set[d.VersionRef] = set()
    originals: dict[d.VersionRef, d.VersionRef] = {}
    checked_edges: set[d.VersionRef] = set()

    for live in live_pins:
        chain_links: list[CarryLink] = []
        seen_nodes: set[d.VersionRef] = {live}
        cur = live
        while cur in carries:
            link = carries[cur]
            used_currents.add(cur)
            chain_links.append(link)
            nxt = link.original
            if nxt in seen_nodes:
                faults.add("unanchored")
                break
            seen_nodes.add(nxt)
            cur = nxt
        originals[live] = cur

        # Order chain oldest-to-newest: nodes[0] -> nodes[1] -> ... -> nodes[k] = live.
        chain_links.reverse()
        nodes = [link.original for link in chain_links] + [live]

        # Partition into maximal contiguous same-family runs.
        run_start = 0
        while run_start < len(nodes):
            fam = nodes[run_start].ref.family
            run_end = run_start
            while run_end + 1 < len(nodes) and nodes[run_end + 1].ref.family == fam:
                run_end += 1

            # Check every explicit edge inside this same-family run.
            for idx in range(run_start, run_end):
                u_pin, v_pin = nodes[idx], nodes[idx + 1]
                edge_key = v_pin
                if edge_key not in checked_edges:
                    checked_edges.add(edge_key)
                    u_ev = by_pin.get(u_pin)
                    v_ev = by_pin.get(v_pin)
                    if u_ev is not None and isinstance(
                        u_ev.body, d.Observation | d.PremiseCheckpoint
                    ):
                        faults.update(grant_faults(u_ev.body.parent))
                    if (
                        u_ev is None
                        or v_ev is None
                        or isinstance(v_ev.body, d.Withdrawal)
                        or not link_auth_ok.get(edge_key, False)
                    ):
                        faults.add("unanchored")
                    else:
                        if u_pin.revision >= v_pin.revision:
                            faults.add("unanchored")
                        if (
                            contract.classify(v_ev.body, v_ev.provenance, u_ev)
                            != "repeat"
                        ):
                            faults.add("unanchored")

            # If this same-family run has >= 1 carry step, verify the whole family tail from run_start.
            if run_end > run_start:
                u0 = nodes[run_start]
                um = nodes[run_end]
                head_pin, tail_faults, classes = family_tail_info(u0)
                faults.update(tail_faults)
                if head_pin != um or "repeat" not in classes or classes != {"repeat"}:
                    faults.add("unanchored")
                # Also verify intermediate nodes' own parent grants and tails.
                for idx in range(run_start + 1, run_end):
                    mid_pin = nodes[idx]
                    m_head, m_faults, m_classes = family_tail_info(mid_pin)
                    faults.update(m_faults)
                    if m_head != um or m_classes != {"repeat"}:
                        faults.add("unanchored")

            # If followed by a cross-family step nodes[run_end] -> nodes[run_end + 1]:
            if run_end + 1 < len(nodes):
                u_pin = nodes[run_end]
                v_pin = nodes[run_end + 1]
                edge_key = v_pin
                if edge_key not in checked_edges:
                    checked_edges.add(edge_key)
                    u_ev = by_pin.get(u_pin)
                    v_ev = by_pin.get(v_pin)
                    if u_ev is not None and isinstance(
                        u_ev.body, d.Observation | d.PremiseCheckpoint
                    ):
                        faults.update(grant_faults(u_ev.body.parent))
                    head_pin, tail_faults, classes = family_tail_info(u_pin)
                    faults.update(tail_faults)
                    if head_pin != u_pin or classes:
                        faults.add("unanchored")
                    if (
                        u_ev is None
                        or v_ev is None
                        or isinstance(v_ev.body, d.Withdrawal)
                        or not link_auth_ok.get(edge_key, False)
                    ):
                        faults.add("unanchored")
                    else:
                        if v_pin.revision != 1:
                            faults.add("unanchored")
                        if (
                            contract.classify(v_ev.body, v_ev.provenance, u_ev)
                            != "repeat"
                        ):
                            faults.add("unanchored")

            run_start = run_end + 1

    # Dangling carry links (not reachable from any live pin).
    if used_currents != set(carries):
        faults.add("unanchored")

    # Shared originals / meeting paths (MAP_CARRY §4).
    if len({originals[p].position for p in live_pins}) != len(live_pins):
        faults.add("checklist-only")

    # Timing, decision order, and D-13 revision links.
    last_answer_pos = 0
    used_revisions: set[d.VersionRef] = set()
    for probe_live, dec_live in sources:
        probe_orig = originals[probe_live]
        ans_orig = originals[dec_live]
        eff_orig = originals[effect]
        if not (probe_orig.position < ans_orig.position < eff_orig.position):
            faults.add("late")
        if not (last_answer_pos < ans_orig.position):
            faults.add("decision_order")
        last_answer_pos = ans_orig.position
        if ans_orig.revision == 1:
            continue
        rev_link = revisions.get(ans_orig)
        if rev_link is None:
            faults.add("unanchored")
            continue
        used_revisions.add(ans_orig)
        prev_pin = rev_link.original
        prev_ev = by_pin.get(prev_pin)
        live_dec_ev = by_pin.get(dec_live)
        if prev_ev is not None and isinstance(prev_ev.body, d.PremiseCheckpoint):
            if prev_ev.body.parent != live_scope:
                faults.update(grant_faults(prev_ev.body.parent))
        rows = by_family.get(prev_pin.ref.family, [])
        head_pin, tail_faults, _ = family_tail_info(prev_pin, include_self=False)
        faults.update(tail_faults)
        ans_head = by_family.get(ans_orig.ref.family, [])
        first_after = next(
            (r for r in rows if r.pin.revision == prev_pin.revision + 1), None
        )
        if (
            prev_ev is None
            or live_dec_ev is None
            or not isinstance(prev_ev.body, d.PremiseCheckpoint)
            or not isinstance(live_dec_ev.body, d.PremiseCheckpoint)
            or prev_pin.ref.family != ans_orig.ref.family
            or not (prev_pin.position < probe_orig.position)
            or not ans_head
            or head_pin != ans_head[-1].pin
            or first_after is None
            or first_after.pin != ans_orig
        ):
            faults.add("unanchored")
        else:
            old, body = prev_ev.body, live_dec_ev.body
            changed_premise = (old.premise, old.source, old.source_digest) != (
                body.premise,
                body.source,
                body.source_digest,
            )
            valid_disp = (
                old.verdict == "REFUTED"
                and old.action_taken in ("withdraw", "hold", "revise")
                and changed_premise
            ) or (
                old.verdict == "UNPROVEN"
                and old.action_taken in ("hold", "withdraw")
                and (old.counterexample == body.counterexample or changed_premise)
            )
            if not (
                old.next_action == body.next_action
                and old.phase == body.phase
                and old.release_id == body.release_id
                and old.actual != body.actual
                and valid_disp
            ):
                faults.add("unanchored")

    if used_revisions != set(revisions):
        faults.add("unanchored")

    return _worst(faults)
