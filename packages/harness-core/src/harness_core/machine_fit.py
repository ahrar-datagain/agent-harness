"""Alternative estimates for more agents or one run, from this machine's measured use. No admission decisions."""

import math
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Final, NamedTuple

from harness_core import files, listener_cost, paths
from harness_core.machine_history import (
    MINUTE,
    UNAVAILABLE,
    Evidence,
    evidence,
    record_agent,
)

_PROC: Final = Path("/proc")
_LOCK: Final = threading.Lock()
# Round robin over recently active Claude processes. listener_cpu already
# established the link to each PID and kernel start time. No session scan.
_PICK: Final = """
SELECT pid, started FROM sampled WHERE pid = coalesce(
 (SELECT min(pid) FROM sampled WHERE pid >  ?3 AND at > ?1 AND at <= ?2),
 (SELECT min(pid) FROM sampled WHERE pid <= ?3 AND at > ?1 AND at <= ?2)
)
"""


class _Baseline(NamedTuple):
    state: Path
    clock: float
    pid: int
    started: int
    ticks: int
    rss: int


# There is one listener per state directory. Do not persist process IDs:
# a fresh receiver or listener must see both ends of a CPU interval.
_last: _Baseline | None = None
_next: tuple[Path, float] | None = None


def _point(pid: int, started: int) -> tuple[int, int] | None:
    """CPU ticks include waited-for children once. RSS is the agent process alone."""
    try:
        fields = (_PROC / str(pid) / "stat").read_bytes().rpartition(b")")[2].split()
        if fields[0] not in (b"X", b"Z") and int(fields[19]) == started:
            ticks = sum(map(int, fields[11:15]))
            rss = int(fields[21]) * os.sysconf("SC_PAGE_SIZE")
            if ticks >= 0 and rss > 0:
                return ticks, rss
    except OSError, ValueError, IndexError:
        return None  # Gone between the hook and this look.
    return None


def _observe(config: paths.HarnessPaths, now: float) -> None:
    global _last
    commands = listener_cost.folder(config.state) / "commands.sqlite3"
    if not commands.is_file():
        _last = None
        return
    clock = time.monotonic()
    before = _last if _last and _last.state == config.state else None
    elapsed = clock - before.clock if before else 0.0
    with files.connection(commands, 0) as db:
        # The row's timestamp is a hook, not the start of our interval.
        since = now - min(2 * MINUTE, clock)
        picked = db.execute(_PICK, (since, now, before.pid if before else 0)).fetchone()
    if picked and not all(type(n) is int and n > 0 for n in picked):
        return
    point = _point(*picked) if picked else None
    if picked:
        # Keep the cursor even after a rapid exit, so a dead PID cannot
        # hide another agent. No RSS means no valid baseline.
        ticks, rss = point or (0, 0)
        _last = _Baseline(config.state, clock, picked[0], picked[1], ticks, rss)
    else:
        _last = None
    if not before or not before.rss or not 0 < elapsed <= 2 * MINUTE:
        return
    old = before.pid, before.started
    after = point if picked == old else _point(*old)
    if after and after[0] > before.ticks:
        cpu = (after[0] - before.ticks) / os.sysconf("SC_CLK_TCK") / elapsed
        room = config.ensure_state_dir(config.state / "room" / "1")
        record_agent(room, now, cpu, max(after[1], before.rss))


def observe(config: paths.HarnessPaths, now: float) -> None:
    """Called from the existing minute pass. Only Linux Claude sessions have attributable counters."""
    global _last, _next
    if config.platform == "linux" and _LOCK.acquire(blocking=False):
        try:
            clock = time.monotonic()
            if _next and _next[0] == config.state and clock < _next[1]:
                return
            _next = config.state, clock + MINUTE
            _observe(config, now)
        except (*UNAVAILABLE, sqlite3.Error, LookupError, TypeError):
            _last = None  # No reading for this minute. Never substitute host load.
        finally:
            _LOCK.release()


def _budget(cores: float | None, memory: int | None) -> tuple[float, int] | None:
    if (
        cores is not None
        and type(cores) in (int, float)
        and 0 <= cores < math.inf
        and type(memory) is int
        and memory >= 0
    ):
        return cores, memory
    return None


def capacity(
    config: paths.HarnessPaths,
    now: float,
    *,
    idle_cores: float | None,
    free_bytes: int | None,
    run_cores: float | None = None,
    run_bytes: int | None = None,
) -> tuple[dict[str, int], dict[str, Evidence]]:
    """Read-only. Pass Unix seconds and net budgets, with only unused promises subtracted from host headroom.

    The two alternatives use the same host headroom. A run also has to
    fit inside the remaining room allowance. Neither budget is subtracted
    from the other. Only the first dictionary is for publication.
    """
    try:
        history = evidence(config.state / "room" / "1", now)
    except UNAVAILABLE:
        return {}, {}
    fit: dict[str, int] = {}
    host = _budget(idle_cores, free_bytes)
    if host is None:
        return fit, history
    cores, memory = host
    if agent := history.get("agents"):
        fit["agents"] = min(
            math.floor(cores / agent["cpu_cores"]),
            memory // int(agent["memory_bytes"]),
        )
    if (run := history.get("cores")) and (room := _budget(run_cores, run_bytes)):
        available, remaining = room
        fit["cores"] = math.floor(
            min(cores, available, min(memory, remaining) / run["bytes_per_core"])
        )
    return fit, history


def attach(
    config: paths.HarnessPaths,
    sample: dict[str, Any],
    *,
    promised: float = 0,
    reserved: int = 0,
    run_cores: float | None = None,
    run_bytes: int | None = None,
) -> None:
    """Size alternative uses of the same space. Keep evidence counts private to the table."""
    sample.pop("fits", None)
    sample.pop("intervals", None)
    idle, free = sample.get("idle_cores"), sample.get("memory_free_gb")
    if (
        idle is None
        or free is None
        or type(idle) not in (int, float)
        or type(free) not in (int, float)
        or not 0 <= idle <= (1 << 62)
        or not 0 <= free <= (1 << 62)
        or sample.get("cutoff_error")
        or sample.get("disk_free_gb") is None
    ):
        return
    fit, seen = capacity(
        config,
        time.time(),
        idle_cores=max(0.0, idle - promised),
        free_bytes=max(0, int(free * (1 << 30)) - reserved),
        run_cores=run_cores,
        run_bytes=run_bytes,
    )
    if fit:
        sample["fits"] = fit
        sample["intervals"] = {k: seen[k]["samples"] for k in fit}
