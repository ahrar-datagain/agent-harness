"""What a move needs of the old entry in T3 once the thread has gone: nothing. A person may tidy up at any time.

T3 0.1.18 keeps the messages of a thread that has gone until somebody deletes its entry, and clears them then. What stays is
the row of the thread, and in it where the thread went. Tried on 25 December 2026 with a real move."""

import json
import os
import re
import signal
import sqlite3
import sys
import threading
import time
from collections.abc import Callable, Generator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from tests import test_move
from tests.test_move import World

from harness_cli import move as command
from harness_core import (
    move,
    move_entry,
    move_rest,
    move_there,
    neighbours,
    neighbours_list,
    neighbours_look,
    neighbours_meet,
    t3_runs,
    words,
)

world = test_move.world

_T3 = "orchestration_v2_projection_"


def _delete(world: World, thread: str = "t1") -> None:
    for table in "messages", "runs", "turn_items", "provider_threads":
        world.ask("a", f"DELETE FROM {_T3}{table} WHERE thread_id = ?", thread)
    name = f"UPDATE {_T3}threads SET title = 'Deleted thread', deleted_at = 'x' WHERE thread_id = ?"
    world.ask("a", name, thread)
    world.set("a", thread, deletedAt="x")


def _gone(world: World, thread: str = "t1") -> bool:
    going = cast(Mapping[str, Any], world.row("a", thread).get("handoff") or {})
    return going.get("state") == "departed"


def _tidies_up_at_once(world: World) -> None:
    """Somebody deletes the old entry in the very moment in which the thread has gone."""
    real = world.t3

    def then(name: str, what: str, about: Mapping[str, str]) -> Any:
        said = real(name, what, about)
        if _gone(world):
            _delete(world)
        return said

    world.patch.setattr(world, "t3", then)


def _away(
    world: World, what: str, patch: pytest.MonkeyPatch | None = None
) -> Callable[[], None]:
    """The other machine can't be reached for this, until the answer is called."""
    real, away = move.ask, [True]

    def ask(name: str, machine: Any, job: Mapping[str, Any], *more: Any, **how: Any):
        if away and job["do"] == what and (what != "arrive" or "there" in job):
            raise move.Unreached(f"{name} can't be reached.")
        return real(name, machine, job, *more, **how)

    (patch or world.patch).setattr(move, "ask", ask)
    return away.clear


def _ready(world: World) -> None:
    folder = world.thread(world.project("shop", "api"))
    test_move._led(world)  # pyright: ignore[reportPrivateUsage]
    world.say("t1", "Do it", "user")
    world.say("t1", "I have found it.")
    (folder / "PLAN.md").write_text("lies beside the repositories")


def _with_words(world: World) -> None:
    """The thread leads others, and the owner has said something in it that is open."""
    state = world.config.state
    before = datetime.fromtimestamp(time.time() - 60, UTC).isoformat()
    by: dict[str, Any] = {"createdBy": "agent", "senderThreadId": "w"}
    world.say("t1", "Handed in.", "user", before, **by)
    assert words.beside(state, "t1", time.time() - 0.5, False, 9000) == ""
    by = {"createdBy": "user", "creationSource": "web"}
    world.say("t1", "Make it blue", "user", **by)


def _goes(world: World, way: str) -> move.Record:
    """The whole way of a thread, until nothing is open."""
    if way == "at once":
        assert command.run(["thread", "--thread", "t1", "--to", "b"]) == 0
    elif way == "after a click":
        folder = Path(world.row("a", "t1")["worktreePath"])
        test_move._commit_all(folder / "api")  # pyright: ignore[reportPrivateUsage]
        assert command.run(["thread", "--thread", "t1", "--to", "b", "--card"]) == 0
        record = move.records(world.config)[-1]
        test_move._click(world, record["project_id"])  # pyright: ignore[reportPrivateUsage]
        move.bring_to_an_end(world.config)
    else:
        back = _away(world, "arrive")
        assert command.run(["thread", "--thread", "t1", "--to", "b"]) == 1
        assert move.records(world.config)[-1]["stage"] == "gone"
        back()
        move.bring_to_an_end(world.config)
    return move.records(world.config)[-1]


WAYS = "at once", "after a click", "after the other machine was away"


type Asked = list[tuple[str, bool, str]]


def _heard(world: World) -> Asked:
    """What is asked of T3 here about the thread after it has gone: how far the move was by then, and whether it was asked
    through the one function that says so if the old entry is there no more."""
    asked: Asked = []
    inside: list[int] = []

    def note(sql: str) -> None:
        if re.search(r"""['"]t1['"]""", sql) and _gone(world):
            stage = move.records(world.config)[-1]["stage"]
            asked.append((stage, bool(inside), " ".join(sql.split())))

    reader, connect, back = t3_runs.table_reader, sqlite3.connect, move.read_back

    @contextmanager
    def heard(*args: Any, **how: Any) -> Generator[Any]:
        with reader(*args, **how) as db:
            db.set_trace_callback(note)
            yield db

    def connected(*args: Any, **how: Any) -> Any:
        db = connect(*args, **how)
        # The T3 of these tests reads its store in the same way.
        ours = sys._getframe(1).f_globals["__name__"].startswith("harness_")  # pyright: ignore[reportPrivateUsage]
        if ours and "statev2" in str(args[0]):
            db.set_trace_callback(note)
        return db

    def read_back(thread: str, read: Callable[[], Any]) -> Any:
        def reads() -> Any:
            inside.append(1)
            try:
                return read()
            finally:
                inside.pop()

        return back(thread, reads)

    world.patch.setattr(t3_runs, "table_reader", heard)
    world.patch.setattr(sqlite3, "connect", connected)
    world.patch.setattr(move, "read_back", read_back)
    return asked


WHERE = " ".join(cast(Any, move)._WHERE.replace("?", "'t1'").split())


@pytest.mark.parametrize("way", WAYS)
def test_after_the_click_a_move_reads_the_old_entry_only_where_nothing_depends_on_it(
    world: World, way: str
) -> None:
    """But for the one thing that T3 keeps for good: where it went. What happens if there is nothing to be read any more
    is the next test but one."""
    _ready(world)
    _with_words(world)
    world.patch.setattr(move_entry, "about", _nothing)
    asked = _heard(world)
    record = _goes(world, way)
    assert (record["stage"], record["untold"], record["unread"]) == ("done", "", [])
    assert {sql for _, back, sql in asked if not back} == {WHERE}
    once_more = {stage for stage, back, _ in asked if back}
    assert once_more == {"gone"}, "the look after the click, and it is the first step"


def test_only_the_sentence_about_the_old_entry_looks_at_it_once_all_is_done(
    world: World,
) -> None:
    _ready(world)
    asked = _heard(world)
    assert command.run(["thread", "--thread", "t1", "--to", "b"]) == 0
    more = [(stage, back) for stage, back, sql in asked if sql != WHERE]
    # Before that there is only the look right after the click.
    assert more.count(("done", True)) == 2
    assert set(more) <= {("gone", True), ("done", True)}


def _nothing(*_: object) -> dict[str, str]:
    return {}


@pytest.mark.parametrize("way", WAYS)
def test_a_move_is_completed_although_the_old_entry_was_deleted_at_once(
    world: World, way: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _ready(world)
    _with_words(world)
    _tidies_up_at_once(world)
    record = _goes(world, way)
    assert world.ask("a", f"SELECT count(*) FROM {_T3}messages") == [(0,)]
    # Nobody could look once more, so that is said, and nothing else is different.
    assert record["words"] == "" and "nobody could look" in record["unread"][0]
    assert (record["stage"], record["untold"]) == ("done", "")
    there = Path(record["arrived"]["folder"])
    assert (there / "api/a.txt").read_text() == "one\nopen\n"
    assert (there / "PLAN.md").read_text() == "lies beside the repositories"
    ((to, news),) = test_move._sent(world)  # pyright: ignore[reportPrivateUsage]
    assert to == "lead" and record["there"] in news and "title of t1" in news
    # There is nothing left of which to say that it can go.
    capsys.readouterr()
    assert command.run([]) == 0
    said = capsys.readouterr().out
    assert OLD not in said and "nobody could look" in said


def test_a_thread_that_was_deleted_before_it_could_go_has_not_gone(
    world: World,
) -> None:
    folder = world.thread(world.project("shop", "api"))
    test_move._commit_all(folder / "api")  # pyright: ignore[reportPrivateUsage]
    record = move.card(world.config, move.begin(world.config, "b", "t1", []))
    # Somebody has clicked, and deleted it before T3 was done.
    world.set("a", "t1", handoff={"state": "departing", "environmentId": "env-b"})
    _delete(world)
    (shown,) = move.bring_to_an_end(world.config)
    assert shown["stage"] == "card" and not move.decided("t1")
    assert move.back(world.config, record["move"])["stage"] == "stayed"


# --- when the old entry may go -------------------------------------------------------------------------------------------


YES = "The old entry in T3 can be deleted: all"
OLD = "old entry in T3"
"""Each sentence that says whether it can go has this in it, and no other one."""


def _says(world: World, capsys: pytest.CaptureFixture[str]) -> str:
    """The one line about the old entry, as `harness move` gives it now."""
    capsys.readouterr()
    assert command.run([]) == 0
    lines = capsys.readouterr().out.splitlines()
    (said,) = [one.strip() for one in lines if OLD in one]
    return said


def test_the_old_entry_can_go_if_every_message_was_found_over_there(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    _ready(world)
    world.say("t1", "Helper 3 is finished.", "user", notification={"kind": "task"})
    assert command.run(["thread", "--thread", "t1", "--to", "b"]) == 0
    said = (
        f"{YES} 2 messages in it were compared just now, and b has each of them. Only what it did in between, such as its "
        "commands and their output, and 1 notice(s) that T3 wrote itself, goes with it. T3 never takes that along."
    )
    assert any(one.startswith(said) for one in capsys.readouterr().out.splitlines())
    assert _says(world, capsys).startswith(said)


def test_what_lies_only_in_the_old_entry_is_counted_and_named(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    _ready(world)
    assert command.run(["thread", "--thread", "t1", "--to", "b"]) == 0
    assert _says(world, capsys).startswith(YES)
    # Whatever was there before counts for nothing: it is compared anew each time.
    new = move.records(world.config)[-1]["there"]
    gone = f"DELETE FROM {_T3}messages WHERE thread_id = ? AND role = 'assistant'"
    world.ask("b", gone, new)
    said = _says(world, capsys)
    assert "lies only there: 1 of 2 messages." in said and "can be deleted" not in said
    world.say("t1", "Look", "user", attachments=[{"type": "image"}, {"type": "image"}])
    said = _says(world, capsys)
    assert "2 of 3 messages and 2 picture(s) or other files." in said
    # The same words at another time, or by somebody else, are another message.
    later = f"UPDATE {_T3}messages SET created_at = '2026-01-01T00:00:00Z' WHERE thread_id = ?"
    was = world.ask("b", f"SELECT created_at FROM {_T3}messages WHERE thread_id = ?", new)  # fmt: skip
    world.ask("b", later, new)
    assert "3 of 3 messages" in _says(world, capsys)
    world.ask("b", later.replace("2026-01-01T00:00:00Z", was[0][0]), new)
    assert "2 of 3 messages" in _says(world, capsys)
    world.ask("b", f"UPDATE {_T3}messages SET role = 'assistant' WHERE thread_id = ?", new)  # fmt: skip
    assert "3 of 3 messages" in _says(world, capsys)


def test_a_text_that_t3_has_cut_lies_only_here(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """T3 takes 200,000 characters of it along. Its end would go with the old entry."""
    _ready(world)
    world.say("t1", "\U0001f600" * 150_000)
    assert command.run(["thread", "--thread", "t1", "--to", "b"]) == 0
    said = _says(world, capsys)
    assert "lies only there: 1 of 3 messages." in said and "can be deleted" not in said


def test_a_picture_that_came_just_before_the_click_is_seen(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = world.thread(world.project("shop", "api"))
    test_move._commit_all(folder / "api")  # pyright: ignore[reportPrivateUsage]
    assert command.run(["thread", "--thread", "t1", "--to", "b", "--card"]) == 0
    world.say("t1", "Look", "user", attachments=[{"type": "image", "id": "x"}])
    record = move.records(world.config)[-1]
    test_move._click(world, record["project_id"])  # pyright: ignore[reportPrivateUsage]
    said = _says(world, capsys)
    assert "Keep the old entry" in said and "1 picture(s)" in said


def _unknown(said: str, why: str) -> bool:
    begins = "Nobody knows whether the old entry in T3 can be deleted: "
    return said.startswith(begins) and why in said


def test_what_could_not_be_compared_is_not_known(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    _ready(world)
    assert command.run(["thread", "--thread", "t1", "--to", "b"]) == 0
    record = move.records(world.config)[-1]
    file = world.config.state / "moves" / f"{record['move']}.json"

    def but(**other: Any) -> str:
        changed = {key: value for key, value in (record | other).items() if value != ""}
        file.write_text(json.dumps(changed))
        said = _says(world, capsys)
        file.write_text(json.dumps(record))
        return said

    assert _says(world, capsys).startswith(YES)
    with world.patch.context() as patch:
        _away(world, "spoken", patch)
        assert _unknown(_says(world, capsys), "b can't be reached")
    with world.patch.context() as patch:
        patch.setattr(move_entry, "_SECONDS", -1)
        assert _unknown(_says(world, capsys), "too long to compare")
    # A person has chosen another machine than the one that was made ready.
    elsewhere = but(there_environment="env-c", arrived="")
    assert _unknown(elsewhere, "did not go to the machine that was made ready")
    assert f"still lie here in {record['folder']}" in elsewhere
    # An older harness has not written down as much.
    assert but(there_environment="", words="", untold="").startswith(YES)
    world.ask("b", f"UPDATE {_T3}threads SET deleted_at = 'x'")
    assert _unknown(_says(world, capsys), "the thread was deleted on b in the")
    world.ask("b", f"UPDATE {_T3}threads SET deleted_at = NULL")
    world.ask("a", f"DELETE FROM {_T3}messages")
    assert _unknown(_says(world, capsys), "T3 shows no message of it here")


def test_an_entry_that_is_deleted_while_it_is_read_was_read_as_a_whole(
    world: World,
) -> None:
    """T3 marks it first and clears it then. Whoever has seen no mark has all of it."""
    _ready(world)
    world.ask("a", "PRAGMA journal_mode = WAL")
    connect = sqlite3.connect

    def meanwhile(sql: str) -> None:
        if "projection_messages" in sql:
            world.patch.setattr(sqlite3, "connect", connect)
            _delete(world)

    def connected(*args: Any, **how: Any) -> Any:
        db = connect(*args, **how)
        db.set_trace_callback(meanwhile)
        return db

    world.patch.setattr(sqlite3, "connect", connected)
    found = move_there.spoken("t1", time.monotonic() + 20)
    assert found["gone"] == "" and len(found["said"]) == 2
    after = move_there.spoken("t1", time.monotonic() + 20)
    assert after["gone"] == "deleted" and not after["said"]


def test_the_command_says_what_did_not_arrive_yet(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    _ready(world)
    back = _away(world, "arrive")
    assert command.run(["thread", "--thread", "t1", "--to", "b"]) == 1
    no = "Do NOT delete the old entry in T3 yet. Not over there yet: its folder."
    assert no in capsys.readouterr().err
    assert _says(world, capsys).startswith(no)
    back()
    assert _says(world, capsys).startswith(YES)


def test_machines_are_compared_side_by_side(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One that says nothing holds up the answer only once, however many there are."""
    _ready(world)
    assert command.run(["thread", "--thread", "t1", "--to", "b"]) == 0
    record = move.records(world.config)[-1]
    together, real = threading.Barrier(3), move.target

    def target(config: Any, name: str) -> Any:
        together.wait(20)
        return real(config, "b")

    def ask(name: str, *_: Any, **__: Any) -> Any:
        if name == "c":
            raise move.Unreached("c can't be reached.")
        return {"threads": {record["there"]: move_there.spoken("t1", time.monotonic() + 20) | {"gone": ""}}}  # fmt: skip

    monkeypatch.setattr(move, "target", target)
    monkeypatch.setattr(move, "ask", ask)
    said = move_entry.about(
        world.config, [record | {"move": name, "machine": name} for name in "bcd"]
    )
    assert said["b"].startswith(YES) and said["d"].startswith(YES)
    assert _unknown(said["c"], "c can't be reached")


def test_the_list_of_the_owner_is_a_reason_to_wait() -> None:
    said = move.still_out({"stage": "done", "words": "b can't be reached"})
    assert "Not over there yet: the list of what the owner has said." in said
    both = move.still_out({"stage": "gone", "words": "nobody has tried yet"})
    assert "its folder and the list of what the owner has said." in both
    assert move.still_out({"stage": "done", "words": ""}) == ""


# --- who is at it --------------------------------------------------------------------------------------------------------


def test_a_move_that_somebody_is_at_is_left_to_them(world: World) -> None:
    """From the first look to the last step, however long one of them takes, and also between two tries."""
    world.thread(world.project("shop", "api"))
    stages: list[str] = []
    tries: list[int] = []

    def beside() -> None:
        (shown,) = _in_another(lambda: move.bring_to_an_end(world.config))
        stages.append(shown["stage"])

    for name in "look", "send", "settle":
        real = getattr(move, name)

        def with_somebody(*args: Any, _real: Any = real, **how: Any) -> Any:
            beside()
            return _real(*args, **how)

        world.patch.setattr(move, name, with_somebody)

    def speaks() -> None:
        tries.append(1)
        if len(tries) == 1:
            world.turn("t1")
            threading.Timer(1, world.turn, ("t1", "completed")).start()

    world.before = speaks
    assert command.run(["thread", "--thread", "t1", "--to", "b"]) == 0
    assert move.records(world.config)[-1]["stage"] == "done"
    assert len(tries) == 2 and "stayed" not in stages and len(stages) == 6


def test_a_card_that_is_being_made_ready_is_left_alone_too(world: World) -> None:
    folder = world.thread(world.project("shop", "api"))
    test_move._commit_all(folder / "api")  # pyright: ignore[reportPrivateUsage]
    real, stages = move.look, list[str]()

    def look(*args: Any, **how: Any) -> Any:
        (shown,) = _in_another(lambda: move.bring_to_an_end(world.config))
        stages.append(shown["stage"])
        return real(*args, **how)

    world.patch.setattr(move, "look", look)
    assert command.run(["thread", "--thread", "t1", "--to", "b", "--card"]) == 0
    assert stages == ["asked"] and move.records(world.config)[-1]["stage"] == "card"


def test_between_a_thread_that_asks_and_its_background_nobody_comes(
    world: World,
) -> None:
    """The thread moves itself. Its command lets go only when the background is there, however long that takes to begin."""
    world.thread(world.project("shop", "api"))
    world.patch.setenv("T3CODE_THREAD_ID", "t1")
    world.turn("t1")
    ended, stages = threading.Event(), list[str]()
    others, settle = list[str](), move.settle

    def settles(*args: Any, **how: Any) -> Any:
        """Somebody has written to the thread just now. For a moment it looks as if it stayed, and then it is tried again."""
        try:
            return settle(*args, **how)
        except move_there.No:
            assert _stage(world) == "stayed"
            try:
                _in_another(lambda: move.begin(world.config, "b", "t1", []))
                others.append("begins a second move")
            except move.Taken as taken:
                others.append(str(taken))
            raise

    def speaks() -> None:
        if not others:
            world.turn("t1")
            threading.Timer(1, world.turn, ("t1", "completed")).start()

    world.patch.setattr(move, "settle", settles)
    world.before = speaks
    leave, looked = move.leave, threading.Event()

    def leaves(*args: Any, **how: Any) -> Any:
        """It is there, and has not taken the thread over yet."""
        assert looked.wait(20)
        return leave(*args, **how)

    world.patch.setattr(move, "leave", leaves)

    def apart(command_: Sequence[str], *_: object) -> bool:
        def background() -> None:
            time.sleep(0.5)
            assert command.run(command_[4:]) == 0
            ended.set()

        threading.Thread(target=background).start()
        (shown,) = _in_another(lambda: move.bring_to_an_end(world.config))
        stages.append(shown["stage"])
        return True

    world.patch.setattr(move, "_apart", apart)
    assert command.run(["thread", "--to", "b"]) == 0
    # From now on only the background is at it, and it waits for the turn to end.
    (shown,) = _in_another(lambda: move.bring_to_an_end(world.config))
    stages.append(shown["stage"])
    looked.set()
    world.turn("t1", "completed")
    assert ended.wait(30)
    assert stages == ["asked", "asked"]
    assert others == ["This thread is already being moved."]
    assert move.records(world.config)[-1]["stage"] == "done"


def _in_another(work: Callable[[], Any]) -> Any:
    """Somebody else does this at the same time. Never from inside of itself: with a lock missing in the code each would
    start the next one, until the machine has no thread left."""
    assert not threading.current_thread().name.startswith("beside"), "it is not alone"
    with ThreadPoolExecutor(1, "beside") as pool:
        return pool.submit(work).result(30)


def test_what_somebody_has_done_since_the_look_began_counts(world: World) -> None:
    folder = world.thread(world.project("shop", "api"))
    test_move._commit_all(folder / "api")  # pyright: ignore[reportPrivateUsage]
    record = move.begin(world.config, "b", "t1", [])
    before = move.records(world.config)
    move.card(world.config, record)

    def as_it_was(_: object) -> list[move.Record]:
        return before

    with world.patch.context() as patch:
        patch.setattr(move, "records", as_it_was)
        (shown,) = move.bring_to_an_end(world.config)
    assert before[-1]["stage"] == "asked"
    assert shown["stage"] == _stage(world) == "card"


def test_a_background_that_never_begins_keeps_the_thread_here(world: World) -> None:
    world.thread(world.project("shop", "api"))
    world.patch.setenv("T3CODE_THREAD_ID", "t1")
    world.patch.setattr(move, "_HANDS_S", 0.3)

    def apart(*_: object) -> bool:
        return True

    world.patch.setattr(move, "_apart", apart)
    assert command.run(["thread", "--to", "b"]) == 1
    record = move.records(world.config)[-1]
    assert record["stage"] == "stayed" and "no service manager" in record["why"]


def test_a_move_whose_command_was_ended_was_cut_off_at_once(world: World) -> None:
    world.thread(world.project("shop", "api"))
    record = move.begin(world.config, "b", "t1", [])
    (shown,) = move.bring_to_an_end(world.config)
    assert shown["stage"] == "stayed" and shown["move"] == record["move"]
    assert shown["why"] == "It was cut off before anything was sent."


# --- by itself -----------------------------------------------------------------------------------------------------------


def _soon(world: World) -> None:
    world.patch.setattr(move_rest, "LOOK_S", 0.02)
    world.patch.setattr(move_rest, "_FIRST_S", 0.05)
    world.patch.setattr(move_rest, "_LAST_S", 0.05)


@contextmanager
def _looks(world: World) -> Generator[threading.Thread]:
    """The look of this machine, as it runs in the background, but for its alarm."""
    world.patch.setattr(neighbours_look, "quietly", _nothing)
    world.patch.setattr(signal, "alarm", _nothing)
    world.patch.setattr(neighbours_look, "STAYS_S", 0.2)
    world.patch.setattr(neighbours_look, "PAUSE", 0)
    world.patch.setattr(neighbours_meet, "_others", _nothing)
    look = threading.Thread(target=neighbours_look.reader)
    look.start()
    try:
        yield look
    finally:
        world.patch.setattr(neighbours_look, "LIFE_S", 0)
        look.join(30)
        assert not look.is_alive()


def _until(what: Callable[[], object], seconds: float = 20) -> bool:
    until = time.monotonic() + seconds
    while not what():
        if time.monotonic() > until:
            return False
        time.sleep(0.02)
    return True


def _stage(world: World) -> str:
    return str(move.records(world.config)[-1]["stage"])


def test_what_did_not_arrive_goes_there_by_itself(world: World) -> None:
    _ready(world)
    _soon(world)
    back = _away(world, "arrive")
    assert command.run(["thread", "--thread", "t1", "--to", "b"]) == 1
    _delete(world)
    with _looks(world) as look:
        # It stays, although nobody edits anything here.
        time.sleep(1)
        assert look.is_alive() and _stage(world) == "gone"
        back()
        assert _until(lambda: _stage(world) == "done")
        # And then it ends as ever.
        assert _until(lambda: not look.is_alive())
    assert move.records(world.config)[-1]["arrived"]


def test_a_click_is_seen_by_itself(world: World) -> None:
    folder = world.thread(world.project("shop", "api"))
    test_move._commit_all(folder / "api")  # pyright: ignore[reportPrivateUsage]
    _soon(world)
    record = move.card(world.config, move.begin(world.config, "b", "t1", []))
    real, brings = move.ask, move.bring_to_an_end
    asked, looks = list[str](), list[str]()

    def counted(name: str, machine: Any, job: Any, *more: Any, **how: Any) -> Any:
        asked.append(job["do"])
        return real(name, machine, job, *more, **how)

    def looked(*args: Any, **how: Any) -> Any:
        looks.append("look")
        return brings(*args, **how)

    world.patch.setattr(move, "ask", counted)
    world.patch.setattr(move, "bring_to_an_end", looked)
    with _looks(world):
        # Once at the beginning, and once more because somebody has said something.
        assert _until(lambda: len(looks) == 1)
        time.sleep(0.3)
        assert len(looks) == 1
        world.say("t1", "One thing more", "user")
        assert _until(lambda: len(looks) == 2)
        time.sleep(0.3)
        assert len(looks) == 2 and not asked, "nobody else is asked before a click"
        test_move._click(world, record["project_id"])  # pyright: ignore[reportPrivateUsage]
        assert _until(lambda: _stage(world) == "done")
    assert asked == ["arrive"]


def _brings_news(world: World) -> None:
    """Each look here finds something new, so that the other machines are to be told."""

    def look(*_: object, **__: object) -> None:
        with neighbours.writing(world.config.state) as db:
            neighbours_list.keep(db, time.time(), news=time.monotonic_ns())

    world.patch.setattr(neighbours_look, "look", look)


def _met(world: World, talk: Callable[[], None]) -> None:
    """There is one other machine, `c`, and this is what happens when they meet."""

    def others(_: object) -> dict[str, Any]:
        return {"c": {}}

    def talked(*_: object) -> tuple[dict[str, Any], bool]:
        talk()
        return {"id": "c", "rest": 0.0, "problem": ""}, False

    world.patch.setattr(neighbours_meet, "_others", others)
    world.patch.setattr(neighbours_meet.Teller, "_talk", talked)


def test_neighbours_go_on_while_a_move_waits_for_a_machine_that_says_nothing(
    world: World,
) -> None:
    _ready(world)
    _soon(world)
    back = _away(world, "arrive")
    assert command.run(["thread", "--thread", "t1", "--to", "b"]) == 1
    waits, goes_on, met = threading.Event(), threading.Event(), list[int]()
    real = move.ask

    def silent(name: str, machine: Any, job: Any, *more: Any, **how: Any) -> Any:
        """It takes the line, and then nothing comes."""
        waits.set()
        assert goes_on.wait(60)
        return real(name, machine, job, *more, **how)

    world.patch.setattr(move, "ask", silent)
    _brings_news(world)
    with _looks(world):
        _met(world, lambda: met.append(1))
        assert waits.wait(20)
        for _ in range(3):
            before = len(met)
            neighbours.notes(world.config.state, str(world.config.home))
            assert _until(lambda before=before: len(met) > before)
        assert _stage(world) == "gone" and not goes_on.is_set()
        back()
        goes_on.set()
        assert _until(lambda: _stage(world) == "done")


def test_a_move_goes_on_while_the_neighbours_wait_for_a_machine_that_says_nothing(
    world: World,
) -> None:
    _ready(world)
    _soon(world)
    back = _away(world, "arrive")
    assert command.run(["thread", "--thread", "t1", "--to", "b"]) == 1
    waits, goes_on = threading.Event(), threading.Event()

    def silent() -> None:
        waits.set()
        assert goes_on.wait(60)

    _brings_news(world)
    with _looks(world):
        _met(world, silent)
        neighbours.notes(world.config.state, str(world.config.home))
        assert waits.wait(20) and _stage(world) == "gone"
        back()
        assert _until(lambda: _stage(world) == "done")
        assert not goes_on.is_set(), "they still wait"
        goes_on.set()


@pytest.mark.parametrize("another", [False, True])
def test_a_look_that_ends_does_not_wait_for_a_move_and_the_next_one_begins(
    world: World, another: bool
) -> None:
    """After ten minutes, or once another version is there. Otherwise this machine would hear and say nothing meanwhile."""

    def exchanged() -> bool:
        return another

    _ready(world)
    _soon(world)
    back = _away(world, "arrive")
    assert command.run(["thread", "--thread", "t1", "--to", "b"]) == 1
    waits, goes_on, tries = threading.Event(), threading.Event(), list[int]()
    looked, began = threading.Event(), threading.Event()
    real = move.ask

    def silent(name: str, machine: Any, job: Any, *more: Any, **how: Any) -> Any:
        tries.append(1)
        waits.set()
        assert goes_on.wait(60)
        return real(name, machine, job, *more, **how)

    def look(*_: object, **__: object) -> None:
        looked.set()

    world.patch.setattr(move, "ask", silent)
    with _looks(world) as first:
        assert waits.wait(20)
        world.patch.setattr(neighbours, "begin", began.set)
        with world.patch.context() as patch:
            if another:
                patch.setattr(neighbours_look, "exchanged", exchanged)
            else:
                patch.setattr(neighbours_look, "LIFE_S", 0)
            assert began.wait(20) and first.is_alive(), "it ends only its step"
        world.patch.setattr(neighbours_look, "look", look)
        neighbours.notes(world.config.state, str(world.config.home))
        with _looks(world):
            assert looked.wait(20)
            time.sleep(0.5)
            assert tries == [1] and _stage(world) == "gone", "it is taken"
            back()
            goes_on.set()
            assert _until(lambda: _stage(world) == "done")
    assert tries == [1]


def test_every_command_has_the_look_go_on_if_there_is_something(world: World) -> None:
    began: list[int] = []
    world.patch.setattr(neighbours, "begin", lambda: began.append(1))
    _ready(world)
    assert command.run([]) == 0 and not began
    back = _away(world, "arrive")
    assert command.run(["thread", "--thread", "t1", "--to", "b"]) == 1
    assert began == [1]
    # One is enough as long as it is there.
    move_rest.begin(world.config)
    assert began == [1]
    neighbours.leaves(world.config.state)
    world.patch.setenv("HARNESS_RADAR", "0")
    move_rest.begin(world.config)
    assert began == [1]
    back()
    world.patch.delenv("HARNESS_RADAR")
    assert command.run([]) == 0 and began == [1]


@pytest.mark.parametrize(
    ("row", "open_"),
    [
        ({"stage": "card"}, True),
        ({"stage": "gone"}, True),
        ({"stage": "stayed"}, False),
        ({"stage": "asked"}, False),
        ({"stage": "done"}, False),
        ({"stage": "done", "words": "b can't be reached"}, True),
        ({"stage": "done", "owes": "b"}, True),
        ({"stage": "done", "untold": "b can't be reached"}, True),
        ({"stage": "done", "untold": "it was deleted"}, False),
        ({"stage": "gone", "at": 8 * 86_400}, False),
        ({"stage": "done", "untold": "x", "at": 2 * 86_400}, False),
        # A lead that nobody could tell is no reason to give up the rest earlier.
        ({"stage": "done", "untold": "x", "words": "y", "at": 2 * 86_400}, True),
        ({"stage": "done", "untold": "x", "owes": "b", "at": 2 * 86_400}, True),
        ({"stage": "done", "untold": "x", "owes": "b", "at": 8 * 86_400}, False),
    ],
)
def test_what_is_open(tmp_path: Path, row: dict[str, Any], open_: bool) -> None:
    now = time.time()
    (tmp_path / "moves").mkdir()
    (tmp_path / "moves/broken.json").write_text("{")
    file = tmp_path / "moves/a.json"
    row |= {"at": now - row.get("at", 0), "move": "a", "thread": "t1"}
    file.write_text(json.dumps(row))
    assert bool(move_rest.unfinished(tmp_path, now)) == open_


def test_a_look_that_ends_begins_no_other_move(world: World) -> None:
    config, asked = world.config, list[Sequence[str]]()
    waits, goes_on = threading.Event(), threading.Event()

    def slowly(_: object, threads: Sequence[str]) -> None:
        asked.append(threads)
        waits.set()
        assert goes_on.wait(20)

    world.patch.setattr(move, "bring_to_an_end", slowly)
    folder = config.state / "moves"
    folder.mkdir(parents=True, exist_ok=True)
    for name in "xy":
        one = {"move": name, "stage": "gone", "thread": name, "at": time.time()}
        (folder / f"{name}.json").write_text(json.dumps(one))
    rest = move_rest.Rest(config)
    rest.goes()
    assert waits.wait(20)
    ends = threading.Thread(target=rest.ends)
    ends.start()
    time.sleep(0.2)
    goes_on.set()
    ends.join(20)
    assert len(asked) == 1 and not ends.is_alive()


def test_a_thread_that_is_deleted_before_anybody_clicks_is_no_move_any_more(
    world: World,
) -> None:
    folder = world.thread(world.project("shop", "api"))
    test_move._commit_all(folder / "api")  # pyright: ignore[reportPrivateUsage]
    _soon(world)
    move.card(world.config, move.begin(world.config, "b", "t1", []))
    asked = list[str]()
    real = move.ask

    def counted(name: str, machine: Any, job: Any, *more: Any, **how: Any) -> Any:
        asked.append(job["do"])
        return real(name, machine, job, *more, **how)

    world.patch.setattr(move, "ask", counted)
    with _looks(world) as look:
        time.sleep(0.3)
        assert _stage(world) == "card"
        _delete(world)
        assert _until(lambda: _stage(world) == "stayed")
        assert _until(lambda: not look.is_alive())
    assert asked == ["undo"], "what was made ready over there is taken back"
    why = move.records(world.config)[-1]["why"]
    assert why == "It was deleted here before it had gone."


def test_a_machine_that_is_away_is_asked_less_and_less_often(tmp_path: Path) -> None:
    again = cast(Any, move_rest)._again
    tried, now = tmp_path / "tried", time.time()
    assert again(tried, now)
    tried.touch()
    for age, seconds, goes in (0, 29, False), (0, 31, True), (90_000, 599, False), (90_000, 601, True):  # fmt: skip
        os.utime(tried, (now - seconds, now - seconds))
        assert again(tried, now - age) is goes


def test_a_slow_no_counts_from_its_end_and_a_card_asks_no_machine_that_is_away(
    world: World,
) -> None:
    config, asked = world.config, list[Sequence[str]]()

    def slowly(_: object, threads: Sequence[str]) -> None:
        asked.append(threads)
        time.sleep(0.3 if "away" in threads else 0)

    def not_yet(_: str) -> bool:
        return False

    def many(_: str) -> int:
        return next(said)

    said = iter((1, 1, 2, 2))
    world.patch.setattr(move, "bring_to_an_end", slowly)
    world.patch.setattr(move, "decided", not_yet)
    world.patch.setattr(move, "said_in", many)
    world.patch.setattr(move_rest, "_FIRST_S", 0.2)
    (config.state / "moves").mkdir(parents=True, exist_ok=True)
    rest = cast(Any, move_rest.Rest(config))
    now = time.time()
    both = [
        {"stage": "card", "thread": "card", "at": now},
        {"stage": "gone", "thread": "away", "at": now},
    ]
    rest._goes(both)
    assert asked == [["card"], ["away"]]
    rest._goes(both)
    assert len(asked) == 2, "it has only just said no"
    rest._goes(both)
    assert asked[2:] == [["card"]], "somebody has said something in the other thread"
    time.sleep(0.25)
    rest._goes(both)
    assert asked[3:] == [["away"]]
    rest.ends()
