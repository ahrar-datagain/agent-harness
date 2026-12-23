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
from typing import Any, NamedTuple

from harness_core import selection
from harness_core.roster_contract import WRITING_KINDS

NAMED = 3  # hand-ins and failures that are named


class Target(NamedTuple):
    instance: str
    model: str
    since: float  # its first sight here. What it did well before does not count
    # When a person allowed it again. What it did badly before is settled.
    allowed: float
    until: float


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
    # The same rule broken in two threads: the rule and the runs.
    broke: tuple[str, list[str]] | None = None
    # Two threads in which it did not start, and the run of another model between them.
    silent: tuple[str, str, str] | None = None
    unmarked: list[HandIn] = field(default_factory=list[HandIn])
    more: bool = False  # there are more of those
    # Runs that asked for it, of which nobody can tell who answered.
    unclear: bool = False
    # A run that it finished at any time, also before its trial.
    worked: str | None = None

    @property
    def sound(self) -> bool:
        """The rule may go back to it: it is known to work, and nothing speaks against it."""
        return bool(self.worked and not self.bad)

    @property
    def bad(self) -> str | None:
        """Why it plainly does not work here."""
        if self.silent:
            return "does_not_start"
        return "breaks_rules" if self.broke else None

    def facts(self) -> dict[str, Any]:
        """The runs that a decision rests on, for the step that records it."""
        found: dict[str, Any] = {"finished": self.finished, "clean": self.clean}
        if self.broke:
            found |= {"rule": self.broke[0], "broke": self.broke[1][:NAMED]}
        if self.silent:
            found |= {"silent": self.silent[:2], "worked": self.silent[2]}
        return found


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
    return f"""r.completed_at<={until}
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
    EXISTS(SELECT 1 FROM runs r INDEXED BY versions
      WHERE {_ASKED} AND coalesce(r.version,'')='' AND r.status='completed'
        AND {_counts("t.since")}),
    (SELECT r.run_id FROM runs r INDEXED BY versions
      WHERE {_OF} AND r.status='completed' AND {_counts("t.allowed")} LIMIT 1)
  FROM t"""
_BROKE = f"""{_GIVEN} SELECT t.instance,t.model,r.run_id,r.thread_id,r.broke
  FROM t CROSS JOIN runs r INDEXED BY broken
  WHERE {_OF} AND r.cause='model' AND {_BROKE_OF} AND {_counts("t.allowed")}
  ORDER BY r.completed_at,r.run_id"""
_SILENT = f"""{_GIVEN} SELECT t.instance,t.model,r.run_id,r.thread_id,
    coalesce(r.started_at,r.requested_at),r.completed_at
  FROM t CROSS JOIN runs r INDEXED BY versions
  WHERE {_NOBODY} AND r.status='failed' AND {_counts("t.allowed")}"""
# A run of another version of the same provider, wholly between two failures.
_WORKED = f"""SELECT c.key,(SELECT r.run_id FROM runs r INDEXED BY recent
    WHERE r.instance=c.value->>0 AND r.status='completed'
      AND r.version<>c.value->>1 AND r.answered<>'[]'
      AND r.completed_at>c.value->>2 AND r.completed_at<c.value->>3
      AND coalesce(r.started_at,r.requested_at)>c.value->>2
      AND {_counts("c.value->>2", "c.value->>3")} LIMIT 1)
  FROM json_each(?) c"""
# The last hand-in of each thread in which nobody marked one. A review is none.
_CODE = f"(%s.kind IS NULL OR %s.kind IN ({_KINDS}))"
_UNMARKED = f"""{_GIVEN} SELECT t.instance,t.model,
    (SELECT json_group_array(json_array(run_id,thread_id,kind)) FROM (
      SELECT r.run_id,r.thread_id,r.kind FROM runs r INDEXED BY versions
        WHERE {_OF} AND r.status='completed' AND r.parent_thread_id IS NOT NULL
          AND {_CODE % ("r", "r")} AND {_counts("t.since")}
          AND NOT EXISTS(SELECT 1 FROM runs m INDEXED BY adjacent
            WHERE m.thread_id=r.thread_id AND m.clean_of={_of(selection.CLEAN_OF, "m")})
          AND NOT EXISTS(SELECT 1 FROM runs m INDEXED BY adjacent
            WHERE m.thread_id=r.thread_id AND m.ordinal>r.ordinal
              AND m.answered=r.answered AND m.status='completed' AND {_CODE % ("m", "m")})
        ORDER BY r.completed_at DESC LIMIT {NAMED + 1}))
  FROM t"""

type Of = tuple[str, str]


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
    for i, m, *did, unclear, worked in db.execute(_DID, (given,)):
        finished, last, clean, returned = did
        answered[i, m] = last or 0
        found[i, m] = Evidence(
            finished, clean, returned, unclear=bool(unclear), worked=worked
        )
    broke: dict[Of, dict[str, dict[str, str]]] = {}
    for i, m, run, thread, rule in db.execute(_BROKE, (given,)):
        broke.setdefault((i, m), {}).setdefault(rule, {})[thread] = run
    for key, rules in broke.items():
        twice = sorted((r, list(t.values())) for r, t in rules.items() if len(t) > 1)
        found[key].broke = twice[0] if twice else None
    failed: dict[Of, list[Failure]] = {}
    for i, m, *run in db.execute(_SILENT, (given,)):
        failure = Failure(*run)
        if failure.ended > answered[i, m]:
            failed.setdefault((i, m), []).append(failure)
    pairs = [(key, pair) for key, runs in failed.items() for pair in _pairs(runs)]
    if pairs:
        asked = [(*key, a.ended, b.begun) for key, (a, b) in pairs]
        for at, worked in db.execute(_WORKED, (json.dumps(asked),)):
            key, (a, b) = pairs[int(at)]
            if worked and not found[key].silent:
                found[key].silent = (a.run, b.run, worked)
    return found


def _pairs(runs: list[Failure]) -> list[tuple[Failure, Failure]]:
    """Two failures in different threads, with everything between them that any two have.

    Threads that start in the same minute fail together when the provider's program is
    down, so a run of another model has to lie between two of them. The first failure and
    the last one enclose the most. If both are in one thread, one of them has to give way
    to the first or the last one of another thread.
    """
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


def kept(db: sqlite3.Connection, runs: Iterable[str]) -> set[str]:
    """Those of these runs that are still in the ledger, whether they count or not."""
    given = (json.dumps(list(runs)),)
    asked = "SELECT run_id FROM runs WHERE run_id IN (SELECT value FROM json_each(?))"
    return {run for (run,) in db.execute(asked, given)}


def unmarked(
    db: sqlite3.Connection, found: Mapping[Of, Evidence], targets: Iterable[Target]
) -> None:
    """Name the hand-ins that wait for a mark. Only asked where a clean one is missing."""
    given = list(targets)
    if not given:
        return
    for i, m, rows in db.execute(_UNMARKED, (json.dumps(given),)):
        named = [HandIn(*row) for row in json.loads(rows)]
        found[i, m].unmarked, found[i, m].more = named[:NAMED], len(named) > NAMED


def counts(
    db: sqlite3.Connection, targets: Iterable[Target]
) -> dict[Of, dict[str, int]]:
    """How much a version did. For whoever asks to see it, not for a decision."""
    wanted = list(targets)
    if not wanted:
        return {}
    given = json.dumps(wanted)
    judged = f"FROM runs r INDEXED BY hand_ins WHERE {_OF} AND {_CLEAN_OF} AND r.kind IN ({_KINDS}) AND {_counts('t.since')}"
    names = ("finished_count", "clean_count", "returned_count")
    rows = db.execute(
        f"""{_GIVEN} SELECT t.instance,t.model,
          (SELECT count(*) FROM runs r INDEXED BY versions
            WHERE {_OF} AND r.status='completed' AND {_counts("t.since")}),
          (SELECT count(*) {judged} AND r.clean=1),(SELECT count(*) {judged} AND r.clean=0)
          FROM t""",
        (given,),
    )
    return {(i, m): dict(zip(names, n, strict=True)) for i, m, *n in rows}
