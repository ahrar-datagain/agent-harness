"""One run on another machine. Here that machine is a folder of its own on this one, behind a relay instead of SSH."""

import base64
import fcntl
import hashlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import venv
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

import pytest

from harness_core import content, fs, paths, room, trip
from harness_core.errors import HarnessError
from harness_core.room import Reading, Room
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
    clear,
    unheld,
)

ROOM = "\n".join(
    [
        "[room]",
        *("cores = 2", "memory_gb = 4", "disk_gb = 4"),
        *(f'{name} = "off"' for name in room.SETTINGS[3:-2]),
        *('pause_file = "~/check-room/pause"', "end = true", ""),
    ]
)
# Passes everything on, as SSH would, until it is told to break: by the number of bytes, by a file that appears, by
# half of the result, or right before the end of the content. Then it closes both sides, or says nothing more and keeps
# them open.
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
        if end == 0 and data.endswith(b"c" + bytes(4)):
            open(where + ".end", "w")
            if how.startswith("before-the-end"):
                os.write(into, data[:-5]); broken()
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
    if sys.platform != "linux":
        return False
    try:
        UserServices(Path("/nowhere")).runs()
    except HarnessError:
        return False
    return True


pytestmark = pytest.mark.skipif(
    not _manager(), reason="no user service manager answers here"
)


SHORT = 10  # Long enough for the other end to start on a busy machine.


# The same at the other end. Otherwise a test would wait there until this machine has an idle core.
QUIET = (
    "import time; room.read_machine=lambda _folder,runs,**_: room.Reading(time.monotonic(),"
    "time.monotonic()*9,9,99<<30,0.0,99<<30,{run.unit:0 for run in runs})"
)


def quiet(_folder: Path, runs: Any) -> Reading:
    """A machine that is always idle. The one under the test may have two processors, and never both of them idle."""
    now, usage = time.monotonic(), {run.unit: 0 for run in runs}
    return Reading(now, now * 9, 9, 99 * GIB, 0.0, 99 * GIB, usage)


class World:
    def __init__(self, base: Path) -> None:
        self.base, self.repo = base, base / "repo"
        self.there, self.cut = base / "home/there", base / "cut"
        self.mark = f"{os.getpid()}{time.monotonic_ns()}"
        self.stop = Stop()
        self.heard: list[str] = []
        self.count, self.shell = 0, ""
        self.uv = shutil.which("uv") or "uv"
        (base / "relay.py").write_text(RELAY)
        self.repo.mkdir()
        (self.repo / "file").write_text("content\n")
        self.git("init", "-q", "-b", "main")
        self.commit()
        self.room = Room(paths.resolve(), read=quiet)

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
            self.uv,
            str(self.there),
            shell=self.shell,
        )
        options: dict[str, Any] = {
            "may": lambda: machine,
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
            stop=self.stop,
            tell=self.heard.append,
            **{**options, **more},
        )

    def builds(self, script: str) -> None:
        """Let this stand in for the program that builds the environment there."""
        self.uv = str(self.base / "uv")
        Path(self.uv).write_text(f"#!/bin/sh\n{script}\n")
        Path(self.uv).chmod(0o700)
        (self.repo / "uv.lock").touch()
        self.commit()

    @contextmanager
    def full(self) -> Generator[None]:
        """Another run has both cores there."""
        over, line = Stop(), self.room.folder / "waiting"
        env = {"PATH": os.environ["PATH"]}
        work = Work(Step("command", ["sleep", "50"], Path("/"), env), 60)
        ask = Ask(work, Path("/"), Size(2, GIB // 4, 0), wait=20)
        done: list[Outcome] = []
        other = threading.Thread(
            target=lambda: done.append(self.room.run(ask, stop=over))
        )
        other.start()
        wait_for(lambda: bool(self.live()) and not [*line.iterdir()] or bool(done))
        assert not done, done
        try:
            yield
        finally:
            over.set()
            other.join()

    def live(self) -> list[Run]:
        return self.room.services.runs()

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
        return not (self.alive() or self.live() or [*line]) and not any(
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
    settings.write_text(ROOM)
    # The files of this checkout go there as they lie, committed or not. And this test may itself be in a run.
    monkeypatch.setattr(content, "committed", as_they_lie)
    monkeypatch.setattr(room, "outside", lambda: None)
    monkeypatch.setattr(trip, "outside", lambda: None)
    there_too(monkeypatch, "trip.outside=room.outside=lambda: None")
    there_too(monkeypatch, QUIET)
    place = World(tmp_path)
    yield place
    if (holder := tmp_path / "cut.holder").exists():
        os.kill(int(holder.read_text()), signal.SIGKILL)
    units = [run.unit for run in place.live()]
    for unit in units:
        place.room.services.stop(unit)
    place.room.services.forget(units)


def as_they_lie(_folder: Path, _names: object) -> bool:
    return True


def there_too(monkeypatch: pytest.MonkeyPatch, line: str) -> None:
    """Change something in the process at the other end, right before it begins."""
    last = "sys.exit(trip.serve(own,hold))"
    assert last in trip._START  # pyright: ignore[reportPrivateUsage]
    start = trip._START.replace(last, f"{line}\n{last}")  # pyright: ignore[reportPrivateUsage]
    if "import room" not in start:
        start = start.replace("import trip\n", "import room, trip\n")
    monkeypatch.setattr(trip, "_START", start)


def wait_for(check: Callable[[], bool], seconds: float = 60) -> None:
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


PYTEST = f"{sys.executable} -m pytest -q -p no:cacheprovider"


def put_tests(world: World, **files: str) -> None:
    for name, text in files.items():
        (world.repo / f"test_{name}.py").write_text(text)
    world.commit()


def ended(done: trip.Arrival) -> tuple[str, str]:
    return done.outcome.outcome, done.outcome.reason


@pytest.mark.parametrize("in_memory", [False, True])
def test_a_whole_trip(
    world: World, capfd: pytest.CaptureFixture[str], in_memory: bool
) -> None:
    done = world.go(
        "cat file; echo to-err >&2; env | sort; touch $HOME/x $TMPDIR/y; exit 3",
        in_memory=in_memory,
    )
    how = done.outcome
    assert (how.outcome, how.exit_code, how.looked) == ("finished", 3, True)
    assert (done.changed, how.ended, how.removed) == ((), True, True)
    out, err = capfd.readouterr()
    assert out.startswith("content\nto-err\n") and err == ""
    names = {row.split("=")[0] for row in out.splitlines()[2:]}
    assert names - {"PWD", "OLDPWD", "SHLVL", "_"} == {
        "HARNESS_COLOPHON_BIN", "HOME", "LANG", "PATH", "PYTHONDONTWRITEBYTECODE", "TMPDIR", "UV_CACHE_DIR",
        "UV_PROJECT_ENVIRONMENT", "UV_PYTHON", "UV_PYTHON_DOWNLOADS", "XDG_RUNTIME_DIR",
    }  # fmt: skip
    assert f"HOME={world.there}/trip-" in out
    assert world.nothing_left()
    # A test that opens a socket below it needs the room that is left of 107 characters.
    short = next(row for row in out.splitlines() if row.startswith("TMPDIR="))[7:]
    assert len(short) < 27 and not Path(short).exists()
    assert short.startswith("/dev/shm/harness-" if in_memory else "/var/tmp/harness-")


def test_another_version_that_is_installed_there_has_no_say(
    world: World, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """For some hours our machines have two. Both ends of a trip are the code of whoever asked."""
    there = world.base / "installed"
    venv.create(there, symlinks=True)
    (site,) = there.glob("lib/*/site-packages")
    for name in trip.CODE:
        file = site / "harness_core" / f"{name}.py"
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("raise ImportError('another version')\n")
    asked = [there / "bin/python", "-I", "-c", "import harness_core"]
    assert b"another version" in subprocess.run(asked, capture_output=True, check=False).stderr  # fmt: skip
    monkeypatch.setattr(sys, "executable", str(there / "bin/python"))
    done = world.go('echo "$PYTHONPATH"; exit 3', tests=True)
    assert done.outcome.exit_code == 3 and done.outcome.ended
    # The plugin that writes the results and the times came along too.
    assert capfd.readouterr().out.startswith(f"{world.there}/trip-")
    assert world.nothing_left()


# --- one case for each moment at which a side can go. The moments are in docs/room.md ---------------------------------


LARGE = 3_000_000


@pytest.mark.parametrize("how", ["closed", "silent"])
@pytest.mark.parametrize(
    "moment", ["our code goes", "the content goes", "its end goes"]
)
def test_the_line_breaks_before_the_end_of_the_content(
    world: World, monkeypatch: pytest.MonkeyPatch, moment: str, how: str
) -> None:
    """Nothing can have run there. Only once the end was sent does nobody here know whether it has arrived."""
    monkeypatch.setattr(trip, "SILENCE_S", SHORT)
    ran = world.base / "ran"
    if moment == "our code goes":
        world.count = 1000
    elif moment == "the content goes":
        (world.repo / "large").write_bytes(os.urandom(LARGE))
        world.commit()
        world.count = len(trip._code()) + LARGE // 2  # pyright: ignore[reportPrivateUsage]
    else:
        how = f"before-the-end-{how}"
    done = world.go(f"touch {ran}", how)
    broke = f"connection_{how.rpartition('-')[2]}"
    if moment == "its end goes":
        assert ended(done) == ("lost", broke) and "content" in world.heard
    else:
        assert ended(done)[0] == "not_started" and "content" not in world.heard
        assert ended(done)[1] in (broke, "connection_closed")
    wait_for(world.nothing_left)
    assert not ran.exists() and not (done.outcome.ended or done.outcome.removed)


@pytest.mark.parametrize("how", ["closed", "silent", "cancelled", "no patience"])
def test_it_ends_while_it_waits_for_a_place(
    world: World, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """It leaves the line there, and nothing of the content has gone."""
    monkeypatch.setattr(trip, "SILENCE_S", SHORT)
    line = world.room.folder / "waiting"
    with world.full():
        if how == "no patience":
            done = world.go("exit 0", wait=1)
        else:
            act = world.stop.set if how == "cancelled" else world.cut.touch
            breaker = when(lambda: "cores_taken" in world.heard, act)
            done = world.go("exit 0", how)
            breaker.join()
        wait_for(lambda: not [*line.iterdir()] and not [*world.there.glob("trip-*")])
    assert ended(done) == {
        "cancelled": ("cancelled", "before_the_command"),
        "no patience": ("no_room", "cores_taken"),
    }.get(how, ("not_started", f"connection_{how}"))
    assert set(world.heard) <= {"measuring", "cores_taken"}
    assert world.nothing_left()


@pytest.mark.parametrize("how", ["whole", "closed", "cancelled"])
def test_a_machine_behind_another_shell(world: World, how: str) -> None:
    """SSH ends somewhere else there, and only a command given to it leads to bash. That takes ours from its input."""
    world.shell = "true somewhere else; exec bash -s"
    (world.repo / "large").write_bytes(os.urandom(LARGE))
    world.commit()
    act = world.stop.set if how == "cancelled" else world.cut.touch
    breaker = when(lambda: world.alive() >= 1, act) if how != "whole" else None
    done = world.go("wc -c <large; cat file; exit 7" if how == "whole" else "sleep 70; :", how)  # fmt: skip
    if breaker:
        breaker.join()
    ends = {"whole": ("finished", ""), "closed": ("lost", "connection_closed"), "cancelled": ("cancelled", "")}  # fmt: skip
    assert ended(done) == ends[how]
    assert done.outcome.exit_code == (7 if how == "whole" else None)
    assert done.outcome.ended == (how != "closed")
    machine = trip.Machine(("sh", "-c"), sys.executable, world.uv, str(world.there), shell="exec bash -s")  # fmt: skip
    wait_for(world.nothing_left)
    assert trip.look(machine, Size(1, GIB // 4, 0))["obstacle"] == ""


@pytest.mark.parametrize("folder", ["ours/trips", "~/ours/trips"])
def test_the_folder_is_in_the_home_folder_wherever_the_shell_starts(
    world: World, folder: str
) -> None:
    """Where SSH ends in Windows it starts on the drive of Windows. There every file counts as a program."""
    elsewhere = world.base / "elsewhere"
    elsewhere.mkdir()
    machine = trip.Machine(("sh", "-c"), sys.executable, world.uv, folder, shell=f"cd {elsewhere}; exec bash -s")  # fmt: skip
    assert trip.look(machine, Size(1, GIB // 4, 0))["obstacle"] == ""
    assert (Path.home() / "ours/trips").is_dir()
    assert not [*elsewhere.iterdir()]


@pytest.mark.parametrize("shell", ["bash -s", "bash -O execfail -s", "bash -ls"])
def test_bash_runs_nothing_of_what_was_meant_for_us(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shell: str
) -> None:
    """The entry names a Python that is not there. What we send then must not be read as commands."""
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".bash_profile").write_text("shopt -s execfail\n")
    ran, code = tmp_path / "ran", f"\ntouch {tmp_path / 'ran'}\n".encode()
    monkeypatch.setattr(trip, "_code", lambda: code)
    machine = trip.Machine(("sh", "-c"), "/nowhere/python", "uv", str(tmp_path), shell=f"exec {shell}")  # fmt: skip
    with pytest.raises(trip.Gone, match="closed"):
        trip.look(machine)
    assert not ran.exists()


@pytest.mark.parametrize("count", [0, 2])
@pytest.mark.parametrize("moment", ["before", "in the middle", "at the end", "changed"])
def test_who_keeps_the_content_back_hears_how_it_ended_there(
    world: World, monkeypatch: pytest.MonkeyPatch, moment: str, count: int
) -> None:
    """A service holds the place there by then. So `ended` has to be true at once, and not a little later."""
    whole, asked = trip._packed, list[int]()  # pyright: ignore[reportPrivateUsage]
    if moment == "in the middle":
        (world.repo / "large").write_bytes(os.urandom(LARGE))
        world.commit()

    def packed(*given: Any) -> Iterator[bytes]:
        assert len(world.live()) == 1
        blocks = whole(*given)
        if moment == "in the middle":
            yield next(blocks)
        if moment != "at the end":
            world.stop.set()
        yield from blocks
        world.stop.set()

    def may() -> trip.Machine:
        asked.append(len(world.live()))
        if len(asked) > 1:
            raise HarnessError("machine_not_for_this_checkout")
        return trip.Machine(
            (sys.executable, "-I", str(world.base / "relay.py"), str(world.cut), "whole", "0"),
            sys.executable, world.uv, str(world.there),
        )  # fmt: skip

    monkeypatch.setattr(trip, "_packed", packed)
    more: dict[str, Any] = {"may": may} if moment == "changed" else {}
    done = world.go("exit 0", tests=bool(count), count=count, **more)
    assert world.nothing_left()
    assert (done.outcome.ended, done.outcome.removed) == (True, True)
    kept = ("not_started", "machine_settings_changed")
    assert ended(done) == (
        kept if moment == "changed" else ("cancelled", "before_the_command")
    )
    assert asked == ([0, 1] if moment == "changed" else [])
    assert not Path(f"{world.cut}.end").exists() and done.tests is None


@pytest.mark.parametrize("how", ["closed", "deaf", "cancelled"])
def test_it_ends_while_the_environment_is_built(
    world: World, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """The command has not begun. That is only said if the other end says it."""
    monkeypatch.setattr(trip, "SILENCE_S", SHORT)
    ran, building = world.base / "ran", world.base / "building"
    world.builds(f"touch {building}; sleep 70")
    act = world.stop.set if how == "cancelled" else world.cut.touch
    breaker = when(building.exists, act)
    done = world.go(f"touch {ran}", how)
    breaker.join()
    assert (
        ended(done)
        == {
            "closed": ("lost", "connection_closed"),
            "deaf": ("not_started", "connection_one_way"),
            "cancelled": ("cancelled", "before_the_command"),
        }[how]
    )
    assert done.outcome.removed == (how != "closed")
    wait_for(world.nothing_left)
    assert not ran.exists()


@pytest.mark.parametrize("how", ["closed", "silent", "deaf", "cancelled"])
def test_it_ends_while_the_command_runs(
    world: World, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """Also a process in a session of its own is gone, and the folder with it, before the next trip."""
    monkeypatch.setattr(trip, "SILENCE_S", SHORT)
    act = world.stop.set if how == "cancelled" else world.cut.touch
    breaker = when(lambda: world.alive() >= 2, act)
    done = world.go(f"setsid sh -c 'sleep 70; : {world.mark}' & sleep 70; :", how)
    breaker.join()
    assert ended(done) == {
        "cancelled": ("cancelled", ""),
        # The other end hears nothing any more and ends the run. Nobody here has cancelled it.
        "deaf": ("lost", "connection_one_way"),
    }.get(how, ("lost", f"connection_{how}"))
    answered = how in ("deaf", "cancelled")
    assert (done.outcome.ended, done.outcome.removed) == (answered, answered)
    wait_for(world.nothing_left)


def test_half_an_answer_is_none(world: World) -> None:
    assert ended(world.go("exit 0", "half")) == ("lost", "connection_closed")
    wait_for(world.nothing_left)


@pytest.mark.parametrize("how", ["kept", "kept-silent"])
def test_an_answer_counts_when_only_the_goodbye_is_missing(
    world: World, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    monkeypatch.setattr(trip, "SILENCE_S", SHORT)
    done = world.go("exit 0", how).outcome
    assert (done.outcome, done.exit_code) == ("finished", 0)
    # The end of all of it was seen there. That its folder is gone was not heard here.
    assert (done.ended, done.removed) == (True, False)
    wait_for(world.nothing_left)


@pytest.mark.parametrize("where", ["/var/tmp", "/dev/shm"])
def test_the_other_end_is_killed_and_the_next_trip_clears_up(
    world: World, where: str
) -> None:
    def kill() -> None:
        os.kill(int((world.base / "cut.far").read_text()), signal.SIGKILL)

    made = world.base / "made"
    breaker = when(made.exists, kill)
    done = world.go(
        f"cd $TMPDIR; mkdir -p kept/in; chmod 500 kept; touch {made}; sleep 70; :",
        in_memory=where == "/dev/shm",
    )
    breaker.join()
    assert ended(done) == ("lost", "connection_closed")
    wait_for(lambda: world.alive() == 0)
    (own,) = world.there.glob("trip-*")
    short = Path(where, json.loads((own / "short").read_text())[0])
    assert short.is_dir()
    assert world.go("exit 0").outcome.exit_code == 0
    wait_for(world.nothing_left)
    assert not short.exists()


@pytest.mark.parametrize("what", ["full", "hangs"])
def test_the_other_end_cannot_store_what_arrives(
    world: World, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    """A disk that is full, or one that does not answer. It says so and goes away, whoever is still stuck there."""
    if what == "full":
        (world.repo / "large").write_bytes(os.urandom(LARGE))
        world.commit()
        there_too(
            monkeypatch,
            f"import resource; resource.setrlimit(resource.RLIMIT_FSIZE,({LARGE // 2},)*2)",
        )
        packed = trip._packed  # pyright: ignore[reportPrivateUsage]

        def slowly(*given: Any) -> Generator[bytes]:
            """The other end has long said why when the rest is sent."""
            sent = 0
            for block in packed(*given):
                if sent < LARGE * 0.8 <= (sent := sent + len(block)):
                    time.sleep(4)
                yield block

        monkeypatch.setattr(trip, "_packed", slowly)
    else:
        there_too(monkeypatch, "os.rename=lambda *_: __import__('time').sleep(90)")
        there_too(monkeypatch, "trip._PREPARE_S=3; trip._REPLY_S=1")
    start = time.monotonic()
    done = world.go("exit 0")
    why = "OSError" if what == "full" else "content_timed_out"
    assert ended(done) == ("not_started", why) and time.monotonic() - start < 40
    assert (done.outcome.ended, done.outcome.removed) == (True, True)
    assert world.nothing_left()


def test_two_ends_that_wait_for_each_other_do_not_wait_for_ever(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both are alive and say so. That alone must not keep anybody waiting."""
    monkeypatch.setattr(trip, "BEAT_S", 0.1)
    ends = [os.pipe(), os.pipe()]
    here = trip.Line(ends[0][0], ends[1][1], Stop())
    there = trip.Line(ends[1][0], ends[0][1], Stop())
    start = time.monotonic()
    with pytest.raises(trip.Gone, match="stuck"):
        here.receive(within=1)
    assert 1 <= time.monotonic() - start < 5
    for line in (here, there):
        line.close()
        os.close(line.source)


def frame(kind: bytes, body: bytes = b"") -> bytes:
    return kind + len(body).to_bytes(4) + body


@contextmanager
def far_end(
    monkeypatch: pytest.MonkeyPatch, stop: Stop, first: bytes, ever: bytes
) -> Generator[None]:
    """The other end at its worst. It never says how it ended, and never falls silent. After 8 seconds it is gone."""
    down, up, over = os.pipe(), os.pipe(), threading.Event()

    def talk() -> None:
        os.write(down[1], first)
        until = time.monotonic() + 8
        while not over.wait(0.05) and time.monotonic() < until:
            os.write(down[1], ever)
        os.close(down[1])

    @contextmanager
    def connected(*_args: object, **_more: object) -> Generator[trip.Line]:
        line = trip.Line(down[0], up[1], stop)
        try:
            yield line
        finally:
            line.close()

    monkeypatch.setattr(trip, "outside", lambda: None)
    monkeypatch.setattr(trip, "_connected", connected)
    thread = threading.Thread(target=talk)
    thread.start()
    try:
        yield
    finally:
        over.set()
        thread.join()
        os.close(down[0])
        os.close(up[0])


@pytest.mark.parametrize("ever", [frame(b"."), frame(b"s", b"in_line")], ids=["lives", "talks"])  # fmt: skip
@pytest.mark.parametrize("moment", ["it waits", "content goes", "it runs", "changed"])
def test_whoever_hangs_up_waits_so_long_and_no_longer(
    monkeypatch: pytest.MonkeyPatch, moment: str, ever: bytes
) -> None:
    """Whatever else comes from there, and wherever the run was. What was not heard is not said."""
    monkeypatch.setattr(trip, "_REPLY_S", 0.5)
    stop, looks = Stop(), list[int]()

    def packed(*_args: object) -> Generator[bytes]:
        yield b"x"
        if moment == "content goes":
            stop.set()

    def may() -> trip.Machine:
        looks.append(1)
        other = "elsewhere" if moment == "changed" and len(looks) == 2 else ""
        return trip.Machine((), "", "", other)

    monkeypatch.setattr(trip, "_packed", packed)
    first = frame(b"s", b"in_line" if moment == "it waits" else b"content")
    timer = threading.Timer(0.3, stop.set)
    if moment in ("it waits", "it runs"):
        timer.start()
    with far_end(monkeypatch, stop, first, ever):
        start = time.monotonic()
        done = trip.travel(
            trip.Machine((), "", "", ""), Path("/"), "tree", ["true"], may=may,
            size=Size(1, 1, 0), purpose="check", limit=3600, wait=3600, stop=stop,
        )  # fmt: skip
        assert time.monotonic() - start < 4
    how = {
        "it runs": ("cancelled", ""),
        "changed": ("not_started", "machine_settings_changed"),
    }
    assert ended(done) == how.get(moment, ("cancelled", "before_the_command"))
    assert not (done.outcome.ended or done.outcome.removed)


def test_waiting_ends_at_its_time_and_not_with_the_next_silence() -> None:
    ends = os.pipe(), os.pipe()
    line = trip.Line(ends[0][0], ends[1][1], Stop())
    line.silence = 6
    timer = threading.Timer(0.3, os.write, (ends[0][1], frame(b".")))
    timer.start()
    start = time.monotonic()
    with pytest.raises(trip.Gone, match="stuck"):
        line.receive(within=0.6)
    assert 0.6 <= time.monotonic() - start < 3
    line.close()
    timer.join()
    for fd in (*ends[0], ends[1][0]):
        os.close(fd)


@pytest.mark.parametrize("who", ["cancels", "hangs up", "hangs up beside a sign of life"])  # fmt: skip
def test_an_end_that_takes_nothing_more_keeps_nobody(
    monkeypatch: pytest.MonkeyPatch, who: str
) -> None:
    """The way there is full. Whoever wants to go would otherwise wait until that counts as silence."""
    ends, stop = (os.pipe(), os.pipe()), Stop()
    os.set_blocking(ends[1][1], False)
    with suppress(BlockingIOError):
        while True:
            os.write(ends[1][1], bytes(1 << 16))
    os.set_blocking(ends[1][1], True)
    alone = who == "hangs up beside a sign of life"
    monkeypatch.setattr(trip, "BEAT_S", 0.1 if alone else 60)
    line = trip.Line(ends[0][0], ends[1][1], stop)
    line.silence = 6 if alone else 24
    said, start = list[str](), time.monotonic()

    def say(what: Callable[[], object]) -> None:
        try:
            what()
        except trip.Gone as gone:
            said.append(str(gone))

    ways = (lambda: line.send(b"c", b"x"), lambda: line.last(b"c", stop))
    waits = [threading.Thread(target=say, args=(way,)) for way in ways if not alone]
    for thread in waits:
        thread.start()
    time.sleep(0.6)
    stop.set() if who == "cancels" else line.close()
    for thread in waits:
        thread.join()
    line.close()
    assert time.monotonic() - start < 4
    assert said == ["closed"] * len(waits)
    for fd in (*ends[0], ends[1][0]):
        os.close(fd)


def test_git_ends_with_the_content_and_not_with_the_answer(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    (world.repo / "large").write_bytes(os.urandom(LARGE))
    world.commit()
    started, pack = list[subprocess.Popen[bytes]](), content.pack

    def seen(repo: Path, tree: str) -> subprocess.Popen[bytes]:
        started.append(pack(repo, tree))
        return started[-1]

    class Broken:
        def send(self, _kind: bytes, _body: bytes) -> None:
            assert started[0].poll() is None
            raise trip.Gone("closed")

    monkeypatch.setattr(content, "pack", seen)
    blocks = trip._packed(world.repo, content.tree_of(world.repo, "HEAD"), Stop())  # pyright: ignore[reportPrivateUsage]
    line: Any = Broken()
    assert trip._give(line, blocks, Stop()) == "connection_closed"  # pyright: ignore[reportPrivateUsage]
    # The caller still has the blocks, and listens for the answer now.
    assert started[0].poll() is not None and blocks is not None


def test_a_line_that_is_reset_is_a_closed_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """An error of the system must not get past those who know what a lost line means."""

    def reset(_fd: int, _size: int) -> bytes:
        raise ConnectionResetError

    (source, other), (rest, sink) = os.pipe(), os.pipe()
    line = trip.Line(source, sink, Stop())
    os.write(other, b"r")
    with monkeypatch.context() as patched, pytest.raises(trip.Gone, match="closed"):
        patched.setattr(os, "read", reset)
        line.receive(within=5)
    line.close()
    for end in (source, other, rest):
        os.close(end)


def test_a_quiet_command_outlasts_the_silence(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(trip, "SILENCE_S", SHORT)
    done = world.go(f"sleep {SHORT + 4}; exit 8")
    assert (done.outcome.outcome, done.outcome.exit_code) == ("finished", 8)


# --- others on that machine -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("what", ["folder", "link"])
def test_a_temporary_folder_that_took_the_name_is_left(world: World, what: str) -> None:
    """A trip was killed, its temporary folder went away, and somebody else made one of the same name, or a link."""
    own = world.there / "trip-abcdefgh"
    own.mkdir(parents=True)
    with tempfile.TemporaryDirectory(prefix="harness-", dir="/var/tmp") as other:
        kept, info = Path(other, "kept"), os.stat(other)
        kept.touch()
        name = Path(other)
        if what == "link":
            name = Path(f"{other}-link")
            name.symlink_to(other)
        note = [name.name, info.st_dev, info.st_ino + 1]
        (own / "short").write_text(json.dumps(note))
        try:
            assert world.go("exit 0").outcome.exit_code == 0
            wait_for(world.nothing_left)
            assert kept.exists() and name.exists()
        finally:
            if what == "link":
                name.unlink()


def test_a_place_that_is_no_longer_used_is_cleared_once_nobody_is_there(
    tmp_path: Path,
) -> None:
    old = tmp_path / "trips"
    trip.forget(old)
    assert not old.exists()
    for name in ("trip-abcdefgh/src", "trip-held0000", "packages/wheels", "somebodys"):
        (old / name).mkdir(parents=True)
    hold = os.open(old / "trip-held0000", os.O_RDONLY)
    fcntl.flock(hold, fcntl.LOCK_EX)
    trip.forget(old)
    left = {"trip-held0000", "packages", "somebodys"}
    assert {path.name for path in old.iterdir()} == left
    os.close(hold)
    (old / "somebodys").rmdir()
    trip.forget(old)
    assert old.is_dir() and not [*old.iterdir()]


def test_a_running_trip_is_not_cleared_by_the_next(world: World) -> None:
    done: list[trip.Arrival] = []
    first = threading.Thread(
        target=lambda: done.append(world.go("sleep 4; cat file; exit 5"))
    )
    first.start()
    wait_for(lambda: world.alive() >= 1 and "content" in world.heard)
    assert world.go("exit 0").outcome.exit_code == 0
    first.join()
    assert (done[0].outcome.exit_code, done[0].outcome.removed) == (5, True)


def test_nothing_of_ours_arrives_while_another_project_holds_the_machine(
    world: World,
) -> None:
    """Not even the content does. It goes on by itself once the other lets go."""
    pause = world.room.limits.pause
    assert pause is not None
    pause.parent.mkdir()
    forgotten = world.there / "trip-abcdefgh"
    forgotten.mkdir(parents=True)
    with subprocess.Popen(
        ["flock", "-s", "-o", str(pause), "sleep", "60"], start_new_session=True
    ) as other:
        try:
            wait_for(lambda: pause.exists() and not unheld(pause))
            done = world.go("exit 0", wait=2)
            assert ended(done) == ("no_room", "paused") and done.outcome.removed
            assert done.outcome.waited_s >= 2 and set(world.heard) == {"paused"}
            assert forgotten.exists()

            def let_go() -> None:
                own = next(world.there.glob("trip-*/code")).parent
                inside.extend((x.name, x.stat().st_size) for x in own.iterdir())
                os.killpg(other.pid, signal.SIGKILL)

            inside: list[tuple[str, int]] = []
            breaker = when(lambda: len(world.heard) > 4, let_go)
            done = world.go("exit 4")
            breaker.join()
        finally:
            with suppress(ProcessLookupError):
                os.killpg(other.pid, signal.SIGKILL)
    assert {name for name, _ in inside} == {
        "code",
        "home",
        "job",
        "pack",
        "short",
        "tools",
    }
    assert dict(inside)["pack"] == 0 and done.outcome.exit_code == 4
    assert world.nothing_left()


@pytest.mark.parametrize("why", ["room_too_large", "room_not_set", "room_run_inside_a_run"])  # fmt: skip
def test_a_refusal_is_told_here(
    world: World, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """The first two are found there. A run inside a run would hold two places, so it is refused before anything goes."""
    size = Size(99 if why == "room_too_large" else 1, GIB, 0)
    if why == "room_not_set":
        world.room.config.host_toml.unlink()
    if why == "room_run_inside_a_run":

        def refuse() -> None:
            raise HarnessError(why)

        monkeypatch.setattr(trip, "outside", refuse)
        with pytest.raises(HarnessError, match=why):
            world.go("exit 0")
        assert not Path(f"{world.cut}.far").exists()
    else:
        done = world.go("exit 0", size=size)
        assert ended(done) == ("not_started", why) and done.outcome.removed
    assert world.nothing_left()


@pytest.mark.parametrize("count", [0, 2])
def test_a_room_that_is_blocked_there_says_the_way_out_here(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    count: int,
) -> None:
    there_too(
        monkeypatch,
        "from harness_core import run_service as r\n"
        f"one=r.Run('harness-run-{1:08x}-{2:016x}.service',r.LEAST,'','','','',True,0,0,'not_listed')\n"
        "r.UserServices.runs=lambda _: [one]",
    )
    done = world.go("exit 0", wait=1, tests=bool(count), count=count)
    assert ended(done) == ("not_started", "room_run_unknown")
    assert "run_unknown" in world.heard
    unit, out = f"harness-run-{1:08x}-{2:016x}.service", capfd.readouterr().out
    assert f"nobody can say what {unit} takes (not_listed" in out
    assert f"this ends it: systemctl --user stop {unit}" in out
    wait_for(world.nothing_left)


@pytest.mark.parametrize("count", [0, 2])
def test_why_there_is_no_place_is_told_as_it_is(world: World, count: int) -> None:
    """Also of a set. Its search has not begun then, so there is no plan, and nothing to count."""

    def go(**more: Any) -> tuple[str, str]:
        done = world.go("exit 0", tests=True, count=count, **more)
        assert done.tests is None and done.outcome.removed
        # Nothing was ever made, so nothing can be left.
        assert done.outcome.ended
        return ended(done)

    with world.full():
        assert go(wait=1) == ("no_room", "cores_taken")
    assert go(size=Size(3, GIB // 4, 0)) == ("not_started", "room_too_large")
    paths.resolve().host_toml.unlink()
    assert go() == ("not_started", "room_not_set")


@pytest.mark.parametrize(
    "answer",
    [
        "{'outcome': {'outcome': 'finished'}}",
        "{**old(*a), 'outcome': {**old(*a)['outcome'], 'exit_code': '0'}}",
        "{**old(*a), 'changed': [['one']]}",
        "[]",
        "7",
    ],
)
def test_an_answer_that_is_not_ours_is_none(
    world: World, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    """The command has run there, so nobody knows how it ended."""
    said = answer.replace("old(*a)", "said")
    lines = ("old=trip._answer", "def other(*a):", " said=old(*a)", f" return {said}")
    there_too(monkeypatch, "\n".join([*lines, "trip._answer=other"]))
    assert ended(world.go("exit 0")) == ("lost", "connection_not_understood")
    wait_for(world.nothing_left)


def rows(*pairs: tuple[str, str]) -> str:
    return "".join(json.dumps(pair) + "\n" for pair in (*pairs, ("over", "")))


FINE = Outcome("finished", 0, run="x", ended=True, looked=True).to_dict()
OTHER = Outcome("lost", run="x", ended=True).to_dict()
TWO = rows(("found", "a"), ("found", "b"))
WITH = ("with", "python 3.15.2")
ONE_TEST = rows(WITH, ("found", "a"), ("passed", "a"))
EARLY = ("no_room", "not_started", "cancelled")
type Said = tuple[bytes, bytes] | trip.Gone | None


def says(text: str, kind: bytes = b"s") -> Said:
    return kind, text.encode()


def plan(cut: Any = (["a"], ["b"]), found: Any = TWO, **more: Any) -> Said:
    said = {"parts": cut, "found": found, "outcome": FINE | {"looked": False} | more}
    return b"p", json.dumps(said).encode()


def part(number: Any, name: str, text: Any = None, **more: Any) -> Said:
    if text is None:
        text = rows(WITH, ("found", name), ("passed", name))
    none = list[Any]()
    row = {"part": number, "outcome": FINE | more, "rows": text, "changed": none}
    return b"p", json.dumps(row).encode()


def early(number: int, how: str, reason: str = "x", run: str = "") -> Said:
    """A part without any test: it has no room, cannot be started, or was ended."""
    more = {"reason": reason, "run": run, "exit_code": None, "looked": False}
    return part(number, "", "", outcome=how, **more)


def untried(*numbers: int) -> list[Said]:
    return [early(number, "not_started", "not_tried") for number in numbers]


def result(how: str = "finished", reason: str = "", **more: Any) -> Said:
    outcome = FINE if how == "finished" else OTHER | {"outcome": how}
    text = ONE_TEST if how not in EARLY else ""
    keys = ("tests", "beside", "tools", "prepare")
    other = {key: more.pop(key) for key in keys if key in more}
    end, none = outcome | {"reason": reason} | more, list[Any]()
    said = {"outcome": end, "changed": none, "tests": text, "tools": none, "prepare": none}  # fmt: skip
    said |= other
    return b"r", json.dumps(said).encode()


CONTENT, REMOVED, ODD = says("content"), (b"d", b""), says("?", b"z")
WAITS, CLOSED, STOP = says("cores_taken"), trip.Gone("closed"), None
A, B, PLAN = part(1, "a"), part(2, "b"), plan()
THREE = plan((["a"], ["b"], ["c"]), rows(("found", "a"), ("found", "b"), ("found", "c")))  # fmt: skip
UNKNOWN = "connection_not_understood"

# Where the caller stands, what comes then, and how it ends: for one run, and for a set in two parts.
TALKS: dict[str, tuple[int, list[Said], tuple[str, str]]] = {
    # Connected, or waiting for room. Nothing can have run.
    "waits": (0, [WAITS, WAITS, CONTENT, result(), REMOVED], ("finished", "")),
    "plan before the content": (2, [PLAN], ("not_started", UNKNOWN)),
    "part before the content": (2, [A], ("not_started", UNKNOWN)),
    "no room": (0, [WAITS, result("no_room", "paused"), REMOVED], ("no_room", "paused")),
    "not started": (0, [result("not_started", "x"), REMOVED], ("not_started", "x")),
    "cancelled by nobody here": (0, [result("cancelled")], ("not_started", "connection_one_way")),
    "passed before the content": (0, [result(), REMOVED], ("not_started", UNKNOWN)),
    "set passed before the content": (2, [result(), REMOVED], ("not_started", UNKNOWN)),
    "ended before the content": (0, [result("timed_out")], ("not_started", UNKNOWN)),
    "lost before the content": (0, [result("lost")], ("not_started", UNKNOWN)),
    "removed before the content": (0, [REMOVED], ("not_started", UNKNOWN)),
    "closed before the content": (0, [WAITS, CLOSED], ("not_started", "connection_closed")),
    "odd before the content": (0, [ODD], ("not_started", UNKNOWN)),
    "stopped before the content": (0, [WAITS, STOP, CLOSED], ("cancelled", "before_the_command")),
    # The content is there. From now on it may have run.
    "waits after the content": (0, [CONTENT, WAITS, result(), REMOVED], ("finished", "")),
    "content twice": (0, [CONTENT, CONTENT], ("lost", UNKNOWN)),
    "a plan nobody asked for": (0, [CONTENT, PLAN], ("lost", UNKNOWN)),
    "a part nobody asked for": (0, [CONTENT, A], ("lost", UNKNOWN)),
    "never began": (0, [CONTENT, result("not_started", "x")], ("not_started", "x")),
    "never began, by nobody here": (0, [CONTENT, result("cancelled", "before_the_command")], ("not_started", "connection_one_way")),
    "ended by nobody here": (0, [CONTENT, result("cancelled")], ("lost", "connection_one_way")),
    "at its limit": (0, [CONTENT, result("timed_out")], ("timed_out", "")),
    "no code": (0, [CONTENT, result(exit_code=None)], ("lost", UNKNOWN)),
    "no such code": (0, [CONTENT, result(exit_code=256)], ("lost", UNKNOWN)),
    "a limit with a code": (0, [CONTENT, result("timed_out", exit_code=0)], ("lost", UNKNOWN)),
    "not looked at": (0, [CONTENT, result(looked=False)], ("incomplete", "not_looked_at")),
    "removed without a result": (0, [CONTENT, REMOVED], ("lost", UNKNOWN)),
    "closed": (0, [CONTENT, CLOSED], ("lost", "connection_closed")),
    "odd": (0, [CONTENT, ODD], ("lost", UNKNOWN)),
    "stopped without an answer": (0, [CONTENT, STOP, CLOSED], ("cancelled", "")),
    "stopped with an answer": (0, [CONTENT, STOP, result("cancelled"), REMOVED], ("cancelled", "")),
    "stopped too late": (0, [CONTENT, STOP, result(), REMOVED], ("finished", "")),
    # A set in parts. How it ended follows from them, whatever the other end thinks of it.
    "a set": (2, [CONTENT, PLAN, A, WAITS, B, result(), REMOVED], ("finished", "")),
    "a set in another order": (2, [CONTENT, PLAN, B, A, result(), REMOVED], ("finished", "")),
    "a set that says it is lost": (2, [CONTENT, PLAN, A, B, result("lost")], ("finished", "")),
    "a set that says it never began": (2, [CONTENT, PLAN, A, result("not_started")], ("incomplete", "part_missing")),
    "no plan": (2, [CONTENT, result()], ("lost", UNKNOWN)),
    "no plan, never began": (2, [CONTENT, result("not_started", "x")], ("not_started", "x")),
    "no part": (2, [CONTENT, PLAN, result()], ("incomplete", "part_missing")),
    "one part missing": (2, [CONTENT, PLAN, A, result()], ("incomplete", "part_missing")),
    # A search that never began has no plan, and its own reason is the answer.
    "no room for the search": (2, [WAITS, result("no_room", "cores_taken"), REMOVED], ("no_room", "cores_taken")),
    "a search that may not run": (2, [result("not_started", "room_not_set"), REMOVED], ("not_started", "room_not_set")),
    "a search on other content": (2, [CONTENT, result("not_started", "x"), REMOVED], ("not_started", "x")),
    # Every part is heard. What the worst of them says holds for all.
    "all heard, one without room": (3, [CONTENT, THREE, A, early(2, "no_room"), *untried(3), result()], ("incomplete", "part_no_room")),
    "all heard, one not started": (3, [CONTENT, THREE, A, early(2, "not_started"), *untried(3), result()], ("incomplete", "part_not_started")),
    "all heard, no room for any": (3, [CONTENT, THREE, early(1, "no_room"), *untried(2, 3), result()], ("no_room", "x")),
    "all heard, no room and one broken": (3, [CONTENT, THREE, early(1, "no_room"), early(2, "not_started", "y"), *untried(3), result()], ("not_started", "y")),
    "all heard, one broken and no room": (3, [CONTENT, THREE, early(1, "not_started", "y"), early(2, "no_room"), *untried(3), result()], ("not_started", "y")),
    "all heard, one never tried": (2, [CONTENT, PLAN, A, *untried(2), result()], ("incomplete", "part_not_started")),
    # "Not tried" is a word for a part that was not started, and beside any other end it means nothing.
    "a pass that says it was not tried": (2, [CONTENT, PLAN, part(1, "a", reason="not_tried"), part(2, "b", outcome="incomplete", reason="x"), result()], ("incomplete", "x")),
    "a limit that says it was not tried": (2, [CONTENT, PLAN, early(1, "timed_out", "not_tried", "x"), early(2, "no_room"), result()], ("timed_out", "not_tried")),
    # Of a part that is not heard nobody knows anything, whatever the others say.
    "only the second, without room": (3, [CONTENT, THREE, early(2, "no_room"), result()], ("incomplete", "part_missing")),
    "a gap in the middle": (3, [CONTENT, THREE, A, early(3, "no_room"), result()], ("incomplete", "part_missing")),
    "only one, and it was cancelled": (3, [CONTENT, THREE, STOP, early(1, "cancelled", "", "x"), result()], ("cancelled", "")),
    "only one, and it was cancelled early": (3, [CONTENT, THREE, STOP, early(1, "cancelled", "before_the_command", "x"), result()], ("cancelled", "part_cancelled")),
    "only one, and it was not started": (3, [CONTENT, THREE, early(1, "not_started", "x", "x"), result()], ("incomplete", "part_missing")),
    "only one, at its limit": (3, [CONTENT, THREE, early(1, "timed_out", "", "x"), result()], ("timed_out", "")),
    # Each part is asked with what it was given.
    "one part passes the tests of all": (2, [CONTENT, PLAN, part(1, "", rows(("passed", "a"), ("passed", "b"))), part(2, "", rows()), result()], ("incomplete", "tests")),
    "two parts pass each other's tests": (2, [CONTENT, PLAN, part(1, "", rows(("found", "a"), ("passed", "b"))), part(2, "", rows(("found", "b"), ("passed", "a"))), result()], ("incomplete", "tests")),
    "a part finds a test twice": (2, [CONTENT, PLAN, part(1, "", rows(("found", "a"), ("found", "a"), ("passed", "a"))), B, result()], ("incomplete", "tests")),
    "a part finds more than it was given": (2, [CONTENT, PLAN, part(1, "", rows(("found", "a"), ("found", "b"), ("passed", "a"))), B, result()], ("incomplete", "tests")),
    "a part that breaks off": (2, [CONTENT, PLAN, part(1, "", rows(("found", "a"), ("passed", "a")).rpartition('["over')[0]), B, result()], ("incomplete", "tests")),
    "results of a part that never began": (2, [CONTENT, PLAN, part(1, "a", outcome="no_room", exit_code=None, looked=False)], ("lost", UNKNOWN)),
    "results of a run that never began": (0, [CONTENT, result("not_started", tests=ONE_TEST)], ("lost", UNKNOWN)),
    "a pass without a version": (0, [CONTENT, result(tests=rows(("found", "a"), ("passed", "a")))], ("incomplete", "tests")),
    "a part without a version": (2, [CONTENT, PLAN, part(1, "", rows(("found", "a"), ("passed", "a"))), B, result()], ("incomplete", "tests")),
    # Another type is not understood, and nothing breaks.
    "a plan without tests": (2, [CONTENT, plan(found=None)], ("lost", UNKNOWN)),
    "a plan of names": (2, [CONTENT, plan(["a", "b"])], ("lost", UNKNOWN)),
    "a plan of numbers": (2, [CONTENT, plan([[1], [2]])], ("lost", UNKNOWN)),
    "a part without rows": (2, [CONTENT, PLAN, part(1, "a", 123)], ("lost", UNKNOWN)),
    "a part that is true": (2, [CONTENT, PLAN, part(True, "a")], ("lost", UNKNOWN)),
    "a part that is a list": (2, [CONTENT, PLAN, (b"p", b"[1]")], ("lost", UNKNOWN)),
    "an answer without tests": (0, [CONTENT, result(tests=None)], ("lost", UNKNOWN)),
    "an answer with more": (0, [CONTENT, result(beside=1)], ("lost", UNKNOWN)),
    "a part before its plan": (2, [CONTENT, A], ("lost", UNKNOWN)),
    "two plans": (2, [CONTENT, PLAN, plan((["a"],), rows(("found", "a")))], ("lost", UNKNOWN)),
    "less than was found": (2, [CONTENT, plan((["a"],))], ("lost", UNKNOWN)),
    "one test twice": (2, [CONTENT, plan((["a"], ["b", "a"]))], ("lost", UNKNOWN)),
    "a plan of another kind": (2, [CONTENT, plan(5)], ("lost", UNKNOWN)),
    "an empty part": (2, [CONTENT, plan((["a"], ["b"], []))], ("lost", UNKNOWN)),
    "a search without its end": (2, [CONTENT, plan(found=TWO.rpartition('["over')[0])], ("lost", UNKNOWN)),
    "a search with its end in front": (2, [CONTENT, plan(found='["over", ""]\n' + TWO.rpartition('["over')[0])], ("lost", UNKNOWN)),
    "a search that never began and found tests": (2, [CONTENT, plan((), TWO, outcome="no_room", exit_code=None)], ("lost", UNKNOWN)),
    "a plan of a search that never began": (2, [CONTENT, plan((), "", outcome="not_started", exit_code=None)], ("lost", UNKNOWN)),
    "a plan of a search that was cancelled": (2, [CONTENT, STOP, plan((), TWO, outcome="cancelled", exit_code=None, reason="before_the_command"), result()], ("cancelled", "")),
    "a search that may go on": (2, [CONTENT, plan(ended=False)], ("lost", UNKNOWN)),
    "a search that found nothing": (2, [CONTENT, plan((), rows()), result()], ("incomplete", "not_all_found")),
    "a search at its limit": (2, [CONTENT, plan((), "", outcome="timed_out", exit_code=None), result()], ("timed_out", "")),
    "part 0": (2, [CONTENT, PLAN, part(0, "b")], ("lost", UNKNOWN)),
    "part 3": (2, [CONTENT, PLAN, part(3, "b")], ("lost", UNKNOWN)),
    "a part twice": (2, [CONTENT, PLAN, A, A], ("lost", UNKNOWN)),
    "a part without a code": (2, [CONTENT, PLAN, part(1, "a", exit_code=None)], ("lost", UNKNOWN)),
    "a part that was not looked at": (2, [CONTENT, PLAN, part(1, "a", looked=False), B, result()], ("incomplete", "not_looked_at")),
    "content after a part": (2, [CONTENT, PLAN, A, CONTENT], ("lost", UNKNOWN)),
    "removed after a part": (2, [CONTENT, PLAN, A, REMOVED], ("lost", UNKNOWN)),
    "closed after a part": (2, [CONTENT, PLAN, A, CLOSED], ("lost", "connection_closed")),
    "stopped after a part": (2, [CONTENT, PLAN, A, STOP, CLOSED], ("cancelled", "")),
    # The result is there, and nothing takes it back.
    "a reason after the result": (0, [CONTENT, result(), WAITS], ("finished", "")),
    "a part after the result": (2, [CONTENT, PLAN, A, B, result(), B], ("finished", "")),
    "a result after the result": (0, [CONTENT, result(), result("lost")], ("finished", "")),
    "odd after the result": (0, [CONTENT, result(), ODD], ("finished", "")),
    "closed after the result": (0, [CONTENT, result(), CLOSED], ("finished", "")),
    "stopped after the result": (0, [CONTENT, result(), STOP, CLOSED], ("finished", "")),
}  # fmt: skip


class Talk:
    """The other end speaks our words. Whether they add up is for the caller to see."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, said: list[Said]) -> None:
        self.left, self.stop, self.sent, self.met = [*said], Stop(), list[bytes](), 0
        self.closed, self.breaks = 0, False

        @contextmanager
        def connected(*_args: object, **_more: object) -> Generator[Talk]:
            self.met += 1
            yield self

        def packed(*_args: object) -> Generator[bytes]:
            yield b"x"

        monkeypatch.setattr(trip, "outside", lambda: None)
        monkeypatch.setattr(trip, "_connected", connected)
        monkeypatch.setattr(trip, "_packed", packed)

    def send(self, kind: bytes, _body: bytes = b"") -> None:
        if kind == b"c" and self.breaks:
            raise trip.Gone("closed")
        self.sent.append(kind)

    def last(self, kind: bytes, stop: Stop) -> bool:
        if not stop.is_set():
            self.sent.append(kind)
        return not stop.is_set()

    def close(self) -> None:
        self.closed += 1

    def receive(self, _within: float) -> tuple[bytes, bytes]:
        while (now := self.left.pop(0) if self.left else CLOSED) is STOP:
            self.stop.set()
        if isinstance(now, trip.Gone):
            raise now
        assert now is not None
        return now

    def go(self, count: int, may: Callable[[], trip.Machine] | None = None, **more: Any) -> trip.Arrival:  # fmt: skip
        machine = trip.Machine((), "", "", "")
        return trip.travel(
            machine, Path("/"), "tree", ["true"], may=may or (lambda: machine),
            size=Size(1, 1, 0), purpose="check", limit=1, wait=1,
            tests=True, count=count, stop=self.stop, **more,
        )  # fmt: skip


@pytest.mark.parametrize("name", TALKS)
def test_the_end_follows_from_what_came_and_when(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """A row of the table in `docs/room.md`. A pass that is none would be the worst of all."""
    count, said, ends = TALKS[name]
    talk = Talk(monkeypatch, said)
    done = talk.go(count)
    assert ended(done) == ends
    assert done.outcome.removed == (said[-1] == REMOVED and ends[1] != UNKNOWN)
    assert talk.sent.count(b"c") == 2 * (CONTENT in said)
    if PLAN in said and A in said and B not in said:
        assert done.tests is not None and done.tests["rest"] == ["b"]
    if name == "stopped without an answer" or name.startswith(
        ("only", "a gap", "no part")
    ):
        assert not (done.outcome.ended or done.outcome.never_began)
    if name.startswith("all heard"):
        assert done.outcome.ended
    # Where nothing has run there is nothing to count.
    if done.outcome.never_began and PLAN not in said and THREE not in said:
        assert done.tests is None


def test_what_a_part_says_of_itself_stays_with_the_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for more, ends in (({"exit_code": 7}, (7, True)), ({"ended": False}, (0, False))):
        said = [CONTENT, PLAN, part(1, "a", **more), B, result(ran_s=2.5), REMOVED]
        done = Talk(monkeypatch, said).go(2).outcome
        assert (done.outcome, done.exit_code, done.ended, done.ran_s) == ("finished", *ends, 2.5)  # fmt: skip


def done(argv: Any, code: Any = 0, ran_s: Any = 1.5) -> dict[str, Any]:
    return {"argv": argv, "exit_code": code, "ran_s": ran_s}


HAD, READY = [["loom-7", "7.1.0"], ["dye-2", "2.0"]], [done(["a", "1"]), done(["b"])]
NEVER = ("not_started", "prepare_failed")
# What came of two tools and two preparations, and how the trip ends then.
ANSWERS: dict[str, tuple[Said, tuple[str, str]]] = {
    "all there": (result(tools=HAD, prepare=READY), ("finished", "")),
    "nothing there": (result(), ("lost", UNKNOWN)),
    "one tool less": (result(tools=HAD[:1], prepare=READY), ("lost", UNKNOWN)),
    "another tool": (result(tools=[HAD[0], ["ink-2", "2.0"]], prepare=READY), ("lost", UNKNOWN)),
    "one more tool": (result(tools=[*HAD, ["ink-2", "2.0"]], prepare=READY), ("lost", UNKNOWN)),
    "a tool of another version": (result(tools=[["loom-7", "17.1.0"], HAD[1]], prepare=READY), ("lost", UNKNOWN)),
    "a tool without a version": (result(tools=[HAD[0], ["dye-2"]], prepare=READY), ("lost", UNKNOWN)),
    "a preparation less": (result(tools=HAD, prepare=READY[:1]), ("lost", UNKNOWN)),
    "another preparation": (result(tools=HAD, prepare=[READY[0], done(["c"])]), ("lost", UNKNOWN)),
    "in another order": (result(tools=HAD, prepare=READY[::-1]), ("lost", UNKNOWN)),
    "a command after one that failed": (result(tools=HAD, prepare=[READY[0], done(["b"], 1)]), ("lost", UNKNOWN)),
    "a command after one without an end": (result(tools=HAD, prepare=[READY[0], done(["b"], None)]), ("lost", UNKNOWN)),
    "a time that is none": (result(tools=HAD, prepare=[READY[0], done(["b"], 0, -1.0)]), ("lost", UNKNOWN)),
    "a time without an end": (result(tools=HAD, prepare=[READY[0], done(["b"], 0, float("inf"))]), ("lost", UNKNOWN)),
    "a code that is true": (result(tools=HAD, prepare=[READY[0], done(["b"], False)]), ("lost", UNKNOWN)),
    # It never began. Then it has as much of that as it came to.
    "no such tool": (result("not_started", "tool_unknown"), ("not_started", "tool_unknown")),
    "the first failed": (result(*NEVER, tools=HAD, prepare=[done(["a", "1"], 3)]), NEVER),
    "the second had no end": (result(*NEVER, tools=HAD, prepare=[READY[0], done(["b"], None)]), NEVER),
    "one after a failed one": (result(*NEVER, tools=HAD, prepare=[done(["a", "1"], 3), READY[1]]), ("lost", UNKNOWN)),
    "a failed one that nobody asked for": (result(*NEVER, tools=HAD, prepare=[done(["c"], 3)]), ("lost", UNKNOWN)),
}  # fmt: skip


@pytest.mark.parametrize("name", ANSWERS)
def test_what_was_asked_for_was_there_or_there_is_no_result(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    said, ends = ANSWERS[name]
    talk = Talk(monkeypatch, [CONTENT, said, REMOVED])
    came = talk.go(0, needs=["loom-7", "dye-2"], prepare=[["a", "1"], ["b"]])
    assert ended(came) == ends
    if name == "all there":
        assert came.tools == dict(HAD) and came.prepare == READY
    if name == "the first failed":
        assert came.prepare == [done(["a", "1"], 3)]


@pytest.mark.parametrize("look", [0, 1, 2])
@pytest.mark.parametrize("how", ["another", "refused"])
def test_the_settings_hold_when_something_leaves(
    monkeypatch: pytest.MonkeyPatch, look: int, how: str
) -> None:
    """It may have waited for hours since the first look. After the second one nothing can be taken back."""
    talk = Talk(monkeypatch, [WAITS, CONTENT, result(), REMOVED])
    asked = list[int]()

    def may() -> trip.Machine:
        asked.append(len(talk.sent))
        if len(asked) == look + 1:
            if how == "refused":
                raise HarnessError("machine_not_for_this_checkout")
            return trip.Machine((), "", "", "elsewhere")
        return trip.Machine((), "", "", "")

    done = talk.go(0, may)
    changed = ("not_started", "machine_settings_changed")
    assert ended(done) == (changed if look < 2 else ("finished", ""))
    assert (talk.met, talk.sent.count(b"c")) == ((0, 0), (1, 0), (1, 2))[look]
    assert done.outcome.removed == (look != 1)
    # Before the job goes, and before the first byte of the content.
    assert asked == [0, 1][: look + 1]


EARLY_END = result("cancelled", "before_the_command")
HUNG_UP: dict[str, tuple[list[Said], bool, bool]] = {
    "heard": ([EARLY_END, REMOVED], True, True),
    "heard late": ([WAITS, EARLY_END, REMOVED], True, True),
    "not removed": ([EARLY_END, CLOSED], True, False),
    "it may go on": ([result("cancelled", "before_the_command", ended=False), REMOVED], False, True),
    "no answer": ([CLOSED], False, False),
    "silent": ([trip.Gone("silent")], False, False),
    "it says it has run": ([result(), REMOVED], False, False),
    "it wants the content again": ([CONTENT, EARLY_END, REMOVED], False, False),
    "it says it has prepared something": ([result("cancelled", "before_the_command", prepare=READY[:1]), REMOVED], False, False),
}  # fmt: skip


@pytest.mark.parametrize("name", HUNG_UP)
@pytest.mark.parametrize("why", ["changed", "cancelled", "broken"])
def test_the_end_of_what_got_no_content_is_only_what_was_heard_of_it(
    monkeypatch: pytest.MonkeyPatch, why: str, name: str
) -> None:
    """Something holds the place there. That it is gone is never said without a word of it."""
    said, is_over, removed = HUNG_UP[name]
    talk, looks = Talk(monkeypatch, [CONTENT, *said]), list[int]()
    talk.breaks = why == "broken"

    def may() -> trip.Machine:
        looks.append(1)
        if len(looks) == 2 and why == "cancelled":
            talk.stop.set()
        other = "elsewhere" if len(looks) == 2 and why == "changed" else ""
        return trip.Machine((), "", "", other)

    came = talk.go(0, may, prepare=[["a", "1"]])
    how = {
        "changed": ("not_started", "machine_settings_changed"),
        "cancelled": ("cancelled", "before_the_command"),
        "broken": ("not_started", "connection_closed"),
    }
    assert ended(came) == how[why]
    assert (came.outcome.ended, came.outcome.removed) == (is_over, removed)
    # Hung up at once, and before anybody listened for the end.
    assert talk.closed == 1 and talk.sent.count(b"c") == (why == "cancelled")


def test_only_a_result_says_who_has_room(monkeypatch: pytest.MonkeyPatch) -> None:
    for kind in (b"s", b"p", b"d"):
        Talk(monkeypatch, [(kind, b'{"obstacle": ""}')])
        with pytest.raises(trip.Gone, match="not_understood"):
            trip.look(trip.Machine((), "", "", ""))
    Talk(monkeypatch, [(b"r", b'{"obstacle": ""}')])
    assert trip.look(trip.Machine((), "", "", "")) == {"obstacle": ""}


def test_a_shell_that_talks_first_is_not_misread(world: World) -> None:
    done = world.go("exit 0", "banner")
    assert ended(done) == ("not_started", "connection_not_understood")
    wait_for(world.nothing_left)


# --- what ran is the commit -----------------------------------------------------------------------------------------


def test_nothing_runs_on_other_content(world: World) -> None:
    ran = world.base / "ran"
    (world.repo / ".gitattributes").write_text("file eol=crlf\n")
    world.commit()
    done = world.go(f"touch {ran}")
    assert ended(done) == ("not_started", "content_differs")
    assert done.changed == (("differs", "file"),) and not ran.exists()
    assert world.nothing_left()


def test_what_the_build_changes_is_seen_before_the_command(world: World) -> None:
    world.builds("echo other > file; touch made")
    done = world.go("exit 0")
    assert ended(done) == ("not_started", "content_differs")
    assert set(done.changed) == {("differs", "file"), ("only in the folder", "made")}
    assert world.nothing_left()


def test_what_the_build_leaves_running_changes_nothing_later(
    world: World, capfd: pytest.CaptureFixture[str]
) -> None:
    """It would wait for the comparison to be over. So it is ended before."""
    world.builds("setsid sh -c 'sleep 3; echo other > file' > /dev/null 2>&1 &")
    done = world.go("sleep 4; cat file")
    assert (done.outcome.exit_code, done.changed) == (0, ())
    assert capfd.readouterr().out == "content\n"


def test_a_command_that_changes_the_content_is_reported(world: World) -> None:
    done = world.go("echo more >> file; touch new; exit 0")
    assert done.outcome.exit_code == 0
    assert done.changed == (("differs", "file"), ("only in the folder", "new"))


@pytest.mark.parametrize("spoil", ["rm ../want", "mkdir ../results", "printf '\\377' > ../results"])  # fmt: skip
def test_a_run_that_cannot_be_looked_at_afterwards_has_run_all_the_same(
    world: World, spoil: str
) -> None:
    """The proof after the run fails. That takes the proof away, and not the fact that it ran."""
    done = world.go(f"{spoil}; exit 0", tests=True)
    assert ended(done) == ("incomplete", "not_looked_at")
    assert (done.outcome.exit_code, done.outcome.ended) == (0, True)


def test_a_test_run_is_believed_only_when_it_is_complete(world: World) -> None:
    suite = "import os\ndef test_1(): pass\ndef test_2():\n    if os.path.exists('break'): os._exit(0)\n"
    (world.repo / "test_a.py").write_text(suite)
    world.commit()
    pytest_run = f"{sys.executable} -m pytest -q -p no:cacheprovider"
    done = world.go(pytest_run, tests=True)
    assert done.tests is not None and done.outcome.outcome == "finished"
    assert (done.tests["passed"], done.tests["wrong"], done.changed) == (2, [], ())
    (world.repo / "break").touch()
    world.commit()
    done = world.go(pytest_run, tests=True)
    assert (done.outcome.outcome, done.outcome.exit_code) == ("incomplete", 0)
    # A command that is no pytest run at all proves nothing either.
    assert ended(world.go("exit 0", tests=True))[0] == "incomplete"


def test_a_failed_test_never_passes(world: World) -> None:
    """The command says that all is well. Every test has a result, and one of them has failed."""
    (world.repo / "test_a.py").write_text("def test_1(): assert 0\n")
    world.commit()
    pytest_run = f"{sys.executable} -m pytest -q -p no:cacheprovider"
    done = world.go(f"{pytest_run}; exit 0", tests=True)
    assert ended(done) == ("finished", "tests_failed")
    assert done.outcome.exit_code == 1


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
    assert ended(world.go("exit 0")) == ("not_started", "environment_failed")
    assert world.nothing_left()


# --- tools and preparations -------------------------------------------------------------------------------------------


def tool(world: World, name: str = "loom-7", version: str = "7.1.0") -> Path:
    """An invented program, with another one beside it, and a line for it in the settings there."""
    at = world.base / name / "bin" / name.rpartition("-")[0]
    at.parent.mkdir(parents=True)
    at.write_text(f"#!/bin/sh\necho {version}\n")
    (at.parent / f"{at.name}-helper").write_text("#!/bin/sh\necho helps\n")
    for file in at.parent.iterdir():
        file.chmod(0o755)
    settings = world.room.config.host_toml
    text = settings.read_text()
    text += "" if "[tools]" in text else "[tools]\n"
    settings.write_text(f'{text}{name} = "{at}"\n')
    return at


def test_a_tool_is_first_on_the_path_of_everything_that_runs(
    world: World, capfd: pytest.CaptureFixture[str]
) -> None:
    at = tool(world)
    show = "command -v loom; loom-helper"
    done = world.go(show, needs=["loom-7"], prepare=[["sh", "-c", show]])
    assert (ended(done), done.outcome.exit_code) == (("finished", ""), 0)
    assert done.tools == {"loom-7": "7.1.0"}
    assert capfd.readouterr().out == f"{at}\nhelps\n" * 2
    # Without asking, nobody gets it.
    assert world.go(show).outcome.exit_code == 127 and world.nothing_left()


@pytest.mark.parametrize("count", [0, 2])
def test_without_the_tool_nothing_waits_and_nothing_runs(
    world: World, capfd: pytest.CaptureFixture[str], count: int
) -> None:
    ran = world.base / "ran"
    tool(world, "loom-8", "8.0.0")
    tool(world, "dye-2", "3.0.0")
    with world.full():
        for name, why, says in (
            ("loom-7", "tool_unknown", "[tools] in host.toml has no line loom-7"),
            ("dye-2", "tool_wrong_version", "says that it is version 3.0.0"),
        ):
            done = world.go(f"touch {ran}", needs=["loom-8", name], tests=bool(count), count=count)  # fmt: skip
            assert ended(done) == ("not_started", why)
            assert (done.outcome.removed, done.tools, done.tests) == (True, {}, None)
            assert says in capfd.readouterr().out
    assert not world.heard and not ran.exists()
    wait_for(world.nothing_left)


def test_a_machine_without_the_tool_has_nothing_to_give(world: World) -> None:
    tool(world)
    machine = trip.Machine(("sh", "-c"), sys.executable, world.uv, str(world.there))
    asked = Size(1, GIB // 4, 0)
    assert trip.look(machine, asked, ["loom-7"])["obstacle"] == ""
    assert trip.look(machine, asked, ["loom-7", "loom-8"])["obstacle"] == "tool_unknown"
    # One that has them and could not use them together would be chosen in vain. So would one that is too small for ever.
    dye = tool(world, "dye-2", "2.0.1")
    assert trip.look(machine, asked, ["loom-7", "dye-2"])["obstacle"] == ""
    hides = world.base / "loom-7/bin/dye"
    hides.write_text(dye.read_text())
    hides.chmod(0o755)
    assert trip.look(machine, asked, ["loom-7", "dye-2"])["obstacle"] == "tool_hidden"
    large = Size(99, GIB // 4, 0)
    assert trip.look(machine, large, ["loom-7"])["obstacle"] == "room_too_large"


@pytest.mark.parametrize("shell", ["", "exec bash -s"])
def test_a_look_leaves_nothing_there(
    world: World, monkeypatch: pytest.MonkeyPatch, shell: str
) -> None:
    """Also when it takes a while to clear up. On a machine that is only ever asked, nobody would do it later."""
    there_too(
        monkeypatch,
        "remove=trip._remove; trip._remove=lambda *a: (__import__('time').sleep(1), remove(*a))",
    )
    machine = trip.Machine(("sh", "-c"), sys.executable, world.uv, str(world.there), shell=shell)  # fmt: skip
    for size, says in ((1, ""), (99, "room_too_large")):
        assert trip.look(machine, Size(size, GIB // 4, 0))["obstacle"] == says
        assert [*world.there.iterdir()] == []


def test_a_look_does_not_wait_for_a_clean_up_that_hangs(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The answer is there. One slow machine must not hold up a look at all of them."""
    monkeypatch.setattr(trip, "_LEAVE_S", 0.5)
    there_too(monkeypatch, "trip._remove=lambda *_: __import__('time').sleep(12)")
    machine = trip.Machine(("sh", "-c"), sys.executable, world.uv, str(world.there))
    start = time.monotonic()
    assert trip.look(machine, Size(1, GIB // 4, 0))["obstacle"] == ""
    assert time.monotonic() - start < 8


def test_a_preparation_runs_once_after_the_build_and_before_the_comparison(
    world: World, capfd: pytest.CaptureFixture[str]
) -> None:
    """What it puts there stays for every part. So it is done once, however many parts there are."""
    world.builds("echo built")
    times = world.base / "times"
    put_tests(world, **{name: "def test_1(): assert open('packs/x').read() == 'thread\\n'\n" for name in "ab"})  # fmt: skip
    first = ["sh", "-c", f"echo first; mkdir packs; echo thread > packs/x; echo x >> {times}"]  # fmt: skip
    second = ["cat", "packs/x"]
    done = world.go(PYTEST, tests=True, count=2, prepare=[first, second])
    assert (ended(done), done.outcome.exit_code) == (("finished", ""), 0)
    assert done.tests is not None and done.tests["passed"] == 2
    assert capfd.readouterr().out.startswith("built\nfirst\nthread\n")
    assert times.read_text() == "x\n"
    assert done.changed == (("only in the folder", "packs/"),)
    assert [(row["argv"], row["exit_code"]) for row in done.prepare] == [(first, 0), (second, 0)]  # fmt: skip
    assert all(0 <= row["ran_s"] < 60 for row in done.prepare)
    assert world.nothing_left()


@pytest.mark.parametrize("count", [0, 2])
def test_after_a_preparation_that_failed_nothing_runs(
    world: World, capfd: pytest.CaptureFixture[str], count: int
) -> None:
    ran = world.base / "ran"
    never = ["touch", str(ran)]
    for bad, code, says in (
        (["sh", "-c", "echo broken >&2; exit 3"], 3, "broken\n"),
        (["no-such-program"], None, "no-such-program: No such file or directory\n"),
        (["sh", "-c", "kill -9 $$"], -9, ""),
    ):
        done = world.go(f"touch {ran}", tests=bool(count), count=count, prepare=[["true"], bad, never])  # fmt: skip
        assert ended(done) == ("not_started", "prepare_failed")
        assert [row["exit_code"] for row in done.prepare] == [0, code]
        assert done.prepare[1]["argv"] == bad and done.outcome.ended
        assert capfd.readouterr().out == says and done.tests is None
    assert not ran.exists() and world.nothing_left()


def test_a_preparation_that_changes_the_commit_leaves_no_result(world: World) -> None:
    ran = world.base / "ran"
    done = world.go(f"touch {ran}", prepare=[["sh", "-c", "echo more >> file"]])
    assert ended(done) == ("not_started", "content_differs")
    assert done.changed == (("differs", "file"),) and not ran.exists()


def test_the_time_of_a_preparation_is_taken_off_the_limit(
    world: World, capfd: pytest.CaptureFixture[str]
) -> None:
    """What somebody asked for has one limit, and not one before the command and another for it."""
    start = time.monotonic()
    done = world.go("sleep 60", limit=4, prepare=[["sleep", "2"]])
    assert ended(done) == ("timed_out", "")
    assert 0.5 < done.outcome.ran_s < 2.5 and done.prepare[0]["ran_s"] >= 2
    done = world.go("true", limit=2, prepare=[["sleep", "60"]])
    assert ended(done) == ("not_started", "prepare_failed")
    assert done.prepare[0]["exit_code"] is None and 1.5 < done.prepare[0]["ran_s"] < 9
    assert "the time limit is reached" in capfd.readouterr().out
    assert time.monotonic() - start < 50 and world.nothing_left()


def test_what_a_preparation_leaves_running_is_over_before_the_comparison(
    world: World,
) -> None:
    late = "setsid sh -c 'sleep 3; echo other > file' > /dev/null 2>&1 &"
    done = world.go("sleep 4", prepare=[["sh", "-c", late]])
    assert (done.outcome.exit_code, done.changed) == (0, ())


def test_a_variable_that_names_the_copy_comes_with_a_shell_of_ones_own(
    world: World,
) -> None:
    """The folder there has a new name each time. So a caller cannot write it down, and lets a shell say it."""
    look = "import os\ndef test_1(): assert open(os.environ['PACKS'] + '/x').read() == 'thread\\n'\n"
    put_tests(world, a=look, b=look)
    ready = [["mkdir", "packs"], ["sh", "-c", "echo thread > packs/x"]]
    script = f'PACKS="$PWD/packs" exec {PYTEST}'
    for count in (0, 2):
        done = world.go(script, tests=True, count=count, prepare=ready)
        assert (ended(done), done.outcome.exit_code) == (("finished", ""), 0)
        assert done.tests is not None and done.tests["passed"] == 2


# --- a set of tests in parts ------------------------------------------------------------------------------------------


def test_a_set_in_parts_is_one_trip(
    world: World, capfd: pytest.CaptureFixture[str]
) -> None:
    """The content goes there once. Each part has a home of its own, and what passed is not shown."""
    own = f"""
import pathlib
def test_1():
    with open({str(world.base / "homes")!r}, "a") as stream: stream.write(f"{{pathlib.Path.home()}}\\n")
def test_2(): print("quiet")
"""
    put_tests(
        world, a=own, b=own, c=own.replace('print("quiet")', "assert 'loud' == ''")
    )
    done = world.go(PYTEST, tests=True, count=3)
    seen = done.tests
    assert seen is not None and ended(done) == ("finished", "")
    assert (done.outcome.exit_code, seen["tests"], seen["passed"], seen["of"]) == (1, 6, 5, 3)  # fmt: skip
    assert (seen["wrong"], seen["rest"], done.changed) == ([], [], ())
    assert seen["not_passed"] == ["test_c.py::test_2"]
    assert (done.outcome.ended, done.outcome.removed, done.outcome.looked) == (True, True, True)  # fmt: skip
    assert world.heard.count("content") == 1
    assert len({*(world.base / "homes").read_text().split()}) == 3
    out = capfd.readouterr().out
    assert out.count("--- part") == 1 and "assert 'loud' == ''" in out
    assert "quiet" not in out and world.nothing_left()


@pytest.mark.parametrize("how", ["closed", "cancelled"])
def test_a_set_that_breaks_off_says_what_is_open(world: World, how: str) -> None:
    """One part is through and has said so. The other one is in the middle."""
    slow = world.base / "slow"
    put_tests(
        world,
        a="def test_1(): pass\n",
        b=f"import time\ndef test_1(): open({str(slow)!r}, 'w'); time.sleep(70)\n",
    )
    gone = world.there.glob

    def first_is_through() -> bool:
        return slow.exists() and not [*gone("trip-*/parts/1/home")]

    def act() -> None:
        time.sleep(1)  # What it said is on its way.
        (world.stop.set if how == "cancelled" else world.cut.touch)()

    breaker = when(first_is_through, act)
    done = world.go(PYTEST, how, tests=True, count=2)
    breaker.join()
    assert ended(done)[0] == ("cancelled" if how == "cancelled" else "lost")
    assert done.tests is not None and done.tests["passed"] == 1
    assert done.tests["rest"] == ["test_b.py::test_1"]
    wait_for(world.nothing_left)


def test_a_part_whose_start_was_sent_off_is_never_one_that_was_not_tried(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cancel comes in the second between the start and the first look at it. So nobody has seen its end."""
    sent = world.base / "sent"
    put_tests(world, **{name: "def test_1(): pass\n" for name in "abc"})
    # The third start is that of the second part, after the search and the first one.
    there_too(
        monkeypatch,
        f"""
from harness_core import run_service as r
look, asked = r._listed, []
def listed(services, started, stop):
    asked.append(started)
    if len(asked) < 3: return look(services, started, stop)
    open({str(sent)!r}, "w").close()
    stop.wait(60)
    return "cancelled"
r._listed = listed
""",
    )
    breaker = when(sent.exists, world.stop.set)
    done = world.go(PYTEST, tests=True, count=3)
    breaker.join()
    assert done.outcome.outcome == "cancelled" and not done.outcome.ended
    assert done.tests is not None and len(done.tests["parts"]) == 3
    said = [part["reason"] for part in done.tests["parts"][1:]]
    assert said == ["before_the_command", "not_tried"]
    wait_for(world.nothing_left)


def test_a_part_that_changes_the_content_spoils_the_set(world: World) -> None:
    """The others ran beside it, and nobody knows on what."""
    put_tests(
        world,
        a="def test_1(): open('file', 'w')\n",
        b="def test_1(): pass\n",
    )
    done = world.go(PYTEST, tests=True, count=2)
    assert ended(done) == ("incomplete", "content_changed")
    assert ("differs", "file") in done.changed and world.nothing_left()


def test_a_set_whose_tests_are_not_all_found_does_not_run(world: World) -> None:
    ran = world.base / "ran"
    put_tests(world, a=f"def test_1(): open({str(ran)!r}, 'w')\n", b="def broken(:\n")
    done = world.go(PYTEST, tests=True, count=2)
    assert ended(done) == ("incomplete", "not_all_found") and not ran.exists()
    assert world.nothing_left()


# --- what goes there --------------------------------------------------------------------------------------------------


def test_only_the_named_files_go_and_the_other_end_needs_no_other(
    world: World, tmp_path: Path
) -> None:
    packed = trip._code()  # pyright: ignore[reportPrivateUsage]
    with tarfile.open(fileobj=io.BytesIO(packed)) as tar:
        tar.extractall(tmp_path / "code", filter="data")
        names = {name.removesuffix(".py") for name in tar.getnames()}
    assert names == {f"harness_core/{name}" for name in trip.CODE}
    look = f"import sys; sys.path.insert(0, {str(tmp_path / 'code')!r}); from harness_core import trip; print(*sys.modules)"
    argv = [sys.executable, "-I", "-c", look]
    said = subprocess.run(argv, capture_output=True, text=True, check=True).stdout
    loaded = {name.replace(".", "/") for name in said.split() if "harness_core" in name}
    # These two are started, and not loaded.
    started = {"_room_worker", "_verify_plugins/harness_results"}
    assert loaded - {"harness_core"} | {f"harness_core/{x}" for x in started} == names - {"harness_core/__init__"}  # fmt: skip


@pytest.mark.parametrize("source", ["a checkout", "a release"])
def test_a_changed_file_of_ours_does_not_go(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    """Both ends speak from the same files. What else lies in that folder does not matter, and does not go."""
    ours = tmp_path / "harness_core"
    for name in trip.CODE:
        (ours / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(Path(trip.__file__).parent / f"{name}.py", ours / f"{name}.py")
    if source == "a checkout":
        who = ("-c", "user.name=x", "-c", "user.email=x@example.org")
        for argv in (["init", "-q"], ["add", "-A"], [*who, "commit", "-qm", "x"]):
            subprocess.run(["git", "-C", tmp_path, *argv], check=True)
    else:
        about = tmp_path / "harness_core-9.dist-info"
        about.mkdir()
        (about / "METADATA").write_text("Metadata-Version: 2.1\nName: harness-core\nVersion: 9\n")  # fmt: skip
        rows: list[str] = []
        for name in trip.CODE:
            digest = hashlib.sha256((ours / f"{name}.py").read_bytes()).digest()
            text = base64.urlsafe_b64encode(digest).decode().rstrip("=")
            rows.append(f"harness_core/{name}.py,sha256={text},1")
        (about / "RECORD").write_text("\n".join(rows))
        monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    monkeypatch.setattr(trip, "__file__", str(ours / "trip.py"))
    (ours / "beside.py").write_text("private\n")
    packed = trip._code()  # pyright: ignore[reportPrivateUsage]
    with tarfile.open(fileobj=io.BytesIO(packed)) as tar:
        assert len(tar.getnames()) == len(trip.CODE)
    with (ours / "clock.py").open("a") as stream:
        stream.write("\n")
    with pytest.raises(HarnessError, match="trip_code_changed"):
        trip._code()  # pyright: ignore[reportPrivateUsage]


def test_the_job_is_no_part_of_a_command_line(world: World) -> None:
    machine = trip.Machine(("ssh", "there"), "python3", "uv", "a folder; rm -rf x")
    assert machine.argv()[:2] == ["ssh", "there"] and len(machine.argv()) == 3
    assert machine.argv()[2].endswith("'a folder; rm -rf x'")
    assert json.dumps(world.mark) not in " ".join(machine.argv())


def test_an_end_that_cannot_unpack_our_code_leaves_nothing(tmp_path: Path) -> None:
    machine = trip.Machine((), sys.executable, "uv", str(tmp_path / "ours"))
    head = b"h" + (9).to_bytes(4) + b"nothing!\n"
    done = subprocess.run(["sh", "-c", *machine.argv()], input=head, capture_output=True, check=False)  # fmt: skip
    assert done.returncode and b"ReadError" in done.stderr
    assert [*(tmp_path / "ours").iterdir()] == []


def test_a_temporary_folder_that_nobody_could_find_again_is_removed(
    tmp_path: Path,
) -> None:
    with pytest.raises(FileNotFoundError):
        trip._short(tmp_path / "gone", tmp_path)  # pyright: ignore[reportPrivateUsage]
    assert [*tmp_path.iterdir()] == []


@pytest.mark.parametrize("place", ["_TEMP", "_MEMORY", "_BEFORE"])
def test_a_temporary_folder_that_cannot_be_removed_is_tried_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, place: str
) -> None:
    """Only the trip's own folder says where the other is."""
    own, temp = tmp_path / "trips/trip-abcdefgh", tmp_path / "temp"
    own.mkdir(parents=True)
    temp.mkdir()
    (own / "src/deep").mkdir(parents=True)
    (own / "content").touch()
    monkeypatch.setattr(trip, place, temp)
    short, remove = trip._short(own, temp), fs.SafeDir.remove_tree  # pyright: ignore[reportPrivateUsage]

    def refuse(area: fs.SafeDir, name: str, *args: Any, **more: Any) -> None:
        if name == short.name:
            raise HarnessError("tree_changed")
        remove(area, name, *args, **more)

    with fs.SafeDir.open(own.parent, root=own.parent) as area:
        with monkeypatch.context() as patch:
            patch.setattr(fs.SafeDir, "remove_tree", refuse)
            clear(area, trip._FOLDER, (), trip._remove)  # pyright: ignore[reportPrivateUsage]
        assert short.is_dir() and [path.name for path in own.iterdir()] == ["short"]
        clear(area, trip._FOLDER, (), trip._remove)  # pyright: ignore[reportPrivateUsage]
    assert not short.exists() and not own.exists()


@pytest.mark.parametrize("said", ["", "123", "{", "[]", "[1, 2, 3]", '["../x", 1, 2]', None])  # fmt: skip
def test_a_note_that_nobody_can_read_keeps_no_trip_there(
    tmp_path: Path, said: str | None
) -> None:
    """Neither the one with the note nor any after it."""
    for name in ("trip-abcdefgh", "trip-bcdefghi"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "short").write_text(said or "")
        (tmp_path / name / "short").chmod(0o600 if said is not None else 0)
    with fs.SafeDir.open(tmp_path, root=tmp_path) as area:
        clear(area, trip._FOLDER, (), trip._remove)  # pyright: ignore[reportPrivateUsage]
    assert [*tmp_path.iterdir()] == []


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
