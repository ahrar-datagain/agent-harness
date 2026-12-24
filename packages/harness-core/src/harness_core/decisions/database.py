"""One private local database per stream. No path opens a missing history as new."""

import json
import os
import sqlite3
import stat
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from harness_core import files, read_budget
from harness_core.errors import HarnessError

from .contract import CAUSE, READ_BUDGET, GapReason, Store
from .model import require
from .storage import ZERO, sync

FORMAT = 2
# These are properties of the physical format, not the current build.
# Only sealed metadata is routed by SQL. No payload interpretation here.
VALIDATED_MEANING = 4
VALIDATED_CODEC = "agent-harness/decision/1"
PLAIN, STAMP, UNPROVED = range(3)
PROFILE = f"""CASE WHEN codec='{VALIDATED_CODEC}' AND meaning={VALIDATED_MEANING}
                  THEN requirement ELSE {UNPROVED} END"""
TAGS = ",".join(f"'{tag}'" for tag in CAUSE)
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
 body BLOB NOT NULL, tag TEXT NOT NULL CHECK(tag IN ({TAGS})),
 requirement INTEGER NOT NULL CHECK(requirement IN (0,1,2)), UNIQUE(f,rev)
) STRICT;
CREATE TABLE edge(
 child INTEGER NOT NULL, ordinal INTEGER NOT NULL, parent INTEGER NOT NULL,
 PRIMARY KEY(child,ordinal), CHECK(parent>0 AND parent<child)
) STRICT, WITHOUT ROWID;
CREATE INDEX impact ON edge(parent,child);
CREATE INDEX pin_changes ON ev(f,({PROFILE}),tag,rev DESC);
"""
# Compare the actual persisted DDL, including directions and any extra
# objects, inside the snapshot and again under writer admission. The DDL
# above uses SQLite's normalized CREATE spelling and no embedded semicolons.
_SCHEMA = json.dumps(
    sorted(stmt.strip() for stmt in DDL.split(";") if stmt.strip()),
    separators=(",", ":"),
).replace("'", "''")
BOUNDARY = f"""SELECT stream,fmt,hi,tip,
 coalesce((SELECT p FROM ev WHERE p>0 ORDER BY p DESC LIMIT 1),0),
 coalesce((SELECT seal FROM ev WHERE p>0 ORDER BY p DESC LIMIT 1),:zero),
 (SELECT json_group_array(sql ORDER BY sql) FROM sqlite_schema WHERE sql IS NOT NULL)='{_SCHEMA}',
 NOT EXISTS (SELECT 1 FROM edge WHERE child>meta.hi) AND NOT EXISTS (SELECT 1 FROM edge WHERE child<=0)
 FROM meta WHERE id=1"""
SIDE_FILES = {"history-wal", "history-shm"}
LIVE = {"history", *SIDE_FILES, "initialized", "lock", "lock.turn"}
STAGING = {"initial", "initial-journal", "initial-wal", "initial-shm"}


class StorageError(HarnessError):
    """Fixed messages only, even when SQLite reports a path or a bound value."""

    def __str__(self) -> str:
        if self.code == "decision_sqlite_version":
            return "Decisions require SQLite 3.51.3 or later."
        if self.code == "decision_format":
            return "This decision history requires format 2. Open it with its original reader."
        return "This decision is too large for SQLite. Cite the source by digest."


def failure(exc: HarnessError) -> GapReason:
    if exc.code in (
        "decision_format",
        "decision_sqlite_version",
        "missing_history_index",
    ):
        return exc.code
    return "incomplete_history"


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
                if name in SIDE_FILES or (
                    not created and name in STAGING | {"starting"}
                ):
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


def ready(store: Store) -> bool:
    """A private unpublished bootstrap contains no committed decisions."""
    supported()
    if not store.exists():
        return False
    root = store.root
    if check_files(root, bootstrap=True):
        return True
    if not (root / "history").exists():
        return False
    # A writer may have published the staged database since the directory
    # read. Do not treat a populated file with a lost marker as absent.
    with connection(root / "history", write=False, bootstrap=True) as db:
        if check_files(root, bootstrap=True):
            return True
        empty = boundary(db, root.name) == (0, ZERO)
        if check_files(root, bootstrap=True):
            return True
        require(empty, "decision_gap")
    return False


@contextmanager
def connection(
    path: Path,
    *,
    write: bool,
    initial: bool = False,
    bootstrap: bool = False,
    timeout_s: float = READ_BUDGET,
) -> Generator[sqlite3.Connection]:
    """The calling thread owns one handle for this operation. No pool across fork."""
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
        journal = (
            (files.share_sqlite(db),)
            if initial
            else db.execute("PRAGMA journal_mode").fetchone()
        )
        require(
            journal == ("wal",)
            and db.execute("PRAGMA synchronous").fetchone() == (2,)
            and db.execute("PRAGMA fullfsync").fetchone() == (1,),
            "decision_gap",
        )
        if not initial:
            check_files(path.parent, bootstrap=write or bootstrap)
            if db.execute("PRAGMA user_version").fetchone() != (FORMAT,):
                raise StorageError("decision_format")
            require(
                db.execute("PRAGMA index_info(pin_changes)").fetchone() is not None,
                "missing_history_index",
            )
        require(
            os.path.samestat(identity, path.stat(follow_symlinks=False)), "decision_gap"
        )
        # A malformed UTF-8 field belongs to its record. Never decode the entire result set in sqlite3.
        db.text_factory = _text
        if write:
            yield db
        else:
            with read_budget.watch(db, blobs=True):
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
    if row[1] != FORMAT:
        raise StorageError("decision_format")
    require(
        row[0] == stream and row[2:4] == row[4:6] and row[6] and row[7],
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
            # harness: allow-private-unlink Fixed staging name under private decisions state during writer admission.
            (root / name).unlink(missing_ok=True)
        stage = root / "initial"
        empty_file(stage)
        with connection(stage, write=True, initial=True) as db:
            db.executescript(DDL)
            db.execute(f"PRAGMA user_version={FORMAT}")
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
