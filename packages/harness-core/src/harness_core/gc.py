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
import shutil
import sqlite3
import stat
import time
from pathlib import Path
from typing import Any, Final, cast

from harness_core import files, parity, paths, radar, telemetry, watchdog
from harness_core.errors import HarnessError
from harness_core.parity import PROTECTED_BRANCHES as PROTECTED_BRANCHES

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
    for repo in radar.discover_repos(workspace):
        git_dir = repo / ".git"
        if not git_dir.is_dir():
            continue
        try:
            entries = sorted(os.scandir(git_dir), key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            m = _T3_LOCK_RE.match(entry.name)
            if not m:
                continue
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            pid = int(m.group(1))
            age_h = max(0.0, (now - st.st_mtime) / 3600.0)
            alive = _pid_alive(pid)
            locks.append(
                {
                    "path": entry.path,
                    "repo": repo.name,
                    "pid": pid,
                    "pid_alive": alive,
                    "age_hours": round(age_h, 1),
                    "safe_to_remove": (not alive) and (now - st.st_mtime) >= min_age_s,
                }
            )
    return locks


def clean_dead_git_locks(
    workspace: Path, *, min_age_s: int = 3600, now: float | None = None
) -> int:
    """Safely remove dead-PID `.git/index.t3-refresh-*.lock` files older than min_age_s."""
    ts = time.time() if now is None else now
    removed = 0
    for item in _scan_stale_git_locks(workspace, now=ts, min_age_s=min_age_s):
        if not item["safe_to_remove"]:
            continue
        try:
            Path(str(item["path"])).unlink(missing_ok=True)
            removed += 1
        except OSError:
            continue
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
            if cand.is_file() and cand not in candidates:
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
        uri = f"file:{db_path}?mode={'rw' if apply else 'ro'}"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            cfg = radar.effective_settings(conn)
            cutoff = now - int(cfg["lease_minutes"]) * 60
            if apply:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute("DELETE FROM claims WHERE updated_at < ?", (cutoff,))
                conn.execute(
                    "DELETE FROM threads WHERE updated_at < ? "
                    "AND thread_id NOT IN (SELECT DISTINCT thread_id FROM claims)",
                    (cutoff,),
                )
                conn.execute("COMMIT")
                return cur.rowcount
            row = conn.execute(
                "SELECT COUNT(*) FROM claims WHERE updated_at < ?", (cutoff,)
            ).fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()
    except sqlite3.Error, OSError:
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


def _remove_task_folder(folder: Path) -> bool:
    """Only unlink symlinks in a verified task container. Never recurse."""
    with os.scandir(folder) as entries:
        names: list[str] = []
        for entry in entries:
            if not entry.is_symlink():
                return False
            names.append(entry.name)
    fd = os.open(folder, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for name in names:
            if not stat.S_ISLNK(
                os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
            ):
                return False
            os.unlink(name, dir_fd=fd)
    finally:
        os.close(fd)
    folder.rmdir()
    return True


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
    config: paths.HarnessPaths | None = None,
    snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """General repairs require line ancestry. Apply can also prove one exact integrated source."""
    cfg = config or paths.resolve()
    ws = radar.canonical_workspace(workspace)
    snap = snapshot or parity.leftovers_snapshot(cfg, ws)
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
    folders: set[Path] = set()
    target = only_repo.resolve() if only_repo else None
    task = (
        only_worktree.parent
        if only_worktree
        and target
        and target != ws
        and only_worktree.name == target.name
        and parity.task_folder(only_worktree.parent, cfg)
        else None
    )
    for repo in snap["repos"]:
        root = Path(repo["path"])
        sibling = target is not None and root != target
        if sibling and not task:
            continue
        wt_path = task / root.name if task else only_worktree
        landed = bool(
            not sibling
            and landed_head_oid
            and landed_branch_oid
            and only_branch
            and target == root
        )
        candidate_trees = [
            t
            for t in repo["worktrees"]
            if (not wt_path or t["path"] == str(wt_path))
            and (not only_branch or t["branch"] == only_branch)
        ]
        if sibling and not candidate_trees:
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
            t for t in candidate_trees if t["leftover"] and t["clean"]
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
        unsafe = unknown or not snap["complete"] or bool(repo.get("unknown_claims"))
        for wt in candidate_trees:
            path = Path(wt["path"])
            reason = ""
            if (
                unsafe
                or wt["protected"]
                or wt["locked"]
                or not wt["branch"]
                or wt["owners"]
                or str(path if root == ws else path.parent) in claimed
            ):
                reason = "protected_or_active_worktree"
            elif (
                not wt["clean"]
                or Path.cwd().is_relative_to(path)
                or workspace.resolve().is_relative_to(path)
            ):
                reason = "dirty_or_current_worktree"
            elif landed and wt["oid"] != landed_branch_oid:
                reason = "source_advanced"
            elif not landed and not wt["safe_to_remove"]:
                reason = "requires_line_ancestry"
            else:
                try:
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
                    elif not parity.checkout_idle(path):
                        reason = "busy_worktree"
                    elif (
                        contents := parity.cleanup_contents(
                            path, snap["regenerable_dirs"]
                        )
                    )[1]:
                        wt = {**wt, "retained_paths": contents[1]}
                        reason = "ignored_or_dirty_content"
                    elif parity.read(
                        root, "rev-parse", "HEAD" if landed else repo["line"]
                    ).decode().strip() != (
                        landed_head_oid if landed else repo["line_oid"]
                    ):
                        reason = "base_advanced"
                    else:
                        parity.read(root, "worktree", "remove", "--", str(path))
                        report["removed_worktrees"].append(
                            {**wt, "removed_ignored_dirs": contents[0]}
                        )
                        if (
                            root != ws
                            and path.name == root.name
                            and parity.task_folder(path.parent, cfg)
                        ):
                            folders.add(path.parent)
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
        deletions: list[dict[str, Any]] = []
        for item in candidates:
            reason = ""
            if (
                unsafe
                or item["protected"]
                or item["owners"]
                or item["branch"] in occupied
            ):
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
                parity.read(root, "update-ref", "--stdin", data=os.fsencode(payload))
                report["deleted_branches"].extend(deletions)
            except HarnessError as exc:
                report["skipped_branches"].extend(
                    {**b, "skip_reason": exc.code} for b in deletions
                )
    for folder in folders:
        try:
            if _remove_task_folder(folder):
                report["removed_folders"].append(str(folder))
            else:
                report["skipped_folders"].append(str(folder))
        except OSError:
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
    shm_root: Path = Path("/dev/shm"),
    now: float | None = None,
) -> dict[str, Any]:
    """Run workspace hygiene audit (and optional safe cleanup when apply=True)."""
    ws = workspace.resolve()
    ts = time.time() if now is None else now
    snap = radar.snapshot(
        config, ws, include_scratch=True, shm_root=shm_root, now=int(ts)
    )

    expired_slots = watchdog.prune_slots(config, now=int(ts), apply=apply)
    expired_claims = _prune_all_radar_dbs(config, now=int(ts), apply=apply)
    stale_locks = _scan_stale_git_locks(ws, now=ts)
    rule_bloat = _scan_rule_bloat(ws)

    cleaned: list[str] = []
    if apply:
        for lock in stale_locks:
            if lock["safe_to_remove"]:
                try:
                    Path(str(lock["path"])).unlink(missing_ok=True)
                    cleaned.append(f"removed stale lock {lock['path']}")
                except OSError:
                    continue

    # Evaluate stale /dev/shm directories; remove only verified open=0 dirs >12h old under --fix.
    shm_items: list[dict[str, Any]] = []
    for w in snap["scratch_warnings"]:
        wpath = Path(str(w["path"]))
        is_dir = wpath.is_dir() and not wpath.is_symlink()
        open_fds: set[str] = _open_paths_under(str(wpath)) if is_dir else set()
        safe = is_dir and not open_fds and float(w["age_hours"]) >= 12.0
        item = {
            **w,
            "is_dir": is_dir,
            "open_handles": len(open_fds),
            "safe_to_remove": safe,
        }
        if apply and safe:
            try:
                shutil.rmtree(wpath)
                cleaned.append(f"removed stale scratch dir {wpath} ({w['size_mb']} MB)")
                item["removed"] = True
            except OSError:
                item["removed"] = False
        shm_items.append(item)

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
    wt_issues = (
        len(cast(list[Any], wt_branch_report["stale_worktrees"]))
        + len(cast(list[Any], wt_branch_report["merged_branches"]))
        if wt_branch_report is not None
        else 0
    )
    issues = (
        expired_claims
        + expired_slots
        + sum(1 for item in stale_locks if not item["pid_alive"])
        + len(shm_items)
        + len(rule_bloat)
        + wt_issues
        + (1 if int(snap["unclaimed_dirty_count"]) >= 20 else 0)
    )
    return {
        "ok": (not check_parity or inventory["ready"])
        and not any(
            i["code"]
            in (
                "parity_scan_failed",
                "parity_config_invalid",
                "parity_changed_during_scan",
            )
            for i in inventory["issues"]
        )
        and (
            issues == 0
            or (
                apply
                and not rule_bloat
                and not any(not i.get("removed") for i in shm_items)
                and not (
                    wt_branch_report
                    and (
                        wt_branch_report["skipped_folders"]
                        or wt_branch_report["skipped_worktrees"]
                        or wt_branch_report["skipped_branches"]
                    )
                )
            )
        ),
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
    lines: list[str] = []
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
                else f" (open={item['open_handles']})"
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
            wb and (wb.get("stale_worktrees") or wb.get("merged_branches")),
            int(report["unclaimed_dirty_count"]) >= 20,
        ]
    ):
        lines.append("  All hygiene checks clean.")
    return "\n".join(lines)
