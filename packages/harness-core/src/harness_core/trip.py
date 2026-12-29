"""One run on another machine, with a proof of what ran there and a receipt for the result.

Both ends of this conversation are in this file. The caller sends the part of its own harness that the other end needs,
then the job, so the other machine needs only Python. There the run gets a place first. Then the content comes, and
unpacking it, building, comparing, the command and the look at what it left are steps of that one service.

The moment of no return is the end of the content. Without it nothing can run there, so until then "not started" is a
fact. After it only an answer from there says how it ended, and "not started" is the word of the other end. The caller
believes what fits to where it stands and to what it can count itself. What the other end says of itself may take a
"passed" away, and never makes one.

Messages have a kind, a length and a body. Both ends give a sign of life every few seconds. Whoever hears nothing for
too long, or finds the line closed, takes the other for gone, and the run ends with the connection.
"""

import base64
import fcntl
import gzip
import hashlib
import io
import json
import math
import os
import re
import select
import shlex
import socket
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import zlib
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from concurrent.futures import InvalidStateError
from contextlib import ExitStack, closing, contextmanager, suppress
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

from harness_core import (
    content,
    disk_said,
    files,
    fs,
    machine_sample,
    parts,
    paths,
    results,
    tools,
    workplace,
)
from harness_core._room_worker import Steps
from harness_core.errors import HarnessError
from harness_core.processes import finish_group
from harness_core.room import Cleanup, Room
from harness_core.room import look as look_here
from harness_core.run_service import (
    LEAST,
    OUTCOME,
    SMALL,
    Ask,
    Outcome,
    Size,
    Step,
    Stop,
    UserServices,
    Work,
    clear,
    exactly,
    never_made,
    nothing,
    outside,
    unheld,
    way_out,
)

BEAT_S: Final = 5.0
SILENCE_S: Final = 30.0
_PREPARE_S: Final = (
    600.0  # For everything before the command, while the place is held already.
)
_LOOK_S: Final = 120.0
_ASKED_S: Final = (
    60.0  # Until a place knows which part it is for. After that somebody else gets it.
)
_REPLY_S: Final = 60.0
IDLE_S: Final = 600.0
_LEAVE_S: Final = 5.0  # For the clean-up after a look, whose answer is there already.
_LARGEST: Final = 1 << 26
_ANSWER: Final = {
    "outcome": OUTCOME,
    "changed": [["", ""]],
    "tests": "",
    "tools": [["", ""]],
    "prepare": [results.PREPARED],
    "back": "",
    "place": (
        None,
        {"warm": True, "files_ms": 0, "packages_ms": 0},
        {"warm": True, "files_ms": 0, "packages_ms": 0, "pnpm": ""},
    ),
}
_CHANGED: Final = "machine_settings_changed"
TAKEN: Final = "taken_elsewhere"  # Another machine had room first, and has the run.
NOT_SHARED: Final = "room_not_for_shared_sets"
OUT: Final = "HARNESS_OUT"  # The folder whose files come back.
_FOLDER: Final = re.compile(r"trip-[a-z0-9_]{8}")
# On a disk. `/tmp` lies in memory on more and more machines. There it would count in the memory of the run, and be
# another file system, though nobody has asked for either.
_TEMP: Final = Path("/var/tmp")
_BEFORE: Final = Path(
    "/tmp"
)  # Where it was until 24 December 2026. What was killed there is still cleared.
# Many small databases are written several times as fast here. What lies in it counts in the memory of the run.
_MEMORY: Final = Path("/dev/shm")
# All of this harness that travels, by name. What else lies in its folder is nobody's business there.
CODE: Final = (
    "__init__",
    "_directories",
    "_room_worker",
    "_verify_plugins/harness_results",
    "clock",
    "content",
    "disk",
    "disk_cleaners",
    "disk_said",
    "errors",
    "files",
    "fs",
    "host",
    "listener_cost",
    "machine_fit",
    "machine_history",
    "machine_sample",
    "parts",
    "paths",
    "processes",
    "results",
    "room",
    "run_service",
    "tools",
    "trip",
    "user_timer",
    "waits",
    "workplace",
)

# All that is said through a shell there. Everything a caller typed goes through the line, as data. The new folder
# is locked before the parent is let go, so nobody who clears up there can take it for a forgotten one.
_START: Final = """
import fcntl,io,os,shutil,sys,tarfile,tempfile
def take(n):
    b=b''
    while len(b)<n: b+=os.read(0,n-len(b)) or sys.exit(1)
    return b
def message():
    while True:
        head=take(5)
        body=take(int.from_bytes(head[1:]))
        if head[:1]!=b'.': return head[:1],body
kind,code=message()
home=os.path.expanduser('~') # Not where the shell starts: through Windows that is a folder on its drive.
top=os.path.join(home,os.path.expanduser(sys.argv[1])); os.makedirs(top,0o700,exist_ok=True)
if kind==b'q':
    import hashlib,re
    digest,size,where=code[:32],int.from_bytes(code[32:36]),code[36:].decode()
    found=False
    if re.fullmatch('trip-[a-z0-9_]{8}',where):
        try:
            fd=os.open(os.path.join(top,where,'bundle'),os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
            with open(fd,'rb') as f: code=f.read(size)
            found=len(code)==size and hashlib.sha256(code).digest()==digest
        except OSError: pass
    os.write(1,(b'+' if found else b'h')+bytes(4))
    if not found: kind,code=message()
up=os.open(top,os.O_RDONLY); fcntl.flock(up,fcntl.LOCK_SH)
own=tempfile.mkdtemp(prefix='trip-',dir=top)
try:
    hold=os.open(own,os.O_RDONLY); fcntl.flock(hold,fcntl.LOCK_EX); os.close(up)
    if kind==b'v':
        with open(os.path.join(own,'bundle'),'xb') as f: f.write(code)
    tarfile.open(fileobj=io.BytesIO(code)).extractall(own+'/code',filter='data')
    sys.path.insert(0,own+'/code')
    from harness_core import trip
except BaseException:
    shutil.rmtree(own,ignore_errors=True)
    raise
sys.exit(trip.serve(own,hold))
"""
# One step of the service there, in a process of its own.
_STEP: Final = """
import sys
own,name,into=sys.argv[1:]
sys.path.insert(0,own+'/code')
from harness_core import trip
sys.exit(trip.step(own,name,into))
"""


@dataclass(frozen=True)
class Machine:
    """`reach` is what stands before a command to run it there, such as ssh and its options.

    With `silence` it is given up after so many seconds without a sign of life, and not after the usual ones. Where SSH
    does not end in a shell of Linux, `shell` starts bash there, and what we want to run is the first that it reads.
    """

    reach: tuple[str, ...]
    python: str
    uv: str
    folder: str
    silence: float = 0
    shell: str = ""
    bundle: bytes = field(default=b"", compare=False, repr=False)
    observer: str = field(default="", compare=False)

    def start(self) -> str:
        return "exec " + shlex.join(
            [self.python, "-I", "-S", "-c", _START, self.folder]
        )

    def argv(self) -> list[str]:
        return [*self.reach, self.shell or self.start()]


@dataclass(frozen=True)
class Arrival:
    """`changed` is what was not as in the commit, before the run if it never started, otherwise after it.

    `tools` has the version of each tool that was asked for, and `prepare` how each preparation ended that has begun.
    """

    outcome: Outcome
    changed: tuple[tuple[str, str], ...] = ()
    tests: Mapping[str, Any] | None = None
    tools: Mapping[str, str] = field(default_factory=dict[str, str])
    prepare: Sequence[Mapping[str, Any]] = ()
    back: str = ""
    """Why the files that the command has left did not come back. Empty if they did, or nobody asked for them."""
    brought: bool = False
    place: Mapping[str, Any] | None = None
    cleaning: bool = False


class Gone(Exception):
    """The other end is no longer there. The text says how that was noticed."""


@contextmanager
def _understood() -> Generator[None]:
    """What is not said in our way is no answer, whatever could still be read of it."""
    try:
        yield
    except ValueError, TypeError, LookupError:
        raise Gone("not_understood") from None


class Line:
    def __init__(self, source: int, sink: int, stop: Stop) -> None:
        self.source, self.sink, self.stop = source, sink, stop
        self.handed = False
        self.silence, self.until = SILENCE_S, math.inf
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
        # Whoever has hung up only waits for how it ended there. So long for all of it, whatever else is still said.
        self.until = time.monotonic() + _REPLY_S

    def send(self, kind: bytes, body: bytes = b"") -> None:
        self.write(kind + len(body).to_bytes(4) + body)

    def write(self, data: bytes) -> None:
        """In pieces that never block, so an end that has stalled is noticed."""
        rest = memoryview(data)
        with self.lock:
            while rest:
                self._writable()
                try:
                    rest = rest[os.write(self.sink, rest[: select.PIPE_BUF]) :]
                except OSError:
                    raise Gone("closed") from None

    def _writable(self) -> None:
        """Wait for an end that has stalled, but not once we want to hang up."""
        if self.sink < 0:
            raise Gone("closed")
        until = time.monotonic() + self.silence
        while not select.select([], [self.sink], [], 0.2)[1]:
            if self.stop.is_set() or self.over.is_set():
                raise Gone("closed")
            if time.monotonic() > until:
                raise Gone("silent")

    def last(self, kind: bytes, stop: Stop) -> bool:
        """Say what cannot be taken back, unless somebody wants to stop. It is so short that it goes at once or not."""
        with self.lock:
            self._writable()
            try:
                return stop.before(lambda: os.write(self.sink, kind + bytes(4)))
            except OSError:
                raise Gone("closed") from None

    def _take(self, size: int, until: float) -> bytes:
        data, heard = bytearray(), time.monotonic()
        while len(data) < size:
            now = time.monotonic()
            left, quiet = min(until, self.until) - now, heard + self.silence - now
            if left <= 0:
                raise Gone("stuck")
            if quiet <= 0:
                raise Gone("silent")
            if not select.select([self.source], [], [], min(left, quiet))[0]:
                continue
            heard = time.monotonic()
            try:
                block = os.read(self.source, min(size - len(data), 1 << 16))
            except OSError:
                raise Gone("closed") from None
            if not block:
                raise Gone("closed")
            data += block
        return bytes(data)

    def pulse(self, until: float) -> None:
        """Nothing but a heartbeat can arrive on an unused line."""
        if self._take(5, until) != b"." + bytes(4):
            raise Gone("closed")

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
    """The modules that the other end needs, as they are committed or released.

    Both ends speak from the same files. So one that somebody has changed is refused, and not sent in another version.
    """
    here = Path(__file__).parent
    files = {f"{name}.py": (here / f"{name}.py").read_bytes() for name in CODE}
    files["machine_sample.toml"] = (here / "machine_sample.toml").read_bytes()
    if not content.committed(here, files) and not _released(here, files):
        raise HarnessError("trip_code_changed", detail={"instead": "commit_it"})
    packed = io.BytesIO()
    with tarfile.open(fileobj=packed, mode="w") as tar:
        for name, data in files.items():
            row = tarfile.TarInfo(f"harness_core/{name}")
            row.size = len(data)
            tar.addfile(row, io.BytesIO(data))
    return gzip.compress(packed.getvalue(), compresslevel=1, mtime=0)


def together[K](machines: Mapping[K, Machine]) -> dict[K, Machine]:
    """Share one verified copy of the caller's code across the probes and the trip of this invocation."""
    if not machines:
        return {}
    code = _code()
    return {name: replace(machine, bundle=code) for name, machine in machines.items()}


def _released(here: Path, files: Mapping[str, bytes]) -> bool:
    """Whether these are the bytes that the installed release brought."""
    import importlib.metadata

    try:
        brought = importlib.metadata.files("harness-core") or []
    except importlib.metadata.PackageNotFoundError:
        return False
    digests = {Path(str(f.locate())): f.hash.value for f in brought if f.hash}
    for name, data in files.items():
        text = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode()
        if digests.get(here / name) != text.rstrip("="):
            return False
    return True


@contextmanager
def _connected(
    machine: Machine, stop: Stop, prints: int, *, observing: bool = False
) -> Generator[Line]:
    """The line to the other end, which has our code by then. `prints` is where its commands print."""
    code = machine.bundle or _code()
    process = subprocess.Popen(
        machine.argv(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=prints,
        start_new_session=True,
    )
    assert process.stdin is not None and process.stdout is not None
    line = Line(process.stdout.fileno(), os.dup(process.stdin.fileno()), stop)
    line.silence = machine.silence or line.silence
    process.stdin.close()
    try:
        if machine.shell:
            # Bash takes no more of a pipe than this one line. All that follows is for what it starts, and if that is not
            # there, bash has to be gone too. It would run the rest as commands.
            line.write(f"{machine.start()}; exit 127\n".encode())
        # A watcher keeps a copy only for its lifetime. Match the caller's exact bytes, even across upgrades.
        # On a miss the same private line takes the complete bundle, before any job is sent.
        if not observing and _FOLDER.fullmatch(machine.observer):
            fingerprint = hashlib.sha256(code).digest() + len(code).to_bytes(4)
            line.send(b"q", fingerprint + machine.observer.encode())
            reply = line.receive(_REPLY_S)
            if reply == (b"h", b""):
                line.send(b"h", code)
            elif reply != (b"+", b""):
                raise Gone("not_understood")
        else:
            line.send(b"v" if observing else b"h", code)
        yield line
    finally:
        line.close()
        process.stdout.close()
        if line.handed:
            # Only the caller has the pipes now. Reap our child when that caller has finished.
            threading.Thread(target=process.wait, daemon=True).start()
        else:
            finish_group(process)


def _address(machine: Machine) -> str:
    """Linux abstract socket. A changed destination or a different build cannot use this spare."""
    fields = (*machine.reach, machine.python, machine.uv, machine.folder, machine.shell)
    key = hashlib.sha256(json.dumps(fields).encode())
    key.update(machine.bundle)
    return f"\0harness-{os.getuid()}-{key.hexdigest()}"


def _ours(sock: socket.socket) -> bool:
    credentials = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
    return struct.unpack("iII", credentials)[1] == os.getuid()


def _offer_once(machine: Machine, stop: Stop, wanted: Callable[[], bool]) -> None:
    """No job, service or checkout until one caller takes all three streams."""
    until = time.monotonic() + IDLE_S
    read, write = socket.socketpair()
    with read, write, _connected(machine, stop, write.fileno()) as line:
        write.close()
        line.send(b"i")
        if line.receive(_REPLY_S) != (b"i", b""):
            raise Gone("not_understood")
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as server:
            server.bind(_address(machine))
            server.listen(1)
            server.setblocking(False)
            heard = time.monotonic()
            while not stop.is_set() and wanted():
                now = time.monotonic()
                if now >= until:
                    break
                if now - heard > 2 * BEAT_S:
                    raise Gone("silent")
                ready = select.select(
                    [server.fileno(), line.source], [], [], min(1.0, until - now)
                )[0]
                if line.source in ready:
                    line.pulse(until)
                    heard = time.monotonic()
                if server.fileno() not in ready:
                    continue
                with server.accept()[0] as caller:
                    if not _ours(caller):
                        continue
                    if stop.is_set() or time.monotonic() >= until or not wanted():
                        break
                    # A job must still have time to arrive before the helper's idle deadline.
                    if until - time.monotonic() < min(_LEAVE_S, IDLE_S / 10):
                        break
                    # Stop the writer before handing off. Even a heartbeat could split a job frame.
                    with line.lock:
                        sink = os.dup(line.sink)
                    try:
                        line.close()
                        socket.send_fds(
                            caller, [b"i"], [line.source, sink, read.fileno()]
                        )
                        line.handed = True
                        return
                    finally:
                        os.close(sink)
        with suppress(Gone):
            line.send(b"k")
            line.receive(_LEAVE_S)


def stand_by(machine: Machine, stop: Stop, wanted: Callable[[], bool]) -> None:
    """An idle line is spent by one run. Start its replacement as soon as the handoff completes."""
    while not stop.is_set() and wanted():
        try:
            _offer_once(machine, stop, wanted)
        except (OSError, Gone, HarnessError) as error:
            if not stop.is_set():
                print(
                    f"harness run: spare connection unavailable ({error})",
                    file=sys.stderr,
                )
                stop.wait(10.0)


def _claim(machine: Machine) -> tuple[int, int, int] | None:
    """Concurrent callers that missed the spare open their own connections straight away."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as client:
        client.settimeout(0.15)
        client.connect(_address(machine))
        if _ours(client):
            tag, fds, flags, _ = socket.recv_fds(client, 1, 3)
            with ExitStack() as received:
                for fd in fds:
                    received.callback(os.close, fd)
                if tag == b"i" and len(fds) == 3 and not flags & socket.MSG_CTRUNC:
                    # The helper acknowledged startup and keeps sending heartbeats. Detect a
                    # closed pipe here without another network round trip before every job.
                    closed = select.poll()
                    closed.register(fds[0], 0)
                    closed.register(fds[1], 0)
                    if closed.poll(0):
                        return None
                    # Python's recv_fds does not forward its flags argument to recvmsg.
                    for fd in fds:
                        os.set_inheritable(fd, False)
                    received.pop_all()
                    return fds[0], fds[1], fds[2]
    return None


def _print_output(output: socket.socket) -> None:
    """Go on reading when whoever reads us has left, as after `| head`. Else the command there would wait for ever."""
    read = True
    with suppress(OSError):
        while block := output.recv(1 << 16):
            try:
                if read:
                    files.write_all(1, block)
            except OSError:
                read = False


@contextmanager
def _forward(output: socket.socket, stop: Stop) -> Generator[None]:
    """Keep reading the command stream until SSH exits, even if the caller's pipe closes."""
    with output:
        forwarding = threading.Thread(target=_print_output, args=(output,), daemon=True)
        forwarding.start()
        try:
            yield
        finally:
            forwarding.join(_LEAVE_S if not stop.is_set() else 0.1)
            if forwarding.is_alive():
                with suppress(OSError):
                    output.shutdown(socket.SHUT_RD)


@contextmanager
def _private(machine: Machine, stop: Stop, check: bool) -> Generator[Line]:
    """Only fall back before sending the job. Afterwards a lost line means a lost run."""
    streams = None
    if (
        check
        and machine.bundle
        and machine.reach != ("sh", "-c")
        and sys.platform == "linux"
    ):
        with suppress(OSError):
            streams = _claim(machine)
    if streams:
        source, sink, stderr = streams
        with _forward(socket.socket(fileno=stderr), stop):
            line = Line(source, sink, stop)
            line.silence = machine.silence or line.silence
            try:
                yield line
                return
            finally:
                line.close()
                os.close(source)
    if stop.is_set():
        raise Gone("cancelled")
    # Giving SSH the caller's stdout directly lets a closed pipe stall the whole channel,
    # including the result. Keep its command output separate from the protocol stream.
    read, write = socket.socketpair()
    with (
        _forward(read, stop),
        write,
        _connected(machine, stop, prints=write.fileno()) as fresh,
    ):
        yield fresh


def look(
    machine: Machine,
    size: Size = LEAST,
    needs: Sequence[str] = (),
    can: Sequence[str] = (),
    *,
    table: bool = False,
) -> dict[str, Any]:
    """Who has room there, who waits and what is idle. Raises `Gone` if it does not answer.

    A machine without one of the tools that are needed has nothing to give, and says which way it lacks it.
    """
    asked = [size.cores, size.memory, size.disk]
    job = {"look": asked, "silence": SILENCE_S, "tools": [*needs], "can": [*can]}
    if table:
        job["table"] = True
    with _connected(machine, Stop(), prints=2) as line:
        line.send(b"j", json.dumps(job).encode())
        kind, said = line.receive(_REPLY_S)
        received = time.time()
        if kind == b"r":
            # Whoever leaves now ends it before it has removed its folder. But nobody waits long for a disk that hangs.
            with suppress(Gone):
                line.receive(_LEAVE_S)
    with _understood():
        view = json.loads(said)
        if kind != b"r" or type(view["obstacle"]) is not str:
            raise ValueError
    return machine_sample.received(view, received) if table else view


@contextmanager
def watching(machine: Machine, stop: Stop) -> Generator[Callable[[], dict[str, Any]]]:
    """One private session of the listener, restricted to repeated questions about room."""
    with _connected(machine, stop, prints=subprocess.DEVNULL, observing=True) as line:
        line.send(b"j", json.dumps({"watch": True, "silence": SILENCE_S}).encode())

        def ask() -> dict[str, Any]:
            line.send(b"?")
            kind, body = line.receive(line.silence)
            with _understood():
                answer = json.loads(body)
                if kind != b"?" or type(answer["obstacle"]) is not str:
                    raise ValueError
                return machine_sample.received(answer, time.time())

        try:
            yield ask
        finally:
            with suppress(Gone):
                line.send(b"k")
                if line.receive(_LEAVE_S)[0] == b"r":
                    line.receive(_LEAVE_S)


def bring(
    repo: Path,
    commit: str,
    machine: Machine | Line,
    project: str,
    stop: Stop | None = None,
) -> int:
    """Bring a tree on the run's own line, or on a private connection for a standalone transfer."""
    outside()
    stop = stop or Stop()
    paths.safe_name(project, what="project")
    if content.commit_of(repo, commit) != commit:
        raise HarnessError("workplace_commit_required")
    if isinstance(machine, Line):
        # The trip already checked the tree before dispatch. Only a miss needs the tree again for packing.
        return _supply(machine, repo, lambda: content.tree_of(repo, commit), stop)
    tree = content.tree_of(repo, commit)
    with _connected(machine, stop, prints=2) as line:
        job = {"store": [project, commit, tree], "silence": SILENCE_S}
        line.send(b"j", json.dumps(job).encode())
        sent = _supply(line, repo, lambda: tree, stop)
        line.send(b"k")
        if line.receive(_REPLY_S)[0] != b"r":
            raise Gone("not_understood")
        with suppress(Gone):
            line.receive(_LEAVE_S)
        return sent


def _supply(line: Line, repo: Path, source: Callable[[], str], stop: Stop) -> int:
    """A pack ends with an empty b. Only a later empty c, after permission is checked again, can start a run."""
    kind, answer = line.receive(_REPLY_S)
    with _understood():
        there = json.loads(answer)
        if kind != b"w" or not exactly(there, {"has": True, "known": [""]}):
            raise ValueError
    if there["has"]:
        return 0
    if not there["known"]:
        print(
            "harness run: no base in the store. Sending the whole tree", file=sys.stderr
        )
    tree = source()
    sent = 0
    for bases in (there["known"], ()):
        if stop.is_set():
            raise Gone("cancelled")
        line.send(b"w")
        with closing(workplace.packed(repo, tree, bases)) as blocks:
            for block in blocks:
                if stop.is_set():
                    raise Gone("cancelled")
                line.send(b"b", block)
                sent += len(block)
        if not line.last(b"b", stop):
            raise Gone("cancelled")
        kind, answer = line.receive(_PREPARE_S)
        if kind != b"w":
            raise Gone("not_understood")
        if not answer:
            return sent
    raise HarnessError(
        "workplace_not_brought", detail={"reason": answer.decode(errors="replace")}
    )


def travel(
    machine: Machine,
    repo: Path,
    tree: str,
    argv: Sequence[str],
    *,
    may: Callable[[], Machine],
    take: Callable[[], bool] = lambda: True,
    size: Size,
    purpose: str,
    limit: float,
    wait: float,
    label: str = "",
    tests: bool = False,
    count: int = 0,
    seconds: Mapping[str, float] = MappingProxyType({}),
    needs: Sequence[str] = (),
    prepare: Sequence[Sequence[str]] = (),
    packages: str = "",
    in_memory: bool = False,
    can: Sequence[str] = (),
    back: Path | None = None,
    reuse: tuple[str, str] | None = None,
    shared: parts.Share | None = None,
    stop: Stop,
    tell: Callable[[str], None] = lambda _reason: None,
    heard: Callable[[parts.Gathered], None] = lambda _so_far: None,
) -> Arrival:
    """Run a command there on exactly this content. What it prints comes out here, all of it on standard output.

    `may` says which machine this may go to by the settings of this moment. It is asked before the connection and once
    more before the content leaves, because hours may lie between. What has left cannot be taken back.

    `take` is asked when the other end has a place, right before the content leaves. If it says no, another machine has the
    run already (`harness_core.anywhere`), and nothing goes there.

    With `tests` the command is a pytest run. It is believed only if every test found has exactly one result, and it
    passes only if none has failed, whatever the command returned. With `count` it runs in so many parts, each with the
    size, the limit and the wait given. Then only what a part printed that did not pass comes out here. `seconds` is how
    long each test took before, for the cut, under what `results.timed` makes of its name.

    `needs` are tools that the other end has to have, by name. The commands in `prepare` run there once, before the
    content is compared with the commit, and their time is taken off the limit of what comes next. With `in_memory` the
    temporary files lie there.

    `can` are words that the `[room]` there has to have. What the command writes into the folder in `$HARNESS_OUT` comes
    `back` into this one, also after a command that failed.

    `reuse` names the project and the full commit for a writer's check. Only the winner gets the tree.

    `heard` gets what is known of the set each time a part has ended.

    With `shared` other machines run parts of the same set. Then this says only how the trip has ended, and what the set
    is worth is for whoever has `shared` them out (`harness_core.spread`).
    """
    outside()
    if reuse and (purpose not in SMALL or count or shared):
        raise HarnessError("workplace_needs_single_check")
    if packages and (packages != "pnpm" or not reuse or prepare):
        raise HarnessError("workplace_needs_single_check")
    job = {
        "argv": list(argv),
        "tree": tree,
        "size": [size.cores, size.memory, size.disk],
        "purpose": purpose,
        "limit": limit,
        "wait": wait,
        "label": label,
        "tests": tests,
        "count": count,
        "seconds": {**seconds} if count else {},
        "tools": [*needs],
        "prepare": [[*one] for one in prepare],
        "packages": packages,
        "in_memory": in_memory,
        "can": [*can],
        "back": back is not None,
        "reuse": reuse,
        "shared": shared is not None,
        "uv": machine.uv,
        "silence": SILENCE_S,
    }
    sent, kept, shown = False, "", parts.Gathered()
    files, sent_bytes = Back(back), 0

    def agreed() -> bool:
        with suppress(HarnessError):
            return may() == machine
        return False

    if not agreed():
        return Arrival(nothing("not_started", _CHANGED))
    try:
        with _private(machine, stop, purpose in SMALL) as line:
            line.send(b"j", json.dumps(job).encode())
            if shared:
                shared.queue.more.append(partial(_hint, line, b"m"))
                shared.queue.all_in.then(partial(_hint, line, b"o"))
            # Its own limits end it long before this.
            most = wait + _PREPARE_S + limit + _LOOK_S + 10 * _REPLY_S
            while (message := line.receive(most))[0] != b"r":
                if message[0] == b"f" and back and sent:
                    files.take(message[1])
                    continue
                with _understood():
                    # Nothing of a set can be there before the content is.
                    if message[0] == b"p" and count and sent:
                        (shared or shown).take(json.loads(message[1]))
                        heard(shared.so_far if shared else shown)
                        if shared and shared.over:
                            line.send(b"o")
                        continue
                    if message[0] == b"n" and shared and shared.planned:
                        slot = json.loads(message[1])
                        line.send(b"n", json.dumps([slot, shared.next()]).encode())
                        if shared.queue.left and not shared.over:
                            # One came back while it was told that there is none.
                            line.send(b"m")
                        continue
                    said = message[1].decode()
                    # Nothing else is said, and the content is asked for once.
                    if message[0] != b"s" or ((sent or kept) and said == "content"):
                        raise ValueError
                if said == "content":
                    kept = _CHANGED if not agreed() else "" if take() else TAKEN
                    if not kept and reuse:
                        project, commit = reuse
                        try:
                            sent_bytes = workplace.bring(
                                repo, commit, line, project, stop
                            )
                        except (Gone, HarnessError, OSError) as error:
                            if not stop.is_set():
                                why = (
                                    error.code
                                    if isinstance(error, HarnessError)
                                    else type(error).__name__
                                )
                                print(
                                    f"harness run: store unavailable ({why})",
                                    file=sys.stderr,
                                )
                            kept = "workplace_unavailable"
                        if not kept:
                            if not agreed():
                                kept = _CHANGED
                            elif not line.last(b"c", stop):
                                kept = "cancelled"
                    elif not kept:
                        kept = _give(line, _packed(repo, tree, stop), stop)
                    if kept:
                        # A service holds the place there by now. So hang up, which ends it, and hear how it ended.
                        line.close()
                        continue
                    sent = True
                tell(said)
            with _understood():
                answer = json.loads(message[1])
                if not exactly(answer, _ANSWER):
                    raise ValueError
                outcome, text = Outcome.read(answer["outcome"]), answer["tests"]
                changed = tuple((side, name) for side, name in answer["changed"])
                if shown.found is not None:
                    # Of this answer only the time counts then.
                    outcome = replace(shown.end(), ran_s=outcome.ran_s)
                elif shared and shared.planned:
                    pass  # What its parts have shown was told.
                elif outcome.outcome not in parts.STOPS and (count or not sent):
                    # Without the content, or before the tests of a set are named, nothing can have run.
                    raise ValueError
                elif outcome.never_began and text:
                    raise ValueError  # What never began has no results.
                had, ready = dict(answer["tools"]), answer["prepare"]
                begun = [row["argv"] for row in ready]
                asked = [[*one] for one in prepare]
                known = {*had} <= {*needs} and begun == asked[: len(begun)]
                # Without all that was asked for no command begins. So one with an exit code has had it.
                whole = [*had] == [*needs] and begun == asked
                if not known or not (whole or outcome.exit_code is None):
                    raise ValueError
                # A tool of another version is none that was asked for. And nothing is prepared without the content.
                if not all(tools.fits(*one) for one in had.items()) or (
                    begun and not sent
                ):
                    raise ValueError
                if not results.ready(ready, outcome):
                    raise ValueError
            removed = cleaning = False
            with suppress(Gone):
                line.send(b"k")
            with suppress(Gone):
                # Also when we have closed our side, to cancel it.
                final = line.receive(_REPLY_S)[0]
                removed = final == b"d"
                cleaning = final == b"y" and bool(reuse and prepare)
            if (
                back
                and not answer["back"]
                and not outcome.never_began
                and outcome.outcome not in ("lost", "cancelled")
            ):
                files.unpack()
    except Gone as gone:
        so_far = shown.judge() if shown.rows else None
        why = kept or f"connection_{gone}"
        done = Outcome("lost" if sent else "not_started", reason=why)
        if stop.is_set():
            done = Outcome("cancelled", reason="" if sent else "before_the_command")
        return Arrival(done, tests=so_far)
    finally:
        files.close()
    wrong = answer["back"] or files.wrong
    place = answer["place"]
    if place is not None:
        place["sent_bytes"] = sent_bytes
    arrival = partial(
        Arrival,
        tools=had,
        prepare=ready,
        back=wrong,
        brought=files.brought,
        place=place,
        cleaning=cleaning,
    )
    outcome = replace(outcome, removed=removed)
    if wrong and outcome.outcome == "finished" and not outcome.exit_code:
        outcome = replace(outcome, outcome="incomplete", reason="files_missing")
    changed += tuple(sorted(shown.changed - {*changed}))
    if outcome.reason == "comparison_failed" and changed:
        outcome = replace(outcome, reason="content_differs")
    if outcome.outcome == "cancelled" and not stop.is_set():
        # We hung up, or it no longer heard us, though we still heard it.
        ending = "not_started" if outcome.never_began or not sent else "lost"
        outcome = replace(outcome, outcome=ending, reason=kept or "connection_one_way")
    if shared or not tests or (outcome.never_began and not shown.rows):
        return arrival(outcome, changed)
    seen = shown.judge() if count else results.judge(results.read(text))
    return arrival(worth(outcome, changed, seen), changed, seen)


def worth(
    outcome: Outcome, changed: Iterable[tuple[str, str]], seen: Mapping[str, Any]
) -> Outcome:
    """What a run of tests proves that came to its end."""
    if outcome.outcome != "finished":
        return outcome
    wrong = ""
    if any(side != "only in the folder" for side, _ in changed):
        wrong = "content_changed"
    elif not outcome.looked:
        wrong = "not_looked_at"
    elif seen["wrong"]:
        wrong = "tests"
    if wrong:
        return replace(outcome, outcome="incomplete", reason=wrong)
    if seen["failed"] and not outcome.exit_code:
        return replace(outcome, exit_code=1, reason="tests_failed")
    return outcome


class Back:
    """The files that a command has left for whoever asked. They lie beside the folder until all have come, so half of them
    are never taken for the whole."""

    def __init__(self, goes: Path | None) -> None:
        self.goes, self.wrong = goes, ""
        self.pack: io.BufferedRandom | None = None
        self.brought = False

    def take(self, block: bytes) -> None:
        if self.goes and not self.wrong:
            try:
                if self.pack is None:
                    self.goes.parent.mkdir(parents=True, exist_ok=True)
                    self.pack = tempfile.TemporaryFile(dir=self.goes.parent)
                self.pack.write(block)
            except OSError as error:
                self.wrong = type(error).__name__

    def unpack(self) -> None:
        if not self.goes or self.wrong:
            return
        if not self.pack:
            self.wrong = "missing_archive"
            return
        try:
            self.pack.seek(0)
            with tempfile.TemporaryDirectory(dir=self.goes.parent) as stage:
                with gzip.GzipFile(fileobj=self.pack, mode="rb") as raw:
                    with tarfile.TarFile(fileobj=raw, stream=True) as tar:
                        tar.extractall(stage, filter="data")
                    # Also check the gzip trailer. The tar may end before it.
                    while raw.read(1 << 16):
                        pass
                os.rename(stage, self.goes)
                self.brought = True
        except (OSError, EOFError, tarfile.TarError, zlib.error) as error:
            self.wrong = type(error).__name__

    def close(self) -> None:
        if self.pack:
            self.pack.close()


class _Blocks(io.RawIOBase):
    """What is written here goes over the line."""

    def __init__(self, line: Line) -> None:
        self.line = line

    def writable(self) -> bool:
        return True

    def write(self, data: Any) -> int:
        self.line.send(b"f", bytes(data))
        return len(data)


def _send_back(line: Line, out: Path) -> str:
    """The files in there, or why they don't go. No link leads out of it, and nothing else is sent than files and folders."""

    def ordinary(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
        return info if info.isfile() or info.isdir() or info.islnk() else None

    try:
        if not out.is_dir(follow_symlinks=False):
            return "output_folder_missing"
        with io.BufferedWriter(_Blocks(line), 1 << 16) as stream:
            with tarfile.open(fileobj=stream, mode="w|gz", compresslevel=1) as tar:
                for one in out.iterdir():
                    tar.add(one, one.name, filter=ordinary)
    except (OSError, tarfile.TarError) as error:
        return type(error).__name__
    return ""


def _hint(line: Line, kind: bytes) -> None:
    """A part is there again, or all have ended. Nobody waits for one that does not take it, or is gone."""

    def send() -> None:
        with suppress(Gone):
            line.send(kind)

    threading.Thread(target=send, daemon=True).start()


def _give(line: Line, blocks: Generator[bytes], stop: Stop) -> str:
    """Send the content to its end, or say what has kept it. The answer may still come, also over a line that broke."""
    try:
        # Git here ends with it, and not only when that answer has come.
        with closing(blocks):
            for block in blocks:
                line.send(b"c", block)
        return "" if line.last(b"c", stop) else "cancelled"
    except Gone as gone:
        return f"connection_{gone}"


def _packed(repo: Path, tree: str, stop: Stop) -> Generator[bytes]:
    """The content in blocks. Whoever stops, or waits too long for Git here, gets no end of it."""
    until = time.monotonic() + _PREPARE_S
    with content.pack(repo, tree) as sender:
        assert sender.stdout is not None
        try:
            while True:
                if stop.is_set():
                    raise Gone("cancelled")
                if time.monotonic() > until:
                    raise Gone("stuck")
                if select.select([sender.stdout], [], [], 0.2)[0]:
                    block = os.read(sender.stdout.fileno(), 1 << 16)
                    if not block:
                        break
                    yield block
        finally:
            sender.kill()


# --- there ----------------------------------------------------------------------------------------------------------


_CLEAN: Final = """
import signal,sys
signal.alarm(int(sys.argv[4]))
sys.path.insert(0,sys.argv[1]+'/code')
from harness_core import trip
trip.finish_cleanup(sys.argv[1],sys.argv[2],int(sys.argv[3]))
"""


def finish_cleanup(folder: str, marker: str, hold: int) -> None:
    """The inherited descriptor holds the original folder lock. Leave the reservation on failure."""
    own = Path(folder)
    with fs.SafeDir.open(own.parent, root=own.parent) as area:
        _remove(area, own.name, os.fstat(hold))
    Path(marker).unlink(missing_ok=True)


def _later(own: Path, hold: int, marker: Path) -> None:
    """Carry the lock across exec without keeping the caller's connection open."""
    args = [str(own), str(marker), str(hold), str(int(_LOOK_S))]
    subprocess.Popen(
        [sys.executable, "-I", "-S", "-c", _CLEAN, *args],
        pass_fds=(hold,),
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def serve(folder: str, hold: int) -> int:
    """Only d confirms removal. A y leaves the disk reservation visible until removal is proved."""
    sink = os.dup(1)
    os.dup2(2, 1)  # What commands print is no message.
    own, kept, cleanup = Path(folder), threading.Event(), Cleanup()
    line = Line(0, sink, Stop())
    with fs.SafeDir.open(own.parent, root=own.parent) as area:
        handed = False
        try:
            answer = _answer(line, own, kept, cleanup)
            line.send(b"r", json.dumps(answer).encode())
            # Until the caller has it or is gone. It may still be sending. Not longer than it would wait for us.
            kept.wait(_REPLY_S)
            if cleanup.marker and answer["prepare"] and answer["outcome"]["ended"]:
                try:
                    _later(own, hold, cleanup.marker)
                except OSError as error:
                    print(
                        f"harness run: waiting for cleanup ({error})", file=sys.stderr
                    )
                else:
                    handed = True
                    line.send(b"y")
        except Gone:
            pass
        finally:
            # What cannot be removed is left for the next trip, and not reported as removed.
            if not handed:
                with suppress(Gone, HarnessError, OSError):
                    _remove(area, own.name, os.fstat(hold))
                    if cleanup.marker:
                        cleanup.marker.unlink(missing_ok=True)
                    line.send(b"d")
    line.close()
    return 0


def _answer(
    line: Line, own: Path, kept: threading.Event, cleanup: Cleanup
) -> dict[str, Any]:
    kind, data = line.receive()
    if kind == b"i":
        line.send(b"i")
        kind, data = line.receive(IDLE_S)
        if kind == b"k":
            kept.set()
            return {}
    if kind != b"j":
        raise Gone("not_understood")
    job = json.loads(data)
    line.silence = job["silence"]
    if job.get("watch"):
        kept.set()
        config = paths.resolve()
        measured: dict[str, Any] = {}
        again = 0.0
        view: dict[str, Any]
        # No job, store or content on this connection. Heartbeats alone cannot keep the watcher alive.
        while (kind := line.receive(SILENCE_S)[0]) == b"?":
            due = time.monotonic() >= again
            if due:
                again = time.monotonic() + machine_sample.PERIOD
                measured = {}
                with suppress(HarnessError, OSError, ValueError):
                    machine_sample.tend(config)
                    measured = machine_sample.cached(config)
            try:
                view = Room(config).view(
                    hint=True, sample=measured if due else None, folder=own
                )
            except HarnessError as error:
                view = {"obstacle": error.code}
                measured.pop("fits", None)
                measured.pop("intervals", None)
            if measured:
                view["host"] = measured
                view["sent_at"] = time.time()
            view["observer"] = own.name
            line.send(b"?", json.dumps(view).encode())
        if kind != b"k":
            raise Gone("not_understood")
        return {}
    if job.get("look"):
        kept.set()
        try:
            # The same as before a run, so that nobody is sent here in vain.
            tools.first(
                [tools.find(paths.resolve(), name) for name in job["tools"]], "/usr/bin"
            )
            view = look_here(
                paths.resolve(),
                Size(*job["look"]),
                job["can"],
                table=job.get("table") is True,
                folder=own,
            )
            if "host" in view:
                view["sent_at"] = time.time()
            return view
        except HarnessError as error:
            # A Mac gives nothing to runs, and its disk can be full all the same.
            full = disk_said.told(paths.resolve(), keep=False)
            return {"unreachable": error.code, "obstacle": error.code, "disk": full}
    if job.get("store"):
        kept.set()  # Whoever brings something waits for no result of a command.
        _offer(line, *job["store"])
        while (kind := line.receive()[0]) == b"w":
            _stored(line, own, *job["store"])
        if kind != b"k":
            raise Gone("not_understood")
        return {}
    trouble, stop = list[str](), Stop()
    turn: parts.Turn | None = None
    if job["shared"]:

        def ask(slot: int) -> None:
            with suppress(Gone):  # Then the end of the line answers it.
                line.send(b"n", json.dumps(slot).encode())

        turn = parts.Turn(ask)

    def listen() -> None:
        """Take the content, then the word that the answer has arrived. Whatever ends this ends the run.

        After an error here it goes on reading. Otherwise the caller would never get to the answer.
        """
        try:
            with (own / "pack").open("xb") as stream:
                while (message := line.receive())[0] != b"k":
                    if turn and message[0] in (b"n", b"m", b"o"):
                        turn.hear(*message)
                        continue
                    if message[0] == b"w" and job["reuse"]:
                        project, commit = job["reuse"]
                        _stored(line, own, project, commit, job["tree"])
                        continue
                    if message[0] != b"c" or trouble:
                        continue
                    try:
                        if message[1]:
                            stream.write(message[1])
                        else:
                            stream.close()
                            os.rename(own / "pack", own / "content")
                            if job["reuse"]:
                                # No more input can arrive for this checkout. Keep listening for cancellation,
                                # but the result and cleanup confirmation can travel together.
                                kept.set()
                    except OSError as error:
                        trouble.append(type(error).__name__)
                        stop.set()
        except Gone:
            pass
        except (OSError, ValueError, TypeError, LookupError, InvalidStateError) as error:  # fmt: skip
            trouble.append(type(error).__name__)  # Also a message that does not fit.
        finally:
            stop.set()
            kept.set()
            if turn:
                turn.end()

    threading.Thread(target=listen, daemon=True).start()
    try:
        with ExitStack() as active:
            done = _run(line, own, job, stop, trouble, turn, active, cleanup)
    except (HarnessError, OSError) as error:
        # Nothing leaves the room as an error once the command can have begun.
        done = never_made(error)
        if isinstance(error, HarnessError) and (said := tools.why(error)):
            print(said, file=sys.stderr, flush=True)
    more: dict[str, Any] = {"changed": [], "tests": "", "tools": [], "prepare": [], "back": "", "place": None}  # fmt: skip
    if job["back"] and not done.never_began and not stop.is_set():
        more["back"] = _send_back(line, own / "out")
    try:
        for name, key in (
            ("comparison", "changed"),
            ("look", "changed"),
            ("tools", "tools"),
            ("prepare", "prepare"),
            ("place", "place"),
        ):
            if (own / name).exists():
                more[key] = json.loads((own / name).read_text())
        if (own / "results").exists():
            more["tests"] = (own / "results").read_text()
    except OSError, ValueError:
        # It has run. What cannot be read afterwards takes the proof away, and not the fact.
        done = replace(done, looked=False)
    return {"outcome": done.to_dict(), **more}


def _offer(line: Line, project: str, commit: str, tree: str) -> None:
    """Send the hints with the request for content. A hit costs no extra round trip."""
    root = workplace.ROOT.expanduser()
    has = workplace.has(root, project, commit, tree)
    known = [] if has else workplace.known(root, project)
    line.send(b"w", json.dumps({"has": has, "known": known}).encode())


def _stored(line: Line, own: Path, project: str, commit: str, tree: str) -> None:
    """Take a pack on the one reader of this line. A damaged base gets one retry with all objects."""
    with tempfile.TemporaryFile(dir=own) as stream:
        while True:
            kind, block = line.receive(_PREPARE_S)
            if kind != b"b":
                raise Gone("not_understood")
            if not block:
                break
            stream.write(block)
        stream.flush()
        try:
            workplace.put(workplace.ROOT.expanduser(), project, commit, tree, stream)
        except HarnessError as error:
            line.send(b"w", error.code.encode())
        except OSError as error:
            line.send(b"w", type(error).__name__.encode())
        else:
            line.send(b"w")


def _run(
    line: Line,
    own: Path,
    job: Mapping[str, Any],
    stop: Stop,
    trouble: Sequence[str],
    turn: parts.Turn | None,
    active: ExitStack,
    cleanup: Cleanup,
) -> Outcome:
    """Get a place, then ask for the content. The rest is done by one service, with its limits and its end.

    `trouble` is what kept the content from arriving. Then the run was stopped here, and nobody has cancelled it.
    """
    uv = Path.home() / Path(job["uv"]).expanduser()
    # Nobody waits for a place on a machine that lacks one of them.
    had = [tools.find(paths.resolve(), name) for name in job["tools"]]
    env = {
        "PATH": tools.first(had, f"{uv.parent}:/usr/local/bin:/usr/bin:/bin"),
        "LANG": "C.UTF-8",
        "HOME": str(own / "home"),
        "TMPDIR": str(_short(own, _MEMORY if job["in_memory"] else _TEMP)),
        "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}",
        "UV_CACHE_DIR": str(own.parent / "packages"),
        "UV_PROJECT_ENVIRONMENT": str(own / "env"),
        "UV_PYTHON": sys.executable,
        "UV_PYTHON_DOWNLOADS": "never",
        "PYTHONDONTWRITEBYTECODE": "1",
        "HARNESS_COLOPHON_BIN": "/nonexistent",
    }
    if job["purpose"] in SMALL:
        # A CPU quota still exposes the host's processors to pnpm. Both setup and
        # the command can install packages. Give each the run's actual allocation.
        env["PNPM_MAX_WORKERS"] = str(job["size"][0])
    if job["back"]:
        (own / "out").mkdir(mode=0o700)
        env[OUT] = str(own / "out")
    rows = [(name, tool.version) for name, tool in zip(job["tools"], had, strict=True)]
    (own / "tools").write_text(json.dumps(rows))
    (own / "home").mkdir(mode=0o700)
    kept = {key: job[key] for key in ("tree", "prepare", "limit")}
    if job["reuse"]:
        kept.update(
            reuse=job["reuse"],
            root=str(workplace.ROOT.expanduser()),
            argv=job["argv"],
            packages=job["packages"],
        )
    room = Room(paths.resolve(), needs=job["can"])
    cleanup.defer = bool(job["reuse"] and job["prepare"])
    (own / "job").write_text(
        json.dumps({**kept, "uv": str(uv), "room": str(room.folder)})
    )
    observed = {
        "HARNESS_RESULTS": str(own / "results"),
        "PYTEST_ADDOPTS": "-p harness_results",
        "PYTHONPATH": str(Path(__file__).parent / "_verify_plugins"),
    }

    def ours(name: str, into: Path = own, counts: bool = False) -> Step:
        call = [sys.executable, "-I", "-S", "-c", _STEP, str(own), name, str(into)]
        return Step(name, call, own, env, counts)

    def place(
        work: Work, label: str, begun: Callable[[], None], stop: Stop = stop
    ) -> Outcome:
        size, purpose, wait = Size(*job["size"]), job["purpose"], job["wait"]
        try:
            gate = Room(paths.resolve(), needs=job["can"]) if job["count"] else room
            done = gate.run(
                Ask(work, own, size, purpose, wait, label),
                stop=stop,
                tell=lambda reason: line.send(b"s", reason.encode()),
                begun=begun,
                cleanup=cleanup,
            )
        except HarnessError as error:
            if said := way_out(error):
                print(said, file=sys.stderr, flush=True)
            raise
        if trouble and done.never_began:
            return replace(done, outcome="not_started", reason=trouble[0])
        return done

    def ask() -> None:
        # Waiting for room must not keep other runs' downloads alive.
        active.enter_context(
            workplace.downloads(
                workplace.ROOT.expanduser(), own.parent / "packages", uv
            )
        )
        line.send(b"s", b"content")
        if job["reuse"]:
            project, commit = job["reuse"]
            _offer(line, project, commit, job["tree"])

    if turn and not room.limits.shared_sets:
        raise HarnessError(NOT_SHARED)
    argv, limit, label = job["argv"], job["limit"], job["label"]
    source = own / "src"
    prepare = (ours("prepare", counts=True),) if job["prepare"] else ()
    ready = (ours("content"), ours("environment"), *prepare, ours("comparison"))
    if not job["count"]:
        more = observed if job["tests"] else {}
        if job["reuse"] and not prepare:
            # The place and its direct child stay in one service step. A descriptor cannot cross systemd-run.
            step = replace(ours("workplace"), env=env | more)
            # The same process waits for permission and then takes the place. Keep both preparation budgets.
            work = Work(step, limit + 2 * _PREPARE_S + _LOOK_S)
            return _checked(own, place(work, label, ask))
        command = Step("command", argv, source, env | more)
        work = Work(command, limit, ready, _PREPARE_S, (ours("look"),), _LOOK_S)
        done = place(work, label, ask)
        if job["reuse"] and done.reason == "content_failed":
            # Only this step precedes all setup. Never retry a preparation or a command.
            return replace(done, reason="workplace_unavailable")
        return done

    def part(
        name: str,
        argv: list[str],
        *,
        env: dict[str, str],
        label: str,
        begun: Callable[[], None],
        names: Path | None = None,
        mine: Stop | None = None,
    ) -> Outcome:
        """The first one makes everything ready and finds the tests. After each other one somebody looks what it left."""
        command = Step("command", argv, source, always | env)
        title = f"{job['label'][:60]} {label}".strip()
        if name == parts.FIND:
            return place(Work(command, limit, ready, _PREPARE_S), title, ask)
        after = (ours("look", own / "parts" / name),)
        first = (ours("names", names),) if names else ()
        work = Work(command, limit, first, _ASKED_S, after, _LOOK_S)
        if mine:
            stop.then(mine.set)
        return place(work, title, begun, mine or stop)

    def say(row: Mapping[str, Any]) -> None:
        try:
            line.send(b"p", json.dumps(row).encode())
        except Gone:
            stop.set()

    always = env | observed
    temp = Path(env["TMPDIR"])
    return parts.run(
        *(argv, job["count"]),
        own=own,
        temp=temp,
        place=part,
        say=say,
        seconds=job["seconds"],
        turn=turn,
    )


def _clear(area: fs.SafeDir, room: Path) -> None:
    """Exclude held folders before asking the manager. A receiver can die during the query."""
    keep = set[str]()
    candidates = False
    for name in os.listdir(area.fd):
        if not _FOLDER.fullmatch(name):
            continue
        try:
            if unheld(area.path / name):
                candidates = True
                continue
        except OSError as error:
            print(
                f"harness run: left behind {area.path / name} ({error})",
                file=sys.stderr,
            )
        keep.add(name)
    if not candidates:
        return
    try:
        for run in UserServices(room).runs():
            if run.alive:
                link = room / "runs" / run.name / "trip"
                with suppress(FileNotFoundError):
                    keep.add(link.readlink().name)
                # An older prepared trip has only its cleanup marker.
                with suppress(FileNotFoundError):
                    keep.add(
                        (room / f"cleaning-{run.name}-{run.size.disk}").readlink().name
                    )
    except (HarnessError, OSError) as error:
        print(f"harness run: cannot confirm live folders ({error})", file=sys.stderr)
        return
    clear(area, _FOLDER, keep, _remove)


def _wait_for_content(own: Path, room: Path) -> None:
    """Wait for the final marker. A store hit by itself never authorizes starting a command."""
    until = time.monotonic() + _PREPARE_S
    with fs.SafeDir.open(own.parent, root=own.parent) as area:
        fcntl.flock(area.fd, fcntl.LOCK_EX)
        _clear(area, room)
    while not (own / "content").exists():
        if time.monotonic() > until:
            raise TimeoutError
        time.sleep(0.02)


def step(folder: str, name: str, into: str) -> int:
    """What the service does before and after the command. Each has the limits of the run, and its end."""
    own = Path(folder)
    job, source, want = json.loads((own / "job").read_text()), own / "src", own / "want"
    if name == "content":
        _wait_for_content(own, Path(job["room"]))
        since = time.monotonic()
        if job.get("reuse"):
            project, commit = job["reuse"]
            workplace.fresh(Path(job["root"]), project, commit, job["tree"], source)
        else:
            with (own / "content").open("rb") as stream:
                content.unpack(stream, source, job["tree"])
        (own / "content").unlink()
        files = content.listing(source, job["tree"])
        if job.get("reuse"):
            ms = round((time.monotonic() - since) * 1000)
            (own / "place").write_text(
                json.dumps({"warm": False, "files_ms": ms, "packages_ms": 0})
            )
        rows = {name.hex(): [mode.decode(), id.decode()] for name, (mode, id) in files.items()}  # fmt: skip
        want.write_text(json.dumps(rows))
        return 0
    if name == "workplace":
        return _check(own, job)
    if name == "environment":
        if (source / "uv.lock").exists():
            uv = job["uv"]
            os.chdir(source)
            os.execv(uv, [uv, "sync", "--locked", "--quiet"])
        return 0
    if name == "prepare":
        return _prepare(job, source, Path(into, name))
    if name == "names":
        # Which tests a place is for is asked once it has room. Without any there is nothing to do.
        while not Path(into).exists():
            time.sleep(0.05)
        return int(not json.loads(Path(into).read_text()))
    rows = json.loads(want.read_text())
    files = {bytes.fromhex(name): (mode.encode(), id.encode()) for name, (mode, id) in rows.items()}  # fmt: skip
    changed = content.differences(source, files)
    Path(into, name).write_text(json.dumps(changed))
    # New files are named and allowed. A build may make some.
    wrong = any(side != "only in the folder" for side, _ in changed)
    return int(wrong and name == "comparison")


def _checked(own: Path, done: Outcome) -> Outcome:
    """A missing result is never evidence that the command did not start."""
    if done.outcome != "finished":
        return done
    try:
        result = Outcome.read(json.loads((own / "checked").read_text()))
    except OSError, ValueError:
        return replace(
            done, outcome="lost", reason="workplace_result_missing", exit_code=None
        )
    return replace(
        result,
        run=done.run,
        ended=done.ended,
        waited_s=done.waited_s,
        peak_bytes=done.peak_bytes,
    )


def _check(own: Path, job: Mapping[str, Any]) -> int:
    """Use the chosen tree once. Only a failure before starting the command permits a fresh attempt."""
    project, commit = job["reuse"]
    started = False

    def record(done: Outcome) -> int:
        (own / "checked").write_text(json.dumps(done.to_dict()))
        return 0

    try:
        try:
            _wait_for_content(own, Path(job["room"]))
        except TimeoutError:
            return record(Outcome("not_started", reason="content_timed_out"))
        with workplace.take(
            project, commit, job["packages"] or "check", root=Path(job["root"])
        ) as p:
            if p.tree != job["tree"]:
                raise HarnessError("workplace_wrong_tree")
            changed = content.differences(p.path, p.files)
            if any(side != "only in the folder" for side, _ in changed):
                raise HarnessError("workplace_content_differs")
            (own / "place").write_text(
                json.dumps(
                    {
                        "warm": p.warm,
                        "files_ms": p.files_ms,
                        "packages_ms": p.packages_ms,
                    }
                )
            )
            env = {**os.environ, **p.env, "TMPDIR": os.environ["TMPDIR"]}
            if p.guarded:
                hook = own / "pnpm"
                hook.write_text(
                    "#!/bin/sh\nexec "
                    + shlex.join(
                        [
                            sys.executable,
                            "-I",
                            "-S",
                            "-c",
                            "import sys; sys.path.insert(0,sys.argv[1]); from harness_core import workplace; workplace.pnpm()",
                            str(own / "code"),
                        ]
                    )
                    + ' "$@"\n'
                )
                hook.chmod(0o700)
                env["HARNESS_PNPM"] = str(hook)
            # Keep setup out of the command's CPU time. Detached children must also be gone
            # before comparing the files or handing the place to the next run.
            steps = Steps()
            enter = steps.fresh()
            since = time.monotonic()
            try:
                child = subprocess.Popen(
                    job["argv"],
                    cwd=p.path,
                    env=env,
                    pass_fds=(p.hold,),
                    start_new_session=True,
                    preexec_fn=enter,
                )
            except (OSError, subprocess.SubprocessError) as error:
                if isinstance(error, OSError) and error.filename == p.path:
                    raise  # The child could not enter the workspace itself.
                return record(Outcome("not_started", reason=type(error).__name__))
            started = True
            with child:
                try:
                    code = child.wait(timeout=job["limit"])
                except subprocess.TimeoutExpired:
                    code = None
                finally:
                    finish_group(child)
            ran = time.monotonic() - since
            settled = steps.settled()
            cpu = steps.usage().get("cpu_us")
            if code is None:
                p.spoiled("timed_out")
                return record(Outcome("timed_out", ran_s=ran, cpu_us=cpu))
            if not settled:
                p.spoiled("children_remain")
                return record(
                    Outcome(
                        "incomplete", reason="children_remain", ran_s=ran, cpu_us=cpu
                    )
                )
            if code < 0:
                p.spoiled("signal")
            done = Outcome("finished", code, ran_s=ran, cpu_us=cpu)
            record(done)
            if job["packages"]:
                status, ms = workplace.package_result(p)
                (own / "place").write_text(
                    json.dumps(
                        {
                            "warm": p.warm,
                            "files_ms": p.files_ms,
                            "packages_ms": ms,
                            "pnpm": status,
                        }
                    )
                )
            changed = content.differences(p.path, p.files)
            if any(side != "only in the folder" for side, _ in changed):
                p.spoiled("content_changed")
            (own / "look").write_text(json.dumps(changed))
            return record(replace(done, looked=True))
    except (HarnessError, OSError, subprocess.SubprocessError) as error:
        why = error.code if isinstance(error, HarnessError) else type(error).__name__
        print(f"harness run: workplace failed ({why})", file=sys.stderr)
        if started:
            return 1
        return record(Outcome("not_started", reason="workplace_unavailable"))


def _prepare(job: Mapping[str, Any], source: Path, kept: Path) -> int:
    """What the caller wants done once before the command. The first that does not succeed is the last."""
    rows, until = list[dict[str, Any]](), time.monotonic() + job["limit"]
    for argv in job["prepare"]:
        since, code = time.monotonic(), None
        rows.append({"argv": argv, "exit_code": None, "ran_s": 0.0})
        # Also if somebody ends it: then it is known that this one had begun.
        kept.write_text(json.dumps(rows))
        try:
            code = subprocess.call(argv, cwd=source, timeout=max(0.0, until - since))
        except subprocess.TimeoutExpired:
            print("the time limit is reached", file=sys.stderr)
        except OSError as error:
            print(f"{argv[0]}: {error.strerror}", file=sys.stderr)
        rows[-1] |= {"exit_code": code, "ran_s": round(time.monotonic() - since, 3)}
        kept.write_text(json.dumps(rows))
        if code != 0:
            return 1
    return 0


def _short(own: Path, where: Path) -> Path:
    """The folder for temporary files. The path of a socket has room for 107 characters, and ours may take half of them.

    It is the only thing a trip makes outside of its own folder. So which one it is stands in there.
    """
    made = Path(tempfile.mkdtemp(prefix="harness-", dir=where))
    info = made.stat()
    try:
        (own / "short").write_text(json.dumps([made.name, info.st_dev, info.st_ino]))
    except OSError:
        made.rmdir()  # Nobody could find it later.
        raise
    return made


def forget(place: Path) -> None:
    """Clear a folder of trips that nobody uses any more, as the next trip there would have done, and its packages too.

    Another version of the harness may still have a run there. That one stays, and so do the packages then.
    """
    with suppress(HarnessError, OSError), fs.SafeDir.open(place, root=place) as area:
        fcntl.flock(area.fd, fcntl.LOCK_EX)
        _clear(area, paths.resolve().state / "room" / "1")
        packages = area.info("packages", directory=True)
        if packages is not None and os.listdir(area.fd) == ["packages"]:
            area.remove_tree("packages", packages, stage=True, shut=True)


def _made(own: Path) -> tuple[str, list[int]]:
    """The temporary folder that a trip has made: its name, and which one it was. Nothing if that cannot be read."""
    with suppress(OSError, ValueError, TypeError):
        name, *which = json.loads((own / "short").read_text())
        if type(name) is str:
            return name, which
    return "", []


def _remove(area: fs.SafeDir, name: str, info: os.stat_result) -> None:
    """Remove the folder of a trip, and before it the temporary one, if that is still the one that the trip made.

    Nobody else uses them any more, so what a test has left without the right to change it goes as well. If the
    temporary one cannot be removed, the note of the trip stays, for the next one to try again: only it says where that is.
    """
    short, made = _made(area.path / name)
    for where in (_TEMP, _MEMORY, _BEFORE):
        if not short or not where.is_dir():
            continue
        with fs.SafeDir.open(where, root=where) as temp:
            found = None
            with suppress(HarnessError):  # It is a link by now, or something else.
                found = temp.info(short, directory=True)
            if found is not None and [found.st_dev, found.st_ino] == made:
                try:
                    temp.remove_tree(short, found, stage=True, shut=True)
                except HarnessError, OSError:
                    _empty(area.path / name)
                    raise
    area.remove_tree(name, info, stage=True, shut=True)


def _empty(own: Path) -> None:
    """Remove all of a trip but its note. The checkout and its environment are large, and nobody needs them any more."""
    with suppress(HarnessError, OSError), fs.SafeDir.open(own, root=own) as area:
        for name in os.listdir(area.fd):
            with suppress(HarnessError, OSError):
                info = os.stat(name, dir_fd=area.fd, follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    area.remove_tree(name, info, stage=True, shut=True)
                elif name != "short":
                    os.unlink(name, dir_fd=area.fd)
