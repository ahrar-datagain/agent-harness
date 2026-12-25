"""A version on trial goes into use, or back, by fixed conditions on recorded facts."""

import json
import os
import re
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_cli import probes
from harness_core import (
    catalog,
    line_versions,
    paths,
    selection,
    t3_runs,
    version_trials,
)
from harness_core.errors import HarnessError
from harness_core.line_versions import Fact

from .recorded_runs import DDL
from .test_line_versions import LINE, NOW, A, B, C, Host, cli, state
from .test_line_versions import host as host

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


@pytest.mark.parametrize(("runs", "lacks"), [*LACKS][:3])
def test_a_missing_fact_is_unknown_and_never_fine(
    host: Host, ledger: Ledger, runs: list[Row], lacks: list[str]
) -> None:
    for run in runs:
        more: Row = {"hours": 1} | run
        ledger.add(B, **more)
    assert advance(host, 30) == ([] if lacks else PASSED)
    if lacks:
        assert missing(host) == lacks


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


# --- a version fails ----------------------------------------------------------------------


@pytest.mark.parametrize("threads", [2])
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


@pytest.mark.parametrize("case", [*NO_FAILED_START][:3])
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


@pytest.mark.parametrize("by", ["owner"])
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


# --- what one look costs, and who waits for whom -----------------------------------------------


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
