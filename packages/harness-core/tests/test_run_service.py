"""What ends a run, tried with the real service manager of the user. No run of another room is ever touched."""

import json
import os
import select
import shutil
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any, get_args

import pytest

from harness_core import run_service
from harness_core.errors import HarnessError
from harness_core.room import Ceiling, Reading, obstacle
from harness_core.run_service import (
    GIB,
    Ask,
    Ending,
    Outcome,
    Run,
    Size,
    Step,
    Stop,
    UserServices,
    Work,
    exactly,
)

ONE = Size(1, GIB // 4, 0)
# What a test starts past our own code stays where the test is kept, too.
KEPT = f"--property=CPUAffinity={','.join(map(str, sorted(os.sched_getaffinity(0))))}"


def _manager() -> bool:
    if sys.platform != "linux":
        return False
    try:
        UserServices(Path("/nowhere")).runs()
    except HarnessError:
        return False
    return True


real = pytest.mark.skipif(not _manager(), reason="no user service manager answers here")


class World:
    """One room of its own in a throwaway folder, and the processes its tests leave on purpose."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.runs = folder / "runs"
        self.runs.mkdir(mode=0o700)
        self.services = UserServices(folder)
        self.mark = f"{os.getpid()}{time.monotonic_ns()}"

    def child(self, then: str = "time.sleep(60)", before: str = "pass") -> list[str]:
        """A command that leaves a second process in a session of its own."""
        inner = f"import signal,time\n{before}\ntime.sleep(90)  # {self.mark}"
        return [
            sys.executable,
            "-c",
            "import subprocess,sys,time\n"
            f"subprocess.Popen([sys.executable,'-c',{inner!r}],start_new_session=True)\n"
            f"time.sleep(.4)\n{then}  # {self.mark}",
        ]

    def left(self) -> int:
        found = 0
        for entry in Path("/proc").iterdir():
            if entry.name.isdigit():
                try:
                    found += self.mark.encode() in (entry / "cmdline").read_bytes()
                except OSError:
                    continue
        return found

    def step(self, argv: list[str], name: str = "command", **env: str) -> Step:
        return Step(name, argv, Path("/"), {"PATH": os.environ["PATH"], **env})

    def work(self, argv: list[str], limit: float = 30, **more: Any) -> Work:
        env = more.pop("env", {})
        return Work(self.step(argv, **env), limit, before_s=20, after_s=20, **more)

    def run(
        self,
        argv: list[str],
        *,
        size: Size = ONE,
        purpose: run_service.Purpose = "check",
        during: Callable[[run_service.Started, Stop], None] | None = None,
        **more: Any,
    ) -> Outcome:
        stop = Stop()
        work = self.work(argv, **more)
        ask = Ask(work, self.folder, size, purpose, label="a label")
        started = run_service.begin(self.services, self.runs, ask, stop)
        if during is not None:
            during(started, stop)
        return run_service.follow(self.services, self.runs, started, stop)


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    place = World(tmp_path)
    yield place
    names = [run.unit for run in place.services.runs()]
    for name in names:
        place.services.stop(name)
    place.services.forget(names)


def wait_for(check: Callable[[], bool], seconds: float = 20) -> float:
    start = time.monotonic()
    while not check():
        assert time.monotonic() - start < seconds, "nothing happened"
        time.sleep(0.05)
    return time.monotonic() - start


def swept(world: World) -> None:
    """Nobody is alive, and what the manager still lists as failed is cleared as the next run would do it."""
    wait_for(lambda: not any(run.alive for run in world.services.runs()))
    run_service.sweep(world.services, world.runs, world.services.runs())
    clean(world)


def clean(world: World) -> None:
    assert world.left() == 0
    assert world.services.runs() == []
    assert list(world.runs.iterdir()) == []


@real
def test_the_exit_code_comes_back_and_nothing_stays(world: World) -> None:
    done = world.run(world.child("sys.exit(7)"))
    assert (done.outcome, done.exit_code, done.ended) == ("finished", 7, True)
    clean(world)


@real
def test_output_and_a_signal_come_through(
    world: World, capfd: pytest.CaptureFixture[str]
) -> None:
    done = world.run(["sh", "-c", "echo out; echo err >&2; kill -9 $$"])
    assert (done.outcome, done.exit_code) == ("finished", -9)
    assert capfd.readouterr() == ("out\n", "err\n")


@real
def test_the_time_limit_ends_everything(world: World) -> None:
    done = world.run(world.child(), limit=1)
    assert (done.outcome, done.exit_code) == ("timed_out", None)
    clean(world)


@real
@pytest.mark.parametrize(
    ("purpose", "idle"), [("release", "0"), ("hand-in", "1"), ("check", "1")]
)
def test_a_release_goes_first_on_the_processor_too(
    world: World, purpose: run_service.Purpose, idle: str
) -> None:
    said: list[str] = []

    def look(started: run_service.Started, _stop: Stop) -> None:
        group = Path(run_service.group_of(started.unit))
        said.append((group / "cpu.idle").read_text().strip())
        said.append((group / "cpu.weight").read_text().strip())

    done = world.run(["sleep", "1"], purpose=purpose, during=look)
    assert done.outcome == "finished"
    # Whoever is idle gets only what nobody else wants.
    assert said[0] == idle and (idle == "1" or said[1] == "100")


@real
def test_too_much_memory_ends_everything_and_is_named(world: World) -> None:
    done = world.run(world.child("x=bytearray(400<<20)"), size=Size(1, 100 << 20, 0))
    assert (done.outcome, done.exit_code) == ("out_of_memory", None)
    clean(world)


@real
def test_a_cancelled_run_ends_everything(world: World) -> None:
    def cancel(_run: run_service.Started, stop: Stop) -> None:
        wait_for(lambda: world.left() == 2)
        stop.set()

    done = world.run(world.child(), during=cancel)
    assert (done.outcome, done.ended) == ("cancelled", True)
    clean(world)


@real
def test_a_silent_caller_loses_its_run(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only signs of life feed the watchdog, so a caller that is stopped cannot keep the room."""
    monkeypatch.setattr(run_service, "SILENCE_S", 1)
    monkeypatch.setattr(run_service, "BEAT_S", 3600)
    done = world.run(world.child())
    assert (done.outcome, done.exit_code) == ("lost", None)
    clean(world)


@real
def test_a_beating_caller_keeps_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_service, "SILENCE_S", 1)
    monkeypatch.setattr(run_service, "BEAT_S", 0.2)
    done = world.run(["sleep", "2.5"])
    assert (done.outcome, done.exit_code) == ("finished", 0)


CALLER = """
import os, sys
from pathlib import Path
from harness_core import run_service as r
runs, how, argv = Path(sys.argv[1]) / "runs", sys.argv[2], sys.argv[3:]
services = r.UserServices(Path(sys.argv[1]))
work = r.Work(r.Step("command", argv, Path("/"), {}), 60)
stop, find, write = r.Stop(), r.find, os.write
if how == "listed":
    # The manager lists it, and this caller has just seen it. It dies before it can hand the job over.
    def seen(*asked):
        run = find(*asked)
        if run is not None and run.state == "active":
            os.kill(os.getpid(), 9)
        return run
    r.find = seen
if how in ("half", "last"):
    # It dies when all but the last byte is sent, or right behind the last one.
    def dying(pipe, data):
        if bytes(data) == b"\\n" and how == "half":
            os.kill(os.getpid(), 9)
        done = write(pipe, data)
        if bytes(data) == b"\\n":
            os.kill(os.getpid(), 9)
        return done
    r.os.write = dying
started = r.begin(services, runs, r.Ask(work, Path("/"), r.Size(1, r.GIB // 4, 0)), stop)
print("up", flush=True)
r.follow(services, runs, started, stop)
"""


@real
def test_a_killed_caller_leaves_a_folder_and_nothing_alive(world: World) -> None:
    with subprocess.Popen(
        [sys.executable, "-c", CALLER, str(world.folder), "", *world.child()],
        stdout=subprocess.PIPE,
    ) as caller:
        assert caller.stdout is not None and caller.stdout.readline() == b"up\n"
        wait_for(lambda: world.left() >= 2)
        caller.kill()
    wait_for(lambda: world.left() == 0)
    wait_for(lambda: not any(run.alive for run in world.services.runs()))
    assert len(list(world.runs.iterdir())) == 1
    run_service.sweep(world.services, world.runs, world.services.runs())
    clean(world)


@real
@pytest.mark.parametrize("moment", ["asked for", "listed", "half", "last"])
def test_a_caller_that_dies_while_starting_leaves_nothing_running(
    world: World, moment: str
) -> None:
    """Its place is given to the next one. So however late its service comes, it must have nothing to run.

    Only behind the last byte the command may have begun, before anybody can see that the caller is gone. Then it ends.
    """
    held, go, ran, pid = (world.folder / name for name in ("held", "go", "ran", "pid"))
    slow = world.folder / "bin/systemd-run"
    slow.parent.mkdir()
    slow.write_text(
        f"#!/bin/sh\necho $$ > {pid}\n[ -e {go} ] || touch {held}\n"
        f"while [ ! -e {go} ]; do sleep .02; done\n"
        f'exec {shutil.which("systemd-run")} "$@"\n'
    )
    slow.chmod(0o700)
    if moment != "asked for":
        go.touch()
    env = os.environ | {"PATH": f"{slow.parent}:{os.environ['PATH']}"}
    command = ["sh", "-c", f"touch {ran}; sleep 60  # {world.mark}"]
    caller = subprocess.Popen(
        [sys.executable, "-c", CALLER, str(world.folder), moment, *command], env=env
    )
    if moment == "asked for":
        wait_for(held.exists)
        caller.kill()
    assert caller.wait(20) == -signal.SIGKILL
    go.touch()
    # The launcher waits for the end of the service. Without it one would only see that it has not come yet.
    launcher = Path("/proc", pid.read_text().strip())
    wait_for(lambda: not launcher.exists())
    wait_for(lambda: not any(run.alive for run in world.services.runs()))
    assert world.left() == 0 and (moment == "last" or not ran.exists())
    run_service.sweep(world.services, world.runs, world.services.runs())
    clean(world)


@real
def test_a_job_that_was_handed_over_is_never_said_not_to_have_begun(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Neither a missing unit nor a record that cannot be read proves that nothing ran."""
    ran = world.folder / "ran"
    look = run_service.find

    def late(services: run_service.Services, unit: str) -> Run | None:
        time.sleep(0.5)
        return look(services, unit)

    monkeypatch.setattr(run_service, "find", late)
    # Whole but for its status: "finished" alone does not say how.
    row = Outcome("lost").to_dict() | {"outcome": "finished", "over": True}
    for text in ("{half", "[]", '{"outcome": "finished"}', json.dumps(row), None):

        def spoil(
            started: run_service.Started,
            _stop: Stop,
            text: str | None = text,
        ) -> None:
            started.process.wait(20)
            record = world.runs / started.name / "result.json"
            record.unlink()
            if text is not None:
                record.write_text(text)

        done = world.run(["touch", str(ran)], during=spoil)
        assert (done.outcome, done.reason) == ("lost", "no_result"), text
        assert ran.exists()
        ran.unlink()


@real
@pytest.mark.parametrize("moment", ["asked for", "listed", "sent", "last"])
def test_a_cancel_wins_until_the_last_byte(
    world: World, monkeypatch: pytest.MonkeyPatch, moment: str
) -> None:
    """The last look for it and the last byte are one turn. So either nothing begins, or it is ended."""
    ran, stop, look = world.folder / "ran", Stop(), run_service.find
    if moment == "asked for":
        stop.set()

    def find(services: run_service.Services, unit: str) -> Run | None:
        run = look(services, unit)
        if moment == "listed" and run is not None and run.state == "active":
            stop.set()
        return run

    class Turn(Stop):
        def before(self, act: Callable[[], object]) -> bool:
            if moment == "sent":
                self.set()
            done = super().before(act)
            if moment == "last":
                self.set()
            return done

    if moment in ("sent", "last"):
        stop = Turn()
    monkeypatch.setattr(run_service, "find", find)
    ask = Ask(world.work(["sh", "-c", f"touch {ran}; sleep 20"]), world.folder, ONE)
    started = run_service.begin(world.services, world.runs, ask, stop)
    done = run_service.follow(world.services, world.runs, started, stop)
    assert done.outcome == "cancelled" and (done.never_began or moment == "last")
    assert (started.refused == "") == (moment == "last")
    wait_for(lambda: not world.services.runs())
    assert moment == "last" or not ran.exists()
    assert done.removed and not list(world.runs.iterdir())


@real
@pytest.mark.parametrize("moment", ["job", "last"])
def test_what_the_service_did_not_get_has_not_begun(
    world: World, monkeypatch: pytest.MonkeyPatch, moment: str
) -> None:
    """The supervisor is gone when the job, or its last byte, is written. That is a proof."""
    write, look, seen = os.write, run_service.find, list[Run]()

    def find(services: run_service.Services, unit: str) -> Run | None:
        run = look(services, unit)
        if run is not None and run.state == "active":
            seen.append(run)
        return run

    def gone(pipe: int, data: bytes) -> int:
        if seen and (moment == "job" or bytes(data) == b"\n"):
            world.services.stop(seen[0].unit)
            # systemd-run holds the other end a little longer. What is written in that time is nobody's knowledge.
            closed = select.poll()
            closed.register(pipe, 0)
            wait_for(lambda: bool(closed.poll(0)))
        return write(pipe, data)

    monkeypatch.setattr(run_service, "find", find)
    monkeypatch.setattr(os, "write", gone)
    done = world.run(["touch", str(world.folder / "ran")])
    assert (done.outcome, done.reason) == ("not_started", "BrokenPipeError")
    assert not (world.folder / "ran").exists()
    clean(world)


@real
def test_a_service_that_does_not_read_its_job_is_given_up(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write that hangs is no way to wait for ever."""
    monkeypatch.setattr(run_service, "START_S", 3)
    look = run_service.find

    def find(services: run_service.Services, unit: str) -> Run | None:
        run = look(services, unit)
        if run is not None and run.state == "active":
            subprocess.run(
                ["systemctl", "--user", "kill", "-s", "STOP", unit], check=True
            )
        return run

    monkeypatch.setattr(run_service, "find", find)
    done = world.run(["true"], env={"BIG": "x" * 300_000})
    assert (done.outcome, done.reason) == ("not_started", "no_start_in_time")
    clean(world)


OWN = "g=/sys/fs/cgroup$(cut -d: -f3 /proc/self/cgroup);"
LEAVE = "sleep 90 & echo $! >"


@real
@pytest.mark.parametrize(
    ("before", "after", "said"),
    [
        (["exit 0", "exit 3"], [], ("not_started", None, "second_failed", False)),
        (["no-such"], [], ("not_started", None, "first_failed", False)),
        (["sleep 9"], [], ("not_started", None, "first_timed_out", False)),
        (["sleep 90 & exit 0"], ["exit 0"], ("finished", 5, "", True)),
        ([], ["exit 1"], ("finished", 5, "", False)),
        ([], ["sleep 9"], ("finished", 5, "", False)),
        ([], ["kill -9 $PPID"], ("finished", 5, "", False)),
        # What multiplies meanwhile, and what is in a group of its own below, is ended with the others.
        (
            ["setsid sh -c 'while :; do sleep .05 & done' > /dev/null 2>&1 & sleep .3"],
            [],
            ("finished", 5, "", False),
        ),
        (
            [f"{OWN} mkdir $g/deep; {LEAVE} $g/deep/cgroup.procs"],
            [],
            ("finished", 5, "", False),
        ),
        # Also what has moved to another place in the group of all steps, or comes there later.
        (
            [
                f"{OWN} {LEAVE} $g/../cgroup.procs; mkdir -p $g/../a/b; {LEAVE} $g/../a/b/cgroup.procs"
            ],
            [],
            ("finished", 5, "", False),
        ),
        (
            [f"{OWN} mkdir $g/deep", f"{OWN} {LEAVE} $g/../step-1/deep/cgroup.procs"],
            [],
            ("finished", 5, "", False),
        ),
        # What has moved out of that stops everything that would come next.
        (
            [f"{OWN} {LEAVE} $g/../../cgroup.procs"],
            [],
            ("not_started", None, "first_failed", False),
        ),
        (
            [f"{OWN} mkdir -p $g/../../a/b; {LEAVE} $g/../../a/b/cgroup.procs"],
            [],
            ("not_started", None, "first_failed", False),
        ),
        # So does a place that somebody has made beforehand, and another group in place of ours.
        (
            [f"{OWN} mkdir $g/../step-2"],
            [],
            ("not_started", None, "FileExistsError", False),
        ),
        (
            [
                f"{OWN} w=${{g%/*}}; echo $$ > $w/../cgroup.procs; rmdir $g $w && mkdir $w || exit 0"
            ],
            [],
            ("not_started", None, "first_failed", False),
        ),
        # It leaves its group frozen, with somebody in it. The next step has one of its own.
        (
            [
                f"{OWN} mkdir $g/deep; sleep 90 & echo $$ > $g/../cgroup.procs; echo 1 > $g/cgroup.freeze"
            ],
            [],
            ("finished", 5, "", False),
        ),
    ],
)
def test_steps_before_and_after_the_command(
    world: World, before: list[str], after: list[str], said: tuple[Any, ...]
) -> None:
    """One that fails before means that the command never began. One that fails afterwards takes nothing from its end."""
    ran, names = world.folder / "ran", ("first", "second")

    def steps(texts: list[str]) -> tuple[Step, ...]:
        # Each one looks for what the one before it has left running.
        look = f"! pgrep -f 'sleep 9[0]  # {world.mark}' > /dev/null || exit 9;"
        return tuple(
            world.step(["sh", "-c", f"{look} {text}  # {world.mark}"], name)
            for name, text in zip(names, texts, strict=False)
        )

    script = f"touch {ran}; (sleep 90  # {world.mark}\n) & exit 5"
    # Short only where that is what the case is about. On a busy machine each look takes its time.
    most = 2 if ["sleep 9"] in (before, after) else 20
    work = Work(
        world.step(["sh", "-c", script]), 30, steps(before), most, steps(after), most
    )
    stop = Stop()
    ask = Ask(work, world.folder, ONE)
    started = run_service.begin(world.services, world.runs, ask, stop)
    done = run_service.follow(world.services, world.runs, started, stop)
    assert (done.outcome, done.exit_code, done.reason, done.looked) == said
    assert ran.exists() == (said[0] == "finished")
    clean(world)


@real
def test_what_the_command_moves_away_is_no_basis_for_a_look(world: World) -> None:
    """It may still write while somebody looks. How the command ended is known all the same, and it goes with the run."""
    script = f"{OWN} {LEAVE} $g/../../cgroup.procs; exit 5  # {world.mark}"
    looked = world.folder / "looked"
    look = (world.step(["touch", str(looked)], "look"),)
    done = world.run(["sh", "-c", script], after=look)
    assert (done.outcome, done.exit_code, done.looked) == ("finished", 5, False)
    assert done.ended and not looked.exists()
    clean(world)


@real
def test_no_step_begins_when_its_time_is_over(world: World) -> None:
    begun = world.folder / "begun"
    first = world.step(["touch", str(begun)], "first")
    work = Work(world.step(["touch", str(begun)]), 30, (first,), 0)
    started = run_service.begin(
        world.services, world.runs, Ask(work, world.folder, ONE), Stop()
    )
    done = run_service.follow(world.services, world.runs, started, Stop())
    assert (done.outcome, done.reason) == ("not_started", "first_timed_out")
    assert not begun.exists()
    clean(world)


@real
def test_what_the_manager_says_never_outweighs_the_kernel(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As after a restart of it. Whoever finds a run that nobody can count is told which one, and what ends it.

    And a supervisor that was killed holds nothing, also while the manager still says that it is active.
    """
    original = run_service._run  # pyright: ignore[reportPrivateUsage]

    def says(**other: str) -> Callable[..., Run | None]:
        def saying(unit: str, row: Mapping[str, str], now: float) -> Run | None:
            return original(unit, {**row, **other}, now)

        return saying

    def forgotten(unit: str, _row: object, now: float) -> Run | None:
        return original(unit, {}, now)

    def again(started: run_service.Started, _stop: Stop) -> None:
        wait_for(lambda: world.left() == 2)
        with monkeypatch.context() as patched:
            patched.setattr(run_service, "_run", says(ActiveState="failed"))
            (run,) = world.services.runs()
            assert (run.alive, run.unknown, run.size) == (True, "", ONE)
            said = ""
            for seen, why in (
                (says(Description="{}"), "listed_without_a_size"),
                (forgotten, "not_listed"),
            ):
                patched.setattr(run_service, "_run", seen)
                (run,) = world.services.runs()
                said = run_service.way_out(run_service.unknown(run))
                since = time.strftime("%Y-%m-%dT")
                assert f"what {started.unit} takes ({why}, since {since}" in said
            patched.setattr(run_service, "_run", says(ActiveState="active"))
            assert [run.alive for run in world.services.runs()] == [True]
            # As a person would type it.
            subprocess.run(["sh", "-c", said.partition("ends it: ")[2]], check=True)
            wait_for(lambda: world.left() == 0)
            wait_for(lambda: not any(run.alive for run in world.services.runs()))

    done = world.run(world.child(), during=again)
    assert (done.outcome, done.ended) == ("lost", True)
    clean(world)


@real
def test_an_empty_list_of_the_manager_is_no_end(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the kernel says that nobody is left."""

    def nothing(started: run_service.Started, _stop: Stop) -> None:
        wait_for(lambda: world.left() == 2)
        monkeypatch.setattr(world.services, "runs", list[Run])
        started.process.kill()

    done = world.run(world.child(), during=nothing)
    assert (done.outcome, done.ended, done.removed) == ("lost", False, False)
    monkeypatch.undo()
    swept(world)


@real
@pytest.mark.parametrize("why", ["group_elsewhere", "no_group_control"])
def test_a_machine_without_such_groups_starts_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    ran = world.folder / "ran"
    if why == "group_elsewhere":
        monkeypatch.setattr(run_service, "_SLICE", "/elsewhere")
    else:
        # It is there, and does nothing. That the file exists would be no proof.
        text = changed("/work/cgroup.kill", "/work/cgroup.type")
        (world.folder / "_room_worker.py").write_text(text)
        monkeypatch.setattr(run_service, "__file__", str(world.folder / "x.py"))
    done = world.run(["touch", str(ran)])
    assert (done.outcome, done.reason) == ("not_started", why) and not ran.exists()
    monkeypatch.undo()
    swept(world)


@real
def test_an_end_that_is_seen_too_late_is_none(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The look itself can take long. The time counts when it is over."""
    look = "            alone = self.alone()\n"
    text = changed(look, f"            time.sleep(self.count and 0.6)\n{look}")
    text = text.replace("SETTLE_S = 10.0", "SETTLE_S = 0.5")
    (world.folder / "_room_worker.py").write_text(text)
    monkeypatch.setattr(run_service, "__file__", str(world.folder / "x.py"))
    ran = world.folder / "ran"
    done = world.run(["touch", str(ran)], before=(world.step(["true"], "first"),))
    assert (done.outcome, done.reason) == ("not_started", "first_failed")
    monkeypatch.undo()
    assert not ran.exists()
    clean(world)


@real
def test_the_next_step_waits_until_the_last_one_is_gone(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """To end somebody takes a moment. Here it is a long one."""
    end = '            os.write(self.kill, b"1")\n'
    # Not when it is only tried. That one would come in the middle of the first step.
    later = "            self.count and __import__('threading').Timer(0.7, os.write, (self.kill, b'1')).start()\n"
    (world.folder / "_room_worker.py").write_text(changed(end, later))
    monkeypatch.setattr(run_service, "__file__", str(world.folder / "x.py"))
    left = world.step(["sh", "-c", f"sleep 90 & : {world.mark}"], "first")
    look = "grep -q . /sys/fs/cgroup$(cut -d: -f3 /proc/self/cgroup)/../step-1/cgroup.procs"
    done = world.run(["sh", "-c", f"{look} && exit 5; exit 6"], before=(left,))
    assert (done.outcome, done.exit_code) == ("finished", 6)
    monkeypatch.undo()
    clean(world)


@real
def test_an_end_that_never_comes_is_none(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Here it looks at a group that is never empty, for it is in there itself."""
    text = changed("/work/cgroup.events", "/cgroup.events")
    text = text.replace("SETTLE_S = 10.0", "SETTLE_S = 0.5")
    (world.folder / "_room_worker.py").write_text(text)
    monkeypatch.setattr(run_service, "__file__", str(world.folder / "x.py"))
    done = world.run(["true"])
    assert (done.outcome, done.reason) == ("not_started", "no_group_control")
    monkeypatch.undo()
    swept(world)


@real
def test_a_start_that_was_refused_is_no_end(world: World) -> None:
    """Nobody has been seen in its group. That there is nobody yet does not mean that nobody will come."""
    stop = Stop()
    stop.set()
    ask = Ask(world.work(["true"]), world.folder, ONE)
    started = run_service.begin(world.services, world.runs, ask, stop)
    done = run_service.follow(world.services, world.runs, started, stop)
    assert (done.outcome, done.ended, done.removed) == ("cancelled", False, True)
    swept(world)


@real
def test_a_run_that_is_somewhere_else_has_not_ended(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two places for one run: that nobody is in the first one says nothing."""

    def moved(started: run_service.Started, _stop: Stop) -> None:
        (run,) = world.services.runs()
        other = [replace(run, unknown="listed_elsewhere")]
        monkeypatch.setattr(world.services, "runs", lambda: other)
        group = Path(run_service.group_of(started.unit))
        (group / "cgroup.kill").write_text("1")

    done = world.run(world.child(), during=moved)
    assert (done.outcome, done.ended, done.removed) == ("lost", False, False)
    monkeypatch.undo()
    swept(world)


def test_a_wish_to_stop_is_never_missed() -> None:
    stop, done = Stop(), list[int]()
    stop.then(lambda: done.append(1))
    assert done == []
    stop.set()
    assert done == [1] and stop.is_set()
    stop.then(lambda: done.append(2))
    assert done == [1, 2]
    stop.set()
    assert done == [1, 2]


@real
def test_whoever_goes_back_between_the_looks_is_seen(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Somebody beside the steps, who is in `work` by the time that one looks beside them. One move is enough for that."""
    look = "            alone = self.alone()\n"
    enter = "lambda: open(f'{self.group}/work/cgroup.procs', 'w').write('0')"
    comes = f"self.count and subprocess.Popen(['sleep', '90'], preexec_fn={enter})"
    (world.folder / "_room_worker.py").write_text(
        changed(look, f"            {comes}\n{look}")
    )
    monkeypatch.setattr(run_service, "__file__", str(world.folder / "x.py"))
    ran = world.folder / "ran"
    done = world.run(["touch", str(ran)], before=(world.step(["true"], "first"),))
    assert (done.outcome, done.reason) == ("not_started", "first_failed")
    monkeypatch.undo()
    assert not ran.exists()
    clean(world)


@real
def test_nothing_begins_once_somebody_has_said_stop(world: World) -> None:
    """The first step is still busy then. It ends right after that, and long before anybody looks again."""
    busy, go, ran = (world.folder / name for name in ("busy", "go", "ran"))
    first = f"touch {busy}; while ! [ -e {go} ]; do :; done"
    work = Work(
        world.step(["touch", str(ran)]),
        30,
        (world.step(["sh", "-c", first], "first"),),
        30,
    )
    stop = Stop()
    ask = Ask(work, world.folder, ONE)
    started = run_service.begin(world.services, world.runs, ask, stop)
    wait_for(busy.exists)
    stop.set()
    go.touch()
    time.sleep(1)
    assert not ran.exists()
    done = run_service.follow(world.services, world.runs, started, stop)
    assert (done.outcome, done.reason) == ("cancelled", "before_the_command")
    clean(world)


@real
def test_a_signal_in_the_instant_of_the_last_byte_ends_the_run(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It may come after the last look, and before the byte. The job is then handed over, and the closed line ends it."""
    stop, write = Stop(), os.write

    def late(fd: int, data: Any) -> int:
        if bytes(data) == b"\n":
            stop.by_signal()
        return write(fd, data)

    monkeypatch.setattr(os, "write", late)
    work = world.work(world.child())
    ask = Ask(work, world.folder, ONE)
    started = run_service.begin(world.services, world.runs, ask, stop)
    assert not started.refused
    done = run_service.follow(world.services, world.runs, started, stop)
    assert (done.outcome, done.ended, done.removed) == ("cancelled", True, True)
    clean(world)


@real
@pytest.mark.parametrize("when", ["before", "after"])
def test_a_cancel_beside_the_command_says_so(world: World, when: str) -> None:
    """Before it: it never began. While somebody looks at what it left: it has ended as it did."""
    stop, waits = Stop(), world.folder / "waits"
    slow = (world.step(["sh", "-c", f"touch {waits}; sleep 20"], "slow"),)
    before, after = (slow, ()) if when == "before" else ((), slow)
    ran = world.folder / "command"
    command = world.step(["sh", "-c", f"touch {ran}; exit 5"])
    work = Work(command, 30, before, 30, after, 30)
    ask = Ask(work, world.folder, ONE)
    started = run_service.begin(world.services, world.runs, ask, stop)
    wait_for(waits.exists)
    stop.set()
    done = run_service.follow(world.services, world.runs, started, stop)
    assert (done.outcome, done.exit_code, done.reason) == (
        ("cancelled", None, "before_the_command")
        if when == "before"
        else ("finished", 5, "")
    )
    assert ran.exists() == (when == "after") and not done.looked
    clean(world)


@real
@pytest.mark.parametrize("why", ["its limit", "a cancel"])
def test_a_launcher_that_hangs_does_not_keep_the_caller(
    world: World, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """systemd-run only tells of the end. Without it the record and the manager still do."""
    monkeypatch.setattr(run_service, "STOP_S", 1)

    def hang(started: run_service.Started, stop: Stop) -> None:
        if why == "a cancel":
            wait_for(lambda: world.left() > 0)
        started.process.send_signal(signal.SIGSTOP)
        if why == "a cancel":
            stop.set()

    start = time.monotonic()
    limit = 1 if why == "its limit" else 60
    done = world.run(["sleep", f"{world.mark}"], during=hang, limit=limit)
    assert time.monotonic() - start < 12
    assert done.outcome == ("timed_out" if why == "its limit" else "cancelled")
    assert done.ended
    clean(world)


@real
def test_a_run_counts_until_its_last_process_is_gone(world: World) -> None:
    """The supervisor is gone, its lock is free, and a process that ignores the end signal still lives."""
    seen: list[tuple[bool, Run]] = []

    def watch(started: run_service.Started, _stop: Stop) -> None:
        def over() -> bool:
            run = run_service.find(world.services, started.unit)
            if run is None or not run.alive:
                return True
            seen.append((world.left() > 0, run))
            return False

        wait_for(over)

    done = world.run(
        world.child("sys.exit(0)", "signal.signal(signal.SIGTERM,signal.SIG_IGN)"),
        during=watch,
    )
    assert (done.outcome, done.exit_code) == ("finished", 0)
    ending = [run for alive, run in seen if alive and run.state == "deactivating"]
    assert ending and all(run.size == ONE for run in ending)
    clean(world)


@real
def test_a_service_that_is_over_counts_while_a_process_of_it_lives(
    world: World,
) -> None:
    """The manager calls it inactive and leaves it out of a plain listing."""
    unit = f"harness-run-{world.services.place}-{1:016x}.service"
    note = json.dumps(
        {"v": 1, "cores": 1, "memory": 1, "disk": 0, "for": "check", "label": ""}
    )
    subprocess.run(
        [
            "systemd-run",
            KEPT,
            "--user",
            "--quiet",
            f"--unit={unit}",
            f"--description={note}",
        ]
        + ["--property=KillMode=process", "sh", "-c", "sleep 4 & sleep .2"],
        check=True,
    )

    def over() -> bool:
        run = run_service.find(world.services, unit)
        return run is None or run.state == "inactive"

    wait_for(over)
    run = run_service.find(world.services, unit)
    assert run is not None and run.alive
    wait_for(lambda: not any(run.alive for run in world.services.runs()))


@real
def test_a_start_is_over_only_when_the_next_caller_would_count_it(
    world: World,
) -> None:
    """A unit exists a moment before the manager starts it. And its word alone is not enough: somebody has to be there."""
    early: tuple[dict[str, Any], ...] = (
        {"state": "inactive", "alive": False},
        {"state": "active", "alive": False},
        {"state": "active", "unknown": "not_to_be_seen"},
    )

    class Queued(UserServices):
        looks = 0

        def runs(self) -> list[Run]:
            found = super().runs()
            self.looks += bool(found)
            if self.looks > len(early):
                return found
            return [replace(run, **early[self.looks - 1]) for run in found]

    seen: list[int] = []
    world.services = queued = Queued(world.folder)
    done = world.run(
        ["sleep", "1"], during=lambda _run, _stop: seen.append(queued.looks)
    )
    assert done.outcome == "finished" and seen[0] > 3
    clean(world)


@real
def test_no_value_of_the_environment_is_shown(world: World) -> None:
    secret = f"value-{world.mark}"
    shown: list[str] = []

    def look(started: run_service.Started, _stop: Stop) -> None:
        shown.append(
            subprocess.run(
                ["systemctl", "--user", "show", started.unit],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
        )
        for entry in Path("/proc").iterdir():
            if entry.name.isdigit():
                try:
                    shown.append(
                        (entry / "cmdline").read_bytes().decode(errors="replace")
                    )
                except OSError:
                    continue

    done = world.run(
        ["sh", "-c", 'test -n "$PRIVATE" && sleep 1'],
        env={"PRIVATE": secret},
        during=look,
    )
    assert done.exit_code == 0
    assert len(shown) > 1 and not any(secret in text for text in shown)


@real
def test_the_limits_hold(world: World) -> None:
    """Read inside the run, from the kernel."""
    out = world.folder / "limits"
    script = (
        "g=/sys/fs/cgroup$(cut -d: -f3 /proc/self/cgroup);"
        "g=${g%/work/*};"  # The limits are those of the run, and each step is in a group below it.
        f"cat $g/cpu.max $g/memory.max $g/memory.swap.max $g/cpu.idle > {out}; nice >> {out}"
    )
    assert world.run(["sh", "-c", script], size=Size(2, GIB // 4, 0)).exit_code == 0
    assert out.read_text().split() == [
        "200000", "100000", str(GIB // 4), "0", "1", "19",
    ]  # fmt: skip


@real
def test_a_run_and_its_children_stay_on_their_processors(world: World) -> None:
    core, out = max(os.sched_getaffinity(0)), world.folder / "where"
    show = f"import os;open({str(out)!r},'a').write(str(os.sched_getaffinity(0)))"
    world.services = UserServices(world.folder, frozenset({core}))
    script = (
        "import subprocess,sys\n"
        f"for alone in (False, True): subprocess.run([sys.executable,'-c',{show!r}],start_new_session=alone)"
    )
    assert world.run([sys.executable, "-c", script]).exit_code == 0
    assert out.read_text() == f"{{{core}}}" * 2


@real
def test_a_run_stays_where_it_is_told_from_its_first_moment(world: World) -> None:
    """Told nothing, it is where its caller is kept. A service would not inherit that."""
    allowed, out = os.sched_getaffinity(0), world.folder / "where"
    if len(allowed) < 3:
        pytest.skip("this needs three processors")
    one, two, three = sorted(allowed)[:3]
    show = (
        f"import os;open({str(out)!r},'a').write(str(sorted(os.sched_getaffinity(0))))"
    )
    said: list[str] = []

    def manager(started: run_service.Started, _stop: Stop) -> None:
        # What the manager was told, so nothing of the run can begin anywhere else.
        ask = world.services._call  # pyright: ignore[reportPrivateUsage]
        said.append(ask("show", "--property=CPUAffinity", started.unit))

    try:
        for kept, told in (({one, two}, ()), ({one, two}, (three,))):
            os.sched_setaffinity(0, kept)
            world.services = UserServices(world.folder, frozenset(told))
            command = [sys.executable, "-c", f"{show};import time;time.sleep(.5)"]
            assert world.run(command, during=manager).exit_code == 0
    finally:
        os.sched_setaffinity(0, allowed)
    assert out.read_text() == f"[{one}, {two}][{three}]"
    both = f"{one}-{two}" if two == one + 1 else f"{one} {two}"
    assert said == [f"CPUAffinity={name}\n" for name in (both, str(three))]


@real
def test_a_run_gives_way_to_other_work_of_this_user(world: World) -> None:
    """Both want one core. Niceness alone gave each of them half, because a service is a group of its own."""
    core, up = max(os.sched_getaffinity(0)), world.folder / "up"
    pin = f"import os,pathlib,time\nos.sched_setaffinity(0,{{{core}}})\n"
    ours = f"{pin}pathlib.Path({str(up)!r}).touch()\nwhile True: pass"
    other = f"{pin}end=time.monotonic()+3\nwhile time.monotonic()<end: pass\nprint(time.process_time())"
    share: list[float] = []

    def used(unit: str) -> float:
        run = run_service.find(world.services, unit)
        assert run is not None
        return run.cpu_ns / 1e9

    def compete(started: run_service.Started, stop: Stop) -> None:
        wait_for(up.exists)
        before = used(started.unit)
        done = subprocess.run(
            ["systemd-run", KEPT, "--user", "--quiet", "--pipe", "--wait", "--collect"]
            + [sys.executable, "-I", "-c", other],
            capture_output=True,
            text=True,
            check=True,
        )
        share.append((used(started.unit) - before) / float(done.stdout))
        stop.set()

    assert (
        world.run([sys.executable, "-I", "-c", ours], during=compete).outcome
        == "cancelled"
    )
    assert share[0] < 0.5


@real
def test_a_run_that_could_not_begin_in_time_is_not_started(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The command never ran, so this is no time limit of the command."""
    slow = world.folder / "slow"
    slow.write_text("#!/bin/sh\nsleep 30\n")
    slow.chmod(0o700)
    monkeypatch.setattr(sys, "executable", str(slow))
    monkeypatch.setattr(run_service, "START_S", 3)
    done = world.run(["true"])
    assert (done.outcome, done.reason) == ("not_started", "no_start_in_time")
    clean(world)


@real
def test_a_command_that_is_not_there(world: World) -> None:
    done = world.run(["/nowhere/at-all"])
    assert (done.outcome, done.reason) == ("not_started", "FileNotFoundError")
    clean(world)


@real
def test_one_call_lists_every_run(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0
    original: Callable[..., Any] = subprocess.run

    def counting(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    # Until all six are there, also on a busy machine.
    ask, stop = Ask(world.work(["sleep", "25"]), world.folder, ONE), Stop()
    started = [
        run_service.begin(world.services, world.runs, replace(ask, label=str(n)), stop)
        for n in range(6)
    ]
    with monkeypatch.context() as patched:
        patched.setattr(subprocess, "run", counting)
        assert sorted(run.label for run in world.services.runs()) == list("012345")
    assert calls == 1
    stop.set()
    for run in started:
        done = run_service.follow(world.services, world.runs, run, stop)
        assert done.outcome == "cancelled"
    clean(world)


@real
def test_a_run_that_is_gone_already_is_no_failure(world: World) -> None:
    """It may end, or another caller may clear its note, between a look and the next call."""
    unit = f"harness-run-{world.services.place}-{1:016x}.service"
    world.services.stop(unit)
    world.services.forget([unit])
    assert world.services.runs() == []


@real
def test_the_next_caller_leaves_the_reason_to_whoever_waits_for_it(
    world: World,
) -> None:
    def next_caller(started: run_service.Started, _stop: Stop) -> None:
        def failed() -> bool:
            run = run_service.find(world.services, started.unit)
            return run is not None and run.state == "failed"

        wait_for(failed)
        run_service.sweep(world.services, world.runs, world.services.runs())

    done = world.run(
        ["python3", "-c", "x=bytearray(400<<20)"],
        size=Size(1, 100 << 20, 0),
        during=next_caller,
    )
    assert done.outcome == "out_of_memory"
    clean(world)


@real
@pytest.mark.parametrize(
    ("argv", "said"), [(["true"], "finished"), (["sh", "-c", "kill -9 $PPID"], "lost")]
)
def test_a_manager_that_stops_answering_costs_no_result(
    world: World, argv: list[str], said: str
) -> None:
    """What the supervisor wrote still counts. Whether anything is left is for the kernel to say."""

    def silence(started: run_service.Started, _stop: Stop) -> None:
        started.process.wait(20)
        world.services.env["XDG_RUNTIME_DIR"] = "/nowhere"

    before = world.services.env["XDG_RUNTIME_DIR"]
    try:
        done = world.run(argv, during=silence)
    finally:
        world.services.env["XDG_RUNTIME_DIR"] = before
    assert (done.outcome, done.ended) == (said, True)
    world.services.forget([run.unit for run in world.services.runs()])
    clean(world)


@real
def test_a_start_nobody_can_see_gets_no_job(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without an answer nobody can tell whether the next caller would count it."""
    monkeypatch.setattr(run_service, "START_S", 3)

    class Blind(UserServices):
        blind = False

        def start(self, *asked: Any, **more: Any) -> subprocess.Popen[bytes]:
            self.blind = True
            return super().start(*asked, **more)

        def runs(self) -> list[Run]:
            if self.blind:
                raise HarnessError("room_no_manager")
            return super().runs()

    world.services = blind = Blind(world.folder)
    done = world.run(world.child())
    assert (done.outcome, done.reason) == ("not_started", "no_start_in_time")
    assert not done.ended and world.left() == 0
    blind.blind = False
    wait_for(lambda: world.left() == 0)
    wait_for(lambda: not any(run.alive for run in world.services.runs()))
    run_service.sweep(world.services, world.runs, world.services.runs())
    clean(world)


@real
def test_one_unanswered_look_does_not_give_up_a_start(world: World) -> None:
    class Hiccup(UserServices):
        left = 0

        def start(self, *asked: Any, **more: Any) -> subprocess.Popen[bytes]:
            self.left = 2
            return super().start(*asked, **more)

        def runs(self) -> list[Run]:
            if self.left:
                self.left -= 1
                raise HarnessError("room_no_manager")
            return super().runs()

    world.services = Hiccup(world.folder)
    done = world.run(["sh", "-c", "sleep 1; exit 6"])
    assert (done.outcome, done.exit_code) == ("finished", 6)
    clean(world)


@real
def test_a_folder_that_cannot_be_removed_costs_no_result(world: World) -> None:
    def swap(started: run_service.Started, _stop: Stop) -> None:
        started.process.wait(20)
        (world.runs / started.name).rename(world.folder / "moved")
        (world.runs / started.name).mkdir()

    done = world.run(["sh", "-c", "exit 4"], during=swap)
    assert (done.outcome, done.exit_code, done.ended) == ("finished", 4, True)
    assert [entry.name for entry in world.runs.iterdir()] == [done.run]


def look(at: float, idle: float = 0.0) -> Reading:
    free = 64 * GIB
    return Reading(at=at, idle=idle, cpus=9, memory=free, load=0.0, disk=free, usage={})


@pytest.mark.parametrize("size", [(0.5, 1, 0), (True, 1, 0), (1, 1.0, 0), (1, 1, -1), (0, 1, 0), (float("nan"), 1, 0)])  # fmt: skip
def test_only_whole_numbers_are_a_size(size: tuple[Any, Any, Any]) -> None:
    with pytest.raises(HarnessError, match="room_size_invalid"):
        Size(*size)


GOOD = Outcome("finished", 0, "", 1.5, 2.5, "run", True, True, True).to_dict()


@pytest.mark.parametrize(
    "row",
    [
        GOOD | {"outcome": "passed"},
        GOOD | {"exit_code": "0"},
        GOOD | {"exit_code": False},
        GOOD | {"exit_code": 256},
        GOOD | {"exit_code": -65},
        GOOD | {"ran_s": float("nan")},
        GOOD | {"waited_s": -1.0},
        GOOD | {"waited_s": float("inf")},
        GOOD | {"ended": 1},
        GOOD | {"reason": None},
        GOOD | {"more": 1},
        {key: value for key, value in GOOD.items() if key != "ended"},
        {"outcome": "finished"},
        [],
        None,
        "finished",
    ],
)
def test_only_an_exact_outcome_is_read(row: Any) -> None:
    assert Outcome.read(GOOD) == Outcome(**GOOD)
    with pytest.raises((ValueError, TypeError)):
        Outcome.read(row)


# For each end: with an exit code, without one, and without one but looked at. Whether there can be such an end.
CAN = {
    "finished": (True, False, False),
    "incomplete": (True, True, True),
    "timed_out": (False, True, False),
    "cancelled": (False, True, False),
    "out_of_memory": (False, True, False),
    "lost": (False, True, False),
    "not_started": (False, True, False),
    "no_room": (False, True, False),
}


@pytest.mark.parametrize("how", CAN)
def test_only_an_end_that_can_be_is_made_or_read(how: Any) -> None:
    assert {*CAN} == {*get_args(Ending.__value__)}
    for can, code, looked in zip(CAN[how], (0, None, None), (False, False, True), strict=True):  # fmt: skip
        row = Outcome("lost").to_dict()
        row |= {"outcome": how, "exit_code": code, "looked": looked}
        if can:
            assert Outcome(**row).to_dict() == Outcome.read(row).to_dict() == row
            continue
        with pytest.raises(ValueError):
            Outcome(**row)
        with pytest.raises(ValueError):
            Outcome.read(row)


@pytest.mark.parametrize(
    ("value", "like", "fits"),
    [
        ([], [""], True),
        (["a", "b", "c"], [""], True),
        (["a", 1], [""], False),
        # An example with more than one item has a length.
        (["a", "b"], ["", ""], True),
        (["a"], ["", ""], False),
        (["a", "b", "c"], ["", ""], False),
        ([["a", "b"], ["a"]], [["", ""]], False),
        (["a", 1], ["", 0], True),
        ([1, "a"], ["", 0], False),
        ({"x": None}, {"x": (0, None)}, True),
        ({"x": ""}, {"x": (0, None)}, False),
        ({}, {"x": 0}, False),
    ],
)
def test_what_another_process_says_has_the_form_of_the_example(
    value: Any, like: Any, fits: bool
) -> None:
    assert exactly(value, like) is fits


def test_only_an_end_that_says_so_never_began() -> None:
    def ends(how: Any, reason: str = "") -> bool:
        code = 0 if how == "finished" else None
        return Outcome(how, code, reason).never_began

    never = {how for how in CAN if ends(how)}
    assert never == {"not_started", "no_room"}
    early = {how for how in CAN if ends(how, "before_the_command")}
    assert early == never | {"cancelled"}


def test_without_a_manager_nothing_is_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    with pytest.raises(HarnessError, match="room_no_manager"):
        UserServices(tmp_path).runs()


NOTE = {"v": 1, "cores": 1, "memory": GIB, "disk": 0, "for": "check", "label": ""}
# What the manager says, and what a run counts as if somebody is in its group, if nobody is, and if that is not known.
COUNTS = {
    "activating": ("its size", "its size", "not_to_be_seen"),
    "active": ("its size", "nothing", "not_to_be_seen"),
    "deactivating": ("its size", "nothing", "not_to_be_seen"),
    "failed": ("its size", "nothing", "not_to_be_seen"),
    "inactive": ("its size", "nothing", "not_to_be_seen"),
    "nothing at all": ("not_listed", "nothing", "nothing"),
    "without a size": ("listed_without_a_size", "nothing", "not_to_be_seen"),
    "with half a core": ("listed_without_a_size", "nothing", "not_to_be_seen"),
    "with no number": ("listed_without_a_size", "nothing", "not_to_be_seen"),
    "activating without a size": ("listed_without_a_size",) * 2 + ("not_to_be_seen",),
    "another place": ("listed_elsewhere",) * 3,
}


@pytest.mark.parametrize("kernel", ["somebody", "empty", "gone", "no folder", "closed"])
@pytest.mark.parametrize("manager", COUNTS)
def test_what_a_run_counts_as(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manager: str, kernel: str
) -> None:
    """Each row and each column of the table in docs/room.md."""
    services = UserServices(tmp_path)
    monkeypatch.setattr(run_service, "_CGROUPS", str(tmp_path / "groups"))
    unit = f"harness-run-{services.place}-{1:016x}.service"
    group = Path(run_service.group_of(unit))
    if kernel != "no folder":
        group.parent.mkdir(parents=True)
    if kernel in ("somebody", "empty", "closed"):
        group.mkdir()
    if kernel in ("somebody", "empty"):
        text = f"populated {int(kernel == 'somebody')}\nfrozen 0\n"
        (group / "cgroup.events").write_text(text)
    note: dict[str, Any] = {
        "without a size": {"v": 2, "cores": 1},
        "activating without a size": {"v": 2, "cores": 1},
        "with half a core": NOTE | {"cores": 0.5},
        "with no number": NOTE | {"cores": float("nan")},
    }.get(manager, NOTE)
    state = manager.split()[0]
    known = ("activating", "deactivating", "failed", "inactive")
    state = state if state in known else "active"
    place = "/elsewhere" if manager == "another place" else ""
    said = f"Id={unit}\nActiveState={state}\nControlGroup={place}\nDescription={json.dumps(note)}\n"

    def answer(*_argv: str) -> str:
        return "" if manager == "nothing at all" else said

    monkeypatch.setattr(services, "_call", answer)
    alive = [run for run in services.runs() if run.alive]
    counts = [run.unknown or "its size" for run in alive] or ["nothing"]
    column = {"somebody": 0, "empty": 1, "gone": 1}.get(kernel, 2)
    want = COUNTS[manager][column]
    if (manager, kernel) == ("nothing at all", "closed"):
        want = "not_to_be_seen"  # Its name is seen in the folder.
    assert counts == [want]
    # What nobody can count takes all there is, and has a name and a way out.
    limits = Ceiling(Size(9, 9 * GIB, 0), None)
    reason = obstacle(ONE, limits, alive, look(0), look(1, 9))
    assert reason == ("run_unknown" if want not in ("nothing", "its size") else "")
    for run in alive if reason else ():
        told = run_service.way_out(run_service.unknown(run))
        end = f"echo 1 > {group}/cgroup.kill" if kernel == "somebody" else f"systemctl --user stop {unit}"  # fmt: skip
        assert f"what {unit} takes ({want}, since " in told and told.endswith(end)


def answering(
    services: UserServices, monkeypatch: pytest.MonkeyPatch, state: str, note: str
) -> None:
    """Let the manager say this about one unit of the room."""
    unit = f"harness-run-{services.place}-{1:016x}.service"
    block = (
        f"Id={unit}\nActiveState={state}\nControlGroup=\nDescription={note or unit}\n"
    )

    def answer(*_argv: str) -> str:
        return block

    monkeypatch.setattr(services, "_call", answer)


NEWER = json.dumps({"v": 2, "cores": 1})


@pytest.mark.parametrize(("state", "note"), [("inactive", ""), ("failed", NEWER)])
def test_a_run_that_holds_nothing_stops_no_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str, note: str
) -> None:
    """For a unit it has just dropped, the manager answers with a stub that has only the name."""
    services = UserServices(tmp_path)
    answering(services, monkeypatch, state, note)
    assert services.runs() == []


@pytest.mark.parametrize(
    ("group", "code"),
    [
        (
            f"/user.slice/app.slice/harness-run-{'a' * 8}-{1:016x}.service",
            "inside_a_run",
        ),
        (f"/x/harness-run-{'b' * 8}-{1:016x}.service/deeper", "inside_a_run"),
        ("/", "group_unknown"),
        ("/../../session-2.scope", "group_unknown"),
        (None, "group_unknown"),
        ("/user.slice/user-1.slice/session-2.scope", ""),
    ],
)
def test_a_run_inside_a_run_is_refused(
    monkeypatch: pytest.MonkeyPatch, group: str | None, code: str
) -> None:
    """Of any room, whatever home the command was given. Where it cannot be told, nothing starts either."""

    def told(_path: Path) -> str:
        if group is None:
            raise PermissionError
        return f"4:memory:/\n0::{group}\n"

    monkeypatch.setattr(Path, "read_text", told)
    if not code:
        return run_service.outside()
    with pytest.raises(HarnessError) as error:
        run_service.outside()
    assert error.value.code == f"room_{'run_' if 'inside' in code else ''}{code}"


def supervisor(
    folder: Path, given: Any, sock: socket.socket, text: str = ""
) -> subprocess.Popen[bytes]:
    """In a service of its own, where it can make a group. What the manager would hear comes to `sock`."""
    address, own = folder / "notify", folder / f"{1:016x}"
    sock.bind(str(address))
    sock.settimeout(10)
    own.mkdir()
    worker = folder / "worker.py"
    worker.write_text(text or WORKER)
    how = (
        "--quiet",
        "--pipe",
        "--wait",
        "--collect",
        f"--setenv=NOTIFY_SOCKET={address}",
        f"--setenv=HOME={folder}",
    )
    more = ("--property=Delegate=yes", "--property=RuntimeMaxSec=45")
    return subprocess.Popen(
        [
            "systemd-run",
            "--user",
            *how,
            *more,
            "--",
            sys.executable,
            "-I",
            str(worker),
            str(own),
        ],
        stdin=given,
        env=UserServices(folder).env,
        start_new_session=True,
    )


WORKER = Path(run_service.__file__).with_name("_room_worker.py").read_text()


def changed(before: str, after: str) -> str:
    assert WORKER.count(before) == 1
    return WORKER.replace(before, after)


def record(folder: Path) -> Any:
    text = (folder / f"{1:016x}" / "result.json").read_text()
    return json.loads(text) if text.strip() else None


@real
@pytest.mark.parametrize("sent", ["nothing", "half", "whole"])
def test_a_job_whose_caller_goes_while_handing_it_over_never_begins(
    tmp_path: Path, sent: str
) -> None:
    """Half a job is none. Behind a whole one the caller has to be there still."""
    ran = tmp_path / "ran"
    env = {"PATH": os.environ["PATH"], "BIG": "x" * 200_000}
    work = Work(Step("command", ["touch", str(ran)], Path("/"), env), 30)
    body = {"nothing": b"", "half": work.job(), "whole": work.job() + b"\n"}[sent]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        with supervisor(tmp_path, subprocess.PIPE, sock) as process:
            assert process.stdin is not None
            process.stdin.write(body)
            process.stdin.close()
            assert sock.recv(100) == b"READY=1\nWATCHDOG=1"
            assert process.wait(20) == (sent == "whole")
    said = record(tmp_path)
    assert not ran.exists() and bool(said) == (sent == "whole")
    assert said is None or said["reason"] == "before_the_command"


@real
@pytest.mark.parametrize("steps", [1, 2])
@pytest.mark.parametrize("where", ["while a step is cleared away", "in the next group"])
def test_nothing_begins_for_a_caller_that_leaves_between_two_steps(
    tmp_path: Path, steps: int, where: str
) -> None:
    """An old sign of life is still to be read when it leaves. That it has left counts all the same, to the very end."""
    env, ran = {"PATH": os.environ["PATH"]}, tmp_path / "ran"
    first = Step("first", ["touch", str(tmp_path / "over")], Path("/"), env)
    more = Step("more", ["touch", str(ran)], Path("/"), env)
    work = Work(more, 30, before=(first, more)[:steps], before_s=30)
    held = f"while {{}}count > {{}} and not os.path.exists({str(tmp_path / 'gone')!r}): time.sleep(.01)"
    if where == "in the next group":
        look = "        if too_late():\n"
        text = changed(look, f"        {held.format('steps.', 1)}\n{look}")
    else:
        look = "        until = time.monotonic() + SETTLE_S\n"
        text = changed(look, f"        {held.format('self.', 0)}\n{look}")
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        with supervisor(tmp_path, subprocess.PIPE, sock, text) as process:
            assert process.stdin is not None
            process.stdin.write(work.job() + b"\n")
            process.stdin.flush()
            wait_for((tmp_path / "over").exists)
            time.sleep(0.3)
            process.stdin.write(b".")
            process.stdin.close()
            (tmp_path / "gone").touch()
            assert process.wait(20) == 1
    said = record(tmp_path)
    assert (said["outcome"], said["reason"]) == ("cancelled", "before_the_command")
    assert not ran.exists()


@real
def test_nobody_gets_past_the_looks_between_two_steps_with_one_move(
    tmp_path: Path,
) -> None:
    """It sits in a group beside ours, and moves next to the supervisor right after that place was read."""
    looked, moved, ran = (tmp_path / name for name in ("looked", "moved", "ran"))
    env = {"PATH": os.environ["PATH"]}
    script = f"""
g=/sys/fs/cgroup$(cut -d: -f3 /proc/self/cgroup)/../..; mkdir $g/other
setsid sh -c 'echo $$ > '$g'/other/cgroup.procs; touch {tmp_path}/there
until [ -e {looked} ]; do sleep .01; done
echo $$ > '$g'/cgroup.procs; rmdir '$g'/other; touch {moved}; exec sleep 40' &
until [ -e {tmp_path}/there ]; do sleep .01; done
"""
    first = Step("first", ["sh", "-c", script], Path("/"), env)
    work = Work(Step("more", ["touch", str(ran)], Path("/"), env), 30, before=(first,), before_s=30)  # fmt: skip
    look = "            below = [row.name"
    held = f"""            if self.count:
                open({str(looked)!r}, "w").close()
                while not os.path.exists({str(moved)!r}): time.sleep(.01)
"""
    text = changed(look, held + look)
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        with supervisor(tmp_path, subprocess.PIPE, sock, text) as process:
            assert process.stdin is not None
            process.stdin.write(work.job() + b"\n")
            process.stdin.flush()
            assert process.wait(30) == 1
    assert moved.exists() and not ran.exists()
    said = record(tmp_path)
    assert (said["outcome"], said["reason"]) == ("not_started", "first_failed")


PLACES = ("in it", "beside it", "in another")


@pytest.mark.parametrize("to", PLACES)
@pytest.mark.parametrize("start", PLACES[1:])
def test_the_looks_have_an_order_that_no_single_move_escapes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, start: str, to: str
) -> None:
    """Every place, and every moment between two looks. What was in our group at the beginning has been ended."""
    from harness_core import _room_worker as worker

    monkeypatch.setattr(worker, "SETTLE_S", 0.05)
    group = tmp_path / "group"
    (group / "work").mkdir(parents=True)
    kill, events, procs = (group / name for name in ("work/kill", "work/events", "procs"))  # fmt: skip
    kill.touch()

    def put(place: str) -> None:
        events.write_text(f"populated {int(place == PLACES[0])}\nfrozen 0\n")
        procs.write_text(f"{os.getpid()}\n" + "1\n" * (place == PLACES[1]))
        if (place == PLACES[2]) != (group / "other").exists():
            (group / "other").mkdir() if place == PLACES[2] else (group / "other").rmdir()  # fmt: skip

    def settled(first: str, then: str, moment: int) -> tuple[bool, int]:
        looks = 0

        def look(real: Any) -> Any:
            def looking(*given: Any) -> Any:
                nonlocal looks
                if looks == moment:
                    put(then)
                looks += 1
                return real(*given)

            return looking

        put(first)
        steps = object.__new__(worker.Steps)
        steps.group = str(group)
        fds = [os.open(kill, os.O_WRONLY), *(os.open(at, os.O_RDONLY) for at in (events, procs))]  # fmt: skip
        steps.kill, steps.events, steps.beside = fds
        with monkeypatch.context() as patch:
            patch.setattr(os, "pread", look(os.pread))
            patch.setattr(os, "scandir", look(os.scandir))
            try:
                return steps.settled(), looks
            finally:
                for fd in fds:
                    os.close(fd)

    good, looks = settled("gone", "gone", 0)
    assert good and looks == 5
    # At the last moment it has not moved before all looks are over, so the others have to have seen it.
    assert not any(settled(start, to, moment)[0] for moment in range(looks + 1))


@real
def test_the_supervisor_ends_with_its_caller(tmp_path: Path) -> None:
    """An input that closes is enough, and the record says why."""
    env = {"PATH": os.environ["PATH"]}
    work = Work(Step("command", ["sleep", "30"], Path("/"), env), 30)
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        with supervisor(tmp_path, subprocess.PIPE, sock) as process:
            assert process.stdin is not None
            process.stdin.write(work.job() + b"\n")
            process.stdin.flush()
            assert sock.recv(100) == b"READY=1\nWATCHDOG=1"
            assert sock.recv(100) == b"WATCHDOG=1"  # For the job itself.
            process.stdin.write(b".")
            process.stdin.flush()
            assert sock.recv(100) == b"WATCHDOG=1"
            sock.settimeout(0.5)
            with pytest.raises(TimeoutError):
                sock.recv(100)
            process.stdin.close()
            assert process.wait(20) == 1
    assert record(tmp_path)["outcome"] == "cancelled"


@real
def test_a_full_disk_is_noticed_before_anything_begins(tmp_path: Path) -> None:
    """The space for the record is taken first. So there is none that cannot be written at the end."""
    full = "import resource, signal; signal.signal(signal.SIGXFSZ, signal.SIG_IGN); resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))"
    text = changed("def main() -> int:\n", f"def main() -> int:\n    {full}\n")
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        with supervisor(tmp_path, subprocess.DEVNULL, sock, text) as process:
            assert process.wait(20) != 0
        sock.setblocking(False)
        with pytest.raises(BlockingIOError):
            sock.recv(100)
    assert record(tmp_path) is None


# Stands for a session: something older than the supervisor, the supervisor, and something younger. A mistake in what
# is tested here could end every process beside it. So this runs in a service of its own, never in the group of the test.
SESSION = """
cd "$1"
sleep 50 & echo $! > older
sleep .05
(cat job; exec sleep 50) | NOTIFY_SOCKET="$1/notify" "$2" -I "$3" "$1/$4" &
sleep 50 & echo $! > younger
sleep 50
"""


@real
def test_a_supervisor_beside_others_ends_nobody_and_begins_nothing(
    tmp_path: Path,
) -> None:
    """It ends only the group that it has made itself. And beside others it could never say that nobody is left."""
    name, services = f"{1:016x}", UserServices(tmp_path)
    unit = f"harness-probe-{os.getpid()}-{time.monotonic_ns()}.service"
    env = {"PATH": os.environ["PATH"]}
    ran = Step("command", ["touch", str(tmp_path / "ran")], tmp_path, env)
    job = Work(ran, 30).job() + b"\n"
    (tmp_path / "job").write_bytes(job)
    (tmp_path / name).mkdir()
    worker = Path(run_service.__file__).with_name("_room_worker.py")

    def lives(who: str) -> bool:
        try:
            stat = Path("/proc", (tmp_path / who).read_text().strip(), "stat")
            return stat.read_text().rpartition(")")[2].split()[0] not in "ZX"
        except FileNotFoundError, ProcessLookupError:
            return False

    def said() -> bool:
        return (tmp_path / name / "result.json").exists() and bool(record(tmp_path))

    manager = ("systemd-run", "--user", "--quiet", "--collect", f"--unit={unit}")
    more = ("--property=RuntimeMaxSec=45", "--property=Delegate=yes")
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.bind(str(tmp_path / "notify"))
        own = ["sh", "-c", SESSION, "sh", str(tmp_path), sys.executable, str(worker)]
        subprocess.run(
            [*manager, *more, "--", *own, name], env=services.env, check=True
        )
        try:
            wait_for((tmp_path / "younger").exists)
            wait_for(lambda: said() or not lives("older"))
            assert (lives("older"), lives("younger")) == (True, True)
        finally:
            services.stop(unit)
    assert record(tmp_path)["reason"] == "no_group_control"
    assert not (tmp_path / "ran").exists()
