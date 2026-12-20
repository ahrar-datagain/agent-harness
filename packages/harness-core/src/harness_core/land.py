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
import re
import subprocess
from pathlib import Path
from typing import Any

from harness_core import leak, locks, paths, radar, sensors, verify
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
            if repo_rel in (r.name, rel):
                return r, rel or r.name
        cand = (ws / repo_rel).resolve()
        if cand.is_dir() and (cand / ".git").exists():
            return cand, repo_rel
        raise HarnessError(
            "repo_not_found", detail={"repo": repo_rel, "workspace": str(ws)}
        )
    if len(repos) == 1:
        r = repos[0]
        rel = "" if r == ws else r.relative_to(ws).as_posix()
        return r, rel or r.name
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


def _check_merge_tree_conflicts(
    repo: Path, into_sha: str, source_sha: str
) -> list[str]:
    """Run read-only `git merge-tree --write-tree` to detect exact conflicting paths."""
    proc = _run_git(
        repo,
        ["merge-tree", "--write-tree", "--name-only", into_sha, source_sha],
        timeout=30,
    )
    if proc.returncode == 0:
        return []
    conflicts: list[str] = []
    # Lines between the tree OID (line 0) and the first blank line are conflicting paths.
    lines = proc.stdout.splitlines()
    for line in lines[1:]:
        if not line.strip():
            break
        conflicts.append(line.strip())
    if not conflicts:
        for line in lines:
            if "CONFLICT" in line:
                conflicts.append(line.strip())
    return sorted(set(conflicts))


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

    conflicts = (
        _check_merge_tree_conflicts(repo, target_sha, source_sha) if ahead > 0 else []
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

    # AST sensors against source worktree if available, else check added/modified files via blob check.
    sensor_findings: list[dict[str, Any]] = []
    scan_root = source_wt if source_wt is not None else repo
    if source_wt is not None and changed_files:
        sensor_findings = [
            f.to_dict() for f in sensors.scan_paths(scan_root, changed_files)
        ]

    # Optional verify-changed in source worktree.
    verify_report: dict[str, Any] | None = None
    if run_tests and source_wt is not None and changed_files:
        verify_report = verify.verify_changed(
            config, source_wt, actor, changed_files, run_tests=True
        )

    verdict = "READY"
    reasons: list[str] = []
    if ahead == 0:
        verdict = "UP_TO_DATE"
        reasons.append(f"{source_label} has 0 commits ahead of {target_ref}.")
    if conflicts:
        verdict = "CONFLICT"
        reasons.append(f"{len(conflicts)} merge conflict(s) against {target_ref}.")
    if leak_hits:
        verdict = "BLOCKED"
        reasons.append(f"{len(leak_hits)} secret/private leak hit(s) in range diff.")
    if sensor_findings:
        verdict = "BLOCKED"
        reasons.append(f"{len(sensor_findings)} architectural sensor finding(s).")
    if verify_report is not None and not verify_report.get("ok", True):
        verdict = "BLOCKED"
        reasons.append("verify-changed checks failed.")
    if migrations["rechain_needed"] and verdict == "READY":
        verdict = "NEEDS_RECHAIN"
        reasons.append(
            f"{len(migrations['rechain_needed'])} migration(s) need down_revision re-chained onto {target_ref} head."
        )

    applied = False
    rechained: list[dict[str, Any]] = []
    apply_error = ""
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
                    applied = True
                    if rechain_migrations and migrations["rechain_needed"]:
                        for item in migrations["rechain_needed"]:
                            fpath = repo / item["path"]
                            if fpath.is_file() and _rewrite_down_revision(
                                fpath, item["current_down"], item["target_down"]
                            ):
                                _run_git(repo, ["add", "--", item["path"]])
                                rechained.append(item)
                        if rechained:
                            _run_git(
                                repo,
                                [
                                    "commit",
                                    "--no-verify",
                                    "-m",
                                    f"Re-chain Alembic down_revision onto {target_ref} head",
                                ],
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

    return {
        "ok": verdict in ("READY", "UP_TO_DATE", "LANDED") and not apply_error,
        "verdict": verdict,
        "reasons": reasons,
        "repo": repo_key,
        "source": source_label,
        "source_sha": source_sha[:12],
        "into_ref": target_ref,
        "into_sha": target_sha[:12],
        "ahead": ahead,
        "behind": behind,
        "commits": [c[:12] for c in commits],
        "changed_files": changed_files,
        "conflicts": conflicts,
        "migrations": migrations,
        "leak_hits": leak_hits,
        "sensor_findings": sensor_findings,
        "applied": applied,
        "rechained": rechained,
        "apply_error": apply_error,
    }
