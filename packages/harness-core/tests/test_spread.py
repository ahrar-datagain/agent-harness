"""One set of tests on several machines, with one verdict. Both machines here are this one, each with a folder of its own."""

import json
import os
import sys
import threading
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from harness_core import content, parts, spread, trip
from harness_core.run_service import GIB, Outcome, Size, Stop, nothing

from .test_trip import PYTEST, ROOM, World, put_tests, wait_for, when, world

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Runs need systemd.")
__all__ = ["world"]  # The fixture.


def go(world: World, count: int, how: str = "whole", **more: Any) -> spread.Spread:
    """`here` and `far`. The line to `far` breaks as the relay of the trip's tests is told."""
    relay = (sys.executable, "-I", str(world.base / "relay.py"))
    line = (*relay, str(world.cut), how, "0")
    machines = {
        "here": trip.Machine(("sh", "-c"), sys.executable, world.uv, str(world.there)),
        "far": trip.Machine(line, sys.executable, world.uv, str(world.base / "home/far")),
    }  # fmt: skip
    trips = partial(
        trip.travel,
        repo=world.repo,
        tree=content.tree_of(world.repo, "HEAD"),
        argv=["sh", "-c", f'exec {PYTEST} "$@" # {world.mark}'],
        **{
            "size": Size(1, GIB // 4, 0),
            "purpose": "check",
            "limit": 60,
            "wait": 60,
            "tests": True,
            "count": count,
            **more,
        },
    )

    def tell(name: str, reason: str) -> None:
        world.heard.append(f"{name} {reason}")

    return spread.travel(machines, trips, may=machines.__getitem__, stop=world.stop, tell=tell)  # fmt: skip


def left(world: World) -> list[str]:
    far = world.base / "home/far"
    return [p.name for at in (world.there, far) for p in at.glob("trip-*")]


SLOW = "import time\ndef test_1(): time.sleep(1.5)\ndef test_2(): pass\n"


def test_two_machines_run_one_set_and_each_test_once(world: World) -> None:
    # Room for four, so that both machines are at work at the same time.
    settings = world.base / "home/.config/agent-harness/host.toml"
    settings.write_text(ROOM.replace("cores = 2", "cores = 4"))
    ran = world.base / "ran"
    put_tests(
        world,
        **{
            name: SLOW + f"def test_3(): open({str(ran)!r}, 'a').write('{name}')\n"
            for name in "abcdef"
        },
    )
    heard = list[parts.Gathered]()
    done = go(world, 6, heard=heard.append)
    # Each time as it stood then. What the machines still write into would change while somebody reads it.
    assert {len(one.ends) for one in heard} >= {0, 6}
    seen, how = done.arrival.tests, done.arrival.outcome
    assert (how.outcome, how.exit_code, how.ended, how.removed) == ("finished", 0, True, True)  # fmt: skip
    assert seen is not None and (seen["passed"], seen["wrong"]) == (18, [])
    assert sorted(ran.read_text()) == [*"abcdef"]
    both = done.ran["here"] + done.ran["far"]
    assert sorted(both) == [1, 2, 3, 4, 5, 6] and done.ran["here"] and done.ran["far"]
    assert {row["part"]: row["on"] for row in seen["parts"]} == {
        n: name for name, ran in done.ran.items() for n in ran
    }
    assert not left(world)


def test_a_machine_that_goes_away_gives_its_parts_back(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It was in the middle of one. The other machine runs that again, and the verdict is whole."""
    monkeypatch.setattr(spread, "_ALONE_S", 1.0)
    begun = world.base / "begun"
    # The first run of it takes long. By then the line breaks.
    slow = f"""
import pathlib, time
def test_1():
    seen = pathlib.Path({str(begun)!r} + str(pathlib.Path.cwd().parent.parent.name))
    if seen.name.endswith("far"):
        seen.touch()
        time.sleep(40)
"""
    put_tests(world, a=slow, b=slow, c=slow, d=slow)
    breaker = when(Path(f"{begun}far").exists, world.cut.touch)
    done = go(world, 4)
    breaker.join()
    seen, how = done.arrival.tests, done.arrival.outcome
    assert seen is not None and (how.outcome, how.exit_code) == ("finished", 0)
    assert (seen["passed"], seen["wrong"], done.ran["far"]) == (4, [], [])
    assert done.ends["far"].outcome == "lost" and done.ran["here"] == [1, 2, 3, 4]
    # The parts that were at work there are told, and nobody has heard that its folder is gone.
    assert done.broke["far"] and not done.broke["here"] and not how.removed
    wait_for(lambda: not left(world))


def test_a_machine_with_other_tests_ends_while_the_others_are_at_work(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """There will never be a part for it. So it keeps no place, and asks for none again and again."""
    asked, told = list[str](), list[str]()
    ask, take, travel = parts.Share.next, parts.Share.take, trip.travel

    def counted(share: parts.Share) -> int:
        asked.append(share.name)
        return ask(share)

    def taken(share: parts.Share, said: Any) -> None:
        if "part" in said:
            told.append(share.name)
        elif share.name == "here":
            told.append("plan")
        else:
            wait_for(lambda: "plan" in told)
        take(share, said)

    def noted(machine: trip.Machine, **more: Any) -> trip.Arrival:
        done = travel(machine, **more)
        told.append(f"{more['shared'].name} is over")
        return done

    monkeypatch.setattr(parts.Share, "next", counted)
    monkeypatch.setattr(parts.Share, "take", taken)
    monkeypatch.setattr(trip, "travel", noted)
    more = "import pathlib\nif 'far' in pathlib.Path.cwd().parts:\n    def test_3(): pass\n"
    files = dict.fromkeys("abcde", "import time\ndef test_1(): time.sleep(2)\n")
    put_tests(world, **files | {"a": files["a"] + more})
    done = go(world, 5)
    seen, how = done.arrival.tests, done.arrival.outcome
    assert (how.outcome, how.reason) == ("incomplete", "tests") and seen is not None
    assert seen["rest"] == ["test_a.py::test_3"] and seen["passed"] == 5
    assert done.ends["far"].reason == spread.OTHER_TESTS and done.ran["far"] == []
    assert asked.count("far") <= 1
    assert told.index("far is over") < len(told) - 1 - told[::-1].index("here")


def test_nobody_waits_for_a_machine_without_room(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It says so itself, whoever asks. And one that is busy is let go as soon as all is done."""
    settings = world.base / "home/.config/agent-harness/host.toml"
    settings.write_text(ROOM.replace("end = true", "shared_sets = false\nend = true"))
    put_tests(world, a="def test_1(): pass\n")
    done = go(world, 1)
    assert done.arrival.outcome.reason == "room_not_for_shared_sets"
    assert not done.arrival.tests and done.ran == {"here": [], "far": []}
    settings.write_text(ROOM)
    busy, let_go = trip.travel, list[bool]()

    def slow_to_come(machine: trip.Machine, **more: Any) -> trip.Arrival:
        if machine.reach[0] != "sh":
            let_go.append(more["stop"].wait(50))
        return busy(machine, **more)

    monkeypatch.setattr(trip, "travel", slow_to_come)
    start = time.monotonic()
    done = go(world, 1)
    assert done.arrival.outcome.exit_code == 0 and time.monotonic() - start < 30
    assert done.ends["far"] == nothing("cancelled", spread.NOT_NEEDED)
    wait_for(lambda: let_go == [True] and not left(world), 20)


# --- who gets which part ----------------------------------------------------------------------------------------------

END = Outcome("finished", 0, ended=True, looked=True).to_dict()


def lines(*rows: tuple[str, str]) -> str:
    return "".join(json.dumps([*row]) + "\n" for row in rows)


def plan(*names: str) -> dict[str, Any]:
    found = lines(*(("found", name) for name in names), ("over", ""))
    return {"parts": [[name] for name in names], "found": found, "outcome": END}


def part(number: int, name: str, **end: Any) -> dict[str, Any]:
    said = (("with", "python 3.15.2"), ("found", name), ("passed", name), ("over", ""))
    never = end.get("exit_code", 0) is None
    rows = "" if never else lines(*said)
    return {"part": number, "outcome": END | end, "rows": rows, "changed": []}


LOST = Outcome("lost", reason="connection_closed")
NEVER = {"outcome": "not_started", "exit_code": None, "reason": "x", "looked": False}


def test_a_part_is_given_once_and_only_its_machine_says_how_it_went() -> None:
    queue = parts.Queue()
    a, b = parts.Share(queue, "a"), parts.Share(queue, "b")
    assert a.next() == 0  # Before its plan nobody gets one.
    for one in (a, b):
        one.take(plan("x", "y"))
        with pytest.raises(ValueError):
            one.take(plan("x", "y"))
    assert (a.next(), b.next(), a.next()) == (1, 2, 0)
    for wrong in (part(1, "x"), part(3, "x"), {}):
        with pytest.raises(ValueError):
            b.take(wrong)
    with pytest.raises(ValueError):
        a.take(part(1, "x", **NEVER) | {"rows": lines(("passed", "x"))})
    a.take(part(1, "x"))
    # Once it has ended, it cannot be said to have never begun either. Somebody else would get it then.
    for again in (part(1, "x"), part(1, "x", **NEVER)):
        with pytest.raises(ValueError):
            a.take(again)
    assert not queue.all_in.is_set() and not queue.left
    b.take(part(2, "y"))
    assert queue.all_in.is_set() and queue.shown.judge()["wrong"] == []


@pytest.mark.parametrize("how", ["never began", "gone"])
def test_a_part_that_comes_back_goes_to_whoever_asks_next(how: str) -> None:
    queue, woken = parts.Queue(), list[str]()
    a, b = parts.Share(queue, "a"), parts.Share(queue, "b")
    queue.more.append(lambda: woken.append("b"))
    for one in (a, b):
        one.take(plan("x", "y"))
    assert (a.next(), b.next(), b.next()) == (1, 2, 0) and not woken
    if how == "gone":
        queue.gone("a", LOST)
    else:
        a.take(part(1, "x", **NEVER))
    assert woken == ["b"] and b.next() == 1
    with pytest.raises(ValueError):
        a.take(part(1, "x"))
    for number, name in ((1, "x"), (2, "y")):
        b.take(part(number, name))
    queue.gone("b", LOST)
    assert queue.broke == ([(1, "a", LOST)] if how == "gone" else [])
    seen = queue.shown.judge()
    assert (seen["passed"], seen["wrong"]) == (2, []) and woken == ["b"]


def test_the_set_is_over_when_its_last_part_is_given_up() -> None:
    """Nothing comes after that. So whoever waits for a part that comes back has to hear it now."""
    queue, woken = parts.Queue(), list[int]()
    a, b, c = (parts.Share(queue, name) for name in "abc")
    queue.more.append(lambda: woken.append(1))
    for one in (a, b, c):
        one.take(plan("x", "y"))
    assert (a.next(), b.next(), c.next()) == (1, 2, 0)
    queue.gone("a", LOST)
    assert c.next() == 1 and woken == [1]
    b.take(part(2, "y"))
    assert not queue.all_in.is_set()
    queue.gone("c", LOST)
    assert queue.all_in.is_set() and woken == [1] and b.next() == 0
    assert queue.shown.end().outcome == "lost"


def fake(plans: dict[str, dict[str, Any]], late: str = "") -> Callable[..., trip.Arrival]:  # fmt: skip
    """Machines that have run each part as soon as they get it. `late` has its plan when the others have theirs."""
    ready = threading.Barrier(len(plans))

    def go(machine: trip.Machine, *, shared: parts.Share, stop: Any, **_: Any) -> trip.Arrival:  # fmt: skip
        if shared.name == late:
            ready.wait(5)
        shared.take(plans[shared.name])
        if shared.name != late:
            ready.wait(5)
            time.sleep(0.2)
        while number := shared.next():
            shared.take(part(number, plans[shared.name]["parts"][number - 1][0]))
        return trip.Arrival(Outcome("finished", 0, ended=True, looked=True, removed=True))  # fmt: skip

    return go


def share_out(plans: dict[str, dict[str, Any]], late: str) -> spread.Spread:
    machines = {name: trip.Machine((), "", "", "") for name in plans}

    def tell(_name: str, _reason: str) -> None: ...

    return spread.travel(machines, fake(plans, late), may=machines.__getitem__, stop=Stop(), tell=tell)  # fmt: skip


@pytest.mark.parametrize("late", ["a", "b"])
def test_a_test_that_only_one_machine_finds_is_missed_whoever_was_first(
    late: str,
) -> None:
    """Otherwise a machine that lacks a program and finds fewer tests would decide what a green run has seen."""
    done = share_out({"a": plan("x", "y"), "b": plan("x")}, late)
    how, seen = done.arrival.outcome, done.arrival.tests
    assert seen is not None
    if late == "b":
        # All tests have run. That one machine found fewer is said, and it got no part.
        assert (how.outcome, how.exit_code, seen["passed"]) == ("finished", 0, 2)
    else:
        assert (how.outcome, how.reason) == ("incomplete", "tests")
        assert seen["wrong"] == [("no result", "y")]
    assert done.ends[late].reason == spread.OTHER_TESTS and done.ran[late] == []


def test_a_machine_that_finds_nothing_decides_nothing() -> None:
    nobody = plan() | {"found": "", "outcome": END | {"exit_code": 2}}
    done = share_out({"a": nobody, "b": plan("x")}, "b")
    assert done.arrival.outcome.exit_code == 0 and done.ran == {"a": [], "b": [1]}


def test_nobody_has_passed_without_a_test() -> None:
    """A command can return 0 although it has looked for nothing."""
    nobody = plan() | {"found": ""}
    done = share_out({"a": nobody, "b": nobody}, "b")
    how = done.arrival.outcome
    assert (how.outcome, how.reason) == ("incomplete", "not_all_found")
    assert done.arrival.tests and done.arrival.tests["tests"] == 0
    assert {end.reason for end in done.ends.values()} == {"not_all_found"}


@pytest.mark.parametrize(
    ("said", "why"),
    [
        ([trip.NOT_SHARED, "cores"], ("no_room", "cores")),
        (["", "cores"], ("incomplete", "not_all_found")),
        ([trip.NOT_SHARED], ("not_started", trip.NOT_SHARED)),
    ],
)
def test_the_whole_says_why_nobody_came_to_the_tests(
    said: list[str], why: tuple[str, str]
) -> None:
    """Never that it passed, and not first of all that a machine takes no part which never does."""
    ends = [
        Outcome("finished", 0, ended=True, looked=True, removed=True)
        if not reason
        else nothing("no_room" if reason == "cores" else "not_started", reason)
        for reason in said
    ]

    def go(machine: trip.Machine, **_: Any) -> trip.Arrival:
        return trip.Arrival(ends[int(machine.python)])

    machines = {f"m{n}": trip.Machine((), str(n), "", "") for n in range(len(said))}

    def tell(_name: str, _reason: str) -> None: ...

    done = spread.travel(machines, go, may=machines.__getitem__, stop=Stop(), tell=tell)
    assert (done.arrival.outcome.outcome, done.arrival.outcome.reason) == why


def test_a_part_that_takes_its_machine_down_is_given_again_only_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Otherwise one test would end every machine, one after the other, and the rest would have none left."""
    gone = parts.Queue.gone

    def slowly(queue: parts.Queue, name: str, end: Outcome) -> None:
        lost = queue.open(name)
        gone(queue, name, end)
        if lost:
            # The set can be over now, and somebody already reads how each machine ended.
            time.sleep(0.5)

    monkeypatch.setattr(parts.Queue, "gone", slowly)
    turn, given = threading.Condition(), list[tuple[str, int]]()

    def go(_machine: trip.Machine, *, shared: parts.Share, stop: Stop, **_: Any) -> trip.Arrival:  # fmt: skip
        shared.take(plan("bad", "x", "y"))
        while not shared.queue.all_in.is_set() and not stop.is_set():
            with turn:
                # One at a time, and the bad one goes to each that has not had it, as long as it is there.
                number = shared.next()
                if number:
                    given.append((shared.name, number))
                if number == 1:
                    return trip.Arrival(Outcome("lost", ended=True, reason="connection_closed"))  # fmt: skip
                if number:
                    shared.take(part(number, ("bad", "x", "y")[number - 1]))
            time.sleep(0.01)
        return trip.Arrival(Outcome("finished", 0, ended=True, looked=True, removed=True))  # fmt: skip

    machines = {name: trip.Machine((), "", "", "") for name in "abc"}

    def tell(_name: str, _reason: str) -> None: ...

    done = spread.travel(machines, go, may=machines.__getitem__, stop=Stop(), tell=tell)
    assert [number for _, number in given].count(1) == 2
    assert sorted(done.broke.values()) == [[], [1], [1]]
    assert {done.ends[name].outcome for name, at in done.broke.items() if at} == {"lost"}  # fmt: skip
    seen = done.arrival.tests
    assert seen is not None and [row["outcome"] for row in seen["parts"]] == ["lost", "finished", "finished"]  # fmt: skip
    assert (seen["passed"], seen["rest"]) == (2, ["bad"])
    assert done.arrival.outcome.outcome == "lost" and seen["wrong"] == [("no result", "bad")]  # fmt: skip


@pytest.mark.parametrize("stops", [False, True])
def test_a_part_that_broke_off_and_that_nobody_runs_again_is_not_untried(
    stops: bool,
) -> None:
    """It may have run in part. And when nobody is left who could take it, nobody waits."""
    stop, begun = Stop(), threading.Event()

    def go(_machine: trip.Machine, *, shared: parts.Share, **_: Any) -> trip.Arrival:
        shared.take(plan("x", "y"))
        if shared.name == "b":
            begun.wait(5)
            return trip.Arrival(nothing("no_room", "cores"))
        assert shared.next() == 1
        begun.set()
        if stops:
            stop.set()
        time.sleep(0.3)
        return trip.Arrival(Outcome("lost", reason="connection_closed"))

    machines = {name: trip.Machine((), "", "", "") for name in "ab"}

    def tell(_name: str, _reason: str) -> None: ...

    start = time.monotonic()
    done = spread.travel(machines, go, may=machines.__getitem__, stop=stop, tell=tell)
    assert time.monotonic() - start < 10
    assert done.arrival.tests is not None and done.broke == {"a": [1], "b": []}
    first, second = done.arrival.tests["parts"]
    worst = "cancelled" if stops else "lost"
    assert (first["outcome"], first["on"]) == (worst, "")
    assert second["outcome"] in ("cancelled", "no_room", "not_started")
    assert done.arrival.outcome.outcome == worst and not done.arrival.outcome.removed


def test_a_machine_that_ran_its_parts_and_is_not_heard_any_more_was_needed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(spread, "_LEAVE_S", 0.2)
    hang = threading.Event()
    run = fake({"a": plan("x")})

    def go(machine: trip.Machine, **more: Any) -> trip.Arrival:
        done = run(machine, **more)
        hang.wait(10)
        return done

    machines = {"a": trip.Machine((), "", "", "")}

    def tell(_name: str, _reason: str) -> None: ...

    done = spread.travel(machines, go, may=machines.__getitem__, stop=Stop(), tell=tell)
    hang.set()
    assert done.arrival.outcome.exit_code == 0 and not done.arrival.outcome.removed
    end = done.ends["a"]
    assert (end.outcome, end.reason, end.removed) == ("finished", spread.NOT_CLEARED, False)  # fmt: skip


def test_a_place_gets_its_part_when_it_has_room_and_waits_no_longer_than_the_set(
    tmp_path: Path,
) -> None:
    """The first answer comes too late, the third says that there is none now, and the fourth never gets room."""
    given, told, got = iter((1, 2, 0)), list[Any](), dict[str, Any]()
    let_go = list[bool]()

    def ask(slot: int) -> None:
        turn.hear(b"n", json.dumps([slot, next(given)]).encode())
        if slot == 3:
            turn.hear(b"m", b"")

    def place(name: str, argv: Any, *, env: dict[str, str], begun: Callable[[], None], **more: Any) -> Outcome:  # fmt: skip
        good = Outcome("finished", 0, ended=True, looked=True)
        assert argv[0] == "sh"
        if name == parts.FIND:
            Path(env["HARNESS_RESULTS"]).write_text(plan("x", "y")["found"])
            return good
        if name == "4":
            threading.Timer(0.2, turn.hear, (b"o", b"")).start()
            let_go.append(more["mine"].wait(5))
            return nothing("cancelled")
        begun()
        wait_for(more["names"].exists, 5)
        got[name] = json.loads(more["names"].read_text())
        return nothing("not_started", parts.LATE) if name == "1" else good

    turn = parts.Turn(ask)
    (tmp_path / "temp").mkdir()
    done = parts.run([], 2, own=tmp_path, temp=tmp_path / "temp", place=place, say=told.append, turn=turn)  # fmt: skip
    assert done.outcome == "finished"
    assert got == {"1": ["x"], "2": ["y"], "3": []} and let_go == [True]
    ends = sorted((row["part"], row["outcome"]["reason"]) for row in told[1:])
    assert ends == [(1, parts.LATE), (2, "")]


@pytest.mark.parametrize("message", [b"n{", b"n[7, 1]", b"n[1]"])
def test_an_answer_that_does_not_fit_ends_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, message: bytes
) -> None:
    """Otherwise whoever waits for a part there would wait for ever, and keep its place."""
    seen = dict[str, Any]()

    def run(*args: Any) -> Outcome:
        _, _, _, stop, trouble, turn = args
        got: list[int] = []
        asked = threading.Thread(target=lambda: got.append(turn.next(1)), daemon=True)
        asked.start()
        wait_for(stop.is_set, 10)
        asked.join(10)
        seen.update(trouble=trouble, got=got, over=turn.over.is_set())
        return nothing("cancelled")

    monkeypatch.setattr(trip, "_run", run)
    (source, sink), (_, away) = os.pipe(), os.pipe()
    line = trip.Line(source, away, Stop())
    job = json.dumps({"silence": 30, "shared": True}).encode()
    body = message[1:]
    os.write(sink, b"j" + len(job).to_bytes(4) + job)
    os.write(sink, message[:1] + len(body).to_bytes(4) + body)
    answer = trip._answer(line, tmp_path, threading.Event())  # pyright: ignore[reportPrivateUsage]
    line.close()
    assert answer["outcome"]["outcome"] == "cancelled"
    assert len(seen["trouble"]) == 1 and seen["got"] == [0] and seen["over"]
