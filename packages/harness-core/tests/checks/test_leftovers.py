"""Handoff decisions over synthetic receipts, with permanent shortcut controls."""

import json
from collections import Counter
from collections.abc import Generator, Iterator
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import dataclass, field, replace
from functools import partial
from importlib.resources import files
from itertools import product
from typing import Any, Literal, cast, get_args, get_origin, get_type_hints
from unittest.mock import Mock, patch

import pytest

from harness_core import clock, matrix
from harness_core import decisions as d
from harness_core.checks import assignment, intake
from harness_core.checks import coverage as c
from harness_core.checks import leftovers as l
from harness_core.errors import HarnessError

from . import test_coverage as suites
from .scope_fixtures import (
    ENVIRONMENT,
    LEAD,
    LEAD_RUN,
    PERSON,
    RELEASE,
    Setup,
    digest,
    grant_event,
    prepare,
    withdraw,
)

# Recipes describe observations. No case label, scenario or expected decision
# crosses the reader boundary. Synthetic seconds are relative to the fixture clock.
type Data = dict[str, Any]
ROWS = {c.id: c for c in matrix.corpus() if 7 in c.proposals}
REDS = sorted(key for key, row in ROWS.items() if row.kind == "red")
PRIMARY, EXTRA = map(digest, ("primary", "extra"))
CATEGORIES = (
    "repositories",
    "paths",
    "generated",
    "references",
    "commits",
    "processes",
    "keeps",
    "decisions",
    "findings",
    "checks",
)
PRIMARY_STATUS = {
    "repo": "primary",
    "source": "assignment",
    "head": "a2",
    "tracking": "a2",
    "contains": ["a2"],
}


def sample(key: str) -> Data:
    (step,) = ROWS[key].payload_by_proposal[7]
    return deepcopy(step)


@dataclass(frozen=True)
class Run:
    binding: c.CoverageBinding
    outcome: c.CoverageOutcome
    authority: suites.Authority


def coverage(s: Setup, spec: Data, project: str) -> Run:
    """Feed the actual coverage reader a synthetic suite using its test adapter."""
    numbers: Counter[str] = Counter()
    attempts: list[tuple[str, int, str]] = []
    for case, result in spec["attempts"]:
        numbers[case] += 1
        attempts.append((case, numbers[case], result))
    optional = spec.get("optional", [])
    cases = [*spec["required"], *optional]
    report = {
        "shard": "lane",
        "selected": cases,
        "discovered": cases,
        "attempts": attempts,
        "ran": spec.get("ran", sum(result != "skipped" for _, _, result in attempts)),
        "exit": spec.get("exit", 0),
    }
    source_spec: Data = {
        "project": project,
        "retry": {**suites.NO_RETRY, "plugin": True, "history": True},
        "plan": {"lane": cases},
        "reports": [report],
        "optional": optional,
        "expected_failures": spec.get("declared_xfail", []),
        "waivers": [
            {
                "case_id": case,
                "environment": "environment",
                "approval": "approval",
                "approver": "reviewer",
                "reason": "alternative",
                "alternate": spec["alternate"],
                "expires_s": spec["expires"],
            }
            for case in optional
        ],
    }
    pin, adapter, authority = suites.prepare(source_spec)
    batch = adapter.batch
    assert batch and batch.invocation and batch.provenance and s.result.scope
    invocation = replace(
        batch.invocation, arguments=digest(spec.get("invocation", "current"))
    )
    pin = replace(
        pin,
        scope=s.result.scope,
        run=s.run,
        environment=ENVIRONMENT,
        invocation=c.invocation_digest(invocation),
    )
    authority.binding = pin
    adapter.batch = replace(
        batch,
        binding=pin,
        invocation=invocation,
        provenance=replace(batch.provenance, run=s.run),
        reports=(suites.shard_report(report, pin, source_spec["retry"], None),),
    )
    authority.answer = spec.get("producer_verified", True)
    outcome = c.check_coverage(
        pin,
        adapter=adapter if spec.get("source", True) else None,
        verifier=authority if authority.answer is not None else None,
        clock=s.clock,
    )
    # Damage a delivered receipt after recording. Leave its independent pins alone.
    if "started_at" in spec:
        outcome = replace(outcome, started_at=spec["started_at"])
    if "observed_invocation" in spec:
        outcome = replace(
            outcome,
            binding=replace(pin, invocation=digest(spec["observed_invocation"])),
        )
    if "observed_revision" in spec:
        outcome = replace(
            outcome, binding=replace(pin, revision=digest(spec["observed_revision"]))
        )
    if "observed_shard" in spec:
        first, *rest = outcome.attempts
        outcome = replace(
            outcome,
            attempts=(replace(first, shard=digest(spec["observed_shard"])), *rest),
        )
    return Run(pin, outcome, authority)


@dataclass(frozen=True)
class Trial:
    setup: Setup
    step: Data
    claim: d.VersionRef | None
    gate: d.Gate
    runs: tuple[Run, ...]


@dataclass(frozen=True)
class Answer:
    """Projection observed by the receiving tests, including open diagnostics."""

    verdict: matrix.Verdict
    reason: str | None
    clean: bool
    release_cleared: bool = False
    issues: frozenset[str] = frozenset()
    escalated: frozenset[str] = frozenset()
    follow_up: tuple[str, str] | None = None
    preserved: frozenset[str] = frozenset()
    preserved_owners: frozenset[str] = frozenset()
    exceptions: frozenset[str] = frozenset()
    # Invocation, shard, case, attempt number and outcome.
    attempts: frozenset[tuple[str, str, str, int, str]] = frozenset()
    outstanding: tuple[l.OpenItem, ...] = ()
    coverage_results: tuple[tuple[c.CoverageBinding, c.CoverageOutcome], ...] = ()


def record_finding(s: Setup, spec: Data) -> d.VersionRef:
    """A real supported claim can describe an open or disputed issue."""
    parent = s.result.scope
    assert parent
    finding = d.Finding(
        "F-1",
        spec["severity"],
        spec["status"],
        1,
        "defect",
        digest("anchor"),
        1,
        "checks",
        (digest("reviewer"),),
        spec.get("verified", "anchored"),
        digest(spec.get("verified_tree", "tree"))[:40],
        _id(spec.get("waiver")),
    )
    claim = d.Claim(
        digest("assertion"),
        "finding",
        spec.get("claim_status", "supported"),
        "checked",
        ("read",),
        (d.Evidence(finding.anchor, "anchor"),),
        (parent,),
        spec.get("disposition", "accepted"),
        digest(spec.get("next_owner", "reviewer"))
        if finding.status != "fixed"
        else None,
        finding,
    )
    provenance = d.Provenance(
        spec.get("source", "recorder"),
        digest("review"),
        digest("observation"),
        digest(spec.get("actor", "observer")),
        spec.get("role", "recorder"),
        s.run,
    )
    event = d.Event(
        d.RecordRef(parent.ref.key, "claim", digest("finding")),
        digest("finding-event")[:32],
        1,
        provenance,
        claim,
    )
    return s.store.append(event, expected_revision=0).version


@dataclass
class Handoffs:
    """One real store per distinct read-only history. Mutations use their own stack."""

    stack: ExitStack
    histories: dict[tuple[str, str], tuple[Setup, d.VersionRef | None]] = field(
        default_factory=dict[tuple[str, str], tuple[Setup, d.VersionRef | None]]
    )

    def __call__(self, step: Data, project: str = "acme") -> Trial:
        # Compact unit recipes amend a full synthetic capture. An explicit
        # omission in the signed inventory always survives fixture assembly.
        step = {
            "attested": list(CATEGORIES),
            "repositories": [PRIMARY_STATUS],
            "paths": [],
            **step,
        }
        key = project, json.dumps(step.get("finding"), sort_keys=True)
        if key not in self.histories:
            s = self.stack.enter_context(
                prepare(project, action="edit", targets=(PRIMARY, EXTRA))
            )
            assert s.slot and s.result.scope
            target = assignment.leadership_target(
                s.routes, s.claims, environment=ENVIRONMENT, release_id=RELEASE
            )
            assert type(target) is str
            s.verifier.grants.add(
                (s.leadership, LEAD, "lead", "verify", target, LEAD_RUN)
            )
            pin = record_finding(s, step["finding"]) if "finding" in step else None
            self.histories[key] = s, pin
        s, pin = self.histories[key]
        s.clock.set(10 * 10**9)
        s.verifier.calls.clear()
        suite: Data = step.get("suite", {})
        code = suite.get("exit", 0)
        ran: int = suite.get("ran", 1)
        if "ran" not in suite:
            ran = sum(
                outcome != "skipped"
                for _, outcome in suite.get("attempts", [("first", "passed")])
            )
        gate = d.Gate(
            digest("lane"),
            code,
            ran,
            "junit",
            False,
            "red" if code else "ok",
        )
        reports: list[Data] = list(step.get("prior_suites", ()))
        if "suite" in step and "attempts" in suite:
            reports.append(suite)
        return Trial(
            s, step, pin, gate, tuple(coverage(s, row, project) for row in reports)
        )


@pytest.fixture(scope="module")
def handoff() -> Generator[Handoffs]:
    with ExitStack() as stack:
        yield Handoffs(stack)


def summary_only(trial: Trial) -> Answer:
    """Plausible shortcuts: current row, clean first checkout and successful logs.

    A successful lifecycle event says that the collector ran. Its result does
    not establish that every owned instance ended. Similarly, a summary-only
    consumer drops incomplete reports and sees only the latest finished lane.
    """
    s, data = trial.setup, trial.step
    assert s.result.scope and s.slot
    pins = (s.result.scope, s.slot) + ((trial.claim,) if trial.claim else ())
    # The shortcut also mistakes a named successor for an accepted transfer.
    if any(
        v.status != "current"
        and not (
            v.status == "held" and isinstance(v.record, d.Claim) and v.record.next_owner
        )
        for v in s.store.check_many(pins)
    ):
        return Answer("hold", "ledger", False)
    first = data.get("repositories", [PRIMARY_STATUS])[0]
    if (
        first.get("dirty_count", 0) != first.get("baseline_count", 0)
        or first["tracking"] != first["head"]
    ):
        return Answer("hold", "primary-status", False)
    if data.get("process", {}).get("result", "ok") != "ok":
        return Answer("hold", "lifecycle", False)
    if (not trial.runs or trial.runs[-1].outcome.status == "complete") and data[
        "purpose"
    ] != "disposition":
        if trial.gate.verdict != "ok":
            return Answer("hold", "exit", False)
    return Answer("allow", None, True)


def _id(value: str | None) -> str | None:
    return digest(value) if value is not None else None


def _stamp(seconds: int) -> str:
    return clock.utc_stamp(seconds * 10**9)


def _owner(label: Any) -> l.Owner:
    if type(label) is dict:
        row = cast(Data, label)
        return l.Owner(row["relation"], _id(row.get("actor")))
    return l.Owner(label or "unknown", _id(label))


def _path_state(value: str | None) -> str | None:
    if value == "absent":
        return value
    return _id(value)


def _instance(row: Data) -> l.Instance:
    return l.Instance(
        _id(row.get("namespace")),
        row.get("boot"),
        row.get("pid"),
        row.get("start_ticks"),
    )


def _process(row: Data) -> l.Process:
    identity = _instance(row)
    terminal = (
        replace(
            identity,
            boot=row.get("terminal_boot", identity.boot),
            start_ticks=row.get("terminal_ticks", identity.start_ticks),
        )
        if row.get("terminal")
        else None
    )
    return l.Process(
        digest(str(identity)),
        identity,
        _owner(row.get("owner")),
        _id(row.get("session")),
        _id(row.get("call")),
        row.get("scope") == "conflict",
        row["live"],
        row.get("event"),
        terminal,
    )


def _commits(row: Data) -> list[str]:
    return row.get("commits", [row["head"]])


def _repository(row: Data) -> l.Repository:
    repo = row["repo"]
    contains = row.get("contains")
    return l.Repository(
        digest(repo),
        _id(row.get("baseline", repo + ":base")),
        _id(row.get("full_head", row["head"])),
        row.get("paths_complete", True),
        row.get("ignored_complete", True),
        row.get("tracking_current", row.get("tracking") == row["head"]),
        row.get("remote_current", True),
        _id(row.get("verified_ref", repo + ":remote")),
        tuple(map(digest, contains)) if contains is not None else None,
        tuple(
            l.Commit(
                digest(repo + ":" + oid),
                digest(oid),
                _owner(row.get("owners", {}).get(oid, "writer")),
                tuple(map(digest, row.get("parents", {}).get(oid, ()))),
            )
            for oid in _commits(row)
        ),
    )


def _baseline(data: Data, s: Setup) -> l.Baseline | None:
    assert s.result.scope and s.slot
    if data.get("baseline", True) is None:
        return None
    return l.Baseline(
        replace(s.result.scope, revision=2)
        if "baseline_scope" in data
        else s.result.scope,
        replace(s.slot, revision=1) if "baseline_slot" in data else s.slot,
        digest(data.get("baseline_run", "writer-run")),
        digest("assignment"),
    )


@dataclass
class _Authority:
    inventory: l.Inventory
    routes: assignment.RouteConfig
    claims: assignment.Claims
    grants: d.GrantVerifier
    sealed: l.Snapshot
    answer: Any
    suites: dict[c.CoverageBinding, suites.Authority | None]

    def verify_snapshot(
        self, request: l.Request, snapshot: l.Snapshot, inventory: l.Inventory, /
    ) -> bool:
        if self.answer == "raises-harness":
            raise HarnessError("receipt_unavailable")
        if self.answer == "raises-runtime":
            raise RuntimeError("discard this detail")
        if self.answer is not True:
            return self.answer
        return (
            request == self.inventory.request
            and inventory == self.inventory
            and snapshot == self.sealed
        )

    def verify(self, binding: c.CoverageBinding, outcome: c.CoverageOutcome, /) -> bool:
        verifier = self.suites[binding]
        return verifier is not None and verifier.verify(binding, outcome)


def _receipts(trial: Trial) -> tuple[l.Request, l.Snapshot, _Authority]:
    """Translate the recipe to producer facts and a separately pinned receiver."""
    s, data = trial.setup, trial.step
    assert s.result.scope and s.slot
    expected = l.Request(
        data["purpose"],
        s.result.scope,
        s.slot,
        s.leadership,
        s.run,
        LEAD,
        LEAD_RUN,
        ENVIRONMENT,
        RELEASE,
        digest("artifact"),
    )
    request = replace(
        expected,
        lead=digest(data.get("lead", "lead")),
        verifying_run=digest(data.get("verifying_run", "lead-run")),
    )
    processes: list[Data] = [
        data[k] for k in ("process", "replacement") if k in data
    ] + data.get("other_processes", [])
    reports: list[Data] = list(data.get("prior_suites", ()))
    if "suite" in data:
        reports.append(data["suite"])
    runs = tuple(zip(trial.runs, reports, strict=True))
    pins = (trial.claim,) if trial.claim else ()
    keeps: list[Data] = [data["keep"]] if "keep" in data else []
    keeps.extend(data.get("other_keeps", ()))
    counts = {
        "repositories": len(data["repositories"]),
        "paths": len(data["paths"]),
        "generated": len(data.get("generated", ())),
        "references": len(data.get("dead_references", ())),
        "commits": sum(len(_commits(r)) for r in data["repositories"]),
        "processes": len(processes),
        "keeps": len(keeps),
        "decisions": len(pins),
        "findings": int("finding" in data),
        "checks": len(reports) + len(data.get("checks", ())),
    }

    def proof(name: Any) -> l.Proof:
        return l.Proof(name, digest("source:" + name), counts[name])

    # The fixture's assignment, registered tools and gates supply the scope
    # independently of the submitted checkout batch.
    policies = {
        "primary": l.RepositoryPolicy(
            PRIMARY,
            "assignment",
            digest("primary:base"),
            "required",
            digest("primary:remote"),
        )
    }
    for row in data["repositories"]:
        repo = row["repo"]
        policies[repo] = l.RepositoryPolicy(
            digest(repo),
            row["source"],
            digest(repo + ":base"),
            row.get("publication", "required"),
            digest(repo + ":remote"),
        )
    for source in ("tool", "gate"):
        for repo in data.get(source + "_repositories", ()):
            policies.setdefault(
                repo,
                l.RepositoryPolicy(
                    digest(repo),
                    source,
                    digest(repo + ":base"),
                    "required",
                    digest(repo + ":remote"),
                ),
            )
    inventory = l.Inventory(
        expected,
        s.approved,
        l.Baseline(s.result.scope, s.slot, s.run, digest("assignment")),
        digest("current"),
        _stamp(10),
        _stamp(100),
        digest("tree")[:40],
        tuple(map(proof, CATEGORIES)),
        tuple(policies.values()),
        tuple(
            l.Decision(
                pin,
                (s.result.scope,),
                (d.Evidence(digest("anchor"), "anchor"),),
                digest("observer"),
                1,
                (digest("reviewer"),),
            )
            for pin in pins
        ),
        tuple(
            l.Suite(
                run.binding,
                tuple(map(digest, row.get("required_pass", ()))),
                row.get("required_gate", True),
            )
            for run, row in runs
        ),
        ("HIGH", "CRITICAL"),
        tuple(digest(str(i)) for i in range(len(data.get("checks", ())))),
    )
    live: Data | None = data.get("process_capture")
    follow: Data | None = data.get("follow_up")
    capture = l.Capture(
        digest(data.get("inventory_generation", "current")),
        tuple(map(proof, data["attested"])),
        _baseline(data, s),
        data.get("leftover_sources", True) is not None
        and not data.get("untracked_route", False),
        tuple(map(_repository, data["repositories"])),
        tuple(
            l.Change(
                digest(p["repo"]),
                digest(p["repo"] + ":" + p["path"]),
                _path_state(p["baseline"]),
                _path_state(p["current"]),
                _owner(p["owner"]),
                p["current"] == "generated",
                p["current"] == "renamed",
                _id(p.get("other_side")),
            )
            for p in data["paths"]
        ),
        tuple(map(digest, data.get("generated", ()))),
        tuple(map(digest, data.get("dead_references", ()))),
        tuple(map(_process, processes)),
        data.get("cleanup_receipt", True) is not None
        and data.get("process_capture", True) is not None,
        (
            l.LiveCapture(
                _id(live["namespace"]),
                live["boot"],
                live["complete"],
                tuple(map(_instance, live["live"])),
            ),
        )
        if live
        else (),
        tuple(
            l.Keep(
                keep["kind"],
                digest(keep["selector"]),
                _instance(keep),
                _id(keep["owner"]),
                _id(keep["reason"]),
                digest("location") if keep["durable"] else None,
                _stamp(keep["expires"]) if keep["expires"] is not None else None,
                keep["approval"],
            )
            for keep in keeps
        ),
        data.get("keep_capture") != "malformed",
        pins,
        tuple(l.Review(pin, _id(data["finding"].get("declined_by"))) for pin in pins),
        data.get("finding_capture", True) is not None,
        tuple(
            l.Check(digest(str(i)), state)
            for i, state in enumerate(data.get("checks", ()))
        ),
        (
            l.Assignment(
                digest(follow.get("item", "finding")),
                _id(follow["owner"]),
                _id(follow["action"]),
                follow["approval"],
                follow["accepted"],
                digest(follow.get("release", "release")),
                _stamp(follow.get("expires", 100)),
            ),
        )
        if follow
        else (),
    )
    snapshot = l.Snapshot(
        capture, tuple((run.binding, run.outcome) for run in trial.runs)
    )
    authority = _Authority(
        inventory,
        s.routes,
        s.claims,
        s.verifier,
        snapshot,
        data.get("snapshot_verifier", True),
        {
            run.binding: run.authority
            if row.get("verifier", True) is not None
            else None
            for run, row in runs
        },
    )
    return request, snapshot, authority


def decide(trial: Trial) -> Answer:
    request, snapshot, authority = _receipts(trial)
    result = l.check_leftovers(
        trial.setup.store,
        request,
        snapshot,
        verifier=authority if authority.answer is not None else None,
        coverage_verifier=authority if all(authority.suites.values()) else None,
    )
    return Answer(
        result.verdict,
        result.reason,
        result.clean,
        result.release_cleared,
        result.issues,
        result.escalated,
        next(
            (
                (row.owner, row.action)
                for row in result.assignments
                if row.owner and row.action
            ),
            None,
        ),
        result.preserved,
        frozenset(i.owner for i in result.outstanding if i.owner),
        result.exceptions,
        frozenset(
            (pin.invocation, a.shard, a.case_id, a.number, a.outcome)
            for pin, checked in result.coverage_results
            for a in checked.attempts
        ),
        result.outstanding,
        result.coverage_results,
    )


@dataclass
class Effects:
    attempted: list[str] = field(default_factory=list[str])

    def block(self, name: str, *args: object, **kwargs: object) -> None:
        self.attempted.append(name)
        raise AssertionError("unexpected handoff effect")


@contextmanager
def observe_effects() -> Generator[Effects]:
    """Install after arranging the store and remove before fixture teardown."""
    observed = Effects()
    with ExitStack() as stack:
        for name in (
            "os.kill",
            "os.killpg",
            "os.remove",
            "os.unlink",
            "os.rmdir",
            "os.replace",
            "os.system",
            "shutil.rmtree",
            "subprocess.Popen",
            "socket.socket.connect",
            "harness_core.files.sweep_stale_temps",
            "harness_core.files.atomic_write",
            "harness_core.decisions.DecisionStore.append",
            "harness_core.decisions.DecisionStore.invalidate",
            "harness_core.decisions.DecisionStore.rebuild",
        ):
            stack.enter_context(patch(name, side_effect=partial(observed.block, name)))
        yield observed


def receive(trial: Trial) -> tuple[Answer, int]:
    with observe_effects() as effects:
        answer = decide(trial)
    assert not effects.attempted
    return answer, len(effects.attempted)


def expect(
    result: Answer,
    verdict: matrix.Verdict,
    reason: str | None,
    *,
    clean: bool = False,
    release: bool = False,
) -> None:
    assert type(result.clean) is type(result.release_cleared) is bool
    assert (result.verdict, result.reason, result.clean, result.release_cleared) == (
        verdict,
        reason,
        clean,
        release,
    )


def allowed(trial: Trial, *, clean: bool = True, release: bool = False) -> Answer:
    result, _ = receive(trial)
    expect(result, "allow", None, clean=clean, release=release)
    return result


def require_hold(trial: Trial, reason: str) -> Answer:
    """Keep both assertions when the real reader replaces the shortcut."""
    assert summary_only(trial).verdict == "allow", "example lost its calibration"
    result, _ = receive(trial)
    expect(result, "hold", reason)
    return result


def compare(
    bad: Trial,
    reason: str,
    corrected: Trial,
    *,
    clean: bool = True,
    release: bool = False,
) -> Answer:
    """Exercise both inputs on the same seam even when the shortcut misses the hold."""
    assert bad.step != corrected.step
    positive, _ = receive(corrected)
    negative = require_hold(bad, reason)
    expect(positive, "allow", None, clean=clean, release=release)
    return negative


def replay(item: matrix.CaseInput, handoff: Handoffs) -> tuple[matrix.Outcome, Answer]:
    (step,) = item.payload["steps"]
    trial = handoff(step, item.payload["project"])
    # Keep one shared trial for the calibration and for the decision.
    shortcut = summary_only(trial)
    result, calls = receive(trial)
    assert shortcut.verdict == "allow"
    return matrix.Outcome(
        item.id,
        result.verdict,
        reason=result.reason,
        counts=(("cleanup", calls),) if step.get("measure_cleanup") else (),
    ), result


type Observed = tuple[matrix.MatrixReport, dict[str, tuple[matrix.Outcome, Answer]]]


@pytest.fixture(scope="module")
def observed(
    handoff: Handoffs,
) -> Observed:
    results: dict[str, tuple[matrix.Outcome, Answer]] = {}

    def batch(items: tuple[matrix.CaseInput, ...]) -> Iterator[matrix.Outcome]:
        for item in items:
            answer = replay(item, handoff)
            results[item.id] = answer
            yield answer[0]

    inventory = files(matrix).joinpath("inventory.json").read_bytes()
    report = matrix.run_matrix({7: batch}, expected_inventory=inventory)
    return report, results


def test_packaged_inputs(
    observed: Observed,
) -> None:
    report, actual = observed
    payload = json.loads(files(matrix).joinpath("inputs", "3d-07.json").read_bytes())
    assert len(ROWS) == 13 and len(REDS) == 6 and set(payload) == set(ROWS)
    for key in ROWS:
        assert [sample(key)] == payload[key]
        assert sample(key)["attested"] == list(CATEGORIES)
        assert (
            not {"verdict", "reason", "expected", "scenario", "id", "counts", "effects"}
            & sample(key).keys()
        )
    pairs = {(key, 7) for key in ROWS}
    assert {pair for pair in report.expected if pair[1] == 7} == pairs
    assert set(actual) == set(ROWS) and report.executed == pairs
    assert not report.issues and not report.pending & pairs
    assert not report.duplicate and not report.missing and not report.unexpected
    assert report.pending == report.expected - pairs


@pytest.mark.parametrize("key", sorted(ROWS))
def test_matrix_decision(key: str, observed: Observed) -> None:
    report, actual = observed
    outcome, result = actual[key]
    expected = ROWS[key].expected[7]
    assert outcome == expected
    expect(
        result,
        expected.verdict,
        expected.reason,
        clean=expected.verdict == "allow" and sample(key)["purpose"] == "clean",
    )
    assert (key, 7) not in report.failed


@pytest.mark.parametrize("key", REDS)
def test_summary_misses_each_frozen_red(handoff: Handoffs, key: str) -> None:
    row = ROWS[key]
    trial = handoff(sample(key), row.project)
    assert summary_only(trial).verdict == "allow"
    if trial.claim:
        view = trial.setup.store.check_current(trial.claim)
        assert view.status == "current" and not intake.claim_supports(view)


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"repositories": [{**PRIMARY_STATUS, "dirty_count": 1}]}, "primary-status"),
        (
            {"repositories": [{**PRIMARY_STATUS, "tracking": "previous"}]},
            "primary-status",
        ),
        ({"process": {"result": "refused"}}, "lifecycle"),
        ({"suite": {"exit": 1, "ran": 1}}, "exit"),
    ],
)
def test_shortcuts_really_inspect_summaries(
    handoff: Handoffs, change: Data, reason: str
) -> None:
    trial = handoff({"purpose": "clean", **change})
    assert summary_only(trial) == Answer("hold", reason, False)


def test_current_claim_is_observed_by_the_control() -> None:
    with ExitStack() as stack:
        trial = Handoffs(stack)(sample("07.r.open-low"))
        assert trial.claim and summary_only(trial).verdict == "allow"
        assert trial.setup.result.scope
        withdraw(trial.setup.store, trial.setup.result.scope)
        assert trial.setup.store.check_current(trial.claim).status == "invalidated"
        assert summary_only(trial).reason == "ledger"


def test_effect_trap_detects_an_attempt_without_touching_a_resource() -> None:
    from harness_core import files as core_files

    with observe_effects() as seen:
        intercepted = core_files.sweep_stale_temps
        # Invoke only the installed test double, never the underlying operation.
        assert isinstance(intercepted, Mock)
        with pytest.raises(AssertionError, match="unexpected handoff effect"):
            intercepted()
    assert seen.attempted == ["harness_core.files.sweep_stale_temps"]


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"baseline": None}, "unknown-baseline"),
        ({"baseline_slot": "prior"}, "unknown-baseline"),
        ({"baseline_run": "parallel"}, "unknown-baseline"),
        ({"baseline_scope": "superseded"}, "unknown-baseline"),
        ({"leftover_sources": None}, "unknown-scope"),
        ({"tool_repositories": ["primary", "extra"]}, "missing-repository"),
        ({"gate_repositories": ["extra"]}, "missing-repository"),
        ({"repositories": [PRIMARY_STATUS, PRIMARY_STATUS]}, "duplicate-repository"),
        ({"untracked_route": True}, "unknown-scope"),
        ({"process_capture": None}, "unknown-process"),
        ({"keep_capture": "malformed"}, "invalid-keep"),
        ({"cleanup_receipt": None}, "unknown-process"),
        ({"finding_capture": None}, "unknown-findings"),
        ({"checks": ["running"]}, "outstanding-check"),
        ({"checks": ["failed"]}, "outstanding-check"),
        ({"dead_references": ["retired"]}, "dead-reference"),
        ({"generated": ["scratch"]}, "generated"),
        ({"inventory_generation": "previous"}, "stale-inventory"),
    ],
)
def test_equal_summary_cannot_prove_inventory(
    handoff: Handoffs, change: Data, reason: str
) -> None:
    trial = handoff({"purpose": "clean", **change})
    compare(trial, reason, handoff({"purpose": "clean"}))


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"baseline": None}, "unknown-baseline"),
        ({"paths_complete": False}, "unknown-paths"),
        ({"ignored_complete": False}, "unknown-paths"),
        ({"full_head": None}, "unknown-commit"),
        ({"publication": None}, "unknown-upstream"),
        ({"contains": None}, "unknown-upstream"),
        ({"remote_current": False}, "unknown-upstream"),
        ({"verified_ref": "other"}, "unknown-upstream"),
        ({"contains": ["a1"]}, "unpushed"),
        ({"commits": ["a1", "a2"], "contains": ["a2"]}, "unpushed"),
    ],
)
def test_checkout_counts_and_tracking_are_insufficient(
    handoff: Handoffs, change: Data, reason: str
) -> None:
    step: Data = {"purpose": "clean", "repositories": [{**PRIMARY_STATUS, **change}]}
    trial = handoff(step)
    restored = (
        {**step["repositories"][0], "contains": ["a1", "a2"]}
        if "commits" in change
        else PRIMARY_STATUS
    )
    compare(trial, reason, handoff({"purpose": "clean", "repositories": [restored]}))


@pytest.mark.parametrize("source", ["tool", "gate"])
def test_secondary_checkout_order_does_not_confer_publication(
    handoff: Handoffs, source: str
) -> None:
    data = sample("07.r.second-unpushed")
    data["repositories"][1]["source"] = source
    data["repositories"].reverse()
    trial = handoff(data, "example")
    restored = deepcopy(data)
    restored["repositories"][0]["contains"] = ["b2"]
    compare(trial, "second-unpushed", handoff(restored, "example"))


@pytest.mark.parametrize("publication", ["local-only", "required"])
def test_stale_tracking_stays_visible_when_publication_is_settled(
    handoff: Handoffs,
    publication: str,
) -> None:
    data = sample("07.r.unknown-upstream")
    repo = data["repositories"][0]
    repo.update(publication=publication, tracking="old")
    if publication == "required":
        repo["contains"] = ["a2"]
    trial = handoff(data, "example")
    assert summary_only(trial).reason == "primary-status"
    result = allowed(trial)
    assert "stale-tracking" in result.issues


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"owner": "writer", "current": "different"}, "owned-change"),
        ({"owner": "unknown", "current": "different"}, "unknown-owner"),
        ({"owner": "mixed", "current": "different"}, "ownership-conflict"),
        ({"owner": "writer", "current": "absent"}, "owned-change"),
        (
            {"owner": "writer", "current": "renamed", "other_side": None},
            "unknown-paths",
        ),
        ({"owner": "writer", "current": "generated", "ignored": True}, "generated"),
    ],
)
def test_same_count_on_an_old_path_does_not_prove_same_change(
    handoff: Handoffs, change: Data, reason: str
) -> None:
    data = sample("07.n.preexisting")
    data["paths"][0].update(change)
    data["repositories"] = [{**PRIMARY_STATUS, "baseline_count": 1, "dirty_count": 1}]
    trial = handoff(data, "example")
    restored = deepcopy(data)
    restored["paths"][0]["owner"] = "parallel"
    compare(trial, reason, handoff(restored, "example"))


def test_same_path_in_two_repositories_preserves_the_neighbour_only(
    handoff: Handoffs,
) -> None:
    data = sample("07.r.second-unpushed")
    data["repositories"][1]["contains"] = ["b2"]
    data["paths"] = [
        {
            "repo": "primary",
            "path": "module",
            "baseline": "clean",
            "current": "dirty",
            "owner": "writer",
        },
        {
            "repo": "extra",
            "path": "module",
            "baseline": "clean",
            "current": "dirty",
            "owner": "parallel",
        },
    ]
    trial = handoff(data)
    restored = deepcopy(data)
    restored["paths"][0]["owner"] = "parallel"
    result = compare(trial, "owned-change", handoff(restored))
    assert result.preserved == {digest("extra:module")}


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"start_ticks": None}, "unknown-process"),
        ({"namespace": None}, "unknown-process"),
        ({"boot": None}, "unknown-process"),
        ({"owner": None}, "unknown-owner"),
        ({"scope": "conflict"}, "ownership-conflict"),
        ({"session": None, "call": None}, "unknown-owner"),
        ({"event": "stop", "live": False, "terminal": False}, "unknown-process"),
        (
            {"event": "stop", "live": False, "terminal_ticks": 284, "terminal": True},
            "unknown-process",
        ),
        (
            {"event": "stop", "live": False, "terminal_boot": 4, "terminal": True},
            "unknown-process",
        ),
        ({"event": "run-stop", "live": True}, "owned-process"),
    ],
)
def test_log_alone_cannot_discharge_a_process(
    handoff: Handoffs, change: Data, reason: str
) -> None:
    original = sample("07.g.resolved")
    if change.get("event") == "run-stop":
        original = sample("07.n.parallel")
        original["process"].update(
            event="run-stop", live=True, session="worker-session"
        )
        change = {"owner": "writer"}
    data = deepcopy(original)
    data["process"].update(change)
    compare(handoff(data), reason, handoff(original))


@pytest.mark.parametrize("same_boot", [False, True])
def test_reuse_needs_reconciliation_for_the_original_instance(
    handoff: Handoffs, same_boot: bool
) -> None:
    data = sample("07.n.pid-reused")
    if not same_boot:
        data["replacement"].update(boot=4, start_ticks=data["process"]["start_ticks"])
    data["process"]["terminal"] = False
    restored = deepcopy(data)
    restored["process"]["terminal"] = True
    compare(handoff(data), "unknown-process", handoff(restored))


@pytest.mark.parametrize(
    "key", ["07.n.parallel", "07.n.pid-reused", "07.n.preexisting"]
)
def test_preserved_work_is_outside_the_disposition(handoff: Handoffs, key: str) -> None:
    data = sample(key)
    trial = handoff(data, ROWS[key].project)
    result = allowed(trial)
    assert len(result.preserved) == 1 and not result.escalated


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"approval": "file"}, "invalid-keep"),
        ({"approval": None}, "invalid-keep"),
        ({"owner": "label-only"}, "invalid-keep"),
        ({"owner": "parallel"}, "invalid-keep"),
        ({"durable": False}, "invalid-keep"),
        ({"reason": None}, "invalid-keep"),
        ({"start_ticks": None}, "invalid-keep"),
        ({"namespace": "other-space"}, "invalid-keep"),
        ({"start_ticks": 991}, "invalid-keep"),
        ({"pid": 42}, "invalid-keep"),
        ({"boot": 4}, "invalid-keep"),
        ({"expires": None, "calendar_day": 1}, "invalid-keep"),
        ({"expires": 10}, "expired-keep"),
    ],
)
def test_matching_selector_is_not_an_instance_grant(
    handoff: Handoffs, change: Data, reason: str
) -> None:
    data = sample("07.g.valid-keep")
    data["keep"].update(change)
    restored = sample("07.g.valid-keep")
    if "calendar_day" in change:
        restored["keep"]["calendar_day"] = change["calendar_day"]
    compare(handoff(data), reason, handoff(restored), clean=False)


def test_keep_becomes_outstanding_on_the_expiry_boundary(
    handoff: Handoffs,
) -> None:
    data = sample("07.g.valid-keep")
    trial = handoff(data)
    before = allowed(trial, clean=False)
    assert clock.read_ns(clock=trial.setup.clock) < data["keep"]["expires"] * 10**9
    trial.setup.clock.set(data["keep"]["expires"] * 10**9)
    require_hold(trial, "expired-keep")
    assert not before.clean and "keep" in before.exceptions


@pytest.mark.parametrize(
    "change",
    [
        {"owner": None},
        {"owner": "label-only"},
        {"owner": "writer"},
        {"approval": "file"},
        {"approval": None},
        {"action": None},
        {"accepted": False},
        {"item": "another"},
        {"release": "prior"},
        {"expires": 10},
    ],
)
def test_assignment_requires_exact_authority_and_acceptance(
    handoff: Handoffs, change: Data
) -> None:
    data = sample("07.g.authorized-assignment")
    data["follow_up"].update(change)
    trial = handoff(data, "example")
    compare(
        trial,
        "invalid-assignment",
        handoff(sample("07.g.authorized-assignment"), "example"),
        clean=False,
    )


def test_accepted_follow_up_is_limited_to_that_disposition(
    handoff: Handoffs,
) -> None:
    data = sample("07.g.authorized-assignment")
    trial = handoff(data, "example")
    result = allowed(trial, clean=False)
    require_hold(replace(trial, step={**data, "purpose": "clean"}), "open-low")
    assert not result.clean and not result.escalated
    assert result.follow_up == (digest("reviewer"), digest("verify"))


@pytest.mark.parametrize("severity", ["HIGH", "CRITICAL"])
@pytest.mark.parametrize("purpose", ["release", "clean", "partial", "disposition"])
def test_assignment_never_resolves_a_release_blocker(
    handoff: Handoffs, severity: str, purpose: str
) -> None:
    data = sample("07.n.partial")
    data["repositories"][0]["contains"].append("primary:base")
    data["purpose"] = purpose
    data["finding"]["severity"] = severity
    if purpose in ("clean", "release"):
        data["finding"]["claim_status"] = "supported"
    trial = handoff(data, "example")
    assert trial.claim
    claim_view = trial.setup.store.check_current(trial.claim)
    assert (
        claim_view.status
        == ("held" if purpose in ("partial", "disposition") else "current")
        and not claim_view.gaps
    )
    restored = deepcopy(data)
    if purpose in ("partial", "disposition"):
        restored["finding"]["severity"] = "LOW"
        control, _ = receive(handoff(restored, "example"))
        assert summary_only(trial).verdict == "allow"
        result, _ = receive(trial)
        expect(result, "report", None)
        expect(control, "report" if purpose == "partial" else "allow", None)
        assert not control.escalated
    else:
        restored["finding"]["status"] = "fixed"
        result = compare(
            trial,
            "release-blocker",
            handoff(restored, "example"),
            release=purpose == "release",
        )
    assert result.preserved_owners == {digest("reviewer")}
    assert result.escalated == {digest("finding")}
    assert result.follow_up == (digest("reviewer"), digest("verify"))


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"status": "disputed"}, "disputed"),
        ({"source": "file"}, "wrong-source"),
        ({"verified_tree": "earlier"}, "stale-finding"),
        ({"verified": "UNANCHORED"}, "unanchored"),
        ({"disposition": "pending"}, "pending-finding"),
        ({"role": "watcher"}, "wrong-source"),
    ],
)
def test_current_claim_needs_a_verified_disposition(
    handoff: Handoffs, change: Data, reason: str
) -> None:
    data = sample("07.g.resolved")
    data["finding"].update(change)
    trial = handoff(data)
    assert trial.claim
    view = trial.setup.store.check_current(trial.claim)
    assert view.status == "current"
    if reason in {"pending-finding", "unanchored", "stale-finding"}:
        assert intake.claim_supports(view)
    compare(trial, reason, handoff(sample("07.g.resolved")))


@pytest.mark.parametrize("claim_status", ["gap", "unproven"])
def test_open_claim_preserves_successor_and_allows_only_the_assignment(
    handoff: Handoffs, claim_status: str
) -> None:
    data = sample("07.g.authorized-assignment")
    data["finding"]["claim_status"] = claim_status
    trial = handoff(data, "example")
    assert trial.claim
    view = trial.setup.store.check_current(trial.claim)
    assert view.status == "held" and not view.gaps
    assert isinstance(view.record, d.Claim) and view.record.next_owner == digest(
        "reviewer"
    )
    bad = handoff({**data, "purpose": "clean"}, "example")
    answer = compare(bad, "open-low", trial, clean=False)
    assert answer.preserved_owners == {view.record.next_owner}
    assert answer.follow_up == (view.record.next_owner, digest("verify"))


@pytest.mark.parametrize("source_status", ["pending", "invalid"])
@pytest.mark.parametrize("failure", ["failed", "error"])
@pytest.mark.parametrize("retry", [False, True])
def test_unusable_coverage_retains_open_attempts(
    handoff: Handoffs,
    source_status: str,
    failure: str,
    retry: bool,
) -> None:
    refusal = "unproven" if source_status == "pending" else "unverified"
    attempts = [["first", failure]]
    if retry:
        attempts.append(["first", "passed"])
    suite = {
        "invocation": "current",
        "producer_verified": None if source_status == "pending" else False,
        "required": ["first"],
        "attempts": attempts,
        "exit": 0 if retry else 1,
        "ran": len(attempts),
    }
    trial = handoff({"purpose": "clean", "suite": suite})
    (run,) = trial.runs
    assert (run.outcome.status, run.outcome.verdict, run.outcome.reason) == (
        source_status,
        "hold",
        refusal,
    )
    assert run.outcome.attempts[0].outcome == failure
    repaired = {
        "purpose": "clean",
        "suite": {
            "invocation": "current",
            "required": ["first"],
            "attempts": [["first", "passed"]],
            "ran": 1,
        },
    }
    result = compare(trial, refusal, handoff(repaired))
    assert {refusal, failure} <= result.issues
    assert ("retried" in result.issues) == retry
    assert result.attempts == {
        (run.binding.invocation, digest("lane"), digest(case), n, outcome)
        for n, (case, outcome) in enumerate(attempts, start=1)
    }


@pytest.mark.parametrize("failure", ["failed", "error"])
@pytest.mark.parametrize("same_invocation", [True, False])
def test_a_later_green_cannot_erase_a_failure(
    handoff: Handoffs, failure: str, same_invocation: bool
) -> None:
    data = sample("07.g.resolved")
    data["suite"]["invocation"] = "current"
    if same_invocation:
        data["suite"]["attempts"].insert(0, ["first", failure])
        data["suite"]["ran"] = 3
    else:
        data["prior_suites"] = [
            {
                "invocation": "earlier",
                "required": ["first"],
                "attempts": [["first", failure]],
                "exit": 1,
                "ran": 1,
            }
        ]
    trial = handoff(data)
    original = trial.runs[0]
    reason = "retry-hidden" if same_invocation else failure
    assert (
        original.outcome.status,
        original.outcome.verdict,
        original.outcome.reason,
    ) == ("complete", "hold", reason)
    fixed = deepcopy(data)
    if same_invocation:
        fixed["suite"].update(attempts=fixed["suite"]["attempts"][1:], ran=2)
    else:
        fixed["prior_suites"][0] = {
            "invocation": "earlier",
            "required": ["first"],
            "attempts": [["first", "passed"]],
            "ran": 1,
        }
    result = compare(trial, reason, handoff(fixed))
    assert (
        original.binding.invocation,
        digest("lane"),
        digest("first"),
        1,
        failure,
    ) in result.attempts
    if same_invocation:
        assert "retried" in result.issues


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"source": None}, "unproven"),
        ({"verifier": None}, "unproven"),
        ({"started_at": None}, "invalid-start"),
        ({"observed_invocation": "other"}, "binding-mismatch"),
        ({"observed_revision": "earlier"}, "binding-mismatch"),
        ({"observed_shard": "other"}, "shard-mismatch"),
        (
            {
                "attempts": [["first", "passed"], ["second", "xfail"]],
                "declared_xfail": ["second"],
            },
            "missing-pass",
        ),
    ],
)
def test_a_green_lane_does_not_prove_a_required_pass(
    handoff: Handoffs, change: Data, reason: str
) -> None:
    data = sample("07.g.resolved")
    data["suite"].update(change)
    data["suite"]["required_pass"] = ["first", "second"]
    trial = handoff(data)
    restored = deepcopy(data)
    if "declared_xfail" in change:
        restored["suite"]["required_pass"] = ["first"]
    else:
        restored["suite"] = {
            **sample("07.g.resolved")["suite"],
            "required_pass": ["first", "second"],
        }
    compare(trial, reason, handoff(restored))


def test_optional_exception_is_visible_and_rechecked_at_handoff(
    handoff: Handoffs,
) -> None:
    data = sample("07.r.skip")
    suite = data["suite"]
    suite.update(required=["first"], optional=["second"], alternate="first", expires=11)
    trial = handoff(data)
    result = allowed(trial)
    trial.setup.clock.advance(1)
    expired = require_hold(trial, "skip")
    assert "expired-waiver" in expired.issues
    assert result.exceptions == {digest("second")} and "skip" not in result.issues


def test_reconcile_one_handoff_with_all_four_obligations(
    handoff: Handoffs,
) -> None:
    data = sample("07.r.second-unpushed")
    data["process"] = sample("07.r.owned-process")["process"]
    data["suite"] = sample("07.r.skip")["suite"]
    data["finding"] = sample("07.r.open-low")["finding"]
    data["paths"] = sample("07.n.preexisting")["paths"]
    data["other_processes"] = [sample("07.n.parallel")["process"]]
    trial = handoff(data, "example")
    assert summary_only(trial).verdict == "allow"
    answer, _ = receive(trial)
    assert answer.issues == {
        "second-unpushed",
        "owned-process",
        "skip",
        "mixed-skip",
        "open-low",
    }
    expect(answer, "hold", "second-unpushed")
    assert len(answer.preserved) == 2


def test_reconcile_after_publication_fix_rerun_and_authorized_keep(
    handoff: Handoffs,
) -> None:
    data = sample("07.g.resolved")
    data["repositories"] = sample("07.r.second-unpushed")["repositories"]
    data["repositories"][1]["contains"] = ["b2"]
    data.update(sample("07.g.valid-keep"))
    data["paths"] = sample("07.n.preexisting")["paths"]
    data["other_processes"] = [sample("07.n.parallel")["process"]]
    trial = handoff(data, "example")
    answer = allowed(trial, clean=False)
    assert not answer.issues
    trial.setup.clock.advance(2)
    expired = require_hold(trial, "expired-keep")
    assert len(answer.preserved) == 2 and expired.preserved == answer.preserved


@pytest.mark.parametrize(
    ("verifier", "reason"),
    [
        (None, "authority"),
        (False, "authority"),
        (1, "authority"),
        ("wrong-scope", "authority"),
        ("wrong-release", "authority"),
        ("wrong-run", "authority"),
        ("file", "authority"),
        ("raises-harness", "receipt_unavailable"),
        ("raises-runtime", "unavailable"),
    ],
)
def test_independent_receipt_verification_is_required(
    handoff: Handoffs, verifier: object, reason: str
) -> None:
    data = sample("07.g.resolved")
    data["snapshot_verifier"] = verifier
    compare(handoff(data), reason, handoff(sample("07.g.resolved")))


def test_confirmed_worker_slot_cannot_authorize_the_lead(handoff: Handoffs) -> None:
    trial = handoff(sample("07.g.resolved"))
    s = trial.setup
    grants = {item for item in s.verifier.grants if item[3] != "verify"}
    assert grants and grants != s.verifier.grants
    allowed(trial)
    with patch.object(s.verifier, "grants", grants):
        require_hold(trial, "authority")


@pytest.mark.parametrize("size", [1, 1000])
@pytest.mark.parametrize("unrelated", [False, True])
def test_one_batch_even_when_only_the_last_path_is_owned(
    handoff: Handoffs,
    size: int,
    unrelated: bool,
) -> None:
    paths = [
        {
            "repo": "primary",
            "path": f"file-{i}",
            "baseline": "dirty",
            "current": "dirty",
            "owner": "parallel" if unrelated else "prior",
        }
        for i in range(size if unrelated else size - 1)
    ]
    paths.append(
        {
            "repo": "primary",
            "path": "last",
            "baseline": "dirty",
            "current": "different",
            "owner": "writer",
        }
    )
    trial = handoff({"purpose": "clean", "paths": paths})
    restored = deepcopy(trial.step)
    restored["paths"][-1]["current"] = "dirty"
    allowed(handoff(restored))
    assert summary_only(trial).verdict == "allow"
    store = trial.setup.store
    with patch.object(store, "check_many", wraps=store.check_many) as batch:
        answer, _ = receive(trial)
    assert_one_batch(batch.call_count)
    expect(answer, "hold", "owned-change")
    assert len(answer.preserved) == len(paths) - 1


@pytest.mark.parametrize("category", CATEGORIES)
def test_empty_category_needs_an_authenticated_inventory(
    handoff: Handoffs, category: str
) -> None:
    base = {"purpose": "clean", "attested": list(CATEGORIES)}
    missing = {**base, "attested": [c for c in CATEGORIES if c != category]}
    compare(handoff(missing), "unproven-category", handoff(base))


@pytest.mark.parametrize("owner", [None, "unknown"])
def test_scoped_live_capture_cannot_discard_an_unattributed_task(
    handoff: Handoffs, owner: str | None
) -> None:
    known = sample("07.n.parallel")
    bad = deepcopy(known)
    bad["process"]["owner"] = owner
    compare(handoff(bad), "unknown-owner", handoff(known))


@pytest.mark.parametrize(
    "change",
    [{"complete": False}, {"namespace": "elsewhere"}, {"boot": 4}, {"namespace": None}],
)
def test_natural_exit_requires_the_same_complete_capture(
    handoff: Handoffs, change: Data
) -> None:
    data = sample("07.r.owned-process")
    data["process"].update(event=None, live=False, terminal=False)
    data["process_capture"] = {
        "namespace": "worker-space",
        "boot": 3,
        "complete": True,
        "live": [],
    }
    bad = deepcopy(data)
    bad["process_capture"].update(change)
    compare(handoff(bad), "unknown-process", handoff(data))


@pytest.mark.parametrize("owner", [None, "unknown"])
def test_unknown_ahead_commit_cannot_be_assigned_to_a_neighbour(
    handoff: Handoffs, owner: str | None
) -> None:
    repo = {
        **PRIMARY_STATUS,
        "commits": ["a2", "side"],
        "owners": {"a2": "writer", "side": "parallel"},
    }
    base: Data = {"purpose": "clean", "repositories": [repo]}
    bad = deepcopy(base)
    bad["repositories"][0]["owners"]["side"] = owner
    result = compare(handoff(bad), "unknown-owner", handoff(base))
    assert not result.clean


def test_unpublished_ancestor_blocks_the_owned_commit_but_is_preserved(
    handoff: Handoffs,
) -> None:
    repo = {
        **PRIMARY_STATUS,
        "contains": ["base"],
        "publication": "required",
        "commits": ["prior", "a2"],
        "owners": {"a2": "writer", "prior": "parallel"},
        "parents": {"a2": ["prior"], "prior": ["base"]},
    }
    bad = {"purpose": "clean", "repositories": [repo]}
    good = {
        "purpose": "clean",
        "repositories": [{**repo, "contains": ["base", "prior", "a2"]}],
    }
    answer = compare(handoff(bad), "unpushed", handoff(good))
    assert digest("primary:prior") in answer.preserved
    assert digest("primary:a2") in answer.escalated
    assert "unpublished-ancestor" in answer.issues


@pytest.mark.parametrize(
    "approver", [None, "writer", "watcher", "reviewer", "other-lead"]
)
def test_decline_requires_independent_current_lead(
    handoff: Handoffs, approver: str | None
) -> None:
    data = sample("07.g.resolved")
    data["finding"].update(status="declined", declined_by="lead")
    bad = deepcopy(data)
    bad["finding"]["declined_by"] = approver
    trial = handoff(bad)
    assert trial.claim and intake.claim_supports(
        trial.setup.store.check_current(trial.claim)
    )
    compare(trial, "decline-authority", handoff(data))


@pytest.mark.parametrize(
    "change", [{"verifying_run": "writer-run"}, {"lead": "writer"}]
)
def test_worker_cannot_verify_own_work(handoff: Handoffs, change: Data) -> None:
    clean = sample("07.g.resolved")
    compare(handoff({**clean, **change}), "authority", handoff(clean))


def test_release_is_an_explicit_separate_check(handoff: Handoffs) -> None:
    clean = sample("07.g.resolved")
    clean["repositories"][0]["contains"].append("primary:base")
    allowed(handoff(clean))
    allowed(handoff({**clean, "purpose": "release"}), release=True)


@pytest.mark.parametrize("fault", ["commit", "gate"])
def test_release_policy_recognizes_non_finding_blockers(
    handoff: Handoffs, fault: str
) -> None:
    data: Data
    fixed: Data
    if fault == "commit":
        data = sample("07.r.second-unpushed")
        data["repositories"][1]["publication"] = "required"
        target = "extra:b2"
        fixed = deepcopy(data)
        fixed["repositories"][1]["contains"] = ["b2"]
    else:
        data = {
            "purpose": "clean",
            "suite": {
                "required": ["first"],
                "attempts": [["first", "failed"]],
                "exit": 1,
                "ran": 1,
            },
        }
        target = "first"
        fixed = {
            "purpose": "clean",
            "suite": {
                "required": ["first"],
                "attempts": [["first", "passed"]],
                "exit": 0,
                "ran": 1,
            },
        }
    for step in (data, fixed):
        step["purpose"] = "disposition"
        step["follow_up"] = {"item": target, **sample("07.n.partial")["follow_up"]}
    trial = handoff(data)
    assert summary_only(trial).verdict == "allow"
    if fault == "gate":
        (run,) = trial.runs
        assert (run.outcome.status, run.outcome.verdict, run.outcome.reason) == (
            "complete",
            "hold",
            "failed",
        )
    control, _ = receive(handoff(fixed))
    result, _ = receive(trial)
    expect(result, "report", None)
    assert result.escalated == {digest(target)}
    assert result.follow_up == (digest("reviewer"), digest("verify"))
    expect(control, "allow", None, clean=True)
    assert not control.escalated


def test_approved_expected_failure_is_visible_without_granting_a_required_pass(
    handoff: Handoffs,
) -> None:
    data = sample("07.g.resolved")
    data["suite"].update(
        attempts=[["first", "passed"], ["second", "xfail"]],
        declared_xfail=["second"],
        required_pass=["first"],
    )
    trial = handoff(data)
    (run,) = trial.runs
    assert (run.outcome.status, run.outcome.verdict, run.outcome.reason) == (
        "complete",
        "allow",
        None,
    )
    assert run.outcome.xfailed == {digest("second")}
    result = allowed(trial)
    assert result.exceptions == {digest("second")}
    bad = deepcopy(data)
    bad["suite"]["required_pass"].append("second")
    require_hold(handoff(bad), "missing-pass")


@pytest.mark.parametrize(
    ("exception", "reason"),
    [
        (HarnessError("grant_expired"), "grant_expired"),
        (RuntimeError("discard this detail"), "unavailable"),
    ],
)
def test_authority_fault_cannot_leak_or_lose_the_upstream_code(
    handoff: Handoffs,
    exception: Exception,
    reason: str,
) -> None:
    trial = handoff(sample("07.g.resolved"))
    allowed(trial)
    with patch.object(trial.setup.verifier, "verify", side_effect=exception):
        answer = require_hold(trial, reason)
    assert "discard this detail" not in repr(answer)


def test_process_number_must_be_an_integer_even_when_equal(handoff: Handoffs) -> None:
    valid = sample("07.g.resolved")
    valid["process"]["pid"] = 1
    bad = deepcopy(valid)
    bad["process"]["pid"] = True
    assert valid == bad and type(bad["process"]["pid"]) is bool
    allowed(handoff(valid))
    require_hold(handoff(bad), "invalid-process")


def test_final_read_cannot_reuse_a_slot_replaced_after_verification(
    handoff: Handoffs,
) -> None:
    trial = handoff(sample("07.g.resolved"))
    allowed(trial)
    s = trial.setup
    read = s.store.check_many
    slot = s.slot
    assert slot
    successor = replace(
        slot, revision=slot.revision + 1, event_id=digest("replacement")[:32]
    )

    def newer_head(pins: tuple[d.VersionRef, ...]) -> tuple[d.View, ...]:
        views = read(pins)
        return tuple(
            replace(view, version=successor) if view.version == slot else view
            for view in views
        )

    with patch.object(s.store, "check_many", side_effect=newer_head):
        require_hold(trial, "unbound")


def assert_one_batch(count: int) -> None:
    assert count == 1, "extra decision batch"


def test_cost_probe_detects_an_extra_read(handoff: Handoffs) -> None:
    trial = handoff(sample("07.g.resolved"))
    store = trial.setup.store
    with patch.object(store, "check_many", wraps=store.check_many) as batch:
        summary_only(trial)
        assert_one_batch(batch.call_count)
        summary_only(trial)
        with pytest.raises(AssertionError, match="extra decision batch"):
            assert_one_batch(batch.call_count)


@pytest.mark.parametrize(
    ("key", "path", "replacement"),
    [
        ("07.r.second-unpushed", ("repositories", 1, "contains"), ["b2"]),
        ("07.r.owned-process", ("process", "owner"), "parallel"),
        ("07.r.skip", ("suite", "attempts", 1, 1), "passed"),
        ("07.r.open-low", ("finding", "status"), "fixed"),
        ("07.r.expired-keep", ("keep", "expires"), 12),
        ("07.r.unknown-upstream", ("repositories", 0, "contains"), ["a2"]),
    ],
)
def test_one_fact_repairs_each_frozen_red(
    handoff: Handoffs, key: str, path: tuple[str | int, ...], replacement: object
) -> None:
    row = ROWS[key]
    original = sample(key)
    repaired = deepcopy(original)
    target: Any = repaired
    for part in path[:-1]:
        target = target[part]
    assert target[path[-1]] != replacement
    target[path[-1]] = replacement
    reason = row.expected[7].reason
    assert reason
    compare(
        handoff(original, row.project),
        reason,
        handoff(repaired, row.project),
        clean=repaired["purpose"] == "clean",
    )


def test_confirmed_coverage_controls_use_the_readers_actual_decisions(
    handoff: Handoffs,
) -> None:
    skipped = sample("07.r.skip")
    passing = deepcopy(skipped)
    passing["suite"]["attempts"][1][1] = "passed"
    for data, expected in (
        (skipped, ("invalid", "hold", "mixed-skip")),
        (passing, ("complete", "allow", None)),
    ):
        trial = handoff(data)
        (run,) = trial.runs
        checked = c.verify_coverage(
            run.binding, run.outcome, verifier=run.authority, clock=trial.setup.clock
        )
        assert (checked.status, checked.verdict, checked.reason) == expected
        assert trial.gate == checked.gates[0]


@contextmanager
def anonymous(relation: str) -> Generator[None]:
    """Remove only the actor from the synthetic source, before sealing it."""
    import sys

    original = _owner

    def translate(label: Any) -> l.Owner:
        row = original(label)
        return replace(row, actor=None) if row.relation == relation else row

    with patch.object(sys.modules[__name__], "_owner", translate):
        yield


@pytest.mark.parametrize("kind", ["path", "commit", "process"])
@pytest.mark.parametrize("relation", ["prior", "parallel"])
def test_anonymous_attribution(handoff: Handoffs, kind: str, relation: str) -> None:
    data: Data
    if kind == "path":
        data = sample("07.n.preexisting")
        data["paths"][0]["owner"] = relation
        item = digest("primary:module")
    elif kind == "commit":
        repo = {
            **PRIMARY_STATUS,
            "commits": ["a2", "side"],
            "owners": {"a2": "writer", "side": relation},
        }
        data = {"purpose": "clean", "repositories": [repo]}
        item = digest("primary:side")
    else:
        data = sample("07.n.parallel")
        data["process"]["owner"] = relation
        item = digest(str(_instance(data["process"])))
    trial = handoff(data)
    assert allowed(trial).preserved == {item}
    with anonymous(relation):
        if relation == "parallel":
            require_hold(trial, "unknown-owner")
        else:
            assert allowed(trial).preserved == {item}


def test_anonymous_prior_path_must_still_match_the_baseline(handoff: Handoffs) -> None:
    data = sample("07.n.preexisting")
    changed = deepcopy(data)
    changed["paths"][0]["current"] = "different"
    with anonymous("prior"):
        compare(handoff(changed), "ownership-conflict", handoff(data))


def test_anonymous_prior_parent_cannot_clear_publication(handoff: Handoffs) -> None:
    repo = {
        **PRIMARY_STATUS,
        "commits": ["prior", "a2"],
        "owners": {"prior": "prior", "a2": "writer"},
        "parents": {"prior": ["base"], "a2": ["prior"]},
        "contains": ["base"],
    }
    bad = {"purpose": "clean", "repositories": [repo]}
    published = {**repo, "contains": ["base", "prior", "a2"]}
    with anonymous("prior"):
        answer = compare(
            handoff(bad),
            "unpushed",
            handoff({"purpose": "clean", "repositories": [published]}),
        )
    assert answer.preserved == {digest("primary:prior")}
    assert answer.escalated == {digest("primary:a2")}
    assert "unpublished-ancestor" in answer.issues


def test_rvb_shared_host_preserves_only_other_work(handoff: Handoffs) -> None:
    service = sample("07.n.parallel")["process"]
    service["owner"] = {"relation": "prior", "actor": None}
    server = sample("07.g.valid-keep")["process"]
    server["owner"] = "parallel"
    keep = sample("07.g.valid-keep")["keep"]
    keep["owner"] = "parallel"
    ended = {**server, "pid": 43, "event": "run-start"}
    earlier = {**ended, "pid": 44, "owner": {"relation": "prior", "actor": "writer"}}
    path = sample("07.n.preexisting")["paths"][0]
    path.update(current="different", owner="parallel")
    data: Data = {
        "purpose": "clean",
        "other_processes": [service, server, ended, earlier],
        "process_capture": {
            "namespace": "worker-space",
            "boot": 3,
            "complete": True,
            "live": [service, server, earlier],
        },
        "other_keeps": [keep, {**keep, "pid": 45, "selector": "old", "expires": 2}],
        "paths": [path],
    }
    clean = allowed(handoff(data))
    assert clean.preserved == {
        digest("primary:module"),
        *(digest(str(_instance(p))) for p in data["other_processes"]),
    }
    assert not (clean.issues or clean.exceptions or clean.outstanding)
    for rows, index, reason in (
        ("other_processes", 0, "unknown-owner"),
        ("other_processes", 1, "invalid-keep"),
        ("other_keeps", 1, "invalid-keep"),
        ("other_processes", 2, "unknown-process"),
        ("other_processes", 3, "owned-process"),
        ("paths", 0, "owned-change"),
    ):
        changed = deepcopy(data)
        changed[rows][index]["owner"] = "writer"
        require_hold(handoff(changed), reason)


@pytest.mark.parametrize("relation", ["prior", "parallel"])
@pytest.mark.parametrize(
    ("defect", "reason"),
    [
        ({"session": None}, "unknown-owner"),
        ({"scope": "conflict"}, "ownership-conflict"),
        ({"pid": None}, "unknown-process"),
        ({"start_ticks": None}, "unknown-process"),
        ({"pid": True}, "invalid-process"),
    ],
)
def test_rvb_only_owned_processes_need_worker_evidence(
    handoff: Handoffs, relation: str, defect: Data, reason: str
) -> None:
    data = sample("07.r.owned-process")
    data["process"].update(defect)
    other = deepcopy(data)
    other["process"]["owner"] = relation
    compare(handoff(data), reason, handoff(other))
    assert allowed(handoff(other)).preserved == {_process(other["process"]).item}


@pytest.mark.parametrize("relation", ["parallel", "prior"])
@pytest.mark.parametrize(
    "defect", [{}, {"expires": 1}, {"reason": None, "approval": None}]
)
def test_rvb_matching_keep_leaves_with_its_process(
    handoff: Handoffs, relation: str, defect: Data
) -> None:
    data = sample("07.g.valid-keep")
    data.update(purpose="clean")
    data["process"]["owner"] = relation
    data["keep"].update(owner=relation, **defect)
    result = allowed(handoff(data))
    assert result.preserved == {_process(data["process"]).item}
    assert not result.exceptions
    data["process"]["owner"] = "writer"
    require_hold(handoff(data), "invalid-keep")


@pytest.mark.parametrize("owner", ["writer", None])
def test_rvb_orphan_keep_needs_an_independent_owner(
    handoff: Handoffs, owner: str | None
) -> None:
    keep = sample("07.r.expired-keep")["keep"]
    compare(
        handoff({"purpose": "clean", "keep": {**keep, "owner": owner}}),
        "invalid-keep",
        handoff({"purpose": "clean", "keep": {**keep, "owner": "parallel"}}),
    )


@pytest.mark.parametrize("kind", ["path", "commit", "process"])
def test_rvb_prior_work_of_same_actor_is_preserved(
    handoff: Handoffs, kind: str
) -> None:
    data: Data
    if kind == "path":
        data = sample("07.n.preexisting")
        record, key = data["paths"][0], "owner"
        item = digest("primary:module")
    elif kind == "commit":
        data = {"purpose": "clean", "repositories": [{**PRIMARY_STATUS, "owners": {}}]}
        record, key = data["repositories"][0]["owners"], "a2"
        item = digest("primary:a2")
    else:
        data = sample("07.r.owned-process")
        record, key = data["process"], "owner"
        item = _process(record).item
    record[key] = {"relation": "prior", "actor": "writer"}
    assert allowed(handoff(data)).preserved == {item}
    record[key]["relation"] = "parallel"
    require_hold(handoff(data), "ownership-conflict")


@pytest.mark.parametrize("blocker", ["finding", "commit"])
@pytest.mark.parametrize("reason", ["unknown-owner", "expired-keep", "invalid-keep"])
def test_rvb_escalation_cannot_hide_a_disposition_hold(
    handoff: Handoffs, blocker: str, reason: str
) -> None:
    data = sample("07.r.expired-keep")
    if reason == "unknown-owner":
        data.pop("keep")
        data["process"]["owner"] = "unknown"
    elif reason == "invalid-keep":
        data["keep"]["approval"] = None
    require_hold(handoff(data), reason)
    if blocker == "finding":
        data["finding"] = {"status": "open", "severity": "HIGH"}
        item = "finding"
    else:
        data["repositories"][0]["contains"] = []
        item = "primary:a2"
    data["follow_up"] = {"item": item, **sample("07.n.partial")["follow_up"]}
    result = require_hold(handoff(data), reason)
    assert result.escalated == {digest(item)}
    data.pop("process")
    data.pop("keep", None)
    expect(receive(handoff(data))[0], "report", None)


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"status": "open"}, "open-low"),
        ({"disposition": "pending"}, "pending-finding"),
        ({"verified_tree": "old"}, "stale-finding"),
    ],
)
def test_rvb_waiver_excuses_only_the_anchor(
    handoff: Handoffs, change: Data, reason: str
) -> None:
    data = sample("07.r.open-low")
    data["finding"].update(status="fixed", verified="waived", waiver="waiver")
    assert allowed(handoff(data)).exceptions == {digest("waiver")}
    data["finding"].update(change)
    assert require_hold(handoff(data), reason).exceptions == {digest("waiver")}


def test_rvb_store_checks_the_chain_above_a_delegated_parent() -> None:
    with ExitStack() as stack:
        trial = Handoffs(stack)({"purpose": "clean"})
        s = trial.setup
        root = s.approved.parent
        assert root
        origin = replace(
            PERSON, source="delegation", actor=LEAD, role="lead", run=s.run
        )
        middle = replace(s.approved, actor=LEAD, role="lead")
        parent = s.store.append(
            grant_event(s.store, "middle", middle, origin=origin), expected_revision=0
        ).version
        approved = replace(s.approved, parent=parent)
        worker = s.store.append(
            grant_event(s.store, "worker", approved, origin=origin), expected_revision=0
        ).version
        nested = replace(
            trial,
            setup=replace(s, approved=approved, result=replace(s.result, scope=worker)),
        )
        allowed(trial)
        allowed(nested)
        withdraw(s.store, root)
        assert s.store.check_current(worker).status == "invalidated"
        expect(receive(nested)[0], "hold", "revoked")


@pytest.mark.parametrize("purpose", ["clean", "partial", "disposition", "release"])
def test_rvb_publication_policy_matters_for_own_work_or_release(
    handoff: Handoffs, purpose: str
) -> None:
    repo = {**PRIMARY_STATUS, "publication": None}
    data: Data = {"purpose": purpose, "repositories": [repo]}
    if purpose == "partial":
        result, _ = receive(handoff(data))
        expect(result, "report", None)
        assert result.outstanding == (
            l.OpenItem(digest("primary:a2"), "unknown-upstream"),
        )
    else:
        require_hold(handoff(data), "unknown-upstream")
    repo.update(head="primary:base", tracking="primary:base", commits=[], contains=[])
    if purpose == "release":
        require_hold(handoff(data), "unknown-upstream")
        repo.update(publication="local-only")
        allowed(handoff(data), release=True)
    elif purpose == "partial":
        expect(receive(handoff(data))[0], "report", None, clean=True)
    else:
        allowed(handoff(data))


@pytest.mark.parametrize("prior", [False, True])
@pytest.mark.parametrize(
    "change",
    [{"remote_current": False}, {"verified_ref": "elsewhere"}, {"contains": None}],
)
def test_rvb_required_release_always_needs_a_current_ref(
    handoff: Handoffs, prior: bool, change: Data
) -> None:
    repo: Data = {
        **PRIMARY_STATUS,
        "owners": {"a2": "prior"},
        "contains": ["primary:base", "a2"],
    }
    if not prior:
        repo.update(
            head="primary:base",
            tracking="primary:base",
            commits=[],
            contains=["primary:base"],
        )
    bad = {"purpose": "release", "repositories": [{**repo, **change}]}
    good = {"purpose": "release", "repositories": [repo]}
    compare(handoff(bad), "unknown-upstream", handoff(good), release=True)
    allowed(handoff({**bad, "purpose": "clean"}))


def test_rvb_release_covers_prior_history_but_excludes_new_neighbour_tip(
    handoff: Handoffs,
) -> None:
    repo = {
        **PRIMARY_STATUS,
        "commits": ["base", "own", "a2"],
        "owners": {"base": "prior", "own": "writer", "a2": "parallel"},
        "parents": {"own": ["base"], "a2": ["own"]},
        "contains": ["primary:base", "base", "own"],
    }
    data: Data = {"purpose": "release", "repositories": [repo]}
    assert allowed(handoff(data), release=True).preserved == {
        digest("primary:base"),
        digest("primary:a2"),
    }
    repo.update(
        commits=["base", "a2"], parents={"a2": ["base"]}, contains=["primary:base"]
    )
    bad = require_hold(handoff(data), "unpushed")
    assert bad.escalated == {digest("primary:base")}
    assert bad.preserved == {digest("primary:base"), digest("primary:a2")}
    repo.update(contains=["primary:base", "base"])
    allowed(handoff(data), release=True)


def test_rvb_generated_output_has_one_assignable_identity(handoff: Handoffs) -> None:
    data: Data = {"purpose": "disposition", "generated": ["output"]}
    require_hold(handoff(data), "generated")
    data["follow_up"] = {"item": "output", **sample("07.n.partial")["follow_up"]}
    result = allowed(handoff(data), clean=False)
    assert result.follow_up == (digest("reviewer"), digest("verify"))
    assert result.outstanding == (l.OpenItem(digest("output"), "generated"),)
    data["follow_up"]["item"] = "primary:a2"
    require_hold(handoff(data), "generated")
    data["generated"] = ["primary:a2"]
    require_hold(handoff(data), "invalid-assignment")


def test_rvb_skip_and_refusal_are_both_outstanding(handoff: Handoffs) -> None:
    data = sample("07.r.skip")
    trial = handoff(data)
    (run,) = trial.runs
    result = require_hold(trial, "skip")
    assert result.outstanding == (
        l.OpenItem(digest("second"), "skip", True),
        l.OpenItem(run.binding.invocation, "mixed-skip", True),
    )
    data["suite"]["attempts"][1][1] = "passed"
    assert not allowed(handoff(data)).outstanding


@pytest.mark.parametrize(
    ("verified", "reason"), [(None, "unproven"), (False, "unverified")]
)
def test_rvb_refused_optional_skip_has_no_exception_proof(
    handoff: Handoffs, verified: bool | None, reason: str
) -> None:
    data = sample("07.r.skip")
    suite = data["suite"]
    suite.update(required=["first"], optional=["second"], alternate="first", expires=11)
    assert allowed(handoff(data)).exceptions == {digest("second")}
    suite.update(producer_verified=verified)
    trial = handoff(data)
    (run,) = trial.runs
    checked = c.verify_coverage(
        run.binding, run.outcome, verifier=run.authority, clock=trial.setup.clock
    )
    answer = require_hold(trial, "skip")
    assert answer.outstanding == (
        l.OpenItem(digest("second"), "skip", True),
        l.OpenItem(run.binding.invocation, reason, True),
    )
    assert not (checked.waived or checked.waivers or checked.empty_partitions)
    assert answer.coverage_results == ((run.binding, checked),)
    assert not answer.exceptions


def test_partial_lists_an_invalid_assignment_without_accepting_it(
    handoff: Handoffs,
) -> None:
    data = sample("07.n.partial")
    data["follow_up"]["accepted"] = False
    result, _ = receive(handoff(data))
    expect(result, "report", None)
    assert l.OpenItem(digest("current"), "invalid-assignment") in result.outstanding
    assert result.follow_up is None and result.escalated == {digest("finding")}
    require_hold(handoff({**data, "purpose": "disposition"}), "invalid-assignment")


# Expected rows are independent of the production policy. Read both closed
# vocabularies so a new reason cannot silently inherit a disposition.
WORK = frozenset(
    """
    open-low open-medium open-high open-critical unresolved owned-change generated
    owned-process outstanding-check unpushed second-unpushed missing-pass failed error xpass
""".split()
)
EVIDENCE = frozenset(
    """
    stale-finding unanchored pending-finding disputed decline-authority skip
    unknown-owner unknown-baseline unknown-commit unknown-upstream unknown-process
    unknown-paths missing-repository ownership-conflict dead-reference invalid-keep
    expired-keep invalid-process invalid-start invalid-assignment
""".split()
)
REFUSALS = frozenset(
    """
    all-skipped attempt-sequence base-judgment binding-mismatch collection-error
    count-mismatch deselected discovery-mismatch duplicate-shard empty empty-approval
    error exit-mismatch expired-waiver failed gate-edit incomplete inconsistent interrupted
    invalid-start invalid-waiver inventory-mismatch missing-shard mixed-skip nonzero-exit
    outcome partition-mismatch provenance removed retry-contradiction retry-hidden
    retry-history selection-mismatch shard-mismatch truncated unattributed-exit unavailable
    unexpected-case unexpected-shard unproven unverified xfail xpass
""".split()
)


@pytest.mark.parametrize("refused", [False, True])
def test_every_disposition_reason_with_and_without_escalation(
    handoff: Handoffs, refused: bool
) -> None:
    # Drive the actual in-memory reconciler for combinations a particular
    # producer may never emit, including an otherwise valid assignment.
    trial = handoff(
        {
            "purpose": "disposition",
            "suite": {"required": ["first"], "attempts": [["first", "passed"]]},
        }
    )
    _, snapshot, authority = _receipts(trial)
    (run,) = trial.runs
    (suite,) = authority.inventory.suites
    report_type = vars(l)["_Report"]
    local = set(get_args(get_type_hints(report_type.add)["reason"]))
    upstream: frozenset[str] = vars(c)["_REASONS"]
    item = run.binding.invocation
    follow = l.Assignment(
        item, digest("reviewer"), digest("verify"), "policy", True, RELEASE, _stamp(100)
    )
    expected = REFUSALS if refused else WORK | EVIDENCE
    actual = upstream if refused else local
    reasons = expected | actual
    if refused:
        reasons = reasons | {"receipt_unavailable"}
    mismatches: list[tuple[str, bool, bool, object]] = []
    for reason, blocker, assigned in product(
        sorted(reasons), (False, True), (False, True)
    ):
        inv = replace(
            authority.inventory, suites=(replace(suite, required_gate=blocker),)
        )
        report = report_type(inv)
        report.eligible[item] += 1
        if refused:
            outcome = replace(
                run.outcome,
                status="invalid",
                verdict="hold",
                reason=reason,
                issues=(reason,),
            )
            report.coverage_results.append((run.binding, outcome))
            vars(l)["_checks"](report, _stamp(10))
        else:
            report.add(item, reason, blocker=blocker)
        capture = replace(snapshot.capture, assignments=(follow,) if assigned else ())
        answer: l.LeftoversResult = vars(l)["_finish"](report, capture, _stamp(10))
        verdict = "hold"
        if not refused and reason in WORK:
            if blocker:
                verdict = "report"
            elif assigned:
                verdict = "allow"
        observed = (
            answer.verdict,
            answer.reason,
            answer.clean,
            answer.release_cleared,
            answer.escalated,
        )
        wanted = (
            verdict,
            reason if verdict == "hold" else None,
            False,
            False,
            {item} if blocker else set[str](),
        )
        if observed != wanted:
            mismatches.append((reason, blocker, assigned, observed))
    assert not mismatches, (len(mismatches), mismatches[:3])
    assert actual == expected


def test_every_owner_and_pair_of_path_states(handoff: Handoffs) -> None:
    # Exercise all rows in a single authenticated batch, without one store
    # read per cell. Enumerate the actual contract, including absence literals.
    owners = get_args(get_type_hints(l.Owner)["relation"])
    literals = {
        value
        for hint in get_args(get_type_hints(l.Change, include_extras=True)["baseline"])
        if get_origin(hint) is Literal
        for value in get_args(hint)
    }
    hints = get_type_hints(l.Change, include_extras=True)
    assert hints["baseline"] == hints["current"]
    states = ["first", "second", None, *literals]
    paths: list[Data] = []
    preserved: set[str] = set()
    issues: dict[str, str] = {}
    for relation, actor, repo, before, after in product(
        owners, (None, "writer", "neighbour"), ("primary", "unlisted"), states, states
    ):
        name = f"entry-{len(paths)}"
        item = digest(repo + ":" + name)
        paths.append(
            {
                "repo": repo,
                "path": name,
                "baseline": before,
                "current": after,
                "owner": {"relation": relation, "actor": actor},
            }
        )
        if relation == "mixed":
            issues[item] = "ownership-conflict"
        elif relation == "unknown" or (actor is None and relation != "prior"):
            issues[item] = "unknown-owner"
        elif relation == "parallel" and actor == "neighbour":
            preserved.add(item)
        elif relation == "parallel" or (relation == "writer" and actor != "writer"):
            issues[item] = "ownership-conflict"
        elif repo == "unlisted":
            issues[item] = "missing-repository"
        elif before is None or after is None:
            issues[item] = "unknown-paths"
        elif before != after:
            issues[item] = (
                "ownership-conflict" if relation == "prior" else "owned-change"
            )
        elif relation == "prior":
            preserved.add(item)
    result = require_hold(
        handoff({"purpose": "clean", "paths": paths}), "unknown-owner"
    )
    actual = {row.item: row.reason for row in result.outstanding}
    assert len(result.outstanding) == len(issues)
    assert actual == issues
    assert result.preserved == preserved
    assert set(owners) == {"writer", "prior", "parallel", "mixed", "unknown"}
    assert literals == {"absent"}
    assert len(paths) == 480


@pytest.mark.parametrize(
    "change",
    [
        {"baseline": None},
        {"current": None},
        {"baseline": None, "current": None},
        {"repo": "unlisted"},
    ],
)
def test_prior_equality_needs_positive_evidence(
    handoff: Handoffs, change: Data
) -> None:
    good = sample("07.n.preexisting")
    good["purpose"] = "release"
    good["repositories"][0]["contains"].append("primary:base")
    bad = deepcopy(good)
    bad["paths"][0].update(change)
    reason = "missing-repository" if "repo" in change else "unknown-paths"
    result = compare(handoff(bad), reason, handoff(good), release=True)
    assert not result.preserved
    bad["paths"][0]["owner"] = "parallel"
    assert allowed(handoff(bad), release=True).preserved


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"verified_tree": "earlier"}, "stale-finding"),
        ({"verified": "UNANCHORED"}, "unanchored"),
        ({"disposition": "pending"}, "pending-finding"),
        ({"status": "disputed"}, "disputed"),
        ({"status": "declined", "declined_by": "writer"}, "decline-authority"),
    ],
)
@pytest.mark.parametrize("severity", ["LOW", "HIGH", "CRITICAL"])
def test_disposition_keeps_finding_cause_at_every_severity(
    handoff: Handoffs, change: Data, reason: str, severity: str
) -> None:
    data = sample("07.g.authorized-assignment")
    data["finding"].update(severity=severity, claim_status="supported")
    blocker = severity != "LOW"
    control, _ = receive(handoff(data))
    expect(control, "report" if blocker else "allow", None)
    data["finding"].update(change)
    result = require_hold(handoff(data), reason)
    assert result.escalated == ({digest("finding")} if blocker else set())
    assert ("release-blocker" in result.issues) == blocker
    assert reason in {row.reason for row in result.outstanding}


@pytest.mark.parametrize("required", [False, True])
@pytest.mark.parametrize("reason", ["failed", "error", "xpass", "missing-pass"])
def test_optional_attributable_work_needs_acceptance(
    handoff: Handoffs, required: bool, reason: str
) -> None:
    suite: Data = {
        "required": ["first", "second"],
        "required_gate": required,
        "attempts": [["first", "passed"], ["second", reason]],
        "exit": 1,
    }
    if reason == "missing-pass":
        suite.update(
            attempts=[["first", "passed"], ["second", "xfail"]],
            declared_xfail=["second"],
            required_pass=["second"],
            exit=0,
        )
    data: Data = {"purpose": "disposition", "suite": suite}
    trial = handoff(data)
    assert trial.runs[0].outcome.status == "complete"
    unassigned, _ = receive(trial)
    expect(unassigned, "report" if required else "hold", None if required else reason)
    data["follow_up"] = {"item": "second", **sample("07.n.partial")["follow_up"]}
    assigned, _ = receive(handoff(data))
    expect(assigned, "report" if required else "allow", None)
    assert assigned.outstanding == (l.OpenItem(digest("second"), reason, required),)
    assert assigned.follow_up == (digest("reviewer"), digest("verify"))


@pytest.mark.parametrize("failure", ["failed", "error"])
def test_incomplete_failure_is_never_assignable_work(
    handoff: Handoffs, failure: str
) -> None:
    suite: Data = {"required": ["first"], "attempts": [["first", failure]], "exit": 0}
    data = {"purpose": "disposition", "suite": suite}
    trial = handoff(data)
    assert (trial.runs[0].outcome.status, trial.runs[0].outcome.reason) == (
        "invalid",
        failure,
    )
    result = require_hold(trial, failure)
    assert result.escalated == {digest("first"), trial.runs[0].binding.invocation}
    suite.update(exit=1)
    expect(receive(handoff(data))[0], "report", None)


@pytest.mark.parametrize("policy", ["required", None])
def test_unknown_remote_proof_cannot_be_escalated_away(
    handoff: Handoffs, policy: str | None
) -> None:
    data = sample("07.r.unknown-upstream")
    data["purpose"] = "disposition"
    data["repositories"][0]["publication"] = policy
    result = require_hold(handoff(data), "unknown-upstream")
    assert result.escalated == ({digest("primary:a2")} if policy else set())


@pytest.mark.parametrize("tip", [None, "writer", "prior", "parallel"])
def test_required_release_proves_the_baseline_itself(
    handoff: Handoffs, tip: str | None
) -> None:
    repo: Data = {
        **PRIMARY_STATUS,
        "owners": {"a2": tip},
        "contains": [] if tip in (None, "parallel") else ["a2"],
    }
    if tip is None:
        repo.update(head="primary:base", tracking="primary:base", commits=[])
    bad = {"purpose": "release", "repositories": [repo]}
    covered = {**repo, "contains": [*repo["contains"], "primary:base"]}
    result = compare(
        handoff(bad),
        "unknown-upstream",
        handoff({**bad, "repositories": [covered]}),
        release=True,
    )
    assert result.outstanding == (l.OpenItem(PRIMARY, "unknown-upstream", True),)
    assert result.escalated == {PRIMARY}
    allowed(handoff({**bad, "purpose": "clean"}))
    repo["publication"] = "local-only"
    allowed(handoff(bad), release=True)


def test_observed_absence_is_a_distinct_receipt_state() -> None:
    change = l.Change(
        PRIMARY, digest("module"), None, None, _owner("prior"), False, False, None
    )
    wire = change.to_dict()
    wire["current"] = "absent"
    try:
        observed = l.Change.from_dict(wire)
    except HarnessError as exc:
        pytest.fail(f"Observed absence must be representable, got {exc.code}")
    assert observed.baseline is None and observed.current == "absent"
    assert observed.to_dict() == wire
    with pytest.raises(HarnessError):
        l.Change.from_dict({**wire, "current": "unobserved"})


@pytest.mark.parametrize("reason", ["unverified", "attempt-sequence", "skip"])
def test_required_gate_refusals_hold_disposition(
    handoff: Handoffs, reason: str
) -> None:
    data = sample("07.r.skip")
    data["purpose"] = "disposition"
    suite = data["suite"]
    if reason == "skip":
        suite.update(
            required=["first"], optional=["second"], alternate="first", expires=11
        )
        assert allowed(handoff(data)).exceptions == {digest("second")}
        trial = handoff(data)
        trial.setup.clock.advance(1)
    else:
        suite["attempts"][1][1] = "passed"
        allowed(handoff(data))
        if reason == "unverified":
            suite["producer_verified"] = False
        else:
            suite["attempts"].append(["second", "passed"])
        trial = handoff(data)
        assert (trial.runs[0].outcome.status, trial.runs[0].outcome.reason) == (
            "invalid",
            reason,
        )
    result = require_hold(trial, reason)
    assert result.escalated and not result.exceptions


def test_one_complete_gate_preserves_different_failure_reasons(
    handoff: Handoffs,
) -> None:
    suite = {
        "required": ["first", "second"],
        "attempts": [["first", "failed"], ["second", "error"]],
        "exit": 1,
    }
    trial = handoff({"purpose": "disposition", "suite": suite})
    result, _ = receive(trial)
    expect(result, "report", None)
    assert {row.item: row.reason for row in result.outstanding} == {
        digest("first"): "failed",
        digest("second"): "error",
    }
