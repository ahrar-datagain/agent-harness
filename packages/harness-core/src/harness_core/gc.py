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
import subprocess
import time
from pathlib import Path
from typing import Any, Final, cast

from harness_core import files, paths, radar, telemetry, watchdog

_T3_LOCK_RE: Final = re.compile(r"^index\.t3-refresh-(\d+)-\d+\.lock$")
_RULE_MAX_LINES: Final = 250
_RULE_MAX_BYTES: Final = 20_480
_SAFE_LOCK_AGE_S: Final = 86_400  # 24h before --fix removes a dead-PID lockfile
PROTECTED_BRANCHES: Final[frozenset[str]] = frozenset(
    {"main", "master", "qa", "shared-line", "develop", "production", "prod"}
)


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


def _default_base_ref(repo: Path) -> str:
    for ref in ("origin/qa", "origin/main", "origin/master", "main", "master"):
        proc = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", ref],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if proc.returncode == 0:
            return ref
    return ""


def scan_merged_branches(workspace: Path) -> list[dict[str, Any]]:
    """Find local non-protected branches fully merged into base ref and not active in any dirty worktree."""
    ws = workspace.resolve()
    merged: list[dict[str, Any]] = []
    for repo in radar.discover_repos(ws):
        base_ref = _default_base_ref(repo)
        if not base_ref:
            continue
        cur_p = subprocess.run(
            ["git", "-C", str(repo), "branch", "--show-current"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        current_branch = cur_p.stdout.strip() if cur_p.returncode == 0 else ""

        # Collect branches checked out in active worktrees so we never delete an in-use branch.
        wt_branches: set[str] = set()
        wt_p = subprocess.run(
            ["git", "-C", str(repo), "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if wt_p.returncode == 0:
            for ln in wt_p.stdout.splitlines():
                if ln.startswith("branch refs/heads/"):
                    wt_branches.add(ln[len("branch refs/heads/") :].strip())

        merged_set: set[str] = set()
        mp = subprocess.run(
            ["git", "-C", str(repo), "branch", "--merged", base_ref],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if mp.returncode == 0:
            for ln in mp.stdout.splitlines():
                b = ln.lstrip("*+ ").strip()
                if not b or b in PROTECTED_BRANCHES or b == current_branch:
                    continue
                merged_set.add(b)
                merged.append(
                    {
                        "repo": repo.name,
                        "repo_path": str(repo),
                        "branch": b,
                        "base_ref": base_ref,
                        "merge_kind": "merged",
                        "checked_out_in_worktree": b in wt_branches,
                    }
                )

        # Also report linear patch-equivalent branches as ADVISORY only (never auto-deleted by `gc --fix`).
        all_p = subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "for-each-ref",
                "--format=%(refname:short)",
                "refs/heads",
            ],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if all_p.returncode == 0:
            for ln in all_p.stdout.splitlines():
                b = ln.strip()
                if (
                    not b
                    or b in merged_set
                    or b in PROTECTED_BRANCHES
                    or b == current_branch
                ):
                    continue
                if watchdog.is_branch_cherry_picked(repo, b, base_ref):
                    merged.append(
                        {
                            "repo": repo.name,
                            "repo_path": str(repo),
                            "branch": b,
                            "base_ref": base_ref,
                            "merge_kind": "advisory_patch_equivalent",
                            "checked_out_in_worktree": b in wt_branches,
                        }
                    )
    return merged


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
) -> dict[str, Any]:
    """Safely audit or prune ONLY clean ancestry-merged linked worktrees and merged non-protected branches.

    General GC requires true git ancestry (`git branch --merged` + `git branch -d`) and NEVER uses `-D`
    or `git worktree remove --force`. Linear patch-equivalent branches remain advisory unless
    `landed_branch_oid` proves `harness land --apply` just integrated that exact tip OID, in which case
    deletion uses atomic CAS `git update-ref -d refs/heads/<branch> <expected_oid>` so a concurrent commit
    on that branch can never be lost.
    """
    ws = workspace.resolve()
    only_repo_res = only_repo.resolve() if only_repo is not None else None
    repo_by_name = {r.name: r for r in radar.discover_repos(ws)}

    stale_wts = watchdog.stale_worktrees(ws) if include_worktrees else []
    if only_repo_res is not None:
        stale_wts = [
            w
            for w in stale_wts
            if (rp := repo_by_name.get(str(w["repo"]))) is not None
            and rp.resolve() == only_repo_res
        ]
    if only_worktree is not None:
        want_wt = str(only_worktree.resolve())
        stale_wts = [
            w for w in stale_wts if str(Path(str(w["path"])).resolve()) == want_wt
        ]

    removed_wts: list[dict[str, Any]] = []
    skipped_wts: list[dict[str, Any]] = []

    def _matches_verified_landed_oid(
        repo_p: Path, branch: str, expected_oid: str
    ) -> bool:
        if not expected_oid or not branch or branch in PROTECTED_BRANCHES:
            return False
        rev = subprocess.run(
            ["git", "-C", str(repo_p), "rev-parse", "--verify", f"refs/heads/{branch}"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        return rev.returncode == 0 and rev.stdout.strip() == expected_oid.strip()

    def _branch_checked_out_anywhere(repo_p: Path, branch: str) -> bool:
        wt_p = subprocess.run(
            ["git", "-C", str(repo_p), "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if wt_p.returncode != 0:
            # Fail closed if worktree listing fails.
            return True
        needle = f"branch refs/heads/{branch}"
        return any(ln.strip() == needle for ln in wt_p.stdout.splitlines())

    if apply and include_worktrees:
        for wt in stale_wts:
            wpath = Path(str(wt["path"]))
            repo_path = repo_by_name.get(str(wt["repo"]))
            if repo_path is None:
                skipped_wts.append({**wt, "skip_reason": "repo_not_found"})
                continue
            mkind = str(wt.get("merge_kind", "merged"))
            wbranch = str(wt.get("branch", ""))
            if mkind == "advisory_patch_equivalent":
                # Only remove a patch-equivalent worktree when `land --apply` proved the exact tip OID!
                if not (
                    only_branch.strip()
                    and wbranch == only_branch.strip()
                    and _matches_verified_landed_oid(
                        repo_path, wbranch, landed_branch_oid
                    )
                ):
                    skipped_wts.append(
                        {
                            **wt,
                            "skip_reason": "advisory_patch_equivalent_requires_ancestry",
                        }
                    )
                    continue
            if wt.get("reason") == "prunable" or not wpath.exists():
                subprocess.run(
                    ["git", "-C", str(repo_path), "worktree", "prune"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                removed_wts.append(wt)
                continue
            # Double-check working tree is clean before removing (never --force).
            st = subprocess.run(
                ["git", "-C", str(wpath), "status", "--porcelain"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            if st.returncode != 0 or st.stdout.strip():
                skipped_wts.append({**wt, "skip_reason": "dirty_worktree"})
                continue
            rm = subprocess.run(
                ["git", "-C", str(repo_path), "worktree", "remove", str(wpath)],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if rm.returncode == 0:
                removed_wts.append(wt)
            else:
                skipped_wts.append(
                    {
                        **wt,
                        "skip_reason": (rm.stderr or rm.stdout).strip()[:160],
                    }
                )

    # Scan merged branches AFTER worktree removal so freed merged branches can be deleted cleanly!
    merged_branches = scan_merged_branches(ws) if include_branches else []
    if only_repo_res is not None:
        merged_branches = [
            b
            for b in merged_branches
            if Path(str(b["repo_path"])).resolve() == only_repo_res
        ]
    if only_branch.strip():
        want_b = only_branch.strip()
        merged_branches = [b for b in merged_branches if b["branch"] == want_b]

    deleted_branches: list[dict[str, Any]] = []
    skipped_branches: list[dict[str, Any]] = []
    if apply and include_branches:
        for item in merged_branches:
            bname = str(item["branch"])
            if bname in PROTECTED_BRANCHES or item.get("checked_out_in_worktree"):
                skipped_branches.append(
                    {
                        **item,
                        "skip_reason": "protected_or_active_worktree",
                    }
                )
                continue
            merge_kind = str(item.get("merge_kind", "merged"))
            repo_p = Path(str(item["repo_path"]))
            base_ref = str(item["base_ref"])
            if merge_kind == "advisory_patch_equivalent":
                # Strict safety: general GC NEVER deletes patch-equivalent branches!
                # Post-land cleanup uses atomic CAS `git update-ref -d <ref> <expected_oid>`
                # after verifying zero active worktrees and zero merges.
                expected_oid = landed_branch_oid.strip()
                if not (
                    only_branch.strip() == bname
                    and expected_oid
                    and not _branch_checked_out_anywhere(repo_p, bname)
                    and watchdog.is_branch_cherry_picked(repo_p, bname, base_ref)
                ):
                    skipped_branches.append(
                        {
                            **item,
                            "skip_reason": "advisory_patch_equivalent_requires_ancestry",
                        }
                    )
                    continue
                dp = subprocess.run(
                    [
                        "git",
                        "-C",
                        str(repo_p),
                        "update-ref",
                        "-d",
                        f"refs/heads/{bname}",
                        expected_oid,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
            else:
                # Lowercase -d strictly guarantees git refuses any unmerged branch!
                dp = subprocess.run(
                    ["git", "-C", str(repo_p), "branch", "-d", bname],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
            if dp.returncode == 0:
                deleted_branches.append(item)
            else:
                skipped_branches.append(
                    {
                        **item,
                        "skip_reason": (dp.stderr or dp.stdout).strip()[:160],
                    }
                )

    return {
        "applied": apply,
        "stale_worktrees": stale_wts,
        "removed_worktrees": removed_wts,
        "skipped_worktrees": skipped_wts,
        "merged_branches": merged_branches,
        "deleted_branches": deleted_branches,
        "skipped_branches": skipped_branches,
    }


def run_gc(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    apply: bool = False,
    include_worktrees: bool = False,
    include_branches: bool = False,
    shm_root: Path = Path("/dev/shm"),
    now: float | None = None,
) -> dict[str, Any]:
    """Run workspace hygiene audit (and optional safe cleanup when apply=True)."""
    ws = workspace.resolve()
    ts = time.time() if now is None else now
    snap = radar.snapshot(
        config, ws, include_scratch=True, shm_root=shm_root, now=int(ts)
    )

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

    wt_issues = (
        len(cast(list[Any], wt_branch_report["stale_worktrees"]))
        + len(cast(list[Any], wt_branch_report["merged_branches"]))
        if wt_branch_report is not None
        else 0
    )
    issues = (
        expired_claims
        + sum(1 for item in stale_locks if not item["pid_alive"])
        + len(shm_items)
        + len(rule_bloat)
        + wt_issues
        + (1 if int(snap["unclaimed_dirty_count"]) >= 20 else 0)
    )
    return {
        "ok": issues == 0
        or (apply and not any(not i.get("removed") for i in shm_items)),
        "workspace": str(ws),
        "applied": apply,
        "expired_radar_claims": expired_claims,
        "unclaimed_dirty_count": int(snap["unclaimed_dirty_count"]),
        "unclaimed_top_areas": snap["unclaimed_top_areas"],
        "stale_git_locks": stale_locks,
        "scratch_items": shm_items,
        "rule_bloat": rule_bloat,
        "worktrees_and_branches": wt_branch_report,
        "cleaned": cleaned,
    }


def format_gc_text(report: dict[str, Any]) -> str:
    lines: list[str] = [f"Harness GC ({Path(str(report['workspace'])).name}):"]
    lines.append(
        f"  Dirty checkout: {report['unclaimed_dirty_count']} unclaimed dirty file(s)"
    )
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
    if report["cleaned"]:
        lines.append("  Cleaned:")
        for c in report["cleaned"]:
            lines.append(f"    * {c}")
    elif not any(
        [
            report["expired_radar_claims"],
            locks,
            report["scratch_items"],
            report["rule_bloat"],
            wb and (wb.get("stale_worktrees") or wb.get("merged_branches")),
            int(report["unclaimed_dirty_count"]) >= 20,
        ]
    ):
        lines.append("  All hygiene checks clean.")
    return "\n".join(lines)
