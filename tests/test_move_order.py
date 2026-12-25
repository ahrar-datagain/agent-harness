"""What a move needs of the old entry in T3 once the thread has gone: nothing. A person may tidy up at any time.

T3 0.1.18 keeps the messages of a thread that has gone until somebody deletes its entry, and clears them then. What stays is
the row of the thread, and in it where the thread went. Tried on 25 December 2026 with a real move."""

import json
import os
import re
import threading
import time
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast

import pytest
from tests import test_move
from tests.test_move import World

from harness_cli import move as command
from harness_core import files, move, move_rest, neighbours_look, paths, t3_runs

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


def _away(world: World, what: str) -> Callable[[], None]:
    """The other machine can't be reached for this, until the answer is called."""
    real, away = move.ask, [True]

    def ask(name: str, machine: Any, job: Mapping[str, Any], *more: Any, **how: Any):
        if away and job["do"] == what and (what != "arrive" or "there" in job):
            raise move.Unreached(f"{name} can't be reached.")
        return real(name, machine, job, *more, **how)

    world.patch.setattr(move, "ask", ask)
    return away.clear


def _ready(world: World) -> None:
    folder = world.thread(world.project("shop", "api"))
    test_move._led(world)  # pyright: ignore[reportPrivateUsage]
    world.say("t1", "Do it", "user")
    world.say("t1", "I have found it.")
    (folder / "PLAN.md").write_text("lies beside the repositories")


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


@pytest.mark.parametrize("way", WAYS)
def test_nothing_is_read_of_a_thread_after_it_has_gone(world: World, way: str) -> None:
    """But for the one thing that T3 keeps for good: where it went."""
    _ready(world)
    asked: list[str] = []
    real = t3_runs.table_reader

    @contextmanager
    def heard(*args: Any, **how: Any) -> Generator[Any]:
        with real(*args, **how) as db:
            db.set_trace_callback(
                lambda sql: asked.append(sql) if _gone(world) else None
            )
            yield db

    world.patch.setattr(t3_runs, "table_reader", heard)
    record = _goes(world, way)
    assert record["stage"] == "done" and record["untold"] == ""
    about = [sql for sql in asked if re.search(r"""['"]t1['"]""", sql)]
    assert about, "the test hears nothing"
    where = cast(Any, move)._WHERE.replace("?", "'t1'")
    assert {" ".join(sql.split()) for sql in about} == {" ".join(where.split())}


@pytest.mark.parametrize("way", WAYS)
def test_a_move_is_completed_although_the_old_entry_was_deleted_at_once(
    world: World, way: str
) -> None:
    _ready(world)
    _tidies_up_at_once(world)
    record = _goes(world, way)
    assert world.ask("a", f"SELECT count(*) FROM {_T3}messages") == [(0,)]
    assert (record["stage"], record["untold"]) == ("done", "")
    there = Path(record["arrived"]["folder"])
    assert (there / "api/a.txt").read_text() == "one\nopen\n"
    assert (there / "PLAN.md").read_text() == "lies beside the repositories"
    ((to, news),) = test_move._sent(world)  # pyright: ignore[reportPrivateUsage]
    assert to == "lead" and record["there"] in news and "title of t1" in news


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
    assert shown["stage"] == "card" and not move.has_gone("t1")
    assert move.back(world.config, record["move"])["stage"] == "stayed"


# --- when the old entry may go -------------------------------------------------------------------------------------------


def test_the_command_says_when_the_old_entry_may_be_deleted(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    _ready(world)
    assert command.run(["thread", "--thread", "t1", "--to", "b"]) == 0
    yes = "Everything has arrived, so the old entry in T3 can be deleted."
    assert yes in capsys.readouterr().out.splitlines()
    assert command.run([]) == 0
    assert f"    {yes}" in capsys.readouterr().out.splitlines()


def test_the_command_says_what_did_not_arrive_yet(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    _ready(world)
    back = _away(world, "arrive")
    assert command.run(["thread", "--thread", "t1", "--to", "b"]) == 1
    no = "Do NOT delete the old entry in T3 yet. Not over there yet: its folder."
    assert no in capsys.readouterr().err
    back()
    assert command.run([]) == 0
    out = capsys.readouterr().out
    assert "Do NOT" not in out and "the old entry in T3 can be deleted." in out


def test_what_t3_leaves_in_the_old_entry_is_a_reason_to_keep_it(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    _ready(world)
    world.patch.setattr(move, "_MOST_BYTES", 22)
    world.say("t1", "Look", "user", attachments=[{"type": "image", "id": "x"}])
    assert command.run(["thread", "--thread", "t1", "--to", "b"]) == 0
    out = capsys.readouterr().out
    assert "can be deleted" not in out
    assert "1 older message(s) or 1 picture(s) or files, as they lie only there" in out


def test_the_list_of_the_owner_is_a_reason_to_wait() -> None:
    said = move.old_entry({"stage": "done", "words": "b can't be reached"})
    assert "Not over there yet: the list of what the owner has said." in said
    both = move.old_entry({"stage": "gone", "words": "nobody has tried yet"})
    assert "its folder and the list of what the owner has said." in both


# --- by itself -----------------------------------------------------------------------------------------------------------


def _soon(world: World) -> None:
    world.patch.setattr(move_rest, "LOOK_S", 0.02)
    world.patch.setattr(move_rest, "_FIRST_S", 0.05)
    world.patch.setattr(move_rest, "_LAST_S", 0.05)


def test_what_did_not_arrive_goes_there_by_itself(world: World) -> None:
    _ready(world)
    _soon(world)
    back = _away(world, "arrive")
    assert command.run(["thread", "--thread", "t1", "--to", "b"]) == 1
    _delete(world)
    threading.Timer(0.5, back).start()
    move_rest.stay(world.config)
    record = move.records(world.config)[-1]
    assert record["stage"] == "done" and record["arrived"]
    assert move_rest.unfinished(world.config.state, time.time()) == []


def test_a_click_is_seen_by_itself(world: World) -> None:
    folder = world.thread(world.project("shop", "api"))
    test_move._commit_all(folder / "api")  # pyright: ignore[reportPrivateUsage]
    _soon(world)
    record = move.card(world.config, move.begin(world.config, "b", "t1", []))
    real, asked = move.ask, list[str]()

    def counted(name: str, machine: Any, job: Any, *more: Any, **how: Any) -> Any:
        asked.append(job["do"])
        return real(name, machine, job, *more, **how)

    world.patch.setattr(move, "ask", counted)
    looks, brings, before = list[str](), move.bring_to_an_end, list[Any]()

    def looked(*args: Any, **how: Any) -> Any:
        looks.append("look")
        return brings(*args, **how)

    world.patch.setattr(move, "bring_to_an_end", looked)

    def click() -> None:
        # Once at the beginning, and once more because somebody has said something.
        until = time.monotonic() + 20
        while not looks and time.monotonic() < until:
            time.sleep(0.01)
        time.sleep(0.2)
        before.append(len(looks))
        world.say("t1", "One thing more", "user")
        while len(looks) < 2 and time.monotonic() < until:
            time.sleep(0.01)
        time.sleep(0.2)
        before.append((len(looks), [*asked]))
        test_move._click(world, record["project_id"])  # pyright: ignore[reportPrivateUsage]

    later = threading.Timer(0.5, click)
    later.start()
    move_rest.stay(world.config)
    later.join()
    assert move.records(world.config)[-1]["stage"] == "done" and asked == ["arrive"]
    assert before == [1, (2, [])], "nobody else is asked until somebody has clicked"


def _launcher(world: World) -> Path:
    """The installed harness, which only writes down how it was called."""
    file = world.config.home / ".local/bin/harness"
    file.parent.mkdir(parents=True)
    log = world.config.home / "called"
    file.write_text(f'#!/bin/sh\necho "$@" >> {log}\n')
    file.chmod(0o700)
    return log


def test_a_move_that_somebody_is_at_is_left_to_them(world: World) -> None:
    """Somebody writes to the thread in the last second, so T3 refuses, and the command waits and tries once more. Whoever
    goes on by itself has looked before that, and gets its turn only now."""
    world.thread(world.project("shop", "api"))
    _soon(world)
    tries, private = list[int](), cast(Any, move)
    alone, sends = private._alone, move.send

    def stage() -> str:
        return str(move.records(world.config)[-1]["stage"])

    @contextmanager
    def late(config: Any, record: Mapping[str, Any]) -> Generator[None]:
        until = time.monotonic() + 10
        while threading.current_thread() is beside and time.monotonic() < until:
            if tries and stage() == "asked":
                break
            time.sleep(0.01)
        with alone(config, record):
            yield

    def speaks() -> None:
        tries.append(1)
        if len(tries) == 1:
            world.turn("t1")
            threading.Timer(3, world.turn, ("t1", "completed")).start()

    def sent(*args: Any, **how: Any) -> None:
        sends(*args, **how)
        if not beside.ident:
            beside.start()
            # Time for its look.
            time.sleep(0.5)

    beside = threading.Thread(target=move_rest.stay, args=(world.config,))
    world.patch.setattr(move, "_alone", late)
    world.patch.setattr(move, "send", sent)
    world.before = speaks
    record = world.go()
    beside.join(30)
    assert record["stage"] == "done" and len(tries) == 2


def _no(*_: object) -> bool:
    return False


def test_every_command_leaves_somebody_who_goes_on_if_there_is_something(
    world: World,
) -> None:
    log = _launcher(world)
    world.patch.setattr(move_rest, "apart", _no)
    _ready(world)
    assert command.run([]) == 0
    back = _away(world, "arrive")
    assert command.run(["thread", "--thread", "t1", "--to", "b"]) == 1
    until = time.monotonic() + 20
    while not log.exists() and time.monotonic() < until:
        time.sleep(0.02)
    assert log.read_text() == "move stay\n"
    # One is enough.
    holds, over = threading.Event(), threading.Event()

    def another() -> None:
        with files.exclusive_lock(world.config.state / "moves/rest.lock"):
            holds.set()
            over.wait(20)

    thread = threading.Thread(target=another)
    thread.start()
    assert holds.wait(20)
    move_rest.begin(world.config)
    move_rest.stay(world.config)
    over.set()
    thread.join()
    back()
    move.bring_to_an_end(world.config)
    move_rest.begin(world.config)
    time.sleep(0.2)
    assert log.read_text() == "move stay\n"


def test_without_an_installed_harness_nothing_is_started(world: World) -> None:
    """As in a checkout, where the next `harness move` does it."""
    _ready(world)
    _away(world, "arrive")
    started: list[object] = []

    def apart(*args: object) -> bool:
        started.append(args)
        return True

    world.patch.setattr(move_rest, "apart", apart)
    assert command.run(["thread", "--thread", "t1", "--to", "b"]) == 1
    assert started == []
    _launcher(world)
    move_rest.begin(world.config)
    assert len(started) == 1


def test_the_look_that_agents_start_goes_on_with_a_move_too(world: World) -> None:
    """After a restart of the machine nobody else would."""
    began: list[Path] = []

    def begin(config: paths.HarnessPaths) -> None:
        began.append(config.state)

    def reads(_: object) -> bool:
        return False

    world.patch.setattr(move_rest, "begin", begin)
    world.patch.setattr(neighbours_look, "_reads", reads)
    world.patch.setattr(neighbours_look, "quietly", reads)
    neighbours_look.reader()
    assert began == [world.config.state]


def test_whoever_goes_on_begins_anew_with_the_installed_harness(world: World) -> None:
    _launcher(world)
    _ready(world)
    _soon(world)
    _away(world, "arrive")
    command.run(["thread", "--thread", "t1", "--to", "b"])
    world.patch.setattr(move_rest, "LIFE_S", 0.1)
    began: list[Any] = []

    def anew(*args: object) -> None:
        began.append(args)

    world.patch.setattr(os, "execv", anew)
    move_rest.stay(world.config)
    file = world.config.home / ".local/bin/harness"
    assert began == [(file, [str(file), "move", "stay"])]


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
    ],
)
def test_what_is_open(tmp_path: Path, row: dict[str, Any], open_: bool) -> None:
    now = time.time()
    (tmp_path / "moves").mkdir()
    (tmp_path / "moves/broken.json").write_text("{")
    file = tmp_path / "moves/a.json"
    file.write_text(json.dumps(row | {"at": now - row.get("at", 0)}))
    assert bool(move_rest.unfinished(tmp_path, now)) == open_


def test_a_machine_that_is_away_is_asked_less_and_less_often(tmp_path: Path) -> None:
    (tmp_path / "moves").mkdir()
    due = cast(Any, move_rest)._due
    now = time.time()
    young, old = {"stage": "gone", "at": now}, {"stage": "gone", "at": now - 90_000}
    assert due(tmp_path, [young], {}) and not due(tmp_path, [young], {})
    tried = tmp_path / "moves/rest.tried"
    for one, seconds, again in (young, 31, True), (old, 31, False), (old, 601, True):
        os.utime(tried, (now - seconds, now - seconds))
        assert due(tmp_path, [one], {}) is again
