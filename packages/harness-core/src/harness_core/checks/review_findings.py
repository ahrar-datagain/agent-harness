"""Finding lifecycle, settlements, closures and round counters for group reviews."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from harness_core import decisions as d
from harness_core.checks import brief

if TYPE_CHECKING:
    from harness_core.checks.review_forms import Fix, Group, Review

_EMPTY_ORIGINS: frozenset[brief.Origin] = frozenset()


class Hold(Exception):
    pass


def need(ok: object, reason: str) -> None:
    if not ok:
        raise Hold(reason)


def person(source: d.Provenance | None) -> bool:
    return source is not None and source.source == source.role == "person"


@dataclass(frozen=True)
class Finding:
    unit: str
    origin: brief.Origin
    reviewer: str
    ratings: tuple[str, ...]
    status: str
    by: str | None = None
    evidence: str | None = None
    owner: str | None = None
    person: d.Provenance | None = None
    decision: str | None = None
    withdrawn_by: d.Provenance | None = None


def check_finding_shape(item: object) -> Finding:
    need(type(item) is Finding, "record-format")
    assert isinstance(item, Finding)
    return item


def blocking(f: Finding) -> bool:
    need(
        f.ratings and set(f.ratings) <= {"LOW", "MEDIUM", "HIGH", "CRITICAL"},
        "findings",
    )
    return bool({"CRITICAL", "HIGH"}.intersection(f.ratings))


def settled(f: Finding) -> bool:
    if f.withdrawn_by is not None:
        need(person(f.withdrawn_by), "findings")
        return False
    if f.person is not None or f.decision is not None:
        need(person(f.person) and bool(f.decision), "findings")
        return True
    return False


def closed_by_reviewer(f: Finding) -> bool:
    return bool(f.evidence and f.by and f.status in ("fixed", "declined"))


def closed(f: Finding) -> bool:
    return settled(f) or closed_by_reviewer(f)


def retain(old: Finding | None, new: Finding) -> None:
    if old:
        need(old.unit == new.unit and old.reviewer == new.reviewer, "findings")
        need(set(old.ratings) <= set(new.ratings), "findings")


type SettlementKey = tuple[d.Provenance | None, str | None]
type ClosureSig = tuple[str | None, str | None, str]


@dataclass(frozen=True)
class FindingState:
    known: dict[brief.Origin, Finding]
    active_settlement: dict[brief.Origin, SettlementKey]
    withdrawn_decisions: dict[brief.Origin, set[SettlementKey]]
    verified_closure: dict[brief.Origin, ClosureSig]
    answers_closing: dict[tuple[str, str], set[brief.Origin]]
    findings: dict[brief.Origin, Finding]
    latest: dict[brief.Origin, Finding]


@dataclass(frozen=True)
class DepartureKnowledge:
    open_at_departure: dict[tuple[str, str], frozenset[brief.Origin]]
    seen_before: dict[tuple[str, str, int | None], frozenset[brief.Origin]]

    def knows(self, group_id: str, departed_unit: str, rec: Review) -> bool:
        needed = self.open_at_departure.get((group_id, departed_unit), _EMPTY_ORIGINS)
        if not needed:
            return True
        seen = self.seen_before.get(
            (group_id, rec.reviewer, rec.target.round), _EMPTY_ORIGINS
        )
        return needed <= (seen | frozenset(rec.context))


def departure_knowledge(groups: Sequence[Group]) -> DepartureKnowledge:
    open_at_departure: dict[tuple[str, str], frozenset[brief.Origin]] = {}
    seen_before: dict[tuple[str, str, int | None], frozenset[brief.Origin]] = {}
    for g in groups:
        if not g.reviews:
            continue
        active = set(g.units)
        last_open: dict[str, set[brief.Origin]] = {}
        seen_by_reviewer: dict[str, set[brief.Origin]] = {}
        for rec in g.reviews:
            seen_before[(g.group, rec.reviewer, rec.target.round)] = frozenset(
                seen_by_reviewer.get(rec.reviewer, ())
            )
            for u in rec.units:
                if u not in active:
                    last_open[u] = set()
            seen_here = seen_by_reviewer.setdefault(rec.reviewer, set())
            for item in rec.findings:
                seen_here.add(item.origin)
                if item.unit not in active and not closed(item):
                    last_open.setdefault(item.unit, set()).add(item.origin)
        for u, origins in last_open.items():
            if origins:
                open_at_departure[(g.group, u)] = frozenset(origins)
    return DepartureKnowledge(open_at_departure, seen_before)


def reconcile_round(
    prior: tuple[Finding, ...],
    manifest_findings: tuple[brief.Item, ...],
    units: tuple[str, ...],
    answer: brief.Answer,
    owners_in: tuple[tuple[str, str], ...],
    verdict: str,
    who: str,
    answer_digest: str,
    group: str,
    departed_findings: tuple[Finding, ...] = (),
) -> tuple[tuple[Finding, ...], tuple[brief.Origin, ...]]:
    for item in (*prior, *departed_findings):
        check_finding_shape(item)
    active_m = [i for i in manifest_findings if i.role != "departed_context"]
    dep_m = [i for i in manifest_findings if i.role == "departed_context"]
    prior_map = {f.origin: f for f in prior}
    dep_map = {f.origin: f for f in departed_findings}
    need(
        len(prior_map) == len(prior) == len(active_m)
        and all(f.unit in units for f in prior)
        and {i.origin: i.state for i in active_m}
        == {k: f.status for k, f in prior_map.items()},
        "findings",
    )
    need(
        len(dep_map) == len(departed_findings) == len(dep_m)
        and all(f.unit not in units and not closed(f) for f in departed_findings)
        and {i.origin: i.state for i in dep_m}
        == {k: f.status for k, f in dep_map.items()},
        "findings",
    )
    found: list[Finding] = []
    for r in answer.rechecks:
        old = prior_map[r.origin]
        if settled(old) or (old.status == r.state and closed_by_reviewer(old)):
            found.append(old)
        else:
            found.append(
                replace(
                    old,
                    status=r.state,
                    by=who,
                    evidence=answer_digest,
                    person=None,
                    decision=None,
                )
            )
    if verdict == "REFUTED":
        need(answer.findings or any(not closed(f) for f in found), "findings")
    owners = dict(owners_in)
    need(
        len(owners_in) == len(owners) == len(answer.findings)
        and owners.keys() == {f.key for f in answer.findings}
        and set(owners.values()) <= set(units),
        "findings",
    )
    for f in answer.findings:
        origin = brief.Origin(group, f.repo, f.round, f.key, answer_digest, f.tree)
        found.append(Finding(owners[f.key], origin, who, (f.severity or "",), f.state))
    return tuple(found), tuple(f.origin for f in departed_findings)


def advance_counts(
    counts_in: tuple[tuple[str, int], ...],
    units: tuple[str, ...],
    found: tuple[Finding, ...],
    *,
    prior: tuple[Finding, ...] = (),
    group: str = "",
    impact_maps: tuple[tuple[str, str], ...] = (),
) -> tuple[dict[str, int], set[str]]:
    maps = dict(impact_maps)
    need(
        len(maps) == len(impact_maps)
        and set(maps) <= set(units)
        and all(type(v) is str and bool(v.strip()) for v in maps.values()),
        "round",
    )
    raw = {u: n for u, n in counts_in if type(n) is int and n >= 0}
    need(raw.keys() == set(units) and len(raw) == len(counts_in), "round")
    for item in prior:
        if raw[item.unit] == 0:
            need(item.unit in maps and item.origin.group != group, "round")
    counts = {u: n + 1 for u, n in raw.items()}
    remove = {
        f.unit for f in found if blocking(f) and not closed(f) and counts[f.unit] >= 3
    }
    return counts, remove


def collect_findings(
    groups: Sequence[Group],
    release_findings: tuple[Finding, ...],
    shipping: set[str],
) -> FindingState:
    seen_shipping: set[str] = set()
    active_final: dict[str, Review] = {}
    answers_closing: dict[tuple[str, str], set[brief.Origin]] = {}
    unit_timeline: dict[str, list[tuple[int, str, Review]]] = {}
    for g in groups:
        for u in g.units:
            need(u not in seen_shipping, "missing-unit")
            seen_shipping.add(u)
        if not g.reviews:
            continue
        prev_round = 0
        prev_unit_count: dict[str, int] = {}
        for rec in g.reviews:
            rnum = rec.target.round
            if type(rnum) is not int or rnum <= prev_round:
                raise Hold("round")
            prev_round = rnum
            rcounts = dict(rec.counts)
            need(
                len(rcounts) == len(rec.counts) and rcounts.keys() == set(rec.units),
                "round",
            )
            for u, c in rcounts.items():
                need(
                    type(c) is int and c > 0 and c > prev_unit_count.get(u, 0), "round"
                )
                prev_unit_count[u] = c
                unit_timeline.setdefault(u, []).append((c, g.group, rec))
            closed_here = answers_closing.setdefault((rec.reviewer, rec.answer), set())
            for item in rec.findings:
                check_finding_shape(item)
                if (
                    item.by == rec.reviewer
                    and item.evidence == rec.answer
                    and closed_by_reviewer(item)
                ):
                    closed_here.add(item.origin)
        for u in g.units:
            active_final[u] = g.reviews[-1]

    for u, entries in unit_timeline.items():
        entries.sort(key=lambda e: e[0])
        need(
            all(entries[i][0] < entries[i + 1][0] for i in range(len(entries) - 1)),
            "round",
        )
        if u in active_final:
            need(entries[-1][2] is active_final[u], "round")

    known: dict[brief.Origin, Finding] = {}
    active_settlement: dict[brief.Origin, SettlementKey] = {}
    withdrawn_decisions: dict[brief.Origin, set[SettlementKey]] = {}
    verified_closure: dict[brief.Origin, ClosureSig] = {}
    for u in sorted(shipping):
        for _, _, rec in unit_timeline.get(u, ()):
            for item in rec.findings:
                if item.unit != u:
                    continue
                origin = item.origin
                prev = known.get(origin)
                retain(prev, item)
                known[origin] = item
                if settled(item):
                    dec_key: SettlementKey = (item.person, item.decision)
                    need(dec_key not in withdrawn_decisions.get(origin, ()), "findings")
                    active_settlement[origin] = dec_key
                elif origin in active_settlement:
                    need(person(item.withdrawn_by), "findings")
                    withdrawn_decisions.setdefault(origin, set()).add(
                        active_settlement.pop(origin)
                    )
                if closed_by_reviewer(item):
                    sig: ClosureSig = (item.by, item.evidence, item.status)
                    if item.by == rec.reviewer and item.evidence == rec.answer:
                        verified_closure[origin] = sig
                    else:
                        actor_answer = (item.by or "", item.evidence or "")
                        borrowed_bad = (
                            actor_answer in answers_closing
                            and origin not in answers_closing[actor_answer]
                        )
                        if not borrowed_bad and (
                            prev is None or verified_closure.get(origin) == sig
                        ):
                            verified_closure[origin] = sig
                        else:
                            verified_closure.pop(origin, None)
                else:
                    verified_closure.pop(origin, None)

    for f in release_findings:
        check_finding_shape(f)
    findings = {f.origin: f for f in release_findings}
    need(
        len(findings) == len(release_findings) and known.keys() <= findings.keys(),
        "findings",
    )
    latest = {
        f.origin: f
        for u, rec in active_final.items()
        for f in rec.findings
        if f.unit == u
    }
    return FindingState(
        known,
        active_settlement,
        withdrawn_decisions,
        verified_closure,
        answers_closing,
        findings,
        latest,
    )


def validate_fixes(
    findings: Mapping[brief.Origin, Finding],
    fixes: Sequence[Fix],
    tests: set[tuple[str, str]],
    shipping: set[str],
    lead: str,
) -> set[brief.Origin]:
    fixed: set[brief.Origin] = set()
    for fix in fixes:
        need(fix.finding in findings, "findings")
        f = findings[fix.finding]
        need(f.unit in shipping, "findings")
        need(
            fix.signed == lead
            and fix.authors
            and lead not in fix.authors
            and fix.evidence,
            "signoff",
        )
        keys = {a[:2] for a in fix.before}
        need(keys and keys == {a[:2] for a in fix.after}, "signoff")
        need(
            not blocking(f) and (set(f.ratings) == {"LOW"} or keys <= tests),
            "open-blocker",
        )
        fixed.add(f.origin)
    return fixed


def verify_findings(
    state: FindingState,
    fixed: set[brief.Origin],
    reviewed: Mapping[str, Review],
    waived_units: set[str],
) -> None:
    for origin, f in state.findings.items():
        old = state.latest.get(origin)
        last_known = state.known.get(origin)
        retain(last_known, f)
        retain(old, f)
        if settled(f):
            need(
                (f.person, f.decision) not in state.withdrawn_decisions.get(origin, ()),
                "findings",
            )
            continue
        if origin in state.active_settlement:
            need(person(f.withdrawn_by), "findings")
        if origin in fixed:
            continue
        need(f.unit in reviewed or f.unit in waived_units, "findings")
        in_reviewed = f.unit in reviewed
        if in_reviewed:
            need(old is not None, "findings")
        expected = old if in_reviewed else last_known
        sig: ClosureSig = (f.by, f.evidence, f.status)
        if expected is not None:
            if (
                expected == f
                and closed_by_reviewer(f)
                and state.verified_closure.get(origin) == sig
            ):
                continue
        elif closed_by_reviewer(f) and (
            (f.by or "", f.evidence or "") not in state.answers_closing
            or origin in state.answers_closing[(f.by or "", f.evidence or "")]
        ):
            continue
        if blocking(f):
            if in_reviewed:
                need(dict(reviewed[f.unit].counts)[f.unit] < 3, "third-high")
            raise Hold("open-blocker")
        need(f.owner, "follow-up")
