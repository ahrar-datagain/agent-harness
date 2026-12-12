"""One §11 batch. Select a measuring adapter from the submitted operation only."""

import hashlib
import json
from collections.abc import Iterator
from dataclasses import replace
from importlib.resources import files
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import pytest

from harness_agentd import stop_findings as stops
from harness_core import clock, matrix, publication
from harness_core import decisions as d
from harness_core.checks import premise

from .. import test_publication_corpus as corpus
from .. import test_publication_matrix as times
from . import test_challenges as exercise
from . import test_intake as primary
from . import test_intake_matrix as releases
from . import test_premise as prior

PIN = "4edff5960cb360ef5f8ea63ea4214e77cb65f8976b7a8c994392e45329538460"
OWN = {
    "11.r.late",
    "11.r.missing-three",
    "11.r.unanchored",
    "11.r.checklist-only",
    "11.g.refuted-revised",
    "11.g.early-confirmed",
    "11.g.scoped-inapplicable",
    "11.n.routine",
    "11.n.already-streamed",
    "11.n.no-last-message",
    "11.n.cancelled-stop",
}
SHARED = {
    "15.r.union-cost",
    "15.r.union-isolation",
    "15.g.scoped-work",
    "15.r.assumed-interval",
    "15.g.proved-interval",
    "15.r.scope-cut",
    "15.g.full-assessment",
}
LATER = {
    "11.g.built-resources",
    "11.g.clean-package",
    "11.g.compatible-reader",
    "11.g.valid-payload",
    "11.g.verified-rollback",
    "11.r.bad-payload",
    "11.r.incompatible-reader",
    "11.r.missing-resource",
    "11.r.planted-value",
    "11.r.stale-rollback",
}
ALL = OWN | SHARED | releases.SLICES[11]
CATALOG = {c.id: c for c in matrix.corpus() if 11 in c.proposals}


def test_pinned_inventory_and_separate_producer_slices() -> None:
    raw = files(matrix).joinpath("inputs", "4b-11.json").read_bytes()
    owned = json.loads(raw)
    assert set(owned) == OWN | SHARED
    assert len(OWN) == 11 and len(SHARED) == 7 and len(releases.SLICES[11]) == 13
    assert len(ALL) == 31 and set(CATALOG) == ALL | LATER and len(CATALOG) == 41
    assert set(LATER) == {name for name, c in CATALOG.items() if c.fault_kind}
    for name, steps in owned.items():
        assert tuple(steps) == CATALOG[name].payload_by_proposal[11]
        assert all(
            not {"id", "verdict", "expected", "reason", "counts", "effects"}
            & step.keys()
            for step in steps
        )
    pending = matrix.run_matrix({})
    assert not pending.ready and {(name, 11) for name in CATALOG} <= pending.pending


def check_intake(
    root: Path, case: matrix.CaseInput, step: dict[str, Any]
) -> matrix.Outcome:
    assert step["listed"]
    h = primary.history(
        root, project=primary.digest(case.payload["project"]), entry=step["entry"]
    )
    request = h.request()
    if step["operation"] != "handoff":
        request = replace(request, boundary=step["operation"], formal=None, effect=None)
    entry, behavior, route = h.measurements
    observations = [route]
    if step["entry"] != "description":
        observations.append(entry)
    if step["exercise"]:
        observations.append(behavior)
    report = primary.read(h, replace(request, observations=tuple(observations)))
    reason = next(
        (
            key
            for key in ("wrong-scope", "old-release", "description-only", "gap")
            if key in report.unmet
        ),
        None,
    )
    return matrix.Outcome(case.id, report.verdict, reason=reason)


def measure_controls(
    step: dict[str, Any], *, at: d.Phase | None = None
) -> exercise.Decision:
    phases: list[d.Phase] = [at] if at else step["boundaries"]
    for phase in phases:
        assert premise.classify_risk(prior.risk(phase=phase)).material
        result = exercise.single(step=step, phase=phase)
        if result.verdict != "allow":
            return result
    return exercise.Decision("allow")


TURN = stops.End(
    tuple(map(primary.digest, ("tenant", "acme", "session", "run", "turn"))),
    None,
    "normal",
    True,
    False,
    True,
    False,
    False,
)


def stop(step: dict[str, Any]) -> exercise.Decision:
    turn = replace(
        TURN,
        answer=step.get("answer"),
        visible=step["visible"],
        outcome=step["outcome"],
    )
    findings = tuple(
        stops.Item(kind, primary.digest(kind), turn.identity)
        for kind in step["findings"]
    )
    result = stops.combine_stop_findings(turn, findings)
    assert len(result.requests) == int(bool(findings) and turn.outcome == "normal")
    return exercise.Decision("report" if result.gaps else "allow")


def batch(root: Path, cases: tuple[matrix.CaseInput, ...]) -> Iterator[matrix.Outcome]:
    for index, case in enumerate(cases):
        assert case.proposal == 11
        (step,) = case.payload["steps"]
        home = root / str(index)
        match step["operation"]:
            case "decode" | "reader" | "restore" | "package" | "scan":
                from .test_compatibility import maintenance

                yield maintenance(home, case)
                continue
            case "recognize" | "verify" | "repair":
                yield releases.exercise(home, case)
                continue
            case "start" | "resume" | "handoff":
                yield check_intake(home, case, step)
                continue
            case "exchange":
                item = exercise.exchange(
                    home,
                    project=case.payload["project"],
                    before_edit=step["before_edit"],
                    submitted=tuple(step["submitted"]),
                    sources=tuple(step["sources"]),
                    retest=step["retest"],
                    revise=step.get("revise", False),
                    exemption=step.get("exemption"),
                )
                result = exercise.single(
                    revise=step.get("revise", False), narrow=bool(step.get("exemption"))
                )
                if result.verdict == "allow":
                    result = exercise.decide(item)
                if result.reason == "missing_three":
                    result = result._replace(reason="missing-three")
            case "routine":
                result = exercise.routine(step["kind"])
            case "stop":
                result = stop(step)
            case "projects" | "interval" | "plan":
                result = measure_controls(step)
            case _:
                raise AssertionError("Unexpected §11 operation")
        yield matrix.Outcome(case.id, result.verdict, reason=result.reason)


@pytest.fixture(scope="module")
def observed(tmp_path_factory: pytest.TempPathFactory) -> dict[str, matrix.Outcome]:
    root = tmp_path_factory.mktemp("proposals")
    inventory = files(matrix).joinpath("inventory.json").read_bytes()
    assert hashlib.sha256(inventory).hexdigest() == PIN
    seen: list[tuple[matrix.CaseInput, ...]] = []
    results: dict[str, matrix.Outcome] = {}

    def check(cases: tuple[matrix.CaseInput, ...]) -> Iterator[matrix.Outcome]:
        seen.append(cases)
        for out in batch(root, cases):
            results[out.id] = out
            yield out

    report = matrix.run_matrix({11: check}, expected_inventory=inventory)
    pending = {k for k, p in report.pending if p == 11}
    print(
        "§11 batches",
        len(seen),
        "expected",
        len(CATALOG),
        "executed",
        len(report.executed),
        "failed",
        sorted(report.failed),
        "pending",
        sorted(pending),
        "issues",
        report.issues,
    )
    assert not (
        report.issues or report.duplicate or report.missing or report.unexpected
    )
    assert len(seen) == 1 and set(results) == ALL | LATER
    assert report.executed == {(key, 11) for key in ALL | LATER}
    assert not pending and not report.ready
    assert report.failed == {
        (key, 11)
        for key, value in results.items()
        if value != CATALOG[key].expected[11]
    }
    return results


@pytest.mark.parametrize("key", sorted(ALL | LATER))
def test_each_executed_slice(observed: dict[str, matrix.Outcome], key: str) -> None:
    assert observed[key] == CATALOG[key].expected[11]


@pytest.mark.parametrize("key", sorted(SHARED))
def test_each_independent_control_before_the_requested_step(key: str) -> None:
    (step,) = CATALOG[key].payload_by_proposal[11]
    phases = cast(list[d.Phase], step["boundaries"])
    assert (
        phases
        == (
            {
                "projects": ["approval"],
                "interval": ["plan", "approval", "edit"],
                "plan": ["plan"],
            }[str(step["operation"])]
        )
    )
    actual: list[tuple[d.Phase, matrix.Verdict, str | None]] = []
    required: list[tuple[d.Phase, matrix.Verdict, str | None]] = []
    for phase in phases:
        verdict, reason = prior.measure_proof(step, phase)
        required.append((phase, verdict, reason))
        probe = measure_controls(step, at=phase)
        sink = prior.Sink()
        sink.attempt(probe.verdict == "allow")
        assert bool(sink.effects) == (verdict == "allow")
        actual.append((phase, probe.verdict, probe.reason))
    assert actual == required


@pytest.mark.parametrize(
    ("name", "change"),
    [
        ("11.g.early-confirmed", {"before_edit": 0}),
        ("11.g.early-confirmed", {"retest": 0}),
        ("11.g.early-confirmed", {"sources": [1, 1, 1]}),
        ("15.g.scoped-work", {"work": [4, 1003]}),
        ("15.g.scoped-work", {"visible": [7, 8]}),
        ("15.g.proved-interval", {"order": ["read", "acquire", "write", "release"]}),
        ("15.g.full-assessment", {"assessed": [1, 2, 3, 4]}),
    ],
)
def test_the_payload_drives_the_verdict(
    tmp_path: Path, name: str, change: dict[str, object]
) -> None:
    case = CATALOG[name]
    (step,) = case.payload_by_proposal[11]
    same_label = "11.n.unrelated"

    def renamed(fields: dict[str, Any]) -> matrix.CaseInput:
        return matrix.CaseInput(
            same_label,
            11,
            {"project": case.project, "scenario": "example", "steps": [fields]},
        )

    before, after = batch(tmp_path, (renamed(step), renamed({**step, **change})))
    assert before.verdict == "allow"
    assert after.verdict == "hold"


def test_all_publication_steps_and_labelled_answers_reach_the_combiner() -> None:
    answers: list[str] = []
    mismatches: list[str] = []

    def compare(
        text: str, label: str, history: tuple[publication.PublicationStamp, ...] = ()
    ) -> None:
        expected = publication.check_author_time(
            text,
            legacy=True,
            lookup=lambda ids: {s.event_id: s for s in history if s.event_id in ids},
        )
        with patch.object(
            publication, "check_author_time", wraps=publication.check_author_time
        ) as detector:
            result = stops.combine_stop_findings(
                replace(TURN, answer=text), (), history=history
            )
        if (
            detector.call_count != 1
            or detector.call_args.args != (text,)
            or result.requests
            or tuple(i.category for i in result.findings)
            != (() if expected.action == "allow" else (expected.reason,))
        ):
            mismatches.append(label)
        answers.append(label)

    def publication_batch(
        cases: tuple[matrix.CaseInput, ...],
    ) -> Iterator[matrix.Outcome]:
        for case in cases:
            for index, step in enumerate(case.payload["steps"]):
                history = (
                    (
                        publication.publication_stamp(
                            zone=step["zone"],
                            clock=clock.ManualClock(step["clock"]),
                            event_id="a" * 32,
                        ),
                    )
                    if step["origin"] == "historical"
                    else ()
                )
                compare(step["text"], f"{case.id}-{index}", history)
        yield from times.check_times(cases)

    report = matrix.run_matrix({3: publication_batch})
    assert len(report.executed) == 21 and not (
        report.failed or report.missing or report.issues
    )
    steps = len(answers)
    for label, group in (
        ("current", corpus.CURRENT),
        ("history", corpus.HISTORY),
        ("other", corpus.OTHER),
    ):
        for i, text in enumerate(group):
            compare(text, f"{label}-{i}")
    print(
        "§3",
        len(report.executed),
        "cases",
        steps,
        "steps",
        len(answers) - steps,
        "labelled answers",
        len(mismatches),
        "mismatches",
    )
    assert not mismatches
