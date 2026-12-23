"""The first hand-in of a unit is recorded by itself, a refused one too, and says something about one run only."""

import json
import os
import sqlite3
import stat
from collections.abc import Generator
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import (
    paths,
    radar,
    receipts,
    selection,
    selection_facts,
    telemetry,
    work,
)

from .test_run_attribution import DDL, FABLE, NOW, OPUS5, add, drain
from .test_selection_facts import _runs  # pyright: ignore[reportPrivateUsage]
from .test_selection_facts import stores as stores
from .test_work_item_owners import (
    SOMEONE_ELSE,
    Env,
    _everything,  # pyright: ignore[reportPrivateUsage]
    _item,  # pyright: ignore[reportPrivateUsage]
    _producers,  # pyright: ignore[reportPrivateUsage]
    _start,  # pyright: ignore[reportPrivateUsage]
)
from .test_work_item_owners import env as env

type Row = dict[str, Any]
PEER = radar.Actor("peer-thread", "codex", True)
TESTED: Row = {
    "ok": True,
    "receipt": {"receipt_id": "r", "tree_sha": "tree", "run_tests": True},
    "steps": [{"name": "unit-tests", "ok": True, "status": "passed"}],
}
FAILED = {"name": "unit-tests", "ok": False, "status": "failed"}


OUTCOMES: list[tuple[Row, str, list[str]]] = [
    (TESTED, "accepted", []),
    # Without a test nobody knows, also when everything else is fine.
    ({"ok": True, "receipt": None, "steps": []}, "unknown", ["no_tests"]),
    (
        TESTED | {"receipt": {"run_tests": False}},
        "unknown",
        ["no_tests"],
    ),
    # The code has a fault of its own.
    ({"ok": False, "steps": [FAILED]}, "returned", ["check:unit-tests"]),
    ({"ok": False, "leak_hits": [{}]}, "returned", ["leak"]),
    (
        {"ok": False, "lint_findings": [{}], "sensor_findings": [{}, {}]},
        "returned",
        ["lint", "sensor"],
    ),
    # It waits for somebody else, or could not be looked at.
    ({"ok": False, "collisions": [{}]}, "unknown", ["held_path"]),
    ({"ok": False, "missing": ["a"]}, "unknown", ["missing_file"]),
    ({"ok": False, "comparison_errors": ["x"]}, "unknown", ["unread_comparison"]),
    ({"ok": False, "visual_proof": {"ok": False}}, "unknown", ["visual_proof"]),
    (
        {"ok": False, "steps": [FAILED | {"status": "timeout"}]},
        "unknown",
        ["unfinished_check"],
    ),
    ({"ok": False}, "unknown", ["incomplete_check"]),
    # Both: the code has a fault whatever else there is.
    (
        {"ok": False, "collisions": [{}], "format_findings": [{}]},
        "returned",
        ["format"],
    ),
]


@pytest.mark.parametrize(("checked", "outcome", "reasons"), OUTCOMES)
def test_what_a_hand_in_says_about_the_code(
    checked: Row, outcome: str, reasons: list[str]
) -> None:
    assert work.hand_in_outcome(checked) == (outcome, reasons)


def test_a_proof_that_is_still_to_come_says_nothing() -> None:
    assert work.hand_in_outcome(TESTED, complete=False) == ("unknown", ["completion"])


def _attempts(env: Env, work_id: str) -> list[Row]:
    cfg, ws, *_ = env
    with work.open_db(cfg, ws) as conn:
        rows = conn.execute(
            "SELECT meta_json FROM work_events WHERE work_id=? AND kind='attempt' ORDER BY id",
            (work_id,),
        ).fetchall()
    return [json.loads(r[0]) for r in rows]


def _carried(env: Env) -> list[Row]:
    with closing(sqlite3.connect(telemetry.db_path(env[0]))) as db:
        rows = db.execute(
            "SELECT meta FROM events WHERE kind='work_attempt' ORDER BY id"
        ).fetchall()
    return [json.loads(r[0]) for r in rows]


def _submit(env: Env, work_id: str, who: radar.Actor | None = None, **more: Any) -> Row:
    cfg, ws, actor, _ = env
    return work.submit_work(
        cfg,
        ws,
        who or actor,
        work_id=work_id,
        raw_paths=["note"],
        allow_cross_thread=who is not None,
        **more,
    )


def test_a_refused_hand_in_leaves_a_row_and_changes_nothing_else(env: Env) -> None:
    cfg, ws, *_ = env
    work_id = _start(env, waiting=False)
    radar.claim_paths(cfg, ws, PEER, ["note"])
    before, parties = _everything(env, work_id), _producers(env)
    refused = _submit(env, work_id)
    assert refused["ok"] is False and refused["hand_in_recorded"] is True
    item, contracts, events, comments, moves = _everything(env, work_id)
    assert (item, contracts, comments, moves) == (before[0], *before[1:2], *before[3:])
    assert events == [*before[2], "attempt"] and _producers(env) == parties
    (row,) = _attempts(env, work_id)
    assert row["outcome"] == "unknown" and row["reasons"] == ["held_path"]
    assert row["first"] and row["own"]
    # The exact code, although no check came to look at it.
    assert row["tree_sha"] == receipts.compute_tree_fingerprint(ws, ["note"]).tree_sha
    assert len(row["tree_sha"]) == 40 and row["tests"] is False
    # The next one is not the first any more, and neither is the one that goes through.
    _submit(env, work_id)
    radar.release_paths(cfg, ws, PEER.thread_id, ["note"])
    assert _submit(env, work_id)["ok"]
    assert [r["first"] for r in _attempts(env, work_id)] == [True, False, False]
    assert _everything(env, work_id)[2][-2:] == ["attempt", "submit"]
    # Telemetry carries the same, with an opaque name of the unit and nothing to read in it.
    carried = _carried(env)
    assert [r["first"] for r in carried] == [True, False, False]
    assert len({r["unit"] for r in carried}) == 1 and len(carried[0]["unit"]) == 64
    assert work_id not in json.dumps(carried) and "note" not in json.dumps(carried)


def test_the_row_comes_before_everything_else_of_a_refusal(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, ws, *_ = env
    work.verify_work(cfg, ws, SOMEONE_ELSE, raw_paths=["note"], run_tests=False)
    work_id = _start(env, waiting=False)
    checked = radar.land_check

    def fails(*args: Any, **kwargs: Any) -> Row:
        return checked(*args, **kwargs) | {"ok": False, "steps": [FAILED]}

    monkeypatch.setattr(radar, "land_check", fails)
    order: list[str] = []
    noted = work.note_evidence_producer

    def later(*args: Any, **kwargs: Any) -> None:
        order.append(_everything(env, work_id)[2][-1])
        noted(*args, **kwargs)

    monkeypatch.setattr(work, "note_evidence_producer", later)
    assert _submit(env, work_id)["ok"] is False
    assert order == ["attempt"]
    assert _attempts(env, work_id)[0]["outcome"] == "returned"


def test_a_hand_in_that_waits_for_a_proof(env: Env) -> None:
    work_id = _item(env, "prove")
    refused = _submit(env, work_id)
    assert refused["ok"] is False and refused["decision"]["reasons"]
    (row,) = _attempts(env, work_id)
    assert (row["outcome"], row["reasons"]) == ("unknown", ["completion"])


def test_somebody_else_hands_it_in(env: Env) -> None:
    work_id = _start(env, waiting=False)
    assert _submit(env, work_id, SOMEONE_ELSE)["ok"]
    assert [r["own"] for r in _attempts(env, work_id)] == [False]


def test_a_hand_in_of_an_older_build_was_the_first(env: Env) -> None:
    work_id = _item(env, "land")
    cfg, ws, *_ = env
    with work.open_db(cfg, ws, write=True) as conn:
        conn.execute("DELETE FROM work_events WHERE kind='attempt'")
    assert _submit(env, work_id)["ok"]
    assert [r["first"] for r in _attempts(env, work_id)] == [False]


def test_a_busy_file_costs_the_row_and_not_the_hand_in(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Somebody else writes just then. The hand-in goes on, and says what is missing."""
    ws = env[1]
    work_id = _start(env, waiting=False)
    opened = work.open_db

    def busy(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("write"):
            monkeypatch.setattr(work, "open_db", opened)
            raise sqlite3.OperationalError("database is locked")
        return opened(*args, **kwargs)

    monkeypatch.setattr(work, "open_db", busy)
    argv = ["work", "submit", work_id, "--files", "note"]
    assert harness_cli.main([*argv, "--workspace", str(ws)]) == 0
    out = capsys.readouterr().out
    assert "OK" in out and "The hand-in is not recorded" in out
    assert _attempts(env, work_id) == []
    assert _submit(env, work_id)["hand_in_recorded"]
    # The item knows that there was one before.
    assert [r["first"] for r in _attempts(env, work_id)] == [False]


def test_a_ticket_program_that_fails_loses_nothing(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import colophon_tickets

    work_id = _start(env, waiting=False)
    with monkeypatch.context() as patch:

        def broken(*_: Any, **__: Any) -> None:
            raise OSError("gone")

        patch.setattr(colophon_tickets, "comment_issue", broken)
        with pytest.raises(OSError, match="gone"):
            _submit(env, work_id)
    assert _submit(env, work_id)["ok"]
    assert [r["first"] for r in _attempts(env, work_id)] == [True, False]


@contextmanager
def _read_only(folder: Path) -> Generator[None]:
    if os.geteuid() == 0:
        pytest.skip("root may write everywhere")
    before = {p: stat.S_IMODE(p.stat().st_mode) for p in (folder, *folder.rglob("*"))}
    for path in before:
        path.chmod(0o500 if path.is_dir() else 0o400)
    try:
        yield
    finally:
        for path, mode in before.items():
            path.chmod(mode)


@pytest.mark.parametrize("case", ["held", "proof"])
def test_a_session_that_may_not_write_still_gets_its_reasons(
    env: Env, case: str, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, ws, *_ = env
    if case == "held":
        work_id = _start(env, waiting=False)
        radar.claim_paths(cfg, ws, PEER, ["note"])
    else:
        work.verify_work(cfg, ws, SOMEONE_ELSE, raw_paths=["note"], run_tests=False)
        work_id = _item(env, "prove")
    before = _everything(env, work_id)
    with _read_only(cfg.state):
        refused = _submit(env, work_id)
        assert harness_cli.main(
            [
                "work",
                "submit",
                work_id,
                "--files",
                "note",
                "--workspace",
                str(ws),
            ]
        )
    assert refused["ok"] is False and refused["hand_in_recorded"] is False
    if case == "held":
        rules = [f["rule"] for f in refused["land_check"]["actionable_failures"]]
        assert rules == ["radar.peer_collision"]
    else:
        assert refused["decision"]["reasons"]
    out = capsys.readouterr().out
    assert "BLOCKED" in out and "The hand-in is not recorded" in out
    assert _everything(env, work_id) == before


# --- what it says about a model ----------------------------------------------------------------------------------------


def _event(
    db: sqlite3.Connection, n: int, ts: int, thread: str = "t", **meta: Any
) -> None:
    facts: Row = {
        "unit": f"u{n}",
        "outcome": "accepted",
        "reasons": [],
        "first": True,
        "own": True,
    }
    db.execute(
        "INSERT INTO events VALUES(?,?,?,'work_attempt',1,?)",
        (100 + n, ts, thread, json.dumps(facts | meta)),
    )


def test_only_the_first_hand_in_of_the_owner_joins_its_run(stores: Path) -> None:
    with closing(sqlite3.connect(telemetry.db_path(paths.resolve()))) as events:
        _event(events, 1, 105)
        _event(events, 2, 112, outcome="returned", reasons=["lint", "leak"])
        _event(events, 3, 113, outcome="unknown", reasons=["no_tests"])
        _event(events, 4, 106, first=False)
        _event(events, 5, 106, own=False)
        _event(events, 6, 106, thread="author")  # what a test left behind joins no run
        _event(events, 7, 110)  # two runs in the same second
        events.commit()
    with closing(sqlite3.connect(":memory:")) as db:
        _runs(db)
        for size in (100, 1, 1, 1):
            selection_facts.reconcile(db, size=size)
        found = db.execute(
            "SELECT run_id,link,ok,verdict FROM run_facts WHERE signal='submit' ORDER BY link"
        ).fetchall()
        assert [tuple(r) for r in found] == [
            ("one", "u1", 1, "accepted"),
            ("two", "u2", 0, "returned lint,leak"),
            ("two", "u3", None, "unknown no_tests"),
        ]
        # It is no check and no mark of the lead.
        clean = db.execute("SELECT verify_clean FROM runs WHERE run_id='two'")
        assert clean.fetchone()[0] == 1


def test_the_report_keeps_it_apart_from_the_marks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_core import t3_runs

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(selection, "now_seconds", lambda: 1000.0)
    monkeypatch.setattr(t3_runs, "status", lambda: "ok")
    with selection.store(write=True, create=True) as db:
        db.execute(
            "INSERT INTO state(id,salt,host,floor,pending,synced) VALUES(1,x'00','h',0,0,990)"
        )
        for n, (line, clean) in enumerate([("sky", 1), ("sky", None), ("sun", None)]):
            db.execute(
                """INSERT INTO runs(run_id,thread_id,ordinal,instance,configured_model,executed_model,line,
                  requested_at,started_at,completed_at,status,stop_class,source,kind,clean,handback_at)
                  VALUES(?,?,1,'north','m','m',?,900,900,950,'completed','ok','sync','writer',?,?)""",
                (f"r{n}", f"t{n}", line, clean, 960 if clean else None),
            )
        db.execute(
            """CREATE TABLE run_facts(signal TEXT,link TEXT,stamp INTEGER,seq INTEGER,ok INTEGER,verdict TEXT,
              direct INTEGER,run_id TEXT,attempt TEXT,PRIMARY KEY(signal,link)) STRICT"""
        )
        db.execute("UPDATE runs SET attempt='now'")
        db.execute(
            """INSERT INTO run_facts VALUES('submit','a',940,1,0,'returned lint',1,'r0','now'),
              ('submit','b',940,2,NULL,'unknown no_tests',1,'r1','now'),
              ('verify','c',940,3,1,NULL,1,'r2','now'),
              ('submit','d',940,4,1,'accepted',1,'r0','before'),
              ('submit','e',900,5,1,'accepted',1,'r0','now')"""
        )  # one of an attempt before this one, one in the second in which this one began
    found = selection.report(days=1)
    assert found["first_hand_ins"] == [
        {
            "instance": "north",
            "line": "sky",
            "kind": "writer",
            "accepted": 0,
            "returned": 1,
            "unknown": 1,
            "reasons": "returned lint,unknown no_tests",
        }
    ]
    assert found["without_hand_in"] == 1
    (marks,) = found["lines"]
    assert (marks["line"], marks["clean"], marks["handbacks"]) == ("sky", 1, 1)
    assert harness_cli.main(["roster", "report", "--days", "1"]) == 0
    out = capsys.readouterr().out
    assert "first clean 1/1" in out
    assert "0 accepted, 1 returned, 1 not known (returned lint,unknown no_tests)" in out
    assert "1 threads with writing handed nothing in that way." in out


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """T3's own tables, as a sync reads them."""
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path / "t3"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(selection, "now_seconds", lambda: NOW.timestamp())
    store = tmp_path / "t3/userdata/statev2.sqlite"
    store.parent.mkdir(parents=True)
    with closing(sqlite3.connect(store)) as db:
        db.executescript(DDL)
    return store


def _handed_in(host: Path, at: datetime, outcome: str, **more: Any) -> None:
    facts: Row = {"unit": outcome, "outcome": outcome, "reasons": [], "first": True}
    telemetry.record(
        paths.resolve(),
        host.parent,
        radar.Actor("job", "codex", True),
        "work_attempt",
        ok=outcome == "accepted",
        meta=facts | {"own": True} | more,
        now=int(at.timestamp()),
    )


def _at_work(host: Path) -> datetime:
    """A run that began an hour ago and has not ended."""
    add(host, "job-1", OPUS5, OPUS5, [OPUS5], instance="claudeAgent", age_days=1 / 24)
    with closing(sqlite3.connect(host)) as db:
        db.execute(
            "UPDATE orchestration_v2_projection_runs SET status='running',completed_at=NULL"
        )
        db.commit()
    return NOW - timedelta(hours=1)


def _begun_anew(host: Path, model: str, at: datetime) -> None:
    """T3 starts the same run once more, on another model, and that one ends."""
    turn = {"model": model, "turnTokenUsage": {"models": [model]}}
    with closing(sqlite3.connect(host)) as db:
        db.execute(
            """UPDATE orchestration_v2_projection_runs SET status='completed',completed_at=?,
              payload_json=json_set(payload_json,'$.startedAt',?,'$.modelSelection.model',?,
                '$.activeAttemptId','retry')""",
            ((at + timedelta(minutes=2)).isoformat(), at.isoformat(), model),
        )
        db.execute(
            "INSERT INTO orchestration_v2_projection_provider_turns VALUES('job','retry',1,?)",
            (json.dumps(turn),),
        )
        db.commit()


@pytest.mark.parametrize("joined", ["before", "after"])
@pytest.mark.parametrize("moment", [1.9, 40.0])
def test_a_hand_in_belongs_to_the_attempt_that_made_it(
    host: Path, moment: float, joined: str
) -> None:
    """It was made one second after the start. The run then begins anew on another model, in that same second or later."""
    begun = _at_work(host)
    _handed_in(host, begun + timedelta(seconds=1), "returned", reasons=["lint"])
    if joined == "before":
        drain()
        (found,) = selection.report()["first_hand_ins"]
        assert (found["line"], found["returned"]) == ("claude-opus", 1)
    _begun_anew(host, FABLE, begun + timedelta(seconds=moment))
    drain()
    assert selection.report()["first_hand_ins"] == []
    # What the new attempt hands in counts for it.
    _handed_in(host, begun + timedelta(minutes=1), "accepted")
    drain()
    (found,) = selection.report()["first_hand_ins"]
    assert (found["line"], found["accepted"]) == ("claude-fable", 1)


def test_another_attempt_with_the_same_start_is_another_one(host: Path) -> None:
    """The time says nothing then. What the hand-in was joined to does."""
    begun = _at_work(host)
    _handed_in(host, begun + timedelta(seconds=30), "returned")
    drain()
    assert len(selection.report()["first_hand_ins"]) == 1
    _begun_anew(host, FABLE, begun)
    drain()
    assert selection.report()["first_hand_ins"] == []


def test_both_sides_of_the_report_look_at_the_same_days(host: Path) -> None:
    """A thread that handed in two days ago and nothing since is not lost between them."""
    add(host, "job-1", OPUS5, OPUS5, [OPUS5], instance="claudeAgent", age_days=2.1)
    add(host, "job-2", FABLE, FABLE, [FABLE], instance="claudeAgent", age_days=0.1)
    _handed_in(host, NOW - timedelta(days=2.1) + timedelta(seconds=9), "accepted")
    drain()
    selection.choice("job-2", kind="writer", recommended="claudeAgent/claude-fable")

    def seen(days: int) -> tuple[int, int]:
        report = selection.report(days=days)
        return len(report["first_hand_ins"]), report["without_hand_in"]

    assert seen(1) == (0, 1)
    assert seen(7) == (1, 0)


def test_a_table_from_before_this_is_read_and_then_completed(host: Path) -> None:
    add(host, "job-1", OPUS5, OPUS5, [OPUS5], instance="claudeAgent", age_days=1)
    _handed_in(host, NOW - timedelta(days=1) + timedelta(seconds=9), "accepted")
    drain()
    with selection.store(write=True) as db:
        db.execute("ALTER TABLE run_facts DROP COLUMN attempt")
    assert selection.report()["first_hand_ins"] == []
    add(host, "job-2", OPUS5, OPUS5, [OPUS5], instance="claudeAgent", age_days=0.5)
    _handed_in(host, NOW - timedelta(days=0.5) + timedelta(seconds=9), "returned")
    drain()
    (found,) = selection.report()["first_hand_ins"]
    assert (found["accepted"], found["returned"]) == (0, 1)


@pytest.mark.parametrize("n", [1, 1000])
def test_statement_count(stores: Path, n: int, monkeypatch: pytest.MonkeyPatch) -> None:
    with closing(sqlite3.connect(telemetry.db_path(paths.resolve()))) as events:
        for i in range(n):
            _event(events, i, 105)
        events.commit()
    calls: list[str] = []
    with closing(sqlite3.connect(":memory:")) as db:
        _runs(db)
        db.set_trace_callback(lambda sql: calls.append(sql.split()[0]))
        selection_facts.reconcile(db, size=2000)
        assert (
            db.execute(
                "SELECT count(*) FROM run_facts WHERE signal='submit'"
            ).fetchone()[0]
            == n
        )
    assert len(calls) == 12
