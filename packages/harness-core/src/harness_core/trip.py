"""One run on another machine: one connection, a proof of what ran there, and nothing left behind.

Both ends of this conversation are in this file. The caller sends its own harness first, then the job and the
content, so the other machine needs only Python. Messages have a kind, a length and a body. Both ends give a sign
of life every few seconds. Whoever hears nothing for too long, or finds the line closed, takes the other for gone:
the run ends with the connection, and the answer is `lost`.
"""

import fcntl
import io
import json
import math
import os
import re
import select
import shlex
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from collections.abc import Callable, Collection, Generator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Final

from harness_core import content, fs, paths, results
from harness_core.errors import HarnessError
from harness_core.processes import finish_group
from harness_core.room import Room
from harness_core.run_service import GIB, Outcome, Size, clear

BEAT_S: Final = 5.0
SILENCE_S: Final = 30.0
_PREPARE_S: Final = 600.0
_REPLY_S: Final = 60.0
_LARGEST: Final = 1 << 26
_FOLDER: Final = re.compile(r"trip-[a-z0-9_]{8}")
_TEMP: Final = Path("/tmp")

# All that is said through a shell there. Everything a caller typed goes through the line, as data. The new folder
# is locked before the parent is let go, so nobody who clears up there can take it for a forgotten one.
_START: Final = """
import fcntl,io,os,sys,tarfile,tempfile
def take(n):
    b=b''
    while len(b)<n: b+=os.read(0,n-len(b)) or sys.exit(1)
    return b
code=take(int.from_bytes(take(5)[1:]))
top=os.path.expanduser(sys.argv[1]); os.makedirs(top,0o700,exist_ok=True)
up=os.open(top,os.O_RDONLY); fcntl.flock(up,fcntl.LOCK_SH)
own=tempfile.mkdtemp(prefix='trip-',dir=top)
hold=os.open(own,os.O_RDONLY); fcntl.flock(hold,fcntl.LOCK_EX); os.close(up)
tarfile.open(fileobj=io.BytesIO(code)).extractall(own+'/code',filter='data')
sys.path.insert(0,own+'/code')
from harness_core import trip
sys.exit(trip.serve(own,hold))
"""


@dataclass(frozen=True)
class Machine:
    """`reach` is what stands before a command to run it there, such as ssh and its options."""

    reach: tuple[str, ...]
    python: str
    uv: str
    folder: str

    def argv(self) -> list[str]:
        there = [self.python, "-I", "-c", _START, self.folder]
        return [*self.reach, "exec " + shlex.join(there)]


@dataclass(frozen=True)
class Arrival:
    """`changed` is what was not as in the commit, before the run if it never started, otherwise after it."""

    outcome: Outcome
    changed: tuple[tuple[str, str], ...] = ()
    removed: bool = False
    tests: Mapping[str, Any] | None = None


class Gone(Exception):
    """The other end is no longer there. The text says how that was noticed."""


class Line:
    def __init__(self, source: int, sink: int, stop: threading.Event) -> None:
        self.source, self.sink, self.stop = source, sink, stop
        self.silence = SILENCE_S
        self.lock, self.over = threading.Lock(), threading.Event()
        self.thread = threading.Thread(target=self._live, daemon=True)
        self.thread.start()

    def _live(self) -> None:
        """Give signs of life. When the caller wants to stop, close our side: the other end then ends the run."""
        last = time.monotonic()
        while not self.over.wait(0.2):
            if self.stop.is_set():
                break
            if time.monotonic() - last >= min(BEAT_S, self.silence / 4):
                last = time.monotonic()
                with suppress(Gone):
                    self.send(b".")
        with self.lock:
            os.close(self.sink)
            self.sink = -1

    def send(self, kind: bytes, body: bytes = b"") -> None:
        """In pieces that never block, so an end that has stalled is noticed."""
        rest = memoryview(kind + len(body).to_bytes(4) + body)
        with self.lock:
            while rest:
                if self.sink < 0:
                    raise Gone("closed")
                if not select.select([], [self.sink], [], self.silence)[1]:
                    raise Gone("silent")
                try:
                    rest = rest[os.write(self.sink, rest[: select.PIPE_BUF]) :]
                except OSError:
                    raise Gone("closed") from None

    def _take(self, size: int, until: float) -> bytes:
        data = bytearray()
        while len(data) < size:
            if not select.select([self.source], [], [], self.silence)[0]:
                raise Gone("silent")
            if time.monotonic() > until:
                raise Gone("stuck")
            block = os.read(self.source, min(size - len(data), 1 << 16))
            if not block:
                raise Gone("closed")
            data += block
        return bytes(data)

    def receive(self, within: float = math.inf) -> tuple[bytes, bytes]:
        """The next message that is more than a sign of life. Half a message is none.

        Signs of life do not extend `within`: two ends that wait for each other are both alive.
        """
        until = time.monotonic() + within
        while True:
            head = self._take(5, until)
            if (size := int.from_bytes(head[1:])) > _LARGEST:
                raise Gone("not_understood")
            body = self._take(size, until)
            if head[:1] != b".":
                return head[:1], body

    def close(self) -> None:
        self.over.set()
        self.thread.join()


# --- here -----------------------------------------------------------------------------------------------------------


def _code() -> bytes:
    """This harness itself. The gate there is never taken from the commit under test."""
    packed = io.BytesIO()
    with tarfile.open(fileobj=packed, mode="w:gz", compresslevel=1) as tar:
        tar.add(
            Path(__file__).parent,
            "harness_core",
            filter=lambda item: None if "__pycache__" in item.name else item,
        )
    return packed.getvalue()


@contextmanager
def _connected(machine: Machine, stop: threading.Event, prints: int) -> Generator[Line]:
    """The line to the other end, which has our code by then. `prints` is where its commands print."""
    code = _code()
    process = subprocess.Popen(
        machine.argv(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=prints,
        start_new_session=True,
    )
    assert process.stdin is not None and process.stdout is not None
    line = Line(process.stdout.fileno(), os.dup(process.stdin.fileno()), stop)
    process.stdin.close()
    try:
        line.send(b"h", code)
        yield line
    finally:
        line.close()
        finish_group(process)
        process.stdout.close()


def look(machine: Machine) -> dict[str, Any]:
    """Who has room there, who waits and what is idle. Raises `Gone` if it does not answer."""
    with _connected(machine, threading.Event(), prints=2) as line:
        line.send(b"j", json.dumps({"look": True, "silence": SILENCE_S}).encode())
        return json.loads(line.receive(_REPLY_S)[1])


def travel(
    machine: Machine,
    repo: Path,
    tree: str,
    argv: Sequence[str],
    *,
    size: Size,
    purpose: str,
    limit: float,
    wait: float,
    label: str = "",
    tests: bool = False,
    expected: Collection[str] | None = None,
    cancelled: threading.Event,
    tell: Callable[[str], None] = lambda _reason: None,
) -> Arrival:
    """Run a command there on exactly this content. What it prints comes out here, all of it on standard output.

    With `tests` the command is a pytest run, and it is believed only if every test found has exactly one result.
    """
    job = {
        "argv": list(argv),
        "tree": tree,
        "size": [size.cores, size.memory, size.disk],
        "purpose": purpose,
        "limit": limit,
        "wait": wait,
        "label": label,
        "tests": tests,
        "uv": machine.uv,
        "silence": SILENCE_S,
    }
    may_have_run = removed = False
    try:
        with _connected(machine, cancelled, prints=1) as line:
            line.send(b"j", json.dumps(job).encode())
            # Its own limits end it long before this.
            most = wait + _PREPARE_S + limit + 10 * _REPLY_S
            while (message := line.receive(most))[0] != b"r":
                said = message[1].decode()
                if said == "content":
                    with content.pack(repo, tree) as sender:
                        assert sender.stdout is not None
                        while block := sender.stdout.read(1 << 16):
                            line.send(b"c", block)
                    line.send(b"c")
                if said == "ready":
                    # It starts only on our word. So from here on, and not before, the command can have begun.
                    may_have_run = True
                    line.send(b"g")
                tell(said)
            answer = json.loads(message[1])
            with suppress(Gone):
                line.send(b"k")
            with suppress(Gone):
                removed = line.receive(_REPLY_S)[0] == b"d"
    except Gone as gone:
        if cancelled.is_set():
            return Arrival(Outcome("cancelled"))
        ending = "lost" if may_have_run else "not_started"
        return Arrival(Outcome(ending, reason=f"connection_{gone}"))
    outcome = Outcome(**answer["outcome"])
    changed = tuple((side, name) for side, name in answer["changed"])
    if outcome.outcome == "cancelled" and not cancelled.is_set():
        # It no longer heard us, though we still heard it.
        outcome = Outcome("lost", reason="connection_one_way")
    if not tests:
        return Arrival(outcome, changed, removed)
    seen = results.judge(answer["tests"], expected)
    if outcome.outcome == "finished":
        if any(side != "only in the folder" for side, _ in changed):
            outcome = replace(outcome, outcome="incomplete", reason="content_changed")
        elif seen["wrong"]:
            outcome = replace(outcome, outcome="incomplete", reason="tests")
    return Arrival(outcome, changed, removed, seen)


# --- there ----------------------------------------------------------------------------------------------------------


def serve(folder: str, hold: int) -> int:
    """The other end. Whatever happens, its folder is gone before it says so."""
    sink = os.dup(1)
    os.dup2(2, 1)  # What commands print is no message.
    own, stop, kept = Path(folder), threading.Event(), threading.Event()
    line = Line(0, sink, threading.Event())
    with fs.SafeDir.open(own.parent, root=own.parent) as area:
        try:
            line.send(b"r", json.dumps(_work(line, area, own, stop, kept)).encode())
            while not (stop.is_set() or kept.wait(0.2)):
                pass
        except Gone:
            pass
        finally:
            # What cannot be removed is left for the next trip, and not reported as removed.
            with suppress(Gone, HarnessError, OSError):
                _remove(area, own.name, os.fstat(hold))
                line.send(b"d")
    line.close()
    return 0


def _work(
    line: Line,
    area: fs.SafeDir,
    own: Path,
    stop: threading.Event,
    kept: threading.Event,
) -> dict[str, Any]:
    job = json.loads(line.receive()[1])
    line.silence = job["silence"]
    if job.get("look"):
        stop.set()
        try:
            return Room(paths.resolve()).view()
        except HarnessError as error:
            return {"unreachable": error.code}
    arrived, go = threading.Event(), threading.Event()

    def listen() -> None:
        """The caller sends the content when asked, then its word to start, then that it has the result.

        Its silence ends the run.
        """
        try:
            with (own / "pack").open("xb") as stream:
                while (message := line.receive())[0] in (b"c", b"g"):
                    if message[0] == b"g":
                        go.set()
                    elif message[1]:
                        stream.write(message[1])
                    else:
                        stream.close()
                        arrived.set()
            kept.set()
        except Gone:
            stop.set()

    threading.Thread(target=listen, daemon=True).start()
    try:
        return _run(line, area, own, job, arrived, go, stop)
    except (HarnessError, OSError) as error:
        reason = error.code if isinstance(error, HarnessError) else type(error).__name__
        return _answer(Outcome("not_started", reason=reason))


def _trim(store: Path, uv: Path, most: int = 3 * GIB) -> None:
    """Downloaded packages stay for the next trip, up to 3 GB. Then all of them go."""
    if store.exists():
        used = subprocess.run(["du", "-sk", store], capture_output=True, check=False)
        if used.returncode == 0 and int(used.stdout.split()[0]) * 1024 > most:
            clean = [uv, "cache", "clean", "--quiet", "--cache-dir", store]
            with suppress(subprocess.TimeoutExpired):
                subprocess.run(clean, check=False, timeout=60)


def _short(own: Path) -> Path:
    """The folder for temporary files. The path of a socket has room for 107 characters, and ours may take half of them.

    It is the only thing a trip makes outside of its own folder. So which one it is stands in there.
    """
    made = Path(tempfile.mkdtemp(prefix="harness-", dir=_TEMP))
    info = made.stat()
    (own / "short").write_text(json.dumps([made.name, info.st_dev, info.st_ino]))
    return made


def _remove(area: fs.SafeDir, name: str, info: os.stat_result) -> None:
    """Remove the folder of a trip, and before it the temporary one, if that is still the one that the trip made.

    Nobody else uses them any more, so what a test has left without the right to change it goes as well.
    """
    with suppress(FileNotFoundError, ValueError):
        short, *made = json.loads((area.path / name / "short").read_text())
        with fs.SafeDir.open(_TEMP, root=_TEMP) as temp:
            found = temp.info(short, directory=True)
            if found is not None and [found.st_dev, found.st_ino] == made:
                temp.remove_tree(short, found, stage=True)
    area.remove_tree(name, info, stage=True)


def _answer(
    outcome: Outcome, changed: Sequence[tuple[str, str]] = (), tests: str = ""
) -> dict[str, Any]:
    return {"outcome": outcome.to_dict(), "changed": changed, "tests": tests}


def _run(
    line: Line,
    area: fs.SafeDir,
    own: Path,
    job: Mapping[str, Any],
    arrived: threading.Event,
    go: threading.Event,
    stop: threading.Event,
) -> dict[str, Any]:
    def tell(reason: str) -> None:
        line.send(b"s", reason.encode())

    # Another project may hold this machine. Until it lets go, not even the content comes here.
    room, asked, left = Room(paths.resolve()), time.monotonic(), float(job["wait"])
    if held := room.await_pause(left, stop, tell):
        return _answer(held)
    left -= time.monotonic() - asked
    fcntl.flock(area.fd, fcntl.LOCK_EX)
    clear(area, _FOLDER, (), _remove)
    fcntl.flock(area.fd, fcntl.LOCK_UN)
    tell("content")
    while not arrived.wait(0.2):
        if stop.is_set():
            return _answer(Outcome("cancelled"))
    source = own / "src"
    with (own / "pack").open("rb") as stream:
        content.unpack(stream, source, job["tree"])
    (own / "pack").unlink()
    want = content.listing(source, job["tree"])
    if wrong := content.differences(source, want):
        return _answer(Outcome("not_started", reason="content_differs"), wrong)

    uv = Path.home() / Path(job["uv"]).expanduser()
    env = {
        "PATH": f"{uv.parent}:/usr/local/bin:/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "HOME": str(own / "home"),
        "TMPDIR": str(_short(own)),
        "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}",
        "UV_CACHE_DIR": str(own.parent / "packages"),
        "UV_PROJECT_ENVIRONMENT": str(own / "env"),
        "UV_PYTHON": sys.executable,
        "UV_PYTHON_DOWNLOADS": "never",
        "PYTHONDONTWRITEBYTECODE": "1",
        "HARNESS_COLOPHON_BIN": "/nonexistent",
    }
    (own / "home").mkdir(mode=0o700)

    def place(argv: list[str], size: Size, limit: float) -> Outcome:
        nonlocal left
        done = room.run(
            argv,
            size=size,
            purpose=job["purpose"],
            limit=limit,
            wait=max(0.0, left),
            label=job["label"],
            cwd=source,
            env=env,
            cancelled=stop,
            tell=tell,
        )
        left -= done.waited_s
        return done

    if (source / "uv.lock").exists():
        ready = place(
            [str(uv), "sync", "--locked", "--quiet"], Size(1, 2 * GIB, GIB), _PREPARE_S
        )
        if ready.outcome in ("no_room", "cancelled"):
            return _answer(ready)
        if ready.exit_code != 0:
            why = "failed" if ready.outcome == "finished" else ready.outcome
            return _answer(Outcome("not_started", reason=f"environment_{why}"))
    seen = own / "results"
    if job["tests"]:
        env |= {
            "HARNESS_RESULTS": str(seen),
            "PYTEST_ADDOPTS": "-p harness_results",
            "PYTHONPATH": str(Path(__file__).parent / "_verify_plugins"),
        }
    tell("ready")
    while not go.wait(0.2):
        if stop.is_set():
            return _answer(Outcome("cancelled"))
    done = place(job["argv"], Size(*job["size"]), job["limit"])
    try:
        text = seen.read_text() if seen.exists() else ""
        changed = content.differences(source, want)
        _trim(own.parent / "packages", uv)
    except HarnessError, OSError, ValueError:
        # It has run. What cannot be looked at afterwards takes the proof away, and not the fact.
        if done.outcome == "finished":
            done = replace(done, outcome="incomplete", reason="not_readable_after")
        return _answer(done)
    return _answer(done, changed, text)
