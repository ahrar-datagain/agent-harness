from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Final, NamedTuple

from harness_core import migration_view
from harness_core.errors import HarnessError

MAX_LEASE_MINUTES: Final = 10_080
_RETENTION_NS: Final = (MAX_LEASE_MINUTES * 60 + 1) * 1_000_000_000
_DDL: Final = """
CREATE TABLE IF NOT EXISTS ended(name TEXT PRIMARY KEY, at INTEGER NOT NULL, resumed INTEGER NOT NULL) STRICT;
CREATE INDEX IF NOT EXISTS expiry ON ended(at);
"""


class End(NamedTuple):
    key: str
    at: int
    first: bool


def _store(state: Path) -> Path:
    return state / "radar/threads/ends.sqlite3"


def key(owner: str, session: str) -> str:
    return hashlib.sha256(json.dumps([owner, session]).encode()).hexdigest()


def resume(state: Path, name: str) -> None:
    if _store(state).is_file():
        with migration_view.writing(state, _store(state), 0.5, also=_DDL) as db:
            db.execute("UPDATE ended SET resumed=1 WHERE name=?", (name,))


def ended_since(state: Path, names: set[str], began: int) -> set[str]:
    with migration_view.opened(_store(state), 0.2) as db:
        query = "SELECT name FROM ended WHERE name IN (SELECT value FROM json_each(?)) AND at>=?"
        return {row[0] for row in db.execute(query, (json.dumps([*names]), began))} if db else set()


def finish(state: Path, name: str, now: int) -> End:
    with migration_view.writing(state, _store(state), 0.5, also=_DDL) as db:
        db.execute("DELETE FROM ended WHERE name IN (SELECT name FROM ended WHERE at < ? ORDER BY at LIMIT 32)", (now - _RETENTION_NS,))
        first = db.execute(
            """INSERT INTO ended(name,at,resumed) VALUES(?,?,0) ON CONFLICT(name) DO UPDATE SET at=excluded.at, resumed=0
               WHERE resumed=1 AND at<excluded.at""",
            (name, now),
        ).rowcount
        return End(name, now if first else db.execute("SELECT at FROM ended WHERE name=?", (name,)).fetchone()[0], bool(first))


def remember(db: sqlite3.Connection, owner: str, paths: str, session: str, began: int, cutoff: int) -> None:
    db.execute(
        """INSERT INTO meta(key,value)
           SELECT 'sessions:'||json_array(?1,p.value),json_object(?2,?3)
           FROM json_each(?4) p WHERE true
           ON CONFLICT(key) DO UPDATE SET value=json_patch(
              (SELECT json_group_object(key,value) FROM json_each(meta.value) WHERE value>=?5), excluded.value)
           WHERE coalesce(json_extract(meta.value,'$."'||?2||'"'),0)<=?3""",
        (owner, key(owner, session) if session else "", began, paths, cutoff * 1_000_000_000),
    )


def visible(state: Path, rows: list[sqlite3.Row]) -> list[sqlite3.Row]:
    if not rows:
        return rows
    try:
        sessions = [json.loads(row["sessions"] or "{}") for row in rows]
        keys = {name for group in sessions for name in group if name}
        if not keys:
            return rows
        with migration_view.opened(_store(state), 0.2) as db:
            ends = dict(db.execute("SELECT name,at FROM ended WHERE name IN (SELECT value FROM json_each(?))", (json.dumps([*keys]),))) if db else {}
        return [
            row for row, group in zip(rows, sessions, strict=True) if not group or any(name not in ends or stamp > ends[name] for name, stamp in group.items())
        ]
    except OSError, sqlite3.Error, HarnessError, ValueError, TypeError, AttributeError:
        return rows
