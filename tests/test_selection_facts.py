"""Join only uniquely attributable work evidence, never turn a verdict into a charge."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from harness_core import paths, selection_facts, telemetry


@pytest.fixture
def stores(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    config = paths.resolve()
    folder = config.state / "receipts"
    folder.mkdir(parents=True)
    file = folder / (("a" * 64) + ".sqlite3")
    with closing(sqlite3.connect(file)) as db:
        db.executescript("""
        CREATE TABLE receipts(receipt_id TEXT,thread_id TEXT,created_at INTEGER,ok INTEGER);
        CREATE TABLE review_dispatches(dispatch_id TEXT,kind TEXT,issuer_thread TEXT,
             reviewer_thread TEXT, reviewer_run_id TEXT, state TEXT,verdict TEXT,
             created_at INTEGER,completed_at INTEGER);
        INSERT INTO receipts VALUES('first','t',102,0),('second','t',103,1),('third','t',113,1);
        INSERT INTO review_dispatches VALUES('d','review','t','u','review','completed','changes_requested',102,150);
        """)
    with closing(sqlite3.connect(telemetry.db_path(config))) as db:
        db.executescript("""
         CREATE TABLE events(id INTEGER PRIMARY KEY,ts INTEGER,thread_id TEXT,kind TEXT,ok INTEGER,meta TEXT);
         INSERT INTO events VALUES(1,101,'t','verify_changed',1,'{"receipt_id":"cached","cache_hit":true}'),
          (2,104,'t','land_branch',1,'{"applied":false}'),
          (3,116,'t','land_branch',1,'{"applied":true}'),
          (4,110,'t','work_landed',1,'{}');
        """)
    return file


def _runs(db: sqlite3.Connection) -> None:
    db.row_factory = sqlite3.Row
    db.executescript("""
    CREATE TABLE runs(run_id TEXT PRIMARY KEY, thread_id TEXT, started_at REAL,completed_at REAL,verify_clean INTEGER,attempt TEXT);
    INSERT INTO runs(run_id,thread_id,started_at,completed_at,verify_clean) VALUES ('one','t',100.1,110.1,NULL),('two','t',110.9,120.1,NULL),
      ('review','u',105,115,NULL);
    """)


def test_attribution(stores: Path) -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        _runs(db)
        for _ in range(2):
            selection_facts.reconcile(db, size=100)
        assert [
            r[0] for r in db.execute("SELECT verify_clean FROM runs ORDER BY rowid")
        ] == [1, 1, None]
        facts = [
            tuple(r)
            for r in db.execute(
                "SELECT run_id,signal,verdict FROM run_facts WHERE signal!='verify' ORDER BY signal"
            )
        ]
        assert facts == [
            ("one", "dispatch", None),
            ("two", "land", None),
            ("review", "review", "changes_requested"),
        ]
        # No applied credit for the dry run or the ambiguous second at a run boundary.
        assert (
            db.execute(
                "SELECT count(*) FROM run_facts WHERE signal='verify'"
            ).fetchone()[0]
            == 3
        )


@pytest.mark.parametrize(
    ("checks", "clean"),
    [
        # The failing test comes first. What counts is how the run ended.
        ([(102, 0), (103, 1)], 1),
        ([(102, 1), (103, 0)], 0),
        ([(102, 0), (103, 0), (104, 1), (105, 1)], 1),
        # Times have whole seconds. Within one, the later record is the later check.
        ([(103, 1), (103, 0)], 0),
        ([(103, 0), (103, 1)], 1),
    ],
)
def test_the_last_check_of_a_run_decides(
    stores: Path, checks: list[tuple[int, int]], clean: int
) -> None:
    with closing(sqlite3.connect(stores)) as db:
        db.execute("DELETE FROM receipts")
        db.executemany(
            "INSERT INTO receipts VALUES(?,'t',?,?)",
            [(f"r{i}", stamp, ok) for i, (stamp, ok) in enumerate(checks)],
        )
        db.commit()
    for size in (100, 1):
        with closing(sqlite3.connect(":memory:")) as db:
            _runs(db)
            for _ in range(8):
                selection_facts.reconcile(db, size=size)
            row = db.execute(
                "SELECT verify_clean FROM runs WHERE run_id='one'"
            ).fetchone()
            assert row[0] == clean


@pytest.mark.parametrize(("own", "clean"), [([(102, 1)], 1), ([], None)])
def test_a_check_that_goes_to_the_next_run_leaves_the_earlier_one(
    stores: Path, own: list[tuple[int, int]], clean: int | None
) -> None:
    with closing(sqlite3.connect(stores)) as db:
        db.execute("DELETE FROM receipts")
        db.executemany(
            "INSERT INTO receipts VALUES(?,'t',?,?)",
            [(f"r{i}", *check) for i, check in enumerate([*own, (113, 0)])],
        )
        db.commit()

    def checks(db: sqlite3.Connection) -> dict[str, int | None]:
        while selection_facts.reconcile(db, size=1)["facts_more"]:
            pass
        return dict(db.execute("SELECT run_id,verify_clean FROM runs").fetchall())

    with closing(sqlite3.connect(":memory:")) as db:
        _runs(db)
        # The first run is still at work, and nobody knows of the second one yet.
        db.execute("UPDATE runs SET completed_at=NULL WHERE run_id='one'")
        later = db.execute("SELECT * FROM runs WHERE run_id='two'").fetchone()
        db.execute("DELETE FROM runs WHERE run_id='two'")
        assert checks(db) == {"one": 0, "review": None}
        db.execute("UPDATE runs SET completed_at=110.1 WHERE run_id='one'")
        db.execute("INSERT INTO runs VALUES(?,?,?,?,?,?)", tuple(later))
        assert checks(db) == {"one": clean, "two": 0, "review": None}


def test_missing_or_unreadable(stores: Path) -> None:
    stores.write_bytes(b"invalid")
    with closing(sqlite3.connect(":memory:")) as db:
        _runs(db)
        assert selection_facts.reconcile(db, size=100)["facts_errors"] == 1
        assert (
            db.execute("SELECT count(*) FROM run_facts WHERE signal='land'").fetchone()[
                0
            ]
            == 1
        )


def test_reconcile_paging_and_late_dispatch(stores: Path) -> None:
    with (
        closing(sqlite3.connect(stores)) as source,
        closing(sqlite3.connect(":memory:")) as db,
    ):
        _runs(db)
        source.execute("UPDATE review_dispatches SET state='dispatched',verdict=''")
        source.commit()
        first = selection_facts.reconcile(db, size=1)
        assert first["facts_more"]
        assert (
            db.execute(
                "SELECT COUNT(*) FROM run_facts WHERE signal='review'"
            ).fetchone()[0]
            == 0
        )
        source.execute("UPDATE review_dispatches SET state='completed',verdict='pass'")
        source.commit()
        for _ in range(6):
            selection_facts.reconcile(db, size=1)
        assert (
            db.execute(
                "SELECT count(*) FROM run_facts WHERE signal='review' AND verdict='pass'"
            ).fetchone()[0]
            == 1
        )
        assert (
            db.execute(
                "SELECT count(*) FROM run_facts WHERE signal='verify'"
            ).fetchone()[0]
            == 3
        )
