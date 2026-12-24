"""Compare matched observations. The private collector and reviewer supply independent pins."""

import hashlib
import os
import stat
from dataclasses import fields
from pathlib import Path
from typing import get_args

from .model import STEPS, Case, Context, Metric, Observation, Plan, Review, Run

METRICS: tuple[str, ...] = get_args(Metric)
RATINGS = (
    "hierarchy",
    "language",
    "consistency",
    "accessibility",
    "recovery",
    "understanding",
)


def matched(case: Case, row: Observation) -> bool:
    return all(getattr(row, f.name) == getattr(case, f.name) for f in fields(Context))


def measures(row: Observation) -> dict[str, int]:
    return {key: getattr(row, key) for key in METRICS}


def concerns(case: Case, row: Observation) -> list[str]:
    reasons: list[str] = []
    if not matched(case, row):
        reasons.append("context")
    if row.belief == "abandoned":
        reasons.append("abandoned")
    if row.belief == "unsure":
        reasons.append("uncertain_completion")
    if row.visible != case.expected or row.persisted != case.expected:
        reasons.append("false_completion" if row.belief == "done" else "wrong_outcome")
    if set(STEPS + case.checks).difference(row.passed + row.failed):
        reasons.append("incomplete")
    elif (
        not set(STEPS).intersection(row.failed)
        and tuple(phase for phase in row.passed if phase in STEPS[:-1]) != STEPS[:-1]
    ):
        reasons.append("step_order")
    if (
        "members" in case.checks
        and "members" in row.failed
        and row.belief == "done"
        and "false_completion" not in reasons
    ):
        reasons.append("false_completion")
    reasons.extend("failed_" + check for check in row.failed)
    if "choice" in case.checks and not row.groups:
        reasons.append("missing_choice")
    if row.ambiguous:
        reasons.append("ambiguous_actions")
    if row.unnamed:
        reasons.append("unnamed_actions")
    return reasons


def artifacts(root: Path, digests: set[str]) -> bool:
    """Evidence is addressed by digest, never by a path from the job."""
    try:
        folder = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
        try:
            for expected in digests:
                fd = os.open(
                    expected, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder
                )
                with os.fdopen(fd, "rb") as stream:
                    info = os.fstat(fd)
                    if not stat.S_ISREG(info.st_mode) or info.st_size == 0:
                        return False
                    if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                        return False
        finally:
            os.close(folder)
    except OSError:
        return False
    return True


def evaluate(
    stage: str,
    plan: Plan,
    plan_pin: str,
    run: Run,
    run_pin: str,
    *,
    before: Run | None = None,
    baseline_pin: str | None = None,
    review: Review | None = None,
    revision: str | None = None,
    evidence_dir: Path | None = None,
) -> dict[str, object]:
    """One indexed join per input. A missing case never drops out of the denominator."""
    problems: list[str] = []
    summary: list[dict[str, object]] = []
    is_baseline = stage == "baseline"
    compare = stage in {"compare", "review", "verify"}
    required = {c.id for c in plan.cases}
    rows = {r.id: r for r in run.cases}
    old = {r.id: r for r in before.cases} if before else {}
    votes = {r.id: r for r in review.cases} if review else {}
    if run.plan != plan_pin or (revision is not None and revision != run.revision):
        problems.append("stale")
    if required != rows.keys():
        problems.append("coverage")
    if compare and plan.baseline != (before is not None):
        problems.append("baseline")
    if before and (
        before.plan != plan_pin
        or before.runtime != run.runtime
        or before.venue != run.venue
        or before.revision == run.revision
        or old.keys() != required
    ):
        problems.append("baseline_context")
    if stage == "verify" and run.venue != "private-qa":
        problems.append("fixture_only")
    if stage in ("review", "verify"):
        if not review:
            problems.append("missing_review")
        elif (
            review.plan != plan_pin
            or review.run != run_pin
            or review.revision != run.revision
            or review.baseline != baseline_pin
            or votes.keys() != required
        ):
            problems.append("stale_review")
        elif (
            review.reviewer == run.writer
            or (before is not None and review.reviewer == before.writer)
            or any(
                row.operator == review.reviewer for row in (*run.cases, *old.values())
            )
        ):
            problems.append("self_review")
    proofs = (
        [o.evidence for o in run.cases]
        + [o.evidence for o in old.values()]
        + [v.evidence for v in votes.values()]
    )
    if len(set(proofs)) != len(proofs):
        problems.append("reused_evidence")
    if stage == "verify" and (
        not evidence_dir or not artifacts(evidence_dir, set(proofs))
    ):
        problems.append("evidence")
    passed = 0
    false_completions = 0
    for index, case in enumerate(plan.cases, 1):
        row = rows.get(case.id)
        if row is None:
            summary.append({"case": index, "issues": ["missing_case"]})
            continue
        issues = concerns(case, row)
        false_completions += int("false_completion" in issues)
        if row.mode in {"human", "blind-agent"} and run.writer == row.operator:
            issues.append("self_evaluation")
        if row.mode in {"human", "blind-agent"} and row.belief == "unknown":
            issues.append("missing_belief")
        metrics = measures(row)
        values: dict[str, object] = {
            "case": index,
            "mode": case.mode,
            "items": row.items,
            "belief": row.belief,
            "groups": row.groups,
            **metrics,
            "completed": row.persisted.completed,
            "held": row.persisted.held,
            "active_ms_per_item": round(row.active_ms / row.persisted.completed, 2)
            if row.persisted.completed
            else None,
            "ambiguous": row.ambiguous,
            "unnamed": row.unnamed,
            "issues": issues,
        }
        previous = old.get(case.id)
        delta: dict[str, int] = {}
        if previous is not None:
            prior = concerns(case, previous)
            values["baseline_issues"] = prior
            values["baseline_metrics"] = measures(previous)
            if (
                not matched(case, previous)
                or "incomplete" in prior
                or "missing_choice" in prior
                or "step_order" in prior
                or (previous.mode != "scripted" and previous.belief == "unknown")
                or "context" in issues
                or "baseline_context" in problems
                or "stale" in problems
                or (
                    before is not None
                    and previous.mode != "scripted"
                    and previous.operator == before.writer
                )
            ):
                issues.append("baseline_context")
            # Abandonment and incorrect results cannot establish a faster completion.
            elif (
                previous.persisted == previous.visible == case.expected
                and row.persisted == row.visible == case.expected
                and previous.belief not in ("abandoned", "unsure")
                and row.belief not in ("abandoned", "unsure")
                and not (set(STEPS) & set(previous.failed + row.failed))
                and "members" not in previous.failed + row.failed
                and "step_order" not in issues
            ):
                amounts = measures(previous)
                delta = {key: metrics[key] - amounts[key] for key in metrics}
                values["delta"] = delta
        if not is_baseline:
            for limit in case.limits:
                key = limit.metric
                if limit.maximum is not None and metrics[key] > limit.maximum:
                    issues.append("budget_" + key)
                if compare and limit.increase is not None:
                    if key not in delta:
                        issues.append("unmeasured_" + key)
                    elif delta[key] > limit.increase:
                        issues.append("regression_" + key)
        if review and (vote := votes.get(case.id)):
            if not vote.goal_only:
                issues.append("brief_disclosed")
            for key in RATINGS:
                rating = getattr(vote, key)
                if rating != "pass":
                    issues.append(rating + "_" + key)
        if not issues:
            passed += 1
        summary.append(values)
    # A recorded baseline can have defects. Preserve them in the report.
    if passed != len(plan.cases) and (
        not is_baseline
        or any(
            not matched(c, rows[c.id]) or "incomplete" in concerns(c, rows[c.id])
            for c in plan.cases
            if c.id in rows
        )
    ):
        problems.append("cases")
    return {
        "stage": stage,
        "status": "hold" if problems else "recorded" if is_baseline else "pass",
        "expected": len(plan.cases),
        "passed": passed,
        "abandoned": sum(row.belief == "abandoned" for row in run.cases),
        "false_completions": false_completions,
        "issues": problems,
        "cases": summary,
        "basis": plan.basis,
        "venue": run.venue,
        "revision": run.revision,
        "plan_sha256": plan_pin,
        "run_sha256": run_pin,
        "baseline_sha256": baseline_pin,
        "authority": "independent_job_required" if stage == "verify" else "advisory",
    }
