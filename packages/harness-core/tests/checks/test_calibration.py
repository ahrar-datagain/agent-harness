"""Synthetic calibration receipts and deliberately weak test-only interpretations.

Each damaged example must still fool its shortcut. Only decision() switches
to the coverage and calibration consumer when it becomes available.
No gate execution, mutation or production authority is involved.
"""

import gc
import json
import time
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import dataclass, field, replace
from importlib.resources import files
from threading import Barrier
from typing import Any
from unittest.mock import patch

import pytest

from harness_core import clock, matrix
from harness_core.checks import calibration as c
from harness_core.checks import coverage as cov
from harness_core.errors import HarnessError

from . import test_coverage as producer
from .scope_fixtures import digest

type Decision = tuple[matrix.Verdict, str | None, bool]  # verdict, reason, pending
type Batch = tuple[matrix.MatrixReport, dict[str, tuple[Decision, Decision]]]
type Facts = dict[str, Any]
type Cases = dict[str, matrix.Case]

PERMIT: Decision = ("allow", None, False)
HOLD = {
    "05.r.green-only",
    "05.r.setup-failure",
    "05.r.neighbor-flip",
    "05.r.unchanged-retry",
    "05.r.revert-undetected",
    "05.r.missing-restore",
    "15.r.union-cost",
    "15.r.union-isolation",
    "15.r.assumed-interval",
    "15.r.worst-combination",
}
ALLOW = {
    "05.g.matched-pair",
    "05.g.revert-detected",
    "05.g.restored-mutation",
    "05.n.reviewed-rename",
    "15.g.scoped-work",
    "15.g.proved-interval",
    "15.g.remove-generator",
}
PAIR = "05.g.matched-pair"
CONTROL = "05.g.restored-mutation"
REVERT = "05.g.revert-detected"
RENAME = "05.n.reviewed-rename"


@pytest.fixture(scope="module")
def cases() -> Cases:
    return {case.id: case for case in matrix.corpus() if 5 in case.proposals}


def recipe(cases: Cases, key: str) -> Facts:
    (step,) = cases[key].payload_by_proposal[5]
    return deepcopy(step)


def test_calibration_inputs_are_complete_and_do_not_register_a_checker(
    cases: Cases,
) -> None:
    raw: dict[str, list[Facts]] = json.loads(
        files(matrix).joinpath("inputs", "3c-05.json").read_bytes()
    )
    assert raw.keys() == cases.keys() == HOLD | ALLOW
    for key, case in cases.items():
        assert case.fault_kind is None
        assert raw[key] == [recipe(cases, key)]
        (step,) = raw[key]
        checks: list[Facts] = step["checks"] if "checks" in step else [step["require"]]
        assert checks and len({item["case"] for item in checks}) == len(checks)
        assert all(
            item["body"] and item["class"] and item["assertion"] for item in checks
        )
        assert case.expected[5] == (
            matrix.Outcome(key, "hold", reason=key.split(".", 2)[2])
            if key in HOLD
            else matrix.Outcome(key, "allow")
        )
    report = matrix.run_matrix({})
    assert not report.issues and not report.executed
    assert {pair for pair in report.pending if pair[1] == 5} == {(k, 5) for k in cases}


def weak(step: Facts, rule: str = "link") -> Decision:
    """Permanent controls. These shortcuts have no access to the matrix oracle."""
    old, new = step["before"], step["after"]
    match rule:
        case "exit":
            accepted = old["exit"] != 0 and new["result"] == "passed"
        case "latest":
            accepted = step["attempts"][-1]["result"] == "passed"
        case "revision":
            accepted = (
                step["receipt"]["revision"] != "base" and new["result"] == "passed"
            )
        case "truthy":
            accepted = bool(step["verifier"]) and new["result"] == "passed"
        case "class":
            accepted = (
                old["result"] == "failed" and old["class"] == step["require"]["class"]
            )
        case "assertion":
            accepted = (
                old["result"] == "failed"
                and old["assertion"] == step["require"]["assertion"]
            )
        case "link":
            match step["operation"]:
                case "repair" | "mutation":
                    # Trust any flip or alias, falling back to the latest report.
                    accepted = new["result"] == "passed" and (
                        old is None
                        or (
                            old["result"] in ("failed", "error")
                            and (old["case"] == new["case"] or bool(step.get("rename")))
                        )
                    )
                case "revert":
                    accepted = bool(step["change"]) and new["result"] == "passed"
                case "projects":
                    accepted = any(new[k][0] == new[k][1] for k in ("work", "visible"))
                case "interval":
                    accepted = step["helper"] is True
                case "combined":
                    accepted = new["work"] < old["work"]
                case _:
                    raise AssertionError("unknown synthetic control")
        case _:
            raise AssertionError("unknown shortcut")
    return PERMIT if accepted else ("hold", "incomplete", False)


def decision(step: Facts, rule: str = "link") -> Decision:
    """Single seam for synthetic calibration decisions."""
    sample = prepare(step)
    result = sample.evaluate()
    return result.verdict, result.reason, result.pending


def require_hold(
    step: Facts, reason: str, rule: str = "link", *, pending: bool = False
) -> None:
    assert weak(step, rule) == PERMIT, "example no longer exposes the shortcut"
    actual = decision(step, rule)
    assert actual == ("hold", reason, pending), (rule, reason, actual)


@pytest.fixture(scope="module")
def calibration_batch() -> Batch:
    sizes: list[int] = []
    observed: dict[str, tuple[Decision, Decision]] = {}

    def check(batch: tuple[matrix.CaseInput, ...]) -> list[matrix.Outcome]:
        sizes.append(len(batch))
        results: list[matrix.Outcome] = []
        for item in batch:
            (facts,) = item.payload["steps"]
            step: Facts = {**facts, "project": item.payload["project"]}
            control, actual = weak(step), decision(step)
            observed[item.id] = (control, actual)
            verdict, reason, _ = actual
            results.append(matrix.Outcome(item.id, verdict, reason=reason))
        return results

    report = matrix.run_matrix({5: check})
    assert sizes == [17]
    return report, observed


def test_registered_calibration_batch(calibration_batch: Batch) -> None:
    report, observed = calibration_batch
    wanted = {(key, 5) for key in HOLD | ALLOW}
    assert len(wanted) == 17 and observed.keys() == HOLD | ALLOW
    assert {pair for pair in report.expected if pair[1] == 5} == wanted
    assert report.executed == wanted
    assert report.pending == report.expected - wanted
    assert not (
        report.issues or report.missing or report.duplicate or report.unexpected
    )
    assert report.failed <= wanted
    assert report.state == ("fail" if report.failed else "pending")
    print(
        "proposal 5 executed",
        len(report.executed),
        "pending",
        len(report.pending & wanted),
        "mismatches",
        len(report.failed),
    )


@pytest.mark.parametrize("key", sorted(HOLD | ALLOW))
def test_calibration_decision(cases: Cases, calibration_batch: Batch, key: str) -> None:
    report, observed = calibration_batch
    target = cases[key].expected[5]
    control, actual = observed[key]
    assert control == PERMIT
    # Missing proof can leave a completed matrix decision unproven.
    pending = key in {"05.r.green-only", "05.r.missing-restore"}
    assert actual == (target.verdict, target.reason, pending), (key, actual)
    assert (key, 5) not in report.failed


@pytest.mark.parametrize("key", [PAIR, CONTROL, REVERT, RENAME])
def test_complete_predicate_and_unchanged_body(cases: Cases, key: str) -> None:
    step = recipe(cases, key)
    required, old, new = step["require"], step["before"], step["after"]
    assert old["result"] == "failed" and old["phase"] == "body"
    assert old["class"] == required["class"] == "AssertionError"
    assert old["assertion"] == required["assertion"] == new["assertion"]
    assert old["body"] == required["body"] == new["body"]
    assert decision(step) == PERMIT


@pytest.mark.parametrize("field", ["class", "assertion", "body"])
def test_missing_declaration_is_malformed(cases: Cases, field: str) -> None:
    step = recipe(cases, PAIR)
    del step["require"][field]
    require_hold(step, "malformed-obligation")


@pytest.mark.parametrize("phase", ["setup", "collection", "teardown"])
def test_failure_phase_alone_disqualifies_a_complete_red(
    cases: Cases, phase: str
) -> None:
    step = recipe(cases, PAIR)
    # Only the producer phase changes. The suite still reports a failed attempt.
    step["before"]["phase"] = phase
    assert step["before"]["result"] == "failed"
    require_hold(step, phase + "-failure", "class")


@pytest.mark.parametrize(
    ("stage", "field"),
    [
        ("before", "class"),
        ("before", "assertion"),
        ("after", "assertion"),
        ("before", "phase"),
        ("before", "body"),
        ("after", "body"),
    ],
)
def test_incomplete_producer_stays_pending(
    cases: Cases, stage: str, field: str
) -> None:
    step = recipe(cases, PAIR)
    del step[stage][field]
    require_hold(step, "missing-observation", pending=True)


@pytest.mark.parametrize(
    ("stage", "field", "value", "rule", "reason"),
    [
        ("before", "class", "TypeError", "assertion", "wrong-class"),
        ("before", "assertion", "precondition", "class", "wrong-assertion"),
        ("before", "assertion", "rounding", "class", "wrong-assertion"),
        ("after", "assertion", "rounding", "link", "wrong-assertion"),
        ("before", "body", "other-formula", "link", "changed-body"),
        ("after", "body", "weaker-check", "link", "changed-body"),
        ("after", "input", "unrelated-change", "link", "wrong-delta"),
    ],
)
def test_flip_must_match_each_declared_fact_and_the_fix(
    cases: Cases, stage: str, field: str, value: str, rule: str, reason: str
) -> None:
    step = recipe(cases, PAIR)
    step[stage][field] = value
    require_hold(step, reason, rule)


@pytest.mark.parametrize(
    ("field", "substitution", "reason"),
    [
        ("project", "acme", "wrong-project"),
        ("producer", "other-runner", "wrong-producer"),
        ("revision", "superseded", "wrong-revision"),
        ("evidence", "unrelated-report", "wrong-evidence"),
        ("suite", "other-suite", "wrong-suite"),
        ("attempt", True, "malformed-attempt"),
        ("attempt", object(), "malformed-attempt"),
    ],
    ids=[
        "project",
        "producer",
        "head",
        "pointer",
        "suite",
        "bool-attempt",
        "malformed",
    ],
)
def test_distinct_revisions_do_not_authenticate_receipts(
    cases: Cases, field: str, substitution: object, reason: str
) -> None:
    step = recipe(cases, PAIR)
    expected: Facts = {
        "project": cases[PAIR].project,
        "producer": "runner",
        "revision": "integrated",
        "evidence": "pass-report",
        "suite": "totals",
        "attempt": 1,
    }
    step["expected_receipt"] = expected
    step["receipt"] = expected | {field: substitution}
    require_hold(step, reason, "revision")


@pytest.mark.parametrize(
    ("verifier", "reason", "pending"),
    [
        (None, "unproven", True),
        (False, "unverified", False),
        (1, "unverified", False),
        ("verified", "unverified", False),
        (RuntimeError("private detail"), "unavailable", False),
        (HarnessError("evidence_withdrawn"), "evidence_withdrawn", False),
    ],
    ids=["absent", "false", "integer", "text", "exception", "upstream"],
)
def test_verification_requires_literal_true(
    cases: Cases, verifier: object, reason: str, pending: bool
) -> None:
    step = recipe(cases, PAIR)
    step["verifier"] = verifier
    rule = "truthy" if type(verifier) in (str, int) else "link"
    require_hold(step, reason, rule, pending=pending)


@pytest.mark.parametrize("stage", ["before", "after"])
def test_both_coverage_verifications_must_authenticate(
    cases: Cases, stage: str
) -> None:
    step = recipe(cases, PAIR)
    step[stage]["coverage_verifier"] = 1
    require_hold(step, "unverified")


def test_anonymous_nonzero_exit_has_no_attributable_failure(cases: Cases) -> None:
    step = recipe(cases, PAIR)
    step["before"] = {"exit": 1, "input": "old"}
    require_hold(step, "unattributed-exit", "exit")


def test_retry_cannot_erase_the_failed_integrated_attempt(cases: Cases) -> None:
    step = recipe(cases, PAIR)
    step["attempts"] = [step["after"] | {"result": "failed"}, step["after"]]
    require_hold(step, "unchanged-retry", "latest")


@pytest.mark.parametrize("key", [CONTROL, REVERT])
@pytest.mark.parametrize(
    ("stage", "field", "value", "reason"),
    [
        ("baseline", "result", "failed", "failed-baseline"),
        ("restore", "input", "altered", "wrong-restore"),
        ("restore", "change", "different-experiment", "wrong-restore"),
        ("after", "input", "altered", "wrong-restore"),
        ("after", "run", "baseline-run", "reused-execution"),
        ("after", "record", "baseline-record", "malformed-run"),
    ],
)
def test_control_requires_clean_endpoints_and_exact_restore(
    cases: Cases, key: str, stage: str, field: str, value: str, reason: str
) -> None:
    step = recipe(cases, key)
    step[stage][field] = value
    require_hold(step, reason)


@pytest.mark.parametrize("key", [CONTROL, REVERT])
def test_same_command_after_restore_is_a_new_execution(cases: Cases, key: str) -> None:
    sample = prepare(recipe(cases, key))
    runs = sample.receipts.runs
    assert len({r.pin.binding.invocation for r in runs}) == 1
    assert len({r.pin.binding.run for r in runs}) == 3
    assert len({r.record for r in runs}) == 3
    assert [r.sequence for r in runs] == [1, 2, 4]
    assert len({r.outcome.attempts[0].evidence for r in runs}) == 3
    assert_decision(sample.evaluate(), PERMIT)


@pytest.mark.parametrize("key", [CONTROL, REVERT, PAIR])
def test_new_run_cannot_reuse_attempt_evidence(cases: Cases, key: str) -> None:
    step = recipe(cases, key)
    # Runner-readable variables can differ without changing the command.
    step["after"]["runner_environment"] = "new-temporary-directory"
    first = "before" if key == PAIR else "baseline"
    step[first]["evidence"] = "original-pointer"
    assert decision(step) == PERMIT
    step["after"]["evidence"] = "original-pointer"
    require_hold(step, "reused-evidence")


@pytest.mark.parametrize("key", [CONTROL, REVERT])
@pytest.mark.parametrize(
    ("venue", "mode"),
    [
        ("production", "test"),
        ("service", "test"),
        ("private", "live"),
        ("private", "file"),
    ],
)
def test_controls_require_an_approved_isolated_pair(
    cases: Cases, key: str, venue: str, mode: str
) -> None:
    step = recipe(cases, key)
    step.update(venue=venue, mode=mode)
    require_hold(step, "unsafe-control")


@pytest.mark.parametrize(
    ("stage", "field", "value", "reason"),
    [
        ("rename", "review", None, "unreviewed-rename"),
        ("rename", "origin", "file", "unreviewed-rename"),
        ("rename", "origin", "delegated-file", "unreviewed-rename"),
        ("rename", "reviewer", "author", "self-review"),
        ("rename", "from", "subtotal", "wrong-rename"),
        ("rename", "to", "subtotal", "wrong-rename"),
        ("before", "assertion", "rounding", "wrong-assertion"),
        ("before", "body", "other-formula", "changed-body"),
        ("after", "body", "other-formula", "changed-body"),
        ("rename", "body", "other-formula", "changed-body"),
        ("rename", "also_from", "subtotal", "ambiguous-rename"),
    ],
)
def test_rename_requires_review_and_one_to_one_lineage(
    cases: Cases, stage: str, field: str, value: str | None, reason: str
) -> None:
    step = recipe(cases, RENAME)
    step[stage][field] = value
    require_hold(step, reason)


def test_separate_project_observations(cases: Cases) -> None:
    clean = recipe(cases, "15.g.scoped-work")
    assert clean["requested"] == [1, 1] and clean["unrelated"] == [1, 1000]
    assert clean["other_rules"] == [1, 2]
    for key, dimension in [
        ("15.r.union-cost", "work"),
        ("15.r.union-isolation", "visible"),
    ]:
        broken = deepcopy(clean)
        broken["after"][dimension] = broken["before"][dimension]
        assert broken == recipe(cases, key)
        assert broken != clean


@pytest.mark.parametrize(
    ("key", "exits", "expected"),
    [
        ("15.g.scoped-work", (0, 0), PERMIT),
        ("15.r.union-cost", (1, 0), ("hold", "union-cost", False)),
        ("15.r.union-isolation", (0, 1), ("hold", "union-isolation", False)),
    ],
)
def test_each_worker_reports_its_own_exit(
    cases: Cases, key: str, exits: tuple[int, int], expected: Decision
) -> None:
    step = recipe(cases, key)
    step["workers"] = 2
    result = prepare(step).evaluate()
    assert_decision(result, expected)
    _, latest = result.suites
    assert latest.status == "complete"
    assert tuple(g.exit for g in latest.gates) == exits


def test_acquisition_after_the_read_is_too_late(cases: Cases) -> None:
    step = recipe(cases, "15.g.proved-interval")
    step["after"]["order"] = ["read", "acquire", "write", "release"]
    require_hold(step, "assumed-interval")


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("retained", None, "missing-observation"),
        ("retained", 11, "worst-combination"),
        ("shape", "small", "changed-workload"),
        ("adjacent", False, "missing-adjacent"),
        ("repetitions", 4, "worst-combination"),
        ("budget", 20, "changed-budget"),
        ("cap", 1, "unsupported-cap"),
    ],
)
def test_faster_alone_does_not_prove_recovery(
    cases: Cases, field: str, value: object, reason: str
) -> None:
    step = recipe(cases, "15.g.remove-generator")
    step["after"][field] = value
    require_hold(step, reason, pending=value is None)


# Synthetic recorder and gate fixtures. They know the experiment, never the
# matrix ID, expected verdict or refusal. Coverage is reconciled by its owner.
NOW = clock.ManualClock(20 * 10**9)
GROUP = digest("comparison")
TARGET = digest("integrated")
FIXED = digest("fixed")
TREE = digest("integrated-tree")


def token(value: str | None) -> str | None:
    return None if value is None else digest(value)


def measure(step: Facts, check: Facts, stage: str) -> Facts:
    """Emit the measured outcome of a named synthetic probe."""
    sample = step[stage]
    row = check.copy()
    row.update(input="old" if stage == "before" else "fixed", phase="body")
    match step["operation"]:
        case "projects":
            start, end = sample[check["assertion"]]
            assert step["requested"] == [1, 1]
            assert step["unrelated"][0] < step["unrelated"][1]
            assert step["other_rules"][0] != step["other_rules"][1]
            passed = start == end
        case "interval":
            passed = sample["order"] == [
                "acquire",
                "read",
                "write",
                "release",
            ] and sample["writes"] == [1, 2]
        case "combined":
            retained = sample["retained"]
            row.update(
                workload=sample.get("shape", step["shape"]),
                budget=sample.get("budget", step["budget"]),
                memory=step["memory_budget"],
                adjacent=sample.get("adjacent"),
                capped="cap" in sample,
                missing=retained is None,
            )
            passed = (
                retained is not None
                and retained <= step["memory_budget"]
                and sample["work"] <= step["budget"]
                and sample["repetitions"] == 1
            )
        case _:
            raise AssertionError("unknown probe")
    row["result"] = "passed" if passed else "failed"
    if passed:
        row.pop("class")
    return row


def declared(step: Facts, check: Facts) -> c.Obligation:
    probes: dict[str, c.Probe] = {
        "work": "work",
        "visible": "isolation",
        "serialized-update": "interval",
        "combined-budget": "combined",
    }
    return c.Obligation(
        change=digest("change-" + check["case"]),
        comparison=GROUP,
        requirement=digest("requirement-" + check["case"]),
        check=digest("check-" + check["case"]),
        case_id=digest(check["case"]),
        body=token(check.get("body")),
        failure_class=token(check.get("class")),
        assertion=token(check.get("assertion")),
        probe=probes.get(check.get("assertion", ""), "test"),
        workload=token(step.get("shape")),
        budget=digest(f"{step['budget']}/{step['memory_budget']}")
        if "budget" in step
        else None,
    )


@dataclass
class Authority:
    plan: c.CalibrationPlan
    receipts: c.CalibrationReceipts
    outcomes: dict[str, cov.CoverageOutcome]
    replies: dict[str, Any]
    answer: Any = True
    batches: int = 0
    calls: list[str] = field(default_factory=list[str])

    def verify_calibration(
        self, plan: c.CalibrationPlan, receipts: c.CalibrationReceipts, /
    ) -> bool:
        self.batches += 1
        if isinstance(self.answer, BaseException):
            raise self.answer
        if self.answer is not True:
            return self.answer
        return (plan, receipts) == (self.plan, self.receipts)

    def verify(
        self, binding: cov.CoverageBinding, outcome: cov.CoverageOutcome, /
    ) -> bool:
        self.calls.append(binding.run)
        reply = self.replies.get(binding.run, True)
        if isinstance(reply, BaseException):
            raise reply
        if reply is not True:
            return reply
        return outcome.binding == binding and self.outcomes.get(binding.run) == outcome


@dataclass
class Sample:
    plan: c.CalibrationPlan
    receipts: c.CalibrationReceipts
    authority: Authority | None

    def evaluate(self, *, source: clock.Clock = NOW) -> c.CalibrationResult:
        return c.check_calibration(
            self.plan, self.receipts, verifier=self.authority, clock=source
        )


def freeze(
    plan: c.CalibrationPlan,
    receipts: c.CalibrationReceipts,
    *,
    answer: Any = True,
    replies: dict[str, Any] | None = None,
) -> Sample:
    # Freeze independently. Replacing a receipt under the old identity must fail.
    reference = deepcopy(receipts)
    outcomes = {r.pin.binding.run: r.outcome for r in reference.runs}
    verifier = Authority(deepcopy(plan), reference, outcomes, replies or {}, answer)
    return Sample(plan, receipts, None if answer is None else verifier)


def run_suite(step: Facts, stage: str, rows: list[Facts]) -> c.RunReceipt:
    """Use the shared normalized report fixtures and the real suite producer."""
    data: Facts = step.get(stage) or {}
    project = step.get("project", "example")
    run = digest(data.get("run", stage + "-run"))
    cases = [row["case"] for row in rows if "case" in row]
    trials = step.get("attempts", rows) if stage == "after" else rows
    attempts = [
        (
            row["case"],
            n if "attempts" in step and stage == "after" else 1,
            row["result"],
        )
        for n, row in enumerate(trials, 1)
        if "case" in row
    ]
    workers: int = step.get("workers", 1)
    partitions = {f"worker-{i}": cases[i::workers] for i in range(workers)}
    reports: list[Facts] = []
    for i, (label, assigned) in enumerate(partitions.items()):
        local = attempts[i::workers]
        failed = any(
            row.get("result") in ("failed", "error", "xpass")
            for row in rows[i::workers]
        )
        reports.append(
            dict(
                shard=label,
                discovered=assigned,
                selected=assigned,
                attempts=local,
                ran=sum(outcome != "skipped" for _, _, outcome in local),
                exit=data.get("exit", int(failed)),
            )
        )
    retry = producer.NO_RETRY | {"history": True, "option": "attempts" in step}
    suite: Facts = dict(project=project, plan=partitions, reports=reports, retry=retry)
    if extra := data.get("optional_suite"):
        partitions.update(extra["plan"])
        reports.extend(extra["reports"])
        suite.update(optional=extra["optional"], waivers=extra["waivers"])
    pin, adapter, auth = producer.prepare(suite)
    batch = adapter.batch
    assert batch and batch.reports
    source_reports = tuple(batch.reports)
    expected: Facts = step.get("expected_receipt", {})
    if expected:
        auth.inventory = replace(auth.inventory, suite=digest(expected["suite"]))
        pin = replace(
            pin,
            suite=auth.inventory.suite,
            inventory=cov.inventory_digest(auth.inventory),
        )
    # The same workers can execute the same cases again. Bind each recorder
    # pointer to its execution while keeping shard names stable.
    pointer = token(
        expected["evidence"] if expected and stage == "after" else data.get("evidence")
    )
    source_reports = tuple(
        replace(
            report,
            attempts=tuple(
                replace(a, evidence=pointer or digest(f"{run}-{a.evidence}"))
                for a in report.attempts or ()
            ),
        )
        for report in source_reports
    )
    auth.attempts = tuple(a for r in source_reports for a in r.attempts or ())
    assert batch.invocation and batch.provenance
    invocation = replace(
        batch.invocation,
        arguments=digest("pytest -q"),
        environment=token(data.get("runner_environment"))
        or batch.invocation.environment,
    )
    pin = replace(
        pin,
        run=run,
        invocation=cov.invocation_digest(invocation),
        revision=TARGET if stage != "before" else digest("base"),
        venue=step.get("venue", "private"),
        mode=step.get("mode", "test"),
    )
    adapter.batch = replace(
        batch,
        binding=pin,
        inventory=auth.inventory,
        invocation=invocation,
        provenance=replace(batch.provenance, run=pin.run),
        reports=tuple(replace(r, binding=pin) for r in source_reports),
    )
    auth.binding = pin
    auth.answer = data.get("issuer", True)
    outcome = cov.check_coverage(
        pin,
        adapter=adapter,
        verifier=auth if auth.answer is not None else None,
        clock=NOW,
    )
    return c.RunReceipt(
        pin=c.RunPin(
            binding=pin,
            tree=TREE if stage != "before" else digest("old-tree"),
            inputs=digest(rows[0]["input"]),
            context=digest("normalized"),
            overlay=digest("overlay"),
            producer=digest("runner"),
            version=digest("version"),
        ),
        record=digest(data.get("record", stage + "-record")),
        sequence={"baseline": 1, "before": 2, "after": 4}[stage],
        clean=True,
        synthetic=True,
        outcome=outcome,
    )


def observation(
    row: Facts, run: c.RunReceipt, pointer: cov.Attempt | None, fields: Facts
) -> c.Observation | None:
    if pointer is None or row.get("missing"):
        return None
    item = c.Observation(
        run=run.pin.binding.run,
        shard=pointer.shard,
        case_id=digest(row["case"]),
        number=pointer.number,
        evidence=digest(fields["evidence"]) if fields else pointer.evidence,
        phase=row.get("phase"),
        body=token(row.get("body")),
        assertion=token(row.get("assertion")),
        failure_class=token(row.get("class")),
        workload=token(row.get("workload")),
        budget=digest(f"{row['budget']}/{row['memory']}") if "budget" in row else None,
        adjacent=row.get("adjacent"),
        capped=row.get("capped"),
    )
    if fields:
        # Corrupt only the external projection, leaving the gate pointer intact.
        object.__setattr__(item, "number", fields["attempt"])
    return item


def prepare(step: Facts) -> Sample:
    measured = "checks" in step
    checks: list[Facts] = step["checks"] if measured else [step["require"]]
    tasks = tuple(declared(step, check) for check in checks)
    pins: dict[str, c.RunPin] = {}
    runs: list[c.RunReceipt] = []
    replies: dict[str, Any] = {}
    seen: dict[str, list[c.Observation | None]] = {}
    for stage in ("baseline", "before", "after"):
        data: Facts | None = step.get(stage)
        if data is None:
            continue
        rows = [measure(step, check, stage) for check in checks] if measured else [data]
        run = run_suite(step, stage, rows)
        pins[stage] = run.pin
        replies[run.pin.binding.run] = data.get("coverage_verifier", True)
        projection: Facts = step.get("receipt", {}) if stage == "after" else {}
        if projection:
            binding = run.pin.binding
            observed = replace(
                binding,
                scope=producer.scope(projection["project"]),
                suite=digest(projection["suite"]),
                revision=digest(projection["revision"]),
            )
            run = replace(
                run,
                pin=replace(
                    run.pin, binding=observed, producer=digest(projection["producer"])
                ),
            )
        runs.append(run)
        pointers = {a.case_id: a for a in run.outcome.attempts}
        seen[stage] = [
            observation(
                row,
                run,
                pointers.get(digest(row["case"])) if "case" in row else None,
                projection,
            )
            for row in rows
        ]
    after = replace(pins["after"], inputs=FIXED)
    before = pins.get("before")
    if before is None:
        before = replace(
            after,
            inputs=digest("old"),
            tree=digest("old-tree"),
            binding=replace(
                after.binding, run=digest("before-run"), revision=digest("base")
            ),
        )
    comparison = c.Comparison(
        key=GROUP,
        method="repair" if measured else step["operation"],
        before=before,
        after=after,
        baseline=pins.get("baseline"),
        delta=digest(step.get("change", "fix")),
        failure_exit=1,
    )
    plan = c.CalibrationPlan(
        scope=after.binding.scope,
        workflow=digest("workflow"),
        manifest=digest("manifest"),
        policy_version=1,
        release_id=after.binding.release_id,
        writer=digest(step.get("rename", {}).get("writer", "author")),
        integrated=TARGET,
        tree=TREE,
        synthetic=True,
        comparisons=(comparison,),
        obligations=tasks,
    )
    moves: list[c.Rename] = []
    if "rename" in step:
        move = step["rename"]
        moves.append(
            c.Rename(
                original=digest(move["from"]),
                current=digest(move["to"]),
                body=digest(move["body"]),
                reviewer=digest(move["reviewer"]),
                origin=move["origin"],
                review=token(move["review"]),
            )
        )
        if "also_from" in move:
            moves.append(replace(moves[0], original=digest(move["also_from"])))
    restore = None
    if item := step.get("restore"):
        restore = c.Restoration(
            baseline_record=digest("baseline-record"),
            delta=digest(item["change"]),
            inputs=digest(item["input"]),
            tree=TREE,
            sequence=3,
            evidence=digest("restore"),
        )
    witnesses = tuple(
        c.Witness(
            change=task.change,
            before=seen["before"][i] if "before" in seen else None,
            after=seen["after"][i],
            baseline=seen["baseline"][i] if "baseline" in seen else None,
        )
        for i, task in enumerate(tasks)
    )
    before_cases = {
        row.case_id
        for run in runs
        if run.sequence == 2
        for row in run.outcome.attempts
        if row.outcome in ("failed", "error")
    }
    original = {move.current: move.original for move in moves}
    passed = {
        original.get(row.case_id, row.case_id)
        for row in runs[-1].outcome.attempts
        if row.outcome == "passed"
    }
    pair = c.Pair(
        comparison=GROUP,
        before_record=digest("before-record") if "before" in seen else None,
        after_record=digest("after-record"),
        delta=comparison.delta,
        link=digest("link") if "before" in seen else None,
        flipped=tuple(sorted(before_cases & passed)),
        witnesses=witnesses,
        restoration=restore,
        renames=tuple(moves),
    )
    receipts = c.CalibrationReceipts(
        batch=digest("batch"), runs=tuple(runs), pairs=(pair,)
    )
    return freeze(plan, receipts, answer=step.get("verifier", True), replies=replies)


def assert_decision(result: c.CalibrationResult, expected: Decision) -> None:
    assert (result.verdict, result.reason, result.pending) == expected
    assert (result.proof is not None) == (expected == PERMIT)
    assert (result.next_step is None) == (expected == PERMIT)


@pytest.mark.parametrize(
    ("key", "stage", "value"),
    [
        ("05.r.green-only", "before", PAIR),
        ("05.r.setup-failure", "before", PAIR),
        ("05.r.unchanged-retry", "after", PAIR),
        ("05.r.revert-undetected", "before", REVERT),
        ("05.r.missing-restore", "restore", CONTROL),
        ("15.r.union-cost", "after", "15.g.scoped-work"),
        ("15.r.union-isolation", "after", "15.g.scoped-work"),
        ("15.r.assumed-interval", "after", "15.g.proved-interval"),
        ("15.r.worst-combination", "after", "15.g.remove-generator"),
    ],
)
def test_replace_one_observation_under_the_same_label(
    cases: Cases, key: str, stage: str, value: str
) -> None:
    step = recipe(cases, key)
    assert decision(step)[0] == "hold"
    step[stage] = recipe(cases, value)[stage]
    assert decision(step) == PERMIT


def test_neighbor_only_proves_the_case_it_ran(cases: Cases) -> None:
    step = recipe(cases, "05.r.neighbor-flip")
    require_hold(step, "neighbor-flip")
    step["require"]["case"] = "subtotal"
    assert decision(step) == PERMIT


@pytest.mark.parametrize("phase", ["setup", "collection", "teardown", "body"])
def test_failed_attempt_really_is_authenticated_before_phase_check(
    cases: Cases, phase: str
) -> None:
    step = recipe(cases, PAIR)
    step["before"]["phase"] = phase
    case = prepare(step)
    result = case.evaluate()
    old, new = result.suites
    assert (old.status, old.verdict, old.reason, old.issues) == (
        "complete",
        "hold",
        "failed",
        ("failed", "nonzero-exit"),
    )
    assert (new.status, new.verdict, new.reason, new.issues) == (
        "complete",
        "allow",
        None,
        (),
    )
    assert case.authority and case.authority.batches == 1
    assert case.authority.calls == [run.pin.binding.run for run in case.receipts.runs]
    assert_decision(
        result, PERMIT if phase == "body" else ("hold", phase + "-failure", False)
    )


def test_unattributed_failure_is_an_invalid_coverage_result(cases: Cases) -> None:
    step = recipe(cases, PAIR)
    step["before"]["exit"] = 1
    assert decision(step) == PERMIT
    step["before"] = {"exit": 1, "input": "old"}
    result = prepare(step).evaluate()
    assert result.suites[0].status == "invalid"
    assert_decision(result, ("hold", "unattributed-exit", False))


@pytest.mark.parametrize("stage", ["baseline", "after"])
def test_even_a_passing_observation_needs_its_phase(cases: Cases, stage: str) -> None:
    step = recipe(cases, CONTROL)
    assert decision(step) == PERMIT
    del step[stage]["phase"]
    require_hold(step, "missing-observation", pending=True)


def test_refused_coverage_cannot_be_replaced_with_the_supplied_red(
    cases: Cases,
) -> None:
    sample = prepare(recipe(cases, PAIR))
    assert_decision(sample.evaluate(), PERMIT)
    assert sample.authority
    old = sample.receipts.runs[0]
    assert old.outcome.status == "complete" and old.outcome.failed
    sample.authority.replies[old.pin.binding.run] = False
    result = sample.evaluate()
    assert_decision(result, ("hold", "unverified", False))
    returned = result.suites[0]
    assert returned.status == "invalid" and returned.failed == old.outcome.failed
    assert returned.issues == ("unverified", "failed", "nonzero-exit")


def test_same_names_in_another_scope_or_generation_cannot_borrow_proof(
    cases: Cases,
) -> None:
    sample = prepare(recipe(cases, PAIR))
    first = sample.evaluate()
    assert_decision(first, PERMIT)
    assert first.proof and first.proof.plan.synthetic
    assert first.proof.batch == sample.receipts.batch
    original = sample.plan
    for changed in (
        replace(original, scope=producer.scope("acme")),
        replace(original, scope=replace(original.scope, position=2)),
        replace(original, manifest=digest("superseded")),
        replace(original, synthetic=False),
        replace(original, integrated=digest("later")),
    ):
        sample.plan = changed
        assert_decision(sample.evaluate(), ("hold", "unverified", False))
    sample.plan = original
    assert sample.evaluate() == first


@pytest.mark.parametrize(
    ("field", "replacement", "reason"),
    [
        ("link", None, "missing-link"),
        ("flipped", None, "missing-link"),
        ("flipped", (), "wrong-link"),
        ("flipped", (digest("other"),), "wrong-link"),
        ("delta", digest("other"), "wrong-delta"),
        ("before_record", digest("other"), "wrong-link"),
        ("after_record", digest("other"), "wrong-link"),
        ("witnesses", (), "missing-observation"),
    ],
)
def test_exact_pair_is_required(
    cases: Cases, field: str, replacement: Any, reason: str
) -> None:
    case = prepare(recipe(cases, PAIR))
    assert_decision(case.evaluate(), PERMIT)
    (pair,) = case.receipts.pairs
    bad = replace(pair, **{field: replacement})
    receipts = replace(case.receipts, pairs=(bad,))
    assert_decision(
        freeze(case.plan, receipts).evaluate(),
        ("hold", reason, replacement is None or field == "witnesses"),
    )


def test_shared_suite_is_verified_once_and_every_failure_is_accounted_for(
    cases: Cases,
) -> None:
    case = prepare(recipe(cases, "15.g.scoped-work"))
    a, b = case.plan.obligations
    (pair,) = case.receipts.pairs
    first, second = pair.witnesses
    split = digest("separate-change")
    (group,) = case.plan.comparisons
    plan = replace(
        case.plan,
        comparisons=(group, replace(group, key=split)),
        obligations=(a, replace(b, comparison=split)),
    )
    left = replace(pair, witnesses=(first,), flipped=(a.case_id,))
    right = replace(pair, comparison=split, witnesses=(second,), flipped=(b.case_id,))
    receipts = replace(
        case.receipts, pairs=(right, left), runs=tuple(reversed(case.receipts.runs))
    )
    both = freeze(plan, receipts)
    assert_decision(both.evaluate(), PERMIT)
    assert (
        both.authority
        and len(both.authority.calls) == 2
        and both.authority.batches == 1
    )
    # The first pair alone would fool a consumer checking only its one flip.
    partial = freeze(
        replace(case.plan, obligations=(a,)), replace(receipts, pairs=(left,))
    )
    assert_decision(partial.evaluate(), ("hold", "unrelated-failure", False))


def test_duplicate_and_missing_records_cannot_cancel_out(cases: Cases) -> None:
    case = prepare(recipe(cases, PAIR))
    assert_decision(case.evaluate(), PERMIT)
    (group,) = case.plan.comparisons
    (row,) = case.plan.obligations
    (pair,) = case.receipts.pairs
    earlier, later = case.receipts.runs
    for plan, receipts, token in [
        (replace(case.plan, comparisons=(group, group)), case.receipts, "duplicate"),
        (replace(case.plan, obligations=(row, row)), case.receipts, "duplicate"),
        (case.plan, replace(case.receipts, pairs=(pair, pair)), "duplicate"),
        (
            case.plan,
            replace(
                case.receipts, pairs=(replace(pair, witnesses=pair.witnesses * 2),)
            ),
            "duplicate",
        ),
        (
            case.plan,
            replace(
                case.receipts, runs=(earlier, replace(later, record=earlier.record))
            ),
            "malformed-run",
        ),
        (
            case.plan,
            replace(case.receipts, runs=(earlier, replace(later, clean=False))),
            "dirty-run",
        ),
        (
            case.plan,
            replace(case.receipts, runs=(earlier, replace(later, synthetic=False))),
            "wrong-origin",
        ),
        (
            case.plan,
            replace(
                case.receipts,
                runs=(later, earlier, replace(earlier, record=digest("clone"))),
            ),
            "duplicate",
        ),
        (case.plan, replace(case.receipts, runs=(earlier,)), "missing-integrated"),
    ]:
        assert_decision(
            freeze(plan, receipts).evaluate(),
            ("hold", token, token == "missing-integrated"),
        )


@pytest.mark.parametrize("at", ["clock", "calibration", "coverage"])
@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (RuntimeError("private detail"), "unavailable"),
        (HarnessError("recorder_declined"), "recorder_declined"),
        (KeyboardInterrupt(), None),
    ],
    ids=["ordinary", "coded", "interrupt"],
)
def test_faults_do_not_turn_into_proof(
    cases: Cases, at: str, error: BaseException, reason: str | None
) -> None:
    class BrokenClock(clock.ManualClock):
        def now_ns(self) -> int:
            raise error

    step = recipe(cases, PAIR)
    sample = prepare(step)
    assert_decision(sample.evaluate(), PERMIT)
    authority = sample.authority
    assert authority
    if at == "coverage":
        authority.replies[sample.receipts.runs[0].pin.binding.run] = error
    elif at == "calibration":
        authority.answer = error
    source = BrokenClock(0) if at == "clock" else NOW
    if reason is None:
        with pytest.raises(KeyboardInterrupt):
            sample.evaluate(source=source)
        return
    # Calibrate an exception handler that falls back to the last good result.
    try:
        raise error
    except Exception:
        fallback = weak(step)
    assert fallback == PERMIT
    result = sample.evaluate(source=source)
    assert_decision(
        result, ("hold", "clock_unavailable" if at == "clock" else reason, False)
    )
    assert "private detail" not in repr(result)


def test_wrong_type_and_uninitialized_facts_cannot_authorize(cases: Cases) -> None:
    sample = prepare(recipe(cases, PAIR))
    assert_decision(sample.evaluate(), PERMIT)

    class Pretender:
        def __eq__(self, other: object) -> bool:
            return True

    fake: Any = Pretender()
    assert fake == sample.plan
    assert_decision(
        c.check_calibration(fake, sample.receipts, verifier=sample.authority),
        ("hold", "malformed", False),
    )
    for obj in (
        sample.plan,
        sample.plan.scope,
        sample.plan.scope.ref.key,
        sample.plan.obligations[0],
        sample.receipts,
        sample.receipts.pairs[0],
        sample.receipts.pairs[0].witnesses[0].before,
    ):
        assert obj is not None
        # A shallow exact type check alone admits this uninitialized instance.
        raw = object.__new__(type(obj))
        assert type(raw) is type(obj)
        prior = deepcopy(sample)
        prior.plan, prior.receipts = deepcopy(
            (sample.plan, sample.receipts), {id(obj): raw}
        )
        result = prior.evaluate()
        assert_decision(result, ("hold", "unavailable", False))
    object.__setattr__(sample.plan.scope, "revision", True)
    assert sample.authority and sample.plan == sample.authority.plan
    assert_decision(sample.evaluate(), ("hold", "decision_invalid", False))


def test_replay_under_two_authorities_does_not_share_a_cache(cases: Cases) -> None:
    sample = prepare(recipe(cases, PAIR))
    barrier = Barrier(2, timeout=10)

    def read(approved: bool) -> Decision:
        # Same scope, immutable data and clock, different current authorities.
        reader = freeze(sample.plan, sample.receipts, answer=approved)
        barrier.wait()
        result = reader.evaluate()
        return result.verdict, result.reason, result.pending

    prior = sample.evaluate()
    assert_decision(prior, PERMIT)
    cached = (prior.verdict, prior.reason, prior.pending)
    with ThreadPoolExecutor(max_workers=2) as pool:
        good, bad = pool.map(read, (True, False))
    assert cached == good == PERMIT
    assert bad == ("hold", "unverified", False) and cached != bad
    assert sample.evaluate() == prior


def test_gate_failures_and_comparable_inputs(cases: Cases) -> None:
    case = prepare(recipe(cases, PAIR))
    assert_decision(case.evaluate(), PERMIT)
    (group,) = case.plan.comparisons
    for attribute in ("context", "overlay", "version"):
        pin = replace(group.before, **{attribute: digest("drift")})
        changed = replace(case.plan, comparisons=(replace(group, before=pin),))
        assert_decision(
            freeze(changed, case.receipts).evaluate(), ("hold", "incomparable", False)
        )
    plan = replace(case.plan, comparisons=(replace(group, failure_exit=2),))
    assert_decision(
        freeze(plan, case.receipts).evaluate(), ("hold", "wrong-exit", False)
    )
    receipt = case.receipts.runs[0]
    outcome = receipt.outcome
    # Changing a lane under the original identity cannot reuse authentication.
    case.receipts = replace(
        case.receipts,
        runs=(
            replace(receipt, outcome=replace(outcome, dynamic=True)),
            case.receipts.runs[1],
        ),
    )
    assert_decision(case.evaluate(), ("hold", "unverified", False))


@pytest.mark.parametrize(
    ("issuer", "status", "reason"),
    [(None, "pending", "unproven"), (False, "invalid", "unverified")],
)
def test_pending_and_invalid_outcomes_keep_diagnostics(
    cases: Cases, issuer: bool | None, status: str, reason: str
) -> None:
    step = recipe(cases, PAIR)
    assert decision(step) == PERMIT
    step["before"]["issuer"] = issuer
    sample = prepare(step)
    refusal = sample.receipts.runs[0].outcome
    assert (refusal.status, refusal.verdict, refusal.reason) == (status, "hold", reason)
    assert refusal.failed == {digest("total")}
    assert refusal.issues == (reason, "failed", "nonzero-exit")
    result = sample.evaluate()
    assert_decision(result, ("hold", reason, status == "pending"))
    assert result.suites[0] == refusal


@pytest.mark.parametrize("elapsed", [4, 5, 60])
def test_earlier_waiver_must_survive_later_verification(
    cases: Cases, elapsed: int
) -> None:
    step = recipe(cases, PAIR)
    optional = producer.sample("06.n.optional-covered")
    optional["waivers"][0]["expires_s"] = producer.USE_S + 5
    step["before"]["optional_suite"] = optional
    later = deepcopy(optional)
    later["waivers"] = []
    (report,) = later["reports"]
    report["attempts"][1][2] = "passed"
    report["ran"] = 2
    step["after"]["optional_suite"] = later
    sample = prepare(step)
    assert_decision(sample.evaluate(), PERMIT)
    authority = sample.authority
    assert authority
    _, last = sample.receipts.runs
    timer = clock.ManualClock(producer.USE_S * 10**9)
    verify = authority.verify

    def advance(binding: cov.CoverageBinding, outcome: cov.CoverageOutcome) -> bool:
        if binding == last.pin.binding:
            timer.advance(elapsed)
        return verify(binding, outcome)

    with patch.object(authority, "verify", advance):
        result = sample.evaluate(source=timer)
    old, new = result.suites
    assert old.status == new.status == "complete"
    assert old.waived == {digest("two")}
    assert not new.waivers and digest("two") in new.executed
    assert_decision(
        result, PERMIT if elapsed < 5 else ("hold", "expired-waiver", False)
    )


@pytest.mark.parametrize(
    ("final_s", "expected"),
    [
        (producer.START_S, PERMIT),
        (producer.START_S - 1, ("hold", "invalid-start", False)),
        (None, ("hold", "clock_unavailable", False)),
    ],
)
def test_one_final_clock_read_after_verifying_all_suites(
    cases: Cases, final_s: int | None, expected: Decision
) -> None:
    step = recipe(cases, PAIR)
    sample = prepare(step)
    # Deliver the later suite first. At rollback only its start is in the future.
    with patch.object(producer, "START_S", producer.START_S - 1):
        earlier = prepare(step).receipts.runs[0]
    later = sample.receipts.runs[1]
    sample = freeze(sample.plan, replace(sample.receipts, runs=(later, earlier)))
    assert_decision(sample.evaluate(), PERMIT)
    remaining = len(sample.receipts.runs)
    verify = cov.verify_coverage

    def finish(*args: Any, **kwargs: Any) -> cov.CoverageOutcome:
        nonlocal remaining
        outcome = verify(*args, **kwargs)
        remaining -= 1
        return outcome

    class FinalClock(clock.ManualClock):
        final_reads = 0

        def now_ns(self) -> int:
            if remaining:
                return super().now_ns()
            self.final_reads += 1
            if final_s is None:
                raise OSError("no reading")
            return final_s * 10**9

    timer = FinalClock(producer.USE_S * 10**9)
    with patch.object(cov, "verify_coverage", finish):
        result = sample.evaluate(source=timer)
    assert remaining == 0 and all(r.status == "complete" for r in result.suites)
    assert_decision(result, expected)
    assert timer.final_reads == 1


def workload(cases: Cases, count: int, workers: int, unrelated: int) -> Sample:
    step = recipe(cases, "15.g.proved-interval")
    (check,) = step["checks"]
    step["checks"] = [check | {"case": f"counter[{n}]"} for n in range(count)]
    step["workers"] = workers
    sample = prepare(step)
    assert sample.authority
    sample.authority.outcomes.update(
        (digest(f"unused-{n}"), sample.receipts.runs[0].outcome)
        for n in range(unrelated)
    )
    return sample


def counted(sample: Sample, *, repeat: bool = False) -> tuple[int, ...]:
    """Exercise the real entry. A second full comparison must trip this counter."""
    authority = sample.authority
    assert authority
    with ExitStack() as stack:
        blocked = [
            stack.enter_context(patch(name, side_effect=AssertionError(name)))
            for name in (
                "builtins.open",
                "io.open",
                "os.open",
                "socket.socket.connect",
                "subprocess.Popen",
                "sqlite3.connect",
            )
        ]
        batch = stack.enter_context(
            patch.object(c, "_requirements", wraps=vars(c)["_requirements"])
        )
        joins = stack.enter_context(
            patch.object(c, "_attempt", wraps=vars(c)["_attempt"])
        )
        suites = stack.enter_context(
            patch.object(cov, "verify_coverage", wraps=cov.verify_coverage)
        )
        assert_decision(sample.evaluate(), PERMIT)
        if repeat:
            batch(sample.plan)
        return (
            authority.batches,
            batch.call_count,
            suites.call_count,
            len(authority.calls),
            joins.call_count,
            sum(f.call_count for f in blocked),
        )


def measure_once(sample: Sample) -> tuple[int, int, int]:
    gc.collect()
    active = gc.isenabled()
    tracing = tracemalloc.is_tracing()
    gc.disable()
    try:
        if not tracing:
            tracemalloc.start()
        baseline = tracemalloc.get_traced_memory()[0]
        start = time.process_time_ns()
        result = sample.evaluate()
        elapsed = time.process_time_ns() - start
        retained, peak = tracemalloc.get_traced_memory()
    finally:
        if not tracing:
            tracemalloc.stop()
        if active:
            gc.enable()
    assert_decision(result, PERMIT)
    return elapsed, retained - baseline, peak - baseline


@pytest.mark.parametrize(
    ("size", "workers", "unrelated"),
    [(1, 1, 1), (1, 1, 1000), (1000, 1, 1), (1000, 16, 1000)],
)
def test_calibration_cost(
    cases: Cases, size: int, workers: int, unrelated: int
) -> None:
    sample = workload(cases, size, workers, unrelated)
    calls = counted(sample)
    assert calls == (1, 1, 2, 2, size * 2, 0)
    state = gc.isenabled(), tracemalloc.is_tracing()
    timings = [measure_once(sample) for _ in range(3)]
    assert (gc.isenabled(), tracemalloc.is_tracing()) == state
    print(
        "calibration changes, workers, unrelated",
        size,
        workers,
        unrelated,
        "batch, compare, suites, verifier, joined, I/O",
        calls,
        "minimum CPU ns, retained bytes, peak bytes",
        tuple(map(min, zip(*timings))),
    )


def test_counter_exposes_a_repeated_inventory_scan(cases: Cases) -> None:
    assert counted(workload(cases, 1, 1, 1), repeat=True) == (1, 2, 2, 2, 2, 0)
    assert counted(workload(cases, 1, 1, 1)) == (1, 1, 2, 2, 2, 0)


def test_projection_passes_only_with_the_unchanged_pointers(cases: Cases) -> None:
    step = recipe(cases, PAIR)
    expected = dict(
        project="example",
        producer="runner",
        revision="integrated",
        evidence="pass-report",
        suite="totals",
        attempt=1,
    )
    step.update(expected_receipt=expected, receipt=expected.copy())
    assert decision(step) == PERMIT
    step["receipt"]["attempt"] = 2
    require_hold(step, "wrong-evidence", "revision")


@pytest.mark.parametrize("stage", ["before", "after"])
@pytest.mark.parametrize("field", ["run", "shard", "evidence"])
def test_attempt_join_cannot_fall_back_to_case_id(
    cases: Cases, stage: str, field: str
) -> None:
    case = prepare(recipe(cases, PAIR))
    assert_decision(case.evaluate(), PERMIT)
    (pair,) = case.receipts.pairs
    (witness,) = pair.witnesses
    point = getattr(witness, stage)
    changed = replace(witness, **{stage: replace(point, **{field: digest("moved")})})
    receipts = replace(case.receipts, pairs=(replace(pair, witnesses=(changed,)),))
    reason = "wrong-run" if field == "run" else "wrong-evidence"
    assert_decision(freeze(case.plan, receipts).evaluate(), ("hold", reason, False))


def test_changed_generation_and_inputs_under_same_case(cases: Cases) -> None:
    sample = prepare(recipe(cases, PAIR))
    assert_decision(sample.evaluate(), PERMIT)
    (group,) = sample.plan.comparisons
    old = group.before
    for new_pin, reason in (
        (
            replace(
                old,
                binding=replace(
                    old.binding, scope=replace(old.binding.scope, revision=2)
                ),
            ),
            "wrong-scope",
        ),
        (replace(old, inputs=group.after.inputs), "unchanged-retry"),
        (
            replace(old, binding=replace(old.binding, run=group.after.binding.run)),
            "reused-execution",
        ),
    ):
        changed = replace(sample.plan, comparisons=(replace(group, before=new_pin),))
        assert_decision(
            freeze(changed, sample.receipts).evaluate(), ("hold", reason, False)
        )


def test_another_id_without_a_review_is_a_different_case(cases: Cases) -> None:
    step = recipe(cases, RENAME)
    assert decision(step) == PERMIT
    del step["rename"]
    assert decision(step) == ("hold", "neighbor-flip", False)


def test_control_sequence_cannot_be_repaired_by_delivery_order(cases: Cases) -> None:
    case = prepare(recipe(cases, CONTROL))
    (pair,) = case.receipts.pairs
    assert pair.restoration
    reversed_runs = replace(case.receipts, runs=tuple(reversed(case.receipts.runs)))
    assert_decision(freeze(case.plan, reversed_runs).evaluate(), PERMIT)
    late = replace(pair, restoration=replace(pair.restoration, sequence=4))
    records = replace(reversed_runs, pairs=(late,))
    assert_decision(
        freeze(case.plan, records).evaluate(), ("hold", "wrong-restore", False)
    )
