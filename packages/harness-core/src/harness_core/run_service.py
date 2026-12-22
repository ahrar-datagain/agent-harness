"""What holds a run and what ends it: one transient systemd service of the user per run.

Everything a run starts is inside its service, also a process that opens a session of its own. The service
ends when its supervisor ends, and the supervisor lives only as long as its caller gives signs of life. The
service manager is the only record of the runs. Nothing here keeps a list that could disagree with it.

A run counts until nothing of it is alive. An exited supervisor or a released lock is no proof of that.
Containers, browsers and services that something else manages are outside of it.
"""

import errno
import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Final, Literal, Protocol

from harness_core import fs
from harness_core.errors import HarnessError
from harness_core.processes import finish_group
from harness_core.skills import tree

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
_MOVING: Final = threading.Lock()
_RECORD: Final = ("outcome", "exit_code", "reason", "ran_s")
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

    @property
    def name(self) -> str:
        return self.unit.removesuffix(".service")[-16:]


@dataclass(frozen=True)
class Outcome:
    outcome: Ending
    exit_code: int | None = None
    reason: str = ""
    waited_s: float = 0.0
    ran_s: float = 0.0
    run: str = ""
    ended: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class Services(Protocol):
    @property
    def place(self) -> str: ...
    def runs(self) -> list[Run]: ...
    def start(
        self, unit: str, size: Size, purpose: str, label: str, limit: float
    ) -> subprocess.Popen[bytes]: ...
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
        """Every run of this room, in one call however many there are."""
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
        return [run for block in blocks if block and (run := _run(block, now))]

    def start(
        self, unit: str, size: Size, purpose: str, label: str, limit: float
    ) -> subprocess.Popen[bytes]:
        note = {
            "v": 1,
            "cores": size.cores,
            "memory": size.memory,
            "disk": size.disk,
            "for": purpose,
            "label": label,
        }
        settings: dict[str, object] = {
            # AllowedCPUs= is accepted and does nothing: a user's manager has no say over that controller.
            "CPUAffinity": ",".join(map(str, sorted(self.cpus))),
            "KillMode": "control-group",
            # A run inside this one makes a group of its own in there.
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
            "RuntimeMaxSec": math.ceil(limit) + SILENCE_S,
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
        ]
        try:
            return subprocess.Popen(
                command, env=self.env, stdin=subprocess.PIPE, start_new_session=True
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
        events = Path("/sys/fs/cgroup" + group, "cgroup.events").read_text()
    except FileNotFoundError:
        return False
    except OSError as error:
        return error.errno != errno.ENODEV
    return "populated 0" not in events.splitlines()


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
        # Its size is unknown, so nobody can say what is left.
        raise HarnessError("room_run_unreadable") from None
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
    )


class _Life(threading.Thread):
    """Give the supervisor its job, then a sign of life every few seconds until told to stop."""

    def __init__(self, pipe: Any, job: bytes, every: float) -> None:
        super().__init__(daemon=True)
        self.pipe, self.job, self.every = pipe, job, every
        self.over = threading.Event()

    def run(self) -> None:
        try:
            self.pipe.write(self.job + b"\n")
            self.pipe.flush()
            while not self.over.wait(self.every):
                self.pipe.write(b".")
                self.pipe.flush()  # harness: allow-loop-io one byte every few seconds, the beat itself
        except OSError, ValueError:
            pass  # The service is gone. The caller learns that from its process.
        try:
            self.pipe.close()
        except OSError:
            pass

    def end(self) -> None:
        self.over.set()


@dataclass(frozen=True)
class Started:
    unit: str
    name: str
    info: os.stat_result
    fd: int
    process: subprocess.Popen[bytes]
    life: _Life | None
    refused: str
    until: float

    def let_go(self) -> None:
        """Say no more, or never have said anything. The supervisor then ends, and with it all of the run."""
        if self.life is not None:
            self.life.end()
        elif self.process.stdin is not None:
            self.process.stdin.close()


def begin(
    services: Services,
    runs: Path,
    job: Mapping[str, Any],
    size: Size,
    purpose: str,
    label: str,
    stop: threading.Event,
) -> Started:
    """Create the run's folder and service, then hand the job over. Only from then on can the command have begun.

    The service starts without a job. It gets one when the manager lists it as active, so whoever asks next counts it
    already. A caller that dies or is cancelled before that leaves a service with nothing to run.
    """
    name = secrets.token_hex(8)
    unit = f"harness-run-{services.place}-{name}.service"
    folder = runs / name
    folder.mkdir(mode=0o700)
    fd = os.open(folder, tree.DIR | os.O_CLOEXEC)
    process = life = None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        info = os.fstat(fd)
        body = json.dumps({**job, "result": str(folder / "result.json")}).encode()
        process = services.start(unit, size, purpose, label, job["limit"])
        refused = _refused(services, unit, process, stop)
        if not refused:
            life = _Life(process.stdin, body, BEAT_S)
            life.start()
    except BaseException:
        if process is not None and process.stdin is not None:
            process.stdin.close()
        os.close(fd)
        raise
    # The manager's own last stop, and the time it gives a run to end.
    until = time.monotonic() + job["limit"] + SILENCE_S + 2 * STOP_S
    return Started(unit, name, info, fd, process, life, refused, until)


def _refused(
    services: Services,
    unit: str,
    process: subprocess.Popen[bytes],
    stop: threading.Event,
) -> str:
    """Wait until the manager lists the service as active. Otherwise the reason why it gets no job."""
    until = time.monotonic() + START_S
    while process.poll() is None:
        if stop.is_set():
            return "cancelled"
        if time.monotonic() > until:
            return "no_start_in_time"
        try:
            run = find(services, unit)
            if run is not None and run.state == "active":
                # The last look before the job is handed over.
                return "cancelled" if stop.is_set() else ""
        except HarnessError:
            pass  # One look without an answer is no reason to give up.
        time.sleep(0.02)
    return "service_refused"


def follow(
    services: Services,
    runs: Path,
    run: Started,
    stop: threading.Event,
    *,
    waited: float = 0.0,
) -> Outcome:
    """Wait for the end, then ask the manager what is left before anything is said or removed."""
    try:
        if run.refused:
            run.let_go()
            run.process.kill()
        until, over = run.until, False
        while True:
            try:
                run.process.wait(timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                if stop.is_set():
                    run.let_go()
                if not over and (stop.is_set() or _record(run.fd) is not None):
                    over, until = True, min(until, time.monotonic() + 2 * STOP_S)
                if time.monotonic() > until:
                    # systemd-run only tells us of the end. It hangs, and the manager itself is asked below.
                    finish_group(run.process)
                    break
        run.let_go()
        mine, ended = _left(services, run.unit)
        result = _outcome(_record(run.fd), mine, run, stop.is_set())
        outcome = Outcome(**result, waited_s=waited, run=run.name, ended=ended)
        if ended:
            try:
                with fs.SafeDir.open(runs, root=runs) as area:
                    area.remove_tree(run.name, run.info)
            except HarnessError, OSError:
                pass  # The result stands. `harness machines` lists what is left.
        return outcome
    finally:
        run.let_go()
        os.close(run.fd)


def _left(services: Services, unit: str) -> tuple[Run | None, bool]:
    """The manager's last word on a run, and whether nothing of it is alive. No answer is never a yes."""
    mine = None
    try:
        mine = find(services, unit)
        if mine is not None and mine.alive:
            # systemd-run went away before the run did.
            services.stop(unit)
            mine = find(services, unit)
        if mine is None or mine.alive:
            return mine, mine is None
        services.forget([unit])
    except HarnessError:
        pass
    return mine, mine is not None and not mine.alive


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
    cancelled: bool,
) -> dict[str, Any]:
    """What is proven. Only a job that was never handed over is known not to have begun, and only the supervisor's
    own record says how one ended. What the manager does not show proves nothing."""
    if run.refused:
        if cancelled:
            return {"outcome": "cancelled"}
        return {"outcome": "not_started", "reason": run.refused}
    if record is not None and record["outcome"] == "cancelled" and not cancelled:
        return {"outcome": "lost", "reason": "caller_gave_up"}
    if record is not None:
        return dict(record)
    result = mine.result if mine is not None else ""
    if result == "oom-kill":
        return {"outcome": "out_of_memory"}
    if result == "timeout":
        return {"outcome": "timed_out", "reason": "last_stop"}
    if cancelled:
        return {"outcome": "cancelled"}
    # The manager calls it a success when the supervisor ended by itself. That says nothing of the command.
    reason = "no_result" if result in ("", "success") else result
    return {"outcome": "lost", "reason": reason}


def _record(fd: int) -> dict[str, Any] | None:
    try:
        with open(
            os.open(
                "result.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd
            ),
            encoding="utf-8",
        ) as stream:
            row = json.load(stream)
            return {key: row[key] for key in _RECORD}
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


def _own_group() -> str:
    return Path("/proc/self/cgroup").read_text().strip().rsplit("::", 1)[-1]


def inside(place: str) -> bool:
    """Whether this process already belongs to a run of this room. A second place would wait for the first."""
    return any(match[1] == place for match in _UNIT.finditer(_own_group()))


def directly(
    argv: Sequence[str],
    limit: float,
    cwd: Path,
    env: Mapping[str, str],
    stop: threading.Event,
) -> Outcome:
    """A command of a run that starts through this program again.

    It gets a control group of its own inside that of the outer run. So the limits of the outer one hold for it, and
    at its end everything it started is ended, also what opened a session of its own.
    """
    start = time.monotonic()
    here = Path("/sys/fs/cgroup" + _own_group())
    group = here / f"inner-{secrets.token_hex(8)}"
    try:
        group.mkdir()
        (group / "cgroup.kill").stat()
        _move(here)
        with _MOVING:
            # A process is born in the group of its parent. So this one goes there for that moment.
            _move(group)
            try:
                child = subprocess.Popen(
                    argv,
                    cwd=cwd,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    start_new_session=True,
                )
            except OSError as error:
                child = type(error).__name__
            finally:
                _move(here)
    except OSError:
        _emptied(group)
        way = "call_the_command_without_the_inner_harness_run"
        raise HarnessError("room_no_inner_run", detail={"instead": way}) from None
    if isinstance(child, str):
        _emptied(group)
        return Outcome("not_started", reason=child)
    ending: Ending = "finished"
    ended = False
    try:
        while True:
            try:
                child.wait(timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                if stop.is_set() or time.monotonic() - start >= limit:
                    ending = "cancelled" if stop.is_set() else "timed_out"
                    break
    finally:
        ended = _emptied(group)
        finish_group(child)
    return Outcome(
        ending,
        child.returncode if ending == "finished" else None,
        reason="inside_a_run",
        ran_s=elapsed(start),
        ended=ended,
    )


def _move(group: Path) -> None:
    (group / "cgroup.procs").write_text("0")


def _emptied(group: Path) -> bool:
    """End everything in the group. Only an empty one is over."""
    until = time.monotonic() + STOP_S
    with suppress(OSError):
        (group / "cgroup.kill").write_text("1")
    while _populated(str(group).removeprefix("/sys/fs/cgroup")):
        if time.monotonic() > until:
            return False
        time.sleep(0.01)
    with suppress(OSError):
        group.rmdir()
    return True
