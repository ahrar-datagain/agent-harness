"""One private local database per stream. No path opens a missing history as new."""

import os
import sqlite3
import stat
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from harness_core import files
from harness_core.errors import HarnessError

from .contract import READ_BUDGET
from .model import SCHEMA, require
from .storage import ZERO, sync

FORMAT = 1

# Every published file has this index. The same expression must be used for
# seeks. Guard extraction so one malformed body stays a local failure.
SIGNAL = f"""CASE
 WHEN op='invalidate' THEN 'withdrawn'
 WHEN codec!='{SCHEMA}' OR meaning<=0 OR NOT json_valid(CAST(body AS TEXT)) THEN 'unknown'
 WHEN json_extract(CAST(body AS TEXT),'$.schema') IS NOT codec THEN 'unknown'
 WHEN json_extract(CAST(body AS TEXT),'$.ref.kind')='scope' THEN 'replaced'
 WHEN json_extract(CAST(body AS TEXT),'$.ref.kind')='observation' THEN CASE
   WHEN json_extract(CAST(body AS TEXT),'$.body.assignment.phase')='released' THEN 'withdrawn'
   WHEN json_extract(CAST(body AS TEXT),'$.body.assignment.phase') IN ('reserved','unresolved') THEN 'failed'
   WHEN json_extract(CAST(body AS TEXT),'$.body.outcome')='ok' THEN 'replaced'
   WHEN json_extract(CAST(body AS TEXT),'$.body.outcome') IN ('failed','degraded','unmeasured') THEN 'failed'
   ELSE 'unknown' END
 WHEN json_extract(CAST(body AS TEXT),'$.ref.kind')='claim' THEN CASE
   WHEN json_extract(CAST(body AS TEXT),'$.body.status')='withdrawn' THEN 'withdrawn'
   WHEN json_extract(CAST(body AS TEXT),'$.body.status')='supported' THEN 'replaced'
   WHEN json_extract(CAST(body AS TEXT),'$.body.status') IN ('refuted','unproven','gap') THEN 'failed'
   ELSE 'unknown' END
 WHEN json_extract(CAST(body AS TEXT),'$.ref.kind')='premise' THEN CASE
   WHEN json_extract(CAST(body AS TEXT),'$.body.action_taken')='withdraw' THEN 'withdrawn'
   WHEN json_extract(CAST(body AS TEXT),'$.body.action_taken')='proceed' THEN 'replaced'
   WHEN json_extract(CAST(body AS TEXT),'$.body.action_taken') IN ('hold','investigate','revise') THEN 'failed'
   ELSE 'unknown' END
 ELSE 'unknown' END"""
DDL = f"""
CREATE TABLE meta(
 id INTEGER PRIMARY KEY CHECK(id=1), stream TEXT NOT NULL, fmt INTEGER NOT NULL,
 hi INTEGER NOT NULL, tip TEXT NOT NULL
) STRICT;
CREATE TABLE ev(
 p INTEGER PRIMARY KEY CHECK(p>0), f TEXT NOT NULL, rev INTEGER NOT NULL CHECK(rev>0),
 eid TEXT NOT NULL UNIQUE, idem TEXT NOT NULL UNIQUE, fp TEXT NOT NULL,
 op TEXT NOT NULL CHECK(op IN ('append','invalidate')), at TEXT NOT NULL,
 codec TEXT NOT NULL, meaning INTEGER NOT NULL, build TEXT NOT NULL,
 ref BLOB NOT NULL, seq TEXT NOT NULL, checks BLOB NOT NULL,
 pins TEXT NOT NULL, h TEXT NOT NULL, prev TEXT NOT NULL, seal TEXT NOT NULL,
 body BLOB NOT NULL, UNIQUE(f,rev)
) STRICT;
CREATE TABLE edge(
 child INTEGER NOT NULL, ordinal INTEGER NOT NULL, parent INTEGER NOT NULL,
 PRIMARY KEY(child,ordinal), CHECK(parent>0 AND parent<child)
) STRICT, WITHOUT ROWID;
CREATE INDEX impact ON edge(parent,child);
CREATE INDEX pin_changes ON ev(f,({SIGNAL}),rev DESC);
"""
BOUNDARY = """SELECT stream,fmt,hi,tip,
 coalesce((SELECT p FROM ev WHERE p>0 ORDER BY p DESC LIMIT 1),0),
 coalesce((SELECT seal FROM ev WHERE p>0 ORDER BY p DESC LIMIT 1),:zero)
 FROM meta WHERE id=1"""
SIDE_FILES = {"history-wal", "history-shm"}
LIVE = {"history", *SIDE_FILES, "initialized", "lock", "lock.turn"}
STAGING = {"initial", "initial-journal", "initial-wal", "initial-shm"}


class StorageError(HarnessError):
    """Fixed messages only, even when SQLite reports a path or a bound value."""

    def __str__(self) -> str:
        if self.code == "decision_sqlite_version":
            return "Writing decisions requires SQLite 3.51.3 or later."
        return "This decision is too large for SQLite. Cite the source by digest."


def supported() -> None:
    if sqlite3.sqlite_version_info < (3, 51, 3):
        raise StorageError("decision_sqlite_version")


def check_files(root: Path, *, bootstrap: bool = False) -> bool:
    """Never open and close a raw descriptor on a live SQLite file (POSIX locks)."""
    for path in (root.parent.parent, root.parent, root):
        info = path.lstat()
        require(
            stat.S_ISDIR(info.st_mode)
            and info.st_uid == os.geteuid()
            and stat.S_IMODE(info.st_mode) == files.DIR_MODE,
            "decision_gap",
        )
    fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        require(files._lock_filesystem(fd) == "local", "state_lock_unsupported")  # pyright: ignore[reportPrivateUsage]
        names = set(os.listdir(fd))
        created = "initialized" in names
        if created:
            require(names <= LIVE and "history" in names, "decision_gap")
        else:
            require(bootstrap, "decision_gap")
            if "starting" not in names:
                require(names <= {"lock", "lock.turn"}, "decision_gap")
            elif "history" in names:
                require(names <= LIVE | {"starting"}, "decision_gap")
            else:
                require(
                    names <= STAGING | {"lock", "lock.turn", "starting"}, "decision_gap"
                )
        for name in names:
            try:
                entry = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                # The last connection can close while the side files are inspected.
                if name in SIDE_FILES:
                    continue
                raise
            require(
                stat.S_ISREG(entry.st_mode)
                and entry.st_uid == os.geteuid()
                # stat can finish after the last close unlinks a side file.
                and (
                    entry.st_nlink == 1 or (entry.st_nlink == 0 and name in SIDE_FILES)
                )
                and stat.S_IMODE(entry.st_mode) == files.FILE_MODE,
                "decision_gap",
            )
        return created
    finally:
        os.close(fd)


@contextmanager
def connection(
    path: Path, *, write: bool, initial: bool = False, timeout_s: float = READ_BUDGET
) -> Generator[sqlite3.Connection]:
    """The calling thread owns one handle for this operation. No pool across fork."""
    if write:
        supported()
    mode = "rw" if write else "ro"
    pid = os.getpid()
    identity = path.stat(follow_symlinks=False)
    require(stat.S_ISREG(identity.st_mode) and identity.st_nlink == 1, "decision_gap")
    db = sqlite3.connect(
        path.as_uri() + "?mode=" + mode,
        uri=True,
        autocommit=True,
        timeout=5.0 if write else timeout_s,
    )
    try:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("PRAGMA fullfsync=ON")
        db.execute("PRAGMA synchronous=FULL")
        journal = db.execute(
            "PRAGMA journal_mode=WAL" if initial else "PRAGMA journal_mode"
        ).fetchone()
        require(
            journal == ("wal",)
            and db.execute("PRAGMA synchronous").fetchone() == (2,)
            and db.execute("PRAGMA fullfsync").fetchone() == (1,),
            "decision_gap",
        )
        if not initial:
            check_files(path.parent, bootstrap=write)
            require(
                db.execute("PRAGMA index_info(pin_changes)").fetchall()
                == [(0, 1, "f"), (1, -2, None), (2, 2, "rev")],
                "missing_history_index",
            )
        require(
            os.path.samestat(identity, path.stat(follow_symlinks=False)), "decision_gap"
        )
        # A malformed UTF-8 field belongs to its record. Never decode the entire result set in sqlite3.
        db.text_factory = _text
        yield db
    finally:
        if os.getpid() == pid:
            db.close()


def _text(raw: bytes) -> str:
    return raw.decode("utf-8", "surrogateescape")


def boundary(db: sqlite3.Connection, stream: str) -> tuple[int, str]:
    row = db.execute(BOUNDARY, {"zero": ZERO}).fetchone()
    if row is None:
        raise HarnessError("decision_gap")
    require(
        row[:2] == (stream, FORMAT) and row[2:4] == row[4:],
        "decision_gap",
    )
    return row[2], row[3]


def empty_file(path: Path) -> None:
    fd = os.open(
        path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, files.FILE_MODE
    )
    os.close(fd)


def initialize(root: Path) -> None:
    """Under writer admission. Only the unpublished, empty bootstrap can be discarded."""
    if check_files(root, bootstrap=True):
        return
    path = root / "history"
    start = root / "starting"
    if not start.exists():
        empty_file(start)
        sync(start)
        sync(root, directory=True)
    if not path.exists():
        for name in STAGING:
            (root / name).unlink(missing_ok=True)
        stage = root / "initial"
        empty_file(stage)
        with connection(stage, write=True, initial=True) as db:
            db.executescript(DDL)
            db.execute(
                "INSERT INTO meta(id,stream,fmt,hi,tip) VALUES(1,?,?,0,?)",
                (root.name, FORMAT, ZERO),
            )
            require(
                db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() == (0, 0, 0),
                "decision_gap",
            )
        sync(stage)
        os.rename(stage, path)
        sync(root, directory=True)
    with connection(path, write=True) as db:
        require(
            boundary(db, root.name) == (0, ZERO)
            and not db.execute("SELECT 1 FROM edge LIMIT 1").fetchone(),
            "decision_gap",
        )
    os.rename(start, root / "initialized")
    # Repeat these barriers on the first write if bootstrap died after creating the name.
    sync(root / "initialized")
    sync(root, directory=True)


@contextmanager
def transaction(db: sqlite3.Connection, root: Path) -> Generator[None]:
    with files.exclusive_lock(root / "lock"):
        db.execute("BEGIN IMMEDIATE")
        try:
            yield
        finally:
            # Release the write transaction before handing the turnstile to the next writer.
            if db.in_transaction:
                db.execute("ROLLBACK")
