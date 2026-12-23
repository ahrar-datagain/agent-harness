"""Which model a recorded run counts for: one name per model, one model per run."""

import json
import sqlite3
from collections.abc import Sequence
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_cli import roster_runs
from harness_core import catalog, selection, t3_runs

NOW = datetime(2026, 1, 9, tzinfo=UTC)
NEON, CARBON = "gemini-4-neon", "gemini-4-carbon"
OPUS5, OPUS6, FABLE = "claude-opus-5-5", "claude-opus-5-6", "claude-fable-5-2"
DDL = """
CREATE TABLE effect_sql_migrations(migration_id INTEGER PRIMARY KEY);
INSERT INTO effect_sql_migrations VALUES(164);
CREATE TABLE orchestration_v2_projection_runs(
 run_id TEXT PRIMARY KEY, thread_id TEXT, ordinal INTEGER, status TEXT,
 requested_at TEXT, completed_at TEXT, payload_json TEXT);
CREATE UNIQUE INDEX orchestration_v2_projection_runs_thread_ordinal_idx
 ON orchestration_v2_projection_runs(thread_id,ordinal);
CREATE TABLE orchestration_v2_projection_provider_turns(
 thread_id TEXT, run_attempt_id TEXT, ordinal INTEGER, payload_json TEXT);
CREATE INDEX orchestration_v2_projection_provider_turns_attempt_idx
 ON orchestration_v2_projection_provider_turns(run_attempt_id);
CREATE TABLE orchestration_v2_projection_threads(
 thread_id TEXT PRIMARY KEY, project_id TEXT, payload_json TEXT);
CREATE TABLE orchestration_v2_projection_turn_items(
 thread_id TEXT, run_id TEXT, node_id TEXT, type TEXT, status TEXT,
 updated_at TEXT, ordinal INTEGER, turn_item_id TEXT, payload_json TEXT);
CREATE INDEX orchestration_v2_projection_turn_items_failed_error_idx
 ON orchestration_v2_projection_turn_items
 (thread_id,run_id,node_id,updated_at DESC,ordinal DESC,turn_item_id DESC)
 WHERE type='error' AND status='failed';
"""


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path / "t3"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(selection, "now_seconds", lambda: NOW.timestamp())
    db = tmp_path / "t3/userdata/statev2.sqlite"
    db.parent.mkdir(parents=True)
    with closing(sqlite3.connect(db)) as conn:
        conn.executescript(DDL)
    return db


def add(
    host: Path,
    run: str,
    asked: str,
    last: str | None,
    answered: Sequence[str] | None = None,
    *,
    instance: str = "antigravity",
    age_days: float = 3,
) -> None:
    thread, _, ordinal = run.partition("-")
    start = NOW - timedelta(days=age_days)
    turn: dict[str, Any] = {} if last is None else {"model": last}
    if answered is not None:
        turn["turnTokenUsage"] = {"models": answered}
    with closing(sqlite3.connect(host)) as db:
        db.execute(
            "INSERT INTO orchestration_v2_projection_runs VALUES(?,?,?,'completed',?,?,?)",
            (
                run,
                thread,
                int(ordinal),
                start.isoformat(),
                (start + timedelta(minutes=5)).isoformat(),
                json.dumps(
                    {
                        "startedAt": start.isoformat(),
                        "activeAttemptId": "a" + run,
                        "modelSelection": {
                            "instanceId": instance,
                            "model": asked,
                            "options": {"effort": "xhigh"},
                        },
                    }
                ),
            ),
        )
        db.execute(
            "INSERT INTO orchestration_v2_projection_provider_turns VALUES(?,?,1,?)",
            (thread, "a" + run, json.dumps(turn)),
        )
        db.commit()


def stored(*fields: str) -> dict[str, Any]:
    with closing(sqlite3.connect(selection.db_path())) as db:
        rows = db.execute(f"SELECT run_id,{','.join(fields)} FROM runs").fetchall()
    return {r[0]: r[1] if len(fields) == 1 else r[1:] for r in rows}


def drain(size: int = 1000) -> int:
    for page in range(1, 40):
        if not selection.sync(size=size)["more"]:
            return page
    pytest.fail("sync did not drain")


@pytest.mark.parametrize(
    ("last", "listed", "failed", "expected"),
    [
        (NEON, [NEON], False, [NEON]),
        # As T3 gives the name. Which version it stands for is asked when it is used.
        (NEON + "-xhigh", [NEON.upper() + "-xhigh"], False, [NEON + "-xhigh"]),
        (None, [NEON], False, [NEON]),
        (NEON, [CARBON, NEON], False, [CARBON, NEON]),
        (NEON, [CARBON], False, [CARBON, NEON]),
        # T3 names the last model only. An earlier one stays unseen.
        (NEON, None, False, None),
        (NEON, [], True, None),
        # Nobody answered, and T3 itself holds a failure. Without that nobody can tell.
        (None, [], True, []),
        (None, [], False, None),
        (None, None, True, None),
    ],
)
def test_who_answered_a_run(
    last: str | None, listed: list[str] | None, failed: bool, expected: list[str] | None
) -> None:
    found = catalog.answers(last, listed, failed)
    assert (None if found is None else json.loads(found)) == expected


@pytest.mark.parametrize(
    ("asked", "last", "answered", "model", "line"),
    [
        # The provider adds the effort to the name. T3 lists the model without it.
        (NEON, NEON + "-xhigh", [NEON + "-xhigh"], NEON, "gemini-neon"),
        (NEON, NEON + "-high", None, NEON, "gemini-neon"),
        # An effort ending that belongs to the listed name stays.
        ("sky-3-flash-high", "sky-3-flash-high", None, None, "sky-flash-high"),
        ("sky-2-codex-max", "sky-2-codex-max", None, None, "sky-codex-max"),
        # The whole run was done by one model, though another was asked for.
        ("sky-2-sol", "sky-3-astra", ["sky-3-astra"], None, "sky-astra"),
        # The provider's dated or dotted form of the same version is one model.
        (OPUS5, OPUS5, [OPUS5 + "-20260922", "claude-opus-5.5"], None, "claude-opus"),
        # Changed on the way, also when it ends on the model that was asked for.
        (FABLE, OPUS6, [FABLE, OPUS6], None, None),
        (OPUS6, OPUS6, [OPUS5, OPUS6], None, None),
        (OPUS5, OPUS5, [OPUS5, FABLE], None, None),
        (NEON, NEON + "-high", [CARBON + "-high", NEON + "-high"], NEON, None),
        # A list that leaves out the last model cannot show that one model did it.
        (OPUS5, FABLE, [OPUS5], None, None),
        # Without a list the last name only counts when it is what was asked for.
        (OPUS5, OPUS5, None, None, "claude-opus"),
        (OPUS5, OPUS5, [], None, "claude-opus"),
        (OPUS5, FABLE, None, None, None),
        ("default", OPUS5, None, None, "claude-opus"),
        # Another model with an effort ending. Which listed model that is stays open.
        (CARBON, NEON + "-high", [NEON + "-high"], None, None),
        (OPUS5, None, None, None, None),
        (OPUS5, None, [OPUS5], None, None),
    ],
)
def test_credit(
    asked: str,
    last: str | None,
    answered: list[str] | None,
    model: str | None,
    line: str | None,
) -> None:
    assert catalog.credited(asked, last, answered) == (model or last, line)


def test_runs_count_for_the_model_that_did_them(host: Path) -> None:
    add(host, "n-1", NEON, NEON + "-xhigh", [NEON + "-xhigh"])
    add(host, "n-2", NEON, NEON + "-high", [NEON + "-high"])
    add(host, "n-3", CARBON, CARBON + "-high", [CARBON + "-high"])
    for run, asked, last, answered in (
        ("c-1", OPUS5, OPUS5, [OPUS5]),
        ("c-2", OPUS6, OPUS6, [OPUS5, OPUS6]),
        ("c-3", OPUS5, OPUS5, [OPUS5, FABLE]),
        ("c-4", FABLE, OPUS6, [FABLE, OPUS6]),
    ):
        add(host, run, asked, last, answered, instance="claudeAgent")
    drain()
    assert stored("line") == {
        "n-1": "gemini-neon",
        "n-2": "gemini-neon",
        "n-3": "gemini-carbon",
        "c-1": "claude-opus",
        "c-2": None,
        "c-3": None,
        "c-4": None,
    }
    counts = selection.read_evidence("review")
    assert counts is not None
    assert {key: row["runs"] for key, row in counts.items()} == {
        ("antigravity", "gemini-neon"): 2,
        ("antigravity", "gemini-carbon"): 1,
        ("claudeAgent", "claude-opus"): 1,
    }
    # Another effort is not another model. Another model is.
    assert stored("switched")["n-1"] == 0 and stored("switched")["n-2"] == 1
    assert selection.report()["uncredited"] == 3


def _as_the_older_build_left_it() -> None:
    """Raw names, a line for every run, the first check, and that build's own mark."""
    with closing(sqlite3.connect(selection.db_path())) as db:
        db.executescript(f"""
        UPDATE runs SET executed_model='{NEON}-xhigh',line='gemini-neon-xhigh'
          WHERE run_id LIKE 'n-%';
        UPDATE runs SET line='claude-opus' WHERE run_id LIKE 'c-%';
        UPDATE runs SET executed_model='{OPUS6}',line='claude-opus' WHERE run_id='g-2';
        UPDATE runs SET verify_clean=0 WHERE run_id='c-1';
        UPDATE state SET stop_rules='0123456789abcdef';
        """)


@pytest.mark.parametrize("size", [2, 1000])
def test_stored_rows_are_corrected_after_an_older_build(host: Path, size: int) -> None:
    from harness_core.errors import HarnessError

    for i in range(1, 6):
        add(host, f"n-{i}", NEON, NEON + "-xhigh", [NEON + "-xhigh"], age_days=5)
    add(host, "c-1", OPUS5, OPUS5, [OPUS5], instance="claudeAgent", age_days=5)
    add(host, "c-2", OPUS6, OPUS6, [OPUS5, OPUS6], instance="claudeAgent", age_days=5)
    # T3 forgets these two later. What is stored is all there is to go by.
    add(host, "g-1", NEON, NEON + "-xhigh", [NEON + "-xhigh"], age_days=5)
    add(host, "g-2", FABLE, OPUS6, [FABLE, OPUS6], instance="claudeAgent", age_days=5)
    for i in range(1, 7):
        add(host, f"z-{i}", OPUS5, OPUS5, [OPUS5], instance="claudeAgent", age_days=2)
    drain()
    for i in range(1, 6):
        selection.handback(f"n-{i}", clean=i > 1, kind="review")
    selection.outcome("n-1", verdict="helpful", cause="model", rounds=1)
    with closing(sqlite3.connect(selection.db_path())) as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS run_facts(signal TEXT,link TEXT,stamp INTEGER,seq INTEGER,
          ok INTEGER,verdict TEXT,direct INTEGER,run_id TEXT,PRIMARY KEY(signal,link)) STRICT;
        INSERT INTO run_facts VALUES('verify','x',1,1,0,NULL,1,'c-1'),('verify','y',2,2,1,NULL,1,'c-1');
        """)
    marks = stored("kind", "clean", "handback_at", "verdict", "cause", "rounds")
    with closing(sqlite3.connect(host)) as db:
        db.execute("DELETE FROM orchestration_v2_projection_runs WHERE thread_id='g'")
        db.commit()

    # Twice: the older build may run on the same store again at any time.
    for _ in range(2):
        _as_the_older_build_left_it()
        with pytest.raises(HarnessError, match="selection_sync_pending"):
            selection.read_evidence("review")
        assert drain(size) <= (9 if size == 2 else 1)
        lines = stored("line")
        assert {lines[f"n-{i}"] for i in range(1, 6)} == {"gemini-neon"}
        assert lines["g-1"] == "gemini-neon"
        assert (lines["c-1"], lines["c-2"], lines["g-2"]) == ("claude-opus", None, None)
        assert stored("executed_model")["n-1"] == NEON
        assert stored("verify_clean")["c-1"] == 1
        assert set(stored("switched").values()) <= {0, 1, None}
        assert stored("switched")["n-1"] == 0
        # Nothing a person recorded is touched, and it is found under the right name.
        assert (
            stored("kind", "clean", "handback_at", "verdict", "cause", "rounds")
            == marks
        )
        assert [
            (r["instance"], r["line"], r["handbacks"], r["clean"])
            for r in selection.report()["lines"]
        ] == [("antigravity", "gemini-neon", 5, 4)]
        counts = selection.read_evidence("review")
        assert counts is not None
        neon = counts["antigravity", "gemini-neon"]
        assert (neon["runs"], neon["kind_runs"], neon["helpful"]) == (6, 5, 1)


@pytest.mark.parametrize("n", [1, 1000])
def test_correction_statement_count(
    host: Path, n: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    add(host, "n-1", NEON, NEON + "-xhigh", [NEON + "-xhigh"])
    with closing(sqlite3.connect(host)) as db:
        db.execute(
            """WITH RECURSIVE s(i) AS (SELECT 2 UNION ALL SELECT i+1 FROM s WHERE i<?)
            INSERT INTO orchestration_v2_projection_runs
            SELECT 'n-'||i,'n',i,status,requested_at,completed_at,payload_json
              FROM s,orchestration_v2_projection_runs WHERE i<=?""",
            (n, n),
        )
        db.commit()
    drain(1001)
    _as_the_older_build_left_it()
    connect = sqlite3.connect
    calls: list[str] = []

    def traced(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        db = connect(*args, **kwargs)
        db.set_trace_callback(lambda sql: calls.append(sql.split()[0]))
        return db

    monkeypatch.setattr(sqlite3, "connect", traced)
    assert not selection.sync(size=1001)["more"]
    monkeypatch.setattr(sqlite3, "connect", connect)
    assert set(stored("line").values()) == {"gemini-neon"}
    assert len(calls) == 77


@pytest.mark.parametrize(
    "models",
    [["not a name"], [NEON, 4], "text", 7, {"a": NEON}, json.dumps([NEON])],
)
def test_an_unreadable_list_of_models_credits_nobody(host: Path, models: Any) -> None:
    """The run stays, so that a person can still record what they saw of it."""
    add(host, "n-1", NEON, NEON, models)
    result = selection.sync()
    assert (result["runs"], result["rows_not_accepted"]) == (1, 0)
    assert stored("executed_model", "line") == {"n-1": (NEON, None)}
    selection.handback("n-1", clean=True, kind="review")
    assert selection.report()["uncredited"] == 1


_RUNS = "orchestration_v2_projection_runs"
_TURNS = "orchestration_v2_projection_provider_turns"
_ERROR = """INSERT INTO orchestration_v2_projection_turn_items
  VALUES('n','n-2',NULL,'error','failed','2026-01-06',1,'i','{');"""


@pytest.mark.parametrize(
    ("broken", "whole"),
    [
        (
            f"UPDATE {_TURNS} SET payload_json='{{' WHERE run_attempt_id='an-2'",
            f"UPDATE {_TURNS} SET payload_json='{{}}' WHERE run_attempt_id='an-2'",
        ),
        (
            f"UPDATE {_RUNS} SET payload_json=payload_json||'{{' WHERE run_id='n-2'",
            f"UPDATE {_RUNS} SET payload_json=rtrim(payload_json,'{{') WHERE run_id='n-2'",
        ),
        (
            f"UPDATE {_RUNS} SET status='failed' WHERE run_id='n-2';" + _ERROR,
            "UPDATE orchestration_v2_projection_turn_items SET payload_json='{}'",
        ),
        (
            f"""UPDATE {_RUNS} SET payload_json=json_set(payload_json,
              '$.modelSelection.options','[') WHERE run_id='n-2'""",
            f"""UPDATE {_RUNS} SET payload_json=json_set(payload_json,
              '$.modelSelection.options',json('[]')) WHERE run_id='n-2'""",
        ),
    ],
    ids=["turn", "run", "failure", "options"],
)
def test_one_broken_payload_leaves_out_its_own_run(
    host: Path, broken: str, whole: str
) -> None:
    for run in ("n-1", "n-2", "n-3", "m-1"):
        add(host, run, NEON, NEON, [NEON])
    with closing(sqlite3.connect(host)) as db:
        db.executescript(broken)
    result = selection.sync()
    assert (result["runs"], result["rows_not_accepted"]) == (3, 1)
    kept = {run: ("gemini-neon", "completed") for run in ("n-1", "n-3", "m-1")}
    assert stored("line", "status") == kept
    # What asks for a model at a moment reads the same rows. Only this run is unknown.
    when = NOW - timedelta(days=3) + timedelta(minutes=1)
    found = t3_runs.models_at([("m", when)])
    assert found["m", when.timestamp()] == ("antigravity", NEON, "executed")
    # It comes in as soon as it can be read.
    with closing(sqlite3.connect(host)) as db:
        db.executescript(whole)
    result = selection.sync()
    assert (result["runs"], result["rows_not_accepted"]) == (4, 0)


def test_a_broken_thread_leaves_out_its_runs_and_not_the_others(host: Path) -> None:
    """Whether a run belongs to another thread is not known then, and is never taken as no."""
    add(host, "n-1", NEON, NEON, [NEON])
    add(host, "m-1", NEON, NEON, [NEON])
    with closing(sqlite3.connect(host)) as db:
        db.executescript("""INSERT INTO orchestration_v2_projection_threads VALUES
          ('n','p','{'),('m','p','{"worktreePath":"/work"}')""")
    result = selection.sync()
    assert (result["runs"], result["rows_not_accepted"]) == (1, 1)
    assert list(stored("line")) == ["m-1"]
    assert t3_runs.folders(["n", "m"]) == {"m": "/work"}


@pytest.mark.parametrize("again", [False, True])
def test_a_broken_payload_changes_nothing_that_was_recorded(
    host: Path, again: bool
) -> None:
    """Also of a run that had ended and waits again: nothing but the note says that it did."""
    for run in ("n-1", "n-2"):
        add(host, run, NEON, NEON + "-high", [NEON + "-high"])
    drain()
    if again:
        _set(host, "n-1", "status='waiting',completed_at=NULL")
        assert selection.sync()["refused"]["count"] == 0
    else:
        selection.handback("n-1", clean=True, kind="writer")
    kept = stored("line", "status", "started_at", "clean", "switched")
    with closing(sqlite3.connect(host)) as db:
        db.execute(f"UPDATE {_TURNS} SET payload_json='{{' WHERE run_attempt_id='an-1'")
        db.commit()
    for _ in range(2):
        assert selection.sync()["rows_not_accepted"] == 1
        assert stored("line", "status", "started_at", "clean", "switched") == kept
    # It shows nothing now, so nothing is decided from what it was.
    refused = selection.report()["refused"]
    assert refused["count"] == 1
    assert refused["runs"][0]["differs"] == ["unreadable"]
    assert roster_runs.refusal(refused["runs"][0]) == "n-1 · cannot be read in T3"


def test_only_an_option_can_name_the_effort(host: Path) -> None:
    add(host, "n-1", NEON, NEON, [NEON])
    options = ["x", '{"id":"effort","value":"low"}', {"id": "effort", "value": "high"}]
    with closing(sqlite3.connect(host)) as db:
        db.execute(
            f"UPDATE {_RUNS} SET payload_json=json_set(payload_json,'$.modelSelection.options',json(?))",
            (json.dumps(options),),
        )
        db.commit()
    assert selection.sync()["rows_not_accepted"] == 0
    assert stored("effort") == {"n-1": "high"}


@pytest.mark.parametrize("marks", [True, False])
def test_an_older_build_leaves_a_trace(host: Path, marks: bool) -> None:
    """Also one from before the marks, and also between two pages of a recheck."""
    from harness_core.errors import HarnessError

    for i in range(1, 9):
        add(host, f"n-{i}", NEON, NEON + "-xhigh", [NEON + "-xhigh"], age_days=5)
    drain()
    good = stored("line")

    def older(refresh: int) -> None:
        _as_the_older_build_left_it()
        if not marks:
            with closing(sqlite3.connect(selection.db_path())) as db:
                db.execute(
                    "UPDATE state SET stop_rules=?,refresh=?,synced=synced+1",
                    (before, refresh),
                )
                db.commit()

    def mark() -> str:
        with closing(sqlite3.connect(selection.db_path())) as db:
            return db.execute("SELECT stop_rules FROM state").fetchone()[0]

    before = mark()
    older(0)
    with pytest.raises(HarnessError, match="selection_sync_pending"):
        selection.read_evidence("review")
    assert selection.sync(size=2)["more"]
    before = mark()
    # It moves the shared position too. What it skipped is not to be believed.
    older(6)
    drain(2)
    assert stored("line") == good
    assert selection.read_evidence("review") is not None


def lists(host: Path, **instances: list[str] | None) -> None:
    """T3's own model lists. None is a list that cannot be read."""
    home = host.parent.parent
    (home / "caches").mkdir(exist_ok=True)
    (home / "userdata/settings.json").write_text(
        json.dumps({"providerInstances": {k: {"driver": k} for k in instances}})
    )
    for name, slugs in instances.items():
        (home / f"caches/{name}.json").write_text(
            "{"
            if slugs is None
            else json.dumps(
                {
                    "instanceId": name,
                    "driver": name,
                    "enabled": True,
                    "installed": True,
                    "status": "ready",
                    "checkedAt": NOW.isoformat(),
                    "models": [{"slug": s} for s in slugs],
                }
            )
        )


def test_a_run_filed_where_no_advice_looks_is_a_failure(
    host: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_cli import onboarding

    add(host, "n-1", NEON, NEON + "-xhigh", [NEON + "-xhigh"])
    # A withdrawn line is still filed under the name it was asked for by.
    add(host, "w-1", "gemini-3-argon", "gemini-3-argon", ["gemini-3-argon"])
    add(host, "c-1", FABLE, OPUS5, [OPUS5], instance="claudeAgent")
    lists(host, antigravity=[NEON], claudeAgent=[OPUS5, FABLE])
    drain()
    assert selection.unread_names(catalog.Catalog(now=NOW)) == {
        "lines": [],
        "unchecked": 0,
    }
    assert onboarding.run_names_check().state == "ok"
    assert harness_cli.main(["roster", "report"]) == 0
    assert "No advice reads" not in capsys.readouterr().out

    # What happened to Neon: a new ending that nobody has taught the harness.
    add(host, "n-2", NEON, NEON + "-turbo", [NEON + "-turbo"])
    drain()
    selection.handback("n-2", clean=True, kind="review")
    found = selection.unread_names(catalog.Catalog(now=NOW))
    assert found["lines"] == [
        {
            "instance": "antigravity",
            "line": "gemini-neon-turbo",
            "asked": "gemini-neon",
            "runs": 1,
            "handbacks": 1,
        }
    ]
    check = onboarding.run_names_check()
    assert check.state == "you" and not check.note
    assert "antigravity/gemini-neon-turbo" in check.message
    assert harness_cli.main(["roster", "report"]) == 0
    out = capsys.readouterr().out
    assert "antigravity/gemini-neon-turbo" in out and "asked for gemini-neon" in out

    # Without T3's list nothing can be said, and that is not "ok".
    lists(host, antigravity=None, claudeAgent=[OPUS5, FABLE])
    assert selection.unread_names(catalog.Catalog(now=NOW)) == {
        "lines": [],
        "unchecked": 1,
    }
    assert onboarding.run_names_check().state == "unknown"


def test_the_names_check_without_a_store(host: Path) -> None:
    from harness_cli import onboarding

    lists(host, antigravity=[NEON])
    assert onboarding.run_names_check().state == "unknown"
    assert t3_runs.status() == "ok"


def _queue(host: Path, run: str, place: int) -> None:
    with closing(sqlite3.connect(host)) as db:
        db.execute(
            """INSERT INTO orchestration_v2_projection_runs
            SELECT ?,thread_id,?,'queued',requested_at,NULL,
              json_set(payload_json,'$.startedAt',NULL,'$.activeAttemptId',NULL)
            FROM orchestration_v2_projection_runs LIMIT 1""",
            (run, place),
        )
        db.commit()


_START = """UPDATE orchestration_v2_projection_runs SET status='completed',
  (completed_at,payload_json)=(SELECT completed_at,payload_json
    FROM orchestration_v2_projection_runs WHERE run_id='n-3') WHERE run_id='n-2';"""


@pytest.mark.parametrize("size", [1, 1000])
@pytest.mark.parametrize(
    ("change", "after"),
    [
        # It starts after two others. The runs before both places follow.
        (
            "UPDATE orchestration_v2_projection_runs SET ordinal=7 WHERE run_id='n-2';"
            + _START,
            {"n-1": (1, 0), "n-3": (3, 1), "n-4": (4, 1), "n-2": (7, None)},
        ),
        # Cancelled while it waited, and moved to the end.
        (
            """UPDATE orchestration_v2_projection_runs SET ordinal=7,status='cancelled',
              completed_at=requested_at WHERE run_id='n-2'""",
            {"n-1": (1, 0), "n-3": (3, 1), "n-4": (4, None), "n-2": (7, None)},
        ),
        # Another run that nobody recorded yet now holds its place.
        (
            """UPDATE orchestration_v2_projection_runs SET ordinal=7 WHERE run_id='n-2';
            INSERT INTO orchestration_v2_projection_runs SELECT 'n-9',thread_id,2,status,
              requested_at,completed_at,payload_json FROM orchestration_v2_projection_runs
              WHERE run_id='n-4'""",
            {
                "n-1": (1, 1),
                "n-9": (2, 1),
                "n-3": (3, 1),
                "n-4": (4, None),
                "n-2": (7, None),
            },
        ),
    ],
)
def test_a_waiting_run_may_change_its_place(
    host: Path, change: str, after: dict[str, Any], size: int
) -> None:
    """T3 settles the place of a waiting message when it starts."""
    add(host, "n-1", NEON, NEON + "-high", [NEON + "-high"])
    _queue(host, "n-2", 2)
    add(host, "n-3", NEON, NEON + "-high", [NEON + "-high"])
    add(host, "n-4", CARBON, CARBON + "-high", [CARBON + "-high"])
    drain()
    before = {"n-1": (1, None), "n-2": (2, None), "n-3": (3, 1), "n-4": (4, None)}
    assert stored("ordinal", "switched") == before
    with closing(sqlite3.connect(host)) as db:
        db.executescript(change)
    drain(size)
    assert stored("ordinal", "switched") == after
    assert selection.report()["refused"] == {"count": 0, "runs": []}
    # Nothing is ever found by its place. The waiting run has no other run's facts.
    assert stored("executed_model")["n-2"] == (NEON if _START in change else None)
    drain(size)
    assert stored("ordinal", "switched") == after


def test_two_waiting_runs_may_change_places(host: Path) -> None:
    add(host, "n-1", NEON, NEON + "-high", [NEON + "-high"])
    _queue(host, "n-2", 2)
    _queue(host, "n-3", 3)
    drain()
    with closing(sqlite3.connect(host)) as db:
        db.executescript("""
        UPDATE orchestration_v2_projection_runs SET ordinal=9 WHERE run_id='n-2';
        UPDATE orchestration_v2_projection_runs SET ordinal=2 WHERE run_id='n-3';
        UPDATE orchestration_v2_projection_runs SET ordinal=3 WHERE run_id='n-2';
        """)
    drain()
    assert stored("ordinal") == {"n-1": 1, "n-2": 3, "n-3": 2}


@pytest.mark.parametrize(
    ("run", "change", "stored_at", "found_at"),
    [
        ("n-1", "ordinal=9", ("n", 1), ("n", 9)),
        ("n-1", "thread_id='other'", ("n", 1), ("other", 1)),
        ("n-2", "thread_id='other'", ("n", 2), ("other", 2)),
        ("n-1", "ordinal=9,requested_at=NULL", ("n", 1), ("n", 9)),
        ("n-2", "thread_id='other',requested_at=NULL", ("n", 2), ("other", 2)),
        ("n-1", "thread_id='not an id'", ("n", 1), (None, 1)),
    ],
)
def test_one_swapped_run_is_refused_alone_and_named(
    host: Path,
    capsys: pytest.CaptureFixture[str],
    run: str,
    change: str,
    stored_at: tuple[str, int],
    found_at: tuple[str | None, int],
) -> None:
    from harness_cli import onboarding

    add(host, "n-1", NEON, NEON + "-high", [NEON + "-high"])
    _queue(host, "n-2", 2)
    drain()
    kept = stored("thread_id", "ordinal", "status", "line")
    with closing(sqlite3.connect(host)) as db:
        db.execute(
            f"UPDATE orchestration_v2_projection_runs SET {change} WHERE run_id=?",
            (run,),
        )
        db.commit()
    add(host, "m-1", OPUS5, OPUS5, [OPUS5], instance="claudeAgent")
    lists(host, antigravity=[NEON], claudeAgent=[OPUS5])
    result = selection.sync()
    expected = {
        "run_id": run,
        "stored": dict(zip(("thread_id", "ordinal"), stored_at, strict=True)),
        "found": dict(zip(("thread_id", "ordinal"), found_at, strict=True)),
        "differs": ["thread" if stored_at[0] != found_at[0] else "place"],
    }
    assert result["refused"] == {"count": 1, "runs": [expected]}
    # The recorded facts stay as they were, and the rest of the page is stored.
    after = stored("thread_id", "ordinal", "status", "line")
    assert after.pop("m-1") == ("m", 1, "completed", "claude-opus")
    assert after == kept
    assert selection.report()["refused"] == result["refused"]
    assert harness_cli.main(["roster", "report"]) == 0
    text = capsys.readouterr().out
    field = "thread" if stored_at[0] != found_at[0] else "place"
    old, new = (
        (stored_at[0], found_at[0] or "unreadable")
        if field == "thread"
        else (stored_at[1], found_at[1])
    )
    assert f"Refused run {run} · {field} {old} recorded, {new} in T3" in text
    check = onboarding.run_sync_check()
    assert check.state == "you" and run in check.message and not check.note

    # It is no longer refused once T3 gives it back as it was.
    with closing(sqlite3.connect(host)) as db:
        db.execute(
            """UPDATE orchestration_v2_projection_runs SET thread_id='n',ordinal=?,
              requested_at=(SELECT requested_at FROM orchestration_v2_projection_runs WHERE run_id='m-1')
              WHERE run_id=?""",
            (stored_at[1], run),
        )
        db.commit()
    assert selection.sync()["refused"] == {"count": 0, "runs": []}
    assert onboarding.run_sync_check().state == "ok"


def test_a_refusal_ends_also_for_an_old_run(host: Path) -> None:
    """Outside the pages that are read anyway, a refused run is still looked at."""
    for i in range(1, 6):
        add(host, f"n-{i}", NEON, NEON, [NEON])
    drain()

    def place(ordinal: int) -> dict[str, Any]:
        with closing(sqlite3.connect(host)) as db:
            db.execute(
                "UPDATE orchestration_v2_projection_runs SET ordinal=? WHERE run_id='n-1'",
                (ordinal,),
            )
            db.commit()
        for _ in range(9):
            if not selection.sync(size=1)["more"]:
                return selection.report()["refused"]
        pytest.fail("sync did not drain")

    # The page of one never reaches back to the first run.
    assert place(9)["count"] == 0
    assert selection.sync(size=1000)["refused"]["count"] == 1
    assert place(9)["count"] == 1
    assert place(1)["count"] == 0


def _set(host: Path, run: str, change: str) -> None:
    with closing(sqlite3.connect(host)) as db:
        db.execute(
            f"UPDATE orchestration_v2_projection_runs SET {change} WHERE run_id=?",
            (run,),
        )
        db.commit()


def _put(key: str, value: str) -> str:
    return f"payload_json=json_set(payload_json,'$.{key}',{value})"


@pytest.mark.parametrize(
    ("change", "differs", "said"),
    [
        (_put("startedAt", "NULL"), ["start"], "another start in T3"),
        (_put("startedAt", "requested_at||''"), None, ""),
        (
            _put("startedAt", "'2026-01-07T00:00:00+00:00'"),
            ["start"],
            "another start in T3",
        ),
        # Another message that got the same ID and the same place.
        (
            "requested_at='2026-01-07T00:00:00+00:00',"
            + _put("modelSelection.model", f"'{CARBON}'"),
            ["request time", "model"],
            "another request time in T3, another model in T3",
        ),
        (
            _put("modelSelection.instanceId", "'claudeAgent'"),
            ["model"],
            "another model in T3",
        ),
        (
            "ordinal=9,completed_at=NULL,status='queued'," + _put("startedAt", "NULL"),
            ["place", "start"],
            "place 1 recorded, 9 in T3, another start in T3",
        ),
    ],
)
def test_a_run_that_ended_keeps_what_was_recorded_once(
    host: Path,
    capsys: pytest.CaptureFixture[str],
    change: str,
    differs: list[str] | None,
    said: str,
) -> None:
    add(host, "n-1", NEON, NEON + "-high", [NEON + "-high"])
    drain()
    selection.handback("n-1", clean=True, kind="writer")
    facts = (
        *("ordinal", "requested_at", "started_at", "status"),
        *("instance", "configured_model", "clean"),
    )
    kept = stored(*facts)
    with closing(sqlite3.connect(host)) as db:
        before = db.execute("SELECT * FROM orchestration_v2_projection_runs").fetchone()
    _set(host, "n-1", change)
    # The second time the row is compared with what was recorded, not with itself.
    for _ in range(2):
        refused = selection.sync()["refused"]
        expected = [differs] if differs else []
        assert [run["differs"] for run in refused["runs"]] == expected
        assert stored(*facts) == kept
    if differs is None:
        return
    assert harness_cli.main(["roster", "report"]) == 0
    assert f"Refused run n-1 · {said}\n" in capsys.readouterr().out
    # It is no longer refused once T3 gives it back as it was.
    with closing(sqlite3.connect(host)) as db:
        db.execute("DELETE FROM orchestration_v2_projection_runs")
        db.execute(
            "INSERT INTO orchestration_v2_projection_runs VALUES(?,?,?,?,?,?,?)", before
        )
        db.commit()
    assert selection.sync()["refused"]["count"] == 0 and stored(*facts) == kept


def test_a_lost_start_does_not_open_the_place_and_the_model(host: Path) -> None:
    add(host, "n-1", NEON, NEON + "-high", [NEON + "-high"])
    drain()
    selection.handback("n-1", clean=True, kind="writer")
    facts = ("ordinal", "started_at", "configured_model", "clean")
    kept = stored(*facts)
    _set(host, "n-1", _put("startedAt", "NULL"))
    selection.sync()
    _set(host, "n-1", "ordinal=9," + _put("modelSelection.model", f"'{CARBON}'"))
    (run,) = selection.sync()["refused"]["runs"]
    assert run["differs"] == ["place", "start", "model"] and stored(*facts) == kept


@pytest.mark.parametrize("between", [False, True])
def test_a_restart_puts_a_run_back_into_the_queue(host: Path, between: bool) -> None:
    """T3 does that with a message which never reached the provider. It has no start then, may be changed while it
    waits, and starts at another place."""
    add(host, "n-1", NEON, NEON, [NEON])
    _set(host, "n-1", "status='running',completed_at=NULL")
    add(host, "n-2", NEON, NEON, [NEON])
    drain()
    assert stored("status", "completed_at")["n-1"] == ("running", None)
    if between:
        _set(host, "n-1", "status='queued'," + _put("startedAt", "NULL"))
        assert selection.sync()["refused"]["count"] == 0
        assert stored("status", "started_at")["n-1"] == ("queued", None)
    _set(
        host,
        "n-1",
        "ordinal=3,status='completed',completed_at='2026-01-08T00:00:00+00:00',"
        "payload_json=json_set(payload_json,'$.startedAt','2026-01-07T23:00:00+00:00',"
        f"'$.modelSelection.model','{CARBON}')",
    )
    assert selection.sync()["refused"]["count"] == 0
    assert stored("ordinal", "status", "configured_model")["n-1"] == (
        3,
        "completed",
        CARBON,
    )


def _mark(kind: str) -> None:
    if kind == "handback":
        selection.handback("n-1", clean=True)
    elif kind == "choice":
        selection.choice("n-1", kind="writer", recommended="antigravity/gemini-neon")
    elif kind == "outcome":
        selection.outcome("n-1", verdict="letdown", cause="model")


@pytest.mark.parametrize("mark", ["", "handback", "choice", "outcome"])
def test_a_run_that_waits_again_after_its_end_is_the_same_run(
    host: Path, mark: str
) -> None:
    add(host, "n-1", NEON, NEON, [NEON])
    drain()
    _mark(mark)
    fields = ("completed_at", "status", "started_at", "clean", "verdict", "kind")
    kept = stored(*fields)
    _set(host, "n-1", "status='waiting',completed_at=NULL")
    assert selection.sync()["refused"]["count"] == 0
    assert stored("status", "completed_at")["n-1"] == ("waiting", None)
    _set(host, "n-1", "status='completed',completed_at='2026-01-06T00:05:00+00:00'")
    assert selection.sync()["refused"]["count"] == 0
    assert stored(*fields) == kept


@pytest.mark.parametrize(
    ("mark", "noted"),
    [
        ("", True),
        *((mark, False) for mark in ("handback", "choice", "outcome")),
    ],
)
@pytest.mark.parametrize("change", ["all", "place", "start", "model", "no_start"])
def test_a_run_that_ended_stays_fixed_while_it_waits_again(
    host: Path, mark: str, noted: bool, change: str
) -> None:
    """The end is gone from its row then. It is noted, for evidence that is read only later. An older build notes
    nothing. What was recorded about the run shows it then."""
    add(host, "n-1", NEON, NEON, [NEON])
    drain()
    _mark(mark)
    _set(host, "n-1", "status='waiting',completed_at=NULL")
    assert selection.sync()["refused"]["count"] == 0
    if not noted:
        with closing(sqlite3.connect(selection.db_path())) as db:
            db.execute("DROP TABLE ended")
            db.commit()
    fields = ("ordinal", "started_at", "configured_model", "executed_model", "clean")
    kept = stored(*fields, "verdict", "recommended")
    other = {
        "place": "ordinal=7",
        "start": _put("startedAt", "'2026-01-06T00:03:00+00:00'"),
        "model": _put("modelSelection.model", f"'{CARBON}'"),
        "no_start": _put("startedAt", "NULL"),
    }
    for name in ("place", "start", "model") if change == "all" else (change,):
        _set(host, "n-1", other[name])
    with closing(sqlite3.connect(host)) as db:
        turn = {"model": CARBON, "turnTokenUsage": {"models": [CARBON]}}
        db.execute(
            "UPDATE orchestration_v2_projection_provider_turns SET payload_json=?",
            (json.dumps(turn),),
        )
        db.commit()
    _set(host, "n-1", "status='completed',completed_at='2026-01-06T00:09:00+00:00'")
    assert selection.sync()["refused"]["count"] == 1
    assert stored(*fields, "verdict", "recommended") == kept


def test_the_first_sync_after_an_upgrade_keeps_an_end_it_has_just_read(
    host: Path,
) -> None:
    """That sync also reads the stored rows again. The one of a run that has moved since is older than what T3 says."""
    add(host, "n-1", NEON, NEON, [NEON])
    add(host, "n-3", NEON, NEON, [NEON])
    end = "status='completed',completed_at='2026-01-06T00:05:00+00:00'"
    _set(host, "n-1", "status='running',completed_at=NULL")
    drain()
    _as_the_older_build_left_it()
    # The second one is refused, so what is stored of it is still read again.
    _set(host, "n-1", "ordinal=2," + end)
    _set(host, "n-3", "ordinal=9")
    (refused,) = selection.sync()["refused"]["runs"]
    assert refused["run_id"] == "n-3"
    now = stored("ordinal", "status", "line")
    assert now["n-1"] == (2, "completed", "gemini-neon")
    assert now["n-3"] == (3, "completed", "gemini-neon")
    # A review that is read only later still finds the run it was about.
    _set(host, "n-1", "status='waiting',completed_at=NULL")
    assert selection.sync()["refused"]["count"] == 1
    _set(host, "n-1", _put("modelSelection.model", f"'{CARBON}'") + "," + end)
    assert selection.sync()["refused"]["count"] == 2
    assert stored("configured_model")["n-1"] == NEON


_BROKEN = f"UPDATE {_TURNS} SET payload_json='{{' WHERE run_attempt_id='an-1'"


@pytest.mark.parametrize(
    ("change", "differs"),
    [
        # T3's own row counts. It says more than the stored one: this run is at work again.
        (
            "UPDATE {runs} SET status='waiting',completed_at=NULL WHERE run_id='n-1'",
            None,
        ),
        # It does not count, or there is none. Then the stored one is read again.
        ("UPDATE {runs} SET ordinal=9 WHERE run_id='n-1'", ["place"]),
        (
            f"UPDATE {{runs}} SET {_put('startedAt', "'2026-01-07T00:00:00Z'")} WHERE run_id='n-1'",
            ["start"],
        ),
        (
            f"UPDATE {{runs}} SET {_put('modelSelection.model', "'x-1'")} WHERE run_id='n-1'",
            ["model"],
        ),
        (_BROKEN, ["unreadable"]),
        ("DELETE FROM {runs} WHERE run_id='n-1'", None),
    ],
    ids=["again", "place", "start", "model", "unreadable", "gone"],
)
def test_after_an_upgrade_a_stored_run_is_read_again_unless_t3_has_one_that_counts(
    host: Path, change: str, differs: list[str] | None
) -> None:
    add(host, "n-1", NEON, NEON + "-xhigh", [NEON + "-xhigh"])
    add(host, "m-1", OPUS5, OPUS5, [OPUS5], instance="claudeAgent")
    drain()
    _as_the_older_build_left_it()
    assert stored("line")["n-1"] == "gemini-neon-xhigh"
    with closing(sqlite3.connect(host)) as db:
        db.execute(change.replace("{runs}", _RUNS))
        db.commit()
    for _ in range(2):
        refused = selection.sync()["refused"]
        assert [run["differs"] for run in refused["runs"]] == (
            [differs] if differs else []
        )
        again = "status='waiting'" in change
        assert stored("line", "status")["n-1"] == (
            "gemini-neon",
            "waiting" if again else "completed",
        )


def test_a_mark_on_a_run_that_never_began_does_not_stop_its_start(host: Path) -> None:
    """Cancelled while it waited, marked, and then put into the queue once more."""
    add(host, "n-1", NEON, NEON, [NEON])
    begun = _put("startedAt", "NULL")
    _set(host, "n-1", "status='cancelled',completed_at=requested_at," + begun)
    drain()
    selection.handback("n-1", clean=False, kind="writer")
    _set(host, "n-1", "status='queued',completed_at=NULL")
    assert selection.sync()["refused"]["count"] == 0
    _set(host, "n-1", "status='running'," + _put("startedAt", "requested_at"))
    assert selection.sync()["refused"]["count"] == 0
    status, started = stored("status", "started_at")["n-1"]
    assert status == "running" and started is not None
    # Nor what T3 may do with it before its first end.
    end = "status='completed',completed_at='2026-01-06T00:09:00+00:00',"
    _set(host, "n-1", end + _put("modelSelection.model", f"'{CARBON}'"))
    assert selection.sync()["refused"]["count"] == 0
    assert stored("status", "configured_model")["n-1"] == ("completed", CARBON)


def test_a_check_or_review_during_a_run_does_not_fix_it(host: Path) -> None:
    """T3 can begin a running run anew on another model. What was recorded meanwhile says nothing about an end."""
    add(host, "n-1", NEON, NEON, [NEON])
    _set(host, "n-1", "status='running',completed_at=NULL")
    drain()
    with closing(sqlite3.connect(selection.db_path())) as db:
        db.executescript(
            """CREATE TABLE run_facts(signal TEXT,link TEXT,stamp INTEGER,seq INTEGER,ok INTEGER,
                 verdict TEXT,direct INTEGER,run_id TEXT,PRIMARY KEY(signal,link)) STRICT;
               CREATE INDEX evidence_run ON run_facts(run_id,signal,stamp,direct DESC,seq);
               INSERT INTO run_facts VALUES('verify','v-1',1,1,1,NULL,1,'n-1');
               INSERT INTO run_facts VALUES('review','r-1',1,2,0,'pass',1,'n-1');
               UPDATE runs SET verify_clean=1;"""
        )
    _set(host, "n-1", _put("startedAt", "'2026-01-06T00:03:00+00:00'"))
    _set(host, "n-1", _put("modelSelection.model", f"'{CARBON}'"))
    assert selection.sync()["refused"]["count"] == 0
    _set(host, "n-1", "status='completed',completed_at='2026-01-06T00:09:00+00:00'")
    assert selection.sync()["refused"]["count"] == 0
    assert selection.handback("n", clean=True) == "n-1"
    assert stored("status", "configured_model")["n-1"] == ("completed", CARBON)


def test_a_mark_binds_to_a_run_that_waited_but_not_to_a_swapped_one(
    host: Path,
) -> None:
    from harness_core.errors import HarnessError

    add(host, "n-3", NEON, NEON + "-high", [NEON + "-high"])
    _queue(host, "n-2", 4)
    drain()
    with closing(sqlite3.connect(host)) as db:
        db.executescript(
            "UPDATE orchestration_v2_projection_runs SET ordinal=7 WHERE run_id='n-2';"
            + _START
        )
    # Without a sync in between. The thread's latest finished run is the moved one.
    assert selection.handback("n", clean=True, kind="review") == "n-2"
    assert stored("ordinal", "clean", "line")["n-2"] == (7, 1, "gemini-neon")

    with closing(sqlite3.connect(selection.db_path())) as db:
        db.execute(
            """UPDATE runs SET status='running',stop_class=NULL,completed_at=NULL,ordinal=5,
              requested_at=requested_at-1 WHERE run_id='n-2'"""
        )
        db.commit()
    with pytest.raises(HarnessError, match="selection_identity_changed"):
        selection.handback("n", clean=False)
    assert stored("ordinal", "clean")["n-2"] == (5, 1)


def test_a_failed_sync_is_told_wherever_the_record_is_used(
    host: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_cli import onboarding
    from harness_core.errors import HarnessError

    add(host, "n-1", NEON, NEON + "-high", [NEON + "-high"])
    lists(host, antigravity=[NEON])
    assert selection.last_sync() is None
    drain()
    assert selection.last_sync() == {"age_seconds": 0, "error": None}
    advise = ["roster", "advise", "--kind", "review"]
    harness_cli.main(advise)
    assert "last good sync 0s ago" in capsys.readouterr().out

    hour = 3600
    later = NOW.timestamp() + 22 * hour
    monkeypatch.setattr(selection, "now_seconds", lambda: later)
    host.rename(host.with_name("elsewhere"))
    with pytest.raises(HarnessError, match="t3_run_source_missing"):
        selection.sync()
    state = {"age_seconds": 22 * hour, "error": "t3_run_source_missing"}
    assert selection.last_sync() == state
    assert selection.report()["sync_error"] == "t3_run_source_missing"
    for command in (["roster", "report"], advise):
        harness_cli.main(command)
        out = capsys.readouterr().out
        assert "last good sync 22h 0m ago" in out
        assert "The last sync failed (t3_run_source_missing)" in out
    harness_cli.main([*advise, "--json"])
    assert json.loads(capsys.readouterr().out)["last_sync"] == state
    check = onboarding.run_sync_check()
    assert check.state == "you" and "t3_run_source_missing" in check.message

    # A good sync ends it. Old age alone is told too.
    host.with_name("elsewhere").rename(host)
    monkeypatch.setattr(selection, "now_seconds", lambda: later + 1)
    drain()
    assert selection.last_sync() == {"age_seconds": 0, "error": None}
    assert onboarding.run_sync_check().state == "ok"
    monkeypatch.setattr(selection, "now_seconds", lambda: later + 60 * hour)
    harness_cli.main(advise)
    assert "Local evidence is 59h 59m old" in capsys.readouterr().out


# --- T3 deletes old steps ---------------------------------------------------------------


def _fails(host: Path, run: str, *did: str, age_days: float = 0.5) -> None:
    """A run that T3 holds a failure of and names no model for, with these steps."""
    add(host, run, OPUS5, None, instance="claudeAgent", age_days=age_days)
    _set(host, run, "status='failed'")
    _steps(host, run, "error", *did)


def _steps(host: Path, run: str, *kinds: str) -> None:
    with closing(sqlite3.connect(host)) as db:
        db.executemany(
            """INSERT INTO orchestration_v2_projection_turn_items
              (thread_id,run_id,type,status,updated_at,ordinal,turn_item_id,payload_json)
              VALUES(?,?,?,?,'1',1,?,'{"failure":{"class":"unknown"}}')""",
            [
                (run[0], run, kind, "failed" if kind == "error" else "completed", kind)
                for kind in kinds
            ],
        )
        db.commit()


def _clean_up(host: Path) -> None:
    """What T3 does by itself after some days. Failures stay, and so do runs and names."""
    with closing(sqlite3.connect(host)) as db:
        db.execute(
            "DELETE FROM orchestration_v2_projection_turn_items WHERE type<>'error'"
        )
        db.commit()


@pytest.mark.parametrize("why", ["within a day", "new rules", "older build"])
def test_a_run_that_did_something_is_never_read_as_one_that_nobody_answered(
    host: Path, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """Its steps are deleted between two readings, and they were all that showed it."""
    age = 0.5 if why == "within a day" else 1.5
    _fails(host, "w-1", "command_execution", "reasoning", age_days=age)
    _fails(host, "x-1", age_days=age)
    drain()
    assert stored("answered") == {"w-1": None, "x-1": "[]"}
    _clean_up(host)
    if why == "new rules":
        monkeypatch.setattr(t3_runs, "_READING", 99)
    elif why == "older build":
        # The last one that never looked whether a run did anything.
        with closing(sqlite3.connect(selection.db_path())) as db:
            for index, *_ in selection.INDEXES:
                db.execute(f"DROP INDEX {index}")
            for name in selection._ADDED:  # pyright: ignore[reportPrivateUsage]
                db.execute(f"ALTER TABLE runs DROP COLUMN {name}")
            db.execute("UPDATE state SET stop_rules='older'")
            db.commit()
    for _ in range(2):
        drain()
        # Of what nobody looked at while the steps were there nobody can tell.
        nobody = (None, None) if why == "older build" else ("[]", OPUS5)
        assert stored("answered", "version") == {"w-1": (None, None), "x-1": nobody}


def test_who_comes_after_two_days_cannot_find_that_nobody_answered(
    host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T3 may have deleted the steps by then, and nobody has looked before."""
    _fails(host, "a-1", age_days=1.9)
    _fails(host, "b-1", age_days=2.1)
    # Who answered is no step, so it can be read at any time.
    add(host, "n-1", OPUS5, OPUS5, [OPUS5], instance="claudeAgent", age_days=5)
    # This one was at work when it was read. Then the machine is off for three days.
    _fails(host, "w-1")
    _set(host, "w-1", "status='running',completed_at=NULL")
    drain()
    nobody_knows = (None, None)
    expected = {
        "a-1": ("[]", OPUS5),
        "b-1": nobody_knows,
        "n-1": (f'["{OPUS5}"]', OPUS5),
        "w-1": nobody_knows,
    }
    assert stored("answered", "version") == expected
    _set(host, "w-1", f"status='failed',completed_at='{NOW.isoformat()}'")
    later = NOW.timestamp() + 3 * 86400
    monkeypatch.setattr(selection, "now_seconds", lambda: later)
    monkeypatch.setattr(t3_runs, "_READING", 99)
    drain()
    # What was found in time stays, however old it gets.
    assert stored("answered", "version") == expected


def test_what_a_later_reading_may_still_find_out(host: Path) -> None:
    # This one was at work when it was read, and then it failed without an answer.
    _fails(host, "a-1")
    _set(host, "a-1", "status='running',completed_at=NULL")
    # Of this one T3 shows a step only later.
    _fails(host, "b-1")
    drain()
    assert stored("answered") == {"a-1": None, "b-1": "[]"}
    _set(host, "a-1", f"status='failed',completed_at='{NOW.isoformat()}'")
    _steps(host, "b-1", "assistant_message")
    drain()
    assert stored("answered") == {"a-1": "[]", "b-1": None}


@pytest.mark.parametrize("attempt", ["the same", "another"])
def test_who_answered_stays_when_t3_shows_nothing_any_more(
    host: Path, attempt: str
) -> None:
    add(host, "n-1", OPUS5, OPUS5, [OPUS5], instance="claudeAgent", age_days=0.5)
    _set(host, "n-1", "status='failed'")
    _steps(host, "n-1", "error", "command_execution")
    drain()
    fields = "executed_model", "line", "answered", "version"
    before = stored(*fields)
    assert before == {"n-1": (OPUS5, "claude-opus", f'["{OPUS5}"]', OPUS5)}
    _clean_up(host)
    if attempt == "another":
        # Who answered the one before says nothing about this one, and its steps are gone.
        _set(host, "n-1", _put("activeAttemptId", "'later'"))
    else:
        with closing(sqlite3.connect(host)) as db:
            turns = "orchestration_v2_projection_provider_turns"
            db.execute(f"UPDATE {turns} SET payload_json='{{}}'")
            db.commit()
    drain()
    nobody_knows = {"n-1": (None, None, None, None)}
    assert stored(*fields) == (before if attempt == "the same" else nobody_knows)


@pytest.mark.parametrize("late", [False, True])
def test_a_later_attempt_that_nobody_answered_is_read_for_itself(
    host: Path, monkeypatch: pytest.MonkeyPatch, late: bool
) -> None:
    """The first attempt got no answer, and that was read in time. T3 tries the run again."""
    _fails(host, "a-1")
    drain()
    assert stored("answered", "attempt") == {"a-1": ("[]", "aa-1")}
    again = NOW + timedelta(hours=1)
    _set(host, "a-1", f"completed_at='{again.isoformat()}'")
    _set(host, "a-1", _put("activeAttemptId", "'later'"))
    # Three days later its steps may be gone. An hour later they are all there.
    now = again + (timedelta(days=3) if late else timedelta(hours=1))
    monkeypatch.setattr(selection, "now_seconds", now.timestamp)
    monkeypatch.setattr(t3_runs, "_READING", 99)
    drain()
    found = (None, "later") if late else ("[]", "later")
    assert stored("answered", "attempt") == {"a-1": found}
