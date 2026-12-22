"""A session that may only read can read every store of the harness, whoever closed it last."""

import os
import sqlite3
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


def test_what_is_still_in_the_log_is_read_too(tmp_path: Path) -> None:
    """A store with a log is never taken for finished, whether its writer is at work or was killed."""
    path = tmp_path / "x.sqlite3"
    with closing(sqlite3.connect(path, isolation_level=None)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE probe AS SELECT 7 AS found")
        with _reading_only(tmp_path):
            assert files.sqlite_uri(path).endswith("?mode=ro")
            with closing(sqlite3.connect(files.sqlite_uri(path), uri=True)) as db:
                assert db.execute("SELECT found FROM probe").fetchone()[0] == 7


def test_whoever_may_write_reads_with_the_locks(tmp_path: Path) -> None:
    path = tmp_path / "x.sqlite3"
    path.touch()
    assert files.sqlite_uri(path).endswith("?mode=ro")
    assert files.sqlite_uri(path, write=True).endswith("?mode=rwc")
