"""Several sessions that open a store for the first time in the same moment wait for each other."""

import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, closing, contextmanager
from pathlib import Path
from typing import Any

import pytest

from harness_core import (
    context_pack,
    files,
    locks,
    migration_giver,
    migration_view,
    neighbours,
    paths,
    radar,
    receipts,
    selection,
    tasks,
    telemetry,
    work,
)
from harness_core.leak.cache import ScanCache

type Opened = AbstractContextManager[Any]

ONE: dict[str, Callable[[paths.HarnessPaths, Path], Opened]] = {
    "context_pack": lambda c, at: context_pack._open_cache_db(c, at, write=True),  # pyright: ignore[reportPrivateUsage]
    "leak": lambda c, _: closing(ScanCache.open(c.state / "clean.sqlite3").connection),
    "locks": lambda c, at: locks.open_db(c, at, write=True),
    "migration_view": lambda c, _: migration_view.writing(c.state, c.state / "map"),
    "neighbours": lambda c, _: neighbours.writing(c.state),
    "radar": lambda c, at: radar.open_db(c, at, write=True),
    "receipts": lambda c, at: receipts.open_db(c, at, write=True),
    "selection": lambda _c, _: selection.store(write=True, create=True),
    "tasks": lambda c, at: tasks.open_db(c, at, write=True),
    "telemetry": lambda c, _: telemetry.open_db(c, write=True, timeout=5),
    "work": lambda c, at: work.open_db(c, at, write=True),
}
"""Every store that several sessions can open while it is new. The three others are made where nobody else looks."""

RACE = """
import multiprocessing, sys, threading
from pathlib import Path
from harness_core import locks, paths

config, many = paths.resolve(), int(sys.argv[1])
context = multiprocessing.get_context("fork")
together, refused = context.Barrier(3 * 3), context.SimpleQueue()

def one():
    for n in range(many):
        together.wait(30)
        try:
            with locks.open_db(config, Path(f"/new/{n}"), write=True):
                pass
        except Exception as error:
            refused.put(f"{n}: {error}")

def several():
    threads = [threading.Thread(target=one) for _ in range(3)]
    [t.start() for t in threads]
    [t.join() for t in threads]

sessions = [context.Process(target=several) for _ in range(3)]
[s.start() for s in sessions]
[s.join() for s in sessions]
while not refused.empty():
    print(refused.get())
sys.exit(any(s.exitcode for s in sessions))
"""


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> paths.HarnessPaths:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    found = paths.resolve()
    files.ensure_private_dir(found.state)
    return found


@contextmanager
def _new(at: Path, wait: float = 5) -> Generator[tuple[Any, Any]]:
    """A store that is not shared yet, with somebody who writes to it, and somebody who comes to it."""
    at.write_bytes(b"")
    with (
        closing(
            sqlite3.connect(at, isolation_level=None, check_same_thread=False)
        ) as writes,
        closing(sqlite3.connect(at, isolation_level=None, timeout=wait)) as comes,
    ):
        writes.execute("BEGIN IMMEDIATE")
        yield writes, comes


def _limit(db: Any) -> int:
    return db.execute("PRAGMA busy_timeout").fetchone()[0]


def test_many_open_many_new_stores_at_once(config: paths.HarnessPaths) -> None:
    done = subprocess.run(
        [sys.executable, "-c", RACE, "60"], capture_output=True, text=True, timeout=60
    )
    assert (done.returncode, done.stdout) == (0, ""), done.stderr[-2000:]


@pytest.mark.parametrize("name", ONE)
def test_each_store_waits_for_whoever_was_first(
    name: str, config: paths.HarnessPaths, tmp_path: Path
) -> None:
    with ONE[name](config, tmp_path):
        pass
    [at] = [p for p in config.state.rglob("*") if p.is_file() and _is_store(p)]
    with _new(at) as (first, _):
        ends = threading.Timer(0.2, first.execute, ["COMMIT"])
        begun = time.monotonic()
        ends.start()
        with ONE[name](config, tmp_path) as db:
            assert time.monotonic() - begun >= 0.2
            assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        ends.join()


def _is_store(at: Path) -> bool:
    return at.read_bytes()[:15] == b"SQLite format 3"


@pytest.mark.parametrize("wait", [0, 0.3])
def test_it_waits_no_longer_than_the_connection_does(
    tmp_path: Path, wait: float
) -> None:
    with _new(tmp_path / "new", wait) as (first, second):
        begun = time.monotonic()
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            files.share_sqlite(second)
        assert wait <= time.monotonic() - begun < wait + 2
        assert _limit(second) == wait * 1000
        first.execute("COMMIT")
        assert files.share_sqlite(second) == "wal"
        assert _limit(second) == wait * 1000


def test_whoever_asks_for_a_number_waits_and_a_turn_does_not(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    ledger = locks.db_path(config, tmp_path)
    with locks.open_db(config, tmp_path, write=True) as db:
        db.execute("INSERT INTO numbers VALUES('f', '1')")
    with closing(
        sqlite3.connect(ledger, isolation_level=None, check_same_thread=False)
    ) as alone:
        # As in the moment in which a list becomes shared, only longer.
        alone.execute("PRAGMA journal_mode=DELETE")
        alone.execute("BEGIN EXCLUSIVE")
        begun = time.monotonic()
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            migration_view.numbers(ledger)
        assert time.monotonic() - begun < 1
        ends = threading.Timer(0.5, alone.execute, ["COMMIT"])
        ends.start()
        known = migration_giver._here(config, tmp_path)  # pyright: ignore[reportPrivateUsage]
        assert known == {"f": ["1"]}
        ends.join()


def test_a_table_that_an_update_adds_is_waited_for_once(tmp_path: Path) -> None:
    """After an update many come at once to a store that is there and lacks a table."""
    at, later = tmp_path / "lists/map", "CREATE TABLE IF NOT EXISTS later(a);"
    with migration_view.writing(tmp_path, at):
        pass
    with closing(
        sqlite3.connect(at, isolation_level=None, check_same_thread=False)
    ) as first:
        first.execute("BEGIN IMMEDIATE")
        begun = time.monotonic()
        with (
            pytest.raises(sqlite3.OperationalError, match="locked"),
            migration_view.writing(tmp_path, at, 1, also=later),
        ):
            pass
        assert 1 <= time.monotonic() - begun < 1.9
        ends = threading.Timer(0.2, first.execute, ["COMMIT"])
        ends.start()
        with migration_view.writing(tmp_path, at, also=later) as db:
            db.execute("INSERT INTO later VALUES(1)")
        ends.join()
        assert first.execute("SELECT a FROM later").fetchall() == [(1,)]


def test_what_waiting_does_not_cure_is_said_at_once(tmp_path: Path) -> None:
    at = tmp_path / "store"
    with closing(sqlite3.connect(at)) as db:
        db.execute("CREATE TABLE a(b)")
    begun = time.monotonic()
    with closing(sqlite3.connect(f"{at.as_uri()}?mode=ro", uri=True)) as db:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            files.share_sqlite(db)
        assert _limit(db) == 5000
    at.write_bytes(b"no store at all" * 99)
    with (
        closing(sqlite3.connect(at)) as db,
        pytest.raises(sqlite3.DatabaseError, match="not a database"),
    ):
        files.share_sqlite(db)
    assert time.monotonic() - begun < 4


def test_every_store_is_shared_in_this_one_way() -> None:
    top = Path(files.__file__).parents[3]
    found = [
        path.name
        for path in top.glob("*/src/**/*.py")
        if "journal_mode=wal" in path.read_text().lower()
    ]
    assert found == ["files.py"]
