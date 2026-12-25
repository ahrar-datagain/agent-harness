"""Who the lead is now, whether they rest, and what they have really read. All of it is invented."""

import json
import re
import time
from collections.abc import Callable
from typing import Any

import pytest
from tests.test_desk import Desk, gets, ids, launched, slow
from tests.test_desk import later as later
from tests.test_desk import lead as lead
from tests.test_desk import writer as writer
from tests.test_neighbours import Machine, stamp
from tests.test_neighbours import another as another
from tests.test_neighbours import ends as ends
from tests.test_neighbours import one as one
from tests.test_waiting import ME, MIN, Queue
from tests.test_waiting import queue as queue

import harness_cli
from harness_core import desk, neighbours

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")


def far(two: Machine, lead: Desk, cap: pytest.CaptureFixture[str]) -> Desk:
    launched(two, "gamma", "STOCK: counts", "mcp:alpha", lead.on.id)
    return Desk(two, "gamma", cap)


# ---- Whether the lead rests ---------------------------------------------------------------------------------------------


def test_a_lead_that_works_is_no_resting_one_because_a_message_waits(
    lead: Desk,
    writer: Desk,
    queue: Queue,
    another: Callable[[str], Machine],
    capsys: pytest.CaptureFixture[str],
) -> None:
    queue.put("One more thing")
    assert "There is nothing to send" in writer.say("Half done")
    two = another("two")
    there = far(two, lead, capsys)
    lead.on.look()
    two.look()
    two.meets(lead.on)
    assert "There is nothing to send" in there.say("Half done")
    # Once its turn is over, the one that waits says nothing against it.
    lead.on.sql(
        "UPDATE orchestration_v2_projection_runs SET status = 'completed' WHERE run_id = 'run:alpha'"
    )
    assert "This wakes them" in writer.say("Nearly done")


def test_a_message_that_was_taken_out_of_the_queue_was_no_turn(
    lead: Desk, writer: Desk, queue: Queue
) -> None:
    run = queue.put("Never mind")
    never = json.dumps({"userMessageId": "m2", "startedAt": None})
    lead.on.sql(
        "UPDATE orchestration_v2_projection_runs SET status = 'cancelled', payload_json = ? WHERE run_id = ?",
        *(never, run),
    )
    assert "There is nothing to send" in writer.say("Half done")
    lead.on.look()
    assert desk.world(lead.on.config.state, lead.on.id).states[lead.on.id, ME] == "running"  # fmt: skip
    # A turn that somebody has stopped is one.
    began = json.dumps({"startedAt": stamp(time.time())})
    lead.on.sql(
        "UPDATE orchestration_v2_projection_runs SET payload_json = ? WHERE run_id = ?",
        *(began, run),
    )
    lead.on.look()
    assert desk.world(lead.on.config.state, lead.on.id).states[lead.on.id, ME] == "cancelled"  # fmt: skip
    said = writer.say("Nearly done")
    assert "Your lead was stopped by hand, and nobody is above them" in said
    assert "t3_thread_send" not in said, "it would go on although somebody stopped it"


def test_what_is_ready_is_always_sent_and_shown_at_the_next_step(
    lead: Desk, writer: Desk, later: Callable[[float], None]
) -> None:
    """Else the lead ends its turn, the writer has ended theirs, and nobody ever reads it."""
    writer.say("Half done")
    assert "Half done" in lead.reads()
    said = writer.say("Done", "--ready")
    assert "nothing to send" not in said
    call = re.search(r"message=(\".*\")\)`", said)
    assert call and 't3_thread_send(threadId="mcp:alpha", mode="auto"' in said
    assert "ready · ORDERS" in lead.reads(), "a report was shown a moment ago"
    writer.say("Done, and tried", "--ready")
    call = re.search(r"message=(\".*\")\)`", writer.say("Done again", "--ready"))
    assert call
    gets(lead.on, "alpha", "beta", json.loads(call[1]))
    later(5)
    assert lead.reads() == "", "the message has said it"
    assert "Done again" in lead.run()


def test_the_message_of_one_line_says_nothing_about_the_next(
    lead: Desk, writer: Desk, later: Callable[[float], None]
) -> None:
    call = re.search(r"message=(\".*\")\)`", writer.say("Done", "--ready"))
    assert call
    gets(lead.on, "alpha", "beta", json.loads(call[1]))
    later(4)
    writer.say("Wait, it breaks the list")
    later(2)
    assert "Wait, it breaks the list" in lead.reads()


def test_a_report_wakes_nobody_on_another_machine_by_what_was_once_known(
    lead: Desk, another: Callable[[str], Machine], capsys: pytest.CaptureFixture[str]
) -> None:
    two = another("two")
    there = far(two, lead, capsys)
    unknown = there.say("Half done")
    assert "It isn't known here whether your lead rests" in unknown
    lead.on.runs("alpha", "completed")
    lead.on.look()
    two.look()
    two.meets(lead.on)
    said = there.say("Half done and more")
    assert "Your lead rested when this machine last heard of it" in said
    for one_ in (said, unknown):
        assert "This wakes them" not in one_ and "If your turn ends now" in one_
        assert f'environmentId="{lead.on.id}", threadId="mcp:alpha", mode="auto"' in one_  # fmt: skip


# ---- What the lead has read ---------------------------------------------------------------------------------------------


def test_only_the_message_that_names_a_question_counts_as_read(
    lead: Desk, writer: Desk, queue: Queue, later: Callable[[float], None]
) -> None:
    [id_] = set(ids(writer.say("--dont", "Don't release before the walk")))
    gets(lead.on, "alpha", "beta", "By the way, the list is blue")
    queue.put("And one that still waits")
    lead.on.look()
    later(2 * MIN)
    assert "SAYS DON'T, 2 min ago" in lead.reads()
    [id_] = set(ids(writer.say("--stuck", "No disk")))
    gets(lead.on, "alpha", "beta", f"ORDERS IS STUCK: No disk (harness desk answer {id_})")  # fmt: skip
    later(2 * MIN)
    assert lead.reads() == ""


# ---- The lead changes ---------------------------------------------------------------------------------------------------


def test_whoever_takes_over_has_the_whole_desk(
    lead: Desk,
    writer: Desk,
    another: Callable[[str], Machine],
    capsys: pytest.CaptureFixture[str],
    later: Callable[[float], None],  # fmt: skip
) -> None:
    two = another("two")
    there = far(two, lead, capsys)
    there.say("Counts fit", "--dont", "Don't count twice")
    said = writer.say("Half done", "--word", "Blue?", "--until-then", "Green")
    [id_] = set(ids(said))
    two.look()
    lead.on.look()
    lead.on.meets(two)
    launched(lead.on, "next", "LEAD · the next one", "mcp:alpha")
    new = Desk(lead.on, "next", capsys)
    assert new.run().startswith("Nothing lies on your desk")
    assert "2 open, 2 lines" in (told := new.run("take-over", "mcp:alpha"))
    assert "ORDERS" in told and "STOCK" in told
    assert "Thread mcp:next leads in your place now" in lead.run()
    assert "Don't count twice" in str(desk.donts(lead.on.config.state, "mcp:next"))
    assert 'threadId="mcp:next"' in writer.say("Done", "--ready")
    new.run("answer", id_, "Blue it is")
    assert "Blue it is" in writer.reads()
    assert "On your desk" not in lead.run()
    lead.on.look()
    two.look()
    two.meets(lead.on)
    assert 'threadId="mcp:next"' in there.say("Counted", "--ready")
    # And back again, which is the later word. It brings along what was said to the other one.
    launched(lead.on, "third", "PRICES · in cents", "mcp:next")
    Desk(lead.on, "third", capsys).say("Rounded")
    later(MIN)
    assert "3 lines" in (told := lead.run("take-over", "mcp:next"))
    assert "Rounded" in told
    assert "On your desk" not in new.run()
    assert 'threadId="mcp:alpha"' in writer.say("Done again", "--ready")


def test_nobody_takes_over_from_themselves_or_from_nobody(lead: Desk) -> None:
    assert "your own desk" in lead.run("take-over", "mcp:alpha", ok=False)
    assert "is no thread" in lead.run("take-over", "mcp alpha", ok=False)
    assert "No thread mcp:nobody is known" in lead.run("take-over", "mcp:nobody", ok=False)  # fmt: skip


def test_a_lead_that_is_settled_already_can_still_be_followed(
    lead: Desk,
    another: Callable[[str], Machine],
    capsys: pytest.CaptureFixture[str],
    later: Callable[[float], None],  # fmt: skip
) -> None:
    """The one before has been settled, nothing is open on its desk, and its writers still work."""
    two = another("two")
    there = far(two, lead, capsys)
    lead.on.thread("alpha", own=False, settledOverride="settled")
    two.thread("next", own=False)
    lead.on.look()
    two.look()
    two.meets(lead.on)
    new = Desk(two, "next", capsys)
    said = new.run("take-over", "mcp:alpha", "--at", lead.on.id)
    assert "You lead in the place of mcp:alpha now" in said
    assert "No open thread mcp:alpha is known there" in said, "it may be a slip"
    assert 'threadId="mcp:next"' in there.say("Done", "--ready")
    assert "No machine nowhere is known" in new.run("take-over", "mcp:alpha", "--at", "nowhere", ok=False)  # fmt: skip


def test_of_many_changes_of_the_lead_the_last_ones_are_told(lead: Desk) -> None:
    state, now = lead.on.config.state, time.time()
    with desk.writing(state) as db:
        rows = [(f"m\told{n:04}", "m\tnew", now + n) for n in range(desk.MOST + 9)]
        db.executemany("INSERT INTO desk_heirs VALUES(?, ?, ?)", rows)
    heirs = desk.everywhere(state, now)["heirs"]
    assert len(heirs) == desk.MOST and [*rows[-1]] in heirs


def test_a_dont_is_named_to_whoever_releases_and_not_only_to_the_lead(
    lead: Desk,
    writer: Desk,
    another: Callable[[str], Machine],
    capsys: pytest.CaptureFixture[str],
    tmp_path: Any,  # fmt: skip
) -> None:
    writer.say("--dont", "Don't release before the walk")
    state, says = lead.on.config.state, "Don't release before the walk"
    launched(lead.on, "helper", "CHECK · puts versions together", "mcp:alpha")
    lead.on.look()
    assert says in str(desk.donts(state, "mcp:helper", tmp_path))
    # A person at a shell, and a thread that has another lead: by the repository.
    lead.on.thread("other", own=False)
    for who in ("", "mcp:other"):
        assert says in str(desk.donts(state, who, lead.on.root)), who
        assert desk.donts(state, who, tmp_path) == [], who
    # Also if whoever said it is settled by now, and only the lead still works there.
    lead.on.thread("beta", own=False, settledOverride="settled")
    lead.on.look()
    for who in ("", "mcp:other"):
        assert says in str(desk.donts(state, who, lead.on.root)), who
    lead.on.patch.chdir(lead.on.root)
    lead.on.patch.delenv("T3CODE_THREAD_ID")
    capsys.readouterr()
    harness_cli.main(["work", "land", "no-such-item"])
    assert f"[don't] ORDERS says since 0 min: {says}" in capsys.readouterr().out
    harness_cli.main(["work", "land", "no-such-item", "--json"])
    assert "[don't]" not in capsys.readouterr().out, "only one answer for a program"


def test_if_nobody_can_say_who_leads_every_open_dont_is_named(
    lead: Desk, writer: Desk, tmp_path: Any
) -> None:
    writer.say("--dont", "Don't release before the walk")
    state = lead.on.config.state
    lead.on.thread("other", own=False)
    lead.on.look()
    assert desk.donts(state, "mcp:other", tmp_path) == []
    lead.on.sql("DROP INDEX orchestration_v2_projection_messages_latest_user_idx")
    said = str(desk.donts(state, "mcp:other", tmp_path))
    assert "Don't release before the walk" in said


def test_an_agent_that_has_moved_still_hears_the_donts_of_its_lead(
    lead: Desk, writer: Desk, another: Callable[[str], Machine], tmp_path: Any
) -> None:
    two = another("two")
    launched(lead.on, "helper", "CHECK: puts versions together", "mcp:alpha")
    Desk(lead.on, "helper", lead.cap).say("I put it together")
    writer.say("--dont", "Don't release before the walk")
    two.thread("delta", own=False)
    gone: dict[str, Any] = {"handoff": {"state": "departed", "environmentId": two.id, "threadId": "mcp:delta"}}  # fmt: skip
    lead.on.thread("helper", own=False, **gone)
    lead.on.look()
    two.look()
    two.meets(lead.on)
    two.here()
    said = str(desk.donts(two.config.state, "mcp:delta", tmp_path))
    assert "Don't release before the walk" in said


def test_whoever_led_until_now_hears_once_that_somebody_else_does(
    lead: Desk, writer: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    writer.say("Half done")
    lead.on.thread("next", own=False)
    lead.on.look()
    Desk(lead.on, "next", capsys).run("take-over", "mcp:alpha")
    said = lead.reads()
    assert "Thread mcp:next leads in your place now" in said
    assert "`harness desk take-over mcp:next`" in said
    assert lead.reads(begins=True) == ""


# ---- The rest that the reader found -------------------------------------------------------------------------------------


def test_an_address_is_read_as_it_was_meant_or_refused(
    lead: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    lead.on.thread("own", own=False)
    mine = Desk(lead.on, "own", capsys)
    assert 'threadId="mcp:alpha", mode' in mine.say("Hi", "--ready", "--to", " mcp:alpha\n")  # fmt: skip
    assert "ready · The work of own" in lead.run()
    for bad in (["--to", "mcp alpha"], ["--to", "mcp:alpha", "--at", "one\ntwo"]):
        assert "is no thread" in mine.run("say", "Hi", *bad, ok=False)


@pytest.mark.parametrize("what", ["close", "answer", "take", "shown", "step"])
def test_whatever_changes_on_a_desk_is_soon_known_elsewhere(
    lead: Desk, writer: Desk, what: str
) -> None:
    [id_] = set(ids(writer.say("Half done", "--stuck", "No disk")))
    notes = neighbours.store(lead.on.config.state).parent / "asked"
    for note in notes.iterdir():
        note.unlink()
    if what == "close":
        writer.run("close", id_)
    elif what == "answer":
        lead.run("answer", id_, "There is room")
    elif what == "take":
        lead.run("take", "ORDERS")
    elif what == "shown":
        lead.run()
    else:
        assert "Half done" in lead.reads()
    assert [*notes.iterdir()]
    for note in notes.iterdir():
        note.unlink()
    lead.reads(begins=True)
    assert not [*notes.iterdir()] or what in ("close", "answer")


def test_an_answer_is_told_however_much_was_read_since(
    lead: Desk, writer: Desk, later: Callable[[float], None]
) -> None:
    [id_] = set(ids(writer.say("--stuck", "No disk")))
    lead.run("answer", id_, "There is room")
    later(MIN)
    now = time.time()
    with desk.writing(lead.on.config.state) as db:
        rows = [(f"{n:016x}", now, 0.0, "", now, now) for n in range(2100)]
        db.executemany("INSERT INTO desk_marks VALUES(?, ?, ?, ?, ?, ?)", rows)
    marks = desk.everywhere(lead.on.config.state, now)["marks"]
    assert id_ in marks and len(marks) <= 2000


def test_the_count_goes_by_our_clock_and_by_its_days(
    lead: Desk,
    another: Callable[[str], Machine],
    capsys: pytest.CaptureFixture[str],
    later: Callable[[float], None],  # fmt: skip
) -> None:
    two = another("two")
    there = far(two, lead, capsys)
    slow(two, -300)
    later(-300)
    there.say("--stuck", "No disk")
    two.look()
    later(300)
    state = lead.on.config.state
    lead.on.look()
    lead.on.meets(two)
    later(MIN)
    lead.run()
    [row] = desk.counts(state, 14, time.time())
    assert 60 <= row["read_after_s"]["longest"] < 80, "the clock there is behind"
    later(3 * 86_400)
    lead.on.here()
    [row] = desk.counts(state, 2, time.time())
    assert row["could_not_wait"] == {}


def test_what_an_agent_closes_itself_is_no_answer_of_the_lead(
    lead: Desk,
    writer: Desk,
    another: Callable[[str], Machine],
    capsys: pytest.CaptureFixture[str],  # fmt: skip
) -> None:
    two = another("two")
    [id_] = set(ids(writer.say("--word", "Blue?", "--until-then", "Green")))
    two.thread("delta", own=False)
    gone: dict[str, Any] = {"handoff": {"state": "departed", "environmentId": two.id, "threadId": "mcp:delta"}}  # fmt: skip
    lead.on.thread("beta", own=False, **gone)
    lead.on.look()
    two.look()
    two.meets(lead.on)
    there = Desk(two, "delta", capsys)
    there.run("close", id_)
    assert there.reads() == ""


def test_a_line_from_a_commit_on_no_branch_names_the_commit(
    lead: Desk, writer: Desk
) -> None:
    lead.on.git("checkout", "-q", "--detach")
    tip = lead.on.git("rev-parse", "HEAD")[:12]
    writer.say("Done", "--ready")
    assert f"ready · ORDERS · {tip} ·" in lead.run()
    lead.on.git("checkout", "-q", "-b", 'odd"`name`')
    writer.say("Done again")
    assert "ORDERS · odd''name' " in lead.run()
