"""Who may start. The service manager here is a stand-in. The real one is in test_run_service.py."""

import fcntl
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Generator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from harness_core import paths, room
from harness_core.errors import HarnessError
from harness_core.room import Ceiling, Reading
from harness_core.run_service import GIB, Outcome, Run, Size, UserServices, unheld

ONE = Size(1, GIB, 0)
ONE_CORE = "[room]\ncores = 1\nmemory_gb = 1\ndisk_gb = 1\n"
SETTINGS = "[room]\ncores = 4\nmemory_gb = 8\ndisk_gb = 8\n"


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> paths.HarnessPaths:
    for key in tuple(os.environ):
        if key.startswith("XDG_") and key != "XDG_RUNTIME_DIR":
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    # The settings are held against the machine, and the one under the test may be small.
    asked = os.sysconf

    def sixteen_gb(name: str | int) -> int:
        size = 16 * GIB // asked("SC_PAGE_SIZE")
        return size if name == "SC_PHYS_PAGES" else asked(name)

    def all_eight(_pid: int) -> set[int]:
        return set(range(8))

    monkeypatch.setattr(os, "cpu_count", lambda: 8)
    monkeypatch.setattr(os, "sched_getaffinity", all_eight)
    monkeypatch.setattr(os, "sysconf", sixteen_gb)
    (tmp_path / "home/.config/agent-harness").mkdir(parents=True)
    found = paths.resolve()
    settings(found, SETTINGS)
    return found


def settings(config: paths.HarnessPaths, text: str) -> None:
    config.host_toml.write_text(text)


def held(cores: int = 1, **changes: Any) -> Run:
    base = Run(
        unit=f"harness-run-00000000-{changes.pop('id', 1):016x}.service",
        size=Size(cores, GIB, GIB),
        purpose="check",
        label="",
        state="active",
        result="success",
        alive=True,
        age=600.0,
        cpu_ns=0,
    )
    return replace(base, **changes)


def look(at: float = 0.0, idle: float = 0.0, **changes: Any) -> Reading:
    base = Reading(
        at=at, idle=idle, cpus=8, memory=64 * GIB, load=0.0, disk=64 * GIB, usage={}
    )
    return replace(base, **changes)


class Stand:
    """A stand-in for the service manager: a plain process per run, listed while it lives."""

    place = "0" * 8

    WORKER = (
        "import json,os,sys,time\n"
        "job=json.loads(sys.stdin.buffer.readline())\n"
        "time.sleep(float(job['argv'][0]))\n"
        "open(job['result'],'w').write(json.dumps({'outcome':'finished','exit_code':0,'reason':'','ran_s':0}))\n"
    )

    def __init__(self) -> None:
        self.guard = threading.Lock()
        self.live: dict[str, tuple[Run, subprocess.Popen[bytes]]] = {}
        self.fixed: list[Run] = []
        self.order: list[str] = []
        self.peak = self.calls = 0
        self.slow = 0.0
        self.forgotten: list[str] = []

    def runs(self) -> list[Run]:
        with self.guard:
            self.calls += 1
            for unit, (_, process) in list(self.live.items()):
                if process.poll() is not None:
                    del self.live[unit]
            return [run for run, _ in self.live.values()] + self.fixed

    def start(
        self, unit: str, size: Size, purpose: str, label: str, limit: float
    ) -> subprocess.Popen[bytes]:
        process = subprocess.Popen(
            [sys.executable, "-I", "-S", "-c", self.WORKER], stdin=subprocess.PIPE
        )
        time.sleep(self.slow)
        with self.guard:
            run = held(size.cores, unit=unit, size=size, purpose=purpose, label=label)
            self.live[unit] = (run, process)
            self.order.append(label)
            busy = sum(
                run.size.cores for run, p in self.live.values() if p.poll() is None
            )
            self.peak = max(self.peak, busy)
        return process

    def stop(self, unit: str) -> None:
        pytest.fail("nothing here has to be stopped")

    def forget(self, units: Sequence[str]) -> None:
        self.forgotten.extend(units)


def quiet(_folder: Path, runs: Sequence[Run]) -> Reading:
    """A machine that is always idle, whatever the one under the test is doing."""
    now = time.monotonic()
    return look(now, idle=now * 1000, usage={run.unit: 0 for run in runs})


def ask(place: room.Room, seconds: float = 0, **changes: Any) -> Outcome:
    options: dict[str, Any] = {
        "size": ONE,
        "purpose": "check",
        "limit": 60,
        "wait": 60,
        "cwd": Path("/"),
        "env": {},
    }
    return place.run([str(seconds)], **{**options, **changes})


# --- what a machine gives ---------------------------------------------------------------------------------------------


def test_a_machine_without_settings_gives_a_quarter(config: paths.HarnessPaths) -> None:
    config.host_toml.unlink()
    limits = room.ceiling(config)
    assert not limits.configured
    assert limits.size.cores == max(1, (os.cpu_count() or 1) // 4)
    assert limits.pause == config.home / "check-room/pause"


@pytest.mark.parametrize(
    ("text", "key"),
    [
        ("[room]\ncores = 0\nmemory_gb = 1\ndisk_gb = 1\n", "cores"),
        ("[room]\ncores = 100000\nmemory_gb = 1\ndisk_gb = 1\n", "cores"),
        ("[room]\ncores = 1.5\nmemory_gb = 1\ndisk_gb = 1\n", "cores"),
        ("[room]\ncores = true\nmemory_gb = 1\ndisk_gb = 1\n", "cores"),
        ("[room]\ncores = 1\ndisk_gb = 1\n", "memory_gb"),
        ("[room]\ncores = 1\nmemory_gb = 1\ndisk_gb = -1\n", "disk_gb"),
        (SETTINGS + "max_load = nan\n", "max_load"),
        (SETTINGS + "max_load = inf\n", "max_load"),
        (SETTINGS + "max_load = 3\n", "cores"),
        (ONE_CORE.replace("disk_gb = 1", "disk_gb = 999999999"), "disk_gb"),
        (ONE_CORE.replace("disk_gb = 1", "disk_gb = inf"), "disk_gb"),
        (ONE_CORE.replace("memory_gb = 1", "memory_gb = 1e308"), "memory_gb"),
        (ONE_CORE + "keep_free_disk_gb = 1e308\n", "keep_free_disk_gb"),
        (ONE_CORE + "keep_free_memory_gb = -0.5\n", "keep_free_memory_gb"),
        (ONE_CORE + 'pause_file = "/a\\u0000b"\n', "pause_file"),
        (ONE_CORE + 'pause_file = "/a\\nb"\n', "pause_file"),
        # Each of the two is possible, and both together never are.
        (ONE_CORE + "keep_free_memory_gb = 15.5\n", "memory_gb"),
        (ONE_CORE + "keep_idle_cores = 8\n", "cores"),
        (ONE_CORE + 'only_on_cpus = "0"\nkeep_idle_cores = 1\n', "cores"),
        (SETTINGS + "core = 3\n", "unknown_setting"),
        (SETTINGS + 'pause_file = "pause"\n', "pause_file"),
        (SETTINGS + 'only_on_cpus = "0-2"\n', "only_on_cpus"),
        (SETTINGS + 'only_on_cpus = "3-0"\n', "only_on_cpus"),
        (SETTINGS + 'only_on_cpus = "0-9999"\n', "only_on_cpus"),
        (SETTINGS + 'only_on_cpus = ""\n', "only_on_cpus"),
        (SETTINGS + "only_on_cpus = 4\n", "only_on_cpus"),
        (SETTINGS + "keep_idle_cores = -1\n", "keep_idle_cores"),
        (SETTINGS + "keep_idle_cores = 9999\n", "keep_idle_cores"),
        (SETTINGS + "max_disk_wait = 0\n", "max_disk_wait"),
        (SETTINGS + "max_disk_wait = 101\n", "max_disk_wait"),
        ("room = 3\n", "room"),
    ],
)
def test_a_wrong_setting_is_refused_by_name(
    config: paths.HarnessPaths, text: str, key: str
) -> None:
    settings(config, text)
    with pytest.raises(HarnessError) as err:
        room.ceiling(config)
    assert (err.value.code, err.value.detail["key"]) == ("room_settings_invalid", key)


@pytest.mark.parametrize(
    ("kept", "setting", "together"),
    [
        ({0, 1}, "", {0, 1}),
        ({0, 1}, "1-2", {1}),
        ({0}, "1-2", set[int]()),
    ],
)
def test_a_run_is_measured_and_started_on_the_same_processors(
    config: paths.HarnessPaths,
    monkeypatch: pytest.MonkeyPatch,
    kept: set[int],
    setting: str,
    together: set[int],
) -> None:
    """Where the caller is kept and where the machine wants runs. What the two leave has to be enough."""

    def affinity(_pid: int) -> set[int]:
        return kept

    monkeypatch.setattr(os, "sched_getaffinity", affinity)
    settings(
        config,
        ONE_CORE.replace("cores = 1", "cores = 2")
        + (f'only_on_cpus = "{setting}"\n' if setting else ""),
    )
    place = room.Room(config)
    assert isinstance(place.services, UserServices)
    assert place.cpus == together
    if together:
        assert place.services.cpus == together
        assert place.read(place.folder, []).cpus == len(together)
    stand = Stand()
    place = room.Room(config, services=stand, read=quiet)
    if len(together) < 2:
        with pytest.raises(HarnessError) as error:
            ask(place, size=Size(2, GIB, 0))
        assert error.value.code == "room_too_few_processors"
        assert error.value.detail == {"cores": 2, "processors": len(together)}
        assert not stand.order


def test_runs_can_be_kept_on_some_processors(config: paths.HarnessPaths) -> None:
    """Only their idle time counts then. The others may be idle or not."""
    settings(config, SETTINGS + 'only_on_cpus = "0,1-3"\n')
    place = room.Room(config)
    assert isinstance(place.services, UserServices)
    assert place.services.cpus == place.cpus == {0, 1, 2, 3}
    assert place.read(place.folder, []).cpus == 4
    stat = "cpu 0 0 0 70 7 0\ncpu0 0 0 0 10 1 0\ncpu1 0 0 0 20 2 0\ncpu10 0 0 0 40 4 0\nintr 5\n"
    assert room.idle_ticks(stat, frozenset()) == 77
    assert room.idle_ticks(stat, room.cpu_ids("1")) == 22
    assert room.idle_ticks(stat, room.cpu_ids("0-1")) == 33


def test_the_share_against_a_login_session_is_read(tmp_path: Path) -> None:
    def weigh(name: str, text: str) -> None:
        (tmp_path / name).mkdir(exist_ok=True)
        (tmp_path / name / "cpu.weight").write_text(text)

    assert room.against_sessions(tmp_path) is None
    weigh(f"user@{os.getuid()}.service", "1000\n")
    assert room.against_sessions(tmp_path) == 10
    weigh("session-1.scope", "200\n")
    assert room.against_sessions(tmp_path) == 10
    weigh("session-2.scope", "50\n")
    (tmp_path / "session-3.scope").mkdir()
    assert room.against_sessions(tmp_path) == 20


# --- one decision -----------------------------------------------------------------------------------------------------

LIMITS = Ceiling(Size(4, 8 * GIB, 8 * GIB), Path("/pause"), True)
IDLE = (look(0.0, 0.0), look(1.0, 8.0))


@pytest.mark.parametrize(
    ("why", "size", "limits", "runs", "before", "now"),
    [
        ("", ONE, LIMITS, [], *IDLE),
        ("", ONE, LIMITS, [held(3)], look(usage={held().unit: 0}), look(1.0, 8.0)),
        ("cores_taken", ONE, LIMITS, [held(4)], *IDLE),
        ("cores_taken", Size(2, 1, 0), LIMITS, [held(2), held(1, id=2)], *IDLE),
        ("memory_taken", Size(1, 8 * GIB, 0), LIMITS, [held()], *IDLE),
        ("disk_taken", Size(1, GIB, 8 * GIB), LIMITS, [held()], *IDLE),
        # A run that is over holds nothing. One that has ended but still has a process does.
        ("", Size(4, GIB, 0), LIMITS, [held(4, alive=False, state="failed")], *IDLE),
        ("cores_taken", ONE, LIMITS, [held(4, alive=True, state="failed")], *IDLE),
        # Free memory and disk are promised to the runs that are there already.
        (
            "memory_in_use",
            ONE,
            replace(LIMITS, keep_memory=2 * GIB),
            [held()],
            IDLE[0],
            look(1.0, 8.0, memory=3 * GIB),
        ),
        (
            "disk_in_use",
            Size(1, GIB, GIB),
            replace(LIMITS, keep_disk=2 * GIB),
            [held()],
            IDLE[0],
            look(1.0, 8.0, disk=3 * GIB),
        ),
        (
            "load_limit",
            ONE,
            replace(LIMITS, max_load=5),
            [],
            IDLE[0],
            look(1, 8, load=4.5),
        ),
        (
            "",
            ONE,
            replace(LIMITS, max_load=5),
            [held(age=600)],
            look(usage={held().unit: 0}),
            look(1, 8, load=3.9),
        ),
        # The load of a run that has just begun is not in the reading yet.
        (
            "load_limit",
            ONE,
            replace(LIMITS, max_load=5),
            [held(age=0)],
            IDLE[0],
            look(1, 8, load=3.9),
        ),
        ("measuring", ONE, LIMITS, [], look(0.0), look(11.0, 88.0)),
        ("measuring", ONE, LIMITS, [], look(0.8, 7.0), look(1.0, 8.0)),
        ("cores_in_use", ONE, LIMITS, [], look(0.0, 0.0), look(1.0, 0.5)),
        # Three idle cores are promised to a run of three that has only started.
        ("cores_in_use", ONE, LIMITS, [held(3)], look(0.0, 0.0), look(1.0, 3.5)),
        (
            "",
            ONE,
            LIMITS,
            [held(3, cpu_ns=3_000_000_000)],
            look(usage={held().unit: 0}),
            look(1.0, 1.5, usage={held().unit: 3_000_000_000}),
        ),
    ],
)
def test_one_decision_charges_everything(
    why: str,
    size: Size,
    limits: Ceiling,
    runs: list[Run],
    before: Reading,
    now: Reading,
) -> None:
    assert room.obstacle(size, limits, runs, before, now) == why


@pytest.mark.parametrize(
    ("why", "limits", "runs", "waited", "minute"),
    [
        ("", {}, [], 99, None),
        ("", {"disk_wait": 10}, [], 10, None),
        ("disk_wait_limit", {"disk_wait": 10}, [], 10.1, None),
        ("", {"keep_idle": 2}, [], 0, 3.0),
        ("idle_limit", {"keep_idle": 2}, [], 0, 2.9),
        ("minute_unknown", {"keep_idle": 2}, [], 0, None),
        # A run of two that began 30 seconds ago is in the last minute with one core only.
        ("idle_limit", {"keep_idle": 2}, [held(2, age=30)], 0, 3.9),
        ("", {"keep_idle": 2}, [held(2, age=30)], 0, 4.1),
        ("", {"keep_idle": 2}, [held(2, age=600)], 0, 3.1),
    ],
)
def test_limits_over_the_last_minute(
    why: str, limits: dict[str, Any], runs: list[Run], waited: float, minute: float
) -> None:
    now = look(1.0, 8.0, disk_wait=waited)
    said = room.obstacle(ONE, replace(LIMITS, **limits), runs, IDLE[0], now, minute)
    assert said == why


def test_the_last_minute_is_known_from_what_others_saw(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    def minute(at: float, idle: float) -> float | None:
        return room.Room(config, services=Stand())._minute(look(at, idle))  # pyright: ignore[reportPrivateUsage]

    assert minute(1000, 0) is None
    assert minute(1002, 500) is None  # Too soon after the last look to be kept.
    assert minute(1030, 60) is None
    assert minute(1060, 240) == 4
    assert minute(1090, 420) == 6  # Seen from 1030, not from 1000.
    assert minute(1300, 999) is None  # All of it is too old.
    assert minute(1360, 1119) == 2
    (config.state / "room/1/looks").write_text("{half")
    assert minute(1361, 1121) is None
    assert minute(1421, 1181) == 1
    # Somebody who is kept to fewer processors looks at those, and does not disturb the others.
    with monkeypatch.context() as kept:

        def first(_pid: int) -> set[int]:
            return {0}

        kept.setattr(os, "sched_getaffinity", first)
        assert minute(1421, 7) is None
    assert minute(1422, 1182) == 1
    # After a restart the clock and the count begin again.
    boot = config.home / "boot"
    boot.write_text("another\n")
    monkeypatch.setattr(room, "_BOOT", boot)
    assert minute(1481, 9999) is None


def test_both_limits_are_off_unless_set_and_are_passed_on(
    config: paths.HarnessPaths,
) -> None:
    assert (room.ceiling(config).keep_idle, room.ceiling(config).disk_wait) == (0, None)
    settings(config, ONE_CORE + "keep_idle_cores = 1.5\nmax_disk_wait = 10\n")
    assert (room.ceiling(config).keep_idle, room.ceiling(config).disk_wait) == (1.5, 10)


def test_a_limit_that_cannot_be_measured_is_refused(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    line = "some avg10=0.40 avg60=12.57 avg300=2.32 total=90623946878\nfull avg10=0.01 avg60=0.10 avg300=0 total=6\n"
    assert room.disk_wait(line) == 12.57
    settings(config, SETTINGS + "max_disk_wait = 10\n")
    monkeypatch.setattr(room, "_DISK_WAIT", config.home / "nowhere")
    with pytest.raises(HarnessError, match="not_measured_by_this_kernel"):
        room.ceiling(config)


def test_a_caller_without_patience_does_not_wait_for_the_minute(
    config: paths.HarnessPaths,
) -> None:
    settings(config, ONE_CORE + "keep_idle_cores = 1\n")
    stand = Stand()
    done = ask(room.Room(config, services=stand, read=quiet), wait=0.3)
    assert (done.outcome, done.reason) == ("no_room", "minute_unknown")
    assert done.waited_s < 5 and not stand.order


# --- the line and the gate --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("sizes", [(1,), (1, 2, 3)])
def test_many_callers_at_once_never_take_more_than_there_is(
    config: paths.HarnessPaths, sizes: tuple[int, ...]
) -> None:
    stand = Stand()
    place = room.Room(config, services=stand, read=quiet)
    asks = [Size(sizes[n % len(sizes)], GIB, 0) for n in range(12)]
    with ThreadPoolExecutor(12) as pool:
        jobs = [pool.submit(ask, place, 1.5, size=size) for size in asks]
        done = [job.result() for job in jobs]
    assert {row.outcome for row in done} == {"finished"}
    assert stand.peak == 4
    assert not list((place.folder / "waiting").iterdir())
    assert not list((place.folder / "runs").iterdir())


def test_who_comes_while_another_starts_counts_it(config: paths.HarnessPaths) -> None:
    """A release goes before a check in line. The gate keeps it from deciding at the same moment.

    The lock of the pause would keep it out as well, but would call that a pause, and nobody asked for one.
    """
    stand = Stand()
    stand.slow = 1.5  # Long enough for the other to look twice and to decide.
    said: list[str] = []
    place = room.Room(config, services=stand, read=quiet)
    whole = Size(4, GIB, 0)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(ask, place, 2, size=whole, label="check")
        wait_for(lambda: any(place.runs.iterdir()))
        options: dict[str, Any] = {"size": whole, "label": "then"}
        options |= {"purpose": "release", "tell": said.append}
        then = pool.submit(ask, place, **options)
        assert {job.result(20).outcome for job in (first, then)} == {"finished"}
    assert stand.order == ["check", "then"] and stand.peak == 4
    assert "cores_taken" in said and "paused" not in said


def ticket(place: room.Room, name: str, *, living: bool) -> Generator[Path]:
    path = place.folder / "waiting" / name
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    if living:
        fcntl.flock(fd, fcntl.LOCK_EX)
    else:
        os.close(fd)
    yield path
    if living:
        os.close(fd)


def test_dead_callers_in_front_never_open_the_way_past_a_living_one(
    config: paths.HarnessPaths,
) -> None:
    """Two dead ones between the first and the last used to wake the last one."""
    place = room.Room(config, services=Stand(), read=quiet)
    names = [f"1-{n:012d}-{n:016x}" for n in range(1, 5)]
    first, dead, gone, last = (
        ticket(place, name, living=name in (names[0], names[3])) for name in names
    )
    head = next(first)
    for item in (dead, gone):
        next(item)
    mine = next(last)
    assert place._ahead(mine) == head  # pyright: ignore[reportPrivateUsage]
    assert sorted(p.name for p in head.parent.iterdir()) == [names[0], names[3]]
    # A follower that looks at a dead place holds its lock for a moment. Nobody may be let past by that.
    release = next(ticket(place, f"0-{9:012d}-{9:016x}", living=True))
    assert place._ahead(mine) == head and place._ahead(head) == release  # pyright: ignore[reportPrivateUsage]


def wait_for(check: Callable[[], bool], seconds: float = 20) -> None:
    until = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < until, "nothing happened"
        time.sleep(0.02)


def test_a_release_goes_first_and_the_others_in_their_order(
    config: paths.HarnessPaths,
) -> None:
    stand = Stand()
    place = room.Room(config, services=stand, read=quiet)
    whole = Size(4, GIB, 0)
    line = place.folder / "waiting"
    with ThreadPoolExecutor(6) as pool:
        jobs = [pool.submit(ask, place, 1.5, size=whole, label="running")]
        wait_for(lambda: stand.order == ["running"])
        for n, (label, purpose) in enumerate(
            [("c1", "check"), ("c2", "check"), ("h", "hand-in"), ("r", "release")], 1
        ):
            jobs.append(
                pool.submit(ask, place, 0, size=whole, label=label, purpose=purpose)
            )
            wait_for(lambda n=n: len(list(line.iterdir())) == n)
        assert {job.result().outcome for job in jobs} == {"finished"}
    assert stand.order == ["running", "r", "h", "c1", "c2"]


def test_the_work_of_waiting_does_not_grow_with_the_line(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    counted: list[tuple[int, int]] = []
    for size in (1, 1000):
        stand = Stand()
        place = room.Room(config, services=stand, read=quiet)
        line = place.folder / "waiting"
        keep = [ticket(place, f"0-{n:012d}-{n:016x}", living=True) for n in range(size)]
        for item in keep:
            next(item)
        looks = 0
        original = unheld

        def free(path: Path) -> bool:
            nonlocal looks
            looks += 1
            return original(path)

        with monkeypatch.context() as patched:
            patched.setattr(room, "unheld", free)
            assert ask(place, wait=0).outcome == "no_room"
        counted.append((looks, stand.calls))
        for item in keep:
            next(item, None)
        shutil.rmtree(line)
        line.mkdir(mode=0o700)
    assert counted[0] == counted[1]


def test_no_room_and_too_large_are_said_apart(config: paths.HarnessPaths) -> None:
    stand = Stand()
    stand.fixed = [held(4)]
    place = room.Room(config, services=stand, read=quiet)
    heard: list[str] = []
    done = ask(place, wait=0.3, tell=heard.append)
    assert (done.outcome, done.reason, done.exit_code) == (
        "no_room",
        "cores_taken",
        None,
    )
    assert heard and not stand.order
    with pytest.raises(HarnessError, match="room_too_large"):
        ask(place, size=Size(5, GIB, 0))


def test_a_cancel_during_the_last_look_starts_nothing(
    config: paths.HarnessPaths,
) -> None:
    stand, stop = Stand(), threading.Event()
    looks = 0

    def read(folder: Path, runs: Sequence[Run]) -> Reading:
        nonlocal looks
        looks += 1
        if looks == 2:
            stop.set()
        return look(time.monotonic() + looks, idle=looks * 1000)

    done = ask(room.Room(config, services=stand, read=read), cancelled=stop)
    assert done.outcome == "cancelled" and looks == 2 and not stand.order


def test_the_disk_is_looked_at_where_the_work_is(
    config: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The folder of the room may lie on another file system. Each has its own free space and its own size."""
    settings(
        config,
        ONE_CORE.replace("disk_gb = 1", "disk_gb = 50") + "keep_free_disk_gb = 10\n",
    )
    work, real = tmp_path / "work", os.statvfs
    work.mkdir()
    block = real(tmp_path).f_frsize
    free, total = 5, 1000

    def volumes(path: Any) -> Any:
        if Path(path) != work:
            return real(path)
        whole = list(real(path))
        whole[2], whole[4] = total * GIB // block, free * GIB // block
        return os.statvfs_result(whole)

    monkeypatch.setattr(os, "statvfs", volumes)
    seen: list[float] = []

    def read(folder: Path, runs: Sequence[Run]) -> Reading:
        seen.append(room.read_machine(folder, runs).disk / GIB)
        return replace(quiet(folder, runs), disk=int(seen[-1] * GIB))

    stand = Stand()
    place = room.Room(config, services=stand, read=read)
    size = Size(1, GIB, GIB)
    assert ask(place, size=size, cwd=work, wait=0.3).reason == "disk_in_use"
    assert {round(gb) for gb in seen} == {free}
    free = 20
    assert ask(place, size=size, cwd=work).outcome == "finished"
    total = 40
    with pytest.raises(HarnessError, match="room_disk_never_enough"):
        ask(place, size=Size(1, GIB, 35 * GIB), cwd=work)
    with pytest.raises(HarnessError, match="room_no_such_folder"):
        ask(place, cwd=tmp_path / "gone")


@pytest.mark.parametrize("change", ["pause", "smaller", "broken", "processors"])
def test_who_waits_goes_by_what_the_machine_says_now(
    config: paths.HarnessPaths, change: str
) -> None:
    """The settings may be an hour older than the decision."""
    settings(config, ONE_CORE.replace("cores = 1", "cores = 2"))
    stand, stop = Stand(), threading.Event()
    stand.fixed = [held(2)]
    place = room.Room(config, services=stand, read=quiet)
    pause = config.home / "another/pause"
    pause.parent.mkdir()
    said: list[str] = []
    with pause.open("w") as other, ThreadPoolExecutor(1) as pool:
        fcntl.flock(other, fcntl.LOCK_SH)
        job = pool.submit(
            ask, place, size=Size(2, GIB, 0), cancelled=stop, tell=said.append
        )
        wait_for(lambda: "cores_taken" in said)
        two = ONE_CORE.replace("cores = 1", "cores = 2")
        text = {
            "pause": two + 'pause_file = "~/another/pause"\n',
            "smaller": ONE_CORE,
            "broken": "[rooom]\n",
            "processors": two + 'only_on_cpus = "0-1"\n',
        }[change]
        config.host_toml.write_text(text)
        stand.fixed = []
        if change == "pause":
            wait_for(lambda: "paused" in said)
            stop.set()
            assert job.result(10).outcome == "cancelled"
        elif change == "processors":
            # What was seen of the others says nothing about these two, so they are looked at first.
            assert job.result(10).outcome == "finished"
            assert said[-1] == "measuring" and len(stand.order) == 1
            return
        else:
            code = "host_settings_invalid" if change == "broken" else "room_too_large"
            with pytest.raises(HarnessError, match=code):
                job.result(10)
    assert not stand.order


def test_a_caller_that_gives_up_leaves_the_line(config: paths.HarnessPaths) -> None:
    stand = Stand()
    stand.fixed = [held(4)]
    place = room.Room(config, services=stand, read=quiet)
    stop = threading.Event()
    with ThreadPoolExecutor(1) as pool:
        job = pool.submit(ask, place, cancelled=stop)
        wait_for(lambda: bool(list((place.folder / "waiting").iterdir())))
        stop.set()
        assert job.result(10).outcome == "cancelled"
    assert not list((place.folder / "waiting").iterdir()) and not stand.order


# --- the pause of another project ---------------------------------------------------------------------------------------


def test_a_strangers_flock_holds_every_start(config: paths.HarnessPaths) -> None:
    """The command another project puts in front of its own, with nothing of ours in it."""
    stand = Stand()
    place = room.Room(config, services=stand, read=quiet)
    pause = place.limits.pause
    pause.parent.mkdir()
    with subprocess.Popen(
        ["flock", "-s", "-o", str(pause), "sleep", "60"], start_new_session=True
    ) as other:
        try:
            wait_for(lambda: pause.exists() and not unheld(pause))
            done = ask(place, wait=0.3)
            assert (done.outcome, done.reason) == ("no_room", "paused")
            assert not stand.order and place.view()["paused"]
        finally:
            os.killpg(other.pid, signal.SIGKILL)
    assert ask(place).outcome == "finished"


def test_an_unreadable_pause_means_no_start(config: paths.HarnessPaths) -> None:
    stand = Stand()
    place = room.Room(config, services=stand, read=quiet)
    place.limits.pause.mkdir(parents=True)
    with pytest.raises(HarnessError, match="room_pause_unreadable"):
        ask(place)
    assert not stand.order


# --- leftovers ----------------------------------------------------------------------------------------------------------


def test_only_the_folders_of_dead_callers_are_cleared(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    stand = Stand()
    place = room.Room(config, services=stand, read=quiet)
    runs = place.folder / "runs"
    dead, living, serving = f"{1:016x}", f"{2:016x}", f"{3:016x}"
    for name in (dead, living, serving, "notes"):
        (runs / name).mkdir()
        (runs / name / "file").write_text("x")
    (runs / f"{4:016x}").symlink_to(tmp_path)
    stand.fixed = [
        held(id=3),
        held(id=1, state="failed", alive=False),
    ]
    fd = os.open(runs / living, os.O_RDONLY)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        assert ask(place).outcome == "finished"
        assert {p.name for p in runs.iterdir()} == {
            living,
            serving,
            "notes",
            f"{4:016x}",
        }
        # What cannot be told apart is shown and takes no room.
        assert "notes" in place.view()["leftovers"]
        assert stand.forgotten == [held(id=1).unit]
    finally:
        os.close(fd)
