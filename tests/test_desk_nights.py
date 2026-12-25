"""Nights on which nobody works anywhere, and something is still to be said. All of it is invented, and nothing asks a real T3."""

import os
import sqlite3
import subprocess
import threading
import time
from collections.abc import Callable
from typing import Any

import pytest
from tests.test_desk import Desk, gets, ids, launched, slow
from tests.test_desk import later as later
from tests.test_desk import lead as lead
from tests.test_desk import writer as writer
from tests.test_desk_outside import FULL, HOUR, REFUSED, both, due, person, sees, stops
from tests.test_desk_outside import by_day as by_day
from tests.test_desk_outside import phone as phone
from tests.test_neighbours import Machine, stamp
from tests.test_neighbours import another as another
from tests.test_neighbours import ends as ends
from tests.test_neighbours import one as one
from tests.test_waiting import ME, MIN
from tests.test_waiting import queue as queue
from tests.test_who_hears_t3 import Program
from tests.test_who_hears_t3 import t3 as t3

import harness_cli
from harness_core import (
    desk,
    migration_view,
    neighbours,
    stopped,
    threads,
    who_hears,
)

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")

type Later = Callable[[float], None]


# ---- Somebody is always awake as long as something is still to come -----------------------------------------------------


def test_what_stops_right_before_the_night_begins_is_said_in_the_night(
    lead: Desk,
    t3: Program,
    phone: Program,
    later: Later,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At 22:57 the phone waits for 5 minutes, and at 23:02 it is to wait for 15."""
    night = time.time() + 9 * MIN

    def together(now: float) -> int:
        return 900 if now >= night else 300

    monkeypatch.setattr(stopped, "_together", together)
    person(lead.on, "own")
    for name in ("alpha", "beta"):
        lead.on.runs(name, "completed")
    stops(lead.on, "own", REFUSED)
    later(6 * MIN)
    sees(lead.on)
    later(5 * MIN)
    sees(lead.on)
    assert phone.calls() == []
    waited = 0.0
    while not phone.calls() and waited < HOUR:
        waited += (left := due(lead.on) + 1)
        later(left)
        sees(lead.on)
    assert len(phone.calls()) == 1 and waited < 11 * MIN


@pytest.mark.parametrize("wrong", ["T3 can't be read", "the store is busy"])
def test_whatever_goes_wrong_somebody_looks_again(
    wrong: str,
    lead: Desk,
    writer: Desk,
    t3: Program,
    later: Later,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lead.on.runs("alpha", "completed")
    stops(lead.on, "beta", REFUSED)
    later(6 * MIN)
    lead.on.look()

    def no(_: object) -> bool:
        return False

    def busy(*_: object) -> str:
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        if wrong == "the store is busy":
            patch.setattr(stopped, "_tells", busy)
        else:
            patch.setattr(who_hears, "fresh", no)
        stopped.tells(lead.on.config.state, time.time())
    assert t3.calls() == [] and 0 < due(lead.on) <= 5 * MIN
    assert "Nobody can be woken from here" in writer.run()
    later(due(lead.on) + 1)
    sees(lead.on)
    assert len(t3.calls()) == 1
    assert "Nobody can be woken from here" not in writer.run()


@pytest.mark.parametrize("what", ["limit", "rests", "from another machine"])
def test_t3_that_restarts_during_a_look_leaves_somebody_awake(
    what: str,
    lead: Desk,
    writer: Desk,
    t3: Program,
    another: Callable[[str], Machine],
    later: Later,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The look itself can't read T3, so nobody knows how the lead is."""
    if what == "rests":
        writer.say("Half done")
        lead.on.look()
        desk.seen(lead.on.config.state, (lead.on.id, ME), *desk.world(lead.on.config.state, lead.on.id).of((lead.on.id, ME)), time.time())  # fmt: skip
    lead.on.runs("alpha", "completed")
    lead.on.runs("beta", "completed")
    if what == "limit":
        stops(lead.on, "beta", FULL)
    if what == "from another machine":
        two = another("two")
        launched(two, "gamma", "STOCK: counts", ME, lead.on.id)
        stops(two, "gamma", REFUSED)
        two.look()
        lead.on.look()
        lead.on.meets(two)
    sees(lead.on)
    later(31 * MIN if what == "rests" else 6 * MIN)

    def restarts(_: float) -> threads.Look:
        return threads.Look(lead.on.id, [], {}, {}, "T3 cannot be read there now")

    with monkeypatch.context() as patch:
        patch.setattr(threads, "look", restarts)
        sees(lead.on)
    assert t3.calls() == [] and 0 < due(lead.on) <= 5 * MIN
    later(due(lead.on) + 1)
    sees(lead.on)
    assert len(t3.calls()) == 1


@pytest.mark.parametrize("state", ["running", "completed"])
def test_a_machine_that_goes_silent_later_is_noticed_where_the_thread_is(
    state: str,
    lead: Desk,
    t3: Program,
    phone: Program,
    another: Callable[[str], Machine],
    later: Later,
) -> None:
    """Its lead is well when it stops, and then the other machine is switched off."""
    two = another("two")
    two.thread("boss", own=False)
    two.runs("boss", state)
    launched(lead.on, "gamma", "STOCK: counts", "mcp:boss", two.id)
    two.look()
    for name in ("alpha", "beta"):
        lead.on.runs(name, "completed")
    lead.on.look()
    lead.on.meets(two)
    later(5 * MIN)
    stops(lead.on, "gamma", REFUSED)
    waited = 0.0
    while waited < 3 * HOUR:
        sees(lead.on)
        if phone.calls():
            break
        assert due(lead.on) < float("inf"), f"after {waited / MIN:.0f} min"
        if not waited and state == "running":
            assert due(lead.on) > 10 * MIN, "whoever works reads it by themselves"
        # The other one is asked again before anybody calls it silent.
        assert due(lead.on) <= 20 * MIN or waited > 20 * MIN
        waited += (left := due(lead.on) + 1)
        later(left)
    [call] = phone.calls()
    assert "A lead that others wait for can't be reached" in call
    assert 80 * MIN < waited < 120 * MIN


def test_leads_that_were_left_for_the_next_look_get_one(
    lead: Desk,
    writer: Desk,
    t3: Program,
    later: Later,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T3 is slow, and this look has no time for more."""
    lead.on.runs("alpha", "completed")
    stops(lead.on, "beta", FULL)
    later(6 * MIN)
    with monkeypatch.context() as patch:
        patch.setattr(stopped, "LONG_S", -1)
        sees(lead.on)
    assert t3.calls() == [] and 0 < due(lead.on) <= 5 * MIN


def test_whoever_wakes_up_leaves_the_place_free_for_the_next_one(
    lead: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The look that it starts sets the next alarm, and may be done before it is gone."""
    lead.on.here()
    state, free, began = lead.on.config.state, list[bool](), list[str]()
    monkeypatch.delenv(stopped.OFF, raising=False)

    def spread(_: object, now: float) -> None:
        free.append(stopped.nobody_sleeps(state))

    def away(code: str, *args: str) -> None:
        began.append(code)

    monkeypatch.setattr(desk, "spread", spread)
    monkeypatch.setattr(migration_view, "away", away)
    monkeypatch.setattr(stopped, "STEP_S", 0.01)
    stopped.wakes_at(state, time.time() - 1)
    began.clear()
    stopped.sleeps(str(state))
    assert free == [True] and began == []

    def meanwhile(_: object, now: float) -> None:
        # Somebody has set it while the last one was still there, and began nobody for that reason.
        os.utime(stopped.alarm(state), (now + 200, now + 200))

    monkeypatch.setattr(desk, "spread", meanwhile)
    os.utime(stopped.alarm(state), (1, 1))
    stopped.sleeps(str(state))
    assert len(began) == 1 and "sleeps" in began[0]
    assert 190 < due(lead.on) <= 200, "and nobody has taken it away"


def test_the_machine_of_whoever_is_above_is_awake_when_the_hour_is_over(
    lead: Desk, t3: Program, another: Callable[[str], Machine], later: Later
) -> None:
    """A thread and its lead stopped on one machine, and whoever leads them rests on another one."""
    two = another("two")
    launched(two, "middle", "STOCK, all of it", ME, lead.on.id)
    launched(two, "gamma", "STOCK: counts", "mcp:middle")
    for name in ("middle", "gamma"):
        stops(two, name, REFUSED)
    for name in ("alpha", "beta"):
        lead.on.runs(name, "completed")
    two.look()
    lead.on.look()
    lead.on.meets(two)
    later(6 * MIN)
    sees(lead.on)
    [call] = t3.calls()
    assert "STOCK, all of it IS STUCK" in call or "STOCK IS STUCK" in call
    assert 50 * MIN < due(lead.on) <= 55 * MIN
    later(due(lead.on) + 1)
    # The other machine was heard since then.
    with neighbours.writing(lead.on.config.state) as db:
        db.execute("UPDATE machines SET heard = ?", (time.time(),))
    sees(lead.on)
    assert len(t3.calls()) == 2


@pytest.mark.parametrize("state", ["queued", "running"])
def test_as_long_as_a_thread_works_or_is_about_to_somebody_looks(state: str, lead: Desk) -> None:  # fmt: skip
    for name in ("alpha", "beta"):
        lead.on.runs(name, "completed")
    lead.on.runs("beta", state)
    sees(lead.on)
    assert 290 < due(lead.on) <= 300


def test_a_report_to_a_lead_that_is_settled_there_wakes_whoever_is_above_here(
    lead: Desk,
    t3: Program,
    another: Callable[[str], Machine],
    later: Later,
) -> None:
    two = another("two")
    launched(two, "middle", "STOCK, all of it", ME, lead.on.id)
    launched(two, "gamma", "STOCK: counts", "mcp:middle")
    two.look()
    Desk(two, "gamma", lead.cap).say("Half done")
    two.thread("middle", own=False, settledOverride="settled")
    two.runs("gamma", "completed")
    two.look()
    for name in ("alpha", "beta"):
        lead.on.runs(name, "completed")
    # Within two minutes the one in the middle could still be new there.
    later(5 * MIN)
    slow(two, 5 * MIN)
    lead.on.look()
    lead.on.meets(two)
    stopped.tells(lead.on.config.state, time.time())
    assert 23 * MIN < due(lead.on) <= 25 * MIN


# ---- What two do at the same moment -------------------------------------------------------------------------------------


def test_two_that_note_the_same_deaf_lead_do_not_stop_each_other(
    lead: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    lead.on.here()
    state, real, meet = lead.on.config.state, stopped._told, threading.Barrier(2)  # pyright: ignore[reportPrivateUsage]
    with desk.writing(state):
        pass

    def told(where: Any) -> Any:
        found = real(where)
        meet.wait(5)
        return found

    monkeypatch.setattr(stopped, "_told", told)
    out: list[object] = []

    def notes(now: float) -> None:
        try:
            out.append(stopped._deaf(state, {ME}, {ME}, now))  # pyright: ignore[reportPrivateUsage]
        except sqlite3.Error as exc:
            out.append(exc)

    both_ = [threading.Thread(target=notes, args=(now,)) for now in (1000.0, 1001.0)]
    for thread in both_:
        thread.start()
    for thread in both_:
        thread.join()
    assert all(isinstance(one, dict) for one in out), out
    assert len(out) == 2


# ---- The phone rings only for what nobody else hears --------------------------------------------------------------------


def test_a_question_that_a_message_has_brought_never_rings(
    lead: Desk, writer: Desk, t3: Program, phone: Program, later: Later
) -> None:
    """The lead has it in its conversation and rests all the same."""
    said = writer.say("--word", "Blue?", "--until-then", "I take green")
    [id_] = set(ids(said))
    gets(lead.on, "alpha", "beta", f"ORDERS NEEDS YOUR WORD: Blue? (harness desk answer {id_})")  # fmt: skip
    lead.on.runs("alpha", "completed")
    later(11 * MIN)
    sees(lead.on)
    assert " · read · " in writer.run()
    later(HOUR)
    both(lead.on, later)
    assert t3.calls() == phone.calls() == []


def test_a_lead_that_could_be_woken_after_all_does_not_ring(
    lead: Desk, writer: Desk, t3: Program, phone: Program, later: Later
) -> None:
    t3.works(False)
    stops(lead.on, "beta", REFUSED)
    lead.on.runs("alpha", "completed")
    later(6 * MIN)
    sees(lead.on)
    later(61 * MIN)
    t3.works(True)
    sees(lead.on)
    told = stopped._told(lead.on.config.state)  # pyright: ignore[reportPrivateUsage]
    assert ("", "ring") not in told and (ME, "deaf") not in told
    both(lead.on, later)
    assert len(t3.calls()) == 2 and phone.calls() == []


def test_only_threads_that_wait_now_are_counted(
    lead: Desk, writer: Desk, t3: Program, phone: Program, later: Later
) -> None:
    person(lead.on, "alpha")
    for color in ("Blue?", "Red?", "Green?"):
        writer.say("--word", color, "--until-then", "I go on")
    for id_ in {ask.id for ask in desk.world(lead.on.config.state, lead.on.id).asks}:
        lead.run("answer", id_, "Yes")
    stops(lead.on, "alpha", REFUSED)
    later(6 * MIN)
    both(lead.on, later)
    assert "|A thread has stopped with an error. Open T3" in phone.calls()[0]


def test_one_thread_with_two_questions_waits_once(
    lead: Desk, writer: Desk, t3: Program, phone: Program, later: Later
) -> None:
    person(lead.on, "alpha")
    writer.say("--word", "Blue?", "--until-then", "I go on")
    writer.say("--stuck", "No disk")
    stops(lead.on, "alpha", REFUSED)
    later(11 * MIN)
    both(lead.on, later)
    assert "with an error, and 1 more waits for it. Open T3" in phone.calls()[0]


def test_a_child_of_a_lead_that_stopped_as_well_is_said_after_an_hour(
    lead: Desk, writer: Desk, t3: Program, phone: Program, later: Later
) -> None:
    """T3 brings its end to whoever delegated it. That one doesn't go on."""
    person(lead.on, "alpha")
    child = {"parentThreadId": ME, "relationshipToParent": "subagent"}
    lead.on.thread("child", own=False, lineage=child)
    for name in ("child", "alpha"):
        stops(lead.on, name, REFUSED)
    state = lead.on.config.state

    def seen() -> set[str]:
        lead.on.look()
        return {ask.sender[1] for ask in desk.world(state, lead.on.id).asks}

    later(6 * MIN)
    assert seen() == {ME}
    later(HOUR)
    assert seen() == {ME, "mcp:child"}


def test_a_thread_beside_its_parent_is_no_child_that_t3_brings(
    lead: Desk, writer: Desk, later: Later
) -> None:
    """T3 notes a parent for others too. Only of its own children it tells how they ended."""
    beside = {"parentThreadId": ME, "relationshipToParent": "fork"}
    launched(lead.on, "gamma", "STOCK: counts", ME)
    lead.on.thread("gamma", own=False, lineage=beside)
    stops(lead.on, "gamma", REFUSED)
    lead.on.look()
    later(6 * MIN)
    assert "IS STUCK" in lead.reads()


def test_if_no_phone_has_shown_it_the_desk_says_so(
    lead: Desk, writer: Desk, t3: Program, phone: Program, later: Later
) -> None:
    person(lead.on, "own")
    stops(lead.on, "own", REFUSED)
    phone.works(False)
    later(6 * MIN)
    both(lead.on, later)
    said = "The owner's phone has not shown it yet"
    assert said in lead.run()
    sees(lead.on)
    assert said in lead.run(), "a look that has nothing to do takes it not away"
    phone.works(True)
    later(11 * MIN)
    sees(lead.on)
    assert said not in lead.run()


def test_what_no_phone_has_shown_is_forgotten_when_it_holds_no_longer(
    lead: Desk, writer: Desk, t3: Program, phone: Program, later: Later
) -> None:
    person(lead.on, "own")
    stops(lead.on, "own", REFUSED)
    phone.works(False)
    later(6 * MIN)
    both(lead.on, later)
    assert "has not shown it yet" in lead.run()
    lead.on.runs("own", "running")
    sees(lead.on)
    assert "has not shown it yet" not in lead.run()


def shell(on: Desk, monkeypatch: pytest.MonkeyPatch, *args: str) -> str:
    on.on.here()
    monkeypatch.delenv("T3CODE_THREAD_ID", raising=False)
    on.cap.readouterr()
    assert harness_cli.main(["desk", *args]) == 0
    return on.cap.readouterr().out


def test_what_rang_the_phone_can_be_seen_and_answered_at_a_shell(
    lead: Desk,
    writer: Desk,
    t3: Program,
    phone: Program,
    later: Later,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """There is a lead, but it can't be woken."""
    t3.works(False)
    writer.say("--word", "Blue?", "--until-then", "I take green")
    lead.on.runs("alpha", "completed")
    later(11 * MIN)
    sees(lead.on)
    assert "Blue?" not in shell(lead, monkeypatch), "it is tried"
    later(61 * MIN)
    both(lead.on, later)
    assert "can't be reached" in phone.calls()[0]
    said = shell(lead, monkeypatch)
    assert "ORDERS NEEDS YOUR WORD" in said
    [id_] = set(ids(said))
    shell(lead, monkeypatch, "answer", id_, "Yes, blue")
    assert "Yes, blue" in writer.reads()


def test_a_shell_knows_what_t3_knows_now(
    lead: Desk, writer: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Somebody has just settled the lead, and no look has seen it yet."""
    person(lead.on, "alpha")
    writer.say("Half done")
    lead.on.look()
    lead.on.thread("alpha", own=False, settledOverride="settled")
    assert "Half done" in shell(lead, monkeypatch)
    assert "Dealt with: ORDERS." in shell(lead, monkeypatch, "take", "ORDERS")
    assert "Half done" not in shell(lead, monkeypatch)


# ---- Smaller things -----------------------------------------------------------------------------------------------------


def test_a_fresh_look_also_knows_when_a_lead_stopped(lead: Desk) -> None:
    lead.on.runs("alpha", "running", 5 * HOUR)
    lead.on.look()
    found, whom = desk.world(lead.on.config.state, lead.on.id), (lead.on.id, ME)
    found.last[whom] = time.time() - 5 * HOUR
    stops(lead.on, "alpha", REFUSED)
    assert who_hears.fresh(found)
    assert who_hears.hears(found, whom, waited=5 * HOUR).how == who_hears.LATER


def test_a_desk_can_be_taken_over_from_a_machine_where_all_is_settled(
    lead: Desk, writer: Desk, another: Callable[[str], Machine]
) -> None:
    two = another("two")
    two.sql("DELETE FROM orchestration_v2_projection_threads")
    two.look()
    lead.on.look()
    lead.on.meets(two)
    said = lead.run("take-over", "mcp:gone", "--at", two.id)
    assert "You lead in the place of mcp:gone now." in said
    assert "No open thread mcp:gone is known there" in said


def test_only_whoever_leads_there_is_told_that_they_do(
    lead: Desk, writer: Desk, t3: Program, later: Later
) -> None:
    """The one who leads there has stopped as well, so it goes one step up."""
    person(lead.on, "boss")
    launched(lead.on, "middle", "ORDERS, all of it", "mcp:boss")
    launched(lead.on, "gamma", "PART: one of it", "mcp:middle")
    Desk(lead.on, "gamma", lead.cap).say("Half done")
    lead.on.sql(
        "INSERT INTO orchestration_v2_projection_threads VALUES('thread:import:1', 'project', 'Moved', '{}')"
    )
    lead.on.sql(
        "INSERT INTO orchestration_v2_projection_runs VALUES('run:own', 'thread:import:1', 1, 'failed', ?1, ?1, NULL)",
        stamp(time.time()),
    )
    lead.on.look()
    state = lead.on.config.state

    def text() -> str:
        found = desk.world(state, lead.on.id)
        return next(x.text for x in found.asks if x.sender[1] == "thread:import:1")

    assert "and you lead there" in text()
    stops(lead.on, "middle", REFUSED)
    later(2 * HOUR)
    lead.on.look()
    assert "nobody knows who gave it its work" in text()
    assert "you lead there" not in text()


def test_an_account_without_a_time_says_no_until_then(lead: Desk, writer: Desk, later: Later) -> None:  # fmt: skip
    stops(lead.on, "beta", FULL)
    lead.on.look()
    later(6 * MIN)
    said = lead.reads()
    assert "has no room left. A message only fails too, until there is room or another account takes over." in said  # fmt: skip


def test_a_message_that_happens_to_name_a_stop_has_not_brought_it(
    lead: Desk, writer: Desk, later: Later
) -> None:
    stops(lead.on, "beta", REFUSED)
    lead.on.look()
    [ask] = desk.world(lead.on.config.state, lead.on.id).asks
    gets(lead.on, "alpha", "beta", f"The commit is {ask.id}0.")
    later(6 * MIN)
    assert "ORDERS IS STUCK" in lead.reads()


def test_a_hook_never_waits_for_a_store_that_somebody_else_holds(
    lead: Desk, writer: Desk, later: Later
) -> None:
    """No signal ends such a wait, and after 5 seconds the provider ends the hook with all that it had to say."""
    writer.say("Half done", "--word", "Blue?", "--until-then", "I take green")
    later(2 * MIN)
    with desk.writing(lead.on.config.state):
        began = time.monotonic()
        with pytest.raises(sqlite3.OperationalError):
            lead.reads(begins=True)
        assert time.monotonic() - began < 0.5
    said = lead.reads(begins=True)
    assert "Blue?" in said and "Half done" in said


def test_what_a_machine_says_of_its_threads_has_an_end(lead: Desk) -> None:
    lead.on.here()
    state, now = lead.on.config.state, time.time()
    with desk.writing(state) as db:
        rows = [(f"mcp:{n}", f"one\tmcp:lead{n}", now - n) for n in range(2500)]
        db.executemany("INSERT INTO desk_led VALUES(?, ?, ?)", rows)
    names = {f"mcp:{n}": now - n for n in range(2500)}
    said = desk.everywhere(state, now, names, names)
    for what in ("led", "left"):
        assert len(said[what]) <= 2000
        assert "mcp:0" in said[what] and "mcp:2499" not in said[what], "the newest"


def test_a_lead_that_goes_on_after_all_finds_its_desk_as_it_was(
    lead: Desk, writer: Desk
) -> None:
    """The last look still says that somebody has stopped it by hand."""
    writer.say("Half done", "--word", "Blue?", "--until-then", "I take green")
    lead.on.runs("alpha", "cancelled")
    lead.on.look()
    assert "Blue?" in lead.run() and "Half done" in lead.run()


def test_only_what_no_message_has_brought_makes_a_lead_deaf(
    lead: Desk, writer: Desk, t3: Program, later: Later
) -> None:
    [id_] = set(ids(writer.say("--word", "Blue?", "--until-then", "I take green")))
    launched(lead.on, "gamma", "STOCK: counts", "mcp:alpha")
    stops(lead.on, "gamma", FULL)
    gets(lead.on, "alpha", "beta", f"Blue? (harness desk answer {id_})")
    lead.on.runs("alpha", "completed")
    t3.works(False)
    later(11 * MIN)
    sees(lead.on)
    assert len(t3.calls()) == 1
    assert (ME, "deaf") not in stopped._told(lead.on.config.state)  # pyright: ignore[reportPrivateUsage]


def test_a_report_that_nobody_reads_makes_no_lead_deaf(
    lead: Desk, writer: Desk, t3: Program, phone: Program, later: Later
) -> None:
    """Hours later something urgent comes, and then the hour begins."""
    writer.say("Half done")
    for name in ("alpha", "beta"):
        lead.on.runs(name, "completed")
    t3.works(False)
    for _ in range(3):
        later(31 * MIN)
        sees(lead.on)
    assert t3.calls()
    launched(lead.on, "gamma", "STOCK: counts", "mcp:alpha")
    stops(lead.on, "gamma", REFUSED)
    later(6 * MIN)
    both(lead.on, later)
    assert phone.calls() == []


def test_a_note_of_an_older_harness_takes_nothing_away(lead: Desk) -> None:
    lead.on.here()
    with desk.writing(lead.on.config.state) as db:
        db.execute("INSERT INTO desk_told VALUES('', 'blind:An old one.', 1)")
    assert "An old one." in lead.run()


def test_a_phone_that_takes_too_long_is_said_as_that(
    lead: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    lead.on.here()
    state = lead.on.config.state

    def slowly(*_: object, **__: object) -> None:
        # Meanwhile something new has begun to wait for its own moment.
        desk.tell(state, "", ["ring"], time.time())
        raise subprocess.TimeoutExpired("account-helper", 180)

    monkeypatch.setattr(subprocess, "run", slowly)
    stopped.tell_owner(str(state), "A thread has stopped.", "abcdef")
    assert "no answer within 3 minutes" in lead.run()

    def shows(*_: object, **__: object) -> subprocess.CompletedProcess[bytes]:
        desk.tell(state, "", ["ring"], time.time())
        return subprocess.CompletedProcess([], 0)

    monkeypatch.setattr(subprocess, "run", shows)
    stopped.tell_owner(str(state), "A thread has stopped.", "abcdef")
    told = stopped._told(state)  # pyright: ignore[reportPrivateUsage]
    assert ("", "owner:abcdef") in told and ("", "ring") in told
    assert "within 3 minutes" not in lead.run()
