"""Lightweight local telemetry & scoreboard for Agent Harness autonomy loops.

Records O(1) indexed SQLite events with bounded retention (30 days / 50k rows) so
engineering decisions are driven by measured outcomes:
- verify-changed first-pass rate and median latency.
- land-check pass rate, top blockers, and cold review packet usage.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Final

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
    # A listener reuses the connection but ends the transaction for every answer.
    with files.connection(path, timeout, write=write) as conn:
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


def _only(conn: sqlite3.Connection, those: str, there: int, most: int) -> int:
    """Take the oldest of `those` away until there are only so many."""
    if there <= most:
        return 0
    ask = f"DELETE FROM events WHERE id IN (SELECT id FROM events WHERE kind {those} ? ORDER BY ts, id LIMIT ?)"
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


def _only_row(workspace: str, thread: str, ts: int, event: Mapping[str, Any]) -> int:
    """A number below zero, which SQLite never gives by itself."""
    day = str(ts // 86_400)
    name = "\n".join(
        (workspace, thread, day, str(event["kind"]), str(event.get("rule", "")))
    )
    return -1 - (int.from_bytes(hashlib.sha256(name.encode()).digest()[:8]) >> 2)


def record_many(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    events: Sequence[dict[str, Any]],
    *,
    now: int | None = None,
    strict: bool = False,
) -> None:
    """Persist a batch of telemetry events in a single O(1) SQLite transaction.

    An event with ``one`` has a single row for each thread, workspace and day, whose ``ok`` says how often it came and whose ``count`` is
    the sum. Its number is made of these names, so no index is needed to find it, and a report leaves out the days it wasn't asked for."""
    if not events:
        return
    ws = workspace.resolve()
    ws_id = radar.workspace_id(ws)
    ws_name = ws.name
    ts = int(time.time()) if now is None else now
    rows = [
        (
            _only_row(ws_id, actor.thread_id, int(ev.get("ts", ts)), ev)
            if ev.get("one")
            else None,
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
        timeout = 0.05 if rows[0][6] in ("hook_text", "hook_busy") else 2.0
        with open_db(config, write=True, timeout=timeout) as conn:
            assert conn is not None
            ones = {row[0] for row in rows if row[0]}
            ask = "SELECT COUNT(*) FROM events WHERE id IN (SELECT value FROM json_each(?))"  # fmt: skip
            had = conn.execute(ask, (json.dumps([*ones]),)).fetchone()[0] if ones else 0
            conn.executemany(
                """INSERT INTO events(
                     id, ts, workspace_id, workspace_name, thread_id, provider,
                     kind, ok, duration_ms, rule, path, count, meta
                   ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET ts = excluded.ts, ok = ok + 1, count = count + excluded.count""",
                rows,
            )
            max_row = conn.execute("SELECT MAX(id) FROM events").fetchone()
            max_id = int(max_row[0]) if (max_row and max_row[0] is not None) else 0
            # A row with a number of its own doesn't move the highest one on. It begins once a day for each thread, so each looks itself.
            if len(ones) > had or (max_id > 0 and max_id % _PRUNE_STRIDE < sum(not row[0] for row in rows)):  # fmt: skip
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
