"""Judged file forms, parent-edge Git DAGs, departure clearing, waivers and walks."""

from collections import deque
from dataclasses import dataclass
from hashlib import sha256

from harness_core import decisions as d
from harness_core.checks import brief, coverage, journey, leftovers
from harness_core.checks.review_findings import (
    DepartureKnowledge,
    Finding,
    Hold,
    need,
    person,
)
from harness_core.decisions.model import canonical

type Form = tuple[str, str, str | None]
type PathKey = tuple[str, str]
type Edge = tuple[str, tuple[tuple[Form, Form], ...]]
type Walk = tuple[
    journey.JourneyRequest, coverage.CoverageOutcome, journey.JourneyResult
]
type _PathJudgment = tuple[str, set[str], Form, str, frozenset[str], Review]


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
    context: tuple[brief.Origin, ...] = ()

    @property
    def paths(self) -> tuple[Form, ...]:
        return tuple(form for form, _ in self.contributions)


def check_review_shape(record: object) -> Review:
    need(type(record) is Review, "record-format")
    assert isinstance(record, Review)
    contribs: object = record.contributions
    raw_findings: object = record.findings
    raw_context: object = record.context
    need(
        type(contribs) is tuple
        and type(raw_findings) is tuple
        and type(raw_context) is tuple,
        "record-format",
    )
    assert isinstance(contribs, tuple)
    assert isinstance(raw_findings, tuple)
    assert isinstance(raw_context, tuple)
    need(
        all(
            type(e) is tuple
            and len(e) == 2
            and type(e[0]) is tuple
            and len(e[0]) == 3
            and type(e[1]) is tuple
            and bool(e[1])
            and all(type(u) is str and bool(u) for u in e[1])
            for e in contribs
        )
        and all(type(i) is Finding for i in raw_findings)
        and all(type(c) is brief.Origin for c in raw_context),
        "record-format",
    )
    return record


@dataclass(frozen=True)
class Comparison:
    """One tree node with direct parent edges and edge diffs (linear in commits and changes)."""

    revision: str
    parents: tuple[Edge, ...] = ()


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


def _apply_edge(
    target: dict[PathKey, tuple[Form, Form]],
    changes: tuple[tuple[Form, Form], ...],
) -> None:
    for before, after in changes:
        key = before[:2]
        if key in target:
            start = target[key][0]
            if start == after:
                del target[key]
            else:
                target[key] = (start, after)
        else:
            target[key] = (before, after)


class _CommitDAG:
    """Validate the parent-edge DAG and answer ancestry and segment diffs in linear time."""

    def __init__(
        self, comparisons: tuple[Comparison, ...], base: str, ship: str
    ) -> None:
        line = {c.revision: c for c in comparisons}
        need(len(line) == len(comparisons) and ship in line and base in line, "stale")
        self.line, self.base, self.ship = line, base, ship
        children: dict[str, list[str]] = {rev: [] for rev in line}
        indegree: dict[str, int] = dict.fromkeys(line, 0)
        for rev, node in line.items():
            if rev == base:
                need(not node.parents, "stale")
                continue
            need(bool(node.parents), "stale")
            seen_parents: set[str] = set()
            for parent, changes in node.parents:
                need(
                    parent in line and parent != rev and parent not in seen_parents,
                    "stale",
                )
                seen_parents.add(parent)
                children[parent].append(rev)
                indegree[rev] += 1
                for before, after in changes:
                    need(before[:2] == after[:2] and before != after, "stale")
        reachable: set[str] = {ship}
        walk = deque([ship])
        while walk:
            for parent, _ in line[walk.popleft()].parents:
                if parent not in reachable:
                    reachable.add(parent)
                    walk.append(parent)
        need(len(reachable) == len(line) and base in reachable, "stale")
        queue = deque(rev for rev, deg in indegree.items() if deg == 0)
        topo: list[str] = []
        while queue:
            cur = queue.popleft()
            topo.append(cur)
            for nxt in children[cur]:
                indegree[nxt] -= 1
                if indegree[nxt] == 0:
                    queue.append(nxt)
        need(len(topo) == len(line), "stale")
        self.topo, self.children = topo, children
        chain_id: dict[str, int] = {}
        chain_pos: dict[str, int] = {}
        reach: list[dict[int, int]] = []
        base_forms: dict[PathKey, Form] = {}
        final_forms: dict[PathKey, Form] = {}
        for rev in topo:
            ps = line[rev].parents
            if len(ps) == 1 and len(children[ps[0][0]]) == 1:
                p = ps[0][0]
                chain_id[rev] = chain_id[p]
                chain_pos[rev] = chain_pos[p] + 1
            else:
                chain_id[rev] = len(reach)
                chain_pos[rev] = 0
                anc: dict[int, int] = {}
                for p, _ in ps:
                    pcid, ppos = chain_id[p], chain_pos[p]
                    if ppos > anc.get(pcid, -1):
                        anc[pcid] = ppos
                    for k, v in reach[pcid].items():
                        if v > anc.get(k, -1):
                            anc[k] = v
                reach.append(anc)
            for _, changes in ps:
                for before, after in changes:
                    key = after[:2]
                    base_forms.setdefault(key, before)
                    final_forms[key] = after
        self._chain_id, self._chain_pos, self._reach = chain_id, chain_pos, reach
        self._base_forms, self._final_forms = base_forms, final_forms

    def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        ca, cd = self._chain_id[ancestor], self._chain_id[descendant]
        if ca == cd:
            return self._chain_pos[ancestor] <= self._chain_pos[descendant]
        return self._chain_pos[ancestor] <= self._reach[cd].get(ca, -1)

    def final_form(self, key: PathKey, fallback: Form) -> Form:
        return self._final_forms.get(key, fallback)

    def base_form(self, key: PathKey, fallback: Form) -> Form:
        return self._base_forms.get(key, fallback)

    def obligation_diffs(self, obligations: set[str]) -> list[tuple[str, Form, Form]]:
        """Compose edge diffs only between consecutive obligation nodes on the DAG."""
        stops = obligations | {self.ship}
        rem_out = {rev: len(ch) for rev, ch in self.children.items()}
        active_obs: dict[str, tuple[str, ...]] = {self.base: (self.base,)}
        open_seg: dict[str, dict[str, dict[PathKey, tuple[Form, Form]]]] = {
            self.base: {}
        }
        emitted: list[tuple[str, Form, Form]] = []
        for rev in self.topo:
            if rev == self.base:
                continue
            seg: dict[str, dict[PathKey, tuple[Form, Form]]] = {}
            for p, edge_changes in self.line[rev].parents:
                rem_out[p] -= 1
                if p in stops:
                    if p not in seg:
                        omap: dict[PathKey, tuple[Form, Form]] = {}
                        _apply_edge(omap, edge_changes)
                        seg[p] = omap
                else:
                    p_seg = (
                        open_seg.pop(p)
                        if rem_out[p] == 0
                        else {o: dict(m) for o, m in open_seg[p].items()}
                    )
                    for o1 in active_obs[p]:
                        if o1 in seg:
                            continue
                        omap = p_seg.get(o1, {})
                        _apply_edge(omap, edge_changes)
                        seg[o1] = omap
            if rev in stops:
                for o1, pmap in seg.items():
                    for start, end in pmap.values():
                        emitted.append((o1, start, end))
                active_obs[rev] = (rev,)
                open_seg[rev] = {}
            else:
                active_obs[rev] = tuple(seg)
                open_seg[rev] = seg
        return emitted


@dataclass(frozen=True)
class _DepartureObligation:
    origin_group: str
    departed_units: frozenset[str]
    rev: str
    form: Form
    dissolved: bool


@dataclass(frozen=True)
class FormsState:
    dag: _CommitDAG
    path_exempt: set[Form]
    waived_groups: set[str]
    obligations: set[str]
    departures: tuple[_DepartureObligation, ...]
    judged: dict[Form, list[tuple[str, set[str]]]]
    path_judgments: dict[PathKey, list[_PathJudgment]]
    affected: dict[PathKey, set[str]]
    group_path_flows: dict[tuple[str, PathKey], set[str]]
    last: dict[str, set[str]]
    shipping: set[str]
    waived_units: set[str]
    reviewed: dict[str, Review]
    tests: set[PathKey]


def _judgments(
    start: Form,
    final: Form,
    rev: str,
    dag: _CommitDAG,
    judged: dict[Form, list[tuple[str, set[str]]]],
    steps: dict[Form, list[Form]],
    tests: set[PathKey],
) -> list[set[str]]:
    stack = [(final, False)]
    seen: set[tuple[Form, bool]] = set()
    later: list[set[str]] = []
    while stack:
        form, crossed = stack.pop()
        if (form, crossed) in seen:
            continue
        seen.add((form, crossed))
        for n, fs in judged.get(form, ()):
            if dag.is_ancestor(rev, n) or (crossed and dag.is_ancestor(n, rev)):
                later.append(fs)
        if crossed and form[2] is None and form[:2] in tests:
            later.append(set())
        for previous in steps.get(form, ()):
            stack.append((previous, crossed or previous == start))
    return later


def collect_forms(r: Release) -> FormsState:
    ship = revision(r.ship)
    gate_binding(r.gate, ship)
    dag = _CommitDAG(r.comparisons, r.base, ship)
    need(
        r.groups and len({g.group for g in r.groups}) == len(r.groups), "missing-group"
    )
    waived_groups = {w.group for w in r.waivers if w.group}
    path_exempt = {p for w in r.waivers for p in w.paths}
    for w in r.waivers:
        need(
            person(w.source)
            and not w.withdrawn
            and w.reason.strip()
            and bool(w.group) != bool(w.paths),
            "waiver",
        )
    for form, lane in r.generated:
        need(lane in r.gate.required and form[2], "generated")
        path_exempt.add(form)
    active_ids = {g.group for g in r.groups if g.units}
    need(bool(active_ids), "missing-unit")
    need(waived_groups <= active_ids, "missing-group")
    need(
        {g.group for g in r.groups if g.units and not g.reviews} <= waived_groups,
        "missing-group",
    )
    obligations = {r.base}
    departures: list[_DepartureObligation] = []
    judged: dict[Form, list[tuple[str, set[str]]]] = {}
    path_judgments: dict[PathKey, list[_PathJudgment]] = {}
    affected: dict[PathKey, set[str]] = {}
    group_path_flows: dict[tuple[str, PathKey], set[str]] = {}
    last: dict[str, set[str]] = {}
    reviewed: dict[str, Review] = {}
    shipping = {u for g in r.groups for u in g.units}
    waived_units: set[str] = set()
    unwaived_paths: set[PathKey] = set()
    waived_candidates: list[Form] = []
    for g in r.groups:
        for record in g.reviews:
            check_review_shape(record)
        need(len(set(g.units)) == len(g.units), "missing-unit")
        is_dissolved = not g.units
        is_waived = g.group in waived_groups
        if is_dissolved:
            need(bool(g.reviews) and not g.paths, "missing-unit")
        if is_waived:
            waived_units.update(g.units)
            waived_candidates.extend(g.paths)
            for flow in g.flows:
                last.setdefault(flow, set()).add(ship)
            if not g.reviews:
                continue
        active = set(g.units)
        active_frozen = frozenset(active)
        departed: dict[PathKey, set[str]] = {}
        for record in g.reviews:
            if not active.issuperset(record.units):
                for form, contributors in record.contributions:
                    if gone := set(contributors) - active:
                        departed.setdefault(form[:2], set()).update(gone)
        own_paths: set[Form] = set()
        own_flows: set[str] = set()
        prev_rev: str | None = None
        for record in g.reviews:
            participants = set(record.units)
            own_flows.update(record.flows)
            rev = revision(record.target.exports)
            need(rev in dag.line and record.target.group == g.group, "stale")
            if prev_rev is not None:
                need(dag.is_ancestor(prev_rev, rev), "stale")
            prev_rev = rev
            flows = set(record.flows)
            for form, _ in record.contributions:
                own_paths.add(form)
                key = form[:2]
                group_path_flows.setdefault((g.group, key), set()).update(record.flows)
                if not is_waived:
                    unwaived_paths.add(key)
                if not is_dissolved:
                    affected.setdefault(key, set()).update(record.flows)
                if key in departed and not departed[key].isdisjoint(participants):
                    departures.append(
                        _DepartureObligation(
                            g.group,
                            frozenset(departed[key] & participants),
                            rev,
                            form,
                            is_dissolved,
                        )
                    )
                elif not is_dissolved and not is_waived:
                    judged.setdefault(form, []).append((rev, flows))
                    path_judgments.setdefault(key, []).append(
                        (rev, flows, form, g.group, active_frozen, record)
                    )
            if not is_dissolved:
                for flow in record.flows:
                    last.setdefault(flow, set()).add(rev)
        if not is_dissolved:
            final = g.reviews[-1]
            need(set(final.units) == active, "missing-unit")
            if not is_waived:
                need(final.verdict != "UNPROVEN", "unproven")
            need(set(g.paths) <= own_paths and set(g.flows) <= own_flows, "coverage")
            if not is_waived:
                reviewed.update(dict.fromkeys(g.units, final))
                obligations.add(revision(final.target.exports))
    path_exempt.update(f for f in waived_candidates if f[:2] not in unwaived_paths)
    tests = set(r.tests) - set(r.configuration)
    return FormsState(
        dag,
        path_exempt,
        waived_groups,
        obligations,
        tuple(departures),
        judged,
        path_judgments,
        affected,
        group_path_flows,
        last,
        shipping,
        waived_units,
        reviewed,
        tests,
    )


def build_fix_steps(
    fixes: tuple[Fix, ...],
    judged: dict[Form, list[tuple[str, set[str]]]],
    affected: dict[PathKey, set[str]],
    tests: set[PathKey],
) -> dict[Form, list[Form]]:
    """Build the signed-step graph and verify every fix traces to an anchor in O(V + E)."""
    steps: dict[Form, list[Form]] = {}
    fwd: dict[Form, list[Form]] = {}
    befores: list[Form] = []
    for fix in fixes:
        for before, after in zip(fix.before, fix.after, strict=True):
            key = before[:2]
            need(key == after[:2], "stale")
            steps.setdefault(after, []).append(before)
            fwd.setdefault(before, []).append(after)
            affected.setdefault(key, set())
            befores.append(before)
    anchored = {b for b in befores if b in judged or (b[2] is None and b[:2] in tests)}
    queue = deque(anchored)
    while queue:
        for nxt in fwd.get(queue.popleft(), ()):
            if nxt not in anchored:
                anchored.add(nxt)
                queue.append(nxt)
    need(all(b in anchored for b in befores), "stale")
    return steps


def verify_coverage_and_walks(
    r: Release,
    forms: FormsState,
    steps: dict[Form, list[Form]],
    knowledge: DepartureKnowledge,
) -> None:
    dag = forms.dag
    obligations = set(forms.obligations)
    for dep in forms.departures:
        key = dep.form[:2]
        final_form = dag.final_form(key, dep.form)
        if final_form in forms.path_exempt or dep.origin_group in forms.waived_groups:
            continue
        if dep.dissolved and final_form == dag.base_form(key, dep.form):
            continue
        req_flows = forms.group_path_flows.get((dep.origin_group, key), set())
        for u in dep.departed_units:
            needed_open = knowledge.open_at_departure.get(
                (dep.origin_group, u), frozenset()
            )
            cleared: list[tuple[str, Form, set[str]]] = []
            for (
                r_c,
                flows_c,
                form_c,
                grp_c,
                active_c,
                rec_c,
            ) in forms.path_judgments.get(key, ()):
                if not dag.is_ancestor(dep.rev, r_c) or not (req_flows <= flows_c):
                    continue
                same_group = (
                    grp_c == dep.origin_group
                    and u not in rec_c.units
                    and knowledge.knows(dep.origin_group, u, rec_c)
                )
                carrier = (
                    u in active_c
                    and u in rec_c.units
                    and (
                        not needed_open
                        or needed_open <= {item.origin for item in rec_c.findings}
                    )
                )
                if same_group or carrier:
                    cleared.append((r_c, form_c, flows_c))
            need(cleared, "stale")
            for r_c, form_c, flows_c in cleared:
                obligations.add(r_c)
                if form_c == final_form:
                    need(
                        forms.affected.get(key, set()) <= flows_c
                        or any(
                            forms.affected.get(key, set()) <= fs
                            for fs in _judgments(
                                form_c,
                                final_form,
                                r_c,
                                dag,
                                forms.judged,
                                steps,
                                forms.tests,
                            )
                        ),
                        "shared-workflow",
                    )
    for rev, start, _ in dag.obligation_diffs(obligations):
        key = start[:2]
        final_form = dag.final_form(key, start)
        if start == final_form or final_form in forms.path_exempt:
            continue
        need(key in forms.affected, "uncovered-path")
        later = _judgments(
            start, final_form, rev, dag, forms.judged, steps, forms.tests
        )
        need(later, "stale")
        need(any(forms.affected[key] <= fs for fs in later), "shared-workflow")
    walked: dict[str, list[str]] = {}
    for names, (request, _, out) in r.walks:
        if out.verdict != "allow" or not out.proof:
            raise Hold(out.reason or "walk-mismatch")
        cut_rev = request.plan.suite.revision
        need(cut_rev in dag.line, "walk-mismatch")
        for flow in names:
            walked.setdefault(flow, []).append(cut_rev)
    need(set(r.required) == walked.keys(), "walk-mismatch")
    for flow in r.required:
        need(
            flow in forms.last
            and any(
                all(dag.is_ancestor(req_rev, cut_rev) for req_rev in forms.last[flow])
                for cut_rev in walked[flow]
            ),
            "walk-mismatch",
        )
