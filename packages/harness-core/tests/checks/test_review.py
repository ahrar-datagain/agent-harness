"""Exercise group decisions with upstream issuances and a private Git history."""

import json
import os
import signal
import subprocess
from collections.abc import Generator, Iterator
from contextlib import ExitStack, contextmanager, nullcontext
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
from importlib.resources import files
from tempfile import TemporaryDirectory
from typing import Any, cast
from unittest.mock import patch
from uuid import uuid4

import pytest

from harness_core import clock, matrix
from harness_core import decisions as d
from harness_core.checks import (
    assignment,
    brief,
    claims,
    coverage,
    journey,
    leftovers,
    premise,
    review,
    scope,
    watch,
)
from harness_core.checks.review import (
    Comparison,
    Decision,
    Finding,
    Fix,
    Form,
    Group,
    Panel,
    Release,
    Review,
    Waiver,
    Walk,
)
from harness_core.decisions.model import canonical

from . import scope_fixtures as grants
from . import test_assignment as slots
from . import test_brief as packets
from . import test_challenges as challenges
from . import test_claims as releases
from . import test_coverage as gates
from . import test_journey as walks
from . import test_leftovers as sweeps
from . import test_premise as plans
from . import test_stages as stages
from . import test_watch as subjects
from .scope_fixtures import digest

type Facts = dict[str, Any]
OTHER = {"14.g.slot-winner", "14.r.slot-race"}
CASES = {
    row.id: row
    for row in matrix.corpus()
    if 14 in row.proposals and row.id not in OTHER
}


@dataclass(frozen=True)
class Graph:
    heads: dict[str, str]
    trees: dict[str, str]
    states: dict[str, dict[str, str]]
    parents: dict[str, set[str]]
    direct_parents: dict[str, tuple[str, ...]]

    def form(self, name: str, path: str) -> Form:
        state = self.states[name]
        return "main", path, digest(state[path]) if path in state else None

    def forms(self, name: str, paths: tuple[str, ...]) -> tuple[Form, ...]:
        return tuple(self.form(name, p) for p in paths)

    def changes(self, base: str, ship: str) -> tuple[Form, ...]:
        old, new = self.states[base], self.states[ship]
        return self.forms(
            ship,
            tuple(
                sorted(p for p in old.keys() | new.keys() if old.get(p) != new.get(p))
            ),
        )

    def comparisons(self, ship: str) -> tuple[Comparison, ...]:
        live = self.parents[ship]
        return tuple(
            Comparison(
                digest(self.trees[n]),
                tuple(
                    (
                        digest(self.trees[p]),
                        tuple(
                            (self.form(p, form[1]), form) for form in self.changes(p, n)
                        ),
                    )
                    for p in self.direct_parents[n]
                ),
            )
            for n in sorted(live)
        )


@contextmanager
def history() -> Generator[Graph]:
    """Object-only throwaway Git. Read modes, object types, ids and ancestry back."""
    with TemporaryDirectory() as home:
        env = dict(
            PATH=os.environ["PATH"],
            HOME=home,
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
        )
        for actor in ("AUTHOR", "COMMITTER"):
            env[f"GIT_{actor}_NAME"] = "example"
            env[f"GIT_{actor}_EMAIL"] = "example@users.noreply.github.com"

        def git(*args: str, data: str = "") -> str:
            with subprocess.Popen(
                ["git", *args],
                cwd=home,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
                start_new_session=True,
            ) as proc:
                try:
                    output, _ = proc.communicate(data, timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()
                    raise
                assert proc.returncode == 0
                return output.strip()

        git("init", "--bare", "--quiet")
        blobs = {
            s: git("hash-object", "-w", "--stdin", data=s)
            for s in (
                "initial",
                "append(item)",
                "fixed",
                "third",
                "append(item)\nthird",
            )
        }
        heads: dict[str, str] = {}
        trees: dict[str, str] = {}
        states: dict[str, dict[str, str]] = {}
        parents: dict[str, set[str]] = {}

        def add(name: str, entries: dict[str, str], *prior: str) -> None:
            tree = git(
                "mktree",
                data="".join(
                    f"{'100755' if x.startswith('+') else '100644'} blob {blobs[x.removeprefix('+')]}\t{p}\n"
                    for p, x in sorted(entries.items())
                ),
            )
            head = git(
                "commit-tree",
                tree,
                *(item for n in prior for item in ("-p", heads[n])),
                data=name,
            )
            heads[name] = head
            trees[name] = tree
            states[name] = {
                p: meta
                for line in git("ls-tree", head).splitlines()
                for meta, p in [line.split("\t")]
            }

        base = {"retry.py": "initial", "old.py": "initial"}
        a = {**base, "retry.py": "append(item)"}
        b = {**a, "shared.py": "fixed", "retry.py": "fixed"}
        c = {**b, "cli.py": "third"}
        add("base", base)
        add("a", a, "base")
        add("amended", a, "base")
        add("b", b, "a")
        add("c", c, "b")
        add("fix", {**c, "retry.py": "third"}, "c")
        add("signed", {**c, "shared.py": "third"}, "c")
        add("signed-twice", {**c, "shared.py": "+third"}, "signed")
        add("tested", {**a, "test_retry.py": "third"}, "a")
        add("around", {**c, "shared.py": "initial"}, "b")
        add("put-back", c, "around")
        add("wrong-fix", {**c, "shared.py": "third"}, "put-back")
        add("pair", {**a, "leaving.py": "initial"}, "base")
        add("pair-2", {**a, "leaving.py": "third"}, "pair")
        add("pair-3", {**a, "leaving.py": "append(item)\nthird"}, "pair-2")
        add("remaining", a, "pair-3")
        add("portion", {**a, "leaving.py": "append(item)"}, "pair-3")
        later = {**a, "cli.py": "third"}
        add("later", later, "remaining")
        add("complete", {**later, "test_cli.py": "third"}, "later")
        add("side", {**base, "cli.py": "third"}, "base")
        add("merged", {**a, "cli.py": "third"}, "a", "side")
        add("gone", {**base, "shared.py": "fixed", "cli.py": "third"}, "c")
        add("restore", {**b, "retry.py": "append(item)"}, "b")
        add("mode", {**a, "retry.py": "+append(item)"}, "a")
        add("delete", {"retry.py": "append(item)"}, "a")
        add("rename", {"retry.py": "append(item)", "new.py": "initial"}, "a")
        add("lock", {**a, "deps.lock": "fixed"}, "a")
        add("extra", {**a, "unowned": "third"}, "a")
        add("large", {**base, **{f"part-{i}": "fixed" for i in range(1000)}}, "base")
        names = {h: n for n, h in heads.items()}
        direct: dict[str, tuple[str, ...]] = {}
        for line in git(
            "rev-list", "--parents", "--reverse", "--topo-order", *heads.values()
        ).splitlines():
            h, *prev = line.split()
            direct[names[h]] = tuple(names[p] for p in prev)
            parents[names[h]] = {names[h]}.union(*(parents[names[p]] for p in prev))
        yield Graph(heads, trees, states, parents, direct)


@pytest.fixture(scope="module")
def graph() -> Iterator[Graph]:
    with history() as data:
        yield data


def issue_gate(
    project: str, head: str, parent: d.VersionRef, key: str = "06.g.complete"
) -> coverage.CoverageOutcome:
    """Bind the runner and each lane before the reader sees any reports."""
    step = gates.sample(key)
    step["project"] = project
    pin, adapter, verifier = gates.prepare(step)
    pin = replace(pin, scope=parent, release_id=grants.RELEASE, revision=digest(head))
    verifier.binding = pin
    batch = adapter.batch
    assert batch and batch.reports
    adapter.batch = replace(
        batch,
        binding=pin,
        reports=tuple(replace(r, binding=pin) for r in batch.reports),
    )
    timer = clock.ManualClock(gates.USE_S * 10**9)
    issued = coverage.check_coverage(
        pin, adapter=adapter, verifier=verifier, clock=timer
    )
    checked = coverage.verify_coverage(pin, issued, verifier=verifier, clock=timer)
    assert checked == issued and adapter.reads == 1
    return checked


@dataclass(frozen=True)
class Day:
    graph: Graph
    project: str
    context: grants.ScopeFixture[scope.LeadScopeRequest]
    walk: Walk | None
    gate: coverage.CoverageOutcome
    ship: str

    @property
    def db(self) -> d.DecisionStore:
        return self.context.store

    def offer(self, release: Release) -> releases.Call:
        ctx = self.context
        receiver = releases.Receiver(
            context=ctx,
            project=self.project,
            timer=ctx.clock,
            after_resolution_ns=ctx.clock.now_ns(),
            names={digest("three"): "Product", digest("four"): "Reports"},
            revisions={
                digest(t): f"revision {i}"
                for i, t in enumerate(self.graph.trees.values())
            },
        )
        receiver.revisions.update(
            {
                inv.request.artifact: f"artifact {i}"
                for i, (_, inv, _) in enumerate(release.sweeps, 1)
            }
        )
        calls: list[releases.Call] = []

        def add(
            kind: str,
            name: str,
            pair: releases.Pair | None = None,
            revision: str = "r42",
        ) -> None:
            receiver.pair = pair
            row: Facts = dict(
                stage=kind, target="three", source=name, revision=revision
            )
            rows = [row]
            if kind == "reviewed" and pair is None:
                issued = grants.grant_event(self.db, uuid4().hex, ctx.request.approved)
                row["origin"] = self.db.append(issued, expected_revision=0).version
                if digest("four") in ctx.request.approved.targets:
                    rows.append(dict(row, target="four"))
            step = dict(
                boundary="release",
                text="Current record.",
                rows=rows,
                sources={name: row},
                promote=rows,
            )
            with releases.prepared(step, receiver) as call:
                if len(rows) > 1:
                    (record,) = call.batch.records
                    uses = tuple((r.key, r.uses[0]) for r in call.request.plan)
                    assert {k.target for k, _ in uses} == set(
                        ctx.request.approved.targets
                    )
                    assert all(u.source == record.source for _, u in uses)
                    call.batch = replace(
                        call.batch, records=(replace(record, uses=uses),)
                    )
                calls.append(call)

        gate = release.gate
        assert gate.binding
        add("checked", "gate", (gate.binding, gate))
        for i, (_, walk) in enumerate(release.walks):
            add("checked", f"walk-{i}", walk)
        for group in release.groups:
            if group.reviews:
                add(
                    "reviewed",
                    canonical([asdict(r) for r in group.reviews]),
                    revision=digest(group.reviews[-1].target.exports[0].tree),
                )
        for n, (_, inventory, result) in enumerate(release.sweeps, 1):
            add("reviewed", f"sweep-{n}", (inventory, result))
        initial = calls[0]
        request = replace(
            initial.request,
            plan=tuple(r for call in calls for r in call.request.plan),
            required=tuple(k for call in calls for k in call.request.required),
            promote=tuple(k for call in calls for k in call.request.promote),
        )
        return replace(
            initial,
            request=request,
            submission=replace(
                initial.submission,
                rows=tuple(r for call in calls for r in call.submission.rows),
            ),
            batch=replace(
                initial.batch,
                records=tuple(rec for call in calls for rec in call.batch.records),
            ),
        )


@contextmanager
def day(
    graph: Graph,
    ship: str = "a",
    walk: str | None = None,
    project: str = "acme",
    *,
    both: bool = False,
) -> Generator[Day]:
    step = walks.sample(releases.cases_for(12))
    step["project"] = project
    for part in ("policy", "suite", "observed"):
        step[part]["revision"] = graph.trees[walk or ship]
    observed: list[Walk] = []
    sessions: list[walks.Session] = []

    def issue(session: walks.Session) -> journey.JourneyResult:
        result = session.check()
        assert session.batch.outcome is not None
        observed.append((session.request, session.batch.outcome, result))
        sessions.append(session)
        return result

    with TemporaryDirectory() as home:
        with patch.object(grants, "TemporaryDirectory", lambda: nullcontext(home)):
            assert walks.decision(step, invoke=issue) == walks.ALLOW
        trial = sessions[0].trial
        yield release_day(
            graph, project, ship, trial.store, trial.leadership, observed[0], both
        )


def release_day(
    graph: Graph,
    project: str,
    ship: str,
    store: d.DecisionStore,
    leadership: d.VersionRef,
    walk: Walk | None,
    both: bool = False,
) -> Day:
    targets = (digest("three"), digest("four")) if both else (digest("three"),)
    ctx = releases.report_context(store, targets, leadership)
    assert isinstance(ctx.request, scope.LeadScopeRequest)
    direct = stages.direct_trial(
        cast(grants.ScopeFixture[scope.LeadScopeRequest], ctx), "release"
    )
    parent = direct.request.intake.scope
    assert parent
    gate = issue_gate(project, graph.trees[ship], parent)
    return Day(graph, project, direct, walk, gate, ship)


def proposal(
    store: d.DecisionStore, actor: str, group: str = "first"
) -> assignment.Request:
    parent = store.read_family(store.project, "assign", "scope", digest("lead")).version
    assert parent
    req = slots.request(
        parent, digest(actor), environment=grants.ENVIRONMENT, deputy=None
    )
    return replace(
        req,
        leadership=store.check_current(parent),
        role="reviewer",
        claims=replace(req.claims, group=digest(group)),
        event_id=digest(group + actor)[:32],
    )


def confirm(
    store: d.DecisionStore,
    actor: str,
    group: str = "first",
    *,
    released: d.VersionRef | None = None,
) -> d.VersionRef:
    req = proposal(store, actor, group)
    if released:
        req = replace(
            slots.next_event(req, released, "new-" + group), operation="replace"
        )
    return occupy(store, req)


def occupy(store: d.DecisionStore, req: assignment.Request) -> d.VersionRef:
    auth = grants.Authority()
    auth.permit_assignment(req)
    winner = assignment.reserve_assignment(store, req, verifier=auth)
    assert winner.launch and winner.receipt
    version = winner.receipt.version
    effect = assignment.check_current_assignment(
        store, req, version, verifier=auth, receipt=winner.receipt
    )
    assert effect.verdict == "allow"
    proof = slots.evidence(version, "confirmed", req.destination)
    proof = replace(proof, source=replace(proof.source, run=req.run))
    update = slots.next_event(req, version, req.event_id + "confirmation")
    auth.permit_assignment(update, proof)
    confirmed = assignment.reconcile_assignment(store, update, proof, verifier=auth)
    assert confirmed.receipt and confirmed.verdict == "allow"
    return confirmed.receipt.version


def competing(
    project: str, requests: list[str]
) -> tuple[assignment.Result, assignment.Result]:
    """Suspend one request after observing vacancy, then let its rival publish."""
    with grants.prepare(
        project, action="approve_unit", role="lead", targets=(plans.X,)
    ) as trial:
        db = trial.store
        a, b = (proposal(db, name) for name in requests)
        auth = grants.Authority()
        auth.permit_assignment(a)
        auth.permit_assignment(b)
        assert a.family == b.family
        if a == b:
            first = assignment.reserve_assignment(db, a, verifier=auth)
            second = assignment.reserve_assignment(db, b, verifier=auth)
        else:
            original = db.append
            wins: list[assignment.Result] = []

            def advance(*args: Any, **kwargs: Any) -> d.Receipt:
                with patch.object(db, "append", original):
                    wins.append(assignment.reserve_assignment(db, a, verifier=auth))
                return original(*args, **kwargs)

            with patch.object(db, "append", advance):
                second = assignment.reserve_assignment(db, b, verifier=auth)
            (first,) = wins
        print(
            "reservation",
            first.verdict,
            first.launch,
            second.verdict,
            second.reason,
            second.launch,
        )
        assert first.launch and first.receipt and not second.launch
        assert db.check_current(first.receipt.version).status == "current"
        if a == b:
            assert second.receipt and second.receipt.replayed
            assert second.receipt.version == first.receipt.version
        else:
            assert second.verdict == "hold" and second.reason == "decision_conflict"
        return first, second


def exchange(trial: packets.Trial, pin: d.VersionRef, step: Facts) -> packets.Exchange:
    data = packets.exchange(trial)
    target = replace(data.request.target, assignment=pin)

    # Keep only the former writer on its model, so dropping history would
    # really change the eligibility decision. Preserve omissions on the wire.
    def models(manifest: brief.Manifest) -> brief.Manifest:
        return replace(
            manifest,
            writers=tuple(
                replace(w, model=digest(w.actor + " model")) for w in manifest.writers
            ),
        )

    packet = replace(data.packet, target=target, manifest=models(data.packet.manifest))
    wire = brief.render(packet, data.request.form)
    selected = data.request.selected
    inv = replace(
        data.evidence.inventory, manifest=models(data.evidence.inventory.manifest)
    )
    if name := step.get("model_of"):
        author = next(w for w in inv.manifest.writers if w.actor == digest(name))
        selected = replace(
            selected, identity=replace(selected.identity, model=author.model)
        )
        inv = replace(inv, executed=selected)
    if step.get("context") == "resumed":
        selected = replace(selected, context=digest("resumed"))
        inv = replace(inv, executed=selected)
    return replace(
        data,
        request=replace(
            data.request,
            target=target,
            selected=selected,
            dispatch=sha256(wire).hexdigest(),
        ),
        packet=packet,
        evidence=replace(
            data.evidence, inventory=replace(inv, target=target), packet=wire
        ),
    )


@dataclass(frozen=True)
class Visit:
    day: Day
    panel: Panel
    wire: packets.Exchange
    follow: assignment.Request
    current: d.VersionRef
    authority: grants.Authority

    def choice(self) -> Decision:
        return accept(self)


def visit(
    t: Day,
    name: str = "a",
    group: str = "first",
    paths: tuple[str, ...] = ("retry.py",),
    *,
    flows: tuple[str, ...] = ("submit",),
    prior: tuple[Finding, ...] = (),
    count: int = 0,
    pin: d.VersionRef | None = None,
    actor: str = "observer",
    writers: int = 5,
    finding: str | None = None,
    finding_unit: int = 0,
    state: str = "fixed",
    unit: str = "one",
    base: str = "base",
    **extra: Any,
) -> Visit:
    graph = t.graph
    if pin is None:
        pin = confirm(t.db, actor, group)
    req = proposal(t.db, actor, group)
    follow = replace(
        slots.next_event(req, pin, "follow" + group), operation="follow_up"
    )
    auth = grants.Authority()
    if pin != t.context.leadership:
        auth.permit_assignment(follow, slot=pin)
    trial = packets.clean_answer()
    assert trial.answer
    trial.request["recipient"] = actor
    trial.proof["executed"] = extra.get("actual", actor)
    head, tree = graph.heads[name], graph.trees[name]
    for source in (trial.packet, trial.proof, trial.request):
        source["target"].update(
            project=t.project,
            group=group,
            round=count + 1,
            head=head,
            tree=tree,
            base=graph.heads[base],
            generation=1,
            policy=1,
        )
    for anchor in trial.proof["anchors"].values():
        anchor.update(head=head, tree=tree)
    trial.answer["assessment"]["head"] = head
    if status := extra.get("assessment"):
        trial.answer["assessment"]["status"] = status
        if status == "UNPROVEN":
            trial.answer["assessment"]["missing"] = "The result could not be read."
    members = trial.recorded["writers"]
    for member in members:
        member["unit"] = unit
    if extra.get("edited"):
        members[1]["actor"] = extra["edited"]
    if writers == 1:
        del members[0]
    for i in range(2, writers):
        members.append(
            dict(unit=f"{unit}-{i}", actor=f"actor-{i}", slot=1, phase="confirmed")
        )
    trial.recorded["paths"] = [
        dict(
            **{k: m[k] for k in ("actor", "unit", "slot")},
            repo="main",
            path=p,
            before=graph.states[base].get(p),
            after=graph.states[name].get(p),
        )
        for i in range(max(len(paths), writers))
        for p, m in [(paths[i % len(paths)], members[i % writers])]
    ]
    trial.recorded["workflows"] = [
        dict(key=f, source="card", text="Retry the request.")
        for f in (flows or ("maintenance",))
    ]
    assert all(f.origin.group == digest("first") for f in prior)
    trial.recorded["findings"] = [
        dict(
            key=f.origin.key,
            source=f.origin.source,
            tree=f.origin.tree,
            round=f.origin.round,
            group="first",
            state=f.status,
            text="Replay can add an entry.",
        )
        for f in prior
    ]
    trial.answer["rechecks"] = [
        dict(
            key=f.origin.key,
            source=f.origin.source,
            tree=f.origin.tree,
            round=f.origin.round,
            group="first",
            checked_tree=tree,
            anchor="replay",
            state=state,
        )
        for f in prior
    ]
    if finding:
        trial.answer["findings"] = [
            dict(
                key=f"F-{len(prior) + 1}",
                severity=finding,
                state="open",
                round=count + 1,
                tree=tree,
                anchor="replay",
            )
        ]
    trial.packet["manifest"] = deepcopy(trial.recorded)
    if omit := extra.get("omit"):
        trial.packet["manifest"][omit].pop()
    x = exchange(trial, pin, extra)
    sel = x.request.selected
    manifest = x.evidence.inventory.manifest
    authors = tuple(
        watch.Actor(
            w.key,
            "writer",
            replace(subjects.ACTOR.identity, actor=w.actor, model=w.model),
            w.context,
            sel.scope,
        )
        for w in manifest.writers
    )
    watcher = replace(
        sel,
        context=digest("watcher context"),
        identity=replace(sel.identity, actor=digest(extra.get("watcher", "watcher"))),
    )
    candidate = watch.Candidate(
        execution=sel,
        role="reviewer",
        approved=True,
        available=True,
        within_budget=True,
        visible=True,
        controlled=True,
        fresh=True,
    )
    risk = premise.RiskInput(
        phase="plan",
        action="edit",
        role="writer",
        mapping="manual",
        flows=("routine",),
        signals=(),
        evidence="CONFIRMED",
        irreversible=False,
    )
    units = tuple(dict.fromkeys(w.unit for w in manifest.writers))
    gate = (
        t.gate
        if name == t.ship
        else issue_gate(t.project, tree, req.leadership.version or pin)
    )
    panel = Panel(
        x.request.target.exports,
        x.request.target.group,
        count + 1,
        units,
        manifest.writers,
        authors,
        watcher,
        candidate,
        gate,
        risk,
        prior,
        tuple((u, count) for u in units),
        tuple((str(f["key"]), units[finding_unit]) for f in trial.answer["findings"]),
    )
    return Visit(t, panel, x, follow, pin, auth)


def group_of(*rs: Review) -> Group:
    r = rs[-1]
    return Group(r.target.group, r.units, r.paths, r.flows, rs)


def release_of(t: Day, *groups: Group) -> Release:
    g = t.graph
    ship = brief.Export("main", g.heads["base"], g.heads[t.ship], g.trees[t.ship])
    flows = tuple(
        dict.fromkeys(f for group in groups for f in group.flows if f != "maintenance")
    )
    findings = tuple(
        f
        for group in groups
        if group.units and group.reviews
        for f in group.reviews[-1].findings
    )
    assert not flows or t.walk
    return Release(
        digest(g.trees["base"]),
        (ship,),
        g.comparisons(t.ship),
        groups,
        t.gate,
        ((flows, t.walk),) if flows and t.walk else (),
        flows,
        findings,
    )


def reviewed(v: Visit) -> Review:
    result = v.choice()
    assert result.verdict == "allow" and result.review, result.reason
    return result.review


def decide(t: Day, r: Release, call: releases.Call | None = None) -> Decision:
    return release(r, call or t.offer(r))


def accept(v: Visit) -> Decision:
    x = v.wire
    return review.accept(
        v.day.db,
        v.panel,
        v.follow,
        v.current,
        x.request,
        x.packet,
        x.evidence,
        x.answer,
        verify=lambda p, f, c, target: (
            (p, f, c, target) == (v.panel, v.follow, v.current, x.request.target)
        ),
        grants=v.authority,
        verifier=x.verifier,
        rules=x.rules,
    )


def release(r: Release, c: releases.Call) -> Decision:
    return review.release(
        c.db,
        r,
        c.request,
        c.submission,
        verify=lambda data, req, sub, batch: (
            data == r and c.verify(req, sub, batch) is True
        ),
        grants=c.grants,
        resolver=c.resolve,
        rules=c.receiver.rules,
    )


def test_combined(graph: Graph) -> None:
    with day(graph) as t:
        v = visit(t)
        review = reviewed(v)
        r = release_of(t, group_of(review))
        call = t.offer(r)
        result = call.check()
        print(
            "combined",
            result.verdict,
            result.reason,
            result.status,
            [(x.reason, x.status) for x in result.decisions],
        )
        assert result.verdict == "allow" and len(result.decisions) == 3
        assert decide(t, r, call).reviewers == 1


def reserve(
    t: Day,
    p: Panel,
    req: assignment.Request,
    auth: grants.Authority,
    expected: str | None = None,
) -> Decision:
    return review.reserve(
        t.db,
        p,
        req,
        verify=lambda data, q: (data, q) == (p, req),
        grants=auth,
        expected=expected,
    )


def change(
    t: Day,
    request: assignment.Request,
    current: d.VersionRef,
    outcome: assignment.Resolution,
) -> d.VersionRef:
    proof = slots.evidence(current, outcome, request.destination)
    update = slots.next_event(request, current, outcome + current.event_id)
    auth = grants.Authority()
    auth.permit_assignment(update, proof)
    changed = assignment.reconcile_assignment(t.db, update, proof, verifier=auth)
    assert changed.receipt, changed.reason
    return changed.receipt.version


def test_same_reviewer_after_reserve_followup_and_fresh_task(graph: Graph) -> None:
    with day(graph, "b") as t:
        req = proposal(t.db, "observer")
        auth = grants.Authority()
        auth.permit_assignment(req)
        panel = visit(t, pin=t.context.leadership).panel
        first = reserve(t, panel, req, auth)
        assert first.assignment and first.assignment.receipt and first.reviewers == 1
        again = reserve(t, panel, req, auth)
        assert again.verdict == "allow" and again.reviewers == 0
        pin = change(t, req, first.assignment.receipt.version, "confirmed")
        one = reviewed(visit(t, pin=pin, finding="HIGH"))
        next_visit = visit(
            t,
            "b",
            paths=("retry.py", "shared.py"),
            base="a",
            count=1,
            prior=one.findings,
            pin=pin,
            context="resumed",
        )
        choice = reserve(t, next_visit.panel, next_visit.follow, next_visit.authority)
        assert choice.verdict == "allow" and choice.reviewers == 0
        assert first.binding and first.binding != choice.binding
        assert (
            reserve(
                t,
                next_visit.panel,
                next_visit.follow,
                next_visit.authority,
                choice.binding,
            ).verdict
            == "allow"
        )
        assert (
            reserve(
                t,
                next_visit.panel,
                next_visit.follow,
                next_visit.authority,
                first.binding,
            ).reason
            == "stale"
        )
        two = reviewed(next_visit)
        assert two.findings[0].status == "fixed"
        assert decide(t, release_of(t, group_of(one, two))).verdict == "allow"


def test_replacement_retains_state_and_end_after_acceptance(graph: Graph) -> None:
    with day(graph, "b") as t:
        original = visit(t, finding="HIGH")
        one = reviewed(original)
        req = proposal(t.db, "observer")
        closed = change(t, req, original.current, "terminated")
        auth = grants.Authority()
        auth.permit_assignment(req)
        replay = reserve(t, original.panel, req, auth)
        assert replay.verdict == "hold" and replay.reviewers == 0
        assert original.choice().verdict == "hold"
        pin = confirm(t.db, "second", released=closed)
        successor = visit(
            t,
            "b",
            paths=("retry.py", "shared.py"),
            actor="second",
            base="a",
            prior=one.findings,
            count=1,
            pin=pin,
        )
        two = reviewed(successor)
        assert two.findings[0].by == digest("second")
        r = release_of(t, group_of(one, two))
        call = t.offer(r)
        change(t, proposal(t.db, "second"), pin, "terminated")
        assert decide(t, r, call).reviewers == 1


def renewed(v: Visit) -> Visit:
    t = v.day
    parent = t.db.check_current(t.context.leadership).record
    assert isinstance(parent, d.Scope)
    event = grants.grant_event(
        t.db, "lead", parent, generation=2, sequence=2, unit=t.db.project
    )
    new = t.db.append(event, expected_revision=1).version
    req = proposal(t.db, "observer")
    assert req.leadership.version == new
    assert t.db.check_current(v.current).status == "invalidated"
    rebound = change(t, req, v.current, "confirmed")
    update = replace(slots.next_event(req, rebound, "fresh"), operation="follow_up")
    v.authority.permit_assignment(update, slot=rebound)
    return replace(v, current=rebound, follow=update)


def _with_leadership(t: Day, req: assignment.Request) -> Day:
    leadership = req.leadership.version
    assert leadership
    request = replace(t.context.request, routes=req.routes)
    target = assignment.leadership_target(
        request.routes,
        request.claims,
        environment=request.environment,
        release_id=request.release_id,
    )
    assert isinstance(target, str)
    t.context.verifier.grants.add(
        (leadership, grants.LEAD, "lead", "verify", target, grants.LEAD_RUN)
    )
    return replace(
        t, context=replace(t.context, request=request, leadership=leadership)
    )


def _rebind_after_grant_withdrawal(v: Visit) -> tuple[Visit, d.VersionRef, Day]:
    t = v.day
    old_lead = t.context.leadership
    parent = t.db.check_current(old_lead).record
    assert isinstance(parent, d.Scope)
    t.db.invalidate(
        old_lead.ref,
        "revoked",
        expected_revision=old_lead.revision,
        event_id=digest("revoke-lead")[:32],
        sequence=2,
        provenance=grants.PERSON,
    )
    event = grants.grant_event(
        t.db, "lead", parent, generation=2, sequence=3, unit=t.db.project
    )
    new = t.db.append(event, expected_revision=2).version
    req = proposal(t.db, "observer")
    assert req.leadership.version == new
    rebound = change(t, req, v.current, "confirmed")
    update = replace(
        slots.next_event(req, rebound, "fresh-revoked"), operation="follow_up"
    )
    v.authority.permit_assignment(update, slot=rebound)
    return (
        replace(v, current=rebound, follow=update),
        old_lead,
        _with_leadership(t, req),
    )


@pytest.mark.parametrize(
    "case",
    [
        "clean",
        "withdrawn_reissued",
        "released_reconfirmed",
        "unresolved_reconfirmed",
    ],
)
def test_renewal_between_dispatch_and_answer(graph: Graph, case: str) -> None:
    if case == "clean":
        with day(graph) as t:
            v = visit(t, flows=())
            old_lead = t.context.leadership
            rv = renewed(v)
            db = t.db
            with (
                patch.object(db, "check_many", wraps=db.check_many) as snapshots,
                patch.object(db, "read_family", wraps=db.read_family) as families,
                patch.object(db, "append", wraps=db.append) as writes,
            ):
                rec = reviewed(rv)
            assert rec.target.assignment == v.current
            assert (snapshots.call_count, families.call_count, writes.call_count) == (
                1,
                0,
                0,
            )
            t2 = _with_leadership(t, rv.follow)
            plan = release_of(t2, group_of(rec))
            out_plain = decide(t2, plan)
            assert out_plain.verdict == "allow" and out_plain.proof is not None
            assert out_plain.proof.history == ()
            out_hist = decide(t2, replace(plan, history=(old_lead, v.current)))
            assert out_hist.verdict == "allow" and out_hist.proof is not None
            assert len(out_hist.proof.history) == 2
        return

    if case == "withdrawn_reissued":
        # R2-01: grant withdrawn and reissued in the same family must hold revoked in one snapshot.
        with day(graph) as t:
            v = visit(t, flows=())
            revoked_v, _, _ = _rebind_after_grant_withdrawal(v)
            db = t.db
            with (
                patch.object(db, "check_many", wraps=db.check_many) as snapshots,
                patch.object(db, "read_family", wraps=db.read_family) as families,
                patch.object(db, "append", wraps=db.append) as writes,
            ):
                out = revoked_v.choice()
            assert out.verdict == "hold" and out.reason == "revoked"
            assert (snapshots.call_count, families.call_count, writes.call_count) == (
                1,
                0,
                0,
            )
        return

    if case == "released_reconfirmed":
        # M-05: slot released then re-confirmed under a clean renewal must hold slot.
        with day(graph) as t:
            v = visit(t, flows=())
            closed = change(t, proposal(t.db, "observer"), v.current, "terminated")
            parent = t.db.check_current(t.context.leadership).record
            assert isinstance(parent, d.Scope)
            renew_ev = grants.grant_event(
                t.db, "lead", parent, generation=2, sequence=2, unit=t.db.project
            )
            t.db.append(renew_ev, expected_revision=1)
            rebound_closed = change(t, proposal(t.db, "observer"), closed, "terminated")
            reconfirmed = confirm(t.db, "observer", released=rebound_closed)
            assert reconfirmed.ref.key.scope_revision > v.current.ref.key.scope_revision
            req = proposal(t.db, "observer")
            update = replace(
                slots.next_event(req, reconfirmed, "m05-after-release"),
                operation="follow_up",
            )
            v.authority.permit_assignment(update, slot=reconfirmed)
            out = replace(v, current=reconfirmed, follow=update).choice()
            assert out.verdict == "hold" and out.reason == "slot"
        return

    # M-05: intervening unresolved slot after a confirmed dispatch under a clean renewal must hold slot.
    with day(graph) as t:
        v = visit(t, flows=())
        cur_view = t.db.check_current(v.current)
        assert (
            isinstance(cur_view.record, d.Observation)
            and cur_view.provenance is not None
            and cur_view.sequence is not None
        )
        unresolved_body = replace(
            cur_view.record,
            outcome=d.ObservationStatus.DEGRADED,
            coverage=d.Coverage(1, 0),
            gaps=("unknown_capability",),
            assignment=d.Assignment("reviewer", "unresolved", digest("observer")),
        )
        unresolved_ev = d.Event(
            v.current.ref,
            digest("m05-intervening-unresolved")[:32],
            cur_view.sequence + 1,
            cur_view.provenance,
            unresolved_body,
        )
        unresolved_pin = t.db.append(
            unresolved_ev, expected_revision=v.current.revision
        ).version
        parent = t.db.check_current(t.context.leadership).record
        assert isinstance(parent, d.Scope)
        renew_ev = grants.grant_event(
            t.db, "lead", parent, generation=2, sequence=2, unit=t.db.project
        )
        t.db.append(renew_ev, expected_revision=1)
        req2 = proposal(t.db, "observer")
        reconfirmed = change(t, req2, unresolved_pin, "confirmed")
        update = replace(
            slots.next_event(req2, reconfirmed, "m05-after-unresolved"),
            operation="follow_up",
        )
        v.authority.permit_assignment(update, slot=reconfirmed)
        out = replace(v, current=reconfirmed, follow=update).choice()
        assert out.verdict == "hold" and out.reason == "slot"


@pytest.mark.parametrize(
    "case",
    [
        "post_accept_revoked",
        "renewed_then_revoked",
        "forged_released_slot",
        "forged_other_reviewer",
        "clean_renewal_and_replacement",
    ],
)
def test_release_rechecks_historical_round_grants_and_slots(
    graph: Graph, case: str
) -> None:
    if case == "post_accept_revoked":
        # R2-01 after accept: grant withdrawn and reissued before release must hold revoked.
        with day(graph) as t:
            v = visit(t, flows=())
            rec = reviewed(v)
            old_lead = t.context.leadership
            parent = t.db.check_current(old_lead).record
            assert isinstance(parent, d.Scope)
            t.db.invalidate(
                old_lead.ref,
                "revoked",
                expected_revision=old_lead.revision,
                event_id=digest("revoke-post-accept")[:32],
                sequence=2,
                provenance=grants.PERSON,
            )
            reissued = grants.grant_event(
                t.db, "lead", parent, generation=2, sequence=3, unit=t.db.project
            )
            t.db.append(reissued, expected_revision=2)
            req2 = proposal(t.db, "observer")
            t2 = _with_leadership(t, req2)
            assert decide(t2, release_of(t2, group_of(rec))).reason == "revoked"
            # Control: a fresh round dispatched under the reissued grant ships.
            fresh = reviewed(
                visit(
                    t2,
                    group="fresh-after-revoke",
                    actor="other",
                    unit="two",
                    flows=(),
                )
            )
            assert decide(t2, release_of(t2, group_of(fresh))).verdict == "allow"
        return

    if case == "renewed_then_revoked":
        # Clean renewal accepted, then the renewed grant is later withdrawn and reissued.
        with day(graph) as t:
            v = visit(t, flows=())
            rv = renewed(v)
            rec = reviewed(rv)
            lead2 = rv.follow.leadership.version
            assert lead2 is not None
            parent = t.db.check_current(lead2).record
            assert isinstance(parent, d.Scope)
            t.db.invalidate(
                lead2.ref,
                "revoked",
                expected_revision=lead2.revision,
                event_id=digest("revoke-renewed-lead")[:32],
                sequence=3,
                provenance=grants.PERSON,
            )
            reissued = grants.grant_event(
                t.db, "lead", parent, generation=3, sequence=4, unit=t.db.project
            )
            t.db.append(reissued, expected_revision=3)
            req3 = proposal(t.db, "observer")
            t3 = _with_leadership(t, req3)
            assert decide(t3, release_of(t3, group_of(rec))).reason == "revoked"
        return

    if case == "forged_released_slot":
        # Forged Review pointing target.assignment to a released slot must hold slot.
        with day(graph) as t:
            v = visit(t, flows=())
            rec = reviewed(v)
            closed = change(t, proposal(t.db, "observer"), v.current, "terminated")
            forged = replace(rec, target=replace(rec.target, assignment=closed))
            assert decide(t, release_of(t, group_of(forged))).reason == "slot"
        return

    if case == "forged_other_reviewer":
        # Forged Review pointing target.assignment to another confirmed reviewer's slot must hold slot.
        with day(graph) as t:
            v = visit(t, flows=())
            rec = reviewed(v)
            closed = change(t, proposal(t.db, "observer"), v.current, "terminated")
            other_slot = confirm(t.db, "other", released=closed)
            forged = replace(rec, target=replace(rec.target, assignment=other_slot))
            assert decide(t, release_of(t, group_of(forged))).reason == "slot"
        return

    # Control: clean renewal accepted, then reviewer replaced after acceptance must still ship.
    with day(graph) as t:
        v1 = visit(t, finding="HIGH", flows=())
        rv1 = renewed(v1)
        r1 = reviewed(rv1)
        t2 = _with_leadership(t, rv1.follow)
        ended = change(t2, proposal(t2.db, "observer"), rv1.current, "terminated")
        other_slot = confirm(t2.db, "other", released=ended)
        r2 = reviewed(
            visit(
                t2,
                pin=other_slot,
                actor="other",
                prior=r1.findings,
                count=1,
                state="fixed",
                flows=(),
            )
        )
        assert decide(t2, release_of(t2, group_of(r1, r2))).verdict == "allow"


def test_three_groups_and_shared_workflow(graph: Graph) -> None:
    with day(graph, "c") as t:
        first = group_of(reviewed(visit(t)))
        second = group_of(
            reviewed(
                visit(t, "b", "second", ("retry.py", "shared.py"), base="a", unit="two")
            )
        )
        third = group_of(
            reviewed(visit(t, "c", "third", ("cli.py",), base="b", unit="three"))
        )
        release = release_of(t, first, second, third)
        assert decide(t, release).reviewers == 3
        missed = group_of(
            reviewed(
                visit(
                    t,
                    "b",
                    "fourth",
                    ("retry.py", "shared.py"),
                    flows=("export",),
                    base="a",
                    unit="four",
                )
            )
        )
        assert (
            decide(t, release_of(t, first, missed, third)).reason == "shared-workflow"
        )
        (previous,) = missed.reviews
        fresh = reviewed(
            visit(
                t,
                "c",
                "fourth",
                ("retry.py",),
                flows=("submit", "export"),
                base="b",
                unit="four",
                pin=previous.target.assignment,
                count=1,
            )
        )
        assert (
            decide(t, release_of(t, first, group_of(previous, fresh), third)).reviewers
            == 3
        )


def test_old_walk_survives_an_unrelated_change_and_tools_need_none(
    graph: Graph,
) -> None:
    with day(graph, "extra", "a") as t:
        first = group_of(reviewed(visit(t)))
        tools = group_of(
            reviewed(
                visit(t, "extra", "tools", ("unowned",), unit="two", flows=(), base="a")
            )
        )
        assert decide(t, release_of(t, first, tools)).reviewers == 2
    with day(graph) as t:
        group = group_of(reviewed(visit(t, flows=())))
        answer = decide(t, release_of(t, group))
        assert answer.verdict == "allow" and answer.walk == "no walk required"


def test_person_waiver_without_review_row(graph: Graph) -> None:
    with day(graph) as t:
        group = Group(
            digest("first"),
            (digest("one"),),
            graph.forms("a", ("retry.py",)),
            ("submit",),
        )
        waiver = Waiver(
            grants.PERSON, "Approved exception", grants.EXPIRES, group.group
        )
        r = replace(release_of(t, group), waivers=(waiver,))
        c = t.offer(r)
        assert all(k.stage != "reviewed" for k in c.request.required)
        out = decide(t, r, c)
        assert out.verdict == "allow" and out.reviewers == 0 and out.waived == (waiver,)
        for bad in (
            replace(waiver, reason=""),
            replace(waiver, source=slots.ORIGIN),
            replace(waiver, withdrawn=True),
            replace(waiver, expires=clock.utc_stamp(0)),
        ):
            assert decide(t, replace(r, waivers=(bad,)), c).verdict == "hold"
        assert decide(t, replace(r, walks=())).verdict == "hold"


@pytest.mark.parametrize(
    ("ship", "reason"),
    [
        ("extra", "uncovered-path"),
        ("mode", "stale"),
        ("amended", None),
        ("delete", "uncovered-path"),
        ("rename", "uncovered-path"),
    ],
)
def test_exact_git_forms(graph: Graph, ship: str, reason: str | None) -> None:
    with day(graph, ship) as t:
        group = group_of(reviewed(visit(t)))
        result = decide(t, release_of(t, group))
        assert result.reason == reason
        if ship in ("delete", "rename"):
            expected = tuple(path for _, path, _ in graph.changes("a", ship))
            again = reviewed(
                visit(t, ship, "removal", expected, unit="removed", base="a")
            )
            assert decide(t, release_of(t, group, group_of(again))).verdict == "allow"


@pytest.mark.parametrize("ship", ["gone", "restore", "merged"])
def test_a_reversion_or_side_branch_needs_a_later_look(graph: Graph, ship: str) -> None:
    with day(graph, ship) as t:
        first = group_of(reviewed(visit(t)))
        branch = ship == "merged"
        second = group_of(
            reviewed(
                visit(
                    t,
                    "side" if branch else "b",
                    "second",
                    ("cli.py",) if branch else ("retry.py", "shared.py"),
                    unit="two",
                    base="base" if branch else "a",
                )
            )
        )
        groups = [first, second]
        if ship == "gone":
            groups.append(
                group_of(
                    reviewed(
                        visit(t, "c", "third", ("cli.py",), unit="three", base="b")
                    )
                )
            )
        assert decide(t, release_of(t, *groups)).verdict == "hold"
        paths = tuple(p for _, p, _ in graph.changes("base", ship)) + (
            ("retry.py",) if ship == "gone" else ()
        )
        recheck = reviewed(visit(t, ship, "combination", paths, unit="combined"))
        assert decide(t, release_of(t, *groups, group_of(recheck))).verdict == "allow"


def test_regenerated_file_needs_the_required_lane(graph: Graph) -> None:
    with day(graph, "lock") as t:
        r = release_of(t, group_of(reviewed(visit(t))))
        (form,) = graph.forms("lock", ("deps.lock",))
        lane = next(iter(t.gate.required))
        assert decide(t, replace(r, generated=((form, lane),))).verdict == "allow"
        assert (
            decide(t, replace(r, generated=((form, digest("optional")),))).verdict
            == "hold"
        )


def test_eligibility_first_and_all_writers_again(graph: Graph) -> None:
    with day(graph) as t:
        v = visit(t)
        req = proposal(t.db, "observer")
        auth = grants.Authority()
        auth.permit_assignment(req)
        out = reserve(t, replace(v.panel, candidate=None, gate=None), req, auth)
        assert out.reason == "no-reviewer" and out.remedy
        for actor in ("former", "actor-4"):
            other = visit(t, pin=v.current, model_of=actor)
            assert other.wire.check().verdict == "allow"
            assert other.choice().reason == "writer-alias"
        lead = visit(t, pin=v.current, edited="lead", model_of="lead")
        assert lead.choice().reason == "writer-alias"


def test_current_slot_and_exact_dispatch(graph: Graph) -> None:
    with day(graph) as t:
        v = visit(t)
        x = v.wire
        changed = replace(x, request=replace(x.request, dispatch=digest("unsent")))
        assert changed.check().reason == "delivery-changed"
        assert replace(v, wire=changed).choice().reason == "delivery-changed"
        for field in ("writers", "paths"):
            miss = visit(t, pin=v.current, omit=field)
            assert miss.choice().verdict == "hold"
        assert visit(t, pin=v.current, actor="other").choice().verdict == "hold"


@pytest.mark.parametrize("severity", ["LOW", "MEDIUM", "HIGH", "CRITICAL"])
def test_signed_fix_and_ratings(graph: Graph, severity: str) -> None:
    with day(graph, "mode", "a") as t:
        original = reviewed(visit(t, finding=severity))
        (f,) = original.findings
        r = release_of(t, group_of(original))
        after = graph.forms("mode", ("retry.py",))
        fix = Fix(
            original.paths,
            after,
            f.origin,
            (digest("successor"),),
            grants.LEAD,
            digest("checked"),
        )
        signed = replace(r, fixes=(fix,), tests=(("main", "retry.py"),))
        answer = decide(t, signed)
        assert answer.verdict == (
            "hold" if severity in ("CRITICAL", "HIGH") else "allow"
        )
        if severity == "LOW":
            assert decide(t, replace(signed, tests=())).verdict == "allow"
        if severity == "MEDIUM":
            assert (
                decide(t, replace(signed, configuration=signed.tests)).verdict == "hold"
            )
        assert (
            decide(
                t, replace(signed, fixes=(replace(fix, authors=(grants.LEAD,)),))
            ).verdict
            == "hold"
        )


def test_findings_stay_with_the_unit(graph: Graph) -> None:
    with day(graph) as t:
        first = reviewed(visit(t, finding="HIGH"))
        (old,) = first.findings
        renamed = visit(t, group="renamed", count=2, prior=(old,), state="disputed")
        blocked = renamed.choice()
        assert blocked.reason == "third-high" and blocked.remove == (old.unit,)
        withdrawn = visit(
            t,
            group="renamed",
            pin=renamed.current,
            count=2,
            prior=(old,),
            state="declined",
        )
        closed = reviewed(withdrawn)
        assert decide(t, release_of(t, group_of(closed))).verdict == "allow"
        missing = replace(renamed, panel=replace(renamed.panel, prior=()))
        assert missing.choice().verdict == "hold"


def test_blocker_history_cannot_be_downgraded_or_erased(graph: Graph) -> None:
    with day(graph) as t:
        rs = reviewed(visit(t, finding="HIGH"))
        (f,) = rs.findings
        r = release_of(t, group_of(rs))
        assert decide(t, replace(r, findings=())).verdict == "hold"
        for status in ("fixed", "declined", "disputed"):
            changed = replace(
                f,
                ratings=("HIGH", "LOW"),
                status=status,
                by=grants.LEAD,
                owner=grants.LEAD,
                evidence=digest("rebuttal"),
            )
            assert decide(t, replace(r, findings=(changed,))).verdict == "hold"
        accepted = replace(f, person=grants.PERSON, decision=digest("decision"))
        assert decide(t, replace(r, findings=(accepted,))).verdict == "allow"


def test_required_review_row_is_not_optional(graph: Graph) -> None:
    with day(graph) as t:
        r = release_of(t, group_of(reviewed(visit(t))))
        c = t.offer(r)
        other = t.offer(replace(r, groups=()))
        assert other.check().verdict == "allow"
        assert decide(t, r, other).verdict == "hold"
        missing = replace(c, request=replace(c.request, promote=()))
        assert decide(t, r, missing).verdict == "hold"


@pytest.mark.parametrize(
    ("size", "writers", "findings", "groups", "old"),
    [
        (1, 1, 1, 1, 1),
        (1000, 1, 1, 1, 1),
        (1, 50, 1, 1, 1),
        (1, 1, 1000, 1, 1),
        (1, 1, 1, 10, 1),
        (1, 1, 1, 1, 1000),
    ],
)
def test_cost(
    graph: Graph, size: int, writers: int, findings: int, groups: int, old: int
) -> None:
    ship = "large" if size > 1 else "a"
    with day(graph, ship) as t:
        paths = tuple(p for _, p, _ in graph.changes("base", ship))
        prior = tuple(
            Finding(
                digest("one"),
                brief.Origin(
                    digest("first"),
                    "main",
                    1,
                    f"F-{i + 1}",
                    "review-1",
                    graph.trees["base"],
                ),
                digest("observer"),
                ("HIGH",),
                "open",
            )
            for i in range(findings)
        )
        v = visit(t, ship, paths=paths, writers=writers, prior=prior, count=1)
        recorder = v.wire.verifier
        assert isinstance(recorder, packets.Recorder)
        first = group_of(reviewed(v))
        all_groups = [first]
        for n in range(1, groups):
            all_groups.append(
                group_of(
                    reviewed(visit(t, ship, f"more-{n}", unit=f"added-{n}", writers=1))
                )
            )
        r = release_of(t, *all_groups)
        c = t.offer(r)
        challenges.add_prior(t.db, t.context.leadership, 0, old)
        db = t.db
        with (
            patch.object(brief, "check_brief", wraps=brief.check_brief) as packets_used,
            patch.object(claims, "check_claims", wraps=claims.check_claims) as check,
            patch.object(db, "check_many", wraps=db.check_many) as snapshots,
            patch.object(db, "read_family", wraps=db.read_family) as families,
            patch.object(db, "append", wraps=db.append) as writes,
            patch.object(c, "verify", wraps=c.verify) as verifier,
        ):
            result = decide(t, r, c)
        costs = (
            recorder.trial.counts["verify"],
            packets_used.call_count,
            check.call_count,
            verifier.call_count,
            snapshots.call_count,
            families.call_count,
            writes.call_count,
        )
        print(
            "paths writers previous groups unrelated",
            size,
            writers,
            findings,
            groups,
            old,
            "return verifier, release briefs claims verify snapshots families writes",
            costs,
        )
        assert result.reviewers == groups, result.reason
        assert costs == (1, 0, 1, 1, 2, 0, 0)


def execute(graph: Graph, project: str, step: Facts) -> Decision:
    match step["op"]:
        case "approve":
            with grants.scope_fixture(
                project, action="edit", targets=(plans.X,)
            ) as trial:
                plan = plans.prepared(plans.dispute(trial))
                check = challenges.check(plan.case, plan, plan.release())
                assert check.verdict != "report"
                return Decision(check.verdict, check.reason)
        case "race" | "reserve":
            pair = competing(project, step["requests"])
            result = pair[int(step.get("observe", 1))]
            return Decision(
                result.verdict,
                ("slot-race" if step["op"] == "race" else "simultaneous")
                if result.reason == "decision_conflict" and pair[0].launch
                else result.reason,
                int(result.launch),
            )
        case _:
            assert step["op"] == "release"
    options = {
        k: v
        for k, v in step.items()
        if k not in ("op", "ship", "walk", "required", "round", "context")
    }
    with day(graph, step.get("ship", "a"), step.get("walk"), project) as t:
        number = step.get("round", 1)
        if number > 1 and not options.get("finding"):
            initial = reviewed(visit(t, finding="HIGH"))
            visit_now = visit(
                t,
                "b",
                paths=("retry.py", "shared.py"),
                base="a",
                prior=initial.findings,
                count=1,
                pin=initial.target.assignment,
                context=step.get("context"),
            )
            group = group_of(initial, reviewed(visit_now))
        else:
            result = visit(t, count=number - 1, **options).choice()
            if not result.review:
                return result
            group = group_of(result.review)
        groups = [group]
        if "required" in step:
            groups.extend(
                Group(digest(n), (digest(n),), (), ())
                for n in step["required"]
                if digest(n) != group.group
            )
        return decide(t, release_of(t, *groups))


def batch(items: tuple[matrix.CaseInput, ...]) -> Iterator[matrix.Outcome]:
    with history() as data:
        for item in items:
            (step,) = item.payload["steps"]
            result = execute(data, item.payload["project"], step)
            yield matrix.Outcome(
                item.id,
                result.verdict,
                reason=result.reason,
                counts=(("reviewers", result.reviewers),),
            )


@pytest.fixture(scope="module")
def observed() -> dict[str, matrix.Outcome]:
    actual: dict[str, matrix.Outcome] = {}

    def run(items: tuple[matrix.CaseInput, ...]) -> Iterator[matrix.Outcome]:
        for output in batch(items):
            actual[output.id] = output
            yield output

    report = matrix.run_matrix({14: run})
    print(
        "owned",
        len(CASES),
        "failed",
        sorted(report.failed),
        "pending",
        sorted(k for k, n in report.pending if n == 14),
        "issues",
        report.issues,
    )
    assert not (
        report.issues or report.missing or report.unexpected or report.duplicate
    )
    assert {(k, 14) for k in CASES} <= report.executed
    assert {k for k, n in report.pending if n == 14} <= OTHER
    return actual


def test_package_recipe_ownership() -> None:
    raw = json.loads(files(matrix).joinpath("inputs", "4d-14.json").read_bytes())
    assert len(raw) == 14 and raw.keys() == CASES.keys()
    for key, steps in raw.items():
        assert tuple(steps) == CASES[key].payload_by_proposal[14]
        assert all(
            not {"id", "expected", "reason", "counts", "verdict"}.intersection(s)
            for s in steps
        )


@pytest.mark.parametrize("key", sorted(CASES))
def test_matrix_decision(key: str, observed: dict[str, matrix.Outcome]) -> None:
    assert observed[key] == CASES[key].expected[14]


def test_externally_issued_sweep_on_an_earlier_tree_holds(graph: Graph) -> None:
    with ExitStack() as stack, day(graph) as t:
        spec = sweeps.sample("07.g.resolved")
        spec["repositories"][0]["contains"].append("primary:base")
        trial = sweeps.Handoffs(stack)({**spec, "purpose": "release"})
        req, snapshot, issuer = sweeps._receipts(trial)  # pyright: ignore[reportPrivateUsage] -- same producer fixture as the claims tests
        out = leftovers.check_leftovers(
            trial.setup.store, req, snapshot, verifier=issuer, coverage_verifier=issuer
        )
        assert out.release_cleared and out.clean
        group = group_of(reviewed(visit(t, writers=1, unit="unit")))
        required = ((group.units[0], req.slot),)
        plan = replace(release_of(t, group), required_sweeps=required)
        assert decide(t, plan).reason == "leftovers"
        earlier = replace(plan, sweeps=((group.units[0], issuer.inventory, out),))
        assert decide(t, earlier).reason == "leftovers"


def test_invalid_witness_and_missing_current_scope_fail_closed(graph: Graph) -> None:
    with day(graph) as t:
        v = visit(t)
        r = release_of(t, group_of(reviewed(v)))
        call = t.offer(r)
        call.receiver.attestation = False
        assert decide(t, r, call).reason == "authority"
        call.receiver.attestation = True
        assert decide(t, r, call).verdict == "allow"
        assert decide(t, replace(r, dependencies=(v.current,)), call).verdict == "allow"
        change(t, proposal(t.db, "observer"), v.current, "terminated")
        assert decide(t, replace(r, dependencies=(v.current,)), call).verdict == "hold"
        assert decide(t, r, call).verdict == "allow"


def test_proof_under_a_writers_scope_is_not_a_lead_review(graph: Graph) -> None:
    with day(graph) as t:
        r = release_of(t, group_of(reviewed(visit(t))))
        original = grants.grant_event

        def wrong(db: d.DecisionStore, name: str, scope: d.Scope) -> d.Event:
            return original(
                db, name, replace(scope, role="writer", actor=digest("contributor"))
            )

        with patch.object(grants, "grant_event", wrong):
            call = t.offer(r)
        assert call.check().verdict == "allow"
        assert decide(t, r, call).reason == "authority"


def test_gate_and_review_must_actually_be_in_the_claim(graph: Graph) -> None:
    with day(graph) as t:
        v = visit(t)
        r = release_of(t, group_of(reviewed(v)))
        c = t.offer(r)
        wrong = issue_gate(t.project, graph.trees["base"], t.context.leadership)
        assert decide(t, replace(r, gate=wrong), c).reason == "stale"
        detour = t.offer(replace(r, gate=wrong))
        assert decide(t, r, detour).verdict == "hold"
        assert decide(t, replace(r, base=digest("off line")), c).verdict == "hold"
        assert decide(t, replace(r, groups=(r.groups[0],) * 2), c).verdict == "hold"
        changed = replace(v.panel, gate=wrong)
        assert replace(v, panel=changed).choice().reason == "stale"


def test_zero_launch_for_timeout_and_a_real_race_through_review(graph: Graph) -> None:
    with day(graph) as t:
        a, b = proposal(t.db, "observer"), proposal(t.db, "other")
        auth = grants.Authority()
        auth.permit_assignment(a)
        auth.permit_assignment(b)
        one = visit(t, pin=t.context.leadership)
        two = visit(t, actor="other", pin=t.context.leadership)
        winners: list[Decision] = []
        original = t.db.append

        def win(*args: Any, **kwargs: Any) -> d.Receipt:
            with patch.object(t.db, "append", original):
                winners.append(reserve(t, one.panel, a, auth))
            return original(*args, **kwargs)

        with patch.object(t.db, "append", win):
            lost = reserve(t, two.panel, b, auth)
        (winner,) = winners
        assert winner.reviewers == 1 and winner.assignment and winner.assignment.receipt
        assert lost.reason == "simultaneous" and lost.reviewers == 0
        change(t, a, winner.assignment.receipt.version, "timeout")
        assert reserve(t, one.panel, a, auth).reason == "launch-unknown"


def test_a_path_waiver_is_bound_to_the_actual_last_form(graph: Graph) -> None:
    with day(graph, "mode") as t:
        g = group_of(reviewed(visit(t)))
        waiver = Waiver(
            grants.PERSON,
            "Approved exception",
            grants.EXPIRES,
            paths=graph.forms("mode", ("retry.py",)),
        )
        r = replace(release_of(t, g), waivers=(waiver,))
        assert decide(t, r).waived == (waiver,)
        assert (
            decide(t, replace(r, waivers=(replace(waiver, paths=g.paths),))).reason
            == "stale"
        )


def test_nonblocking_followup_needs_an_owner(graph: Graph) -> None:
    with day(graph) as t:
        record = reviewed(visit(t, finding="MEDIUM"))
        r = release_of(t, group_of(record))
        assert decide(t, r).reason == "follow-up"
        assigned = replace(record.findings[0], owner=digest("successor"))
        assert decide(t, replace(r, findings=(assigned,))).verdict == "allow"


def test_a_successor_can_withdraw_another_reviewers_high(graph: Graph) -> None:
    with day(graph) as t:
        first = reviewed(visit(t, finding="HIGH"))
        released = change(
            t, proposal(t.db, "observer"), first.target.assignment, "terminated"
        )
        second = confirm(t.db, "other", released=released)
        r = reviewed(
            visit(
                t,
                pin=second,
                actor="other",
                prior=first.findings,
                count=1,
                state="declined",
            )
        )
        assert r.findings[0].by == digest("other")
        assert decide(t, release_of(t, group_of(first, r))).verdict == "allow"


def test_require_exact_coverage_for_each_group(graph: Graph) -> None:
    with day(graph, "b") as t:
        a = group_of(reviewed(visit(t)))
        b = group_of(
            reviewed(
                visit(t, "b", "second", ("retry.py", "shared.py"), unit="two", base="a")
            )
        )
        bad = replace(a, paths=(*a.paths, *b.paths))
        assert decide(t, release_of(t, b, bad)).reason == "coverage"
        assert decide(t, release_of(t, b, a)).verdict == "allow"


def next_writer(s: grants.Setup, unit: str) -> grants.Setup:
    """Issue a second writer in the same store as the first writer and lead."""
    assert s.follow
    claims_for_unit = replace(
        s.claims,
        unit=unit,
        resources=tuple(replace(r, unit=unit) for r in s.claims.resources),
    )
    actor = digest("actor-2")
    req = replace(
        s.follow,
        operation="launch",
        unit=unit,
        destination=actor,
        claims=claims_for_unit,
        expected_revision=0,
        sequence=1,
        event_id=digest(unit)[:32],
    )
    slot = occupy(s.store, req)
    lead = replace(s.approved, parent=None, actor=grants.LEAD, role="lead")
    original = s.store.append(
        grants.grant_event(s.store, "another instruction", lead, unit=unit),
        expected_revision=0,
    ).version
    change = grants.read(s.store, original, lead, grants.LEAD_RUN, boundary="changed")
    assert change.verdict == "allow", change.unmet
    role = replace(s.approved, parent=original, actor=actor)
    grant = grants.grant_event(
        s.store,
        "another grant",
        role,
        unit=unit,
        origin=replace(
            grants.PERSON,
            source="delegation",
            actor=grants.LEAD,
            role="lead",
            run=s.run,
        ),
    )
    parent = s.store.append(grant, expected_revision=0).version
    result = grants.read(s.store, parent, role, s.run)
    assert result.verdict == "allow", result.unmet
    target = assignment.leadership_target(
        s.routes,
        claims_for_unit,
        environment=grants.ENVIRONMENT,
        release_id=grants.RELEASE,
    )
    assert isinstance(target, str)
    s.verifier.grants.add(
        (s.leadership, grants.LEAD, "lead", "verify", target, grants.LEAD_RUN)
    )
    return replace(
        s,
        original=change,
        approved=role,
        slot=slot,
        result=result,
        claims=claims_for_unit,
    )


def issue_sweep(
    trial: sweeps.Trial, tree: str, expires: int
) -> tuple[str, leftovers.Inventory, leftovers.LeftoversResult]:
    query, snapshot, issuer = sweeps._receipts(trial)  # pyright: ignore[reportPrivateUsage] -- reuse the real 3D issuer
    unit = trial.setup.claims.unit
    request = replace(query, artifact=digest("artifact" + unit))
    inventory = replace(
        issuer.inventory,
        request=request,
        tree=tree,
        expires=clock.utc_stamp(expires * 10**9),
    )
    issuer.inventory = inventory
    result = leftovers.check_leftovers(
        trial.setup.store, request, snapshot, verifier=issuer, coverage_verifier=issuer
    )
    assert result.release_cleared and result.verdict == "allow", result.reason
    return unit, inventory, result


@contextmanager
def shipping(
    graph: Graph, *, expire: str = "", two: bool = False, clean_tree: str | None = None
) -> Generator[tuple[Day, Release]]:
    with ExitStack() as stack:
        # The keep recipe supplies the short deadline. All instants are relative
        # to the synthetic clock used by the upstream issuers.
        kept = sweeps.sample("07.g.valid-keep")
        low = sweeps.sample("07.g.authorized-assignment")
        old = kept["keep"]["expires"] + 3
        cutoff = gates.USE_S + 1
        future = cutoff + 10
        kept["keep"]["expires"] = (
            kept["keep"]["expires"]
            if expire == "all"
            else cutoff
            if expire == "keep"
            else future
        )
        low["follow_up"]["expires"] = (
            old if expire == "all" else cutoff if expire == "assignment" else future + 1
        )
        if expire == "all":
            low.pop("finding")
            low.update(dead_references=["old"])
            low["follow_up"]["item"] = "old"
        spec = {**kept, **low, "purpose": "release", "repositories": [sweeps.PUBLISHED]}
        # The pinned OM-R finding and 3D inventory must name the same real tree.
        tree = graph.trees[clean_tree or "a"]
        if clean_tree:
            spec = {"purpose": "release", "repositories": [sweeps.PUBLISHED]}

        def fixture_digest(value: str) -> str:
            return tree if value == "tree" else digest(value)

        with patch.object(sweeps, "digest", fixture_digest):
            trial = sweeps.Handoffs(stack)(spec)
        setup = trial.setup
        end = (
            old if expire == "all" else cutoff if expire == "inventory" else future + 2
        )
        active = issue_sweep(trial, tree, end)
        rows = [active]
        if two:
            writer = next_writer(setup, digest("unit-2"))
            repository = {
                **sweeps.PUBLISHED,
                "owners": {"a2": {"relation": "writer", "actor": "actor-2"}},
            }
            second = sweeps.Handoffs(stack, projects={"acme": writer})(
                {"purpose": "release", "repositories": [repository]}
            )
            rows.insert(0, issue_sweep(second, tree, end))
        setup.clock.set(cutoff * 10**9)
        t = release_day(graph, "acme", "a", setup.store, setup.leadership, None)
        group = group_of(
            reviewed(
                visit(
                    t, flows=(), writers=3 if two else 1, unit="unit", edited="writer"
                )
            )
        )
        plan = release_of(t, group)
        yield (
            t,
            replace(
                plan,
                required_sweeps=tuple((u, i.request.slot) for u, i, _ in rows),
                sweeps=tuple(rows),
            ),
        )


def test_sweep_without_pair_cannot_clear_a_release(graph: Graph) -> None:
    with shipping(graph, expire="all") as (t, plan):
        ((_, inv, result),) = plan.sweeps
        assert not result.clean
        (keep,) = result.keeps
        (assigned,) = result.assignments
        assert keep.expires
        now = t.context.clock.now_ns()
        assert all(
            clock.parse_utc_stamp(bound) < now
            for bound in (keep.expires, assigned.expires, inv.expires)
        )
        missing = t.offer(replace(plan, sweeps=()))
        assert missing.check().verdict == "allow"
        out = decide(t, plan, missing)
        print("expired sweep absent from batch", out.verdict, out.reason)
        assert out.verdict == "hold" and out.reason == "authority"


@pytest.mark.parametrize("expire", ["all", "inventory", "assignment", "keep"])
def test_sweep_expiry_at_final_read(graph: Graph, expire: str) -> None:
    with shipping(graph, expire=expire) as (t, plan):
        c = t.offer(plan)
        # Present a still-live sweep and advance precisely to its boundary
        # during verification, before 4A reads the store.
        if expire != "all":
            cutoff = c.receiver.after_resolution_ns
            c.receiver.after_resolution_ns = cutoff - 1
            c.receiver.timer.set(cutoff - 1)
            assert decide(t, plan, c).verdict == "allow"
            c.receiver.after_resolution_ns = cutoff
        out = decide(t, plan, c)
        print("sweep", expire, out.verdict, out.reason, out.remedy)
        assert out.verdict == "hold" and out.reason == "expired" and out.remedy


def test_sweep_reports_the_accepted_low_and_keep(graph: Graph) -> None:
    with shipping(graph) as (t, plan):
        ((unit, inv, result),) = plan.sweeps
        assert result.release_cleared and not result.clean
        (finding,) = inv.decisions
        claim = t.db.check_current(finding.pin).record
        assert (
            isinstance(claim, d.Claim)
            and claim.finding
            and claim.finding.severity == "LOW"
        )
        (item,) = result.outstanding
        (owner,) = result.assignments
        (keep,) = result.keeps
        assert (
            item.item == owner.item and owner.owner and owner.expires and keep.expires
        )
        c = t.offer(plan)
        upstream = c.check()
        assert upstream.verdict == "allow", upstream.reason
        with patch.object(c, "verify", wraps=c.verify) as verified:
            out = decide(t, plan, c)
        assert (
            out.verdict == "allow" and out.reviewers == 1 and verified.call_count == 1
        )
        assert out.outstanding == ((unit, item, owner),)
        assert out.keeps == ((unit, keep),)
        assert "keep" in result.exceptions
        assert out.exceptions == frozenset((unit, x) for x in result.exceptions)


def test_sweep_sentence_one_review_and_two_units(graph: Graph) -> None:
    with shipping(graph, two=True) as (t, plan):
        c = t.offer(plan)
        upstream = c.check()
        assert upstream.verdict == "allow", upstream.reason
        out = decide(t, plan, c)
        assert out.verdict == "allow" and out.reviewers == 1
        assert out.proof and out.proof.statement == upstream.statement
        print("release sentence", out.proof.statement)
        assert upstream.statement and upstream.statement.lower().count("reviewed") == 1

        def date(stamp: str) -> str:
            return datetime.fromtimestamp(
                clock.parse_utc_stamp(stamp) // 10**9, UTC
            ).strftime("%Y-%m-%d at %H:%M:%S UTC")

        _, _, active = plan.sweeps[-1]
        (owner,) = active.assignments
        (keep,) = active.keeps
        assert keep.expires
        sentence = (
            f"1 known item stays open until {date(owner.expires)} "
            f"and 1 process keeps running until {date(keep.expires)}."
        )
        assert upstream.statement.endswith(
            f"Reviewed. At artifact 1, nothing left over. At artifact 2, {sentence}"
        )


def test_sweep_cannot_substitute_for_another_or_for_review(graph: Graph) -> None:
    with shipping(graph, two=True) as (t, plan):
        first, last = plan.sweeps
        relabeled = replace(
            plan,
            required_sweeps=(
                (last[0], first[1].request.slot),
                (first[0], last[1].request.slot),
            ),
            sweeps=((last[0], first[1], first[2]), (first[0], last[1], last[2])),
        )
        c = t.offer(plan)
        assert decide(t, relabeled, c).reason == "leftovers"
        duplicate = replace(
            plan, required_sweeps=plan.required_sweeps + plan.required_sweeps
        )
        assert decide(t, duplicate, c).reason == "leftovers"
        # Keeping the right slot and result cannot authorize a different
        # inventory than the one the receiver authenticated.
        unit, inv, result = first
        different = replace(inv, expires=last[2].assignments[0].expires)
        assert different != inv
        substituted = replace(plan, sweeps=((unit, different, result), last))
        assert decide(t, substituted, c).reason == "authority"
        for wrong in (
            replace(plan, sweeps=(last,)),
            replace(plan, sweeps=(first, first)),
            replace(plan, groups=()),
        ):
            assert decide(t, plan, t.offer(wrong)).verdict == "hold"
        for key in c.request.required[-2:]:
            bad = replace(
                c,
                request=replace(
                    c.request, promote=tuple(k for k in c.request.promote if k != key)
                ),
            )
            assert decide(t, plan, bad).verdict == "hold"


def test_round_refuted_requires_a_finding_and_records_the_verdict(graph: Graph) -> None:
    with day(graph) as t:
        v = visit(t, finding="HIGH", assessment="REFUTED")
        assert v.wire.check().verdict == "allow"
        first = reviewed(v)
        assert first.verdict == "REFUTED" and first.findings
        assert decide(t, release_of(t, group_of(first))).reason == "open-blocker"
        assert (
            visit(t, pin=v.current, assessment="REFUTED").choice().reason == "findings"
        )
        third = visit(
            t, pin=v.current, count=2, finding="HIGH", assessment="REFUTED"
        ).choice()
        assert third.remove and third.review and third.reason == "third-high"
        assert third.review.verdict == "REFUTED"


def test_round_medium_refutation_with_owner_ships(graph: Graph) -> None:
    with day(graph) as t:
        record = reviewed(visit(t, finding="MEDIUM", assessment="REFUTED"))
        plan = release_of(t, group_of(record))
        assert decide(t, plan).reason == "follow-up"
        carried = replace(record.findings[0], owner=digest("owner"))
        assert decide(t, replace(plan, findings=(carried,))).verdict == "allow"


def test_round_unproven_waits_for_a_later_answer_or_waiver(graph: Graph) -> None:
    with day(graph) as t:
        v = visit(t, assessment="UNPROVEN")
        first = reviewed(v)
        assert first.verdict == "UNPROVEN" and dict(first.counts)[first.units[0]] == 1
        g = group_of(first)
        plan = release_of(t, g)
        assert decide(t, plan).reason == "unproven"
        second = reviewed(visit(t, pin=v.current, count=1))
        assert decide(t, release_of(t, group_of(first, second))).verdict == "allow"
        waiver = Waiver(grants.PERSON, "Approved exception", grants.EXPIRES, g.group)
        waived = replace(plan, groups=(replace(g, reviews=()),), waivers=(waiver,))
        assert decide(t, waived).verdict == "allow"


def prior_writer(v: Visit, *, revoked: bool = False) -> watch.Actor:
    db = v.day.db
    author = v.panel.authors[0]
    unit = v.panel.writers[0].unit
    grant = replace(
        v.day.context.request.approved,
        actor=author.identity.actor,
        role="writer",
        allowed=("edit",),
    )
    event = grants.grant_event(db, "earlier-writer", grant, unit=unit)
    old = db.append(event, expected_revision=0).version
    assert db.check_current(old).record == grant
    past = replace(author, scope=digest(canonical(asdict(old))))
    if revoked:
        grants.withdraw(db, old)
    else:
        latest = grants.grant_event(
            db, "earlier-writer", grant, unit=unit, generation=2, sequence=2
        )
        db.append(latest, expected_revision=1)
    assert db.check_current(old).invalidation == (
        "revoked" if revoked else "superseded"
    )
    return past


@pytest.mark.parametrize("revoked", [False, True])
def test_round_earlier_writers_survive_renewal_and_revocation(
    graph: Graph, revoked: bool
) -> None:
    with day(graph) as t:
        v = visit(t)
        past = prior_writer(v, revoked=revoked)
        others = v.panel.authors[1:]
        p = replace(v.panel, authors=(past, *others))
        assert reserve(t, p, v.follow, v.authority).verdict == "allow"
        assert replace(v, panel=p).choice().verdict == "allow"
        hidden = replace(p, authors=(past, *others), writers=p.writers[1:])
        assert reserve(t, hidden, v.follow, v.authority).verdict == "hold"
        assert replace(v, panel=hidden).choice().verdict == "hold"


def test_round_empty_group_cannot_reserve(graph: Graph) -> None:
    with day(graph) as t:
        v = renewed(visit(t))
        past = tuple(
            replace(a, scope=digest(canonical(asdict(t.context.leadership))))
            for a in v.panel.authors
        )
        empty = replace(v.panel, authors=past, writers=(), units=())
        assert reserve(t, empty, v.follow, v.authority).verdict == "hold"


def test_round_same_grant_reassignment_is_not_a_renewal(graph: Graph) -> None:
    with day(graph) as t:
        v = visit(t)
        closed = change(t, proposal(t.db, "observer"), v.current, "terminated")
        pin = confirm(t.db, "observer", released=closed)
        assert pin.ref.key.scope_revision == v.current.ref.key.scope_revision
        assert pin.revision > v.current.revision
        next_visit = visit(t, pin=pin)
        assert next_visit.choice().verdict == "allow"
        replay = replace(next_visit, wire=v.wire)
        assert replay.choice().reason == "slot"


@pytest.mark.parametrize("state", ["declined", "fixed"])
def test_round_successor_retains_closure_or_reopens(graph: Graph, state: str) -> None:
    with day(graph) as t:
        first = reviewed(visit(t, finding="HIGH"))
        old = first.target.assignment
        closed = reviewed(visit(t, pin=old, count=1, prior=first.findings, state=state))
        assert decide(t, release_of(t, group_of(first, closed))).verdict == "allow"
        ended = change(t, proposal(t.db, "observer"), old, "terminated")
        pin = confirm(t.db, "other", released=ended)

        def successor(answer: str) -> Visit:
            return visit(
                t, pin=pin, actor="other", prior=closed.findings, count=2, state=answer
            )

        check = reviewed(successor(state))
        assert check.findings == closed.findings
        assert (
            decide(t, release_of(t, group_of(first, closed, check))).verdict == "allow"
        )
        reopen = successor("open").choice()
        assert reopen.reason == "third-high" and reopen.review
        assert reopen.review.findings[0].by == digest("other")
        assert reopen.review.findings[0].evidence == reopen.review.answer


def test_round_two_targets_share_the_group_answer(graph: Graph) -> None:
    with day(graph, both=True) as t:
        plan = release_of(t, group_of(reviewed(visit(t))))
        call = t.offer(plan)
        assert call.check().verdict == "allow"
        reviews = [k for k in call.request.required if k.stage == "reviewed"]
        assert len({k.target for k in reviews}) == 2
        out = decide(t, plan, call)
        assert out.verdict == "allow" and out.reviewers == 1


@pytest.mark.parametrize("clean_tree", [None, "a", "base"])
def test_round_waived_group_sweeps_the_shipping_tree(
    graph: Graph, clean_tree: str | None
) -> None:
    with shipping(graph, clean_tree=clean_tree) as (t, plan):
        (g,) = plan.groups
        waiver = Waiver(grants.PERSON, "Approved exception", grants.EXPIRES, g.group)
        waived = replace(plan, groups=(replace(g, reviews=()),), waivers=(waiver,))
        out = decide(t, waived)
        assert plan.sweeps[0][2].clean == bool(clean_tree)
        if clean_tree == "base":
            assert out.reason == "leftovers"
            return
        assert out.verdict == "allow" and out.reviewers == 0 and out.waived == (waiver,)
        if not clean_tree:
            assert out.outstanding and out.keeps
        assert (
            decide(t, waived, t.offer(replace(waived, sweeps=()))).reason == "authority"
        )


def test_round_omitted_earlier_author_has_reviewers_model(graph: Graph) -> None:
    with day(graph) as t:
        v = renewed(visit(t, model_of="former"))
        p = v.panel
        first, *others = p.authors
        assert (
            p.candidate and first.identity.model == p.candidate.execution.identity.model
        )
        prior = prior_writer(v)
        hidden = replace(p, authors=(prior, *others), writers=p.writers[1:])
        assert reserve(t, hidden, v.follow, v.authority).verdict == "hold"
        full = replace(p, authors=(prior, *others))
        assert replace(v, panel=full).choice().reason == "writer-alias"


def after_departure(
    v: Visit,
    *,
    handover: bool,
    remaining: str = "remaining",
    third_paths: tuple[str, ...] = ("leaving.py",),
    recheck: bool = True,
) -> Group:
    first = reviewed(v)
    t = v.day
    one, leaving = first.units
    actor, pin = "observer", v.current
    if handover:
        ended = change(t, proposal(t.db, actor), pin, "terminated")
        actor = "next"
        pin = confirm(t.db, actor, released=ended)

    def check(name: str, base: str, count: int, prior: tuple[Finding, ...]) -> Visit:
        if prior:
            paths = (
                ("retry.py", "retry.py", "leaving.py") if count == 1 else third_paths
            )
        else:
            paths = ("leaving.py",) if recheck else ("retry.py",)
        return visit(
            t,
            name,
            paths=paths,
            writers=3 if prior else 2,
            count=count,
            prior=prior,
            state="disputed" if count == 1 else "open",
            pin=pin,
            base=base,
            actor=actor,
            flows=first.flows,
        )

    second = reviewed(check("pair-2", "pair", 1, first.findings))
    out = check("pair-3", "pair-2", 2, second.findings).choice()
    assert out.reason == "third-high" and out.remove == (leaving,) and out.review
    base = "pair-2" if remaining == "pair-3" else "pair-3"
    rest = reviewed(check(remaining, base, 3, ()))
    assert rest.units == (one,)
    return replace(
        group_of(first, second, out.review, rest),
        paths=t.graph.forms(remaining, ("retry.py", "leaving.py")),
    )


def test_round_unit_leaves_and_remaining_unit_ships(graph: Graph) -> None:
    with day(graph, "remaining") as t:
        v = visit(
            t,
            "pair",
            paths=("retry.py", "retry.py", "leaving.py"),
            writers=3,
            finding="HIGH",
            finding_unit=1,
        )
        group = after_departure(v, handover=False)
        first, _, third, rest = group.reviews
        moved = visit(t, "remaining", "moved", unit="one-2", writers=1, count=3)
        missing = group_of(reviewed(moved))
        assert decide(t, release_of(t, group, missing)).reason == "findings"
        returned = group_of(
            reviewed(
                visit(
                    t,
                    "remaining",
                    "moved",
                    unit="one-2",
                    writers=1,
                    count=3,
                    pin=moved.current,
                    prior=third.findings,
                )
            )
        )
        assert decide(t, release_of(t, returned, group)).verdict == "allow"
        plan = release_of(t, group)
        result = decide(t, plan)
        assert result.verdict == "allow", result.reason
        assert (
            decide(t, replace(plan, groups=(replace(group, units=first.units),))).reason
            == "missing-unit"
        )
        assert (
            decide(t, release_of(t, replace(group, reviews=(rest,)))).reason
            == "coverage"
        )


def test_round_closure_cannot_borrow_a_different_groups_answer(graph: Graph) -> None:
    with day(graph) as t:
        original = reviewed(visit(t, finding="HIGH", writers=1))
        foreign = reviewed(
            visit(t, group="other", actor="other", unit="two", writers=1)
        )
        substituted = replace(
            original.findings[0],
            status="declined",
            by=foreign.reviewer,
            evidence=foreign.answer,
        )
        current = reviewed(
            visit(
                t,
                pin=original.target.assignment,
                writers=1,
                count=1,
                prior=(substituted,),
                state="declined",
            )
        )
        result = decide(
            t, release_of(t, group_of(original, current), group_of(foreign))
        )
        assert result.reason == "open-blocker"


def sign(graph: Graph, record: Review, before: str, after: str, path: str) -> Fix:
    return Fix(
        graph.forms(before, (path,)),
        graph.forms(after, (path,)),
        record.findings[0].origin,
        (digest("successor"),),
        grants.LEAD,
        digest("checked"),
    )


@pytest.mark.parametrize("ship", ["signed", "wrong-fix", "signed-twice"])
def test_round_signed_step_after_later_group(graph: Graph, ship: str) -> None:
    with day(graph, ship) as t:
        first = group_of(reviewed(visit(t)))
        second = reviewed(
            visit(
                t,
                "b",
                "second",
                ("retry.py", "shared.py"),
                unit="two",
                base="a",
                finding="LOW",
            )
        )
        later, before = ("around", "put-back") if ship == "wrong-fix" else ("c", "c")
        third = group_of(
            reviewed(visit(t, later, "third", ("cli.py",), unit="three", base="b"))
        )
        plan = release_of(t, first, group_of(second), third)
        fix = sign(graph, second, before, ship, "shared.py")
        if ship == "signed-twice":
            fixes = (
                sign(graph, second, "c", "signed", "shared.py"),
                sign(graph, second, "signed", ship, "shared.py"),
            )
        else:
            fixes = (fix,)
        result = decide(t, replace(plan, fixes=fixes))
        print("signed step", ship, result.verdict, result.reason)
        if ship == "wrong-fix":
            assert (
                graph.forms(later, ("shared.py",))
                != fix.before
                == graph.forms("b", ("shared.py",))
            )
            assert result.reason == "stale"
        else:
            assert result.verdict == "allow", result.reason


def test_round_new_signed_test_starts_absent(graph: Graph) -> None:
    with day(graph, "tested", "a") as t:
        record = reviewed(visit(t, finding="MEDIUM"))
        fix = sign(graph, record, "a", "tested", "test_retry.py")
        plan = replace(
            release_of(t, group_of(record)),
            fixes=(fix,),
            tests=(("main", "test_retry.py"),),
        )
        result = decide(t, plan)
        assert result.verdict == "allow", result.reason
        assert decide(t, replace(plan, tests=())).reason == "open-blocker"


def test_round_life_of_a_group(graph: Graph) -> None:
    with day(graph, "complete", both=True) as t:
        v = renewed(
            visit(
                t,
                "pair",
                paths=("retry.py", "retry.py", "leaving.py"),
                flows=(),
                writers=3,
                finding="HIGH",
                finding_unit=1,
                assessment="REFUTED",
            )
        )
        original = after_departure(v, handover=True)
        leadership = v.follow.leadership.version
        assert leadership and original.reviews[0].target.assignment != v.current
        request = replace(t.context.request, routes=v.follow.routes)
        target = assignment.leadership_target(
            request.routes,
            request.claims,
            environment=request.environment,
            release_id=request.release_id,
        )
        assert isinstance(target, str)
        t.context.verifier.grants.add(
            (leadership, grants.LEAD, "lead", "verify", target, grants.LEAD_RUN)
        )
        t = replace(
            t, context=replace(t.context, request=request, leadership=leadership)
        )
        later = reviewed(
            visit(
                t,
                "later",
                "later",
                ("cli.py",),
                unit="another",
                writers=1,
                flows=(),
                base="remaining",
                finding="LOW",
            )
        )
        fix = sign(graph, later, "later", "complete", "test_cli.py")
        plan = replace(
            release_of(t, original, group_of(later)),
            fixes=(fix,),
            tests=(("main", "test_cli.py"),),
        )
        call = t.offer(plan)
        assert len({k.target for k in call.request.required}) == 2
        result = decide(t, plan, call)
        print("whole group", result.verdict, result.reason, result.reviewers)
        assert result.verdict == "allow" and result.reviewers == 2


def departure(t: Day, *, shared: bool, recheck: bool) -> Group:
    v = visit(
        t,
        "pair",
        paths=("retry.py", "retry.py", "leaving.py"),
        writers=3,
        finding="HIGH",
        finding_unit=1,
    )
    return after_departure(
        v,
        handover=False,
        remaining=t.ship,
        third_paths=("leaving.py",)
        if shared
        else ("retry.py", "retry.py", "leaving.py"),
        recheck=recheck,
    )


@pytest.mark.parametrize(
    ("ship", "shared", "recheck", "verdict"),
    [
        ("pair-3", False, False, "hold"),
        ("remaining", False, True, "allow"),
        ("pair-3", True, False, "hold"),
        ("portion", True, True, "allow"),
        ("pair-3", True, True, "allow"),
    ],
)
def test_departure_requires_a_fresh_judgment(
    graph: Graph, ship: str, shared: bool, recheck: bool, verdict: str
) -> None:
    with day(graph, ship) as t:
        group = departure(t, shared=shared, recheck=recheck)
        last = group.reviews[-2]
        form = graph.form("pair-3", "leaving.py")
        assert set(dict(last.contributions)[form]) == (
            set(last.units) if shared else {last.units[1]}
        )
        out = decide(t, release_of(t, group))
        print("departure", ship, shared, recheck, out.verdict, out.reason)
        assert out.verdict == verdict
        if verdict == "hold":
            assert out.reason == "stale"


def test_departure_cannot_hide_unchecked_removal_in_an_empty_delta(
    graph: Graph,
) -> None:
    with day(graph, "remaining") as t:
        group = departure(t, shared=True, recheck=False)
        # An addition removed before shipping disappears from the base diff.
        narrowed = replace(group, paths=graph.forms(t.ship, ("retry.py",)))
        assert decide(t, release_of(t, narrowed)).reason == "stale"


def test_departure_moved_unit_must_judge_the_carried_work(graph: Graph) -> None:
    with day(graph, "pair-3") as t:
        group = departure(t, shared=True, recheck=False)
        pin = confirm(t.db, "other", "moved")

        def move(path: str) -> Decision:
            record = reviewed(
                visit(
                    t,
                    t.ship,
                    "moved",
                    (path,),
                    pin=pin,
                    actor="other",
                    unit="one-2",
                    writers=1,
                    base="pair-2",
                    prior=group.reviews[-2].findings,
                    state="declined",
                    count=3,
                )
            )
            return decide(t, release_of(t, group_of(record), group))

        assert move("leaving.py").verdict == "allow"
        assert move("retry.py").reason == "stale"


@pytest.mark.parametrize("state", ["open", "disputed", "fixed", "declined", "partial"])
def test_person_resolution_survives_rewording(graph: Graph, state: str) -> None:
    with day(graph) as t:
        first = reviewed(visit(t, finding="HIGH"))
        settled = replace(
            first.findings[0], person=grants.PERSON, decision=digest("resolution")
        )
        plan = replace(release_of(t, group_of(first)), findings=(settled,))
        assert decide(t, plan).verdict == "allow"
        v = visit(
            t, pin=first.target.assignment, count=2, prior=(settled,), state=state
        )
        assert v.wire.check().verdict == "allow"
        result = v.choice()
        print("personal resolution", state, result.verdict, result.reason)
        assert (
            result.review and not result.remove and result.review.findings == (settled,)
        )
        assert (
            decide(t, release_of(t, group_of(first, result.review))).verdict == "allow"
        )


def test_person_resolution_leaves_new_findings_open(graph: Graph) -> None:
    with day(graph) as t:
        first = reviewed(visit(t, finding="HIGH"))
        settled = replace(
            first.findings[0], person=grants.PERSON, decision=digest("resolution")
        )
        result = visit(
            t,
            pin=first.target.assignment,
            count=2,
            prior=(settled,),
            state="disputed",
            finding="HIGH",
            assessment="REFUTED",
        ).choice()
        assert result.reason == "third-high" and result.review
        original, new = result.review.findings
        assert (
            original == settled and new.origin != original.origin and new.person is None
        )


def test_person_resolution_needs_a_new_finding_for_refutation(graph: Graph) -> None:
    with day(graph) as t:
        first = reviewed(visit(t, finding="HIGH"))
        settled = replace(
            first.findings[0], person=grants.PERSON, decision=digest("resolution")
        )
        changed = visit(
            t,
            pin=first.target.assignment,
            count=1,
            prior=(settled,),
            state="disputed",
            assessment="REFUTED",
        )
        assert changed.wire.check().verdict == "allow"
        assert changed.choice().reason == "findings"


def test_person_resolution_only_a_person_can_withdraw(graph: Graph) -> None:
    with day(graph) as t:
        first = reviewed(visit(t, finding="HIGH"))
        settled = replace(
            first.findings[0], person=grants.PERSON, decision=digest("resolution")
        )
        protected = reviewed(
            visit(
                t,
                pin=first.target.assignment,
                count=1,
                prior=(settled,),
                state="disputed",
            )
        )
        plan = release_of(t, group_of(first, protected))
        assert decide(t, plan).verdict == "allow"
        assert decide(t, replace(plan, findings=first.findings)).reason == "findings"
        # Replaying the pre-decision inventory cannot erase the decision
        # from a later accepted answer, even if the labels match again.
        replayed = reviewed(
            visit(
                t,
                pin=first.target.assignment,
                count=2,
                prior=first.findings,
                state="declined",
            )
        )
        replay = release_of(t, group_of(first, protected, replayed))
        assert decide(t, replay).reason == "findings"

        def recheck(provenance: d.Provenance) -> Decision:
            prior = replace(settled, withdrawn_by=provenance)
            return visit(
                t, pin=first.target.assignment, count=2, prior=(prior,), state="open"
            ).choice()

        assert recheck(slots.ORIGIN).reason == "findings"
        taken_back = replace(grants.PERSON, source_digest=digest("withdraw resolution"))
        assert (
            decide(
                t, replace(plan, findings=(replace(settled, withdrawn_by=taken_back),))
            ).reason
            == "open-blocker"
        )
        undone = recheck(taken_back)
        assert undone.reason == "third-high" and undone.remove == (settled.unit,)


def test_departure_edits_in_separate_rounds_still_need_a_recheck(graph: Graph) -> None:
    with day(graph, "pair-3") as t:
        v = visit(
            t,
            "pair",
            paths=("retry.py", "retry.py", "leaving.py"),
            writers=3,
            finding="HIGH",
            finding_unit=1,
        )
        # One unit added the last line. The other then prepended a line
        # while both were still in the group.
        group = after_departure(
            v,
            handover=False,
            remaining=t.ship,
            third_paths=("leaving.py", "leaving.py", "retry.py"),
            recheck=False,
        )
        _, second, third, _ = group.reviews
        assert dict(second.contributions)[graph.form("pair-2", "leaving.py")] == (
            second.units[1],
        )
        assert (
            dict(third.contributions)[graph.form(t.ship, "leaving.py")] == group.units
        )
        assert decide(t, release_of(t, group)).reason == "stale"
        recheck = reviewed(
            visit(
                t,
                t.ship,
                paths=("retry.py", "leaving.py"),
                writers=2,
                pin=v.current,
                count=3,
                base="pair-2",
            )
        )
        renewed_group = replace(group, reviews=(*group.reviews[:-1], recheck))
        assert decide(t, release_of(t, renewed_group)).verdict == "allow"
