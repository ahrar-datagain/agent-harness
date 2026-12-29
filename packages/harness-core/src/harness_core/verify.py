"""Changed-files-only fast verification backpressure loop (Theo's `check:changed` pattern).

Runs strictly on the agent's specified or Radar-claimed paths — never sweeps up
unrelated dirty files in a shared checkout and never triggers repo-wide test suites.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Container, Sequence
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from harness_core import (
    changed_findings,
    comments,
    needs,
    paths,
    radar,
    receipts,
    sensors,
    telemetry,
    verify_inputs,
    verify_plan,
    verify_policy,
)
from harness_core.errors import HarnessError
from harness_core.leak.repository import git
from harness_core.leak.review import WorkspaceScan
from harness_core.leak.rules import Ruleset
from harness_core.mapped_runner import StepResult, run_tool

if TYPE_CHECKING:
    from harness_core.strict_verification import StrictCheck


def group_by_repo(
    workspace: Path, rel_paths: Sequence[str], *, include_missing: bool = False
) -> dict[Path, list[str]]:
    """Map workspace-relative paths to their owning git repo and repo-relative path."""
    ws = workspace.resolve()
    repos = sorted(radar.discover_repos(ws), key=lambda p: len(p.parts), reverse=True)
    grouped: dict[Path, list[str]] = {}
    for rel in sorted(set(rel_paths)):
        full = ws / rel
        if not include_missing and not full.exists():
            continue
        owner = ws
        for repo in repos:
            try:
                full.resolve(strict=False).relative_to(repo)
                owner = repo
                break
            except ValueError:
                continue
        repo_rel = full.resolve(strict=False).relative_to(owner).as_posix()
        grouped.setdefault(owner, []).append(repo_rel)
    return grouped


_group_by_repo = group_by_repo


def _find_tool(repo: Path, name: str) -> list[str] | None:
    """Prefer the repo's local virtualenv / node_modules binary, then uv/PATH."""
    # Pyright takes the first Python on the path, and calls all wrong that isn't installed there.
    pythons = (repo / one / "bin" / py for one in (".venv", "venv") for py in ("python", "python3"))  # fmt: skip
    python = next(filter(Path.is_file, pythons), None) if name == "pyright" else None
    its = ["--pythonpath", str(python)] if python else []
    for venv_bin in (repo / ".venv/bin" / name, repo / "venv/bin" / name):
        if venv_bin.is_file():
            return [str(venv_bin), *its]
    for nm_bin in (
        repo / "node_modules/.bin" / name,
        repo / "apps/web/node_modules/.bin" / name,
    ):
        if nm_bin.is_file():
            return [str(nm_bin), *its]
    if name in ("ruff", "pyright") and (repo / "pyproject.toml").is_file():
        uv = shutil.which("uv")
        if uv and (repo / ".venv").is_dir():
            return [uv, "run", "--no-sync", name]
    found = shutil.which(name)
    if found:
        return [found, *its]
    if name in ("ruff", "pyright"):
        sibling = Path(sys.executable).parent / name
        if sibling.is_file():
            return [str(sibling), *its]
    return None


JS_SUFFIXES = (".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx")


def is_test_file(path: Path) -> bool:
    if path.suffix == ".py":
        return path.name.startswith("test_") or path.name.endswith("_test.py")
    return path.suffix in JS_SUFFIXES and (
        ".test." in path.name or ".spec." in path.name
    )


def test_candidates(source: str) -> list[str]:
    """Every explicit or adjacent name considered on disk and in a Git tree."""
    path = Path(source)
    if is_test_file(path):
        return [source]
    if path.suffix in JS_SUFFIXES:
        return [
            path.with_suffix(f".{kind}{path.suffix}").as_posix()
            for kind in ("test", "spec")
        ]
    if path.suffix != ".py" or path.stem == "__init__":
        return []
    name = f"test_{path.stem}.py"
    choices = [f"tests/{name}", (path.parent / name).as_posix()]
    if len(path.parts) >= 3 and path.parts[0] == "packages":
        choices.append(f"packages/{path.parts[1]}/tests/{name}")
    return list(dict.fromkeys(choices))


@dataclass(frozen=True)
class Selection:
    python: list[str]
    node: list[str]
    untested: list[str]


def select_tests(
    ws: Path,
    repo: Path,
    sources: Sequence[str],
    policy: verify_policy.VerifyPolicy,
    *,
    by_source: dict[str, set[str]] | None = None,
    inventory: Container[str] | None = None,
    deleted: Container[str] = (),
) -> Selection:
    """Merge explicit, adjacent and policy-declared tests in the owning checkout."""
    prefix = "" if repo == ws else repo.relative_to(ws).as_posix() + "/"
    selected: set[str] = set()
    untested: list[str] = []

    def present(path: str) -> bool:
        return path in inventory if inventory is not None else (repo / path).is_file()

    for source in sources:
        tests = [
            candidate
            for candidate in test_candidates(source)
            if (candidate == source and source not in deleted) or present(candidate)
        ]
        for test in policy.mappings.get(prefix + source, ()):
            if not test.startswith(prefix):
                raise HarnessError(
                    "workspace_policy_invalid",
                    detail={"key": "verify.mappings", "reason": "different_repository"},
                )
            local = test.removeprefix(prefix)
            if source not in deleted or present(local):
                tests.append(local)
        if not tests:
            untested.append(prefix + source)
        if by_source is not None:
            by_source[prefix + source] = {prefix + test for test in tests}
        selected.update(tests)
    for test in selected:
        path = repo / test
        if inventory is not None:
            valid = test in inventory
        else:
            valid = (
                path.is_file() and path.resolve() == path and path.is_relative_to(repo)
            )
        if not valid:
            raise HarnessError(
                "workspace_policy_invalid",
                detail={"key": "verify.mappings", "reason": "invalid_target"},
            )
    return Selection(
        sorted(t for t in selected if t.endswith(".py")),
        sorted(t for t in selected if not t.endswith(".py")),
        untested,
    )


def _run_step(
    name: str,
    repo: Path,
    workspace: Path,
    cmd: list[str],
    *,
    timeout: int = 60,
    only: str = "",
) -> StepResult:
    """With `only`, a tool that got to its end has found nothing but the lines that fit."""
    t0 = time.monotonic()
    repo_label = (
        repo.name if repo == workspace else repo.relative_to(workspace).as_posix()
    )
    try:
        passed, stdout, stderr = run_tool(cmd, repo, timeout)
        if only and re.search(r"^\d+ errors?, ", stdout, re.M):
            rows = [row for row in stdout.splitlines() if re.search(only, row)]
            passed, stdout, stderr = not rows, "\n".join(rows), ""
        dt = round((time.monotonic() - t0) * 1000.0, 1)
        combined = (stdout + "\n" + stderr).strip()
        # Keep failure output concise and actionable.
        if len(combined) > 3000:
            combined = combined[:2900] + "\n... (truncated)"
        return StepResult(
            name=name,
            repo=repo_label,
            status="passed" if passed else "failed",
            duration_ms=dt,
            command=cmd,
            output=combined,
        )
    except subprocess.TimeoutExpired:
        dt = round((time.monotonic() - t0) * 1000.0, 1)
        return StepResult(
            name=name,
            repo=repo_label,
            status="timeout",
            duration_ms=dt,
            command=cmd,
            output=f"Timed out after {timeout}s.",
        )
    except OSError as exc:
        dt = round((time.monotonic() - t0) * 1000.0, 1)
        return StepResult(
            name=name,
            repo=repo_label,
            status="unavailable_runner",
            duration_ms=dt,
            command=cmd,
            output=f"Could not execute tool: {type(exc).__name__}",
        )


def plan_tests(
    ws: Path,
    grouped: dict[Path, list[str]],
    policy: verify_policy.VerifyPolicy,
    *,
    by_source: dict[str, set[str]] | None = None,
    deleted: dict[Path, set[str]] | None = None,
) -> tuple[dict[Path, list[verify_plan.Plan]], list[str]]:
    selections: dict[Path, Selection] = {}
    for repo, files in grouped.items():
        removed = (deleted or {}).get(repo, set())
        selections[repo] = select_tests(
            ws,
            repo,
            [*files, *sorted(removed)],
            policy,
            by_source=by_source,
            deleted=removed,
        )
    plans: dict[Path, list[verify_plan.Plan]] = {}
    for repo, sel in sorted(selections.items()):
        if not sel.python and not sel.node:
            plans[repo] = []
            continue
        inputs = verify_plan.snapshot(repo, grouped[repo], sel.python, sel.node)
        plans[repo] = [
            verify_plan.resolve(ws, repo, name, files, policy, inputs)
            for name, files in (
                (verify_plan.PYTEST, sel.python),
                (verify_plan.NODE, sel.node),
            )
            if files
        ]
    return plans, sorted(p for sel in selections.values() for p in sel.untested)


def receipt_plans(ws: Path, rec: dict[str, Any]) -> list[verify_plan.Plan]:
    grouped = group_by_repo(ws, rec["targets"])
    plans, _ = plan_tests(ws, grouped, verify_policy.load(ws))
    return [plan for batch in plans.values() for plan in batch]


def matches_receipt(ws: Path, rec: dict[str, Any]) -> bool:
    """Check all declared commands and inputs before reusing a test receipt."""
    return verify_plan.matches(rec["steps"], receipt_plans(ws, rec))


def proof_refusals(
    ws: Path, asks: Sequence[tuple[dict[str, Any], bool]]
) -> dict[tuple[str, bool], str]:
    """Validate a batch against its recorded trees and today's effective settings."""
    from harness_core import proof_plan

    return proof_plan.refusals(ws, asks)


def compare_paths(
    config: paths.HarnessPaths,
    ws: Path,
    grouped: dict[Path, list[str]],
    *,
    include_sensors: bool = True,
    ruleset: Ruleset | None = None,
    scan: WorkspaceScan | None = None,
) -> changed_findings.Comparison:
    owner = scan or WorkspaceScan(config)
    return changed_findings.compare(
        ws,
        grouped,
        _find_tool,
        owner.review,
        include_sensors=include_sensors,
        ruleset=ruleset,
        local_rules=owner.ruleset,
    )


def _still_imported(ws: Path, targets: Sequence[str]) -> list[StepResult]:
    """Who still imports a Python file that is gone. Whatever else is wrong with those files isn't of this change."""
    lost = [t for t in targets if t.endswith(".py") and not (ws / t).exists()]
    steps: list[StepResult] = []
    for repo, files in group_by_repo(ws, lost, include_missing=True).items():
        pyright = _find_tool(repo, "pyright")
        if not pyright or not needs.fits("pyright", repo):
            continue
        paths_ = map(Path, files)
        stems = {p.parent.name if p.stem == "__init__" else p.stem for p in paths_}
        names = f"({'|'.join(map(re.escape, sorted(stems)))})"
        lines = f"^[[:space:]]*(from|import)[[:space:]].*{names}", f"^[[:space:]]+{names}( as [[:alnum:]_]+)?,?$"  # fmt: skip
        asked = "grep", "--untracked", "-lzwE", "-e", lines[0], "-e", lines[1], "--", "*.py"  # fmt: skip
        if found := [*filter(None, git(repo, *asked, missing=True).decode().split("\0"))]:
            only = rf'"([\w.]+\.)?{names}" (could not be resolved|is unknown import symbol)'  # fmt: skip
            steps.append(_run_step("still-imported", repo, ws, [*pyright, *found], timeout=90, only=only))  # fmt: skip
    return steps


def verify_changed(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    raw_paths: Sequence[str | Path] = (),
    *,
    run_tests: bool = True,
    whole_tree: bool = False,
    fix_format: bool = False,
    use_cache: bool = True,
    retry_flaky: bool = True,
    max_receipt_age_s: int = receipts.DEFAULT_RECEIPT_MAX_AGE_S,
    strict_check: StrictCheck | None = None,
) -> dict[str, Any]:
    """Run fast, path-scoped verification (AST sensors + lint + typecheck + mapped tests) with Tree-SHA receipts."""
    ws = workspace.resolve()
    t_start = time.monotonic()
    if raw_paths:
        targets = sorted(
            {
                p
                for raw in raw_paths
                if (p := radar.normalize_claim_path(ws, raw)) is not None
            }
        )
    else:
        claims, _ = radar.active_claims(config, ws)
        targets = radar.owned_paths(claims, radar.actor_ids(actor))

    if not targets:
        return {
            "ok": False,
            "status": "usage_error",
            "workspace": str(ws),
            "targets": [],
            "sensor_findings": [],
            "steps": [],
            "actionable_failures": [],
            "flaky_warnings": [],
            "cached": False,
            "receipt_id": None,
            "tree_sha": None,
            "duration_ms": 0.0,
            "hint": "Pass explicit paths or claim files with `harness radar claim` first.",
        }

    policy = strict_check.policy if strict_check else verify_policy.load(ws)
    grouped = strict_check.grouped if strict_check else group_by_repo(ws, targets)
    steps: list[StepResult] = []
    if fix_format:
        t_fix = time.monotonic()
        red = compare_paths(config, ws, grouped).comments
        if red:
            count, gone = sum(len(some) for one in red.values() for some in one.values()), comments.delete(red)  # fmt: skip
            took = round((time.monotonic() - t_fix) * 1000.0, 1)
            steps.append(StepResult(f"{gone} of {count} comments deleted", ws.name, "passed", took, [], ""))  # fmt: skip
        for repo, files in grouped.items():
            py = [f for f in files if f.endswith(".py")]
            if py and needs.fits("ruff", repo) and (tool := _find_tool(repo, "ruff")):  # fmt: skip
                steps.append(_run_step("ruff-format", repo, ws, [*tool, "format", *py]))
    comparison = (
        changed_findings.Comparison()
        if whole_tree
        else compare_paths(config, ws, grouped)
    )
    from harness_core import unmapped

    if strict_check:
        plans, untested = strict_check.plans, strict_check.untested
        gaps = strict_check.gaps()
    else:
        plans, untested = (
            plan_tests(ws, grouped, policy) if run_tests else ({}, targets)
        )
        gaps = unmapped.import_gaps(config, ws, grouped, plans, policy)
    from harness_core import proof_plan

    expected = [plan for batch in plans.values() for plan in batch]
    fingerprint = receipts.compute_tree_fingerprint(ws, targets)
    if not whole_tree:
        fingerprint = comparison.fingerprint(fingerprint)
    if use_cache and not fix_format and not comparison.errors and not comparison.new:
        cached = receipts.lookup_fresh_receipt(
            config,
            ws,
            fingerprint=fingerprint,
            require_tests=bool(expected),
            expected=expected if run_tests else None,
            allow_local_steps=not whole_tree and strict_check is None,
            max_age_s=max_receipt_age_s,
        )
        if cached is not None and (
            not run_tests or bool(cached["run_tests"]) == bool(expected)
        ):
            duration_ms = round((time.monotonic() - t_start) * 1000.0, 1)
            telemetry.record(
                config,
                ws,
                actor,
                "verify_changed",
                ok=True,
                duration_ms=duration_ms,
                count=0,
                meta={
                    "targets": len(targets),
                    "steps": len(cached["steps"]),
                    "cache_hit": True,
                    "receipt_id": cached["receipt_id"],
                    "tree_sha": fingerprint.tree_sha,
                },
            )
            return {
                "ok": True,
                "status": "passed" if expected else "untested",
                **comparison.report(),
                "untested": untested,
                "import_gaps": gaps,
                "workspace": str(ws),
                "targets": targets,
                "sensor_findings": cached["sensor_findings"],
                "steps": cached["steps"],
                "actionable_failures": [],
                "flaky_warnings": list(cached.get("flaky_warnings", [])),
                "cached": True,
                "receipt_id": cached["receipt_id"],
                "tree_sha": fingerprint.tree_sha,
                "receipt": cached,
                "verification_proof": proof_plan.recorded(cached, targets),
                "duration_ms": duration_ms,
            }

    subjects = group_by_repo(ws, targets, include_missing=True) if expected else {}
    before = proof_plan.observe(subjects, plans, fingerprint, ws) if expected else {}
    final = plans
    findings = (
        [f.to_dict() for f in sensors.scan_paths(ws, targets)]
        if whole_tree
        else comparison.findings("sensor")
    )
    flaky_warnings: list[str] = []
    known_flaky: set[tuple[str, str, str]] = (
        receipts.known_flaky_steps(config, ws) if (run_tests and retry_flaky) else set()
    )
    pending: list[Callable[[], None]] = []

    def record_retry[**P](
        write: Callable[P, None], *args: P.args, **kwargs: P.kwargs
    ) -> None:
        if strict_check and strict_check.submit:
            pending.append(partial(write, *args, **kwargs))
        else:
            write(*args, **kwargs)

    def _run_test_with_flaky_retry(plan: verify_plan.Plan) -> StepResult:
        name = plan.name
        res = plan.execute()
        if (
            res.status == "failed"
            and retry_flaky
            and (res.repo, name, fingerprint.targets_hash) in known_flaky
        ):
            record_retry(
                receipts.record_step_attempt,
                config,
                ws,
                repo=res.repo,
                step_name=name,
                targets_hash=fingerprint.targets_hash,
                tree_sha=fingerprint.tree_sha,
                ok=False,
                duration_ms=res.duration_ms,
            )
            retry_res = plan.execute().after_retry(res)
            record_retry(
                telemetry.record,
                config,
                ws,
                actor,
                "flaky_test_retry",
                ok=retry_res.ok,
                duration_ms=retry_res.duration_ms,
                rule=name,
                meta={"repo": res.repo, "recovered": retry_res.ok},
            )
            if retry_res.ok:
                flaky_warnings.append(
                    f"FLAKY TEST RECOVERED ON RETRY: {res.repo}/{name} failed first attempt "
                    f"and passed on 1x quarantine retry — fix or stabilize this test."
                )
                return replace(
                    retry_res,
                    duration_ms=round(res.duration_ms + retry_res.duration_ms, 1),
                    output=f"[flaky-retry-recovered] {retry_res.output}".strip(),
                )
            return retry_res
        return res

    steps += _still_imported(ws, targets)
    for repo, repo_paths in sorted(grouped.items()):
        py_files = [p for p in repo_paths if p.endswith(".py")]
        ts_js_files = [
            p for p in repo_paths if p.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs"))
        ]

        if py_files:
            ruff = _find_tool(repo, "ruff")
            if ruff:
                only = () if needs.fits("ruff", repo) else changed_findings.REAL
                if whole_tree and not fix_format and not only:
                    steps.append(
                        _run_step(
                            "ruff-format",
                            repo,
                            ws,
                            [*ruff, "format", "--check", *py_files],
                        )
                    )
                if whole_tree:
                    steps.append(
                        _run_step(
                            "ruff-check", repo, ws, [*ruff, "check", *only, *py_files]
                        )  # fmt: skip
                    )

            pyright = _find_tool(repo, "pyright")
            if pyright and needs.fits("pyright", repo):
                steps.append(
                    _run_step("pyright", repo, ws, [*pyright, *py_files], timeout=90)
                )

        for plan in plans.get(repo, []):
            result = _run_test_with_flaky_retry(plan)
            steps.append(replace(result, plan_hash=plan.signature))

        if ts_js_files:
            for linter in ("oxlint", "eslint"):
                lbin = needs.fits(linter, repo) and _find_tool(repo, linter)
                if lbin:
                    steps.append(_run_step(linter, repo, ws, [*lbin, *ts_js_files]))
                    break

    if (
        not whole_tree
        and receipts.compute_tree_fingerprint(ws, targets).files_digest
        != fingerprint.files_digest
    ):
        comparison.errors.append(
            "Selected files changed during verification. Verify again."
        )
    reuse_error = ""
    changed_inputs: set[str] = set()
    if expected and all(s.ok for s in steps):
        final, _ = plan_tests(
            ws, grouped, policy, deleted=strict_check.deleted if strict_check else None
        )
        current = [plan for batch in final.values() for plan in batch]
        if current != expected:
            steps.append(
                StepResult(
                    "test-plan",
                    ws.name,
                    "unverified",
                    0,
                    [],
                    "Mapped tests or runner changed during verification. Verify again.",
                )
            )
        elif any(p.inputs.scope == "unknown" for p in (*expected, *current)):
            reuse_error = verify_inputs.UNREADABLE
        elif any(a.inputs != b.inputs for a, b in zip(expected, current, strict=True)):
            reuse_error = verify_inputs.MOVED
            for repo, batch in plans.items():
                if batch:
                    changed_inputs.update(
                        (repo / name).relative_to(ws).as_posix()
                        for name in batch[0].inputs.changes(final[repo][0].inputs)
                    )

    all_ok = (
        not findings
        and not comparison.new
        and not comparison.errors
        and all(s.ok for s in steps)
    )
    tests_executed = bool(expected) and all_ok
    outcomes = {s.status for s in steps}
    status = next(
        (
            kind
            for kind in ("timeout", "failed", "unavailable_runner", "unverified")
            if kind in outcomes
        ),
        "failed" if findings else "passed" if tests_executed else "untested",
    )
    if comparison.errors:
        status = "unverified"
    elif comparison.new and status == "untested":
        status = "failed"
    duration_ms = round((time.monotonic() - t_start) * 1000.0, 1)
    finding_dicts = findings
    step_dicts = [s.to_dict() for s in steps]
    for step, plan in zip(
        (s for s in step_dicts if s["name"] in (verify_plan.PYTEST, verify_plan.NODE)),
        expected,
        strict=True,
    ):
        if reuse_error:
            step["reuse_error"] = reuse_error
        if plan.inputs.scope == "plain":
            step["input_note"] = verify_inputs.PLAIN_NOTE
    if strict_check and strict_check.required:
        strict_check.validate(
            {"ok": all_ok, "run_tests": tests_executed, "steps": step_dicts}, gaps
        )
        if strict_check.submit and all_ok and not strict_check.satisfied:
            return {"ok": False, "steps": step_dicts, "receipt_id": None}
    live_plan = (
        proof_plan.record(
            ws,
            fingerprint,
            subjects,
            plans,
            policy,
            before,
            proof_plan.observe(subjects, plans, fingerprint, ws),
            changed_inputs,
            reuse_error,
            final,
            check_deletions=bool(strict_check and strict_check.deleted),
        )
        if tests_executed
        else None
    )
    if (
        strict_check
        and strict_check.submit
        and all_ok
        and live_plan
        and live_plan.get("settings_issue")
    ):
        strict_check.satisfied = False
        strict_check.note = ""
        strict_check.failures.append(
            dict(
                category="verify",
                rule=proof_plan.POLICY_DIRTY,
                path=".harness.toml",
                line=1,
                message=proof_plan.explain(
                    proof_plan.LOCAL,
                    {"proof_plan": live_plan},
                    targets=targets,
                    command="harness verify --no-cache",
                ),
                fix="Satisfy the checks required by the landing line before submitting.",
                command="",
            )
        )
        return {"ok": False, "steps": step_dicts, "receipt_id": None}
    if strict_check and live_plan and not strict_check.check_inputs(live_plan):
        return {"ok": False, "steps": step_dicts, "receipt_id": None}
    for write in pending:
        write()
    failed_in = {"" if s.name == "test-plan" else s.repo for s in steps if not s.ok}
    if comparison.errors:
        failed_in.add("")
    if lines := [str(row["path"]) for row in (*findings, *comparison.new)]:
        places = group_by_repo(ws, lines, include_missing=True)
        failed_in.update(at.relative_to(ws).as_posix() for at in places)
    saved_receipt = receipts.save_receipt(
        config,
        ws,
        actor,
        fingerprint=fingerprint,
        targets=targets,
        sensor_findings=finding_dicts,
        steps=step_dicts,
        ok=all_ok,
        duration_ms=duration_ms,
        run_tests=(run_tests and tests_executed),
        unselected_importers=gaps["count"],
        proof_plan=live_plan,
        failed_in=failed_in,
    )
    actionable = receipts.format_actionable_failures(
        sensor_findings=finding_dicts,
        leak_hits=comparison.findings("leak"),
        failed_steps=step_dicts,
    )
    telemetry.record(
        config,
        ws,
        actor,
        "verify_changed",
        ok=all_ok,
        duration_ms=duration_ms,
        count=len(findings),
        meta={
            "targets": len(targets),
            "steps": len(steps),
            "cache_hit": False,
            "receipt_id": saved_receipt["receipt_id"],
            "tree_sha": fingerprint.tree_sha,
            "status": status,
            "failed_steps": [s.name for s in steps if not s.ok],
        },
    )
    if changed_inputs:
        sample = ", ".join(repr(p) for p in sorted(changed_inputs)[:3])
        for step in step_dicts:
            if step.get("reuse_error"):
                step["reuse_error"] += (
                    f" Changed paths ({len(changed_inputs)}): {sample}"
                )
    elif reuse_error == verify_inputs.UNREADABLE:
        detail = live_plan or saved_receipt["proof_plan"]
        for step in step_dicts:
            if step.get("reuse_error"):
                step["reuse_error"] += " " + detail.get("detail", "input unavailable")
                if detail.get("paths"):
                    step["reuse_error"] += " " + repr(detail["paths"])
    return {
        "ok": all_ok,
        "status": status,
        **comparison.report(),
        "untested": untested,
        "import_gaps": gaps,
        "workspace": str(ws),
        "targets": targets,
        "sensor_findings": finding_dicts,
        "steps": step_dicts,
        "actionable_failures": actionable,
        "flaky_warnings": flaky_warnings,
        "cached": False,
        "receipt_id": saved_receipt["receipt_id"],
        "tree_sha": fingerprint.tree_sha,
        "receipt": saved_receipt,
        "verification_proof": proof_plan.recorded(
            saved_receipt | {"proof_plan": live_plan}, targets
        ),
        "duration_ms": duration_ms,
    }
