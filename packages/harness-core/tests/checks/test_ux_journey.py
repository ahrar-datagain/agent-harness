"""Pass a measured case through the existing private journey checks, including controls."""

import json
from dataclasses import replace
from pathlib import Path

import pytest

from harness_core import matrix
from harness_core.checks import journey as j
from harness_core.ux.model import (
    STEPS,
    Case,
    Judgment,
    Observation,
    Outcome,
    Plan,
    Review,
    Run,
)
from harness_core.ux.release import Pinned, Release, UXJourneyVerifier

from . import test_journey as scenario
from .scope_fixtures import digest


@pytest.mark.parametrize(
    "fault",
    [
        "none",
        "reviewer",
        "operator",
        "receipt",
        "mapping",
        "source",
        "revision",
        "visual",
        "commit",
        "stale",
    ],
)
def test_joint_decision(tmp_path: Path, fault: str) -> None:
    cases = {row.id: row for row in matrix.corpus() if 12 in row.proposals}
    raw = scenario.sample(cases)

    def invoke(s: scenario.Session) -> j.JourneyResult:
        walk = s.batch.walk
        judge = s.batch.judgment
        assert s.authority and walk and judge
        (receipt,) = walk.receipts
        assert receipt.evidence == digest("check-a")

        def store(name: str, data: object) -> Pinned:
            txt = json.dumps(data, sort_keys=True)
            path = tmp_path / name
            path.write_text(txt)
            return Pinned(path, digest(txt))

        expected = Outcome(1, 0)
        case = Case(
            "item",
            "operator",
            "own",
            "fresh",
            980,
            760,
            "scripted",
            1,
            "ordinary",
            expected,
            (),
            (),
        )
        plan = store(
            "plan",
            Plan(
                "harness-ux/1",
                "Check",
                "observed",
                "Queue",
                "Review one item",
                "Saved",
                False,
                (case,),
            ).to_dict(),
        )
        commit = "3" * 40
        rawproof = "wrong" if fault == "receipt" else "check-a"
        (tmp_path / digest(rawproof)).write_text(rawproof)
        (tmp_path / digest("review")).write_text("review")
        obs = Observation(
            "item",
            "operator",
            "own",
            "fresh",
            980,
            760,
            "scripted",
            1,
            digest("other") if fault == "operator" else walk.operator,
            digest(rawproof),
            150,
            10,
            1,
            1,
            1,
            0,
            0,
            0,
            0,
            0,
            0,
            "done",
            expected,
            expected,
            0,
            0,
            0,
            ("before", "action", "visible", "reload", "persisted", "denied"),
            (),
        )
        assert obs.passed == STEPS
        candidate = store(
            "run",
            Run(
                "harness-ux-run/1",
                commit,
                plan.sha256,
                digest("writer-x"),
                "private-qa",
                "runtime",
                (obs,),
            ).to_dict(),
        )
        verdict = Judgment(
            "item",
            digest("review"),
            True,
            "unseen" if fault == "visual" else "pass",
            "pass",
            "pass",
            "pass",
            "pass",
            "pass",
        )
        review = store(
            "rating",
            Review(
                "harness-ux-review/1",
                commit,
                plan.sha256,
                None,
                candidate.sha256,
                digest("different") if fault == "reviewer" else judge.actor,
                (verdict,),
            ).to_dict(),
        )
        release = Release(commit, plan, candidate, review, None, tmp_path)
        if fault == "stale":
            candidate.path.write_text("changed")
        if fault == "commit":
            release = replace(release, commit="4" * 40)
        combined = UXJourneyVerifier(
            replace(s.authority, answer=False) if fault == "source" else s.authority,
            release,
            s.request.plan.workflow,
            digest("wrong") if fault == "revision" else walk.revision,
            {"item": digest("wrong-case") if fault == "mapping" else receipt.case_id},
        )
        return j.check_journey(
            s.trial.store,
            s.request,
            s.batch,
            receipts=s.receipts,
            verifier=s.trial.verifier,
            coverage_verifier=s.source,
            freshness_verifier=s.observations,
            journey_verifier=combined,
        )

    result = scenario.decision(raw, invoke=invoke)
    if fault == "none":
        assert result == scenario.ALLOW
    else:
        assert result[0] == "hold"
