"""A version on trial goes into use, or back, by fixed conditions on recorded facts."""

import json
import os
import re
import shutil
import sqlite3
import subprocess
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event, Thread, current_thread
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
from harness_core.line_versions import Fact

from .test_line_versions import LINE, NOW, A, B, C, Host, cli, state
from .test_line_versions import host as host
from .test_run_attribution import DDL, add

type Row = dict[str, Any]
type Capture = pytest.CaptureFixture[str]
HOUR = 3600
D = "sun-1-sol"
DRAIN = selection.drain
REFUSED = """CREATE TABLE IF NOT EXISTS refused(
  run_id TEXT PRIMARY KEY,found_thread TEXT,found_ordinal INTEGER,
  differs TEXT NOT NULL,seen REAL) STRICT"""


def synced(host: Host, hours: float = 0, **changes: Any) -> None:
    """A sync that went well, `hours` ago. The ledger is as that sync leaves it."""
    at = host.now.timestamp() - hours * HOUR
    with selection.store(write=True, create=True) as db:
        for name, columns, where in selection.INDEXES:
            db.execute(f"CREATE INDEX IF NOT EXISTS {name} ON runs({columns}){where}")
        db.execute(REFUSED)
        db.execute("DELETE FROM state")
        db.execute(
            """INSERT INTO state(id,salt,host,floor,pending,synced,stop_rules)
              VALUES(1,x'00','h',0,0,?,?)""",
            (at, f"{t3_runs.run_rules_version()}:{at!r}"),
        )
        for name, value in changes.items():
            db.execute(f"UPDATE state SET {name}=?", (value,))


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

    def drop(self, run: str) -> None:
        """It is too old to be kept."""
        with selection.store(write=True) as db:
            db.execute("DELETE FROM runs WHERE run_id=?", (run,))

    def correct(self, run: str) -> None:
        """Whoever judged it takes that back: not clean, and no rule broken."""
        with selection.store(write=True) as db:
            row = db.execute("SELECT clean,broke FROM runs WHERE run_id=?", (run,))
            clean, broke = row.fetchone()
        if clean:
            selection.handback(run, clean=False)
        if broke:
            selection.outcome(run, verdict="partial", cause="brief")

    def unrefuse(self, run: str) -> None:
        with selection.store(write=True) as db:
            db.execute("DELETE FROM refused WHERE run_id=?", (run,))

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
    """A has worked here and passed. B is on trial since the start."""
    bare.add(A, hours=-1)
    assert advance(host, 0, A) == [("listed", A, ""), ("passed", A, "worked_here")]
    assert advance(host, 0, A, B) == [("listed", B, "")]
    long_ago()
    return bare


def long_ago() -> None:
    """The record of this machine did not begin just now. That would be said."""
    with closing(sqlite3.connect(line_versions.store())) as db:
        db.execute("UPDATE began SET at=at-10*86400")
        db.commit()


def at(host: Host, hours: float, *models: str | Row) -> None:
    """That hour, with a fresh list and a sync that has just gone well."""
    host.now = NOW + timedelta(hours=hours)
    host.lists(*(models or (A, B)))
    synced(host)


def look(host: Host, hours: float, *models: str | Row) -> version_trials.Look:
    at(host, hours, *models)
    return version_trials.advance(host.catalog())


def advance(host: Host, hours: float, *models: str | Row) -> list[tuple[str, str, str]]:
    """What a look found out and wrote down. A second one finds nothing more."""
    found = look(host, hours, *models)
    assert found.due == [] and found.record.notes() == []
    assert version_trials.advance(host.catalog()).changes == []
    return [(what, model, why) for _, model, what, why in found.changes]


def said(host: Host) -> list[str]:
    return version_trials.waiting(version_trials.view(host.catalog()))


def facts(host: Host, model: str = B) -> tuple[Fact | None, Fact | None]:
    version = state().versions[model]
    return version.passed, version.failed


def missing(host: Host, model: str = B) -> list[str]:
    look = version_trials.view(host.catalog())
    version = look.record.lines[LINE].versions[model]
    return version_trials.missing(version, look.of(LINE, model), look.plan.hours)


def breaks(ledger: Ledger, model: str, *hours: float) -> list[str]:
    return [ledger.add(model, hours=h, broke="pushed_unasked") for h in hours]


def pasted(cap: Capture, text: str, start: str) -> Row:
    """Run a command exactly as it was shown, up to the end of its sentence."""
    command = text[text.index(f"harness roster {start}") :].split(". ")[0].rstrip(".")
    return cli(cap, *command.split()[2:])


PASSED = [("passed", B, "trial")]
BROKE = [("failed", B, "breaks_rules")]


# --- how a line begins ------------------------------------------------------------------


def test_a_line_begins_with_what_worked_here_before(host: Host, bare: Ledger) -> None:
    """Not with a version that appeared a minute before the install."""
    run = bare.add(A, hours=-20)
    assert advance(host, 0, A, B) == [
        ("listed", A, ""),
        ("passed", A, "worked_here"),
        ("listed", B, ""),
    ]
    assert host.model() == A and host.model(trial=True) == B
    assert facts(host, A)[0] == Fact(
        NOW.timestamp(), "worked_here", ((run, "finished"),)
    )
    # What the newer one did before that is not its trial, whoever marks it later.
    bare.add(B, hours=-1, clean=True)
    assert advance(host, 25) == []
    assert missing(host) == ["finished_run", "clean_hand_in"]


@pytest.mark.parametrize("why", ["unfinished", "somebody_else", "broke_rules", "left"])
def test_what_did_not_work_here_is_no_beginning(
    host: Host, bare: Ledger, why: str
) -> None:
    bare.add(A, hours=-30)
    if why == "unfinished":
        bare.add(B, hours=-2, status="failed", stop="other")
    elif why == "somebody_else":
        bare.add(B, hours=-2, answered=[A])
    elif why == "broke_rules":
        breaks(bare, B, -3, -2)
    else:
        bare.add(B, hours=-2)
        host.lists(A, B)
        host.say("back", B, "owner")
    advance(host, 1, A, B)
    assert host.gives() == (A, "passed")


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
    assert found.stopped and says in version_trials.way_out(found.stopped)
    assert line_versions.load() == line_versions.Record() and said(host) == []
    assert host.model() == host.model(trial=True) == B
    synced(host)
    assert version_trials.advance(host.catalog()).changes and host.model() == A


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
        assert "Nothing is recorded yet" in capsys.readouterr().out
    elif first == "resolve":
        assert cli(capsys, "resolve", "north/sky-astra")["target"]["model"] == B
    elif first == "brief":
        assert _brief(tmp_path) == []
    made = [(f["what"], f["model"]) for f in cli(capsys, "upgrade")["found"]]
    assert made == [("listed", A), ("passed", A), ("listed", B)]
    assert host.model() == A and host.model(trial=True) == B


def _older(host: Host) -> None:
    """The runs without what this build adds."""
    with closing(sqlite3.connect(selection.db_path())) as db:
        for name, *_ in selection.INDEXES:
            db.execute(f"DROP INDEX {name}")
        for name in ("attempt", "answered", "version", "clean_of", "broke", "broke_of"):
            db.execute(f"ALTER TABLE runs DROP COLUMN {name}")
        db.execute("DROP TABLE refused")
        db.execute("UPDATE state SET stop_rules='older'")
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
    assert version_trials.advance(host.catalog()).changes == []
    # A person decides all the same, and hears that nobody could ask our runs.
    done = cli(capsys, "use", f"north/{B}", "--by", "lead", "--reason", "x")
    assert "Our own runs are not read in completely." in done["warning"]
    assert (done["in_use"], done["why"]) == (B, "chosen")


def test_a_record_that_begins_on_a_machine_with_runs_is_said(
    host: Host, bare: Ledger
) -> None:
    """If there was one before, what people decided in it is gone, and nobody would know."""
    bare.add(A, hours=-1)
    advance(host, 0, A)
    (line,) = said(host)
    assert (
        "on this machine began on 23 December, and there are runs from before" in line
    )
    at(host, 24 * 7 + 1, A)
    assert said(host) == []
    # It ends with the first decision of a person too.
    at(host, 1, A)
    assert len(said(host)) == 1
    host.say("use", A, "owner")
    assert said(host) == []


# --- a version passes ---------------------------------------------------------------------


def test_it_passes_after_a_full_day_on_facts(host: Host, ledger: Ledger) -> None:
    clean = ledger.add(B, hours=2, clean=True)
    ledger.add(B, hours=3, clean=False)
    last = ledger.add(B, hours=4)
    assert advance(host, 23.9) == [] and missing(host) == ["full_day"]
    assert advance(host, 24) == PASSED
    assert host.gives() == (B, "passed")
    # It names the runs that it rests on.
    shown = (last, "finished"), (clean, "clean")
    assert facts(host) == (Fact(host.now.timestamp(), "trial", shown), None)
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
    assert advance(host, 30) == ([] if lacks else PASSED)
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
    assert advance(host, 30) == [] and missing(host) == ["clean_hand_in"]
    # As it was, it counts again. Nothing about it was lost.
    ledger.set(run, answered=f'["{B}"]', attempt="a" + run, kind="writer")
    assert advance(host, 31) == PASSED
    # And what has passed by it falls with the same change.
    ledger.set(run, **change)
    assert advance(host, 32) == [("not passed", B, "corrected")]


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
    # The command that gives the mark looks at once, and says what it has changed.
    done = pasted(capsys, line, "handback")
    assert done["versions"] == f"north/{B}: it passed · its trial is done"
    assert host.gives() == (B, "passed")


def test_a_disputed_run_counts_for_nothing_and_stops_nothing(
    host: Host, ledger: Ledger
) -> None:
    ledger.refuse(ledger.add(B, hours=2, clean=True))
    # Not after a week either.
    assert advance(host, 24 * 8) == []
    assert missing(host) == ["finished_run", "clean_hand_in"]
    ledger.add(B, hours=24 * 8, clean=True)
    assert advance(host, 24 * 8 + 1) == PASSED


@pytest.mark.parametrize(("change", "says"), GATES)
def test_nothing_is_decided_from_runs_that_are_not_up_to_date(
    host: Host, ledger: Ledger, change: Row, says: str
) -> None:
    ledger.add(B, hours=2, clean=True)
    at(host, 30)
    synced(host, **change)
    found = version_trials.advance(host.catalog())
    assert found.changes == []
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
    assert found.changes == [] and found.stopped
    assert found.stopped["code"] == "sync_pending"
    assert host.model() == A


def test_a_correction_before_the_lock_counts(
    host: Host, ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = ledger.add(B, hours=1, clean=True)
    at(host, 25)
    write = line_versions.write

    def late(*args: Any, **more: Any) -> Any:
        selection.handback(run, clean=False)
        return write(*args, **more)

    monkeypatch.setattr(line_versions, "write", late)
    assert version_trials.advance(host.catalog()).changes == []
    assert host.model() == A


def test_a_mark_that_is_taken_back_while_another_session_looks(
    host: Host, ledger: Ledger, capsys: Capture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other one has read the mark and is about to write. Nobody stops the correction,
    and whoever makes it waits for that one and then looks again."""
    run = ledger.add(B, hours=1, clean=True)
    at(host, 25)
    last, written = version_evidence.read, line_versions.write
    beside: list[Thread] = []
    waits = Event()

    def looks(*args: Any) -> Any:
        found = last(*args)
        if beside and not waits.is_set() and current_thread() is not beside[0]:
            # Under the lock, and the runs have been read.
            beside[0].start()
            assert waits.wait(20)
        return found

    def write(*args: Any, **more: Any) -> Any:
        if beside and current_thread() is beside[0]:
            with selection.store() as db:
                assert db.execute("SELECT clean FROM runs WHERE run_id=?", (run,))
            waits.set()
        else:
            beside.append(Thread(target=correct))
        return written(*args, **more)

    def correct() -> None:
        done.append(cli(capsys, "handback", "--clean", "no", "--", run))

    done: list[Row] = []
    monkeypatch.setattr(version_evidence, "read", looks)
    monkeypatch.setattr(line_versions, "write", write)
    found = version_trials.advance(host.catalog())
    beside[0].join()
    assert [c.what for c in found.changes] == ["passed"]
    assert done[0]["versions"].startswith(f"north/{B}: it has not passed any more")
    assert host.gives() == (A, "passed")


def test_only_the_versions_are_locked_and_nothing_is_read_from_t3_meanwhile(
    host: Host, ledger: Ledger, capsys: Capture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """So no two sessions wait for each other, and nobody waits for a disk or a provider."""
    ledger.add(B, hours=1, clean=True)
    at(host, 25)
    connect, provider = sqlite3.connect, catalog._provider  # pyright: ignore[reportPrivateUsage]
    held: list[str] = []
    seen: set[str] = set()

    class Traced(sqlite3.Connection):
        name = ""

        def execute(self, sql: str, *args: Any) -> sqlite3.Cursor:
            found = super().execute(sql, *args)
            if sql == "BEGIN IMMEDIATE":
                seen.add("+".join([*held, self.name]))
                held.append(self.name)
            elif sql == "COMMIT" and self.name in held:
                held.remove(self.name)
            return found

        def close(self) -> None:
            if self.name in held:
                held.remove(self.name)
            super().close()

    def traced(name: Any, *args: Any, **more: Any) -> sqlite3.Connection:
        db: Any = connect(name, *args, **(more | {"factory": Traced}))
        for file, what in (("selection.", "runs"), ("versions.", "versions")):
            if file in str(name):
                db.name = what
        return db

    def listed(*args: Any) -> Any:
        seen.add("+".join([*held, "list"]))
        return provider(*args)

    monkeypatch.setattr(sqlite3, "connect", traced)
    monkeypatch.setattr(catalog, "_provider", listed)
    assert version_trials.advance(host.catalog()).changes
    host.say("back", B, "owner")
    host.say("allow", B, "owner")
    cli(capsys, "handback", "--clean", "no", "--", "r2")
    assert seen == {"list", "versions", "runs"} and held == []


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
    assert found.due == [] and found.record == found.then
    _brief(tmp_path)
    assert host.model() == A


def test_a_look_that_began_before_the_last_list_undoes_nothing(
    host: Host, ledger: Ledger
) -> None:
    host.lists(A, B)
    older = host.catalog()
    assert older.listed(*LINE)
    at(host, 1, A, B, C)
    host.say("use", C, "owner")
    # In the old list C does not exist. What is written comes from the new one.
    version_trials.advance(older)
    assert state().versions[C].offered == "yes" and host.model() == C


def test_a_failed_sync_is_known_by_itself_and_not_by_the_clock(
    host: Host, ledger: Ledger, capsys: Capture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """There is no T3 store here, so the sync of this very command fails."""
    ledger.add(B, hours=1, clean=True)
    at(host, 25)
    monkeypatch.setattr(selection, "drain", DRAIN)
    result = cli(capsys, "upgrade", rc=1)
    assert result["sync"]["error"] == "t3_run_source_missing"
    assert result["found"] == [] and result["stopped"]["code"] == "sync_failed"
    # Every later look knows it too, although not a second has passed.
    assert version_trials.advance(host.catalog()).changes == []
    assert selection.last_sync() == {"age_seconds": 0, "error": "t3_run_source_missing"}
    # A person decides all the same, and is told what nobody could ask.
    done = cli(capsys, "back", f"north/{B}", "--by", "lead", "--reason", "x")
    assert "Runs that are not read in yet were not asked." in done["warning"]
    assert "t3_run_source_missing" in done["warning"] and host.model() == A


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"availability": "offline"}, "cannot be used (provider_unavailable)"),
        ({"checkedAt": (NOW - timedelta(hours=1)).isoformat()}, "is 26 hours old"),
        ({"models": []}, "cannot be used (catalog_empty)"),
    ],
)
def test_a_list_that_cannot_be_used_stops_only_the_noticing(
    host: Host, ledger: Ledger, capsys: Capture, change: Row, says: str
) -> None:
    ledger.add(B, hours=1, clean=True)
    at(host, 25)
    host.lists(A, B, C, **change)
    # What is known goes on being judged, by the last list that could be read. One that is
    # only old can be read.
    old = "checkedAt" in change
    new = [("listed", C, "")] if old else []
    found = version_trials.advance(host.catalog()).changes
    assert [(c.what, c.model, c.why) for c in found] == PASSED + new
    # Whoever shows all of them says what is wrong, and so does the doctor.
    shown = cli(capsys, "versions")["lines"][0]
    assert says in shown["list"] and "In T3, open Settings" in shown["list"]
    check = doctor()
    assert check.state == "you" and says in check.message
    assert "Until then no new version is noticed." in check.message
    host.lists(A, B, C)
    assert host.model() == B
    found = version_trials.advance(host.catalog()).changes
    assert [c.model for c in found] == ([] if old else [C])


def test_every_version_that_was_seen_has_a_trial_of_its_own(
    host: Host, ledger: Ledger
) -> None:
    """C appears while B is on trial. Neither takes the other one's day or its runs."""
    ledger.add(B, hours=2, clean=True)
    assert advance(host, 5, A, B, C) == [("listed", C, "")]
    assert host.model(trial=True) == C and len(said(host)) == 2
    assert advance(host, 25, A, B, C) == PASSED
    ledger.add(C, hours=26, clean=True)
    assert advance(host, 28.9, A, B, C) == [] and host.model() == B
    assert advance(host, 29, A, B, C) == [("passed", C, "trial")]
    assert host.model() == C


# --- a version fails ----------------------------------------------------------------------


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
    assert advance(host, 5) == [("failed", B, "does_not_start")]
    # It names exactly the two that enclose the one that worked.
    shown = (first, "silent"), (last, "silent"), (worked, "other")
    assert facts(host) == (None, Fact(host.now.timestamp(), "does_not_start", shown))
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
    # Nobody could tell who answered when it was read in.
    "unclear": {},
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
        if case == "unclear":
            ledger.set(worked, version="")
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
    other = ledger.dead(B, hours=2.5, begun=1.5, thread="two")
    ledger.dead(B, hours=3, thread="one")
    assert advance(host, 4) == []
    # The first or the last one of another thread is enough, and it is named.
    worked = ledger.add(A, hours=5)
    last = ledger.dead(B, hours=6, thread="one")
    assert advance(host, 7) == [("failed", B, "does_not_start")]
    _, failed = facts(host)
    assert failed and [run for run, _ in failed.runs] == [other, last, worked]


def test_a_rule_broken_twice_in_the_same_way(host: Host, ledger: Ledger) -> None:
    ledger.add(B, hours=1, clean=True, broke="pushed_unasked", thread="one")
    ledger.add(B, hours=2, clean=True, broke="wrote_outside_its_area")
    again = ledger.add(B, hours=3, thread="one", broke="pushed_unasked")
    # Two rules once each, and one of them twice in one thread.
    assert advance(host, 4) == []
    last = ledger.add(B, hours=5, broke="pushed_unasked")
    # Somebody found another cause later, with a harness that knows nothing of rules.
    ledger.set(last, cause="environment")
    assert advance(host, 6) == []
    ledger.set(last, cause="model")
    assert advance(host, 7) == BROKE
    _, failed = facts(host)
    shown = (again, "broke pushed_unasked"), (last, "broke pushed_unasked")
    assert failed and failed.runs == shown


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
    ledger.add(B, hours=1, clean=True)
    breaks(ledger, B, 2)
    assert advance(host, 25) == PASSED
    breaks(ledger, B, 26)
    assert advance(host, 27) == BROKE and host.model() == A
    # That it had passed is another matter, and stays on record.
    assert facts(host)[0]
    host.say("allow", B)
    # It does not come back by that. It has a new trial with a day of its own.
    assert facts(host) == (None, None) and host.model() == A
    assert host.model(trial=True) == B
    assert missing(host) == ["full_day", "finished_run", "clean_hand_in"]
    breaks(ledger, B, 29)
    assert advance(host, 30) == []
    breaks(ledger, B, 31)
    assert advance(host, 32) == BROKE


def test_a_lost_record_finds_the_same_faults_again(host: Host, ledger: Ledger) -> None:
    breaks(ledger, B, 1, 2)
    assert advance(host, 3) == BROKE
    shutil.rmtree(line_versions.store().parent)
    assert set(advance(host, 4)) == {
        ("listed", A, ""),
        ("passed", A, "worked_here"),
        ("listed", B, ""),
        # It did finish what it was given. That is one fact, and what it broke is the other.
        ("passed", B, "worked_here"),
        *BROKE,
    }
    assert host.gives() == (A, "passed")


def test_only_one_that_failed_is_left(
    host: Host, ledger: Ledger, capsys: Capture
) -> None:
    """It is given out, because something has to answer, and that is said each time."""
    breaks(ledger, A, 1, 2)
    assert advance(host, 3, A) == [("failed", A, "breaks_rules")]
    assert host.gives() == (A, "failed")
    for hour in (3, 30):
        at(host, hour, A)
        (line, *_) = said(host)
        assert (
            f"{A} is used, although it broke the rule pushed_unasked in two threads, "
            "because every other version that T3 lists failed too or was left." in line
        )
    # Nothing newer is there, and leaving it would leave nothing.
    assert "roster use" not in line and "roster back" not in line
    pasted(capsys, line, "allow")
    assert said(host) == [] and host.gives() == (A, "untried")


@pytest.mark.parametrize("by", ["owner", "lead"])
@pytest.mark.parametrize("how", ["breaks_rules", "does_not_start"])
def test_what_a_person_chose_stays_and_its_trouble_is_said(
    host: Host, ledger: Ledger, capsys: Capture, by: str, how: str
) -> None:
    at(host, 1)
    host.say("use", B, by)
    if how == "breaks_rules":
        breaks(ledger, B, 2, 2.2)
    else:
        ledger.dead(B, hours=2)
        ledger.add(A, hours=2.1)
        ledger.dead(B, hours=2.2)
    assert advance(host, 3) == [("failed", B, how)] and host.model() == B
    shown = cli(capsys, "versions")["lines"][0]
    assert f"because the {by} chose it" in shown["trouble"]
    # Newer versions go on being tried beside it, and none of them takes its place.
    assert advance(host, 5, A, B, C) == [("listed", C, "")]
    trouble, trial = said(host)
    assert f"because the {by} chose it" in trouble and C in trial
    for command in (
        f"To leave it: harness roster back north/{B} --by {by} --reason WHY.",
        f"To use a newer one now: harness roster use north/{C} --by {by} --reason WHY.",
        f"To let the rule decide again: harness roster release north/sky-astra --by {by}",
        f"To try it anew: harness roster allow north/{B} --by {by}",
    ):
        assert command in trouble
    ledger.add(C, hours=6, clean=True)
    assert advance(host, 30, A, B, C) == [("passed", C, "trial")]
    assert host.model() == B
    # Given back to the rule, the one that passed answers at once.
    pasted(capsys, trouble, "release")
    assert host.gives() == (C, "passed")


def test_trouble_ends_when_the_judgment_was_wrong(
    host: Host, ledger: Ledger, capsys: Capture
) -> None:
    host.say("use", B, "owner")
    wrong, _ = breaks(ledger, B, 1, 2)
    assert advance(host, 3) == BROKE and len(said(host)) == 1
    args = ("--verdict", "letdown", "--cause", "brief")
    done = cli(capsys, "outcome", wrong, *args)
    assert done["versions"].startswith(f"north/{B}: it has not failed any more")
    assert said(host) == [] and facts(host) == (None, None)


@pytest.mark.parametrize(
    ("change", "says"), [*GATES, ({"failed": "t3_run_locked"}, "")]
)
def test_a_word_judges_nothing_from_runs_that_we_call_unreadable(
    host: Host, ledger: Ledger, change: Row, says: str
) -> None:
    """B meets every condition, one of the two failures of A was corrected, and C has just
    failed. None of that is known for sure, and the word itself counts."""
    wrong, _ = breaks(ledger, A, 1, 2)
    advance(host, 3, A, B, C)
    ledger.add(B, hours=4, clean=True)
    ledger.correct(wrong)
    breaks(ledger, C, 5, 6)
    at(host, 30, A, B, C, "sky-1.4-astra")
    if "failed" in change:
        selection._record_failure(  # pyright: ignore[reportPrivateUsage]
            "t3_run_locked", host.now.timestamp()
        )
    else:
        synced(host, **change)
    before = state().versions
    done = host.say("back", B, "owner")
    assert "Runs that are not read in yet were not asked." in done.trouble
    assert says in done.trouble and state().left.keys() == {B}
    # Runs that are only old may show a new failure, so that nobody lands on it.
    old = "failed" in change or change.get("hours") == 25
    assert [(c.what, c.model) for c in done.found] == ([("failed", C)] if old else [])
    after = state().versions
    assert after.keys() == before.keys()
    assert after[A] == before[A] and after[B] == before[B]
    assert after[C] == replace(before[C], failed=after[C].failed)
    # Once they are read in, all of it is found.
    synced(host)
    with selection.store(write=True) as db:
        db.execute("DROP TABLE IF EXISTS sync_failure")
    found = {(c.what, c.model) for c in version_trials.advance(host.catalog()).changes}
    assert ("not failed", A) in found and ("listed", "sky-1.4-astra") in found


@pytest.mark.parametrize(
    ("change", "fails", "says"),
    [
        ({"pending": 1}, True, "not read in completely, and the last sync failed (x)"),
        (
            {"pending": 1, "hours": 25},
            False,
            "not read in completely, for 25h 0m now.",
        ),
        # As the build before this one left it, without the new index.
        ({"stop_rules": "2", "hours": 25}, False, "completely, for 25h 0m now."),
        (
            {"stop_rules": "2"},
            True,
            "not read in completely, and the last sync failed (x)",
        ),
        ({"hours": -1}, True, "lies in the future"),
    ],
)
def test_what_makes_the_runs_unreadable_comes_before_what_makes_them_old(
    host: Host, ledger: Ledger, change: Row, fails: bool, says: str
) -> None:
    """A page that is missing can hold the correction of what looks like a failure."""
    breaks(ledger, B, 1, 2)
    at(host, 30, A, B, C)
    synced(host, **change)
    if "stop_rules" in change:
        with selection.store(write=True) as db:
            db.execute("DROP INDEX silent")
    if fails:
        selection._record_failure(  # pyright: ignore[reportPrivateUsage]
            "x", host.now.timestamp() + 7200
        )
    before = state().versions
    done = host.say("back", C)
    assert done.found == [] and state().versions == before
    assert done.trouble.startswith("Runs that are not read in yet were not asked.")
    assert says in done.trouble


@pytest.mark.parametrize("first", ["judged", "not judged"])
def test_a_word_before_the_runs_are_read_in_does_not_use_up_the_first_look(
    host: Host, bare: Ledger, first: str
) -> None:
    """A has worked here for long. The owner says something before anybody could see that."""
    bare.add(A, hours=-20)
    at(host, 0, A, B)
    if first == "not judged":
        synced(host, pending=1)
    host.say("use", B, "owner")
    advance(host, 1, A, B)
    assert facts(host, A)[0]
    host.say("release", "sky-astra", "owner")
    assert host.gives() == (A, "passed")


def test_what_is_allowed_although_it_has_not_failed_any_more(
    host: Host, ledger: Ledger, capsys: Capture
) -> None:
    """Somebody runs a command from before a run was corrected."""
    wrong, _ = breaks(ledger, B, 1, 2)
    assert advance(host, 3) == BROKE
    (line,) = version_news.lines(version_trials.view(host.catalog()))
    ledger.correct(wrong)
    args = line[line.index("harness roster allow") :].split(". ")[0].split()[1:]
    assert harness_cli.main(args) == 0
    told = capsys.readouterr().out
    assert f"north/{B}: it has not failed any more · a run was corrected" in told
    assert "It is so already. Nothing was decided anew." in told
    assert facts(host) == (None, None) and state().words == ()


def test_a_judgment_before_the_first_look_begins_no_record(
    host: Host, bare: Ledger, capsys: Capture
) -> None:
    """Else that the record begins on a machine with runs is forgotten a week too early."""
    run = bare.add(A, hours=-1, kind="writer", clean=True)
    synced(host, hours=25)
    cli(capsys, "handback", "--clean", "no", "--", run)
    assert not line_versions.store().exists()


def test_what_is_allowed_while_nobody_can_ask_the_runs_is_forgiven(
    host: Host, ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The clock is behind the failures too, so the time of the word alone forgives nothing."""
    breaks(ledger, B, 5, 6)
    assert advance(host, 7) == BROKE
    host.now = NOW + timedelta(hours=4)
    host.lists(A, B)
    with closing(sqlite3.connect(selection.db_path(), isolation_level=None)) as other:
        other.execute("PRAGMA locking_mode=EXCLUSIVE")
        other.execute("BEGIN EXCLUSIVE")
        other.execute("UPDATE runs SET rounds=1")
        told = host.say("allow", B)
        assert "Our own runs could not be asked (selection_locked)" in told.trouble
        other.execute("ROLLBACK")
    assert advance(host, 8) == [] and facts(host) == (None, None)


def test_a_fact_that_loses_a_run_and_has_another_keeps_its_date(
    host: Host, ledger: Ledger
) -> None:
    first = ledger.add(B, hours=1, clean=True)
    second = ledger.add(B, hours=2, clean=True)
    assert advance(host, 24) == PASSED
    passed, _ = facts(host)
    assert passed and (first, "clean") in passed.runs
    at(host, 24 * 11)
    ledger.correct(first)
    assert (
        advance(host, 24 * 11) == [] and version_news.lines(look(host, 24 * 11)) == []
    )
    now, _ = facts(host)
    assert now and (now.at, now.why) == (passed.at, "trial")
    assert (second, "clean") in now.runs


@pytest.mark.parametrize("while_", ["judged", "no list", "old list", "old sync"])
def test_a_person_does_not_land_on_one_that_failed(
    host: Host, ledger: Ledger, while_: str
) -> None:
    """B has passed, and it has failed since the last look. Then a person leaves C, also
    while the rule itself decides nothing."""
    ledger.add(B, hours=1, clean=True)
    assert advance(host, 25, A, B, C) == [*PASSED, ("listed", C, "")]
    host.say("use", C)
    assert facts(host)[0]
    breaks(ledger, B, 26, 27)
    at(host, 28, A, B, C)
    if while_ == "no list":
        (host.root / "caches/north.json").write_text("{")
    elif while_ != "judged":
        host.now += timedelta(days=3)
        synced(host) if while_ == "old list" else host.lists(A, B, C)
    told = host.say("back", C)
    assert [c.what for c in told.found] == ["failed"]
    assert bool(told.trouble) == (while_ == "old sync")
    assert facts(host)[1] and state().answer(None) == (A, "passed")


# --- what a session start and the commands say ---------------------------------------------


def _passed(tmp_path: Path) -> bool:
    """The session start says that B has passed and is used, and nothing else about versions."""
    (line,) = _brief(tmp_path)
    return line.startswith("Model version that passed") and f"In use now: {B}." in line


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
        db.execute(
            "UPDATE runs SET parent_thread_id='p',kind='docs' WHERE version=?", (B,)
        )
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
    assert f"-- {runs[3]}" in capsys.readouterr().out
    # The command can be pasted, and settles it.
    cli(capsys, "handback", "--clean", "yes", "--", runs[1])
    assert _passed(tmp_path)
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


def test_a_mark_without_the_kind_of_work_settles_nothing(
    host: Host, ledger: Ledger, capsys: Capture
) -> None:
    """Nobody said that it was writing, so it is no hand-in of code, and it is still named."""
    run = ledger.add(B, hours=2, parent="p")
    at(host, 25)
    assert cli(capsys, "handback", "--clean", "yes", "--", run)["versions"] == ""
    (line,) = said(host)
    assert "its hand-ins have no mark yet" in line and "roster advise" not in line
    done = pasted(capsys, line, "handback --kind writer")
    assert done["versions"] == f"north/{B}: it passed · its trial is done"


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
    assert len(said(host)) == 1  # it did work here
    with selection.store(write=True) as db:
        db.execute("DELETE FROM runs")
    assert len(said(host)) == 1  # and that is on record
    with closing(sqlite3.connect(line_versions.store())) as db:
        db.execute(
            "UPDATE versions SET passed_at=NULL,passed_why=NULL,passed_runs=NULL"
        )
        db.commit()
    assert said(host) == []
    # It is still looked at, and what a person decides about it works.
    assert advance(host, 3, A, B, C) == [("listed", C, "")]
    host.say("use", C)
    assert host.model() == C


def test_which_lines_are_followed(host: Host, bare: Ledger) -> None:
    """Those in the order, those with any run here, also one that nobody answered, and those
    that a person said something about. Not every one that T3 lists."""
    moon = "moon-1-luna"
    host.lists(A, "sun-1-sol", moon, "star-1-nova")
    bare.dead("sun-1-sol", hours=-24 * 100)
    host.say("pin", moon)
    version_trials.advance(host.catalog())
    lines = {line for _, line in line_versions.load().lines}
    assert lines == {"sky-astra", "sun-sol", "moon-luna"}


def spoken(host: Host) -> str:
    """All that a session start says, and the doctor."""
    look = version_trials.view(host.catalog())
    start = [*version_news.lines(look), *version_trials.waiting(look)]
    return " ".join([*start, "| doctor:", doctor().message])


SUN, SUN2 = "sun-1-sol", "sun-2-sol"


@pytest.mark.parametrize("runs", [True, False])
def test_a_line_with_a_word_or_a_run_of_ours_stays_followed(
    host: Host, bare: Ledger, runs: bool
) -> None:
    """In each of the moments in which it matters. It is in nobody's preferences."""
    if runs:
        bare.add(SUN, hours=-1)
    host.lists(A, SUN)
    host.say("use", SUN, "owner")
    version_trials.advance(host.catalog())
    # T3 retires what the owner chose, and nothing of the newer one has run here.
    at(host, 1, A, SUN2)
    version_trials.advance(host.catalog())
    says = f"T3 does not list {SUN}, which the owner chose. {SUN2} is used until"
    assert spoken(host).count(says) == 2
    # It lists nothing of that line any more.
    at(host, 2, A)
    assert spoken(host).count(f"T3 does not list {SUN}, which the owner chose.") == 2
    # Every version is left, so each launch is refused.
    at(host, 3, A, SUN, SUN2)
    host.say("back", SUN, "owner")
    host.lists(A, SUN)
    assert host.model("sun-sol") == "line_versions_all_left"
    assert spoken(host).count("A person left every version of sun-sol") == 2


@pytest.mark.parametrize("gone", ["list", "runs"])
def test_what_cannot_be_read_never_looks_like_nothing_to_report(
    host: Host, bare: Ledger, gone: str
) -> None:
    bare.add(SUN, hours=-1)
    at(host, 0, A, SUN)
    version_trials.advance(host.catalog())
    host.say("use", SUN, "owner")
    breaks(bare, SUN, 1, 2)
    at(host, 3, A, SUN, SUN2)
    version_trials.advance(host.catalog())
    failing = f"{SUN} is used, although it broke the rule pushed_unasked in two threads"
    assert spoken(host).count(failing) == 2
    assert f"New model version on trial: north/{SUN2}. {SUN} stays in use." in spoken(
        host
    )
    if gone == "list":
        host.lists(A, SUN, SUN2, status="error")
        why = "T3's list for north cannot be used (provider_unavailable)."
    else:
        selection.db_path().write_bytes(b"{" * 5000)
        why = "The record of our own runs cannot be read"
    now = spoken(host)
    assert now.count(failing) == 2 and now.count(why) == 2
    assert f"New model version on trial: north/{SUN2}. {SUN} stays in use." in now
    # Nobody is sent to a command that cannot work now.
    assert gone == "runs" or "roster advise" not in now


def test_a_line_with_no_more_than_a_run_does_not_vanish_with_the_runs(
    host: Host, bare: Ledger
) -> None:
    """It has no fact and no word. Only the runs say that it is followed."""
    bare.add(SUN, hours=-1, status="interrupted")
    assert advance(host, 0, A, SUN) == [("listed", A, ""), ("listed", SUN, "")]
    at(host, 1, A, SUN, SUN2)
    version_trials.advance(host.catalog())
    trial = f"New model version on trial: north/{SUN2}. {SUN} stays in use."
    assert trial in " ".join(said(host))
    selection.db_path().write_bytes(b"{" * 5000)
    assert trial in " ".join(said(host))


def test_a_list_that_is_not_readable_is_said_once(host: Host, ledger: Ledger) -> None:
    """Also if nothing else is said. But not of a provider that somebody has switched off."""
    host.say("pin", A)
    assert said(host) == []
    host.lists(A, B, status="error")
    (line,) = said(host)
    assert "T3's list for north cannot be used (provider_unavailable)." in line
    assert line.endswith("Until then no new version is noticed.")
    assert line in doctor().message
    host.lists(A, B, enabled=False)
    assert said(host) == [] and doctor().state == "ok"


@pytest.mark.parametrize("name", ["default", "astra", "sky-astra"])
def test_a_line_in_the_order_by_any_name_has_its_trial(
    host: Host, bare: Ledger, capsys: Capture, name: str
) -> None:
    config = paths.resolve().config / "roster-facts.toml"
    config.write_text(config.read_text().replace("north/sky-astra", f"north/{name}"))
    bare.add(A, hours=-1)
    host.lists({"slug": A, "aliases": ["astra"], "isDefault": True})
    version_trials.advance(host.catalog())
    host.lists(A, {"slug": B, "aliases": ["astra"], "isDefault": True})
    version_trials.advance(host.catalog())
    assert cli(capsys, "advise", "--kind", "review")["target"]["model"] == A
    assert host.model(name) == A and host.model(name, trial=True) == B


def test_the_session_start_looks_by_itself(
    host: Host, bare: Ledger, tmp_path: Path
) -> None:
    from harness_core import radar

    bare.add(A, hours=-1)
    (began,) = _brief(tmp_path)
    assert "there are runs from before" in began and host.gives() == (A, "passed")
    at(host, 0.1, A, B)
    # The session start itself notices, and that is the first sight.
    _, line = _brief(tmp_path)
    assert line.startswith(
        f"New model version on trial: north/{B}. {A} stays in use. "
        "It is decided in 24h 0m at the earliest. Every session start looks"
    )
    at(host, 5.1, A, B)
    assert "19h 0m at the earliest" in _brief(tmp_path)[1]

    # A brief for another state leaves this one alone.
    kept = line_versions.load()
    host.lists(A, B, C)
    other = paths.resolve({"HOME": str(tmp_path / "elsewhere")})
    text, _ = radar.build_brief(other, tmp_path, shm_root=tmp_path / "none")
    assert "odel version" not in text and line_versions.load() == kept

    # It is never the reason that a session cannot start.
    config = paths.resolve().config / "roster-facts.toml"
    config.write_text("[broken")
    text, _ = radar.build_brief(paths.resolve(), tmp_path, shm_root=tmp_path / "none")
    assert "Model versions were not checked (roster_config_invalid)" in text


def test_commands(host: Host, bare: Ledger, capsys: Capture) -> None:
    def text(*args: str, rc: int = 0) -> str:
        assert harness_cli.main(["roster", *args]) == rc
        return capsys.readouterr().out

    bare.add(A, hours=-1)
    assert "Nothing is recorded yet" in text("versions")
    assert text("upgrade").startswith(
        f"north/{A}: T3 lists it now\nnorth/{A}: it passed · it has worked here\n"
    )
    at(host, 2)
    assert cli(capsys, "upgrade")["found"][0]["model"] == B
    at(host, 5)
    shown = text("versions")
    assert (
        f"north/sky-astra · {A} in use: it is the newest one that passed · "
        f"{B} on trial for 3h 0m\n" in shown
    )
    check = doctor()
    assert check.state == "ok"
    assert check.message == "1 model lines are followed, 1 new versions on trial."
    owner = ("--by", "owner", "--reason", "it beat the other one, use it")
    done = cli(capsys, "use", f"north/{B}", *owner)
    assert (done["word"], done["in_use"], done["warning"]) == ("use", B, "")
    shown = text("versions")
    assert f"{B} in use: a person chose it · use {B} 2026-12-23 by the owner" in shown
    assert f": {owner[-1]}" in shown and ", from " in shown  # the thread that ran it
    # The same once more is said to be nothing new.
    assert "It is so already" in text("use", f"north/{B}", *owner)
    # While T3 does not list it, what is used and what the owner chose are two things.
    host.lists(A)
    line = cli(capsys, "versions")["lines"][0]
    assert (line["in_use"], line["choice"]["model"]) == (host.model(), B) == (A, B)
    says = f"T3 does not list {B}, which the owner chose. {A} is used until it is back."
    assert says in text("versions")
    check = doctor()
    assert check.state == "you" and says in check.message
    host.lists(A, B)
    assert text("back", f"north/{B}", "--by", "owner", "--reason", "worse") == (
        f"north/sky-astra gives {A} now: it is the newest one that passed.\n"
    )
    assert f"{B} left by the owner: worse" in text("versions")
    for args in (
        ("use", f"north/{B}", "--by", "lead"),
        ("use", f"north/{B}", "--reason", "x"),
        ("use", f"north/{B}", "--by", "somebody", "--reason", "x"),
        ("back",),
        ("settle", "--by", "lead", "--reason", "x"),
        ("restore",),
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
    named = {c.split('"')[0] for c in source.split('HarnessError("')[1:]}
    refusal = source.partition("def refusal(")[2].partition("def so_already(")[0]
    codes = set(re.findall(r'(?:return|unknown =|else) "(\w+)"', refusal))
    assert {"owner", "no_list", "nothing_left"} <= codes
    codes |= {"busy", "not_written"}
    hints = roster_versions._HINTS  # pyright: ignore[reportPrivateUsage]
    assert named | {f"line_versions_{code}" for code in codes} <= hints.keys()


def test_every_command_that_is_shown_can_be_run(
    host: Host, ledger: Ledger, capsys: Capture
) -> None:
    """In each state of a line, exactly as it stands there, each from that same state."""
    folder, keep = line_versions.store().parent, host.root / "keep"
    run = 0

    def check(name: str) -> None:
        nonlocal run
        look = version_trials.view(host.catalog())
        line = cli(capsys, "versions")["lines"][0]
        texts = [*version_news.lines(look), *version_trials.waiting(look)]
        texts += [line["trouble"], *(trial["why"] for trial in line["trials"])]
        shown = {
            part.split(". ")[0].rstrip(".")
            for text in texts
            for part in text.split("harness ")[1:]
        }
        assert shown, name
        for command in shown - {"roster upgrade"}:
            shutil.copytree(folder, keep)
            runs = selection.db_path().read_bytes()
            args = command.split()
            if args[1] != "advise":
                before = line_versions.load()
                assert harness_cli.main(args) == 0, (name, command, capsys.readouterr())
                capsys.readouterr()
                after = line_versions.load()
                assert after != before or args[1] == "handback", (name, command)
                run += 1
            shutil.rmtree(folder)
            keep.rename(folder)
            for end in ("-wal", "-shm"):
                Path(f"{selection.db_path()}{end}").unlink(missing_ok=True)
            selection.db_path().write_bytes(runs)

    with closing(sqlite3.connect(selection.db_path())) as db:
        db.execute("PRAGMA journal_mode=DELETE")
    at(host, 1)
    check("on trial")
    ledger.add(B, hours=2, parent="p")
    at(host, 25)
    check("without a mark")
    ledger.add(B, hours=3, clean=True)
    advance(host, 26)
    check("passed")
    breaks(ledger, B, 27, 28)
    advance(host, 29)
    check("failed")
    host.say("use", B)
    breaks(ledger, B, 30, 31)
    advance(host, 32, A, B, C)
    check("chosen, failed, and a newer one on trial")
    host.say("use", B, "owner")
    advance(host, 33, A, C)
    check("chosen by the owner and not listed")
    ledger.add(C, hours=34, clean=True)
    advance(host, 60, A, B, C)
    check("a newer one passed beside the choice of the owner")
    host.say("back", B, "owner")
    at(host, 61, B)
    check("only one that was left")
    host.say("release", "sky-astra", "owner") if state().choice else None
    breaks(ledger, A, 62, 63)
    breaks(ledger, C, 62, 63)
    advance(host, 64, A, C)
    check("all of them failed")
    assert run > 20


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
              version,attempt,clean_of FROM s,runs WHERE i<=? AND version=?""",
            (n, n, B),
        )
    at(host, 25)
    snapshot = host.catalog()
    calls = _traced(monkeypatch)
    assert version_trials.advance(snapshot).changes
    assert len(calls) == LOOK


def _steps(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """How much SQLite does on our runs, in tens of its own steps."""
    opened, count = files.open_sqlite, [0]

    def counted() -> None:
        count[0] += 1

    def traced(path: Path, *args: Any, **more: Any) -> sqlite3.Connection:
        db = opened(path, *args, **more)
        if path == selection.db_path():
            db.set_progress_handler(counted, 10)
        return db

    monkeypatch.setattr(files, "open_sqlite", traced)
    return count


def test_a_look_does_not_read_every_run(
    host: Host, ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Statements say nothing about that. A has its runs from before the record, B has passed
    and has run since, and some of both failed. Nothing is on trial and nothing is new."""
    ledger.add(B, hours=1, clean=True)
    assert advance(host, 25) == PASSED
    count = _steps(monkeypatch)

    def steps(threads: int) -> int:
        with selection.store(write=True) as db:
            db.execute("DELETE FROM runs WHERE run_id LIKE 'x%'")
            db.execute(
                """WITH RECURSIVE s(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM s WHERE i<?1),
                  v(m,since) AS (VALUES(?2,?4-90*86400),(?3,?4+3600*26))
                INSERT INTO runs(run_id,thread_id,ordinal,parent_thread_id,instance,
                  configured_model,line,requested_at,started_at,completed_at,status,stop_class,
                  source,answered,version,attempt)
                SELECT 'x'||m||i,'x'||m||i,1,'p','north',m,'sky-astra',since+i*3,since+i*3,
                  since+i*3+1,iif(i%50,'completed','failed'),iif(i%50,'ok','other'),'sync',
                  iif(i%50,json_array(m),NULL),iif(i%50,m,NULL),'a' FROM v,s""",
                (threads // 2, A, B, NOW.timestamp()),
            )
        at(host, 24 * 3)
        count[0] = 0
        assert version_trials.advance(host.catalog(), brief=True).changes == []
        return count[0]

    few, many = steps(200), steps(20_000)
    assert 0 < many <= few + 20, (
        f"{few * 10} steps with 200 threads, {many * 10} with 20,000"
    )


LOOK = 73  # statements of a look that writes, on both stores and with what opens them


@pytest.mark.parametrize("n", [1, 50, 200])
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
        found = version_trials.advance(host.catalog()).changes
        counts.append(len(calls))
        return [change.what for change in found]

    assert count(0, *first) == ["listed", "passed"] * n
    assert count(0, *both) == ["listed"] * n
    assert count(25, *both) == ["passed"] * n
    assert count(26, *both) == []
    # The first one also asks, twice, whether there are runs from before the record.
    assert counts == [41, 77, 75, 25]


@pytest.mark.parametrize("lines", [1, 200])
def test_no_line_is_looked_at_for_another_one(
    host: Host, monkeypatch: pytest.MonkeyPatch, lines: int
) -> None:
    """Counted in names that are taken apart: so many for each line, whatever their number."""
    monkeypatch.setattr(selection, "now_seconds", lambda: host.now.timestamp())
    names = [f"sky{i}-{v}-astra" for i in range(lines) for v in (1, 2)]
    host.lists(*names[::2])
    synced(host)
    with selection.store(write=True) as db:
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
    at(host, 1, *names)
    version_trials.advance(host.catalog())
    snapshot = host.catalog()
    snapshot.listed(*LINE)  # so that reading T3's list is not counted
    apart = catalog._line  # pyright: ignore[reportPrivateUsage]
    count: list[str] = []

    def counted(slug: str) -> Any:
        count.append(slug)
        return apart(slug)

    monkeypatch.setattr(catalog, "_line", counted)
    look = version_trials.view(snapshot)
    assert len(look.record.lines) >= lines and look.due == []
    assert version_trials.waiting(look)
    assert len(count) <= 60 * lines + 60


@pytest.fixture
def read_only(host: Host) -> Iterator[Callable[[bool], None]]:
    """The folder as a session sees it that may only read."""
    folder = line_versions.store().parent

    def may_write(yes: bool) -> None:
        for file in folder.glob("*"):
            file.chmod(0o600 if yes else 0o400)
        folder.chmod(0o700 if yes else 0o500)

    yield may_write
    if folder.exists():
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
        return {p.name: p.read_bytes() for p in line_versions.store().parent.iterdir()}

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

    # Something is due that it cannot write. That is not lost and not claimed.
    at(host, 25)
    (line,) = _brief(tmp_path)
    assert f"{A} stays in use. All conditions are met." in line
    assert "The next session that can write says so in the record." in line
    # A version that nobody has noted yet has no trial yet.
    host.lists(A, B, C)
    assert _brief(tmp_path) == [line]
    host.lists(A, B)
    assert cli(capsys, "versions")["due"][0]["what"] == "passed"
    result = cli(capsys, "upgrade", rc=1)
    assert result["found"] == [] and result["due"][0]["what"] == "passed"
    refused = ("use", f"north/{B}", "--by", "lead", "--reason", "x")
    assert cli(capsys, *refused, rc=1)["error"] == "line_versions_readonly"
    assert everything() == before

    read_only(True)
    assert _passed(tmp_path) and host.model() == B


def test_a_disk_that_is_mounted_read_only(
    host: Host, ledger: Ledger, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The folders are open to us, and no lock can be taken in them all the same."""
    ledger.add(B, hours=1, clean=True)
    at(host, 25)

    def never(_: Path) -> bool:
        return False

    with monkeypatch.context() as patch:
        patch.setattr(files, "may_write", never)
        (line,) = _brief(tmp_path)
        assert f"{A} stays in use. All conditions are met." in line
        with pytest.raises(HarnessError, match="line_versions_readonly"):
            host.say("back", B)
    assert _passed(tmp_path)


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> dict[str, float]:
    """How long whoever opens one of the two stores lets others keep it waiting, at most.

    Not measured by the time that it took: on a busy machine that says nothing."""
    connect, longest = sqlite3.connect, dict[str, float]()

    def opened(name: Any, *args: Any, **more: Any) -> sqlite3.Connection:
        for store in ("selection.sqlite3", "versions.sqlite3"):
            if store in str(name):
                longest[store] = max(longest.get(store, 0), more.get("timeout", 5))
        return connect(name, *args, **more)

    monkeypatch.setattr(sqlite3, "connect", opened)
    return longest


def test_a_session_start_waits_for_no_sync(
    host: Host, ledger: Ledger, tmp_path: Path, waits: dict[str, float]
) -> None:
    """A sync is writing the runs. The look reads them as they were before it."""
    ledger.add(B, hours=1, clean=True)
    at(host, 25)
    with closing(sqlite3.connect(selection.db_path(), isolation_level=None)) as other:
        other.execute("BEGIN IMMEDIATE")
        other.execute("UPDATE runs SET rounds=1")
        waits.clear()
        assert _passed(tmp_path)
        assert waits == {"selection.sqlite3": 0, "versions.sqlite3": 0}
        other.execute("ROLLBACK")
    assert host.model() == B


def test_a_session_start_waits_for_nobody_at_all(
    host: Host, ledger: Ledger, tmp_path: Path, waits: dict[str, float]
) -> None:
    """Also when the other one keeps even readers out, or writes the versions now."""
    ledger.add(B, hours=1, clean=True)
    at(host, 25)

    def meanwhile() -> str:
        waits.clear()
        (line,) = _brief(tmp_path)
        assert waits.pop("versions.sqlite3") == 0 and not any(waits.values())
        return line

    with closing(sqlite3.connect(selection.db_path(), isolation_level=None)) as other:
        other.execute("PRAGMA locking_mode=EXCLUSIVE")
        other.execute("BEGIN EXCLUSIVE")
        other.execute("UPDATE runs SET rounds=1")
        line = meanwhile()
        assert f"north/{B}" in line and "Another session is writing" in line
        other.execute("ROLLBACK")
    with closing(sqlite3.connect(line_versions.store(), isolation_level=None)) as other:
        other.execute("BEGIN IMMEDIATE")
        line = meanwhile()
        assert "All conditions are met. The next session that can write" in line
        assert host.model() == A
        other.execute("ROLLBACK")
    with closing(sqlite3.connect(line_versions.store(), isolation_level=None)) as other:
        other.execute("PRAGMA locking_mode=EXCLUSIVE")
        other.execute("BEGIN EXCLUSIVE")
        other.execute("UPDATE began SET at=at")
        assert meanwhile() == "Model versions were not checked (line_versions_busy)."
        other.execute("ROLLBACK")
    assert _passed(tmp_path) and host.model() == B


def test_the_length_of_the_trial_is_a_setting(
    host: Host, ledger: Ledger, capsys: Capture
) -> None:
    config = paths.resolve().config / "roster-facts.toml"
    text = config.read_text()
    ledger.add(B, hours=1, clean=True)
    config.write_text("[trial]\nhours = 72\n" + text)
    at(host, 60)
    assert cli(capsys, "upgrade")["found"] == []
    config.write_text("[trial]\nhours = 48\n" + text)
    assert cli(capsys, "upgrade")["found"][0]["what"] == "passed"
    for wrong in ("0", "-1", "true", "1.5", '"24"', "721"):
        config.write_text(f"[trial]\nhours = {wrong}\n" + text)
        assert cli(capsys, "upgrade", rc=1)["error"] == "roster_config_invalid"
    # Not even that keeps a person from deciding.
    done = cli(capsys, "back", f"north/{B}", "--by", "lead", "--reason", "x")
    assert done["in_use"] == A


def test_one_command_does_it_all(
    host: Host, ledger: Ledger, capsys: Capture, monkeypatch: pytest.MonkeyPatch
) -> None:
    pages = iter([{"more": True}, {"more": True}, {"more": False, "facts_more": True}])
    count: list[float] = []

    def sync(*, extra: float) -> Row:
        count.append(extra)
        return next(pages)

    monkeypatch.setattr(selection, "drain", DRAIN)
    monkeypatch.setattr(selection, "sync", sync)
    ledger.add(B, hours=2, clean=True)
    at(host, 26)
    result = cli(capsys, "upgrade")
    assert count == [15, 15, 15] and result["sync"] == {"pages": 3, "error": None}
    assert [f["what"] for f in result["found"]] == ["passed"] and result["settled"]

    # A sync that fails does not keep it from looking. It is said, and decides nothing.
    def broken(**_: float) -> Row:
        raise HarnessError("t3_run_locked")

    monkeypatch.setattr(selection, "sync", broken)
    host.lists(A, B, C)
    result = cli(capsys, "upgrade", rc=1)
    assert result["sync"] == {"pages": 0, "error": "t3_run_locked"}
    assert result["found"] == [] and result["stopped"]["code"] == "sync_failed"
    assert harness_cli.main(["roster", "upgrade"]) == 1
    text = capsys.readouterr().out
    assert "t3_run_locked" in text and "Nothing is decided by itself" in text


def test_a_sync_without_end_is_stopped(
    host: Host, ledger: Ledger, capsys: Capture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(selection, "drain", DRAIN)
    clock = iter(range(0, 10_000, 7))

    def more(**_: float) -> Row:
        return {"more": True}

    monkeypatch.setattr(selection, "sync", more)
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
                db.execute(
                    "SELECT broke,broke_of,clean_of FROM runs WHERE run_id=?", (run,)
                ).fetchone()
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

    def do(word: str, model: str) -> None:
        target = f"claudeAgent/{model}"
        version_trials.say(host.catalog(), word, target, by="lead", reason="x")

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
    monkeypatch.setattr(selection, "drain", DRAIN)
    return path


def _trial(
    host: Host, store: Path, first: str = A, second: str = B, *more: str, **how: Any
) -> None:
    """`first` has worked here, `second` is on trial since the start, and a day has passed."""
    host.lists(first, **how)
    _t3_run(store, "before-1", first, first, [first], hours=-1)
    selection.drain()
    made = version_trials.advance(host.catalog()).changes
    host.lists(first, second, *more, **how)
    made += version_trials.advance(host.catalog()).changes
    assert [c.what for c in made[:3]] == ["listed", "passed", "listed"]
    long_ago()
    at_hour = NOW + timedelta(hours=25)
    host.now = at_hour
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
    """What a look finds out about versions that it knew already."""
    made = version_trials.advance(host.catalog()).changes
    return [change.what for change in made if change.what != "listed"]


OLD, NEW = B + "-20261201", B + "-20261202"
type Names = tuple[str | None, list[str] | None]


@pytest.mark.parametrize(
    ("asked", "names", "made"),
    [
        (NEW, (NEW, [NEW]), ["passed"]),
        (NEW, (NEW, [NEW.upper()]), ["passed"]),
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
        assert (
            db.execute("SELECT line FROM runs WHERE run_id='child-1'")
            .fetchone()[0]
            .startswith("sky-")
        )


@pytest.mark.parametrize("listed", [False, True])
@pytest.mark.parametrize(
    ("answered", "made"),
    [
        # Every run here is asked for at the effort xhigh.
        (B + "-xhigh", ["passed"]),
        (B.title() + "-xHigh", ["passed"]),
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
            return db.execute(
                "SELECT version FROM runs WHERE run_id='child-1'"
            ).fetchone()[0]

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
        assert (
            db.execute("SELECT version FROM runs WHERE run_id='child-1'").fetchone()[0]
            is None
        )
    host.lists(A, B, driver="antigravity")
    assert _taken(host) == []
    # The next sync reads it again, and then the list says which it is.
    host.now = NOW + timedelta(hours=25.5)
    host.lists(A, B, *([longer] if listed else []), driver="antigravity")
    selection.drain()
    host.lists(A, B, driver="antigravity")
    assert _taken(host) == ([] if listed else ["passed"])


# The run that worked before the trial stays as it is.
_NOT_BEFORE = "WHERE thread_id<>'before'"


def _rewrite(store: Path, change: str) -> None:
    with closing(sqlite3.connect(store)) as db:
        db.execute(
            f"UPDATE orchestration_v2_projection_runs SET {change} {_NOT_BEFORE}"
        )
        db.commit()


def _answered(store: Path, model: str, thread: str = "") -> None:
    turn = {"model": model, "turnTokenUsage": {"models": [model]}}
    with closing(sqlite3.connect(store)) as db:
        db.execute(
            "UPDATE orchestration_v2_projection_provider_turns SET payload_json=? "
            f"{_NOT_BEFORE} AND ? IN ('',thread_id)",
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
    assert _taken(host) == ["passed"]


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
    assert _taken(host) == ["failed"]


@pytest.mark.parametrize(
    ("marked", "later", "made"), [(B, B, ["passed"]), (B, A, []), (A, B, [])]
)
def test_a_run_that_began_anew_counts_for_who_answered_when_it_was_marked(
    host: Host, store: Path, marked: str, later: str, made: list[str]
) -> None:
    """A check came while the run worked on A. That is no end, so T3 may begin it anew on B."""
    _trial(host, store)
    _t3_run(store, "job-1", A, A, [A], hours=2)
    with closing(sqlite3.connect(store)) as db:
        begun, end = db.execute(
            f"SELECT requested_at,completed_at FROM orchestration_v2_projection_runs {_NOT_BEFORE}"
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
    assert _taken(host) == ["passed"]


def _broken(store: Path, text: str = "{") -> str:
    table = "orchestration_v2_projection_provider_turns"
    with closing(sqlite3.connect(store)) as db:
        before = db.execute(
            f"SELECT payload_json FROM {table} {_NOT_BEFORE}"
        ).fetchone()[0]
        db.execute(f"UPDATE {table} SET payload_json=? {_NOT_BEFORE}", (text,))
        db.commit()
    return before


@pytest.mark.parametrize("begun", [True, False])
@pytest.mark.parametrize(
    ("shown", "made"),
    [
        # T3 holds a failure of its own, and nothing that a model did.
        ("failure", ["failed"]),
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
        _, failed = facts(host)
        assert failed and failed.why == "does_not_start"


def test_a_choice_says_what_stays_on_record(
    host: Host, ledger: Ledger, capsys: Capture
) -> None:
    breaks(ledger, B, 1, 2)
    assert advance(host, 3) == BROKE
    by = ("--by", "owner", "--reason", "x")
    stays = f"That {B} failed stays on record, and it counts again after a release. To take it back in: harness roster allow north/{B} --by owner --reason WHY."
    assert cli(capsys, "use", f"north/{B}", *by)["stays"] == stays
    assert harness_cli.main(["roster", "pin", f"north/{B}", *by]) == 0
    told = capsys.readouterr().out
    assert (
        stays in told and f"north/sky-astra gives {B} now: a person chose it." in told
    )
    # The way that it names works, and then there is nothing more to say.
    cli(capsys, "allow", f"north/{B}", *by)
    assert facts(host) == (None, None)
    assert cli(capsys, "use", f"north/{B}", *by)["stays"] == ""
    cli(capsys, "back", f"north/{B}", *by)
    done = cli(capsys, "use", f"north/{B}", *by)
    assert done["stays"].startswith(f"That {B} was left stays on record")
    # What answers after a release, and why, is said as before.
    done = cli(capsys, "release", "north/sky-astra", *by)
    assert (done["in_use"], done["why"], done["stays"]) == (A, "passed", "")


def test_a_session_that_may_not_write_is_shown_no_command_that_writes(
    host: Host, ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    host.say("use", B)
    breaks(ledger, B, 1, 2)
    assert advance(host, 3) == BROKE
    (line,) = said(host)
    assert "harness roster noted" in line and "harness roster back" in line
    monkeypatch.setattr(line_versions, "may_write", lambda: False)
    (line,) = said(host)
    assert f"{B} is used, although" in line and "harness roster" not in line


def test_no_command_names_a_version_that_is_called_like_its_line(
    host: Host, ledger: Ledger
) -> None:
    """Each of them would be refused, because nobody can tell which one is meant."""
    same = "sky-astra"
    advance(host, 0, A, same)
    breaks(ledger, same, 1, 2)
    found = look(host, 3, A, same)
    assert [(c.model, c.what) for c in found.changes if c.what == "failed"] == [
        (same, "failed")
    ]
    (line,) = version_news.lines(found)
    assert f"north/{same}, because it broke" in line and "roster noted" in line
    for word in ("use", "pin", "back", "allow"):
        assert found.command(LINE, word, same) == "" and f"roster {word}" not in line
    # Alone in its line it is no question.
    alone = look(host, 4, same)
    assert alone.command(LINE, "allow", same)


def test_a_version_that_lacks_the_effort_of_writing_is_tried_by_hand(
    host: Host, ledger: Ledger
) -> None:
    """The writing that goes to its line passes it by, as if none went there."""
    deep = {"type": "select", "id": "effort", "options": [{"id": "deep"}]}
    other: Row = {"slug": B, "capabilities": {"optionDescriptors": [deep]}}
    advance(host, 1, A, other)
    lacks = (
        f"{B} is on trial and does not offer the effort xhigh, so {A} does this work."
    )
    hand = (
        f"Start a writer with delegate_task on providerInstanceId north and model {B}."
    )
    (line,) = said(host)
    assert f"{lacks} {hand}" in line and "roster advise" not in line
    # T3 calls the one in use old, and only a person can do something about it.
    advance(host, 2, {"slug": A, "isLegacy": True}, other)
    old, _ = said(host)
    assert f"T3 calls {A} old. It stays in use, because {B} passes" in old
    assert hand in old and f"harness roster use north/{B} --by lead" in old


def test_why_no_writing_goes_to_a_version_is_always_said(
    host: Host, ledger: Ledger
) -> None:
    deep = {"type": "select", "id": "effort", "options": [{"id": "deep"}]}
    lacks: Row = {"capabilities": {"optionDescriptors": [deep]}}
    # Neither offers the effort, so nothing of this line does the work.
    advance(host, 1, {"slug": A, **lacks}, {"slug": B, **lacks})
    (line,) = said(host)
    assert (
        "No writing goes to it by itself (effort_unsupported, effort xhigh). Start a"
        f" writer with delegate_task on providerInstanceId north and model {B}."
    ) in line
    # Of two on trial the newer one gets the next writing. The other one says so.
    advance(host, 2, A, B, C)
    both = " ".join(said(host))
    assert f"The next one goes to {C}, which is newer and on trial too." in both
    assert both.count("It gets the next one that goes to this line") == 1
    assert "delegate_task" not in both


def test_what_t3_calls_old_is_written_as_old_also_by_a_word(
    host: Host, bare: Ledger
) -> None:
    old: Row = {"slug": A, "isLegacy": True}
    host.lists(old, B)
    synced(host, pending=1)
    host.say("use", A)
    assert state().versions[A].offered == "old"
    host.say("release", "sky-astra")
    host.lists(old, B, status="error")
    assert state().names(None) == {A: True}
    # Once the list can be read again, a word goes by that.
    host.lists(A, B)
    host.say("back", A)
    host.say("allow", A)
    assert state().versions[A].offered == "yes"
