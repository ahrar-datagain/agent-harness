"""What the recorded runs show about one version of a model.

One rule says which runs count, for what a version did well, for what it did badly and for
the run that both are compared with (`_counts`). A run is about a version only if it was
asked for exactly that version and nobody else answered. A judgment counts only while the
attempt, the names that answered and the judgment itself are what they were when somebody
gave it. Everything else counts for nothing and stops nothing.
"""

import json
import re
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import NamedTuple

from harness_core import selection
from harness_core.roster_contract import WRITING_KINDS

NAMED = 3  # hand-ins and failures that are named


type Of = tuple[str, str]
type Proof = tuple[str, str]  # a run, and what it was taken for


class Target(NamedTuple):
    instance: str
    model: str
    since: float  # its first sight here. What it did well before does not count
    # When a person took it back in. What it did badly before is forgiven.
    allowed: float
    until: float
    chosen: float = 0  # when a person chose it. They knew what it did badly before


class HandIn(NamedTuple):
    run: str
    thread: str
    kind: str | None


class Failure(NamedTuple):
    run: str
    thread: str
    begun: float
    ended: float


@dataclass
class Evidence:
    finished: str | None = None  # the last run that it finished
    clean: str | None = None  # a hand-in of written code that needed no correction
    returned: str | None = None  # one that did
    # Why it plainly does not work here: a rule of ours broken in two threads, or two threads
    # in which it did not start and a run of another model between them.
    bad: tuple[str, tuple[Proof, ...]] | None = None
    again: bool = False  # what it did since a person chose it is enough for that
    unmarked: list[HandIn] = field(default_factory=list[HandIn])
    more: bool = False  # there are more of those
    # Runs that asked for it, of which nobody can tell who answered.
    unclear: bool = False
    # The first run that it finished since anybody forgave it, and when that ended.
    worked: tuple[str, float] | None = None


_KINDS = ",".join(f"'{kind}'" for kind in WRITING_KINDS)
_GIVEN = """WITH t AS MATERIALIZED (SELECT value->>0 instance,value->>1 model,
  value->>2 since,value->>3 allowed,value->>4 until FROM json_each(?1))"""
# A run is about a version as it was settled when it was read in (`runs.version`). Either
# that version answered it, or nobody did.
_ASKED = "r.instance=t.instance AND r.configured_model=t.model COLLATE NOCASE"
_OF = f"{_ASKED} AND r.version=t.model AND r.answered<>'[]'"
_NOBODY = f"{_ASKED} AND r.version=t.model AND r.answered='[]'"


def _of(judgment: str, run: str) -> str:
    """The text of a judgment (`selection.CLEAN_OF`) for the columns of one run."""
    names = "attempt|answered|clean|kind|verdict|cause|broke"
    return re.sub(rf"\b({names})\b", rf"{run}.\1", judgment)


_CLEAN_OF = f"r.clean_of={_of(selection.CLEAN_OF, 'r')}"
_BROKE_OF = f"r.broke_of={_of(selection.BROKE_OF, 'r')}"


def _counts(since: str, until: str = "t.until") -> str:
    """The one rule for which runs count. A time in the future is no evidence, nor an end
    before the start, nor a run that T3 now shows otherwise than it was recorded."""
    # The second line says nothing new. It is there so that no index is read from its start.
    return f"""r.completed_at<={until} AND r.completed_at>={since}
    AND coalesce(r.started_at,r.requested_at) BETWEEN {since} AND r.completed_at
    AND r.run_id NOT IN (SELECT run_id FROM refused)"""


def _hand_in(clean: int) -> str:
    return f"""(SELECT r.run_id FROM runs r INDEXED BY hand_ins
      WHERE {_OF} AND r.clean={clean} AND {_CLEAN_OF} AND r.kind IN ({_KINDS})
        AND {_counts("t.since")} LIMIT 1)"""


_DID = f"""{_GIVEN} SELECT t.instance,t.model,
    (SELECT r.run_id FROM runs r INDEXED BY versions
      WHERE {_OF} AND r.status='completed' AND {_counts("t.since")}
      ORDER BY r.completed_at DESC LIMIT 1),
    (SELECT r.completed_at FROM runs r INDEXED BY versions
      WHERE {_OF} AND {_counts("t.allowed")} ORDER BY r.completed_at DESC LIMIT 1),
    {_hand_in(1)},{_hand_in(0)},
    (SELECT json_array(r.run_id,r.completed_at) FROM runs r INDEXED BY versions
      WHERE {_OF} AND r.status='completed' AND {_counts("t.allowed")}
      ORDER BY r.completed_at LIMIT 1)
  FROM t"""
_BROKE = f"""{_GIVEN} SELECT t.instance,t.model,r.run_id,r.thread_id,r.broke,r.completed_at
  FROM t CROSS JOIN runs r INDEXED BY broken
  WHERE {_OF} AND r.cause='model' AND {_BROKE_OF} AND {_counts("t.allowed")}
  ORDER BY r.completed_at,r.run_id"""
_SILENT = f"""{_GIVEN} SELECT t.instance,t.model,r.run_id,r.thread_id,
    coalesce(r.started_at,r.requested_at),r.completed_at
  FROM t CROSS JOIN runs r INDEXED BY silent
  WHERE {_NOBODY} AND r.status='failed' AND {_counts("t.allowed")}"""
# A run of another version of the same provider, wholly between two failures.
_WORKED = f"""SELECT c.key,(SELECT r.run_id FROM runs r INDEXED BY recent
    WHERE r.instance=c.value->>0 AND r.status='completed'
      AND r.version NOT IN ('',c.value->>1) AND r.answered<>'[]'
      AND r.completed_at>c.value->>2 AND r.completed_at<c.value->>3
      AND coalesce(r.started_at,r.requested_at)>c.value->>2
      AND {_counts("c.value->>2", "c.value->>3")} LIMIT 1)
  FROM json_each(?) c"""


def _unclear(version: str) -> str:
    return f"""EXISTS(SELECT 1 FROM runs r INDEXED BY versions
      WHERE {_ASKED} AND r.version {version} AND r.status='completed' AND {_counts("t.since")})"""


# The last hand-in of each thread in which nobody marked one. A review is none, and a mark
# without the kind of work says nothing about writing.
_CODE = f"(%s.kind IS NULL OR %s.kind IN ({_KINDS}))"
_UNMARKED = f"""{_GIVEN} SELECT t.instance,t.model,
    (SELECT json_group_array(json_array(run_id,thread_id,kind)) FROM (
      SELECT r.run_id,r.thread_id,r.kind FROM runs r INDEXED BY versions
        WHERE {_OF} AND r.status='completed' AND r.parent_thread_id IS NOT NULL
          AND {_CODE % ("r", "r")} AND {_counts("t.since")}
          AND NOT EXISTS(SELECT 1 FROM runs m INDEXED BY adjacent
            WHERE m.thread_id=r.thread_id AND m.kind IS NOT NULL
              AND m.clean_of={_of(selection.CLEAN_OF, "m")})
          AND NOT EXISTS(SELECT 1 FROM runs m INDEXED BY adjacent
            WHERE m.thread_id=r.thread_id AND m.ordinal>r.ordinal
              AND m.answered=r.answered AND m.status='completed' AND {_CODE % ("m", "m")})
        ORDER BY r.completed_at DESC LIMIT {NAMED + 1})),
    {_unclear("IS NULL")} OR {_unclear("=''")}
  FROM t"""


def read(db: sqlite3.Connection, targets: Iterable[Target]) -> dict[Of, Evidence]:
    """The evidence of each version, in at most four statements whatever their number.

    The caller has made sure that the ledger follows the rules of this build, so its
    columns, indexes and refusals are there.
    """
    wanted = {(t.instance, t.model): t for t in targets}
    found = {key: Evidence() for key in wanted}
    if not found:
        return found
    given = json.dumps(list(wanted.values()))
    answered: dict[Of, float] = {}
    for i, m, finished, last, clean, returned, worked in db.execute(_DID, (given,)):
        answered[i, m] = last or 0
        first = tuple(json.loads(worked)) if worked else None
        found[i, m] = Evidence(finished, clean, returned, worked=first)

    def fails(key: Of, again: bool, why: str, *shown: Proof) -> None:
        of = found[key]
        if not of.bad or (again and not of.again):
            of.bad, of.again = (why, shown), again

    broke: dict[Of, list[tuple[str, str, str, float]]] = {}
    for i, m, *row in db.execute(_BROKE, (given,)):
        run, thread, rule, ended = row
        broke.setdefault((i, m), []).append((run, thread, rule, ended))
    for key, rows in broke.items():
        for after in _times(wanted[key]):
            rules: dict[str, dict[str, str]] = {}
            for run, thread, rule, ended in rows:
                if ended > after:
                    rules.setdefault(rule, {})[thread] = run
            twice = sorted((r, [*t.values()]) for r, t in rules.items() if len(t) > 1)
            for rule, runs in twice[:1]:
                fails(
                    key,
                    after > 0,
                    "breaks_rules",
                    *((r, f"broke {rule}") for r in runs[:2]),
                )
    failed: dict[Of, list[Failure]] = {}
    for i, m, *run in db.execute(_SILENT, (given,)):
        failure = Failure(*run)
        if failure.ended > answered[i, m]:
            failed.setdefault((i, m), []).append(failure)
    pairs = [
        (key, after > 0, pair)
        for key, runs in failed.items()
        for after in _times(wanted[key])
        for pair in _pairs([f for f in runs if f.ended > after])
    ]
    if pairs:
        asked = [(*key, a.ended, b.begun) for key, _, (a, b) in pairs]
        for at, worked in db.execute(_WORKED, (json.dumps(asked),)):
            key, again, (a, b) = pairs[int(at)]
            if worked:
                shown = (a.run, "silent"), (b.run, "silent"), (worked, "other")
                fails(key, again, "does_not_start", *shown)
    return found


def _times(of: Target) -> list[float]:
    """From when on its failures are counted: since a person chose it, and all of them."""
    return [of.chosen, 0] if of.chosen else [0]


def _pairs(runs: list[Failure]) -> list[tuple[Failure, Failure]]:
    """Two failures in different threads, with everything between them that any two have.

    Threads that start in the same minute fail together when the provider's program is
    down, so a run of another model has to lie between two of them. The first failure and
    the last one enclose the most. If both are in one thread, one of them has to give way
    to the first or the last one of another thread.
    """
    if not runs:
        return []
    first, last = min(runs, key=lambda f: f.ended), max(runs, key=lambda f: f.begun)
    if first.thread != last.thread:
        return [(first, last)]
    others = [f for f in runs if f.thread != first.thread]
    if not others:
        return []
    return [
        (first, max(others, key=lambda f: f.begun)),
        (min(others, key=lambda f: f.ended), last),
    ]


_SHOWS = f"""CASE t.shows WHEN 'finished' THEN {_OF} AND r.status='completed'
  WHEN 'clean' THEN {_OF} AND r.clean=1 AND {_CLEAN_OF} AND r.kind IN ({_KINDS})
  WHEN 'silent' THEN {_NOBODY} AND r.status='failed'
  WHEN 'other' THEN r.status='completed' AND r.version NOT IN ('',t.model) AND r.answered<>'[]'
  ELSE {_OF} AND r.cause='model' AND {_BROKE_OF} AND t.shows='broke '||r.broke END"""


def fallen(
    db: sqlite3.Connection, taken: Iterable[tuple[str, str, Proof]]
) -> set[tuple[str, str, Proof]]:
    """Which runs no longer show what they were taken for. Each is asked itself, whatever the
    clock says. One that is gone or that waits to run again cannot be asked, so it says
    nothing. What we hold of one that T3 now shows as another run is still what it did."""
    given = [(instance, model, *proof) for instance, model, proof in taken]
    if not given:
        return set()
    rows = db.execute(
        f"""WITH t AS MATERIALIZED (SELECT value->>0 instance,value->>1 model,value->>2 run,
          value->>3 shows FROM json_each(?))
        SELECT t.* FROM t JOIN runs r ON r.run_id=t.run WHERE r.completed_at IS NOT NULL
          AND NOT coalesce({_SHOWS},0)""",
        (json.dumps(given),),
    )
    return {(instance, model, (run, shows)) for instance, model, run, shows in rows}


def asked(db: sqlite3.Connection, models: Iterable[tuple[str, str, str]]) -> set[Of]:
    """The lines of those versions that were ever asked for here, also if nobody answered."""
    rows = db.execute(
        # With DISTINCT, SQLite reads every run of a version whose line it has found before.
        """SELECT c.value->>0,c.value->>1 FROM json_each(?) c WHERE EXISTS(
          SELECT 1 FROM runs WHERE instance=c.value->>0
            AND configured_model=c.value->>2 COLLATE NOCASE)""",
        (json.dumps(list(models)),),
    )
    return {(instance, line) for instance, line in rows}


def newest_end(db: sqlite3.Connection, instance: str, model: str) -> float:
    """When the last run on a version ended, whatever T3 shows of it now."""
    asked = "SELECT max(completed_at) FROM runs WHERE instance=? AND configured_model=? COLLATE NOCASE"
    return db.execute(asked, (instance, model)).fetchone()[0] or 0


def unmarked(
    db: sqlite3.Connection, found: Mapping[Of, Evidence], targets: Iterable[Target]
) -> None:
    """Name the hand-ins that wait for a mark, and say whether nobody can tell who answered
    some of the runs. Only asked for what is on trial and lacks something."""
    given = list(targets)
    if not given:
        return
    for i, m, rows, unclear in db.execute(_UNMARKED, (json.dumps(given),)):
        found[i, m].unclear = bool(unclear)
        named = [HandIn(*row) for row in json.loads(rows)]
        found[i, m].unmarked, found[i, m].more = named[:NAMED], len(named) > NAMED
