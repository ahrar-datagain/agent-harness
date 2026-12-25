"""What somebody says on one machine is known on the others, also around an update of the harness.

The day: a lead named a reader on one machine. On another one "ready" was answered with "your lead has named nobody" for more
than eight minutes. The process that tells the others had begun before the update, and a machine with an older version had
passed on what it knew with a gap."""

import ast
import json
import os
import re
import signal
import sqlite3
import sys
import time
import zlib
from collections.abc import Callable
from contextlib import closing
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from tests.test_desk import Desk, launched
from tests.test_desk import later as later
from tests.test_neighbours import Machine
from tests.test_neighbours import another as another
from tests.test_neighbours import ends as ends
from tests.test_neighbours import one as one
from tests.test_readings import NEON, POLICY, Writer
from tests.test_waiting import Queue
from tests.test_waiting import queue as queue

from harness_cli import readings as command
from harness_core import (
    migration_view,
    neighbours,
    neighbours_list,
    neighbours_look,
    neighbours_meet,
    paths,
    readings,
    shared,
    shared_send,
    stays,
)

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")


@pytest.fixture
def lead(one: Machine, queue: Queue, capsys: pytest.CaptureFixture[str]) -> Desk:
    return Desk(one, "alpha", capsys)


@pytest.fixture
def far(lead: Desk, another: Callable[[str], Machine], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> Writer:  # fmt: skip
    """A writer on another machine than its lead."""
    two = another("two")
    launched(two, "zeta", "ORDERS · the list loads at once", "mcp:alpha", lead.on.id)

    def author(_thread: str, _now: float) -> tuple[str, str]:
        return "claudeAgent", "claude-opus-5-6"

    monkeypatch.setattr(command, "_author", author)
    (two.root / ".harness.toml").write_text(POLICY)
    two.git("add", ".harness.toml")
    two.git("commit", "-qm", "policy")
    two.git("update-ref", "refs/remotes/origin/main", "HEAD")
    return Writer(two, "zeta", capsys).at(two.root)


def names(lead: Desk) -> str:
    return lead.run("plan", "--reader", json.dumps(NEON))


def kept(on: Machine, whose: Machine) -> tuple[int, dict[str, Any], int]:
    """What a machine has of the threads of another one: its number, the part, and its door."""
    with closing(sqlite3.connect(neighbours.store(on.config.state))) as db:
        ask = "SELECT number, said FROM parts WHERE machine = ? AND name = 'threads'"
        number, said = db.execute(ask, (whose.id,)).fetchone()
    return number, json.loads(zlib.decompress(said)), neighbours_list.door_of(said)


def older(on: Machine, whose: Machine) -> None:
    """As if a version that knows nothing of readers had taken this part in."""
    number, said, _ = kept(on, whose)
    del said["readings"], said["door"]
    raw = zlib.compress(neighbours_list.text(said).encode())
    with neighbours.writing(on.config.state) as db:
        ask = "UPDATE parts SET said = ? WHERE machine = ? AND number = ?"
        db.execute(ask, (raw, whose.id, number))


# ---- Whoever stays, after an update -------------------------------------------------------------------------------------


def test_a_process_sees_that_the_harness_was_exchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    file = tmp_path / "stays.py"
    file.write_text("one")
    monkeypatch.setattr(stays, "__file__", str(file))
    monkeypatch.setattr(stays, "_BEGAN", stays._which())  # pyright: ignore[reportPrivateUsage]
    assert not stays.exchanged()
    # An update writes the same content into a new file. In the middle of it there is none.
    file.rename(tmp_path / "old")
    assert not stays.exchanged()
    file.write_text("one")
    assert not stays.exchanged(), "the update may not be over yet"
    at = time.time()
    monkeypatch.setattr(time, "time", lambda: at + 6)
    assert stays.exchanged()
    # A clock that was set back does not hold it up for good.
    monkeypatch.setattr(time, "time", lambda: at - 1000)
    assert stays.exchanged()


def test_the_look_ends_after_an_update_and_the_next_one_looks_at_all(
    one: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    state, looked = one.config.state, list[list[str]]()
    a = one.thread("alpha")
    assert neighbours.wants(state, str(a), time.time())

    def look(_: paths.HarnessPaths, asked: list[str], memory: object) -> bool:
        looked.append(asked)
        # Somebody says something just when the update has come.
        neighbours.notes(state, str(a))
        monkeypatch.setattr(neighbours_look, "exchanged", lambda: True)
        return False

    begun: list[bool] = []
    monkeypatch.setattr(neighbours_look, "look", look)
    monkeypatch.setattr(neighbours_look, "PAUSE", 0.01)
    monkeypatch.setattr(neighbours, "begin", lambda: begun.append(True))
    monkeypatch.setattr(os, "nice", lambda _: 0)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    before, began = signal.getsignal(signal.SIGALRM), time.monotonic()
    try:
        neighbours_look.reader()
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, before)
    # It looks at nothing more with the old code, and does not stay for a minute either.
    assert looked == [[str(a)]] and time.monotonic() - began < 30
    assert begun == [True]
    left = {note.read_text() for note in neighbours.noted(state)}
    assert left == {str(a), str(Path.home())}


def test_whoever_answers_another_machine_ends_after_an_update(
    one: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    answered: list[int] = []

    def answer(*_: object) -> bool:
        answered.append(1)
        return True

    def receive(*_: object) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(neighbours_meet, "_answer", answer)
    monkeypatch.setattr(neighbours_meet, "_receive", receive)
    monkeypatch.setattr(neighbours_meet, "quietly", lambda _: None)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(neighbours_meet, "exchanged", lambda: len(answered) == 2)
    ends_ = SimpleNamespace(buffer=BytesIO(b"four" * 9))
    monkeypatch.setattr(sys, "stdin", ends_)
    monkeypatch.setattr(sys, "stdout", SimpleNamespace(buffer=BytesIO()))  # fmt: skip
    try:
        assert neighbours_meet.serve() == 0
    finally:
        signal.alarm(0)
    assert len(answered) == 2, "the answer that was asked for still comes"


def test_whoever_brings_commits_to_one_place_ends_after_an_update(
    one: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    def never(*_: object) -> None:
        raise AssertionError("nothing more with the old code")

    monkeypatch.setattr(shared, "place", never)
    monkeypatch.setattr(shared_send, "exchanged", lambda: True)
    shared_send._reads(one.config, True)  # pyright: ignore[reportPrivateUsage]


# ---- What an older version leaves out -----------------------------------------------------------------------------------


def test_what_an_older_version_has_left_out_is_asked_for_again(
    lead: Desk, far: Writer
) -> None:
    names(lead)
    lead.on.look()
    far.on.look()
    far.on.meets(lead.on)
    number, said, door = kept(far.on, lead.on)
    assert said["readings"]["plans"] and door == neighbours_list.DOOR
    older(far.on, lead.on)
    # Nothing has changed on the machine of the lead since. So the number is the same.
    far.on.meets(lead.on)
    again, said, door = kept(far.on, lead.on)
    assert (
        again == number and said["readings"]["plans"] and door == neighbours_list.DOOR
    )


def test_a_gap_that_somebody_passes_on_is_closed_by_whoever_has_none(
    lead: Desk, far: Writer, another: Callable[[str], Machine]
) -> None:
    three = another("three")
    names(lead)
    for machine in (lead.on, far.on, three):
        machine.look()
    three.meets(lead.on)
    older(three, lead.on)
    # The older one in the middle comes first, and brings the part with its gap.
    far.on.meets(three)
    assert "plans" not in kept(far.on, lead.on)[1]["readings"]
    assert kept(far.on, lead.on)[2] == 0
    far.commits()
    reading = far.ready()
    assert "has said nothing here about who reads" in reading["why"]
    assert "one has said" in reading["why"], "the machine by its name"
    assert "named no reader" not in reading["why"]
    far.on.meets(lead.on)
    assert kept(far.on, lead.on)[1]["readings"]["plans"]
    # From here on the gap also closes the other way round, by a machine that is not the one it is about.
    three.meets(far.on)
    assert kept(three, lead.on)[1]["readings"]["plans"]


def test_whoever_has_the_same_gap_brings_nothing_again_and_again(
    lead: Desk, far: Writer
) -> None:
    lead.on.look()
    far.on.look()
    far.on.meets(lead.on)
    older(far.on, lead.on)

    def lacks(theirs: dict[str, Any]) -> list[Any]:
        with neighbours.writing(far.on.config.state) as db:
            return neighbours_meet._lacks(db, theirs, time.time())  # pyright: ignore[reportPrivateUsage]

    number, _, _ = kept(far.on, lead.on)
    machine = {"name": "one", "heard": 0.0, "parts": {"threads": number}}
    theirs: dict[str, Any] = {"id": "three", "machines": {lead.on.id: machine}}

    def about(theirs: dict[str, Any]) -> list[str]:
        return [row[1] for row in lacks(theirs) if row[0] == lead.on.id and row[1] == "threads"]  # fmt: skip

    assert about({**theirs, "gaps": {lead.on.id: {"threads": 0}}}) == []
    # An older version does not say that it has gaps. It would drop the same once more.
    assert about(theirs) == []
    far.on.meets(lead.on)
    assert about(theirs) == []
    assert about({**theirs, "gaps": {lead.on.id: {"threads": 0}}}) == ["threads"]


def test_after_an_update_each_machine_is_met_soon(
    one: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    def news() -> Any:
        with neighbours.opened(one.config.state) as db:
            assert db
            return migration_view.kept(db, "news", "door")

    one.look()
    monkeypatch.setattr(neighbours_look, "STAYS_S", 0)
    monkeypatch.setattr(neighbours, "begin", lambda: None)
    reads = neighbours_look._reads  # pyright: ignore[reportPrivateUsage]
    before = signal.getsignal(signal.SIGALRM)
    try:
        signal.signal(signal.SIGALRM, signal.SIG_IGN)
        reads(one.config)
        first = news()
        assert first["door"] == neighbours_list.DOOR and first["news"]
        reads(one.config)
        assert news() == first, "only once for each version"
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, before)


FIELDS = """
asked asks at attempt base began branch busy covered date desk disk file finished folder found heard heirs
holds id joined keys kind lacks last lead left lines linked links loose marks meanwhile memory model more
moved name of offer old over own parent people plans project projects providers published pulls reader
readings reads ready repo repos round server since state stops target text thread threads ticket tip title to
trouble unchecked unit unread until url waits who whose why
"""


def test_a_new_field_raises_the_door() -> None:
    """If this fails you have changed which fields go to the other machines. An older version drops a new one without a word.
    So raise `DOOR` in `neighbours_list.py`, and put the new list and the new number here."""
    tree = ast.parse(Path(neighbours_list.__file__).read_text())
    functions = {one.name: one for one in tree.body if isinstance(one, ast.FunctionDef)}
    todo, seen = ["plain"], set[str]()
    while todo:
        if (name := todo.pop()) in seen or name not in functions:
            continue
        seen.add(name)
        todo += [one.id for one in ast.walk(functions[name]) if isinstance(one, ast.Name)]  # fmt: skip
    words = {
        one.value
        for name in seen
        for one in ast.walk(functions[name])
        if isinstance(one, ast.Constant) and isinstance(one.value, str)
    }
    fields = sorted(word for word in words if re.fullmatch(r"[a-z_]{2,20}", word))
    assert (neighbours_list.DOOR, fields) == (1, FIELDS.split())


# ---- What a writer is told ----------------------------------------------------------------------------------------------


def test_a_plan_that_comes_after_ready_reaches_the_writer_by_itself(
    lead: Desk, far: Writer, later: Callable[[float], None]
) -> None:
    lead.on.look()
    far.on.look()
    far.on.meets(lead.on)
    tip = far.commits()
    why = far.ready()["why"]
    # That is what the machine of the lead has said, with the time of it.
    assert re.search(r"When one last said something new, at \d\d/\d\d \d\d:\d\d .*, your lead had named no reader", why)  # fmt: skip
    assert far.hears() == ""
    later(1)
    far.on.look()
    far.on.meets(lead.on)
    said = names(lead)
    assert "ORDERS is ready already" in said
    assert far.hears() == "", "it is not known here yet"
    lead.on.look()
    far.on.meets(lead.on)
    said = far.hears(begins=False)
    assert "Your lead has named a reader for ORDERS: antigravity/gemini-4-neon" in said
    assert tip[:12] in said and far.hears() == "", "once"
    assert far.ready().get("call")


def test_nobody_hears_of_a_reader_for_what_is_no_longer_ready(
    lead: Desk, far: Writer
) -> None:
    lead.on.look()
    far.on.look()
    far.on.meets(lead.on)
    far.commits()
    far.ready()
    far.commits()
    far.run("say", "Something else first")
    names(lead)
    lead.on.look()
    far.on.meets(lead.on)
    assert far.hears() == ""
    with migration_view.opened(readings.store(far.on.config.state)) as db:
        assert db and not db.execute("SELECT * FROM reading_heard").fetchall()


def test_a_lead_that_names_somebody_late_reads_whom_to_wake(
    lead: Desk, one: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    launched(one, "gamma", "ORDERS · the list", "mcp:alpha")
    writer = Writer(one, "gamma", capsys).at(one.thread("gamma"))
    writer.commits()
    why = writer.ready("The list", "--unit", "ORDERS")["why"]
    assert "Your lead has not named a reader yet" in why, "on the same machine it is known"  # fmt: skip
    assert "Its writer hears of the reader between two steps" in names(lead)
    one.sql(
        "UPDATE orchestration_v2_projection_runs SET status = 'completed' WHERE thread_id = 'mcp:gamma'"
    )
    said = names(lead)
    assert "ORDERS is ready already, and its writer rests. This wakes them:" in said
    assert 'threadId="mcp:gamma"' in said and "--ready" in said
    lead.run("plan", "--nobody", "--unit", "ORDERS")
    assert "ready already" not in names(lead), "it has a word of its own"
    assert "Nobody has to read ORDERS" in lead.run("plan", "--nobody", "--unit", "ORDERS")  # fmt: skip
