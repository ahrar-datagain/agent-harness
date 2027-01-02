import json
import os
import re
import secrets
import sqlite3
import stat
import time
from collections.abc import Generator, Sequence
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from itertools import batched, zip_longest
from pathlib import Path
from typing import Any

from harness_core import catalog, files, paths, t3_runs, trial_sqlite
from harness_core.errors import HarnessError

DAY = 86400
STOP_DAYS = 14
RETENTION_DAYS = 180
STEPS_KEPT_DAYS = 2
MAX_ROWS = 50_000
PAGE_SIZE = 1000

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


_ADDED = ("attempt", "answered", "version")
_LONGER = "lower(i.configured_model||'-'||i.effort)"
_VERSION = f"""CASE WHEN i.answered IN ('[]',json_array(lower(i.configured_model)))
  THEN lower(i.configured_model)
  WHEN i.answered=json_array({_LONGER}) AND i.instance IN (SELECT key FROM json_each(?1))
  THEN CASE WHEN EXISTS(SELECT 1 FROM json_each(?1) k,json_each(k.value) own
      WHERE k.key=i.instance AND own.value={_LONGER})
    THEN '' ELSE lower(i.configured_model) END END"""
_SETTLED = """CASE WHEN (runs.answered,runs.configured_model,runs.effort)
    IS (excluded.answered,excluded.configured_model,excluded.effort)
  THEN coalesce(runs.version,excluded.version) ELSE excluded.version END"""


def now_seconds() -> float:
    return time.time()


def elapsed() -> float:
    return time.monotonic()


def db_path() -> Path:
    return paths.resolve().state / "selection.sqlite3"


def _safe(path: Path) -> os.stat_result:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) & ~0o600:
        raise HarnessError("selection_unsafe")
    return info


def require_writable() -> None:
    if not files.may_write(db_path()):
        raise HarnessError("selection_readonly")


@contextmanager
def store(*, write: bool = False, create: bool = False, wait: float = 2, binding: bool = False) -> Generator[sqlite3.Connection]:
    path = db_path()
    if write:
        require_writable()
    try:
        if create:
            files.ensure_private_dir(path.parent)
            os.close(files.open_private_append(path))
        info = _safe(path)
        if write:
            conn = trial_sqlite.connect(path, timeout=wait)
        elif binding:
            conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=wait, isolation_level=None)
        else:
            conn = files.open_sqlite(path, timeout=wait, isolation_level=None)
        with closing(conn) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            if create:
                files.share_sqlite(db)
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0 and not db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
                if not create:
                    raise HarnessError("selection_missing")
                # `executescript` would commit first and lose the lock: https://docs.python.org/3/library/sqlite3.html#sqlite3.Cursor.executescript
                for statement in _SCHEMA.strip().rstrip(";").split(";"):
                    db.execute(statement)
            elif version != 1:
                raise HarnessError("selection_schema")
            if write and not binding:
                _add_columns(db)
            if binding and not os.path.samestat(info, _safe(path)):
                raise HarnessError("selection_changed")
            stamp = db.execute("PRAGMA data_version").fetchone()[0] if binding and not write else None
            yield db
            if binding and not os.path.samestat(info, _safe(path)):
                raise HarnessError("selection_changed")
            db.execute("COMMIT")
            if stamp is not None and db.execute("PRAGMA data_version").fetchone()[0] != stamp:
                raise HarnessError("selection_changed")
    except FileNotFoundError:
        raise HarnessError("selection_missing") from None
    except (sqlite3.Error, OSError, OverflowError) as exc:
        locked = getattr(exc, "sqlite_errorcode", 0) in (
            sqlite3.SQLITE_BUSY,
            sqlite3.SQLITE_LOCKED,
        )
        raise HarnessError("selection_locked" if locked else "selection_unreadable") from None


def _add_columns(db: sqlite3.Connection) -> None:
    known = {row[1] for row in db.execute("PRAGMA table_info(runs)")}
    for name in _ADDED:
        if name not in known:
            db.execute(f"ALTER TABLE runs ADD COLUMN {name} TEXT")


_STOPS = """
 count(*) runs,sum(stop_class='rate_limit') rate_limit,
 sum(stop_class='content_filter') content_filter,sum(stop_class='transport') transport,
 coalesce(sum(switched),0) switched,count(switched) switch_total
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
    db.execute("""UPDATE state SET (retired_at,retired_key)=(SELECT completed_at,run_id
      FROM runs WHERE run_id IN expired ORDER BY completed_at DESC,run_id DESC LIMIT 1)
      WHERE EXISTS(SELECT 1 FROM expired)""")
    db.execute("DELETE FROM ended WHERE run_id IN expired")
    return db.execute("DELETE FROM runs WHERE run_id IN expired").rowcount


def _other_time(column: str) -> str:
    return f"coalesce(abs(i.{column}-r.{column})>0.0005,i.{column} IS NOT r.{column})"


def _note_ends(db: sqlite3.Connection) -> None:
    if _has(db, "ended"):
        return
    db.execute("CREATE TABLE ended(run_id TEXT PRIMARY KEY) STRICT,WITHOUT ROWID")
    db.execute("""INSERT INTO ended(run_id) SELECT run_id FROM runs
        WHERE started_at IS NOT NULL AND completed_at IS NULL
          AND coalesce(kind,recommended,handback_at,verdict,closed_by) IS NOT NULL""")


def _merge(
    db: sqlite3.Connection,
    rows: list[tuple[Any, ...]],
    source: str,
    rejected: Sequence[tuple[str | None, str | None, int | None]] = (),
) -> bool:
    db.execute(
        """CREATE TEMP TABLE incoming AS SELECT
       value->>0 run_id,value->>1 thread_id,value->>2 ordinal,value->>3 parent_thread_id,
       value->>4 workspace_hash,value->>5 instance,value->>6 configured_model,value->>7 executed_model,
       value->>8 line,value->>9 effort,value->>10 requested_at,value->>11 started_at,
       value->>12 completed_at,value->>13 status,value->>14 stop_class,value->>15 answered,value->>16 attempt
       FROM json_each(?) ORDER BY key""",
        (json.dumps(rows, separators=(",", ":")),),
    )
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
        db.execute("DELETE FROM incoming WHERE rowid IN (SELECT came FROM moved WHERE swapped)")
    db.execute("DELETE FROM incoming WHERE rowid NOT IN (SELECT min(rowid) FROM incoming GROUP BY run_id)")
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
    db.execute(
        """INSERT OR IGNORE INTO ended(run_id) SELECT run_id FROM incoming i JOIN runs r USING(run_id)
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
    db.execute("""DELETE FROM refused WHERE run_id IN (SELECT run_id FROM incoming)
        OR run_id NOT IN (SELECT run_id FROM runs)""")
    db.execute(
        """INSERT OR REPLACE INTO refused(run_id, found_thread, found_ordinal, differs, seen)
        SELECT run_id,found_thread,found_ordinal,differs,? FROM moved WHERE swapped""",
        (now,),
    )


def _has(db: sqlite3.Connection, table: str) -> bool:
    return bool(db.execute("SELECT 1 FROM sqlite_schema WHERE name=?", (table,)).fetchone())


def _refused(db: sqlite3.Connection) -> dict[str, Any]:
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


def _mark(rules: str, synced: float | None, *, pending: bool = False) -> str:
    when = None if synced is None else float(synced)
    return f"{'pending:' if pending else ''}{rules}:{when!r}"


def _follows_rules(state: sqlite3.Row) -> bool:
    return dict(state).get("stop_rules") == _mark(t3_runs.run_rules_version(), state["synced"])


_RECORDED = """SELECT run_id,thread_id,ordinal,parent_thread_id,workspace_hash,instance,
          configured_model,executed_model,line,effort,requested_at,started_at,
          completed_at,status,stop_class,answered,attempt FROM runs"""


def _stored(db: sqlite3.Connection, runs: list[str]) -> list[tuple[Any, ...]]:
    rows = db.execute(
        _RECORDED + " WHERE run_id IN (SELECT value FROM json_each(?)) AND line IS NOT NULL",
        (json.dumps(runs),),
    )
    return [(*row[:7], *catalog.credited(row[6], row[7]), *row[9:]) for row in map(tuple, rows)]


def _whole(db: sqlite3.Connection, now: float) -> sqlite3.Row:
    if db.execute("SELECT 1 FROM sqlite_schema WHERE type IN ('trigger','view')").fetchone():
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
    if not state["synced"] or not 0 < state["floor"] <= state["synced"] <= now or state["complete"] != state["synced"]:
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
    if state["retired_at"] or state["retired_key"]:
        raise HarnessError("selection_retired")
    if db.execute("SELECT 1 FROM refused LIMIT 1").fetchone():
        raise HarnessError("selection_refused")
    if db.execute("SELECT 1 FROM ended WHERE run_id NOT IN (SELECT run_id FROM runs) LIMIT 1").fetchone():
        raise HarnessError("selection_incomplete")
    if db.execute("""SELECT 1 FROM runs GROUP BY thread_id,ordinal HAVING count(*)>1
          UNION ALL SELECT 1 FROM runs GROUP BY attempt HAVING count(*)>1
          UNION ALL SELECT 1 FROM runs WHERE thread_id=parent_thread_id
            OR run_id IN (SELECT thread_id FROM runs)
          LIMIT 1""").fetchone():
        raise HarnessError("selection_ambiguous")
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
                        if not rows or not recorded or rows != [tuple(row) for row in recorded]:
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
    return dict(runs=count, matched=True, already_bound=not changed, applied=apply and changed)


def sync(*, size: int = PAGE_SIZE) -> dict[str, Any]:
    if size <= 0:
        raise HarnessError("selection_page_size")
    now = now_seconds()
    try:
        return _sync(size, now)
    except HarnessError as exc:
        _record_failure(exc.code, now)
        raise


def drain(limit: float = 60) -> dict[str, Any]:
    start = elapsed()
    pages = 0
    try:
        while True:
            page = sync()
            pages += 1
            if not page["more"]:
                return {"pages": pages, "error": None}
            if elapsed() - start > limit:
                return {"pages": pages, "error": "selection_sync_pending"}
    except HarnessError as exc:
        return {"pages": pages, "error": exc.code}


def _record_failure(code: str, now: float) -> None:
    try:
        with store(write=True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS sync_failure(
              id INTEGER PRIMARY KEY CHECK(id=1),at REAL,code TEXT) STRICT""")
            db.execute(
                "INSERT OR REPLACE INTO sync_failure(id, at, code) VALUES(1,?,?)",
                (now, code),
            )
    except HarnessError:
        return


def _last_sync(db: sqlite3.Connection, end: float) -> dict[str, Any] | None:
    state = db.execute("SELECT * FROM state").fetchone()
    if state is None or state["synced"] is None:
        return None
    since = state["synced"]
    if state["pending"] and "complete" in state.keys():
        since = state["complete"] or since
    failure = db.execute("SELECT code FROM sync_failure WHERE at>=?", (state["synced"],)).fetchone() if _has(db, "sync_failure") else None
    return {
        "age_seconds": max(0, int(end - since)),
        "error": failure[0] if failure else None,
    }


def last_sync() -> dict[str, Any] | None:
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


def _sync(size: int, now: float) -> dict[str, Any]:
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
                "INSERT INTO state(id,salt,host,floor,stop_rules,complete) VALUES(1,?,?,?,?,?)",
                (salt, host, now - STOP_DAYS * DAY, _mark(rules, None), now),
            )
            state = db.execute("SELECT * FROM state").fetchone()
        elif state["host"] != host:
            if paths.current_platform() != "darwin" or not state["high"]:
                raise HarnessError("t3_run_source_changed")
            last = t3_runs.run_at_cursor(state["high"])
            rebind = """UPDATE state SET host=? WHERE id=1 AND EXISTS
                (SELECT 1 FROM runs WHERE run_id=? AND thread_id=?)"""
            if not last or t3_runs.source_id(salt) != host or not db.execute(rebind, (host, *last)).rowcount:
                raise HarnessError("t3_run_source_changed")
        if "rows_not_accepted" not in state.keys():
            db.execute("ALTER TABLE state ADD COLUMN rows_not_accepted INTEGER NOT NULL DEFAULT 0")
        if "stop_rules" not in state.keys():
            db.execute("ALTER TABLE state ADD COLUMN stop_rules TEXT NOT NULL DEFAULT ''")
        if "complete" not in state.keys():
            db.execute("ALTER TABLE state ADD COLUMN complete REAL")
        db.execute("""CREATE TABLE IF NOT EXISTS refused(
          run_id TEXT PRIMARY KEY,found_thread TEXT,found_ordinal INTEGER,
          differs TEXT NOT NULL,seen REAL) STRICT""")
        mark = state["stop_rules"] if "stop_rules" in state.keys() else ""
        if _has(db, "sync_failure"):
            db.execute("DELETE FROM sync_failure")
        db.execute("CREATE INDEX IF NOT EXISTS lines ON runs(instance,line,completed_at)")
        recheck = mark != _mark(rules, state["synced"])
        resumed = mark == _mark(rules, state["synced"], pending=True)
        after = state["refresh"] if resumed or not recheck else 0
        stored = (
            """
            UNION SELECT * FROM (SELECT rowid,run_id FROM runs
              WHERE rowid>?1 AND (executed_model IS NOT NULL OR (status='failed' AND stop_class='other'))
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
            unknown=unknown,
            missing=page.missing,
            rows_not_accepted=len(page.rejected),
            refused=_refused(db),
            more=pending,
            pruned=pruned,
            capacity_warning=total >= 0.8 * MAX_ROWS,
        )


def _ready(db: sqlite3.Connection) -> sqlite3.Row:
    state = db.execute("SELECT * FROM state").fetchone()
    if state is None or state["pending"]:
        raise HarnessError("selection_sync_pending")
    return state


def technical(now: float) -> dict[tuple[str, str], dict[str, Any]]:
    since = now - STOP_DAYS * DAY
    try:
        with store(wait=0) as db:
            state = _ready(db)
            if not _follows_rules(state) or not state["synced"] or not since <= state["synced"] <= now:
                return {}
            start = datetime.fromtimestamp(since, UTC).date().isoformat()
            end = datetime.fromtimestamp(state["synced"], UTC).date().isoformat()
            rows = db.execute(
                """SELECT instance,lower(configured_model),
                    count(*) FILTER (WHERE stop_class <> 'other'),
                    sum(stop_class IN ('transport','program')),sum(stop_class='other')
                   FROM runs INDEXED BY recent WHERE completed_at BETWEEN ? AND ?
                     AND ((status='completed' AND stop_class='ok')
                          OR (status='failed' AND stop_class IN ('transport','program','other')))
                     AND (version=lower(configured_model) OR (status='failed' AND version IS NULL
                          AND executed_model IS NULL AND answered IS NULL))
                   GROUP BY instance,lower(configured_model)""",
                (since, state["synced"]),
            )
            return {
                (instance, version): {
                    "runs": runs,
                    "failures": failed,
                    "unclassified": other,
                    "since": start,
                    "through": end,
                }
                for instance, version, runs, failed, other in rows
            }
    except HarnessError:
        return {}


def stops() -> dict[tuple[str, str], dict[str, int]] | None:
    end = now_seconds()
    try:
        with store() as db:
            if not _follows_rules(_ready(db)):
                raise HarnessError("selection_sync_pending")
            rows = db.execute(
                f"""SELECT instance,line,{_STOPS} FROM runs WHERE completed_at BETWEEN ? AND ?
                  AND line IS NOT NULL AND stop_class IS NOT NULL GROUP BY instance,line""",
                (end - STOP_DAYS * DAY, end),
            )
            return {(row[0], row[1]): dict(zip(row.keys()[2:], row[2:])) for row in rows}
    except HarnessError as exc:
        if exc.code == "selection_missing":
            return None
        raise


def unread_names(names: catalog.Catalog) -> dict[str, Any]:
    with store() as db:
        rows = db.execute(
            """SELECT instance,configured_model,coalesce(line,executed_model),count(*)
              FROM runs WHERE executed_model IS NOT NULL GROUP BY 1,2,3"""
        ).fetchall()
    asked: dict[str, set[str]] = {}
    for instance, configured, *_ in rows:
        asked.setdefault(instance, set()).add(catalog.model_line(configured))
    lost: dict[tuple[str, str, str], int] = {}
    unchecked = 0
    for instance, configured, name, runs in rows:
        line = catalog.model_line(name)
        if line in asked[instance]:
            continue
        listed = names.known_lines(instance)
        if listed is None:
            unchecked += runs
        elif line not in listed:
            key = (instance, line, catalog.model_line(configured))
            lost[key] = lost.get(key, 0) + runs
    return {
        "lines": [dict(instance=i, line=line, asked=a, runs=n) for (i, line, a), n in sorted(lost.items())],
        "unchecked": unchecked,
    }
