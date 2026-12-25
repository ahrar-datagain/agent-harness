"""A thread that somebody has begun says its end itself. Machines, threads and what the providers call are invented."""

import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from io import BytesIO, TextIOWrapper
from typing import Any

import pytest
from tests.test_desk import later as later
from tests.test_desk import launched
from tests.test_handed import HOUR, Lead, Manager, over, runs
from tests.test_handed import lead as lead
from tests.test_handed import manager as manager
from tests.test_handed import t3 as t3
from tests.test_neighbours import Machine, stamp
from tests.test_neighbours import another as another
from tests.test_neighbours import ends as ends
from tests.test_neighbours import one as one
from tests.test_waiting import MIN
from tests.test_waiting import queue as queue
from tests.test_who_hears_t3 import Program

from harness_cli import review_hooks
from harness_core import (
    desk,
    handed,
    handed_turns,
    neighbours,
    neighbours_list,
    neighbours_place,
    stopped,
    threads,
    who_hears,
)

pytestmark = pytest.mark.usefixtures("isolated_agent_environment", "manager")

GRACE = handed_turns.GRACE_S + 5


class Writer:
    """A thread that the lead has begun. Its provider calls the hooks."""

    def __init__(self, on: Machine, name: str) -> None:
        self.on, self.name, self.id = on, name, f"mcp:{name}"

    def begins(self) -> None:
        self.on.here()
        self.on.runs(self.name, "running")
        handed_turns.begins(self.on.config.state, self.id, time.time())

    def ends(self, said: str = "", event: str = "Stop", state: str = "completed", **more: Any) -> None:  # fmt: skip
        self.on.here()
        payload = {"last_assistant_message": said, **more}
        handed_turns.at_end(event, payload, self.on.config.state, self.id, time.time())
        self.rests(state)

    def rests(self, state: str = "completed") -> None:
        self.on.runs(self.name, state)
        self.on.look()


@pytest.fixture
def writer(lead: Lead, monkeypatch: pytest.MonkeyPatch) -> Writer:
    monkeypatch.setattr(neighbours, "begin", lambda: None)
    launched(lead.on, "beta", "ORDERS · the list loads at once", "mcp:alpha")
    lead.on.sql("UPDATE orchestration_v2_projection_messages SET updated_at = ?", stamp(time.time() - 5))  # fmt: skip
    lead.on.look()
    handed.at_look(lead.on.config.state)
    found = Writer(lead.on, "beta")
    found.begins()
    return found


def test_a_turn_that_ends_without_a_word_is_told_once_with_its_last_words(
    lead: Lead, writer: Writer, later: Callable[[float], None]
) -> None:
    later(20 * MIN)
    writer.ends("**The page is there:** `~/notes/PAGE.md`, 40 lines.")
    assert lead.reads() == "", "a message may still be on its way"
    later(GRACE)
    said = lead.reads()
    assert "ORDERS has ended its turn, 1 min ago, without a word to you." in said
    assert "The page is there: ~/notes/PAGE.md, 40 lines." in said
    later(HOUR)
    writer.on.look()
    assert lead.reads(begins=True) == ""


def test_somebody_comes_back_when_the_time_for_a_message_is_over(
    lead: Lead,
    writer: Writer,
    manager: Manager,
    t3: Program,
    later: Callable[[float], None],
) -> None:
    """At night nobody else would look here."""
    lead.on.runs("alpha", "completed")
    later(MIN)
    writer.ends("Done")
    manager.calls.clear()
    handed.at_look(lead.on.config.state)
    assert not t3.calls()
    (wait,) = manager.timers()
    assert wait <= handed_turns.GRACE_S + 1
    later(wait + 1)
    handed.at_look(lead.on.config.state)
    assert len(t3.calls()) == 1


def test_the_list_says_how_each_thread_stands(
    lead: Lead,
    writer: Writer,
    another: Callable[[str], Machine],
    later: Callable[[float], None],
) -> None:
    two = another("two")
    launched(two, "gamma", "STOCK: counts", "mcp:alpha", lead.on.id)
    two.look()
    lead.on.look()
    lead.on.meets(two)
    said = lead.run()
    assert "Threads that you began (2):" in said
    assert "ORDERS: works, you wrote" in said and "STOCK on two: works" in said
    later(MIN)
    writer.ends("Done")
    assert "ORDERS: has ended its turn, 0 min ago" in lead.run()
    lead.on.runs("beta", "failed")
    later(20 * MIN)
    writer.begins()
    later(5)
    lead.on.runs("beta", "failed")
    lead.on.look()
    said = lead.run()
    assert "ORDERS: has STOPPED with an error" in said
    assert "STOCK on two: nobody knows, that machine was last heard" in said


@pytest.mark.parametrize("how", ["message", "line"])
def test_whoever_has_said_something_is_not_told_on(
    lead: Lead, writer: Writer, later: Callable[[float], None], how: str
) -> None:
    later(MIN)
    if how == "message":
        lead.on.wrote("alpha", lead.on, "beta", time.time())
    else:
        who = (lead.on.id, "mcp:beta"), (lead.on.id, "mcp:alpha")
        desk.say(lead.on.config.state, *who, "ORDERS", time.time(), text="Half done")
    later(MIN)
    writer.ends("Done")
    later(GRACE)
    assert "ORDERS" not in lead.reads()


def test_what_goes_on_in_the_background_has_not_ended(
    lead: Lead, writer: Writer, later: Callable[[float], None]
) -> None:
    later(MIN)
    writer.ends("The check runs", background_tasks=[{"id": "b1", "status": "running"}])
    later(HOUR)
    assert lead.reads() == ""
    writer.begins()
    later(MIN)
    writer.ends("The check is green")
    later(GRACE)
    assert "The check is green" in lead.reads()


def test_an_account_without_room_is_said_also_if_t3_is_silent(
    lead: Lead, writer: Writer, later: Callable[[float], None]
) -> None:
    later(MIN)
    limit = {"error": "rate_limit", "event": "StopFailure"}
    # T3 has not noticed anything and takes the thread for one that works.
    writer.ends("You have hit your limit", state="running", **limit)
    later(GRACE)
    assert lead.reads() == "", "T3 may only be a little later, and brings it to the desk"  # fmt: skip
    later(9 * MIN)
    said = lead.reads()
    assert "ORDERS has STOPPED, because its account has no room left" in said


@pytest.mark.parametrize(("kind", "tells"), [("stopped", False), ("limit", False), ("rests", True)])  # fmt: skip
def test_what_was_only_seen_of_it_is_no_word_and_whoever_is_stuck_lies_on_the_desk(
    lead: Lead, writer: Writer, later: Callable[[float], None], kind: str, tells: bool
) -> None:
    """Whoever looks from outside puts that on the desk of the lead. One thing is not to be read twice."""
    later(MIN)
    writer.ends("Half of it")
    later(GRACE)
    lead.on.here()
    mine, now = (lead.on.id, "mcp:alpha"), time.time()
    found = handed.world(lead.on.config.state, lead.on.id, now)
    assert handed_turns.silent(found, mine, now)[0]
    found.board.asks.append(desk.Ask("x", (lead.on.id, writer.id), "ORDERS", mine, kind, "", "", now, 0, now))  # fmt: skip
    assert bool(handed_turns.silent(found, mine, now)[0]) is tells


@pytest.mark.parametrize("lead_is", ["running", "completed"])
@pytest.mark.parametrize("where", ["here", "on another machine"])
def test_a_stop_that_the_hook_knows_before_t3_is_told_once(
    lead: Lead,
    another: Callable[[str], Machine],
    manager: Manager,
    t3: Program,
    later: Callable[[float], None],
    monkeypatch: pytest.MonkeyPatch,
    where: str,
    lead_is: str,
) -> None:
    """The provider calls the hook first, and T3 notes the failure a moment later. Nobody looks then: such a turn calls no
    other hook. Only whoever sleeps for the desk looks again, after five minutes."""
    monkeypatch.setattr(neighbours, "begin", lambda: None)
    on = lead.on if where == "here" else another("two")
    offer = neighbours_place.offer

    def still(*args: Any) -> tuple[Any, ...]:
        """These figures never are those that the other machine finds when it looks itself. So it is no matter of luck
        whether that look has the clock of this test."""
        has, *rest = offer(*args)
        return {**has, "busy": 0, "memory": 0, "disk": 0}, *rest

    monkeypatch.setattr(neighbours_place, "offer", still)

    def looks() -> None:
        on.look()
        if on is not lead.on:
            lead.on.meets(on)
        lead.on.here()

    launched(on, "gamma", "STOCK: counts", "mcp:alpha", lead.on.id)
    now = stamp(time.time() - 5)
    on.sql("UPDATE orchestration_v2_projection_messages SET updated_at = ?", now)
    on.runs("gamma", "running")
    lead.on.runs("alpha", lead_is)
    lead.on.look()
    looks()
    state, read = lead.on.config.state, list[str]()
    handed.at_look(state)
    later(MIN)
    on.here()
    limit = {"error": "rate_limit", "last_assistant_message": "Limit"}
    handed_turns.at_end("StopFailure", limit, on.config.state, "mcp:gamma", time.time())
    looks()
    on.runs("gamma", "failed")
    for minute in range(1, 21):
        later(MIN)
        if minute % 5 == 0:
            looks()
        lead.on.here()
        if lead_is == "running":
            read += [tell(state, "mcp:alpha", time.time(), True, 9000) for tell in (desk.between, handed.between)]  # fmt: skip
        else:
            stopped.tells(state, time.time())
            handed.at_look(state)
    told = [one for one in (read or t3.calls()) if "STOCK" in one]
    assert len(told) == 1 and "STOCK IS STUCK" in told[0], told


def test_a_thread_that_has_failed_is_read_once_on_the_desk_and_not_here_as_well(
    lead: Lead, writer: Writer, later: Callable[[float], None]
) -> None:
    """The desk waits five minutes, because many go on by themselves."""
    later(MIN)
    writer.ends("You have hit your limit", "StopFailure", "failed", error="rate_limit")
    state, read = lead.on.config.state, list[str]()
    for _ in range(12):
        later(MIN)
        lead.on.look()
        read += [tell(state, "mcp:alpha", time.time(), True, 9000) for tell in (desk.between, handed.between)]  # fmt: skip
    assert sum("ORDERS" in one for one in read) == 1, read
    [said] = [one for one in read if "ORDERS" in one]
    assert "ORDERS IS STUCK" in said


def test_without_a_hook_it_counts_later_what_t3_has_written_down(
    lead: Lead, writer: Writer, later: Callable[[float], None]
) -> None:
    with handed.writing(lead.on.config.state) as db:
        db.execute("DELETE FROM handed_turns")
    later(5 * MIN)
    writer.rests()
    later(5 * MIN)
    assert lead.reads() == "", "it may have something in the background"
    later(6 * MIN)
    said = lead.reads()
    assert "ORDERS rests, 11 min ago, without a word to you." in said
    assert f't3_thread_read(threadId="mcp:beta", environmentId="{lead.on.id}")' in said


def test_a_hook_that_never_came_does_not_hide_the_end(
    lead: Lead, writer: Writer, later: Callable[[float], None]
) -> None:
    """The agent was killed. T3 says that it was interrupted."""
    later(5 * MIN)
    writer.rests("interrupted")
    later(11 * MIN)
    assert "ORDERS rests" in lead.reads()


def test_each_message_of_the_lead_counts_once(
    lead: Lead, writer: Writer, later: Callable[[float], None]
) -> None:
    later(MIN)
    writer.ends("First")
    later(GRACE)
    assert "First" in lead.reads()
    writer.begins()
    writer.ends("On its own")
    later(GRACE)
    assert lead.reads() == "", "the lead has not written since"
    lead.on.wrote("beta", lead.on, "alpha", time.time())
    writer.begins()
    later(MIN)
    writer.ends("Second")
    later(GRACE)
    assert "Second" in lead.reads()


def test_only_whoever_began_it_is_told_so_nobody_wakes_each_other(
    lead: Lead, writer: Writer, t3: Program, later: Callable[[float], None]
) -> None:
    lead.on.wrote("alpha", lead.on, "beta", time.time())
    later(MIN)
    lead.on.wrote("beta", lead.on, "alpha", time.time())
    for _ in range(4):
        later(5 * MIN)
        for who in (writer, Writer(lead.on, "alpha")):
            who.begins()
            who.ends("Nothing to add")
            later(GRACE)
            handed.at_look(lead.on.config.state)
    calls = t3.calls()
    assert len(calls) == 1 and "mcp:alpha" in calls[0]


def test_a_lead_hears_nothing_of_the_threads_of_another_one(
    lead: Lead, writer: Writer, later: Callable[[float], None]
) -> None:
    launched(lead.on, "gamma", "STOCK: counts", "mcp:other")
    now = stamp(time.time() - 5)
    lead.on.sql("UPDATE orchestration_v2_projection_messages SET updated_at = ?", now)
    later(MIN)
    writer.ends("Mine")
    Writer(lead.on, "gamma").ends("Of somebody else")
    later(GRACE)
    said = lead.reads()
    assert "Mine" in said and "STOCK" not in said
    assert "STOCK" not in lead.run()


def test_it_is_told_once_although_the_clocks_of_two_machines_never_agree(
    lead: Lead,
    another: Callable[[str], Machine],
    later: Callable[[float], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(neighbours, "begin", lambda: None)
    two = another("two")
    launched(two, "gamma", "STOCK: counts", "mcp:alpha", lead.on.id)
    now = stamp(time.time() - 5)
    two.sql("UPDATE orchestration_v2_projection_messages SET updated_at = ?", now)
    lead.on.look()
    handed.at_look(lead.on.config.state)
    later(MIN)
    Writer(two, "gamma").ends("Counted")
    lead.on.meets(two)
    # The other machine is a process of its own, whose clock does not go along with ours.
    later(2 * GRACE)
    assert "Counted" in lead.reads()
    for seconds in (0.4, 1.7, -2.6):
        # Each exchange takes a little longer or shorter on its way.
        with neighbours.writing(lead.on.config.state) as db:
            db.execute("UPDATE parts SET at = at + ?", (seconds,))
        assert lead.reads() == ""


def test_it_is_told_once_although_the_list_forgets_after_a_day_when_the_lead_wrote(
    lead: Lead, writer: Writer, later: Callable[[float], None]
) -> None:
    later(20 * HOUR)
    writer.ends("After a long day")
    later(GRACE)
    lead.on.look()
    assert "After a long day" in lead.reads()
    for _ in range(3):
        later(3 * HOUR)
        lead.on.look()
        assert lead.reads() == ""


def test_nobody_comes_back_for_a_thread_that_has_said_its_word(
    lead: Lead, writer: Writer, manager: Manager, later: Callable[[float], None]
) -> None:
    lead.on.runs("alpha", "completed")
    later(MIN)
    lead.on.wrote("alpha", lead.on, "beta", time.time())
    later(5)
    writer.ends("Done")
    for _ in range(6):
        later(10 * MIN)
        lead.on.look()
        handed.at_look(lead.on.config.state)
    assert not manager.timers()


def test_somebody_comes_back_for_a_thread_that_works_on_another_machine_for_a_day(
    lead: Lead,
    another: Callable[[str], Machine],
    manager: Manager,
    later: Callable[[float], None],
) -> None:
    two = another("two")
    launched(two, "gamma", "STOCK: counts", "mcp:alpha", lead.on.id)
    now = stamp(time.time() - 5)
    two.sql("UPDATE orchestration_v2_projection_messages SET updated_at = ?", now)
    two.look()
    lead.on.look()
    lead.on.meets(two)
    handed.at_look(lead.on.config.state)
    assert manager.timers() == [handed.AGAIN_S]
    later(25 * HOUR)
    handed.at_look(lead.on.config.state)
    assert len(manager.timers()) == 1


def test_without_the_hook_at_the_beginning_a_second_turn_is_seen_all_the_same(
    lead: Lead, writer: Writer, later: Callable[[float], None]
) -> None:
    later(MIN)
    writer.ends("First")
    later(GRACE)
    assert "First" in lead.reads()
    later(5 * MIN)
    lead.on.wrote("beta", lead.on, "alpha", time.time())
    later(5)
    # Nobody has trusted the hook, and then the agent is killed.
    writer.rests("running")
    assert "ORDERS: works" in lead.run()
    later(5 * MIN)
    writer.rests("interrupted")
    later(11 * MIN)
    assert "ORDERS rests" in lead.reads()


def test_a_quick_second_turn_that_is_killed_is_not_said_to_work_for_ever(
    lead: Lead, writer: Writer, later: Callable[[float], None]
) -> None:
    """The lead answers at once, the hook at the beginning finds the store busy, and the agent is gone within a minute."""
    later(MIN)
    writer.ends("First")
    later(10)
    lead.on.wrote("beta", lead.on, "alpha", time.time())
    later(10)
    writer.rests("running")
    assert "ORDERS: works" in lead.run()
    later(15)
    writer.rests("interrupted")
    later(11 * MIN)
    writer.on.look()
    assert "ORDERS rests" in lead.reads()


@pytest.mark.parametrize("who", ["itself", "whoever leads in its place"])
def test_a_word_counts_whoever_of_the_two_has_said_it(
    lead: Lead, writer: Writer, later: Callable[[float], None], who: str
) -> None:
    """A thread that leads others itself has handed over its desk."""
    lead.on.thread("other", own=False)
    lead.on.look()
    state = lead.on.config.state
    old, new = ((lead.on.id, f"mcp:{name}") for name in ("beta", "other"))
    desk.take_over(state, desk.world(state, lead.on.id), new, old, time.time())
    later(MIN)
    lead.on.wrote("alpha", lead.on, "beta" if who == "itself" else "other", time.time())
    later(MIN)
    writer.ends("Done")
    later(GRACE)
    assert "ORDERS" not in lead.reads()


def test_whoever_is_above_hears_it_if_the_lead_can_not(
    lead: Lead, writer: Writer, t3: Program, later: Callable[[float], None]
) -> None:
    """The lead is settled. Whoever began that one rests, and writes to the thread then."""
    lead.on.thread("above", state="completed", own=False)
    launched(lead.on, "alpha", "LEAD · the whole of it", "mcp:above")
    lead.on.look()
    lead.on.thread("alpha", state="completed", own=False, settledOverride="settled")
    later(MIN)
    writer.ends("Half of it")
    later(GRACE)
    handed.at_look(lead.on.config.state)
    (call,) = t3.calls()
    assert "mcp:above" in call and "ORDERS has ended its turn" in call
    assert "You read this because its lead is settled." in call
    later(5 * MIN)
    lead.on.wrote("beta", lead.on, "above", time.time())
    writer.begins()
    later(5 * MIN)
    writer.ends("The other half")
    later(GRACE)
    handed.at_look(lead.on.config.state)
    assert "The other half" in t3.calls()[1], "it was a new message"


@pytest.mark.parametrize("goes_on", [False, True])
def test_if_the_lead_has_stopped_whoever_is_above_hears_it_after_an_hour(
    lead: Lead,
    writer: Writer,
    manager: Manager,
    t3: Program,
    later: Callable[[float], None],
    goes_on: bool,
) -> None:
    lead.on.thread("above", state="completed", own=False)
    launched(lead.on, "alpha", "LEAD · the whole of it", "mcp:above")
    later(5)
    lead.on.runs("alpha", "failed")
    later(MIN)
    writer.ends("Done")
    later(GRACE)
    state = lead.on.config.state
    handed.at_look(state)
    assert not t3.calls(), "that the lead has stopped lies on the desk"
    assert manager.timers()[-1] <= HOUR, "somebody comes back for it"
    later(HOUR)
    if goes_on:
        # No look has seen it yet. It reads this at its first step, and nobody else hears it then.
        assert "ORDERS has ended its turn" in lead.reads(begins=True)
        handed.at_look(state)
        assert not t3.calls()
        return
    handed.at_look(state)
    (call,) = t3.calls()
    assert "ORDERS has ended its turn" in call
    assert "mcp:above" in call and "its lead has stopped with an error" in call


@pytest.mark.parametrize("by", ["a person", "nobody knows"])
def test_of_a_thread_that_no_agent_has_begun_nobody_is_told(
    lead: Lead, t3: Program, later: Callable[[float], None], by: str
) -> None:
    lead.on.thread("own", own=False)
    if by == "a person":
        lead.on.sql(
            "INSERT INTO orchestration_v2_projection_messages VALUES('x', 'mcp:own', 'user', ?, ?)",
            *(stamp(time.time() - 60), json.dumps({"createdBy": "user"})),
        )
    lead.on.runs("alpha", "completed")
    lead.on.look()
    handed.at_look(lead.on.config.state)
    later(MIN)
    Writer(lead.on, "own").ends("Done")
    later(HOUR)
    lead.on.look()
    handed.at_look(lead.on.config.state)
    assert not t3.calls() and "own" not in lead.run()


def test_what_nobody_knows_is_not_given_to_whoever_leads_there() -> None:
    """That is right for a thread that is stuck. That one of an unknown lead has ended a turn is no news for anybody."""
    who, there = ("m", "x"), ("m", "leads")
    turn = handed.Turn(who, "X", 1.0, 2.0, "ended", "", "X", 1.0)
    board = desk.World("m", 3.0, machines={"m": ""}, states=dict.fromkeys((who, there), "running"), projects=dict.fromkeys((who, there), "Shop"), heirs=[(1.0, ("m", "old"), there)])  # fmt: skip
    assert who_hears.of(board, who).whom == there
    assert handed.World(board, turns=[turn]).hears(turn) is None
    board = desk.World("m", 3.0, machines={"m": ""}, states=board.states, led={who: there})  # fmt: skip
    assert handed.World(board, turns=[turn]).tells(turn, there)


@pytest.mark.parametrize("knows", ["it has read it", "the thread has said it"])
def test_whoever_moves_does_not_read_all_of_it_again(
    lead: Lead,
    writer: Writer,
    manager: Manager,
    another: Callable[[str], Machine],
    capsys: pytest.CaptureFixture[str],
    later: Callable[[float], None],
    knows: str,
) -> None:
    two = another("two")
    two.look()
    handed.at_look(two.config.state)
    check, build = (runs(lead.on, lead, name) for name in ("check", "build"))
    later(MIN)
    writer.ends("Done")
    if knows == "the thread has said it":
        lead.on.wrote("alpha", lead.on, "beta", time.time())
    over(lead.on, manager, check)
    later(GRACE)
    lead.on.look()
    said = lead.reads()
    assert "check finished" in said
    assert ("ORDERS has ended" in said) is (knows == "it has read it")
    two.thread("delta", own=False)
    gone: dict[str, Any] = {"handoff": {"state": "departed", "environmentId": two.id, "threadId": "mcp:delta"}}  # fmt: skip
    lead.on.thread("alpha", own=False, **gone)
    lead.on.here()
    over(lead.on, manager, build)
    for machine in (two, lead.on):
        machine.look()
    # In the same list in which the others read first that it has left.
    with neighbours.opened(lead.on.config.state) as db:
        assert db
        rows = neighbours_list.own(db, lead.on.id)[handed.PART][1]["read"]
    assert len(rows) == 2 and {who for _, who in rows} == {"mcp:alpha"}
    two.meets(lead.on)
    # The other machine is a process of its own here, whose clock is behind by all that `later` has added.
    later(10 * MIN)
    said = Lead(two, "delta", capsys).reads(begins=True)
    assert "build" in said and "finished" in said, "that is new"
    assert "check" not in said and "ORDERS" not in said
    two.look()
    with neighbours.opened(two.config.state) as db:
        assert db
        rows = neighbours_list.own(db, two.id)[handed.PART][1]["read"]
    assert {who for _, who in rows} == {"mcp:delta"}, "what others have said they say themselves"  # fmt: skip


@pytest.mark.parametrize("where", ["here", "on another machine"])
@pytest.mark.parametrize("knows", ["it has read it", "the thread has said it"])
def test_whoever_takes_over_gets_one_line_for_what_the_one_before_has_heard(
    lead: Lead,
    writer: Writer,
    manager: Manager,
    another: Callable[[str], Machine],
    capsys: pytest.CaptureFixture[str],
    t3: Program,
    later: Callable[[float], None],
    knows: str,
    where: str,
) -> None:
    """The turn in which it read that may have failed. So nothing is hidden, and forty old ends don't come one by one."""
    on = lead.on if where == "here" else another("two")
    on.thread("next", state="completed", own=False)
    on.look()
    handed.at_look(on.config.state)
    done = [runs(lead.on, lead, name) for name in ("check", "build", "walk")]
    later(MIN)
    writer.ends("Done")
    if knows == "the thread has said it":
        lead.on.wrote("alpha", lead.on, "beta", time.time())
    for id_ in done[:2]:
        over(lead.on, manager, id_)
    later(GRACE)
    lead.on.look()
    said = lead.reads()
    assert "check finished" in said and "build finished" in said
    old, new = (lead.on.id, "mcp:alpha"), (on.id, "mcp:next")
    if on is not lead.on:
        lead.on.look()
        on.meets(lead.on)
        later(10 * MIN)
    on.here()
    desk.take_over(on.config.state, desk.world(on.config.state, on.id), new, old, time.time())  # fmt: skip
    handed.at_look(on.config.state)
    assert not t3.calls(), "nobody is woken for that"
    heir = Lead(on, "next", capsys)
    said = heir.reads()
    assert "3 ended earlier" in said and "went to whoever led until now" in said
    assert all(name in said for name in ("check", "build", "ORDERS"))
    assert said.count("\n- ") == 1 and "walk" not in said
    assert heir.reads(begins=True) == "", "and once"
    if on is lead.on:
        over(lead.on, manager, done[2])
        assert "walk finished" in heir.reads(), "nobody has heard that yet"
        assert "walk" not in lead.reads()


def test_a_word_counts_in_the_very_look_that_finds_it(
    lead: Lead, writer: Writer, later: Callable[[float], None]
) -> None:
    """The lead can have left in the next moment, and then nobody here says it any more."""
    later(MIN)
    writer.ends("Done")
    lead.on.wrote("alpha", lead.on, "beta", time.time())
    lead.on.look()
    with neighbours.opened(lead.on.config.state) as db:
        assert db
        rows = neighbours_list.own(db, lead.on.id)[handed.PART][1]["read"]
    assert [who for _, who in rows] == ["mcp:alpha"]


def test_that_somebody_has_read_it_is_no_reason_for_an_exchange(
    lead: Lead, manager: Manager
) -> None:
    def news() -> object:
        with neighbours.opened(lead.on.config.state) as db:
            assert db
            return db.execute("SELECT at FROM kept WHERE name = 'news'").fetchone()

    lead.on.look()
    before = news()
    over(lead.on, manager, runs(lead.on, lead, "check"))
    lead.on.look()
    assert news() != before, "that it has ended is one"
    before = news()
    assert "check finished" in lead.reads()
    lead.on.look()
    assert news() == before
    with neighbours.opened(lead.on.config.state) as db:
        assert db
        rows = neighbours_list.own(db, lead.on.id)[handed.PART][1]["read"]
    assert [who for _, who in rows] == ["mcp:alpha"]


def test_whoever_is_above_does_not_get_what_the_lead_had_heard_line_by_line(
    lead: Lead,
    writer: Writer,
    capsys: pytest.CaptureFixture[str],
    later: Callable[[float], None],
) -> None:
    """The lead was woken for it, and its account was empty."""
    lead.on.thread("above", own=False)
    launched(lead.on, "alpha", "LEAD · the whole of it", "mcp:above")
    lead.on.look()
    later(MIN)
    writer.ends("Done")
    later(GRACE)
    assert "ORDERS has ended" in lead.reads()
    lead.on.runs("alpha", "failed")
    lead.on.look()
    above = Lead(lead.on, "above", capsys)
    assert above.reads() == ""
    later(HOUR)
    said = above.reads()
    assert "1 ended earlier" in said and said.count("ORDERS") == 1
    assert "LEAD" not in said, "that one has stopped lies on the desk"


@pytest.mark.parametrize("where", ["here", "on another machine"])
@pytest.mark.parametrize("lead_is", ["running", "completed"])
def test_a_word_to_somebody_who_does_not_lead_it_is_none_for_its_lead(
    lead: Lead,
    writer: Writer,
    another: Callable[[str], Machine],
    t3: Program,
    later: Callable[[float], None],
    lead_is: str,
    where: str,
) -> None:
    """A writer hands its commit to whoever checks it, and ends its turn without a word to its lead."""
    two = lead.on if where == "here" else another("two")
    two.thread("checks", own=False)
    two.look()
    if two is not lead.on:
        two.meets(lead.on)
    lead.on.runs("alpha", lead_is)
    later(MIN)
    two.wrote("checks", lead.on, "beta", time.time())
    later(5)
    writer.ends("Handed to the check")
    if two is not lead.on:
        two.meets(lead.on)
        two.look()
        lead.on.meets(two)
    # Each machine says what those have heard who lead, and nothing of others.
    with neighbours.opened(two.config.state) as db:
        assert db
        assert neighbours_list.own(db, two.id)[handed.PART][1]["read"] == []
    later(GRACE)
    lead.on.look()
    handed.at_look(lead.on.config.state)
    said = lead.reads() if lead_is == "running" else "".join(t3.calls())
    assert "ORDERS has ended its turn" in said and "Handed to the check" in said
    assert "ended earlier" not in said


@pytest.mark.parametrize("lead_is", ["running", "completed"])
def test_a_lead_that_goes_on_hears_what_only_whoever_is_above_has_read(
    lead: Lead,
    writer: Writer,
    capsys: pytest.CaptureFixture[str],
    t3: Program,
    later: Callable[[float], None],
    lead_is: str,
) -> None:
    """It had stopped for more than an hour. Whoever is above does not lead the thread, and nobody has told the lead."""
    lead.on.thread("above", own=False)
    launched(lead.on, "alpha", "LEAD · the whole of it", "mcp:above")
    lead.on.runs("alpha", "failed")
    lead.on.look()
    later(MIN)
    writer.ends("Half of it")
    later(HOUR + GRACE)
    lead.on.look()
    assert "ORDERS has ended its turn" in Lead(lead.on, "above", capsys).reads()
    lead.on.runs("alpha", lead_is)
    lead.on.look()
    handed.at_look(lead.on.config.state)
    said = lead.reads() if lead_is == "running" else "".join(t3.calls())
    assert "ORDERS has ended its turn" in said and "Half of it" in said


def test_a_machine_where_no_command_runs_lets_go_of_what_is_old_once_a_day(
    lead: Lead, writer: Writer, later: Callable[[float], None]
) -> None:
    state = lead.on.config.state

    def noted() -> dict[str, float]:
        with handed.reading(state) as db:
            assert db
            return dict(db.execute("SELECT id, at FROM handed_read"))

    later(MIN)
    writer.ends("Done")
    later(GRACE)
    assert "ORDERS" in lead.reads()
    (id_,) = {*noted()} - {handed.BEGAN, handed.TIDIED}
    later(HOUR)
    first = noted()[handed.TIDIED]
    handed.at_look(state)
    assert noted()[handed.TIDIED] == first, "not at each look"
    later(24 * HOUR)
    handed.at_look(state)
    assert noted()[handed.TIDIED] > first and id_ in noted()
    with handed.reading(state) as db:
        assert db and db.execute("SELECT thread FROM handed_turns").fetchall()
    later(3 * handed.KEPT_S)
    handed.at_look(state)
    assert {*noted()} == {handed.BEGAN, handed.TIDIED}
    with handed.reading(state) as db:
        assert db and not db.execute("SELECT thread FROM handed_turns").fetchall()


@pytest.mark.parametrize("wrote", ["before", "after"])
def test_a_word_to_whoever_had_handed_over_before_is_none_for_the_new_lead(
    lead: Lead,
    writer: Writer,
    capsys: pytest.CaptureFixture[str],
    later: Callable[[float], None],
    wrote: str,
) -> None:
    """The one before stays open and gets a message all the same."""
    lead.on.thread("next", own=False)
    lead.on.look()
    state = lead.on.config.state
    old, new = ((lead.on.id, f"mcp:{name}") for name in ("alpha", "next"))
    if wrote == "after":
        desk.take_over(state, desk.world(state, lead.on.id), new, old, time.time())
        later(MIN)
        lead.on.wrote("beta", lead.on, "next", time.time())
    writer.begins()
    later(MIN)
    lead.on.wrote("alpha", lead.on, "beta", time.time())
    later(5)
    writer.ends("The second half")
    later(GRACE)
    if wrote == "before":
        desk.take_over(state, desk.world(state, lead.on.id), new, old, time.time())
    lead.on.look()
    said = Lead(lead.on, "next", capsys).reads()
    assert ("ORDERS has ended its turn" in said) is (wrote == "after")
    assert ("went to whoever led until now: ORDERS" in said) is (wrote == "before")


def test_a_child_that_goes_on_reads_it_at_once(
    lead: Lead, writer: Writer, later: Callable[[float], None]
) -> None:
    """The last look has it as a child of T3 that is done."""
    lead.on.thread("above", own=False)
    child = {"parentThreadId": "mcp:above", "relationshipToParent": "subagent"}
    lead.on.thread("alpha", state="completed", own=False, lineage=child)
    later(MIN)
    writer.ends("Done")
    later(GRACE)
    assert "ORDERS has ended its turn" in lead.reads(begins=True)


def test_an_answer_as_long_as_a_book_holds_up_nobody(
    lead: Lead, writer: Writer
) -> None:
    began = time.monotonic()
    writer.on.here()
    handed_turns.at_end("Stop", {"last_assistant_message": "Total of it. " * 400_000}, lead.on.config.state, "mcp:beta", time.time())  # fmt: skip
    assert time.monotonic() - began < 0.5


@pytest.mark.parametrize(
    ("title", "brought", "same"),
    [
        ("CI fix", "CI fix", True),
        ("CI fix", "CI fix for all", False),
        ("CI fix for all", "CI fix", False),
        ("ORDERS · " + "the list " * 30, "ORDERS · " + "the list " * 30, True),
        ("ORDERS · " + "the list " * 30, "ORDERS · the list the …", True),
        ("ORDERS · " + "the list " * 30, "ORDERS · the list the...", True),
        ("CI fix", "CI…", False),
    ],
)
def test_t3_and_the_list_may_both_cut_a_title(
    title: str, brought: str, same: bool
) -> None:
    text = threads.one_line(f'Delegated task "{brought}" [completed] (…1a2b).', 600)
    found = handed_turns._TITLE.match(text)  # pyright: ignore[reportPrivateUsage]
    assert found
    ours = threads.one_line(title)
    assert handed_turns._same(ours, found[1]) is same  # pyright: ignore[reportPrivateUsage]


def test_a_thread_with_the_same_name_in_front_is_told_all_the_same(
    lead: Lead, writer: Writer, later: Callable[[float], None]
) -> None:
    later(MIN)
    writer.ends("Done")
    text = 'Delegated task "ORDERS · another half of it" [completed] (…1a2b). Use task_status'
    lead.on.sql(
        "INSERT INTO orchestration_v2_projection_messages VALUES('brought', 'mcp:alpha', 'user', ?, ?)",
        *(stamp(time.time()), json.dumps({"text": text, "creationSource": "server"})),
    )
    later(GRACE)
    assert "ORDERS has ended its turn" in lead.reads()


def test_what_t3_has_brought_itself_is_not_said_again(
    lead: Lead, writer: Writer, later: Callable[[float], None]
) -> None:
    later(MIN)
    writer.ends("Done")
    text = 'Delegated task "ORDERS · the list loads at once" [completed] (…1a2b). Use task_status'
    lead.on.sql(
        "INSERT INTO orchestration_v2_projection_messages VALUES('brought', 'mcp:alpha', 'user', ?, ?)",
        *(stamp(time.time()), json.dumps({"text": text, "creationSource": "server"})),
    )
    later(GRACE)
    assert lead.reads() == ""


def test_it_comes_from_another_machine_and_wakes_a_lead_that_rests_once(
    lead: Lead,
    another: Callable[[str], Machine],
    t3: Program,
    later: Callable[[float], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(neighbours, "begin", lambda: None)
    two = another("two")
    launched(two, "gamma", "STOCK: counts", "mcp:alpha", lead.on.id)
    two.sql("UPDATE orchestration_v2_projection_messages SET updated_at = ?", stamp(time.time() - 5))  # fmt: skip
    lead.on.thread("alpha", state="completed", own=False)
    lead.on.look()
    handed.at_look(lead.on.config.state)
    later(MIN)
    Writer(two, "gamma").ends("Counted, 12 lines")
    later(GRACE)
    lead.on.meets(two)
    for _ in range(3):
        handed.at_look(lead.on.config.state)
        later(3 * MIN)
    calls = t3.calls()
    assert len(calls) == 1
    assert "STOCK on two has ended its turn" in calls[0] and "12 lines" in calls[0]


def test_what_had_ended_before_is_old_news(
    lead: Lead, later: Callable[[float], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(neighbours, "begin", lambda: None)
    launched(lead.on, "beta", "ORDERS", "mcp:alpha")
    lead.on.sql("UPDATE orchestration_v2_projection_messages SET updated_at = ?", stamp(time.time() - 60))  # fmt: skip
    Writer(lead.on, "beta").ends("Long ago")
    later(MIN)
    handed.at_look(lead.on.config.state)
    later(GRACE)
    assert lead.reads() == ""


@pytest.mark.parametrize(
    ("event", "payload", "words"),
    [
        (
            "StopFailure",
            {"error": "authentication_failed"},
            "its account is signed out",
        ),  # fmt: skip
        ("StopFailure", {"error": "server_error"}, "has STOPPED with an error"),
        # Antigravity
        (
            "Stop",
            {"terminationReason": "ERROR", "error": "no answer"},
            'an error, 10 min ago, without a word to you. Its last words: "no answer"',
        ),  # fmt: skip
        ("Stop", {"terminationReason": "USER_CANCELED"}, "was interrupted"),
        (
            "Stop",
            {
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
                "finalModelOutput": "All read",
            },
            "All read",
        ),  # fmt: skip
        ("Stop", {"terminationReason": "NO_TOOL_CALL", "fullyIdle": False}, ""),
        (
            "Stop",
            {
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
                "continuationActive": True,
            },
            "has ended its turn",
        ),  # fmt: skip
        # Codex
        (
            "Stop",
            {"turn_id": "t", "last_assistant_message": None},
            "has ended its turn",
        ),  # fmt: skip
        (
            "Stop",
            {"last_assistant_message": "the key is ghp_" + "a1B2" * 9},
            "without a word to you. Read it:",
        ),  # fmt: skip
    ],
)
def test_each_provider_says_it_in_its_own_way(
    lead: Lead,
    writer: Writer,
    later: Callable[[float], None],
    event: str,
    payload: dict[str, Any],
    words: str,
) -> None:
    later(MIN)
    lead.on.here()
    state = lead.on.config.state
    handed_turns.at_end(event, payload, state, "mcp:beta", time.time())
    writer.rests()
    later(handed_turns.LONG_S + 5)
    said = lead.reads()
    assert words in said if words else said == ""
    assert "ghp_" not in said


@pytest.mark.parametrize("who", ["claude", "codex", "antigravity"])
def test_the_hook_of_each_provider_notes_the_end_and_says_nothing(
    lead: Lead,
    writer: Writer,
    later: Callable[[float], None],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    who: str,
) -> None:
    """A word from it would let the turn go on. Antigravity wants an empty answer."""
    root, codex, acp = lead.on.config.state / "handed", who == "codex", who == "antigravity"  # fmt: skip
    for event in review_hooks.events_for("handed", acp, codex):
        made = review_hooks.entry("handed", event, root, codex, acp).entry
        command = made.get("hooks", [made])[0]["command"]
        # Outside of a T3 thread there is nobody who would want to know it.
        env = {"HOME": str(lead.on.home), "PATH": os.environ["PATH"]}
        ran = subprocess.run(["sh", "-c", command], input=b"{}", env=env, capture_output=True, timeout=20)  # fmt: skip
        assert (ran.returncode, ran.stderr) == (0, b"")
        assert ran.stdout.strip() == (b"{}" if acp else b"")
    later(MIN)
    lead.on.here()
    begun: list[bool] = []
    monkeypatch.setattr(neighbours, "begin", lambda: begun.append(True))
    monkeypatch.setenv("T3CODE_THREAD_ID", writer.id)
    monkeypatch.setattr(sys, "argv", ["-c", "", "Stop", str(root), *(["acp"] if acp else [])])  # fmt: skip

    def hook(**payload: object) -> str:
        text = json.dumps(payload).encode()
        monkeypatch.setattr(sys, "stdin", TextIOWrapper(BytesIO(text)))
        capsys.readouterr()
        handed.hook()
        return capsys.readouterr().out.strip()

    # A helper inside the turn ends as well, and the turn goes on.
    hook(agent_id="helper", last_assistant_message="Only a helper")
    assert not begun
    assert hook(last_assistant_message="All is there") == ("{}" if acp else "")
    assert begun, "the others hear it at once"
    writer.rests()
    later(GRACE)
    said = lead.reads()
    assert "All is there" in said and "helper" not in said


@pytest.mark.parametrize("wrong", [{"how": "x"}, {"ended": "x"}, {"thread": "a b"}])  # fmt: skip
def test_the_door_takes_only_what_has_the_right_form(wrong: dict[str, Any]) -> None:
    row = {
        **{"thread": "mcp:b", "unit": "ORDERS"},
        **{"wrote": 1.0, "ended": 2.0, "how": "ended", "said": "x\ny", "title": "T"},
    }
    door = neighbours_list.plain_turns
    good = door([row])
    assert len(good) == 1 and good[0]["said"] == "x y"
    assert door([{**row, **wrong}, row]) == good


def test_the_door_takes_a_pair_only_as_a_pair() -> None:
    odd: list[Any] = ["ab", {"a": 1, "b": 2}, ["a"], ["a", "b", "c"], ["a", 1], None]
    said = neighbours_list.plain(handed.PART, {"read": [*odd, ["a", "mcp:b"]]})
    assert said["read"] == [["a", "mcp:b"]]
