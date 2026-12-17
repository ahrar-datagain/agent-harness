"""Compose the browser gate with an existing private journey authority."""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from harness_core.checks import journey
from harness_core.errors import HarnessError

from .evaluate import evaluate
from .model import Plan, Review, Run, read, revision


@dataclass(frozen=True)
class Pinned:
    path: Path
    sha256: str

    def load[T: Plan | Run | Review](self, cls: type[T]) -> T:
        if not self.sha256:
            raise HarnessError("ux_pin")
        value, _ = read(self.path, cls, self.sha256)
        return value


@dataclass(frozen=True)
class Release:
    """The trusted caller supplies the Git revision and pins from outside the change."""

    commit: str
    plan: Pinned
    candidate: Pinned
    review: Pinned
    baseline: Pinned | None
    evidence: Path

    def assess(self) -> tuple[dict[str, object], Run, Review]:
        revision(self.commit)
        policy = self.plan.load(Plan)
        run = self.candidate.load(Run)
        assessment = self.review.load(Review)
        before = self.baseline.load(Run) if self.baseline else None
        report = evaluate(
            "verify",
            policy,
            self.plan.sha256,
            run,
            self.candidate.sha256,
            before=before,
            baseline_pin=self.baseline.sha256 if self.baseline else None,
            review=assessment,
            revision=self.commit,
            evidence_dir=self.evidence,
        )
        return report, run, assessment


@dataclass(frozen=True)
class UXJourneyVerifier:
    """Additional condition for check_journey. Never supplies authority of its own.

    The deployment maps its opaque workflow, revision and case identities to
    this release. The receipt bytes are the same artifacts the operator used.
    """

    source: journey.JourneyVerifier
    release: Release
    workflow: str
    deployed_revision: str
    cases: Mapping[str, str]

    def verify(
        self, request: journey.JourneyRequest, batch: journey.JourneyBatch, /
    ) -> bool:
        walk = batch.walk
        judge = batch.judgment
        if (
            not walk
            or not judge
            or request.plan.workflow != self.workflow
            or walk.revision != self.deployed_revision
            or walk.venue != "private"
        ):
            return False
        if self.source.verify(request, batch) is not True:
            return False
        try:
            report, run, review = self.release.assess()
        except HarnessError, OSError, ValueError:
            return False
        if (
            report["status"] != "pass"
            or judge.actor != review.reviewer
            or not judge.accepted
        ):
            return False
        by_case = {r.case_id: r.evidence for r in walk.receipts}
        return (
            len(walk.receipts) == len(by_case) == len(run.cases) == len(self.cases)
            and set(self.cases.values()) == by_case.keys()
            and all(
                row.operator == walk.operator
                and by_case.get(self.cases.get(row.id, "")) == row.evidence
                for row in run.cases
            )
        )
