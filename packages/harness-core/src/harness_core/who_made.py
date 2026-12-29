"""Which thread wrote a commit or worked at a path at a given moment, by the runs and steps of T3. The one place for this question, for whoever asks.

A commit keeps the time and the subject of its first moment, also when it is laid anew. So this finds whoever wrote it, and nobody
who only carried it on, holds its branch, handed it in or read it. On one busy day one machine knew 147 of 170, and named none
wrongly as far as could be seen. The rest came from other machines."""

import json
import sqlite3
import time
from bisect import bisect_left, bisect_right
from collections.abc import Collection, Iterator, Mapping, Sequence
from itertools import batched
from pathlib import Path
from typing import Final

from harness_core import own_changes, t3_runs
from harness_core.noticed import utc

_P: Final = "projection_projects"
_T: Final = "orchestration_v2_projection_threads"
_R: Final = "orchestration_v2_projection_runs"
_I: Final = "orchestration_v2_projection_turn_items"
_COLUMNS: Final[dict[str, Mapping[str, str]]] = {
    _P: dict.fromkeys(("project_id",), "TEXT"),
    _T: dict.fromkeys(("thread_id", "project_id", "updated_at"), "TEXT"),
    _R: dict.fromkeys(("run_id", "thread_id", "requested_at", "completed_at"), "TEXT"),
    _I: dict.fromkeys(("thread_id", "run_id", "type", "updated_at", "payload_json"), "TEXT") | {"ordinal": "INTEGER"},
}  # fmt: skip
_INDEXES: Final = {
    _T + "_project_updated_idx": ("project_id", "updated_at"),
    _R + "_thread_ordinal_idx": ("thread_id", "ordinal"),
    _I + "_run_ordinal_idx": ("run_id", "ordinal"),
}
_RUNS: Final = f"""
 SELECT r.run_id, r.requested_at, coalesce(r.completed_at, '9') FROM {_P} p
 CROSS JOIN {_T} t INDEXED BY {_T}_project_updated_idx ON t.project_id = p.project_id AND t.updated_at >= ?1
 CROSS JOIN {_R} r INDEXED BY {_R}_thread_ordinal_idx ON r.thread_id = t.thread_id
 WHERE coalesce(r.completed_at, '9') >= ?1"""
_STEPS: Final = f"FROM {_I} INDEXED BY {_I}_run_ordinal_idx WHERE run_id = ?1"
_MADE: Final = f"""
 SELECT updated_at, thread_id {_STEPS} AND ordinal BETWEEN ?2 AND ?3 AND type = 'command_execution' AND updated_at BETWEEN ?4 AND ?5
   AND instr(payload_json, ?6) AND (instr(payload_json, '] ' || ?6) OR instr(payload_json, 'commit -'))
 ORDER BY updated_at LIMIT 1"""
"""Git says "[branch 0123abcd] subject", or nothing with -q. Then the subject stands in the command."""
_ROUND: Final = 40
"""The steps of a run have numbers in the order of their time. The most that one was off by was 6."""


_CHANGES: Final = f"""
 SELECT i.thread_id, i.updated_at, i.payload_json
   FROM json_each(?1) k CROSS JOIN {_I} i INDEXED BY {_I}_run_ordinal_idx
  WHERE i.run_id = json_extract(k.value, '$[0]')
    AND i.updated_at BETWEEN json_extract(k.value, '$[1]') AND json_extract(k.value, '$[2]')
    AND i.type IN ('command_execution', 'file_change') AND i.status = 'completed'
    AND instr(i.payload_json, ?2)"""


def changes(
    times: Collection[float], prefix: str, until: float
) -> Iterator[tuple[str, str, str]]:
    """Completed steps around these times. The caller checks the actual path and action. Look up all runs once, and
    release T3 between batches. A long run can span several of the times, but is read only once."""
    if not times:
        return
    starts = sorted(utc(at - 2) for at in times)
    ends = sorted(utc(at + 180) for at in times)
    columns = {**_COLUMNS, _I: {**_COLUMNS[_I], "status": "TEXT"}}
    functions = ("coalesce", "instr", "json_extract")
    with (
        t3_runs.table_reader(columns, _INDEXES, functions=functions) as db,
        t3_runs.deadline(db, until),
    ):
        runs = db.execute(_RUNS, (starts[0],)).fetchall()
    windows: list[tuple[str, str, str]] = []
    for run, began, over in runs:
        first, after = bisect_left(ends, began), bisect_right(starts, over)
        if first < after:
            windows.append((run, starts[first], ends[after - 1]))
    for group in batched(windows, 100):
        with (
            t3_runs.table_reader(columns, _INDEXES, functions=functions) as db,
            t3_runs.deadline(db, until),
        ):
            # harness: allow-loop-io one indexed read per batch of runs, no lookup per folder
            yield from db.execute(_CHANGES, (json.dumps(group), prefix))


def _step(db: sqlite3.Connection, run: str, low: int, high: int, at: str) -> int:
    """The first step of a run that ended at this time or later, by the index. To read all steps of the runs of one moment took more
    than 3 seconds in the largest store, which has 54 GB. This way the longest single question took 0.7."""
    while low < high:
        half = (low + high) // 2
        # harness: allow-loop-io some ten steps instead of all
        row = db.execute(f"SELECT updated_at {_STEPS} AND ordinal >= ?2 ORDER BY ordinal LIMIT 1", (run, half)).fetchone()  # fmt: skip
        low, high = (half + 1, high) if row and row[0] < at else (low, half)
    return low


def _ran(db: sqlite3.Connection, runs: Sequence[tuple[str, str, str]], subject: str, since: str, end: str) -> str:  # fmt: skip
    """In whose run a commit with this subject ended between these times. Without a subject every step would fit."""
    if not subject:
        return ""
    made, said = (
        list[tuple[str, str]](),
        json.dumps(subject[:45], ensure_ascii=False)[1:-1],
    )
    for run in (id_ for id_, begun, over in runs if begun <= end and over >= since):
        # harness: allow-loop-io a few by the index for each run of that moment, with one time limit for all of them
        first, last = db.execute(f"SELECT min(ordinal), max(ordinal) {_STEPS}", (run,)).fetchone()  # fmt: skip
        if first is not None:
            low = _step(db, run, first, last, since)
            high = _step(db, run, low, last, end)
            # harness: allow-loop-io the same few, and each only between two steps
            made += db.execute(_MADE, (run, low - _ROUND, high + _ROUND, since, end, said)).fetchall()  # fmt: skip
    return min(made)[1] if made else ""


def threads_of(repo: Path, commits: Collection[str], seconds: float) -> dict[str, str]:
    """The thread of this machine for each of these commits of the repository, or "" if none here made it. What doesn't fit into
    the time is left out. Whoever asks comes again, and by then what was read is in memory. Nine of ten steps end within the
    first seconds that are looked at, and a longer time costs that much more."""
    if not commits:
        return {}
    raw = own_changes.ask(repo, "log", "--no-walk=unsorted", "--format=%H%x00%at%x00%s", *commits)  # fmt: skip
    rows = [(sha, int(at), subject) for sha, at, subject in (row.split("\0", 2) for row in raw.splitlines())]  # fmt: skip
    found, until = dict[str, str](), time.monotonic() + seconds
    try:
        with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=("instr", "coalesce", "min", "max")) as db, t3_runs.deadline(db, until):  # fmt: skip
            runs = db.execute(_RUNS, (utc(min(at for _, at, _ in rows) - 5),)).fetchall()  # fmt: skip
            for sha, at, subject in rows:
                found[sha] = _ran(db, runs, subject, utc(at - 5), utc(at + 10)) or _ran(db, runs, subject, utc(at + 10), utc(at + 180))  # fmt: skip
    except TimeoutError:
        pass
    return found
