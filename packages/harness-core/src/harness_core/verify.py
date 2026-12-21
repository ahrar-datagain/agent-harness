"""Changed-files-only fast verification backpressure loop (Theo's `check:changed` pattern).

Runs strictly on the agent's specified or Radar-claimed paths — never sweeps up
unrelated dirty files in a shared checkout and never triggers repo-wide test suites.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from harness_core import (
    mapped_runner,
    paths,
    radar,
    receipts,
    sensors,
    telemetry,
    verify_policy,
)
from harness_core.errors import HarnessError
from harness_core.mapped_runner import StepResult


def group_by_repo(workspace: Path, rel_paths: Sequence[str]) -> dict[Path, list[str]]:
    """Map workspace-relative paths to their owning git repo and repo-relative path."""
    ws = workspace.resolve()
    repos = sorted(radar.discover_repos(ws), key=lambda p: len(p.parts), reverse=True)
    grouped: dict[Path, list[str]] = {}
    for rel in sorted(set(rel_paths)):
        full = ws / rel
        if not full.exists():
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
    for venv_bin in (repo / ".venv/bin" / name, repo / "venv/bin" / name):
        if venv_bin.is_file():
            return [str(venv_bin)]
    for nm_bin in (
        repo / "node_modules/.bin" / name,
        repo / "apps/web/node_modules/.bin" / name,
    ):
        if nm_bin.is_file():
            return [str(nm_bin)]
    if name in ("ruff", "pyright", "pytest") and (repo / "pyproject.toml").is_file():
        uv = shutil.which("uv")
        if uv and (repo / ".venv").is_dir():
            return [uv, "run", "--no-sync", name]
    found = shutil.which(name)
    if found:
        return [found]
    if name in ("ruff", "pyright", "pytest"):
        sibling = Path(sys.executable).parent / name
        if sibling.is_file():
            return [str(sibling)]
    return None


def discover_mapped_python_tests(repo: Path, py_files: Sequence[str]) -> list[str]:
    """Find directly matching test files for changed Python modules without scanning the whole repo."""
    tests: list[str] = []
    seen: set[str] = set()
    for rel in py_files:
        p = Path(rel)
        if p.name.startswith("test_") or p.name.endswith("_test.py"):
            if rel not in seen:
                seen.add(rel)
                tests.append(rel)
            continue
        stem = p.stem
        if stem == "__init__":
            continue
        # Search nearby package tests/ or repo tests/ for test_<stem>.py.
        candidates = [
            repo / "tests" / f"test_{stem}.py",
            p.parent / f"test_{stem}.py",
        ]
        # Monorepo package layout: packages/<pkg>/src/<mod>/foo.py -> packages/<pkg>/tests/test_foo.py
        parts = p.parts
        if len(parts) >= 3 and parts[0] == "packages":
            candidates.append(repo / parts[0] / parts[1] / "tests" / f"test_{stem}.py")
        for cand in candidates:
            full = cand if cand.is_absolute() else (repo / cand)
            if full.is_file():
                rel_t = full.relative_to(repo).as_posix()
                if rel_t not in seen:
                    seen.add(rel_t)
                    tests.append(rel_t)
    return tests


@dataclass(frozen=True)
class Selection:
    python: list[str]
    node: list[str]
    untested: list[str]


def select_tests(
    ws: Path, repo: Path, sources: Sequence[str], policy: verify_policy.VerifyPolicy
) -> Selection:
    """Merge explicit, adjacent and policy-declared tests in the owning checkout."""
    prefix = "" if repo == ws else repo.relative_to(ws).as_posix() + "/"
    selected: set[str] = set()
    untested: list[str] = []
    for source in sources:
        name = Path(source)
        tests: list[str] = []
        if name.suffix == ".py":
            tests = discover_mapped_python_tests(repo, [source])
        elif name.suffix in (".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx"):
            if ".test." in name.name or ".spec." in name.name:
                tests.append(source)
            else:
                for kind in ("test", "spec"):
                    candidate = name.with_suffix(f".{kind}{name.suffix}")
                    if (repo / candidate).is_file():
                        tests.append(candidate.as_posix())
        for test in policy.mappings.get(prefix + source, ()):
            if not test.startswith(prefix):
                raise HarnessError(
                    "workspace_policy_invalid",
                    detail={"key": "verify.mappings", "reason": "different_repository"},
                )
            tests.append(test.removeprefix(prefix))
        if not tests:
            untested.append(prefix + source)
        selected.update(tests)
    for test in selected:
        path = repo / test
        if (
            not path.is_file()
            or path.resolve() != path
            or not path.is_relative_to(repo)
        ):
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
) -> StepResult:
    t0 = time.monotonic()
    repo_label = (
        repo.name if repo == workspace else repo.relative_to(workspace).as_posix()
    )
    try:
        proc = subprocess.run(
            cmd,
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        dt = round((time.monotonic() - t0) * 1000.0, 1)
        combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        # Keep failure output concise and actionable.
        if len(combined) > 3000:
            combined = combined[:2900] + "\n... (truncated)"
        return StepResult(
            name=name,
            repo=repo_label,
            status="passed" if proc.returncode == 0 else "failed",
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


def verify_changed(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    raw_paths: Sequence[str | Path] = (),
    *,
    run_tests: bool = True,
    fix_format: bool = False,
    use_cache: bool = True,
    retry_flaky: bool = True,
    max_receipt_age_s: int = receipts.DEFAULT_RECEIPT_MAX_AGE_S,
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

    policy = verify_policy.load(ws)
    grouped = group_by_repo(ws, targets)
    selections = (
        {repo: select_tests(ws, repo, files, policy) for repo, files in grouped.items()}
        if run_tests
        else {}
    )
    untested = (
        sorted(p for sel in selections.values() for p in sel.untested)
        if run_tests
        else targets
    )
    expected = {
        (repo.name if repo == ws else repo.relative_to(ws).as_posix(), name): files
        for repo, sel in selections.items()
        for name, files in (("pytest-mapped", sel.python), ("node-test", sel.node))
        if files
    }
    fingerprint = receipts.compute_tree_fingerprint(ws, targets)
    if use_cache and not fix_format:
        cached = receipts.lookup_fresh_receipt(
            config,
            ws,
            fingerprint=fingerprint,
            require_tests=bool(expected),
            max_age_s=max_receipt_age_s,
        )
        if cached is not None and (
            not run_tests
            or expected
            == {
                (step["repo"], step["name"]): step["command"][
                    step["command"].index("--") + 1 :
                ]
                for step in cached["steps"]
                if step.get("name") in ("pytest-mapped", "node-test")
                and step.get("idle_seconds") == policy.test_idle_seconds
                and "--" in step.get("command", [])
            }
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
                "untested": untested,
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
                "duration_ms": duration_ms,
            }

    # 1. Architectural AST sensors (<100ms, always runs first).
    findings = sensors.scan_paths(ws, targets)
    steps: list[StepResult] = []
    flaky_warnings: list[str] = []
    known_flaky: set[tuple[str, str, str]] = (
        receipts.known_flaky_steps(config, ws) if (run_tests and retry_flaky) else set()
    )

    def _run_test_with_flaky_retry(
        name: str, repo: Path, cmd: list[str], tests: list[str]
    ) -> StepResult:
        def run() -> StepResult:
            label = repo.name if repo == ws else repo.relative_to(ws).as_posix()
            run_tests = (
                mapped_runner.run_pytest
                if name == "pytest-mapped"
                else mapped_runner.run_node
            )
            return run_tests(repo, label, cmd, tests, policy.test_idle_seconds)

        res = run()
        if (
            res.status == "failed"
            and retry_flaky
            and (res.repo, name, fingerprint.targets_hash) in known_flaky
        ):
            # Record initial failure so history never forgets the flake, then retry ONCE.
            receipts.record_step_attempt(
                config,
                ws,
                repo=res.repo,
                step_name=name,
                targets_hash=fingerprint.targets_hash,
                tree_sha=fingerprint.tree_sha,
                ok=False,
                duration_ms=res.duration_ms,
            )
            retry_res = run()
            telemetry.record(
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

    for repo, repo_paths in sorted(grouped.items(), key=lambda kv: str(kv[0])):
        py_files = [p for p in repo_paths if p.endswith(".py")]
        selection = selections.get(repo)
        ts_js_files = [
            p for p in repo_paths if p.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs"))
        ]

        if py_files:
            ruff = _find_tool(repo, "ruff")
            if ruff:
                if fix_format:
                    steps.append(
                        _run_step("ruff-format", repo, ws, [*ruff, "format", *py_files])
                    )
                else:
                    steps.append(
                        _run_step(
                            "ruff-format",
                            repo,
                            ws,
                            [*ruff, "format", "--check", *py_files],
                        )
                    )
                steps.append(
                    _run_step("ruff-check", repo, ws, [*ruff, "check", *py_files])
                )

            pyright = _find_tool(repo, "pyright")
            if pyright and (repo / "pyproject.toml").is_file():
                steps.append(
                    _run_step("pyright", repo, ws, [*pyright, *py_files], timeout=90)
                )

        if selection and selection.python:
            pytest_bin = _find_tool(repo, "pytest")
            if pytest_bin:
                steps.append(
                    _run_test_with_flaky_retry(
                        "pytest-mapped", repo, pytest_bin, selection.python
                    )
                )

        if selection and selection.node:
            node = shutil.which("node")
            if node:
                steps.append(
                    _run_test_with_flaky_retry(
                        "node-test", repo, [node, "--test"], selection.node
                    )
                )

        if ts_js_files:
            for linter in ("oxlint", "eslint"):
                lbin = _find_tool(repo, linter)
                if lbin:
                    steps.append(_run_step(linter, repo, ws, [*lbin, *ts_js_files]))
                    break

    if fix_format:
        # Recompute tree fingerprint after formatting writes so the receipt matches disk.
        fingerprint = receipts.compute_tree_fingerprint(ws, targets)

    all_ok = not findings and all(s.ok for s in steps)
    tests_executed = any(s.name in ("pytest-mapped", "node-test") for s in steps)
    outcomes = {s.status for s in steps}
    status = next(
        (
            kind
            for kind in ("timeout", "failed", "unavailable_runner", "unverified")
            if kind in outcomes
        ),
        "failed" if findings else "passed" if tests_executed else "untested",
    )
    duration_ms = round((time.monotonic() - t_start) * 1000.0, 1)
    finding_dicts = [f.to_dict() for f in findings]
    step_dicts = [s.to_dict() for s in steps]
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
    )
    actionable = receipts.format_actionable_failures(
        sensor_findings=finding_dicts,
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
    return {
        "ok": all_ok,
        "status": status,
        "untested": untested,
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
        "duration_ms": duration_ms,
    }
