"""Who may start. The service manager here is a stand-in. The real one is in test_run_service.py."""

import fcntl
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from harness_core import anywhere, newest, paths, room, run_service, trip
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
    Work,
    unheld,
)

ONE = Size(1, GIB, 0)
ONE_AND_DISK = Size(1, GIB, GIB)


def test_main_thread_pressure_uses_one_task_and_never_crosses_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace
    from unittest.mock import Mock

    from harness_core import listener_cost, places, write_log

    state = tmp_path / "state"
    (state / "listener").mkdir(parents=True)
    data = tmp_path / ".t3" / "userdata"
    data.mkdir(parents=True)
    monkeypatch.setenv("T3CODE_HOME", str(data.parent))
    thread = Mock()
    monkeypatch.setattr(listener_cost, "_thread", thread)
    clock = [1000.0]
    monkeypatch.setattr(
        listener_cost,
        "time",
        SimpleNamespace(time=lambda: clock[0], monotonic=lambda: clock[0]),
    )

    def measure(pid: str, used: float) -> dict[str, Any]:
        thread.return_value = pid, used
        clock[0] += 60
        write_log.sample(state)
        return listener_cost.pressure(state)

    assert "t3_main" not in measure("1:2", 0)
    assert "t3_main" not in measure("1:2", 51)
    healthy = measure("1:2", 102)
    assert healthy["t3_main"] == 85
    busy = measure("1:2", 157)
    assert 87 < busy["t3_main"] < 88
    host = {"cores": 32, "busy": 8}
    assert places.load(host | healthy, 1, helper_at=clock[0]) < 1
    assert places.load(host | busy, 1, helper_at=clock[0]) > 1
    assert places.load(host | busy, 1) < 1
    assert places.load(host, 1, helper_at=clock[0]) == places.load(host, 1)
    assert places.load(host | busy, 1, helper_at=clock[0] + 181) < 1
    thread.return_value = "1:3", 3
    assert "t3_main" not in listener_cost.pressure(state)
    assert "t3_main" not in measure("1:3", 3)
    clock[0] += 200
    assert "t3_main" not in measure("1:3", 130)


def test_receiver_checks_both_kinds_of_helpers_but_not_ordinary_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import Mock

    from harness_core import neighbours, neighbours_list, places, places_trip, shared

    cfg = paths.resolve({"HOME": str(tmp_path)})
    now = time.time()
    local = dict(
        providers=["codex"],
        read={"codex": now},
        capacity={"codex": {"example": [[5, now + 3600]]}},
    ) | dict(cores=32, busy=5, disk=20, memory=16, t3_main=99, t3_at=now)
    world = neighbours_list.World({"here": ("here", now, now)}, offers={"here": local})
    with neighbours.writing(cfg.state) as db:
        neighbours_list.keep(db, now, here={"id": "here"})
    monkeypatch.setattr(paths, "resolve", Mock(return_value=cfg))
    monkeypatch.setattr(neighbours_list, "placement", Mock(return_value=world))
    monkeypatch.setattr(places, "_local_limits", Mock(return_value=local))
    monkeypatch.setattr(places_trip, "_take", Mock(return_value={"ready": True}))
    hear, say = Mock(), Mock()
    monkeypatch.setattr(shared, "hear", hear)
    monkeypatch.setattr(shared, "say", say)
    root: dict[str, Any] = dict(
        v=places_trip.ROOT,
        destination="here",
        reservation="test",
        target={"providerInstanceId": "codex", "model": "example"},
    )
    for extra in ({"helper": True}, {"v": places_trip.HELPER}):
        hear.return_value = root | extra
        assert places_trip.serve(["admit"]) == 1
        assert say.call_args.args[1]["load"] > 1
    hear.return_value = root
    assert places_trip.serve(["admit"]) == 0
    local.pop("t3_main")
    world.offers["here"] = local
    hear.return_value = root | {"helper": True}
    assert places_trip.serve(["admit"]) == 0


def test_large_log_names_longest_observed_reader_only_on_the_machine_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import Mock

    from harness_core import listener_cost, write_log

    state = tmp_path / "state"
    (state / "listener").mkdir(parents=True)
    data = tmp_path / ".t3" / "userdata"
    data.mkdir(parents=True)
    monkeypatch.setenv("T3CODE_HOME", str(data.parent))
    monkeypatch.setattr(listener_cost, "_thread", Mock(return_value=("2:5", 1)))
    wal = data / "statev2.sqlite-wal"
    threshold = 256 << 20
    # Sparse file, never open a T3 database.
    with wal.open("wb") as stream:
        stream.truncate(threshold)
    older = write_log.Reader(12, 50, 1, "query", "", False, True, 1)
    other = older._replace(pid=15, name="other")
    start = time.time()
    found = Mock(side_effect=[[older], [other, older], [other], []])
    monkeypatch.setattr(write_log, "readers", found)

    def active(seen: dict[str, Any]) -> list[Any]:
        return list(seen.values())

    monkeypatch.setattr(listener_cost, "_still_reading", active)
    write_log.sample(state)
    found.assert_not_called()
    with wal.open("ab") as stream:
        stream.write(b"x")
    write_log.sample(state)
    write_log.sample(state)
    offered = listener_cost.pressure(state)
    assert offered == {"t3_wal": threshold + 1}
    reported = listener_cost.pressure(state, readers=True)
    assert [r["name"] for r in reported["longest"]] == ["query"]
    assert reported["longest"][0]["since"] >= start
    write_log.sample(state)
    assert listener_cost.pressure(state, readers=True)["longest"][0]["name"] == "other"
    write_log.sample(state)
    assert "longest" not in listener_cost.pressure(state, readers=True)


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


def test_a_needed_capability_is_checked_again_at_the_gate(
    config: paths.HarnessPaths,
) -> None:
    settings(config, given(can='["copies", "small-db"]'))
    place = room.Room(
        config, services=Stand(), read=quiet, needs=["copies", "small-db"]
    )
    settings(config, given(can='["copies"]'))
    with pytest.raises(HarnessError, match="machine_lacks"):
        ask(place)
    settings(config, given(can='["small-db", 1]'))
    with pytest.raises(HarnessError, match="room_settings_invalid"):
        room.ceiling(config)


def test_replacing_a_check_only_stops_matching_runs_of_an_older_commit(
    config: paths.HarnessPaths,
) -> None:
    name = newest.name_of("one", "/tree", ["run", "a"])
    for other in (
        newest.name_of("two", "/tree", ["run", "a"]),
        newest.name_of("one", "/else", ["run", "a"]),
        newest.name_of("one", "/tree", ["run a"]),
    ):
        assert other != name
    first, second, other_run, fresh = Stop(), Stop(), Stop(), Stop()
    with (
        newest.only(config, name, "old", first) as a,
        newest.only(config, name, "old", second) as b,
        newest.only(config, other, "old", other_run),
    ):
        assert not a.taken() and not b.taken()
        with newest.only(config, name, "new", fresh):
            pass  # Even when the new check finishes before the older ones notice.
        assert first.wait(2) and second.wait(2) and a.taken() and b.taken()
        assert not other_run.is_set() and not fresh.is_set()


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


def test_a_service_that_can_wait_for_the_disk_stops_nobody(tmp_path: Path) -> None:
    groups, units = tmp_path / "groups", tmp_path / "units"
    units.mkdir()
    (units / "clean@.service").write_text("[Service]\nIOSchedulingClass=idle\n")
    (units / "shop.service").write_text("[Service]\nIOSchedulingClass=best-effort\n")

    def waits(**parts: float) -> None:
        for name, part in parts.items():
            at = groups / "app.slice" / name.replace("_", "@", 1).replace("_", ".")
            at.mkdir(parents=True, exist_ok=True)
            text = "some avg10=0.00 avg60={0:.2f} avg300=0.00 total=1\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=1\n"  # fmt: skip
            (at / "io.pressure").write_text(text.format(part))
            (at.parent / "io.pressure").write_text(text.format(99))

    def others(whole: float) -> float:
        return round(room.waits_of_others(whole, groups, [units]), 1)

    waits(**{"clean_1_service": 11.4, "shop.service": 1.0, "browser.scope": 1.6})
    assert others(13.6) == 2.5
    # Two that wait at the same moment hide each other in the whole, so the longest of the others counts in full.
    waits(**{"clean_1_service": 90, "shop.service": 30, "browser.scope": 0})
    assert others(40) == 30
    waits(**{"clean_1_service": 0})
    assert others(31) == 31


# --- the line and the gate --------------------------------------------------------------------------------------------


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


def wait_for(check: Callable[[], bool], seconds: float = 20) -> None:
    until = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < until, "nothing happened"
        time.sleep(0.02)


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


def test_only_the_measurement_survives_a_probe(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    stand = Stand()
    readings = iter([look(at, at * 8) for at in (1.0, 1.6, 1.7, 1.8, 12.0, 12.1)])

    def read(_folder: Path, _runs: Sequence[Run]) -> Reading:
        return next(readings)

    def changed(_pid: int) -> set[int]:
        return set(range(1, 9))

    place = room.Room(config, services=stand, read=read)
    assert not place.view(ONE)["obstacle"]
    # Joining immediately uses the older of the two samples, with fresh reservations.
    heard: list[str] = []
    assert ask(place, wait=0, tell=heard.append).exit_code == 0
    assert "measuring" not in heard
    assert place._earlier(look(2, 16)) is not None  # pyright: ignore[reportPrivateUsage]
    assert place._earlier(look(12, 96)) is None  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(os, "sched_getaffinity", changed)
    place.settle()
    assert place._earlier(look(2, 16)) is None  # pyright: ignore[reportPrivateUsage]
    stand.fixed = [held(4)]
    assert ask(place, wait=0).reason == "cores_taken"


def test_one_observer_many_callers_and_an_expired_answer(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings(config, SETTINGS + "\n[machines]\n")
    stand = Stand()
    stand.fixed = [held(2)]
    hint = room.Room(config, services=stand, read=quiet).view(hint=True)
    assert hint["free"] == [2, 7 * GIB, 7 * GIB]
    machines = {"here": trip.Machine(("sh", "-c"), sys.executable, "", "folder")}
    direct: list[int] = []
    opened: list[int] = []
    bundles: list[int] = []

    def code() -> bytes:
        bundles.append(1)
        return b"bundle"

    def ask(*_: object) -> dict[str, str]:
        direct.append(1)
        return {"obstacle": "in_line"}

    @contextmanager
    def watching(
        machine: trip.Machine, _: Stop
    ) -> Generator[Callable[[], dict[str, Any]]]:
        assert machine.bundle == b"bundle"
        opened.append(1)
        yield lambda: hint

    monkeypatch.setattr(trip, "_code", code)
    monkeypatch.setattr(trip, "look", ask)
    monkeypatch.setattr(trip, "watching", watching)
    monkeypatch.setattr(anywhere, "_MANAGER", config.home)
    watch = anywhere.Watch(config)
    watch.tick()
    assert not watch.active and anywhere.look(machines, ONE)["here"].why == "in_line"
    watch.tick()
    path, (thread, stop) = next(iter(watch.active.items()))
    try:
        until = time.monotonic() + 3
        while not path.exists() and time.monotonic() < until:
            time.sleep(0.01)
        watch.tick()
        for _ in range(1000):
            seen = anywhere.look(machines, ONE)["here"]
            assert seen == anywhere.Seen("", 2, idle=1)
        assert (
            anywhere.look(machines, ONE, can=["missing"])["here"].why == "machine_lacks"
        )
        assert anywhere.look(machines, ONE, ["missing"])["here"].why == "tool_unknown"
        assert not anywhere.look(machines, Size(5, GIB, 0))["here"].possible
        assert anywhere.look(machines, Size(3, GIB, 0))["here"].why == "cores_in_use"
        # If the fresh winner refuses, the unobserved destination must still be able to take the run.
        both = {"other": trip.Machine(("other",), "", "", ""), **machines}
        choices = anywhere.look(both, ONE)
        assert list(choices) == ["here", "other"] and choices["other"].possible
        # More free places don't count if others use nearly all of that machine.
        big = {**hint, "free": [9, 9 * GIB, 9 * GIB], "idle": 0.1}
        there = path.with_name(anywhere._key(both["other"]))  # pyright: ignore[reportPrivateUsage]
        for part, first in ((0.1, "here"), (1, "other")):
            there.write_text(json.dumps([time.time(), {**big, "idle": part}]))
            assert next(iter(anywhere.look(both, ONE))) == first
        assert opened == direct == bundles == [1]
        os.utime(path.with_suffix(".asked"), (1, 1))
        watch.tick()
        assert stop.is_set()
    finally:
        stop.set()
        thread.join(3)
    assert not thread.is_alive()
    for bad in (json.dumps([time.time() - 4, hint]), "{"):
        path.write_text(bad)
        assert anywhere.look(machines, ONE)["here"].why == "in_line"
    assert len(direct) == 3
    watch.tick()
    _, (replacement, ending) = next(iter(watch.active.items()))
    watch.close()
    watch.tick()  # A late tick must not reopen connections during shutdown.
    assert ending.is_set() and not replacement.is_alive() and not watch.active


def _as_written(_folder: Path, _files: object) -> bool:
    # Exercise this checkout, including when verification runs before the commit.
    return True


def test_a_private_line_reuses_only_matching_bytes_and_survives_observer_exit(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import content

    settings(config, "[machines]\n")

    monkeypatch.setattr(content, "committed", _as_written)
    top = config.home / "trips"
    machine = trip.Machine(("sh", "-c"), sys.executable, "", str(top))
    sent: list[bytes] = []
    send = trip.Line.send

    def log(line: trip.Line, kind: bytes, body: bytes = b"") -> None:
        if kind in (b"h", b"q"):
            sent.append(kind)
        send(line, kind, body)

    monkeypatch.setattr(trip.Line, "send", log)
    with trip.watching(machine, Stop()) as ask:
        source = ask()["observer"]
        warm = replace(machine, observer=source)
        assert trip.look(warm)["obstacle"] == "room_not_set"
        assert sent == [b"q"]
        (top / source / "bundle").write_bytes(b"changed")
        assert trip.look(warm)["obstacle"] == "room_not_set"
        assert sent[-2:] == [b"q", b"h"]
        assert ask()["observer"] == source
    assert not (top / source).exists()
    sent.clear()
    assert trip.look(warm)["obstacle"] == "room_not_set"
    assert sent == [b"q", b"h"]


@pytest.mark.skipif(
    sys.platform != "linux", reason="The listener offers spare connections on Linux"
)
def test_only_one_caller_can_take_the_spare(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import content

    monkeypatch.setattr(content, "committed", _as_written)
    machine = trip.Machine(
        ("env", "sh", "-c"), sys.executable, "", str(config.home / "trips")
    )
    machine = trip.together({"test": machine})["test"]
    stop = Stop()
    address = trip._address(machine)[1:]  # pyright: ignore[reportPrivateUsage]
    give = threading.Thread(target=trip._offer_once, args=(machine, stop, lambda: True))  # pyright: ignore[reportPrivateUsage]
    give.start()
    try:
        wait_for(lambda: address in Path("/proc/net/unix").read_text())
        with pytest.raises(OSError):
            trip._claim(replace(machine, bundle=b"different"))  # pyright: ignore[reportPrivateUsage]
        with trip._private(machine, Stop(), True) as line:  # pyright: ignore[reportPrivateUsage]
            give.join(5)
            assert not give.is_alive()
            stop.set()
            with pytest.raises(OSError):
                trip._claim(machine)  # pyright: ignore[reportPrivateUsage]
            line.send(b"j", b'{"watch":true,"silence":10}')
            line.send(b"k")
            assert line.receive(5) == (b"r", b"{}")
            assert line.receive(5)[0] == b"d"
    finally:
        stop.set()
        give.join(5)
    assert not list((config.home / "trips").glob("trip-*"))


def test_an_ordinary_trip_still_gets_the_result_after_the_reader_leaves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from harness_core import files

    writes: list[int] = []

    def gone(fd: int, _data: bytes) -> None:
        writes.append(fd)
        raise BrokenPipeError

    monkeypatch.setattr(files, "write_all", gone)
    # SSH can only deliver its last message once its command output has drained.
    emit = """
import os, sys
sys.stdin.buffer.read(6)
sys.stderr.buffer.write(b'x' * (4 << 20))
sys.stderr.buffer.flush()
os.write(1, b'r' + bytes(4))
"""
    machine = trip.Machine((sys.executable, "-I", "-c", emit), "", "", "", bundle=b"x")
    with trip._private(machine, Stop(), False) as line:  # pyright: ignore[reportPrivateUsage]
        assert line.receive(5) == (b"r", b"")
    assert writes == [1]


def test_one_git_lookup_for_all_destinations_and_fresh_permission_before_sending(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import content, machines

    lookups: list[Path] = []

    def common(repo: Path) -> Path:
        lookups.append(repo)
        return repo / ".git"

    monkeypatch.setattr(content, "common", common)
    project = config.home / "project"
    lines = 'any=true\nssh="host"\nfolder="folder"\npython="python"\nuv="uv"\ncheckouts=["~/project"]\n'
    for count in (1, 1000):
        lookups.clear()
        settings(
            config,
            "[machines]\n" + "".join(f"[helpers.h{i}]\n{lines}" for i in range(count)),
        )
        assert len(machines.unasked(config, project)) == count + 1
        assert lookups == [project]
    settings(config, "[machines]\n[helpers.h0]\n" + lines.replace("project", "other"))
    with pytest.raises(HarnessError, match="machine_unknown"):
        machines.for_checkout(config, "h0", project, unasked=True)


def test_refusal_wakes_the_next_machine_before_the_first_stops_waiting() -> None:
    machines = {
        name: trip.Machine(("sh", "-c"), "", "", name) for name in ("a", "b", "c")
    }
    seen = {name: anywhere.Seen("") for name in machines}
    tried: list[str] = []

    def go(machine: trip.Machine, **kw: Any) -> trip.Arrival:
        tried.append(machine.folder)
        if machine.folder == "a":
            kw["tell"]("cores_taken")
            kw["stop"].wait(2)
        elif kw["take"]():
            return trip.Arrival(Outcome("finished", exit_code=7, ended=True))
        return trip.Arrival(Outcome("no_room", reason="cores_taken", ended=True))

    start = time.monotonic()
    name, result = anywhere.travel(
        machines,
        seen,
        go,
        may=machines.__getitem__,
        stop=Stop(),
        tell=lambda _name, _why: None,
    )
    assert time.monotonic() - start < 1.5
    assert (tried, name, result.outcome.exit_code) == (["a", "b"], "b", 7)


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


# --- the pause of another project ---------------------------------------------------------------------------------------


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
