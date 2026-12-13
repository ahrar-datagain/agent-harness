"""Independent plain-event reference oracle for 4B carry verification.

Built solely from build/4b/MAP_CARRY.md (Revision 2b). Imports nothing from
checks/challenges.py and never inspects PinFate or View.fate; reads only plain
stored Event objects and calls decisions.contract.classify as the shared
single-step repeat rule.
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
    "revoked": 40,
    "failed": 30,
    "unanchored": 20,
    "checklist-only": 15,
    "late": 10,
    "decision_order": 5,
    "retest": 1,
}


def _belongs(pin: d.VersionRef, parent: d.VersionRef, *, renewed: bool = False) -> bool:
    key, scope = pin.ref.key, parent.ref.key
    return (key.tenant, key.project, key.unit, key.action) == (
        scope.tenant,
        scope.project,
        scope.unit,
        scope.action,
    ) and (renewed or key.scope_revision == scope.scope_revision)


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


def _worst(reasons: set[str]) -> ReferenceVerdict:
    if not reasons:
        return ReferenceVerdict("allow")
    top = max(reasons, key=lambda r: _TIER[r])
    return ReferenceVerdict("hold", top, "inspect_effects")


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
    live_faults: set[str] | frozenset[str] = frozenset(),
) -> ReferenceVerdict:
    """Evaluate one-step carry chains, competing links, ordering, and revisions from plain events."""
    gap_map = dict(gaps) if gaps else {}
    live_pins = tuple(p for pair in sources for p in pair) + (effect,)
    live_answers = {dec for _, dec in sources}
    live_known = {live_scope, *live_pins}

    # Tier 1: genuine store gaps checked in canonical order of live + deduplicated audit pins.
    # Well-typed inconsistent links (including self-links) never return before this check.
    audit_pins = tuple(
        sorted(
            {
                pin
                for link in links
                for pin in (link.original, link.body.parent)
                if pin not in live_known
            },
            key=_pin_order,
        )
    )
    for pin in (live_scope, *live_pins, *audit_pins):
        if pin in gap_map:
            gap = gap_map[pin]
            return ReferenceVerdict("hold", gap, contract.GAP_REMEDIES[gap])

    by_pin: dict[d.VersionRef, d.Event] = {se.pin: se.event for se in events}
    by_family: dict[d.Family, list[StoredEvent]] = {}
    for se in events:
        by_family.setdefault(se.pin.ref.family, []).append(se)
    for rows in by_family.values():
        rows.sort(key=lambda se: se.pin.revision)

    faults: set[str] = set(live_faults)
    if len({p.position for p in live_pins}) != len(live_pins):
        faults.add("checklist-only")

    for pin in (live_scope, *live_pins):
        if pin in unproved:
            faults.add("unanchored")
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
            local.add("unanchored")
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
    ) -> tuple[
        d.VersionRef | None,
        d.VersionRef | None,
        set[str],
        set[contract.PinClass],
    ]:
        """Scan every raw event strictly after pin in its family (head, first successor, faults, classes)."""
        rows = by_family.get(pin.ref.family, [])
        if not rows:
            return None, None, {"revoked"}, set()
        head_row = rows[-1]
        first_after: d.VersionRef | None = None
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
            if first_after is None:
                first_after = row.pin
            prior_ev = rows[idx - 1].event if idx > 0 else None
            cls = contract.classify(row.event.body, row.event.provenance, prior_ev)
            classes.add(cls)
            cause = contract.CAUSE[cls]
            if cause == "withdrawn":
                tail_faults.add("revoked")
            elif cause == "failed":
                tail_faults.add("failed")
        return head_row.pin, first_after, tail_faults, classes

    # Phase 1: build one unified incoming-edge map keyed by link.current.
    incoming: dict[d.VersionRef, list[tuple[int, CarryLink, bool]]] = {}
    for idx, link in enumerate(links):
        pin, body = link.original, link.body
        ev = by_pin.get(pin)
        ok = (
            ev is not None
            and pin != link.current
            and pin not in unproved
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
        if ok:
            rows = by_family.get(pin.ref.family, [])
            superseded = bool(rows) and rows[-1].pin != pin
            parent_ended = body.parent != live_scope and not grant_faults(body.parent)
            parent_adverse = body.parent != live_scope and bool(
                grant_faults(body.parent) & {"revoked", "failed"}
            )
            if not (superseded or parent_ended or parent_adverse):
                ok = False
        incoming.setdefault(link.current, []).append((idx, link, ok))

    if any(len(entries) > 1 for entries in incoming.values()):
        faults.add("unanchored")

    def is_correction(link: CarryLink, dest: d.VersionRef, from_answer: bool) -> bool:
        dest_ev = by_pin.get(dest)
        dest_body = dest_ev.body if dest_ev is not None else None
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

    # Phase 2: iterative connected-subgraph walk from every live pin over ALL incoming edges.
    used_indices: set[int] = set()
    checked_carry: set[CarryLink] = set()
    checked_rev: set[CarryLink] = set()
    visited: set[tuple[d.VersionRef, bool]] = set()

    for live in live_pins:
        from_answer = live in live_answers
        work: list[d.VersionRef] = [live]
        while work:
            cur = work.pop()
            if (cur, from_answer) in visited:
                continue
            visited.add((cur, from_answer))
            entries = incoming.get(cur, [])
            if len(entries) > 1:
                faults.add("unanchored")
            for idx, link, link_ok in entries:
                used_indices.add(idx)
                if is_correction(link, cur, from_answer):
                    if link not in checked_rev:
                        checked_rev.add(link)
                        if not link_ok:
                            faults.add("unanchored")
                        prev_pin = link.original
                        if prev_pin in unproved:
                            faults.add("unanchored")
                        if link.body.parent != live_scope:
                            faults.update(grant_faults(link.body.parent))
                        _, _, tail_faults, _ = family_tail_info(
                            prev_pin, include_self=False
                        )
                        faults.update(tail_faults)
                    continue

                if link not in checked_carry:
                    checked_carry.add(link)
                    u_pin, v_pin = link.original, link.current
                    if not link_ok:
                        faults.add("unanchored")
                    if u_pin in unproved:
                        faults.add("unanchored")
                    if link.body.parent == live_scope:
                        faults.add("unanchored")
                    else:
                        faults.update(grant_faults(link.body.parent))
                    u_ev = by_pin.get(u_pin)
                    v_ev = by_pin.get(v_pin)
                    head_pin, first_after, tail_faults, classes = family_tail_info(
                        u_pin, include_self=True
                    )
                    faults.update(tail_faults)
                    if (
                        u_ev is None
                        or v_ev is None
                        or isinstance(v_ev.body, d.Withdrawal)
                        or contract.classify(v_ev.body, v_ev.provenance, u_ev)
                        != "repeat"
                    ):
                        faults.add("unanchored")
                    if u_pin.ref.family == v_pin.ref.family:
                        v_rows = by_family.get(v_pin.ref.family, [])
                        v_head = v_rows[-1].pin if v_rows else None
                        if not (
                            v_pin.revision == u_pin.revision + 1
                            and first_after == v_pin
                            and head_pin == v_head
                            and "repeat" in classes
                            and classes == {"repeat"}
                        ):
                            faults.add("unanchored")
                    else:
                        if not (
                            v_pin.revision == 1 and head_pin == u_pin and not classes
                        ):
                            faults.add("unanchored")

                if link.original.position < cur.position:
                    work.append(link.original)
                else:
                    faults.add("unanchored")

    # Dangling / unreachable links contribute structural Tier 4 unanchored only.
    if len(used_indices) != len(links):
        faults.add("unanchored")

    # Phase 3: unique-path root resolution, original-revision anchoring, uniqueness, timing, D-13.
    root_of: dict[tuple[d.VersionRef, bool], d.VersionRef] = {}
    originals: dict[d.VersionRef, d.VersionRef] = {}
    all_unique = True

    for live in live_pins:
        from_answer = live in live_answers
        cur = live
        trail: list[d.VersionRef] = []
        resolved = True
        while True:
            key = (cur, from_answer)
            if key in root_of:
                cur = root_of[key]
                break
            entries = incoming.get(cur, [])
            if not entries:
                break
            if len(entries) > 1:
                resolved = False
                break
            _, link, _ = entries[0]
            if is_correction(link, cur, from_answer):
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
        for node in trail:
            root_of[(node, from_answer)] = cur
        originals[live] = cur

    if all_unique:
        if len({originals[p].position for p in live_pins}) != len(live_pins):
            faults.add("checklist-only")
        eff_orig = originals[effect]
        if eff_orig.revision != 1:
            faults.add("unanchored")
        last_answer_pos = 0
        for probe_live, dec_live in sources:
            probe_orig = originals[probe_live]
            ans_orig = originals[dec_live]
            if probe_orig.revision != 1:
                faults.add("unanchored")
            if not (probe_orig.position < ans_orig.position < eff_orig.position):
                faults.add("late")
            if not (last_answer_pos < ans_orig.position):
                faults.add("decision_order")
            last_answer_pos = ans_orig.position
            if ans_orig.revision == 1:
                continue
            entries = incoming.get(ans_orig, [])
            if len(entries) != 1 or not is_correction(entries[0][1], ans_orig, True):
                faults.add("unanchored")
                continue
            rev_link = entries[0][1]
            prev_pin = rev_link.original
            prev_ev = by_pin.get(prev_pin)
            live_dec_ev = by_pin.get(dec_live)
            head_pin, first_after, _, _ = family_tail_info(prev_pin, include_self=False)
            ans_rows = by_family.get(ans_orig.ref.family, [])
            if (
                prev_ev is None
                or live_dec_ev is None
                or not isinstance(prev_ev.body, d.PremiseCheckpoint)
                or not isinstance(live_dec_ev.body, d.PremiseCheckpoint)
                or prev_pin.ref.family != ans_orig.ref.family
                or not (prev_pin.position < probe_orig.position)
                or not ans_rows
                or head_pin != ans_rows[-1].pin
                or first_after != ans_orig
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

    return _worst(faults)
