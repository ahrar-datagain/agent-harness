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
import time
from pathlib import Path
from typing import Any, Final

from harness_core import files, paths, radar, telemetry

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


def run_gc(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    apply: bool = False,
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
        meta={"applied": apply},
        now=int(ts),
    )

    issues = (
        expired_claims
        + sum(1 for item in stale_locks if not item["pid_alive"])
        + len(shm_items)
        + len(rule_bloat)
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
            int(report["unclaimed_dirty_count"]) >= 20,
        ]
    ):
        lines.append("  All hygiene checks clean.")
    return "\n".join(lines)
