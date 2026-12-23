"""A version on trial goes into use, or back, by fixed conditions on recorded facts."""

import json
import os
import shutil
import sqlite3
import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event, Thread
from typing import Any

import pytest

import harness_cli
from harness_cli import probes
from harness_core import (
    catalog,
    files,
    line_versions,
    paths,
    selection,
    t3_runs,
    version_evidence,
    version_news,
    version_trials,
)
from harness_core.errors import HarnessError

from .test_line_versions import LINE, NOW, A, B, C, Host, cli, state, steps
from .test_line_versions import host as host
from .test_run_attribution import DDL, add

type Row = dict[str, Any]
type Capture = pytest.CaptureFixture[str]
HOUR = 3600
D = "sun-1-sol"
STEP = tuple[str, str, str]


def synced(host: Host, hours: float = 0, **changes: Any) -> None:
    """A sync that went well, `hours` ago. The ledger is as that sync leaves it."""
    at = host.now.timestamp() - hours * HOUR
    with selection.store(write=True, create=True) as db:
        for name, columns, where in selection.INDEXES:
            db.execute(f"CREATE INDEX IF NOT EXISTS {name} ON runs({columns}){where}")
        db.execute("""CREATE TABLE IF NOT EXISTS refused(
          run_id TEXT PRIMARY KEY,found_thread TEXT,found_ordinal INTEGER,
          differs TEXT NOT NULL,seen REAL) STRICT""")
        db.execute("DELETE FROM state")
        db.execute(
            """INSERT INTO state(id,salt,host,floor,pending,synced,stop_rules)
              VALUES(1,x'00','h',0,0,?,?)""",
            (at, f"{t3_runs.run_rules_version()}:{at!r}"),
        )
        for name, value in changes.items():
            db.execute(f"UPDATE state SET {name}=?", (value,))


@pytest.fixture
def syncs(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every sync of our own runs goes well. What one takes is tested elsewhere."""

    def drain() -> Row:
        synced(host)
        return {"pages": 1, "error": None}

    monkeypatch.setattr(selection, "now_seconds", lambda: host.now.timestamp())
    monkeypatch.setattr(selection, "drain", drain)


class Ledger:
    """Finished runs as a sync would have stored them."""

    def __init__(self, host: Host):
        self.host = host
        self.count = 0

    def add(
        self,
        model: str,
        *,
        hours: float,
        thread: str = "",
        answered: list[str] | None | str = "asked",
        status: str = "completed",
        stop: str = "ok",
        clean: bool | None = None,
        kind: str | None = "writer",
        broke: str | None = None,
        instance: str = "north",
        parent: str | None = None,
        begun: float | None = None,
    ) -> str:
        """A run that ended `hours` after the start of the test."""
        self.count += 1
        run = f"r{self.count}"
        end = NOW.timestamp() + hours * HOUR
        start = end - 60 if begun is None else NOW.timestamp() + begun * HOUR
        names = [model] if answered == "asked" else answered
        judged = clean is not None or broke
        with selection.store(write=True, create=True) as db:
            db.execute(
                """INSERT INTO runs(run_id,thread_id,ordinal,parent_thread_id,instance,configured_model,
                  executed_model,line,requested_at,started_at,completed_at,status,stop_class,
                  source,kind,clean,handback_at,verdict,cause,broke,answered,version,attempt)
                  VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'sync',?,?,?,?,?,?,?,?,?)""",
                (
                    run,
                    thread or run,
                    self.count,
                    parent,
                    instance,
                    model,
                    names[-1] if names else None,
                    catalog.model_line(names[-1]) if names else None,
                    start,
                    start,
                    end,
                    status,
                    stop,
                    kind if judged else None,
                    clean,
                    end if clean is not None else None,
                    broke and "letdown",
                    broke and "model",
                    broke,
                    None if names is None else json.dumps(names, separators=(",", ":")),
                    model if names in ([], [model]) else None,
                    "a" + run,
                ),
            )
            db.execute(
                f"""UPDATE runs SET clean_of={selection.CLEAN_OF},broke_of={selection.BROKE_OF}
                  WHERE run_id=?""",
                (run,),
            )
        return run

    def dead(self, model: str, *, hours: float, thread: str = "", **more: Any) -> str:
        """A run in which no model did anything."""
        nobody: Row = {"stop": "other", "answered": []}
        return self.add(
            model, hours=hours, thread=thread, status="failed", **(nobody | more)
        )

    def set(self, run: str, **changes: Any) -> None:
        """What a sync or somebody else writes later, exactly these fields."""
        with selection.store(write=True) as db:
            for name, value in changes.items():
                db.execute(f"UPDATE runs SET {name}=? WHERE run_id=?", (value, run))

    def refuse(self, run: str) -> None:
        with selection.store(write=True) as db:
            db.execute(
                "INSERT INTO refused VALUES(?,'t',9,'place',?)", (run, NOW.timestamp())
            )


@pytest.fixture
def bare(host: Host, monkeypatch: pytest.MonkeyPatch) -> Ledger:
    """A machine on which this harness has never looked. T3 lists A."""
    monkeypatch.setattr(selection, "now_seconds", lambda: host.now.timestamp())
    synced(host)
    return Ledger(host)


@pytest.fixture
def ledger(host: Host, bare: Ledger) -> Ledger:
    """B has been on trial since the start, and the record is in order."""
    assert advance(host, 0, A) == [("start", A, "newest_listed")]
    assert advance(host, 0, A, B) == [("seen", B, "newer_listed")]
    return bare


def at(host: Host, hours: float, *models: str | Row) -> None:
    """That hour, with a fresh list and a sync that has just gone well."""
    host.now = NOW + timedelta(hours=hours)
    host.lists(*(models or (A, B)))
    synced(host)


def look(host: Host, hours: float, *models: str | Row) -> version_trials.Look:
    at(host, hours, *models)
    return version_trials.advance(host.catalog())


def advance(host: Host, hours: float, *models: str | Row) -> list[STEP]:
    found = look(host, hours, *models)
    assert found.due == [] and found.trouble == "" and found.record.notes() == []
    return [(s["step"], s["model"], s["reason"]) for s in found.steps if s["model"]]


def missing(host: Host, key: tuple[str, str] = LINE) -> list[str]:
    seen = version_trials.view(host.catalog())
    line = seen.record.lines[key]
    tried, *_ = line.tried(host.catalog().listed(*key))
    return version_trials.missing(line, tried, seen.of(key, tried), 24)


def said(host: Host) -> list[str]:
    return version_trials.waiting(version_trials.view(host.catalog()))


def act(host: Host, step: str, target: str, by: str = "lead") -> list[str]:
    return host.act(step, target, by)


def pasted(cap: Capture, text: str, start: str) -> Row:
    """Run a command exactly as it was shown, up to the end of its sentence."""
    command = text[text.index(f"harness roster {start}") :].split(". ")[0].rstrip(".")
    return cli(cap, *command.split()[2:])


# --- how a line begins ------------------------------------------------------------------


def test_a_line_begins_with_what_worked_here_before(host: Host, bare: Ledger) -> None:
    """Not with a version that appeared a minute before the install."""
    bare.add(A, hours=-30)
    bare.add(A, hours=-20)
    assert advance(host, 0, A, B) == [
        ("start", A, "worked_here"),
        ("seen", B, "newer_listed"),
    ]
    assert host.model() == A and host.model(trial=True) == B
    # What the newer one did before that is not its trial, whoever marks it later.
    bare.add(B, hours=-1, clean=True)
    assert advance(host, 25) == []
    assert missing(host) == ["finished_run", "clean_hand_in"]


@pytest.mark.parametrize(
    "why",
    ["unfinished", "somebody_else", "broke_rules", "sent_back"],
)
def test_what_did_not_work_here_is_no_beginning(
    host: Host, bare: Ledger, why: str
) -> None:
    bare.add(A, hours=-30)
    if why == "unfinished":
        bare.add(B, hours=-2, status="failed", stop="other")
    elif why == "somebody_else":
        bare.add(B, hours=-2, answered=[A])
    elif why == "broke_rules":
        bare.add(B, hours=-3, broke="pushed_unasked")
        bare.add(B, hours=-2, broke="pushed_unasked")
    else:
        bare.add(B, hours=-2)
        host.lists(A, B)
        assert act(host, "back", B, "owner") == ["back"]
    found = advance(host, 1, A, B)
    assert found[0] == ("start", A, "worked_here")
    assert host.model() == A


GATES: list[tuple[Row, str]] = [
    ({"hours": 25}, "ago"),
    ({"pending": 1}, "not read in completely"),
    ({"stop_rules": "older"}, "not read in completely"),
    ({"hours": -1}, "Check the clock"),
    ({"synced": None}, "never read in"),
]


@pytest.mark.parametrize(("change", "says"), GATES)
def test_before_a_complete_sync_everything_is_as_in_the_build_before(
    host: Host, bare: Ledger, change: Row, says: str
) -> None:
    """So it does not matter which command runs first after an install."""
    bare.add(A, hours=-2)
    host.lists(A, B)
    synced(host, **change)
    found = version_trials.advance(host.catalog())
    assert found.steps == []
    assert found.stopped and says in version_trials.way_out(found.stopped)
    assert line_versions.load().lines == {} and said(host) == []
    assert host.model() == host.model(trial=True) == B
    synced(host)
    steps_now = version_trials.advance(host.catalog()).steps
    assert [(s["step"], s["model"]) for s in steps_now] == [
        ("start", A),
        ("seen", B),
        ("worked", ""),
    ]


@pytest.mark.parametrize("first", ["versions", "resolve", "brief", "upgrade"])
def test_the_first_command_after_an_install(
    host: Host,
    bare: Ledger,
    tmp_path: Path,
    capsys: Capture,
    monkeypatch: pytest.MonkeyPatch,
    first: str,
) -> None:
    """The ledger of the build before, with what a test run left in it on one machine."""
    run = bare.add(A, hours=-2, clean=True)
    _older(host)
    host.lists(A, B)

    def drain() -> Row:
        synced(host)
        bare.set(run, answered=f'["{A}"]', version=A)
        return {"pages": 1, "error": None}

    monkeypatch.setattr(selection, "drain", drain)
    if first == "versions":
        assert cli(capsys, "versions")["stopped"]["code"] == "sync_pending"
        assert harness_cli.main(["roster", "versions"]) == 0
        assert "No version is recorded yet" in capsys.readouterr().out
    elif first == "resolve":
        assert cli(capsys, "resolve", "north/sky-astra")["target"]["model"] == B
    elif first == "brief":
        assert _brief(tmp_path) == []
    made = [s["step"] for s in cli(capsys, "upgrade")["steps"]]
    assert made == ["start", "seen"]
    assert host.model() == A and host.model(trial=True) == B
    # The rows and the copy from before are never read. They stay as they are.
    with selection.store() as db:
        (kept,) = db.execute("SELECT count(*) FROM line_changes").fetchone()
        assert kept == 1


def _older(host: Host) -> None:
    """The runs without what this build adds, and one row of a version record."""
    with closing(sqlite3.connect(selection.db_path())) as db:
        for name, *_ in selection.INDEXES:
            db.execute(f"DROP INDEX {name}")
        for name in ("attempt", "answered", "version", "clean_of", "broke", "broke_of"):
            db.execute(f"ALTER TABLE runs DROP COLUMN {name}")
        db.execute("DROP TABLE refused")
        db.execute("UPDATE state SET stop_rules='older'")
        db.execute("""CREATE TABLE line_changes(n INTEGER PRIMARY KEY,at REAL,
          instance TEXT,line TEXT,step TEXT,model TEXT) STRICT""")
        db.execute(
            "INSERT INTO line_changes VALUES(1,1.0,'north','sky-astra','start',?)", (B,)
        )
        db.commit()
    host.now += timedelta(minutes=5)


def test_a_ledger_from_before_this_can_be_looked_at(
    host: Host, ledger: Ledger, capsys: Capture
) -> None:
    """Also when somebody goes back to an older build and comes forward again."""
    ledger.add(B, hours=1, clean=True)
    at(host, 25)
    _older(host)
    shown = cli(capsys, "versions")
    assert [x["in_use"] for x in shown["lines"]] == [A]
    assert shown["stopped"]["code"] == "sync_pending"
    assert version_trials.advance(host.catalog()).steps == []
    assert len(said(host)) == 1


# --- a version goes into use ------------------------------------------------------------


def test_it_goes_into_use_after_a_full_day_on_facts(host: Host, ledger: Ledger) -> None:
    clean = ledger.add(B, hours=2, clean=True)
    ledger.add(B, hours=3, clean=False)
    last = ledger.add(B, hours=4)
    assert advance(host, 23.9) == []
    assert missing(host) == ["full_day"]
    assert advance(host, 24) == [("use", B, "conditions_met")]
    assert host.model() == B
    step = steps()[-1]
    assert (step["by"], step["before"]) == ("rule", A)
    # The step names the list and the runs that it rests on.
    assert step["facts"] == {
        "list": host.now.isoformat(),
        "served": False,
        "hours": 24.0,
        "finished": last,
        "clean": clean,
        "finished_count": 3,
        "clean_count": 1,
        "returned_count": 1,
    }
    # Taken once.
    assert advance(host, 25) == []


LACKS: list[tuple[list[Row], list[str]]] = [
    ([], ["finished_run", "clean_hand_in"]),
    ([{}], ["clean_hand_in"]),
    # A hand-in that went back is no good sign, and neither is a review.
    ([{"clean": False}], ["clean_hand_in"]),
    ([{"clean": True, "kind": "review"}], ["clean_hand_in"]),
    ([{"clean": True, "kind": None}], ["clean_hand_in"]),
    ([{"clean": True, "kind": "hard_change"}], []),
    # Nobody can tell who answered, or somebody else had a part in it.
    ([{"clean": True, "answered": None}], ["finished_run", "clean_hand_in"]),
    ([{"clean": True, "answered": [A]}], ["finished_run", "clean_hand_in"]),
    ([{"clean": True, "answered": [A, B]}], ["finished_run", "clean_hand_in"]),
    # Work from before it was seen here, also when it ended after that.
    ([{"clean": True, "hours": -1}], ["finished_run", "clean_hand_in"]),
    ([{"clean": True, "begun": -1}], ["finished_run", "clean_hand_in"]),
    # Times that cannot be: after the last sync, or an end before the start.
    ([{"clean": True, "hours": 40}], ["finished_run", "clean_hand_in"]),
    ([{"clean": True, "begun": 1.5}], ["finished_run", "clean_hand_in"]),
    ([{"clean": True, "status": "interrupted"}], ["finished_run"]),
    # The same model on another provider is another case.
    ([{"clean": True, "instance": "south"}], ["finished_run", "clean_hand_in"]),
]


@pytest.mark.parametrize(("runs", "lacks"), LACKS)
def test_a_missing_fact_is_unknown_and_never_fine(
    host: Host, ledger: Ledger, runs: list[Row], lacks: list[str]
) -> None:
    for run in runs:
        more: Row = {"hours": 1} | run
        ledger.add(B, **more)
    expected = [] if lacks else [("use", B, "conditions_met")]
    assert advance(host, 30) == expected
    if lacks:
        assert missing(host) == lacks


@pytest.mark.parametrize(
    "change",
    [
        {"answered": f'["{A}"]'},
        {"answered": None},
        {"attempt": "another"},
        {"kind": "review"},
    ],
)
def test_a_judgment_belongs_to_the_run_as_it_was_then(
    host: Host, ledger: Ledger, change: Row
) -> None:
    run = ledger.add(B, hours=2, clean=True)
    ledger.add(B, hours=3)
    ledger.set(run, **change)
    assert advance(host, 30) == []
    assert missing(host) == ["clean_hand_in"]
    # As it was, it counts again. Nothing about it was lost.
    ledger.set(run, answered=f'["{B}"]', attempt="a" + run, kind="writer")
    assert advance(host, 31) == [("use", B, "conditions_met")]


def test_a_mark_is_for_the_kind_of_work_that_it_was_given_for(
    host: Host, ledger: Ledger, capsys: Capture
) -> None:
    """Marked clean as a review. Then somebody records that it was writing."""
    run = ledger.add(B, hours=2, clean=True, kind="review", parent="p")
    assert advance(host, 25) == []
    host.lists(A, B)
    selection.choice(run, kind="writer", recommended="north/sky-astra")
    assert advance(host, 26) == []
    (line,) = said(host)
    assert "its hand-ins have no mark yet" in line and f"-- {run}." in line
    pasted(capsys, line, "handback")
    assert advance(host, 27) == [("use", B, "conditions_met")]


def test_a_disputed_run_counts_for_nothing_and_stops_nothing(
    host: Host, ledger: Ledger
) -> None:
    ledger.refuse(ledger.add(B, hours=2, clean=True))
    # Not after a week either.
    assert advance(host, 24 * 8) == []
    assert missing(host) == ["finished_run", "clean_hand_in"]
    ledger.add(B, hours=24 * 8, clean=True)
    assert advance(host, 24 * 8 + 1) == [("use", B, "conditions_met")]


@pytest.mark.parametrize(("change", "says"), GATES)
def test_nothing_is_decided_from_runs_that_are_not_up_to_date(
    host: Host, ledger: Ledger, change: Row, says: str
) -> None:
    ledger.add(B, hours=2, clean=True)
    host.now = NOW + timedelta(hours=30)
    host.lists(A, B)
    synced(host, **change)
    found = version_trials.advance(host.catalog())
    assert found.steps == []
    assert found.stopped and says in version_trials.way_out(found.stopped)
    *alarm, line = said(host)
    assert f"harness roster use north/{B} --by lead" in line
    # The reason is said once: for all of them, or for the one on trial.
    assert " ".join([*alarm, line]).count(says) == 1
    assert host.model() == A


def test_the_state_of_the_sync_is_read_again_under_the_lock(
    host: Host, ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another session begins a sync between the first look and the lock."""
    ledger.add(B, hours=1, clean=True)
    at(host, 25)
    write = line_versions.write

    def late(*args: Any, **more: Any) -> Any:
        synced(host, pending=1)
        return write(*args, **more)

    monkeypatch.setattr(line_versions, "write", late)
    found = version_trials.advance(host.catalog())
    assert found.steps == [] and found.stopped == {"code": "sync_pending"}
    assert host.model() == A


def test_nobody_corrects_a_run_while_a_step_rests_on_it(
    host: Host, ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Somebody takes the mark back right after the last reading of it, before the step stands.

    It waits for the step. So no step names a mark that everybody else already saw gone."""
    run = ledger.add(B, hours=1, clean=True)
    at(host, 25)
    last = version_evidence.unmarked
    refused: list[str] = []

    def correct(*args: Any) -> None:
        last(*args)
        if len(refused) == 1:
            with pytest.raises(HarnessError) as error:
                selection.handback(run, clean=False)
            refused.append(error.value.code)
        else:
            refused.append("the look before the locks")

    monkeypatch.setattr(version_evidence, "unmarked", correct)
    assert _taken(host) == ["use"]
    assert refused == ["the look before the locks", "selection_locked"]
    assert steps()[-1]["facts"]["clean"] == run
    selection.handback(run, clean=False)
    assert host.model() == B


def test_a_correction_before_the_locks_counts(
    host: Host, ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = ledger.add(B, hours=1, clean=True)
    at(host, 25)
    write = line_versions.write

    def late(*args: Any, **more: Any) -> Any:
        selection.handback(run, clean=False)
        return write(*args, **more)

    monkeypatch.setattr(line_versions, "write", late)
    assert _taken(host) == [] and host.model() == A


class Locks:
    """Which of the two records somebody holds for writing, at every moment."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch):
        self.held: list[str] = []
        self.seen: list[str] = []
        connect, provider = sqlite3.connect, catalog._provider  # pyright: ignore[reportPrivateUsage]
        write, locks = files.atomic_write, self

        class Traced(sqlite3.Connection):
            name = ""

            def execute(self, sql: str, *args: Any) -> sqlite3.Cursor:
                found = super().execute(sql, *args)
                if sql == "BEGIN IMMEDIATE":
                    locks.seen.append("+".join([*locks.held, self.name]))
                    locks.held.append(self.name)
                elif sql == "COMMIT" and self.name in locks.held:
                    locks.held.remove(self.name)
                return found

            def close(self) -> None:
                if self.name in locks.held:
                    locks.held.remove(self.name)
                super().close()

        def traced(name: Any, *args: Any, **more: Any) -> sqlite3.Connection:
            db: Any = connect(name, *args, **(more | {"factory": Traced}))
            for file, what in (("selection.", "runs"), ("steps.", "versions")):
                if file in str(name):
                    db.name = what
            return db

        def listed(*args: Any) -> Any:
            self.seen.append("+".join([*self.held, "list"]))
            return provider(*args)

        def written(path: Any, *args: Any, **more: Any) -> Any:
            if path == line_versions.copy():
                self.seen.append("+".join([*self.held, "copy"]))
            return write(path, *args, **more)

        monkeypatch.setattr(sqlite3, "connect", traced)
        monkeypatch.setattr(catalog, "_provider", listed)
        monkeypatch.setattr(files, "atomic_write", written)


def test_the_two_locks_are_taken_in_one_order_by_everybody(
    host: Host, ledger: Ledger, capsys: Capture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """First our runs, then the versions. So no two sessions wait for each other.

    No list of T3 is read and no copy is made while either is held."""
    monkeypatch.setattr(
        selection, "drain", lambda: (synced(host), {"pages": 1, "error": None})[1]
    )
    ledger.add(A, hours=0.5)
    ledger.add(B, hours=1, clean=True)
    at(host, 25)
    locks = Locks(monkeypatch)
    assert version_trials.advance(host.catalog()).steps[-1]["step"] == "use"
    one = [x for x in locks.seen if "list" not in x]
    assert one == ["runs", "runs+versions", "copy"]
    act(host, "back", B, "owner")
    act(host, "allow", B, "owner")
    host.now += timedelta(hours=25)
    host.lists(A, B, C)
    assert cli(capsys, "upgrade")["steps"][0]["step"] == "seen"
    line_versions.store().write_bytes(b"{" * 5000)
    cli(capsys, "restore")
    assert set(locks.seen) == {
        "list",
        "runs",
        "runs+versions",
        "versions",
        "copy",
    }
    assert locks.held == []


def test_a_look_that_breaks_off_leaves_nothing_due(
    host: Host, ledger: Ledger, tmp_path: Path
) -> None:
    """The last thing that is read cannot be. What was found until then is half of it."""
    advance(host, 1, A, B, C)
    ledger.add(B, hours=2, clean=True)
    ledger.add(C, hours=3, parent="p")
    at(host, 26, A, B, C)
    with selection.store(write=True) as db:
        db.execute("DROP INDEX adjacent")
    found = version_trials.view(host.catalog())
    assert found.stopped and found.stopped["error"] == "selection_unreadable"
    assert found.due == [] and found.record == found.recorded
    _brief(tmp_path)
    assert host.model() == A


def test_a_look_that_began_before_the_last_list_undoes_nothing(
    host: Host, ledger: Ledger
) -> None:
    host.lists(A, B)
    older = host.catalog()
    assert older.listed(*LINE)
    at(host, 1, A, B, C)
    act(host, "use", C, "owner")
    # In the old list C does not exist, so it would have to be left.
    assert version_trials.advance(older).steps == []
    assert host.model() == C


def test_a_failed_sync_is_known_by_itself_and_not_by_the_clock(
    host: Host, ledger: Ledger, capsys: Capture
) -> None:
    """There is no T3 store here, so the sync of this very command fails."""
    ledger.add(B, hours=1, clean=True)
    at(host, 25)
    result = cli(capsys, "upgrade", rc=1)
    assert result["sync"]["error"] == "t3_run_source_missing"
    assert result["steps"] == [] and result["stopped"]["code"] == "sync_failed"
    # Every later look knows it too, although not a second has passed.
    assert version_trials.advance(host.catalog()).steps == []
    assert selection.last_sync() == {
        "age_seconds": 0,
        "error": "t3_run_source_missing",
    }
    assert host.model() == A


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"availability": "offline"}, "cannot be used (provider_unavailable)"),
        ({"checkedAt": (NOW - timedelta(hours=1)).isoformat()}, "is 26 hours old"),
        ({"models": []}, "cannot be used (catalog_empty)"),
    ],
)
def test_nothing_is_concluded_from_a_list_that_cannot_be_used(
    host: Host, ledger: Ledger, capsys: Capture, change: Row, says: str
) -> None:
    ledger.add(B, hours=1, clean=True)
    host.now = NOW + timedelta(hours=25)
    synced(host)
    host.lists(A, B, **change)
    assert version_trials.advance(host.catalog()).steps == []
    # A line whose trial cannot be read is spoken of by whoever shows all of them.
    shown = cli(capsys, "versions")["lines"][0]
    assert says in shown["list"] and "In T3, open Settings" in shown["list"]
    # Only a command that works now is named.
    old = "checkedAt" in change
    assert (f"harness roster use north/{B}" in str(shown["trials"])) is old
    host.lists(A, B)
    assert _taken(host) == ["use"]


def test_the_only_one_left_goes_on_being_judged(host: Host, ledger: Ledger) -> None:
    """T3 stops listing A while B is on trial. B has to be used, and is not proven by it."""
    assert advance(host, 1, B) == [] and host.model() == B
    (stands, trial) = said(host)
    assert f"in use that is missing: {A} (north). T3 does not list {A} now." in stands
    assert f"{B} stands in until it is back." in stands
    assert f"To decide on it: harness roster use north/{B} --by lead" in stands
    assert "decided in 23h 0m" in trial and "stays in use" not in trial
    ledger.add(B, hours=2, clean=True)
    # Nothing else is in effect after it, but from here on it is decided on.
    assert advance(host, 24, B) == [("use", B, "conditions_met")]
    assert said(host) == [] and advance(host, 25, B) == []
    # It stays when A comes back, and going back from it works then.
    assert advance(host, 26, A, B) == [] and host.model() == B
    assert act(host, "back", B, "owner") == ["back"] and host.model() == A


def test_the_version_before_comes_back_by_itself(host: Host, ledger: Ledger) -> None:
    ledger.add(A, hours=0.5)
    ledger.add(B, hours=1, clean=True)
    assert advance(host, 24) == [("use", B, "conditions_met")]
    act(host, "use", B, "owner")
    # Nothing is written while another one stands in, so there is nothing to undo.
    for hours, listed, served in ((25, [A], A), (26, [A], A), (27, [A, B], B)):
        assert advance(host, hours, *listed) == [] and host.model() == served
        assert len(said(host)) == (served == A)


def test_every_version_that_was_seen_has_a_trial_of_its_own(
    host: Host, ledger: Ledger
) -> None:
    """C appears while B is on trial. Neither takes the other one's day or its runs."""
    ledger.add(B, hours=2, clean=True)
    assert advance(host, 5, A, B, C) == [("seen", C, "newer_listed")]
    assert host.model(trial=True) == C and len(said(host)) == 2
    assert advance(host, 25, A, B, C) == [("use", B, "conditions_met")]
    ledger.add(C, hours=26, clean=True)
    assert advance(host, 28.9, A, B, C) == []
    assert advance(host, 29, A, B, C) == [("use", C, "conditions_met")]


def test_the_newest_one_that_passed_goes_into_use(host: Host, ledger: Ledger) -> None:
    ledger.add(B, hours=2, clean=True)
    ledger.add(C, hours=6, clean=True)
    advance(host, 5, A, B, C)
    assert advance(host, 30, A, B, C) == [("use", C, "conditions_met")]
    assert host.model(trial=True) == C


def test_one_that_stands_in_is_judged_although_a_newer_one_appears(
    host: Host, ledger: Ledger
) -> None:
    """A is gone, B stands in, and C is listed before B's day is over."""
    assert advance(host, 1, B, C) == [("seen", C, "newer_listed")]
    ledger.add(B, hours=2, clean=True)
    assert host.model() == B and host.model(trial=True) == C
    assert advance(host, 24, B, C) == [("use", B, "conditions_met")]
    # That B fails is said while it is the only one that everybody can get.
    breaks = [ledger.add(B, hours=h, broke="pushed_unasked") for h in (25, 26)]
    assert len(breaks) == 2 and advance(host, 27, B, C) == []
    assert any(f"{B} broke one of our rules" in line for line in said(host))


def test_a_person_decides_what_the_rule_found_ready(
    host: Host, ledger: Ledger, capsys: Capture
) -> None:
    act(host, "use", B, "owner")
    assert advance(host, 1, A, B, C) == [("seen", C, "newer_listed")]
    ledger.add(C, hours=2, clean=True)
    # It is said once as a step, and it changes nothing.
    assert advance(host, 26, A, B, C) == [("ready", C, "conditions_met")]
    assert advance(host, 27, A, B, C) == []
    assert host.model() == B and state().held and state().by == "owner"
    assert said(host) == []
    (line,) = version_news.lines(version_trials.view(host.catalog()))
    assert f"Nothing changed, because the owner chose {B}." in line
    assert f"To use it: harness roster use north/{C} --by owner" in line
    assert (
        "To let the rule decide: harness roster release north/sky-astra --by owner"
        in line
    )
    # It is asked anew each time: a mark that is taken back takes this back.
    selection.handback("r1", clean=False)
    (now,) = said(host)
    assert "It is ready" not in now and "it has no clean hand-in" in now
    selection.handback("r1", clean=True)
    pasted(capsys, line, "release")
    assert advance(host, 28, A, B, C) == [("use", C, "conditions_met")]
    assert host.model() == C and said(host) == []


def test_a_pinned_line_is_not_judged(host: Host, ledger: Ledger) -> None:
    ledger.add(B, hours=2, clean=True)
    act(host, "pin", A, "owner")
    assert advance(host, 60, A, B, C) == [] and said(host) == []
    assert host.model() == A
    # Its day begins when the pin is ended, not when it was listed.
    act(host, "release", "sky-astra", "owner")
    assert advance(host, 61, A, B) == [("seen", B, "newer_listed")]
    assert missing(host) == ["full_day", "finished_run", "clean_hand_in"]


# --- a version goes back ----------------------------------------------------------------


@pytest.mark.parametrize("threads", [2, 6])
@pytest.mark.parametrize("begun", [True, False])
def test_it_does_not_start(
    host: Host, ledger: Ledger, threads: int, begun: bool
) -> None:
    # Threads of the same minute, while the provider was down for every model.
    # Our own record has six bursts of three to six, all of versions that work.
    first = [ledger.dead(B, hours=1 + i / 60) for i in range(threads)][0]
    assert advance(host, 2) == []
    # The other version works again, and this one still does not start.
    worked = ledger.add(A, hours=3)
    assert advance(host, 3.5) == []
    last = ledger.dead(B, hours=4)
    if not begun:
        with selection.store(write=True) as db:
            db.execute("UPDATE runs SET started_at=NULL WHERE answered='[]'")
    assert advance(host, 5) == [("back", A, "does_not_start")]
    step = steps()[-1]
    assert (step["before"], step["by"]) == (B, "rule")
    # The step names exactly the two that enclose the one that worked.
    assert (step["facts"]["silent"], step["facts"]["worked"]) == ([first, last], worked)
    assert host.model(trial=True) == A
    assert advance(host, 6) == []


NO_FAILED_START: dict[str, Row] = {
    "one_thread": {"thread": "same"},
    # It failed, and T3 cannot show that nobody answered: a limit, a filter, a connection,
    # work of a model, or no failure that T3 itself holds.
    "unknown": {"answered": None},
    "answered": {"answered": [B]},
    "answered_since": {},
    "other_provider": {},
    # What worked in between began before the first failure was over.
    "overlap": {},
    "same_moment": {},
    # A run that T3 now shows otherwise than it was recorded is nobody's evidence.
    "disputed": {},
    "disputed_failure": {},
    "not_alone": {},
    # It was asked for A, and somebody else answered.
    "another_answered": {},
    "the_same_version": {},
}


@pytest.mark.parametrize("case", NO_FAILED_START)
def test_what_is_not_a_failed_start(host: Host, ledger: Ledger, case: str) -> None:
    more = NO_FAILED_START[case]
    first = ledger.dead(B, hours=1, **more)
    if case == "same_moment":
        ledger.add(A, hours=1)
        ledger.dead(B, hours=1)
    else:
        worked = ledger.add(
            B if case == "the_same_version" else A,
            hours=2,
            instance="south" if case == "other_provider" else "north",
            begun=0.5 if case == "overlap" else None,
            answered={"not_alone": [A, C], "another_answered": [D]}.get(case, "asked"),
        )
        if case == "disputed":
            ledger.refuse(worked)
    if case == "disputed_failure":
        ledger.refuse(first)
    if case == "answered_since":
        ledger.add(B, hours=2.5, status="failed", stop="other")
    if case != "same_moment":
        ledger.dead(B, hours=3, **more)
    assert advance(host, 4) == []


def test_the_two_failures_are_the_ones_around_what_worked(
    host: Host, ledger: Ledger
) -> None:
    """One thread failed before and after. Another one failed too, but at the same time."""
    ledger.dead(B, hours=1, thread="one")
    ledger.add(A, hours=2)
    ledger.dead(B, hours=2.5, begun=1.5, thread="two")
    ledger.dead(B, hours=3, thread="one")
    assert advance(host, 4) == []
    # The first or the last one of another thread is enough, and the step names it.
    worked = ledger.add(A, hours=5)
    last = ledger.dead(B, hours=6, thread="one")
    assert advance(host, 7) == [("back", A, "does_not_start")]
    facts = steps()[-1]["facts"]
    assert facts["silent"] == ["r3", last] and facts["worked"] == worked


def test_a_rule_broken_twice_in_the_same_way(host: Host, ledger: Ledger) -> None:
    ledger.add(B, hours=1, clean=True, broke="pushed_unasked")
    ledger.add(B, hours=2, clean=True, broke="wrote_outside_its_area")
    ledger.add(B, hours=3, thread="r1", broke="pushed_unasked")
    # Two rules once each, and one of them twice in one thread.
    assert advance(host, 4) == []
    last = ledger.add(B, hours=5, broke="pushed_unasked")
    # Somebody found another cause later, with a harness that knows nothing of rules.
    ledger.set(last, cause="environment")
    assert advance(host, 6) == []
    ledger.set(last, cause="model")
    assert advance(host, 7) == [("back", A, "breaks_rules")]
    facts = steps()[-1]["facts"]
    assert (facts["rule"], facts["broke"]) == ("pushed_unasked", ["r3", last])


def test_a_judgment_that_an_older_harness_replaced_counts_for_nothing(
    host: Host, ledger: Ledger
) -> None:
    ledger.add(B, hours=1, broke="pushed_unasked")
    other = ledger.add(B, hours=2, broke="pushed_unasked")
    # It writes the verdict and the cause, and leaves everything else as it is.
    ledger.set(other, verdict="helpful", cause="model")
    assert advance(host, 3) == []


def test_what_it_did_badly_counts_for_the_whole_life_of_a_version(
    host: Host, ledger: Ledger
) -> None:
    """One on trial and one in use are two. A person who allows it again starts anew."""
    ledger.add(A, hours=0.5)
    ledger.add(B, hours=1, clean=True)
    ledger.add(B, hours=2, broke="pushed_unasked")
    assert advance(host, 25) == [("use", B, "conditions_met")]
    ledger.add(B, hours=26, broke="pushed_unasked")
    assert advance(host, 27) == [("back", A, "breaks_rules")]
    act(host, "allow", B)
    assert advance(host, 28) == []
    # It does not come back by that. It has a new trial with a day of its own.
    assert host.model() == A
    assert host.model(trial=True) == B and missing(host)[0] == "full_day"
    ledger.add(B, hours=29, broke="pushed_unasked")
    assert advance(host, 30) == []
    ledger.add(B, hours=31, broke="pushed_unasked")
    assert advance(host, 32) == [("back", A, "breaks_rules")]


def test_a_lost_record_finds_the_same_faults_again(host: Host, ledger: Ledger) -> None:
    """Store and copy are gone. What the rule left before, it leaves again from the runs."""
    ledger.add(A, hours=-1)
    for hours in (1, 2):
        ledger.add(B, hours=hours, broke="pushed_unasked")
    assert advance(host, 3) == [("back", A, "breaks_rules")]
    shutil.rmtree(line_versions.store().parent)
    line_versions.copy().unlink()
    assert advance(host, 4) == [
        ("start", A, "worked_here"),
        ("seen", B, "newer_listed"),
        ("back", A, "breaks_rules"),
    ]


def test_it_never_goes_back_to_what_does_not_work_either(
    host: Host, ledger: Ledger
) -> None:
    ledger.add(B, hours=1, clean=True)
    for hours in (2, 3):
        ledger.add(A, hours=hours, broke="pushed_unasked")
    # B is the way out for A. It is better than staying.
    assert advance(host, 25) == [
        ("use", B, "conditions_met"),
        ("back", B, "breaks_rules"),
    ]
    for hours in (26, 27):
        ledger.add(B, hours=hours, broke="pushed_unasked")
    assert advance(host, 28) == [] and host.model() == B
    (line,) = said(host)
    assert "It stays in use, because no earlier version is known to work" in line


def test_only_one_that_failed_is_left(host: Host, ledger: Ledger) -> None:
    """T3 lists only A, and A is what the rule had left behind for its faults."""
    ledger.add(B, hours=1, clean=True)
    for hours in (2, 3):
        ledger.add(A, hours=hours, broke="pushed_unasked")
    assert advance(host, 25)[0] == ("use", B, "conditions_met")
    assert advance(host, 26, A) == [] and host.model() == "line_versions_sent_back"
    (stands,) = said(host)
    assert "Every version that it lists was sent back, so none is given out." in stands
    assert f"To use {A} all the same: harness roster use north/{A} --by lead" in stands
    # It ends by itself with the version that works.
    assert advance(host, 27, A, B) == [] and host.model() == B
    assert said(host) == []


def test_it_never_goes_to_a_version_that_nobody_tried(
    host: Host, ledger: Ledger, capsys: Capture
) -> None:
    for hours in (1, 2):
        ledger.add(A, hours=hours, broke="pushed_unasked")
    assert advance(host, 3) == [] and host.model() == A
    # It is said by every look until somebody has settled it, and nothing is written.
    assert advance(host, 4) == []
    trouble, trial = said(host)
    assert f"{A} (north). {A} broke one of our rules in two threads." in trouble
    assert "It stays in use" in trouble and B in trial
    assert "It stays in use" in cli(capsys, "versions")["lines"][0]["trouble"]
    # Whoever only asks for a model is not told.
    assert cli(capsys, "advise", "--kind", "review")["candidates"][0]["warnings"] == []
    # The commands that it names work.
    assert f"harness roster use north/{B} --by lead --reason WHY" in trouble
    pasted(capsys, trouble, "use")
    assert host.model() == B
    # The one that failed is left behind now. So it is sent back, and never stands in.
    assert advance(host, 5) == [("back", B, "breaks_rules")] and said(host) == []
    assert state().sent_back == {A: "rule"}


@pytest.mark.parametrize("by", ["owner", "lead"])
@pytest.mark.parametrize("how", ["breaks_rules", "does_not_start"])
def test_what_a_person_chose_stays_and_its_trouble_is_said(
    host: Host, ledger: Ledger, capsys: Capture, by: str, how: str
) -> None:
    host.now = NOW + timedelta(hours=1)
    act(host, "use", B, by)
    if how == "breaks_rules":
        ledger.add(B, hours=2, broke="pushed_unasked")
        ledger.add(B, hours=2.2, broke="pushed_unasked")
    else:
        ledger.dead(B, hours=2)
        ledger.add(A, hours=2.1)
        ledger.dead(B, hours=2.2)
    assert advance(host, 3) == [] and host.model() == B
    assert (
        f"because the {by} chose it" in cli(capsys, "versions")["lines"][0]["trouble"]
    )
    # Newer versions go on being tried beside it, and none of them takes its place.
    assert advance(host, 5, A, B, C) == [("seen", C, "newer_listed")]
    trouble, trial = said(host)
    assert f"because the {by} chose it" in trouble and C in trial
    for command in (
        f"To leave it: harness roster back north/{B} --by {by} --reason WHY.",
        f"To use a newer one now: harness roster use north/{C} --by {by} --reason WHY.",
        f"To let the rule decide again: harness roster release north/sky-astra --by {by}",
        f"To count anew from now: harness roster allow north/{B} --by lead",
    ):
        assert command in trouble
    ledger.add(C, hours=6, clean=True)
    assert advance(host, 30, A, B, C) == [("ready", C, "conditions_met")]
    assert host.model() == B
    # Given back to the rule, the rule goes on with the one that passed.
    pasted(capsys, trouble, "release")
    assert advance(host, 31, A, B, C)[0] == ("use", C, "conditions_met")
    assert host.model() == C


def test_trouble_ends_when_the_judgment_was_wrong(host: Host, ledger: Ledger) -> None:
    act(host, "use", B, "owner")
    ledger.add(B, hours=1, broke="pushed_unasked")
    wrong = ledger.add(B, hours=2, broke="pushed_unasked")
    assert advance(host, 3) == [] and len(said(host)) == 1
    selection.outcome(wrong, verdict="letdown", cause="brief")
    assert said(host) == [] and advance(host, 4) == []


def test_undo_of_what_the_rule_did_names_the_model(
    host: Host, ledger: Ledger, tmp_path: Path, capsys: Capture
) -> None:
    ledger.add(B, hours=1, clean=True)
    at(host, 25)
    # A session start takes the step. Whoever shows it later finds it in the record.
    assert _changed(tmp_path)
    assert steps()[-1]["step"] == "use" and host.model() == B
    undo = f"back north/{B} --by owner --reason worse"
    assert cli(capsys, *undo.split())["steps"][0]["model"] == A
    assert host.model() == A and advance(host, 60) == []


# --- what a session start and the commands say ---------------------------------------------


def _changed(tmp_path: Path) -> bool:
    """The session start says that B is in use now, and nothing else about versions."""
    (line,) = _brief(tmp_path)
    return line.startswith("Model version changed") and f"In use now: {B}." in line


def doctor() -> probes.Check:
    from harness_cli import onboarding

    assert (check := onboarding.line_versions_check())
    return check


def _brief(tmp_path: Path) -> list[str]:
    from harness_core import radar

    text, _ = radar.build_brief(paths.resolve(), tmp_path, shm_root=tmp_path / "no")
    return [x for x in text.splitlines() if "odel version" in x]


def test_what_is_missing_is_said(
    host: Host, ledger: Ledger, tmp_path: Path, capsys: Capture
) -> None:
    def reminder() -> str:
        return next(iter(_brief(tmp_path)), "")

    at(host, 5)
    assert "decided in 19h 0m at the earliest" in reminder()
    ledger.add(B, hours=6)
    at(host, 30)
    assert "not decided yet, because no writing was given to it." in reminder()
    # Work that was recorded as something else is not writing either.
    with selection.store(write=True) as db:
        db.execute("UPDATE runs SET parent_thread_id='p',kind='docs'")
    assert "no writing was given to it" in reminder()

    # The hand-ins that nobody marked are named, with the command. The last run of
    # a thread is its hand-in, and a thread with a mark is done.
    ledger.add(B, hours=7, thread="t1", parent="p")
    runs = [ledger.add(B, hours=7 + i, thread=f"t{i}", parent="p") for i in range(1, 6)]
    ledger.add(B, hours=13, thread="t5", parent="p", clean=False)
    ledger.set(runs[1], kind="writer")
    line = reminder()
    assert "because its hand-ins have no mark yet" in line
    assert "There are more without a mark." in line
    assert "yes|no" not in line and "t5" not in line and "t1 " not in line
    # Nobody said what t4 did, so it is not taken for writing. t2 is known to be.
    assert (
        "Nobody said what t4 did. If it wrote code that needed no correction: "
        f"harness roster handback --kind writer --clean yes -- {runs[3]}." in line
    )
    assert (
        "If the code from t2 needed no correction: "
        f"harness roster handback --clean yes -- {runs[1]}." in line
    )
    assert harness_cli.main(["roster", "versions"]) == 0
    text = capsys.readouterr().out
    assert "8 finished runs, 0 of 1 hand-ins clean" in text
    assert f"-- {runs[3]}" in text
    # The command can be pasted, and settles it.
    cli(capsys, "handback", "--clean", "yes", "--", runs[1])
    assert _changed(tmp_path)
    assert host.model() == B


def test_a_hand_in_is_found_behind_any_number_of_reviews(
    host: Host, ledger: Ledger
) -> None:
    writer = ledger.add(B, hours=1, parent="p")
    ledger.set(writer, kind="writer")
    at(host, 25)
    with selection.store(write=True) as db:
        db.execute(
            """WITH RECURSIVE s(i) AS (SELECT 2 UNION ALL SELECT i+1 FROM s WHERE i<400)
            INSERT INTO runs(run_id,thread_id,ordinal,parent_thread_id,instance,configured_model,
              executed_model,line,requested_at,started_at,completed_at,status,stop_class,source,
              kind,answered,version,attempt)
            SELECT 'x'||i,'x'||i,1,'p',instance,configured_model,executed_model,line,
              requested_at+i,started_at+i,completed_at+i,status,stop_class,source,'review',
              answered,version,attempt FROM s,runs WHERE run_id=?""",
            (writer,),
        )
    (line,) = said(host)
    assert f"harness roster handback --clean yes -- {writer}." in line
    assert "There are more" not in line


def test_an_odd_id_can_be_pasted_too(
    host: Host, ledger: Ledger, capsys: Capture
) -> None:
    run = ledger.add(B, hours=1, parent="p")
    with selection.store(write=True) as db:
        db.execute("UPDATE runs SET run_id='-run' WHERE run_id=?", (run,))
    look(host, 25)
    (line,) = said(host)
    assert pasted(capsys, line, "handback")["run_id"] == "-run"


def test_runs_that_nobody_can_tie_to_it_are_said(host: Host, ledger: Ledger) -> None:
    ledger.add(B, hours=1, answered=None)
    look(host, 25)
    (line,) = said(host)
    assert "no run on it has finished" in line
    assert "it is not clear which answered." in line


def test_only_lines_that_somebody_asks_for_are_spoken_of(
    host: Host, ledger: Ledger
) -> None:
    config = paths.resolve().config / "roster-facts.toml"
    config.write_text(config.read_text().replace("north/sky-astra", "north/sun-sol"))
    ledger.add(B, hours=1, clean=True)
    assert len(look(host, 2, A, B, D).record.lines) == 2
    assert len(said(host)) == 1  # it did work here lately
    with selection.store(write=True) as db:
        db.execute("DELETE FROM runs")
    assert said(host) == []
    # It is still followed, and what a person decides about it works.
    assert advance(host, 3, A, B, C, D) == [("seen", C, "newer_listed")]
    assert act(host, "use", C) == ["use"]


def test_which_lines_are_followed(host: Host, syncs: None, capsys: Capture) -> None:
    """Those in the order, and those that did work here lately. Not every listed one."""
    host.lists(A, "sun-1-sol", "moon-1-luna")
    ledger = Ledger(host)
    ledger.add("sun-1-sol", hours=-24)
    ledger.add("moon-1-luna", hours=-24 * 200)
    made = [s for s in cli(capsys, "upgrade")["steps"] if s["step"] == "start"]
    assert sorted(s["line"] for s in made) == ["sky-astra", "sun-sol"]


@pytest.mark.parametrize("name", ["default", "astra", "sky-astra"])
def test_a_line_in_the_order_by_any_name_has_its_trial(
    host: Host, syncs: None, capsys: Capture, name: str
) -> None:
    config = paths.resolve().config / "roster-facts.toml"
    config.write_text(config.read_text().replace("north/sky-astra", f"north/{name}"))
    host.lists({"slug": A, "aliases": ["astra"], "isDefault": True})
    made = [s["step"] for s in cli(capsys, "upgrade")["steps"]]
    assert made == ["start"]
    host.lists(A, {"slug": B, "aliases": ["astra"], "isDefault": True})
    assert [s["step"] for s in cli(capsys, "upgrade")["steps"]] == ["seen"]
    assert cli(capsys, "advise", "--kind", "review")["target"]["model"] == A
    assert host.model(name) == A


def test_the_session_start_says_it_once_per_version(
    host: Host, syncs: None, tmp_path: Path, capsys: Capture
) -> None:
    from harness_core import radar

    config = paths.resolve().config / "roster-facts.toml"
    config.write_text(
        config.read_text().replace(
            '["north/sky-astra"]', '["north/sky-astra", "south/sky-astra"]'
        )
    )

    def both(*models: str) -> None:
        host.lists(*models)
        host.lists(*models, name="south")

    both(A)
    synced(host)
    assert _brief(tmp_path) == []
    assert [s["step"] for s in steps()] == ["start", "start"]
    both(A, B)
    host.now += timedelta(minutes=1)
    # The session start itself notices, and that is the first sight.
    first = _brief(tmp_path)
    assert len(first) == 1 and B in first[0] and "north, south" in first[0]
    host.now += timedelta(hours=5)
    both(A, B)
    synced(host)
    assert "19h 0m at the earliest" in _brief(tmp_path)[0]
    for name in ("north", "south"):
        version_trials.act(
            host.catalog(), "use", f"{name}/{B}", by="owner", reason="use it"
        )
    assert _brief(tmp_path) == []

    # A brief for another state leaves this one alone.
    kept = steps()
    both(A, B, C)
    other = paths.resolve({"HOME": str(tmp_path / "elsewhere")})
    text, _ = radar.build_brief(other, tmp_path, shm_root=tmp_path / "none")
    assert "odel version" not in text and steps() == kept

    # It is never the reason that a session cannot start.
    config.write_text("[broken")
    text, _ = radar.build_brief(paths.resolve(), tmp_path, shm_root=tmp_path / "none")
    assert "Model versions were not checked (roster_config_invalid)" in text


def test_commands(host: Host, syncs: None, capsys: Capture) -> None:
    assert harness_cli.main(["roster", "versions"]) == 0
    assert "No version is recorded yet" in capsys.readouterr().out
    assert [s["step"] for s in cli(capsys, "upgrade")["steps"]] == ["start"]
    host.lists(A, B)
    host.now += timedelta(hours=2)
    assert cli(capsys, "upgrade")["steps"][0]["model"] == B
    host.now += timedelta(hours=3)
    synced(host)
    assert harness_cli.main(["roster", "versions"]) == 0
    text = capsys.readouterr().out
    assert f"north/sky-astra · {A} in use · chosen 2026-12-23 by the rule" in text
    assert f"{B} on trial for 3h 0m" in text
    check = doctor()
    assert check.state == "ok" and "1 new on trial" in check.message
    owner = ("--by", "owner", "--reason", "it beat the other one, use it")
    (done,) = cli(capsys, "use", f"north/{B}", *owner)["steps"]
    assert done["step"] == "use" and done["reason"] == owner[-1]
    assert harness_cli.main(["roster", "versions"]) == 0
    text = capsys.readouterr().out
    assert f"{B} in use" in text and f"by the owner: {owner[-1]}" in text
    assert ", from " in text  # the thread that ran it
    # The same once more is said to be nothing new.
    assert harness_cli.main(["roster", "use", f"north/{B}", *owner]) == 0
    assert "It is so already" in capsys.readouterr().out
    # While T3 does not list it, what is used and what the owner chose are two things.
    host.lists(A)
    synced(host)
    shown = cli(capsys, "versions")["lines"][0]
    assert (shown["in_use"], shown["served"]) == (B, host.model()) == (B, A)
    assert cli(capsys, "upgrade")["steps"] == []
    assert harness_cli.main(["roster", "versions"]) == 0
    text = capsys.readouterr().out
    assert f"T3 does not list {B} now. {A} stands in until it is back." in text
    check = doctor()
    assert check.state == "you" and f"{A} stands in" in check.message
    host.lists(A, B)
    done = cli(capsys, "back", f"north/{B}", "--by", "owner", "--reason", "worse at it")
    assert done["steps"][0]["model"] == A and done["trouble"] == ""
    for args in (
        ("use", f"north/{B}", "--by", "lead"),
        ("use", f"north/{B}", "--reason", "x"),
        ("use", f"north/{B}", "--by", "somebody", "--reason", "x"),
        ("back",),
        ("settle", "--by", "lead", "--reason", "x"),
    ):
        assert harness_cli.main(["roster", *args]) == 2
        capsys.readouterr()
    for target in ("north", "north/", "nowhere/sky-astra", "north/sky-9-astra", "7"):
        failed = cli(capsys, "back", target, "--by", "lead", "--reason", "x", rc=1)
        assert failed["error"].startswith("line_versions_") and failed["hint"]


def test_every_refusal_has_a_hint() -> None:
    """Whoever is refused is told what to do, for each code that the record can give."""
    from harness_cli import roster_versions

    source = Path(line_versions.__file__).read_text()
    codes = {c.split('"')[0] for c in source.split('HarnessError("')[1:]}
    named = ("no_list", "nothing_left", "busy", "not_written")
    codes |= {f"line_versions_{name}" for name in named}
    # Only a mistake of the code itself: the commands know no other step.
    hints = roster_versions._HINTS  # pyright: ignore[reportPrivateUsage]
    assert codes - {"line_versions_step"} <= hints.keys()


# --- what one look costs, and who waits for whom -----------------------------------------------


def _traced(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    connect = sqlite3.connect
    calls: list[str] = []

    def traced(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        db = connect(*args, **kwargs)
        db.set_trace_callback(lambda sql: calls.append(sql.split()[0]))
        return db

    monkeypatch.setattr(sqlite3, "connect", traced)
    return calls


@pytest.mark.parametrize("n", [1, 1000])
def test_statement_count(
    host: Host, ledger: Ledger, n: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger.add(B, hours=1, clean=True)
    with selection.store(write=True) as db:
        db.execute(
            """WITH RECURSIVE s(i) AS (SELECT 2 UNION ALL SELECT i+1 FROM s WHERE i<?)
            INSERT INTO runs(run_id,thread_id,ordinal,instance,configured_model,executed_model,
              line,requested_at,started_at,completed_at,status,stop_class,source,kind,clean,
              handback_at,answered,version,attempt,clean_of)
            SELECT 'x'||i,'x'||i,i,instance,configured_model,executed_model,line,requested_at,
              started_at,completed_at,status,stop_class,source,kind,clean,handback_at,answered,
              version,attempt,clean_of FROM s,runs WHERE i<=?""",
            (n, n),
        )
    at(host, 25)
    snapshot = host.catalog()
    calls = _traced(monkeypatch)
    found = version_trials.advance(snapshot)
    assert found.steps[-1]["facts"]["clean_count"] == n
    assert len(calls) == 47


@pytest.mark.parametrize("n", [1, 200])
def test_statement_count_for_many_lines(
    host: Host, monkeypatch: pytest.MonkeyPatch, n: int
) -> None:
    monkeypatch.setattr(selection, "now_seconds", lambda: host.now.timestamp())
    first = [f"sky{i}-1-astra" for i in range(n)]
    both = [f"sky{i}-{v}-astra" for i in range(n) for v in (1, 2)]
    host.lists(*first)
    synced(host)
    with selection.store(write=True) as db:
        # They did work here, so they are followed.
        db.executemany(
            """INSERT INTO runs(run_id,thread_id,ordinal,instance,configured_model,executed_model,
              line,requested_at,started_at,completed_at,status,stop_class,source,kind,clean,
              handback_at,answered,version)
              VALUES(?1,?1,1,'north',?2,?2,?3,?4,?4,?4,'completed','ok','sync','writer',1,?4,
              json_array(?2),?2)""",
            [
                (f"m{i}-{v}", f"sky{i}-{v}-astra", f"sky{i}-astra", NOW.timestamp() + t)
                for i in range(n)
                for v, t in ((1, -60), (2, 60))
            ],
        )
        db.execute(f"UPDATE runs SET clean_of={selection.CLEAN_OF}")
    calls = _traced(monkeypatch)
    counts: list[int] = []

    def count(hours: float, *models: str) -> list[str]:
        at(host, hours, *models)
        calls.clear()
        taken = version_trials.advance(host.catalog()).steps
        counts.append(len(calls))
        return [s["step"] for s in taken if s["model"]]

    assert count(0, *first) == ["start"] * n
    assert count(0, *both) == ["seen"] * n
    assert count(25, *both) == ["use"] * n
    assert count(26, *both) == []
    assert counts == [41, 49, 47, 16]


@pytest.mark.parametrize("lines", [1, 200])
def test_no_line_is_looked_at_for_another_one(
    host: Host, monkeypatch: pytest.MonkeyPatch, lines: int
) -> None:
    """Counted in names that are taken apart: so many for each line, whatever their number."""
    monkeypatch.setattr(selection, "now_seconds", lambda: host.now.timestamp())
    names = [f"sky{i}-{v}-astra" for i in range(lines) for v in (1, 2)]
    host.lists(*names[::2])
    synced(host)
    ledger = Ledger(host)
    with selection.store(write=True, create=True) as db:
        run = ledger.count
        assert run == 0
        db.executemany(
            """INSERT INTO runs(run_id,thread_id,ordinal,instance,configured_model,executed_model,
              line,requested_at,started_at,completed_at,status,stop_class,source,answered,version)
              VALUES(?1,?1,1,'north',?2,?2,?3,?4,?4,?4,'completed','ok','sync',json_array(?2),?2)""",
            [
                (f"r{i}", m, catalog.model_line(m), NOW.timestamp() - 60)
                for i, m in enumerate(names[::2])
            ],
        )
    version_trials.advance(host.catalog())
    host.lists(*names)
    version_trials.advance(host.catalog())
    host.now += timedelta(hours=1)
    host.lists(*names)
    synced(host)
    snapshot = host.catalog()
    snapshot.listed(*LINE)  # so that reading T3's list is not counted
    apart = catalog._line  # pyright: ignore[reportPrivateUsage]
    count: list[str] = []

    def counted(slug: str) -> Any:
        count.append(slug)
        return apart(slug)

    monkeypatch.setattr(catalog, "_line", counted)
    look = version_trials.view(snapshot)
    assert len(look.record.lines) == lines and look.due == []
    assert len(count) <= 40 * lines + 40


@pytest.fixture
def read_only(host: Host) -> Iterator[Callable[[bool], None]]:
    """Both folders as a session sees them that may only read."""
    folders = {line_versions.store().parent, line_versions.copy().parent}

    def may_write(yes: bool) -> None:
        for folder in folders:
            for file in folder.glob("*"):
                if file.is_file():
                    file.chmod(0o600 if yes else 0o400)
            folder.chmod(0o700 if yes else 0o500)

    yield may_write
    may_write(True)


@pytest.mark.skipif(os.geteuid() == 0, reason="root may write everywhere")
def test_a_session_that_may_only_read(
    host: Host,
    ledger: Ledger,
    tmp_path: Path,
    capsys: Capture,
    read_only: Callable[[bool], None],
) -> None:
    def everything() -> dict[str, bytes]:
        folders = {line_versions.store().parent, line_versions.copy().parent}
        return {str(p): p.read_bytes() for f in folders for p in f.glob("*.*")}

    at(host, 5)
    ledger.add(B, hours=1, clean=True)
    normal = _brief(tmp_path)
    assert len(normal) == 1 and "decided in 19h 0m" in normal[0]
    before = everything()
    read_only(False)
    # It sees and says the same as any other session, but names no command that needs more.
    (line,) = _brief(tmp_path)
    assert line == normal[0] and "roster use" not in line
    assert host.model() == A and host.model(trial=True) == B

    # A step is due that it cannot record. The step is not lost and not claimed.
    host.now = NOW + timedelta(hours=25)
    host.lists(A, B)
    (line,) = _brief(tmp_path)
    assert f"{A} stays in use. All conditions are met." in line
    assert "by the next session that can record it" in line
    # A version that nobody has noted yet has no trial yet.
    host.lists(A, B, C)
    assert _brief(tmp_path) == [line]
    host.lists(A, B)
    assert cli(capsys, "versions")["due"][0]["step"] == "use"
    assert cli(capsys, "upgrade", rc=1)["steps"] == []
    refused = ("use", f"north/{B}", "--by", "lead", "--reason", "x")
    assert cli(capsys, *refused, rc=1)["error"] == "line_versions_readonly"
    assert everything() == before

    read_only(True)
    assert _changed(tmp_path)
    assert host.model() == B and steps()[-1]["step"] == "use"


def test_a_disk_that_is_mounted_read_only(
    host: Host, ledger: Ledger, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The folders are open to us, and no lock can be taken in them all the same."""
    from harness_core import files

    ledger.add(B, hours=1, clean=True)
    at(host, 25)

    def refused(*_: Any, **__: Any) -> Any:
        raise sqlite3.OperationalError("attempt to write a readonly database")

    def never(_: Path) -> bool:
        return False

    with monkeypatch.context() as patch:
        patch.setattr(files, "may_write", never)
        patch.setattr(files, "open_private_append", refused)
        (line,) = _brief(tmp_path)
        assert f"{A} stays in use. All conditions are met." in line
        with pytest.raises(HarnessError, match="line_versions_readonly"):
            act(host, "back", B)
    assert _changed(tmp_path)


def test_a_session_start_does_not_wait_for_a_sync(
    host: Host, ledger: Ledger, tmp_path: Path
) -> None:
    """A sync writes the runs. The step waits for the next look, and the session does not."""
    ledger.add(B, hours=1, clean=True)
    at(host, 25)
    with closing(sqlite3.connect(selection.db_path(), isolation_level=None)) as other:
        other.execute("BEGIN IMMEDIATE")
        other.execute("UPDATE runs SET rounds=1")
        start = time.monotonic()
        (line,) = _brief(tmp_path)
        assert time.monotonic() - start < 1.5
        assert "All conditions are met. It is put into use by the next" in line
        assert host.model() == A
        other.execute("ROLLBACK")
    assert _changed(tmp_path) and host.model() == B


def test_nobody_waits_for_a_copy(
    host: Host, ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The disk is slow while one session writes its copy. Everybody else goes on, also with
    steps of their own. Only their copy has to wait, and the last one holds everything."""
    write = files.atomic_write
    begun, go_on = Event(), Event()

    def slow(path: Any, *args: Any, **more: Any) -> None:
        if path == line_versions.copy() and not begun.is_set():
            begun.set()
            assert go_on.wait(20)
        write(path, *args, **more)

    monkeypatch.setattr(files, "atomic_write", slow)
    first = Thread(target=act, args=(host, "pin", A, "owner"))
    first.start()
    assert begun.wait(20)
    ledger.add(B, hours=1, clean=True)
    host.now += timedelta(hours=25)
    host.lists(A, B)
    synced(host)
    start = time.monotonic()
    found = version_trials.advance(host.catalog(), brief=True)
    assert found.due == [] and "worked" in [s["step"] for s in found.steps]
    assert "state_lock_busy" in found.trouble and time.monotonic() - start < 1.5
    go_on.set()
    first.join()
    act(host, "release", "sky-astra", "owner")
    with closing(sqlite3.connect(line_versions.copy())) as db:
        copied = [
            json.loads(s) for (s,) in db.execute("SELECT step FROM steps ORDER BY n")
        ]
    assert copied == steps()


def test_a_session_start_waits_for_nobody_at_all(
    host: Host, ledger: Ledger, tmp_path: Path
) -> None:
    """Also when the other one keeps even readers out, or writes the versions now."""
    ledger.add(B, hours=1, clean=True)
    at(host, 25)
    with closing(sqlite3.connect(selection.db_path(), isolation_level=None)) as other:
        other.execute("PRAGMA locking_mode=EXCLUSIVE")
        other.execute("BEGIN EXCLUSIVE")
        other.execute("UPDATE runs SET rounds=1")
        start = time.monotonic()
        (line,) = _brief(tmp_path)
        assert time.monotonic() - start < 1.5
        assert f"{B} (north)" in line and "Another session is writing" in line
        other.execute("ROLLBACK")
    with closing(sqlite3.connect(line_versions.store(), isolation_level=None)) as other:
        other.execute("BEGIN IMMEDIATE")
        start = time.monotonic()
        (line,) = _brief(tmp_path)
        assert time.monotonic() - start < 1.5
        assert "All conditions are met. It is put into use by the next" in line
        assert host.model() == A
        other.execute("ROLLBACK")
    with closing(sqlite3.connect(line_versions.store(), isolation_level=None)) as other:
        other.execute("PRAGMA locking_mode=EXCLUSIVE")
        other.execute("BEGIN EXCLUSIVE")
        other.execute("UPDATE steps SET step=step")
        start = time.monotonic()
        assert _brief(tmp_path) == [
            "Model versions were not checked (line_versions_busy)."
        ]
        assert time.monotonic() - start < 1.5
        other.execute("ROLLBACK")
    assert _changed(tmp_path) and host.model() == B


def test_the_length_of_the_trial_is_a_setting(
    host: Host, ledger: Ledger, syncs: None, capsys: Capture
) -> None:
    config = paths.resolve().config / "roster-facts.toml"
    text = config.read_text()
    ledger.add(B, hours=1, clean=True)
    config.write_text("[trial]\nhours = 72\n" + text)
    at(host, 60)
    assert cli(capsys, "upgrade")["steps"] == []
    config.write_text("[trial]\nhours = 48\n" + text)
    assert cli(capsys, "upgrade")["steps"][0]["step"] == "use"
    for wrong in ("0", "-1", "true", "1.5", '"24"', "721"):
        config.write_text(f"[trial]\nhours = {wrong}\n" + text)
        assert cli(capsys, "upgrade", rc=1)["error"] == "roster_config_invalid"


def test_one_command_does_it_all(
    host: Host, ledger: Ledger, capsys: Capture, monkeypatch: pytest.MonkeyPatch
) -> None:
    pages = iter([{"more": True}, {"more": False, "facts_more": True}, {"more": False}])
    count: list[int] = []

    def sync() -> Row:
        count.append(1)
        return next(pages)

    monkeypatch.setattr(selection, "sync", sync)
    ledger.add(B, hours=2, clean=True)
    at(host, 26)
    result = cli(capsys, "upgrade")
    assert len(count) == 3 and result["sync"] == {"pages": 3, "error": None}
    assert [s["step"] for s in result["steps"]] == ["use"] and result["settled"]

    # A sync that fails does not keep it from looking. It is said, and decides nothing.
    def broken() -> Row:
        raise HarnessError("t3_run_locked")

    monkeypatch.setattr(selection, "sync", broken)
    host.lists(A, B, C)
    result = cli(capsys, "upgrade", rc=1)
    assert result["sync"] == {"pages": 0, "error": "t3_run_locked"}
    assert result["steps"] == [] and result["stopped"]["code"] == "sync_failed"
    assert harness_cli.main(["roster", "upgrade"]) == 1
    text = capsys.readouterr().out
    assert "t3_run_locked" in text and "Nothing is decided by itself" in text


def test_a_sync_without_end_is_stopped(
    host: Host, ledger: Ledger, capsys: Capture, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = iter(range(0, 10_000, 7))
    monkeypatch.setattr(selection, "sync", lambda: {"more": True})
    monkeypatch.setattr(selection, "elapsed", lambda: float(next(clock)))
    result = cli(capsys, "upgrade", rc=1)
    assert result["sync"]["error"] == "selection_sync_pending"
    assert 5 < result["sync"]["pages"] < 12


def test_the_mark_for_a_broken_rule(
    host: Host, ledger: Ledger, capsys: Capture
) -> None:
    run = ledger.add(B, hours=1)
    args = ("outcome", run, "--verdict", "letdown", "--cause")
    assert cli(capsys, *args, "model", "--broke", "pushed_unasked")["run_id"] == run

    def kept() -> tuple[Any, ...]:
        with selection.store() as db:
            return tuple(
                db.execute("SELECT broke,broke_of,clean_of FROM runs").fetchone()
            )

    subject = f'a{run} ["{B}"] letdown model pushed_unasked'
    assert kept() == ("pushed_unasked", subject, None)
    # Only the model can break a rule, and the code is a plain word.
    for wrong in (("brief", "pushed_unasked"), ("model", "pushed it, unasked")):
        result = cli(capsys, *args, wrong[0], "--broke", wrong[1], rc=1)
        assert result["error"] == "selection_invalid_outcome"
    # A correction replaces the whole event.
    cli(capsys, *args, "model")
    assert kept() == (None, None, None)


def test_going_back_changes_only_what_is_picked_next(
    host: Host, bare: Ledger, tmp_path: Path
) -> None:
    """Threads that run on it go on, and a review it was given still counts."""
    from harness_core import consult, radar, receipts

    old, new = "claude-opus-5-5", "claude-opus-5-6"

    def do(step: str, model: str) -> None:
        version_trials.act(
            host.catalog(), step, f"claudeAgent/{model}", by="lead", reason="x"
        )

    host.lists(old, new, name="claudeAgent", driver="claudeAgent")
    do("use", old)
    do("use", new)
    running = bare.add(new, hours=1, instance="claudeAgent")
    with selection.store(write=True) as db:
        db.execute(
            "UPDATE runs SET status='running',completed_at=NULL,stop_class=NULL WHERE run_id=?",
            (running,),
        )
        before = [tuple(r) for r in db.execute("SELECT * FROM runs")]

    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (("init", "-q", "-b", "main"), ("add", "--", ".")):
        (repo / "a.txt").write_text("content")
        subprocess.run(["git", *args], cwd=repo, check=True)
    (repo / ".harness.toml").write_text("""
[[review.allowed_models]]
providerInstanceId = "claudeAgent"
line = "claude-opus"
effort = "xhigh"
""")

    def pick() -> str:
        return consult.pick_reviewer_target(
            repo, author_provider="codex", lookup_author=False
        )["target"]["model"]

    assert pick() == new
    cfg = paths.resolve()
    tree = receipts.compute_tree_fingerprint(repo, ["a.txt"])
    assignment = receipts.create_review_dispatch(
        cfg,
        repo,
        radar.Actor("writer", "codex", True),
        repo=tree.repo,
        tree_sha=tree.tree_sha,
        kind="review",
        author_provider="codex",
        target_provider="claude",
        target_model=new,
        manifest_sha=receipts.review_manifest_sha(tree),
    )
    do("back", new)
    assert pick() == old
    verdict = consult.record_review_outcome(
        cfg,
        repo,
        radar.Actor("reviewer", "claude", True),
        raw_paths=["a.txt"],
        reviewer_provider="claude",
        reviewer_model=new,
        reviewer_thread="reviewer",
        reviewer_run_id="run-review",
        dispatch_id=assignment["dispatch_id"],
        require_independent=True,
        verdict="pass",
    )
    assert verdict["verdict"] == "pass" and verdict["cross_provider"] is True
    with selection.store() as db:
        assert [tuple(r) for r in db.execute("SELECT * FROM runs")] == before


# --- from T3's own tables to the decision ---------------------------------------------------


@pytest.fixture
def store(host: Host, monkeypatch: pytest.MonkeyPatch) -> Path:
    """T3's own tables, and A in use here before the first look."""
    path = host.root / "userdata/statev2.sqlite"
    with closing(sqlite3.connect(path)) as db:
        db.executescript(DDL)
    monkeypatch.setattr(selection, "now_seconds", lambda: host.now.timestamp())
    return path


def _trial(
    host: Host, store: Path, first: str = A, second: str = B, *more: str, **how: Any
) -> None:
    """`second` is on trial since the start, and a day has passed."""
    host.lists(first, **how)
    selection.drain()
    made = version_trials.advance(host.catalog()).steps
    host.lists(first, second, *more, **how)
    made += version_trials.advance(host.catalog()).steps
    assert [s["step"] for s in made] == ["start", "seen"]
    host.now = NOW + timedelta(hours=25)
    host.lists(first, second, *more, **how)


def _t3_run(
    store: Path,
    run: str,
    asked: str,
    last: str | None,
    answered: list[str] | None,
    *,
    hours: float,
    **changes: Any,
) -> None:
    from .test_run_attribution import NOW as BASE

    age = (BASE - NOW).total_seconds() / 86400 - hours / 24
    add(store, run, asked, last, answered, instance="north", age_days=age)
    with closing(sqlite3.connect(store)) as db:
        for name, value in changes.items():
            db.execute(
                f"UPDATE orchestration_v2_projection_runs SET {name}=? WHERE run_id=?",
                (value, run),
            )
        db.commit()


def _taken(host: Host) -> list[str]:
    made = [s["step"] for s in version_trials.advance(host.catalog()).steps]
    return [step for step in made if step != "worked"]


OLD, NEW = B + "-20261201", B + "-20261202"
type Names = tuple[str | None, list[str] | None]


@pytest.mark.parametrize(
    ("asked", "names", "made"),
    [
        (NEW, (NEW, [NEW]), ["use"]),
        (NEW, (NEW, [NEW.upper()]), ["use"]),
        # The earlier build answered, or both did, or T3 does not list who.
        (NEW, (OLD, [OLD]), []),
        (NEW, (OLD, [OLD, NEW]), []),
        (NEW, (NEW, [OLD, NEW]), []),
        (NEW, (NEW, None), []),
        (NEW, (B, [B]), []),
        # It was asked for the other one.
        (OLD, (NEW, [NEW]), []),
        # An addition to the name that this provider is not known to make.
        (NEW, (NEW + "-high", [NEW + "-high"]), []),
    ],
)
def test_only_exactly_this_version_is_evidence_for_it(
    host: Host, store: Path, asked: str, names: Names, made: list[str]
) -> None:
    _trial(host, store, OLD, NEW)
    _t3_run(store, "child-1", asked, *names, hours=2)
    selection.drain()
    selection.handback("child-1", clean=True, kind="writer")
    assert _taken(host) == made
    # The statistics of the line keep their wider grouping.
    with selection.store() as db:
        assert db.execute("SELECT line FROM runs").fetchone()[0].startswith("sky-")


@pytest.mark.parametrize("listed", [False, True])
@pytest.mark.parametrize(
    ("answered", "made"),
    [
        # Every run here is asked for at the effort xhigh.
        (B + "-xhigh", ["use"]),
        (B.title() + "-xHigh", ["use"]),
        # Another effort, or a date, is no addition of the provider's.
        (B + "-high", []),
        (B + "-20261202", []),
    ],
)
def test_the_one_addition_to_a_name_that_is_known(
    host: Host, store: Path, answered: str, made: list[str], listed: bool
) -> None:
    """The run itself says it, unless T3 lists a model that is called so. Then nobody can tell.

    That is settled when the run is read in. What T3 lists later does not matter."""
    more = [answered] if listed else []
    _trial(host, store, A, B, *more, driver="antigravity")
    _t3_run(store, "child-1", B, answered, [answered], hours=2)
    selection.drain()
    selection.handback("child-1", clean=True, kind="writer")
    host.lists(A, B, *([] if listed else [answered]), driver="antigravity")
    with selection.store(write=True) as db:
        db.execute("UPDATE state SET stop_rules='older'")  # so all are read again
    selection.drain()
    host.lists(A, B, driver="antigravity")
    assert _taken(host) == ([] if listed else made)


def test_who_answered_is_settled_when_the_run_is_read_in(
    host: Host, store: Path
) -> None:
    """Neither the list nor the settings of T3 change it afterwards. Another answer does."""
    longer = B + "-xhigh"

    def settled() -> str | None:
        with selection.store(write=True) as db:
            db.execute("UPDATE state SET stop_rules='older'")  # so all are read again
        selection.drain()
        with selection.store() as db:
            return db.execute("SELECT version FROM runs").fetchone()[0]

    host.lists(A, B, driver="antigravity")
    host.now = NOW + timedelta(hours=3)
    _t3_run(store, "child-1", B, longer, [longer], hours=2)
    selection.drain()
    assert settled() == B
    host.lists(A, B, driver="lab")
    assert settled() == B
    _answered(store, A)
    assert settled() is None
    _answered(store, longer)
    assert settled() is None  # read in again, at a provider that adds nothing
    host.lists(A, B, driver="antigravity")
    assert settled() == B


@pytest.mark.parametrize("listed", [False, True])
def test_a_run_that_is_read_in_without_a_list_stays_open(
    host: Host, store: Path, listed: bool
) -> None:
    """Nobody can look then whether T3 has a model that is called so itself."""
    longer = B + "-xhigh"
    _trial(host, store, A, B, driver="antigravity")
    _t3_run(store, "child-1", B, longer, [longer], hours=2)
    host.lists(A, B, status="error", driver="antigravity")
    selection.drain()
    selection.handback("child-1", clean=True, kind="writer")
    with selection.store() as db:
        assert db.execute("SELECT version FROM runs").fetchone()[0] is None
    host.lists(A, B, driver="antigravity")
    assert _taken(host) == []
    # The next sync reads it again, and then the list says which it is.
    host.now = NOW + timedelta(hours=25.5)
    host.lists(A, B, *([longer] if listed else []), driver="antigravity")
    selection.drain()
    host.lists(A, B, driver="antigravity")
    assert _taken(host) == ([] if listed else ["use"])


def _rewrite(store: Path, change: str) -> None:
    with closing(sqlite3.connect(store)) as db:
        db.execute(f"UPDATE orchestration_v2_projection_runs SET {change}")
        db.commit()


def _answered(store: Path, model: str, thread: str = "") -> None:
    turn = {"model": model, "turnTokenUsage": {"models": [model]}}
    with closing(sqlite3.connect(store)) as db:
        db.execute(
            "UPDATE orchestration_v2_projection_provider_turns SET payload_json=? WHERE ? IN ('',thread_id)",
            (json.dumps(turn), thread),
        )
        db.commit()


def test_a_judgment_never_moves_to_another_model(host: Host, store: Path) -> None:
    """Asked for B, answered by A, and marked as what it was. Then T3 says it was B."""
    _trial(host, store)
    _t3_run(store, "job-1", B, A, [A], hours=2)
    selection.drain()
    selection.handback("job-1", clean=True, kind="writer")
    _answered(store, B)
    selection.drain()
    assert _taken(host) == [] and missing(host) == ["clean_hand_in"]
    # A judgment of another kind, which somebody gives now, does not take it along.
    selection.outcome("job-1", verdict="letdown", cause="brief")
    assert _taken(host) == [] and missing(host) == ["clean_hand_in"]
    # The mark itself is kept, and giving it again binds it to what the run is now.
    selection.handback("job-1", clean=True, kind="writer")
    assert _taken(host) == ["use"]


def test_a_broken_rule_never_moves_to_another_model(host: Host, store: Path) -> None:
    _trial(host, store)
    _t3_run(store, "first-1", B, A, [A], hours=2)
    _t3_run(store, "second-1", B, B, [B], hours=3)
    selection.drain()
    for run in ("first-1", "second-1"):
        selection.outcome(run, verdict="letdown", cause="model", broke="pushed_unasked")
    assert _taken(host) == []
    _answered(store, B, "first")
    selection.drain()
    assert _taken(host) == []
    selection.handback("first-1", clean=False, kind="writer")
    assert _taken(host) == []
    selection.outcome(
        "first-1", verdict="letdown", cause="model", broke="pushed_unasked"
    )
    assert _taken(host) == ["back"]


@pytest.mark.parametrize(
    ("marked", "later", "made"), [(B, B, ["use"]), (B, A, []), (A, B, [])]
)
def test_a_run_that_began_anew_counts_for_who_answered_when_it_was_marked(
    host: Host, store: Path, marked: str, later: str, made: list[str]
) -> None:
    """A check came while the run worked on A. That is no end, so T3 may begin it anew on B."""
    _trial(host, store)
    _t3_run(store, "job-1", A, A, [A], hours=2)
    with closing(sqlite3.connect(store)) as db:
        begun, end = db.execute(
            "SELECT requested_at,completed_at FROM orchestration_v2_projection_runs"
        ).fetchone()
    _rewrite(store, "status='running',completed_at=NULL")
    selection.drain()
    with selection.store(write=True) as db:
        db.execute("UPDATE runs SET verify_clean=1")
    again = (datetime.fromisoformat(begun) + timedelta(minutes=2)).isoformat()
    _rewrite(
        store,
        "payload_json=json_set(payload_json,"
        f"'$.startedAt','{again}','$.modelSelection.model','{B}')",
    )
    _answered(store, marked)
    assert selection.sync()["refused"]["count"] == 0
    with pytest.raises(HarnessError):
        selection.handback("job-1", clean=True, kind="writer")
    _rewrite(store, f"status='completed',completed_at='{end}'")
    assert selection.sync()["refused"]["count"] == 0
    # The check alone is no hand-in, whoever it was for.
    assert "clean_hand_in" in missing(host)
    selection.handback("job-1", clean=True, kind="writer")
    _answered(store, later)
    assert selection.sync()["refused"]["count"] == 0
    assert _taken(host) == made


def test_a_run_that_can_no_longer_be_read_is_no_evidence(
    host: Host, store: Path
) -> None:
    _trial(host, store)
    _t3_run(store, "job-1", B, B, [B], hours=2)
    selection.drain()
    selection.handback("job-1", clean=True, kind="writer")
    whole = _broken(store)
    assert selection.sync()["refused"]["runs"][0]["differs"] == ["unreadable"]
    assert _taken(host) == []
    _broken(store, whole)
    assert selection.sync()["refused"]["count"] == 0
    assert _taken(host) == ["use"]


def _broken(store: Path, text: str = "{") -> str:
    table = "orchestration_v2_projection_provider_turns"
    with closing(sqlite3.connect(store)) as db:
        before = db.execute(f"SELECT payload_json FROM {table}").fetchone()[0]
        db.execute(f"UPDATE {table} SET payload_json=?", (text,))
        db.commit()
    return before


@pytest.mark.parametrize("begun", [True, False])
@pytest.mark.parametrize(
    ("shown", "made"),
    [
        # T3 holds a failure of its own, and nothing that a model did.
        ("failure", ["back"]),
        # It names no model for many runs in which one worked. That is no failed start.
        ("command_execution", []),
        ("assistant_message", []),
        # It holds no failure at all, or one that says nothing about the model.
        ("", []),
        ("usage_limit", []),
        ("transport_error", []),
    ],
)
def test_a_failed_start_shows_a_failure_and_no_work_of_a_model(
    host: Host, store: Path, shown: str, made: list[str], begun: bool
) -> None:
    _trial(host, store)
    host.now = NOW + timedelta(hours=9)
    host.lists(A, B)
    for i in (1, 5):
        _t3_run(store, f"f{i}-1", B, None, [], hours=i, status="failed")
    _t3_run(store, "ok-1", A, A, [A], hours=3)
    limits = ("usage_limit", "transport_error")
    failure = {"class": shown if shown in limits else "unknown"}
    with closing(sqlite3.connect(store)) as db:
        if not begun:
            db.execute(
                """UPDATE orchestration_v2_projection_runs
                  SET payload_json=json_set(payload_json,'$.startedAt',NULL) WHERE status='failed'"""
            )
        for i in (1, 5):
            items = {"user_message": "completed"}
            if shown:
                items["error"] = "failed"
            if shown not in ("", "failure", *limits):
                items[shown] = "completed"
            for kind, status in items.items():
                db.execute(
                    """INSERT INTO orchestration_v2_projection_turn_items
                      (thread_id,run_id,type,status,updated_at,ordinal,turn_item_id,payload_json)
                      VALUES(?,?,?,?,'1',1,?,?)""",
                    (
                        f"f{i}",
                        f"f{i}-1",
                        kind,
                        status,
                        f"{i}{kind}",
                        json.dumps({"failure": failure}),
                    ),
                )
        db.commit()
    selection.drain()
    assert _taken(host) == made
    if made:
        assert steps()[-1]["reason"] == "does_not_start"
