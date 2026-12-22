"""What ends a run, tried with the real service manager of the user. No run of another room is ever touched."""

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from harness_core import run_service
from harness_core.errors import HarnessError
from harness_core.run_service import GIB, Outcome, Run, Size, UserServices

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

    def job(self, argv: list[str], limit: float = 30, **more: Any) -> dict[str, Any]:
        env = {"PATH": os.environ["PATH"], **more.pop("env", {})}
        return {"argv": argv, "cwd": "/", "env": env, "umask": 0o077, "limit": limit}

    def run(
        self,
        argv: list[str],
        *,
        size: Size = ONE,
        during: Callable[[run_service.Started, threading.Event], None] | None = None,
        **more: Any,
    ) -> Outcome:
        stop = threading.Event()
        started = run_service.begin(
            self.services,
            self.runs,
            self.job(argv, **more),
            size,
            "check",
            "a label",
            stop,
        )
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
    def cancel(_run: run_service.Started, stop: threading.Event) -> None:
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
import os, sys, threading
from pathlib import Path
from harness_core import run_service as r
runs = Path(sys.argv[1]) / "runs"
services = r.UserServices(Path(sys.argv[1]))
job = {"argv": sys.argv[2:], "cwd": "/", "env": {}, "umask": 63, "limit": 60}
stop, find = threading.Event(), r.find
if held := os.environ.get("NOT_YET"):
    # Registered, and this caller has just seen it. It dies before it can hand the job over.
    def seen(*asked):
        run = find(*asked)
        if run is not None and run.state == "active":
            open(held, "w").close()
        return None
    r.find = seen
started = r.begin(services, runs, job, r.Size(1, r.GIB // 4, 0), "check", "", stop)
print("up", flush=True)
r.follow(services, runs, started, stop)
"""


@real
def test_a_killed_caller_leaves_a_folder_and_nothing_alive(world: World) -> None:
    with subprocess.Popen(
        [sys.executable, "-c", CALLER, str(world.folder), *world.child()],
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
@pytest.mark.parametrize("side", ["before it is registered", "after"])
def test_a_job_of_a_caller_that_died_while_starting_never_begins(
    world: World, side: str
) -> None:
    """Its place is given to the next one. So however late its service comes, it must have nothing to run."""
    held, go, ran = (world.folder / name for name in ("held", "go", "ran"))
    env = dict(os.environ)
    if side == "after":
        env["NOT_YET"] = str(held)
        go.touch()
    slow = world.folder / "bin/systemd-run"
    slow.parent.mkdir()
    slow.write_text(
        f"#!/bin/sh\n[ -e {go} ] || touch {held}\nwhile [ ! -e {go} ]; do sleep .02; done\n"
        f'exec {shutil.which("systemd-run")} "$@"  # {world.mark}\n'
    )
    slow.chmod(0o700)
    env["PATH"] = f"{slow.parent}:{env['PATH']}"
    command = ["sh", "-c", f"touch {ran}; sleep 60  # {world.mark}"]
    caller = subprocess.Popen(
        [sys.executable, "-c", CALLER, str(world.folder), *command], env=env
    )
    wait_for(held.exists)
    time.sleep(0.3)
    caller.kill()
    caller.wait()
    if side == "after":
        assert [run.state for run in world.services.runs()] in ([], ["active"])
    go.touch()
    wait_for(lambda: world.left() == 0)
    wait_for(lambda: not any(run.alive for run in world.services.runs()))
    assert not ran.exists()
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
    for text in ("{half", "[]", '{"outcome": "finished"}', None):

        def spoil(
            started: run_service.Started,
            _stop: threading.Event,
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
def test_a_run_cancelled_before_it_has_a_job_never_begins(world: World) -> None:
    ran, stop = world.folder / "ran", threading.Event()
    stop.set()
    job = world.job(["touch", str(ran)])
    started = run_service.begin(world.services, world.runs, job, ONE, "check", "", stop)
    done = run_service.follow(world.services, world.runs, started, stop)
    assert (done.outcome, done.ended) == ("cancelled", True)
    wait_for(lambda: not world.services.runs())
    assert not ran.exists() and not list(world.runs.iterdir())


@real
def test_a_cancel_while_the_manager_is_asked_comes_before_the_job(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The very last moment: the service is active and seen, and the job would be handed over next."""
    ran, stop, look = world.folder / "ran", threading.Event(), run_service.find

    def cancel(services: run_service.Services, unit: str) -> Run | None:
        run = look(services, unit)
        if run is not None and run.state == "active":
            stop.set()
        return run

    monkeypatch.setattr(run_service, "find", cancel)
    job = world.job(["touch", str(ran)])
    started = run_service.begin(world.services, world.runs, job, ONE, "check", "", stop)
    done = run_service.follow(world.services, world.runs, started, stop)
    assert (done.outcome, done.exit_code) == ("cancelled", None)
    wait_for(lambda: not world.services.runs())
    assert not ran.exists()


@real
@pytest.mark.parametrize("why", ["its limit", "a cancel"])
def test_a_launcher_that_hangs_does_not_keep_the_caller(
    world: World, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """systemd-run only tells of the end. Without it the record and the manager still do."""
    monkeypatch.setattr(run_service, "STOP_S", 1)

    def hang(started: run_service.Started, stop: threading.Event) -> None:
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

    def watch(started: run_service.Started, _stop: threading.Event) -> None:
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
    """A unit exists a moment before the manager starts it."""

    class Queued(UserServices):
        looks = 0

        def runs(self) -> list[Run]:
            found = super().runs()
            self.looks += bool(found)
            if self.looks > 3:
                return found
            return [replace(run, state="inactive", alive=False) for run in found]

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

    def look(started: run_service.Started, _stop: threading.Event) -> None:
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

    def manager(started: run_service.Started, _stop: threading.Event) -> None:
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

    def compete(started: run_service.Started, stop: threading.Event) -> None:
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

    started = [
        run_service.begin(
            world.services,
            world.runs,
            world.job(["sleep", "3"]),
            ONE,
            "check",
            str(n),
            threading.Event(),
        )
        for n in range(6)
    ]
    with monkeypatch.context() as patched:
        patched.setattr(subprocess, "run", counting)
        assert sorted(run.label for run in world.services.runs()) == list("012345")
    assert calls == 1
    for run in started:
        done = run_service.follow(world.services, world.runs, run, threading.Event())
        assert done.outcome == "finished"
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
    def next_caller(started: run_service.Started, _stop: threading.Event) -> None:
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
    """What the supervisor wrote still counts. Whether anything is left is then unknown, and said so."""

    def silence(started: run_service.Started, _stop: threading.Event) -> None:
        started.process.wait(20)
        world.services.env["XDG_RUNTIME_DIR"] = "/nowhere"

    before = world.services.env["XDG_RUNTIME_DIR"]
    try:
        done = world.run(argv, during=silence)
    finally:
        world.services.env["XDG_RUNTIME_DIR"] = before
    assert (done.outcome, done.ended) == (said, False)
    run_service.sweep(world.services, world.runs, world.services.runs())
    clean(world)


@real
def test_a_start_nobody_can_see_gets_no_job(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without an answer nobody can tell whether the next caller would count it."""
    monkeypatch.setattr(run_service, "START_S", 3)

    class Blind(UserServices):
        blind = False

        def start(
            self, unit: str, size: Size, purpose: str, label: str, limit: float
        ) -> subprocess.Popen[bytes]:
            self.blind = True
            return super().start(unit, size, purpose, label, limit)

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

        def start(
            self, unit: str, size: Size, purpose: str, label: str, limit: float
        ) -> subprocess.Popen[bytes]:
            self.left = 2
            return super().start(unit, size, purpose, label, limit)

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
    def swap(started: run_service.Started, _stop: threading.Event) -> None:
        started.process.wait(20)
        (world.runs / started.name).rename(world.folder / "moved")
        (world.runs / started.name).mkdir()

    done = world.run(["sh", "-c", "exit 4"], during=swap)
    assert (done.outcome, done.exit_code, done.ended) == ("finished", 4, True)
    assert [entry.name for entry in world.runs.iterdir()] == [done.run]


def test_without_a_manager_nothing_is_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    with pytest.raises(HarnessError, match="room_no_manager"):
        UserServices(tmp_path).runs()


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


@pytest.mark.parametrize("state", ["active", "activating", "deactivating"])
def test_a_living_run_of_unknown_size_stops_every_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """A newer version may describe its runs in another way. Nobody then knows what is left."""
    services = UserServices(tmp_path)
    answering(services, monkeypatch, state, NEWER)
    with pytest.raises(HarnessError, match="room_run_unreadable"):
        services.runs()


@pytest.mark.parametrize(("state", "note"), [("inactive", ""), ("failed", NEWER)])
def test_a_run_that_holds_nothing_stops_no_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str, note: str
) -> None:
    """For a unit it has just dropped, the manager answers with a stub that has only the name."""
    services = UserServices(tmp_path)
    answering(services, monkeypatch, state, note)
    assert services.runs() == []


def test_a_second_place_is_never_taken_from_inside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    place = UserServices(tmp_path).place
    group = f"0::/user.slice/app.slice/harness-run-{place}-{1:016x}.service\n"
    monkeypatch.setattr(Path, "read_text", lambda self: group)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    assert run_service.inside(place) and not run_service.inside("0" * 8)


# The code under this test, and not another copy that the interpreter would find.
TESTED = {"PYTHONPATH": str(Path(run_service.__file__).parents[1])}
INNER = """
import json, os, sys, threading, time
from dataclasses import asdict
from pathlib import Path
from harness_core import run_service as r
from harness_core.errors import HarnessError
out, limit, *argv = sys.argv[1:]
stop = threading.Event()
if limit == "stopped":
    threading.Timer(1, stop.set).start()
if limit == "no groups here":
    os.mkdir = r.Path.mkdir = None
    def refuse(*_a, **_k): raise PermissionError
    r.Path.mkdir = refuse
try:
    done = asdict(r.directly(argv, 1 if limit == "short" else 30, Path("/"), dict(os.environ), stop))
except HarnessError as error:
    done = {"refused": error.code, **error.detail}
groups = [p.name for p in Path("/sys/fs/cgroup" + r._own_group()).glob("inner-*")]
alive = 0
for entry in Path("/proc").iterdir():
    if entry.name.isdigit() and int(entry.name) != os.getpid():
        try: alive += b"INNER-CHILD" in (entry / "cmdline").read_bytes()
        except OSError: pass
Path(out).write_text(json.dumps({**done, "groups": groups, "alive": alive}))
"""


@real
@pytest.mark.parametrize(
    ("limit", "then", "said"),
    [
        ("long", "exit 3", {"outcome": "finished", "exit_code": 3}),
        ("short", "sleep 50", {"outcome": "timed_out", "exit_code": None}),
        ("stopped", "sleep 50", {"outcome": "cancelled", "exit_code": None}),
        (
            "no groups here",
            "exit 3",
            {
                "refused": "room_no_inner_run",
                "instead": "call_the_command_without_the_inner_harness_run",
            },
        ),
    ],
)
def test_a_run_inside_a_run_ends_with_everything_it_started(
    world: World, limit: str, then: str, said: dict[str, Any]
) -> None:
    """Also a child in a session of its own that ignores the end signal. The outer run is still there meanwhile."""
    out = world.folder / "said"
    child = f"trap '' TERM; sleep 60; : INNER-CHILD {world.mark}"
    command = f'setsid sh -c "{child}" & sleep .4; {then}'
    inner = INNER.replace("INNER-CHILD", f"INNER-CHILD {world.mark}")
    done = world.run(
        [sys.executable, "-c", inner, str(out), limit, "sh", "-c", command],
        env=TESTED,
    )
    assert (done.outcome, done.exit_code) == ("finished", 0)
    seen = json.loads(out.read_text())
    assert {key: seen[key] for key in said} == said
    assert (seen["alive"], seen["groups"], seen.get("ended", True)) == (0, [], True)
    clean(world)


@real
def test_an_inner_command_that_is_not_there(world: World) -> None:
    out = world.folder / "said"
    inner = [sys.executable, "-c", INNER, str(out), "long", "/no/such"]
    assert world.run(inner, env=TESTED).exit_code == 0
    seen = json.loads(out.read_text())
    assert (seen["outcome"], seen["reason"]) == ("not_started", "FileNotFoundError")
    assert seen["groups"] == []


@pytest.mark.parametrize("sent", ["nothing", "half", "whole"])
def test_a_job_whose_caller_goes_while_handing_it_over_never_begins(
    tmp_path: Path, sent: str
) -> None:
    """Half a job is none. Behind a whole one the caller has to be there still."""
    ran, address = tmp_path / "ran", tmp_path / "notify"
    job = {
        "argv": ["touch", str(ran)],
        "cwd": "/",
        "env": {"PATH": os.environ["PATH"], "BIG": "x" * 200_000},
        "umask": 63,
        "limit": 30,
        "result": str(tmp_path / "result.json"),
    }
    data = json.dumps(job).encode() + b"\n"
    body = {"nothing": b"", "half": data[:-1], "whole": data}[sent]
    given = tmp_path / "given"
    given.write_bytes(body)
    worker = Path(run_service.__file__).with_name("_room_worker.py")
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock, given.open() as line:
        sock.bind(str(address))
        done = subprocess.run(
            [sys.executable, "-I", str(worker)],
            stdin=line,
            env={"NOTIFY_SOCKET": str(address)},
            timeout=20,
            check=False,
        )
        sock.settimeout(1)
        assert sock.recv(100) == b"READY=1\nWATCHDOG=1"
    assert done.returncode == 0
    assert not ran.exists() and not (tmp_path / "result.json").exists()


def test_the_supervisor_ends_with_its_caller(tmp_path: Path) -> None:
    """Without any manager: an input that closes is enough, and the record says why."""
    address = tmp_path / "notify"
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.bind(str(address))
        sock.settimeout(10)
        worker = Path(run_service.__file__).with_name("_room_worker.py")
        with subprocess.Popen(
            [sys.executable, "-I", str(worker)],
            stdin=subprocess.PIPE,
            env={"NOTIFY_SOCKET": str(address)},
            start_new_session=True,
        ) as process:
            assert process.stdin is not None
            job = {
                "argv": ["sleep", "30"],
                "cwd": "/",
                "env": {"PATH": os.environ["PATH"]},
                "umask": 63,
                "limit": 30,
                "result": str(tmp_path / "result.json"),
            }
            process.stdin.write(json.dumps(job).encode() + b"\n")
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
            assert process.wait(10) == 1
            os.killpg(process.pid, signal.SIGKILL)
    assert json.loads((tmp_path / "result.json").read_text())["outcome"] == "cancelled"
