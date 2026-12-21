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
        """SELECT 'local','chosen',message
          FROM orchestration_v2_projection_runs WHERE thread_id=?1 AND ?2 IS NOT NULL""",
    )
    assert t3_runs.model_at("t", NOW) is None
