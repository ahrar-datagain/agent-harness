"""Lightweight local telemetry & scoreboard for Agent Harness autonomy loops.

Records O(1) indexed SQLite events with bounded retention (30 days / 50k rows) so
engineering decisions are driven by measured outcomes:
- verify-changed first-pass rate and median latency.
- land-check pass rate, top blockers, and cold review packet usage.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, Final

from harness_core import files, paths, radar
from harness_core.errors import HarnessError

RETENTION_DAYS: Final = 30
MAX_ROWS: Final = 50_000
_PRUNE_STRIDE: Final = 250
TOOK: Final = "took"
"""How long something took (`usual`). They have a limit of their own, so neither kind takes room from the other."""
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
    """The listener uses the connection again, but each answer ends its transaction."""
    path = db_path(config)
    if not write and not path.is_file():
        yield None
        return
    if write:
        files.ensure_private_dir(path.parent, base=config.state)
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
) -> None:
    """Best effort: an event that can't be written is lost and never holds up the work it tells of."""
    ws, ts = workspace.resolve(), int(time.time())
    row = (
        *(ts, radar.workspace_id(ws), ws.name, actor.thread_id, actor.provider),
        *(kind, int(ok), float(duration_ms), rule, path, count),
        json.dumps(meta or {}, separators=(",", ":")),
    )
    with suppress(HarnessError, OSError, sqlite3.Error):
        with open_db(config, write=True) as conn:
            assert conn is not None
            ask = """INSERT INTO events(
                     ts, workspace_id, workspace_name, thread_id, provider,
                     kind, ok, duration_ms, rule, path, count, meta
                   ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""
            if conn.execute(ask, row).lastrowid % _PRUNE_STRIDE == 0:
                _prune_conn(conn, now=ts)
