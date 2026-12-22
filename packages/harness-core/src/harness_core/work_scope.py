"""Bind work to its actual source checkouts and project shared readiness facts at close."""

from __future__ import annotations

import json
import os
import re
import shlex
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, cast

from harness_core import parity, paths, radar, receipts
from harness_core.errors import HarnessError

type Row = dict[str, Any]
type Scope = dict[str, list[dict[str, str]]]


def decode(raw: str) -> Scope:
    """An old row with no column has no saved binding. Corrupt bindings are never empty scope."""
    try:
        data: object = json.loads(raw)
    except ValueError:
        raise HarnessError("parity_scope_unknown") from None
    if not isinstance(data, dict):
        raise HarnessError("parity_scope_unknown")
    for repo, entries in cast(Row, data).items():
        if not repo or not isinstance(entries, list) or not entries:
            raise HarnessError("parity_scope_unknown")
        for entry in cast(list[object], entries):
            if not isinstance(entry, dict):
                raise HarnessError("parity_scope_unknown")
            source = cast(Row, entry)
            if (
                source.keys() != {"checkout", "branch", "commit"}
                or not all(isinstance(value, str) for value in source.values())
                or not Path(source["checkout"]).is_absolute()
                or ".." in Path(source["checkout"]).parts
                or (
                    source["commit"]
                    and not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", source["commit"])
                )
            ):
                raise HarnessError("parity_scope_unknown")
    return cast(Scope, data)


def normalized(workspace: Path, raw_files: Sequence[str]) -> list[str]:
    names: set[str] = set()
    for raw in raw_files:
        name = radar.normalize_claim_path(workspace, raw)
        if name is None:
            raise HarnessError("parity_scope_unknown")
        names.add(name)
    return sorted(names)


def _members(
    ws: Path, repos: Mapping[str, Path], files: Sequence[str]
) -> dict[str, set[str]]:
    """Use complete path components so a claim for 'api' never includes 'api-old'."""
    if not files:
        return {key: set() for key in repos}
    by_path = {path: name for name, path in repos.items()}
    grouped: dict[str, set[str]] = {}
    for raw in files:
        rel = Path(raw)
        if rel.is_absolute() or ".." in rel.parts or not raw or "\x00" in raw:
            raise HarnessError("parity_scope_unknown")
        full = ws / rel
        owner = next((p for p in (full, *full.parents) if p in by_path), None)
        if owner is None:
            raise HarnessError("parity_scope_unknown")
        grouped.setdefault(by_path[owner], set()).add(
            full.relative_to(owner).as_posix()
        )
    return grouped


def bind(workspace: Path, files: Sequence[str], prior: Scope | None = None) -> Scope:
    """Retain earlier sources across retries, verification and checkout changes."""
    ws = parity.checked_workspace(workspace)
    # A file in a submodule is a source of the repository that names it: that is landed.
    repos = {receipts.canonical_repo_key(repo, ws): repo for repo in parity.members(ws)}
    if not repos:
        return prior or {}
    scope: Scope = {
        name: [dict(source) for source in entries]
        for name, entries in (prior or {}).items()
    }
    for name in _members(ws, repos, files):
        repo = repos[name]
        main = radar.canonical_workspace(repo)
        record = next(
            (wt for wt in parity.worktrees(main) if wt["worktree"] == str(repo)), None
        )
        if record is None:
            raise HarnessError("parity_scope_unknown", detail={"repo": name})
        add_source(
            scope, name, str(repo), record.get("branch", "").removeprefix("refs/heads/")
        )
    return scope


def add_source(
    scope: Scope, repo: str, checkout: str, branch: str, commit: str = ""
) -> None:
    sources = scope.setdefault(repo, [])
    source = next(
        (
            item
            for item in sources
            if item["checkout"] == checkout and item["branch"] == branch
        ),
        None,
    )
    if source is None:
        source = {"checkout": checkout, "branch": branch, "commit": ""}
        sources.append(source)
    if commit:
        for item in sources:
            item["commit"] = ""
        source["commit"] = commit


def extend(previous: str, additions: Scope) -> str:
    """Union a precomputed checkout binding with the latest row under its write lock."""
    saved = decode(previous)
    for name, sources in additions.items():
        current = saved.setdefault(name, [])
        known = {(s["checkout"], s["branch"]) for s in current}
        current.extend(
            source
            for source in sources
            if (source["checkout"], source["branch"]) not in known
        )
    return json.dumps(saved, sort_keys=True)


def _matches(names: set[str], path: str) -> bool:
    return (
        not names
        or path in names
        or any(str(parent) in names for parent in Path(path).parents)
    )


def _issue(code: str, repo: str, paths: Sequence[str], command: str) -> Row:
    return {
        "code": code,
        "repo": repo,
        "paths": sorted(set(paths)),
        "count": len(set(paths)),
        "next_command": command,
        "message": "",
    }


def close_projection(
    config: paths.HarnessPaths, workspace: Path, item: Row, *, now: int | None = None
) -> Row:
    """One snapshot of the participating refs. Other owners' work is advisory outside the participating paths."""
    snap = parity.unit_snapshot(
        config, workspace, now=now, unit=parity.UnitRefs(item=item)
    )
    root = Path(snap["canonical_workspace"])
    members = {repo["repo"]: Path(repo["path"]) for repo in snap["repos"]}
    files: list[str] = item["files"]
    scope: Scope = item.get("scope", {})
    issues: list[Row] = []
    warnings: list[Row] = []
    doctor = shlex.join(["harness", "doctor", "--workspace", str(root)])
    repair = shlex.join(
        [
            "harness",
            "gc",
            "--workspace",
            str(root),
            "--worktrees",
            "--branches",
            "--fix",
        ]
    )
    try:
        grouped = _members(root, members, files)
    except HarnessError:
        grouped = {}
        issues.append(_issue("parity_scope_unknown", root.name, files, doctor))
    keys = set(grouped) | set(scope)
    for name in keys - members.keys():
        issues.append(_issue("parity_scope_unknown", name, files, doctor))
    for issue in snap["issues"]:
        code = issue["code"]
        if (
            parity.is_config_error(code)
            or code in {"parity_no_repositories", "parity_unsafe_checkout"}
            or (
                issue["repo"] in keys
                and code
                not in {
                    "parity_patch_unavailable",
                    "parity_unowned_dirty",
                    "parity_branch_leftover",
                    "parity_worktree_leftover",
                }
            )
        ):
            issues.append(issue)
        else:
            warnings.append(issue)
    commits: dict[str, str] = {}
    for repo in snap["repos"]:
        name = repo["repo"]
        if name not in keys:
            continue
        path = members[name]
        names = grouped.get(name, set())
        sources = scope.get(name, [])
        if not sources and item.get("checkout", "root") != "root":
            # Legacy rows lack the checkout path. A single recorded branch is
            # usable for one repository only, never for a sibling by inference.
            if not item.get("branch") or len(keys) != 1:
                issues.append(_issue("parity_scope_unknown", name, files, doctor))
            else:
                sources = [
                    {"checkout": "", "branch": str(item["branch"]), "commit": ""}
                ]
        links = {s["checkout"] for s in sources if s["checkout"] != str(path)}
        branches = {
            s["branch"] for s in sources if s["branch"] and s["checkout"] in links
        }
        remaining = [
            t["path"]
            for t in repo["worktrees"]
            if t["path"] in links or t["branch"] in branches
        ]
        heads = [b["branch"] for b in repo["branches"] if b["branch"] in branches]
        if remaining:
            issues.append(_issue("parity_item_worktree", name, remaining, repair))
        if heads:
            issues.append(_issue("parity_item_branch", name, heads, repair))
        prefix = "" if root == path else name + "/"
        command = shlex.join(
            ["git", "-C", str(path), "status", "--short", "--untracked-files=all"]
        )
        checkouts = links | {str(path)}
        dirty = [
            d["path"]
            for d in repo["dirty"]
            if d["checkout"] in checkouts
            and _matches(names, d["path"].removeprefix(prefix))
        ]
        if dirty:
            issues.append(_issue("parity_item_dirty", name, dirty, command))
        head, base = repo["head_oid"], repo["line_oid"]
        if head:
            commits[name] = next((s["commit"] for s in sources if s["commit"]), head)
        if not head or not base:
            continue
        try:
            changed: set[str] = set()
            for tip in sorted({head, commits[name]} - {base}):
                diff = parity.read(
                    path, "diff", "--no-renames", "--name-only", "-z", base, tip, "--"
                )
                changed.update(os.fsdecode(f) for f in diff.split(b"\0") if f)
            affected = [prefix + rel for rel in changed if _matches(names, rel)]
            if affected:
                follow = (
                    repo.get("push_command")
                    if repo["ahead"] and not repo["behind"]
                    else ""
                )
                issues.append(
                    _issue(
                        "parity_item_diff",
                        name,
                        affected,
                        follow
                        or shlex.join(
                            ["git", "-C", str(path), "diff", repo["line"], "HEAD"]
                        ),
                    )
                )
            if parity.read(
                path, "rev-parse", "HEAD", repo["line"]
            ).decode().splitlines() != [head, base]:
                issues.append(_issue("parity_changed_during_scan", name, [], command))
        except HarnessError, OSError:
            issues.append(_issue("parity_scan_failed", name, [], command))
    mandatory = any(parity.is_config_error(i["code"]) for i in issues)
    return {
        "ok": not issues or (not snap["enforce"] and not mandatory),
        "enforce": snap["enforce"],
        "issues": issues,
        "warnings": warnings,
        "commits": commits,
        "repos": sorted(keys),
        "mandatory": mandatory,
    }
