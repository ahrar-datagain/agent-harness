"""Deterministic Lead landing pipeline for isolated worktree branches (`harness land`).

Evaluates (and optionally applies) landing a writer branch or worktree onto an integration
target (e.g. `origin/qa`) without mutating the working tree during preflight:
1. Measures ahead/behind divergence and exact changed files vs merge-base.
2. Runs zero-mutation `git merge-tree --write-tree` to detect exact merge conflicts upfront.
3. Inspects newly added Alembic migrations via AST against the target ref's real linear head
   and produces an exact `down_revision` re-chain plan (or applies it with `--rechain-migrations`).
4. Runs secret/private leak scan on the full commit range diff and AST architectural sensors.
5. With `--apply`, safely lands the clean commits via cherry-pick and closes migration slots.
"""

from __future__ import annotations

import ast
import io
import re
import subprocess
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast

from harness_core import (
    consult,
    gc,
    leak,
    locks,
    paths,
    radar,
    receipts,
    routes,
    sensors,
    telemetry,
    ui_proof,
    verify,
    work,
)
from harness_core.errors import HarnessError


def _run_git(
    repo: Path, args: list[str], *, timeout: int = 15
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _resolve_target_repo(workspace: Path, repo_rel: str) -> tuple[Path, str]:
    ws = workspace.resolve()
    repos = radar.discover_repos(ws)
    if repo_rel:
        for r in repos:
            rel = "" if r == ws else r.relative_to(ws).as_posix()
            canon = receipts.canonical_repo_key(r, ws)
            if repo_rel in (r.name, rel, canon):
                return r, canon
        cand = (ws / repo_rel).resolve()
        if cand.is_dir() and (cand / ".git").exists():
            return cand, receipts.canonical_repo_key(cand, ws)
        raise HarnessError(
            "repo_not_found", detail={"repo": repo_rel, "workspace": str(ws)}
        )
    if len(repos) == 1:
        r = repos[0]
        return r, receipts.canonical_repo_key(r, ws)
    raise HarnessError(
        "repo_required",
        detail={"repos": [r.name for r in repos]},
    )


def _resolve_source(repo: Path, source: str) -> tuple[str, str, Path | None]:
    """Resolve source (branch, ref, SHA, or worktree path) to (sha, label, worktree_path)."""
    cand = Path(source)
    if cand.is_dir() and (cand / ".git").exists():
        sha_p = _run_git(cand, ["rev-parse", "HEAD"])
        br_p = _run_git(cand, ["branch", "--show-current"])
        if sha_p.returncode != 0:
            raise HarnessError("invalid_source", detail={"worktree": str(cand)})
        label = br_p.stdout.strip() or sha_p.stdout.strip()[:10]
        return sha_p.stdout.strip(), label, cand.resolve()
    sha_p = _run_git(repo, ["rev-parse", "--verify", source])
    if sha_p.returncode != 0:
        raise HarnessError(
            "invalid_source",
            detail={"source": source, "repo": repo.name},
        )
    return sha_p.stdout.strip(), source, None


def _merge_tree_preview(
    repo: Path, into_sha: str, source_sha: str
) -> tuple[str, list[str], str]:
    """Run read-only `git merge-tree --write-tree` returning `(predicted_tree_oid, conflicting_paths, error)`."""
    proc = _run_git(
        repo,
        ["merge-tree", "--write-tree", "--name-only", into_sha, source_sha],
        timeout=30,
    )
    lines = proc.stdout.splitlines()
    if proc.returncode == 0:
        pred_tree = lines[0].strip() if lines else ""
        if not pred_tree:
            return "", [], "git merge-tree returned exit 0 with empty tree OID."
        return pred_tree, [], ""
    conflicts: list[str] = []
    # Lines between the tree OID (line 0) and the first blank line are conflicting paths.
    for line in lines[1:]:
        if not line.strip():
            break
        conflicts.append(line.strip())
    if not conflicts:
        for line in lines:
            if "CONFLICT" in line:
                conflicts.append(line.strip())
    if conflicts:
        return "", sorted(set(conflicts)), ""
    err_detail = (proc.stderr or proc.stdout or "").strip()[:200]
    return (
        "",
        [],
        f"git merge-tree failed (exit {proc.returncode}): {err_detail or 'unknown error'}",
    )


def _rewrite_down_revision(path: Path, old_rev: str, new_rev: str) -> bool:
    """Safely rewrite a top-level string `down_revision` literal verified by AST."""
    text = path.read_text(encoding="utf-8")
    tree = ast.parse(text, filename=path.name)
    target_line: int | None = None
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == "down_revision"
            and isinstance(node.value, ast.Constant)
            and node.value.value == old_rev
        ):
            target_line = node.lineno
            break
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "down_revision"
            and isinstance(node.value, ast.Constant)
            and node.value.value == old_rev
        ):
            target_line = node.lineno
            break
    if target_line is None:
        return False
    lines = text.splitlines(keepends=True)
    idx = target_line - 1
    updated_line, count = re.subn(
        rf"""(["']){re.escape(old_rev)}\1""",
        rf"\g<1>{new_rev}\g<1>",
        lines[idx],
        count=1,
    )
    if count != 1:
        return False
    lines[idx] = updated_line
    new_text = "".join(lines)
    # Re-parse with AST to guarantee valid syntax and exact expected revision header.
    rev, downs = sensors.parse_alembic_source(new_text, filename=path.name)
    if not rev or downs != (new_rev,):
        return False
    path.write_text(new_text, encoding="utf-8")
    return True


def _inspect_range_migrations(
    repo: Path, merge_base: str, source_sha: str, into_ref: str
) -> dict[str, Any]:
    """Detect newly added Alembic migrations in merge_base..source_sha and check linear chaining vs into_ref."""
    added_p = _run_git(
        repo,
        ["diff", "--name-only", "--diff-filter=A", f"{merge_base}..{source_sha}"],
    )
    if added_p.returncode != 0:
        return {"added": [], "rechain_needed": [], "target_heads": {}}
    mig_files = [
        line.strip()
        for line in added_p.stdout.splitlines()
        if line.strip().endswith(".py")
        and Path(line.strip()).name != "__init__.py"
        and len(line.strip().split("/")) >= 3
        and line.strip().split("/")[-2] == "versions"
        and line.strip().split("/")[-3] in ("alembic", "migrations")
    ]
    if not mig_files:
        return {"added": [], "rechain_needed": [], "target_heads": {}}

    by_dir: dict[str, list[dict[str, Any]]] = {}
    for rel in sorted(mig_files):
        show = _run_git(repo, ["show", f"{source_sha}:{rel}"])
        if show.returncode != 0:
            continue
        rev, downs = sensors.parse_alembic_source(show.stdout, filename=Path(rel).name)
        if not rev:
            continue
        vdir = str(Path(rel).parent)
        by_dir.setdefault(vdir, []).append(
            {"path": rel, "revision": rev, "down_revisions": list(downs)}
        )

    target_heads: dict[str, list[str]] = {}
    rechain_needed: list[dict[str, Any]] = []
    added_all: list[dict[str, Any]] = []
    for vdir, items in by_dir.items():
        added_all.extend(items)
        added_revs = {item["revision"] for item in items}
        _, heads = locks.git_alembic_graph_at_ref(repo, vdir, into_ref)
        target_heads[vdir] = list(heads)
        if len(heads) != 1:
            continue
        target_head = heads[0]
        # Any new migration whose parent is NOT another new migration in this same slice
        # must chain directly onto target_head.
        for item in items:
            downs = item["down_revisions"]
            if (
                len(downs) == 1
                and downs[0] not in added_revs
                and downs[0] != target_head
            ):
                rechain_needed.append(
                    {
                        "path": item["path"],
                        "revision": item["revision"],
                        "current_down": downs[0],
                        "target_down": target_head,
                    }
                )
    return {
        "added": added_all,
        "rechain_needed": rechain_needed,
        "target_heads": target_heads,
    }


def _scan_commit_sensors(
    repo: Path, source_sha: str, changed_files: list[str]
) -> tuple[list[dict[str, Any]], str]:
    """Run AST sensors on existing committed files from `source_sha` via one batched `git archive` call.

    Returns `(findings, scan_error)`. Distinguishes scanner failures from clean scans so deleted files
    or archive errors can never silently bypass verification.
    """
    scannable = [
        p
        for p in changed_files
        if Path(p).suffix.lower()
        in (".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".sh", ".bash")
    ]
    if not scannable:
        return [], ""

    # Filter out paths deleted in `source_sha` so `git archive` never fails with exit 128 on deleted files!
    ls = _run_git(repo, ["ls-tree", "-r", "--name-only", source_sha, "--", *scannable])
    if ls.returncode != 0:
        return (
            [],
            f"git ls-tree failed on {source_sha[:12]}: {(ls.stderr or ls.stdout).strip()[:200]}",
        )
    existing_scannable = [ln.strip() for ln in ls.stdout.splitlines() if ln.strip()]
    if not existing_scannable:
        return [], ""

    # Include touched Alembic/migrations directories so multi-head analysis sees the full dir.
    archive_paths: set[str] = set(existing_scannable)
    for rel in existing_scannable:
        parts = rel.split("/")
        if (
            len(parts) >= 3
            and parts[-2] == "versions"
            and parts[-3] in ("alembic", "migrations")
        ):
            archive_paths.add(str(Path(rel).parent))
    try:
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "archive",
                "--format=tar",
                source_sha,
                "--",
                *sorted(archive_paths),
            ],
            capture_output=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return [], f"git archive failed for AST scan on {source_sha[:12]}: {exc}"
    if proc.returncode != 0 or not proc.stdout:
        err_msg = (proc.stderr or b"").decode("utf-8", errors="replace").strip()[:200]
        return (
            [],
            f"git archive exited {proc.returncode} on {source_sha[:12]}: {err_msg or 'empty archive'}",
        )
    with TemporaryDirectory(prefix="harness-land-ast-") as tmp:
        root = Path(tmp)
        try:
            with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:") as tf:
                tf.extractall(root, filter="data")
        except (tarfile.TarError, OSError) as exc:
            return (
                [],
                f"failed to extract archive for AST scan on {source_sha[:12]}: {exc}",
            )
        cfg_file = repo / ".harness-sensors.json"
        if cfg_file.is_file():
            try:
                (root / ".harness-sensors.json").write_bytes(cfg_file.read_bytes())
            except OSError:
                pass
        return [f.to_dict() for f in sensors.scan_paths(root, existing_scannable)], ""


def land_branch(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    source: str,
    *,
    into_ref: str = "",
    repo_rel: str = "",
    rechain_migrations: bool = False,
    run_tests: bool = False,
    apply: bool = False,
    cleanup: bool = False,
    check_callers: bool = False,
    require_visual: bool = False,
    require_visual_review: bool = False,
    work_id: str = "",
    require_proof: bool = False,
    require_walkthrough: bool = False,
    require_evaluator: bool = False,
    expected_environment: str = "",
    expected_frontend_sha: str = "",
    expected_backend_sha: str = "",
    expected_deployment_id: str = "",
    ruleset: leak.Ruleset | None = None,
) -> dict[str, Any]:
    """Run deterministic pre-landing checks (and optional clean cherry-pick apply) for a branch/worktree."""
    ws = workspace.resolve()
    repo, repo_key = _resolve_target_repo(ws, repo_rel)
    target_ref = locks.resolve_default_base_ref(repo, into_ref)
    target_sha_p = _run_git(repo, ["rev-parse", "--verify", target_ref])
    if target_sha_p.returncode != 0:
        raise HarnessError(
            "invalid_target",
            detail={"target_ref": target_ref, "repo": repo.name},
        )
    target_sha = target_sha_p.stdout.strip()
    source_sha, source_label, source_wt = _resolve_source(repo, source)

    mb_p = _run_git(repo, ["merge-base", target_sha, source_sha])
    if mb_p.returncode != 0:
        raise HarnessError(
            "no_merge_base",
            detail={"target_ref": target_ref, "source": source_label},
        )
    merge_base = mb_p.stdout.strip()

    counts_p = _run_git(
        repo, ["rev-list", "--left-right", "--count", f"{target_sha}...{source_sha}"]
    )
    behind, ahead = 0, 0
    if counts_p.returncode == 0:
        parts = counts_p.stdout.strip().split()
        if len(parts) == 2:
            behind, ahead = int(parts[0]), int(parts[1])

    commits_p = _run_git(repo, ["rev-list", "--reverse", f"{merge_base}..{source_sha}"])
    commits = [c.strip() for c in commits_p.stdout.splitlines() if c.strip()]

    files_p = _run_git(repo, ["diff", "--name-only", f"{merge_base}..{source_sha}"])
    changed_files = [f.strip() for f in files_p.stdout.splitlines() if f.strip()]

    predicted_tree_sha, conflicts, merge_tree_error = (
        _merge_tree_preview(repo, target_sha, source_sha) if ahead > 0 else ("", [], "")
    )
    migrations = _inspect_range_migrations(repo, merge_base, source_sha, target_ref)

    # Leak scan on the commit range diff.
    leak_hits: list[dict[str, Any]] = []
    if ruleset is not None and ahead > 0:
        diff_p = _run_git(repo, ["diff", f"{merge_base}..{source_sha}"], timeout=30)
        if diff_p.returncode == 0 and diff_p.stdout:
            scan_res = leak.scan_text(
                ruleset,
                diff_p.stdout,
                path=f"{merge_base[:8]}..{source_sha[:8]}",
            )
            for hit in scan_res.hits:
                leak_hits.append(
                    {
                        "path": hit.path,
                        "line": hit.line,
                        "col": hit.col,
                        "pattern": hit.pattern_id,
                    }
                )

    # AST sensors always run on changed files (worktree on disk OR committed tree via batched git archive).
    sensor_findings: list[dict[str, Any]] = []
    sensor_scan_error = ""
    if changed_files:
        if source_wt is not None:
            existing_wt = [p for p in changed_files if (source_wt / p).is_file()]
            sensor_findings = [
                f.to_dict() for f in sensors.scan_paths(source_wt, existing_wt)
            ]
        else:
            sensor_findings, sensor_scan_error = _scan_commit_sensors(
                repo, source_sha, changed_files
            )

    # Check or compute deterministic Tree-SHA verification receipt & review receipt.
    cached_receipt: dict[str, Any] | None = None
    review_receipt: dict[str, Any] | None = None
    verify_report: dict[str, Any] | None = None
    missing_tests_error = ""
    source_tree_sha = receipts.git_tree_sha_for_commit(repo, source_sha)
    if source_tree_sha:
        review_receipt = receipts.latest_review_receipt(
            config, ws, repo=repo_key, tree_sha=source_tree_sha
        )
    if source_wt is not None and changed_files:
        fp = receipts.compute_tree_fingerprint(source_wt, changed_files)
        if review_receipt is None:
            review_receipt = receipts.latest_review_receipt(
                config, source_wt, repo=fp.repo, tree_sha=fp.tree_sha
            )
        if run_tests:
            verify_report = verify.verify_changed(
                config, source_wt, actor, changed_files, run_tests=True, use_cache=True
            )
            cached_receipt = verify_report.get("receipt")
            if verify_report.get("ok") and not (
                cached_receipt and receipts.receipt_has_executed_tests(cached_receipt)
            ):
                missing_tests_error = (
                    "--run-tests executed zero test steps for "
                    f"{source_label} ({source_sha[:12]})."
                )
        else:
            cached_receipt = receipts.lookup_fresh_receipt(
                config, source_wt, fingerprint=fp, require_tests=False
            )
    elif run_tests and changed_files:
        # Never silently skip `--run-tests` for branch/SHA sources without a worktree!
        # Accept a fresh verified `run_tests=True` receipt covering the EXACT changed files + policy + tree SHA, or reject loudly.
        if source_tree_sha:
            expected_targets_hash = receipts.targets_hash_for(changed_files)
            cached_receipt = receipts.lookup_latest_receipt_by_tree(
                config,
                ws,
                repo=repo_key,
                tree_sha=source_tree_sha,
                targets_hash=expected_targets_hash,
                require_tests=True,
            )
        if cached_receipt is None:
            missing_tests_error = (
                "--run-tests requires a worktree path or a fresh passing Tree-SHA receipt "
                f"with executed tests covering {len(changed_files)} changed file(s) for "
                f"{source_label} ({source_sha[:12]})."
            )

    review_policy = consult.load_policy(ws)
    high_risk = consult.match_high_risk_paths(changed_files, review_policy)
    consult_target = consult.pick_reviewer_target(ws)
    warnings: list[str] = []
    same_provider_warning = ""
    if review_receipt is not None and not review_receipt.get("cross_provider", True):
        same_provider_warning = (
            f"Review {review_receipt['review_id']} came from the same provider "
            f"({review_receipt['reviewer_provider']}) as author ({review_receipt['author_provider']}); "
            f"recommend opposite-provider review via `harness consult` ({consult_target['reviewer_provider']})."
        )
        warnings.append(same_provider_warning)
    if high_risk and (
        review_receipt is None or not review_receipt.get("cross_provider")
    ):
        warnings.append(
            f"High-risk path(s) touched ({', '.join(high_risk[:3])}) without cross-provider review receipt — "
            f"run `harness consult` ({consult_target['reviewer_provider']} / {consult_target['reviewer_model']})."
        )

    caller_drift: dict[str, Any] | None = None
    if check_callers and changed_files:
        caller_drift = routes.check_route_callers(
            ws,
            backend_repo=repo_key,
            backend_ref=source_sha,
            base_ref=target_ref,
        )
        broken = cast(list[dict[str, Any]], caller_drift.get("broken_callers", []))
        if broken:
            warnings.append(
                f"FE↔BE route caller drift: {len(broken)} frontend call site(s) do not match mounted backend routes "
                f"(e.g. {broken[0]['file']}:{broken[0]['line']} -> {broken[0]['call_path']})."
            )

    visual_gate: dict[str, Any] | None = None
    if changed_files:
        prefixed_changed = (
            [f"{repo_key}/{p}" for p in changed_files]
            if repo != ws
            else list(changed_files)
        )
        visual_gate = ui_proof.evaluate_visual_gate(
            config,
            ws,
            repo_key=repo_key,
            tree_sha=source_tree_sha or "",
            changed_files=prefixed_changed,
            ref=source_sha,
            require_visual=require_visual,
            require_review=require_visual_review,
        )
        warnings.extend(cast(list[str], visual_gate.get("warnings", [])))

    walkthrough_gate: dict[str, Any] = ui_proof.evaluate_walkthrough_gate(
        config,
        ws,
        repo_key=repo_key,
        tree_sha=source_tree_sha or "",
        work_id=work_id,
        require_walkthrough=require_walkthrough,
        require_evaluator=require_evaluator,
        expected_environment=expected_environment,
        expected_frontend_sha=expected_frontend_sha,
        expected_backend_sha=expected_backend_sha,
        expected_deployment_id=expected_deployment_id,
    )
    warnings.extend(cast(list[str], walkthrough_gate.get("warnings", [])))

    completion_decision: dict[str, Any] | None = None
    missing_work_id_error = ""
    if require_proof and not work_id.strip():
        missing_work_id_error = (
            "--require-proof requires explicit --work <work_id> "
            "(will not silently evaluate an unrelated active work item)."
        )
    elif work_id.strip():
        if not source_tree_sha:
            missing_work_id_error = (
                f"Could not resolve git tree SHA for {source_label} ({source_sha[:12]}) "
                "to verify work-item completion proof."
            )
        else:
            completion_decision = work.evaluate_completion_decision(
                config,
                ws,
                actor,
                work_id=work_id.strip(),
                expected_repo=repo_key,
                expected_tree_sha=source_tree_sha,
                require_proof=require_proof,
                require_walkthrough=require_walkthrough,
                require_evaluator=require_evaluator,
                expected_environment=expected_environment,
                expected_frontend_sha=expected_frontend_sha,
                expected_backend_sha=expected_backend_sha,
                expected_deployment_id=expected_deployment_id,
                allow_cross_thread=True,
            )

    integrated_tree_drift_error = ""
    if (
        apply
        and ahead > 0
        and not conflicts
        and predicted_tree_sha
        and source_tree_sha
        and predicted_tree_sha != source_tree_sha
        and work_id.strip()
        and (
            require_proof
            or require_walkthrough
            or require_evaluator
            or (
                completion_decision is not None
                and int(completion_decision.get("contract_gen", 0) or 0) > 0
            )
        )
    ):
        integrated_tree_drift_error = (
            f"Target ref {target_ref} advanced: predicted integrated tree ({predicted_tree_sha[:12]}) "
            f"differs from verified branch tip ({source_tree_sha[:12]}). "
            "Rebase and re-verify on the updated target before applying contracted work."
        )

    verdict = "READY"
    reasons: list[str] = []
    if ahead == 0:
        verdict = "UP_TO_DATE"
        reasons.append(f"{source_label} has 0 commits ahead of {target_ref}.")
    if conflicts:
        verdict = "CONFLICT"
        reasons.append(f"{len(conflicts)} merge conflict(s) against {target_ref}.")
    if merge_tree_error:
        verdict = "BLOCKED"
        reasons.append(merge_tree_error)
    if leak_hits:
        verdict = "BLOCKED"
        reasons.append(f"{len(leak_hits)} secret/private leak hit(s) in range diff.")
    if sensor_scan_error:
        verdict = "BLOCKED"
        reasons.append(f"AST sensor scan failed: {sensor_scan_error}")
    if sensor_findings:
        verdict = "BLOCKED"
        reasons.append(f"{len(sensor_findings)} architectural sensor finding(s).")
    if missing_tests_error:
        verdict = "BLOCKED"
        reasons.append(missing_tests_error)
    if missing_work_id_error:
        verdict = "BLOCKED"
        reasons.append(missing_work_id_error)
    if integrated_tree_drift_error:
        verdict = "BLOCKED"
        reasons.append(integrated_tree_drift_error)
    if verify_report is not None and not verify_report.get("ok", True):
        verdict = "BLOCKED"
        reasons.append("verify-changed checks failed.")
    if visual_gate is not None and not visual_gate.get("ok", True):
        verdict = "BLOCKED"
        reasons.extend(cast(list[str], visual_gate.get("reasons", [])))
    if not walkthrough_gate.get("ok", True):
        verdict = "BLOCKED"
        reasons.extend(cast(list[str], walkthrough_gate.get("reasons", [])))
    if completion_decision is not None and not completion_decision.get("ok", True):
        verdict = "BLOCKED"
        reasons.extend(cast(list[str], completion_decision.get("reasons", [])))
    if migrations["rechain_needed"] and verdict == "READY":
        verdict = "NEEDS_RECHAIN"
        reasons.append(
            f"{len(migrations['rechain_needed'])} migration(s) need down_revision re-chained onto {target_ref} head."
        )

    applied = False
    rechained: list[dict[str, Any]] = []
    apply_error = ""
    landed_sha = ""
    landed_tree_sha = ""
    tree_changed_on_land = False
    if apply and ahead > 0 and verdict in ("READY", "NEEDS_RECHAIN"):
        if verdict == "NEEDS_RECHAIN" and not rechain_migrations:
            apply_error = "Migration re-chaining required; re-run with --rechain-migrations --apply."
        else:
            # Ensure target repo working tree has no dirty overlap on changed files.
            status = radar.git_repo_status(repo, repo)
            dirty_set = {d.path for d in status.dirty}
            overlap = sorted(dirty_set.intersection(changed_files))
            if overlap:
                apply_error = f"Target repo has uncommitted changes on overlapping file(s): {', '.join(overlap[:5])}."
            else:
                cp = _run_git(repo, ["cherry-pick", *commits], timeout=60)
                if cp.returncode != 0:
                    _run_git(repo, ["cherry-pick", "--abort"])
                    apply_error = f"git cherry-pick failed: {(cp.stderr or cp.stdout).strip()[:300]}"
                else:
                    rechain_ok = True
                    if rechain_migrations and migrations["rechain_needed"]:
                        for item in migrations["rechain_needed"]:
                            fpath = repo / item["path"]
                            if not fpath.is_file() or not _rewrite_down_revision(
                                fpath, item["current_down"], item["target_down"]
                            ):
                                rechain_ok = False
                                apply_error = (
                                    f"Failed to rewrite down_revision in {item['path']} "
                                    f"({item['current_down']} -> {item['target_down']})."
                                )
                                break
                            add_p = _run_git(repo, ["add", "--", item["path"]])
                            if add_p.returncode != 0:
                                rechain_ok = False
                                apply_error = (
                                    f"git add failed for rechained migration {item['path']}: "
                                    f"{(add_p.stderr or add_p.stdout).strip()[:200]}"
                                )
                                break
                            rechained.append(item)
                        if rechain_ok and rechained:
                            cm_p = _run_git(
                                repo,
                                [
                                    "commit",
                                    "--no-verify",
                                    "-m",
                                    f"Re-chain Alembic down_revision onto {target_ref} head",
                                ],
                            )
                            if cm_p.returncode != 0:
                                rechain_ok = False
                                apply_error = (
                                    "git commit failed for rechained migrations: "
                                    f"{(cm_p.stderr or cm_p.stdout).strip()[:200]}"
                                )
                    # UNCONDITIONALLY verify resulting Alembic graph on HEAD whenever ANY migration was added!
                    if rechain_ok and migrations["added"]:
                        touched_dirs = sorted(
                            {str(Path(it["path"]).parent) for it in migrations["added"]}
                        )
                        for vdir in touched_dirs:
                            _, new_heads = locks.git_alembic_graph_at_ref(
                                repo, vdir, "HEAD"
                            )
                            if len(new_heads) != 1:
                                rechain_ok = False
                                apply_error = (
                                    f"Post-land Alembic graph in {vdir} is not linear "
                                    f"(heads={list(new_heads)})."
                                )
                                break
                    if rechain_ok:
                        applied = True
                        head_p = _run_git(repo, ["rev-parse", "HEAD"])
                        if head_p.returncode == 0:
                            full_head = head_p.stdout.strip()
                            landed_sha = full_head[:12]
                            landed_tree_sha = receipts.git_tree_sha_for_commit(
                                repo, full_head
                            )
                            if (
                                landed_tree_sha
                                and source_tree_sha
                                and landed_tree_sha != source_tree_sha
                            ):
                                tree_changed_on_land = True
                                warnings.append(
                                    f"Integrated HEAD tree ({landed_tree_sha[:12]}) differs from branch tip "
                                    f"({source_tree_sha[:12]}) after cherry-pick — re-verify on integrated HEAD before QA certification."
                                )
                        # Close any reserved migration slots landed by this branch.
                        for item in migrations["added"]:
                            locks.close_migration_slot(
                                config,
                                ws,
                                actor,
                                item["revision"],
                                repo_rel=repo_key,
                                status="landed",
                                force=True,
                            )
                        verdict = "LANDED"
                    else:
                        verdict = "BLOCKED"

    cleanup_report: dict[str, Any] | None = None
    if applied and cleanup:
        cleanup_report = gc.cleanup_worktrees_and_branches(
            ws,
            include_worktrees=(source_wt is not None),
            include_branches=True,
            apply=True,
            only_repo=repo,
            only_worktree=source_wt,
            only_branch=source_label,
            landed_branch_oid=source_sha,
        )

    failed_steps: list[dict[str, Any]] = (
        cast(list[dict[str, Any]], verify_report.get("steps", []))
        if verify_report is not None
        else []
    )
    actionable = receipts.format_actionable_failures(
        leak_hits=leak_hits,
        sensor_findings=sensor_findings,
        failed_steps=failed_steps,
        conflicts=conflicts,
        visual_issues=(
            cast(list[dict[str, Any]], visual_gate.get("visual_issues", []))
            if visual_gate is not None
            else ()
        ),
    )
    ok = verdict in ("READY", "UP_TO_DATE", "LANDED") and not apply_error
    telemetry.record(
        config,
        ws,
        actor,
        "land_branch",
        ok=ok,
        count=len(changed_files),
        meta={
            "verdict": verdict,
            "applied": applied,
            "conflicts": len(conflicts),
            "leaks": len(leak_hits),
            "sensors": len(sensor_findings),
            "receipt_hit": bool(
                (verify_report and verify_report.get("cached"))
                or (verify_report is None and cached_receipt is not None)
            ),
        },
    )

    return {
        "ok": ok,
        "verdict": verdict,
        "reasons": reasons,
        "repo": repo_key,
        "source": source_label,
        "source_sha": source_sha[:12],
        "into_ref": target_ref,
        "into_sha": target_sha[:12],
        "landed_sha": landed_sha,
        "landed_tree_sha": landed_tree_sha,
        "tree_changed_on_land": tree_changed_on_land,
        "ahead": ahead,
        "behind": behind,
        "commits": [c[:12] for c in commits],
        "changed_files": changed_files,
        "conflicts": conflicts,
        "migrations": migrations,
        "leak_hits": leak_hits,
        "sensor_findings": sensor_findings,
        "actionable_failures": actionable,
        "warnings": warnings,
        "high_risk_paths": high_risk,
        "review_receipt": review_receipt,
        "same_provider_review_warning": same_provider_warning,
        "consult_target": consult_target,
        "receipt": (
            {
                "receipt_id": cached_receipt["receipt_id"],
                "tree_sha": cached_receipt["tree_sha"],
                "run_tests": cached_receipt["run_tests"],
                "verified_at": cached_receipt["created_at"],
                "cached": bool(
                    verify_report.get("cached", True) if verify_report else True
                ),
            }
            if cached_receipt is not None
            else None
        ),
        "applied": applied,
        "rechained": rechained,
        "apply_error": apply_error,
        "cleanup": cleanup_report,
        "caller_drift": caller_drift,
        "visual_proof": visual_gate,
        "walkthrough_proof": walkthrough_gate,
        "completion_decision": completion_decision,
    }
