"""Compose the browser gate with an existing private journey authority."""

from dataclasses import dataclass
from pathlib import Path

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
