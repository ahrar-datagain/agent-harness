"""A session that may only read can read every store of the harness, whoever closed it last."""

import os
import sqlite3
import time
from collections.abc import Generator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

import pytest

from harness_core import (
    context_pack,
    files,
    locks,
    paths,
    radar,
    receipts,
    selection,
    tasks,
    telemetry,
    work,
)
from harness_core.errors import HarnessError


def _telemetry(config: paths.HarnessPaths, _: Path, *, write: bool = False) -> Any:
    return telemetry.open_db(config, write=write)


STORES: dict[str, Any] = {
    "context_pack": context_pack._open_cache_db,  # pyright: ignore[reportPrivateUsage]
    "locks": locks.open_db,
    "radar": radar.open_db,
    "receipts": receipts.open_db,
    "tasks": tasks.open_db,
    "telemetry": _telemetry,
    "work": work.open_db,
}


# The second name means something else in the address of a file.
@pytest.fixture(params=["state", "a#b?c%20d"])
def config(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> paths.HarnessPaths:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / request.param))
    return paths.resolve()


@contextmanager
def _reading_only(top: Path) -> Generator[None]:
    if os.geteuid() == 0:
        pytest.skip("root may write everywhere")
    found = [top, *top.rglob("*")]
    for path in found:
        path.chmod(0o500 if path.is_dir() else 0o400)
    try:
        yield
    finally:
        for path in found:
            path.chmod(0o700 if path.is_dir() else 0o600)


@pytest.mark.parametrize("name", STORES)
def test_a_store_that_its_writer_closed(
    config: paths.HarnessPaths, tmp_path: Path, name: str
) -> None:
    """SQLite wants to create its shared files again then, also for reading."""
    store = STORES[name]
    with store(config, tmp_path, write=True) as db:
        db.execute("CREATE TABLE probe AS SELECT 7 AS found")
    assert not list(config.state.rglob("*-wal"))
    with _reading_only(config.state):
        with store(config, tmp_path) as db:
            assert db.execute("SELECT found FROM probe").fetchone()[0] == 7
        with pytest.raises(HarnessError, match="file_permission_denied"):
            with store(config, tmp_path, write=True):
                pass
        assert not list(config.state.rglob("*-wal"))


def _set(path: Path, value: int) -> None:
    """A writer comes, changes both tables together, and folds its log into the store."""
    path.parent.chmod(0o700)
    if path.exists():
        path.chmod(0o600)
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("BEGIN")
        for table in ("one", "two"):
            db.execute(f"CREATE TABLE IF NOT EXISTS {table}(found INTEGER)")
            db.execute(f"DELETE FROM {table}")
            db.execute(f"INSERT INTO {table} VALUES(?)", (value,))
        db.execute("COMMIT")
    path.parent.chmod(0o500)


def _found(db: sqlite3.Connection, table: str) -> int:
    return db.execute(f"SELECT found FROM {table}").fetchone()[0]


@pytest.fixture
def settled(tmp_path: Path) -> Generator[Path]:
    """A store that its writer closed, in a folder where this session may only read."""
    folder = tmp_path / "only read"
    folder.mkdir()
    path = folder / "x.sqlite3"
    _set(path, 1)
    with _reading_only(folder):
        yield path


def test_a_writer_that_comes_while_it_is_read_changes_nothing_of_the_answer(
    settled: Path,
) -> None:
    with closing(files.open_sqlite(settled)) as db:
        assert _found(db, "one") == 1
        _set(settled, 2)
        # Half of the old state and half of the new one would be believed.
        assert _found(db, "two") == 1
    with closing(files.open_sqlite(settled)) as db:
        assert (_found(db, "one"), _found(db, "two")) == (2, 2)


@pytest.mark.parametrize("log", [False, True])
def test_a_store_that_changed_while_it_was_taken_is_taken_once_more(
    settled: Path, monkeypatch: pytest.MonkeyPatch, log: bool
) -> None:
    """Also when a writer has only begun, so that its changes stand in the log alone."""
    read = Path.read_bytes
    taken: list[sqlite3.Connection | None] = []

    def meanwhile(path: Path) -> bytes:
        found = read(path)
        if not taken:
            _set(path, 2)
            taken.append(None)
            if log:
                path.parent.chmod(0o700)
                taken[0] = writer = sqlite3.connect(path, isolation_level=None)
                writer.execute("UPDATE one SET found=3")
                writer.execute("UPDATE two SET found=3")
        return found

    monkeypatch.setattr(Path, "read_bytes", meanwhile)
    with closing(files.open_sqlite(settled)) as db:
        value = 3 if log else 2
        assert (_found(db, "one"), _found(db, "two")) == (value, value)
    if taken[0]:
        taken[0].close()


def test_a_store_that_never_stands_still_is_not_read(
    settled: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = Path.read_bytes
    count: list[int] = []

    def meanwhile(path: Path) -> bytes:
        found = read(path)
        count.append(1)
        _set(path, len(count) + 1)
        return found

    monkeypatch.setattr(Path, "read_bytes", meanwhile)
    with pytest.raises(sqlite3.OperationalError, match="changed twice") as error:
        files.open_sqlite(settled)
    # Two tries, no third. Whoever asks is told that another session is at work.
    assert len(count) == 2 and error.value.sqlite_errorcode == sqlite3.SQLITE_BUSY


@pytest.mark.parametrize(("age", "waits"), [(0, 1), (3600, 0), (-3600, 0)])
def test_two_changes_in_one_tick_of_the_clock_are_told_apart(
    settled: Path, monkeypatch: pytest.MonkeyPatch, age: float, waits: int
) -> None:
    """They have the same time, so a store that was changed just now is looked at later."""
    waited: list[float] = []
    monkeypatch.setattr(time, "sleep", waited.append)
    at = time.time() - age
    monkeypatch.setattr(time, "time_ns", lambda: int((at + age) * 1e9))
    os.utime(settled, (at, at))
    with closing(files.open_sqlite(settled)) as db:
        assert _found(db, "one") == 1
    assert len(waited) == waits and all(0.01 < s < 0.1 for s in waited)


def test_what_is_read_from_memory_behaves_like_the_store(settled: Path) -> None:
    before = settled.read_bytes()
    with closing(files.open_sqlite(settled, isolation_level=None)) as db:
        db.execute("BEGIN")
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            db.execute("UPDATE one SET found=9")
    assert settled.read_bytes() == before
    # A store that is none, an empty one and one that is not there, as SQLite says it.
    settled.chmod(0o600)
    settled.write_bytes(b"no store at all" * 100)
    settled.chmod(0o400)
    with closing(files.open_sqlite(settled)) as db:
        with pytest.raises(sqlite3.DatabaseError, match="not a database"):
            db.execute("SELECT 1 FROM sqlite_schema")
    settled.chmod(0o600)
    settled.write_bytes(b"")
    settled.chmod(0o400)
    with closing(files.open_sqlite(settled)) as db:
        assert db.execute("SELECT count(*) FROM sqlite_schema").fetchone()[0] == 0
    with pytest.raises(sqlite3.OperationalError, match="unable to open"):
        files.open_sqlite(settled.with_name("none.sqlite3"))


def test_a_ledger_that_never_stands_still_is_busy(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    with selection.store(write=True, create=True):
        pass
    read = Path.read_bytes

    def meanwhile(path: Path) -> bytes:
        found = read(path)
        os.utime(path)
        return found

    monkeypatch.setattr(Path, "read_bytes", meanwhile)
    with _reading_only(config.state):
        with pytest.raises(HarnessError, match="selection_locked"):
            with selection.store():
                pass


def test_what_is_still_in_the_log_is_read_too(tmp_path: Path) -> None:
    """A store with a log is never taken for finished, whether its writer is at work or was killed."""
    path = tmp_path / "x.sqlite3"
    with closing(sqlite3.connect(path, isolation_level=None)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE probe AS SELECT 7 AS found")
        with _reading_only(tmp_path):
            with closing(files.open_sqlite(path)) as db:
                assert db.execute("SELECT found FROM probe").fetchone()[0] == 7


def test_whoever_may_write_reads_with_the_locks(tmp_path: Path) -> None:
    """The store itself, so what another session has just written is seen at once."""
    path = tmp_path / "x.sqlite3"
    with closing(files.open_sqlite(path, write=True, isolation_level=None)) as writer:
        writer.execute("CREATE TABLE probe AS SELECT 7 AS found")
        with closing(files.open_sqlite(path)) as db:
            assert db.execute("SELECT found FROM probe").fetchone()[0] == 7
            writer.execute("UPDATE probe SET found=8")
            assert db.execute("SELECT found FROM probe").fetchone()[0] == 8


def test_nobody_reads_a_store_as_unchangeable() -> None:
    """SQLite does not notice then that a writer came, and a torn answer is believed."""
    source = Path(files.__file__).parent
    found = [p.name for p in source.rglob("*.py") if "immutable=1" in p.read_text()]
    assert found == []
