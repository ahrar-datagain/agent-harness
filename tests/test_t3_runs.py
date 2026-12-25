"""Synthetic T3 projection, including attempts that must never supply a model."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import paths, selection, selection_facts, t3_runs, telemetry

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


def test_all_models_that_worked_in_a_thread_since_a_moment(host: Path) -> None:
    first = ("local", "actual", "executed")
    began = NOW.timestamp()
    assert t3_runs.models_since("t", began) == [first]
    assert t3_runs.models_since("t", began + 3600) == []
    run = {"activeAttemptId": "c"}
    more = {**run, "modelSelection": {"instanceId": "other", "model": "asked"}}
    add = "INSERT INTO orchestration_v2_projection_runs VALUES (?,'t',?,?,'',?,?)"
    with closing(sqlite3.connect(host)) as db:
        db.execute(add, ("r2", 2, "running", None, json.dumps(more)))
        # One that still waits has worked nowhere.
        db.execute(add, ("r3", 3, "queued", None, json.dumps(more)))
        db.commit()
    asked = ("other", "asked", "declared")
    assert t3_runs.models_since("t", began) == [first, asked]
    assert t3_runs.models_since("t", began + 3600) == [asked]
    with closing(sqlite3.connect(host)) as db:
        done = "2026-01-01T02:00:00.000Z"
        db.execute(add, ("r4", 4, "completed", done, json.dumps(run)))
        db.commit()
    assert t3_runs.models_since("t", began + 3600) == [asked, None]
    assert t3_runs.models_since("other", began) == []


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


def test_when_an_empty_account_has_room_again(ledger: Path) -> None:
    host = ledger
    assert t3_runs.full_until("t") == 0.0, "a limit, and T3 does not know until when"
    failure = {"class": "usage_limit", "resetAt": "2026-01-02T00:00:00.000Z"}
    add = "INSERT INTO orchestration_v2_projection_turn_items VALUES('t','r',NULL,'error','failed',?,?,?,?)"
    with closing(sqlite3.connect(host)) as db:
        db.execute(add, ("2", 2, "y", json.dumps({"failure": failure})))
        db.commit()
    until = datetime(2026, 1, 2, tzinfo=UTC).timestamp()
    assert t3_runs.full_until("t") == until
    assert t3_runs.full_until("other") is None
    # It has worked again since, and then something else went wrong.
    with closing(sqlite3.connect(host)) as db:
        db.execute(
            "INSERT INTO orchestration_v2_projection_runs VALUES('r2','t',2,'failed','','','{}')"
        )
        db.commit()
    assert t3_runs.full_until("t") is None
    host.unlink()
    assert t3_runs.full_until("t") is None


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
    assert (sync_calls, len(calls)) == (88, 6)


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
    refused = selection.sync()["refused"]
    assert refused["count"] == 1
    assert refused["runs"][0]["found"] == {"thread_id": "t", "ordinal": 7}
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


def test_content_filter_failure_codes(
    ledger: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import selection

    assert {
        "content_filter",
        "contentFilter",
        "content_policy_violation",
        "cyberPolicy",
    } <= set(t3_runs.CONTENT_FILTER_CODES)

    cases: list[tuple[str, dict[str, str], str]] = [
        (
            "r_cyber",
            {"class": "provider_error", "code": "cyberPolicy"},
            "content_filter",
        ),
        (
            "r_cf1",
            {"class": "provider_error", "code": "content_filter"},
            "content_filter",
        ),
        (
            "r_cf2",
            {"class": "provider_error", "code": "contentFilter"},
            "content_filter",
        ),
        (
            "r_cf3",
            {"class": "provider_error", "code": "content_policy_violation"},
            "content_filter",
        ),
        ("r_unknown", {"class": "provider_error", "code": "unexpectedCode"}, "other"),
        ("r_nocode", {"class": "provider_error"}, "other"),
        ("r_rate", {"class": "usage_limit"}, "rate_limit"),
        ("r_net", {"class": "transport_error"}, "transport"),
    ]
    with closing(sqlite3.connect(ledger)) as db:
        db.execute("DELETE FROM orchestration_v2_projection_turn_items")
        base_payload = db.execute(
            "SELECT payload_json FROM orchestration_v2_projection_runs WHERE run_id='r'"
        ).fetchone()[0]
        db.execute("DELETE FROM orchestration_v2_projection_runs")
        for ordinal, (run_id, failure, _) in enumerate(cases, start=1):
            db.execute(
                "INSERT INTO orchestration_v2_projection_runs VALUES (?,'t',?,'failed',?,?,?)",
                (
                    run_id,
                    ordinal,
                    "2026-01-01T00:00:00.000Z",
                    "2026-01-01T00:01:00.000Z",
                    base_payload,
                ),
            )
            error_payload = {
                "failure": {**failure, "message": "OMITTED_FAILURE_TEXT"},
            }
            db.execute(
                "INSERT INTO orchestration_v2_projection_turn_items VALUES ('t',?,NULL,'error','failed','1',1,?,?)",
                (run_id, f"item_{ordinal}", json.dumps(error_payload)),
            )
        db.commit()

    monkeypatch.setattr(selection, "now_seconds", lambda: NOW.timestamp() + 100)
    assert not selection.sync()["more"]
    with closing(sqlite3.connect(selection.db_path())) as db:
        stored = dict(db.execute("SELECT run_id, stop_class FROM runs").fetchall())
    assert stored == {run_id: expected for run_id, _, expected in cases}
    assert b"OMITTED_FAILURE_TEXT" not in selection.db_path().read_bytes()
    counts = selection.read_evidence("writer")
    assert counts is not None
    stats = counts["local", "actual"]
    assert (
        stats["runs"],
        stats["content_filter"],
        stats["rate_limit"],
        stats["transport"],
    ) == (len(cases), 4, 1, 1)


def test_recheck_stored_other_failures_paged_missing_and_annotations(
    ledger: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import selection
    from harness_core.errors import HarnessError

    day = 86400
    later_now = NOW.timestamp() + 4 * day
    old_req = "2026-01-01T00:00:00.000Z"
    old_done = "2026-01-01T00:01:00.000Z"
    mid_req = "2026-01-02T00:00:00.000Z"
    mid_done = "2026-01-02T00:01:00.000Z"

    failed_specs = [
        ("f1", "cyberPolicy"),
        ("f2", "cyberPolicy"),
        ("f3", "cyberPolicy"),
        ("f4", "unknownCode"),
        ("f5", "deletedUpstream"),
        ("f6", "secondCode"),
    ]
    with closing(sqlite3.connect(ledger)) as db:
        base_payload = db.execute(
            "SELECT payload_json FROM orchestration_v2_projection_runs WHERE run_id='r'"
        ).fetchone()[0]
        db.execute("DELETE FROM orchestration_v2_projection_runs")
        db.execute("DELETE FROM orchestration_v2_projection_turn_items")
        for idx, (run_id, code) in enumerate(failed_specs, start=1):
            db.execute(
                "INSERT INTO orchestration_v2_projection_runs VALUES (?,'t',?,'failed',?,?,?)",
                (run_id, idx, old_req, old_done, base_payload),
            )
            db.execute(
                "INSERT INTO orchestration_v2_projection_turn_items VALUES ('t',?,NULL,'error','failed','1',1,?,?)",
                (
                    run_id,
                    f"err_{idx}",
                    json.dumps({"failure": {"class": "provider_error", "code": code}}),
                ),
            )
        for idx in range(7, 11):
            db.execute(
                "INSERT INTO orchestration_v2_projection_runs VALUES (?,'t',?,'completed',?,?,?)",
                (f"ok{idx}", idx, mid_req, mid_done, base_payload),
            )
        db.commit()

    monkeypatch.setattr(selection, "now_seconds", lambda: later_now)
    assert not selection.sync(size=100)["more"]
    # Record annotations on both a run that will reclassify (f1) and one that
    # will disappear from T3 before recheck (f5).
    selection.choice("f1", kind="review", recommended="local/chosen")
    selection.handback("f1", clean=False, kind="review")
    selection.outcome("f1", verdict="partial", cause="brief", rounds=1)
    selection.handback("f5", clean=True, kind="review")
    with closing(sqlite3.connect(selection.db_path())) as db:
        db.execute("UPDATE runs SET verify_clean=1 WHERE run_id='f1'")
        db.execute("UPDATE runs SET verify_clean=0 WHERE run_id='f5'")
        db.execute("UPDATE runs SET stop_class='other' WHERE status='failed'")
        cols = {r[1] for r in db.execute("PRAGMA table_info(state)")}
        if "stop_rules" in cols:
            db.execute("ALTER TABLE state DROP COLUMN stop_rules")
        db.commit()
    with closing(sqlite3.connect(ledger)) as db:
        db.execute("DELETE FROM orchestration_v2_projection_runs WHERE run_id='f5'")
        db.commit()

    # Multi-page recheck with size=2: overlap only touches ok9 and ok10, never f1..f6.
    first = selection.sync(size=2)
    assert first["more"] is True
    with pytest.raises(HarnessError, match="selection_sync_pending"):
        selection.read_evidence("review")
    with closing(sqlite3.connect(selection.db_path())) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (1,)
        state_rules = db.execute("SELECT stop_rules FROM state").fetchone()[0]
        assert state_rules.startswith("pending:")

    total_missing = first["missing"]
    for _ in range(10):
        page = selection.sync(size=2)
        total_missing += page["missing"]
        if not page["more"]:
            break
    else:
        pytest.fail("recheck did not drain")

    assert total_missing >= 1
    with closing(sqlite3.connect(selection.db_path())) as db:
        db.row_factory = sqlite3.Row
        rows = {
            r["run_id"]: dict(r) for r in db.execute("SELECT * FROM runs").fetchall()
        }
        final_rules = db.execute("SELECT stop_rules FROM state").fetchone()[0]
    assert final_rules == f"{t3_runs.run_rules_version()}:{later_now!r}"
    assert rows["f1"]["stop_class"] == "content_filter"
    assert rows["f2"]["stop_class"] == "content_filter"
    assert rows["f3"]["stop_class"] == "content_filter"
    assert rows["f4"]["stop_class"] == "other"
    assert rows["f5"]["stop_class"] == "other"
    assert rows["f6"]["stop_class"] == "other"
    # Annotations and verify_clean are untouched on both reclassified and missing rows.
    assert (
        rows["f1"]["kind"],
        rows["f1"]["recommended"],
        rows["f1"]["clean"],
        rows["f1"]["verdict"],
        rows["f1"]["cause"],
        rows["f1"]["rounds"],
        rows["f1"]["verify_clean"],
    ) == ("review", "local/chosen", 0, "partial", "brief", 1, 1)
    assert rows["f1"]["handback_at"] is not None
    assert (rows["f5"]["kind"], rows["f5"]["clean"], rows["f5"]["verify_clean"]) == (
        "review",
        1,
        0,
    )
    counts = selection.read_evidence("review")
    assert counts is not None
    assert counts["local", "actual"]["content_filter"] == 3
    assert counts["local", "actual"]["runs"] == 10

    # Changing the rule set mid-recheck resets the cursor so already-passed pages
    # are checked under the newer rule set too.
    monkeypatch.setattr(
        t3_runs,
        "CONTENT_FILTER_CODES",
        (*t3_runs.CONTENT_FILTER_CODES, "secondCode"),
    )
    mid = selection.sync(size=2)
    assert mid["more"] is True
    monkeypatch.setattr(
        t3_runs,
        "CONTENT_FILTER_CODES",
        (*t3_runs.CONTENT_FILTER_CODES, "unknownCode"),
    )
    for _ in range(10):
        if not selection.sync(size=2)["more"]:
            break
    else:
        pytest.fail("second recheck did not drain")
    with closing(sqlite3.connect(selection.db_path())) as db:
        stored = dict(
            db.execute(
                "SELECT run_id, stop_class FROM runs WHERE run_id IN ('f4','f5','f6')"
            ).fetchall()
        )
    assert stored == {"f4": "content_filter", "f5": "other", "f6": "content_filter"}


@pytest.mark.parametrize("n", [1, 1000])
def test_failed_sync_statement_counts(
    ledger: Path, n: int, monkeypatch: pytest.MonkeyPatch
) -> None:

    from harness_core import selection

    day = 86400
    later_now = NOW.timestamp() + 4 * day
    old_req = "2026-01-01T00:00:00.000Z"
    old_done = "2026-01-01T00:01:00.000Z"
    mid_req = "2026-01-02T00:00:00.000Z"
    mid_done = "2026-01-02T00:01:00.000Z"

    with closing(sqlite3.connect(ledger)) as db:
        base_payload = db.execute(
            "SELECT payload_json FROM orchestration_v2_projection_runs WHERE run_id='r'"
        ).fetchone()[0]
        db.execute("DELETE FROM orchestration_v2_projection_runs")
        db.execute("DELETE FROM orchestration_v2_projection_turn_items")
        db.execute(
            """WITH RECURSIVE s(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM s WHERE i<?)
            INSERT INTO orchestration_v2_projection_runs
            SELECT 'f'||i,'t',i,'failed',?,?,? FROM s""",
            (n, old_req, old_done, base_payload),
        )
        db.execute(
            """WITH RECURSIVE s(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM s WHERE i<?)
            INSERT INTO orchestration_v2_projection_turn_items
            SELECT 't','f'||i,NULL,'error','failed','1',1,'x'||i,
                   '{"failure":{"class":"provider_error","code":"cyberPolicy"}}' FROM s""",
            (n,),
        )
        db.commit()

    monkeypatch.setattr(selection, "now_seconds", lambda: later_now)
    connect = sqlite3.connect
    calls: list[str] = []

    def traced(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        db = connect(*args, **kwargs)
        db.set_trace_callback(lambda sql: calls.append(sql.split()[0]))
        return db

    # 1. Fresh store & 2. Steady store
    monkeypatch.setattr(sqlite3, "connect", traced)
    calls.clear()
    fresh_res = selection.sync(size=1001)
    fresh_calls = len(calls)
    assert not fresh_res["more"] and fresh_res["runs"] == n

    calls.clear()
    steady_res = selection.sync(size=1001)
    steady_calls = len(calls)
    assert not steady_res["more"]
    monkeypatch.setattr(sqlite3, "connect", connect)

    counts = selection.read_evidence("writer")
    assert counts is not None and counts["local", "actual"]["content_filter"] == n

    # Append 1,005 newer completed runs (>24h old) so the n failed runs sit
    # outside both the 24h recent window and the 1,001-row host overlap.
    with closing(connect(ledger)) as db:
        db.execute(
            """WITH RECURSIVE s(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM s WHERE i<1005)
            INSERT INTO orchestration_v2_projection_runs
            SELECT 'ok'||i,'t',?+i,'completed',?,?,? FROM s""",
            (n, mid_req, mid_done, base_payload),
        )
        db.commit()
    while selection.sync(size=1001)["more"]:
        pass

    # 3. One-time upgrade on existing store without stop_rules column
    with closing(connect(selection.db_path())) as db:
        db.execute("UPDATE runs SET stop_class='other' WHERE status='failed'")
        cols = {r[1] for r in db.execute("PRAGMA table_info(state)")}
        if "stop_rules" in cols:
            db.execute("ALTER TABLE state DROP COLUMN stop_rules")
        db.commit()

    monkeypatch.setattr(sqlite3, "connect", traced)
    calls.clear()
    assert selection.sync(size=1001)["more"]
    upgrade_calls = len(calls)
    monkeypatch.setattr(sqlite3, "connect", connect)
    while selection.sync(size=1001)["more"]:
        pass
    counts = selection.read_evidence("writer")
    assert counts is not None and counts["local", "actual"]["content_filter"] == n

    # 4. Later change of CONTENT_FILTER_CODES (column already exists)
    with closing(connect(ledger)) as db:
        db.execute(
            """UPDATE orchestration_v2_projection_turn_items
               SET payload_json='{"failure":{"class":"provider_error","code":"laterPolicyCode"}}'"""
        )
        db.commit()
    with closing(connect(selection.db_path())) as db:
        db.execute("UPDATE runs SET stop_class='other' WHERE status='failed'")
        db.commit()
    monkeypatch.setattr(
        t3_runs,
        "CONTENT_FILTER_CODES",
        (*t3_runs.CONTENT_FILTER_CODES, "laterPolicyCode"),
    )

    monkeypatch.setattr(sqlite3, "connect", traced)
    calls.clear()
    assert selection.sync(size=1001)["more"]
    recheck_calls = len(calls)
    monkeypatch.setattr(sqlite3, "connect", connect)
    while selection.sync(size=1001)["more"]:
        pass
    counts = selection.read_evidence("writer")
    assert counts is not None and counts["local", "actual"]["content_filter"] == n

    # Fresh (88, it makes the tables), steady (75), one page of a recheck after a change of the rules
    # (it also looks for forgotten runs and checks, and retires nothing yet), and
    # the same page with the one-time STRICT ALTER TABLE (+2 SQLite trace events).
    print(n, fresh_calls, steady_calls, upgrade_calls, recheck_calls)
    assert (fresh_calls, steady_calls, upgrade_calls, recheck_calls) == (88, 75, 72, 70)


def test_stop_rules_gate_applies_only_to_read_evidence(
    ledger: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import harness_cli
    from harness_core import selection
    from harness_core.errors import HarnessError

    monkeypatch.setattr(selection, "now_seconds", lambda: NOW.timestamp() + 100)
    # Missing store keeps its existing behavior (None for advice, selection_missing for others).
    assert selection.read_evidence("writer") is None
    with pytest.raises(HarnessError, match="selection_missing"):
        selection.report()
    with pytest.raises(HarnessError, match="selection_missing"):
        selection.handback("t", clean=True, kind="writer")

    # Populate a store, then strip stop_rules to simulate the pre-a1c4faf schema
    # with pending=0. Only read_evidence (which shows stop counts) refuses.
    assert not selection.sync()["more"]
    with closing(sqlite3.connect(selection.db_path())) as db:
        db.execute("ALTER TABLE state DROP COLUMN stop_rules")
        db.commit()

    with pytest.raises(HarnessError, match="selection_sync_pending"):
        selection.read_evidence("writer")
    assert selection.report()["source"] == "ok"
    assert selection.choice("t", kind="writer", recommended="local/chosen") == "r"
    assert selection.handback("t", clean=True, kind="writer") == "r"
    assert selection.outcome("t", verdict="helpful", cause="model") == "r"
    assert selection.read_unit_runs({"t"}, set())[3] == []

    # After sync, stop_rules matches and read_evidence succeeds.
    assert not selection.sync()["more"]
    assert selection.read_evidence("writer") is not None

    # A pending:<rules> marker with pending=0 still refuses read_evidence only.
    with closing(sqlite3.connect(selection.db_path())) as db:
        db.execute("UPDATE state SET pending=0, stop_rules='pending:'||stop_rules")
        db.commit()
    with pytest.raises(HarnessError, match="selection_sync_pending"):
        selection.read_evidence("writer")
    assert selection.report()["source"] == "ok"
    assert not selection.sync()["more"]
    assert selection.read_evidence("writer") is not None

    # A truly pending refresh (pending=1) still refuses report/handback with the sync hint.
    with closing(sqlite3.connect(selection.db_path())) as db:
        db.execute("UPDATE state SET pending=1")
        db.commit()
    assert harness_cli.main(["roster", "report"]) == 1
    out = capsys.readouterr().out
    assert "selection_sync_pending" in out and "Run harness roster sync." in out
    assert (
        harness_cli.main(
            ["roster", "handback", "r", "--clean", "yes", "--kind", "writer"]
        )
        == 1
    )
    out = capsys.readouterr().out
    assert "selection_sync_pending" in out and "Run harness roster sync." in out

    # Replaced T3 store on an un-rechecked store: sync fails, report and stored
    # handback still work, and read_evidence still refuses.
    with closing(sqlite3.connect(selection.db_path())) as db:
        db.execute("UPDATE state SET pending=0")
        db.execute("ALTER TABLE state DROP COLUMN stop_rules")
        db.commit()
    replacement = ledger.with_name("statev2.new")
    replacement.write_bytes(ledger.read_bytes())
    replacement.replace(ledger)
    with pytest.raises(HarnessError, match="t3_run_source_changed"):
        selection.sync()
    assert selection.report()["source"] == "ok"
    assert selection.handback("r", clean=False, kind="writer") == "r"
    with pytest.raises(HarnessError, match="selection_sync_pending"):
        selection.read_evidence("writer")


def _receipts(files: int) -> None:
    folder = paths.resolve().state / "receipts"
    folder.mkdir(parents=True)
    for n in range(files):
        with closing(sqlite3.connect(folder / f"{n:064x}.sqlite3")) as db:
            db.execute(
                "CREATE TABLE receipts(receipt_id TEXT,thread_id TEXT,created_at INTEGER,ok INTEGER)"
            )
            db.execute("INSERT INTO receipts VALUES(?,'t',1,1)", (f"r{n}",))
            db.commit()


def test_the_results_of_checks_need_no_other_round_over_the_runs(
    ledger: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _receipts(40)
    rounds: list[int] = []
    read = t3_runs.read_page

    def counted(**given: Any) -> Any:
        rounds.append(1)
        return read(**given)

    monkeypatch.setattr(t3_runs, "read_page", counted)
    first = selection.sync()
    # It says how far it is.
    assert (first["more"], first["facts_more"], first["facts_left"]) == (
        False,
        True,
        39,
    )
    rest = selection.sync(extra=60)
    assert (rest["facts_more"], rest["facts_left"]) == (False, 0)
    assert len(rounds) == 2 and rest["facts_errors"] == 0


def test_the_results_of_checks_stop_in_time_and_for_others(
    ledger: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _receipts(40)
    clock = iter(range(0, 1000, 5))
    monkeypatch.setattr(selection, "elapsed", lambda: next(clock))
    # Three pages within 15 seconds, after the one that comes with the runs.
    assert selection.sync(extra=15)["facts_left"] == 37
    reconcile = selection_facts.reconcile

    def begun(db: sqlite3.Connection, **given: int) -> dict[str, Any]:
        """Another session begins its round right after this page."""
        found = reconcile(db, **given)
        db.execute("UPDATE state SET pending=1")
        return found

    monkeypatch.setattr(selection_facts, "reconcile", begun)
    done = selection.sync(extra=60)
    assert (done["more"], done["facts_left"]) == (False, 36)


def test_a_sync_that_stops_in_time_says_what_is_left(
    ledger: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _receipts(3)
    clock = iter(range(0, 1000, 20))
    monkeypatch.setattr(selection, "elapsed", lambda: next(clock))
    assert harness_cli.main(["roster", "sync"]) == 0
    assert "2 files of receipts are still to be read." in capsys.readouterr().out


def test_a_damaged_file_of_receipts_is_not_the_last_one(ledger: Path) -> None:
    _receipts(3)
    first = paths.resolve().state / f"receipts/{0:064x}.sqlite3"
    first.write_bytes(b"damaged")
    found = selection.sync()
    assert found["facts_errors"] == 1
    assert (found["facts_more"], found["facts_left"]) == (True, 2)


def _hand_in(unit: str, thread: str) -> None:
    """What a session writes 20 seconds after the run of the fixture was asked for."""
    meta = (
        f'{{"unit":"{unit}","outcome":"accepted","reasons":[],"first":true,"own":true}}'
    )
    with closing(sqlite3.connect(telemetry.db_path(paths.resolve()))) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS events(
          id INTEGER PRIMARY KEY,ts INTEGER,thread_id TEXT,kind TEXT,ok INTEGER,meta TEXT)""")
        db.execute(
            "INSERT INTO events(ts,thread_id,kind,ok,meta) VALUES(?,?,'work_attempt',1,?)",
            (int(NOW.timestamp()) + 9, thread, meta),
        )
        db.commit()


@pytest.mark.parametrize("step", ["runs", "results"])
def test_a_hand_in_during_a_sync_waits_for_its_run(
    ledger: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """Its run is read by the next sync only, and nobody reads an event a second time."""
    monkeypatch.setattr(selection, "now_seconds", lambda: NOW.timestamp() + 100)
    _receipts(3)
    _hand_in("one", "t")
    calls: list[str] = []

    def meanwhile() -> None:
        """Another thread begins, works and hands in."""
        with closing(sqlite3.connect(ledger)) as db:
            db.execute("""INSERT INTO orchestration_v2_projection_runs
              SELECT 'new','u',1,'completed',requested_at,completed_at,payload_json
              FROM orchestration_v2_projection_runs WHERE run_id='r'""")
            db.commit()
        _hand_in("two", "u")

    def submits() -> list[tuple[str, str]]:
        with selection.store() as db:
            found = db.execute(
                "SELECT run_id,link FROM run_facts WHERE signal='submit' ORDER BY link"
            )
            return [(run, unit) for run, unit in found]

    read, reconcile = t3_runs.read_page, selection_facts.reconcile

    def runs(**given: Any) -> Any:
        page = read(**given)
        calls.append("runs")
        if step == "runs" and calls.count("runs") == 1:
            meanwhile()
        return page

    def results(db: sqlite3.Connection, **given: int) -> dict[str, Any]:
        calls.append("results")
        if step == "results" and calls.count("results") == 2:
            meanwhile()
        return reconcile(db, **given)

    monkeypatch.setattr(t3_runs, "read_page", runs)
    monkeypatch.setattr(selection_facts, "reconcile", results)
    assert not selection.sync(extra=60)["facts_more"]
    assert submits() == [("r", "one")] and calls.count("results") == 3
    selection.sync(extra=60)
    assert submits() == [("r", "one"), ("new", "two")]
