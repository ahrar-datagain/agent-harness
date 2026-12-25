"""What was handed out comes back by itself. Machines, threads and the service manager are invented, except in the last test."""

import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import closing, suppress
from pathlib import Path
from typing import Any

import pytest
from tests.test_desk import later as later
from tests.test_neighbours import Machine
from tests.test_neighbours import another as another
from tests.test_neighbours import ends as ends
from tests.test_neighbours import one as one
from tests.test_waiting import ME, MIN
from tests.test_waiting import queue as queue
from tests.test_who_hears_t3 import Program

import harness_cli
from harness_core import (
    desk,
    files,
    handed,
    machines,
    migration_view,
    neighbours,
    neighbours_list,
    trip,
    waiting,
)
from harness_core.errors import HarnessError

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")

OK = ("success", "exited", "0")
HOUR = 60 * MIN
HAS_CLOCK = handed._has_clock  # pyright: ignore[reportPrivateUsage]


class Manager:
    """A service manager that only notes what it is asked. A service lives until a test ends it."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.alive: set[str] = set()
        self.refuses = ""

    def __call__(self, *argv: str, seconds: float = 20) -> subprocess.CompletedProcess[str]:  # fmt: skip
        self.calls.append(argv)
        said, code = "", 0
        if argv[0] == "loginctl":
            said = "yes\n"
        elif argv[0] == "systemctl" and "list-units" in argv:
            said = "".join(f"{unit} loaded active running x\n" for unit in self.alive)
        elif argv[0] == "systemd-run" and self.refuses:
            code = 1
        elif argv[0] == "systemd-run" and "--service-type=exec" in argv:
            self.alive |= {one[7:] for one in argv if one.startswith("--unit=")}
        return subprocess.CompletedProcess(argv, code, said, self.refuses)

    def timers(self) -> list[int]:
        """After how many seconds it is to come back, for each time it was asked to."""
        return [int(one[12:]) for call in self.calls for one in call if one.startswith("--on-active=")]  # fmt: skip


class Lead:
    """Somebody at one machine who hands things out."""

    def __init__(self, on: Machine, name: str, cap: pytest.CaptureFixture[str]) -> None:
        self.on, self.name, self.cap = on, name, cap

    def run(self, *args: str, ok: bool = True) -> str:
        self.on.here()
        self.on.patch.setenv("T3CODE_THREAD_ID", f"mcp:{self.name}")
        self.on.patch.chdir(self.on.root)
        self.cap.readouterr()
        code = harness_cli.main(["handed", *args])
        self.on.patch.setenv("T3CODE_THREAD_ID", ME)
        out = self.cap.readouterr().out
        assert code == (0 if ok else 3), out
        return out

    def reads(self, begins: bool = False, room: int = 9000) -> str:
        """What this thread is told between two steps."""
        self.on.here()
        return handed.between(self.on.config.state, f"mcp:{self.name}", time.time(), begins, room)  # fmt: skip


def runs(on: Machine, lead: Lead, name: str, **more: Any) -> str:
    """A command that this lead has started on that machine, as the machine itself keeps it."""
    on.here()
    id_ = os.urandom(6).hex()
    ask = {"id": id_, "giver": f"{lead.on.id}\tmcp:{lead.name}", "name": name}
    ask |= {"folder": "", "longest": 600, "command": "true", "promised": "", **more}
    now = time.time()
    handed.begin(on.config.state, ask, now)
    if on is not lead.on or not more.get("quiet"):
        with handed.writing(lead.on.config.state) as db:
            place = "" if on is lead.on else on.name
            db.execute(
                "INSERT INTO handed_out(id, thread, kind, name, place, begun, longest, sure) VALUES(?, ?, 'command', ?, ?, ?, 600, ?)",
                (id_, f"mcp:{lead.name}", name, place, now, now),
            )
    return id_


def over(on: Machine, manager: Manager, id_: str, how: tuple[str, str, str] = OK, prints: str = "") -> None:  # fmt: skip
    """It ends now, and the last line of its service writes that down."""
    folder = on.config.state / "handed/jobs" / id_
    (folder / "out.log").write_text(prints)
    (folder / "ended").write_text("\n".join((*how, str(int(time.time())))) + "\n")
    manager.alive = {unit for unit in manager.alive if id_ not in unit}


@pytest.fixture
def manager(monkeypatch: pytest.MonkeyPatch) -> Manager:
    found = Manager()
    monkeypatch.setattr(handed, "_systemd", found)
    # Only in this process. One that a test starts would inherit it from the environment, and has the real manager.
    monkeypatch.setattr(handed, "_has_clock", lambda: True)
    return found


@pytest.fixture
def lead(one: Machine, queue: Any, capsys: pytest.CaptureFixture[str]) -> Lead:
    return Lead(one, "alpha", capsys)


@pytest.fixture
def t3(lead: Lead, monkeypatch: pytest.MonkeyPatch) -> Program:
    found = Program(lead.on, "t3")
    monkeypatch.setenv("PATH", f"{found.at.parent}{os.pathsep}{os.environ['PATH']}")
    return found


@pytest.mark.parametrize(
    ("how", "words"),
    [
        (OK, "finished after"),
        (("exit-code", "exited", "3"), "FAILED (exit 3) after"),
        (("signal", "killed", "SEGV"), "FAILED (signal 11) after"),
        (("core-dump", "dumped", "ABRT"), "FAILED (signal 6) after"),
        (("timeout", "killed", "TERM"), "was ENDED by its time limit after"),
        (("oom-kill", "killed", "KILL"), "was ENDED because its memory ran out"),
        # The manager calls it a success if a signal ended it. Nobody may take that for finished.
        (("success", "killed", "TERM"), "was stopped after"),
        (("resources", "", ""), "FAILED after"),
    ],
)
def test_every_end_has_its_own_words(
    lead: Lead, manager: Manager, how: tuple[str, str, str], words: str
) -> None:
    over(lead.on, manager, runs(lead.on, lead, "check"), how, "one\ntests 9, bad=0\n\n")
    said = lead.reads()
    assert f"check {words}" in said
    assert 'Its last line: "tests 9, bad=0".' in said
    assert lead.reads() == "", "it is told once"


def test_an_end_comes_from_another_machine_and_is_told_once(
    lead: Lead, manager: Manager, another: Callable[[str], Machine]
) -> None:
    two = another("two")
    id_ = runs(two, lead, "whole check")
    two.look()
    lead.on.look()
    lead.on.meets(two)
    assert lead.reads() == "", "nothing is said of what still runs"
    assert "whole check on two: running for 0 min" in lead.run()
    over(two, manager, id_, prints="all green\n")
    two.look()
    lead.on.meets(two)
    said = lead.reads()
    assert "whole check on two finished after" in said and "all green" in said
    assert lead.reads(begins=True) == ""
    listed = lead.run()
    assert "Came back in the last day (1)" in listed and "Still out" not in listed


def test_a_machine_whose_part_is_damaged_takes_nothing_from_the_others(
    lead: Lead, manager: Manager, another: Callable[[str], Machine]
) -> None:
    two = another("two")
    over(two, manager, runs(two, lead, "check"))
    two.look()
    lead.on.look()
    lead.on.meets(two)
    now, add = time.time(), "INSERT INTO parts VALUES(?, ?, ?, ?, ?)"
    with neighbours.writing(lead.on.config.state) as db:
        good = db.execute("SELECT * FROM parts").fetchall()
        db.execute("DELETE FROM parts")
        # Whatever order they are read in, one comes before the good ones and one after them.
        db.execute(add, ("a", "threads", 1, now, b"nothing"))
        db.executemany(add, [tuple(row) for row in good])
        odd = neighbours_list.packed({"moved": 7}, now)
        db.execute(add, ("z", "threads", 1, now, odd))
    assert "check on" in lead.reads()


def test_whoever_rests_is_woken_once_and_nothing_is_lost_if_t3_is_silent(
    lead: Lead, manager: Manager, t3: Program, later: Callable[[float], None]
) -> None:
    lead.on.thread("alpha", state="completed", own=False)
    lead.on.look()
    over(lead.on, manager, runs(lead.on, lead, "check"))
    lead.on.here()
    state = lead.on.config.state
    handed.settle(state, time.time())
    t3.works(False)
    handed.at_look(state)
    later(MIN)
    handed.at_look(state)
    assert len(t3.calls()) == 1, "not at every look"
    t3.works(True)
    later(10 * MIN)
    handed.at_look(state)
    handed.at_look(state)
    calls = t3.calls()
    assert len(calls) == 2
    assert "thread|send|mcp:alpha|-" in calls[1] and "check finished" in calls[1]
    assert "harness handed" in calls[1]
    assert lead.reads(begins=True) == "", "the message has said it"


def test_whoever_works_is_never_woken(
    lead: Lead, manager: Manager, t3: Program
) -> None:
    lead.on.look()
    over(lead.on, manager, runs(lead.on, lead, "check"))
    lead.on.here()
    handed.settle(lead.on.config.state, time.time())
    handed.at_look(lead.on.config.state)
    assert not t3.calls()
    assert "check finished" in lead.reads()


def test_whoever_has_just_come_to_rest_is_woken_although_the_list_is_older(
    lead: Lead, manager: Manager, t3: Program
) -> None:
    lead.on.look()
    lead.on.runs("alpha", "completed")
    over(lead.on, manager, runs(lead.on, lead, "check"))
    lead.on.here()
    handed.settle(lead.on.config.state, time.time())
    handed.at_look(lead.on.config.state)
    assert len(t3.calls()) == 1


@pytest.mark.parametrize(
    ("how", "wakes"),
    [
        *(("waiting", False), ("failed", False), ("cancelled", False)),
        *(("done", False), ("new", True)),
    ],
)
def test_only_whoever_rests_is_woken(
    lead: Lead, manager: Manager, t3: Program, how: str, wakes: bool
) -> None:
    """A message to one that waits for a person would be its answer, and one to a child that is done a new task."""
    child = {"parentThreadId": "mcp:beta", "relationshipToParent": "subagent"}
    more: dict[str, Any] = {"lineage": child} if how == "done" else {}
    state = "completed" if how in ("done", "new") else how
    lead.on.thread("alpha", state=state, own=False, **more)
    if how == "new":
        lead.on.sql("DELETE FROM orchestration_v2_projection_runs WHERE thread_id = 'mcp:alpha'")  # fmt: skip
    lead.on.look()
    over(lead.on, manager, runs(lead.on, lead, "check"))
    lead.on.here()
    handed.settle(lead.on.config.state, time.time())
    handed.at_look(lead.on.config.state)
    assert bool(t3.calls()) is wakes
    assert not handed.tells(lead.on.config.state, time.time()), "nobody comes back"
    assert ("check finished" in lead.reads(begins=True)) is not wakes


def test_ends_that_come_soon_after_one_another_come_together(
    lead: Lead, manager: Manager, t3: Program, later: Callable[[float], None]
) -> None:
    lead.on.thread("alpha", state="completed", own=False)
    lead.on.look()
    state = lead.on.config.state
    out = [runs(lead.on, lead, f"part {n}") for n in range(5)]
    for id_ in out:
        over(lead.on, manager, id_)
        lead.on.here()
        handed.settle(state, time.time())
        handed.at_look(state)
        later(10)
    assert len(t3.calls()) == 1
    assert min(manager.timers()) <= handed.TOGETHER_S, "somebody comes back for them"
    later(handed.TOGETHER_S)
    handed.at_look(state)
    calls = t3.calls()
    assert len(calls) == 2
    assert all(f"part {n} finished" in calls[1] for n in range(1, 5))


def test_what_is_gone_without_a_word_is_said_and_never_called_finished(
    lead: Lead,
    manager: Manager,
    later: Callable[[float], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = lead.on.config.state
    runs(lead.on, lead, "check")
    manager.alive.clear()
    handed.settle(state, time.time())
    assert "running" in lead.run(), "it may only just begin"
    later(2 * MIN)
    monkeypatch.setattr(handed, "_boot", lambda: "another")
    handed.settle(state, time.time())
    said = lead.reads()
    assert "check is GONE, and nobody knows how it ended" in said
    assert "restarted" in said and "finished" not in said


def test_a_manager_that_does_not_answer_makes_nothing_gone(
    lead: Lead,
    manager: Manager,
    later: Callable[[float], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs(lead.on, lead, "check")
    later(2 * MIN)

    def silent(*_: str, seconds: float = 20) -> subprocess.CompletedProcess[str]:
        raise handed.Unknown("handed_no_answer", "no answer")

    monkeypatch.setattr(handed, "_systemd", silent)
    handed.settle(lead.on.config.state, time.time())
    assert lead.reads() == ""


def test_a_machine_that_is_not_heard_is_never_said_to_run_it(
    lead: Lead,
    manager: Manager,
    another: Callable[[str], Machine],
    later: Callable[[float], None],
) -> None:
    two = another("two")
    runs(two, lead, "check")
    two.look()
    lead.on.look()
    lead.on.meets(two)
    later(20 * MIN)
    said = lead.run()
    assert "nobody knows. two was last heard 20 min ago, and then it was running" in said  # fmt: skip


def test_what_should_be_through_by_now_is_said_once_with_how_it_stands(
    lead: Lead, manager: Manager, t3: Program, later: Callable[[float], None]
) -> None:
    lead.on.thread("alpha", state="completed", own=False)
    lead.on.look()
    lead.run("run", "--name", "check", "--by", "15m", "--", "true")
    lead.run("run", "--name", "quick", "--by", "40s", "--", "true")
    assert manager.timers()[-1] == 41, "somebody comes back in time"
    lead.run("forget", "quick")
    state = lead.on.config.state
    later(14 * MIN)
    handed.at_look(state)
    assert not t3.calls() and manager.timers()[-1] <= MIN + 5
    later(2 * MIN)
    for _ in range(3):
        handed.at_look(state)
        later(5 * MIN)
    (call,) = t3.calls()
    assert "check should have been through after 15 min: running for 16 min" in call
    id_ = next(iter(json.loads(lead.run("--json"))["out"]))["id"]
    over(lead.on, manager, id_)
    assert "check finished after" in lead.reads(), "its end comes all the same"


def test_what_is_late_goes_by_how_long_the_last_ones_took(
    lead: Lead, manager: Manager, later: Callable[[float], None]
) -> None:
    state = lead.on.config.state

    def goes(minutes: float, how: tuple[str, str, str] = OK, name: str = "check") -> str:  # fmt: skip
        said = json.loads(lead.run("run", "--json", "--name", name, "--", "true"))
        later(minutes * MIN)
        over(lead.on, manager, said["id"], how)
        lead.on.here()
        handed.settle(state, time.time())
        for _ in range(3):
            handed.at_look(state)
        lead.reads()
        return said["by"]

    # A little less than 12, because the real clock goes on as well, and one second more would be another minute.
    for minutes in (10, 8, 11.9, 9):
        assert not goes(minutes), "too few to know it"
    # Neither one that failed at once nor another piece of work says how long this one takes.
    goes(1, ("exit-code", "exited", "1"))
    goes(50, name="build")
    # Of these 60 minutes it has waited 49 for room.
    said = json.loads(lead.run("run", "--json", "--name", "check", "--", "true"))
    at = state / "handed/jobs" / said["id"] / "room.1"
    at.write_text(f"over\n0\n{49 * MIN}\n\n")
    later(60 * MIN)
    over(lead.on, manager, said["id"])
    lead.on.here()
    handed.settle(state, time.time())
    handed.at_look(state)
    lead.reads()
    said = lead.run("run", "--name", "check", "--", "true")
    assert "Usually half within 10 min, nine of ten within 12 min (the last 5)." in said
    assert "If it isn't through after 18 min, you hear that as well." in said
    assert manager.timers()[-1] <= handed.AGAIN_S + 1
    later(17 * MIN)
    assert lead.reads() == ""
    later(2 * MIN)
    assert "check should have been through after 18 min: running for 19 min" in lead.reads()  # fmt: skip
    # What somebody says themselves counts, and what is ended before that is never late.
    assert json.loads(lead.run("run", "--json", "--name", "check", "--by", "5m", "--", "true"))["by"] == 300  # fmt: skip
    assert "Usually" not in lead.run("run", "--name", "check", "--limit", "15m", "--", "true")  # fmt: skip
    assert "Usually" not in lead.run("run", "--", "check")
    # Without a name of its own it could be anything, so it says nothing of the next one either.
    with handed.reading(state) as db:
        assert db
        row = db.execute("SELECT folder FROM handed_out ORDER BY begun DESC LIMIT 1")
        assert row.fetchone() == ("",)


def test_a_worktree_that_is_gone_at_the_end_counts_for_its_project(lead: Lead) -> None:
    at = lead.on.thread("own")
    lead.on.here()
    assert handed.project(lead.on.config, at) == handed.project(lead.on.config, lead.on.root) != at  # fmt: skip


def test_what_waits_for_room_neither_runs_nor_is_it_late(
    lead: Lead,
    manager: Manager,
    later: Callable[[float], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lead.run("run", "--name", "check", "--by", "15m", "--", "true")
    id_ = json.loads(lead.run("--json"))["out"][0]["id"]
    folder = lead.on.config.state / "handed/jobs" / id_
    monkeypatch.setenv(handed.CARRIES, str(folder))
    handed.room("too few cores are idle")
    later(8 * MIN)
    handed.room("the load limit is reached")
    assert "check: has waited for room for 8 min and does not run yet: the load limit is reached" in lead.run()  # fmt: skip
    assert lead.reads() == ""
    later(12 * MIN)
    assert "check has waited for room for 20 min and does not run yet" in lead.reads()
    assert lead.reads() == "", "once"
    handed.room("")
    later(14 * MIN)
    assert "check: running for 34 min" in lead.run()
    assert lead.reads() == "", "it runs for 14 minutes, and 15 are usual"
    later(2 * MIN)
    assert "check should have been through after 15 min" in lead.reads()
    handed.room("", over=True)
    over(lead.on, manager, id_)
    said = lead.reads()
    assert re.search(r"check finished after 3[56] min \(20 min of it waiting for room\) \[", said)  # fmt: skip


def test_of_several_runs_one_that_runs_counts(
    lead: Lead, manager: Manager, monkeypatch: pytest.MonkeyPatch
) -> None:
    id_ = runs(lead.on, lead, "check")
    folder = lead.on.config.state / "handed/jobs" / id_
    for name, state in {"1": "over", "2": "waits"}.items():
        (folder / f"room.{name}").write_text(f"{state}\n{time.time()}\n0\nno cores\n")
    assert "waited for room" in lead.run()
    (folder / "room.3").write_text("runs\n0\n0\n\n")
    (folder / "room.4").write_text("half of")
    assert "running" in lead.run()


def test_a_machine_that_can_not_be_reached_is_said_once_with_all_that_is_out_there(
    lead: Lead,
    manager: Manager,
    another: Callable[[str], Machine],
    later: Callable[[float], None],
) -> None:
    two = another("two")
    for name in ("check", "build"):
        runs(two, lead, name)
    two.look()
    lead.on.look()
    lead.on.meets(two)
    later(40 * MIN)
    assert lead.reads(begins=True) == "", "this machine was asleep and has not tried"

    def lost(why: str, when: float = 0) -> None:
        with neighbours.writing(lead.on.config.state) as db:
            said = why, when or time.time(), two.id
            db.execute("UPDATE lines SET problem = ?, tried = ? WHERE id = ?", said)

    lost("no connection", time.time() - 39 * MIN)
    assert lead.reads() == "", "it has tried before it fell asleep, and not since"
    lost("no connection")
    said = lead.reads()
    assert "Nobody knows how these stand: check, build. two was last heard 40 min ago (no connection)." in said  # fmt: skip
    later(HOUR)
    assert lead.reads() == ""
    lost("")
    # Only this process has the pretended service manager, so it looks for the other machine.
    two.look()
    lead.on.meets(two)
    later(HOUR)
    lost("no connection")
    assert "Nobody knows how these stand" in lead.reads(), "it is lost once more"


def test_it_is_asked_directly_if_the_exchange_does_not_bring_it(
    lead: Lead, manager: Manager, another: Callable[[str], Machine]
) -> None:
    """T3's store on the other machine is broken, so that machine says nothing of itself."""
    two = another("two")
    id_ = runs(two, lead, "check")
    lead.on.meets(two)
    over(two, manager, id_, prints="bad=0\n")
    two.db.write_bytes(b"broken")
    lead.on.here()
    handed.fetch(lead.on.config, time.time())
    assert "check on two finished" in lead.reads()


def test_only_the_machine_itself_says_that_it_knows_nothing_of_it(
    lead: Lead,
    manager: Manager,
    another: Callable[[str], Machine],
    later: Callable[[float], None],
) -> None:
    two = another("two")
    id_ = runs(two, lead, "check")
    with handed.writing(two.config.state) as db:
        db.execute("DELETE FROM handed_jobs WHERE id = ?", (id_,))
    two.look()
    lead.on.look()
    lead.on.meets(two)
    later(5 * MIN)
    assert "check on two: running for 5 min as of 5 min ago" in lead.run()
    lead.on.here()
    handed.fetch(lead.on.config, time.time())
    assert "check on two: it never began, or is long gone" in lead.run()


def test_whoever_has_something_out_asks_again_by_the_clock(
    lead: Lead, manager: Manager, later: Callable[[float], None]
) -> None:
    state = lead.on.config.state
    handed.at_look(state)
    assert not manager.timers(), "nothing is out"
    id_ = runs(lead.on, lead, "check")
    for _ in range(20):
        handed.watch(state, time.time())
    assert len(manager.timers()) == 1, "one clock is enough"
    later(handed.AGAIN_S + 1)
    handed.watch(state, time.time())
    assert len(manager.timers()) == 2
    over(lead.on, manager, id_)
    assert "check finished" in lead.reads()
    later(handed.AGAIN_S + 1)
    handed.watch(state, time.time())
    assert len(manager.timers()) == 2, "all has been read"
    lead.run("begin", "never ended")
    asked = len(manager.timers())
    later(25 * HOUR)
    handed.at_look(state)
    assert len(manager.timers()) == asked, "nobody asks for it for ever"


def test_a_home_of_a_test_leaves_no_clock_behind(
    lead: Lead, manager: Manager, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs(lead.on, lead, "check")
    monkeypatch.setattr(handed, "_has_clock", HAS_CLOCK)
    handed.watch(lead.on.config.state, time.time())
    assert not manager.timers()


def test_what_is_out_on_a_machine_that_was_never_met_is_said_to_a_lead_that_rests(
    lead: Lead,
    manager: Manager,
    t3: Program,
    later: Callable[[float], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It was gone right after the start, or has no T3 and so is in no list."""

    def load(_: object) -> dict[str, Any]:
        return {"box": {}}

    def gone(_: object) -> trip.Machine:
        why = "echo 'ssh: connect to host box port 22: No route to host' >&2; exit 255"
        return trip.Machine(("sh", "-c", why), "python3", "uv", "~/x")

    monkeypatch.setattr(machines, "load", load)
    monkeypatch.setattr(machines, "reach", gone)
    lead.on.thread("alpha", state="completed", own=False)
    lead.on.look()
    state, now = lead.on.config.state, time.time()
    with handed.writing(state) as db:
        db.execute(
            "INSERT INTO handed_out(id, thread, kind, name, place, begun, longest, by, sure) VALUES(?, 'mcp:alpha', 'command', 'check', 'box', ?, 7200, 600, ?)",
            ("a" * 12, now, now),
        )
    later(11 * MIN)
    lead.on.here()
    handed.fetch(lead.on.config, time.time())
    handed.at_look(state)
    (call,) = t3.calls()
    assert "check on box should have been through after 10 min" in call
    later(25 * MIN)
    handed.fetch(lead.on.config, time.time())
    handed.at_look(state)
    call = t3.calls()[1]
    assert "Nobody knows how these stand: check. box was last heard 36 min ago (box can't be reached, so nothing was done there)." in call  # fmt: skip


def test_what_failed_before_the_last_word_of_a_machine_says_nothing(
    lead: Lead,
    manager: Manager,
    another: Callable[[str], Machine],
    later: Callable[[float], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A connection that broke once, days ago, and then this machine is asleep for a while."""

    def gone(*_: object) -> dict[str, Any]:
        raise handed.No("handed_not_there", "two can't be reached.")

    two, state = another("two"), lead.on.config.state
    id_ = runs(two, lead, "check")
    monkeypatch.setattr(handed, "there", gone)
    lead.on.here()
    handed.fetch(lead.on.config, time.time())
    over(two, manager, id_)
    two.look()
    lead.on.look()
    lead.on.meets(two)
    assert "check on two finished" in lead.reads()
    later(48 * HOUR)
    runs(two, lead, "build")
    later(35 * MIN)
    assert lead.reads(begins=True) == ""
    lead.on.here()
    handed.fetch(lead.on.config, time.time())
    assert "Nobody knows how these stand: build." in lead.reads(), "now it has tried"
    lead.run("forget", "build")
    lead.on.here()
    handed.fetch(lead.on.config, time.time())
    with handed.reading(state) as db:
        assert db and not db.execute("SELECT * FROM handed_unreached").fetchall()


@pytest.mark.parametrize("how", ["settledOverride", "archivedAt", "deletedAt"])
def test_whoever_is_settled_is_left_alone_and_nobody_comes_back_for_them(
    lead: Lead,
    manager: Manager,
    t3: Program,
    later: Callable[[float], None],
    how: str,
) -> None:
    over_: dict[str, Any] = {how: "settled"}
    lead.on.thread("alpha", state="completed", own=False, **over_)
    lead.on.look()
    over(lead.on, manager, runs(lead.on, lead, "check"))
    runs(lead.on, lead, "build")
    lead.run("run", "--by", "5m", "--name", "late", "--", "true")
    lead.on.here()
    state = lead.on.config.state
    for _ in range(3):
        handed.settle(state, time.time())
        handed.at_look(state)
        later(10 * MIN)
    assert not t3.calls()
    later(27 * HOUR)
    asked = len(manager.timers())
    handed.at_look(state)
    assert len(manager.timers()) == asked
    # Somebody writes to them all the same, and they go on.
    lead.on.thread("alpha", own=False)
    assert "check finished" in lead.reads(begins=True)


def test_nobody_comes_back_for_two_weeks_for_a_lead_that_t3_does_not_take(
    lead: Lead, manager: Manager, t3: Program, later: Callable[[float], None]
) -> None:
    lead.on.thread("alpha", state="completed", own=False)
    lead.on.look()
    lead.run("run", "--by", "5m", "--limit", "1h", "--name", "late", "--", "true")
    t3.works(False)
    lead.on.here()
    state = lead.on.config.state
    later(6 * MIN)
    handed.at_look(state)
    later(11 * MIN)
    handed.at_look(state)
    tried, asked = len(t3.calls()), len(manager.timers())
    assert tried == 2
    later(26 * HOUR)
    handed.at_look(state)
    assert (len(t3.calls()), len(manager.timers())) == (tried, asked)


def test_whoever_leads_in_the_place_of_another_one_hears_what_that_one_has_out(
    lead: Lead,
    manager: Manager,
    t3: Program,
    capsys: pytest.CaptureFixture[str],
    later: Callable[[float], None],
) -> None:
    """A lead hands over and settles. What it has started goes on."""
    lead.on.thread("next", state="completed", own=False)
    check, build = (runs(lead.on, lead, name) for name in ("check", "build"))
    lead.run("run", "--by", "5m", "--name", "late", "--", "true")
    lead.on.look()
    state, heir = lead.on.config.state, Lead(lead.on, "next", capsys)
    theirs = runs(lead.on, heir, "theirs")
    later(MIN)
    lead.on.here()
    old, new = ((lead.on.id, f"mcp:{name}") for name in ("alpha", "next"))
    desk.take_over(state, desk.world(state, lead.on.id), new, old, time.time())
    assert "build" in heir.run() and "nothing out" in lead.run()
    later(MIN)
    own = runs(lead.on, lead, "own")
    assert "own" in lead.run() and "own" not in heir.run()
    for id_ in (check, own):
        over(lead.on, manager, id_)
    # The old one still works. What it has started since then is its own.
    said = lead.reads()
    assert "own finished" in said and "check" not in said
    lead.on.thread("alpha", state="completed", own=False, settledOverride="settled")
    lead.on.look()
    handed.settle(state, time.time())
    handed.at_look(state)
    (call,) = t3.calls()
    assert "mcp:next" in call and "check finished" in call and "own" not in call
    later(5 * MIN)
    assert "late should have been through" in heir.reads()
    heir.run("stop", "build")
    # Taken back again, it is the other way round.
    desk.take_over(state, desk.world(state, lead.on.id), old, new, time.time())
    for id_ in (build, theirs):
        over(lead.on, manager, id_)
    assert heir.reads() == ""
    said = lead.reads()
    assert "build" in said and "theirs" in said


@pytest.mark.parametrize("moves", ["whoever leads now", "whoever led before"])
def test_a_desk_that_was_handed_over_is_found_also_after_a_move(
    lead: Lead,
    manager: Manager,
    another: Callable[[str], Machine],
    capsys: pytest.CaptureFixture[str],
    later: Callable[[float], None],
    moves: str,
) -> None:
    """First handed over, and then one of the two moves to another machine, where it has another address."""
    two = another("two")
    lead.on.thread("next", own=False)
    check = runs(lead.on, lead, "check")
    lead.on.look()
    later(MIN)
    old, new = ((lead.on.id, f"mcp:{name}") for name in ("alpha", "next"))
    state = lead.on.config.state
    desk.take_over(state, desk.world(state, lead.on.id), new, old, time.time())
    later(MIN)
    two.thread("delta", own=False)
    gone: dict[str, Any] = {"handoff": {"state": "departed", "environmentId": two.id, "threadId": "mcp:delta"}}  # fmt: skip
    lead.on.thread("next" if moves == "whoever leads now" else "alpha", own=False, **gone)  # fmt: skip
    lead.on.here()
    over(lead.on, manager, check)
    for machine in (two, lead.on):
        machine.look()
    two.meets(lead.on)
    lead.on.meets(two)
    here, there = Lead(lead.on, "next", capsys), Lead(two, "delta", capsys)
    hears, not_ = (there, here) if moves == "whoever leads now" else (here, there)
    assert "check" not in not_.reads()
    assert "check" in hears.reads()


def test_a_command_says_its_end_also_where_t3_is_broken(
    lead: Lead, manager: Manager, another: Callable[[str], Machine]
) -> None:
    two = another("two")
    id_ = runs(two, lead, "check")
    two.look()
    lead.on.look()
    lead.on.meets(two)
    two.db.write_bytes(b"broken")
    over(two, manager, id_)
    two.look()
    lead.on.meets(two)
    assert "check on two finished" in lead.reads()


def test_an_older_harness_can_not_take_anything_out_on_the_way(
    lead: Lead, manager: Manager
) -> None:
    """It hands on a part that it knows with the same number, but without what it doesn't know in it."""
    over(lead.on, manager, runs(lead.on, lead, "check"))
    lead.on.look()
    with neighbours.opened(lead.on.config.state) as db:
        assert db
        parts = neighbours_list.own(db, lead.on.id)
    assert not {"handed", "jobs", "turns"} & parts["threads"][1].keys()
    assert [job["name"] for job in parts[handed.PART][1]["jobs"]] == ["check"]
    assert handed.PART == neighbours_list.HANDED
    with pytest.raises(ValueError, match="no such part"):
        neighbours_list.plain("of a newer one", {})


def test_if_the_time_is_up_what_was_marked_as_read_is_said_all_the_same(
    lead: Lead, manager: Manager, monkeypatch: pytest.MonkeyPatch
) -> None:
    def slow(*_: object) -> str:
        time.sleep(3)
        return "never"

    lead.on.here()
    monkeypatch.setenv("T3CODE_THREAD_ID", "mcp:alpha")
    monkeypatch.setattr(waiting, "BESIDE", (lambda *_: "From the desk", slow))  # type: ignore[misc]
    state = lead.on.config.state
    began = time.monotonic()
    assert waiting.at_event("PostToolBatch", {}, state) == "From the desk"
    assert time.monotonic() - began < 2


@pytest.mark.parametrize("wrong", [sqlite3.OperationalError, migration_view.Late])
def test_what_goes_wrong_after_it_was_marked_as_read_takes_nothing_along(
    lead: Lead,
    manager: Manager,
    monkeypatch: pytest.MonkeyPatch,
    wrong: type[BaseException],
) -> None:
    def busy(*_: object) -> str:
        raise wrong

    over(lead.on, manager, runs(lead.on, lead, "check"))
    lead.on.here()
    monkeypatch.setenv("T3CODE_THREAD_ID", "mcp:alpha")
    monkeypatch.setattr(handed, "hint", busy)
    call = {"tool_name": "Bash", "tool_input": {"command": "nohup bash x.sh &"}}
    state = lead.on.config.state
    said = waiting.at_event("PostToolBatch", {"tool_calls": [call]}, state)
    assert "check finished" in said
    assert not waiting.at_event("PostToolBatch", {"tool_calls": [call]}, state)


def test_the_time_may_also_be_up_while_the_hook_writes_its_own_notes(
    lead: Lead, manager: Manager, monkeypatch: pytest.MonkeyPatch
) -> None:
    def late(*_: object, **__: object) -> None:
        raise migration_view.Late

    over(lead.on, manager, runs(lead.on, lead, "check"))
    lead.on.here()
    monkeypatch.setenv("T3CODE_THREAD_ID", "mcp:alpha")
    state = lead.on.config.state
    with waiting._kept(state, "mcp:alpha") as kept:  # pyright: ignore[reportPrivateUsage]
        assert kept is not None
        kept["notes"] = ["A note from before"]
    with monkeypatch.context() as patch:
        patch.setattr(files, "atomic_write", late)
        said = waiting.at_event("UserPromptSubmit", {}, state)
    assert "check finished" in said and "A note from before" not in said
    # What nobody could note comes at the next step, and what was said does not come again.
    said = waiting.at_event("UserPromptSubmit", {}, state)
    assert "check" not in said and "A note from before" in said


def test_a_step_does_not_wait_for_somebody_who_writes(
    lead: Lead, manager: Manager
) -> None:
    """The signal that ends a hook after half a second can't interrupt a wait inside the store."""
    state = lead.on.config.state
    for name in ("check", "build"):
        id_ = runs(lead.on, lead, name)
        over(lead.on, manager, id_)
        if name == "check":
            handed.settle(state, time.time())
    with closing(sqlite3.connect(handed.store(state))) as db:
        db.execute("BEGIN IMMEDIATE")
        began = time.monotonic()
        with pytest.raises(sqlite3.OperationalError):
            lead.reads()
        assert time.monotonic() - began < 1
    said = lead.reads()
    assert "check finished" in said and "build finished" in said


def test_two_that_tell_at_the_same_moment_wake_once(
    lead: Lead, manager: Manager, t3: Program
) -> None:
    lead.on.thread("alpha", state="completed", own=False)
    lead.on.look()
    over(lead.on, manager, runs(lead.on, lead, "check"))
    lead.on.here()
    state = lead.on.config.state
    handed.settle(state, time.time())
    with files.exclusive_lock(handed.store(state).parent / "tells.lock"):
        held = subprocess.run(
            [sys.executable, "-c", "from pathlib import Path; import sys; from harness_core import handed; handed.at_look(Path(sys.argv[1]))", str(state)],
            timeout=30,
        )  # fmt: skip
        assert not held.returncode and not t3.calls()
    handed.at_look(state)
    assert len(t3.calls()) == 1


def test_a_clock_that_could_not_be_set_is_set_the_next_time(
    lead: Lead, manager: Manager
) -> None:
    state = lead.on.config.state
    runs(lead.on, lead, "check")
    manager.refuses = "no bus"
    handed.watch(state, time.time())
    manager.refuses = ""
    handed.watch(state, time.time())
    handed.watch(state, time.time())
    assert len(manager.timers()) == 2


def test_a_mac_has_a_clock_as_well(
    lead: Lead, manager: Manager, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs(lead.on, lead, "check")
    began: list[list[str]] = []

    def none(*_: str, seconds: float = 20) -> subprocess.CompletedProcess[str]:
        raise handed.No("handed_no_manager", "none")

    def start(argv: list[str], **_: object) -> None:
        began.append(argv)

    monkeypatch.setattr(handed, "_systemd", none)
    monkeypatch.setattr(subprocess, "Popen", start)
    handed.watch(lead.on.config.state, time.time())
    (argv,) = began
    assert argv[0] == "/bin/sh" and argv[4] == str(handed.AGAIN_S)
    assert "refused" not in lead.run()
    assert "no systemd" not in lead.run()


def test_no_answer_from_the_other_machine_is_no_answer(
    lead: Lead,
    manager: Manager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def load(_: object) -> dict[str, Any]:
        return {"two": {}}

    def through(command: str) -> Callable[[object], trip.Machine]:
        return lambda _: trip.Machine(("sh", "-c", command), "python3", "uv", "~/x")

    monkeypatch.setattr(machines, "load", load)
    said = {
        "exit 0": "broke off without an answer. Nobody knows",
        "exit 255": "broke off without an answer. Nobody knows",
        "echo 'ssh: connect to host two port 22: No route to host' >&2; exit 255": "nothing was done there",
        "exit 2": "too old",
        "exit 127": "no harness there",
    }
    for command, words in said.items():
        monkeypatch.setattr(machines, "reach", through(command))
        assert words in lead.run("run", "--on", "two", "--", "true", ok=False)
    listed = lead.run()
    assert "Still out (2)" in listed, "only what may have begun stays open"
    assert listed.count("Nobody knows whether it began") == 2


def test_a_refusal_leaves_nothing_behind(lead: Lead, manager: Manager) -> None:
    manager.refuses = "Unit already exists"
    assert "It did not begin: Unit already exists" in lead.run("run", "--", "true", ok=False)  # fmt: skip
    assert "There is no folder" in lead.run("run", "--in", "/nowhere", "--", "true", ok=False)  # fmt: skip
    assert "nothing out" in lead.run()


def test_what_looks_like_a_password_stays_on_its_machine(
    lead: Lead, manager: Manager
) -> None:
    key = "ghp_" + "a1B2" * 9
    id_ = runs(lead.on, lead, "check")
    over(lead.on, manager, id_, prints=f"done\nthe token is {key}\n")
    said = lead.reads()
    assert "looks like a password, so it stays there" in said
    rows = handed.everywhere(lead.on.config.state, time.time())
    assert key not in json.dumps(rows)
    assert "leave it out" in lead.run("run", "--name", key, "--", "true", ok=False)


def test_a_script_whose_last_line_looks_like_a_password_ends_all_the_same(
    lead: Lead, manager: Manager
) -> None:
    key = "ghp_" + "a1B2" * 9
    lead.run("begin", "night check")
    lead.run("end", "night check", "--code", "1", "--said", f"token {key}", "--result", f"/tmp/{key}")  # fmt: skip
    said = lead.reads()
    assert "night check FAILED (exit 1)" in said and key not in said
    assert "Its last line looks like a password, so it stays there." in said
    assert "The name of its file looks like a password" in said


def test_the_name_of_a_command_never_says_what_it_was_given(
    lead: Lead, manager: Manager
) -> None:
    said = lead.run("run", "--", "/usr/bin/curl -H 'X-Key: summer' example.org")
    assert said.startswith("curl runs") and "summer" not in said


def test_a_script_that_is_started_in_another_way_says_its_end_itself(
    lead: Lead, manager: Manager, later: Callable[[float], None]
) -> None:
    lead.run("begin", "night check")
    assert "still out" in lead.run("begin", "night check", ok=False)
    later(60 * MIN)
    handed.settle(lead.on.config.state, time.time())
    assert lead.reads() == "", "it has no service that could be gone"
    lead.run("end", "night check", "--code", "1", "--said", "2 of 90 tests failed")
    said = lead.reads()
    assert "night check FAILED (exit 1) after 1 h" in said
    assert "2 of 90 tests failed" in said
    assert "Nothing called night check" in lead.run("end", "night check", "--code", "0", ok=False)  # fmt: skip


def test_a_file_that_was_to_come_is_looked_for(
    lead: Lead, manager: Manager, tmp_path: Path
) -> None:
    (tmp_path / "there.md").write_text("12345")
    (tmp_path / "empty.md").touch()
    for name, words in {
        "there.md": "is there, 5 bytes",
        "empty.md": "is there, but EMPTY",
        "not.md": "is NOT there",
    }.items():
        over(lead.on, manager, runs(lead.on, lead, "x", promised=str(tmp_path / name)))
        assert f"{name} {words}" in lead.reads()


def test_what_is_left_running_is_named_and_is_not_finished(
    lead: Lead, manager: Manager
) -> None:
    id_ = runs(lead.on, lead, "x", promised="report.json", folder=str(lead.on.root))
    (lead.on.config.state / "handed/jobs" / id_ / "left").write_text("node\nps\n")
    # It is named by the folder of the command, and looked for from anywhere.
    (lead.on.root / "report.json").write_text("{}")
    over(lead.on, manager, id_)
    said = lead.reads()
    assert "x has ended, and what it had left running was ENDED with it" in said
    assert "Left running: node" in said and "finished" not in said
    assert f"{lead.on.root}/report.json is there, 2 bytes" in said


def test_a_step_never_asks_the_manager_and_says_what_fits(
    lead: Lead, manager: Manager, later: Callable[[float], None]
) -> None:
    ids = [runs(lead.on, lead, f"part {n}") for n in range(handed.SHOWN + 2)]
    runs(lead.on, lead, "goes on")
    for id_ in ids:
        over(lead.on, manager, id_)
    later(2 * MIN)
    manager.calls.clear()
    assert lead.reads(room=100) == ""
    first = lead.reads()
    assert first.count("finished") == handed.SHOWN and "2 more" in first
    assert lead.reads().count("finished") == 2
    assert not manager.calls


@pytest.mark.parametrize("name", ["night check", "the `whole` set", "$(date)", "-night"])  # fmt: skip
def test_the_command_for_its_end_can_be_pasted_whatever_the_name(
    lead: Lead, name: str
) -> None:
    said = lead.run("begin", "--", name).strip()
    called, end = said.partition(" is out")[0], said.partition("on this machine: ")[2]
    ask = ["/bin/bash", "-c", f'harness() {{ printf "%s\\n" "$@"; }}; {end}']
    given = subprocess.run(ask, capture_output=True, text=True, timeout=10).stdout
    assert "Whoever handed it out hears it now" in lead.run(*given.splitlines()[1:])
    assert f"{called} finished" in lead.reads()


def test_it_is_read_at_the_one_place_for_that(lead: Lead, manager: Manager) -> None:
    over(lead.on, manager, runs(lead.on, lead, "check"))
    lead.on.here()
    said: list[str] = []
    for tell in waiting.BESIDE:
        # One that can't say anything here takes nothing from the others.
        with suppress(HarnessError):
            said.append(tell(lead.on.config.state, "mcp:alpha", time.time(), False, 9000))  # fmt: skip
    assert sum("check finished" in one for one in said) == 1


def test_what_ended_before_an_update_comes_with_the_first_meeting_after_it(
    lead: Lead,
    another: Callable[[str], Machine],
    manager: Manager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The other machine was updated first. The one of the lead refuses the part that it doesn't know, and is updated then."""
    two = another("two")
    id_ = runs(two, lead, "check")
    over(two, manager, id_)
    two.look()
    lead.on.look()
    plain, door = neighbours_list.plain, neighbours_list.DOOR

    def before(name: str, said: dict[str, Any]) -> dict[str, Any]:
        if name == handed.PART:
            raise ValueError("no such part")
        return plain(name, said)

    def kept() -> dict[str, int]:
        with closing(sqlite3.connect(neighbours.store(lead.on.config.state))) as db:
            rows = db.execute("SELECT name, said FROM parts WHERE machine = ?", (two.id,))  # fmt: skip
            return {name: neighbours_list.door_of(said) for name, said in rows}

    with monkeypatch.context() as older:
        older.setattr(neighbours_list, "plain", before)
        older.setattr(neighbours_list, "DOOR", door - 1)
        neighbours_list._known.cache_clear()  # pyright: ignore[reportPrivateUsage]
        lead.on.meets(two)
        assert handed.PART not in kept() and kept()["threads"] == door - 1
    neighbours_list._known.cache_clear()  # pyright: ignore[reportPrivateUsage]
    # Nothing is new on the other machine since.
    lead.on.meets(two)
    assert kept() == dict.fromkeys(kept(), door) and handed.PART in kept()
    assert "check on two finished" in lead.reads()


def test_what_the_teller_of_an_end_has_started_goes_on_after_it(
    lead: Lead, manager: Manager
) -> None:
    """At night the end of a command is the only look for hours. It lets somebody sleep until the next stopped thread is due,
    and the service manager would end that one together with the service."""
    id_ = runs(lead.on, lead, "check")
    state = lead.on.config.state
    [starts] = [call for call in manager.calls if "--service-type=exec" in call]
    assert not any("KillMode" in one for one in starts), "a command leaves nothing behind"  # fmt: skip
    script = (state / "handed/jobs" / id_ / "end.sh").read_text()
    [last] = [line for line in script.splitlines() if line.startswith("exec ")]
    manager.calls.clear()
    handed.tell_soon(state)
    handed.watch(state, time.time(), 30)
    calls = [*manager.calls, tuple(shlex.split(last)[1:])]
    assert len(calls) == 3
    for call in calls:
        assert "--property=KillMode=process" in call[: call.index("--")]


def test_whoever_starts_something_in_the_old_way_is_told_of_this_one_once(
    lead: Lead, manager: Manager, monkeypatch: pytest.MonkeyPatch
) -> None:
    lead.on.here()
    monkeypatch.setenv("T3CODE_THREAD_ID", "mcp:alpha")

    def step(command: object, event: str = "PostToolBatch") -> str:
        call = {"tool_name": "Bash", "tool_input": {"command": command}}
        said = {"tool_calls": [call]} if event == "PostToolBatch" else call
        return waiting.at_event(event, said, lead.on.config.state)

    assert not step("git log --oneline")
    assert not step("harness handed run --on two -- systemd-run --version")
    assert "harness handed run" in step("ssh two 'nohup bash check.sh > out &'")
    assert not step("ssh two 'nohup bash other.sh > out &'")
    monkeypatch.setenv("T3CODE_THREAD_ID", "mcp:codex")
    assert "harness handed run" in step(["bash", "-lc", "swctl run --name x -- y"], waiting.STEP)  # fmt: skip


def test_whoever_waits_no_more_hears_nothing(lead: Lead, manager: Manager) -> None:
    id_ = runs(lead.on, lead, "check")
    lead.run("forget", "check")
    over(lead.on, manager, id_)
    assert lead.reads(begins=True) == ""
    assert "nothing called other" in lead.run("forget", "other", ok=False)


def test_what_ended_long_ago_goes_with_what_it_printed(
    lead: Lead, manager: Manager, later: Callable[[float], None]
) -> None:
    id_ = runs(lead.on, lead, "old")
    over(lead.on, manager, id_)
    lead.reads()
    later(handed.KEPT_S + 60)
    runs(lead.on, lead, "new")
    assert not (lead.on.config.state / "handed/jobs" / id_).exists()


@pytest.mark.parametrize(
    "wrong",
    [
        {"how": "all good"},
        {"kind": "order"},
        {"code": "0"},
        {"code": 10**9},
        {"ended": "now"},
        {"id": "../../x"},
        {"giver": 5},
    ],
)
def test_the_door_takes_only_what_has_the_right_form(wrong: dict[str, Any]) -> None:
    row = {
        **{"id": "a" * 12, "giver": "environment-one\tmcp:alpha", "kind": "command"},
        **{"name": 'a "b"\nc', "begun": 1.0, "ended": 2.0, "how": "finished"},
        **{
            "code": 0,
            "said": "x\ny",
            "result": "",
            "waited": 0.0,
            "waits": 0.0,
            "why": "",
        },
    }
    good = neighbours_list.plain_jobs([row])
    assert len(good) == 1 and "\n" not in good[0]["name"] + good[0]["said"]
    assert neighbours_list.plain_jobs([{**row, **wrong}, row]) == good


def _manager_answers() -> bool:
    env = {**os.environ, "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}"}
    try:
        ran = subprocess.run(["systemctl", "--user", "show", "--property=Version"], env=env, capture_output=True, timeout=5)  # fmt: skip
        lingers = subprocess.run(["loginctl", "show-user", str(os.getuid()), "--property=Linger"], capture_output=True, text=True, timeout=5)  # fmt: skip
    except OSError, subprocess.SubprocessError:
        return False
    return ran.returncode == 0 and "no" not in lingers.stdout


@pytest.fixture
def cleared(lead: Lead) -> Iterator[None]:
    """Nothing of it is there after the test, also none of its clocks."""
    yield
    left = f"{handed._prefix(lead.on.config.state)}*"  # pyright: ignore[reportPrivateUsage]
    handed._systemd("systemctl", "--user", "stop", "--all", left)  # pyright: ignore[reportPrivateUsage]


@pytest.mark.skipif(not _manager_answers(), reason="no service manager of this user")
@pytest.mark.usefixtures("cleared")
def test_the_real_manager_says_how_each_one_ended(
    lead: Lead, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Nothing here is to go on after the test, so nobody looks around on this machine.
    monkeypatch.setenv("HARNESS_RADAR", "0")
    lead.on.root = lead.on.home / "a $folder with 100% 'odd' names"
    lead.on.root.mkdir()
    for name, command in {
        "green": ("printf", "%s|", "a b", "$HOME", "100%"),
        "three": ("echo oh; exit 3",),
        "folder": ('basename "$PWD"',),
        "leaves": ("sleep 60 & echo started",),
        "stops": ("sleep 60",),
    }.items():
        lead.run("run", "--name", name, "--", *command)
    lead.run("run", "--name", "slow", "--limit", "1s", "--", "sleep", "60")
    lead.run("stop", "stops")
    until, said = time.time() + 20, ""
    while time.time() < until and said.count("after") < 6:
        said += lead.reads(begins=True)
        time.sleep(0.2)
    assert "green finished after 0 s" in re.sub(r"after \d s", "after 0 s", said)
    assert '"a b|$HOME|100%|"' in said
    assert "three FAILED (exit 3)" in said
    assert "a $folder with 100%" in said
    assert "Left running: sleep" in said
    assert "stops was stopped" in said
    assert "slow was ENDED by its time limit" in said
    assert "a b|$HOME|100%|" in lead.run("show", "green")
