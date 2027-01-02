import hashlib
import json
import os
import re
import sqlite3
import stat
import time
from collections.abc import Collection, Generator, Mapping, Sequence
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from itertools import batched
from pathlib import Path
from typing import Any, Final, Literal, NamedTuple, cast

from harness_core import files, paths
from harness_core.catalog import EFFORT_IDS, answers, credited, valid_selector
from harness_core.errors import HarnessError


class ModelAt(NamedTuple):
    instance: str
    model: str
    source: Literal["executed", "declared"]


type _Columns = Mapping[str, Mapping[str, str]]
type _Indexes = Mapping[str, tuple[str, ...]]

_RUNS = "orchestration_v2_projection_runs"
_TURNS = "orchestration_v2_projection_provider_turns"
_COLUMNS = {
    _RUNS: {
        "status": "TEXT",
        "thread_id": "TEXT",
        "ordinal": "INTEGER",
        "completed_at": "TEXT",
        "payload_json": "TEXT",
    },
    _TURNS: {
        "thread_id": "TEXT",
        "ordinal": "INTEGER",
        "run_attempt_id": "TEXT",
        "payload_json": "TEXT",
    },
}
_INDEXES = {
    _RUNS + "_thread_ordinal_idx": ("thread_id", "ordinal"),
    _TURNS + "_attempt_idx": ("run_attempt_id",),
}


def _authorize(
    action: int,
    name: str | None,
    column: str | None,
    schema: str | None,
    origin: str | None,
) -> int:
    if origin is not None or schema not in (None, "main"):
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_READ and name in _COLUMNS and column in _COLUMNS[name]:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_READ and name == "json_each" and column in ("value", "key", "type"):
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_SELECT or (action == sqlite3.SQLITE_FUNCTION and column in ("json_extract", "json_valid", "julianday")):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _check_shape(db: sqlite3.Connection, columns: _Columns, indexes: _Indexes) -> None:
    for table, wanted in columns.items():
        # harness: allow-loop-io fixed schema, independent of the number of runs
        info = db.execute(f"PRAGMA main.table_info({table})")
        shape = {row[1]: row[2].upper() for row in info}
        if not wanted.items() <= shape.items():
            raise HarnessError("t3_run_schema")
    for index, keys in indexes.items():
        # harness: allow-loop-io fixed schema, independent of the number of runs
        info = db.execute(f"PRAGMA main.index_info({index})")
        if tuple(row[2] for row in info) != keys:
            raise HarnessError("t3_run_schema")


_fits: set[tuple[object, ...]] = set()


def _deny(*_: object) -> int:
    return sqlite3.SQLITE_DENY


def _source() -> tuple[Path, os.stat_result]:
    home = paths.t3_home()
    if not home.is_absolute():
        raise HarnessError("t3_run_source_missing")
    path = home / "userdata" / "statev2.sqlite"
    uid = os.geteuid()
    try:
        for directory in (home, path.parent):
            info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid:
                raise HarnessError("t3_run_source_missing")
        info = path.lstat()
    except OSError:
        raise HarnessError("t3_run_source_missing") from None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != uid or info.st_nlink != 1:
        raise HarnessError("t3_run_source_missing")
    return path, info


@contextmanager
def _open(
    columns: _Columns, indexes: _Indexes, wait: float = 0.25, *, stable: bool = False, review_return: bool = False, desk_command: bool = False
) -> Generator[sqlite3.Connection]:
    path, info = _source()
    with files.connection(
        path,
        wait,
        lambda: sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=wait, cached_statements=0),
    ) as db:
        if not os.path.samestat(info, _source()[1]):
            raise HarnessError("t3_run_source_missing")
        db.set_authorizer(None)
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        shape = (
            *(
                info.st_dev,
                info.st_ino,
                *db.execute("PRAGMA schema_version").fetchone(),
            ),
            *(repr(columns), repr(indexes), review_return, desk_command),
        )
        if shape not in _fits:
            _check_shape(db, columns, indexes)
            if review_return:
                _check_review_return(db, indexes)
            if desk_command:
                _check_desk_command(db, indexes)
            _fits.add(shape)
        db.execute("PRAGMA main.table_info(json_each)")
        stamp = db.execute("PRAGMA data_version").fetchone()[0] if stable else None
        yield db
        db.set_authorizer(None)
        db.rollback()
        if stable:
            current = db.execute("PRAGMA data_version").fetchone()[0]
            if current != stamp or not os.path.samestat(info, _source()[1]):
                raise HarnessError("t3_run_source_changed")
        db.set_authorizer(_deny)


@contextmanager
def reader(*, ledger: bool = False, stable: bool = False) -> Generator[sqlite3.Connection]:
    columns, indexes = (_SYNC_COLUMNS, _SYNC_INDEXES) if ledger else (_COLUMNS, _INDEXES)
    with _open(columns, indexes, stable=stable) as db:
        if ledger:
            _check_sync(db)
        db.set_authorizer(_deny)
        yield db


def tokens_of(turn: str) -> str:
    payload = f"{turn}.payload_json"

    def of(*keys: str) -> str:
        return " + ".join(f"coalesce(json_extract({payload}, '$.{key}'), 0)" for key in keys)

    whole = of(*(f"turnTokenUsage.{key}" for key in ("inputTokens", "outputTokens", "otherUsage.inputTokens", "otherUsage.outputTokens")))
    return (
        f"CASE WHEN NOT json_valid({payload}) THEN 0 WHEN json_extract({payload}, '$.turnTokenUsage.inputTokens') IS NULL "
        f"THEN {of('tokenUsage.inputTokens', 'tokenUsage.outputTokens')} ELSE {whole} END"
    )


@contextmanager
def table_reader(
    columns: _Columns,
    indexes: _Indexes,
    *,
    functions: Collection[str],
    queries: Collection[str] = (),
    rowids: Collection[str] = (),
    wait: float = 0.25,
    review_return: bool = False,
    desk_command: bool = False,
) -> Generator[sqlite3.Connection]:
    allowed = {**columns, "json_each": ("value",)}

    def authorize(
        action: int,
        name: str | None,
        column: str | None,
        schema: str | None,
        origin: str | None,
    ) -> int:
        if (origin is None or origin in queries) and schema in (None, "main"):
            if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE):
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_READ and name in allowed and (column in allowed[name] or column == "ROWID" and name in rowids):
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_FUNCTION and column in functions:
                return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    with _open(columns, indexes, wait, review_return=review_return, desk_command=desk_command) as db:
        db.set_authorizer(authorize)
        yield db


def thread_of(driver: str, session: str) -> str:
    return threads_of(driver, [session]).get(session, "")


def threads_of(driver: str, sessions: Collection[str]) -> dict[str, str]:
    table = "orchestration_v2_projection_provider_threads"
    columns: _Columns = {table: dict.fromkeys(("thread_id", "driver", "updated_at", "payload_json"), "TEXT")}
    native = "CASE WHEN json_valid(payload_json) THEN json_extract(payload_json, '$.nativeThreadRef.nativeId') END"
    ask = f"SELECT its.value, thread_id FROM json_each(?) its CROSS JOIN {table} WHERE driver=? AND {native}=its.value AND {native} IS NOT NULL ORDER BY updated_at"
    with table_reader(columns, {}, functions=("json_extract", "json_valid")) as db:
        return dict(db.execute(ask, (json.dumps([*sessions]), driver)).fetchall())


def _field(row: str, path: str) -> str:
    return f"""CASE WHEN json_valid({row}.payload_json) THEN json_extract({row}.payload_json,'{path}')
      WHEN {row}.payload_json IS NOT NULL THEN '' END"""


def _turn(field: str, *, second: bool = False) -> str:
    return f"""(SELECT {field}
       FROM {_TURNS} p INDEXED BY {_TURNS}_attempt_idx
      WHERE p.run_attempt_id={_field("r", "$.activeAttemptId")}
        AND p.thread_id=r.thread_id ORDER BY p.ordinal DESC LIMIT 1{" OFFSET 1" if second else ""})"""


_MODEL = f"""
    {_field("r", "$.modelSelection.instanceId")},
    {_field("r", "$.modelSelection.model")},
    {_turn(_field("p", "$.model"))}
"""
_AT = f"""
    SELECT pairs.key, {_MODEL}
      FROM json_each(?1) pairs CROSS JOIN {_RUNS} r INDEXED BY {_RUNS}_thread_ordinal_idx
     WHERE r.thread_id=json_extract(pairs.value,'$[0]') AND r.status IN ('running','waiting','interrupted','completed','cancelled','failed')
       AND julianday({_field("r", "$.startedAt")}) <= julianday(json_extract(pairs.value,'$[1]'))
       AND ((r.status IN ('running','waiting') AND r.completed_at IS NULL)
         OR julianday(r.completed_at) >= julianday(json_extract(pairs.value,'$[1]')))
"""

type Instant = datetime | int | float


def _model(instance: object, declared: object, executed: object) -> ModelAt | None:
    model = declared if executed is None else executed
    if not isinstance(instance, str) or not isinstance(model, str) or not valid_selector(instance, model):
        return None
    return ModelAt(instance, model, "declared" if executed is None else "executed")


@contextmanager
def deadline(db: sqlite3.Connection, until: float | None) -> Generator[None]:
    if until is None:
        yield
        return
    if time.monotonic() >= until:
        raise TimeoutError
    db.set_progress_handler(lambda: time.monotonic() >= until, 10_000)
    try:
        yield
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT:
            raise TimeoutError from exc
        raise
    finally:
        db.set_progress_handler(None, 0)


def models_at(
    pairs: Sequence[tuple[str, Instant]],
    *,
    until: float | None = None,
) -> dict[tuple[str, float], ModelAt | None]:
    requested: dict[tuple[str, float], str] = {}
    result: dict[tuple[str, float], ModelAt | None] = {}
    for thread, instant in pairs:
        try:
            if isinstance(instant, datetime):
                if instant.utcoffset() is None:
                    continue
                stamp = instant.timestamp()
                when = instant.astimezone(UTC)
            else:
                stamp = float(instant)
                result[thread, stamp] = None
                when = datetime.fromtimestamp(stamp, UTC)
            result[thread, stamp] = None
            if thread:
                requested[thread, stamp] = when.isoformat()
        except ValueError, OverflowError, OSError:
            continue
    if not requested:
        return result
    try:
        with reader() as db, deadline(db, until):
            db.set_authorizer(_authorize)
            for page in batched(requested, 1000):
                data = json.dumps([(key[0], requested[key]) for key in page])
                seen: set[int] = set()
                rows = db.execute(_AT, (data,))
                for pos, instance, declared, executed in rows:
                    result[page[pos]] = None if pos in seen else _model(instance, declared, executed)
                    seen.add(pos)
    except TimeoutError:
        if until is not None:
            raise
        return dict.fromkeys(result)
    except OSError, sqlite3.Error, ValueError, OverflowError, HarnessError:
        return dict.fromkeys(result)
    return result


def model_at(thread_id: str, instant: Instant) -> ModelAt | None:
    return next(iter(models_at([(thread_id, instant)]).values()), None)


_THREADS = "orchestration_v2_projection_threads"
_ERRORS = "orchestration_v2_projection_turn_items"
_FAILED = _ERRORS + "_failed_error_idx"
_SYNC_COLUMNS = {
    **_COLUMNS,
    _RUNS: {**_COLUMNS[_RUNS], "run_id": "TEXT", "requested_at": "TEXT"},
    _THREADS: {"thread_id": "TEXT", "project_id": "TEXT", "payload_json": "TEXT"},
    _ERRORS: {
        name: "INTEGER" if name == "ordinal" else "TEXT"
        for name in (
            "thread_id",
            "run_id",
            "node_id",
            "type",
            "status",
            "updated_at",
            "ordinal",
            "turn_item_id",
            "payload_json",
        )
    },
    "effect_sql_migrations": {"migration_id": "INTEGER"},
}
_SYNC_INDEXES = {
    **_INDEXES,
    _FAILED: (
        "thread_id",
        "run_id",
        "node_id",
        "updated_at",
        "ordinal",
        "turn_item_id",
    ),
}
FINISHED = ("completed", "failed", "cancelled", "interrupted", "rolled_back")
_ACTIVE = ("preparing", "queued", "starting", "running", "waiting")
TESTED_MIGRATION = 164


def working_in(folders: Collection[str]) -> dict[str, list[str]]:
    if not folders:
        return {}
    found: dict[str, list[str]] = {}
    try:
        with reader() as db:
            db.set_authorizer(_sync_authorize)
            for folder, thread in db.execute(
                f"""SELECT {_field("t", "$.worktreePath")} AS folder, t.thread_id FROM {_THREADS} t
                     WHERE folder IN (SELECT value FROM json_each(?1))
                       AND {_field("t", "$.archivedAt")} IS NULL
                       AND {_field("t", "$.deletedAt")} IS NULL ORDER BY t.thread_id""",
                (json.dumps(sorted(folders)),),
            ):
                found.setdefault(folder, []).append(thread)
    except OSError, sqlite3.Error, HarnessError:
        return {}
    return found


def _checkouts() -> list[tuple[str, str, bool, str | None]]:
    turn = f"""SELECT 1 FROM {_RUNS} r INDEXED BY {_RUNS}_thread_ordinal_idx
                WHERE r.thread_id = t.thread_id AND r.status IN {_ACTIVE}"""
    ended = f"""{_field("t", "$.archivedAt")} IS NOT NULL OR {_field("t", "$.deletedAt")} IS NOT NULL OR {_field("t", "$.settledOverride")} IS 'settled'"""
    with reader() as db, deadline(db, time.monotonic() + 5):
        db.set_authorizer(_sync_authorize)
        return db.execute(
            f"""SELECT json_extract(t.payload_json, '$.worktreePath') AS folder, {_field("t", "$.branch")},
                       NOT ({ended}) OR EXISTS ({turn}),
                       CASE WHEN {_field("t", "$.deletedAt")} IS NOT NULL THEN {_field("t", "$.deletedAt")}
                            WHEN {_field("t", "$.archivedAt")} IS NOT NULL THEN {_field("t", "$.archivedAt")}
                            ELSE {_field("t", "$.settledAt")} END
                  FROM {_THREADS} t WHERE folder IS NOT NULL"""
        ).fetchall()


def held() -> tuple[set[str], set[str]]:
    rows = [row for row in _checkouts() if row[2]]
    return {os.path.realpath(r[0]) for r in rows}, {r[1] for r in rows if r[1]}


def checkout_holds(cutoff: float) -> dict[str, dict[str, str]]:
    result: dict[str, dict[str, str]] = {}
    for folder, branch, busy, end in _checkouts():
        at = result.setdefault(os.path.realpath(folder), {})
        why = "recent_or_undated"
        with suppress(ValueError, TypeError, HarnessError):
            if 0 < (_seconds(end) or 0) <= cutoff:
                why = ""
        at[branch] = "active" if busy else at.get(branch) or why
    return result


def _check_desk_command(db: sqlite3.Connection, indexes: _Indexes) -> None:
    lookups = """
        WITH owners(tbl) AS (VALUES (?1), (?2))
        SELECT o.tbl, i.name, i.origin, i."unique", i.partial, k.name, k.coll, k."desc"
          FROM owners o CROSS JOIN pragma_index_list(o.tbl, 'main') i
          CROSS JOIN pragma_index_xinfo(i.name, 'main') k
         WHERE k.key = 1 AND (i.origin = 'pk' OR i.name IN (SELECT value FROM json_each(?3)))
    """
    primary: dict[str, list[str]] = {_RUNS: [], _ERRORS: []}
    found: dict[str, tuple[int, int]] = {}
    for table, name, origin, unique, partial, key, collation, descending in db.execute(lookups, (_RUNS, _ERRORS, json.dumps(list(indexes)))):
        if collation != "BINARY" or descending:
            raise HarnessError("t3_run_schema")
        if origin == "pk":
            primary[table].append(key)
        elif name.startswith(table + "_"):
            found[name] = unique, partial
    if primary != {_RUNS: ["run_id"], _ERRORS: ["turn_item_id"]}:
        raise HarnessError("t3_run_schema")
    if not indexes:
        return

    pending = _ERRORS + "_shell_pending_idx"
    if found != {_RUNS + "_thread_ordinal_idx": (1, 0), pending: (0, 1)}:
        raise HarnessError("t3_run_schema")
    fields = db.execute(f"PRAGMA main.table_info({_RUNS})")
    if not {"thread_id", "ordinal"} <= {row[1] for row in fields if row[3]}:
        raise HarnessError("t3_run_schema")

    def predicate(sql: str) -> list[str]:
        where = re.split(r"\bWHERE\b", sql, maxsplit=1, flags=re.IGNORECASE)[-1]
        return [word if word.startswith("'") else word.lower() for word in re.findall(r"'(?:''|[^'])*'|\w+|\S", where, re.ASCII)]

    row = db.execute("SELECT sql FROM main.sqlite_schema WHERE type='index' AND name=?", (pending,)).fetchone()
    if not row or predicate(row[0]) != predicate(
        "type IN ('command_execution', 'dynamic_tool', 'subagent') AND status NOT IN ('completed', 'interrupted', 'failed', 'cancelled')"
    ):
        raise HarnessError("t3_run_schema")


def _check_review_return(db: sqlite3.Connection, indexes: _Indexes) -> None:
    fields = db.execute(f"PRAGMA main.table_info({_RUNS})")
    if not {"thread_id", "ordinal"} <= {row[1] for row in fields if row[3]}:
        raise HarnessError("t3_run_schema")

    requests = "orchestration_v2_projection_runtime_requests"
    stop, usage = _ERRORS + "_stop_request_idx", _ERRORS + "_usage_limit_idx"
    required_flags = {
        _RUNS + "_thread_ordinal_idx": (1, 0),
        _RUNS + "_thread_status_idx": (0, 0),
        requests + "_thread_status_idx": (0, 0),
        stop: (0, 1),
        usage: (0, 1),
    }
    lookups = """
        WITH owners(tbl) AS (VALUES (?1), (?2), (?3), (?4), (?5))
        SELECT o.tbl, i.name, i."unique", i.partial, i.origin, k.name, k.coll
          FROM owners o CROSS JOIN pragma_index_list(o.tbl, 'main') i
          CROSS JOIN pragma_index_xinfo(i.name, 'main') k
         WHERE k.key = 1 AND ((i.origin = 'pk' AND o.tbl IN (?1, ?2)) OR i.name IN (SELECT value FROM json_each(?6)))
    """
    owners = (_THREADS, _RUNS, requests, _ERRORS, "orchestration_v2_projection_provider_threads")
    primary: dict[str, list[str]] = {_THREADS: [], _RUNS: []}
    found: dict[str, tuple[int, int]] = {}
    for table, name, unique, partial, origin, key, collation in db.execute(lookups, (*owners, json.dumps(list(indexes)))):
        if (origin == "pk" or name in required_flags) and collation != "BINARY":
            raise HarnessError("t3_run_schema")
        if origin == "pk":
            primary[table].append(key)
        elif name.startswith(table + "_"):
            found[name] = unique, partial
    if primary != {_THREADS: ["thread_id"], _RUNS: ["run_id"]}:
        raise HarnessError("t3_run_schema")
    if found.keys() != indexes.keys() or not required_flags.items() <= found.items():
        raise HarnessError("t3_run_schema")

    def predicate(sql: str) -> list[str]:
        where = re.split(r"\bWHERE\b", sql, maxsplit=1, flags=re.IGNORECASE)[-1]
        return [word if word.startswith("'") else word.lower() for word in re.findall(r"'(?:''|[^'])*'|\w+|\S", where, re.ASCII)]

    query = "SELECT name, sql FROM main.sqlite_schema WHERE type='index' AND name IN (?, ?)"
    predicates = {name: predicate(sql) for name, sql in db.execute(query, (stop, usage))}
    if predicates != {
        stop: predicate("type = 'run_interrupt_request'"),
        usage: predicate(
            "type = 'error' AND status = 'failed' AND CASE WHEN json_valid(payload_json) "
            "THEN json_extract(payload_json, '$.failure.class') = 'usage_limit' ELSE 0 END"
        ),
    }:
        raise HarnessError("t3_run_schema")


def _check_sync(db: sqlite3.Connection) -> None:
    for table, key in ((_THREADS, "thread_id"), (_RUNS, "run_id")):
        fields = db.execute(f"PRAGMA main.table_info({table})")
        if [r[1] for r in fields if r[5]] != [key]:
            raise HarnessError("t3_run_schema")
    row = db.execute("SELECT sql FROM sqlite_schema WHERE type='index' AND name=?", (_FAILED,)).fetchone()
    if not row or not re.search(r"\bWHERE\s+type\s*=\s*'error'\s+AND\s+status\s*=\s*'failed'\s*$", row[0], re.I):
        raise HarnessError("t3_run_schema")


def _sync_authorize(
    action: int,
    name: str | None,
    column: str | None,
    schema: str | None,
    origin: str | None,
) -> int:
    if origin is None and schema in (None, "main"):
        if action == sqlite3.SQLITE_READ and (
            (name in _SYNC_COLUMNS and column in _SYNC_COLUMNS[name])
            or (name == _RUNS and column in ("ROWID", ""))
            or (name == "effect_sql_migrations" and column == "")
        ):
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_FUNCTION and column in (
            "max",
            "json_type",
            "workspace_digest",
            "typeof",
            "count",
        ):
            return sqlite3.SQLITE_OK
    return _authorize(action, name, column, schema, origin)


def indexes() -> set[str]:
    with _open({}, {}) as db:
        ask = "SELECT name FROM sqlite_master WHERE type = 'index'"
        return {name for (name,) in db.execute(ask)}


def status() -> str:
    try:
        with reader(ledger=True):
            return "ok"
    except HarnessError as exc:
        return "source_missing" if exc.code == "t3_run_source_missing" else "shape_refused"
    except sqlite3.Error as exc:
        return "locked" if getattr(exc, "sqlite_errorcode", 0) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) else "shape_refused"
    except OSError:
        return "source_missing"


_LIMIT = f"""
    SELECT {_field("e", "$.failure.resetAt")} FROM {_ERRORS} e
     WHERE e.thread_id = ?1 AND e.type='error' AND e.status='failed'
       AND e.run_id = (SELECT r.run_id FROM {_RUNS} r INDEXED BY {_RUNS}_thread_ordinal_idx
                        WHERE r.thread_id = ?1 ORDER BY r.ordinal DESC LIMIT 1)
       AND {_field("e", "$.failure.class")} = 'usage_limit'
     ORDER BY e.updated_at DESC LIMIT 1
"""


def full_until(thread: str) -> float | None:
    try:
        with reader(ledger=True) as db:
            db.set_authorizer(_sync_authorize)
            row = db.execute(_LIMIT, (thread,)).fetchone()
            return (_seconds(row[0]) or 0.0) if row else None
    except OSError, ValueError, sqlite3.Error, HarnessError:
        return None


class Page(NamedTuple):
    rows: list[tuple[Any, ...]]
    high: int
    before: int
    more: bool
    migration: int
    missing: int
    rejected: list[tuple[str | None, str | None, int | None]]


CONTENT_FILTER_CODES: Final[tuple[str, ...]] = (
    "content_filter",
    "contentFilter",
    "content_policy_violation",
    "cyberPolicy",
)


_READING = 3


def run_rules_version() -> str:
    return hashlib.sha256(json.dumps([_READING, sorted(set(CONTENT_FILTER_CODES))]).encode()).hexdigest()[:16]


def _failures(db: sqlite3.Connection, ids: list[str]) -> dict[str, str]:
    return dict(
        db.execute(
            f"""
        SELECT r.run_id, (SELECT CASE WHEN NOT json_valid(e.payload_json) THEN 'unreadable'
          WHEN json_extract(e.payload_json,'$.failure.class')='usage_limit' THEN 'rate_limit'
          WHEN json_extract(e.payload_json,'$.failure.class')='transport_error' THEN 'transport'
          WHEN json_extract(e.payload_json,'$.failure.code') IN (SELECT value FROM json_each(?2)) THEN 'content_filter'
          ELSE 'other' END
          FROM {_ERRORS} e INDEXED BY {_FAILED}
          WHERE e.type='error' AND e.status='failed'
            AND e.thread_id=r.thread_id AND e.run_id=r.run_id
            AND e.node_id IS {_field("r", "$.rootNodeId")}
          ORDER BY e.updated_at DESC,e.ordinal DESC,e.turn_item_id DESC LIMIT 1)
        FROM {_RUNS} r WHERE r.run_id IN (SELECT value FROM json_each(?1))
          AND r.status='failed'""",
            (json.dumps(ids), json.dumps(CONTENT_FILTER_CODES)),
        )
    )


_LISTED = """CASE WHEN json_valid(p.payload_json) THEN CASE
    WHEN json_type(p.payload_json,'$.turnTokenUsage.models')='array'
      THEN json_extract(p.payload_json,'$.turnTokenUsage.models')
    WHEN json_type(p.payload_json,'$.turnTokenUsage.models')<>'null' THEN '0' END END"""
_WHOLE = "CASE WHEN json_valid(r.payload_json) THEN r.payload_json ELSE '{}' END"
WORK: Final = (
    "assistant_message",
    "reasoning",
    "proposed_plan",
    "todo_list",
    "file_change",
    "command_execution",
    "file_search",
    "web_search",
    "dynamic_tool",
    "subagent",
    "compaction",
    "approval_request",
    "user_input_request",
)
_EFFORT = f"""FROM json_each({_WHOLE},'$.modelSelection.options') o
         WHERE CASE WHEN typeof(o.key)='text' THEN o.key
                    WHEN o.type='object' THEN json_extract(o.value,'$.id') END
               IN (SELECT value FROM json_each(?2))"""
_ROWS = f"""
SELECT r.run_id, r.thread_id, r.ordinal, {_field("t", "$.lineage.parentThreadId")},
       workspace_digest(t.project_id), {_MODEL}, {_turn(_LISTED)},
       (SELECT CASE o.type WHEN 'object' THEN json_extract(o.value,'$.value') ELSE o.value END
          {_EFFORT} LIMIT 1),
       r.requested_at,{_field("r", "$.startedAt")},r.completed_at,r.status,
       json_type({_WHOLE},'$.startedAt'),json_type({_WHOLE},'$.modelSelection.options'),
       CASE r.status WHEN 'failed' THEN EXISTS(SELECT 1 FROM {_ERRORS} w
         WHERE w.thread_id=r.thread_id AND w.run_id=r.run_id
           AND w.type IN ({",".join(f"'{kind}'" for kind in WORK)})) END,
       {_field("r", "$.activeAttemptId")}
  FROM {_RUNS} r LEFT JOIN {_THREADS} t ON t.thread_id=r.thread_id
 WHERE r.run_id IN (SELECT value FROM json_each(?1))
"""
_ID = re.compile(r"(?:[a-zA-Z0-9._:+-]|%3[aA]|%25)+")


def _seconds(raw: str | None) -> float | None:
    if raw is None:
        return None
    when = datetime.fromisoformat(raw)
    if when.utcoffset() is None:
        raise HarnessError("t3_run_schema")
    return when.timestamp()


def _names(raw: object) -> list[str] | None:
    if raw is None:
        return []
    try:
        names: object = json.loads(raw) if isinstance(raw, str) else None
    except ValueError:
        return None
    if not isinstance(names, list):
        return None
    listed = [n for n in cast(list[object], names) if isinstance(n, str)]
    whole = len(listed) == len(cast(list[object], names))
    return listed if whole and all(valid_selector("t3", n) for n in listed) else None


def _normalize(row: sqlite3.Row, failures: dict[str, str]) -> tuple[Any, ...]:
    (
        run,
        thread,
        ordinal,
        parent,
        digest,
        instance,
        declared,
        executed,
        answered,
        effort,
        requested,
        started,
        completed,
        state,
        start_type,
        opts,
        worked,
        attempt,
    ) = row
    if (
        not _ID.fullmatch(run)
        or not _ID.fullmatch(thread)
        or (parent is not None and not _ID.fullmatch(parent))
        or not isinstance(ordinal, int)
        or ordinal < 1
        or start_type not in ("text", "null")
        or opts not in (None, "null", "array", "object")
        or not valid_selector(instance, declared, effort)
        or (executed is not None and not valid_selector(instance, executed))
        or requested is None
        or failures.get(run) == "unreadable"
    ):
        raise HarnessError("t3_run_schema")
    if state not in FINISHED + _ACTIVE:
        state = "unknown"
    stop = {
        "completed": "ok",
        "failed": failures.get(run) or "other",
        "cancelled": "cancelled",
        "interrupted": "interrupted",
        "rolled_back": "other",
    }.get(state)
    names = _names(answered)
    model, line = credited(declared, executed, names)
    return (
        run,
        thread,
        ordinal,
        parent,
        digest,
        instance,
        declared,
        model,
        None if names is None else line,
        effort,
        _seconds(requested),
        _seconds(started),
        _seconds(completed),
        state,
        stop,
        answers(executed, names, failures.get(run) == "other" and worked == 0),
        attempt if isinstance(attempt, str) and _ID.fullmatch(attempt) else None,
    )


def read_page(
    *,
    high: int | None,
    before: int,
    refresh: list[str],
    floor: float,
    size: int,
    salt: bytes,
) -> Page:
    try:
        with reader(ledger=True) as db:
            _prepare(db, salt)
            migration = db.execute("SELECT max(migration_id) FROM effect_sql_migrations").fetchone()[0]
            maximum = int(db.execute(f"SELECT max(rowid) FROM {_RUNS}").fetchone()[0] or 0)
            if type(migration) is not int or (high is not None and maximum < high):
                raise HarnessError("t3_run_source_changed")
            if high is None:
                high = maximum
                before = maximum + 1
            back = db.execute(
                f"SELECT rowid,run_id,requested_at FROM {_RUNS} WHERE rowid<? ORDER BY rowid DESC LIMIT ?",
                (before, size),
            ).fetchall()
            new = db.execute(
                f"SELECT rowid,run_id,requested_at FROM {_RUNS} WHERE rowid>? ORDER BY rowid LIMIT ?",
                (high, size),
            ).fetchall()
            overlap = db.execute(
                f"SELECT rowid,run_id,requested_at FROM {_RUNS} WHERE rowid<=? ORDER BY rowid DESC LIMIT ?",
                (high, size),
            ).fetchall()
            before = back[-1][0] if len(back) == size else 0
            high = int(new[-1][0]) if new else high
            ids = set(refresh)
            for _, run, raw in back + new + overlap:
                try:
                    instant = _seconds(raw)
                except HarnessError, TypeError, ValueError, OverflowError, OSError:
                    instant = None
                if instant is None or instant >= floor:
                    ids.add(run)
            rows, rejected = _collect(db, ids)
            return Page(
                rows,
                high,
                before,
                bool(before or high < maximum),
                migration,
                len(ids) - len(rows) - len(rejected),
                rejected,
            )
    except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError) as exc:
        if isinstance(exc, sqlite3.Error) and getattr(exc, "sqlite_errorcode", 0) in (
            sqlite3.SQLITE_BUSY,
            sqlite3.SQLITE_LOCKED,
        ):
            raise HarnessError("t3_run_locked") from None
        raise HarnessError("t3_run_schema") from None


def source_id(salt: bytes) -> str:
    _, info = _source()
    return hashlib.sha256(salt + f"{info.st_dev}:{info.st_ino}".encode()).hexdigest()


def run_at_cursor(high: int) -> tuple[str, str] | None:
    try:
        with reader(ledger=True, stable=True) as db:
            db.set_authorizer(_sync_authorize)
            return db.execute(f"SELECT run_id,thread_id FROM {_RUNS} WHERE rowid=?", (high,)).fetchone()
    except sqlite3.Error, OSError, HarnessError:
        return None


def _prepare(db: sqlite3.Connection, salt: bytes) -> None:
    def digest(key: str | None) -> str | None:
        return hashlib.sha256(salt + key.encode()).hexdigest() if key else None

    db.create_function("workspace_digest", 1, digest)
    db.set_authorizer(_sync_authorize)


def _collect(db: sqlite3.Connection, ids: set[str], *, proof: bool = False) -> tuple[list[tuple[Any, ...]], list[tuple[str | None, str | None, int | None]]]:
    failures = _failures(db, list(ids))
    if proof and not all(failures.values()):
        raise HarnessError("t3_run_failure_missing")
    db.row_factory = sqlite3.Row
    data = db.execute(_ROWS, (json.dumps(list(ids)), json.dumps(sorted(EFFORT_IDS))))
    rows: list[tuple[Any, ...]] = []
    rejected: list[tuple[str | None, str | None, int | None]] = []
    for row in data:
        try:
            rows.append(_normalize(row, failures))
        except HarnessError, ValueError, TypeError, OverflowError, OSError:
            run, thread, ordinal = row[:3]
            rejected.append(
                (
                    run if isinstance(run, str) and _ID.fullmatch(run) else None,
                    thread if isinstance(thread, str) and _ID.fullmatch(thread) else None,
                    ordinal if type(ordinal) is int else None,
                )
            )
    return rows, rejected


def _all_runs(db: sqlite3.Connection, size: int, until: float) -> Generator[list[tuple[Any, ...]]]:
    keys = db.execute(f"SELECT run_id FROM {_RUNS} ORDER BY run_id COLLATE BINARY")
    previous = ""
    for page in batched(keys, size):
        if time.monotonic() >= until:
            raise TimeoutError
        ids = [row[0] for row in page]
        if not all(isinstance(key, str) and _ID.fullmatch(key) for key in ids):
            raise HarnessError("t3_run_unreadable")
        distinct = set(ids)
        if previous == ids[0] or len(distinct) != len(ids):
            raise HarnessError("t3_run_ambiguous")
        previous = ids[-1]
        rows, rejected = _collect(db, distinct, proof=True)
        rows.sort(key=lambda row: row[0])
        if rejected or [row[0] for row in rows] != ids:
            raise HarnessError("t3_run_unreadable")
        yield rows


@contextmanager
def history(*, salt: bytes, high: int, migration: int, size: int, until: float) -> Generator[tuple[str, Generator[list[tuple[Any, ...]]]]]:
    host = source_id(salt)
    try:
        with reader(ledger=True, stable=True) as db, deadline(db, until):
            _prepare(db, salt)
            if host != source_id(salt):
                raise HarnessError("t3_run_source_changed")
            found = db.execute("SELECT max(migration_id) FROM effect_sql_migrations").fetchone()[0]
            if found != migration:
                raise HarnessError("t3_run_migration_changed")
            if db.execute(f"SELECT max(rowid) FROM {_RUNS}").fetchone()[0] != high:
                raise HarnessError("t3_run_cursor_changed")
            if db.execute(
                f"""SELECT 1 FROM {_RUNS} r WHERE (SELECT count(*) {_EFFORT})>1 OR
                    {_turn("p.ordinal")}={_turn("p.ordinal", second=True)} LIMIT 1""",
                (None, json.dumps(sorted(EFFORT_IDS))),
            ).fetchone():
                raise HarnessError("t3_run_ambiguous")
            yield host, _all_runs(db, size, until)
        if time.monotonic() >= until:
            raise TimeoutError
    except TimeoutError:
        raise
    except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError) as exc:
        if getattr(exc, "sqlite_errorcode", 0) in (
            sqlite3.SQLITE_BUSY,
            sqlite3.SQLITE_LOCKED,
        ):
            raise HarnessError("t3_run_locked") from None
        raise HarnessError("t3_run_schema") from None
