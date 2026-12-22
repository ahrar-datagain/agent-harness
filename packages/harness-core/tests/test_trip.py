"""One run on another machine. Here that machine is a folder of its own on this one, behind a relay instead of SSH."""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest

from harness_core import content, paths, trip
from harness_core.errors import HarnessError
from harness_core.room import Room
from harness_core.run_service import GIB, Size, UserServices, unheld

# Passes everything on, as SSH would, until it is told to break: by the number of bytes, by a file that appears, or
# by half of the result. Then it closes both sides, or says nothing more and keeps them open.
RELAY = """
import os, select, subprocess, sys, time
where, how, count, *_, command = sys.argv[1:]
far = subprocess.Popen(["sh", "-c", command], stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True)
open(where + ".far", "w").write(str(far.pid))
into, out, passed = far.stdin.fileno(), far.stdout.fileno(), 0
def broken():
    if how.endswith("silent"):
        # The line stays open there, also when the caller has given up and ended us.
        if os.fork() == 0:
            os.setsid()
            open(where + ".holder", "w").write(str(os.getpid()))
        time.sleep(600)
    os._exit(0)
if how == "banner":
    os.write(1, b"Welcome to this machine\\n")
ends = [0, out]
while out in ends:
    for end in select.select(ends, [], [], .05)[0]:
        data = os.read(end, 65536)
        if not data:
            ends.remove(end)
            if end == 0: os.close(into)
            continue
        if end == 0:
            passed += len(data)
            if int(count) and passed > int(count): broken()
        if how == "deaf-at-ready" and end == out and b"ready" in data:
            # The word is on its way when the line dies in this direction. The other end still hears us.
            while os.read(0, 65536): pass
            os._exit(0)
        if how.startswith("half") and b'"exit_code"' in data:
            os.write(1, data[:40]); broken()
        view = memoryview(data)
        while view: view = view[os.write(into if end == 0 else 1, view):]
        if how.startswith("kept") and b'"exit_code"' in data: broken()
    if os.path.exists(where):
        if how != "deaf": broken()
        if 0 in ends: ends.remove(0)
sys.exit(far.wait())
"""


def _manager() -> bool:
    try:
        UserServices(Path("/nowhere")).runs()
    except HarnessError:
        return False
    return True


pytestmark = pytest.mark.skipif(
    not _manager(), reason="no user service manager answers here"
)


SHORT = 5  # Long enough for the other end to start on a busy machine.


class World:
    def __init__(self, base: Path) -> None:
        self.base, self.repo = base, base / "repo"
        self.there, self.cut = base / "home/there", base / "cut"
        self.mark = f"{os.getpid()}{time.monotonic_ns()}"
        self.stop = threading.Event()
        self.heard: list[str] = []
        self.count = 0
        (base / "relay.py").write_text(RELAY)
        self.repo.mkdir()
        (self.repo / "file").write_text("content\n")
        self.git("init", "-q", "-b", "main")
        self.commit()
        self.room = Room(paths.resolve())

    def git(self, *argv: str) -> None:
        who = ("-c", "user.name=x", "-c", "user.email=x@example.org")
        subprocess.run(["git", "-C", self.repo, *who, *argv], check=True)

    def commit(self) -> None:
        self.git("add", "-A")
        self.git("commit", "-qm", "x")

    def go(self, script: str, how: str = "whole", **more: Any) -> trip.Arrival:
        relay = (sys.executable, "-I", str(self.base / "relay.py"))
        machine = trip.Machine(
            (*relay, str(self.cut), how, str(self.count)),
            sys.executable,
            shutil.which("uv") or "uv",
            str(self.there),
        )
        options: dict[str, Any] = {
            "size": Size(1, GIB // 4, 0),
            "purpose": "check",
            "limit": 60,
            "wait": 60,
        }
        return trip.travel(
            machine,
            self.repo,
            content.tree_of(self.repo, "HEAD"),
            ["sh", "-c", f"{script} # {self.mark}"],
            cancelled=self.stop,
            tell=self.heard.append,
            **{**options, **more},
        )

    def alive(self) -> int:
        found = 0
        for entry in Path("/proc").iterdir():
            if entry.name.isdigit():
                try:
                    found += self.mark.encode() in (entry / "cmdline").read_bytes()
                except OSError:
                    continue
        return found

    def nothing_left(self) -> bool:
        lists = (self.there.glob("trip-*"), self.room.runs.iterdir())
        line = (self.room.folder / "waiting").iterdir()
        return not (self.alive() or self.room.services.runs() or [*line]) and not any(
            [*names] for names in lists
        )


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    for key in tuple(os.environ):
        if key.startswith("XDG_") and key != "XDG_RUNTIME_DIR":
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    settings = tmp_path / "home/.config/agent-harness/host.toml"
    settings.parent.mkdir(parents=True)
    settings.write_text("[room]\ncores = 2\nmemory_gb = 4\ndisk_gb = 4\n")
    place = World(tmp_path)
    yield place
    if (holder := tmp_path / "cut.holder").exists():
        os.kill(int(holder.read_text()), signal.SIGKILL)
    units = [run.unit for run in place.room.services.runs()]
    for unit in units:
        place.room.services.stop(unit)
    place.room.services.forget(units)


def wait_for(check: Callable[[], bool], seconds: float = 20) -> None:
    until = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < until, "nothing happened"
        time.sleep(0.05)


def when(check: Callable[[], bool], act: Callable[[], object]) -> threading.Thread:
    def run() -> None:
        wait_for(check)
        act()

    thread = threading.Thread(target=run)
    thread.start()
    return thread


def test_a_whole_trip(world: World, capfd: pytest.CaptureFixture[str]) -> None:
    done = world.go("cat file; echo to-err >&2; env | sort; touch $HOME/x $TMPDIR/y; exit 3")  # fmt: skip
    assert (done.outcome.outcome, done.outcome.exit_code) == ("finished", 3)
    assert (done.changed, done.removed) == ((), True)
    out, err = capfd.readouterr()
    assert out.startswith("content\nto-err\n") and err == ""
    names = {row.split("=")[0] for row in out.splitlines()[2:]}
    assert names - {"PWD", "OLDPWD", "SHLVL", "_"} == {
        "HARNESS_COLOPHON_BIN", "HOME", "LANG", "PATH", "PYTHONDONTWRITEBYTECODE", "TMPDIR", "UV_CACHE_DIR",
        "UV_PROJECT_ENVIRONMENT", "UV_PYTHON", "UV_PYTHON_DOWNLOADS", "XDG_RUNTIME_DIR",
    }  # fmt: skip
    assert f"HOME={world.there}/trip-" in out and "ready" in world.heard
    assert world.nothing_left()
    # A test that opens a socket below it needs the room that is left of 107 characters.
    short = next(row for row in out.splitlines() if row.startswith("TMPDIR="))[7:]
    assert len(short) < 25 and not Path(short).exists()


# --- the connection drops -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("how", ["closed", "silent"])
@pytest.mark.parametrize("phase", ["connecting", "sending"])
def test_a_drop_before_the_run(
    world: World, monkeypatch: pytest.MonkeyPatch, phase: str, how: str
) -> None:
    monkeypatch.setattr(trip, "SILENCE_S", SHORT)
    world.count = len(trip._code()) + 40 if phase == "sending" else 1000  # pyright: ignore[reportPrivateUsage]
    done = world.go("echo never > /dev/null; exit 0", how)
    assert done.outcome.outcome == "not_started"
    assert done.outcome.reason in (f"connection_{how}", "connection_closed")
    wait_for(world.nothing_left)
    assert "ready" not in world.heard


@pytest.mark.parametrize("how", ["closed", "silent"])
def test_a_drop_while_it_waits_in_line(
    world: World, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    monkeypatch.setattr(trip, "SILENCE_S", SHORT)
    over, line = threading.Event(), world.room.folder / "waiting"
    full: dict[str, Any] = {
        "size": Size(2, GIB // 4, 0),
        "purpose": "check",
        "limit": 60,
        "wait": 5,
        "cwd": Path("/"),
        "env": {"PATH": os.environ["PATH"]},
        "cancelled": over,
    }
    other = threading.Thread(target=lambda: world.room.run(["sleep", "50"], **full))
    other.start()
    wait_for(lambda: bool(world.room.services.runs()) and not [*line.iterdir()])
    breaker = when(lambda: "cores_taken" in world.heard, world.cut.touch)
    done = world.go("exit 0", how)
    breaker.join()
    assert (done.outcome.outcome, done.outcome.reason) == ("lost", f"connection_{how}")
    wait_for(lambda: not [*line.iterdir()] and not [*world.there.glob("trip-*")])
    over.set()
    other.join()
    assert world.nothing_left()


@pytest.mark.parametrize("how", ["closed", "silent"])
def test_a_drop_while_it_runs(
    world: World, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """Also a process in a session of its own is gone, and the folder with it, before the next trip."""
    monkeypatch.setattr(trip, "SILENCE_S", SHORT)
    breaker = when(lambda: world.alive() >= 2, world.cut.touch)
    done = world.go(f"setsid sh -c 'sleep 70; : {world.mark}' & sleep 70; :", how)
    breaker.join()
    assert (done.outcome.outcome, done.outcome.reason) == ("lost", f"connection_{how}")
    assert not done.removed
    wait_for(world.nothing_left)


def test_a_line_that_is_dead_in_one_direction(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other end hears nothing any more and ends the run. Nobody here has cancelled it."""
    monkeypatch.setattr(trip, "SILENCE_S", SHORT)
    breaker = when(lambda: world.alive() >= 1, world.cut.touch)
    done = world.go("sleep 70; :", "deaf")
    breaker.join()
    assert (done.outcome.outcome, done.outcome.reason) == ("lost", "connection_one_way")
    assert done.removed and world.nothing_left()


def test_two_ends_that_wait_for_each_other_do_not_wait_for_ever(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both are alive and say so. That alone must not keep anybody waiting."""
    monkeypatch.setattr(trip, "BEAT_S", 0.1)
    ends = [os.pipe(), os.pipe()]
    here = trip.Line(ends[0][0], ends[1][1], threading.Event())
    there = trip.Line(ends[1][0], ends[0][1], threading.Event())
    start = time.monotonic()
    with pytest.raises(trip.Gone, match="stuck"):
        here.receive(within=1)
    assert 1 <= time.monotonic() - start < 5
    for line in (here, there):
        line.close()
        os.close(line.source)


def test_a_quiet_command_outlasts_the_silence(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(trip, "SILENCE_S", SHORT)
    done = world.go("sleep 9; exit 8")
    assert (done.outcome.outcome, done.outcome.exit_code) == ("finished", 8)


def test_nothing_begins_there_before_our_word(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The word "ready" is lost on the way. Here the command is said not to have begun, so it must not have."""
    monkeypatch.setattr(trip, "SILENCE_S", SHORT)
    ran = world.base / "ran"
    done = world.go(f"touch {ran}", "deaf-at-ready")
    assert (done.outcome.outcome, done.outcome.reason) == (
        "not_started",
        "connection_silent",
    )
    wait_for(world.nothing_left)
    assert not ran.exists()


def test_half_a_result_is_none(world: World) -> None:
    done = world.go("exit 0", "half")
    assert (done.outcome.outcome, done.outcome.reason) == ("lost", "connection_closed")
    wait_for(world.nothing_left)


@pytest.mark.parametrize("how", ["kept", "kept-silent"])
def test_a_result_counts_when_only_the_goodbye_is_missing(
    world: World, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    monkeypatch.setattr(trip, "SILENCE_S", SHORT)
    done = world.go("exit 0", how)
    assert (done.outcome.outcome, done.outcome.exit_code) == ("finished", 0)
    assert not done.removed
    wait_for(world.nothing_left)


def test_the_other_end_is_killed_and_the_next_trip_clears_up(world: World) -> None:
    def kill() -> None:
        os.kill(int((world.base / "cut.far").read_text()), signal.SIGKILL)

    made = world.base / "made"
    breaker = when(made.exists, kill)
    done = world.go(
        f"cd $TMPDIR; mkdir -p kept/in; chmod 500 kept; touch {made}; sleep 70; :"
    )
    breaker.join()
    assert (done.outcome.outcome, done.outcome.reason) == ("lost", "connection_closed")
    wait_for(lambda: world.alive() == 0)
    (own,) = world.there.glob("trip-*")
    short = Path("/tmp", json.loads((own / "short").read_text())[0])
    assert short.is_dir()
    assert world.go("exit 0").outcome.exit_code == 0
    wait_for(world.nothing_left)
    assert not short.exists()


def test_a_temporary_folder_that_took_the_name_is_left(world: World) -> None:
    """A trip was killed, its temporary folder went away, and somebody else made one of the same name."""
    own = world.there / "trip-abcdefgh"
    own.mkdir(parents=True)
    with tempfile.TemporaryDirectory(prefix="harness-", dir="/tmp") as other:
        info = os.stat(other)
        note = [Path(other).name, info.st_dev, info.st_ino + 1]
        (own / "short").write_text(json.dumps(note))
        assert world.go("exit 0").outcome.exit_code == 0
        wait_for(world.nothing_left)
        assert Path(other).is_dir()


def test_a_running_trip_is_not_cleared_by_the_next(world: World) -> None:
    done: list[trip.Arrival] = []
    first = threading.Thread(
        target=lambda: done.append(world.go("sleep 4; cat file; exit 5"))
    )
    first.start()
    wait_for(lambda: world.alive() >= 1 and "ready" in world.heard)
    assert world.go("exit 0").outcome.exit_code == 0
    first.join()
    assert (done[0].outcome.exit_code, done[0].removed) == (5, True)


def test_the_caller_cancels(world: World) -> None:
    breaker = when(
        lambda: world.alive() >= 1 and "ready" in world.heard, world.stop.set
    )
    done = world.go("sleep 70; :")
    breaker.join()
    assert (done.outcome.outcome, done.removed) == ("cancelled", True)
    assert world.nothing_left()


# --- another project holds that machine --------------------------------------------------------------------------------


def test_nothing_of_ours_arrives_while_another_project_holds_the_machine(
    world: World,
) -> None:
    """Not even the content does. The waiting counts, and it goes on by itself once the other lets go."""
    pause = world.room.limits.pause
    pause.parent.mkdir()
    forgotten = world.there / "trip-abcdefgh"
    forgotten.mkdir(parents=True)
    with subprocess.Popen(
        ["flock", "-s", "-o", str(pause), "sleep", "60"], start_new_session=True
    ) as other:
        try:
            wait_for(lambda: pause.exists() and not unheld(pause))
            done = world.go("exit 0", wait=2)
            assert (done.outcome.outcome, done.outcome.reason) == ("no_room", "paused")
            assert done.outcome.waited_s >= 2 and set(world.heard) == {"paused"}
            assert done.removed and forgotten.exists()

            def seen() -> bool:
                return any(world.there.glob("trip-*/code")) and len(world.heard) > 4

            def let_go() -> None:
                own = next(world.there.glob("trip-*/code")).parent
                inside.extend(entry.name for entry in own.iterdir())
                os.killpg(other.pid, signal.SIGKILL)

            inside: list[str] = []
            breaker = when(seen, let_go)
            done = world.go("exit 4")
            breaker.join()
        finally:
            with suppress(ProcessLookupError):
                os.killpg(other.pid, signal.SIGKILL)
    assert set(inside) <= {"code", "pack"} and done.outcome.exit_code == 4
    assert world.nothing_left()


def test_all_waiting_counts_together(world: World) -> None:
    """What the pause has used up is not given again to the place in line."""
    pause, over = world.room.limits.pause, threading.Event()
    other = threading.Thread(
        target=lambda: world.room.run(
            ["sleep", "50"],
            size=Size(2, GIB // 4, 0),
            purpose="check",
            limit=60,
            wait=5,
            cwd=Path("/"),
            env={"PATH": os.environ["PATH"]},
            cancelled=over,
        )
    )
    other.start()
    wait_for(lambda: bool(world.room.services.runs()))
    holds = ["flock", "-s", "-o", str(pause), "sleep", "60"]
    with (
        subprocess.Popen(holds, start_new_session=True) as project,
        ThreadPoolExecutor(1) as pool,
    ):
        try:
            wait_for(lambda: not unheld(pause))
            going = pool.submit(world.go, "exit 0", wait=10)
            wait_for(lambda: world.heard.count("paused") >= 5)  # One in a second.
        finally:
            os.killpg(project.pid, signal.SIGKILL)
        done = going.result()
    over.set()
    other.join()
    assert "paused" in world.heard and "cores_taken" in world.heard
    assert (done.outcome.outcome, done.outcome.reason) == ("no_room", "cores_taken")
    assert done.outcome.waited_s < 8


# --- what ran is the commit -----------------------------------------------------------------------------------------


def test_nothing_runs_on_other_content(world: World) -> None:
    (world.repo / ".gitattributes").write_text("file eol=crlf\n")
    world.commit()
    done = world.go("touch $HOME/never")
    assert (done.outcome.outcome, done.outcome.reason) == (
        "not_started",
        "content_differs",
    )
    assert done.changed == (("differs", "file"),) and "ready" not in world.heard
    assert world.nothing_left()


def test_a_command_that_changes_the_content_is_reported(world: World) -> None:
    done = world.go("echo more >> file; touch new; exit 0")
    assert done.outcome.exit_code == 0
    assert done.changed == (("differs", "file"), ("only in the folder", "new"))


def test_a_run_that_cannot_be_looked_at_afterwards_has_run_all_the_same(
    world: World,
) -> None:
    """The proof after the run fails. That must not turn into "not started"."""
    for spoil in ("mkdir ../results", "printf '\\377' > ../results"):
        done = world.go(f"{spoil}; exit 0", tests=True)
        assert (done.outcome.outcome, done.outcome.reason) == (
            "incomplete",
            "not_readable_after",
        )


def test_a_test_run_is_believed_only_when_it_is_complete(world: World) -> None:
    suite = "import os\ndef test_1(): pass\ndef test_2():\n    if os.path.exists('break'): os._exit(0)\n"
    (world.repo / "test_a.py").write_text(suite)
    world.commit()
    pytest_run = f"{sys.executable} -m pytest -q -p no:cacheprovider"
    names = ["test_a.py::test_1", "test_a.py::test_2"]
    done = world.go(pytest_run, tests=True, expected=names)
    assert done.tests is not None and done.outcome.outcome == "finished"
    assert (done.tests["passed"], done.tests["wrong"], done.changed) == (2, [], ())
    done = world.go(pytest_run, tests=True, expected=[*names, "test_a.py::test_3"])
    assert done.tests is not None and done.outcome.outcome == "incomplete"
    assert done.tests["wrong"] == [("expected and not found", "test_a.py::test_3")]
    (world.repo / "break").touch()
    world.commit()
    done = world.go(pytest_run, tests=True)
    assert (done.outcome.outcome, done.outcome.exit_code) == ("incomplete", 0)
    # A command that is no pytest run at all proves nothing either.
    assert world.go("exit 0", tests=True).outcome.outcome == "incomplete"


def test_a_refusal_there_is_told_here(world: World) -> None:
    done = world.go("exit 0", size=Size(99, GIB, 0))
    assert (done.outcome.outcome, done.outcome.reason) == (
        "not_started",
        "room_too_large",
    )
    assert world.nothing_left()


def test_a_shell_that_talks_first_is_not_misread(world: World) -> None:
    done = world.go("exit 0", "banner")
    assert (done.outcome.outcome, done.outcome.reason) == (
        "not_started",
        "connection_not_understood",
    )
    wait_for(world.nothing_left)


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv is not installed")
def test_the_environment_is_built_beside_the_content_from_a_fresh_lock_file(
    world: World,
) -> None:
    project = world.repo / "pyproject.toml"
    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    project.write_text(
        f'[project]\nname = "x"\nversion = "1"\nrequires-python = "=={version}.*"\n'
    )
    subprocess.run(["uv", "lock", "-q", "--offline"], cwd=world.repo, check=True)
    world.commit()
    done = world.go("uv run --no-sync python -c 'import sys; sys.exit(9)'")
    assert (done.outcome.exit_code, done.changed) == (9, ())
    project.write_text(project.read_text().replace('"1"', '"2"'))
    world.commit()
    done = world.go("exit 0")
    assert (done.outcome.outcome, done.outcome.reason) == (
        "not_started",
        "environment_failed",
    )
    assert world.nothing_left()


def test_the_job_is_no_part_of_a_command_line(world: World) -> None:
    machine = trip.Machine(("ssh", "there"), "python3", "uv", "a folder; rm -rf x")
    assert machine.argv()[:2] == ["ssh", "there"] and len(machine.argv()) == 3
    assert machine.argv()[2].endswith("'a folder; rm -rf x'")
    assert json.dumps(world.mark) not in " ".join(machine.argv())


def test_the_package_store_stays_small(tmp_path: Path) -> None:
    store, uv = tmp_path / "packages", tmp_path / "uv"
    uv.write_text(f'#!/bin/sh\necho "$@" >> {tmp_path}/said\n')
    uv.chmod(0o700)
    trip._trim(store, uv)  # pyright: ignore[reportPrivateUsage]
    store.mkdir()
    (store / "x").write_bytes(b"x" * 200_000)
    trip._trim(store, uv, most=1_000_000)  # pyright: ignore[reportPrivateUsage]
    assert not (tmp_path / "said").exists()
    trip._trim(store, uv, most=100_000)  # pyright: ignore[reportPrivateUsage]
    assert (tmp_path / "said").read_text() == f"cache clean --quiet --cache-dir {store}\n"  # fmt: skip
