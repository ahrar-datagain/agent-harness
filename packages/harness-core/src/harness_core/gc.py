"""Continuous workspace & state garbage collection (OpenAI 'Harness Engineering' GC pattern).

Audits (read-only by default; safe cleanup with --fix):
1. Expired Radar claims & orphaned thread indexes across all tracked workspaces.
2. Stale /dev/shm scratch directories owned by the current user with verified 0 open handles.
3. Stale dead-PID `.git/index.t3-refresh-*.lock` files older than 24 hours.
4. Unclaimed dirty-file buildup per repository.
5. Rule-file bloat (`AGENTS.md` / `CLAUDE.md` exceeding recommended ~250-line / 20 KB map budget).
6. T3 delivery bridge version/digest drift.
"""

from __future__ import annotations

import os
import re
import shlex
import sqlite3
import stat
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import files, fs, landings, parity, paths, radar, telemetry, watchdog
from harness_core.errors import HarnessError
from harness_core.parity import PROTECTED_BRANCHES as PROTECTED_BRANCHES
from harness_core.skills import tree

_T3_LOCK_RE: Final = re.compile(r"^index\.t3-refresh-(\d+)-\d+\.lock$")
_RULE_MAX_LINES: Final = 250
_RULE_MAX_BYTES: Final = 20_480
_SAFE_LOCK_AGE_S: Final = 86_400  # 24h before --fix removes a dead-PID lockfile


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _open_paths_under(prefix: str) -> set[str]:
    """Check /proc/*/fd for any live process holding a handle inside `prefix` (stdlib only)."""
    hits: set[str] = set()
    proc = Path("/proc")
    if not proc.is_dir():
        return hits
    norm = prefix.rstrip("/") + "/"
    try:
        entries = list(os.scandir(proc))
    except OSError:
        return hits
    for entry in entries:
        if not entry.name.isdigit():
            continue
        fd_dir = Path(entry.path) / "fd"
        try:
            with os.scandir(fd_dir) as fds:
                for fd in fds:
                    try:
                        target = os.readlink(fd.path)
                        if target == prefix or target.startswith(norm):
                            hits.add(target)
                    except OSError:
                        continue
        except OSError:
            continue
    return hits


def _scan_stale_git_locks(
    workspace: Path, *, now: float, min_age_s: int = _SAFE_LOCK_AGE_S
) -> list[dict[str, Any]]:
    locks: list[dict[str, Any]] = []
    for repo in parity.members(parity.checked_workspace(workspace)):
        git_dir = repo / ".git"
        if not git_dir.is_dir():
            continue
        with tree.directory(git_dir) as fd:
            for name in sorted(os.listdir(fd)):
                match = _T3_LOCK_RE.fullmatch(name)
                if not match:
                    continue
                try:
                    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                pid = int(match.group(1))
                alive = _pid_alive(pid)
                regular = stat.S_ISREG(info.st_mode)
                locks.append(
                    {
                        "path": str(git_dir / name),
                        "repo": repo.name,
                        "pid": pid,
                        "pid_alive": alive,
                        "age_hours": round(max(0.0, (now - info.st_mtime) / 3600.0), 1),
                        "identity": tree.key(info),
                        "safe_to_remove": regular
                        and not alive
                        and now - info.st_mtime >= min_age_s,
                        "reason": "" if regular else "symlink or non-regular lock",
                    }
                )
    return locks


def _remove_lock(lock: dict[str, Any]) -> bool:
    path = parity.checked_path(Path(lock["path"]))
    with tree.directory(path.parent) as fd:
        info = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
        if (
            not stat.S_ISREG(info.st_mode)
            or tree.key(info) != lock["identity"]
            or _pid_alive(lock["pid"])
        ):
            return False
        fs.SafeDir(path.parent, fd).remove_file(path.name, info)
    return True


def clean_dead_git_locks(
    workspace: Path, *, min_age_s: int = 3600, now: float | None = None
) -> int:
    """Session-end cleanup never follows an alias or removes a replaced lock."""
    ts = time.time() if now is None else now
    removed = 0
    try:
        for item in _scan_stale_git_locks(workspace, now=ts, min_age_s=min_age_s):
            if item["safe_to_remove"] and _remove_lock(item):
                removed += 1
    except parity.UnsafeCheckout as exc:
        print(parity.describe(exc.issue()), file=sys.stderr)
    except (OSError, HarnessError) as exc:
        print(
            f"Skipped unsafe Git lock cleanup ({type(exc).__name__}). Run harness gc for details.",
            file=sys.stderr,
        )
    return removed


def scan_rule_bloat(workspace: Path) -> list[dict[str, Any]]:
    """Detect AGENTS.md / CLAUDE.md files exceeding the recommended ~250-line / 20 KB map budget."""
    return _scan_rule_bloat(workspace)


def _scan_rule_bloat(workspace: Path) -> list[dict[str, Any]]:
    bloated: list[dict[str, Any]] = []
    ws = workspace.resolve()
    candidates: list[Path] = []
    for folder in [ws, *radar.discover_repos(ws)]:
        for name in ("AGENTS.md", "CLAUDE.md"):
            cand = folder / name
            if not cand.is_symlink() and cand.is_file() and cand not in candidates:
                candidates.append(cand)
    for path in candidates:
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        size = len(raw)
        lines = raw.count(b"\n") + (1 if raw and not raw.endswith(b"\n") else 0)
        if lines > _RULE_MAX_LINES or size > _RULE_MAX_BYTES:
            try:
                rel = path.relative_to(ws).as_posix()
            except ValueError:
                rel = str(path)
            bloated.append(
                {
                    "path": rel,
                    "lines": lines,
                    "bytes": size,
                    "recommended_max_lines": _RULE_MAX_LINES,
                }
            )
    return bloated


def _prune_one_radar_db(db_path: Path, *, now: int, apply: bool) -> int:
    try:
        conn = (
            sqlite3.connect(
                db_path.as_uri() + "?mode=rw",
                uri=True,
                timeout=2.0,
                isolation_level=None,
            )
            if apply
            else files.open_sqlite(db_path, timeout=2.0, isolation_level=None)
        )
        conn.row_factory = sqlite3.Row
        try:
            cfg = radar.effective_settings(conn)
            cutoff = now - int(cfg["lease_minutes"]) * 60
            if apply:
                conn.execute("BEGIN IMMEDIATE")
                removed = radar.prune_claim_rows(conn, cutoff=cutoff, gc_at=now)
                conn.execute("COMMIT")
                return removed
            row = conn.execute(
                "SELECT COUNT(*) FROM claims WHERE updated_at < ?", (cutoff,)
            ).fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()
    except (sqlite3.Error, OSError) as exc:
        from harness_core.errors import render

        print("warning radar GC " + render(exc), file=sys.stderr)
        return 0


def _prune_all_radar_dbs(config: paths.HarnessPaths, *, now: int, apply: bool) -> int:
    radar_dir = config.state / "radar"
    if not radar_dir.is_dir():
        return 0
    return sum(
        _prune_one_radar_db(db_path, now=now, apply=apply)
        for db_path in sorted(radar_dir.glob("*.sqlite3"))
    )


def _merged(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        b
        for repo in snapshot["repos"]
        for b in repo["branches"]
        if not b["protected"]
        and b["merge_kind"] in {"merged", "advisory_patch_equivalent"}
    ]


def scan_merged_branches(workspace: Path) -> list[dict[str, Any]]:
    return _merged(parity.leftovers_snapshot(paths.resolve(), workspace))


def _remove_registered(
    root: Path,
    path: Path,
    *,
    missing: bool,
    slot: Path | None = None,
    only: str | None = None,
) -> None:
    """Pin the approved registration before scoped, non-forcing removal.

    `only` is the registration of the one checkout that may go. Git accepts a path, so a
    concurrent rename after the final check cannot be excluded by a held directory
    handle. Never substitute global pruning.
    """

    def same() -> None:
        now = parity.registered(slot) if slot else parity.registration(path)
        if only is not None and now != only:
            raise HarnessError("replaced" if only else "unrecorded")

    if missing:
        parity.checked_path(path, allow_missing=True)
        if os.path.lexists(path):
            raise parity.UnsafeCheckout(path)
        same()
        parity.read(root, "worktree", "remove", "--", str(path))
        return
    with fs.SafeDir.open(path, root=path.parent) as held:
        parity.checked_checkout(path, main=root)
        if not os.path.samestat(os.fstat(held.fd), path.lstat()):
            raise parity.UnsafeCheckout(path)
        same()
        parity.read(root, "worktree", "remove", "--", str(path))


def _remove_task_folder(
    folder: Path, *, root: Path, expected: fs.LinkFolder | None = None
) -> bool:
    """Only unlink symlinks in a verified task container. Never recurse."""
    # The registered T3 worktrees root contains a project and a task.
    with fs.SafeDir.open(
        folder.parent, root=root, expected=expected.parent if expected else None
    ) as parent:
        return parent.remove_link_folder(
            folder.name, expected or parent.link_folder(folder.name)
        )


class Thing(NamedTuple):
    """A source in one repository, as the command saw it that is about to land it.

    Only what is still exactly this may be removed for the landing. It is not stored: a
    later command cannot know what became of the names since.
    """

    branch: str
    tip: str
    # `parity.branch_log`. Empty where Git keeps none.
    log: str
    checkout: str = ""
    registration: str = ""


def _changed(root: Path, item: dict[str, Any], thing: Thing | None, freed: bool) -> str:
    """Why this branch may not go. Empty where it is the one of the source.

    `freed` says that its checkout was removed for it right now. Git gives no branch that
    is checked out to another one, so that proves it where there is no log.
    """
    if thing is None or thing.branch != item["branch"]:
        return "unrecorded"
    if thing.log:
        same = parity.branch_log(root, thing.branch) == thing.log
        return "" if same else "replaced"
    return "" if freed else "unlogged"


def removal(repo: Path, branch: str, tip: str, checkout: str) -> str:
    """The command that removes this one branch with its checkout, for whoever is sure.

    It looks again when it is run: another branch or commit by then stops it, and Git gives
    up no edit, no lock and no branch that has moved.
    """
    ref = "refs/heads/" + branch
    steps: list[str] = []
    if checkout:
        at = ["git", "-C", checkout]
        head = shlex.join([*at, "rev-parse", "HEAD"])
        name = shlex.join([*at, "symbolic-ref", "HEAD"])
        steps.append(f'test "$({head}) $({name})" = {shlex.quote(f"{tip} {ref}")}')
        steps.append(
            shlex.join(["git", "-C", str(repo), "worktree", "remove", checkout])
        )
    steps.append(shlex.join(["git", "-C", str(repo), "update-ref", "-d", ref, tip]))
    return " && ".join(steps)


def _landed(
    cfg: paths.HarnessPaths, ws: Path, snap: dict[str, Any]
) -> list[dict[str, Any]]:
    """The branches whose tip was landed as another commit, which the root holds.

    That says what is in them, and nothing of who uses them: somebody can have checked one
    out to read it. So each is named with its own command, and none is removed for it.
    """
    left = {
        repo["repo"]: [
            b
            for b in repo["branches"]
            if b["merge_kind"] != "merged"
            and not b["protected"]
            # The one that the root itself is on has no path of its own.
            and (b["path"] or not b["checked_out_in_worktree"])
        ]
        for repo in snap["repos"]
        if repo["head_oid"]
    }
    left = {name: branches for name, branches in left.items() if branches}
    if not left:
        return []
    with radar.open_db(cfg, ws) as db:
        records = landings.read(db, sorted(left)) if db is not None else {}
    found: list[dict[str, Any]] = []
    for repo in snap["repos"]:
        name, root = repo["repo"], Path(repo["path"])
        if name not in records or name not in left:
            continue
        became: dict[str, set[str]] = {}
        for row in records[name].known:
            became.setdefault(row.source_oid, set()).add(row.commit)
        asked = [(b, became[b["oid"]]) for b in left[name] if b["oid"] in became]
        try:
            every = set[str]().union(*(commits for _, commits in asked))
            held = parity.reached(root, repo["head_oid"], every)
        except HarnessError:
            # That is no "no", so they are named all the same.
            held = None
        for b, commits in asked:
            if held is None or held & commits:
                path = b["path"] if os.path.lexists(b["path"] or "") else ""
                try:
                    # Git removes none of these, and commits can be there alone.
                    stores = path and parity.holds_submodules(Path(path))
                except parity.UnsafeCheckout:
                    stores = True
                found.append(
                    {
                        "repo": name,
                        "branch": b["branch"],
                        "oid": b["oid"],
                        "path": path,
                        "landed_as": sorted(held & commits) if held else [],
                        "command": ""
                        if stores
                        else removal(root, b["branch"], b["oid"], path),
                    }
                )
    return found


def _task(
    ws: Path, target: Path | None, checkout: Path | None, config: paths.HarnessPaths
) -> Path | None:
    """The task folder of a source, where checkouts of several repositories can be."""
    if (
        checkout
        and target
        and target != ws
        and checkout.name == target.name
        and parity.task_folder(checkout.parent, config)
    ):
        return checkout.parent
    return None


def sharing(
    workspace: Path, target: Path, checkout: Path | None, config: paths.HarnessPaths
) -> list[Path]:
    """The repository of a source, and those with a checkout in the same task folder."""
    ws = radar.canonical_workspace(workspace)
    task = _task(ws, target, checkout, config)
    return [target] + [
        repo
        for repo in (parity.members(ws) if task else ())
        if repo != target and task and os.path.lexists(task / repo.name)
    ]


def _recheck_registrations(ws: Path, repo: dict[str, Any]) -> None:
    root = Path(repo["path"])
    if root != ws and root.parent != ws:
        raise parity.UnsafeCheckout(root)
    parity.checked_checkout(root, main=root)
    for wt in repo["worktrees"]:
        if wt["merge_kind"] == "prunable" and not os.path.lexists(wt["path"]):
            parity.checked_path(Path(wt["path"]), allow_missing=True)
        else:
            parity.checked_checkout(Path(wt["path"]), main=root)


def cleanup_worktrees_and_branches(
    workspace: Path,
    *,
    include_worktrees: bool = True,
    include_branches: bool = True,
    apply: bool = False,
    only_repo: Path | None = None,
    only_worktree: Path | None = None,
    only_branch: str = "",
    landed_branch_oid: str = "",
    landed_head_oid: str = "",
    things: Mapping[str, Thing] | None = None,
    config: paths.HarnessPaths | None = None,
    snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """General repairs require line ancestry. Apply can also prove one exact integrated source.

    `things` says for each repository, by its folder, what that source was at the start.
    What is not exactly that right before its removal is somebody else's, and stays. So
    does what is not in there, in the other repositories of the task folder as well.

    An exact source is the business of its own repository. Another one has a part in it
    only where it has a checkout in the same task folder, and nothing that is wrong there
    stops the removal: the checkout stays, and the folder with it.
    """
    cfg = config or paths.resolve()
    exact = bool(only_repo and only_branch and landed_branch_oid and landed_head_oid)
    if snapshot is not None:
        parity.require_workspace(snapshot)
        snap = snapshot
    elif exact:
        snap = parity.unit_snapshot(
            cfg,
            workspace,
            unit=parity.UnitRefs(
                source="refs/heads/" + only_branch, checkout=only_worktree
            ),
            only=sharing(workspace, cast(Path, only_repo), only_worktree, cfg),
        )
    else:
        snap = parity.leftovers_snapshot(cfg, workspace)
        parity.require_workspace(snap)
    report: dict[str, Any] = {
        "applied": apply,
        "stale_worktrees": [],
        "removed_worktrees": [],
        "skipped_worktrees": [],
        "merged_branches": [],
        "deleted_branches": [],
        "skipped_branches": [],
        "removed_folders": [],
        "skipped_folders": [],
        "pending_siblings": [],
        "landed_branches": [],
    }
    folders: dict[Path, tuple[Path, fs.LinkFolder]] = {}
    own = next((r for r in snap["repos"] if r["path"] == str(only_repo)), None)
    report["issues"] = [
        i
        for i in (parity.of_one(snap, own) if exact and own else snap)["issues"]
        if i["code"] == "parity_unsafe_checkout"
        or (exact and i["code"] == "parity_changed_during_scan")
    ]
    if report["issues"]:
        if include_worktrees:
            report["stale_worktrees"] = parity.stale(snap)
        return report
    unproven: set[Path] = set()
    try:
        ws = radar.canonical_workspace(
            parity.checked_workspace(workspace, children=not exact)
        )
        target = parity.checked_path(only_repo) if only_repo else None
        if only_worktree:
            parity.checked_path(only_worktree, allow_missing=exact)
        if apply:
            # A caller may hold an old snapshot. Check the original spelling again.
            for repo in snap["repos"]:
                root = Path(repo["path"])
                try:
                    _recheck_registrations(ws, repo)
                except parity.UnsafeCheckout:
                    if not exact or root == target:
                        raise
                    unproven.add(root)
    except parity.UnsafeCheckout as exc:
        report["issues"].append(exc.issue())
        return report
    task = _task(ws, target, only_worktree, cfg)
    if include_branches and not exact:
        report["landed_branches"] = _landed(cfg, ws, snap)
    for repo in snap["repos"]:
        root = Path(repo["path"])
        # General repairs need all of the workspace, and an exact one its repository.
        known = parity.of_one(snap, repo) if exact else snap
        sibling = target is not None and root != target
        if sibling and not task:
            continue
        wt_path = task / root.name if task else only_worktree
        landed = exact and target == root
        thing = (things or {}).get(str(root))
        candidate_trees = [
            t
            for t in repo["worktrees"]
            if (not wt_path or t["path"] == str(wt_path))
            and (not only_branch or t["branch"] == only_branch)
        ]
        if sibling:
            # One request lands one repository. A second member with its
            # own work keeps the task folder until that member is landed.
            member = next(
                (t for t in repo["worktrees"] if t["path"] == str(wt_path)), None
            )
            if root in unproven or exact and not known["complete"]:
                # Nobody can say what is in its checkout. A link to it is no checkout.
                place = cast(Path, wt_path)
                if place.is_dir() and not place.is_symlink():
                    pending = {"repo": root.name, "path": str(place)}
                    report["pending_siblings"].append(pending)
                continue
            if member is None:
                continue
            if (
                not candidate_trees
                or not thing
                or (member["branch"], member["oid"]) != (thing.branch, thing.tip)
                or not member["safe_to_remove"]
                or not member["clean"]
                or parity.cleanup_contents(
                    Path(member["path"]), snap["regenerable_dirs"]
                )[1]
            ):
                report["pending_siblings"].append(member)
                continue
        candidates = [
            b
            for b in repo["branches"]
            if (not only_branch or b["branch"] == only_branch)
            and (only_branch or not b["protected"] and b["merge_kind"] != "unmerged")
        ]
        if not include_worktrees:
            candidate_trees = []
        if not include_branches:
            candidates = []
        report["stale_worktrees"].extend(
            t
            for t in candidate_trees
            if t["leftover"] and (t["clean"] or t["merge_kind"] == "prunable")
        )
        report["merged_branches"].extend(
            b
            for b in candidates
            if b["merge_kind"] in {"merged", "advisory_patch_equivalent"} or landed
        )
        if not apply:
            continue
        # A fresh lease read is required before applying a previously displayed plan.
        claims, _ = radar.active_claims(cfg, ws)
        unknown = any(not c.checkout for c in claims)
        claimed = {c.checkout for c in claims}
        hold = ""
        if not known["complete"]:
            hold = "inventory_incomplete"
        elif not parity.full_inventory(known, require_patches=not exact):
            hold = "topic_evidence_required"
        elif unknown or repo.get("unknown_claims"):
            hold = "unknown_claim"
        # A patch failure cannot withdraw a verified landing. Siblings
        # still need their own ancestry and registration checks.
        unjudged = {
            b["branch"]
            for b in repo["branches"]
            if not landed and repo["line_oid"] and b["merge_kind"] == "unknown"
        }
        registrations: dict[Path, Path] | None = None
        for wt in candidate_trees:
            path = Path(wt["path"])
            reason = ""
            missing = wt["merge_kind"] == "prunable"
            if hold:
                reason = hold
            elif (
                wt["protected"]
                or wt["locked"]
                or not wt["branch"]
                or wt["owners"]
                or str(path if root == ws else path.parent) in claimed
            ):
                reason = "protected_or_active_worktree"
            elif (
                (not missing and not wt["clean"])
                or Path.cwd().is_relative_to(path)
                or workspace.resolve().is_relative_to(path)
            ):
                reason = "dirty_or_current_worktree"
            elif wt["branch"] in unjudged:
                reason = "patch_unavailable"
            elif landed and wt["oid"] != landed_branch_oid:
                reason = "source_advanced"
            elif not landed and not wt["safe_to_remove"]:
                reason = "requires_line_ancestry"
            else:
                try:
                    contents: tuple[list[str], list[str]] = ([], [])
                    current = parity.worktrees(root)
                    live = next(
                        (x for x in current if x["worktree"] == str(path)),
                        dict[str, str](),
                    )
                    if (
                        live.get("HEAD") != wt["oid"]
                        or live.get("branch") != "refs/heads/" + wt["branch"]
                        or "locked" in live
                    ):
                        reason = "source_advanced"
                    elif missing and ("prunable" not in live or os.path.lexists(path)):
                        reason = "source_advanced"
                    elif not missing and not parity.checkout_idle(path):
                        reason = "busy_worktree"
                    elif (
                        not missing
                        and (
                            contents := parity.cleanup_contents(
                                path, snap["regenerable_dirs"]
                            )
                        )[1]
                    ):
                        wt = {**wt, "retained_paths": contents[1]}
                        reason = "ignored_or_dirty_content"
                    elif not missing and parity.holds_submodules(path):
                        reason = "holds_submodules"
                    elif parity.read(
                        root, "rev-parse", "HEAD" if landed else repo["line"]
                    ).decode().strip() != (
                        landed_head_oid if landed else repo["line_oid"]
                    ):
                        reason = "base_advanced"
                    else:
                        if missing:
                            if registrations is None:
                                registrations = parity.worktree_registrations(root)
                            if not parity.registration_clean(
                                root, registrations.get(path), path, wt["oid"]
                            ):
                                report["skipped_worktrees"].append(
                                    {**wt, "skip_reason": "unverified_registration"}
                                )
                                continue
                        # Git can remove several members from one task. Do not
                        # discover its identity or its mirrors after that change.
                        task_plan = None
                        if (
                            root != ws
                            and path.name == root.name
                            and (boundary := parity.task_folder(path.parent, cfg))
                            # A prunable member can still be the last record of a task.
                            and (not missing or os.path.lexists(path.parent))
                        ):
                            task_plan = folders.get(path.parent)
                            with fs.SafeDir.open(
                                path.parent.parent,
                                root=boundary,
                                expected=task_plan[1].parent if task_plan else None,
                            ) as project:
                                if task_plan is None:
                                    task_plan = (
                                        boundary,
                                        project.link_folder(path.parent.name),
                                    )
                                else:
                                    project.check_folder(
                                        path.parent.name, task_plan[1].directory
                                    )
                        _remove_registered(
                            root,
                            path,
                            missing=missing,
                            slot=(registrations or {}).get(path) if missing else None,
                            only=(
                                thing.registration
                                if thing and thing.checkout == str(path)
                                else ""
                            )
                            if exact
                            else None,
                        )
                        report["removed_worktrees"].append(
                            {**wt, "removed_ignored_dirs": contents[0]}
                        )
                        if task_plan:
                            folders[path.parent] = task_plan
                except parity.UnsafeCheckout as exc:
                    report["issues"].append(exc.issue())
                    reason = exc.reason
                except (HarnessError, OSError) as exc:
                    reason = (
                        exc.code
                        if isinstance(exc, HarnessError)
                        else "worktree_remove_failed"
                    )
            if reason:
                report["skipped_worktrees"].append({**wt, "skip_reason": reason})
        if not candidates:
            continue
        occupied = {
            w.get("branch", "").removeprefix("refs/heads/")
            for w in parity.worktrees(root)
        }
        freed = {
            x["branch"]
            for x in report["removed_worktrees"]
            if x["repo_path"] == str(root)
        }
        deletions: list[dict[str, Any]] = []
        for item in candidates:
            reason = ""
            if hold:
                reason = hold
            elif item["branch"] in unjudged:
                reason = "patch_unavailable"
            elif item["protected"] or item["owners"] or item["branch"] in occupied:
                reason = "protected_or_active_worktree"
            elif landed and item["oid"] != landed_branch_oid:
                reason = "source_advanced"
            elif not landed and item["merge_kind"] != "merged":
                reason = (
                    "advisory_patch_equivalent_requires_ancestry"
                    if item["merge_kind"] == "advisory_patch_equivalent"
                    else "requires_line_ancestry"
                )
            if reason:
                report["skipped_branches"].append({**item, "skip_reason": reason})
            else:
                deletions.append(item)
        if deletions:
            base_ref = "HEAD" if landed else repo["line"]
            expected = landed_head_oid if landed else repo["line_oid"]
            payload = f"verify {base_ref} {expected}\n" + "".join(
                f"delete refs/heads/{b['branch']} {b['oid']}\n" for b in deletions
            )
            try:
                parity.checked_checkout(root, main=root)
                for item in deletions:
                    for part in ("refs/heads", "logs/refs/heads"):
                        parity.checked_path(
                            root / ".git" / part / item["branch"], allow_missing=True
                        )
                    if exact and (
                        why := _changed(root, item, thing, item["branch"] in freed)
                    ):
                        raise HarnessError(why)
                parity.read(root, "update-ref", "--stdin", data=os.fsencode(payload))
            except parity.UnsafeCheckout as exc:
                report["issues"].append(exc.issue())
                report["skipped_branches"].extend(
                    {**b, "skip_reason": exc.reason} for b in deletions
                )
                continue
            except HarnessError as exc:
                report["skipped_branches"].extend(
                    {**b, "skip_reason": exc.code} for b in deletions
                )
            else:
                report["deleted_branches"].extend(deletions)
    if task and report["pending_siblings"]:
        folders.pop(task, None)
    for folder, (boundary, expected_folder) in folders.items():
        try:
            if _remove_task_folder(folder, root=boundary, expected=expected_folder):
                report["removed_folders"].append(str(folder))
            else:
                report["skipped_folders"].append(str(folder))
        except parity.UnsafeCheckout as exc:
            report["issues"].append(exc.issue())
            report["skipped_folders"].append(str(folder))
        except OSError, HarnessError:
            report["skipped_folders"].append(str(folder))
    return report


def run_gc(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    apply: bool = False,
    include_worktrees: bool = False,
    include_branches: bool = False,
    check_parity: bool = False,
    scratch: bool = False,
    shm_root: Path = Path("/dev/shm"),
    now: float | None = None,
) -> dict[str, Any]:
    """Run workspace hygiene audit (and optional safe cleanup when apply=True)."""
    if scratch and not apply:
        raise HarnessError("gc_scratch_requires_fix")
    requested = apply
    try:
        ws = parity.checked_workspace(workspace)
    except parity.UnsafeCheckout as exc:
        return {
            "ok": False,
            "workspace": str(workspace),
            "applied": False,
            "repair_failed": requested,
            "cleaned": [],
            "issues": [exc.issue()],
            "leftovers": parity.leftovers_snapshot(config, workspace),
        }
    ts = time.time() if now is None else now
    snap = radar.snapshot(
        config, ws, include_scratch=True, shm_root=shm_root, now=int(ts)
    )

    parity.require_workspace(snap["leftovers"])
    if any(
        i["code"] == "parity_unsafe_checkout" or parity.is_config_error(i["code"])
        for i in snap["leftovers"]["issues"]
    ):
        apply = False

    expired_slots = watchdog.prune_slots(config, now=int(ts), apply=apply)
    expired_claims = _prune_all_radar_dbs(config, now=int(ts), apply=apply)
    stale_locks = _scan_stale_git_locks(ws, now=ts)
    rule_bloat = _scan_rule_bloat(ws)

    cleaned: list[str] = []
    if apply:
        for lock in stale_locks:
            if lock["safe_to_remove"]:
                try:
                    if _remove_lock(lock):
                        lock["removed"] = True
                        cleaned.append(f"removed stale lock {lock['path']}")
                    else:
                        lock["reason"] = "lock changed during cleanup"
                except (OSError, HarnessError) as exc:
                    lock["reason"] = (
                        exc.code
                        if isinstance(exc, HarnessError)
                        else "lock removal failed"
                    )

    # Directory size and age alone never establish ownership of shared scratch.
    prefix = f"harness-{radar.workspace_id(ws)}-"
    shm_items: list[dict[str, Any]] = []
    if snap["scratch_warnings"]:
        with fs.SafeDir.open(shm_root, root=shm_root) as area:
            consumers: set[str] = (
                _open_paths_under(str(area.path)) if scratch else set()
            )
            occupied: dict[str, int] = {}
            for path in consumers:
                parts = Path(path).relative_to(area.path).parts
                if parts:
                    occupied[parts[0]] = occupied.get(parts[0], 0) + 1
            for w in snap["scratch_warnings"]:
                wpath = Path(w["path"])
                name = wpath.name
                held = occupied.get(name, 0) if scratch else None
                item: dict[str, Any] = {
                    **w,
                    "is_dir": False,
                    "open_handles": held,
                    "safe_to_remove": False,
                    "removed": False,
                    "selected": False,
                }
                shm_items.append(item)
                if (
                    wpath.parent != shm_root
                    or not name.startswith(prefix)
                    or name == prefix
                ):
                    item["reason"] = "outside_workspace_prefix"
                    continue
                if not scratch:
                    item["reason"] = "requires --fix --scratch"
                    continue
                item["selected"] = True
                try:
                    info = area.info(name, directory=True)
                    if info is None:
                        item["reason"] = "scratch_missing"
                        continue
                    item["is_dir"] = True
                    if held or not Path("/proc/self/fd").is_dir():
                        item["reason"] = "open_or_unknown"
                        continue
                    if ts - info.st_mtime < 12 * 3600:
                        item["reason"] = "too_recent"
                        continue
                    item["safe_to_remove"] = True
                    if apply:
                        area.remove_tree(name, info)
                        cleaned.append(
                            f"removed stale scratch dir {wpath} ({w['size_mb']} MB)"
                        )
                        item["removed"] = True
                except (OSError, HarnessError) as exc:
                    item["reason"] = (
                        exc.code
                        if isinstance(exc, HarnessError)
                        else "scratch_removal_failed"
                    )

    wt_branch_report: dict[str, Any] | None = None
    if include_worktrees or include_branches:
        wt_branch_report = cleanup_worktrees_and_branches(
            ws,
            config=config,
            snapshot=snap["leftovers"],
            include_worktrees=include_worktrees,
            include_branches=include_branches,
            apply=apply,
        )
        for rw in cast(list[dict[str, Any]], wt_branch_report["removed_worktrees"]):
            cleaned.append(
                f"removed merged worktree {rw['repo']}:{rw['path']} ({rw['reason']})"
            )
        for db in cast(list[dict[str, Any]], wt_branch_report["deleted_branches"]):
            cleaned.append(
                f"deleted merged branch {db['repo']}:{db['branch']} (merged into {db['base_ref']})"
            )

    if apply and expired_slots:
        cleaned.append(f"pruned {expired_slots} idle watchdog slot(s)")
    if apply and expired_claims:
        cleaned.append(f"pruned {expired_claims} expired radar claim(s)")
    if apply:
        pruned_tel = telemetry.prune(config, now=int(ts))
        if pruned_tel:
            cleaned.append(f"pruned {pruned_tel} aged telemetry event(s)")
    # Clear stale scratch cache after cleanup so next brief reflects fresh state.
    if apply and cleaned:
        cache_file = config.state / "radar" / "scratch-cache.json"
        try:
            if cache_file.is_file():
                files.atomic_write(cache_file, b"{}\n")
        except OSError:
            pass  # best-effort cache invalidation after gc
    telemetry.record(
        config,
        ws,
        radar.current_actor(),
        "gc_run",
        ok=True,
        count=len(cleaned),
        meta={
            "applied": apply,
            "worktrees": include_worktrees,
            "branches": include_branches,
        },
        now=int(ts),
    )

    inventory = snap["leftovers"]
    if apply and wt_branch_report:
        inventory = parity.leftovers_snapshot(config, ws, now=int(ts))
    errors = not parity.full_inventory(inventory)
    repair_failed = bool(
        requested
        and (
            not apply
            or errors
            or any(lock.get("reason") for lock in stale_locks)
            or any(i["selected"] and not i["removed"] for i in shm_items)
            or (
                wt_branch_report
                and any(
                    wt_branch_report[k]
                    for k in (
                        "issues",
                        "skipped_folders",
                        "skipped_worktrees",
                        "skipped_branches",
                    )
                )
            )
        )
    )
    outstanding = bool(
        (not apply and (expired_claims or expired_slots))
        or any(
            not item["pid_alive"] and not item.get("removed") for item in stale_locks
        )
        or any(not item["removed"] for item in shm_items)
        or rule_bloat
        or int(snap["unclaimed_dirty_count"]) >= 20
        or (include_worktrees and parity.stale(inventory))
        or (include_branches and _merged(inventory))
    )
    return {
        "ok": not repair_failed
        and not outstanding
        and not errors
        and (not check_parity or inventory["ready"]),
        "repair_failed": repair_failed,
        "scratch_prefix": prefix,
        "leftovers": inventory,
        "workspace": str(ws),
        "applied": apply,
        "expired_radar_claims": expired_claims,
        "expired_watchdog_slots": expired_slots,
        "unclaimed_dirty_count": int(snap["unclaimed_dirty_count"]),
        "unclaimed_top_areas": snap["unclaimed_top_areas"],
        "stale_git_locks": stale_locks,
        "scratch_items": shm_items,
        "rule_bloat": rule_bloat,
        "worktrees_and_branches": wt_branch_report,
        "cleaned": cleaned,
    }


def cleanup_details(wb: dict[str, Any]) -> list[str]:
    """Explain exactly what build output was removed and what was preserved."""
    lines = [
        f"{parity.describe(i, full=True)}. Run {i['next_command']}"
        if i["code"] == "parity_changed_during_scan"
        else parity.describe(i)
        for i in wb.get("issues", [])
    ]
    for removed in wb.get("removed_worktrees", []):
        if removed.get("removed_ignored_dirs"):
            lines.append(
                f"  Removed ignored build directories under {removed['path']!r}: {removed['removed_ignored_dirs']!r}"
            )
    for pending in wb.get("pending_siblings", []):
        lines.append(
            f"  Retained sibling {pending['repo']} at {pending['path']!r} for separate landing."
        )
    for name in ("skipped_branches", "skipped_worktrees"):
        for item in wb.get(name, []):
            if item.get("retained_paths"):
                lines.append(f"  Protected files {item['retained_paths']!r}")
            lines.append(
                f"  Retained {item['repo']} {item.get('path') or item['branch']} ({item['skip_reason']})"
            )
    for folder in wb.get("skipped_folders", []):
        lines.append(
            f"  Task folder left behind: {folder!r}. Review with checkout-audit."
        )
    return lines


def format_gc_text(report: dict[str, Any]) -> str:
    if report.get("issues"):
        return "\n".join(parity.describe(i) for i in report["issues"])
    lines: list[str] = [f"Harness GC ({Path(str(report['workspace'])).name}):"]
    lines.append(
        f"  Dirty checkout: {report['unclaimed_dirty_count']} unclaimed dirty file(s)"
    )
    for issue in report.get("leftovers", {}).get("issues", []):
        lines.append(f"  {parity.describe(issue)}. Run {issue['next_command']}")
    if report.get("expired_watchdog_slots") and not report["applied"]:
        lines.append(f"  Idle watchdog slots: {report['expired_watchdog_slots']}")
    if report["expired_radar_claims"]:
        verb = "pruned" if report["applied"] else "expired"
        lines.append(f"  Radar claims: {report['expired_radar_claims']} {verb}")
    locks = report["stale_git_locks"]
    if locks:
        for lock in locks:
            if lock.get("reason"):
                lines.append(f"  Retained {lock['path']!r} ({lock['reason']})")
        dead = sum(1 for item in locks if not item["pid_alive"])
        removable = sum(1 for item in locks if item["safe_to_remove"])
        lines.append(
            f"  Stale git locks: {len(locks)} total ({dead} dead-PID, {removable} >24h safe to clean)"
        )
    if report["scratch_items"]:
        for item in report["scratch_items"][:5]:
            tag = (
                " [removed]"
                if item.get("removed")
                else f" ({item.get('reason', 'retained')}, open={item['open_handles']})"
            )
            lines.append(
                f"  Scratch: {item['path']} — {item['size_mb']} MB, {item['age_hours']}h old{tag}"
            )
    if report["rule_bloat"]:
        lines.append(
            "  Rule-file bloat (>250 lines or >20 KB; consider ~100-line Map + scoped docs):"
        )
        for rb in report["rule_bloat"]:
            lines.append(
                f"    - {rb['path']}: {rb['lines']} lines ({rb['bytes'] // 1024} KB)"
            )
    wb = cast(dict[str, Any] | None, report.get("worktrees_and_branches"))
    if wb is not None:
        wts = cast(list[dict[str, Any]], wb.get("stale_worktrees", []))
        brs = cast(list[dict[str, Any]], wb.get("merged_branches", []))
        if wts:
            lines.append(f"  Merged/prunable worktrees ({len(wts)}):")
            for w in wts[:8]:
                lines.append(
                    f"    - {w['repo']}: {w['path']} [{w['branch'] or 'detached'}] ({w['reason']})"
                )
        if brs:
            lines.append(f"  Merged local branches ({len(brs)}):")
            for b in brs[:8]:
                active = " [in worktree]" if b.get("checked_out_in_worktree") else ""
                lines.append(
                    f"    - {b['repo']}: {b['branch']} (merged into {b['base_ref']}){active}"
                )
        if kept := cast(list[dict[str, Any]], wb.get("landed_branches", [])):
            lines.append(
                f"  Landed as another commit, and still here ({len(kept)}). Nobody can say"
                " who uses them, so they stay. The command removes one, with the files that"
                " Git ignores in its checkout:"
            )
            for b in kept:
                known = ", ".join(x[:12] for x in b["landed_as"])
                as_what = f"landed as {known}" if known else "Git could not say as what"
                how = (
                    f"`{b['command']}`"
                    if b["command"]
                    else f"look at {b['path']!r} with checkout-audit. No command removes"
                    " it safely, for example because of submodules with stores of their own"
                )
                lines.append(f"    - {b['repo']}: {b['branch']} ({as_what}): {how}")
        lines.extend(cleanup_details(wb))
    if report["cleaned"]:
        lines.append("  Cleaned:")
        for c in report["cleaned"]:
            lines.append(f"    * {c}")
    elif not any(
        [
            report["leftovers"]["issues"],
            report["expired_radar_claims"],
            report.get("expired_watchdog_slots"),
            locks,
            report["scratch_items"],
            report["rule_bloat"],
            wb
            and any(
                wb.get(name)
                for name in ("stale_worktrees", "merged_branches", "landed_branches")
            ),
            int(report["unclaimed_dirty_count"]) >= 20,
        ]
    ):
        lines.append("  All hygiene checks clean.")
    return "\n".join(lines)
