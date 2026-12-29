"""Continuous workspace & state garbage collection (OpenAI 'Harness Engineering' GC pattern).

Audits (read-only by default; safe cleanup with --fix):
1. Expired Radar claims & orphaned thread indexes across all tracked workspaces.
2. Stale /dev/shm scratch directories owned by the current user with verified 0 open handles.
3. Stale dead-PID `.git/index.t3-refresh-*.lock` files older than 24 hours.
4. Unclaimed dirty-file buildup per repository.
5. Rule-file bloat (`AGENTS.md` / `CLAUDE.md` exceeding recommended ~250-line / 20 KB map budget).
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
import sys
import time
from collections.abc import Iterable
from contextlib import suppress
from pathlib import Path
from typing import Any, Final, cast

from harness_core import (
    copies_pieces,
    disk,
    disk_clean,
    files,
    fs,
    live,
    parity,
    paths,
    processes,
    radar,
    receipts,
    shared,
    shared_send,
    t3_runs,
    telemetry,
    threads,
    watchdog,
)
from harness_core.errors import HarnessError
from harness_core.parity import PROTECTED_BRANCHES as PROTECTED_BRANCHES
from harness_core.skills import tree

_PIECE: Final = ".lane/PIECE.md"
_T3_LOCK_RE: Final = re.compile(r"^index\.t3-refresh-(\d+)-\d+\.lock$")
_RULE_MAX_LINES: Final = 250
_RULE_MAX_BYTES: Final = 20_480
_CUT_OFF_WALK_AGE_S: Final = 14 * 86_400
_SAFE_LOCK_AGE_S: Final = 86_400
"""How old the lock of a process that is gone has to be before `--fix` removes it."""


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
    repos: Iterable[Path], *, now: float, min_age_s: int = _SAFE_LOCK_AGE_S
) -> list[dict[str, Any]]:
    locks: list[dict[str, Any]] = []
    for repo in repos:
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
                alive = processes.alive(pid)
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
            or processes.alive(lock["pid"])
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
        repos = parity.members(parity.checked_workspace(workspace))
        for item in _scan_stale_git_locks(repos, now=ts, min_age_s=min_age_s):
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
            if not files.has_schema(conn):
                return 0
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


def _remove_registered(
    root: Path,
    path: Path,
    *,
    missing: bool,
    slot: Path | None = None,
) -> None:
    """Pin the approved registration before scoped, non-forcing removal.

    Git accepts a path, so a concurrent rename after the final check cannot be excluded by
    a held directory handle. Never substitute global pruning.
    """

    def there() -> None:
        """Raises where the registration can't be read."""
        _ = parity.registered(slot) if slot else parity.registration(path)

    if missing:
        parity.checked_path(path, allow_missing=True)
        if os.path.lexists(path):
            raise parity.UnsafeCheckout(path)
        there()
        parity.read(root, "worktree", "remove", "--", str(path))
        return
    with fs.SafeDir.open(path, root=path.parent) as held:
        parity.checked_checkout(path, main=root)
        if not os.path.samestat(os.fstat(held.fd), path.lstat()):
            raise parity.UnsafeCheckout(path)
        there()
        parity.read(root, "worktree", "remove", "--", str(path))


def _remove_task_folder(
    folder: Path, *, root: Path, expected: fs.LinkFolder | None = None
) -> bool:
    """Only unlink symlinks in a verified task container. Never recurse. The registered T3 worktrees root contains a project and
    a task."""
    with fs.SafeDir.open(
        folder.parent, root=root, expected=expected.parent if expected else None
    ) as parent:
        return parent.remove_link_folder(
            folder.name, expected or parent.link_folder(folder.name)
        )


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


def _records(root: Path, trees: list[dict[str, Any]]) -> None:
    refs = shared.tracking(root, "refs/harness/open/")
    wanted = sorted({refs[w["record"]] for w in trees if refs.get(w["record"])})
    data = "".join(f"{tip}:{_PIECE}\n" for tip in wanted).encode()
    how = "cat-file", "--batch-check=%(objecttype) %(objectname)"
    rows = parity.read(root, *how, data=data).decode().splitlines()
    saved = dict(zip(wanted, rows, strict=True))
    for wt in trees:
        name = wt["record"]
        wt["previous"] = refs.get(name, wt["oid"])
        wt["saved"] = saved.get(refs.get(name, ""), "")
        missing = name in refs and not wt["saved"].startswith("blob ")
        if missing or not shared.goes(name):
            wt["hold"] = "unreadable_record"


def _piece(path: Path, wt: dict[str, Any], pending: bytearray, apply: bool) -> bytes:
    with fs.SafeDir.open(path / ".lane", root=path) as lane:
        info = lane.info("PIECE.md")
        if not info or os.listdir(lane.fd) != ["PIECE.md"]:
            wt["retained_paths"] = [f".lane/{f}" for f in os.listdir(lane.fd)]
            raise HarnessError("other_lane_contents")
        data = tree.read(Path("PIECE.md"), info, at=lane.fd)
        if "blob " + copies_pieces.number(data, len(wt["oid"]) == 64) != wt["saved"]:
            if apply:
                header = (
                    f"commit {wt['record']}\ncommitter Harness <harness@localhost> {int(time.time())} +0000\n"
                    f"data 8\nPIECE.md\nfrom {wt['previous']}\ndeleteall\nM 100644 inline {_PIECE}\ndata {len(data)}\n"
                )
                pending.extend(header.encode() + data + b"\n\n")
            raise HarnessError("record_needs_copy")
        if not wt["confirmed"]:
            raise HarnessError("record_not_confirmed")
        if apply:
            lane.remove_file("PIECE.md", info)
        return data


def finished(
    root: Path, *, apply: bool = False, config: paths.HarnessPaths | None = None
) -> dict[str, Any]:
    cfg = config or paths.resolve()
    if cfg.platform != "linux" or cfg.home / ".t3" != paths.t3_home():
        return {}
    if not (root / ".harness.toml").is_file() or not (line := live.plan(root).line):
        return {}
    snap = parity.leftovers_snapshot(cfg, root)
    roots = [r["path"] for r in snap["repos"]]
    if not parity.full_inventory(snap) or roots != [str(root)]:
        return {"error": "inventory_incomplete"}
    repo = snap["repos"][0]
    lines = {f"refs/remotes/{line}", f"refs/remotes/origin/{line}"}
    if repo["line"] not in lines or parity.history_cut(root):
        return {"error": "unconfirmed_line"}
    trees = [w for w in repo["worktrees"] if parity.task_folder(Path(w["path"]), cfg)]
    repo["worktrees"] = trees
    edited = {r["checkout"] for r in repo["dirty"] if r["code"] != "??"}
    holds = t3_runs.checkout_holds(time.time() - 2 * disk.DAY)
    for wt in trees:
        path, branch = Path(wt["path"]), wt["branch"]
        wt["hold"] = "no_matching_thread"
        if not branch.startswith("t3/"):
            wt["hold"] = "detached_or_protected"
        elif path.is_dir() and (at := holds.get(str(path))) and at.keys() == {branch}:
            wt["hold"] = at[branch]
        if path.is_dir() and (not wt["hold"] or not apply):
            retained = parity.cleanup_contents(path, parity.DEFAULT_REGENERABLE_DIRS)[1]
            if retained:
                wt["retained_paths"] = retained
                if retained in ([_PIECE], [".lane/"]) and str(path) not in edited:
                    wt["record"] = "refs/harness/open/" + path.name
                else:
                    wt["hold"] = wt["hold"] or "ignored_or_dirty_content"
    if records := [w for w in trees if not w["hold"] and w.get("record")]:
        _records(root, records)
    sent = shared.kept(cfg, "sent.json")
    confirmed = shared_send.confirmed(cfg, parity.store(root), sent)
    base = cfg.home / ".t3/worktrees"
    used = disk_clean.in_use(cfg, str(base), Path("/proc"), time.time())
    for wt in trees:
        wt["hold"] = wt["hold"] or used.why(wt["path"], frozenset())
        wt["confirmed"] = confirmed
        copied = confirmed and shared.goes("refs/heads/" + wt["branch"])
        wt["covered"] = wt["merge_kind"] == "merged" or copied
    got = cleanup_worktrees_and_branches(
        root, config=cfg, snapshot=snap, apply=apply, hourly=True
    )
    removed = got["removed_worktrees"]
    if removed:
        files.ensure_private_dir(disk.folder(cfg))
        fd = files.open_private_append(disk.folder(cfg) / "worktrees.jsonl")
        with os.fdopen(fd, "a") as log:
            for wt in removed:
                row = {k: wt[k] for k in ("path", "branch", "bytes", "oid")}
                print(json.dumps(dict(day=time.strftime("%Y-%m-%d"), **row)), file=log)
    if data := got.get("records"):
        how = "-c", "core.hooksPath=/dev/null", "fast-import", "--quiet", "--done"
        parity.read(root, *how, data=data)
    keep = got["skipped_worktrees"]
    return dict(remove=removed or got["preview"], keep=keep, issues=got["issues"])


def hourly(config: paths.HarnessPaths) -> None:
    for root in {Path(at) for _, at in threads.for_work()[0]}:
        with suppress(OSError, ValueError, HarnessError, sqlite3.Error):
            finished(root, apply=True, config=config)


def cleanup_worktrees_and_branches(
    workspace: Path,
    *,
    include_worktrees: bool = True,
    include_branches: bool = True,
    apply: bool = False,
    config: paths.HarnessPaths | None = None,
    snapshot: dict[str, Any] | None = None,
    hourly: bool = False,
) -> dict[str, Any]:
    """Remove what the line has: checkouts and branches of which it holds every commit."""
    cfg = config or paths.resolve()
    if snapshot is not None:
        snap = snapshot
    else:
        snap = parity.leftovers_snapshot(cfg, workspace)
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
    }
    folders: dict[Path, tuple[Path, fs.LinkFolder]] = {}
    if hourly:
        report["preview"] = list[dict[str, Any]]()
    report["issues"] = [
        i for i in snap["issues"] if i["code"] == "parity_unsafe_checkout"
    ]
    if report["issues"]:
        if include_worktrees:
            report["stale_worktrees"] = parity.stale(snap)
        return report
    try:
        ws = radar.canonical_workspace(parity.checked_workspace(workspace))
        if apply:
            for repo in snap["repos"]:
                _recheck_registrations(ws, repo)
    except parity.UnsafeCheckout as exc:
        report["issues"].append(exc.issue())
        return report
    unread, trees, branches = "", set[str](), set[str]()
    if (apply or hourly) and os.path.lexists(t3 := paths.t3_home(home=cfg.home)):
        try:
            if not t3.samefile(paths.t3_home()):
                raise HarnessError("t3_run_source_missing")
            trees, branches = t3_runs.held()
        except OSError, sqlite3.Error, HarnessError:
            unread = "t3_unreadable"
    for repo in snap["repos"]:
        root = Path(repo["path"])
        candidate_trees = cast(list[dict[str, Any]], repo["worktrees"])
        candidates = [
            b
            for b in repo["branches"]
            if not b["protected"] and b["merge_kind"] != "unmerged"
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
            if b["merge_kind"] in {"merged", "advisory_patch_equivalent"}
        )
        if not apply and not hourly:
            continue
        claims, _ = radar.active_claims(cfg, ws)
        unknown = any(not c.checkout for c in claims)
        claimed = {c.checkout for c in claims}
        hold = unread
        if not snap["complete"]:
            hold = "inventory_incomplete"
        elif not parity.full_inventory(snap):
            hold = "topic_evidence_required"
        elif unknown or repo.get("unknown_claims"):
            hold = "unknown_claim"
        unjudged = {
            b["branch"]
            for b in repo["branches"]
            if repo["line_oid"] and b["merge_kind"] == "unknown"
        }
        registrations: dict[Path, Path] | None = None
        pending = bytearray()
        for wt in candidate_trees:
            path = Path(wt["path"])
            reason = ""
            missing = wt["merge_kind"] == "prunable"
            record = hourly and wt.get("record")
            body = None
            if hourly and wt["hold"]:
                reason = wt["hold"]
            elif hold:
                reason = hold
            elif (
                wt["protected"]
                or wt["locked"]
                or not wt["branch"]
                or (hourly and (missing or wt["branch"] in branches))
                or wt["owners"]
                or str(path if root == ws else path.parent) in claimed
                or not trees.isdisjoint(map(os.path.realpath, (path, path.parent)))
            ):
                reason = "protected_or_active_worktree"
            elif (
                (not missing and not wt["clean"] and not record)
                or Path.cwd().is_relative_to(path)
                or workspace.resolve().is_relative_to(path)
            ):
                reason = "dirty_or_current_worktree"
            elif wt["branch"] in unjudged:
                reason = "patch_unavailable"
            elif not wt["safe_to_remove"] and not (hourly and wt["covered"]):
                reason = "unconfirmed_tip" if hourly else "requires_line_ancestry"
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
                        and not (record and contents[1] == wt["retained_paths"])
                    ):
                        wt = {**wt, "retained_paths": contents[1]}
                        reason = "ignored_or_dirty_content"
                    elif not missing and parity.holds_submodules(path):
                        reason = "holds_submodules"
                    elif (
                        parity.read(root, "rev-parse", repo["line"]).decode().strip()
                        != repo["line_oid"]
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
                        task_plan = None
                        if (
                            root != ws
                            and path.name == root.name
                            and (boundary := parity.task_folder(path.parent, cfg))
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
                        if hourly:
                            size = disk_clean.inside(str(path), False, float("inf"), 0)
                            if size.why:
                                raise HarnessError("worktree_unreadable")
                            wt["bytes"] = size.size
                        body = _piece(path, wt, pending, apply) if record else None
                        if not apply:
                            report["preview"].append(wt)
                            continue
                        _remove_registered(
                            root,
                            path,
                            missing=missing,
                            slot=(registrations or {}).get(path) if missing else None,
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
                if body is not None:
                    files.atomic_write(path / _PIECE, body, replace=False)
                report["skipped_worktrees"].append({**wt, "skip_reason": reason})
        if pending:
            report["records"] = bytes(pending) + b"done\n"
        if hourly:
            removed = {(w["branch"], w["oid"]) for w in report["removed_worktrees"]}
            candidates = [b for b in candidates if (b["branch"], b["oid"]) in removed]
        if not candidates:
            continue
        occupied = {
            w.get("branch", "").removeprefix("refs/heads/")
            for w in parity.worktrees(root)
        }
        deletions: list[dict[str, Any]] = []
        for item in candidates:
            reason = ""
            if hold:
                reason = hold
            elif item["branch"] in unjudged:
                reason = "patch_unavailable"
            elif (
                item["protected"]
                or item["owners"]
                or item["branch"] in occupied | branches
            ):
                reason = "protected_or_active_worktree"
            elif item["merge_kind"] != "merged":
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
            payload = f"verify {repo['line']} {repo['line_oid']}\n" + "".join(
                f"delete refs/heads/{b['branch']} {b['oid']}\n" for b in deletions
            )
            try:
                parity.checked_checkout(root, main=root)
                for item in deletions:
                    for part in ("refs/heads", "logs/refs/heads"):
                        parity.checked_path(
                            root / ".git" / part / item["branch"], allow_missing=True
                        )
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


def _cut_off_walks(
    config: paths.HarnessPaths, *, now: float, remove: bool
) -> list[dict[str, Any]]:
    """Private copies of walks whose run was killed and never repeated. They can hold a client's pictures."""
    items: list[dict[str, Any]] = []
    for path in sorted((config.state / "walks").glob("*/")):
        lock = path.with_name(f"{path.name}.lock")
        if files.lock_is_held(lock):
            continue
        age = now - path.stat().st_mtime
        size = sum(one.stat().st_size for one in path.rglob("*") if one.is_file())
        old = age >= _CUT_OFF_WALK_AGE_S
        why = "requires --fix --scratch" if old else "a cut-off walk, kept 14 days"
        item = {"path": str(path), "size_mb": size // 1_000_000, "reason": why}
        item |= {"age_hours": round(age / 3600), "open_handles": 0, "removed": False}
        item |= {"is_dir": True, "safe_to_remove": old, "selected": old and remove}
        items.append(item)
        if item["selected"]:
            try:
                with files.exclusive_lock(lock, timeout_s=0):
                    fs.owned_tree(path, root=path.parent)
                item["removed"] = True
            except (OSError, HarnessError) as exc:
                item["reason"] = getattr(exc, "code", "scratch_removal_failed")
    return items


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
    """Audit the workspace, and clean up if `apply`. A repository that can't be read is named beside the others, and stops the clean-up.
    Size and age alone never show whose shared scratch something is."""
    if scratch and not apply:
        raise HarnessError("gc_scratch_requires_fix")
    requested = apply
    try:
        ws, broken = parity.usable(workspace)
        if apply and broken:
            raise next(iter(broken.values()))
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

    if any(
        i["code"] == "parity_unsafe_checkout" or parity.is_config_error(i["code"])
        for i in snap["leftovers"]["issues"]
    ):
        apply = False

    expired_slots = watchdog.prune_slots(config, now=int(ts), apply=apply)
    expired_claims = _prune_all_radar_dbs(config, now=int(ts), apply=apply)
    read = [repo for repo in parity.members(ws) if repo not in broken]
    stale_locks = _scan_stale_git_locks(read, now=ts)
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

    prefix = f"harness-{radar.workspace_id(ws)}-"
    shm_items = _cut_off_walks(config, now=ts, remove=apply and scratch)
    cleaned += [f"removed cut-off walk {w['path']}" for w in shm_items if w["removed"]]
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
    if apply and cleaned:
        cache_file = config.state / "radar" / "scratch-cache.json"
        try:
            if cache_file.is_file():
                files.atomic_write(cache_file, b"{}\n")
        except OSError:
            pass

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
        "published_walks": len(receipts.walks(config, ws)),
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
        lines.extend(cleanup_details(wb))
    if walks := report.get("published_walks"):
        lines.append(
            f"  Walks at Colophon: {walks} published from here. Which old ones may go: harness ui publish --due"
        )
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
            wb and any(wb.get(name) for name in ("stale_worktrees", "merged_branches")),
            int(report["unclaimed_dirty_count"]) >= 20,
        ]
    ):
        lines.append("  All hygiene checks clean.")
    return "\n".join(lines)
