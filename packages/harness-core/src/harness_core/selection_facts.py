"""Join bounded, local evidence batches. Never infer the author from a review."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

from harness_core import files, paths, telemetry

type Fact = tuple[str, str, str, str, int, int, int | None, str | None, int]


def link_key(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def newest_event() -> int:
    """The row of the last event now. Whoever reads the runs after this has a run for each
    event up to that one. One that is written later waits for the next sync."""
    path = telemetry.db_path(paths.resolve())
    try:
        with closing(files.open_sqlite(path, timeout=0.25)) as src:
            return src.execute("SELECT max(id) FROM events").fetchone()[0] or 0
    except OSError, sqlite3.Error:
        return 0


def _events(
    path: Path, after: int, until: int, size: int
) -> tuple[list[Fact], int, bool]:
    with closing(files.open_sqlite(path, timeout=0.25)) as src:
        src.execute("PRAGMA trusted_schema=OFF")
        rows = src.execute(
            """SELECT id,ts,thread_id,kind,ok,
          CASE WHEN kind='verify_changed' AND json_extract(meta,'$.cache_hit')=0
               THEN json_extract(meta,'$.receipt_id') END,
          CASE WHEN kind='land_branch' THEN json_extract(meta,'$.applied') END,
          CASE WHEN kind='work_attempt' AND json_extract(meta,'$.first') AND json_extract(meta,'$.own')
               THEN json_array(json_extract(meta,'$.unit'),json_extract(meta,'$.outcome'),
                 (SELECT group_concat(value) FROM json_each(meta,'$.reasons'))) END
          FROM events WHERE id>? AND id<=? ORDER BY id LIMIT ?""",
            (after, until, size + 1),
        ).fetchall()
    facts: list[Fact] = []
    for seq, ts, thread, kind, ok, receipt, applied, first in rows[:size]:
        if first:
            # Only what the owner of a unit handed in first. Somebody else did not write it.
            unit, outcome, why = json.loads(first)
            good = {"accepted": 1, "returned": 0}.get(outcome)
            verdict = f"{outcome} {why or ''}".strip()
            facts.append(("submit", unit, thread, "", ts, seq, good, verdict, 1))
        elif kind == "verify_changed" and isinstance(receipt, str) and receipt:
            facts.append(
                ("verify", link_key(receipt), thread, "", ts, seq, ok, None, 0)
            )
        elif ok and (kind == "work_landed" or (kind == "land_branch" and applied == 1)):
            facts.append(
                (
                    "land" if kind == "land_branch" else "work_land",
                    link_key(str(seq)),
                    thread,
                    "",
                    ts,
                    seq,
                    ok,
                    None,
                    0,
                )
            )
    return facts, rows[min(size, len(rows)) - 1][0] if rows else after, len(rows) > size


def _shard(path: Path, after: int, size: int) -> tuple[list[Fact], int, bool]:
    """Rotate through mutable assignments as well as immutable attempts."""
    with closing(files.open_sqlite(path, timeout=0.25)) as src:
        src.execute("PRAGMA trusted_schema=OFF")
        src.execute("BEGIN")
        attempts = src.execute(
            """SELECT rowid,receipt_id,thread_id,created_at,ok
              FROM receipts WHERE rowid>? ORDER BY rowid LIMIT ?""",
            (after, size + 1),
        ).fetchall()
        columns = {r[1] for r in src.execute("PRAGMA table_info(review_dispatches)")}
        # Legacy dispatches without a recorded issuer cannot identify the initiating run.
        issuer = "issuer_thread" if "issuer_thread" in columns else "''"
        dispatches = (
            src.execute(
                f"""SELECT rowid,dispatch_id,{issuer},reviewer_thread,reviewer_run_id,
            state,verdict,created_at,completed_at FROM review_dispatches WHERE rowid>?
            ORDER BY rowid LIMIT ?""",
                (after, size + 1),
            ).fetchall()
            if columns
            else []
        )
    boundary = min(
        (page[size][0] for page in (attempts, dispatches) if len(page) > size),
        default=0,
    )
    facts: list[Fact] = [
        ("verify", link_key(receipt), thread, "", stamp, seq, ok, None, 1)
        for seq, receipt, thread, stamp, ok in attempts
        if not boundary or seq < boundary
    ]
    for (
        seq,
        link,
        author,
        reviewer,
        run,
        state,
        verdict,
        created,
        completed,
    ) in dispatches:
        if boundary and seq >= boundary:
            break
        if author:
            facts.append(
                ("dispatch", link_key(link), author, "", created, seq, None, None, 1)
            )
        if (
            state == "completed"
            and reviewer
            and verdict in ("pass", "fail", "changes_requested")
        ):
            facts.append(
                (
                    "review",
                    link_key(link),
                    reviewer,
                    run,
                    completed,
                    seq,
                    None,
                    verdict,
                    1,
                )
            )
    return facts, max(0, boundary - 1), bool(boundary)


# A failing test written first is good work. What counts is how the run ended.
# Within one second a receipt goes before telemetry and a later row before an
# earlier one.
_SETTLE = """UPDATE runs SET verify_clean=(
    SELECT f.ok FROM run_facts f WHERE f.run_id=runs.run_id AND f.signal='verify'
    ORDER BY f.stamp DESC,f.direct DESC,f.seq DESC LIMIT 1) WHERE run_id IN """


def columns(db: sqlite3.Connection) -> set[str]:
    """What the table of facts has. Empty before the first one was read in."""
    return {row[1] for row in db.execute("PRAGMA table_info(run_facts)")}


def settle(db: sqlite3.Connection, runs: list[str]) -> None:
    """Apply the current rule to runs whose checks were joined earlier."""
    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='run_facts'").fetchone():
        db.execute(
            _SETTLE
            + """(SELECT run_id FROM run_facts WHERE signal='verify'
              AND run_id IN (SELECT value FROM json_each(?)))""",
            (json.dumps(runs),),
        )


def _join(db: sqlite3.Connection, facts: list[Fact]) -> None:
    # Times from the harness have only second precision. A boundary can
    # cover two runs. Keep no candidate in that case. An explicit reviewer
    # run must match the thread, and may be reported well after completion.
    # Sweep the start/end boundaries once per touched thread. Adding and
    # removing a rowid leaves that exact rowid whenever just one run is open.
    # This avoids pairing every receipt with every run on a busy thread.
    db.execute(
        """CREATE TEMP TABLE candidates AS
        WITH batch AS MATERIALIZED (
          SELECT key AS item,value->>0 signal,value->>1 link,value->>2 thread,value->>3 exact,
                 value->>4 stamp,value->>5 seq,value->>6 ok,value->>7 verdict,value->>8 direct
          FROM json_each(?)),
        spans AS MATERIALIZED (
          SELECT thread_id,rowid AS id,CAST(started_at AS INTEGER) AS lo,
                 CAST(completed_at AS INTEGER)+1 AS hi FROM runs
            WHERE thread_id IN (SELECT thread FROM batch WHERE exact='')
             AND started_at IS NOT NULL),
        points(thread,ts,delta,identity_delta,item) AS (
          SELECT thread_id,lo,1,id,NULL FROM spans
          UNION ALL SELECT thread_id,hi,-1,-id,NULL FROM spans WHERE hi IS NOT NULL
          UNION ALL SELECT thread,stamp,0,0,item FROM batch WHERE exact=''),
        coverage AS (
          SELECT item,SUM(delta) OVER w AS n,SUM(identity_delta) OVER w AS id
            FROM points WINDOW w AS (PARTITION BY thread ORDER BY ts RANGE UNBOUNDED PRECEDING)),
        matched AS (
          SELECT item,r.run_id FROM coverage c JOIN runs r ON r.rowid=c.id
            WHERE c.item IS NOT NULL AND c.n=1
          UNION ALL SELECT b.item,r.run_id FROM batch b JOIN runs r
            ON r.run_id=b.exact AND r.thread_id=b.thread WHERE b.exact<>'')
        SELECT b.signal,b.link,b.stamp,b.seq,b.ok,b.verdict,b.direct,r.run_id,r.attempt
        FROM matched m JOIN batch b USING(item) JOIN runs r USING(run_id)""",
        (json.dumps(facts),),
    )
    # A check that was given to a run still at work goes to the next one, once that is known.
    left = db.execute("""SELECT f.run_id FROM candidates c JOIN run_facts f USING(signal,link)
        WHERE signal='verify' AND f.run_id<>c.run_id""").fetchall()
    db.execute("""INSERT INTO run_facts(signal,link,stamp,seq,ok,verdict,direct,run_id,attempt)
        SELECT signal,link,stamp,seq,ok,verdict,direct,run_id,attempt FROM candidates WHERE true
        ON CONFLICT(signal,link) DO UPDATE SET stamp=excluded.stamp,seq=excluded.seq,
         ok=excluded.ok,verdict=excluded.verdict,direct=excluded.direct,run_id=excluded.run_id,
         attempt=excluded.attempt
        WHERE excluded.direct>=run_facts.direct""")
    db.execute(
        _SETTLE
        + """(SELECT run_id FROM candidates WHERE signal='verify'
          UNION SELECT value FROM json_each(?))""",
        (json.dumps([run for (run,) in left]),),
    )
    db.execute("DROP TABLE candidates")


def reconcile(
    db: sqlite3.Connection, *, size: int, until: int = sys.maxsize
) -> dict[str, Any]:
    """One bounded page from telemetry, up to that event, and one receipt shard per call."""
    config = paths.resolve()
    event_file = telemetry.db_path(config)
    root = config.state / "receipts"
    result: dict[str, Any] = {
        "facts_errors": 0,
        "facts_more": False,
        "facts_read": 0,
        "facts_left": 0,  # files of receipts that this pass has not read to their end
    }
    if not event_file.exists() and not root.exists():
        return result
    db.execute("""CREATE TABLE IF NOT EXISTS run_facts(
        signal TEXT,link TEXT,stamp INTEGER,seq INTEGER,ok INTEGER,verdict TEXT,
        direct INTEGER,run_id TEXT,attempt TEXT,PRIMARY KEY(signal,link)) STRICT""")
    if "attempt" not in columns(db):
        db.execute("ALTER TABLE run_facts ADD COLUMN attempt TEXT")
    db.execute(
        """CREATE INDEX IF NOT EXISTS evidence_run ON run_facts(run_id,signal,stamp,direct DESC,seq)"""
    )
    db.execute("""CREATE TABLE IF NOT EXISTS fact_cursor(
        id INTEGER PRIMARY KEY,telemetry INTEGER,shard TEXT,position INTEGER) STRICT""")
    cursor = db.execute(
        "SELECT telemetry,shard,position FROM fact_cursor WHERE id=1"
    ).fetchone()
    after, shard, position = cursor or (0, "", 0)
    facts: list[Fact] = []
    try:
        if event_file.is_symlink():
            raise OSError
        if event_file.exists():
            found = _events(event_file, after, until, size)
            events, after, result["facts_more"] = found
            facts.extend(events)
    except OSError, sqlite3.Error, TypeError, ValueError:
        result["facts_errors"] += 1
    try:
        if root.is_symlink():
            raise OSError
        shards = sorted(
            p.stem
            for p in root.glob("*.sqlite3")
            if re.fullmatch("[a-f0-9]{64}", p.stem)
        )
        if shards:
            current = next((key for key in shards if key >= shard), shards[0])
            file = root / (current + ".sqlite3")
            index = shards.index(current)
            next_key = shards[index + 1] if index + 1 < len(shards) else ""
            prior = position if current == shard else 0
            shard, position = next_key, 0
            result["facts_left"] = len(shards) - index - 1
            if file.is_symlink():
                raise OSError
            extra, position, more = _shard(file, prior, size)
            facts.extend(extra)
            if more:
                shard = current
                result["facts_left"] += 1
    except OSError, sqlite3.Error, TypeError, ValueError:
        result["facts_errors"] += 1
    _join(db, facts)
    db.execute(
        "INSERT OR REPLACE INTO fact_cursor VALUES(1,?,?,?)", (after, shard, position)
    )
    result["facts_more"] = bool(result["facts_more"] or shard)
    result["facts_read"] = len(facts)
    return result
