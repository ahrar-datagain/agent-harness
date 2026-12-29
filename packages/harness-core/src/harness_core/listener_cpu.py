"""Completed commands charged to a Claude session by Linux, shared by the listener's workers for one hour."""

import json
import os
import sqlite3
import sys
import time
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any, Final

from harness_core import (
    host,
    listener_cost,
    migration_view,
    paths,
    radar,
    threads,
    waiting,
)
from harness_core.errors import HarnessError

HOUR: Final = 3600
HEAVY: Final = 60
ELSEWHERE: Final = "harness run --on auto --limit 15m -- COMMAND"
COVERAGE: Final = "Completed commands between Claude samples only. Excludes work left running and work in separate units."
_DDL: Final = """
CREATE TABLE IF NOT EXISTS sampled(
 pid INTEGER PRIMARY KEY, started INTEGER, thread TEXT, ticks INTEGER, at REAL
) STRICT;
CREATE TABLE IF NOT EXISTS spent(thread TEXT, seconds REAL, at REAL) STRICT;
CREATE INDEX IF NOT EXISTS by_time ON spent(at);
CREATE TABLE IF NOT EXISTS advised(thread TEXT PRIMARY KEY, at REAL) STRICT;
"""
_known: dict[tuple[Path, str], tuple[int, int]] = {}
"""From Claude's own records, for this worker. Only the kernel says if a PID is still the same process."""
_scanned: dict[Path, tuple[int, int]] = {}


def _ticks(pid: int, started: int) -> int | None:
    try:
        fields = Path(f"/proc/{pid}/stat").read_bytes().rpartition(b")")[2].split()
        if fields[0] not in (b"X", b"Z") and int(fields[19]) == started:
            return int(fields[13]) + int(fields[14])
    except OSError, IndexError, ValueError:
        return None
    return None


def _agent(session: str) -> tuple[int, int] | None:
    root = (
        Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
        / "sessions"
    )
    key = root, session
    if known := _known.get(key):
        return known
    try:
        mark = root.stat().st_mtime_ns, int(time.monotonic() / 5)
    except OSError:
        return None
    if _scanned.get(root) == mark:
        return None
    _scanned[root] = mark
    for file in root.glob("*.json"):
        with suppress(OSError, ValueError, KeyError, TypeError):
            data = json.loads(file.read_bytes())
            if file.stem != str(data["pid"]):
                continue
            candidate = int(data["pid"]), int(data["procStart"])
            if _ticks(*candidate) is not None:
                _known[root, data["sessionId"]] = candidate
    return _known.get(key)


def _run(cwd: str, settings: Mapping[str, Any]) -> str:
    choices: dict[str, str] = settings.get("run", {})
    if not choices or not cwd:
        return ELSEWHERE
    config = paths.resolve()
    here = Path(cwd).resolve()
    root = radar.canonical_workspace(radar.resolve_workspace(here))
    by_root = {
        host.place(config, name).resolve(): value for name, value in choices.items()
    }
    matches = [p for p in by_root if here.is_relative_to(p) or root.is_relative_to(p)]
    return by_root[max(matches, key=lambda p: len(p.parts))] if matches else ELSEWHERE


def record(
    state: Path,
    thread: str,
    process: tuple[int, int],
    step: bool,
    light: bool,
    now: float,
) -> float:
    """One baseline per process, even across simultaneous hooks and a change of release. Only a step can earn advice. A single
    command can run longer than the time that is reported on."""
    pid, started = process
    file = listener_cost.folder(state) / "commands.sqlite3"
    with migration_view.writing(state, file, 0, also=_DDL) as db:
        ticks = _ticks(pid, started)
        if ticks is None:
            _known.clear()
            _scanned.clear()
            return 0
        db.execute("DELETE FROM sampled WHERE at <= ?", (now - 24 * HOUR,))
        db.execute("DELETE FROM spent WHERE at <= ?", (now - HOUR,))
        db.execute("DELETE FROM advised WHERE at <= ?", (now - HOUR,))
        last = db.execute(
            "SELECT ticks FROM sampled WHERE pid=? AND started=? AND thread=?",
            (pid, started, thread),
        ).fetchone()
        if not step and last and ticks >= last[0]:
            return 0
        db.execute(
            "INSERT OR REPLACE INTO sampled(pid, started, thread, ticks, at) VALUES(?,?,?,?,?)",
            (pid, started, thread, ticks, now),
        )
        if not step or not last or ticks <= last[0]:
            return 0
        seconds = (ticks - last[0]) / os.sysconf("SC_CLK_TCK")
        db.execute(
            "INSERT INTO spent(thread, seconds, at) VALUES(?,?,?)",
            (thread, seconds, now),
        )
        if (
            light
            and seconds > HEAVY
            and db.execute(
                "INSERT OR IGNORE INTO advised(thread, at) VALUES(?,?)", (thread, now)
            ).rowcount
        ):
            return seconds
    return 0


def at_event(
    state: Path, payload: Mapping[str, Any], event: str, settings: Mapping[str, Any]
) -> str:
    """If the store is busy, nothing is lost: the counters of the kernel only grow."""
    thread = os.environ.get("T3CODE_THREAD_ID", "")
    session = payload.get("session_id")
    if (
        sys.platform != "linux"
        or not thread
        or not isinstance(session, str)
        or not session
        or payload.get("agent_id")
    ):
        return ""
    process = _agent(session)
    if not process:
        return ""
    try:
        seconds = record(
            state,
            thread,
            process,
            event == "PostToolBatch",
            settings.get("light") is True,
            time.time(),
        )
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", 0) & 255 in (
            sqlite3.SQLITE_BUSY,
            sqlite3.SQLITE_LOCKED,
        ):
            return ""
        raise
    if not seconds:
        return ""
    run = _run(str(payload.get("cwd") or ""), settings)
    return f"This step used {seconds:.1f} CPU seconds. Keep this machine for light work. Run heavy commands elsewhere with `{run}`."


def busiest(
    state: Path, now: float, most: int, *, wait: float = 1
) -> list[tuple[str, float]] | None:
    """CPU seconds charged in the last hour, or None without a store."""
    ask = """SELECT thread, sum(seconds) AS used FROM spent INDEXED BY by_time
             WHERE at > ? AND at <= ? GROUP BY thread ORDER BY used DESC, thread LIMIT ?"""
    file = listener_cost.folder(state) / "commands.sqlite3"
    with migration_view.opened(file, wait) as db:
        return db.execute(ask, (now - HOUR, now, most)).fetchall() if db else None


def top(state: Path, now: float) -> list[dict[str, Any]]:
    """Only resolve the five names when somebody asks to see them."""
    rows = busiest(state, now, 5)
    if not rows:
        return []
    names: dict[str, str] = {}
    with suppress(HarnessError):
        names = waiting.titles([thread for thread, _ in rows])
    return [
        dict(
            thread=thread,
            name=threads.one_line(names.get(thread) or thread),
            seconds=round(used, 2),
        )
        for thread, used in rows
    ]
