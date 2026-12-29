import json
import os
import sqlite3
import stat
from collections.abc import Sequence
from pathlib import Path
from types import TracebackType
from typing import Final, Self, final

from harness_core import files
from harness_core.errors import HarnessError

from .model import LeakError

BUSY_TIMEOUT_S: Final = 5.0
_SCHEMA: Final = (
    "CREATE TABLE IF NOT EXISTS seen ("
    " blob_sha TEXT NOT NULL,"
    " ruleset_hash TEXT NOT NULL,"
    " PRIMARY KEY (ruleset_hash, blob_sha)"
    ") WITHOUT ROWID"
)
LOOKUP: Final = (
    "SELECT DISTINCT value FROM json_each(?1)"
    " WHERE NOT EXISTS (SELECT 1 FROM seen WHERE ruleset_hash = ?2 AND blob_sha = value)"
)
RECORD: Final = "INSERT OR IGNORE INTO seen(blob_sha, ruleset_hash) SELECT value, ?1 FROM json_each(?2)"


def _private_parent(path: Path) -> os.stat_result:
    info = path.parent.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != files.DIR_MODE
    ):
        raise OSError("unsafe_parent")
    return info


@final
class ScanCache:
    __slots__ = ("_conn",)

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    @classmethod
    def open(cls, path: Path) -> Self:
        conn = None
        try:
            path = path.absolute()
            parent = _private_parent(path)
            fd = files.open_private_append(path)
            try:
                conn = sqlite3.connect(
                    path.as_uri() + "?mode=rw",
                    uri=True,
                    timeout=BUSY_TIMEOUT_S,
                    isolation_level=None,
                )
                opened = os.fstat(fd)
                if (
                    not os.path.samestat(parent, _private_parent(path))
                    or not os.path.samestat(opened, path.lstat())
                    or opened.st_nlink != 1
                    or opened.st_uid != os.geteuid()
                    or stat.S_IMODE(opened.st_mode) != files.FILE_MODE
                ):
                    raise OSError("cache_changed")
            finally:
                os.close(fd)
            files.share_sqlite(conn)
            conn.execute(_SCHEMA)
        except OSError, sqlite3.Error, HarnessError:
            if conn is not None:
                conn.close()
            raise LeakError("leak_cache_unavailable", rule="G.2") from None
        return cls(conn)

    @property
    def connection(self) -> sqlite3.Connection:
        return self._conn

    def unseen(self, shas: Sequence[str], ruleset_hash: str) -> list[str]:
        if not shas:
            return []
        try:
            rows = self._conn.execute(
                LOOKUP, (json.dumps(list(shas)), ruleset_hash)
            ).fetchall()
        except sqlite3.Error:
            raise LeakError("leak_cache_unavailable", rule="G.2") from None
        new = {str(row[0]) for row in rows}
        out: list[str] = []
        for sha in shas:
            if sha in new:
                out.append(sha)
                new.discard(sha)
        return out

    def record(self, shas: Sequence[str], ruleset_hash: str) -> None:
        if not shas:
            return
        try:
            self._conn.execute(RECORD, (ruleset_hash, json.dumps(list(shas))))
        except sqlite3.Error:
            raise LeakError("leak_cache_unavailable", rule="G.2") from None

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def __repr__(self) -> str:
        return "ScanCache()"
