"""Lightweight (<20ms, zero-blocking) loop, edit-churn, and workspace-bloat watchdog.

Runs in PostToolUse / SessionStart / SessionEnd hooks without ever blocking a tool call:
- Detects >=3 consecutive identical failing tool calls and emits a 2-line advisory nudge.
- Detects >=6 repeated edits to the same file without a passing `harness verify` receipt.
- Detects workspace/session bloat (stale merged/prunable worktrees, active failure streaks).
- Bounded state per thread, automatically cleaned on SessionEnd.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any, Final, cast

from harness_core import files, paths, radar, receipts, telemetry
from harness_core.errors import HarnessError

FAILURE_LOOP_THRESHOLD: Final = 3
EDIT_CHURN_THRESHOLD: Final = 6
_STREAK_TTL_SECONDS: Final = 4 * 3600
_MAX_TRACKED_STREAKS: Final = 32
_EDIT_TOOLS: Final[frozenset[str]] = frozenset(
    {"Edit", "Write", "MultiEdit", "apply_patch", "write_file", "edit_file"}
)


def _thread_slot(config: paths.HarnessPaths, thread_id: str) -> Path:
    key = hashlib.sha256(thread_id.encode("utf-8")).hexdigest()
    return config.state / "radar" / "watchdog" / (key + ".json")


def _streaks_index(config: paths.HarnessPaths) -> Path:
    return config.state / "radar" / "watchdog" / "streaks.json"


def _fast_read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return cast(dict[str, Any], raw) if isinstance(raw, dict) else {}
    except OSError, ValueError:
        return {}


def _fast_write_json(path: Path, data: dict[str, Any]) -> None:
    """Sub-millisecond atomic rename write without fsync (for ephemeral in-session watchdog counters)."""
    tmp = path.parent / f".{path.name}.{os.getpid()}.tmp"
    payload = json.dumps(data, separators=(",", ":")).encode()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, payload)
    finally:
        os.close(fd)
    os.replace(tmp, path)


def _update_streak_index(
    config: paths.HarnessPaths,
    ws_id: str,
    ws_name: str,
    actor: radar.Actor,
    *,
    failures: int,
    sig: str,
    ts: int,
) -> None:
    idx = _streaks_index(config)
    try:
        files.ensure_private_dir(idx.parent, base=config.state)
        raw = _fast_read_json(idx)
        cur: dict[str, dict[str, Any]] = {}
        for k, v in raw.items():
            if isinstance(v, dict):
                vd = cast(dict[str, Any], v)
                updated_at = vd.get("updated_at")
                if (
                    isinstance(updated_at, int)
                    and not isinstance(updated_at, bool)
                    and ts - updated_at < _STREAK_TTL_SECONDS
                ):
                    cur[k] = dict(vd)
        if failures >= FAILURE_LOOP_THRESHOLD:
            cur[actor.thread_id] = {
                "thread_id": actor.thread_id,
                "provider": actor.provider,
                "workspace_id": ws_id,
                "workspace_name": ws_name,
                "consecutive_failures": failures,
                "signature": sig[:120],
                "updated_at": ts,
            }
        else:
            cur.pop(actor.thread_id, None)
        ordered = sorted(
            cur.items(),
            key=lambda kv: int(kv[1].get("updated_at", 0)),
            reverse=True,
        )[:_MAX_TRACKED_STREAKS]
        _fast_write_json(idx, dict(ordered))
    except OSError, HarnessError:
        pass


def record_tool_event(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    tool_name: str,
    target: str,
    failed: bool,
    now: int | None = None,
) -> str:
    """Update per-thread watchdog state (<2ms) and return a 2-line advisory nudge if triggered."""
    if not tool_name:
        return ""
    ws = workspace.resolve()
    ws_id = radar.workspace_id(ws)
    ts = int(time.time()) if now is None else now
    clean_target = " ".join(target.split()).strip()[:120]
    sig = f"{tool_name}:{clean_target}"
    slot = _thread_slot(config, actor.thread_id)
    nudge = ""
    nudge_kind = ""
    nudge_count = 0

    try:
        files.ensure_private_dir(slot.parent, base=config.state)
    except OSError, HarnessError:
        return ""

    cur = _fast_read_json(slot)
    prev_fail_sig = str(cur.get("last_fail_sig", ""))
    raw_fail_cnt = cur.get("consecutive_failures")
    prev_fail_cnt = (
        raw_fail_cnt
        if isinstance(raw_fail_cnt, int) and not isinstance(raw_fail_cnt, bool)
        else 0
    )
    prev_edit_target = str(cur.get("last_edit_target", ""))
    raw_edit_cnt = cur.get("edit_streak")
    prev_edit_cnt = (
        raw_edit_cnt
        if isinstance(raw_edit_cnt, int) and not isinstance(raw_edit_cnt, bool)
        else 0
    )
    raw_edit_started = cur.get("edit_streak_started_at")
    prev_edit_started = (
        raw_edit_started
        if isinstance(raw_edit_started, int) and not isinstance(raw_edit_started, bool)
        else ts
    )

    fail_streak = 0
    edit_streak = 0
    edit_started = ts

    if failed:
        fail_streak = prev_fail_cnt + 1 if sig == prev_fail_sig else 1
        cur["last_fail_sig"] = sig
        cur["consecutive_failures"] = fail_streak
        cur["updated_at"] = ts
    else:
        cur["last_fail_sig"] = ""
        cur["consecutive_failures"] = 0
        if tool_name in _EDIT_TOOLS and clean_target:
            if clean_target == prev_edit_target:
                edit_streak = prev_edit_cnt + 1
                edit_started = prev_edit_started
            else:
                edit_streak = 1
                edit_started = ts
            cur["last_edit_target"] = clean_target
            cur["edit_streak"] = edit_streak
            cur["edit_streak_started_at"] = edit_started
        cur["updated_at"] = ts

    try:
        _fast_write_json(slot, cur)
    except OSError:
        return ""

    if failed:
        if fail_streak >= FAILURE_LOOP_THRESHOLD:
            _update_streak_index(
                config, ws_id, ws.name, actor, failures=fail_streak, sig=sig, ts=ts
            )
            if fail_streak % FAILURE_LOOP_THRESHOLD == 0:
                label = f"{tool_name} ({clean_target})" if clean_target else tool_name
                nudge = (
                    f"Watchdog loop notice (advisory): {fail_streak} consecutive identical failures on {label}.\n"
                    "Stop and re-check assumptions (centaur), or run `harness consult --mode second-opinion` to ask a different provider via `delegate_task`."
                )
                nudge_kind = "watchdog_loop_nudge"
                nudge_count = fail_streak
    else:
        # Clear any prior failure streak from the shared index.
        if prev_fail_cnt >= FAILURE_LOOP_THRESHOLD and _streaks_index(config).is_file():
            _update_streak_index(
                config, ws_id, ws.name, actor, failures=0, sig="", ts=ts
            )
        if (
            edit_streak >= EDIT_CHURN_THRESHOLD
            and edit_streak % EDIT_CHURN_THRESHOLD == 0
        ):
            last_pass = receipts.latest_passing_ts(config, ws, actor.thread_id)
            if last_pass < edit_started:
                nudge = (
                    f"Watchdog edit-churn notice (advisory): {edit_streak} repeated edits to {clean_target} without a passing verify.\n"
                    f"Run `harness verify {clean_target}` or `harness consult --mode second-opinion {clean_target}` for a different-provider check."
                )
                nudge_kind = "watchdog_churn_nudge"
                nudge_count = edit_streak
            else:
                cur["edit_streak"] = 1
                cur["edit_streak_started_at"] = ts
                try:
                    _fast_write_json(slot, cur)
                except OSError:
                    pass

    if nudge and nudge_kind:
        telemetry.record(
            config,
            ws,
            actor,
            nudge_kind,
            ok=False,
            rule="watchdog.retry_loop"
            if nudge_kind == "watchdog_loop_nudge"
            else "watchdog.edit_churn",
            path=clean_target,
            count=nudge_count,
            meta={"tool": tool_name},
            now=ts,
        )
    return nudge


def clear_thread(config: paths.HarnessPaths, thread_id: str) -> None:
    """Clean up per-thread watchdog state on SessionEnd."""
    slot = _thread_slot(config, thread_id)
    try:
        if slot.is_file():
            slot.unlink()
    except OSError:
        pass
    idx = _streaks_index(config)
    if idx.is_file():
        try:

            def _drop(raw: files.JSON) -> files.JSON:
                if not isinstance(raw, dict):
                    return {}
                d = dict(raw)
                d.pop(thread_id, None)
                return cast(files.JSON, d)

            files.update_state(idx, _drop, timeout_s=0.5)
        except OSError, HarnessError:
            pass


def active_stuck_threads(
    config: paths.HarnessPaths,
    workspace: Path | None = None,
    *,
    now: int | None = None,
) -> list[dict[str, Any]]:
    """Fast O(1) read of threads with >=3 consecutive tool failures."""
    ts = int(time.time()) if now is None else now
    raw = files.read_state(_streaks_index(config))
    if not isinstance(raw, dict):
        return []
    ws_id = radar.workspace_id(workspace.resolve()) if workspace is not None else None
    out: list[dict[str, Any]] = []
    for entry in raw.values():
        if not isinstance(entry, dict):
            continue
        updated = entry.get("updated_at")
        if not isinstance(updated, int) or ts - updated >= _STREAK_TTL_SECONDS:
            continue
        if ws_id is not None and str(entry.get("workspace_id", "")) != ws_id:
            continue
        raw_fails = entry.get("consecutive_failures")
        fails = (
            raw_fails
            if isinstance(raw_fails, int) and not isinstance(raw_fails, bool)
            else 0
        )
        if fails >= FAILURE_LOOP_THRESHOLD:
            out.append(
                {
                    "thread_id": str(entry.get("thread_id", "")),
                    "provider": str(entry.get("provider", "")),
                    "workspace_name": str(entry.get("workspace_name", "")),
                    "consecutive_failures": fails,
                    "signature": str(entry.get("signature", "")),
                    "age_min": max(0, (ts - updated) // 60),
                }
            )
    return sorted(out, key=lambda r: r["consecutive_failures"], reverse=True)


def is_branch_cherry_picked(repo: Path, branch: str, base_ref: str) -> bool:
    """Compatibility query using the same merge-aware comparison as inventory."""
    from harness_core import parity

    base, tip = (
        parity.read(
            repo,
            "rev-parse",
            "--end-of-options",
            base_ref + "^{commit}",
            branch + "^{commit}",
        )
        .decode()
        .splitlines()[-2:]
    )
    return tip in parity.patch_matches(repo, base, {tip})


def stale_worktrees(workspace: Path) -> list[dict[str, Any]]:
    """Compatibility projection of the shared offline inventory."""
    from harness_core import parity

    return parity.stale(parity.leftovers_snapshot(paths.resolve(), workspace))


def workspace_bloat(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    unclaimed_dirty: int | None = None,
    scratch_count: int | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Summarize workspace & session bloat for `harness brief` and `harness stats`."""
    ws = workspace.resolve()
    from harness_core import parity

    stale_wt = parity.stale(parity.leftovers_snapshot(config, ws, now=now))
    stuck = active_stuck_threads(config, ws, now=now)
    if scratch_count is None:
        scratch_count = len(
            radar.cached_scratch_warnings(config, now=float(now) if now else None)
        )
    return {
        "stale_worktrees": stale_wt,
        "stale_worktree_count": len(stale_wt),
        "stuck_threads": stuck,
        "stuck_thread_count": len(stuck),
        "scratch_warnings": scratch_count,
        "unclaimed_dirty": unclaimed_dirty if unclaimed_dirty is not None else 0,
    }
