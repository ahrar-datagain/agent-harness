"""Who may start. The service manager here is a stand-in. The real one is in test_run_service.py."""

import fcntl
import json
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

from harness_core import paths, room, run_service
from harness_core.errors import HarnessError
from harness_core.room import Ceiling, Reading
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
    unheld,
)

ONE = Size(1, GIB, 0)
ONE_AND_DISK = Size(1, GIB, GIB)


def given(cores: object = 1, **more: object) -> str:
    """All settings as they stand in the file. What is not named is off."""
    rows: dict[str, object] = {"cores": cores, "memory_gb": 1, "disk_gb": 1}
    rows |= {name: '"off"' for name in room.SETTINGS[3:-2]}
    rows |= {"pause_file": '"~/check-room/pause"', **more}
    rows["end"] = more.get("end", "true")
    return "\n".join(["[room]", *(f"{k} = {v}" for k, v in rows.items())]) + "\n"


SETTINGS = given(4, memory_gb=8, disk_gb=8)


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
    monkeypatch.setattr(os, "sched_getaffinity", all_eight, raising=False)
    monkeypatch.setattr(os, "sysconf", sixteen_gb)
    online = tmp_path / "online"
    online.write_text("0-7\n")
    monkeypatch.setattr(room, "_ONLINE", online)
    # These tests may themselves be in a run. The refusal has a test of its own.
    monkeypatch.setattr(room, "outside", lambda: None)
    # None of the runs here has a group. The folder in which it would be is there, so that is an end.
    monkeypatch.setattr(run_service, "_CGROUPS", str(tmp_path / "groups"))
    Path(run_service.group_of("x")).parent.mkdir(parents=True)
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
        "import json,sys,time\n"
        "job=json.loads(sys.stdin.buffer.readline())\n"
        "time.sleep(float(job['command']['argv'][0]))\n"
        "row={'outcome':'finished','exit_code':0,'reason':'','ran_s':0.0,'looked':False,'over':True}\n"
        "open(sys.argv[1]+'/result.json','w').write(json.dumps(row))\n"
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

    def start(self, unit: str, ask: Ask, folder: Path) -> subprocess.Popen[bytes]:
        process = subprocess.Popen(
            [sys.executable, "-I", "-S", "-c", self.WORKER, str(folder)],
            stdin=subprocess.PIPE,
            bufsize=0,
        )
        time.sleep(self.slow)
        with self.guard:
            more: dict[str, Any] = {"size": ask.size, "label": ask.label}
            more |= {"purpose": ask.purpose}
            run = held(ask.size.cores, unit=unit, **more)
            self.live[unit] = (run, process)
            self.order.append(ask.label)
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
    how = {k: changes.pop(k) for k in ("stop", "tell", "begun") if k in changes}
    work = Work(Step("command", [str(seconds)], Path("/"), {}), 60)
    options: dict[str, Any] = {"folder": Path("/"), "size": ONE, "wait": 60, **changes}
    return place.run(Ask(work, **options), **how)


# --- what a machine gives ---------------------------------------------------------------------------------------------


def test_a_machine_that_has_said_nothing_runs_nothing(
    config: paths.HarnessPaths,
) -> None:
    """It shows the lines, and writes them where there is no file yet. In one that is there somebody may be writing."""
    config.host_toml.write_text('[report]\nto = "~/a"')
    with pytest.raises(HarnessError, match="room_not_set"):
        room.Room(config)
    lines = room.look(config)["not_set"]
    assert [row.split(" = ")[0] for row in lines.splitlines()[1:]] == [*room.SETTINGS]
    room.set_up(config)
    assert config.host_toml.read_text() == '[report]\nto = "~/a"'
    config.host_toml.unlink()
    for _ in range(2):
        room.set_up(config)
        assert config.host_toml.read_text() == lines
    limits = room.ceiling(config)
    assert (limits.size.cores, limits.size.memory) == (2, 4 * GIB)
    assert limits.pause == config.home / "check-room/pause"
    assert "ceiling" in room.look(config)


def test_a_file_that_was_cut_off_is_never_a_wider_limit(
    config: paths.HarnessPaths,
) -> None:
    """At every single character, also in the middle of a number."""
    limits = {"max_load": 28, "keep_free_disk_gb": 16, "only_on_cpus": '"0-4"'}
    text = given(4, pause_file='"~/another"', **limits)
    assert text.splitlines()[-1] == "end = true"
    for end in range(len(text) - 1):
        settings(config, text[:end])
        with pytest.raises(HarnessError):
            room.ceiling(config)
    settings(config, text[:-1])
    assert room.ceiling(config).keep_disk == 16 * GIB


def test_a_line_that_is_missing_is_never_a_wider_limit(
    config: paths.HarnessPaths,
) -> None:
    """Also in the middle, where the mark at the end is still there."""
    rows = given().splitlines()
    for name in room.SETTINGS:
        settings(config, "\n".join(x for x in rows if not x.startswith(f"{name} =")))
        with pytest.raises(HarnessError) as error:
            room.ceiling(config)
        assert error.value.detail == {"key": name, "reason": "missing"}


@pytest.mark.parametrize(
    ("text", "key"),
    [
        (given(0), "cores"),
        (given(100000), "cores"),
        (given(1.5), "cores"),
        (given("true"), "cores"),
        (given('"off"'), "cores"),
        (given(memory_gb='"off"'), "memory_gb"),
        (given(disk_gb=-1), "disk_gb"),
        (given(max_load="nan"), "max_load"),
        (given(max_load="inf"), "max_load"),
        (given(disk_gb=999999999), "disk_gb"),
        (given(disk_gb="inf"), "disk_gb"),
        (given(memory_gb="1e308"), "memory_gb"),
        (given(keep_free_disk_gb="1e308"), "keep_free_disk_gb"),
        (given(keep_free_memory_gb=-0.5), "keep_free_memory_gb"),
        (given(pause_file='"/a\\u0000b"'), "pause_file"),
        (given(pause_file='"/a\\nb"'), "pause_file"),
        (given(pause_file='"pause"'), "pause_file"),
        (given(pause_file=3), "pause_file"),
        # Each of the two is possible, and both together never are.
        (given(keep_free_memory_gb=15.5), "memory_gb"),
        (given(keep_idle_cores=8), "cores"),
        # Eight are never idle at once. So together the two have to leave a little.
        (given(keep_idle_cores=7), "cores"),
        (given(keep_idle_cores=6.5), ""),
        (given(only_on_cpus='"0"', keep_idle_cores=1), "cores"),
        (given(4, max_load=4), "cores"),
        (given(core=3), "unknown_setting"),
        (given(shared_sets='"no"'), "shared_sets"),
        (given(4, only_on_cpus='"0-2"'), "only_on_cpus"),
        (given(only_on_cpus='"3-0"'), "only_on_cpus"),
        (given(only_on_cpus='"0-9999"'), "only_on_cpus"),
        (given(only_on_cpus='""'), "only_on_cpus"),
        (given(only_on_cpus=4), "only_on_cpus"),
        (given(keep_idle_cores=-1), "keep_idle_cores"),
        (given(keep_idle_cores=9999), "keep_idle_cores"),
        (given(max_disk_wait=0), "max_disk_wait"),
        (given(max_disk_wait=101), "max_disk_wait"),
        (given(end="false"), "end"),
        (given().replace("end = true\n", "") + "end = true\n[machines]\n", ""),
        ("[room]\nend = true\n" + given()[7:].replace("end = true\n", ""), "end"),
        ("room = 3\n", "room"),
    ],
)
def test_a_wrong_setting_is_refused_by_name(
    config: paths.HarnessPaths, text: str, key: str
) -> None:
    settings(config, text)
    if not key:
        assert room.ceiling(config).size == ONE_AND_DISK
        return
    with pytest.raises(HarnessError) as err:
        room.ceiling(config)
    assert (err.value.code, err.value.detail["key"]) == ("room_settings_invalid", key)


def test_the_settings_on_the_page_can_be_used_as_they_stand(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = Path(__file__).parents[3] / "docs" / "room.md"
    text = page.read_text().partition("```toml\n")[2].partition("```")[0]
    monkeypatch.setattr(room, "_online", lambda: frozenset(range(32)))
    monkeypatch.setattr(room, "_memory", lambda: 96 * GIB)
    settings(config, text)
    limits = room.ceiling(config)
    assert (limits.size.cores, limits.keep_idle, limits.only_on) == (12, 3, "16-31")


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
    settings(config, given(2, only_on_cpus=f'"{setting or "off"}"'))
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
    settings(config, given(4, only_on_cpus='"0,1-3"'))
    place = room.Room(config)
    assert isinstance(place.services, UserServices)
    assert place.services.cpus == place.cpus == {0, 1, 2, 3}
    assert place.read(place.folder, []).cpus == 4
    stat = "cpu 0 0 0 70 7 0\ncpu0 0 0 0 10 1 0\ncpu1 0 0 0 20 2 0\ncpu10 0 0 0 40 4 0\nintr 5\n"
    assert room.idle_ticks(stat, frozenset()) == 77
    assert room.idle_ticks(stat, room.cpu_ids("1")) == 22
    assert room.idle_ticks(stat, room.cpu_ids("0-1")) == 33


def test_processors_are_known_by_their_numbers(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Some may be off, so there are eight and one of them is number nine. What a run needs has to be among its own."""
    (config.home.parent / "online").write_text("0-3,6-9\n")
    settings(config, given(only_on_cpus='"9"'))
    assert room.ceiling(config).only_on == "9"
    settings(config, given(only_on_cpus='"5"'))
    with pytest.raises(HarnessError, match="only_on_cpus"):
        room.ceiling(config)

    def one(_pid: int) -> set[int]:
        return {0}

    monkeypatch.setattr(os, "sched_getaffinity", one)
    settings(config, given(keep_idle_cores=1))
    with pytest.raises(HarnessError, match="room_too_few_processors"):
        ask(room.Room(config, services=Stand(), read=quiet))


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

LIMITS = Ceiling(Size(4, 8 * GIB, 8 * GIB), Path("/pause"))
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
        # Whoever asks for all of them gets them, though some of a core is always at work.
        ("", Size(4, 1, 0), LIMITS, [], look(0.0, 0.0), look(1.0, 3.6, cpus=4)),
        ("cores_in_use", Size(4, 1, 0), LIMITS, [], look(), look(1.0, 3.4, cpus=4)),
        ("cores_in_use", Size(3, 1, 0), LIMITS, [], look(), look(1.0, 2.9, cpus=4)),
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
        # The reserve counts in full, also when nearly all are asked for.
        ("", {"keep_idle": 6.5}, [], 0, 7.5),
        ("idle_limit", {"keep_idle": 6.5}, [], 0, 7.4),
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


class Minute:
    """One place on eight cores, seen by callers one after another. Nobody else works there unless `idle` says so."""

    def __init__(self, config: paths.HarnessPaths) -> None:
        self.config, self.file = config, config.state / "room/1/looks"
        self.last: Reading | None = None

    def __call__(
        self, at: float, idle: float, *runs: Run, before: Reading | None = None
    ) -> float | None:
        now = look(at, idle, usage={run.unit: run.cpu_ns for run in runs})
        before, self.last = before or self.last, now
        place = room.Room(self.config, services=Stand())
        return place._minute(now, before, runs)  # pyright: ignore[reportPrivateUsage]


def used(seconds: float, **changes: Any) -> Run:
    return held(cpu_ns=int(seconds * 1e9), **changes)


def test_a_core_that_one_run_leaves_to_the_next_counts_once(
    config: paths.HarnessPaths,
) -> None:
    minute = Minute(config)
    minute(1000, 0)
    minute(1010, 70, used(10))
    minute(1030, 210, used(30))
    # It ends, and a moment before that somebody has seen what it had used. Another one has its core from then on.
    minute(1039, 273, used(39))
    after = used(20, id=2, age=20)
    free = minute(1060, 420, after)
    assert free == pytest.approx((420 + 39) / 60)
    limits = replace(LIMITS, keep_idle=6)
    before, now = look(1059, 413, usage={after.unit: 19 * 10**9}), look(1060, 420)
    now = replace(now, usage={after.unit: after.cpu_ns})
    # One of eight cores is in use, all the time. So one more has room beside a reserve of almost six.
    assert room.obstacle(ONE, limits, [after], before, now, free) == "idle_limit"
    limits = replace(limits, keep_idle=5.9)
    assert room.obstacle(ONE, limits, [after], before, now, free) == ""
    assert room.obstacle(ONE, limits, [after], before, now, 420 / 60) == "idle_limit"


def test_only_what_ended_runs_used_in_the_last_minute_is_added(
    config: paths.HarnessPaths,
) -> None:
    minute = Minute(config)
    long, stays = held(id=1, cpu_ns=500 * 10**9), held(id=2, cpu_ns=900 * 10**9)
    minute(1000, 0, long, stays)
    minute(1030, 180, replace(long, cpu_ns=530 * 10**9), replace(stays, cpu_ns=930 * 10**9))  # fmt: skip
    # The first has ended, and the manager keeps it on its list, because it failed. The second goes on.
    long = replace(long, cpu_ns=531 * 10**9, alive=False, state="failed")
    stays = replace(stays, cpu_ns=960 * 10**9)
    assert minute(1060, 389, long, stays) == pytest.approx((389 + 31) / 60)
    # A minute later nothing of it is left, however long it stays there.
    stays = replace(stays, cpu_ns=1020 * 10**9)
    assert minute(1120, 809, long, stays) == pytest.approx(7)


def test_the_end_of_a_run_is_kept_for_the_next_caller(
    config: paths.HarnessPaths,
) -> None:
    minute = Minute(config)
    minute(1000, 0)
    minute(1020, 140, used(20))
    seen = look(1023, 161, usage={held().unit: 23 * 10**9})
    # Too soon after the last look to be kept, but the run has just ended.
    minute(1024, 168, before=seen)
    kept = minute.file.read_text()
    minute(1024.5, 172, before=seen)
    assert minute.file.read_text() == kept, "it is said once"
    # Somebody who has waited for long comes to the front. What it saw then may have ended long ago.
    stale = look(900, 0, usage={held().unit: 1, held(id=9).unit: 55 * 10**9})
    assert minute(1060, 456, before=stale) == pytest.approx((456 + 23) / 60)


def test_an_older_harness_beside_this_one_can_go_on(
    config: paths.HarnessPaths,
) -> None:
    """A trip brings its own version along, and both keep their looks in one file."""
    minute = Minute(config)
    minute(1000, 0, used(100))
    minute(1030, 210, used(130))
    kept = json.loads(minute.file.read_text())
    assert kept["looks"] == {"0,1,2,3,4,5,6,7": [[1000, 0], [1030, 210]]}
    # It writes back what it knows. Then nobody can say what the run used, and it counts as before.
    del kept["used"]
    minute.file.write_text(json.dumps(kept))
    assert minute(1060, 420, before=look(1059, 413)) == 7
    # From the next minute on it is known again.
    minute(1070, 490, used(10, id=2))
    assert minute(1120, 850, before=look(1119, 842)) == pytest.approx((430 + 10) / 60)


def test_nobody_counts_on_a_run_that_may_have_been_on_other_processors(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    minute = Minute(config)
    minute(1000, 0)
    minute(1030, 210, used(30))
    with monkeypatch.context() as kept:

        def two(_pid: int) -> set[int]:
            return {0, 1}

        kept.setattr(os, "sched_getaffinity", two)
        minute(1031, 0, used(31))
    assert minute(1060, 420) == 7


def test_no_more_is_idle_than_there_is(config: paths.HarnessPaths) -> None:
    minute = Minute(config)
    minute(1000, 0, used(0))
    minute(1030, 230, used(999))
    assert minute(1060, 470) == 8


def test_both_limits_are_off_unless_set_and_are_passed_on(
    config: paths.HarnessPaths,
) -> None:
    off = room.ceiling(config)
    assert (off.keep_idle, off.keep_disk, off.keep_memory, off.only_on) == (0, 0, 0, "")
    assert off.disk_wait == off.max_load == float("inf")
    settings(config, given(keep_idle_cores=1.5, max_disk_wait=10))
    assert (room.ceiling(config).keep_idle, room.ceiling(config).disk_wait) == (1.5, 10)


def test_whoever_only_asks_hears_of_the_last_minute_too(
    config: paths.HarnessPaths,
) -> None:
    """`--on any` goes by this answer. "Not known yet" must not hide a machine that is busy at this very moment."""
    settings(config, given(keep_idle_cores=2))
    idle, clock = 0.0, [1000.0, 0.0]

    def read(_folder: Path, _runs: object) -> Reading:
        clock[0] += 1
        clock[1] += idle
        return look(*clock)

    place = room.Room(config, services=Stand(), read=read)
    looks = place.folder / "looks"
    assert place.view()["obstacle"] == "cores_in_use" and not looks.exists()
    idle = 8.0
    assert place.view()["obstacle"] == "minute_unknown" and not looks.exists()
    # Somebody has begun to wait here, and a minute later only one core was idle on average.
    place._minute(look(*clock))  # pyright: ignore[reportPrivateUsage]
    kept = looks.read_text()
    clock = [clock[0] + 60, clock[1] + 60]
    assert place.view()["obstacle"] == "idle_limit"
    clock = [clock[0] + 1, clock[1] + 400]
    assert place.view()["obstacle"] == "" and looks.read_text() == kept


def test_a_limit_that_cannot_be_measured_is_refused(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    line = "some avg10=0.40 avg60=12.57 avg300=2.32 total=90623946878\nfull avg10=0.01 avg60=0.10 avg300=0 total=6\n"
    assert room.disk_wait(line) == 12.57
    settings(config, given(max_disk_wait=10))
    monkeypatch.setattr(room, "_DISK_WAIT", config.home / "nowhere")
    with pytest.raises(HarnessError, match="not_measured_by_this_kernel"):
        room.ceiling(config)


def test_a_caller_without_patience_does_not_wait_for_the_minute(
    config: paths.HarnessPaths,
) -> None:
    settings(config, given(keep_idle_cores=1))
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
        # Its own place is still in the line for a moment. Counted as that of the next one, two would join in any order.
        wait_for(lambda: stand.order == ["running"] and not [*line.iterdir()])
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
    stand, stop = Stand(), Stop()
    looks = 0

    def read(folder: Path, runs: Sequence[Run]) -> Reading:
        nonlocal looks
        looks += 1
        if looks == 2:
            stop.set()
        return look(time.monotonic() + looks, idle=looks * 1000)

    done = ask(room.Room(config, services=stand, read=read), stop=stop)
    assert done.outcome == "cancelled" and looks == 2 and not stand.order
    assert done.never_began


def test_the_disk_is_looked_at_where_the_work_is(
    config: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The folder of the room may lie on another file system. Each has its own free space and its own size."""
    settings(config, given(disk_gb=50, keep_free_disk_gb=10))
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
    assert ask(place, size=size, folder=work, wait=0.3).reason == "disk_in_use"
    assert {round(gb) for gb in seen} == {free}
    free = 20
    assert ask(place, size=size, folder=work).outcome == "finished"
    total = 40
    with pytest.raises(HarnessError, match="room_disk_never_enough"):
        ask(place, size=Size(1, GIB, 35 * GIB), folder=work)
    with pytest.raises(HarnessError, match="room_no_such_folder"):
        ask(place, folder=tmp_path / "gone")


@pytest.mark.parametrize(
    "change", ["pause", "smaller", "broken", "gone", "saved again", "processors"]
)
def test_who_waits_goes_by_what_the_machine_says_now(
    config: paths.HarnessPaths, change: str
) -> None:
    """The settings may be an hour older than the decision. What is not valid now may only just be being written."""
    settings(config, given(2))
    stand, stop = Stand(), Stop()
    stand.fixed = [held(2)]
    place = room.Room(config, services=stand, read=quiet)
    pause = config.home / "another/pause"
    pause.parent.mkdir()
    said: list[str] = []
    with pause.open("w") as other, ThreadPoolExecutor(1) as pool:
        fcntl.flock(other, fcntl.LOCK_SH)
        wait = 3 if change in ("broken", "gone") else 60
        more: dict[str, Any] = {"stop": stop, "tell": said.append, "wait": wait}
        job = pool.submit(ask, place, size=Size(2, GIB, 0), **more)
        wait_for(lambda: "cores_taken" in said)
        text = {
            "pause": given(2, pause_file='"~/another/pause"'),
            "smaller": given(1),
            "broken": "[rooom]\n",
            "gone": "[report]\n",
            "saved again": given(2)[:-20],
            "processors": given(2, only_on_cpus='"0-1"'),
        }[change]
        settings(config, text)
        stand.fixed = []
        if change == "pause":
            wait_for(lambda: "paused" in said)
            stop.set()
            assert job.result(10).outcome == "cancelled"
        elif change in ("processors", "saved again"):
            if change == "saved again":
                wait_for(lambda: "settings_invalid" in said)
                assert not stand.order
                settings(config, given(2))
            assert job.result(10).outcome == "finished" and len(stand.order) == 1
            # What was seen of the others says nothing about these two, so they are looked at first.
            assert change != "processors" or said[-1] == "measuring"
            return
        else:
            code = {
                "broken": "host_settings_invalid",
                "gone": "room_not_set",
                "smaller": "room_too_large",
            }[change]
            with pytest.raises(HarnessError, match=code):
                job.result(10)
    assert not stand.order


def test_the_patience_ends_also_when_every_look_has_to_be_taken_again(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    turn = iter(range(9))  # More looks than that are an error, and no endless test.

    def another(_pid: int) -> set[int]:
        return {next(turn) % 2}

    monkeypatch.setattr(os, "sched_getaffinity", another)
    settings(config, given())
    stand = Stand()
    done = ask(room.Room(config, services=stand, read=quiet), wait=0)
    assert (done.outcome, done.reason) == ("no_room", "measuring")
    assert done.waited_s < 3 and not stand.order


def test_a_run_that_nobody_can_count_takes_all_until_it_is_over(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    """However old it is. Whoever waits goes on by itself, and whoever has no patience is told which one it is."""
    stand, heard = Stand(), list[str]()
    place, listed = room.Room(config, services=stand, read=quiet), stand.runs

    def unknown() -> list[Run]:
        return [held(unknown="not_listed")]

    def tell(reason: str) -> None:
        heard.append(reason)
        if heard.count("run_unknown") == 2:
            monkeypatch.setattr(stand, "runs", listed)

    monkeypatch.setattr(stand, "runs", unknown)
    with pytest.raises(HarnessError, match="room_run_unknown"):
        ask(place, wait=0)
    assert not stand.order
    # Whoever is behind others hears it as well, and not only that others are before it.
    with place._ticket("release"):  # pyright: ignore[reportPrivateUsage]
        behind = list[str]()
        with pytest.raises(HarnessError, match="room_run_unknown"):
            ask(place, wait=0.3, tell=behind.append)
        assert behind[:2] == ["in_line", "run_unknown"]
    assert ask(place, tell=tell).outcome == "finished"
    assert {*heard} <= {"run_unknown", "measuring"} and heard.count("run_unknown") == 2


@pytest.mark.parametrize("fails", ["the place in line", "the lock", "who is told"])
def test_what_fails_after_the_last_byte_takes_nothing_from_the_end(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    """The command may have begun, so no error is an answer any more."""
    stand = Stand()
    place = room.Room(config, services=stand, read=quiet)
    unlink, close = Path.unlink, os.close

    def broken(path: Path, missing_ok: bool = False) -> None:
        if stand.order and path.parent.name == "waiting":
            raise OSError(28, "No space left on device")
        unlink(path, missing_ok)

    def stuck(fd: int) -> None:
        name = os.readlink(f"/proc/self/fd/{fd}")
        close(fd)
        if stand.order and name.endswith("/gate"):
            raise OSError(5, "Input/output error")

    def begun() -> None:
        if fails == "who is told":
            raise ConnectionError

    if fails == "the place in line":
        monkeypatch.setattr(Path, "unlink", broken)
    if fails == "the lock":
        monkeypatch.setattr(os, "close", stuck)
    done = ask(place, begun=begun)
    monkeypatch.undo()
    assert (done.outcome, done.exit_code, done.ended) == ("finished", 0, True)
    assert stand.order == [""]


def test_a_run_inside_a_run_takes_no_second_place(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    def inside() -> None:
        raise HarnessError("room_run_inside_a_run")

    monkeypatch.setattr(room, "outside", inside)
    stand = Stand()
    with pytest.raises(HarnessError, match="room_run_inside_a_run"):
        ask(room.Room(config, services=stand, read=quiet))
    assert not stand.order


def test_a_caller_that_gives_up_leaves_the_line(config: paths.HarnessPaths) -> None:
    stand = Stand()
    stand.fixed = [held(4)]
    place = room.Room(config, services=stand, read=quiet)
    stop = Stop()
    with ThreadPoolExecutor(1) as pool:
        job = pool.submit(ask, place, stop=stop)
        wait_for(lambda: bool(list((place.folder / "waiting").iterdir())))
        stop.set()
        assert job.result(10).outcome == "cancelled"
    assert not list((place.folder / "waiting").iterdir()) and not stand.order


def test_a_small_one_never_passes_a_large_one_in_front(
    config: paths.HarnessPaths,
) -> None:
    """There would be room for it. But then the large one could wait for ever."""
    stand = Stand()
    place = room.Room(config, services=stand, read=quiet)
    stand.fixed = [held(3)]
    with ThreadPoolExecutor(1) as pool:
        large = pool.submit(ask, place, size=Size(2, GIB, 0))
        wait_for(lambda: [*(place.folder / "waiting").iterdir()] != [])
        done = ask(place, wait=2, size=Size(1, GIB, 0))
        assert (done.outcome, done.reason) == ("no_room", "in_line")
        assert not stand.order
        stand.fixed = []
        assert large.result().outcome == "finished"


def test_a_first_set_up_that_fails_leaves_no_file(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Half a file would be taken for somebody's own, and nobody would ever complete it."""
    config.host_toml.unlink()

    def fails(_config: paths.HarnessPaths) -> str:
        raise OSError

    with monkeypatch.context() as patched, pytest.raises(OSError):
        patched.setattr(room, "proposal", fails)
        room.set_up(config)
    assert not config.host_toml.exists()
    room.set_up(config)
    assert room.ceiling(config).size.cores and config.host_toml.stat().st_mode & 0o77 == 0  # fmt: skip


def test_whoever_only_asks_hears_what_is_in_the_way(
    config: paths.HarnessPaths,
) -> None:
    """The same rules as for a start. With somebody in line, a place that is free is not free for whoever asks."""
    stand = Stand()
    place = room.Room(config, services=stand, read=quiet)
    stand.fixed = [held(3)]
    assert place.view(Size(1, GIB, 0))["obstacle"] == ""
    assert place.view(Size(2, GIB, 0))["obstacle"] == "cores_taken"
    # What this machine could never give is said before anything else. So nobody is sent here in vain.
    assert place.view(Size(99, GIB, 0))["obstacle"] == "room_too_large"
    place.cpus = frozenset({0})
    assert place.view(Size(2, GIB, 0))["obstacle"] == "room_too_few_processors"
    place.settle()
    with place._ticket("check"):  # pyright: ignore[reportPrivateUsage]
        assert place.view(Size(1, GIB, 0))["obstacle"] == "in_line"
        assert place.view(Size(99, GIB, 0))["obstacle"] == "room_too_large"
    config.host_toml.unlink()
    assert room.look(config)["obstacle"] == "room_not_set"


# --- the pause of another project ---------------------------------------------------------------------------------------


def test_a_strangers_flock_holds_every_start(config: paths.HarnessPaths) -> None:
    """The command another project puts in front of its own, with nothing of ours in it."""
    stand = Stand()
    place = room.Room(config, services=stand, read=quiet)
    pause = place.limits.pause
    assert pause is not None
    pause.parent.mkdir()
    with subprocess.Popen(
        ["flock", "-s", "-o", str(pause), "sleep", "60"], start_new_session=True
    ) as other:
        try:
            wait_for(lambda: pause.exists() and not unheld(pause))
            done = ask(place, wait=0.3)
            assert (done.outcome, done.reason) == ("no_room", "paused")
            assert not stand.order and place.view()["paused"]
            assert place.view()["obstacle"] == "paused"
            with place._ticket("release"):  # pyright: ignore[reportPrivateUsage]
                assert ask(place, wait=0.3).reason == "paused"
        finally:
            os.killpg(other.pid, signal.SIGKILL)
    assert ask(place).outcome == "finished"
    # A machine that nobody else pauses says so.
    settings(config, given(pause_file='"off"'))
    assert ask(place).outcome == "finished"


def test_an_unreadable_pause_means_no_start(config: paths.HarnessPaths) -> None:
    stand = Stand()
    place = room.Room(config, services=stand, read=quiet)
    assert place.limits.pause is not None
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
