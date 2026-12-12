"""The scan cache (G.2): ``seen.sqlite``, keyed by ``(blob_sha, ruleset_hash)``.

A row certifies a full clean text scan, including substrings. Partial CI scans never write rows. A blob
with a hit, a binary or an archive is never recorded, so it is read again every time. Path rules and the binary rule
depend on the path, not the blob, so the scanners apply them on every run, without the cache.

Per scan, two statements whatever the number of blobs:

- lookup: ``SELECT DISTINCT value FROM json_each(?1) WHERE NOT EXISTS (SELECT 1 FROM seen WHERE ruleset_hash = ?2
  AND blob_sha = value)``: one primary-key search per blob, O(N log M), rather than ``NOT IN``, which materialises
  every seen row of the ruleset, O(M);
- record: ``INSERT OR IGNORE INTO seen SELECT value, ?1 FROM json_each(?2)``.

The file is created 0600 (SQLite gives its WAL and shared-memory files the same mode). WAL plus a 5 s busy timeout
lets two hooks use it at once; ``INSERT OR IGNORE`` makes a repeated record harmless; a crash between scan and record
only means a re-scan. The caller creates the private parent directory (``files.ensure_private_dir``).
"""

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
RECORD: Final = "INSERT OR IGNORE INTO seen SELECT value, ?1 FROM json_each(?2)"
PRUNE: Final = "DELETE FROM seen WHERE ruleset_hash != ?1"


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
        """Open (creating 0600 if absent) the cache at ``path``. A missing parent, a symlink or a corrupt file is
        ``leak_cache_unavailable``: the caller may scan without the cache, loudly. The cache never invents a pass."""
        conn = None
        try:
            path = path.absolute()
            parent = _private_parent(path)
            # SQLite opens by name. Keep the validated descriptor until
            # after connect and check both identities before executing SQL.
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
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(_SCHEMA)
        except OSError, sqlite3.Error, HarnessError:
            if conn is not None:
                conn.close()
            raise LeakError("leak_cache_unavailable", rule="G.2") from None
        return cls(conn)

    @property
    def connection(self) -> sqlite3.Connection:
        """The connection, for statement-count tests (``set_trace_callback``) and query plans."""
        return self._conn

    def unseen(self, shas: Sequence[str], ruleset_hash: str) -> list[str]:
        """The shas (in input order, without repeats) not yet recorded clean under ``ruleset_hash``: one statement."""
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
        """Record blobs whose content scanned clean: one statement."""
        if not shas:
            return
        try:
            self._conn.execute(RECORD, (ruleset_hash, json.dumps(list(shas))))
        except sqlite3.Error:
            raise LeakError("leak_cache_unavailable", rule="G.2") from None

    def prune_other_rulesets(self, ruleset_hash: str) -> int:
        """Delete rows of every other ruleset (dead once the deny-list or the built-ins change): one statement."""
        try:
            return self._conn.execute(PRUNE, (ruleset_hash,)).rowcount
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
