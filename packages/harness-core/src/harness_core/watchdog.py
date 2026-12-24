"""Lightweight (<20ms, zero-blocking) loop, edit-churn, and workspace-bloat watchdog.

Runs in PostToolUse / SessionStart / SessionEnd hooks without ever blocking a tool call:
- Detects >=3 consecutive identical failing tool calls and emits a 2-line advisory nudge.
- Detects >=6 repeated edits to the same file without a passing `harness verify` receipt.
- Detects workspace/session bloat (stale merged/prunable worktrees, active failure streaks).
- Bounded state per thread, with transient streaks cleared on SessionEnd.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final, cast

from harness_core import files, paths, radar
from harness_core.errors import HarnessError, render
from harness_core.handoff_interval import (
    HandoffPolicy,
    locked_slot,
    observe,
    read_slot,
    stripe,
)
from harness_core.handoff_interval import validate_handoff as validate_handoff

FAILURE_LOOP_THRESHOLD: Final = 3
EDIT_CHURN_THRESHOLD: Final = 6
_STREAK_TTL_SECONDS: Final = 4 * 3600
_MAX_TRACKED_STREAKS: Final = 32
_EDIT_TOOLS: Final[frozenset[str]] = frozenset(
    {"Edit", "Write", "MultiEdit", "apply_patch", "write_file", "edit_file"}
)


def thread_slot(config: paths.HarnessPaths, thread_id: str) -> Path:
    key = hashlib.sha256(thread_id.encode("utf-8")).hexdigest()
    return config.state / "radar" / "watchdog" / (key + ".json")


# Preserve private slot helpers used by older integrations.
_thread_slot = thread_slot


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


def write_slot(path: Path, data: dict[str, Any]) -> None:
    """Sub-millisecond atomic rename write without fsync (for ephemeral in-session watchdog counters)."""
    payload = json.dumps(data, separators=(",", ":")).encode()
    files.atomic_write(path, payload, durable=False)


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
        write_slot(idx, dict(ordered))
    except OSError, HarnessError:
        pass


def handoff_policy(workspace: Path) -> HandoffPolicy:
    from harness_core.workspace_policy import load_section

    return validate_handoff(load_section(workspace, "handoff"))


def _warning(exc: BaseException) -> None:
    print("warning handoff " + render(exc), file=sys.stderr)


def _track(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    kind: str,
    count: int,
    ts: int,
) -> None:
    from harness_core import telemetry

    try:
        telemetry.record(
            config, workspace, actor, kind, count=count, now=ts, strict=True
        )
    except (OSError, HarnessError, sqlite3.Error) as exc:
        _warning(exc)


def record_packet(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    packet: dict[str, Any],
) -> None:
    status: dict[str, Any] = packet["context"]["observations"] or {}
    _track(
        config,
        workspace,
        actor,
        "handoff_packet_written",
        int(status.get("observed_events", 0)),
        int(time.time()),
    )


def record_observation(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    kind: str,
    boundary: str = "",
    now: int | None = None,
) -> str:
    """Observe an outer CLI attempt, a confirmed commit, a compaction or session start."""
    if actor.provider == "shell":
        return ""
    ts = int(time.time()) if now is None else now
    try:
        if kind == "start":
            # A resumed native session usually has no pending echo. Its brief
            # reads current counters without needing a second slot write.
            previous = read_slot(thread_slot(config, actor.thread_id))
            if isinstance(previous.get("handoff"), dict) and not previous[
                "handoff"
            ].get("echo"):
                return ""
        else:
            with radar.open_db(config, workspace) as conn:
                if not radar.effective_settings(conn)["enabled"]:
                    return ""
        policy = handoff_policy(workspace) if boundary else None
        with locked_slot(config, actor, ts) as (slot, cur):
            line = observe(
                cur,
                kind=kind,
                ts=ts,
                workspace_id=radar.workspace_id(workspace),
                boundary=boundary,
                policy=policy,
            )
            write_slot(slot, cur)
        if boundary and line:
            _track(
                config,
                workspace,
                actor,
                "handoff_advice",
                cur["handoff"]["observed_events"],
                ts,
            )
        return line
    except (OSError, HarnessError, sqlite3.Error, ValueError) as exc:
        # Radar reports damaged workspace policy once at SessionStart.
        # A commit observation must stay advisory without repeating that warning.
        if not (
            kind == "commit"
            and isinstance(exc, HarnessError)
            and exc.code.startswith("workspace_policy_")
        ):
            _warning(exc)
        return ""


def command_result(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    name: str,
    report: Mapping[str, Any],
) -> None:
    passed = report.get("ok") is True and (
        name != "land"
        or report.get("applied") is True
        or report.get("verdict") == "FAST_FORWARDED"
    )
    line = record_observation(
        config, workspace, actor, kind="command", boundary=name if passed else ""
    )
    if line:
        print(line, file=sys.stderr)
    try:
        radar.remember_message_target(config, workspace, actor)
    except (OSError, sqlite3.Error, HarnessError) as exc:
        _warning(exc)


def prune_slots(config: paths.HarnessPaths, *, now: int, apply: bool) -> int:
    """Only explicit GC visits other threads. Recheck age under the writer's lock."""
    root = config.state / "radar/watchdog"
    if not root.is_dir():
        return 0
    if root.is_symlink() or root.parent.is_symlink():
        raise HarnessError("handoff_slot_invalid")
    from harness_core import telemetry

    cutoff = now - telemetry.RETENTION_DAYS * 86400
    total = 0
    for path in root.iterdir():
        if not re.fullmatch(r"[a-f0-9]{64}\.json", path.name):
            continue
        try:
            if (
                not path.is_file(follow_symlinks=False)
                or path.lstat().st_mtime >= cutoff
            ):
                continue
            if apply:
                with files.exclusive_lock(stripe(path), timeout_s=0.25):
                    if (
                        not path.is_file(follow_symlinks=False)
                        or path.lstat().st_mtime >= cutoff
                    ):
                        continue
                    # harness: allow-private-unlink Expired private radar/watchdog slot rechecked under its stripe lock.
                    path.unlink()
            total += 1
        except FileNotFoundError:
            continue  # Concurrent SessionEnd already reclaimed this file.
    return total


def record_tool_event(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    tool_name: str,
    target: str,
    failed: bool,
    now: int | None = None,
    shadow: str = "",
) -> str:
    """Update per-thread watchdog state (<2ms) and return a 2-line advisory nudge if triggered."""
    if not tool_name:
        return ""
    ws = workspace.resolve()
    ws_id = radar.workspace_id(ws)
    ts = int(time.time()) if now is None else now
    clean_target = " ".join(target.split()).strip()[:120]
    try:
        with locked_slot(config, actor, ts) as (slot, cur):
            if shadow:
                raw_counts = cur.setdefault("identity_shadow", {})
                counts = cast(dict[str, int], raw_counts)
                if (
                    not isinstance(raw_counts, dict)
                    or type(counts.get(shadow, 0)) is not int
                ):
                    _warning(HarnessError("radar_shadow_invalid"))
                else:
                    counts[shadow] = counts.get(shadow, 0) + 1
            echo = (
                observe(cur, kind="edit", ts=ts, workspace_id=ws_id)
                if tool_name in _EDIT_TOOLS and actor.provider != "shell"
                else ""
            )
            nudge = _streak(
                config, ws, actor, cur, tool_name, clean_target, ws_id, ts, failed
            )
            write_slot(slot, cur)
        return "\n".join(filter(None, (nudge, echo)))
    except (OSError, HarnessError, ValueError) as exc:
        _warning(exc)
        return ""


def _streak(
    config: paths.HarnessPaths,
    ws: Path,
    actor: radar.Actor,
    cur: dict[str, Any],
    tool_name: str,
    clean_target: str,
    ws_id: str,
    ts: int,
    failed: bool,
) -> str:
    sig = f"{tool_name}:{clean_target}"
    nudge = ""
    nudge_kind = ""
    nudge_count = 0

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
            from harness_core import receipts

            last_pass = receipts.latest_passing_ts(config, ws, actor)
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

    if nudge and nudge_kind:
        from harness_core import telemetry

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


def clear_actor(config: paths.HarnessPaths, actor: radar.Actor) -> None:
    """Fold observations before clearing streaks. A native close cannot clear its host."""
    ids = radar.actor_ids(actor)
    if actor.steerable and any(
        thread_slot(config, tid).exists() for tid in ids - {actor.thread_id}
    ):
        try:
            with locked_slot(config, actor, int(time.time())) as (target, data):
                if "handoff" in data:
                    write_slot(target, {"handoff": data["handoff"]})
        except (OSError, HarnessError) as exc:
            _warning(exc)
    for tid in ids:
        clear_thread(config, tid)


def clear_thread(config: paths.HarnessPaths, thread_id: str) -> None:
    """Keep counters and one-hop redirects across reconnects until normal slot GC."""
    slot = thread_slot(config, thread_id)
    try:
        if slot.exists():
            with files.exclusive_lock(stripe(slot), timeout_s=0.25):
                current = read_slot(slot)
                keep = {
                    k: current[k] for k in ("handoff", "handoff_thread") if k in current
                }
                if not keep:
                    # harness: allow-private-unlink Empty private radar/watchdog slot under the same stripe lock.
                    slot.unlink(missing_ok=True)
                elif keep != current:
                    write_slot(slot, keep)
    except (OSError, HarnessError) as exc:
        _warning(exc)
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
        except (OSError, HarnessError) as exc:
            _warning(exc)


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
