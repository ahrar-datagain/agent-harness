"""Two halves of all threads, with a part of the harness and without it: what recordings can't tell, because the part changes how
agents work.

A thread is in one half for its whole life (`halves.with_it`), so threads are drawn again for the intervals and not answers: what one
person writes in one thread hangs together."""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final, NamedTuple

from harness_core import files, halves, readings, t3_runs
from harness_core.bench import store, sure
from harness_core.bench.recorded import when
from harness_core.errors import HarnessError

_TURNS: Final = "orchestration_v2_projection_provider_turns"
_THREADS: Final = "orchestration_v2_projection_threads"
_PROJECTS: Final = "projection_projects"
_COLUMNS: Final[dict[str, Mapping[str, str]]] = {
    _TURNS: dict.fromkeys(("thread_id", "started_at", "payload_json"), "TEXT"),
    _THREADS: dict.fromkeys(("thread_id", "project_id"), "TEXT"),
    _PROJECTS: dict.fromkeys(("project_id", "title"), "TEXT"),
}
_USED: Final = f"""
    SELECT u.thread_id, p.title, u.started_at, {t3_runs.tokens_of("u")}
      FROM json_each(?1) k CROSS JOIN {_TURNS} u ON u.thread_id = k.value
      LEFT JOIN {_THREADS} t ON t.thread_id = u.thread_id LEFT JOIN {_PROJECTS} p ON p.project_id = t.project_id
     WHERE u.started_at IS NOT NULL
"""


_OWN: Final = {
    "packet": ("packets/packets.sqlite3", "packets", "packet_pieces"),
    "reader": ("reader/readings.sqlite3", "readings", ""),
}
"""Parts that keep rows of their own: the file, the table whose first row says since when the part is on, and the one with its finished
pieces if it counts pieces and not threads."""


FEW: Final = 6
MORE, LESS, OPEN = "more with it", "less with it", "can't be told"


class Piece(NamedTuple):
    key: str
    """By which it is in a half: its own ID, or that of its thread."""
    thread: str
    project: str
    tokens: float
    rounds: int
    """So often it came back with a "no"."""


class Half(NamedTuple):
    """A number with the part and without it, and how much more it is with it."""

    what: str
    project: str
    with_it: float | None
    without: float | None
    cases: tuple[int, int]
    threads: tuple[int, int]
    more: tuple[float, float] | None
    """Between these lies the difference. Nothing: there are too few to say."""
    verdict: str
    """Whether another lot of the threads would have set the two as far apart in fewer than 1 of 40 cases."""


def _ratio(rows: Sequence[tuple[float, float]]) -> float | None:
    whole = sum(row[1] for row in rows)
    return sum(row[0] for row in rows) / whole if whole else None


def _half(what: str, project: str, name: str, rows: Mapping[str, Sequence[tuple[float, float]]]) -> Half:  # fmt: skip
    """``rows`` has for each thread or piece the sum of what is counted, and of how many."""
    sides = [[*map(_total, (rows[key] for key in rows if halves.with_it(name, key) is side))] for side in (True, False)]  # fmt: skip
    both = [(side, row) for side, some in zip((True, False), sides, strict=True) for row in some]  # fmt: skip

    def more(some: Sequence[tuple[bool, tuple[float, float]]]) -> float | None:
        with_, without = (_ratio([row for side, row in some if side is one]) for one in (True, False))  # fmt: skip
        return None if with_ is None or without is None else with_ - without

    # Fewer than that aren't what an interval holds for: with three on a side it was wrong in 19 of 100 cases.
    between = sure.drawn(both, more) if min(map(len, sides)) >= FEW else None
    chance = sure.swapped(sides[1], sides[0], _ratio)
    verdict = OPEN if chance is None or abs(chance) > sure.CHANCE else MORE if chance > 0 else LESS  # fmt: skip
    cases = tuple(int(sum(row[1] for row in some)) for some in sides)
    return Half(what, project, _ratio(sides[0]), _ratio(sides[1]), (cases[0], cases[1]), (len(sides[0]), len(sides[1])), between, verdict)  # fmt: skip


def _total(rows: Sequence[tuple[float, float]]) -> tuple[float, float]:
    return sum(row[0] for row in rows), sum(row[1] for row in rows)


def _look(path: Path, ask: str, given: Sequence[object] = ()) -> list[tuple[Any, ...]]:  # fmt: skip
    """What stands there, or nothing if nobody has written there yet."""
    if not path.is_file():
        return []
    with files.connection(path, 1) as db:
        return db.execute(ask, given).fetchall()


def began(state: Path, name: str) -> float:
    """Since when a part is on, by its own rows."""
    if own := _OWN.get(name):
        for (at,) in _look(state / own[0], f"SELECT min(at) FROM {own[1]}"):
            if at:
                return float(at)
    raise HarnessError("bench_no_since")


def _handed_in(state: Path, since: float) -> list[tuple[str, float, float, int]]:
    """Each piece of a thread of this machine that a reader has said yes to: from when to when it was worked on, and how often
    it came back before."""
    rows = _look(readings.store(state), "SELECT thread, unit, state, max(at, ended) FROM readings WHERE state IN ('go', 'fix') ORDER BY 4")  # fmt: skip
    noes, ended, found = defaultdict[tuple[str, str], int](int), dict[str, float](), list[tuple[str, float, float, int]]()  # fmt: skip
    for thread, unit, said, at in rows:
        if said == "fix":
            noes[thread, unit] += 1
            continue
        if at >= since:
            found.append((thread, ended.get(thread, 0.0), at, noes.pop((thread, unit), 0)))  # fmt: skip
        ended[thread] = at
    return found


def pieces(state: Path, name: str, since: float) -> list[Piece]:
    """The finished pieces since then. A part that counts pieces has them itself. For any other one they are those a reader has said yes
    to, with the tokens of their threads until then. T3 has them for every provider."""
    if (own := _OWN.get(name)) and own[2]:
        ask = f"SELECT piece, thread, project, tokens, rounds FROM {own[2]} WHERE ended >= ? AND tokens > 0"
        return [Piece(*row) for row in _look(state / own[0], ask, (since,))]
    found = _handed_in(state, since)
    if not found:
        return []
    ids = json.dumps(sorted({row[0] for row in found}))
    with t3_runs.table_reader(_COLUMNS, {}, functions=("coalesce", "json_extract", "json_valid")) as db:  # fmt: skip
        turns, projects = defaultdict[str, list[tuple[float, float]]](list), dict[str, str]()  # fmt: skip
        for thread, project, at, used in db.execute(_USED, (ids,)):
            turns[thread].append((when(at), used))
            projects[thread] = str(project or "no project")
    return [
        Piece(
            thread,
            thread,
            projects[thread],
            sum(used for at, used in turns[thread] if begin < at <= end),
            noes,
        )  # fmt: skip
        for thread, begin, end, noes in found
        if thread in projects
    ]


def halves_of(state: Path, name: str, since: float, done: Sequence[Piece] | None = None) -> list[Half]:  # fmt: skip
    """Objections for 100 answers, tokens for a finished piece, and pieces that came back, for each project and for all."""
    with store.writing(state) as db:
        said = db.execute("SELECT project, thread, kind = 'A' FROM moments WHERE kind <> '' AND at >= ?", (since,)).fetchall()  # fmt: skip
    done = pieces(state, name, since) if done is None else done
    counted: list[tuple[str, list[tuple[str, str, float]]]] = [
        ("objections for 100 answers", [(p, t, 100.0 * a) for p, t, a in said]),
        ("tokens for a finished piece", [(x.project, x.key, x.tokens) for x in done]),
        (
            "of 100 pieces came back",
            [(x.project, x.key, 100.0 * bool(x.rounds)) for x in done],
        ),  # fmt: skip
    ]
    found: list[Half] = []
    for what, rows in counted:
        for project in (*sorted({row[0] for row in rows}), "all"):
            by = defaultdict[str, list[tuple[float, float]]](list)
            for its, key, value in rows:
                if project in ("all", its):
                    by[key].append((value, 1.0))
            found.append(_half(what, project, name, by))
    return found
