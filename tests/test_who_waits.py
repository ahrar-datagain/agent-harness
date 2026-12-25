"""Whoever waits for a person gets no message from anybody: not one that the harness sends, and not one that it tells an agent
to send. T3 would refuse it, or begin a turn that passes over the question or keeps the thread where it is.

The threads, the machines and T3 are invented."""

import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from tests.test_desk import Desk, ids, launched
from tests.test_desk import later as later
from tests.test_neighbours import Machine, adds_much
from tests.test_neighbours import another as another
from tests.test_neighbours import ends as ends
from tests.test_neighbours import one as one
from tests.test_readings import HIGH, NEON, Writer, is_stuck
from tests.test_readings import lead as lead
from tests.test_readings import named as named
from tests.test_readings import writer as writer
from tests.test_waiting import MIN
from tests.test_waiting import queue as queue
from tests.test_who_hears_t3 import asked, leaves, seen

import harness_cli
from harness_core import desk, neighbours, threads

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")

SEND = "t3_thread_send("
NOTHING = "waits for a person right now, and reads it once they go on. So send nothing."


def waits(on: Machine, name: str, how: str, state: str = "completed") -> None:
    """T3 itself says that it rests, or that it runs."""
    on.runs(name, "running" if how == "live" else state, ago=300)
    if how == "card":
        leaves(on, name, "card")
    else:
        asked(on, name, how, 60)


HOW = pytest.mark.parametrize("how", ["card", "message", "live"])


@HOW
@pytest.mark.parametrize(
    "more",
    [
        [],
        ["--ready"],
        ["--word", "Blue?", "--until-then", "Green"],
        ["--stuck", "The store is full"],
        ["--dont", "Don't release before the walk"],
        ["--ready", "--word", "Blue?", "--until-then", "Green"],
    ],
)
def test_nobody_is_told_to_send_a_line_to_a_lead_that_waits(
    how: str, more: list[str], lead: Desk, writer: Writer
) -> None:
    lead.on.look()
    # The last look says that they work.
    waits(lead.on, "alpha", how)
    said = writer.say("Half done", *more)
    assert SEND not in said and f"your lead {NOTHING}" in said.replace("Your", "your")
    cannot = {"--word", "--stuck", "--dont"} & {*more}
    assert ("This cannot wait" in said) == bool(cannot)
    assert ("Say it to your user here as well." in said) == bool(cannot)


@HOW
def test_whoever_leads_is_not_told_to_write_to_a_writer_that_waits(
    how: str, lead: Desk, writer: Writer, later: Callable[[float], None]
) -> None:
    writer.commits()
    said = writer.say("Done", "--ready", "--word", "Blue?", "--until-then", "Green")
    [id_] = set(ids(said))
    lead.on.look()
    waits(lead.on, "gamma", how)
    said = lead.run("answer", id_, "Green")
    assert SEND not in said and f"ORDERS {NOTHING}" in said
    said = lead.run("plan", "--reader", json.dumps(NEON))
    assert SEND not in said and f"Its writer {NOTHING}" in said
    writer.starts(writer.ready())
    later(MIN)
    writer.hears()
    said = lead.run("stop", "ORDERS")
    assert SEND not in said and f"who {NOTHING}" in said


@HOW
def test_whoever_gets_no_further_and_waits_reads_later_that_it_goes_on(
    how: str, lead: Desk, named: Writer
) -> None:
    is_stuck(lead, named)
    named.hears()
    waits(lead.on, "gamma", how)
    said = lead.run("go-on")
    assert "Readers may begin again" in said and SEND not in said


@HOW
def test_a_verdict_is_not_sent_to_a_lead_that_waits(
    how: str, lead: Desk, named: Writer
) -> None:
    waits(lead.on, "alpha", how)
    named.is_read(named.commits(), "GO")
    said = named.hears()
    assert "ORDERS is read: GO" in said and SEND not in said
    assert f"It lies on your lead's desk. Your lead {NOTHING}" in said


@HOW
def test_a_piece_that_gets_no_further_is_not_sent_to_a_lead_that_waits(
    how: str, lead: Desk, named: Writer
) -> None:
    waits(lead.on, "alpha", how)
    for _ in range(3):
        named.is_read(named.commits(), "FIX", HIGH)
        said = named.hears()
    assert "It lies on your lead's desk as stuck." in said  # pyright: ignore[reportPossiblyUnboundVariable]
    assert SEND not in said and f"Your lead {NOTHING}" in said  # pyright: ignore[reportPossiblyUnboundVariable]


@pytest.mark.parametrize("silent", [False, True])
def test_a_lead_that_waits_on_another_machine_gets_no_message_either(
    silent: bool,
    lead: Desk,
    another: Callable[[str], Machine],
    capsys: pytest.CaptureFixture[str],
    later: Callable[[float], None],
) -> None:
    two = another("two")
    launched(two, "gamma", "STOCK: counts", "mcp:alpha", lead.on.id)
    far = Desk(two, "gamma", capsys)
    waits(lead.on, "alpha", "card")
    lead.on.look()
    two.look()
    lead.on.meets(two)
    two.meets(lead.on)
    when = "waited for a person when this machine last heard of them"
    for more in (["--ready"], ["--word", "Round?", "--until-then", "I don't"]):
        said = far.say("Counts fit", *more)
        assert SEND not in said and when in said
    later(3 * 3600 if silent else 11 * MIN)
    if not silent:
        lead.on.look()
        two.meets(lead.on)
    said = far.reads()
    assert SEND not in said
    assert (when in said) == silent, "of one that waits as of now it is asked again"


def test_a_call_is_none_whoever_asks_for_it(lead: Desk) -> None:
    """Also where somebody has forgotten to ask first, nobody is told to send anything."""
    lead.on.thread("beta", own=False)
    lead.on.look()
    whom = lead.on.id, "mcp:beta"
    world = seen(lead.on)
    assert desk.message(world, whom, "Now.").startswith(f"`{SEND}")
    waits(lead.on, "beta", "card")
    world = seen(lead.on)
    assert SEND not in desk.message(world, whom, "Now.")
    assert neighbours.send(*whom, desk.state_of(world, whom)) == neighbours.HELD


def test_the_state_of_a_thread_is_asked_once_for_all_of_a_desk(
    lead: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    lead.on.look()
    world, asks, real = seen(lead.on), list[float](), threads.look

    def look(since: float) -> threads.Look | None:
        asks.append(since)
        return real(since)

    monkeypatch.setattr(threads, "look", look)
    for _ in range(1000):
        assert desk.state_of(world, (lead.on.id, "mcp:alpha")) == "running"
    assert len(asks) == 1


def test_whoever_is_settled_and_works_again_is_still_known_to_work(lead: Desk) -> None:
    lead.on.thread("beta", own=False, settledOverride="settled")
    lead.on.look()
    whom = lead.on.id, "mcp:beta"
    assert desk.state_of(seen(lead.on), whom) == "running"
    lead.on.runs("beta", "completed")
    assert desk.state_of(seen(lead.on), whom) == "completed"


def _both(on: Machine) -> tuple[Path, Path]:
    a, b = on.thread("alpha"), on.thread("beta", state="completed")
    for at in (a, b):
        adds_much(on, at)
    on.edits(b, "found += row", "found += 3 * row", when=time.time() - 9000)
    on.edits(a, "found += row", "found += 2 * row")
    return a, b


@pytest.mark.parametrize("how", ["card", "message"])
def test_a_neighbour_that_waits_is_named_without_its_address(
    how: str, one: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    a, _ = _both(one)
    waits(one, "beta", how)
    one.look()
    _, way = one.told("alpha").splitlines()
    assert SEND not in way and neighbours.HELD in way
    assert "Settle it once that thread goes on, which `harness radar` shows" in way

    def shown(*args: str) -> str:
        one.patch.chdir(a)
        one.patch.setenv("T3CODE_THREAD_ID", "mcp:alpha")
        capsys.readouterr()
        assert harness_cli.main(["radar", *args]) == 0
        return capsys.readouterr().out

    for args in ([], ["threads"], ["who", "app.py"]):
        said = shown(*args)
        assert "The work of beta" in said and neighbours.HELD in said, args
        assert 'threadId="mcp:beta"' not in said, args
    # It goes on.
    one.runs("beta", "running")
    one.sql("UPDATE orchestration_v2_projection_runtime_requests SET status = 'resolved'")  # fmt: skip
    one.look()
    assert 'threadId="mcp:beta"' in shown()


def test_whoever_a_finished_child_worked_for_is_not_written_to_while_it_waits(
    one: Machine,
) -> None:
    a = one.thread("alpha")
    one.thread("chief", own=False)
    lineage = {"parentThreadId": "mcp:chief", "relationshipToParent": "subagent"}
    child = one.thread("child", state="completed", lineage=lineage)
    for at in (a, child):
        adds_much(one, at)
    one.edits(child, "found += row", "found += 9 * row", when=time.time() - 9000)
    waits(one, "chief", "card")
    one.look()
    one.edits(a, "found += row", "found += 7 * row")
    one.look()
    _, way = one.told("alpha").splitlines()
    assert "That thread is done, don't write to it." in way
    assert f"the one it worked for: {neighbours.HELD}" in way and SEND not in way


def test_new_work_is_not_told_to_write_to_whoever_waits(one: Machine) -> None:
    from harness_core import neighbours_place

    row: dict[str, Any] = {
        **{"environment": one.id, "thread": "mcp:beta", "state": "waiting"},
        **{"finished": False, "parent": "", "branch": ""},
    }
    assert neighbours_place._way(row) == neighbours.HELD  # pyright: ignore[reportPrivateUsage]
    row |= {"finished": True, "parent": "mcp:chief", "parent_state": "waiting"}
    assert neighbours_place._way(row).endswith(neighbours.HELD)  # pyright: ignore[reportPrivateUsage]
