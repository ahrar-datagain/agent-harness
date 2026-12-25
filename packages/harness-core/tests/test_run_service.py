"""What ends a run, tried with the real service manager of the user. No run of another room is ever touched."""

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from harness_core import run_service
from harness_core.errors import HarnessError
from harness_core.room import Ceiling, Reading, obstacle
from harness_core.run_service import (
    GIB,
    Ask,
    Outcome,
    Run,
    Size,
    Step,
    Stop,
    UserServices,
    Work,
)

ONE = Size(1, GIB // 4, 0)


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


def look(at: float, idle: float = 0.0) -> Reading:
    free = 64 * GIB
    return Reading(at=at, idle=idle, cpus=9, memory=free, load=0.0, disk=free, usage={})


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
