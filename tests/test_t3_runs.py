"""Synthetic T3 projection, including attempts that must never supply a model."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from harness_core import t3_runs

DDL = """
CREATE TABLE effect_sql_migrations(migration_id INTEGER PRIMARY KEY);
INSERT INTO effect_sql_migrations VALUES(169);
CREATE TABLE orchestration_v2_projection_runs(
 run_id TEXT PRIMARY KEY, thread_id TEXT, ordinal INTEGER, status TEXT,
 requested_at TEXT, completed_at TEXT, payload_json TEXT);
CREATE UNIQUE INDEX orchestration_v2_projection_runs_thread_ordinal_idx
 ON orchestration_v2_projection_runs(thread_id,ordinal);
CREATE TABLE orchestration_v2_projection_provider_turns(
 thread_id TEXT, run_attempt_id TEXT, ordinal INTEGER, payload_json TEXT);
CREATE INDEX orchestration_v2_projection_provider_turns_attempt_idx
 ON orchestration_v2_projection_provider_turns(run_attempt_id);
CREATE TABLE forbidden(message TEXT);
"""


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path))
    db = tmp_path / "userdata" / "statev2.sqlite"
    db.parent.mkdir()
    with closing(sqlite3.connect(db)) as conn:
        conn.executescript(DDL)
        conn.execute(
            "INSERT INTO orchestration_v2_projection_runs VALUES ('r','t',1,'completed',?,?,?)",
            (
                "2026-01-01T00:00:00.000Z",
                "2026-01-01T00:01:00.000Z",
                json.dumps(
                    {
                        "startedAt": "2026-01-01T00:00:10.000Z",
                        "activeAttemptId": "a",
                        "modelSelection": {"instanceId": "local", "model": "chosen"},
                    }
                ),
            ),
        )
        conn.executescript("""
        INSERT INTO orchestration_v2_projection_provider_turns VALUES
          ('t','b',9,'{"model":"old"}'),('t','a',2,'{"model":"actual"}'),
          ('t','a',1,'{"model":"earlier"}'),('other','a',3,'{"model":"wrong"}');
        """)
        conn.commit()
    return db


NOW = datetime(2026, 1, 1, 0, 0, 11, tzinfo=UTC)


def test_lookup(host: Path) -> None:
    assert t3_runs.model_at("t", NOW) == ("local", "actual", "executed")
    assert t3_runs.model_at("t", NOW.timestamp() - 2) is None
    assert t3_runs.model_at("t", NOW.timestamp() + 50) is None
    assert t3_runs.model_at("t", NOW.replace(tzinfo=None)) is None
    assert t3_runs.model_at("other", NOW) is None
    with closing(sqlite3.connect(host)) as db:
        db.execute(
            """INSERT INTO orchestration_v2_projection_provider_turns VALUES ('t','a',3,'{}')"""
        )
        db.commit()
    assert t3_runs.model_at("t", NOW.timestamp()) == ("local", "chosen", "declared")
    with closing(sqlite3.connect(host)) as db:
        db.executescript("""INSERT INTO orchestration_v2_projection_runs
          SELECT 'r2',thread_id,2,'running',requested_at,NULL,payload_json FROM orchestration_v2_projection_runs;""")
    assert t3_runs.model_at("t", NOW) is None


def test_missing_or_changed(host: Path) -> None:
    with closing(sqlite3.connect(host)) as db:
        db.execute("DROP INDEX orchestration_v2_projection_provider_turns_attempt_idx")
    assert t3_runs.model_at("t", NOW) is None
    host.unlink()
    assert t3_runs.model_at("t", NOW) is None
    assert not host.exists()


def test_authorizer(host: Path) -> None:
    with t3_runs.reader() as db:
        for sql in (
            "SELECT message FROM forbidden",
            "DELETE FROM orchestration_v2_projection_runs",
            "SELECT payload_json FROM orchestration_v2_projection_runs",
            "ATTACH ':memory:' AS extra",
        ):
            with pytest.raises(
                sqlite3.DatabaseError, match="not authorized|prohibited"
            ):
                db.execute(sql)


def test_lookup_denies_unapproved_column(
    host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with closing(sqlite3.connect(host)) as db:
        db.execute(
            "ALTER TABLE orchestration_v2_projection_runs ADD COLUMN message TEXT"
        )
    assert t3_runs.model_at("t", NOW) is not None
    monkeypatch.setattr(
        t3_runs,
        "_AT",
        """SELECT 0,'local','chosen',message
          FROM orchestration_v2_projection_runs WHERE ?1 IS NOT NULL""",
    )
    assert t3_runs.model_at("t", NOW) is None


def test_terminal_missing_end_does_not_cover_future(host: Path) -> None:
    with closing(sqlite3.connect(host)) as db:
        db.executescript(
            "UPDATE orchestration_v2_projection_runs SET status='failed', completed_at=NULL"
        )
    assert t3_runs.model_at("t", NOW) is None


@pytest.fixture
def ledger(host: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XDG_STATE_HOME", str(host.parent.parent / "state"))
    with closing(sqlite3.connect(host)) as db:
        db.executescript("""
        CREATE TABLE orchestration_v2_projection_threads(thread_id TEXT PRIMARY KEY,project_id TEXT,payload_json TEXT);
        INSERT INTO orchestration_v2_projection_threads VALUES('t','opaque','{"lineage":{"parentThreadId":"p"}}');
        CREATE TABLE orchestration_v2_projection_turn_items(
         thread_id TEXT,run_id TEXT,node_id TEXT,type TEXT,status TEXT,
         updated_at TEXT,ordinal INTEGER,turn_item_id TEXT,payload_json TEXT);
        CREATE INDEX orchestration_v2_projection_turn_items_failed_error_idx ON orchestration_v2_projection_turn_items
         (thread_id,run_id,node_id,updated_at DESC,ordinal DESC,turn_item_id DESC)
         WHERE type='error' AND status='failed';
        INSERT INTO orchestration_v2_projection_turn_items VALUES
         ('t','r',NULL,'error','failed','1',1,'x','{"failure":{"class":"usage_limit"}}'),
         ('t','r',NULL,'unrelated','failed','2',2,'y','invalid');
        UPDATE orchestration_v2_projection_runs SET status='failed';
        """)
    return host


def test_sync_and_report(ledger: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from harness_core import selection

    monkeypatch.setattr(selection, "now_seconds", lambda: NOW.timestamp() + 100)
    assert selection.read_evidence("writer") is None
    assert t3_runs.status() == "ok"
    assert selection.sync()["unrecorded_children"] == 1
    assert selection.sync()["runs"] == 1
    counts = selection.read_evidence("writer")
    assert counts and counts["local", "actual"]["rate_limit"] == 1
    selection.record_choice("t", kind="writer", recommended="local/chosen")
    selection.handback("t", clean=False)
    selection.outcome(
        "t", verdict="partial", cause="model", rounds=2, confirmed=(0, 1, 2, 0)
    )
    report = selection.report()
    assert report["unrecorded_children"] == 0
    line = report["lines"][0]
    assert (line["clean"], line["handbacks"], line["rounds"], line["landed"]) == (
        0,
        1,
        2,
        1,
    )
    assert line["high"] == line["assessed"] == 1
    assert "opaque" not in repr(report)


def _populate(host: Path, n: int) -> None:
    with closing(sqlite3.connect(host)) as db:
        db.execute(
            """WITH RECURSIVE n(i) AS (SELECT 2 UNION ALL SELECT i+1 FROM n WHERE i<?)
          INSERT INTO orchestration_v2_projection_runs
          SELECT 'r'||i,'t',i,'completed',r.requested_at,r.completed_at,
            json_set(r.payload_json,'$.activeAttemptId','b') FROM n
            CROSS JOIN orchestration_v2_projection_runs r WHERE r.run_id='r' AND i<=?""",
            (n, n),
        )
        db.commit()


@pytest.mark.parametrize("n", [1, 1000, 10000])
def test_statement_count(ledger: Path, n: int, monkeypatch: pytest.MonkeyPatch) -> None:
    import time
    from typing import Any

    from harness_core import selection

    _populate(ledger, n)
    monkeypatch.setattr(selection, "now_seconds", lambda: NOW.timestamp() + 100)
    connect = sqlite3.connect
    calls: list[str] = []

    def traced(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        db = connect(*args, **kwargs)
        db.set_trace_callback(lambda sql: calls.append(sql.split()[0]))
        return db

    monkeypatch.setattr(sqlite3, "connect", traced)
    start = time.monotonic()
    assert selection.sync(size=10001)["runs"] == n
    write = time.monotonic() - start
    sync_calls = len(calls)
    calls.clear()
    start = time.monotonic()
    result = selection.read_evidence("writer")
    read = time.monotonic() - start
    assert result and result["local", "actual"]["switched"] == int(n > 1)
    if n > 1:
        assert result["local", "old"]["runs"] == n - 1
    print(n, sync_calls, len(calls), round(write * 1000, 2), round(read * 1000, 2))
    assert (sync_calls, len(calls)) == (68, 6)


def test_drains_and_rolls_up(ledger: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from harness_core import selection
    from harness_core.errors import HarnessError

    monkeypatch.setattr(selection, "now_seconds", lambda: NOW.timestamp() + 100)
    _populate(ledger, 5)
    assert selection.sync(size=2)["more"]
    with pytest.raises(HarnessError, match="selection_sync_pending"):
        selection.read_evidence("writer")
    for _ in range(8):
        if not selection.sync(size=2)["more"]:
            break
    assert selection.report()["unrecorded_children"] == 1
    selection.handback("t", clean=True, kind="writer")
    selection.outcome(
        "t", verdict="helpful", cause="model", rounds=0, confirmed=(0, 0, 0, 0)
    )
    monkeypatch.setattr(selection, "MAX_ROWS", 3)
    assert selection.sync()["pruned"] == 2
    assert selection.sync()["pruned"] == 0
    monkeypatch.setattr(selection, "now_seconds", lambda: NOW.timestamp() + 181 * 86400)
    assert selection.sync()["runs"] == 0
    assert selection.sync()["runs"] == 0
    with closing(sqlite3.connect(selection.db_path())) as db:
        assert db.execute(
            "SELECT sum(runs),sum(assessed),sum(clean) FROM monthly"
        ).fetchone() == (5, 1, 1)


def test_drift_scope_and_refresh(ledger: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from harness_core import selection
    from harness_core.errors import HarnessError

    monkeypatch.setattr(selection, "now_seconds", lambda: NOW.timestamp() + 100)
    _populate(ledger, 4)
    with closing(sqlite3.connect(ledger)) as db:
        db.executescript("""UPDATE orchestration_v2_projection_runs SET status='running',completed_at=NULL WHERE run_id='r';
          UPDATE orchestration_v2_projection_runs SET status='new' WHERE run_id='r2';""")
    assert selection.sync()["unknown"] == 1
    assert selection.db_path().stat().st_mode & 0o777 == 0o600
    with pytest.raises(HarnessError, match="finished"):
        selection.handback("r", clean=False)
    with closing(sqlite3.connect(ledger)) as db:
        db.executescript("""UPDATE orchestration_v2_projection_runs SET status='completed',
          completed_at='2026-01-01T00:01:00Z' WHERE run_id='r';""")
    assert selection.sync(size=2)["more"]
    assert not selection.sync(size=2)["more"]
    result = selection.read_evidence("writer")
    assert result and result["local", "actual"]["runs"] == 1
    with monkeypatch.context() as other:
        other.setenv("XDG_STATE_HOME", str(ledger.parent / "other"))
        assert selection.read_evidence("writer") is None
        assert not selection.db_path().exists()
    with closing(sqlite3.connect(ledger)) as db:
        db.execute("DROP INDEX orchestration_v2_projection_turn_items_failed_error_idx")
    with pytest.raises(HarnessError, match="shape_refused"):
        selection.sync()
    assert selection.read_evidence("writer") == result


def test_commands(
    ledger: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import harness_cli
    from harness_core import selection

    monkeypatch.setattr(selection, "now_seconds", lambda: NOW.timestamp() + 100)
    _populate(ledger, 2)

    def run(*args: str) -> int:
        return harness_cli.main(["roster", *args, "--json"])

    assert run("sync") == 0
    assert run("choice", "t", "--recommended", "local/other", "--kind", "writer") == 1
    assert (
        run(
            "choice",
            "t",
            "--recommended",
            "local/other",
            "--kind",
            "writer",
            "--reason",
            "domain_fit",
        )
        == 0
    )
    assert run("handback", "t", "--clean", "no") == 0
    assert (
        run(
            "outcome",
            "t",
            "--verdict",
            "partial",
            "--cause",
            "brief",
            "--confirmed",
            "0,1,0,0",
        )
        == 1
    )
    assert (
        run("outcome", "t", "--verdict", "partial", "--cause", "brief", "--rounds", "1")
        == 0
    )
    assert run("outcome", "t", "--verdict", "helpful", "--cause", "model") == 1
    assert (
        run(
            "outcome", "r2", "--verdict", "helpful", "--cause", "model", "--rounds", "1"
        )
        == 0
    )
    assert '"run_id": "r2"' in capsys.readouterr().out
    assert run("report") == 0
    line = json.loads(capsys.readouterr().out)["lines"][0]
    assert (line["kind"], line["assessed"], line["landed"]) == ("writer", 0, 1)


def test_empty_and_concurrent(ledger: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from harness_core import selection

    monkeypatch.setattr(selection, "now_seconds", lambda: NOW.timestamp() + 100)
    selection.sync()
    with ThreadPoolExecutor(2) as pool:
        results = [
            job.result()
            for job in (pool.submit(selection.sync), pool.submit(selection.sync))
        ]
    assert [r["runs"] for r in results] == [1, 1]
    monkeypatch.setenv("XDG_STATE_HOME", str(ledger.parent / "second"))
    with closing(sqlite3.connect(ledger)) as db:
        db.executescript("DELETE FROM orchestration_v2_projection_runs")
    assert selection.sync()["runs"] == 0
    assert selection.read_evidence("writer") == {}


def test_latest_finished_after_sync(
    ledger: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import selection

    monkeypatch.setattr(selection, "now_seconds", lambda: NOW.timestamp() + 100)
    selection.sync()
    _populate(ledger, 3)
    with closing(sqlite3.connect(ledger)) as db:
        db.executescript(
            "UPDATE orchestration_v2_projection_runs SET status='running',completed_at=NULL WHERE run_id='r3'"
        )
    assert selection.handback("t", clean=False, kind="writer") == "r2"
    assert selection.outcome("t", verdict="helpful", cause="model", rounds=1) == "r2"
    selection.sync()
    assert selection.report()["lines"][0]["handbacks"] == 1


def test_batch_same_rules(host: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from typing import Any

    start = NOW.timestamp()
    opened: list[int] = []
    statements: list[str] = []
    connect = sqlite3.connect

    def trace(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        opened.append(1)
        db = connect(*args, **kwargs)
        db.set_trace_callback(lambda sql: statements.append(sql.split()[0]))
        return db

    monkeypatch.setattr(sqlite3, "connect", trace)
    assert t3_runs.models_at([]) == {}
    assert not opened
    for n in (1, 1000, 1001):
        opened.clear()
        statements.clear()
        instants = [start + i / 1000 for i in range(n)]
        result = t3_runs.models_at([("t", x) for x in instants])
        assert all(result["t", x] == ("local", "actual", "executed") for x in instants)
        assert len(opened) == 1
        assert statements.count("SELECT") == 1 + (n > 1000)
    with closing(connect(host)) as db:
        db.executescript("""INSERT INTO orchestration_v2_projection_runs
          SELECT 'r2','u',2,'running',requested_at,NULL,json_set(payload_json,'$.activeAttemptId',NULL)
          FROM orchestration_v2_projection_runs WHERE run_id='r';""")
    mixed = t3_runs.models_at(
        [("t", NOW), ("u", start), ("t", start - 10), ("missing", start), ("u", start)]
    )
    assert mixed == {
        ("t", start): ("local", "actual", "executed"),
        ("u", start): ("local", "chosen", "declared"),
        ("t", start - 10): None,
        ("missing", start): None,
    }
    host.unlink()
    assert t3_runs.models_at([("t", NOW)]) == {("t", start): None}


def test_bad_row_and_changed_identity(
    ledger: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import selection
    from harness_core.errors import HarnessError

    monkeypatch.setattr(selection, "now_seconds", lambda: NOW.timestamp() + 100)
    _populate(ledger, 5)
    with closing(sqlite3.connect(ledger)) as db:
        db.executescript("""
        UPDATE orchestration_v2_projection_runs SET requested_at=NULL WHERE run_id='r2';
        UPDATE orchestration_v2_projection_runs SET payload_json=json_set(payload_json,'$.modelSelection.model','bad value') WHERE run_id='r3';
        UPDATE orchestration_v2_projection_runs SET run_id='unsafe@id' WHERE run_id='r4';
        """)
    result = selection.sync()
    assert result["rows_not_accepted"] == 3 and result["runs"] == 2
    assert selection.sync()["rows_not_accepted"] == 3
    assert selection.report()["rows_not_accepted"] == 3
    with closing(sqlite3.connect(ledger)) as db:
        db.execute(
            "UPDATE orchestration_v2_projection_runs SET requested_at=NULL,ordinal=7 WHERE run_id='r'"
        )
        db.commit()
    with pytest.raises(HarnessError, match="identity_changed"):
        selection.sync()
    with closing(sqlite3.connect(selection.db_path())) as db:
        assert db.execute("SELECT ordinal FROM runs WHERE run_id='r'").fetchone() == (
            1,
        )


def test_owned_source(ledger: Path) -> None:
    assert t3_runs.status() == "ok"
    assert t3_runs.model_at("t", NOW) == ("local", "actual", "executed")
    assert t3_runs.source_id(b"test") == t3_runs.source_id(b"test")


@pytest.mark.parametrize("part", ["home", "userdata", "file"])
@pytest.mark.parametrize("problem", ["linked", "foreign_owner"])
def test_untrusted_source(
    ledger: Path, part: str, problem: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import stat

    from harness_core.errors import HarnessError

    home = ledger.parent.parent
    target = {"home": home, "userdata": ledger.parent, "file": ledger}[part]
    if problem == "linked":
        if target == home:
            link = home / "linked-home"
            link.symlink_to(home, target_is_directory=True)
            monkeypatch.setenv("T3CODE_HOME", str(link))
        else:
            moved = target.rename(home / "moved")
            target.symlink_to(moved, target_is_directory=part == "userdata")
    else:
        original = Path.lstat

        def foreign_owner(path: Path) -> os.stat_result:
            info = original(path)
            if path != target:
                return info
            values = list(info)
            values[stat.ST_UID] = os.geteuid() + 1
            return os.stat_result(values)

        monkeypatch.setattr(Path, "lstat", foreign_owner)

    def unexpected_open(*args: object, **kwargs: object) -> None:
        pytest.fail("SQLite must not be opened for an untrusted source")

    monkeypatch.setattr(sqlite3, "connect", unexpected_open)
    assert t3_runs.status() == "source_missing"
    assert t3_runs.model_at("t", NOW) is None
    with pytest.raises(HarnessError, match="t3_run_source_missing"):
        t3_runs.source_id(b"test")


def test_aliased_file(ledger: Path) -> None:
    from harness_core.errors import HarnessError

    ledger.with_name("second-name").hardlink_to(ledger)
    assert t3_runs.status() == "source_missing"
    with pytest.raises(HarnessError, match="t3_run_source_missing"):
        t3_runs.source_id(b"test")


def test_sync_discards_unsafe_models(
    ledger: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import selection

    monkeypatch.setattr(selection, "now_seconds", lambda: NOW.timestamp() + 100)
    _populate(ledger, 3)
    with closing(sqlite3.connect(ledger)) as db:
        db.execute(
            """UPDATE orchestration_v2_projection_runs
                      SET payload_json=json_set(payload_json,'$.modelSelection.model',?,'$.activeAttemptId','a')
                      WHERE run_id='r2'""",
            ("one/two/three",),
        )
        db.execute(
            """UPDATE orchestration_v2_projection_provider_turns
                      SET payload_json=json_set(payload_json,'$.model',?)
                      WHERE run_attempt_id='b'""",
            ("m" * 4096,),
        )
        db.commit()
    result = selection.sync()
    assert result["rows_not_accepted"] == 2
    with closing(sqlite3.connect(selection.db_path())) as db:
        assert db.execute("SELECT run_id FROM runs").fetchall() == [("r",)]
