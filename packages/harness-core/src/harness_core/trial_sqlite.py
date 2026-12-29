import sqlite3
from pathlib import Path
from typing import Any, Literal

from harness_core import files, installation


def connect(path: Path, *, timeout: float, create: bool = False, isolation_level: Literal["DEFERRED"] | None = None) -> sqlite3.Connection:
    name = path.as_uri() + ("?mode=rwc" if create else "?mode=rw")
    if not installation.trial_store(path, Path(__file__)):
        return sqlite3.connect(name, uri=True, timeout=timeout, isolation_level=isolation_level)
    db = sqlite3.connect(name, uri=True, timeout=timeout, isolation_level=isolation_level, factory=_Trial, cached_statements=0)
    db.set_authorizer(db.authorize)
    return db


class _Trial(sqlite3.Connection):
    starting = False

    def authorize(self, action: int, name: str | None, field: str | None, schema: str | None, _: str | None) -> int:
        if action in (sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_SAVEPOINT):
            self.starting = False
        if schema == "temp" or (self.starting and self.in_transaction):
            return sqlite3.SQLITE_OK
        catalog = name == "sqlite_master" and action in (sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE)
        create = action in (sqlite3.SQLITE_CREATE_INDEX, sqlite3.SQLITE_CREATE_TRIGGER, sqlite3.SQLITE_CREATE_VTABLE)
        version = (
            action == sqlite3.SQLITE_PRAGMA
            and field is not None
            and (name or "").lower() in ("user_version", "schema_version", "writable_schema", "application_id")
        )
        if catalog or create or version or (action == sqlite3.SQLITE_ALTER_TABLE and name != "temp"):
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def _first(self, sql: str) -> bool:
        return not self.in_transaction and sql.lstrip()[:6].upper() == "CREATE" and not files.has_schema(self)

    def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
        if self._first(sql):
            with self:
                self.execute("BEGIN IMMEDIATE")
                return super().execute(sql, parameters)
        before = self.in_transaction
        cursor = super().execute(sql, parameters)
        if not before and self.in_transaction:
            self.starting = (
                not files.has_schema(self)
                and not super().execute("PRAGMA user_version").fetchone()[0]
                and not super().execute("PRAGMA schema_version").fetchone()[0]
            )
        return cursor

    def executescript(self, sql_script: str, /) -> sqlite3.Cursor:
        first, _, rest = sql_script.partition(";")
        if first.strip().upper() in ("BEGIN", "BEGIN IMMEDIATE", "BEGIN EXCLUSIVE", "BEGIN DEFERRED"):
            self.autocommit = True
            try:
                self.execute(first)
                return super().executescript(rest)
            finally:
                self.autocommit = sqlite3.LEGACY_TRANSACTION_CONTROL
        if self._first(sql_script):
            with self:
                return self.executescript("BEGIN IMMEDIATE;" + sql_script)
        return super().executescript(sql_script)
