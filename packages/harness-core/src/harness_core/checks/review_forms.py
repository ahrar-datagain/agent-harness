"""Judged file forms, Git comparisons, signed fix steps, waivers and walks."""

from dataclasses import dataclass
from hashlib import sha256

from harness_core import decisions as d
from harness_core.checks import brief, coverage, journey, leftovers
from harness_core.checks.review_findings import Finding, Hold, need, person
from harness_core.decisions.model import canonical

type Form = tuple[str, str, str | None]
type Walk = tuple[
    journey.JourneyRequest, coverage.CoverageOutcome, journey.JourneyResult
]


def _digest(text: str) -> str:
    return sha256(text.encode()).hexdigest()


def revision(exports: tuple[brief.Export, ...]) -> str:
    trees = {e.repo: e.tree for e in exports}
    need(trees and len(trees) == len(exports), "stale")
    return _digest(exports[0].tree if len(exports) == 1 else canonical(trees))


def gate_binding(
    gate: coverage.CoverageOutcome | None, tree: str
) -> coverage.CoverageBinding:
    if (
        not gate
        or not gate.binding
        or gate.status != "complete"
        or gate.verdict != "allow"
    ):
        raise Hold(gate.reason if gate and gate.reason else "gates")
    need(gate.binding.revision == tree, "stale")
    return gate.binding


@dataclass(frozen=True)
class Review:
    target: brief.Target
    units: tuple[str, ...]
    reviewer: str
    contributions: tuple[tuple[Form, tuple[str, ...]], ...]
    flows: tuple[str, ...]
    packet: str
    answer: str
    findings: tuple[Finding, ...]
    counts: tuple[tuple[str, int], ...]
    verdict: str

    @property
    def paths(self) -> tuple[Form, ...]:
        return tuple(form for form, _ in self.contributions)


def check_review_shape(record: object) -> Review:
    need(type(record) is Review, "record-format")
    assert isinstance(record, Review)
    contribs: object = record.contributions
    need(type(contribs) is tuple, "record-format")
    assert isinstance(contribs, tuple)
    for entry in contribs:
        need(
            type(entry) is tuple
            and len(entry) == 2
            and type(entry[0]) is tuple
            and len(entry[0]) == 3
            and type(entry[1]) is tuple
            and bool(entry[1])
            and all(type(u) is str and bool(u) for u in entry[1]),
            "record-format",
        )
    raw_findings: object = record.findings
    need(type(raw_findings) is tuple, "record-format")
    assert isinstance(raw_findings, tuple)
    for item in raw_findings:
        need(type(item) is Finding, "record-format")
    return record


@dataclass(frozen=True)
class Comparison:
    revision: str
    contains: frozenset[str]
    changes: tuple[tuple[Form, Form], ...]


@dataclass(frozen=True)
class Group:
    group: str
    units: tuple[str, ...]
    paths: tuple[Form, ...]
    flows: tuple[str, ...]
    reviews: tuple[Review, ...] = ()


@dataclass(frozen=True)
class Waiver:
    source: d.Provenance
    reason: str
    expires: str
    group: str | None = None
    paths: tuple[Form, ...] = ()
    withdrawn: bool = False


@dataclass(frozen=True)
class Fix:
    before: tuple[Form, ...]
    after: tuple[Form, ...]
    finding: brief.Origin
    authors: tuple[str, ...]
    signed: str
    evidence: str


@dataclass(frozen=True)
class Release:
    base: str
    ship: tuple[brief.Export, ...]
    comparisons: tuple[Comparison, ...]
    groups: tuple[Group, ...]
    gate: coverage.CoverageOutcome
    walks: tuple[tuple[tuple[str, ...], Walk], ...]
    required: tuple[str, ...] = ()
    findings: tuple[Finding, ...] = ()
    waivers: tuple[Waiver, ...] = ()
    fixes: tuple[Fix, ...] = ()
    tests: tuple[tuple[str, str], ...] = ()
    configuration: tuple[tuple[str, str], ...] = ()
    generated: tuple[tuple[Form, str], ...] = ()
    required_sweeps: tuple[tuple[str, d.VersionRef], ...] = ()
    sweeps: tuple[tuple[str, leftovers.Inventory, leftovers.LeftoversResult], ...] = ()
    dependencies: tuple[d.VersionRef, ...] = ()
    history: tuple[d.VersionRef, ...] = ()


@dataclass(frozen=True)
class FormsState:
    line: dict[str, Comparison]
    exempt: set[Form]
    obligations: set[str]
    recheck: dict[str, set[Form]]
    judged: dict[Form, list[tuple[str, set[str]]]]
    affected: dict[tuple[str, str], set[str]]
    last: dict[str, set[str]]
    shipping: set[str]
    waived_units: set[str]
    reviewed: dict[str, Review]
    tests: set[tuple[str, str]]


def _judgments(
    start: Form,
    final: Form,
    rev: str,
    line: dict[str, Comparison],
    judged: dict[Form, list[tuple[str, set[str]]]],
    steps: dict[Form, list[Form]],
    tests: set[tuple[str, str]],
) -> list[set[str]]:
    # Follow signatures backwards. Only crossing the actual input
    # form allows a judgment from before this comparison.
    stack = [(final, False)]
    seen: set[tuple[Form, bool]] = set()
    later: list[set[str]] = []
    while stack:
        form, crossed = stack.pop()
        if (form, crossed) in seen:
            continue
        seen.add((form, crossed))
        for n, fs in judged.get(form, ()):
            if rev in line[n].contains or (crossed and n in line[rev].contains):
                later.append(fs)
        if crossed and form[2] is None and form[:2] in tests:
            later.append(set())
        for previous in steps.get(form, ()):
            stack.append((previous, crossed or previous == start))
    return later


def collect_forms(r: Release) -> FormsState:
    ship = revision(r.ship)
    gate_binding(r.gate, ship)
    line = {c.revision: c for c in r.comparisons}
    need(len(line) == len(r.comparisons) and ship in line and r.base in line, "stale")
    need(not line[ship].changes and line.keys() <= line[ship].contains, "stale")
    waived = {w.group for w in r.waivers if w.group}
    need(
        r.groups and len({g.group for g in r.groups}) == len(r.groups), "missing-group"
    )
    need(waived == {g.group for g in r.groups if not g.reviews}, "missing-group")
    exempt = {p for w in r.waivers for p in w.paths}
    for w in r.waivers:
        need(person(w.source) and not w.withdrawn and w.reason.strip(), "waiver")
        need(bool(w.group) != bool(w.paths), "waiver")
    for form, lane in r.generated:
        need(lane in r.gate.required and form[2], "generated")
        exempt.add(form)
    # The release delta needs a judgment. Changes since each group's last
    # round need a judgment that also contained that round's tree.
    obligations = {r.base}
    recheck: dict[str, set[Form]] = {}
    judged: dict[Form, list[tuple[str, set[str]]]] = {}
    affected: dict[tuple[str, str], set[str]] = {}
    last: dict[str, set[str]] = {}
    reviewed: dict[str, Review] = {}
    shipping = {u for g in r.groups for u in g.units}
    waived_units: set[str] = set()
    for g in r.groups:
        need(g.units and len(set(g.units)) == len(g.units), "missing-unit")
        if not g.reviews:
            waived_units.update(g.units)
            exempt.update(g.paths)
            for flow in g.flows:
                last.setdefault(flow, set()).add(ship)
            continue
        active = set(g.units)
        # A later edit can keep lines from a previous contributor. For
        # this path, count only rounds without the departed contributor.
        departed: dict[tuple[str, str], set[str]] = {}
        for record in g.reviews:
            if active.issuperset(record.units):
                continue
            for form, contributors in record.contributions:
                if gone := set(contributors) - active:
                    departed.setdefault(form[:2], set()).update(gone)
        own_paths: set[Form] = set()
        own_flows: set[str] = set()
        for record in g.reviews:
            participants = set(record.units)
            own_flows.update(record.flows)
            rev = revision(record.target.exports)
            need(rev in line and record.target.group == g.group, "stale")
            flows = set(record.flows)
            for form, _ in record.contributions:
                own_paths.add(form)
                key = form[:2]
                affected.setdefault(key, set()).update(record.flows)
                if key in departed and not departed[key].isdisjoint(participants):
                    recheck.setdefault(rev, set()).add(form)
                else:
                    judged.setdefault(form, []).append((rev, flows))
            for flow in record.flows:
                last.setdefault(flow, set()).add(rev)
        final = g.reviews[-1]
        need(set(final.units) == active, "missing-unit")
        need(final.verdict != "UNPROVEN", "unproven")
        need(set(g.paths) <= own_paths and set(g.flows) <= own_flows, "coverage")
        reviewed.update(dict.fromkeys(g.units, final))
        obligations.add(revision(final.target.exports))
    tests = set(r.tests) - set(r.configuration)
    return FormsState(
        line,
        exempt,
        obligations,
        recheck,
        judged,
        affected,
        last,
        shipping,
        waived_units,
        reviewed,
        tests,
    )


def build_fix_steps(
    fixes: tuple[Fix, ...],
    judged: dict[Form, list[tuple[str, set[str]]]],
    affected: dict[tuple[str, str], set[str]],
    tests: set[tuple[str, str]],
) -> dict[Form, list[Form]]:
    steps: dict[Form, list[Form]] = {}
    for fix in fixes:
        for before, after in zip(fix.before, fix.after, strict=True):
            key = before[:2]
            new_test = before[2] is None and key in tests
            need(
                key == after[:2] and (before in judged or before in steps or new_test),
                "stale",
            )
            steps.setdefault(after, []).append(before)
            affected.setdefault(key, set())
    return steps


def verify_coverage_and_walks(
    r: Release, forms: FormsState, steps: dict[Form, list[Form]]
) -> None:
    line = forms.line
    # A removed addition can disappear from both ordinary diffs. Compare
    # every departed contribution with what ships, even on an unchanged path.
    for rev in forms.obligations | forms.recheck.keys():
        delta = dict(line[rev].changes)
        starts: set[Form] = set(delta) if rev in forms.obligations else set()
        starts.update(forms.recheck.get(rev, ()))
        for start in starts:
            final_form = delta.get(start, start)
            if final_form in forms.exempt:
                continue
            path = final_form[:2]
            need(start[:2] == path and path in forms.affected, "uncovered-path")
            later = _judgments(
                start, final_form, rev, line, forms.judged, steps, forms.tests
            )
            need(later, "stale")
            need(any(forms.affected[path] <= fs for fs in later), "shared-workflow")
    walked: dict[str, set[str]] = {}
    for names, (request, _, out) in r.walks:
        if out.verdict != "allow" or not out.proof:
            raise Hold(out.reason or "walk-mismatch")
        cut = line.get(request.plan.suite.revision)
        if not cut:
            raise Hold("walk-mismatch")
        for flow in names:
            walked[flow] = set(cut.contains)
    need(set(r.required) == walked.keys(), "walk-mismatch")
    for flow in r.required:
        need(flow in forms.last and forms.last[flow] <= walked[flow], "walk-mismatch")
