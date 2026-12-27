"""The desk of a lead. The threads, the machines and what they say are invented."""

import json
import re
import sqlite3
import time
import zlib
from collections.abc import Callable, Collection
from contextlib import closing
from pathlib import Path
from typing import Any, Final
from unittest.mock import patch

import pytest
from tests.test_neighbours import AHEAD, Machine, closes, stamp
from tests.test_neighbours import another as another
from tests.test_neighbours import ends as ends
from tests.test_neighbours import one as one
from tests.test_waiting import ME, MIN, Queue, step
from tests.test_waiting import queue as queue

import harness_cli
from harness_core import (
    desk,
    goes_on,
    move_t3,
    neighbours,
    neighbours_list,
    stays,
    stopped,
    waiting,
    who_hears,
)
from harness_core.desk import Ask, World
from harness_core.who_hears import Hears

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")
READY: Final = (
    "--ready",
    "--asked", "Open the list within one second.",
    "--seen", 'The list opened in 0.2 s at 10:30, as in "/checks/Open list.png".',
    "--not-done", "nothing",
    "--different", "nothing",
)  # fmt: skip


class Desk:
    """One thread at its shell."""

    def __init__(self, on: Machine, name: str, cap: pytest.CaptureFixture[str]) -> None:
        self.on, self.name, self.cap = on, name, cap

    def run(self, *args: str, ok: bool = True) -> str:
        self.on.here()
        self.on.patch.setenv("T3CODE_THREAD_ID", f"mcp:{self.name}")
        self.on.patch.chdir(self.on.root)
        self.cap.readouterr()
        code = harness_cli.main(["desk", *args])
        self.on.patch.setenv("T3CODE_THREAD_ID", ME)
        out = self.cap.readouterr().out
        assert code == (0 if ok else 3), out
        return out

    def say(self, *args: str) -> str:
        return self.run("say", *args)

    def hand_in(self, text: str, *args: str) -> str:
        return self.say(text, *READY, *args)

    def reads(self, begins: bool = False, room: int = 9000) -> str:
        """What this thread is told between two steps."""
        self.on.here()
        now = time.time()
        return desk.between(self.on.config.state, f"mcp:{self.name}", now, begins, room)


@pytest.fixture
def later(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    real, ahead = time.time, [0.0]

    def goes(seconds: float) -> None:
        ahead[0] += seconds
        monkeypatch.setattr(time, "time", lambda: real() + ahead[0])
        monkeypatch.setenv(AHEAD, str(ahead[0]))

    return goes


@pytest.fixture
def lead(one: Machine, queue: Queue, capsys: pytest.CaptureFixture[str]) -> Desk:
    return Desk(one, "alpha", capsys)


@pytest.fixture
def writer(one: Machine, queue: Queue, capsys: pytest.CaptureFixture[str]) -> Desk:
    """Its lead has started it with a first message, and nobody has enrolled anybody."""
    launched(one, "beta", "ORDERS · the list loads at once", "mcp:alpha")
    return Desk(one, "beta", capsys)


def launched(on: Machine, name: str, title: str, by: str, machine: str = "") -> None:
    if name != "beta":
        on.thread(name, own=False)
    who: dict[str, Any] = {"createdBy": "agent", "senderThreadId": by}
    if machine:
        who = {"createdBy": "agent", "linkedSender": {"environmentId": machine, "threadId": by}}  # fmt: skip
    on.sql(
        "INSERT INTO orchestration_v2_projection_messages VALUES(?, ?, 'user', ?, ?)",
        *(f"first-{name}", f"mcp:{name}", "2026-12-25T01:00:00.000Z", json.dumps(who)),
    )
    on.sql(
        "UPDATE orchestration_v2_projection_threads SET title = ? WHERE thread_id = ?",
        *(title, f"mcp:{name}"),
    )


def gets(on: Machine, to: str, by: str, text: str) -> None:
    """A thread gets a message with these words."""
    said = {"text": text, "createdBy": "agent", "senderThreadId": f"mcp:{by}"}
    on.sql(
        "INSERT INTO orchestration_v2_projection_messages VALUES(?, ?, 'user', ?, ?)",
        *(f"{to}{time.time_ns()}", f"mcp:{to}", stamp(time.time() + 1)),
        json.dumps(said),
    )


def ids(said: str) -> list[str]:
    return re.findall(r"desk (?:close|answer) ([0-9a-f]{6})", said)


def test_a_newer_state_takes_the_place_of_the_last_and_what_is_open_stays(
    lead: Desk, writer: Desk
) -> None:
    writer.say("The list is half done")
    said = writer.say(
        *("It loads in 0.2 s", "--word", "May the old list go?"),
        *("--until-then", "I leave it in", "--dont", "Don't release before the walk"),
    )
    word, dont = dict.fromkeys(ids(said))
    writer.hand_in("The walk is through", "--unchecked", "the full check")
    lines = lead.run().splitlines()
    assert lines[0] == "On your desk: 2 open, 1 lines"
    assert "ORDERS NEEDS YOUR WORD" in lines[1] and "· until then: I leave it in" in lines[1]  # fmt: skip
    assert "ORDERS SAYS DON'T" in lines[2] and "before the walk ->" in lines[2]
    tip = lead.on.git("rev-parse", "HEAD")[:12]
    assert lines[3] == (
        f"ready · ORDERS · main {tip} · 0 min ago · The walk is through"
        " · Asked: Open the list within one second."
        ' · Seen: The list opened in 0.2 s at 10:30, as in "/checks/Open list.png".'
        " · Not done: the full check · Different from the order: nothing"
    )
    assert "half done" not in str(lines) and "It loads in 0.2 s" not in str(lines)
    writer.run("close", dont)
    lead.run("answer", word, "Yes, it may go")
    assert lead.run().splitlines()[0] == "On your desk: 0 open, 1 lines"


def test_what_can_wait_comes_at_a_break_and_only_once(
    lead: Desk, writer: Desk, later: Callable[[float], None]
) -> None:
    assert lead.reads() == ""
    assert "There is nothing to send" in writer.say("Half done")
    said = lead.reads()
    assert "from agents and not from your user" in said and "Half done" in said
    writer.say("Nearly done")
    assert lead.reads() == "", "not at every step"
    later(5 * MIN)
    assert lead.reads() == ""
    later(6 * MIN)
    assert "Nearly done" in lead.reads()
    later(11 * MIN)
    assert lead.reads() == "", "read once"
    writer.hand_in("Done")
    assert "ready · ORDERS" in lead.reads(begins=True), "a turn begins with all of it"


def test_a_question_is_sent_and_shown_here_only_if_no_message_came(
    lead: Desk, writer: Desk, later: Callable[[float], None]
) -> None:
    said = writer.say("--stuck", "The server is gone")
    assert 'send it now as well: `t3_thread_send(threadId="mcp:alpha", mode="auto"' in said  # fmt: skip
    assert lead.reads() == ""
    later(2 * MIN)
    assert "ORDERS IS STUCK, 2 min ago: The server is gone" in lead.reads()
    assert lead.reads() == ""
    # The second time the message comes, and nothing repeats it.
    call = re.search(r"message=(\".*\")\)`", writer.say("--stuck", "The disk is full"))
    assert call
    gets(lead.on, "alpha", "beta", json.loads(call[1]))
    later(2 * MIN)
    assert lead.reads() == ""
    assert "The disk is full" in lead.run()
    assert "read" in writer.run() and "not read" not in writer.run()


def test_whoever_asked_hears_the_answer_once(
    lead: Desk, writer: Desk, later: Callable[[float], None]
) -> None:
    [id_] = set(ids(writer.say("--word", "Blue?", "--until-then", "I take green")))
    assert "ORDERS reads it at their next step" in lead.run("answer", id_, "Yes, blue")
    assert writer.reads() == 'Your lead has answered "Blue?": Yes, blue'
    assert writer.reads() == ""
    refused = lead.run("answer", id_, "No, red", ok=False)
    assert f"is open is called {id_}" in refused
    # Or the lead writes a message, as always. Whoever asked knows best if that settles it.
    [id_] = set(ids(writer.say("--word", "Large?", "--until-then", "I take small")))
    lead.on.wrote("beta", lead.on, "alpha", time.time() + 5)
    lead.on.look(time.time() + 6)
    assert f"`harness desk close {id_}`" in writer.reads()
    assert writer.reads() == "" and "Large?" in lead.run()
    writer.run("close", id_)
    assert "Large?" not in lead.run()


def test_a_lead_that_rests_is_woken_and_nobody_waits_in_vain(
    lead: Desk, writer: Desk, limits: Limits, later: Callable[[float], None]
) -> None:
    lead.on.runs("alpha", "completed")
    lead.on.look()
    said = writer.hand_in("Done")
    assert "There is nothing to send" in said and "t3_thread_send" not in said
    state = lead.on.config.state
    stopped.tells(state, time.time())
    assert not limits.sent("alpha")
    later(MIN)
    stopped.tells(state, time.time())
    [notice] = limits.sent("alpha")
    assert "ready · ORDERS" in notice and "Done" in notice
    stopped.tells(state, time.time())
    assert limits.sent("alpha") == [notice]

    writer.hand_in("Done, and tried")
    assert "Done, and tried" in lead.reads(begins=True)
    later(11 * MIN)
    limits.looks()
    assert limits.sent("alpha") == [notice]
    assert writer.reads() == ""


def test_it_reaches_a_lead_on_another_machine_and_the_answer_comes_back(
    lead: Desk,
    another: Callable[[str], Machine],
    capsys: pytest.CaptureFixture[str],
    later: Callable[[float], None],
) -> None:
    two = another("two")
    launched(two, "gamma", "STOCK: counts", "mcp:alpha", lead.on.id)
    far = Desk(two, "gamma", capsys)
    said = far.hand_in("Counts fit", "--word", "Round?", "--until-then", "I don't")
    assert f'environmentId="{lead.on.id}", threadId="mcp:alpha", mode="auto"' in said
    [id_] = set(ids(said))
    lead.on.look()
    two.look()
    lead.on.meets(two)
    later(2 * MIN)
    said = lead.reads()
    assert "STOCK NEEDS YOUR WORD" in said and "ready · STOCK" in said
    # What a lead needs now. What was asked for and seen stands on the desk itself.
    assert "Seen:" not in said and '"/checks/Open list.png"' in lead.run()
    lead.run("answer", id_, "Up")
    later(90)
    lead.on.look()
    lead.on.meets(two)
    assert far.reads() == 'Your lead has answered "Round?": Up'
    # The message is there before the machines have met. Its words are the agent's own, and somebody quotes them later.
    [quick] = set(ids(far.run("say", "--dont", "Don't count", "--unit", "SHELF")))
    asks = {"createdBy": "agent", "linkedSender": {"environmentId": two.id, "threadId": "mcp:gamma", "title": "SHELF: x"}, "text": f"SHELF: don't. (harness desk answer {quick})"}  # fmt: skip
    lead.on.sql("INSERT INTO orchestration_v2_projection_messages VALUES('q', 'mcp:alpha', 'user', ?, ?)", stamp(time.time()), json.dumps(asks))  # fmt: skip
    gets(lead.on, "alpha", "beta", f"harness desk answer {quick} didn't work")
    assert "SHELF" in lead.run("answer", quick, "Go") and "didn't" not in lead.run()
    lead.run("answer", quick, "Go twice", ok=False)
    lead.on.look()
    lead.on.meets(two)
    assert quick not in lead.run() and far.reads() == 'Your lead has answered "Don\'t count": Go'  # fmt: skip


@pytest.mark.parametrize("closed", [""])
def test_a_lead_that_has_moved_finds_its_desk_there(
    lead: Desk,
    writer: Desk,
    another: Callable[[str], Machine],
    capsys: pytest.CaptureFixture[str],
    closed: str,
) -> None:
    two = another("two")
    two.thread("delta", own=False)
    writer.hand_in("Done", "--dont", "Not before noon")
    gone: dict[str, Any] = {"handoff": {"state": "departed", "environmentId": two.id, "threadId": "mcp:delta"}}  # fmt: skip
    lead.on.thread("alpha", own=False, **gone)
    if closed:
        closes(lead.on, "alpha", closed)
    lead.on.look()
    two.look()
    two.meets(lead.on)
    there = Desk(two, "delta", capsys)
    said = there.run()
    assert "ready · ORDERS" in said and "Not before noon" in said
    lead.on.here()
    assert f'environmentId="{two.id}", threadId="mcp:delta"' in writer.say("--stuck", "Again")  # fmt: skip


def test_an_agent_that_has_moved_keeps_its_lead_and_what_it_has_said(
    lead: Desk,
    writer: Desk,
    another: Callable[[str], Machine],
    capsys: pytest.CaptureFixture[str],
    later: Callable[[float], None],
) -> None:
    """T3 gives it a new ID there and says of every message that came along that the user wrote it."""
    two = another("two")
    [id_] = set(ids(writer.say("Half done", "--word", "Blue?", "--until-then", "Green")))  # fmt: skip
    title = "ORDERS · the list loads at once"
    two.thread("delta", own=False)
    two.sql(
        "UPDATE orchestration_v2_projection_threads SET title = ? WHERE thread_id = 'mcp:delta'",
        title,
    )
    two.sql(
        "INSERT INTO orchestration_v2_projection_messages VALUES('mcp:delta:1', 'mcp:delta', 'user', ?, ?)",
        *(
            "2026-12-25T01:00:00.000Z",
            json.dumps({"createdBy": "user", "creationSource": "server"}),
        ),  # fmt: skip
    )
    gone: dict[str, Any] = {"handoff": {"state": "departed", "environmentId": two.id, "threadId": "mcp:delta"}}  # fmt: skip
    lead.on.thread("beta", own=False, **gone)
    lead.on.look()
    two.look()
    two.meets(lead.on)
    there = Desk(two, "delta", capsys)
    assert "Blue?" in there.run() and "Half done" in there.run()
    later(90)
    there.hand_in("All done")
    two.look()
    lead.on.meets(two)
    said = lead.run()
    assert "All done" in said and "Half done" not in said and "Blue?" in said
    later(90)
    there.run("close", id_)
    two.look()
    lead.on.meets(two)
    assert "Blue?" not in lead.run()


def test_a_line_that_is_dealt_with_comes_back_with_the_next_state(
    lead: Desk, writer: Desk
) -> None:
    writer.hand_in("Done")
    writer.say("Pictures too", "--unit", "PICTURES")
    assert lead.run("take", "ORDERS") == "Dealt with: ORDERS.\n"
    said = lead.run()
    assert "PICTURES" in said and "ORDERS" not in said
    assert "dealt with" in writer.run()
    writer.hand_in("One more repair")
    assert "One more repair" in lead.run()
    assert "No line on your desk is called NOBODY" in lead.run("take", "NOBODY", ok=False)  # fmt: skip


@pytest.mark.parametrize(
    ("args", "said"),
    [
        (["--word", "Blue?"], "Say what you do until you have the answer"),
        ([], "Say what holds now"),
        ([*READY], "Say in one sentence"),
        (["x" * 301], "to 300 letters"),
        (["The password is hunter2-Zebra99!"], "looks like a password"),
    ],
)
def test_what_is_refused_says_what_to_do(
    writer: Desk, args: list[str], said: str
) -> None:
    assert said in writer.run("say", *args, ok=False)
    assert "nothing of yours is open" in writer.run()


def test_ordinary_words_about_passwords_are_no_secret(lead: Desk, writer: Desk) -> None:
    for said in ("Secrets are masked", "A wrong password is refused", "key: value stays"):  # fmt: skip
        writer.say(said)
        assert said in lead.run()


def test_an_old_line_goes_and_an_old_question_stays(
    lead: Desk, writer: Desk, later: Callable[[float], None]
) -> None:
    writer.say("Half done", "--stuck", "No disk")
    later(desk.KEPT_S + 60)
    assert "No disk" in (said := lead.run()) and "Half done" not in said
    writer.say("On it again", "--unit", "OTHER")
    lead.on.here()
    with desk.writing(lead.on.config.state) as db:
        units = [row[0] for row in db.execute("SELECT unit FROM desk_lines")]
    assert units == ["OTHER"]


def test_an_answered_question_never_comes_back(
    lead: Desk, writer: Desk, later: Callable[[float], None]
) -> None:
    def asks(what: str) -> str:
        return ids(writer.say("--stuck", what))[0]

    lead.run("answer", asks("No disk"), "There is room now")
    later((desk.PAST_S // 86_400 - 1) * 86_400)
    lead.run("answer", asks("No network"), "It is back")
    assert lead.run().startswith("Nothing lies on your desk")
    # The answer is kept longer than the question, whichever of the two is written again.
    for days in (2, 91, 120):
        later(days * 86_400)
        lead.run("answer", asks(f"Day {days}"), "Go on")
        assert lead.run().startswith("Nothing lies on your desk"), days
    lead.on.here()
    with desk.writing(lead.on.config.state) as db:
        assert db.execute("SELECT count(*) FROM desk_asks").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM desk_marks").fetchone()[0] == 1


def test_a_thread_that_a_person_began_names_its_lead_once(
    lead: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    lead.on.thread("own", own=False)
    mine = Desk(lead.on, "own", capsys)
    assert "name your lead once: --to THREAD" in mine.run("say", "Hello", ok=False)
    mine.say("Hello", "--to", "mcp:alpha")
    mine.say("Hello again")
    assert "Hello again" in lead.run()


def test_the_messages_come_first_and_one_that_fails_takes_nothing_from_the_others(
    one: Machine,
    queue: Queue,
    lead: Desk,
    writer: Desk,
    monkeypatch: pytest.MonkeyPatch,  # fmt: skip
) -> None:
    rooms: list[int] = []

    def fails(*_: object) -> str:
        raise ValueError

    def words(_s: Path, _t: str, _n: float, _b: bool, room: int) -> str:
        rooms.append(room)
        return "open words"

    monkeypatch.setattr(waiting, "BESIDE", (fails, *waiting.BESIDE, words))
    writer.say("Half done")
    queue.put("Look at this")
    said = step(one)
    assert said.index("Look at this") < said.index("Half done") < said.index("open words")  # fmt: skip
    assert rooms == [9000 - len(said) + len("open words")]


def test_what_does_not_fit_counts_as_unread(lead: Desk, writer: Desk) -> None:
    for name in ("A", "B", "C"):
        writer.say("x" * 290, "--unit", name)
    first = lead.reads(begins=True, room=650)
    assert first.count("report · ") == 2 and "1 more line: `harness desk`" in first
    assert len(first) <= 650
    assert lead.reads(begins=True).count("report · ") == 1
    assert lead.reads(begins=True) == ""


def test_a_dont_is_named_and_what_cannot_be_read_is_said(
    lead: Desk, writer: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = lead.on.config.state
    lead.on.here()
    assert desk.donts(state, ME) == []
    writer.say("--stuck", "No disk", "--dont", "Don't release before the walk")
    lead.on.here()
    [said] = desk.donts(state, ME)
    assert said.startswith("ORDERS says since 0 min: Don't release before the walk (`harness desk`, ")  # fmt: skip
    assert desk.donts(state, "mcp:beta") == [said], "its lead is above it"
    lead.on.thread("other", own=False)
    assert desk.donts(state, "mcp:other") == [] == desk.donts(state, "")
    lead.on.look()
    (at := neighbours.store(state)).write_bytes(b"no database" * 99)
    [said, more] = desk.donts(state, ME)
    assert "before the walk" in said and "other machines" in more
    assert more in lead.run()
    at.unlink()
    desk.store(state).write_bytes(b"no database" * 99)
    [said] = desk.donts(state, ME)
    assert "can't be read" in said and "`harness desk`" in said


def test_the_count_says_what_came_before_the_desk_and_since(
    lead: Desk, writer: Desk, later: Callable[[float], None]
) -> None:
    lead.on.here()
    state, now = lead.on.config.state, time.time()
    assert desk.counts(state, 14, now) == []
    # Three of one unit within 20 minutes, and one of another one.
    for n, name in ((50, "beta"), (40, "beta"), (30, "beta"), (20, "gamma")):
        lead.on.wrote("alpha", lead.on, name, now - n * MIN)
    lead.on.sql(
        "UPDATE orchestration_v2_projection_messages SET payload_json = json_set(payload_json, '$.createdBy', 'agent')"
    )
    writer.say("Half done")
    lead.run()
    writer.say("--stuck", "No disk")
    later(3 * MIN)
    lead.run()
    later(60 * MIN)
    lead.on.here()
    [row] = desk.counts(state, 14, time.time())
    assert row["thread"] == ME and row["before"]["messages"] == 4
    assert row["before"]["out_of_date"] == 50
    assert row["after"]["messages"] == 0
    assert (row["lines"], row["open"]) == (1, 1)
    assert row["could_not_wait"] == {"stuck": 1}
    assert 180 <= row["read_after_s"]["longest"] < 200
    lead.cap.readouterr()
    assert harness_cli.main(["stats", "--all"]) == 0
    said = lead.cap.readouterr().out
    assert "Desk of The work of alpha, since 1 h" in said
    assert "50% out of date within 45 min" in said and "1 stuck. Read after 18" in said


def test_the_calls_can_be_pasted_and_hold_quotes(lead: Desk, writer: Desk) -> None:
    said = writer.say("--word", 'Is "blue" `right`?', "--until-then", "I wait")
    call = re.search(r"message=(\".*\")\)`", said)
    assert call and "Is 'blue' 'right'?" in json.loads(call[1])


@pytest.mark.parametrize("bad", [b"no part"], ids=str)  # fmt: skip
def test_a_damaged_part_takes_nothing_from_the_other_machines(
    lead: Desk,
    another: Callable[[str], Machine],
    capsys: pytest.CaptureFixture[str],
    bad: Any,  # fmt: skip
) -> None:
    two = another("two")
    launched(two, "gamma", "STOCK: counts", "mcp:alpha", lead.on.id)
    Desk(two, "gamma", capsys).hand_in("Counts fit")
    said = bad if isinstance(bad, bytes) else zlib.compress(json.dumps(bad).encode())

    def damaged(name: str) -> None:
        with neighbours.writing(lead.on.config.state) as db:
            db.execute("INSERT INTO parts VALUES(?, 'threads', 1, 1, ?)", (name, said))

    # One stands before the good one, and one behind it.
    damaged("a")
    lead.on.look()
    two.look()
    lead.on.meets(two)
    damaged("zz")
    assert "Counts fit" in step(lead.on)
    assert "ready · STOCK" in (told := lead.run())
    assert "can't be read here right now" in told, "and it is said"


def test_an_older_or_broken_part_of_another_machine_stops_nothing(
    lead: Desk, writer: Desk, another: Callable[[str], Machine]
) -> None:
    good: dict[str, Any] = {"lines": [], "asks": [], "marks": {}}
    line: dict[str, Any] = {"thread": "mcp:x", "lead": "m\tmcp:alpha", "unit": "U", "ready": 1}  # fmt: skip
    line |= {"text": "t", "unchecked": "", "branch": "--upload-pack=x", "tip": "", "file": "", "at": 1.0}  # fmt: skip
    door = neighbours_list._desk  # pyright: ignore[reportPrivateUsage]
    assert door(None) == door({}) == door([1]) == {}
    assert door({**good, "lines": [{"unit": 1}, line]})["lines"] == [{**line, "branch": ""}]  # fmt: skip
    ask: dict[str, Any] = {"id": "a", "thread": "t", "lead": "l", "kind": "other", "unit": "", "text": "", "meanwhile": "", "at": 1, "over": 0}  # fmt: skip
    assert door({**good, "asks": [ask]})["asks"] == []


# ---- When somebody looks again for a thread that has stopped ----------------------------------------------------------

NOW: Final = 1_000_000.0
HOUR: Final = 3600
LEAD: Final = ("here", "mcp:alpha")
ASK: Final = Ask(
    *("0a0a0a", ("here", "mcp:beta"), "ORDERS", LEAD, desk.WORD),
    *("Blue?", "Green", NOW - 60, 0, NOW - 60),
)
OWNER: Final = Hears(None, who_hears.OWNER, "", [], HOUR)


def next_look(
    monkeypatch: pytest.MonkeyPatch,
    told: dict[tuple[str, str], float],
    *open_: tuple[Ask, Hears],
) -> float:
    """Seconds from now, with these open and that told before. 0 if nobody looks again."""

    def asked(*_: object) -> list[float]:
        return []

    def before(*_: object) -> dict[tuple[str, str], float]:
        return told

    def unheard(_: World) -> Collection[tuple[Ask, Hears]]:
        return open_

    monkeypatch.setattr(stopped, "_asked_for", asked)
    monkeypatch.setattr(stopped, "_told", before)
    monkeypatch.setattr(stopped, "_unheard", unheard)
    at = stopped._next(None, World("here", NOW), NOW)  # pyright: ignore[reportPrivateUsage, reportArgumentType]
    return at and at - NOW


def test_the_owner_is_told_no_sooner_than_it_is_due(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert next_look(monkeypatch, {}) == 0, "nobody waits for anything"
    assert next_look(monkeypatch, {}, (ASK, OWNER)) == HOUR - 60


def test_nobody_looks_again_for_what_the_owner_knows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    told = {(stopped.OWNER, f"owner:{ASK.id}"): NOW - 5}
    assert next_look(monkeypatch, told, (ASK, OWNER)) == 0


@pytest.mark.parametrize(
    ("what", "left"),
    [
        ("deaf", HOUR),
        ("tried:woke", who_hears.AGAIN_S),
        ("tried:owner", who_hears.AGAIN_S),
    ],  # fmt: skip
)
def test_what_went_wrong_is_tried_again(
    monkeypatch: pytest.MonkeyPatch, what: str, left: int
) -> None:
    who = stopped.OWNER if what == "tried:owner" else "mcp:alpha"
    assert next_look(monkeypatch, {(who, what): NOW - 10}) == left - 10


@pytest.mark.parametrize("night", ["begins", "ends"])
def test_a_phone_that_waits_for_more_waits_as_long_as_it_is_night(
    monkeypatch: pytest.MonkeyPatch, night: str
) -> None:
    def together(now: float) -> int:
        return 900 if (now >= NOW) == (night == "begins") else 300

    monkeypatch.setattr(stopped, "_together", together)
    assert next_look(monkeypatch, {("", "ring"): NOW - 60}) == 840


def test_what_was_asked_for_is_over_with_the_look_at_that_time(lead: Desk) -> None:
    state, now = lead.on.config.state, time.time()
    stopped.look_again(state, "a", now - 1)
    stopped.look_again(state, "b", now + HOUR)
    for left in ([now - 1, now + HOUR], [now + HOUR]):
        assert sorted(stopped._asked_for(state, now)) == left  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize(("else_", "left"), [(0, 300), (HOUR, 300), (60, 60)])
def test_whoever_could_not_wake_somebody_tries_it_soon(
    lead: Desk, monkeypatch: pytest.MonkeyPatch, else_: int, left: int
) -> None:
    state, now = lead.on.config.state, time.time()
    lead.on.look()

    def cannot(*_: object) -> str:
        return "T3 can't be read."

    def next_(*_: object) -> float:
        return else_ and now + else_

    monkeypatch.setattr(stopped, "_tells", cannot)
    monkeypatch.setattr(stopped, "_next", next_)
    stopped.tells(state, now)
    assert stopped.alarm(state).stat().st_mtime == pytest.approx(now + left, abs=1)


def test_nobody_is_told_with_the_old_code(
    lead: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    lead.on.look()
    stopped.look_again(lead.on.config.state, "a", time.time() + HOUR)
    stopped.alarm(lead.on.config.state).unlink()
    monkeypatch.setattr(stays, "touched", lambda: True)
    stopped.tells(lead.on.config.state, time.time())
    assert not stopped.alarm(lead.on.config.state).exists()
    monkeypatch.setattr(stays, "touched", lambda: False)
    stopped.tells(lead.on.config.state, time.time())
    assert stopped.alarm(lead.on.config.state).exists()


@pytest.mark.parametrize(
    ("how", "sees"),
    [
        (who_hears.WAKE, True),
        (who_hears.UNKNOWN, True),
        (who_hears.STEP, False),
        (who_hears.LATER, False),
    ],
)
def test_a_person_sees_only_what_nobody_brings_to_a_lead(
    monkeypatch: pytest.MonkeyPatch, how: str, sees: bool
) -> None:
    """A lead who works reads it at their next step, though it is an hour old."""

    def news(*_: object) -> Hears:
        return Hears(LEAD, how, "", [])

    monkeypatch.setattr(who_hears, "news", news)
    world, old = World("here", NOW), ASK._replace(when=NOW - HOUR)
    assert who_hears.nobody_yet(world, old) == sees
    assert not who_hears.nobody_yet(world, ASK), "not before an hour is over"


def test_a_thread_that_has_gone_leaves_nothing_behind(lead: Desk) -> None:
    """Else it would still count when it last did something."""
    lead.on.look()
    world = desk.world(lead.on.config.state, lead.on.id)
    gone = lead.on.id, "mcp:gone"
    world.last[gone], world.states[gone] = 5.0, "running"
    world.last["other", "mcp:gone"] = 5.0
    assert who_hears.fresh(world)
    assert gone not in world.last and gone not in world.states
    assert ("other", "mcp:gone") in world.last


def test_the_shared_picture_is_new_once_somebody_has_been_told(tmp_path: Path) -> None:
    """Several parts and agents want the same picture within a few seconds. But what was said to one of them is in the store,
    and with an old picture it would be said again."""
    made: list[int] = []
    store = tmp_path / "desk.sqlite3"

    def ask() -> int:
        return desk.kept("test", tmp_path, lambda: made.append(1) or len(made), store)

    assert [ask(), ask()] == [1, 1]
    with closing(sqlite3.connect(store)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE told(x)")
        db.commit()
        assert [ask(), ask()] == [2, 2]
        db.execute("INSERT INTO told VALUES(1)")
        db.commit()
        assert [ask(), ask()] == [3, 3]
    with patch.object(desk, "_KEPT_S", 0):
        assert ask() != ask()


# ---- A thread whose account is empty ------------------------------------------------------------------------------------

ITEMS: Final = "orchestration_v2_projection_turn_items"
LIMITS: Final = f"""
CREATE TABLE {ITEMS}(turn_item_id TEXT PRIMARY KEY, run_id TEXT, thread_id TEXT, ordinal INTEGER, type TEXT, status TEXT,
 payload_json TEXT);
CREATE TABLE orchestration_v2_projection_provider_threads(provider_thread_id TEXT PRIMARY KEY, thread_id TEXT, payload_json TEXT);
CREATE INDEX orchestration_v2_projection_provider_threads_thread_idx ON orchestration_v2_projection_provider_threads(thread_id);
CREATE INDEX {ITEMS}_run_ordinal_idx ON {ITEMS}(run_id, ordinal);
CREATE INDEX {ITEMS}_thread_type_idx ON {ITEMS}(thread_id, type, status);
CREATE INDEX {ITEMS}_thread_ordinal_idx ON {ITEMS}(thread_id, ordinal, turn_item_id);
CREATE INDEX {ITEMS}_conversation_idx ON {ITEMS}(thread_id, ordinal, type, run_id)
  WHERE type NOT IN ('command_execution', 'reasoning', 'file_change', 'file_search', 'web_search', 'dynamic_tool');
CREATE INDEX {ITEMS}_usage_limit_idx ON {ITEMS}(thread_id) WHERE type = 'error' AND status = 'failed'
 AND CASE WHEN json_valid(payload_json) THEN json_extract(payload_json, '$.failure.class') = 'usage_limit' ELSE 0 END;
"""


class Limits:
    """A T3 whose accounts run empty, and what the harness has told it."""

    def __init__(self, on: Machine, patch_: pytest.MonkeyPatch) -> None:
        self.on, self.told, self.free, self.n = on, list[tuple[str, ...]](), {"codex"}, 0  # fmt: skip
        # What T3 does instead of taking the next command, once.
        self.instead: Callable[[], None] | None = None
        with closing(sqlite3.connect(on.db)) as db:
            db.executescript(LIMITS)

        def nothing(*_: object) -> None:
            """Nobody else looks here."""

        patch_.setattr(goes_on, "room", lambda: self)
        patch_.setattr(move_t3, "t3", self.t3)
        patch_.setattr(move_t3, "order", self.order)
        # What T3 still knows in the background, and the messages that wait in its queue.
        self.behind, self.held = False, list[str]()
        patch_.setattr(desk, "spread", nothing)
        patch_.setattr(stopped, "wakes_at", nothing)

    def has(self, way: goes_on.Way) -> bool:
        return way.instance in self.free

    def others(self, stop: goes_on.Stop) -> list[goes_on.Way]:
        names = ("codex", "claudeAgent", "antigravity")
        return [goes_on.Way(x, f"model-{x}", ("effort=xhigh",)) for x in names if x != stop.now.instance]  # fmt: skip

    def begins(self, name: str, run: str) -> None:
        """A command in the background, begun in this turn."""
        self.behind = True
        self.on.sql(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES('claude', ?, ?)",
            *(
                f"mcp:{name}",
                json.dumps(
                    {"pendingBackgroundTasks": [{"taskId": "b1", "runId": run}]}
                ),
            ),
        )

    def ends(self) -> None:
        self.behind = False
        self.on.sql("DELETE FROM orchestration_v2_projection_provider_threads")

    def says(self, name: str, kind: str, about: dict[str, Any], run: str = "") -> None:
        self.n += 1
        self.on.sql(
            f"INSERT INTO {ITEMS} VALUES(?, ?, ?, ?, ?, 'failed', ?)",
            *(f"item{self.n}", run, f"mcp:{name}", self.n, kind, json.dumps(about)),
        )

    def turn(self, name: str, state: str, by: str, ago: float = 0, text: str = "", **more: Any) -> str:  # fmt: skip
        """A turn that ended so long ago, or that has just begun, and the message that began it."""
        self.n += 1
        id_, at = f"run:{name}:{self.n}", stamp(time.time() - ago)
        said = {"providerInstanceId": by, "startedAt": at, "userMessageId": f"m:{id_}", **more}  # fmt: skip
        if text:
            self.on.sql(
                "INSERT INTO orchestration_v2_projection_messages VALUES(?, ?, 'user', ?, ?)",
                *(f"m:{id_}", f"mcp:{name}", at, json.dumps({"text": text})),
            )
        self.on.sql(
            "INSERT INTO orchestration_v2_projection_runs VALUES(?, ?, ?, ?, ?, ?, ?)",
            *(id_, f"mcp:{name}", 100 + self.n, state, at),
            *(None if state == "running" else at, json.dumps(said)),
        )
        return id_

    def about(self, name: str, **more: Any) -> None:
        for key, value in more.items():
            self.on.sql(
                "UPDATE orchestration_v2_projection_threads SET payload_json = json_set(payload_json, ?, json(?)) WHERE thread_id = ?",
                *(f"$.{key}", json.dumps(value), f"mcp:{name}"),
            )

    def empty(self, name: str, by: str = "claudeAgent", ago: float = 180, left: float = 9 * 3600, text: str = "", works: bool = True) -> str:  # fmt: skip
        """Its account has no room left, and has some again after `left` seconds."""
        options = [{"id": "effort", "value": "xhigh"}]
        self.about(name, providerInstanceId=by, modelSelection={"instanceId": by, "model": f"model-{by}", "options": options})  # fmt: skip
        run = self.turn(name, "failed", by, ago, text)
        if works:
            self.says(name, "reasoning", {}, run)
        failure = {"class": "usage_limit", "message": "Full", "resetAt": stamp(time.time() + left)}  # fmt: skip
        self.says(name, "error", {"failure": failure}, run)
        return run

    def order(self, thread: str, what: str) -> None:
        self.told.append((what, thread))
        if what == "queue.resume":
            self.on.sql("UPDATE orchestration_v2_projection_runs SET payload_json = json_set(payload_json, '$.queueHeld', json('false')) WHERE status = 'queued'")  # fmt: skip
            return
        # As T3 does it: the note is gone, what waits is held back, and T3 itself won't let the thread go on any more.
        self.ends()
        name = thread.removeprefix("mcp:")
        self.on.sql("UPDATE orchestration_v2_projection_runs SET payload_json = json_set(payload_json, '$.queueHeld', json('true')) WHERE status = 'queued'")  # fmt: skip
        with closing(sqlite3.connect(self.on.db)) as db:
            ask = "SELECT run_id FROM orchestration_v2_projection_runs WHERE thread_id = ? AND status = 'failed' ORDER BY ordinal DESC"
            run = db.execute(ask, (thread,)).fetchone()[0]
        self.about(name, limitRecovery={"runId": run, "autoResume": False, "snooze": False})  # fmt: skip

    def t3(self, *args: str, text: str = "", seconds: float = 0) -> str:
        if self.instead:
            does, self.instead = self.instead, None
            does()
        name = args[2].removeprefix("mcp:")
        if self.behind and args[1] == "configure":
            self.told.append(("refused",))
            raise move_t3.Busy("something runs")
        self.told.append((*args[1:], text))
        if args[1] == "configure":
            self.about(name, providerInstanceId=args[4], modelSelection={"instanceId": args[4], "model": args[6], "options": {}})  # fmt: skip
        elif not re.match(
            r"From the harness, not from your user\. (?!You stopped at )", text
        ):
            by = [x[3] for x in self.told if x[:2] == ("configure", args[2])]
            self.turn(name, "running", by[-1] if by else "claudeAgent", text=text)
        return ""

    def looks(self) -> None:
        """What a look does here, and the next one, which says what came of it."""
        for _ in range(2):
            self.on.look()
            stopped.tells(self.on.config.state, time.time())

    def sent(self, to: str = "beta") -> list[str]:
        return [x[-1] for x in self.told if x[:2] == ("send", f"mcp:{to}")]


@pytest.fixture
def limits(one: Machine, writer: Desk, monkeypatch: pytest.MonkeyPatch) -> Limits:
    return Limits(one, monkeypatch)


def test_a_thread_whose_account_is_empty_goes_on_once_and_whoever_waits_reads_it_once(
    one: Machine, lead: Desk, limits: Limits, capsys: pytest.CaptureFixture[str]
) -> None:
    """Its lead works. Whoever gave it its last work rests, and isn't woken for that."""
    one.thread("gamma", state="completed", own=False)
    gets(one, "beta", "gamma", "Also the other list")
    limits.empty("beta", ago=60)
    limits.looks()
    # Somebody else may come first.
    assert not limits.told and "STUCK" not in lead.reads()
    one.sql("UPDATE orchestration_v2_projection_runs SET completed_at = ? WHERE ordinal > 100", stamp(time.time() - 180))  # fmt: skip
    limits.looks()
    limits.looks()
    assert [x[0] for x in limits.told] == ["configure", "send"]
    assert limits.told[0][2:] == ("--provider", "codex", "--model", "model-codex", "--option", "effort=xhigh", "")  # fmt: skip
    assert "Your task and every earlier instruction still stand." in limits.sent()[0]
    for who in (lead, Desk(one, "gamma", capsys)):
        said = who.reads()
        assert "ORDERS stopped at " in said and "has gone on with Codex since " in said
        assert "gone on" not in who.reads()


def test_a_secret_never_goes_to_another_provider_and_its_lead_reads_why(
    lead: Desk, limits: Limits, later: Callable[[float], None]
) -> None:
    value = "ghp_" + "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3zA5"
    said_ = {"text": f"Take this token: {value}", "startedAt": "2026-12-26T06:35:00Z"}
    limits.says("beta", "user_message", said_)
    limits.empty("beta", ago=400)
    limits.looks()
    assert not limits.told
    said = lead.reads()
    where = f"in the message that came in at {time.strftime('%d %b %H:%M %Z', time.localtime(1798266900))}"  # fmt: skip
    assert f"something like a secret (generic secret, {where}). It goes on by itself in 9 h" in said  # fmt: skip
    assert value not in said
    # With its own provider the conversation goes to nobody else.
    limits.free = {"claudeAgent"}
    later(300)
    limits.looks()
    assert [x[0] for x in limits.told] == ["send"]


def test_what_came_in_meanwhile_is_neither_lost_nor_passed_over(
    one: Machine, limits: Limits
) -> None:
    """T3 lets it change its provider only after a Stop, and holds back what waits for it then."""
    limits.turn("beta", "completed", "claudeAgent", ago=9000)
    limits.empty("beta", ago=7200, text="Build the list")
    for ago in (3000, 2000, 1000):
        limits.empty("beta", ago=ago, text="May I take this file?", works=False)
    one.sql(
        "INSERT INTO orchestration_v2_projection_runs VALUES('waits', 'mcp:beta', 900, 'queued', ?, NULL, '{}')",
        stamp(time.time() - 5000),
    )
    limits.behind = True
    limits.looks()
    assert [x[0] for x in limits.told] == ["refused", "thread.stop", "configure", "send", "queue.resume"]  # fmt: skip
    said = limits.sent()[0]
    assert "3 messages have come in since " in said and "answer what asks something" in said  # fmt: skip
    assert "What you still had running in the background was ended" in said
    assert "this file" not in said
    limits.looks()
    assert len(limits.told) == 5


def test_what_a_person_has_begun_or_stopped_is_left_alone(
    one: Machine, limits: Limits
) -> None:
    limits.free |= {"claudeAgent"}
    one.thread("delta", own=False)
    one.sql(
        "INSERT INTO orchestration_v2_projection_messages VALUES('first-delta', 'mcp:delta', 'user', '2026-12-25T01:00:00.000Z', ?)",
        json.dumps({"createdBy": "user"}),
    )
    limits.empty("delta")
    limits.empty("beta")
    limits.about("beta", snoozedUntil=stamp(time.time() + 3600))
    limits.looks()
    assert not limits.told


def test_who_leads_a_project_is_said_once_and_a_line_about_it_goes_there_from_every_machine(
    lead: Desk,
    another: Callable[[str], Machine],
    capsys: pytest.CaptureFixture[str],
    later: Callable[[float], None],
) -> None:
    two = another("two")
    two.thread("gamma", own=False)
    far = Desk(two, "gamma", capsys)
    two.look()
    state, root = two.config.state, two.root
    # Nobody has said it, so it waits and is lost to nobody.
    assert who_hears.matter(state, "faults", "FAULTS", "Two are open", folder=root)
    assert "Nobody has said who leads" in far.run() and "Two are open" not in far.run()
    assert "You lead all of Project now" in lead.run("take-over", "project")
    assert "You lead that already" in lead.run("take-over", "project", ok=False)
    two.look()
    lead.on.look()
    lead.on.meets(two)
    said = lead.run()
    assert "FAULTS IS STUCK" in said and "You lead all of Project." in said
    assert '"The work of alpha" leads all of Project.' in far.run()
    # The same text stays one line, and another one leads now: all of it goes along, without a new word about the project.
    two.here()
    assert who_hears.matter(state, "faults", "FAULTS", "Two are open", folder=root)
    later(90)
    far.run("take-over", "mcp:alpha", "--at", lead.on.id)
    assert far.run().count("Two are open") == 1
    two.look()
    lead.on.meets(two)
    assert "Two are open" not in lead.run()
