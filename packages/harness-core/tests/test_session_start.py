"""Automatic summaries bound work. Explicit readers remain exact."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from harness_core import clock, paths, radar, read_budget, tasks
from harness_core.coordination import engine, focus
from harness_core.coordination.store import Store

from .test_coordination_traversal import LEAD, OWNER, graph


def add_open(store: Store) -> None:
    engine.execute(
        store,
        LEAD,
        dict(
            op="work",
            id="only",
            generation=1,
            request="fresh",
            objective="Inspect",
            done_when="Checked",
            owner=OWNER,
        ),
    )


def automatic(store: Store) -> tuple[str, dict[str, Any]]:
    return radar.build_brief(
        store.config,
        store.root,
        quiet_if_clean=True,
        advisory=True,
        shm_root=store.root,
    )


def deferred(text: str, data: dict[str, Any]) -> None:
    assert "team_error" not in data and "unavailable" not in text
    assert "Team board: open count not computed" in text
    assert "harness radar config --session-step-budget" in text
    assert "harness brief" in text and "harness team catch-up" in text
    assert " open," not in text and "stale" not in text
    assert data["team"] is None or data["team"]["open_tasks"] is None


@pytest.mark.parametrize("size", [1, 100, 999, 1000, 1500, 10000])
def test_session_fixed_one_open_more_finished(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: int
) -> None:
    store, _ = graph(tmp_path, size, "star", pins=True)
    monkeypatch.setattr(clock, "SYSTEM", store.timer)
    add_open(store)
    if size <= 1000:
        text, data = automatic(store)
        assert data["team"]["open_tasks"] == 1
        assert "(1 open," in text
    else:
        deferred(*automatic(store))
    full, data = radar.build_brief(store.config, store.root, shm_root=store.root)
    assert data["team"]["open_tasks"] == 1 and "(1 open," in full


def test_session_small_index_still_bounds_hidden_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _ = graph(tmp_path, 10000, "fan-in", pins=True)
    monkeypatch.setattr(clock, "SYSTEM", store.timer)
    with store.open(write=True) as db:
        db.execute("""UPDATE tasks SET input_pins=(SELECT input_pins FROM tasks WHERE id='n1')
                    WHERE id='n10000'""")
        db.execute("UPDATE tasks SET input_pins='[]' WHERE id='n1'")
        focus.reconcile(db)
        assert (
            db.execute("SELECT COUNT(*) FROM tasks WHERE settled=0").fetchone()[0] == 1
        )
    add_open(store)
    deferred(*automatic(store))
    assert radar.snapshot(store.config, store.root)["team"]["open_tasks"] == 1
    # Nothing on the interrupted reader may keep a writer or checkpointer out.
    with store.open(write=True) as db:
        db.execute("UPDATE project SET last_clock=last_clock")
    with closing(sqlite3.connect(store.file, timeout=0)) as db:
        assert db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0


def test_session_legacy_summary_does_not_group_finished_history(tmp_path: Path) -> None:
    config = paths.resolve({"HOME": str(tmp_path)})
    root = tmp_path / "work"
    root.mkdir()
    with tasks.open_db(config, root, write=True) as db:
        db.execute(
            "INSERT INTO tasks(id,title,created_at,updated_at) VALUES('next','read',1,1)"
        )

    def cost() -> int:
        with read_budget.scope(1, counting=True) as meter:
            summary = tasks.read_summary(config, root)
        assert (
            summary
            and summary["ready"] == 1
            and summary["next_ready"][0]["id"] == "next"
        )
        assert "done" not in summary
        return meter.steps

    first = cost()
    with tasks.open_db(config, root, write=True) as db:
        db.execute("""WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<10000)
            INSERT INTO tasks(id,title,status,created_at,updated_at)
            SELECT 'past'||i,'done','done',i,i FROM n""")
    later = cost()
    assert first > 0 and later <= first + 200, (first, later)
    text, info = radar.build_brief(
        config, root, quiet_if_clean=True, advisory=True, shm_root=root
    )
    assert "1 ready" in text and info["tasks"]["next_ready"][0]["id"] == "next"
    assert radar.snapshot(config, root)["tasks"]["done"] == 10000


def test_unproved_candidates_fit_without_a_row_cutoff(tmp_path: Path) -> None:
    store, _ = graph(tmp_path, 10000, "star")
    with store.open(write=True) as db:
        db.execute("DELETE FROM proofs")
    text, data = automatic(store)
    assert data["team"]["open_tasks"] == 10000
    assert "(10000 open," in text


def test_large_value_defers_before_decoding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _ = graph(tmp_path, 1, "star", pins=True)
    monkeypatch.setattr(clock, "SYSTEM", store.timer)
    with store.open(write=True) as db:
        db.execute("UPDATE tasks SET objective=?", ("long " * 1_000_000,))
    deferred(*automatic(store))
    assert radar.snapshot(store.config, store.root)["team"]["open_tasks"] == 0


def test_meter_rolls_back_and_is_connection_local(tmp_path: Path) -> None:
    store, _ = graph(tmp_path, 1000, "star")
    uri = store.file.as_uri() + "?mode=ro"
    q = "SELECT id FROM tasks ORDER BY created"
    with (
        closing(sqlite3.connect(uri, uri=True)) as peer,
        closing(sqlite3.connect(uri, uri=True)) as db,
    ):
        db.execute("BEGIN")
        with pytest.raises(read_budget.Deferred), read_budget.scope(500) as counter:
            with read_budget.watch(db):
                assert len(peer.execute(q).fetchall()) == 1000
                db.execute(q).fetchall()
        assert counter.exhausted and not db.in_transaction
        assert db.execute("SELECT 1").fetchone() == (1,)
        with closing(sqlite3.connect(store.file, timeout=0)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("UPDATE project SET last_clock=last_clock")
            writer.commit()
            assert writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
        assert len(peer.execute(q).fetchall()) == 1000


def test_decision_stop_does_not_invent_stale_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _ = graph(tmp_path, 2, "chain", pins=True)
    monkeypatch.setattr(clock, "SYSTEM", store.timer)
    original = sqlite3.connect
    seen: list[str] = []

    class Observe(sqlite3.Connection):
        def set_progress_handler(self, fn: Any, n: int) -> None:
            if fn is not None:
                seen.append("handler")
            super().set_progress_handler(fn, n)

    def connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        if "/history?mode=ro" in str(args[0]):
            counter = read_budget.current()
            if counter:
                counter.steps = counter.limit - counter.fetched_bytes
            return original(*args, **kwargs, factory=Observe)
        return original(*args, **kwargs)

    with patch("sqlite3.connect", side_effect=connect):
        from harness_core.coordination.view import View

        with (
            pytest.raises(read_budget.Deferred),
            read_budget.scope(read_budget.DEFAULT_LIMIT),
        ):
            with store.open() as db:
                View(store, db, OWNER).one("n2")
        assert seen == ["handler"]
        seen.clear()
        deferred(*automatic(store))
        assert seen == ["handler"]
        seen.clear()
        assert radar.snapshot(store.config, store.root)["team"]["open_tasks"] == 0
        assert not seen


def test_meter_charges_raw_text_and_binary_before_decoding() -> None:
    decoded: list[bytes] = []

    def decode(value: bytes) -> str:
        decoded.append(value)
        return value.decode()

    with closing(sqlite3.connect(":memory:")) as db:
        db.text_factory = decode
        with pytest.raises(read_budget.Deferred), read_budget.scope(100) as cost:
            with read_budget.watch(db):
                raw = db.cursor()
                raw.row_factory = None
                raw.execute("SELECT ?", ("x" * 404,)).fetchone()
        assert cost.fetched_bytes == 404 and not decoded
        assert db.text_factory is decode
        with pytest.raises(read_budget.Deferred), read_budget.scope(100) as cost:
            with read_budget.watch(db, blobs=True):
                db.execute("SELECT ?", (bytes(404),)).fetchone()
        assert cost.fetched_bytes == 404


def test_read_budget_is_shared_and_releases_hooks_on_failure() -> None:
    with (
        closing(sqlite3.connect(":memory:")) as first,
        closing(sqlite3.connect(":memory:")) as second,
    ):
        with pytest.raises(read_budget.Deferred), read_budget.scope(300) as cost:
            with read_budget.watch(first):
                assert first.execute("SELECT ?", ("a" * 240,)).fetchone() == (
                    "a" * 240,
                )
            with read_budget.watch(second):
                second.execute("SELECT ?", ("b" * 240,)).fetchone()
        assert cost.fetched_bytes == 480
        with (
            read_budget.scope(100, counting=True) as measured,
            read_budget.watch(first),
        ):
            assert first.execute("SELECT ?", ("a" * 480,)).fetchone() == ("a" * 480,)
        assert measured.used >= 480 and not measured.exhausted
        assert read_budget.current() is None
        with (
            pytest.raises(sqlite3.OperationalError),
            read_budget.scope(500),
            read_budget.watch(first),
        ):
            first.execute("SELECT * FROM absent")


def test_team_read_budget_ends_before_connections_return(tmp_path: Path) -> None:
    from harness_core.coordination.view import View

    store, _ = graph(tmp_path, 1000, "chain")
    with store.open() as other:
        db: sqlite3.Connection | None = None
        with pytest.raises(read_budget.Deferred), read_budget.scope(2000):
            with store.open() as db:
                View(store, db, LEAD).board(complete=True)
        assert db is not None
        with pytest.raises(sqlite3.ProgrammingError):
            db.execute("SELECT 1")
        assert other.execute("SELECT count(*) FROM tasks").fetchone()[0] == 1000
        with store.open(write=True) as db:
            db.execute("UPDATE project SET last_clock=last_clock")
    with closing(sqlite3.connect(store.file, timeout=0)) as conn:
        assert conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0


def test_legacy_budget_preserves_the_earlier_team_answer(
    tmp_path: Path,
) -> None:
    store, _ = graph(tmp_path, 1, "chain")
    with tasks.open_db(store.config, store.root, write=True) as db:
        db.execute(
            """INSERT INTO tasks(id,title,created_at,updated_at)
                    VALUES('only',?,1,1)""",
            ("x" * 4096,),
        )
    team, measured = radar.measure_session(store.config, store.root)
    assert team.used < measured.used
    assert measured.fetched_bytes > 4096
    radar.configure(store.config, store.root, session_step_budget=measured.used - 1)
    text, data = automatic(store)
    assert "(0 open," in text and data["team"]["open_tasks"] == 0
    assert data["tasks"] is None and "Tasks: open count not computed" in text
    assert "harness radar config --session-step-budget" in text
    radar.configure(store.config, store.root, session_step_budget=measured.used)
    text, data = automatic(store)
    assert "(0 open," in text and data["tasks"]["ready"] == 1


def test_unrelated_interrupt_is_a_real_read_error(tmp_path: Path) -> None:
    store, _ = graph(tmp_path, 1000, "chain")

    def interrupted(*args: Any) -> None:
        error = sqlite3.OperationalError("interrupted")
        error.sqlite_errorcode = sqlite3.SQLITE_INTERRUPT
        raise error

    with patch.object(focus, "open_tasks", interrupted):
        text, data = automatic(store)
    assert data["team_error"] == "open_count_unavailable"
    assert "Team board open count unavailable." in text and "not computed" not in text


def test_deferred_counts_do_not_displace_brief_warnings(tmp_path: Path) -> None:
    cfg = paths.resolve({"HOME": str(tmp_path)})
    root = tmp_path / "work"
    root.mkdir()
    data = radar.snapshot(cfg, root, include_scratch=False, compare_topics=False)
    data["leftovers"]["issues"] = []
    data.update(
        collisions=[dict(path="shared.py", holders=[dict(thread_id="peer")])],
        alembic_warnings=[dict(rule="migration", message="missing parent")],
        locks=[dict(name="deploy", owner_thread="peer", remaining_s=600)],
        migrations=[
            dict(repo="work", revision="2", parent_revision="1", owner_thread="peer")
        ],
        threads=[dict(thread_id="peer", paths=["shared.py"], is_self=False)],
        unclaimed_dirty_count=22,
        unclaimed_top_areas=[dict(area="src", count=22)],
        stuck_threads=[dict(thread_id="peer", consecutive_failures=3)],
        stale_worktrees=[{}],
        scratch_warnings=[dict(path="old", size_mb=512, age_hours=9)],
    )

    def brief() -> list[str]:
        with patch.object(radar, "snapshot", return_value=data):
            return radar.build_brief(cfg, root, quiet_if_clean=True, advisory=True)[
                0
            ].splitlines()

    warnings = brief()
    assert (
        len(warnings) == 10
        and "22 unclaimed" in warnings[6]
        and "Scratch warning" in warnings[-1]
    )
    data.update(team_deferred=True, tasks_deferred=True)
    full = brief()
    assert "team and task counts not computed" in full[0]
    assert full[1:] == warnings[1:]
    data.update(tasks_deferred=False)
    assert "team count not computed" in brief()[0]
    data.update(team_deferred=False, tasks_deferred=True)
    assert "task count not computed" in brief()[0]
    data.update(team_deferred=True, locks=[])
    partial = brief()
    assert "task count not computed" in partial[0] and radar.TEAM_DEFERRED in partial
    assert partial[-1] == warnings[-1]
    data.update(locks=[], migrations=[])
    lines = brief()
    assert len(lines) == 10
    assert lines[0] == warnings[0]
    assert "22 unclaimed" in lines[4]
    assert lines[5:7] == [radar.TEAM_DEFERRED, radar.TASKS_DEFERRED]
    assert lines[7:] == warnings[7:]
