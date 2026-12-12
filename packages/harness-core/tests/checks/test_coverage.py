"""Suite coverage decisions on synthetic project receipts.

The permanent negative control trusts a lane summary, falls back to exit
for empty and uncounted lanes, and trusts a supplied receipt verbatim.
No fixture reads a runner, repository config or recorder on the host. The approved inventory is independent of discovery.
"""

import gc
import json
import time
import tracemalloc
from collections import Counter
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass, replace
from importlib.resources import files
from itertools import product
from threading import Barrier
from typing import Any, Literal, get_args
from unittest.mock import patch

import pytest

from harness_core import clock, matrix
from harness_core import decisions as d
from harness_core.checks import coverage as c
from harness_core.checks.coverage import _REASONS  # pyright: ignore[reportPrivateUsage]  # Exhaust the producer vocabulary.
from harness_core.errors import HarnessError

from .scope_fixtures import digest

type Data = dict[str, Any]
START_S = 10
USE_S = 20
NO_RETRY = {
    "plugin": False,
    "option": False,
    "environment": False,
    "repository": False,
    "history": None,
}
CONTROL = {
    digest("scale"): "union-cost",
    digest("isolation"): "union-isolation",
    digest("combined"): "worst-combination",
}
ROWS = {c.id: c for c in matrix.corpus() if 6 in c.proposals}


def sample(name: str = "06.g.complete") -> Data:
    (step,) = ROWS[name].payload_by_proposal[6]
    return {"project": ROWS[name].project, "retry": NO_RETRY.copy(), **deepcopy(step)}


def gate(report: Data) -> d.Gate:
    """Supply a real S15 gate, independent of the attempt stream."""
    ran = report["ran"]
    code = report.get("exit", 0)
    zero = report.get("expect_zero", False)
    source = report.get("source", "junit")
    verdict = (
        "red"
        if code
        else "UNCOUNTED"
        if source == "none"
        else "ZERO-RUN"
        if not ran and not zero
        else "ok"
    )
    return d.Gate(digest(report["shard"]), code, ran, source, zero, verdict)


@dataclass(frozen=True)
class Base:
    status: str
    verdict: Literal["allow", "hold"]
    reason: str | None
    issues: tuple[str, ...] = ()
    started_at: str | None = None
    xfailed: frozenset[str] = frozenset()
    deselected: frozenset[str] = frozenset()
    gates: tuple[d.Gate, ...] = ()
    missing: frozenset[str] = frozenset()
    failed: frozenset[str] = frozenset()
    retried: frozenset[str] = frozenset()
    skipped: frozenset[str] = frozenset()
    waived: frozenset[str] = frozenset()
    executed: frozenset[str] = frozenset()
    empty_partitions: tuple[object, ...] = ()


def weak_summary(
    step: Data, receipt: c.CoverageOutcome | None = None
) -> Base | c.CoverageOutcome:
    """Mistake process success for coverage and any red exit for a test failure."""
    if receipt is not None:
        return receipt
    last: dict[str, str] = {}
    gates = tuple(gate(report) for report in step["reports"])
    failed = any(lane.verdict == "red" for lane in gates)
    for report in step["reports"]:
        for case, _, outcome in report["attempts"] or ():
            last[digest(case)] = outcome
    return Base(
        "complete",
        "hold" if failed else "allow",
        "failed" if failed else None,
        ("failed", "nonzero-exit") if failed else (),
        started_at=clock.utc_stamp(START_S * 10**9),
        gates=gates,
        executed=frozenset(k for k, v in last.items() if v != "skipped"),
        skipped=frozenset(k for k, v in last.items() if v == "skipped"),
        failed=frozenset(k for k, v in last.items() if v == "failed"),
    )


def decide(step: Data, receipt: c.CoverageOutcome | None = None) -> c.CoverageOutcome:
    """Keep the weak control calibrated for both reader and receiver."""
    shortcut = weak_summary(step, receipt)
    if any(row.get("exit") for row in step["reports"]):
        assert (shortcut.status, shortcut.verdict, shortcut.reason) == (
            "complete",
            "hold",
            "failed",
        )
    else:
        assert (shortcut.status, shortcut.verdict) == ("complete", "allow")
    pin, adapter, authority = prepare(step)
    verifier = authority if authority.answer is not None else None
    timer = clock.ManualClock(step.get("now_s", USE_S) * 10**9)
    if receipt is not None:
        return c.verify_coverage(pin, receipt, verifier=verifier, clock=timer)
    result = c.check_coverage(
        pin, adapter=step.get("adapter", adapter), verifier=verifier, clock=timer
    )
    # Every reader decision, including early exits with only a prefix of
    # the rows, must survive the same receiver boundary as a complete run.
    assert c.verify_coverage(pin, result, verifier=verifier, clock=timer) == result
    return result


def expect_hold(
    step: Data,
    reason: str,
    *,
    state: str = "invalid",
    receipt: c.CoverageOutcome | None = None,
) -> None:
    result = decide(step, receipt)
    assert (result.status, result.verdict, result.reason) == (state, "hold", reason)
    assert reason in result.issues


def ids(names: list[str]) -> tuple[str, ...]:
    return tuple(map(digest, names))


def policy_id(name: str | None) -> str:
    return "" if name is None else digest(name)


def inventory(step: Data) -> c.Inventory:
    return c.Inventory(
        suite=digest("suite"),
        recorder=digest("recorder"),
        partitions=tuple(
            c.Partition(shard=digest(tag), cases=ids(names))
            for tag, names in step["plan"].items()
        ),
        dynamic=ids(step["dynamic"]["selected"]) if "dynamic" in step else None,
        optional=ids(step.get("optional", [])),
        expected_failures=ids(step.get("expected_failures", [])),
        waivers=tuple(
            c.OptionalSkip(
                case_id=digest(w["case_id"]),
                environment=digest(w["environment"]),
                reason=policy_id(w["reason"]),
                approver=policy_id(w["approver"]),
                expires=clock.utc_stamp(w["expires_s"] * 10**9),
                alternate=digest(w["alternate"]),
                approval=policy_id(w["approval"]),
            )
            for w in step.get("waivers", [])
        ),
        empty_partitions=tuple(
            c.EmptyPartition(
                shard=digest(e["shard"]),
                reason=policy_id(e["reason"]),
                approver=policy_id(e["approver"]),
                approval=policy_id(e["approval"]),
                approved_at=clock.utc_stamp(e["approved_s"] * 10**9),
            )
            for e in step.get("empty", [])
        ),
    )


def scope(project: str) -> d.VersionRef:
    key = d.DecisionKey(
        digest("tenant"), digest(project), digest("unit"), "test", 1, digest("input")
    )
    return d.VersionRef(
        d.RecordRef(key, "scope", digest("scope")), 1, digest("event")[:32], 1
    )


def selection(data: Data) -> c.Selection:
    found = data["discovered"]
    selected = data["selected"]
    dropped = data.get("deselected", [])
    return c.Selection(
        discovered=map(digest, found) if found is not None else None,
        selected=map(digest, selected) if selected is not None else None,
        deselected=map(digest, dropped) if dropped is not None else None,
        discovered_count=data.get("discovered_count", len(found or [])),
        selected_count=data.get("selected_count", len(selected or [])),
        deselected_count=data.get("deselected_count", len(dropped or [])),
    )


def shard_report(
    data: Data, binding: c.CoverageBinding, retry: Data, shared: Data | None
) -> c.ShardReport:
    lane = gate(data)
    if "binding" in data:
        (field,) = data["binding"]
        value: Any = {"scope": scope("other"), "mode": "offline", "venue": "ci"}.get(
            field, digest("other")
        )
        binding = replace(binding, **{field: value})
    attempts = tuple(
        c.Attempt(
            shard=lane.lane,
            case_id=digest(case),
            number=number,
            outcome=result,
            evidence=digest(f"{lane.lane}-{case}-{number}"),
        )
        for case, number, result in data["attempts"] or ()
    )
    totals = Counter(row.outcome for row in attempts)
    counts = c.ReportCounts(
        attempts=data.get("attempt_count", len(attempts)),
        retries=data.get("retry_count", sum(row.number > 1 for row in attempts)),
        passed=data.get("passed_count", totals["passed"]),
        failed=totals["failed"],
        error=totals["error"],
        skipped=totals["skipped"],
        xfail=totals["xfail"],
        xpass=totals["xpass"],
    )
    return c.ShardReport(
        binding=binding,
        gate=data.get("gate", lane),
        report_exit=data.get("report_exit", lane.exit),
        completion=data.get("completion", "completed"),
        end=data.get("end", True),
        base_judgment=data.get("base_judgment", "failed" if lane.exit else "pass"),
        collection_errors=data.get("collection_errors", 0),
        counts=data.get("count", counts),
        selection=None if shared else selection(data),
        discovery_digest=data.get("discovery_digest"),
        attempts=attempts if data["attempts"] is not None else None,
        history_complete=retry["history"],
        executed_xfails=tuple(
            dict.fromkeys(
                row.case_id
                for row in attempts
                if row.outcome == "xfail" and data.get("execution_proven", True)
            )
        ),
    )


@dataclass
class Source:
    batch: c.CoverageBatch | None
    reads: int = 0

    def read(self, binding: c.CoverageBinding, /) -> c.CoverageBatch | None:
        self.reads += 1
        return self.batch


@dataclass
class Authority:
    binding: c.CoverageBinding
    inventory: c.Inventory
    gates: tuple[d.Gate, ...]
    attempts: tuple[c.Attempt, ...]
    answer: Any
    calls: int = 0

    def verify(self, binding: c.CoverageBinding, outcome: c.CoverageOutcome, /) -> bool:
        self.calls += 1
        if isinstance(self.answer, BaseException):
            raise self.answer
        if self.answer is not True:
            return self.answer
        plan = self.inventory
        expected = frozenset(
            plan.dynamic or (case for part in plan.partitions for case in part.cases)
        )
        return (
            self.binding == binding == outcome.binding
            and outcome.dynamic is (plan.dynamic is not None)
            and outcome.expected == expected
            and outcome.required == expected.difference(plan.optional)
            and outcome.xfailed.issubset(plan.expected_failures)
            and outcome.started_at == clock.utc_stamp(START_S * 10**9)
            and outcome.waivers == self.inventory.waivers
            and outcome.empty_partitions == self.inventory.empty_partitions
            and self.gates == outcome.gates
            and self.attempts == outcome.attempts
        )


def prepare(step: Data) -> tuple[c.CoverageBinding, Source, Authority]:
    project = step["project"]
    plan = inventory(step)
    retry = step["retry"]
    invocation = c.Invocation(
        arguments=digest("arguments"),
        environment=digest("environment"),
        repository=digest("config"),
        plugins=digest("plugins"),
        argument_retry=retry["option"],
        environment_retry=retry["environment"],
        repository_retry=retry["repository"],
        plugin_retry=retry["plugin"],
    )
    pin = c.CoverageBinding(
        scope=scope(project),
        run=digest("run"),
        suite=plan.suite,
        invocation=c.invocation_digest(invocation),
        runner=digest("runner"),
        runner_version=digest("version"),
        adapter=digest("adapter"),
        revision=digest("revision"),
        environment=digest("test"),
        venue="private",
        mode="test",
        release_id=digest("release"),
        inventory=c.inventory_digest(plan),
        gate_digest=digest("gate"),
    )
    actual = replace(pin, scope=scope(step.get("scope_project", project)))
    shared = step.get("dynamic")
    reports = tuple(shard_report(row, pin, retry, shared) for row in step["reports"])
    authority = Authority(
        pin,
        plan,
        tuple(gate(row) for row in step["reports"]),
        tuple(a for report in reports for a in report.attempts or ()),
        step.get("verifier", step.get("approval_current", True)),
    )
    edits = step.get("gate_edits", False)
    manifest = step.get("inventory", plan)
    if manifest == "replacement":
        manifest = replace(plan, recorder=digest("other"))
    batch = c.CoverageBatch(
        binding=actual if step.get("runner_version", True) is not None else None,
        inventory=manifest,
        invocation=invocation,
        provenance=d.Provenance(
            step.get("source", "recorder"),
            pin.adapter,
            digest("raw"),
            digest(step.get("actor", "recorder")),
            "recorder",
            digest(step.get("run", "run")),
        ),
        started_at=step.get("started_at", clock.utc_stamp(START_S * 10**9)),
        gate_edited=None if edits is None else bool(edits),
        reports=reports,
        shared_selection=selection(shared) if shared is not None else None,
    )
    return pin, Source(step.get("receipt", batch)), authority


def replay(item: matrix.CaseInput) -> matrix.Outcome:
    (step,) = item.payload["steps"]
    result = decide(
        {"project": item.payload["project"], "retry": NO_RETRY.copy(), **step}
    )
    reason = result.reason
    if reason == "removed" and len(result.missing) == 1:
        (absent,) = result.missing
        reason = CONTROL.get(absent, reason)
    return matrix.Outcome(item.id, result.verdict, reason=reason)


@pytest.fixture(scope="module")
def observed() -> tuple[matrix.MatrixReport, dict[str, matrix.Outcome]]:
    results: dict[str, matrix.Outcome] = {}

    def check(batch: tuple[matrix.CaseInput, ...]) -> Iterator[matrix.Outcome]:
        for item in batch:
            result = replay(item)
            results[item.id] = result
            yield result

    report = matrix.run_matrix({6: check})
    print(
        "proposal 6",
        "executed",
        len(results),
        "failed",
        len(report.failed),
        "pending",
        len([p for _, p in report.pending if p == 6]),
        "issues",
        report.issues,
    )
    return report, results


def test_packaged_inventory(
    observed: tuple[matrix.MatrixReport, dict[str, matrix.Outcome]],
) -> None:
    report, results = observed
    data = json.loads(files(matrix).joinpath("inputs", "3b-06.json").read_bytes())
    wanted = {pair for pair in report.expected if pair[1] == 6}
    assert len(wanted) == 19
    assert {key for key, _ in wanted} == data.keys() == ROWS.keys() == results.keys()
    assert {row.project for row in ROWS.values()} == {"acme", "example"}
    assert report.executed == wanted
    assert not (report.pending & wanted)
    assert not (
        report.issues or report.missing or report.duplicate or report.unexpected
    )
    assert not report.ready and report.pending == report.expected - wanted
    assert not matrix.run_matrix({}).executed


@pytest.mark.parametrize("name", sorted(ROWS))
def test_matrix_decision(
    name: str, observed: tuple[matrix.MatrixReport, dict[str, matrix.Outcome]]
) -> None:
    report, results = observed
    assert results[name] == ROWS[name].expected[6]
    assert (name, 6) not in report.failed


def test_one_pass_one_skip_is_base_green() -> None:
    (report,) = sample("06.r.mixed-skip")["reports"]
    assert report["attempts"] == [["one", 1, "passed"], ["two", 1, "skipped"]]
    lane = gate(report)
    assert (lane.exit, lane.tests_ran, lane.verdict) == (0, 1, "ok")


def test_same_id_changing_payload_changes_decision() -> None:
    item = matrix.CaseInput(
        "06.g.complete", 6, {"project": "acme", "steps": [sample()]}
    )
    assert replay(item).verdict == "allow"
    item.payload["steps"] = [sample("06.r.mixed-skip")]
    assert replay(item) == matrix.Outcome(item.id, "hold", reason="mixed-skip")


def test_retry_retains_both_results() -> None:
    step = sample("06.r.retry-hidden")
    (report,) = step["reports"]
    assert report["ran"] == report["attempt_count"] == 2
    assert report["retry_count"] == 1
    assert gate(report).tests_ran == 2
    assert not weak_summary(step).failed
    result = decide(step)
    assert (result.verdict, result.reason) == ("hold", "retry-hidden")
    one = {digest("one")}
    assert (result.failed, result.retried, result.executed) == (one, one, one)


def test_red_is_complete_but_cannot_advance() -> None:
    step = sample()
    (lane,) = step["reports"]
    lane["attempts"][0][2] = "failed"
    lane.update(exit=1, report_exit=1)
    result = decide(step)
    assert (result.status, result.verdict, result.reason, set(result.issues)) == (
        "complete",
        "hold",
        "failed",
        {"failed", "nonzero-exit"},
    )
    assert result.failed == {digest("one")}


def test_optional_is_visible_without_counting_a_skip_as_a_pass() -> None:
    result = decide(sample("06.n.optional-covered"))
    assert (result.status, result.verdict, result.issues) == ("complete", "allow", ())
    assert result.executed == {digest("one")}
    assert result.waived == result.skipped == result.missing == {digest("two")}


def test_empty_partition_is_visible() -> None:
    result = decide(sample("06.n.declared-empty"))
    assert (
        result.status,
        result.verdict,
        result.issues,
        len(result.empty_partitions),
    ) == ("complete", "allow", (), 1)


@pytest.mark.parametrize(
    ("changes", "state", "decision"),
    [
        pytest.param({}, "complete", "allow", id="pinned-no-retry"),
        pytest.param(
            {"repository": True},
            "pending",
            "hold",
            id="repository-rerun-option-no-history",
        ),
        pytest.param(
            {"option": True}, "pending", "hold", id="command-rerun-option-no-history"
        ),
        pytest.param(
            {"environment": True}, "pending", "hold", id="environment-option-no-history"
        ),
        pytest.param({"plugin": True}, "pending", "hold", id="rerun-plugin-no-history"),
        pytest.param(
            {"repository": None}, "pending", "hold", id="repository-config-not-observed"
        ),
        pytest.param(
            {"repository": True, "history": True},
            "complete",
            "allow",
            id="rerun-capable-complete-history",
        ),
    ],
)
def test_retry_configuration(changes: Data, state: str, decision: str) -> None:
    step = sample()
    step["retry"].update(changes)
    result = decide(step)
    reason = "retry-history" if decision == "hold" else None
    assert (result.status, result.verdict, result.reason) == (state, decision, reason)


@pytest.mark.parametrize(
    "field",
    [
        "scope",
        "run",
        "suite",
        "invocation",
        "runner",
        "runner_version",
        "adapter",
        "revision",
        "environment",
        "venue",
        "mode",
        "release_id",
        "inventory",
        "gate_digest",
    ],
)
def test_foreign_lane_cannot_complete_a_batch(field: str) -> None:
    step = sample("06.g.all-shards")
    step["reports"][1]["binding"] = {field: "other"}
    expect_hold(step, "binding-mismatch")


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("report_exit", 1),
        ("end", False),
        ("completion", "timeout"),
        ("completion", "cancelled"),
        ("collection_errors", 1),
        ("discovered", ["one", "other"]),
        ("selected", ["one", "other"]),
        ("discovered", ["one", "one", "two"]),
        ("selected", ["one", "two", "two"]),
        ("deselected", ["one"]),
        ("attempt_count", 1),
        ("retry_count", 1),
        ("passed_count", 1),
        ("selected_count", 1),
        ("discovered_count", 1),
        ("attempt_count", True),
        ("expect_zero", True),
    ],
)
def test_dishonest_or_unfinished_lane(key: str, value: object) -> None:
    step = sample()
    step["reports"][0][key] = value
    reason = {
        "report_exit": "exit-mismatch",
        "end": "truncated",
        "completion": "interrupted",
        "collection_errors": "collection-error",
        "discovered": "discovery-mismatch",
        "selected": "selection-mismatch",
        "deselected": "selection-mismatch",
        "expect_zero": "empty-approval",
        "retry_count": "retry-contradiction",
    }.get(key, "count-mismatch")
    expect_hold(step, reason)


@pytest.mark.parametrize(
    "field",
    [
        "adapter",
        "verifier",
        "inventory",
        "receipt",
        "gate_edits",
        "started_at",
        "base_judgment",
        "runner_version",
        "report_exit",
        "discovered",
        "selected",
        "deselected",
        "attempts",
        "end",
        "count",
        "completion",
    ],
)
def test_absent_producer_field_stays_pending(field: str) -> None:
    step = sample()
    if field in {
        "adapter",
        "verifier",
        "inventory",
        "receipt",
        "gate_edits",
        "started_at",
        "runner_version",
    }:
        step[field] = None
    else:
        step["reports"][0][field] = None
    expect_hold(step, "unproven", state="pending")


def test_uncounted_does_not_become_a_zero_or_a_verified_failure() -> None:
    step = sample()
    step["reports"][0].update(source="none", ran=0)
    assert gate(step["reports"][0]).verdict == "UNCOUNTED"
    expect_hold(step, "unproven", state="pending")


@pytest.mark.parametrize(
    ("key", "value", "reason"),
    [
        ("gate_edits", "changed", "gate-edit"),
        ("gate_edits", "only", "gate-edit"),
        ("gate_edits", "new-skip", "gate-edit"),
        ("gate_edits", "filter", "gate-edit"),
        ("source", "file", "provenance"),
        ("actor", "other", "provenance"),
        ("run", "other", "provenance"),
        ("approval_current", False, "unverified"),
        ("scope_project", "example", "binding-mismatch"),
        ("inventory", "replacement", "inventory-mismatch"),
    ],
)
def test_no_grant_from_a_green_report(key: str, value: object, reason: str) -> None:
    step = sample()
    step[key] = value
    expect_hold(step, reason)


@pytest.mark.parametrize("fault", ["duplicate", "swapped", "repeated-case", "extra"])
def test_shards_must_match_the_assignment(fault: str) -> None:
    step = sample("06.g.all-shards")
    reports = step["reports"]
    if fault == "duplicate":
        reports.append(deepcopy(reports[0]))
    elif fault == "swapped":
        reports[0]["shard"], reports[1]["shard"] = (
            reports[1]["shard"],
            reports[0]["shard"],
        )
    elif fault == "repeated-case":
        reports[0] = {**reports[1], "shard": "b"}
    else:
        reports.append({**reports[0], "shard": "c"})
    expect_hold(
        step,
        {"duplicate": "duplicate-shard", "extra": "unexpected-shard"}.get(
            fault, "shard-mismatch"
        ),
    )


@pytest.mark.parametrize(
    ("attempts", "reason"),
    [
        ([["one", 1, "passed"], ["two", 1, "xpass"]], "xpass"),
        ([["one", 1, "passed"], ["two", 1, "xfail"]], "xfail"),
        ([["one", 1, "passed"], ["two", 1, "error"]], "error"),
        ([["one", 1, "passed"], ["two", 1, "failed"]], "failed"),
        ([["one", 1, "passed"], ["two", 1, "unknown"]], "outcome"),
        ([["one", 1, "passed"], ["one", 1, "passed"]], "attempt-sequence"),
        ([["one", 1, "passed"], ["two", 2, "passed"]], "attempt-sequence"),
        ([["one", 1, "passed"], ["two", True, "passed"]], "attempt-sequence"),
        ([["one", 1, "passed"], ["other", 1, "passed"]], "unexpected-case"),
        (
            [["one", 1, "passed"], ["two", 1, "error"], ["two", 2, "passed"]],
            "retry-hidden",
        ),
        (
            [["one", 1, "passed"], ["two", 1, "failed"], ["two", 3, "passed"]],
            "attempt-sequence",
        ),
    ],
    ids=[
        "xpass",
        "undeclared-xfail",
        "error",
        "failed",
        "unknown",
        "duplicate",
        "lost-first",
        "bool-index",
        "foreign",
        "retry-after-error",
        "retry-gap",
    ],
)
def test_failed_or_unattributable_execution(
    attempts: list[list[object]], reason: str
) -> None:
    step = sample()
    step["retry"].update(plugin=True, history=True)
    step["reports"][0].update(attempts=attempts, ran=len(attempts))
    result = decide(step)
    assert (result.verdict, result.reason) == ("hold", reason)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("case_id", "*"),
        ("case_id", "one"),
        ("environment", "other"),
        ("reason", None),
        ("approver", None),
        ("approval", None),
        ("expires_s", USE_S),
        ("expires_s", START_S),
        ("alternate", "two"),
        ("alternate", "unseen"),
    ],
)
def test_one_missing_condition_invalidates_optional_skip(
    key: str, value: object
) -> None:
    step = sample("06.n.optional-covered")
    step["waivers"][0][key] = value
    expect_hold(step, "expired-waiver" if key == "expires_s" else "invalid-waiver")


def test_waiver_cannot_exempt_a_required_check() -> None:
    step = sample("06.n.optional-covered")
    step["optional"] = []
    expect_hold(step, "invalid-waiver")


def test_alternate_must_have_passed() -> None:
    step = sample("06.n.optional-covered")
    step["reports"][0]["attempts"][0][2] = "failed"
    expect_hold(step, "invalid-waiver")


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("shard", "a"),
        ("reason", None),
        ("approver", None),
        ("approval", None),
        ("approved_s", START_S),
        ("approved_s", START_S + 1),
    ],
)
def test_empty_approval_must_precede_the_run(key: str, value: object) -> None:
    step = sample("06.n.declared-empty")
    step["empty"][0][key] = value
    expect_hold(step, "empty-approval")


def test_no_blanket_permission_from_expect_zero() -> None:
    step = sample("06.n.declared-empty")
    step["empty"] = []
    expect_hold(step, "empty-approval")


def test_all_partitions_empty_even_if_approved() -> None:
    step = sample("06.n.declared-empty")
    del step["plan"]["a"]
    step["reports"].pop(0)
    expect_hold(step, "empty")


def test_receiver_detects_modified_outcome() -> None:
    step = sample()
    result = decide(step)
    assert result.verdict == "allow"
    changed = replace(result, executed=frozenset({digest("one"), digest("other")}))
    expect_hold(step, "inconsistent", receipt=changed)


def test_receiver_rechecks_expiry() -> None:
    step = sample("06.n.optional-covered")
    result = decide(step)
    assert result.verdict == "allow"
    step["now_s"] = step["waivers"][0]["expires_s"]
    expect_hold(step, "expired-waiver", receipt=result)


@pytest.mark.parametrize("entry", ["reader", "receiver"])
@pytest.mark.parametrize("intentional_red", [False, True])
@pytest.mark.parametrize(
    ("answer", "state", "reason"),
    [
        pytest.param(None, "pending", "unproven", id="absent"),
        pytest.param(False, "invalid", "unverified", id="false"),
        pytest.param(1, "invalid", "unverified", id="truthy-int"),
        pytest.param(
            HarnessError("coverage_probe"), "invalid", "coverage_probe", id="upstream"
        ),
        pytest.param(
            RuntimeError("private diagnostic"), "invalid", "unavailable", id="runtime"
        ),
    ],
)
def test_complete_always_needs_verification(
    entry: str, intentional_red: bool, answer: object, state: str, reason: str
) -> None:
    step = sample()
    if intentional_red:
        lane = step["reports"][0]
        lane["attempts"][0][2] = "failed"
        lane.update(exit=1, report_exit=1)
    receipt = decide(step) if entry == "receiver" else None
    step["verifier"] = answer
    expect_hold(step, reason, state=state, receipt=receipt)


@pytest.mark.parametrize("entry", ["reader", "receiver"])
def test_uninitialized_nested_fact(entry: str) -> None:
    step = sample()
    bad = d.Gate.__new__(d.Gate)
    if entry == "receiver":
        receipt = replace(decide(step), gates=(bad,))
    else:
        step["reports"][0]["gate"] = bad
        receipt = None
    expect_hold(step, "unavailable", receipt=receipt)


@pytest.mark.parametrize("entry", ["reader", "receiver"])
@pytest.mark.parametrize("value", [None, True, 1, "invalid"])
def test_bad_start_cannot_certify(entry: str, value: Any) -> None:
    step = sample()
    if entry == "receiver":
        receipt = replace(decide(step), started_at=value)
        expect_hold(step, "invalid-start", receipt=receipt)
    elif value is None:
        step["started_at"] = None
        expect_hold(step, "unproven", state="pending")
    else:
        step["started_at"] = value
        expect_hold(step, "invalid-start")


@pytest.mark.parametrize(
    ("name", "start", "reason"),
    [
        ("06.n.declared-empty", 5, "empty-approval"),
        ("06.n.declared-empty", 4, "empty-approval"),
        ("06.n.optional-covered", 60, "expired-waiver"),
    ],
)
def test_receiver_checks_start_even_with_literal_true(
    name: str, start: int, reason: str
) -> None:
    step = sample(name)
    receipt = replace(decide(step), started_at=clock.utc_stamp(start * 10**9))
    step["verifier"] = True
    expect_hold(step, reason, receipt=receipt)


def test_one_failed_lane_cannot_explain_another_lane_exit() -> None:
    step = sample("06.g.all-shards")
    first, second = step["reports"]
    first["attempts"][0][2] = "failed"
    first.update(exit=1, report_exit=1)
    second.update(exit=1, report_exit=1)
    result = decide(step)
    assert (result.status, result.verdict, result.reason) == (
        "invalid",
        "hold",
        "unattributed-exit",
    )
    assert {"failed", "nonzero-exit", "unattributed-exit"} <= set(result.issues)


def test_declared_xfail_is_executed_without_passing() -> None:
    step = sample()
    step["expected_failures"] = ["two"]
    step["reports"][0]["attempts"][1][2] = "xfail"
    result = decide(step)
    assert (result.status, result.verdict, result.issues) == ("complete", "allow", ())
    assert result.xfailed == {digest("two")}
    assert result.executed == {digest("one"), digest("two")}


@pytest.mark.parametrize("result", ["xpass", "xfail"])
def test_expected_failure_needs_prior_designation_and_execution(result: str) -> None:
    step = sample()
    step["expected_failures"] = ["two"]
    step["reports"][0]["attempts"][1][2] = result
    if result == "xfail":
        step["reports"][0]["execution_proven"] = False
    got = decide(step)
    assert (got.verdict, got.reason) == ("hold", result)


@pytest.mark.parametrize("source", ["option", "environment", "plugin"])
def test_no_retry_proof_covers_every_configuration_source(source: str) -> None:
    step = sample()
    step["retry"][source] = None
    expect_hold(step, "retry-history", state="pending")


@pytest.mark.parametrize("fault", ["later-attempt", "duplicate", "count"])
def test_attempt_stream_can_disprove_no_retry_configuration(fault: str) -> None:
    step = sample()
    lane = step["reports"][0]
    if fault == "later-attempt":
        lane["attempts"][1][1] = 2
    elif fault == "duplicate":
        lane["attempts"].append(["two", 1, "passed"])
        lane["ran"] = 3
    else:
        lane["retry_count"] = 1
    expect_hold(step, "retry-contradiction")


class Discovery(list[str]):
    """Count case visits without looking at the number of workers."""

    visits = 0

    def __iter__(self) -> Iterator[str]:
        for case in super().__iter__():
            self.visits += 1
            yield case


def dynamic(workers: int, size: int = 1000) -> Data:
    step = sample()
    cases = [f"case-{i}" for i in range(size)]
    fingerprint = c.discovery_digest(ids(cases))
    step["dynamic"] = {
        "discovered": Discovery(cases),
        "selected": cases,
        "discovery_digest": fingerprint,
    }
    step["plan"] = {f"worker-{i}": list[str]() for i in range(workers)}
    step["reports"] = [
        {
            "shard": shard,
            "discovery_digest": fingerprint,
            "ran": len(part),
            "expect_zero": not part,
            "attempts": [[case, 1, "passed"] for case in part],
        }
        for i, shard in enumerate(step["plan"])
        for part in [cases[i::workers]]
    ]
    return step


@pytest.mark.parametrize(("workers", "size"), [(1, 1), (1, 1000), (16, 1000)])
def test_dynamic_discovery_is_shared(workers: int, size: int) -> None:
    step = dynamic(workers, size)
    shared = step["dynamic"]["discovered"]
    repeated = Discovery(step["dynamic"]["selected"])
    for _ in step["reports"]:
        assert list(repeated) == step["dynamic"]["selected"]
    assert repeated.visits == workers * size
    result = decide(step)
    print(
        "workers",
        workers,
        "cases",
        size,
        "per-worker visits",
        repeated.visits,
        "shared visits",
        shared.visits,
    )
    assert (result.status, result.verdict, result.issues) == ("complete", "allow", ())
    assert result.executed == {digest(case) for case in step["dynamic"]["selected"]}
    assert not result.deselected
    assert len(result.gates) == workers
    assert shared.visits == size


@pytest.mark.parametrize("fault", ["duplicate", "missing", "digest"])
def test_dynamic_workers_need_exact_disjoint_coverage(fault: str) -> None:
    step = dynamic(16)
    head, *_, tail = step["reports"]
    if fault == "duplicate":
        tail["attempts"][0] = head["attempts"][0].copy()
    elif fault == "missing":
        tail["attempts"].pop()
        tail["ran"] -= 1
    else:
        tail["discovery_digest"] = digest("other")
    expect_hold(
        step, "discovery-mismatch" if fault == "digest" else "partition-mismatch"
    )


def test_same_shared_case_id_with_different_missing_control() -> None:
    item = matrix.CaseInput(
        "15.r.union-cost",
        6,
        {"project": "acme", "steps": [sample("15.g.scoped-work")]},
    )
    assert replay(item).verdict == "allow"
    item.payload["steps"] = [sample("15.r.union-isolation")]
    assert replay(item) == matrix.Outcome(item.id, "hold", reason="union-isolation")


def run_source(
    pin: c.CoverageBinding,
    adapter: c.CoverageAdapter,
    authority: c.CoverageVerifier | None,
) -> c.CoverageOutcome:
    return c.check_coverage(
        pin, adapter=adapter, verifier=authority, clock=clock.ManualClock(USE_S * 10**9)
    )


@pytest.mark.parametrize(
    "name",
    [
        "06.g.complete",
        "06.g.all-shards",
        "06.n.declared-empty",
        "06.n.optional-covered",
        "06.r.retry-hidden",
    ],
)
def test_authenticated_receipt_replays_without_another_read(name: str) -> None:
    pin, adapter, authority = prepare(sample(name))
    result = run_source(pin, adapter, authority)
    assert result.status == "complete" and result.started_at == clock.utc_stamp(
        START_S * 10**9
    )
    assert result.binding == pin and adapter.reads == authority.calls == 1
    assert len(result.attempts) == sum(g.tests_ran for g in result.gates) + len(
        result.skipped
    )
    assert (
        c.verify_coverage(
            pin, result, verifier=authority, clock=clock.ManualClock(USE_S * 10**9)
        )
        == result
    )
    assert authority.calls == 2 and adapter.reads == 1
    if name == "06.r.retry-hidden":
        assert [(a.number, a.outcome) for a in result.attempts] == [
            (1, "failed"),
            (2, "passed"),
        ]
        assert result.issues == ("retry-hidden", "failed")


def test_pending_and_invalid_never_erase_diagnostics_or_clear_work() -> None:
    pin, adapter, authority = prepare(sample("06.r.retry-hidden"))
    pending = run_source(pin, adapter, None)
    assert pending.status == "pending" and pending.failed == pending.retried == {
        digest("one")
    }
    _, other, issuer = prepare(sample("06.r.retry-hidden"))
    issuer.answer = HarnessError("unproven")
    invalid = run_source(pin, other, issuer)
    assert invalid == replace(pending, status="invalid")
    for issued in (pending, invalid):
        receipt = replace(issued, started_at=None)
        checked = c.verify_coverage(pin, receipt, verifier=authority)
        assert checked == receipt and checked.verdict == "hold"
    assert authority.calls == 0


# The allowed pairs are independent of the implementation. Cross them with
# its actual vocabulary so a new status or issue needs an explicit decision.
_INVALID_ONLY = frozenset(
    """all-skipped attempt-sequence base-judgment binding-mismatch collection-error
    count-mismatch deselected discovery-mismatch duplicate-shard empty empty-approval
    exit-mismatch expired-waiver gate-edit incomplete inconsistent interrupted
    invalid-start invalid-waiver inventory-mismatch missing-shard mixed-skip outcome
    partition-mismatch provenance removed retry-contradiction selection-mismatch
    shard-mismatch truncated unattributed-exit unavailable unexpected-case
    unexpected-shard unverified xfail""".split()
)
_COMPLETE_OR_INVALID = {"failed", "error", "retry-hidden", "xpass"}
_UPSTREAM = {"custom_probe", "totally_invented_code"}


@pytest.mark.parametrize("status", get_args(c.Status))
@pytest.mark.parametrize(
    "reason", [None, *sorted(_REASONS | _UPSTREAM), "invented", "unknown-reason"]
)
def test_status_reason_table(status: c.Status, reason: str | None) -> None:
    allowed = {
        "complete": {None, *_COMPLETE_OR_INVALID},
        "pending": {"unproven", "retry-history"},
        "invalid": _INVALID_ONLY | _COMPLETE_OR_INVALID | _UPSTREAM | {"unproven"},
    }
    assert allowed.keys() == set(get_args(c.Status))
    assert _REASONS == _INVALID_ONLY | _COMPLETE_OR_INVALID | {
        "unproven",
        "retry-history",
        "nonzero-exit",
    }
    accepted = reason in allowed[status]
    step = sample("06.r.retry-hidden" if reason == "retry-hidden" else "06.g.complete")
    if reason in ("failed", "error", "xpass"):
        (lane,) = step["reports"]
        lane["attempts"][0][2] = reason
        lane.update(exit=1, report_exit=1)
    pin, adapter, authority = prepare(step)
    if status == "complete" and accepted:
        receipt = run_source(pin, adapter, authority)
        assert (receipt.status, receipt.reason) == (status, reason)
    else:
        # Isolate the claimed pair, without any unrelated proof or approvals.
        receipt = c.CoverageOutcome(
            binding=None,
            started_at=None,
            status=status,
            verdict="allow" if reason is None else "hold",
            reason=reason,
            issues=() if reason is None else (reason,),
        )
    assert weak_summary(step, receipt) is receipt
    calls = authority.calls
    result = c.verify_coverage(
        pin, receipt, verifier=authority, clock=clock.ManualClock(USE_S * 10**9)
    )
    if accepted:
        assert result == receipt
    else:
        assert (result.status, result.verdict, result.reason) == (
            "invalid",
            "hold",
            "inconsistent",
        )
    assert authority.calls - calls == int(status == "complete" and accepted)


def test_a_partial_second_lane_cannot_clear_a_failed_first_lane() -> None:
    step = sample("06.g.all-shards")
    first, second = step["reports"]
    first["attempts"][0][2] = "failed"
    first.update(exit=1, report_exit=1)
    second["end"] = None
    expect_hold(step, "unproven", state="pending")
    assert decide(step).failed == {digest("two")}


@pytest.mark.parametrize(
    "fault",
    ["mutate-start", "mutate-approval", "foreign-pin", "remove-issues", "bad-index"],
)
def test_receiver_never_relies_on_the_supplied_verdict(fault: str) -> None:
    step = sample("06.n.optional-covered")
    pin, adapter, authority = prepare(step)
    original = run_source(pin, adapter, authority)
    assert original.verdict == "allow"
    reason = "unverified"
    if fault == "mutate-start":
        changed = replace(original, started_at=clock.utc_stamp((START_S + 1) * 10**9))
    elif fault == "mutate-approval":
        (w,) = original.waivers
        changed = replace(original, waivers=(replace(w, approval=digest("other")),))
    elif fault == "foreign-pin":
        changed = replace(original, binding=replace(pin, revision=digest("other")))
        reason = "binding-mismatch"
    elif fault == "remove-issues":
        changed = replace(original, verdict="hold")
        reason = "inconsistent"
    else:
        first, second = original.attempts
        changed = replace(original, attempts=(replace(first, number=True), second))
        reason = "attempt-sequence"
    assert weak_summary(step, changed) is changed
    got = c.verify_coverage(
        pin, changed, verifier=authority, clock=clock.ManualClock(USE_S * 10**9)
    )
    assert (got.status, got.verdict, got.reason) == ("invalid", "hold", reason)


@pytest.mark.parametrize("receiver", [False, True])
def test_expiry_during_authentication(receiver: bool) -> None:
    step = sample("06.n.optional-covered")
    timer = clock.ManualClock(USE_S * 10**9)
    pin, adapter, authority = prepare(step)

    class Expiring:
        def verify(
            self, binding: c.CoverageBinding, outcome: c.CoverageOutcome, /
        ) -> bool:
            timer.set(step["waivers"][0]["expires_s"] * 10**9)
            return authority.verify(binding, outcome)

    if receiver:
        result = c.verify_coverage(
            pin, run_source(pin, adapter, authority), verifier=Expiring(), clock=timer
        )
    else:
        result = c.check_coverage(
            pin, adapter=adapter, verifier=Expiring(), clock=timer
        )
    assert (result.status, result.verdict, result.reason) == (
        "invalid",
        "hold",
        "expired-waiver",
    )
    assert (result.waived, result.waivers, result.empty_partitions) == (
        frozenset(),
        (),
        (),
    )


@pytest.mark.parametrize(
    "boundary", ["adapter", "reports", "attempts", "clock", "verifier"]
)
@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        (HarnessError("custom_probe"), "custom_probe"),
        (RuntimeError("sensitive content"), "unavailable"),
        (KeyboardInterrupt(), None),
    ],
)
def test_whole_entry_guard(
    boundary: str, fault: BaseException, reason: str | None
) -> None:
    pin, adapter, authority = prepare(sample())
    batch = adapter.batch
    assert batch and batch.reports
    (lane,) = batch.reports

    def broken() -> Iterator[Any]:
        raise fault
        yield

    class BrokenAdapter:
        def read(self, binding: c.CoverageBinding, /) -> c.CoverageBatch:
            raise fault

    class BrokenClock(clock.ManualClock):
        def now_ns(self) -> int:
            raise fault

    if boundary == "reports":
        adapter.batch = replace(batch, reports=broken())
    elif boundary == "attempts":
        adapter.batch = replace(batch, reports=(replace(lane, attempts=broken()),))
    elif boundary == "verifier":
        authority.answer = fault

    def check() -> c.CoverageOutcome:
        return c.check_coverage(
            pin,
            adapter=BrokenAdapter() if boundary == "adapter" else adapter,
            verifier=authority,
            clock=BrokenClock(0)
            if boundary == "clock"
            else clock.ManualClock(USE_S * 10**9),
        )

    if boundary == "clock" and reason is not None:
        reason = "clock_unavailable"
    if reason is None:
        with pytest.raises(KeyboardInterrupt):
            check()
    else:
        # A tolerant boundary would silently certify this same failed read.
        try:
            raise fault
        except Exception:
            fallback = weak_summary(sample())
        assert fallback.verdict == "allow"
        result = check()
        assert (result.status, result.verdict, result.reason) == (
            "invalid",
            "hold",
            reason,
        )
        assert "sensitive content" not in repr(result)
        assert c.verify_coverage(pin, result, verifier=None) == result


def test_malformed_nested_scope_and_outcome_are_guarded() -> None:
    binding, adapter, authority = prepare(sample())
    bad = replace(binding, scope=d.VersionRef.__new__(d.VersionRef))
    assert run_source(bad, adapter, authority).reason == "unavailable"
    got = c.verify_coverage(
        binding, c.CoverageOutcome.__new__(c.CoverageOutcome), verifier=authority
    )
    assert got.reason == "unavailable" and not authority.calls and not adapter.reads


@pytest.mark.parametrize("field", ["arguments", "plugins", "environment", "repository"])
def test_effective_configuration_cannot_drift(field: str) -> None:
    step = sample()
    pin, adapter, authority = prepare(step)
    batch = adapter.batch
    assert batch and batch.invocation
    adapter.batch = replace(
        batch, invocation=replace(batch.invocation, **{field: digest("other")})
    )
    assert weak_summary(step).verdict == "allow"
    result = run_source(pin, adapter, authority)
    assert (result.verdict, result.reason) == ("hold", "binding-mismatch")
    assert not authority.calls


def test_independent_runs_do_not_share_an_index() -> None:
    names = ["06.g.complete", "06.r.mixed-skip", "06.g.all-shards", "06.r.removed"] * 4
    barrier = Barrier(4, timeout=10)

    def read(name: str) -> c.CoverageOutcome:
        step = sample(name)
        barrier.wait()
        return decide(step)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(read, names, timeout=30))
    # A cache keyed only by suite would let concurrent scopes share a verdict.
    partial: dict[str, c.CoverageOutcome] = {}
    reused = [
        partial.setdefault(row.binding.suite, row) for row in results if row.binding
    ]
    assert len(partial) == 1 and len(reused) == len(names)
    assert reused[1].verdict == "allow" and results[1].verdict == "hold"
    assert [r.reason for r in results] == [None, "mixed-skip", None, "removed"] * 4


@dataclass
class Once[T]:
    items: Iterable[T]
    scans: int = 0
    visits: int = 0

    def __iter__(self) -> Iterator[T]:
        self.scans += 1
        assert self.scans == 1, "repeated stream"
        for item in self.items:
            self.visits += 1
            yield item


@dataclass
class Store:
    entries: dict[c.CoverageBinding, c.CoverageBatch]
    reads: int = 0

    def read(self, binding: c.CoverageBinding, /) -> c.CoverageBatch | None:
        self.reads += 1
        return self.entries.get(binding)


def test_instrumentation_detects_rescans_and_per_item_io() -> None:
    stream = Once((1, 2))
    assert tuple(stream) == (1, 2)
    with pytest.raises(AssertionError, match="repeated stream"):
        tuple(stream)
    pin, source, _ = prepare(sample())
    assert source.batch
    store = Store({pin: source.batch})
    for _ in range(1000):
        store.read(pin)
    with pytest.raises(AssertionError, match="per-item"):
        assert store.reads == 1, "per-item"


def measure(
    workers: int, size: int, unrelated: int, attempts: int
) -> tuple[int, int, int]:
    step = dynamic(workers, size)
    if attempts > 1:
        step["retry"].update(plugin=True, history=True)
        step["reports"][0].update(
            ran=attempts,
            attempts=[["case-0", n, "failed"] for n in range(1, attempts)]
            + [["case-0", attempts, "passed"]],
        )
    pin, adapter, authority = prepare(step)
    batch = adapter.batch
    assert batch and batch.reports and batch.shared_selection
    lanes: list[c.ShardReport] = []
    streams: list[Once[c.Attempt]] = []
    for lane in batch.reports:
        assert lane.attempts
        stream = Once(lane.attempts)
        lanes.append(replace(lane, attempts=stream))
        streams.append(stream)
    reports = Once(lanes)
    batch = replace(batch, reports=reports)
    store = Store({replace(pin, run=digest(str(k))): batch for k in range(unrelated)})
    store.entries[pin] = batch
    assert len(store.entries) == unrelated + 1
    gc.collect()
    active = gc.isenabled()
    gc.disable()
    already_tracing = tracemalloc.is_tracing()
    try:
        if not already_tracing:
            tracemalloc.start()
        baseline = tracemalloc.get_traced_memory()[0]
        start = time.process_time_ns()
        result = run_source(pin, store, authority)
        elapsed = time.process_time_ns() - start
        retained, peak = tracemalloc.get_traced_memory()
    finally:
        if not already_tracing:
            tracemalloc.stop()
        if active:
            gc.enable()
    if attempts > 1:
        assert (result.status, result.verdict, result.reason) == (
            "complete",
            "hold",
            "retry-hidden",
        )
        assert result.retried == result.failed == {digest("case-0")}
    else:
        assert (result.status, result.verdict, result.reason) == (
            "complete",
            "allow",
            None,
        )
    assert len(result.executed) == size
    assert reports.scans == store.reads == authority.calls == 1
    assert reports.visits == workers and all(stream.scans == 1 for stream in streams)
    assert sum(stream.visits for stream in streams) == size + attempts - 1
    assert step["dynamic"]["discovered"].visits == size
    assert (
        c.verify_coverage(
            pin, result, verifier=authority, clock=clock.ManualClock(USE_S * 10**9)
        )
        == result
    )
    assert authority.calls == 2 and store.reads == 1
    assert reports.scans == 1 and all(stream.scans == 1 for stream in streams)
    return elapsed, retained - baseline, peak - baseline


@pytest.mark.parametrize(
    ("workers", "size", "unrelated", "attempts"),
    [
        (1, 1, 1, 1),
        (1, 1000, 1, 1),
        (16, 1000, 1, 1),
        (16, 1000, 1000, 1),
        (1, 1, 1, 1000),
    ],
)
def test_one_batch_cost(workers: int, size: int, unrelated: int, attempts: int) -> None:
    # Time and memory are observations. Enforce exact operation counts above,
    # independent of scheduler noise. Measure only the public call, excluding setup.
    enabled = gc.isenabled()
    with (
        patch("builtins.open") as opened,
        patch("socket.socket.connect") as network,
        patch("subprocess.Popen") as child,
        patch("sqlite3.connect") as database,
    ):
        samples = [measure(workers, size, unrelated, attempts) for _ in range(3)]
    assert gc.isenabled() == enabled
    assert not any(m.called for m in (opened, network, child, database))
    print(
        "cost workers",
        workers,
        "cases",
        size,
        "unrelated",
        unrelated,
        "attempts",
        size + attempts - 1,
        "reads 1 verify 1 receiver 1 scans 1 discovery",
        size,
        "external 0 minima (cpu_ns, retained_B, peak_B)",
        tuple(map(min, zip(*samples, strict=True))),
    )


def test_exact_type_calibration_rejects_equal_but_boolean_number() -> None:
    step = sample()
    real = decide(step)
    first, second = real.attempts
    forged = replace(real, attempts=(replace(first, number=True), second))
    assert forged == real and weak_summary(step, forged).verdict == "allow"
    expect_hold(step, "attempt-sequence", receipt=forged)


@pytest.mark.parametrize("name", sorted(ROWS))
def test_matrix_status_is_also_exact(name: str) -> None:
    # Pair the frozen disposition with raw coverage status and the local token.
    step = sample(name)
    result = decide(step)
    expected = ROWS[name].expected[6]
    reason = "removed" if expected.reason in CONTROL.values() else expected.reason
    state = (
        "complete"
        if expected.verdict == "allow" or reason == "retry-hidden"
        else "invalid"
    )
    assert (result.status, result.verdict, result.reason) == (
        state,
        expected.verdict,
        reason,
    )


@pytest.mark.parametrize(
    "fault",
    [
        "unexpected-success",
        "error",
        "xfail",
        "xpass",
        "earlier-skip",
        "missing-history",
    ],
)
def test_neighbors_of_a_real_pass(fault: str) -> None:
    step = sample()
    step["retry"].update(plugin=True, history=True)
    lane = step["reports"][0]
    state = "invalid"
    if fault == "earlier-skip":
        lane["attempts"][1:] = [["two", 1, "skipped"], ["two", 2, "passed"]]
        reason = "mixed-skip"
    elif fault == "missing-history":
        step["retry"]["history"] = False
        state, reason = "pending", "retry-history"
    elif fault == "unexpected-success":
        step["expected_failures"] = ["two"]
        reason = "xpass"
    else:
        lane["attempts"][1][2] = fault
        reason = fault
        if fault == "xpass":
            state = "complete"
    expect_hold(step, reason, state=state)
    step["retry"]["history"] = True
    step["expected_failures"] = []
    lane["attempts"][1:] = [["two", 1, "passed"]]
    result = decide(step)
    assert (result.status, result.verdict, result.reason) == ("complete", "allow", None)


def test_failed_and_retried_case_stays_visible_when_history_is_unproven() -> None:
    step = sample("06.r.retry-hidden")
    step["retry"]["history"] = False
    expect_hold(step, "retry-history", state="pending")
    held = decide(step)
    assert held.failed == held.retried == {digest("one")}
    assert held.issues == ("retry-history", "retry-hidden", "failed")


def test_wrong_type_and_verifier_returning_none_hold() -> None:
    pin, adapter, authority = prepare(sample())
    authority.answer = None
    result = run_source(pin, adapter, authority)
    assert (result.status, result.verdict, result.reason) == (
        "invalid",
        "hold",
        "unverified",
    )
    forged: Any = type("Lookalike", (), {"verdict": "allow", "status": "complete"})()
    assert forged.verdict == "allow"
    result = c.verify_coverage(pin, forged, verifier=authority)
    assert (result.status, result.verdict, result.reason) == (
        "invalid",
        "hold",
        "inconsistent",
    )
    assert authority.calls == 1


def failed_with_exception(empty: bool) -> Data:
    step = sample("06.n.declared-empty" if empty else "06.n.optional-covered")
    lane = step["reports"][0]
    lane["attempts"][0][2] = "failed"
    lane.update(exit=1, report_exit=1)
    if not empty:
        step["plan"]["a"].append("three")
        step["waivers"][0]["alternate"] = "three"
        lane["discovered"].append("three")
        lane["selected"].append("three")
        lane["attempts"].append(["three", 1, "passed"])
        lane["ran"] += 1
    return step


@pytest.mark.parametrize("entry", ["reader", "receiver"])
@pytest.mark.parametrize(
    "reason", ["expired-waiver", "invalid-waiver", "empty-approval", "count-mismatch"]
)
def test_late_refusal_retains_failures(entry: str, reason: str) -> None:
    step = failed_with_exception(reason == "empty-approval")
    clean = decide(step)
    assert (clean.status, clean.verdict, clean.reason) == ("complete", "hold", "failed")
    if entry == "reader":
        if reason == "empty-approval":
            step["empty"][0]["approved_s"] = START_S
        elif reason == "expired-waiver":
            step["waivers"][0]["expires_s"] = USE_S
        elif reason == "invalid-waiver":
            step["waivers"][0]["alternate"] = "one"
        else:
            step["reports"][0]["ran"] += 1
        result = decide(step)
    else:
        if reason == "empty-approval":
            (part,) = clean.empty_partitions
            changed = replace(
                clean,
                empty_partitions=(
                    replace(part, approved_at=clock.utc_stamp(START_S * 10**9)),
                ),
            )
        elif reason == "expired-waiver":
            step["now_s"] = step["waivers"][0]["expires_s"]
            changed = clean
        elif reason == "invalid-waiver":
            (w,) = clean.waivers
            changed = replace(clean, waivers=(replace(w, alternate=digest("one")),))
        else:
            (g,) = clean.gates
            changed = replace(clean, gates=(replace(g, tests_ran=g.tests_ran + 1),))
        result = decide(step, changed)
    assert (result.status, result.verdict, result.reason) == ("invalid", "hold", reason)
    assert result.failed == clean.failed == {digest("one")}
    assert result.attempts == clean.attempts and len(result.gates) == len(clean.gates)
    assert {reason, "failed", "nonzero-exit"} <= set(result.issues)


def test_idle_dynamic_workers_have_no_static_approval() -> None:
    step = dynamic(4, 2)
    assert [gate(row).verdict for row in step["reports"]] == ["ok"] * 4
    result = decide(step)
    assert (result.status, result.verdict, result.reason) == ("complete", "allow", None)
    assert len(result.gates) == 4 and len(result.executed) == 2
    assert not result.empty_partitions and not result.deselected
    assert decide(dynamic(4, 2), result) == result


@pytest.mark.parametrize(
    "fault", ["exit", "misleading-zero", "lost", "unapproved-static", "zero-run"]
)
def test_idle_worker_cannot_supply_a_missing_pass(fault: str) -> None:
    step = dynamic(4, 2)
    if fault == "unapproved-static":
        step = sample("06.n.declared-empty")
        step["empty"] = []
        reason = "empty-approval"
    elif fault == "lost":
        step["reports"][0].update(attempts=[], ran=0, expect_zero=True)
        reason = "partition-mismatch"
    elif fault == "zero-run":
        step["reports"][-1]["expect_zero"] = False
        reason = "empty"
    else:
        step["reports"][-1].update(
            exit=1, report_exit=1, expect_zero=fault == "misleading-zero"
        )
        reason = "unattributed-exit"
    expect_hold(step, reason)


def test_dynamic_flag_is_pinned_and_exact() -> None:
    step = sample()
    original = decide(step)
    assert original.dynamic is False
    expect_hold(step, "unverified", receipt=replace(original, dynamic=True))
    forged: Any = 1
    expect_hold(step, "inconsistent", receipt=replace(original, dynamic=forged))
    assert decide(dynamic(4, 2)).dynamic is True


def test_dynamic_pool_cannot_waive_members_or_static_approvals() -> None:
    step = dynamic(4, 2)
    step["reports"][0]["expect_zero"] = True
    expect_hold(step, "empty-approval")
    step = dynamic(4, 2)
    step["empty"] = sample("06.n.declared-empty")["empty"]
    expect_hold(step, "empty-approval")
    step = dynamic(4, 2)
    step["reports"][0]["ran"] = 2
    expect_hold(step, "count-mismatch")


def test_late_expiry_never_copies_invalid_diagnostics() -> None:
    step = failed_with_exception(False)
    result = decide(step)
    step["now_s"] = step["waivers"][0]["expires_s"]
    forged = replace(result, failed=frozenset({digest("forged")}))
    held = decide(step, forged)
    assert (held.status, held.verdict, held.reason) == (
        "invalid",
        "hold",
        "inconsistent",
    )
    assert not held.attempts and not held.failed and not held.gates


@pytest.mark.parametrize("entry", ["reader", "receiver"])
def test_clock_oserror_uses_shared_code(entry: str) -> None:
    class Broken(clock.ManualClock):
        def now_ns(self) -> int:
            raise OSError("sensitive content")

    pin, adapter, authority = prepare(sample())
    if entry == "reader":
        result = c.check_coverage(
            pin, adapter=adapter, verifier=authority, clock=Broken(0)
        )
    else:
        original = run_source(pin, adapter, authority)
        result = c.verify_coverage(pin, original, verifier=authority, clock=Broken(0))
    assert (result.status, result.verdict, result.reason) == (
        "invalid",
        "hold",
        "clock_unavailable",
    )
    assert "sensitive content" not in repr(result)


def scheduled(workers: int, owners: tuple[int, ...], approved: bool) -> Data:
    step = dynamic(workers, len(owners))
    step["optional"] = ["case-3"]
    if approved:
        (waiver,) = sample("06.n.optional-covered")["waivers"]
        step["waivers"] = [dict(waiver, case_id="case-3", alternate="case-0")]
    for worker, report in enumerate(step["reports"]):
        rows = [
            [f"case-{i}", 1, "skipped" if i == 3 else "passed"]
            for i, owner in enumerate(owners)
            if owner == worker
        ]
        ran = sum(row[2] != "skipped" for row in rows)
        report.update(attempts=rows, ran=ran, expect_zero=ran == 0)
    return step


def candidate(step: Data) -> c.CoverageOutcome:
    """Supply the observed rows directly so a reader refusal cannot mask a receiver bug."""
    pin, _, facts = prepare(step)
    plan = facts.inventory
    expected = frozenset(
        plan.dynamic or (case for part in plan.partitions for case in part.cases)
    )
    skipped = frozenset(a.case_id for a in facts.attempts if a.outcome == "skipped")
    executed = frozenset(a.case_id for a in facts.attempts if a.outcome != "skipped")
    failed = frozenset(a.case_id for a in facts.attempts if a.outcome == "failed")
    return c.CoverageOutcome(
        binding=pin,
        started_at=clock.utc_stamp(START_S * 10**9),
        status="complete",
        verdict="hold" if failed else "allow",
        reason="failed" if failed else None,
        issues=("failed", "nonzero-exit") if failed else (),
        dynamic=plan.dynamic is not None,
        expected=expected,
        required=expected.difference(plan.optional),
        discovered=expected,
        selected=expected,
        executed=executed,
        missing=expected - executed,
        failed=failed,
        skipped=skipped,
        retried=frozenset(a.case_id for a in facts.attempts if a.number > 1),
        xfailed=frozenset(a.case_id for a in facts.attempts if a.outcome == "xfail"),
        waived=frozenset(w.case_id for w in plan.waivers),
        gates=facts.gates,
        attempts=facts.attempts,
        waivers=plan.waivers,
    )


@pytest.mark.parametrize("entry", ["reader", "receiver"])
@pytest.mark.parametrize("approved", [True, False])
@pytest.mark.parametrize("workers", [1, 2, 3])
def test_dynamic_skip_is_independent_of_assignment(
    entry: str, approved: bool, workers: int
) -> None:
    decisions: Counter[tuple[str, str, str | None]] = Counter()
    summaries: set[tuple[frozenset[str], ...]] = set()
    for assignment in product(range(workers), repeat=4):
        step = scheduled(workers, assignment, approved)
        result = decide(step, candidate(step) if entry == "receiver" else None)
        decisions[(result.status, result.verdict, result.reason)] += 1
        summaries.add(
            (
                result.expected,
                result.required,
                result.discovered,
                result.selected,
                result.executed,
                result.missing,
                result.deselected,
                result.skipped,
                result.failed,
                result.errors,
                result.retried,
                result.xfailed,
                result.xpassed,
                result.waived,
            )
        )
    wanted = (
        ("complete", "allow", None) if approved else ("invalid", "hold", "mixed-skip")
    )
    required = frozenset(digest(f"case-{i}") for i in range(3))
    skipped = frozenset({digest("case-3")})
    all_ids = required | skipped
    none = frozenset[str]()
    print("schedules", entry, workers, approved, dict(decisions))
    assert decisions == {wanted: workers**4}
    assert summaries == {
        (
            all_ids,
            required,
            all_ids,
            all_ids,
            required,
            skipped,
            none,
            skipped,
            none,
            none,
            none,
            none,
            none,
            skipped if approved else none,
        )
    }


@pytest.mark.parametrize("entry", ["reader", "receiver"])
@pytest.mark.parametrize("failed", [False, True])
def test_execution_on_dynamic_zero_lane_is_visible(entry: str, failed: bool) -> None:
    step = dynamic(2, 2)
    lane = step["reports"][0]
    if failed:
        lane["attempts"][0][2] = "failed"
        lane.update(exit=1, report_exit=1)
    lane["expect_zero"] = True
    result = decide(step, candidate(step) if entry == "receiver" else None)
    assert (result.status, result.verdict, result.reason) == (
        "invalid",
        "hold",
        "empty-approval",
    )
    assert result.executed == {digest("case-0"), digest("case-1")}
    assert result.failed == ({digest("case-0")} if failed else set())


@pytest.mark.parametrize("entry", ["reader", "receiver"])
def test_missing_assignment_is_not_a_waived_skip(entry: str) -> None:
    step = dynamic(2, 2)
    step["reports"][0].update(attempts=[], ran=0, expect_zero=True)
    expect_hold(
        step,
        "partition-mismatch",
        receipt=candidate(step) if entry == "receiver" else None,
    )


@pytest.mark.parametrize("entry", ["reader", "receiver"])
def test_static_only_skip_still_needs_a_productive_lane(entry: str) -> None:
    step = sample("06.g.all-shards")
    step.update(optional=["two"], waivers=sample("06.n.optional-covered")["waivers"])
    step["reports"][0].update(attempts=[["two", 1, "skipped"]], ran=0)
    assert gate(step["reports"][0]).verdict == "ZERO-RUN"
    expect_hold(step, "empty", receipt=candidate(step) if entry == "receiver" else None)


@pytest.mark.parametrize("entry", ["reader", "receiver"])
@pytest.mark.parametrize("pool", [False, True])
@pytest.mark.parametrize(
    ("first", "second", "reason"),
    [
        ("xfail", "passed", "xpass"),
        ("passed", "xfail", "xpass"),
        ("passed", "passed", "attempt-sequence"),
        ("xfail", "xfail", "attempt-sequence"),
        ("skipped", "skipped", "attempt-sequence"),
    ],
)
def test_repeated_case_cannot_pass(
    entry: str, pool: bool, first: str, second: str, reason: str
) -> None:
    step = scheduled(2, (0, 1, 0, 1), True) if pool else sample("06.n.optional-covered")
    step["retry"].update(plugin=True, history=True)
    lane = step["reports"][-1]
    if first != "skipped" and not pool:
        # Keep the waiver's alternate a separate, clean passing case.
        step["plan"]["a"].append("three")
        lane["discovered"].append("three")
        lane["selected"].append("three")
        lane["attempts"].append(["three", 1, "passed"])
    index = 0 if pool and first != "skipped" else -1
    case = lane["attempts"][index][0]
    if "xfail" in (first, second):
        step["expected_failures"] = [case]
    lane["attempts"][index] = [case, 1, first]
    lane["attempts"].append([case, 2, second])
    lane["ran"] = sum(row[2] != "skipped" for row in lane["attempts"])
    receipt = candidate(step) if entry == "receiver" else None
    result = decide(step, receipt)
    assert (result.status, result.verdict, result.reason) == ("invalid", "hold", reason)
    assert result.retried == {digest(case)}
    assert (result.waived, result.waivers) == (frozenset(), ())


@pytest.mark.parametrize("retries", [False, True])
def test_explicit_incomplete_history_overrides_configuration(retries: bool) -> None:
    step = sample()
    step["retry"].update(plugin=retries, history=False)
    expect_hold(step, "retry-history", state="pending")
    step["retry"]["history"] = None
    if retries:
        expect_hold(step, "retry-history", state="pending")
    else:
        assert decide(step).verdict == "allow"


def test_strict_xpass_accounts_for_its_own_exit() -> None:
    step = sample("06.g.all-shards")
    strict, other = step["reports"]
    step["expected_failures"] = ["two"]
    strict["attempts"][0][2] = "xpass"
    strict.update(exit=1, report_exit=1)
    result = decide(step)
    assert (result.status, result.verdict, result.reason) == (
        "complete",
        "hold",
        "xpass",
    )
    assert result.issues == ("xpass", "nonzero-exit")
    assert result.xpassed == {digest("two")}
    other.update(exit=1, report_exit=1)
    expect_hold(step, "unattributed-exit")


@pytest.mark.parametrize("entry", ["reader", "receiver"])
@pytest.mark.parametrize("empty", [False, True])
@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (None, "unproven"),
        (False, "unverified"),
        (1, "unverified"),
        (HarnessError("custom_probe"), "custom_probe"),
        (RuntimeError("sensitive content"), "unavailable"),
    ],
)
def test_failed_authentication_keeps_diagnostics_only(
    entry: str, empty: bool, answer: object, reason: str
) -> None:
    step = failed_with_exception(empty)
    original = decide(step)
    assert original.empty_partitions if empty else original.waived and original.waivers
    step["verifier"] = answer
    held = decide(step, original if entry == "receiver" else None)
    state = "pending" if answer is None else "invalid"
    assert (held.status, held.verdict, held.reason) == (state, "hold", reason)
    assert held.failed == original.failed == {digest("one")}
    assert held.issues == (reason, "failed", "nonzero-exit")
    assert (held.waived, held.waivers, held.empty_partitions) == (frozenset(), (), ())
    pin, _, authority = prepare(step)
    assert c.verify_coverage(pin, held, verifier=authority) == held
    assert not authority.calls


@pytest.mark.parametrize("pending", [False, True])
@pytest.mark.parametrize(
    "field",
    [
        "executed",
        "missing",
        "skipped",
        "failed",
        "errors",
        "retried",
        "xfailed",
        "xpassed",
        "waived",
        "waivers",
        "empty_partitions",
        "bare",
        "unknown",
        "secondary",
        "invented-failure",
    ],
)
def test_refusal_cannot_smuggle_diagnostics(pending: bool, field: str) -> None:
    step = sample("06.g.all-shards")
    first, second = step["reports"]
    first["attempts"][0][2] = "failed"
    first.update(exit=1, report_exit=1)
    second["end"] = None if pending else False
    pin, adapter, authority = prepare(step)
    original = run_source(pin, adapter, authority)
    assert original.reason == ("unproven" if pending else "truncated")
    assert original.failed == {digest("two")} and len(original.gates) == 2
    assert c.verify_coverage(pin, original, verifier=authority) == original
    if field in {"waivers", "empty_partitions"}:
        changed = replace(original, **{field: ("untrusted",)})
    elif field in {"bare", "unknown"}:
        code = "invented" if field == "bare" else "new-domain-token"
        changed = replace(original, reason=code, issues=(code,))
    elif field in {"secondary", "invented-failure"}:
        extra = "new-domain-token" if field == "secondary" else "error"
        changed = replace(original, issues=(*original.issues, extra))
    else:
        group = getattr(original, field)
        changed = replace(
            original,
            **{field: frozenset() if group else frozenset({digest("phantom")})},
        )
    assert weak_summary(step, changed) is changed
    held = c.verify_coverage(pin, changed, verifier=authority)
    assert (held.status, held.verdict, held.reason) == (
        "invalid",
        "hold",
        "inconsistent",
    )
    assert (held.waived, held.waivers, held.empty_partitions) == (frozenset(), (), ())
    assert "untrusted" not in repr(held) and digest("phantom") not in repr(held)
    assert not authority.calls


def test_empty_refusal_cannot_claim_phantom_failure() -> None:
    pin, adapter, authority = prepare(sample())
    original = run_source(pin, Source(None), authority)
    assert c.verify_coverage(pin, original, verifier=None) == original
    forged = replace(original, failed=frozenset({digest("phantom")}))
    held = c.verify_coverage(pin, forged, verifier=authority)
    assert (held.status, held.reason, held.failed) == (
        "invalid",
        "inconsistent",
        frozenset(),
    )
    assert adapter.reads == authority.calls == 0
