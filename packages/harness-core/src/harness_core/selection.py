"""One private host ledger. Only people supply judgments."""

import json
import os
import re
import secrets
import sqlite3
import stat
import time
from collections.abc import Generator, Sequence
from contextlib import closing, contextmanager
from datetime import datetime
from itertools import batched, zip_longest
from pathlib import Path
from typing import Any

from harness_core import catalog, files, paths, selection_facts, t3_runs
from harness_core.errors import HarnessError
from harness_core.roster_contract import KINDS, REASONS, WRITING_KINDS

DAY = 86400
STOP_DAYS = 14
QUALITY_DAYS = 90
RETENTION_DAYS = 180
MAX_SYNC_AGE = DAY
# How long after the end of a run all of its steps are there for sure. T3 deletes those of a
# subagent once its thread has not changed for two days (`SUBAGENT_IDLE_DAYS` in its
# StepRetention.ts), and those of any other thread after 30. The end of a run changes it.
STEPS_KEPT_DAYS = 2
MAX_ROWS = 50_000
PAGE_SIZE = 1000
VERDICTS = ("helpful", "partial", "letdown", "rejected")
CAUSES = ("model", "brief", "environment", "limit", "filter")

_SCHEMA = """
CREATE TABLE state(
 id INTEGER PRIMARY KEY CHECK(id=1),salt BLOB NOT NULL, host TEXT NOT NULL,
 floor REAL NOT NULL, high INTEGER, before INTEGER NOT NULL DEFAULT 0,
 refresh INTEGER NOT NULL DEFAULT 0, pending INTEGER NOT NULL DEFAULT 1,
 migration INTEGER, synced REAL, retired_at REAL NOT NULL DEFAULT 0,
 retired_key TEXT NOT NULL DEFAULT '', rows_not_accepted INTEGER NOT NULL DEFAULT 0,
 stop_rules TEXT NOT NULL DEFAULT '',complete REAL
) STRICT;
CREATE TABLE runs(
 run_id TEXT PRIMARY KEY,thread_id TEXT NOT NULL,ordinal INTEGER NOT NULL,
 parent_thread_id TEXT,workspace_hash TEXT,instance TEXT NOT NULL,
 configured_model TEXT NOT NULL,executed_model TEXT,line TEXT,effort TEXT,
 requested_at REAL NOT NULL,started_at REAL,completed_at REAL,status TEXT NOT NULL,
 stop_class TEXT,switched INTEGER,source TEXT NOT NULL,
 kind TEXT,recommended TEXT,reason TEXT,handback_at REAL,clean INTEGER,
 closed_by TEXT,rounds INTEGER,critical INTEGER,high INTEGER,medium INTEGER,low INTEGER,
 verdict TEXT,cause TEXT,verify_clean INTEGER,
 attempt TEXT,answered TEXT,version TEXT,clean_of TEXT,broke TEXT,broke_of TEXT
) STRICT;
CREATE INDEX adjacent ON runs(thread_id,ordinal);
CREATE INDEX recent ON runs(completed_at,run_id);
CREATE INDEX pending ON runs(run_id) WHERE stop_class IS NULL OR completed_at IS NULL;
CREATE INDEX handbacks ON runs(handback_at);
CREATE TABLE monthly(
 month TEXT, instance TEXT,line TEXT,kind TEXT,
 runs INTEGER,rate_limit INTEGER,content_filter INTEGER,transport INTEGER,
 switched INTEGER,switch_total INTEGER,verify_clean INTEGER,verify_total INTEGER,
 helpful INTEGER,partial INTEGER,letdown INTEGER,rejected INTEGER,
 clean INTEGER,handbacks INTEGER,rounds INTEGER,landed INTEGER,
 critical INTEGER,high INTEGER,medium INTEGER,low INTEGER,assessed INTEGER,
 PRIMARY KEY(month,instance,line,kind)
) STRICT;
PRAGMA user_version=1;
"""


# What a version did, and what was said about it. Every session start asks for both.
INDEXES = (
    (
        "versions",
        "instance,configured_model COLLATE NOCASE,version,completed_at,status,parent_thread_id",
        "",
    ),
    (
        "hand_ins",
        "instance,configured_model COLLATE NOCASE,clean",
        " WHERE clean_of IS NOT NULL",
    ),
    (
        "broken",
        "instance,configured_model COLLATE NOCASE",
        " WHERE broke_of IS NOT NULL",
    ),
    (
        "silent",
        "instance,configured_model COLLATE NOCASE,completed_at",
        " WHERE answered='[]' AND status='failed'",
    ),
    ("lines", "instance,line,completed_at", ""),
)
# Added to a ledger from before them by the first write.
_ADDED = ("attempt", "answered", "version", "clean_of", "broke", "broke_of")
# The version that a run is about: the one it was asked for, if that alone answered, or if
# T3 holds a failure and shows that nobody did. Else nothing. One addition to a name is
# known: Antigravity puts the effort of the run at its end, in all 774 answered runs of
# December 2026. If T3 lists a model that is called so itself, either of the two can have
# answered. Then the version is an empty text, for good. Without a list nobody knows that, and
# it stays open until the run is read in again.
_LONGER = "lower(i.configured_model||'-'||i.effort)"
_VERSION = f"""CASE WHEN i.answered IN ('[]',json_array(lower(i.configured_model)))
  THEN lower(i.configured_model)
  WHEN i.answered=json_array({_LONGER}) AND i.instance IN (SELECT key FROM json_each(?1))
  THEN CASE WHEN EXISTS(SELECT 1 FROM json_each(?1) k,json_each(k.value) own
      WHERE k.key=i.instance AND own.value={_LONGER})
    THEN '' ELSE lower(i.configured_model) END END"""
# It is settled when the run is read in. Reading an unchanged run again changes nothing,
# whatever T3 lists then.
_SETTLED = """CASE WHEN (runs.answered,runs.configured_model,runs.effort)
    IS (excluded.answered,excluded.configured_model,excluded.effort)
  THEN coalesce(runs.version,excluded.version) ELSE excluded.version END"""
# What each judgment was about: the attempt, who answered it as T3 gave the names, the
# judgment itself, and for a hand-in the kind of work. It counts only while all of that is
# as it was. Writing one judgment never touches the other, and an older harness that
# overwrites one leaves its text behind.
CLEAN_OF = "coalesce(attempt,'')||' '||answered||' '||clean||' '||coalesce(kind,'')"
BROKE_OF = "coalesce(attempt,'')||' '||answered||' '||verdict||' '||cause||' '||broke"
_RULE = re.compile(r"[a-z][a-z0-9_]{1,39}")


def now_seconds() -> float:
    return time.time()


def elapsed() -> float:
    return time.monotonic()


def db_path() -> Path:
    return paths.resolve().state / "selection.sqlite3"


def _safe(path: Path) -> os.stat_result:
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_nlink != 1
        or stat.S_IMODE(info.st_mode) & ~0o600
    ):
        raise HarnessError("selection_unsafe")
    return info


def require_writable() -> None:
    if not files.may_write(db_path()):
        raise HarnessError("selection_readonly")


@contextmanager
def store(
    *, write: bool = False, create: bool = False, wait: float = 2, binding: bool = False
) -> Generator[sqlite3.Connection]:
    """One transaction. `wait` is how long another session may keep this one waiting."""
    path = db_path()
    if write:
        require_writable()
    try:
        if create:
            files.ensure_private_dir(path.parent)
            os.close(files.open_private_append(path))
        info = _safe(path)
        with closing(
            sqlite3.connect(
                path.as_uri() + ("?mode=rw" if write else "?mode=ro"),
                uri=True,
                timeout=wait,
                isolation_level=None,
            )
            if write or binding
            else files.open_sqlite(path, timeout=wait, isolation_level=None)
        ) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            if create:
                files.share_sqlite(db)
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if (
                version == 0
                and not db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone()
            ):
                if not create:
                    # Somebody began to create it and did not get to the end.
                    raise HarnessError("selection_missing")
                # executescript would commit the writer lock before initializing.
                for statement in _SCHEMA.strip().rstrip(";").split(";"):
                    # harness: allow-loop-io fixed first-use schema only
                    db.execute(statement)
            elif version != 1:
                raise HarnessError("selection_schema")
            if write and not binding:
                _add_columns(db)
            if binding and not os.path.samestat(info, _safe(path)):
                raise HarnessError("selection_changed")
            stamp = (
                db.execute("PRAGMA data_version").fetchone()[0]
                if binding and not write
                else None
            )
            yield db
            if binding and not os.path.samestat(info, _safe(path)):
                raise HarnessError("selection_changed")
            db.execute("COMMIT")
            if (
                stamp is not None
                and db.execute("PRAGMA data_version").fetchone()[0] != stamp
            ):
                raise HarnessError("selection_changed")
    except FileNotFoundError:
        raise HarnessError("selection_missing") from None
    except (sqlite3.Error, OSError, OverflowError) as exc:
        locked = getattr(exc, "sqlite_errorcode", 0) in (
            sqlite3.SQLITE_BUSY,
            sqlite3.SQLITE_LOCKED,
        )
        raise HarnessError(
            "selection_locked" if locked else "selection_unreadable"
        ) from None


def _add_columns(db: sqlite3.Connection) -> None:
    known = {row[1] for row in db.execute("PRAGMA table_info(runs)")}
    for name in _ADDED:
        if name not in known:
            # harness: allow-loop-io six fixed columns, once in the life of a ledger
            db.execute(f"ALTER TABLE runs ADD COLUMN {name} TEXT")


_HANDS = """
 coalesce(sum(clean),0) clean,count(clean) handbacks,
 coalesce(sum(rounds),0) rounds,count(rounds) landed,
 coalesce(sum(critical),0) critical,coalesce(sum(high),0) high,
 coalesce(sum(medium),0) medium,coalesce(sum(low),0) low,count(high) assessed
"""
_STOPS = """
 count(*) runs,sum(stop_class='rate_limit') rate_limit,
 sum(stop_class='content_filter') content_filter,sum(stop_class='transport') transport,
 coalesce(sum(switched),0) switched,count(switched) switch_total
"""
_QUALITY = """
 coalesce(sum(verify_clean),0) verify_clean,count(verify_clean) verify_total,
 count(*) FILTER(WHERE verdict='helpful' AND cause='model') helpful,
 count(*) FILTER(WHERE verdict='partial' AND cause='model') partial,
 count(*) FILTER(WHERE verdict='letdown' AND cause='model') letdown,
 count(*) FILTER(WHERE verdict='rejected' AND cause='model') rejected
"""


def _prune(db: sqlite3.Connection, now: float, size: int) -> int:
    count = db.execute("SELECT count(*) FROM runs").fetchone()[0]
    db.execute(
        """CREATE TEMP TABLE expired AS
        SELECT run_id FROM (SELECT run_id FROM runs INDEXED BY recent
         WHERE completed_at<? AND stop_class IS NOT NULL ORDER BY completed_at,run_id LIMIT ?)
        UNION SELECT run_id FROM (SELECT run_id FROM runs INDEXED BY recent
         WHERE completed_at IS NOT NULL AND stop_class IS NOT NULL ORDER BY completed_at,run_id LIMIT ?)""",
        (now - RETENTION_DAYS * DAY, size, min(size, max(0, count - MAX_ROWS))),
    )
    fields = "runs rate_limit content_filter transport switched switch_total verify_clean verify_total helpful partial letdown rejected clean handbacks rounds landed critical high medium low assessed"
    sums = ",".join(f"{key}={key}+excluded.{key}" for key in fields.split())
    db.execute(f"""INSERT INTO monthly
        SELECT strftime('%Y-%m',completed_at,'unixepoch'),instance,coalesce(line,''),coalesce(kind,''),
         {_STOPS},{_QUALITY},{_HANDS}
         FROM runs WHERE run_id IN expired GROUP BY 1,2,3,4
         ON CONFLICT DO UPDATE SET {sums}""")
    db.execute("""UPDATE state SET (retired_at,retired_key)=(SELECT completed_at,run_id
      FROM runs WHERE run_id IN expired ORDER BY completed_at DESC,run_id DESC LIMIT 1)
      WHERE EXISTS(SELECT 1 FROM expired)""")
    if _has(db, "run_facts"):
        db.execute("DELETE FROM run_facts WHERE run_id IN expired")
    db.execute("DELETE FROM ended WHERE run_id IN expired")
    return db.execute("DELETE FROM runs WHERE run_id IN expired").rowcount


def _other_time(column: str) -> str:
    # Two builds of SQLite may read the last digit of one time differently.
    return f"coalesce(abs(i.{column}-r.{column})>0.0005,i.{column} IS NOT r.{column})"


def _note_ends(db: sqlite3.Connection) -> None:
    """Which runs have ended once, also where T3 has them waiting again and the end has left their row.

    An older build noted nothing. What somebody recorded about a run by a command that takes only one that has ended
    tells it for those. A check or a review does not: it can come while its run goes on.
    """
    if _has(db, "ended"):
        return
    db.execute("CREATE TABLE ended(run_id TEXT PRIMARY KEY) STRICT,WITHOUT ROWID")
    db.execute("""INSERT INTO ended SELECT run_id FROM runs
        WHERE started_at IS NOT NULL AND completed_at IS NULL
          AND coalesce(kind,recommended,handback_at,verdict,closed_by) IS NOT NULL""")


def _merge(
    db: sqlite3.Connection,
    rows: list[tuple[Any, ...]],
    source: str,
    rejected: Sequence[tuple[str | None, str | None, int | None]] = (),
) -> bool:
    """Store accepted rows. Say whether any of them is no longer the recorded run."""
    db.execute(
        """CREATE TEMP TABLE incoming AS SELECT
       value->>0 run_id,value->>1 thread_id,value->>2 ordinal,value->>3 parent_thread_id,
       value->>4 workspace_hash,value->>5 instance,value->>6 configured_model,value->>7 executed_model,
       value->>8 line,value->>9 effort,value->>10 requested_at,value->>11 started_at,
       value->>12 completed_at,value->>13 status,value->>14 stop_class,value->>15 answered,value->>16 attempt
       FROM json_each(?) ORDER BY key""",
        (json.dumps(rows, separators=(",", ":")),),
    )
    # A run belongs to one thread and was asked for once. One that started and
    # ended keeps its place, its start and what it was asked to run on, also
    # while T3 has it waiting again: evidence about it may still be on its way
    # here. Until then T3 may change those: it settles the place of a waiting
    # run when the run starts, begins a running one anew on another model, and
    # puts a message that never reached the provider back into the queue when
    # it restarts, without its start. Any other difference means that the ID
    # now stands for something else. A run that can no longer be read shows
    # nothing at all. Keep what was recorded then, and store the rest of the
    # page.
    _note_ends(db)
    db.execute(
        f"""CREATE TEMP TABLE moved AS WITH found AS (
         SELECT run_id,thread_id,ordinal,rowid came,1 whole,requested_at,started_at,instance,configured_model
           FROM incoming UNION ALL
         SELECT value->>0,value->>1,value->>2,NULL,0,NULL,NULL,NULL,NULL FROM json_each(?)),
       pairs AS (
         SELECT r.run_id,r.thread_id,r.ordinal,i.thread_id found_thread,i.ordinal found_ordinal,came,
           r.started_at IS NOT NULL AND r.completed_at IS NOT NULL
             OR r.run_id IN (SELECT run_id FROM ended) ran,
           i.thread_id IS NOT r.thread_id thread,i.ordinal IS NOT r.ordinal place,
           whole AND {_other_time("requested_at")} request,
           whole AND {_other_time("started_at")} start,
           whole AND (i.instance,i.configured_model) IS NOT (r.instance,r.configured_model) model,
           NOT whole unread
         FROM found i JOIN runs r USING(run_id))
       SELECT run_id,thread_id,ordinal,found_thread,found_ordinal,came,
         rtrim(iif(thread,'thread,','')||iif(ran AND place,'place,','')||iif(request,'request time,','')
           ||iif(ran AND start,'start,','')||iif(ran AND model,'model,','')
           ||iif(ran AND unread AND NOT thread AND NOT place,'unreadable,',''),',') differs,
         thread OR request OR ran AND (place OR start OR model OR unread) swapped
       FROM pairs WHERE thread OR place OR request OR ran AND (start OR model OR unread)""",
        (json.dumps(rejected),),
    )
    swapped = db.execute("SELECT 1 FROM moved WHERE swapped LIMIT 1").fetchone()
    if swapped:
        db.execute(
            "DELETE FROM incoming WHERE rowid IN (SELECT came FROM moved WHERE swapped)"
        )
    # A page can bring a run twice: as T3 returned it, and after that as it is stored here,
    # to be read again (`_stored`). The stored one counts only where T3's was refused, could
    # not be read or did not come.
    db.execute(
        "DELETE FROM incoming WHERE rowid NOT IN (SELECT min(rowid) FROM incoming GROUP BY run_id)"
    )
    # T3 deletes old steps, and those can be all that showed that a model did something. So
    # that nobody answered counts only if the first reading after the end found it, while
    # every step was still there. A later one changes nothing about who answered. If that was
    # another attempt, or a build that did not look, nobody can tell.
    db.execute(
        """UPDATE incoming SET (executed_model,line,answered)=(
          SELECT executed_model,line,answered FROM runs r
          WHERE r.run_id=incoming.run_id AND r.attempt IS incoming.attempt)
        WHERE answered='[]' AND NOT coalesce((SELECT r.answered IS '[]'
              AND (r.attempt IS incoming.attempt OR incoming.completed_at>=?1)
            FROM runs r WHERE r.run_id=incoming.run_id AND r.completed_at IS NOT NULL),
          completed_at>=?1,0)""",
        (now_seconds() - STEPS_KEPT_DAYS * DAY,),
    )
    # The end leaves the row of a run that waits again. That it had one is kept.
    db.execute(
        """INSERT OR IGNORE INTO ended SELECT run_id FROM incoming i JOIN runs r USING(run_id)
        WHERE i.completed_at IS NULL AND r.started_at IS NOT NULL AND r.completed_at IS NOT NULL"""
    )
    db.execute(
        f"""INSERT INTO runs(run_id,thread_id,ordinal,parent_thread_id,workspace_hash,instance,
         configured_model,executed_model,line,effort,requested_at,started_at,completed_at,status,stop_class,answered,attempt,version,source)
       SELECT i.*,{_VERSION},?2 FROM incoming i CROSS JOIN state s
       WHERE completed_at IS NULL OR (completed_at,run_id)>(s.retired_at,s.retired_key)
       ON CONFLICT(run_id) DO UPDATE SET ordinal=excluded.ordinal,
         parent_thread_id=coalesce(excluded.parent_thread_id,runs.parent_thread_id),
         workspace_hash=coalesce(excluded.workspace_hash,runs.workspace_hash),
         instance=excluded.instance,configured_model=excluded.configured_model,
         executed_model=excluded.executed_model,line=excluded.line,effort=excluded.effort,
         started_at=excluded.started_at,completed_at=excluded.completed_at,
         status=excluded.status,stop_class=excluded.stop_class,answered=excluded.answered,attempt=excluded.attempt,
         version={_SETTLED}
       WHERE (runs.ordinal,runs.instance,runs.configured_model,runs.executed_model,runs.line,runs.effort,runs.started_at,runs.completed_at,
              runs.status,runs.stop_class,runs.answered,runs.attempt,runs.version,runs.parent_thread_id,runs.workspace_hash) IS NOT
             (excluded.ordinal,excluded.instance,excluded.configured_model,excluded.executed_model,excluded.line,excluded.effort,excluded.started_at,
              excluded.completed_at,excluded.status,excluded.stop_class,excluded.answered,excluded.attempt,{_SETTLED},excluded.parent_thread_id,excluded.workspace_hash)""",
        (json.dumps(catalog.Catalog().effort_adders), source),
    )
    # Neighbor seeks touch only changed runs and their immediate predecessors.
    db.execute("""WITH affected(id) AS (
        SELECT run_id FROM incoming UNION
        SELECT (SELECT p.run_id FROM runs p WHERE p.thread_id=i.thread_id AND p.ordinal<i.ordinal
                ORDER BY p.ordinal DESC LIMIT 1)
          FROM (SELECT thread_id,ordinal FROM incoming UNION SELECT thread_id,ordinal FROM moved) i),
      changes AS MATERIALIZED (
        SELECT r.run_id,(SELECT r.executed_model<>n.executed_model FROM runs n
          WHERE n.thread_id=r.thread_id AND n.ordinal>r.ordinal ORDER BY n.ordinal LIMIT 1) flag
        FROM runs r WHERE r.run_id IN affected)
      UPDATE runs SET switched=c.flag FROM changes c
      WHERE runs.run_id=c.run_id AND runs.switched IS NOT c.flag""")
    return swapped is not None


def _record_refused(db: sqlite3.Connection, now: float) -> None:
    """A refusal stands until T3 returns the run as recorded, or the record expires."""
    db.execute("""DELETE FROM refused WHERE run_id IN (SELECT run_id FROM incoming)
        OR run_id NOT IN (SELECT run_id FROM runs)""")
    db.execute(
        """INSERT OR REPLACE INTO refused
        SELECT run_id,found_thread,found_ordinal,differs,? FROM moved WHERE swapped""",
        (now,),
    )


def _has(db: sqlite3.Connection, table: str) -> bool:
    return bool(
        db.execute("SELECT 1 FROM sqlite_schema WHERE name=?", (table,)).fetchone()
    )


def _refused(db: sqlite3.Connection) -> dict[str, Any]:
    """Every refusal is counted, the latest few are named. IDs and numbers only."""
    rows = (
        db.execute("""SELECT r.run_id,r.thread_id,r.ordinal,f.found_thread,f.found_ordinal,
          f.differs,count(*) OVER () FROM refused f JOIN runs r USING(run_id)
          ORDER BY f.seen DESC,r.run_id LIMIT 5""").fetchall()
        if _has(db, "refused")
        else []
    )
    return {
        "count": rows[0][6] if rows else 0,
        "runs": [
            {
                "run_id": run,
                "stored": {"thread_id": thread, "ordinal": ordinal},
                "found": {"thread_id": found, "ordinal": place},
                "differs": differs.split(","),
            }
            for run, thread, ordinal, found, place, differs, _ in rows
        ],
    }


def _unrecorded(db: sqlite3.Connection, start: float, end: float) -> int:
    return db.execute(
        """SELECT count(*) FROM (
      SELECT thread_id FROM runs WHERE parent_thread_id IS NOT NULL AND stop_class IS NOT NULL
        AND completed_at BETWEEN ? AND ? GROUP BY thread_id
        HAVING count(kind)=0 AND count(clean)=0 AND count(verdict)=0)""",
        (start, end),
    ).fetchone()[0]


# Which hand-ins count, the same for those that are there and for those that are missing.
# T3 can begin a running run anew on another model. So one belongs to the attempt that it
# was joined to. Its time has whole seconds, so in the second in which an attempt began
# nobody can tell whose it was.
_HANDED = """f.signal='submit' AND f.attempt IS o.attempt
  AND f.stamp>CAST(o.started_at AS INTEGER) AND f.stamp BETWEEN ?1 AND ?2"""


def _first_hand_ins(
    db: sqlite3.Connection, start: float, end: float
) -> list[dict[str, Any]]:
    """What came of the first hand-in of each unit, by model line. It stands beside the marks of the lead."""
    if "attempt" not in selection_facts.columns(db):
        return []
    rows = db.execute(
        f"""SELECT o.instance,o.line,o.kind,count(*) FILTER(WHERE f.ok=1) accepted,
          count(*) FILTER(WHERE f.ok=0) returned,count(*) FILTER(WHERE f.ok IS NULL) unknown,
          group_concat(DISTINCT f.verdict) FILTER(WHERE f.ok IS NOT 1) reasons
          FROM run_facts f JOIN runs o USING(run_id) WHERE {_HANDED}
          GROUP BY o.instance,o.line,o.kind ORDER BY o.instance,o.line,o.kind""",
        (start, end),
    )
    return [dict(row) for row in rows]


def _without_hand_in(db: sqlite3.Connection, start: float, end: float) -> int:
    """Threads that were given writing and handed nothing in, so that a small number above is seen as small."""
    handed = (
        "AND NOT EXISTS(SELECT 1 FROM run_facts f JOIN runs o USING(run_id) "
        f"WHERE o.thread_id=r.thread_id AND {_HANDED})"
        if "attempt" in selection_facts.columns(db)
        else ""
    )
    kinds = ",".join(f"'{kind}'" for kind in WRITING_KINDS)
    return db.execute(
        f"""SELECT count(DISTINCT thread_id) FROM runs r
          WHERE completed_at BETWEEN ?1 AND ?2 AND status='completed' AND kind IN ({kinds}) {handed}""",
        (start, end),
    ).fetchone()[0]


def _mark(rules: str, synced: float | None, *, pending: bool = False) -> str:
    """Name the rules every stored run follows, as of the sync that says so.

    A build from before these marks updates the time and leaves the mark. The
    two then no longer match, and the next sync rechecks what that build wrote.
    """
    when = None if synced is None else float(synced)
    return f"{'pending:' if pending else ''}{rules}:{when!r}"


def _follows_rules(state: sqlite3.Row) -> bool:
    return dict(state).get("stop_rules") == _mark(
        t3_runs.run_rules_version(), state["synced"]
    )


_RECORDED = """SELECT run_id,thread_id,ordinal,parent_thread_id,workspace_hash,instance,
          configured_model,executed_model,line,effort,requested_at,started_at,
          completed_at,status,stop_class,answered,attempt FROM runs"""


def _stored(db: sqlite3.Connection, runs: list[str]) -> list[tuple[Any, ...]]:
    """Recheck runs from the names kept here, for those of which T3 says nothing that counts (`_merge`)."""
    rows = db.execute(
        _RECORDED
        + " WHERE run_id IN (SELECT value FROM json_each(?)) AND line IS NOT NULL",
        (json.dumps(runs),),
    )
    # A run without a line stays without one. The list that said so is gone.
    return [
        (*row[:7], *catalog.credited(row[6], row[7]), *row[9:])
        for row in map(tuple, rows)
    ]


def _whole(db: sqlite3.Connection, now: float) -> sqlite3.Row:
    """Require the evidence itself. A recent sync is neither necessary nor sufficient."""
    if db.execute(
        "SELECT 1 FROM sqlite_schema WHERE type IN ('trigger','view')"
    ).fetchone():
        raise HarnessError("selection_schema")
    state = _ready(db)
    if (
        not {"complete", "stop_rules", "rows_not_accepted"} <= set(state.keys())
        or not set(_ADDED) <= {r[1] for r in db.execute("PRAGMA table_info(runs)")}
        or not _has(db, "ended")
        or not _has(db, "refused")
    ):
        raise HarnessError("selection_schema")
    if not _follows_rules(state):
        raise HarnessError("selection_rules_changed")
    if (
        not state["synced"]
        or not 0 < state["floor"] <= state["synced"] <= now
        or state["complete"] != state["synced"]
    ):
        raise HarnessError("selection_invalid_sync_time")
    if (
        state["id"] != 1
        or db.execute("SELECT 1 FROM state WHERE id<>1").fetchone()
        or not isinstance(state["salt"], bytes)
        or len(state["salt"]) != 32
        or not re.fullmatch("[0-9a-f]{64}", state["host"])
        or state["before"]
        or state["refresh"]
        or state["rows_not_accepted"]
        or not state["high"]
        or state["high"] < 1
        or not state["migration"]
        or state["migration"] < 1
        or not db.execute("SELECT 1 FROM runs LIMIT 1").fetchone()
    ):
        raise HarnessError("selection_incomplete")
    if (
        state["retired_at"]
        or state["retired_key"]
        or db.execute("SELECT 1 FROM monthly LIMIT 1").fetchone()
    ):
        raise HarnessError("selection_retired")
    if db.execute("SELECT 1 FROM refused LIMIT 1").fetchone():
        raise HarnessError("selection_refused")
    # Even if both sides lost the same run, a surviving reference disproves completeness.
    if (
        _has(db, "run_facts")
        and db.execute(
            "SELECT 1 FROM run_facts WHERE run_id IS NULL OR run_id NOT IN (SELECT run_id FROM runs) LIMIT 1"
        ).fetchone()
    ):
        raise HarnessError("selection_incomplete")
    if db.execute("""SELECT 1 FROM ended WHERE run_id NOT IN (SELECT run_id FROM runs)
          UNION ALL SELECT 1 FROM runs WHERE closed_by NOT IN (SELECT run_id FROM runs)
          LIMIT 1""").fetchone():
        raise HarnessError("selection_incomplete")
    if db.execute("""SELECT 1 FROM runs GROUP BY thread_id,ordinal HAVING count(*)>1
          UNION ALL SELECT 1 FROM runs GROUP BY attempt HAVING count(*)>1
          UNION ALL SELECT 1 FROM runs WHERE thread_id=parent_thread_id
            OR run_id IN (SELECT thread_id FROM runs)
          LIMIT 1""").fetchone():
        raise HarnessError("selection_ambiguous")
    # An old empty answer may mean that T3 has already deleted the steps. Never
    # reconstruct it from the saved answer as a refresh of the original file can.
    if db.execute(
        """SELECT 1 FROM runs WHERE workspace_hash IS NULL OR attempt IS NULL
          OR started_at IS NULL OR completed_at IS NULL OR requested_at<?
          OR started_at<requested_at OR completed_at<started_at OR completed_at>?
          OR stop_class IS NULL OR answered IS NULL OR version IS NOT lower(configured_model)
          OR (answered='[]' AND (status<>'failed' OR completed_at<?))
          OR (answered<>'[]' AND (executed_model IS NULL OR line IS NULL)) LIMIT 1""",
        (state["floor"], now, now - STEPS_KEPT_DAYS * DAY),
    ).fetchone():
        raise HarnessError("selection_unsettled")
    return state


def reconcile(*, apply: bool = False) -> dict[str, Any]:
    """Prove the complete run history anew. Only the explicit writer may change the binding."""
    until = elapsed() + 60
    with store(write=apply, binding=True, wait=0.25) as db:
        try:
            with t3_runs.deadline(db, until):
                state = _whole(db, now_seconds())
                saved = db.execute(_RECORDED + " ORDER BY run_id COLLATE BINARY")
                count = 0
                with t3_runs.history(
                    salt=state["salt"],
                    high=state["high"],
                    migration=state["migration"],
                    size=PAGE_SIZE,
                    until=until,
                ) as (host, pages):
                    for rows, recorded in zip_longest(pages, batched(saved, PAGE_SIZE)):
                        if (
                            not rows
                            or not recorded
                            or rows != [tuple(row) for row in recorded]
                        ):
                            raise HarnessError("selection_history_differs")
                        count += len(rows)
                    if not count:
                        raise HarnessError("selection_history_differs")
                    changed = state["host"] != host
                    if apply and changed:
                        db.execute(
                            "UPDATE state SET host=? WHERE id=1 AND host=?",
                            (host, state["host"]),
                        )
                        if db.total_changes != 1:
                            raise HarnessError("selection_changed")
        except TimeoutError:
            raise HarnessError("selection_timeout") from None
        except IndexError, TypeError, ValueError:
            raise HarnessError("selection_schema") from None
    return dict(
        runs=count, matched=True, already_bound=not changed, applied=apply and changed
    )


def sync(*, size: int = PAGE_SIZE, extra: float = 0) -> dict[str, Any]:
    """One page of runs. After the last one the results of checks go on for `extra` seconds.

    They need no other round over the runs, which costs far more than they do."""
    if size <= 0:
        raise HarnessError("selection_page_size")
    now, until = now_seconds(), selection_facts.newest_event()
    try:
        result = _sync(size, now, until)
    except HarnessError as exc:
        _record_failure(exc.code, now)
        raise
    start = elapsed()
    while result.get("facts_more") and elapsed() - start < extra:
        page = _more_facts(size, until)
        if not page:
            break
        page["facts_read"] += result["facts_read"]
        # A source that cannot be read fails on every page. It is one source.
        page["facts_errors"] = max(page["facts_errors"], result["facts_errors"])
        result |= page
    return result


def _more_facts(size: int, until: int) -> dict[str, Any] | None:
    """One page, in a transaction of its own, so nobody waits for all of them. None if
    somebody else is at it. The runs are in, so that is no failure of the sync."""
    try:
        with store(write=True) as db:
            pending = db.execute("SELECT pending FROM state").fetchone()[0]
            if pending:
                return None
            return selection_facts.reconcile(db, size=size, until=until)
    except HarnessError:
        return None


def drain(limit: float = 60, extra: float = 15) -> dict[str, Any]:
    """Sync until every run is in, then read results of checks for a little longer."""
    start = elapsed()
    pages = 0
    try:
        while True:
            page = sync(extra=extra)
            pages += 1
            if not page["more"]:
                return {"pages": pages, "error": None}
            if elapsed() - start > limit:
                return {"pages": pages, "error": "selection_sync_pending"}
    except HarnessError as exc:
        return {"pages": pages, "error": exc.code}


def _record_failure(code: str, now: float) -> None:
    """Keep the failure beside the evidence, for whoever reads that next."""
    try:
        with store(write=True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS sync_failure(
              id INTEGER PRIMARY KEY CHECK(id=1),at REAL,code TEXT) STRICT""")
            db.execute("INSERT OR REPLACE INTO sync_failure VALUES(1,?,?)", (now, code))
    except HarnessError:
        # No store, or none that can be written. Readers then report that
        # themselves, and the caller still gets the failure of the sync.
        return


def _last_sync(db: sqlite3.Connection, end: float) -> dict[str, Any] | None:
    """The age is that of the last sync that read everything. One page of many is no sync."""
    state = db.execute("SELECT * FROM state").fetchone()
    if state is None or state["synced"] is None:
        return None
    since = state["synced"]
    if state["pending"] and "complete" in state.keys():
        since = state["complete"] or since
    # A sync that works deletes it. An older harness leaves it, and is then later.
    failure = (
        db.execute(
            "SELECT code FROM sync_failure WHERE at>=?", (state["synced"],)
        ).fetchone()
        if _has(db, "sync_failure")
        else None
    )
    return {
        "age_seconds": max(0, int(end - since)),
        "error": failure[0] if failure else None,
    }


def last_sync() -> dict[str, Any] | None:
    """The age of the last sync that worked and what stopped a later one."""
    try:
        with store() as db:
            return _last_sync(db, now_seconds())
    except HarnessError as exc:
        if exc.code == "selection_missing":
            return None
        raise


def refused_runs() -> dict[str, Any]:
    with store() as db:
        return _refused(db)


def _sync(size: int, now: float, until: int) -> dict[str, Any]:
    health = t3_runs.status()
    if health != "ok":
        raise HarnessError("t3_run_" + health)
    with store(write=True, create=True) as db:
        state = db.execute("SELECT * FROM state").fetchone()
        salt = state["salt"] if state else secrets.token_bytes(32)
        host = t3_runs.source_id(salt)
        rules = t3_runs.run_rules_version()
        if not state:
            db.execute(
                # A first sync that never ends is as old as its beginning.
                "INSERT INTO state(id,salt,host,floor,stop_rules,complete) VALUES(1,?,?,?,?,?)",
                (salt, host, now - STOP_DAYS * DAY, _mark(rules, None), now),
            )
            state = db.execute("SELECT * FROM state").fetchone()
        elif state["host"] != host:
            raise HarnessError("t3_run_source_changed")
        if "rows_not_accepted" not in state.keys():
            db.execute(
                "ALTER TABLE state ADD COLUMN rows_not_accepted INTEGER NOT NULL DEFAULT 0"
            )
        if "stop_rules" not in state.keys():
            db.execute(
                "ALTER TABLE state ADD COLUMN stop_rules TEXT NOT NULL DEFAULT ''"
            )
        if "complete" not in state.keys():
            db.execute("ALTER TABLE state ADD COLUMN complete REAL")
        db.execute("""CREATE TABLE IF NOT EXISTS refused(
          run_id TEXT PRIMARY KEY,found_thread TEXT,found_ordinal INTEGER,
          differs TEXT NOT NULL,seen REAL) STRICT""")
        mark = state["stop_rules"] if "stop_rules" in state.keys() else ""
        if _has(db, "sync_failure"):
            db.execute("DELETE FROM sync_failure")
        for name, columns, where in INDEXES:
            # harness: allow-loop-io fixed indexes, independent of the number of runs
            db.execute(f"CREATE INDEX IF NOT EXISTS {name} ON runs({columns}){where}")
        recheck = mark != _mark(rules, state["synced"])
        resumed = mark == _mark(rules, state["synced"], pending=True)
        after = state["refresh"] if resumed or not recheck else 0
        # Limited before the union, so that a page never reads the whole ledger.
        stored = (
            """
            UNION SELECT * FROM (SELECT rowid,run_id FROM runs
              WHERE rowid>?1 AND (executed_model IS NOT NULL OR verify_clean IS NOT NULL
                OR (status='failed' AND stop_class='other'))
              ORDER BY rowid LIMIT ?3)"""
            if recheck
            else ""
        )
        keys = db.execute(
            f"""SELECT rowid,run_id FROM runs INDEXED BY pending
              WHERE rowid>?1 AND (stop_class IS NULL OR completed_at IS NULL)
            UNION SELECT rowid,run_id FROM runs INDEXED BY recent
              WHERE rowid>?1 AND completed_at>=?2
            UNION SELECT r.rowid,run_id FROM refused JOIN runs r USING(run_id)
              WHERE r.rowid>?1{stored}
            ORDER BY 1 LIMIT ?3""",
            (after, now - DAY, size + 1),
        ).fetchall()
        due = [key[1] for key in keys[:size]]
        refresh = keys[size - 1][0] if len(keys) > size else 0
        page = t3_runs.read_page(
            high=state["high"],
            before=state["before"],
            refresh=due,
            floor=state["floor"],
            size=size,
            salt=salt,
        )
        _merge(
            db,
            page.rows + (_stored(db, due) if recheck else []),
            "backfill" if state["synced"] is None or state["before"] else "sync",
            page.rejected,
        )
        _record_refused(db, now)
        pending = page.more or bool(refresh)
        unread = recheck and bool(refresh)
        if recheck:
            selection_facts.settle(db, due)
        db.execute(
            """UPDATE state SET high=?,before=?,refresh=?,pending=?4,migration=?,synced=?6,rows_not_accepted=?,stop_rules=?,
              complete=iif(?4,complete,?6)""",
            (
                page.high,
                page.before,
                refresh,
                pending,
                page.migration,
                now,
                len(page.rejected),
                _mark(rules, now, pending=unread),
            ),
        )
        facts = {}
        if not pending:
            facts = selection_facts.reconcile(db, size=size, until=until)
        # Totals cannot be corrected later. Retire no run before it is rechecked.
        pruned = 0 if unread else _prune(db, now, size)
        total, unknown = db.execute(
            """SELECT (SELECT count(*) FROM runs),count(*) FROM runs INDEXED BY pending
               WHERE (stop_class IS NULL OR completed_at IS NULL) AND status='unknown'"""
        ).fetchone()
        return dict(
            source=health,
            migration=page.migration,
            newer_host=page.migration > t3_runs.TESTED_MIGRATION,
            runs=total,
            **facts,
            unknown=unknown,
            missing=page.missing,
            rows_not_accepted=len(page.rejected),
            refused=_refused(db),
            more=pending,
            pruned=pruned,
            capacity_warning=total >= 0.8 * MAX_ROWS,
            unrecorded_children=_unrecorded(db, now - STOP_DAYS * DAY, now),
        )


def _ready(db: sqlite3.Connection) -> sqlite3.Row:
    state = db.execute("SELECT * FROM state").fetchone()
    if state is None or state["pending"]:
        raise HarnessError("selection_sync_pending")
    return state


def read_evidence(
    kind: str, *, now: datetime | None = None
) -> dict[tuple[str, str], dict[str, int]] | None:
    """14d operational counts and 90d kind evidence, with separate denominators."""
    if kind not in KINDS or (now is not None and now.utcoffset() is None):
        raise HarnessError("selection_invalid")
    end = now.timestamp() if now else now_seconds()
    try:
        with store() as db:
            state = _ready(db)
            if not _follows_rules(state):
                raise HarnessError("selection_sync_pending")
            result: dict[tuple[str, str], dict[str, int]] = {}
            rows = db.execute(
                f"""WITH samples AS (
             SELECT instance,line,{_STOPS},0 kind_runs,0 verify_clean,0 verify_total,
               0 helpful,0 partial,0 letdown,0 rejected,0 model_total
               FROM runs WHERE completed_at BETWEEN ? AND ? AND line IS NOT NULL AND stop_class IS NOT NULL
               GROUP BY instance,line
             UNION ALL
             SELECT instance,line,0,0,0,0,0,0,count(*),{_QUALITY},count(*) FILTER(WHERE cause='model')
               FROM runs WHERE completed_at BETWEEN ? AND ? AND kind=? AND line IS NOT NULL AND stop_class IS NOT NULL
               GROUP BY instance,line)
             SELECT * FROM samples""",
                (end - STOP_DAYS * DAY, end, end - QUALITY_DAYS * DAY, end, kind),
            )
            for row in rows:
                counts = result.setdefault((row[0], row[1]), {})
                for key in row.keys()[2:]:
                    counts[key] = counts.get(key, 0) + row[key]
            return result
    except HarnessError as exc:
        if exc.code == "selection_missing":
            return None
        raise


def report(*, days: int = 7) -> dict[str, Any]:
    if days <= 0:
        raise HarnessError("selection_window")
    end = now_seconds()
    start = end - days * DAY
    health = t3_runs.status()
    with store() as db:
        state = _ready(db)
        lines = [
            dict(r)
            for r in db.execute(
                f"""SELECT instance,line,kind,
          CASE WHEN kind IS NULL THEN 'unknown' ELSE 'explicit' END kind_source,{_HANDS}
          FROM runs WHERE handback_at BETWEEN ? AND ? GROUP BY instance,line,kind
          ORDER BY instance,line,kind""",
                (start, end),
            )
        ]
        return dict(
            source=health,
            days=days,
            rows_not_accepted=dict(state).get("rows_not_accepted", 0),
            lines=lines,
            first_hand_ins=_first_hand_ins(db, start, end),
            without_hand_in=_without_hand_in(db, start, end),
            uncredited=db.execute(
                """SELECT count(*) FROM runs WHERE completed_at BETWEEN ? AND ?
                  AND executed_model IS NOT NULL AND line IS NULL""",
                (start, end),
            ).fetchone()[0],
            incomplete=start < max(state["floor"], state["retired_at"]),
            refused=_refused(db),
            sync_age_seconds=max(0, int(end - state["synced"])),
            sync_error=(_last_sync(db, end) or {}).get("error"),
            unrecorded_children=_unrecorded(db, start, end),
        )


def unread_names(names: catalog.Catalog) -> dict[str, Any]:
    """Runs filed under a line that no advice looks up, so that they are lost to it.

    A line is looked up when T3 lists it or when someone asked for it by that
    name, which also covers a model that T3 has withdrawn since.
    """
    with store() as db:
        rows = db.execute(
            """SELECT instance,configured_model,coalesce(line,executed_model),
              count(*),count(handback_at) FROM runs WHERE executed_model IS NOT NULL
              GROUP BY 1,2,3"""
        ).fetchall()
    asked: dict[str, set[str]] = {}
    for instance, configured, *_ in rows:
        asked.setdefault(instance, set()).add(catalog.model_line(configured))
    lost: dict[tuple[str, str, str], list[int]] = {}
    unchecked = 0
    for instance, configured, name, runs, handbacks in rows:
        line = catalog.model_line(name)
        if line in asked[instance]:
            continue
        listed = names.known_lines(instance)
        if listed is None:
            unchecked += runs
        elif line not in listed:
            key = (instance, line, catalog.model_line(configured))
            count = lost.setdefault(key, [0, 0])
            count[0] += runs
            count[1] += handbacks
    return {
        "lines": [
            dict(instance=i, line=line, asked=a, runs=n, handbacks=h)
            for (i, line, a), (n, h) in sorted(lost.items())
        ],
        "unchecked": unchecked,
    }


def stopped(db: sqlite3.Connection) -> dict[str, Any] | None:
    """Why nothing may be decided from this record of runs by itself, or None if it may.

    A person can still decide. The code goes into the message they get. Whoever decides
    asks once more under the lock of what the decision is written to.
    """
    state = db.execute("SELECT * FROM state").fetchone()
    now = now_seconds()
    last = _last_sync(db, now)
    if state is None or last is None:
        return {"code": "no_sync"}
    # What makes the record unreadable comes first. One that failed to be renewed, or that is
    # only old, is still whole, and a person's word may ask it for a new failure.
    if state["synced"] > now:
        return {"code": "sync_ahead"}
    if state["pending"] or not _follows_rules(state):
        return {"code": "sync_pending", **last}
    if last["error"]:
        return {"code": "sync_failed", **last}
    if last["age_seconds"] > MAX_SYNC_AGE:
        return {"code": "sync_old", **last}
    return None


def synced_at(db: sqlite3.Connection) -> float:
    return db.execute("SELECT synced FROM state").fetchone()[0]


def _bind(db: sqlite3.Connection, key: str) -> sqlite3.Row:
    state = _ready(db)
    row = db.execute("SELECT * FROM runs WHERE run_id=?", (key,)).fetchone()
    if not row or row["stop_class"] is None:
        if state["host"] != t3_runs.source_id(state["salt"]):
            raise HarnessError("t3_run_source_changed")
        rows = t3_runs.latest_finished(key, state["salt"])
        if rows and rows[0][10] >= state["floor"]:
            if _merge(db, rows, "sync"):
                raise HarnessError("selection_identity_changed")
            row = db.execute(
                "SELECT * FROM runs WHERE run_id=?", (rows[0][0],)
            ).fetchone()
    if not row or row["stop_class"] is None:
        raise HarnessError("selection_finished_run_required")
    return row


def choice(key: str, *, kind: str, recommended: str, reason: str | None = None) -> str:
    instance, _, line = recommended.partition("/")
    if (
        kind not in KINDS
        or not catalog.valid_selector(instance, line)
        or (reason is not None and reason not in REASONS)
    ):
        raise HarnessError("selection_invalid_choice")
    with store(write=True) as db:
        row = _bind(db, key)
        actual = (row["instance"], catalog.model_line(row["configured_model"]))
        if actual != (instance, line) and not reason:
            raise HarnessError("selection_reason_required")
        if (
            row["kind"]
            and key != row["run_id"]
            and (kind, recommended, reason)
            != (row["kind"], row["recommended"], row["reason"])
        ):
            raise HarnessError("selection_correction_requires_run")
        db.execute(
            "UPDATE runs SET kind=?,recommended=?,reason=? WHERE run_id=?",
            (kind, recommended, reason, row["run_id"]),
        )
        return row["run_id"]


def record_choice(
    run_or_thread: str, *, kind: str, recommended: str, reason: str | None = None
) -> None:
    choice(run_or_thread, kind=kind, recommended=recommended, reason=reason)


def handback(key: str, *, clean: bool, kind: str | None = None) -> str:
    if type(clean) is not bool or (kind is not None and kind not in KINDS):
        raise HarnessError("selection_invalid_handback")
    with store(write=True) as db:
        row = _bind(db, key)
        if kind and row["kind"] and kind != row["kind"]:
            raise HarnessError("selection_kind_conflict")
        if row["clean"] is not None and key != row["run_id"] and row["clean"] != clean:
            raise HarnessError("selection_correction_requires_run")
        db.execute(
            """UPDATE runs SET clean=?,handback_at=coalesce(handback_at,?),kind=coalesce(kind,?)
            WHERE run_id=?""",
            (clean, now_seconds(), kind, row["run_id"]),
        )
        db.execute(
            f"UPDATE runs SET clean_of={CLEAN_OF} WHERE run_id=?", (row["run_id"],)
        )
        return row["run_id"]


def outcome(
    key: str,
    *,
    verdict: str,
    cause: str,
    rounds: int | None = None,
    confirmed: tuple[int, ...] | None = None,
    broke: str | None = None,
) -> str:
    if (
        verdict not in VERDICTS
        or cause not in CAUSES
        or (rounds is not None and (type(rounds) is not int or rounds < 0))
        or (broke is not None and (cause != "model" or not _RULE.fullmatch(broke)))
        or (
            confirmed is not None
            and (
                cause != "model"
                or len(confirmed) != 4
                or any(type(n) is not int or n < 0 for n in confirmed)
            )
        )
    ):
        raise HarnessError("selection_invalid_outcome")
    with store(write=True) as db:
        row = _bind(db, key)
        run = row["run_id"]
        anchor = db.execute(
            """SELECT * FROM runs WHERE closed_by=?""", (run,)
        ).fetchone()
        if not anchor and row["clean"] is not None:
            anchor = row
        if not anchor and key != run:
            candidates = db.execute(
                """SELECT * FROM runs WHERE thread_id=? AND ordinal<=? AND
                 handback_at IS NOT NULL AND closed_by IS NULL ORDER BY ordinal DESC LIMIT 2""",
                (row["thread_id"], row["ordinal"]),
            ).fetchall()
            if len(candidates) > 1:
                raise HarnessError("selection_ambiguous_handback")
            anchor = candidates[0] if candidates else None
        if (rounds is not None or confirmed is not None) and not anchor:
            raise HarnessError("selection_handback_required")
        if (
            anchor
            and confirmed
            and anchor["run_id"] != run
            and (
                anchor["instance"] != row["instance"]
                or not row["executed_model"]
                or anchor["executed_model"] != row["executed_model"]
            )
        ):
            raise HarnessError("selection_use_handback_run")
        if (
            row["verdict"]
            and key != run
            and (
                (verdict, cause) != (row["verdict"], row["cause"])
                or (
                    anchor
                    and (rounds, *(confirmed or (None,) * 4))
                    != tuple(
                        anchor[k]
                        for k in ("rounds", "critical", "high", "medium", "low")
                    )
                )
            )
        ):
            raise HarnessError("selection_correction_requires_run")
        if anchor:
            if anchor["closed_by"] and anchor["closed_by"] != run:
                raise HarnessError("selection_already_closed")
            db.execute(
                """UPDATE runs SET closed_by=?,rounds=?,critical=?,high=?,medium=?,low=?
                  WHERE run_id=?""",
                (run, rounds, *(confirmed or (None,) * 4), anchor["run_id"]),
            )
        db.execute(
            "UPDATE runs SET verdict=?,cause=?,broke=? WHERE run_id=?",
            (verdict, cause, broke, run),
        )
        db.execute(f"UPDATE runs SET broke_of={BROKE_OF} WHERE run_id=?", (run,))
        return run
