"""What holds a run and what ends it: one transient systemd service of the user per run.

Everything a run starts is inside its service, also a process that opens a session of its own. The service
ends when its supervisor ends, and the supervisor lives only as long as its caller gives signs of life.

There is one moment of no return: the last byte of the job. Before it, that a command has not begun is a fact. After it
only the supervisor knows, and where it says nothing the run is lost. Whether everything has ended, and whether the
folder is gone, are two facts of their own. Each is true only when somebody saw it.

A run counts until nothing of it is alive. Only the kernel is asked for that: the group of the run is gone or empty. An
exited supervisor, a released lock or a manager that lists nothing is no proof. Containers, browsers and services that
something else manages are outside of it.
"""

import errno
import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import select
import shlex
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Final, Literal, Protocol

from harness_core import _directories, fs
from harness_core.errors import HarnessError
from harness_core.processes import finish_group

type Purpose = Literal["release", "hand-in", "check"]
type Ending = Literal[
    "finished",
    "no_room",
    "timed_out",
    "cancelled",
    "out_of_memory",
    "lost",
    "not_started",
    "incomplete",
]

GIB: Final = 1 << 30
BEAT_S: Final = 5.0
SILENCE_S: Final = 30
START_S: Final = 20.0
STOP_S: Final = 10
_UNIT: Final = re.compile(r"harness-run-([0-9a-f]{8})-([0-9a-f]{16})\.service")
_CGROUPS: Final = "/sys/fs/cgroup"
# Where the user's manager puts what `systemd-run --user` starts. A run that is somewhere else is refused.
_SLICE: Final = (
    f"/user.slice/user-{os.getuid()}.slice/user@{os.getuid()}.service/app.slice"
)
_RECORD: Final = (
    "outcome",
    "exit_code",
    "reason",
    "ran_s",
    "looked",
)  # And whether more follows: "over".
_NAME: Final = re.compile(r"[0-9a-f]{16}")
_LIVE: Final = frozenset(
    ("active", "activating", "deactivating", "reloading", "refreshing", "maintenance")
)

_PROPERTIES: Final = (
    "Id",
    "ActiveState",
    "Result",
    "ControlGroup",
    "Description",
    "CPUUsageNSec",
    "ActiveEnterTimestampMonotonic",
)


@dataclass(frozen=True)
class Size:
    cores: int
    memory: int
    disk: int

    def __post_init__(self) -> None:
        if self.cores < 1 or self.memory < 1 or self.disk < 0:
            raise HarnessError("room_size_invalid")

    def shown(self) -> dict[str, float]:
        return {
            "cores": self.cores,
            "memory_gb": round(self.memory / GIB, 2),
            "disk_gb": round(self.disk / GIB, 2),
        }


@dataclass(frozen=True)
class Run:
    unit: str
    size: Size
    purpose: str
    label: str
    state: str
    result: str
    alive: bool
    age: float  # Zero until its supervisor has said that it is ready.
    cpu_ns: int
    group: str = ""

    @property
    def name(self) -> str:
        return self.unit.removesuffix(".service")[-16:]


@dataclass(frozen=True)
class Step:
    name: str
    argv: Sequence[str]
    cwd: Path
    env: Mapping[str, str]

    def row(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "argv": [*self.argv],
            "cwd": str(self.cwd),
            "env": dict(self.env),
        }


@dataclass(frozen=True)
class Work:
    """What one service does: steps that have to succeed first, the command, and a look at what it left."""

    command: Step
    limit: float
    before: tuple[Step, ...] = ()
    before_s: float = 0.0
    after: tuple[Step, ...] = ()
    after_s: float = 0.0

    @property
    def longest(self) -> float:
        return self.before_s + self.limit + self.after_s

    def job(self) -> bytes:
        """In one line, without its end."""
        row = {
            "umask": umask(),
            "before": [step.row() for step in self.before],
            "before_s": self.before_s,
            "command": self.command.row(),
            "limit": self.limit,
            "after": [step.row() for step in self.after],
            "after_s": self.after_s,
        }
        return json.dumps(row).encode()


@dataclass(frozen=True)
class Ask:
    """What somebody wants room for. The free disk is looked at in `folder`."""

    work: Work
    folder: Path
    size: Size
    purpose: Purpose = "check"
    wait: float = 3600.0
    label: str = ""


@dataclass(frozen=True)
class Outcome:
    """How the command ended. Beside it, each true only if somebody saw it: nothing of it is alive (`ended`), its folder
    is gone (`removed`), and what it left was looked at to the end (`looked`)."""

    outcome: Ending
    exit_code: int | None = None
    reason: str = ""
    waited_s: float = 0.0
    ran_s: float = 0.0
    run: str = ""
    ended: bool = False
    removed: bool = False
    looked: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def nothing(ending: Ending, reason: str = "", waited: float = 0.0) -> Outcome:
    """Nothing was ever made, so nothing can be left."""
    return Outcome(ending, reason=reason, waited_s=waited, ended=True, removed=True)


class Stop:
    """A wish to stop, and a turn for what has to happen before it or not at all."""

    def __init__(self) -> None:
        self._event, self._turn = threading.Event(), threading.Lock()
        self._signalled = False

    def by_signal(self) -> None:
        """For a signal handler. It counts at once, and takes no lock: the code it interrupts may hold it."""
        self._signalled = True
        threading.Thread(target=self.set).start()  # Wakes whoever waits.

    def set(self) -> None:
        with self._turn:
            self._event.set()

    def is_set(self) -> bool:
        return self._signalled or self._event.is_set()

    def wait(self, timeout: float) -> bool:
        return self._event.wait(timeout)

    def before(self, act: Callable[[], object]) -> bool:
        """Do this if nobody wants to stop. Nobody can come in between, so it must never block."""
        with self._turn:
            if self.is_set():
                return False
            act()
            return True


class Services(Protocol):
    @property
    def place(self) -> str: ...
    def runs(self) -> list[Run]: ...
    def start(self, unit: str, ask: Ask, folder: Path) -> subprocess.Popen[bytes]: ...
    def stop(self, unit: str) -> None: ...
    def forget(self, units: Sequence[str]) -> None: ...


class UserServices:
    """The one user service manager. No answer from it means that no run can be held, so none is started."""

    def __init__(self, folder: Path, cpus: frozenset[int] = frozenset()) -> None:
        """A service does not inherit where its caller is kept, for example by taskset. So it is told `cpus`."""
        self.cpus = cpus or frozenset(os.sched_getaffinity(0))
        # Each state folder is a room of its own. A test with a throwaway home never meets the real one.
        self.place = hashlib.sha256(os.fsencode(folder)).hexdigest()[:8]
        self.env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "LC_ALL": "C.UTF-8",
            "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR")
            or f"/run/user/{os.getuid()}",
        }

    def _call(self, *argv: str, gone: bool = False) -> str:
        """Ask the manager. With `gone` its refusal is no error: what is left is always asked for afterwards."""
        try:
            done = subprocess.run(
                ["systemctl", "--user", *argv],
                env=self.env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=START_S,
                check=False,
            )
        except FileNotFoundError:
            raise HarnessError(
                "room_no_manager", detail={"reason": "systemd_missing"}
            ) from None
        except subprocess.TimeoutExpired:
            raise HarnessError(
                "room_no_manager", detail={"reason": "no_answer_in_time"}
            ) from None
        if done.returncode and not gone:
            raise HarnessError("room_no_manager", detail={"reason": "not_reachable"})
        return done.stdout

    def runs(self) -> list[Run]:
        """Every run of this room, in one call however many there are.

        Two views are compared: what the manager lists, and the groups in which the kernel sees somebody. A run that is
        only in one of them, has no size or is somewhere else is unknown. While there is one, nothing can be decided.
        """
        # Looked up before the manager is asked. So one that starts meanwhile is listed.
        prefix = f"harness-run-{self.place}-"
        try:
            names = [x for x in os.listdir(_CGROUPS + _SLICE) if x.startswith(prefix)]
        except FileNotFoundError:
            names = []  # Nothing has ever been started in there.
        except OSError:
            why = {"reason": "groups_not_readable"}
            raise HarnessError("room_no_manager", detail=why) from None
        out = self._call(
            "show",
            "--all",  # Also a service that is over while a process of it still lives.
            f"harness-run-{self.place}-*.service",
            *(f"--property={name}" for name in _PROPERTIES),
        )
        now = time.monotonic()
        blocks = (
            dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
            for block in out.split("\n\n")
        )
        runs = [run for block in blocks if block and (run := _run(block, now))]
        for run in runs:
            if run.alive and run.group not in ("", f"{_SLICE}/{run.unit}"):
                raise _unknown(run.group, "listed_elsewhere")
        alive = {run.unit for run in runs if run.alive}
        for name in names:
            if name not in alive and _populated(f"{_SLICE}/{name}"):
                raise _unknown(f"{_SLICE}/{name}", "not_listed_as_alive")
        return runs

    def start(self, unit: str, ask: Ask, folder: Path) -> subprocess.Popen[bytes]:
        """`folder` is the run's own. There it finds nothing and leaves its record."""
        size = ask.size
        note = {
            "v": 1,
            "cores": size.cores,
            "memory": size.memory,
            "disk": size.disk,
            "for": ask.purpose,
            "label": ask.label,
        }
        settings: dict[str, object] = {
            # AllowedCPUs= is accepted and does nothing: a user's manager has no say over that controller.
            "CPUAffinity": ",".join(map(str, sorted(self.cpus))),
            "KillMode": "control-group",
            # The supervisor makes a group for its steps in there, and the manager leaves it alone.
            "Delegate": "yes",
            "OOMPolicy": "kill",
            "MemoryMax": size.memory,
            "MemorySwapMax": 0,
            "CPUQuota": f"{size.cores * 100}%",
            # A service is a group of its own, and niceness counts only inside a group.
            "CPUWeight": "idle",
            "Nice": 19,
            "WatchdogSec": SILENCE_S,
            "WatchdogSignal": "SIGKILL",
            # The supervisor keeps the limit. This is the last stop behind it.
            "RuntimeMaxSec": math.ceil(ask.work.longest) + SILENCE_S + 3 * STOP_S,
            # The caller gives up first, and says why. This one is for a caller that is gone.
            "TimeoutStartSec": math.ceil(START_S) + STOP_S,
            "TimeoutStopSec": STOP_S,
            "TimeoutAbortSec": STOP_S,
        }
        command = [
            "systemd-run",
            "--user",
            "--quiet",
            "--pipe",
            "--wait",
            "--service-type=notify",
            f"--unit={unit}",
            f"--description={json.dumps(note, separators=(',', ':'))}",
            *(f"--property={key}={value}" for key, value in settings.items()),
            "--",
            sys.executable,
            "-I",
            str(Path(__file__).with_name("_room_worker.py")),
            str(folder),
        ]
        try:
            return subprocess.Popen(
                command,
                env=self.env,
                stdin=subprocess.PIPE,
                bufsize=0,
                start_new_session=True,
            )
        except FileNotFoundError:
            raise HarnessError(
                "room_no_manager", detail={"reason": "systemd_missing"}
            ) from None

    def stop(self, unit: str) -> None:
        self._call("stop", unit, gone=True)

    def forget(self, units: Sequence[str]) -> None:
        """Drop the manager's note of failed runs. It keeps one while anything in it is alive."""
        if units:
            self._call("reset-failed", *units, gone=True)


def _count(text: str) -> int:
    return int(text) if text.isdecimal() else 0


def _populated(group: str) -> bool:
    """Whether a control group still holds a process. Only its removal is as good as an empty one."""
    if not group:
        return False
    try:
        events = Path(_CGROUPS + group, "cgroup.events").read_text()
    except FileNotFoundError:
        return False
    except OSError as error:
        return error.errno != errno.ENODEV
    return "populated 0" not in events.splitlines()


def _unknown(group: str, manager: str) -> HarnessError:
    """Somebody is alive in this group, and nobody can say what that takes. The time does not count: it may be needed."""
    path = Path(_CGROUPS + group)
    try:
        since = datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%dT%H:%M")
    except OSError:
        since = "unknown"
    detail = {"run": path.name.removesuffix(".service"), "since": since}
    more = {"manager": manager, "host": os.uname().nodename}
    return HarnessError("room_run_unknown", paths=[path], detail=detail | more)


def way_out(error: HarnessError) -> str:
    """What a person has to know who finds the room blocked, and the one command that ends it."""
    if error.code != "room_run_unknown":
        return ""
    said, group = error.detail, error.raw_paths[0]
    return (
        f"on {said['host']} somebody is alive in {said['run']}.service since {said['since']}. The kernel says so just "
        f"now, and the service manager says {said['manager']}. So nobody knows what it takes, and nothing starts until "
        f"it is over. If nobody needs it, this ends it: echo 1 > {shlex.quote(f'{group}/cgroup.kill')}"
    )


def _run(row: Mapping[str, str], now: float) -> Run | None:
    state = row["ActiveState"]
    alive = state in _LIVE or _populated(row.get("ControlGroup", ""))
    try:
        note = json.loads(row["Description"])
        if note["v"] != 1:
            raise ValueError
        size = Size(note["cores"], note["memory"], note["disk"])
        purpose, label = str(note["for"]), str(note["label"])
    except ValueError, KeyError, TypeError, HarnessError:
        if not alive:
            # It holds nothing. The manager answers like this for a unit it has just dropped.
            return None
        group = row.get("ControlGroup") or f"{_SLICE}/{row['Id']}"
        raise _unknown(group, "listed_without_a_size") from None
    since = _count(row.get("ActiveEnterTimestampMonotonic", "")) / 1e6
    return Run(
        unit=row["Id"],
        size=size,
        purpose=purpose,
        label=label,
        state=state,
        result=row.get("Result", ""),
        alive=alive,
        age=max(0.0, now - since) if since else 0.0,
        cpu_ns=_count(row.get("CPUUsageNSec", "")),
        group=row.get("ControlGroup", ""),
    )


class _Life(threading.Thread):
    """A sign of life every few seconds, from the last byte of the job until told to stop. It alone closes the pipe."""

    def __init__(self, pipe: Any, every: float) -> None:
        super().__init__(daemon=True)
        self.pipe, self.every = pipe, every
        self.go, self.over = threading.Event(), threading.Event()

    def run(self) -> None:
        self.go.wait()
        while not self.over.wait(self.every):
            try:
                os.write(self.pipe.fileno(), b".")
            except BlockingIOError:
                continue  # It is full of signs that nobody has read yet.
            except OSError:
                break  # The service is gone. The caller learns that from its process.
        with suppress(OSError):
            self.pipe.close()


@dataclass
class Started:
    unit: str
    name: str
    info: os.stat_result
    fd: int
    process: subprocess.Popen[bytes]
    life: _Life
    refused: str
    until: float
    group: str = ""

    def let_go(self) -> None:
        """Say no more. The supervisor then ends, and with it all of the run."""
        self.life.over.set()
        self.life.go.set()


def begin(services: Services, runs: Path, ask: Ask, stop: Stop) -> Started:
    """Create the run's folder and service, then hand the job over. Its last byte is the moment of no return.

    The service starts without a job. The last byte is written when the manager lists the service as active, so whoever
    asks next counts it already. Until then every failure, and every wish to stop, leaves a service with nothing to run.
    """
    name = secrets.token_hex(8)
    unit = f"harness-run-{services.place}-{name}.service"
    folder = runs / name
    folder.mkdir(mode=0o700)
    fd = os.open(folder, _directories.DIR | os.O_CLOEXEC)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        info, body = os.fstat(fd), ask.work.job()
        process = services.start(unit, ask, folder)
    except BaseException:
        os.close(fd)
        raise
    assert process.stdin is not None
    pipe = process.stdin.fileno()
    os.set_blocking(pipe, False)
    life = _Life(process.stdin, BEAT_S)
    life.start()
    # The manager's own last stop, and the time it gives a run to end.
    until = time.monotonic() + ask.work.longest + 2 * SILENCE_S + 5 * STOP_S
    started = Started(unit, name, info, fd, process, life, "", until)
    try:
        started.refused = (
            _listed(services, started, stop)
            or _send(pipe, body, stop)
            or ("" if stop.before(lambda: os.write(pipe, b"\n")) else "cancelled")
        )
    except OSError as error:
        # The last byte is not written, so nothing can have begun.
        started.refused = type(error).__name__
    except BaseException:
        started.let_go()
        os.close(fd)
        raise
    if not started.refused:
        life.go.set()
    return started


def _listed(services: Services, started: Started, stop: Stop) -> str:
    """Wait until the manager lists the service as active, and note its group. Otherwise the reason why not."""
    until = time.monotonic() + START_S
    while started.process.poll() is None:
        if stop.is_set():
            return "cancelled"
        if time.monotonic() > until:
            return "no_start_in_time"
        try:
            run = find(services, started.unit)
        except HarnessError as error:
            if error.detail.get("run") == started.unit.removesuffix(".service"):
                return "group_elsewhere"
            run = None  # One look without an answer is no reason to give up.
        if run is not None and run.state == "active":
            started.group = run.group
            return ""
        time.sleep(0.02)
    return "service_refused"


def _send(pipe: int, body: bytes, stop: Stop) -> str:
    """The job without its last byte, in pieces that never block."""
    until, rest = time.monotonic() + START_S, memoryview(body)
    while rest:
        if stop.is_set():
            return "cancelled"
        if time.monotonic() > until:
            return "no_start_in_time"
        if select.select([], [pipe], [], 0.2)[1]:
            rest = rest[os.write(pipe, rest[: select.PIPE_BUF]) :]
    return ""


def follow(
    services: Services, runs: Path, run: Started, stop: Stop, *, waited: float = 0.0
) -> Outcome:
    """Wait for the end, then say what is known. No error leaves this: it is told beside what is known."""
    trouble, mine, ended, removed = "", None, False, False
    try:
        _wait(run, stop)
        mine, ended = _left(services, run)
    except Exception as error:
        trouble = type(error).__name__
    finally:
        run.let_go()
    said = _outcome(_record(run.fd), mine, run, stop.is_set(), trouble)
    if ended or run.refused:
        # A service that comes late finds no folder then, and ends.
        with suppress(HarnessError, OSError):
            with fs.SafeDir.open(runs, root=runs) as area:
                area.remove_tree(run.name, run.info)
            removed = True
    with suppress(OSError):
        os.close(run.fd)
    return replace(said, waited_s=waited, run=run.name, ended=ended, removed=removed)


def _wait(run: Started, stop: Stop) -> None:
    """Until systemd-run is over, which only tells us of the end. If it hangs, the record and the manager still do."""
    if run.refused:
        run.let_go()
        run.process.kill()
    until, over = run.until, False
    while True:
        try:
            run.process.wait(timeout=0.2)
            return
        except subprocess.TimeoutExpired:
            if stop.is_set():
                run.let_go()
            said = _record(run.fd)
            if not over and (stop.is_set() or (said is not None and said["over"])):
                over, until = True, min(until, time.monotonic() + 2 * STOP_S)
            if time.monotonic() > until:
                finish_group(run.process)
                return


def _left(services: Services, run: Started) -> tuple[Run | None, bool]:
    """The manager's last word on a run, and whether nothing of it is alive. The second is the kernel's word alone."""
    mine = None
    try:
        mine = find(services, run.unit)
        if mine is not None and mine.alive:
            # systemd-run went away before the run did.
            services.stop(run.unit)
            mine = find(services, run.unit) or replace(mine, alive=False)
        if mine is not None and not mine.alive:
            services.forget([run.unit])
    except HarnessError:
        pass
    # It has had somebody in it, and the kernel removes no group with somebody in it.
    return mine, bool(run.group) and not _populated(run.group)


def find(services: Services, unit: str) -> Run | None:
    return next((run for run in services.runs() if run.unit == unit), None)


def sweep(services: Services, folder: Path, runs: Sequence[Run]) -> None:
    """Clear what dead callers left. A folder that cannot be told apart is left, and holds no room."""
    # A living caller still wants to read there why its run ended.
    services.forget(
        [
            run.unit
            for run in runs
            if run.state == "failed" and not run.alive and unheld(folder / run.name)
        ]
    )
    with fs.SafeDir.open(folder, root=folder) as area:
        clear(area, _NAME, {run.name for run in runs if run.alive})


def clear(
    area: fs.SafeDir,
    names: re.Pattern[str],
    alive: Collection[str],
    remove: Callable[[fs.SafeDir, str, os.stat_result], None] = fs.SafeDir.remove_tree,
) -> None:
    """Remove the folders of these names that nobody holds."""
    for name in os.listdir(area.fd):
        if not names.fullmatch(name) or name in alive:
            continue
        try:
            info = area.info(name, directory=True)
            if info is not None and unheld(area.path / name):
                remove(area, name, info)
        except HarnessError, OSError:
            continue  # `harness machines` lists it.


def _outcome(
    record: Mapping[str, Any] | None,
    mine: Run | None,
    run: Started,
    stopped: bool,
    trouble: str,
) -> Outcome:
    """What is proven. That a command has not begun is known if the last byte was not written, or if the supervisor says
    so. How one ended is known from the supervisor, and from two words of the manager, which end the supervisor too."""
    if run.refused == "cancelled":
        return Outcome("cancelled")
    if run.refused:
        why = record["reason"] if record is not None else run.refused
        return Outcome("not_started", reason=why)
    if record is not None:
        said = Outcome(**{key: record[key] for key in _RECORD})
        if said.outcome != "cancelled" or stopped:
            return said
        early = said.reason == "before_the_command"
        return Outcome("not_started" if early else "lost", reason="caller_gave_up")
    result = mine.result if mine is not None else ""
    if result == "oom-kill":
        return Outcome("out_of_memory")
    if result == "timeout":
        return Outcome("timed_out", reason="last_stop")
    if stopped:
        return Outcome("cancelled")
    # The manager calls it a success when the supervisor ended by itself. That says nothing of the command.
    why = "no_result" if result in ("", "success") else result
    return Outcome("lost", reason=trouble or why)


def _record(fd: int) -> dict[str, Any] | None:
    """What the supervisor wrote. It takes the space for it at the start, so an empty one is no record."""
    try:
        with open(
            os.open(
                "result.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd
            ),
            encoding="utf-8",
        ) as stream:
            row = json.load(stream)
            return {key: row[key] for key in (*_RECORD, "over")}
    except OSError, ValueError, KeyError, TypeError:
        return None


def unheld(path: Path) -> bool:
    """Whether the process that held this file or folder is gone. A missing one is, and nobody holds a link."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return True
    except OSError as error:
        if error.errno == errno.ELOOP:
            return True
        raise
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    finally:
        os.close(fd)


def elapsed(start: float) -> float:
    return round(time.monotonic() - start, 3)


def umask() -> int:
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith("Umask:"):
            return int(line.split()[1], 8)
    return 0o077


def outside() -> None:
    """Refuse a run inside a run. The outer one holds a place, and everything in it, already.

    The name of the service tells, whatever home a command has been given. Where it cannot be told, nothing starts.
    """
    try:
        text = Path("/proc/self/cgroup").read_text()
    except OSError:
        text = ""
    rows = [line[3:] for line in text.splitlines() if line.startswith("0::")]
    group = rows[0] if rows else ""
    if _UNIT.search(group):
        way = {"instead": "call_the_command_itself"}
        raise HarnessError("room_run_inside_a_run", detail=way)
    if group in ("", "/") or "/.." in group:
        raise HarnessError("room_group_unknown")
