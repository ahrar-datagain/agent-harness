"""Threads that have stopped, seen from outside. All of it is invented, and nothing here asks a real T3."""

import json
import re
import threading
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from tests.test_desk import Desk, gets, launched, slow
from tests.test_desk import later as later
from tests.test_desk import lead as lead
from tests.test_desk import writer as writer
from tests.test_neighbours import Machine, stamp
from tests.test_neighbours import another as another
from tests.test_neighbours import ends as ends
from tests.test_neighbours import one as one
from tests.test_waiting import ME, MIN
from tests.test_waiting import queue as queue
from tests.test_who_hears_t3 import Program, leaves
from tests.test_who_hears_t3 import t3 as t3

import harness_cli
from harness_core import desk, migration_view, neighbours, neighbours_list, stopped

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")

FULL: dict[str, Any] = {"class": "usage_limit", "code": "api_error_429", "message": "Try again later."}  # fmt: skip
REFUSED: dict[str, Any] = {"class": "provider_error", "code": "cyberPolicy", "message": "This content was flagged. See https://example.org/why"}  # fmt: skip
HOUR = 60 * MIN


def stops(on: Machine, name: str, why: dict[str, Any] | None, by: str = "codex") -> None:  # fmt: skip
    """The last turn of a thread has just ended with an error."""
    on.sql(
        "UPDATE orchestration_v2_projection_runs SET status = 'failed', completed_at = ?, payload_json = ? WHERE thread_id = ?",
        *(stamp(time.time()), json.dumps({"providerInstanceId": by}), f"mcp:{name}"),
    )
    if why is None:
        return
    on.sql(
        "CREATE TABLE IF NOT EXISTS orchestration_v2_projection_turn_items(turn_item_id TEXT PRIMARY KEY, run_id TEXT, ordinal INTEGER, type TEXT, payload_json TEXT)"
    )
    on.sql(
        "CREATE INDEX IF NOT EXISTS orchestration_v2_projection_turn_items_run_ordinal_idx ON orchestration_v2_projection_turn_items(run_id, ordinal)"
    )
    on.sql(
        "INSERT OR REPLACE INTO orchestration_v2_projection_turn_items VALUES(?, ?, 9, 'error', ?)",
        *(f"item:{name}", f"run:{name}", json.dumps({"failure": why})),
    )


def person(on: Machine, name: str) -> None:
    """A thread that a person has begun."""
    on.thread(name, own=False)
    on.sql(
        "INSERT INTO orchestration_v2_projection_messages VALUES(?, ?, 'user', ?, ?)",
        *(f"first-{name}", f"mcp:{name}", "2026-12-25T01:00:00.000Z"),
        json.dumps({"createdBy": "user"}),
    )


@pytest.fixture(autouse=True)
def by_day(monkeypatch: pytest.MonkeyPatch) -> None:
    """The phone waits longer at night, and these tests run at any hour."""
    monkeypatch.setattr(stopped, "NIGHT_S", stopped.TOGETHER_S)


@pytest.fixture
def phone(lead: Desk, monkeypatch: pytest.MonkeyPatch) -> Program:
    """What reaches the owner. A process of its own waits for it, and here nobody waits for that process."""

    def at_once(code: str, *args: str) -> None:
        assert "stopped" in code
        stopped.tell_owner(*args)

    monkeypatch.setattr(migration_view, "away", at_once)
    return Program(lead.on, "account-helper")


def sees(on: Machine) -> None:
    """A look, and what comes after it."""
    on.look()
    stopped.tells(on.config.state, time.time())


def both(on: Machine, later: Callable[[float], None]) -> None:
    """The look that finds something for the owner, and the one after it, which has waited for more of the same moment."""
    sees(on)
    later(5 * MIN)
    sees(on)


def test_a_thread_that_ended_with_an_error_is_said_once(
    lead: Desk, writer: Desk, later: Callable[[float], None]
) -> None:
    stops(lead.on, "beta", REFUSED)
    lead.on.look()
    later(2 * MIN)
    assert lead.reads() == "", "it may go on by itself"
    later(4 * MIN)
    said = lead.reads()
    assert "ORDERS IS STUCK, 6 min ago: Its last turn ended with an error" in said
    assert "This content was flagged." in said
    assert f't3_thread_send(threadId="mcp:beta", environmentId="{lead.on.id}")' in said
    later(HOUR)
    assert lead.reads() == ""
    assert "ORDERS IS STUCK" in lead.run(), "it stays there as long as it is so"
    assert "nothing of yours is open" in writer.run(), "nobody has said it"
    lead.on.runs("beta", "running")
    lead.on.look()
    assert "STUCK" not in lead.run()


def test_an_account_without_room_says_when_there_is_some_again(
    lead: Desk,
    another: Callable[[str], Machine],
    later: Callable[[float], None],
) -> None:
    two = another("two")
    launched(two, "gamma", "STOCK: counts", "mcp:alpha", lead.on.id)
    stops(two, "gamma", {**FULL, "resetAt": stamp(time.time() + 3 * HOUR + 90)}, "claudeAgent")  # fmt: skip
    two.look()
    lead.on.look()
    lead.on.meets(two)
    later(6 * MIN)
    said = lead.reads()
    assert "STOCK IS STUCK, 6 min ago: Claude's account has no room left" in said
    assert "room again in 3 h at the latest" in said, "in 2 h and 54 min"
    assert "t3_thread_send" not in said, "a message would only fail as well"


def test_what_t3_says_by_itself_is_left_to_it(
    lead: Desk, writer: Desk, later: Callable[[float], None]
) -> None:
    child = {"parentThreadId": "mcp:alpha", "relationshipToParent": "subagent"}
    lead.on.thread("child", own=False, lineage=child)
    stops(lead.on, "child", REFUSED)
    lead.on.look()
    later(6 * MIN)
    assert lead.reads() == ""


@pytest.mark.parametrize("why", [None, {"class": 7}, {**REFUSED, "message": "Write to a@example.org"}])  # fmt: skip
def test_without_a_reason_that_can_be_shown_it_is_said_all_the_same(
    lead: Desk,
    writer: Desk,
    later: Callable[[float], None],
    why: dict[str, Any] | None,
) -> None:
    stops(lead.on, "beta", why)
    lead.on.look()
    later(6 * MIN)
    said = lead.reads()
    assert "ORDERS IS STUCK, 6 min ago: Its last turn ended with an error" in said
    assert "example.org" not in said


def test_whoever_rests_with_a_report_is_said_once_for_each_line(
    lead: Desk, writer: Desk, later: Callable[[float], None]
) -> None:
    writer.say("Half done")
    lead.reads(begins=True)
    lead.on.runs("beta", "completed")
    lead.on.look()
    later(20 * MIN)
    assert lead.reads(begins=True) == ""
    later(15 * MIN)
    said = lead.reads()
    assert "ORDERS RESTS since 35 min, and its last line is a report, not ready: Half done" in said  # fmt: skip
    assert 'threadId="mcp:beta"' in said
    assert lead.reads(begins=True) == "", "once"
    writer.say("Nearly done")
    lead.reads(begins=True)
    later(35 * MIN)
    assert "Nearly done" in lead.reads(), "and once for the next one"


@pytest.mark.parametrize(
    "how", ["ready", "taken", "asked", "works", "settled", "child", "card"]
)
def test_whoever_may_rest_is_left_alone(
    lead: Desk, writer: Desk, later: Callable[[float], None], how: str
) -> None:
    more = {"ready": ["--ready"], "asked": ["--word", "Blue?", "--until-then", "I wait"]}  # fmt: skip
    writer.say("Half done", *more.get(how, []))
    if how == "settled":
        lead.on.thread("beta", own=False, settledOverride="settled")
    if how == "child":
        # T3 has brought its result to the lead.
        child = {"parentThreadId": "mcp:alpha", "relationshipToParent": "subagent"}
        lead.on.thread("beta", own=False, lineage=child)
    if how != "works":
        lead.on.runs("beta", "completed")
    if how == "card":
        leaves(lead.on, "beta", "card")
    lead.on.look()
    later(2 * MIN)
    lead.reads(begins=True)
    if how == "taken":
        lead.run("take", "ORDERS")
    later(HOUR)
    assert "RESTS" not in lead.reads(begins=True) + lead.run()


def test_what_is_still_open_is_named_at_the_beginning_of_a_turn(
    lead: Desk, writer: Desk, later: Callable[[float], None]
) -> None:
    """The lead has read it, and a summary of the conversation may have left it out."""
    writer.say("--word", "Blue?", "--until-then", "Green")
    writer.say("--dont", "Don't release before the walk")
    later(2 * MIN)
    assert "Blue?" in lead.reads()
    assert lead.reads(begins=True) == "", "only a moment ago"
    later(HOUR)
    assert lead.reads() == "", "at no other step"
    said = lead.reads(begins=True)
    assert said == "Still open on your desk: 2, the oldest for 1 h. `harness desk` shows them."  # fmt: skip
    assert lead.reads(begins=True) == "", "once in an hour"


def test_a_lead_that_rests_is_woken_once_for_all_of_it(
    lead: Desk, writer: Desk, t3: Program, later: Callable[[float], None]
) -> None:
    launched(lead.on, "gamma", "STOCK: counts", "mcp:alpha")
    stops(lead.on, "beta", REFUSED)
    stops(lead.on, "gamma", REFUSED)
    later(6 * MIN)
    sees(lead.on)
    assert t3.calls() == [], "a lead that works reads it at the next step"
    lead.on.runs("alpha", "completed")
    sees(lead.on)
    [call] = t3.calls()
    assert call.startswith("thread|send|mcp:alpha|-|From the harness, not from your user")  # fmt: skip
    assert "ORDERS IS STUCK" in call and "STOCK IS STUCK" in call
    later(20 * MIN)
    sees(lead.on)
    assert len(t3.calls()) == 1
    assert lead.reads(begins=True) == "", "the message has said it"


def test_nobody_is_woken_for_what_is_long_past(
    lead: Desk,
    writer: Desk,
    t3: Program,
    phone: Program,
    later: Callable[[float], None],  # fmt: skip
) -> None:
    stops(lead.on, "beta", REFUSED)
    lead.on.runs("alpha", "completed")
    later(25 * HOUR)
    sees(lead.on)
    assert t3.calls() == phone.calls() == []
    assert "ORDERS IS STUCK, 25 h ago" in lead.reads(begins=True)


def test_leads_that_have_stopped_keep_no_place_from_others(
    lead: Desk,
    writer: Desk,
    t3: Program,
    phone: Program,
    later: Callable[[float], None],  # fmt: skip
) -> None:
    for n in range(4):
        person(lead.on, f"lead{n}")
        launched(lead.on, f"unit{n}", f"UNIT{n}: x", f"mcp:lead{n}")
        stops(lead.on, f"unit{n}", REFUSED)
        stops(lead.on, f"lead{n}", REFUSED)
    later(6 * MIN)
    stops(lead.on, "beta", REFUSED)
    lead.on.runs("alpha", "completed")
    later(6 * MIN)
    both(lead.on, later)
    assert "ORDERS IS STUCK" in t3.calls()[0]
    # The four leads are the owner's own threads. That is one message, and none for each that waits for them.
    [call] = phone.calls()
    assert "4 threads have stopped with an error, and 4 more wait for them." in call


def test_a_question_that_came_with_no_message_wakes_the_lead_as_well(
    lead: Desk, writer: Desk, t3: Program, later: Callable[[float], None]
) -> None:
    lead.on.runs("alpha", "completed")
    writer.say("--dont", "Don't release before the walk")
    later(5 * MIN)
    sees(lead.on)
    assert t3.calls() == [], "the message may still come"
    later(6 * MIN)
    sees(lead.on)
    assert "SAYS DON'T, 11 min ago: Don't release" in t3.calls()[0]


def test_a_question_whose_message_came_wakes_nobody_again(
    lead: Desk, writer: Desk, t3: Program, later: Callable[[float], None]
) -> None:
    call = re.search(r"message=(\".*\")\)`", writer.say("--stuck", "No disk"))
    assert call
    gets(lead.on, "alpha", "beta", json.loads(call[1]))
    lead.on.runs("alpha", "completed")
    later(11 * MIN)
    sees(lead.on)
    assert t3.calls() == [], "also if the hooks of the lead do not run"


def test_a_stop_stays_the_same_whatever_else_changes_in_the_thread(
    lead: Desk, writer: Desk, later: Callable[[float], None]
) -> None:
    stops(lead.on, "beta", REFUSED)
    later(6 * MIN)
    lead.on.look()
    assert "ORDERS IS STUCK" in lead.reads()
    about = json.dumps({"updatedAt": stamp(time.time())})
    lead.on.sql(
        "UPDATE orchestration_v2_projection_threads SET payload_json = json_patch(payload_json, ?) WHERE thread_id = 'mcp:beta'",
        about,
    )
    lead.on.look()
    later(6 * MIN)
    assert lead.reads(begins=True) == ""
    assert "ORDERS IS STUCK, 12 min ago" in lead.run()


def test_two_that_look_at_the_same_moment_wake_a_lead_once(
    lead: Desk, writer: Desk, t3: Program, later: Callable[[float], None]
) -> None:
    t3.at.write_text(t3.at.read_text().replace("exit 0", "sleep 0.5; exit 0"))
    stops(lead.on, "beta", REFUSED)
    lead.on.runs("alpha", "completed")
    lead.on.look()
    later(6 * MIN)
    state, now = lead.on.config.state, time.time()
    both = [threading.Thread(target=stopped.tells, args=(state, now)) for _ in "ab"]
    for one_ in both:
        one_.start()
    for one_ in both:
        one_.join()
    assert len(t3.calls()) == 1
    # Another one that stops right after it does not wait for the pause after a failure.
    launched(lead.on, "gamma", "STOCK: counts", "mcp:alpha")
    stops(lead.on, "gamma", REFUSED)
    later(6 * MIN)
    sees(lead.on)
    assert len(t3.calls()) == 2 and "ORDERS" not in t3.calls()[1]


def test_a_lead_that_somebody_has_settled_is_never_woken(
    lead: Desk,
    writer: Desk,
    t3: Program,
    phone: Program,
    later: Callable[[float], None],  # fmt: skip
) -> None:
    stops(lead.on, "beta", REFUSED)
    lead.on.thread("alpha", own=False, state="completed", settledOverride="settled")
    later(2 * HOUR)
    sees(lead.on)
    assert t3.calls() == phone.calls() == []


def test_if_t3_does_not_answer_it_is_tried_again_and_then_the_owner_hears(
    lead: Desk,
    writer: Desk,
    t3: Program,
    phone: Program,
    later: Callable[[float], None],  # fmt: skip
) -> None:
    t3.works(False)
    stops(lead.on, "beta", REFUSED)
    lead.on.runs("alpha", "completed")
    for wait, calls in ((6, 1), (1, 1), (10, 2)):
        later(wait * MIN)
        sees(lead.on)
        assert len(t3.calls()) == calls
    assert phone.calls() == []
    later(HOUR)
    both(lead.on, later)
    assert "A lead that others wait for can't be reached. Open T3" in phone.calls()[0]
    t3.works(True)
    later(11 * MIN)
    sees(lead.on)
    sees(lead.on)
    assert "This content was flagged" in t3.calls()[-1] and len(phone.calls()) == 1
    assert len(t3.calls()) == 4


def test_if_the_lead_has_stopped_too_the_owner_hears_it_once_and_without_a_name(
    lead: Desk,
    writer: Desk,
    t3: Program,
    phone: Program,
    later: Callable[[float], None],  # fmt: skip
) -> None:
    person(lead.on, "alpha")
    stops(lead.on, "beta", REFUSED)
    stops(lead.on, "alpha", REFUSED)
    later(6 * MIN)
    sees(lead.on)
    assert phone.calls() == [], "more of the same moment may come"
    later(5 * MIN)
    sees(lead.on)
    # Another one that stops later rings no second time.
    launched(lead.on, "gamma", "STOCK: counts", "mcp:alpha")
    stops(lead.on, "gamma", REFUSED)
    later(12 * MIN)
    both(lead.on, later)
    [call] = phone.calls()
    assert re.fullmatch(r"tell\|--key\|desk-[0-9a-f]{6}\|[ -~]{1,200}\|", call)
    assert "|A thread has stopped with an error, and 1 more waits for it. Open T3 to see which.|" in call  # fmt: skip
    assert "ORDERS" not in call and "flagged" not in call and "alpha" not in call
    assert t3.calls() == []


def test_an_account_without_room_is_told_by_whoever_looks_after_the_accounts(
    lead: Desk,
    writer: Desk,
    t3: Program,
    phone: Program,
    later: Callable[[float], None],  # fmt: skip
) -> None:
    full = {**FULL, "resetAt": stamp(time.time() + 9 * HOUR)}
    person(lead.on, "alpha")
    stops(lead.on, "beta", full)
    stops(lead.on, "alpha", full, "claudeAgent")
    person(lead.on, "own")
    stops(lead.on, "own", full)
    for _ in range(3):
        later(40 * MIN)
        sees(lead.on)
    assert phone.calls() == t3.calls() == []
    # Once the lead goes on, it reads what lies there.
    lead.on.runs("alpha", "running")
    lead.on.look()
    assert "ORDERS IS STUCK, 2 h ago" in lead.reads()


def test_whoever_waits_for_a_lead_without_room_is_said_after_an_hour(
    lead: Desk,
    writer: Desk,
    t3: Program,
    phone: Program,
    later: Callable[[float], None],  # fmt: skip
) -> None:
    """The lead may have to wait for days. That its account is full is known, but not that somebody waits for it with an
    error of their own."""
    person(lead.on, "alpha")
    stops(lead.on, "alpha", FULL, "claudeAgent")
    stops(lead.on, "beta", REFUSED)
    later(50 * MIN)
    both(lead.on, later)
    assert phone.calls() == []
    later(10 * MIN)
    both(lead.on, later)
    [call] = phone.calls()
    assert "|A thread has stopped with an error. Open T3 to see which.|" in call


def test_a_stop_goes_one_step_up(
    lead: Desk,
    writer: Desk,
    t3: Program,
    phone: Program,
    later: Callable[[float], None],  # fmt: skip
) -> None:
    launched(lead.on, "gamma", "PART: one of it", "mcp:beta")
    stops(lead.on, "gamma", REFUSED)
    stops(lead.on, "beta", REFUSED)
    lead.on.runs("alpha", "completed")
    later(6 * MIN)
    sees(lead.on)
    assert "ORDERS IS STUCK" in t3.calls()[0] and "PART" not in t3.calls()[0]
    assert phone.calls() == []


@pytest.mark.parametrize("leads", [True, False])
def test_a_thread_whose_lead_nobody_knows_goes_to_whoever_leads_there(
    leads: bool,
    lead: Desk,
    writer: Desk,
    t3: Program,
    phone: Program,
    later: Callable[[float], None],
) -> None:
    """It moved before anybody here noted who had begun it. Only if nobody leads there it is the owner's."""
    if leads:
        writer.say("Half done")
    lead.on.sql(
        "INSERT INTO orchestration_v2_projection_threads VALUES('thread:import:1', 'project', 'Moved', '{}')"
    )
    lead.on.sql(
        "INSERT INTO orchestration_v2_projection_runs VALUES('run:own', 'thread:import:1', 1, 'failed', ?1, ?1, NULL)",
        stamp(time.time()),
    )
    lead.on.runs("alpha", "completed")
    later(6 * MIN)
    both(lead.on, later)
    if leads:
        assert phone.calls() == []
        assert "Moved IS STUCK" in t3.calls()[0]
        assert "(nobody knows who gave it its work, and you lead there)" in t3.calls()[0]  # fmt: skip
        return
    assert t3.calls() == []
    [call] = phone.calls()
    assert "|A thread has stopped with an error. Open T3 to see which.|" in call


def test_what_did_not_reach_the_owner_is_tried_again_with_the_same_key(
    lead: Desk, t3: Program, phone: Program, later: Callable[[float], None]
) -> None:
    person(lead.on, "own")
    stops(lead.on, "own", REFUSED)
    phone.works(False)
    for wait, calls in ((6, 0), (5, 1), (5, 1), (6, 2)):
        later(wait * MIN)
        sees(lead.on)
        assert len(phone.calls()) == calls
    phone.works(True)
    later(11 * MIN)
    sees(lead.on)
    later(HOUR)
    sees(lead.on)
    assert len(phone.calls()) == 3 and len({*phone.calls()}) == 1


@pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
def test_nobody_waits_until_the_phone_has_shown_it(
    lead: Desk, t3: Program, later: Callable[[float], None]
) -> None:
    """The command takes minutes, and whoever looks here has no more than two."""
    phone = Program(lead.on, "account-helper")
    phone.at.write_text(phone.at.read_text().replace("exit 0", "sleep 2; exit 0"))
    person(lead.on, "own")
    stops(lead.on, "own", REFUSED)
    lead.on.look()
    later(6 * MIN)
    state = lead.on.config.state
    stopped.tells(state, time.time())
    later(6 * MIN)
    began = time.monotonic()
    stopped.tells(state, time.time())
    assert time.monotonic() - began < 1.5

    def told() -> list[str]:
        with desk.writing(state) as db:
            rows = db.execute("SELECT what FROM desk_told WHERE what LIKE '%owner%'")
            return [row[0] for row in rows]

    assert told() == ["tried:owner"]
    until = time.monotonic() + 15
    while told() == ["tried:owner"] and time.monotonic() < until:
        time.sleep(0.1)
    [what] = told()
    assert re.fullmatch("owner:[0-9a-f]{6}", what) and len(phone.calls()) == 1


def test_whoever_comes_from_another_machine_wakes_a_lead_too(
    lead: Desk,
    writer: Desk,
    t3: Program,
    another: Callable[[str], Machine],
    later: Callable[[float], None],  # fmt: skip
) -> None:
    """At night nobody may work where the lead is."""
    two = another("two")
    stops(lead.on, "beta", REFUSED)
    lead.on.sql(
        "UPDATE orchestration_v2_projection_runs SET requested_at = ?1, completed_at = ?1 WHERE thread_id = 'mcp:beta'",
        stamp(time.time() - 7 * MIN),
    )
    lead.on.runs("alpha", "completed")
    two.look()
    two.meets(lead.on)
    until = time.time() + 10
    while not t3.calls() and time.time() < until:
        time.sleep(0.05)
    assert "ORDERS IS STUCK" in t3.calls()[0]


# ---- What the second reader found ---------------------------------------------------------------------------------------


def due(on: Machine) -> float:
    """In how many seconds somebody here looks again by themselves. None at all is far away."""
    at = stopped.alarm(on.config.state)
    return at.stat().st_mtime - time.time() if at.exists() else float("inf")


def test_somebody_looks_again_when_it_is_time_though_everybody_rests(
    lead: Desk,
    writer: Desk,
    t3: Program,
    later: Callable[[float], None],
    monkeypatch: pytest.MonkeyPatch,  # fmt: skip
) -> None:
    began: list[str] = []
    monkeypatch.setattr(neighbours, "begin", lambda: began.append("a look"))
    sees(lead.on)
    assert 290 < due(lead.on) <= 300, "as long as a thread works, it can stop"
    stops(lead.on, "beta", REFUSED)
    lead.on.runs("alpha", "completed")
    later(MIN)
    sees(lead.on)
    assert t3.calls() == [] and 230 < due(lead.on) <= 240, "when the pause is over"
    waits = lead.on.config.state
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        later(seconds)

    monkeypatch.setattr(time, "sleep", sleep)
    stopped.sleeps(str(waits))
    assert began == ["a look"] and 230 < sum(slept) < 260
    monkeypatch.undo()


def test_nobody_waits_for_nothing(
    lead: Desk, writer: Desk, t3: Program, later: Callable[[float], None]
) -> None:
    lead.on.runs("alpha", "completed")
    lead.on.runs("beta", "completed")
    sees(lead.on)
    assert due(lead.on) == float("inf")
    writer.say("Half done")
    lead.reads(begins=True)
    lead.on.runs("beta", "completed")
    sees(lead.on)
    assert 29 * MIN < due(lead.on) <= 30 * MIN, "it may rest too long"
    later(31 * MIN)
    sees(lead.on)
    assert "ORDERS RESTS" in t3.calls()[0] and due(lead.on) == float("inf")


@pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
def test_the_one_that_sleeps_starts_a_look_in_a_process_of_its_own(
    lead: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HARNESS_DESK_ALARM")
    state, notes = lead.on.config.state, neighbours.store(lead.on.config.state).parent
    # Then the look sets no alarm of its own.
    lead.on.runs("alpha", "completed")
    lead.on.runs("beta", "completed")
    lead.on.here()
    stopped.wakes_at(state, time.time() + 1)
    until = time.monotonic() + 20
    while not (notes / "asked").exists() and time.monotonic() < until:
        time.sleep(0.1)
    assert (notes / "asked").exists() and stopped.nobody_sleeps(state)


@pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
def test_there_is_never_more_than_one_that_sleeps(
    lead: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HARNESS_DESK_ALARM")
    state, started = lead.on.config.state, list[str]()
    lead.on.here()
    real = migration_view.away

    def away(code: str, *args: str) -> None:
        started.append(code)
        real(code, *args)

    monkeypatch.setattr(migration_view, "away", away)
    stopped.wakes_at(state, time.time() + 60)
    time.sleep(1.5)
    stopped.wakes_at(state, time.time() + 90)
    assert len(started) == 1
    assert stopped.alarm(state).stat().st_mtime - time.time() < 60, "the sooner counts"
    # It ends as soon as nobody waits for anything any more.
    stopped.alarm(state).unlink()
    until = time.monotonic() + 15
    while not stopped.nobody_sleeps(state) and time.monotonic() < until:
        time.sleep(0.2)
    assert stopped.nobody_sleeps(state)


def test_a_thread_that_has_moved_keeps_its_lead_though_t3_forgets_it(
    lead: Desk,
    writer: Desk,
    t3: Program,
    another: Callable[[str], Machine],
    later: Callable[[float], None],  # fmt: skip
) -> None:
    """It has never said anything on the desk, so only the machine that it has left knows. T3 takes all its messages along and
    keeps none there, so that machine has to have looked before."""
    lead.on.look()
    two = another("two")
    two.thread("delta", own=False)
    two.sql(
        "INSERT INTO orchestration_v2_projection_messages VALUES('d1', 'mcp:delta', 'user', ?, ?)",
        *(
            "2026-12-25T01:00:00.000Z",
            json.dumps({"createdBy": "user", "creationSource": "server"}),
        ),  # fmt: skip
    )
    gone: dict[str, Any] = {"handoff": {"state": "departed", "environmentId": two.id, "threadId": "mcp:delta"}}  # fmt: skip
    lead.on.thread("beta", own=False, **gone)
    lead.on.sql(
        "DELETE FROM orchestration_v2_projection_messages WHERE thread_id = 'mcp:beta'"
    )
    lead.on.look()
    two.look()
    two.meets(lead.on)
    stops(two, "delta", {**FULL, "resetAt": stamp(time.time() + HOUR)}, "claudeAgent")
    two.look()
    lead.on.meets(two)
    lead.on.runs("alpha", "completed")
    later(6 * MIN)
    sees(lead.on)
    assert "The work of delta IS STUCK" in t3.calls()[0]


@pytest.mark.parametrize("what", ["waits", "settled", "goes on", "works"])
def test_what_has_changed_since_the_last_look_counts(
    lead: Desk,
    writer: Desk,
    t3: Program,
    phone: Program,
    later: Callable[[float], None],
    what: str,  # fmt: skip
) -> None:
    """A message to a thread that waits for a person would be taken for the answer."""
    stops(lead.on, "beta", REFUSED)
    lead.on.runs("alpha", "completed")
    later(6 * MIN)
    lead.on.look()
    if what == "goes on":
        lead.on.runs("beta", "running")
    elif what == "settled":
        lead.on.thread("alpha", own=False, state="completed", settledOverride="settled")
    else:
        lead.on.runs("alpha", "waiting" if what == "waits" else "running")
    stopped.tells(lead.on.config.state, time.time())
    assert t3.calls() == phone.calls() == []


def test_ten_that_stop_at_once_are_one_message(
    lead: Desk, t3: Program, later: Callable[[float], None]
) -> None:
    for n in range(10):
        launched(lead.on, f"unit{n}", f"UNIT{n}: x", "mcp:alpha")
        stops(lead.on, f"unit{n}", REFUSED)
    lead.on.runs("alpha", "completed")
    later(6 * MIN)
    sees(lead.on)
    sees(lead.on)
    [call] = t3.calls()
    assert all(f"UNIT{n} IS STUCK" in call for n in range(10))
    assert call.count("t3_thread_send") == desk.SHOWN, "the others in one line each"
    lead.on.runs("alpha", "running")
    lead.on.look()
    assert "UNIT" not in lead.reads(begins=True)


@pytest.mark.parametrize(
    ("left", "said"),
    [
        (71 * HOUR, "room again in 3 days at the latest. A message only fails too"),
        (175 * MIN, "room again in 3 h at the latest. A message only fails too"),
        (50, "room again in 1 min at the latest. A message only fails too"),
        (-10, "and there is room again by now. A message wakes it: `t3_thread_send("),
    ],
)
def test_the_time_is_never_said_too_early(
    lead: Desk, writer: Desk, later: Callable[[float], None], left: float, said: str
) -> None:
    again = stamp(time.time() + 6 * MIN + left)
    stops(lead.on, "beta", {**FULL, "resetAt": again}, "claudeAgent")
    lead.on.look()
    later(6 * MIN)
    assert said in lead.reads()


def test_what_only_the_old_lead_has_read_is_new_to_the_next_one(
    lead: Desk,
    writer: Desk,
    t3: Program,
    another: Callable[[str], Machine],
    capsys: pytest.CaptureFixture[str],
    later: Callable[[float], None],  # fmt: skip
) -> None:
    two = another("two")
    two.thread("next", own=False)
    lead.on.look()
    two.look()
    two.meets(lead.on)
    stops(lead.on, "beta", REFUSED)
    later(6 * MIN)
    lead.on.look()
    assert "ORDERS IS STUCK" in lead.reads()
    # Over there nobody knows of it yet.
    later(MIN)
    slow(lead.on, 7 * MIN)
    new = Desk(two, "next", capsys)
    assert "STUCK" not in new.run("take-over", "mcp:alpha", "--at", lead.on.id)
    two.look()
    two.meets(lead.on)
    assert "ORDERS IS STUCK" in new.reads()
    assert new.reads() == "", "and only once"


def test_a_task_of_a_lead_that_has_handed_over_is_said_to_the_next_one(
    lead: Desk, capsys: pytest.CaptureFixture[str], later: Callable[[float], None]
) -> None:
    """T3 brings its end to the one that delegated it, and that one leads no more."""
    child = {"parentThreadId": "mcp:alpha", "relationshipToParent": "subagent"}
    lead.on.thread("child", own=False, lineage=child)
    lead.on.thread("next", own=False)
    lead.on.look()
    new = Desk(lead.on, "next", capsys)
    new.run("take-over", "mcp:alpha")
    stops(lead.on, "child", REFUSED)
    lead.on.look()
    later(6 * MIN)
    assert "The work of child IS STUCK" in new.reads()


def test_the_desk_says_what_it_cannot_see(
    lead: Desk, writer: Desk, later: Callable[[float], None]
) -> None:
    writer.say("Half done")
    lead.reads(begins=True)
    stops(lead.on, "beta", REFUSED)
    lead.on.sql(
        "ALTER TABLE orchestration_v2_projection_runs RENAME COLUMN completed_at TO done_at"
    )
    lead.on.look()
    assert "can't be seen here right now which threads have stopped" in lead.run()
    later(HOUR)
    assert "which threads have stopped" in lead.reads(begins=True)
    assert "which threads have stopped" not in lead.reads(begins=True), "once in a day"


def test_the_desk_says_that_the_owner_cannot_be_told(
    lead: Desk, t3: Program, later: Callable[[float], None]
) -> None:
    person(lead.on, "own")
    stops(lead.on, "own", REFUSED)
    later(6 * MIN)
    sees(lead.on)
    lead.on.look()
    assert "The owner can't be told from here: account-helper is missing" in lead.run()


def test_what_somebody_has_stopped_by_hand_stays_so(
    lead: Desk,
    writer: Desk,
    t3: Program,
    phone: Program,
    later: Callable[[float], None],  # fmt: skip
) -> None:
    began = json.dumps({"startedAt": stamp(time.time())})
    ends_ = "UPDATE orchestration_v2_projection_runs SET status = 'cancelled', payload_json = ? WHERE thread_id = ?"
    person(lead.on, "alpha")
    writer.say("Half done")
    lead.reads(begins=True)
    lead.on.sql(ends_, began, "mcp:beta")
    lead.on.look()
    later(HOUR)
    assert "RESTS" not in lead.run()
    launched(lead.on, "gamma", "STOCK: counts", "mcp:alpha")
    stops(lead.on, "gamma", REFUSED)
    lead.on.sql(ends_, began, "mcp:alpha")
    later(6 * MIN)
    both(lead.on, later)
    assert t3.calls() == phone.calls() == [], "they did it themselves"
    later(50 * MIN)
    both(lead.on, later)
    assert t3.calls() == [] and "A thread has stopped" in phone.calls()[0]


def test_at_night_the_phone_waits_as_long_as_for_the_accounts(monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    monkeypatch.setattr(stopped, "NIGHT_S", 900)
    at = [datetime(2026, 12, 25, hour, 59).timestamp() for hour in (22, 23, 0, 6, 7)]
    waits = [stopped._together(one) for one in at]  # pyright: ignore[reportPrivateUsage]
    assert waits == [300, 900, 900, 900, 300]


def test_whoever_takes_over_is_not_woken_for_themselves(
    lead: Desk, writer: Desk, t3: Program, later: Callable[[float], None]
) -> None:
    writer.say("Half done", "--stuck", "No disk")
    lead.on.look()
    writer.run("take-over", "mcp:alpha")
    lead.on.runs("beta", "completed")
    lead.on.look()
    later(HOUR)
    sees(lead.on)
    assert t3.calls() == [] and "RESTS" not in writer.run()
    assert "On your desk" not in writer.run(), "it has nothing to tell itself"


def test_what_a_hook_throws_away_was_not_read(
    lead: Desk,
    writer: Desk,
    later: Callable[[float], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It has half a second. If the time is up, all of its text is gone."""
    writer.say("--word", "Blue?", "--until-then", "I take green")
    later(2 * MIN)

    def slow_(*_: object) -> list[str]:
        raise migration_view.Late

    with monkeypatch.context() as patch:
        patch.setattr(desk, "_for_sender", slow_)
        with pytest.raises(migration_view.Late):
            lead.reads()
    with monkeypatch.context() as patch:
        # It is noted already, so this text has to come out.
        patch.setattr(desk, "spread", slow_)
        assert "Blue?" in lead.reads()
    assert lead.reads() == ""


def test_whoever_needs_a_look_at_some_time_gets_it(
    lead: Desk, later: Callable[[float], None]
) -> None:
    """A reader that never answers makes nothing happen, so nobody would look."""
    state = lead.on.config.state
    for name in ("alpha", "beta"):
        lead.on.runs(name, "completed")
    sees(lead.on)
    assert due(lead.on) == float("inf")
    stopped.look_again(state, "a reader", time.time() + 200)
    stopped.look_again(state, "a verdict", time.time() + 90)
    sees(lead.on)
    assert 80 < due(lead.on) <= 90, "also after a look that has nothing to do"
    stopped.look_again(state, "a verdict", 0)
    later(100)
    sees(lead.on)
    assert 90 < due(lead.on) <= 100
    stopped.look_again(state, "a reader", time.time() + 250)
    # The alarm that was set stays. One look too many does no harm, one too few would.
    later(110)
    sees(lead.on)
    assert 130 < due(lead.on) <= 140, "the new time counts"
    later(141)
    sees(lead.on)
    assert due(lead.on) == float("inf"), "it is over with this look"


@pytest.mark.parametrize("above", ["rests", "nobody"])
def test_what_was_said_to_a_settled_lead_goes_to_whoever_is_above(
    above: str,
    lead: Desk,
    writer: Desk,
    t3: Program,
    phone: Program,
    later: Callable[[float], None],
) -> None:
    """Nobody has taken over, and its writer still works."""
    leads = "beta" if above == "rests" else "boss"
    person(lead.on, "boss")
    launched(lead.on, "gamma", "PART: one of it", f"mcp:{leads}")
    part = Desk(lead.on, "gamma", lead.cap)
    lead.on.look()
    lead.on.thread(leads, own=False, settledOverride="settled")
    lead.on.look()
    said = part.say("Half done", "--word", "Blue?", "--until-then", "I take green")
    lead.on.runs("alpha", "completed")
    later(11 * MIN)
    both(lead.on, later)
    if above == "nobody":
        assert "Your lead is settled, and nobody is above them." in said
        assert "Say it to your user here as well." in said and "t3_thread" not in said
        assert t3.calls() == []
        [call] = phone.calls()
        assert "|A thread has a question that only you can answer. Open T3" in call
        return
    assert 't3_thread_send(threadId="mcp:alpha"' in said
    assert "Your lead is settled, so it goes to whoever leads them." in said
    assert "PART NEEDS YOUR WORD" in t3.calls()[0] and phone.calls() == []
    assert "PART NEEDS YOUR WORD" in lead.run() and "Half done" in lead.run()
    [id_] = set(re.findall(r"desk answer ([0-9a-f]{6})", lead.run()))
    lead.run("answer", id_, "Yes, blue")
    assert "Yes, blue" in part.reads()


def test_an_open_dont_of_a_lead_below_is_named_to_whoever_is_above(
    lead: Desk, writer: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    launched(lead.on, "gamma", "PART: one of it", "mcp:beta")
    Desk(lead.on, "gamma", lead.cap).say("--dont", "Don't release before the walk")
    state = lead.on.config.state

    def nowhere(_: Path) -> set[str]:
        return set()

    monkeypatch.setattr(desk, "_works_in", nowhere)
    lead.on.look()
    assert desk.donts(state, ME) == [], "the one below hears it"
    lead.on.thread("beta", own=False, settledOverride="settled")
    lead.on.look()
    [said] = desk.donts(state, ME)
    assert "before the walk" in said


def test_a_silent_machine_is_said_after_an_hour_by_the_machine_of_the_thread(
    lead: Desk,
    t3: Program,
    phone: Program,
    another: Callable[[str], Machine],
    later: Callable[[float], None],
) -> None:
    """Nobody knows whether the lead has heard it, and nobody says that it is settled."""
    two = another("two")
    two.thread("delta", own=False)
    launched(lead.on, "gamma", "STOCK: counts", "mcp:delta", two.id)
    two.look()
    lead.on.look()
    lead.on.meets(two)
    later(40 * MIN)
    stops(lead.on, "gamma", REFUSED)
    later(6 * MIN)
    both(lead.on, later)
    assert phone.calls() == [] == t3.calls()
    later(HOUR)
    both(lead.on, later)
    [call] = phone.calls()
    assert "|A lead that others wait for can't be reached. Open T3" in call


def test_whoever_can_be_reached_again_was_not_deaf_all_the_time(
    lead: Desk,
    writer: Desk,
    t3: Program,
    phone: Program,
    later: Callable[[float], None],
) -> None:
    t3.works(False)
    stops(lead.on, "beta", REFUSED)
    lead.on.runs("alpha", "completed")
    later(6 * MIN)
    sees(lead.on)
    t3.works(True)
    later(11 * MIN)
    sees(lead.on)
    sees(lead.on)
    assert len(t3.calls()) == 2
    t3.works(False)
    later(HOUR)
    launched(lead.on, "gamma", "STOCK: counts", "mcp:alpha")
    stops(lead.on, "gamma", REFUSED)
    later(6 * MIN)
    both(lead.on, later)
    assert phone.calls() == [], "the hour begins anew"


@pytest.mark.parametrize(
    ("state", "said"),
    [
        ("completed", "your lead rests. This wakes them: `t3_thread_send("),
        ("failed", "the last turn of your lead ended with an error. This may wake"),
        ("running", ""),
        ("cancelled", "nobody leads you now who could"),
    ],
)
def test_a_writer_hears_why_nobody_has_read_their_line(
    state: str, said: str, lead: Desk, writer: Desk, later: Callable[[float], None]
) -> None:
    person(lead.on, "alpha")
    writer.say("Half done")
    lead.on.look()
    # Only T3 knows it, no look has seen it yet.
    lead.on.runs("alpha", state)
    later(11 * MIN)
    text = writer.reads()
    assert (said in text) if said else text == ""
    assert writer.reads() == "", "once"


def test_a_person_at_a_shell_sees_what_no_lead_hears_of_and_can_answer(
    lead: Desk,
    writer: Desk,
    later: Callable[[float], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def shell(*args: str) -> str:
        lead.on.here()
        monkeypatch.delenv("T3CODE_THREAD_ID", raising=False)
        lead.cap.readouterr()
        assert harness_cli.main(["desk", *args]) == 0
        return lead.cap.readouterr().out

    person(lead.on, "boss")
    launched(lead.on, "gamma", "STOCK: counts", "mcp:boss")
    stock = Desk(lead.on, "gamma", lead.cap)
    writer.say("Half done")
    lead.on.look()
    assert "Each thread that said something has a lead" in shell()
    lead.on.thread("boss", own=False, settledOverride="settled")
    lead.on.look()
    stock.say("Nearly done", "--word", "Blue?", "--until-then", "I take green")
    said = shell()
    assert "What no lead hears of: 1 open, 1 lines" in said
    assert "STOCK NEEDS YOUR WORD" in said and "Nearly done" in said
    assert "ORDERS" not in said, "that one has a lead"
    [id_] = set(re.findall(r"desk answer ([0-9a-f]{6})", said))
    shell("answer", id_, "Yes, blue")
    assert "Yes, blue" in stock.reads() and "0 open, 1 lines" in shell()


def test_what_comes_after_the_phone_rang_waits_for_its_own_moment(
    lead: Desk, t3: Program, phone: Program, later: Callable[[float], None]
) -> None:
    person(lead.on, "one")
    person(lead.on, "two")
    stops(lead.on, "one", REFUSED)
    later(6 * MIN)
    both(lead.on, later)
    assert len(phone.calls()) == 1
    stops(lead.on, "two", REFUSED)
    later(6 * MIN)
    sees(lead.on)
    assert len(phone.calls()) == 1, "more of this moment may come"
    later(5 * MIN)
    sees(lead.on)
    assert len(phone.calls()) == 2


def test_the_door_lets_in_only_what_has_the_form(tmp_path: Path) -> None:
    door = neighbours_list._desk  # pyright: ignore[reportPrivateUsage]
    good: dict[str, Any] = {"lines": [], "asks": [], "marks": {}}
    assert door(good)["stops"] == [], "an older one says nothing of it"
    stop: dict[str, Any] = {"id": "a", "thread": "t", "unit": "U", "kind": desk.LIMIT, "text": "x", "at": 1.0, "resets": 0}  # fmt: skip
    bad = [{**stop, "kind": "word"}, {**stop, "thread": "a b"}, 7]
    assert door({**good, "stops": [stop, *bad]})["stops"] == [stop]
