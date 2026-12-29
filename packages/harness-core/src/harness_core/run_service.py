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
from typing import Any, Final, Literal, Protocol, cast

from harness_core import _directories, fs
from harness_core.errors import HarnessError
from harness_core.processes import finish_group

type Purpose = Literal["release", "hand-in", "check", "look"]
SMALL: Final = ("check", "look")
"""Small ones that come again and again. Folders are kept ready for them, and a newer ends an older."""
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
ENDINGS: Final[Mapping[str, tuple[bool | None, bool | None]]] = {
    "finished": (True, None),
    "incomplete": (None, None),
    "timed_out": (False, False),
    "cancelled": (False, False),
    "out_of_memory": (False, False),
    "lost": (False, False),
    "not_started": (False, False),
    "no_room": (False, False),
}
"""Whether it has an exit code, and whether somebody may have looked at what was left. None: either."""

GIB: Final = 1 << 30
BEAT_S: Final = 5.0
SILENCE_S: Final = 30
START_S: Final = 20.0
STOP_S: Final = 10
_UNIT: Final = re.compile(r"harness-run-([0-9a-f]{8})-([0-9a-f]{16})\.service")
_CGROUPS: Final = "/sys/fs/cgroup"
_SLICE: Final = (
    f"/user.slice/user-{os.getuid()}.slice/user@{os.getuid()}.service/app.slice"
)
"""Where the user's manager puts what `systemd-run --user` starts. A run elsewhere is refused."""
_RECORD: Final = (
    "outcome",
    "exit_code",
    "reason",
    "ran_s",
    "looked",
)
"""It also has "over", which says whether more follows."""
_NAME: Final = re.compile(r"[0-9a-f]{16}")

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
        whole = all(type(n) is int for n in (self.cores, self.memory, self.disk))
        if not whole or self.cores < 1 or self.memory < 1 or self.disk < 0:
            raise HarnessError("room_size_invalid")

    def shown(self) -> dict[str, float]:
        return {
            "cores": self.cores,
            "memory_gb": round(self.memory / GIB, 2),
            "disk_gb": round(self.disk / GIB, 2),
        }


LEAST: Final = Size(1, 1, 0)


@dataclass(frozen=True)
class Run:
    unit: str
    size: Size
    purpose: str
    label: str
    state: str
    result: str
    alive: bool
    age: float
    """Zero until its supervisor has said that it is ready."""
    cpu_ns: int
    unknown: str = ""
    """Why nobody can say what it takes. Its size means nothing then, and it counts as all there is."""
    resident: int = 0
    """Memory that it holds and all others lack. Without that of files, which the kernel can drop."""

    @property
    def name(self) -> str:
        return self.unit.removesuffix(".service")[-16:]


@dataclass(frozen=True)
class Step:
    name: str
    argv: Sequence[str]
    cwd: Path
    env: Mapping[str, str]
    counts: bool = False
    """Whether the time of a step before the command is taken off the limit of the command."""

    def row(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "argv": [*self.argv],
            "cwd": str(self.cwd),
            "env": dict(self.env),
            "counts": self.counts,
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
    anyway: bool = False
    """Start also where the processors or the disk are busy or somebody holds the pause. Memory and disk space have to be free all the same."""


def exactly(value: Any, like: Any) -> bool:
    """Whether what another process has said has the types and the fields of this example, and no others.

    A list of one item stands for any number of such items. One of more has exactly these. A tuple is a choice.
    """
    if isinstance(like, tuple):
        return any(exactly(value, one) for one in cast(tuple[object, ...], like))
    if type(value) is not type(like):
        return False
    if isinstance(like, dict):
        form = cast(dict[str, object], like)
        return value.keys() == form.keys() and all(exactly(value[k], form[k]) for k in form)  # fmt: skip
    if isinstance(like, list):
        items = cast(list[object], like)
        items = items * len(value) if len(items) == 1 else items
        return len(value) == len(items) and all(map(exactly, value, items))
    return True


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
    cpu_us: int | None = None
    peak_bytes: int | None = None

    def __post_init__(self) -> None:
        """What `ENDINGS` does not allow is a ValueError, whoever says it. A signal is a negative exit code."""
        if self.outcome not in ENDINGS or not -64 <= (self.exit_code or 0) <= 255:
            raise ValueError
        code, looked = ENDINGS[self.outcome]
        if code not in (None, self.exit_code is not None) or looked not in (None, self.looked):  # fmt: skip
            raise ValueError

    @property
    def never_began(self) -> bool:
        """Whether it says that the command has not begun. On a trip that is the word of the other end."""
        early = self.outcome == "cancelled" and self.reason == "before_the_command"
        return early or self.outcome in ("not_started", "no_room")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def read(cls, row: Any) -> Outcome:
        """One that another process has written. Whatever is not exactly an outcome is a ValueError."""
        if not exactly(row, OUTCOME):
            raise ValueError
        said = cls(**row)
        if not (0 <= said.waited_s < math.inf and 0 <= said.ran_s < math.inf):
            raise ValueError
        if (said.cpu_us or 0) < 0 or (said.peak_bytes or 0) < 0:
            raise ValueError
        return said


USAGE: Final = ("cpu_us", "peak_bytes")
OUTCOME: Final = Outcome("lost").to_dict() | {
    key: (0, None) for key in ("exit_code", *USAGE)
}


def nothing(ending: Ending, reason: str = "", waited: float = 0.0) -> Outcome:
    """Nothing was ever made, so nothing can be left."""
    return Outcome(ending, reason=reason, waited_s=waited, ended=True, removed=True)


def never_made(error: HarnessError | OSError) -> Outcome:
    """A start that ended in an error. That happens only as long as no service was made: after that, `begin` says why."""
    why = error.code if isinstance(error, HarnessError) else type(error).__name__
    return nothing("not_started", why)


class Stop:
    """A wish to stop, and a turn for what has to happen before it or not at all."""

    def __init__(self) -> None:
        self._event, self._turn = threading.Event(), threading.Lock()
        self._signalled = False
        self._then: list[Callable[[], object]] = []

    def by_signal(self) -> None:
        """For a signal handler. It counts at once, and takes no lock: the code it interrupts may hold it."""
        self._signalled = True
        threading.Thread(target=self.set).start()

    def set(self) -> None:
        with self._turn:
            self._event.set()
            while self._then:
                self._then.pop()()

    def then(self, act: Callable[[], object]) -> None:
        """Do this when somebody wants to stop, before `set` is over, or at once if it is already. It must never block."""
        with self._turn:
            if self._event.is_set():
                act()
            else:
                self._then.append(act)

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
        """A service does not inherit where its caller is kept, for example by taskset. So it is told `cpus`. Each state folder
        is a room of its own, so a test with a throwaway home never meets the real one."""
        self.cpus = cpus or frozenset(os.sched_getaffinity(0))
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

    def _groups(self) -> list[str]:
        """Empty if nothing has ever been started in there."""
        prefix = f"harness-run-{self.place}-"
        try:
            return [x for x in os.listdir(_CGROUPS + _SLICE) if x.startswith(prefix)]
        except FileNotFoundError:
            return []
        except OSError:
            why = {"reason": "groups_not_readable"}
            raise HarnessError("room_no_manager", detail=why) from None

    def activity(self, now: float) -> list[tuple[str, float | None]]:
        """Populated groups in this room and seconds since systemd wrote their unit, without calling the manager.

        Only for display. Admission still needs the manager's list, including starts with no group yet.
        A service can end between the two reads. Its ID is never used as a label.
        """
        folder = Path(self.env["XDG_RUNTIME_DIR"]) / "systemd/transient"
        found: list[tuple[str, float | None]] = []
        for unit in self._groups():
            if not _UNIT.fullmatch(unit):
                continue
            inside = somebody(unit)
            if inside is None:
                raise HarnessError(
                    "room_no_manager", detail={"reason": "groups_not_readable"}
                )
            if not inside:
                continue
            label, age = "", None
            try:
                # harness: allow-loop-io one small file per occupied service, bounded by this room's places
                with (folder / unit).open("rb") as stream:
                    made = os.fstat(stream.fileno()).st_mtime
                    age = now - made if 0 < made <= now else None
                    line = next(
                        row for row in stream if row.startswith(b"Description=")
                    )
                note = json.loads(line.removeprefix(b"Description="))
                if note["v"] == 1:
                    label = note["label"] or note["for"]
            except OSError, StopIteration, ValueError, TypeError, KeyError:
                label = ""
            found.append((label, age))
        return found

    def runs(self) -> list[Run]:
        """Every run of this room, in one call however many there are. Also those that the manager does not list. The groups are
        looked up before the manager is asked, so that one that starts meanwhile is listed. `--all` also names a service that is
        over while a process of it still lives."""
        names = self._groups()
        out = self._call(
            "show",
            "--all",
            f"harness-run-{self.place}-*.service",
            *(f"--property={name}" for name in _PROPERTIES),
        )
        now = time.monotonic()
        blocks = (
            dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
            for block in out.split("\n\n")
        )
        rows = {name: dict[str, str]() for name in names}
        rows |= {block["Id"]: block for block in blocks if block}
        return [run for unit, row in rows.items() if (run := _run(unit, row, now))]

    def start(self, unit: str, ask: Ask, folder: Path) -> subprocess.Popen[bytes]:
        """`folder` is the run's own. There it finds nothing and leaves its record.

        A user's manager accepts AllowedCPUs= and does nothing with it, so the processors are set by affinity. The supervisor makes a
        group for its steps in the service, and with Delegate= the manager leaves that alone. A service is a group of its own, and
        niceness counts only inside a group, so a run for a release, or one that starts anyway, has the weight of any other service and
        gets its cores also where other runs want them. The supervisor keeps the limit of the run and its caller gives up first. What
        the manager has of both is the last stop behind them.
        """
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
            "CPUAffinity": ",".join(map(str, sorted(self.cpus))),
            "KillMode": "control-group",
            "Delegate": "yes",
            "OOMPolicy": "kill",
            "MemoryMax": size.memory,
            "MemorySwapMax": 0,
            "CPUQuota": f"{size.cores * 100}%",
            "CPUWeight": 100 if ask.purpose == "release" or ask.anyway else "idle",
            "Nice": 19,
            "WatchdogSec": SILENCE_S,
            "WatchdogSignal": "SIGKILL",
            "RuntimeMaxSec": math.ceil(ask.work.longest) + SILENCE_S + 3 * STOP_S,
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


def group_of(unit: str) -> str:
    """The place of a run follows from its name. What the manager says about it only has to agree."""
    return f"{_CGROUPS}{_SLICE}/{unit}"


def somebody(unit: str) -> bool | None:
    """Whether the kernel sees anybody in the group of this run. None if that cannot be told.

    A group that is gone is as good as an empty one, but only while the folder around it is there.
    """
    group = Path(group_of(unit))
    try:
        events = (group / "cgroup.events").read_text()
        return "populated 0" not in events.splitlines()
    except OSError as error:
        gone = error.errno == errno.ENODEV or not group.exists()
        return False if gone and group.parent.is_dir() else None


def _resident(unit: str) -> int:
    """Zero if nobody can say it. Then all of its size counts as still to come."""
    with suppress(OSError, ValueError, LookupError):
        lines = (Path(group_of(unit)) / "memory.stat").read_text().splitlines()
        said = dict(line.split() for line in lines)
        return int(said["anon"]) + int(said["shmem"])
    return 0


def _run(unit: str, row: Mapping[str, str], now: float) -> Run | None:
    """What one run counts as, from what the manager says and what the kernel sees. The table is in docs/room.md. The supervisor
    lives in the group for as long as the run does. So an empty one is no run that is about to work, whatever the manager still
    says, unless it is only being started. The manager has no description for a unit that it has just dropped, and such a one
    holds nothing."""
    state, inside = row.get("ActiveState", ""), somebody(unit)
    elsewhere = _CGROUPS + row.get("ControlGroup", "") not in (_CGROUPS, group_of(unit))
    alive = inside is not False or elsewhere or state == "activating"
    unknown = "not_to_be_seen" if inside is None else ""
    unknown = "listed_elsewhere" if elsewhere else unknown
    size, purpose, label = LEAST, "", ""
    try:
        note = json.loads(row["Description"])
        if note["v"] != 1:
            raise ValueError
        size = Size(note["cores"], note["memory"], note["disk"])
        purpose, label = str(note["for"]), str(note["label"])
    except ValueError, KeyError, TypeError, HarnessError:
        if not alive:
            return None
        unknown = unknown or ("listed_without_a_size" if row else "not_listed")
    since = _count(row.get("ActiveEnterTimestampMonotonic", "")) / 1e6
    return Run(
        unit=unit,
        size=size,
        purpose=purpose,
        label=label,
        state=state,
        result=row.get("Result", ""),
        alive=alive,
        age=max(0.0, now - since) if since else 0.0,
        cpu_ns=_count(row.get("CPUUsageNSec", "")),
        unknown=unknown if alive else "",
        resident=_resident(unit) if alive else 0,
    )


def unknown(run: Run) -> HarnessError:
    """Nobody can say what this one takes. However old it is, that does not count: it may be needed. When it was made is asked
    of a file in its folder, because the time of the folder itself changes with what is made in it."""
    group = Path(group_of(run.unit))
    try:
        began = datetime.fromtimestamp((group / "cgroup.events").stat().st_mtime)
        since = began.strftime("%Y-%m-%dT%H:%M")
    except OSError:
        since = "unknown"
    said = {"run": run.unit, "why": run.unknown, "since": since}
    said["host"] = os.uname().nodename
    return HarnessError("room_run_unknown", paths=[group], detail=said)


def way_out(error: HarnessError) -> str:
    """What a person has to know who finds the room blocked, and the one command that ends it."""
    if error.code != "room_run_unknown":
        return ""
    said, unit = error.detail, str(error.detail["run"])
    end = f"systemctl --user stop {unit}"
    if somebody(unit):
        end = f"echo 1 > {shlex.quote(f'{group_of(unit)}/cgroup.kill')}"
    return (
        f"on {said['host']} nobody can say what {unit} takes ({said['why']}, since {said['since']}). So it counts as "
        f"all there is, and nothing starts until it is over. If nobody needs it, this ends it: {end}"
    )


class _Life(threading.Thread):
    """A sign of life every few seconds, from the last byte of the job until the line to the supervisor is closed."""

    def __init__(self, pipe: Any, every: float) -> None:
        super().__init__(daemon=True)
        self.pipe, self.every = pipe, every
        self.turn, self.over = threading.Lock(), threading.Event()

    def run(self) -> None:
        """A full pipe has signs in it that nobody has read yet. If the service is gone, the caller learns that from its
        process."""
        while not self.over.wait(self.every):
            with self.turn:
                if self.over.is_set():
                    return
                try:
                    os.write(self.pipe.fileno(), b".")
                except BlockingIOError:
                    continue
                except OSError:
                    return

    def close(self) -> None:
        """At once, whoever asks for it. The supervisor then begins nothing more and ends."""
        with self.turn, suppress(OSError):
            self.over.set()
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
    seen: bool = False
    """Once the manager lists it as active and in its place, and the kernel has seen somebody there."""


def begin(services: Services, runs: Path, ask: Ask, stop: Stop) -> Started:
    """Create the run's folder and service, then hand the job over. Its last byte is the moment of no return.

    The service starts without a job. The last byte is written when the manager lists the service as active, so whoever
    asks next counts it already. Until then every failure, and every wish to stop, leaves a service with nothing to run.
    `until` is the last stop of the manager itself, with the time that it gives a run to end.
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
    until = time.monotonic() + ask.work.longest + 2 * SILENCE_S + 5 * STOP_S
    started = Started(unit, name, info, fd, process, life, "", until)
    try:
        started.refused = (
            _listed(services, started, stop)
            or _send(pipe, body, stop)
            or ("" if stop.before(lambda: os.write(pipe, b"\n")) else "cancelled")
        )
    except OSError as error:
        started.refused = type(error).__name__
    except BaseException:
        life.close()
        os.close(fd)
        raise
    if not started.refused:
        life.start()
        stop.then(life.close)
    return started


def _listed(services: Services, started: Started, stop: Stop) -> str:
    """Wait until the manager lists the service as active, and the kernel sees it there. Otherwise why not. One look without an
    answer is no reason to give up."""
    until = time.monotonic() + START_S
    while started.process.poll() is None:
        if stop.is_set():
            return "cancelled"
        if time.monotonic() > until:
            return "no_start_in_time"
        try:
            run = find(services, started.unit)
        except HarnessError:
            run = None
        if run is not None and run.unknown == "listed_elsewhere":
            return "group_elsewhere"
        if run is not None and run.state == "active" and run.alive and not run.unknown:
            started.seen = True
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
    """Wait for the end, then say what is known. No error leaves this: it is told beside what is known. A service that comes
    late finds no folder then, and ends. What it has used only this side sees, and once. One without `machine_history` must
    still give back its result."""
    trouble, mine, ended, removed = "", None, False, False
    try:
        _wait(run, stop)
        mine, ended = _left(services, run)
    except Exception as error:
        trouble = type(error).__name__
    finally:
        run.life.close()
    said = _outcome(_record(run.fd), mine, run, stop.is_set(), trouble)
    if ended or run.refused:
        with suppress(HarnessError, OSError):
            with fs.SafeDir.open(runs, root=runs) as area:
                area.remove_tree(run.name, run.info)
            removed = True
    with suppress(OSError):
        os.close(run.fd)
    if said.cpu_us and said.peak_bytes and said.ran_s:
        with suppress(ImportError):
            from harness_core.machine_history import record_run

            record_run(
                runs.parent, time.time(), said.cpu_us, said.ran_s, said.peak_bytes
            )
    return replace(said, waited_s=waited, run=run.name, ended=ended, removed=removed)


def _wait(run: Started, stop: Stop) -> None:
    """Until systemd-run is over, which only tells us of the end. If it hangs, the record and the manager still do."""
    if run.refused:
        run.life.close()
        run.process.kill()
    until, over = run.until, False
    while True:
        try:
            run.process.wait(timeout=0.2)
            return
        except subprocess.TimeoutExpired:
            said = _record(run.fd)
            if not over and (stop.is_set() or (said is not None and said["over"])):
                over, until = True, min(until, time.monotonic() + 2 * STOP_S)
            if time.monotonic() > until:
                finish_group(run.process)
                return


def _left(services: Services, run: Started) -> tuple[Run | None, bool]:
    """The manager's last word on a run, and whether nothing of it is alive. The second is the kernel's word alone. If
    systemd-run went away before the run did, the run is stopped. It has had somebody in it, so an empty group is not one that
    is still to come."""
    mine = None
    try:
        mine = find(services, run.unit)
        if mine is not None and mine.alive:
            services.stop(run.unit)
            mine = find(services, run.unit) or replace(mine, alive=False)
        if mine is not None and not mine.alive:
            services.forget([run.unit])
    except HarnessError:
        pass
    elsewhere = mine is not None and mine.unknown == "listed_elsewhere"
    return mine, run.seen and not elsewhere and somebody(run.unit) is False


def find(services: Services, unit: str) -> Run | None:
    return next((run for run in services.runs() if run.unit == unit), None)


def sweep(services: Services, folder: Path, runs: Sequence[Run]) -> None:
    """Clear what dead callers left. A folder that cannot be told apart is left, and holds no room. A failed one stays while its
    caller lives, who still wants to read there why it ended."""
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
    """Remove the folders of these names that nobody holds. One that can't be removed `harness machines` lists."""
    for name in os.listdir(area.fd):
        if not names.fullmatch(name) or name in alive:
            continue
        try:
            info = area.info(name, directory=True)
            if info is not None and unheld(area.path / name):
                remove(area, name, info)
        except HarnessError, OSError:
            continue


def _outcome(
    record: Mapping[str, Any] | None,
    mine: Run | None,
    run: Started,
    stopped: bool,
    trouble: str,
) -> Outcome:
    """What is proven. That a command has not begun is known if the last byte was not written, or if the supervisor says
    so. How one ended is known from the supervisor, and from two words of the manager, which end the supervisor too. The manager
    calls it a success when the supervisor ended by itself. That says nothing of the command."""
    if run.refused == "cancelled":
        return Outcome("cancelled", reason="before_the_command")
    if run.refused:
        why = record["reason"] if record is not None else run.refused
        return Outcome("not_started", reason=why)
    if record is not None:
        said = Outcome(**{key: record[key] for key in (*_RECORD, *USAGE)})
        if said.outcome != "cancelled" or stopped:
            return said
        ending = "not_started" if said.never_began else "lost"
        return Outcome(ending, reason="caller_gave_up")
    result = mine.result if mine is not None else ""
    if result == "oom-kill":
        return Outcome("out_of_memory")
    if result == "timeout":
        return Outcome("timed_out", reason="last_stop")
    if stopped:
        return Outcome("cancelled")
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
            said = {key: row[key] for key in _RECORD}
            said.update({key: row.get(key) for key in USAGE})
            Outcome.read(Outcome("lost").to_dict() | said)
            return said | {"over": row["over"] is True}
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
