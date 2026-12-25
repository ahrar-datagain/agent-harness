"""Lightweight local telemetry & scoreboard for Agent Harness autonomy loops.

Records O(1) indexed SQLite events with bounded retention (30 days / 50k rows) so
engineering decisions are driven by measured outcomes:
- PostToolUse AST whisper hit & self-heal rates.
- verify-changed first-pass rate and median latency.
- land-check pass rate, top blockers, and cold review packet usage.
- Lightweight task throughput, cycle time, and review/reopen rounds.
"""

from __future__ import annotations

import json
import os
import sqlite3
import statistics
import time
from collections.abc import Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Final, cast

from harness_core import files, paths, radar
from harness_core.errors import HarnessError

RETENTION_DAYS: Final = 30
MAX_ROWS: Final = 50_000
_PRUNE_STRIDE: Final = 250
TOOK: Final = "took"
"""How long something took (`usual`). There are few of them, and what a hook counts at every step would push them out within
days. So they have a limit of their own, and neither kind takes room from the other."""
MAX_TOOK: Final = 5_000

_DDL: Final = """
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts INTEGER NOT NULL,
  workspace_id TEXT NOT NULL,
  workspace_name TEXT NOT NULL,
  thread_id TEXT NOT NULL,
  provider TEXT NOT NULL,
  kind TEXT NOT NULL,
  ok INTEGER NOT NULL DEFAULT 1,
  duration_ms REAL NOT NULL DEFAULT 0,
  rule TEXT NOT NULL DEFAULT '',
  path TEXT NOT NULL DEFAULT '',
  count INTEGER NOT NULL DEFAULT 0,
  meta TEXT NOT NULL DEFAULT '{}'
) STRICT;
CREATE INDEX IF NOT EXISTS events_ws_ts ON events(workspace_id, ts);
CREATE INDEX IF NOT EXISTS events_kind_ts ON events(kind, ts);
CREATE INDEX IF NOT EXISTS events_whisper_heal ON events(kind, workspace_id, thread_id, path, ts);
"""


def db_path(config: paths.HarnessPaths) -> Path:
    return config.state / "telemetry.sqlite3"


@contextmanager
def open_db(
    config: paths.HarnessPaths, *, write: bool = False, timeout: float = 2.0
) -> Any:
    path = db_path(config)
    if not write and not path.is_file():
        yield None
        return
    if write:
        files.ensure_private_dir(path.parent, base=config.state)
    conn = files.open_sqlite(path, write=write, timeout=timeout, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        if write:
            conn.execute("PRAGMA synchronous=OFF")
            ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if ver < 1:
                files.share_sqlite(conn)
                conn.executescript(_DDL)
                conn.execute("PRAGMA user_version=1")
                try:
                    os.chmod(path, 0o600)
                except OSError:
                    pass
            conn.execute("BEGIN IMMEDIATE")
        yield conn
        if write:
            conn.execute("COMMIT")
    except BaseException:
        if write:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise
    finally:
        conn.close()


def _only(conn: sqlite3.Connection, those: str, there: int, most: int) -> int:
    """Take the oldest of `those` away until there are only so many."""
    if there <= most:
        return 0
    ask = f"DELETE FROM events WHERE id IN (SELECT id FROM events WHERE kind {those} ? ORDER BY id ASC LIMIT ?)"
    return conn.execute(ask, (TOOK, there - most)).rowcount


def _prune_conn(conn: sqlite3.Connection, *, now: int) -> int:
    cutoff = now - RETENTION_DAYS * 86_400
    removed = conn.execute("DELETE FROM events WHERE ts < ?", (cutoff,)).rowcount
    ask = "SELECT COUNT(*), COUNT(*) FILTER (WHERE kind = ?) FROM events"
    total, took = conn.execute(ask, (TOOK,)).fetchone()
    removed += _only(conn, "!=", total - took, MAX_ROWS)
    return removed + _only(conn, "=", took, MAX_TOOK)


def prune(config: paths.HarnessPaths, *, now: int | None = None) -> int:
    if not db_path(config).is_file():
        return 0
    ts = int(time.time()) if now is None else now
    try:
        with open_db(config, write=True) as conn:
            assert conn is not None
            return _prune_conn(conn, now=ts)
    except OSError, sqlite3.Error:
        return 0


def record_many(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    events: Sequence[dict[str, Any]],
    *,
    now: int | None = None,
    strict: bool = False,
) -> None:
    """Persist a batch of telemetry events in a single O(1) SQLite transaction."""
    if not events:
        return
    ws = workspace.resolve()
    ws_id = radar.workspace_id(ws)
    ws_name = ws.name
    ts = int(time.time()) if now is None else now
    rows = [
        (
            int(ev.get("ts", ts)),
            ws_id,
            ws_name,
            actor.thread_id,
            actor.provider,
            str(ev["kind"]),
            1 if ev.get("ok", True) else 0,
            float(ev.get("duration_ms", 0.0)),
            str(ev.get("rule", "")),
            str(ev.get("path", "")),
            int(ev.get("count", 0)),
            json.dumps(ev.get("meta") or {}, separators=(",", ":")),
        )
        for ev in events
    ]
    try:
        timeout = 0.05 if rows[0][5] in ("hook_text", "hook_busy") else 2.0
        with open_db(config, write=True, timeout=timeout) as conn:
            assert conn is not None
            conn.executemany(
                """INSERT INTO events(
                     ts, workspace_id, workspace_name, thread_id, provider,
                     kind, ok, duration_ms, rule, path, count, meta
                   ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                rows,
            )
            if strict and len(rows) == 1 and rows[0][5] == "handoff_advice":
                # The hook must not scan history. Normal command telemetry and GC prune it.
                return
            max_row = conn.execute("SELECT MAX(id) FROM events").fetchone()
            max_id = int(max_row[0]) if (max_row and max_row[0] is not None) else 0
            if max_id > 0 and (max_id % _PRUNE_STRIDE) < len(rows):
                _prune_conn(conn, now=ts)
    except HarnessError, OSError, sqlite3.Error:
        if strict:
            raise
        # Telemetry is strictly best-effort and must never interrupt agent work.
        return


def record(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    kind: str,
    *,
    ok: bool = True,
    duration_ms: float = 0.0,
    rule: str = "",
    path: str = "",
    count: int = 0,
    meta: dict[str, Any] | None = None,
    now: int | None = None,
    strict: bool = False,
) -> None:
    record_many(
        config,
        workspace,
        actor,
        [
            {
                "kind": kind,
                "ok": ok,
                "duration_ms": duration_ms,
                "rule": rule,
                "path": path,
                "count": count,
                "meta": meta or {},
            }
        ],
        now=now,
        strict=strict,
    )


def _pct(num: int, den: int) -> float | None:
    if den <= 0:
        return None
    return round((num / den) * 100.0, 1)


def _percentile(values: Sequence[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 1)
    k = (len(ordered) - 1) * (pct / 100.0)
    lo = int(k)
    hi = min(len(ordered) - 1, lo + 1)
    frac = k - lo
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * frac, 1)


def _parse_meta(raw: object) -> dict[str, Any]:
    try:
        parsed = json.loads(str(raw))
        return cast(dict[str, Any], parsed) if isinstance(parsed, dict) else {}
    except ValueError:
        return {}


def summarize(
    config: paths.HarnessPaths,
    *,
    workspace: Path | None = None,
    days: int = 14,
    now: int | None = None,
) -> dict[str, Any]:
    """Aggregate scoreboard metrics over the last `days` using set-based SQL."""
    from harness_core import receipts as receipts_mod
    from harness_core import watchdog as watchdog_mod

    ts = int(time.time()) if now is None else now
    window_days = max(1, min(365, days))
    cutoff = ts - window_days * 86_400
    ws_resolved = workspace.resolve() if workspace is not None else None
    ws_id = radar.workspace_id(ws_resolved) if ws_resolved is not None else None
    ws_label = ws_resolved.name if ws_resolved is not None else "all workspaces"

    base_where = "ts >= ?" + (" AND workspace_id = ?" if ws_id else "")
    base_params: tuple[Any, ...] = (cutoff, ws_id) if ws_id else (cutoff,)

    flaky_info: dict[str, Any] = (
        receipts_mod.flaky_summary(config, ws_resolved, days=window_days, now=ts)
        if ws_resolved is not None
        else {"flaky_steps": [], "repeated_failures": []}
    )
    stuck_live = watchdog_mod.active_stuck_threads(config, ws_resolved, now=ts)
    bloat_info = (
        watchdog_mod.workspace_bloat(config, ws_resolved, now=ts)
        if ws_resolved is not None
        else None
    )

    empty: dict[str, Any] = {
        "scope": ws_label,
        "days": window_days,
        "total_events": 0,
        "hook_text": [],
        "verify_changed": {
            "runs": 0,
            "passed": 0,
            "pass_rate_pct": None,
            "median_ms": None,
            "p50_ms": None,
            "p95_ms": None,
            "cache_hits": 0,
            "cache_hit_rate_pct": None,
            "flaky_steps": flaky_info["flaky_steps"],
            "repeated_failures": flaky_info["repeated_failures"],
            "flaky_retries": {"attempts": 0, "recovered": 0, "still_failing": 0},
        },
        "land_check": {
            "runs": 0,
            "passed": 0,
            "pass_rate_pct": None,
            "collision_blocks": 0,
            "leak_blocks": 0,
            "sensor_blocks": 0,
            "review_packets": 0,
            "receipt_hits": 0,
        },
        "land": {
            "runs": 0,
            "passed": 0,
            "applied": 0,
            "pass_rate_pct": None,
            "receipt_hits": 0,
        },
        "whispers": {
            "edits_scanned": 0,
            "edits_with_hits": 0,
            "total_hits": 0,
            "hit_targets": 0,
            "self_healed": 0,
            "self_heal_rate_pct": None,
            "top_rules": [],
            "per_rule": [],
        },
        "handoff": {
            "advice_fired": 0,
            "packets_written": 0,
            "last_observed_events": None,
        },
        "watchdog": {
            "loop_nudges": 0,
            "churn_nudges": 0,
            "total_nudges": 0,
            "stuck_threads": len(stuck_live),
        },
        "work": {
            "started": 0,
            "submitted": 0,
            "landed": 0,
            "colophon_synced": 0,
            "sync_coverage_pct": None,
            "contracts_defined": 0,
            "done_blocked": 0,
            "closed_unverified": 0,
            "proof_attempts": 0,
        },
        "reviews": {
            "consults_routed": 0,
            "recorded": 0,
            "cross_provider": 0,
            "cross_provider_rate_pct": None,
        },
        "visual_proof": {
            "captures": 0,
            "captures_passed": 0,
            "capture_pass_rate_pct": None,
            "reviews": 0,
            "reviews_passed": 0,
            "cross_provider_reviews": 0,
            "auth_redirects_caught": 0,
            "console_errors_caught": 0,
        },
        "walkthroughs": {
            "captures": 0,
            "captures_passed": 0,
            "capture_pass_rate_pct": None,
            "reviews": 0,
            "reviews_passed": 0,
            "cross_provider_reviews": 0,
            "assertions_failed": 0,
        },
        "tasks": {
            "created": 0,
            "done": 0,
            "reopened": 0,
            "median_cycle_min": None,
        },
        "gc": {"runs": 0, "total_cleaned": 0},
        "bloat": bloat_info,
    }

    with open_db(config, write=False) as conn:
        if conn is None:
            return empty

        total_row = conn.execute(
            f"SELECT COUNT(*) FROM events WHERE {base_where}", base_params
        ).fetchone()
        total_events = int(total_row[0]) if total_row else 0
        if total_events == 0:
            return empty

        hook_text = [
            dict(row)
            for row in conn.execute(
                "SELECT thread_id AS session, rule AS hook, SUM(kind='hook_text') AS additions, "
                "SUM(kind='hook_busy') AS skipped_busy, SUM(count) AS characters, "
                "(SUM(count)+3)/4 AS estimated_tokens "
                f"FROM events WHERE {base_where} AND kind IN ('hook_text','hook_busy') "
                "GROUP BY thread_id, rule ORDER BY MAX(id) DESC",
                base_params,
            )
        ]

        # 1. verify-changed metrics (p50/p95 latency + receipt cache hit rate)
        v_rows = conn.execute(
            f"SELECT ok, duration_ms, meta FROM events WHERE {base_where} AND kind = 'verify_changed'",
            base_params,
        ).fetchall()
        v_runs = len(v_rows)
        v_passed = sum(1 for r in v_rows if int(r["ok"]) == 1)
        v_durations = [
            float(r["duration_ms"]) for r in v_rows if float(r["duration_ms"]) > 0
        ]
        v_p50 = _percentile(v_durations, 50.0)
        v_p95 = _percentile(v_durations, 95.0)
        v_cache_hits = sum(
            1 for r in v_rows if bool(_parse_meta(r["meta"]).get("cache_hit", False))
        )
        fl_rows = conn.execute(
            f"SELECT ok FROM events WHERE {base_where} AND kind = 'flaky_test_retry'",
            base_params,
        ).fetchall()
        fl_attempts = len(fl_rows)
        fl_recovered = sum(1 for r in fl_rows if int(r["ok"]) == 1)
        fl_still_failing = fl_attempts - fl_recovered

        # 2. land-check + land_branch metrics
        l_rows = conn.execute(
            f"SELECT ok, meta FROM events WHERE {base_where} AND kind = 'land_check'",
            base_params,
        ).fetchall()
        l_runs = len(l_rows)
        l_passed = sum(1 for r in l_rows if int(r["ok"]) == 1)
        l_col = l_leak = l_sens = l_pkt = l_rcpt = 0
        for r in l_rows:
            m = _parse_meta(r["meta"])
            if int(m.get("collisions", 0)) > 0:
                l_col += 1
            if int(m.get("leaks", 0)) > 0:
                l_leak += 1
            if int(m.get("sensors", 0)) > 0:
                l_sens += 1
            if bool(m.get("review_packet", False)):
                l_pkt += 1
            if bool(m.get("receipt_hit", False)):
                l_rcpt += 1

        lb_rows = conn.execute(
            f"SELECT ok, meta FROM events WHERE {base_where} AND kind = 'land_branch'",
            base_params,
        ).fetchall()
        lb_runs = len(lb_rows)
        lb_passed = sum(1 for r in lb_rows if int(r["ok"]) == 1)
        lb_applied = sum(
            1 for r in lb_rows if bool(_parse_meta(r["meta"]).get("applied", False))
        )
        lb_rcpt = sum(
            1 for r in lb_rows if bool(_parse_meta(r["meta"]).get("receipt_hit", False))
        )

        # 3. PostToolUse AST whispers + overall & per-rule self-heal rate (set-based SQL)
        w_clean = int(
            conn.execute(
                f"SELECT COUNT(*) FROM events WHERE {base_where} AND kind = 'whisper_clean'",
                base_params,
            ).fetchone()[0]
        )
        w_hit_row = conn.execute(
            f"SELECT COUNT(*) AS rows, COALESCE(SUM(count), 0) AS hits "
            f"FROM events WHERE {base_where} AND kind = 'whisper_hit'",
            base_params,
        ).fetchone()
        w_hit_rows = int(w_hit_row["rows"])
        w_total_hits = int(w_hit_row["hits"])
        top_rules = [
            {"rule": str(r["rule"]), "count": int(r["hits"])}
            for r in conn.execute(
                f"SELECT rule, COALESCE(SUM(count), 0) AS hits FROM events "
                f"WHERE {base_where} AND kind = 'whisper_hit' AND rule != '' "
                f"GROUP BY rule ORDER BY hits DESC, rule ASC LIMIT 6",
                base_params,
            )
        ]

        heal_row = conn.execute(
            f"""
            WITH hit_targets AS (
              SELECT workspace_id, thread_id, path, MIN(id) AS first_hit_id
              FROM events
              WHERE {base_where} AND kind = 'whisper_hit' AND path != ''
              GROUP BY workspace_id, thread_id, path
            )
            SELECT
              COUNT(*) AS hit_targets,
              SUM(CASE WHEN EXISTS (
                SELECT 1 FROM events c
                WHERE c.kind = 'whisper_clean'
                  AND c.workspace_id = h.workspace_id
                  AND c.thread_id = h.thread_id
                  AND c.path = h.path
                  AND c.id > h.first_hit_id
              ) THEN 1 ELSE 0 END) AS healed
            FROM hit_targets h
            """,
            base_params,
        ).fetchone()
        hit_targets = int(heal_row["hit_targets"] or 0)
        healed = int(heal_row["healed"] or 0)

        per_rule_rows = conn.execute(
            f"""
            WITH rule_targets AS (
              SELECT rule, workspace_id, thread_id, path,
                     MIN(id) AS first_hit_id,
                     COALESCE(SUM(count), 0) AS hits
              FROM events
              WHERE {base_where} AND kind = 'whisper_hit' AND rule != '' AND path != ''
              GROUP BY rule, workspace_id, thread_id, path
            )
            SELECT
              r.rule AS rule,
              SUM(r.hits) AS total_hits,
              COUNT(*) AS targets,
              SUM(CASE WHEN EXISTS (
                SELECT 1 FROM events c
                WHERE c.kind = 'whisper_clean'
                  AND c.workspace_id = r.workspace_id
                  AND c.thread_id = r.thread_id
                  AND c.path = r.path
                  AND c.id > r.first_hit_id
              ) THEN 1 ELSE 0 END) AS healed
            FROM rule_targets r
            GROUP BY r.rule
            ORDER BY total_hits DESC, r.rule ASC
            LIMIT 8
            """,
            base_params,
        ).fetchall()
        per_rule = [
            {
                "rule": str(r["rule"]),
                "hits": int(r["total_hits"] or 0),
                "hit_targets": int(r["targets"] or 0),
                "self_healed": int(r["healed"] or 0),
                "self_heal_rate_pct": _pct(
                    int(r["healed"] or 0), int(r["targets"] or 0)
                ),
            }
            for r in per_rule_rows
        ]

        # 4. Watchdog nudges
        wd_counts = {
            str(r["kind"]): int(r["n"])
            for r in conn.execute(
                f"SELECT kind, COUNT(*) AS n FROM events "
                f"WHERE {base_where} AND kind IN ('watchdog_loop_nudge', 'watchdog_churn_nudge','handoff_advice','handoff_packet_written') "
                f"GROUP BY kind",
                base_params,
            )
        }
        loop_nudges = wd_counts.get("watchdog_loop_nudge", 0)
        churn_nudges = wd_counts.get("watchdog_churn_nudge", 0)
        sample = conn.execute(
            f"SELECT count FROM events WHERE {base_where} AND kind IN ('handoff_advice','handoff_packet_written') ORDER BY ts DESC,id DESC LIMIT 1",
            base_params,
        ).fetchone()

        # 5. Unified work & Colophon sync coverage + V3.3 contract & proof telemetry
        work_rows = conn.execute(
            f"SELECT kind, meta FROM events "
            f"WHERE {base_where} AND kind IN ("
            f"'work_started', 'work_submitted', 'work_landed', "
            f"'work_contract_updated', 'work_done_blocked', 'work_closed_unverified', 'work_proof_attempt')",
            base_params,
        ).fetchall()
        w_started = w_submitted = w_landed = w_synced = 0
        w_contracts = w_done_blocked = w_closed_unverified = w_proof_attempts = 0
        for r in work_rows:
            k = str(r["kind"])
            m = _parse_meta(r["meta"])
            if k == "work_started":
                w_started += 1
                if bool(m.get("colophon_synced", False)):
                    w_synced += 1
            elif k == "work_submitted":
                w_submitted += 1
                if bool(m.get("colophon_synced", False)):
                    w_synced += 1
            elif k == "work_landed":
                w_landed += 1
                if bool(m.get("colophon_synced", False)):
                    w_synced += 1
            elif k == "work_contract_updated":
                w_contracts += 1
            elif k == "work_done_blocked":
                w_done_blocked += 1
            elif k == "work_closed_unverified":
                w_closed_unverified += 1
            elif k == "work_proof_attempt":
                w_proof_attempts += 1
        w_total_ops = w_started + w_submitted + w_landed

        # 5b. Cross-provider consults & review receipts
        rev_rows = conn.execute(
            f"SELECT kind, meta FROM events "
            f"WHERE {base_where} AND kind IN ('consult_routed', 'review_recorded')",
            base_params,
        ).fetchall()
        r_consults = r_recorded = r_cross = 0
        for r in rev_rows:
            k = str(r["kind"])
            m = _parse_meta(r["meta"])
            if k == "consult_routed":
                r_consults += 1
            elif k == "review_recorded":
                r_recorded += 1
                if bool(m.get("cross_provider", False)):
                    r_cross += 1

        # 5c. Visual proof captures & multimodal visual reviews
        vis_rows = conn.execute(
            f"SELECT kind, ok, meta FROM events "
            f"WHERE {base_where} AND kind IN ('ui_visual_capture', 'ui_visual_review')",
            base_params,
        ).fetchall()
        vis_cap = vis_cap_ok = vis_rev = vis_rev_ok = vis_rev_cross = 0
        vis_auth_redirects = vis_console_errs = 0
        for r in vis_rows:
            k = str(r["kind"])
            ok_flag = bool(r["ok"])
            m = _parse_meta(r["meta"])
            if k == "ui_visual_capture":
                vis_cap += 1
                if ok_flag:
                    vis_cap_ok += 1
                vis_auth_redirects += int(m.get("auth_redirects", 0) or 0)
                vis_console_errs += int(m.get("console_errors", 0) or 0)
            elif k == "ui_visual_review":
                vis_rev += 1
                if ok_flag:
                    vis_rev_ok += 1
                if bool(m.get("cross_provider", False)):
                    vis_rev_cross += 1

        # 5d. Live walkthrough captures & independent evaluator reviews
        wt_rows = conn.execute(
            f"SELECT kind, ok, meta FROM events "
            f"WHERE {base_where} AND kind IN ('ui_walkthrough_capture', 'ui_walkthrough_review')",
            base_params,
        ).fetchall()
        wt_cap = wt_cap_ok = wt_rev = wt_rev_ok = wt_rev_cross = wt_assert_fail = 0
        for r in wt_rows:
            k = str(r["kind"])
            ok_flag = bool(r["ok"])
            m = _parse_meta(r["meta"])
            if k == "ui_walkthrough_capture":
                wt_cap += 1
                if ok_flag:
                    wt_cap_ok += 1
                wt_assert_fail += int(m.get("failed_assertions", 0) or 0)
            elif k == "ui_walkthrough_review":
                wt_rev += 1
                if ok_flag:
                    wt_rev_ok += 1
                if bool(m.get("cross_provider", False)):
                    wt_rev_cross += 1

        # 6. Task throughput & rework rounds
        t_counts = {
            str(r["kind"]): int(r["n"])
            for r in conn.execute(
                f"SELECT kind, COUNT(*) AS n FROM events "
                f"WHERE {base_where} AND kind IN ('task_created', 'task_done', 'task_reopened') "
                f"GROUP BY kind",
                base_params,
            )
        }
        cycle_mins = [
            float(r["duration_ms"]) / 60_000.0
            for r in conn.execute(
                f"SELECT duration_ms FROM events "
                f"WHERE {base_where} AND kind = 'task_done' AND duration_ms > 0",
                base_params,
            )
        ]
        median_cycle = round(statistics.median(cycle_mins), 1) if cycle_mins else None

        # 7. GC runs
        gc_row = conn.execute(
            f"SELECT COUNT(*) AS runs, COALESCE(SUM(count), 0) AS cleaned "
            f"FROM events WHERE {base_where} AND kind = 'gc_run'",
            base_params,
        ).fetchone()

    return {
        "scope": ws_label,
        "days": window_days,
        "total_events": total_events,
        "hook_text": hook_text,
        "verify_changed": {
            "runs": v_runs,
            "passed": v_passed,
            "pass_rate_pct": _pct(v_passed, v_runs),
            "median_ms": v_p50,
            "p50_ms": v_p50,
            "p95_ms": v_p95,
            "cache_hits": v_cache_hits,
            "cache_hit_rate_pct": _pct(v_cache_hits, v_runs),
            "flaky_steps": flaky_info["flaky_steps"],
            "repeated_failures": flaky_info["repeated_failures"],
            "flaky_retries": {
                "attempts": fl_attempts,
                "recovered": fl_recovered,
                "still_failing": fl_still_failing,
            },
        },
        "land_check": {
            "runs": l_runs,
            "passed": l_passed,
            "pass_rate_pct": _pct(l_passed, l_runs),
            "collision_blocks": l_col,
            "leak_blocks": l_leak,
            "sensor_blocks": l_sens,
            "review_packets": l_pkt,
            "receipt_hits": l_rcpt,
        },
        "land": {
            "runs": lb_runs,
            "passed": lb_passed,
            "applied": lb_applied,
            "pass_rate_pct": _pct(lb_passed, lb_runs),
            "receipt_hits": lb_rcpt,
        },
        "whispers": {
            "edits_scanned": w_clean + w_hit_rows,
            "edits_with_hits": w_hit_rows,
            "total_hits": w_total_hits,
            "hit_targets": hit_targets,
            "self_healed": healed,
            "self_heal_rate_pct": _pct(healed, hit_targets),
            "top_rules": top_rules,
            "per_rule": per_rule,
        },
        "handoff": {
            "advice_fired": wd_counts.get("handoff_advice", 0),
            "packets_written": wd_counts.get("handoff_packet_written", 0),
            "last_observed_events": sample[0] if sample else None,
        },
        "watchdog": {
            "loop_nudges": loop_nudges,
            "churn_nudges": churn_nudges,
            "total_nudges": loop_nudges + churn_nudges,
            "stuck_threads": len(stuck_live),
        },
        "work": {
            "started": w_started,
            "submitted": w_submitted,
            "landed": w_landed,
            "colophon_synced": w_synced,
            "sync_coverage_pct": _pct(w_synced, w_total_ops),
            "contracts_defined": w_contracts,
            "done_blocked": w_done_blocked,
            "closed_unverified": w_closed_unverified,
            "proof_attempts": w_proof_attempts,
        },
        "reviews": {
            "consults_routed": r_consults,
            "recorded": r_recorded,
            "cross_provider": r_cross,
            "cross_provider_rate_pct": _pct(r_cross, r_recorded),
        },
        "visual_proof": {
            "captures": vis_cap,
            "captures_passed": vis_cap_ok,
            "capture_pass_rate_pct": _pct(vis_cap_ok, vis_cap),
            "reviews": vis_rev,
            "reviews_passed": vis_rev_ok,
            "cross_provider_reviews": vis_rev_cross,
            "auth_redirects_caught": vis_auth_redirects,
            "console_errors_caught": vis_console_errs,
        },
        "walkthroughs": {
            "captures": wt_cap,
            "captures_passed": wt_cap_ok,
            "capture_pass_rate_pct": _pct(wt_cap_ok, wt_cap),
            "reviews": wt_rev,
            "reviews_passed": wt_rev_ok,
            "cross_provider_reviews": wt_rev_cross,
            "assertions_failed": wt_assert_fail,
        },
        "tasks": {
            "created": t_counts.get("task_created", 0),
            "done": t_counts.get("task_done", 0),
            "reopened": t_counts.get("task_reopened", 0),
            "median_cycle_min": median_cycle,
        },
        "gc": {
            "runs": int(gc_row["runs"]),
            "total_cleaned": int(gc_row["cleaned"]),
        },
        "bloat": bloat_info,
    }


def format_stats_text(summary: dict[str, Any]) -> str:
    lines: list[str] = [
        f"Harness Scoreboard ({summary['scope']}, last {summary['days']}d — {summary['total_events']} events):"
    ]
    hooks = summary.get("hook_text", [])
    if hooks:
        latest = hooks[0]["session"]
        lines.append(f"  Hook text for {latest[:12]} (latest, --json for all sessions)")
        for item in hooks:
            if item["session"] == latest:
                busy = item.get("skipped_busy", 0)
                lines.append(
                    f"    {item['hook']}  {item['additions']} additions, "
                    f"{item['characters']} characters, ~{item['estimated_tokens']} tokens"
                    + (f", {busy} skipped: busy" if busy else "")
                )
    v = cast(dict[str, Any], summary["verify_changed"])
    if v["runs"]:
        lat = ""
        if v.get("p50_ms") is not None:
            p95 = f"/p95 {v['p95_ms']}ms" if v.get("p95_ms") is not None else ""
            lat = f", p50 {v['p50_ms']}ms{p95}"
        cache_s = ""
        if v.get("cache_hits"):
            cache_s = f", receipt-cache {v['cache_hits']}/{v['runs']} ({v['cache_hit_rate_pct']}%)"
        lines.append(
            f"  verify-changed: {v['passed']}/{v['runs']} passed ({v['pass_rate_pct']}%{lat}{cache_s})"
        )
        flaky = cast(list[dict[str, Any]], v.get("flaky_steps", []))
        if flaky:
            fl_s = ", ".join(
                f"{f['repo']}:{f['step']}({f['fails']}F/{f['passes']}P)"
                for f in flaky[:3]
            )
            lines.append(f"    flaky steps:  {fl_s}")
        fr = cast(dict[str, Any], v.get("flaky_retries", {}))
        if fr.get("attempts"):
            lines.append(
                f"    flaky retry:  {fr['recovered']}/{fr['attempts']} recovered on 1x quarantine retry"
            )
    else:
        lines.append("  verify-changed: no runs yet")

    lc = cast(dict[str, Any], summary["land_check"])
    if lc["runs"]:
        rcpt = f", receipt-hits={lc['receipt_hits']}" if lc.get("receipt_hits") else ""
        lines.append(
            f"  land-check:     {lc['passed']}/{lc['runs']} passed ({lc['pass_rate_pct']}%) "
            f"[blocks: collisions={lc['collision_blocks']}, leaks={lc['leak_blocks']}, "
            f"sensors={lc['sensor_blocks']}; review-packets={lc['review_packets']}{rcpt}]"
        )
    else:
        lines.append("  land-check:     no runs yet")

    lb = cast(dict[str, Any], summary.get("land", {}))
    if lb.get("runs"):
        lines.append(
            f"  land:           {lb['passed']}/{lb['runs']} passed ({lb['pass_rate_pct']}%, "
            f"applied={lb['applied']}, receipt-hits={lb.get('receipt_hits', 0)})"
        )

    w = cast(dict[str, Any], summary["whispers"])
    if w["edits_scanned"]:
        heal = (
            f", self-healed {w['self_healed']}/{w.get('hit_targets', 0)} ({w['self_heal_rate_pct']}%)"
            if w.get("hit_targets")
            else ""
        )
        lines.append(
            f"  AST whispers:   {w['edits_scanned']} edit(s) scanned, "
            f"{w['edits_with_hits']} hit(s) ({w['total_hits']} findings{heal})"
        )
        per_rule = cast(list[dict[str, Any]], w.get("per_rule", []))
        if per_rule:
            parts = [
                f"{r['rule']}={r['hits']} (heal {r['self_healed']}/{r['hit_targets']} "
                f"{r['self_heal_rate_pct']}%)"
                for r in per_rule[:4]
            ]
            lines.append("    per-rule:     " + "; ".join(parts))
        else:
            top = cast(list[dict[str, Any]], w["top_rules"])
            if top:
                rules_str = ", ".join(f"{r['rule']}={r['count']}" for r in top[:4])
                lines.append(f"    top rules:    {rules_str}")
    else:
        lines.append("  AST whispers:   no edited source files scanned yet")

    wd = cast(dict[str, Any], summary.get("watchdog", {}))
    if wd.get("total_nudges") or wd.get("stuck_threads"):
        lines.append(
            f"  watchdog:       loop-nudges={wd.get('loop_nudges', 0)}, "
            f"churn-nudges={wd.get('churn_nudges', 0)}, "
            f"active-stuck-threads={wd.get('stuck_threads', 0)}"
        )

    handoff = summary.get("handoff", {})
    last = handoff.get("last_observed_events")
    lines.append(
        f"  Handoff · advice fired {handoff.get('advice_fired', 0)} · packets written {handoff.get('packets_written', 0)} · observed events at last sample {last if last is not None else 'unavailable'}"
    )
    lines.append(
        "    Counts Radar edits, confirmed Claude commits and outer attempts including failures (verify/verify-changed, work verify, work submit, land --apply, work land/done)."
    )
    wk = cast(dict[str, Any], summary.get("work", {}))
    if (
        wk.get("started")
        or wk.get("submitted")
        or wk.get("landed")
        or wk.get("contracts_defined")
        or wk.get("done_blocked")
        or wk.get("closed_unverified")
        or wk.get("proof_attempts")
    ):
        sync_s = (
            f", colophon-sync {wk['sync_coverage_pct']}%"
            if wk.get("sync_coverage_pct") is not None
            else ""
        )
        ct_parts: list[str] = []
        if wk.get("contracts_defined"):
            ct_parts.append(f"contracts={wk['contracts_defined']}")
        if wk.get("proof_attempts"):
            ct_parts.append(f"proofs={wk['proof_attempts']}")
        if wk.get("done_blocked"):
            ct_parts.append(f"blocked={wk['done_blocked']}")
        if wk.get("closed_unverified"):
            ct_parts.append(f"unverified-close={wk['closed_unverified']}")
        ct_s = f" [{', '.join(ct_parts)}]" if ct_parts else ""
        lines.append(
            f"  work:           started={wk['started']}, submitted={wk['submitted']}, "
            f"landed={wk['landed']}{sync_s}{ct_s}"
        )

    rv = cast(dict[str, Any], summary.get("reviews", {}))
    if rv.get("consults_routed") or rv.get("recorded"):
        cov = (
            f" ({rv['cross_provider']}/{rv['recorded']} cross-provider, {rv['cross_provider_rate_pct']}%)"
            if rv.get("recorded")
            else ""
        )
        lines.append(
            f"  reviews:        consults={rv.get('consults_routed', 0)}, recorded={rv.get('recorded', 0)}{cov}"
        )

    vp = cast(dict[str, Any], summary.get("visual_proof", {}))
    if vp.get("captures") or vp.get("reviews"):
        rev_s = (
            f", reviews={vp['reviews_passed']}/{vp['reviews']} pass "
            f"({vp['cross_provider_reviews']} cross-provider)"
            if vp.get("reviews")
            else ""
        )
        lines.append(
            f"  visual proof:   captures={vp.get('captures_passed', 0)}/{vp.get('captures', 0)} passed"
            f"{rev_s}"
        )

    wt = cast(dict[str, Any], summary.get("walkthroughs", {}))
    if wt.get("captures") or wt.get("reviews"):
        rev_s = (
            f", evaluator={wt['reviews_passed']}/{wt['reviews']} pass "
            f"({wt['cross_provider_reviews']} cross-provider)"
            if wt.get("reviews")
            else ""
        )
        fail_s = (
            f", failed-assertions={wt['assertions_failed']}"
            if wt.get("assertions_failed")
            else ""
        )
        lines.append(
            f"  walkthroughs:   runs={wt.get('captures_passed', 0)}/{wt.get('captures', 0)} passed"
            f"{fail_s}{rev_s}"
        )

    t = cast(dict[str, Any], summary["tasks"])
    if t["created"] or t["done"] or t["reopened"]:
        cyc = (
            f", median cycle {t['median_cycle_min']}m"
            if t["median_cycle_min"] is not None
            else ""
        )
        lines.append(
            f"  tasks:          created={t['created']}, done={t['done']}, "
            f"reopened={t['reopened']}{cyc}"
        )

    g = cast(dict[str, Any], summary["gc"])
    if g["runs"]:
        lines.append(
            f"  gc:             {g['runs']} run(s), {g['total_cleaned']} item(s) cleaned"
        )

    bloat = cast(dict[str, Any] | None, summary.get("bloat"))
    if bloat and (
        bloat.get("stale_worktree_count")
        or bloat.get("scratch_warnings")
        or bloat.get("stuck_thread_count")
    ):
        lines.append(
            f"  bloat:          stale-worktrees={bloat.get('stale_worktree_count', 0)}, "
            f"scratch-warnings={bloat.get('scratch_warnings', 0)}, "
            f"stuck-threads={bloat.get('stuck_thread_count', 0)}"
        )

    return "\n".join(lines)


def format_flaky_text(summary: dict[str, Any]) -> str:
    """Focused flaky-test & quarantine report for `harness stats --flaky`."""
    v = cast(dict[str, Any], summary["verify_changed"])
    flaky = cast(list[dict[str, Any]], v.get("flaky_steps", []))
    repeated = cast(list[dict[str, Any]], v.get("repeated_failures", []))
    retries = cast(dict[str, Any], v.get("flaky_retries", {}))
    lines = [
        f"Flaky-Test Quarantine Report ({summary['scope']}, last {summary['days']}d):"
    ]
    if not flaky:
        lines.append("  flaky steps:       none detected")
    else:
        lines.append(
            f"  flaky steps:       {len(flaky)} step(s) (eligible for 1x loud quarantine retry)"
        )
        for item in flaky[:12]:
            reason = item.get("reason", "same_tree_pass_and_fail")
            lines.append(
                f"    - {item['repo']}/{item['step']}: "
                f"{item['fails']} fail(s), {item['passes']} pass(es) [{reason}]"
            )
    if retries.get("attempts"):
        lines.append(
            f"  quarantine retries: {retries['attempts']} attempt(s), "
            f"{retries['recovered']} recovered, {retries['still_failing']} genuine fail(s)"
        )
    else:
        lines.append("  quarantine retries: 0")
    if repeated:
        lines.append(f"  repeated failures: {len(repeated)} step(s)")
        for item in repeated[:8]:
            cnt = item.get("failures", item.get("fails", 0))
            lines.append(f"    - {item['repo']}/{item['step']}: {cnt} fail(s)")
    return "\n".join(lines)
