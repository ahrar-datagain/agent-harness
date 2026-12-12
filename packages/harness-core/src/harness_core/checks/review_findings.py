"""Finding lifecycle, settlements, closures and round counters for group reviews."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Protocol

from harness_core import decisions as d
from harness_core.checks import brief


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
    withdrawn_by: d.Provenance | None = None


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
    return bool(f.evidence and person(f.person))


def closed(f: Finding) -> bool:
    return settled(f) or bool(f.evidence and f.by and f.status in ("fixed", "declined"))


def retain(old: Finding | None, new: Finding) -> None:
    if old:
        need(old.unit == new.unit and old.reviewer == new.reviewer, "findings")
        need(set(old.ratings) <= set(new.ratings), "findings")


class ReviewRecord(Protocol):
    @property
    def target(self) -> brief.Target: ...
    @property
    def units(self) -> tuple[str, ...]: ...
    @property
    def reviewer(self) -> str: ...
    @property
    def answer(self) -> str: ...
    @property
    def findings(self) -> tuple[Finding, ...]: ...
    @property
    def counts(self) -> tuple[tuple[str, int], ...]: ...
    @property
    def verdict(self) -> str: ...


class GroupRecord(Protocol):
    @property
    def group(self) -> str: ...
    @property
    def units(self) -> tuple[str, ...]: ...
    @property
    def reviews(self) -> Sequence[ReviewRecord]: ...


class FixRecord(Protocol):
    @property
    def before(self) -> tuple[tuple[str, str, str | None], ...]: ...
    @property
    def after(self) -> tuple[tuple[str, str, str | None], ...]: ...
    @property
    def finding(self) -> brief.Origin: ...
    @property
    def authors(self) -> tuple[str, ...]: ...
    @property
    def signed(self) -> str: ...
    @property
    def evidence(self) -> str: ...


@dataclass(frozen=True)
class FindingState:
    known: dict[brief.Origin, Finding]
    settled: set[brief.Origin]
    closures: set[Finding]
    findings: dict[brief.Origin, Finding]
    latest: dict[brief.Origin, Finding]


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
) -> tuple[Finding, ...]:
    prior_map = {f.origin: f for f in prior}
    need(
        len(prior_map) == len(prior) and len(prior_map) == len(manifest_findings),
        "findings",
    )
    need(all(f.unit in units for f in prior), "findings")
    need(
        {i.origin: i.state for i in manifest_findings}
        == {k: f.status for k, f in prior_map.items()},
        "findings",
    )
    found: list[Finding] = []
    for r in answer.rechecks:
        old = prior_map[r.origin]
        if settled(old) or (old.status == r.state and closed(old)):
            found.append(old)
        else:
            found.append(
                replace(
                    old,
                    status=r.state,
                    by=who,
                    evidence=answer_digest,
                    person=None,
                )
            )
    if verdict == "REFUTED":
        need(answer.findings or any(not closed(f) for f in found), "findings")
    owners = dict(owners_in)
    need(len(owners_in) == len(owners) == len(answer.findings), "findings")
    need(
        owners.keys() == {f.key for f in answer.findings}
        and set(owners.values()) <= set(units),
        "findings",
    )
    for f in answer.findings:
        origin = brief.Origin(group, f.repo, f.round, f.key, answer_digest, f.tree)
        found.append(Finding(owners[f.key], origin, who, (f.severity or "",), f.state))
    return tuple(found)


def advance_counts(
    counts_in: tuple[tuple[str, int], ...],
    units: tuple[str, ...],
    found: tuple[Finding, ...],
) -> tuple[dict[str, int], set[str]]:
    counts = {u: n + 1 for u, n in counts_in if type(n) is int and n >= 0}
    need(counts.keys() == set(units) and len(counts) == len(counts_in), "round")
    remove = {
        f.unit for f in found if blocking(f) and not closed(f) and counts[f.unit] >= 3
    }
    return counts, remove


def collect_findings(
    groups: Sequence[GroupRecord],
    release_findings: tuple[Finding, ...],
    shipping: set[str],
) -> FindingState:
    known: dict[brief.Origin, Finding] = {}
    settled_origins: set[brief.Origin] = set()
    closures: set[Finding] = set()
    for g in groups:
        if not g.reviews:
            continue
        for record in g.reviews:
            for item in record.findings:
                if item.unit in shipping:
                    retain(known.get(item.origin), item)
                    known[item.origin] = item
                    if settled(item):
                        settled_origins.add(item.origin)
                    if (
                        item.by == record.reviewer
                        and item.evidence == record.answer
                        and closed(item)
                    ):
                        closures.add(item)
    findings = {f.origin: f for f in release_findings}
    need(
        len(findings) == len(release_findings) and known.keys() <= findings.keys(),
        "findings",
    )
    # Select the current state from the unit's own last answer, independent
    # of the order in which the receiver lists old and new groups.
    latest = {f.origin: f for g in groups if g.reviews for f in g.reviews[-1].findings}
    return FindingState(known, settled_origins, closures, findings, latest)


def validate_fixes(
    findings: Mapping[brief.Origin, Finding],
    fixes: Sequence[FixRecord],
    tests: set[tuple[str, str]],
    lead: str,
) -> set[brief.Origin]:
    fixed: set[brief.Origin] = set()
    for fix in fixes:
        f = findings[fix.finding]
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
    reviewed: Mapping[str, ReviewRecord],
) -> None:
    for origin, f in state.findings.items():
        old = state.latest.get(origin)
        retain(state.known.get(origin), f)
        retain(old, f)
        if origin in state.settled:
            need(settled(f) or person(f.withdrawn_by), "findings")
        if settled(f) or origin in fixed:
            continue
        need(old and f.unit in reviewed, "findings")
        current = reviewed[f.unit]
        if old == f and f in state.closures:
            continue
        if blocking(f):
            need(dict(current.counts)[f.unit] < 3, "third-high")
            raise Hold("open-blocker")
        need(f.owner, "follow-up")
