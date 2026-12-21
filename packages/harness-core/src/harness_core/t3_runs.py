"""Read only selected T3 run facts. Never fetch a raw host payload."""

import os
import sqlite3
from collections.abc import Generator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, NamedTuple

from harness_core.catalog import valid_selector
from harness_core.errors import HarnessError


class ModelAt(NamedTuple):
    instance: str
    model: str
    source: Literal["executed", "declared"]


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
    if action == sqlite3.SQLITE_SELECT or (
        action == sqlite3.SQLITE_FUNCTION and column in ("json_extract", "julianday")
    ):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _check_shape(db: sqlite3.Connection) -> None:
    for table, columns in _COLUMNS.items():
        # harness: allow-loop-io fixed schema, independent of the number of runs
        info = db.execute(f"PRAGMA main.table_info({table})")
        shape = {row[1]: row[2].upper() for row in info}
        if not columns.items() <= shape.items():
            raise HarnessError("t3_run_schema")
    for index, keys in _INDEXES.items():
        # harness: allow-loop-io fixed schema, independent of the number of runs
        info = db.execute(f"PRAGMA main.index_info({index})")
        if tuple(row[2] for row in info) != keys:
            raise HarnessError("t3_run_schema")


def _deny(*_: object) -> int:
    return sqlite3.SQLITE_DENY


@contextmanager
def reader() -> Generator[sqlite3.Connection]:
    """Deny even allowlisted columns outside the adapter's fixed statements."""
    home = Path(os.environ.get("T3CODE_HOME") or Path.home() / ".t3")
    path = home / "userdata" / "statev2.sqlite"
    if not path.is_absolute() or not path.is_file() or path.is_symlink():
        raise HarnessError("t3_run_source_missing")
    with closing(
        sqlite3.connect(
            path.as_uri() + "?mode=ro", uri=True, timeout=0.25, cached_statements=0
        )
    ) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        _check_shape(db)
        db.set_authorizer(_deny)
        yield db


# Mirrors T3's latestProviderTurnForAttempt. A later turn without a
# reported model invalidates the previous turn's model for this lookup.
_MODEL = f"""
    json_extract(r.payload_json,'$.modelSelection.instanceId'),
    json_extract(r.payload_json,'$.modelSelection.model'),
    (SELECT json_extract(p.payload_json,'$.model')
       FROM {_TURNS} p INDEXED BY {_TURNS}_attempt_idx
      WHERE p.run_attempt_id=json_extract(r.payload_json,'$.activeAttemptId')
        AND p.thread_id=r.thread_id ORDER BY p.ordinal DESC LIMIT 1)
"""
_AT = f"""
    SELECT {_MODEL} FROM {_RUNS} r INDEXED BY {_RUNS}_thread_ordinal_idx
     WHERE r.thread_id=?1 AND r.status IN ('running','waiting','interrupted','completed','cancelled','failed')
       AND julianday(json_extract(r.payload_json,'$.startedAt')) <= julianday(?2)
       AND (r.completed_at IS NULL OR julianday(r.completed_at) >= julianday(?2))
     LIMIT 2
"""


def model_at(thread_id: str, instant: datetime | int | float) -> ModelAt | None:
    """Return the unique started run covering an aware instant or Unix second."""
    try:
        when = (
            instant
            if isinstance(instant, datetime)
            else datetime.fromtimestamp(instant, UTC)
        )
        if not thread_id or when.utcoffset() is None:
            return None
        with reader() as db:
            db.set_authorizer(_authorize)
            rows = db.execute(
                _AT, (thread_id, when.astimezone(UTC).isoformat())
            ).fetchall()
    except OSError, sqlite3.Error, ValueError, OverflowError, HarnessError:
        return None
    if len(rows) != 1:
        return None
    instance, declared, executed = rows[0]
    model = declared if executed is None else executed
    if (
        not isinstance(instance, str)
        or not isinstance(model, str)
        or not valid_selector(instance, model)
    ):
        return None
    return ModelAt(instance, model, "declared" if executed is None else "executed")
