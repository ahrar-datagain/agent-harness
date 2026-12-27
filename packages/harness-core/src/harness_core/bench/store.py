"""Where the bench keeps its moments and what came of each trial: in the harness's own state folder, for the owner's eyes only,
60 days long. They hold what a person typed, so nothing of them goes into a repository, a ticket or a log."""

from __future__ import annotations

import json
import math
import sqlite3
import time
import zlib
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Final

from harness_core import files

DAYS: Final = 60
_DDL: Final = """
CREATE TABLE IF NOT EXISTS files(
  path TEXT PRIMARY KEY, inode INTEGER NOT NULL, size INTEGER NOT NULL, upto INTEGER NOT NULL
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS sought(
  path TEXT PRIMARY KEY, thread TEXT NOT NULL, upto INTEGER NOT NULL
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS steps(
  id TEXT PRIMARY KEY, thread TEXT NOT NULL, at REAL NOT NULL, line TEXT NOT NULL, folder TEXT NOT NULL
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS shown(
  id TEXT PRIMARY KEY, thread TEXT NOT NULL, at REAL NOT NULL, text TEXT NOT NULL, ended INTEGER NOT NULL
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS threads(thread TEXT PRIMARY KEY, base REAL NOT NULL) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS moments(
  id TEXT PRIMARY KEY, project TEXT NOT NULL, thread TEXT NOT NULL, at REAL NOT NULL, ended INTEGER NOT NULL,
  data BLOB NOT NULL, kind TEXT NOT NULL DEFAULT '', about TEXT NOT NULL DEFAULT '', quote TEXT NOT NULL DEFAULT '',
  why TEXT NOT NULL DEFAULT ''
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS trials(
  id TEXT PRIMARY KEY, part TEXT NOT NULL, sample INTEGER NOT NULL, at REAL NOT NULL, said TEXT NOT NULL
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS answers(
  trial TEXT NOT NULL, side TEXT NOT NULL, moment TEXT NOT NULL, points TEXT NOT NULL, tokens INTEGER NOT NULL,
  seconds REAL NOT NULL, error TEXT NOT NULL, PRIMARY KEY(trial, side, moment)
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS costs(day TEXT PRIMARY KEY, tokens INTEGER NOT NULL) STRICT, WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS steps_thread ON steps(thread, at);
CREATE INDEX IF NOT EXISTS shown_thread ON shown(thread, at);
CREATE INDEX IF NOT EXISTS moments_thread ON moments(thread, at);
"""
"""`files.upto` is how far a file has been read, and `sought.upto` how far it was looked through for the words of a person. `steps` and
`shown` are only what lies after the last finished moment of a thread, which begins at `threads.base`. `moments.data` is a moment in
the form of the plan, packed, without its label. `answers.points` is what a part has said to a moment, each with what came of it. `costs`
is what the sorting has taken on each day (UTC), whoever has started it."""


def folder(state: Path) -> Path:
    return files.ensure_private_dir(state / "bench", base=state)


@contextmanager
def writing(state: Path) -> Generator[sqlite3.Connection]:
    """One change as a whole, or none of it."""
    at = folder(state) / "bench.sqlite3"
    with files.connection(at, 10, write=True) as db:
        files.share_sqlite(db)
        at.chmod(0o600)
        db.executescript(f"BEGIN IMMEDIATE;{_DDL}")
        try:
            yield db
        except BaseException:
            db.execute("ROLLBACK")
            raise
        db.execute("COMMIT")


def spend(db: sqlite3.Connection, tokens: int, now: float) -> None:
    """Note what the sorting has taken, where it is taken: so nobody who starts it can forget to."""
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    db.execute("INSERT INTO costs VALUES (?, ?) ON CONFLICT(day) DO UPDATE SET tokens = tokens + excluded.tokens", (day, tokens))  # fmt: skip


def packed(moment: dict[str, Any]) -> bytes:
    return zlib.compress(json.dumps(moment, ensure_ascii=False).encode())


def moments(
    db: sqlite3.Connection, ids: Iterable[str] | None = None
) -> list[dict[str, Any]]:
    """Moments in the form of the plan, oldest first. All of them, or these."""
    ask = "SELECT data, kind, about, quote, why FROM moments"
    if ids is None:
        rows = db.execute(f"{ask} ORDER BY at, id")
    else:
        one = f"{ask} WHERE id IN (SELECT value FROM json_each(?)) ORDER BY at, id"
        rows = db.execute(one, (json.dumps([*ids]),))
    found: list[dict[str, Any]] = []
    for data, kind, about, quote, why in rows:
        moment = json.loads(zlib.decompress(data))
        if kind:
            label = {"kind": kind, "about": about, "quote": quote, "why": why}
            moment["label"] = {name: said for name, said in label.items() if said}
        found.append(moment)
    return found


def tidy(state: Path, db: sqlite3.Connection, now: float) -> None:
    """Whatever is older than 60 days goes, also the answers and the files for another judge that quote it."""
    old = (now - DAYS * 86_400,)
    unjudge(state, old[0])
    for table in ("steps", "shown", "moments", "trials"):
        # harness: allow-loop-io four fixed tables, whatever they hold
        db.execute(f"DELETE FROM {table} WHERE at < ?", old)
    db.execute("DELETE FROM answers WHERE trial NOT IN (SELECT id FROM trials) OR moment NOT IN (SELECT id FROM moments)")  # fmt: skip


def unjudge(state: Path, before: float = math.inf) -> None:
    """The files for another judge hold whole messages of the person, and nobody can take a single one out of them."""
    for file in (state / "bench" / "judge").glob("*"):
        if file.stat().st_mtime < before:
            file.unlink(missing_ok=True)
