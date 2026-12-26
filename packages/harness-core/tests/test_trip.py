"""One run on another machine. Here that machine is a folder of its own on this one, behind a relay instead of SSH."""

import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import threading
import time
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from zipfile import ZipFile

import pytest

from harness_cli import room as cli
from harness_core import (
    anywhere,
    content,
    machines,
    paths,
    results,
    room,
    trip,
    workplace,
)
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

    def machine(self, how: str) -> trip.Machine:
        relay = (sys.executable, "-I", str(self.base / "relay.py"))
        return trip.Machine(
            (*relay, str(self.cut), how, str(self.count)),
            sys.executable,
            self.uv,
            str(self.there),
            shell=self.shell,
        )

    def go(self, script: str, how: str = "whole", **more: Any) -> trip.Arrival:
        machine = self.machine(how)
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


def ended(done: trip.Arrival) -> tuple[str, str]:
    return done.outcome.outcome, done.outcome.reason


@pytest.mark.parametrize("in_memory", [False])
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
        "UV_PROJECT_ENVIRONMENT", "UV_PYTHON", "UV_PYTHON_DOWNLOADS", "XDG_RUNTIME_DIR", "PNPM_MAX_WORKERS",
    }  # fmt: skip
    assert "PNPM_MAX_WORKERS=1" in out.splitlines()
    assert f"HOME={world.there}/trip-" in out
    assert world.nothing_left()
    # A test that opens a socket below it needs the room that is left of 107 characters.
    short = next(row for row in out.splitlines() if row.startswith("TMPDIR="))[7:]
    assert len(short) < 27 and not Path(short).exists()
    assert short.startswith("/dev/shm/harness-" if in_memory else "/var/tmp/harness-")


def test_only_a_capable_machine_runs_and_returns_even_a_failed_checks_files(
    world: World,
) -> None:
    out = world.base / "got"
    command = 'cd "$HARNESS_OUT" && mkdir sub && cp /dev/null sub/empty && echo hello >log && ln -s / missing && exit 5'
    refused = world.go(command, can=["copies"], back=out)
    assert ended(refused) == ("not_started", "machine_lacks")
    assert not out.exists() and "content" not in world.heard
    paths.resolve().host_toml.write_text(
        ROOM.replace("end =", 'can = ["copies"]\nend =')
    )
    ran = world.go(command, can=["copies"], back=out)
    assert ran.outcome.exit_code == 5 and ran.brought and not ran.back
    assert ran.outcome.cpu_us and ran.outcome.cpu_us > 0
    if Path("/sys/fs/cgroup/user.slice/memory.peak").exists():
        assert ran.outcome.peak_bytes and ran.outcome.peak_bytes > 0
    assert (out / "log").read_text() == "hello\n"
    assert (out / "sub/empty").is_file() and not (out / "missing").is_symlink()
    assert world.nothing_left()


# --- one case for each moment at which a side can go. The moments are in docs/room.md ---------------------------------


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
    keys = ("tests", "beside", "tools", "prepare", "back")
    other = {key: more.pop(key) for key in keys if key in more}
    end, none = outcome | {"reason": reason} | more, list[Any]()
    said = {"outcome": end, "changed": none, "tests": text, "tools": none, "prepare": none, "back": "", "place": None}  # fmt: skip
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


def test_bring_requires_a_new_or_empty_folder_before_dispatch(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(world.repo)
    out, ran = world.base / "out", world.base / "ran"
    out.mkdir()
    taken = out / "file"
    taken.write_text("keep")
    link = world.base / "link"
    link.symlink_to(world.base / "absent")
    paths.resolve().host_toml.write_text(ROOM + "\n[machines]\n")
    flags = ["--on", "auto", "--limit", "10s", "--bring"]
    for target in (out, taken, link, taken / "child"):
        with pytest.raises(SystemExit) as error:
            cli.run([*flags, str(target), "--", "touch", str(ran)])
        assert error.value.code == 2 and "--bring" in capsys.readouterr().err
        assert not ran.exists() and taken.read_text() == "keep"
    taken.unlink()
    with pytest.raises(SystemExit):
        cli.run([*flags, str(out), "--report", str(taken), "--", "touch", str(ran)])
    assert not ran.exists() and not taken.exists()
    command = ["sh", "-c", 'echo result > "$HARNESS_OUT/file"; exit 5']
    assert cli.run([*flags, str(out), "--", *command]) == 5
    assert taken.read_text() == "result\n"


def test_files_require_a_whole_archive_and_an_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "got"
    broken = (b"f", b"not an archive")
    for messages in ([CONTENT, result()], [CONTENT, broken, result()]):
        done = Talk(monkeypatch, messages).go(0, back=out)
        assert done.back and done.outcome.outcome == "incomplete"
        assert not out.exists()
    lost = Talk(monkeypatch, [CONTENT, broken, CLOSED]).go(0, back=out)
    assert ended(lost) == ("lost", "connection_closed")
    assert not lost.brought and not out.exists()


@pytest.mark.parametrize(
    "mode,remote,expected",
    [
        ("auto", "busy", ["away"]),
        ("all", "busy", ["away"]),
        ("auto", "refused", ["away", "here"]),
        ("all", "refused", ["away", "here"]),
        ("auto", "absent", ["here"]),
        ("all", "absent", ["here"]),
        ("auto", "lost", ["away"]),
        ("all", "lost", ["away"]),
        ("auto", "incapable", ["here"]),
        ("auto", "offline", ["here"]),
        ("auto", "ordinary", ["here"]),
        ("all", "ordinary", ["away", "here"]),
    ],
)
def test_light_host_only_takes_a_run_no_other_machine_can_take(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
    remote: str,
    expected: list[str],
) -> None:
    monkeypatch.chdir(world.repo)
    light = remote != "ordinary"
    if light:
        paths.resolve().host_toml.write_text(ROOM + "\n[listener]\nlight = true\n")
    calls: list[str] = []
    targets = {"here": world.machine("local")}
    if remote != "absent":
        targets["away"] = world.machine("remote")

    def listed(*_: object) -> dict[str, trip.Machine]:
        return dict(targets)

    def look(names: dict[str, trip.Machine], *_: object) -> dict[str, anywhere.Seen]:
        reasons = {"incapable": "machine_lacks", "offline": "connection_closed"}
        away = reasons.get(remote, "in_line")
        return {name: anywhere.Seen("" if name == "here" else away) for name in names}

    def run(machine: trip.Machine, *args: object, **kw: Any) -> trip.Arrival:
        name = "here" if machine == targets["here"] else "away"
        calls.append(name)
        if not light and mode == "auto":
            assert kw["take"]()
            return trip.Arrival(Outcome("finished", 0, ended=True, removed=True))
        if name == "away" and remote == "refused":
            return trip.Arrival(
                Outcome(
                    "not_started",
                    reason=trip.NOT_SHARED if mode == "all" else "machine_lacks",
                )
            )
        if name == "away" and remote == "lost":
            if mode == "auto":
                assert kw["take"]()
            return trip.Arrival(Outcome("lost", reason="connection_closed"))
        return trip.Arrival(Outcome("no_room", reason="cores_taken", ended=True))

    monkeypatch.setattr(machines, "unasked", listed)
    monkeypatch.setattr(anywhere, "look", look)
    monkeypatch.setattr(trip, "travel", run)
    options = ["--tests", "--parts", "2"] if mode == "all" else []
    flags = ["--on", mode, "--for", "release", "--limit", "1s", "--wait", "0s"]
    cli.run([*flags, *options, "--", "true"])
    assert (calls if light else sorted(calls)) == expected
    log = capsys.readouterr().err
    assert log.count("no other machine can take") == int(light and "here" in expected)
    if remote == "incapable":
        assert "away: its [room]" in log
    if remote == "offline":
        assert "away: the connection broke" in log
    if remote == "refused" and mode == "auto":
        assert "its [room]" in log


def test_light_host_does_not_repeat_failed_preparation(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(world.repo)
    paths.resolve().host_toml.write_text(ROOM + "\n[listener]\nlight = true\n")
    targets = {"here": world.machine("local"), "away": world.machine("whole")}

    def listed(*_: object) -> dict[str, trip.Machine]:
        return dict(targets)

    def one(_: object, name: str, *args: object, **kw: object) -> trip.Machine:
        return targets[name]

    monkeypatch.setattr(machines, "unasked", listed)
    monkeypatch.setattr(machines, "for_checkout", one)
    report = world.base / "report"
    flags = ["--on", "all", "--tests", "--parts", "2", "--prepare", "false"]
    options = ["--limit", "10s", "--wait", "5s", "--report", str(report)]
    assert cli.run([*flags, *options, "--", "true"]) == 70
    row = results.read_report(report)
    assert row["machines"]["away"]["reason"] == "prepare_failed"
    assert "here" not in row["machines"]


@pytest.mark.parametrize("purpose", ["check", "release"])
def test_auto_when_the_winner_disappears(
    world: World, monkeypatch: pytest.MonkeyPatch, purpose: str
) -> None:
    """Lose the reply after the command and its files. Only a check may run again."""
    monkeypatch.chdir(world.repo)
    targets = {"first": world.machine("half"), "next": world.machine("whole")}

    def all_here(*_: object) -> dict[str, trip.Machine]:
        return dict(targets)

    def one(_: object, name: str, *args: object, **kw: object) -> trip.Machine:
        return targets[name]

    def free(names: dict[str, trip.Machine], *_: object) -> dict[str, anywhere.Seen]:
        return {name: anywhere.Seen("") for name in names}

    monkeypatch.setattr(machines, "unasked", all_here)
    monkeypatch.setattr(machines, "for_checkout", one)
    monkeypatch.setattr(anywhere, "look", free)
    report, out = world.base / "report", world.base / "files"
    log = world.base / "ran"
    code = cli.run(
        [
            "--on",
            "auto",
            "--for",
            purpose,
            "--limit",
            "10s",
            "--report",
            str(report),
            "--bring",
            str(out),
            "--",
            "sh",
            "-c",
            f'echo run >> {log}; cp {log} "$HARNESS_OUT/log"',
        ]
    )
    row = results.read_report(report)
    if purpose == "release":
        assert (code, row["outcome"], row["brought"]) == (70, "lost", False)
        assert log.read_text() == "run\n" and not out.exists()
        assert "workplace" not in row
    else:
        assert (code, row["machine"], row["brought"]) == (0, "next", True)
        assert row["went_away"] == {"first": "connection_closed"}
        assert row["workplace"]["sent_bytes"] == 0
        assert (out / "log").read_text() == "run\nrun\n"
    wait_for(world.nothing_left)


@pytest.mark.parametrize("where", ["sender", "receiver"])
@pytest.mark.parametrize("prepared", [False, True])
def test_auto_without_a_store_uses_one_fresh_copy(
    world: World, monkeypatch: pytest.MonkeyPatch, where: str, prepared: bool
) -> None:
    monkeypatch.chdir(world.repo)
    paths.resolve().host_toml.write_text(ROOM + "\n[machines]\n")

    def unavailable(*_: object) -> int:
        raise HarnessError("workplace_not_brought")

    if where == "sender":
        monkeypatch.setattr(workplace, "bring", unavailable)
    else:
        # It was there at the offer, gone at checkout.
        there_too(monkeypatch, "trip.workplace.has=lambda *args: True")
    report, log = world.base / "report", world.base / "ran"
    args = ["--on", "auto", "--limit", "10s", "--report", str(report)]
    if prepared:
        args += ["--prepare", f"sh -c 'echo prep >> {log}'"]
    code = cli.run([*args, "--", "sh", "-c", f"cat file >> {log}; exit 6"])
    assert code == 6 and log.read_text() == ("prep\n" if prepared else "") + "content\n"
    assert "workplace" not in results.read_report(report)
    wait_for(world.nothing_left)


def test_downloads_keep_the_newest_entries_across_tools_after_the_last_user(
    tmp_path: Path,
) -> None:
    packages = tmp_path / "packages"
    root = tmp_path / "places"
    downloads = root / "downloads"
    old = downloads / "npm/old"
    middle = packages / "wheel"
    new = downloads / "npm/new"
    for n, item in enumerate((old, middle, new), 1):
        item.parent.mkdir(parents=True, exist_ok=True)
        item.write_bytes(b"x" * 65536)
        os.utime(item, (n, n))
    outside = tmp_path / "untouched"
    outside.mkdir()
    (outside / "file").write_bytes(b"x" * 65536)
    (downloads / "pnpm").symlink_to(outside)
    with workplace.downloads(root, packages, Path("uv"), most=160000):
        with workplace.downloads(root, packages, Path("uv"), most=160000):
            pass
        assert old.exists()
    assert not old.exists() and middle.exists() and new.exists()
    with workplace.downloads(root, packages, Path("uv"), most=90000):
        pass
    assert not middle.exists() and new.exists() and (outside / "file").exists()


def test_an_evicted_wheel_can_be_installed_again(tmp_path: Path) -> None:
    packages = tmp_path / "packages"
    uv = Path(shutil.which("uv") or "uv")
    wheels = list[Path]()
    for name in ("first", "other"):
        wheels.append(tmp_path / f"{name}-1-py3-none-any.whl")
        info = f"{name}-1.dist-info/"
        with ZipFile(wheels[-1], "w") as wheel:
            wheel.writestr(info + "WHEEL", "Wheel-Version: 1.0\nTag: py3-none-any\n")
            wheel.writestr(
                info + "METADATA", f"Metadata-Version: 2.1\nName: {name}\nVersion: 1\n"
            )
            wheel.writestr(info + "RECORD", f"{name}.py,,\n")
            wheel.writestr(name + ".py", b"#" * (1 << 20))

    def install(folder: str) -> None:
        subprocess.run(
            [
                uv,
                "pip",
                "install",
                "--offline",
                "--no-deps",
                "--cache-dir",
                packages,
                "--python",
                sys.executable,
                "--target",
                tmp_path / folder,
                *wheels,
            ],
            cwd=tmp_path,
            check=True,
            timeout=15,
        )

    install("a")
    old, new = (next(packages.glob(f"archive-v*/*/{n}.py")) for n in ("first", "other"))
    for path in (*old.parent.rglob("*"), old.parent):
        os.utime(path, (1, 1))
    with workplace.downloads(tmp_path / "places", packages, uv, most=1600000):
        pass
    assert not old.exists() and new.exists()
    install("b")
    assert (tmp_path / "b/first.py").is_file() and new.exists()


def test_an_unstartable_command_keeps_its_place_without_retrying(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(world.repo)
    paths.resolve().host_toml.write_text(ROOM + "\n[machines]\n")
    flags = ["--on", "auto", "--limit", "10s", "--report"]
    for command, why in (
        ("./missing", "FileNotFoundError"),
        ("./file", "PermissionError"),
    ):
        report = world.base / why
        assert cli.run([*flags, str(report), "--", command]) == 70
        row = results.read_report(report)
        assert (row["outcome"], row["reason"]) == ("not_started", why)
        assert "Trying a fresh copy" not in capsys.readouterr().err
    report = world.base / "next"
    assert cli.run([*flags, str(report), "--", "true"]) == 0
    assert results.read_report(report)["workplace"]["warm"]


def test_a_workplace_pack_alone_never_starts_a_command(world: World) -> None:
    reuse = ("demo", content.commit_of(world.repo, "HEAD"))
    ran = world.base / "ran"
    done = world.go(f"touch {ran}", "before-the-end", reuse=reuse)
    assert done.outcome.outcome in ("lost", "not_started")
    wait_for(world.nothing_left)
    assert not ran.exists()
    again = world.go("exit 7", reuse=reuse)
    assert again.place and again.place["sent_bytes"] == 0
    assert again.outcome.exit_code == 7


def test_reusing_a_place_never_reuses_a_writers_changes(world: World) -> None:
    reuse = ("demo", content.commit_of(world.repo, "HEAD"))
    first = world.go("touch leftover; setsid sleep 30 &", reuse=reuse)
    assert first.place and first.place["sent_bytes"] > 0 and not first.place["warm"]
    assert first.outcome.cpu_us and first.outcome.cpu_us > 0
    check = 'test ! -e leftover && test "$(cat file)" = content || exit 2'
    second = world.go(check + "; echo changed >file", reuse=reuse)
    assert second.outcome.exit_code == 0 and second.changed == (("differs", "file"),)
    assert second.place and second.place["warm"] and second.place["sent_bytes"] == 0
    third = world.go(check, reuse=reuse)
    assert third.outcome.exit_code == 0 and third.place and not third.place["warm"]
    timed = world.go("sleep 5", reuse=reuse, limit=0.2)
    assert timed.outcome.outcome == "timed_out" and world.nothing_left()


def test_auto_has_the_same_private_git_checkout_as_a_fresh_trip(world: World) -> None:
    head = world.base / "head"
    assert world.go(f"git rev-parse HEAD > {head}").outcome.exit_code == 0
    reuse = ("demo", content.commit_of(world.repo, "HEAD"))
    for warm in (False, True):
        done = world.go(
            f'test "$(git rev-parse HEAD)" = "$(cat {head})" && '
            'test "$(git ls-files)" = file && git diff --exit-code HEAD && '
            "git tag private && git rm --cached file",
            reuse=reuse,
        )
        assert done.outcome.exit_code == 0 and not done.changed
        assert done.place and done.place["warm"] is warm
    prepare = [["test", "!", "-e", ".git/objects/info/alternates"]]
    done = world.go("git fsck --full && git tag private", reuse=reuse, prepare=prepare)
    assert done.outcome.exit_code == 0 and done.cleaning and not done.outcome.removed
    assert done.place and not done.place["warm"] and not done.place["sent_bytes"]
    wait_for(world.nothing_left)
    assert not world.room.cleaning(())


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


def done(argv: Any, code: Any = 0, ran_s: Any = 1.5) -> dict[str, Any]:
    return {"argv": argv, "exit_code": code, "ran_s": ran_s}


# --- what ran is the commit -----------------------------------------------------------------------------------------


def test_nothing_runs_on_other_content(world: World) -> None:
    ran = world.base / "ran"
    (world.repo / ".gitattributes").write_text("file eol=crlf\n")
    world.commit()
    done = world.go(f"touch {ran}")
    assert ended(done) == ("not_started", "content_differs")
    assert done.changed == (("differs", "file"),) and not ran.exists()
    assert world.nothing_left()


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
    # The plugin is loaded only by pytest.
    started = {"_verify_plugins/harness_results"}
    assert loaded - {"harness_core"} | {f"harness_core/{x}" for x in started} == names - {"harness_core/__init__"}  # fmt: skip
