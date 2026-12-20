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

RETENTION_DAYS: Final = 30
MAX_ROWS: Final = 50_000
_PRUNE_STRIDE: Final = 250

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
def open_db(config: paths.HarnessPaths, *, write: bool = False) -> Any:
    path = db_path(config)
    if not write and not path.is_file():
        yield None
        return
    if write:
        files.ensure_private_dir(path.parent, base=config.state)
    uri = f"file:{path}?mode={'rwc' if write else 'ro'}"
    conn = sqlite3.connect(uri, uri=True, timeout=2.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=2000")
        if write:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(_DDL)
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


def _prune_conn(conn: sqlite3.Connection, *, now: int) -> int:
    cutoff = now - RETENTION_DAYS * 86_400
    cur1 = conn.execute("DELETE FROM events WHERE ts < ?", (cutoff,))
    removed = cur1.rowcount
    row = conn.execute("SELECT COUNT(*) FROM events").fetchone()
    total = int(row[0]) if row else 0
    if total > MAX_ROWS:
        excess = total - MAX_ROWS
        cur2 = conn.execute(
            "DELETE FROM events WHERE id IN (SELECT id FROM events ORDER BY id ASC LIMIT ?)",
            (excess,),
        )
        removed += cur2.rowcount
    return removed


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
        with open_db(config, write=True) as conn:
            assert conn is not None
            cur = conn.executemany(
                """INSERT INTO events(
                     ts, workspace_id, workspace_name, thread_id, provider,
                     kind, ok, duration_ms, rule, path, count, meta
                   ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                rows,
            )
            last_id = cur.lastrowid or 0
            if last_id > 0 and (last_id % _PRUNE_STRIDE == 0):
                _prune_conn(conn, now=ts)
    except OSError, sqlite3.Error:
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
    )


def _pct(num: int, den: int) -> float | None:
    if den <= 0:
        return None
    return round((num / den) * 100.0, 1)


def summarize(
    config: paths.HarnessPaths,
    *,
    workspace: Path | None = None,
    days: int = 14,
    now: int | None = None,
) -> dict[str, Any]:
    """Aggregate scoreboard metrics over the last `days` using set-based SQL."""
    ts = int(time.time()) if now is None else now
    window_days = max(1, min(365, days))
    cutoff = ts - window_days * 86_400
    ws_id = radar.workspace_id(workspace.resolve()) if workspace is not None else None
    ws_label = workspace.resolve().name if workspace is not None else "all workspaces"

    base_where = "ts >= ?" + (" AND workspace_id = ?" if ws_id else "")
    base_params: tuple[Any, ...] = (cutoff, ws_id) if ws_id else (cutoff,)

    empty: dict[str, Any] = {
        "scope": ws_label,
        "days": window_days,
        "total_events": 0,
        "verify_changed": {
            "runs": 0,
            "passed": 0,
            "pass_rate_pct": None,
            "median_ms": None,
        },
        "land_check": {
            "runs": 0,
            "passed": 0,
            "pass_rate_pct": None,
            "collision_blocks": 0,
            "leak_blocks": 0,
            "sensor_blocks": 0,
            "review_packets": 0,
        },
        "whispers": {
            "edits_scanned": 0,
            "edits_with_hits": 0,
            "total_hits": 0,
            "self_healed": 0,
            "self_heal_rate_pct": None,
            "top_rules": [],
        },
        "tasks": {
            "created": 0,
            "done": 0,
            "reopened": 0,
            "median_cycle_min": None,
        },
        "gc": {"runs": 0, "total_cleaned": 0},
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

        # 1. verify-changed metrics
        v_rows = conn.execute(
            f"SELECT ok, duration_ms FROM events WHERE {base_where} AND kind = 'verify_changed'",
            base_params,
        ).fetchall()
        v_runs = len(v_rows)
        v_passed = sum(1 for r in v_rows if int(r["ok"]) == 1)
        v_durations = [
            float(r["duration_ms"]) for r in v_rows if float(r["duration_ms"]) > 0
        ]
        v_median = round(statistics.median(v_durations), 1) if v_durations else None

        # 2. land-check metrics
        l_rows = conn.execute(
            f"SELECT ok, meta FROM events WHERE {base_where} AND kind = 'land_check'",
            base_params,
        ).fetchall()
        l_runs = len(l_rows)
        l_passed = sum(1 for r in l_rows if int(r["ok"]) == 1)
        l_col = l_leak = l_sens = l_pkt = 0
        for r in l_rows:
            try:
                m_raw = json.loads(str(r["meta"]))
            except ValueError:
                m_raw = {}
            if isinstance(m_raw, dict):
                m = cast(dict[str, Any], m_raw)
                if int(m.get("collisions", 0)) > 0:
                    l_col += 1
                if int(m.get("leaks", 0)) > 0:
                    l_leak += 1
                if int(m.get("sensors", 0)) > 0:
                    l_sens += 1
                if bool(m.get("review_packet", False)):
                    l_pkt += 1

        # 3. PostToolUse AST whispers + self-heal rate (single set-based SQL query)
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

        # Distinct (workspace_id, thread_id, path) tuples that received a whisper hit,
        # and how many subsequently had a whisper_clean on a later event.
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

        # 4. Task throughput & rework rounds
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

        # 5. GC runs
        gc_row = conn.execute(
            f"SELECT COUNT(*) AS runs, COALESCE(SUM(count), 0) AS cleaned "
            f"FROM events WHERE {base_where} AND kind = 'gc_run'",
            base_params,
        ).fetchone()

    return {
        "scope": ws_label,
        "days": window_days,
        "total_events": total_events,
        "verify_changed": {
            "runs": v_runs,
            "passed": v_passed,
            "pass_rate_pct": _pct(v_passed, v_runs),
            "median_ms": v_median,
        },
        "land_check": {
            "runs": l_runs,
            "passed": l_passed,
            "pass_rate_pct": _pct(l_passed, l_runs),
            "collision_blocks": l_col,
            "leak_blocks": l_leak,
            "sensor_blocks": l_sens,
            "review_packets": l_pkt,
        },
        "whispers": {
            "edits_scanned": w_clean + w_hit_rows,
            "edits_with_hits": w_hit_rows,
            "total_hits": w_total_hits,
            "hit_targets": hit_targets,
            "self_healed": healed,
            "self_heal_rate_pct": _pct(healed, hit_targets),
            "top_rules": top_rules,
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
    }


def format_stats_text(summary: dict[str, Any]) -> str:
    lines: list[str] = [
        f"Harness Scoreboard ({summary['scope']}, last {summary['days']}d — {summary['total_events']} events):"
    ]
    v = cast(dict[str, Any], summary["verify_changed"])
    if v["runs"]:
        med = f", median {v['median_ms']}ms" if v["median_ms"] is not None else ""
        lines.append(
            f"  verify-changed: {v['passed']}/{v['runs']} passed ({v['pass_rate_pct']}%{med})"
        )
    else:
        lines.append("  verify-changed: no runs yet")

    lc = cast(dict[str, Any], summary["land_check"])
    if lc["runs"]:
        lines.append(
            f"  land-check:     {lc['passed']}/{lc['runs']} passed ({lc['pass_rate_pct']}%) "
            f"[blocks: collisions={lc['collision_blocks']}, leaks={lc['leak_blocks']}, "
            f"sensors={lc['sensor_blocks']}; review-packets={lc['review_packets']}]"
        )
    else:
        lines.append("  land-check:     no runs yet")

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
        top = cast(list[dict[str, Any]], w["top_rules"])
        if top:
            rules_str = ", ".join(f"{r['rule']}={r['count']}" for r in top[:4])
            lines.append(f"    top rules:    {rules_str}")
    else:
        lines.append("  AST whispers:   no edited source files scanned yet")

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

    return "\n".join(lines)
