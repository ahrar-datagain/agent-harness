"""Bind work to its actual source checkouts and project shared readiness facts at close."""

from __future__ import annotations

import json
import os
import re
import shlex
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any, cast

from harness_core import landings, parity, paths, radar, receipts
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
        source["commit"] = commit


def extend(previous: str, additions: Scope) -> str:
    """Union a precomputed checkout binding with the latest row under its write lock."""
    saved = decode(previous)
    for name, sources in additions.items():
        current = saved.setdefault(name, [])
        known = {(s["checkout"], s["branch"]): s for s in current}
        for source in sources:
            key = source["checkout"], source["branch"]
            if key not in known:
                current.append(source)
                known[key] = source
            elif source["commit"]:
                known[key]["commit"] = source["commit"]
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


# harness: commands-about item
def _member_issues(
    snap: Row,
    repo: Row,
    files: set[str],
    sources: Sequence[dict[str, str]],
    records: landings.Records,
    *,
    selected: str,
    named: bool,
    proved: bool,
    wid: str,
    issues: list[Row],
    warnings: list[Row],
) -> None:
    name = repo["repo"]
    path = repo["path"]
    line, head = repo["line_oid"], repo["head_oid"]
    label = repo["line"] or "the unpublished line"
    status = shlex.join(
        ["git", "-C", path, "status", "--short", "--untracked-files=all"]
    )
    inspect = shlex.join(
        ["git", "-C", path, "log", "--all", "--reflog", "--oneline", "--decorate"]
    )
    unknown = f"Find the commit and name it with --sha, or abandon {wid} with --unverified-close and a reason."

    def refuse(
        code: str, message: str, command: str, paths: Sequence[str] = ()
    ) -> None:
        issues.append({**_issue(code, name, paths, command), "message": message})

    branches: dict[str, Row] = {b["branch"]: b for b in repo["branches"]}
    checkouts: dict[str, Row] = {t["path"]: t for t in repo["worktrees"]}
    here = parity.own_checkout(snap, repo)
    owned = {path, here, *(s["checkout"] for s in sources)}
    # An unrelated edit leaves the live tree without a commit. Its checkout
    # still has a tip, which need not be the root's.
    live = head if here == path else checkouts.get(here, {}).get("oid")
    if not head or not head.strip("0") or not live or not live.strip("0"):
        refuse(
            "parity_source_unknown",
            "The checkout commit is unreadable. " + unknown,
            inspect,
        )
        return
    if not named and selected and selected != live:
        refuse("parity_changed_during_scan", "The checkout moved. Check again.", status)
        return
    selected = selected or live
    if not line and repo["line_source"] != "line_unpublished":
        refuse(
            "parity_line_missing",
            "The cached target cannot be read. " + unknown,
            inspect,
        )
        return

    # A submission can outlive its branch. Check both the saved and current
    # source. A record for X -> Y can answer only for X, never for a later tip.
    candidates: dict[str, set[str]] = {selected: {selected}}
    labels = {selected: "selected commit"}
    for source in sources:
        branch, checkout, pin = source["branch"], source["checkout"], source["commit"]
        row = branches.get(branch) if branch else checkouts.get(checkout)
        linked = row.get("path") if row else None
        if linked:
            owned.add(linked)
        current = row.get("oid") if row else None
        if checkout == path and branch == (repo["branch"] or ""):
            current = head
        description = branch or "detached source"
        known = list(records.of([branch or checkout]))
        # The name can have been given out again. The item's own landing says whose it is.
        known = [r for r in known if r.work_id == wid] or known
        tips = {x for x in (current, pin) if x and x.strip("0")}
        if not tips:
            if len(known) == 1 and (
                checkout in ("", path) or checkout in known[0].names
            ):
                tips.add(known[0].source_oid)
            elif named and proved:
                continue
            else:
                refuse(
                    "parity_source_unknown",
                    f"No known tip for {description!r}. " + unknown,
                    inspect,
                )
                continue
        if current and (linked or branch != (repo["branch"] or "")):
            warnings.append(
                {
                    **_issue("parity_source_retained", name, [description], inspect),
                    "message": "Source retained. Review with checkout-audit.",
                }
            )
        for tip in sorted(tips):
            alternatives = candidates.setdefault(tip, {tip})
            labels[tip] = description
            for record in known:
                if record.source_oid != tip:
                    continue
                if linked and (
                    not record.registration
                    or linked not in record.names
                    or parity.registration(Path(linked)) != record.registration
                ):
                    continue
                alternatives.add(record.commit)

    prefix = "" if path == snap["canonical_workspace"] else name + "/"
    dirty: dict[str, list[str]] = {}
    for entry in repo["dirty"]:
        if entry["checkout"] in owned and _matches(
            files, entry["path"].removeprefix(prefix)
        ):
            dirty.setdefault(entry["checkout"], []).append(entry["path"])
    for folder, changed in dirty.items():
        refuse(
            "parity_item_dirty",
            "Commit or set aside these item edits before closing.",
            shlex.join(
                ["git", "-C", folder, "status", "--short", "--untracked-files=all"]
            ),
            changed,
        )

    trees: dict[str, str] = {}
    tips_to_read = {
        value for alternatives in candidates.values() for value in alternatives
    }
    published = parity.reached(Path(path), line or head, tips_to_read, trees=trees)
    if not line:
        published.clear()
    # A named close judges the published commit. An ordinary close judges
    # HEAD, even when the only local changes are somebody else's.
    if (
        line
        and head in candidates
        and head not in published
        and ((named and selected in published) or (not named and selected == head))
    ):
        changed = parity.read(
            Path(path), "diff", "--name-only", "--no-renames", "-z", line, head, "--"
        )
        if not any(_matches(files, os.fsdecode(f)) for f in changed.split(b"\0") if f):
            del candidates[head]
            if not named:
                pins = {s["commit"] for s in sources} & published
                commit = pins.pop() if len(pins) == 1 else "<commit>"
                command = ["harness", "work", "land", wid, "--sha", commit]
                if len(snap["repos"]) > 1:
                    command.append(f"--repo={name}")
                command += ["--workspace", snap["workspace"]]
                refuse(
                    "parity_item_unpublished",
                    f"As of the last fetch or push, {label} does not contain HEAD {head}."
                    " The local changes do not touch this item's files. Close by its published commit.",
                    shlex.join(command),
                )
    can_push = repo["ahead"] and not repo["behind"] and repo.get("push_command")
    carried = {head}
    if (
        can_push
        and selected != head
        and selected in trees
        and selected not in published
    ):
        base = parity.read(Path(path), "merge-base", head, selected, missing=True)
        if base.strip() == selected.encode("ascii"):
            carried.add(selected)
    for tip, alternatives in candidates.items():
        if not alternatives.isdisjoint(published):
            continue
        # A squash or an external rebase must be named explicitly. An
        # unrelated ancestor alone is no evidence for the original source.
        if (
            named
            and selected in published
            and (proved or trees.get(tip) == trees[selected])
        ):
            continue
        if tip not in trees:
            refuse(
                "parity_source_unknown",
                f"Cannot read {labels[tip]} {tip}. " + unknown,
                inspect,
            )
            continue
        if can_push and not carried.isdisjoint(alternatives):
            refuse(
                "parity_ahead",
                f"{labels[tip]} {tip} landed here, not pushed yet. As of the last fetch or push, {label} does not contain it.",
                repo["push_command"],
            )
            issues[-1]["commit"] = tip
        else:
            refuse(
                "parity_item_unpublished",
                f"As of the last fetch or push, {label} does not contain {labels[tip]} {tip}.",
                inspect,
            )
    refs = ["HEAD"] + ([repo["line"]] if line else [])
    if parity.read(Path(path), "rev-parse", *refs).decode().splitlines() != [head] + (
        [line] if line else []
    ):
        refuse(
            "parity_changed_during_scan",
            "The root or cached line moved. Check again.",
            status,
        )


def close_projection(
    config: paths.HarnessPaths,
    workspace: Path,
    item: Row,
    *,
    now: int | None = None,
    commits: Mapping[str, str] | None = None,
    landed: Collection[str] = (),
    proved: bool = False,
) -> Row:
    """Current item paths and reachability on the cached line. Never remove a source."""
    root = radar.canonical_workspace(workspace)
    files: list[str] = item["files"]
    scope: Scope = item.get("scope", {})
    issues: list[Row] = []
    warnings: list[Row] = []
    doctor = shlex.join(["harness", "doctor", "--workspace", str(root)])
    members: dict[str, Path] = {}
    try:
        members = {
            receipts.canonical_repo_key(repo, root): repo
            for repo in parity.members(root)
        }
        grouped = _members(root, members, files) if members else {}
    except HarnessError:
        grouped = {}
        issues.append(_issue("parity_scope_unknown", root.name, files, doctor))
    # With no files, the initial binding lists every checkout. It says
    # nothing about ownership. An explicit landing still names its result.
    keys = set(grouped) | set(scope) if files else set(landed)
    # Older bindings may call a submodule a member. Its gitlink is
    # published by the containing repository, not a second landing.
    if root in members.values() and keys - members.keys():
        submodules = {
            p.name for p in radar.discover_repos(root) if p not in members.values()
        }
        keys.difference_update(submodules)
    for name in sorted(keys - members.keys()):
        issues.append(_issue("parity_scope_unknown", name, files, doctor))
    snap = parity.unit_snapshot(
        config,
        workspace,
        now=now,
        unit=parity.UnitRefs(item=item, checkout=workspace),
        only=[members[k] for k in sorted(keys & members.keys())],
    )
    for issue in snap["issues"]:
        if issue["code"] == "parity_no_repositories" and not keys:
            continue
        # Only known, unrelated physical state is advisory. New or
        # unreadable states must never silently admit a close.
        if issue["code"] in {
            "parity_ahead",
            "parity_behind",
            "parity_stash",
            "parity_unowned_dirty",
            "parity_branch_leftover",
            "parity_worktree_leftover",
            "parity_patch_unavailable",
        }:
            warnings.append(issue)
        else:
            issues.append(issue)
    with radar.open_db(config, root) as db:
        history = landings.read(db, sorted(keys)) if db is not None else {}
    for repo in snap["repos"]:
        name = repo["repo"]
        if repo.get("line_source") == "no_remote" or any(
            issue["code"] == "parity_line_missing" for issue in repo["issues"]
        ):
            continue
        sources = scope.get(name, [])
        if not sources and (
            item.get("checkout", "root") != "root" or item.get("branch")
        ):
            if not item.get("branch") or len(keys) != 1:
                issues.append(_issue("parity_scope_unknown", name, files, doctor))
                continue
            checkout = repo["path"] if item.get("checkout") == "root" else ""
            sources = [
                {"checkout": checkout, "branch": str(item["branch"]), "commit": ""}
            ]
        try:
            _member_issues(
                snap,
                repo,
                grouped.get(name, set()),
                sources,
                history.get(name, landings.Records()),
                selected=(commits or {}).get(name, ""),
                named=name in landed,
                proved=proved,
                wid=item.get("id", "this item"),
                issues=issues,
                warnings=warnings,
            )
        except HarnessError, OSError, UnicodeError, ValueError:
            issues.append(_issue("parity_scan_failed", name, [], doctor))
    mandatory = any(parity.is_config_error(i["code"]) for i in issues)
    uncertain = any(
        i["code"]
        not in {"parity_item_dirty", "parity_item_unpublished", "parity_ahead"}
        for i in issues
    )
    return {
        "ok": not issues or (not snap["enforce"] and not uncertain),
        "enforce": snap["enforce"],
        "issues": issues,
        "warnings": warnings,
        "commits": dict(commits or {}),
        "repos": sorted(keys),
        "mandatory": mandatory,
    }
